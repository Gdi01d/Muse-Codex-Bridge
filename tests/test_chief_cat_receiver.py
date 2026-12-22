"""Local sockets and public dummy credentials only; never contact a remote host."""

import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chief_cat_receiver as receiver


PUBLIC_KEY = "public-fixture-not-a-secret"
SCRIPT = Path(receiver.__file__).resolve()


def fixture_events(count=3):
    position = 0
    events = []
    for number in range(count):
        event = {"task_id": f"fixture-{number}", "kind": "test/event", "time": "2026-12-21T00:00:00Z",
                 "data": {"number": number, "message": "公開測試"}}
        length = len((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
        events.append({**event, "event_id": str(position), "cursor": position + length})
        position += length
    return events


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, actions=None, events=None, port=0):
        self.actions = list(actions or [])
        self.events = fixture_events() if events is None else events
        self.cursors = []
        self.paths = []
        self.called = threading.Event()
        self.callback = None
        super().__init__(("127.0.0.1", port), FixtureHandler)
        self.worker = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.worker.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join(timeout=2)


class FixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.close_connection = True
        parsed = urlsplit(self.path)
        if parsed.path == "/results":
            self.server.result_requests = getattr(self.server, "result_requests", []) + [
                (parse_qs(parsed.query)["task_id"][0], self.headers.get("Authorization"))]
            raw = json.dumps(getattr(self.server, "result_response", {})).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        cursor = int(parse_qs(parsed.query)["cursor"][0])
        self.server.cursors.append(cursor)
        self.server.paths.append(self.path)
        self.server.called.set()
        if self.server.callback:
            self.server.callback()
        action = self.server.actions.pop(0) if self.server.actions else "ok"
        if action == "drop":
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        if action == "timeout":
            # A real socket read timeout; no long-running sleeping fixture thread.
            self.connection.settimeout(1)
            try:
                self.connection.recv(1)
            except OSError:
                pass
            return
        if self.headers.get("Authorization") != "Bearer " + PUBLIC_KEY:
            action = 401
        if action == "partial":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"events":')
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        status = action if type(action) is int else 200
        if isinstance(action, dict):
            result = action
        elif status != 200:
            result = {"error": PUBLIC_KEY, "Authorization": "Bearer " + PUBLIC_KEY}
        else:
            events = [event for event in self.server.events if int(event["event_id"]) >= cursor]
            result = {"events": events, "cursor": events[-1]["cursor"] if events else cursor}
        raw = action if isinstance(action, bytes) else json.dumps(result).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def server(self, *args, **kwargs):
        server = FixtureServer(*args, **kwargs)
        self.addCleanup(server.close)
        return server

    def client(self, server, **kwargs):
        return receiver.Receiver(server.url, self.root, PUBLIC_KEY, **kwargs)

    def heartbeat(self):
        return json.loads((self.root / "heartbeat.json").read_text(encoding="utf-8"))

    def saved_events(self):
        batches = list((self.root / "batches").glob("*.json"))
        batches.sort(key=lambda path: int(path.stem.split("-")[0]))
        return [event for path in batches for event in json.loads(path.read_text(encoding="utf-8"))["events"]]

    def test_real_socket_disconnect_and_partial_eof_reconnect(self):
        server = self.server(["drop", "partial", b"", "ok"])
        client = self.client(server)
        self.assertEqual(client.run(once=True), 0)
        self.assertEqual(server.cursors, [0, 0, 0, 0])
        self.assertEqual(self.saved_events(), server.events)
        heartbeat = self.heartbeat()
        self.assertEqual(heartbeat["state"], "stopped")
        self.assertEqual(heartbeat["cursor"], server.events[-1]["cursor"])
        self.assertIsNotNone(heartbeat["received_at"])
        self.assertIsNone(heartbeat["last_error"])
        self.assertEqual(parse_qs(urlsplit(server.paths[0]).query)["wait"], ["25"])
        self.assertNotIn(PUBLIC_KEY, (self.root / "heartbeat.json").read_text(encoding="utf-8"))

    def test_real_timeout_then_reconnect(self):
        server = self.server(["timeout", "ok"])
        client = self.client(server, wait=0.01, timeout=0.08)
        client.run(once=True)
        self.assertEqual(server.cursors, [0, 0])
        self.assertEqual(self.saved_events(), server.events)

    def test_5xx_then_success(self):
        server = self.server([503, "ok"])
        self.client(server).run(once=True)
        self.assertEqual(server.cursors, [0, 0])
        self.assertEqual(self.saved_events(), server.events)

    def test_service_restart_and_receiver_restart_resume_committed_cursor(self):
        events = fixture_events(4)
        first = FixtureServer(events=events[:2])
        try:
            port = first.server_port
            self.client(first).run(once=True)
        finally:
            first.close()
        second = self.server(events=events, port=port)
        self.client(second).run(once=True)
        self.assertEqual(second.cursors, [events[1]["cursor"]])
        self.assertEqual(self.saved_events(), events)
        self.assertEqual(len(list((self.root / "batches").glob("*.json"))), 2)

    def test_write_failure_after_received_response_never_advances_cursor(self):
        server = self.server()
        client = self.client(server)
        original = receiver.atomic_json

        def fail_batch(path, value):
            if path.parent.name == "batches":
                raise OSError(errno.ENOSPC, "fixture sensitive body " + PUBLIC_KEY)
            return original(path, value)

        with patch.object(receiver, "atomic_json", side_effect=fail_batch):
            with self.assertRaisesRegex(receiver.ReceiverError, "storage_OSError"):
                client.run(once=True)
        self.assertEqual(client.store.cursor, 0)
        self.assertEqual(self.heartbeat()["cursor"], 0)
        self.assertEqual(self.heartbeat()["last_error"], "storage_OSError")
        self.assertEqual(self.heartbeat()["state"], "failed")
        self.assertIsNotNone(self.heartbeat()["received_at"])
        self.assertEqual(self.saved_events(), [])
        self.client(server).run(once=True)
        self.assertEqual(server.cursors, [0, 0])
        self.assertEqual(self.saved_events(), server.events)
        self.assertNotIn(PUBLIC_KEY, (self.root / "heartbeat.json").read_text(encoding="utf-8"))

    def test_crash_after_temp_fsync_does_not_commit_or_keep_os_lock(self):
        program = r'''
import json, os, pathlib, sys
sys.path.insert(0, sys.argv[1])
import chief_cat_receiver as r
root = pathlib.Path(sys.argv[2])
with r.StateLock(root):
    store = r.BatchStore(root)
    def crash_before_replace(source, target):
        os._exit(77)
    r.os.replace = crash_before_replace
    store.commit(0, {"events": [{"task_id": "fixture", "kind": "x", "time": "fixture", "data": {}, "event_id": "0", "cursor": 9}], "cursor": 9})
'''
        result = subprocess.run([sys.executable, "-B", "-c", program, str(SCRIPT.parent), str(self.root)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertTrue(list((self.root / "batches").glob("*.tmp")))
        self.assertFalse(list((self.root / "batches").glob("*.json")))
        server = self.server()
        self.client(server).run(once=True)
        self.assertEqual(server.cursors, [0])
        self.assertEqual(self.saved_events(), server.events)

    def test_exact_batch_replay_is_idempotent_and_gaps_fail_closed(self):
        events = fixture_events()
        batch = {"events": events[:2], "cursor": events[1]["cursor"]}
        with receiver.StateLock(self.root):
            store = receiver.BatchStore(self.root)
            end = store.commit(0, batch)
            self.assertEqual(store.commit(0, batch), end)
            with self.assertRaises(receiver.StateError):
                store.commit(0, {"events": events, "cursor": events[-1]["cursor"]})
            with self.assertRaises(receiver.StateError):
                store.commit(events[-1]["cursor"], {"events": [], "cursor": events[-1]["cursor"]})
            store.commit(end, {"events": events[2:], "cursor": events[-1]["cursor"]})
            self.assertEqual(receiver.BatchStore(self.root).cursor, events[-1]["cursor"])
        self.assertEqual(self.saved_events(), events)

    def test_recovery_rejects_gap_overlap_corruption_instead_of_resetting(self):
        cases = [("9-12.json", {"start": 9, "end": 12, "events": []}),
                 ("0-12.json", {"start": 0, "end": 12, "events": []}),
                 ("wrong.json", {}), ("0-12.json", b"not-json")]
        for number, (name, batch) in enumerate(cases):
            with self.subTest(name=name, batch=batch):
                root = self.root / str(number)
                (root / "batches").mkdir(parents=True)
                path = root / "batches" / name
                path.write_bytes(batch if isinstance(batch, bytes) else json.dumps(batch).encode())
                with receiver.StateLock(root), self.assertRaises(receiver.StateError):
                    receiver.BatchStore(root)
                self.assertTrue(path.exists())
        events = fixture_events()
        with receiver.StateLock(self.root):
            store = receiver.BatchStore(self.root)
            store.commit(0, {"events": events[:1], "cursor": events[0]["cursor"]})
            # A second committed-looking batch beginning at zero is an overlap.
            receiver.atomic_json(self.root / "batches" / f'0-{events[1]["cursor"]}.json',
                                 {"start": 0, "end": events[1]["cursor"], "events": events[:2]})
            with self.assertRaisesRegex(receiver.StateError, "gap_or_overlap"):
                receiver.BatchStore(self.root)

    def test_unauthorized_and_cursor_rejection_preserve_progress_and_are_visible(self):
        server = self.server()
        self.client(server).run(once=True)
        end = server.events[-1]["cursor"]
        for status, exception in ((401, receiver.AuthenticationError), (403, receiver.AuthenticationError),
                                  (400, receiver.CursorError)):
            with self.subTest(status=status):
                server.actions.append(status)
                client = self.client(server)
                with self.assertRaises(exception):
                    client.run(once=True)
                self.assertEqual(client.store.cursor, end)
                self.assertEqual(server.cursors[-1], end)
                self.assertEqual(self.heartbeat()["state"], "blocked")
                self.assertIn(str(status), self.heartbeat()["last_error"])
                self.assertNotIn(PUBLIC_KEY, (self.root / "heartbeat.json").read_text(encoding="utf-8"))
        self.assertEqual(self.saved_events(), server.events)
        self.assertEqual(len(server.cursors), 4)

    def test_bad_responses_and_legacy_events_stop_without_reset_or_retry(self):
        valid = fixture_events(1)[0]
        legacy = {key: value for key, value in valid.items() if key not in {"event_id", "cursor"}}
        cases = [b"{broken", {"events": [legacy], "cursor": valid["cursor"]},
                 {"events": [valid], "cursor": valid["cursor"] + 1},
                 {"events": [], "cursor": 1}, {"events": [], "cursor": True},
                 {"events": [{**valid, "event_id": "1"}], "cursor": valid["cursor"]},
                 {"events": [{**valid, "cursor": 0}], "cursor": 0},
                 {"events": [{**valid, "kind": 7}], "cursor": valid["cursor"]},
                 b'{"events":[],"cursor":0,"cursor":1}',
                 b'{"events":[],"cursor":NaN}', 302, 404]
        server = self.server()
        for value in cases:
            with self.subTest(value=value):
                server.actions.append(value)
                before = len(server.cursors)
                with self.assertRaises(receiver.ProtocolError):
                    self.client(server).run(once=True)
                self.assertEqual(len(server.cursors), before + 1)
                self.assertEqual(self.heartbeat()["cursor"], 0)
                self.assertEqual(self.heartbeat()["state"], "blocked")
        self.assertEqual(self.saved_events(), [])

    def test_backoff_is_bounded_and_stop_interrupts_wait(self):
        server = self.server([503] * 10)
        client = self.client(server)
        waits = []
        original_wait = client.stop.wait
        ready = threading.Event()

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 6:
                ready.set()
                return original_wait(seconds)
            return False

        errors = []
        def run():
            try:
                client.run()
            except Exception as exc:
                errors.append(exc)

        with patch.object(client.stop, "wait", side_effect=wait):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(ready.wait(5))
                status = self.heartbeat()
                self.assertEqual(status["state"], "retrying")
                self.assertEqual(status["last_error"], "http_503")
                self.assertIsNotNone(status["next_retry"])
                started = time.monotonic()
                client.stop.set()
                worker.join(timeout=1)
                self.assertFalse(worker.is_alive())
                self.assertLess(time.monotonic() - started, 1)
            finally:
                client.stop.set()
                worker.join(timeout=3)
        self.assertEqual(errors, [])
        self.assertEqual(waits, [0.25, 0.5, 1, 2, 2, 2])
        self.assertEqual(self.heartbeat()["state"], "stopped")

    def test_retry_limit_is_visible_and_does_not_busy_loop(self):
        server = self.server([503] * 5)
        client = self.client(server, max_retries=3)
        with patch.object(client.stop, "wait", return_value=False) as wait:
            with self.assertRaisesRegex(receiver.ReceiverError, "retry_limit_http_503"):
                client.run()
        self.assertEqual([item.args[0] for item in wait.call_args_list], [0.25, 0.5])
        self.assertEqual(len(server.cursors), 3)
        self.assertEqual(self.heartbeat()["state"], "failed")

    def test_retry_exhaustion_preserves_last_receive_and_committed_cursor(self):
        server = self.server(["ok", 503, 503, 503])
        client = self.client(server, max_retries=3)
        received_times = []
        original_status = client._status

        def status(state, **fields):
            original_status(state, **fields)
            if state == "running" and client.status["received_at"] is not None:
                received_times.append(client.status["received_at"])

        with patch.object(client, "_status", side_effect=status), \
                patch.object(client.stop, "wait", return_value=False):
            with self.assertRaisesRegex(receiver.ReceiverError, "retry_limit_http_503"):
                client.run()
        heartbeat = self.heartbeat()
        end = server.events[-1]["cursor"]
        self.assertEqual(heartbeat["state"], "failed")
        self.assertEqual(heartbeat["cursor"], end)
        self.assertEqual(heartbeat["last_error"], "retry_limit_http_503")
        self.assertEqual(heartbeat["received_at"], received_times[0])
        self.assertIsNone(heartbeat["next_retry"])
        self.assertEqual(server.cursors, [0, end, end, end])
        self.assertEqual(self.saved_events(), server.events)
        # An explicit restart resumes at the committed offset, never zero.
        self.client(server).run(once=True)
        self.assertEqual(server.cursors[-1], end)

    def test_empty_immediate_responses_are_throttled_without_empty_batches(self):
        server = self.server(events=[])
        client = self.client(server)
        def wait(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 0.25)
            client.stop.set()
        with patch.object(client.stop, "wait", side_effect=wait) as sleep:
            client.run()
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(self.saved_events(), [])
        self.assertEqual(self.heartbeat()["cursor"], 0)

    def test_same_state_only_one_process_and_reusable_after_abrupt_death(self):
        program = r'''
import pathlib, sys, time
sys.path.insert(0, sys.argv[1])
import chief_cat_receiver as r
with r.StateLock(pathlib.Path(sys.argv[2])):
    print("locked", flush=True)
    time.sleep(30)
'''
        process = subprocess.Popen([sys.executable, "-B", "-u", "-c", program, str(SCRIPT.parent), str(self.root)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "locked")
            with self.assertRaises(receiver.AlreadyRunning):
                with receiver.StateLock(self.root):
                    self.fail("second writer acquired lock")
        finally:
            process.kill()
            process.communicate(timeout=5)
        with receiver.StateLock(self.root):
            self.assertEqual(receiver.BatchStore(self.root).cursor, 0)
        self.assertTrue((self.root / "writer.lock").exists())

    def test_atomic_commit_fsync_and_replace_order(self):
        with receiver.StateLock(self.root):
            store = receiver.BatchStore(self.root)
            steps = []
            original_fsync = receiver.os.fsync
            original_replace = receiver.os.replace
            def fsync(fd):
                steps.append("fsync")
                original_fsync(fd)
            def replace(source, target):
                steps.append("replace")
                self.assertEqual(store.cursor, 0)
                original_replace(source, target)
            with patch.object(receiver.os, "fsync", side_effect=fsync), \
                    patch.object(receiver.os, "replace", side_effect=replace):
                events = fixture_events()
                store.commit(0, {"events": events, "cursor": events[-1]["cursor"]})
            expected = ["fsync", "replace", "fsync"] if os.name == "posix" else ["fsync", "replace"]
            self.assertEqual(steps, expected)
            self.assertEqual(list(store.batches.glob("*.tmp")), [])

    @unittest.skipUnless(os.name == "posix", "Directory fsync applies only to POSIX")
    def test_failed_directory_fsync_never_advances_memory_and_restart_recovers_replace(self):
        with receiver.StateLock(self.root):
            store = receiver.BatchStore(self.root)
            events = fixture_events()
            batch = {"events": events, "cursor": events[-1]["cursor"]}
            with patch.object(receiver, "fsync_directory", side_effect=OSError("public fixture")):
                with self.assertRaises(OSError):
                    store.commit(0, batch)
            self.assertEqual(store.cursor, 0)
            self.assertEqual(len(list(store.batches.glob("*.json"))), 1)
            self.assertEqual(receiver.BatchStore(self.root).cursor, events[-1]["cursor"])
            self.assertEqual(store.commit(0, batch), events[-1]["cursor"])

    def test_connections_always_closed_including_errors_and_https(self):
        for url in ("http://localhost:1/base", "https://localhost:1/events"):
            for failure in (receiver.AuthenticationError("http_401"), socket.timeout(),
                            http.client.BadStatusLine("sensitive fixture " + PUBLIC_KEY)):
                with self.subTest(url=url, failure=type(failure).__name__):
                    client = receiver.Receiver(url, self.root, PUBLIC_KEY)
                    name = "HTTPSConnection" if url.startswith("https:") else "HTTPConnection"
                    with patch.object(receiver.http.client, name) as cls:
                        connection = cls.return_value
                        connection.getresponse.side_effect = failure
                        with self.assertRaises(receiver.ReceiverError):
                            client.poll(0)
                        connection.close.assert_called_once()
                        self.assertEqual(cls.call_args.kwargs["timeout"], 35)

    def test_invalid_settings_rejected_without_network_or_key_files(self):
        for settings in ({"wait": 0}, {"wait": 26}, {"wait": 25, "timeout": 25},
                         {"wait": float("nan")}, {"timeout": float("inf")},
                         {"max_retries": 0}):
            with self.subTest(settings=settings), self.assertRaises(receiver.ReceiverError):
                receiver.Receiver("http://localhost", self.root, PUBLIC_KEY, **settings)
        for key in ("", "line\r\ninjection", "空", "has space", "control\x00"):
            with self.subTest(key_kind=repr(key)), self.assertRaisesRegex(receiver.ReceiverError, "invalid_key_environment_value"):
                receiver.Receiver("http://localhost", self.root, key)
        for url in ("ftp://localhost", "http://user:password@localhost", "http://localhost?key=fixture",
                    "http://localhost/#fragment", "http://localhost:invalid"):
            with self.subTest(url=url), self.assertRaises(receiver.ReceiverError):
                receiver.Receiver(url, self.root, PUBLIC_KEY)
        with patch.object(receiver.os.environ, "get", return_value=None) as get, \
                patch("builtins.print") as output:
            self.assertEqual(receiver.main(["run", "--url", "http://localhost", "--state-dir", str(self.root),
                                            "--key-env", "PUBLIC_FIXTURE_MISSING"]), 1)
        get.assert_any_call("PUBLIC_FIXTURE_MISSING")
        self.assertEqual(output.call_args.args, ("receiver: key_environment_missing",))

    def test_live_receiver_survives_service_restart_without_cursor_reset(self):
        events = fixture_events(4)
        first = FixtureServer(events=events[:2])
        port = first.server_port
        client = self.client(first)
        original_status = client._status
        offline = threading.Event()
        retrying = threading.Event()
        errors = []
        second = None

        def status(state, **fields):
            original_status(state, **fields)
            if state == "running" and client.store.cursor == events[1]["cursor"] and not offline.is_set():
                first.close()
                offline.set()
            if state == "retrying":
                retrying.set()
            if state == "running" and client.store.cursor == events[-1]["cursor"]:
                client.stop.set()

        def run():
            try:
                client.run()
            except Exception as exc:
                errors.append(exc)

        with patch.object(client, "_status", side_effect=status):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(offline.wait(5))
                self.assertTrue(retrying.wait(5))
                self.assertEqual(self.heartbeat()["cursor"], events[1]["cursor"])
                second = FixtureServer(events=events, port=port)
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
            finally:
                client.stop.set()
                worker.join(timeout=3)
                if not offline.is_set():
                    first.close()
                if second:
                    second.close()
        self.assertEqual(errors, [])
        self.assertEqual(second.cursors, [events[1]["cursor"]])
        self.assertEqual(self.saved_events(), events)

    def test_response_too_large_and_unicode_data_do_not_leak_or_advance(self):
        server = self.server([b"x" * 100])
        with patch.object(receiver, "MAX_RESPONSE_BYTES", 50):
            with self.assertRaisesRegex(receiver.ProtocolError, "response_too_large"):
                self.client(server).run(once=True)
        self.assertEqual(self.saved_events(), [])
        event = fixture_events(1)[0]
        event["data"] = {"unpaired_surrogate": "\ud800"}
        server.events = [event]
        self.client(server).run(once=True)
        self.assertEqual(self.saved_events(), [event])

    def test_source_binding_refuses_other_host_port_path_without_poll_or_cursor_reset(self):
        server = self.server()
        self.client(server).run(once=True)
        original_source = (self.root / "source.json").read_bytes()
        original_batches = {path.name: path.read_bytes() for path in (self.root / "batches").glob("*.json")}
        variants = [f"http://127.0.0.1:{server.server_port + 1}",
                    f"http://localhost:{server.server_port}", server.url + "/different",
                    server.url.replace("http:", "https:")]
        for url in variants:
            with self.subTest(url=url):
                client = receiver.Receiver(url, self.root, PUBLIC_KEY)
                with patch.object(client, "poll") as poll:
                    with self.assertRaisesRegex(receiver.StateError, "state_source_mismatch"):
                        client.run(once=True)
                    poll.assert_not_called()
        self.assertEqual((self.root / "source.json").read_bytes(), original_source)
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / "batches").glob("*.json")}, original_batches)
        self.assertNotIn(PUBLIC_KEY, original_source.decode())
        # Base URL and its /events URL bind to the same endpoint.
        receiver.Receiver(server.url + "/events", self.root, PUBLIC_KEY).run(once=True)
        self.assertEqual(server.cursors, [0, server.events[-1]["cursor"]])

    def test_source_missing_or_corrupt_never_adopts_existing_batches(self):
        events = fixture_events()
        with receiver.StateLock(self.root):
            receiver.BatchStore(self.root).commit(0, {"events": events, "cursor": events[-1]["cursor"]})
        client = receiver.Receiver("http://localhost:1", self.root, PUBLIC_KEY)
        with patch.object(client, "poll") as poll:
            with self.assertRaisesRegex(receiver.StateError, "source_missing_for_committed_batches"):
                client.run(once=True)
            poll.assert_not_called()
            (self.root / "source.json").write_bytes(b"{broken")
            with self.assertRaisesRegex(receiver.StateError, "invalid_source_binding"):
                client.run(once=True)
            poll.assert_not_called()
        self.assertEqual(self.saved_events(), events)

    def notification_fixture(self, *, kind="task/completed", status="completed", code=None):
        events = fixture_events(1)
        events[0]["kind"] = kind
        server = self.server(events=events)
        server.result_response = {"ok": True, "results": [{"file": "fixture-0",
            "status": status, "report": "完整報告\n" * 1000}]}
        command = self.root / "command.json"
        capture = self.root / "envelope.json"
        code = code or ("import sys,json,pathlib; e=json.load(sys.stdin); "
            "pathlib.Path(sys.argv[1]).write_text(json.dumps(e),encoding='utf-8'); "
            "print(json.dumps({'event_id':e['event_id'],'task_id':e['task_id']}))")
        command.write_text(json.dumps([sys.executable, "-B", "-c", code, str(capture)]), encoding="utf-8")
        return server, command, capture

    def notification_state(self):
        return json.loads((self.root / "notifications" / "0.json").read_text(encoding="utf-8"))["state"]

    def test_notification_full_report_authenticated_fetch_and_replay(self):
        server, command, capture = self.notification_fixture(status="done")
        client = self.client(server, notify_command_json=command)
        client.run(once=True)
        self.assertEqual(self.notification_state(), "confirmed")
        envelope = json.loads(capture.read_text(encoding="utf-8"))
        self.assertEqual(envelope["report"], server.result_response["results"][0]["report"])
        self.assertEqual(envelope["event_id"], "0")
        self.assertEqual(envelope["task_id"], "fixture-0")
        self.assertEqual(server.result_requests, [("fixture-0", "Bearer " + PUBLIC_KEY)])
        with patch.object(receiver.subprocess, "run") as spawn:
            client.run(once=True)
            spawn.assert_not_called()
        self.assertEqual(len(server.result_requests), 1)

    def test_notification_default_disabled(self):
        server, _, capture = self.notification_fixture()
        self.client(server).run(once=True)
        self.assertEqual(self.notification_state(), "not_configured")
        self.assertFalse(capture.exists())
        self.assertFalse(hasattr(server, "result_requests"))
        self.assertEqual(self.heartbeat()["notification"], "not_configured")

    def test_attention_suppressed_and_recovered_event_supported(self):
        server, command, capture = self.notification_fixture(status="attention")
        self.client(server, notify_command_json=command).run(once=True)
        self.assertEqual(self.notification_state(), "attention")
        self.assertFalse(capture.exists())
        event = fixture_events(1)[0]
        event.update(kind="task/report_recovered", event_id=str(server.events[0]["cursor"]),
                     cursor=server.events[0]["cursor"] + 100)
        server.events.append(event)
        server.result_response["results"][0]["status"] = "completed"
        self.client(server, notify_command_json=command).run(once=True)
        self.assertTrue(capture.exists())
        saved = json.loads((self.root / "notifications" / (event["event_id"] + ".json")).read_text())
        self.assertEqual(saved["state"], "confirmed")

    def test_unknown_outcomes_never_retry(self):
        server, command, _ = self.notification_fixture()
        for outcome in [subprocess.TimeoutExpired("fixture", 1),
                        subprocess.CompletedProcess([], 1, ""),
                        subprocess.CompletedProcess([], 0, '{"event_id":"0","task_id":"wrong"}'),
                        subprocess.CompletedProcess([], 0, '{"event_id":"wrong","task_id":"fixture-0"}'),
                        subprocess.CompletedProcess([], 0, 'not json')]:
            with self.subTest(outcome=type(outcome).__name__), tempfile.TemporaryDirectory() as root:
                client = receiver.Receiver(server.url, root, PUBLIC_KEY, notify_command_json=command)
                kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with patch.object(receiver.subprocess, "run", **kwargs) as spawn:
                    client.run(once=True)
                    self.assertFalse(spawn.call_args.kwargs["shell"])
                    self.assertEqual(json.loads((Path(root) / "notifications/0.json").read_text())["state"], "unknown")
                    client.run(once=True)
                    self.assertEqual(spawn.call_count, 1)

    def test_restart_after_commit_and_before_notify_recovers_once(self):
        server, command, capture = self.notification_fixture()
        client = self.client(server, notify_command_json=command)
        with patch.object(client, "notify_events", side_effect=RuntimeError("fixture crash")):
            with self.assertRaises(RuntimeError):
                client.run(once=True)
        self.assertEqual(self.saved_events(), server.events)
        client.run(once=True)
        self.assertTrue(capture.exists())
        self.assertEqual(self.notification_state(), "confirmed")

    def test_durable_claim_survives_crash_without_resend(self):
        server, command, capture = self.notification_fixture()
        client = self.client(server, notify_command_json=command)
        with patch.object(client, "fetch_result", side_effect=RuntimeError("fixture crash")):
            with self.assertRaises(RuntimeError):
                client.run(once=True)
        self.assertEqual(self.notification_state(), "claimed")
        client.run(once=True)
        self.assertFalse(capture.exists())
        self.assertEqual(self.notification_state(), "claimed")

    def test_real_command_timeout_nonzero_and_bad_ack(self):
        for code in ["import time; time.sleep(10)", "raise SystemExit(3)", "print('{}')"]:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root:
                server, _, _ = self.notification_fixture()
                command = Path(root) / "command.json"
                command.write_text(json.dumps([sys.executable, "-B", "-c", code]), encoding="utf-8")
                client = receiver.Receiver(server.url, root, PUBLIC_KEY,
                    notify_command_json=command, notify_timeout=0.2)
                client.run(once=True)
                self.assertEqual(json.loads((Path(root) / "notifications/0.json").read_text())["state"], "unknown")
                with patch.object(receiver.subprocess, "run") as spawn:
                    client.run(once=True)
                    spawn.assert_not_called()

    def test_spawn_only_after_committed_batch_and_unknown_claim(self):
        server, command, _ = self.notification_fixture()
        def spawn(*args, **kwargs):
            self.assertEqual(self.saved_events(), server.events)
            self.assertEqual(self.notification_state(), "unknown")
            envelope = json.loads(kwargs["input"])
            return subprocess.CompletedProcess(args[0], 0, json.dumps(envelope))
        with patch.object(receiver.subprocess, "run", side_effect=spawn):
            self.client(server, notify_command_json=command).run(once=True)
        self.assertEqual(self.notification_state(), "confirmed")

    def test_invalid_notification_config_rejected(self):
        server = self.server()
        command = self.root / "command.json"
        for value in [[], "echo unsafe", [""], ["ok", 42], ["ok\0"]]:
            with self.subTest(value=value):
                command.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaisesRegex(receiver.ReceiverError, "invalid_notify_command_config"):
                    self.client(server, notify_command_json=command)
        self.assertEqual(server.cursors, [])

    def test_wrong_result_identity_does_not_notify(self):
        server, command, capture = self.notification_fixture()
        server.result_response["results"][0]["file"] = "wrong"
        self.client(server, notify_command_json=command).run(once=True)
        self.assertEqual(self.notification_state(), "result_unavailable")
        self.assertFalse(capture.exists())

    def test_cli_once_with_public_existing_environment_reference(self):
        server = self.server()
        # Only a public fixture and the Windows runtime directory are passed.
        # Never copy the process environment, which might contain real secrets.
        environment = {"PUBLIC_RECEIVER_FIXTURE": PUBLIC_KEY}
        if os.name == "nt":
            environment["SystemRoot"] = os.environ["SystemRoot"]
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "run", "--url", server.url,
                                 "--state-dir", str(self.root), "--key-env", "PUBLIC_RECEIVER_FIXTURE", "--once"],
                                env=environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout + result.stderr, "")
        self.assertEqual(self.saved_events(), server.events)


if __name__ == "__main__":
    unittest.main()

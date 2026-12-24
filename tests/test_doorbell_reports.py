import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_reports as reports
import doorbell_queue_server as api
from chief_cat_doorbell import save


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "local-pending").mkdir()
        self.journal = self.root / "local-pending" / "task.json"
        save(self.journal, {"status": "running", "thread_id": "thread", "turn_id": "turn"})
        self.data = {"task_id": "task.json", "thread_id": "thread", "turn_id": "turn", "seq": 1, "status": "progress"}
        self.events = []

    def emit(self, *event):
        self.events.append(event)

    def accept(self, **changes):
        return reports.accept(self.root, {**self.data, **changes}, self.emit, clock=0)

    def stored(self):
        return json.loads((self.root / "task-reports" / "task.json").read_text(encoding="utf-8"))

    def test_binding_forgery_missing_and_terminal(self):
        for changes in ({"thread_id": "forged"}, {"turn_id": "forged"}, {"task_id": "missing.json"}):
            with self.assertRaises(reports.Conflict):
                self.accept(**changes)
        save(self.journal, {"status": "running", "thread_id": "thread"})
        with self.assertRaises(reports.Conflict):
            self.accept()
        for status in ("completed", "failed", "cancelled", "reviewed", "blocked"):
            save(self.journal, {"status": status, "thread_id": "thread", "turn_id": "turn"})
            with self.assertRaises(reports.Conflict):
                self.accept()
        save(self.journal, {"status": "running", "thread_id": "thread", "turn_id": "turn"})
        (self.root / "local-done").mkdir()
        save(self.root / "local-done" / "task.json", {})
        with self.assertRaises(reports.Conflict):
            self.accept()

    def test_length_redaction_and_no_wakeup(self):
        self.accept(text="x" * 200)
        with self.assertRaises(ValueError):
            self.accept(text="x" * 201)
        marker = "synthetic-sensitive-marker"
        value = self.accept(text=marker)
        self.assertTrue(value["untrusted"])
        self.assertTrue(value["requires_independent_evidence"])
        self.assertFalse(value["needs_attention"])
        self.assertEqual(self.events, [])
        for path in self.root.rglob("*.json"):
            self.assertNotIn(marker, path.read_text(encoding="utf-8"))
        self.assertNotIn(marker, json.dumps(value))
        for changes in ({"status": marker}, {"extra": marker}, {"status": []}):
            with self.assertRaises(ValueError) as caught:
                self.accept(**changes)
            self.assertNotIn(marker, str(caught.exception))

    def test_safe_structured_summary_appears_without_raw_text(self):
        report = self.accept(status="deviation", topic="finding", text="synthetic-private-note")
        self.assertEqual(report["summary"], "有新發現（自述，未核驗）")
        self.assertEqual(self.events[0][2]["summary"], report["summary"])
        self.assertNotIn("synthetic-private-note", json.dumps(self.events, ensure_ascii=False))
        self.accept(status="deviation", topic="milestone")
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.stored()["topic"], "finding")
        with self.assertRaises(ValueError):
            self.accept(seq=2, topic="unapproved literal")

    def test_merge_persists_and_flushes_last_after_restart(self):
        self.accept(status="blocked")
        reports.accept(self.root, {**self.data, "status": "decision", "seq": 2}, self.emit, clock=1)
        reports.accept(self.root, {**self.data, "status": "deviation", "seq": 3}, self.emit, clock=2)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.stored()["status"], "deviation")
        self.assertTrue(self.stored()["pending_attention"])
        reports.tick(self.root, self.emit, clock=30)
        reports.tick(self.root, self.emit, clock=31)
        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[-1][2]["status"], "deviation")

    def test_stale_once_unknown_not_running_and_late_trailing_flush(self):
        self.accept(status="blocked")
        reports.accept(self.root, {**self.data, "status": "decision", "seq": 2}, self.emit, clock=1)
        changed = reports.tick(self.root, self.emit, clock=121)
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["status"], "unknown")
        self.assertTrue(changed[0]["needs_attention"])
        self.assertEqual(self.events[-2][2]["status"], "decision")
        self.assertEqual(self.events[-1][1], "task/stale")
        self.assertEqual(self.events[-1][2]["status"], "unknown")
        event_count = len(self.events)
        self.assertEqual(reports.tick(self.root, self.emit, clock=122), [])
        self.assertEqual(self.stored()["status"], "unknown")
        self.assertEqual(len(self.events), event_count)
        self.accept()
        self.assertTrue(self.stored()["stale"])

    def test_missing_first_report_uses_scheduler_timestamp_stale_once(self):
        save(self.journal, {"status": "running", "thread_id": "thread", "turn_id": "turn",
                            "progress_at": "1970-01-01T00:00:01+00:00"})
        self.assertEqual(reports.tick(self.root, self.emit, clock=120), [])
        self.assertEqual(self.events, [])
        def durable_emit(task, kind, value):
            self.emit(task, kind, value)
            api.append_event(self.root, task, kind, value)
        changed = reports.tick(self.root, durable_emit, clock=121)
        journal_events = api.read_events(self.root, 0, 0)["events"]
        self.assertEqual(len(journal_events), 1)
        self.assertEqual(journal_events[0]["kind"], "task/stale")
        self.assertTrue(journal_events[0]["data"]["needs_attention"])
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["status"], "unknown")
        self.assertTrue(changed[0]["needs_attention"])
        self.assertTrue(self.stored()["stale"])
        self.assertEqual(self.events[0][1], "task/stale")
        self.assertEqual(reports.tick(self.root, self.emit, clock=300), [])
        self.assertEqual(len(self.events), 1)
        # A new independently bound turn starts a distinct silence interval.
        save(self.journal, {"status": "running", "thread_id": "thread", "turn_id": "next",
                            "progress_at": "1970-01-01T00:05:00+00:00"})
        self.assertEqual(reports.tick(self.root, self.emit, clock=419), [])
        self.assertEqual(len(reports.tick(self.root, self.emit, clock=420)), 1)
        self.assertEqual(len(self.events), 2)

    def test_bad_a_file_does_not_block_healthy_b_stale_and_alerts_once(self):
        for location in ("local-pending", "task-reports"):
            for failure in ("json", "key", "oserror"):
                with self.subTest(location=location, failure=failure), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "local-pending").mkdir()
                    (root / "task-reports").mkdir()
                    for name in ("a-sensitive-marker.json", "b.json"):
                        save(root / "local-pending" / name,
                             {"status": "running", "thread_id": "thread", "turn_id": "turn",
                              "progress_at": "1970-01-01T00:00:00+00:00"})
                    bad = root / location / "a-sensitive-marker.json"
                    if failure == "json":
                        bad.write_text("{synthetic-sensitive-marker", encoding="utf-8")
                    elif failure == "key":
                        if location == "local-pending":
                            # A storage reader surfacing missing required data.
                            pass
                        else:
                            save(bad, {"thread_id": "thread", "turn_id": "turn"})
                    before = bad.read_bytes() if bad.exists() else None
                    actual_read = reports.read
                    def read(path):
                        if path == bad:
                            if failure == "oserror":
                                raise OSError("synthetic-sensitive-marker/path")
                            if failure == "key" and location == "local-pending":
                                raise KeyError("synthetic-sensitive-marker")
                        return actual_read(path)
                    events = []
                    def emit(task, kind, value):
                        events.append((task, kind, value))
                        api.append_event(root, task, kind, value)
                    with patch.object(reports, "read", side_effect=read):
                        changed = reports.tick(root, emit, clock=120)
                        reports.tick(root, emit, clock=121)
                    stale = [event for event in events if event[1] == "task/stale"]
                    errors = [event for event in events if event[1] == "reporting/error"]
                    self.assertTrue(any(event[0] == "b.json" for event in stale))
                    self.assertTrue(any(value["task_id"] == "b.json" for value in changed))
                    self.assertEqual(len(errors), 1)
                    self.assertIsNone(errors[0][0])
                    self.assertEqual(errors[0][2]["status"], "unknown")
                    self.assertTrue(errors[0][2]["needs_attention"])
                    self.assertNotIn("sensitive-marker", json.dumps(errors))
                    self.assertNotIn(str(root), json.dumps(errors))
                    self.assertEqual(len(list((root / "report-file-errors").glob("*.json"))), 1)
                    if before is not None:
                        self.assertEqual(bad.read_bytes(), before)
                    recorded = api.read_events(root, 0, 0)["events"]
                    self.assertEqual(sum(e["kind"] == "reporting/error" for e in recorded), 1)

    def test_seq_positive_and_replay_never_refreshes_or_clears_stale(self):
        for seq in (None, 0, -1, True, "1", 1.0):
            with self.assertRaises(ValueError):
                self.accept(seq=seq)
        self.accept(seq=4)
        reports.tick(self.root, self.emit, clock=120)
        before = (self.root / "task-reports" / "task.json").read_bytes()
        for seq in (4, 3, 1):
            value = reports.accept(self.root, {**self.data, "seq": seq}, self.emit, clock=150)
            self.assertEqual(value["received_at"], 0)
            self.assertTrue(value["stale"])
            self.assertEqual((self.root / "task-reports" / "task.json").read_bytes(), before)
        value = reports.accept(self.root, {**self.data, "seq": 5}, self.emit, clock=151)
        self.assertEqual(value["max_seq"], 5)
        self.assertTrue(value["stale"])
        self.assertTrue(value["needs_attention"])
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(len(self.events), 1)

    def test_attention_tail_survives_progress_and_stays_unresolved(self):
        self.accept(status="blocked")
        reports.accept(self.root, {**self.data, "seq": 2, "status": "decision"}, self.emit, clock=1)
        value = reports.accept(self.root, {**self.data, "seq": 3}, self.emit, clock=2)
        self.assertTrue(value["pending_attention"])
        self.assertTrue(value["needs_attention"])
        self.assertEqual(value["attention_status"], "decision")
        self.assertEqual(value["status"], "decision")
        self.assertEqual(len(self.events), 1)
        reports.tick(self.root, self.emit, clock=30)
        self.assertEqual(self.events[-1][2]["attention_status"], "decision")
        self.assertFalse(self.stored()["pending_attention"])
        self.assertTrue(self.stored()["needs_attention"])
        report_id = self.events[-1][2]["report_id"]
        receipt = self.root / "report-event-receipts" / (report_id + ".json")
        self.assertEqual(json.loads(receipt.read_text())["report_id"], report_id)

    def test_uncertain_emission_claim_is_not_replayed_and_remains_unknown(self):
        attempts = []
        def fail_after_possible_emit(*args):
            attempts.append(args)
            receipt = self.root / "report-event-receipts" / (args[2]["report_id"] + ".json")
            self.assertEqual(json.loads(receipt.read_text())["delivery_status"], "unknown")
            raise OSError("synthetic-sensitive-marker")
        with self.assertRaises(OSError):
            reports.accept(self.root, {**self.data, "status": "blocked"}, fail_after_possible_emit, clock=0)
        report_id = attempts[0][2]["report_id"]
        receipt = self.root / "report-event-receipts" / (report_id + ".json")
        self.assertEqual(json.loads(receipt.read_text())["delivery_status"], "unknown")
        for clock in (30, 31):
            reports.tick(self.root, self.emit, clock=clock)
        self.assertEqual(self.events, [])
        self.assertEqual(self.stored()["status"], "unknown")
        self.assertEqual(self.stored()["delivery_status"], "unknown")
        self.assertTrue(self.stored()["pending_attention"])
        self.assertTrue(self.stored()["delivery_unknown"])
        # A different notification succeeding must not erase the uncertain result.
        reports.accept(self.root, {**self.data, "status": "decision", "seq": 2}, self.emit, clock=32)
        self.assertEqual(self.stored()["delivery_status"], "unknown")
        self.assertTrue(self.stored()["needs_attention"])
        self.assertTrue(self.stored()["pending_attention"])
        self.assertEqual(self.stored()["pending_events"][0]["report_id"], report_id)

    def test_seq_is_scoped_to_independently_bound_turn(self):
        self.accept(seq=9)
        save(self.journal, {"status": "running", "thread_id": "thread", "turn_id": "next"})
        with self.assertRaises(reports.Conflict):
            self.accept(seq=10)
        value = self.accept(seq=1, turn_id="next")
        self.assertEqual(value["max_seq"], 1)
        self.assertEqual(value["turn_id"], "next")

    def test_crash_after_local_receipt_does_not_emit_again(self):
        actual_save = reports.save
        def fail_final_report_save(path, value):
            if path.parent.name == "task-reports" and value.get("delivery_status") == "recorded_local":
                raise OSError("synthetic-sensitive-marker")
            actual_save(path, value)
        with patch.object(reports, "save", side_effect=fail_final_report_save):
            with self.assertRaises(OSError):
                self.accept(status="blocked")
        self.assertEqual(len(self.events), 1)
        reports.tick(self.root, self.emit, clock=30)
        self.assertEqual(len(self.events), 1)
        self.assertFalse(self.stored()["pending_attention"])
        self.assertEqual(self.stored()["delivery_status"], "recorded_local")

    def test_claim_with_torn_json_is_unknown_not_retried(self):
        def fail_emit(*args):
            raise OSError("test")
        with self.assertRaises(OSError):
            reports.accept(self.root, {**self.data, "status": "blocked"}, fail_emit, clock=0)
        receipt = next((self.root / "report-event-receipts").glob("*.json"))
        receipt.write_text("{", encoding="utf-8")
        reports.tick(self.root, self.emit, clock=30)
        self.assertEqual(self.events, [])
        self.assertEqual(self.stored()["delivery_status"], "unknown")
        self.assertEqual(self.stored()["status"], "unknown")

    def test_heartbeat_ticks_under_lock_while_drain_is_blocked(self):
        entered = threading.Event()
        heartbeat_during_drain = threading.Event()
        stopped = threading.Event()
        failures = []
        class FakeServer:
            def __init__(self, *args):
                pass
            def serve_forever(self, **kwargs):
                if not stopped.wait(6):
                    failures.append("server did not stop")
            def shutdown(self):
                stopped.set()
            def server_close(self):
                pass
        def blocked_drain(*args, mutation_lock, on_scan):
            entered.set()
            if not heartbeat_during_drain.wait(5):
                failures.append("no heartbeat tick during blocked drain")
        def observed_tick(root, emit):
            acquired = api.MUTATION_LOCK.acquire(blocking=False)
            if acquired:
                api.MUTATION_LOCK.release()
                failures.append("tick did not hold mutation lock")
            if entered.is_set():
                heartbeat_during_drain.set()
        with patch.object(api, "ThreadingHTTPServer", FakeServer), \
                patch("doorbell_scheduler.drain", side_effect=blocked_drain), \
                patch.object(reports, "tick", side_effect=observed_tick) as tick:
            api.serve(self.root, str(self.root), None, once=True)
        self.assertTrue(heartbeat_during_drain.is_set())
        self.assertGreaterEqual(tick.call_count, 1)
        self.assertEqual(failures, [])

    def test_heartbeat_errors_are_generic_persisted_and_rate_limited(self):
        stopped = threading.Event()
        clock = [0]
        writes = []
        errors = []
        tick_calls = []
        real_save = api.save
        class FakeServer:
            def __init__(self, *args):
                pass
            def serve_forever(self, **kwargs):
                stopped.wait(10)
            def shutdown(self):
                stopped.set()
            def server_close(self):
                pass
        def tracked_save(path, value):
            if path.name == "heartbeat.json":
                writes.append(value)
                clock[0] = (0, 2, 30, 60)[min(len(writes) - 1, 3)]
            real_save(path, value)
        def tick(*args):
            tick_calls.append(clock[0])
            if len(tick_calls) < 3:
                raise OSError("synthetic-sensitive-marker/path")
            stopped.set()
        def event(root, task, kind, value):
            errors.append((task, kind, value))
        with patch.object(api, "ThreadingHTTPServer", FakeServer), \
                patch("doorbell_scheduler.drain", side_effect=lambda *args, mutation_lock, on_scan: stopped.wait(9)), \
                patch.object(api, "save", side_effect=tracked_save), \
                patch.object(api.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(api, "append_event", side_effect=event), \
                patch.object(reports, "tick", side_effect=tick):
            api.serve(self.root, str(self.root), None, once=True)
        self.assertEqual(tick_calls, [0, 30, 60])
        self.assertGreaterEqual(len(writes), 4)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][1], "reporting/error")
        self.assertNotIn("synthetic-sensitive-marker", json.dumps(errors))
        error = json.loads((self.root / "reporting-error.json").read_text(encoding="utf-8"))
        self.assertEqual(error["status"], "unknown")
        self.assertTrue(error["needs_attention"])

    def test_listener_singleton_before_bind_and_release(self):
        calls = []
        def inside(*args):
            calls.append(args)
            self.assertTrue((self.root / "listener.lock").exists())
            with self.assertRaises(RuntimeError):
                api.serve(self.root, str(self.root), None, port=9877)
            return "served"
        with patch.object(api, "_serve", side_effect=inside) as inner:
            self.assertEqual(api.serve(self.root, str(self.root), None, port=9876), "served")
            self.assertEqual(inner.call_count, 1)  # Second port never reaches bind/body.
        with patch.object(api, "_serve", side_effect=ValueError("test failure")):
            with self.assertRaises(ValueError):
                api.serve(self.root, str(self.root), None)
        with patch.object(api, "_serve", return_value="released"):
            self.assertEqual(api.serve(self.root, str(self.root), None), "released")

    def test_endpoint_auth_and_safe_response(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), api.Handler)
        server.state_dir = self.root
        server.auth_verifier = "0" * 64  # Non-secret deliberately unusable test verifier.
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def post(data):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request("POST", "/task/progress", json.dumps(data), {"Content-Type": "application/json"})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        try:
            self.assertEqual(post(self.data)[0], 401)
            self.assertFalse((self.root / "task-reports").exists())
            with patch.object(api.Handler, "authorized", return_value=True):
                code, body = post({**self.data, "text": "synthetic-sensitive-marker"})
                self.assertEqual(code, 202)
                self.assertNotIn("synthetic-sensitive-marker", json.dumps(body))
                self.assertEqual(post({**self.data, "turn_id": "forged"})[0], 409)
                self.assertEqual(post({**self.data, "text": "x" * 201})[0], 400)
                for error in (OSError("synthetic-sensitive-marker/path"),
                              json.JSONDecodeError("synthetic-sensitive-marker", "", 0),
                              UnicodeError("synthetic-sensitive-marker"),
                              KeyError("synthetic-sensitive-marker")):
                    with patch.object(reports, "accept", side_effect=error):
                        code, body = post({**self.data, "seq": 2})
                    self.assertEqual(code, 503)
                    self.assertNotIn("synthetic-sensitive-marker", json.dumps(body))
                with patch.object(reports, "accept", side_effect=ValueError("synthetic-sensitive-marker")):
                    code, body = post(self.data)
                    self.assertEqual(code, 400)
                    self.assertNotIn("synthetic-sensitive-marker", json.dumps(body))
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    conn.request("POST", "/task/progress", "{", {"Content-Type": "application/json"})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 400)
                    self.assertEqual(json.loads(response.read())["error"], "進度請求格式無效")
                finally:
                    conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()


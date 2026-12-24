import builtins
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_queue_server as api
import doorbell_scheduler as scheduler


class PairingCodeTests(unittest.TestCase):
    def test_pairing_is_hidden_after_exchange_and_regeneration_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); verifier = root / "verifier.sha256"; verifier.write_text("a" * 64)
            first = api.issue_pairing(root)
            self.assertEqual(len(first["code"]), 6)
            self.assertFalse(api.pairing_status(root, "http://100.64.0.1:8766")["connected"])
            api.exchange_pairing(root, verifier, first["code"])
            self.assertEqual(len(api.load_auth_verifiers(verifier)[0]), 2)
            status = api.pairing_status(root, "http://100.64.0.1:8766")
            self.assertTrue(status["connected"])
            self.assertIsNone(status["code"])
            self.assertEqual(status["api_address"], "http://100.64.0.1:8766")
            second = api.issue_pairing(root, force=True)
            self.assertTrue(api.pairing_status(root, "http://100.64.0.1:8766")["connected"])
            with patch.object(api.time, "time", return_value=second["expires_at"] + 1):
                expired = api.pairing_status(root, "http://100.64.0.1:8766")
            self.assertTrue(expired["connected"])
            self.assertIsNone(expired["code"])
            self.assertFalse(expired.get("expired", False))

    def test_pairing_rejects_reuse_and_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); verifier = root / "verifier.sha256"; verifier.write_text("b" * 64 + "\n")
            code = api.issue_pairing(root)["code"]
            api.exchange_pairing(root, verifier, code)
            with self.assertRaises(ValueError): api.exchange_pairing(root, verifier, code)
            record = json.loads(api.pairing_record(root).read_text()); record.update(used=False, expires_at=0)
            api.save(api.pairing_record(root), record)
            with self.assertRaises(ValueError): api.exchange_pairing(root, verifier, code)


class QueueApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for key, value in (("STATE", self.root), ("QUEUE", self.root / "local-queue"), ("CWD", str(self.root))):
            patcher = patch.object(api, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), api.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(self, path, value):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request("POST", path, json.dumps(value).encode("utf-8"), {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def get(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_local_console_trust_is_read_only_and_not_on_main_listener(self):
        self.server.auth_verifier = "0" * 64
        headers = {"Sec-Fetch-Site": "same-origin", "X-Muse-Console": "local-read"}
        def request(method, path, extra=None):
            conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
            try:
                conn.request(method, path, "{}" if method == "POST" else None, {**headers, **(extra or {})})
                return conn.getresponse().status
            finally:
                conn.close()
        self.assertEqual(request("GET", "/status"), 401)
        self.server.local_console_trust = True
        self.assertEqual(request("GET", "/status"), 200)
        self.assertEqual(request("GET", "/status", {"Host": "not-local.example"}), 401)
        self.assertEqual(request("GET", "/status", {"Sec-Fetch-Site": "cross-site"}), 401)
        self.assertEqual(request("GET", "/events"), 401)
        self.assertEqual(request("POST", "/stop"), 401)

    def test_console_idle_stop_never_cancels_queued_work(self):
        code, submitted = self.post("/task", {"spec": "retain"})
        self.assertEqual(code, 200)
        self.assertEqual(self.post("/stop", {"idle_only": True})[0], 409)
        self.assertFalse((self.root / "STOP").exists())
        self.assertTrue((self.root / "local-queue" / submitted["queued"]).exists())

    def test_status_is_explicit_when_startup_has_no_desktop_context(self):
        with patch.dict("os.environ", {"CODEX_THREAD_ID": "", "CODEX_APP_TOOLS_PIPE_PATH": ""}):
            status, body = self.get("/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["desktop_tools"]["state"], "missing_desktop_context")
        self.assertFalse(body["desktop_tools"]["verified_connected"])

    def test_task_and_resume_explicitly_wake_idle_scheduler(self):
        self.server.scheduler_wakeup = threading.Event()
        self.assertEqual(self.post("/task", {"spec": "wake"})[0], 200)
        self.assertTrue(self.server.scheduler_wakeup.is_set())
        self.server.scheduler_wakeup.clear()
        self.assertEqual(self.post("/resume", {})[0], 202)
        self.assertTrue(self.server.scheduler_wakeup.is_set())

    def test_exact_result_bypasses_recent_limit(self):
        done = self.root / "local-done"
        done.mkdir()
        for i in range(105):
            api.save(done / f"{i:03}.json", {"status": "completed", "report": str(i)})
        status, recent = self.get("/results")
        self.assertEqual(status, 200)
        self.assertEqual(len(recent["results"]), 100)
        self.assertNotIn("000.json", [item["file"] for item in recent["results"]])
        status, exact = self.get("/results?task_id=000.json")
        self.assertEqual(status, 200)
        self.assertEqual(exact["results"], [{"file": "000.json", "status": "completed", "report": "0"}])
        self.assertEqual(self.get("/results?task_id=missing.json")[0], 404)
        for name in ("", "../000.json", "..%5C000.json"):
            self.assertEqual(self.get("/results?task_id=" + name)[0], 400)
        _, task = self.post("/task", {"spec": "not done"})
        self.assertEqual(self.get("/results?task_id=" + task["queued"])[0], 404)

    def test_queue_positions_and_blocking_identities(self):
        workspace = str(self.root)
        for directory in ("local-queue", "local-pending", "local-cancel"):
            (self.root / directory).mkdir()
        for name, priority in (("low.json", 0), ("high.json", 100)):
            api.save(self.root / "local-queue" / name,
                     {"spec": "x", "project": "p", "workspace": workspace,
                      "thread_id": "thread-a", "priority": priority})
        api.save(self.root / "local-pending" / "running.json",
                 {"status": "running", "project": "p", "workspace": workspace, "thread_id": "thread-a"})
        api.save(self.root / "local-cancel" / "low.json", {"time": "test"})
        status, value = self.get("/status")
        self.assertEqual(status, 200)
        queue = value["queue"]
        self.assertEqual([(x["task_id"], x["position"]) for x in queue], [("high.json", 1), ("low.json", 2)])
        self.assertEqual(queue[0]["project"], "p")
        self.assertEqual(queue[0]["workspace"], workspace)
        self.assertEqual(queue[0]["thread_id"], "thread-a")
        self.assertEqual({b["scope"] for b in queue[0]["blockers"]}, {"project", "session"})
        self.assertTrue(all(b["task_id"] == "running.json" for b in queue[0]["blockers"]))
        self.assertTrue(queue[1]["cancel_requested"])

    def test_archived_unknown_effects_remain_visible_until_reconciled(self):
        for directory in ("local-queue", "local-pending", "local-done"):
            (self.root / directory).mkdir(exist_ok=True)
        workspace = str(self.root)
        for name, project, cwd in (("same.json", "p", workspace),
                                   ("alias.json", "alias", workspace),
                                   ("independent.json", "other", str(self.root / "other"))):
            api.save(self.root / "local-queue" / name,
                     {"spec": "x", "project": project, "workspace": cwd})
        journal = {"status": "failed", "project": "p", "workspace": workspace,
                   "effects_unknown": True, "appserver_exited": True}
        evidence = self.root / "local-pending" / "old.json"
        api.save(evidence, journal)
        api.save(self.root / "local-done" / "old.json", journal)
        queue = {x["task_id"]: x for x in api.queue_visibility(self.root, workspace)}
        for name, scope in (("same.json", "project"), ("alias.json", "workspace")):
            self.assertEqual([(b["task_id"], b["scope"], b["reason"]) for b in queue[name]["blockers"]],
                             [("old.json", scope, "effects_unreconciled")])
        self.assertEqual(queue["independent.json"]["blockers"], [])
        api.save(evidence, {**journal, "effects_unknown": False})
        self.assertTrue(all(not x["blockers"] for x in api.queue_visibility(self.root, workspace)))

    def test_scheduler_health_requires_recent_work_not_just_a_live_thread(self):
        health = api.scheduler_health
        scan = (15, "scan-time")
        self.assertEqual(health(10, None, None, True, 11)["scheduler_state"], "starting")
        self.assertEqual(health(10, scan, None, True, 44)["scheduler_state"], "scanning")
        self.assertEqual(health(10, scan, "OSError", True, 44)["scheduler_state"], "degraded")
        self.assertEqual(health(10, scan, None, True, 45)["scheduler_state"], "stalled")
        self.assertEqual(health(10, scan, None, False, 16)["scheduler_state"], "stopped")
        self.assertEqual(health(10, scan, None, True, 45)["scheduler_last_scan_at"], "scan-time")

    def test_merge_is_idempotent_and_rejects_claimed_or_cancelled(self):
        _, queued = self.post("/task", {"spec": "original"})
        name = queued["queued"]
        body = {"task_id": name, "text": "addition", "request_id": "merge-1"}
        self.assertEqual(self.post("/merge", body)[0], 200)
        self.assertTrue(self.post("/merge", body)[1]["duplicate"])
        self.assertEqual(self.post("/merge", {**body, "text": "different"})[0], 409)
        task = json.loads((self.root / "local-queue" / name).read_text(encoding="utf-8"))
        self.assertEqual(task["spec"], "original\n\naddition")
        (self.root / "local-pending").mkdir()
        api.save(self.root / "local-pending" / name, {"status": "running"})
        self.assertEqual(self.post("/merge", {**body, "request_id": "merge-2"})[0], 409)
        _, queued = self.post("/task", {"spec": "cancel me"})
        name = queued["queued"]
        status, response = self.post("/cancel", {"task_id": name})
        self.assertEqual(status, 202)
        self.assertTrue(response["cancel_requested"])
        self.assertFalse(response["terminal"])
        self.assertEqual(self.post("/merge", {**body, "task_id": name})[0], 409)

    def test_merge_and_cancel_after_scan_are_rechecked_before_claim(self):
        for action in ("merge", "cancel"):
            with self.subTest(action=action):
                _, queued = self.post("/task", {"spec": action, "project": action})
                name = queued["queued"]
                scanned, resume = threading.Event(), threading.Event()
                failures = []
                def sorted_gate(values, *args, **kwargs):
                    result = builtins.sorted(values, *args, **kwargs)
                    if result and isinstance(result[0], tuple) and not scanned.is_set():
                        scanned.set()
                        if not resume.wait(3):
                            raise AssertionError("API did not release candidate scan")
                    return result
                def run():
                    try:
                        scheduler.drain({"workspace": str(self.root)}, self.root / "state.json")
                    except BaseException as exc:
                        failures.append(exc)
                with patch.object(scheduler, "sorted", side_effect=sorted_gate, create=True), \
                        patch.object(scheduler, "Client"), \
                        patch.object(scheduler.shutil, "which", return_value="codex"), \
                        patch.object(scheduler, "dispatch", return_value={"exit_code": 0, "report": "ok"}) as dispatch, \
                        patch.object(scheduler, "schedule_toast"):
                    worker = threading.Thread(target=run, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(scanned.wait(3))
                        payload = {"task_id": name}
                        if action == "merge":
                            payload.update(text="new spec", request_id="race-1")
                        self.assertIn(self.post("/" + action, payload)[0], (200, 202))
                    finally:
                        resume.set()
                        worker.join(5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(failures, [])
                    result = json.loads((self.root / "local-done" / name).read_text(encoding="utf-8"))
                    if action == "merge":
                        dispatch.assert_called_once()
                        self.assertEqual(dispatch.call_args.args[3], "merge\n\nnew spec")
                        self.assertEqual(result["request"]["spec"], "merge\n\nnew spec")
                    else:
                        dispatch.assert_not_called()
                        self.assertEqual(result["status"], "cancelled")
                    dispatch.reset_mock()
                    scheduler.drain({"workspace": str(self.root)}, self.root / "state.json")
                    dispatch.assert_not_called()

    def test_scheduler_picks_up_task_after_initially_missing_queue(self):
        state = {"workspace": str(self.root), "local_bridge": True}
        path = self.root / "bridge-state.json"
        with patch.object(scheduler, "Client") as client, \
                patch.object(scheduler.shutil, "which", return_value="codex"), \
                patch.object(scheduler, "dispatch", return_value={
                    "status": "completed", "exit_code": 0, "report": "isolated test"
                }) as dispatch, patch.object(scheduler, "schedule_toast"):
            self.assertFalse(scheduler.drain(state, path))
            client.assert_not_called()
            status, queued = self.post("/task", {"spec": "arrived after idle"})
            self.assertEqual(status, 200)
            self.assertTrue(scheduler.drain(state, path))
            dispatch.assert_called_once()
            result = json.loads((self.root / "local-done" / queued["queued"]).read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["request"]["spec"], "arrived after idle")

    def test_scheduler_picks_up_new_task_after_previous_queue_drained(self):
        state = {"workspace": str(self.root), "local_bridge": True}
        path = self.root / "bridge-state.json"
        with patch.object(scheduler, "Client"), \
                patch.object(scheduler.shutil, "which", return_value="codex"), \
                patch.object(scheduler, "dispatch", side_effect=lambda *args, **kwargs: {
                    "status": "completed", "exit_code": 0, "report": "isolated test"
                }) as dispatch, patch.object(scheduler, "schedule_toast"):
            names = []
            for spec in ("first task", "new task after queue drained"):
                status, queued = self.post("/task", {"spec": spec})
                self.assertEqual(status, 200)
                names.append(queued["queued"])
                self.assertTrue(scheduler.drain(state, path))
                result = json.loads((self.root / "local-done" / queued["queued"]).read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["request"]["spec"], spec)
                # A cleanup scan can remove completed queue files; the following
                # idle scan must not prevent a later submission from running.
                scheduler.drain(state, path)
                self.assertFalse(list((self.root / "local-queue").glob("*.json")))
                self.assertFalse(scheduler.drain(state, path))
            self.assertEqual(len(set(names)), 2)
            self.assertEqual(dispatch.call_count, 2)
            self.assertEqual([call.args[3] for call in dispatch.call_args_list],
                             ["first task", "new task after queue drained"])

    def test_stale_native_attention_blocks_after_idle_until_receipt_reconciled(self):
        state = {"workspace": str(self.root), "local_bridge": True}
        path = self.root / "bridge-state.json"
        registry = self.root / "appserver-projects.json"
        projects = {"muse": {
            "workspace": scheduler.workspace_key(str(self.root)),
            "thread_id": "isolated-old-thread",
            "native_submission": {
                "submission_id": "isolated-old-task.json",
                "client_id": "isolated-old-client",
                "thread_id": "isolated-old-thread",
                "turn_id": "isolated-old-turn",
                "state": "attention",
            },
        }}
        api.save(registry, projects)
        with patch.object(scheduler, "Client") as client, \
                patch.object(scheduler.shutil, "which", return_value="codex"), \
                patch.object(scheduler, "dispatch", return_value={
                    "status": "completed", "exit_code": 0, "report": "isolated test"
                }) as dispatch, patch.object(scheduler, "schedule_toast"):
            self.assertFalse(scheduler.drain(state, path))
            status, queued = self.post("/task", {"spec": "new task", "project": "muse"})
            self.assertEqual(status, 200)
            # Each call reloads the persisted registry, just as a restarted
            # resident would. No app-server read is attempted before this gate.
            for _ in range(2):
                self.assertFalse(scheduler.drain(dict(state), path))
            client.assert_not_called()
            dispatch.assert_not_called()
            self.assertTrue((self.root / "local-queue" / queued["queued"]).exists())
            self.assertFalse((self.root / "local-pending" / queued["queued"]).exists())
            self.assertFalse((self.root / "local-done" / queued["queued"]).exists())
            self.assertEqual(json.loads(registry.read_text(encoding="utf-8")), projects)
            status, value = self.get("/status")
            self.assertEqual(status, 200)
            item = next(item for item in value["queue"] if item["task_id"] == queued["queued"])
            self.assertIn("project_binding", {blocker["scope"] for blocker in item["blockers"]})

            # Simulate a separately verified reconciliation, NOT an automatic
            # unlock based on elapsed time or a local completed-task file.
            projects["muse"]["native_submission"]["state"] = "completed"
            api.save(registry, projects)
            self.assertTrue(scheduler.drain(state, path))
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args[3], "new task")
            result = json.loads((self.root / "local-done" / queued["queued"]).read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "completed")
            scheduler.drain(state, path)
            self.assertEqual(dispatch.call_count, 1)

    def test_resident_scheduler_repolls_after_empty_queue_without_restart(self):
        # Exercise the actual resident worker, not just repeated direct drain()
        # calls. Only temporary files and a new ephemeral loopback port are used.
        idle, bound, completed = threading.Event(), threading.Event(), threading.Event()
        servers, failures = [], []
        real_drain = scheduler.drain

        def server_factory(*args, **kwargs):
            server = ThreadingHTTPServer(*args, **kwargs)
            servers.append(server)
            bound.set()
            return server

        def drain(*args, **kwargs):
            handled = real_drain(*args, **kwargs)
            if not handled:
                idle.set()
            if list((self.root / "local-done").glob("*.json")):
                completed.set()
            return handled

        def run():
            try:
                api.serve(self.root, str(self.root), None, port=0)
            except BaseException as exc:
                failures.append(exc)

        with patch.object(api, "ThreadingHTTPServer", side_effect=server_factory), \
                patch.object(scheduler, "drain", side_effect=drain) as scans, \
                patch.object(scheduler, "Client"), \
                patch.object(scheduler.shutil, "which", return_value="codex"), \
                patch.object(scheduler, "dispatch", return_value={
                    "status": "completed", "exit_code": 0, "report": "isolated test"
                }) as dispatch, patch.object(scheduler, "schedule_toast"), \
                patch("doorbell_reports.tick"):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            try:
                self.assertTrue(bound.wait(3), failures)
                self.assertTrue(idle.wait(3), failures)
                self.assertTrue(worker.is_alive())
                dispatch.assert_not_called()
                connection = http.client.HTTPConnection("127.0.0.1", servers[0].server_port, timeout=3)
                try:
                    connection.request("POST", "/task", json.dumps({"spec": "arrived after resident idle"}),
                                       {"Content-Type": "application/json"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    queued = json.loads(response.read())
                finally:
                    connection.close()
                self.assertTrue(completed.wait(6), failures)
                self.assertTrue(worker.is_alive(), "resident stopped after an idle scan")
                self.assertGreaterEqual(scans.call_count, 2)
                dispatch.assert_called_once()
                result = json.loads((self.root / "local-done" / queued["queued"]).read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["request"]["spec"], "arrived after resident idle")
            finally:
                # This STOP belongs exclusively to this test's temporary root.
                (self.root / "STOP").touch()
                worker.join(8)
                if worker.is_alive() and servers:
                    servers[0].shutdown()
                    worker.join(5)
            self.assertFalse(worker.is_alive(), "isolated resident did not stop")
            self.assertEqual(failures, [])

    def test_task_fields_and_durable_idempotent_cancel(self):
        status, result = self.post("/task", {"spec": "hello", "workspace": str(self.root), "project": "a", "priority": 100})
        self.assertEqual(status, 200)
        name = result["queued"]
        value = json.loads((self.root / "local-queue" / name).read_text(encoding="utf-8"))
        self.assertEqual(value["priority"], 100)
        for _ in range(2):
            self.assertEqual(self.post("/cancel", {"task_id": name})[0], 202)
        self.assertTrue((self.root / "local-cancel" / name).exists())

    def test_invalid_requests_do_not_enter_queue(self):
        for value in ([], {"spec": ""}, {"spec": "x", "priority": 101},
                      {"spec": "x", "priority": True}, {"spec": "x", "workspace": "relative"}):
            self.assertEqual(self.post("/task", value)[0], 400)
        self.assertFalse((self.root / "local-queue").exists())

    def test_cancel_rejects_traversal_missing_and_completed_task(self):
        for name in ("../state.json", "..\\state.json", "", 1):
            self.assertEqual(self.post("/cancel", {"task_id": name})[0], 400)
        self.assertEqual(self.post("/cancel", {"task_id": "missing.json"})[0], 404)
        status, result = self.post("/task", {"spec": "x"})
        done = self.root / "local-done"
        done.mkdir()
        (done / result["queued"]).write_text("{}", encoding="utf-8")
        self.assertEqual(self.post("/cancel", {"task_id": result["queued"]})[0], 409)

    def setup_desktop_task(self):
        (self.root / "local-pending").mkdir(exist_ok=True)
        api.save(self.root / "local-pending" / "sample.json", {
            "status": "running", "transport": "native_queue", "thread_id": "test-thread", "turn_id": "test-turn"})
        api.save(self.root / "desktop-tools.json", {"server": "explicit-test-server"})
        return {"task_id": "sample.json", "correction_id": "c1", "text": "new direction", "risk": "low"}

    def test_desktop_correction_receipt_ack_and_no_replay(self):
        data = self.setup_desktop_task()
        with patch("doorbell_desktop.correct_running_turn", return_value={"state": "sent_unconfirmed", "same_turn": True, "model_ack": False}) as send, patch("doorbell_desktop.correction_ack", side_effect=[False, True]):
            status, result = self.post("/steer", data)
            self.assertEqual(status, 202)
            self.assertFalse(result["model_ack"])
            status, result = self.post("/steer", data)
            self.assertEqual(status, 200)
            self.assertTrue(result["model_ack"])
            self.assertEqual(self.post("/steer", data)[0], 200)
            send.assert_called_once()
        self.assertEqual(self.post("/steer", {**data, "text": "different"})[0], 409)

    def test_next_turn_ack_is_not_reported_as_same_turn(self):
        data = self.setup_desktop_task()
        with patch("doorbell_desktop.correct_running_turn", return_value={"state": "different_turn_unconfirmed", "receipt_turn_id": "next", "same_turn": False}) as send, patch("doorbell_desktop.correction_ack", side_effect=[False, True]) as ack:
            self.assertEqual(self.post("/steer", data)[0], 202)
            status, result = self.post("/steer", data)
            self.assertEqual(status, 200)
            self.assertEqual(result["state"], "different_turn_acknowledged")
            self.assertFalse(result["same_turn"])
            self.assertEqual(result["ack_turn_id"], "next")
            self.assertEqual(ack.call_args.args[2], "next")
            send.assert_called_once()

    def test_unknown_correction_is_not_retried(self):
        data = self.setup_desktop_task()
        with patch("doorbell_desktop.correct_running_turn", side_effect=RuntimeError("private failure")) as send:
            for _ in range(2):
                status, result = self.post("/steer", data)
                self.assertEqual(status, 202)
                self.assertEqual(result["state"], "delivery_unknown")
                self.assertNotIn("private", str(result))
            send.assert_called_once()

    def test_correction_risk_and_three_attempt_limit(self):
        data = self.setup_desktop_task()
        self.assertEqual(self.post("/steer", {**data, "risk": "high"})[0], 409)
        with patch("doorbell_desktop.correct_running_turn", return_value={"state": "not_sent"}) as send:
            for i in range(3):
                self.assertEqual(self.post("/steer", {**data, "correction_id": f"c{i}"})[0], 409)
            self.assertEqual(self.post("/steer", {**data, "correction_id": "c4"})[0], 409)
            self.assertEqual(send.call_count, 3)

    def test_correction_ipc_does_not_hold_queue_lock(self):
        data = self.setup_desktop_task()
        def check(*args):
            acquired = api.MUTATION_LOCK.acquire(blocking=False)
            self.assertTrue(acquired)
            if acquired:
                api.MUTATION_LOCK.release()
            return {"state": "not_sent"}
        with patch("doorbell_desktop.correct_running_turn", side_effect=check):
            self.assertEqual(self.post("/steer", data)[0], 409)

    def test_desktop_new_is_durable_and_does_not_claim_owner_input(self):
        api.save(self.root / "desktop-tools.json", {"server": "explicit-test-server"})
        data = {"request_id": "new1", "confirmed": True, "prompt": "safe test", "model": "test-model", "thinking": "low", "target": {"type": "projectless", "directoryName": "disposable-test"}}
        def create(*args):
            saved = json.loads((self.root / "desktop-created" / "new1.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "claimed_unknown")
            return {"threadId": "test-new"}
        with patch("doorbell_desktop.tool_json", side_effect=create) as call:
            status, result = self.post("/desktop/new", data)
            self.assertEqual(status, 200)
            self.assertFalse(result["owner_input_verified"])
            self.assertFalse(result["permission_equivalence_verified"])
            self.assertEqual(self.post("/desktop/new", data)[0], 200)
            call.assert_called_once()
        self.assertEqual(self.post("/desktop/new", {**data, "prompt": "different"})[0], 409)

    def test_desktop_new_unknown_does_not_replay(self):
        api.save(self.root / "desktop-tools.json", {"server": "explicit-test-server"})
        data = {"request_id": "new1", "confirmed": True, "prompt": "safe test", "model": "test-model", "thinking": "low", "target": {"type": "projectless", "directoryName": "disposable-test"}}
        with patch("doorbell_desktop.tool_json", side_effect=RuntimeError("unconfirmed")) as call:
            for _ in range(2):
                receipt = self.post("/desktop/new", data)[1]
                self.assertEqual(receipt["state"], "creation_unknown")
                self.assertEqual(receipt["error_type"], "RuntimeError")
                self.assertEqual(receipt["error_reason"], "create_thread_receipt_unverified")
            call.assert_called_once()

    def test_desktop_new_rejects_worktree_and_missing_owner_confirmation(self):
        data = {"request_id": "new1", "confirmed": True, "prompt": "safe test", "model": "test-model", "thinking": "low", "target": {"type": "project", "projectId": "test", "environment": {"type": "worktree"}}}
        self.assertEqual(self.post("/desktop/new", data)[0], 400)
        self.assertEqual(self.post("/desktop/new", {**data, "confirmed": False})[0], 409)


if __name__ == "__main__":
    unittest.main()

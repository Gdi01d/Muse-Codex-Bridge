"""Deterministic scheduler acceptance tests; no Codex model or external writes."""
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chief_cat_doorbell as bell
import doorbell_scheduler as scheduler
import doorbell_appserver as app


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        toast_patch = patch.object(scheduler, "schedule_toast")
        self.toast = toast_patch.start()
        self.addCleanup(toast_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "state.json"
        self.state = {"workspace": str(self.root)}
        (self.root / "local-queue").mkdir()
        self.a = self.root / "a"
        self.b = self.root / "b"
        self.a.mkdir()
        self.b.mkdir()

    def task(self, name, project="a", workspace=None, **extra):
        value = {"project": project, "workspace": str(workspace or self.a), "spec": name, **extra}
        bell.save(self.root / "local-queue" / (name + ".json"), value)

    def result(self, name):
        return json.loads((self.root / "local-done" / (name + ".json")).read_text(encoding="utf-8"))

    def run_queue(self, dispatch):
        with patch.object(scheduler, "Client") as client, patch.object(scheduler, "dispatch", side_effect=dispatch), patch.object(scheduler.shutil, "which", return_value="codex"):
            scheduler.drain(self.state, self.path)
            return client

    @staticmethod
    def success():
        return {"exit_code": 0, "thread_id": "id", "report": "ok"}

    def writer_task(self):
        self.state["local_bridge"] = True
        self.task("01", thread_id="bound", mode="existing", timeout=30)

    @staticmethod
    def busy():
        return app.RPCError("thread/resume", {"code": -32600,
            "message": "thread bound already has an active writer"})

    def run_modern(self, execute):
        if isinstance(execute, dict):
            result = execute
            execute = lambda *args, **kwargs: dict(result)
        with patch.object(scheduler, "Client") as client, \
                patch.object(scheduler, "dispatch", side_effect=execute) as dispatched, \
                patch.object(scheduler.shutil, "which", return_value="codex"):
            scheduler.drain(self.state, self.path)
            return client, dispatched

    def make_wait_due(self, **changes):
        path = self.root / "local-pending/01.json"
        journal = json.loads(path.read_text(encoding="utf-8"))
        bell.save(path, {**journal, "next_retry_at": 0, **changes})

    def test_writer_wait_is_durable_then_resumes_same_task_once(self):
        self.writer_task()
        client, dispatched = self.run_modern(self.busy())
        self.assertFalse((self.root / "local-done/01.json").exists())
        self.assertTrue((self.root / "local-queue/01.json").exists())
        journal = json.loads((self.root / "local-pending/01.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "waiting_writer")
        self.assertFalse(journal["effects_unknown"])
        client.return_value.close.assert_called_once()
        _, dispatched = self.run_modern(RuntimeError("must not run before due"))
        dispatched.assert_not_called()
        self.make_wait_due()
        _, dispatched = self.run_modern({**self.success(), "thread_id": "bound"})
        dispatched.assert_called_once()
        self.assertEqual(dispatched.call_args.kwargs["selected_thread_id"], "bound")
        self.assertEqual(dispatched.call_args.kwargs["submission_id"], "01.json")
        self.assertEqual(self.result("01")["status"], "done")
        _, dispatched = self.run_modern(RuntimeError("must not replay"))
        dispatched.assert_not_called()

    def test_writer_wait_releases_slot_for_independent_project(self):
        self.writer_task()
        self.task("02", project="b", workspace=self.b)
        def execute(*args, **kwargs):
            if args[2] == "a":
                raise self.busy()
            return self.success()
        self.run_modern(execute)
        self.assertEqual(self.result("02")["status"], "done")
        self.assertFalse((self.root / "local-done/01.json").exists())

    def test_writer_wait_cancel_finishes_without_retry_even_when_paused(self):
        self.writer_task()
        self.run_modern(self.busy())
        bell.save(self.root / "PAUSE", {})
        (self.root / "local-cancel").mkdir(exist_ok=True)
        bell.save(self.root / "local-cancel/01.json", {})
        _, dispatched = self.run_modern(RuntimeError("cancel must not resume"))
        dispatched.assert_not_called()
        self.assertEqual(self.result("01")["status"], "cancelled")
        self.assertFalse((self.root / "local-queue/01.json").exists())

    def assert_writer_terminal(self, status="blocked", retries=0):
        result = self.result("01")
        self.assertEqual(result["status"], status)
        if status == "blocked":
            self.assertEqual(result["reason"], "writer_timeout")
        self.assertEqual(result["thread_id"], "bound")
        self.assertEqual(result["retries"], retries)
        self.assertEqual(result["last_error"], str(self.busy()))
        self.assertFalse(result["effects_unknown"])
        self.assertTrue(result["appserver_exited"])
        self.assertEqual(result["request"], {"project": "a", "workspace": str(self.a),
            "spec": "01", "thread_id": "bound", "mode": "existing", "timeout": 30})
        self.assertFalse((self.root / "local-queue/01.json").exists())
        journal = json.loads((self.root / "local-pending/01.json").read_text(encoding="utf-8"))
        for key in ("status", "thread_id", "retries", "last_error", "writer_deadline", "effects_unknown"):
            self.assertEqual(journal[key], result[key])
        events = [json.loads(line) for line in
                  (self.root / "events/stream.jsonl").read_text(encoding="utf-8").splitlines()]
        completed = [event for event in events
                     if event["task_id"] == "01.json" and event["kind"] == "task/completed"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["data"]["status"], status)
        if status == "blocked":
            self.assertEqual(completed[0]["data"]["reason"], "writer_timeout")
        return result

    def test_writer_deadline_archives_before_next_retry_and_only_once(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.make_wait_due(writer_deadline=0, next_retry_at=time.time() + 3600)
        for _ in range(3):
            _, dispatched = self.run_modern(RuntimeError("deadline must stop retry"))
            dispatched.assert_not_called()
            self.assert_writer_terminal()
        self.assertEqual(self.result("01")["writer_deadline"], 0)

    def test_writer_retry_limit_archives_before_future_deadline(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.assertEqual(scheduler.WRITER_RETRY_LIMIT, 26)
        self.make_wait_due(retries=26, writer_deadline=time.time() + 3600)
        _, dispatched = self.run_modern(RuntimeError("retry limit must stop dispatch"))
        dispatched.assert_not_called()
        self.assert_writer_terminal(retries=26)

    def test_last_busy_retry_archives_immediately_after_child_exit(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.make_wait_due(retries=25)
        client, dispatched = self.run_modern(self.busy())
        dispatched.assert_called_once()
        client.return_value.close.assert_called_once()
        self.assert_writer_terminal(retries=26)

    def test_busy_crossing_deadline_archives_without_waiting_for_next_drain(self):
        self.writer_task()
        def execute(*args, **kwargs):
            self.make_wait_due(writer_deadline=0)
            raise self.busy()
        client, dispatched = self.run_modern(execute)
        dispatched.assert_called_once()
        client.return_value.close.assert_called_once()
        self.assert_writer_terminal()

    def test_legacy_attention_retries26_archives_even_paused_and_without_cancel(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.make_wait_due(status="writer_attention", stage="thread/writer_attention", retries=26,
                           writer_deadline=time.time() + 3600)
        bell.save(self.root / "PAUSE", {})
        for _ in range(3):
            _, dispatched = self.run_modern(RuntimeError("legacy attention must not retry"))
            dispatched.assert_not_called()
            self.assert_writer_terminal(retries=26)

    def test_legacy_attention_below_retry_limit_also_archives(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.make_wait_due(status="writer_attention", retries=3,
                           writer_deadline=time.time() + 3600)
        _, dispatched = self.run_modern(RuntimeError("legacy attention must not restart"))
        dispatched.assert_not_called()
        self.assert_writer_terminal(retries=3)

    def test_writer_deadline_archives_even_paused(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.make_wait_due(writer_deadline=0)
        bell.save(self.root / "PAUSE", {})
        _, dispatched = self.run_modern(RuntimeError("pause must not prevent expiry"))
        dispatched.assert_not_called()
        self.assert_writer_terminal()

    def test_cancel_and_stop_win_over_writer_timeout_and_legacy_attention(self):
        self.writer_task()
        self.run_modern(self.busy())
        original = json.loads((self.root / "local-pending/01.json").read_text(encoding="utf-8"))
        # Distinct task IDs exercise every combination without removing durable results.
        for index, (status, control) in enumerate((status, control)
                for status in ("waiting_writer", "writer_attention")
                for control in ("cancel", "STOP")):
            with self.subTest(status=status, control=control):
                name = "cancel-" + str(index)
                self.task(name, thread_id="bound", mode="existing")
                bell.save(self.root / "local-pending" / (name + ".json"),
                          {**original, "status": status, "writer_deadline": 0, "retries": 26})
                if control == "cancel":
                    bell.save(self.root / "local-cancel" / (name + ".json"), {})
                else:
                    bell.save(self.root / "STOP", {})
                bell.save(self.root / "PAUSE", {})
                _, dispatched = self.run_modern(RuntimeError("cancel must not redispatch"))
                dispatched.assert_not_called()
                result = self.result(name)
                self.assertEqual(result["status"], "cancelled")
                self.assertNotIn("reason", result)
                self.assertEqual(result["retries"], 26)
                self.assertEqual(result["thread_id"], "bound")
                self.assertFalse(result["effects_unknown"])
                self.assertFalse((self.root / "local-queue" / (name + ".json")).exists())
                if control == "STOP":
                    (self.root / "STOP").unlink()

    def test_writer_timeout_allows_already_queued_same_project_to_run(self):
        self.writer_task()
        self.run_modern(self.busy())
        self.make_wait_due(status="writer_attention", retries=26)
        self.task("02", thread_id="bound", mode="existing")
        _, dispatched = self.run_modern({**self.success(), "thread_id": "bound"})
        dispatched.assert_called_once()
        self.assertEqual(dispatched.call_args.args[3], "02")
        self.assert_writer_terminal(retries=26)
        self.assertEqual(self.result("02")["status"], "done")
        _, dispatched = self.run_modern(RuntimeError("terminal must not replay"))
        dispatched.assert_not_called()
        self.assert_writer_terminal(retries=26)

    def test_retry_preserves_original_absolute_deadline_and_thread(self):
        self.writer_task()
        self.run_modern(self.busy())
        deadline = time.time() + 3600
        self.make_wait_due(writer_deadline=deadline, retries=24)
        _, dispatched = self.run_modern(self.busy())
        dispatched.assert_called_once()
        self.assertEqual(dispatched.call_args.kwargs["selected_thread_id"], "bound")
        journal = json.loads((self.root / "local-pending/01.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "waiting_writer")
        self.assertEqual(journal["writer_deadline"], deadline)
        self.assertEqual(journal["retries"], 25)
        self.assertFalse((self.root / "local-done/01.json").exists())

    def test_queued_new_mode_blocks_without_dispatch(self):
        self.state["local_bridge"] = True
        self.task("01", mode="new")
        client, dispatched = self.run_modern(self.success())
        client.assert_not_called()
        dispatched.assert_not_called()
        self.assertEqual(self.result("01")["reason"], "desktop_owner_required")
        self.assertFalse((self.root / "appserver-projects.json").exists())

    def test_unknown_effects_or_live_child_are_not_archived_or_retried(self):
        self.writer_task()
        self.run_modern(self.busy())
        original = json.loads((self.root / "local-pending/01.json").read_text(encoding="utf-8"))
        self.task("02", thread_id="bound", mode="existing")
        for changes in ({"status": "effects_running"}, {"status": "running"},
                        {"effects_unknown": True}, {"effects_running": True},
                        {"appserver_exited": False}):
            with self.subTest(changes=changes):
                journal = {**original, "status": "writer_attention", "writer_deadline": 0,
                           "next_retry_at": 0, "retries": 26, **changes}
                bell.save(self.root / "local-pending/01.json", journal)
                bell.save(self.root / "local-cancel/01.json", {})
                _, dispatched = self.run_modern(RuntimeError("unknown effects must not replay"))
                dispatched.assert_not_called()
                self.assertFalse((self.root / "local-done/01.json").exists())
                self.assertTrue((self.root / "local-queue/01.json").exists())
                self.assertTrue((self.root / "local-queue/02.json").exists())
                self.assertEqual(json.loads((self.root / "local-pending/01.json").read_text(
                    encoding="utf-8")), journal)

    def test_busy_child_must_exit_before_terminal_or_same_project_slot_release(self):
        self.writer_task()
        self.task("02", thread_id="bound", mode="existing")
        closing = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        failures = queue.Queue()
        def execute(client, workspace, project, spec, *args, **kwargs):
            if spec == "01":
                self.make_wait_due(writer_deadline=0)
                raise self.busy()
            second_started.set()
            return {**self.success(), "thread_id": "bound"}
        with patch.object(scheduler, "Client") as client, \
                patch.object(scheduler, "dispatch", side_effect=execute), \
                patch.object(scheduler.shutil, "which", return_value="codex"):
            def close():
                if not closing.is_set():
                    closing.set()
                    if not release.wait(timeout=3):
                        raise AssertionError("test did not release child close")
            client.return_value.close.side_effect = close
            def drain():
                try:
                    scheduler.drain(self.state, self.path)
                except BaseException as exc:
                    failures.put(exc)
            thread = threading.Thread(target=drain)
            thread.start()
            try:
                self.assertTrue(closing.wait(timeout=3))
                self.assertFalse((self.root / "local-done/01.json").exists())
                self.assertFalse(second_started.is_set())
                self.assertEqual(client.call_count, 1)
            finally:
                release.set()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            if not failures.empty():
                raise failures.get()
        self.assertTrue(second_started.is_set())
        self.assert_writer_terminal()
        self.assertEqual(self.result("02")["status"], "done")

    def test_windows_prefers_native_codex_exe(self):
        self.writer_task()
        windows = SimpleNamespace(name="nt", path=scheduler.os.path, fsync=scheduler.os.fsync)
        native = r"C:\native\codex.exe"
        with patch.object(scheduler, "os", windows), \
                patch.object(scheduler.shutil, "which", return_value=native) as which:
            with patch.object(scheduler, "Client") as client, \
                    patch.object(scheduler, "dispatch", return_value=self.success()):
                scheduler.drain(self.state, self.path)
        which.assert_called_once_with("codex.exe")
        self.assertEqual(client.call_args.args[0], [native, "app-server", "--stdio"])
        self.assertEqual(self.result("01")["status"], "done")

    def test_windows_falls_back_to_codex_cmd_when_native_is_missing(self):
        self.writer_task()
        windows = SimpleNamespace(name="nt", path=scheduler.os.path, fsync=scheduler.os.fsync)
        shim = r"C:\npm\codex.cmd"
        with patch.object(scheduler, "os", windows), \
                patch.object(scheduler.shutil, "which", side_effect=[None, shim]) as which:
            with patch.object(scheduler, "Client") as client, \
                    patch.object(scheduler, "dispatch", return_value=self.success()):
                scheduler.drain(self.state, self.path)
        self.assertEqual([call.args for call in which.call_args_list],
                         [("codex.exe",), ("codex.cmd",)])
        self.assertEqual(client.call_args.args[0], [shim, "app-server", "--stdio"])
        self.assertEqual(self.result("01")["status"], "done")

    def test_non_windows_still_uses_codex(self):
        self.writer_task()
        posix = SimpleNamespace(name="posix", path=scheduler.os.path, fsync=scheduler.os.fsync)
        with patch.object(scheduler, "os", posix), \
                patch.object(scheduler.shutil, "which", return_value="/bin/codex") as which:
            with patch.object(scheduler, "Client") as client, \
                    patch.object(scheduler, "dispatch", return_value=self.success()):
                scheduler.drain(self.state, self.path)
        which.assert_called_once_with("codex")
        self.assertEqual(client.call_args.args[0], ["/bin/codex", "app-server", "--stdio"])

    def test_native_dispatch_status_and_effect_fields_survive_interrupted_turn(self):
        self.state["local_bridge"] = True
        # Only adapter-confirmed, unstarted queue deletion is a safe cancellation.
        for status, unknown, running in (("blocked", False, False),
                                         ("cancelled", False, False),
                                         ("attention", True, True)):
            with self.subTest(status=status):
                self.task(status, thread_id="bound", mode="existing")
                native = {"status": status, "exit_code": 1, "turn_status": "interrupted",
                          "thread_id": "bound", "effects_unknown": unknown,
                          "effects_running": running, "native_submission_id": status + ".json",
                          "reason": "native_queue_test", "report": "adapter result"}
                def execute(*args, **kwargs):
                    bell.save(self.root / "local-cancel" / (status + ".json"), {})
                    return dict(native)
                client, dispatched = self.run_modern(execute)
                dispatched.assert_called_once()
                self.assertEqual(dispatched.call_args.kwargs["submission_id"], status + ".json")
                client.return_value.close.assert_called_once()
                result = self.result(status)
                for key, value in native.items():
                    self.assertEqual(result[key], value)
                journal = json.loads((self.root / "local-pending" / (status + ".json")).read_text(
                    encoding="utf-8"))
                for key in ("status", "effects_unknown", "effects_running", "native_submission_id"):
                    self.assertEqual(journal[key], native[key])
                _, dispatched = self.run_modern(RuntimeError("native submission must not replay"))
                dispatched.assert_not_called()
                events = [json.loads(line) for line in
                          (self.root / "events/stream.jsonl").read_text(encoding="utf-8").splitlines()]
                completed = [event for event in events if event["task_id"] == status + ".json"
                             and event["kind"] == "task/completed"]
                self.assertEqual(len(completed), 1)
                self.assertEqual(completed[0]["data"]["status"], status)

    def assert_unknown_effects_block_followups(self, unknown, running):
        self.writer_task()
        self.task("02", thread_id="bound", mode="existing")
        self.task("03", project="alias", thread_id="bound", mode="existing")
        self.task("04", workspace=self.b, thread_id="bound", mode="existing")
        self.task("05", project="independent", workspace=self.b)
        def execute(client, workspace, project, spec, *args, **kwargs):
            if spec == "01":
                return {"status": "attention", "exit_code": 1, "thread_id": "bound",
                        "effects_unknown": unknown, "effects_running": running,
                        "native_submission_id": "native-01"}
            self.assertEqual(spec, "05")
            return self.success()
        _, dispatched = self.run_modern(execute)
        self.assertEqual(dispatched.call_count, 2)
        self.assertEqual(self.result("01")["status"], "attention")
        self.assertEqual(self.result("05")["status"], "done")
        journal = json.loads((self.root / "local-pending/01.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["effects_unknown"], unknown)
        self.assertEqual(journal["effects_running"], running)
        self.assertEqual(journal["native_submission_id"], "native-01")
        for _ in range(2):
            _, dispatched = self.run_modern(RuntimeError("unknown effects must block followups"))
            dispatched.assert_not_called()
            for name in ("02", "03", "04"):
                self.assertTrue((self.root / "local-queue" / (name + ".json")).exists())
                self.assertFalse((self.root / "local-done" / (name + ".json")).exists())

    def test_completed_attention_unknown_effects_block_project_and_workspace(self):
        self.assert_unknown_effects_block_followups(True, False)

    def test_completed_attention_running_effects_block_even_when_unknown_false(self):
        self.assert_unknown_effects_block_followups(False, True)

    def test_completed_attention_both_effect_flags_block_project_and_workspace(self):
        self.assert_unknown_effects_block_followups(True, True)

    def native_restart_fixture(self, state="running"):
        for name in ("01", "03"):
            for directory in ("local-done", "local-pending"):
                (self.root / directory / (name + ".json")).unlink(missing_ok=True)
        (self.root / "local-pending/other.json").unlink(missing_ok=True)
        self.writer_task()
        receipt = {"submission_id": "01.json", "queued_submission_id": "native-01",
                   "client_id": "client-01", "thread_id": "bound", "state": state}
        record = {"workspace": scheduler.workspace_key(self.a), "thread_id": "bound",
                  "status": "ready", "native_submission": receipt}
        bell.save(self.root / "appserver-projects.json", {"a": record})
        journal = {"status": "running", "project": "a", "workspace": record["workspace"],
                   "thread_id": "bound", "spec_sha256": scheduler.digest("01"),
                   "effects_unknown": True}
        (self.root / "local-pending").mkdir(exist_ok=True)
        bell.save(self.root / "local-pending/01.json", journal)
        return record, journal

    def test_native_restart_tracks_exact_receipt_once_and_keeps_other_work_blocked(self):
        for state in ("queued", "running", "attention"):
            with self.subTest(state=state):
                record, journal = self.native_restart_fixture(state)
                self.task("02", thread_id="bound", mode="existing")
                self.task("03", project="independent", workspace=self.b)
                calls = []
                def execute(*args, **kwargs):
                    calls.append(kwargs["submission_id"])
                    if kwargs["submission_id"] == "01.json":
                        self.assertEqual(args[4]["native_submission"], record["native_submission"])
                        time.sleep(.22)  # Multiple drain loops while this task is active.
                    return self.success()
                _, dispatched = self.run_modern(execute)
                self.assertEqual(calls.count("01.json"), 1)
                self.assertEqual(calls.count("03.json"), 1)
                self.assertNotIn("02.json", calls)
                self.assertEqual(self.result("01")["status"], "done")

    def test_native_restart_cancel_is_reconciled_not_assumed(self):
        for marker_timing in ("before_scan", "before_claim"):
            for outcome in ("withdrawn", "still_running", "rpc_failure"):
                with self.subTest(marker_timing=marker_timing, outcome=outcome):
                    record, _ = self.native_restart_fixture()
                    record["native_submission"]["turn_id"] = "live-turn"
                    bell.save(self.root / "appserver-projects.json", {"a": record})
                    marker = self.root / "local-cancel/01.json"
                    marker.parent.mkdir(exist_ok=True)
                    marker.unlink(missing_ok=True)
                    if marker_timing == "before_scan":
                        bell.save(marker, {})
                    validate = scheduler.validate
                    def validate_and_cancel(*args):
                        result = validate(*args)
                        bell.save(marker, {})  # Between scan cancellation check and final claim.
                        return result
                    def execute(client, workspace, project, prompt, record, persist, **kwargs):
                        # Initial connection/read RPCs cannot be aborted by the marker.
                        self.assertIsNone(client.cancel_check)
                        self.assertEqual(kwargs["controls"](), [{"action": "cancel", "id": "cancel"}])
                        # Give the real native dispatch a fresh view of the same control.
                        kwargs["controls"] = lambda: [{"action": "cancel", "id": "cancel"}]
                        client.deadline = time.monotonic() - 1
                        item = {"id": "native-01", "clientUserMessageId": "client-01"}
                        turn = {"id": "live-turn", "status": "inProgress", "items": [],
                                "completedAt": None}
                        def request(method, params):
                            if outcome == "rpc_failure":
                                raise TimeoutError("cancel confirmation unavailable")
                            if method == "thread/queue/list":
                                return {"data": [item] if outcome == "withdrawn" else []}
                            if method == "thread/turns/list":
                                return {"data": [] if outcome == "withdrawn" else [turn]}
                            if method == "thread/queue/delete":
                                return {"deleted": True}
                            self.fail("must not enqueue or start a turn: " + method)
                        client.request.side_effect = request
                        return app.native_queue_dispatch(client,
                            {"id": "bound", "model": app.MODEL, "reasoningEffort": "low"},
                            prompt, record, persist, "low", kwargs["submission_id"],
                            controls=kwargs["controls"], emit=kwargs["emit"])
                    with patch.object(scheduler, "validate", side_effect=validate_and_cancel):
                        _, dispatched = self.run_modern(execute)
                    dispatched.assert_called_once()
                    result = self.result("01")
                    self.assertEqual(result["status"], "cancelled" if outcome == "withdrawn" else "attention")
                    self.assertEqual(result["effects_unknown"], outcome != "withdrawn")
                    if outcome == "still_running":
                        self.assertTrue(result["effects_running"])

    def test_native_restart_rejects_mismatched_identity_and_unknown_intent(self):
        cases = [("receipt", "submission_id", "other.json"),
                 ("receipt", "thread_id", "other"), ("receipt", "state", "intent"),
                 ("receipt", "client_id", None), ("receipt", "queued_submission_id", None),
                 ("record", "thread_id", "other"), ("record", "workspace", "other"),
                 ("journal", "spec_sha256", "changed"), ("journal", "thread_id", "other"),
                 ("journal", "project", "other"), ("journal", "transport", "direct")]
        for target, key, value in cases:
            with self.subTest(target=target, key=key):
                record, journal = self.native_restart_fixture()
                {"receipt": record["native_submission"], "record": record,
                 "journal": journal}[target][key] = value
                bell.save(self.root / "appserver-projects.json", {"a": record})
                bell.save(self.root / "local-pending/01.json", journal)
                _, dispatched = self.run_modern(RuntimeError("must not dispatch"))
                dispatched.assert_not_called()

    def test_native_restart_does_not_bypass_another_journal_or_receipt(self):
        for source in ("journal", "receipt", "rotation"):
            with self.subTest(source=source):
                record, _ = self.native_restart_fixture()
                other = {"workspace": scheduler.workspace_key(self.a),
                         "native_submission": {"state": "attention"}}
                if source == "journal":
                    bell.save(self.root / "local-pending/other.json", {
                        "project": "alias", "workspace": scheduler.workspace_key(self.a),
                        "status": "running", "effects_unknown": True})
                else:
                    if source == "rotation":
                        record["rotation_attention"] = True
                    bell.save(self.root / "appserver-projects.json", {"a": record, "alias": other})
                _, dispatched = self.run_modern(RuntimeError("must not dispatch"))
                dispatched.assert_not_called()

    def test_native_attention_receipt_blocks_followup_without_pending_and_is_preserved(self):
        self.writer_task()
        receipt = {"submission_id": "old.json", "queued_submission_id": "native-old",
                   "thread_id": "bound", "state": "attention", "turn_id": "live-turn"}
        record = {"workspace": scheduler.workspace_key(self.a), "thread_id": "bound",
                  "status": "ready", "native_submission": receipt}
        bell.save(self.root / "appserver-projects.json", {"a": record})
        self.task("02", project="alias", thread_id="bound", mode="existing")
        self.task("03", project="independent", workspace=self.b)
        _, dispatched = self.run_modern(self.success())
        dispatched.assert_called_once()
        self.assertEqual(dispatched.call_args.args[3], "03")
        registry = json.loads((self.root / "appserver-projects.json").read_text(encoding="utf-8"))
        self.assertEqual(registry["a"], record)
        for name in ("01", "02"):
            self.assertTrue((self.root / "local-queue" / (name + ".json")).exists())
            self.assertFalse((self.root / "local-pending" / (name + ".json")).exists())

    def test_dispatch_exceptions_with_native_attention_never_claim_safe_or_retry(self):
        self.state["local_bridge"] = True
        for index, error in enumerate((RuntimeError("lost native response"),
                                       app.CancelledError(), self.busy())):
            with self.subTest(error=type(error).__name__):
                workspace = self.root / ("native-" + str(index))
                workspace.mkdir()
                project = "native-" + str(index)
                name = "error-" + str(index)
                followup = "z-" + name
                self.task(name, project=project, workspace=workspace, thread_id="bound", mode="existing")
                self.task(followup, project=project, workspace=workspace, thread_id="bound", mode="existing")
                receipt = {"submission_id": name + ".json", "queued_submission_id": "native-" + name,
                           "thread_id": "bound", "state": "attention", "turn_id": "live-turn"}
                def execute(client, workspace, project, spec, record, persist, **kwargs):
                    self.assertEqual(spec, name)
                    record["native_submission"] = dict(receipt)
                    persist()
                    raise error
                client, dispatched = self.run_modern(execute)
                dispatched.assert_called_once()
                client.return_value.close.assert_called_once()
                result = self.result(name)
                self.assertEqual(result["status"], "attention")
                self.assertEqual(result["reason"], "native_outcome_unknown")
                self.assertTrue(result["effects_unknown"])
                self.assertTrue(result["effects_running"])
                self.assertEqual(result["native_submission_id"], receipt["queued_submission_id"])
                journal = json.loads((self.root / "local-pending" / (name + ".json")).read_text(
                    encoding="utf-8"))
                self.assertTrue(journal["effects_unknown"])
                self.assertTrue(journal["effects_running"])
                registry = json.loads((self.root / "appserver-projects.json").read_text(encoding="utf-8"))
                self.assertEqual(registry[project]["native_submission"], receipt)
                self.assertTrue((self.root / "local-queue" / (followup + ".json")).exists())
                _, dispatched = self.run_modern(RuntimeError("must not replay or release native attention"))
                dispatched.assert_not_called()

    def test_safe_native_withdrawal_allows_same_project_followup(self):
        self.writer_task()
        self.task("02", thread_id="bound", mode="existing")
        def execute(client, workspace, project, spec, record, persist, **kwargs):
            if spec == "01":
                record["native_submission"] = {"submission_id": "01.json", "state": "withdrawn"}
                persist()
                return {"status": "blocked", "exit_code": 1, "effects_unknown": False,
                        "effects_running": False, "native_submission_id": "native-01"}
            return self.success()
        _, dispatched = self.run_modern(execute)
        self.assertEqual(dispatched.call_count, 2)
        self.assertEqual(self.result("01")["status"], "blocked")
        self.assertFalse(self.result("01")["effects_unknown"])
        self.assertFalse(self.result("01")["effects_running"])
        self.assertEqual(self.result("02")["status"], "done")

    def test_explicit_dispatch_status_does_not_require_exit_code(self):
        self.writer_task()
        self.run_modern({"status": "blocked", "effects_unknown": False,
                         "effects_running": False, "native_submission_id": "01.json"})
        self.assertEqual(self.result("01")["status"], "blocked")
        self.assertEqual(self.result("01")["native_submission_id"], "01.json")

    def test_non_writer_error_is_not_retried(self):
        self.writer_task()
        self.run_modern(app.RPCError("turn/start", {"code": -32600,
            "message": "already has an active writer"}))
        self.assertEqual(self.result("01")["status"], "failed")
        self.assertEqual(self.result("01")["thread_id"], "bound")

    def test_two_projects_really_overlap(self):
        self.task("01", "a", self.a)
        self.task("02", "b", self.b)
        barrier = threading.Barrier(2)
        entered = []
        def execute(client, workspace, project, *args):
            entered.append(project)
            barrier.wait(timeout=3)  # A serial implementation fails instead of appearing to pass.
            return self.success()
        self.run_queue(execute)
        self.assertCountEqual(entered, ["a", "b"])
        self.assertEqual(self.result("01")["status"], "done")
        self.assertEqual(self.result("02")["status"], "done")
        print("EVIDENCE: two projects reached a two-party barrier concurrently")

    def test_late_high_priority_overtakes_queued_low_without_preemption(self):
        self.task("01-running")
        self.task("02-low", priority=-1)
        order = []
        def execute(client, workspace, project, spec, *args):
            order.append(spec)
            if spec == "01-running":
                self.task("03-high", priority=100)
            return self.success()
        self.run_queue(execute)
        self.assertEqual(order, ["01-running", "03-high", "02-low"])
        print("EVIDENCE: priority order =", order)

    def test_two_slots_busy_high_priority_gets_next_free_slot(self):
        self.task("01-running-a", "a", self.a)
        self.task("02-running-b", "b", self.b)
        c, d = self.root / "c", self.root / "d"
        c.mkdir()
        d.mkdir()
        both_running = threading.Barrier(2)
        high_started = threading.Event()
        order = []
        def execute(client, workspace, project, spec, *args):
            if project in ("a", "b"):
                both_running.wait(timeout=3)
                if project == "a":
                    self.task("03-low", "c", c, priority=-10)
                    self.task("04-high", "d", d, priority=10)
                else:
                    self.assertTrue(high_started.wait(timeout=3))
            else:
                order.append(project)
                if project == "d":
                    high_started.set()
            return self.success()
        self.run_queue(execute)
        self.assertEqual(order, ["d", "c"])

    def test_same_directory_different_projects_serial(self):
        self.task("01", "a", self.a)
        self.task("02", "b", self.a)
        active = 0
        maximum = 0
        lock = threading.Lock()
        def execute(*args):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(active, maximum)
            time.sleep(.1)
            with lock:
                active -= 1
            return self.success()
        self.run_queue(execute)
        self.assertEqual(maximum, 1)

    def test_same_project_cannot_change_workspace(self):
        self.task("01")
        self.task("02", workspace=self.b)
        client = self.run_queue(lambda *args: self.success())
        self.assertEqual(client.call_count, 1)
        self.assertEqual(self.result("02")["status"], "rejected")

    def test_existing_legacy_project_is_bound_to_original_default(self):
        bell.save(self.root / "appserver-projects.json", {"a": {"thread_id": "old"}})
        self.task("01", workspace=self.a)
        client = self.run_queue(lambda *args: self.fail("must not start"))
        client.assert_not_called()
        self.assertEqual(self.result("01")["status"], "rejected")

    def test_priority_ties_are_fifo_and_invalid_priority_rejected(self):
        self.task("01")
        self.task("02")
        self.task("03", priority=True)
        order = []
        def execute(client, workspace, project, spec, *args):
            order.append(spec)
            return self.success()
        self.run_queue(execute)
        self.assertEqual(order, ["01", "02"])
        self.assertEqual(self.result("03")["status"], "rejected")

    def test_queued_cancel_never_invokes_worker(self):
        self.task("01")
        directory = self.root / "local-cancel"
        directory.mkdir()
        (directory / "01.json").touch()
        client = self.run_queue(lambda *args: self.fail("must not start"))
        client.assert_not_called()
        self.assertEqual(self.result("01")["status"], "cancelled")
        self.assertFalse(self.result("01")["effects_unknown"])

    def test_running_cancel_closes_client_before_terminal_result(self):
        self.task("01")
        def execute(client, *args):
            client.close.side_effect = lambda: self.assertFalse((self.root / "local-done/01.json").exists())
            (self.root / "local-cancel/01.json").touch()
            self.assertTrue(client.cancel_check())
            raise app.CancelledError()
        client = self.run_queue(execute)
        client.return_value.close.assert_called_once()
        self.assertEqual(self.result("01")["status"], "cancelled")
        self.assertTrue(self.result("01")["effects_unknown"])

    def test_unknown_pending_is_preserved_and_blocks_same_workspace(self):
        self.task("01")
        self.task("02", "b", self.a)
        directory = self.root / "local-pending"
        directory.mkdir()
        bell.save(directory / "01.json", {"project": "a", "workspace": str(self.a)})
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            self.run_queue(lambda *args: self.fail("must not replay or overlap unknown work"))
        self.assertTrue((self.root / "local-queue/01.json").exists())
        self.assertTrue((directory / "01.json").exists())

    def test_real_notification_failure_cannot_change_terminal_or_replay_queue(self):
        import doorbell_toast
        self.state["local_bridge"] = True
        self.task("toast-failure")
        threads = []
        def notify(*args, **kwargs):
            threads.append(doorbell_toast.schedule(*args, **kwargs))
        self.toast.side_effect = notify
        with patch.object(doorbell_toast, "send_windows", side_effect=RuntimeError("private")):
            self.run_modern(self.success())
            for thread in threads:
                thread.join(2)
                self.assertFalse(thread.is_alive())
        self.assertEqual(self.result("toast-failure")["status"], "done")
        self.assertFalse((self.root / "local-queue/toast-failure.json").exists())
        pending = json.loads((self.root / "local-pending/toast-failure.json").read_text())
        self.assertEqual(pending["status"], "done")
        receipts = list((self.root / "toast-receipts").glob("*.json"))
        self.assertEqual(json.loads(receipts[0].read_text())["status"], "failed")
        self.run_modern(RuntimeError("must not replay"))
        self.toast.assert_called_once()

    def test_progress_binding_comes_from_started_turn_not_report(self):
        self.state["local_bridge"] = True
        self.task("01", mode="existing", thread_id="bound")
        def execute(*args, **kwargs):
            emit = kwargs["emit"]
            emit("turn/starting", {"threadId": "bound"})
            journal = self.root / "local-pending/01.json"
            self.assertIsNone(json.loads(journal.read_text())["turn_id"])
            emit("turn/started", {"threadId": "bound", "turnId": "actual-turn"})
            bound = json.loads(journal.read_text())
            self.assertEqual((bound["thread_id"], bound["turn_id"]), ("bound", "actual-turn"))
            return {"status": "done", "exit_code": 0}
        self.run_modern(execute)
        terminal = json.loads((self.root / "local-pending/01.json").read_text())
        self.assertEqual(terminal["turn_id"], "actual-turn")
        self.assertEqual(self.result("01")["turn_id"], "actual-turn")

    def test_terminal_event_precedes_notification_after_queue_release(self):
        self.state["local_bridge"] = True
        self.task("toast")
        def notify(root, task_id, project, status, terminal_stamp, *, event_id):
            self.assertFalse((root / "local-queue" / task_id).exists())
            result = json.loads((root / "local-done" / task_id).read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "done")
            events = [json.loads(line) for line in (root / "events/stream.jsonl").read_text().splitlines()]
            self.assertEqual(events[-1]["kind"], "task/completed")
            self.assertEqual(events[-1]["data"]["terminal_persisted"], terminal_stamp)
            self.assertGreater(terminal_stamp["monotonic_ns"], 0)
            from doorbell_queue_server import read_events
            self.assertEqual(read_events(root, 0, 0)["events"][-1]["event_id"], event_id)
        self.toast.side_effect = notify
        self.run_modern(self.success())
        self.toast.assert_called_once()

    def test_done_prevents_replay(self):
        self.task("01")
        self.run_queue(lambda *args: self.success())
        self.task("01")
        client = self.run_queue(lambda *args: self.fail("must not replay"))
        client.assert_not_called()

    def test_failed_worker_does_not_block_other_project(self):
        self.task("01", "a", self.a)
        self.task("02", "b", self.b)
        def execute(client, workspace, project, *args):
            if project == "a":
                raise RuntimeError("test failure")
            return self.success()
        self.run_queue(execute)
        self.assertEqual(self.result("01")["status"], "failed")
        self.assertEqual(self.result("02")["status"], "done")

    def test_client_receive_cancellation_closes_real_child_process(self):
        client = app.Client([sys.executable, "-c", "import sys; sys.stdin.read()"], 5, str(self.root))
        client.cancel_check = lambda: True
        try:
            with self.assertRaises(app.CancelledError):
                client.receive()
        finally:
            client.close()
        self.assertIsNotNone(client.process.poll())


if __name__ == "__main__":
    unittest.main()

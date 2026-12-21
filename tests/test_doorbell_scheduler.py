"""Deterministic scheduler acceptance tests; no Codex model or external writes."""
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chief_cat_doorbell as bell
import doorbell_scheduler as scheduler
import doorbell_appserver as app


class SchedulerTests(unittest.TestCase):
    def setUp(self):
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

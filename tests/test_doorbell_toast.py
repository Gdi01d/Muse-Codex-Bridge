"""Notification tests never display a real Windows notification."""
import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_toast as toast


class ToastTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original_sender = toast.send_windows
        self.sent = patch.object(toast, "send_windows", return_value={"status": "submitted", "display_confirmed": False})
        self.sender = self.sent.start()
        self.addCleanup(self.sent.stop)

    def notify(self, status="done", task="task.json", project="測試項目"):
        worker = toast.schedule(self.root, task, project, status, toast.stamp())
        if worker:
            worker.join(2)
            self.assertFalse(worker.is_alive())
        return [json.loads(p.read_text(encoding="utf-8")) for p in (self.root / "toast-receipts").glob("*.json")]

    def test_four_terminal_states_once_and_same_clock_evidence(self):
        for status in toast.SUMMARIES:
            task = status + ".json"
            rows = self.notify(status, task)
            row = next(row for row in rows if row["task_id"] == task)
            self.assertEqual(row["status"], "submitted")
            self.assertFalse(row["display_confirmed"])
            self.assertLessEqual(row["terminal_persisted"]["monotonic_ns"], row["send_started"]["monotonic_ns"])
            self.assertLessEqual(row["send_started"]["monotonic_ns"], row["acknowledged"]["monotonic_ns"])
            self.assertGreaterEqual(row["send_to_ack_ms"], 0)
            self.notify(status, task)
        self.assertEqual(self.sender.call_count, 4)

    def test_same_task_different_event_ids_never_resends_and_keeps_first_id(self):
        worker = toast.schedule(self.root, "same.json", "private", "done", toast.stamp(), event_id="100")
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(toast.schedule(self.root, "same.json", "private", "failed", toast.stamp(), event_id="200"))
        self.sender.assert_called_once()
        row = json.loads(next((self.root / "toast-receipts").glob("*.json")).read_text())
        self.assertEqual(row["event_id"], "100")
        self.assertEqual(row["terminal_status"], "done")

    def test_disabled_is_consumed_and_enable_never_replays(self):
        marker = self.root / "NO_TOAST"
        marker.touch()
        self.assertEqual(self.notify()[0]["status"], "disabled")
        marker.unlink()
        self.notify()
        self.sender.assert_not_called()
        self.notify(task="new.json")
        self.sender.assert_called_once()

    def test_send_failure_isolated_private_error_not_persisted_or_retried(self):
        self.sender.side_effect = RuntimeError("PRIVATE_REPORT_SECRET")
        row = self.notify()[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["reason"], "RuntimeError")
        self.notify()
        self.sender.assert_called_once()
        for file in self.root.rglob("*.json*"):
            self.assertNotIn("PRIVATE_REPORT_SECRET", file.read_text(encoding="utf-8"))

    def test_concurrent_claim_only_one_send(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(self.notify) for _ in range(2)]
            for future in futures:
                future.result()
        self.sender.assert_called_once()

    def test_sender_does_not_hold_queue_thread(self):
        gate = threading.Event()
        self.sender.side_effect = lambda *_: (gate.wait(2), {"status": "submitted"})[1]
        worker = toast.schedule(self.root, "task.json", "project", "done", toast.stamp())
        try:
            self.assertTrue(worker.is_alive())
        finally:
            gate.set()
            worker.join(2)

    def test_payload_is_generic_for_every_project_and_terminal_state(self):
        projects = (
            "機密收購項目", "測試 <&>\n", "abc@example.com",
            "https://private.example", r"C:\private\project", "PRIVATE_REPORT_MARKER",
        )
        for project in projects:
            for status in toast.SUMMARIES:
                with self.subTest(project=project, status=status):
                    title, body = toast.payload(project, status)
                    self.assertEqual((title, body), ("任務通知", "有任務狀態更新，請返回查看。"))
                    self.assertNotIn(project, title + body)
                    self.assertNotIn(status, title + body)
                    self.assertNotIn(toast.SUMMARIES[status], title + body)
                    self.assertNotIn("Muse", title + body)
                    self.assertNotIn("Bridge", title + body)

    def test_sensitive_project_never_reaches_visible_notification(self):
        for status in toast.SUMMARIES:
            with self.subTest(status=status):
                self.notify(status, status + ".json", "機密收購項目_PRIVATE_MARKER")
                self.sender.assert_called_with("任務通知", "有任務狀態更新，請返回查看。")
        self.assertEqual(self.sender.call_count, 4)

    def test_crash_claim_never_replays_and_windows_ack_is_not_display(self):
        import hashlib
        folder = self.root / "toast-receipts"
        folder.mkdir()
        claim = folder / (hashlib.sha256(b"task.json").hexdigest() + ".json")
        claim.write_text('{"status":"claimed"}', encoding="utf-8")
        self.notify()
        self.sender.assert_not_called()
        with patch.object(toast.os, "name", "nt"), \
             patch.object(toast.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
             patch.object(toast.subprocess, "run", return_value=Mock(returncode=0, stdout="submitted")):
            answer = self.original_sender("project <&>", "done")
        self.assertEqual(answer, {"status": "submitted", "display_confirmed": False})

    def test_unsupported_status_never_sends(self):
        toast.schedule(self.root, "task", "project", "running", toast.stamp())
        self.sender.assert_not_called()
        self.assertFalse((self.root / "toast-receipts").exists())

    def test_storage_failure_isolated(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("secret")):
            toast.schedule(self.root, "task", "project", "done", toast.stamp())
        self.sender.assert_not_called()

    def test_windows_sender_timeout_and_untrusted_error_redacted(self):
        # Exercise the original function with native process creation mocked out.
        original = self.original_sender
        with patch.object(toast.os, "name", "nt"), \
             patch.object(toast.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
             patch.object(toast.subprocess, "run", side_effect=subprocess.TimeoutExpired("powershell", 6)):
            answer = original("<&>", "done")
        self.assertEqual(answer["reason"], "submission_timeout_effect_unknown")
        with patch.object(toast.os, "name", "nt"), \
             patch.object(toast.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
             patch.object(toast.subprocess, "run", return_value=Mock(returncode=1, stdout="SECRET", stderr="PRIVATE")):
            answer = original("project", "done")
        self.assertEqual(answer["reason"], "powershell_failed")


if __name__ == "__main__":
    unittest.main()

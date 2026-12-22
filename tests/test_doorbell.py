import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("doorbell", Path(__file__).parents[1] / "scripts/chief_cat_doorbell.py")
doorbell = importlib.util.module_from_spec(spec)
spec.loader.exec_module(doorbell)


class DoorbellTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="doorbell-test-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.state = {"repository": doorbell.REPO, "workspace": str(doorbell.ROOT),
                      "session": "01a29757-2530-7550-83c9-67d748ebe892",
                      "sandbox": "read-only", "seen": [], "queue": []}
        self.issue = {"number": 123, "body": "Owner-authored specification: Read README.md and report; do not edit.",
                      "labels": [{"name": "chief-cat"}], "state": "open",
                      "user": {"login": "Gdi01d"}}
        self.trigger = {"id": 456, "body": "@" + "dispatch-account codex-worker run the read-only task",
                        "user": {"login": "Gdi01d"}}
        self.good = {"exit_code": 0, "busy": False, "session_usage": None,
                     "report_file": "local.txt", "report_sha256": "0" * 64}
        self.auth = patch.object(doorbell, "gh_json", return_value=self.issue)
        self.auth.start()
        self.addCleanup(self.auth.stop)

    def enqueue(self):
        doorbell.enqueue(self.state, [self.issue])
        return self.state["queue"][0]

    def test_discovery_is_fifo_and_deduplicated(self):
        self.enqueue()
        doorbell.enqueue(self.state, [self.issue, {"number": 124}])
        self.assertEqual([i["number"] for i in self.state["queue"]], [123, 124])

    def test_lock_excludes_second_owner_and_releases(self):
        lock = self.path.parent / "queue.lock"
        with doorbell.claim(lock):
            with self.assertRaisesRegex(RuntimeError, "another doorbell"):
                with doorbell.claim(lock):
                    self.fail("second lock owner")
        with doorbell.claim(lock):
            pass

    def test_issues_paginates_filters_pr_and_sorts(self):
        self.auth.stop()
        with patch.object(doorbell, "pages", return_value=[{"number": 3}, {"number": 1},
                                                          {"number": 2, "pull_request": {}}]):
            self.assertEqual([i["number"] for i in doorbell.issues()], [1, 3])

    def test_pages_flattens_all_pages(self):
        with patch.object(doorbell, "gh_json", return_value=[[1, 2], [3]]):
            self.assertEqual(doorbell.pages("endpoint"), [1, 2, 3])

    def test_authorization_requires_owner(self):
        self.issue["user"]["login"] = "outsider"
        with self.assertRaisesRegex(RuntimeError, "owner-authored"):
            doorbell.authorize(self.enqueue())

    def test_label_is_not_authorization(self):
        with patch.object(doorbell, "comments", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "owner-authored specification"):
                doorbell.authorize(self.enqueue())

    def test_naming_worker_without_dispatch_mention_is_not_authorization(self):
        self.trigger["body"] = "This is a discussion about codex-worker, not dispatch"
        with patch.object(doorbell, "comments", return_value=[self.trigger]):
            with self.assertRaisesRegex(RuntimeError, "owner-authored specification"):
                doorbell.authorize(self.enqueue())

    def test_lock_excludes_another_process(self):
        script = ("import importlib.util,pathlib; "
                  f"s=importlib.util.spec_from_file_location('b',{str(Path(doorbell.__file__))!r}); "
                  "b=importlib.util.module_from_spec(s); s.loader.exec_module(b); "
                  f"c=b.claim(pathlib.Path({str(self.path.parent / 'process.lock')!r})); c.__enter__()")
        with doorbell.claim(self.path.parent / "process.lock"):
            result = subprocess.run([__import__("sys").executable, "-c", script], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("another doorbell owns this queue", result.stderr)

    def test_changed_spec_stops_replay(self):
        item = self.enqueue()
        with patch.object(doorbell, "comments", return_value=[self.trigger]):
            doorbell.authorize(item)
            self.issue["body"] += " changed"
            with self.assertRaisesRegex(RuntimeError, "specification changed"):
                doorbell.authorize(item)

    def test_busy_preserves_queue_no_report_no_task_attempt(self):
        item = self.enqueue()
        busy = dict(self.good, busy=True, exit_code=1)
        with patch.object(doorbell, "issues", return_value=[self.issue]), \
             patch.object(doorbell, "comments", return_value=[self.trigger]), \
             patch.object(doorbell, "execute", return_value=busy) as execute, \
             patch.object(doorbell, "report") as report:
            doorbell.poll(self.state, self.path)
            self.assertEqual(item["status"], "queued")
            self.assertEqual(item["attempts"], 0)
            self.assertEqual(item["busy_count"], 1)
            self.assertEqual(execute.call_count, 1)
            report.assert_not_called()
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["queue"][0]["status"], "queued")

    def test_success_persisted_before_cli_and_comment_then_no_replay(self):
        def execute(state, item, directory):
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["queue"][0]["status"], "running")
            return self.good
        def send(args, **kwargs):
            stored = json.loads(self.path.read_text(encoding="utf-8"))["queue"][0]
            self.assertTrue(stored["send"]["attempted"])
            self.assertEqual(stored["status"], "report_pending")
            return subprocess.CompletedProcess(args, 0, "https://example.test/comment/1", "")
        with patch.object(doorbell, "issues", return_value=[self.issue]), \
             patch.object(doorbell, "comments", return_value=[self.trigger]), \
             patch.object(doorbell, "execute", side_effect=execute) as cli, \
             patch.object(doorbell, "run", side_effect=send) as send_mock:
            doorbell.poll(self.state, self.path)
            doorbell.poll(self.state, self.path)
            self.assertEqual(cli.call_count, 1)
            self.assertEqual(send_mock.call_count, 1)
            self.assertEqual(self.state["queue"][0]["status"], "done")

    def test_unknown_execution_does_not_restart(self):
        self.enqueue()["status"] = "running"
        with patch.object(doorbell, "issues", return_value=[]), \
             patch.object(doorbell, "execute") as execute:
            with self.assertRaisesRegex(RuntimeError, "unknown effects"):
                doorbell.poll(self.state, self.path)
            execute.assert_not_called()

    def test_timeout_report_reconciles_existing_comment_without_resend(self):
        item = self.enqueue()
        item["claim_key"] = "repo#123:456"
        item["result"] = self.good
        doorbell.prepare_report(self.state, item)
        item["send"]["attempted"] = "already attempted"
        comment = {"body": item["send"]["body"], "html_url": "https://example.test/comment/2"}
        with patch.object(doorbell, "comments", return_value=[comment]), \
             patch.object(doorbell, "run") as send:
            doorbell.report(self.state, item, self.path)
            self.assertEqual(item["status"], "done")
            send.assert_not_called()

    def test_unknown_report_without_receipt_never_resends(self):
        item = self.enqueue()
        item.update(claim_key="repo#123:456", result=self.good)
        doorbell.prepare_report(self.state, item)
        item["send"]["attempted"] = "already attempted"
        with patch.object(doorbell, "comments", return_value=[]), \
             patch.object(doorbell, "run") as send:
            with self.assertRaisesRegex(RuntimeError, "outcome unknown"):
                doorbell.report(self.state, item, self.path)
            send.assert_not_called()

    def test_model_failure_reports_once_and_never_retries(self):
        bad = dict(self.good, exit_code=1)
        with patch.object(doorbell, "issues", return_value=[self.issue]), \
             patch.object(doorbell, "comments", return_value=[self.trigger]), \
             patch.object(doorbell, "execute", return_value=bad) as cli, \
             patch.object(doorbell, "run", return_value=subprocess.CompletedProcess([], 0, "receipt", "")):
            with self.assertRaisesRegex(RuntimeError, "owner-authored specification"):
                doorbell.poll(self.state, self.path)
            doorbell.poll(self.state, self.path)
            self.assertEqual(cli.call_count, 1)

    def test_codex_busy_only_before_turn_started(self):
        self.enqueue()
        error = "thread-store conflict: thread xxx already has an active writer"
        with patch.object(doorbell, "codex_command", return_value=["codex"]), \
             patch.object(doorbell, "run", return_value=subprocess.CompletedProcess([], 1, "", error)):
            self.assertTrue(doorbell.execute(self.state, self.state["queue"][0], self.path.parent)["busy"])
        with patch.object(doorbell, "codex_command", return_value=["codex"]), \
             patch.object(doorbell, "run", return_value=subprocess.CompletedProcess([], 1, '{"type":"turn.started"}', error)):
            self.assertFalse(doorbell.execute(self.state, self.state["queue"][0], self.path.parent)["busy"])

    def test_command_pins_model_session_low_and_sandbox(self):
        with patch.object(doorbell.shutil, "which", return_value="codex.cmd"), \
             patch.object(doorbell.Path, "is_file", return_value=True):
            command = doorbell.codex_command(self.state, self.path)
        self.assertIn("gpt-6.2-sol", command)
        self.assertIn('model_reasoning_effort="low"', command)
        self.assertIn(self.state["session"], command)
        self.assertNotIn("--last", command)
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")

    def test_report_contains_no_untrusted_text(self):
        item = self.enqueue()
        item.update(claim_key="repo#123:456", result=self.good)
        doorbell.prepare_report(self.state, item)
        self.assertNotIn(self.issue["body"], item["send"]["body"])
        self.assertNotIn("@", item["send"]["body"])
        self.assertEqual(item["send"]["sha256"], doorbell.digest(item["send"]["body"]))

    def test_init_baselines_no_task_and_dry_run_does_not_mutate_state(self):
        with patch.object(doorbell, "issues", return_value=[self.issue]), \
             patch.object(doorbell, "execute") as execute:
            doorbell.main(["--state-dir", self.temp.name, "--init", "--session", self.state["session"]])
            before = self.path.read_bytes()
            self.issue["number"] = 124
            doorbell.main(["--state-dir", self.temp.name])
            self.assertEqual(before, self.path.read_bytes())
            execute.assert_not_called()

    def test_outbound_failure_marks_attempt_before_stop(self):
        item = self.enqueue()
        item.update(claim_key="repo#123:456", result=self.good)
        doorbell.prepare_report(self.state, item)
        with patch.object(doorbell, "comments", return_value=[]), \
             patch.object(doorbell, "run", return_value=subprocess.CompletedProcess([], 1, "", "timeout")):
            with self.assertRaisesRegex(RuntimeError, "outcome unknown"):
                doorbell.report(self.state, item, self.path)
            self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["queue"][0]["send"]["attempted"])


if __name__ == "__main__":
    unittest.main()



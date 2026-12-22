import os
from tempfile import TemporaryDirectory
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_desktop as desktop

class DesktopTransportTests(unittest.TestCase):
    def test_operation_receipts_verify_connection(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            root = Path(directory)
            self.assertFalse(desktop.connection_status(root)["verified_connected"])
            for operation in ("dispatch", "correction", "new"):
                desktop.record_connection(root, operation)
                self.assertTrue(desktop.connection_status(root)["verified_connected"])

    def test_prior_native_turn_is_evidence_but_queue_acceptance_is_not(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            root = Path(directory)
            path = root / "appserver-projects.json"
            path.write_text('{"demo":{"native_submission":{"state":"queued"}}}')
            self.assertFalse(desktop.connection_status(root)["verified_connected"])
            path.write_text('{"demo":{"native_submission":{"state":"completed","turn_id":"turn"}}}')
            self.assertTrue(desktop.connection_status(root)["verified_connected"])

    def test_missing_desktop_environment_does_not_send(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(desktop, "DesktopClient") as client:
            with self.assertRaisesRegex(RuntimeError, "未送出"):
                desktop.call_tool(__file__, "read_thread", {})
            client.assert_not_called()

    def test_unapproved_tool_does_not_start_client(self):
        with patch.object(desktop, "DesktopClient") as client:
            with self.assertRaises(ValueError):
                desktop.call_tool(__file__, "delete_thread", {})
            client.assert_not_called()

    def test_metadata_and_result_not_model_ack(self):
        client = Mock()
        result = {"content": [{"type": "text", "text": "transport receipt only"}]}
        client.request.side_effect = [{}, result]
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "test-caller", "CODEX_APP_TOOLS_PIPE_PATH": "test-reference"}), patch.object(desktop.shutil, "which", return_value="node"), patch.object(desktop, "DesktopClient", return_value=client):
            self.assertEqual(desktop.call_tool(__file__, "send_message_to_thread", {"threadId": "test-target"}), result)
        self.assertEqual(client.request.call_args.args[1]["_meta"], {"openai/threadId": "test-caller"})
        client.close.assert_called_once()

    def test_tool_error_closes_and_does_not_claim_delivery(self):
        client = Mock()
        client.request.side_effect = [{}, {"isError": True}]
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "test-caller", "CODEX_APP_TOOLS_PIPE_PATH": "test-reference"}), patch.object(desktop.shutil, "which", return_value="node"), patch.object(desktop, "DesktopClient", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "未確認"):
                desktop.call_tool(__file__, "read_thread", {})
        client.close.assert_called_once()

class DesktopCorrectionTests(unittest.TestCase):
    def test_stale_turn_never_sends(self):
        with patch.object(desktop, "tool_json", return_value={"turns": [{"id": "t", "status": "completed"}]}) as call:
            self.assertEqual(desktop.correct_running_turn("server", "thread", "t", "c1", "change")["state"], "not_sent")
            call.assert_called_once()

    def test_send_receipt_classifies_same_and_different_turn_without_ack(self):
        for receipt, state in [("t", "sent_unconfirmed"), ("next", "different_turn_unconfirmed"), (None, "delivery_unknown")]:
            with patch.object(desktop, "tool_json", side_effect=[{"turns": [{"id": "t", "status": "inProgress"}]}, {"turnId": receipt}]) as call:
                result = desktop.correct_running_turn("server", "thread", "t", "c1", "change")
                self.assertEqual(result["state"], state)
                self.assertFalse(result["model_ack"])
                self.assertEqual(call.call_count, 2)

    def test_ack_must_be_exact_and_from_bound_turn(self):
        for turns, expected in [
            ([{"id": "other", "items": [{"type": "agentMessage", "text": "ACK:c1"}]}], False),
            ([{"id": "t", "items": [{"type": "userMessage", "text": "ACK:c1"}]}], False),
            ([{"id": "t", "items": [{"type": "agentMessage", "text": "not ACK:c1"}]}], False),
            ([{"id": "t", "items": [{"type": "agentMessage", "text": "ACK:c1"}]}], True)]:
            with patch.object(desktop, "tool_json", return_value={"turns": turns}):
                self.assertEqual(desktop.correction_ack("server", "thread", "t", "c1"), expected)

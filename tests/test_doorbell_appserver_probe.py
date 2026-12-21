import importlib.util
from pathlib import Path
import queue
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import unittest
from unittest.mock import Mock

spec = importlib.util.spec_from_file_location(
    "probe", Path(__file__).resolve().parents[1] / "scripts/doorbell_appserver_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProbeTests(unittest.TestCase):
    def client(self):
        client = Mock()
        client.request.side_effect = [
            {}, {"thread": {"id": "thread1"}}, {},
            {"turn": {"id": "turn1"}},
            {"data": [{"id": "other"}], "nextCursor": "page2"},
            {"data": [{"id": "thread1"}], "nextCursor": None}]
        client.notification.side_effect = [
            {"method": "item/completed", "params": {"threadId": "other",
             "item": {"type": "agentMessage", "text": "ignore"}}},
            {"method": "item/completed", "params": {"threadId": "thread1",
             "turnId": "turn1", "item": {"type": "agentMessage", "text": "hello"}}},
            {"method": "turn/completed", "params": {"threadId": "thread1",
             "turn": {"id": "turn1", "status": "completed"}}}]
        return client

    def test_success_and_pagination(self):
        client = self.client()
        result = {}
        self.assertTrue(probe.run(client, result))
        self.assertEqual(result["agent_messages"], ["hello"])
        self.assertTrue(result["listed"])
        turn_params = client.request.call_args_list[3].args[1]
        self.assertEqual(turn_params["model"], "gpt-6.2-sol")
        self.assertEqual(turn_params["effort"], "low")
        self.assertEqual(client.request.call_args_list[-1].args[1]["cursor"], "page2")

    def test_missing_thread_fails(self):
        client = self.client()
        client.request.side_effect = [
            {}, {"thread": {"id": "thread1"}}, {}, {"turn": {"id": "turn1"}},
            {"data": [], "nextCursor": None}]
        result = {}
        self.assertFalse(probe.run(client, result))
        self.assertFalse(result["listed"])

    def test_deadline(self):
        client = probe.Client.__new__(probe.Client)
        client.deadline = 0
        with self.assertRaises(TimeoutError):
            client.receive()

    def test_rpc_buffers_notifications(self):
        client = probe.Client.__new__(probe.Client)
        client.sequence = 0
        client.pending = []
        client.send = Mock()
        client.receive = Mock(side_effect=[{"method": "event"}, {"id": 1, "result": {}}])
        self.assertEqual(client.request("initialize", {}), {})
        self.assertEqual(client.notification(), {"method": "event"})

    def test_refuses_server_requests(self):
        client = probe.Client.__new__(probe.Client)
        client.deadline = probe.time.monotonic() + 1
        client.events = queue.Queue()
        client.events.put({"method": "item/commandExecution/requestApproval", "id": 9})
        client.send = Mock()
        client.receive()
        self.assertEqual(client.send.call_args.args[0]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()

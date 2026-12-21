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


if __name__ == "__main__":
    unittest.main()

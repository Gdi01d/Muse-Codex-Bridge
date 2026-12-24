"""Offline API routing and new-thread safety gates; no listeners or credentials."""
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import doorbell_context as context
import doorbell_queue_server as api
from doorbell_rotation import CARD_FIELDS
from doorbell_window import HTML


class ContextApiTests(unittest.TestCase):
    def test_release_update_includes_version_fields_without_error(self):
        result = api.release_update(self.root)
        self.assertEqual(result["version"], api.VERSION)
        self.assertIn("update_available", result)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.handler = object.__new__(api.Handler)
        self.handler.server = SimpleNamespace(state_dir=self.root, workspace=str(self.root))
        self.handler.headers = {}
        self.response = None
        self.handler._send = self.capture

    def capture(self, code, body):
        self.response = (code, body)

    def request(self, method, path, body=None, authorized=True):
        self.handler.path = path
        self.handler.authorized = lambda: authorized or self.capture(401, {'error': 'denied'})
        if method == 'GET':
            self.handler.do_GET()
        else:
            raw = json.dumps(body).encode()
            self.handler.headers['Content-Length'] = str(len(raw))
            self.handler.rfile = io.BytesIO(raw)
            self.handler.do_POST()
        return self.response

    def test_adoption_is_metadata_only_and_pins_desktop_dispatch(self):
        thread_id = "00000000-0000-0000-0000-000000000001"
        link = "codex://threads/" + thread_id
        thread = {"id": thread_id, "cwd": str(self.root), "preview": "preview",
                  "turns": [{"text": "not returned"}]}
        with patch.object(api, "inspect_codex", return_value={"thread": thread}) as inspect:
            code, response = self.request("GET", "/adopt/resolve?thread=" + link)
            self.assertEqual(code, 200)
            self.assertNotIn("turns", response["thread"])
            inspect.assert_called_once_with("thread/read", {"threadId": thread_id, "includeTurns": False},
                                            str(self.root))
            registration = {"project": "test", "workspace": str(self.root), "thread": link}
            self.assertEqual(self.request("POST", "/adopt/register", registration)[0], 400)
            registration["confirmed"] = True
            self.assertEqual(self.request("POST", "/adopt/register", registration, False)[0], 401)
            self.assertEqual(self.request("POST", "/adopt/register", registration)[0], 200)
        self.assertFalse((self.root / "local-queue").exists())
        code, response = self.request("POST", "/task", {"adopted_project": "test", "spec": "test"})
        self.assertEqual(code, 200)
        queued = json.loads((self.root / "local-queue" / response["queued"]).read_text(encoding="utf-8"))
        self.assertEqual(queued["thread_id"], thread_id)
        self.assertEqual(queued["mode"], "existing")
        self.assertIs(queued["desktop_only"], True)

    def test_pending_only_blocks_resubmission(self):
        import hashlib
        key = "pending-only"
        self.handler.headers = {"Idempotency-Key": key}
        pending = self.root / "local-pending"
        pending.mkdir()
        (pending / (hashlib.sha256(key.encode()).hexdigest() + ".json")).write_text(
            '{"status":"running"}', encoding="utf-8")
        self.assertEqual(self.request("POST", "/task", {"spec": "not replayed"})[0], 409)
        self.assertFalse((self.root / "local-queue").exists())

    def new_task(self):
        return {'spec': 'offline test', 'mode': 'new', 'confirmed_new': True,
                'handoff': {field: field for field in CARD_FIELDS}}

    def test_context_routes_and_persistence(self):
        status, view = self.request('GET', '/context?thread_id=thread%20one')
        self.assertEqual(status, 200)
        self.assertFalse(view['known_total'])
        self.assertEqual(view, context.snapshot(self.root, 'thread one'))
        status, settings = self.request('POST', '/context/settings', {'interval': 3})
        self.assertEqual(status, 200)
        self.assertEqual(settings['settings']['interval'], 3)
        status, calibrated = self.request('POST', '/context/calibrate', {'thread_id': 'thread one', 'count': 12})
        self.assertEqual(status, 200)
        self.assertTrue(calibrated['known_total'])
        self.assertEqual(context.snapshot(self.root, 'thread one')['count'], 12)

    def test_context_requires_existing_auth_gate(self):
        for method, path, body in [('GET', '/context?thread_id=x', None),
                                   ('POST', '/context/settings', {'interval': 2}),
                                   ('POST', '/context/calibrate', {'thread_id': 'x', 'count': 4})]:
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, body, False)[0], 401)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_context_rejects_bad_input(self):
        for method, path, body in [('GET', '/context', None),
                                   ('POST', '/context/settings', {'unknown': 1}),
                                   ('POST', '/context/calibrate', {}),
                                   ('POST', '/context/calibrate', {'thread_id': 'x', 'count': True}),
                                   ('POST', '/context/calibrate', {'thread_id': 'x', 'count': -1})]:
            with self.subTest(body=body):
                self.assertEqual(self.request(method, path, body)[0], 400)

    def test_confirmed_new_is_blocked_before_enqueue(self):
        self.handler.headers = {"Idempotency-Key": "offline-attempt"}
        with patch.object(api, "validate") as validate:
            self.assertEqual(self.request("POST", "/task", self.new_task())[0], 409)
            validate.assert_not_called()
        self.assertFalse((self.root / "local-queue").exists())

    def test_continue_without_new_gates(self):
        self.assertEqual(self.request('POST', '/task', {'spec': 'continue'})[0], 200)

    def test_global_reminder_settings_read_back(self):
        path = '/context/settings'
        self.assertEqual(self.request('GET', path)[1]['settings']['interval'], 5)
        self.assertEqual(self.request('POST', path, {'enabled': True, 'interval': 15,
                                                    'strong_at': 15, 'thresholds': None})[0], 200)
        self.assertEqual(self.request('GET', path)[1]['settings']['interval'], 15)
        self.assertEqual(self.request('POST', path, {'enabled': False})[0], 200)
        self.assertFalse(self.request('GET', path)[1]['settings']['enabled'])

    def test_ui_controls_and_confirmation_order(self):
        self.assertIn('/context/settings', HTML)
        self.assertIn('desktop_only:true', HTML)
        self.assertIn('update-banner', HTML)
        self.assertIn('tailscale-wizard', HTML)

    def test_console_stats_bind_to_explicit_elements(self):
        self.assertIn('id="task-list"', HTML)
        self.assertIn("tasks=$('#task-list')", HTML)
        self.assertIn("dispatch=$('#go').closest('.card')", HTML)
        self.assertNotIn("[overview,tasks,,dispatch]=all('.card')", HTML)
        self.assertIn("Date.parse(s.heartbeat?.time)", HTML)

if __name__ == '__main__':
    unittest.main()


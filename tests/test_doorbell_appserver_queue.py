import importlib.util
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import doorbell_appserver as app
import chief_cat_doorbell as bell
import doorbell_scheduler as scheduler


class AppserverQueueTests(unittest.TestCase):
    def test_resume_uses_same_thread_and_utf8(self):
        c = Mock()
        c.request.side_effect = [{}, {}, {}, {'turn': {'id': 't'}},
                                 {'data': [{'id': 'existing'}]}]
        c.notification.side_effect = [
            {'method': 'item/completed', 'params': {'threadId': 'existing',
             'turnId': 't', 'item': {'type': 'agentMessage', 'text': '你好'}}},
            {'method': 'turn/completed', 'params': {'threadId': 'existing',
             'turn': {'id': 't', 'status': 'completed'}}}]
        record = {'thread_id': 'existing'}
        result = app.dispatch(c, 'workspace', '中文項目', '只回覆你好', record, Mock())
        self.assertEqual(c.request.call_args_list[1].args[0], 'thread/resume')
        self.assertEqual(c.request.call_args_list[3].args[1]['input'][0]['text'], '只回覆你好')
        self.assertEqual(result['report'], '你好')
        self.assertEqual(result['exit_code'], 0)

    def test_progress_agreement_preserves_prompt_and_legacy_events(self):
        prompt = '\u53ea\u56de\u8986\u4f60\u597d\nMUSE_PROGRESS original agreement'
        for enabled in (False, True):
            with self.subTest(progress_agreement=enabled):
                client, emit = Mock(), Mock()
                client.request.side_effect = [{}, {}, {}, {'turn': {'id': 't'}},
                                              {'data': [{'id': 'existing'}]}]
                client.notification.side_effect = [
                    {'method': 'item/completed', 'params': {'threadId': 'existing',
                     'turnId': 't', 'item': {'type': 'agentMessage',
                     'text': 'MUSE_PROGRESS 2 blocked blocker'}}},
                    {'method': 'turn/completed', 'params': {'threadId': 'existing',
                     'turn': {'id': 't', 'status': 'completed'}}}]
                app.dispatch(client, 'workspace', 'project', prompt,
                             {'thread_id': 'existing'}, Mock(), emit=emit,
                             progress_agreement=enabled)
                turn = next(call.args[1] for call in client.request.call_args_list
                            if call.args[0] == 'turn/start')
                sent = turn['input'][0]['text']
                if enabled:
                    self.assertTrue(sent.startswith(prompt))
                    self.assertIn('不要輸出進度代碼行', sent[len(prompt):])
                    self.assertNotIn('MUSE_PROGRESS', sent[len(prompt):])
                else:
                    self.assertEqual(sent, prompt)
                emit.assert_any_call('agent/progress', {
                    'threadId': 'existing', 'turnId': 't', 'seq': 2,
                    'status': 'blocked', 'topic': 'blocker'})

    def test_pending_blocks_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'local-queue').mkdir()
            (root / 'local-pending').mkdir()
            (root / 'local-queue/a.json').write_text('{"spec":"hello"}')
            (root / 'local-pending/a.json').write_text('{}')
            with patch.object(scheduler, 'Client') as client:
                with self.assertRaisesRegex(RuntimeError, 'unknown'):
                    bell.poll_local_queue({'workspace': str(root)}, root / 'state.json')
                client.assert_not_called()

    def test_completion_after_process_exit_and_no_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'local-queue').mkdir()
            task = root / 'local-queue/a.json'
            task.write_text('{"spec":"hello", "project":"project"}')
            def dispatch(*args):
                return {'thread_id': 'id', 'exit_code': 0, 'report': '你好'}
            with patch.object(scheduler, 'Client') as client, patch.object(scheduler, 'dispatch', side_effect=dispatch):
                client.return_value.close.side_effect = lambda: self.assertFalse((root / 'local-done/a.json').exists())
                self.assertTrue(bell.poll_local_queue({'workspace': str(root)}, root / 'state.json'))
                client.return_value.close.assert_called_once()
                task.write_text('{"spec":"hello"}')
                self.assertTrue(bell.poll_local_queue({'workspace': str(root)}, root / 'state.json'))
                self.assertEqual(client.call_count, 1)
                self.assertIn('你好', (root / 'local-done/a.json').read_text(encoding='utf-8'))


class NativeProjectTests(unittest.TestCase):
    def test_existing_native_project_reused_and_pinned(self):
        root = str(Path.cwd())
        client, persist = Mock(), Mock()
        client.request.return_value = {"data": [{"id": "native", "name": "bridge", "roots": [{"path": root}]}]}
        record = {}
        self.assertEqual(app.native_project(client, root, "bridge", record, persist), "native")
        self.assertEqual(record["native_project_id"], "native")
        persist.assert_called_once()
        self.assertEqual(client.request.call_args.args[0], "project/list")

    def test_create_project_uses_stable_idempotency_key_and_actual_root(self):
        root = str(Path.cwd())
        keys = []
        for _ in range(2):
            c = Mock()
            c.request.side_effect = [{"data": []}, {"project": {"id": "created"}}]
            self.assertEqual(app.native_project(c, root, "bridge", {}, Mock()), "created")
            method, params = c.request.call_args.args
            self.assertEqual(method, "project/create")
            self.assertEqual(params["roots"], [{"path": root}])
            keys.append(params["idempotencyKey"])
        self.assertEqual(keys[0], keys[1])

    def test_ambiguous_or_wrong_pinned_root_never_reassigned(self):
        root = str(Path.cwd())
        c = Mock()
        item = {"id": "native", "name": "bridge", "roots": [{"path": root}]}
        c.request.return_value = {"data": [item, dict(item, id="duplicate")]}
        with self.assertRaisesRegex(ValueError, "native_project_id"):
            app.native_project(c, root, "bridge", {}, Mock())
        c.request.return_value = {"project": dict(item, roots=[{"path": str(Path(root).parent)}])}
        with self.assertRaisesRegex(ValueError, "工作區"):
            app.native_project(c, root, "bridge", {"native_project_id": "native"}, Mock())
        self.assertEqual(c.request.call_args.args[0], "project/read")

    def test_assignment_requires_native_acknowledgement(self):
        c = Mock()
        c.request.return_value = {"thread": {"projectId": None}}
        with self.assertRaisesRegex(RuntimeError, "不啟動"):
            app.assign_native_project(c, "existing", "native")
        c.request.assert_called_once_with("thread/metadata/update", {"threadId": "existing", "projectId": "native"})

    def test_selected_existing_chat_gets_native_assignment_before_resume_and_turn(self):
        root = str(Path.cwd())
        c = Mock()
        log = []
        def request(method, params):
            log.append((method, params))
            if method == "thread/read":
                return {"thread": {"id": "existing", "cwd": root, "projectId": None}}
            if method == "project/list":
                return {"data": [{"id": "native", "name": "bridge", "roots": [{"path": root}]}]}
            if method == "thread/metadata/update":
                return {"thread": {"projectId": "native"}}
            if method == "threadSection/list": return {"data": [{"id": "section", "name": "bridge"}]}
            if method == "turn/start": return {"turn": {"id": "turn"}}
            return {}
        c.request.side_effect = request
        c.notification.return_value = {"method": "turn/completed", "params": {"threadId": "existing", "turn": {"id": "turn", "status": "completed"}}}
        result = app.dispatch(c, root, "bridge", "test", {"thread_id": "existing"}, Mock(), section=True, selected_thread_id="existing")
        methods = [m for m, _ in log]
        self.assertLess(methods.index("thread/metadata/update"), methods.index("thread/resume"))
        self.assertLess(methods.index("thread/resume"), methods.index("turn/start"))
        self.assertNotIn("thread/start", methods)
        self.assertTrue(log[0][1]["capabilities"]["experimentalApi"])
        self.assertEqual(result["thread_id"], "existing")

    def test_workspace_mismatch_is_known_rejection_before_dispatch(self):
        workspace = Path.cwd()
        client, persist = Mock(), Mock()
        client.request.side_effect = lambda method, params: (
            {"thread": {"cwd": str(workspace.parent)}} if method == "thread/read" else {})
        result = app.dispatch(client, str(workspace), "bridge", "test", {}, persist,
                              section=True, selected_thread_id="existing", submission_id="task",
                              desktop_only=True)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason"], "thread_workspace_mismatch")
        self.assertIs(result["effects_unknown"], False)
        self.assertEqual([c.args[0] for c in client.request.call_args_list], ["initialize", "thread/read"])
        persist.assert_not_called()

    def test_new_local_thread_refuses_to_take_desktop_writer(self):
        c = Mock()
        persist = Mock()
        result = app.dispatch(c, str(Path.cwd()), "bridge", "test", {}, persist, section=True)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "desktop_owner_required")
        self.assertEqual([call.args[0] for call in c.request.call_args_list], ["initialize"])
        persist.assert_not_called()


if __name__ == '__main__':
    unittest.main()

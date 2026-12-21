import importlib.util
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import doorbell_appserver as app
import chief_cat_doorbell as bell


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

    def test_pending_blocks_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'local-queue').mkdir()
            (root / 'local-pending').mkdir()
            (root / 'local-queue/a.json').write_text('{"spec":"hello"}')
            (root / 'local-pending/a.json').write_text('{}')
            with patch.object(app, 'Client') as client:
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
            with patch.object(app, 'Client') as client, patch.object(app, 'dispatch', side_effect=dispatch):
                client.return_value.close.side_effect = lambda: self.assertFalse((root / 'local-done/a.json').exists())
                self.assertTrue(bell.poll_local_queue({'workspace': str(root)}, root / 'state.json'))
                client.return_value.close.assert_called_once()
                task.write_text('{"spec":"hello"}')
                self.assertTrue(bell.poll_local_queue({'workspace': str(root)}, root / 'state.json'))
                self.assertEqual(client.call_count, 1)
                self.assertIn('你好', (root / 'local-done/a.json').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()

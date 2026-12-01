"""Shared edits/forks retain stale-position, idle and durable replay guards."""
import copy
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mac.runtime import activate_bridge
activate_bridge()
from bridge.ipc import IPCError
from bridge.service import LiveSession
from mac.shared_bridge import SharedDesktopBridge, thread_state

THREAD = '00000000-0000-0000-0000-000000000001'
CHILD = '00000000-0000-0000-0000-000000000002'
ATTEMPT = '00000000-0000-0000-0000-000000000003'


class MessageActionTests(unittest.TestCase):
    def setUp(self):
        self.bridge = SharedDesktopBridge.__new__(SharedDesktopBridge)
        self.bridge.host = 'local'
        self.bridge.message_lock = threading.Lock()
        self.bridge.create_lock = threading.Lock()
        self.bridge.message_actions, self.bridge.creations = {}, {}
        self.bridge._save_actions, self.bridge._save_creations = Mock(), Mock()
        self.bridge.ipc = Mock(client_id='shared-app-server')
        self.bridge.ipc.requests.return_value = []
        self.session = LiveSession(THREAD)
        self.session.state = thread_state({'id': THREAD, 'name': 'Test', 'cwd': '/synthetic',
                                          'model': 'gpt-5.4', 'modelProvider': 'probe',
                                          'historyMode': 'paginated', 'status': {'type': 'idle'}}, {
            'data': [{'id': 'turn', 'status': 'completed', 'items': [
                {'id': 'u', 'type': 'userMessage', 'content': [{'type': 'text', 'text': 'Original'}]},
                {'id': 'a', 'type': 'agentMessage', 'text': 'Reply'},
            ]}],
        })
        self.session.connected, self.session.owner = True, 'shared-app-server'
        self.session.timeline.update(self.session.view())
        self.bridge._target = Mock(return_value=self.session)
        self.bridge.activate = Mock()
        self.bridge._snapshot = Mock(return_value=dict(copy.deepcopy(self.session.state), turns=[]))
        self.bridge.ipc.request.return_value = {'thread': {'id': CHILD, 'status': {'type': 'idle'}}}

    def body(self, action='edit'):
        row = self.session.timeline.rows[-1 if action == 'fork' else 0]
        return {'id': ATTEMPT, 'action': action, 'key': self.session.timeline.cursor(row['key']),
                'version': row['version'], 'text': 'Edited'}

    def test_edit_reverts_then_sends_once_and_discards_saved_tail(self):
        self.session.saved_view = self.session.view()
        body = self.body()
        result = self.bridge.message_action(THREAD, body)
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual([call.args[0] for call in self.bridge.ipc.request.call_args_list], ['thread/read', 'thread/revert', 'turn/start'])
        self.assertEqual(self.bridge.ipc.request.call_args_list[1].args[1], {'threadId': THREAD, 'beforeTurnId': 'turn'})
        self.assertEqual(self.bridge.ipc.request.call_args.args[1]['input'][0]['text'], 'Edited')
        self.assertIsNone(self.session.saved_view)
        self.assertEqual(self.bridge.message_action(THREAD, body), result)
        self.assertEqual(self.bridge.ipc.request.call_count, 3)

    def test_fork_boundary_excludes_edited_turn_but_includes_assistant_turn(self):
        for action, boundary in [('edit-fork', 'beforeTurnId'), ('fork', 'lastTurnId')]:
            with self.subTest(action=action):
                self.setUp()
                result = self.bridge.message_action(THREAD, self.body(action))
                params = self.bridge.ipc.request.call_args_list[1].args[1]
                self.assertEqual(params[boundary], 'turn')
                self.assertNotIn('lastTurnId' if boundary == 'beforeTurnId' else 'beforeTurnId', params)
                self.assertEqual(result['id'], CHILD)
                self.assertEqual(self.bridge.creations[ATTEMPT]['id'], CHILD)
                self.assertEqual(result['status'], 'created' if action == 'fork' else 'accepted')

    def test_uncertain_revert_or_send_is_never_replayed(self):
        for failure_at in (0, 1):
            with self.subTest(failure_at=failure_at):
                self.setUp()
                body = self.body()
                self.bridge.ipc.request.side_effect = [self.bridge.ipc.request.return_value] + [None] * failure_at + [IPCError('timeout')]
                with self.assertRaises(IPCError): self.bridge.message_action(THREAD, body)
                self.assertEqual(self.bridge.message_action(THREAD, body)['status'], 'unknown')
                self.assertEqual(self.bridge.ipc.request.call_count, failure_at + 2)

    def test_stale_running_pending_and_legacy_edits_do_not_mutate(self):
        for case in ('version', 'key', 'running', 'requests', 'legacy'):
            with self.subTest(case=case):
                self.setUp()
                body = self.body()
                if case in ('version', 'key'): body[case] = 'stale'
                elif case == 'running': self.session.state['threadRuntimeStatus']['type'] = 'active'
                elif case == 'requests': self.bridge.ipc.requests.return_value = [{'id': 'pending'}]
                else: self.session.state['historyMode'] = 'legacy'
                with self.assertRaises(ValueError): self.bridge.message_action(THREAD, body)
                self.bridge.ipc.request.assert_not_called()
                self.assertEqual(self.bridge.message_actions, {})

    def test_same_attempt_cannot_change_text(self):
        body = self.body()
        self.bridge.message_action(THREAD, body)
        with self.assertRaises(ValueError): self.bridge.message_action(THREAD, dict(body, text='Different'))

    def test_owner_started_work_before_status_event_does_not_get_reverted(self):
        self.bridge.ipc.request.return_value = {'thread': {'id': THREAD, 'status': {'type': 'active'}}}
        with self.assertRaises(ValueError): self.bridge.message_action(THREAD, self.body())
        self.assertEqual(self.bridge.ipc.request.call_count, 1)
        self.assertEqual(self.bridge.message_actions, {})

    def test_edit_preserves_image_inputs(self):
        image = {'type': 'localImage', 'path': '/synthetic/image.png'}
        self.session.state['turns'][0]['items'][0]['content'].append(image)
        with self.session.condition: self.session.changed()
        self.session.timeline.update(self.session.view())
        self.bridge.message_action(THREAD, self.body())
        self.assertEqual(self.bridge.ipc.request.call_args.args[1]['input'][1], image)

    def test_failed_child_activation_preserves_unsent_draft(self):
        self.bridge.activate.side_effect = IPCError('unavailable')
        body = self.body('edit-fork')
        result = self.bridge.message_action(THREAD, body)
        self.assertEqual(result['status'], 'created')
        self.assertEqual(result['draft'], 'Edited')
        self.assertEqual(self.bridge.ipc.request.call_count, 2)
        self.assertEqual(self.bridge.message_action(THREAD, body), result)


if __name__ == '__main__':
    unittest.main()

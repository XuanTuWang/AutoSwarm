"""Durable Codex destination selection, acknowledgement, and withdrawal boundaries."""
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from autoswarm import engine, handoff, handoff_queue, routed_handoff
from autoswarm.records import Records, SwarmError, read_json, write_json


PARENT = '00000000-0000-4000-8000-000000000001'
CHILD = '00000000-0000-4000-8000-000000000002'


class RoutedHandoffTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.enter = stack.enter_context
        self.addCleanup(stack.close)
        tmp = self.enter(tempfile.TemporaryDirectory())
        self.workspace = str(Path(tmp).resolve())
        self.records = Records(Path(tmp) / 'records')
        self.enter(patch.dict(os.environ, {}, clear=True))
        self.enter(patch('autoswarm.desk.codex_threads.require_thread',
                                return_value={'id': PARENT, 'workspace': self.workspace}))
        self.recipient = self.enter(patch.object(handoff, 'recipient', return_value=None))
        self.worker = self.enter(patch.object(handoff_queue, 'start'))
        self.busy = {}
        self.enter(patch.object(handoff, 'writer_status', side_effect=lambda _, thread: {
            'busy': thread in self.busy, 'owner': self.busy.get(thread, 'none')}))
        self.calls = {}
        self.launch = self.enter(patch.object(engine, 'start_call', side_effect=self.start))
        self.enter(patch.object(engine, 'inspect_call', side_effect=lambda _, key: self.calls[key]))

    def start(self, records, provider, prompt, workspace, *, codex_route, _reserved_call_id, controller, **kwargs):
        info = {'state': 'running', 'provider': provider, 'workspace': workspace, 'controller_id': controller,
                'agent_id': kwargs.get('agent_id') or _reserved_call_id, 'handle': {}, 'result': None,
                'approvals': [], 'native_session_id': None}
        self.calls[_reserved_call_id] = info
        write_json(records.call(_reserved_call_id) / 'task.json', {**info, 'codex_route': codex_route})
        return info

    def send(self, key, route='auto', **kwargs):
        return handoff.send(self.records, self.workspace, PARENT, '交接任务全文', request_id=key,
                            destination=route, title='父标题', user_approved=True,
                            **{'source_host': 'claude-code', **kwargs})

    def status(self, result):
        return handoff.status(self.records, result['receipt_id'], workspace=self.workspace, source_host='claude-code')

    def path(self, result):
        return next((self.records.home / 'handoffs').glob('*/' + result['receipt_id'] + '.json'))

    def completed(self, result, route, native_id, title, fallback=None):
        self.calls[result['call_id']].update(state='completed', native_session_id=native_id,
            handle={'destination': route, 'target_title': title, 'native_turn_id': 'turn-1', 'fallback_reason': fallback},
            result={'outcome': 'completed'})
        return self.status(result)

    def test_idle_auto_main_and_terminal_receipt_are_idempotent(self):
        sent = self.send('once')
        self.assertEqual(self.launch.call_args.kwargs['codex_route']['destination'], 'main')
        self.completed(sent, 'main', PARENT, '父标题')
        self.assertFalse(handoff_queue._step(self.records, self.path(sent)))
        self.assertEqual(self.send('once')['state'], 'completed')
        self.assertEqual({k: self.status(sent)[k] for k in ('state', 'destination', 'thread_id', 'parent_thread_id', 'title')},
                         {'state': 'completed', 'destination': 'main', 'thread_id': PARENT, 'parent_thread_id': PARENT, 'title': '父标题'})
        self.launch.assert_called_once()
        with self.assertRaises(SwarmError):
            self.send('once', 'fork')

    def test_busy_explicit_main_and_busy_after_consent_do_not_queue(self):
        self.busy[PARENT] = 'chatgpt_app'
        for args in [('main', {}), ('auto', {'approved_destination': 'main'})]:
            result = self.send(args[0], args[0], **args[1])
            self.assertEqual((result['state'], result['owner'], result['thread_id']), ('busy', 'chatgpt_app', None))
        self.launch.assert_not_called()
        self.worker.assert_not_called()

    def test_busy_auto_and_fork_run_independently_of_old_queue(self):
        self.busy[PARENT] = 'other'
        sender, _ = handoff._source(self.records, self.workspace)
        queued = self.records.home / 'handoffs' / sender['agent_id'] / ('handoff_' + 'a'*32 + '.json')
        write_json(queued, {'state': 'queued', 'thread_id': PARENT, 'enqueued_at': 0, 'expires_at': 10**12})
        for request, planned in [('auto', 'side'), ('fork', 'fork')]:
            with self.subTest(request=request):
                sent = self.send(request, request)
                self.assertEqual(self.launch.call_args.kwargs['codex_route']['destination'], planned)
                reason = 'parent_writer_busy' if request == 'auto' else None
                receipt = self.completed(sent, 'fork', CHILD, 'Claude · 摘要（来自 父标题）', reason)
                self.assertEqual((receipt['title'], receipt['thread_id'], receipt['parent_thread_id'],
                                  receipt['destination'], receipt['fallback_reason']),
                                 ('Claude · 摘要（来自 父标题）', CHILD, PARENT, 'fork', reason))
        self.assertEqual(read_json(queued)['state'], 'queued')

    def test_idle_side_is_reused_only_for_its_sender_and_parent(self):
        first = self.send('side1', 'side')
        self.completed(first, 'side', CHILD, '附属标题')
        self.send('side2', 'side')
        self.assertEqual(self.launch.call_args.kwargs['codex_route']['reuse_thread_id'], CHILD)
        self.assertIsNone(self.launch.call_args.kwargs['agent_id'])  # A late fork must not replace the original identity.
        self.send('other-sender', 'side', source_host='dsh')
        self.assertNotIn('reuse_thread_id', self.launch.call_args.kwargs['codex_route'])
        self.busy[CHILD] = 'chatgpt_app'
        self.send('occupied', 'side')
        self.assertNotIn('reuse_thread_id', self.launch.call_args.kwargs['codex_route'])

    def test_native_approval_then_failure_after_ack_are_visible(self):
        sent = self.send('request', 'fork')
        info = self.calls[sent['call_id']]
        info.update(native_session_id=CHILD, handle={'destination': 'fork', 'target_title': '来源', 'native_turn_id': 'turn1'},
                    approvals=[{'kind': 'approval_required', 'native_request': {'operation': 'example'}, 'request_file': '/private'}])
        waiting = self.status(sent)
        self.assertEqual(waiting['state'], 'needs_approval')
        self.assertEqual(waiting['approvals'], [{'kind': 'approval_required', 'native_request': {'operation': 'example'}}])
        self.assertTrue(handoff_queue._step(self.records, self.path(sent)))
        info.update(result={'outcome': 'failed', 'error_code': 'usage_limit_exceeded'}, approvals=[])
        self.assertFalse(handoff_queue._step(self.records, self.path(sent)))
        self.assertEqual(self.status(sent)['delivery'], {'state': 'failed', 'error_code': 'usage_limit_exceeded', 'continued': True})

    def test_withdraw_orders_against_first_native_send(self):
        sent = self.send('withdraw', 'fork')
        withdrawn = handoff.withdraw(self.records, sent['receipt_id'], workspace=self.workspace, source_host='claude-code')
        self.assertEqual(withdrawn['delivery'], {'state': 'not_sent', 'continued': False, 'error_code': 'withdrawn'})
        with self.assertRaises(SwarmError) as stop:
            routed_handoff.begin_turn(self.records, sent['call_id'])
        self.assertEqual(stop.exception.code, 'withdrawn')
        other = self.send('already-sending', 'fork')
        routed_handoff.begin_turn(self.records, other['call_id'])
        with self.assertRaises(SwarmError) as late:
            handoff.withdraw(self.records, other['receipt_id'], workspace=self.workspace, source_host='claude-code')
        self.assertEqual(late.exception.code, 'handoff_not_withdrawable')
        with self.assertRaises(SwarmError):
            routed_handoff.begin_turn(self.records, other['call_id'])

    def test_project_service_receipts_are_scoped_to_the_verified_host(self):
        first = self.send('same-key', 'side')
        second = self.send('same-key', 'side', source_host='dsh')
        self.assertNotEqual(first['receipt_id'], second['receipt_id'])
        for method in (handoff.status, handoff.withdraw):
            with self.assertRaises(SwarmError) as error:
                method(self.records, first['receipt_id'], workspace=self.workspace, source_host='dsh')
            self.assertEqual(error.exception.code, 'handoff_not_found')

    def test_native_parent_binding_is_not_adopted_by_the_sender(self):
        self.recipient.return_value = {'agent_id': 'main_' + 'f'*32, 'call_id': None, 'owner_id': None}
        self.send('borrow', 'main')
        args = self.launch.call_args.kwargs
        self.assertIsNone(args['agent_id'])
        self.assertTrue(handoff.messages.borrows_thread({'codex_route': args['codex_route']}, PARENT))

    def test_temporarily_unreadable_native_call_is_still_observed(self):
        sent = self.send('retry-read', 'fork')
        with patch.object(engine, 'inspect_call', side_effect=OSError('unavailable')):
            self.assertTrue(handoff_queue._step(self.records, self.path(sent)))
            self.assertEqual(self.status(sent)['state'], 'unknown')
        self.completed(sent, 'fork', CHILD, '已完成')
        self.assertFalse(handoff_queue._step(self.records, self.path(sent)))
        self.assertEqual(self.status(sent)['state'], 'completed')

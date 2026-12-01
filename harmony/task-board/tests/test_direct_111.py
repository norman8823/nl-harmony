"""Direct #111 proof: actual handlers; isolated tasks and simulated providers."""
import test_task_continuation as c
import test_chat_execution as chat
from unittest import mock
from harmony import task_queue


class PendingContinuation(c.Exhausted):
    def setUp(self):
        super().setUp()
        from test_stop_orchestration import legacy_controls
        legacy_controls(self.board_obj())  # explicitly retain legacy queue-pause compatibility coverage

    def _crash_continuation_activation(self, *, after_claim):
        self.exhaust()
        offered = self.prepare()[1]
        self.write(c.todo_ticket(6))
        self.start(6, request_id='busy-holder-0006')
        self.assertEqual(self.decide_approval(5, offered['approval_request'])[0], 200)
        intent = self.ledger()['pending_intent'].copy()
        self.assertEqual(self.run_to_end(6), 'awaiting_gate')
        original = c.te.after_decision
        class Crash(BaseException):
            pass
        def interrupted(*args, **kwargs):
            from harmony import task_continuation
            # The shared planner probes an approved operation before settling
            # the old queue holder. Interrupt only its actual admission seam.
            if task_continuation.admission_problem(args[0], 5, kwargs.get('live', [])):
                return original(*args, **kwargs)
            if after_claim:
                self.assertEqual(original(*args, **kwargs)['outcome'], 'dispatched')
            raise Crash()
        with mock.patch.object(c.te, 'after_decision', side_effect=interrupted):
            with self.assertRaises(Crash):
                self.chain()
        qstore = task_queue.QueueStore(self.workflow)
        durable = qstore.load()
        self.assertEqual(durable['current']['request_id'], intent['request_id'])
        self.assertTrue(durable['current']['continuation'])
        self.assertEqual(self.launched(5), ['5-w1'])
        task_queue.set_operator_pause(self.board_obj(), paused=True, expected_revision=durable['revision'],
                                      actor='human', now=c.te._now())
        self.assertEqual(self.chain()['dispatched'], [])
        paused = qstore.load()
        self.assertEqual(paused['current']['request_id'], intent['request_id'])
        task_queue.set_operator_pause(self.board_obj(), paused=False, expected_revision=paused['revision'],
                                      actor='human', now=c.te._now())
        self.chain()
        self.chain()
        self.assertEqual(self.launched(5), ['5-w1', '5-w2'])
        self.assertEqual(self.ledger()['active']['request_id'], intent['request_id'])
        self.assertIsNone(self.ledger()['pending_intent'])

    def test_restart_after_selection_before_continuation_claim(self):
        self._crash_continuation_activation(after_claim=False)

    def test_restart_after_continuation_claim_before_queue_settlement(self):
        self._crash_continuation_activation(after_claim=True)

    def test_busy_approved_continuation_waits_without_activation_then_starts_once(self):
        self.exhaust()
        self.assertFalse(task_queue.contains(self.board_obj(), 5))
        offered = self.prepare()[1]
        graph = (self.workflow / 'graphs/5.json').read_bytes()
        self.write(c.todo_ticket(6))
        self.start(6, request_id='busy-holder-0006')
        status, approved = self.decide_approval(5, offered['approval_request'])
        self.assertEqual(status, 200, approved)
        self.assertEqual(approved['kickoff']['outcome'], 'queued', approved)
        self.assertTrue(task_queue.contains(self.board_obj(), 5))
        self.assertEqual(self.ticket(5)['board']['stage'], 'Next')
        self.assertEqual(self.ticket(5)['status'], 'READY')
        self.assertEqual((self.workflow / 'graphs/5.json').read_bytes(), graph)
        self.assertIsNotNone(self.ledger()['pending_intent'])
        self.assertEqual(self.launched(5), ['5-w1'])
        self.assertEqual(self.run_to_end(6), 'awaiting_gate')
        def pause_selected(board, task_id, workflow_id):
            q = task_queue.QueueStore(self.workflow).load()
            task_queue.set_operator_pause(board, paused=True, expected_revision=q['revision'], actor='human', now=c.te._now())
            self.fake_dispatch(board, task_id, workflow_id)
        pending = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
            now=c.te._now(), dispatch=pause_selected, probe=c.ok_probe, runs_dir=self.runs)
        self.assertEqual(pending['dispatched'], [])
        self.assertEqual(self.ledger()['active']['state'], 'dispatch_pending')
        q = task_queue.QueueStore(self.workflow).load()
        task_queue.set_operator_pause(self.board_obj(), paused=False, expected_revision=q['revision'], actor='human', now=c.te._now())
        advanced = self.chain()
        self.assertEqual(advanced['dispatched'], [(5, '5-w2')], advanced)
        self.chain()
        self.assertEqual(self.launched(5), ['5-w1', '5-w2'])
        self.assertIsNone(self.ledger()['pending_intent'])

    def test_parked_failure_is_not_operational_queue_membership(self):
        self.exhaust()
        self.assertFalse(task_queue.contains(self.board_obj(), 5))
        q = self.queue()
        self.assertEqual(q['entries'], [])
        self.assertEqual(q['state'], 'empty')
        self.assertEqual(self.ticket(5)['board']['stage'], 'Blocked')
        self.assertTrue(self.ledger()['history'])


class StaleProgress(chat.ChatFixture):
    def test_old_chat_progress_cannot_restore_resolved_approval_hold(self):
        self.write(chat.todo_ticket(granted=False))
        offered = self.offer()
        revision = self.ticket(5)['board']['revision']
        self.decide(offered)
        status, result = self.call('PATCH', '/api/tasks/5', {'expected_revision': revision,
            'stage': 'Blocked', 'next_action': 'Awaiting the old execution approval'})
        self.assertEqual(status, 409, result)
        self.assertEqual(self.ticket(5)['board']['stage'], 'In Progress')
        self.assertEqual(len(self.launches), 1)

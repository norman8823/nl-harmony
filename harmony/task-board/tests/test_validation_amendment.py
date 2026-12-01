"""A new validation decision changes only named tests on the same stopped graph."""
import copy
import json
import sys
from types import SimpleNamespace
from unittest import TestCase, mock

from harmony import project_setup, task_evidence, task_queue, task_readiness, task_validation_amendment
from test_task_kickoff import QueueFixture, claude_events, codex_events, te, todo_ticket, verdict


class AmendmentFixture(QueueFixture):
    budget_settings = {}
    node = 'tests/test_native.py::test_baseline'
    diagnostic = 'AssertionError: baseline only'

    def setUp(self):
        super().setUp()
        self.suite = project_setup.adapter_suite({'argv': [sys.executable, '-m', 'pytest', '-q', 'tests/'], 'cwd': '.'})
        self.profile = {'test_suites': [self.suite], 'readiness': [
            {'kind': 'environment', 'argv': [sys.executable, '-c', 'pass'], 'cwd': '.'}]}
        self.assertIsNone(project_setup._ensure_adapters(self.repo, [self.suite]))
        self.configure({'execution': {'version': 1, 'correction_ceiling': 1, 'validation': self.profile, **self.budget_settings}}, validation=False)
        self.failing_log = f'FAILED {self.node} - {self.diagnostic}\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n'
        self.edits = []
        for patch in (mock.patch.object(task_evidence, 'FINGERPRINT', return_value='checkout-v1'),
                      mock.patch.object(task_evidence, 'RUNTIME', return_value='runtime-v1'),
                      mock.patch.object(task_evidence, 'RUN_SUITE', side_effect=self.run_suite)):
            patch.start()
            self.addCleanup(patch.stop)
        for task_id in (5, 6):
            self.write(todo_ticket(task_id, granted=False, release_required=False))
            status, added = self.call('POST', '/api/queue/add', {'task_id': task_id, 'expected_revision': 1, 'stage_only': True})
            self.assertEqual(status, 200, added)
            self.assertEqual(self.decide_approval(task_id, added['approval']['approval_request'])[0], 200)
        self.assertEqual(self.act('advance')[0], 200)
        diagnosis = {'class': 'scope_permission_decision', 'reason': 'Existing out-of-scope failure',
                     'decision_needed': 'Approve an exclusion of this one baseline test', 'evidence': ['prior.log']}
        invoke, calls = self.genuine(lambda n, spec: (claude_events('HARMONY_BLOCKER ' + json.dumps(diagnosis))
                                      if spec['role'] == 'correction' else claude_events(), 0))
        self.assertEqual(self.work(invoke), 'stopped')
        self.assertEqual([c['role'] for c in calls], ['writer', 'correction'], self.ledger()['active'].get('reason'))
        self.chain(exited=(5, '5-w1'))
        self.assertEqual(self.queue()['paused']['kind'], 'serial_failure')
        self.original = self.ledger()['active']
        self.old_queue = copy.deepcopy(self.queue()['entries'])
        self.old_successor = self.ticket(6)
        self.old_graph = self.graph()
        folder = self.workflow / 'evidence'
        folder.mkdir(exist_ok=True)
        self.baseline = folder / 'baseline.log'
        self.baseline.write_text(self.failing_log)
        (folder / 'amendment.json').write_text(json.dumps({'task_id': 5, 'workflow_id': '5-w1', 'base_commit': 'a' * 40,
            'matching_check_results': [{'check': self.suite['pattern'], 'baseline_log': self.baseline.name,
                'nodes': [{'outcome': 'FAILED', 'node': self.node, 'diagnostic': self.diagnostic}]}]}))

    def run_suite(self, spec):
        original = self.suite['pattern'] in spec['command']
        self.edits.append(spec['command'])
        return {'exit_code': int(original), 'output': self.failing_log if original else
                'test_existing_project_checks ... ok\n\nRan 1 test in 0.1s\n\nOK\n', 'error': None}

    def prepare(self):
        return self.call('POST', '/api/tasks/5/continuation', {'request_id': 'validation-amendment-fixture',
            'expected_revision': self.ticket(5)['board']['revision'], 'validation_evidence': 'evidence/amendment.json'})

    def install_updated_profile(self):
        replacement = project_setup.adapter_suite(
            {'argv': [sys.executable, '-m', 'pytest', '-q', 'tests/', '-p', 'no:cacheprovider'], 'cwd': '.'})
        self.assertIsNone(project_setup._ensure_adapters(self.repo, [replacement]))
        profile = {**self.profile, 'test_suites': [replacement]}
        raw = {'execution': {'version': 1, 'correction_ceiling': 1, 'validation': profile}}
        (self.repo / 'harmony.json').write_text(json.dumps(raw))
        self.configure(raw, validation=False)
        return profile


class ValidationAmendment(AmendmentFixture):
    def test_saved_scope_recovery_requires_explicit_approval_and_restores_same_workflow(self):
        self.exercise_saved_scope(False)

    def test_verbatim_criteria_recover_the_same_workflow(self):
        self.exercise_saved_scope(True)

    def test_scope_decision_on_failed_correction_retries_it_once(self):
        # A correction can record the decision while its graph node fails readiness.
        stopped = self.original['attempts'][-1]
        node = next(n for n in self.old_graph['nodes'] if n['id'] == stopped['node'])
        node.update(state='failed', run_ids=[], reason=stopped['run_id'] + ': readiness failure')
        self.graph_store().write(self.old_graph)
        self.exercise_saved_scope(True, retry=True)

    def exercise_saved_scope(self, repeat_criteria, retry=False):
        board = self.board_obj()
        raw = {'execution': {'version': 1, 'correction_ceiling': 1, 'validation': self.profile}}
        (self.repo / 'harmony.json').write_text(json.dumps(raw))
        ticket = self.ticket(5)
        scope = {**ticket['scope'], 'in_scope': ['Existing caller only']}
        definition = {'scope': scope}
        if repeat_criteria:
            definition['acceptance_criteria'] = ticket['acceptance_criteria']
        proposal = task_readiness.propose(board, 5, definition=definition,
            expected_revision=ticket['board']['revision'], actor='test', now=te._now(), via='test')['proposal']
        task_readiness.save(board, 5, expected_revision=self.ticket(5)['board']['revision'],
            proposal_id=proposal['id'], actor='test', now=te._now(), via='test',
            runs_dir=self.runs, config=self.httpd.execution_config())
        retired = self.ledger()['history'][-1]
        self.assertEqual(retired['outcome'], 'superseded')
        self.assertIsNone(self.ledger()['active'])
        if repeat_criteria:
            saved = self.ticket(5)
            altered = copy.deepcopy(saved)
            altered['acceptance_criteria'] = [*altered['acceptance_criteria'], 'different terms']
            self.write(altered)
            status, refusal = self.act('decide', decision='continue', task_id=5)
            self.assertEqual(status, 409, refusal)
            self.assertIsNone(self.ledger()['pending_intent'])
            self.write(saved)
        status, offered = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, offered)
        approval = offered['recovery']['approval_request']
        self.assertEqual(approval['execution_offer']['validation_amendment']['source'], 'saved_scope')
        self.assertEqual(approval['execution_offer']['resolves_decision']['workflow_id'], '5-w1')
        self.assertEqual(offered['recovery']['dispatch'], False)
        self.assertIsNone(self.ledger()['active'])
        self.assertEqual(self.ledger()['history'][-1], retired)
        status, same = self.call('POST', '/api/tasks/5/chat/offer', {})
        self.assertEqual(status, 200, same)
        self.assertEqual(same['terms']['approval_request_id'], approval['id'])
        with mock.patch.object(task_queue.task_branches, 'start_problem', return_value='Checkout temporarily busy'):
            status, result = self.decide_approval(5, approval)
        self.assertEqual(status, 200, result)
        self.assertFalse(result['kickoff']['dispatch'], result)
        recorded = self.ticket(5)
        self.assertEqual(recorded['approval_requests'][-1]['state'], 'approved')
        self.assertIsNone(self.ledger()['active'])
        self.assertEqual(self.queue()['paused']['task_id'], 5)
        status, inspect = self.call('GET', '/api/board/5')
        self.assertEqual(status, 200, inspect)
        self.assertEqual(inspect['card']['execution']['state'], 'approved_waiting')
        self.assertEqual(inspect['card']['execution']['reason'], 'Checkout temporarily busy')
        self.assertEqual(inspect['card']['execution']['continue_action'], 'activate_approved')
        self.assertEqual(self.queue()['paused']['execution']['reason'], 'Checkout temporarily busy')
        status, result = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, result)
        self.assertTrue(result['recovery']['dispatch'], result)
        self.assertEqual(self.ticket(5), recorded)
        status, inspect = self.call('GET', '/api/board/5')
        self.assertEqual(status, 200, inspect)
        self.assertEqual(inspect['card']['board']['stage'], 'In Progress')
        self.assertIsNone(inspect['card']['board']['gate'])
        self.assertEqual(inspect['card']['execution']['state'], 'launching')
        self.assertEqual(self.queue()['current']['verdict'], 'running')  # the queue holds this worker's slot
        _, listing = self.call('GET', '/api/board')
        listed = next(card for card in listing['cards'] if card['id'] == 5)
        self.assertEqual(listed['board'], inspect['card']['board'])
        ledger = self.ledger()
        self.assertEqual(ledger['sequence'], 1)
        self.assertEqual(ledger['active']['workflow_id'], '5-w1')
        self.assertEqual(ledger['active']['attempts'], retired['attempts'])
        self.assertEqual(ledger['active']['restored_scope_save']['outcome'], 'superseded')
        self.assertEqual(ledger['history'], [])
        self.assertEqual(self.graph(), self.old_graph)
        self.assertEqual(self.queue()['current']['workflow_id'], '5-w1')
        previous = copy.deepcopy(self.ledger())
        status, replay = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, replay)
        self.assertFalse(replay['recovery']['dispatch'])
        self.assertEqual(replay['recovery']['workflow_id'], '5-w1')
        self.assertEqual(self.ledger(), previous)
        self.assertEqual(self.ticket(6), self.old_successor)
        with mock.patch.object(task_evidence, 'RUN_SUITE', return_value={
                'exit_code': 0, 'output': 'Ran 1 test in 0.1s\n\nOK\n', 'error': None}):
            invoke, calls = self.genuine(lambda n, spec: (
                claude_events() if spec['role'] == 'correction' else codex_events(verdict('pass')), 0))
            result = self.work(invoke)
            self.assertEqual(result, 'awaiting_gate', (self.ledger()['active'] or {}).get('reason'))
        self.assertEqual([call['role'] for call in calls], ['correction', 'reviewer'] if retry else ['reviewer'])
        self.assertEqual(self.chain(exited=(5, '5-w1'))['dispatched'], [(6, '6-w1')])

    def test_continue_discovers_changed_project_checks_and_approves_only_the_existing_workflow(self):
        profile = self.install_updated_profile()
        checks_before = list(self.edits)
        status, result = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, result)
        request = result['recovery']['approval_request']
        terms = request['execution_offer']['validation_amendment']
        self.assertEqual(terms['source'], 'project_profile')
        self.assertEqual(terms['workflow_id'], '5-w1')
        self.assertEqual(self.edits, checks_before)
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.queue()['paused']['task_id'], 5)
        status, decided = self.decide_approval(5, request)
        self.assertEqual(status, 200, decided)
        self.assertTrue(decided['kickoff']['dispatch'], decided['kickoff'])
        self.assertEqual(self.ledger()['active']['settings']['validation'], profile)
        self.assertEqual(self.ledger()['active']['attempts'], self.original['attempts'])
        self.assertEqual(self.graph(), self.old_graph)
        self.assertEqual(self.queue()['current']['workflow_id'], '5-w1')
        self.assertEqual([row['task_id'] for row in self.queue()['entries']], [6])
        self.assertEqual(self.ticket(6), self.old_successor)
        self.assertNotIn('execution_settings', self.ticket(5))
        invoke, calls = self.genuine(lambda n, spec: (codex_events(verdict('pass')), 0))
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([call['role'] for call in calls], ['reviewer'])

    def test_reject_keeps_queue_head_and_does_not_regenerate_the_same_decision(self):
        self.install_updated_profile()
        status, result = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, result)
        request = result['recovery']['approval_request']
        self.assertEqual(self.decide_approval(5, request, 'defer')[0], 200)
        status, result = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, result)
        self.assertEqual(result['recovery']['outcome'], 'held')
        self.assertIn('was rejected', result['message'])
        self.assertEqual(len(self.ticket(5)['approval_requests']), 2)
        self.assertEqual(self.ledger()['active'], self.original)
        self.assertEqual(self.queue()['paused']['task_id'], 5)
        self.assertEqual([row['task_id'] for row in self.queue()['entries']], [6])
        self.assertEqual(self.ticket(6), self.old_successor)
        self.assertEqual(len(self.launches), 1)

    def test_later_queue_stop_prevents_approval_of_a_stale_automatic_proposal(self):
        self.install_updated_profile()
        status, result = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, result)
        request = result['recovery']['approval_request']
        self.assertEqual(self.act('decide', decision='stop', task_id=5)[0], 200)
        status, result = self.decide_approval(5, request)
        self.assertEqual(status, 409, result)
        self.assertEqual(self.ledger()['active'], self.original)
        self.assertEqual(self.queue()['paused']['task_id'], 5)
        self.assertEqual(len(self.launches), 1)

    def test_approve_narrow_change_resume_review_and_handoff_without_another_approval(self):
        status, offered = self.prepare()
        self.assertEqual(status, 200, offered)
        request = offered['approval_request']
        self.assertEqual(request['execution_offer']['validation_amendment']['excluded'], {self.suite['pattern']: [self.node]})
        self.assertEqual(self.ledger()['active'], self.original)
        self.assertNotIn('execution_settings', self.ticket(5))
        self.assertEqual(len(self.launches), 1)
        status, approved = self.decide_approval(5, request)
        self.assertEqual(status, 200, approved)
        self.assertTrue(approved['kickoff']['dispatch'], approved['kickoff'])
        self.assertEqual(self.queue()['current']['workflow_id'], '5-w1')
        self.assertEqual(self.queue()['entries'], self.old_queue)
        self.assertEqual(self.ticket(6), self.old_successor)
        active = self.ledger()['active']
        self.assertEqual(active['attempts'], self.original['attempts'])
        self.assertEqual(self.graph(), self.old_graph)
        self.assertEqual(active['authorization']['approval_request_id'], request['id'])
        self.assertEqual(self.ledger()['sequence'], 1)
        self.assertEqual(self.httpd.execution_config()['validation'], self.profile)
        self.assertEqual(self.decide_approval(5, request)[0], 200)
        self.assertEqual(len(self.launches), 2)
        invoke, calls = self.genuine(lambda n, spec: (codex_events(verdict('pass')), 0))
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([c['role'] for c in calls], ['reviewer'])
        self.assertEqual(self.chain(exited=(5, '5-w1'))['dispatched'], [(6, '6-w1')])
        self.assertEqual(self.ticket(5)['status'], 'DONE')
        self.assertEqual(len(self.ticket(5)['approval_requests']), 2)
        self.assertEqual(self.ledger(6)['active']['settings']['validation'], self.profile)

    def test_reject_mismatched_baseline_and_changed_evidence(self):
        self.baseline.write_text(self.failing_log.replace(self.diagnostic, 'AssertionError: new regression'))
        self.assertEqual(self.prepare()[0], 409)
        self.baseline.write_text(self.failing_log)
        status, offered = self.prepare()
        self.assertEqual(status, 200, offered)
        prior_approval = copy.deepcopy(self.ticket(5)['approvals']['task_execute'])
        self.baseline.write_text(self.failing_log + 'different evidence\n')
        status, result = self.decide_approval(5, offered['approval_request'])
        self.assertEqual(status, 409, result)
        self.assertEqual(self.ticket(5)['approvals']['task_execute'], prior_approval)
        self.assertEqual(self.ledger()['active'], self.original)
        self.assertEqual(self.queue()['entries'], self.old_queue)
        self.assertEqual(len(self.launches), 1)

    def test_chat_can_approve_the_same_pending_amendment(self):
        status, offered = self.prepare()
        self.assertEqual(status, 200, offered)
        status, shown = self.call('POST', '/api/tasks/5/chat/offer', {})
        self.assertEqual(status, 200, shown)
        self.assertEqual(shown['state'], 'awaiting_approval')
        self.assertEqual(shown['terms']['approval_request_id'], offered['approval_request']['id'])
        status, result = self.call('POST', '/api/tasks/5/chat/decide', {
            'request_id': shown['request_id'], 'decision': 'approve',
            **{k: shown['terms'][k] for k in ('approval_request_id', 'binding_token', 'execution_sha')}})
        self.assertEqual(status, 200, result)
        self.assertTrue(result['launched'], result)
        self.assertEqual(self.queue()['current']['workflow_id'], '5-w1')

    def test_explicit_later_recovery_does_not_replay_the_old_amendment(self):
        from harmony import task_transition

        _, offered = self.prepare()
        request = offered['approval_request']
        self.assertEqual(self.decide_approval(5, request)[0], 200)
        resolution = {'workflow_id': '5-w1', 'kind': 'restore_approved_environment'}
        with mock.patch.object(task_transition, 'plan', return_value={'state': 'resume'}), \
                mock.patch.object(task_transition, 'continue_task', return_value={
                    'task_id': 5, 'workflow_id': '5-w1', 'outcome': 'held', 'dispatch': False,
                    'message': 'Rechecked the current stop',
                }) as resume:
            status, response = self.call('POST', '/api/tasks/5/chat/decide', {
                'request_id': 'explicit-recovery-fixture', 'decision': 'approve',
                'approval_request_id': request['id'], 'binding_token': request['binding_token'],
                'execution_sha': request['execution_offer']['execution_sha'], 'environment_resolution': resolution,
            })
        self.assertEqual(status, 200, response)
        self.assertEqual(response['state'], 'held')
        self.assertEqual(resume.call_args.kwargs['environment_resolution'], resolution)
        self.assertEqual(len(self.ticket(5)['approval_requests']), 2)
        self.assertEqual(len(self.launches), 2)



class ScopeBudgetAmendment(AmendmentFixture):
    budget_settings = {'budget': {'max_minutes': 20}}

    def test_combined_decision_is_bound_before_dispatch_and_replay_is_idempotent(self):
        board = self.board_obj()
        (self.repo / 'harmony.json').write_text(json.dumps({'execution': {'version': 1,
            'correction_ceiling': 1, 'validation': self.profile, **self.budget_settings}}))
        ticket = self.ticket(5)
        proposal = task_readiness.propose(board, 5, definition={'scope': {**ticket['scope'], 'in_scope': ['loan.py']}},
            rationale='Budget draft: +15 minutes, cap 35 with prior usage retained.',
            expected_revision=ticket['board']['revision'], actor='fixture', now=te._now(), via='test')['proposal']
        status, opened = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, opened)
        offer = opened['recovery']['approval_request']
        terms = offer['execution_offer']['validation_amendment']
        self.assertEqual(terms['proposal_id'], proposal['id'])
        self.assertEqual(terms['additional_budget'], {'max_minutes': 15})
        self.assertEqual(self.ledger()['active']['state'], 'stopped')
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 20})
        with mock.patch.object(task_queue.task_branches, 'start_problem', return_value='fixture admission hold'):
            status, held = self.decide_approval(5, offer)
        self.assertEqual(status, 200, held)
        self.assertFalse(held['kickoff']['dispatch'], held)
        self.assertEqual(self.ticket(5)['scope'], ticket['scope'])
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 20})
        status, resumed = self.act('decide', decision='continue', task_id=5)
        self.assertEqual(status, 200, resumed)
        self.assertTrue(resumed['recovery']['dispatch'], resumed)
        current = self.ledger()['active']
        self.assertEqual(te.effective_budget(current), {'max_minutes': 35})
        self.assertEqual(current['attempts'], self.original['attempts'])
        self.assertEqual(self.ticket(5)['scope']['in_scope'], ['loan.py'])
        self.assertEqual(self.ledger()['budget_grants'][0]['execution_sha'], current['execution_sha'])
        _, again = self.decide_approval(5, offer)
        self.assertFalse(again['kickoff']['dispatch'], again)
        self.assertEqual(len(self.ledger()['budget_grants']), 1)
        prompt, _ = te._phase_prompt(board, 5, 'reviewer', self.ticket(5), self.graph(), current['settings'],
                                     current, te.load_config(self.repo), '', 'codex')
        self.assertIn(f"approved saved scope {proposal['id']}", prompt)
        self.assertIn('Prior usage counts', prompt)
        self.assertNotIn('baseline-confirmed validation exceptions', prompt)

class ExactPytestSelection(TestCase):
    def test_a_similarly_named_case_is_still_required(self):
        node = 'tests/test_native.py::test_baseline'
        items = [SimpleNamespace(nodeid=node), SimpleNamespace(nodeid=node + '_regression')]
        notified = mock.Mock()

        def pytest_main(args, plugins):
            self.assertEqual(args, ['tests/'])
            for plugin in plugins:
                plugin.pytest_collection_modifyitems(SimpleNamespace(hook=notified), items)
            return 0

        with mock.patch.object(sys, 'argv', ['-c', node, '--', 'tests/']), \
             mock.patch.dict(sys.modules, {'pytest': SimpleNamespace(main=pytest_main)}), \
             self.assertRaises(SystemExit) as outcome:
            exec(task_validation_amendment.PYTEST_EXACT, {})
        self.assertEqual(outcome.exception.code, 0)
        self.assertEqual([i.nodeid for i in items], [node + '_regression'])
        self.assertEqual([i.nodeid for i in notified.pytest_deselected.call_args.kwargs['items']], [node])

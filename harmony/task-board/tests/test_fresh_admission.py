"""Fresh-task pause exceptions through real preparation, approval, ledger and worker gates. No providers."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from test_task_kickoff import WorkerFixture, todo_ticket, te, ok_probe, task_queue
from harmony import project_settings, task_transition, task_chat, task_evidence, kanban_intake


class FreshAdmission(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.configure({'execution': {'version': 1, 'budget': {'max_minutes': 20},
                        'unattended': {'validation_retries': 2, 'recovery_retries': 2}}})
        self.write(todo_ticket(granted=False, release_required=False,
                   scope={'summary': 'Normalize ordinal and ampersand equivalence offline'},
                   acceptance_criteria=['Both normalization paths preserve meaningful address differences']))
        (self.repo / 'tests').mkdir(exist_ok=True)
        (self.repo / 'tests/test_widget.py').write_text('import unittest\nclass T(unittest.TestCase):\n def test_widget(self): pass\n')
        self.qs = task_queue.QueueStore(self.workflow)
        with self.qs.locked():
            q = self.qs.load(); q['operator_pause'] = {'by': 'human', 'at': te._now()}
            q['orchestration_stop'] = {'by': 'human', 'at': te._now()}; self.qs.write(q)
        self.old_queue = self.qs.load()

    def preview(self, **kw):
        return kanban_intake.preview(self.board_obj(), self.httpd.execution_config(), 5,
            expected_revision=self.ticket(5)['board']['revision'], probe=ok_probe, **kw)

    def approve(self, shown, **kw):
        return kanban_intake.approve(self.board_obj(), self.httpd.execution_config(), 5,
            **{k: shown[k] for k in ('expected_revision', 'proposal_id', 'review_token')},
            actor='human', now=te._now(), probe=ok_probe, **kw)

    def test_paused_preparation_is_read_only_and_repeatable(self):
        before = self.ticket(5)
        shown = self.preview()
        self.assertEqual(shown, self.preview())
        self.assertEqual(before, self.ticket(5))
        self.assertFalse(shown['grants_execution'])
        self.assertEqual(shown['offer']['budget'], {'max_minutes': 20})
        self.assertIn('only this approved operation', shown['offer']['activation_terms'])
        self.assertIsNone(self.ledger()['active'])
        self.assertEqual(self.old_queue, self.qs.load())

    def test_authorized_fresh_launch_and_worker_preserve_pause(self):
        result = self.approve(self.preview())
        self.assertTrue(result['dispatch'], result)
        active = self.ledger()['active']
        self.assertTrue(task_transition.scoped_allowed(self.board_obj(), 5, active['settings']))
        self.assertEqual(te.preflight(self.board_obj(), self.httpd.execution_config(), 5, active, [], ok_probe)[0], [])
        self.assertTrue(self.fake_dispatch(self.board_obj(), 5, result['workflow_id']))
        self.assertEqual(self.old_queue, self.qs.load())

    def test_missing_task_specific_approval_cannot_launch(self):
        shown = self.preview()
        result = te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, request_id='fresh-no-authority',
            expected_revision=self.ticket(5)['board']['revision'], actor='test', now=te._now(), probe=ok_probe,
            request_approval=False)
        self.assertFalse(result['dispatch'])
        self.assertIsNone(self.ledger()['active'])
        self.assertFalse(self.ticket(5)['authorization']['granted'])

    def test_duplicate_approval_and_launch_reconcile_one_operation(self):
        shown = self.preview()
        first = self.approve(shown)
        second = self.approve(shown)
        self.assertTrue(second['replayed'])
        self.assertEqual(first['workflow_id'], second['workflow_id'])
        self.assertEqual(self.ledger()['sequence'], 1)
        self.assertEqual(len(self.ticket(5)['approval_requests']), 1)
        self.assertTrue(self.fake_dispatch(self.board_obj(), 5, first['workflow_id']))
        self.assertFalse(self.fake_dispatch(self.board_obj(), 5, second['workflow_id']))
        self.assertEqual(len(self.launches), 1)

    def test_subsequent_stop_revokes_before_dispatch_and_preflight(self):
        result = self.approve(self.preview())
        with mock.patch.object(project_settings, 'repository_controls', return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=self.qs.load()['revision'],
                                          actor='human', now=te._now())
        active = self.ledger()['active']
        self.assertFalse(task_transition.scoped_allowed(self.board_obj(), 5, active['settings']))
        self.assertIsNone(te.begin_dispatch(self.board_obj(), 5, result['workflow_id']))
        errors = te.preflight(self.board_obj(), self.httpd.execution_config(), 5, active, [], ok_probe)[0]
        self.assertTrue(any('Stop' in error for error in errors), errors)
        self.assertIsNone(self.ledger()['active']['dispatch'])

    def test_local_validation_is_bound_and_material_changes_are_rejected(self):
        override = {'budget': {'max_minutes': 20}, 'validation': {'test_suites': [
            {'directory': 'tests', 'pattern': 'test_widget.py'}]}}
        shown = self.preview(execution_settings=override)
        result = self.approve(shown, execution_settings=override)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(self.ledger()['active']['settings']['validation'], override['validation'])
        self.assertEqual(self.ticket(5)['execution_settings'], override)
        changed = copy.deepcopy(override); changed['budget']['max_minutes'] = 21
        with self.assertRaises(te.store.StoreError):
            self.approve(shown, execution_settings=changed)

    def test_prepared_request_and_chat_launch_use_same_scoped_authority(self):
        offer = task_chat.offer(self.board_obj(), self.httpd.execution_config(), 5, actor='test', now=te._now(), probe=ok_probe)
        self.assertEqual(offer['state'], 'awaiting_approval', offer)
        again = task_chat.offer(self.board_obj(), self.httpd.execution_config(), 5, actor='test', now=te._now(), probe=ok_probe)
        self.assertEqual(offer['terms'], again['terms'])
        terms = {k: v for k, v in offer['terms'].items() if k != 'gate_id'}
        result = task_chat.decide(self.board_obj(), self.httpd.execution_config(), 5,
            request_id=offer['request_id'], decision='approve', **terms, actor='human', now=te._now(), probe=ok_probe)
        self.assertTrue(result['launched'], result)
        self.assertEqual(self.old_queue, self.qs.load())

    def test_paused_fresh_chat_offer_reports_current_revision_and_task_only_readiness(self):
        board = self.board_obj()
        project_settings.discover(board, self.repo.resolve(), 'codex', te._now())
        prefs = project_settings.load(board)
        project_settings.update(board, str(self.repo.resolve()), mode='managed', paused=True,
                                expected_revision=prefs['revision'])
        offer = task_chat.offer(board, self.httpd.execution_config(), 5, actor='test', now=te._now(),
                                probe=ok_probe, run_only=True)
        self.assertEqual(offer['state'], 'awaiting_approval', offer)
        self.assertEqual(offer['revision'], self.ticket(5)['board']['revision'])
        self.assertTrue(offer['readiness']['ready'], offer['readiness'])
        self.assertNotIn('Resume', json.dumps(offer['readiness']))
        self.assertIn('all other tasks remain paused', offer['offer']['activation_terms'])
        self.assertIsNone(self.ledger()['active'])
        terms = {k: v for k, v in offer['terms'].items() if k != 'gate_id'}
        result = task_chat.decide(board, self.httpd.execution_config(), 5, request_id=offer['request_id'],
            expected_revision=offer['revision'], decision='approve', **terms,
            actor='human', now=te._now(), probe=ok_probe)
        self.assertTrue(result['launched'], result)
        self.fake_dispatch(board, 5, result['kickoff']['workflow_id'])
        repeated = task_chat.decide(board, self.httpd.execution_config(), 5, request_id=offer['request_id'],
            expected_revision=offer['revision'], decision='approve', **terms,
            actor='human', now=te._now(), probe=ok_probe)
        self.assertFalse(repeated['launched'], repeated)
        self.assertEqual(self.ledger()['sequence'], 1)
        self.assertTrue(project_settings.preference(board, self.repo)['paused'])
        self.assertEqual(self.old_queue, self.qs.load())

    def test_busy_checkout_retains_approved_operation_for_automatic_admission(self):
        shown = self.preview()
        result = self.approve(shown, admit=lambda: 'checkout busy')
        self.assertEqual(result['outcome'], 'not_admitted', result)
        self.assertEqual(task_transition.plan(self.board_obj(), self.httpd.execution_config(), 5)['state'], 'fresh_waiting')
        resumed = task_transition.advance_approved(self.board_obj(), self.httpd.execution_config(),
                   actor='test', now=te._now(), probe=ok_probe, dispatch=self.fake_dispatch)
        self.assertEqual(resumed['dispatched'], [(5, '5-w1')], resumed)
        self.assertEqual(self.old_queue, self.qs.load())

    def test_stopped_review_cannot_be_approved_after_a_later_stop(self):
        shown = self.preview()
        with mock.patch.object(project_settings, 'repository_controls', return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=self.qs.load()['revision'],
                                          actor='human', now=te._now())
        with self.assertRaisesRegex(te.store.StoreError, 'Stop|terms changed'):
            self.approve(shown)
        self.assertIsNone(self.ledger()['active'])

    def test_concurrent_approval_deliveries_share_one_fresh_claim(self):
        shown = self.preview()
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.approve(shown), range(3)))
        self.assertEqual({r['workflow_id'] for r in results}, {'5-w1'})
        self.assertEqual(self.ledger()['sequence'], 1)
        self.assertEqual(len(self.ticket(5)['approval_requests']), 1)

    def test_interrupted_approval_cannot_ignore_later_archival(self):
        shown = self.preview()
        with mock.patch.object(te, 'request_execution', side_effect=OSError('interrupted before request')):
            with self.assertRaises(OSError):
                self.approve(shown)
        ticket = self.ticket(5); ticket['board']['archived'] = True; self.write(ticket)
        with self.assertRaisesRegex(te.store.StoreError, 'archived|state changed'):
            self.approve(shown)
        self.assertIsNone(self.ledger()['active'])

    def test_interrupted_approval_reconciles_without_repeating_user_consent(self):
        shown = self.preview()
        with mock.patch.object(te, 'request_execution', side_effect=OSError('interrupted before request')):
            with self.assertRaises(OSError):
                self.approve(shown)
        result = self.approve(shown)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(self.ledger()['sequence'], 1)
        self.assertEqual(len(self.ticket(5)['approval_requests']), 1)

    def test_concurrent_settings_reduction_is_preserved_instead_of_overwritten(self):
        override = {'budget': {'max_minutes': 20}}
        shown = self.preview(execution_settings=override)
        board = self.board_obj(); original = board.card; changed = []
        def card(task_id):
            result = original(task_id)
            if not changed:
                ticket = board.read_ticket(task_id)
                ticket['execution_settings'] = {'budget': {'max_minutes': 1}}
                ticket['board']['revision'] += 1
                self.write(ticket); changed.append(True)
            return result
        with mock.patch.object(self, 'board_obj', return_value=board), mock.patch.object(board, 'card', card):
            with self.assertRaisesRegex(te.store.StoreError, 'settings changed'):
                self.approve(shown, execution_settings=override)
        self.assertEqual(self.ticket(5)['execution_settings']['budget'], {'max_minutes': 1})
        self.assertIsNone(self.ledger()['active'])

    def test_queue_pause_alone_never_promotes_a_standing_grant_to_scoped_authority(self):
        with self.qs.locked():
            q = self.qs.load(); q.pop('orchestration_stop', None); self.qs.write(q)
        ticket = self.ticket(5); ticket['authorization']['granted'] = True; self.write(ticket)
        result = te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, request_id='standing-grant-paused',
            expected_revision=self.ticket(5)['board']['revision'], actor='test', now=te._now(), probe=ok_probe)
        self.assertEqual(result['outcome'], 'awaiting_approval', result)
        self.assertFalse(result['dispatch'])
        self.assertIn('scoped_execution', result['settings'])
        self.assertIsNone(self.ledger()['active'])

    def test_repository_pause_and_subsequent_repository_stop(self):
        project_settings.discover(self.board_obj(), self.repo, 'codex', te._now())
        project_settings.update(self.board_obj(), str(self.repo.resolve()), mode='managed', paused=True,
            expected_revision=project_settings.load(self.board_obj())['revision'])
        shown = self.preview()
        self.assertEqual(shown['scoped_execution']['repository'], str(self.repo.resolve()))
        result = self.approve(shown)
        self.assertTrue(result['dispatch'])
        self.assertTrue(project_settings.preference(self.board_obj(), self.repo)['paused'])
        project_settings.update(self.board_obj(), str(self.repo.resolve()), mode='managed', paused=True,
            expected_revision=project_settings.load(self.board_obj())['revision'])
        self.assertIsNone(te.begin_dispatch(self.board_obj(), 5, result['workflow_id']))

    def test_track_only_repository_never_gains_a_pause_exception(self):
        project_settings.discover(self.board_obj(), self.repo, 'codex', te._now())
        project_settings.update(self.board_obj(), str(self.repo.resolve()), mode='track', paused=False,
            expected_revision=project_settings.load(self.board_obj())['revision'])
        with self.assertRaisesRegex(te.store.StoreError, 'Managed|Track only'):
            self.preview()
        self.assertIsNone(self.ledger()['active'])

    def generic_offer(self):
        result = te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, request_id='generic-paused-start',
            expected_revision=self.ticket(5)['board']['revision'], actor='human', now=te._now(), probe=ok_probe)
        self.assertEqual(result['outcome'], 'awaiting_approval')
        request = result['approval_request']
        self.board_obj().decide(5, request_id=request['id'], action='task_execute', gate=request['gate_id'],
            binding=request['binding_token'], decision='approve', actor='human', now=te._now(), via='test')
        return request

    def test_refused_fresh_dispatch_is_not_reported_as_launched(self):
        request = self.generic_offer()
        with self.qs.locked():
            q = self.qs.load(); q['current'] = {'task_id': 6, 'workflow_id': '6-w1',
                'state': 'dispatched', 'request_id': 'occupied-task-six'}; self.qs.write(q)
        self.assertEqual(te.after_decision(self.board_obj(), self.httpd.execution_config(), 5,
            approval_request_id=request['id'], decision='approve', actor='human', now=te._now(), probe=ok_probe)['outcome'], 'not_admitted')
        with self.qs.locked():
            q = self.qs.load(); q['current'] = None; self.qs.write(q)
        result = task_transition.advance_approved(self.board_obj(), self.httpd.execution_config(),
            actor='test', now=te._now(), probe=ok_probe, dispatch=lambda *args: False)
        self.assertEqual(result['dispatched'], [])
        active = self.ledger()['active']
        self.assertEqual(active['state'], 'dispatch_pending')
        self.assertEqual(active['authorization']['approval_request_id'], request['id'])
        self.assertEqual(self.launches, [])
        self.fake_dispatch(self.board_obj(), 5, active['workflow_id'])
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(self.fake_dispatch(self.board_obj(), 5, active['workflow_id']))
        self.assertEqual(len(self.launches), 1)

    def test_generic_start_waits_for_occupied_queue_and_reconciles_on_advance(self):
        request = self.generic_offer()
        with self.qs.locked():
            q = self.qs.load(); q['current'] = {'task_id': 6, 'workflow_id': '6-w1',
                'state': 'dispatched', 'request_id': 'occupied-task-six'}; self.qs.write(q)
        result = te.after_decision(self.board_obj(), self.httpd.execution_config(), 5,
            approval_request_id=request['id'], decision='approve', actor='human', now=te._now(), probe=ok_probe)
        self.assertEqual(result['outcome'], 'not_admitted', result)
        self.assertIsNone(self.ledger()['active'])
        self.assertEqual(task_transition.plan(self.board_obj(), self.httpd.execution_config(), 5)['state'], 'fresh_waiting')
        with self.qs.locked():
            q = self.qs.load(); q['current'] = None; self.qs.write(q)
        result = task_transition.advance_approved(self.board_obj(), self.httpd.execution_config(),
            actor='test', now=te._now(), probe=ok_probe, dispatch=self.fake_dispatch)
        self.assertEqual(result['dispatched'], [(5, '5-w1')])
        replay = te.replay_start(self.board_obj(), 5, 'generic-paused-start')
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['workflow_id'], '5-w1')
        self.assertEqual(len(self.launches), 1)

    def test_terminal_generic_operation_still_replays_the_original_request(self):
        request = self.generic_offer()
        first = te.after_decision(self.board_obj(), self.httpd.execution_config(), 5,
            approval_request_id=request['id'], decision='approve', actor='human', now=te._now(), probe=ok_probe)
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            ledger = ls.load(); te._finish(ledger, 'completed', 'terminal replay fixture', te._now()); ls.write(ledger)
        replay = task_transition.start_fresh(self.board_obj(), self.httpd.execution_config(), 5,
            approval_request_id=request['id'], actor='human', now=te._now(), probe=ok_probe)
        self.assertTrue(replay['replayed'])
        self.assertFalse(replay['dispatch'])
        self.assertEqual(replay['workflow_id'], first['workflow_id'])
        self.assertEqual(self.ledger()['sequence'], 1)

    def test_http_route_binds_local_profile_through_its_owned_settings_field(self):
        override = {'budget': {'max_minutes': 20}, 'validation': {'test_suites': [
            {'directory': 'tests', 'pattern': 'test_widget.py'}]}}
        body = {'expected_revision': self.ticket(5)['board']['revision'], 'execution_settings': override}
        status, shown = self.call('POST', '/api/tasks/5/managed-review/preview', body)
        self.assertEqual(status, 200, shown)
        self.assertFalse(shown['grants_execution'])
        body['review_token'] = shown['review_token']
        status, result = self.call('POST', '/api/tasks/5/managed-review/approve', body)
        self.assertEqual(status, 200, result)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(self.ledger()['active']['settings']['validation'], override['validation'])
        self.assertEqual(len(self.launches), 1)

    def test_actual_worker_passes_validation_and_independent_reviewer_with_same_consent(self):
        patches = [mock.patch.object(task_evidence, 'FINGERPRINT', lambda root: 'source-v1'),
                   mock.patch.object(task_evidence, 'RUNTIME', lambda *args: 'runtime-v1'),
                   mock.patch.object(task_evidence, 'RUN_SUITE', return_value={
                       'exit_code': 0, 'output': 'test_widget (T) ... ok\n\nRan 1 test in 0.1s\n\nOK\n', 'error': None})]
        for patch in patches:
            patch.start(); self.addCleanup(patch.stop)
        started = self.approve(self.preview())
        self.fake_dispatch(self.board_obj(), 5, started['workflow_id'])
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertTrue(self.board_obj().sync_completion(5))
        self.assertEqual([c['role'] for c in calls], ['writer', 'reviewer'])
        self.assertEqual(self.ticket(5)['status'], 'DONE')
        self.assertEqual(len(self.ticket(5)['approval_requests']), 1)
        self.assertEqual(self.old_queue, self.qs.load())

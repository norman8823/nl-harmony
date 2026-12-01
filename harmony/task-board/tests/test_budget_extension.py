"""Shared supplemental grants; simulated providers and isolated ledgers only."""
import copy
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from test_chat_execution import ChatFixture
from test_task_kickoff import todo_ticket, ok_probe
from harmony import task_budget, task_execution as te, task_transition, task_queue, project_settings


class BudgetExtension(ChatFixture):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(te, 'runner_lives', return_value=False)
        p.start(); self.addCleanup(p.stop)
        self.configure({'execution': {'version': 1, 'budget': {'max_minutes': 20},
                                     'unattended': {'validation_retries': 2, 'recovery_retries': 2}}})
        self.write(todo_ticket(granted=False))
        (self.repo/'tests').mkdir(exist_ok=True)
        (self.repo/'tests/test_widget.py').write_text('import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n')
        self.offer_before = self.offer()
        self.decide(self.offer_before)
        self.config = self.httpd.execution_config

    def authorize(self, ref='user-decision-134', **changes):
        a = self.ledger()['active']
        fields = dict(authorization_ref=ref, additional_budget={'max_minutes': 5},
                      execution_sha=a['execution_sha'], expected_revision=self.ticket(5)['board']['revision'],
                      note='User: authorize five additional minutes, preserving all historical usage.',
                      actor='human-via-chat', now=te._now())
        fields.update(changes)
        return task_budget.record_authorization(self.board_obj(), self.config(), 5, **fields)

    def activate(self):
        return task_budget.activate(self.board_obj(), self.config(), 5, actor='coordinator', now=te._now(), probe=ok_probe)

    def budget_stop(self, *, generated_hold=False):
        original = te._account_budget
        def account(ledger, active, runs):
            used = original(ledger, active, runs)
            used['minutes'] = 20.4 if any(a.get('state') == 'recorded' for a in active['attempts']) else 0
            return used
        patch = mock.patch.object(te, '_account_budget', side_effect=account)
        patch.start(); self.addCleanup(patch.stop)
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), 'stopped')
        self.assertEqual([x['role'] for x in calls], ['writer'])
        if generated_hold:
            te.sync_workflow_placement(self.board_obj(), 5, [], te._now())
        else:
            rev = self.ticket(5)['board']['revision']
            self.call('PATCH', '/api/tasks/5', {'stage': 'Blocked', 'expected_revision': rev,
                      'gate': 'unknown'})
        self.before = copy.deepcopy(self.ledger())
        self.graph_before = self.board_obj().graph_raw(5)
        self.approvals_before = copy.deepcopy(self.ticket(5)['approval_requests'])

    def test_stopped_twenty_point_four_plus_five_is_twenty_five_not_twenty_five_point_four(self):
        self.budget_stop()
        recorded = self.authorize()
        self.assertFalse(recorded['launched'])
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 20})
        result = self.activate()
        self.assertEqual(result['budget_terms']['effective_allowance'], {'max_minutes': 25})
        self.assertAlmostEqual(result['budget_terms']['remaining']['max_minutes'], 4.6)
        after = self.ledger()
        self.assertEqual(after['active']['settings'], self.before['active']['settings'])
        self.assertEqual(after['active']['attempts'], self.before['active']['attempts'])
        self.assertEqual(self.board_obj().graph_raw(5), self.graph_before)
        self.assertEqual(self.ticket(5)['approval_requests'], self.approvals_before)
        self.assertEqual(after['sequence'], self.before['sequence'])

    def test_resume_keeps_pending_review_and_never_runs_writer_again(self):
        self.budget_stop(); self.authorize()
        status, result = self.start(request_id='budget-resume-134')
        self.assertEqual(status, 202, result)
        self.assertTrue(result['dispatch'], result)
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([x['role'] for x in calls], ['reviewer'])
        self.assertEqual(self.ticket(5)['approval_requests'], self.approvals_before)

    def test_pre_readiness_claim_extends_and_continues_without_changed_terms(self):
        self.budget_stop(generated_hold=True)
        self.assertNotIn('worker_readiness', self.before['active']['settings'])
        with mock.patch.object(te, 'WORKER_READINESS_VERSION', 1):
            self.authorize()
            self.activate()
            status, result = self.start(request_id='old-contract-budget')
            self.assertEqual(status, 202, result)
            self.assertTrue(result['dispatch'], result)
            self.authorize()  # Replay still names the same retained contract.
        active = self.ledger()['active']
        self.assertEqual(active['workflow_id'], self.before['active']['workflow_id'])
        self.assertEqual(active['settings'], self.before['active']['settings'])
        self.assertEqual(te.effective_budget(active), {'max_minutes': 25})
        self.assertEqual(len(self.ledger()['budget_grants']), 1)
        self.assertEqual(self.ticket(5)['approval_requests'], self.approvals_before)

    def test_fresh_authorized_execution_increment_before_first_provider(self):
        self.worker_exits()
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            d = self.ledger(); d['active'].update(state='dispatch_pending', owner=None, dispatch=None); ls.write(d)
        self.authorize()
        self.activate()
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
        self.assertEqual(self.ledger()['active']['attempts'], [])
        self.assertEqual(self.ledger()['sequence'], 1)

    def test_repeat_and_concurrent_authorization_apply_one_increment(self):
        self.budget_stop()
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.authorize(), range(3)))
        self.assertEqual(sum(not r['replayed'] for r in results), 1)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.activate(), range(3)))
        self.authorize()
        self.assertEqual(len(self.ledger()['budget_grants']), 1)
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})

    def test_concurrent_continue_has_one_dispatch(self):
        self.budget_stop(); self.authorize()
        def start(_):
            return self.start(request_id='budget-concurrent-134')[1]
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(start, range(3)))
        self.assertEqual(len(self.launches), 2)  # original writer and one resumed worker
        self.assertEqual(len(self.ledger()['budget_grants']), 1)

    def test_interrupted_journal_writes_reconcile_without_lost_or_double_grant(self):
        self.budget_stop(); self.authorize()
        saved = copy.deepcopy(self.ledger()); original = te.Ledger.write
        for fail_after in (1, 2):
            with self.subTest(fail_after=fail_after):
                original(te.Ledger(self.workflow, 5), copy.deepcopy(saved))
                count = [0]
                def interrupted(obj, data):
                    original(obj, data); count[0] += 1
                    if count[0] == fail_after:
                        raise RuntimeError('simulated crash after atomic write')
                with mock.patch.object(te.Ledger, 'write', interrupted):
                    with self.assertRaises(RuntimeError): self.activate()
                self.activate()
                self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
                self.assertEqual(len(self.ledger()['budget_grants']), 1)
                self.assertEqual(self.ledger()['active']['attempts'], self.before['active']['attempts'])

    def test_revoked_stop_cannot_apply_or_dispatch(self):
        self.budget_stop(); self.authorize()
        q = task_queue.QueueStore(self.workflow)
        with mock.patch.object(project_settings, 'repository_controls', return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=q.load()['revision'], actor='human', now=te._now())
        with self.assertRaises(te.ExecutionError): self.activate()
        self.assertNotIn('budget_grant', self.ledger()['active'])
        self.assertEqual(len(self.launches), 1)

    def test_worker_ownership_retains_authorization_without_effective_increment(self):
        self.budget_stop(); self.authorize()
        lock = te._worker_lock(self.workflow, 5)
        try: self.assertEqual(self.activate()['outcome'], 'busy')
        finally: lock.close()
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 20})
        self.activate()
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})

    def test_stale_semantics_or_reused_consent_for_different_amount_refused(self):
        self.budget_stop(); self.authorize()
        with self.assertRaises(te.ExecutionError): self.authorize(additional_budget={'max_minutes': 6})
        t = self.ticket(5); t['scope']['summary'] = 'Unapproved broader scope'; self.write(t)
        with self.assertRaises(te.ExecutionError): self.activate()
        self.assertNotIn('budget_grant', self.ledger()['active'])

    def test_offer_does_not_treat_increment_argument_as_consent(self):
        self.budget_stop()
        offer = self.offer(additional_budget={'max_minutes': 5})
        self.assertEqual(offer['state'], 'budget_authorization_required')
        self.assertEqual(self.ledger().get('budget_grants', []), [])
        self.authorize(); self.activate()
        shown = self.offer()
        self.assertEqual(shown['offer']['budget'], {'max_minutes': 25})
        self.assertEqual(shown['budget_terms']['usage']['minutes'], 20.4)

    def test_mcp_and_http_record_same_user_decision_and_readiness_uses_effective_budget(self):
        self.budget_stop()
        a = self.ledger()['active']
        fields = dict(task_id=5, expected_revision=self.ticket(5)['board']['revision'],
                      execution_sha=a['execution_sha'], authorization_ref='same-user-decision-134',
                      additional_budget={'max_minutes': 5}, note='User explicitly authorizes five additional minutes.')
        first = self.tool('record_budget_extension', **fields)
        status, second = self.call('POST', '/api/tasks/5/budget/authorize', {k:v for k,v in fields.items() if k != 'task_id'})
        self.assertEqual(status, 200, second)
        self.assertEqual(first['grant_id'], second['grant_id'])
        self.assertTrue(second['replayed'])
        self.activate()
        report = self.tool('get_task_readiness', task_id=5)
        self.assertEqual(report['settings']['budget'], {'max_minutes': 25})

    def test_distinct_pending_decisions_are_serialized_without_persisting_a_wedged_grant(self):
        self.budget_stop(); self.authorize('first-user-decision')
        with self.assertRaises(te.ExecutionError): self.authorize('second-user-decision')
        self.assertEqual(len(task_budget._pending(self.ledger(), '5-w1')), 1)
        self.activate()
        self.authorize('second-user-decision'); self.activate()
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 30})
        self.assertEqual(self.offer()['budget_terms']['effective_allowance'], {'max_minutes': 30})

    def test_recorded_consent_survives_real_worker_progress_and_graph_rollover(self):
        self.authorize()
        self.assertEqual(self.activate()['outcome'], 'busy')
        invoke, _ = self.genuine(); self.work(invoke)
        # The normal worker's state/reason/update changed. Consent survives it.
        self.activate()
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            d = ls.load(); d['active']['graph_created_at'] = 'later-follow-through'; ls.write(d)
        replay = self.authorize()
        self.assertTrue(replay['replayed'])
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})

    def test_budget_restore_does_not_spend_or_require_worker_retry_allowance(self):
        self.budget_stop()
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            d = ls.load(); d['active']['recovery']['recovery_retries'] = 2; ls.write(d)
        self.authorize()
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(self.ledger()['active']['recovery']['recovery_retries'], 2)
        self.assertIn('worker retries unchanged', result['message'])

    def test_direct_and_automatic_recovery_share_effective_budget(self):
        self.budget_stop(); self.authorize()
        result = te.resume_interrupted(self.board_obj(), self.config(), 5, '5-w1',
                                      now=te._now(), probe=ok_probe)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
        view = te.execution_view(self.workflow, self.runs, 5)
        self.assertEqual(view['settings']['budget'], {'max_minutes': 25})
        self.assertEqual(view['original_budget'], {'max_minutes': 20})

    def test_unrelated_blocked_gate_is_not_cleared_by_budget_consent(self):
        self.budget_stop()
        rev = self.ticket(5)['board']['revision']
        self.call('PATCH', '/api/tasks/5', {'stage': 'Blocked', 'expected_revision': rev,
                                         'gate': 'Separate product decision required'})
        self.authorize()
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertFalse(result['dispatch'], result)
        self.assertEqual(self.ticket(5)['board']['gate'], 'Separate product decision required')

    def test_withdrawn_original_approval_cannot_be_extended(self):
        self.budget_stop()
        t = self.ticket(5); t['authorization']['granted'] = False; self.write(t)
        with self.assertRaises(te.ExecutionError): self.authorize()
        self.assertEqual(task_budget._pending(self.ledger(), '5-w1'), [])

    def test_original_stale_offer_does_not_overwrite_authorized_increment(self):
        self.budget_stop(); self.authorize()
        result = self.decide(self.offer_before)
        self.assertTrue(result['launched'], result)
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
        self.assertEqual(len(self.ledger()['budget_grants']), 1)
        self.assertEqual(self.ticket(5)['approval_requests'], self.approvals_before)

    def test_accounting_uses_actual_records_and_preserves_prior_grant_epoch(self):
        records = {'old': {'duration_ms': {'wall': {'value': 600000}}, 'cost': {'estimated_list_cost_usd': {'value': 1}}},
                   'current': {'duration_ms': {'wall': {'value': 624000}}, 'cost': {'estimated_list_cost_usd': {'value': 2}}},
                   'unrelated': {'duration_ms': {'wall': {'value': 6000000}}}}
        attempt = lambda rid: {'run_id': rid, 'provider': 'claude', 'state': 'recorded'}
        active = {'settings': {'budget': {'max_minutes': 20}}, 'graph_created_at': 'same-graph',
                  'attempts': [attempt('current')], 'budget_grant': {'id': 'supplement', 'mode': 'additive_total',
                    'allowance': {'max_minutes': 25}, 'accounting_grant_id': 'original-epoch'}}
        ledger = {'history': [{'budget_grant': {'id': 'original-epoch'}, 'attempts': [attempt('old')]},
                              {'budget_grant': {'id': 'unrelated'}, 'attempts': [attempt('unrelated')]}]}
        with mock.patch.object(te, '_read_record', side_effect=lambda _, rid: records[rid]):
            used = te._account_budget(ledger, active, self.runs)
        self.assertEqual(used['minutes'], 20.4)
        self.assertEqual(used['usd'], 3)
        self.assertEqual(used['runs_without_time'], 0)
        self.assertEqual(te.effective_budget(active), {'max_minutes': 25})

    def test_changed_authority_never_inherits_an_old_effective_override(self):
        self.budget_stop(); self.authorize(); self.activate()
        previous = self.ledger()['active']
        claimed = {'execution_sha': 'new-authorized-scope', 'authorization': {'approval_request_id': 'new-approval'},
                   'settings': {'budget': {'max_minutes': 10}}, 'attempts': []}
        te.carry_usage(claimed, previous)
        self.assertEqual(te.effective_budget(claimed), {'max_minutes': 10})
        # Same semantic SHA with a different approval is a separate authority too.
        claimed['execution_sha'] = previous['execution_sha']
        self.assertEqual(te.effective_budget(claimed), {'max_minutes': 10})

    def test_stop_after_applied_increment_still_prevents_dispatch(self):
        self.budget_stop(); self.authorize(); self.activate()
        q = task_queue.QueueStore(self.workflow)
        with mock.patch.object(project_settings, 'repository_controls', return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=q.load()['revision'], actor='human', now=te._now())
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertFalse(result['dispatch'], result)
        self.assertEqual(len(self.launches), 1)

    def test_transient_admission_failure_reconciles_same_budget_restore(self):
        self.budget_stop(); self.authorize(); self.activate()
        real = te.preflight
        with mock.patch.object(te, 'preflight', return_value=(['temporary provider unavailable'], self.ticket(5))):
            result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                        actor='user', now=te._now(), probe=ok_probe, launch=True)
            self.assertFalse(result['dispatch'])
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(len(self.ledger()['budget_grants']), 1)

    def test_stop_then_lift_never_dispatches_old_applied_grant(self):
        self.budget_stop(); self.authorize(); self.activate()
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result['dispatch'], result)
        q = task_queue.QueueStore(self.workflow)
        with mock.patch.object(project_settings, 'repository_controls', return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=q.load()['revision'], actor='human', now=te._now())
            task_queue.resume_orchestration(self.board_obj(), expected_revision=q.load()['revision'], actor='human', now=te._now())
        self.assertIsNone(te.begin_dispatch(self.board_obj(), 5, '5-w1'))

    def test_settled_execution_displays_its_effective_total_and_original_terms(self):
        self.budget_stop(); self.authorize(); self.activate()
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            d = ls.load(); te._finish(d, 'completed', 'independent review passed', te._now()); ls.write(d)
        shown = te.execution_view(self.workflow, self.runs, 5)
        self.assertEqual(shown['settings']['budget'], {'max_minutes': 25})
        self.assertEqual(shown['original_budget'], {'max_minutes': 20})

    def test_untouched_generated_budget_hold_resumes_under_same_grant(self):
        self.budget_stop(generated_hold=True)
        ticket = self.ticket(5)
        self.assertEqual(ticket['board']['stage'], 'Blocked')
        self.assertNotEqual(ticket['board']['gate'], 'unknown')
        self.assertEqual(ticket['lifecycle']['workflow_hold']['revision'], ticket['board']['revision'])
        self.authorize()
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
        self.assertEqual(self.ledger()['active']['recovery']['recovery_retries'], 0)

    def test_generated_hold_edited_by_user_remains_held(self):
        self.budget_stop(generated_hold=True)
        self.authorize()
        rev = self.ticket(5)['board']['revision']
        self.call('PATCH', '/api/tasks/5', {'expected_revision': rev, 'next_action': 'Separate user decision first'})
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertFalse(result['dispatch'], result)
        self.assertEqual(self.ticket(5)['board']['next_action'], 'Separate user decision first')

    def test_generated_hold_edited_after_activation_remains_held(self):
        self.budget_stop(generated_hold=True)
        self.authorize()
        self.activate()
        rev = self.ticket(5)['board']['revision']
        self.call('PATCH', '/api/tasks/5', {'expected_revision': rev,
                  'next_action': 'User decision after budget activation'})
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertFalse(result['dispatch'], result)
        self.assertEqual(self.ticket(5)['board']['next_action'], 'User decision after budget activation')
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
        self.assertEqual(len(self.ledger()['budget_grants']), 1)

    def test_pending_consent_recognizes_budget_hold_created_after_worker_progress(self):
        self.authorize()
        self.assertEqual(self.activate()['outcome'], 'busy')
        self.budget_stop(generated_hold=True)
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(te.effective_budget(self.ledger()['active']), {'max_minutes': 25})
        self.assertEqual(len(self.ledger()['budget_grants']), 1)

    def test_legacy_unknown_gate_edited_after_consent_is_not_adopted(self):
        self.budget_stop(); self.authorize()
        rev = self.ticket(5)['board']['revision']
        self.call('PATCH', '/api/tasks/5', {'expected_revision': rev, 'next_action': 'User requests a separate check first'})
        result = task_transition.continue_task(self.board_obj(), self.config(), 5,
                    actor='user', now=te._now(), probe=ok_probe, launch=True)
        self.assertFalse(result['dispatch'], result)
        self.assertEqual(self.ticket(5)['board']['next_action'], 'User requests a separate check first')

"""Shared stopped/held recovery; EXAMPLE150-shaped writer hold, no real provider or data service."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from test_chat_execution import ChatFixture
from test_task_kickoff import Died, todo_ticket, claude_events, ok_probe
from harmony import task_execution as te, task_transition, task_queue, project_settings, task_evidence, task_chat


class StoppedRecovery(ChatFixture):
    def setUp(self):
        super().setUp()
        runner = mock.patch.object(te, 'runner_lives', return_value=False)
        runner.start(); self.addCleanup(runner.stop)
        suite = {'directory': 'tests', 'pattern': 'test_widget.py', 'proves': {'AC1': ['Check.test_offline']}}
        self.configure({'execution': {'version': 1, 'validation': {'test_suites': [suite]}, 'budget': {'max_minutes': 20},
                                     'unattended': {'validation_retries': 2, 'recovery_retries': 2}}})
        self.write(todo_ticket(granted=False))
        (self.repo/'tests').mkdir(exist_ok=True)
        (self.repo/'tests/test_widget.py').write_text('import unittest\nclass Check(unittest.TestCase):\n def test_offline(self): pass\n')
        qs = task_queue.QueueStore(self.workflow)
        with qs.locked():
            q = qs.load(); q['operator_pause'] = {'by': 'human', 'at': te._now()}; qs.write(q)
        self.original_offer = self.offer()
        self.decide(self.original_offer)
        diagnosis = {'class': 'scope_permission_decision', 'reason': 'Baseline runner cannot import source snapshot',
                     'decision_needed': 'Authorize runner PYTHONPATH restoration', 'evidence': ['baseline.log']}
        invoke, calls = self.genuine(lambda n, spec: (claude_events('HARMONY_BLOCKER '+json.dumps(diagnosis)), 0))
        self.assertEqual(self.work(invoke), 'stopped')
        self.assertEqual([c['role'] for c in calls], ['writer'])
        te.sync_workflow_placement(self.board_obj(), 5, [], te._now())
        self.before = copy.deepcopy(self.ledger())
        self.assertNotIn('interruption', self.before['active'])
        (self.repo/'resolution.txt').write_text('User-authorized runner environment restored; baseline data failures are findings, not implementation failure.')
        hold = te.held_decision(self.board_obj(), 5, self.before['active'])
        self.resolution = {'workflow_id': '5-w1', 'decision_sha': te._digest(hold),
                           'stop_sha': te.recovery_stop_sha(self.before['active']),
                           'execution_sha': self.before['active']['execution_sha'],
                           'approval_request_id': self.before['active']['authorization']['approval_request_id'],
                           'kind': 'restore_approved_environment',
                           'note': 'Authorized unchanged-scope environment restoration; verify approved checks.',
                           'evidence': ['resolution.txt']}

    def resume(self, resolution=True, **kwargs):
        return task_transition.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
            actor='test', now=te._now(), probe=ok_probe, launch=True,
            environment_resolution=self.resolution if resolution else None, **kwargs)

    def companion_recovery(self):
        status, result = self.call("GET", "/api/board/5")
        self.assertEqual(status, 200, result)
        offer = result["card"]["outcome"]["offer"]
        self.assertEqual(offer["state"], "environment_recovery", offer)
        return {key: offer[key] for key in ("expected_revision", "binding")}

    def park_serial_head(self, *, state="running"):
        queue = task_queue.QueueStore(self.workflow)
        self.write(todo_ticket(6, granted=False))
        with queue.locked():
            doc = queue.load()
            doc["serial_run"] = "running"
            doc["entries"] = [{"task_id": 6, "entry_id": "q1", "queued_at": te._now(), "queued_by": "test"}]
            doc["sequence"] = 1
            task_queue._park(self.board_obj(), doc, 5, "failed", "Baseline environment needs repair", te._now(),
                             workflow_id="5-w1", queued=True)
            doc["serial_run"] = state
            queue.write(doc)
        return queue

    def test_companion_rechecks_a_repaired_serial_head_under_the_existing_approval(self):
        queue = self.park_serial_head()
        choices = self.call("GET", "/api/queue")[1]["queue"]["paused"]
        self.assertTrue(choices["environment_recovery"])
        graph, requests, successor = self.graph(), self.execute_requests(), self.ticket(6)
        def continue_queue():
            return self.call("POST", "/api/queue/decide", {
                "decision": "continue", "task_id": 5, "expected_revision": queue.load()["revision"],
            })
        original = (self.repo / "tests/test_widget.py").read_text()
        (self.repo / "tests/test_widget.py").write_text(original.replace("pass", "self.fail('unrepaired fixture')"))
        status, response = continue_queue()
        result = response["recovery"]
        self.assertEqual(status, 200, result)
        self.assertFalse(result["dispatch"], result)
        self.assertEqual(queue.load()["paused"]["task_id"], 5)
        self.assertEqual(len(self.launches), 1)
        (self.repo / "tests/test_widget.py").write_text(original)
        status, response = continue_queue()
        result = response["recovery"]
        self.assertEqual(status, 200, result)
        self.assertTrue(result["dispatch"], result)
        self.assertEqual(queue.load()["current"]["workflow_id"], "5-w1")
        self.assertEqual([e["task_id"] for e in queue.load()["entries"]], [6])
        self.assertEqual(self.ticket(6), successor)
        self.assertEqual(self.execute_requests(), requests)
        self.assertEqual(self.graph(), graph)
        ledger = self.ledger()
        self.assertEqual(ledger["sequence"], 1)
        self.assertEqual(ledger["validation_runs"][-1]["outcome"], "passed")
        self.assertEqual(ledger["active"]["attempts"], self.before["active"]["attempts"])
        self.assertEqual(ledger["active"]["recovery"]["events"][-1]["resolution_source"], "approved_environment_recheck")
        self.assertEqual([item[:2] for item in self.launches], [(5, "5-w1"), (5, "5-w1")])

    def test_companion_rejects_a_stale_confirmation_and_unverified_file_input(self):
        payload = self.companion_recovery()
        route = "/api/tasks/5/continuation/environment"
        self.assertEqual(self.call("POST", route, {**payload, "evidence": ["unrelated.txt"]})[0], 400)
        self.assertEqual(self.call("POST", route, {**payload, "binding": "another-stop"})[0], 409)
        self.assertEqual(self.ledger(), self.before)
        self.assertEqual(len(self.launches), 1)

    def test_worker_exit_verifies_the_environment_and_resumes_without_an_operator(self):
        self.record_automatic_validation_stop()
        queue = self.park_serial_head()
        result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                    now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe,
                                    exited=(5, '5-w1'), deliver=False)
        self.assertEqual(result['dispatched'], [(5, '5-w1')], result)
        self.assertEqual(queue.load()['current']['workflow_id'], '5-w1')
        self.assertEqual([row['task_id'] for row in queue.load()['entries']], [6])
        self.assertTrue(self.ledger()['active']['automatic_environment_review'])
        self.assertEqual(self.ledger()['active']['recovery']['validation_retries'], 1)
        self.assertEqual(self.ledger()['active']['authorization'], self.before['active']['authorization'])

    def record_automatic_validation_stop(self, used=0):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            doc = ls.load()
            doc['active']['recovery'] = {'validation_retries': used, 'recovery_retries': 0, 'events': [{
                'kind': 'escalation', 'classification': te.task_recovery.MISSING_EVIDENCE,
                'reason': 'The approved check temporarily lacked proof', 'at': te._now()}]}
            ls.write(doc)
        queue = task_queue.QueueStore(self.workflow)
        with queue.locked():
            doc = queue.load()
            doc['operator_pause'] = None
            queue.write(doc)

    def test_standalone_exit_rechecks_once_under_the_original_grant(self):
        self.record_automatic_validation_stop()
        attempts = self.ledger()['active']['attempts']
        for expected in ([(5, '5-w1')], []):
            result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                        now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe,
                                        runs_dir=self.runs, exited=(5, '5-w1'), deliver=False)
            self.assertEqual(result['dispatched'], expected, result)
        active = self.ledger()['active']
        self.assertEqual(active['attempts'], attempts)
        self.assertEqual(active['authorization'], self.before['active']['authorization'])
        self.assertEqual(active['recovery']['validation_retries'], 1)

    def test_worker_exit_does_not_recheck_a_scope_question_or_spend_an_exhausted_limit(self):
        self.park_serial_head()
        for used in (None, 2):
            if used is not None:
                self.record_automatic_validation_stop(used)
            before = self.ledger()
            with mock.patch.object(task_evidence, 'collect') as collect:
                result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                            now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe,
                                            exited=(5, '5-w1'), deliver=False)
            collect.assert_not_called()
            self.assertEqual(result['dispatched'], [], result)
            self.assertEqual(self.ledger(), before)

    def test_standalone_validated_recovery_cannot_take_a_queue_staged_before_dispatch(self):
        self.record_automatic_validation_stop()

        def stage_before_dispatch(board, task_id, workflow_id):
            self.park_serial_head(state='staged')
            return self.fake_dispatch(board, task_id, workflow_id)

        outcome = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                     now=te._now(), dispatch=stage_before_dispatch, probe=ok_probe,
                                     runs_dir=self.runs, exited=(5, '5-w1'), deliver=False)
        self.assertEqual(outcome['dispatched'], [])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(task_queue.QueueStore(self.workflow).load()['serial_run'], 'staged')

    def test_supervisor_reconstructs_a_writer_permission_decision_before_recovery(self):
        self.record_automatic_validation_stop()
        self.write(todo_ticket(6, granted=False))
        offer = self.offer(6)
        self.decide(offer)
        _, workflow_id, token = self.launches[-1]
        diagnosis = {'class': 'scope_permission_decision', 'reason': 'A required read is outside scope',
                     'decision_needed': 'Authorize access', 'evidence': ['recorded']}
        invoke, _ = self.genuine(lambda *_: (claude_events('HARMONY_BLOCKER ' + json.dumps(diagnosis)), 0))

        def lose_after_recorder(spec):
            invoke(spec)
            raise Died()

        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 6, workflow_id, token, runs_dir=self.runs, invoke=lose_after_recorder,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.worker_exits()
        outcome = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                     now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe, runs_dir=self.runs,
                                     exited=(6, workflow_id), deliver=False)
        self.assertEqual(outcome['dispatched'], [])
        active = self.ledger(6)['active']
        self.assertEqual(active['state'], 'stopped')
        self.assertEqual(te.held_decision(self.board_obj(), 6, active)['diagnosis']['decision_needed'], 'Authorize access')

    def test_a_later_queue_stop_wins_during_companion_recovery(self):
        queue = self.park_serial_head()
        confirmation = self.companion_recovery()
        real_collect = task_evidence.collect

        def stop_during_checks(*args, **kwargs):
            result = real_collect(*args, **kwargs)
            task_queue.decide(self.board_obj(), "stop", 5, expected_revision=queue.load()["revision"], now=te._now())
            return result

        with mock.patch.object(task_evidence, "collect", side_effect=stop_during_checks):
            status, result = self.call("POST", "/api/tasks/5/continuation/environment",
                                        confirmation)
        self.assertEqual(status, 200, result)
        self.assertFalse(result["dispatch"])
        self.assertEqual(queue.load()["serial_run"], "staged")
        self.assertEqual(queue.load()["paused"]["task_id"], 5)
        self.assertEqual(self.ledger(), self.before)
        self.assertEqual(len(self.launches), 1)

    def test_explicit_companion_recovery_can_resume_the_head_of_a_stopped_queue(self):
        queue = self.park_serial_head(state="staged")
        status, result = self.call("POST", "/api/tasks/5/continuation/environment",
                                    self.companion_recovery())
        self.assertEqual(status, 200, result)
        self.assertTrue(result["dispatch"], result)
        self.assertEqual(queue.load()["serial_run"], "running")
        self.assertEqual(queue.load()["current"]["workflow_id"], "5-w1")

    def test_a_second_stop_gets_its_own_workflow_owned_placement(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            ledger = ls.load()
            ledger["active"].update(reason="Second environment hold", updated_at=te._now())
            ls.write(ledger)
        self.assertTrue(te.sync_workflow_placement(self.board_obj(), 5))
        self.assertEqual(self.ticket(5)["lifecycle"]["workflow_hold"]["gate"], "Second environment hold")
        self.assertFalse(te.sync_workflow_placement(self.board_obj(), 5))

    def test_stopped_without_marker_is_never_progress_and_unresolved_continue_is_inert(self):
        self.assertEqual(task_transition.plan(self.board_obj(), self.httpd.execution_config(), 5)['state'], 'resume')
        before = self.ledger()
        result = self.resume(False)
        self.assertEqual(result['outcome'], 'held')
        self.assertFalse(result['dispatch'])
        self.assertEqual(self.ledger(), before)

    def test_environment_resolution_cannot_reuse_a_v2_pass_that_omitted_the_approved_test(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            doc = ls.load()
            active = doc['active']
            settings = active['settings']
            validation = copy.deepcopy(settings['validation'])
            validation['test_suites'][0].pop('proves')
            plan = task_evidence.derive(self.ticket(5), {**settings, 'validation': validation}, self.repo)
            plan['proof_version'] = 2
            active['evidence_plan'] = plan
            check = plan['checks'][0]
            doc['validation_evidence'] = {check['id']: {
                'id': check['id'], 'state': 'passed', 'check_sha': check['sha'], 'at': 'before',
                'fingerprint': 'same-tree', 'runtime': 'same-runtime'}}
            ls.write(doc)
        unrelated = "test_unrelated (m.Check) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        with mock.patch.object(task_evidence, 'FINGERPRINT', return_value='same-tree'), \
             mock.patch.object(task_evidence, 'RUNTIME', return_value='same-runtime'), \
             mock.patch.object(task_evidence, 'RUN_SUITE', return_value={'output': unrelated, 'exit_code': 0}) as run:
            result = self.resume()
        self.assertFalse(result['dispatch'], result)
        self.assertEqual(self.ledger()['active']['state'], 'stopped')
        run.assert_called_once()

    def test_resolved_environment_with_or_without_marker_preserves_graph_and_usage(self):
        for marker in (False, True):
            with self.subTest(marker=marker):
                ls = te.Ledger(self.workflow, 5)
                with ls.locked():
                    data = copy.deepcopy(self.before)
                    if marker: data['active']['interruption'] = {'cause': 'stopped', 'reason': data['active']['reason'], 'at': te._now()}
                    ls.write(data)
                graph = self.board_obj().graph_raw(5)
                result = self.resume()
                self.assertTrue(result['dispatch'], result)
                after = self.ledger()
                self.assertEqual(after['sequence'], self.before['sequence'])
                self.assertEqual(after['active']['attempts'], self.before['active']['attempts'])
                self.assertEqual(self.board_obj().graph_raw(5), graph)
                self.assertEqual(after['active']['settings'], self.before['active']['settings'])
                self.assertEqual(after['active']['recovery']['recovery_retries'], 0)
                self.assertEqual(after['active']['recovery']['usage'], self.before['active']['recovery']['usage'])
                self.assertIsNone(te.held_decision(self.board_obj(), 5, after['active']))
                self.assertFalse(self.resume()['outcome'] == 'resumed')

    def test_unresolved_validation_does_not_dispatch_or_clear_decision(self):
        with mock.patch.object(task_evidence, 'collect', return_value={'failed': ['baseline'], 'missing': []}):
            self.assertFalse(self.resume()['dispatch'])
        self.assertEqual(self.ledger(), self.before)

    def test_explicit_stop_revokes_even_with_resolution(self):
        q = task_queue.QueueStore(self.workflow)
        with mock.patch.object(project_settings, 'repository_controls', return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=q.load()['revision'], actor='human', now=te._now())
        with mock.patch.object(task_evidence, 'collect', side_effect=AssertionError('no collection after Stop')):
            self.assertFalse(self.resume()['dispatch'])
        self.assertEqual(self.ledger(), self.before)

    def test_live_worker_and_unknown_recorder_both_hold(self):
        lock = te._worker_lock(self.workflow, 5)
        try: self.assertEqual(self.resume()['outcome'], 'busy')
        finally: lock.close()
        live = [{'task_id': '5', 'run_id': 'unknown-review', 'role': 'reviewer', 'state': 'uncertain',
                 'active': {'state': 'uncertain', 'confirmed': False, 'basis': 'recorder process not checkable'}}]
        with mock.patch.object(task_evidence, 'collect', side_effect=AssertionError('no collection with uncertain ownership')):
            self.assertFalse(self.resume(live=live)['dispatch'])
        self.assertEqual(self.ledger(), self.before)

    def test_exhausted_budget_is_not_reset(self):
        with mock.patch.object(te, '_account_budget', return_value={'minutes': 20, 'usd': 0, 'runs_without_time': 0, 'runs_without_cost': 0}):
            result = self.resume()
        self.assertFalse(result['dispatch'])
        self.assertIn('budget', result['message'].lower())
        self.assertEqual(self.ledger(), self.before)

    def test_changed_authority_or_wrong_resolution_cannot_resume(self):
        bad = copy.deepcopy(self.resolution); self.resolution['decision_sha'] = 'wrong'
        self.assertFalse(self.resume()['dispatch'])
        self.resolution = bad
        ticket = self.ticket(5); ticket['scope']['summary'] = 'Broader work'; self.write(ticket)
        self.assertFalse(self.resume()['dispatch'])
        self.assertEqual(self.ledger(), self.before)

    def test_repeated_concurrent_continue_dispatches_one_worker(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.resume(), range(3)))
        for result in results:
            if result.get('dispatch'): self.fake_dispatch(self.board_obj(), 5, result['workflow_id'])
        self.assertEqual(len(self.launches), 2) # original writer + exactly one recovered worker
        events = self.ledger()['active']['recovery']['events']
        self.assertEqual(sum(e['kind'] == 'environment_resolution' for e in events), 1)
        self.assertEqual(self.ledger()['sequence'], 1)

    def test_board_start_and_chat_share_recovery_no_lane_move_or_reapproval(self):
        before_requests = copy.deepcopy(self.ticket(5)['approval_requests'])
        payload = {'request_id': 'resolved-start-0001', 'expected_revision': self.ticket(5)['board']['revision'],
                   'environment_resolution': self.resolution}
        status, result = self.call('POST', '/api/tasks/5/start', payload)
        self.assertEqual(status, 202, result)
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(self.ticket(5)['approval_requests'], before_requests)
        self.assertEqual(len(self.launches), 2)

    def test_chat_decision_reconciles_existing_stopped_fresh_approval(self):
        shown = self.offer()
        result = self.decide(shown, environment_resolution=self.resolution)
        self.assertTrue(result['launched'], result)
        self.assertEqual(self.ledger()['sequence'], 1)
        self.assertEqual(len(self.launches), 2)

    def test_environment_escalation_with_marker_is_held_until_explicit_resolution(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); active = data['active']
            active['recovery']['events'] = [{'kind': 'escalation', 'classification': 'runtime_environment',
                                           'reason': 'Approved baseline environment unavailable', 'at': te._now()}]
            active['interruption'] = {'cause': 'stopped', 'reason': active['reason'], 'at': te._now()}
            ls.write(data)
        before = self.ledger()
        self.assertFalse(self.resume(False)['dispatch'])
        self.assertEqual(self.ledger(), before)
        verdict, _ = task_queue._judge(self.board_obj(), {'task_id': 5, 'workflow_id': '5-w1'}, [])
        self.assertEqual(verdict, 'recoverable')

    def test_queue_classifies_all_stopped_claims_through_shared_rule(self):
        for marker in (False, True):
            with self.subTest(marker=marker):
                ls = te.Ledger(self.workflow, 5)
                with ls.locked():
                    data = ls.load()
                    if marker: data['active']['interruption'] = {'cause': 'stopped', 'reason': 'held'}
                    ls.write(data)
                verdict, _ = task_queue._judge(self.board_obj(), {'task_id': 5, 'workflow_id': '5-w1'}, [])
                self.assertEqual(verdict, 'recoverable')
                self.assertFalse(self.resume(False)['dispatch'])

    def test_stop_with_interruption_cannot_be_resolved_as_environment(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); data['active']['interruption'] = {'cause': 'stopped', 'reason': 'operator Stop'}; ls.write(data)
        self.before = self.ledger()
        self.test_explicit_stop_revokes_even_with_resolution()

    def test_typed_resolution_cannot_authorize_added_permissions_or_another_stop(self):
        original = copy.deepcopy(self.resolution)
        for key, value in [('kind', 'grant_new_external_access'), ('execution_sha', 'broader-offer'),
                           ('approval_request_id', 'another-approval'), ('stop_sha', 'stale-stop')]:
            with self.subTest(key=key):
                self.resolution = {**original, key: value}
                with mock.patch.object(task_evidence, 'collect', side_effect=AssertionError('no validation before authority')):
                    self.assertFalse(self.resume()['dispatch'])
                self.assertEqual(self.ledger(), self.before)

    def test_review_scope_decision_is_not_environment_recovery(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); data['active']['attempts'][-1]['role'] = 'reviewer'; ls.write(data)
        self.assertFalse(self.resume()['dispatch'])

    def test_foreign_owner_and_live_supervisor_prevent_recovery(self):
        with mock.patch.object(te, 'runner_lives', return_value=True):
            self.assertEqual(self.resume()['outcome'], 'busy')
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load()
            # A clean exit cleared ownership. Simulate an unresolved remote owner.
            data['active']['owner'] = {'host': 'unreachable-other-host'}
            ls.write(data)
        with mock.patch.object(task_evidence, 'collect', side_effect=AssertionError('unknown owner')):
            self.assertFalse(self.resume()['dispatch'])

    def test_provider_interruption_also_refuses_uncertain_supervisor(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); data['active']['recovery']['events'] = []
            data['active']['interruption'] = {'cause': 'stopped', 'reason': 'provider disconnected'}; ls.write(data)
        before = self.ledger()
        with mock.patch.object(te, 'runner_lives', return_value=True):
            self.assertFalse(self.resume(False)['dispatch'])
        self.assertEqual(self.ledger(), before)

    def test_stop_during_resolution_validation_cannot_commit_recovery(self):
        real_collect = task_evidence.collect
        def collect(*args, **kw):
            result = real_collect(*args, **kw)
            q = task_queue.QueueStore(self.workflow)
            with mock.patch.object(project_settings, 'repository_controls', return_value=False):
                task_queue.stop_orchestration(self.board_obj(), expected_revision=q.load()['revision'], actor='human', now=te._now())
            return result
        with mock.patch.object(task_evidence, 'collect', side_effect=collect):
            self.assertFalse(self.resume()['dispatch'])
        self.assertEqual(self.ledger(), self.before)

    def test_cli_continue_reuses_resolution_and_dispatch_token(self):
        import contextlib
        import io
        from harmony import cli
        project = {'root': self.repo, 'workflow_dir': self.workflow, 'runs_dir': self.runs}
        path = self.repo / 'environment-resolution.json'
        path.write_text(json.dumps(self.resolution))
        def dispatch(board, task_id, workflow_id, **kw):
            return self.fake_dispatch(board, task_id, workflow_id)
        for _ in range(2):
            output = io.StringIO()
            with mock.patch.object(cli, 'resolve_project', return_value=project), \
                    mock.patch.object(te, 'load_config', return_value=self.httpd.execution_config()), \
                    mock.patch.object(te, 'spawn_worker', side_effect=dispatch), contextlib.redirect_stdout(output):
                code = cli.main(['task', 'continue', '--task-id', '5', '--dispatch',
                                 '--environment-resolution', str(path), '--json'])
            self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(self.ledger()['sequence'], 1)

    def test_environment_hold_appearing_during_ownership_check_cannot_use_generic_recovery(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); data['active']['recovery']['events'] = []; ls.write(data)
        self.to_todo()
        def supervisor_gone(*args):
            with ls.locked():
                data = ls.load(); data['active']['recovery']['events'].append({
                    'kind': 'escalation', 'classification': 'runtime_environment', 'reason': 'new environment hold'})
                ls.write(data)
            return False
        with mock.patch.object(te, 'runner_lives', side_effect=supervisor_gone):
            result = self.resume(False)
        self.assertFalse(result['dispatch'])
        self.assertEqual(self.ledger()['active']['state'], 'stopped')

    def test_automatic_unknown_markerless_hold_cannot_use_explicit_admission_restore(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); data['active']['recovery']['events'] = []; ls.write(data)
        self.to_todo()
        self.assertFalse(self.resume(False, automatic=True)['dispatch'])
        self.assertTrue(self.resume(False)['dispatch'])

    def test_pre_readiness_claim_continue_retains_original_contract(self):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            data = ls.load(); data['active']['recovery']['events'] = []; ls.write(data)
        self.to_todo()
        before = copy.deepcopy(self.ledger())
        approvals = copy.deepcopy(self.ticket(5)['approval_requests'])
        self.assertNotIn('worker_readiness', before['active']['settings'])
        with mock.patch.object(te, 'WORKER_READINESS_VERSION', 1):
            result = self.resume(False)
        self.assertTrue(result['dispatch'], result)
        after = self.ledger()
        self.assertEqual(after['sequence'], before['sequence'])
        self.assertEqual(after['active']['settings'], before['active']['settings'])
        self.assertEqual(after['active']['workflow_id'], before['active']['workflow_id'])
        self.assertEqual(self.ticket(5)['approval_requests'], approvals)

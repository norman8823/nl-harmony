"""Inspect extraction uses captured execution evidence, never agent claims as tests."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from harmony import cli, execution_report as report
import direct_run_recorder as recorder


class ExecutionReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        self.workflow = self.root / '.workflow'
        (self.workflow / 'tickets').mkdir(parents=True)
        (self.workflow / 'tickets/7.json').write_text(json.dumps({'id': 7, 'scope': {'summary': 'Implement add(a, b)'}, 'status': 'DONE'}))

    def write_run(self, rid, events, *, role='writer', provider='claude', review=None, start='2026-10-27T00:00:00Z'):
        path = self.runs / (rid + '.stream.jsonl')
        path.write_text('\n'.join(json.dumps(e) for e in events) + '\n')
        record = recorder.build_record(task_id='7', run_id=rid, role=role, model_requested='requested-model',
            events=events, exit_code=0, wall_duration_ms=100, started_at=start, ended_at=None,
            argv=["codex", "exec", "--json", "-m", "requested-model"] if provider == "codex" else None,
            stream_path=str(path), api_key_env_present=False, provider=provider)
        if review:
            record['outcome']['review'] = {'value': review, 'source': 'operator'}
        (self.runs / (rid + '.json')).write_text(json.dumps(record))
        return path

    def build(self):
        return report.build_report(self.workflow, self.runs, '7')

    def tool(self, kind, block):
        return {'type': kind, 'message': {'content': [block]}}

    def test_denied_edit_is_not_implementation_even_with_cli_success(self):
        self.write_run('denied', [
            self.tool('assistant', {'type':'tool_use','id':'edit','name':'Edit','input':{'file_path':'arithmetic.py','old_string':'raise NotImplementedError','new_string':'return a + b'}}),
            self.tool('user', {'type':'tool_result','tool_use_id':'edit','is_error':True,'content':'Permission denied'}),
            {'type':'result','subtype':'success','result':'I completed implementation and all tests passed.',
             'permission_denials':[{'tool_use_id':'edit','tool_name':'Edit','tool_input':{'file_path':'arithmetic.py'}}]}])
        result = self.build()
        self.assertEqual(result['changes'], [])
        self.assertEqual(result['checks'], [])
        self.assertEqual(result['runs'][0]['outcome']['cli']['value'], 'success')
        self.assertEqual(result['runs'][0]['actions'][0]['status'], 'denied')
        self.assertTrue(any('Permission denied' in i['text'] for i in result['runs'][0]['issues']))

    def test_direct_completion_is_reported_without_fabricating_checks_or_review(self):
        ticket = self.workflow / 'tickets/7.json'
        data = json.loads(ticket.read_text())
        data['lifecycle'] = {'closure': {'kind': 'codex', 'note': '147 checks passed; completed directly.'}}
        data['board'] = {'stage': 'Done', 'revision': 2, 'next_action': 'Complete'}
        ticket.write_text(json.dumps(data))
        result = self.build()
        self.assertEqual(result['completion']['label'], 'Completed by Codex')
        self.assertIn('147 checks', result['verification']['reported']['text'])
        self.assertEqual(result['verification']['captured_checks'], 0)
        self.assertIsNone(result['verification']['independent_review'])
        self.assertFalse(result['checks'])
        self.assertEqual(result['current']['phase'], 'complete')
        self.assertTrue(any('reported only' in gap for gap in result['gaps']))

    def test_direct_current_status_historical_snapshot_and_reference_availability_are_distinct(self):
        ticket = self.workflow / 'tickets/7.json'
        data = json.loads(ticket.read_text())
        data['lifecycle'] = {'closure': {'kind': 'codex', 'note': '21 tests and independent review passed (reported).'}}
        data['board'] = {'stage': 'Done', 'revision': 3, 'next_action': 'Begin investigation'}
        ticket.write_text(json.dumps(data))
        evidence = self.workflow / 'evidence/task-7'; evidence.mkdir(parents=True)
        present = evidence / 'tests.log'; present.write_text('Ran 21 tests in 1s\n\nOK\n')
        unreadable = evidence / 'review.md'; unreadable.write_text('Review passed')
        missing = evidence / 'missing.log'
        (self.workflow / 'checkpoints').mkdir()
        checkpoint = {'revision': 2, 'updated_at': '2026-11-14T20:00:00Z', 'ticket': {'status': 'BACKLOG'},
                      'handoff': {'evidence_refs': [str(present), str(unreadable), str(missing)]}}
        cp = self.workflow / 'checkpoints/7.json'; cp.write_text(json.dumps(checkpoint))
        before = {p: p.read_bytes() for p in (ticket, cp, present, unreadable)}
        with mock.patch('os.access', side_effect=lambda path, mode: path != str(unreadable)):
            result = self.build()
        self.assertEqual(result['current']['status'], 'DONE')
        self.assertIsNone(result['current']['next_action'])
        self.assertEqual(result['records']['ticket']['data']['board']['next_action'], 'Begin investigation')
        self.assertEqual(result['records']['checkpoint']['snapshot'],
                         {'revision': 2, 'at': '2026-11-14T20:00:00Z', 'status': 'BACKLOG'})
        self.assertEqual([r['status'] for r in result['verification']['references']], ['present', 'unreadable', 'missing'])
        self.assertEqual(result['verification']['captured_checks'], 0)
        self.assertEqual(result['checks'], [])
        self.assertIsNone(result['verification']['independent_review'])
        self.assertIn('21 tests', result['verification']['reported']['text'])
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_unreadable_checkpoint_is_disclosed_without_changing_completion(self):
        (self.workflow / 'checkpoints').mkdir()
        (self.workflow / 'checkpoints/7.json').write_text('unreadable JSON')
        result = self.build()
        self.assertEqual(result['current']['status'], 'DONE')
        self.assertIsNone(result['records']['checkpoint']['data'])
        self.assertTrue(any('No readable checkpoint' in gap for gap in result['gaps']))
        self.assertEqual(result['verification']['references'], [])

    def test_malformed_checkpoint_metadata_is_unavailable_and_raw_record_is_retained(self):
        (self.workflow / 'checkpoints').mkdir()
        cp = self.workflow / 'checkpoints/7.json'
        for value in ({'handoff':['bad']}, {'handoff':{'evidence_refs':1}}, {'handoff':{'evidence_refs':0}}, {'ticket':'old'},
                      {'handoff':{'evidence_refs':[{'path':'bad'}]}}):
            with self.subTest(value=value):
                cp.write_text(json.dumps(value)); original = cp.read_bytes()
                result = self.build()
                self.assertEqual(result['records']['checkpoint']['data'], value)
                self.assertIn('Unreadable checkpoint', result['records']['checkpoint']['metadata_problem'])
                self.assertTrue(any('Unreadable checkpoint' in gap for gap in result['gaps']))
                self.assertEqual(result['verification']['references'], [])
                self.assertEqual(result['current']['status'], 'DONE')
                self.assertEqual(cp.read_bytes(), original)

    def test_reference_availability_uses_the_canonical_task_project(self):
        from harmony import task_execution as te
        project = self.root.resolve() / 'assigned'; project.mkdir()
        (project/'evidence').mkdir(); (project/'evidence/tests.log').write_text('Unverified claim')
        ticket = self.workflow/'tickets/7.json'; data = json.loads(ticket.read_text())
        data['lifecycle'] = {'origin_project': str(project)}; ticket.write_text(json.dumps(data))
        (self.workflow/'checkpoints').mkdir()
        (self.workflow/'checkpoints/7.json').write_text(json.dumps({'handoff':{'evidence_refs':['evidence/tests.log']}}))
        self.assertEqual(te.store.Board(self.workflow,self.root).for_task(7).project_root, project)
        result = self.build()
        self.assertEqual(result['verification']['references'][0]['status'], 'present')
        self.assertEqual(result['verification']['references'][0]['path'], str(project/'evidence/tests.log'))
        self.assertEqual(result['checks'], [])

    def test_unresolvable_reference_is_unreadable_without_importing_results(self):
        (self.workflow/'checkpoints').mkdir()
        ref = '~harmony-no-such-user-185/evidence.log'
        (self.workflow/'checkpoints/7.json').write_text(json.dumps({'handoff':{'evidence_refs':[ref]}}))
        result = self.build()
        self.assertEqual(result['verification']['references'], [{'ref':ref,'status':'unreadable','path':None}])
        self.assertEqual(result['checks'], [])

    def test_current_verification_does_not_reuse_review_of_an_earlier_cycle(self):
        from harmony import task_execution as te
        reviews = [{"run_id": "old-review", "verdict": "pass", "basis": "structured workflow review evidence",
                    "evidence": {"state": "recorded", "applicability": "recorded_cycle"}}]
        ticket = json.loads((self.workflow / 'tickets/7.json').read_text())
        ticket['status'] = 'IMPLEMENTING'
        new_graph = {"created_at": "new-cycle", "nodes": []}
        with mock.patch.object(te, '_load_graph', return_value=(new_graph, None)), \
                mock.patch.object(te.store, 'completion_check', return_value={'reasons': [], 'cycle': None}):
            current = report.current_state(self.workflow, self.runs, '7', ticket, [], reviews)
        self.assertIsNone(current['verification']['independent_review'])
        self.assertEqual(reviews[0]['verdict'], 'pass')

    def test_coordinator_validation_is_retained_without_provider_test_commands(self):
        (self.workflow / 'executions').mkdir()
        ledger = {'history': [{'workflow_id': '7-w1', 'outcome': 'completed'}],
                  'validation_runs': [
                      {'workflow_id': '7-w1', 'outcome': 'failed', 'tests_executed': 2},
                      {'workflow_id': '7-w1', 'outcome': 'passed', 'tests_executed': 2},
                      {'workflow_id': '7-w1', 'outcome': 'pending'},
                      {'workflow_id': 'unassociated', 'outcome': 'passed'}]}
        (self.workflow / 'executions/7.json').write_text(json.dumps(ledger))
        result = self.build()
        records = result['verification']['recorded_validation']
        self.assertEqual({r['outcome'] for r in records}, {'passed', 'failed'})
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r['workflow_id'] == '7-w1' and r['tests_executed'] == 2 for r in records))
        self.assertEqual(result['checks'], [])
        self.assertEqual(result['verification']['captured_checks'], 0)
        self.assertFalse(any('captured test verification is unavailable' in gap for gap in result['gaps']))
        self.assertIsNone(result['verification']['independent_review'])

    def test_current_phase_names_running_phase_and_acceptance_gate(self):
        from harmony import task_execution as te
        ticket = json.loads((self.workflow / 'tickets/7.json').read_text())
        ticket['status'] = 'IMPLEMENTING'
        (self.workflow / 'executions').mkdir(exist_ok=True)
        for phase in ('implement', 'review-1'):
            graph = {'created_at': 'current', 'nodes': [{'id': phase, 'state': 'running'}]}
            with mock.patch.object(te, '_load_graph', return_value=(graph, None)), \
                    mock.patch.object(te.store, 'completion_check', return_value={'reasons': [], 'cycle': None}):
                state = report.current_state(self.workflow, self.runs, '7', ticket, [], [])
            self.assertEqual(state['phase'], phase)
        (self.workflow / 'executions/7.json').write_text(json.dumps({'active': {'state': 'awaiting_gate'}}))
        with mock.patch.object(te, '_load_graph', return_value=(None, None)), \
                mock.patch.object(te.store, 'completion_check', return_value={'reasons': [], 'cycle': None}), \
                mock.patch.object(te.store, 'human_acceptance_required', return_value=True):
            state = report.current_state(self.workflow, self.runs, '7', ticket, [], [])
        self.assertEqual(state['phase'], 'awaiting_acceptance')

    def test_chronological_correction_and_review_keep_exact_evidence(self):
        self.write_run('review', [
            {'type':'item.completed','item':{'type':'command_execution','command':'python3 -m unittest -v && git status','exit_code':0,'status':'completed',
                'aggregated_output':'test_add ... ok\n\nRan 1 test in 0.001s\n\nOK\n?? arithmetic.py\n'}},
            {'type':'item.completed','item':{'type':'agent_message','text':'PASS — add(a, b) returns a + b; four subcases preserved.'}},
            {'type':'turn.completed','usage':{}}], role='reviewer', provider='codex', review='pass', start='2026-10-27T00:02:00Z')
        self.write_run('correction', [
            self.tool('assistant', {'type':'tool_use','id':'edit','name':'Edit','input':{'file_path':'arithmetic.py','old_string':'raise NotImplementedError','new_string':'return a + b'}}),
            self.tool('user', {'type':'tool_result','tool_use_id':'edit','content':'File updated.'}),
            {'type':'result','subtype':'success','result':'Implemented add.'}], role='correction', start='2026-10-27T00:01:00Z')
        result = self.build()
        self.assertEqual([r['run_id'] for r in result['runs']], ['correction', 'review'])
        self.assertEqual(result['changes'][0]['after'], 'return a + b')
        self.assertEqual(result['checks'][0]['tests'], 1)  # never turns four subcases into four test methods
        self.assertEqual(result['checks'][0]['result'], 'pass')
        self.assertEqual(result['checks'][0]['source']['line'], 1)
        self.assertEqual(result['reviews'][0]['basis'], 'operator')
        self.assertTrue(any('requested-only' in gap for gap in result['gaps']))

    def test_failed_runner_output_and_agent_prose_remain_distinct(self):
        self.write_run('review', [
            {'type':'item.completed','item':{'type':'command_execution','command':'python3 -m unittest -v','exit_code':1,'status':'failed',
                'aggregated_output':'NotImplementedError\n\nRan 1 test in 0.001s\n\nFAILED (errors=4)\n'}},
            {'type':'item.completed','item':{'type':'agent_message','text':'All tests passed.'}},
            {'type':'turn.completed','usage':{}}], provider='codex')
        result = self.build()
        self.assertEqual(result['checks'][0]['result'], 'fail')
        self.assertIn('All tests passed', result['runs'][0]['narrative']['text'])
        self.assertTrue(result['runs'][0]['issues'])
        self.assertIsNone(report.test_result('The agent reports 42 passed in 1s.'))

    def test_multiple_runner_summaries_do_not_hide_an_earlier_failure(self):
        result = report.test_result('Ran 1 test in 0.1s\n\nFAILED (errors=1)\nRan 1 test in 0.1s\n\nOK\n')
        self.assertEqual(result['result'], 'fail')
        self.assertIn('FAILED', result['summary'])
        self.assertIn('OK', result['summary'])
        self.assertIsNone(result['tests'])

    def test_missing_malformed_and_oversize_streams_fail_closed(self):
        path = self.write_run('missing', [{'type':'result','subtype':'success'}])
        path.unlink()
        result = self.build()
        self.assertFalse(result['checks'])
        self.assertIn('cannot be read', result['runs'][0]['gaps'][0])
        path.write_text('not json\n[]\n')
        self.assertIn('2 malformed', self.build()['runs'][0]['gaps'][0])
        path.write_bytes(b'x' * (report.MAX_STREAM_BYTES + 1))
        self.assertIn('8 MiB', self.build()['runs'][0]['gaps'][0])

    def test_long_output_keeps_runner_result_without_exposing_full_log(self):
        self.write_run('review', [
            {'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'python3 -m unittest -v',
                'exit_code': 0, 'status': 'completed', 'aggregated_output': 'x' * 18000 + '\nRan 2 tests in 0.1s\n\nOK\n'}},
            {'type': 'turn.completed', 'usage': {}}], provider='codex')
        result = self.build()
        self.assertEqual(result['checks'][0]['tests'], 2)
        self.assertLess(len(result['runs'][0]['actions'][0]['output']), 17000)
        self.assertTrue(any('excerpted' in gap for gap in result['gaps']))

    def test_private_reasoning_and_init_payloads_are_not_reported(self):
        self.write_run('plan', [
            {'type':'system','subtype':'init','credential':'PRIVATE_INIT'},
            self.tool('assistant', {'type':'thinking','thinking':'PRIVATE_REASONING','signature':'PRIVATE_SIGNATURE'}),
            self.tool('assistant', {'type':'text','text':'Plan: implement arithmetic.py.'}),
            {'type':'result','subtype':'success','result':'Plan: implement arithmetic.py.'}], role='planner')
        serialized = json.dumps(self.build())
        self.assertNotIn('PRIVATE_', serialized)
        self.assertIn('Plan: implement arithmetic.py.', serialized)

    def test_read_only_preserves_records_and_rejects_traversal(self):
        self.write_run('writer', [{'type':'result','subtype':'success'}])
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = self.build()
        self.assertEqual(result['objective'], 'Implement add(a, b)')
        self.assertTrue(any('approval' in gap for gap in result['gaps']))
        self.assertEqual(before, {p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
        with self.assertRaises(ValueError):
            report.build_report(self.workflow, self.runs, '../7')

    def test_resources_reuse_observability_exact_ids_and_provider_accounting(self):
        import run_observability as obs
        self.write_run('codex', [{'type': 'turn.completed', 'usage': {
            'input_tokens': 100, 'cached_input_tokens': 40, 'output_tokens': 10, 'reasoning_output_tokens': 7}}], provider='codex')
        self.write_run('claude', [{'type': 'result', 'subtype': 'success', 'usage': {
            'input_tokens': 5, 'cache_creation_input_tokens': 7, 'cache_read_input_tokens': 11, 'output_tokens': 13}}])
        # Session totals and reasoning must never get added to invocation totals.
        path = self.runs / 'claude.json'
        record = json.loads(path.read_text())
        record['session_cumulative']['totals'] = {k: 999999 for k in obs.TOKEN_FIELDS}
        record['tokens']['reasoning_output'] = 999999
        path.write_text(json.dumps(record))
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = self.build()['accounting']
        summary = obs.task_observability(self.runs, '7')['summary']
        groups = obs.aggregate_attribution(summary['attribution']['rows'], ('run_id',))
        self.assertEqual({rid: row['processed_tokens'] for rid, row in result['runs'].items()},
                         {row['run_id']: row['total'] for row in groups})
        self.assertEqual(result['runs']['codex']['processed_tokens'], 110)
        self.assertEqual(result['runs']['claude']['processed_tokens'], 36)
        self.assertEqual(result['task_processed_tokens'], 146)
        self.assertEqual(sum(r['processed_tokens'] for r in result['runs'].values()),
                         sum(g['total'] for g in summary['attribution']['by_provider_model_role']))
        for run in summary['runs']:
            self.assertEqual(result['runs'][run['run_id']]['duration_ms'], run['duration_ms'])
        self.assertIsNone(json.loads((self.runs / 'codex.json').read_text())['tokens']['cache_creation_input'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_multi_model_run_is_grouped_once_by_exact_run_id(self):
        self.write_run('mixed', [{'type': 'result', 'subtype': 'success', 'usage': {
            'input_tokens': 8, 'cache_creation_input_tokens': 6, 'cache_read_input_tokens': 10, 'output_tokens': 12}}])
        path = self.runs / 'mixed.json'
        record = json.loads(path.read_text())
        record['model']['reported']['value'] = ['model-a', 'model-b']
        record['session_cumulative']['by_model'] = {name: {'uncached_input': 4, 'cache_creation_input': 3,
            'cached_input': 5, 'output': 6} for name in ['model-a', 'model-b']}
        path.write_text(json.dumps(record))
        import run_observability as obs
        self.assertEqual(len(obs.task_observability(self.runs, '7')['summary']['attribution']['rows']), 2)
        result = self.build()['accounting']
        self.assertEqual(result['runs']['mixed']['processed_tokens'], 36)
        self.assertEqual(result['task_processed_tokens'], 36)

    def test_partial_or_missing_resources_stay_unknown_and_zero_stays_zero(self):
        self.write_run('partial', [{'type': 'result', 'subtype': 'success', 'usage': {
            'input_tokens': 5, 'cache_read_input_tokens': 10, 'output_tokens': 2}}])
        path = self.runs / 'partial.json'
        record = json.loads(path.read_text())
        record['duration_ms'] = {}
        path.write_text(json.dumps(record))
        self.write_run('zero', [{'type': 'result', 'subtype': 'success', 'usage': {
            'input_tokens': 0, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0, 'output_tokens': 0}}])
        result = self.build()['accounting']
        self.assertIsNone(result['runs']['partial']['processed_tokens'])
        self.assertIsNone(result['runs']['partial']['duration_ms']['value'])
        self.assertEqual(result['runs']['zero']['processed_tokens'], 0)
        self.assertIsNone(result['task_processed_tokens'])

    def test_original_public_response_is_available_unchanged_beyond_excerpt_limit(self):
        original = 'Plan: arithmetic.py\n\nAcceptance criteria:\n- preserve signature\n' + ('original text\n' * 1800)
        path = self.write_run('original', [{'type': 'result', 'subtype': 'success', 'result': original}])
        before = path.read_bytes()
        self.assertEqual(self.build()['runs'][0]['narrative']['text'], original)
        self.assertEqual(path.read_bytes(), before)

"""Task80 report projections/downloads are read-only; no model or workflow runs."""
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
import zipfile
from unittest import mock

from test_task_lifecycle import LifecycleFixture, graph_ticket
from test_board_observability import run_record, server
from test_companion_ui import CHROME, operator_access, run_browser

reporting = server.execution_report


class ProjectionAndBundle(LifecycleFixture):
    def setUp(self):
        super().setUp()
        self.write(graph_ticket(20))
        self.run_graph(20, finish_release=False)
        graph_path = self.workflow / 'graphs/20.json'
        graph = json.loads(graph_path.read_text())
        review = next(n for n in graph['nodes'] if n['type'] == 'review')
        rid = '20-w1-review-1-fixture'
        review['run_ids'] = [rid]
        graph_path.write_text(json.dumps(graph))
        self.stream = self.runs / (rid + '.stream.jsonl')
        self.stream.write_text(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Retained full public report.'}})+'\n')
        record = run_record('20', rid, 30); record['role'] = 'reviewer'; record['stream_path'] = str(self.stream)
        (self.runs / (rid + '.json')).write_text(json.dumps(record))
        self.proof_path = self.workflow / 'executions/20' / (rid + '.review.json')
        self.proof_path.parent.mkdir(parents=True)
        self.proof = {'run_id': rid, 'verdict': 'pass', 'code_review': 'pass', 'summary': 'Code review passed; live verification pending.',
                      'at': '2026-10-01T00:01:00Z', 'stream_sha256': hashlib.sha256(self.stream.read_bytes()).hexdigest(),
                      'validation_pending': [{'kind': 'missing_evidence', 'summary': 'Live browser proof remains required'}]}
        self.proof_path.write_text(json.dumps(self.proof))
        store = server.task_execution.Ledger(self.workflow, 20)
        self.ledger_path = store.path
        ledger = store.load()
        ledger['sequence'] = 1
        ledger['history'].append({'workflow_id': '20-w1', 'outcome': 'completed',
            'claimed_at': '2026-10-01T00:00:00Z', 'ended_at': '2026-10-01T00:02:00Z', 'graph_created_at': graph['created_at'],
            'attempts': [{'run_id': rid, 'node': 'review-1', 'role': 'reviewer'}]})
        store.write(ledger)

    def report(self):
        return reporting.build_report(self.workflow, self.runs, '20')

    def test_structured_review_resolves_null_recorder_verdict_with_exact_cycle_and_stream(self):
        report = self.report(); review = report['reviews'][0]
        self.assertEqual(review['verdict'], 'pass')
        self.assertEqual(review['evidence']['workflow_id'], '20-w1')
        self.assertEqual(len(review['evidence']['validation_pending']), 1)
        self.assertEqual(report['cycles'][0]['metrics']['wall_ms'], 120000)
        self.assertGreater(report['accounting']['task_processed_tokens'], 30)  # includes cached input

    def test_changed_stream_wrong_cycle_and_validation_only_do_not_become_passing_review(self):
        self.stream.write_text(self.stream.read_text() + '{}\n')
        self.assertIsNone(self.report()['reviews'][0]['verdict'])
        self.stream.write_text(self.stream.read_text().removesuffix('{}\n'))
        ledger = json.loads(self.ledger_path.read_text()); ledger['history'][0]['graph_created_at'] = 'different cycle'
        self.ledger_path.write_text(json.dumps(ledger))
        self.assertIsNone(self.report()['reviews'][0]['verdict'])
        self.proof['source'] = 'validation'; self.proof_path.write_text(json.dumps(self.proof))
        report = self.report()
        self.assertEqual(report['reviews'], [])
        self.assertEqual(report['runs'][0]['phase'], 'validation')

    def test_later_definition_does_not_inherit_old_scope_review(self):
        t = self.ticket(20); t['definition_provenance'] = {'at': '2026-11-07T00:00:00Z'}; self.write(t)
        self.assertEqual(self.report()['reviews'][0]['evidence']['applicability'], 'prior_definition')

    def test_direct_graph_handoff_reports_actual_review_without_inventing_model_runs(self):
        path = self.workflow / 'graphs/20.json'
        graph = json.loads(path.read_text())
        for node in graph['nodes']:
            node['run_ids'] = []
        proof = self.workflow / 'evidence/task-20/direct-review.json'
        proof.parent.mkdir(parents=True, exist_ok=True)
        proof.write_text(json.dumps({'source': 'independent-review', 'verdict': 'pass',
            'at': '2026-11-07T12:00:00Z', 'summary': 'Read-only direct review passed'}))
        review = next(n for n in graph['nodes'] if n['type'] == 'review')
        review['evidence_refs'] = [str(proof)]
        path.write_text(json.dumps(graph))
        report = self.report()
        cycle = next(c for c in report['cycles'] if c.get('cycle_id'))
        self.assertEqual(cycle['metrics']['model_runs'], 0)
        self.assertIsNone(cycle['metrics']['processed_tokens'])
        self.assertTrue(all(s['is_graph_handoff'] for s in cycle['steps']))
        self.assertEqual(report['reviews'][-1]['basis'], 'recorded independent graph review')
        self.assertIsNone(report['reviews'][-1]['run_id'])
        proof.write_text(json.dumps({'source': 'validation', 'verdict': 'pass'}))
        self.assertFalse(any(r['basis'] == 'recorded independent graph review' for r in self.report()['reviews']))

    def test_local_validation_has_no_invented_model_usage_and_full_detail_is_retained(self):
        l = json.loads(self.ledger_path.read_text());l['validation_runs'] = [{'workflow_id':'20-w1','at':'2026-10-01T00:00:30Z','elapsed_s':1.5,'outcome':'failed','executed':['tests/test_one.py']}]
        self.ledger_path.write_text(json.dumps(l))
        steps = self.report()['cycles'][0]['steps']
        validation = next(s for s in steps if s.get('phase') == 'validation')
        self.assertEqual(validation['metrics']['duration_ms']['value'], 1500)
        self.assertIsNone(validation['metrics']['processed_tokens'])
        self.assertEqual(validation['recorded_detail']['executed'], ['tests/test_one.py'])

    def test_zip_full_records_manifest_redaction_missing_and_path_confinement(self):
        full = 'Full output beyond UI excerpt\n' * 2000
        log = self.proof_path.parent / 'validation.log'; log.write_text(full)
        self.stream.write_text(self.stream.read_text() + json.dumps({'type':'assistant','message':{'content':[{'type':'thinking','thinking':'PRIVATE_REASONING'}, {'type':'text','text':'public response'}]}, 'api_key':'SECRET_VALUE'})+'\n')
        outside = self.repo / 'private.txt'; outside.write_text('DO_NOT_EXPORT')
        (self.proof_path.parent / 'escape.txt').symlink_to(outside)
        before = {p: p.read_bytes() for p in self.workflow.rglob('*.json')}
        data, manifest = reporting.export_bundle(self.workflow, self.runs, '20', include_evidence=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.read('workflow/executions/20/validation.log').decode(), full)
            combined = b'\n'.join(archive.read(n) for n in archive.namelist())
            self.assertNotIn(b'PRIVATE_REASONING', combined);self.assertNotIn(b'SECRET_VALUE', combined)
            self.assertNotIn(b'DO_NOT_EXPORT', combined)
            self.assertTrue(json.loads(archive.read('manifest.json'))['unavailable'])
        self.assertTrue(any('checkpoints/20.json' in r['source'] for r in manifest['unavailable']))
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_http_zip_is_usable_attachment_and_does_not_run_or_write(self):
        (self.proof_path.parent / 'fixture.log').write_text('Dummy private log content')
        (self.proof_path.parent / 'fixture.png').write_bytes(b'Dummy private screenshot')
        before = self.ledger_path.read_bytes()
        with mock.patch.object(server.task_execution, 'spawn_worker', side_effect=AssertionError('No launch')):
            status, body = self.request('GET', '/api/inspect/20/logs.zip')
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(sorted(archive.namelist()), ['manifest.json', 'summary.json'])
            self.assertEqual(json.loads(archive.read('manifest.json'))['mode'], 'summary')
            self.assertEqual(json.loads(archive.read('summary.json'))['task_id'], '20')
            self.assertNotIn(str(self.repo).encode(), archive.read('summary.json') + archive.read('manifest.json'))
        status, body = self.request('GET', '/api/inspect/20/logs.zip?include_evidence=1')
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertIn('workflow/executions/20/fixture.log', archive.namelist())
            self.assertIn('workflow/executions/20/fixture.png', archive.namelist())
        self.assertEqual(self.ledger_path.read_bytes(), before)
        self.assertEqual(self.request('GET', '/api/inspect/999999/logs.zip')[0], 404)


    def test_timezone_ordering_and_unknown_scope_time_are_truthful(self):
        t = self.ticket(20);t['definition_provenance']={'at':'2026-10-01T08:00:00-05:00'};self.write(t)
        self.proof['at']='2026-10-01T10:00:00Z';self.proof_path.write_text(json.dumps(self.proof))
        self.assertEqual(self.report()['reviews'][0]['evidence']['applicability'],'prior_definition')
        t['definition_provenance']['at']='not a timestamp';self.write(t)
        self.assertEqual(self.report()['reviews'][0]['evidence']['applicability'],'scope_time_unverified')
        ledger=json.loads(self.ledger_path.read_text());first=ledger['history'][0]
        first.update(claimed_at='2026-10-01T10:00:00Z',ended_at='2026-10-01T10:30:00Z')
        ledger['history'].append({**first,'workflow_id':'20-w2','attempts':[], 'claimed_at':'2026-10-01T06:00:00-05:00','ended_at':'2026-10-01T06:30:00-05:00'})
        self.ledger_path.write_text(json.dumps(ledger))
        self.assertEqual(self.report()['accounting']['wall_ms'],5400000)

    def test_recorder_references_cannot_export_or_render_another_task(self):
        foreign=self.runs/'21-private.log';foreign.write_text('FOREIGN_PRIVATE_CONTENT')
        t=self.ticket(20);t['evidence_refs']=[str(foreign)];self.write(t)
        record_path=self.runs/'20-w1-review-1-fixture.json'
        record=json.loads(record_path.read_text());record.update(_path=str(foreign),stream_path=str(foreign));record_path.write_text(json.dumps(record))
        report=self.report();self.assertEqual(report['runs'][0]['messages'],[])
        self.assertEqual(Path(report['runs'][0]['evidence'][0]['path']).resolve(),record_path.resolve())
        data,manifest=reporting.export_bundle(self.workflow,self.runs,'20', include_evidence=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertNotIn(b'FOREIGN_PRIVATE_CONTENT',b'\n'.join(archive.read(n) for n in archive.namelist()))
        self.assertTrue(any('not this task' in r['reason'] or 'does not match' in r['reason'] for r in manifest['unavailable']))

    def test_custom_owned_run_ids_and_matching_sidecars_are_preserved(self):
        original=self.runs/'20-w1-review-1-fixture.json'
        record=json.loads(original.read_text());record['run_id']='custom-review';record['stream_path']=str(self.runs/'custom-review.stream.jsonl')
        Path(record['stream_path']).write_bytes(self.stream.read_bytes())
        (self.runs/'custom-review.json').write_text(json.dumps(record))
        run=next(r for r in self.report()['runs'] if r['run_id']=='custom-review')
        self.assertTrue(run['messages'])
        data,_=reporting.export_bundle(self.workflow,self.runs,'20', include_evidence=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertIn('runs/custom-review.json',archive.namelist());self.assertIn('runs/custom-review.stream.jsonl',archive.namelist())

    def test_log_credentials_are_redacted_without_losing_public_output(self):
        log=self.proof_path.parent/'public.log'
        log.write_text('public output\nAuthorization: Basic DUMMY_BASIC_MARKER\n{"api_key":"DUMMY_CREDENTIAL_MARKER","password":"DUMMY_PASSWORD_MARKER"}\nGITHUB_TOKEN=DUMMY_GITHUB_MARKER\n')
        with log.open('a') as stream:
            stream.write('Cookie: session=DUMMY_COOKIE_MARKER\nhttps://fixture:DUMMY_URL_MARKER@example.invalid\n'
                         '-----BEGIN ' + 'PRIVATE KEY-----\nDUMMY_INCOMPLETE_MARKER')
        data,manifest=reporting.export_bundle(self.workflow,self.runs,'20', include_evidence=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            content=archive.read('workflow/executions/20/public.log')
            self.assertIn(b'public output',content)
            for token in (b'DUMMY_BASIC_MARKER', b'DUMMY_CREDENTIAL_MARKER', b'DUMMY_PASSWORD_MARKER',
                          b'DUMMY_GITHUB_MARKER', b'DUMMY_COOKIE_MARKER', b'DUMMY_URL_MARKER',
                          b'DUMMY_INCOMPLETE_MARKER'):
                self.assertNotIn(token, content)
        self.assertTrue(next(f for f in manifest['files'] if f['path'].endswith('public.log'))['redacted'])

    def test_opening_inspect_is_read_only_while_board_completion_policy_remains(self):
        self.write(graph_ticket(22,authorization={'granted':True}))
        self.run_graph(22,finish_release=False)
        paths=[self.workflow/'tickets/22.json',self.workflow/'graphs/22.json',self.ledger_path]
        before={p:p.read_bytes() for p in paths}
        for endpoint in ('board/22','inspect/22','observability/22','tasks/22/readiness','queue?read_only=1','inspect/22/logs.zip'):
            self.assertEqual(self.request('GET','/api/'+endpoint)[0],200,endpoint)
        self.assertEqual(before,{p:p.read_bytes() for p in paths})
        self.assertNotEqual(self.ticket(22)['status'],'DONE')
        self.assertEqual(self.call('GET','/api/board')[0],200)
        self.assertEqual(self.ticket(22)['status'],'DONE')


# Actual #80/#104 copies are opt-in so this suite remains usable in a clean checkout.
import os
import shutil


@unittest.skipUnless(CHROME and os.environ.get('HARMONY_DENSE_RECORDS'), 'actual dense records and Chrome required (HARMONY_DENSE_RECORDS)')
class DenseInspectBrowser(LifecycleFixture):
    def setUp(self):
        super().setUp()
        source = Path(os.environ['HARMONY_DENSE_RECORDS']).resolve()
        self.evidence = source / '.workflow/evidence/task-80/direct-readability/browser-copies'
        self.evidence.mkdir(parents=True, exist_ok=True)
        for task in ('80', '104'):
            for directory in ('tickets', 'graphs', 'checkpoints', 'executions'):
                original = source / '.workflow' / directory / (task + '.json')
                target = self.workflow / directory / (task + '.json'); target.parent.mkdir(parents=True, exist_ok=True)
                if original.exists(): shutil.copyfile(original, target)
            shutil.copytree(source / '.workflow/executions' / task, self.workflow / 'executions' / task, dirs_exist_ok=True)
            for original in (source / '.direct-runs').glob(task + '-*'):
                if original.is_file():
                    target = self.runs / original.name; shutil.copyfile(original, target)
                    if target.suffix == '.json':
                        record = reporting.read_object(target)
                        if record and isinstance(record.get('stream_path'), str):
                            stream = Path(record['stream_path'])
                            if stream.parent.resolve() == (source / '.direct-runs').resolve():
                                record['stream_path'] = str(self.runs / stream.name)
                                target.write_text(json.dumps(record))
        # Graph review references are evidence too; retain their provenance in the copied fixture.
        for task in ('80', '104'):
            evidence = source / '.workflow/evidence' / ('task-' + task)
            if evidence.is_dir():
                shutil.copytree(evidence, self.workflow / 'evidence' / evidence.name, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns('browser-copies', 'live'),
                                ignore_dangling_symlinks=True)
        for path, body in (('/api/tour', {'status': 'skipped'}), ('/api/setup', {'dismissed': True})):
            self.assertEqual(self.call('POST', path, body)[0], 200)

    def test_real_dense_desktop_narrow_history_download_and_persistent_back(self):
        downloads = self.tmp / 'downloads'
        steps = []
        for name, width in (('desktop', 1280), ('narrow', 390)):
            steps += [{'viewport': {'width': width, 'height': 900 if width == 1280 else 844}}, {'goto': '#inspect/104'},
                {'waitFor': "document.querySelectorAll('#inspect .workflow-cycle').length >= 18", 'timeout': 30000},
                {'eval': "const opening=document.querySelector('.report-summary').innerText+' '+document.querySelector('.report-objective').innerText; if(opening.trim().split(/\\s+/).length>150) throw Error('opening over150words'); if(/python3|Command failed|\\.workflow\\//.test(opening)) throw Error('raw history in opening'); if(document.querySelectorAll('.report-concerns > ul > li').length>3) throw Error('too many concerns');"},
                {'screenshot': str(self.evidence / (name + '-first.png'))},
                {'click': '.download-logs'},
                {'waitFor': "document.querySelector('.download-feedback').textContent.startsWith('Logs download ready')", 'timeout': 60000},
                {'click': '.download-evidence'},
                {'waitFor': "document.querySelector('.download-feedback').textContent.includes('Review private evidence before sharing')", 'timeout': 60000},
                {'eval': "document.querySelector('.workflow-cycle details').open=true; document.querySelector('.workflow-cycle .execution-supporting').open=true;"},
                {'waitFor': "document.querySelector('.workflow-cycle .execution-supporting[open]')"},
                {'screenshot': str(self.evidence / (name + '-expanded.png'))},
                {'eval': "window.scrollTo(0,document.body.scrollHeight)"},
                {'waitFor': "(()=>{const r=document.getElementById('inspect-back').getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight})()"},
                {'screenshot': str(self.evidence / (name + '-bottom-back.png'))},
                {'click': '#inspect-back'},
                {'waitFor': "document.body.dataset.view==='kanban'"}]
        out = run_browser(self, origin=f'http://127.0.0.1:{self.port}', readOnly=True,
                          downloadDir=str(downloads), steps=steps, timeout=240)
        self.assertEqual(out['errors'], []);self.assertEqual(out['refused'], [])
        summaries = list(downloads.glob('*-logs*.zip')); self.assertGreaterEqual(len(summaries), 1)
        with zipfile.ZipFile(summaries[-1]) as summary:
            self.assertEqual(sorted(summary.namelist()), ['manifest.json', 'summary.json'])
        bundles = list(downloads.glob('*-raw-evidence*.zip')); self.assertGreaterEqual(len(bundles), 1)
        with zipfile.ZipFile(bundles[-1]) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['task_id'], '104')
            self.assertIn('workflow/executions/104.json', archive.namelist())
            self.assertGreater(len(manifest['files']), 150)
            self.assertFalse(any(f['truncated'] for f in manifest['files']))
            stream = next(f for f in manifest['files'] if f['path'].startswith('runs/') and f['path'].endswith('.stream.jsonl'))
            self.assertEqual(len(archive.read(stream['path']).splitlines()), len(Path(stream['source']).read_bytes().splitlines()))
        shutil.copyfile(bundles[-1], self.evidence / 'downloaded-104-logs.zip')
        (self.evidence / 'browser-result.json').write_text(json.dumps(out, indent=2)+'\n')


from test_companion_ui import JSDOM, report_scenario, HIDDEN
import test_companion_ui as ui


@unittest.skipUnless(JSDOM, 'jsdom required for focused report interaction checks')
class ReportInteractions(LifecycleFixture):
    page = ui.CompanionPage.page

    def test_completed_direct_report_keeps_claims_references_capture_and_snapshot_separate(self):
        task, responses = report_scenario('task79')
        card = responses['/api/board']['body']['cards'][0]
        card.update(status='DONE', completion={'kind': 'codex', 'label': 'Completed by Codex'})
        card['board'].update(stage='Done', next_action='Begin obsolete investigation')
        payload = responses[f'/api/inspect/{task}']['body']
        report = payload.get('report', payload)
        report.update(completion=card['completion'], current={'status':'DONE'}, checks=[], reviews=[])
        report['verification'] = {'reported': {'text': '21 tests and independent review passed (reported).'},
            'references': [{'ref':'tests.log','status':'present'}, {'ref':'old.log','status':'missing'},
                           {'ref':'review.md','status':'unreadable'}], 'recorded_validation':[], 'independent_review':None}
        report['records'] = {'checkpoint': {'path':'checkpoint.json', 'data': {'revision':2,
            'updated_at':'2026-11-14T20:00:00Z', 'ticket':{'status':'BACKLOG'}}}}
        self.page(f'#inspect/{task}', responses, [{'wait': 100},
            {'eval': "const s=document.querySelector('.report-summary').textContent; if(!s.includes('Completed by Codex') || !s.includes('No task action remains') || s.includes('Begin obsolete')) throw Error('stale current state');"},
            {'eval': "const refs=document.querySelector('[data-detail-key=referenced-evidence]'); if(!refs || !refs.textContent.includes('availability only') || !refs.textContent.includes('missing') || !refs.textContent.includes('unreadable')) throw Error('reference claims');"},
            {'eval': "const cp=document.querySelector('[data-detail-key=checkpoint]'); if(!cp.textContent.includes('historical status BACKLOG') || !cp.textContent.includes('revision 2') || !cp.textContent.includes('2026-11-14T20:00:00Z') || !cp.textContent.includes('Current canonical status: DONE')) throw Error('snapshot authority');"},
            {'eval': "const prep=document.querySelector('.preparation-details'); if(!prep.textContent.includes('If starting a new managed run') || !prep.textContent.includes('do not change this completed direct task')) throw Error('conditional managed preflight');"},
            {'eval': "if(!document.querySelector('.execution-report').textContent.includes('Captured verification records (0 test results, 0 workflow validations, 0 reviews)')) throw Error('fabricated capture');"}])

    def summary_review(self, historical, current, expected):
        task, responses = report_scenario('task79')
        report = responses[f'/api/inspect/{task}']['body']['report']
        report['reviews'] = historical
        report['verification'] = {'independent_review': current, 'recorded_validation': []}
        self.page(f'#inspect/{task}', responses, [{'wait': 100},
            {'eval': "const summary=document.querySelector('.report-summary').textContent;"
                     + "if(!summary.includes(" + json.dumps(expected) + "))throw Error(summary);"},
            {'eval': "if(!document.querySelector('.execution-history') || !document.querySelector('.download-logs'))throw Error('history or download removed');"}])
        # Summary selection must not promote history into current verification or alter timeline data.
        self.assertEqual(report['reviews'], historical)
        self.assertEqual(report['verification']['independent_review'], current)

    @staticmethod
    def historical_review(verdict, applicability='prior_definition', state='recorded'):
        return {'run_id': 'historical-review', 'verdict': verdict,
                'evidence': {'state': state, 'applicability': applicability}}

    def test_summary_retains_historical_pass_without_current_acceptance(self):
        self.summary_review([self.historical_review('pass')], None,
                            'PASS for an earlier definition; this scope has not been reviewed.')

    def test_summary_uses_latest_historical_verdict_including_fail_and_other_verdicts(self):
        for verdict in ('fail', 'changes_requested'):
            with self.subTest(verdict=verdict):
                self.summary_review([self.historical_review('pass'), self.historical_review(verdict)], None,
                                    verdict.upper() + ' for an earlier definition; this scope has not been reviewed.')

    def test_summary_current_review_takes_precedence_over_history(self):
        for verdict in ('pass', 'fail'):
            with self.subTest(verdict=verdict):
                current = self.historical_review(verdict, applicability='recorded_cycle')
                self.summary_review([self.historical_review('fail'), current, self.historical_review('pass')],
                                    current, 'Recorded independent review: ' + verdict.upper() + '. See cycle evidence')

    def test_summary_without_reviews_reports_no_captured_verdict(self):
        self.summary_review([], None, 'No captured independent review verdict is recorded for this scope.')

    def test_summary_does_not_promote_unverified_or_unknown_scope_history(self):
        for applicability, state in (('prior_definition', 'unverified'), ('scope_time_unverified', 'recorded'),
                                     ('recorded_cycle', 'recorded')):
            with self.subTest(applicability=applicability, state=state):
                self.summary_review([self.historical_review('pass', applicability, state)], None,
                                    'No captured independent review verdict is recorded for this scope.')

    def test_pending_controls_precede_summary_and_resolved_decisions_stay_in_history(self):
        task, responses = report_scenario('pending')
        after = copy.deepcopy(responses['/api/board']['body']['cards'][0])
        after['approvals'][0].update(state='deferred', effective_state='deferred')
        responses[f'/api/tasks/{task}/approval/decide'] = {'body': {'request': after['approvals'][0], 'next_step': 'Deferred; nothing starts.'}}
        shots = self.page(f'#inspect/{task}', responses, [
            {'wait': 100}, {'eval': "if(!(document.querySelector('.current-authorization').compareDocumentPosition(document.querySelector('.report-summary')) & Node.DOCUMENT_POSITION_FOLLOWING)) throw Error('approval buried');"},
            {'respond': f'/api/board/{task}', 'with': {'body': {'card': after}}},
            {'click': '.current-authorization [data-decision="defer"]'}, {'wait': 100}, {'snapshot': 'after'}])
        request = shots['after']['requests'][0]
        self.assertEqual(request['body']['decision'], 'defer')
        self.assertEqual(request['body']['binding'], 'exact-binding')
        self.assertNotIn('Decision needed', shots['after']['visibleReport'])
        self.assertIn('Decision recorded', shots['after']['inspect'])

    def test_current_concerns_are_bounded_and_empty_concerns_omitted(self):
        task, responses = report_scenario('task79')
        self.page(f'#inspect/{task}', responses, [{'wait': 100}, {'eval': "if(document.querySelector('.report-concerns')) throw Error('empty concerns');"}])
        item = responses['/api/board']['body']['cards'][0]
        item['completion'] = None;item['status'] = 'REVIEW';item['board']['stage'] = 'Blocked'
        item['final_review'] = {'state': 'unmet', 'problems': [f'Verification requirement {n} is missing' for n in range(5)],
            'can_offer': False, 'verify_served': False, 'next_action': 'Resolve verification first.'}
        self.page(f'#inspect/{task}', responses, [{'wait': 100},
            {'eval': "if(document.querySelectorAll('.report-concerns > ul > li').length!==3) throw Error('previews not bounded');"},
            {'click': '.report-concerns details > summary'},
            {'eval': "if(!document.querySelector('.report-concerns details').open || !document.querySelector('.report-concerns details').textContent.includes('View all 5 current concerns')) throw Error('full concerns unavailable');"}])

    def test_copy_includes_collapsed_output_without_selection_and_reports_failure(self):
        task, responses = report_scenario('task79')
        steps = [{'wait': 100}, {'click': '.copy-report'}, {'wait': 30}, {'snapshot': 'copy'}]
        shot = self.page(f'#inspect/{task}', responses, steps)['copy']
        self.assertIn('DEEP_BRIEF_DETAIL', shot['setup']['clipboard'])
        self.assertIn(HIDDEN['edit excerpt'], shot['setup']['clipboard'])
        self.assertIn('Report copied', shot['visibleReport'])
        failed = self.page(f'#inspect/{task}', responses, steps, clipboard_fails=True)['copy']
        self.assertIn('Copy failed', failed['visibleReport'])


@unittest.skipUnless(CHROME and os.environ.get('HARMONY_LIVE_COMPANION'), 'running Companion and Chrome required')
class LiveInspectReadability(unittest.TestCase):
    def test_actual_companion_dense_desktop_narrow_download_and_state_preservation(self):
        import urllib.request
        origin=os.environ['HARMONY_LIVE_COMPANION'].rstrip('/')
        root=Path(__file__).resolve().parents[3]
        evidence=root/'.workflow/evidence/task-80/direct-readability/live'
        evidence.mkdir(parents=True,exist_ok=True)
        access = operator_access(origin)
        def get(path):
            request = urllib.request.Request(origin + path)
            if access:
                request.add_unredirected_header('Authorization', 'Bearer ' + access)
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        runtime=json.loads(get('/api/runtime'))
        for relative in ('harmony/execution_report.py','harmony/task-board/server.py','harmony/task-board/store.py','harmony/direct-workflow/run_observability.py','harmony/task-board/static/app.js','harmony/task-board/static/styles.css'):
            self.assertEqual(runtime['files'][relative],hashlib.sha256((root/relative).read_bytes()).hexdigest(),relative)
        paths=[root/'.workflow'/directory/(task+'.json') for task in ('80','104') for directory in ('tickets','graphs','checkpoints','executions')]
        queue=root/'.workflow/execution-queue/queue.json'
        if queue.exists(): paths.append(queue)
        before={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.exists()}
        steps=[]
        for width,name in ((1280,'desktop'),(390,'narrow')):
            steps += [{'viewport':{'width':width,'height':900 if width==1280 else 844}},{'goto':'#inspect/104'},
                {'waitFor':"document.querySelectorAll('.workflow-cycle').length>=18",'timeout':30000},
                {'eval':"(()=>{const opening=document.querySelector('.report-summary').innerText+' '+document.querySelector('.report-objective').innerText;if(opening.trim().split(/\\s+/).length>150)throw Error('opening too long');if(document.documentElement.scrollWidth>innerWidth)throw Error('overflow');})()"},
                {'screenshot':str(evidence/(name+'-104-first.png'))},
                {'eval':"window.scrollTo(0,document.body.scrollHeight)"},
                {'waitFor':"(()=>{const r=document.getElementById('inspect-back').getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight})()"},
                {'screenshot':str(evidence/(name+'-104-bottom-back.png'))},
                {'click':'#inspect-back'},{'waitFor':"document.body.dataset.view==='kanban'"}]
        steps += [{'goto':'#inspect/80'},{'waitFor':"document.querySelector('.report-summary')&&document.getElementById('inspect-body').dataset.execution==='loaded'",'timeout':30000},
            {'eval':"const review=document.querySelector('.report-summary').innerText;if(!review.includes('PASS for an earlier definition')&&!review.includes('Recorded independent review: PASS. See cycle evidence for its scope and verification limits.')) throw Error('80 recorded passing review or scope limits missing');"},
            {'screenshot':str(evidence/'narrow-80-review.png')},
            {'click':'.download-logs'},{'waitFor':"document.querySelector('.download-feedback').textContent.startsWith('Logs download ready')",'timeout':60000}]
        result=run_browser(self,origin=origin,readOnly=True,downloadDir=str(evidence/'downloads'),steps=steps,timeout=240)
        self.assertEqual(result['errors'],[]);self.assertEqual(result['refused'],[])
        # Also validate the complete real104 bundle independently of browser rendering.
        data=get('/api/inspect/104/logs.zip?include_evidence=1')
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest=json.loads(archive.read('manifest.json'));self.assertGreater(len(manifest['files']),150)
            self.assertIn('workflow/executions/104.json',archive.namelist())
            self.assertFalse(any(f['truncated'] for f in manifest['files']))
        (evidence/'downloaded-104-logs.zip').write_bytes(data)
        self.assertEqual(before,{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.exists()})
        (evidence/'runtime-and-readonly-proof.json').write_text(json.dumps({'runtime':runtime['root'],'files':runtime['files'],'state_hashes':before,'browser':result,'104_manifest_files':len(manifest['files']),'104_unavailable':manifest['unavailable']},indent=2)+'\n')

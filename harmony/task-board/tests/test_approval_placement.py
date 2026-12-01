"""Current approval placement and bound decisions: simulated browser responses, then a real Companion in Chrome."""
import json
import os
import unittest
from pathlib import Path

import test_companion_ui as ui
from test_board_observability import BoardFixture
from test_task_lifecycle import LifecycleFixture, graph_ticket

@unittest.skipUnless(ui.JSDOM, 'jsdom required')
class ApprovalPlacement(BoardFixture):
    page = ui.CompanionPage.page

    def scenario(self, action='workflow_complete', continuation=False, state='pending', report=True, returned=False):
        request = dict(id='5-request', action=action, gate_id='release', binding_token='exact-binding',
                       effective_state=state, scope='Bound scope', summary='Review the verified result', evidence=['proof.json'])
        if continuation:
            request['execution_offer'] = dict(continuation=dict(previous_workflow='old', scope='Narrow fix'),
                                             acceptance_criteria=[], roles={})
        if returned:
            request['execution_offer'] = dict(acceptance_criteria=[], roles={}, continuation=dict(
                kind='return_for_corrections', previous_workflow='5-w1', scope='Narrow fix',
                passed_review=dict(node='review-1', run_id='5-w1-review-1-abc')))
        card = dict(id=5, title='Fixture task', details='Short objective.', status='BACKLOG',
                    approvals=[request], board=dict(stage='Next', revision=1))
        responses = ui.payloads([], [card])
        if report:
            responses['/api/inspect/5'] = {'body': {'report': {'task_id': 5, 'objective': 'Short objective.', 'runs': []}}}
        responses['/api/tasks/5/approval/decide'] = {'body': {'next_step': 'Simulated decision recorded.'}}
        return responses

    def test_current_decisions_visible_once_in_both_rendering_paths(self):
        for report in (True, False):
            for action, continuation, heading in [('workflow_complete', False, 'Complete this workflow?'),
                                                  ('task_execute', False, 'Start this execution?'),
                                                  ('task_execute', True, 'Start this bounded continuation?')]:
                with self.subTest(report=report, action=action, continuation=continuation):
                    shots = self.page('#inspect/5', self.scenario(action, continuation, report=report), [{'eval': '''
const p=document.querySelector('.current-authorization');
const objective=document.querySelector('.report-objective');
if (!p || !objective || !(p.compareDocumentPosition(objective) & Node.DOCUMENT_POSITION_FOLLOWING)) throw Error('decision must precede report');
if (document.querySelectorAll('.approval').length !== 1) throw Error('duplicate request');
if ([...p.querySelectorAll('button.decide')].some(b=>b.closest('details'))) throw Error('hidden controls');
if (p.querySelector('details').open) throw Error('details expanded');
'''}, {'snapshot': 'open'}])
                    self.assertIn(heading, shots['open']['inspect'])
                    self.assertEqual(shots['open']['requests'], [])
                    if action == 'workflow_complete':
                        self.assertIn('does not authorize commit, merge, or publication', shots['open']['inspect'])

    def test_a_return_for_corrections_says_what_approving_it_does(self):
        shots = self.page('#inspect/5', self.scenario('task_execute', returned=True), [{'snapshot': 'open'}])
        text = shots['open']['inspect']
        self.assertIn('Return this passed workflow for corrections?', text)
        self.assertIn('The passed review stays on record', text)
        self.assertIn('your final review again', text)
        self.assertIn('Returns 5-w1 for corrections. Its passed review (5-w1-review-1-abc)', text)
        self.assertNotIn('Start this bounded continuation?', text)
        self.assertEqual(shots['open']['requests'], [])

    def test_evidence_feasibility_shows_for_continuation_offers_as_for_first_ones(self):
        evidence = dict(infrastructure=['the validation profile has no jsdom_path'], implementation_tests=[dict(
            criterion='AC2', tests=['Api.test_rejects_stale'], check='tests/test_api.py', proof='source')])
        for kind in ('first', 'continuation', 'returned'):
            with self.subTest(kind=kind):
                responses = self.scenario('task_execute', continuation=kind == 'continuation',
                                          returned=kind == 'returned')
                request = responses['/api/board']['body']['cards'][0]['approvals'][0]
                request.setdefault('execution_offer', dict(acceptance_criteria=[], roles={}))['validation'] = dict(
                    commands=[], scope=dict(summary='Broad'), evidence=evidence)
                text = self.page('#inspect/5', responses, [{'snapshot': 'open'}])['open']['inspect']
                self.assertEqual(text.count('Missing verification infrastructure: the validation profile has no '
                                            'jsdom_path'), 1, text)
                self.assertEqual(text.count('Proof the implementation must create for AC2: Api.test_rejects_stale '
                                            '(tests/test_api.py); it must exist and pass before completion.'), 1, text)

    def test_simulated_decisions_keep_exact_binding(self):
        for action in ('workflow_complete', 'task_execute'):
            for decision in ('approve', 'defer', 'request_changes'):
                steps = [{'click': f'.current-authorization [data-decision="{decision}"]'}]
                if decision == 'request_changes':
                    steps += [{'type': '.approval-note', 'text': 'Fix the evidence'}, {'click': '.submit-changes'}]
                shots = self.page('#inspect/5', self.scenario(action), steps + [{'snapshot': 'sent'}])
                body = dict(request_id='5-request', action=action, gate_id='release', binding='exact-binding', decision=decision)
                if decision == 'request_changes': body['note'] = 'Fix the evidence'
                self.assertEqual(shots['sent']['requests'], [{'path': '/api/tasks/5/approval/decide', 'method': 'POST', 'body': body}])
                self.assertEqual(shots['sent']['approvalResult']['role'], 'status')

    def test_stale_requests_have_history_but_no_controls(self):
        shot = self.page('#inspect/5', self.scenario(state='stale'), [{'snapshot': 'open'}])['open']
        self.assertEqual(shot['approvals'][0]['buttons'], [])
        self.assertIn('cannot be decided', shot['inspect'])

    def test_refresh_preserves_approval_keyboard_focus(self):
        self.page('#inspect/5', self.scenario(), [
            {'eval': "document.querySelector('[data-decision=approve]').focus(); window.__app.loadInspect()"},
            {'eval': "if(document.activeElement.dataset.decision !== 'approve') throw Error('focus lost')"}])

    def test_server_rejects_stale_binding_without_success_message(self):
        responses = self.scenario()
        responses['/api/tasks/5/approval/decide'] = {'status': 409, 'body': {'error': 'Binding is stale; reissue request'}}
        shot = self.page('#inspect/5', responses, [{'click': '[data-decision="approve"]'}, {'snapshot': 'rejected'}])['rejected']
        self.assertEqual(shot['approvalResult']['role'], 'alert')
        self.assertIn('Not decided', shot['approvalResult']['text'])

    def test_a_repeated_decision_already_recorded_reads_as_that_decision_not_not_decided(self):
        responses = self.scenario()
        responses['/api/tasks/5/approval/decide'] = {'body': {
            'already_recorded': True, 'next_step': 'This decision was already recorded; nothing new was written or started.'}}
        shot = self.page('#inspect/5', responses, [{'click': '[data-decision="approve"]'}, {'snapshot': 'replayed'}])['replayed']
        self.assertEqual(shot['approvalResult']['role'], 'status')
        self.assertIn('Approved (already recorded)', shot['approvalResult']['text'])
        self.assertNotIn('Not decided', shot['approvalResult']['text'])

    def review_card(self, approval='pending', action='workflow_complete', stage='Blocked', **fields):
        responses = self.scenario(action, state=approval if approval == 'stale' else 'pending')
        card = responses['/api/board']['body']['cards'][0]
        card['board']['stage'] = stage
        card['meta'] = dict(approval=approval, approval_action=action,
                            next_action=dict(value='Fallback', source='approval_request'))
        card.update(fields)
        if approval not in ('pending', 'stale'):
            card['approvals'] = []
        return responses

    def test_review_button_is_a_real_named_button_that_opens_the_decision(self):
        shots = self.page('#kanban', self.review_card(), [{'eval': '''
const b=document.querySelector('.review-approval');
if (b.hidden || b.tagName !== 'BUTTON' || b.textContent !== 'Review') throw Error('wrong control: ' + b.outerHTML);
if (b.getAttribute('aria-label') !== 'Review the pending workflow complete approval of task #5') throw Error(b.getAttribute('aria-label'));
if (document.body.textContent.includes('Review & approve')) throw Error('old label');
if (!document.querySelector('.next-action').textContent.includes('select Review')) throw Error('next action');
b.click();
'''}, {'eval': "new Promise((done) => setTimeout(done, 300))"}, {'eval': '''
if (location.hash !== '#inspect/5/decision') throw Error(location.hash);
if (document.activeElement !== document.querySelector('.current-authorization')) throw Error('decision not focused');
if ([...document.querySelectorAll('.current-authorization button.decide')].map(b=>b.textContent).join() !== 'Approve,Request changes,Defer') throw Error('controls');
'''}, {'snapshot': 'open'}])
        self.assertEqual(shots['open']['requests'], [])

    def test_review_button_only_for_a_current_decision(self):
        cases = [('deferred', 'workflow_complete', 'Blocked', False), ('changes_requested', 'workflow_complete', 'Blocked', False),
                 ('stale', 'workflow_complete', 'Blocked', False), (None, 'workflow_complete', 'Done', False),
                 ('pending', 'workflow_complete', 'Next', True), ('pending', 'task_execute', 'Next', False),
                 ('pending', 'task_execute', 'Blocked', False), ('pending', 'commit', 'Blocked', True)]
        for approval, action, stage, shown in cases:
            with self.subTest(approval=approval, action=action, stage=stage):
                self.page('#kanban', self.review_card(approval, action, stage), [{'eval': f'''
if (!!document.querySelector('.review-approval:not([hidden])') !== {'true' if shown else 'false'}) throw Error('review shown wrongly');
if ({'true' if action == 'task_execute' and approval == 'pending' else 'false'} && !document.querySelector('.lane [data-request="5-request"] [data-decision="approve"]')) throw Error('managed decision missing from unqueued card');
'''}])

    def test_unofferable_review_has_no_decision_controls(self):
        review = dict(state='unmet', problems=['first thing', 'second thing'], can_offer=False, gate='Not ready',
                      next_action='Before final review: first thing; second thing.')
        shot = self.page('#inspect/5', self.review_card(None, final_review=review), [{'eval': '''
const p=document.querySelector('.current-authorization');
if (p?.querySelector('button') || document.querySelector('[data-decision]')) throw Error('unexpected decision control');
'''}, {'snapshot': 'open'}])['open']
        self.assertEqual(shot['requests'], [])

    def test_offering_again_is_explicit_and_only_requests(self):
        review = dict(state='deferred', problems=[], can_offer=True, gate='Final review deferred',
                      next_action='Final review deferred. Offer the review again from Inspect when ready.')
        responses = self.review_card('deferred', final_review=review)
        responses['/api/tasks/5/approval/final-review'] = {'body': {'created': True}}
        shots = self.page('#inspect/5', responses, [{'snapshot': 'before'}, {'click': '.offer-review'}, {'snapshot': 'sent'}])
        self.assertEqual(shots['before']['requests'], [])
        self.assertEqual(shots['sent']['requests'], [{'path': '/api/tasks/5/approval/final-review', 'method': 'POST', 'body': {}}])


@unittest.skipUnless(ui.CHROME, 'headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)')
class ReviewButtonRendered(LifecycleFixture):
    """The whole path in Chrome against this Companion's real server and store, on simulated workflows."""

    CARD = 'article:has([data-inspect="{}"])'

    def awaiting(self, task_id: int) -> None:
        self.write(graph_ticket(task_id, release_required=True, authorization={'granted': True}))
        self.run_graph(task_id, finish_release=False)
        status, result = self.call("POST", f"/api/tasks/{task_id}/approval/request", {"action": "workflow_complete", "summary": "Explicit isolated human acceptance fixture"})
        self.assertIn(status, (200, 201), result)

    def browser(self, steps: list) -> dict:
        workflow = Path(__file__).parents[3] / '.workflow'
        evidence = os.environ.get('HARMONY_BROWSER_EVIDENCE') or (
            str(workflow / 'browser-evidence' / 'final-review') if workflow.is_dir() else None)
        steps = [dict(s, screenshot=str(Path(evidence) / s['screenshot'])) if 'screenshot' in s else s
                 for s in steps if 'screenshot' not in s or evidence]
        out = ui.run_browser(self, origin=f'http://127.0.0.1:{self.port}', steps=steps, static={}, responses={})
        self.assertEqual(out['errors'], [])
        return out['snapshots']

    def assert_fits(self, shot: dict, name: str) -> None:
        self.assertTrue(shot['found'], name)
        self.assertLessEqual(shot['pageScrollWidth'], shot['viewport']['width'], name)
        self.assertEqual(shot['overflowing'], [], name)

    def test_inspect_opens_with_its_decision_and_keeps_a_note_at_desktop_and_narrow(self):
        self.awaiting(5)
        self.assertEqual(self.call('POST', '/api/tour', {'status': 'skipped'})[0], 200)
        self.assertEqual(self.call('POST', '/api/setup', {'dismissed': True})[0], 200)
        sizes = {'desktop': {'width': 1280, 'height': 800}, 'narrow': {'width': 390, 'height': 844}}
        note = "document.querySelector('#inspect-body .approval-note')"
        for label, size in sizes.items():
            shots = self.browser([
                {'viewport': size}, {'goto': '#inspect/5'},
                {'waitFor': "!!document.querySelector('.current-authorization [data-decision=request_changes]')",
                 'timeout': 15000},
                {'layout': 'decision', 'within': 'body'}, {'screenshot': f'inspect-{label}-decision.png'},
                {'click': '.current-authorization [data-decision="request_changes"]'},
                {'waitFor': f'!!{note}'}, {'eval': f'{note}.focus()'}, {'type': 'Keep this note'},
                {'eval': f'window.__note = {note}'},
                # Whatever is still loading lands while the note is being typed; it never replaces the field.
                {'waitFor': "!!document.querySelector('#inspect-body .execution-report')", 'timeout': 15000},
                {'eval': 'window.__t = performance.now()'}, {'waitFor': 'performance.now() - window.__t > 3500'},
                {'eval': "(() => { const n = window.__note; if (!n.isConnected || document.activeElement !== n"
                         " || n.value !== 'Keep this note') throw Error('note discarded'); })()"},
                {'layout': 'typing', 'within': 'body'}, {'screenshot': f'inspect-{label}-typing.png'},
            ])
            for name in ('decision', 'typing'):
                self.assert_fits(shots[name], f'{label} {name}')
            self.assertIn('Complete this workflow?', shots['decision']['text'])
            self.assertEqual(self.ticket(5)['approval_requests'][-1]['state'], 'pending')  # nothing was decided

    def test_review_and_each_decision_end_to_end_at_desktop_and_narrow(self):
        ids = {'desktop': (5, 6, 7), 'narrow': (8, 9, 10)}
        sizes = {'desktop': {'width': 1280, 'height': 800}, 'narrow': {'width': 390, 'height': 844}}
        for label, (approve, defer, changes) in ids.items():
            for task_id in (approve, defer, changes):
                self.awaiting(task_id)
            review = lambda task_id: self.CARD.format(task_id) + ' .review-approval'  # noqa: E731
            decision = "document.activeElement?.id === 'decision-{}' && !!document.querySelector('.current-authorization [data-decision=approve]')"
            board = {'goto': '#kanban'}
            # A first-run dialog would make the board inert; this Companion has already been opened before.
            self.assertEqual(self.call('POST', '/api/tour', {'status': 'skipped'})[0], 200)
            self.assertEqual(self.call('POST', '/api/setup', {'dismissed': True})[0], 200)
            shots = self.browser([
                {'viewport': sizes[label]}, board,
                {'waitFor': f"!!document.querySelector('{review(approve)}:not([hidden])')", 'timeout': 15000},
                {'layout': 'board', 'within': 'body'},
                {'screenshot': f'{label}-board.png'},
                {'eval': f'''(() => {{ const b = document.querySelector('{review(approve)}');
                    if (b.textContent !== 'Review') throw Error(b.textContent);
                    const r = b.getBoundingClientRect(); if (r.width < 30 || r.height < 20) throw Error('too small');
                    const style = getComputedStyle(b);
                    if (style.backgroundColor === getComputedStyle(b.parentElement.querySelector('.inspect')).backgroundColor) throw Error('not distinct');
                    b.focus(); if (document.activeElement !== b) throw Error('no focus'); }})()'''},
                {'key': 'Enter'}, {'waitFor': decision.format(approve), 'timeout': 15000},
                {'layout': 'decision', 'within': '.current-authorization'}, {'screenshot': f'{label}-decision.png'},
                {'click': '.current-authorization [data-decision="approve"]'},
                {'waitFor': "!!document.querySelector('.approval-result')", 'timeout': 15000},
                {'layout': 'approved', 'within': 'body'},
                {'eval': "location.hash = '#kanban'"},
                # Wait for the board to reflect the decision. Other cards from the previous
                # render can already be visible while the fresh board is still loading.
                {'waitFor': f"!!document.querySelector('.lane[data-stage=Done] {self.CARD.format(approve)}') && !!document.querySelector('{review(defer)}:not([hidden])')", 'timeout': 15000},
                {'click': review(defer)}, {'waitFor': decision.format(defer), 'timeout': 15000},
                {'click': '.current-authorization [data-decision="defer"]'},
                {'waitFor': "!!document.querySelector('.approval-result')", 'timeout': 15000},
                {'eval': "location.hash = '#kanban'"},
                {'waitFor': f"document.querySelector('{review(defer)}')?.hidden === true && !!document.querySelector('{review(changes)}:not([hidden])')", 'timeout': 15000},
                {'eval': f"document.querySelector('{review(changes)}').focus()"},
                {'key': 'Space'}, {'waitFor': decision.format(changes), 'timeout': 15000},
                {'click': '.current-authorization [data-decision="request_changes"]'},
                {'waitFor': "!!document.querySelector('.approval-note')"},
                {'eval': "document.querySelector('.approval-note').focus()"}, {'type': 'Add proof'},
                {'click': '.submit-changes'},
                {'waitFor': "!!document.querySelector('.approval-result')", 'timeout': 15000},
                {'eval': "location.hash = '#kanban'"},
                {'waitFor': f"document.querySelector('{review(changes)}')?.hidden === true && document.querySelector('{review(defer)}')?.hidden === true", 'timeout': 15000},
                {'screenshot': f'{label}-after.png'}, {'layout': 'after', 'within': 'body'},
            ])
            for name in ('board', 'decision', 'approved', 'after'):
                self.assert_fits(shots[name], f'{label} {name}')
            self.assertIn('Complete this workflow?', shots['decision']['text'])
            for state, task_id in (('DONE', approve),):
                self.assertEqual(self.ticket(task_id)['status'], state)
            self.assertEqual(self.ticket(defer)['approval_requests'][-1]['state'], 'deferred')
            self.assertEqual(self.ticket(changes)['approval_requests'][-1]['state'], 'changes_requested')
            self.assertEqual(self.ticket(changes)['approval_requests'][-1]['decision']['note'], 'Add proof')
            for task_id in (approve, defer, changes):
                doc = self.ticket(task_id)
                self.assertEqual(len(doc['approval_requests']), 1, task_id)
                for flag in ('commit_granted', 'merge_granted', 'publish_granted'):
                    self.assertNotIn(flag, doc['authorization'])
            self.assertNotIn('release_granted', self.ticket(defer)['authorization'])
            self.assertNotIn('release_granted', self.ticket(changes)['authorization'])
            self.assertEqual(list((self.workflow / 'executions').glob('*.json')), [])  # lock files are inert


@unittest.skipUnless(ui.JSDOM, 'jsdom required')
class DirectCommitDiscoverability(BoardFixture):
    page = ui.CompanionPage.page

    def scenario(self, approved=False):
        response = ui.payloads([], [ui.card(5, 'Blocked', 'READY')])
        card = response['/api/board']['body']['cards'][0]
        state = 'approved' if approved else 'pending'
        card['approvals'] = [dict(id='5-commit-1', action='commit', gate_id='commit',
            binding_token='fixture-binding', effective_state=state, state=state,
            content_ref='local-commit-review:'+'a'*64, scope='One local commit only',
            summary='Review current UI changes', evidence=[],
            decision=dict(by='fixture',at='2026-11-08T00:00:00Z',decision='approve') if approved else None)]
        card['meta'] = dict(approval=None if approved else 'pending', approval_action='commit',
            next_action=dict(value='Review current changes',source='approval_request'))
        response['/api/inspect/5'] = dict(body=dict(report=dict(task_id=5,runs=[])))
        response['/api/tasks/5/approval/5-commit-1/review'] = dict(body=dict(current=True,problems=[],
            handoff='Read the decision through MCP; no automatic wake.',review=dict(
            summary='A long review',branch='fixture',base_commit='0'*40,message='Fixture commit',
            files=[dict(path='demo.txt')],diff='+new content',verification=['Focused proof'],limitations=['No providers'])))
        return response

    def test_approve_control_precedes_long_review_content(self):
        shots=self.page('#inspect/5',self.scenario(),[{'eval': '''
const item=document.querySelector('.approval[data-action=commit]');
const button=item.querySelector('[data-decision=approve]'), review=item.querySelector('.local-commit-review');
if(button.textContent!=='Approve local commit' || button.disabled) throw Error('missing enabled local approval');
if(!(button.compareDocumentPosition(review)&Node.DOCUMENT_POSITION_FOLLOWING)) throw Error('approval buried after long review');
'''},{'snapshot':'shown'}])
        self.assertEqual(shots['shown']['requests'],[])

    def test_recorded_commit_decision_stays_accessible_without_false_approve(self):
        shots=self.page('#kanban',self.scenario(True),[{'eval': '''
const b=document.querySelector('[data-id="5"] .review-approval');
if(b.hidden||b.textContent!=='View commit decision') throw Error('recorded decision inaccessible');b.click();
'''},{'eval': '''
const panel=document.querySelector('.current-authorization');
if(!panel||!panel.textContent.includes('Decision recorded')||panel.querySelector('[data-decision=approve]')) throw Error('incorrect decided state');
'''},{'snapshot':'recorded'}])
        self.assertEqual(shots['recorded']['requests'],[])

    def test_kanban_reads_each_tick_without_overlapping_slow_reads(self):
        data=ui.payloads([], [ui.card(5,'In Progress','IMPLEMENTING')])
        updated=ui.payloads([], [ui.card(5,'Blocked','READY')])['/api/board']['body']
        shots=self.page('#kanban',data,[{'eval': '''
window.before=document.querySelector('[data-id="5"]').dataset.stage;
const original=fetch; window.boardCount=0; window.releaseBoard=null;
window.fetch=(path,options)=>path==='/api/board' ? (boardCount++,new Promise(resolve=>{releaseBoard=resolve;})) : original(path,options);
'''},{'eval':'void __tick(3000)'},{'eval':'void __tick(3000)'},{'eval': '''
if(boardCount!==1) throw Error('missing 3s refresh or overlapping board requests');
'''},{'eval':'releaseBoard({ok:true,json:async()=>('+json.dumps(updated)+')})'},
            {'eval': '''if(document.querySelector('[data-id="5"]').dataset.stage!=='Blocked') throw Error('new stage not rendered');'''},
            {'eval':'void __tick(3000)'},{'eval': '''if(boardCount!==2) throw Error('next 3s refresh missing');'''},
            {'eval':'releaseBoard({ok:true,json:async()=>('+json.dumps(updated)+')})'}, {'snapshot':'updated'}],fake_timers=True)
        self.assertEqual(shots['updated']['requests'],[])

"""Single on-card consent, with real services and simulated dispatch only."""
from unittest import skipUnless

from test_preparation_journey import Journey, brief_ticket, CRITERIA
import test_companion_ui as ui


class KanbanIntake(Journey):
    def setUp(self):
        super().setUp()
        self.write(brief_ticket(board={'stage': 'Blocked', 'revision': 1}))
        prepared = self.call('POST', '/api/tasks/5/definition/prepare',
                             {'expected_revision': self.revision()})[1]
        self.proposal = prepared['proposal']['id']

    def review(self, proposal=True):
        return self.call('POST', '/api/tasks/5/managed-review/preview', {
            'expected_revision': self.revision(),
            **({'proposal_id': self.proposal} if proposal else {})})

    def approve_review(self, shown):
        return self.call('POST', '/api/tasks/5/managed-review/approve', {
            k: shown[k] for k in ('expected_revision', 'proposal_id', 'review_token')})

    def test_one_approval_saves_definition_unblocks_and_dispatches_once(self):
        before = self.ticket(5)
        status, shown = self.review()
        self.assertEqual(status, 200, shown)
        self.assertEqual(self.ticket(5), before)
        self.assertFalse(shown['grants_execution'])
        self.assertEqual(shown['offer']['acceptance_criteria'], CRITERIA)
        self.inert()
        status, started = self.approve_review(shown)
        self.assertEqual((status, started['outcome']), (200, 'dispatched'), started)
        saved = self.ticket(5)
        self.assertTrue(saved['definition_provenance']['reviewed'])
        self.assertEqual(saved['acceptance_criteria'], CRITERIA)
        self.assertEqual(saved['board']['stage'], 'In Progress')
        self.assertEqual(len(self.dispatched), 1)
        self.assertEqual(len(saved['approval_requests']), 1)
        self.assertEqual(saved['approval_requests'][0]['decision']['decision'], 'approve')
        status, replay = self.approve_review(shown)
        self.assertEqual(status, 200)
        self.assertTrue(replay['replayed'])
        self.assertEqual(len(self.dispatched), 1)

    def test_queue_confirmation_binds_action_and_replays_once(self):
        initial = self.ticket(5)
        terms = {'expected_revision': self.revision(), 'proposal_id': self.proposal, 'intent': 'queue'}
        status, preview = self.call('POST', '/api/tasks/5/managed-review/preview', terms)
        self.assertEqual(status, 200, preview)
        self.assertEqual(self.ticket(5), initial)
        self.inert()
        terms['review_token'] = preview['review_token']
        route = '/api/tasks/5/managed-review/approve'
        self.assertEqual(self.call('POST', route, {**terms, 'intent': 'start'})[0], 409)
        for _ in range(2):
            status, result = self.call('POST', route, terms)
            self.assertEqual(status, 200, result)
            self.assertTrue(result['queued'])
            self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.ticket(5)['approval_requests']), 1)

    def test_chrome_discard_then_confirm_queue(self):
        self.call('POST', '/api/tasks/5/definition/save', {
            'expected_revision': self.revision(), 'proposal_id': self.proposal, 'move_to_todo': True})
        self.call('POST', '/api/setup', {'dismissed': True})
        self.call('POST', '/api/tour', {'status': 'skipped'})
        before = self.ticket(5)
        selector = '.lane [data-id="5"]'
        steps = [{'goto': '#kanban'}]
        for action in ('start', 'queue'):
            button = selector + ' .' + action
            steps.extend([{'waitFor': f"document.querySelector('{button}')?.getClientRects().length"},
                          {'click': button}, {'waitFor': f"document.querySelector('dialog[open] .primary')?.textContent === 'Approve & {action}'"},
                          {'click': 'dialog[open] .ghost'}, {'waitFor': "!document.querySelector('.execution-confirmation')"}])
        origin = f'http://127.0.0.1:{self.port}'
        ui.run_browser(self, origin=origin, steps=steps)
        self.assertEqual(self.ticket(5), before)
        self.inert()
        ui.run_browser(self, origin=origin, steps=[
            {'goto': '#kanban'}, {'waitFor': f"document.querySelector('{selector} .queue')?.getClientRects().length"},
            {'click': selector + ' .queue'}, {'waitFor': "document.querySelector('dialog[open] .primary')?.textContent === 'Approve & queue'"},
            {'click': 'dialog[open] .primary'}, {'waitFor': "!document.querySelector('.execution-confirmation')"}])
        self.assertEqual(len(self.launches), 1)

    def test_already_saved_definition_in_blocked_needs_only_run_approval(self):
        self.call('POST', '/api/tasks/5/definition/save',
                  {'expected_revision': self.revision(), 'proposal_id': self.proposal})
        self.assertEqual(self.ticket(5)['board']['stage'], 'Blocked')
        report = self.call('GET', '/api/tasks/5/readiness')[1]['readiness']
        self.assertFalse(report['ready'])
        status, shown = self.review(False)
        self.assertEqual(status, 200, shown)
        status, result = self.approve_review(shown)
        self.assertEqual((status, result['outcome']), (200, 'dispatched'), result)

    def test_changed_terms_or_bad_token_cannot_save_or_authorize(self):
        shown = self.review()[1]
        before = self.ticket(5)
        wrong = {**shown, 'review_token': 'not-the-review-token'}
        self.assertEqual(self.approve_review(wrong)[0], 409)
        self.assertEqual(self.ticket(5), before)
        self.httpd._execution_config['correction_ceiling'] += 1
        self.httpd._execution_config['ceiling_explicit'] = True
        self.assertEqual(self.approve_review(shown)[0], 409)
        self.assertEqual(self.ticket(5), before)
        self.inert()

    def test_real_blocker_and_stale_card_remain_guarded(self):
        shown = self.review()[1]
        doc = self.ticket(5)
        doc['board']['revision'] += 1
        self.write(doc)
        self.assertEqual(self.approve_review(shown)[0], 409)
        doc['blocker'] = {'reason': 'Database unavailable', 'human_action': 'Restore local snapshot'}
        self.write(doc)
        before = self.ticket(5)
        self.assertEqual(self.review()[0], 409)
        self.assertEqual(self.ticket(5), before)
        self.inert()

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_saved_request_only_offer_requires_explicit_confirmation(self):
        self.call('POST', '/api/tasks/5/definition/save', {
            'expected_revision': self.revision(), 'proposal_id': self.proposal, 'move_to_todo': True})
        self.offer()
        board = self.call('GET', '/api/board')[1]
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/tasks/5/managed-review/preview'] = {'body': self.review(False)[1]}
        shot = ui.CompanionPage.page(self, '#kanban', responses, [
            {'eval': "if(document.querySelector('.lane .decide'))throw Error('standalone decision')"},
            {'click': '.lane .card[data-id="5"] button.queue'}, {'snapshot': 'shown'}])['shown']
        self.assertEqual([r['path'] for r in shot['requests']], ['/api/tasks/5/managed-review/preview'])
        self.inert()

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_existing_execution_offer_can_be_approved_on_kanban(self):
        self.call('POST', '/api/tasks/5/definition/save', {
            'expected_revision': self.revision(), 'proposal_id': self.proposal, 'move_to_todo': True})
        offered = self.start()[1]
        request = offered['approval_request']
        board = self.call('GET', '/api/board')[1]
        decided = self.decide(request)[1]
        after = self.call('GET', '/api/board')[1]
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/tasks/5/approval/decide:POST'] = {'body': decided}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'respond': '/api/board', 'with': {'body': after}},
            {'click': '#lanes .card[data-id="5"] .approval [data-decision="approve"]'}, {'snapshot': 'approved'}])
        self.assertEqual(shots['approved']['hash'], '#kanban')
        self.assertEqual(len(shots['approved']['requests']), 1)
        self.assertEqual(shots['approved']['requests'][0]['body']['binding'], request['binding_token'])

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_card_review_then_one_approval_without_inspect_or_manual_lane_move(self):
        self.call('POST', '/api/tasks/5/definition/save', {
            'expected_revision': self.revision(), 'proposal_id': self.proposal})
        board = self.call('GET', '/api/board')[1]
        next(c for c in board['cards'] if c['id'] == 5)['project_path'] = str(self.repo)
        shown = self.review(False)[1]
        started = self.approve_review(shown)[1]
        after = self.call('GET', '/api/board')[1]
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/projects'] = {'body': {'revision': 1, 'projects': [
            {'path': str(self.repo), 'name': 'repo', 'mode': 'managed', 'paused': False, 'chosen': True}]}}
        responses['/api/tasks/5/managed-review/preview:POST'] = {'body': shown}
        responses['/api/tasks/5/managed-review/approve:POST'] = {'body': started}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'eval': "if(!document.querySelector('#lanes .card[data-id=\"5\"]'))throw Error('approval task absent from board');if(!document.getElementById('exec-queue').hidden)throw Error('nonmember shown in the queue')"},
            {'eval': "if(document.querySelector('.kanban-review-task'))throw Error('extra review step remains')"}, {'snapshot': 'review'},
            {'click': '.lane .card[data-id="5"] .start'},
            {'respond': '/api/board', 'with': {'body': after}},
            {'click': 'dialog[open] .primary'}, {'snapshot': 'started'},
            {'eval': "if(document.querySelector('#lanes .card[data-id=\"5\"] .kanban-managed-review'))throw Error('started task left in approvals');if(!document.querySelector('#lanes .lane[data-stage=\"In Progress\"] .card[data-id=\"5\"]'))throw Error('started task absent from board')"}])
        self.assertEqual(shots['review']['hash'], '#kanban')
        reqs = shots['started']['requests']
        self.assertEqual([r['path'] for r in reqs], [
            '/api/tasks/5/managed-review/preview', '/api/tasks/5/managed-review/approve'])
        self.assertEqual(reqs[1]['body']['review_token'], shown['review_token'])

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_real_blocker_stays_on_board_and_card_review_follows_project_filter(self):
        import copy
        self.call('POST', '/api/tasks/5/definition/save', {
            'expected_revision': self.revision(), 'proposal_id': self.proposal})
        board = self.call('GET', '/api/board')[1]
        task = next(c for c in board['cards'] if c['id'] == 5)
        task['project_path'] = str(self.repo)
        blocked = copy.deepcopy(task)
        blocked.update(id=7, title='Restore database', blocker_reason='Database unavailable')
        other = copy.deepcopy(task)
        other.update(id=8, title='Other project', project_path='/other/repo')
        board['cards'] = [task, blocked, other]
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/projects'] = {'body': {'revision': 1, 'projects': [
            {'path': str(self.repo), 'name': 'repo', 'mode': 'managed', 'paused': False, 'chosen': True},
            {'path': '/other/repo', 'name': 'other', 'mode': 'managed', 'paused': False, 'chosen': True}]}}
        ui.CompanionPage.page(self, '#kanban', responses, [
            {'eval': "if(!document.querySelector('#lanes .card[data-id=\"7\"]'))throw Error('real blocker removed');if(document.querySelector('#lanes .card[data-id=\"7\"] .kanban-managed-review'))throw Error('real blocker promoted')"},
            {'select': '#task-project', 'value': str(self.repo)},
            {'eval': "if(document.querySelector('#lanes .card[data-id=\"8\"]'))throw Error('other project visible');if(!document.querySelector('#lanes .card[data-id=\"5\"] .start:not([hidden])'))throw Error('selected Start missing')"}])

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_unreviewed_definition_stays_in_todo_without_run_preview(self):
        self.call('PATCH', '/api/tasks/5', {'expected_revision': self.revision(), 'stage': 'Next'})
        board = self.call('GET', '/api/board')[1]
        task = next(c for c in board['cards'] if c['id'] == 5)
        task['project_path'] = str(self.repo)
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/projects'] = {'body': {'revision': 1, 'projects': [
            {'path': str(self.repo), 'name': 'repo', 'mode': 'managed', 'paused': True, 'chosen': True}]}}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'eval': "if(!document.querySelector('#lanes .lane[data-stage=\"Next\"] .card[data-id=\"5\"]'))throw Error('draft absent from To Do');if(document.querySelector('#lanes .card[data-id=\"5\"] .kanban-managed-review'))throw Error('draft promoted to execution');const a=document.querySelector('.card[data-id=\"5\"] .inspect');if(a.textContent!=='Inspect'||!a.href.endsWith('/prepare'))throw Error('definition review link missing')"},
            {'snapshot': 'draft'}])
        self.assertEqual(shots['draft']['requests'], [])
        self.inert()

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_start_draft_then_one_approval_saves_and_dispatches(self):
        self.call('PATCH', '/api/tasks/5', {'expected_revision': self.revision(), 'stage': 'Next'})
        board = self.call('GET', '/api/board')[1]
        next(c for c in board['cards'] if c['id'] == 5)['project_path'] = str(self.repo)
        before = self.ticket(5)
        shown = self.review()[1]
        self.assertEqual(self.ticket(5), before)
        self.inert()
        started = self.approve_review(shown)[1]
        self.assertEqual(started['outcome'], 'dispatched', started)
        after = self.call('GET', '/api/board')[1]
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/projects'] = {'body': {'revision': 1, 'projects': [
            {'path': str(self.repo), 'name': 'repo', 'mode': 'managed', 'paused': True, 'chosen': True}]}}
        responses['/api/tasks/5/managed-review/preview:POST'] = {'body': shown}
        responses['/api/tasks/5/managed-review/approve:POST'] = {'body': started}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'snapshot': 'draft'},
            {'click': '.card[data-id="5"] .start'},
            {'eval': "const review=document.querySelector('dialog[open]');if(!review?.querySelector('.primary'))throw Error('combined approval missing');if(!review.textContent.includes('Acceptance criteria'))throw Error('definition missing');if(location.hash!=='#kanban')throw Error('separate prepare step')"},
            {'snapshot': 'review'},
            {'respond': '/api/board', 'with': {'body': after}},
            {'click': 'dialog[open] .primary'}, {'snapshot': 'started'}])
        self.assertEqual(shots['draft']['requests'], [])
        self.assertEqual([r['path'] for r in shots['review']['requests']],
                         ['/api/tasks/5/managed-review/preview'])
        reqs = shots['started']['requests']
        self.assertEqual([r['path'] for r in reqs], [
            '/api/tasks/5/managed-review/preview', '/api/tasks/5/managed-review/approve'])
        self.assertEqual(reqs[0]['body']['proposal_id'], self.proposal)
        self.assertEqual(reqs[1]['body']['review_token'], shown['review_token'])
        self.assertTrue(self.ticket(5)['definition_provenance']['reviewed'])
        self.assertEqual(len(self.dispatched), 1)

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_failed_draft_preview_can_return_to_todo_without_save_or_launch(self):
        self.call('PATCH', '/api/tasks/5', {'expected_revision': self.revision(), 'stage': 'Next'})
        board = self.call('GET', '/api/board')[1]
        next(c for c in board['cards'] if c['id'] == 5)['project_path'] = str(self.repo)
        responses = ui.payloads([], [])
        responses['/api/board'] = {'body': board}
        responses['/api/projects'] = {'body': {'revision': 1, 'projects': [
            {'path': str(self.repo), 'name': 'repo', 'mode': 'managed', 'paused': True, 'chosen': True}]}}
        responses['/api/tasks/5/managed-review/preview:POST'] = {
            'status': 409, 'body': {'error': 'Required disposable fixture missing'}}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'click': '.card[data-id="5"] .start'},
            {'eval': "if(document.querySelector('.execution-confirmation .primary'))throw Error('invalid offer approvable');if(location.hash!=='#inspect/5/prepare')throw Error('missing Prepare handoff')"},
            {'snapshot': 'back'}])
        self.assertEqual([r['path'] for r in shots['back']['requests']],
                         ['/api/tasks/5/managed-review/preview'])
        self.inert()

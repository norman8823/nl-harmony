"""Replay #238 through the served queue row; providers remain simulated."""
from test_task_kickoff import KickoffFixture, todo_ticket
import test_companion_ui as ui
from harmony import task_queue


class QueueReviewApproval(KickoffFixture):
    def queue(self):
        return self.call('GET', '/api/queue')[1]['queue']

    def review(self):
        return self.call('POST', '/api/tasks/5/managed-review/preview', {
            'expected_revision': self.ticket(5)['board']['revision'], 'intent': 'queue_review'})

    def decide(self, request):
        return self.call('POST', '/api/tasks/5/approval/decide', {
            'request_id': request['id'], 'action': request['action'], 'gate_id': request['gate_id'],
            'binding': request['binding_token'], 'decision': 'approve'})

    def stop(self):
        settings = self.call('GET', '/api/projects')[1]
        status, result = self.call('POST', '/api/projects', {'path': str(self.repo), 'mode': 'managed',
            'paused': True, 'expected_revision': settings['revision']})
        self.assertEqual(status, 200, result)

    def prepare_incident(self):
        self.write(todo_ticket(granted=False))
        self.stop()  # prepare a scoped offer while dispatch is paused
        status, result = self.call('POST', '/api/queue/add', {
            'task_id': 5, 'expected_revision': 1, 'stage_only': True})
        self.assertEqual(status, 200, result)
        status, shown = self.review()
        self.assertEqual(status, 200, shown)
        self.assertEqual(self.decide(shown['approval_request'])[0], 200)
        self.assertTrue(self.queue()['entries'][0]['eligible'])
        self.assertEqual(self.dispatched, [])
        self.stop()  # #238: still queued, but the earlier authority is revoked
        row = self.queue()['entries'][0]
        self.assertFalse(row['eligible'])
        self.assertIsNone(row['approval'])
        self.assertEqual(row['eligibility'], 'approval required')
        return shown

    def test_stop_then_review_and_confirm_retains_position_and_pause(self):
        old = self.prepare_incident()
        before = task_queue.QueueStore(self.workflow).load()
        status, shown = self.review()
        self.assertEqual(status, 200, shown)
        self.assertNotEqual(old['approval_request']['id'], shown['approval_request']['id'])
        self.assertFalse(shown['grants_execution'])
        self.assertEqual(task_queue.QueueStore(self.workflow).load(), before)
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.queue()['entries'][0]['eligibility'], 'awaiting approval')
        self.assertEqual(self.review()[1]['approval_request']['id'], shown['approval_request']['id'])
        self.assertEqual(self.decide(shown['approval_request'])[0], 200)
        self.assertTrue(self.queue()['entries'][0]['eligible'])
        after = task_queue.QueueStore(self.workflow).load()
        for key in ('entries', 'orchestration_stop', 'stop_generation', 'serial_run'):
            self.assertEqual(after.get(key), before.get(key))
        self.assertEqual(self.dispatched, [])

    def test_stale_settings_and_missing_request_are_refreshed(self):
        self.prepare_incident()
        shown = self.review()[1]
        self.httpd._execution_config['correction_ceiling'] = 1
        self.httpd._execution_config['ceiling_explicit'] = True
        self.assertIsNone(self.queue()['entries'][0]['approval'])
        status, fresh = self.review()
        self.assertEqual(status, 200, fresh)
        self.assertNotEqual(shown['approval_request']['id'], fresh['approval_request']['id'])
        doc = self.ticket(5)
        doc['approval_requests'] = []
        self.write(doc)
        self.assertIsNone(self.queue()['entries'][0]['approval'])
        self.assertEqual(self.review()[0], 200)
        self.assertEqual(self.dispatched, [])

    def test_blocker_and_removed_row_cannot_prepare_or_grant(self):
        self.prepare_incident()
        doc = self.ticket(5)
        doc['blocker'] = {'reason': 'Database unavailable', 'human_action': 'Restore local snapshot'}
        self.write(doc)
        before = task_queue.QueueStore(self.workflow).load()
        status, result = self.review()
        self.assertEqual(status, 409, result)
        self.assertIn('Restore local snapshot', str(result))
        self.assertEqual(task_queue.QueueStore(self.workflow).load(), before)
        self.call('POST', '/api/queue/remove', {'task_id': 5, 'expected_revision': self.queue()['revision']})
        self.assertEqual(self.review()[0], 409)
        self.assertEqual(self.dispatched, [])

    def test_chrome_preparation_failure_stays_on_row_with_remedy(self):
        self.prepare_incident()
        doc = self.ticket(5)
        doc['blocker'] = {'reason': 'Database unavailable', 'human_action': 'Restore local snapshot'}
        self.write(doc)
        self.call('POST', '/api/setup', {'dismissed': True})
        self.call('POST', '/api/tour', {'status': 'skipped'})
        before = task_queue.QueueStore(self.workflow).load()
        row = '#exec-queue .exec-queue-item[data-id="5"]'
        ui.run_browser(self, origin=f'http://127.0.0.1:{self.port}', steps=[
            {'goto': '#kanban'},
            {'waitFor': f"document.querySelector('{row} .queue-review')?.getClientRects().length"},
            {'click': row + ' .queue-review'},
            {'waitFor': f"document.querySelector('{row}').textContent.includes('Restore local snapshot')"},
            {'eval': f"if(document.querySelector('dialog[open]')||document.querySelector('{row}').textContent.includes('awaiting approval')||location.hash!=='#kanban')throw Error('wrong blocker presentation')"},
        ])
        self.assertEqual(task_queue.QueueStore(self.workflow).load(), before)
        self.assertEqual(self.dispatched, [])

    def test_chrome_same_row_stop_review_cancel_and_approve(self):
        self.prepare_incident()
        self.call('POST', '/api/setup', {'dismissed': True})
        self.call('POST', '/api/tour', {'status': 'skipped'})
        before = task_queue.QueueStore(self.workflow).load()
        row = '#exec-queue .exec-queue-item[data-id="5"]'
        ui.run_browser(self, origin=f'http://127.0.0.1:{self.port}', steps=[
            {'goto': '#kanban'},
            {'waitFor': f"document.querySelector('{row} .queue-review')?.getClientRects().length"},
            {'eval': f"if(document.querySelector('{row}').textContent.includes('awaiting approval'))throw Error('false pending status')"},
            {'click': row + ' .queue-review'},
            {'waitFor': "document.querySelector('dialog[open] .primary')?.textContent === 'Approve'"},
            {'eval': "if(!document.querySelector('dialog[open]').textContent.includes('Validation checks'))throw Error('missing checks')"},
            {'click': 'dialog[open] .ghost'},
            {'waitFor': "!document.querySelector('.execution-confirmation')"},
            {'click': row + ' .queue-review'},
            {'waitFor': "document.querySelector('dialog[open] .primary')?.textContent === 'Approve'"},
            {'click': 'dialog[open] .primary'},
            {'waitFor': f"!document.querySelector('dialog[open]') && !document.querySelector('{row} .queue-review')"},
        ])
        self.assertTrue(self.queue()['entries'][0]['eligible'])
        self.assertEqual(task_queue.QueueStore(self.workflow).load()['entries'], before['entries'])
        self.assertEqual(self.dispatched, [])

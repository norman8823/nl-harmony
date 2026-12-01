"""First-run Settings recovery against the repository on disk and the real Companion HTTP routes."""
import json
import threading
from unittest import mock

from test_task_kickoff import KickoffFixture, server, te, todo_ticket
from harmony import project_settings


class FirstRunSetup(KickoffFixture):
    def setUp(self):
        super().setUp()
        self.httpd._execution_config = None  # production reads harmony.json for each request
        (self.repo / '.git').mkdir(exist_ok=True)
        self.write(todo_ticket(granted=False, board={'stage': 'Blocked', 'revision': 1}))

    def post_settings(self, *, root=None, paused=False, mode='managed', **fields):
        return self.call('POST', '/api/projects', {
            'path': str(root or self.repo), 'mode': mode, 'paused': paused,
            'expected_revision': project_settings.load(self.httpd.board)['revision'], **fields})

    def row(self, payload):
        return next(row for row in payload['projects'] if row['path'] == str(self.repo))

    def readiness(self):
        status, payload = self.call('GET', '/api/tasks/5/readiness')
        self.assertEqual(status, 200, payload)
        return payload['readiness']

    def test_migrated_managed_project_recovers_with_an_explicit_command_and_no_dispatch(self):
        # initialize() migrates the board project to Managed with no prior setup or origin on the card.
        row = self.row(self.call('GET', '/api/projects')[1])
        self.assertEqual(row['mode'], 'managed')
        self.assertNotIn('setup', row)
        ticket = self.path(5).read_bytes()
        action = next(a for a in self.readiness()['actions'] if a['id'] == 'configure')
        self.assertEqual((action['kind'], action['project_path']), ('configure_project', str(self.repo)))
        with mock.patch.object(server.Handler, '_advance_queue') as advance:
            status, payload = self.post_settings(setup_retry=True)
            self.assertEqual(status, 200, payload)
            setup = self.row(payload)['setup']
            self.assertEqual(setup['state'], 'question')
            self.assertFalse((self.repo / 'harmony.json').exists())
            answer = {'token': setup['token'], 'command': 'python3 -B -m unittest discover -s tests',
                      'directory': '.'}
            status, payload = self.post_settings(setup_answer=answer)
            self.assertEqual(status, 200, payload)
            self.assertTrue(self.row(payload)['execution_configured'])
            self.assertEqual(self.row(payload)['setup']['state'], 'ready')
            native = te.load_config(self.repo)['validation']['test_suites'][0]['project_check']
            self.assertEqual(native, {'argv': answer['command'].split(), 'cwd': '.'})
            recovered = self.readiness()
            self.assertEqual(next(c['state'] for c in recovered['checks'] if c['id'] == 'validation'), 'ok')
            self.assertFalse(recovered['ready'])  # Blocked placement is still explicit.
            self.assertEqual(self.path(5).read_bytes(), ticket)
            self.assertIsNone(self.ledger()['active'])
            advance.assert_not_called()
        self.assertFalse(self.dispatched)

    def test_answer_and_retry_preserve_paused_scope_but_an_explicit_repeat_pause_revokes_it(self):
        self.assertEqual(self.post_settings(paused=True)[0], 200)
        before = project_settings.preference(self.httpd.board, self.repo)['stop_generation']
        status, payload = self.post_settings(paused=True, setup_retry=True)
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.row(payload)['stop_generation'], before)
        token = self.row(payload)['setup']['token']
        status, payload = self.post_settings(paused=True, setup_answer={
            'token': token, 'command': 'python3 -m pytest -q', 'directory': '.'})
        self.assertEqual(status, 200, payload)
        self.assertTrue(self.row(payload)['paused'])
        self.assertEqual(self.row(payload)['stop_generation'], before)
        self.assertEqual(self.row(self.post_settings(paused=True)[1])['stop_generation'], before + 1)

    def test_retry_cannot_switch_modes_resume_or_overwrite_a_stale_revision(self):
        self.post_settings(mode='track')
        revision = project_settings.load(self.httpd.board)['revision']
        self.assertEqual(self.post_settings(setup_retry=True)[0], 409)
        self.post_settings(paused=True)
        before = project_settings.load(self.httpd.board)
        self.assertEqual(self.post_settings(setup_retry=True)[0], 409)
        self.assertEqual(self.post_settings(paused=True, setup_retry=True, expected_revision=revision)[0], 409)
        self.assertEqual(project_settings.load(self.httpd.board), before)
        self.assertFalse((self.repo / 'harmony.json').exists())

    def test_enabling_and_resuming_managed_still_wake_the_queue(self):
        advanced = threading.Event()
        with mock.patch.object(server.Handler, '_advance_queue', side_effect=advanced.set) as advance:
            self.assertEqual(self.post_settings(mode='track')[0], 200)
            self.assertEqual(self.post_settings()[0], 200)
            self.assertTrue(advanced.wait(2))
            advanced.clear()
            self.assertEqual(self.post_settings(paused=True)[0], 200)
            self.assertEqual(self.post_settings()[0], 200)
            self.assertTrue(advanced.wait(2))
            self.assertEqual(advance.call_count, 2)

    def test_paused_project_can_review_an_exact_task_only_offer_after_setup_and_recovery(self):
        before = self.ticket(5)
        self.assertEqual(self.post_settings(paused=True)[0], 200)
        status, payload = self.post_settings(paused=True, setup_retry=True)
        self.assertEqual(status, 200, payload)
        row = self.row(payload)
        stop = row['stop_generation']
        command = 'python3 -B -m unittest discover -s tests'
        self.assertEqual(self.post_settings(paused=True, setup_retry=True, setup_answer={
            'token': row['setup']['token'], 'directory': '.', 'command': command})[0], 200)
        self.assertNotIn('request_execution', [a['id'] for a in self.readiness()['actions']])
        status, payload = self.call('POST', '/api/tasks/5/reopen-pre-run', {
            'expected_revision': before['board']['revision']})
        self.assertEqual(status, 200, payload)
        ready = self.readiness()
        self.assertFalse(ready['ready'])
        self.assertEqual([c['id'] for c in ready['checks'] if c['state'] == 'problem'], ['repository_mode'])
        self.assertIn('request_execution', [a['id'] for a in ready['actions']])
        status, payload = self.call('POST', '/api/tasks/5/execution/request', {
            'expected_revision': ready['revision']})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['outcome'], 'awaiting_approval', payload)
        offer = payload['approval_request']['execution_offer']
        self.assertEqual(offer['acceptance_criteria'], before['acceptance_criteria'])
        self.assertIn(command, offer['validation']['commands'][0])
        self.assertEqual(offer['scoped_execution']['task_id'], 5)
        self.assertEqual(offer['scoped_execution']['repository'], str(self.repo))
        self.assertEqual(offer['scoped_execution']['repository_stop_generation'], stop)
        controls = project_settings.preference(self.httpd.board, self.repo)
        self.assertEqual((controls['paused'], controls['stop_generation']), (True, stop))
        self.assertEqual(self.ticket(5)['authorization'], before['authorization'])
        self.assertIsNone(self.ledger()['pending_intent'])
        self.assertIsNone(self.ledger()['active'])
        self.assertFalse(self.dispatched)
        self.assertFalse(self.launches)

    def test_off_and_track_only_cannot_review_a_pause_exception(self):
        (self.repo / 'harmony.json').write_text(json.dumps({'execution': {'version': 1, 'validation': {
            'test_suites': [{'directory': 'tests', 'pattern': 'test_arithmetic.py'}]}}}))
        self.write(todo_ticket(granted=False))
        for mode in ('off', 'track'):
            with self.subTest(mode=mode):
                self.assertEqual(self.post_settings(mode=mode)[0], 200)
                report = self.readiness()
                self.assertNotIn('request_execution', [a['id'] for a in report['actions']])
                self.assertFalse(report['ready'])

    def test_bare_command_does_not_supply_calculator_browser_or_delivery_evidence(self):
        criteria = [
            'Add, subtract, multiply and divide decimal numbers.',
            'Support both keypad and keyboard input.',
            'Show a dismissible divide-by-zero error.',
            'Use a responsive layout on phone and desktop.',
        ]
        self.write(todo_ticket(granted=False, scope={'summary': 'Build a calculator'},
                               acceptance_criteria=criteria))
        status, payload = self.post_settings(setup_retry=True)
        self.assertEqual(status, 200, payload)
        status, payload = self.post_settings(setup_retry=True, setup_answer={
            'token': self.row(payload)['setup']['token'], 'directory': '.',
            'command': 'python3 -B -m unittest discover -s tests'})
        self.assertEqual(status, 200, payload)
        self.assertTrue(self.row(payload)['execution_configured'])
        report = self.readiness()
        evidence = next(c for c in report['checks'] if c['id'] == 'evidence')
        self.assertEqual(evidence['state'], 'problem')
        self.assertIn('no jsdom_path', evidence['detail'])
        self.assertIn('no loopback local delivery URL', evidence['detail'])
        self.assertFalse(report['ready'])
        self.assertNotIn('request_execution', [a['id'] for a in report['actions']])
        self.assertEqual(self.ticket(5)['acceptance_criteria'], criteria)
        self.assertFalse(self.ticket(5).get('approval_requests'))
        self.assertIsNone(self.ledger()['pending_intent'])
        self.assertFalse(self.dispatched)

    def test_settings_read_discards_stale_ready_state_after_validation_removed(self):
        path = self.repo / 'harmony.json'
        path.write_text(json.dumps({'execution': {'version': 1, 'validation': {
            'test_suites': [{'directory': 'tests', 'pattern': 'test_arithmetic.py'}]}}}))
        self.assertEqual(self.row(self.post_settings(setup_retry=True)[1])['setup']['state'], 'ready')
        partial = '{"execution":{"version":1}}'
        path.write_text(partial)
        row = self.row(self.call('GET', '/api/projects')[1])
        self.assertFalse(row['execution_configured'])
        self.assertEqual(row['setup']['state'], 'question')
        self.assertEqual(path.read_text(), partial)

    def test_configuration_action_targets_only_the_assigned_checkout(self):
        other = self.tmp / 'calculator'
        (other / '.git').mkdir(parents=True)
        doc = self.ticket(5)
        doc['board']['project_assignment'] = str(other)
        self.write(doc)
        action = next(a for a in self.readiness()['actions'] if a['id'] == 'configure')
        self.assertEqual(action['project_path'], str(other))
        (other / '.git').rmdir()
        fallback = next(a for a in self.readiness()['actions'] if a['id'] == 'configure')
        self.assertEqual(fallback['kind'], 'guidance')
        self.assertNotIn('project_path', fallback)

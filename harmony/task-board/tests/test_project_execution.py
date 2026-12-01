"""One Companion's managed execution targets the task repository, keeping one task store.

Providers and worker processes are simulated. Repositories and HTTP requests are real.
"""
from pathlib import Path
import json
import subprocess
from unittest import mock, skipUnless

from test_task_kickoff import KickoffFixture, todo_ticket, te, ok_probe, with_validation, CONFIG, Died
import test_companion_ui as ui
from harmony import task_branches, task_projects, task_queue
from harmony import project_settings


class ProjectExecution(KickoffFixture):
    def test_completed_work_reads_legacy_origin_catalogue_once_per_scan(self):
        from harmony import task_projects
        for number in (5, 6, 7):
            self.write(todo_ticket(number, scope={'summary': 'Legacy task without an explicit origin'}))
            ledger = te.Ledger(self.workflow, number)
            ledger.write(ledger.load())
        with mock.patch.object(task_projects, 'assignments', wraps=task_projects.assignments) as catalogue:
            self.assertTrue(task_branches.same_repository(self.board_obj(), 5))
            catalogue.reset_mock()
            self.assertEqual(task_branches.completed_work(self.board_obj()), [])
            self.assertEqual(catalogue.call_count, 1)
            ticket = self.ticket(5)
            ticket['board']['project_assignment'] = str(self.other)
            self.write(ticket)
            self.assertEqual(task_branches.completed_work(self.board_obj()), [])
            self.assertEqual(catalogue.call_count, 2)  # a new scan sees new authority
            self.assertFalse(task_branches.same_repository(self.board_obj(), 5))

    def decide(self, request):
        return self.call('POST', '/api/tasks/5/approval/decide', {
            'request_id': request['id'], 'action': 'task_execute', 'gate_id': request['gate_id'],
            'binding': request['binding_token'], 'decision': 'approve'})

    def setUp(self):
        super().setUp()
        self.other = self.tmp.resolve() / 'other-project'
        self.other.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.other)], check=True)
        self.raw = with_validation(CONFIG)
        self.raw['execution']['roles'] = {'writer': {'provider': 'claude', 'model': 'project-writer'}}
        (self.other / 'harmony.json').write_text(json.dumps(self.raw))
        project_settings.discover(self.board_obj(), self.other, 'claude', te._now())
        project_settings.update(self.board_obj(), str(self.other), mode='managed', paused=False,
                                expected_revision=project_settings.load(self.board_obj())['revision'])
        self.roots = []
        def dispatch(board, task_id, workflow_id):
            self.roots.append((board.project_root, board.workflow, board.board_root))
            return self.fake_dispatch(board, task_id, workflow_id)
        self.httpd.execution_dispatch = dispatch

    def external_ticket(self, **extra):
        ticket = todo_ticket(**extra)
        ticket['scope']['summary'] = f'Origin {self.other}. Add the widget.'
        return ticket

    def test_start_approval_and_worker_use_assigned_repo_with_central_records(self):
        self.write(self.external_ticket(granted=False))
        status, body = self.start()
        self.assertEqual((status, body['outcome']), (200, 'awaiting_approval'), body)
        self.assertEqual(body['settings']['project_root'], str(self.other))
        self.assertEqual(body['settings']['roles']['writer']['model'], 'project-writer')
        status, body = self.decide(body['approval_request'])
        self.assertEqual(status, 200, body)
        self.assertEqual(body['kickoff']['outcome'], 'dispatched', body)
        self.assertEqual(self.roots, [(self.other, self.workflow, self.repo)])
        self.assertEqual(self.ledger()['active']['settings']['project_root'], str(self.other))
        with mock.patch.object(te, '_drive', return_value='completed') as drive:
            result = te.run_worker(self.board_obj(), 5, '5-w1', self.launches[-1][2], runs_dir=self.runs,
                                   config=self.httpd.execution_config, lock=self.locks[-1])
        self.assertEqual(result, 'completed')
        worker_board = drive.call_args.args[0]
        self.assertEqual((worker_board.project_root, worker_board.workflow), (self.other, self.workflow))
        self.assertEqual(drive.call_args.args[6]()['project_root'], str(self.other))
        self.assertFalse((self.other / '.workflow').exists())

    @skipUnless(ui.JSDOM, 'jsdom is required for the approval display')
    def test_approval_displays_the_execution_repository(self):
        self.write(self.external_ticket(granted=False))
        self.start()
        board = self.call('GET', '/api/board')[1]
        responses = ui.payloads([], board['cards'])
        responses['/api/board']['body'] = board
        responses['/api/board/5'] = {'body': self.call('GET', '/api/board/5')[1]}
        shots = ui.CompanionPage.page(self, '#inspect/5', responses, [{'snapshot': 'task'}])
        self.assertIn('Execution repository: ' + str(self.other), shots['task']['inspect'])
        self.assertFalse(self.launches)

    def test_provider_entry_uses_target_checkout_and_central_checkpoint_context(self):
        tests = self.other / 'tests'
        tests.mkdir()
        (tests / 'test_widget.py').write_text('import unittest\nclass Widget(unittest.TestCase):\n def test_widget(self): self.assertTrue(True)\n')
        subprocess.run(['git', '-C', str(self.other), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.other), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'fixture'], check=True)
        self.write(self.external_ticket())
        self.start()
        calls = []
        def invoke(spec):
            calls.append(spec)
            raise Died()
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, '5-w1', self.launches[-1][2], runs_dir=self.runs,
                          invoke=invoke, config=self.httpd.execution_config, lock=self.locks[-1])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['project_root'], self.other)
        self.assertIn('Execution repository: ' + str(self.other), calls[0]['prompt'])
        self.assertIn(str(self.workflow), calls[0]['prompt'])
        self.assertFalse((self.other / '.workflow').exists())

    def test_external_worker_records_review_and_validation_on_the_shared_board(self):
        base = subprocess.run(['git', '-C', str(self.other), 'symbolic-ref', '--short', 'HEAD'],
                              check=True, capture_output=True, text=True).stdout.strip()
        self.raw['execution']['branches'] = {'base': base}
        (self.other / 'harmony.json').write_text(json.dumps(self.raw))
        tests = self.other / 'tests'
        tests.mkdir()
        (tests / 'test_widget.py').write_text('import unittest\nclass Widget(unittest.TestCase):\n def test_widget(self): self.assertTrue(True)\n')
        subprocess.run(['git', '-C', str(self.other), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.other), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'fixture'], check=True)
        self.write(self.external_ticket())
        self.start()
        invoke, calls = self.genuine()
        state = self.work(invoke)
        self.assertEqual(state, 'awaiting_gate', self.ledger())
        self.assertEqual([call['role'] for call in calls], ['writer', 'reviewer'])
        self.assertTrue(all(call['project_root'] == self.other for call in calls))
        reviews = [node for node in self.graph()['nodes'] if node['type'] == 'review' and node['state'] == 'completed']
        self.assertEqual(len(reviews), 1)
        self.assertTrue(any((self.other / ref).is_file() for ref in reviews[0]['evidence_refs']))
        self.assertFalse((self.other / '.workflow').exists())
        current = subprocess.run(['git', '-C', str(self.other), 'symbolic-ref', '--short', 'HEAD'],
                                 check=True, capture_output=True, text=True).stdout.strip()
        self.assertTrue(current.startswith('task/5-'), current)

    def test_detached_worker_launch_keeps_both_execution_and_board_roots(self):
        self.write(self.external_ticket())
        self.httpd.execution_dispatch = lambda *args: None
        self.start()
        with mock.patch.object(te.subprocess, 'Popen') as launch, \
                mock.patch.object(te, 'worker_package', return_value=te.PACKAGE):
            self.assertTrue(te.spawn_worker(self.board_obj(), 5, '5-w1', runs_dir=self.runs))
        argv = launch.call_args.args[0]
        self.assertEqual(launch.call_args.kwargs['cwd'], str(self.other))
        self.assertEqual(argv[argv.index('--project-root') + 1], str(self.other))
        self.assertEqual(argv[argv.index('--board-root') + 1], str(self.repo))
        self.assertEqual(argv[argv.index('--workflow-dir') + 1], str(self.workflow))

    def test_queue_dispatch_uses_target_config_and_does_not_inherit_control_repo_gate(self):
        self.write(self.external_ticket())
        q = task_queue.QueueStore(self.workflow)
        task_queue.enqueue(self.board_obj(), self.httpd.execution_config(), 5,
                           expected_revision=self.ticket(5)['board']['revision'], actor='test', now=te._now())
        gate_roots = []
        def gate(board, config, *args, **kwargs):
            gate_roots.append(board.project_root)
            return {'problem': 'control checkout dirty', 'owner': None} if board.project_root == self.repo else None
        with mock.patch.object(task_branches, 'queue_gate', side_effect=gate):
            result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                        now=te._now(), dispatch=self.httpd.execution_dispatch, probe=ok_probe)
        self.assertEqual(result['dispatched'], [(5, '5-w1')], result)
        self.assertIn(self.other, gate_roots)
        self.assertEqual(self.roots[0][0], self.other)

    def test_missing_target_configuration_and_ambiguous_project_refuse_start(self):
        self.write(self.external_ticket())
        (self.other / 'harmony.json').unlink()
        status, body = self.start()
        self.assertEqual((status, body['outcome']), (200, 'missing_config'), body)
        self.assertFalse(self.launches)
        self.assertTrue(any('not set up' in problem for problem in body['problems']))
        ticket = todo_ticket(scope={'summary': 'Origin unknown-project. Add the widget.'})
        self.write(ticket)
        status, body = self.start(request_id='start-unknown-project')
        self.assertEqual(body['outcome'], 'missing_config', body)
        self.assertIn('Assign an unambiguous project', ' '.join(body['problems']))

    def test_assignment_changes_approval_terms_and_claimed_task_cannot_move(self):
        self.write(self.external_ticket(granted=False))
        first = self.start()[1]
        revision = self.ticket(5)['board']['revision']
        status, body = self.call('PATCH', '/api/tasks/5/project',
                                {'project_path': str(self.repo.resolve()), 'expected_revision': revision})
        self.assertEqual(status, 200, body)
        status, body = self.decide(first['approval_request'])
        self.assertNotEqual(body.get('kickoff', {}).get('outcome'), 'dispatched', body)
        self.assertFalse(self.launches)
        self.write(self.external_ticket())
        self.start(request_id='start-with-external-claim')
        revision = self.ticket(5)['board']['revision']
        status, body = self.call('PATCH', '/api/tasks/5/project',
                                {'project_path': str(self.repo.resolve()), 'expected_revision': revision})
        self.assertEqual(status, 409, body)
        self.assertEqual(task_projects.repository(self.board_obj(), 5), self.other)

    def test_branch_history_is_filtered_by_repository(self):
        self.write(self.external_ticket())
        ledger = te.Ledger(self.workflow, 5)
        doc = ledger.load()
        doc['branch'] = {'kind': task_branches.KIND, 'task_id': 5, 'name': 'task/5-widget', 'state': 'ready', 'base_sha': 'abc'}
        ledger.write(doc)
        self.assertIsNone(task_branches._owner(self.board_obj(), 'task/5-widget'))
        self.assertEqual(task_branches._owner(self.board_obj().for_task(5), 'task/5-widget'), 5)

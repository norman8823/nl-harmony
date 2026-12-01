"""Repo opt-in, durable settings and independent phase/queue controls, without provider calls."""
import json
from pathlib import Path
from unittest import skipUnless

from test_board_observability import BoardFixture
from test_task_kickoff import KickoffFixture, todo_ticket, te, ok_probe
import test_companion_ui as ui
from harmony import codex_bridge, project_settings, task_queue


class RepositorySettings(BoardFixture):
    def setUp(self):
        super().setUp()
        self.other = self.tmp.resolve() / 'new-repo'
        (self.other / '.git').mkdir(parents=True)

    def choose(self, mode, paused=False):
        return project_settings.update(self.httpd.board, str(self.other), mode=mode, paused=paused,
                                       expected_revision=project_settings.load(self.httpd.board)['revision'])

    def test_discovery_starts_off_without_a_task_and_choices_survive_reload(self):
        before = self.httpd.board.ticket_ids()
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        self.assertEqual(project_settings.preference(self.httpd.board, self.other)['mode'], 'off')
        self.choose('track')
        restarted = type(self.httpd.board)(self.workflow, self.repo, runs_dir=self.runs)
        self.assertEqual(project_settings.preference(restarted, self.other)['mode'], 'track')
        self.choose('managed', True)
        project_settings.discover(self.httpd.board, self.other, 'codex', te._now())
        row = project_settings.preference(restarted, self.other)
        self.assertEqual((row['mode'], row['paused']), ('managed', True))
        self.assertEqual(set(row['providers']), {'codex', 'claude'})
        self.assertEqual(self.httpd.board.ticket_ids(), before)
        self.assertFalse((self.other / '.workflow').exists())

    def test_stale_policy_edits_are_refused_without_overwriting(self):
        project_settings.discover(self.httpd.board, self.other, 'codex', te._now())
        revision = project_settings.load(self.httpd.board)['revision']
        self.choose('track')
        with self.assertRaisesRegex(te.store.StoreError, 'settings changed'):
            project_settings.update(self.httpd.board, str(self.other), mode='off', paused=False,
                                    expected_revision=revision)
        self.assertEqual(project_settings.preference(self.httpd.board, self.other)['mode'], 'track')

    def test_task_origins_are_available_for_opt_in_without_a_cli_session(self):
        self.httpd.board.create({'title': 'External work', 'details': f'Origin {self.other}'},
                               actor='test', now=te._now())
        status, body = self.request('GET', '/api/projects')
        self.assertEqual(status, 200)
        row = next(row for row in json.loads(body)['projects'] if row['path'] == str(self.other))
        self.assertEqual(row['mode'], 'off')

    def test_claude_tracking_requires_opt_in_but_not_a_single_provider(self):
        project = {'root': self.repo.resolve(), 'workflow_dir': self.workflow.resolve(), 'config': None}
        with codex_bridge.advertise(self.httpd, project):
            event = dict(instance=self.httpd.harmony_connection['instance'], session='12345678-1234-1234-1234-123456789abc',
                         cwd=str(self.other), event='SessionStart', observed=1, user_hook=True, usage=None)
            self.assertEqual(json.loads(self.request('POST', '/api/claude-tracking', event)[1])['reason'], 'project_off')
            event.update(event='UserPromptSubmit', observed=2)
            self.assertIsNone(json.loads(self.request('POST', '/api/claude-tracking', event)[1])['task_id'])
            self.choose('track')
            event.update(event='SessionStart', observed=3)
            self.assertTrue(json.loads(self.request('POST', '/api/claude-tracking', event)[1])['connected'])
            event.update(event='UserPromptSubmit', observed=4, new_task='Explicit problem')
            task = json.loads(self.request('POST', '/api/claude-tracking', event)[1])['task_id']
            self.assertIsInstance(task, int)
            self.assertEqual(task_queue.QueueStore(self.workflow).load().get('disabled_providers', []), [])
            before = {p:p.read_bytes() for p in self.runs.glob('*.json')}
            self.choose('off')
            event.update(observed=5, usage=[9, 0, 0, 10])
            self.request('POST', '/api/claude-tracking', event)
            self.assertEqual(before, {p:p.read_bytes() for p in self.runs.glob('*.json')})

    @skipUnless(ui.JSDOM, 'jsdom is required')
    def test_settings_has_modes_and_repo_pause_and_keeps_global_control_inside(self):
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        first = project_settings.view(self.httpd.board)
        self.choose('managed')
        saved = project_settings.view(self.httpd.board)
        self.choose('managed', True)
        paused = project_settings.view(self.httpd.board)
        responses = ui.payloads([], [])
        responses['/api/projects'] = {'body': first}
        responses['/api/projects:POST'] = {'body': saved}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'click': '#setup-open'}, {'snapshot': 'off'},
            {'select': '.settings-project[data-project="' + str(self.other) + '"] select', 'value':'managed'},
            {'snapshot':'managed'},
            {'respond':'/api/projects:POST', 'with': {'body': paused}},
            {'click': '.settings-project[data-project="' + str(self.other) + '"] button'},
            {'snapshot':'paused'},
        ])
        self.assertIn('Settings', shots['off']['setup']['title'])
        self.assertIn('Off: no automatic CLI tracking or managed workflows for this project.', shots['off']['setup']['primary'])
        self.assertIn('Pause', shots['managed']['setup']['primary'])
        requests = [r for r in shots['managed']['requests'] if r['path'] == '/api/projects' and r['method'] == 'POST']
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]['body']['mode'], 'managed')
        self.assertIn('Managed workflows paused', shots['paused']['setup']['primary'])
        edits = [r for r in shots['paused']['requests'] if r['path'] == '/api/projects' and r['method'] == 'POST']
        self.assertEqual(edits[-1]['body']['path'], str(self.other))
        self.assertTrue(edits[-1]['body']['paused'])


class RepositoryExecution(KickoffFixture):
    def choose(self, mode='managed', paused=False):
        return project_settings.update(self.board_obj(), str(self.repo.resolve()), mode=mode, paused=paused,
                                       expected_revision=project_settings.load(self.board_obj())['revision'])

    def test_track_only_and_off_block_managed_start(self):
        self.write(todo_ticket())
        for index, mode in enumerate(('track', 'off')):
            self.choose(mode)
            body = self.start(request_id=f'start-mode-{index}')[1]
            self.assertEqual(body['outcome'], 'missing_config', body)
            self.assertIn('Settings', body['message'])
        self.assertFalse(self.launches)

    def resume_queue(self):
        return task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                  now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe, runs_dir=self.runs, deliver=False)

    def paused_after_writer(self):
        self.write(todo_ticket())
        self.start()
        from test_task_kickoff import default_reply
        reply = default_reply()
        def pause_after_writer(n, spec):
            if n == 1:
                self.choose(paused=True)
            return reply(n, spec)
        invoke, calls = self.genuine(pause_after_writer)
        self.assertEqual(self.work(invoke), 'stopped')
        active = self.ledger()['active']
        self.assertTrue(active['project_pause'])
        self.assertEqual([c['role'] for c in calls], ['writer'])
        self.assertTrue(task_queue.QueueStore(self.workflow).load()['parked'])
        return active

    def test_pause_releases_worker_and_resume_keeps_consent_without_recovery_spend(self):
        self.paused_after_writer()
        self.choose(paused=False)
        result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                    now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe, runs_dir=self.runs, deliver=False)
        self.assertEqual(result['dispatched'], [(5, '5-w1')], result)
        self.assertEqual(te._recovery(self.ledger()['active'])['recovery_retries'], 0)
        resumed, next_calls = self.genuine()
        self.assertEqual(self.work(resumed), 'awaiting_gate')
        self.assertEqual([c['role'] for c in next_calls], ['reviewer'])

    def test_failed_repository_restore_preserves_pause_and_retry_counters(self):
        before = self.paused_after_writer()
        self.choose(paused=False)
        result = te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5, '5-w1',
                                      now=te._now(), probe=ok_probe, admit=lambda: 'checkout became busy')
        self.assertFalse(result['dispatch'])
        active = self.ledger()['active']
        self.assertTrue(active['project_pause'])
        self.assertEqual(active.get('interruption'), before.get('interruption'))
        self.assertEqual(te._recovery(active)['recovery_retries'], 0)
        self.assertEqual(active['authorization'], before['authorization'])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.resume_queue()['dispatched'], [(5, '5-w1')])
        self.assertFalse(self.ledger()['active'].get('project_pause'))
        self.assertEqual(te._recovery(self.ledger()['active'])['recovery_retries'], 0)

    def test_repository_restore_keeps_unrelated_placement_and_blockers(self):
        self.paused_after_writer()
        self.choose(paused=False)
        original = self.ticket(5)
        for field, value in [('stage', 'Next'), ('gate', 'A different human hold'),
                             ('next_action', 'Wait for owner')]:
            with self.subTest(field=field):
                doc = json.loads(json.dumps(original)); doc['board'][field] = value
                self.write(doc)
                result = te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5, '5-w1',
                                              now=te._now(), probe=ok_probe)
                self.assertFalse(result['dispatch'])
                self.assertEqual(self.ticket(5)['board'][field], value)
                self.assertTrue(self.ledger()['active']['project_pause'])
        doc = json.loads(json.dumps(original)); doc['blocker'] = {'reason': 'Need owner input'}
        self.write(doc)
        self.assertFalse(te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5, '5-w1',
                                              now=te._now(), probe=ok_probe)['dispatch'])
        self.assertEqual(self.ticket(5)['blocker'], doc['blocker'])
        self.assertEqual(len(self.launches), 1)

    def test_repository_restore_tolerates_notes_only_but_not_an_interruption(self):
        self.paused_after_writer()
        self.choose(paused=False)
        self.board_obj().update(5, {'notes': 'Keep this note'}, expected_revision=self.ticket(5)['board']['revision'],
                                actor='human', now=te._now())
        ledger = self.ledger(); ledger['active']['interruption'] = {'reason': 'Operator Stop', 'cause': 'stopped'}
        te.Ledger(self.workflow, 5).write(ledger)
        self.assertFalse(te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5, '5-w1',
                                              now=te._now(), probe=ok_probe)['dispatch'])
        self.assertEqual(self.ledger()['active']['interruption'], ledger['active']['interruption'])
        self.assertTrue(self.ledger()['active']['project_pause'])
        self.assertEqual(len(self.launches), 1)

    def test_notes_only_change_preserves_owned_repository_pause(self):
        self.paused_after_writer()
        self.choose(paused=False)
        self.board_obj().update(5, {'notes': 'Keep this note'}, expected_revision=self.ticket(5)['board']['revision'],
                                actor='human', now=te._now())
        self.assertEqual(self.resume_queue()['dispatched'], [(5, '5-w1')])
        self.assertEqual(self.ticket(5)['board']['notes'], 'Keep this note')

    def test_paused_repo_does_not_block_another_repo_in_the_queue(self):
        self.write(todo_ticket())
        other = self.tmp.resolve() / 'other'
        (other / '.git').mkdir(parents=True)
        (other / 'harmony.json').write_text(json.dumps({'execution': {'version':1,
            'validation': {'test_suites':[{'directory':'tests','pattern':'test_widget.py'}]}}}))
        project_settings.discover(self.board_obj(), other, 'claude', te._now())
        project_settings.update(self.board_obj(), str(other), mode='managed', paused=False,
                                expected_revision=project_settings.load(self.board_obj())['revision'])
        self.write(todo_ticket(6, scope={'summary': f'Origin {other}. Add widget'}))
        for task in (5, 6):
            task_queue.enqueue(self.board_obj(), self.httpd.execution_config(), task,
                expected_revision=self.ticket(task)['board']['revision'], actor='test', now=te._now(), probe=ok_probe)
        self.choose(paused=True)
        result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                    now=te._now(), dispatch=self.fake_dispatch, probe=ok_probe)
        self.assertEqual(result['dispatched'], [(6, '6-w1')], result)
        self.assertEqual([entry['task_id'] for entry in task_queue.QueueStore(self.workflow).load()['entries']], [5])

class RepositoryControlsMigration(KickoffFixture):
    def test_legacy_global_stop_becomes_repo_pause_and_single_repo_resume_is_sufficient(self):
        from harmony import orchestration_stop
        board = self.board_obj()
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            settings = project_settings.load(board)
            settings.pop('controls', None)
            project_settings._save(board, settings)
            queue = qstore.load()
            queue['operator_pause'] = {'at': te._now(), 'by': 'legacy'}
            queue['orchestration_stop'] = {'at': te._now(), 'by': 'legacy', 'previous_pause': None}
            qstore.write(queue)
        project_settings.migrate_global_controls(board)
        self.assertTrue(project_settings.preference(board, self.repo)['paused'])
        self.assertIsNone(qstore.load().get('operator_pause'))
        self.assertIsNone(qstore.load().get('orchestration_stop'))
        self.assertFalse(orchestration_stop.requested(qstore.path))
        project_settings.update(board, str(self.repo.resolve()), mode='managed', paused=False,
                                expected_revision=project_settings.load(board)['revision'])
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]['outcome'], 'dispatched')
        with self.assertRaisesRegex(task_queue.QueueError, 'removed'):
            task_queue.stop_orchestration(board, expected_revision=qstore.load()['revision'], actor='test', now=te._now())


class RepositoryDiscoveryExperience(RepositorySettings):
    @skipUnless(ui.JSDOM, 'jsdom is required')
    def test_removed_project_cards_hide_and_return_when_restored(self):
        task = dict(ui.card(17, 'Next'), project_path=str(self.other))
        responses = ui.payloads([], [task])
        responses['/api/setup'] = {'body': ui.setup_body(dismissed=True)}
        project = dict(path=str(self.other), name='new-repo', mode='off', chosen=True, paused=False)
        visible = dict(revision=1, projects=[project], removed=[])
        removed = dict(revision=2, projects=[], removed=[dict(path=str(self.other), name='new-repo')])
        restored = dict(revision=3, projects=[project], removed=[])
        responses['/api/projects'] = {'body': visible}
        responses['/api/projects/remove:POST'] = {'body': removed}
        responses['/api/projects/restore:POST'] = {'body': restored}
        path = json.dumps(str(self.other))
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'snapshot': 'before'},
            {'click': '#setup-open'},
            {'respond': '/api/projects', 'with': {'body': removed}},
            {'click': '.settings-project button'},
            {'snapshot': 'removed'},
            {'eval': 'if (Array.from(document.querySelectorAll("#task-project option")).some(o => o.value === ' + path + ')) throw Error("removed project filter remains");'},
            {'open': '#settings-removed-projects'},
            {'respond': '/api/projects', 'with': {'body': restored}},
            {'click': '#settings-removed-projects-list button'},
            {'snapshot': 'restored'},
        ])
        self.assertIn('17', shots['before']['kanban']['lanes'])
        self.assertNotIn('17', shots['removed']['kanban']['lanes'])
        self.assertIn('17', shots['restored']['kanban']['lanes'])

    def test_remove_remembers_off_without_erasing_cards_or_reappearing_on_passive_discovery(self):
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        self.choose('managed')
        before = self.httpd.board.ticket_ids()
        project_settings.set_removed(self.httpd.board, str(self.other), removed=True,
                                     expected_revision=project_settings.load(self.httpd.board)['revision'])
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        project_settings.include_paths(self.httpd.board, [self.other])
        view = project_settings.view(self.httpd.board)
        self.assertNotIn(str(self.other), [row['path'] for row in view['projects']])
        self.assertIn(str(self.other), [row['path'] for row in view['removed']])
        self.assertEqual(project_settings.preference(self.httpd.board, self.other)['mode'], 'off')
        self.assertEqual(before, self.httpd.board.ticket_ids())
        project_settings.set_removed(self.httpd.board, str(self.other), removed=False,
                                     expected_revision=project_settings.load(self.httpd.board)['revision'])
        restored = project_settings.preference(self.httpd.board, self.other)
        self.assertEqual((restored['mode'], restored['chosen']), ('off', False))

    @skipUnless(ui.JSDOM, 'jsdom is required')
    def test_new_project_banner_recommends_managed_and_opens_first_workflow_guide(self):
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        first = project_settings.view(self.httpd.board)
        self.choose('managed')
        saved = project_settings.view(self.httpd.board)
        responses = ui.payloads([], [])
        responses['/api/setup'] = {'body': ui.setup_body(dismissed=True)}
        responses['/api/projects'] = {'body': first}
        responses['/api/projects:POST'] = {'body': saved}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'eval': "if (document.getElementById('project-discovery').hidden) throw new Error('new project notice missing'); if (document.getElementById('orchestration-control')) throw new Error('global control remains');"},
            {'click': '.project-discovery-row[data-project="' + str(self.other) + '"] [data-mode="managed"]'},
            {'snapshot': 'guide'}])
        self.assertTrue(shots['guide']['setup']['open'])
        self.assertIn('Start your first managed workflow in new-repo', shots['guide']['setup']['primary'])
        self.assertIn('Create your first task', shots['guide']['setup']['primary'])
        self.assertFalse(any('/start' in request['path'] for request in shots['guide']['requests']))

    @skipUnless(ui.JSDOM, 'jsdom is required')
    def test_existing_users_switch_modes_without_a_first_workflow_prompt(self):
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        first = project_settings.view(self.httpd.board)
        self.choose('managed')
        responses = ui.payloads([], [dict(ui.card(17, 'Next'), project_path=str(self.other))])
        responses['/api/setup'] = {'body': ui.setup_body(dismissed=True)}
        responses['/api/projects'] = {'body': first}
        responses['/api/projects:POST'] = {'body': project_settings.view(self.httpd.board)}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'click': '.project-discovery-row[data-project="' + str(self.other) + '"] [data-mode="managed"]'},
            {'eval': "if (!document.getElementById('managed-project-guide').hidden) throw Error('existing user sees onboarding');"},
            {'snapshot': 'existing'}])
        self.assertFalse(shots['existing']['setup']['open'])

    @skipUnless(ui.JSDOM, 'jsdom is required')
    def test_first_task_button_guides_codex_cli_without_creating_or_starting_work(self):
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        self.choose('managed')
        responses = ui.payloads([], [])
        responses['/api/setup'] = {'body': ui.setup_body(dismissed=True)}
        responses['/api/projects'] = {'body': project_settings.view(self.httpd.board)}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'click': '#setup-open'}, {'click': '#managed-guide-tasks'},
            {'eval': "if (document.getElementById('managed-guide-cli').hidden || !document.getElementById('managed-guide-cli-location').textContent.includes('run codex')) throw Error('CLI instructions missing');"},
            {'click': '#managed-guide-copy'},
            {'eval': "if (!document.getElementById('managed-guide-copy-result').textContent.includes('Copied')) throw Error('prompt copy failed');"},
            {'click': '#managed-guide-dismiss'},
            {'eval': "if (!document.getElementById('managed-project-guide').hidden || localStorage.getItem('harmony.managed-guide-dismissed') !== 'true') throw Error('dismiss not remembered');"},
            {'snapshot': 'cli'}])
        self.assertEqual(shots['cli']['requests'], [])

    def test_one_word_harmony_command_reuses_the_existing_companion(self):
        import contextlib, io
        from unittest import mock
        from harmony import cli
        project = {'root': self.repo.resolve(), 'workflow_dir': self.workflow.resolve(), 'config': None}
        with mock.patch.object(codex_bridge, 'registry_dir', return_value=self.tmp / 'registry'):
            with codex_bridge.advertise(self.httpd, project), contextlib.chdir(self.other), \
                    contextlib.redirect_stdout(io.StringIO()) as output, mock.patch.object(cli, 'cmd_companion') as launch:
                self.assertEqual(cli.companion_main(['--no-browser']), 0)
        launch.assert_not_called()
        self.assertIn('Choose Managed or Track only', output.getvalue())
        self.assertEqual(project_settings.preference(self.httpd.board, self.other)['mode'], 'off')
        self.assertFalse((self.other / '.workflow').exists())

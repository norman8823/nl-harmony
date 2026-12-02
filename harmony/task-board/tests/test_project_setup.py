"""Automatic Managed opt-in, with static discovery and actual adapter execution in disposable repos."""
import json
import hashlib
import os
import subprocess
import sys
from unittest import mock, skipUnless

from test_project_settings import RepositorySettings
from test_task_kickoff import te, WorkerFixture, todo_ticket
import test_companion_ui as ui
from harmony import project_settings, project_setup, task_evidence


class AutoSetup(RepositorySettings):
    def add_unittest(self):
        tests = self.other / 'tests'
        tests.mkdir()
        (tests / 'test_small.py').write_text('import unittest\nclass Small(unittest.TestCase):\n def test_pass(self): self.assertEqual(2+2,4)\n')

    def select_managed(self, answer=None, *, retry=False):
        project_settings.discover(self.httpd.board, self.other, 'codex', te._now())
        return self.request('POST', '/api/projects', {'path': str(self.other), 'mode': 'managed', 'paused': True,
             'expected_revision': project_settings.load(self.httpd.board)['revision'],
             **({'setup_retry': True} if retry else {}),
             **({'setup_answer': answer} if answer else {})})

    def test_managed_selection_prepares_and_adapter_runs_the_existing_tests(self):
        self.add_unittest()
        with mock.patch.object(subprocess, 'run', side_effect=AssertionError('setup executed code')):
            status, _ = self.select_managed()
        self.assertEqual(status, 200)
        raw = json.loads((self.other / 'harmony.json').read_text())
        config = te.parse_config(raw)
        self.assertTrue(config['enabled'])
        suite = config['validation']['test_suites'][0]
        self.assertEqual(suite['project_check']['argv'][:4], ['python3', '-B', '-m', 'unittest'])
        self.assertIsNone(project_setup.adapter_problem(self.other, suite))
        ran = task_evidence.run_suite({'command': te.validation_command(suite), 'project_root': self.other})
        self.assertEqual(ran['exit_code'], 0, ran)
        self.assertIn('test_pass', ran['output'])
        (self.other / 'tests/test_small.py').write_text('import unittest\nclass Small(unittest.TestCase):\n def test_fail(self): self.fail("real failure")\n')
        ran = task_evidence.run_suite({'command': te.validation_command(suite), 'project_root': self.other})
        self.assertNotEqual(ran['exit_code'], 0)
        settings = te.effective_settings(config, {'id': 1, 'scope': {'summary': 'Fix calculation'}, 'acceptance_criteria': ['result correct']})[0]
        offer = te.execution_offer({}, settings, 'digest')
        self.assertIn('python3 -B -m unittest', offer['validation']['commands'][0])
        self.assertNotIn('.workflow', offer['validation']['commands'][0])

    def test_off_and_track_do_not_create_repo_configuration(self):
        self.add_unittest()
        project_settings.discover(self.httpd.board, self.other, 'claude', te._now())
        self.choose('track')
        self.choose('off')
        self.assertFalse((self.other / 'harmony.json').exists())
        self.assertFalse((self.other / '.workflow').exists())

    def test_pause_resume_never_reconfigures_an_existing_managed_workflow(self):
        self.add_unittest(); self.select_managed()
        with mock.patch.object(project_setup, 'prepare', side_effect=AssertionError('pause reconfigured project')):
            self.choose('managed', False)
            self.choose('managed', True)

    def test_existing_settings_reused_byte_for_byte(self):
        self.add_unittest()
        data = {'name': 'preserved', 'execution': {'version': 1, 'correction_ceiling': 1,
                'budget': {'max_minutes': 11}, 'roles': {'writer': {'model': 'custom-model'}},
                'validation': {'test_suites': [{'directory': 'tests', 'pattern': 'test_small.py'}]}}}
        path = self.other / 'harmony.json'
        original = json.dumps(data, indent=4) + '\n'
        path.write_text(original)
        self.select_managed()
        self.select_managed()
        self.assertEqual(path.read_text(), original)

    def test_shared_profile_repair_preserves_settings_and_new_tasks_inherit_it(self):
        self.add_unittest(); self.select_managed()
        path = self.other / 'harmony.json'
        data = json.loads(path.read_text())
        data['custom'] = ['preserved']
        data['execution']['budget'] = {'max_minutes': 13}
        path.write_text(json.dumps(data))
        validation = {**data['execution']['validation'], 'requires': ['environment'],
                      'readiness': [{'kind': 'environment', 'cwd': '.',
                                     'argv': [sys.executable, '-c', 'import unittest']}]}
        original = path.read_bytes()
        with mock.patch.object(subprocess, 'run', side_effect=AssertionError('setup executed a probe')):
            status, response = self.select_managed({'validation': validation,
                  'config_sha': hashlib.sha256(original).hexdigest()})
        self.assertEqual(status, 200, response)
        saved = json.loads(path.read_text())
        self.assertEqual(saved['custom'], data['custom'])
        self.assertEqual(saved['execution']['budget'], {'max_minutes': 13})
        self.assertTrue(project_settings.preference(self.httpd.board, self.other)['paused'])
        for task_id in (140, 999):
            settings = te.effective_settings(te.load_config(self.other),
                {'id': task_id, 'scope': {'summary': 'Fix calculation'}, 'acceptance_criteria': ['Correct result']})[0]
            self.assertEqual(settings['validation'], validation)
        before = path.read_bytes()
        self.select_managed({'validation': validation, 'config_sha': 'stale'})
        self.assertEqual(path.read_bytes(), before)
        self.assertIn('changed', project_settings.preference(self.httpd.board, self.other)['setup']['message'])

    def test_db_setup_reports_missing_contract_and_repair_cannot_omit_fixture(self):
        self.add_unittest()
        (self.other / 'tests/test_small.py').write_text('import sqlalchemy\n# DATABASE_URL postgresql\n')
        check = {'argv': ['python3', '-m', 'pytest', '-q'], 'cwd': '.'}
        suite = project_setup.adapter_suite(check)
        data = {'execution': {'version': 1, 'defaults': True, 'validation': {'test_suites': [suite]}}}
        path = self.other / 'harmony.json'; path.write_text(json.dumps(data))
        # Known DB test filenames are a conservative dependency signal.
        (self.other / 'tests/test_metrics_db.py').write_text('import sqlalchemy\n# postgres database\n')
        project_setup._ensure_adapters(self.other, [suite])
        self.assertIn('disposable_fixture', project_setup.inspect(self.other)['message'])
        original = path.read_bytes()
        self.select_managed({'validation': data['execution']['validation'],
                             'config_sha': hashlib.sha256(original).hexdigest()})
        self.assertEqual(path.read_bytes(), original)
        self.assertIn('disposable_fixture', project_settings.preference(self.httpd.board, self.other)['setup']['message'])

    def test_env_wrapped_native_check_keeps_fixture_for_full_focus_and_collection(self):
        from harmony import worker_readiness as wr
        self.add_unittest()
        (self.other / 'tests/test_small.py').write_text(
            'import os,unittest\nassert os.environ["DATABASE_URL"] == "synthetic-only"\n'
            'class Small(unittest.TestCase):\n def test_pass(self): self.assertEqual(2+2,4)\n')
        native = {'argv': ['env', 'DATABASE_URL=synthetic-only', sys.executable,
                          '-B', '-m', 'unittest', 'discover', '-s', 'tests'], 'cwd': '.'}
        suite = project_setup.adapter_suite(native)
        project_setup._ensure_adapters(self.other, [suite])
        ran = task_evidence.run_suite({'command': te.validation_command(suite), 'project_root': self.other})
        self.assertEqual(ran['exit_code'], 0, ran)
        with mock.patch.dict(os.environ, {'DATABASE_URL': 'unsafe-host-value'}), \
             mock.patch.object(wr, '_run', return_value=0) as run:
            spec = {'project_root': str(self.other), 'paths': [], 'probes': [], 'suites': [suite]}
            with mock.patch.object(wr.Path, 'cwd', return_value=self.other):
                self.assertTrue(wr.inspect(spec, collect=True)['ok'])
            self.assertEqual(run.call_args.args[0][:2], ['env', 'DATABASE_URL=synthetic-only'])
        pytest = {'argv': ['env', 'DATABASE_URL=synthetic-only', 'python3', '-m', 'pytest', '-q'], 'cwd': '.'}
        focused = project_setup.adapter_suite(pytest)
        self.assertIsNotNone(te.focused_validation_command(focused))
        self.assertIn('if focus and (False or', project_setup.adapter_source(pytest))

    def test_interpreter_repair_retains_environment_prefix_and_readiness_contract(self):
        from harmony.worker_readiness import native_argv
        self.add_unittest()
        python = self.other / '.venv/bin/python'
        python.parent.mkdir(parents=True); python.symlink_to(sys.executable)
        native = {'argv': ['env', 'DATABASE_URL=synthetic-only', './stale/bin/python', '-m', 'pytest'], 'cwd': '.'}
        readiness = [{'kind': kind, 'cwd': '.', 'argv': [sys.executable, '-c', 'pass']}
                     for kind in ('environment', 'disposable_fixture')]
        validation = {'test_suites': [project_setup.adapter_suite(native)], 'readiness': readiness,
                      'requires': ['environment', 'disposable_fixture']}
        (self.other / 'harmony.json').write_text(json.dumps({'execution': {
            'version': 1, 'defaults': True, 'budget': {'max_minutes': 13}, 'validation': validation}}))
        with mock.patch.object(project_setup, 'runtime_problem',
                side_effect=lambda root, c: 'stale' if native_argv(c)[0] == './stale/bin/python' else None):
            result = project_setup.prepare(self.other)
        self.assertEqual(result['state'], 'ready', result)
        saved = te.load_config(self.other)['validation']
        self.assertEqual(saved['readiness'], readiness)
        self.assertEqual(saved['requires'], validation['requires'])
        self.assertEqual(saved['test_suites'][0]['project_check']['argv'][:3],
                         ['env', 'DATABASE_URL=synthetic-only', './.venv/bin/python'])

    def test_partial_settings_merge_without_replacing_roles_or_budget(self):
        self.add_unittest()
        original = {'version': 1, 'roles': {'reviewer': {'effort': 'high'}}, 'budget': {'max_minutes': 12}}
        (self.other / 'harmony.json').write_text(json.dumps({'custom': [1], 'execution': original}))
        self.select_managed()
        saved = json.loads((self.other / 'harmony.json').read_text())
        self.assertEqual(saved['custom'], [1])
        for key, value in original.items(): self.assertEqual(saved['execution'][key], value)
        before = (self.other / 'harmony.json').read_bytes()
        self.select_managed()
        self.assertEqual((self.other / 'harmony.json').read_bytes(), before)

    def test_missing_checks_asks_inline_and_answer_finishes_setup(self):
        self.select_managed()
        setup = project_settings.preference(self.httpd.board, self.other)['setup']
        self.assertEqual(setup['state'], 'question')
        self.assertFalse((self.other / 'harmony.json').exists())
        status, _ = self.select_managed({'token': setup['token'], 'command': 'python3 -m pytest -q', 'directory': '.'})
        self.assertEqual(status, 200)
        self.assertEqual(project_setup.inspect(self.other)['state'], 'ready')

    def test_changed_manifest_rejects_stale_answer(self):
        self.select_managed()
        token = project_settings.preference(self.httpd.board, self.other)['setup']['token']
        (self.other / 'package.json').write_text(json.dumps({'scripts': {'test': 'vitest run'}}))
        self.select_managed({'token': token, 'command': 'python3 -m pytest', 'directory': '.'})
        self.assertFalse((self.other / 'harmony.json').exists())
        setup = project_settings.preference(self.httpd.board, self.other)['setup']
        self.assertEqual(setup['state'], 'question')
        self.assertIn('changed', setup['message'])

    def test_pytest_and_frontend_scripts_discovered_without_execution(self):
        backend = self.other / 'backend'; backend.mkdir()
        (backend / 'pyproject.toml').write_text('[tool.pytest.ini_options]\naddopts="-q"\n')
        frontend = self.other / 'frontend'; frontend.mkdir()
        (frontend / 'package.json').write_text(json.dumps({'scripts': {'test': 'vitest run'}}))
        self.select_managed()
        checks = project_setup.inspect(self.other)['checks']
        self.assertEqual(len(checks), 2)
        self.assertTrue(any('pytest' in c and 'backend' in c for c in checks))
        self.assertTrue(any('npm run test' in c and 'frontend' in c for c in checks))

    def test_root_test_script_is_reused_without_duplicate_workspace_runs(self):
        (self.other / 'package.json').write_text(json.dumps({'scripts': {'test': 'npm test --workspaces'}}))
        child = self.other / 'frontend'; child.mkdir()
        (child / 'package.json').write_text(json.dumps({'scripts': {'test': 'vitest run'}}))
        result = project_setup.prepare(self.other)
        self.assertEqual(result['state'], 'error')
        self.assertIn('environment', result['message'])
        self.assertEqual(result['checks'], ['npm run test'])

    def test_multiple_lockfiles_ask_and_invalid_config_is_preserved(self):
        (self.other / 'package.json').write_text(json.dumps({'scripts': {'test': 'vitest run'}}))
        (self.other / 'pnpm-lock.yaml').write_text('')
        (self.other / 'yarn.lock').write_text('')
        self.select_managed()
        setup = project_settings.preference(self.httpd.board, self.other)['setup']
        self.assertEqual(len(setup['choices']), 2)
        self.select_managed({'token': setup['token'], 'command': 'pnpm run test', 'directory': '.'})
        self.assertEqual(project_setup.inspect(self.other)['state'], 'error')
        self.assertIn('environment', project_setup.inspect(self.other)['message'])
        (self.other / 'harmony.json').write_text('{broken')
        self.select_managed()
        self.assertEqual((self.other / 'harmony.json').read_text(), '{broken')
        self.assertEqual(project_settings.preference(self.httpd.board, self.other)['setup']['state'], 'error')

    def test_changed_adapter_fails_readiness_and_cannot_be_silently_replaced(self):
        self.add_unittest(); self.select_managed()
        suite = te.load_config(self.other)['validation']['test_suites'][0]
        path = self.other / suite['directory'] / suite['pattern']
        path.write_text('import unittest\n')
        self.assertIn('changed', project_setup.adapter_problem(self.other, suite))
        self.select_managed()
        self.assertEqual(path.read_text(), 'import unittest\n')

    def test_setup_retry_migrates_both_stock_versions_and_preserves_the_profile_and_pause(self):
        self.add_unittest()
        self.select_managed()
        config_path = self.other / 'harmony.json'
        data = json.loads(config_path.read_text())
        data['execution']['validation']['test_suites'][0]['freshness'] = {'external': {'mode': 'mutable'}}
        config_path.write_text(json.dumps(data))
        original = config_path.read_bytes()
        suite = te.load_config(self.other)['validation']['test_suites'][0]
        check = suite['project_check']
        path = self.other / suite['directory'] / suite['pattern']
        before = project_settings.preference(self.httpd.board, self.other)
        for version in ({'legacy': True}, {'append_focus': True}):
            with self.subTest(version=version):
                source = project_setup.adapter_source(check, **version)
                path.write_text(source)
                status, body = self.request('GET', '/api/projects')
                self.assertEqual(status, 200)
                row = next(p for p in json.loads(body)['projects'] if p['path'] == str(self.other))
                self.assertEqual(row['setup']['state'], 'migration')
                self.assertEqual(path.read_text(), source)
                with mock.patch.object(subprocess, 'run', side_effect=AssertionError('migration executed code')):
                    status, _ = self.select_managed(retry=True)
                self.assertEqual(status, 200)
                self.assertEqual(path.read_text(), project_setup.adapter_source(check))
                self.assertEqual(config_path.read_bytes(), original)
                after = project_settings.preference(self.httpd.board, self.other)
                self.assertTrue(after['paused'])
                self.assertEqual(after['stop_generation'], before['stop_generation'])
                self.assertEqual(after['setup']['state'], 'ready')

    def test_setup_retry_preserves_an_edited_legacy_wrapper_and_leaves_other_wrappers_alone(self):
        self.add_unittest()
        self.select_managed()
        config_path = self.other / 'harmony.json'
        data = json.loads(config_path.read_text())
        suites = data['execution']['validation']['test_suites']
        other = project_setup.adapter_suite({'argv': ['python3', '-m', 'unittest', 'discover'], 'cwd': '.'})
        suites.append(other)
        config_path.write_text(json.dumps(data))
        originals = []
        for suite, edit in zip(suites, ('', '# local change\n')):
            path = self.other / suite['directory'] / suite['pattern']
            content = project_setup.adapter_source(suite['project_check'], append_focus=True) + edit
            path.write_text(content)
            originals.append((path, content))
        self.assertIn('changed', project_setup.adapter_problem(self.other, other))
        self.select_managed(retry=True)
        for path, content in originals:
            self.assertEqual(path.read_text(), content)
        self.assertIn('preserved', project_settings.preference(self.httpd.board, self.other)['setup']['message'])

    def test_missing_generated_adapter_is_restored_without_rewriting_settings(self):
        self.add_unittest(); self.select_managed()
        config_path = self.other / 'harmony.json'
        original = config_path.read_bytes()
        suite = te.load_config(self.other)['validation']['test_suites'][0]
        path = self.other / suite['directory'] / suite['pattern']
        path.unlink()
        self.select_managed()
        self.assertIsNone(project_setup.adapter_problem(self.other, suite))
        self.assertEqual(config_path.read_bytes(), original)

    def test_native_check_reuses_unchanged_evidence_but_reruns_after_source_changes(self):
        self.add_unittest(); self.select_managed()
        ticket = {'id': 5, 'title': 'Fix calculation', 'scope': {'summary': 'Calculation fix'},
                  'acceptance_criteria': ['Calculation is correct']}
        settings = te.effective_settings(te.load_config(self.other), ticket)[0]
        plan = task_evidence.derive(ticket, settings, self.other)
        board = te.store.Board(self.workflow, self.other, runs_dir=self.runs, board_root=self.repo)
        tree = ['one']
        manifest = {'base': 'base', 'files': {'source.py': '100644 one'}}
        with mock.patch.object(task_evidence, 'FINGERPRINT', lambda root: tree[0]), \
             mock.patch.object(task_evidence, 'RUNTIME', lambda root, settings: 'runtime'), \
             mock.patch.object(task_evidence, 'MANIFEST', lambda board, task_id: manifest), \
             mock.patch.object(task_evidence, 'RUN_SUITE', return_value={'exit_code': 0, 'output': 'Ran 1 test in 0.1s\n\nOK\n'}) as run:
            first = task_evidence.collect(board, 5, 'w1', plan, settings, {}, lock_fd=None, now='now')
            same = task_evidence.collect(board, 5, 'w1', plan, settings, first['results'], lock_fd=None, now='now')
            self.assertEqual(len(same['reused']), 1)
            tree[0] = 'two'; manifest['files']['source.py'] = '100644 two'
            changed = task_evidence.collect(board, 5, 'w1', plan, settings, first['results'], lock_fd=None, now='now')
            self.assertEqual(len(changed['metrics']['executed']), 1)
            self.assertEqual(run.call_count, 2)

    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_unresolved_validation_needs_no_manual_settings_form(self):
        self.select_managed()
        responses = ui.payloads([], [ui.card(17, 'Next')])
        responses['/api/setup'] = {'body': ui.setup_body(dismissed=True)}
        responses['/api/projects'] = {'body': project_settings.view(self.httpd.board)}
        shots = ui.CompanionPage.page(self, '#kanban', responses, [
            {'click': '#setup-open'},
            {'waitFor': "!!document.querySelector('.settings-project')"},
            {'eval': "if (document.querySelector('.project-check-choice') || "
                     "/Test command|Run from|Use these checks/.test(document.querySelector('#settings-projects').textContent)) "
                     "throw Error('manual validation form visible')"},
            {'snapshot': 'settings'}])
        self.assertEqual(shots['settings']['requests'], [])


class PreparedWorkflow(WorkerFixture):
    def test_agent_prepared_checks_are_run_under_one_exact_approval(self):
        self.exercise_agent_check(expected_sum=4)

    def test_failing_agent_prepared_check_prevents_completion(self):
        self.exercise_agent_check(expected_sum=5)

    def exercise_agent_check(self, expected_sum):
        (self.repo / '.git').mkdir(exist_ok=True)
        checks = self.repo / 'spec'
        checks.mkdir()
        (checks / 'test_math.py').write_text('import unittest\nclass Math(unittest.TestCase):\n'
                                            f' def test_sum(self): self.assertEqual(2+2,{expected_sum})\n')
        self.httpd._execution_config = None
        self.write(todo_ticket(title='Calculate a sum', granted=False,
                               acceptance_criteria=['The sum is correct']))
        revision = self.ticket(5)['board']['revision']
        review = '/api/tasks/5/managed-review/'
        terms = {'expected_revision': revision, 'intent': 'start'}
        self.assertEqual(self.call('POST', review + 'preview', terms)[0], 409)
        route = '/api/tasks/5/definition/prepare'
        request = {'expected_revision': revision, 'project_path': str(self.repo),
                   'validation_checks': [{'argv': ['python3', '-B', '-m', 'unittest', 'discover', '-s', 'spec'], 'cwd': '.'}]}
        self.assertEqual(self.call('POST', route, {**request, 'validation_checks': []})[0], 409)
        self.assertFalse((self.repo / 'harmony.json').exists())
        status, prepared = self.call('POST', route, request)
        self.assertEqual(status, 200, prepared)
        self.assertFalse(prepared['grants_execution'])
        status, shown = self.call('POST', review + 'preview', terms)
        self.assertEqual(status, 200, shown)
        self.assertEqual(shown['offer']['validation']['commands'], prepared['validation']['commands'])
        self.assertEqual(prepared['validation']['commands'], ['python3 -B -m unittest discover -s spec'])
        self.assertFalse(self.launches)
        config = (self.repo / 'harmony.json').read_bytes()
        self.call('POST', route, {**request, 'validation_checks': [{'argv': ['false'], 'cwd': '.'}]})
        self.assertEqual((self.repo / 'harmony.json').read_bytes(), config)
        for _ in range(2):
            status, result = self.call('POST', review + 'approve', {**terms, 'review_token': shown['review_token']})
            self.assertEqual(status, 200, result)
        self.assertEqual(len(self.launches), 1)
        invoke, calls = self.genuine()
        with mock.patch.object(task_evidence, 'FINGERPRINT', return_value='tree'), \
             mock.patch.object(task_evidence, 'RUNTIME', return_value='runtime'), \
             mock.patch.object(task_evidence, 'MANIFEST', return_value=None):
            state = self.work(invoke)
        if expected_sum != 4:
            self.assertNotEqual(state, 'awaiting_gate')
            self.assertNotEqual(self.ticket(5)['status'], 'DONE')
            self.assertTrue(any(r['state'] == 'failed' for r in self.ledger()['validation_evidence'].values()))
            return
        self.assertEqual(state, 'awaiting_gate', self.ledger()['active'])
        self.assertEqual([s['role'] for s in calls], ['writer', 'reviewer'])
        results = self.ledger()['validation_evidence']
        self.assertTrue(results)
        self.assertTrue(all(row['state'] == 'passed' and row['tests'] for row in results.values()))

    def test_automatically_prepared_settings_drive_the_actual_managed_harness(self):
        (self.repo / '.git').mkdir(exist_ok=True)
        (self.repo / 'tests').mkdir(exist_ok=True)
        (self.repo / 'tests/test_math.py').write_text('import unittest\nclass Math(unittest.TestCase):\n def test_sum(self): self.assertEqual(2+2,4)\n')
        result = project_setup.prepare(self.repo)
        self.assertEqual(result['state'], 'ready', result)
        self.httpd._execution_config = None
        self.write(todo_ticket(title='Fix calculation', scope={'summary': 'Calculation fix'},
                               acceptance_criteria=['The calculation is correct', 'The project checks pass']))
        self.assertEqual(self.start()[1]['outcome'], 'dispatched')
        invoke, calls = self.genuine()
        with mock.patch.object(task_evidence, 'FINGERPRINT', return_value='tree'), \
             mock.patch.object(task_evidence, 'RUNTIME', return_value='runtime'), \
             mock.patch.object(task_evidence, 'MANIFEST', return_value=None):
            state = self.work(invoke)
        self.assertEqual(state, 'awaiting_gate', self.ledger()['active'])
        self.assertEqual([s['role'] for s in calls], ['writer', 'reviewer'])
        evidence = self.ledger()['validation_evidence']
        self.assertTrue(evidence)
        self.assertTrue(all(row['state'] == 'passed' for row in evidence.values()))

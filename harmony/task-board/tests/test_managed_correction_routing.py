"""Real adapters and static environments, plus simulated managed-worker recovery. No model calls."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from harmony import project_setup, task_evidence, task_recovery
from test_unattended_queue import Simulated, PASS, DEFECT, te


COLLECTION = """==================================== ERRORS ====================================
___________ ERROR collecting tests/test_sdk.py ___________
ImportError while importing test module 'tests/test_sdk.py'.
tests/test_sdk.py:17: in <module>
    import missing_external_sdk
E   ModuleNotFoundError: No module named 'missing_external_sdk'
=========================== short test summary info ============================
ERROR tests/test_sdk.py
!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
1 error in 0.66s
"""


class NativeChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / '.git').mkdir()

    def environment(self, name, sdk='1.5.0'):
        env = self.root / name
        (env / 'bin').mkdir(parents=True)
        (env / 'bin/python').symlink_to(sys.executable)
        (env / 'pyvenv.cfg').write_text('home = fixture\n')
        for package, version in [('pytest', '9.0'), ('example-sdk', sdk)]:
            meta = env / f'lib/python3.11/site-packages/{package}-{version}.dist-info/METADATA'
            meta.parent.mkdir(parents=True)
            meta.write_text(f'Name: {package}\nVersion: {version}\n')
        return env

    def project(self):
        (self.root / 'pyproject.toml').write_text('[project]\ndependencies=["example-sdk==1.5.0"]\n[tool.pytest.ini_options]\n')

    def test_discovery_selects_the_only_environment_matching_project_pins(self):
        self.project()
        self.environment('.venv', sdk='0.84.0')
        self.environment('venv')
        with mock.patch.object(subprocess, 'run', side_effect=AssertionError('static discovery ran a process')):
            checks, choices, _ = project_setup.discover(self.root)
        self.assertEqual(choices, [])
        self.assertEqual(checks[0]['argv'][0], './venv/bin/python')
        wrong = {**checks[0], 'argv': ['./.venv/bin/python', '-m', 'pytest', '-q']}
        self.assertIn('example-sdk==1.5.0', project_setup.runtime_problem(self.root, wrong))

    def test_ambiguous_valid_environments_require_a_choice(self):
        self.project()
        self.environment('.venv'); self.environment('venv')
        found = project_setup.inspect(self.root)
        self.assertEqual(found['state'], 'question')
        self.assertEqual(len(found['choices']), 2)
        self.assertFalse((self.root / 'harmony.json').exists())

    def test_explicit_preparation_repairs_stale_native_profile_and_preserves_other_terms(self):
        self.project(); self.environment('.venv', sdk='0.84.0'); self.environment('venv')
        _, suite, _ = self.adapter(['./.venv/bin/python', '-m', 'pytest', '-q'])
        frontend = project_setup.adapter_suite({'argv': ['npm', 'run', 'test'], 'cwd': 'frontend'})
        data = {'execution': {'version': 1, 'correction_ceiling': 2, 'budget': {'max_minutes': 7},
                              'roles': {'writer': {'model': 'custom-model'}},
                              'validation': {'test_suites': [suite, frontend],
                                             # The synthetic native environment is an explicit readiness obligation.
                                             'readiness': [{'kind': 'environment', 'cwd': '.',
                                                            'argv': [sys.executable, '-c', 'import sys; assert sys.version_info.major == 3']}]}}}
        path = self.root / 'harmony.json'; path.write_text(json.dumps(data))
        original = path.read_bytes()
        self.assertEqual(project_setup.inspect(self.root)['state'], 'detected')
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(project_setup.prepare(self.root)['state'], 'ready')
        saved = json.loads(path.read_text())['execution']
        for key in ('roles', 'budget', 'correction_ceiling'):
            self.assertEqual(saved[key], data['execution'][key])
        self.assertEqual(saved['validation']['test_suites'][0]['project_check']['argv'][0], './venv/bin/python')
        self.assertEqual(saved['validation']['test_suites'][1], frontend)
        self.assertEqual(saved['validation']['readiness'], data['execution']['validation']['readiness'])

    def test_new_setup_has_a_time_budget_and_existing_terms_are_preserved(self):
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_small.py').write_text('import unittest\n')
        self.assertEqual(project_setup.prepare(self.root)['state'], 'ready')
        path = self.root / 'harmony.json'
        data = json.loads(path.read_text())
        self.assertEqual(data['execution']['budget'], {'max_minutes': 20})
        del data['execution']['budget']
        path.write_text(json.dumps(data))
        before = path.read_bytes()
        project_setup.prepare(self.root)
        self.assertEqual(path.read_bytes(), before)

    def adapter(self, argv, *, legacy=False):
        check = {'argv': argv, 'cwd': '.'}
        suite = project_setup.adapter_suite(check)
        path = self.root / suite['directory'] / suite['pattern']
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(project_setup.adapter_source(check, legacy=legacy))
        return check, suite, path

    def test_actual_generated_wrapper_preserves_environment_failure_and_real_defects(self):
        for legacy in (False, True):
            for native, expected in [(COLLECTION, task_recovery.RUNTIME),
                                     ('FAIL: test_math (m.T)\nAssertionError: 2 != 3\nRan 1 test in 0.1s\nFAILED (failures=1)\n', task_recovery.CODE_DEFECT)]:
                check, suite, path = self.adapter([sys.executable, '-c', f'print({native!r}); raise SystemExit(2)'], legacy=legacy)
                run = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', suite['directory'],
                                      '-p', suite['pattern']], cwd=self.root, capture_output=True, text=True)
                # Merge the streams as the managed runner does.
                output = run.stdout + run.stderr
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(task_recovery.suite_failure_class(output, self.root), expected, output)
                path.unlink()

    def test_mixed_or_project_owned_import_failures_remain_code_defects(self):
        self.assertEqual(task_recovery.suite_failure_class(COLLECTION + '\nFAILED tests/test_math.py - AssertionError\n', self.root), task_recovery.CODE_DEFECT)
        (self.root / 'missing_external_sdk.py').write_text('')
        self.assertEqual(task_recovery.suite_failure_class(COLLECTION, self.root), task_recovery.CODE_DEFECT)

    def test_focus_runner_uses_selected_interpreter_and_refuses_escaping_selectors(self):
        (self.root / 'tests').mkdir()
        fake = self.root / 'python'
        fake.write_text(f'#!{sys.executable}\nimport sys\nprint("native arguments:", sys.argv[1:])\n')
        fake.chmod(0o755)
        check, suite, path = self.adapter(['./python', '-m', 'pytest', '-q'])
        run = subprocess.run([sys.executable, '-B', str(path), '--focus', 'tests/test_score.py::test_empty'],
                             cwd=self.root, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("'-m', 'pytest', '-q', 'tests/test_score.py::test_empty'", run.stdout)
        for selector in ('../outside.py', 'tests/../../outside.py', '--override-ini=x'):
            run = subprocess.run([sys.executable, '-B', str(path), '--focus', selector], cwd=self.root, capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertNotIn('native arguments:', run.stdout)
        settings = te.effective_settings(te.parse_config({'execution': {'version': 1, 'validation': {'test_suites': [suite]}}}), {'id': 5})[0]
        self.assertIn(f'Bash({te.focused_validation_command(suite)}:*)', te.permission_args('writer', settings))

    def test_environment_metadata_invalidates_validation_identity(self):
        self.project(); env = self.environment('venv')
        check, suite, _ = self.adapter(['./venv/bin/python', '-m', 'pytest', '-q'])
        settings = {'validation': {'test_suites': [suite]}}
        before = task_evidence.runtime_identity(self.root, settings)
        self.assertIsNotNone(before)
        (env / 'lib/python3.11/site-packages/pytest-9.0.dist-info/METADATA').write_text('Name: pytest\nVersion: 9.1\n')
        self.assertNotEqual(before, task_evidence.runtime_identity(self.root, settings))

    def test_only_stock_legacy_adapters_are_upgraded(self):
        check, suite, path = self.adapter([sys.executable, '-m', 'pytest', '-q'], legacy=True)
        self.assertIsNone(project_setup._ensure_adapters(self.root, [suite]))
        self.assertEqual(path.read_text(), project_setup.adapter_source(check))
        path.write_text('# user edited\n')
        self.assertIn('preserved', project_setup._ensure_adapters(self.root, [suite]))
        self.assertEqual(path.read_text(), '# user edited\n')

    def test_readiness_reports_stale_selected_dependencies_before_execution(self):
        self.project(); self.environment('.venv', sdk='0.84.0')
        _, suite, _ = self.adapter(['./.venv/bin/python', '-m', 'pytest', '-q'])
        settings = {'roles': {r: {'provider': 'claude'} for r in te.ROLES}, 'validation': {'test_suites': [suite]}}
        with mock.patch.object(subprocess, 'run', side_effect=AssertionError('readiness executed project code')):
            checks = te.environment_probe(self.root, settings)
        failure = next(c for c in checks if c['id'].startswith('suite:'))
        self.assertEqual(failure['state'], 'problem')
        self.assertIn('example-sdk==1.5.0', failure['detail'])

    def test_new_native_offers_get_a_budget_without_expanding_existing_claims(self):
        _, suite, _ = self.adapter([sys.executable, '-m', 'pytest', '-q'])
        config = te.parse_config({'execution': {'version': 1, 'validation': {'test_suites': [suite]}}})
        offered = te.effective_settings(config, {'id': 5})[0]
        self.assertEqual(offered['budget'], {'max_minutes': 20})
        self.assertEqual(offered['correction_ceiling'], te.DEFAULT_CEILING)
        old = te.effective_settings(config, {'id': 5}, claim={'default_ceiling': 2, 'settings': {}})[0]
        self.assertNotIn('budget', old)
        self.assertEqual(old['correction_ceiling'], 2)
        approved = te.effective_settings(config, {'id': 5}, claim={'default_ceiling': 3, 'settings': offered})[0]
        self.assertEqual(approved['budget'], offered['budget'])


class ValidatorProgress(Simulated):
    def run_suite(self, spec):
        self.suite_runs.append(spec)
        output = self.suite_outputs.pop(0) if self.suite_outputs else PASS
        return {'exit_code': int('FAILED' in output or 'ERROR' in output), 'output': output, 'error': None}

    def test_repeated_validator_failure_stops_before_spending_second_correction(self):
        self.configure({'execution': {'version': 1, 'correction_ceiling': 2, 'unattended': self.limits}})
        self.suite_outputs = [DEFECT, DEFECT, DEFECT]
        self.queued(5, acceptance_criteria=['calculation is correct'])
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), 'review_failed')
        self.assertEqual([c['role'] for c in calls], ['writer', 'correction'])
        self.assertEqual(self.ticket(5)['blocker']['reason'], te.REPEAT_BLOCKED)
        self.assertEqual(len(self.suite_runs), 2)

    def test_environment_failure_uses_validation_retries_without_any_correction_or_reviewer(self):
        # The exact structural failure of #137: pytest collection hidden by a unittest subprocess assertion.
        wrapped = COLLECTION + '\nFAIL: test_existing_project_checks (test_project_a123.ProjectChecks.test_existing_project_checks)\nAssertionError: 2 != 0 : Existing project check failed\n\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n'
        self.suite_outputs = [wrapped] * 3
        self.queued(5, acceptance_criteria=['calculation is correct'])
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), 'stopped')
        self.assertEqual([c['role'] for c in calls], ['writer'])
        self.assertEqual(len(self.suite_runs), 3)
        row = self.ledger()['active']
        self.assertEqual(row['recovery']['validation_retries'], 2)
        events = [e for e in row['recovery']['events'] if e['kind'] in ('validation_retry', 'escalation')]
        self.assertEqual(len(events), 3)
        self.assertTrue(all(e.get('classification') == task_recovery.RUNTIME for e in events), events)

    def test_a_changed_native_failure_in_the_same_test_is_progress(self):
        self.configure({'execution': {'version': 1, 'correction_ceiling': 2, 'unattended': self.limits}})
        self.suite_outputs = [DEFECT.replace('FAIL:', 'AssertionError: first defect\nFAIL:'),
                              DEFECT.replace('FAIL:', 'AssertionError: different defect\nFAIL:'), PASS]
        self.queued(5, acceptance_criteria=['calculation is correct'])
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([c['role'] for c in calls], ['writer', 'correction', 'correction', 'reviewer'])

    def test_changed_runtime_allows_another_attempt_instead_of_false_no_progress(self):
        self.configure({'execution': {'version': 1, 'correction_ceiling': 2, 'unattended': self.limits}})
        self.suite_outputs = [DEFECT, DEFECT, PASS]
        runtime = {'id': 'first-runtime'}
        def reply(n, spec):
            from test_task_kickoff import default_reply
            if spec['role'] == 'correction':
                runtime['id'] = 'new-runtime'
            return default_reply()(n, spec)
        with mock.patch.object(task_evidence, 'RUNTIME', lambda root, settings: runtime['id']):
            self.queued(5, acceptance_criteria=['calculation is correct'])
            invoke, calls = self.genuine(reply)
            self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([c['role'] for c in calls], ['writer', 'correction', 'correction', 'reviewer'])

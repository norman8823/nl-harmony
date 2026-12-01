"""Focused adapters narrow selection without changing canonical validation or permissions."""
import contextlib
import io
import os
import subprocess
import sys
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from harmony import project_setup as setup


class FocusedAdapterTests(unittest.TestCase):
    def test_selectors_replaced_options_environment_and_canonical_preserved(self):
        argv = ['env', 'DATABASE_URL=fixture-only', './venv/bin/python', '-m', 'pytest',
                '-q', 'tests/', 'tests/test_old.py::test_a', '-m', 'integration', '-k', 'safe',
                '-p', 'no:cacheprovider', '--ignore', 'tests/test_excluded.py', '-c', 'tests/config.ini',
                '-o', 'addopts=', '--tb=short', '--', 'tests/test_other.py']
        check = {'argv': argv, 'cwd': 'app'}
        expected = argv[:5] + ['-q', '-m', 'integration', '-k', 'safe', '-p', 'no:cacheprovider',
                   '--ignore', 'tests/test_excluded.py', '-c', 'tests/config.ini', '-o', 'addopts=', '--tb=short']
        self.assertEqual(setup._focused_argv(check), expected)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'app/tests').mkdir(parents=True)
            ns = {'__file__': str(root/'.workflow/managed-checks/test_check.py'), '__name__': 'adapter'}
            exec(setup.adapter_source(check), ns)
            with mock.patch('subprocess.run', return_value=mock.Mock(returncode=0)) as run, contextlib.redirect_stdout(io.StringIO()):
                ns['run'](['tests/test_new.py::test_b'])
                self.assertEqual(run.call_args.args[0], expected+['tests/test_new.py::test_b'])
                self.assertEqual(run.call_args.kwargs['cwd'], (root/'app').resolve())
                ns['run']()
                self.assertEqual(run.call_args.args[0], argv)

    def test_unknown_semantics_and_unsafe_focus_refused_before_execution(self):
        for suffix in (['--plugin-option', 'tests/value'], ['--pyargs', 'tests'], ['-m']):
            check = {'argv': ['python3', '-m', 'pytest', *suffix], 'cwd': '.'}
            self.assertIsNone(setup._focused_argv(check))
            ns = {'__file__': '/tmp/example/.workflow/managed-checks/test_x.py', '__name__': 'adapter'}
            exec(setup.adapter_source(check), ns)
            with mock.patch('subprocess.run') as run:
                with self.assertRaises(ValueError): ns['run'](['tests/test_ok.py'])
                run.assert_not_called()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root/'tests').mkdir(); (root/'tests/link.py').symlink_to('/tmp/outside.py')
            check = {'argv': ['python3', '-m', 'pytest', 'tests/'], 'cwd': '.'}
            ns = {'__file__': str(root/'.workflow/managed-checks/test_x.py'), '__name__': 'adapter'}
            exec(setup.adapter_source(check), ns)
            for focus in ('tests/../outside.py', 'tests/link.py', '/tmp/other.py', '--version'):
                with mock.patch('subprocess.run') as run:
                    with self.assertRaises(ValueError): ns['run']([focus])
                    run.assert_not_called()
        self.assertIsNone(setup._focused_argv({'argv': ['npm','test'], 'cwd': '.'}))

    def test_stock_upgrade_only_and_legacy_source_unchanged(self):
        check = {'argv': ['python3', '-m', 'pytest', '-q', 'tests/'], 'cwd': '.'}
        suite = setup.adapter_suite(check)
        for old in (setup.adapter_source(check, append_focus=True), setup.adapter_source(check, legacy=True)):
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp); directory=root/setup.CHECKS; directory.mkdir(parents=True)
                path=directory/suite['pattern']; path.write_text(old)
                self.assertIsNone(setup._ensure_adapters(root,[suite]))
                self.assertEqual(path.read_text(), setup.adapter_source(check))
                path.write_text(old+'\n# human edit\n')
                self.assertIsNotNone(setup._ensure_adapters(root,[suite]))
                self.assertEqual(path.read_text(), old+'\n# human edit\n')

    def test_real_pytest_focus_excludes_unrelated_failure_canonical_still_fails(self):
        interpreter = os.environ.get('HARMONY_TEST_PYTEST_PYTHON')
        if not interpreter and importlib.util.find_spec('pytest'):
            interpreter = sys.executable
        if not interpreter:
            self.skipTest('pytest interpreter not available')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); tests=root/'tests'; tests.mkdir()
            (tests/'test_wanted.py').write_text('def test_wanted(): assert True\n')
            (tests/'test_unrelated.py').write_text('def test_unrelated(): assert False, "UNRELATED_SENTINEL"\n')
            check={'argv':[interpreter, '-m', 'pytest', '-q', 'tests/', '-p', 'no:cacheprovider'], 'cwd':'.'}
            suite=setup.adapter_suite(check)
            self.assertIsNone(setup._ensure_adapters(root,[suite]))
            path=root/suite['directory']/suite['pattern']
            env={k:v for k,v in os.environ.items() if k not in ('PYTHONPATH','PYTEST_ADDOPTS','PYTEST_PLUGINS')}
            env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTHONDONTWRITEBYTECODE='1')
            focused=subprocess.run([sys.executable,'-B',str(path),'--focus','tests/test_wanted.py'],
                                   cwd=root,env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(focused.returncode,0,focused.stdout+focused.stderr)
            self.assertIn('1 passed',focused.stdout)
            full=subprocess.run([sys.executable,'-B','-m','unittest','discover','-s',suite['directory'],
                                 '-p',suite['pattern']],cwd=root,env=env,capture_output=True,text=True,timeout=30)
            self.assertNotEqual(full.returncode,0)
            self.assertIn('UNRELATED_SENTINEL',full.stdout)
            self.assertIn('1 failed, 1 passed',full.stdout)

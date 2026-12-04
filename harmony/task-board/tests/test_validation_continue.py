"""Continue after a real managed check exhausted retries on pre-#240 log fingerprints."""
import copy
import hashlib
import subprocess
from unittest import mock

from test_chat_execution import ChatFixture
from test_task_kickoff import todo_ticket, default_reply, ok_probe
from harmony import task_evidence, task_transition, task_execution as te


def fingerprint_with_logs(root):
    """Reproduce the old inclusion of real generated logs, without depending on Git HEAD."""
    digest = hashlib.sha256(task_evidence.checkout_fingerprint(root).encode())
    for path in sorted((root / '.workflow/executions').glob('*/*.log')):
        digest.update(str(path.relative_to(root)).encode() + path.read_bytes())
    return digest.hexdigest()


class ValidationContinue(ChatFixture):
    def setUp(self):
        super().setUp()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'core.excludesFile', '/dev/null'], check=True)
        (self.repo / 'tests').mkdir(exist_ok=True)
        self.suite = self.repo / 'tests/test_widget.py'
        self.write_check('pass')
        self.configure({'execution': {'version': 1, 'validation': {'test_suites': [
            {'directory': 'tests', 'pattern': 'test_widget.py', 'proves': {'AC1': ['Check.test_offline']}}]},
            'budget': {'max_minutes': 20}, 'unattended': {'validation_retries': 2, 'recovery_retries': 2}}})
        self.write(todo_ticket(granted=False))
        self.decide(self.offer())
        invoke, calls = self.genuine(default_reply())
        with mock.patch.object(te, 'RECOVERY_BACKOFF_S', 0), \
                mock.patch.object(task_evidence, 'FINGERPRINT', fingerprint_with_logs):
            self.assertEqual(self.work(invoke), 'stopped')
        self.assertEqual([c['role'] for c in calls], ['writer'])
        te.sync_workflow_placement(self.board_obj(), 5, [], te._now())
        self.before = copy.deepcopy(self.ledger())
        self.assertEqual(self.before['active']['recovery']['validation_retries'], 2)
        self.assertIn('checkout changed while validation ran', self.before['active']['reason'])

    def write_check(self, body):
        self.suite.write_text('import unittest\nfrom pathlib import Path\nclass Check(unittest.TestCase):\n'
                              ' def test_offline(self):\n  ' + body + '\n')

    def resume(self, **kwargs):
        return task_transition.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
            actor='test', now=te._now(), probe=ok_probe, launch=True, **kwargs)

    def test_explicit_continue_validates_then_reviews_once_without_reimplementing(self):
        with mock.patch.object(task_evidence, 'RUN_SUITE', wraps=task_evidence.run_suite) as checks:
            result = self.resume()
        self.assertTrue(result['dispatch'], result)
        self.assertEqual(checks.call_count, 1)
        after = self.ledger()
        old, new = self.before['active'], after['active']
        self.assertEqual(new['authorization'], old['authorization'])
        self.assertEqual(new['settings'], old['settings'])
        self.assertEqual(new['attempts'], old['attempts'])
        for key in ('validation_retries', 'recovery_retries'):
            self.assertEqual(new['recovery'][key], old['recovery'][key])
        self.assertEqual(new['recovery']['events'][:len(old['recovery']['events'])], old['recovery']['events'])
        self.assertEqual(after['validation_runs'][:-1], self.before['validation_runs'])
        self.assertEqual(after['validation_runs'][-1]['outcome'], 'passed')
        self.assertFalse(self.resume()['dispatch'])
        self.assertTrue(self.fake_dispatch(self.board_obj(), 5, result['workflow_id']))
        self.assertFalse(self.fake_dispatch(self.board_obj(), 5, result['workflow_id']))
        invoke, calls = self.genuine(default_reply())
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([c['role'] for c in calls], ['reviewer'])
        self.assertFalse(self.resume()['dispatch'])

    def test_resolved_stop_is_history_not_a_current_concern(self):
        import store
        ticket = self.ticket(5)
        original = copy.deepcopy(ticket)
        gate = {'source': 'board', 'value': self.before['active']['reason']}
        next_action = {'source': 'board', 'value': 'Continue'}
        self.assertTrue(store.blocker_row(ticket, 'Blocked', gate, next_action)['shown'])
        ticket['status'] = 'DONE'
        self.assertFalse(store.blocker_row(ticket, 'Done', gate, next_action)['shown'])
        self.assertEqual(self.ticket(5), original)
        self.assertEqual(self.ledger(), self.before)

    def test_failing_check_remains_held_without_dispatch(self):
        self.write_check('self.fail("repair the local check")')
        result = self.resume()
        self.assertFalse(result['dispatch'], result)
        self.assertIn('workflow remains blocked', result['message'])
        self.assertEqual(self.ledger(), self.before)

    def test_checkout_mutation_during_passing_check_remains_held(self):
        self.write_check('Path("source.py").write_text("changed")')
        result = self.resume()
        self.assertFalse(result['dispatch'], result)
        self.assertIn('workflow remains blocked', result['message'])
        self.assertEqual(self.ledger(), self.before)

    def test_automatic_continue_does_not_grant_an_extra_retry(self):
        with mock.patch.object(task_evidence, 'RUN_SUITE') as checks:
            self.assertFalse(self.resume(automatic=True)['dispatch'])
        checks.assert_not_called()
        self.assertEqual(self.ledger(), self.before)

    def test_scope_permission_hold_still_requires_resolution(self):
        ledger = te.Ledger(self.workflow, 5)
        with ledger.locked():
            doc = ledger.load()
            active = doc['active']
            active['recovery'] = te._recovery_event(active, 'decision', 'Additional access required', te._now(),
                run_id=active['attempts'][-1]['run_id'], diagnosis={
                    'class': 'scope_permission_decision', 'reason': 'Additional access required',
                    'decision_needed': 'Authorize additional access', 'evidence': []})
            ledger.write(doc)
        before = self.ledger()
        with mock.patch.object(task_evidence, 'RUN_SUITE') as checks:
            result = self.resume()
        self.assertFalse(result['dispatch'], result)
        self.assertIn('resolve the recorded blocker', result['message'])
        checks.assert_not_called()
        self.assertEqual(self.ledger(), before)

    def test_continue_button_clears_investigating_after_held_and_passing_checks(self):
        import time
        from test_companion_ui import CHROME, run_browser
        if not CHROME:
            self.skipTest('Chrome required for local Continue button')
        for path, body in (('/api/tour', {'status': 'skipped'}), ('/api/setup', {'dismissed': True})):
            self.assertEqual(self.call('POST', path, body)[0], 200)
        selector = '[data-focus-key="environment-recovery-5"]'
        self.write_check('self.fail("repair the local check")')
        real_run = task_evidence.run_suite
        def slow_check(spec):
            time.sleep(.5)
            return real_run(spec)
        with mock.patch.object(task_evidence, 'RUN_SUITE', side_effect=slow_check):
            result = run_browser(self, origin=f'http://127.0.0.1:{self.port}', steps=[
                {'goto': '#inspect/5'},
                {'waitFor': f'document.querySelector(\'{selector}\')'},
                {'click': selector},
                {'waitFor': f'document.querySelector(\'{selector}\')?.textContent === "Investigating…"'},
                {'waitFor': f'document.querySelector(\'{selector}\')?.textContent === "Continue" && !document.querySelector(\'{selector}\').disabled', 'timeout': 10000},
                {'eval': 'if (!document.body.innerText.includes("workflow remains blocked")) throw Error(document.body.innerText)'},
                {'eval': 'const message = document.getElementById("status"); const rect = message.getBoundingClientRect(); if (message.hidden || rect.top < 0 || rect.bottom > innerHeight) throw Error("Held reason is outside the visible panel")'},
                {'snapshot': 'held'},
            ])
        self.assertEqual(result['errors'], [])
        self.assertEqual(self.ledger(), self.before)
        self.write_check('pass')
        invoke, calls = self.genuine(default_reply())
        def dispatch_and_review(board, task_id, workflow_id):
            dispatched = self.fake_dispatch(board, task_id, workflow_id)
            if dispatched:
                self.assertEqual(self.work(invoke), 'awaiting_gate')
            return dispatched
        self.httpd.execution_dispatch = dispatch_and_review
        result = run_browser(self, origin=f'http://127.0.0.1:{self.port}', steps=[
            {'goto': '#inspect/5'},
            {'waitFor': f'document.querySelector(\'{selector}\')'},
            {'click': selector},
            {'waitFor': '!document.body.innerText.includes("Investigating…") && document.body.innerText.toLowerCase().includes("review passed")', 'timeout': 15000},
            {'snapshot': 'reviewed'},
        ])
        self.assertEqual(result['errors'], [])
        self.assertEqual([c['role'] for c in calls], ['reviewer'])

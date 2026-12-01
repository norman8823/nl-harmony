"""Current permission-contract verification; never invokes a provider."""
import copy
from unittest import mock
import test_task_kickoff as f
from harmony import task_continuation, task_execution as te


class PermissionCompatibility(f.KickoffFixture):
    def settings(self):
        self.write(f.todo_ticket())
        return te.effective_settings(self.httpd.execution_config(), self.ticket(5))[0]

    def test_supported_worker_and_continuation_paths_share_exact_grants(self):
        settings = self.settings()
        for role in te.ROLES:
            with self.subTest(role=role):
                self.assertEqual(te.permission_args(role, settings), task_continuation.validation_args(role, settings))
                argv = te.build_invocation(role, settings)
                if role in ('writer', 'correction'):
                    for suite in te.active_validation(settings)['test_suites']:
                        self.assertIn('Bash(' + te.validation_command(suite) + ')', argv)
                    self.assertIn(str(te.recorder.RELEASE_SETTINGS), argv)
                    self.assertNotIn('--dangerously-skip-permissions', argv)

    def test_historical_merge_orderings_and_unapproved_test_forms_gain_no_worker_grant(self):
        settings = self.settings()
        argv = te.build_invocation('writer', settings)
        commands = te.invocation_capabilities('writer', settings)['commands']
        canonical = te.validation_command(te.active_validation(settings)['test_suites'][0])
        self.assertIn(canonical, commands)
        for command in ('git merge --no-ff --no-commit deadbeef', 'git merge --no-commit --no-ff deadbeef',
                        'git push origin main', 'python3 -B -m unittest -h', canonical.replace('python3 -B', 'python3.14 -B')):
            self.assertNotIn('Bash(' + command + ')', argv)
        # Local branch integration belongs to the separately authorized
        # coordinator path, not inferred shell grants on ordinary workers.
        self.assertNotIn('Bash(*)', argv)
        self.assertNotIn('Bash(git:*)', argv)

    def test_any_command_grant_is_not_proof_the_approved_command_is_permitted(self):
        settings = self.settings()
        expected = te.validation_command(te.active_validation(settings)['test_suites'][0])
        original = te.permission_args
        def mismatched(role, current):
            return ['--allowedTools', 'Bash(python3.14 -m unittest -h)'] if role == 'writer' else original(role, current)
        with mock.patch.object(te, 'permission_args', side_effect=mismatched):
            checks = te.capability_checks(self.repo, settings, probe=lambda *a: [])
        check = next(c for c in checks if c['id'] == 'permissions:writer')
        self.assertEqual(check['state'], 'problem')
        self.assertIn(expected, check['detail'])
        self.assertIn('regenerate the worker argv', check['remedy'])
        self.assertEqual(self.launches, [])

    def test_temporary_evidence_permission_is_truthful_and_scope_bounded(self):
        settings = self.settings()
        writer = te.invocation_capabilities('writer', settings)
        reviewer = te.invocation_capabilities('reviewer', settings)
        self.assertIsNone(writer['temp_write'])  # provider-native external Write permission is not proved
        self.assertTrue(reviewer['temp_write'])
        argv = te.build_invocation('reviewer', settings)
        self.assertTrue(any(':slash_tmp' in a and 'write' in a for a in argv))
        self.assertTrue(any(':root' in a and 'read' in a for a in argv))
        self.assertNotIn('--add-dir', te.build_invocation('writer', settings))
        bound = copy.deepcopy(settings)
        previous = te.normalized_invocations(bound)
        self.configure({'execution': {'version': 1, 'correction_ceiling': 0}})
        self.assertEqual(te.normalized_invocations(bound), previous)

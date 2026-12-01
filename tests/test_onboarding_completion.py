"""Durable setup completion requires fresh recorded workflow and local checks."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from harmony import cli, onboarding


class WorkflowCompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = cli.resolve_project(self.root, None)
        self.workflow = self.project['workflow_dir']
        (self.workflow / 'tickets').mkdir(parents=True)
        (self.workflow / 'tickets/1.json').write_text('{"id": 1}')
        self.runs = self.project['runs_dir']
        self.runs.mkdir()
        self.home = self.root / 'codex'
        self.home.mkdir()
        patch = mock.patch.object(onboarding, 'codex_home', return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)
        self.ids = ['plan', 'write', 'review']
        self.check = [sys.executable, '-c', 'assert 2 + 2 == 4']

    def records(self):
        import direct_run_recorder
        from datetime import datetime, timezone
        for index, (rid, role, provider) in enumerate(zip(self.ids, ['planner', 'writer', 'reviewer'], ['codex', 'claude', 'codex'])):
            stream = self.runs / (rid + '.jsonl')
            stream.write_text(json.dumps({'type': 'result', 'subtype': 'success'} if provider == 'claude' else {'type': 'thread.started', 'thread_id': rid}) + '\n' + (json.dumps({'type': 'turn.completed', 'usage': {}}) + '\n' if provider == 'codex' else ''))
            record = {'schema': direct_run_recorder.SCHEMA, 'task_id': '1', 'run_id': rid,
                      'role': role, 'provider': provider, 'started_at': datetime.now(timezone.utc).isoformat(),
                      'ended_at': datetime.now(timezone.utc).isoformat(),
                      'stream_path': str(stream), 'session_id': {'value': rid, 'source': 'codex_exec.thread.started'}, 'outcome': {'cli': {'value': 'success', 'exit_code': 0},
                                                           'review': {'value': 'pass' if role == 'reviewer' else None}}}
            (self.runs / (rid + '.json')).write_text(json.dumps(record))

    def begin(self):
        onboarding.begin_workflow(self.project, '1')

    def verify(self):
        return onboarding.verify_workflow(self.project, self.ids, self.check)

    def status(self):
        return onboarding.workflow_status(self.root, self.workflow, True)

    def test_completion_persists_and_preserves_records_and_dismissal(self):
        onboarding.save_state(self.workflow, {'dismissed': True})
        self.begin()
        self.assertEqual(self.status()['setup_status'], 'setup_in_progress')
        self.records()
        before = {p: p.read_bytes() for p in self.runs.iterdir()}
        state = self.verify()
        self.assertEqual(state['workflow']['task_id'], '1')
        self.assertEqual(self.status()['setup_status'], 'workflow_verified')
        onboarding.save_state(self.workflow, {'dismissed': False})
        server_module = cli._load_board_server()
        # A newly constructed server reads state from disk without cached setup data.
        server = object.__new__(server_module.BoardServer)
        server.repo = self.root
        server.board = type('Board', (), {'workflow': self.workflow})()
        with mock.patch.object(onboarding, 'readiness_report', return_value={'ready': True}):
            self.assertTrue(server.setup_state()['workflow']['verified'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.runs.iterdir()})
        self.assertEqual((self.workflow / 'tickets/1.json').read_text(), '{"id": 1}')

    def test_doctor_and_historical_runs_cannot_verify(self):
        self.assertEqual(self.status()['setup_status'], 'prerequisites_ready')
        self.records()
        with self.assertRaises(ValueError):
            self.verify()
        self.begin()
        with self.assertRaisesRegex(ValueError, 'historical'):
            self.verify()
        self.assertFalse(self.status()['workflow']['verified'])

    def test_failed_checks_denials_and_missing_review_do_not_complete(self):
        for failure in ['check', 'denial', 'review', 'wrong_task', 'wrong_provider', 'failed_run', 'stream_failure', 'same_session', 'newer_correction']:
            with self.subTest(failure=failure):
                for p in self.runs.iterdir():
                    p.unlink()
                self.begin()
                self.records()
                path = self.runs / 'review.json'
                record = json.loads(path.read_text())
                if failure == 'check':
                    self.check = [sys.executable, '-c', 'raise SystemExit(1)']
                elif failure == 'denial':
                    (self.runs / 'write.jsonl').write_text('{"permission_denials":[{"tool":"Edit"}]}')
                elif failure == 'review':
                    record['outcome']['review']['value'] = None
                elif failure == 'wrong_task':
                    record['task_id'] = '66'
                elif failure == 'wrong_provider':
                    record['provider'] = 'claude'
                elif failure == 'stream_failure':
                    (self.runs / 'write.jsonl').write_text('{"type":"result","subtype":"error_during_execution","is_error":true}')
                elif failure == 'same_session':
                    record['session_id']['value'] = 'plan'
                elif failure == 'newer_correction':
                    correction = json.loads((self.runs / 'write.json').read_text())
                    correction.update(run_id='correction', role='correction', started_at='9999-01-01T00:00:00Z')
                    (self.runs / 'correction.json').write_text(json.dumps(correction))
                elif failure == 'failed_run':
                    record['outcome']['cli']['exit_code'] = 1
                path.write_text(json.dumps(record))
                with self.assertRaises(ValueError):
                    self.verify()
                self.assertFalse(self.status()['workflow']['verified'])
                self.check = [sys.executable, '-c', 'assert True']

    def test_configuration_change_copy_or_evidence_change_invalidates_marker(self):
        self.begin()
        self.records()
        self.verify()
        (self.home / 'config.toml').write_text('# changed connection')
        self.assertFalse(self.status()['workflow']['verified'])
        (self.home / 'config.toml').unlink()
        self.assertTrue(self.status()['workflow']['verified'])
        (self.runs / 'write.jsonl').write_text('changed')
        self.assertFalse(self.status()['workflow']['verified'])
        self.assertFalse(onboarding.workflow_status(self.root / 'other', self.workflow, True)['workflow']['verified'])

    def test_cli_verification_executes_check_and_saves_completion(self):
        import contextlib
        import io
        self.begin()
        self.records()
        with contextlib.redirect_stdout(io.StringIO()):
            result = cli.main(['--project', str(self.root), 'setup', 'verify',
                               '--run-id', 'plan', '--run-id', 'write', '--run-id', 'review',
                               '--', *self.check])
        self.assertEqual(result, 0)
        self.assertTrue(self.status()['workflow']['verified'])

    def test_malformed_state_and_bare_success_claim_are_unverified(self):
        for marker in [True, "success", {"state": "verified"},
                       {"state": "verified", "binding": onboarding._binding(self.root),
                        "run_ids": None, "check": None, "evidence": ["claimed success"]}]:
            onboarding.save_state(self.workflow, {"workflow": marker})
            self.assertFalse(self.status()['workflow']['verified'])

    def test_concurrent_begin_is_not_overwritten_by_verifier(self):
        self.begin()
        prior = onboarding.read_state(self.workflow)['workflow']
        self.begin()
        with self.assertRaisesRegex(ValueError, 'changed during'):
            onboarding.save_state(self.workflow, {'workflow': {'state': 'verified'}}, expected_workflow=prior)

    def test_cli_begin_requires_explicit_existing_task(self):
        self.assertEqual(cli.main(['--project', str(self.root), 'setup', 'begin', '--task-id', '1']), 0)
        self.assertEqual(cli.main(['--project', str(self.root), 'setup', 'begin', '--task-id', '66']), 2)

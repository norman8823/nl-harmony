"""Release P1 regressions: isolated stores/recorder and simulated providers only."""
import json
import subprocess
import unittest
from unittest import mock

from test_task_continuation import ClassifiedFixture, CODE, claude_events, phase_context, review, te
from test_workflow_smoothing import ProportionalSelection


class CompletedHandoff(ClassifiedFixture):
    def run_handoff(self, *, artifact='valid', conflict=False, unreadable=False, result=True, interrupted=False):
        self.queued(5)
        board = self.board_obj()
        board.update_checkpoint(5, {'next_action': 'Let current implementation finish.',
                                   'decisions': ['Preserve API']}, expected_revision=0)
        if unreadable:
            (self.workflow/'checkpoints/5.json').write_text('{broken')
        ref = '.workflow/evidence/task-5/explicit-result.json'
        marker = 'Finished widget implementation, bounded result'
        reply = self.scripted(review('fail', CODE))
        def provider(n, spec):
            if spec['role'] == 'writer':
                path = self.repo/ref
                path.parent.mkdir(parents=True, exist_ok=True)
                if artifact == 'valid':
                    path.write_text(json.dumps({'summary': marker, 'verification_limits': 'Browser not run'}))
                elif artifact == 'malformed':
                    path.write_text('[not valid JSON')
                return claude_events(marker + ' Evidence: ' + ref if result else ''), 0
            return reply(n, spec)
        invoke, calls = self.genuine(provider)
        original, conflicts = board.update_checkpoint, []
        def update(task, patch, **kw):
            if conflict and not conflicts:
                conflicts.append(True)
                original(task, {'decisions':['Newer human decision'], 'next_action':'Only the approved remaining repair'},
                         expected_revision=kw['expected_revision'])
            if conflict == 'always':
                exc = te.store.StoreError('concurrent checkpoint edit', code=409)
                exc.stored_revision = 2
                raise exc
            return original(task, patch, **kw)
        refresh, refreshes = phase_context.refresh_completed, []
        def settlement(*args, **kw):
            refreshes.append(True)
            if interrupted and len(refreshes) == 1:
                return ''  # graph/recorder settled, process interrupted before checkpoint write
            return refresh(*args, **kw)
        _, wid, token = self.launches[-1]
        with mock.patch.object(board, 'update_checkpoint', side_effect=update), \
             mock.patch.object(phase_context, 'refresh_completed', side_effect=settlement):
            state = te.run_worker(board, 5, wid, token, runs_dir=self.runs, invoke=invoke,
                                  config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        self.assertEqual(state, 'awaiting_gate')
        return board, calls, ref, marker

    def test_completed_result_and_explicit_pointer_reach_review_and_correction(self):
        board, calls, ref, marker = self.run_handoff()
        for spec in calls[1:3]:
            self.assertIn(marker, spec['prompt'])
            self.assertIn(ref, spec['prompt'])
            self.assertIn('Browser not run', spec['prompt'])
            self.assertIn('unverified', spec['prompt'])
            self.assertNotIn('Let current implementation finish.', spec['prompt'])
        revision = board.checkpoint_context(5)['checkpoint']['revision']
        attempt = next(a for a in reversed(self.active()['attempts']) if a['role']=='correction')
        phase_context.refresh_completed(board, 5, attempt, self.runs)
        self.assertEqual(board.checkpoint_context(5)['checkpoint']['revision'], revision)

    def test_conflict_rereads_preserves_newer_decision_and_delivers_result(self):
        board, calls, ref, marker = self.run_handoff(conflict=True)
        for spec in calls[1:3]:
            self.assertIn(marker, spec['prompt'])
            self.assertIn('Newer human decision', spec['prompt'])
        self.assertEqual(board.checkpoint_context(5)['handoff']['decisions'], ['Newer human decision'])
        self.assertEqual(board.checkpoint_context(5)['handoff']['next_action'], 'Only the approved remaining repair')

    def test_missing_and_malformed_explicit_artifacts_are_not_invented(self):
        _, calls, ref, _ = self.run_handoff(artifact='missing')
        for spec in calls[1:3]:
            self.assertIn(ref, spec['prompt'])
            self.assertIn('missing, unreadable or malformed', spec['prompt'])

    def test_malformed_explicit_artifact(self):
        _, calls, _, _ = self.run_handoff(artifact='malformed')
        self.assertIn('missing, unreadable or malformed', calls[1]['prompt'])

    def test_unreadable_checkpoint_is_preserved_and_delivery_limitation_is_visible(self):
        _, calls, _, marker = self.run_handoff(unreadable=True)
        self.assertEqual((self.workflow/'checkpoints/5.json').read_text(), '{broken')
        for spec in calls[1:3]:
            self.assertIn('checkpoint refresh unavailable', spec['prompt'])
            self.assertIn(marker, spec['prompt'])

    def test_missing_final_result_is_truthful(self):
        _, calls, _, _ = self.run_handoff(result=False)
        self.assertIn('no usable recorded final response', calls[1]['prompt'])

    def test_interrupted_settlement_refreshes_before_the_receiving_prompt(self):
        _, calls, ref, marker = self.run_handoff(interrupted=True)
        self.assertIn(marker, calls[1]['prompt'])
        self.assertIn(ref, calls[1]['prompt'])
        self.assertNotIn('Let current implementation finish.', calls[1]['prompt'])

    def test_persistent_conflict_preserves_newer_state_and_delivers_bounded_claims(self):
        board, calls, ref, marker = self.run_handoff(conflict='always')
        for spec in calls[1:3]:
            self.assertIn('refresh not saved', spec['prompt'])
            self.assertIn(marker, spec['prompt'])
            self.assertIn('Browser not run', spec['prompt'])
            self.assertIn(ref, spec['prompt'])
        self.assertEqual(board.checkpoint_context(5)['checkpoint']['revision'],2)
        self.assertEqual(board.checkpoint_context(5)['handoff']['decisions'],['Newer human decision'])


class GlobDependencies(unittest.TestCase):
    BASE = ProportionalSelection.BASE
    setUp = ProportionalSelection.setUp
    write = ProportionalSelection.write
    manifest = ProportionalSelection.manifest
    collect = ProportionalSelection.collect
    def test_known_directory_glob_selects_actual_failing_test_and_invalidates_old_pass(self):
        self.write({'docs/item.json':'{"ok": true}',
            'tests/test_page.py':"import unittest,json\nfrom pathlib import Path\nROOT=Path(__file__).resolve().parents[1]\nclass Fixture(unittest.TestCase):\n def test_records(self):\n  for p in (ROOT/'docs').glob('*.json'):\n   self.assertTrue(json.loads(p.read_text())['ok'])\n"})
        subprocess.run(['git','add','.'],cwd=self.root,check=True,capture_output=True)
        subprocess.run(['git','-c','user.email=f@localhost','-c','user.name=F','commit','-qm','fixture'],cwd=self.root,check=True,capture_output=True)
        self.base=subprocess.check_output(['git','rev-parse','HEAD'],cwd=self.root,text=True).strip()
        self.write({'docs/item.json':'{"ok": true}\n'})
        first=self.collect()
        self.assertEqual(first['metrics']['executed'], ['tests/test_page.py'])
        unchanged=self.collect(first['results'])
        self.assertEqual(unchanged['metrics']['executed'], [])
        self.assertEqual(unchanged['reused'], ['tests/test_page.py'])
        self.write({'docs/item.json':'{"ok": false}\n'})
        changed=self.collect(unchanged['results'], 'tree-2')
        self.assertEqual(changed['metrics']['executed'], ['tests/test_page.py'])
        self.assertEqual(changed['metrics']['unselected'], ['tests/test_alpha.py','tests/test_beta.py'])
        ran=subprocess.run(['python3','-B','-m','unittest','discover','-s','tests','-p','test_page.py'],cwd=self.root,capture_output=True,text=True)
        self.assertEqual(ran.returncode,1)
        self.assertIn('AssertionError',ran.stderr)

    def test_unrelated_directory_and_unknown_glob_stay_unselected(self):
        self.write({'tests/test_page.py':"from pathlib import Path\nROOT=Path(__file__).resolve().parents[1]\nlist((ROOT/'docs').glob('*.json'))\n"})
        subprocess.run(['git','add','.'],cwd=self.root,check=True,capture_output=True)
        subprocess.run(['git','-c','user.email=f@localhost','-c','user.name=F','commit','-qm','known-glob'],cwd=self.root,check=True,capture_output=True)
        self.base=subprocess.check_output(['git','rev-parse','HEAD'],cwd=self.root,text=True).strip()
        self.write({'elsewhere/item.json':'{}'})
        self.assertEqual(self.collect()['metrics']['executed'], [])

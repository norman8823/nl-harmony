"""Direct task checkpoints use real Git in disposable repos; never run providers."""
import json
from unittest import mock
from test_task_branches import BranchFixture, task_branches, te, todo_ticket, BRANCHED


class DirectCheckpoints(BranchFixture):
    def setUp(self):
        super().setUp()
        self.write(todo_ticket(5, release_required=False))
        (self.repo / 'harmony.json').write_text(json.dumps(BRANCHED))
        self.git('switch', '-c', 'codex/direct-test')
        task_branches.adopt_direct_branch(self.board_obj(), self.config(), 5, actor='codex', now=te._now())
        (self.repo / 'task-5.txt').write_text('direct work\n')

    def complete(self):
        board = self.board_obj()
        return board.complete_work(5, expected_revision=board.card(5)['board']['revision'], actor='codex',
                                   now=te._now(), note='Isolated checks passed')

    def test_authorized_completion_commits_only_bound_work_and_retry_is_idempotent(self):
        self.ask(wip=True)
        unrelated = self.dirty_everything()
        self.complete()
        sha = self.sha()
        self.assertNotEqual(sha, self.base)
        self.assertEqual(self.git('show', '--name-only', '--format=', sha), 'task-5.txt')
        self.assertEqual(self.git('status', '--porcelain'), unrelated.replace('?? task-5.txt\n', ''))
        self.complete()
        self.assertEqual(self.sha(), sha)
        self.assertEqual(len(self.rec()['checkpoints']), 1)

    def test_stale_content_refuses_completion_and_commit(self):
        self.ask(wip=True)
        (self.repo / 'task-5.txt').write_text('changed after consent')
        with self.assertRaises(te.store.StoreError):
            self.complete()
        self.assertEqual(self.sha(), self.base)
        self.assertNotEqual(self.ticket(5)['status'], 'DONE')

    def test_adoption_does_not_authorize_commit(self):
        with self.assertRaises(te.store.StoreError):
            self.apply()
        self.assertEqual(self.sha(), self.base)

    def test_other_task_cannot_claim_branch(self):
        self.write(todo_ticket(6))
        with self.assertRaises(te.store.StoreError):
            task_branches.adopt_direct_branch(self.board_obj(), self.config(), 6, actor='codex', now=te._now())

    def test_own_dirty_work_does_not_block_same_task(self):
        self.assertIsNone(task_branches.start_problem(self.board_obj(), self.config(), 5, []))

    def test_interrupted_commit_record_recovers_without_second_commit(self):
        self.ask(wip=True)
        original = task_branches._store_record
        def fail(board, task_id, rec):
            if rec.get('checkpoints'):
                raise OSError('simulated record interruption')
            return original(board, task_id, rec)
        with mock.patch.object(task_branches, '_store_record', side_effect=fail):
            with self.assertRaises(OSError):
                self.complete()
        sha = self.sha()
        self.complete()
        self.assertEqual(self.sha(), sha)
        self.assertEqual(len(self.rec()['checkpoints']), 1)

    def test_declared_release_gate_prevents_commit_and_completion(self):
        self.ask(wip=True)
        ticket = self.ticket(5)
        ticket['release_required'] = True
        self.write(ticket)
        with self.assertRaises(te.store.StoreError):
            self.complete()
        self.assertEqual(self.sha(), self.base)

    def test_missing_review_graph_cannot_be_bypassed_by_direct_adoption(self):
        with self.assertRaises(te.store.StoreError):
            self.ask()
        self.assertEqual(self.sha(), self.base)


class ReviewedDirectCompletion(BranchFixture):
    def test_approved_checkpoint_is_applied_and_recorded_on_completion(self):
        self.run_task()
        (self.repo / 'harmony.json').write_text(json.dumps(BRANCHED))
        rec = self.rec()
        task_branches._store_record(self.board_obj(), 5, {**rec, 'mode': 'direct'})
        request = self.ask()['intent']['request_id']
        self.approve_commit(5, request)
        # Existing fixture workflow awaits its declared release; preserve that gate.
        board = self.board_obj()
        with self.assertRaises(te.store.StoreError):
            board.complete_work(5, expected_revision=board.card(5)['board']['revision'],
                                actor='codex', now=te._now(), note='Checked')
        self.assertEqual(self.sha(), self.base)
        offer = board.request_approval(5, action='workflow_complete', summary='Fixture human accepts review',
                                       actor='test', now=te._now(), via='test')
        r = offer['request']
        board.decide(5, request_id=r['id'], action='workflow_complete', gate=r['gate_id'],
                     binding=r['binding_token'], decision='approve', actor='human', now=te._now(), via='test')
        board.complete_work(5, expected_revision=board.card(5)['board']['revision'], actor='codex',
                            now=te._now(), note='Reviewed work and approved checkpoint complete')
        self.assertNotEqual(self.sha(), self.base)
        self.assertEqual(self.ticket(5)['status'], 'DONE')
        self.assertEqual(len(self.rec()['checkpoints']), 1)

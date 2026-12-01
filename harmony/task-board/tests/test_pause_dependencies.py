"""Deterministic queue admission and dependency edits; isolated stores, no paid providers."""
import contextlib
import io
import json
from unittest import mock

import test_task_kickoff as f
from test_unattended_queue import Simulated
from harmony import cli, task_queue

te, store = f.te, f.store


class PauseAdmission(f.QueueFixture):
    def setUp(self):
        super().setUp()
        from test_stop_orchestration import legacy_controls
        legacy_controls(self.board_obj())  # exercise pre-repository-control queue admission

    def pause(self, value=True):
        q = task_queue.QueueStore(self.workflow).load()
        return task_queue.set_operator_pause(self.board_obj(), paused=value, expected_revision=q["revision"],
                                             actor="human", now=te._now())

    def pause_before_admission(self, board, task_id, workflow_id):
        self.pause()
        self.fake_dispatch(board, task_id, workflow_id)

    def test_pause_after_selection_survives_restart_and_resumes_same_operation_once(self):
        self.write(f.todo_ticket(granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.httpd.execution_dispatch = self.pause_before_admission
        status, response = self.decide_approval(5, request)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.launches, [])
        active = self.ledger()["active"]
        self.assertEqual(active["state"], "dispatch_pending")
        identity = (active["workflow_id"], active["request_id"], active["authorization"])
        self.assertEqual(active["authorization"]["approval_request_id"], request["id"])
        approvals = len(self.ticket(5)["approval_requests"])
        restarted = task_queue.QueueStore(self.workflow).load()
        self.assertTrue(restarted["operator_pause"])
        self.assertEqual(restarted["current"]["workflow_id"], active["workflow_id"])
        self.assertEqual(self.chain()["dispatched"], [])
        self.pause(False)
        self.assertEqual(self.chain()["dispatched"], [(5, active["workflow_id"])])
        current = self.ledger()["active"]
        self.assertEqual((current["workflow_id"], current["request_id"], current["authorization"]), identity)
        self.chain()
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.ticket(5)["approval_requests"]), approvals)

    def test_admission_before_pause_retains_live_worker_and_token(self):
        self.write(f.todo_ticket())
        def admitted_first(board, task_id, workflow_id):
            self.fake_dispatch(board, task_id, workflow_id)
            self.pause()
        self.httpd.execution_dispatch = admitted_first
        self.add(5)
        active = self.ledger()["active"]
        self.assertEqual(active["state"], "launching")
        self.assertTrue(active["dispatch"]["token"])
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(te._worker_gone(self.workflow, 5))
        self.assertEqual(self.chain()["dispatched"], [])

    def test_manual_start_is_distinct_from_queue_pause(self):
        self.write(f.todo_ticket())
        self.pause()
        status, response = self.start()
        # A fresh operation while paused needs its exact scoped approval; a
        # historical grant cannot silently acquire a pause bypass.
        self.assertEqual((status, response['outcome']), (200, 'awaiting_approval'), response)
        self.assertEqual(self.launches, [])
        decision = self.decide_approval(5, response['approval_request'])
        self.assertEqual(decision[0], 200, decision)
        self.assertTrue(decision[1]['kickoff']['dispatch'])
        self.assertEqual(len(self.launches), 1)
        self.assertTrue(task_queue.QueueStore(self.workflow).load()['operator_pause'])

    def test_worker_exit_successor_obeys_same_admission_boundary(self):
        self.write(f.todo_ticket())
        self.write(f.todo_ticket(6))
        self.add(5)
        self.add(6)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor="worker-exit",
            now=te._now(), dispatch=self.pause_before_admission, probe=f.ok_probe, runs_dir=self.runs,
            exited=(5, "5-w1"))
        self.assertEqual(result["dispatched"], [])
        self.assertEqual(self.ledger(6)["active"]["state"], "dispatch_pending")
        self.assertFalse(any(t == 6 for t, _, _ in self.launches))


class RecoveryAdmission(Simulated):
    def setUp(self):
        super().setUp()
        from test_stop_orchestration import legacy_controls
        legacy_controls(self.board_obj())  # exercise pre-repository-control queue admission

    def test_recovery_selected_before_pause_remains_pending_without_spending_another_retry(self):
        self.queued(5)
        self.lose_worker(5, 1)
        def paused(board, task_id, workflow_id):
            q = task_queue.QueueStore(self.workflow).load()
            task_queue.set_operator_pause(board, paused=True, expected_revision=q["revision"],
                                          actor="human", now=te._now())
            self.fake_dispatch(board, task_id, workflow_id)
        result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor="supervisor",
            now=te._now(), dispatch=paused, probe=f.ok_probe, runs_dir=self.runs)
        self.assertEqual(result["dispatched"], [])
        before = self.ledger()["active"]
        self.assertEqual(before["state"], "dispatch_pending")
        self.assertEqual(before["recovery"]["recovery_retries"], 1)
        q = task_queue.QueueStore(self.workflow).load()
        task_queue.set_operator_pause(self.board_obj(), paused=False, expected_revision=q["revision"],
                                      actor="human", now=te._now())
        self.assertEqual(self.chain()["dispatched"], [(5, before["workflow_id"])])
        self.assertEqual(self.ledger()["active"]["recovery"]["recovery_retries"], 1)
        self.chain()
        self.assertEqual(len(self.launches), 2)  # original worker plus one resumed worker


class Dependencies(f.QueueFixture):
    def setUp(self):
        super().setUp()
        for task_id in (5, 6, 7, 8):
            # These graphless prerequisite fixtures support administrative
            # closure; they do not declare the shared workflow's human gate.
            self.write(f.todo_ticket(task_id, release_required=False))

    def relate(self, a, b, **extra):
        return self.board_obj().relate(a, depends_on=b, actor="human", now=te._now(), **extra)

    def remove(self, a, b, revision=None, **extra):
        return self.board_obj().remove_dependency(a, depends_on=b,
            expected_revision=self.ticket(a)["board"]["revision"] if revision is None else revision,
            actor="human", now=te._now(), **extra)

    def test_two_task_cycle_rejected_without_partial_writes(self):
        self.relate(5, 6)
        before = self.ticket(6)
        with self.assertRaisesRegex(store.StoreError, r"#6 -> #5 -> #6"):
            self.relate(6, 5)
        self.assertEqual(self.ticket(6), before)

    def test_long_cycle_and_acyclic_graph(self):
        self.relate(5, 6)
        self.relate(6, 7)
        self.relate(5, 8)
        self.relate(8, 7)
        before = self.ticket(7)
        with self.assertRaisesRegex(store.StoreError, r"#7 -> #5 -> #6 -> #7"):
            self.relate(7, 5)
        self.assertEqual(self.ticket(7), before)
        self.assertEqual(te.declared_dependencies(self.ticket(5)), [6, 8])

    def test_removal_audit_repeat_and_stale_revisions(self):
        self.relate(5, 6)
        revision = self.ticket(5)["board"]["revision"]
        self.remove(5, 6, revision, note="incorrect prerequisite")
        after = self.ticket(5)
        self.assertEqual(te.declared_dependencies(after), [])
        event = after["history"][-1]
        self.assertEqual((event["action"], event["by"], event["removed"][0]["task_id"]),
                         ("remove_dependency", "human", 6))
        self.assertTrue(event["at"])
        self.remove(5, 6, revision, note="incorrect prerequisite")
        self.assertEqual(self.ticket(5), after)
        self.remove(5, 6)  # current-revision absent relation is also a no-op
        self.assertEqual(self.ticket(5), after)
        with self.assertRaises(store.StaleEdit):
            self.remove(5, 6, revision - 1)
        self.relate(5, 6)
        with self.assertRaises(store.StaleEdit):
            self.remove(5, 6, revision, note="incorrect prerequisite")
        self.assertEqual(te.declared_dependencies(self.ticket(5)), [6])

    def test_claim_blocks_dependency_changes_but_follow_up_history_is_unchanged(self):
        self.relate(5, 6)
        self.start(6)
        before = self.ticket(6)
        with self.assertRaisesRegex(store.StoreError, "claimed"):
            self.relate(6, 7)
        self.assertEqual(self.ticket(6), before)
        self.board_obj().relate(6, follow_up_of=5, actor="human", now=te._now())
        self.assertEqual(te.declared_dependencies(self.ticket(6)), [])

    def test_removal_changes_execution_digest_and_invalidates_applicable_consent(self):
        self.write(f.todo_ticket(5, granted=False))
        self.board_obj().complete_work(6, expected_revision=self.ticket(6)["board"]["revision"],
                                       actor="human", now=te._now(), note="Fixture prerequisite completed")
        self.relate(5, 6)
        ticket = self.ticket(5)
        from harmony import task_projects
        _, scoped_config = task_projects.context(self.board_obj(), self.httpd.execution_config(), 5)
        settings, _ = te.effective_settings(scoped_config, ticket)
        before = te.execution_digest(ticket, settings)
        request = te.request_execution(self.board_obj(), self.httpd.execution_config(), 5,
            expected_revision=ticket["board"]["revision"], actor="human", now=te._now(), probe=f.ok_probe)
        approval = request["approval_request"]
        self.board_obj().decide(5, request_id=approval["id"], action="task_execute", gate=approval["gate_id"],
            binding=approval["binding_token"], decision="approve", actor="human", now=te._now(), via="test")
        ledger = te.Ledger(self.workflow, 5).load()
        current = self.ticket(5)
        self.assertEqual(te.authorization(current, current["board"]["revision"], te.execution_digest(current, settings), ledger)[0], "authorized_approval")
        self.remove(5, 6)
        self.assertNotEqual(before, te.execution_digest(self.ticket(5), settings))
        current = self.ticket(5)
        self.assertEqual(te.authorization(current, current["board"]["revision"], te.execution_digest(current, settings), ledger)[0], "stale")
        self.assertEqual(te.dependency_problems(self.board_obj(), self.ticket(5)), [])

    def test_cli_removal_uses_canonical_handler_and_recovery_message(self):
        self.relate(5, 6)
        revision = self.ticket(5)["board"]["revision"]
        self.assertIn("task remove-dependency 5 --depends-on 6", te.dependency_problems(self.board_obj(), self.ticket(5))[0])
        self.path(6).unlink()  # simulate a missing prerequisite record, not a recovery edit
        self.assertIn("task remove-dependency 5 --depends-on 6", te.dependency_problems(self.board_obj(), self.ticket(5))[0])
        # Real CLI parsing/handler, pointing its configured project at this fixture's canonical store.
        with mock.patch.object(cli, "resolve_project", return_value={"root": self.repo, "workflow_dir": self.workflow,
                                                                  "runs_dir": self.runs}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--project", str(self.repo), "task", "remove-dependency", "5",
                "--depends-on", "6", "--expected-revision", str(revision), "--by", "human"]), 0)
        self.assertEqual(te.dependency_problems(self.board_obj(), self.ticket(5)), [])

    def test_unbound_grant_cannot_silently_cover_removed_prerequisite(self):
        self.relate(5, 6)
        self.remove(5, 6)
        ticket = self.ticket(5)
        from harmony import task_projects
        _, scoped_config = task_projects.context(self.board_obj(), self.httpd.execution_config(), 5)
        settings, _ = te.effective_settings(scoped_config, ticket)
        self.assertFalse(ticket["authorization"]["granted"])
        self.assertEqual(te.authorization(ticket, ticket["board"]["revision"],
                         te.execution_digest(ticket, settings), self.ledger())[0], "unauthorized")

    def test_claim_recovery_then_dependency_removal_uses_supported_handlers(self):
        from harmony import task_cancellation
        board = self.board_obj()
        board.complete_work(6, expected_revision=self.ticket(6)["board"]["revision"],
                            actor="human", now=te._now(), note="Fixture prerequisite complete")
        self.relate(5, 6)
        self.httpd.execution_dispatch = lambda *args: None  # settled, never launched
        self.start(5)
        before = self.ticket(5)
        with self.assertRaisesRegex(store.StoreError, "claimed"):
            self.remove(5, 6)
        self.assertEqual(self.ticket(5), before)
        result = task_cancellation.request_cancellation(board, 5, request_id="dependency-recovery-cancel",
            expected_revision=before["board"]["revision"], actor="human", now=te._now(), runs_dir=self.runs)
        self.assertEqual(result["outcome"], "cancelled")
        board.reopen(5, expected_revision=self.ticket(5)["board"]["revision"], actor="human", now=te._now())
        self.remove(5, 6)
        self.assertEqual(te.dependency_problems(board, self.ticket(5)), [])
        offer = te.request_execution(board, self.httpd.execution_config(), 5,
            expected_revision=self.ticket(5)["board"]["revision"], actor="human", now=te._now(), probe=f.ok_probe)
        self.assertIn("approval_request", offer)
        self.assertEqual(self.launches, [])

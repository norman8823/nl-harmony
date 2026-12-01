"""Non-UI proof, no-code, partial-checkpoint and completed-approval replay boundaries."""
import unittest
import json
import copy
from pathlib import Path
from unittest import mock

from test_task_branches import BranchFixture, run_git
from test_branch_unattended_queue import BOTH_MODES, SUITE
from test_task_kickoff import claude_events, codex_events, te, todo_ticket, verdict
from harmony import task_branches, task_evidence, project_settings


class Finalization(BranchFixture):
    def setUp(self):
        super().setUp()
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_widget.py").write_text(SUITE)
        self.git("add", "tests"); self.git("commit", "--quiet", "-m", "offline validation")
        self.base = self.sha("main")
        self.configure(BOTH_MODES)

    def completed(self, reply=None):
        self.write(todo_ticket(5, granted=False, release_required=False))
        request = self.start()[1]["approval_request"]
        self.assertEqual(self.decide_approval(5, request)[0], 200)
        self.assertEqual(self.run_to_end(5, reply or self.writer()), "awaiting_gate")
        self.chain(exited=(5, "5-w1"))
        self.assertEqual(self.ticket(5)["status"], "DONE")
        return request

    def approve_checkpoint(self, request):
        self.board_obj().decide(5, request_id=request["id"], action="commit", gate=request["gate_id"],
            binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="test")

    def test_recorded_checkpoint_waits_for_durable_workflow_settlement_and_companion_retry(self):
        self.completed()
        request = next(r for r in self.ticket(5)["approval_requests"] if r["action"] == "commit")
        self.assertEqual(self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "commit", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})[0], 200)
        held = self.rec(5)["checkpoints"][0]["sha"]
        ledger_store = te.Ledger(self.workflow, 5)
        with ledger_store.locked():
            ledger = ledger_store.load()
            # An old supervisor could record this checkpoint after closing the
            # graph but before settling its awaiting_gate execution row.
            row = copy.deepcopy(ledger["history"].pop())
            for key in ("outcome", "ended_at", "reason"): row.pop(key, None)
            row["state"] = "awaiting_gate"
            ledger["active"] = row
            ledger_store.write(ledger)
        original = te.Ledger.write
        def unavailable(store, ledger):
            if (store.path.stem == "5" and ledger.get("active") is None
                    and any(r.get("workflow_id") == "5-w1" and r.get("outcome") == "completed"
                            for r in ledger.get("history") or [])):
                raise te.ExecutionError("fixture completion write unavailable")
            return original(store, ledger)
        with mock.patch.object(te.Ledger, "write", new=unavailable):
            status = task_branches.checkpoint_status(self.board_obj(), 5)
            self.assertFalse(status["ready"])
            with self.assertRaisesRegex(task_branches.BranchError, "not yet durably settled"):
                task_branches.accepted_work(self.board_obj())
            self.write(todo_ticket(6))
            self.assertTrue(self.add(6)[1]["queued"])
            with self.assertRaisesRegex(te.ExecutionError, "completion write unavailable"):
                self.chain()
            gate = task_branches.queue_gate(self.board_obj(), self.config(), [])
            self.assertIn("not yet durably settled", gate["problem"])
            self.assertEqual([row[0] for row in self.launches], [5])
            self.assertEqual(self.sha(), held)
            self.assertEqual(self.rec(5)["checkpoints"][0]["sha"], held)
        status, result = self.call("POST", "/api/tasks/5/finalize", {
            "expected_revision": self.ticket(5)["board"]["revision"]})
        self.assertEqual(status, 200, result)
        self.assertEqual([row[:2] for row in self.launches], [(5, "5-w1"), (6, "6-w1")])
        self.assertEqual(len(self.rec(5)["checkpoints"]), 1)
        self.assertEqual(self.sha(), held)

    def test_no_code_has_no_commit_request_or_impossible_recovery_action(self):
        def no_code(n, spec):
            return (codex_events(verdict("pass")) if spec["role"] == "reviewer" else claude_events()), 0
        self.completed(no_code)
        self.assertEqual(self.rec(5)["checkpoints"], [])
        self.assertFalse(any(r["action"] == "commit" for r in self.ticket(5)["approval_requests"]))
        self.assertIsNone(self.board()[5]["local_checkpoint"])
        self.assertEqual(self.sha(), self.base)

    def test_no_code_completion_mismatch_offers_finalization_not_a_commit(self):
        def no_code(n, spec):
            return (codex_events(verdict("pass")) if spec["role"] == "reviewer" else claude_events()), 0
        self.completed(no_code)
        storage = te.Ledger(self.workflow, 5)
        with storage.locked():
            ledger = storage.load()
            row = copy.deepcopy(ledger["history"].pop())
            for key in ("outcome", "ended_at", "reason"): row.pop(key, None)
            row["state"] = "awaiting_gate"
            ledger["active"] = row
            storage.write(ledger)
        status = task_branches.checkpoint_status(self.board_obj(), 5)
        self.assertIsNotNone(status, "A no-code ledger handoff still needs a Companion recovery action")
        self.assertEqual(status["state"], "awaiting_finalization")
        self.assertEqual(status["paths"], [])
        status, result = self.call("POST", "/api/tasks/5/finalize", {
            "expected_revision": self.ticket(5)["board"]["revision"]})
        self.assertEqual(status, 200, result)
        self.assertIsNone(result["card"].get("local_checkpoint"))
        self.assertFalse(any(r["action"] == "commit" for r in self.ticket(5)["approval_requests"]))
        self.assertEqual(self.ledger(5)["history"][-1]["outcome"], "completed")
        self.assertEqual(self.sha(), self.base)

    def test_failed_non_ui_validation_blocks_an_already_approved_commit_until_explicit_recheck(self):
        self.completed()
        request = next(r for r in self.ticket(5)["approval_requests"] if r["action"] == "commit")
        self.approve_checkpoint(request)
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            ledger = ls.load()
            for row in ledger["validation_evidence"].values():
                row["state"] = "failed"
            ls.write(ledger)
        self.chain()
        self.assertEqual(self.sha(), self.base)
        self.assertEqual(self.rec(5)["checkpoints"], [])
        status, result = self.call("POST", "/api/tasks/5/finalize", {
            "expected_revision": self.ticket(5)["board"]["revision"], "revalidate": True})
        self.assertEqual(status, 200, result)
        self.assertEqual(len(self.rec(5)["checkpoints"]), 1, result)

    def test_partial_checkpoint_never_reports_ready_with_remaining_reviewed_paths(self):
        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict("pass")), 0
            (self.repo / "task-5.txt").write_text("writer\n")
            (self.repo / "second.txt").write_text("also reviewed\n")
            return claude_events(), 0
        self.completed(reply)
        requested = self.ask(5, paths=("task-5.txt",))
        request = next(r for r in self.ticket(5)["approval_requests"] if r["id"] == requested["intent"]["request_id"])
        self.approve_checkpoint(request)
        task_branches.perform_checkpoint(self.board_obj(), self.config(), 5, actor="test", now=te._now())
        status = task_branches.checkpoint_status(self.board_obj(), 5)
        self.assertFalse(status["ready"])
        self.assertEqual(status["paths"], ["second.txt"])
        self.assertNotEqual(status["state"], "checkpointed")

    def test_completed_execution_decision_replay_never_requeues_a_consumed_workflow(self):
        request = self.completed()
        te.reconcile(self.board_obj(), 5, self.runs, [])
        self.assertIsNone(self.ledger(5)["active"])
        for _ in range(2):
            status, result = self.decide_approval(5, request)
            self.assertEqual(status, 200, result)
            self.assertTrue(result["already_recorded"])
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(self.queue()["entries"])

    def test_missing_graph_evidence_still_renders_an_actionable_board(self):
        self.completed()
        (self.workflow / "graphs/5.json").unlink()
        status, result = self.call("GET", "/api/board")
        self.assertEqual(status, 200, result)
        card = next(c for c in result["cards"] if c["id"] == 5)
        self.assertFalse(card["local_checkpoint"]["ready"])
        self.assertEqual(self.sha(), self.base)

    def test_pause_during_revalidation_prevents_test_launch_and_checkpoint(self):
        self.completed()
        request = next(r for r in self.ticket(5)["approval_requests"] if r["action"] == "commit")
        self.approve_checkpoint(request)
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            ledger = ls.load()
            for row in ledger["validation_evidence"].values():
                row["state"] = "failed"
            ls.write(ledger)
        real = task_evidence.RUN_SUITE
        def pause(spec):
            self.assertTrue(spec["stop_queue"])
            self.assertIsNotNone(spec["stop_check"])
            board = self.board_obj()
            project_settings.update(board, str(self.repo.resolve()), mode="managed", paused=True,
                                    expected_revision=project_settings.load(board)["revision"])
            result = real(spec)
            self.assertIsNone(result["exit_code"])
            self.assertIn("stopped", result["error"].lower())
            return result
        with mock.patch.object(task_evidence, "RUN_SUITE", side_effect=pause):
            status, result = self.call("POST", "/api/tasks/5/finalize", {
                "expected_revision": self.ticket(5)["board"]["revision"], "revalidate": True})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.sha(), self.base)
        self.assertEqual(self.rec(5)["checkpoints"], [])
        self.assertTrue(project_settings.preference(self.board_obj(), self.repo)["paused"])

    def test_direct_foreign_project_finalizes_when_companion_data_project_is_off(self):
        from harmony import task_execution_runner as runner
        from harmony import task_queue
        foreign = self.tmp.resolve() / "foreign-project"
        foreign.mkdir()
        git = lambda *args: run_git(foreign, *args)
        git("init", "--quiet", "-b", "main")
        git("config", "user.name", "Test"); git("config", "user.email", "test@example.invalid")
        git("config", "commit.gpgsign", "false")
        (foreign / ".gitignore").write_text("harmony.json\n__pycache__/\n")
        (foreign / "tests").mkdir()
        (foreign / "tests/test_widget.py").write_text(SUITE)
        git("add", "."); git("commit", "--quiet", "-m", "foreign base")
        (foreign / "harmony.json").write_text(json.dumps(BOTH_MODES))
        board = self.board_obj()
        project_settings.discover(board, foreign, "codex", te._now())
        project_settings.update(board, str(foreign), mode="managed", paused=False,
                                expected_revision=project_settings.load(board)["revision"])
        project_settings.update(board, str(self.repo.resolve()), mode="off", paused=False,
                                expected_revision=project_settings.load(board)["revision"])
        ticket = todo_ticket(5, release_required=False)
        ticket["board"]["project_assignment"] = str(foreign)
        self.write(ticket)
        self.assertEqual(self.start()[0], 202)
        def provider(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict("pass")), 0
            (foreign / "task-5.txt").write_text("writer\n")
            return claude_events(), 0
        self.assertEqual(self.run_to_end(5, provider), "awaiting_gate")
        task_queue.QueueStore(self.workflow).path.unlink(missing_ok=True)
        load_config = te.load_config
        with mock.patch.object(te, "load_config", side_effect=lambda root: (
                {"enabled": True, "version": 1} if Path(root).resolve() == self.repo.resolve()
                else load_config(root))), \
             mock.patch.object(te, "spawn_worker", side_effect=AssertionError("no successor exists")):
            runner.advance_queue(board, self.runs, exited=(5, "5-w1"))
        self.assertEqual(self.ticket(5)["status"], "DONE")
        request = next((r for r in self.ticket(5).get("approval_requests", []) if r["action"] == "commit"), None)
        from harmony import task_projects
        scoped, settings = task_projects.context(board, {}, 5)
        self.assertIsNotNone(request, {"message": "Foreign direct result closed with no Companion commit decision",
            "root": str(scoped.project_root), "branches": settings.get("branches"),
            "assignment": task_projects.assignments(board), "policy": project_settings.preference(scoped, foreign),
            "head": task_branches.snapshot(foreign)["head"],
            "owner": task_branches._owner(scoped, task_branches.snapshot(foreign)["head"]),
            "error": (self.ledger(5).get("branch") or {}).get("finalization_error")})
        self.assertEqual(request["state"], "pending")
        with mock.patch.object(self.httpd, "_product_dispatch", self.httpd.execution_dispatch), \
             mock.patch.object(te, "spawn_delivery") as recovery:
            self.httpd.recover_on_startup()
            recovery.assert_called_once()
            project_settings.update(board, str(foreign), mode="managed", paused=True,
                                    expected_revision=project_settings.load(board)["revision"])
            recovery.reset_mock()
            self.httpd.recover_on_startup()
            recovery.assert_not_called()
        project_settings.update(board, str(foreign), mode="managed", paused=False,
                                expected_revision=project_settings.load(board)["revision"])
        successor = todo_ticket(6, granted=False, release_required=False)
        successor["board"]["project_assignment"] = str(foreign)
        self.write(successor)
        self.assertTrue(self.add(6)[1]["queued"])
        execution = next(r for r in self.ticket(6)["approval_requests"] if r["action"] == "task_execute")
        self.assertEqual(self.decide_approval(6, execution)[0], 200)
        self.assertEqual([row[0] for row in self.launches], [5])
        status, result = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "commit", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual(status, 200, result)
        self.assertEqual([row[:2] for row in self.launches], [(5, "5-w1"), (6, "6-w1")])
        self.assertEqual((foreign / "task-5.txt").read_text(), "writer\n")
        self.assertEqual(self.sha(), self.base)
        self.assertEqual((self.repo / "README.md").read_text(), "base\n")

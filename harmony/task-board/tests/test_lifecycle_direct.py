"""Direct lifecycle repair: real isolated HTTP handlers, worker and recorder.

Providers and dispatch processes are simulated, never paid/live. Fixtures own
temporary stores and a loopback Companion; no real task/queue is touched.
"""
import copy
import json
import unittest
from unittest import mock

import test_task_kickoff as fixtures
import test_task_continuation as continuation
from harmony import task_readiness as readiness, task_queue, task_recovery, task_branches, task_projects, project_settings

te = fixtures.te


class DirectLifecycle(fixtures.QueueFixture):
    def approved_without_launch(self):
        self.write(fixtures.todo_ticket(granted=False))
        board = self.board_obj()
        result = te.request_execution(board, self.httpd.execution_config(), 5, expected_revision=1,
                                      actor="human", now=te._now(), probe=fixtures.ok_probe)
        request = result["approval_request"]
        board.decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                     binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="test")
        return request

    def interrupted_start(self, *, after_ticket):
        approval = self.approved_without_launch()
        revision = self.ticket(5)["board"]["revision"]
        original = te.store._replace_atomically
        def fail(path, doc):
            if path == self.path(5):
                if after_ticket:
                    original(path, doc)
                raise OSError("simulated crash at Start's durable ticket boundary")
            return original(path, doc)
        kwargs = dict(request_id="durable-start-operation", expected_revision=revision, actor="human",
                      now=te._now(), probe=fixtures.ok_probe)
        with mock.patch.object(te.store, "_replace_atomically", side_effect=fail):
            with self.assertRaises(OSError):
                te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, **kwargs)
        self.assertTrue(self.ledger().get("pending_ticket_commit"))
        self.assertIsNone(te.begin_dispatch(self.board_obj(), 5, "5-w1"))
        result = te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, **kwargs)
        self.assertTrue(result["dispatch"])
        self.assertNotIn("pending_ticket_commit", self.ledger())
        self.fake_dispatch(self.board_obj(), 5, result["workflow_id"])
        repeated = te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, **kwargs)
        self.assertFalse(repeated["dispatch"])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.ledger()["consumed"], [approval["id"]])
        self.assertEqual(self.ledger()["sequence"], 1)
        self.assertEqual(len([h for h in self.ticket(5)["history"] if h.get("action") == "kickoff"]), 1)

    def test_restart_after_claim_before_ticket_finishes_same_start(self):
        self.interrupted_start(after_ticket=False)

    def test_restart_after_ticket_before_commit_acknowledgment_finishes_once(self):
        self.interrupted_start(after_ticket=True)

    def test_approval_callback_recovers_its_claim_and_ticket_commit(self):
        self.write(fixtures.todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        self.board_obj().decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                                 binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="test")
        original = te.store._replace_atomically
        def fail(path, doc):
            if path == self.path(5):
                raise OSError("simulated crash after approval and claim, before ticket write")
            return original(path, doc)
        kwargs = dict(approval_request_id=request["id"], decision="approve", actor="human", now=te._now(), probe=fixtures.ok_probe)
        with mock.patch.object(te.store, "_replace_atomically", side_effect=fail):
            with self.assertRaises(OSError):
                te.after_decision(self.board_obj(), self.httpd.execution_config(), 5, **kwargs)
        resumed = te.after_decision(self.board_obj(), self.httpd.execution_config(), 5, **kwargs)
        self.assertTrue(resumed["dispatch"])
        self.fake_dispatch(self.board_obj(), 5, resumed["workflow_id"])
        self.assertFalse(te.after_decision(self.board_obj(), self.httpd.execution_config(), 5, **kwargs)["dispatch"])
        self.assertEqual((self.ledger()["sequence"], len(self.launches)), (1, 1))

    def approve(self):
        self.write(fixtures.todo_ticket(granted=False))
        status, body = self.start()
        self.assertEqual(status, 200, body)
        request = body["approval_request"]
        status, body = self.decide_approval(5, request)
        self.assertEqual(status, 200, body)
        return request

    def stop_before_provider(self):
        self.worker_exits()
        ledger = self.ledger()
        ledger["active"].update(state="stopped", owner=None, reason="temporary readiness failure")
        te.Ledger(self.workflow, 5).write(ledger)

    def save_definition(self, revision=None, **extra):
        if revision is None:
            revision = self.ticket(5)["board"]["revision"]
        return self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": revision, "scope": {"summary": "Add the widget; #82 is a historical example"},
            **extra})

    def test_stopped_claim_save_and_explicit_clarification_are_idempotent(self):
        old = self.approve()
        self.stop_before_provider()
        revision = self.ticket(5)["board"]["revision"]
        fields = {"approve_clarification": True, "note": "Approved clarification: #82 is historical only"}
        status, body = self.save_definition(revision, **fields)
        self.assertEqual(status, 200, body)
        ticket, ledger = self.ticket(5), self.ledger()
        self.assertIsNone(ledger["active"])
        self.assertEqual(len(ledger["history"]), 1)
        self.assertEqual(ledger["history"][0]["workflow_id"], "5-w1")
        self.assertEqual(ticket["definition_provenance"]["previous_approval"], old["id"])
        settings = te.effective_settings(task_projects.context(self.board_obj(), self.httpd.execution_config(), 5)[1], ticket)[0]
        self.assertEqual(te.authorization(ticket, ticket["board"]["revision"], te.execution_digest(ticket, settings), ledger)[0], "authorized_approval")
        status, body = self.save_definition(revision, **fields)
        self.assertEqual((status, body.get("replayed")), (200, True), body)
        self.assertEqual(self.ticket(5), ticket)
        self.assertEqual(len(self.ledger()["history"]), 1)
        self.assertEqual(len(self.launches), 1)

    def test_save_crash_after_claim_settlement_resumes_original_operation(self):
        self.approve()
        self.stop_before_provider()
        board = self.board_obj()
        revision = self.ticket(5)["board"]["revision"]
        original = readiness.store._replace_atomically
        def crash_ticket(path, doc):
            if path == self.path(5):
                raise OSError("simulated crash between ledger settlement and ticket save")
            return original(path, doc)
        kwargs = dict(expected_revision=revision, actor="human", now=te._now(), via="test",
                      definition={"scope": {"summary": "Clarified widget"}}, note="approved clarification",
                      approve_clarification=True, config=self.httpd.execution_config(), runs_dir=self.runs)
        with mock.patch.object(readiness.store, "_replace_atomically", side_effect=crash_ticket):
            with self.assertRaises(OSError):
                readiness.save(board, 5, **kwargs)
        self.assertEqual(self.ledger()["definition_operation"]["state"], "prepared")
        self.assertEqual(self.start(request_id="different-start-id")[0], 409)
        result = readiness.save(board, 5, **kwargs)
        self.assertIn("Clarified", result["saved"]["scope"]["summary"])
        self.assertEqual(len(self.ledger()["history"]), 1)
        self.assertEqual(readiness.save(board, 5, **kwargs)["replayed"], True)

    def test_ticket_save_before_approval_crash_replays_same_decision(self):
        self.approve()
        self.stop_before_provider()
        revision = self.ticket(5)["board"]["revision"]
        kwargs = dict(expected_revision=revision, actor="human", now=te._now(), via="test",
                      definition={"scope": {"summary": "Clarified widget"}}, note="approved clarification",
                      approve_clarification=True, config=self.httpd.execution_config(), runs_dir=self.runs)
        with mock.patch.object(readiness, "_finish_clarification", side_effect=OSError("simulated restart")):
            with self.assertRaises(OSError):
                readiness.save(self.board_obj(), 5, **kwargs)
        request_id = self.ticket(5)["definition_provenance"]["clarification_request"]
        result = readiness.save(self.board_obj(), 5, **kwargs)
        self.assertTrue(result["replayed"])
        self.assertEqual(self.ticket(5)["approvals"]["task_execute"]["request_id"], request_id)
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 2)

    def test_live_or_uncertain_ownership_never_releases_claim(self):
        self.approve()
        ledger = self.ledger()
        ledger["active"]["state"] = "stopped"
        te.Ledger(self.workflow, 5).write(ledger)
        status, body = self.save_definition()
        self.assertEqual(status, 409, body)
        self.assertIn("worker-lock", body["error"])
        self.worker_exits()
        (self.runs / "5-unknown.json").write_text("{unreadable")
        status, body = self.save_definition()
        self.assertEqual(status, 409, body)
        self.assertIn("not settled", body["error"])
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")

    def test_failed_dispatch_reuses_exact_approval_but_changed_scope_does_not(self):
        request = self.approve()
        self.worker_exits()
        te.dispatch_failed(self.board_obj(), 5, "5-w1", "simulated worker process launch failure")
        self.to_todo()
        ticket = self.ticket(5)
        settings = te.effective_settings(task_projects.context(self.board_obj(), self.httpd.execution_config(), 5)[1], ticket)[0]
        self.assertEqual(te.authorization(ticket, ticket["board"]["revision"], te.execution_digest(ticket, settings), self.ledger())[0], "authorized_approval")
        changed = copy.deepcopy(ticket)
        changed["scope"]["summary"] = "Entirely different work"
        self.assertEqual(te.authorization(changed, ticket["board"]["revision"], te.execution_digest(changed, settings), self.ledger())[0], "stale")
        status, body = self.start(request_id="retry-launch-0001")
        self.assertEqual((status, body["outcome"]), (202, "dispatched"), body)
        self.assertEqual(self.ledger()["active"]["authorization"]["approval_request_id"], request["id"])
        self.assertEqual(self.ledger()["consumed"], [request["id"]])

    def test_recoverable_queued_task_resumes_once_and_reaches_human_acceptance(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 0,
                                      "unattended": {"validation_retries": 2, "recovery_retries": 2}}})
        self.write(fixtures.todo_ticket())
        self.assertEqual(self.add(5)[0], 200)
        self.chain()
        self.assertEqual(len(self.launches), 1)
        self.stop_before_provider()
        ticket = self.ticket(5)
        ticket["blocker"] = {"reason": "temporary environment unavailable"}
        self.write(ticket)  # external dependency state, not an editable board field
        self.chain()
        self.assertTrue(any(e["task_id"] == 5 for e in self.queue()["parked"]))
        self.assertEqual(len(self.launches), 1)
        ticket = self.ticket(5)
        ticket["blocker"] = None
        self.write(ticket)
        self.chain()
        self.assertEqual(len(self.launches), 1)  # a generic stopped claim is not automatic restoration consent
        self.to_todo()
        status, resumed = self.start(request_id="explicit-stopped-recovery")
        self.assertEqual((status, resumed.get("dispatch")), (202, True), resumed)
        self.assertEqual(len(self.launches), 2)
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1", "5-w1"])
        self.chain()
        self.assertEqual(len(self.launches), 2)
        with mock.patch.object(continuation.task_evidence, "RUN_SUITE", return_value={"exit_code": 0, "output": continuation.PASS, "error": None}), \
                mock.patch.object(continuation.task_evidence, "FINGERPRINT", return_value="fixed-fixture-tree"):
            self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertEqual([a["role"] for a in self.ledger()["active"]["attempts"] if a.get("provider") != "local"], ["writer", "reviewer"])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        card = self.board()[5]
        request = next(a for a in card["approvals"] if a["action"] == "workflow_complete" and a["effective_state"] == "pending")
        status, body = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "workflow_complete", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual((status, body.get("closed_automatically")), (200, True), body)
        self.assertEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(len(self.launches), 2)

    def test_historical_reference_is_not_an_execution_dependency(self):
        self.write(fixtures.todo_ticket(82, granted=False))
        self.write(fixtures.todo_ticket(scope={"summary": "Use #82's past stop as a regression example"}))
        self.assertEqual(te.declared_dependencies(self.ticket(5)), [])
        status, body = self.start()
        self.assertEqual((status, body["outcome"]), (202, "dispatched"), body)
        self.worker_exits()
        self.stop_before_provider()
        with self.assertRaisesRegex(te.store.StoreError, "claimed"):
            self.board_obj().relate(5, depends_on=82, actor="human", now=te._now())
        self.write(fixtures.todo_ticket(6))
        self.board_obj().relate(6, depends_on=82, actor="human", now=te._now())
        self.assertIn("explicit dependency #82 is not complete", "; ".join(te.dependency_problems(self.board_obj(), self.ticket(6))))
        self.assertEqual(len(self.launches), 1)

    def test_operator_pause_survives_restart_and_prevents_all_queue_side_effects(self):
        board = self.board_obj()
        project_settings.update(board, str(self.repo.resolve()), mode="managed", paused=True,
                                expected_revision=project_settings.load(board)["revision"])
        self.write(fixtures.todo_ticket())
        self.add(5)
        before = task_queue.QueueStore(self.workflow).load()
        with mock.patch.object(task_branches, "perform_checkpoint", side_effect=AssertionError("no checkpoint while paused")):
            self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(task_queue.QueueStore(self.workflow).load(), before)
        self.assertTrue(project_settings.preference(self.board_obj(), self.repo)["paused"])
        self.assertIsNone(self.ledger()["active"])


class ProgressConditions(unittest.TestCase):
    def test_condition_target_swaps_are_changed_failures(self):
        prefix = ("The command_tee.py output capture loses diagnostics from a recognized test runner "
                  "despite the complete evidence file remaining available to the next phase. It drops ")
        for conjunction in ("and", "or", "but", "whereas", "while", "versus"):
            with self.subTest(conjunction=conjunction):
                first = prefix + f"stdout during shutdown {conjunction} stderr on cancellation"
                second = prefix + f"stdout on cancellation {conjunction} stderr during shutdown"
                self.assertFalse(task_recovery.same_text(first, second))
                self.assertTrue(task_recovery.same_text(first, first))
                self.assertFalse(task_recovery.same_failure((first, [("code", "AC3", first)]),
                                                          (second, [("code", "AC3", second)])))
                if conjunction in ("and", "or"):
                    self.assertTrue(task_recovery.same_text(
                        prefix + f"stdout {conjunction} stderr during shutdown",
                        prefix + f"stderr {conjunction} stdout during shutdown"))


class FinishStartPage(fixtures.KickoffFixture):
    page = fixtures.StartPage.page
    real = fixtures.StartPage.real

    def test_reload_finishes_recorded_start_through_existing_control_and_http_handler(self):
        self.write(fixtures.todo_ticket())
        self.httpd.execution_dispatch = lambda *args: None  # lost process between claim and dispatch
        self.start(request_id="durable-browser-start")
        card = self.board()[5]
        self.assertEqual(card["execution"]["state"], "start_interrupted")
        self.assertTrue(card["execution"]["active"])  # a claim exists; no worker is reported running
        self.assertEqual(card["execution"]["recovery"]["request_id"], "durable-browser-start")
        responses = self.real()
        responses["/api/tasks/5/start"] = {"body": {"ok": True, "outcome": "dispatched", "task_id": 5,
            "message": "Finished the original Start", "card": {**card, "execution": {
                "state": "launching", "label": "launching", "active": True, "workflow_id": "5-w1"}}}}
        shots = self.page("#kanban", responses, [{"snapshot": "before"},
            {"click": '#lanes .card[data-id="5"] .start'}, {"snapshot": "after"}])
        self.assertEqual(shots["before"]["kanban"]["start"]["5"], {"text": "Finish start", "disabled": False})
        request = next(r for r in shots["after"]["requests"] if r["path"] == "/api/tasks/5/start")
        self.assertEqual(request["body"], {"request_id": "durable-browser-start", "expected_revision": 1})
        self.httpd.execution_dispatch = self.fake_dispatch
        status, body = self.call("POST", request["path"], request["body"])
        self.assertEqual(status, 202, body)
        self.call("POST", request["path"], request["body"])
        self.assertEqual((self.ledger()["sequence"], len(self.launches)), (1, 1))


class RecoveryTransitions(continuation.ClassifiedFixture):
    def test_cleared_explicit_dependency_rejoins_queue_without_blocking_independent_work(self):
        self.write(fixtures.todo_ticket(82, granted=False))
        self.write(fixtures.todo_ticket(relations=[{"type": "depends_on", "task_id": 82}]))
        self.add(5)
        self.assertEqual(self.launches, [])
        self.assertTrue(self.queue()["parked"])
        self.write(fixtures.todo_ticket(6))
        self.add(6)
        self.assertEqual(self.launched(6), ["6-w1"])
        self.assertEqual(self.run_to_end(6), "awaiting_gate")
        self.close_historically(82)
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.chain()
        self.assertEqual(self.launched(5), ["5-w1"])

    def test_approved_queued_clarification_rejoins_after_safe_claim_settlement(self):
        self.write(fixtures.todo_ticket(granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.decide_approval(5, request)
        self.worker_exits()
        ledger = self.ledger()
        ledger["active"].update(state="stopped", owner=None, reason="temporary readiness hold")
        te.Ledger(self.workflow, 5).write(ledger)
        with mock.patch.object(fixtures, "ok_probe", return_value=[{"id": "suite:fixture", "state": "problem", "detail": "temporary environment unavailable"}]):
            self.chain()
        self.assertTrue(self.queue()["parked"])
        revision = self.ticket(5)["board"]["revision"]
        payload = {"expected_revision": revision, "scope": {"summary": "Add the widget; #82 is historical only"},
                   "approve_clarification": True, "note": "Human approved clarification; same execution settings"}
        status, body = self.call("POST", "/api/tasks/5/definition/save", payload)
        self.assertEqual(status, 200, body)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w2")])
        self.chain()
        self.assertEqual(self.launched(5), ["5-w1", "5-w2"])
        self.assertEqual(self.active()["authorization"]["approval_request_id"], self.ticket(5)["definition_provenance"]["clarification_request"])

    def test_clarification_never_reapproves_changed_budget_settings(self):
        self.write(fixtures.todo_ticket(granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.decide_approval(5, request)
        self.worker_exits()
        ledger = self.ledger()
        ledger["active"].update(state="stopped", owner=None)
        te.Ledger(self.workflow, 5).write(ledger)
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": continuation.PROFILE, "budget": {"max_minutes": 300}}})
        status, body = self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.ticket(5)["board"]["revision"], "scope": {"summary": "Clarified widget"},
            "approve_clarification": True, "note": "Human clarification, not a new budget"})
        self.assertEqual(status, 409, body)
        self.assertIn("unchanged settings", body["error"])
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")

    def test_pre_provider_failure_recovers_without_callback_or_second_consent_then_finishes(self):
        self.write(fixtures.todo_ticket(granted=False))
        status, body = self.add(5)
        self.assertEqual(status, 200, body)
        request = body["approval"]["approval_request"]
        dispatches = []
        def flaky(board, task_id, workflow_id):
            dispatches.append(workflow_id)
            if len(dispatches) == 1:
                _, lock = te.begin_dispatch(board, task_id, workflow_id)
                lock.close()
                te.dispatch_failed(board, task_id, workflow_id, "simulated process launch failure; no worker exists")
            else:
                self.fake_dispatch(board, task_id, workflow_id)
        self.httpd.execution_dispatch = flaky
        status, body = self.decide_approval(5, request)
        self.assertEqual(status, 200, body)
        self.assertEqual(dispatches, ["5-w1", "5-w2"], {"eligibility": task_queue._authorized(self.board_obj(), self.httpd.execution_config(), 5), "ticket": self.ticket(5), "body": body, "ledger": self.ledger(), "queue": self.queue()})
        self.assertEqual(self.ledger()["active"]["authorization"]["approval_request_id"], request["id"])
        self.assertEqual(self.active()["recovery"]["recovery_retries"], 1)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertEqual([a["role"] for a in self.active()["attempts"]], ["writer", "reviewer"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)
        self.assertEqual(len(self.ledger()["consumed"]), 1)
        self.assertEqual(len(self.ledger()["history"]), 1)
        self.assertTrue(self.ledger()["history"][0]["pre_provider_failure"])
        card = self.board()[5]
        final = next(a for a in card["approvals"] if a["action"] == "workflow_complete" and a["effective_state"] == "pending")
        status, body = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": final["id"], "action": "workflow_complete", "gate_id": final["gate_id"],
            "binding": final["binding_token"], "decision": "approve"})
        self.assertEqual((status, self.ticket(5)["status"]), (200, "DONE"), body)
        self.assertEqual(dispatches, ["5-w1", "5-w2"])
        self.write(fixtures.todo_ticket(6))
        self.add(6)
        self.assertEqual(dispatches, ["5-w1", "5-w2", "6-w1"])
        self.chain()
        self.assertEqual(dispatches, ["5-w1", "5-w2", "6-w1"])

    def test_dispatch_recovery_is_bounded_and_independent_work_is_not_stranded(self):
        failures = []
        def failing(board, task_id, workflow_id):
            if task_id == 6:
                return self.fake_dispatch(board, task_id, workflow_id)
            failures.append(workflow_id)
            _, lock = te.begin_dispatch(board, task_id, workflow_id)
            lock.close()
            te.dispatch_failed(board, task_id, workflow_id, "simulated unavailable worker launcher")
        self.httpd.execution_dispatch = failing
        self.write(fixtures.todo_ticket())
        self.add(5)
        self.assertEqual(failures, ["5-w1", "5-w2", "5-w3"])
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["history"][-1]["recovery"]["recovery_retries"], 2)
        self.assertFalse(any(r.get("attempts") for r in self.ledger()["history"]))
        self.write(fixtures.todo_ticket(6))
        self.add(6)
        self.assertEqual(self.launched(6), ["6-w1"])
        self.assertEqual(len(failures), 3)

    def test_changed_conditions_after_diagnosis_continue_to_passing_review(self):
        self.corrections_change_checkout = True
        prefix = "The command_tee.py capture retains a complete log but loses the required diagnostic output: "
        first = continuation.finding("code", "conditions", summary=prefix + "Keep stdout during shutdown or stderr on cancellation")
        changed = {**first, "summary": prefix + "Keep stdout on cancellation or stderr during shutdown"}
        state, calls = self.go(continuation.review("fail", first), continuation.review("fail", first),
                               continuation.review("fail", changed), continuation.review("pass"))
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual(self.kinds(), [te.DIAGNOSIS])
        self.assertEqual(self.completed_corrections(), 3)
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "correction", "reviewer", "correction", "reviewer", "correction", "reviewer"])

    def test_definition_settlement_preserves_retries_and_recorded_budget_across_restart(self):
        self.suite_outputs = [continuation.LOST_RUNTIME] * 3
        self.assertEqual(self.go()[0], "stopped")
        before = copy.deepcopy(self.active())
        self.assertEqual(before["recovery"]["validation_retries"], 2)
        ticket = self.ticket(5)
        # This fixture has a standing human grant; saving does not manufacture a new grant.
        readiness.save(self.board_obj(), 5, expected_revision=ticket["board"]["revision"], actor="human",
                        now=te._now(), via="test", definition={"scope": {"summary": "Clarified widget scope"}},
                        runs_dir=self.runs)
        self.assertIsNone(self.ledger()["active"])
        body = self.generic_start(request_id="continue-saved-definition")
        self.assertEqual(body["outcome"], "dispatched", body)
        current = self.ledger()["active"]
        self.assertEqual(current["recovery"]["validation_retries"], 2)
        self.assertEqual(current["recovery"]["carried_from"], before["workflow_id"])
        self.assertEqual(self.ledger()["history"][-1]["attempts"], before["attempts"])
        # Already-spent validation allowance is not refilled by the save/restart.
        self.suite_outputs = [continuation.LOST_RUNTIME] * 3
        state, _ = self.go()
        self.assertEqual(state, "stopped")
        self.assertEqual(self.active()["recovery"]["validation_retries"], 2)

    def test_admitted_phase_can_finish_over_budget_but_no_successor_starts(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": continuation.PROFILE, "budget": {"max_minutes": 5}}})
        def usage(records):
            return {"minutes": 6 * len(records), "usd": 0, "runs_without_time": 0, "runs_without_cost": len(records)}
        with mock.patch.object(task_recovery, "usage", side_effect=usage):
            state, calls = self.go()
        self.assertEqual((state, [c["role"] for c in calls]), ("stopped", ["writer"]))
        self.assertEqual(self.active()["recovery"]["usage"]["minutes"], 6)
        self.assertIn("phase admission, not hard runtime termination", self.active()["reason"])

    def test_final_admitted_review_reports_its_full_usage_and_keeps_human_gate(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": continuation.PROFILE, "budget": {"max_minutes": 15}}})
        def usage(records):
            return {"minutes": 10 * len(records), "usd": 0, "runs_without_time": 0, "runs_without_cost": len(records)}
        with mock.patch.object(task_recovery, "usage", side_effect=usage):
            state, calls = self.go()
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertEqual(self.active()["recovery"]["usage"]["minutes"], 20)
        self.assertIn("the admitted review finished", self.active()["reason"])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")


if __name__ == "__main__":
    unittest.main()

"""Reopening a completed task and running its revised work as a new cycle on the same card (Task 93).

Providers are simulated (test_task_kickoff's genuine recorder around scripted events); nothing real launches.

    python3 -B -m unittest discover -s task-board/tests -p 'test_reopened_cycle.py'
"""
import contextlib
import copy
import json
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from test_task_kickoff import WorkerFixture, default_reply, recorder_alive, running_record, store, te, todo_ticket
from harmony import task_queue, task_readiness
import test_companion_ui as ui

CRITERIA = ["the revised widget renders", "its regression test passes"]


class ReopenedFixture(WorkerFixture):
    """5-w1 approved, implemented, reviewed and accepted (DONE), then reopened: the 82/93-style starting point."""

    def setUp(self):
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": 2}})
        self.write(todo_ticket(granted=False))
        self.decide(self.start()[1]["approval_request"])
        self.accept("5-w1")
        self.old_graph = (self.workflow / "graphs/5.json").read_bytes()
        self.old_requests = copy.deepcopy(self.ticket(5)["approval_requests"])
        self.reopen()

    # -- helpers ------------------------------------------------------------------------------------------------

    def rev(self):
        return self.ticket(5)["board"]["revision"]

    def decide(self, request, decision="approve", **extra):
        return self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=request["id"], action=request["action"], gate_id=request["gate_id"],
            binding=request["binding_token"], decision=decision, **extra))

    def completion(self, state="pending"):
        return [r for r in self.ticket(5)["approval_requests"]
                if r["action"] == "workflow_complete" and r["state"] == state]

    def accept(self, workflow_id):
        """The workflow runs to its gate and the human's final review accepts the result."""
        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id=workflow_id), "awaiting_gate")
        self.board()  # the poll offers the final review
        status, body = self.decide(self.completion()[-1])
        self.assertEqual(status, 200, body)
        self.board()
        self.assertEqual(self.ticket(5)["status"], "DONE")

    def reopen(self):
        status, body = self.call("POST", "/api/tasks/5/reopen", {"expected_revision": self.rev()})
        self.assertEqual(status, 200, body)

    def revise(self, criteria=CRITERIA, details="Revise the widget after review"):
        status, body = self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.rev(), "scope": {"summary": details}, "acceptance_criteria": criteria})
        self.assertEqual(status, 200, body)

    def archive(self):
        return sorted((self.workflow / "executions/5").glob("5-cycle-*.graph.json"))

    def restore_legacy_hold(self):
        """Earlier releases persisted final-gate placement on the ticket. New releases project it."""
        doc = self.ticket(5)
        gate = "independent review passed; awaiting the release gate"
        action = "Inspect workflow 5-w1: " + gate
        doc["board"].update(gate=gate, next_action=action)
        doc.setdefault("lifecycle", {})["workflow_hold"] = {
            "workflow_id": "5-w1", "gate": gate, "next_action": action, "stage": "Blocked",
            "revision": doc["board"]["revision"]}
        doc["history"].append({"action": "workflow_placement", "workflow_id": "5-w1",
                               "state": "awaiting_gate", "revision": doc["board"]["revision"]})
        self.write(doc)

    def assert_current_board(self, workflow_id):
        """The card's gate/next action describe this cycle; the earlier workflow's text stays in history only."""
        doc = self.ticket(5)
        board = doc["board"]
        self.assertEqual(board["gate"], store.UNKNOWN)
        self.assertIn(f"Workflow {workflow_id} runs the reopened task's revised work", board["next_action"])
        for old in ("5-w1", "release gate", "independent review passed"):
            self.assertNotIn(old, board["next_action"] + board["gate"])
        [entry] = [e for e in doc["history"] if e.get("action") == "kickoff" and e.get("workflow_id") == workflow_id]
        hold = doc["lifecycle"]["workflow_hold"]
        self.assertEqual(entry["previous"], {"gate": hold["gate"], "next_action": hold["next_action"]})
        self.assertIn("Inspect workflow 5-w1", entry["previous"]["next_action"])
        self.assertEqual(entry["board_fields"], ["gate", "next_action", "stage"])
        placements = [e for e in doc["history"] if e.get("action") == "workflow_placement" and e["workflow_id"] == "5-w1"]
        self.assertTrue(placements)  # the earlier workflow's instructions remain in the audit
        meta = self.card_meta()
        self.assertNotIn("5-w1", json.dumps({k: meta[k] for k in ("next_action", "gate", "blocker")}))
        return entry

    def card_meta(self):
        return next(c for c in self.call("GET", "/api/board")[1]["cards"] if c["id"] == 5)["meta"]

    def fresh_start(self, request_id="start-reopened-01"):
        """Start on the revised card asks for a fresh approval; approving it starts the new cycle."""
        self.started_at = self.rev()
        body = self.start(request_id=request_id)[1]
        self.assertEqual(body["outcome"], "awaiting_approval", body)
        status, decided = self.decide(body["approval_request"])
        self.assertEqual(status, 200, decided)
        return body, decided["kickoff"]



class Reopened(ReopenedFixture):

    def test_reopen_keeps_identity_history_graph_and_approvals_and_starts_nothing(self):
        doc = self.ticket(5)
        self.assertEqual((doc["id"], doc["status"], doc["board"]["stage"]), (5, "READY", "Next"))
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(doc["approval_requests"], self.old_requests)
        self.assertEqual([e["action"] for e in doc["history"]][-1], "reopen")
        ledger = self.ledger()
        self.assertEqual([(r["workflow_id"], r["outcome"]) for r in ledger["history"]], [("5-w1", "completed")])
        self.assertIsNone(ledger["active"])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.archive(), [])
        self.assertTrue(te.reopened_cycle(doc, self.graph()))

    def test_revised_definition_is_saved_and_preparation_is_not_blocked_by_the_old_release(self):
        self.revise()
        doc = self.ticket(5)
        self.assertEqual((doc["scope"]["summary"], doc["acceptance_criteria"]),
                         ("Revise the widget after review", CRITERIA))
        report = task_readiness.readiness(self.board_obj(), self.httpd.execution_config(), 5, live=[])
        graph_check = next(c for c in report["checks"] if c["id"] == "graph")
        self.assertEqual(graph_check["state"], "ok", graph_check)
        self.assertIn("archived unchanged", graph_check["detail"])
        self.assertNotIn("nothing is left to run", json.dumps(report))
        # Request approval (preparation) offers the revised definition and the normal settings.
        status, body = self.call("POST", "/api/tasks/5/execution/request", {"expected_revision": self.rev()})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["outcome"], "awaiting_approval", body)
        offer = body["approval_request"]["execution_offer"]
        self.assertEqual((offer["scope"], offer["acceptance_criteria"], offer["correction_ceiling"]),
                         ("Revise the widget after review", CRITERIA, 2))
        self.assertNotIn("continuation", offer)
        self.assertEqual(len(self.launches), 1)

    def test_old_approval_and_standing_grant_never_start_the_revised_cycle(self):
        self.revise()
        self.assertTrue(self.ticket(5)["authorization"]["granted"])  # left from the completed cycle
        body = self.start(request_id="start-old-grant-1")[1]
        self.assertEqual(body["outcome"], "awaiting_approval", body)
        self.assertEqual(body["reason"], te.REOPENED_APPROVAL)
        self.assertNotIn("nothing is left to run", body["message"])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.archive(), [])
        # A plain ticket grant set aside by the Reopen is not consent for the revised work either.
        doc = self.ticket(5)
        doc.pop("approvals")
        self.write(doc)
        ledger = self.ledger()
        auth = te.authorization(doc, self.rev(), "x", ledger)
        self.assertEqual(auth[0], "authorized_grant")
        self.assertEqual(te.reopened_authorization(auth, doc, self.graph(), self.board_obj().graph_raw(5), ledger)[0],
                         "unauthorized")

    def test_fresh_approval_starts_one_new_cycle_and_archives_the_old_graph_byte_for_byte(self):
        self.revise()
        _, kickoff = self.fresh_start()
        self.assertEqual((kickoff["outcome"], kickoff["workflow_id"]), ("dispatched", "5-w2"), kickoff)
        [archived] = self.archive()
        self.assertEqual(archived.read_bytes(), self.old_graph)
        graph = self.graph()
        self.assertEqual(([n["state"] for n in graph["nodes"]][0], graph["config"]["correction_ceiling"]),
                         ("pending", 2))  # the normal selected ceiling, not a continuation's zero
        ledger = self.ledger()
        self.assertEqual([(r["workflow_id"], r["outcome"]) for r in ledger["history"]], [("5-w1", "completed")])
        self.assertEqual((ledger["active"]["workflow_id"], ledger["sequence"]), ("5-w2", 2))
        self.assertEqual(ledger["active"]["graph_created_at"], graph["created_at"])
        self.assertEqual(len(ledger["consumed"]), 2)
        entry = self.ticket(5)["history"][-1]
        self.assertEqual((entry["action"], entry["workflow_id"]), ("kickoff", "5-w2"))
        self.assertEqual(entry["preserved_graph"], str(archived.relative_to(self.repo)))
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1"), (5, "5-w2")])
        # The same approval and the same Start never launch again.
        replay = self.start(request_id="start-reopened-01", revision=self.started_at)[1]
        self.assertFalse(replay["dispatch"])
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(len(self.archive()), 1)

    def test_new_cycle_needs_its_own_final_acceptance_and_the_old_one_completes_nothing(self):
        self.revise()
        self.fresh_start()
        self.board()
        self.assertNotEqual(self.ticket(5)["status"], "DONE")  # the archived release completes nothing
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.assertIn("Revise the widget after review", calls[0]["prompt"])
        self.board()
        self.assertNotEqual(self.ticket(5)["status"], "DONE")  # a PASS is not acceptance
        old = [r["id"] for r in self.old_requests if r["action"] == "workflow_complete"]
        offers = self.completion()
        self.assertEqual(len(offers), 1)
        self.assertNotIn(offers[0]["id"], old)
        self.assertEqual(self.decide(offers[0])[0], 200)
        self.board()
        doc = self.ticket(5)
        self.assertEqual(doc["status"], "DONE")
        self.assertEqual(doc["approvals"]["workflow_complete"]["request_id"], offers[0]["id"])
        self.assertEqual(self.archive()[0].read_bytes(), self.old_graph)

    def test_reopening_again_repeats_safely_with_each_cycle_archived(self):
        self.revise()
        self.fresh_start()
        self.accept("5-w2")
        second = (self.workflow / "graphs/5.json").read_bytes()
        self.reopen()
        self.revise(criteria=["a third revision is covered"], details="Third pass")
        _, kickoff = self.fresh_start(request_id="start-reopened-02")
        self.assertEqual(kickoff["workflow_id"], "5-w3")
        self.assertEqual(sorted(p.read_bytes() for p in self.archive()), sorted([self.old_graph, second]))
        self.assertEqual([r["outcome"] for r in self.ledger()["history"]], ["completed", "completed"])

    def test_changed_criteria_after_the_offer_make_the_approval_stale(self):
        self.revise()
        request = self.start(request_id="start-stale-0001")[1]["approval_request"]
        self.revise(criteria=["something else entirely"])
        status, body = self.decide(request)
        self.assertEqual(status, 409, body)
        self.assertIn("stale", body["error"])
        self.assertEqual((len(self.launches), self.archive()), (1, []))
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_live_run_concurrent_starts_and_a_differing_archive_are_refused(self):
        self.revise()
        request = self.start(request_id="start-live-00001")[1]["approval_request"]
        running_record(self.runs, 5, "5-manual-writer-1")
        with recorder_alive(5, "5-manual-writer-1"):
            body = self.decide(request)[1]
        self.assertFalse(body["kickoff"]["dispatch"], body)
        self.assertEqual((len(self.launches), self.archive()), (1, []))
        (self.runs / "5-manual-writer-1.json").unlink()
        # An archive that already exists with other bytes is never overwritten; nothing starts.
        stamp = te.re.sub(r"[^0-9T]", "", json.loads(self.old_graph)["created_at"])
        clash = self.workflow / f"executions/5/5-cycle-{stamp}.graph.json"
        clash.write_text("{}")
        # The approval stood (refused, not consumed), so this Start is authorized and reaches the archive.
        status, body = self.start(request_id="start-clash-0001")
        self.assertEqual(status, 409, body)
        self.assertIn("differs", body["error"])
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        clash.unlink()
        # With approval granted (not consumed), concurrent Starts claim exactly one cycle.
        results = []
        threads = [threading.Thread(target=lambda i=i: results.append(
            self.start(request_id=f"start-race-{i:06d}", revision=self.rev()))) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([b.get("outcome") for _, b in results].count("dispatched"), 1, results)
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(len(self.archive()), 1)

    def test_the_new_cycle_card_describes_its_own_work_and_keeps_the_old_instructions_in_history(self):
        self.restore_legacy_hold()
        self.revise()
        before = self.ticket(5)
        self.assertIn("Inspect workflow 5-w1", before["board"]["next_action"])  # left by the old cycle's hold
        self.fresh_start()
        self.assert_current_board("5-w2")
        doc = self.ticket(5)
        self.assertEqual(doc["history"][:len(before["history"])], before["history"])  # appended, never rewritten
        self.assertEqual(doc["approval_requests"][:len(self.old_requests)], self.old_requests)
        self.assertEqual(doc["board"]["stage"], "In Progress")

    def test_a_human_next_action_a_ticket_blocker_or_a_pending_approval_is_left_as_it_is(self):
        self.restore_legacy_hold()
        self.revise()
        status, body = self.call("PATCH", "/api/tasks/5", {"next_action": "My own plan for the rework",
                                                           "expected_revision": self.rev()})
        self.assertEqual(status, 200, body)
        gate = self.ticket(5)["board"]["gate"]
        self.fresh_start()
        board = self.ticket(5)["board"]
        self.assertEqual(board["next_action"], "My own plan for the rework")
        self.assertEqual(board["gate"], store.UNKNOWN)  # only the hold's own gate text was replaced
        self.assertNotEqual(gate, store.UNKNOWN)
        doc, new_board, entry = self.ticket(5), dict(board), {"board_fields": ["stage"]}
        doc["lifecycle"]["workflow_hold"] = {"workflow_id": "5-w1", "gate": "g", "next_action": "n"}
        new_board.update(gate="g", next_action="n")
        for change in ({"blocker": {"reason": "a real blocker", "human_action": "fix it"}},
                       {"approval_requests": [{"state": "pending", "action": "workflow_complete"}]}):
            board_copy, entry_copy = dict(new_board), dict(entry)
            te._new_cycle_board({**doc, **change}, board_copy, entry_copy, "5-w3")
            self.assertEqual((board_copy["gate"], board_copy["next_action"], entry_copy), ("g", "n", entry), change)

    def test_queue_runs_the_approved_reopened_task_once_and_does_not_call_it_completed(self):
        self.revise()
        result = task_queue._task_result(self.board_obj(), {"entries": [], "parked": []}, [], 5, None)
        self.assertNotEqual(result["status"], "completed")
        authorized, why = task_queue._authorized(self.board_obj(), self.httpd.execution_config(), 5)
        self.assertEqual((authorized, why), (False, te.REOPENED_APPROVAL))
        # Approve the revised work (request only), then the queue's own Start path claims it exactly once.
        status, body = self.call("POST", "/api/tasks/5/execution/request", {"expected_revision": self.rev()})
        self.assertEqual(self.decide(body["approval_request"])[0], 200)
        self.assertEqual(len(self.launches), 1)  # a request-only approval starts nothing
        self.assertTrue(task_queue._authorized(self.board_obj(), self.httpd.execution_config(), 5)[0])
        board = self.board_obj()
        outcome = te.kickoff(board, self.httpd.execution_config(), 5, request_id="queue-000000000001",
                             expected_revision=self.rev(), actor="execution-queue", now=store.utc_now(),
                             request_approval=False)
        self.assertEqual((outcome["outcome"], outcome["workflow_id"]), ("dispatched", "5-w2"), outcome)
        with self.assertRaisesRegex(te.ExecutionError, "only a To Do card has Start"):
            te.kickoff(board, self.httpd.execution_config(), 5, request_id="queue-000000000002",
                       expected_revision=self.rev(), actor="execution-queue", now=store.utc_now(),
                       request_approval=False)
        self.assertEqual(len(self.launches), 1)  # te.kickoff claims; dispatch is the caller's (none here)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w2")
        self.assertEqual(len(self.archive()), 1)


class HistoricalCycleGates(ReopenedFixture):
    """Task 93's shape: a commit approved and executed after Reopen, on the earlier cycle's graph, then a new cycle
    whose final review the human approves. The earlier commit is history; real current gates still hold."""

    def earlier_commit(self, execute=True):
        board = self.board_obj()
        request = board.request_approval(5, action="commit", summary="commit the reviewed phase-1 repair",
                                         actor="t", now=store.utc_now(), via="test")["request"]
        self.assertEqual(self.decide(request)[0], 200)
        if execute:
            board.record_execution(5, request_id=request["id"], action="commit", binding=request["binding_token"],
                                   outcome="succeeded", result_ref="2a677122a859ec49", evidence=["commit-verified.json"],
                                   actor="t", now=store.utc_now(), via="test")
        return copy.deepcopy(next(r for r in self.ticket(5)["approval_requests"] if r["id"] == request["id"]))

    def new_cycle_accepted(self, required=None):
        self.revise()
        if required is not None:
            doc = self.ticket(5)
            doc["required_approvals"] = required
            self.write(doc)
        self.fresh_start()
        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.board()
        [offer] = self.completion()
        status, body = self.decide(offer)
        self.assertEqual((status, body["request"]["state"]), (200, "approved"), body)
        self.board()
        return offer, body

    def reasons(self):
        board = self.board_obj()
        graph, problem = board.graph(5)
        return store.completion_check(self.ticket(5), graph, problem)["reasons"]

    def test_an_earlier_cycles_executed_commit_is_history_not_a_gate_of_the_accepted_cycle(self):
        commit = self.earlier_commit()
        self.new_cycle_accepted()
        doc = self.ticket(5)
        self.assertEqual(doc["status"], "DONE", self.reasons())
        # The earlier commit, its decision and execution stay exactly as recorded; nothing new was granted.
        self.assertEqual(next(r for r in doc["approval_requests"] if r["id"] == commit["id"]), commit)
        self.assertEqual(doc["approvals"]["commit"]["request_id"], commit["id"])
        self.assertEqual([r["id"] for r in doc["approval_requests"] if r["action"] == "commit"], [commit["id"]])

    def test_a_commit_required_of_every_cycle_still_needs_one_in_the_current_cycle(self):
        commit = self.earlier_commit()
        self.new_cycle_accepted(required=["commit"])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertIn(f"approved commit ({commit['id']}) was granted for other task content or another work cycle",
                      " ".join(self.reasons()))

    def test_an_earlier_commit_approved_but_never_performed_still_holds_the_task_open(self):
        commit = self.earlier_commit(execute=False)
        self.new_cycle_accepted()
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertTrue(any(commit["id"] in r for r in self.reasons()), self.reasons())

    def test_a_repeated_decision_reconciles_and_a_conflicting_one_is_refused_without_a_second_start(self):
        self.revise()
        _, kickoff = self.fresh_start()
        self.assertEqual(kickoff["workflow_id"], "5-w2")
        start = next(r for r in self.ticket(5)["approval_requests"]
                     if r["action"] == "task_execute" and r["state"] == "approved"
                     and r["decision"]["at"] >= self.ticket(5)["lifecycle"]["reopened"]["at"])
        before = (self.workflow / "tickets/5.json").read_bytes()
        status, body = self.decide(start)  # a double click or network retry of the same Approve
        self.assertEqual((status, body["already_recorded"], body["request"]["state"]), (200, True, "approved"), body)
        self.assertNotIn("kickoff", body)
        self.assertEqual(len(self.launches), 2)  # 5-w1 and 5-w2 only: nothing launched again
        self.assertEqual((self.workflow / "tickets/5.json").read_bytes(), before)  # nothing written
        status, body = self.decide(start, "defer")  # a different decision on the decided request
        self.assertEqual(status, 409, body)
        self.assertIn("a decision is final", json.dumps(body))
        status, body = self.decide({**start, "binding_token": "t1.other-g-none"})
        self.assertEqual(status, 409, body)  # the same decision on another binding is not the recorded one
        self.assertEqual((self.workflow / "tickets/5.json").read_bytes(), before)

        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.board()
        [offer] = self.completion()
        self.assertEqual(self.decide(offer)[0], 200)
        self.board()
        self.assertEqual(self.ticket(5)["status"], "DONE")
        status, body = self.decide(offer)  # the retry after the task closed still reads as Approved
        self.assertEqual((status, body["already_recorded"], body["request"]["state"]), (200, True, "approved"), body)
        self.assertEqual(self.decide(offer, "request_changes", note="too late")[0], 409)


class RevisedFixture(ReopenedFixture):
    """The reopened card with its revised definition saved."""

    def setUp(self):
        super().setUp()
        self.revise()

    def request_only_approval(self):
        status, body = self.call("POST", "/api/tasks/5/execution/request", {"expected_revision": self.rev()})
        self.assertEqual((status, body.get("outcome")), (200, "awaiting_approval"), body)
        self.assertEqual(self.decide(body["approval_request"])[0], 200)
        return body["approval_request"]

    def queue_result(self):
        return task_queue._task_result(self.board_obj(), {"entries": [], "parked": []}, [], 5, None)

    def interrupted_start(self, where):
        """An authorized Start that dies at `where` ("claim": after the new graph; "graph": before it)."""
        approval = self.request_only_approval()
        target = (mock.patch.object(te, "_claim", side_effect=RuntimeError("simulated interruption"))
                  if where == "claim" else
                  mock.patch.object(te.task_graph.GraphStore, "write", side_effect=OSError("simulated interruption")))
        with target, self.assertRaises((RuntimeError, OSError)):
            te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, request_id="boundary-crash-01",
                       expected_revision=self.rev(), actor="review", now=te._now())
        return approval

    def assert_finished_once(self, approval):
        [archived] = self.archive()
        self.assertEqual(archived.read_bytes(), self.old_graph)
        ledger = self.ledger()
        self.assertIsNone(ledger["reopen_cycle"])
        [record] = ledger["reopened_cycles"]
        self.assertEqual((record["approval_request_id"], record["claimed"]), (approval["id"], "5-w2"))
        self.assertEqual(record["replaced_sha256"], te.hashlib.sha256(self.old_graph).hexdigest())
        self.assertEqual(ledger["active"]["graph_created_at"], self.graph()["created_at"])
        self.assertEqual(record["graph_created_at"], self.graph()["created_at"])
        self.assertEqual(ledger["consumed"].count(approval["id"]), 1)
        self.assertEqual([r["outcome"] for r in ledger["history"]], ["completed"])
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1"), (5, "5-w2")])


class ReopenBoundary(RevisedFixture):
    """Review findings (h93_boundary_review): an interrupted transition and a graph changed after the approval."""

    def test_interruption_after_the_new_graph_is_truthful_and_a_retry_finishes_it_once(self):
        approval = self.interrupted_start("claim")
        ledger = self.ledger()
        self.assertIsNone(ledger["active"])
        journal = ledger["reopen_cycle"]
        self.assertEqual(journal["approval_request_id"], approval["id"])
        self.assertEqual(self.graph()["created_at"], journal["graph_created_at"])
        self.assertEqual(self.archive()[0].read_bytes(), self.old_graph)
        result = self.queue_result()
        self.assertEqual((result["status"], result["reason"]), ("unfinished", te.REOPEN_INTERRUPTED))
        # Nothing but the recorded approval (or one bound to the new graph) can take the new cycle.
        doc = self.ticket(5)
        grant = te.reopened_authorization(("authorized_grant", None, "grant"), doc, self.graph(),
                                          self.board_obj().graph_raw(5), ledger)
        self.assertEqual(grant[:1] + grant[2:], ("unauthorized", te.REOPEN_INTERRUPTED))
        status, body = self.start(request_id="start-retry-0001")
        self.assertEqual((status, body["outcome"]), (202, "dispatched"), body)
        self.assertEqual(body["workflow_id"], "5-w2")
        self.assert_finished_once(approval)
        self.assertNotEqual(self.queue_result()["status"], "completed")

    def test_interruption_before_the_new_graph_keeps_the_original_and_a_retry_finishes_it(self):
        approval = self.interrupted_start("graph")
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(self.archive()[0].read_bytes(), self.old_graph)  # archived; nothing replaced yet
        self.assertEqual(self.queue_result()["status"], "unfinished")
        status, body = self.start(request_id="start-retry-0002")
        self.assertEqual((status, body["outcome"]), (202, "dispatched"), body)
        self.assert_finished_once(approval)

    def test_a_graph_changed_during_an_interrupted_transition_is_kept_and_never_started(self):
        self.interrupted_start("claim")
        graph = self.graph()
        graph["revision"] += 1
        te._graphs(self.board_obj()).write(graph)
        changed = (self.workflow / "graphs/5.json").read_bytes()
        status, body = self.start(request_id="start-retry-0003")
        self.assertEqual(status, 409, body)
        self.assertIn("changed during the interrupted start", body["error"])
        self.assertEqual(changed, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(self.archive()[0].read_bytes(), self.old_graph)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(len(self.launches), 1)

    def test_an_interrupted_launch_intent_is_finished_by_a_later_start(self):
        request = self.start(request_id="start-intent-0001")[1]["approval_request"]
        with mock.patch.object(te, "_claim", side_effect=te.ExecutionError("simulated interruption", code=409)):
            self.assertEqual(self.decide(request)[0], 200)  # the decision is recorded; the start is not
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["reopen_cycle"]["approval_request_id"], request["id"])
        status, body = self.start(request_id="start-intent-0002")
        self.assertEqual((status, body["outcome"]), (202, "dispatched"), body)
        self.assert_finished_once(request)

    def test_a_graph_changed_after_a_request_only_approval_needs_a_new_offer(self):
        approval = self.request_only_approval()
        graph = self.graph()
        graph["revision"] += 1
        graph["review_boundary_marker"] = "changed after approval"
        te._graphs(self.board_obj()).write(graph)
        changed = (self.workflow / "graphs/5.json").read_bytes()
        body = self.start(request_id="graph-stale-0001")[1]
        self.assertFalse(body.get("dispatch"), body)
        self.assertEqual((body["outcome"], body["reason"]), ("awaiting_approval", te.REOPENED_GRAPH_CHANGED))
        offer = body["approval_request"]
        self.assertNotEqual(offer["id"], approval["id"])
        self.assertEqual(offer["binding"]["graph_revision"], graph["revision"])  # the new offer is the current one
        self.assertEqual((self.archive(), len(self.launches)), ([], 1))
        self.assertEqual(changed, (self.workflow / "graphs/5.json").read_bytes())
        self.assertIsNone(self.ledger().get("reopen_cycle"))
        # The under-lock check refuses too, before any journal, archive or graph is written.
        doc = self.ticket(5)
        with te.Ledger(self.workflow, 5).locked():
            ledger = self.ledger()
            with self.assertRaisesRegex(te.ExecutionError, "graph changed after its execution approval"):
                te._begin_reopened_cycle(self.board_obj(), 5, doc, {"correction_ceiling": 2}, ledger,
                                         te.Ledger(self.workflow, 5), ("authorized_approval", approval["id"], "x"),
                                         "direct-0000001", te._now())
        self.assertIsNone(self.ledger().get("reopen_cycle"))
        self.assertEqual((self.archive(), changed), ([], (self.workflow / "graphs/5.json").read_bytes()))
        # Approving the current offer starts the cycle from the graph as it now is (archived byte for byte).
        self.assertEqual(self.decide(offer)[1]["kickoff"]["outcome"], "dispatched")
        self.assertEqual(self.archive()[0].read_bytes(), changed)

    def test_a_graph_changed_before_a_launch_intent_is_decided_cannot_be_approved(self):
        request = self.start(request_id="start-intent-0003")[1]["approval_request"]
        graph = self.graph()
        graph["revision"] += 1
        te._graphs(self.board_obj()).write(graph)
        status, body = self.decide(request)
        self.assertEqual(status, 409, body)
        self.assertIn("stale", body["error"])
        self.assertEqual((self.archive(), len(self.launches)), ([], 1))
        self.assertIsNone(self.ledger().get("reopen_cycle"))


class InterruptedFixture(RevisedFixture):
    """Review 2: every write of the approved Start of a reopened cycle (journal -> archive -> new graph -> ticket ->
    claim ledger) failing once, on the direct pre-approved Start and on the approval intent's dispatch."""

    def failpoint(self, boundary):
        """A patch that fails exactly that write the first time it happens (later writes go through)."""
        failed = []

        def once(condition, real):
            def wrapper(*args, **kwargs):
                if not failed and condition(*args):
                    failed.append(boundary)
                    raise OSError(f"simulated {boundary} write failure")
                return real(*args, **kwargs)
            return wrapper

        ledger_write, replace, fsync_dir = te.Ledger.write, te.store._replace_atomically, te.store._fsync_directory
        if boundary in ("journal", "claim"):
            condition = ((lambda _, doc: doc.get("reopen_cycle") is not None) if boundary == "journal" else
                         (lambda _, doc: (doc.get("active") or {}).get("workflow_id") == "5-w2"))
            return mock.patch.object(te.Ledger, "write", once(condition, ledger_write))
        if boundary == "archive":  # the archived bytes are written; their directory entry is not yet durable
            return mock.patch.object(te.store, "_fsync_directory", once(
                lambda path: path == self.workflow / "executions/5", fsync_dir))
        if boundary == "graph":
            return mock.patch.object(te.task_graph.GraphStore, "write",
                                     once(lambda *_: True, te.task_graph.GraphStore.write))
        return mock.patch.object(te.store, "_replace_atomically", once(  # "ticket": the kickoff entry's write
            lambda path, doc: path.name == "5.json" and doc["history"][-1].get("action") == "kickoff", replace))

    def interrupt(self, boundary, via):
        """The approved Start (`via` "start": request-only approval then Start; "intent": Start's own offer then
        its decision) fails at `boundary`; nothing is dispatched."""
        if via == "start":
            approval = self.request_only_approval()
            with self.failpoint(boundary), self.assertRaises(OSError):
                te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, request_id="boundary-start-01",
                           expected_revision=self.rev(), actor="review", now=te._now())
        else:
            approval = self.start(request_id="boundary-intent-01")[1]["approval_request"]
            # The decision is recorded; the failed write is unexpected, so the server drops that request.
            with self.failpoint(boundary), contextlib.suppress(ConnectionError):
                self.decide(approval)
        self.assertEqual(len(self.launches), 1)
        self.assertIsNone(self.ledger()["active"])
        return approval

    def kickoffs(self):
        return [e for e in self.ticket(5)["history"] if e.get("action") == "kickoff" and e.get("workflow_id") == "5-w2"]

    def recovers_once(self, boundary, via):
        approval = self.interrupt(boundary, via)
        stage = self.ticket(5)["board"]["stage"]
        self.assertEqual(stage, "In Progress" if boundary == "claim" else "Next")
        status, body = self.start(request_id=f"retry-{boundary}-{via}-1")
        self.assertEqual((status, body.get("outcome"), body.get("workflow_id")), (202, "dispatched", "5-w2"), body)
        self.assertEqual(body.get("recovered", False), boundary == "claim")
        self.assert_finished_once(approval)
        [entry] = self.kickoffs()  # one audit entry: a recovered claim appends none
        self.assertEqual(entry["preserved_graph"], self.ledger()["reopened_cycles"][0]["archive"])
        self.assertEqual(entry["authorization"], "authorized_approval")
        if via == "intent" and boundary == "claim":  # the intent's own entry; earlier, the retry's Start writes it
            self.assertEqual(entry["approval_request_id"], approval["id"])
        graph = (self.workflow / "graphs/5.json").read_bytes()
        # Repeats (a new request, the same one) neither claim, launch, archive nor audit again.
        self.assertEqual(self.start(request_id=f"retry-{boundary}-{via}-2")[0], 409)
        self.assertFalse(self.start(request_id=f"retry-{boundary}-{via}-1",
                                    revision=self.rev() - (0 if boundary == "claim" else 1))[1].get("dispatch"))
        self.assertEqual((len(self.launches), len(self.archive()), len(self.kickoffs())), (2, 1, 1))
        self.assertEqual(graph, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(self.ledger()["sequence"], 2)

    def frozen(self):
        return ((self.workflow / "tickets/5.json").read_bytes(), (self.workflow / "executions/5.json").read_bytes(),
                (self.workflow / "graphs/5.json").read_bytes(), [p.read_bytes() for p in self.archive()])

    def refused(self, request_id, needle):
        before = self.frozen()
        status, body = self.start(request_id=request_id)
        self.assertEqual(status, 409, body)
        self.assertIn(needle, body["error"])
        self.assertEqual(before, self.frozen())  # nothing written: card, ledger, graph and archive kept
        self.assertEqual(len(self.launches), 1)



class ReopenWriteBoundaries(InterruptedFixture):
    """Each write boundary on both paths, and what a recovery must refuse."""

    def test_start_interrupted_at_the_journal_write(self):
        self.recovers_once("journal", "start")

    def test_start_interrupted_after_the_archive(self):
        self.recovers_once("archive", "start")

    def test_start_interrupted_at_the_new_graph(self):
        self.recovers_once("graph", "start")

    def test_start_interrupted_at_the_ticket_write(self):
        self.recovers_once("ticket", "start")

    def test_start_interrupted_at_the_claim_ledger_write(self):
        self.recovers_once("claim", "start")

    def test_intent_interrupted_at_the_journal_write(self):
        self.recovers_once("journal", "intent")

    def test_intent_interrupted_after_the_archive(self):
        self.recovers_once("archive", "intent")

    def test_intent_interrupted_at_the_new_graph(self):
        self.recovers_once("graph", "intent")

    def test_intent_interrupted_at_the_ticket_write(self):
        self.recovers_once("ticket", "intent")

    def test_intent_interrupted_at_the_claim_ledger_write(self):
        self.recovers_once("claim", "intent")

    def test_the_recovered_claim_reuses_the_cards_current_cycle_text_without_a_ticket_write(self):
        self.restore_legacy_hold()
        self.interrupt("claim", "intent")
        ticket = (self.workflow / "tickets/5.json").read_bytes()
        self.assert_current_board("5-w2")  # written with the Start's own kickoff entry
        status, body = self.start(request_id="recover-board-001")
        self.assertEqual((status, body.get("recovered")), (202, True), body)
        after = json.loads((self.workflow / "tickets/5.json").read_bytes())
        self.assertEqual(json.loads(ticket)["history"], after["history"])  # no second entry
        self.assertEqual(json.loads(ticket)["board"], after["board"])  # no second board write
        self.assert_current_board("5-w2")

    def test_recovery_that_fails_again_and_is_retried_still_claims_once(self):
        approval = self.interrupt("claim", "start")
        before = self.frozen()
        for attempt in range(2):  # the recovery's own claim write fails; each retry reloads every store
            with self.failpoint("claim"), self.assertRaises(OSError):
                te.kickoff(self.board_obj(), self.httpd.execution_config(), 5, request_id=f"recover-crash-{attempt}",
                           expected_revision=self.rev(), actor="review", now=te._now())
            self.assertEqual(before, self.frozen())
        status, body = self.start(request_id="recover-after-restart")
        self.assertEqual((status, body.get("workflow_id"), body.get("recovered")), (202, "5-w2", True), body)
        self.assert_finished_once(approval)
        self.assertEqual(len(self.kickoffs()), 1)

    def test_changed_scope_after_the_interrupted_claim_needs_a_current_approval(self):
        self.interrupt("claim", "intent")
        doc = self.ticket(5)
        doc["acceptance_criteria"] = ["a criterion added after the approval"]
        self.write(doc)
        self.refused("recover-scope-0001", "a current execution approval is needed")

    def test_changed_config_after_the_interrupted_claim_is_refused(self):
        self.interrupt("claim", "start")
        self.configure({"execution": {"version": 1, "correction_ceiling": 1}})
        self.refused("recover-config-001", "correction ceiling is 1")

    def test_changed_graph_or_archive_after_the_interrupted_claim_is_refused(self):
        self.interrupt("claim", "start")
        graph = self.graph()
        graph["revision"] += 1
        te._graphs(self.board_obj()).write(graph)
        self.refused("recover-graph-0001", "not the one the approved start recorded")
        archived = self.archive()[0]
        te._graphs(self.board_obj()).write({**graph, "revision": graph["revision"] - 1})
        archived.write_bytes(self.old_graph + b" ")
        self.refused("recover-archive-01", "not the one the approved start recorded")

    def test_a_live_worker_or_run_is_never_overridden_by_recovery(self):
        self.interrupt("claim", "start")
        lock = te._worker_lock(self.workflow, 5)  # a worker of this task still holds its lock
        try:
            self.refused("recover-worker-001", "worker of this task is still alive")
        finally:
            lock.close()
        running_record(self.runs, 5, "5-manual-writer-2")
        with recorder_alive(5, "5-manual-writer-2"):
            self.refused("recover-running-01", "nothing more starts while a run of it is live")
        (self.runs / "5-manual-writer-2.json").unlink()
        self.assertEqual(self.start(request_id="recover-free-0001")[1].get("workflow_id"), "5-w2")
        self.assertEqual(self.start(request_id="recover-again-001")[0], 409)  # claimed: nothing overrides it
        self.assertEqual(len(self.launches), 2)

    def test_queue_dispatch_finishes_the_interrupted_claim_once(self):
        approval = self.interrupt("claim", "start")
        board, config = self.board_obj(), self.httpd.execution_config()
        refused = te.kickoff(board, config, 5, request_id="queue-000000000010", expected_revision=self.rev(),
                             actor="execution-queue", now=te._now(), request_approval=False,
                             admit=lambda: "another workflow holds the slot")
        self.assertEqual(refused["outcome"], "not_admitted")
        self.assertIsNone(self.ledger()["active"])
        outcome = te.kickoff(board, config, 5, request_id="queue-000000000011", expected_revision=self.rev(),
                             actor="execution-queue", now=te._now(), request_approval=False)
        self.assertEqual((outcome["workflow_id"], outcome["recovered"]), ("5-w2", True))
        self.assertEqual(self.ledger()["consumed"].count(approval["id"]), 1)
        self.assertEqual(len(self.kickoffs()), 1)

    def test_a_card_moved_on_or_a_claim_present_is_not_recovered(self):
        self.interrupt("claim", "start")
        doc, ledger = self.ticket(5), self.ledger()
        state = store._normalise_board(doc.get("board"), doc)
        entry = te._interrupted_reopen_kickoff(5, doc, state, ledger)
        self.assertEqual(entry["workflow_id"], "5-w2")
        self.assertIsNone(te._interrupted_reopen_kickoff(5, doc, {**state, "stage": "Blocked"}, ledger))
        self.assertIsNone(te._interrupted_reopen_kickoff(5, doc, state, {**ledger, "sequence": 2}))
        self.assertIsNone(te._interrupted_reopen_kickoff(5, doc, state, {**ledger, "active": {"workflow_id": "x"}}))
        self.assertIsNone(te._interrupted_reopen_kickoff(
            5, doc, state, {**ledger, "reopen_cycle": {**ledger["reopen_cycle"], "request_id": "another-start"}}))


class RecoveryView(InterruptedFixture):
    """What the card's execution view reports for an interrupted Start of a reopened cycle (read only)."""

    def card(self):
        status, body = self.call("GET", "/api/board")
        self.assertEqual(status, 200, body)
        return next(c for c in body["cards"] if c["id"] == 5)

    def test_the_lost_claim_is_described_with_its_exact_recovery_and_the_poll_writes_nothing(self):
        self.interrupt("claim", "start")
        before = self.frozen()
        for _ in range(2):  # board polls (reconcile, placement sync, final review sync) leave it exactly as it is
            card = self.card()
        self.assertEqual(before, self.frozen())
        execution = card["execution"]
        self.assertEqual((execution["state"], execution["label"], execution["active"], execution["workflow_id"]),
                         ("start_interrupted", "Revised workflow start interrupted", False, None))
        self.assertEqual(execution["reason"], te.REOPEN_INTERRUPTED)
        self.assertEqual(execution["recovery"], {"action": "finish_start", "label": "Finish start",
                                                 "workflow_id": "5-w2", "request_id": "boundary-start-01",
                                                 "revision": self.rev()})
        self.assertIn("Press Finish start: it claims workflow 5-w2 once", execution["next_action"])
        self.assertEqual(card["board"]["stage"], "In Progress")  # not moved away from where it is recoverable
        self.assertNotIn("completed", json.dumps(execution))  # the previous cycle's outcome is not this one's

    def test_an_interruption_before_the_ticket_offers_the_normal_start_only(self):
        self.interrupt("graph", "intent")
        card = self.card()
        self.assertEqual((card["board"]["stage"], card["execution"]["state"], card["execution"]["recovery"]),
                         ("Next", "start_interrupted", None))
        self.assertTrue(card["execution"]["next_action"].startswith("Press Start"))

    def test_a_live_or_uncertain_run_is_shown_as_such_never_as_recoverable(self):
        self.interrupt("claim", "start")
        running_record(self.runs, 5, "5-manual-writer-3")
        with recorder_alive(5, "5-manual-writer-3"):
            execution = self.card()["execution"]
        self.assertEqual(execution["state"], "running")
        self.assertNotIn("recovery", execution)

    def test_other_cards_and_the_finished_claim_are_unaffected(self):
        before = self.card()["execution"]  # reopened and revised, nothing interrupted
        self.assertNotEqual(before["state"], "start_interrupted")
        self.assertNotIn("recovery", before)
        self.interrupt("claim", "start")
        self.assertEqual(self.start(request_id="view-finish-0001")[1]["workflow_id"], "5-w2")
        after = self.card()["execution"]
        self.assertEqual((after["workflow_id"], after["active"]), ("5-w2", True))
        self.assertNotIn("recovery", after)


@unittest.skipUnless(ui.JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class RecoveryControlPage(InterruptedFixture):
    """The card's control in the page (jsdom), on the real server's board payload."""

    page = ui.CompanionPage.page
    CARD = '#lanes .card[data-id="{}"]'

    def responses(self, extra_cards=()):
        board = self.call("GET", "/api/board")[1]
        board["cards"] += list(extra_cards)
        responses = ui.payloads([], [])
        responses["/api/board"] = {"body": board}
        return responses, next(c for c in board["cards"] if c["id"] == 5)

    @staticmethod
    def variant(card, task_id, stage, execution):
        return {**copy.deepcopy(card), "id": task_id, "display": f"Task #{task_id}",
                "board": {**card["board"], "stage": stage}, "execution": execution}

    def test_finish_start_is_offered_beside_its_explanation_only_for_the_exact_interrupted_claim(self):
        self.interrupt("claim", "start")
        responses, card = self.responses()
        ex = card["execution"]
        variants = [
            self.variant(card, 6, "In Progress", {**ex, "recovery": None}),  # no exact recovery described
            self.variant(card, 7, "In Progress", {**ex, "recovery": {**ex["recovery"], "revision": 1}}),  # stale
            self.variant(card, 8, "In Progress", {"state": "running", "label": "running (recorder confirmed)",
                                                  "active": True, "workflow_id": "8-w1", "run_id": "r"}),
            self.variant(card, 9, "In Progress", {"state": "dispatch_pending", "label": "dispatch pending",
                                                  "active": True, "workflow_id": "9-w1"}),
            self.variant(card, 10, "In Progress", None),
            self.variant(card, 11, "Next", {**ex, "recovery": None}),  # interrupted before its ticket: plain Start
        ]
        responses["/api/board"]["body"]["cards"] += variants
        check = f'''(() => {{ const c = document.querySelector('{self.CARD.format(5)}');
            const next = c.querySelector('.next-action').textContent, b = c.querySelector('.start');
            if (!next.includes('Press Finish start: it claims workflow 5-w2 once')) throw Error('next: ' + next);
            if (!b.title.includes('otherwise it refuses and changes nothing')) throw Error('title: ' + b.title);
            if (b.getAttribute('aria-label') !== 'Finish start for task #5 (workflow 5-w2)') throw Error('aria');
            if (!c.querySelector('.flags').textContent.includes('Revised workflow start interrupted')) throw Error('badge'); }})()'''
        shots = self.page("#kanban", responses, [{"eval": check}, {"snapshot": "board"}])
        kanban = shots["board"]["kanban"]
        self.assertEqual(kanban["start"]["5"], {"text": "Finish start", "disabled": False})
        self.assertEqual(kanban["actions"]["5"], ["Finish start", "Inspect", "Cancel"])
        shown = kanban["blocker"]["5"]["text"]
        self.assertTrue(shown.endswith("…"))
        self.assertTrue(te.REOPEN_INTERRUPTED.startswith(shown[:-1]))
        self.assertEqual(ex["reason"], te.REOPEN_INTERRUPTED)
        self.assertEqual(kanban["blocker"]["5"]["source"], "execution")
        for other in ("6", "7", "8", "9", "10"):
            self.assertIsNone(kanban["start"][other], other)
            self.assertNotIn("Finish start", kanban["actions"][other])
        self.assertEqual(kanban["start"]["11"], {"text": "Start", "disabled": False})
        self.assertEqual(shots["board"]["requests"], [])  # rendering sends nothing

    def test_a_click_sends_the_idempotent_start_at_the_current_revision_and_shows_a_refusal(self):
        self.interrupt("claim", "start")
        responses, _ = self.responses()
        self.configure({"execution": {"version": 1, "correction_ceiling": 1}})  # changed after the interruption
        status, refusal = self.start(request_id="page-stale-00001")
        self.assertEqual(status, 409, refusal)
        responses["/api/tasks/5/start"] = {"status": 409, "body": refusal}
        before = self.frozen()
        shots = self.page("#kanban", responses, [{"click": self.CARD.format(5) + " .start"}, {"snapshot": "sent"}])
        [sent] = shots["sent"]["requests"]
        self.assertEqual((sent["path"], sent["method"], sent["body"]["expected_revision"]),
                         ("/api/tasks/5/start", "POST", self.rev()))
        self.assertRegex(sent["body"]["request_id"], r"^start-[0-9a-f]{24}$")
        self.assertIn("cannot be finished under the approval it recorded", shots["sent"]["status"]["text"])
        self.assertIn("correction ceiling is 1", shots["sent"]["status"]["text"])
        self.assertEqual(before, self.frozen())
        self.assertEqual(len(self.launches), 1)


@unittest.skipUnless(ui.CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class RecoveryControlRendered(InterruptedFixture):
    """Real Chrome against this Companion's real server and store: desktop and narrow, refusal, then Finish start."""

    BUTTON = '#lanes .card[data-id="5"] .start'
    SIZES = {"desktop": {"width": 1280, "height": 800}, "narrow": {"width": 390, "height": 844}}

    def browser(self, steps):
        evidence = os.environ.get("HARMONY_BROWSER_EVIDENCE")
        steps = [dict(s, screenshot=str(Path(evidence) / s["screenshot"])) if "screenshot" in s else s
                 for s in steps if "screenshot" not in s or evidence]
        out = ui.run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=steps, static={}, responses={})
        self.assertEqual(out["errors"], [])
        return out["snapshots"]

    def visible(self, label):
        return [{"viewport": self.SIZES[label]}, {"goto": "#kanban"},
                {"waitFor": f"document.querySelector('{self.BUTTON}')?.hidden === false", "timeout": 15000},
                {"eval": f"document.querySelector('{self.BUTTON}').scrollIntoView({{block: 'center'}})"},
                {"layout": label, "within": "body"}, {"screenshot": f"{label}-finish-start.png"}]

    def assert_fits(self, shot, name):
        self.assertTrue(shot["found"], name)
        self.assertLessEqual(shot["pageScrollWidth"], shot["viewport"]["width"], name)
        self.assertEqual(shot["overflowing"], [], name)

    def test_finish_start_at_desktop_and_narrow_refused_while_a_worker_lives_then_claims_once(self):
        self.interrupt("claim", "start")
        self.assertEqual(self.call("POST", "/api/tour", {"status": "skipped"})[0], 200)
        self.assertEqual(self.call("POST", "/api/setup", {"dismissed": True})[0], 200)
        before = self.frozen()
        lock = te._worker_lock(self.workflow, 5)  # a worker of this task is still alive
        try:
            shots = self.browser(self.visible("narrow") + self.visible("desktop") + [
                {"click": self.BUTTON},
                {"waitFor": "document.getElementById('status').textContent.includes('still alive')", "timeout": 15000},
                {"layout": "refused", "within": "body"}, {"screenshot": "desktop-refused.png"}])
        finally:
            lock.close()
        for name in ("narrow", "desktop", "refused"):
            self.assert_fits(shots[name], name)
        self.assertIn("Finish start", shots["narrow"]["text"])
        self.assertIn("Press Finish start", shots["desktop"]["text"])
        self.assertEqual(before, self.frozen())
        self.assertEqual(len(self.launches), 1)
        card = '#lanes .card[data-id="5"]'
        shots = self.browser(self.visible("narrow") + [
            {"click": self.BUTTON},
            {"waitFor": "document.getElementById('status').textContent.includes('Finished the interrupted start')",
             "timeout": 15000},
            {"waitFor": f"document.querySelector('{self.BUTTON}')?.hidden === true", "timeout": 15000},
            {"eval": f"document.querySelector('{card}').scrollIntoView({{block: 'center'}})"},
            {"layout": "finished", "within": card}, {"screenshot": "narrow-finished.png"},
            {"viewport": self.SIZES["desktop"]}, {"goto": "#kanban"},
            {"waitFor": f"!!document.querySelector('{card}') && document.querySelector('{self.BUTTON}')?.hidden === true",
             "timeout": 15000},
            {"layout": "finished-desktop", "within": card}, {"screenshot": "desktop-finished.png"}])
        for name in ("finished", "finished-desktop"):
            self.assert_fits(shots[name], name)
            for old in ("Inspect workflow 5-w1", "release gate", "Finish start"):
                self.assertNotIn(old, shots[name]["text"], name)
            self.assertIn("Launch requested", shots[name]["text"], name)
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1"), (5, "5-w2")])
        self.assertEqual(len(self.kickoffs()), 1)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w2")


class Compatible(WorkerFixture):
    """Graphs that are not a reopened cycle keep their existing rules."""

    def test_a_completed_graph_without_a_reopen_still_has_nothing_to_run(self):
        self.write(todo_ticket())
        graph = te.task_graph.new_graph("5", correction_ceiling=2, investigators=0, release=True)
        for node in graph["nodes"]:
            node["state"] = "completed" if node["type"] != "correct" else "skipped"
            node["completed_at"] = graph["created_at"]
            if node["type"] == "review":
                node["outcome"] = "pass"
        self.assertFalse(te.reopened_cycle(self.ticket(5), graph))
        self.assertIn("nothing is left to run", " ".join(te.graph_problems(graph, {"correction_ceiling": 2})))

    def test_initial_start_lays_out_its_graph_as_before(self):
        state, _ = self.drive(default_reply())
        self.assertEqual(state, "awaiting_gate")
        self.assertFalse((self.workflow / "executions/5").exists() and self.archive_paths())
        self.assertNotIn("preserved_graph", [e for e in self.ticket(5)["history"] if e["action"] == "kickoff"][-1])

    def archive_paths(self):
        return list((self.workflow / "executions/5").glob("5-cycle-*.graph.json"))


if __name__ == "__main__":
    import unittest
    unittest.main()

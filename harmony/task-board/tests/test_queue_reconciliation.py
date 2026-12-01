"""Queue state follows each task's canonical records; production recorder with simulated runners only."""
import copy
import unittest

import test_companion_ui as ui
import test_task_kickoff as kickoff
from test_preparation_journey import WIDTHS, RenderedChecks
from test_task_kickoff import QueueFixture, default_reply, running_record, task_queue, te, todo_ticket


class ReconcileFixture(QueueFixture):
    def park_failed(self, task_id: int = 5) -> None:
        self.write(todo_ticket(task_id)); self.add(task_id)
        self.run_to_end(task_id, default_reply("fail"))
        self.chain()
        self.assertIn(task_id, self.parked_ids())

    def parked_ids(self) -> list[int]:
        return [e["task_id"] for e in self.queue()["parked"]]

    def raw(self) -> dict:
        return task_queue.QueueStore(self.workflow).load()

    def edit(self, change) -> None:
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            doc = qstore.load()
            change(doc)
            qstore.write(doc)

    def results(self) -> dict:
        return self.queue()["results"]

    def statuses(self) -> dict:
        return {t["task_id"]: t["status"] for t in self.results()["tasks"]}

    def continue_task(self, task_id: int = 5) -> str:
        """The human's explicit continuation of the exhausted workflow: offered, approved, dispatched outside the queue."""
        (self.repo / "review-evidence.txt").write_text("remaining review findings")
        modules = self.repo / "node_modules"
        (modules / "jsdom").mkdir(parents=True, exist_ok=True)
        (modules / "jsdom/package.json").write_text("{}")
        status, offer = self.call("POST", f"/api/tasks/{task_id}/continuation", {
            "request_id": f"continue-{task_id:08d}", "expected_revision": self.ticket(task_id)["board"]["revision"],
            "remaining_scope": "Correct the remaining findings", "evidence": ["review-evidence.txt"],
            "validation": {"jsdom_path": str(modules),
                           "test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}})
        self.assertEqual(status, 200, offer)
        status, decided = self.decide_approval(task_id, offer["approval_request"])
        self.assertEqual(decided["kickoff"]["outcome"], "dispatched", decided)
        return decided["kickoff"]["workflow_id"]

    def request_release(self, task_id: int = 5) -> dict:
        status, asked = self.call("POST", f"/api/tasks/{task_id}/approval/request", {
            "action": "workflow_complete", "gate_id": "release", "summary": "Verified and ready",
            "evidence": ["review-evidence.txt"]})
        self.assertIn(status, (200, 201), asked)
        return asked["request"]

    def approve_release(self, task_id: int = 5) -> None:
        request = self.request_release(task_id)
        status, decided = self.call("POST", f"/api/tasks/{task_id}/approval/decide", {
            "request_id": request["id"], "action": "workflow_complete", "gate_id": "release",
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual(status, 200, decided)
        self.assertEqual(self.ticket(task_id)["status"], "DONE")

    def recovered(self) -> None:
        """Failed queue attempt 5-w1, continuation 5-w2 passes review and rests at the human release gate."""
        self.park_failed()
        self.assertEqual(self.continue_task(), "5-w2")
        self.assertEqual(self.run_to_end(5), "awaiting_gate")

    def assert_no_outstanding(self, task_id: int = 5) -> None:
        queue = self.queue()
        self.assertNotIn(task_id, [e["task_id"] for e in queue["parked"] + queue["entries"]])
        self.assertNotEqual((queue.get("paused") or {}).get("task_id"), task_id)
        self.assertNotIn(task_id, [d["task_id"] for d in queue["results"]["decisions"]])


class FailedAttemptThenRecovery(ReconcileFixture):
    def test_failed_park_continuation_passing_review_then_approved_done(self):
        self.park_failed()
        self.assertEqual(self.statuses(), {5: "needs_decision"})
        self.assertEqual(self.continue_task(), "5-w2")
        self.assertEqual(self.parked_ids(), [])  # the explicit continuation replaced the parked attempt
        self.assertEqual(self.statuses(), {5: "running"})
        ledger_before = copy.deepcopy(self.ledger()["history"])

        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        # A passing review is not completion: the final human approval is still the one real decision.
        result = self.results()
        self.assertEqual(result["counts"]["ready_for_review"], 1)
        self.assertEqual(result["counts"]["needs_decision"], 0)
        self.assertEqual(result["counts"]["completed"], 0)
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(len(result["decisions"]), 1)
        self.assertIn("Final human review", result["decisions"][0]["decision"])

        self.approve_release()
        self.assert_no_outstanding()
        result = self.results()
        self.assertEqual(self.statuses(), {5: "completed"})
        self.assertEqual(result["counts"]["completed"], 1)
        self.assertEqual(result["headline"], "1 completed")
        self.assertEqual(result["decisions"], [])
        self.assertEqual(self.queue()["state"], "empty")
        self.assertEqual([x[1] for x in self.launches], ["5-w1", "5-w2"])

        # History is preserved and inspectable without overriding the latest outcome.
        self.board()  # a board read settles the workflow whose release gate completed
        self.assertEqual(self.statuses(), {5: "completed"})
        history = self.ledger()["history"]
        self.assertEqual(history[:len(ledger_before)], ledger_before)
        self.assertEqual(history[0]["workflow_id"], "5-w1")
        self.assertEqual(history[0]["outcome"], "review_failed")
        self.assertEqual(history[-1]["outcome"], "completed")
        self.assertTrue((self.workflow / "executions/5/5-w1.graph.json").is_file())
        self.assertEqual([a["workflow_id"] for a in result["tasks"][0]["earlier_attempts"]], ["5-w1"])
        self.assertEqual(self.graph()["config"]["correction_ceiling"], 0)
        outcomes = [row["outcome"] for row in self.queue()["history"]]
        self.assertIn("parked_failed", outcomes)

    def test_a_failed_continuation_stays_one_task_with_its_real_next_action(self):
        for read_while_running in (True, False):
            with self.subTest(read_while_running=read_while_running):
                task_id = 5 if read_while_running else 6
                self.park_failed(task_id)
                self.continue_task(task_id)
                if read_while_running:
                    self.assertEqual(self.parked_ids(), [])
                self.assertEqual(self.run_to_end(task_id, default_reply("fail")), "review_failed")
                results = self.results()
                self.assertEqual(self.statuses()[task_id], "needs_decision")
                rows = [t for t in results["tasks"] if t["task_id"] == task_id]
                self.assertEqual(len(rows), 1)
                self.assertEqual(len([d for d in results["decisions"] if d["task_id"] == task_id]), 1)
                self.assertEqual(rows[0]["workflow_id"], f"{task_id}-w2")
                self.assertEqual(self.ticket(task_id)["blocker"]["workflow_id"], f"{task_id}-w2")
                self.assertIn(f"{task_id}-w1", [a["workflow_id"] for a in rows[0]["earlier_attempts"]])
                self.assertEqual(rows[0]["decision"], self.ticket(task_id)["board"]["next_action"])

    def test_a_parked_row_names_the_failure_that_replaced_it(self):
        self.park_failed()
        self.continue_task()
        self.run_to_end(5, default_reply("fail"))
        self.chain(exited=(5, "5-w2"))  # the runner settles the continuation after exit
        parked = self.raw()["parked"]
        self.assertEqual([(e["task_id"], e["workflow_id"]) for e in parked], [(5, "5-w2")])
        self.assertIn("5-w2", parked[0]["reason"])


class Reconciliation(ReconcileFixture):
    def done_with_stale_state(self) -> None:
        """The persisted shape of the defect: a Done task still in the queue's waiting, parked and paused places."""
        self.recovered()
        self.approve_release()

        def stale(doc):
            doc["entries"] = [{"entry_id": "q90", "task_id": 5, "queued_at": "x", "queued_by": "ui"}]
            doc["parked"] = [{"task_id": 5, "kind": "failed", "reason": "old failure", "next_action": "old action",
                              "workflow_id": "5-w1", "at": "2020-01-01T00:00:00Z"}]
            doc["paused"] = {"task_id": 5, "kind": "failed", "reason": "old pause", "problems": [],
                             "workflow_id": "5-w1", "at": "2020-01-01T00:00:00Z", "decisions": ["retry", "skip"]}
        self.edit(stale)

    def test_refresh_restart_and_duplicate_events_are_idempotent(self):
        self.done_with_stale_state()
        board = self.board_obj()  # a restarted Companion holds nothing but the persisted state
        self.assertTrue(task_queue.reconcile(board, ()))
        qstore = task_queue.QueueStore(self.workflow)
        doc = qstore.load()
        self.assertEqual((doc["entries"], doc["parked"], doc["paused"]), ([], [], None))
        self.board()
        self.chain()  # the first advance acknowledges the ended continuation once
        settled = qstore.path.read_bytes()
        ticket, ledger, graph = copy.deepcopy(self.ticket(5)), copy.deepcopy(self.ledger()), self.graph()
        count = len(self.launches)
        for _ in range(3):
            self.assertFalse(task_queue.reconcile(self.board_obj(), ()))
            self.board(); self.queue()
            self.assertEqual(self.chain()["dispatched"], [])
            self.chain(exited=(5, "5-w2"))
        self.assertEqual(self.call("POST", "/api/tasks/5/complete",
                                   {"expected_revision": self.ticket(5)["board"]["revision"], "note": "again"})[0], 200)
        self.board()
        self.assertEqual(qstore.path.read_bytes(), settled)
        self.assertEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.ticket(5)["authorization"], ticket["authorization"])
        self.assertEqual(self.ledger(), ledger)
        self.assertEqual(self.graph(), graph)
        self.assertEqual(len(self.launches), count)
        rows = [r for r in qstore.load()["history"] if r["outcome"] == "done_reconciled"]
        self.assertEqual(len(rows), 1)  # the injected stale state; continuation already removed the old park

    def test_a_read_only_view_is_reconciled_before_anything_is_persisted(self):
        self.done_with_stale_state()
        qstore = task_queue.QueueStore(self.workflow)
        raw = qstore.path.read_bytes()
        results = task_queue.results(self.board_obj(), self.httpd.execution_config())  # `nlh task results`
        self.assertEqual(qstore.path.read_bytes(), raw)
        self.assertEqual([t["status"] for t in results["tasks"]], ["completed"])
        self.assertEqual(results["decisions"], [])
        self.assert_no_outstanding()
        self.assertNotEqual(qstore.path.read_bytes(), raw)  # the Companion's read persists it

    def test_a_busy_queue_lock_skips_the_write_but_not_the_reconciled_view(self):
        self.done_with_stale_state()
        qstore = task_queue.QueueStore(self.workflow)
        raw = qstore.path.read_bytes()
        with qstore.locked():
            self.assertFalse(task_queue.reconcile(self.board_obj(), ()))
            self.assertEqual(self.queue()["parked"], [])
        self.assertEqual(qstore.path.read_bytes(), raw)

    def test_advance_clears_done_state_without_launching_or_parking_a_superseded_attempt(self):
        self.done_with_stale_state()
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.raw()["parked"], [])
        self.assertEqual(self.ticket(5)["status"], "DONE")

    def test_live_and_uncertain_execution_keeps_its_guard_until_it_settles(self):
        self.done_with_stale_state()
        running_record(self.runs, 5, "still-uncertain", host="another-host")
        task_queue.reconcile(self.board_obj(), te.live_runs(self.runs))
        self.assertEqual([e["task_id"] for e in self.raw()["parked"]], [5])
        self.assertEqual(self.raw()["paused"]["task_id"], 5)
        self.assertEqual(self.parked_ids(), [])  # a pause displays the task's one decision
        self.assertEqual(self.queue()["paused"]["task_id"], 5)
        self.assertEqual(self.statuses(), {5: "needs_decision"})
        (self.runs / "still-uncertain.json").unlink()
        self.assertEqual(self.parked_ids(), [])

        self.edit(lambda doc: doc.update(parked=[{"task_id": 5, "kind": "failed", "reason": "r", "next_action": "a",
                                                  "workflow_id": "5-w1", "at": "t"}]))
        held = te._worker_lock(self.workflow, 5)  # a worker that has not exited
        self.addCleanup(held.close)
        self.assertEqual(self.parked_ids(), [5])
        held.close()
        self.assertEqual(self.parked_ids(), [])

    def test_an_uncertain_pause_on_a_done_task_still_needs_its_recovery_decision(self):
        self.recovered()
        self.approve_release()
        self.edit(lambda doc: task_queue._pause(doc, 5, "uncertain", "not established", te._now(),
                                                workflow_id="5-not-in-the-ledger"))
        self.assertFalse(task_queue.reconcile(self.board_obj(), ()))
        self.assertEqual(self.queue()["paused"]["task_id"], 5)
        self.assertEqual(self.queue()["state"], "paused")

    def test_a_done_current_entry_clears_only_once_its_workflow_is_settled(self):
        for i in (5, 6):
            self.write(todo_ticket(i)); self.add(i)
        self.assertEqual(self.raw()["current"]["task_id"], 5)
        self.write({**self.ticket(5), "status": "DONE", "board": {**self.ticket(5)["board"], "stage": "Done"}})
        self.assertFalse(task_queue.reconcile(self.board_obj(), ()))  # the worker still holds its lock
        self.assertEqual(self.raw()["current"]["task_id"], 5)
        self.run_to_end(5, default_reply("fail"))
        self.assertTrue(task_queue.reconcile(self.board_obj(), ()))
        doc = self.raw()
        self.assertIsNone(doc["current"])
        self.assertEqual(doc["parked"], [])
        self.assertEqual([x[0] for x in self.launches], [5])  # reconciliation itself launched nothing
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])

    def test_a_reopened_task_is_not_requeued_or_retried(self):
        self.recovered()
        self.approve_release()
        count = len(self.launches)
        ticket = self.ticket(5)
        self.assertEqual(self.call("POST", "/api/tasks/5/reopen",
                                   {"expected_revision": ticket["board"]["revision"]})[0], 200)
        self.board(); self.chain()
        self.assertEqual(self.parked_ids(), [])
        self.assertEqual(self.raw()["entries"], [])
        self.assertEqual(len(self.launches), count)

    def test_duplicate_rows_count_one_task_once(self):
        self.write(todo_ticket(9)); self.start(9, request_id="outside-holder-0009")
        for i in (5, 6):
            self.write(todo_ticket(i)); self.add(i)
        row = {"kind": "refused", "reason": "r", "next_action": "a", "workflow_id": None, "at": "t"}

        def duplicate(doc):
            doc["entries"] = [doc["entries"][0], doc["entries"][0], doc["entries"][1]]
            doc["parked"] = [{**row, "task_id": 6}, {**row, "task_id": 6, "reason": "newer"}]
        self.edit(duplicate)
        queue = self.queue()
        self.assertEqual([e["task_id"] for e in queue["entries"]], [5])
        self.assertEqual([(e["task_id"], e["reason"]) for e in queue["parked"]], [(6, "newer")])
        tasks = [t["task_id"] for t in queue["results"]["tasks"]]
        self.assertEqual(sorted(tasks), [5, 6])
        self.assertEqual(sum(queue["results"]["counts"].values()), 2)
        self.assertEqual([e["task_id"] for e in self.raw()["entries"]], [5])
        self.assertEqual(len(self.raw()["parked"]), 1)

    def test_a_refusal_is_replaced_only_by_a_workflow_claimed_after_it(self):
        self.write(todo_ticket(5)); self.write(todo_ticket(6))
        self.add(5); self.add(6)
        self.run_to_end(5); self.chain()
        earlier = "2020-01-01T00:00:00Z"
        self.edit(lambda doc: doc.update(parked=[
            {"task_id": 5, "kind": "refused", "reason": "r", "next_action": "a", "workflow_id": None, "at": "9999"}]))
        self.assertEqual(self.parked_ids(), [5])
        self.edit(lambda doc: doc["parked"][0].update(at=earlier))
        self.assertEqual(self.parked_ids(), [])


class CompletionEntryPoints(ReconcileFixture):
    def test_guarded_completion_endpoint_clears_a_waiting_task_immediately(self):
        self.write(todo_ticket(9)); self.start(9, request_id="outside-holder-0009")
        for i in (5, 6):
            self.write(todo_ticket(i, release_required=False)); self.add(i)
        status, reply = self.call("POST", "/api/tasks/5/complete",
                                  {"expected_revision": self.ticket(5)["board"]["revision"], "note": "Reported work"})
        self.assertEqual(status, 200, reply)
        doc = self.raw()  # no board read in between
        self.assertEqual([e["task_id"] for e in doc["entries"]], [6])
        self.assertEqual(doc["history"][-1]["outcome"], "done_reconciled")
        self.assertEqual(self.ticket(6)["board"]["stage"], "Next")
        self.assertEqual([x[0] for x in self.launches], [9])

    def test_completion_refused_by_its_gates_changes_nothing(self):
        self.recovered()
        status, _ = self.call("POST", "/api/tasks/5/complete",
                              {"expected_revision": self.ticket(5)["board"]["revision"], "note": "Passed review"})
        self.assertEqual(status, 409)  # passing review alone never reaches Done
        self.assertEqual(self.statuses(), {5: "ready_for_review"})
        self.assertNotEqual(self.ticket(5)["status"], "DONE")

    def test_release_decision_outside_the_companion_clears_on_the_next_read(self):
        self.park_failed()
        old_parked = self.raw()["parked"]
        self.continue_task()
        self.run_to_end(5)
        request = self.request_release()
        self.edit(lambda doc: doc.update(parked=old_parked))  # simulate persisted pre-reconciliation state
        self.board_obj().decide(5, request_id=request["id"], action="workflow_complete", gate="release",
                                binding=request["binding_token"], decision="approve", note=None, actor="human",
                                now=te._now(), via="conversation")
        self.assertEqual(self.ticket(5)["status"], "DONE")
        self.assert_no_outstanding()
        self.assertEqual(self.raw()["parked"], [])

    def test_worker_exit_of_an_unrelated_task_reconciles_a_done_task(self):
        self.park_failed()
        self.write(todo_ticket(6)); self.add(6)
        self.write({**self.ticket(5), "status": "DONE", "blocker": None,
                    "board": {**self.ticket(5)["board"], "stage": "Done"}})
        self.run_to_end(6)
        self.chain(exited=(6, "6-w1"))
        self.assertEqual(self.raw()["parked"], [])


class MixedQueue(ReconcileFixture):
    def mixed(self) -> None:
        """5 Done with a stale park, 6 genuinely parked, 7 running from the queue, 8 waiting."""
        for i in (5, 6, 7, 8):
            self.write(todo_ticket(i)); self.add(i)
        self.run_to_end(5, default_reply("fail")); self.chain()
        self.run_to_end(6, default_reply("fail")); self.chain()
        self.assertEqual(self.raw()["current"]["task_id"], 7)
        self.write({**self.ticket(5), "status": "DONE", "blocker": None,
                    "board": {**self.ticket(5)["board"], "stage": "Done"}})

    def test_only_the_done_task_leaves_and_counts_are_consistent(self):
        self.mixed()
        untouched = {i: copy.deepcopy(self.ticket(i)) for i in (6, 7, 8)}
        ledgers = {i: copy.deepcopy(self.ledger(i)) for i in (6, 7, 8)}
        for _ in range(3):
            queue = self.queue()
            self.assertEqual([e["task_id"] for e in queue["parked"]], [6])
            self.assertEqual(queue["current"]["task_id"], 7)
            self.assertEqual([e["task_id"] for e in queue["entries"]], [8])
            self.assertEqual(self.statuses(), {5: "completed", 6: "needs_decision", 7: "running", 8: "waiting"})
            counts = queue["results"]["counts"]
            self.assertEqual((counts["completed"], counts["needs_decision"], counts["running"], counts["waiting"]),
                             (1, 1, 1, 1))
            self.assertEqual([d["task_id"] for d in queue["results"]["decisions"]], [6])
            self.board()
        self.assertEqual([x[0] for x in self.launches], [5, 6, 7])
        self.assertEqual({i: self.ticket(i) for i in (6, 7, 8)}, untouched)
        self.assertEqual({i: self.ledger(i) for i in (6, 7, 8)}, ledgers)

    def test_the_parked_task_keeps_its_correction_budget_and_real_next_action(self):
        self.mixed()
        self.board()
        parked = self.queue()["parked"][0]
        self.assertIn("explicitly authorize", parked["next_action"])
        result = next(t for t in self.results()["tasks"] if t["task_id"] == 6)
        self.assertEqual(result["decision"], self.ticket(6)["board"]["next_action"])
        self.assertEqual(self.graph(6)["config"]["correction_ceiling"], 0)
        self.assertEqual(self.ticket(6)["blocker"]["reason"], "Review failed; correction limit reached.")


@unittest.skipUnless(ui.JSDOM, "jsdom required")
class ReconciledPage(ReconcileFixture):
    page = kickoff.LifecyclePage.page
    real = kickoff.LifecyclePage.real

    def test_panel_and_card_show_no_stale_decision_after_recovery(self):
        self.recovered()
        self.approve_release()
        shot = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertTrue(shot["queue"]["hidden"])
        self.assertIsNone(shot["queue"]["parked"])
        self.assertIsNone(shot["queue"]["paused"])
        result = self.results()
        self.assertEqual(result["counts"]["completed"], 1)
        self.assertEqual(result["tasks"][0]["earlier_attempts"][0]["workflow_id"], "5-w1")
        self.assertEqual(result["decisions"], [])
        self.assertNotIn("Parked", shot["kanban"]["flags"].get("5", ""))
        self.assertEqual(shot["kanban"]["lanes"]["5"], "Done")

    def test_mixed_queue_shows_each_task_once_with_its_real_state(self):
        for i in (5, 6, 7, 8):
            self.write(todo_ticket(i)); self.add(i)
        self.run_to_end(5, default_reply("fail")); self.chain()
        self.run_to_end(6, default_reply("fail")); self.chain()
        self.write({**self.ticket(5), "status": "DONE", "blocker": None,
                    "board": {**self.ticket(5)["board"], "stage": "Done"}})
        shot = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        queue = shot["queue"]
        self.assertIsNone(queue["parked"])  # failures are represented once, on their canonical card
        self.assertEqual([i["id"] for i in queue["items"]], ["8"])
        result = self.results()
        self.assertEqual(result["counts"]["completed"], 1)
        self.assertEqual(result["counts"]["needs_decision"], 1)
        self.assertEqual(shot["kanban"]["lanes"]["6"], "Blocked")
        self.assertIn("review failed", shot["kanban"]["flags"]["6"].lower())
        self.assertNotIn("Parked", shot["kanban"]["flags"].get("5", ""))
        self.assertEqual(shot["requests"], [])


@unittest.skipUnless(ui.CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class ReconciledRendered(ReconcileFixture, RenderedChecks):
    """The real server's reconciled queue in real Chrome at desktop and narrow widths; non-GET is refused."""

    def rendered(self, label: str) -> dict:
        self.assertEqual(self.call("POST", "/api/setup", {"dismissed": True})[0], 200)
        out = ui.run_browser(self, origin=f"http://127.0.0.1:{self.port}", readOnly=True, steps=[
            {"viewport": WIDTHS[label]}, {"goto": "#kanban"},
            {"waitFor": "!document.getElementById('exec-queue').hidden"},
            {"layout": "queue", "within": "#exec-queue"}, {"layout": "lanes", "within": "#lanes"}])
        self.assertEqual(out["errors"], [])
        for name, shot in out["snapshots"].items():
            self.assert_fits(shot, f"{label} {name}")
        return out["snapshots"]

    def test_counts_and_badges_at_desktop_and_narrow_widths(self):
        for i in (5, 6, 7, 8):
            self.write(todo_ticket(i)); self.add(i)
        self.run_to_end(5, default_reply("fail")); self.chain()
        self.run_to_end(6, default_reply("fail")); self.chain()
        self.write({**self.ticket(5), "status": "DONE", "blocker": None,
                    "board": {**self.ticket(5)["board"], "stage": "Done"}})
        for label in WIDTHS:
            with self.subTest(label=label):
                shots = self.rendered(label)
                text = shots["queue"]["text"]
                self.assertIn("From the queue: Task #7", text)
                self.assertIn("launching (not yet confirmed)", text)
                self.assertNotIn("Kickoff task 6", text)
                self.assertIn("Kickoff task 8", text)
                self.assertNotIn("Kickoff task 5", text)
                self.assertIn("review failed", shots["lanes"]["text"].lower())


if __name__ == "__main__":
    unittest.main()

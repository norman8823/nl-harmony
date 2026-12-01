"""A first-run board repair never claims, launches, or displaces execution."""

from test_task_kickoff import KickoffFixture, te, todo_ticket
from harmony import task_queue, task_readiness as readiness


class FirstRunRecovery(KickoffFixture):
    def blocked(self, **fields):
        self.write(todo_ticket(granted=False, board={"revision": 1, "stage": "Blocked"}, **fields))

    def report(self, live=()):
        return readiness.readiness(self.board_obj(), self.httpd.execution_config(), 5, live=live)

    def recover(self, live=()):
        return readiness.reopen_pre_run(self.board_obj(), 5, expected_revision=self.ticket(5)["board"]["revision"],
                                        actor="human", now="2026-11-20T00:00:00Z", live=lambda: live)

    def assert_held(self, live=()):
        ticket = self.path(5).read_bytes()
        report = self.report(live)
        self.assertNotIn("reopen_pre_run", [action["id"] for action in report["actions"]], report["checks"])
        with self.assertRaises(te.store.StoreError) as refused:
            self.recover(live)
        self.assertEqual(refused.exception.code, 409)
        self.assertEqual(self.path(5).read_bytes(), ticket)
        self.assertEqual((self.launches, self.dispatched), ([], []))

    def test_failed_preflight_and_request_only_review_still_allow_an_unstarted_card(self):
        self.write(todo_ticket(granted=False, definition_provenance={"origin": "agent_intake", "reviewed": False}))
        self.configure({"execution": {"version": 1}}, validation=False)
        self.assertEqual(self.start()[1]["outcome"], "missing_config")
        self.configure({"execution": {"version": 1}})
        revision = self.ticket(5)["board"]["revision"]
        status, offer = self.call("POST", "/api/tasks/5/execution/request", {"expected_revision": revision})
        self.assertEqual(status, 200, offer)
        self.assertFalse(offer["launch_intent"])
        ticket = self.ticket(5)
        self.board_obj().update(5, {"stage": "Blocked"}, expected_revision=ticket["board"]["revision"],
                                actor="codex", now="2026-11-19T00:00:00Z")
        before = self.ticket(5)
        ledger = self.ledger()
        self.assertIsNone(ledger["pending_intent"])
        self.assertIn("reopen_pre_run", [a["id"] for a in self.report()["actions"]])
        self.recover()
        after = self.ticket(5)
        self.assertEqual(after["board"]["stage"], "Next")
        for key in ("scope", "acceptance_criteria", "definition_provenance", "status", "authorization",
                    "approval_requests", "approvals", "blocker"):
            self.assertEqual(before.get(key), after.get(key), key)
        self.assertEqual(after["history"][-1]["board_fields"], ["stage"])
        self.assertEqual(self.ledger(), ledger)
        self.assertEqual((self.launches, self.dispatched), ([], []))

    def test_stale_readiness_cannot_override_ledger_changes_without_a_ticket_revision(self):
        self.blocked()
        self.assertIn("reopen_pre_run", [a["id"] for a in self.report()["actions"]])
        ledger = te.Ledger(self.workflow, 5)
        empty = ledger.load()
        cases = {
            "claimed": {"active": {"workflow_id": "5-w1", "state": "dispatch_pending"}},
            "stopped": {"active": {"workflow_id": "5-w1", "state": "stopped"}},
            "settled": {"history": [{"workflow_id": "5-w1", "outcome": "launch_failed", "attempts": []}]},
            "pending Start": {"pending_intent": {"request_id": "start-id", "approval_request_id": "a1"}},
            "pending ticket write": {"pending_ticket_commit": {"request_id": "start-id"}},
            "pending definition write": {"definition_operation": {"state": "prepared"}},
            "pending cancellation": {"cancel": {"state": "requested"}},
            "unsupported active workflow": {"active": []},
            "unsupported workflow history": {"history": {}},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                ledger.write({**empty, **changes})
                original = ledger.path.read_bytes()
                self.assert_held()
                self.assertEqual(ledger.path.read_bytes(), original)

    def test_a_late_live_run_worker_or_queue_claim_prevents_movement(self):
        self.blocked()
        self.assertIn("reopen_pre_run", [a["id"] for a in self.report()["actions"]])
        for proof in ({"confirmed": True}, {"basis": "recorder process not checkable"}):
            self.assert_held([{"run_id": "run", "task_id": 5, "role": "writer", "state": "running", "active": proof}])
        with te._worker_lock(self.workflow, 5):
            self.assert_held()
        queue = task_queue.QueueStore(self.workflow)
        empty = queue.load()
        for changes in ({"entries": [{"task_id": 5}]}, {"current": {"task_id": 5}}, {"parked": [{"task_id": 5}]},
                        {"paused": {"task_id": 5}}):
            with self.subTest(changes):
                queue.write({**empty, **changes})
                original = queue.path.read_bytes()
                self.assert_held()
                self.assertEqual(queue.path.read_bytes(), original)

    def test_archived_blocked_or_closed_tickets_cannot_offer_recovery_via_diagnostic_text(self):
        self.blocked()
        base = self.ticket(5)
        for fields in ({"board": {**base["board"], "archived": True}}, {"blocker": "before managed execution"},
                       {"lifecycle": {"cancellation": {"state": "requested"}}}, {"status": "DONE"},
                       {"status": "CANCELLED"}, {"acceptance_criteria": []},
                       {"history": [{"action": "kickoff", "workflow_id": "5-w1"}]}):
            with self.subTest(fields):
                self.write({**base, **fields})
                self.assert_held()

    def test_queue_history_distinguishes_a_prior_workflow_from_unstarted_placement(self):
        self.blocked()
        queue = task_queue.QueueStore(self.workflow)
        state = queue.load()
        now = te._now()
        task_queue._log(state, 5, "queued", None, now)
        task_queue._log(state, 5, "removed", None, now)
        task_queue._log(state, 6, "dispatched", None, now, "6-w1")
        queue.write(state)
        self.assertIn("reopen_pre_run", [a["id"] for a in self.report()["actions"]])
        self.assertEqual(self.recover()["board"]["stage"], "Next")
        self.blocked()
        task_queue._log(state, 5, "dispatched", None, now, "5-w1")
        queue.write(state)
        self.assert_held()

    def test_readiness_preserves_unreadable_ledger_and_refuses_recovery(self):
        self.blocked()
        ledger = te.Ledger(self.workflow, 5)
        ledger.dir.mkdir(parents=True, exist_ok=True)
        ledger.path.write_text("broken")
        self.assert_held()
        self.assertEqual(ledger.path.read_text(), "broken")

    def test_pristine_graph_is_allowed_but_recorded_progress_is_not_a_first_run(self):
        self.blocked()
        graph = self.graph_store().create("5", investigators=0, correction_ceiling=1)
        self.assertIn("reopen_pre_run", [a["id"] for a in self.report()["actions"]])
        te.task_graph.apply(graph, "start", "implement")
        self.graph_store().write(graph)
        self.assert_held()
        self.assertEqual(self.graph(), graph)

#!/usr/bin/env python3
"""Start and approve a task's execution entirely from chat (task_chat.py), through the connected adapter's tools.

Simulated end to end: every call goes through the adapter (`local_mcp.call_tool`, as the stdio tool does) to the
ephemeral loopback Companion, whose dispatcher is the kickoff fixture's injected one; no provider, recorder or
worker process ever starts. Run through test_task_kickoff.py's validation command.
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from test_task_kickoff import KickoffFixture, todo_ticket

from harmony import codex_bridge, local_mcp, task_chat, task_queue
from harmony import task_execution as te

import store  # noqa: E402


class ChatFixture(KickoffFixture):
    def setUp(self):
        super().setUp()
        self.registration = self.register_companion()

    def tool(self, name: str, **arguments) -> dict:
        def request(record, path, **options):
            result = codex_bridge.companion_request(record, path, **options)
            if name in ("decide_task_execution", "record_budget_extension", "set_task_completion_policy"):
                result.add_unredirected_header("Authorization", "Bearer " + self.httpd.operator_token)
            return result

        with mock.patch.object(local_mcp, "active_companions", return_value=[self.registration]), \
                mock.patch.object(local_mcp, "companion_request", side_effect=request):
            return local_mcp.call_tool(name, arguments)

    def offer(self, task_id: int = 5, **extra) -> dict:
        return self.tool("offer_task_execution", task_id=task_id, **extra)

    def decide(self, offer: dict, decision: str = "approve", **extra) -> dict:
        terms = {k: v for k, v in (offer.get("terms") or {}).items() if k != "gate_id" and v is not None}
        return self.tool("decide_task_execution", task_id=offer["task_id"], request_id=offer["request_id"],
                         decision=decision, expected_revision=offer["revision"], **terms, **extra)

    def execute_requests(self, task_id: int = 5) -> list[dict]:
        return [r for r in self.ticket(task_id).get("approval_requests") or [] if r["action"] == "task_execute"]


class ExistingTask(ChatFixture):
    def test_lost_offer_response_reports_unknown_and_reconciles_the_same_request(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer(request_id="same-dropped-offer")
        requests = self.execute_requests()
        record = {"instance": "fixture", "project": str(self.repo), "port": self.port}
        opener = mock.Mock()
        for error in (TimeoutError("response lost"), local_mcp.urllib.error.URLError(TimeoutError("response lost"))):
            opener.open.side_effect = error
            with mock.patch.object(local_mcp, "active_companions", return_value=[record]), \
                    mock.patch.object(local_mcp.urllib.request, "build_opener", return_value=opener):
                with self.assertRaisesRegex(local_mcp.CompanionRefused, "operation may already be recorded"):
                    local_mcp.call_tool("offer_task_execution", {"task_id": 5, "request_id": "same-dropped-offer"})
        self.assertEqual(opener.open.call_args.kwargs["timeout"], local_mcp.GUARDED_REQUEST_TIMEOUT)
        self.assertGreater(local_mcp.GUARDED_REQUEST_TIMEOUT, local_mcp.REQUEST_TIMEOUT)
        again = self.offer(request_id="same-dropped-offer")
        self.assertEqual(again["terms"], offer["terms"])
        self.assertEqual(self.execute_requests(), requests)
        self.assertEqual(self.launches, [])

    def test_start_task_presents_the_bound_offer_without_launching(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        self.assertEqual((offer["state"], offer["launched"], offer["on_approve"]),
                         ("awaiting_approval", False, "start"), offer)
        terms = offer["offer"]
        self.assertEqual((terms["scope"], terms["acceptance_criteria"]), ("Add the widget",
                                                                          ["widget renders", "tests pass"]))
        self.assertEqual(terms["roles"]["writer"]["model"], "claude-opus-5-5")  # the models
        self.assertTrue(terms["validation"]["commands"])  # the relevant checks
        self.assertEqual(terms["correction_ceiling"], 2)  # the bounded limits
        self.assertIn("permissions", terms)
        self.assertEqual(offer["terms"]["approval_request_id"], "5-task_execute-1")
        self.assertEqual(self.launches, [])
        self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
        self.assertEqual(self.ledger()["pending_intent"]["approval_request_id"], "5-task_execute-1")
        # Repeated messages reconcile the same offer: no second request, nothing launched.
        again = self.offer()
        self.assertEqual(again["terms"], offer["terms"])
        self.assertEqual(len(self.execute_requests()), 1)
        self.assertEqual(self.launches, [])

    def test_explicit_chat_approval_starts_the_same_guarded_workflow_with_no_board_click(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        result = self.decide(offer, note="Yes, start it")
        self.assertEqual((result["state"], result["launched"]), ("started", True), result)
        self.assertEqual(self.launches, [(5, "5-w1", self.launches[0][2])])
        doc = self.ticket(5)
        self.assertEqual(doc["board"]["stage"], "In Progress")
        self.assertEqual(result["card"]["stage"], "In Progress")
        self.assertEqual((doc["approvals"]["task_execute"]["via"], doc["approvals"]["task_execute"]["request_id"]),
                         ("chat", "5-task_execute-1"))
        self.assertEqual(doc["history"][-1]["action"], "kickoff")
        self.assertIn("5-task_execute-1", self.ledger()["consumed"])
        # The same consented workflow runs every phase; release stays a separate gate.
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertFalse(self.ticket(5)["authorization"].get("release_granted"))
        self.assertNotIn("workflow_complete", self.ticket(5).get("approvals") or {})

    def test_repeated_approval_never_starts_twice_or_asks_again(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        self.decide(offer)
        for _ in range(2):
            again = self.decide(offer)
            self.assertFalse(again["launched"], again)
            self.assertNotEqual(again["state"], "reoffered")
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.execute_requests()), 1)
        # A repeated "start task5" after it began reports the real state; nothing is offered again.
        self.assertEqual(self.offer()["state"], "already_active")
        self.assertEqual(len(self.launches), 1)

    def test_decline_or_defer_launches_nothing(self):
        for decision, note in (("defer", None), ("request_changes", "Use the smaller model")):
            with self.subTest(decision):
                self.write(todo_ticket(granted=False, approval_requests=[], history=[]))
                with te.Ledger(self.workflow, 5).locked():
                    ledger = self.ledger()
                    ledger["pending_intent"] = None
                    te.Ledger(self.workflow, 5).write(ledger)
                offer = self.offer()
                result = self.decide(offer, decision, **({"note": note} if note else {}))
                self.assertEqual((result["state"], result["launched"]), ("declined", False), result)
                self.assertIsNone(self.ledger()["pending_intent"])
                self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
                self.assertEqual(self.launches, [])
                # Approving a declined offer afterwards needs a fresh offer: the old one is never revived.
                late = self.decide(offer)
                self.assertEqual((late["state"], late["launched"]), ("reoffered", False))
                self.assertEqual(self.launches, [])

    def test_request_changes_needs_the_users_feedback(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        with self.assertRaises(local_mcp.CompanionRefused):
            self.decide(offer, "request_changes")
        self.assertEqual(self.execute_requests()[0]["state"], "pending")

    def test_board_controls_still_decide_a_chat_offer(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        request = self.execute_requests()[0]
        status, body = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual((status, body["kickoff"]["outcome"]), (200, "dispatched"))
        # The chat's own later approval of the same offer reconciles; it never starts a second workflow.
        self.assertFalse(self.decide(offer)["launched"])
        self.assertEqual(len(self.launches), 1)

    def test_an_authorized_task_is_offered_and_starts_only_on_approval(self):
        self.write(todo_ticket(granted=True))
        offer = self.offer()
        self.assertEqual((offer["state"], offer["terms"]["approval_request_id"]), ("authorized", None))
        self.assertEqual(self.launches, [])
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.decide(offer, "defer")["state"], "declined")
        self.assertEqual(self.launches, [])
        result = self.decide(offer)
        self.assertEqual((result["state"], result["launched"]), ("started", True), result)
        self.assertFalse(self.decide(offer)["launched"])
        self.assertEqual(len(self.launches), 1)


class ChangedTerms(ChatFixture):
    def test_changed_settings_are_reoffered_and_never_started_on_old_consent(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        self.configure({"execution": {"version": 1, "roles": {"writer": {"model": "claude-sonnet-5-5"}}}})
        result = self.decide(offer)
        self.assertEqual((result["state"], result["launched"]), ("reoffered", False), result)
        fresh = result["offer"]
        self.assertNotEqual(fresh["terms"]["execution_sha"], offer["terms"]["execution_sha"])
        self.assertEqual(fresh["offer"]["roles"]["writer"]["model"], "claude-sonnet-5-5")
        self.assertEqual(self.execute_requests()[0]["state"], "pending" if len(self.execute_requests()) == 1
                         else "superseded")
        self.assertEqual(self.launches, [])
        self.assertEqual(self.decide(fresh)["state"], "started")
        self.assertEqual(len(self.launches), 1)

    def test_changed_criteria_make_the_bound_request_stale_and_are_reoffered(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        doc = self.ticket(5)
        doc["acceptance_criteria"] = ["something else"]
        self.write(doc)
        result = self.decide(offer)
        self.assertEqual((result["state"], result["launched"]), ("reoffered", False), result)
        self.assertEqual(result["offer"]["offer"]["acceptance_criteria"], ["something else"])
        self.assertEqual(self.launches, [])

    def test_a_forged_offer_hash_starts_nothing(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        offer["terms"]["execution_sha"] = "0" * 64
        self.assertEqual(self.decide(offer)["state"], "reoffered")
        self.assertEqual(self.execute_requests()[0]["state"], "pending")
        self.assertEqual(self.launches, [])


class CrashGap(ChatFixture):
    def test_a_decision_recorded_before_an_interruption_is_continued_once_without_new_consent(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        request = self.execute_requests()[0]
        # The Companion recorded the chat approval, then died before continuing the Start.
        self.board_obj().decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="human",
                                now=store.utc_now(), via="chat")
        self.assertEqual(self.launches, [])
        result = self.decide(offer)
        self.assertEqual((result["state"], result["launched"]), ("started", True), result)
        self.assertEqual(len(self.execute_requests()), 1)
        self.assertEqual(len(self.launches), 1)

    def test_a_claim_made_but_never_dispatched_is_dispatched_by_the_retry_only_once(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        self.httpd.execution_dispatch = lambda *a: None  # the server died after the claim, before dispatching
        self.decide(offer)
        self.assertEqual(self.ledger()["active"]["state"], "dispatch_pending")
        self.assertEqual(self.launches, [])
        self.httpd.execution_dispatch = self.fake_dispatch  # restarted
        self.call("GET", "/api/board")  # polls never dispatch
        self.assertEqual(self.launches, [])
        retry = self.decide(offer)
        self.assertTrue(retry["launched"], retry)
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(self.decide(offer)["launched"])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.execute_requests()), 1)

    def test_terms_changed_after_a_recorded_approval_are_reoffered_on_every_retry(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        request = self.execute_requests()[0]
        # The approval was recorded, then the Companion died before the Start; the settings changed meanwhile.
        self.board_obj().decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="human",
                                now=store.utc_now(), via="chat")
        self.configure({"execution": {"version": 1, "roles": {"writer": {"model": "claude-sonnet-5-5"}}}})
        for _ in range(2):  # a retry is never stuck on the old request
            result = self.decide(offer)
            self.assertEqual((result["state"], result["launched"]), ("reoffered", False), result)
            fresh = result["offer"]
            self.assertEqual(fresh["state"], "awaiting_approval", fresh)
            self.assertEqual(fresh["offer"]["roles"]["writer"]["model"], "claude-sonnet-5-5")
            self.assertNotEqual(fresh["terms"]["approval_request_id"], request["id"])
            self.assertEqual(self.launches, [])
            self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.decide(fresh)["state"], "started")
        self.assertEqual(len(self.launches), 1)


class BusyCheckout(ChatFixture):
    def busy(self) -> None:
        self.write(todo_ticket(6, granted=True))
        self.assertEqual(self.start(6, request_id="start-other-task1")[1]["outcome"], "dispatched")

    def test_an_approved_task_is_queued_while_another_workflow_holds_the_checkout(self):
        self.busy()
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        self.assertEqual((offer["state"], offer["on_approve"]), ("awaiting_approval", "queue"), offer)
        self.assertIn("Task #6", offer["hold"])
        self.assertIsNone(self.ledger()["pending_intent"])  # request only: no launch intent
        result = self.decide(offer)
        self.assertEqual((result["state"], result["launched"]), ("queued", False), result)
        self.assertIn("Task #6", result["hold"])
        self.assertTrue(task_queue.contains(self.board_obj(), 5))
        self.assertEqual([t for t, *_ in self.launches], [6])
        self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
        # A repeated approval reports the same place in the queue; nothing is queued or started twice.
        again = self.decide(offer)
        self.assertEqual(again["state"], "queued")
        self.assertEqual(task_queue.QueueStore(self.workflow).load()["entries"][0]["task_id"], 5)
        self.assertEqual(len(task_queue.QueueStore(self.workflow).load()["entries"]), 1)
        self.assertEqual([t for t, *_ in self.launches], [6])
        self.assertEqual(self.offer()["state"], "queued")

    def test_occupancy_is_rechecked_under_the_locks_when_the_approval_claims(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        self.assertEqual(offer["on_approve"], "start", offer)
        # Another approval claims the checkout between this approval's unlocked check and its claim.
        self.busy()
        real = task_queue.slot_problem

        def stale_snapshot(board, live, *, probe_workers, **kwargs):
            return None if not probe_workers else real(board, live, probe_workers=probe_workers, **kwargs)

        with mock.patch.object(task_queue, "slot_problem", side_effect=stale_snapshot):
            result = self.decide(offer)
        self.assertEqual((result["state"], result["launched"]), ("queued", False), result)
        self.assertIn("Task #6", result["hold"])
        self.assertTrue(task_queue.contains(self.board_obj(), 5))
        self.assertIsNone(self.ledger()["active"])  # no competing claim
        self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
        self.assertEqual([t for t, *_ in self.launches], [6])
        self.assertEqual(self.decide(offer)["state"], "queued")
        self.assertEqual(len(task_queue.QueueStore(self.workflow).load()["entries"]), 1)
        self.assertEqual([t for t, *_ in self.launches], [6])

    def occupied(self):
        """The checkout is held by another task, as the queue's own slot check reports it."""
        return mock.patch.object(task_queue, "slot_problem", return_value="Task #6 is running in this checkout")

    def test_a_checkout_that_becomes_busy_keeps_the_same_offer_and_its_consent(self):
        self.write(todo_ticket(granted=False))
        first = self.offer()
        self.assertEqual(first["on_approve"], "start", first)
        with self.occupied():
            for _ in range(2):  # repeated "start task5" while busy: the same request, now queued on approval
                again = self.offer()
                self.assertEqual((again["state"], again["on_approve"], again["terms"]),
                                 ("awaiting_approval", "queue", first["terms"]), again)
                self.assertIn("Task #6", again["hold"])
            self.assertEqual([r["state"] for r in self.execute_requests()], ["pending"])
            result = self.decide(first)  # approving the original offer needs no fresh consent
            self.assertEqual((result["state"], result["launched"]), ("queued", False), result)
        self.assertEqual([r["state"] for r in self.execute_requests()], ["approved"])
        self.assertTrue(task_queue.contains(self.board_obj(), 5))
        self.assertEqual(self.launches, [])

    def test_a_checkout_that_becomes_free_keeps_the_same_offer_and_its_consent(self):
        self.write(todo_ticket(granted=False))
        with self.occupied():
            first = self.offer()
        self.assertEqual(first["on_approve"], "queue", first)
        for _ in range(2):  # repeated "start task5" once free: the same request, now started on approval
            again = self.offer()
            self.assertEqual((again["state"], again["on_approve"], again["terms"], again["hold"]),
                             ("awaiting_approval", "start", first["terms"], None), again)
        self.assertEqual([r["state"] for r in self.execute_requests()], ["pending"])
        self.assertEqual(self.launches, [])
        result = self.decide(first)
        self.assertEqual((result["state"], result["launched"]), ("started", True), result)
        self.assertEqual([r["state"] for r in self.execute_requests()], ["approved"])
        self.assertFalse(self.decide(first)["launched"])
        self.assertEqual(len(self.launches), 1)

    def test_changed_terms_still_replace_the_offer_whatever_the_checkout(self):
        self.write(todo_ticket(granted=False))
        first = self.offer()
        self.configure({"execution": {"version": 1, "roles": {"writer": {"model": "claude-sonnet-5-5"}}}})
        with self.occupied():
            fresh = self.offer()
        self.assertNotEqual(fresh["terms"]["approval_request_id"], first["terms"]["approval_request_id"])
        self.assertEqual(self.decide(first)["state"], "reoffered")
        self.assertEqual(self.launches, [])


class NewWork(ChatFixture):
    def test_new_work_gets_a_defined_to_do_card_before_its_offer(self):
        created = self.tool("start_task", title="Chat widget", scope={"summary": "Add the chat widget"},
                            acceptance_criteria=["widget renders", "tests pass"])
        task_id = created["task_id"]
        self.assertEqual((created["created"], created["stage"]), (True, "Next"))
        self.assertTrue(created["definition"]["complete"])
        self.assertEqual(self.launches, [])
        self.assertEqual(te.Ledger(self.workflow, task_id).load()["pending_intent"], None)
        offer = self.offer(task_id)
        self.assertEqual(offer["state"], "awaiting_approval", offer)
        self.assertEqual(offer["offer"]["acceptance_criteria"], ["widget renders", "tests pass"])
        self.assertEqual(self.launches, [])

    def test_backlog_only_and_undefined_work_never_launch(self):
        created = self.tool("start_task", title="Someday idea", details="Maybe later")
        self.assertEqual(self.launches, [])
        self.assertFalse(self.ticket(created["task_id"]).get("approval_requests"))
        offer = self.offer(created["task_id"])
        self.assertEqual((offer["state"], offer["launched"]), ("needs_definition", False), offer)
        self.assertFalse(self.ticket(created["task_id"]).get("approval_requests"))
        self.assertEqual(self.launches, [])

    def test_a_card_outside_to_do_is_not_offered(self):
        self.write(todo_ticket(granted=True, board={"stage": "Blocked", "revision": 1}))
        offer = self.offer()
        self.assertEqual((offer["state"], offer["launched"]), ("not_todo", False))
        self.assertEqual(self.launches, [])


class Advertised(ChatFixture):
    def test_the_connected_adapter_advertises_the_execution_tools(self):
        listed = local_mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        names = [tool["name"] for tool in listed]
        self.assertIn("offer_task_execution", names)
        self.assertIn("decide_task_execution", names)
        decide = next(t for t in listed if t["name"] == "decide_task_execution")
        self.assertEqual(decide["inputSchema"]["properties"]["decision"]["enum"], list(task_chat.DECISIONS))
        # The heartbeat's schema covers them, so a connected adapter's parity says whether it offers them.
        self.httpd.harmony_connection = {"instance": "fixture"}
        self.call("POST", "/api/mcp-status", {"instance": "fixture", "session": "b" * 32, "connected": True,
                                              "adapter": local_mcp.adapter_identity()})
        self.write(todo_ticket(granted=False))
        check = next(c for c in self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]["checks"]
                     if c["id"] == "adapter")
        self.assertEqual(check["state"], "ok")
        self.assertIn("chat execution", check["detail"])

    def test_a_tool_call_over_stdio_dispatch_reaches_the_companion(self):
        self.write(todo_ticket(granted=False))
        with mock.patch.object(local_mcp, "active_companions", return_value=[self.registration]):
            reply = local_mcp.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "offer_task_execution", "arguments": {"task_id": 5}}})
        self.assertFalse(reply["result"]["isError"], reply)
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["state"], "awaiting_approval")
        self.assertEqual(self.launches, [])

    def test_adapter_cannot_decide_pending_offer_but_can_continue_a_valid_grant(self):
        self.write(todo_ticket(granted=False))
        offer = self.offer()
        terms = {k: v for k, v in offer["terms"].items() if k != "gate_id" and v is not None}
        before = self.execute_requests()
        reply = local_mcp.call_tool("decide_task_execution", {
            "task_id": 5, "request_id": offer["request_id"], "decision": "approve",
            "expected_revision": offer["revision"], **terms,
        })
        self.assertEqual(reply["state"], "approval_required")
        self.assertEqual(self.execute_requests(), before)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.decide(offer)["state"], "started")
        reply = local_mcp.call_tool("decide_task_execution", {
            "task_id": 5, "request_id": offer["request_id"], "decision": "approve",
            "expected_revision": offer["revision"], **terms,
        })
        self.assertEqual(len(self.launches), 1, reply)


if __name__ == "__main__":
    unittest.main()

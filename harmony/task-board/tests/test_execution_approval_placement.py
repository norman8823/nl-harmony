"""Waiting entries own their decisions; current and unqueued tasks keep their card controls."""
import subprocess
import unittest

import test_companion_ui as ui


@unittest.skipUnless(ui.JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class ExecutionApprovalPlacement(ui.BoardFixture):
    def page(self, *args, **kwargs):
        try:
            return ui.CompanionPage.page(self, *args, **kwargs)
        except subprocess.CalledProcessError as error:
            self.fail(error.stderr)

    def pending(self, stage="In Progress"):
        card = ui.card(150, stage, "BACKLOG", "Read-only data quality scorecard")
        card.update(project_path="/repos/EXAMPLE", definition={"complete": True},
                    execution={"state": "awaiting_approval", "label": "Awaiting approval", "active": False})
        request = {"id": "150-task_execute-1", "action": "task_execute", "gate_id": "task_execute",
                   "binding_token": "exact-offer-binding", "state": "pending", "effective_state": "pending",
                   "scope": "Only the bound scorecard scope", "summary": "Start the read-only scorecard",
                   "evidence": [], "execution_offer": {"workflow": "selected-task/v1", "execution_sha": "exact-offer",
                       "project_root": "/repos/EXAMPLE", "scope": "Read-only scorecard",
                       "acceptance_criteria": ["SELECT/EXPLAIN only", "Five checks with worst examples"],
                       "roles": {}, "validation": {"commands": ["python -m unittest test_scorecard"]},
                       "correction_ceiling": 3, "budget": {"max_minutes": 20}}}
        card["approvals"] = [request]
        return card

    def responses(self, cards, queue=None):
        result = ui.payloads([], cards)
        result["/api/board"]["body"]["queue"] = queue or {
            "available": True, "state": "empty", "entries": [], "current": None}
        return result

    def test_unqueued_decision_stays_on_its_card_in_each_lane(self):
        for stage in ("Next", "Blocked", "In Progress"):
            with self.subTest(stage=stage):
                shot = self.page("#kanban", self.responses([self.pending(stage)]), [{"snapshot": "s"}])["s"]
                self.assertTrue(shot["queue"]["hidden"])
                self.assertEqual(shot["kanban"]["lanes"]["150"], stage)
                self.assertEqual(shot["kanban"]["approvalButtons"], 3)
                self.assertEqual(shot["requests"], [])

    def test_already_queued_request_has_one_decision_and_keeps_queue_order_controls(self):
        card = self.pending("Next")
        queue = {"available": True, "state": "waiting", "current": None, "entries": [
            {"task_id": 150, "title": card["title"], "position": 1, "eligible": False,
             "reason": "Approval required", "approval": card["approvals"][0]}]}
        shot = self.page("#kanban", self.responses([card], queue), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["queue"]["text"].count("Review approval"), 1)
        self.assertNotIn("Five checks with worst examples", shot["queue"]["text"])
        self.assertIn("Remove", shot["queue"]["shown"])
        self.assertEqual(shot["requests"], [])

    def test_current_workflow_keeps_decision_on_progress_card(self):
        card = self.pending()
        card["execution"] = ui.execution("running", "150-w1", node="review-1",
                                         activity=[ui.recorder("150-review", "reviewer")])
        queue = ui.queue_running(150, "150-w1")
        shot = self.page("#kanban", self.responses([card], queue), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["kanban"]["lanes"]["150"], "In Progress")
        self.assertEqual(shot["kanban"]["approvalButtons"], 3)
        self.assertNotIn("150-task_execute-1 · pending", shot["queue"]["text"])

    def test_terminal_archived_cancelled_and_decided_requests_are_not_pending_queue_work(self):
        cards = []
        for i, variant in enumerate(("DONE", "CANCELLED", "archived", "cancelling", "approved"), 1):
            card = self.pending()
            card["id"] = i
            if variant in ("DONE", "CANCELLED"):
                card["status"] = variant
                card["board"]["stage"] = "Done" if variant == "DONE" else "Blocked"
            elif variant == "archived":
                card["board"]["archived"] = True
            elif variant == "cancelling":
                card["cancellation"] = {"pending": True, "limitation": "Waiting for safe stop"}
            else:
                card["approvals"][0].update(state="approved", effective_state="approved")
            cards.append(card)
        shot = self.page("#kanban", self.responses(cards), [{"snapshot": "s"}])["s"]
        self.assertTrue(shot["queue"]["hidden"])
        self.assertEqual(shot["requests"], [])

    def test_queue_approval_uses_existing_bound_decision_route(self):
        card = self.pending("Next")
        responses = self.responses([card], {"available": True, "state": "waiting", "entries": [
            {"task_id": 150, "position": 1, "title": card["title"], "eligible": False, "approval": card["approvals"][0]}]})
        request = card['approvals'][0]
        responses['/api/tasks/150/managed-review/preview'] = {'body': {
            'offer': request['execution_offer'], 'definition': {}, 'approval_request': request}}
        responses["/api/tasks/150/approval/decide"] = {"body": {"ok": True}}
        shots = self.page("#kanban", responses, [
            {"click": '#exec-queue .queue-review'},
            {"eval": "if(!document.querySelector('dialog[open]').textContent.includes('Five checks with worst examples'))throw Error('Missing criteria')"},
            {"click": 'dialog[open] .primary'}, {"snapshot": "s"}])
        posts = shots["s"]["requests"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]['body']['intent'], 'queue_review')
        self.assertEqual(posts[1]["path"], "/api/tasks/150/approval/decide")
        self.assertEqual(posts[1]["body"]["binding"], "exact-offer-binding")
        self.assertEqual(posts[1]["body"]["request_id"], "150-task_execute-1")
        self.assertEqual(posts[1]["body"]["decision"], "approve")

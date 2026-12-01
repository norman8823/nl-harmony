#!/usr/bin/env python3
"""The pre-run recovery HTTP boundary preserves definition and execution authority."""

import copy
import unittest

from test_task_kickoff import KickoffFixture, todo_ticket


class PreRunRecoveryHTTP(KickoffFixture):
    def setUp(self):
        super().setUp()
        self.write(todo_ticket(granted=False, board={"stage": "Blocked", "revision": 1}))

    def recover(self, revision=1, **extra):
        return self.call("POST", "/api/tasks/5/reopen-pre-run",
                         {"expected_revision": revision, **extra})

    def test_recovery_changes_only_board_metadata_and_never_dispatches(self):
        before = copy.deepcopy(self.ticket(5))
        ledger_before = self.ledger()
        status, response = self.recover()
        self.assertEqual(status, 200, response)
        self.assertEqual(response["card"]["board"]["stage"], "Next")
        self.assertEqual(response["card"]["board"]["revision"], 2)
        after = self.ticket(5)
        self.assertEqual({k: v for k, v in before.items() if k not in ("board", "history")},
                         {k: v for k, v in after.items() if k not in ("board", "history")})
        self.assertEqual(after["history"][:-1], before.get("history", []))
        self.assertEqual(after["history"][-1]["board_fields"], ["stage"])
        self.assertEqual(self.ledger(), ledger_before)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.dispatched, [])

    def test_bad_revision_and_authority_fields_are_refused_without_writes(self):
        before = copy.deepcopy(self.ticket(5))
        for revision in (None, True, "1"):
            with self.subTest(revision=revision):
                status, response = self.recover(revision)
                self.assertEqual(status, 400, response)
                self.assertEqual(self.ticket(5), before)
        for name, value, expected in (("stage", "Next", 400), ("authorization", {"granted": True}, 403),
                                      ("acceptance_criteria", ["replaced"], 403), ("launch", True, 400)):
            with self.subTest(field=name):
                status, response = self.recover(**{name: value})
                self.assertEqual(status, expected, response)
                self.assertEqual(self.ticket(5), before)
        self.assertEqual(self.launches, [])

    def test_stale_button_preserves_the_intervening_edit(self):
        status, response = self.call("PATCH", "/api/tasks/5",
                                     {"expected_revision": 1, "next_action": "Review a newer change"})
        self.assertEqual(status, 200, response)
        before = copy.deepcopy(self.ticket(5))
        status, response = self.recover(1)
        self.assertEqual(status, 409, response)
        self.assertTrue(response["stale"])
        self.assertEqual(response["stored_revision"], before["board"]["revision"])
        self.assertEqual(self.ticket(5), before)
        self.assertEqual(self.dispatched, [])

    def test_repeat_click_does_not_duplicate_history_or_request_execution(self):
        self.assertEqual(self.recover()[0], 200)
        before = copy.deepcopy(self.ticket(5))
        self.assertEqual(self.recover()[0], 409)
        status, response = self.recover(before["board"]["revision"])
        self.assertEqual(status, 409, response)
        self.assertEqual(self.ticket(5), before)
        self.assertEqual(self.ledger()["sequence"], 0)
        self.assertEqual(self.dispatched, [])

    def test_recovered_task_can_request_exact_offer_without_starting(self):
        criteria = copy.deepcopy(self.ticket(5)["acceptance_criteria"])
        self.assertEqual(self.recover()[0], 200)
        status, response = self.call("POST", "/api/tasks/5/execution/request",
                                     {"expected_revision": self.ticket(5)["board"]["revision"]})
        self.assertEqual(status, 200, response)
        self.assertEqual(response["outcome"], "awaiting_approval", response)
        self.assertEqual(self.ticket(5)["acceptance_criteria"], criteria)
        self.assertFalse(self.ticket(5)["authorization"]["granted"])
        self.assertEqual(self.ledger()["sequence"], 0)
        self.assertIsNone(self.ledger().get("pending_intent"))
        self.assertEqual(self.launches, [])
        self.assertEqual(self.dispatched, [])


if __name__ == "__main__":
    unittest.main()

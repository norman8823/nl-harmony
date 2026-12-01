"""Safe independent queue progress; production recorder with simulated runners only."""
import copy
from unittest import mock
import test_task_kickoff as kickoff
from test_task_kickoff import (QueueFixture, todo_ticket, default_reply, te, task_queue,
                               running_record, recorder_alive, failing_probe)


class QueueParking(QueueFixture):
    def test_five_tasks_skip_dependency_and_exhausted_review_without_retrying(self):
        for i in (5, 6, 7, 8, 9):
            self.write(todo_ticket(i, granted=i != 8))
            self.add(i)
        ticket = self.ticket(6)
        ticket["blocker"] = {"reason": "Dependency is incomplete", "human_action": "Complete dependency first"}
        self.write(ticket)
        self.run_to_end(5)
        self.assertEqual(self.chain()["dispatched"], [(7, "7-w1")])
        self.assertEqual(self.ticket(6)["board"]["stage"], "Blocked")
        self.assertEqual(self.ticket(6)["blocker"], ticket["blocker"])
        self.run_to_end(7, default_reply("fail"))
        self.assertEqual(self.chain()["dispatched"], [(9, "9-w1")])
        self.assertEqual([e["task_id"] for e in self.queue()["parked"]], [6, 7])
        self.assertEqual(self.queue()["entries"][0]["task_id"], 8)
        self.assertFalse(self.queue()["entries"][0]["eligible"])
        self.assertIsNone(self.queue()["paused"])
        self.run_to_end(9)
        for _ in range(4):
            self.assertEqual(self.chain()["dispatched"], [])
            self.board()
        self.assertEqual([x[0] for x in self.launches], [5, 7, 9])
        self.assertEqual(self.ticket(7)["blocker"]["reason"], "Review failed; correction limit reached.")
        self.assertTrue(self.graph(7)["nodes"][1]["evidence_refs"])

    def test_terminal_ledger_does_not_prove_worker_released_checkout(self):
        for i in (5, 6):
            self.write(todo_ticket(i)); self.add(i)
        _, wf, token = self.launches[0]
        invoke, _ = self.genuine(default_reply("fail"))
        self.assertEqual(te.run_worker(self.board_obj(), 5, wf, token, runs_dir=self.runs, invoke=invoke,
                                      config=self.httpd.execution_config, lock=self.locks[0]), "review_failed")
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.queue()["parked"], [])
        self.assertIn("not released", self.queue()["current"]["reason"])
        self.worker_exits()
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])

    def test_unapproved_head_keeps_order_and_later_authorized_task_runs(self):
        self.write(todo_ticket(5, granted=False)); self.add(5)
        self.write(todo_ticket(6)); self.add(6)
        self.assertEqual([x[0] for x in self.launches], [6])
        self.assertEqual([e["task_id"] for e in self.queue()["entries"]], [5])
        self.assertFalse(self.ticket(5)["authorization"]["granted"])
        self.assertIsNone(self.ledger(5)["active"])

    def test_busy_checkout_keeps_original_waiting_order_when_skipping_unapproved_head(self):
        self.write(todo_ticket(9)); self.start(9, request_id="outside-holder-0009")
        for i in (5, 6, 7):
            self.write(todo_ticket(i, granted=i == 6)); self.add(i)
        self.assertEqual([e["task_id"] for e in self.queue()["entries"]], [5, 6, 7])
        self.assertEqual([x[0] for x in self.launches], [9])

    def test_parked_task_cannot_be_requeued_or_resumed_by_poll_or_retry(self):
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(5, default_reply("fail")); self.chain()
        before = copy.deepcopy(self.ticket(5))
        ledger = copy.deepcopy(self.ledger())
        offered = self.add(5)
        self.assertEqual(offered[0], 200, offered)
        self.assertEqual(offered[1]['approval']['outcome'], 'awaiting_approval')
        self.assertEqual(len(self.launches), 1)
        self.assertIsNone(self.ledger()['active'])
        # Requeue prepares explicit continuation consent; it does not retry work.
        before = copy.deepcopy(self.ticket(5))
        ledger = copy.deepcopy(self.ledger())
        self.assertEqual(self.act("decide", task_id=5, decision="retry")[0], 409)
        for _ in range(3):
            self.board(); self.queue(); self.chain()
        self.assertEqual(self.ticket(5), before)
        self.assertEqual(self.ledger(), ledger)
        self.assertEqual(len(self.launches), 1)
        self.assertTrue(self.queue()["parked"][0]["next_action"])
        self.assertEqual(self.act("remove", task_id=5)[0], 200)
        self.assertEqual(self.ticket(5), before)

    def test_legacy_failure_pause_migrates_only_on_explicit_safe_advance(self):
        for i in (5, 6):
            self.write(todo_ticket(i)); self.add(i)
        self.run_to_end(5, default_reply("fail"))
        q = task_queue.QueueStore(self.workflow)
        with q.locked():
            doc = q.load(); doc.pop("parked", None); doc["current"] = None
            task_queue._pause(doc, 5, "failed", "Old review failed", te._now(), workflow_id="5-w1")
            q.write(doc)
        raw = q.path.read_bytes()
        self.board(); self.queue()
        self.assertEqual(raw, q.path.read_bytes())
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.queue()["parked"][0]["reason"], "Old review failed")
        self.assertIsNone(self.queue()["paused"])

    def test_live_and_uncertain_recorders_still_hold_after_terminal_failure(self):
        for i in (5, 6):
            self.write(todo_ticket(i)); self.add(i)
        self.run_to_end(5, default_reply("fail"))
        running_record(self.runs, 5, "outside-uncertain", host="another-host")
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.queue()["paused"]["kind"], "uncertain")
        self.assertEqual([x[0] for x in self.launches], [5])

    def test_environment_refusal_is_parked_once_not_automatically_retried(self):
        self.write(todo_ticket(5)); self.add(5)
        self.write(todo_ticket(6)); self.add(6)
        self.run_to_end(5)
        self.httpd.readiness_probe = failing_probe
        self.act("advance")
        self.assertEqual(self.queue()["parked"][0]["task_id"], 6)
        self.assertIn("interpreter", self.queue()["parked"][0]["reason"])
        self.httpd.readiness_probe = None
        for _ in range(3):
            self.board(); self.queue()  # read-only polls never re-admit work
        self.assertEqual([x[0] for x in self.launches], [5])
        self.assertEqual(self.chain()['dispatched'], [(6, '6-w1')])
        self.chain()
        self.assertEqual([x[0] for x in self.launches], [5, 6])

    def test_unrelated_blocker_keeps_its_specific_recorded_decision(self):
        for i in (5, 6, 7):
            self.write(todo_ticket(i)); self.add(i)
        ticket = self.ticket(6)
        ticket["blocker"] = {"reason": "Dependency requires a user choice"}
        ticket["board"]["next_action"] = "Choose whether dependency A or B should be completed first"
        self.write(ticket)
        self.run_to_end(5)
        self.assertEqual(self.chain()["dispatched"], [(7, "7-w1")])
        updated = self.ticket(6)
        self.assertEqual(updated["blocker"], ticket["blocker"])
        self.assertEqual(updated["board"]["next_action"], ticket["board"]["next_action"])
        self.assertEqual(updated["board"]["stage"], "Blocked")

    def test_crash_before_claim_restores_a_skipped_head_candidates_original_position(self):
        self.write(todo_ticket(9)); self.start(9, request_id="outside-holder-0009")
        for i in (5, 6, 7):
            self.write(todo_ticket(i, granted=i == 6)); self.add(i)
        self.run_to_end(9)
        with mock.patch.object(te, "kickoff", side_effect=kickoff.Died):
            with self.assertRaises(kickoff.Died): self.chain()
        marker = task_queue.QueueStore(self.workflow).load()["current"]
        self.assertEqual((marker["task_id"], marker["waiting_position"]), (6, 1))
        # Withdraw consent during downtime so another dispatch cannot hide the recovered order.
        ticket = self.ticket(6)
        ticket["authorization"]["granted"] = False
        self.write(ticket)
        self.chain()
        self.assertEqual([e["task_id"] for e in self.queue()["entries"]], [5, 6, 7])
        self.assertIsNone(self.ledger(6)["active"])


class ParkedPage(QueueFixture):
    page = kickoff.LifecyclePage.page
    real = kickoff.LifecyclePage.real

    def test_parked_reason_and_inspect_decision_are_visible_without_retry(self):
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(5, default_reply("fail")); self.chain()
        board = self.call('GET', '/api/board')[1]
        card = next(c for c in board['cards'] if c['id'] == 5)
        parked = board['queue']['parked'][0]
        shots = self.page('#kanban', self.real(), [{'snapshot': 'board'},
                         {'eval': "location.hash='#inspect/5'"}, {'snapshot': 'inspect'}])
        self.assertIsNone(shots['board']['queue']['parked'])  # competing operational panel was retired
        self.assertIsNone(shots['board']['queue']['paused'])
        self.assertIn('review failed', shots['inspect']['inspect'].lower())
        self.assertIn(card['outcome']['recommended'], shots['inspect']['inspect'])
        self.assertEqual(card['outcome']['recommended'], parked['outcome']['recommended'])
        shown = shots['board']['kanban']['fields']['5']['next']
        self.assertTrue(shown.endswith('…'))
        self.assertTrue(card['board']['next_action'].startswith(shown[:-1]))
        self.assertEqual(len(self.launches), 1)
        self.assertIsNone(self.ledger()['active'])

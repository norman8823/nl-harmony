"""Evidence-bound lane projection; every provider and dispatch is simulated."""
import copy
from unittest import mock

from test_task_kickoff import (WorkerFixture, claude_events, codex_events, default_reply,
                               recorder_alive, running_record, te, verdict)


class CorrectionPlacement(WorkerFixture):
    def running(self, spec):
        running_record(self.runs, 5, spec["run_id"], spec["role"])
        with recorder_alive(5, spec["run_id"], spec["role"]):
            live = te.live_runs(self.runs)
            before = self.ticket(5)
            board = self.board_obj()
            self.assertFalse(board.sync_activity(5, live[0]))
            te.reconcile(board, 5, self.runs, live)
            execution = te.execution_view(self.workflow, self.runs, 5, live=live, board=board)
            shown = te.project_execution_card(board, board.card(5), execution)
            self.assertEqual(shown['board']['stage'], 'In Progress')
            self.assertEqual(shown['status'], 'REVIEW' if spec['role'] == 'reviewer' else 'IMPLEMENTING')
            self.assertEqual(before, self.ticket(5))
            self.assertEqual(execution['state'], 'running')
            (self.runs / f"{spec['run_id']}.json").unlink()
            return live

    def test_implementation_failed_review_correction_rereview(self):
        seen = []
        def reply(n, spec):
            self.running(spec)
            seen.append(spec["role"])
            if spec["role"] == "reviewer":
                return codex_events(verdict("fail" if n == 2 else "pass")), 0
            return claude_events(), 0
        state, calls = self.drive(reply)
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual(seen, ["writer", "reviewer", "correction", "reviewer"])
        self.assertEqual(self.graph()["nodes"][1]["outcome"], "fail")
        self.assertTrue(self.ticket(5)["authorization"]["granted"])
        self.assertIn("fail findings", calls[2]["prompt"])
        _, response = self.call('GET', '/api/board/5')
        self.assertEqual(response['card']['board']['stage'], 'Blocked')  # actual human release gate

    def test_environment_stop_does_not_launch_correction(self):
        failed = False
        def reply(n, spec):
            nonlocal failed
            self.running(spec)
            if spec["role"] == "reviewer":
                failed = True
                return codex_events(verdict("fail")), 0
            return claude_events(), 0
        def probe(root, settings):
            return [{"id": "tmp", "state": "problem" if failed else "ok", "label": "Test temporary directory",
                     "detail": "Test temporary directory is not writable" if failed else "writable",
                     "remedy": "Restore a writable test temporary directory"}]
        with mock.patch.object(te, "PROBE", probe):
            state, calls = self.drive(reply)
        self.assertEqual((state, len(calls)), ("stopped", 2))
        ticket = self.ticket(5)
        self.assertEqual(ticket["board"]["stage"], "Blocked")
        self.assertIn("temporary directory", ticket["board"]["gate"])
        self.assertIn("explicitly decide", ticket["board"]["next_action"])
        before = copy.deepcopy(self.ledger())
        self.board(); self.board()
        self.assertEqual(before, self.ledger())
        self.assertEqual(len(calls), 2)

    def test_ceiling_is_blocked_with_review_evidence_preserved(self):
        state, calls = self.drive(default_reply("fail"), ceiling=0)
        self.assertEqual(state, "review_failed")
        self.assertEqual(self.ticket(5)["blocker"]["reason"], "Review failed; correction limit reached.")
        self.assertEqual(len(calls), 2)
        self.assertTrue(self.graph()["nodes"][1]["evidence_refs"])

    def test_withdrawn_authorization_stops_before_correction(self):
        def reply(n, spec):
            if spec["role"] == "reviewer":
                ticket = self.ticket(5)
                ticket["authorization"]["granted"] = False
                self.write(ticket)
                return codex_events(verdict("fail")), 0
            return claude_events(), 0
        state, calls = self.drive(reply)
        self.assertEqual((state, len(calls)), ("stopped", 2))
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")
        self.assertIn("authorization", self.ticket(5)["board"]["gate"])

    def test_exhausted_review_keeps_an_unrelated_blocker(self):
        def reply(n, spec):
            if spec["role"] == "reviewer":
                ticket = self.ticket(5)
                ticket["blocker"] = {"reason": "External dependency unavailable", "human_action": "Restore dependency"}
                self.write(ticket)
                return codex_events(verdict("fail")), 0
            return claude_events(), 0
        state, _ = self.drive(reply, ceiling=0)
        self.assertEqual(state, "review_failed")
        self.assertEqual(self.ticket(5)["blocker"]["reason"], "External dependency unavailable")
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")
        self.assertEqual(self.ticket(5)["board"]["next_action"], "Restore dependency")
        self.assertEqual(self.ledger()["history"][-1]["outcome"], "review_failed")

    def test_unrelated_ticket_blocker_and_manual_lane_hold_win(self):
        def reply(n, spec):
            if n == 4:
                return codex_events(verdict("pass")), 0
            self.running(spec)
            if spec["role"] == "correction":
                live = self.running(spec)
                for blocker, gate in (({"reason": "credentials unavailable"}, "unknown"), (None, "human hold")):
                    ticket = self.ticket(5)
                    ticket["blocker"] = blocker
                    ticket["board"].update(stage="Blocked", gate=gate)
                    self.write(ticket)
                    before = self.ticket(5)
                    self.assertFalse(te.sync_workflow_placement(self.board_obj(), 5, live))
                    self.assertEqual(before, self.ticket(5))
                return claude_events(), 0
            return (codex_events(verdict("fail")), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        state, calls = self.drive(reply)
        self.assertEqual(self.ticket(5)["board"]["gate"], "human hold")

    def test_legacy_hold_stays_in_history_and_does_not_mask_running_correction(self):
        def reply(n, spec):
            if spec["role"] == "correction":
                # Simulate a previously projected, now resolved workflow hold.
                ticket = self.ticket(5)
                ticket["board"].update(stage="Blocked", gate="review findings", next_action="Correct review-1")
                ticket.setdefault("lifecycle", {})["workflow_hold"] = {
                    "workflow_id": "5-w1", **{k: ticket["board"][k] for k in ("revision", "stage", "gate", "next_action")}}
                self.write(ticket)
            self.running(spec)
            return (codex_events(verdict("fail" if n == 2 else "pass")), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        self.drive(reply)
        self.assertEqual(self.ticket(5)['lifecycle']['workflow_hold']['gate'], 'review findings')

    def test_track_only_placement_stays_manual(self):
        self.claim()
        board = self.board_obj()
        card = board.card(5)
        card['board']['stage'] = 'Blocked'
        execution = te.execution_view(self.workflow, self.runs, 5)
        with mock.patch.object(te.project_settings, 'preference', return_value={'mode': 'track'}):
            self.assertEqual(te.project_execution_card(board, card, execution), card)

    def test_uncertain_or_wrong_run_cannot_clear_a_hold(self):
        self.claim()
        def reply(n, spec):
            running_record(self.runs, 5, spec["run_id"], spec["role"])
            with recorder_alive(5, spec["run_id"], spec["role"]):
                live = te.live_runs(self.runs)
            for field, value in (("state", "uncertain"), ("run_id", "other"), ("role", "correction")):
                proof = copy.deepcopy(live)
                proof[0][field] = value
                self.assertFalse(te.sync_workflow_placement(self.board_obj(), 5, proof))
            (self.runs / f"{spec['run_id']}.json").unlink()
            return default_reply()(n, spec)
        invoke, _ = self.genuine(reply)
        self.work(invoke)

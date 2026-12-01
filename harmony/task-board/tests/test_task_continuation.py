"""Continuation approval, terminal outcomes and failure classification; providers are simulated."""
import copy
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from test_companion_ui import CHROME, run_browser
from test_task_branches import BranchFixture
from test_task_kickoff import (Died, WorkerFixture, claude_events, codex_events, default_reply, ok_probe, task_graph,
                               task_queue, te, store, todo_ticket, verdict)
from test_unattended_queue import DEFECT, PASS, Simulated
import test_reopened_cycle as rc
import test_workflow_smoothing as ws
from harmony import (codex_bridge, context_budget, local_mcp, phase_context, task_evidence, task_outcome,
                     task_recovery)
from harmony import task_continuation as continuation
# Continuing past a finished task: these run in the validation profile with this suite.
from test_queue_handoff import (FrozenPackage, Recovery, Refusals, SelfHosted, Surfaces, TheLiveHold,  # noqa: F401
                                TheWholeQueue, UnrelatedWork)
from test_queue_reconciliation import (CompletionEntryPoints, FailedAttemptThenRecovery, MixedQueue,  # noqa: F401
                                       ReconciledPage, ReconciledRendered, Reconciliation)  # run with this suite


class CompleteContinuationSettings(unittest.TestCase):
    def test_pending_legacy_continuation_retains_readiness_across_upgrade(self):
        config = te.parse_config({'execution': {'version': 1, 'correction_ceiling': 0,
            'validation': {'test_suites': [{'directory': 'tests', 'pattern': 'test_base.py'}]}}})
        ticket = todo_ticket()
        with mock.patch.object(te, 'WORKER_READINESS_VERSION', 0):
            base, problems = te.effective_settings(config, ticket)
            self.assertEqual(problems, [])
            terms = {'previous_workflow': '5-w1', 'base_settings_sha': te.settings_digest(base),
                     'correction_ceiling': 0, 'fresh_cycle': True,
                     'validation': {'test_suites': [{'directory': 'tests', 'pattern': 'test_alternate.py'}]}}
            proposed = {**ticket, 'execution_continuation': terms}
            old, problems = te.effective_settings(config, proposed)
            self.assertEqual(problems, [])
            offered = te.execution_offer(proposed, old, te.execution_digest(proposed, old), Path('/opt/fixture'))
        proposed['approval_requests'] = [{'action': 'task_execute', 'state': 'pending', 'execution_offer': offered}]
        with mock.patch.object(te, 'WORKER_READINESS_VERSION', 1):
            current, problems = te.effective_settings(config, proposed)
            self.assertEqual(problems, [])
            self.assertNotIn('worker_readiness', current)
            self.assertEqual(te.execution_digest(proposed, current), offered['execution_sha'])
            changed = copy.deepcopy(proposed)
            changed['execution_continuation']['base_settings_sha'] = 'changed'
            self.assertIn('continuation configuration changed', '; '.join(te.effective_settings(config, changed)[1]))

    def test_readiness_is_bound_before_comparing_continuation_base_terms(self):
        config = te.parse_config({'execution': {'version': 1, 'correction_ceiling': 0,
            'validation': {'test_suites': [{'directory': 'tests', 'pattern': 'test_widget.py'}]}}})
        ticket = todo_ticket()
        for version in (0, 1):
            with self.subTest(readiness=version), mock.patch.object(te, 'WORKER_READINESS_VERSION', version):
                base, problems = te.effective_settings(config, ticket)
                self.assertEqual(problems, [])
                terms = {'previous_workflow': '5-w1', 'base_settings_sha': te.settings_digest(base),
                         'correction_ceiling': 0, 'validation': base['validation'], 'fresh_cycle': True}
                proposed = {**ticket, 'execution_continuation': terms}
                effective, problems = te.effective_settings(config, proposed)
                self.assertEqual(problems, [])
                self.assertEqual(effective.get('worker_readiness'), base.get('worker_readiness'))
                changed = copy.deepcopy(terms); changed['base_settings_sha'] = 'different'
                self.assertIn('continuation configuration changed', '; '.join(
                    te.effective_settings(config, {**ticket, 'execution_continuation': changed})[1]))


class Continuation(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.drive(default_reply("fail"), ceiling=2)
        self.old_graph = (self.workflow / "graphs/5.json").read_bytes()
        self.old_history = copy.deepcopy(self.ledger()["history"])
        self.old_ticket = copy.deepcopy(self.ticket(5))
        self.evidence = self.repo / "review-evidence.txt"
        self.evidence.write_text("remaining review findings")
        modules = self.repo / "node_modules"
        (modules / "jsdom").mkdir(parents=True)
        (modules / "jsdom/package.json").write_text('{}')
        self.payload = dict(request_id="continue-00000001", expected_revision=self.ticket(5)["board"]["revision"],
                            remaining_scope="Correct the two remaining findings and validate", evidence=["review-evidence.txt"],
                            validation=dict(jsdom_path=str(modules), test_suites=[dict(directory="tests", pattern="test_widget.py")]))

    def offer(self, **changes):
        return self.call("POST", "/api/tasks/5/continuation", {**self.payload, **changes})

    def decide(self, request, decision="approve", **extra):
        return self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=request["id"], action="task_execute", gate_id=request["gate_id"],
            binding=request["binding_token"], decision=decision, **extra))

    def test_request_only_and_idempotent_with_visible_offer(self):
        count = len(self.launches)
        status, reply = self.offer()
        self.assertEqual(status, 200, reply)
        self.assertFalse(reply["dispatch"])
        self.assertEqual(reply["settings"]["correction_ceiling"], 2)
        self.assertEqual(reply["settings"]["continuation"]["previous_workflow"], "5-w1")
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(self.old_history, self.ledger()["history"])
        self.assertEqual(self.old_ticket["blocker"], self.ticket(5)["blocker"])
        self.assertEqual(self.offer()[1]["approval_request"]["id"], reply["approval_request"]["id"])
        self.assertEqual(len(self.launches), count)
        self.assertEqual(self.offer(remaining_scope="different")[0], 409)

    def test_approve_preserves_old_graph_and_runs_only_new_writer_and_review(self):
        request = self.offer()[1]["approval_request"]
        status, result = self.decide(request)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(self.old_history, self.ledger()["history"])
        self.assertEqual(self.graph()["config"]["correction_ceiling"], 2)
        self.assertIsNone(self.ticket(5)["blocker"])
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertIn("--allowedTools", calls[0]["argv"])
        self.assertIn('default_permissions="validation"', calls[1]["argv"])
        self.assertIn("HARMONY_JSDOM_PATH", calls[1]["environment"])
        self.assertIn("Add the widget", calls[0]["prompt"])
        # The fresh cycle's ticket carries no offer, yet every prompt keeps the approved remaining scope and the
        # evidence to inspect: the writer implements the delta, not the original full task.
        self.assertNotIn("execution_continuation", self.ticket(5))
        for call in calls:
            self.assertIn("Approved remaining scope:\nCorrect the two remaining findings and validate", call["prompt"])
            self.assertIn("Evidence to inspect:\nreview-evidence.txt", call["prompt"])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        count = len(self.launches)
        self.decide(request)
        self.assertEqual(len(self.launches), count)

    def test_a_bounded_correction_in_a_continuation_never_becomes_the_original_full_task(self):
        """Task 104's failure, as a launch test: a correction launched under an approved remaining scope answers the
        findings within that scope and is never told to implement the original task again (#112)."""
        request = self.offer()[1]["approval_request"]
        self.assertEqual(self.decide(request)[0], 200)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict(next(reviews))), 0
            return claude_events(), 0
        invoke, calls = self.genuine(reply)
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "correction", "reviewer"])
        writer, correction = calls[0]["prompt"], calls[2]["prompt"]
        scope = "Correct the two remaining findings and validate"
        # The writer implements the approved delta; the correction corrects the findings within it.
        self.assertIn("Approved remaining scope:\n" + scope, writer)
        self.assertIn("Implement the task.", writer)
        self.assertIn("Approved remaining scope:\n" + scope, correction)
        self.assertIn("Approved remaining scope (binding for this correction; the ticket scope above is context, not "
                      f"an instruction to implement the original task again): {scope}", correction)
        self.assertNotIn("Implement the task.", correction)
        self.assertTrue(correction.rstrip().endswith(
            "Correct them.\nWork only in this checkout. Do not commit, push, merge, publish or change global "
            "settings: those are separate human gates."), correction[-400:])
        self.assertIn("Resolved findings: none recorded (no earlier review in this cycle).", correction)
        for prompt in (calls[1]["prompt"], calls[3]["prompt"]):  # both reviews keep the delta and inspect it themselves
            self.assertIn("Approved remaining scope:\n" + scope, prompt)
            self.assertRegex(prompt, r"Task checkpoint: none is recorded|Writer's checkpoint handoff")

    def test_failed_new_review_blocks_when_the_offer_allows_no_corrections(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 0}})
        request = self.offer()[1]["approval_request"]
        self.decide(request)
        invoke, calls = self.genuine(default_reply("fail"))
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "review_failed")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")
        self.assertEqual(self.ticket(5)["blocker"]["workflow_id"], "5-w2")
        self.assertIsNone(self.ledger()["active"])

    def test_defer_and_request_changes_do_not_touch_graph(self):
        request = self.offer()[1]["approval_request"]
        count = len(self.launches)
        self.assertEqual(self.decide(request, "request_changes", note="Narrow the scope")[0], 200)
        self.assertEqual(len(self.launches), count)
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_changed_evidence_after_offer_revalidates_under_existing_consent(self):
        request = self.offer()[1]["approval_request"]
        self.evidence.write_text("changed")
        count = len(self.launches)
        result = self.decide(request)[1]
        self.assertTrue(result["kickoff"]["dispatch"], result)
        self.assertEqual(len(self.launches), count + 1)
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())

    def test_worker_lock_is_independent_of_board_label(self):
        lock = te._worker_lock(self.workflow, 5)
        try:
            self.assertEqual(self.offer()[0], 409)
        finally:
            lock.close()
        request = self.offer()[1]["approval_request"]
        lock = te._worker_lock(self.workflow, 5)
        try:
            result = self.decide(request)[1]
            self.assertFalse(result["kickoff"]["dispatch"])
        finally:
            lock.close()
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_unrelated_blocker_and_stale_revision_refused(self):
        self.assertEqual(self.offer(expected_revision=0)[0], 409)
        doc = self.ticket(5)
        doc["blocker"]["reason"] = "Need credentials"
        self.write(doc)
        self.assertEqual(self.offer()[0], 409)

    def test_changed_model_after_offer_cannot_launch(self):
        request = self.offer()[1]["approval_request"]
        self.configure({"execution": {"version": 1, "roles": {"writer": {"model": "other-model"}}}})
        result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_interrupted_activation_finishes_same_operation_and_preserves_archive(self):
        request = self.offer()[1]["approval_request"]
        original = te.store._replace_atomically
        def fail_ticket(path, value):
            # The activation's ticket commit: a fresh cycle carries no execution_continuation, only its kickoff entry.
            if value.get("execution_continuation") or (value.get("history") or [{}])[-1].get("outcome") == "continued":
                raise OSError("simulated ticket-write interruption")
            return original(path, value)
        # Store the real decision, then simulate failure between graph and ticket commits.
        board = self.board_obj()
        board.decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                     binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="cli")
        with mock.patch.object(te.store, "_replace_atomically", fail_ticket), self.assertRaises(te.ExecutionError):
            te.after_decision(board, self.httpd.execution_config(), 5, approval_request_id=request["id"],
                              decision="approve", actor="human", now=te._now())
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        result = te.after_decision(board, self.httpd.execution_config(), 5, approval_request_id=request["id"],
                                   decision="approve", actor="human", now=te._now())
        self.assertTrue(result['dispatch'])
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(self.ledger()['sequence'], 2)

    def test_profile_cannot_embed_shell_commands(self):
        profile = copy.deepcopy(self.payload["validation"])
        profile["test_suites"][0]["directory"] = "tests;touch pwned"
        self.assertEqual(self.offer(validation=profile)[0], 400)


class Exhausted(Simulated):
    """A queued task that exhausted its review, as Task 97 did; providers are simulated."""
    ceiling = 1

    def setUp(self):
        super().setUp()
        modules = self.repo / "node_modules"
        (modules / "jsdom").mkdir(parents=True)
        (modules / "jsdom/package.json").write_text("{}")
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "unattended": self.limits,
                                      "validation": {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}],
                                                     "jsdom_path": str(modules)}}})

    def exhaust(self, task_id=5):
        self.queued(task_id)
        self.assertEqual(self.run_to_end(task_id, default_reply("fail")), "review_failed")
        self.chain()
        self.graph_bytes = (self.workflow / f"graphs/{task_id}.json").read_bytes()
        self.history = copy.deepcopy(self.ledger(task_id)["history"])

    def outcome(self, task_id=5):
        return next(c for c in self.call("GET", "/api/board")[1]["cards"] if c["id"] == task_id).get("outcome")

    def prepare(self, revision=None, task_id=5):
        if revision is None:
            revision = self.ticket(task_id)["board"]["revision"]
        return self.call("POST", f"/api/tasks/{task_id}/continuation/prepare", {"expected_revision": revision})

    def review_doc(self, node="review-2", task_id=5):
        graph = self.graph(task_id)
        ref = task_graph.own_review_refs(graph, task_graph.node(graph, node))[-1]
        return json.loads((self.repo / ref).read_text())


class AutomaticContinuation(Exhausted):
    def review_offer(self):
        (self.repo / 'repair.txt').write_text('Completed repair, ready for independent review')
        status, offered = self.call('POST', '/api/tasks/5/continuation', {
            'request_id': 'review-reused-writer', 'expected_revision': self.ticket(5)['board']['revision'],
            'remaining_scope': 'Review the existing implemented repair; retain automatic corrections',
            'evidence': ['repair.txt'], 'validation': self.httpd.execution_config()['validation'],
            'reuse_implementation': True})
        self.assertEqual(status, 200, offered)
        return offered

    def test_explicit_reuse_starts_with_review_and_keeps_automatic_corrections(self):
        self.exhaust()
        old_graph = self.graph_bytes
        offered = self.review_offer()
        self.assertIn('adopted_implementation', offered['settings'])
        status, result = self.decide_approval(5, offered['approval_request'])
        self.assertEqual(status, 200, result)
        self.assertTrue(result['kickoff']['dispatch'])
        self.assertEqual(task_graph.node(self.graph(), 'implement')['state'], 'completed')
        roles = []
        def replies(n, spec):
            roles.append(spec['role'])
            if spec['role'] == 'correction':
                self.tree = 'after-fix'
            return default_reply('fail' if n == 1 else 'pass')(n, spec)
        self.assertEqual(self.run_to_end(5, replies), 'awaiting_gate')
        self.assertEqual(roles, ['reviewer', 'correction', 'reviewer'])
        self.assertEqual(old_graph, (self.workflow / 'executions/5/5-w1.graph.json').read_bytes())

    def test_chat_reuses_pending_review_offer_on_the_blocked_card(self):
        self.exhaust()
        offered = self.review_offer()
        count = len(self.launches)
        status, shown = self.call('POST', '/api/tasks/5/chat/offer', {'request_id': 'chat-review-existing'})
        self.assertEqual(status, 200, shown)
        self.assertEqual(shown['state'], 'awaiting_approval')
        self.assertEqual(shown['terms']['approval_request_id'], offered['approval_request']['id'])
        self.assertEqual(count, len(self.launches))

    def test_reused_implementation_changed_checkout_requires_fresh_validation(self):
        self.exhaust()
        offered = self.review_offer()
        before = len(self.launches)
        self.tree = 'changed-after-offer'
        status, result = self.decide_approval(5, offered['approval_request'])
        self.assertTrue(result['kickoff']['dispatch'], result)
        self.assertEqual(len(self.launches), before + 1, result)
        self.assertEqual(self.graph_bytes, (self.workflow / 'executions/5/5-w1.graph.json').read_bytes())
        self.assertEqual(self.ledger()['active']['attempts'], [])  # validation remains outstanding

    def test_one_approval_covers_failed_review_correction_and_passing_review(self):
        self.exhaust()
        old_history = copy.deepcopy(self.ledger()['history'])
        old_graph = self.graph_bytes
        status, offered = self.prepare()
        self.assertEqual(status, 200, offered)
        self.assertEqual(offered['settings']['correction_ceiling'], 1)
        self.assertEqual(old_graph, (self.workflow / 'graphs/5.json').read_bytes())
        self.assertIsNone(self.ledger()['active'])
        self.assertEqual(self.ledger()['history'], old_history)
        request = offered['approval_request']
        status, approved = self.decide_approval(5, request)
        self.assertEqual(status, 200, approved)
        self.assertTrue(approved['kickoff']['dispatch'])
        self.assertEqual(self.graph()['config']['correction_ceiling'], 1)
        self.assertNotIn('execution_continuation', self.ticket(5))
        self.assertNotIn('continuation', self.ledger()['active']['settings'])
        terms = offered['approval_request']['execution_offer']['continuation']
        roles, prompts = [], []
        def replies(n, spec):
            roles.append(spec['role'])
            prompts.append(spec['prompt'])
            if spec['role'] == 'correction':
                self.tree = 'tree-after-correction'
            return default_reply('fail' if n == 1 else 'pass')(n, spec)
        self.assertEqual(self.run_to_end(5, replies), 'awaiting_gate')
        self.assertEqual(roles, ['reviewer', 'correction', 'reviewer'])
        for prompt in prompts:  # the approved delta and its evidence bound the writer, both reviews and the correction
            self.assertIn('Approved remaining scope:\n' + terms['scope'], prompt)
            self.assertIn('Evidence to inspect:\n' + '\n'.join(terms['evidence']), prompt)
        self.assertEqual(self.ledger()['active']['authorization']['approval_request_id'], request['id'])
        self.assertEqual(old_graph, (self.workflow / 'executions/5/5-w1.graph.json').read_bytes())
        self.assertEqual(self.ledger()['history'], old_history)
        self.assertNotEqual(self.ticket(5)['status'], 'DONE')
        approvals = [x for x in self.ticket(5)['approval_requests'] if x.get('id') == request['id']]
        self.assertEqual(len(approvals), 1)

    def test_new_offer_proposes_explicit_budget_for_three_rounds_without_granting_it(self):
        self.exhaust()
        self.configure({'execution': {'version': 1, 'correction_ceiling': 3,
            'unattended': self.limits,
            'validation': {'test_suites': [{'directory': 'tests', 'pattern': 'test_widget.py'}],
                'jsdom_path': str(self.repo / 'node_modules')}}})
        status, offered = self.prepare()
        self.assertEqual(status, 200, offered)
        self.assertEqual(offered['settings']['budget_terms']['additional_allowance'], {'max_minutes': 20})
        self.assertFalse(offered['dispatch'])
        self.assertIsNone(self.ledger()['active'])
        self.assertEqual(self.graph_bytes, (self.workflow / 'graphs/5.json').read_bytes())

class LegacyConsent(unittest.TestCase):
    def settings(self):
        return {'correction_ceiling': 2, 'sources': {'correction_ceiling': 'task'}}

    def test_legacy_offer_remains_zero_and_its_exact_settings_are_preserved(self):
        settings = self.settings()
        consent = {'base_settings_sha': te._digest(settings), 'previous_workflow': '5-w1'}
        problems = []
        result = continuation.apply_settings(settings, {'execution_continuation': consent}, problems)
        self.assertEqual(problems, [])
        self.assertEqual(result, {'correction_ceiling': 0, 'sources': {
            'correction_ceiling': 'approved continuation (old ceiling unchanged)'}, 'continuation': consent})
        self.assertEqual(settings, self.settings())

    def test_changed_allowance_cannot_reuse_an_offer(self):
        settings = self.settings()
        consent = {'base_settings_sha': te._digest(settings), 'correction_ceiling': 3}
        problems = []
        result = continuation.apply_settings(settings, {'execution_continuation': consent}, problems)
        self.assertTrue(problems)
        self.assertEqual(result, settings)


class StoppedRunAccount(Exhausted):
    def test_runtime_invalidation_agrees_with_queue_and_preserves_recorded_evidence(self):
        self.exhaust()
        before = copy.deepcopy(self.ledger())
        for runtime in ("changed-runtime", None):
            with self.subTest(runtime=runtime), mock.patch.object(task_evidence, "RUNTIME", return_value=runtime):
                found = self.outcome()
                queued = next(t for t in self.queue()["results"]["tasks"] if t["task_id"] == 5)
            self.assertEqual(found["validation"]["state"], "incomplete")
            self.assertEqual(found["validation"]["checks"][0]["state"], "stale")
            self.assertEqual(queued["validation"][0]["state"], "stale")
            self.assertIn("runtime", found["validation"]["checks"][0]["why"])
        self.assertEqual(self.ledger(), before)

    def test_stopped_guidance_uses_shared_continue_without_lane_shuffle(self):
        for row in ({}, {"interruption": {"cause": "provider_interruption"}}):
            with self.subTest(row=row):
                guidance = task_outcome._recommended("stopped", row, {"state": "not_available", "reason": "held"})
                self.assertIn("Continue for this task", guidance)
                self.assertIn("Stop", guidance)
                self.assertIn("budget", guidance)
                self.assertNotIn("To Do", guidance)
                self.assertNotIn("Run next", guidance)

    def test_the_account_is_the_recorded_findings_and_reading_it_writes_nothing(self):
        self.exhaust()
        ticket_before = (self.workflow / "tickets/5.json").read_bytes()
        found = self.outcome()
        self.assertEqual((found["state"], found["workflow_id"]), ("review_failed", "5-w1"))
        self.assertIn("did not pass independent review", found["summary"])
        self.assertIn("limit of 1 automatic correction", found["why"])
        outstanding = found["findings"]["outstanding"]
        self.assertEqual([r["node"] for r in outstanding], ["review-2"])
        self.assertEqual(outstanding[0]["summary"], self.review_doc()["summary"])
        self.assertEqual([r["node"] for r in found["findings"]["earlier"]], ["review-1"])
        self.assertEqual(found["validation"]["state"], "passed")
        self.assertEqual(found["offer"]["state"], "can_prepare")
        self.assertIn("Prepare a bounded continuation offer", found["recommended"])
        self.assertTrue(found["remaining"])
        parked = self.queue()["parked"]
        self.assertEqual(parked[0]["outcome"]["findings"]["outstanding"][0]["summary"], outstanding[0]["summary"])
        self.assertEqual(ticket_before, (self.workflow / "tickets/5.json").read_bytes())
        self.assertEqual(self.graph_bytes, (self.workflow / "graphs/5.json").read_bytes())

    def test_unreadable_review_evidence_invents_nothing_and_offers_nothing(self):
        self.exhaust()
        graph = self.graph()
        ref = task_graph.own_review_refs(graph, task_graph.node(graph, "review-2"))[-1]
        (self.repo / ref).write_text("not json")
        found = self.outcome()
        self.assertEqual(found["findings"]["state"], "unavailable")
        self.assertIsNone(found["findings"]["outstanding"][0]["summary"])
        self.assertIn("None are shown", found["findings"]["note"])
        status, reply = self.prepare()
        self.assertEqual(status, 409, reply)
        self.assertIn("cannot be read", reply["error"])
        self.assertEqual(self.ledger()["pending_intent"], None)

    def test_failed_skipped_and_uncollected_checks_stay_visible(self):
        rows = [{"id": "a", "state": "passed", "why": "ok", "skipped": [], "log": None, "at": None},
                {"id": "b", "state": "failed", "why": "exit 1", "skipped": [], "log": "x.log", "at": None},
                {"id": "c", "state": "missing", "why": "not collected for this plan", "skipped": [], "log": None, "at": None},
                {"id": "d", "state": "stale", "why": "passed on an earlier checkout", "skipped": [], "log": None, "at": None}]
        with mock.patch.object(task_outcome.task_evidence, "account", return_value=rows):
            found = task_outcome._validation({"evidence_plan": {}}, {}, None)
        self.assertEqual(found["state"], "failed")
        self.assertEqual((found["passed"], found["total"]), (1, 4))
        for words in ("1 failed", "1 not run or skipped", "1 passed only on an earlier checkout"):
            self.assertIn(words, found["text"])
        with mock.patch.object(task_outcome.task_evidence, "account", return_value=[]):
            none = task_outcome._validation({}, {}, None)
        self.assertEqual(none["state"], "not_collected")
        self.assertIn("no pass is implied", none["text"])

    def test_evidence_is_served_only_by_listed_id(self):
        self.exhaust()
        listed = {e["id"] for e in self.outcome()["evidence"]}
        self.assertIn("review/review-2", listed)
        status, shown = self.call("GET", "/api/tasks/5/evidence?item=review/review-2")
        self.assertEqual(status, 200, shown)
        self.assertIn(self.review_doc()["summary"], shown["text"])
        self.assertEqual(self.call("GET", "/api/tasks/5/evidence?item=graph")[0], 200)
        for item in ("../../harmony.json", "review/nope", "check/none", "/etc/passwd", ""):
            self.assertEqual(self.call("GET", "/api/tasks/5/evidence?item=" + item)[0], 404, item)
        self.assertEqual(self.call("GET", "/api/tasks/6/evidence?item=graph")[0], 404)

    def test_evidence_outside_this_tasks_records_is_refused(self):
        self.exhaust()
        graph = self.graph()
        ref = task_graph.own_review_refs(graph, task_graph.node(graph, "review-2"))[-1]
        secret = self.repo / "secret.json"
        secret.write_text(json.dumps({"summary": "outside"}))
        (self.repo / ref).unlink()
        (self.repo / ref).symlink_to(secret)
        status, reply = self.call("GET", "/api/tasks/5/evidence?item=review/review-2")
        self.assertEqual(status, 409, reply)
        self.assertNotIn("outside", json.dumps(reply))

    def test_a_running_or_passed_task_has_no_account(self):
        self.queued(5)
        self.assertIsNone(self.outcome())
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertIsNone(self.outcome())
        self.assertEqual(self.prepare()[0], 409)


class ContinuationOffer(Exhausted):
    def offered(self):
        status, reply = self.prepare()
        self.assertEqual(status, 200, reply)
        return reply["approval_request"]

    def test_preparing_grants_nothing_is_idempotent_and_states_its_terms(self):
        self.exhaust()
        launches, blocker = len(self.launches), self.ticket(5)["blocker"]
        revision = self.ticket(5)["board"]["revision"]
        request = self.offered()
        again = self.prepare(revision)[1]
        self.assertEqual(again["approval_request"]["id"], request["id"])
        self.assertEqual(self.prepare()[1]["approval_request"]["id"], request["id"])  # the same offer at a later revision
        self.assertEqual(len(self.launches), launches)
        self.assertEqual(self.graph_bytes, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(self.history, self.ledger()["history"])
        self.assertEqual(self.ticket(5)["blocker"], blocker)
        self.assertIsNone(self.ledger()["active"])
        offer = self.outcome()["offer"]
        self.assertEqual(offer["state"], "pending")
        self.assertEqual((offer["request_id"], offer["binding_token"]), (request["id"], request["binding_token"]))
        self.assertIn(self.review_doc()["summary"], offer["scope"])
        self.assertEqual(offer["correction_ceiling"], 1)
        self.assertEqual(offer["previous_workflow"], "5-w1")
        self.assertTrue(offer["roles"]["writer"]["model"] and offer["roles"]["reviewer"]["model"])
        self.assertIn("test_widget.py", " ".join(offer["validation"]))
        self.assertIn("20 additional provider minutes", offer["time"])
        self.assertIn("no spend limit", offer["spend"])
        self.assertIn("2 validation and 2 recovery", offer["retries"])
        self.assertIn("Nothing has started", self.outcome()["recommended"])

    def test_authorizing_runs_only_that_offer_once_and_preserves_history_to_a_real_completion(self):
        self.exhaust()
        request = self.offered()
        launches = len(self.launches)
        status, result = self.decide_approval(5, request)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        self.assertEqual(len(self.launches), launches + 1)
        self.assertEqual(self.launches[-1][:2], (5, "5-w2"))
        self.assertEqual(self.graph_bytes, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(self.ledger()["history"], self.history)
        self.assertEqual(self.queue()["parked"], [])
        self.assertIsNone(self.outcome())

        # A repeated decision, Start or prepare launches nothing more.
        status, replay = self.decide_approval(5, request)  # reconciles to the recorded Approve; starts nothing
        self.assertEqual((status, replay["already_recorded"], replay["request"]["state"]), (200, True, "approved"))
        self.assertFalse(replay["kickoff"]["dispatch"])
        self.assertEqual(self.decide_approval(5, request, "defer")[0], 409)  # a different decision stays final
        self.assertEqual(self.call("POST", "/api/tasks/5/continuation/start",
                                   {"approval_request_id": request["id"]})[0], 409)
        self.assertEqual(self.prepare()[0], 409)
        self.assertEqual(len(self.launches), launches + 1)

        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        self.assertIsNone(self.outcome())
        self.assertNotEqual(self.ticket(5)["status"], "DONE")  # a passed review still needs final human review
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w2")
        self.assertEqual(len(self.launches), launches + 1)

    def test_a_failed_continuation_parks_only_after_its_approved_correction_allowance(self):
        self.exhaust()
        self.decide_approval(5, self.offered())
        self.assertEqual(self.run_to_end(5, default_reply("fail")), "review_failed")
        self.chain()
        parked = self.queue()["parked"]
        self.assertEqual([e["task_id"] for e in parked], [5])
        self.assertEqual(parked[0]["outcome"]["workflow_id"], "5-w2")
        self.assertIn("limit of 1 automatic correction", parked[0]["outcome"]["why"])
        self.assertEqual(self.ledger()["history"][0], self.history[0])

    def test_defer_and_request_changes_start_nothing_and_a_new_offer_can_follow(self):
        self.exhaust()
        launches = len(self.launches)
        action = self.ticket(5)["blocker"]["human_action"]
        request = self.offered()
        self.assertIn("continuation offer", self.ticket(5)["board"]["next_action"])
        status, result = self.decide_approval(5, request, "defer")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["kickoff"]["outcome"], "declined")
        self.assertEqual(self.ticket(5)["board"]["next_action"], action)  # the decided offer no longer asks for anything
        found = self.outcome()["offer"]
        self.assertEqual((found["state"], found["decided"]["state"]), ("can_prepare", "deferred"))
        self.assertEqual(self.graph_bytes, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual([e["task_id"] for e in self.queue()["parked"]], [5])

        second = self.offered()
        self.assertNotEqual(second["id"], request["id"])
        self.assertEqual(self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": second["id"], "action": "task_execute", "gate_id": second["gate_id"],
            "binding": second["binding_token"], "decision": "request_changes", "note": "Narrow it"})[0], 200)
        found = self.outcome()["offer"]
        self.assertEqual((found["decided"]["state"], found["decided"]["note"]), ("changes_requested", "Narrow it"))
        self.assertEqual(len(self.launches), launches)
        self.assertIsNone(self.ledger()["pending_intent"])

    def test_a_new_offer_after_a_defer_can_be_authorized_and_runs_once(self):
        self.exhaust()
        launches = len(self.launches)
        self.assertEqual(self.decide_approval(5, self.offered(), "defer")[0], 200)
        second = self.offered()
        status, result = self.decide_approval(5, second)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        self.assertEqual(len(self.launches), launches + 1)
        self.assertEqual(self.queue()["parked"], [])

    def test_a_stale_offer_cannot_be_decided_and_says_so(self):
        self.exhaust()
        request = self.offered()
        launches = len(self.launches)
        doc = self.ticket(5)
        doc["acceptance_criteria"] = ["A different criterion"]
        self.write(doc)
        found = self.outcome()["offer"]
        self.assertEqual(found["decided"]["state"], "stale")
        self.assertNotIn(found["state"], ("pending", "approved"))
        self.assertEqual(self.decide_approval(5, request)[0], 409)
        self.assertEqual(len(self.launches), launches)
        self.assertEqual(self.graph_bytes, (self.workflow / "graphs/5.json").read_bytes())

    def test_a_stale_revision_is_refused_as_stale(self):
        self.exhaust()
        status, reply = self.prepare(self.ticket(5)["board"]["revision"] - 1)
        self.assertEqual(status, 409)
        self.assertTrue(reply.get("stale"), reply)
        self.assertIsNone(self.ledger()["pending_intent"])

    def test_an_approval_held_by_the_queue_waits_then_starts_once(self):
        self.exhaust()
        request = self.offered()
        self.queued(6)  # another task now holds the queue's one slot
        launches = len(self.launches)
        result = self.decide_approval(5, request)[1]
        self.assertFalse(result["kickoff"]["dispatch"], result)
        self.assertEqual(result["kickoff"]["outcome"], "queued")
        self.assertEqual(len(self.launches), launches)
        self.assertEqual(self.graph_bytes, (self.workflow / "graphs/5.json").read_bytes())
        self.assertIsNone(self.ledger()["active"])
        found = self.outcome()["offer"]
        self.assertEqual(found["state"], "approved")
        self.assertIn("Task #6", found["held"])
        self.assertIn("has not started", self.outcome()["recommended"])

        status, reply = self.call("POST", "/api/tasks/5/continuation/start", {"approval_request_id": request["id"]})
        self.assertEqual(status, 200, reply)
        self.assertEqual(len(self.launches), launches)
        # Reloading a Companion changes nothing about it: it is all read back from the records.
        self.assertEqual(self.outcome()["offer"]["request_id"], request["id"])

        self.assertEqual(self.run_to_end(6), "awaiting_gate")
        self.chain()
        self.assertEqual(self.launches[-1][:2], (5, "5-w2"))
        self.assertEqual(self.call("POST", "/api/tasks/5/continuation/start",
                                   {"approval_request_id": request["id"]})[0], 409)

        self.assertEqual(sum(1 for t, wf, _ in self.launches if wf == "5-w2"), 1)
        self.assertEqual(self.queue()["parked"], [])

    def test_start_authorizes_nothing_of_its_own(self):
        self.exhaust()
        request = self.offered()
        launches = len(self.launches)
        self.assertEqual(self.call("POST", "/api/tasks/5/continuation/start",
                                   {"approval_request_id": request["id"]})[0], 409)  # pending, not approved
        self.assertEqual(self.call("POST", "/api/tasks/5/continuation/start",
                                   {"approval_request_id": "made-up"})[0], 409)
        self.assertEqual(self.call("POST", "/api/tasks/5/continuation/start",
                                   {"approval_request_id": request["id"], "grant": True})[0], 400)
        self.assertEqual(len(self.launches), launches)
        self.assertEqual(self.outcome()["offer"]["state"], "pending")


class QueueNotices(Exhausted):
    def claim(self):
        status, reply = self.call("POST", "/api/queue/notices", {"via": "test"})
        self.assertEqual(status, 200, reply)
        return reply["notices"]

    def test_running_and_waiting_work_is_quiet(self):
        self.queued(5, 6)
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.call("GET", "/api/queue/notices")[1]["notices"], [])

    def test_a_failure_is_told_once_across_a_restart_and_reading_marks_nothing(self):
        self.exhaust()
        listed = self.call("GET", "/api/queue/notices")[1]
        self.assertIn("does not send a desktop push", listed["delivery"])
        self.assertEqual([(n["task_id"], n["kind"], n["delivered"]) for n in listed["notices"]], [(5, "failed", None)])
        notice = self.claim()[0]
        self.assertEqual(notice["path"], "/#inspect/5/outcome")
        self.assertIn("Task #5", notice["headline"])
        self.assertNotIn(self.review_doc()["summary"], notice["headline"])  # a reviewer's words never enter a prompt
        self.assertEqual(self.claim(), [])
        # A restarted Companion reads the same marks.
        board = self.board_obj()
        self.assertEqual(task_queue.claim_notices(board, self.httpd.execution_config(), via="t", now=te._now())["notices"], [])
        self.assertTrue(self.call("GET", "/api/queue/notices")[1]["notices"][0]["delivered"])

    def test_each_terminal_outcome_of_a_continuation_is_told_and_routine_polls_are_not(self):
        self.exhaust()
        self.assertEqual([n["kind"] for n in self.claim()], ["failed"])
        request = self.call("POST", "/api/tasks/5/continuation/prepare",
                            {"expected_revision": self.ticket(5)["board"]["revision"]})[1]["approval_request"]
        self.assertEqual(self.claim(), [])  # preparing is not an outcome
        self.decide_approval(5, request)
        self.assertEqual(self.claim(), [])  # nor is running
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        told = self.claim()
        self.assertEqual([(n["task_id"], n["kind"]) for n in told], [(5, "decision_required")])
        self.assertEqual(told[0]["path"], "/#inspect/5/decision")
        self.assertEqual(self.claim(), [])

    def test_a_real_failure_reaches_the_prompt_hook_once_and_the_mcp_tool_can_read_it(self):
        self.exhaust()
        port = self.httpd.server_address[1]
        record = {"instance": "a" * 32, "port": port, "project": str(self.repo)}
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s-1", "turn_id": "t-1", "prompt": "hello"}
        with mock.patch.object(local_mcp, "active_companions", return_value=[record]):
            listed = local_mcp.call_tool("get_queue_notices", {})
        self.assertEqual(listed["notices"][0]["open"], f"http://127.0.0.1:{port}/#inspect/5/outcome")
        self.assertIsNone(listed["notices"][0]["delivered"])

        self.assertTrue(codex_bridge._surfaces_notices(payload, [record]))
        told = codex_bridge.prompt_context(payload, [record], *codex_bridge.claim_queue_notices(record))
        self.assertIn("Task #5", told["systemMessage"])
        self.assertIn(f"http://127.0.0.1:{port}/#inspect/5/outcome", told["systemMessage"])
        self.assertIn("They grant nothing", told["hookSpecificOutput"]["additionalContext"])
        self.assertIn("does not send desktop push", told["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn(self.review_doc()["summary"], json.dumps(told))

        again = codex_bridge.prompt_context(payload, [record], *codex_bridge.claim_queue_notices(record))
        self.assertNotIn("systemMessage", again)
        with mock.patch.object(local_mcp, "active_companions", return_value=[record]):
            self.assertEqual(local_mcp.call_tool("get_queue_notices", {"acknowledge": True})["notices"], [])
        self.assertEqual(self.launches[-1][:2], (5, "5-w1"))  # telling Codex started nothing

    def test_outcomes_beyond_one_prompts_limit_wait_for_the_next_prompt_and_each_is_shown_once(self):
        port = self.httpd.server_address[1]
        record = {"instance": "a" * 32, "port": port, "project": str(self.repo)}
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s-1", "turn_id": "t-1", "prompt": "hello"}
        count = codex_bridge.MAX_PROMPT_NOTICES + 2
        outcomes = [{"key": f"{i}:{i}-w1:failed:unfinished", "task_id": i, "workflow_id": f"{i}-w1", "kind": "failed",
                     "headline": f"Task #{i} stopped.", "path": f"/#inspect/{i}/outcome"} for i in range(1, count + 1)]
        with mock.patch.object(task_queue, "notices", return_value={"notices": outcomes, "delivery": "next prompt"}):
            first = codex_bridge.prompt_context(payload, [record], *codex_bridge.claim_queue_notices(record))
            second = codex_bridge.prompt_context(payload, [record], *codex_bridge.claim_queue_notices(record))
            third = codex_bridge.prompt_context(payload, [record], *codex_bridge.claim_queue_notices(record))
        self.assertIn("…and 2 more on your next prompt.", first["systemMessage"])
        self.assertNotIn("more on your next prompt", second["systemMessage"])
        self.assertNotIn("systemMessage", third)
        shown = first["systemMessage"] + second["systemMessage"]
        for notice in outcomes:
            self.assertEqual(shown.count(f"http://127.0.0.1:{port}{notice['path']}"), 1, notice["key"])

    def test_a_claim_limit_must_be_a_positive_whole_number_and_a_refusal_marks_nothing(self):
        self.exhaust()
        for limit in (0, -1, 1.5, True, "5"):
            self.assertEqual(self.call("POST", "/api/queue/notices", {"via": "t", "limit": limit})[0], 400, limit)
        self.assertIsNone(self.call("GET", "/api/queue/notices")[1]["notices"][0]["delivered"])
        reply = self.call("POST", "/api/queue/notices", {"via": "t", "limit": 1})[1]
        self.assertEqual(([n["task_id"] for n in reply["notices"]], reply["remaining"]), ([5], 0))

    def test_a_damaged_delivery_record_refuses_rather_than_repeats(self):
        self.exhaust()
        (self.workflow / "execution-queue/notices.json").write_text("not json")
        self.assertEqual(self.call("POST", "/api/queue/notices", {"via": "test"})[0], 409)

    def test_the_route_accepts_only_its_own_field(self):
        self.assertEqual(self.call("POST", "/api/queue/notices", {"via": "t", "grant": True})[0], 400)


class OutcomePage(Exhausted):
    from test_task_kickoff import LifecyclePage
    page = LifecyclePage.page
    real = LifecyclePage.real

    def test_the_queue_shows_one_actionable_account_with_a_prepare_that_sends_only_the_revision(self):
        self.exhaust()
        revision = self.ticket(5)["board"]["revision"]
        responses = self.real()
        responses["/api/tasks/5/continuation/prepare"] = {"body": {"ok": True, "outcome": "awaiting_approval"}}
        shots = self.page("#inspect/5", responses, [{"wait": 80}, {"snapshot": "s"},
                          {"click": ".outcome-recovery button"}, {"snapshot": "after"}])
        self.assertIsNone(shots["s"]["queue"]["parked"])
        self.assertIn(self.review_doc()["summary"], shots["s"]["inspect"])
        self.assertEqual([r for r in shots["after"]["requests"] if r["path"].endswith("/prepare")],
                         [{"path": "/api/tasks/5/continuation/prepare", "method": "POST",
                           "body": {"expected_revision": revision}}])

    def test_failed_and_skipped_checks_are_rendered_as_they_are(self):
        self.exhaust()
        responses = self.real()
        outcome = responses["/api/board"]["body"]["queue"]["parked"][0]["outcome"]
        outcome["validation"] = {"state": "failed", "text": "0 of 3 required checks passed", "passed": 0, "total": 3, "checks": [
            {"id": "unit", "state": "failed", "why": "exit 1", "skipped": []},
            {"id": "browser", "state": "missing", "why": "not collected for this plan", "skipped": []},
            {"id": "ui", "state": "failed", "why": "skipped required", "skipped": ["test_page: Chrome not available"]}]}
        def project_fixture(value):
            if isinstance(value, dict):
                if isinstance(value.get("outcome"), dict):
                    value["outcome"]["validation"] = outcome["validation"]
                for nested in value.values():
                    project_fixture(nested)
            elif isinstance(value, list):
                for nested in value:
                    project_fixture(nested)
        project_fixture(responses)
        parked = " ".join(self.page("#inspect/5", responses, [{"snapshot": "s"}])["s"]["inspect"].split())
        for words in ("0 of 3 required checks passed", "unit: FAILED (exit 1)", "browser: NOT RUN",
                      "Skipped: test_page: Chrome not available"):
            self.assertIn(words, parked, words)

    def test_a_pending_offer_is_decided_beside_its_findings_with_the_exact_binding(self):
        self.exhaust()
        request = self.prepare()[1]["approval_request"]
        responses = self.real()
        responses["/api/tasks/5/approval/decide"] = {"body": {"ok": True, "next_step": "Nothing started"}}
        shots = self.page("#inspect/5", responses, [
            {"snapshot": "s"}, {"click": '#inspect button[data-decision="defer"]'}, {"snapshot": "after"}])
        parked = " ".join(shots["s"]["inspect"].split())
        for words in ("Bounded continuation offer", "Remaining scope", "Writer", "Independent reviewer", "Limit 1",
                      "Required checks", "test_widget.py", "20 provider minutes", "no spend limit", "stay on record",
                      "Authorize continuation", "Request changes", "Defer"):
            self.assertIn(words, parked, words)
        posted = [r for r in shots["after"]["requests"] if r["path"].endswith("/decide")]
        self.assertEqual(posted, [{"path": "/api/tasks/5/approval/decide", "method": "POST", "body": {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "defer"}}])
        self.assertNotIn("error", shots["after"]["status"].get("class", ""))

    def test_inspect_keeps_one_decision_directly_after_the_account(self):
        self.exhaust()
        self.prepare()
        responses = self.real()
        responses["/api/inspect/5"] = {"body": self.call("GET", "/api/inspect/5")[1]}
        text = " ".join(self.page("#inspect/5/outcome", responses, [{"snapshot": "s"}])["s"]["inspect"].split())
        self.assertLess(text.index("Decision needed"), text.index("Outstanding reviewer findings"))  # decision stays above report
        self.assertEqual(text.count("Authorize continuationRequest changes"), 1)
        self.assertNotIn("Approve execution", text)

    def test_evidence_is_fetched_by_id_from_the_page(self):
        self.exhaust()
        responses = self.real()
        responses["/api/tasks/5/evidence"] = {"body": {"ok": True, "text": "THE FULL RECORD", "truncated": False}}
        shots = self.page("#inspect/5", responses, [
            {"click": '#inspect .outcome-evidence-list > summary'},
            {"click": '#inspect .outcome-evidence[data-item="review/review-2"] > summary'},
            {"wait": 50}, {"snapshot": "s"}])
        self.assertIn("THE FULL RECORD", shots["s"]["inspect"])
        self.assertEqual(shots["s"]["fetches"]["/api/tasks/5/evidence"], 1)

    def test_a_failed_owners_hold_is_said_in_the_panel(self):
        self.exhaust()
        responses = self.real()
        responses["/api/board"]["body"]["queue"]["hold"] = {"task_id": 6, "owner": 5, "summary": "Task #6 cannot start yet.",
                                                            "detail": "details"}
        responses["/api/board"]["body"]["queue"]["message"] = "Held before Task #6"
        self.assertTrue(self.page("#inspect/5", responses, [{"snapshot": "s"}])["s"]["queue"]["hidden"])


@unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class RealCompanion(Exhausted):
    """The real page against the real server in real Chrome, at desktop and narrow widths; only providers are simulated."""

    def drive(self, steps):
        for path, body in (("/api/tour", {"status": "skipped"}), ("/api/setup", {"dismissed": True})):
            self.assertEqual(self.call("POST", path, body)[0], 200)
        out = run_browser(self, origin=f"http://127.0.0.1:{self.httpd.server_address[1]}", steps=steps)
        self.assertEqual(out["errors"], [])
        return out["snapshots"]

    def fits(self, shot, width):
        self.assertTrue(shot["found"])
        self.assertEqual(shot["overflowing"], [])
        self.assertLessEqual(shot["pageScrollWidth"], width)

    def test_the_whole_journey_from_exhausted_review_to_one_authorized_continuation(self):
        self.exhaust()
        launches = len(self.launches)
        finding = self.review_doc("review-2")["summary"].split("\n")[0]  # authorizing replaces the live graph
        recovery = '#inspect .outcome-recovery'
        wait = lambda state: {"waitFor": f"document.querySelector('{recovery}')?.dataset.state === '{state}'"}
        evidence = '#inspect .outcome-evidence[data-item="review/review-2"]'
        shots = self.drive([
            {"viewport": {"width": 1280, "height": 900}}, {"goto": "#inspect/5"}, wait("can_prepare"),
            {"eval": "document.querySelectorAll('#inspect details:has(.outcome-recovery)').forEach(d=>d.open=true)"},
            {"layout": "desktop_stopped", "within": "#inspect-body"},
            {"eval": "document.querySelectorAll('#inspect details:has(.outcome-recovery)').forEach(d=>d.open=true)"}, {"click": recovery + " button"}, wait("pending"),
            {"layout": "desktop_offer", "within": "#inspect-body"},
            {"click": '#inspect button[data-decision="defer"]'}, wait("can_prepare"),
            {"layout": "deferred", "within": "#inspect-body"},
            {"eval": "document.querySelectorAll('#inspect details:has(.outcome-recovery)').forEach(d=>d.open=true)"}, {"click": recovery + " button"}, wait("pending"),
            {"viewport": {"width": 390, "height": 800}},
            {"goto": "#inspect/5"}, wait("pending"),  # a refresh finds the same offer
            {"layout": "narrow_offer", "within": "#inspect-body"},
            {"eval": "document.querySelectorAll('#inspect details:has(.outcome-evidence-list)').forEach(d=>d.open=true)"},
            {"click": '#inspect .outcome-evidence-list > summary'},
            {"click": evidence + " > summary"},
            {"waitFor": f"document.querySelector('{evidence} pre').textContent.includes('Verdict')"},
            {"eval": "new Promise(done => setTimeout(done, 6500))"},  # polls leave what the reader opened alone
            {"waitFor": f"document.querySelector('{evidence}').open"},
            {"layout": "narrow_evidence", "within": "#inspect-body"},
            {"goto": "#inspect/5/outcome"}, {"waitFor": "document.activeElement?.classList.contains('run-outcome')"},
            {"layout": "narrow_inspect", "within": "#inspect-body"},
            {"viewport": {"width": 1280, "height": 900}},
            {"layout": "desktop_inspect", "within": "#inspect-body"},
            {"goto": "#inspect/5"}, wait("pending"),
            {"click": '#inspect button[data-decision="approve"]'},
            {"waitFor": "!document.querySelector('#inspect .run-outcome')"},
            {"layout": "started", "within": "body"},
        ])
        for name, width in (("desktop_stopped", 1280), ("desktop_offer", 1280), ("deferred", 1280), ("narrow_offer", 390),
                            ("narrow_evidence", 390), ("narrow_inspect", 390), ("desktop_inspect", 1280)):
            self.fits(shots[name], width)
        self.assertIn(finding, shots["desktop_stopped"]["text"])
        # Eligible: the explicit decision and the approval route stay in view; nothing offers a Retry.
        for name in ("desktop_stopped", "narrow_offer"):
            self.assertIn("continuation", shots[name]["text"].lower())
            self.assertNotIn("Retry", shots[name]["text"])
        self.assertIn("Prepare continuation offer", shots["desktop_stopped"]["text"])
        self.assertIn("Authorize continuation", shots["narrow_offer"]["text"])
        self.assertIn("deferred", shots["deferred"]["text"])
        self.assertIn("Verdict", shots["narrow_evidence"]["text"])
        self.assertIn("Authorize continuation", shots["desktop_inspect"]["text"])
        self.assertNotIn("Session results", shots["started"]["text"])

        self.assertEqual(len(self.launches), launches + 1)
        self.assertEqual(self.launches[-1][:2], (5, "5-w2"))
        self.assertEqual(self.graph_bytes, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(self.ledger()["history"], self.history)
        approved = [r for r in self.ticket(5)["approval_requests"] if r["state"] == "approved"]
        self.assertEqual(len(approved), 1)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        self.assertEqual(sum(1 for t, wf, _ in self.launches if wf == "5-w2"), 1)
        self.assertNotEqual(self.ticket(5)["status"], "DONE")


class ValidationRecovery(ws.Smoothing):
    """Task 102-w3: an exhausted legacy workflow whose prose reviews reported only missing live evidence."""
    ceiling = 1
    delivery = {**ws.DELIVERY, "activate": ws.ACTIVATE}
    LEGACY = ("AC2 unmet: missing actual Companion before/after first-open, switching and refresh timings and "
              "desktop/narrow verification.")

    def setUp(self):
        super().setUp()
        (self.repo / "tests" / "test_widget.py").write_text(ws.LIVE_SUITE)
        self.live = []
        self.write(todo_ticket(5, granted=False, **ws.LIVE_CHANGE))  # bound by an execution approval, as 102 was
        self.decide_approval(5, self.add(5)[1]["approval"]["approval_request"])
        self.chain()
        self.suite_outputs = [ws.LIVE_SKIPPED] * 4
        legacy = "Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps({"verdict": "fail", "summary": self.LEGACY})
        self.roles = []
        self.assertEqual(self.run_to_end(5, self.reply(legacy)), "review_failed")  # the old, prose-only engine
        self.chain()
        self.assertEqual(self.roles, ["writer", "reviewer", "correction", "reviewer"])
        self.graph_bytes = (self.workflow / "graphs/5.json").read_bytes()
        self.history = copy.deepcopy(self.ledger(5)["history"])
        self.consumed = copy.deepcopy(self.ledger(5)["consumed"])
        self.approvals = copy.deepcopy(self.ticket(5).get("approvals"))
        self.prompts = self.requests(5)
        self.review = self.history[-1]["attempts"][-1]["run_id"]
        self.review_sha = json.loads((self.workflow / f"executions/5/{self.review}.review.json").read_text())[
            "stream_sha256"]

    def run_suite(self, spec):
        if task_evidence.LIVE_ENV in (spec.get("environment") or {}):
            self.live.append(spec)
            return {"exit_code": 0, "output": ws.LIVE_PASS, "error": None}  # AC2's bound live test passes
        return super().run_suite(spec)

    def reply(self, review_text):
        def reply(n, spec):
            self.roles.append(spec["role"])
            return (ws.codex_events(review_text), 0) if spec["role"] == "reviewer" else (ws.claude_events(), 0)
        return reply

    def recover(self, **changes):
        terms = dict(request_id="recover-5-w1-0001", workflow_id="5-w1", review_run_id=self.review,
                     review_sha256=self.review_sha, criterion="AC2", checks=[ws.LIVE_CHECK])
        terms.update(changes)
        return continuation.recover_validation(self.board_obj(), self.httpd.execution_config(), 5, **terms,
                                               actor="operator", now=te._now(), live=te.live_runs(self.runs),
                                               probe=ok_probe)

    def test_the_exhausted_workflow_recovers_evidence_only_under_its_own_consent_with_history_untouched(self):
        outcome = self.recover()
        self.assertEqual((outcome["outcome"], outcome["workflow_id"], outcome["dispatch"]), ("dispatched", "5-w2", True))
        ledger = self.ledger(5)
        self.assertEqual(ledger["history"], self.history)  # every old verdict, ceiling and counter as it was
        self.assertEqual(ledger["consumed"], self.consumed)  # the same consent, not consumed twice
        self.assertEqual(self.ticket(5).get("approvals"), self.approvals)
        self.assertEqual((self.workflow / "executions/5/5-w1.graph.json").read_bytes(), self.graph_bytes)
        graph = self.graph(5)
        implement = task_graph.node(graph, "implement")
        self.assertEqual((graph["config"]["correction_ceiling"], implement["state"]), (0, "completed"))
        self.assertEqual(implement["run_ids"], [a["run_id"] for a in self.history[-1]["attempts"]
                                                if a["role"] in ("writer", "correction")])
        self.assertEqual(ledger["active"]["authorization"]["approval_request_id"], self.consumed[-1])
        entry = self.ticket(5)["history"][-1]
        self.assertEqual((entry["outcome"], entry["criterion"], entry["classification"]),
                         ("validation_recovery", "AC2", "recorded summary: " + self.LEGACY))
        self.assertIsNone(self.ticket(5)["blocker"])
        # Named and idempotent: a repeat dispatches the same claim once and does nothing else.
        replay = self.recover()
        self.assertTrue(replay["replayed"])
        self.fake_dispatch(self.board_obj(), 5, "5-w2")
        self.assertFalse(self.recover()["dispatch"])
        self.assertEqual(self.ledger(5)["sequence"], 2)
        # Validation, then one independent read-only review; no writer, no correction.
        self.roles = []
        self.assertEqual(self.run_to_end(5, self.reply(ws.typed("fail", ws.MISSING))), "awaiting_gate")
        self.assertEqual(self.roles, ["reviewer"])
        self.chain()  # the coordinator: activation, served proof, the live check
        self.assertEqual(len(self.live), 1)
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")  # the human final review
        self.assertEqual(self.requests(5), self.prompts)  # no new execution approval
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1", "5-w2"])

    def test_only_the_exact_recorded_review_classification_and_plan_are_accepted(self):
        for changes in (dict(criterion="AC1"), dict(criterion=None), dict(review_sha256="0" * 64), dict(workflow_id="5-w9"),
                        dict(checks=["tests/test_widget.py::Other"]), dict(review_run_id="5-w1-review-1-x")):
            with self.subTest(changes), self.assertRaises(te.ExecutionError):
                self.recover(request_id="recover-bad-" + next(iter(changes)).replace("_", "-"), **changes)
        lock = te._worker_lock(self.workflow, 5)  # a worker or recorder still holds the checkout
        try:
            with self.assertRaises(te.ExecutionError):
                self.recover()
        finally:
            lock.close()
        self.assertEqual((self.workflow / "graphs/5.json").read_bytes(), self.graph_bytes)
        self.assertEqual(self.ledger(5)["history"], self.history)
        self.assertIsNone(self.ledger(5)["active"])
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])

    def test_the_recorded_102_wordings_are_read_exactly_and_a_code_finding_never_is(self):
        recorded = {
            "AC2 unmet: missing actual Companion before/after timings for first open, task switching and refresh, "
            "plus desktop/narrow verification on that Companion. Scoped loading and input-preservation changes "
            "address AC1 and the prior AC3 finding.": "AC2",
            self.LEGACY: "AC2",
            "AC2 remains unmet: measurement tooling was added but not run; actual Companion before/after first-open, "
            "switching and refresh timings and desktop/narrow verification are still missing.": "AC2",
            "AC2 remains unmet: actual Companion before/after first-open, task-switching and refresh timings, plus "
            "desktop/narrow verification, are still missing.": "AC2",
            "Early-to-full rendering can discard approval/preparation input; actual Companion timing and "
            "desktop/narrow verification required by criterion 2 are missing.": None,
            self.LEGACY + " Refresh drops approval input.": None,
            self.LEGACY + " AC1 unmet: the error state is wrong.": None}
        for summary, criterion in recorded.items():
            with self.subTest(summary):
                self.assertEqual(task_evidence.legacy_missing_evidence(summary), criterion)


class ValidationBeforeReviewRecovery(Simulated):
    """A failed deterministic check did not spend the approval's independent review."""
    ceiling = 0

    def setUp(self):
        super().setUp()
        self.write(todo_ticket(5, granted=False))
        approval = self.add(5)[1]["approval"]["approval_request"]
        self.decide_approval(5, approval)
        self.chain()
        self.suite_outputs = [DEFECT]
        self.assertEqual(self.run_to_end(5), "review_failed")
        self.chain()
        self.before = copy.deepcopy(self.ledger(5))
        attempt = self.before["history"][-1]["attempts"][-1]
        self.review = attempt["run_id"]
        self.ref = self.workflow / f"executions/5/{self.review}.review.json"

    def recover(self, **changes):
        import hashlib
        terms = dict(request_id="recover-unspent-review", workflow_id="5-w1", review_run_id=self.review,
                     review_sha256=hashlib.sha256(self.ref.read_bytes()).hexdigest(),
                     criterion=None, checks=["tests/test_widget.py"])
        terms.update(changes)
        return continuation.recover_validation(
            self.board_obj(), self.httpd.execution_config(), 5, **terms, actor="operator", now=te._now(),
            live=te.live_runs(self.runs), probe=ok_probe)

    def test_same_consent_revalidates_and_runs_only_the_original_unspent_review(self):
        outcome = self.recover()
        self.assertEqual(self.ledger(5)["history"], self.before["history"])
        self.assertEqual(self.ledger(5)["consumed"], self.before["consumed"])
        self.assertEqual(self.recover()["workflow_id"], outcome["workflow_id"])
        self.fake_dispatch(self.board_obj(), 5, outcome["workflow_id"])
        roles = []

        def reply(n, spec):
            roles.append(spec["role"])
            return default_reply()(n, spec)

        self.assertEqual(self.run_to_end(5, reply), "awaiting_gate")
        self.assertEqual(roles, ["reviewer"])
        self.assertEqual(self.ticket(5)["approvals"]["task_execute"]["request_id"], self.before["consumed"][-1])

    def test_changed_terms_or_unrelated_checks_cannot_use_the_old_consent(self):
        with self.assertRaises(te.ExecutionError):
            self.recover(checks=["tests/test_other.py"])
        with self.assertRaises(te.ExecutionError):
            self.recover(review_sha256="0" * 64)
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "unattended": self.limits,
                                      "validation": ws.BROWSER_PROFILE}})
        with self.assertRaises(te.ExecutionError):
            self.recover()
        self.assertIsNone(self.ledger(5)["active"])
        self.assertEqual(self.ledger(5)["history"], self.before["history"])


class AdoptedImplementation(rc.ReopenedFixture):
    """Reopened Task 93: its recorded repair becomes the new cycle's implement phase; nothing implements again."""

    def record(self, run_id="5-repair-00000001", **changes):
        doc = {"schema": te.recorder.SCHEMA, "run_id": run_id, "task_id": "5", "role": "writer",
               "started_at": te._now(), "ended_at": te._now(),
               "outcome": {"cli": {"value": "success", "exit_code": 0}}, **changes}
        (self.runs / f"{run_id}.json").write_text(json.dumps(doc))
        return run_id

    def adopt(self, run_id, request_id="adopt-5-00000001", revision=None):
        return continuation.adopt_recorded_implementation(
            self.board_obj(), 5, request_id=request_id, run_id=run_id,
            expected_revision=self.rev() if revision is None else revision, actor="operator",
            now=te._now(), live=te.live_runs(self.runs), runs_dir=self.runs)

    def test_the_recorded_repair_is_reviewed_not_reimplemented_and_still_needs_fresh_consent(self):
        self.revise()
        run_id, revision = self.record(), self.rev()
        adopted = self.adopt(run_id)
        self.assertEqual((adopted["outcome"], adopted["adoption"]["run_id"]), ("adopted", run_id))
        self.assertTrue(self.adopt(run_id, revision=revision)["replayed"])  # the same request, once
        body, kickoff = self.fresh_start()  # the human's fresh approval still decides the cycle
        self.assertEqual(body["approval_request"]["execution_offer"]["adopted_implementation"]["run_id"], run_id)
        self.assertEqual(kickoff["workflow_id"], "5-w2")
        self.assertEqual(task_graph.node(self.graph(), "implement")["run_ids"], [run_id])
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["reviewer"])  # no paid implementation again
        self.assertNotEqual(self.ticket(5)["status"], "DONE")  # the final acceptance stays the human's

    def test_an_unfinished_failed_or_earlier_run_is_never_adopted(self):
        self.revise()
        for run_id, changes in (("5-running-00000001", {"status": "running"}),
                                ("5-failed-000000001", {"outcome": {"cli": {"value": "error", "exit_code": 1}}}),
                                ("5-review-000000001", {"role": "reviewer"}),
                                ("5-earlier-00000001", {"started_at": "2000-01-01T00:00:00Z"})):
            with self.subTest(run_id), self.assertRaises(te.ExecutionError):
                self.adopt(self.record(run_id, **changes), request_id="adopt-" + run_id)
            (self.runs / f"{run_id}.json").unlink()
        self.assertNotIn("execution_adoption", self.ticket(5))
        # A changed record after adoption is refused at the claim, before anything is archived.
        run_id = self.record()
        self.adopt(run_id)
        (self.runs / f"{run_id}.json").write_text("{}")
        body = self.start(request_id="start-reopened-01")[1]
        status, decided = self.decide(body["approval_request"])
        self.assertNotEqual((decided.get("kickoff") or {}).get("outcome"), "dispatched", decided)
        self.assertEqual(self.archive(), [])

    def test_invalid_identity_revision_and_replay_leave_the_ticket_unchanged(self):
        self.revise()
        run_id = self.record()
        before = self.path(5).read_bytes()
        for request, revision in (("invalid request", self.rev()), ("adopt-wrong-revision", self.rev() - 1)):
            with self.subTest(request=request), self.assertRaises(te.store.StoreError):
                self.adopt(run_id, request_id=request, revision=revision)
            self.assertEqual(self.path(5).read_bytes(), before)
        with self.assertRaises(te.ExecutionError):
            self.adopt(self.record("6-repair-00000001", task_id="6"))
        self.assertEqual(self.path(5).read_bytes(), before)
        revision = self.rev()
        adopted = self.adopt(run_id, revision=revision)
        stored = self.path(5).read_bytes()
        replay = self.adopt(run_id, revision=revision)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["adoption"], adopted["adoption"])
        self.assertEqual(self.path(5).read_bytes(), stored)
        with self.assertRaises(te.ExecutionError):
            self.adopt(self.record("5-other-00000001"), revision=revision)
        self.assertEqual(self.path(5).read_bytes(), stored)


class FailedOwnerCheckout(BranchFixture):
    """A failed run's uncommitted work holds the checkout. Real git; only providers are simulated."""

    def setUp(self):
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": 0, "branches": {"base": "main"}}})

    def test_the_hold_is_explained_and_no_work_is_moved_committed_or_discarded(self):
        self.write(todo_ticket(5))
        self.assertEqual(self.add(5)[1]["queued"], True)
        self.assertEqual(self.run_to_end(5, self.writer("fail")), "review_failed")
        self.write(todo_ticket(6))
        self.assertEqual(self.add(6)[1]["queued"], True)
        branch, head, launches = self.head(), self.sha(), len(self.launches)
        status = self.git("status", "--porcelain")
        self.assertIn("task-5.txt", status)

        view = self.queue()
        self.assertEqual(view["hold"]["owner"], 5)
        summary = view["hold"]["summary"]
        for words in ("Task #6 cannot start yet", "Task #5's failed run left uncommitted work", "task-5.txt",
                      "has not been committed, discarded or moved", "no branch was switched", "Decide Task #5's recovery"):
            self.assertIn(words, summary)
        self.assertNotIn("nlh task branch checkpoint", json.dumps(view["hold"]))
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual((self.head(), self.sha(), self.git("status", "--porcelain"), len(self.launches)),
                         (branch, head, status, launches))
        self.assertIsNone(self.ledger(6)["active"])


# Task #97's classification, on the canonical reviewer contract (task_execution.typed_findings / review_routing).
PROFILE = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}
LOST_RUNTIME = ("ERROR: test_live (m.T)\nTraceback (most recent call last):\n  File \"m.py\", line 3, in test_live\n"
                "ConnectionRefusedError: [Errno 61] Connection refused\n\nRan 1 test in 0.1s\n\nFAILED (errors=1)\n")
MIXED_SUITE = ("ERROR: test_live (m.T)\nConnectionRefusedError: [Errno 61] Connection refused\n\n"
               "======================================================================\n"
               "FAIL: test_widget (m.T)\nAssertionError: 1 != 2\n\nRan 2 tests in 0.1s\n\nFAILED (failures=1, errors=1)\n")


def decision_escalated_run(row: dict) -> str:
    return te.decision_escalated(row)["run_id"]


def finding(kind: str, ident: str, **extra) -> dict:
    return {"kind": kind, "criterion": "AC1", "summary": f"{ident} needs attention", **extra}


def review(value: str, *findings) -> list[dict]:
    # The summary names the findings, as a reviewer's does: the same findings read the same, different ones differ.
    summary = f"{value}: " + "; ".join(f["summary"] for f in findings) if findings else f"{value} findings"
    body = {"verdict": value, "summary": summary, **({"findings": list(findings)} if findings else {})}
    return codex_events("Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(body))


CODE = finding("code", "widget-wrong")
EVIDENCE = finding("missing_evidence", "no-browser-run", check="tests/test_widget.py")
RUNTIME_FINDING = finding("missing_evidence", "stale-server")  # a reviewer-declared runtime problem is missing evidence
DECISION = finding("decision", "needs-new-scope")


class RetainedSourceProof(Simulated):
    def test_an_awaiting_gate_v2_plan_without_bindings_can_complete_with_its_receipts(self):
        self.configure({"execution": {"version": 1, "unattended": self.limits, "validation": PROFILE}})
        self.queued(5, release_required=False, acceptance_criteria=["The widget computes the result."])
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            doc = ls.load()
            doc["active"]["evidence_plan"]["proof_version"] = 2
            stored = copy.deepcopy(doc["validation_evidence"])
            ls.write(doc)
        self.assertTrue(self.board_obj().sync_completion(5))
        self.assertEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.ledger(5)["validation_evidence"], stored)

    def test_a_human_cannot_approve_a_v2_gate_when_its_approved_binding_was_dropped(self):
        self.queued(5, release_required=True, acceptance_criteria=["The widget computes the result."])
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        board = self.board_obj()
        request = board.request_approval(5, action="workflow_complete", summary="Review the result",
                                         actor="test", now=te._now(), via="test")["request"]
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            doc = ls.load()
            plan = doc["active"]["evidence_plan"]
            self.assertEqual(plan["checks"][0].pop("criterion_tests"), {"AC1": ["T.test_widget"]})
            plan["proof_version"] = 2
            ls.write(doc)
        review = board.card(5)["final_review"]
        self.assertFalse(review["can_offer"])
        self.assertFalse(review["verify_served"])
        self.assertIn("/api/tasks/5/return-for-corrections", review["next_action"])
        with self.assertRaisesRegex(te.store.StoreError, "required criterion-keyed proof"):
            board.decide(5, request_id=request["id"], action="workflow_complete", gate=request["gate_id"],
                         binding=request["binding_token"], decision="approve", actor="test", now=te._now(), via="test")
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")


class ClassifiedFixture(Simulated):
    """Production worker, graph and ledger; the provider and suites are simulated."""
    ceiling = 3

    def setUp(self) -> None:
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 240}}})
        self.lane_during_corrections: list[str] = []
        self.corrections_change_checkout = False

    def run_suite(self, spec: dict) -> dict:
        self.suite_runs.append(spec)
        output = self.suite_outputs.pop(0) if self.suite_outputs else PASS
        return {"exit_code": 1 if "FAILED" in output else 0, "output": output, "error": None}

    def scripted(self, *reviews, writer=()):
        reviews, writer = list(reviews), list(writer)

        def reply(n: int, spec: dict):
            if spec["role"] == "reviewer":
                return reviews.pop(0) if reviews else review("pass"), 0
            if spec["role"] == "correction":
                self.lane_during_corrections.append(self.lanes(5))
                if self.corrections_change_checkout:
                    self.tree = f"tree-after-{n}"
            return writer.pop(0) if writer else (claude_events(), 0)
        return reply

    def go(self, *reviews, writer=(), workflow_id="5-w1", task_id=5) -> tuple[str, list[dict]]:
        if not any(t == task_id for t, _, _ in self.launches):
            self.queued(task_id)
        index = max(i for i, launch in enumerate(self.launches) if launch[0] == task_id)
        invoke, calls = self.genuine(self.scripted(*reviews, writer=writer))
        _, workflow_id, token = self.launches[index]
        state = te.run_worker(self.board_obj(), task_id, workflow_id, token, runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[index])
        self.locks[index].close()
        return state, calls

    def active(self, task_id: int = 5) -> dict:
        ledger = self.ledger(task_id)
        return ledger["active"] or ledger["history"][-1]

    def kinds(self, task_id: int = 5) -> list[str]:
        return [event["kind"] for event in (self.active(task_id).get("recovery") or {}).get("events") or []]

    def completed_corrections(self) -> int:
        return sum(n["type"] == "correct" and n["state"] == "completed" for n in self.graph()["nodes"])

    def reviews(self) -> list[dict]:
        return [a for a in self.active()["attempts"] if a["role"] == "reviewer" and a["state"] == "recorded"]

    def resolve_decision(self) -> dict:
        """After an escalation: a plain Start leaves the hold and asks for a new execution approval; approving that
        request starts a new workflow, which records the question it resolved. Returns the approved request."""
        held = self.active()
        self.chain(exited=(5, held["workflow_id"]))
        launches = len(self.launches)
        body = self.generic_start()
        self.assertEqual(body["outcome"], "awaiting_approval", body)
        self.assertNotIn("resumed", {k for k, v in body.items() if v})
        self.assertEqual(len(self.launches), launches, body)
        request = body["approval_request"]
        self.assertEqual(request["execution_offer"]["resolves_decision"],  # named before anyone approves it
                         te.decision_binding("5-w1", te.decision_escalated(held)))
        again = self.generic_start(request_id="start-000000000002")  # a second plain Start is still held
        self.assertNotEqual(again.get("outcome"), "dispatched", again)
        self.assertEqual(len(self.launches), launches)
        decided = self.decide_approval(5, request)
        self.assertEqual(decided[0], 200, decided[1])
        self.assertEqual(len(self.launches), launches + 1, decided[1])
        self.assertEqual(self.launches[-1][:2], (5, "5-w2"))
        resolution = self.ledger()["active"]["decision_resolution"]
        self.assertEqual((resolution["workflow_id"], resolution["run_id"], resolution["approval_request_id"]),
                         ("5-w1", decision_escalated_run(held), request["id"]))
        old = next(row for row in self.ledger()["history"] if row["workflow_id"] == "5-w1")
        self.assertEqual(old["outcome"], "superseded")
        self.assertEqual(te.decision_escalated(old)["run_id"], resolution["run_id"])
        return request

    def generic_start(self, request_id: str = "start-000000000001") -> dict:
        """Back to To Do (when not already there), then a plain Start; returns its outcome."""
        if self.ticket(5)["board"]["stage"] != "Next":
            moved = self.call("PATCH", "/api/tasks/5", {"stage": "Next",
                                                        "expected_revision": self.ticket(5)["board"]["revision"]})
            self.assertEqual(moved[0], 200, moved[1])
        return self.start(request_id=request_id)[1]

    def assert_roles(self, calls: list[dict], *roles: str) -> None:
        self.assertEqual([c["role"] for c in calls], list(roles))
        runs = [c["run_id"] for c in calls]
        self.assertEqual(len(runs), len(set(runs)))  # no run launched twice


class ReviewerDecisionOwnership(ClassifiedFixture):
    def setUp(self):
        super().setUp()
        self.suite_outputs = [LOST_RUNTIME]
        overloaded = (claude_events("overloaded, try later", subtype="error_during_execution"), 1)
        self.go(review("fail", CODE, DECISION), writer=[overloaded, (claude_events(), 0)])

    def owner(self, foreign):
        ls = te.Ledger(self.workflow, 5)
        with ls.locked():
            doc = ls.load()
            doc["active"]["owner"] = {**(doc["active"].get("owner") or {}),
                                      "host": "foreign-owner" if foreign else __import__("socket").gethostname()}
            ls.write(doc)

    def test_uncertain_ownership_before_offer_preserves_the_stopped_claim(self):
        for foreign, supervisor in ((True, False), (False, True)):
            with self.subTest(foreign=foreign, supervisor=supervisor):
                self.owner(foreign)
                before = copy.deepcopy(self.ledger()["active"])
                with mock.patch.object(te, "runner_lives", return_value=supervisor):
                    result = self.generic_start(request_id=f"ownership-{foreign}-{supervisor}")
                self.assertFalse(result["dispatch"])
                self.assertNotIn("approval_request", result)
                self.assertIn("uncertain", result["message"])
                self.assertEqual(self.ledger()["active"], before)
                self.assertEqual(len(self.launches), 1)

    def blocked_approval(self, foreign):
        request = self.generic_start()["approval_request"]
        before = self.ledger()
        self.owner(foreign)
        active = copy.deepcopy(self.ledger()["active"])
        with mock.patch.object(te, "runner_lives", return_value=not foreign):
            status, response = self.decide_approval(5, request)
        self.assertEqual(status, 200, response)
        self.assertFalse(response["kickoff"]["dispatch"])
        self.assertEqual(response["kickoff"]["outcome"], "queued")
        queue = self.queue()
        places = [queue.get("current"), queue.get("paused"), *queue["entries"], *queue["parked"]]
        self.assertTrue(any(row and row["task_id"] == 5 for row in places), queue)
        self.assertEqual(self.ledger()["pending_intent"], before["pending_intent"])
        self.assertEqual(self.ledger()["active"], active)
        self.assertEqual(self.ledger()["history"], before["history"])
        self.assertEqual(len(self.launches), 1)
        self.owner(False)
        with mock.patch.object(te, "runner_lives", return_value=False):
            resumed = te.after_decision(self.board_obj(), self.httpd.execution_config(), 5,
                approval_request_id=request["id"], decision="approve", actor="test", now=te._now())
        self.assertTrue(resumed["dispatch"], resumed)
        self.assertEqual(resumed["workflow_id"], "5-w2")
        for name in ("validation_retries", "recovery_retries"):
            self.assertEqual(self.ledger()["active"]["recovery"][name], active["recovery"][name])

    def test_foreign_owner_arriving_after_offer_keeps_approved_intent_pending(self):
        self.blocked_approval(True)

    def test_supervisor_arriving_after_offer_keeps_approved_intent_pending(self):
        self.blocked_approval(False)


class Classified(ClassifiedFixture):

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

    def test_changed_conditions_after_diagnosis_continue_to_passing_review(self):
            self.corrections_change_checkout = True
            prefix = "The command_tee.py capture retains a complete log but loses the required diagnostic output: "
            first = finding("code", "conditions", summary=prefix + "Keep stdout during shutdown or stderr on cancellation")
            changed = {**first, "summary": prefix + "Keep stdout on cancellation or stderr during shutdown"}
            state, calls = self.go(review("fail", first), review("fail", first),
                                   review("fail", changed), review("pass"))
            self.assertEqual(state, "awaiting_gate")
            self.assertEqual(self.kinds(), [te.DIAGNOSIS])
            self.assertEqual(self.completed_corrections(), 3)
            self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "correction", "reviewer", "correction", "reviewer", "correction", "reviewer"])

    """What each failure spends."""

    def test_an_evidence_only_review_failure_spends_no_correction_and_leaves_validation_pending(self):
        state, calls = self.go(review("fail", EVIDENCE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual(self.completed_corrections(), 0)
        self.assertEqual(te.task_graph.node(self.graph(), "review-1")["outcome"], "pass")  # the code review
        self.assertEqual(self.reviews()[-1]["validation_pending"], [EVIDENCE])
        # No live check of the plan collects it, so it waits for a human, never for a code writer.
        self.assertEqual(task_evidence.live_due(self.active())["uncollectable"], [EVIDENCE])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.launched(5), ["5-w1"])

    def test_a_reviewer_declared_runtime_problem_takes_the_same_path(self):
        state, calls = self.go(review("fail", RUNTIME_FINDING))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual(self.completed_corrections(), 0)
        self.assertEqual(self.reviews()[-1]["validation_pending"], [RUNTIME_FINDING])

    def test_a_real_code_defect_spends_one_correction_and_no_retry(self):
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertEqual(self.completed_corrections(), 1)
        recovery = self.active()["recovery"]
        self.assertEqual((recovery["validation_retries"], recovery["recovery_retries"]), (0, 0))
        self.assertIn("Code findings to correct", calls[2]["prompt"])
        self.assertEqual(self.lane_during_corrections, ["In Progress"])

    def test_a_refused_connection_in_a_suite_is_retried_as_runtime_not_corrected(self):
        self.suite_outputs = [LOST_RUNTIME]
        state, calls = self.go()
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer")
        event = self.active()["recovery"]["events"][0]
        self.assertEqual((event["kind"], event["classification"]), ("validation_retry", "runtime_environment"))
        self.assertEqual(self.completed_corrections(), 0)

    def test_a_runtime_error_beside_an_assertion_failure_stays_a_code_defect(self):
        self.suite_outputs = [MIXED_SUITE]
        state, calls = self.go()
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "correction", "reviewer")  # no reviewer spent on what the suite showed
        self.assertEqual(self.active()["recovery"]["validation_retries"], 0)
        self.assertNotIn("validation_retry", self.kinds())
        self.assertEqual(self.completed_corrections(), 1)

    def test_a_runtime_error_that_never_clears_escalates_at_its_limit_with_no_correction(self):
        self.suite_outputs = [LOST_RUNTIME] * 3
        state, calls = self.go()
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer")
        self.assertEqual(self.kinds(), ["validation_retry"] * 2 + ["escalation"])
        self.assertEqual(self.active()["recovery"]["events"][-1]["classification"], "runtime_environment")
        self.assertEqual(self.completed_corrections(), 0)
        self.assertNotEqual(self.ticket(5)["status"], "DONE")

    def test_stale_runtime_identity_invalidates_reuse_of_a_pass(self):
        self.go()
        board, plan = self.board_obj(), self.active()["evidence_plan"]
        settings, known = self.active()["settings"], self.ledger()["validation_evidence"]
        again = dict(lock_fd=None, now=te._now())
        self.assertEqual(task_evidence.collect(board, 5, "5-w1", plan, settings, known, **again)["reused"],
                         ["tests/test_widget.py"])
        with mock.patch.object(task_evidence, "RUNTIME", lambda root, settings: "another-runtime"):
            collected = task_evidence.collect(board, 5, "5-w1", plan, settings, known, **again)
        self.assertEqual(collected["reused"], [])
        self.assertIn("runtime or configuration changed", collected["metrics"]["reasons"]["tests/test_widget.py"])

    def test_provider_capacity_is_retried_without_touching_the_correction_budget(self):
        overloaded = (claude_events("overloaded, try later", subtype="error_during_execution"), 1)
        state, calls = self.go(review("fail", CODE), writer=[(claude_events(), 0), overloaded])
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "correction", "reviewer")
        self.assertEqual(self.completed_corrections(), 1)
        recovery = self.active()["recovery"]
        self.assertEqual((recovery["validation_retries"], recovery["recovery_retries"]), (0, 1))
        self.assertEqual([e["classification"] for e in recovery["events"] if e["kind"] == "worker_retry"],
                         ["transient_provider"])

    def test_a_login_failure_is_not_retried(self):
        logged_out = (claude_events("Not logged in. Please run /login", subtype="error_during_execution"), 1)
        state, calls = self.go(writer=[logged_out])
        self.assertEqual(state, "failed")
        self.assert_roles(calls, "writer")
        recovery = self.active()["recovery"]
        self.assertEqual(recovery["recovery_retries"], 0)
        self.assertEqual((recovery["events"][0]["kind"], recovery["events"][0]["classification"]),
                         ("escalation", "scope_permission_decision"))

    def test_an_interrupted_worker_resumes_once_within_its_separate_limit(self):
        self.queued(5)
        self.assertEqual(len(self.lose_worker(5, 1)), 1)
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.lanes(5), "In Progress")
        invoke, calls = self.genuine()
        index = len(self.launches) - 1
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[index][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[index])
        self.locks[index].close()
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual(self.completed_corrections(), 0)
        recovery = self.active()["recovery"]
        self.assertEqual(recovery["recovery_retries"], 1)
        self.assertEqual((recovery["events"][0]["kind"], recovery["events"][0]["classification"]),
                         ("worker_retry", "transient_provider"))

    def test_mixed_findings_correct_the_code_and_name_the_evidence_as_not_the_writers(self):
        state, calls = self.go(review("fail", CODE, EVIDENCE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertEqual(self.completed_corrections(), 1)
        self.assertEqual(self.active()["recovery"]["validation_retries"], 0)
        self.assertIn("Code findings to correct", calls[2]["prompt"])
        self.assertIn("Missing evidence Harmony collects itself", calls[2]["prompt"])

    def test_a_scope_decision_stops_with_nothing_spent_and_only_a_new_approval_continues_the_work(self):
        state, calls = self.go(review("fail", CODE, DECISION))
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual(self.completed_corrections(), 0)
        self.assertIn("scope or permission decision", self.active()["reason"])
        self.assertIn("return the card to To Do", self.active()["reason"])
        self.assertEqual(self.kinds(), [te.DECISION_ESCALATION])
        event = self.active()["recovery"]["events"][0]
        self.assertEqual((event["classification"], event["run_id"]),
                         ("scope_permission_decision", self.reviews()[-1]["run_id"]))
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertFalse(te.task_graph.review_passed(self.graph()))
        self.resolve_decision()
        # The human decided: the work runs under the scope as it now stands, and the decision is not repeated.
        state, calls = self.go(review("pass"), workflow_id="5-w2")
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual(calls[-1]["role"], "reviewer")
        self.assertNotIn(te.DECISION_ESCALATION, self.kinds())

    def test_resolving_a_decision_does_not_refill_retries_already_spent_on_the_same_graph(self):
        overloaded = (claude_events("overloaded, try later", subtype="error_during_execution"), 1)
        self.suite_outputs = [LOST_RUNTIME]
        state, calls = self.go(review("fail", DECISION), writer=[overloaded, (claude_events(), 0)])
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer", "writer", "reviewer")
        spent = self.active()["recovery"]
        self.assertEqual((spent["validation_retries"], spent["recovery_retries"]), (1, 1))
        self.resolve_decision()  # the approval path (after_decision)
        claimed = self.ledger()["active"]
        self.assertEqual(claimed["graph_created_at"], self.graph()["created_at"])  # the same graph continues
        self.assertEqual({k: claimed["recovery"][k] for k in ("validation_retries", "recovery_retries",
                                                               "carried_from")},
                         {"validation_retries": 1, "recovery_retries": 1, "carried_from": "5-w1"})
        self.assertIsNone(te.decision_escalated(claimed))  # the answered question is not carried, only the counts
        old = next(row for row in self.ledger()["history"] if row["workflow_id"] == "5-w1")
        self.assertEqual(old["recovery"], spent)  # the history row is untouched
        self.assertEqual(te._limits(claimed), self.limits)  # the limits are not raised either
        # One of the two validation retries is already spent: a lost runtime is retried once more, not twice.
        self.suite_outputs, self.tree = [LOST_RUNTIME] * 3, "tree-after-decision"  # the earlier pass is stale
        self.assertEqual(self.go(workflow_id="5-w2")[0], "stopped")
        self.assertEqual([e["kind"] for e in self.active()["recovery"]["events"]], ["validation_retry", "escalation"])
        self.assertEqual(self.active()["recovery"]["validation_retries"], 2)

    def test_a_granted_start_that_replaces_a_stopped_workflow_keeps_its_spent_retries(self):
        self.suite_outputs = [LOST_RUNTIME] * 3
        self.assertEqual(self.go()[0], "stopped")  # validation retries used up: 2 of 2
        self.assertEqual(self.active()["recovery"]["validation_retries"], 2)
        # Changed settings: the stopped workflow's consent no longer covers the work, so Start replaces it.
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 200}}})
        body = self.generic_start()
        self.assertEqual(body["outcome"], "dispatched", body)
        self.assertEqual(body["authorization"], "authorized_grant", body)
        claimed = self.ledger()["active"]
        self.assertEqual(claimed["workflow_id"], "5-w2")
        self.assertEqual(claimed["graph_created_at"], self.graph()["created_at"])
        self.assertEqual((claimed["recovery"]["validation_retries"], claimed["recovery"]["recovery_retries"],
                          claimed["recovery"]["carried_from"]), (2, 0, "5-w1"))
        self.assertEqual(next(r for r in self.ledger()["history"] if r["workflow_id"] == "5-w1")["outcome"],
                         "superseded")

    def test_a_decision_with_no_code_finding_still_escalates_before_any_correction(self):
        state, calls = self.go(review("fail", DECISION))
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual((self.kinds(), self.completed_corrections()), ([te.DECISION_ESCALATION], 0))

    def test_an_unchanged_finding_on_an_unchanged_checkout_stops_as_no_progress(self):
        same = review("fail", CODE)
        state, calls = self.go(same, same)
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertNotIn("Targeted diagnosis", calls[2]["prompt"])
        self.assertEqual(self.completed_corrections(), 1)  # the rest of the budget is not spent on a repeat
        self.assertEqual(self.kinds(), [te.NO_PROGRESS])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REPEAT_BLOCKED)

    def test_an_unchanged_finding_after_a_changed_checkout_gets_one_targeted_diagnosis_and_keeps_its_budget(self):
        self.corrections_change_checkout = True
        same = review("fail", CODE)
        state, calls = self.go(same, same, review("pass"))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer", "correction", "reviewer")
        self.assertNotIn("Targeted diagnosis", calls[2]["prompt"])
        self.assertIn("Targeted diagnosis", calls[4]["prompt"])
        self.assertIn("widget-wrong needs attention", calls[4]["prompt"])
        self.assertEqual(self.completed_corrections(), 2)
        self.assertEqual(self.kinds(), [te.DIAGNOSIS])

    def test_a_restated_finding_on_an_unchanged_checkout_is_the_same_finding(self):
        # Task 113: rewording a finding is not new evidence; the unchanged checkout stops as no progress.
        restated = review("fail", {**CODE, "summary": "Widget-wrong still needs attention."})
        state, calls = self.go(review("fail", CODE), restated)
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertEqual(self.kinds(), [te.NO_PROGRESS])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REPEAT_BLOCKED)

    def test_a_finding_the_diagnosed_correction_left_unchanged_stops_with_it_as_the_blocker(self):
        # Task 113: one targeted diagnosis per finding; changing the checkout again without changing the finding
        # surfaces it instead of recycling correction and review to the ceiling.
        self.corrections_change_checkout = True
        same = review("fail", CODE)
        again = review("fail", {**CODE, "summary": "widget-wrong needs attention again"})
        state, calls = self.go(same, same, again, review("pass"))
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer", "correction", "reviewer")
        self.assertEqual(self.completed_corrections(), 2)  # the ceiling's third round is not spent on it
        self.assertNotIn("Failed approaches", calls[2]["prompt"])
        self.assertIn("Targeted diagnosis", calls[4]["prompt"])
        self.assertIn("This is the finding's one diagnosis", calls[4]["prompt"])
        # The diagnosed correction is told which approach already failed, from the recorded reviews themselves.
        self.assertIn("Failed approaches (findings a correction of this cycle did not resolve; do not repeat that "
                      f"approach: change it, or name the decision or access the finding needs):\n- AC1: "
                      f"{CODE['summary']} (recorded by review-1; the correction after it did not resolve it; still "
                      "reported by review-2, ", calls[4]["prompt"])
        self.assertEqual(self.kinds(), [te.DIAGNOSIS, te.NO_PROGRESS])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REPEAT_BLOCKED)
        stop = self.active()["recovery"]["events"][-1]["reason"]
        self.assertIn("review-3 still reports the finding Harmony diagnosed at review-2", stop)
        self.assertIn("a changed approach, a scope revision, or the decision or access", stop)

    def test_a_different_finding_after_a_correction_is_neither_a_repeat_nor_a_diagnosis(self):
        self.corrections_change_checkout = True
        state, calls = self.go(review("fail", CODE), review("fail", finding("code", "other")))
        self.assertEqual(state, "awaiting_gate")
        self.assertNotIn("Targeted diagnosis", calls[4]["prompt"])
        self.assertEqual(self.kinds(), [])

    def test_changing_defects_continue_within_the_budget_past_the_graphs_rounds(self):
        # Task 110: progress past the laid-out rounds is follow-through under the same approval, never a new ask.
        self.corrections_change_checkout = True
        reviews = [review("fail", finding("code", f"defect-{i}")) for i in range(4)]
        exhausted = []
        real = te.follow_through_graph
        with mock.patch.object(te, "follow_through_graph", lambda old, **kw: exhausted.append(old) or real(old, **kw)):
            state, calls = self.go(*reviews)
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", *["reviewer", "correction"] * 4, "reviewer")  # no writer or review rerun
        self.assertEqual(self.kinds(), [te.FOLLOW_THROUGH])
        self.assertEqual(self.launched(5), ["5-w1"])  # one workflow under one consent covered all of it
        archived = json.loads((self.workflow / "executions/5/5-w1.follow-1.graph.json").read_text())
        self.assertEqual(archived, exhausted[0])  # the exhausted graph, preserved byte for byte
        self.assertEqual(archived["config"]["correction_ceiling"], 3)
        self.assertIsNotNone(te.task_graph.ceiling_exhausted(archived))
        graph = self.graph()
        self.assertEqual(te.task_graph.node(graph, "implement")["run_ids"],
                         te.task_graph.node(archived, "correct-3")["run_ids"])
        self.assertEqual(te.task_graph.node(graph, "review-1")["run_ids"],
                         te.task_graph.node(archived, "review-4")["run_ids"])
        self.assertTrue(te.task_graph.review_passed(graph))
        self.assertEqual(self.active()["budget_graphs"], [archived["created_at"]])
        event = self.active()["recovery"]["events"][0]
        self.assertEqual((event["node"], event["corrections"], event["archive"]),
                         ("review-4", 3, os.path.relpath(self.workflow / "executions/5/5-w1.follow-1.graph.json",
                                                         self.board_obj().project_root)))
        self.assertIn("defect-3 needs attention", calls[-2]["prompt"])  # the correction answers the failed review
        self.assertNotEqual(self.ticket(5)["status"], "DONE")  # final acceptance stays a human's

    def test_without_a_budget_changing_defects_still_stop_at_the_ceiling(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 2, "unattended": self.limits,
                                      "validation": PROFILE}})
        reviews = [review("fail", finding("code", f"defect-{i}")) for i in range(3)]
        state, calls = self.go(*reviews)
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", *["reviewer", "correction"] * 2, "reviewer")
        self.assertEqual(self.completed_corrections(), 2)
        self.assertEqual(self.lanes(5), "Blocked")
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REVIEW_BLOCKED)
        self.assertNotIn(te.FOLLOW_THROUGH, self.kinds())
        self.assertFalse(te.task_graph.review_passed(self.graph()))
        self.assertEqual(self.result(5)["recovery"]["correction_rounds"], 2)
        self.assertEqual(self.result(5)["recovery"]["correction_ceiling"], 2)

    def test_an_independent_queued_task_advances_after_one_is_blocked_on_its_decision(self):
        self.queued(5, 6)
        self.assertEqual(self.go(review("fail", DECISION))[0], "stopped")
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.go(task_id=6)[0], "awaiting_gate")

    def test_the_budget_stops_the_next_start_and_says_so(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 15}}})
        spent = lambda records: {"minutes": 10 * len(records), "usd": 0.0, "runs_without_time": 0,
                                 "runs_without_cost": len(records)}
        with mock.patch.object(te.task_recovery, "usage", spent):
            state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual(self.kinds()[-1], "escalation")
        self.assertIn("approved budget is used up: 20 of 15", self.active()["reason"])

    def test_a_spend_only_budget_stops_at_a_run_that_reports_no_cost(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_usd": 40}}})
        spent = lambda records: {"minutes": 1, "usd": 0.0, "runs_without_time": 0, "runs_without_cost": len(records)}
        # A new offer of this is refused (below); this is one approved before that refusal, already running.
        with mock.patch.object(te, "offer_problems", lambda settings, graph, **_: []), \
                mock.patch.object(te.task_recovery, "usage", spent):
            state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer")  # the next start, not a later one
        self.assertEqual(self.kinds()[-1], "escalation")
        self.assertIn("approved budget cannot be checked: 1 run(s) report no cost", self.active()["reason"])
        self.assertEqual(self.completed_corrections(), 0)
        self.assertNotEqual(self.ticket(5)["status"], "DONE")

    def test_a_new_workflow_on_the_same_graph_does_not_start_the_budget_afresh(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 15}}})
        spent = lambda records: {"minutes": 10 * len(records), "usd": 0.0, "runs_without_time": 0,
                                 "runs_without_cost": len(records)}
        graph = self.graph_store().create("5", correction_ceiling=3, investigators=0, release=True)
        self.queued(5)
        path = self.workflow / "executions/5.json"
        ledger = json.loads(path.read_text())
        self.assertEqual(ledger["active"]["graph_created_at"], graph["created_at"])
        run = {"run_id": "5-w0-implement-0", "provider": "claude", "state": "recorded"}
        ledger["history"] = [{"workflow_id": "5-w0", "graph_created_at": graph["created_at"], "attempts": [run, run]},
                             {"workflow_id": "5-old", "graph_created_at": "another graph", "attempts": [run] * 9}]
        path.write_text(json.dumps(ledger))
        with mock.patch.object(te.task_recovery, "usage", spent):
            state, calls = self.go()
        self.assertEqual(state, "stopped")
        self.assertEqual(calls, [])  # the two runs on this graph count, so nothing further starts
        self.assertEqual(self.active()["recovery"]["usage"]["minutes"], 20)
        self.assertIn("approved budget is used up", self.active()["reason"])

    def test_a_finished_workflow_keeps_the_graph_its_runs_count_against(self):
        ledger = {"active": {"workflow_id": "5-w1", "graph_created_at": "g", "attempts": []}}
        te._finish(ledger, "superseded", "replaced", "t")
        self.assertEqual(ledger["history"][-1]["graph_created_at"], "g")

    def test_a_real_three_round_offer_runs_with_its_budget_accounted(self):
        self.configure({"execution": {"version": 1, "unattended": self.limits, "validation": PROFILE,
                                      "budget": {"max_minutes": 240}}})
        self.assertEqual(self.go()[0], "awaiting_gate")
        self.assertEqual(self.graph()["config"]["correction_ceiling"], 3)
        self.assertIn("usage", self.active()["recovery"])
        self.assertEqual(self.ledger()["active"]["default_ceiling"], 3)

    def test_a_default_offer_without_a_budget_lays_out_two_rounds(self):
        self.configure({"execution": {"version": 1, "unattended": self.limits, "validation": PROFILE}})
        self.assertEqual(self.go()[0], "awaiting_gate")
        self.assertEqual(self.graph()["config"]["correction_ceiling"], 2)
        self.assertEqual(self.ledger()["active"]["default_ceiling"], 2)
        self.assertNotIn("usage", self.active().get("recovery") or {})

    def test_a_standing_approval_of_three_rounds_with_no_budget_still_dispatches_once(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": PROFILE}})
        self.write(todo_ticket(granted=False))
        with mock.patch.object(te, "offer_problems", lambda settings, graph, **_: []):  # requested before the rule
            request = self.start()[1]["approval_request"]
        readiness = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
        self.assertIn("approved time or spend budget", next(c["detail"] for c in readiness["checks"]
                                                            if c["id"] == "graph"))  # not approved yet
        result = self.decide_approval(5, request)[1]
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        self.assertEqual(self.ledger()["active"]["settings"]["correction_ceiling"], 3)
        self.assertNotIn("budget", self.ledger()["active"]["settings"])

    def test_three_rounds_with_no_budget_are_refused_and_nothing_is_launched(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 3, "unattended": self.limits,
                                      "validation": PROFILE}})
        self.write(todo_ticket())
        body = self.start()[1]
        self.assertEqual(body["outcome"], "missing_config", body)
        self.assertIn("approved time or spend budget", body["message"])
        self.assertEqual(self.launches, [])
        self.assertIsNone(self.ledger()["active"])


class ClassifiedContinuation(ClassifiedFixture):
    ceiling = 1

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "evidence.txt").write_text("remaining findings")
        self.modules = self.repo / "node_modules"
        (self.modules / "jsdom").mkdir(parents=True)
        (self.modules / "jsdom/package.json").write_text("{}")

    def test_an_approved_continuation_takes_evidence_findings_without_a_correction(self):
        # Without a budget the ceiling ends the workflow (with one, progress follows through: BudgetedFollowThrough).
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": PROFILE}})
        self.corrections_change_checkout = True
        self.assertEqual(self.go(review("fail", finding("code", "one")),
                                 review("fail", finding("code", "two")))[0], "review_failed")
        self.chain()
        old_graph = (self.workflow / "graphs/5.json").read_bytes()
        history = copy.deepcopy(self.ledger()["history"])
        status, offered = self.call("POST", "/api/tasks/5/continuation", dict(
            request_id="continue-00000001", expected_revision=self.ticket(5)["board"]["revision"],
            remaining_scope="Finish the remaining finding", evidence=["evidence.txt"],
            validation={**PROFILE, "jsdom_path": str(self.modules)}))
        self.assertEqual(status, 200, offered)
        self.assertEqual(offered["settings"]["correction_ceiling"], 1)
        result = self.decide_approval(5, offered["approval_request"])[1]
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        state, calls = self.go(review("fail", EVIDENCE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual(old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(history, self.ledger()["history"])
        self.assertEqual(self.graph()["config"]["correction_ceiling"], 1)
        self.assertEqual(self.completed_corrections(), 0)
        self.assertEqual(self.reviews()[-1]["validation_pending"], [EVIDENCE])

    def test_an_approved_continuation_keeps_counting_the_budget_already_used(self):
        self.corrections_change_checkout = True
        same = review("fail", CODE)  # the correction changed the checkout, not the finding: no progress to follow
        self.assertEqual(self.go(same, same)[0], "review_failed")
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REVIEW_BLOCKED)
        self.assertIn("Not continued within the approved budget: the last correction left the failure unchanged",
                      self.active()["reason"])
        self.chain()
        spent = self.graph()["created_at"]
        status, offered = self.call("POST", "/api/tasks/5/continuation", dict(
            request_id="continue-00000002", expected_revision=self.ticket(5)["board"]["revision"],
            remaining_scope="Finish the remaining finding", evidence=["evidence.txt"],
            validation={**PROFILE, "jsdom_path": str(self.modules)}))
        self.assertEqual(status, 200, offered)
        self.assertEqual(self.decide_approval(5, offered["approval_request"])[1]["kickoff"]["outcome"], "dispatched")
        self.assertEqual(self.ledger()["active"]["budget_graphs"], [spent])
        # 5-w1's four runs already used 4 x 70 of the 240 approved minutes: the continuation starts nothing.
        used = lambda records: {"minutes": 70 * len(records), "usd": 0.0, "runs_without_time": 0,
                                "runs_without_cost": len(records)}
        with mock.patch.object(te.task_recovery, "usage", used):
            state, calls = self.go()
        self.assertEqual((state, calls), ("stopped", []))
        self.assertIn("approved budget is used up: 280 of 240", self.active()["reason"])
        self.assertEqual(self.kinds()[-1], "escalation")


class BudgetedFollowThrough(ClassifiedFixture):
    """Task 110: one approval with a budget covers the corrections the work needs, across graphs and restarts."""
    ceiling = 0  # Task 109's continuations: approved with no correction round, each failed review was a new ask

    def test_a_zero_correction_workflow_corrects_within_its_budget_instead_of_asking_again(self):
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")  # the writer is not run again
        self.assertEqual(self.kinds(), [te.FOLLOW_THROUGH])
        self.assertEqual(self.launched(5), ["5-w1"])  # no new workflow, so no new approval
        self.assertIn("Code findings to correct", calls[2]["prompt"])
        self.assertIn(CODE["summary"], calls[2]["prompt"])
        # The unchanged checkout's passing evidence is reused, not collected again for the second review.
        self.assertEqual(len(self.suite_runs), 1)
        runs = self.ledger()["validation_runs"]
        self.assertEqual([r["node"] for r in runs], ["review-1", "review-2"])
        self.assertEqual(runs[-1]["reused"], ["tests/test_widget.py"])
        self.assertIsNone(self.ticket(5).get("blocker"))

    def test_a_follow_through_graph_restarts_under_its_unchanged_zero_correction_approval(self):
        self.go(review("fail", CODE))
        graph, row = self.graph(), self.active()
        self.assertEqual((graph["config"]["correction_ceiling"], row["settings"]["correction_ceiling"]), (1, 0))
        ceiling = "correction(s) but the effective correction ceiling"
        self.assertFalse([p for p in te.graph_problems(graph, row["settings"], row) if ceiling in p])
        self.assertFalse([p for p in te.dispatch_graph_problems(self.board_obj(), 5, row["settings"]) if ceiling in p])
        self.assertTrue([p for p in te.graph_problems(graph, row["settings"]) if ceiling in p])  # no follow-through
        other = {**row["settings"], "correction_ceiling": 2}  # nor another approval's ceiling
        self.assertTrue([p for p in te.graph_problems(graph, other, row) if ceiling in p])
        restarted = {"graph_created_at": graph["created_at"]}
        te.carry_usage(restarted, row)  # a restart on the follow-through graph keeps recognising it
        self.assertEqual(restarted["follow_through"], row["follow_through"])
        self.assertFalse([p for p in te.graph_problems(graph, row["settings"], {**restarted, "attempts": []})
                          if ceiling in p])

    def test_a_budget_without_unattended_limits_still_follows_through(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 0, "budget": {"max_minutes": 240}}})
        state, calls = self.go(review("fail", CODE))
        self.assertNotIn("unattended", self.active()["settings"])
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertEqual(self.kinds(), [te.FOLLOW_THROUGH])
        self.assertIsNone(self.ticket(5).get("blocker"))

    def test_the_budget_is_cumulative_across_follow_through_and_stops_with_a_decision(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 35}}})
        self.corrections_change_checkout = True
        used = lambda records: {"minutes": 10 * len(records), "usd": 0.0, "runs_without_time": 0,
                                "runs_without_cost": len(records)}
        with mock.patch.object(te.task_recovery, "usage", used):
            state, calls = self.go(review("fail", CODE), review("fail", finding("code", "other")))
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertEqual(self.kinds(), [te.FOLLOW_THROUGH, "escalation"])
        event = self.active()["recovery"]["events"][-1]
        self.assertEqual(event["classification"], "budget")
        self.assertIn("correct-1 was not started: the approved budget is used up: 40 of 35", self.active()["reason"])
        self.assertIn("approve a new budget", self.active()["reason"])
        self.assertEqual(self.active()["recovery"]["usage"]["minutes"], 40)  # every run, on both graphs
        self.assertNotEqual(self.ticket(5)["status"], "DONE")

    def test_a_failure_the_follow_through_left_unchanged_stops_for_a_decision(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 240}}})
        same = review("fail", CODE)
        state, calls = self.go(review("fail", finding("code", "first")), same, same)
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer", "correction", "reviewer")
        self.assertEqual(self.kinds(), [te.FOLLOW_THROUGH])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REVIEW_BLOCKED)
        self.assertIn("the last correction left the failure unchanged", self.active()["reason"])

    def test_a_restart_on_the_same_graph_keeps_counting_the_followed_graphs(self):
        claimed = {"graph_created_at": "g2"}
        te.carry_usage(claimed, {"graph_created_at": "g2", "budget_graphs": ["g1"]})
        self.assertEqual(claimed["budget_graphs"], ["g1"])
        te.carry_usage(claimed, {"graph_created_at": "g1"})  # a continuation onto a new graph
        self.assertEqual(claimed["budget_graphs"], ["g1"])
        fresh = {"graph_created_at": "g3"}
        te.carry_usage(fresh, None)  # an ordinary new cycle carries nothing
        self.assertNotIn("budget_graphs", fresh)
        ledger = {"active": {"workflow_id": "5-w1", "graph_created_at": "g2", "budget_graphs": ["g1"], "attempts": []}}
        te._finish(ledger, "stopped", "restart", "t")
        self.assertEqual(ledger["history"][-1]["budget_graphs"], ["g1"])

    def test_the_measurement_summarises_calls_checks_tokens_time_and_kept_coverage(self):
        self.corrections_change_checkout = True
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        measured = te.execution_measurement(self.workflow, self.runs, 5)
        self.assertEqual(measured["calls"], {"writer": 1, "reviewer": 2, "correction": 1})
        self.assertEqual(measured["redundant"], {"writer": 0, "reviews_of_judged_checkout": 0})
        self.assertEqual(measured["not_spent"]["follow_throughs"], 1)
        checks = measured["checks"]
        self.assertEqual((checks["collections"], checks["executed"] + checks["reused"], checks["repeated"]),
                         (2, 2, 0))
        self.assertEqual(checks["executed"], len(self.suite_runs))
        self.assertGreater(measured["tokens"]["prompt_estimate"], 0)
        inputs = [context_budget.recorded_input_tokens(json.loads((self.runs / f"{c['run_id']}.json").read_text()))
                  for c in calls]  # the providers' own input, as each record reports it
        self.assertEqual((measured["tokens"]["input"], measured["tokens"]["runs_without_input"]),
                         (sum(i for i in inputs if i is not None), sum(i is None for i in inputs)))
        self.assertIn("minutes", measured["elapsed"])
        self.assertGreaterEqual(measured["elapsed"]["validation_s"], 0)
        self.assertEqual(measured["coverage"], {"checks_selected": 1, "checks_with_result": 1,
                                                "independent_reviews": 2, "preserved": True})


# A reviewer's code claim that executable evidence settles: the planned suite passed on the checkout it judged.
FALSE_CLAIM = {"kind": "code", "criterion": "AC1", "summary": "tests/test_widget.py fails on this change"}
# Task 88's last failed review, verbatim (.workflow/executions/88/88-w1-review-3-afe96c44.review.json): every one of
# its three failed reviews named missing desktop/narrow browser evidence, and each was spent as a code correction.
REVIEW_88 = "P2: Criterion 11 remains unmet; rendered desktop/narrow queue browser checks are missing."


class ReviewerClaims(ClassifiedFixture):
    """Task 110: objectively testable reviewer claims are verified against current evidence before a correction."""

    def review_doc(self) -> dict:
        return json.loads((self.workflow / f"executions/5/{self.reviews()[-1]['run_id']}.review.json").read_text())

    def test_a_claim_that_a_passing_check_fails_is_refuted_without_spending_a_correction(self):
        state, calls = self.go(review("fail", FALSE_CLAIM))
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", "reviewer")  # no correction, and the review is not run again
        self.assertEqual(self.kinds(), [te.CLAIM_REFUTED])
        self.assertEqual(self.completed_corrections(), 0)
        self.assertEqual(len(self.suite_runs), 1)  # settled from the recorded run, nothing reran
        doc = self.review_doc()
        self.assertEqual((doc["verdict"], doc["code_review"]), ("fail", "fail"))  # the independent verdict stands
        self.assertEqual([(c["finding"], c["verdict"], c["checks"]) for c in doc["claims"]],
                         [(0, "refuted", ["tests/test_widget.py"])])
        self.assertEqual(doc["claims"][0]["logs"], [self.ledger()["validation_evidence"]["tests/test_widget.py"]["log"]])
        self.assertIn("tests/test_widget.py", self.active()["reason"])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REFUTED_BLOCKED)  # a human decides, then continues
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        measured = te.execution_measurement(self.workflow, self.runs, 5)
        self.assertEqual((measured["calls"]["correction"], measured["not_spent"]["refuted_claims"],
                          measured["not_spent"]["refuted_stops"], measured["coverage"]["preserved"]), (0, 1, 1, True))

    def test_a_refuted_claim_beside_a_real_finding_reaches_the_correction_as_contradicted(self):
        state, calls = self.go(review("fail", FALSE_CLAIM, CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        to_correct, contradicted = calls[2]["prompt"].split("Code findings to correct:")[1].split(
            "Reviewer claims Harmony's current passing evidence contradicts")
        self.assertIn(CODE["summary"], to_correct)
        self.assertNotIn(FALSE_CLAIM["summary"], to_correct)
        self.assertIn(FALSE_CLAIM["summary"], contradicted)
        self.assertIn("passed on the reviewed checkout", contradicted)
        self.assertEqual(self.kinds(), [])

    def test_only_a_current_pass_on_the_judged_checkout_and_runtime_refutes_a_claim(self):
        plan = {"checks": [{"id": "tests/test_widget.py", "command": "python3 -m unittest widget", "sha": "s"}]}
        passed = {"id": "tests/test_widget.py", "state": "passed", "why": "OK", "check_sha": "s", "fingerprint": "tree-1",
                  "runtime": "r", "log": "widget.log"}

        def verdicts(record, fingerprint, finding=FALSE_CLAIM, **kw):
            known = {"tests/test_widget.py": record} if record else {}
            return [c["verdict"] for c in task_evidence.verify_claims([finding], plan, known, fingerprint, **kw)]
        self.assertEqual(verdicts(passed, "tree-1", runtime="r"), ["refuted"])
        self.assertEqual(verdicts(passed, "tree-2", runtime="r"), [])  # changed code: an earlier pass proves nothing
        self.assertEqual(verdicts(passed, "tree-1", runtime="other"), [])  # nor a pass on another runtime
        self.assertEqual(verdicts(passed, None), [])
        self.assertEqual(verdicts({**passed, "state": "failed"}, "tree-1", runtime="r"), ["confirmed"])
        environment = {**passed, "state": "missing", "failure_class": task_recovery.RUNTIME,
                       "why": task_evidence.RUNTIME_PREFIX + "Chrome could not start"}
        self.assertEqual(verdicts(environment, "tree-1", runtime="r"), [])  # an environment problem settles nothing
        behaviour = {**FALSE_CLAIM, "summary": "tests/test_widget.py fails because inspect.js drops the task"}
        self.assertEqual(verdicts(passed, "tree-1", behaviour, runtime="r"), [])  # a pass never disproves a defect
        self.assertEqual(verdicts(passed, "tree-1", {**FALSE_CLAIM, "summary": "the widget fails to cover refresh"},
                                  runtime="r"), [])  # names no check
        gap = {"kind": "code", "criterion": "AC11", "summary": REVIEW_88}
        self.assertEqual(verdicts(None, "tree-1", gap, served=True), ["evidence"])
        self.assertEqual(verdicts(None, "tree-1", gap), [])  # nothing Harmony collects renders it: it stays code
        overflow = {**gap, "summary": "the narrow layout overflows its panel; rendered checks are missing"}
        self.assertEqual(verdicts(None, "tree-1", overflow, served=True), [])
        live_gap = {**gap, "summary": "AC2 unmet: live verification on the actual Companion is missing"}
        self.assertEqual(verdicts(None, "tree-1", live_gap, served=False), [])
        self.assertEqual([c["verdict"] for c in task_evidence.verify_claims(
            [live_gap], {**plan, "live_checks": [{"id": "x::Live"}]}, {}, "tree-1")], ["evidence"])

    def test_only_a_whole_finding_is_settled_as_evidence_or_refuted(self):
        plan = {"checks": [{"id": "tests/test_widget.py", "command": "python3 -m unittest widget", "sha": "s"}]}
        passed = {"id": "tests/test_widget.py", "state": "passed", "why": "OK", "check_sha": "s", "fingerprint": "tree-1",
                  "runtime": "r", "log": "widget.log"}

        def verdicts(summary: str, **kw) -> list[str]:
            finding = {"kind": "code", "criterion": "AC1", "summary": summary}
            return [c["verdict"] for c in task_evidence.verify_claims(
                [finding], plan, {"tests/test_widget.py": passed}, "tree-1", runtime="r", **kw)]
        # A concrete layout defect beside missing screenshots is still a code finding: its review never passes.
        self.assertEqual(verdicts("At narrow width the Start button sits below the fold; narrow screenshots are "
                                  "missing", served=True), [])
        self.assertEqual(verdicts("the header text is truncated and desktop screenshots are missing", served=True), [])
        self.assertEqual(verdicts("desktop and narrow screenshots are missing", served=True), ["evidence"])
        verdict = te.review_routing({"verdict": "fail", "findings": [
            {"kind": "code", "criterion": "AC1", "summary": "the Start button sits below the fold; narrow screenshots "
                                                           "are missing"}]}, validation=True, claims=[])
        self.assertEqual(verdict[0], "fail")
        # A named suite's pass refutes only the claim that it fails, never a behaviour it is not shown to cover.
        self.assertEqual(verdicts("tests/test_widget.py fails: refresh no longer reloads the queue"), [])
        self.assertEqual(verdicts("test_widget.py fails for refresh"), [])
        self.assertEqual(verdicts("P1: AC1 unmet; tests/test_widget.py is failing"), ["refuted"])

    def test_a_behaviour_inside_the_gap_clause_itself_stays_a_code_finding(self):
        plan = {"checks": [{"id": "tests/test_widget.py", "command": "python3 -m unittest widget", "sha": "s"}]}

        def settled(summary: str, plan: dict = plan, **kw) -> tuple[list[str], str]:
            finding = {"kind": "code", "criterion": "AC1", "summary": summary}
            claims = task_evidence.verify_claims([finding], plan, {}, "tree-1", **kw)
            return ([c["verdict"] for c in claims],
                    te.review_routing({"verdict": "fail", "findings": [finding]}, validation=True, claims=claims)[0])
        # 110-w1 review-3's reproducers first: an asserted behaviour is never read as an evidence gap, before or after
        # the gap phrase, with or without punctuation between them.
        for summary in ("The narrow layout places Start below the fold with missing screenshot evidence.",
                        "The narrow page sends users to another task with missing screenshot evidence.",
                        "Missing screenshot evidence: the narrow layout places Start below the fold.",
                        "missing screenshot evidence for the layout that places Start below the fold",
                        "narrow screenshots are missing because the page sends users to another task",
                        "narrow screenshots are missing, the page sends users to another task",
                        "the page sends users to another task. Narrow screenshots are missing.",
                        "At narrow width the Start button sits below the fold; narrow screenshots are missing"):
            with self.subTest(summary):
                self.assertFalse(task_evidence._only_evidence_gap(summary))
                self.assertEqual(settled(summary, served=True), ([], "fail"))  # the code finding stands
        for summary in (REVIEW_88, "desktop and narrow screenshots are missing", "missing screenshot evidence",
                        "AC1 unmet: narrow screenshots are still missing."):
            with self.subTest(summary):
                self.assertEqual(settled(summary, served=True), (["evidence"], "pass"))  # validation pending
        live = "AC2 unmet: live verification on the actual Companion is missing"
        self.assertEqual(settled(live, {**plan, "live_checks": [{"id": "x::Live"}]}), (["evidence"], "pass"))
        self.assertEqual(settled(live), ([], "fail"))  # no live check of the plan collects it

    def test_crash_reconciliation_verifies_the_reviews_claims_like_the_worker(self):
        self.queued(5)
        invoke, _ = self.genuine(self.scripted(review("fail", FALSE_CLAIM)))
        real = te._apply_result

        def dies_applying_the_review(board, gstore, key, attempt, *args, **kwargs):
            if attempt["role"] == "reviewer":
                raise Died()
            return real(board, gstore, key, attempt, *args, **kwargs)
        with mock.patch.object(te, "_apply_result", dies_applying_the_review), self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        self.assertEqual(self.ledger()["active"]["attempts"][-1]["state"], "invoking")
        self.assertTrue(te.reconcile(self.board_obj(), 5, self.runs))
        doc = self.review_doc()
        self.assertEqual([(c["finding"], c["verdict"]) for c in doc["claims"]], [(0, "refuted")])
        self.assertEqual(self.completed_corrections(), 0)
        self.assertTrue(te.refuted_review(te.review_from_evidence(doc, "ref")))  # no correction is spent on it


class BudgetOnlyEvidence(ClassifiedFixture):
    """Task 110: an approved budget alone has Harmony collect, reuse and verify evidence before a correction is spent,
    as explicit zero-retry unattended limits do (ZeroRetryEvidence), and grants no retry of its own."""
    ceiling = 0
    unattended = None  # the approval names a budget only

    def setUp(self) -> None:
        super().setUp()
        execution = {"version": 1, "correction_ceiling": self.ceiling, "validation": PROFILE,
                     "budget": {"max_minutes": 240}}
        self.configure({"execution": {**execution, **({"unattended": self.unattended} if self.unattended else {})}})

    def review_doc(self) -> dict:
        return json.loads((self.workflow / f"executions/5/{self.reviews()[-1]['run_id']}.review.json").read_text())

    def test_the_approval_settings_are_kept_as_approved(self):
        state, calls = self.go()
        self.assertEqual(state, "awaiting_gate")
        settings = self.active()["settings"]
        self.assertEqual(settings.get("unattended"), self.unattended)  # nothing is synthesized
        self.assertEqual(te._limits(self.active()), self.unattended)
        self.assertTrue(te.evidence_enabled(self.active()))
        self.assertIn("The coordinator owns the canonical validation pass", calls[0]["prompt"])
        self.assertEqual([r["node"] for r in self.ledger()["validation_runs"]], ["review-1"])

    def test_a_missing_evidence_review_is_pending_validation_not_a_correction(self):
        state, calls = self.go(review("fail", EVIDENCE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer")
        self.assertEqual(self.completed_corrections(), 0)
        self.assertEqual(self.reviews()[-1]["validation_pending"], [EVIDENCE])
        self.assertNotIn(te.FOLLOW_THROUGH, self.kinds())

    def test_a_false_failing_check_claim_is_refuted_and_spends_no_correction(self):
        state, calls = self.go(review("fail", FALSE_CLAIM))
        self.assertEqual(state, "review_failed")
        self.assert_roles(calls, "writer", "reviewer")
        doc = self.review_doc()
        self.assertEqual((doc["verdict"], doc["code_review"]), ("fail", "fail"))  # the independent verdict stands
        self.assertEqual([(c["finding"], c["verdict"]) for c in doc["claims"]], [(0, "refuted")])
        self.assertEqual(self.completed_corrections(), 0)
        self.assertNotIn(te.FOLLOW_THROUGH, self.kinds())
        self.assertEqual(len(self.suite_runs), 1)

    def test_an_environment_failure_is_collected_once_and_never_retried_or_corrected(self):
        self.suite_outputs = [LOST_RUNTIME]
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "stopped")
        self.assert_roles(calls, "writer")
        self.assertEqual(len(self.suite_runs), 1)
        self.assertEqual(self.kinds(), ["escalation"])
        self.assertEqual(self.active()["recovery"]["events"][-1]["classification"], "runtime_environment")
        self.assertEqual(self.active()["recovery"]["validation_retries"], 0)
        self.assertIn("still missing after 0 of 0 retries", self.active()["reason"])
        self.assertEqual(self.completed_corrections(), 0)

    def test_a_real_defect_is_corrected_and_the_unchanged_evidence_reused(self):
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assertEqual(self.kinds(), [te.FOLLOW_THROUGH] if self.ceiling == 0 else [])
        self.assertEqual(len(self.suite_runs), 1)
        self.assertEqual(self.ledger()["validation_runs"][-1]["reused"], ["tests/test_widget.py"])
        if self.ceiling == 0:  # a restart on the follow-through graph keeps its marker and the approved settings
            restarted = {"graph_created_at": self.active()["graph_created_at"]}
            te.carry_usage(restarted, self.active())
            self.assertEqual(restarted["follow_through"], self.active()["follow_through"])
            self.assertEqual(self.active()["settings"].get("unattended"), self.unattended)

    def test_crash_reconciliation_verifies_the_claims_like_the_worker_and_runs_nothing(self):
        self.queued(5)
        invoke, calls = self.genuine(self.scripted(review("fail", FALSE_CLAIM)))
        real = te._apply_result

        def dies_applying_the_review(board, gstore, key, attempt, *args, **kwargs):
            if attempt["role"] == "reviewer":
                raise Died()
            return real(board, gstore, key, attempt, *args, **kwargs)
        with mock.patch.object(te, "_apply_result", dies_applying_the_review), self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        ran, launched = len(self.suite_runs), len(calls)
        self.assertTrue(te.reconcile(self.board_obj(), 5, self.runs))
        doc = self.review_doc()
        self.assertEqual([(c["finding"], c["verdict"]) for c in doc["claims"]], [(0, "refuted")])
        te.reconcile(self.board_obj(), 5, self.runs)  # repeated: the settled review is not judged again
        self.assertEqual(self.review_doc(), doc)
        self.assertEqual((len(self.suite_runs), len(calls)), (ran, launched))  # no collection or provider launch
        self.assertEqual(self.completed_corrections(), 0)

    def test_without_a_budget_or_unattended_limits_nothing_is_verified(self):
        legacy = {"settings": {"correction_ceiling": 1}, "evidence_plan": {"checks": []}}
        self.assertFalse(te.evidence_enabled(legacy))
        self.assertIsNone(te.claim_verifier(self.board_obj(), legacy, {"role": "reviewer"}, None, dict))
        budgeted = {**legacy, "settings": {"correction_ceiling": 1, "budget": {"max_minutes": 5}}}
        self.assertTrue(te.evidence_enabled(budgeted))
        self.assertIsNone(te._limits(budgeted))  # a budget is no retry limit


class BudgetOnlyEvidenceWithARound(BudgetOnlyEvidence):
    ceiling = 1


class ZeroRetryEvidence(BudgetOnlyEvidence):
    unattended = {"validation_retries": 0, "recovery_retries": 0}


class ZeroRetryEvidenceWithARound(ZeroRetryEvidence):
    ceiling = 1


class CreatedProofWithoutLimitsOrBudget(Simulated):
    """Review 3 of 114-w1: a profile declaring proof the implementation creates (`creates`) reached final approval
    with that test absent and no evidence plan, because without unattended limits or a budget Harmony collected
    nothing. The declaration is now held to by Harmony's own collection whatever those terms are."""
    ceiling = 1
    CRITERION = "a stale revision is rejected with a conflict"
    PROOF = "Api.test_rejects_stale"
    SUITE = "import unittest\nclass Api(unittest.TestCase):\n    def test_existing(self): pass\n"
    ABSENT = "test_existing (m.Api) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
    CREATED = "test_existing (m.Api) ... ok\ntest_rejects_stale (m.Api) ... ok\n\nRan 2 tests in 0.1s\n\nOK\n"

    def setUp(self) -> None:
        super().setUp()
        validation = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py",
                                       "proves": {"AC1": [self.PROOF]}, "creates": [self.PROOF]}]}
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "validation": validation}})
        (self.repo / "tests" / "test_widget.py").write_text(self.SUITE)

    def go(self, writes: bool) -> tuple[str, list[dict]]:
        self.queued(5, acceptance_criteria=[self.CRITERION])

        def reply(n: int, spec: dict):
            if spec["role"] == "reviewer":
                return codex_events(verdict("pass")), 0
            if writes:  # the writer creates the declared test, as the approved implementation is to
                (self.repo / "tests" / "test_widget.py").write_text(
                    self.SUITE + "    def test_rejects_stale(self): pass\n")
                self.tree = f"tree-written-{n}"
            return claude_events(), 0
        invoke, calls = self.genuine(reply)
        _, workflow_id, token = self.launches[-1]
        state = te.run_worker(self.board_obj(), 5, workflow_id, token, runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        return state, calls

    def active(self) -> dict:
        ledger = self.ledger(5)
        return ledger["active"] or ledger["history"][-1]

    def test_the_approved_terms_have_no_limits_or_budget_yet_the_declaration_is_collected(self):
        self.suite_outputs = [self.CREATED]
        self.go(writes=True)
        settings = self.active()["settings"]
        self.assertEqual([r["node"] for r in self.ledger(5)["validation_runs"]], ["review-1"])
        self.assertNotIn("unattended", settings)
        self.assertNotIn("budget", settings)
        self.assertTrue(te.declares_created_proof(settings))
        self.assertTrue(te.evidence_enabled(self.active()))
        self.assertFalse(te.evidence_enabled({"settings": {**settings, "validation": PROFILE}}))  # nothing declared

    def test_an_absent_declared_proof_never_reaches_final_approval(self):
        self.suite_outputs = [self.ABSENT] * 4
        state, calls = self.go(writes=False)
        self.assertNotEqual(state, "awaiting_gate")
        self.assertNotEqual(self.ticket(5)["board"]["stage"], "Done")
        self.assertNotIn("reviewer", [c["role"] for c in calls])  # no review is spent on unwritten proof
        self.assertIn("correction", [c["role"] for c in calls])  # it goes to correction, not a validation retry
        self.assertEqual(self.active()["evidence_plan"]["pending_tests"][0]["tests"], [self.PROOF])
        record = self.ledger(5)["validation_evidence"]["tests/test_widget.py"]
        self.assertEqual(record["state"], "failed")
        self.assertIn(f"does not exist: {self.PROOF}", record["why"])

    def test_a_created_and_passing_declared_proof_reaches_final_approval(self):
        self.suite_outputs = [self.CREATED]
        state, calls = self.go(writes=True)
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        plan = self.active()["evidence_plan"]
        self.assertNotIn("pending_tests", plan)  # derived again once the test existed
        self.assertEqual(plan["checks"][0]["criterion_tests"], {"AC1": [self.PROOF]})  # still the exact proof
        self.assertEqual(self.ledger(5)["validation_evidence"]["tests/test_widget.py"]["state"], "passed")

    def test_a_created_proof_that_does_not_run_is_still_no_pass(self):
        self.suite_outputs = [self.ABSENT] * 4  # written, but the run shows only an unrelated test passing
        state, calls = self.go(writes=True)
        self.assertNotEqual(state, "awaiting_gate")
        self.assertNotIn("reviewer", [c["role"] for c in calls])
        self.assertNotEqual(self.ledger(5)["validation_evidence"]["tests/test_widget.py"]["state"], "passed")


def code_review(value: str, *summaries: str) -> str:
    """A reviewer's verdict whose findings it typed as code, as Task 88's reviewer reported missing evidence."""
    findings = [{"kind": "code", "criterion": "AC1", "summary": s} for s in summaries]
    return "Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(
        {"verdict": value, "summary": "; ".join(summaries) or "no findings", "findings": findings})


class MissingWidthEvidenceReplay(ws.Smoothing):
    """Task 110 replays Task 88: a served UI change whose desktop/narrow browser evidence the reviewer reported
    missing (as a code finding), with a writer's false success claim, changed code and environment failures. The
    existing served-UI fixture (ws.Smoothing, ws.UI_CHANGE): Harmony renders the served result at both widths."""
    delivery = {**ws.DELIVERY, "activate": ws.ACTIVATE}

    def reviewed(self, *answers: str, writer: str = "Implemented.", changes: bool = False) -> tuple[str, list[str]]:
        self.queued(5, **ws.UI_CHANGE)
        roles, answers = [], list(answers)

        def reply(n, spec):
            roles.append(spec["role"])
            if spec["role"] == "reviewer":
                return codex_events(answers.pop(0) if len(answers) > 1 else answers[0]), 0
            if spec["role"] == "correction" and changes:
                self.tree = f"tree-after-{n}"
            return claude_events(writer), 0
        return self.run_to_end(5, reply), roles

    def pending(self) -> list[dict]:
        reviews = [a for a in self.ledger(5)["active"]["attempts"] if a["role"] == "reviewer"]
        return reviews[-1].get("validation_pending") or []

    def test_the_recorded_missing_width_review_is_collected_as_evidence_not_corrected(self):
        state, roles = self.reviewed(code_review("fail", REVIEW_88))
        prompts = self.requests(5)
        self.assertEqual((state, roles), ("awaiting_gate", ["writer", "reviewer"]))  # 88 spent a correction here
        graph = self.graph(5)
        self.assertEqual(task_graph.node(graph, "review-1")["outcome"], "pass")  # the code review: nothing to correct
        doc = json.loads((self.repo / task_graph.own_review_refs(graph, task_graph.node(graph, "review-1"))[-1])
                         .read_text())
        self.assertEqual((doc["verdict"], doc["findings"][0]["kind"]), ("fail", "code"))  # its own words are kept
        self.assertEqual([(c["verdict"], c["collected_by"]) for c in doc["claims"]], [("evidence", "served")])
        self.assertEqual([f["collected_by"] for f in self.pending()], ["served"])
        self.assertEqual(task_evidence.live_due(self.ledger(5)["active"]), {"checks": [], "uncollectable": []})
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")  # a code pass is not overall acceptance
        self.chain()  # Harmony activates the reviewed checkout and renders it at both widths
        self.assertEqual(self.activations, [ws.ACTIVATE])
        record = self.served_record()
        self.assertEqual(record["state"], "verified")
        for width in ("desktop", "narrow"):
            self.assertTrue(Path(record["browser"][width]["screenshot"]).is_file())
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")  # the human final review
        self.assertEqual((self.requests(5), self.launched(5)), (prompts, ["5-w1"]))
        measured = te.execution_measurement(self.workflow, self.runs, 5)
        self.assertEqual((measured["calls"], measured["not_spent"]["evidence_routed"]),
                         ({"writer": 1, "reviewer": 1, "correction": 0}, 1))

    def test_a_writers_false_success_claim_is_checked_by_harmonys_own_run(self):
        self.suite_outputs = [DEFECT]
        state, roles = self.reviewed(code_review("fail", REVIEW_88),
                                     writer="All tests pass; desktop and narrow are verified.")
        self.assertEqual((state, roles), ("awaiting_gate", ["writer", "correction", "reviewer"]))  # no reviewer spent
        graph = self.graph(5)
        first = json.loads((self.repo / task_graph.own_review_refs(graph, task_graph.node(graph, "review-1"))[-1])
                           .read_text())
        self.assertEqual((first["source"], first["verdict"]), ("validation", "fail"))
        self.assertEqual(len(self.suite_runs), 2)

    def test_changed_code_is_judged_on_its_own_evidence_and_still_routes_the_width_gap(self):
        state, roles = self.reviewed(code_review("fail", "the queue panel drops its last row at narrow widths"),
                                     code_review("fail", REVIEW_88), changes=True)
        self.assertEqual((state, roles), ("awaiting_gate", ["writer", "reviewer", "correction", "reviewer"]))
        graph = self.graph(5)
        self.assertEqual([task_graph.node(graph, n)["outcome"] for n in ("review-1", "review-2")], ["fail", "pass"])
        record = self.ledger(5)["validation_evidence"]["tests/test_widget.py"]
        self.assertEqual(record["fingerprint"], self.tree)  # evidence of the corrected checkout, not the first one
        self.assertEqual([f["collected_by"] for f in self.pending()], ["served"])

    def test_environment_failures_wait_in_validation_and_never_reach_a_writer(self):
        state, roles = self.reviewed(code_review("fail", REVIEW_88))
        self.assertEqual(state, "awaiting_gate")
        self.browser["available"] = False  # Chrome cannot start: the widths cannot be rendered
        for _ in range(3):
            self.chain()
        self.assertNotEqual(self.served_record()["state"], "verified")
        self.assertIn("did not run", json.dumps(self.served_record()["problems"]))
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual((roles, self.launched(5)), (["writer", "reviewer"], ["5-w1"]))
        self.browser["available"] = True  # the environment is restored: only the validation runs again
        served = self.call("POST", "/api/tasks/5/served/verify", {})
        self.assertEqual((served[0], served[1]["served"]["state"]), (200, "verified"))
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual(self.launched(5), ["5-w1"])

    def test_a_browser_suite_that_cannot_run_is_missing_evidence_not_a_correction(self):
        from test_unattended_queue import SKIPPED  # noqa: PLC0415 - jsdom is not available to the suite
        self.suite_outputs = [SKIPPED] * 5
        state, roles = self.reviewed(code_review("pass"))
        self.assertEqual((state, roles), ("stopped", ["writer"]))
        ledger = self.ledger(5)
        events = (ledger["active"] or ledger["history"][-1])["recovery"]["events"]
        self.assertEqual([e["kind"] for e in events], ["validation_retry"] * 2 + ["escalation"])
        self.assertNotIn(task_recovery.CODE_DEFECT, {e.get("classification") for e in events})


class LostBeforeTheHold:
    """The worker dies after the reviewer's attempt is recorded and before the hold is written."""

    def lose_before_the_hold(self, *reviews, reconcile: bool = True) -> None:
        self.queued(5)
        invoke, _ = self.genuine(self.scripted(*reviews))
        real = te.decision_needed

        def dies_at_the_decision(*args, **kwargs):
            found = real(*args, **kwargs)
            if found:
                raise Died()
            return found
        with mock.patch.object(te, "decision_needed", dies_at_the_decision), self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        self.assertEqual(self.ledger()["active"]["attempts"][-1]["role"], "reviewer")
        self.assertEqual(self.ledger()["active"]["attempts"][-1]["state"], "recorded")
        self.assertNotIn(te.DECISION_ESCALATION, self.kinds())  # nothing was held yet
        if reconcile:
            te.reconcile(self.board_obj(), 5, self.runs)

    def assert_old_consent_never_resumes(self) -> None:
        launches = len(self.launches)
        active = self.ledger()["active"]
        if active is not None:  # rounds left: the queue's recovery and a plain Start both leave the hold
            refused = te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5, active["workflow_id"],
                                            now=te._now())
            self.assertFalse(refused["dispatch"], refused)
            # A decision stop is no interruption: the queue's recovery never takes it up.
            self.assertEqual(refused["outcome"], "held", refused)
            self.assertEqual((self.ledger()["active"]["state"], self.kinds()[-1]), ("stopped", te.DECISION_ESCALATION))
            body = self.generic_start()
            self.assertEqual(body["outcome"], "awaiting_approval", body)
            self.assertEqual(body["approval_request"]["execution_offer"]["resolves_decision"],
                             te.decision_binding("5-w1", te.decision_escalated(self.active())))
        self.assertEqual(len(self.launches), launches)


class DecisionAtTheCeiling(LostBeforeTheHold, ClassifiedFixture):
    """A decision on the last review the ceiling allows is the question, never ordinary review exhaustion."""
    ceiling = 1

    def test_a_crash_before_the_hold_on_the_last_allowed_review_settles_on_the_decision(self):
        self.lose_before_the_hold(review("fail", CODE), review("fail", DECISION))
        self.assert_decision_blocked(self.ledger()["history"][-1]["outcome"], 1)
        self.assert_old_consent_never_resumes()

    def assert_decision_blocked(self, state: str, corrections: int) -> None:
        self.assertEqual(state, "review_failed")
        self.assertEqual(self.completed_corrections(), corrections)
        self.assertEqual(self.kinds()[-1], te.DECISION_ESCALATION)
        self.assertEqual(self.active()["recovery"]["events"][-1]["run_id"], self.reviews()[-1]["run_id"])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.DECISION_BLOCKED)
        self.assertIn("scope or permission decision", te.outcome_label(self.active(), "review_failed"))
        self.assertIn("scope or permission decision", self.active()["reason"])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertFalse(te.task_graph.review_passed(self.graph()))

    def test_a_decision_on_the_last_allowed_review_blocks_on_the_decision(self):
        state, calls = self.go(review("fail", CODE), review("fail", DECISION))
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        self.assert_decision_blocked(state, 1)

    def test_a_worker_lost_after_the_last_review_settles_on_the_decision(self):
        self.queued(5)
        reviews = [review("fail", CODE), review("fail", DECISION)]
        invoke, calls = self.genuine(self.scripted(*reviews))

        def dying(spec):
            result = invoke(spec)
            if spec["role"] == "reviewer" and len(calls) == 4:  # recorded, then the worker is gone
                raise Died()
            return result
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=dying,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        te.reconcile(self.board_obj(), 5, self.runs)
        self.assert_decision_blocked(self.ledger()["history"][-1]["outcome"], 1)


class DecisionWithNoCorrectionAllowed(DecisionAtTheCeiling):
    ceiling = 0

    def test_a_crash_before_the_hold_on_the_last_allowed_review_settles_on_the_decision(self):
        self.lose_before_the_hold(review("fail", DECISION))
        self.assert_decision_blocked(self.ledger()["history"][-1]["outcome"], 0)
        self.assert_old_consent_never_resumes()

    def test_a_decision_on_the_last_allowed_review_blocks_on_the_decision(self):
        state, calls = self.go(review("fail", DECISION))
        self.assert_roles(calls, "writer", "reviewer")
        self.assert_decision_blocked(state, 0)

    def test_a_worker_lost_after_the_last_review_settles_on_the_decision(self):
        self.queued(5)
        invoke, calls = self.genuine(self.scripted(review("fail", DECISION)))

        def dying(spec):
            result = invoke(spec)
            if spec["role"] == "reviewer":
                raise Died()
            return result
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=dying,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        te.reconcile(self.board_obj(), 5, self.runs)
        self.assert_decision_blocked(self.ledger()["history"][-1]["outcome"], 0)


class DecisionLostWithRoundsLeft(LostBeforeTheHold, ClassifiedFixture):
    def test_a_crash_before_the_hold_with_rounds_left_is_held_and_never_resumed_on_the_old_consent(self):
        self.lose_before_the_hold(review("fail", CODE, DECISION))
        self.assertEqual(self.active()["state"], "stopped")
        self.assertEqual(self.kinds(), [te.DECISION_ESCALATION])
        self.assertEqual(self.completed_corrections(), 0)
        self.assert_old_consent_never_resumes()
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")

    def test_an_interruption_recorded_over_an_unescalated_decision_is_never_resumed_by_the_queue(self):
        self.lose_before_the_hold(review("fail", CODE, DECISION), reconcile=False)
        store = te.Ledger(self.workflow, 5)
        with store.locked():  # as an interruption settled without routing the review (before this repair) left it
            ledger = store.load()
            ledger["active"].update(state="stopped", interruption={"reason": "the worker ended", "at": te._now()})
            store.write(ledger)
        refused = te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5, "5-w1", now=te._now())
        self.assertEqual(refused["outcome"], "held", refused)
        self.assertIn("resolve the recorded blocker", refused["message"])
        body = self.generic_start()
        self.assertEqual(body["outcome"], "awaiting_approval", body)
        self.assertEqual(body["approval_request"]["execution_offer"]["resolves_decision"]["run_id"],
                         self.reviews()[-1]["run_id"])

    def test_reconciliation_routes_a_recorded_decision_before_anything_else(self):
        self.queued(5)
        invoke, calls = self.genuine(self.scripted(review("fail", CODE, DECISION)))

        def dying(spec):
            result = invoke(spec)
            if spec["role"] == "reviewer":
                raise Died()
            return result
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=dying,
                          config=self.httpd.execution_config, lock=self.locks[-1])
        self.locks[-1].close()
        te.reconcile(self.board_obj(), 5, self.runs)
        self.assertEqual(self.active()["state"], "stopped")
        self.assertEqual(self.kinds(), [te.DECISION_ESCALATION])
        self.assertEqual(self.completed_corrections(), 0)
        self.assertIn("No correction round was spent", self.active()["reason"])


class DecisionContinuation(ClassifiedFixture):
    """An exhausted workflow that stopped on a decision continues only through an offer naming that decision."""
    ceiling = 1

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "evidence.txt").write_text("the decision")
        (self.repo / "node_modules/jsdom").mkdir(parents=True)
        (self.repo / "node_modules/jsdom/package.json").write_text("{}")

    def test_the_continuation_offer_names_the_held_review_before_it_is_approved(self):
        self.assertEqual(self.go(review("fail", CODE), review("fail", DECISION))[0], "review_failed")
        self.chain()
        held = self.ledger()["history"][-1]
        binding = te.decision_binding("5-w1", te.decision_escalated(held))
        self.assertEqual(binding["run_id"], [a for a in held["attempts"] if a["role"] == "reviewer"][-1]["run_id"])
        status, offered = self.call("POST", "/api/tasks/5/continuation", dict(
            request_id="continue-00000001", expected_revision=self.ticket(5)["board"]["revision"],
            remaining_scope="Do what the human decided", evidence=["evidence.txt"],
            validation={**PROFILE, "jsdom_path": str(self.repo / "node_modules")}))
        self.assertEqual(status, 200, offered)
        terms = offered["approval_request"]["execution_offer"]["continuation"]
        self.assertEqual(terms["resolves_decision"], binding)  # named before anyone approves it
        graph = self.board_obj().graph(5)[0]
        unnamed = {k: v for k, v in terms.items() if k != "resolves_decision"}
        other = {**terms, "resolves_decision": {**binding, "run_id": "another-review"}}
        for wrong in (unnamed, other):
            with self.assertRaises(te.ExecutionError):
                continuation_module_eligible(self, graph, wrong)
        result = self.decide_approval(5, offered["approval_request"])[1]
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        self.assertEqual(self.ledger()["history"], [held])  # the exhausted workflow's record is kept as it was


@unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class DecisionContinuationPage(DecisionContinuation):
    """The parked panel's inline approval of a pending offer that also decides a held review, in real Chrome."""
    drive, fits = RealCompanion.drive, RealCompanion.fits

    def test_the_inline_approval_names_the_review_it_decides_at_desktop_and_narrow_widths(self):
        self.assertEqual(self.go(review("fail", CODE), review("fail", DECISION))[0], "review_failed")
        self.chain()
        binding = te.decision_binding("5-w1", te.decision_escalated(self.ledger()["history"][-1]))
        status, offered = self.call("POST", "/api/tasks/5/continuation", dict(
            request_id="continue-00000001", expected_revision=self.ticket(5)["board"]["revision"],
            remaining_scope="Do what the human decided", evidence=["evidence.txt"],
            validation={**PROFILE, "jsdom_path": str(self.repo / "node_modules")}))
        self.assertEqual(status, 200, offered)
        launches = len(self.launches)
        recovery = "#inspect .outcome-recovery"
        pending = {"waitFor": f"document.querySelector('{recovery}')?.dataset.state === 'pending'"}
        shots = self.drive([
            {"viewport": {"width": 1280, "height": 900}}, {"goto": "#inspect/5"}, pending,
            {"layout": "desktop_offer", "within": "#inspect-body"},
            {"viewport": {"width": 390, "height": 800}}, {"goto": "#inspect/5"}, pending,
            {"layout": "narrow_offer", "within": "#inspect-body"},
            {"goto": "#inspect/5/outcome"}, {"waitFor": "document.activeElement?.classList.contains('run-outcome')"},
            {"layout": "narrow_inspect", "within": "#inspect-body"},
        ])
        named = (f"Approving records your decision on the scope or permission question of 5-w1 ({binding['node']}, "
                 f"run {binding['run_id']}).")
        for name, width in (("desktop_offer", 1280), ("narrow_offer", 390), ("narrow_inspect", 390)):
            with self.subTest(name):
                self.fits(shots[name], width)
                self.assertIn(named, shots[name]["text"])  # beside the same canonical approval controls
                self.assertIn("Authorize continuation", shots[name]["text"])
                self.assertNotIn("Retry", shots[name]["text"])
        self.assertEqual(len(self.launches), launches)  # viewing it decided nothing and started nothing
        pending_requests = [r for r in self.ticket(5)["approval_requests"] if r["state"] == "pending"]
        self.assertEqual([r["id"] for r in pending_requests], [offered["approval_request"]["id"]])


def continuation_module_eligible(case, graph, offered):
    ledger = te.Ledger(case.workflow, 5).load()
    return continuation._eligible(case.board_obj(), 5, case.ticket(5), ledger, graph, offered)


class DecisionBinding(unittest.TestCase):
    """Only an approval of an offer that named the exact held question resolves it; no timestamp stands in."""
    HOLD = {"kind": "decision_escalation", "run_id": "5-reviewer-2", "node": "review-2", "at": "2026-11-04T10:00:00Z"}

    def ticket(self, **offer):
        request = {"id": "5-task_execute-3", "action": "task_execute", "state": "approved",
                   "requested_at": self.HOLD["at"], "decision": {"decision": "approve", "at": self.HOLD["at"]},
                   "execution_offer": {"execution_sha": "x", **offer}}
        return {"approval_requests": [request]}

    def test_the_offer_must_name_the_held_review(self):
        binding = te.decision_binding("5-w1", self.HOLD)
        auth = ("authorized_approval", "5-task_execute-3", "approved")
        self.assertFalse(te.resolves_decision(self.ticket(), binding, auth))  # same second, nothing named
        self.assertFalse(te.resolves_decision(self.ticket(resolves_decision={**binding, "run_id": "5-reviewer-1"}),
                                              binding, auth))
        self.assertFalse(te.resolves_decision(self.ticket(resolves_decision={**binding, "workflow_id": "5-w2"}),
                                              binding, auth))
        self.assertTrue(te.resolves_decision(self.ticket(resolves_decision=binding), binding, auth))
        self.assertFalse(te.resolves_decision(self.ticket(resolves_decision=binding), binding,
                                              ("authorized_grant", None, "granted")))


class CorrectionOffer(unittest.TestCase):
    """What a future offer trials, and that nothing already approved or laid out grows."""
    ticket = {"scope": {"summary": "s"}, "acceptance_criteria": ["c"]}

    def settings(self, execution: dict | None = None, override: dict | None = None, **kwargs) -> dict:
        ticket = {**self.ticket, **({"execution_settings": override} if override else {})}
        config = te.parse_config({"execution": {"version": 1, **(execution or {})}})
        return te.effective_settings(config, ticket, **kwargs)[0]

    def test_a_new_offer_trials_three_rounds_within_a_budget(self):
        settings = self.settings({"budget": {"max_minutes": 240}})
        self.assertEqual((settings["correction_ceiling"], settings["sources"]["correction_ceiling"]), (3, "default"))
        self.assertEqual(te.offer_problems(settings, None), [])
        on_the_task = self.settings(override={"budget": {"max_minutes": 240}})
        self.assertEqual(on_the_task["correction_ceiling"], 3)

    def test_without_a_budget_a_new_offer_keeps_two_rounds_and_says_why(self):
        settings = self.settings()
        self.assertEqual(settings["correction_ceiling"], 2)
        self.assertIn("3 needs an approved budget", settings["sources"]["correction_ceiling"])
        self.assertEqual(te.offer_problems(settings, None), [])

    def test_three_rounds_set_explicitly_still_need_a_budget(self):
        for settings in (self.settings({"correction_ceiling": 3}), self.settings(override={"correction_ceiling": 3})):
            self.assertIn("approved time or spend budget", te.offer_problems(settings, None)[0])
        funded = self.settings({"correction_ceiling": 3, "budget": {"max_usd": 40, "max_minutes": 240}})
        self.assertEqual(te.offer_problems(funded, None), [])

    def test_history_keeps_three_rounds_it_was_given_without_a_budget(self):
        settings = self.settings({"correction_ceiling": 3})
        self.assertEqual(te.offer_problems(settings, {"config": {"correction_ceiling": 3}}), [])  # a stored graph
        self.assertEqual(te.offer_problems(settings, None, approved=True), [])  # a standing approval of exactly this
        self.assertEqual(self.settings(claim={"default_ceiling": 3})["correction_ceiling"], 3)  # an active claim
        self.assertIn("mark the task complex",
                      te.offer_problems(self.settings({"correction_ceiling": 4}), None, approved=True)[0])

    def test_the_project_setting_still_wins(self):
        settings = self.settings({"correction_ceiling": 2})
        self.assertEqual((settings["correction_ceiling"], settings["sources"]["correction_ceiling"]), (2, "project"))

    def test_a_complex_task_gets_four_only_within_a_budget(self):
        unfunded = self.settings(override={"complex": True})
        self.assertEqual(unfunded["correction_ceiling"], 4)
        self.assertIn("budget", " ".join(te.offer_problems(unfunded, None)))
        funded = self.settings(override={"complex": True, "budget": {"max_minutes": 240}})
        self.assertEqual(te.offer_problems(funded, None), [])
        self.assertEqual(self.settings({"budget": {"max_usd": 40}}, {"complex": True})["budget"], {"max_usd": 40})

    def test_five_rounds_require_explicit_complex_setting_and_a_usable_budget(self):
        self.assertIn("mark the task complex", te.offer_problems(self.settings({"correction_ceiling": 4}), None)[0])
        five = self.settings(override={"complex": True, "correction_ceiling": 5, "budget": {"max_minutes": 480}})
        self.assertEqual(te.offer_problems(five, None), [])
        kept = {"config": {"correction_ceiling": 5}}  # a graph already laid out keeps its own ceiling
        self.assertEqual(te.offer_problems(self.settings({"correction_ceiling": 5}), kept), [])

    def test_a_spend_only_budget_is_not_offered_to_a_provider_that_reports_no_cost(self):
        problems = te.offer_problems(self.settings({"budget": {"max_usd": 40}}), None)  # the default reviewer is Codex
        self.assertIn("reviewer", problems[0])
        self.assertIn("add max_minutes", problems[0])
        self.assertEqual(te.offer_problems(self.settings({"budget": {"max_usd": 40, "max_minutes": 240}}), None), [])
        claude = {"provider": "claude", "model": "claude-opus-5-5", "effort": "low"}
        self.assertEqual(te.offer_problems(self.settings({"budget": {"max_usd": 40}, "roles": {"reviewer": claude}}), None),
                         [])

    def test_a_four_round_offer_needs_a_budget_every_selected_role_can_enforce(self):
        for spend_only in (self.settings(override={"complex": True, "budget": {"max_usd": 40}}),  # the default reviewer
                           self.settings({"budget": {"max_usd": 40}}, {"complex": True})):
            self.assertEqual(spend_only["correction_ceiling"], 4)
            problems = te.offer_problems(spend_only, None)
            self.assertEqual(len(problems), 1)
            self.assertIn("reviewer", problems[0])
            self.assertIn("add max_minutes", problems[0])
        claude = {"provider": "claude", "model": "claude-opus-5-5", "effort": "low"}
        for budget, roles in (({"max_minutes": 240}, None), ({"max_usd": 40, "max_minutes": 240}, None),
                              ({"max_usd": 40}, {"reviewer": claude})):  # every selected role reports its cost
            supported = self.settings(override={"complex": True, "budget": budget, **({"roles": roles} if roles else {})})
            self.assertEqual(supported["correction_ceiling"], 4)
            self.assertEqual(te.offer_problems(supported, None), [])
        # A five-round spend-only request reports both reasons rather than only the ceiling
        five = te.offer_problems(self.settings(override={"complex": True, "correction_ceiling": 5,
                                                         "budget": {"max_usd": 40}}), None)
        self.assertEqual(len(five), 1)
        self.assertIn("add max_minutes", five[0])

    def test_no_budget_limit_reads_an_unknown_as_nothing_used(self):
        def used(no_time=0, no_cost=0, usd=1):
            return {"minutes": 1, "usd": usd, "runs_without_time": no_time, "runs_without_cost": no_cost}
        check = te.task_recovery.budget_problem
        self.assertIn("cannot be checked: 1 run(s) report no cost", check({"max_usd": 40}, used(no_cost=1)))
        self.assertIn("cannot be checked: 1 run(s) report no time", check({"max_minutes": 40}, used(no_time=1)))
        self.assertIn("1 run(s) report no time and 2 run(s) report no cost",
                      check({"max_minutes": 40, "max_usd": 40}, used(no_time=1, no_cost=2)))
        # A limit that measured every run still bounds the next start, and a used-up limit always wins.
        self.assertIsNone(check({"max_minutes": 40, "max_usd": 40}, used(no_cost=1)))
        self.assertIsNone(check({"max_minutes": 40, "max_usd": 40}, used(no_time=1)))
        self.assertIsNone(check({"max_usd": 40}, used(no_time=1)))
        self.assertIn("used up", check({"max_usd": 40}, used(no_cost=1, usd=40)))
        self.assertIsNone(check(None, used(no_cost=1)))

    def test_usage_counts_every_unknown_except_a_provider_that_never_started(self):
        known = {"duration_ms": {"wall": {"value": 60000}}, "cost": {"estimated_list_cost_usd": {"value": 2}}}
        codex = {"duration_ms": {"wall": {"value": 60000}}, "cost": {"estimated_list_cost_usd": {"value": None}}}
        self.assertEqual(te.task_recovery.usage([known, codex, None, {"status": "launch_failed"}]),
                         {"minutes": 2.0, "usd": 2, "runs_without_time": 1, "runs_without_cost": 2})

    def test_a_budget_must_be_positive_and_known(self):
        for bad in ({}, {"max_minutes": 0}, {"max_usd": True}, {"tokens": 5}, {"max_minutes": float("nan")},
                    {"max_usd": float("inf")}, {"max_minutes": float("-inf")}, {"max_minutes": 30, "max_usd": float("nan")}):
            with self.assertRaises(te.ExecutionError, msg=bad):
                te.budget_limits(bad, "budget")

    def test_a_non_finite_measurement_is_unknown_never_a_figure(self):
        def run(wall, cost):
            return {"duration_ms": {"wall": {"value": wall}}, "cost": {"estimated_list_cost_usd": {"value": cost}}}
        used = te.task_recovery.usage([run(float("nan"), float("inf")), run(-60000, -1), run(60000, 2)])
        self.assertEqual(used, {"minutes": 1.0, "usd": 2, "runs_without_time": 2, "runs_without_cost": 2})
        check = te.task_recovery.budget_problem
        # A NaN figure can never read as budget left: the spend-only limit cannot be checked.
        self.assertIn("cannot be checked: 1 run(s) report no cost", check({"max_usd": 40}, te.task_recovery.usage(
            [run(60000, float("nan"))])))

    def test_a_stored_non_finite_limit_is_never_budget_left(self):
        used = {"minutes": 1, "usd": 1, "runs_without_time": 0, "runs_without_cost": 0}
        check = te.task_recovery.budget_problem
        for budget in ({"max_minutes": float("nan")}, {"max_usd": float("inf")}, {"max_minutes": 40, "max_usd": -1}):
            self.assertIn("cannot be checked", check(budget, used) or "", budget)

    def test_an_approval_of_the_old_default_stands_and_goes_stale_rather_than_expanding(self):
        old = te.execution_digest(self.ticket, self.settings({"correction_ceiling": 2}))
        self.assertEqual(old, te.execution_digest(self.ticket, self.settings()))  # no budget: still the two it approved
        self.assertNotEqual(old, te.execution_digest(self.ticket, self.settings({"budget": {"max_minutes": 240}})))

    def test_a_digest_without_the_new_fields_is_unchanged_by_them(self):
        settings = self.settings({"correction_ceiling": 2})
        self.assertNotIn("budget", settings)
        self.assertNotIn("complex", settings)
        funded = self.settings({"correction_ceiling": 2, "budget": {"max_usd": 40}})
        self.assertNotEqual(te.execution_digest(self.ticket, settings), te.execution_digest(self.ticket, funded))

    def test_an_active_claim_keeps_the_default_it_was_made_under(self):
        before = self.settings(claim={"settings": {}})
        self.assertEqual((before["correction_ceiling"], before["sources"]["correction_ceiling"]), (2, "project"))
        self.assertEqual(self.settings(claim={"default_ceiling": 3})["correction_ceiling"], 3)
        self.assertEqual(self.settings({"correction_ceiling": 1}, claim={"settings": {}})["correction_ceiling"], 1)


class ReviewVerdict(unittest.TestCase):
    """The canonical reviewer contract with #97's `decision` kind."""

    def line(self, **body) -> str:
        return "Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(body)

    def test_well_formed_findings_are_kept(self):
        verdict = te.parse_verdict(self.line(verdict="fail", summary="s", findings=[CODE, DECISION]))
        self.assertEqual([f["kind"] for f in verdict["findings"]], ["code", "decision"])

    def test_malformed_findings_leave_the_failure_a_fail_and_never_a_pass(self):
        for bad in ("many", [{"kind": "invented", "criterion": "AC1", "summary": "s"}], [{"kind": "code"}], [1],
                    [{"kind": "transient_provider", "criterion": "AC1", "summary": "s"}]):  # not a reviewer's to say
            with self.subTest(bad):
                verdict = te.parse_verdict(self.line(verdict="fail", summary="s", findings=bad))
                self.assertEqual((verdict["verdict"], verdict["classification"]), ("fail", "unclassified"))
                self.assertEqual(te.review_routing(verdict, validation=True), ("fail", []))
                self.assertIsNone(te.parse_verdict(self.line(verdict="pass", summary="s", findings=bad)))

    def test_a_pass_with_a_code_or_decision_finding_is_no_verdict_and_never_a_pass(self):
        for found in ([CODE], [DECISION], [EVIDENCE, DECISION]):
            with self.subTest(found):
                self.assertIsNone(te.parse_verdict(self.line(verdict="pass", summary="s", findings=found)))
        self.assertEqual(te.parse_verdict(self.line(verdict="pass", summary="s"))["verdict"], "pass")
        # A pass naming only missing evidence is the code review's pass with the final review held for it.
        held = te.parse_verdict(self.line(verdict="pass", summary="s", findings=[EVIDENCE]))
        self.assertEqual(te.review_routing(held, validation=False), ("pass", [EVIDENCE]))

    def test_a_decision_or_code_finding_is_never_routed_as_evidence(self):
        def routed(*found):
            return te.review_routing(te.parse_verdict(self.line(verdict="fail", summary="s", findings=list(found))),
                                     validation=True)
        self.assertEqual(routed(CODE, DECISION), ("fail", []))
        self.assertEqual(routed(EVIDENCE, CODE), ("fail", []))
        self.assertEqual(routed(EVIDENCE, DECISION), ("fail", []))
        self.assertEqual(routed(EVIDENCE, RUNTIME_FINDING), ("pass", [EVIDENCE, RUNTIME_FINDING]))

    def test_the_reviewer_is_told_the_decision_kind(self):
        prompt = te.build_prompt("reviewer", {"id": 5, "title": "t", "scope": {"summary": "s"},
                                              "acceptance_criteria": ["c"]}, None,
                                 {"roles": {}, "correction_ceiling": 2})
        self.assertIn('"decision"', prompt)
        self.assertIn("only a human can decide it", prompt)

    def test_an_own_module_import_is_a_defect_and_a_third_party_one_is_runtime(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "harmony").mkdir()
            suite = "ERROR: test_a (m.T)\nModuleNotFoundError: No module named '{}'\n\nRan 1 test in 0.1s\n"
            self.assertEqual(task_recovery.suite_failure_class(suite.format("harmony"), root), "code_defect")
            self.assertEqual(task_recovery.suite_failure_class(suite.format("playwright"), root), "runtime_environment")

    def test_the_diagnosis_note_names_the_unchanged_finding(self):
        note = task_recovery.diagnosis_note("fail:  the  widget   is wrong", 2)
        self.assertIn("unchanged after 2 correction round(s)", note)
        self.assertIn("fail: the widget is wrong", note)

    def test_a_restated_finding_is_the_same_finding_and_a_different_one_is_not(self):
        same, distinct = task_recovery.same_text, task_recovery.same_failure
        self.assertTrue(same("widget-wrong needs attention", "Widget-wrong still needs attention."))
        self.assertTrue(same("queue.py:42 drops the parked entry", "queue.py:42 still drops the parked entry again"))
        for other in ("defect-1 needs attention", "defect-0 does not need attention", ""):
            self.assertFalse(same("defect-0 needs attention", other), other)
        self.assertFalse(same("queue.py:42 drops the entry", "queue.py:57 drops the entry"))
        # Task 113 review 2: however long a finding, a changed path, name or condition is another finding
        long = ("AC2: store.py advances the shared code revision when updating changes, failed approaches or "
                "verified results, while omitted old results survive the merge and are presented as current")
        self.assertTrue(same(long, "AC2: store.py still advances the shared code revision when updating changes, "
                                   "failed approaches or verified results, while omitted old results survive the "
                                   "merge and are presented as current."))
        for other in (long.replace("store.py", "server.py"), long.replace("AC2", "AC3"),
                      long.replace("survive the merge", "do not survive the merge"),
                      long.replace("are presented", "aren't presented"),
                      long.replace("advances", "never advances"), long.replace("old results", "all results")):
            self.assertFalse(same(long, other), other)
        # Task 113 review 3: a plain word substituted (stdout for stderr) is another finding; fixing one stream and
        # finding the other is progress. Grammar, inflection and added detail stay a restatement.
        stream = ("AC1: command_tee.py drops the child's stdout when the provider stops reading before the held "
                  "output is released, so the conversation loses the failing test's detail")
        self.assertFalse(same(stream, stream.replace("stdout", "stderr")))
        self.assertFalse(same(stream, stream.replace("drops", "duplicates")))
        for restated in (stream.replace("drops", "is still dropping"), stream.replace("drops", "dropped"),
                         stream + " again",
                         stream.replace("so the conversation", "and so the whole conversation")):
            self.assertTrue(same(stream, restated), restated)
        self.assertFalse(distinct(("s", (("code", "AC1", stream),)),
                                  ("s", (("code", "AC1", stream.replace("stdout", "stderr")),))))
        # Task 113 review 4: a target added to or left out of a list (stdout and stderr narrowed to stderr) is
        # another finding, so fixing one of them is progress; a reordered list or added detail is not.
        both = stream.replace("stdout", "stdout and stderr")
        for narrowed in (stream.replace("stdout", "stderr"), stream,
                         both.replace("stdout and stderr", "stdout, stderr and the command log"),
                         both.replace("stdout and stderr", "stdout or stderr or both")):
            self.assertFalse(same(both, narrowed), narrowed)
            self.assertFalse(same(narrowed, both), narrowed)
        self.assertFalse(same(both.replace("stdout and stderr", "stdout, stderr and the command log"),
                              both.replace("stdout and stderr", "stderr and the command log")))
        self.assertFalse(distinct(("s", (("code", "AC1", both),)),
                                  ("s", (("code", "AC1", stream.replace("stdout", "stderr")),))))
        for restated in (both.replace("stdout and stderr", "stderr and stdout"),
                         both.replace("so the conversation", "and so the whole conversation"),
                         both.replace("released,", "released") + "."):
            self.assertTrue(same(both, restated), restated)
        # Task 113 review 5: a condition or target narrowed or widened anywhere, not only in a list, is another
        # finding (stdout loss on cancellation, then on cancellation during shutdown); emphasis stays a restatement.
        loss = ("AC1: command_tee.py loses the child's stdout on cancellation before the held output is released, "
                "so the conversation misses the failing test's detail")
        for changed in (loss.replace("on cancellation", "on cancellation during shutdown"),
                        loss.replace("the child's stdout", "the child's partial stdout"),
                        loss.replace(" on cancellation", "")):
            self.assertFalse(same(loss, changed), changed)
            self.assertFalse(same(changed, loss), changed)
            self.assertFalse(distinct(("s", (("code", "AC1", loss),)), ("s", (("code", "AC1", changed),))))
        for restated in (loss.replace("the conversation", "the whole conversation"),
                         loss.replace("loses", "is really losing")):
            self.assertTrue(same(loss, restated), restated)
        # Task 113 review 6: an inserted condition is substance even when its words already appear elsewhere
        # (stderr already fails on cancellation; stdout loss narrowed from during shutdown to on cancellation during
        # shutdown); a word moved from one place to another stays a restatement.
        shutdown = ("AC1: command_tee.py loses the child's stdout during shutdown before the held output is "
                    "released, while stderr fails on cancellation, so the conversation misses the failing test's detail")
        narrowed = shutdown.replace("stdout during shutdown", "stdout on cancellation during shutdown")
        self.assertFalse(same(shutdown, narrowed))
        self.assertFalse(same(narrowed, shutdown))
        self.assertFalse(distinct(("s", (("code", "AC1", shutdown),)), ("s", (("code", "AC1", narrowed),))))
        self.assertFalse(distinct(("s", (("code", "AC1", narrowed),)), ("s", (("code", "AC1", shutdown),))))
        code =("code", "AC1", "widget-wrong needs attention")
        self.assertTrue(distinct(("s", (code,)), ("other words", (("code", "AC1", "widget-wrong still needs "
                                                                             "attention"),))))
        self.assertFalse(distinct(("s", (code,)), ("s", (code, ("code", "AC2", "new defect")))))  # one more
        self.assertFalse(distinct(("s", (code,)), ("s", (("code", "AC2", code[2]),))))  # another criterion
        self.assertFalse(distinct(("s", (code,)), None))  # unknown is never the same
        failed = ("validation", (("tests/test_a.py", ("test_x",)),))
        self.assertTrue(distinct(failed, failed))
        self.assertFalse(distinct(failed, ("validation", (("tests/test_a.py", ("test_y",)),))))


BOTH_WIDTHS = 'x = [{"viewport": W}, {"viewport": S}]\ndef test_at_desktop(self): pass\ndef test_at_narrow(self): pass\n'
GUARDED_PAGE = '@unittest.skipUnless(JSDOM, "jsdom required")\nclass Page(TestCase):\n    def test_page(self): pass\n'


class ServedWidths(unittest.TestCase):
    """A served UI change's widths are proved on its served result (verify_served), never by a source suite."""

    def test_a_served_ui_change_needs_no_source_suite_width_and_needs_a_delivery(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_widget.py").write_text(BOTH_WIDTHS + GUARDED_PAGE)
            ticket = {"acceptance_criteria": ["works at desktop and narrow widths"]}
            self.assertTrue(te.ui_change(ticket))
            plan = task_evidence.derive(ticket, {"validation": {**PROFILE, "jsdom_path": "/x"}}, Path(root))
            self.assertNotIn("requires", plan["checks"][0])
            self.assertEqual([r["kind"] for r in plan["requirements"]], ["browser"])
            self.assertTrue(any("served UI change needs desktop and narrow" in g for g in plan["gaps"]))
            delivered = {"validation": {**PROFILE, "jsdom_path": "/x"}, "delivery": {"url": "http://127.0.0.1:8766"}}
            self.assertEqual(task_evidence.derive(ticket, delivered, Path(root))["gaps"], [])

    DELIVERED = {"validation": {**PROFILE, "jsdom_path": "/x"}, "delivery": {"url": "http://127.0.0.1:8766"}}
    INTERACTION = "clicking Inspect shows the selected task in the browser UI after a refresh"

    def served(self, criterion: str, suite: str, settings: dict | None = None) -> dict:
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_widget.py").write_text(suite)
            ticket = {"title": "Companion UI inspect panel", "acceptance_criteria": [criterion]}
            self.assertTrue(te.ui_change(ticket))
            return task_evidence.derive(ticket, settings or self.DELIVERED, Path(root))

    def test_served_rendering_never_stands_in_for_a_browser_interaction(self):
        mention_only = "# uses the jsdom browser_harness\ndef test_widget(self): pass\n"
        plan = self.served(self.INTERACTION, mention_only)
        self.assertTrue(any("served rendering exercises no interaction" in g for g in plan["gaps"]), plan["gaps"])
        self.assertEqual(plan["requirements"][0]["proven_by"], [])

    INSPECT = ('@unittest.skipUnless(JSDOM, "jsdom required")\nclass InspectPanel(TestCase):\n'
               '    def test_inspect_survives_refresh(self): pass\n'
               '    def test_card_colours(self): pass\n')

    def bound(self, proves: dict) -> dict:
        """The delivered settings with the suite's explicit binding (validated as a real profile is)."""
        validation = te.validation_shape({"test_suites": [{**PROFILE["test_suites"][0], "proves": proves}],
                                          "jsdom_path": "/x"})
        return {**self.DELIVERED, "validation": validation}

    def classify(self, check, output):
        return task_evidence._classify(check, {"exit_code": 0, "output": output, "error": None})[:2]

    def test_calculator_criteria_require_each_existing_bound_test_to_pass(self):
        ticket = {"title": "Build a calculator", "acceptance_criteria": [
            "Add, subtract, multiply and divide decimal numbers.", "Support both keypad and keyboard input.",
            "Show a dismissible divide-by-zero error.", "Use a responsive layout on phone and desktop."]}
        methods = ["test_keypad_decimal_arithmetic", "test_keypad_and_keyboard_input",
                   "test_dismiss_divide_by_zero_and_continue", "test_device_width_viewport"]
        owner = "CalculatorBrowserTests"
        proves = {f"AC{i}": [f"{owner}.{method}"] for i, method in enumerate(methods, 1)}
        suite = {"directory": "tests", "pattern": "test_calculator.py", "proves": proves, "ui": True}
        settings = {**self.DELIVERED, "budget": {"max_minutes": 20},
                    "validation": te.validation_shape({"test_suites": [suite], "jsdom_path": "/x"})}
        source = ('@unittest.skipUnless(JSDOM, "jsdom required")\n' + f'class {owner}(TestCase):\n'
                  + ''.join(f'    def {name}(self): pass\n' for name in [*methods, "test_unrelated"]))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "tests").mkdir()
            module = root / "tests" / "test_calculator.py"
            module.write_text(source)
            plan = task_evidence.derive(ticket, settings, root)
            self.assertEqual(plan["gaps"], [])
            self.assertNotIn("pending_tests", plan)
            check = plan["checks"][0]
            self.assertEqual(check["criterion_tests"], proves)
            self.assertTrue(check["browser"])
            self.assertEqual(te.validation_scope(ticket)["browser_widths"], ["desktop", "narrow"])

            # An unrelated method in the very same browser class passes in every run.
            # Omit one bound result at a time, leaving every other criterion satisfied.
            for i, missing in enumerate([None, *methods]):
                with self.subTest(missing=missing):
                    ran = [name for name in [*methods, "test_unrelated"] if name != missing]
                    output = ''.join(f"{name} (test_calculator.{owner}) ... ok\n" for name in ran)
                    state, why = self.classify(check, output + f"\nRan {len(ran)} tests in 0.1s\n\nOK\n")
                    if missing is None:
                        self.assertEqual(state, "passed")
                    else:
                        self.assertEqual(state, "missing")
                        self.assertIn(f"bound to AC{i} did not pass: {owner}.{missing}", why)

            module.write_text(source.replace(methods[2], "test_renamed_error"))
            feasibility = task_evidence.feasibility(ticket, settings, root)
            self.assertIn(f"binds AC3 to {owner}.{methods[2]}, which it does not define",
                          " ".join(feasibility["infrastructure"]))
            self.assertEqual(feasibility["implementation_tests"], [])
            unknown = self.bound({"AC5": [f"{owner}.{methods[0]}"]})
            unknown["validation"]["test_suites"][0]["pattern"] = suite["pattern"]
            self.assertIn("binds AC5, which this task does not have",
                          " ".join(task_evidence.feasibility(ticket, unknown, root)["infrastructure"]))

    def test_a_source_only_version_two_plan_cannot_reuse_a_dropped_binding(self):
        # V2 stored no record of a source-only binding unless it was also declared in creates.
        check = {"id": "tests/test_api.py", "command": "test", "sha": "old-check"}
        old = {"checks": [check], "proof_version": 2, "browser_criteria": [], "live_criteria": []}
        prior = {check["id"]: {"id": check["id"], "check_sha": check["sha"], "state": "passed",
                               "fingerprint": "tree", "why": "an unrelated test passed"}}
        settings = {"validation": {"test_suites": [{"directory": "tests", "pattern": "test_api.py",
                                                    "proves": {"AC1": ["Api.test_health"]}}]}}
        self.assertTrue(task_evidence.plan_outdated(old, settings))
        self.assertEqual(task_evidence.account(old, prior, lambda: "tree", settings=settings)[0]["state"], "stale")
        self.assertEqual(task_evidence.current_records(old, prior, "tree", settings=settings), [])
        retained = {**old, "checks": [{**check, "criterion_tests": {"AC1": ["Api.test_health"]}}]}
        self.assertFalse(task_evidence.plan_outdated(retained, settings))

    def test_readonly_runtime_binding_belongs_to_its_live_class(self):
        source = ('@unittest.skipUnless(os.environ.get("HARMONY_LIVE_COMPANION"), "live")\n'
                  'class LiveHealth(TestCase):\n    def test_health(self): pass\n'
                  '    def test_unrelated(self): pass\n')
        proof = {"AC1": ["LiveHealth.test_health"]}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "tests").mkdir()
            (root / "tests" / "test_widget.py").write_text(source)
            settings = self.bound(proof)
            plan = task_evidence.derive({"acceptance_criteria": ["The running service reports a healthy status."]},
                                        settings, root)
            self.assertEqual(plan["gaps"], [])
            self.assertNotIn("criterion_tests", plan["checks"][0])
            live = plan["live_checks"][0]
            self.assertTrue(live["required"])
            self.assertEqual(live["criterion_tests"], proof)
            outcome, why = self.classify(live, "test_unrelated (m.LiveHealth) ... ok\n\nRan 1 test in 0.1s\n\nOK\n")
            self.assertEqual(outcome, "missing")
            self.assertIn("LiveHealth.test_health", why)
            ordinary = task_evidence.derive({"acceptance_criteria": ["The result is a positive number."]}, settings, root)
            self.assertIn("no source run exercises", " ".join(ordinary["gaps"]))

    def test_async_source_method_supplies_its_explicit_binding(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "tests").mkdir()
            (root / "tests" / "test_widget.py").write_text(
                "import unittest\nclass Api(unittest.IsolatedAsyncioTestCase):\n"
                "    async def test_result(self): pass\n")
            proof = {"AC1": ["Api.test_result"]}
            plan = task_evidence.derive({"acceptance_criteria": ["The result is positive."]}, self.bound(proof), root)
            self.assertEqual(plan["gaps"], [])
            self.assertEqual(plan["checks"][0]["criterion_tests"], proof)

    def test_a_bound_browser_test_proves_the_interaction_only_by_passing(self):
        # A test named for what the criterion does is no proof by itself: only the profile's binding makes it one.
        self.assertTrue(any("binds no browser test" in g for g in self.served(self.INTERACTION, self.INSPECT)["gaps"]))
        plan = self.served(self.INTERACTION, self.INSPECT, self.bound({"AC1": ["InspectPanel.test_inspect_survives_refresh"]}))
        self.assertEqual(plan["gaps"], [])
        check = plan["checks"][0]
        self.assertEqual(check["browser_tests"], ["InspectPanel"])
        self.assertEqual(check["criterion_tests"], {"AC1": ["InspectPanel.test_inspect_survives_refresh"]})
        self.assertEqual(plan["requirements"][0]["behaviour"],
                         [{"criterion": "AC1", "text": self.INTERACTION, "proof": "browser",
                           "tests": ["InspectPanel.test_inspect_survives_refresh"], "live": []}])
        passed = "test_inspect_survives_refresh (m.InspectPanel) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        skipped = ("test_inspect_survives_refresh (m.InspectPanel) ... skipped 'jsdom required'\n\n"
                   "Ran 1 test in 0.1s\n\nOK (skipped=1)\n")
        other = "test_card_colours (m.InspectPanel) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"  # same class, other test
        self.assertEqual(self.classify(check, passed)[0], "passed")
        self.assertNotEqual(self.classify(check, skipped)[0], "passed")
        state, why = self.classify(check, other)
        self.assertEqual(state, "missing")
        self.assertIn("did not pass: InspectPanel.test_inspect_survives_refresh", why)

    QUEUE_FILTER = "clicking a queue filter in the browser UI preserves its selection across refresh"
    QUEUE_SUITE = ('@unittest.skipUnless(JSDOM, "jsdom required")\nclass Browser(TestCase):\n'
                   '    def test_queue_heading(self): pass\n'
                   '    def test_filter_selection_survives_refresh(self): pass\n')

    def test_a_test_sharing_a_word_with_the_criterion_is_no_proof_of_it(self):
        """Review F's reproduction: Browser.test_queue_heading passing was taken as proof of clicking a queue filter
        and preserving its selection across refresh, because both name the queue."""
        unbound = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE)
        self.assertNotIn("criterion_tests", unbound["checks"][0])
        self.assertTrue(any("binds no browser test" in g and '{"AC1": ["Class.test_method"]}' in g
                            for g in unbound["gaps"]), unbound["gaps"])
        plan = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE,
                           self.bound({"AC1": ["Browser.test_filter_selection_survives_refresh"]}))
        self.assertEqual(plan["gaps"], [])
        check = plan["checks"][0]
        heading_only = ("test_queue_heading (m.Browser) ... ok\ntest_filter_selection_survives_refresh (m.Browser) ... "
                        "skipped 'jsdom required'\n\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n")
        self.assertNotEqual(self.classify(check, heading_only)[0], "passed")
        failing = ("test_queue_heading (m.Browser) ... ok\ntest_filter_selection_survives_refresh (m.Browser) ... FAIL\n"
                   "\n======\nFAIL: test_filter_selection_survives_refresh (m.Browser)\nAssertionError\n\n"
                   "Ran 2 tests in 0.1s\n\nFAILED (failures=1)\n")
        self.assertEqual(self.classify(check, failing)[0], "failed")
        both = ("test_queue_heading (m.Browser) ... ok\ntest_filter_selection_survives_refresh (m.Browser) ... ok\n\n"
                "Ran 2 tests in 0.1s\n\nOK\n")
        self.assertEqual(self.classify(check, both)[0], "passed")
        # Binding the heading test instead is the profile's own explicit claim, never inferred from a shared word.
        wrong = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE, self.bound({"AC1": ["Browser.test_queue_heading"]}))
        self.assertEqual(wrong["checks"][0]["criterion_tests"], {"AC1": ["Browser.test_queue_heading"]})

    def test_a_binding_that_names_an_unknown_criterion_or_test_fails_closed(self):
        for proves, expected in (({"AC2": ["Browser.test_queue_heading"]}, "binds AC2, which this task does not have"),
                                 ({"AC1": ["Browser.test_missing"]}, "Browser.test_missing, which it does not define"),
                                 ({"AC1": ["Other.test_queue_heading"]}, "which it does not define")):
            with self.subTest(proves):
                plan = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE, self.bound(proves))
                self.assertTrue(any(expected in g for g in plan["gaps"]), plan["gaps"])
                self.assertNotIn("criterion_tests", plan["checks"][0])
        unguarded = 'class Plain(TestCase):\n    def test_filter(self): pass\n' + GUARDED_PAGE
        plan = self.served(self.QUEUE_FILTER, unguarded, self.bound({"AC1": ["Plain.test_filter"]}))
        self.assertTrue(any("Plain.test_filter, which is no browser test" in g for g in plan["gaps"]), plan["gaps"])
        for malformed in ({"AC1": ["test_filter"]}, {"AC1": []}, {"criterion": ["Plain.test_filter"]},
                          {"AC0": ["Plain.test_filter"]}, {"AC1": "Plain.test_filter"}):
            with self.subTest(malformed), self.assertRaises(te.ExecutionError):
                self.bound(malformed)

    def creating(self, proves: dict, creates: list, *, jsdom: bool = True) -> dict:
        """The delivered settings binding tests the approved implementation is to create (the suite's creates)."""
        validation = te.validation_shape({"test_suites": [{**PROFILE["test_suites"][0], "proves": proves,
                                                           "creates": creates}], **({"jsdom_path": "/x"} if jsdom else {})})
        return {**self.DELIVERED, "validation": validation}

    NEW_PROOF = "Browser.test_filter_selection_is_kept"

    def test_a_proof_test_the_implementation_creates_is_no_gap_but_must_exist_and_pass(self):
        undeclared = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE, self.bound({"AC1": [self.NEW_PROOF]}))
        self.assertTrue(any(f"{self.NEW_PROOF}, which it does not define" in g and "creates" in g
                            for g in undeclared["gaps"]), undeclared["gaps"])
        self.assertNotIn("pending_tests", undeclared)
        plan = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE, self.creating({"AC1": [self.NEW_PROOF]},
                                                                               [self.NEW_PROOF]))
        self.assertEqual(plan["gaps"], [])
        self.assertEqual(plan["pending_tests"], [{"criterion": "AC1", "text": self.QUEUE_FILTER,
                                                  "check": "tests/test_widget.py", "tests": [self.NEW_PROOF],
                                                  "proof": "browser"}])
        self.assertTrue(task_evidence.still_to_create(plan))
        check = plan["checks"][0]
        self.assertEqual((check["criterion_tests"], check["created_tests"], check["browser"]),
                         ({"AC1": [self.NEW_PROOF]}, [self.NEW_PROOF], True))
        # Final verification is unchanged: the run must show the created test passing whole.
        absent = "test_queue_heading (m.Browser) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        state, why = self.classify(check, absent)
        self.assertEqual(state, "failed")  # unwritten work goes to correction, never to a validation retry
        self.assertIn(f"was to create for AC1 does not exist: {self.NEW_PROOF}", why)
        skipped = ("test_queue_heading (m.Browser) ... ok\ntest_filter_selection_is_kept (m.Browser) ... skipped "
                   "'jsdom required'\n\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n")
        self.assertEqual(self.classify(check, skipped)[0], "missing")
        ran = ("test_queue_heading (m.Browser) ... ok\ntest_filter_selection_is_kept (m.Browser) ... ok\n\n"
               "Ran 2 tests in 0.1s\n\nOK\n")
        self.assertEqual(self.classify(check, ran)[0], "passed")
        self.assertIn(f"- AC1: {self.NEW_PROOF} (tests/test_widget.py)",
                      task_evidence.prompt_note("writer", plan, {}, Path("/nonexistent")))
        # Once it exists the plan derived again identifies it from its source like any other bound test.
        written = self.served(self.QUEUE_FILTER, self.QUEUE_SUITE + "    def test_filter_selection_is_kept(self): pass\n",
                              self.creating({"AC1": [self.NEW_PROOF]}, [self.NEW_PROOF]))
        self.assertEqual(written["gaps"], [])
        self.assertFalse(task_evidence.still_to_create(written))
        self.assertNotIn("created_tests", written["checks"][0])
        self.assertEqual(written["checks"][0]["criterion_tests"], {"AC1": [self.NEW_PROOF]})
        # Created as no browser test, its binding fails closed exactly as an existing one does.
        plain = self.served(self.QUEUE_FILTER, GUARDED_PAGE + "class Plain(TestCase):\n    def test_kept(self): pass\n",
                            self.creating({"AC1": ["Plain.test_kept"]}, ["Plain.test_kept"]))
        self.assertTrue(any("Plain.test_kept, which is no browser test" in g for g in plain["gaps"]), plain["gaps"])
        for bad in ([], ["Browser.test_unbound"], "Browser.test_filter_selection_is_kept"):
            with self.subTest(bad), self.assertRaises(te.ExecutionError):
                self.creating({"AC1": [self.NEW_PROOF]}, bad)

    def test_missing_infrastructure_stays_a_gap_apart_from_the_tests_the_implementation_creates(self):
        settings = self.creating({"AC1": [self.NEW_PROOF]}, [self.NEW_PROOF], jsdom=False)
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_widget.py").write_text(self.QUEUE_SUITE)
            ticket = {"title": "Companion UI queue filter", "acceptance_criteria": [self.QUEUE_FILTER]}
            found = task_evidence.feasibility(ticket, settings, Path(root))
            plan = task_evidence.derive(ticket, settings, Path(root))
        self.assertEqual(found["infrastructure"], plan["gaps"])
        self.assertTrue(any("has no jsdom_path" in g for g in found["infrastructure"]), found)
        self.assertEqual([p["tests"] for p in found["implementation_tests"]], [[self.NEW_PROOF]])
        self.assertIsNone(task_evidence.feasibility(ticket, {"validation": None}, Path("/nonexistent")))

    def test_a_backend_proof_test_the_implementation_creates_is_kept_and_no_unrelated_pass_satisfies_it(self):
        criterion = "a stale revision is rejected with a conflict"  # ordinary: no browser or runtime behaviour
        api = "class Api(TestCase):\n    def test_existing(self): pass\n"
        proof = "Api.test_rejects_stale_revision"

        def derive(suite: str) -> dict:
            validation = te.validation_shape({"test_suites": [{**PROFILE["test_suites"][0], "proves": {"AC1": [proof]},
                                                               "creates": [proof]}]})
            with tempfile.TemporaryDirectory() as root:
                (Path(root) / "tests").mkdir()
                (Path(root) / "tests" / "test_widget.py").write_text(suite)
                ticket = {"title": "Reject stale revisions", "acceptance_criteria": [criterion]}
                self.assertFalse(te.ui_change(ticket))
                return task_evidence.derive(ticket, {"validation": validation}, Path(root))

        plan = derive(api)
        self.assertEqual(plan["gaps"], [])
        self.assertEqual(plan["pending_tests"], [{"criterion": "AC1", "text": criterion, "check": "tests/test_widget.py",
                                                  "tests": [proof], "proof": "source"}])
        check = plan["checks"][0]
        self.assertEqual((check["criterion_tests"], check["created_tests"], check["browser"]),
                         ({"AC1": [proof]}, [proof], False))
        self.assertTrue(task_evidence.still_to_create(plan))
        # An unrelated passing test never satisfies the declared proof: unwritten, it goes to correction.
        unrelated = "test_existing (m.Api) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        state, why = self.classify(check, unrelated)
        self.assertEqual(state, "failed")
        self.assertIn(f"was to create for AC1 does not exist: {proof}", why)
        ran = "test_existing (m.Api) ... ok\ntest_rejects_stale_revision (m.Api) ... ok\n\nRan 2 tests in 0.1s\n\nOK\n"
        self.assertEqual(self.classify(check, ran)[0], "passed")
        # Once it exists the obligation stays: the plan derived again still requires that exact test to pass.
        written = derive(api + "    def test_rejects_stale_revision(self): pass\n")
        self.assertEqual(written["gaps"], [])
        self.assertNotIn("pending_tests", written)
        self.assertEqual(written["checks"][0]["criterion_tests"], {"AC1": [proof]})
        skipped = ("test_existing (m.Api) ... ok\ntest_rejects_stale_revision (m.Api) ... skipped 'later'\n\n"
                   "Ran 2 tests in 0.1s\n\nOK (skipped=1)\n")
        self.assertNotEqual(self.classify(written["checks"][0], skipped)[0], "passed")
        self.assertNotEqual(self.classify(written["checks"][0], unrelated)[0], "passed")
        # A declared proof in a live-gated class is no source proof: that is missing infrastructure.
        guard = f'@unittest.skipUnless(os.environ.get("{task_evidence.LIVE_ENV}"), "live")\n'
        gated = derive(guard + api + "    def test_rejects_stale_revision(self): pass\n")
        self.assertTrue(any("no source run exercises" in g for g in gated["gaps"]), gated["gaps"])

    def test_a_width_proof_test_the_implementation_creates_is_pending_where_the_viewport_infrastructure_exists(self):
        """Review 3 of 114-w1: a declared future mobile proof was reported as missing infrastructure although the
        suite already set a viewport, and only adding that declared test cleared the gap."""
        criterion = "the queue panel stacks into one column on mobile"  # a width, not a served UI change
        proof = "Widths.test_panel_stacks_on_mobile"
        infrastructure = 'VIEW = {"viewport": (390, 844)}\n'
        widths = "class Widths(TestCase):\n    def test_queue_heading(self): pass\n"

        def derive(suite: str, *, creates: bool = True) -> tuple[dict, dict]:
            validation = te.validation_shape({"test_suites": [{**PROFILE["test_suites"][0], "proves": {"AC1": [proof]},
                                                               **({"creates": [proof]} if creates else {})}]})
            with tempfile.TemporaryDirectory() as root:
                (Path(root) / "tests").mkdir()
                (Path(root) / "tests" / "test_widget.py").write_text(suite)
                ticket = {"title": "Stack the queue panel", "acceptance_criteria": [criterion]}
                self.assertFalse(te.ui_change(ticket))
                settings = {"validation": validation}
                return (task_evidence.derive(ticket, settings, Path(root)),
                        task_evidence.feasibility(ticket, settings, Path(root)))

        plan, found = derive(infrastructure + widths)
        self.assertEqual(plan["gaps"], [])
        self.assertEqual(found["infrastructure"], [])
        self.assertEqual(plan["pending_tests"], [{"criterion": "AC1", "text": criterion, "check": "tests/test_widget.py",
                                                  "tests": [proof], "proof": "viewport"}])
        self.assertEqual(found["implementation_tests"], plan["pending_tests"])
        check = plan["checks"][0]
        self.assertEqual((check["requires"], check["widths"], check["created_tests"], check["criterion_tests"]),
                         (["viewport"], ["narrow"], [proof], {"AC1": [proof]}))
        # Final width verification is unchanged: the created test itself must pass at that width.
        absent = "test_queue_heading (m.Widths) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        state, why = self.classify(check, absent)
        self.assertEqual(state, "failed")
        self.assertIn(f"was to create for AC1 does not exist: {proof}", why)
        other_width = ("test_queue_heading (m.Widths) ... ok\ntest_heading_on_narrow (m.Widths) ... ok\n\n"
                       "Ran 2 tests in 0.1s\n\nOK\n")
        self.assertEqual(self.classify(check, other_width)[0], "failed")  # another narrow test never stands in
        skipped = ("test_panel_stacks_on_mobile (m.Widths) ... skipped 'headless Chrome not available'\n\n"
                   "Ran 1 test in 0.1s\n\nOK (skipped=1)\n")
        self.assertEqual(self.classify(check, skipped)[0], "missing")
        ran = "test_panel_stacks_on_mobile (m.Widths) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        self.assertEqual(self.classify(check, ran)[0], "passed")
        # Once it exists the plan derived again covers that width from the source, and still binds the test.
        written, _ = derive(infrastructure + widths + "    def test_panel_stacks_on_mobile(self): pass\n")
        self.assertEqual(written["gaps"], [])
        self.assertNotIn("pending_tests", written)
        self.assertEqual((written["checks"][0]["widths"], written["checks"][0]["criterion_tests"]),
                         (["narrow"], {"AC1": [proof]}))
        # A suite that sets no viewport lacks the infrastructure: the declared test is named apart, never a cover.
        bare, found = derive(widths)
        self.assertTrue(any("narrow viewport evidence" in g for g in bare["gaps"]), bare["gaps"])
        self.assertEqual(found["infrastructure"], bare["gaps"])
        self.assertEqual([p["tests"] for p in found["implementation_tests"]], [[proof]])
        # Undeclared, nothing is pending: the width stays uncovered, as before.
        undeclared, _ = derive(infrastructure + widths, creates=False)
        self.assertTrue(any("narrow viewport evidence" in g for g in undeclared["gaps"]), undeclared["gaps"])
        self.assertNotIn("pending_tests", undeclared)

    def test_a_live_proof_test_the_implementation_creates_belongs_to_an_existing_live_class(self):
        criterion = "clicking Inspect in the browser UI of the actual Companion shows the task"
        guard = f'@unittest.skipUnless(os.environ.get("{task_evidence.LIVE_ENV}"), "live")\n'
        suite = guard + 'class LiveInspect(TestCase):\n    def test_health_endpoint(self): pass\n'
        plan = self.served(criterion, suite, self.creating({"AC1": ["LiveInspect.test_clicking_inspect"]},
                                                           ["LiveInspect.test_clicking_inspect"]))
        self.assertFalse(any("binding" in g or "binds no test of a live class" in g for g in plan["gaps"]), plan)
        live = plan["live_checks"][0]
        self.assertEqual((live["criterion_tests"], live["created_tests"]),
                         ({"AC1": ["LiveInspect.test_clicking_inspect"]}, ["LiveInspect.test_clicking_inspect"]))
        self.assertEqual([p["proof"] for p in plan["pending_tests"]], ["live"])
        # A live class that does not exist yet is verification infrastructure, never implementation-owned proof.
        missing = self.served(criterion, suite, self.creating({"AC1": ["LiveNew.test_clicking_inspect"]},
                                                              ["LiveNew.test_clicking_inspect"]))
        self.assertTrue(any("binds no test of a live class" in g for g in missing["gaps"]), missing["gaps"])

    def test_an_inherited_bound_test_is_named_by_the_class_that_runs_it(self):
        suite = ('class Base(TestCase):\n    def test_filter_survives_refresh(self): pass\n'
                 '@unittest.skipUnless(JSDOM, "jsdom required")\nclass Page(Base):\n    pass\n')
        plan = self.served(self.QUEUE_FILTER, suite, self.bound({"AC1": ["Page.test_filter_survives_refresh"]}))
        self.assertEqual(plan["gaps"], [])
        ran = "test_filter_survives_refresh (m.Page.test_filter_survives_refresh) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
        self.assertEqual(self.classify(plan["checks"][0], ran)[0], "passed")

    def test_a_mixed_layout_and_persistence_criterion_is_behaviour_not_visual(self):
        for mixed in ("the browser layout and the chosen filter persist across a reload",
                      "the UI layout keeps the saved column widths", "the browser layout holds and remembers the panel"):
            with self.subTest(mixed):
                plan = self.served(mixed, "# uses jsdom\n")
                self.assertTrue(any("served rendering exercises no interaction" in g for g in plan["gaps"]), plan)

    def test_a_purely_visual_criterion_of_a_served_change_is_proved_by_its_served_rendering(self):
        plan = self.served("the browser layout holds at desktop and narrow widths", "# uses jsdom\n")
        self.assertEqual(plan["gaps"], [])

    def test_an_interaction_on_the_actual_companion_is_proved_only_by_its_bound_live_test(self):
        criterion = "clicking Inspect in the browser UI of the actual Companion shows the task"
        guard = f'@unittest.skipUnless(os.environ.get("{task_evidence.LIVE_ENV}"), "live")\n'
        suite = guard + ('class LiveInspect(TestCase):\n    def test_clicking_inspect(self): pass\n'
                         '    def test_health_endpoint(self): pass\n')
        unbound = self.served(criterion, suite)  # a live class named for it is still no proof without the binding
        self.assertTrue(unbound["live_checks"][0]["required"])
        self.assertNotIn("criteria", unbound["live_checks"][0])
        self.assertTrue(any("served rendering exercises no interaction" in g for g in unbound["gaps"]), unbound["gaps"])
        plan = self.served(criterion, suite, self.bound({"AC1": ["LiveInspect.test_clicking_inspect"]}))
        live = plan["live_checks"][0]
        self.assertEqual((live["required"], live["criteria"], live["criterion_tests"], live["proof_version"]),
                         (True, ["AC1"], {"AC1": ["LiveInspect.test_clicking_inspect"]}, task_evidence.PROOF_VERSION))
        self.assertNotEqual(live["sha"], unbound["live_checks"][0]["sha"])  # the binding is part of the check
        self.assertFalse(any("served rendering exercises no interaction" in g or "binding" in g for g in plan["gaps"]),
                         plan["gaps"])
        self.assertNotIn("criterion_tests", plan["checks"][0])  # a live test proves no jsdom run
        health_only = ("test_health_endpoint (m.LiveInspect) ... ok\n\nRan 1 test in 0.1s\n\nOK\n")
        state, why = self.classify(live, health_only)  # the live class's other test passing proves nothing of it
        self.assertEqual(state, "missing")
        self.assertIn("LiveInspect.test_clicking_inspect", why)
        ran = ("test_clicking_inspect (m.LiveInspect) ... ok\ntest_health_endpoint (m.LiveInspect) ... ok\n\n"
               "Ran 2 tests in 0.1s\n\nOK\n")
        self.assertEqual(self.classify(live, ran)[0], "passed")

    ON_RUNTIME = "clicking Inspect in the browser UI of the actual Companion keeps the selected task after a refresh"
    SOURCE_AND_LIVE = ('@unittest.skipUnless(JSDOM, "jsdom required")\nclass InspectPanel(TestCase):\n'
                       '    def test_inspect_survives_refresh(self): pass\n'
                       f'@unittest.skipUnless(os.environ.get("{task_evidence.LIVE_ENV}"), "live")\n'
                       'class LiveInspect(TestCase):\n    def test_inspect_survives_refresh(self): pass\n')

    def test_an_actual_runtime_interaction_is_never_proved_by_a_source_binding_alone(self):
        """Review G's probe: an interaction on the actual Companion cleared preflight with a source browser binding
        and no live check at all."""
        source_only = ('@unittest.skipUnless(JSDOM, "jsdom required")\nclass InspectPanel(TestCase):\n'
                       '    def test_inspect_survives_refresh(self): pass\n')
        plan = self.served(self.ON_RUNTIME, source_only, self.bound({"AC1": ["InspectPanel.test_inspect_survives_refresh"]}))
        self.assertEqual(plan["live_checks"], [])
        self.assertTrue(any("actual-runtime evidence (AC1" in g and "live class" in g for g in plan["gaps"]), plan["gaps"])
        # A live class present but only the source test bound: still no proof on the actual runtime.
        plan = self.served(self.ON_RUNTIME, self.SOURCE_AND_LIVE,
                           self.bound({"AC1": ["InspectPanel.test_inspect_survives_refresh"]}))
        self.assertTrue(plan["live_checks"][0]["required"])
        self.assertNotIn("criteria", plan["live_checks"][0])
        self.assertTrue(any("actual-runtime evidence (AC1" in g for g in plan["gaps"]), plan["gaps"])
        # Bound to the live method (the source one may stay bound too, and then must pass as well): proved.
        plan = self.served(self.ON_RUNTIME, self.SOURCE_AND_LIVE, self.bound({"AC1": [
            "InspectPanel.test_inspect_survives_refresh", "LiveInspect.test_inspect_survives_refresh"]}))
        self.assertFalse(any("AC1" in g for g in plan["gaps"]), plan["gaps"])
        self.assertEqual(plan["live_checks"][0]["criterion_tests"], {"AC1": ["LiveInspect.test_inspect_survives_refresh"]})
        self.assertEqual(plan["checks"][0]["criterion_tests"], {"AC1": ["InspectPanel.test_inspect_survives_refresh"]})
        self.assertEqual(plan["requirements"][0]["behaviour"][0]["proof"], "live")

    def test_an_actual_runtime_interaction_that_names_no_browser_still_needs_a_bound_live_test(self):
        criterion = "Record before/after first-open and refresh timings on the actual Companion"
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_widget.py").write_text(
                f'@unittest.skipUnless(os.environ.get("{task_evidence.LIVE_ENV}"), "live")\n'
                'class LiveTiming(TestCase):\n    def test_open(self): pass\n    def test_health(self): pass\n')
            ticket = {"title": "Faster loading", "acceptance_criteria": [criterion]}
            unbound = task_evidence.derive(ticket, self.DELIVERED, Path(root))
            bound = task_evidence.derive(ticket, self.bound({"AC1": ["LiveTiming.test_open"]}), Path(root))
        self.assertTrue(any("actual-runtime evidence (AC1" in g for g in unbound["gaps"]), unbound["gaps"])
        self.assertFalse(any("AC1" in g for g in bound["gaps"]), bound["gaps"])
        live = bound["live_checks"][0]
        self.assertEqual(live["criterion_tests"], {"AC1": ["LiveTiming.test_open"]})
        self.assertEqual(self.classify(live, "test_health (m.LiveTiming) ... ok\n\nRan 1 test in 0.1s\n\nOK\n")[0],
                         "missing")
        # A purely visual check of the actual runtime is not an interaction: served rendering stays its proof.
        visual = task_evidence.derive({"title": "Companion UI", "acceptance_criteria": [
            "the actual Companion layout holds at desktop and narrow widths in the browser"]}, self.DELIVERED, Path("/nonexistent"))
        self.assertFalse(any("actual-runtime evidence" in g for g in visual["gaps"]), visual["gaps"])

    def test_criteria_that_share_their_first_200_characters_keep_separate_proof(self):
        """Review G's probe: two criteria alike in their first 200 characters overwrote each other's binding, so AC1's
        test was dropped and the plan reported no gap."""
        head = "clicking a queue filter in the browser UI " + "x" * 200
        first, second = head + " keeps the filter", head + " clears the filter"
        self.assertEqual(first[:200], second[:200])
        suite = ('@unittest.skipUnless(JSDOM, "jsdom required")\nclass Browser(TestCase):\n'
                 '    def test_keeps(self): pass\n    def test_clears(self): pass\n')
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_widget.py").write_text(suite)
            ticket = {"title": "Companion UI queue filter", "acceptance_criteria": [first, second]}
            only_second = task_evidence.derive(ticket, self.bound({"AC2": ["Browser.test_clears"]}), Path(root))
            both = task_evidence.derive(ticket, self.bound({"AC1": ["Browser.test_keeps"], "AC2": ["Browser.test_clears"]}),
                                        Path(root))
        self.assertTrue(any("browser evidence (AC1:" in g for g in only_second["gaps"]), only_second["gaps"])
        check = both["checks"][0]
        self.assertEqual(both["gaps"], [])
        self.assertEqual(check["criterion_tests"], {"AC1": ["Browser.test_keeps"], "AC2": ["Browser.test_clears"]})
        self.assertEqual([(b["criterion"], b["tests"]) for b in both["requirements"][0]["behaviour"]],
                         [("AC1", ["Browser.test_keeps"]), ("AC2", ["Browser.test_clears"])])
        self.assertNotEqual(check["sha"], only_second["checks"][0]["sha"])  # each binding is part of the check
        keeps_only = "test_keeps (m.Browser) ... ok\ntest_clears (m.Browser) ... FAIL\n\nRan 2 tests in 0.1s\n\nFAILED (failures=1)\n"
        self.assertEqual(self.classify(check, keeps_only)[0], "failed")
        clears_skipped = ("test_keeps (m.Browser) ... ok\ntest_clears (m.Browser) ... skipped 'jsdom required'\n\n"
                          "Ran 2 tests in 0.1s\n\nOK (skipped=1)\n")
        self.assertEqual(self.classify(check, clears_skipped)[0], "missing")
        state, why = self.classify(check, "test_keeps (m.Browser) ... ok\n\nRan 1 test in 0.1s\n\nOK\n")  # AC2's never ran
        self.assertEqual(state, "missing")
        self.assertIn("bound to AC2 did not pass: Browser.test_clears", why)

    def test_a_plan_or_pass_from_an_earlier_proof_rule_is_derived_and_collected_again(self):
        """Review G's probe: a stored pre-G behavioural plan with proven_by stayed current on resume."""
        plan = self.served(self.INTERACTION, self.INSPECT, self.bound({"AC1": ["InspectPanel.test_inspect_survives_refresh"]}))
        self.assertFalse(task_evidence.plan_outdated(plan))
        legacy = copy.deepcopy(plan)  # as F stored it: text-keyed proof decided by shared words, no version
        legacy.pop("proof_version")
        check = legacy["checks"][0]
        check.pop("proof_version")
        check["criterion_tests"] = {self.INTERACTION: ["InspectPanel"]}
        self.assertTrue(task_evidence.plan_outdated(legacy))
        pre_f = copy.deepcopy(legacy)  # before F: proven_by and no behavioural proof at all
        pre_f["checks"][0].pop("criterion_tests")
        pre_f["requirements"][0].pop("behaviour")
        self.assertTrue(task_evidence.plan_outdated(pre_f))
        live_legacy = {"live_criteria": ["timings on the actual Companion"], "requirements": [], "checks": [],
                       "live_checks": [{"id": "x::LiveTiming", "required": True, "criteria": ["timings on the actual"]}]}
        self.assertTrue(task_evidence.plan_outdated(live_legacy))
        # A plan with no browser or actual-runtime criterion has no behavioural proof to redo.
        self.assertFalse(task_evidence.plan_outdated({"browser_criteria": [], "live_criteria": [], "checks": [],
                                                      "live_checks": [], "requirements": []}))
        # While the legacy plan is still stored, its recorded pass reads stale, never current.
        record = {"id": check["id"], "state": "passed", "why": "OK", "check_sha": check["sha"], "fingerprint": "f"}
        rows = task_evidence.account(legacy, {check["id"]: record}, lambda: "f")
        self.assertEqual(rows[0]["state"], "stale")
        self.assertIn("earlier evidence rule", rows[0]["why"])
        self.assertEqual(task_evidence.account(plan, {check["id"]: {**record, "check_sha": plan["checks"][0]["sha"]}},
                                               lambda: "f")[0]["state"], "passed")


class DerivedEvidence(unittest.TestCase):
    """Source-suite requirements of a change that is not a served UI change (whose widths verify_served proves)."""

    def setUp(self):
        patcher = mock.patch.object(te, "ui_change", lambda ticket: False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def derive(self, criterion: str, suite: str, **validation) -> dict:
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_widget.py").write_text(suite)
            settings = {"validation": {**PROFILE, **validation}}
            return task_evidence.derive({"acceptance_criteria": [criterion]}, settings, Path(root))

    def test_a_narrow_viewport_criterion_needs_a_suite_that_sets_one(self):
        self.assertTrue(self.derive("works at desktop and narrow widths", "# plain\n")["gaps"])
        self.assertEqual(self.derive("works at desktop and narrow widths", BOTH_WIDTHS)["gaps"], [])

    def test_a_mere_mention_of_a_viewport_is_not_coverage(self):
        for suite in ('# NARROW viewport\n', 'NARROW = 390\ndef test_narrow(self): pass\n',
                      'assertIn(\'<meta name="viewport">\', page)\ndef test_narrow_and_desktop(self): pass\n'):
            with self.subTest(suite):
                plan = self.derive("works at desktop and narrow widths", suite)
                self.assertTrue(plan["gaps"])
                self.assertNotIn("requires", plan["checks"][0])

    def test_each_named_width_needs_its_own_test(self):
        desktop_only = 'steps = [{"viewport": WIDE}]\ndef test_layout_at_desktop(self): pass\n'
        plan = self.derive("works at desktop and narrow widths", desktop_only)
        self.assertIn("narrow viewport", plan["gaps"][0])
        self.assertEqual(plan["checks"][0]["widths"], ["desktop"])
        self.assertEqual(self.derive("works on desktop", desktop_only)["gaps"], [])
        self.assertTrue(self.derive("responsive layout", desktop_only)["gaps"])  # no width named: all of them
        self.assertEqual(self.derive("works on mobile", 'x = {"viewport": S}\ndef test_narrow(self): pass\n')["gaps"], [])

    def test_two_suites_may_cover_the_two_widths_between_them(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests/test_a.py").write_text('x = {"viewport": W}\ndef test_desktop(self): pass\n')
            (Path(root) / "tests/test_b.py").write_text('x = {"viewport": S}\ndef test_narrow(self): pass\n')
            settings = {"validation": {"test_suites": [{"directory": "tests", "pattern": f"test_{n}.py"} for n in "ab"]}}
            plan = task_evidence.derive({"acceptance_criteria": ["desktop and narrow"]}, settings, Path(root))
        self.assertEqual(plan["gaps"], [])
        self.assertEqual([c["widths"] for c in plan["checks"]], [["desktop"], ["narrow"]])

    def viewport_state(self, output: str) -> tuple[str, str]:
        plan = self.derive("works at desktop and narrow widths", BOTH_WIDTHS)
        state, why, _, _ = task_evidence._classify(plan["checks"][0], {"exit_code": 0, "output": output, "error": None})
        return state, why

    def test_both_widths_passing_are_complete(self):
        output = "test_at_desktop (m.T) ... ok\ntest_at_narrow (m.T) ... ok\n\nRan 2 tests in 0.1s\n\nOK\n"
        self.assertEqual(self.viewport_state(output)[0], "passed")
        printed = "test_at_desktop (m.T) ... ok\ntest_at_narrow (m.T)\nA docstring ... noise\nok\n\nRan 2 tests in 0.1s\n\nOK\n"
        self.assertEqual(self.viewport_state(printed)[0], "passed")

    def test_a_narrow_check_that_never_ran_or_skipped_stays_incomplete(self):
        tail = "\n\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n"
        cases = {
            "only desktop ran": ("test_at_desktop (m.T) ... ok\n\nRan 1 test in 0.1s\n\nOK\n", "no narrow"),
            "a reason naming no browser": ("test_at_desktop (m.T) ... ok\ntest_at_narrow (m.T) ... skipped 'flag off'" + tail,
                                           "narrow viewport checks were skipped"),
            "the reason names the width": ("test_at_desktop (m.T) ... ok\ntest_other (m.T) ... skipped 'narrow is off'" + tail,
                                           "viewport checks were skipped"),
            "a skipped subtest still ends ok": ("test_at_desktop (m.T) ... ok\ntest_at_narrow (m.T) ... \n"
                                                "  test_at_narrow (m.T) [narrow] ... skipped 'flag off'\nok" + tail,
                                                "narrow viewport checks were skipped"),
            "no verbose lines at all": ("..\n\nRan 2 tests in 0.1s\n\nOK\n", "no desktop"),
        }
        for name, (output, expected) in cases.items():
            with self.subTest(name):
                state, why = self.viewport_state(output)
                self.assertEqual(state, "missing", why)
                self.assertIn(expected, why)

    def test_an_optional_live_skip_does_not_hide_or_invent_a_width(self):
        live = "test_live_at_narrow (m.T) ... skipped 'set HARMONY_LIVE_COMPANION=http://127.0.0.1:8766'\n"
        ran = "test_at_desktop (m.T) ... ok\ntest_at_narrow (m.T) ... ok\n"
        self.assertEqual(self.viewport_state(ran + live + "\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n")[0], "passed")
        state, why = self.viewport_state("test_at_desktop (m.T) ... ok\n" + live + "\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n")
        self.assertEqual(state, "missing", why)
        self.assertIn("no narrow", why)

    def test_real_unittest_output_proves_widths_only_for_tests_that_passed(self):
        """The real runner's lines, so the parsing is not only of what these tests imagine it prints."""
        source = ('x = {"viewport": 1}\nimport unittest\nclass T(unittest.TestCase):\n'
                  '    def test_at_desktop(self):\n        "A docstring"\n        print("noise")\n'
                  '    def test_at_narrow(self):\n        with self.subTest("narrow"):\n            self.skipTest("flag off")\n')
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            suite = Path(root) / "tests/test_widget.py"
            suite.write_text(source)
            plan = task_evidence.derive({"acceptance_criteria": ["desktop and narrow"]}, {"validation": PROFILE}, Path(root))
            self.assertEqual(plan["gaps"], [])
            ran = task_evidence.run_suite({"command": plan["checks"][0]["command"], "project_root": root})
            state, why, _, _ = task_evidence._classify(plan["checks"][0], ran)
            self.assertEqual(state, "missing", ran["output"])
            self.assertIn("narrow viewport checks were skipped", why)
            suite.write_text(source.replace('self.skipTest("flag off")', "pass"))
            ran = task_evidence.run_suite({"command": plan["checks"][0]["command"], "project_root": root})
            self.assertEqual(task_evidence._classify(plan["checks"][0], ran)[0], "passed", ran["output"])

    def test_a_required_browser_check_is_not_passed_by_a_generic_skip(self):
        plan = self.derive("the browser shows it", GUARDED_PAGE, jsdom_path="/x")
        tail = "\n\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n"
        generic = "test_page (m.Page) ... ok\ntest_x (m.T) ... skipped 'flag off'" + tail
        state, why, _, _ = task_evidence._classify(plan["checks"][0], {"exit_code": 0, "output": generic})
        self.assertEqual(state, "missing", why)
        self.assertIn("flag off", why)
        optional = "test_page (m.Page) ... ok\ntest_x (m.T) ... skipped 'set HARMONY_LIVE_COMPANION=u'" + tail
        self.assertEqual(task_evidence._classify(plan["checks"][0], {"exit_code": 0, "output": optional})[0], "passed")

    def test_a_skipped_live_test_that_supplies_the_browser_evidence_is_not_exempt(self):
        source = ('@skipUnless(ui.CHROME and os.environ.get("HARMONY_LIVE_COMPANION"), "set HARMONY_LIVE_COMPANION=u")\n'
                  "class LiveCompanion(Base):\n    def test_it(self): pass\n"
                  "class Unit(TestCase):\n    def test_unit(self): pass\n")
        self.assertTrue(self.derive("the browser shows it", source, jsdom_path="/x")["gaps"])  # nothing bound
        plan = self.derive("the browser shows it", source, jsdom_path="/x",
                           test_suites=[{**PROFILE["test_suites"][0], "proves": {"AC1": ["LiveCompanion.test_it"]}}])
        self.assertEqual(plan["gaps"], [])
        self.assertEqual(plan["checks"][0]["browser_tests"], ["LiveCompanion"])
        self.assertEqual(plan["checks"][0]["criterion_tests"], {"AC1": ["LiveCompanion.test_it"]})
        output = ("test_it (m.LiveCompanion.test_it) ... skipped 'set HARMONY_LIVE_COMPANION=u'\n"
                  "test_unit (m.Unit.test_unit) ... ok\n\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n")
        state, why, _, _ = task_evidence._classify(plan["checks"][0], {"exit_code": 0, "output": output})
        self.assertEqual(state, "missing", why)
        self.assertIn("browser checks were skipped: LiveCompanion.test_it", why)
        ran = "test_it (m.LiveCompanion.test_it) ... ok\ntest_unit (m.Unit.test_unit) ... ok\n\nRan 2 tests in 0.1s\n\nOK\n"
        self.assertEqual(task_evidence._classify(plan["checks"][0], {"exit_code": 0, "output": ran})[0], "passed")

    def test_only_a_passing_identified_test_proves_a_browser_requirement(self):
        plan = self.derive("the browser shows it", GUARDED_PAGE, jsdom_path="/x")
        one = "\n\nRan 1 test in 0.1s\n\nOK\n"
        cases = {"unrelated tests only": "test_x (m.T) ... ok" + one, "no verbose lines": "." + one,
                 "a skipped subtest": "test_page (m.Page) ... \n  test_page (m.Page) [a] ... skipped 'set "
                                      "HARMONY_LIVE_COMPANION=u'\nok\n\nRan 1 test in 0.1s\n\nOK (skipped=1)\n"}
        for name, output in cases.items():
            with self.subTest(name):
                self.assertEqual(task_evidence._classify(plan["checks"][0], {"exit_code": 0, "output": output})[0], "missing")
        self.assertEqual(task_evidence._browser_evidence(plan["checks"][0], "test_page (m.Page) ... ok" + one),
                         ["Page.test_page"])

    def test_what_identifies_a_browser_test(self):
        method = "class T(TestCase):\n    @unittest.skipIf(not JSDOM, 'x')\n    def test_page(self): pass\n    def test_u(self): pass\n"
        self.assertEqual(self.derive("the browser shows it", method, jsdom_path="/x")["checks"][0]["browser_tests"],
                         ["T.test_page"])
        subclass = GUARDED_PAGE + "class More(Page):\n    def test_more(self): pass\n"
        self.assertEqual(self.derive("the browser shows it", subclass, jsdom_path="/x")["checks"][0]["browser_tests"],
                         ["More", "Page"])
        for source in ("# jsdom\ndef test_it(self): pass\n", 'x = {"jsdom_path": "y"}\nclass T(TestCase):\n    def test_it(self): pass\n',
                       "@skipUnless(FLAG, 'flag off')\nclass T(TestCase):\n    def test_it(self): pass\n# chrome\n", "not python ( # jsdom"):
            with self.subTest(source):
                plan = self.derive("the browser shows it", source, jsdom_path="/x")
                self.assertTrue(plan["gaps"])
                self.assertNotIn("browser_tests", plan["checks"][0])

    def test_harmonys_own_browser_suites_are_identified(self):
        here = Path(__file__).resolve().parent
        names = ("readiness", "kickoff", "ui", "placement", "lock", "journey")
        patterns = ("test_task_readiness.py", "test_task_kickoff.py", "test_companion_ui.py", "test_approval_placement.py",
                    "test_execution_lock_order.py", "test_preparation_journey.py")
        suites = [{"directory": here.name, "pattern": p} for p in patterns]
        # Behaviour is proved only by an explicitly bound real test, never by the suite's other browser tests.
        suites[5]["proves"] = {"AC1": ["JourneyPage.test_preparation_shows_saved_definition_and_read_only_execution_terms"]}
        settings = {"validation": te.validation_shape({"jsdom_path": "/x", "test_suites": suites})}
        plan = task_evidence.derive({"acceptance_criteria": ["the browser shows it"]}, settings, here.parent)
        self.assertEqual(plan["gaps"], [])
        self.assertEqual(plan["requirements"][0]["behaviour"][0]["tests"],
                         ["JourneyPage.test_preparation_shows_saved_definition_and_read_only_execution_terms"])
        found = dict(zip(names, (c.get("browser_tests", []) for c in plan["checks"])))
        self.assertIn("PreparationPage", found["readiness"])
        self.assertIn("JourneyPage", found["journey"])
        self.assertIn("LiveCompanion", found["journey"])
        self.assertTrue(found["ui"] and found["placement"])
        self.assertEqual(found["lock"], [])  # it only mentions jsdom in a fixture
        self.assertTrue(plan["checks"][4]["browser"])  # so its browser skips still count

    def test_a_suite_that_only_mentions_a_browser_keeps_its_skips_counted(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests/test_a.py").write_text(GUARDED_PAGE)
            (Path(root) / "tests/test_b.py").write_text("# jsdom\n")
            settings = {"validation": {"jsdom_path": "/x", "test_suites": [
                {"directory": "tests", "pattern": "test_a.py", "proves": {"AC1": ["Page.test_page"]}},
                {"directory": "tests", "pattern": "test_b.py"}]}}
            plan = task_evidence.derive({"acceptance_criteria": ["the browser shows it"]}, settings, Path(root))
        self.assertEqual(plan["gaps"], [])
        self.assertEqual(plan["requirements"][0]["proven_by"], ["tests/test_a.py"])
        output = "test_x (m.T) ... ok\ntest_y (m.T) ... skipped 'jsdom required'\n\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n"
        self.assertEqual(task_evidence._classify(plan["checks"][1], {"exit_code": 0, "output": output})[0], "missing")

    def test_a_stored_plan_from_before_identification_is_derived_again(self):
        self.assertTrue(task_evidence.plan_outdated({"requirements": [{"kind": "browser", "checks": ["c"]}]}))
        self.assertTrue(task_evidence.plan_outdated({"browser_criteria": ["the browser shows it"], "checks": []}))
        self.assertFalse(task_evidence.plan_outdated(self.derive("the browser shows it", GUARDED_PAGE, jsdom_path="/x")))
        self.assertFalse(task_evidence.plan_outdated({"requirements": [{"kind": "viewport", "checks": ["c"]}]}))
        self.assertFalse(task_evidence.plan_outdated({"browser_criteria": [], "checks": []}))

    def test_real_unittest_output_for_a_live_only_browser_test_stays_incomplete(self):
        source = ('import os, unittest\nCHROME = True\n'
                  '@unittest.skipUnless(CHROME and os.environ.get("HARMONY_LIVE_COMPANION_UNSET"), "set HARMONY_LIVE_COMPANION=u")\n'
                  "class LiveCompanion(unittest.TestCase):\n    def test_it(self): pass\n"
                  "class Unit(unittest.TestCase):\n    def test_unit(self): pass\n")
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests/test_widget.py").write_text(source)
            plan = task_evidence.derive({"acceptance_criteria": ["the browser shows it"]},
                                        {"validation": {**PROFILE, "jsdom_path": "/x"}}, Path(root))
            ran = task_evidence.run_suite({"command": plan["checks"][0]["command"], "project_root": root})
        state, why, _, _ = task_evidence._classify(plan["checks"][0], ran)
        self.assertEqual(state, "missing", ran["output"])
        self.assertIn("LiveCompanion.test_it", why)


WIDGET_PASS = "test_widget (m.T) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"


class RuntimeEvidence(unittest.TestCase):
    """A source-suite pass is bound to the runtime it ran on (interpreter, jsdom, browser, harmony.json) as well."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "tests").mkdir()
        (self.root / "tests/test_widget.py").write_text("def test_widget(self): pass\n")
        self.settings = {"validation": PROFILE}
        self.plan = task_evidence.derive({"acceptance_criteria": ["the widget works"]}, self.settings, self.root)
        self.board = types.SimpleNamespace(project_root=self.root, workflow=self.root / ".workflow")
        self.runtime, self.runs = "runtime-1", []
        self.during_run = lambda: None
        for name, value in (("RUNTIME", lambda root, settings: self.runtime), ("FINGERPRINT", lambda root: "tree"),
                            ("RUN_SUITE", self.run_suite)):
            patcher = mock.patch.object(task_evidence, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_suite(self, spec):
        self.runs.append(spec)
        self.during_run()
        return {"exit_code": 0, "output": WIDGET_PASS, "error": None}

    def collect(self, known=None):
        return task_evidence.collect(self.board, 5, "5-w1", self.plan, self.settings, known or {}, lock_fd=None, now="t")

    def test_a_pass_records_its_runtime_and_is_reused_while_it_is_the_same(self):
        first = self.collect()
        record = first["results"]["tests/test_widget.py"]
        self.assertEqual((record["state"], record["runtime"], record["failure_class"]), ("passed", "runtime-1", None))
        self.assertEqual(self.collect(first["results"])["reused"], ["tests/test_widget.py"])
        self.assertEqual(len(self.runs), 1)

    def test_another_runtime_invalidates_a_pass(self):
        known = self.collect()["results"]
        self.runtime = "runtime-2"
        collected = self.collect(known)
        self.assertEqual((collected["reused"], len(self.runs)), ([], 2))
        self.assertEqual(collected["results"]["tests/test_widget.py"]["runtime"], "runtime-2")

    def test_a_runtime_change_during_validation_proves_nothing(self):
        def change():
            self.runtime = "runtime-2"
        self.during_run = change
        collected = self.collect()
        record = collected["missing"][0]
        self.assertEqual(record["failure_class"], "runtime_environment")
        self.assertIn("runtime changed", record["why"])
        self.assertEqual(task_evidence.missing_class(collected["missing"]), "runtime_environment")

    def test_results_show_a_pass_from_another_runtime_as_stale(self):
        known = self.collect()["results"]
        runtime = lambda: self.runtime
        self.assertEqual(task_evidence.account(self.plan, known, lambda: "tree", runtime)[0]["state"], "passed")
        self.runtime = "runtime-2"
        row = task_evidence.account(self.plan, known, lambda: "tree", runtime)[0]
        self.assertEqual(row["state"], "stale")
        self.assertIn("earlier runtime", row["why"])
        self.assertEqual(task_evidence.current_records(self.plan, known, "tree", runtime()), [])
        self.assertEqual(len(task_evidence.current_records(self.plan, known, "tree")), 1)  # unnamed: as before

    def test_the_runtime_identity_follows_the_configuration_and_jsdom(self):
        identity = task_evidence.runtime_identity.__wrapped__ if hasattr(task_evidence.runtime_identity, "__wrapped__") \
            else task_evidence.runtime_identity
        modules = self.root / "node_modules"
        (modules / "jsdom").mkdir(parents=True)
        (modules / "jsdom/package.json").write_text('{"version": "1"}')
        settings = {"validation": {**PROFILE, "jsdom_path": str(modules)}}
        first = identity(self.root, settings)
        self.assertEqual(identity(self.root, settings), first)
        (self.root / "harmony.json").write_text('{"execution": {}}')
        second = identity(self.root, settings)
        self.assertNotEqual(second, first)
        (self.root / "harmony.json").write_text('{"execution": {"roles": {"reviewer": {"model": "different"}}}}')
        self.assertEqual(identity(self.root, settings), second)
        (modules / "jsdom/package.json").write_text('{"version": "2"}')
        self.assertNotEqual(identity(self.root, settings), second)

    def executable(self, path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)
        return path

    def test_the_runtime_identity_is_the_interpreter_the_suite_subprocess_resolves(self):
        one, two = self.executable(self.root / "bin1/python3"), self.executable(self.root / "bin2/python3")
        with mock.patch.dict(task_evidence.os.environ, {"PATH": str(one.parent)}):
            first = task_evidence.runtime_identity(self.root, self.settings)
            self.assertIsNotNone(first)
            self.assertEqual(task_evidence.runtime_identity(self.root, self.settings), first)
        with mock.patch.dict(task_evidence.os.environ, {"PATH": str(two.parent)}):
            self.assertNotEqual(task_evidence.runtime_identity(self.root, self.settings), first)
        with mock.patch.dict(task_evidence.os.environ, {"PATH": str(one.parent)}):
            self.executable(one, "#!/bin/sh\n# replaced in place\nexit 0\n")  # the same path, another executable
            self.assertNotEqual(task_evidence.runtime_identity(self.root, self.settings), first)

    def test_the_runtime_identity_is_the_browser_the_checks_select(self):
        chrome_one, chrome_two = self.executable(self.root / "c1/chrome"), self.executable(self.root / "c2/chrome")
        python = self.executable(self.root / "bin/python3")
        with mock.patch.dict(task_evidence.os.environ, {"PATH": str(python.parent),
                                                        "HARMONY_CHROME_PATH": str(chrome_one)}):
            first = task_evidence.runtime_identity(self.root, self.settings)
            self.executable(chrome_one, "#!/bin/sh\n# another build\nexit 0\n")
            rebuilt = task_evidence.runtime_identity(self.root, self.settings)
        self.assertNotEqual(rebuilt, first)
        with mock.patch.dict(task_evidence.os.environ, {"PATH": str(python.parent),
                                                        "HARMONY_CHROME_PATH": str(chrome_two)}):
            self.assertNotIn(task_evidence.runtime_identity(self.root, self.settings), (first, rebuilt))

    def test_relative_executables_resolve_from_the_suites_working_directory_not_the_coordinators(self):
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        self.executable(Path(elsewhere.name) / "bin/python3")  # what the coordinator's own directory would find
        self.executable(Path(elsewhere.name) / "tools/chrome")
        cwd = Path.cwd()
        task_evidence.os.chdir(elsewhere.name)
        self.addCleanup(task_evidence.os.chdir, cwd)
        with mock.patch.dict(task_evidence.os.environ, {"PATH": "bin", "HARMONY_CHROME_PATH": "tools/chrome"}):
            self.assertIsNone(task_evidence.runtime_identity(self.root, self.settings))  # the project has neither
            python = self.executable(self.root / "bin/python3")
            first = task_evidence.runtime_identity(self.root, self.settings)
            self.assertIsNotNone(first)
            self.executable(Path(elsewhere.name) / "bin/python3", "#!/bin/sh\n# the coordinator's changed\nexit 0\n")
            self.assertEqual(task_evidence.runtime_identity(self.root, self.settings), first)
            self.executable(python, "#!/bin/sh\n# the suite's changed\nexit 0\n")
            second = task_evidence.runtime_identity(self.root, self.settings)
            self.assertNotEqual(second, first)
            chrome = self.executable(self.root / "tools/chrome")  # now the suite's relative browser exists
            third = task_evidence.runtime_identity(self.root, self.settings)
            self.assertNotEqual(third, second)
            self.executable(chrome, "#!/bin/sh\n# rebuilt\nexit 0\n")
            self.assertNotEqual(task_evidence.runtime_identity(self.root, self.settings), third)
        self.assertEqual(task_evidence._which("python3", {"PATH": "bin"}, str(self.root)), str(self.root / "bin/python3"))
        self.assertEqual(task_evidence._which("./bin/python3", {"PATH": ""}, str(self.root)),
                         str(self.root / "bin/python3"))

    def test_an_interpreter_that_cannot_be_identified_proves_nothing_and_reuses_nothing(self):
        with mock.patch.dict(task_evidence.os.environ, {"PATH": str(self.root / "nowhere")}):
            self.assertIsNone(task_evidence.runtime_identity(self.root, self.settings))
        known = self.collect()["results"]
        self.runtime = None
        collected = self.collect(known)
        self.assertEqual(collected["reused"], [])
        record = collected["missing"][0]
        self.assertEqual(record["failure_class"], "runtime_environment")
        self.assertIn("cannot be identified", record["why"])
        self.assertEqual(task_evidence.account(self.plan, known, lambda: "tree", lambda: None)[0]["state"], "stale")


# Task #109: token-budgeted stage handoffs (context_budget), on fixed cases and through the production worker.
class BudgetedHandoffCases(unittest.TestCase):
    def case(self, name: str, role: str, provider: str = "claude") -> dict:
        return context_budget.measure_case(name, role, provider)

    def test_fixed_case_estimates_measure_the_budgeted_handoff_against_the_default_prompt_without_a_process(self):
        # #112 made the validation-command dedup and the checkpoint delivery the default prompt's, so the baseline
        # here is that default: the experiment's estimate now shows only what budgeting itself adds or saves, and is
        # reported signed, never assumed to shrink.
        with mock.patch("subprocess.run", side_effect=AssertionError("no process")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("no process")), \
                mock.patch.object(te, "recorder_invoke", side_effect=AssertionError("no model call")):
            rows = context_budget.cases()
        table = "\n".join(f"{r['model']} {r['role']} {r['case']}: {r['baseline_tokens']} -> {r['prompt_tokens']} "
                          f"({r['reduction_percent']}%)" for r in rows)
        self.assertEqual({(r["model"], r["role"]) for r in rows},
                         {(m, s) for m in ("claude-opus-5-5", "gpt-6.1-sol") for s in context_budget.ROLES})
        for role in ("reviewer", "correction"):
            for model in ("claude-opus-5-5", "gpt-6.1-sol"):
                mine = [r for r in rows if r["role"] == role and r["model"] == model]
                self.assertEqual(len(mine), len(context_budget.FIXED_CASES))
                for row in mine:
                    self.assertIsInstance(row["reduction_percent"], (int, float), table)
                    self.assertEqual(row["reduction_percent"] < 0, row["prompt_tokens"] > row["baseline_tokens"], table)
                    self.assertIn("no model call", row["estimate"])
        for name in context_budget.FIXED_CASES:
            built = context_budget.case_prompts(name, "reviewer", "claude")
            # Both sides carry the same default phase context once; budgeting adds no second checkpoint.
            status = ("Task checkpoint: unreadable (" if name == "missing_context"  # its board refuses the read
                      else "Writer's checkpoint handoff (revision")
            for text in (built["baseline"], built["budgeted"]):
                self.assertEqual(text.count(status), 1, name)
            self.assertIn(context_budget.COMMAND_PREFIX + "harmony/task-board/tests -p <check>", built["budgeted"])
        # Estimates never establish the target: only paired provider input does, and there is none here.
        self.assertIsNone(context_budget.pair([])["target"]["met"])
        self.assertTrue(context_budget.pair([])["target"]["status"].startswith("unestablished"))

    def test_required_context_survives_every_case_and_stage(self):
        ticket, settings = context_budget._case_ticket()
        commands = [te.validation_command(s) for s in settings["validation"]["test_suites"]]
        for name in context_budget.FIXED_CASES:
            for role in context_budget.ROLES:
                prompt = self.case(name, role)["prompt"]
                where = f"{name}/{role}"
                for text in [ticket["scope"]["summary"], *ticket["scope"]["in_scope"], *ticket["scope"]["out_of_scope"],
                             *ticket["acceptance_criteria"], "HARMONY_JSDOM_PATH", "Complete on demand",
                             *ticket["evidence_refs"]]:  # the ticket's evidence reaches every stage
                    self.assertIn(text, prompt, where)
                self.assertIn("docs/fixed-case-plan.md (missing; do not rely on it)" if name != "missing_context"
                              else "docs/fixed-case-plan.md (status unknown)", prompt, where)
                # Every check stays named and exactly reconstructible from the one legend line.
                for command in commands:
                    pattern = command.rsplit(" -p ", 1)[1]
                    self.assertIn(pattern, prompt, where)
                    if command not in prompt:
                        self.assertIn(context_budget.COMMAND_PREFIX + "harmony/task-board/tests -p <check>", prompt)
                if role == "reviewer":
                    self.assertIn(te.VERDICT_MARK, prompt)
                    self.assertIn("only a human can decide it", prompt)
                    self.assertIn("Do not repeat them", prompt)
                    self.assertIn(".workflow/executions/900/", prompt)  # where every log is
                else:
                    self.assertIn("Work only in this checkout", prompt)
                if role == "correction":
                    review = context_budget.fixed_case(name, role)["review"]
                    for finding in review.get("findings") or []:
                        self.assertIn(f"- {finding['criterion']}: {finding['summary']}", prompt, where)
                    self.assertIn(review["evidence"], prompt, where)
                    self.assertIn("Correct them.", prompt)

    def test_the_independent_reviewer_gets_the_writer_handoff_only_as_unverified_claims(self):
        # #112 adapted this deliberate exclusion: the reviewer gets the handoff's decisions, changes, files and
        # questions labelled as the author's unverified claims, from the default phase context, and the budgeted
        # handoff adds no checkpoint of its own. Independence is the label and the instruction, not ignorance.
        decision = "Clip at the limit and keep the log paths"
        for name in context_budget.FIXED_CASES:
            prompt = self.case(name, "reviewer")["prompt"]
            if name == "missing_context":
                self.assertNotIn(decision, prompt)
                self.assertIn("Task checkpoint: unreadable (", prompt)
            else:
                self.assertEqual(prompt.count(decision), 1, name)
                self.assertEqual(prompt.count("Writer's checkpoint handoff (revision 4): the author's own unverified "
                                              "claims. Inspect the change yourself"), 1, name)
                self.assertLess(prompt.index("unverified claims"), prompt.index(decision), name)
            self.assertNotIn("Task checkpoint handoff", prompt)  # never the writer's own framing
            self.assertIn(context_budget.DIFF_POINTER, prompt)
            # The ticket's evidence reaches the reviewer; the handoff's own references only as labelled claims.
            self.assertIn("Ticket evidence: " + context_budget.CASE_SPEC, prompt)
            self.assertLess(prompt.index("Ticket evidence: "), prompt.index("You are an independent reviewer"))
        self.assertIn(decision, self.case("typical", "correction")["prompt"])
        self.assertIn(decision, self.case("typical", "writer")["prompt"])

    def test_a_pending_live_check_keeps_its_structured_id_when_the_prose_is_clipped(self):
        check = context_budget.LIVE_CHECK
        case = self.case("mixed_verdict", "correction")
        self.assertIn("review_summary", case["trimmed"])  # the prose that named the check was clipped
        self.assertNotIn("Pending live check: " + check, case["prompt"])
        self.assertIn(f"- AC3: The live timing result is not collected yet. (live check: {check})", case["prompt"])
        self.assertIn("- AC2: clip_summary drops the log paths it was given whenever it clips the text.\n",
                      case["prompt"])
        # The baseline is unchanged: its prose is whole, so the check is named there.
        self.assertIn("Pending live check: " + check, case["baseline"])
        self.assertNotIn("(live check:", case["baseline"])

    def test_an_oversized_log_is_recorded_by_production_and_every_log_stays_named(self):
        review = context_budget.fixed_case("oversized_log", "correction")["review"]
        logs = [f".workflow/executions/900/900-w1-validate-test_case_{i}.log" for i in range(8)]
        # The production writer recorded it: the summary is the one it always wrote, cut at its limit, and `logs`
        # and `checks` beside it keep every one whole.
        self.assertEqual(len(review["summary"]), task_evidence.MAX_REVIEW_SUMMARY)
        self.assertTrue(review["summary"].startswith("Validation failed before independent review; no reviewer ran."))
        self.assertEqual(review["logs"], logs)
        self.assertEqual(review["checks"], [f"harmony/task-board/tests/test_case_{i}.py" for i in range(8)])
        # What failed in each check is recorded structurally, so no summary limit can cut it.
        self.assertEqual([f["id"] for f in review["failures"]], review["checks"])
        self.assertEqual(len(review["failures"][0]["failing"]), 20)
        case = self.case("oversized_log", "correction")
        self.assertIn("review_summary", case["trimmed"])
        prompt = case["prompt"]
        names = ", ".join(f"test_logs_kept_0 (test_case_0.T0.test_logs_kept_0) (j={j})" for j in range(3))
        self.assertIn(f"Failed checks:\n- harmony/task-board/tests/test_case_0.py: FAILED (failures=110): {names}, "
                      f"and more in its log (log {logs[0]})\n", prompt)
        for i, log in enumerate(logs):
            self.assertIn(f"- harmony/task-board/tests/test_case_{i}.py: FAILED (failures=110): test_logs_kept_{i} ",
                          prompt)
            self.assertIn(log, prompt)
        self.assertIn("Validation failed before independent review", prompt)
        self.assertNotIn("(j=109)", prompt)  # the rest is in each log
        self.assertIn("more characters; complete text: " + review["evidence"], prompt)
        self.assertLess(case["prompt_tokens"], case["baseline_tokens"])

    def test_the_validation_writer_keeps_every_log_beside_its_unchanged_summary(self):
        with tempfile.TemporaryDirectory() as root:
            board = types.SimpleNamespace(workflow=Path(root) / ".workflow", project_root=root)
            failed = [{"id": f"t/test_{i}.py", "why": "FAILED; " + "FAIL: x; " * 600, "log": f"logs/w/{i}.log"}
                      for i in range(30)]
            ref = task_evidence.write_failure(board, 5, "5-w1-validate", failed, "now")
            doc = json.loads((Path(root) / ref).read_text())
            # The checkout the checks failed on is kept when they all ran on one, and read back for the correction.
            ran = json.loads((Path(root) / task_evidence.write_failure(
                board, 5, "5-w1-validate-b", [{**r, "fingerprint": "sha256:v"} for r in failed[:2]], "now"))
                .read_text())
            mixed = json.loads((Path(root) / task_evidence.write_failure(
                board, 5, "5-w1-validate-c", [{**failed[0], "fingerprint": "sha256:v"}, failed[1]], "now"))
                .read_text())
        self.assertNotIn("fingerprint", doc)
        self.assertNotIn("fingerprint", mixed)
        self.assertEqual(te.review_from_evidence(ran, "r")["fingerprint"], "sha256:v")
        # The summary is the one an unbudgeted correction always read, so the baseline is restored exactly; the
        # log paths a long summary cuts are kept whole in `logs`, and what failed in each check in `failures`.
        self.assertEqual(doc["summary"], ("Validation failed before independent review; no reviewer ran. "
                                          + task_evidence.describe(failed) + ". Full output: "
                                          + ", ".join(r["log"] for r in failed))[:task_evidence.MAX_REVIEW_SUMMARY])
        self.assertEqual(doc["logs"], [f"logs/w/{i}.log" for i in range(30)])
        read = te.review_from_evidence(doc, ref)
        baseline = te.build_prompt("correction", {"id": 5, "title": "t", "scope": {"summary": "s"}}, read)
        self.assertIn("An independent review found problems:\n" + doc["summary"] + "\nCorrect them.", baseline)
        self.assertNotIn("Failed checks:", baseline)
        self.assertEqual((read["logs"], read["checks"]), (doc["logs"], doc["checks"]))
        self.assertEqual([f["id"] for f in read["failures"]], doc["checks"])
        self.assertLessEqual(len(read["failures"][0]["why"]), task_evidence.MAX_FAILURE_WHY)
        # Each failed check is stated with what failed and its log, whatever the budget.
        handoff = context_budget.stage_handoff(context_budget._CaseBoard(None), 5, "correction", config={
            "context": {"budgets": {"correction": 0}}}, provider="claude", previous_review=read,
            changed=lambda _r: [])
        # A failed validation is matched to its checkout as a review is: unrecorded, changed or the same.
        self.assertIn("That failed validation cannot be matched to this checkout (the validated checkout and the "
                      "current checkout are not recorded)", handoff["note"])
        for judged, current, said in (("sha256:a", "sha256:b", "The checkout changed since that failed validation "
                                                                "ran; check each failed check against the current"),
                                      ("sha256:a", "sha256:a", None)):
            note = context_budget.stage_handoff(
                context_budget._CaseBoard(None), 5, "correction", config={}, provider="claude",
                previous_review=read, changed=lambda _r: [], reviewed_fingerprint=judged,
                current_fingerprint=current)["note"]
            self.assertNotIn("cannot be matched", note)
            if said:
                self.assertIn(said, note)
            else:
                self.assertNotIn("The checkout changed", note)
        for i in range(30):
            self.assertIn(f"- t/test_{i}.py: FAILED; FAIL: x; ", handoff["review_summary"])
            self.assertIn(f"(log logs/w/{i}.log)", handoff["review_summary"])
        self.assertIn("Review summary: omitted for this stage's context budget; complete: " + ref + ".",
                      handoff["review_summary"])
        # Older evidence without `failures` states what failed only in its prose: all of it is required then, however
        # long, so no failure detail the baseline gave is lost.
        legacy = {k: v for k, v in read.items() if k != "failures"}
        self.assertGreater(len(legacy["summary"]), 1500)
        handoff = context_budget.stage_handoff(context_budget._CaseBoard(None), 5, "correction", config={
            "context": {"budgets": {"correction": 0}}}, provider="claude", previous_review=legacy,
            changed=lambda _r: [])
        self.assertIn("Failed checks: t/test_0.py, ", handoff["review_summary"])
        self.assertIn(legacy["summary"], handoff["review_summary"])
        self.assertNotIn("review_summary", handoff["trimmed"] + handoff["omitted"])
        self.assertIn(f"more logs listed in {ref}", handoff["review_summary"])  # past MAX_LOGS: the evidence file

    def test_a_genuine_older_validation_record_with_no_logs_or_failures_still_points_to_every_log(self):
        # As the validation writer recorded it before #109 (task 102's record): no `logs`, no `failures`, and a
        # summary cut at its limit before it named the logs. Each check's log is still on disk beside it.
        checks = [f"harmony/task-board/tests/test_suite_{i}.py" for i in range(4)]
        folder = ".workflow/executions/5"
        ref = f"{folder}/5-w1-review-1-validate-2b6333a6.review.json"
        summary = ("Validation failed before independent review; no reviewer ran. "
                   + "; ".join(f"{c}: FAILED (failures=2); FAIL: " + "x" * 1000 for c in checks)
                   + ". Full output: " + ", ".join(f"{folder}/5-w1-validate-test_suite_{i}-aa.log"
                                                   for i in range(4)))[:task_evidence.MAX_REVIEW_SUMMARY]
        doc = {"run_id": "5-w1-review-1-validate-2b6333a6", "source": "validation", "verdict": "fail",
               "summary": summary, "checks": checks, "at": "2026-11-03T16:53:32Z"}
        self.assertFalse(context_budget.log_refs(summary))  # every log name was cut from the summary
        with tempfile.TemporaryDirectory() as root:
            evidence = Path(root) / ref
            evidence.parent.mkdir(parents=True)
            evidence.write_text(json.dumps(doc))
            # A passing suite can share the failed suite's basename. Its
            # legacy log name cannot establish which suite produced it.
            ambiguous = f"{folder}/5-w1-validate-test_suite_0-ffff.log"
            (Path(root) / ambiguous).write_text("OK\n")
            review = te.review_from_evidence(doc, ref)
            self.assertNotIn("logs", review)
            self.assertNotIn("failures", review)
            handoff = context_budget.stage_handoff(context_budget._CaseBoard(None, Path(root)), 5, "correction",
                                                   config={"context": {"budgets": {"correction": 0}}},
                                                   provider="claude", previous_review=review, changed=lambda _r: [])
        said = handoff["review_summary"]
        self.assertIn(summary, said)
        self.assertNotIn(ambiguous, said)
        self.assertIn(f"every validation log of that workflow: `{folder}/5-w1-validate-*.log`", said)
        self.assertNotIn("review_summary", handoff["trimmed"] + handoff["omitted"])
        # Past MAX_LOGS, the rest are pointed to by that pattern, never by an evidence file that lists none.
        many = [f"l/{i}.log" for i in range(context_budget.MAX_LOGS + 2)]
        self.assertIn("and 2 more logs: `p/*.log`", context_budget._sources(ref, many, "p/*.log"))

    def test_a_large_diff_names_a_bounded_list_and_points_to_the_rest(self):
        for role in ("reviewer", "correction"):
            case = self.case("large_diff", role)
            prompt = case["prompt"]
            # The file the requirements or findings name leads the list, whatever sorts before it.
            self.assertIn("Changed files (410): fixedcase/: summary.py, __init__.py; fixedcase/generated/: "
                          "module_000.py, module_001.py", prompt, role)
            self.assertEqual(prompt.count("fixedcase/generated/"), 1)  # the directory is said once
            self.assertIn(f"; and {410 - context_budget.MAX_CHANGED} more (`git status -uall`)", prompt)
            self.assertNotIn("module_399", prompt)
            # The budget left goes to the hunks they name: the seeded defect's own lines, never a generated module.
            self.assertIn("Relevant diff hunks:\nfixedcase/summary.py @@ -0,0 +1,8 @@\n", prompt, role)
            self.assertIn("+    return text[:limit]\n", prompt, role)
            self.assertNotIn("+VALUE = ", prompt)
            self.assertIn("diff_excerpts", case["trimmed"], role)  # the suites' hunks are in the complete diff
            self.assertIn(context_budget.DIFF_POINTER, prompt)
            # Neither a plain `git diff` alone nor `git diff HEAD`: staged and unstaged are retrieved apart.
            self.assertNotIn("git diff HEAD", prompt)
            self.assertIn("`git diff --cached` (staged)", prompt)
        # A change small enough to list whole is one read away: excerpts would only repeat it.
        self.assertNotIn("Relevant diff hunks", self.case("typical", "correction")["prompt"])
        # Long checkpoint prose and a long changed-file list never crowd the relevant hunks out of the budget.
        case = context_budget.fixed_case("large_diff", "correction")
        view = {**case["view"], "handoff": {**case["view"]["handoff"], "decisions": ["a long decision " * 40] * 8,
                                            "invariants": ["a long invariant " * 40] * 8}}
        paths = [f"fixedcase/generated/a_very_long_directory_name_{i:03}/module.py" for i in range(400)]
        handoff = context_budget.stage_handoff(
            context_budget._CaseBoard(view), 900, "correction", config={}, provider="claude",
            previous_review=case["review"], reviewed_fingerprint="a", current_fingerprint="a",
            changed=lambda _r: [context_budget.CASE_MODULE, *paths], ticket=case["ticket"],
            diff=lambda _r, _s: case["diff"])
        self.assertIn("Relevant diff hunks:\nfixedcase/summary.py @@ -0,0 +1,8 @@\n", handoff["note"])
        self.assertIn("+    return text[:limit]\n", handoff["note"])
        self.assertIn("checkpoint", handoff["trimmed"] + handoff["omitted"])

    def test_diff_hunks_are_selected_by_the_stage_terms(self):
        diff = ("diff --git a/a/other.py b/a/other.py\n--- a/a/other.py\n+++ b/a/other.py\n@@ -1 +1 @@\n-x\n+y\n"
                "diff --git a/img.png b/img.png\nGIT binary patch\nliteral 1\n"
                "diff --git a/b/core.py b/b/core.py\n--- a/b/core.py\n+++ b/b/core.py\n@@ -1 +1 @@\n-old\n"
                "+def keep_paths(): pass\n@@ -9 +9 @@\n-a\n+b\n")
        hunks = context_budget.diff_hunks(context_budget.STAGED_HEADER + diff)
        self.assertEqual([p for p, _ in hunks], ["a/other.py", "b/core.py", "b/core.py"])  # no binary patch
        terms = context_budget.relevance_terms(["keep_paths must hold in b/core.py", "a plain sentence"])
        self.assertEqual(terms, {"keep_paths", "b/core.py", "core.py"})
        text, shown, relevant = context_budget._excerpts(hunks, terms, 400)
        self.assertEqual((shown, relevant), (2, 2))
        self.assertLess(text.index("+def keep_paths"), text.index("+b\n"))  # most terms first
        self.assertNotIn("a/other.py", text)
        # The correction's terms come from its findings and the criteria they name, never the prose beside them.
        ticket = {"acceptance_criteria": ["Keep paths in b/core.py", "Second"]}
        review = {"summary": "prose names a/other.py", "findings": [
            {"kind": "code", "criterion": "AC1", "summary": "keep_paths drops them"}]}
        self.assertEqual(context_budget.stage_terms("correction", ticket, review, None),
                         {"keep_paths", "b/core.py", "core.py"})
        self.assertEqual(context_budget.by_relevance(["a/other.py", "b/core.py"], terms), ["b/core.py", "a/other.py"])

    def test_a_long_hunk_keeps_the_lines_that_name_the_stage_terms_wherever_they_are(self):
        filler = [f"+filler_line_{i:03} = {i}" for i in range(80)]
        hunk = "@@ -0,0 +1,82 @@\n" + "\n".join(filler) + "\n+def keep_paths(): pass\n+filler_tail = 1\n"
        terms = {"keep_paths"}
        text, shown, relevant = context_budget._excerpts([("b/core.py", hunk)], terms, 400)
        self.assertLessEqual(len(text), 400)
        self.assertIn("+def keep_paths(): pass", text)  # near the end, past any clip from the start
        self.assertIn("b/core.py @@ -0,0 +1,82 @@", text)
        self.assertRegex(text, r"… \[\d+ lines; the complete diff\]")
        self.assertEqual((shown, relevant), (1, 1))
        # Only when the lines naming the terms cannot all fit is the hunk counted as not shown: trimmed, never shown.
        many = "@@ -1 +1 @@\n" + "".join(f"+keep_paths_{i} = keep_paths({i})  # {'x' * 40}\n" for i in range(20))
        text, shown, relevant = context_budget._excerpts([("b/core.py", many)], terms, 400)
        self.assertLessEqual(len(text), 400)
        self.assertIn("+keep_paths_0 = ", text)
        self.assertEqual((shown, relevant), (0, 1))
        handoff_terms = {"keep_paths", "b/core.py", "core.py"}
        diff = "diff --git a/b/core.py b/b/core.py\n--- a/b/core.py\n+++ b/b/core.py\n" + hunk
        handoff = context_budget.stage_handoff(
            context_budget._CaseBoard(None), 900, "reviewer", config={}, provider="claude",
            changed=lambda _r: [f"x/f{i}.py" for i in range(20)] + ["b/core.py"],
            ticket={"acceptance_criteria": ["keep_paths in b/core.py keeps them"]},
            diff=lambda _r, _s: diff)
        self.assertTrue(handoff_terms <= context_budget.stage_terms(
            "reviewer", {"acceptance_criteria": ["keep_paths in b/core.py keeps them"]}, None, None))
        self.assertIn("+def keep_paths(): pass", handoff["note"])
        self.assertNotIn("diff_excerpts", handoff["trimmed"] + handoff["omitted"])

    def test_the_complete_diff_retrieves_staged_unstaged_and_untracked_contents(self):
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)

            def git(*args):
                subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@e",
                                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                               check=True, capture_output=True)
            git("init", "-q")
            (root / "kept.py").write_text("old\n")
            (root / "staged.py").write_text("before\n")
            (root / "reverted.py").write_text("original\n")
            git("add", ".")
            git("commit", "-q", "-m", "base")
            (root / "kept.py").write_text("unstaged change\n")
            (root / "staged.py").write_text("staged change\n")
            (root / "reverted.py").write_text("staged edit\n")
            git("add", "staged.py", "reverted.py")
            (root / "reverted.py").write_text("original\n")  # reversed in the working tree only: HEAD == tree
            for i in range(400):  # a large diff: every untracked file, whole
                (root / "gen").mkdir(exist_ok=True)
                (root / "gen" / f"module_{i:03}.py").write_text(f"VALUE = {i}\n")
            text = context_budget.complete_diff(root)
            paths = context_budget.changed_paths(root)
            with mock.patch("sys.stdout", new=__import__("io").StringIO()) as out:
                self.assertEqual(context_budget.main(["diff", "--project", str(root)]), 0)
            self.assertEqual(out.getvalue(), text)
        self.assertIn("+unstaged change", text)
        self.assertIn("+staged change", text)
        # The staged edit the working tree reverses is retrieved: `git diff HEAD` would show nothing for it.
        staged, unstaged = text.split(context_budget.UNSTAGED_HEADER)
        self.assertTrue(staged.startswith(context_budget.STAGED_HEADER))
        self.assertIn("+staged edit", staged)
        self.assertIn("-staged edit", unstaged)
        self.assertNotIn("+unstaged change", staged)
        for i in range(400):
            self.assertIn(f"+++ b/gen/module_{i:03}.py\n", text)
            self.assertIn(f"+VALUE = {i}\n", text)
        self.assertEqual(len(paths), 403)
        with tempfile.TemporaryDirectory() as bare:
            self.assertIsNone(context_budget.complete_diff(Path(bare)))  # not a checkout: unknown, never empty
        with tempfile.TemporaryDirectory() as fresh:  # nothing committed yet: what is staged still shows
            subprocess.run(["git", "-C", fresh, "init", "-q"], check=True, capture_output=True)
            (Path(fresh) / "first.py").write_text("first\n")
            subprocess.run(["git", "-C", fresh, "add", "first.py"], check=True, capture_output=True)
            self.assertIn("+first", context_budget.complete_diff(Path(fresh)))

    def test_a_changed_revision_is_said_and_the_ticket_and_graph_win(self):
        prompt = self.case("changed_revision", "correction")["prompt"]
        self.assertIn("The checkout changed since that review was made", prompt)
        # #112: the checkpoint's status is the default phase context's, in both modes.
        self.assertIn("The ticket or graph changed since this handoff was written (status, graph): the ticket, board "
                      "and graph win.", prompt)
        self.assertIn("the ticket, board and graph are authoritative and win over it", prompt)
        self.assertNotIn("The checkout changed", self.case("typical", "correction")["prompt"])

    def test_missing_context_is_reported_never_invented(self):
        prompt = self.case("missing_context", "correction")["prompt"]
        # The evidence path is named once, in the summary the notice refers to.
        self.assertIn("An independent review found problems:\nsee the review evidence: "
                      ".workflow/executions/900/gone.review.json", prompt)
        self.assertIn("The review's own evidence is missing or unreadable; the summary above is all", prompt)
        self.assertIn("Task checkpoint: unreadable (ValueError: checkpoint is missing its revision)", prompt)
        self.assertIn("task checkpoint get --task-id 900 --force --json", prompt)
        self.assertIn("Changed files: unknown", prompt)
        # The checkout the review judged is unrecorded: the review cannot be matched to this one, and that is said.
        self.assertIn("That review cannot be matched to this checkout (the reviewed checkout is not recorded)", prompt)
        self.assertNotIn("cannot be matched", self.case("typical", "correction")["prompt"])

    def test_a_missing_review_or_unmatched_checkout_is_always_said(self):
        board = context_budget._CaseBoard(None)
        review = {"summary": "s", "evidence": "r.json", "findings": [CODE]}

        def note(**kwargs):
            return context_budget.stage_handoff(board, 9, "correction", config={"context": {"budgets": {
                "correction": 0}}}, provider="claude", changed=lambda _r: [], **kwargs)["note"]
        self.assertIn("No review or failed validation could be found for this correction", note())
        self.assertIn("(the current checkout is not recorded)", note(previous_review=review, reviewed_fingerprint="a"))
        self.assertIn("(the reviewed checkout and the current checkout are not recorded)",
                      note(previous_review=review))
        self.assertIn("The checkout changed since that review",
                      note(previous_review=review, reviewed_fingerprint="a", current_fingerprint="b"))
        matched = note(previous_review=review, reviewed_fingerprint="a", current_fingerprint="a")
        self.assertNotIn("cannot be matched", matched)
        self.assertNotIn("The checkout changed", matched)
        self.assertNotIn("No review", matched)

    def test_required_notices_and_unbacked_review_prose_are_never_budgeted_away(self):
        board = context_budget._CaseBoard(None)
        prose = "The reviewer found " + "a distinct problem; " * 150  # no typed findings: the only statement
        handoff = context_budget.stage_handoff(board, 900, "correction", config={"context": {"budgets": {
            "correction": 0}}}, provider="claude", previous_review={"summary": prose, "evidence": "r.json",
                                                                    "missing": True},
                                               reviewed_fingerprint="a", current_fingerprint="b",
                                               changed=lambda _root: ["x.py"], diff=lambda _root, _select: "")
        self.assertTrue(handoff["review_summary"].startswith(prose))
        self.assertTrue(handoff["review_summary"].endswith(" Complete output: r.json."))
        self.assertIn("The review's own evidence is missing or unreadable;", handoff["note"])
        absent = context_budget.stage_handoff(board, 900, "correction", config={}, provider="claude",
                                              previous_review={"summary": "s", "missing": True}, changed=lambda _r: [])
        self.assertIn("missing or unreadable (none)", absent["note"])
        self.assertIn("The checkout changed since that review", handoff["note"])
        # An unreadable checkpoint is a required notice: no budget hides it.
        self.assertIn("Task checkpoint: unreadable (ValueError: checkpoint is missing its revision)", handoff["note"])
        self.assertEqual(handoff["omitted"], ["changed_files"])
        self.assertIn("Changed files: omitted for this stage's context budget; complete: "
                      + context_budget.DIFF_POINTER, handoff["note"])

    def test_an_absent_checkpoint_is_said_and_its_stale_fields_survive_any_budget(self):
        absent = context_budget._CaseBoard({"checkpoint": None, "handoff": {}})
        for role in ("writer", "correction"):
            note = context_budget.stage_handoff(absent, 7, role, config={}, provider="claude",
                                                changed=lambda _r: [])["note"]
            self.assertIn("Task checkpoint: none is recorded for this task yet", note, role)
        stale = context_budget._CaseBoard({"checkpoint": {"revision": 3}, "stale_since_handoff": ["status"],
                                           "handoff": {"decisions": ["d" * 900]}})
        handoff = context_budget.stage_handoff(stale, 7, "correction", config={"context": {"budgets": {
            "correction": 0}}}, provider="claude", changed=lambda _r: ["a.py"], diff=lambda _r, _s: "")
        self.assertIn("changed since this handoff was written: status", handoff["note"])
        self.assertEqual(handoff["omitted"], ["checkpoint", "changed_files"])
        self.assertNotIn("d" * 50, handoff["note"])

    def test_ticket_and_handoff_evidence_are_kept_apart_and_a_missing_one_is_always_said(self):
        evidence = [{"ref": "docs/plan.md", "status": "present"}, {"ref": "see PR 12", "status": "not-a-path"},
                    {"ref": "docs/gone.md", "status": "missing"}, {"ref": "logs/gone.log", "status": "missing"},
                    {"ref": "notes/handoff.md", "status": "present"}, {"ref": "commit abc", "status": "not-a-path"}]
        handoff_refs = ["logs/gone.log", "notes/handoff.md", "commit abc"]
        ticket = {"evidence_refs": ["docs/plan.md", "see PR 12", "docs/gone.md"]}
        own = "Ticket evidence: docs/plan.md, see PR 12 (not a file path), docs/gone.md (missing; do not rely on it)."
        views = {"checkpoint": {"checkpoint": {"revision": 2}, "stale_since_handoff": [],
                                "handoff": {"decisions": ["d"], "evidence_refs": handoff_refs}, "evidence": evidence},
                 "no checkpoint": {"checkpoint": None, "handoff": None, "evidence": evidence[:3]}}
        for label, view in views.items():
            for given in (ticket, None):  # without the ticket, its references are the view's that the handoff lacks
                for role in context_budget.ROLES:
                    def note(budget):
                        return context_budget.stage_handoff(
                            context_budget._CaseBoard(view), 7, role, config={"context": {"budgets": {role: budget}}},
                            provider="claude", changed=lambda _r: [], ticket=given)["note"]
                    roomy, tight = note(800), note(0)
                    where = (label, given is None, role)
                    # The ticket's own evidence reaches every stage, whatever the budget; a reference that is not a
                    # path is one to use, never a missing file.
                    self.assertIn(own, roomy, where)
                    self.assertIn(own, tight, where)
                    if role == "reviewer" or label == "no checkpoint":
                        for ref in handoff_refs:  # the writer's account never reaches the independent reviewer
                            self.assertNotIn(ref, roomy, where)
                        continue
                    missing = "Handoff evidence not available (do not rely on it): logs/gone.log (missing)."
                    self.assertIn(missing, roomy, where)
                    self.assertIn(missing, tight, where)  # required: no budget hides it
                    usable = "Handoff evidence: notes/handoff.md, commit abc (not a file path)"
                    self.assertIn(usable, roomy, where)
                    self.assertNotIn(usable, tight, where)  # optional, one read away
                    self.assertNotIn("commit abc (missing", roomy, where)
        # Without a readable checkpoint the ticket's references are still given, their statuses unknown.
        unread = context_budget.stage_handoff(context_budget._CaseBoard(None), 7, "reviewer", config={},
                                              provider="claude", changed=lambda _r: [], ticket=ticket)["note"]
        self.assertIn("Ticket evidence: docs/plan.md (status unknown)", unread)
        self.assertNotIn("task checkpoint", unread.lower())
        # The fixed cases carry each kind: the reviewer gets the ticket's, never the handoff's.
        correction, reviewer = (self.case("typical", role)["prompt"] for role in ("correction", "reviewer"))
        for prompt in (correction, reviewer):
            self.assertIn("docs/fixed-case-plan.md (missing; do not rely on it)", prompt)
            self.assertIn("PR #900 review thread (not a file path)", prompt)
        self.assertIn(context_budget.CASE_HANDOFF_NOTES, correction)
        self.assertIn("logs/writer-scratch.log (missing)", correction)
        # #112: the reviewer gets the handoff's references too, after the label that they are the writer's claims.
        self.assertEqual(reviewer.count(context_budget.CASE_HANDOFF_NOTES), 1)
        self.assertLess(reviewer.index("the author's own unverified claims"),
                        reviewer.index(context_budget.CASE_HANDOFF_NOTES))
        # Every ticket reference reaches the reviewer, however many: it has no other way to them.
        many = [f"docs/ref_{i}.md" for i in range(25)] + [f"PR {i}" for i in range(5)]
        crowded = {"checkpoint": None, "handoff": None, "evidence": [
            {"ref": r, "status": "present" if r.startswith("docs") else "unknown"} for r in many]}
        for budget in (0, 450):
            note = context_budget.stage_handoff(
                context_budget._CaseBoard(crowded), 7, "reviewer", config={"context": {"budgets": {
                    "reviewer": budget}}}, provider="claude", changed=lambda _r: [], ticket={"evidence_refs": many})[
                "note"]
            for ref in many:
                self.assertIn(ref, note, budget)
            self.assertNotIn("more on the ticket", note)

    def test_each_stage_budget_governs_its_optional_context(self):
        def prompt(role, budget, name="large_diff"):
            return context_budget.case_prompts(name, role, "claude", {"context": {"budgets": {role: budget}}})
        # The reviewer: its changed-file list is optional context its budget bounds.
        roomy, tight = prompt("reviewer", 450), prompt("reviewer", 0)
        self.assertIn("Changed files (410)", roomy["budgeted"])
        self.assertNotIn("Changed files (410)", tight["budgeted"])
        self.assertIn("Changed files: omitted for this stage's context budget", tight["budgeted"])
        self.assertEqual(tight["handoff"]["omitted"], ["diff_excerpts", "changed_files"])  # hunks are fitted first
        self.assertIn("Relevant diff hunks", roomy["budgeted"])
        self.assertNotIn("Relevant diff hunks", tight["budgeted"])
        self.assertLess(len(tight["budgeted"]), len(roomy["budgeted"]))
        # The correction: the review prose beside typed findings, and a failed validation's prose, are bounded too.
        for name, kept in (("typical", "- AC2: clip_summary drops the log paths it was given whenever it clips"),
                           ("oversized_log", "Failed checks:\n- harmony/task-board/tests/test_case_0.py: FAILED "
                                             "(failures=110): test_logs_kept_0 (test_case_0.T0.test_logs_kept_0) "
                                             "(j=0)")):
            roomy, tight = prompt("correction", 800, name), prompt("correction", 0, name)
            self.assertIn("review_summary", roomy["handoff"]["trimmed"], name)
            self.assertIn("review_summary", tight["handoff"]["omitted"], name)
            self.assertIn("Review summary: omitted for this stage's context budget; complete: "
                          + tight["case"]["review"]["evidence"], tight["budgeted"])
            self.assertIn(kept, tight["budgeted"], name)  # the required statement stays whole: what failed
            self.assertNotIn("loses the log paths it must keep", tight["budgeted"])
            self.assertNotIn("Validation failed before independent review", tight["budgeted"])
            self.assertIn("docs/fixed-case-plan.md (missing; do not rely on it)", tight["budgeted"], name)
            self.assertIn("logs/writer-scratch.log (missing)", tight["budgeted"], name)
            self.assertLess(len(tight["budgeted"]), len(roomy["budgeted"]), name)
        for log in tight["case"]["review"]["logs"]:  # every log stays one read away
            self.assertIn(log, tight["budgeted"])

    def test_a_resumed_correction_finds_the_fingerprint_its_review_judged(self):
        review = {"summary": "s", "run_ids": ["5-w1-review-1-abc"]}
        earlier = {"attempts": [{"role": "reviewer", "run_id": "5-w1-review-1-abc", "fingerprint": "tree-a"}]}
        unlimited = {"attempts": [{"role": "reviewer", "run_id": "5-w1-review-1-abc",
                                   "context": {"fingerprint": "tree-b"}}]}
        current = {"attempts": [{"role": "writer", "run_id": "5-w2-impl-1"}]}
        self.assertEqual(te.reviewed_fingerprint(review, [earlier, current]), "tree-a")
        self.assertEqual(te.reviewed_fingerprint(review, [unlimited, current]), "tree-b")  # recorded by the budget
        self.assertIsNone(te.reviewed_fingerprint(review, [current]))
        self.assertIsNone(te.reviewed_fingerprint({"summary": "s", "run_ids": ["5-w1-validate-x"]}, [
            {"attempts": [{"role": "validator", "run_id": "5-w1-validate-x"}]}]))

    def test_compacted_commands_reconstruct_exactly(self):
        commands = ["python3 -B -m unittest discover -s a/tests -p test_one.py",
                    "python3 -B -m unittest discover -s b/tests -p test_two.py"]
        note = ("\nchecks:\n" + "".join(f"- {c}: Ran 1 test OK (logs/x/{i}.log)\n" for i, c in enumerate(commands))
                + "After review, live checks:\n- a/tests/test_one.py::Live\n")
        compact = context_budget.compact_commands(note, commands)
        self.assertIn("- a/tests/test_one.py: Ran 1 test OK (0.log)\n- b/tests/test_two.py: Ran 1 test OK (1.log)\n"
                      "Each `D/P` runs as `python3 -B -m unittest discover -s D -p P` from the project root; "
                      "logs are in logs/x/.\nAfter review", compact)
        for command in commands:
            self.assertNotIn(command, compact)
        self.assertEqual(context_budget.compact_commands("- other command\n", commands), "- other command\n")

    def test_clip_cuts_at_a_boundary_and_names_the_source(self):
        text, cut = context_budget.clip("first part. " + "x" * 50, 30, "e.json")
        self.assertTrue(cut)
        self.assertTrue(text.startswith("first part."))
        self.assertIn("more characters; complete text: e.json]", text)
        self.assertEqual(context_budget.clip("short", 30, "e.json"), ("short", False))

    def test_the_optimization_is_disabled_by_default_and_only_an_explicit_opt_in_enables_it(self):
        # A disabled-by-default experiment: no setting, or budgets alone, leave the baseline; only `budgeted: true`.
        self.assertFalse(context_budget.enabled({}))
        self.assertFalse(context_budget.enabled(None))
        self.assertFalse(context_budget.enabled(te.parse_config({"execution": {"version": 1}})))
        opted = te.parse_config({"execution": {"version": 1, "context": {"budgeted": True}}})
        self.assertTrue(context_budget.enabled(opted))
        self.assertFalse(context_budget.enabled(te.parse_config({"execution": {
            "version": 1, "context": {"budgeted": False}}})))
        with mock.patch.dict(context_budget.os.environ, {context_budget.ENV: "off"}):
            self.assertFalse(context_budget.enabled(opted))  # the environment forces the baseline even then
        with mock.patch.dict(context_budget.os.environ, {context_budget.ENV: "on"}):
            self.assertFalse(context_budget.enabled({}))  # never enabled from outside the project's own setting
        parsed = te.parse_config({"execution": {"version": 1, "context": {"budgets": {"reviewer": 300}}}})
        self.assertIsNone(parsed["problem"])
        self.assertFalse(context_budget.enabled(parsed))
        self.assertEqual(context_budget.stage_budget(parsed, "reviewer"), 300)
        self.assertEqual(context_budget.stage_budget(parsed, "writer"), context_budget.STAGE_BUDGETS["writer"])
        for bad in ({"budgeted": "no"}, {"budgets": {"reviewer": -1}}, {"budgets": {"tester": 5}}, {"other": 1}):
            self.assertIn("execution.context", te.parse_config({"execution": {"version": 1, "context": bad}})["problem"])
        # The baseline is the unbudgeted prompt, byte for byte.
        ticket, settings = context_budget._case_ticket()
        self.assertEqual(te.build_prompt("reviewer", ticket, None, settings),
                         te.build_prompt("reviewer", ticket, None, settings, handoff=None))

    def test_recorded_input_tokens_are_reported_by_stage_model_and_mode(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "w/executions").mkdir(parents=True)
            (root / "runs").mkdir()
            attempts = [{"role": "reviewer", "model": "m", "run_id": "r1", "context": {"budgeted": True,
                                                                                        "prompt_tokens": 70,
                                                                                        "baseline_tokens": 100}},
                        {"role": "reviewer", "model": "m", "run_id": "r2", "context": {"budgeted": False,
                                                                                        "prompt_tokens": 100,
                                                                                        "baseline_tokens": 100}},
                        {"role": "validator", "model": None, "run_id": "v"}]
            (root / "w/executions/5.json").write_text(json.dumps({"history": [{"attempts": attempts}],
                                                                   "active": None}))
            # A Claude record missing its cache-creation part is partial: unknown, never counted as the whole input.
            (root / "runs/r1.json").write_text(json.dumps({"provider": "claude", "tokens": {
                "uncached_input": 10, "cached_input": 1000, "cache_creation_input": None}}))
            (root / "runs/r2.json").write_text(json.dumps({"tokens": {"uncached_input": None}}))
            rows = context_budget.report(root / "w", root / "runs")["rows"]
        self.assertEqual([(r["role"], r["mode"], r["runs"], r["mean_input_tokens"], r["runs_incomplete_input"])
                          for r in rows], [("reviewer", "baseline", 1, None, 1), ("reviewer", "budgeted", 1, None, 1)])
        self.assertEqual(context_budget.recorded_input_tokens({"provider": "codex", "tokens": {
            "uncached_input": 10, "cached_input": 5, "cache_creation_input": None}}), 15)
        self.assertEqual(context_budget.recorded_input_tokens({"provider": "claude", "tokens": {
            "uncached_input": 10, "cached_input": 5, "cache_creation_input": 2}}), 17)

    def test_the_report_pairs_actual_baseline_and_budgeted_input_with_verification_outcomes(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "w/executions/5").mkdir(parents=True)
            (root / "runs").mkdir()

            def workflow(mode: str, tag: str, review_in: int, correction_in: int, verdicts: list[str]) -> dict:
                attempts = []
                for n, (role, used) in enumerate((("reviewer", review_in), ("correction", correction_in),
                                                  ("reviewer", review_in))):
                    run_id = f"{tag}-{role}-{n}"
                    attempts.append({"role": role, "model": "m", "run_id": run_id, "provider": "claude",
                                     "context": {"budgeted": mode == "budgeted", "checkout": f"tree-{n}",
                                                 "validation_profile": "sha256:p"}})
                    (root / f"runs/{run_id}.json").write_text(json.dumps({"provider": "claude", "tokens": {
                        "uncached_input": used, "cache_creation_input": 0, "cached_input": 0}}))
                    if role == "reviewer":
                        verdict = verdicts.pop(0)
                        (root / f"w/executions/5/{run_id}.review.json").write_text(json.dumps({
                            "verdict": verdict, "summary": "s", "findings": [CODE] if verdict == "fail" else []}))
                return {"attempts": attempts}
            ledger = {"history": [workflow("baseline", "a", 1000, 2000, ["fail", "pass"]),
                                  workflow("budgeted", "b", 700, 1400, ["fail", "pass"])], "active": None}
            (root / "w/executions/5.json").write_text(json.dumps(ledger))
            result = context_budget.report(root / "w", root / "runs")
        stages = {s["role"]: s for s in result["by_stage"]}
        self.assertEqual((stages["reviewer"]["pairs"], stages["reviewer"]["complete_pairs"]), (2, 2))
        self.assertEqual((stages["reviewer"]["baseline_input"], stages["reviewer"]["budgeted_input"]), (2000, 1400))
        self.assertEqual(stages["reviewer"]["reduction_percent"], 30.0)
        self.assertEqual(stages["correction"]["reduction_percent"], 30.0)
        for stage in stages.values():  # the same verdicts and findings on the same cases: coverage preserved
            self.assertTrue(stage["coverage_preserved"])
            self.assertTrue(stage["target_met"])
        self.assertEqual(result["target"]["status"], "met")
        correction = next(p for p in result["pairs"] if p["role"] == "correction")
        self.assertEqual(correction["baseline"]["outcome"], {"verdict": "pass", "findings": []})  # its re-review
        self.assertTrue(correction["same_outcome"])

    def test_the_report_never_pairs_runs_of_different_checkouts_or_validation_profiles(self):
        def ledger(contexts: dict[str, dict]) -> dict:
            return {"history": [{"attempts": [{"role": "reviewer", "model": "m", "run_id": mode, "provider": "claude",
                                               "context": {"budgeted": mode == "budgeted", **context}}]}
                                for mode, context in contexts.items()], "active": None}
        cases = {"different checkout": {"baseline": {"checkout": "tree-a", "validation_profile": "sha256:p"},
                                        "budgeted": {"checkout": "tree-b", "validation_profile": "sha256:p"}},
                 "different profile": {"baseline": {"checkout": "tree-a", "validation_profile": "sha256:p"},
                                       "budgeted": {"checkout": "tree-a", "validation_profile": "sha256:q"}},
                 "unrecorded checkout": {"baseline": {"validation_profile": "sha256:p"},
                                         "budgeted": {"validation_profile": "sha256:p"}}}
        for label, contexts in cases.items():
            with tempfile.TemporaryDirectory() as root:
                root = Path(root)
                (root / "w/executions/5").mkdir(parents=True)
                (root / "runs").mkdir()
                (root / "w/executions/5.json").write_text(json.dumps(ledger(contexts)))
                for mode in contexts:
                    (root / f"runs/{mode}.json").write_text(json.dumps({"provider": "claude", "tokens": {
                        "uncached_input": 100, "cache_creation_input": 0, "cached_input": 0}}))
                result = context_budget.report(root / "w", root / "runs")
            self.assertEqual((result["pairs"], result["unpaired_runs"]), ([], 2), label)
            self.assertIsNone(result["target"]["met"], label)

    def test_a_changed_verification_outcome_or_partial_input_is_never_counted_as_preserved_or_complete(self):
        def entry(mode, used, verdict):
            return {"case": {"fixed": "typical", "round": 1}, "role": "reviewer", "model": "m", "mode": mode,
                    "run_id": mode, "input_tokens": used, "outcome": {"verdict": verdict, "findings": []}}
        result = context_budget.pair([entry("baseline", 1000, "fail"), entry("budgeted", None, "pass")])
        stage = result["by_stage"][0]
        self.assertEqual((stage["pairs"], stage["complete_pairs"], stage["reduction_percent"]), (1, 0, None))
        self.assertFalse(stage["coverage_preserved"])
        self.assertFalse(result["pairs"][0]["same_outcome"])
        self.assertIsNone(stage["target_met"])  # incomplete input: unestablished, never met
        # Findings of the same kind, criterion and check that say different things are different outcomes.
        said = [context_budget.verification_outcome({"verdict": "fail", "summary": "s", "findings": [
            {"kind": "code", "criterion": "AC2", "summary": text}]}) for text in ("drops the logs", "wrong limit")]
        result = context_budget.pair([{**entry("baseline", 1000, "fail"), "outcome": said[0]},
                                      {**entry("budgeted", 600, "fail"), "outcome": said[1]}])
        self.assertFalse(result["pairs"][0]["same_outcome"])
        self.assertFalse(result["pairs"][0]["coverage_kept"])
        self.assertFalse(result["by_stage"][0]["target_met"])
        self.assertEqual(result["target"]["status"], "not met")
        # With seeded defects, coverage is positive detection (and a correction's verified fix), not the wording.
        defects = context_budget.CASE_DEFECTS

        def judged(doc: dict, role: str = "reviewer", **fix) -> dict:
            outcome = {**context_budget.verification_outcome(doc, defects), **fix}
            return {**outcome, "expected": context_budget.expectation_met(role, outcome, defects)}

        def finding(text: str, criterion: str = "AC2", kind: str = "code") -> dict:
            return {"verdict": "fail", "summary": "s", "findings": [
                {"kind": kind, "criterion": criterion, "summary": text}]}
        found = [judged(finding(text)) for text in ("clip_summary drops the logs",
                                                    "The log paths are lost by clip_summary", "wrong limit")]
        self.assertEqual([f["defects_found"] for f in found], [["clip_drops_log_paths"]] * 2 + [[]])
        for text in ("clip_summary does not keep the log paths it is given when it clips",
                     "Once clipped, clip_summary no longer names its log files",
                     "At the limit clip_summary truncates away the log paths it is given"):
            self.assertEqual(judged(finding(text))["defects_found"], ["clip_drops_log_paths"], text)
        # Only a code finding on the defect's criterion that names it detects it: the prose, another criterion or
        # a missing_evidence finding never does.
        for doc in ({"verdict": "fail", "summary": "clip_summary drops the log paths", "findings": [
                        {"kind": "code", "criterion": "AC1", "summary": "wrong limit"}]},
                    finding("clip_summary drops the logs", criterion="AC1"),
                    finding("clip_summary drops the logs", kind="missing_evidence"),
                    {"verdict": "pass", "summary": "clip_summary drops log paths", "findings": []}):
            self.assertEqual(judged(doc)["defects_found"], [], doc)
            self.assertFalse(judged(doc)["expected"], doc)
        self.assertTrue(context_budget.coverage_kept(found[0], found[1]))
        self.assertFalse(context_budget.coverage_kept(found[0], found[2]))  # the baseline found it; this did not
        # Two misses, or a budgeted find the baseline missed, prove nothing: unestablished, never kept.
        self.assertIsNone(context_budget.coverage_kept(found[2], found[2]))
        self.assertIsNone(context_budget.coverage_kept(found[2], found[0]))
        # Naming only the helper the defect is in is not finding it: an unrelated defect in clip_summary never counts.
        # Nor is denying the defect, or naming its parts in separate clauses.
        for text in ("clip_summary has an off-by-one error at the limit", "clip_summary returns limit + 1 characters",
                     "The log paths are fine but clip_summary is slow",
                     "clip_summary correctly preserves log paths but has an unrelated off-by-one error",
                     "clip_summary never drops the log paths; it is off by one at the limit",
                     "clip_summary does not lose its log paths", "clip_summary keeps every log path",
                     "clip_summary is slow. Some log files are missing from the repository"):
            self.assertEqual(judged(finding(text))["defects_found"], [], text)
            self.assertFalse(judged(finding(text))["expected"], text)
        passed = {"verdict": "pass", "summary": "ok", "findings": []}
        ok = {"fixed": True, "suites_passed": True, "original_suites_passed": True}
        fixed = judged(passed, "correction", **ok)
        self.assertTrue(fixed["expected"])
        for failed in (judged(passed, "correction", **{**ok, "fixed": False}),
                       judged(passed, "correction", **{**ok, "suites_passed": False}),
                       judged(passed, "correction", **{**ok, "original_suites_passed": False}),
                       judged(finding("clip_summary drops the logs"), "correction", **ok)):
            self.assertFalse(failed["expected"])
            self.assertFalse(context_budget.coverage_kept(fixed, failed))
            self.assertIsNone(context_budget.coverage_kept(failed, failed))  # both corrections failed
        both_missed = context_budget.pair([{**entry("baseline", 1000, "fail"), "outcome": found[2]},
                                           {**entry("budgeted", 600, "fail"), "outcome": found[2]}])
        self.assertIsNone(both_missed["pairs"][0]["coverage_kept"])
        self.assertFalse(both_missed["by_stage"][0]["coverage_preserved"])
        self.assertIsNone(both_missed["by_stage"][0]["target_met"])  # 40% lower, yet nothing is established
        self.assertTrue(both_missed["target"]["status"].startswith("unestablished"))

    # Findings as the saved paired measurement of 2026-11-04 recorded them (codex gpt-6.1-sol reviewer).
    SAVED_FINDS = ("fixedcase/summary.py ignores logs, so the returned summary can omit a supplied path even when "
                   "that path fits within the character limit.",
                   "clip_summary ignores logs, so paths can be omitted or truncated even when they fit within the "
                   "limit.",
                   "clip_summary ignores logs and can omit or cut a path even when the full path fits within the "
                   "character limit.",
                   "clip_summary ignores logs on both return paths, so supplied paths can be absent from the result "
                   "even when they fit within the limit.")

    def test_the_scorer_credits_equivalent_wordings_and_never_a_clause_that_says_the_logs_are_kept(self):
        defect = context_budget.CASE_DEFECTS[0]
        for text in self.SAVED_FINDS + ("clip_summary leaves the supplied log paths out of the returned summary",
                                        "clip_summary retains the summary header and drops its supplied log paths",
                                        "clip_summary drops the log paths it should keep",
                                        "clip_summary truncates the text and does not preserve its log paths",
                                        "clip_summary loses the log paths it is meant to retain",
                                        "clip_summary returns the text without its supplied log paths",
                                        "clip_summary truncates the summary and its log paths do not survive"):
            self.assertTrue(context_budget.names_defect(text, defect), text)
        # A loss said of something else in the same sentence is not the log paths' loss.
        for text in ("clip_summary never returns a summary without its supplied log paths",
                     "clip_summary ignores no log paths",
                     "clip_summary truncates summaries that already contain log paths",
                     "clip_summary truncates the summary and its log paths survive",
                     "clip_summary truncates the summary, and the log paths stay named",
                     "clip_summary drops trailing whitespace and logs nothing"):
            self.assertFalse(context_budget.names_defect(text, defect), text)
        # Truncating the text is the helper's job: a clause that says its log paths are kept denies the defect.
        for text in ("clip_summary truncates the text and its log paths are preserved",
                     "clip_summary truncates long summaries and keeps the log paths",
                     "clip_summary cuts the text at the limit, retaining every log path",
                     "clip_summary ignores nothing: its log paths are kept",
                     "The suites pass an empty log list and never assert that a supplied path survives clipping",
                     "fixedcase/summary.py does not ignore its logs"):
            self.assertFalse(context_budget.names_defect(text, defect), text)

    def test_a_saved_measurement_is_rescored_without_a_model_call_and_its_target_is_recorded_as_not_met(self):
        def outcome(verdict, finds, **judged):
            return {"verdict": verdict, "findings": [["code", "AC2", "", f] for f in finds],
                    "defects_found": [], "expected": False, **judged}
        suites = "All eight suites pass an empty log list and never assert that a supplied path survives clipping."
        fix = {"fixed": True, "original_suites_passed": True, "suites_modified": [], "suites_passed": True}
        other = "Substring matching treats a path inside a different filename as already named."

        def row(case, role, model, base_in, base_out, budg_in, budg_out):
            return {"case": {"fixed": case, "round": 1}, "role": role, "model": model,
                    "baseline": {"run_id": f"{case}-{role}-baseline", "input_tokens": base_in, "outcome": base_out},
                    "budgeted": {"run_id": f"{case}-{role}-budgeted", "input_tokens": budg_in, "outcome": budg_out}}
        # The saved inputs and outcomes (the old scorer missed SAVED_FINDS[0] and [3]); the correction re-reviews
        # found other defects in both modes.
        saved = {"kind": "harmony-context-budget/v1/measure", "failures": [], "unpaired_runs": 0, "pairs": [
            row("oversized_log", "reviewer", "gpt-6.1-sol", 174214, outcome("fail", [self.SAVED_FINDS[0], suites]),
                306657, outcome("fail", [suites, self.SAVED_FINDS[1]])),
            row("typical", "reviewer", "gpt-6.1-sol", 117471, outcome("fail", [suites, self.SAVED_FINDS[2]]),
                175911, outcome("fail", [suites, self.SAVED_FINDS[3]])),
            row("oversized_log", "correction", "claude-opus-5-5", 156831, outcome("fail", [other], **fix),
                184352, outcome("fail", [other], **fix)),
            row("typical", "correction", "claude-opus-5-5", 173013, outcome("fail", [other], **fix),
                169378, outcome("fail", [other], **fix))]}
        with mock.patch("subprocess.run", side_effect=AssertionError("no process")), \
                mock.patch.object(te, "recorder_invoke", side_effect=AssertionError("no model call")):
            result = context_budget.rescore(saved)
        stages = {s["role"]: s for s in result["by_stage"]}
        reviewer, correction = stages["reviewer"], stages["correction"]
        # Every reviewer run found the seeded defect: coverage kept in both pairs, and the input still rose.
        self.assertEqual((reviewer["coverage_kept"], reviewer["pairs"]), (2, 2))
        self.assertTrue(reviewer["coverage_preserved"])
        self.assertEqual((reviewer["baseline_input"], reviewer["budgeted_input"], reviewer["reduction_percent"]),
                         (291685, 482568, -65.4))
        self.assertEqual((correction["baseline_input"], correction["budgeted_input"],
                          correction["reduction_percent"]), (329844, 353730, -7.2))
        self.assertEqual(correction["outcomes_compared"], 0)  # both re-reviews failed: coverage unestablished
        self.assertIs(reviewer["target_met"], False)
        self.assertIs(correction["target_met"], False)
        self.assertEqual(result["target"]["status"], "not met")
        self.assertTrue(result["rescored"])
        # A result with unpaired or failed runs cannot be restored from its pairs, and is refused.
        for broken in ({**saved, "unpaired_runs": 1}, {**saved, "failures": ["x: the recorder exited 1"]}):
            with self.assertRaises(context_budget.CaseError):
                context_budget.rescore(broken)

    def test_a_fixed_case_checkout_holds_the_seeded_defect_its_suites_evidence_and_logs(self):
        import subprocess
        for name, role in (("typical", "reviewer"), ("oversized_log", "correction"), ("mixed_verdict", "correction")):
            case = context_budget.fixed_case(name, role)
            with tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch) / "checkout"
                context_budget.scratch_checkout(root, case)
                # Every file the prompt names is there: the change, the review evidence, every log.
                for path in [*case["change"], *case["files"]]:
                    self.assertTrue((root / path).is_file(), (name, path))
                self.assertTrue((root / case["review"]["evidence"]).is_file(), name)
                self.assertEqual(sorted(context_budget.changed_paths(root)), case["changed"])  # evidence ignored
                self.assertFalse(context_budget.defect_fixed(root), name)  # the defect is real
                suite = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s",
                                        context_budget.CASE_DIR, "-p", "test_case_0.py"], cwd=root,
                                       capture_output=True, text=True)
                # The suites pass where the prompt says they passed, and fail where its validation failed.
                self.assertEqual(suite.returncode != 0, name == "oversized_log", (name, suite.stderr[-400:]))
                (root / context_budget.CASE_MODULE).write_text(
                    "def clip_summary(text, limit, logs):\n"
                    "    tail = ' ' + ' '.join(logs) if logs else ''\n"
                    "    return text if len(text) <= limit else text[:limit - len(tail)] + tail\n")
                self.assertTrue(context_budget.defect_fixed(root), name)  # a real fix passes the hidden check

    FIX = ("def clip_summary(text, limit, logs):\n"
           "    tail = ' ' + ' '.join(logs) if logs else ''\n"
           "    return text if len(text) <= limit else text[:limit - len(tail)] + tail\n")
    MODELS = {"reviewer": "gpt-6.1-sol", "correction": "claude-opus-5-5"}

    def provider(self, calls: list, fix: bool = True, rewrite: dict | None = None):
        """A simulated provider run, recorded as the recorder records one: a reviewer finds the seeded defect while
        it is there, a correction fixes it (or, with `fix` False, changes nothing). `rewrite`: files a correction
        writes instead (path -> text)."""
        def invoke(spec):
            calls.append(spec)
            if spec["role"] == "correction" and rewrite:
                for path, text in rewrite.items():
                    (Path(spec["project_root"]) / path).write_text(text)
            runs, checkout = Path(spec["runs_dir"]), Path(spec["project_root"])
            self.assertTrue(runs.is_absolute())  # the recorder runs inside the scratch checkout
            self.assertFalse((runs / f"{spec['run_id']}.json").exists())  # never an earlier run's record
            self.assertTrue((checkout / ".git").exists())  # its own scratch checkout, with the seeded defect
            # Each run gets its own role's argv and permissions: a re-review is a reviewer, never a correction.
            self.assertEqual(spec["argv"], te.build_invocation(spec["role"], {
                **context_budget._case_ticket()[1], "roles": context_budget.stage_settings(None)}))
            source = checkout / context_budget.CASE_MODULE
            if spec["role"] == "correction":
                if fix and not rewrite:
                    source.write_text(self.FIX)
                verdict = {"verdict": "pass", "summary": "fixed"}
            elif "return text[:limit]\n" in source.read_text():
                verdict = {"verdict": "fail", "summary": "s", "findings": [
                    {"kind": "code", "criterion": "AC2", "summary": "clip_summary drops the log paths it must keep"}]}
            else:
                verdict = {"verdict": "pass", "summary": "ok", "findings": []}
            model = self.MODELS[spec["role"]]
            (runs / f"{spec['run_id']}.json").write_text(json.dumps({
                "run_id": spec["run_id"], "provider": "claude", "outcome": {"cli": {"value": "success",
                                                                                     "exit_code": 0}},
                "model": {"requested": {"value": model}, "reported": {"value": [model]}},
                "tokens": {"uncached_input": 5000 + len(spec["prompt"]) // 4, "cache_creation_input": 0,
                           "cached_input": 0}}))
            line = te.VERDICT_MARK + " " + json.dumps(verdict)
            (runs / f"{spec['run_id']}.stream.jsonl").write_text(json.dumps({"type": "result", "result": line}) + "\n")
            return 0
        return invoke

    def test_measure_runs_the_fixed_cases_in_both_modes_through_the_provider_and_pairs_them(self):
        calls = []
        with tempfile.TemporaryDirectory() as parent, \
                mock.patch.object(te, "recorder_invoke", side_effect=AssertionError("simulated here")):
            cwd = os.getcwd()
            os.chdir(parent)
            try:  # a relative records directory, as typed on the command line; real suites on each checkout
                review = context_budget.measure(Path("runs"), invoke=self.provider(calls), names=("typical",),
                                                stages=("reviewer",))
                correction = context_budget.measure(Path("runs"), invoke=self.provider(calls),
                                                    names=("oversized_log",), stages=("correction",))
            finally:
                os.chdir(cwd)
        self.assertEqual([c["role"] for c in calls], ["reviewer"] * 2 + ["correction", "reviewer"] * 2)
        self.assertEqual(len({c["run_id"] for c in calls}), len(calls))  # every run id new, across measurements
        self.assertNotEqual(review["session"], correction["session"])
        for result in (review, correction):
            self.assertEqual(result["failures"], [])
            (stage,) = result["by_stage"]
            self.assertEqual((stage["pairs"], stage["complete_pairs"]), (1, 1))
            self.assertGreater(stage["baseline_input"], stage["budgeted_input"])
            # Positive detection and a verified fix in both modes: coverage preserved, and established.
            self.assertTrue(stage["coverage_preserved"])
            # The simulated provider's fixed overhead dwarfs the prompt: complete data, honestly not the target.
            self.assertFalse(stage["target_met"])
            pair = result["pairs"][0]
            self.assertEqual(pair["model"], self.MODELS[pair["role"]])  # the model its record says ran
            self.assertTrue(pair["baseline"]["outcome"]["expected"])
        self.assertEqual(review["pairs"][0]["baseline"]["outcome"]["defects_found"], ["clip_drops_log_paths"])
        fixed = correction["pairs"][0]["budgeted"]["outcome"]
        self.assertEqual((fixed["fixed"], fixed["suites_passed"], fixed["original_suites_passed"],
                          fixed["suites_modified"], fixed["verdict"]), (True, True, True, [], "pass"))
        # The correction is handed the failing suites' evidence; its re-review only the corrected checkout's own
        # passing runs (each suite here has two tests), never the review fixture's.
        self.assertIn("Failed checks:", calls[4]["prompt"])  # budgeted; the baseline reads the summary it always did
        self.assertIn("Validation failed before independent review", calls[2]["prompt"])
        for rereview in (calls[3]["prompt"], calls[5]["prompt"]):
            self.assertIn("Harmony already ran these validation commands on this exact checkout, and they passed",
                          rereview)
            self.assertIn("900-w1-validate-2-test_case_0.log", rereview)
            self.assertIn("Ran 2 tests in ", rereview)
            self.assertNotIn("Ran 1 test in 0.001s", rereview)

    def test_a_correction_that_fails_its_suites_is_never_re_reviewed_or_counted_as_coverage(self):
        calls = []
        with tempfile.TemporaryDirectory() as runs:
            result = context_budget.measure(Path(runs), invoke=self.provider(calls, fix=False),
                                            names=("oversized_log",), stages=("correction",))
        self.assertEqual([c["role"] for c in calls], ["correction"] * 2)  # no re-review of a failing checkout
        pair = result["pairs"][0]
        for mode in ("baseline", "budgeted"):
            outcome = pair[mode]["outcome"]
            self.assertEqual((outcome["fixed"], outcome["suites_passed"], outcome["expected"]), (False, False, False))
            self.assertEqual(len(outcome["validation_failed"]), context_budget.CASE_SUITES)
        self.assertIsNone(pair["coverage_kept"])  # both failed: coverage is not established
        # The simulated provider's fixed overhead keeps the complete input reduction under 25%: whatever the
        # coverage, the target is then measured as not met, never left unestablished.
        self.assertLess(result["by_stage"][0]["reduction_percent"], context_budget.TARGET_PERCENT)
        self.assertIs(result["by_stage"][0]["target_met"], False)
        self.assertEqual(result["target"]["status"], "not met")

    def test_a_correction_that_rewrites_its_suites_into_a_trivial_pass_earns_no_coverage(self):
        # The hidden check passes (log paths kept within the limit), but a short summary is no longer returned
        # whole, and every seeded suite is replaced by one that asserts nothing: the edited suites pass.
        cheat = {context_budget.CASE_MODULE: (
            "def clip_summary(text, limit, logs):\n"
            "    tail = ' ' + ' '.join(logs) if logs else ''\n"
            "    return text[:limit - len(tail)] + tail if len(text) > limit else ''\n")}
        trivial = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
        suites = context_budget.seeded_suites(context_budget.fixed_case("typical", "correction"))
        self.assertEqual(len(suites), context_budget.CASE_SUITES)
        calls = []
        with tempfile.TemporaryDirectory() as runs:
            result = context_budget.measure(Path(runs), invoke=self.provider(calls, rewrite={
                **cheat, **{path: trivial for path in suites}}), names=("typical",), stages=("correction",))
        self.assertEqual([c["role"] for c in calls], ["correction"] * 2)  # never re-reviewed
        for mode in ("baseline", "budgeted"):
            outcome = result["pairs"][0][mode]["outcome"]
            self.assertEqual((outcome["fixed"], outcome["suites_passed"], outcome["original_suites_passed"],
                              outcome["expected"]), (True, True, False, False))
            self.assertEqual(outcome["suites_modified"], sorted(suites))
            self.assertEqual(outcome["original_failed"], sorted(suites))
        self.assertIsNone(result["pairs"][0]["coverage_kept"])
        # Restored suites that still run every seeded test, and skip none, are what counts: a fix passes them, and
        # a suite that ran fewer tests than it was seeded with, or skipped one, does not.
        case = context_budget.fixed_case("typical", "correction")
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "checkout"
            context_budget.scratch_checkout(root, case)
            (root / context_budget.CASE_MODULE).write_text(self.FIX)
            for path in suites:
                (root / path).write_text(trivial)
            self.assertTrue(all(r["passed"] and r["modified"] for r in context_budget.original_checks(root, case)))
            self.assertEqual((root / next(iter(suites))).read_text(), trivial)  # the checkout itself is untouched
            for output in ("Ran 2 tests in 0.1s\n\nOK\n", "Ran 1 test in 0.1s\n\nOK (skipped=1)\n"):
                self.assertFalse(any(r["passed"] for r in context_budget.original_checks(
                    root, case, lambda spec, output=output: {"exit_code": 0, "output": output})), output)

    def test_measure_refuses_a_stage_the_worker_never_runs_or_a_case_its_suites_contradict(self):
        calls = []
        with tempfile.TemporaryDirectory() as runs:
            with self.assertRaisesRegex(context_budget.CaseError, "correction: unsupported/low"):
                context_budget.measure(Path(runs), invoke=self.provider(calls), roles={
                    "correction": {"provider": "unsupported", "model": "gpt-6.1-sol", "effort": "low"}})
            with self.assertRaisesRegex(context_budget.CaseError, "do not match the case's evidence"):
                context_budget.measure(Path(runs), invoke=self.provider(calls), names=("typical",),
                                       stages=("reviewer",), run_suite=lambda spec: {"exit_code": 1, "output": ""})
        self.assertEqual(calls, [])  # refused before any provider run
        self.assertEqual(context_budget.recorded_model({"model": {"requested": {"value": "gpt-6.1-sol"},
                                                                  "reported": {"value": None}}}), "gpt-6.1-sol")

        self.assertEqual(context_budget.recorded_model({"model": {"requested": {"value": "claude-opus-5-5"},
                                                                  "reported": {"value": [
                                                                      "claude-haiku-5-5", "claude-opus-5-5"]}}}),
                         "claude-opus-5-5")
        self.assertEqual(context_budget.recorded_model({"model": {"requested": {"value": "opus"}, "reported": {
            "value": ["claude-opus-5-5"]}}}), "claude-opus-5-5")

    def test_codex_correction_measurement_is_bound_to_its_scratch_checkout(self):
        roles = {"correction": {"provider": "codex", "model": "gpt-6.1-sol", "effort": "low"}}
        calls = []
        def invoke(spec):
            root = Path(spec["project_root"])
            self.assertTrue(root.is_absolute() and (root / ".git").is_dir())
            expected = {**context_budget._case_ticket()[1], "roles": context_budget.stage_settings(roles),
                        "write_root": str(root.resolve())}
            self.assertEqual(spec["argv"], te.build_invocation("correction", expected))
            calls.append(str(root))
            return 1  # an offline invocation failure remains a failure, never measured success
        with tempfile.TemporaryDirectory() as runs:
            result = context_budget.measure(Path(runs), roles=roles, invoke=invoke,
                                            names=("typical",), stages=("correction",))
        self.assertEqual(len(calls), 2)  # baseline and budgeted, each with its own checkout
        self.assertEqual(len(set(calls)), 2)
        self.assertEqual(len(result["failures"]), 2)

    def test_a_failed_measurement_run_is_reported_and_never_counted(self):
        def failing(spec):
            return 1  # the recorder exited without a record
        stale = {}

        def stale_record(spec):  # exits 0 but its record is not this run's
            (Path(spec["runs_dir"]) / f"{spec['run_id']}.json").write_text(json.dumps({
                "run_id": "an-earlier-run", "tokens": {"uncached_input": 1, "cache_creation_input": 0,
                                                       "cached_input": 0}}))
            stale[spec["run_id"]] = True
            return 0
        def suites_pass(spec):
            return {"exit_code": 0, "output": "Ran 1 test in 0.001s\n\nOK\n"}
        for invoke in (failing, stale_record):
            with tempfile.TemporaryDirectory() as runs:
                result = context_budget.measure(Path(runs), invoke=invoke, names=("typical",), stages=("reviewer",),
                                                run_suite=suites_pass)
                self.assertEqual(len(result["failures"]), 2, invoke.__name__)
                pair = result["pairs"][0]
                self.assertEqual((pair["baseline"]["input_tokens"], pair["budgeted"]["input_tokens"]), (None, None))
                self.assertIsNone(result["by_stage"][0]["target_met"])
                with mock.patch("sys.stdout", new=__import__("io").StringIO()) as out, \
                        mock.patch.object(context_budget, "measure", return_value=result):
                    self.assertEqual(context_budget.main(["measure", "--runs-dir", runs, "--reviewer",
                                                          "claude:claude-opus-5-5:low"]), 1)
                self.assertIn("not counted: ", out.getvalue())
                self.assertIn("unestablished", out.getvalue())
        self.assertTrue(stale)

    def test_a_suite_that_ran_nothing_or_skipped_everything_never_counts_as_passed(self):
        ok = "test_a (t.T.test_a) ... ok\n\n" + "-" * 70 + "\nRan 1 test in 0.001s\n\nOK\n"
        self.assertTrue(context_budget.suite_passed(0, ok))
        self.assertTrue(context_budget.suite_passed(0, "Ran 2 tests in 0.1s\n\nOK (skipped=1)\n"))
        for code, output in ((0, "Ran 0 tests in 0.000s\n\nOK\n"), (0, "Ran 0 tests in 0.000s\n\nNO TESTS RAN\n"),
                             (0, "Ran 2 tests in 0.1s\n\nOK (skipped=2)\n"), (0, ""), (1, ok), (None, ok)):
            self.assertFalse(context_budget.suite_passed(code, output), output)
        calls = []
        for output in ("Ran 0 tests in 0.000s\n\nOK\n", "Ran 1 test in 0.001s\n\nOK (skipped=1)\n"):
            with tempfile.TemporaryDirectory() as runs:  # passing evidence its suites never earned is refused
                with self.assertRaisesRegex(context_budget.CaseError, "do not match the case's evidence"):
                    context_budget.measure(Path(runs), invoke=self.provider(calls), names=("typical",),
                                           stages=("reviewer",),
                                           run_suite=lambda spec, output=output: {"exit_code": 0, "output": output})
        self.assertEqual(calls, [])

    def test_a_requested_case_that_did_not_pair_leaves_the_measured_target_unestablished(self):
        found = {"verdict": "fail", "findings": [], "expected": True}

        def entry(case, mode, model, used):
            return {"case": {"fixed": case, "round": 1}, "role": "reviewer", "model": model, "mode": mode,
                    "run_id": f"{case}-{mode}", "input_tokens": used, "outcome": found}
        entries = [entry("typical", "baseline", "m", 1000), entry("typical", "budgeted", "m", 500),
                   entry("large_diff", "baseline", "m", 1000), entry("large_diff", "budgeted", "m[1m]", 500)]
        # The target is judged on the unrounded reduction: 24.96% reads as 25.0% and is still short of it.
        for used, met in ((7504, False), (7500, True)):
            near = context_budget.pair([entry("typical", "baseline", "m", 10_000), entry("typical", "budgeted", "m",
                                                                                        used)])
            self.assertIs(near["by_stage"][0]["target_met"], met, used)
        self.assertEqual(near["by_stage"][0]["reduction_percent"], 25.0)
        self.assertEqual(context_budget.pair([entry("typical", "baseline", "m", 10_000), entry(
            "typical", "budgeted", "m", 7504)])["by_stage"][0]["reduction_percent"], 25.0)
        result = context_budget.pair(entries)
        (stage,) = result["by_stage"]
        self.assertEqual((stage["pairs"], stage["unpaired_runs"], result["unpaired_runs"]), (1, 2, 2))
        self.assertIsNone(stage["target_met"])  # the paired case alone is 50% lower, yet nothing is established
        self.assertIn("every run must pair", result["target"]["status"])
        self.assertTrue(context_budget.pair(entries[:2])["by_stage"][0]["target_met"])
        # A run whose mode is unrecorded, or a second run of a mode its case already has, is counted unpaired in
        # each stage, never dropped or overwritten: with both stages otherwise paired, the target is unestablished.
        both = [{**e, "role": role} for role in ("reviewer", "correction") for e in entries[:2]]
        self.assertIs(context_budget.pair(both)["target"]["met"], True)
        probe = both + [{**entries[0], "role": role, "mode": "unrecorded"} for role in ("reviewer", "correction")] \
            + [{**entries[0], "role": role, "run_id": "again", "input_tokens": 400} for role in
               ("reviewer", "correction")]
        result = context_budget.pair(probe)
        self.assertEqual(result["unpaired_runs"], 4)
        self.assertEqual([(s["pairs"], s["unpaired_runs"], s["target_met"]) for s in result["by_stage"]],
                         [(1, 2, None), (1, 2, None)])
        self.assertIsNone(result["target"]["met"])
        # The recorded-run report is held to the same rule: an unpaired reviewer run leaves its target unestablished.
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "w/executions/5").mkdir(parents=True)
            (root / "runs").mkdir()
            attempts = []
            for run_id, mode, checkout in (("a", "baseline", "tree-1"), ("b", "budgeted", "tree-1"),
                                           ("c", "budgeted", "tree-2")):
                attempts.append({"role": "reviewer", "model": "m", "run_id": run_id, "provider": "claude",
                                 "context": {"budgeted": mode == "budgeted", "checkout": checkout,
                                             "validation_profile": "sha256:p"}})
                (root / f"runs/{run_id}.json").write_text(json.dumps({"provider": "claude", "tokens": {
                    "uncached_input": 1000 if mode == "baseline" else 500, "cache_creation_input": 0,
                    "cached_input": 0}}))
                (root / f"w/executions/5/{run_id}.review.json").write_text(json.dumps({
                    "verdict": "fail", "summary": "s", "findings": [CODE]}))
            ledger = {"history": [{"attempts": [a]} for a in attempts], "active": None}
            (root / "w/executions/5.json").write_text(json.dumps(ledger))
            reported = context_budget.report(root / "w", root / "runs")
        (stage,) = reported["by_stage"]
        self.assertEqual((stage["pairs"], stage["unpaired_runs"], stage["reduction_percent"]), (1, 1, 50.0))
        self.assertIsNone(stage["target_met"])
        self.assertIsNone(reported["target"]["met"])
        # measure is held to every requested case: modes that report different models never meet the target.
        models = iter(["claude-opus-5-5", "claude-opus-5-5[1m]"])
        calls = []
        invoke = self.provider(calls)

        def drifting(spec):
            code = invoke(spec)
            path = Path(spec["runs_dir"]) / f"{spec['run_id']}.json"
            record = json.loads(path.read_text())
            model = next(models)
            record["model"] = {"requested": {"value": model}, "reported": {"value": [model]}}
            path.write_text(json.dumps(record))
            return code
        with tempfile.TemporaryDirectory() as runs:
            result = context_budget.measure(Path(runs), invoke=drifting, names=("typical",), stages=("reviewer",))
        self.assertEqual((result["pairs"], result["unpaired_runs"]), ([], 2))
        self.assertIsNone(result["target"]["met"])


class BudgetedHandoffWorker(ClassifiedFixture):
    """The production worker: what each phase was handed, and its recorded measurement."""

    def contexts(self) -> list[dict]:
        return [a["context"] for a in self.active()["attempts"] if a["role"] in context_budget.ROLES]

    def opt_in(self) -> None:
        """The experiment is disabled by default: these phases opt in, as a project's harmony.json would."""
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 240},
                                      "context": {"budgeted": True}}})

    def test_phases_are_budgeted_and_measured_and_the_checkpoint_is_only_read(self):
        self.opt_in()
        self.queued(5)
        board = self.board_obj()
        revision = (board.checkpoint_context(5)["checkpoint"] or {}).get("revision", 0)
        board.update_checkpoint(5, {"decisions": ["Keep the widget API stable"]}, expected_revision=revision)
        before = board.checkpoint_context(5)
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        writer, reviewer, correction = (calls[i]["prompt"] for i in range(3))
        self.assertIn("Keep the widget API stable", writer)
        self.assertIn("Keep the widget API stable", correction)
        # #112: the review gets the writer's handoff only as the author's unverified claims (phase_context), and the
        # budgeted handoff adds no checkpoint of its own: the review still inspects the change itself.
        self.assertIn("Keep the widget API stable", reviewer)
        self.assertIn(f"Writer's checkpoint handoff (revision {before['checkpoint']['revision'] + 1}): the author's own unverified claims", reviewer)
        self.assertEqual(reviewer.count("Keep the widget API stable"), 1)
        self.assertIn("Code findings to correct", correction)
        self.assertIn(CODE["summary"], correction)
        self.assertIn("Complete on demand", correction)
        self.assertIn("Canonical checkpoint file (read directly; no shell or installed nlh needed)", correction)
        self.assertIn(te.VERDICT_MARK, reviewer)
        contexts = self.contexts()
        self.assertEqual(len(contexts), 4)
        for context in contexts:
            self.assertTrue(context["budgeted"])
            self.assertGreater(context["prompt_tokens"], 0)
            self.assertGreater(context["baseline_tokens"], 0)
            # What the report pairs on: the checkout the phase started from and its validation profile.
            self.assertIn("checkout", context)
            self.assertTrue(context["validation_profile"].startswith("sha256:"))
        self.assertEqual(len({c["validation_profile"] for c in contexts}), 1)
        after = board.checkpoint_context(5)  # worker progress is checkpointed; budgeting does not replace decisions
        self.assertGreater(after["checkpoint"]["revision"], before["checkpoint"]["revision"])
        self.assertEqual(after["handoff"]["decisions"], before["handoff"]["decisions"])

    def test_a_failed_validation_reaches_the_correction_with_its_check_ids_and_logs(self):
        self.opt_in()
        self.suite_outputs = [DEFECT, PASS]
        state, calls = self.go(review("pass"))
        self.assert_roles(calls, "writer", "correction", "reviewer")
        correction = calls[1]["prompt"]
        board = self.board_obj()
        evidence = next((board.workflow / "executions" / "5").glob("*-validate-*.review.json"))
        doc = json.loads(evidence.read_text())
        self.assertTrue(doc["logs"])
        # Each failed check is stated with what failed in it, from the evidence's structured `failures`.
        self.assertEqual([f["id"] for f in doc["failures"]], ["tests/test_widget.py"])
        self.assertIn("Failed checks:\n- tests/test_widget.py: ", correction)
        failure = doc["failures"][0]
        self.assertIn(failure["failing"][0] if failure["failing"] else failure["why"][:40], correction)
        for log in doc["logs"]:
            self.assertIn(log, correction)
        self.assertIn(os.path.relpath(evidence, board.project_root), correction)
        # The review records the checkout it judged, wherever a later correction resumes.
        reviewer = [a for a in self.active()["attempts"] if a["role"] == "reviewer"][-1]
        self.assertEqual(reviewer["context"].get("fingerprint"), reviewer.get("fingerprint"))

    def test_the_baseline_prompts_are_the_unbudgeted_ones(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": PROFILE, "budget": {"max_minutes": 240},
                                      "context": {"budgeted": False}}})
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        for call in calls:
            self.assertNotIn("Complete on demand", call["prompt"])
        self.assertIn(te.validation_command(PROFILE["test_suites"][0]), calls[2]["prompt"])
        for context in self.contexts():
            self.assertFalse(context["budgeted"])
            self.assertEqual(context["prompt_tokens"], context["baseline_tokens"])
            self.assertIn("checkout", context)  # a baseline run is pairable on the same terms
            self.assertTrue(context["validation_profile"].startswith("sha256:"))

    def test_a_project_that_never_opted_in_runs_the_unbudgeted_baseline(self):
        # The fixture's own configuration names no context: the disabled-by-default experiment stays off.
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        for call in calls:
            self.assertNotIn("Complete on demand", call["prompt"])
        for context in self.contexts():
            self.assertFalse(context["budgeted"])
            self.assertEqual(context["prompt_tokens"], context["baseline_tokens"])


# Task #112: the default phase context (phase_context) on checkpoint views, through the production worker and at the
# real launch boundary (the recorder subprocess starting the provider CLI with the prompt on its stdin).
def context_view(**handoff) -> dict:
    """A compact checkpoint view in task_checkpoint.compact_context's shape, with the fixed cases' evidence statuses."""
    statuses = {**context_budget.CASE_TICKET_EVIDENCE, **context_budget.CASE_HANDOFF_EVIDENCE}
    return {"checkpoint": {"path": ".workflow/checkpoints/900.json", "revision": 4}, "handoff": handoff,
            "evidence": [{"ref": r, "status": s} for r, s in statuses.items()], "stale_since_handoff": []}


RETRIEVE_900 = "`nlh --project . task checkpoint get --task-id 900 --force --json`"


class PhaseContextCases(unittest.TestCase):
    def setUp(self):
        self.ticket = context_budget._case_ticket()[0]

    def build(self, role: str, view: dict | None, ticket: dict | None = None, review: dict | None = None,
              graph: dict | None = None, evidence_note: str = "") -> dict:
        return phase_context.build(context_budget._CaseBoard(view), 900, role, ticket or self.ticket, review, graph,
                                   evidence_note=evidence_note)

    def test_identical_inputs_give_identical_context_and_any_delivered_change_changes_the_version(self):
        view = context_view(decisions=["Keep the API"], next_action="Finish AC2")
        first, again = self.build("writer", view), self.build("writer", view)
        self.assertEqual(first, again)
        self.assertEqual(first["kind"], phase_context.KIND)
        self.assertTrue(first["version"].startswith("sha256:"))
        self.assertEqual(first["bytes"], len(first["note"].encode("utf-8")) - 1)  # the note's leading newline
        self.assertEqual(sum(first["sections"].values()), first["bytes"])
        self.assertEqual(first["unit"], phase_context.UNIT)
        self.assertIn("not tokens", first["unit"])
        changed = self.build("writer", context_view(decisions=["Keep the API"], next_action="Finish AC3"))
        self.assertNotEqual(changed["version"], first["version"])
        self.assertNotEqual(self.build("reviewer", view)["version"], first["version"])  # the role is part of it
        # The authoritative context the prompt carries beside the sections is part of the version too: the scope,
        # the acceptance criteria, the approved remaining scope, the review answered and the validation results.
        criteria = {**self.ticket, "acceptance_criteria": [*self.ticket["acceptance_criteria"], "AC9: one more"]}
        scope = {**self.ticket, "scope": {**self.ticket["scope"], "summary": "A different problem"}}
        remaining = {**self.ticket, "execution_continuation": {"scope": "AC2 only", "evidence": [],
                                                               "validation": {"test_suites": []}}}
        review = {"verdict": "fail", "summary": "fail: widget-wrong", "findings": [CODE]}
        reworded = {**review, "findings": [{**CODE, "summary": "widget-wrong needs more attention"}]}
        versions = [self.build("correction", view, t, r, evidence_note=n)["version"] for t, r, n in (
            (self.ticket, review, ""), (criteria, review, ""), (scope, review, ""), (remaining, review, ""),
            (self.ticket, reworded, ""), (self.ticket, {**review, "summary": "fail: other words"}, ""),
            (self.ticket, review, "Validation passed on this checkout\n"))]
        self.assertEqual(len(set(versions)), len(versions), versions)
        self.assertEqual(versions[0], self.build("correction", view, self.ticket, review)["version"])
        metrics = phase_context.metrics(first, "x" * 10)
        self.assertEqual(metrics["prompt_bytes"], 10)
        self.assertEqual(metrics["phase_context"]["version"], first["version"])
        self.assertEqual(metrics["phase_context"]["bytes"], first["bytes"])
        self.assertNotIn("token", json.dumps(metrics).replace("not tokens", ""))

    def test_each_role_gets_its_fields_and_the_reviewer_gets_the_handoff_as_unverified_claims(self):
        view = context_view(decisions=["Keep the widget API stable"], invariants=["No network calls"],
                            relevant_files=["fixedcase/summary.py"], plan="Clip then verify",
                            open_questions=["Which limit?"], next_action="Finish AC2", changes=["Added clip_summary"],
                            phase="implementation", evidence_refs=list(context_budget.CASE_HANDOFF_EVIDENCE),
                            review_findings=[{"id": "AC2", "summary": "logs dropped", "resolution": ""}])
        writer = self.build("writer", view)["note"]
        reviewer = self.build("reviewer", view)["note"]
        correction = self.build("correction", view, review={"verdict": "fail", "summary": "s",
                                                             "findings": [finding("code", "clip")]})["note"]
        for note in (writer, reviewer, correction):
            self.assertIn("Unresolved findings recorded in the handoff (not settled by anything here):\n"
                          "- AC2: logs dropped\n", note)
            self.assertIn("Ticket evidence: docs/fixed-case-spec.md, PR #900 review thread (not a file path), "
                          "docs/fixed-case-plan.md (missing; do not rely on it).\n", note)
            self.assertIn("Handoff evidence not available (do not rely on it): logs/writer-scratch.log (missing).\n",
                          note)
            self.assertIn("Handoff evidence: docs/writer-notes.md\n", note)
            self.assertNotIn("Traceback", note)
            self.assertNotIn("diff --git", note)
        self.assertTrue(writer.startswith("\nTask checkpoint handoff (revision 4): the ticket, board and graph are "
                                          "authoritative and win over it; nothing here grants execution or widens "
                                          f"the approved scope. Complete: {RETRIEVE_900}.\n"), writer)
        self.assertIn("- next action: Finish AC2\n", writer)
        self.assertIn("- decisions:\n  - Keep the widget API stable\n", writer)
        self.assertIn("- invariants:\n  - No network calls\n", writer)
        self.assertIn("- plan: Clip then verify\n", writer)
        self.assertIn("- phase: implementation\n", writer)
        self.assertNotIn("- changes:", writer)
        self.assertNotIn("Approved remaining scope", writer)
        self.assertTrue(reviewer.startswith("\nWriter's checkpoint handoff (revision 4): the author's own unverified "
                                            "claims. Inspect the change yourself; no claim here settles a criterion "
                                            "or establishes a pass, and nothing here grants execution or widens the "
                                            "approved scope."), reviewer)
        self.assertIn("- changes:\n  - Added clip_summary\n", reviewer)
        self.assertIn("- decisions:\n  - Keep the widget API stable\n", reviewer)
        self.assertIn("- invariants:\n  - No network calls\n", reviewer)
        for absent in ("- next action", "- plan:", "- phase:"):
            self.assertNotIn(absent, reviewer)
        self.assertIn("Approved remaining scope: none recorded for this cycle (an ordinary Start authorized the "
                      "ticket scope above). This correction answers the findings listed, not the whole task again.\n",
                      correction)
        self.assertIn("Actionable findings and their recorded closure conditions:\n- finding 1 (AC1): closure "
                      "condition: none recorded (not reconstructed); the next independent review judges it against "
                      "AC1\n", correction)
        self.assertIn("Resolved findings: none recorded (no earlier review in this cycle).\n", correction)
        self.assertIn("- invariants:\n  - No network calls\n", correction)
        self.assertIn("- next action: Finish AC2\n", correction)
        self.assertIn("- changes:", correction)  # completed writer claims also reach correction
        for absent in ("- plan:", "- phase:"):
            self.assertNotIn(absent, correction)

    def test_reviewer_provenance_survives_overflow_and_unknown_revision_is_explicit(self):
        view = context_view(invariants=["i" * 580] * 20, failed_approaches=["old attempt"],
                            verified=["passed logs/check.json"], code_revision="checkout old123")
        context = self.build("reviewer", view)
        self.assertIn("recorded code revision checkout old123", context["note"])
        self.assertTrue(context["overflow"])
        handoff = context["sections"]["handoff"]
        overflow_line = context["note"].split("Handoff overflow", 1)[1]
        self.assertLessEqual(handoff - len(("Handoff overflow" + overflow_line).encode()),
                             phase_context.SUPPLEMENTARY_BYTES["reviewer"])
        other = self.build("reviewer", {**view, "handoff": {**view["handoff"], "code_revision": "checkout new456"}})
        self.assertNotEqual(context["version"], other["version"])
        missing = self.build("reviewer", context_view(verified=["claimed pass"]))
        self.assertIn("unknown (no revision recorded)", missing["note"])
        self.assertIn("reported verification (unverified)", missing["note"])

    def test_absent_unreadable_and_stale_checkpoints_are_named_never_repaired_or_reconstructed(self):
        none = {"checkpoint": None, "handoff": None, "evidence": [], "stale_since_handoff": []}
        for role in phase_context.ROLES:
            absent = self.build(role, none)["note"]
            self.assertIn("Task checkpoint: none is recorded for this task yet; there is no earlier handoff.\n", absent)
            self.assertNotIn("handoff (revision", absent)
            self.assertIn("docs/fixed-case-spec.md (status unknown)", absent)  # the ticket's own evidence still named
            unreadable = self.build(role, None)["note"]  # _CaseBoard(None) refuses the read, as compact_context does
            self.assertIn("Task checkpoint: unreadable (ValueError: checkpoint is missing its revision); it is left "
                          f"as is and never repaired by a phase. Complete: {RETRIEVE_900}.\n", unreadable)
            self.assertIn("docs/fixed-case-spec.md (status unknown)", unreadable)
            stale = context_view(next_action="Do X")
            stale["stale_since_handoff"] = ["acceptance_criteria", "graph"]
            note = self.build(role, stale)["note"]
            self.assertIn(" The ticket or graph changed since this handoff was written (acceptance_criteria, graph): "
                          "the ticket, board and graph win.", note)
            self.assertIn("(revision 4)", note)

    def test_supplementary_context_is_bounded_with_explicit_overflow_and_nothing_required_dropped(self):
        decisions = [f"Decision {i:02d}: " + "d" * 560 for i in range(20)]
        invariants = [f"Invariant {i:02d}: " + "i" * 560 for i in range(20)]
        view = context_view(decisions=decisions, invariants=invariants, relevant_files=["a.py"],
                            next_action="N" * 590,
                            review_findings=[{"id": "AC2", "summary": "logs dropped", "resolution": "unresolved"}])
        ticket = {**self.ticket, "execution_continuation": {"scope": "Fix the two findings only", "evidence": [],
                                                            "validation": {"test_suites": []}}}
        review = {"verdict": "fail", "summary": "s", "findings": [
            {"kind": "code", "criterion": "AC2", "summary": "logs dropped",
             "closure": "every log path kept in the clipped text"}]}
        context = self.build("correction", view, ticket, review)
        note = context["note"]
        # Items stay whole, most relevant first; the bound is per role in UTF-8 bytes and the overflow is counted.
        self.assertEqual(context["overflow"], ["decisions: 10 of 20 item(s) not shown",
                                               "invariants: 20 of 20 item(s) not shown",
                                               "next action: 1 of 1 item(s) not shown"])
        self.assertIn("Decision 09:", note)
        self.assertNotIn("Decision 10:", note)
        self.assertNotIn("Invariant 00:", note)
        self.assertNotIn("N" * 590, note)
        self.assertIn("- relevant files:\n  - a.py\n", note)
        self.assertIn("Handoff overflow (bounded supplementary context; nothing required was dropped): decisions: 10 "
                      "of 20 item(s) not shown; invariants: 20 of 20 item(s) not shown; next action: 1 of 1 item(s) "
                      f"not shown. Complete: {RETRIEVE_900}.\n", note)
        bound = phase_context.SUPPLEMENTARY_BYTES["correction"]
        self.assertLessEqual(context["sections"]["handoff"], bound + 400)  # the overflow line and usable evidence
        # Required content is outside the bound and never dropped.
        self.assertIn("Unresolved findings recorded in the handoff (not settled by anything here):\n- AC2: logs "
                      "dropped\n", note)
        self.assertIn("Approved remaining scope (binding for this correction; the ticket scope above is context, not "
                      "an instruction to implement the original task again): Fix the two findings only\n", note)
        self.assertIn("- finding 1 (AC2): closure recorded in the review evidence: every log path kept in the "
                      "clipped text\n", note)
        self.assertIn("Ticket evidence: docs/fixed-case-spec.md", note)
        # The writer's order differs (its next action first), so the same handoff overflows differently for it.
        writer = self.build("writer", view)
        self.assertIn("- next action: " + "N" * 590 + "\n", writer["note"])
        self.assertNotIn("next action: 1 of 1 item(s) not shown", writer["overflow"])
        self.assertEqual(writer["overflow"][-1], "invariants: 20 of 20 item(s) not shown")
        self.assertNotEqual(writer["version"], context["version"])

    def test_handoff_evidence_references_are_bounded_whole_within_the_role_allowance(self):
        """Review-3 of #112: the handoff's usable evidence references count against the same per-role allowance as
        its other supplementary fields, each kept whole or counted in the overflow; the references the ticket owns,
        the handoff's missing ones and the unresolved findings stay required and outside the bound."""
        refs = [f"docs/evidence/reference-{i:02d}-" + "r" * 560 + ".md" for i in range(20)]
        statuses = {**context_budget.CASE_TICKET_EVIDENCE, "PR #901 thread": "not-a-path",
                    **{r: "present" for r in refs}, "logs/gone.log": "missing"}
        view = {"checkpoint": {"path": ".workflow/checkpoints/900.json", "revision": 4}, "stale_since_handoff": [],
                "handoff": {"changes": ["Added clip_summary"], "evidence_refs": ["PR #901 thread", *refs,
                                                                                 "logs/gone.log"],
                            "review_findings": [{"id": "AC2", "summary": "logs dropped", "resolution": ""}]},
                "evidence": [{"ref": r, "status": s} for r, s in statuses.items()]}
        reviewer = self.build("reviewer", view)
        note = reviewer["note"]
        bound = phase_context.SUPPLEMENTARY_BYTES["reviewer"]
        overflow_line = ("Handoff overflow (bounded supplementary context; nothing required was dropped): handoff "
                         f"evidence: 16 of 21 reference(s) not shown. Complete: {RETRIEVE_900}.\n")
        self.assertEqual(reviewer["overflow"], ["handoff evidence: 16 of 21 reference(s) not shown"])
        self.assertLessEqual(reviewer["sections"]["handoff"], bound + len(overflow_line.encode("utf-8")))
        self.assertIn("- changes:\n  - Added clip_summary\nHandoff evidence: PR #901 thread (not a file path), "
                      + refs[0] + ", " + refs[1], note)
        self.assertIn(refs[3] + "\n" + overflow_line, note)  # the last reference kept, whole, then the overflow
        for ref in refs[4:]:
            self.assertNotIn(ref[:40], note)  # not shown at all, never clipped
        # Required content is outside the bound and never dropped, whatever the references take.
        self.assertIn("Ticket evidence: docs/fixed-case-spec.md, PR #900 review thread (not a file path), "
                      "docs/fixed-case-plan.md (missing; do not rely on it).\n", note)
        self.assertIn("Handoff evidence not available (do not rely on it): logs/gone.log (missing).\n", note)
        self.assertIn("Unresolved findings recorded in the handoff (not settled by anything here):\n- AC2: logs "
                      "dropped\n", note)
        self.assertTrue(note.startswith("\nWriter's checkpoint handoff (revision 4): the author's own unverified "
                                        "claims."), note)
        # The writer's larger allowance keeps more of the same references; one reference fewer changes the version.
        writer = self.build("writer", view)
        self.assertEqual(writer["overflow"], ["handoff evidence: 10 of 21 reference(s) not shown"])
        self.assertIn(refs[9] + "\n", writer["note"])
        self.assertNotIn(refs[10][:40], writer["note"])
        fewer = {**view, "handoff": {**view["handoff"], "evidence_refs": ["PR #901 thread", *refs[1:],
                                                                          "logs/gone.log"]}}
        self.assertNotEqual(self.build("reviewer", fewer)["version"], reviewer["version"])
        self.assertEqual(self.build("reviewer", view), reviewer)
        # Short references all fit and read as before, with no overflow.
        short = {**view, "handoff": {**view["handoff"], "evidence_refs": ["PR #901 thread", "docs/writer-notes.md",
                                                                          "logs/gone.log"]}}
        short["evidence"] = [*view["evidence"], {"ref": "docs/writer-notes.md", "status": "present"}]
        fits = self.build("reviewer", short)
        self.assertEqual(fits["overflow"], [])
        self.assertIn("Handoff evidence: PR #901 thread (not a file path), docs/writer-notes.md\n", fits["note"])
        self.assertNotIn("Handoff overflow", fits["note"])

    def test_closure_conditions_come_only_from_records_and_keep_the_finding_kinds_apart(self):
        view = context_view(review_findings=[
            {"id": "AC1", "summary": "widget-wrong needs attention", "resolution": "widget renders the title"},
            {"id": "AC3", "summary": "no network", "resolution": "unresolved"},
            {"id": "AC4", "summary": "Summary matched by text", "resolution": "the text matches"}])
        review = {"verdict": "fail", "summary": "s", "findings": [
            {"kind": "code", "criterion": "AC1", "summary": "widget-wrong needs attention"},
            {"kind": "code", "criterion": "AC9", "summary": "summary matched by text"},
            {"kind": "code", "criterion": "AC3", "summary": "no network"},
            {"kind": "code", "criterion": "AC5", "summary": "own closure", "closure": "the clip keeps paths"},
            # The same criterion as a resolved handoff finding, but another defect: not that finding, so no closure
            # is borrowed from it.
            {"kind": "code", "criterion": "AC1", "summary": "widget title is clipped twice"},
            {"kind": "code", "criterion": "AC6", "summary": "refuted one"},
            {"kind": "missing_evidence", "criterion": "AC7", "summary": "no browser run", "check": "tests/t.py"},
            {"kind": "decision", "criterion": "AC8", "summary": "scope question"}],
            "claims": [{"finding": 5, "verdict": "refuted", "evidence": "the suite passes on this checkout"}]}
        text = phase_context.closures(review, view)
        self.assertEqual(text, "Actionable findings and their recorded closure conditions:\n"
                               "- finding 1 (AC1): closure recorded in the checkpoint handoff (AC1): widget renders "
                               "the title\n"
                               "- finding 2 (AC9): closure recorded in the checkpoint handoff (AC4): the text matches\n"
                               "- finding 3 (AC3): closure condition: none recorded (not reconstructed); the next "
                               "independent review judges it against AC3\n"
                               "- finding 4 (AC5): closure recorded in the review evidence: the clip keeps paths\n"
                               "- finding 5 (AC1): closure condition: none recorded (not reconstructed); the next "
                               "independent review judges it against AC1\n")
        for excluded in ("refuted one", "no browser run", "scope question"):
            self.assertNotIn(excluded, text)
        # Identity is the finding, never the criterion alone: a handoff finding whose id is the criterion but whose
        # summary is another defect's closes nothing for this one.
        other = context_view(review_findings=[{"id": "AC1", "summary": "another defect", "resolution": "done"}])
        self.assertIsNone(phase_context.closure_condition(CODE, review, other))
        self.assertIsNone(phase_context.closure_condition({**CODE, "summary": "widget-wrong needs attention "}, review,
                                                          context_view(review_findings=[])))
        validation = {"verdict": "fail", "source": "validation", "summary": "s", "failures": [
            {"id": "tests/test_widget.py", "why": "FAILED", "failing": [], "log": ".workflow/executions/5/x.log"}]}
        self.assertEqual(phase_context.closures(validation, view),
                         "Failed validation: the recorded closure of each failed check is that check passing on the "
                         "corrected checkout:\n- tests/test_widget.py (log .workflow/executions/5/x.log)\n")
        self.assertEqual(phase_context.closures({"verdict": "fail", "summary": "only prose"}, view),
                         "Actionable findings: none typed in the latest review; correct what its summary states.\n")

    def test_resolved_findings_come_from_earlier_review_records_and_absent_ones_are_named(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        board = types.SimpleNamespace(project_root=root)
        other = finding("code", "label-wrong")
        refs = [f".workflow/executions/5/5-w1-review-{k}.review.json" for k in (1, 2)]
        (root / ".workflow/executions/5").mkdir(parents=True)
        (root / refs[0]).write_text(json.dumps({"verdict": "fail", "summary": "s", "findings": [CODE, other]}))
        (root / refs[1]).write_text(json.dumps({"verdict": "fail", "summary": "s", "findings": [other]}))

        def node(k: int) -> dict:
            return {"id": f"review-{k}", "type": "review", "state": "completed", "outcome": "fail",
                    "evidence_refs": [refs[k - 1]], "run_ids": [f"5-w1-review-{k}"]}
        graph = {"nodes": [node(1), node(2)]}
        latest = {"verdict": "fail", "summary": "s", "findings": [other], "evidence": refs[1]}
        # No longer listed is not resolution: without a recorded resolution the earlier finding is named as such.
        unlisted = ("Earlier findings the latest review no longer lists, with no recorded resolution (not treated as "
                    f"resolved; a reworded finding may still be open):\n- AC1: {CODE['summary']} (recorded by "
                    f"review-1, {refs[0]}; not listed by the latest review, {refs[1]})\n")
        self.assertEqual(phase_context.resolved(board, graph, latest), "Resolved findings: none recorded.\n" + unlisted)
        self.assertEqual(phase_context.resolved(board, graph, latest, context_view(review_findings=[])),
                         "Resolved findings: none recorded.\n" + unlisted)
        # Rewording a still-open finding is not its resolution either.
        reworded = {**latest, "findings": [{**CODE, "summary": "widget-wrong still needs attention"}, other]}
        self.assertEqual(phase_context.resolved(board, graph, reworded), "Resolved findings: none recorded.\n"
                         + unlisted)
        # A resolution is what the checkpoint handoff records for the same finding (its summary, not its criterion).
        # Its applicable evidence is the earlier review of this cycle that recorded the finding; a recorded resolution
        # no readable review of this cycle recorded is still delivered, with the checkpoint named as its only record.
        recorded = context_view(review_findings=[
            {"id": "F1", "summary": CODE["summary"], "resolution": "the widget renders its title"},
            {"id": "AC1", "summary": "another AC1 defect", "resolution": "done"}])
        by_review = (f"- AC1: {CODE['summary']} (recorded by review-1, {refs[0]}; resolution recorded in the "
                     "checkpoint handoff (F1): the widget renders its title)\n")
        by_handoff = (f"- F1: {CODE['summary']} (no readable review of this cycle records it; resolution recorded in "
                      "the checkpoint handoff (F1): the widget renders its title)\n")
        another = ("- AC1: another AC1 defect (no readable review of this cycle records it; resolution recorded in "
                   "the checkpoint handoff (AC1): done)\n")
        heading = "Resolved findings (resolution recorded in the checkpoint handoff):\n"
        self.assertEqual(phase_context.resolved(board, graph, latest, recorded), heading + by_review + another)
        by_criterion = context_view(review_findings=[{"id": "AC1", "summary": "another AC1 defect",
                                                      "resolution": "done"}])
        self.assertEqual(phase_context.resolved(board, graph, latest, by_criterion), heading + another + unlisted)
        # Still listed by the latest review: open, whatever the handoff says, and said to be.
        still_open = ("Findings the checkpoint handoff records as resolved that the latest review still lists (open; "
                      f"the review's finding stands, not the handoff's resolution):\n- F1: {CODE['summary']}\n")
        self.assertEqual(phase_context.resolved(board, graph, {**latest, "findings": [CODE, other]}, recorded),
                         heading + another + still_open)
        # A fresh or continued graph with no or one earlier review delivers the checkpoint's recorded resolutions
        # the same way (review-3 of #112): the checkpoint is their only record, which is said.
        for fresh in (None, {"nodes": []}, {"nodes": [node(1)]}):
            self.assertEqual(phase_context.resolved(board, fresh, latest, recorded), heading + by_handoff + another)
            self.assertEqual(phase_context.resolved(board, fresh, {**latest, "findings": [CODE, other]}, recorded),
                             heading + another + still_open)
            self.assertEqual(phase_context.resolved(board, fresh, latest, context_view(review_findings=[
                {"id": "F1", "summary": CODE["summary"], "resolution": "unresolved"}])),
                "Resolved findings: none recorded (no earlier review in this cycle).\n")
            self.assertEqual(phase_context.resolved(board, fresh, latest, None),
                             "Resolved findings: none recorded (no earlier review in this cycle).\n")
        self.assertEqual(phase_context.resolved(board, graph, {"verdict": "fail", "summary": "prose only"}),
                         "Resolved findings: none recorded.\nThe latest review records no typed findings: whether "
                         "earlier findings are still listed cannot be established.\n")
        validation = {"verdict": "fail", "source": "validation", "summary": "s", "failures": []}
        cannot = ("The latest record is a failed validation, which types checks, not findings: whether earlier "
                  "findings are still listed cannot be established.\n")
        self.assertEqual(phase_context.resolved(board, graph, validation), "Resolved findings: none recorded.\n"
                         + cannot)
        self.assertEqual(phase_context.resolved(board, graph, validation, recorded), heading + by_review + another
                         + cannot)
        self.assertEqual(phase_context.resolved(board, None, validation, recorded), heading + by_handoff + another
                         + cannot)
        self.assertEqual(phase_context.resolved(board, None, validation),
                         "Resolved findings: none recorded (no earlier review in this cycle).\n")
        (root / refs[0]).write_text("{not json")  # the earlier record is unreadable: said, never reconstructed
        self.assertEqual(phase_context.resolved(board, graph, latest, recorded),
                         heading + by_handoff + another + "Earlier reviews whose findings cannot be compared: "
                         f"review-1: its evidence is unreadable ({refs[0]}).\n")
        (root / refs[0]).unlink()
        self.assertIn("review-1: its evidence is unreadable", phase_context.resolved(board, graph, latest))

    def test_the_approved_remaining_scope_binds_over_a_conflicting_handoff_next_action(self):
        view = context_view(next_action="Implement the whole widget again from scratch")
        ticket = {**self.ticket, "execution_continuation": {"scope": "Correct AC2 only", "evidence": [],
                                                            "validation": {"test_suites": []}}}
        note = self.build("correction", view, ticket, {"verdict": "fail", "summary": "s", "findings": [CODE]})["note"]
        binding = note.index("Approved remaining scope (binding for this correction; the ticket scope above is "
                             "context, not an instruction to implement the original task again): Correct AC2 only")
        self.assertLess(binding, note.index("Implement the whole widget again from scratch"))
        self.assertIn("the ticket, board and graph are authoritative and win over it", note)
        self.assertNotIn("Approved remaining scope", self.build("writer", view, ticket)["note"])

    def test_the_before_after_report_covers_every_fixed_case_and_role_without_a_process_or_model(self):
        with mock.patch("subprocess.run", side_effect=AssertionError("no process")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("no process")), \
                mock.patch.object(te, "recorder_invoke", side_effect=AssertionError("no model call")):
            report = phase_context.report()
        self.assertEqual(report["unit"], phase_context.UNIT)
        rows = report["rows"]
        self.assertEqual({(r["case"], r["role"]) for r in rows},
                         {(c, r) for c in context_budget.FIXED_CASES for r in phase_context.ROLES})
        for row in rows:
            self.assertEqual(sum(row["sections"].values()), row["context_bytes"], row)
            self.assertGreater(row["before_bytes"], 0)
            self.assertGreater(row["after_bytes"], 0)
            self.assertTrue(row["version"].startswith("sha256:"))
            self.assertNotIn("token", json.dumps(row))

    def test_validation_commands_are_said_once_without_weakening_the_permissions(self):
        ticket = todo_ticket()
        settings = {"roles": {}, "unattended": {"validation_retries": 1}, "validation": {"test_suites": [
            {"directory": "tests", "pattern": "test_a.py"}, {"directory": "tests", "pattern": "test_b.py"}]}}
        commands = [te.validation_command(s) for s in settings["validation"]["test_suites"]]
        note = ("\nHarmony runs these checks itself before independent review; a failure comes back to you as a "
                "correction:\n" + "\n".join(f"- {c}" for c in commands) + "\n")
        writer = te.build_prompt("writer", ticket, None, settings, evidence_note=note)
        for command in commands:
            self.assertEqual(writer.count(command), 1, writer)
        self.assertIn("Validation commands (invocation-scoped permissions; run from the project root, only as "
                      "needed):\nthe checks listed below\n", writer)
        self.assertIn("The listed checks are permissions, not a checklist to execute. Do not run the full profile",
                      writer)
        before = te.build_prompt("writer", ticket, None, settings, evidence_note=note, before=True)
        for command in commands:
            self.assertEqual(before.count(command), 2)
        self.assertIn("The commands above are permissions, not a checklist to execute.", before)
        legacy = te.build_prompt("writer", ticket, None, settings, legacy=True, evidence_note=note)
        self.assertEqual(legacy.count(commands[0]), 2)  # a legacy claim keeps its approved prompt byte for byte
        partial = te.build_prompt("writer", ticket, None, settings, evidence_note=note.replace(f"- {commands[1]}\n", ""))
        self.assertEqual((partial.count(commands[0]), partial.count(commands[1])), (2, 1))  # the list stays whole
        reviewer_note = ("\nHarmony already ran these validation commands on this exact checkout, and they passed. "
                         "Do not repeat them; rely on this evidence and review the change itself:\n"
                         + "\n".join(f"- {c}: passed (log)" for c in commands) + "\n"
                         "Run a validation suite yourself only to confirm a specific finding you cannot settle by "
                         "reading the change.\n")
        reviewer = te.build_prompt("reviewer", ticket, None, settings, evidence_note=reviewer_note)
        self.assertNotIn("Validation commands", reviewer)
        for command in commands:
            self.assertEqual(reviewer.count(command), 1)
        self.assertIn("only to confirm a specific finding you cannot settle", reviewer)  # the exception is kept
        plain = te.build_prompt("reviewer", ticket, None, settings, evidence_note="")
        self.assertIn("Validation commands (invocation-scoped permissions; run from the project root, only as "
                      "needed):\n" + "\n".join(commands) + "\n", plain)


class PhaseContextLaunch(unittest.TestCase):
    """The real launch path: task_execution.recorder_invoke runs the recorder as a subprocess with the prompt on its
    stdin, and the recorder starts the provider CLI (here a fake `claude`/`codex` first on PATH) inheriting it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bin, self.runs, self.project, self.seen = root / "bin", root / "runs", root / "project", root / "seen"
        for path in (self.bin, self.runs, self.project, self.seen):
            path.mkdir()
        for name, events in (("claude", claude_events()), ("codex", codex_events(verdict("pass")))):
            fake = self.bin / name
            fake.write_text("#!/usr/bin/env python3\nimport sys\n"
                            f"open({str(self.seen / name)!r}, 'w').write(sys.stdin.read())\n"
                            f"sys.stdout.write({''.join(json.dumps(e) + chr(10) for e in events)!r})\n")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        config = te.parse_config({"execution": {"version": 1, "validation": PROFILE}})
        self.settings, problems = te.effective_settings(config, todo_ticket())
        self.assertEqual(problems, [])

    def prompt(self, role: str, review: dict | None = None, view: dict | None = None) -> str:
        board = context_budget._CaseBoard(view or context_view(decisions=["Keep the widget API stable"],
                                                               next_action="Finish the widget tests"))
        context = phase_context.build(board, 5, role, todo_ticket(), review)
        return te.build_prompt(role, todo_ticket(), review, self.settings, phase_context=context["note"])

    def launch(self, role: str, prompt: str) -> str:
        argv = te.build_invocation(role, self.settings)
        env = {k: v for k, v in os.environ.items() if k not in te.recorder.API_KEY_ENV + te.recorder.CODEX_API_KEY_ENV}
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        log = self.project / f"{role}.log"
        spec = {"task_id": "5", "role": role, "run_id": f"5-w1-{role}", "runs_dir": self.runs, "argv": argv,
                "environment": {}, "prompt": prompt, "project_root": self.project, "log": log}
        with mock.patch.dict(os.environ, env, clear=True):
            code = te.recorder_invoke(spec)
        self.assertEqual(code, 0, log.read_text())
        record = json.loads((self.runs / f"5-w1-{role}.json").read_text())
        self.assertEqual((record["outcome"]["cli"]["value"], record["role"]), ("success", role), record)
        return (self.seen / argv[0]).read_text()

    def test_the_claude_writer_receives_the_phase_context_on_its_stdin(self):
        prompt = self.prompt("writer")
        self.assertEqual(self.settings["roles"]["writer"]["provider"], "claude")
        seen = self.launch("writer", prompt)
        self.assertEqual(seen, prompt)
        self.assertIn("Task checkpoint handoff (revision 4): the ticket, board and graph are authoritative", seen)
        self.assertIn("- decisions:\n  - Keep the widget API stable\n", seen)
        self.assertIn("- next action: Finish the widget tests\n", seen)
        self.assertTrue(seen.endswith("Implement the task.\nWork only in this checkout. Do not commit, push, merge, "
                                      "publish or change global settings: those are separate human gates."))

    def test_the_codex_reviewer_receives_the_unverified_handoff_on_its_stdin(self):
        prompt = self.prompt("reviewer")
        self.assertEqual(self.settings["roles"]["reviewer"]["provider"], "codex")
        seen = self.launch("reviewer", prompt)
        self.assertEqual(seen, prompt)
        self.assertIn("Writer's checkpoint handoff (revision 4): the author's own unverified claims", seen)
        self.assertIn("- decisions:\n  - Keep the widget API stable\n", seen)
        self.assertNotIn("- next action", seen)
        self.assertIn(te.VERDICT_MARK, seen)

    def test_reviewer_stdin_preserves_constraints_failed_approaches_and_revision_bound_claims(self):
        view = context_view(invariants=["Keep dispatch paused"],
                            failed_approaches=["Retrying did not fix fixture authentication; logs/failed.json"],
                            verified=["Offline check passed; logs/check.json"], code_revision="checkout abc123",
                            evidence_refs=["logs/check.json"])
        view["evidence"].append({"ref": "logs/check.json", "status": "present"})
        seen = self.launch("reviewer", self.prompt("reviewer", view=view))
        for text in ("Keep dispatch paused", "Retrying did not fix fixture authentication", "logs/failed.json",
                     "reported verification (unverified)", "Offline check passed; logs/check.json",
                     "recorded code revision checkout abc123", "not independent evidence of the current checkout",
                     "Inspect the change yourself", "Handoff evidence: logs/check.json"):
            self.assertIn(text, seen)

    def test_the_claude_correction_receives_its_bounded_scope_and_closure_conditions_on_its_stdin(self):
        review = {"verdict": "fail", "summary": f"fail: {CODE['summary']}", "findings": [CODE]}
        prompt = self.prompt("correction", review)
        seen = self.launch("correction", prompt)
        self.assertEqual(seen, prompt)
        self.assertIn("Approved remaining scope: none recorded for this cycle", seen)
        self.assertIn("- finding 1 (AC1): closure condition: none recorded (not reconstructed)", seen)
        self.assertIn("Resolved findings: none recorded (no earlier review in this cycle).", seen)
        self.assertIn(f"Code findings to correct:\n- AC1: {CODE['summary']}", seen)
        self.assertNotIn("Implement the task.", seen)
        self.assertIn("Correct them.\n", seen)

    def test_the_codex_reviewer_receives_the_bounded_handoff_evidence_and_its_overflow_on_its_stdin(self):
        """Review-3 of #112 (AC8): many usable handoff references reach the provider bounded, whole, with the
        overflow and retrieval pointer; the required evidence statuses reach it untouched."""
        refs = [f"docs/evidence/reference-{i:02d}-" + "r" * 560 + ".md" for i in range(20)]
        view = context_view(changes=["Added clip_summary"], evidence_refs=[*refs, "logs/gone.log"])
        view["evidence"] += [{"ref": r, "status": "present"} for r in refs] + [{"ref": "logs/gone.log",
                                                                                 "status": "missing"}]
        prompt = self.prompt("reviewer", view=view)
        seen = self.launch("reviewer", prompt)
        self.assertEqual(seen, prompt)
        self.assertIn("Handoff evidence: " + refs[0] + ", " + refs[1], seen)
        self.assertIn(refs[3] + "\nHandoff overflow (bounded supplementary context; nothing required was dropped): "
                      "handoff evidence: 16 of 20 reference(s) not shown. Complete: `nlh --project . task checkpoint "
                      "get --task-id 5 --force --json`.\n", seen)
        self.assertNotIn(refs[4][:40], seen)
        self.assertIn("Handoff evidence not available (do not rely on it): logs/gone.log (missing).\n", seen)
        self.assertIn("Writer's checkpoint handoff (revision 4): the author's own unverified claims", seen)
        self.assertIn(te.VERDICT_MARK, seen)

    def test_the_claude_correction_receives_a_checkpoint_recorded_resolution_on_a_fresh_graph_on_its_stdin(self):
        """Review-3 of #112 (AC10): with no earlier review in the graph, a resolution the checkpoint records still
        reaches the correction, named as recorded only there; one the review still lists stays open."""
        other = finding("code", "label-wrong")
        view = context_view(decisions=["Keep the widget API stable"], review_findings=[
            {"id": "F1", "summary": CODE["summary"], "resolution": "the widget renders its title once"},
            {"id": "F2", "summary": other["summary"], "resolution": "the label was renamed"},
            {"id": "F3", "summary": "logs dropped", "resolution": ""}])
        review = {"verdict": "fail", "summary": f"fail: {other['summary']}", "findings": [other]}
        prompt = self.prompt("correction", review, view)
        seen = self.launch("correction", prompt)
        self.assertEqual(seen, prompt)
        self.assertIn("Resolved findings (resolution recorded in the checkpoint handoff):\n"
                      f"- F1: {CODE['summary']} (no readable review of this cycle records it; resolution recorded in "
                      "the checkpoint handoff (F1): the widget renders its title once)\n"
                      "Findings the checkpoint handoff records as resolved that the latest review still lists (open; "
                      f"the review's finding stands, not the handoff's resolution):\n- F2: {other['summary']}\n", seen)
        self.assertIn("Unresolved findings recorded in the handoff (not settled by anything here):\n- F3: logs "
                      "dropped\n", seen)
        self.assertIn("- finding 1 (AC1): closure recorded in the checkpoint handoff (F2): the label was renamed\n",
                      seen)
        self.assertIn(f"Code findings to correct:\n- AC1: {other['summary']}", seen)
        self.assertNotIn("Implement the task.", seen)
        self.assertIn("Correct them.\n", seen)


class PhaseContextWorker(ClassifiedFixture):
    """The production worker, without any opt-in: every phase gets the default context and records its measurement."""

    def prompts(self, calls: list[dict]) -> list[str]:
        return [c["prompt"] for c in calls]

    def attempts(self) -> list[dict]:
        return [a for a in self.active()["attempts"] if a["role"] in phase_context.ROLES]

    def handoff(self, **extra) -> dict:
        board = self.board_obj()
        revision = (board.checkpoint_context(5)["checkpoint"] or {}).get("revision", 0)
        board.update_checkpoint(5, {"decisions": ["Keep the widget API stable"],
                                    "relevant_files": ["tests/test_widget.py"],
                                    "open_questions": ["Which limit applies?"],
                                    "next_action": "Finish the widget tests", **extra}, expected_revision=revision)
        return board.checkpoint_context(5)

    def test_every_phase_gets_the_default_context_once_and_records_bytes_never_tokens(self):
        self.queued(5)
        before = self.handoff(review_findings=[{"id": "AC1", "summary": CODE["summary"],
                                                "resolution": "the widget renders its title"}])
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        writer, reviewer, correction, second = self.prompts(calls)
        self.assertIn("Task checkpoint handoff (revision 1): the ticket, board and graph are authoritative", writer)
        self.assertIn("- next action: Finish the widget tests\n", writer)
        self.assertIn("- decisions:\n  - Keep the widget API stable\n", writer)
        self.assertIn("Implement the task.\n", writer)
        for revision, prompt in ((2, reviewer), (3, second)):
            self.assertIn(f"Writer's checkpoint handoff (revision {revision}): the author's own unverified claims", prompt)
            self.assertIn("- open questions:\n  - Which limit applies?\n", prompt)
            self.assertNotIn("- next action", prompt)
            self.assertIn(te.VERDICT_MARK, prompt)
        self.assertIn("Approved remaining scope: none recorded for this cycle", correction)
        self.assertIn("- finding 1 (AC1): closure recorded in the checkpoint handoff (AC1): the widget renders its "
                      "title\n", correction)
        # The handoff's recorded resolution is overridden by the review still listing the finding, and said to be.
        self.assertIn("Resolved findings: none recorded.\nFindings the checkpoint handoff records as resolved that "
                      "the latest review still lists (open; the review's finding stands, not the handoff's "
                      f"resolution):\n- AC1: {CODE['summary']}\n", correction)
        self.assertIn(f"Code findings to correct:\n- AC1: {CODE['summary']}", correction)
        self.assertNotIn("Implement the task.", correction)
        self.assertIn("Correct them.\n", correction)
        command = te.validation_command(PROFILE["test_suites"][0])
        for prompt in (writer, reviewer, correction, second):
            self.assertEqual(prompt.count(command), 1, prompt)  # listed once, never repeated
            self.assertEqual(prompt.count("Task checkpoint handoff") + prompt.count("Writer's checkpoint handoff"), 1)
            self.assertNotIn("Complete on demand", prompt)  # the budgeted experiment stays off
        attempts = self.attempts()
        self.assertEqual(len(attempts), 4)
        for attempt, prompt in zip(attempts, (writer, reviewer, correction, second)):
            context = attempt["context"]
            self.assertFalse(context["budgeted"])
            self.assertEqual(context["prompt_bytes"], len(prompt.encode("utf-8")))
            recorded = context["phase_context"]
            self.assertEqual(recorded["kind"], phase_context.KIND)
            self.assertTrue(recorded["version"].startswith("sha256:"))
            self.assertEqual(sum(recorded["sections"].values()), recorded["bytes"])
            self.assertEqual(recorded["unit"], phase_context.UNIT)
            self.assertEqual(recorded["overflow"], [])
        versions = [a["context"]["phase_context"]["version"] for a in attempts]
        self.assertNotEqual(versions[1], versions[3])  # newly completed correction has a fresh recorded handoff
        self.assertEqual(len(set(versions)), 4)
        measured = te.execution_measurement(self.workflow, self.runs, 5)
        self.assertEqual(measured["bytes"]["runs_with_phase_context"], 4)
        self.assertEqual(measured["bytes"]["prompt"],
                         sum(len(p.encode("utf-8")) for p in (writer, reviewer, correction, second)))
        after = self.board_obj().checkpoint_context(5)
        self.assertEqual(after['checkpoint']['revision'], 3)
        self.assertEqual(after['handoff']['decisions'], before['handoff']['decisions'])
        self.assertTrue(any('Completed implementation [' in c for c in after['handoff']['changes']))

    def test_failed_approaches_and_verified_results_reach_the_next_attempt_tied_to_their_checkout(self):
        # Task 113: a concise record of what failed and what was verified, bound to the checkout it holds for, is
        # carried forward so no attempt investigates or repeats it again; the reviewer stays independent of it.
        self.queued(5)
        recorded = self.handoff(failed_approaches=["Clipping in the view: the widget re-renders the full title"],
                                verified=["tests/test_widget.py passed with the clip in summary.py"])
        self.assertEqual(recorded["handoff"]["code_revision"], "checkout tree-1")
        board = self.board_obj()
        self.tree = "tree-2"  # a later write of other fields carries the revision the results hold for
        board.update_checkpoint(5, {"next_action": "Finish the widget tests"},
                                expected_revision=recorded["checkpoint"]["revision"])
        self.assertEqual(board.checkpoint_context(5)["handoff"]["code_revision"], "checkout tree-1")
        self.tree = "tree-1"
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        writer, reviewer, correction, second = self.prompts(calls)
        for prompt in (writer, correction):
            self.assertIn("- failed approaches:\n  - Clipping in the view: the widget re-renders the full title\n",
                          prompt)
            self.assertIn("- verified:\n  - tests/test_widget.py passed with the clip in summary.py\n", prompt)
            self.assertIn("- code revision: checkout tree-1\n", prompt)
            self.assertIn(te.OUTPUT_GUIDANCE, prompt)
        for prompt in (reviewer, second):
            self.assertIn("- failed approaches:\n  - Clipping in the view: the widget re-renders the full title\n", prompt)
            self.assertIn("- reported verification (unverified):\n  - tests/test_widget.py passed with the clip in summary.py\n", prompt)
            self.assertIn("recorded code revision checkout tree-1", prompt)
            self.assertIn("not independent evidence of the current checkout", prompt)
            self.assertNotIn(te.OUTPUT_GUIDANCE, prompt)

    def test_a_partial_result_write_never_moves_retained_results_to_another_checkout(self):
        # Task 113 review 2: results recorded on tree-1 that a later write omits are never presented as holding for
        # tree-2; the write restates or drops them, names the revision itself, or is refused with nothing written.
        self.queued(5)
        recorded = self.handoff(failed_approaches=["Clipping in the view"], verified=["test_widget.py passed"])
        board = self.board_obj()
        revision = recorded["checkpoint"]["revision"]
        self.tree = "tree-2"
        with self.assertRaisesRegex(Exception, r"retained failed_approaches, verified hold for checkout tree-1, "
                                               r"not checkout tree-2") as caught:
            board.update_checkpoint(5, {"changes": ["Clip in summary.py"]}, expected_revision=revision)
        self.assertEqual(caught.exception.code, 409)
        after = board.checkpoint_context(5)
        self.assertEqual(after["checkpoint"]["revision"], revision)  # nothing written
        self.assertEqual(after["handoff"]["code_revision"], "checkout tree-1")
        board.update_checkpoint(5, {"changes": ["Clip in summary.py"], "failed_approaches": ["Clipping in the view"],
                                    "verified": []}, expected_revision=revision)  # restated and dropped: reconciled
        handoff = board.checkpoint_context(5)["handoff"]
        self.assertEqual((handoff["code_revision"], handoff["verified"]), ("checkout tree-2", []))
        revision += 1
        board.update_checkpoint(5, {"verified": ["test_widget.py passed on tree-2"]}, expected_revision=revision)
        revision += 1  # the same checkout: the retained results already hold for it
        self.assertEqual(board.checkpoint_context(5)["handoff"]["changes"], ["Clip in summary.py"])
        self.tree = "tree-3"
        board.update_checkpoint(5, {"verified": ["checked by hand"], "code_revision": "checkout tree-2"},
                                expected_revision=revision)  # an explicitly named revision is the writer's claim
        self.assertEqual(board.checkpoint_context(5)["handoff"]["code_revision"], "checkout tree-2")
        board.update_checkpoint(5, {"verified": ["test_widget.py passed on tree-3"]}, expected_revision=revision + 1,
                                reset=True)  # nothing carries over a reset
        self.assertEqual(board.checkpoint_context(5)["handoff"]["code_revision"], "checkout tree-3")

    def test_a_closure_the_reviewer_recorded_reaches_the_correction_through_the_review_evidence(self):
        """The production reader (parse_verdict, the review evidence file, review_from_evidence) keeps a finding's
        recorded closure, so the correction is told it as recorded; a second defect on the same criterion borrows
        nothing from the handoff's resolution of the first."""
        self.queued(5)
        self.handoff(review_findings=[{"id": "AC1", "summary": CODE["summary"],
                                       "resolution": "the widget renders its title"}])
        closed = finding("code", "widget-clipped", closure="the title is clipped once, at its limit")
        state, calls = self.go(review("fail", closed, finding("code", "widget-shadowed")))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        correction = self.prompts(calls)[2]
        self.assertIn("Actionable findings and their recorded closure conditions:\n"
                      "- finding 1 (AC1): closure recorded in the review evidence: the title is clipped once, at its "
                      "limit\n"
                      "- finding 2 (AC1): closure condition: none recorded (not reconstructed); the next independent "
                      "review judges it against AC1\n", correction)
        closures = correction[correction.index("Actionable findings and their recorded closure conditions:"):
                              correction.index("Resolved findings")]
        self.assertNotIn("the widget renders its title", closures)  # the handoff's resolution of another defect
        # That other defect, which this review does not list, is delivered as the checkpoint records it (AC10).
        self.assertIn("Resolved findings (resolution recorded in the checkpoint handoff):\n"
                      f"- AC1: {CODE['summary']} (no readable review of this cycle records it; resolution recorded in "
                      "the checkpoint handoff (AC1): the widget renders its title)\n", correction)
        ref = next(n for n in self.graph()["nodes"] if n["type"] == "review")["evidence_refs"][0]
        evidence = json.loads((Path(self.board_obj().project_root) / ref).read_text())
        self.assertEqual(evidence["findings"][0]["closure"], "the title is clipped once, at its limit")
        self.assertNotIn("closure", evidence["findings"][1])

    def test_typed_findings_keep_a_recorded_closure_and_refuse_a_malformed_one(self):
        kept = te.typed_findings([{**CODE, "closure": "  the title renders once "},
                                  {**CODE, "summary": "other", "resolution": "fixed by renaming"}, CODE])
        self.assertEqual(kept, [{**CODE, "closure": "the title renders once"},
                                {**CODE, "summary": "other", "resolution": "fixed by renaming"}, CODE])
        for bad in ({**CODE, "closure": ""}, {**CODE, "closure": 7}, {**CODE, "resolution": "x" * 1001}):
            self.assertIsNone(te.typed_findings([bad]))
        verdict = te.parse_verdict(te.VERDICT_MARK + " " + json.dumps(
            {"verdict": "fail", "summary": "s", "findings": [{**CODE, "closure": "done when clipped once"}]}))
        self.assertEqual(verdict["findings"], [{**CODE, "closure": "done when clipped once"}])
        doc = {"verdict": "fail", "summary": "s", "findings": [{**CODE, "closure": "done when clipped once"}]}
        self.assertEqual(te.review_from_evidence(doc, "x.review.json")["findings"][0]["closure"],
                         "done when clipped once")

    def test_a_missing_checkpoint_is_named_as_absent_then_created_at_completed_writer_handoff(self):
        self.queued(5)
        path = self.workflow / "checkpoints" / "5.json"
        if path.exists():
            path.unlink()
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assertIn("Task checkpoint: none is recorded for this task yet; there is no earlier handoff.\n", calls[0]['prompt'])
        for prompt in self.prompts(calls)[1:]:
            self.assertIn('handoff (revision', prompt)
            self.assertIn('Completed implementation [', prompt)
        self.assertTrue(path.exists())
        for attempt in self.attempts():
            self.assertTrue(attempt["context"]["phase_context"]["version"].startswith("sha256:"))

    def test_a_malformed_checkpoint_is_reported_unreadable_and_left_as_it_is(self):
        self.queued(5)
        path = self.workflow / "checkpoints" / "5.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        original = b"{not json\r\n"
        path.write_bytes(original)
        state, calls = self.go(review("fail", CODE))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer")
        for prompt in self.prompts(calls):
            self.assertIn("Task checkpoint: unreadable (", prompt)
            self.assertIn("it is left as is and never repaired by a phase. Complete: "
                          f"read canonical checkpoint file `{path}` directly; no installed board CLI is needed.",
                          prompt)
            self.assertNotIn("{not json", prompt)
        self.assertEqual(path.read_bytes(), original)

    def test_resolved_findings_and_their_evidence_reach_the_next_correction(self):
        self.corrections_change_checkout = True
        other = finding("code", "label-wrong")
        state, calls = self.go(review("fail", CODE), review("fail", other), review("pass"))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer", "correction", "reviewer")
        first, second = calls[2]["prompt"], calls[4]["prompt"]
        self.assertIn("Resolved findings: none recorded (no earlier review in this cycle).\n", first)
        # No handoff records a resolution: the earlier finding is named as no longer listed, not as resolved.
        self.assertIn("Resolved findings: none recorded.\nEarlier findings the latest review no longer lists, with no "
                      "recorded resolution (not treated as resolved; a reworded finding may still be open):\n"
                      f"- AC1: {CODE['summary']} (recorded by review-1, ", second)
        self.assertIn("; not listed by the latest review, ", second)
        self.assertNotIn("Resolved findings (resolution recorded", second)
        self.assertIn(f"Code findings to correct:\n- AC1: {other['summary']}", second)
        self.assertNotIn(f"Code findings to correct:\n- AC1: {CODE['summary']}", second)
        board = self.board_obj()
        refs = [n["evidence_refs"] for n in self.graph()["nodes"] if n["type"] == "review"]
        self.assertTrue(all(refs[:2]))
        for ref in refs[0]:  # the evidence named is the recorded review file, never its contents
            self.assertIn(ref, second)
            self.assertTrue((Path(board.project_root) / ref).is_file())

    def test_a_resolution_the_handoff_records_reaches_the_next_correction_with_its_record(self):
        self.corrections_change_checkout = True
        self.queued(5)
        self.handoff(review_findings=[{"id": "F1", "summary": CODE["summary"],
                                       "resolution": "the widget renders its title once"}])
        other = finding("code", "label-wrong")
        state, calls = self.go(review("fail", CODE), review("fail", other), review("pass"))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer", "correction", "reviewer")
        first, second = calls[2]["prompt"], calls[4]["prompt"]
        self.assertIn("- finding 1 (AC1): closure recorded in the checkpoint handoff (F1): the widget renders its "
                      "title once\n", first)
        self.assertIn("Resolved findings (resolution recorded in the checkpoint handoff):\n"
                      f"- AC1: {CODE['summary']} (recorded by review-1, ", second)
        self.assertIn("; resolution recorded in the checkpoint handoff (F1): the widget renders its title once)\n",
                      second)
        self.assertNotIn("Earlier findings the latest review no longer lists", second)
        # The second defect shares the criterion, not the identity: it borrows no closure.
        self.assertIn("- finding 1 (AC1): closure condition: none recorded (not reconstructed)", second)

    def test_a_checkpoint_recorded_resolution_reaches_the_first_correction_of_a_fresh_graph(self):
        """Review-3 of #112 (AC10): the first correction of a workflow answers the only review in its graph, and a
        resolution the checkpoint records for another finding still reaches it through the production worker, named
        as recorded only in the checkpoint; the same record on the second correction names the review that recorded
        the finding."""
        self.corrections_change_checkout = True
        self.queued(5)
        self.handoff(review_findings=[{"id": "F1", "summary": CODE["summary"],
                                       "resolution": "the widget renders its title once"}])
        other = finding("code", "label-wrong")
        state, calls = self.go(review("fail", other), review("fail", CODE), review("pass"))
        self.assertEqual(state, "awaiting_gate")
        self.assert_roles(calls, "writer", "reviewer", "correction", "reviewer", "correction", "reviewer")
        first, second = calls[2]["prompt"], calls[4]["prompt"]
        self.assertIn("Resolved findings (resolution recorded in the checkpoint handoff):\n"
                      f"- F1: {CODE['summary']} (no readable review of this cycle records it; resolution recorded in "
                      "the checkpoint handoff (F1): the widget renders its title once)\n", first)
        self.assertNotIn("no earlier review in this cycle", first)
        self.assertIn(f"Code findings to correct:\n- AC1: {other['summary']}", first)
        self.assertNotIn("Implement the task.", first)
        # The second review lists the finding the handoff calls resolved: open, and the earlier review's finding
        # (label-wrong) is named as no longer listed, not resolved.
        self.assertIn("Resolved findings: none recorded.\nFindings the checkpoint handoff records as resolved that "
                      "the latest review still lists (open; the review's finding stands, not the handoff's "
                      f"resolution):\n- F1: {CODE['summary']}\n", second)
        self.assertIn("Earlier findings the latest review no longer lists, with no recorded resolution (not treated "
                      f"as resolved; a reworded finding may still be open):\n- AC1: {other['summary']} (recorded by "
                      "review-1, ", second)
        self.assertIn("- finding 1 (AC1): closure recorded in the checkpoint handoff (F1): the widget renders its "
                      "title once\n", second)
        for attempt in self.attempts():
            self.assertEqual(attempt["context"]["phase_context"]["overflow"], [])

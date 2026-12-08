"""The whole unattended handoff: an approved queue runs, recovers within its limits and reports truthfully.

Production queue, worker, recorder, graph and ledger code; only the provider, the validation suites and the
checkout fingerprint are simulated, so no model, test suite or git command runs.
"""
import contextlib
import io
import json
import os
import pty
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from test_task_kickoff import (ROOT, Died, QueueFixture, claude_events, codex_events, default_reply, ok_probe,
                               recorder_alive, run_recorder, running_record, task_graph, task_queue, te, todo_ticket,
                               verdict)

from harmony import command_tee, task_cancellation, task_evidence, task_execution_runner  # noqa: E402

PASS = "test_widget (m.T) ... ok\n\nRan 3 tests in 0.1s\n\nOK\n"
SKIPPED = "test_page (m.T) ... skipped 'node with jsdom not available (set HARMONY_JSDOM_PATH)'\n\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n"
DEFECT = "FAIL: test_widget (m.T)\n\nRan 3 tests in 0.1s\n\nFAILED (failures=1)\n"
NO_CHROME = "test_page (m.T) ... skipped 'headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)'\n\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n"
# The widget criterion (AC1) is proved by its explicitly bound browser test, as its simulated output reports it.
BROWSER_PROFILE = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py",
                                    "proves": {"AC1": ["T.test_widget"]}}], "jsdom_path": "/abs/node_modules"}
BROWSER_CRITERIA = ["the browser shows the widget"]


class Simulated(QueueFixture):
    limits = {"validation_retries": 2, "recovery_retries": 2}
    ceiling = 1

    def setUp(self) -> None:
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE}})
        (self.repo / "tests").mkdir(exist_ok=True)
        # As its simulated output reports: a browser test of the widget, skipped unless jsdom is there.
        (self.repo / "tests" / "test_widget.py").write_text('@unittest.skipUnless(JSDOM, "jsdom required")\n'
                                                            'class T(unittest.TestCase):\n'
                                                            '    def test_widget(self): pass\n')
        self.suite_outputs: list[str] = []
        self.suite_runs: list[dict] = []
        self.tree = "tree-1"
        for name, value in (("RUN_SUITE", self.run_suite), ("FINGERPRINT", lambda root: self.tree)):
            patcher = mock.patch.object(task_evidence, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        backoff = mock.patch.object(te, "RECOVERY_BACKOFF_S", 0)
        backoff.start()
        self.addCleanup(backoff.stop)

    def run_suite(self, spec: dict) -> dict:
        self.suite_runs.append(spec)
        return {"exit_code": 1 if (self.suite_outputs[:1] or [PASS])[0] == DEFECT else 0,
                "output": self.suite_outputs.pop(0) if self.suite_outputs else PASS, "error": None}

    def queued(self, *ids: int, **ticket) -> None:
        for task_id in ids:
            self.write(todo_ticket(task_id, **ticket))
            self.assertEqual(self.add(task_id)[1]["queued"], True)

    def lanes(self, task_id: int) -> str:
        return self.ticket(task_id)["board"]["stage"]

    def launched(self, task_id: int) -> list[str]:
        return [wf for t, wf, _ in self.launches if t == task_id]

    def result(self, task_id: int) -> dict:
        return next(t for t in self.queue()["results"]["tasks"] if t["task_id"] == task_id)

    def seed_evidence(self, task_id: int, **records) -> None:
        store = te.Ledger(self.workflow, task_id)
        with store.locked():
            ledger = store.load()
            ledger["validation_evidence"] = {**(ledger.get("validation_evidence") or {}), **records}
            store.write(ledger)

    def lose_worker(self, task_id: int, after_calls: int, reply=None) -> list[dict]:
        """The last dispatched worker dies after `after_calls` provider runs; the lock falls as a process exit's does."""
        index = max(i for i, launch in enumerate(self.launches) if launch[0] == task_id)
        _, workflow_id, token = self.launches[index]
        invoke, calls = self.genuine(reply)

        def dying(spec):
            if len(calls) >= after_calls:
                raise Died()
            return invoke(spec)
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), task_id, workflow_id, token, runs_dir=self.runs, invoke=dying,
                          config=self.httpd.execution_config, lock=self.locks[index])
        self.locks[index].close()
        return calls


class WholeHandoff(Simulated):
    def test_a_queue_runs_through_every_interruption_without_a_human_or_a_duplicate(self):
        self.queued(5, 6, 7, 8, 9, acceptance_criteria=BROWSER_CRITERIA)
        blocked = self.ticket(7)
        blocked["blocker"] = {"reason": "Dependency is incomplete", "human_action": "Complete the dependency first"}
        self.write(blocked)

        # 5: browser evidence is missing, then collected. No writer or human is involved in collecting it.
        self.suite_outputs = [SKIPPED]
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertEqual(self.ledger(5)["active"]["recovery"]["validation_retries"], 1)
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])

        # 6: findings repeat until the correction ceiling; independent work continues past it.
        self.tree = "tree-6"
        self.assertEqual(self.run_to_end(6, default_reply("fail")), "review_failed")
        # 7 is blocked in the middle of the queue: parked with its own decision, and 8 still runs.
        self.assertEqual(self.chain()["dispatched"], [(8, "8-w1")])
        self.assertEqual(self.ticket(7)["blocker"], blocked["blocker"])

        # 8: the worker is lost after implementing, and the queue resumes the same workflow on its next phase.
        self.tree = "tree-8"
        self.assertEqual(len(self.lose_worker(8, 1)), 1)
        self.assertEqual(self.chain()["dispatched"], [(8, "8-w1")])
        self.assertEqual(self.lanes(8), "In Progress")
        calls_after = []

        def reply(n, spec):
            calls_after.append(spec["role"])
            return default_reply()(n, spec)
        self.assertEqual(self.run_to_end(8, reply), "awaiting_gate")
        self.assertEqual(calls_after, ["reviewer"])  # implementation is never repeated
        self.assertEqual(self.chain()["dispatched"], [(9, "9-w1")])

        self.tree = "tree-9"
        self.assertEqual(self.run_to_end(9), "awaiting_gate")
        for _ in range(3):
            self.assertEqual(self.chain()["dispatched"], [])
            self.board()

        # One launch per workflow, plus exactly one bounded recovery of 8.
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1", "6-w1", "8-w1", "8-w1", "9-w1"])
        results = self.queue()["results"]
        self.assertEqual({t["task_id"]: t["status"] for t in results["tasks"]},
                         {5: "ready_for_review", 6: "needs_decision", 7: "needs_decision", 8: "ready_for_review",
                          9: "ready_for_review"})
        self.assertEqual(results["counts"]["ready_for_review"], 3)
        self.assertEqual(results["counts"]["needs_decision"], 2)
        self.assertEqual(results["counts"]["completed"], 0)  # nothing is called complete before the human gate
        self.assertEqual(self.result(8)["recovery"]["recovery_retries"], 1)
        self.assertEqual(self.result(8)["recovery"]["events"][0]["kind"], "worker_retry")
        self.assertEqual(self.result(6)["review"]["outcome"], "fail")
        self.assertEqual(self.result(6)["review"]["corrections"], 1)
        decisions = {d["task_id"]: d["decision"] for d in results["decisions"]}
        self.assertEqual(decisions[7], "Complete the dependency first")
        self.assertIn("Decide whether", decisions[6])
        self.assertIn("Final human review", decisions[5])
        # Final review and the other permissions stay separate.
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")
        self.assertEqual(self.ledger(5)["active"]["state"], "awaiting_gate")


class EvidenceChecks(Simulated):
    def test_failed_suite_goes_to_correction_with_no_reviewer_spent_and_bounded_by_the_ceiling(self):
        self.queued(5)
        self.suite_outputs = [DEFECT, PASS]
        invoke, calls = self.genuine()
        trees = iter(["tree-2"])

        def reply(n, spec):
            if spec["role"] == "correction":
                self.tree = next(trees)
            return default_reply()(n, spec)
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "correction", "reviewer"])
        self.assertIn("Validation failed before independent review", calls[1]["prompt"])
        graph = self.graph()
        self.assertEqual(task_graph.node(graph, "review-1")["outcome"], "fail")
        self.assertEqual(task_graph.node(graph, "review-2")["outcome"], "pass")
        self.worker_exits()
        result = self.result(5)
        self.assertEqual(result["review"]["validation_failures"], 1)
        self.assertEqual((result["review"]["rounds"], result["review"]["outcome"]), (1, "pass"))
        self.assertEqual(result["review"]["corrections"], 1)

    def test_validation_failure_alone_never_passes_and_exhausts_the_ceiling(self):
        self.queued(5)
        self.suite_outputs = [DEFECT, DEFECT]
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.assertEqual(state, "review_failed")
        self.assertEqual([c["role"] for c in calls], ["writer", "correction"])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], "Review failed; correction limit reached.")
        self.assertEqual(self.result(5)["review"]["outcome"], "not_run")  # never reported as a failed reviewer
        attempts = self.ledger(5)["history"][-1]["attempts"]
        self.assertEqual(attempts[-1]["role"], "validator")
        # Cancellation's settled-attempt check accepts it with no recorder run, and only with none.
        validator = {"attempts": [attempts[-1]]}
        self.assertEqual(task_cancellation._attempt_reasons(validator, 5, self.runs), [])
        (self.runs / f"{attempts[-1]['run_id']}.json").write_text("{}")
        self.assertTrue(task_cancellation._attempt_reasons(validator, 5, self.runs))

    def test_current_evidence_is_reused_and_a_changed_checkout_invalidates_it(self):
        self.queued(5)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict(next(reviews))), 0
            return claude_events(), 0
        invoke, calls = self.genuine(reply)
        te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "correction", "reviewer"])
        self.assertEqual(len(self.suite_runs), 1)  # the correction changed nothing, so the evidence still holds
        self.assertIn("Do not repeat them", calls[1]["prompt"])
        evidence = self.ledger(5)["validation_evidence"]["tests/test_widget.py"]
        self.assertEqual((evidence["state"], evidence["fingerprint"]), ("passed", "tree-1"))

        known = {"tests/test_widget.py": evidence}
        plan = self.ledger(5)["active"]["evidence_plan"]
        self.tree = "tree-2"
        collected = task_evidence.collect(self.board_obj(), 5, "5-w1", plan, {}, known, lock_fd=None, now="now")
        self.assertEqual(collected["reused"], [])
        self.assertEqual(len(self.suite_runs), 2)
        changed = {**plan, "checks": [{**plan["checks"][0], "sha": "other-profile"}]}
        collected = task_evidence.collect(self.board_obj(), 5, "5-w1", changed, {}, collected["results"], lock_fd=None,
                                          now="now")
        self.assertEqual(len(self.suite_runs), 3)  # the check itself changed

    def test_a_checkout_without_a_fingerprint_never_reuses_evidence(self):
        self.tree = None
        plan = task_evidence.derive(todo_ticket(5), {"validation": BROWSER_PROFILE}, self.repo)
        known = {}
        for count in (1, 2):
            known = task_evidence.collect(self.board_obj(), 5, "5-w1", plan, {}, known, lock_fd=None, now="n")["results"]
            self.assertEqual(len(self.suite_runs), count)

    def test_a_checkout_changing_during_validation_is_missing_evidence(self):
        plan = task_evidence.derive(todo_ticket(5), {"validation": BROWSER_PROFILE}, self.repo)
        trees = iter(["a", "b"])
        with mock.patch.object(task_evidence, "FINGERPRINT", lambda root: next(trees)):
            collected = task_evidence.collect(self.board_obj(), 5, "w", plan, {}, {}, lock_fd=None, now="n")
        self.assertIn("changed while validation ran", collected["missing"][0]["why"])

    def test_classification_reads_the_runner_never_prose(self):
        check = {"browser": True}
        for output, code, expected in ((PASS, 0, "passed"), (SKIPPED, 0, "missing"), (DEFECT, 1, "failed"),
                                       ("All tests passed, trust me", 0, "missing"), ("Traceback", 1, "missing"),
                                       ("\nRan 0 tests in 0.0s\n\nOK\n", 0, "missing"),
                                       ("Ran 0 tests in 0.0s\n\nNO TESTS RAN\n", 5, "missing")):
            with self.subTest(output=output):
                self.assertEqual(task_evidence._classify(check, {"output": output, "exit_code": code})[0], expected)
        # Whatever a browser test needed, a skip means it did not run; the reasons are the suites' own.
        for reason in ("headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)", "jsdom required",
                       "Chrome could not start here, so this browser check did not run: chrome exited SIGABRT",
                       "node not available"):
            with self.subTest(reason=reason):
                output = f"t ... skipped '{reason}'\n\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n"
                state, why, _, _ = task_evidence._classify(check, {"output": output, "exit_code": 0})
                self.assertEqual((state, why), ("missing", "browser checks were skipped: " + reason))
        # An unrelated skip (a live Companion) is reported, and not a missing browser check.
        live = ("t ... skipped 'set HARMONY_LIVE_COMPANION=http://127.0.0.1:8766 to check a running Companion, "
                "read-only'\n\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n")
        state, _, _, skips = task_evidence._classify(check, {"output": live, "exit_code": 0})
        self.assertEqual((state, len(skips)), ("passed", 1))
        # A skip the runner counted but whose reason cannot be read is not assumed to be unrelated.
        unread = "t ... ok\n\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n"
        self.assertEqual(task_evidence._classify(check, {"output": unread, "exit_code": 0})[0], "missing")
        for output in (SKIPPED, NO_CHROME, unread):  # a task with no browser criterion does not require them
            self.assertEqual(task_evidence._classify({"browser": False}, {"output": output, "exit_code": 0})[0], "passed")
        self.assertEqual(task_evidence._classify(check, {"output": "", "exit_code": None, "error": "timed out"})[1],
                         "timed out")

    def test_a_browser_criterion_is_recognised_however_it_is_written(self):
        for criterion in ("Browser shows the widget", "The layout holds in Chrome", "the UI shows it", "a DOM update"):
            with self.subTest(criterion=criterion):
                plan = task_evidence.derive(todo_ticket(5, acceptance_criteria=[criterion]),
                                            {"validation": BROWSER_PROFILE}, self.repo)
                self.assertTrue(plan["checks"][0]["browser"])
        plan = task_evidence.derive(todo_ticket(5, acceptance_criteria=["the guide is improved"]),
                                    {"validation": BROWSER_PROFILE}, self.repo)
        self.assertFalse(plan["checks"][0]["browser"])

    def test_required_browser_tests_skipped_for_chrome_are_missing_never_passing_evidence(self):
        self.queued(5, 6, acceptance_criteria=BROWSER_CRITERIA)
        self.suite_outputs = [NO_CHROME] * 3
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.assertEqual(state, "stopped")
        self.assertEqual([c["role"] for c in calls], ["writer"])  # no reviewer is told it passed
        self.assertEqual(self.ledger(5)["validation_evidence"]["tests/test_widget.py"]["state"], "missing")
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertIn("headless Chrome", self.queue()["parked"][0]["reason"])
        self.assertEqual(self.result(5)["validation"][0]["state"], "missing")

    def test_the_reviewer_is_told_only_of_passes_of_the_plan_on_this_checkout(self):
        self.queued(5)
        old = {"state": "passed", "command": "python3 -B -m unittest discover -s old -p test_old.py",
               "summary": "9 tests · OK", "log": "old.log", "fingerprint": "tree-1", "check_sha": "gone"}
        self.seed_evidence(5, **{"old/test_old.py": old})  # the same checkout, but no longer a check of the plan
        invoke, calls = self.genuine()
        te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[0])
        reviewer = next(c for c in calls if c["role"] == "reviewer")
        self.assertIn("Do not repeat them", reviewer["prompt"])
        self.assertNotIn("test_old.py", reviewer["prompt"])

        plan = self.ledger(5)["active"]["evidence_plan"]
        known = self.ledger(5)["validation_evidence"]
        self.assertEqual(len(task_evidence.current_records(plan, known, "tree-1")), 1)
        for fingerprint in ("tree-2", None):  # a later checkout, or one that cannot be established
            self.assertEqual(task_evidence.current_records(plan, known, fingerprint), [])
        self.tree = "tree-2"
        self.assertEqual(task_evidence.prompt_note("reviewer", plan, known, self.repo), "")
        self.tree = "tree-1"
        other = {**plan, "checks": [{**plan["checks"][0], "sha": "other-profile"}]}
        self.assertEqual(task_evidence.prompt_note("reviewer", other, known, self.repo), "")

    def test_browser_criterion_without_a_capable_suite_parks_before_any_model_runs(self):
        (self.repo / "tests" / "test_widget.py").write_text("# plain tests\n")
        self.queued(5, acceptance_criteria=["the browser shows the widget"])
        self.queued(6)
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.assertEqual((state, calls, self.suite_runs), ("stopped", [], []))
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        parked = self.queue()["parked"][0]
        self.assertIn("needs browser evidence", parked["reason"])
        self.assertEqual(self.lanes(5), "Blocked")
        self.assertEqual(self.result(5)["status"], "needs_decision")

    def test_missing_evidence_past_its_limit_escalates_and_is_not_a_code_defect(self):
        self.queued(5, 6, acceptance_criteria=BROWSER_CRITERIA)
        self.suite_outputs = [SKIPPED] * 3
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.assertEqual(state, "stopped")
        self.assertEqual(len(self.suite_runs), 3)  # the first run and its two retries
        self.assertEqual([c["role"] for c in calls], ["writer"])  # no reviewer and no correction are spent
        recovery = self.ledger(5)["active"]["recovery"]
        self.assertEqual(recovery["validation_retries"], 2)
        self.assertEqual([e["kind"] for e in recovery["events"]], ["validation_retry"] * 2 + ["escalation"])
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertIn("still missing after 2 of 2", self.queue()["parked"][0]["reason"])
        self.assertEqual(self.lanes(5), "Blocked")

    def test_writer_prompt_names_the_required_checks_and_a_claim_without_limits_runs_no_validation(self):
        self.queued(5, acceptance_criteria=BROWSER_CRITERIA)
        invoke, calls = self.genuine()
        te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[0])
        self.assertIn("Harmony runs these checks itself", calls[0]["prompt"])
        self.assertIn("(browser checks must run, not skip)", calls[0]["prompt"])
        plan = self.ledger(5)["active"]["evidence_plan"]
        self.assertEqual(plan["checks"][0]["id"], "tests/test_widget.py")
        self.assertEqual(plan["gaps"], [])

        self.configure({"execution": {"version": 1, "correction_ceiling": 0}})
        self.write(todo_ticket(6))
        self.start(6, request_id="start-without-limits")
        before = len(self.suite_runs)
        invoke, calls = self.genuine()
        te.run_worker(self.board_obj(), 6, "6-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[-1])
        self.assertEqual(len(self.suite_runs), before)
        self.assertNotIn("Harmony runs these checks", calls[0]["prompt"])
        self.assertNotIn("evidence_plan", self.ledger(6)["active"])


class Limits(Simulated):
    def test_limits_are_covered_by_the_approval_and_checked_at_parse(self):
        before = te.effective_settings(te.parse_config({"execution": {"version": 1, "validation": BROWSER_PROFILE}}),
                                       todo_ticket())[0]
        after = te.effective_settings(self.httpd.execution_config(), todo_ticket())[0]
        self.assertNotIn("unattended", before)  # a project without them keeps every existing digest and approval
        self.assertEqual(after["unattended"], self.limits)
        self.assertNotEqual(te.execution_digest(todo_ticket(), before), te.execution_digest(todo_ticket(), after))
        self.assertEqual(te.execution_offer(todo_ticket(), after, "sha")["unattended"], self.limits)
        for bad in ({"validation_retries": 9}, {"recovery_retries": True}, {"other": 1}, []):
            config = te.parse_config({"execution": {"version": 1, "unattended": bad}})
            self.assertFalse(config["enabled"], bad)
            self.assertIn("unattended", config["problem"])
        self.assertEqual(te.parse_config({"execution": {"version": 1, "unattended": {}}})["unattended"],
                         {"validation_retries": 2, "recovery_retries": 2})

    def test_an_approved_queue_needs_no_new_approval_for_validation_correction_rereview_or_recovery(self):
        self.write(todo_ticket(5, granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.decide_approval(5, request)
        self.assertEqual(self.ledger(5)["active"]["authorization"]["state"], "authorized_approval")
        count = len(self.ticket(5)["approval_requests"])
        self.lose_worker(5, 1)
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            return (codex_events(verdict(next(reviews))), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        self.assertEqual(self.run_to_end(5, reply), "awaiting_gate")
        self.assertEqual(len(self.ticket(5)["approval_requests"]), count)


class TransientFailures(Simulated):
    def drive_failures(self, failures: int, **events):
        def reply(n, spec):
            if n <= failures:
                return claude_events("boom", subtype="error_during_execution"), 1
            return default_reply()(n, spec)
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        return state, calls

    def test_a_provider_failure_is_retried_in_place_without_blocking_the_card(self):
        self.queued(5)

        def reply(n, spec):
            if n == 1:
                self.assertEqual(self.lanes(5), "In Progress")
                return claude_events("boom", subtype="error_during_execution"), 1
            self.assertEqual(self.lanes(5), "In Progress")
            return default_reply()(n, spec)
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "writer", "reviewer"])
        self.assertEqual(len({c["run_id"] for c in calls}), 3)
        recovery = self.ledger(5)["active"]["recovery"]
        self.assertEqual((recovery["recovery_retries"], recovery["validation_retries"]), (1, 0))
        self.assertIn("ended", recovery["events"][0]["reason"])

    def test_a_reply_without_a_verdict_is_retried_and_never_counts_as_a_review(self):
        self.queued(5)
        replies = iter([codex_events("Looks fine"), codex_events(verdict("pass"))])

        def reply(n, spec):
            return (next(replies), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "reviewer"])
        self.assertEqual(len(self.suite_runs), 1)  # the retried review reuses the unchanged evidence
        self.assertEqual(self.ledger(5)["active"]["attempts"][1]["state"], "no_verdict")

    def test_repeated_failure_stops_at_its_limit_and_the_next_task_runs(self):
        self.queued(5, 6)
        state, calls = self.drive_failures(99)
        self.worker_exits()
        self.assertEqual(state, "failed")
        self.assertEqual(len(calls), 3)  # the first run and its two retries
        row = self.ledger(5)["history"][-1]
        self.assertIn("Recovery limit reached (2 of 2 retries used)", row["reason"])
        self.assertEqual([e["kind"] for e in row["recovery"]["events"]], ["worker_retry"] * 2 + ["escalation"])
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.queue()["parked"][0]["task_id"], 5)
        self.assertEqual(self.lanes(5), "Blocked")
        for _ in range(2):
            self.chain()
        self.assertEqual(len(calls), 3)

    def test_correction_attempts_and_recovery_retries_are_counted_separately(self):
        self.queued(5)
        seen = {"writer": 0}

        def reply(n, spec):
            if spec["role"] == "writer":
                seen["writer"] += 1
                if seen["writer"] <= 2:
                    return claude_events("boom", subtype="error_during_execution"), 1
                return claude_events(), 0
            if spec["role"] == "reviewer":
                return codex_events(verdict("fail")), 0
            return claude_events(), 0
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual(state, "review_failed")  # the ceiling of one correction, with both retries also used
        self.assertEqual([c["role"] for c in calls], ["writer"] * 3 + ["reviewer", "correction", "reviewer"])
        self.assertEqual(self.ledger(5)["history"][-1]["recovery"]["recovery_retries"], 2)

    def test_cancellation_during_a_retry_launches_nothing_more(self):
        self.queued(5)

        def reply(n, spec):
            ledger = self.ledger(5)
            ledger["cancel"] = {"requested_at": te._now()}
            te.Ledger(self.workflow, 5).write(ledger)
            return claude_events("boom", subtype="error_during_execution"), 1
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual((state, len(calls)), ("stopped", 1))


class Interruptions(Simulated):
    def test_a_recovery_ignores_polls_and_is_never_launched_twice(self):
        self.queued(5, 6)
        self.lose_worker(5, 1)
        for _ in range(3):
            self.board()
            self.queue()
        self.assertEqual(len(self.launches), 1)  # polls settle evidence and never launch
        self.assertEqual(self.ledger(5)["active"]["state"], "stopped")
        self.assertEqual(self.lanes(5), "In Progress")
        view = self.queue()
        self.assertEqual((view["current"]["verdict"], view["can_advance"]), ("recoverable", True))
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.chain()["dispatched"], [])  # the worker holds its lock now
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(self.ledger(5)["active"]["resumed"], 1)

    def test_a_crash_between_resume_and_dispatch_replays_once(self):
        self.queued(5)
        self.lose_worker(5, 1)
        with self.assertRaises(Died):
            task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=te.live_runs(self.runs),
                               actor="execution-queue", now=te._now(), runs_dir=self.runs, probe=ok_probe,
                               dispatch=mock.Mock(side_effect=Died))
        self.assertEqual(self.ledger(5)["active"]["state"], "dispatch_pending")
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.ledger(5)["active"]["recovery"]["recovery_retries"], 1)
        self.assertEqual(len(self.launches), 2)

    def test_recovery_past_its_limit_parks_and_independent_work_continues(self):
        self.queued(5, 6)
        for _ in range(2):
            self.lose_worker(5, 0 if self.ledger(5)["active"].get("attempts") else 1)
            self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.lose_worker(5, 0)
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.launched(5), ["5-w1"] * 3)
        parked = self.queue()["parked"][0]
        self.assertIn("Recovery limit reached (2 of 2", parked["reason"])
        self.assertEqual(self.lanes(5), "Blocked")
        self.assertIsNone(self.queue()["paused"])
        self.assertEqual(self.ledger(5)["active"]["recovery"]["events"][-1]["kind"], "escalation")

    def test_an_incomplete_record_still_holds_for_a_decision_and_relaunches_nothing(self):
        self.queued(5, 6)
        index = 0

        def reserves_only(spec):
            running_record(self.runs, 5, spec["run_id"], spec["role"])
            raise Died()
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[index][2], runs_dir=self.runs,
                          invoke=reserves_only, config=self.httpd.execution_config, lock=self.locks[index])
        self.locks[index].close()
        self.assertEqual(self.chain()["dispatched"], [])
        view = self.queue()
        self.assertEqual(view["paused"]["kind"], "uncertain")
        self.assertEqual(len(self.launches), 1)
        self.assertNotIn("recovery", self.ledger(5)["active"])
        self.assertEqual(self.result(5)["status"], "needs_decision")

    def test_a_live_recorder_holds_recovery(self):
        self.queued(5, 6)
        self.lose_worker(5, 1)
        running_record(self.runs, 5, "5-other", "writer")
        with recorder_alive(5, "5-other", "writer"):
            self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(len(self.launches), 1)

    def test_withdrawn_consent_refuses_recovery_and_parks_with_the_reason(self):
        self.queued(5, 6)
        self.lose_worker(5, 1)
        ticket = self.ticket(5)
        ticket["authorization"]["granted"] = False
        self.write(ticket)
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        parked = self.queue()["parked"][0]
        self.assertIn("Automatic recovery stopped", parked["reason"])
        self.assertIn("authorization was withdrawn", parked["reason"])
        self.assertEqual(self.launched(5), ["5-w1"])
        self.assertEqual(self.lanes(5), "Blocked")

    def test_a_human_lane_move_refuses_recovery(self):
        self.queued(5)
        self.lose_worker(5, 1)
        self.to_todo(5)
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertIn("moved to Next", self.queue()["parked"][0]["reason"])
        self.assertEqual(self.launched(5), ["5-w1"])

    def test_a_cancelled_task_is_not_recovered(self):
        self.queued(5)
        self.lose_worker(5, 1)
        ledger = self.ledger(5)
        ledger["cancel"] = {"requested_at": te._now()}
        te.Ledger(self.workflow, 5).write(ledger)
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.launched(5), ["5-w1"])

    def test_a_start_outside_the_queue_without_retries_does_not_hold_the_next_task(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling,
                                      "unattended": {**self.limits, "recovery_retries": 0},
                                      "validation": BROWSER_PROFILE}})
        self.write(todo_ticket(5))
        self.start(5)
        self.write(todo_ticket(6))
        self.add(6)
        self.lose_worker(5, 1)
        # The supervisor names the exited workflow, so a killed outside worker settles with no poll needed.
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.launched(5), ["5-w1"])
        self.assertNotIn("interruption", self.ledger(5)["active"])
        self.assertEqual(self.lanes(5), "Blocked")

    def test_a_settled_outside_worker_resumes_before_the_next_task(self):
        self.write(todo_ticket(5))
        self.start(5)
        self.queued(6)
        self.lose_worker(5, 1)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.launched(5), ["5-w1", "5-w1"])
        self.assertEqual(self.launched(6), [])
        self.assertEqual(self.ledger(5)["active"]["recovery"]["recovery_retries"], 1)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        phases = [attempt["role"] for attempt in self.ledger(5)["active"]["attempts"]]
        self.assertEqual(phases.count("writer"), 1)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])

    def test_an_interrupted_validator_keeps_its_evidence_and_settles(self):
        self.queued(5)
        self.suite_outputs = [DEFECT]
        with mock.patch.object(task_evidence, "write_failure", side_effect=Died):
            invoke, _ = self.genuine()
            with self.assertRaises(Died):
                te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.locks[0].close()
        self.assertEqual(self.ledger(5)["validation_evidence"]["tests/test_widget.py"]["state"], "failed")
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.suite_outputs = [PASS]
        self.assertEqual(self.run_to_end(5), "awaiting_gate")


class Results(Simulated):
    def test_results_are_read_only_and_keep_links_and_scope_to_the_session(self):
        self.write(todo_ticket(9))
        self.queued(5)
        ticket = self.ticket(5)
        ticket["board"]["links"] = [{"label": "PR 12", "target": "https://example.test/pr/12", "kind": "pr"}]
        self.write(ticket)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        queue_file = task_queue.QueueStore(self.workflow).path
        raw, ledger = queue_file.read_bytes(), self.ledger(5)
        results = task_queue.results(self.board_obj(), self.httpd.execution_config())
        self.assertEqual(raw, queue_file.read_bytes())
        self.assertEqual(ledger, self.ledger(5))
        self.assertEqual([t["task_id"] for t in results["tasks"]], [5])
        task = results["tasks"][0]
        self.assertEqual(task["links"][0]["target"], "https://example.test/pr/12")
        self.assertEqual(task["validation"][0]["state"], "passed")
        self.assertEqual(results["headline"], "1 ready for your review")

    def test_a_new_session_starts_from_an_idle_queue_and_removed_tasks_drop_out(self):
        self.queued(5, 6)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        self.assertEqual(self.run_to_end(6), "awaiting_gate")
        self.chain()
        self.assertEqual(self.chain()["dispatched"], [])
        q = task_queue.QueueStore(self.workflow)
        with q.locked():
            doc = q.load()
            doc["session_started_at"] = "2999-01-01T00:00:00Z"
            q.write(doc)
        self.assertEqual(self.queue()["results"]["tasks"], [])
        self.queued(7)
        self.assertEqual(self.act("remove", task_id=7)[0], 409)  # running: Cancel is its control
        self.write(todo_ticket(8, granted=False))
        self.add(8)
        self.assertEqual(self.result(8)["status"], "waiting")
        self.assertIn("Select Review approval on its queue row", self.result(8)["decision"])
        self.assertFalse(next(row for row in self.queue()["entries"] if row["task_id"] == 8)["eligible"])
        self.assertEqual(self.launched(8), [])
        self.act("remove", task_id=8)
        self.assertNotIn(8, [t["task_id"] for t in self.queue()["results"]["tasks"]])

    def test_an_unreadable_ledger_is_never_reported_as_finished(self):
        self.queued(5, 6)
        self.run_to_end(5)
        self.chain()
        te.Ledger(self.workflow, 5).path.write_text("{broken")
        results = self.queue()["results"]
        self.assertEqual(self.result(5)["status"], "unreadable")
        self.assertEqual(self.result(6)["status"], "running")
        self.assertEqual(results["counts"]["unreadable"], 1)

    def test_a_queue_of_an_older_version_shows_only_its_queued_tasks(self):
        self.queued(5, 6)
        q = task_queue.QueueStore(self.workflow)
        with q.locked():
            doc = q.load()
            doc.pop("session_started_at")
            q.write(doc)
        self.assertEqual({t["task_id"] for t in self.queue()["results"]["tasks"]}, {5, 6})

    def test_results_call_only_the_plans_checks_on_this_checkout_passed(self):
        self.queued(5)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        self.seed_evidence(5, **{"old/test_old.py": {"id": "old/test_old.py", "state": "passed", "fingerprint": "tree-1",
                                                     "check_sha": "gone"}})
        self.assertEqual([(v["id"], v["state"]) for v in self.result(5)["validation"]],
                         [("tests/test_widget.py", "passed")])

        self.tree = "tree-2"  # another task, or a human, has changed the checkout since
        row = self.result(5)["validation"][0]
        self.assertEqual(row["state"], "stale")
        self.assertIn("earlier checkout", row["why"])
        self.tree = None  # unknown is not current either
        self.assertEqual(self.result(5)["validation"][0]["state"], "stale")

        # A check the plan requires with no record of it as now defined; nothing needs the fingerprint for that.
        plan = {"checks": [{"id": "tests/test_widget.py", "sha": "changed"}, {"id": "tests/test_other.py", "sha": "s"}]}

        def unused():
            raise AssertionError("no pass needs the fingerprint")
        self.assertEqual([r["state"] for r in task_evidence.account(plan, self.ledger(5)["validation_evidence"], unused)],
                         ["missing", "missing"])

    def test_an_ended_workflow_keeps_its_recorded_validation_in_the_results(self):
        self.queued(5)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        before = self.result(5)["validation"]
        self.assertEqual([v["state"] for v in before], ["passed"])
        ledger_store = te.Ledger(self.workflow, 5)
        with ledger_store.locked():
            ledger = ledger_store.load()
            te._finish(ledger, "completed", "release gate completed", te._now())
            ledger_store.write(ledger)

        self.assertIsNone(self.ledger(5)["active"])
        self.assertEqual(self.result(5)["status"], "completed")
        self.assertEqual(self.result(5)["validation"], before)
        self.tree = "tree-2"  # archived evidence stays subject to the same currency rule
        self.assertEqual(self.result(5)["validation"][0]["state"], "stale")
        self.tree = "tree-1"
        record = self.ledger(5)["validation_evidence"]["tests/test_widget.py"]
        self.seed_evidence(5, **{"tests/test_widget.py": {**record, "state": "failed", "why": "1 failed"}})
        row = self.result(5)["validation"][0]
        self.assertEqual((row["state"], row["why"]), ("failed", "1 failed"))


class ResultsPage(Simulated):
    from test_task_kickoff import LifecyclePage
    page = LifecyclePage.page
    real = LifecyclePage.real

    def assert_no_results_ui(self, queue: dict) -> None:
        self.assertEqual(queue["sections"], ["exec-queue-parked"])
        for text in ("Session results", "ready for your review", "validation 1/1", "Final human review"):
            self.assertNotIn(text, queue["text"])

    def retained_ready(self, task_id: int) -> None:
        """A task through the real queue to a passed review, its outcome retained and the queue otherwise empty."""
        self.queued(task_id)
        self.assertEqual(self.run_to_end(task_id), "awaiting_gate")
        self.chain()
        self.assertEqual(self.result(task_id)["status"], "ready_for_review")

    def test_retained_outcomes_alone_never_keep_the_panel_visible(self):
        self.queued(5, 6, 7)  # one session, independent of whether two enqueue calls share a clock second
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        ticket = self.ticket(5)
        ticket["board"]["links"] = [{"label": "PR 12", "target": "https://example.test/pr/12", "kind": "pr"}]
        self.write(ticket)
        self.run_to_end(6)
        self.chain()
        ledger_store = te.Ledger(self.workflow, 6)
        with ledger_store.locked():  # completed
            ledger = ledger_store.load()
            te._finish(ledger, "completed", "release gate completed", te._now())
            ledger_store.write(ledger)
        self.run_to_end(7, default_reply("fail"))
        self.chain()
        q = task_queue.QueueStore(self.workflow)
        with q.locked():  # blocked: a stopped workflow that no parked row still speaks for
            doc = q.load()
            doc["parked"] = []
            q.write(doc)

        account = self.queue()
        self.assertEqual({t["task_id"]: t["status"] for t in account["results"]["tasks"]},
                         {5: "ready_for_review", 6: "completed", 7: "unfinished"})
        self.assertEqual((account["entries"], account["parked"], account["current"], account["paused"]), ([], [], None, None))
        raw = q.path.read_bytes()
        shots = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertTrue(shots["queue"]["hidden"])
        self.assert_no_results_ui(shots["queue"])
        self.assertNotIn("PR 12", shots["queue"]["text"])
        self.assertIn("Review", shots["kanban"]["actions"]["5"])  # the outcome stays on its card
        self.assertEqual(shots["requests"], [])

        # Rendering removed nothing the records, the API or `nlh task results` rely on.
        self.assertEqual(raw, q.path.read_bytes())
        again = self.queue()
        self.assertEqual(again["results"], account["results"])
        self.assertEqual(self.result(5)["validation"][0]["state"], "passed")
        self.assertEqual(self.result(5)["links"][0]["label"], "PR 12")
        self.assertEqual(task_queue.results(self.board_obj(), self.httpd.execution_config)["tasks"], account["results"]["tasks"])
        self.assertTrue(again["history"])
        self.assertEqual(self.ledger(5)["active"]["state"], "awaiting_gate")
        self.assertEqual(self.ledger(6)["history"][-1]["outcome"], "completed")

    def test_waiting_and_running_tasks_keep_their_controls_beside_retained_outcomes(self):
        self.retained_ready(4)
        self.queued(5, 6, 7)
        self.assertEqual(self.queue()["current"]["task_id"], 5)
        responses = self.real()
        responses["/api/queue/reorder"] = {"body": {"ok": True, "message": "Queue reordered", "queue": {}}}
        responses["/api/queue/remove"] = {"body": {"ok": True, "message": "Removed", "queue": {}}}
        shots = self.page("#kanban", responses, [{"snapshot": "s"},
                          {"click": '#exec-queue-list [data-id="7"] .queue-up'},
                          {"click": '#exec-queue-list [data-id="6"] .queue-remove'}, {"snapshot": "after"}])
        queue = shots["s"]["queue"]
        self.assertFalse(queue["hidden"])
        self.assert_no_results_ui(queue)
        self.assertIn("From the queue: ", queue["current"])
        self.assertEqual([i["id"] for i in queue["items"]], ["6", "7"])
        self.assertEqual(queue["items"][0]["disabled"], ["queue-up"])
        posted = {r["path"]: r["body"] for r in shots["after"]["requests"] if r["method"] == "POST"}
        self.assertEqual(posted["/api/queue/reorder"]["order"], [7, 6])
        self.assertEqual(posted["/api/queue/remove"]["task_id"], 6)

    def test_parked_tasks_keep_inspect_and_remove_beside_retained_outcomes(self):
        self.retained_ready(4)
        self.queued(5)
        self.run_to_end(5, default_reply("fail"))
        self.chain()
        shots = self.page("#inspect/5", self.real(), [{"snapshot": "s"}])
        queue = shots["s"]["queue"]
        self.assertTrue(queue["hidden"])
        self.assertIsNone(queue["parked"])
        self.assertIn("review failed", shots["s"]["inspect"])
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")
        self.assertTrue(self.ledger()["history"])
        self.assertEqual(shots["s"]["requests"], [])

    def test_a_paused_queue_keeps_its_decisions_beside_retained_outcomes(self):
        self.retained_ready(4)
        q = task_queue.QueueStore(self.workflow)
        with q.locked():
            doc = q.load()
            task_queue._pause(doc, 5, "failed", "Old review failed", te._now(), workflow_id="5-w1")
            q.write(doc)
        self.write(todo_ticket(5))
        queue = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["queue"]
        self.assertFalse(queue["hidden"])
        self.assert_no_results_ui(queue)
        self.assertIn("Old review failed", queue["paused"])
        self.assertTrue(queue["decisions"])


class Supervisor(unittest.TestCase):
    """A real process tree (no provider, model, git or queue): the supervisor outlives a killed worker."""

    def test_a_killed_worker_still_reaches_the_queue_only_after_its_lock_is_free(self):
        script = textwrap.dedent("""
            import fcntl, os, signal, sys, time
            sys.path.insert(0, sys.argv[1])
            from harmony import task_execution_runner as runner
            workflow, marker = sys.argv[2], sys.argv[3]
            os.makedirs(workflow + "/executions", exist_ok=True)
            held = open(workflow + "/executions/.5.worker.lock", "a+")
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            child = os.fork()
            if child == 0:
                # A recorder that inherited the lock outlives the worker for a moment.
                recorder = os.fork()
                if recorder == 0:
                    time.sleep(1.0)
                    open(marker, "a").write("lock-released\\n")
                    os._exit(0)
                os.kill(os.getpid(), signal.SIGKILL)
            held.close()
            board = type("B", (), {"workflow": workflow})()
            runner.advance_queue = lambda *a, **k: open(marker, "a").write("advanced\\n")
            print(runner.supervise(board, "runs", 5, "5-w1", child))
        """)
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "order"
            done = subprocess.run([sys.executable, "-c", script, str(ROOT), tmp, str(marker)], capture_output=True,
                                  text=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(marker.read_text().split(), ["lock-released", "advanced"])
            self.assertEqual(done.stdout.split()[-1], "1")
            self.assertIn("killed by signal", done.stdout)

    def test_a_worker_that_is_not_the_owner_does_not_advance(self):
        calls = []
        with mock.patch.object(task_execution_runner, "advance_queue", lambda *a, **k: calls.append(a)), \
                mock.patch.object(task_execution_runner.os, "waitpid", lambda pid, flags: (pid, 3 << 8)):
            self.assertEqual(task_execution_runner.supervise(mock.Mock(), "runs", 5, "5-w1", 1), 1)
        self.assertEqual(calls, [])


class LiveChecks(unittest.TestCase):
    """A live check runs only with the coordinator's gate; anything short of its own pass is missing evidence."""
    CHECK = {"id": "tests/test_widget.py::LiveTiming", "command": "x -k LiveTiming", "live": True}

    def test_no_runner_permission_skip_or_environment_is_ever_a_pass(self):
        for ran in ({"exit_code": None, "output": "", "error": "[Errno 1] Operation not permitted"},
                    {"exit_code": 0, "output": SKIPPED, "error": None},
                    {"exit_code": 0, "output": "Ran 1 test in 0.1s\n\nOK (skipped=1)\n", "error": None},
                    {"exit_code": 0, "output": "Ran 0 tests in 0.0s\n\nOK\n", "error": None}):
            with self.subTest(ran):
                self.assertEqual(task_evidence._classify(self.CHECK, ran)[0], "missing")
        self.assertEqual(task_evidence._classify(self.CHECK, {"exit_code": 0, "output": PASS})[0], "passed")
        self.assertEqual(task_evidence._classify(self.CHECK, {"exit_code": 1, "output": DEFECT})[0], "failed")

    def test_a_source_suite_never_inherits_the_live_gate(self):
        seen = {}
        with mock.patch.dict(os.environ, {task_evidence.LIVE_ENV: "http://127.0.0.1:8766"}), \
                mock.patch.object(task_evidence.subprocess, "Popen",
                                  lambda argv, **kw: seen.update(kw["env"]) or mock.Mock(
                                      stdout=io.StringIO(PASS), wait=lambda: 0)):
            task_evidence.run_suite({"command": "python3 -m unittest discover -s tests -p test_widget.py",
                                     "project_root": Path("."), "environment": {}})
        self.assertNotIn(task_evidence.LIVE_ENV, seen)

    def test_only_a_named_or_required_live_check_is_due_and_an_unknown_one_waits_for_a_human(self):
        plan = {"live_checks": [{"id": self.CHECK["id"], "required": False}]}
        finding = {"kind": "missing_evidence", "criterion": "AC2", "summary": "timings missing"}
        rest = lambda *f: {"evidence_plan": plan, "attempts": [  # noqa: E731
            {"role": "reviewer", "state": "recorded", "validation_pending": list(f)}]}
        self.assertEqual(task_evidence.live_due(rest()), {"checks": [], "uncollectable": []})
        self.assertEqual(task_evidence.live_due(rest(finding))["checks"], [self.CHECK["id"]])
        unknown = {**finding, "check": "tests/test_other.py::Nope"}
        self.assertEqual(task_evidence.live_due(rest(unknown)), {"checks": [], "uncollectable": [unknown]})
        self.assertEqual(te.review_routing({"verdict": "fail", "findings": [finding]}, validation=False),
                         ("fail", []))  # without approved unattended validation nothing is collected for it


def writer_events() -> list[dict]:
    """A writer that runs a command: what `nlh follow` shows of a provider stream."""
    return [{"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "sim-session"},
            {"type": "assistant", "session_id": "sim-session", "message": {"content": [
                {"type": "text", "text": "Running the widget tests."},
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": "python3 -m unittest discover -s tests -p test_widget.py"}}]}},
            {"type": "user", "session_id": "sim-session", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "test_widget (m.T) ... ok\nOK"}]}},
            *claude_events()[1:]]


class Following(Simulated):
    """`nlh follow` over the production queue and worker: one view across tasks, phases and idle periods."""

    def setUp(self) -> None:
        super().setUp()
        from harmony import task_follow
        self.task_follow = task_follow
        self.out = io.StringIO()
        self.follower = self.follower_for(self.out)

    def follower_for(self, out: io.StringIO):
        return self.task_follow.Follower(self.workflow, self.runs, self.repo, out, clock=lambda: self.clock)

    clock = 0.0

    def seen(self, follower=None) -> str:
        """Everything new the follower writes on its next pass."""
        follower = follower or self.follower
        out = follower.out
        start = out.tell()
        with contextlib.ExitStack() as stack:  # it never dispatches, claims, settles, advances or touches a lock
            for module, name in ((task_queue, "advance"), (task_queue, "view"), (te, "kickoff"), (te, "reconcile"),
                                 (te, "spawn_worker"), (te, "begin_dispatch"), (te, "_worker_lock"),
                                 (te.fcntl, "flock")):
                stack.enter_context(mock.patch.object(module, name, side_effect=AssertionError(name)))
            follower.poll(force_status=True)
        out.seek(start)
        text = out.read()
        out.seek(0, io.SEEK_END)
        return text

    def reply(self, during: list[str], review: str = "pass"):
        def reply(n, spec):
            during.append(self.seen())  # the phase has started; its provider has not returned
            if spec["role"] == "reviewer":
                return codex_events(verdict(review)), 0
            return writer_events(), 0
        return reply

    def suite_streaming(self, during: list[str]):
        def run_suite(spec):
            Path(spec["log"]).write_text("test_widget (m.T) ... ok\n")
            during.append(self.seen())  # the suite is still running
            with open(spec["log"], "a") as log:
                log.write(PASS)
            return {"exit_code": 0, "output": "test_widget (m.T) ... ok\n" + PASS, "error": None, "logged": True}
        return run_suite

    def test_one_follower_shows_a_queue_through_phases_validation_states_and_idle(self):
        self.assertIn("[IDLE]", self.seen())
        self.queued(5, 6)
        text = self.seen()
        self.assertIn("[RUNNING] Task #5", text)
        self.assertIn("next: #6", text)

        during, suites = [], []
        with mock.patch.object(task_evidence, "RUN_SUITE", self.suite_streaming(suites)):
            self.assertEqual(self.run_to_end(5, self.reply(during)), "awaiting_gate")
        self.assertIn("#5 implement started: writer on claude", during[0])
        self.assertIn("[RUNNING] Task #5", during[0])
        # Harmony's own suite: its first test is shown while it still runs, and the task reads RUNNING meanwhile.
        self.assertIn("Harmony is running this check", suites[0])
        self.assertIn("#5 validate-test_widget │ test_widget (m.T) ... ok", suites[0])
        self.assertIn("running Harmony's validation", suites[0])
        self.assertNotIn("Ran 3 tests", suites[0])
        # The writer's command and its output as soon as the writer returned, before validation and review.
        self.assertIn("#5 implement │ $ python3 -m unittest discover -s tests -p test_widget.py", suites[0])
        self.assertIn("#5 implement │   │ test_widget (m.T) ... ok", suites[0])
        self.assertIn("#5 review-1 started: reviewer on codex", during[1])
        text = self.seen()
        self.assertIn("#5 check tests/test_widget.py: PASSED", text + during[1])
        self.assertIn("[WAITING] Task #5", text)  # review passed; the release gate is a human's

        # The next queued task, its correction after a failed review, and a stop that needs a human.
        self.chain(exited=(5, "5-w1"))
        self.assertIn("[RUNNING] Task #6", self.seen())
        during = []
        self.assertEqual(self.run_to_end(6, self.reply(during, "fail")), "review_failed")
        self.assertTrue(any("#6 correct-1 started: correction on claude" in t for t in during), during)
        text = self.seen()
        self.assertIn("[BLOCKED] Task #6", text)
        self.chain(exited=(6, "6-w1"))
        self.assertIn("[BLOCKED] queue stopped: parked tasks need your decision", self.seen())
        self.clock += 30
        self.assertEqual(self.seen(), "")  # nothing changed: a waiting follower repeats nothing
        output = self.out.getvalue()
        self.assertEqual(output.count("#5 implement │ $ python3"), 1, output)  # nothing is shown twice

    def test_attaching_again_shows_the_running_phase_once_and_changes_nothing(self):
        self.queued(5)
        during = []

        def reply(n, spec):
            if spec["role"] == "reviewer":  # the writer's stream is complete; the review is running
                before = self.snapshot()
                fresh = io.StringIO()
                during.append(self.seen(self.follower_for(fresh)))
                self.assertEqual(self.snapshot(), before)
                return codex_events(verdict("pass")), 0
            return writer_events(), 0
        self.run_to_end(5, reply)
        attached = during[0]
        self.assertIn("[RUNNING] Task #5", attached)
        self.assertIn("review-1", attached)
        self.assertNotIn("$ python3", attached)  # an earlier phase's output is not replayed on attach
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1")])

    def test_stopping_and_restarting_the_follower_never_touches_execution(self):
        self.queued(5)
        before = self.snapshot()
        for _ in range(3):
            follower = self.follower_for(io.StringIO())
            follower.poll(force_status=True)
            del follower  # a stopped follower: nothing of it outlives the view
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")

    def test_a_quiet_phase_and_a_waiting_approval_are_named(self):
        self.write(todo_ticket(5, granted=False))
        self.add(5)
        text = self.seen()
        self.assertIn("[WAITING]", text)
        self.assertIn("awaiting approval", text)
        self.queued(6)

        def reply(n, spec):
            self.seen()
            self.clock += self.task_follow.QUIET_S + 1
            during.append(self.seen())
            return default_reply()(n, spec)
        during = []
        self.run_to_end(6, reply)
        self.assertIn("still running; no new output for 1m01s", during[0])

    def snapshot(self) -> dict:
        found = {}
        for base in (self.workflow, self.runs):
            for path in Path(base).rglob("*"):
                if path.is_file():
                    stat = path.stat()
                    found[str(path)] = (stat.st_size, stat.st_mtime_ns)
        return found


class FollowRendering(unittest.TestCase):
    def test_codex_and_claude_streams_show_commands_output_and_messages(self):
        from harmony import task_follow
        source = task_follow.Source(Path("x"), "#5 review-1", "stream", 5, None)
        lines = []
        for event in ({"type": "item.started", "item": {"id": "c1", "type": "command_execution",
                                                         "command": "git diff --stat"}},
                      {"type": "item.completed", "item": {"id": "c1", "type": "command_execution",
                                                           "command": "git diff --stat", "exit_code": 1,
                                                           "aggregated_output": "\n".join(f"l{i}" for i in range(40))}},
                      {"type": "item.completed", "item": {"type": "agent_message", "text": "Looks right."}},
                      {"type": "error", "message": "stream disconnected"}):
            lines += source.render(json.dumps(event))
        self.assertEqual(lines.count("$ git diff --stat"), 1)
        self.assertIn("  │ l0", lines)
        self.assertIn("  │ l39", lines)
        self.assertTrue(any("more lines" in line for line in lines))
        self.assertIn("  │ ✗ exit 1", lines)
        self.assertIn("Looks right.", lines)
        self.assertIn("✗ stream disconnected", lines)
        worker = task_follow.Source(Path("x"), "#5 worker", "worker", 5, None)
        self.assertEqual(worker.render(json.dumps({"type": "assistant"})), [])
        self.assertEqual(worker.render("workflow 5-w1: awaiting_gate"), ["workflow 5-w1: awaiting_gate"])

    def test_a_tail_resumes_reads_only_complete_lines_and_rereads_a_replaced_file(self):
        from harmony import task_follow
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.log"
            path.write_text("one\ntwo\nthr")
            tail = task_follow.Tail(path, backlog=1)
            self.assertEqual(tail.backlog, ["two"])
            path.write_text("one\ntwo\nthree\nfour\n")
            self.assertEqual(tail.read(), ["three", "four"])
            self.assertEqual(tail.read(), [])
            path.unlink()
            path.write_text("new\n")
            self.assertEqual(tail.read(), ["new"])


class SuiteOutputIsLive(unittest.TestCase):
    def test_a_suite_writes_each_test_to_its_log_before_it_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            release, log = root / "release", root / "suite.log"
            (root / "tests" / "test_slow.py").write_text(textwrap.dedent(f"""
                import pathlib, time, unittest
                class T(unittest.TestCase):
                    def test_a_first(self):
                        pass
                    def test_b_waits(self):
                        deadline = time.time() + 60
                        while not pathlib.Path({str(release)!r}).exists() and time.time() < deadline:
                            time.sleep(0.05)
            """))
            result = {}
            runner = threading.Thread(target=lambda: result.update(task_evidence.run_suite({
                "command": f"{sys.executable} -m unittest discover -s tests -p test_slow.py",
                "project_root": root, "log": log})))
            runner.start()
            try:
                deadline = time.time() + 30
                while "test_a_first" not in (log.read_text() if log.exists() else "") and time.time() < deadline:
                    time.sleep(0.05)
                self.assertIn("test_a_first", log.read_text())
                self.assertTrue(runner.is_alive())  # shown while the suite still runs
            finally:
                release.touch()
                runner.join(60)
            self.assertEqual((result["exit_code"], result["logged"]), (0, True))
            self.assertEqual(log.read_text(), result["output"])
            self.assertEqual(task_evidence._classify({"id": "x"}, result)[0], "passed")


NO_PREFIX = {k: v for k, v in os.environ.items() if k not in (command_tee.PREFIX_ENV, command_tee.LOG_ENV)}
RELEASE_WAIT = "while [ ! -e {release} ]; do sleep 0.05; done"


def as_claude_code(prefix: str | None, command: str) -> list[str]:
    """How Claude Code runs one Bash command with a shell prefix: `<prefix> <quoted command>` in its shell."""
    return ["/bin/sh", "-c", (shlex.quote(prefix) + " " if prefix else "") + shlex.quote(command)]


FAKE_CLAUDE = textwrap.dedent("""
    import json, os, shlex, subprocess, sys
    command = sys.argv[1]
    def emit(event):
        print(json.dumps(event), flush=True)
    emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "sim-session"})
    emit({"type": "assistant", "session_id": "sim-session", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}})
    prefix = os.environ.get("CLAUDE_CODE_SHELL_PREFIX")
    done = subprocess.run(["/bin/sh", "-c", (shlex.quote(prefix) + " " if prefix else "") + shlex.quote(command)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    emit({"type": "user", "session_id": "sim-session", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": done.stdout + done.stderr,
         "is_error": done.returncode != 0}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Implemented.",
          "session_id": "sim-session", "num_turns": 1, "duration_ms": 5, "duration_api_ms": 4,
          "usage": {"input_tokens": 3, "output_tokens": 2}})
""")


class CommandOutputIsLive(unittest.TestCase):
    """command_tee.py: a Claude phase's shell command output reaches its log while the command runs, unchanged."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="command-tee-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "executions" / "5" / "5-w1-implement-1.commands.log"
        with mock.patch.dict(os.environ, NO_PREFIX, clear=True):
            self.env = command_tee.environment("claude", self.log, self.tmp / "bin")

    def test_output_is_copied_while_the_command_runs_and_the_command_is_unchanged(self):
        self.assertEqual(set(self.env), {command_tee.PREFIX_ENV, command_tee.LOG_ENV})
        self.assertTrue(self.log.exists())  # tailable before the first command
        release = self.tmp / "release"
        command = f"echo first; echo oops >&2; {RELEASE_WAIT.format(release=release)}; echo last; exit 3"
        child = subprocess.Popen(as_claude_code(self.env[command_tee.PREFIX_ENV], command),
                                 env={**NO_PREFIX, **self.env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 20
            while "oops" not in self.log.read_text() and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(sorted(self.log.read_text().splitlines()), ["first", "oops"])
            self.assertIsNone(child.poll())  # copied while the command still runs
        finally:
            release.touch()
            out, err = child.communicate(timeout=20)
        self.assertEqual((child.returncode, out, err), (3, b"first\nlast\n", b"oops\n"))  # exactly as without it
        self.assertEqual(sorted(self.log.read_text().splitlines()), ["first", "last", "oops"])

    def test_a_background_process_does_not_hold_the_command_and_keeps_its_output(self):
        started = time.time()
        child = subprocess.Popen(as_claude_code(self.env[command_tee.PREFIX_ENV], "(sleep 2; echo late) & echo now"),
                                 env={**NO_PREFIX, **self.env}, stdout=subprocess.PIPE)
        self.assertEqual(child.wait(timeout=30), 0)
        self.assertLess(time.time() - started, 1.9)  # the command's own status returns when the command ends
        self.assertEqual(child.stdout.read(), b"now\nlate\n")  # the provider still gets what the background printed
        child.stdout.close()

    def test_without_a_writable_log_the_command_runs_as_it_would_have(self):
        env = {**NO_PREFIX, **self.env, command_tee.LOG_ENV: str(self.tmp / "missing" / "dir" / "x.log")}
        done = subprocess.run(as_claude_code(self.env[command_tee.PREFIX_ENV], "echo hi; exit 4"), env=env,
                              stdout=subprocess.PIPE, timeout=30)
        self.assertEqual((done.returncode, done.stdout), (4, b"hi\n"))

    def test_only_claude_gets_a_prefix_and_a_users_own_prefix_is_kept(self):
        with mock.patch.dict(os.environ, NO_PREFIX, clear=True):
            self.assertNotIn(command_tee.PREFIX_ENV, command_tee.environment("codex", self.log, self.tmp / "bin"))
            self.addCleanup(shutil.rmtree, os.path.dirname(os.path.realpath(self.log)), ignore_errors=True)
            self.assertEqual(command_tee.environment("other", self.log, self.tmp / "bin"), {})
        with mock.patch.dict(os.environ, {**NO_PREFIX, command_tee.PREFIX_ENV: "/usr/local/bin/audit"}, clear=True):
            self.assertEqual(command_tee.environment("claude", self.log, self.tmp / "bin"), {})

    def test_the_follower_shows_live_lines_once_and_the_result_does_not_repeat_them(self):
        from harmony import task_follow
        stream = task_follow.Source(Path("s"), "#5 implement", "stream", 5, None)
        live = stream.live = task_follow.Source(Path("c"), "#5 implement", "commands", 5, None)
        def use(call_id, command):
            return json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}]}})

        def result(call_id, content, error=False):
            return json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": content, "is_error": error}]}})
        self.assertEqual(stream.render(use("t1", "python3 -m unittest")), ["$ python3 -m unittest"])
        self.assertEqual(stream.running, {"t1": "python3 -m unittest"})
        self.assertEqual(live.render("test_a ... ok"), ["  ┆ test_a ... ok"])
        live.lines += 1
        self.assertEqual(stream.render(result("t1", "test_a ... ok\nOK", True)),
                         ["  │ ✗ returned an error (its output is shown live, ┆)"])
        self.assertEqual(stream.render(use("t2", "true")), ["$ true"])
        # A command whose log showed nothing (e.g. a user's own prefix took the place of Harmony's): its result as is.
        self.assertEqual(stream.render(result("t2", "printed only in the result")), ["  │ printed only in the result"])
        self.assertEqual(stream.running, {})


NO_ZDOTDIR = {k: v for k, v in NO_PREFIX.items() if k not in ("ZDOTDIR", command_tee.USER_ZDOTDIR_ENV)}


@unittest.skipUnless(os.access("/bin/zsh", os.X_OK), "Codex runs commands in the user's zsh; none here")
class CodexCommandOutputIsLive(unittest.TestCase):
    """A Codex phase (review, tests) copies each command's output while it runs, as Codex runs it: `/bin/zsh -lc`."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="command-tee-codex-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "executions" / "5" / "5-w1-review-1.commands.log"
        self.home = self.tmp / "home"
        self.home.mkdir()
        # The user's own startup files: still read, once each, around every command.
        (self.home / ".zshenv").write_text("export FROM_ZSHENV=env\n")
        (self.home / ".zprofile").write_text("export FROM_ZPROFILE=profile\n")
        self.base = {**NO_ZDOTDIR, "HOME": str(self.home)}
        with mock.patch.dict(os.environ, self.base, clear=True):
            self.env = command_tee.environment("codex", self.log, self.tmp / "bin")
        self.addCleanup(shutil.rmtree, os.path.dirname(os.path.realpath(self.log)), ignore_errors=True)

    def as_codex(self, command: str, **kwargs) -> subprocess.Popen:
        return subprocess.Popen(["/bin/zsh", "-lc", command], env={**self.base, **self.env},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)

    def test_output_is_copied_while_the_command_runs_and_the_command_is_unchanged(self):
        self.assertEqual(set(self.env), {"ZDOTDIR", command_tee.LOG_ENV})
        # Its sandbox writes only temporary directories: the copy is written there, and found where the follower looks.
        self.assertTrue(self.log.is_symlink())
        self.assertEqual(os.path.realpath(self.log), self.env[command_tee.LOG_ENV])
        self.assertTrue(self.env[command_tee.LOG_ENV].startswith(os.path.realpath(tempfile.gettempdir())))
        release = self.tmp / "release"
        command = (f"echo first; echo oops >&2; {RELEASE_WAIT.format(release=release)}; "
                   "echo $FROM_ZSHENV $FROM_ZPROFILE ${ZDOTDIR:-unset}; exit 3")
        child = self.as_codex(command)
        try:
            deadline = time.time() + 20
            while "oops" not in self.log.read_text() and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(sorted(self.log.read_text().splitlines()), ["first", "oops"])
            self.assertIsNone(child.poll())  # copied while the command still runs
        finally:
            release.touch()
            out, err = child.communicate(timeout=20)
        # Exactly as without it: output, status, the user's startup files and their own (unset) ZDOTDIR.
        self.assertEqual((child.returncode, out, err), (3, b"first\nenv profile unset\n", b"oops\n"))
        self.assertEqual(sorted(self.log.read_text().splitlines()), ["env profile unset", "first", "oops"])

    def test_a_users_own_zdotdir_is_restored_and_read(self):
        mine = self.tmp / "dots"
        mine.mkdir()
        (mine / ".zshenv").write_text("export FROM_MINE=mine\n")
        self.base["ZDOTDIR"] = str(mine)
        with mock.patch.dict(os.environ, self.base, clear=True):
            self.env = command_tee.environment("codex", self.log, self.tmp / "bin")
        self.addCleanup(shutil.rmtree, os.path.dirname(os.path.realpath(self.log)), ignore_errors=True)
        self.assertEqual(self.env[command_tee.USER_ZDOTDIR_ENV], str(mine))
        child = self.as_codex(f"echo $FROM_MINE $ZDOTDIR ${{{command_tee.USER_ZDOTDIR_ENV}:-gone}}")
        out, _ = child.communicate(timeout=20)
        self.assertEqual(out.decode().split(), ["mine", str(mine), "gone"])
        self.assertIn("mine", self.log.read_text())

    def test_without_a_writable_log_the_command_runs_as_it_would_have(self):
        self.env[command_tee.LOG_ENV] = str(self.tmp / "missing" / "dir" / "x.log")  # e.g. a sandbox denying it
        child = self.as_codex("echo hi; exit 4")
        out, _ = child.communicate(timeout=20)
        self.assertEqual((child.returncode, out), (4, b"hi\n"))

    def test_the_follower_shows_codex_output_live_once(self):
        from harmony import task_follow
        stream = task_follow.Source(Path("s"), "#5 review-1", "stream", 5, None)
        live = stream.live = task_follow.Source(Path("c"), "#5 review-1", "commands", 5, None)

        def item(kind, item_id, **fields):
            return json.dumps({"type": kind, "item": {"id": item_id, "type": "command_execution",
                                                      "command": "/bin/zsh -lc 'python3 -m unittest'", **fields}})
        self.assertEqual(stream.render(item("item.started", "c1")), ["$ /bin/zsh -lc 'python3 -m unittest'"])
        self.assertEqual(stream.running, {"c1": "/bin/zsh -lc 'python3 -m unittest'"})
        self.assertEqual(live.render("test_a ... FAIL"), ["  ┆ test_a ... FAIL"])
        live.lines += 1
        self.assertEqual(stream.render(item("item.completed", "c1", exit_code=1, aggregated_output="test_a ... FAIL")),
                         ["  │ ✗ returned exit 1 (its output is shown live, ┆)"])
        stream.render(item("item.started", "c2"))
        # Nothing reached the log (e.g. a shell other than zsh): the output when it returns, as before.
        self.assertEqual(stream.render(item("item.completed", "c2", exit_code=0, aggregated_output="only here")),
                         ["  │ only here"])
        self.assertEqual(stream.running, {})

    def test_the_worker_follows_a_codex_phases_command_log(self):
        from harmony import task_follow
        follower = task_follow.Follower(self.tmp, None, self.tmp, io.StringIO())
        follower.attached = True
        attempt = {"node": "review-1", "role": "reviewer", "provider": "codex", "run_id": "5-w1-review-1",
                   "stream": str(self.tmp / "5-w1-review-1.stream.jsonl"), "state": "invoking"}
        follower._follow_task(5, None, {"active": {"workflow_id": "5-w1", "attempts": [attempt]}}, [], 0.0)
        stream = follower.sources[Path(os.path.realpath(attempt["stream"]))]
        self.assertEqual(stream.live.path, self.log)  # the link, not where it points: one source, read through it
        self.as_codex("echo progress").communicate(timeout=20)
        self.assertEqual(stream.live.tail.read(), ["progress"])


class Terminal:
    """A real pseudo-terminal running one process, as a person's terminal window does."""

    ANSI = re.compile(r"\x1b\[[0-9;]*m")

    def __init__(self, argv: list[str], *, cwd: Path, env: dict):
        with warnings.catch_warnings():  # the test server's threads: harmless, the child only execs
            warnings.simplefilter("ignore", DeprecationWarning)
            self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover - the child execs at once
            try:
                os.chdir(cwd)
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)
        self.raw, self.lock = b"", threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.status: int | None = None

    def _read(self) -> None:
        while True:
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            with self.lock:
                self.raw += chunk

    def text(self) -> str:
        with self.lock:
            return self.ANSI.sub("", self.raw.decode("utf-8", "replace")).replace("\r", "")

    def wait_for(self, needle: str, timeout: float = 30) -> str:
        deadline = time.time() + timeout
        while needle not in self.text():
            if time.time() > deadline:
                raise AssertionError(f"{needle!r} never appeared in the terminal:\n{self.text()}")
            time.sleep(0.05)
        return self.text()

    def ctrl_c(self) -> int:
        os.write(self.fd, b"\x03")  # the terminal's own interrupt: SIGINT to the follower's foreground group
        deadline = time.time() + 20
        while time.time() < deadline:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.status = os.waitstatus_to_exitcode(status)
                self.reader.join(5)
                return self.status
            time.sleep(0.05)
        raise AssertionError("the follower did not stop on Ctrl-C:\n" + self.text())

    def close(self) -> None:
        if self.status is None:
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)
                os.waitpid(self.pid, 0)
        with contextlib.suppress(OSError):
            os.close(self.fd)


class TerminalFollow(Simulated):
    """AC6 end to end: tasks queued through the Companion's own HTTP routes (what the UI calls), the production queue,
    worker and recorder, a Claude phase whose command really runs through its shell prefix, and `nlh follow` as its
    own process in a real terminal. Only the model is simulated (no provider is paid or contacted)."""

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "harmony.json").write_text(json.dumps({"runs_dir": str(self.runs)}))
        self.fake_claude = self.tmp / "fake_claude.py"
        self.fake_claude.write_text(FAKE_CLAUDE)
        self.release = self.tmp / "release"
        self.command = ("echo 'test_first (m.T) ... ok'; " + RELEASE_WAIT.format(release=self.release)
                        + "; echo 'test_second (m.T) ... ok'; echo 'Ran 2 tests'")
        self.terminals: list[Terminal] = []
        prefix = mock.patch.dict(os.environ, NO_PREFIX, clear=True)  # the phase's prefix is this test's to give
        prefix.start()
        self.addCleanup(prefix.stop)

    def follow(self) -> Terminal:
        env = {**NO_PREFIX, "PYTHONPATH": str(ROOT), "TERM": "xterm"}
        env.pop("NO_COLOR", None)
        terminal = Terminal([sys.executable, "-B", "-m", "harmony.cli", "--project", str(self.repo), "follow"],
                            cwd=ROOT, env=env)
        self.terminals.append(terminal)
        self.addCleanup(terminal.close)
        return terminal

    def invoke(self, spec: dict) -> int:
        """The genuine recorder; the writer's provider is a real process running its command like Claude Code."""
        if spec["role"] != "writer":
            return run_recorder(spec, *default_reply()(0, spec))
        self.assertIn(command_tee.PREFIX_ENV, spec["environment"])  # the worker gave the phase its live copy
        return run_recorder(spec, [], popen=lambda argv: subprocess.Popen(
            [sys.executable, str(self.fake_claude), self.command], stdout=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL, env={**NO_PREFIX, **spec["environment"]}))

    def test_a_ui_started_queue_followed_live_in_a_real_terminal(self):
        first = self.follow()
        first.wait_for("[IDLE] nothing is running; still following")
        self.queued(5, 6)  # the UI's Add to queue: POST /api/queue/add, which starts the first task
        first.wait_for("[RUNNING] Task #5")
        self.assertIn("\x1b[", first.raw.decode())  # it knows it is a terminal (colored states)

        index = max(i for i, launch in enumerate(self.launches) if launch[0] == 5)
        result: dict = {}

        def worker():
            try:
                result["state"] = te.run_worker(self.board_obj(), 5, self.launches[index][1], self.launches[index][2],
                                                runs_dir=self.runs, invoke=self.invoke,
                                                config=self.httpd.execution_config, lock=self.locks[index])
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                result["error"] = exc
            finally:
                self.locks[index].close()
        running = threading.Thread(target=worker, daemon=True)
        running.start()
        try:
            # The command's first test while the command is still blocked: live, not on completion.
            text = first.wait_for("#5 implement │   ┆ test_first (m.T) ... ok")
            self.assertIn("#5 implement started: writer on claude", text)
            self.assertIn("#5 implement │ $ echo 'test_first", text)
            self.assertNotIn("┆ test_second", text)
            self.assertTrue(running.is_alive())

            # Ctrl-C stops only the view; a new follower attaches to the same running phase without restarting it.
            self.assertEqual(first.ctrl_c(), 0)
            self.assertIn("follower stopped; the execution itself is unaffected and continues", first.text())
            self.assertTrue(running.is_alive())
            second = self.follow()
            attached = second.wait_for("#5 implement │   ┆ test_first (m.T) ... ok")
            self.assertIn("[RUNNING] Task #5", attached)
            self.assertIn("attached; its last command output so far", attached)
        finally:
            self.release.touch()
            running.join(60)
        self.assertNotIn("error", result, result)
        self.assertEqual(result["state"], "awaiting_gate")
        text = second.wait_for("[WAITING] Task #5")
        self.assertIn("#5 implement │   ┆ test_second (m.T) ... ok", text)
        self.assertIn("#5 implement │   │ returned (its output is shown live, ┆)", text)
        self.assertIn("#5 review-1 ended: recorded", text)  # the simulated review returns within one status poll
        self.assertIn("#5 check tests/test_widget.py: PASSED", text)
        self.assertEqual(text.count("┆ test_first (m.T) ... ok"), 1, text)  # attached once, never repeated
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1")])  # one worker, never a second

        # The queue's next task: a failed review needs a human, and the stopped queue says so.
        self.chain(exited=(5, "5-w1"))
        second.wait_for("[RUNNING] Task #6")
        self.assertEqual(self.run_to_end(6, default_reply("fail")), "review_failed")
        second.wait_for("[BLOCKED] Task #6")
        self.chain(exited=(6, "6-w1"))
        second.wait_for("[BLOCKED] queue stopped: parked tasks need your decision")
        self.assertEqual(second.ctrl_c(), 0)
        evidence = os.environ.get("HARMONY_BROWSER_EVIDENCE")
        if evidence:  # the terminal transcript, for whoever reviews this run
            Path(evidence).mkdir(parents=True, exist_ok=True)
            (Path(evidence) / "follow-terminal.txt").write_text(first.text() + "\n" + second.text())


if __name__ == "__main__":
    unittest.main()

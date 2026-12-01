"""Automatic reviewed checkpoints and the queue's task-to-task handoff under a standing authorization.

Real git in isolated temporary repositories; the production queue, worker, recorder, graph, ledger and approval code;
only the providers and the dispatcher are simulated. Nothing here touches this checkout, a remote or a model.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from test_task_branches import BranchFixture, run_git
from test_task_kickoff import claude_events, codex_events, te, todo_ticket, verdict
from harmony import cli, task_branches, task_evidence, task_queue


class Handoff(BranchFixture):
    def queued(self, *task_ids):
        for task_id in task_ids:
            self.write(todo_ticket(task_id))
        for task_id in task_ids:
            self.assertEqual(self.add(task_id)[1]["queued"], True)

    def authorize(self, tasks=None):
        return task_queue.authorize_checkpoints(self.board_obj(), by="norman", via="test", now=te._now(), tasks=tasks)

    def commits(self, ref):
        return int(self.git("rev-list", "--count", f"{self.base}..{ref}"))

    def launched(self):
        return [(task_id, workflow_id) for task_id, workflow_id, _ in self.launches]

    def commit_requests(self, task_id):
        return [r for r in self.ticket(task_id).get("approval_requests") or [] if r["action"] == "commit"]

    def outcomes(self, task_id):
        return [row["outcome"] for row in task_queue.QueueStore(self.workflow).load()["history"]
                if row["task_id"] == task_id]

    def run_writer(self, task_id, *, during_review=None, review="pass"):
        """The task's dispatched worker: its writer edits its file; `during_review` is someone else's work meanwhile."""
        reply = self.writer(review, task_id)

        def simulated(n, spec):
            if spec["role"] == "reviewer" and during_review:
                during_review()
            return reply(n, spec)
        return self.run_to_end(task_id, simulated)

    def unrelated(self):
        (self.repo / "staged.txt").write_text("staged\n")
        self.git("add", "staged.txt")
        (self.repo / "README.md").write_text("unstaged\n")
        (self.repo / "untracked.txt").write_text("untracked\n")


class TheWholeQueue(Handoff):
    def test_three_tasks_hand_over_with_no_human_step_between_them(self):
        self.authorize()
        self.queued(5, 6, 7)
        for index, (task_id, following) in enumerate(((5, 6), (6, 7), (7, None))):
            self.assertEqual(self.launches[index][0], task_id)
            self.assertEqual(self.run_writer(task_id), "awaiting_gate")
            result = self.chain(exited=(task_id, f"{task_id}-w1"))  # what the worker's supervisor does at its exit
            rec = self.rec(task_id)
            sha = rec["checkpoints"][0]["sha"]
            self.assertEqual(self.git("show", "--name-only", "--format=", sha), f"task-{task_id}.txt")
            self.assertEqual(self.commits(sha), 1)  # every branch starts from the base, nothing carried over
            self.assertEqual(self.git("rev-parse", rec["name"]), sha)
            self.assertEqual(result["dispatched"], [(following, f"{following}-w1")] if following else [])
            self.assertEqual(self.git("status", "--porcelain"), "")
            self.assertEqual(self.git("rev-parse", "main"), self.base)
            self.assertEqual(self.rec(task_id)["base_sha"], self.base)
        self.assertEqual(self.launched(), [(5, "5-w1"), (6, "6-w1"), (7, "7-w1")])
        self.assertEqual(self.git("remote"), "")

    def test_each_commit_is_traceable_to_the_authorization_through_the_canonical_records(self):
        grant = self.authorize()["authorization"]
        self.queued(5, 6)
        self.run_writer(5)
        self.chain(exited=(5, "5-w1"))
        checkpoint = self.rec(5)["checkpoints"][0]
        self.assertEqual((checkpoint["label"], checkpoint["review"], checkpoint["authorization"],
                          checkpoint["authorized_by"]), ("reviewed", "passed", grant["id"], "norman"))
        body = self.git("log", "-1", "--format=%B", checkpoint["sha"])
        self.assertIn(f"Harmony-Authorization: {grant['id']}", body)
        self.assertIn("Harmony-Review: passed", body)
        request = self.commit_requests(5)[-1]
        self.assertEqual((request["state"], request["decision"]["by"], request["decision"]["via"]),
                         ("approved", "execution-queue", "standing-authorization"))
        self.assertIn(grant["id"], request["decision"]["note"])
        self.assertIn("norman", request["decision"]["note"])
        self.assertEqual((request["execution"]["outcome"], request["execution"]["result_ref"]),
                         ("succeeded", checkpoint["sha"]))
        self.assertIn("checkpointed", self.outcomes(5))
        # It grants nothing beyond the commit.
        auth = self.ticket(5)["authorization"]
        self.assertFalse(auth.get("merge_granted") or auth.get("publish_granted") or auth.get("release_granted"))

    def test_final_human_acceptance_stays_available_and_does_not_block_the_next_task(self):
        self.authorize()
        self.queued(5, 6)
        self.run_writer(5)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        result = next(t for t in self.queue()["results"]["tasks"] if t["task_id"] == 5)
        self.assertEqual(result["status"], "ready_for_review")
        self.assertEqual(result["checkpoints"], [self.rec(5)["checkpoints"][0]["sha"]])
        board = self.board_obj()
        request = board.request_approval(5, action="workflow_complete", summary="Reviewed and checkpointed",
                                         actor="human", now=te._now(), via="test")["request"]
        decided = board.decide(5, request_id=request["id"], action="workflow_complete", gate=request["gate_id"],
                               binding=request["binding_token"], decision="approve", actor="human", now=te._now(),
                               via="test")
        self.assertEqual(decided["request"]["state"], "approved")
        self.assertEqual(self.ticket(5)["status"], "DONE")

    def test_a_task_that_changed_nothing_makes_no_commit_and_no_approval(self):
        self.authorize()
        self.queued(5, 6)

        def no_edits(n, spec):
            return (codex_events(verdict("pass")) if spec["role"] == "reviewer" else claude_events()), 0
        self.run_to_end(5, no_edits)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.assertEqual((self.commits(self.rec(5)["name"]), self.commit_requests(5)), (0, []))

    def test_a_correction_after_a_failed_review_commits_only_what_passed(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "branches": {"base": "main"}}})
        self.authorize()
        self.queued(5, 6)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict(next(reviews))), 0
            (self.repo / "task-5.txt").write_text(spec["role"])
            (self.repo / f"{spec['role']}.txt").write_text(spec["role"])
            if spec["role"] == "correction":
                (self.repo / "writer.txt").unlink()  # the correction took this file back out
            return claude_events(), 0
        self.assertEqual(self.run_to_end(5, reply), "awaiting_gate")
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        sha = self.rec(5)["checkpoints"][0]["sha"]
        self.assertEqual(self.git("show", "--name-only", "--format=", sha).split(), ["correction.txt", "task-5.txt"])
        self.assertEqual(self.git("show", f"{sha}:task-5.txt"), "correction")


class UnrelatedWork(Handoff):
    def test_it_stays_exactly_as_it_was_and_holds_the_next_task(self):
        self.authorize()
        self.queued(5, 6)
        self.assertEqual(self.run_writer(5, during_review=self.unrelated), "awaiting_gate")
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual(result["dispatched"], [])
        self.assertIn("Held before Task #6", result["message"])
        for name in ("staged.txt", "README.md", "untracked.txt"):
            self.assertIn(name, result["message"])
        # The reviewed file was checkpointed by itself; the rest is untouched, staged state included.
        sha = self.rec(5)["checkpoints"][0]["sha"]
        self.assertEqual(self.git("show", "--name-only", "--format=", sha), "task-5.txt")
        self.assertEqual(self.git("status", "--porcelain").split("\n"),
                         ["M README.md", "A  staged.txt", "?? untracked.txt"])  # git() strips the leading space
        self.assertEqual((self.repo / "README.md").read_text(), "unstaged\n")
        self.assertEqual(self.git("stash", "list"), "")
        self.assertEqual(self.head(), self.rec(5)["name"])
        self.assertEqual([e["task_id"] for e in self.queue()["entries"]], [6])
        # The reason is retained once, however often it is asked again.
        self.chain()
        self.chain()
        self.assertEqual(self.outcomes(5).count("handoff_held"), 1)
        # Once the person moves their work away, the queue goes on with no further approval.
        self.git("reset", "--quiet", "staged.txt")
        (self.repo / "staged.txt").unlink()
        (self.repo / "untracked.txt").unlink()
        self.git("checkout", "--quiet", "--", "README.md")
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)

    def test_a_file_that_already_held_other_work_is_committed_only_as_the_passing_review_saw_it(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "branches": {"base": "main"}}})
        self.authorize()
        self.queued(5, 6)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                if (self.repo / "shared.txt").exists() is False:
                    (self.repo / "shared.txt").write_text("someone else's\n")
                return codex_events(verdict(next(reviews))), 0
            if spec["role"] == "correction":
                (self.repo / "shared.txt").write_text("someone else's\nand the correction's\n")
            (self.repo / "task-5.txt").write_text(spec["role"])
            return claude_events(), 0
        self.assertEqual(self.run_to_end(5, reply), "awaiting_gate")
        # Edited after the review, its ownership is ambiguous and nothing is committed.
        (self.repo / "shared.txt").write_text("someone else's\nand the correction's\nand later\n")
        tip = self.sha()
        status = self.git("status", "--porcelain")
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual(result["dispatched"], [])
        self.assertIn("ownership of shared.txt is ambiguous", result["message"])
        self.assertIn("did not see its current content", result["message"])
        self.assertEqual((self.sha(), self.git("status", "--porcelain"), self.commit_requests(5)), (tip, status, []))
        # Exactly as the passing review saw it, it is part of this task's reviewed change (Task 104's
        # task_execution.py held Task 106's preserved work before its writer changed it), named as mixed.
        (self.repo / "shared.txt").write_text("someone else's\nand the correction's\n")
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        checkpoint = self.rec(5)["checkpoints"][0]
        self.assertEqual(self.git("show", "--name-only", "--format=", checkpoint["sha"]).split(),
                         ["shared.txt", "task-5.txt"])
        self.assertEqual(checkpoint["covers"], {"mixed": {
            "shared.txt": "it held other uncommitted work before this task's writer changed it"}})
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_partly_staged_file_of_the_task_holds(self):
        self.authorize()
        self.queued(5, 6)

        def partly():
            self.git("add", "task-5.txt")
            with (self.repo / "task-5.txt").open("a") as handle:
                handle.write("more\n")
        reply = self.writer(task_id=5)

        def simulated(n, spec):
            events = reply(n, spec)
            if spec["role"] == "writer":
                partly()
            return events
        self.assertEqual(self.run_to_end(5, simulated), "awaiting_gate")
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        self.assertIn("partly staged", result["message"])
        self.assertEqual(self.git("status", "--porcelain"), "AM task-5.txt")

    def test_an_edit_after_the_review_is_not_covered(self):
        self.authorize()
        self.queued(5, 6)
        self.assertEqual(self.run_writer(5), "awaiting_gate")
        (self.repo / "task-5.txt").write_text("edited after the review\n")
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        self.assertIn("task-5.txt changed after the independent review", result["message"])
        self.assertEqual(self.commit_requests(5), [])

    def test_the_branch_moving_after_the_review_is_not_covered(self):
        self.authorize()
        self.queued(5, 6)
        self.run_writer(5)
        (self.repo / "other.txt").write_text("other")
        self.git("add", "other.txt")
        self.git("commit", "--quiet", "-m", "by hand")
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        self.assertIn("its branch moved after the review", result["message"])


class Refusals(Handoff):
    def test_a_failed_review_is_never_checkpointed_and_holds_with_the_reason(self):
        self.authorize()
        self.queued(5, 6)
        self.assertEqual(self.run_writer(5, review="fail"), "review_failed")
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha(), self.commit_requests(5)), ([], tip, []))
        self.assertIn("Held before Task #6", result["message"])
        self.assertIn("never checkpointed", result["message"])
        self.assertEqual(self.git("status", "--porcelain"), "?? task-5.txt")
        self.assertEqual(self.queue()["parked"][0]["task_id"], 5)

    def test_without_an_authorization_it_holds_and_says_how_to_give_one(self):
        self.queued(5, 6)
        self.run_writer(5)
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        self.assertEqual(len(self.commit_requests(5)), 1)
        self.assertEqual(self.commit_requests(5)[0]["state"], "pending")
        self.assertIn("no standing checkpoint authorization", result["message"])
        self.assertIn("authorize-checkpoints", result["message"])
        self.assertIn("approve 5-commit-1 in Inspect", result["message"])

    def test_a_later_queue_authorization_does_not_reach_back_but_naming_the_task_does(self):
        self.queued(5, 6)
        self.run_writer(5)
        self.chain(exited=(5, "5-w1"))
        self.authorize()
        tip = self.sha()
        result = self.chain()
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        self.assertIn("not 5-w1", result["message"])
        self.authorize(tasks=[5])
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)

    def test_a_task_outside_the_queue_is_not_covered_by_the_queue_authorization(self):
        self.authorize()
        self.write(todo_ticket(7))
        self.assertEqual(self.start(7, "start-outside-0007")[0], 202)
        self.write(todo_ticket(8))
        self.add(8)
        self.run_writer(7)
        result = self.chain(exited=(7, "7-w1"))
        self.assertEqual(result["dispatched"], [])
        self.assertIn("not 7-w1", result["message"])

    def test_revoking_stops_further_commits_and_keeps_the_record(self):
        self.authorize()
        self.queued(5, 6)
        self.run_writer(5)
        task_queue.revoke_checkpoints(self.board_obj(), by="norman", now=te._now())
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        grants = task_queue.QueueStore(self.workflow).load()["checkpoint_authorizations"]
        self.assertEqual(grants[0]["revoked_by"], "norman")
        self.assertEqual(self.queue()["checkpoints"], [])

    def test_a_next_task_without_its_own_execution_approval_is_not_started(self):
        self.authorize()
        self.queued(5)
        self.write(todo_ticket(6, authorization={"granted": False}))
        self.add(6)
        self.run_writer(5)
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual(result["dispatched"], [])
        self.assertIn("Task #6 needs execution approval", result["message"])
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)  # the finished task's own work is still saved

    def test_a_refusing_hook_holds_and_retries_to_one_commit_once_it_is_fixed(self):
        self.authorize()
        self.queued(5, 6)
        self.run_writer(5)
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        tip = self.sha()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], tip))
        self.assertIn("refused", result["message"])
        self.assertEqual(self.git("status", "--porcelain"), "?? task-5.txt")
        hook.unlink()
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)
        self.assertEqual(len(self.commit_requests(5)), 1)

    def test_another_writers_work_is_never_checkpointed_mid_run(self):
        self.authorize()
        self.queued(5, 6)
        self.run_writer(5)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        seen = []
        reply = self.writer(task_id=6)

        def simulated(n, spec):
            events = reply(n, spec)
            if spec["role"] == "writer":  # a repeated notification arrives while Task #6 is writing
                tip = self.sha()
                seen.append(self.chain(exited=(5, "5-w1")))
                self.assertEqual(self.sha(), tip)
            return events
        self.run_to_end(6, simulated)
        self.assertEqual(seen[0]["dispatched"], [])
        self.assertEqual(self.commit_requests(6), [])

    def test_only_a_human_named_authorization_is_recorded(self):
        for by in ("", "  ", None):
            with self.assertRaises(te.store.StoreError):
                task_queue.authorize_checkpoints(self.board_obj(), by=by, via="test", now=te._now())
        with self.assertRaises(te.store.StoreError):
            self.authorize(tasks=[404])
        self.assertEqual(self.queue()["checkpoints"], [])


class Recovery(Handoff):
    def ready(self):
        self.authorize()
        self.queued(5, 6)
        self.assertEqual(self.run_writer(5), "awaiting_gate")

    def finishes_once(self, requests=1):
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)
        self.assertEqual(len(self.rec(5)["checkpoints"]), 1)
        self.assertIsNone(self.rec(5)["intent"])
        self.assertEqual(self.launched(), [(5, "5-w1"), (6, "6-w1")])
        self.assertEqual(len(self.commit_requests(5)), requests)
        self.assertEqual(self.commit_requests(5)[-1]["execution"]["outcome"], "succeeded")
        self.chain()
        self.assertEqual(self.launched(), [(5, "5-w1"), (6, "6-w1")])

    def test_interrupted_after_the_request_before_its_record(self):
        self.ready()
        with mock.patch.object(task_branches, "_store_record", side_effect=OSError("simulated crash")):
            self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [])
        self.assertIsNone(self.rec(5)["intent"])
        self.assertEqual(self.commit_requests(5)[0]["state"], "pending")
        self.finishes_once()

    def test_interrupted_after_the_intent_before_the_decision(self):
        self.ready()
        board_type = type(self.board_obj())
        with mock.patch.object(board_type, "decide", side_effect=te.store.StoreError("simulated")):
            self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [])
        self.assertEqual(self.commit_requests(5)[0]["state"], "pending")
        self.assertIsNotNone(self.rec(5)["intent"])
        self.finishes_once()

    def test_interrupted_after_the_decision_before_the_commit(self):
        self.ready()
        with mock.patch.object(task_branches, "_scoped_commit", side_effect=task_branches.BranchError("simulated")):
            self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [])
        self.assertEqual(self.commit_requests(5)[0]["state"], "approved")
        self.assertEqual(self.commits(self.rec(5)["name"]), 0)
        self.finishes_once()

    def test_interrupted_after_the_commit_before_its_record(self):
        self.ready()
        board_type = type(self.board_obj())
        with mock.patch.object(board_type, "record_execution", side_effect=OSError("simulated crash")):
            self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [])
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)
        self.assertIsNotNone(self.rec(5)["intent"])
        self.finishes_once()

    def test_interrupted_after_the_record_before_the_dispatch(self):
        self.ready()
        real = te.kickoff
        with mock.patch.object(te, "kickoff", side_effect=OSError("simulated crash")):
            with self.assertRaises(OSError):
                self.chain(exited=(5, "5-w1"))
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)
        self.assertIs(te.kickoff, real)
        self.finishes_once()

    def test_a_ticket_edit_between_the_request_and_the_decision_issues_a_fresh_request(self):
        self.ready()
        board = self.board_obj()
        with mock.patch.object(type(board), "decide", side_effect=te.store.StoreError("simulated")):
            self.chain(exited=(5, "5-w1"))
        doc = self.ticket(5)
        doc["execution_note"] = "changed after the request"
        self.write(doc)
        self.finishes_once(requests=2)
        self.assertEqual(self.commit_requests(5)[0]["state"], "superseded")

    def test_a_worker_lost_mid_phase_keeps_its_attribution(self):
        self.authorize()
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure(5))
        board = self.board_obj()
        task_branches.begin_phase(board, 5, role="writer", node="implement", workflow_id="5-w1")
        (self.repo / "task-5.txt").write_text("written, then the worker died")
        task_branches.begin_phase(board, 5, role="reviewer", node="review-1", workflow_id="5-w1")
        changes = self.rec(5)["changes"]
        self.assertEqual(sorted(changes["owned"]), ["task-5.txt"])
        self.assertEqual(sorted(changes["reviewed"]["owned"]), ["task-5.txt"])
        self.assertEqual(changes["mixed"], {})

    def test_repeated_and_concurrent_notifications_make_one_commit_and_one_launch(self):
        self.ready()
        errors = []

        def notify():
            try:
                self.chain(exited=(5, "5-w1"))
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
        threads = [threading.Thread(target=notify) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.chain(exited=(5, "5-w1"))
        status, _ = self.act("advance")
        self.assertEqual(status, 200)
        self.assertEqual(self.commits(self.rec(5)["name"]), 1)
        self.assertEqual(self.launched(), [(5, "5-w1"), (6, "6-w1")])
        self.assertEqual(self.outcomes(5).count("checkpointed"), 1)
        self.assertEqual(self.outcomes(6).count("dispatched"), 1)

    def test_a_poll_never_commits_but_says_the_advance_can(self):
        self.ready()
        for _ in range(3):
            view = self.queue()
        self.assertEqual(self.commits(self.rec(5)["name"]), 0)
        self.assertEqual(self.git("status", "--porcelain"), "?? task-5.txt")
        self.assertEqual(self.launched(), [(5, "5-w1")])
        self.assertEqual(view["current"]["verdict"], "succeeded")
        self.assertTrue(view["can_advance"])
        self.finishes_once()


class TheLiveHold(Handoff):
    """Task #95 passed review and six files were left on its branch before any phase was recorded; #97 waited."""

    FILES = ("harmony/a.py", "harmony/b.py", "docs/c.md", "tests/d.py", "tests/e.py", "README.md")

    def setUp(self):
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": 0, "branches": {"base": "main"},
                                      "unattended": {"validation_retries": 0, "recovery_retries": 0}}})
        patcher = mock.patch.object(task_evidence, "RUN_SUITE", lambda spec: {
            "exit_code": 0, "output": "Ran 3 tests in 0.1s\n\nOK\n", "error": None})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.queued(5, 6)

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict("pass")), 0
            for name in self.FILES:
                path = self.repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("work\n")
            return claude_events(), 0
        with mock.patch.object(task_branches, "begin_phase"), mock.patch.object(task_branches, "end_phase"):
            self.assertEqual(self.run_to_end(5, reply), "awaiting_gate")
        self.assertNotIn("changes", self.rec(5))
        self.tip = self.sha()

    def ask_all(self):
        return task_branches.request_checkpoint(self.board_obj(), self.config(), 5, paths=list(self.FILES),
                                                message="Reconcile completed tasks", actor="human", now=te._now())

    def test_the_hold_names_the_work_and_nothing_guesses_its_ownership(self):
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], self.tip))
        self.assertIn("Held before Task #6", result["message"])
        self.authorize()  # a queue-wide authorization given afterwards covers neither the workflow nor unnamed files
        self.assertEqual(self.chain()["dispatched"], [])
        self.authorize(tasks=[5])  # naming the task is not enough either: nothing says which files are its own
        result = self.chain()
        self.assertEqual((result["dispatched"], self.sha()), ([], self.tip))
        self.assertIn("nothing records which files", result["message"])

    def test_it_resolves_under_the_same_policy_with_the_paths_named_and_the_task_authorized(self):
        grant = self.authorize(tasks=[5])["authorization"]
        self.ask_all()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual(result["dispatched"], [(6, "6-w1")], result["message"])
        sha = self.rec(5)["checkpoints"][0]["sha"]
        self.assertEqual(sorted(self.git("show", "--name-only", "--format=", sha).split()), sorted(self.FILES))
        self.assertEqual(self.git("rev-list", "--count", f"{self.tip}..{sha}"), "1")
        self.assertEqual(self.git("status", "--porcelain"), "")
        request = self.commit_requests(5)[-1]
        self.assertIn(grant["id"], request["decision"]["note"])
        self.assertEqual(request["execution"]["result_ref"], sha)
        self.assertEqual(self.launched(), [(5, "5-w1"), (6, "6-w1")])

    def test_the_named_route_still_refuses_anything_changed_since_the_passing_checks(self):
        self.authorize(tasks=[5])
        (self.repo / "docs/c.md").write_text("edited after the checks passed\n")
        self.ask_all()
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual((result["dispatched"], self.sha()), ([], self.tip))
        self.assertIn("Reviewed checkpoint awaits verification", result["message"])
        self.assertIn("stale", result["message"])
        self.assertEqual(self.commit_requests(5)[-1]["state"], "pending")

    def test_a_human_approval_of_the_same_commit_still_works_with_no_authorization(self):
        request = self.ask_all()["intent"]["request_id"]
        self.approve_commit(5, request)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.commit_requests(5)[-1]["decision"]["by"], "human")


class Surfaces(Handoff):
    def test_the_companion_records_and_ends_the_authorization_and_shows_it(self):
        self.write(todo_ticket(5))
        self.add(5)
        status, body = self.act("checkpoints", allow=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["queue"]["checkpoints"][0]["via"], "companion")
        self.assertIn("Nothing is pushed", body["message"])
        again = self.act("checkpoints", allow=True)[1]  # the same record, not a second one
        self.assertEqual(len(again["queue"]["checkpoints"]), 1)
        self.assertEqual(self.act("checkpoints", allow="yes")[0], 400)
        self.assertEqual(self.act("checkpoints", allow=True, expected_revision=-1)[0], 409)
        self.assertEqual(self.act("checkpoints", allow=False)[1]["queue"]["checkpoints"], [])
        self.assertEqual(len(self.launches), 1)  # recording it launches nothing

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["--project", str(self.repo), "task", "branch", *args])
        return code, output.getvalue()

    def test_the_cli_names_the_human_and_can_revoke(self):
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--project", str(self.repo), "task", "branch", "authorize-checkpoints"])
        self.write(todo_ticket(5))
        code, text = self.run_cli("authorize-checkpoints", "--by", "norman", "--task-id", "5")
        self.assertEqual(code, 0, text)
        grant = task_queue.QueueStore(self.workflow).load()["checkpoint_authorizations"][0]
        self.assertEqual((grant["by"], grant["tasks"], grant["via"]), ("norman", [5], "cli"))
        self.assertEqual(self.run_cli("authorize-checkpoints", "--by", "norman", "--revoke")[0], 0)
        self.assertTrue(task_queue.QueueStore(self.workflow).load()["checkpoint_authorizations"][0]["revoked_at"])

    def test_branches_off_records_no_phases_and_no_authorization_reaches_git(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 0}})
        self.authorize()
        self.queued(5, 6)
        with mock.patch.object(task_branches, "_git", side_effect=AssertionError("git ran")):
            self.run_writer(5)
            self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.assertNotIn("branch", self.ledger(5))


STALE_QUEUE = """

def advance(board, config, **kwargs):
    with open(board.workflow / "stale-queue-ran", "a", encoding="utf-8") as handle:
        handle.write(__file__ + "\\n")
    return {"dispatched": [], "message": "the old queue does not hand over", "outcome": None}
"""

FAKE_PROVIDER = """#!{python}
import json, os, re, shlex, subprocess, sys
if len(sys.argv) > 1 and sys.argv[1] == 'sandbox':
    raise SystemExit(subprocess.call(sys.argv[sys.argv.index('--') + 1:]))
prompt = sys.stdin.read()
if os.environ.get('HARMONY_WORKER_READINESS'):
    from harmony import worker_readiness as wr, task_execution as te
    command = next(line for line in prompt.splitlines() if line.startswith('python3 -B ') and line.endswith('worker_readiness.py'))
    checked = subprocess.run(shlex.split(command), capture_output=True, text=True)
    output = checked.stdout.strip()
    result = json.loads(next(line[len(wr.MARK):] for line in output.splitlines() if line.startswith(wr.MARK)))
    if {writes}:
        prefix = [{{'type':'assistant','message':{{'content':[{{'type':'tool_use','id':'probe','name':'Bash','input':{{'command':command}}}}]}}}},
                  {{'type':'user','message':{{'content':[{{'type':'tool_result','tool_use_id':'probe','content':output}}]}}}}]
    else:
        prefix = [{{'type':'item.completed','item':{{'type':'command_execution','command':command,'status':'completed','exit_code':0,'aggregated_output':output}}}}]
    for event in prefix: print(json.dumps(event))
    if not result['ok']: raise SystemExit(1)
if {writes}:
    head = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], capture_output=True, text=True).stdout
    with open("task-" + re.search(r"task/(\\d+)-", head).group(1) + ".txt", "a") as handle:
        handle.write("written\\n")
print({events!r})
"""

COMPANION = textwrap.dedent("""
    import subprocess, sys
    repo, mode, tasks = sys.argv[1], sys.argv[2], [int(t) for t in sys.argv[3:]]
    sys.path.insert(0, repo)
    from pathlib import Path
    from harmony import task_execution as te, task_queue
    runs = Path(repo) / ".direct-runs"
    board = te.store.Board(Path(repo) / ".workflow", Path(repo))
    if mode == "unfrozen":  # a dispatcher that predates the frozen package starts the runner in the checkout
        te.runtime_package = lambda b: te.PACKAGE
    else:
        te.runtime_package(board)  # as the Companion does when it starts
    if mode == "moved":  # the checkout moved under the running Companion
        subprocess.run(["git", "switch", "--quiet", "main"], cwd=repo, check=True)
    config = te.load_config(Path(repo))
    task_queue.authorize_checkpoints(board, by="norman", via="test", now=te._now())
    for task in tasks:
        assert task_queue.enqueue(board, config, task, expected_revision=1, actor="ui", now=te._now())["queued"]
    print(task_queue.advance(board, config, live=[], actor="ui", now=te._now(), runs_dir=runs,
                             dispatch=lambda b, t, w: te.spawn_worker(b, t, w, runs_dir=runs))["message"])
""")


class SelfHosted(unittest.TestCase):
    """Harmony developing itself: real git, real processes and the real recorder, only the provider CLIs are scripts.

    The checkout holds Harmony's own package. The approved base holds the implementation that hands over; `main` holds
    an older queue that cannot, so a checkout moved onto it replaces the queue's code on disk while the worker,
    supervisor and successor still have to run. Workers run the accepted committed package (te.worker_package,
    Task #104), never the Companion's unaccepted copy, so the accepted base is what must hand over.
    """

    ENV_DROPPED = ("GIT_", "HARMONY_", "DIRECT_RUN", "ANTHROPIC_", "CLAUDE", "CODEX_")
    BASE = "where-the-companion-started"  # the approved base: the implementation that hands over

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="harmony-self-hosted-")).resolve()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.workflow = self.repo / ".workflow"
        (self.workflow / "tickets").mkdir(parents=True)
        (self.workflow / "executions").mkdir()
        (self.repo / ".direct-runs").mkdir()
        self.git("init", "--quiet", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.repo / ".gitignore").write_text(".workflow/\n.direct-runs/\nharmony.json\n__pycache__/\nbin/\n")
        (self.repo / "harmony.json").write_text(json.dumps({"execution": {
            "version": 1, "correction_ceiling": 0, "branches": {"base": self.BASE},
            "unattended": {"validation_retries": 0, "recovery_retries": 0},
            "validation": {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}}}))
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_widget.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        pass\n")
        shutil.copytree(te.PACKAGE, self.repo / "harmony", ignore=shutil.ignore_patterns("__pycache__", "tests"))
        current = (self.repo / "harmony/task_queue.py").read_text()
        with (self.repo / "harmony/task_queue.py").open("a") as handle:
            handle.write(STALE_QUEUE)
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "an older release")
        self.older = self.git("rev-parse", "main")
        self.git("switch", "--quiet", "-c", self.BASE)
        (self.repo / "harmony/task_queue.py").write_text(current)
        self.git("commit", "--quiet", "-am", "the implementation that hands over")
        self.base = self.git("rev-parse", self.BASE)
        self.bin = self.repo / "bin"
        self.bin.mkdir()
        for name, events, writes in (("claude", claude_events(), True), ("codex", codex_events(verdict("pass")), False)):
            script = self.bin / name
            script.write_text(FAKE_PROVIDER.format(python=sys.executable, writes=writes,
                                                   events="\n".join(json.dumps(e) for e in events)))
            script.chmod(0o755)

    def git(self, *args):
        return run_git(self.repo, *args).stdout.strip()

    def environment(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(self.ENV_DROPPED)}
        return {**env, "PATH": f"{self.bin}{os.pathsep}{env.get('PATH', '')}"}

    def ledger(self, task_id):
        path = self.workflow / "executions" / f"{task_id}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def queue(self):
        return json.loads(task_queue.QueueStore(self.workflow).path.read_text())

    def logs(self):
        return {path.name: path.read_text() for path in (self.workflow / "executions").glob("*.log")}

    def run_queue(self, mode, *tasks):
        """Dispatch as the Companion does, then let the detached workers and supervisors finish on their own."""
        for task_id in tasks:
            (self.workflow / "tickets" / f"{task_id}.json").write_text(json.dumps(todo_ticket(task_id)))
        started = subprocess.run([sys.executable, "-B", "-c", COMPANION, str(self.repo), mode, *map(str, tasks)],
                                 cwd=self.repo, env=self.environment(), capture_output=True, text=True, timeout=60)
        self.assertEqual(started.returncode, 0, started.stderr)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if (self.workflow / "stale-queue-ran").exists() or any(
                    "execution queue:" in text for name, text in self.logs().items()
                    if name.startswith(f"{tasks[-1]}.")):
                return
            time.sleep(0.2)
        self.fail(f"the queue never finished Task #{tasks[-1]}: {self.queue()['history']}\n{self.logs()}")

    def assert_handed_over(self, *tasks):
        logs = "\n".join(self.logs().values())
        self.assertFalse((self.workflow / "stale-queue-ran").exists(), logs)
        history = self.queue()["history"]
        for task_id in tasks:
            self.assertEqual([r["workflow_id"] for r in history if r["task_id"] == task_id
                              and r["outcome"] == "dispatched"], [f"{task_id}-w1"], logs)
            rec = self.ledger(task_id)["branch"]
            self.assertEqual(len(rec["checkpoints"]), 1, logs)
            sha = rec["checkpoints"][0]["sha"]
            self.assertEqual(self.git("rev-parse", rec["name"]), sha)
            self.assertEqual(self.git("rev-parse", f"{sha}^"), self.base)
            self.assertEqual(self.git("show", "--name-only", "--format=", sha), f"task-{task_id}.txt")
            self.assertIn("Harmony-Authorization: checkpoints-1", self.git("log", "-1", "--format=%B", sha))
            # The worker ran on frozen code: its recorder and the release guard it hands the provider are the copy's.
            argv = next(a["argv"] for a in self.ledger(task_id)["active"]["attempts"] if a.get("role") == "writer")
            self.assertTrue(argv[argv.index("--settings") + 1].startswith(str(self.workflow / "runtime")), argv)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", self.BASE), self.base)
        self.assertEqual(self.git("rev-parse", "main"), self.older)
        self.assertEqual(self.git("remote"), "")

    def test_three_tasks_hand_over_in_real_processes_on_the_accepted_package(self):
        self.run_queue("started", 5, 6, 7)
        self.assert_handed_over(5, 6, 7)
        self.assertEqual(len(list((self.workflow / "runtime").iterdir())), 1)

    def test_a_companion_keeps_the_code_it_started_with_when_the_checkout_moves(self):
        self.run_queue("moved", 5, 6)
        self.assert_handed_over(5, 6)

    def test_a_runner_started_in_the_checkout_moves_itself_to_the_frozen_copy_keeping_its_lock(self):
        self.run_queue("unfrozen", 5, 6)
        self.assert_handed_over(5, 6)


class FrozenPackage(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="harmony-frozen-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.package = self.root / "harmony"
        (self.package / "tests").mkdir(parents=True)
        (self.package / "__pycache__").mkdir()
        (self.package / "code.py").write_text("one")
        (self.package / "tests/test_code.py").write_text("test")
        (self.package / "__pycache__/code.pyc").write_text("cache")
        self.runtimes = self.root / ".workflow/runtime"
        self.board = types.SimpleNamespace(project_root=self.root, board_root=self.root, workflow=self.root / ".workflow")
        for patcher in (mock.patch.object(te, "PACKAGE", self.package), mock.patch.dict(te._RUNTIMES, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_process_stays_on_what_it_froze_and_the_same_content_is_the_same_copy(self):
        frozen = te.runtime_package(self.board)
        self.assertEqual((frozen / "code.py").read_text(), "one")
        self.assertFalse((frozen / "tests").exists() or (frozen / "__pycache__").exists())
        (self.package / "code.py").write_text("two")
        self.assertEqual(te.runtime_package(self.board), frozen)
        self.assertEqual((frozen / "code.py").read_text(), "one")
        te._RUNTIMES.clear()  # a new process, on other code
        self.assertNotEqual(te.runtime_package(self.board), frozen)
        (self.package / "code.py").write_text("one")
        te._RUNTIMES.clear()
        self.assertEqual(te.runtime_package(self.board), frozen)

    def test_a_process_on_a_frozen_copy_starts_its_successor_from_that_copy(self):
        frozen = te.runtime_package(self.board)
        with mock.patch.object(te, "PACKAGE", frozen):
            self.assertEqual(te.runtime_package(self.board), frozen)
        self.assertEqual(len(list(self.runtimes.iterdir())), 1)

    def test_a_package_outside_the_project_is_used_as_it_is(self):
        board = types.SimpleNamespace(project_root=self.root / "elsewhere", board_root=self.root / "elsewhere", workflow=self.root / ".workflow")
        self.assertEqual(te.runtime_package(board), self.package)
        self.assertFalse(self.runtimes.exists())

    def test_a_lost_race_uses_the_copy_the_other_process_made(self):
        frozen = te.runtime_package(self.board)
        real, unseen = Path.is_dir, [False]  # the other process finishes right after this one looked

        def is_dir(path):
            return unseen.pop() if path == frozen.parent and unseen else real(path)
        with mock.patch.object(Path, "is_dir", is_dir):
            self.assertEqual(te._freeze_package(self.runtimes), frozen)
        self.assertEqual([p.name for p in self.runtimes.iterdir()], [frozen.parent.name])


if __name__ == "__main__":
    unittest.main()

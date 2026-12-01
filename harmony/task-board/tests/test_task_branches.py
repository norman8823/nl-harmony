"""Per-task branches, checkpoints and queue transitions (harmony/task_branches.py).

Real git in isolated temporary repositories and a local bare remote; providers are simulated through the genuine
recorder. Nothing here touches this checkout, a real remote or a model.
"""
import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock

from test_task_kickoff import (QueueFixture, claude_events, codex_events, default_reply, te, todo_ticket, verdict)
from harmony import cli, task_branches, task_queue

BRANCHED = {"execution": {"version": 1, "correction_ceiling": 0, "branches": {"base": "main"}}}


def run_git(cwd, *args, check=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=check)


class BranchFixture(QueueFixture):
    def setUp(self):
        super().setUp()
        self.configure(BRANCHED)
        self.git("init", "--quiet", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.repo / ".gitignore").write_text(".workflow/\nharmony.json\n")
        (self.repo / "README.md").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "base")
        self.base = self.sha("main")
        self.heads = []

    def git(self, *args, check=True):
        return run_git(self.repo, *args, check=check).stdout.strip()

    def sha(self, ref="HEAD"):
        return self.git("rev-parse", ref)

    def head(self):
        return self.git("symbolic-ref", "--short", "HEAD")

    def branches(self):
        return sorted(self.git("for-each-ref", "--format=%(refname:short)", "refs/heads").split())

    def config(self):
        return self.httpd.execution_config()

    def rec(self, task_id=5):
        return self.ledger(task_id).get("branch")

    def writer(self, review="pass", task_id=5):
        """A simulated provider whose writer edits this task's file and notes the branch it ran on."""
        def reply(n, spec):
            self.heads.append((spec["role"], self.head()))
            if spec["role"] == "reviewer":
                return codex_events(verdict(review)), 0
            with (self.repo / f"task-{task_id}.txt").open("a") as handle:
                handle.write(f"{spec['role']}\n")
            return claude_events(), 0
        return reply

    def run_task(self, task_id=5, review="pass"):
        self.write(todo_ticket(task_id))
        self.assertEqual(self.start(task_id, f"start-{task_id:012d}")[0], 202)
        invoke, calls = self.genuine(self.writer(review, task_id))
        lock = self.locks[-1]
        state = te.run_worker(self.board_obj(), task_id, f"{task_id}-w1", self.launches[-1][2], runs_dir=self.runs,
                              invoke=invoke, config=self.httpd.execution_config, lock=lock)
        lock.close()
        return state, calls

    def approve_commit(self, task_id, request_id):
        request = next(r for r in self.ticket(task_id)["approval_requests"] if r["id"] == request_id)
        self.board_obj().decide(task_id, request_id=request_id, action="commit", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="human", now=te._now(),
                                via="test")

    def ask(self, task_id=5, paths=("task-5.txt",), wip=False, by="human"):
        return task_branches.request_checkpoint(self.board_obj(), self.config(), task_id, paths=list(paths),
                                                message="Save the work", actor=by, now=te._now(), wip=wip)

    def apply(self, task_id=5):
        return task_branches.perform_checkpoint(self.board_obj(), self.config(), task_id, actor="agent", now=te._now())

    def ensure(self, task_id=5, workflow_id=None):
        return task_branches.ensure(self.board_obj(), self.config(), task_id, live=[], actor="test", now=te._now(),
                                    workflow_id=workflow_id)

    def dirty_everything(self):
        """Unrelated staged, unstaged and untracked work; returns the status it must be preserved as."""
        (self.repo / "staged.txt").write_text("staged\n")
        self.git("add", "staged.txt")
        (self.repo / "README.md").write_text("unstaged\n")
        (self.repo / "untracked.txt").write_text("untracked\n")
        return self.git("status", "--porcelain")


class Policy(BranchFixture):
    def test_policy_shape(self):
        parsed = te.parse_config(BRANCHED)
        self.assertEqual(parsed["branches"], {"base": "main", "prefix": "task/", "remote": "origin"})
        for bad in ({}, {"base": "main", "force": True}, {"base": "../main"}, {"base": "main", "prefix": "x"},
                    {"base": "task/x"}, "main"):
            config = te.parse_config({"execution": {"version": 1, "branches": bad}})
            self.assertFalse(config["enabled"], bad)
            self.assertIn("execution.branches", config["problem"])

    def test_off_by_default_runs_no_git_and_records_nothing(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 0}})
        with mock.patch.object(task_branches, "_git", side_effect=AssertionError("git ran")):
            state, _ = self.run_task()
            self.assertIsNone(task_branches.queue_gate(self.board_obj(), self.config(), []))
            self.assertIsNone(task_branches.ensure(self.board_obj(), self.config(), 5, live=[], actor="t", now="n"))
        self.assertEqual(state, "awaiting_gate")
        self.assertNotIn("branch", self.ledger())
        self.assertEqual(self.head(), "main")

    def test_the_branch_policy_does_not_change_what_an_execution_approval_covers(self):
        ticket = todo_ticket(5)
        plain = te.effective_settings(te.parse_config({"execution": {"version": 1, "correction_ceiling": 0,
                                                                     "validation": self.config()["validation"]}}),
                                      ticket)[0]
        branched = te.effective_settings(self.config(), ticket)[0]
        self.assertEqual(te.execution_digest(ticket, plain), te.execution_digest(ticket, branched))


class Kickoff(BranchFixture):
    def test_creates_a_dedicated_branch_from_the_base_before_implementation(self):
        state, _ = self.run_task()
        self.assertEqual(state, "awaiting_gate")
        rec = self.rec()
        self.assertTrue(rec["name"].startswith("task/5-"))
        self.assertEqual((rec["base_ref"], rec["base_sha"], rec["state"], rec["task_id"], rec["workflows"]),
                         ("main", self.base, "ready", 5, ["5-w1"]))
        self.assertEqual({head for _, head in self.heads}, {rec["name"]})
        self.assertEqual(self.head(), rec["name"])
        self.assertEqual(self.sha("main"), self.base)
        self.assertEqual(self.sha(rec["name"]), self.base)  # the kickoff itself commits nothing

    def test_same_task_corrections_stay_on_the_one_branch(self):
        self.configure({"execution": {**BRANCHED["execution"], "correction_ceiling": 1}})
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            self.heads.append((spec["role"], self.head()))
            if spec["role"] == "reviewer":
                return codex_events(verdict(next(reviews))), 0
            (self.repo / "task-5.txt").write_text(spec["role"])
            return claude_events(), 0
        self.write(todo_ticket(5))
        self.start()
        invoke, calls = self.genuine(reply)
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "correction", "reviewer"])
        self.assertEqual({head for _, head in self.heads}, {self.rec()["name"]})
        self.assertEqual(self.branches(), sorted(["main", self.rec()["name"]]))

    def test_retries_and_resumed_sessions_reuse_the_recorded_branch(self):
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure(workflow_id="5-w1"))
        name, before = self.rec()["name"], self.branches()
        self.assertIsNone(self.ensure(workflow_id="5-w1"))
        self.git("switch", "--quiet", "main")
        self.assertIsNone(self.ensure(workflow_id="5-w2"))  # a later session, a clean checkout elsewhere
        self.assertEqual((self.head(), self.branches(), self.rec()["workflows"]), (name, before, ["5-w1", "5-w2"]))
        self.assertEqual(self.rec()["base_sha"], self.base)

    def test_own_uncheckpointed_work_stays_on_its_branch_when_the_task_resumes(self):
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure())
        (self.repo / "task-5.txt").write_text("interrupted")
        self.assertIsNone(self.ensure())
        self.assertEqual((self.repo / "task-5.txt").read_text(), "interrupted")

    def test_interrupted_creation_finishes_without_a_second_branch(self):
        self.write(todo_ticket(5))
        real = task_branches._git

        def fail_on(command):
            def git(root, *args, **kwargs):
                if args[0] == command:
                    raise task_branches.BranchError("simulated interruption")
                return real(root, *args, **kwargs)
            return git
        with mock.patch.object(task_branches, "_git", fail_on("branch")):  # the record is durable, nothing else
            self.assertIn("simulated", self.ensure())
        self.assertEqual((self.rec()["state"], self.branches()), ("creating", ["main"]))
        name = self.rec()["name"]
        with mock.patch.object(task_branches, "_git", fail_on("switch")):  # the branch exists, not entered
            self.assertIn("simulated", self.ensure())
        self.assertEqual((self.rec()["state"], self.head(), self.branches()), ("creating", "main", sorted(["main", name])))
        self.assertIsNone(self.ensure())
        self.assertEqual((self.rec()["state"], self.head(), self.rec()["name"]), ("ready", name, name))
        self.assertEqual(self.branches(), sorted(["main", name]))

    def test_an_existing_unrecorded_branch_is_not_adopted(self):
        self.write(todo_ticket(5))
        self.git("branch", "task/5-someone-elses")
        problem = self.ensure()
        self.assertIn("not adopted", problem)
        self.assertIn("Next action", problem)
        self.assertEqual(self.head(), "main")
        self.assertIsNone(self.rec())

    def test_a_deleted_recorded_branch_is_never_silently_recreated(self):
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure())
        name = self.rec()["name"]
        self.git("switch", "--quiet", "main")
        self.git("branch", "-D", name)
        problem = self.ensure()
        self.assertIn("is gone", problem)
        self.assertIn(f"git branch {name}", problem)
        self.assertEqual(self.branches(), ["main"])

    def test_merged_work_retires_the_branch_and_later_work_gets_the_next_generation(self):
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure())
        first = self.rec()["name"]
        (self.repo / "task-5.txt").write_text("done")
        self.git("add", "task-5.txt")
        self.git("commit", "--quiet", "-m", "work")
        self.git("switch", "--quiet", "main")
        self.git("merge", "--quiet", "--ff-only", first)
        self.assertIsNone(self.ensure())
        rec = self.rec()
        self.assertEqual((rec["name"], rec["generation"], rec["base_sha"], rec["previous"][0]["name"]),
                         (first + "-g2", 2, self.sha("main"), first))
        self.assertEqual(self.head(), first + "-g2")

    def test_kickoff_touches_no_remote(self):
        remote = self.tmp / "remote.git"
        run_git(self.tmp, "init", "--quiet", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "--quiet", "origin", "main")
        before = run_git(remote, "for-each-ref").stdout
        self.run_task()
        self.assertEqual(run_git(remote, "for-each-ref").stdout, before)
        self.assertEqual(self.sha("main"), self.base)


class DirtyAndBusyCheckouts(BranchFixture):
    def test_start_refuses_unrelated_work_and_claims_nothing(self):
        status = self.dirty_everything()
        self.write(todo_ticket(5))
        code, body = self.start()
        self.assertEqual((code, body["outcome"], body["dispatch"]), (200, "not_admitted", False))
        self.assertIn("1 staged, 1 unstaged and 1 untracked", body["message"])
        self.assertIn("Next action", body["message"])
        self.assertEqual(self.launches, [])
        self.assertIsNone(self.ledger()["active"])
        self.assertIsNone(self.rec())
        self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
        self.assertEqual((self.git("status", "--porcelain"), self.head()), (status, "main"))
        self.assertEqual((self.repo / "README.md").read_text(), "unstaged\n")

    def test_work_that_appears_after_the_claim_stops_the_workflow_before_any_provider(self):
        self.write(todo_ticket(5))
        self.start()
        status = self.dirty_everything()
        invoke, calls = self.genuine(self.writer())
        self.assertEqual(self.work(invoke), "stopped")
        self.assertEqual(calls, [])
        self.assertIn("uncommitted work", self.ledger()["active"]["reason"])
        self.assertEqual((self.git("status", "--porcelain"), self.head()), (status, "main"))
        self.assertIsNone(self.rec())
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")
        self.assertIn("Next action", self.ticket(5)["board"]["next_action"])

    def test_a_refused_workflow_resumes_on_its_new_branch_once_the_checkout_is_clean(self):
        self.write(todo_ticket(5))
        self.start()
        self.dirty_everything()
        invoke, _ = self.genuine(self.writer())
        self.assertEqual(self.work(invoke), "stopped")
        self.git("reset", "--quiet", "--hard")
        for name in ("untracked.txt", "staged.txt"):
            (self.repo / name).unlink(missing_ok=True)
        self.to_todo()
        self.assertEqual(self.start(5, "start-000000000002")[0], 202)
        invoke, calls = self.genuine(self.writer())
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual({head for _, head in self.heads}, {self.rec()["name"]})
        self.assertEqual(self.rec()["workflows"], ["5-w1"])

    def test_another_tasks_writer_refuses_the_switch(self):
        self.write(todo_ticket(5))
        self.write(todo_ticket(6))
        self.start(6, "start-000000000006")  # claimed and holding its worker lock
        problem = self.ensure(5)
        self.assertIn("Task #6", problem)
        self.assertEqual((self.head(), self.branches()), ("main", ["main"]))

    def test_detached_head_and_operations_in_progress_are_refused(self):
        self.write(todo_ticket(5))
        self.git("switch", "--quiet", "--detach")
        self.assertIn("detached", self.ensure())
        self.git("switch", "--quiet", "main")
        self.git("switch", "--quiet", "-c", "other")
        (self.repo / "README.md").write_text("other\n")
        self.git("commit", "--quiet", "-am", "other")
        self.git("switch", "--quiet", "main")
        (self.repo / "README.md").write_text("main\n")
        self.git("commit", "--quiet", "-am", "main")
        self.git("merge", "other", check=False)
        self.assertIn("a merge is in progress", self.ensure())
        self.assertEqual(self.head(), "main")

    def test_a_directory_that_is_not_the_repository_root_is_refused(self):
        nested = self.repo / "nested"
        nested.mkdir()
        (self.repo / "nested/keep.txt").write_text("x")
        board = te.store.Board(self.workflow, nested)
        self.write(todo_ticket(5))
        problem = task_branches.ensure(board, self.config(), 5, live=[], actor="t", now="n")
        self.assertIn("not the root", problem)


class Checkpoints(BranchFixture):
    def test_execution_approval_never_permits_a_commit(self):
        self.run_task()  # granted execution; nothing asked for a commit
        tip = self.sha()
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()
        self.assertIn("no authorized checkpoint", caught.exception.message)
        request = self.ask()["intent"]["request_id"]
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()  # requested, not approved
        self.assertIn(f"approve {request}", caught.exception.message)
        self.assertEqual(self.sha(), tip)
        self.assertEqual(self.git("status", "--porcelain"), "?? task-5.txt")

    def test_scoped_commit_holds_only_the_approved_paths_and_preserves_the_rest(self):
        self.run_task()
        status = self.dirty_everything()
        request = self.ask()["intent"]["request_id"]
        self.approve_commit(5, request)
        sha = self.apply()["checkpoint"]["sha"]
        self.assertEqual(self.sha(), sha)
        self.assertEqual(self.git("show", "--name-only", "--format=", sha), "task-5.txt")
        body = self.git("log", "-1", "--format=%B")
        self.assertTrue(body.startswith("Save the work\n"))
        self.assertIn("Harmony-Task: 5", body)
        self.assertIn("Harmony-Review: passed", body)
        self.assertIn(f"Harmony-Commit-Request: {request}", body)
        self.assertEqual(self.git("status", "--porcelain"), status.replace("?? task-5.txt\n", ""))
        self.assertEqual((self.repo / "README.md").read_text(), "unstaged\n")
        self.assertEqual(self.sha("main"), self.base)
        # Recorded on the branch and, verified, on the approval it spent.
        checkpoint = self.rec()["checkpoints"][0]
        self.assertEqual((checkpoint["sha"], checkpoint["label"], checkpoint["review"], checkpoint["paths"]),
                         (sha, "reviewed", "passed", ["task-5.txt"]))
        self.assertIsNone(self.rec()["intent"])
        execution = next(r for r in self.ticket(5)["approval_requests"] if r["id"] == request)["execution"]
        self.assertEqual((execution["outcome"], execution["result_ref"]), ("succeeded", sha))
        with self.assertRaises(te.store.StoreError):
            self.apply()  # one authorization, one commit
        self.assertEqual(self.sha(), sha)

    def test_changed_content_is_not_covered_by_the_approval(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        (self.repo / "task-5.txt").write_text("edited after approval")
        tip = self.sha()
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()
        self.assertIn("changed after it was authorized", caught.exception.message)
        self.assertEqual(self.sha(), tip)

    def test_paths_outside_the_uncommitted_work_are_refused(self):
        self.run_task()
        for bad in (["README.md"], ["../escape"], ["/etc/passwd"]):
            with self.assertRaises(te.store.StoreError):
                self.ask(paths=bad)
        self.assertIsNone(self.rec()["intent"])

    def test_unfinished_work_cannot_take_the_review_gated_path_and_is_labelled_wip(self):
        state, _ = self.run_task(review="fail")
        self.assertNotEqual(state, "awaiting_gate")
        with self.assertRaises(te.store.StoreError) as caught:
            self.ask()
        self.assertIn("no review recorded as pass", caught.exception.message)
        self.assertIsNone(self.rec()["intent"])
        self.ask(wip=True)
        checkpoint = self.apply()["checkpoint"]
        self.assertEqual((checkpoint["label"], checkpoint["review"], checkpoint["authorized_by"]),
                         ("wip", "failed", "human"))
        body = self.git("log", "-1", "--format=%B")
        self.assertTrue(body.startswith("WIP: Save the work\n"))
        self.assertIn("Harmony-Review: failed", body)
        self.assertEqual(self.ticket(5).get("approvals", {}).get("commit"), None)  # no approval was implied

    def test_a_commit_interrupted_before_its_record_is_recognized_not_repeated(self):
        self.run_task()
        request = self.ask()["intent"]["request_id"]
        self.approve_commit(5, request)
        board = self.board_obj()
        with mock.patch.object(type(board), "record_execution", side_effect=OSError("simulated crash")):
            with self.assertRaises(OSError):
                self.apply()
        sha = self.sha()
        self.assertNotEqual(sha, self.base)
        self.assertIsNotNone(self.rec()["intent"])
        self.assertEqual(self.apply()["checkpoint"]["sha"], sha)
        self.assertEqual(self.sha(), sha)
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..HEAD"), "1")
        self.assertEqual(next(r for r in self.ticket(5)["approval_requests"] if r["id"] == request)
                         ["execution"]["result_ref"], sha)

    def test_a_refusing_hook_commits_nothing_and_leaves_new_files_untracked(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        tip = self.sha()
        with self.assertRaises(te.store.StoreError):
            self.apply()
        self.assertEqual((self.sha(), self.git("status", "--porcelain")), (tip, "?? task-5.txt"))

    def hook(self, name, body):
        path = self.repo / ".git/hooks" / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def assert_undone(self, tip, status, fragment):
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()
        self.assertIn(fragment, caught.exception.message)
        self.assertEqual((self.sha(), self.git("status", "--porcelain")), (tip, status))
        self.assertEqual(self.rec()["checkpoints"], [])
        self.assertIsNotNone(self.rec()["intent"])
        request = next(r for r in self.ticket(5)["approval_requests"] if r["action"] == "commit")
        self.assertNotIn("execution", request)

    def test_a_hook_cannot_add_unauthorized_paths_to_the_commit(self):
        self.run_task()
        status = self.dirty_everything()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        self.hook("pre-commit", "git add untracked.txt README.md staged.txt\n")
        self.assert_undone(self.sha(), status, "untracked.txt")
        self.assertEqual((self.repo / "README.md").read_text(), "unstaged\n")

    def test_a_hook_cannot_change_authorized_content(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        self.hook("pre-commit", "echo injected >> task-5.txt\ngit add task-5.txt\n")
        tip = self.sha()
        self.assert_undone(tip, "?? task-5.txt", "task-5.txt")
        self.assertIn("injected", (self.repo / "task-5.txt").read_text())  # the hook's edit stays for review
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()
        self.assertIn("changed after it was authorized", caught.exception.message)

    def test_a_post_commit_hook_cannot_amend_or_add_commits(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        (self.repo / "other.txt").write_text("other\n")
        status = self.git("status", "--porcelain")
        tip = self.sha()
        self.hook("post-commit", "rm .git/hooks/post-commit\ngit add other.txt\ngit commit --quiet --amend --no-edit\n")
        self.assert_undone(tip, status, "other.txt")
        self.hook("post-commit", "rm .git/hooks/post-commit\ngit add other.txt\ngit commit --quiet -m extra\n")
        self.assert_undone(tip, status, "one commit on the authorized parent")

    def test_a_hook_cannot_remove_the_wip_label(self):
        self.run_task(review="fail")
        self.ask(wip=True)
        self.hook("commit-msg", "sed -i.bak 's/^WIP: //' \"$1\"\n")
        tip = self.sha()
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()
        self.assertIn("subject or checkpoint trailer", caught.exception.message)
        self.assertEqual((self.sha(), self.git("status", "--porcelain")), (tip, "?? task-5.txt"))

    def test_a_hook_that_changes_nothing_still_runs(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        self.hook("pre-commit", "touch .git/hook-ran\n")
        sha = self.apply()["checkpoint"]["sha"]
        self.assertTrue((self.repo / ".git/hook-ran").exists())
        self.assertEqual(self.git("show", "--name-only", "--format=", sha), "task-5.txt")

    def test_tracked_edits_deletions_and_new_files_commit_the_expected_tree(self):
        self.run_task()
        (self.repo / "README.md").unlink()
        (self.repo / "sp ace.txt").write_text("new\n")
        self.approve_commit(5, self.ask(paths=("task-5.txt", "README.md", "sp ace.txt"))["intent"]["request_id"])
        sha = self.apply()["checkpoint"]["sha"]
        self.assertEqual(self.git("rev-parse", f"{sha}^{{tree}}"), self.git("write-tree"))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_an_interrupted_commit_with_other_content_is_not_recognized(self):
        self.run_task()
        intent = self.ask(wip=True)["intent"]
        (self.repo / "other.txt").write_text("other\n")
        self.git("add", "task-5.txt", "other.txt")
        self.git("commit", "--quiet", "-m", f"WIP: Save the work\n\nHarmony-Checkpoint: {intent['content_sha']}")
        with self.assertRaises(te.store.StoreError):
            self.apply()
        self.assertEqual(self.rec()["checkpoints"], [])

    def test_a_checkpoint_needs_the_checkout_on_the_tasks_branch(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        (self.repo / "task-5.txt").unlink()
        self.git("switch", "--quiet", "main")
        with self.assertRaises(te.store.StoreError) as caught:
            self.apply()
        self.assertIn("not Task #5's branch", caught.exception.message)
        self.assertEqual(self.sha("main"), self.base)


class QueueTransitions(BranchFixture):
    def queued(self, *task_ids):
        for task_id in task_ids:
            self.write(todo_ticket(task_id))
        for task_id in task_ids:
            self.assertEqual(self.add(task_id)[1]["queued"], True)

    def first_run(self, task_id=5):
        self.assertEqual(self.launches[-1][0], task_id)
        return self.run_to_end(task_id, self.writer(task_id=task_id))

    def test_sequential_tasks_get_their_own_branches_without_any_wrap(self):
        self.queued(5, 6)
        self.assertEqual(self.first_run(5), "awaiting_gate")
        first = self.rec(5)["name"]
        # The previous task's work is dirty and unauthorized: the queue holds and says what to do.
        result = self.chain(exited=(5, "5-w1"))
        self.assertEqual(result["dispatched"], [])
        self.assertIn("Held before Task #6", result["message"])
        self.assertIn("Next action", result["message"])
        self.assertIn("commit request", result["message"])
        self.assertEqual(next(r for r in self.ticket(5)["approval_requests"] if r["action"] == "commit")["state"], "pending")
        view = self.queue()
        self.assertEqual(view["state"], "waiting")
        self.assertIn("Held before Task #6", view["message"])
        self.assertEqual([e["task_id"] for e in view["entries"]], [6])
        # An approved checkpoint isolates it; the next advance commits and moves on.
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        self.assertEqual(self.queue()["state"], "ready")
        self.assertEqual(self.git("status", "--porcelain"), "?? task-5.txt")  # a poll never commits
        result = self.chain()
        self.assertEqual(result["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.git("show", "--name-only", "--format=", first), "task-5.txt")
        self.assertEqual(self.first_run(6), "awaiting_gate")
        second = self.rec(6)["name"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.head(), second)
        self.assertEqual(self.rec(6)["base_sha"], self.base)
        self.assertFalse((self.repo / "task-5.txt").exists())  # never carried across
        self.assertEqual(self.sha("main"), self.base)

    def test_a_clean_previous_task_lets_the_queue_advance(self):
        self.queued(5, 6)
        reply = self.writer()

        def no_edits(n, spec):
            events, code = reply(n, spec)
            (self.repo / "task-5.txt").unlink(missing_ok=True)
            return events, code
        self.run_to_end(5, no_edits)
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])

    def test_unrelated_dirty_work_holds_the_queue_and_keeps_its_order_and_tickets(self):
        status = self.dirty_everything()
        self.write(todo_ticket(5))
        self.write(todo_ticket(6))
        revision = self.ticket(5)["board"]["revision"]
        body = self.add(5)[1]
        self.assertTrue(body["queued"])
        self.assertEqual(self.launches, [])
        self.add(6)
        view = self.queue()
        self.assertEqual([e["task_id"] for e in view["entries"]], [5, 6])
        self.assertIn("Held before Task #5", view["message"])
        self.assertFalse(view["can_advance"])
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual((self.git("status", "--porcelain"), self.head()), (status, "main"))
        self.assertEqual(self.ticket(5)["board"]["revision"], revision)
        self.assertEqual(self.ledger(5)["active"], None)

    def test_the_gate_does_not_stop_a_task_continuing_on_its_own_branch(self):
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure(5))
        (self.repo / "task-5.txt").write_text("own")
        gate = task_branches.queue_gate(self.board_obj(), self.config(), [])
        self.assertIsNone(task_branches.holds(gate, 5))
        self.assertIn("uncommitted work", task_branches.holds(gate, 6))

    def test_an_interrupted_transition_resumes_from_its_records(self):
        self.queued(5, 6)
        self.first_run(5)
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        board = self.board_obj()
        with mock.patch.object(type(board), "record_execution", side_effect=te.store.StoreError("simulated")):
            result = self.chain()
        self.assertEqual(result["dispatched"], [])  # held: the checkpoint's record did not finish
        self.assertIsNotNone(self.rec(5)["intent"])
        sha = self.sha()
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertIsNone(self.rec(5)["intent"])
        self.assertEqual(self.rec(5)["checkpoints"][0]["sha"], sha)
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..{sha}"), "1")

    def test_a_stopped_task_parks_with_its_next_action(self):
        self.queued(5)
        self.dirty_everything()
        invoke, _ = self.genuine(self.writer())
        lock = self.locks[-1]
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=lock)
        lock.close()
        self.assertEqual(state, "stopped")
        self.chain(exited=(5, "5-w1"))
        parked = self.queue()["parked"]
        self.assertEqual(parked[0]["task_id"], 5)
        self.assertIn("Next action", parked[0]["reason"])


class Closeout(BranchFixture):
    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        run_git(self.tmp, "init", "--quiet", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "--quiet", "origin", "main")

    def on_remote(self, ref):
        return run_git(self.remote, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip() or None

    def reviewed_task(self):
        self.run_task()
        self.approve_commit(5, self.ask()["intent"]["request_id"])
        return self.apply()["checkpoint"]["sha"]

    def plan(self):
        return task_branches.wrap_plan(self.board_obj(), self.config())

    def push(self, authorized_by="human"):
        return task_branches.wrap_push(self.board_obj(), self.config(), authorized_by=authorized_by, actor="agent",
                                       now=te._now())["results"]

    def test_plan_reads_only_and_prepares_the_draft_pr_from_the_records(self):
        sha = self.reviewed_task()
        before = self.ledger()["revision"]
        plan = self.plan()
        row = plan["branches"][0]
        self.assertEqual((row["task_id"], row["tip"], row["ahead"], row["needs_push"], row["label"]),
                         (5, sha, 1, True, "reviewed"))
        self.assertEqual(row["changed_files"], ["task-5.txt"])
        draft = row["draft_pr"]
        self.assertTrue(draft["draft"])
        self.assertEqual((draft["base"], draft["head"]), ("main", row["branch"]))
        self.assertIn("--draft", draft["command"])
        self.assertFalse(draft["title"].startswith("[WIP]"))
        self.assertIn(sha[:12], draft["body"])
        self.assertIn("human review", draft["body"])
        self.assertEqual(self.ledger()["revision"], before)
        self.assertIsNone(self.on_remote(f"refs/heads/{row['branch']}"))

    def test_unfinished_work_is_labelled_on_its_draft(self):
        self.run_task(review="fail")
        self.ask(wip=True)
        self.apply()
        row = self.plan()["branches"][0]
        self.assertEqual(row["label"], "unfinished")
        self.assertTrue(row["draft_pr"]["title"].startswith("[WIP]"))
        self.assertIn("UNFINISHED", row["draft_pr"]["body"])

    def test_commits_outside_recorded_checkpoints_are_not_shown_as_reviewed(self):
        self.reviewed_task()
        (self.repo / "other.txt").write_text("x")
        self.git("add", "other.txt")
        self.git("commit", "--quiet", "-m", "by hand")
        row = self.plan()["branches"][0]
        self.assertEqual(row["label"], "unfinished")
        self.assertIn("not made through a recorded checkpoint", row["draft_pr"]["body"])

    def test_push_needs_explicit_authorization(self):
        self.reviewed_task()
        result = self.push(authorized_by=None)
        self.assertEqual(result[0]["outcome"], "not_permitted")
        self.assertIn("Next action", result[0]["reason"])
        self.assertIsNone(self.on_remote(f"refs/heads/{self.rec()['name']}"))

    def test_authorized_push_is_verified_and_leaves_the_default_branch_alone(self):
        sha = self.reviewed_task()
        main_before = self.on_remote("refs/heads/main")
        result = self.push()
        self.assertEqual((result[0]["outcome"], result[0]["remote_sha"]), ("pushed", sha))
        self.assertEqual(self.on_remote(f"refs/heads/{self.rec()['name']}"), sha)
        self.assertEqual(self.on_remote("refs/heads/main"), main_before)
        self.assertEqual(self.rec()["pushed"]["authorized_by"], "human")
        self.assertEqual(self.push(), [])  # nothing outstanding

    def test_a_rejected_push_is_reported_and_never_forced(self):
        self.reviewed_task()
        name = self.rec()["name"]
        other = self.tmp / "other"
        run_git(self.tmp, "clone", "--quiet", str(self.remote), str(other))
        run_git(other, "switch", "--quiet", "-c", name)
        (other / "theirs.txt").write_text("theirs")
        run_git(other, "add", ".")
        run_git(other, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "theirs")
        run_git(other, "push", "--quiet", "origin", name)
        theirs = self.on_remote(f"refs/heads/{name}")
        result = self.push()
        self.assertEqual(result[0]["outcome"], "failed")
        self.assertIn("never force-pushed", result[0]["reason"])
        self.assertEqual(self.on_remote(f"refs/heads/{name}"), theirs)

    def test_a_protected_branch_is_never_pushed(self):
        self.reviewed_task()
        rec = self.rec()
        self.git("branch", "trunk", self.base)
        self.git("switch", "--quiet", "main")
        (self.repo / "r.txt").write_text("r")
        self.git("add", "r.txt")
        self.git("commit", "--quiet", "-m", "r")
        main_before = self.on_remote("refs/heads/main")
        policy = dict(self.config(), branches={"base": "trunk", "prefix": "task/", "remote": "origin"})
        task_branches._store_record(self.board_obj(), 5, {**rec, "name": "main", "base_sha": self.base})
        result = task_branches.wrap_push(self.board_obj(), policy, authorized_by="human", actor="a", now="n")["results"]
        self.assertEqual(result[0]["outcome"], "refused")
        self.assertEqual(self.on_remote("refs/heads/main"), main_before)

    def request_publish(self):
        return task_branches.request_publish(self.board_obj(), self.config(), 5, actor="agent", now=te._now())["request"]

    def approve_publish(self):
        request = self.request_publish()
        self.board_obj().decide(5, request_id=request["id"], action="publish", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="human", now=te._now(),
                                via="test")
        return request["id"]

    def publish_request(self, request_id):
        return next(r for r in self.ticket(5)["approval_requests"] if r["id"] == request_id)

    def later_wip_commit(self):
        (self.repo / "later.txt").write_text("unfinished\n")
        self.ask(paths=("later.txt",), wip=True)
        return self.apply()["checkpoint"]["sha"]

    def test_a_publish_approval_pushes_its_tip_and_records_the_execution(self):
        sha = self.reviewed_task()
        request_id = self.approve_publish()
        self.assertEqual(self.publish_request(request_id)["content_ref"], f"{self.rec()['name']} at {sha}")
        self.assertTrue(self.plan()["branches"][0]["publish_approved"])
        result = self.push(authorized_by=None)
        self.assertEqual((result[0]["outcome"], result[0]["remote_sha"], result[0]["request_id"]),
                         ("pushed", sha, request_id))
        self.assertEqual(self.on_remote(f"refs/heads/{self.rec()['name']}"), sha)
        execution = self.publish_request(request_id)["execution"]
        self.assertEqual((execution["outcome"], execution["result_ref"], execution["action"]),
                         ("succeeded", sha, "publish"))
        self.assertTrue(execution["evidence"])
        self.assertEqual(self.rec()["pushed"]["request_id"], request_id)
        self.assertEqual(self.push(authorized_by=None), [])

    def test_a_publish_approval_does_not_cover_later_commits(self):
        sha = self.reviewed_task()
        request_id = self.approve_publish()
        later = self.later_wip_commit()
        row = self.plan()["branches"][0]
        self.assertFalse(row["publish_approved"])
        self.assertIn(sha, row["publish_problem"])
        result = self.push(authorized_by=None)
        self.assertEqual(result[0]["outcome"], "not_permitted")
        self.assertIn("nlh task branch publish", result[0]["reason"])
        self.assertIsNone(self.on_remote(f"refs/heads/{self.rec()['name']}"))
        self.assertNotIn("execution", self.publish_request(request_id))
        # A new request names the later tip and says truthfully what it holds.
        request = self.request_publish()
        self.assertIn(later, request["content_ref"])
        self.assertIn("WIP", request["summary"])

    def test_a_publish_approval_with_no_exact_tip_permits_no_push(self):
        self.reviewed_task()
        board = self.board_obj()
        request = board.request_approval(5, action="publish", summary="Push it", actor="agent", now=te._now(),
                                         via="test")["request"]
        board.decide(5, request_id=request["id"], action="publish", gate=request["gate_id"],
                     binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="test")
        self.assertEqual(self.push(authorized_by=None)[0]["outcome"], "not_permitted")
        self.assertIsNone(self.on_remote(f"refs/heads/{self.rec()['name']}"))

    def test_the_branch_moving_after_the_plan_does_not_widen_the_push(self):
        sha = self.reviewed_task()
        self.approve_publish()
        real = task_branches.wrap_plan

        def plan_then_commit(board, config):
            plan = real(board, config)
            self.git("commit", "--quiet", "--allow-empty", "-m", "slipped in")
            return plan
        with mock.patch.object(task_branches, "wrap_plan", plan_then_commit):
            result = self.push(authorized_by=None)
        self.assertEqual(result[0]["outcome"], "pushed")
        self.assertEqual(self.on_remote(f"refs/heads/{self.rec()['name']}"), sha)

    def test_an_interrupted_publish_record_is_finished_without_another_push(self):
        sha = self.reviewed_task()
        request_id = self.approve_publish()
        board = self.board_obj()
        with mock.patch.object(type(board), "record_execution",
                               side_effect=te.store.StoreError("simulated failure")):
            result = task_branches.wrap_push(board, self.config(), authorized_by=None, actor="agent", now=te._now())
        self.assertIn("simulated failure", result["results"][0]["record_problem"])
        self.assertEqual(self.on_remote(f"refs/heads/{self.rec()['name']}"), sha)
        self.assertNotIn("execution", self.publish_request(request_id))
        result = self.push(authorized_by=None)
        self.assertEqual((result[0]["outcome"], result[0]["request_id"]), ("recorded", request_id))
        self.assertEqual(self.publish_request(request_id)["execution"]["result_ref"], sha)
        self.assertEqual(self.push(authorized_by=None), [])

    def test_a_rejected_push_under_approval_records_the_failure_and_keeps_the_approval(self):
        self.reviewed_task()
        request_id = self.approve_publish()
        name = self.rec()["name"]
        other = self.tmp / "other"
        run_git(self.tmp, "clone", "--quiet", str(self.remote), str(other))
        run_git(other, "switch", "--quiet", "-c", name)
        run_git(other, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "--quiet", "--allow-empty",
                "-m", "theirs")
        run_git(other, "push", "--quiet", "origin", name)
        self.assertEqual(self.push(authorized_by=None)[0]["outcome"], "failed")
        self.assertEqual(self.publish_request(request_id)["execution"]["outcome"], "failed")
        self.assertTrue(self.plan()["branches"][0]["publish_approved"])

    def test_a_named_closeout_push_does_not_spend_or_satisfy_a_publish_approval(self):
        self.reviewed_task()
        request_id = self.approve_publish()
        later = self.later_wip_commit()
        result = self.push()
        self.assertEqual((result[0]["outcome"], result[0]["request_id"]), ("pushed", None))
        self.assertEqual(self.rec()["pushed"]["authorized_by"], "human")
        self.assertEqual(self.on_remote(f"refs/heads/{self.rec()['name']}"), later)
        self.assertNotIn("execution", self.publish_request(request_id))

    def test_wip_only_work_cannot_request_a_publish_approval(self):
        self.run_task(review="fail")
        self.ask(wip=True)
        self.apply()
        with self.assertRaises(te.store.StoreError) as caught:
            self.request_publish()
        self.assertIn("commit has not been approved", caught.exception.message)

    def test_the_cli_requests_publish_approval_and_pushes_only_what_it_covers(self):
        (self.repo / "harmony.json").write_text(json.dumps({"execution": BRANCHED["execution"]}))
        sha = self.reviewed_task()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--project", str(self.repo), "task", "branch", "publish", "--task-id", "5", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["tip"], sha)
        with redirect_stdout(io.StringIO()):  # requested, not approved; a name does not override the narrower flag
            code = cli.main(["--project", str(self.repo), "task", "branch", "wrap", "--push", "--authorized-by", "human",
                             "--publish-approved-only"])
        self.assertEqual(code, 0)
        self.assertIsNone(self.on_remote(f"refs/heads/{self.rec()['name']}"))

    def test_the_cli_shows_the_plan_and_requires_a_named_push_authorization(self):
        (self.repo / "harmony.json").write_text(json.dumps({"execution": BRANCHED["execution"]}))
        self.reviewed_task()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--project", str(self.repo), "task", "branch", "wrap", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["branches"][0]["task_id"], 5)
        name = self.rec()["name"]
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            code = cli.main(["--project", str(self.repo), "task", "branch", "wrap", "--push"])
        self.assertNotEqual(code, 0)
        self.assertIsNone(self.on_remote(f"refs/heads/{name}"))


class ExecutionRecord(BranchFixture):
    def test_the_card_shows_the_recorded_branch(self):
        self.run_task()
        view = te.execution_view(self.workflow, self.runs, 5)
        self.assertEqual((view["branch"]["name"], view["branch"]["base_sha"]), (self.rec()["name"], self.base))

    def test_queue_module_still_imports_the_slot_check_unchanged_for_others(self):
        self.write(todo_ticket(6))
        self.start(6, "start-000000000006")
        board = self.board_obj()
        self.assertIn("Task #6", task_queue.slot_problem(board, [], probe_workers=True))
        self.assertIsNone(task_queue.slot_problem(board, [], probe_workers=True, exclude=6))


if __name__ == "__main__":
    unittest.main()

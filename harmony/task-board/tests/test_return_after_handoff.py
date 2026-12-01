"""A return for corrections on the merged runtime: with automatic checkpoints, real git and real worker processes.

Needs Task #99's automatic checkpoints, so it runs on a runtime holding both. Providers are simulated scripts.
"""
import json
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

from harmony import task_queue

if not hasattr(task_queue, "authorize_checkpoints"):
    raise unittest.SkipTest("needs the automatic checkpoints of Task #99")

import test_queue_handoff as handoff  # noqa: E402
from test_task_kickoff import te  # noqa: E402


class AfterAnAutomaticCheckpoint(handoff.Handoff):
    def returned(self):
        (self.repo / ".workflow/findings.txt").write_text("the reviewed result needs this correction")
        modules = self.workflow / "modules"
        (modules / "jsdom").mkdir(parents=True)
        (modules / "jsdom/package.json").write_text("{}")
        payload = dict(request_id="return-000000001", expected_revision=self.ticket(5)["board"]["revision"],
                       remaining_scope="Correct the finding", evidence=[".workflow/findings.txt"],
                       validation=dict(jsdom_path=str(modules), test_suites=[dict(directory="tests", pattern="test_widget.py")]))
        status, reply = self.call("POST", "/api/tasks/5/return-for-corrections", payload)
        self.assertEqual(status, 200, reply)
        request = reply["approval_request"]
        return request, self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=request["id"], action="task_execute", gate_id=request["gate_id"],
            binding=request["binding_token"], decision="approve"))[1]

    def test_the_old_commit_stands_the_new_work_gets_its_own_and_final_review_is_still_human(self):
        self.authorize()
        self.queued(5)
        self.assertEqual(self.run_writer(5), "awaiting_gate")
        self.chain(exited=(5, "5-w1"))
        first = self.rec(5)["checkpoints"][0]["sha"]
        graph = (self.workflow / "graphs/5.json").read_bytes()
        self.board()
        offered = [r for r in self.ticket(5)["approval_requests"] if r["action"] == "workflow_complete"]
        self.assertEqual([r["state"] for r in offered], ["pending"])
        commit_approval = self.ticket(5)["approvals"]["commit"]
        request, result = self.returned()
        self.assertEqual(result["kickoff"]["workflow_id"], "5-w2", result)
        self.assertEqual(graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(self.launched()[-1], (5, "5-w2"))
        self.assertEqual(self.ticket(5)["approvals"]["commit"], commit_approval)  # kept, and no cover for new work
        self.assertEqual(self.run_to_end(5, self.writer("pass", 5)), "awaiting_gate")
        self.assertEqual(self.rec(5)["checkpoints"][0]["sha"], first)
        self.assertEqual(self.git("rev-parse", "HEAD"), first)
        # The queue's authorization covers what the queue started. This workflow holds it for a human, with the reason.
        self.queued(7)
        launches = len(self.launches)
        self.chain(exited=(5, "5-w2"))
        self.assertEqual(self.git("rev-parse", "HEAD"), first)
        self.assertEqual(self.launched()[launches:], [])
        self.assertIn("handoff_held", self.outcomes(5) + self.outcomes(7))
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        # A human naming the task covers it: exactly the reviewed new work, on the same branch.
        self.authorize(tasks=[5])
        self.chain(exited=(5, "5-w2"))
        second = self.rec(5)["checkpoints"][-1]["sha"]
        self.assertEqual(len(self.rec(5)["checkpoints"]), 2)
        self.assertEqual(self.git("rev-parse", f"{second}^"), first)
        self.assertEqual(self.git("show", "--name-only", "--format=", second), "task-5.txt")
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("remote"), "")
        self.assertEqual(self.launched()[launches:], [(7, "7-w1")])
        # Nothing but the human's decision completes it.
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.board()
        offers = [r for r in self.ticket(5)["approval_requests"] if r["action"] == "workflow_complete" and r["state"] == "pending"]
        self.assertEqual(len(offers), 1)
        self.assertEqual(self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=offers[0]["id"], action="workflow_complete", gate_id=offers[0]["gate_id"],
            binding=offers[0]["binding_token"], decision="approve"))[0], 200)
        self.board()
        self.assertEqual(self.ticket(5)["status"], "DONE")


RETURN = textwrap.dedent("""
    import json, sys
    repo, payload_file, decide = sys.argv[1], sys.argv[2], sys.argv[3] == "decide"
    sys.path.insert(0, repo)
    from pathlib import Path
    from harmony import task_continuation as tc, task_execution as te
    runs = Path(repo) / ".direct-runs"
    board = te.store.Board(Path(repo) / ".workflow", Path(repo))
    te.runtime_package(board)
    config = te.load_config(Path(repo))
    payload = json.loads(Path(payload_file).read_text())
    if decide:  # what the repeats must then send; they only read it
        payload["expected_revision"] = board.read_ticket(5)["board"]["revision"]
        Path(payload_file).write_text(json.dumps(payload))
    scope = payload.pop("remaining_scope")
    outcome = tc.request(board, config, 5, scope=scope, **payload, actor="ui", now=te._now(), live=te.live_runs(runs),
                         kind=tc.RETURN_FOR_CORRECTIONS)
    if decide:
        request = outcome["approval_request"]
        board.decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                     binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="companion")
        outcome = te.after_decision(board, config, 5, approval_request_id=request["id"], decision="approve", actor="human",
                                    now=te._now(), live=te.live_runs(runs))
    if outcome.get("dispatch"):
        te.spawn_worker(board, 5, outcome["workflow_id"], runs_dir=runs)
    print(json.dumps({k: outcome.get(k) for k in ("outcome", "dispatch", "workflow_id", "replayed")}))
""")


class InRealProcesses(handoff.SelfHosted):
    # Only this module's own test: SelfHosted's run in test_queue_handoff.
    test_three_tasks_hand_over_in_real_processes_on_the_accepted_package = None
    test_a_companion_keeps_the_code_it_started_with_when_the_checkout_moves = None
    test_a_runner_started_in_the_checkout_moves_itself_to_the_frozen_copy_keeping_its_lock = None

    def invoke(self, payload_file, mode):
        return subprocess.run([sys.executable, "-B", "-c", RETURN, str(self.repo), str(payload_file), mode], cwd=self.repo,
                              env=self.environment(), capture_output=True, text=True, timeout=60)

    def wait_for(self, predicate, what):
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.2)
        self.fail(f"never: {what}\n{self.logs()}")

    def test_a_returned_workflow_runs_once_in_its_own_frozen_worker_under_concurrent_repeats(self):
        self.run_queue("started", 5)
        self.assert_handed_over(5)
        before = self.ledger(5)
        self.assertEqual(before["active"]["state"], "awaiting_gate")
        first_sha = before["branch"]["checkpoints"][0]["sha"]
        graph = (self.workflow / "graphs/5.json").read_bytes()
        (self.workflow / "findings.txt").write_text("the reviewed result needs this correction")
        modules = self.workflow / "modules"
        (modules / "jsdom").mkdir(parents=True)
        (modules / "jsdom/package.json").write_text("{}")
        payload_file = self.workflow / "return.json"
        payload_file.write_text(json.dumps(dict(
            request_id="return-000000001", remaining_scope="Correct the finding", evidence=[".workflow/findings.txt"],
            validation=dict(jsdom_path=str(modules), test_suites=[dict(directory="tests", pattern="test_widget.py")]))))
        decided = self.invoke(payload_file, "decide")
        self.assertEqual(decided.returncode, 0, decided.stderr)
        self.assertEqual(json.loads(decided.stdout)["workflow_id"], "5-w2", decided.stdout)
        # Repeats from separate processes, racing the running worker: none claims or launches anything again.
        repeats = [subprocess.Popen([sys.executable, "-B", "-c", RETURN, str(self.repo), str(payload_file), "repeat"],
                                    cwd=self.repo, env=self.environment(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True) for _ in range(4)]
        for process in repeats:
            out, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, err)
            self.assertTrue(json.loads(out)["replayed"], out)
        self.wait_for(lambda: (self.ledger(5).get("active") or {}).get("state") == "awaiting_gate"
                      and (self.ledger(5)["active"]["workflow_id"] == "5-w2"), "5-w2 reached the gate")
        self.wait_for(lambda: te._worker_gone(self.workflow, 5), "the worker exited")
        after = self.ledger(5)
        self.assertEqual(after["sequence"], 2)
        self.assertEqual([(r["workflow_id"], r["outcome"]) for r in after["history"]], [("5-w1", "superseded")])
        self.assertEqual(after["history"][0]["attempts"], before["active"]["attempts"])
        self.assertEqual([a["role"] for a in after["active"]["attempts"]], ["writer", "reviewer"])
        self.assertEqual(graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        argv = after["active"]["attempts"][0]["argv"]
        self.assertTrue(argv[argv.index("--settings") + 1].startswith(str(self.workflow / "runtime")), argv)
        # A provider started once per phase; the old checkpoint stands; the new work awaits a human, on its own branch.
        self.assertEqual(after["branch"]["checkpoints"][0]["sha"], first_sha)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), after["branch"]["name"])
        self.assertEqual(self.git("rev-parse", "HEAD"), first_sha)
        self.assertEqual(Path(self.repo / "task-5.txt").read_text().count("written"), 2)
        ticket = json.loads((self.workflow / "tickets/5.json").read_text())
        self.assertNotEqual(ticket["status"], "DONE")
        self.assertEqual(self.git("rev-parse", self.BASE), self.base)
        self.assertEqual(self.git("rev-parse", "main"), self.older)
        self.assertEqual(self.git("remote"), "")

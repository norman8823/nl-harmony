"""Per-task branches and unattended limits enabled together, as this project's harmony.json enables them.

Real git and a real validation suite in isolated temporary repositories, with production queue, worker, recorder,
graph and ledger code; only the providers are simulated. Nothing here touches this checkout, a remote or a model.
"""
import unittest
from unittest import mock

from test_task_branches import BranchFixture
from test_task_kickoff import Died, claude_events, codex_events, task_graph, te, todo_ticket, verdict

from harmony import task_evidence

VALIDATION = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}
BOTH_MODES = {"execution": {"version": 1, "correction_ceiling": 1, "branches": {"base": "main"},
                            "unattended": {"validation_retries": 2, "recovery_retries": 2},
                            "validation": VALIDATION}}
SUITE = """import pathlib
import unittest


class Widget(unittest.TestCase):
    def test_widget(self):
        for name in ("task-5.txt", "task-6.txt", "widget.txt"):
            path = pathlib.Path(name)
            if path.exists():
                self.assertNotIn("bad", path.read_text())
"""
# The suite reads every text file a task writes (task-<n>.txt, widget.txt) by name, so each task's change can affect
# it and change-based selection runs it (task_evidence.suite_surface). A pattern any file fits ("*.txt") would reach
# them only broadly (task_evidence.relevance), and the suite would not be selected.


class BothModes(BranchFixture):
    def setUp(self):
        super().setUp()
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_widget.py").write_text(SUITE)
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "suite")
        self.base = self.sha("main")
        self.configure(BOTH_MODES)
        self.suite_runs = []
        real = task_evidence.RUN_SUITE

        def counted(spec):
            self.suite_runs.append(self.head())
            return real(spec)
        for target, name, value in ((task_evidence, "RUN_SUITE", counted), (te, "RECOVERY_BACKOFF_S", 0)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def queued(self, *task_ids):
        for task_id in task_ids:
            self.write(todo_ticket(task_id))
            self.assertEqual(self.add(task_id)[1]["queued"], True)

    def run_writer_task(self, task_id):
        self.assertEqual(self.launches[-1][0], task_id)
        return self.run_to_end(task_id, self.writer(task_id=task_id))

    def checkpoint(self, task_id):
        self.approve_commit(task_id, self.ask(task_id, (f"task-{task_id}.txt",))["intent"]["request_id"])

    def release(self, task_id):
        return task_graph.node(self.graph(task_id), "release")["state"]

    def results(self):
        return {t["task_id"]: t for t in self.queue()["results"]["tasks"]}

    def assert_no_more_work(self, launches):
        for _ in range(3):
            self.assertEqual(self.chain()["dispatched"], [])
            self.queue()
        self.assertEqual(len(self.launches), launches)

    def test_a_sequential_queue_gets_branches_validation_checkpoints_and_results_and_stops_at_human_review(self):
        self.queued(5, 6)
        self.assertEqual(self.run_writer_task(5), "awaiting_gate")
        first = self.rec(5)["name"]
        self.assertEqual(self.rec(5)["base_sha"], self.base)
        self.assertEqual({head for _, head in self.heads}, {first})
        self.assertEqual(self.suite_runs, [first])  # the required check really ran, on the task's own branch
        self.assertEqual(self.results()[5]["validation"][0]["state"], "passed")
        self.assertEqual(self.results()[5]["status"], "ready_for_review")

        # Execution approval never covers the commit: without a checkpoint the queue holds, however often it is asked.
        status = self.git("status", "--porcelain")
        for _ in range(3):
            self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [])
        self.assertIn("Held before Task #6", self.queue()["message"])
        self.assertEqual((self.git("status", "--porcelain"), self.sha(first)), (status, self.base))
        self.assertEqual(len(self.launches), 1)

        self.checkpoint(5)
        self.assertEqual(self.git("status", "--porcelain"), status)  # a poll never commits
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.chain()["dispatched"], [])  # asked again while it runs: no second launch
        self.assertEqual(self.git("show", "--name-only", "--format=", first), "task-5.txt")
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..{first}"), "1")

        self.assertEqual(self.run_writer_task(6), "awaiting_gate")
        second = self.rec(6)["name"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.rec(6)["base_sha"], self.base)
        self.assertFalse((self.repo / "task-5.txt").exists())  # never carried across
        self.assertEqual(self.suite_runs, [first, second])
        self.checkpoint(6)
        self.assert_no_more_work(2)
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..{second}"), "1")

        # Nothing merged, nothing pushed, nothing called complete: the final decision stays with a human.
        self.assertEqual(self.sha("main"), self.base)
        self.assertEqual(self.git("remote"), "")
        results = self.queue()["results"]
        self.assertEqual({t["task_id"]: t["status"] for t in results["tasks"]},
                         {5: "ready_for_review", 6: "ready_for_review"})
        self.assertEqual(results["counts"]["completed"], 0)
        self.assertEqual(self.results()[5]["validation"][0]["state"], "stale")  # a pass only counts for its checkout
        for task_id in (5, 6):
            self.assertEqual(self.release(task_id), "pending")
            self.assertEqual(self.ledger(task_id)["active"]["state"], "awaiting_gate")
            self.assertNotEqual(self.ticket(task_id)["status"], "DONE")
        self.assertTrue(all("Final human review" in d["decision"] for d in results["decisions"]))

    def test_unrelated_work_blocks_the_first_switch_is_preserved_and_the_queue_resumes_once(self):
        status = self.dirty_everything()
        self.queued(5)
        self.assertEqual(self.launches, [])
        for _ in range(3):
            self.assertEqual(self.chain()["dispatched"], [])
        self.assertIn("Held before Task #5", self.queue()["message"])
        self.assertEqual((self.git("status", "--porcelain"), self.head()), (status, "main"))
        self.assertEqual((self.repo / "staged.txt").read_text(), "staged\n")
        self.assertEqual((self.repo / "README.md").read_text(), "unstaged\n")
        self.assertEqual((self.repo / "untracked.txt").read_text(), "untracked\n")
        self.assertEqual(self.git("stash", "list"), "")
        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(self.suite_runs, [])

        # The owner moves it aside themselves; the same queued task then starts, once.
        self.git("reset", "--quiet", "--hard")
        (self.repo / "untracked.txt").unlink()
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.assert_no_more_work(1)

    def test_unrelated_work_arriving_mid_queue_stays_out_of_the_checkpoint_and_holds_the_next_task(self):
        self.queued(5, 6)
        self.assertEqual(self.run_writer_task(5), "awaiting_gate")
        first = self.rec(5)["name"]
        self.dirty_everything()
        self.checkpoint(5)
        result = self.chain()
        self.assertEqual(result["dispatched"], [])
        self.assertIn("validation", result["message"])
        # Unrelated changes invalidate whole-checkout evidence. The explicit
        # Companion recheck preserves consent and refreshes applicable tests.
        status, result = self.call("POST", "/api/tasks/5/finalize", {
            "expected_revision": self.ticket(5)["board"]["revision"], "revalidate": True})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.git("show", "--name-only", "--format=", first), "task-5.txt", result)
        self.assertEqual(sorted(line.strip() for line in self.git("status", "--porcelain").splitlines()),
                         ["?? untracked.txt", "A  staged.txt", "M README.md"])
        self.assertEqual(self.head(), first)
        self.assertIn("uncommitted work", self.queue()["message"])
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.ledger(6)["active"], None)

    def test_a_real_defect_and_a_lost_worker_recover_on_the_one_branch_without_repeating_work(self):
        self.queued(5)
        roles = []

        def reply(n, spec):
            roles.append(spec["role"])
            if spec["role"] == "reviewer":
                return codex_events(verdict("pass")), 0
            (self.repo / "widget.txt").write_text("bad\n" if spec["role"] == "writer" else "good\n")
            return claude_events(), 0
        index = len(self.launches) - 1
        invoke, _ = self.genuine(reply)

        def dying(spec):
            if spec["role"] == "reviewer":
                raise Died()
            return invoke(spec)
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), 5, "5-w1", self.launches[index][2], runs_dir=self.runs, invoke=dying,
                          config=self.httpd.execution_config, lock=self.locks[index])
        self.locks[index].close()
        # The suite failed on the writer's work, so a correction ran with no reviewer spent on it.
        self.assertEqual(roles, ["writer", "correction"])
        name = self.rec(5)["name"]
        self.assertEqual(self.suite_runs, [name, name])

        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])  # the same workflow, on its next phase
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.ticket(5)["board"]["stage"], "In Progress")
        self.assertEqual(self.run_to_end(5, reply), "awaiting_gate")
        self.assertEqual(roles, ["writer", "correction", "reviewer"])
        self.assertEqual((self.head(), self.rec(5)["name"]), (name, name))
        self.assertEqual(self.rec(5)["workflows"], ["5-w1"])
        self.assertEqual(self.branches(), sorted(["main", name]))
        self.assertEqual(self.results()[5]["recovery"]["recovery_retries"], 1)
        self.assertEqual(self.release(5), "pending")
        self.assert_no_more_work(2)

    def test_enabling_both_during_a_running_workflow_stops_it_before_its_next_provider(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "validation": VALIDATION}})
        self.git("switch", "--quiet", "-c", "fix/current")
        (self.repo / "README.md").write_text("in progress\n")
        self.write(todo_ticket(5))
        self.assertEqual(self.start(5)[0], 202)
        status = self.git("status", "--porcelain")
        roles = []

        def reply(n, spec):
            roles.append(spec["role"])
            self.configure(BOTH_MODES)
            return claude_events(), 0
        self.assertEqual(self.run_to_end(5, reply), "stopped")
        self.assertEqual(roles, ["writer"])  # the reviewer never ran
        self.assertIn("does not cover the changed work", str(self.ledger(5)))
        self.assertEqual((self.head(), self.git("status", "--porcelain")), ("fix/current", status))
        self.assertEqual(self.branches(), ["fix/current", "main"])

        # While that work stays uncommitted, a new Start refuses too and claims nothing.
        self.write(todo_ticket(6))
        code, body = self.start(6, "start-000000000006")
        self.assertNotEqual(code, 202)
        self.assertIn("uncommitted work", str(body))
        self.assertEqual(self.ledger(6)["active"], None)


if __name__ == "__main__":
    unittest.main()

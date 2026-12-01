"""Deterministic real-flock contention; only isolated simulated tasks/processes.

The request process holds the real board lock before entering its ledger
section. The polling process reaches its real board-lock acquisition. Releasing
the request then completes both paths iff polling did not first hold the ledger.
Timeout cleanup terminates these test children only, never a workflow process.
"""
import json
import multiprocessing
import queue
import time
from pathlib import Path

from test_task_kickoff import WorkerFixture, default_reply, te
from harmony import task_continuation


def _actor(role, project, workflow, runs, held, attempted, release, results):
    board = te.store.Board(Path(workflow), Path(project))
    original = te.store._Lock.__enter__
    once = False

    def enter(lock):
        nonlocal once
        ours = lock.path == board.lock_path
        if ours and role == "poll":
            attempted.set()
        value = original(lock)
        if ours and role != "poll" and not once:
            once = True
            held.set()
            if not release.wait(10):
                raise RuntimeError("test coordinator did not release request")
        return value

    te.store._Lock.__enter__ = enter
    te.PROBE = lambda project_root, settings: []  # simulated environment probe; nothing on this machine is probed
    try:
        config = te.parse_config({"execution": {"version": 1, "correction_ceiling": 0, "validation": {
            "test_suites": [{"directory": "tests", "pattern": "test_fixture.py"}]}}})
        revision = board.read_ticket(5)["board"]["revision"]
        if role == "poll":
            result = te.reconcile(board, 5, Path(runs))
        elif role == "start":
            result = te.kickoff(board, config, 5, request_id="concurrent-start-0001",
                                expected_revision=revision, actor="test", now=te._now())
        else:
            result = task_continuation.request(board, config, 5, request_id="concurrent-offer-0001",
                expected_revision=revision, scope="Isolated concurrency regression", evidence=["fixture.txt"],
                validation={"jsdom_path": str(Path(project) / "node_modules"),
                            "test_suites": [{"directory": "tests", "pattern": "test_fixture.py"}]},
                actor="test", now=te._now())
        results.put({"role": role, "finished": True, "result": result})
    except te.store.StoreError as exc:
        # Start on a Blocked task is refused, but must release both locks.
        results.put({"role": role, "finished": True, "refused": exc.message})
    except BaseException as exc:
        results.put({"role": role, "finished": False, "error": repr(exc)})


def contend(project, workflow, runs, kind, timeout=3):
    ctx = multiprocessing.get_context("spawn")
    held, attempted, release = ctx.Event(), ctx.Event(), ctx.Event()
    results = ctx.Queue()
    arguments = (str(project), str(workflow), str(runs), held, attempted, release, results)
    request = ctx.Process(target=_actor, args=(kind, *arguments))
    poll = ctx.Process(target=_actor, args=("poll", *arguments))
    processes = [request, poll]
    report = {"request": kind, "board_lock": str(workflow / "tickets/.task-board.lock"),
              "ledger_lock": str(workflow / "executions/.5.lock"), "results": []}
    try:
        request.start()
        if not held.wait(10):
            raise RuntimeError("request did not reach its board lock")
        poll.start()
        if not attempted.wait(10):
            raise RuntimeError("poll did not reach its board-lock acquisition")
        # At this barrier the request owns board and poll has attempted board.
        # Query (never steal) the real ledger lock to make the wait graph explicit.
        with (workflow / "executions/.5.lock").open("a+") as handle:
            try:
                te.fcntl.flock(handle.fileno(), te.fcntl.LOCK_EX | te.fcntl.LOCK_NB)
                report["poll_holds_ledger_while_waiting_for_board"] = False
                te.fcntl.flock(handle.fileno(), te.fcntl.LOCK_UN)
            except BlockingIOError:
                report["poll_holds_ledger_while_waiting_for_board"] = True
        release.set()
        deadline = time.monotonic() + timeout
        for process in processes:
            process.join(max(0, deadline - time.monotonic()))
        report["timed_out"] = [p.name for p in processes if p.is_alive()]
        while True:
            try:
                report["results"].append(results.get(timeout=0.1))
            except queue.Empty:
                break
        return report
    finally:
        release.set()
        for process in processes:
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(5)
        results.close()


class LockOrder(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.drive(default_reply("fail"), ceiling=0)
        (self.repo / "fixture.txt").write_text("fixture findings")
        (self.repo / "node_modules/jsdom").mkdir(parents=True)
        (self.repo / "node_modules/jsdom/package.json").write_text("{}")

    def check_paths(self, kind):
        before = self.ledger()["history"]
        report = contend(self.repo, self.workflow, self.runs, kind)
        self.assertFalse(report["timed_out"], json.dumps(report, indent=2))
        self.assertFalse(report["poll_holds_ledger_while_waiting_for_board"], report)
        self.assertEqual(len(report["results"]), 2, report)
        self.assertTrue(all(r["finished"] for r in report["results"]), report)
        self.assertEqual(self.ledger()["history"], before)
        self.assertIsNone(self.ledger()["active"])

    def test_poll_and_start_finish_without_lock_inversion(self):
        self.check_paths("start")

    def test_poll_and_continuation_finish_without_lock_inversion(self):
        self.check_paths("continuation")

"""Detached worker for one claimed selected-task workflow (see task_execution.py).

Started only by task_execution.spawn_worker after a human Start or a queue
dispatch; it owns the claim only with the one-time dispatch token, and exits at
a gate, a terminal result, a stop before the next phase or recovery_required.
Only a claim whose approval covers `execution.unattended` retries, within those
limits. The worker inherits the task's worker lock (--lock-fd) and keeps it for
its whole life, so a free lock proves it has exited. The project's harmony.json
is read again before every provider start.

The worker runs in a forked child and its parent only supervises it: however the
child ended, including a kill, once the worker lock is free (a recorder that
outlived it holds that lock too) the parent asks the execution queue
(task_queue.py) once whether work may continue. The queue re-checks everything,
first delivers a reviewed served result its approval covers (task_evidence.py),
and dispatches at most one workflow.

The worker may switch the checkout to a branch holding other code, and the
supervisor outlives that. So all of this runs from one frozen copy of the package
(task_execution.runtime_package), re-executing into it if a dispatcher started
this file in the checkout, and the queue is imported before anything can switch.

With --deliver there is no worker: the Companion starts this detached when a
reviewed result is due for local delivery but no worker's exit will come (a human
Queue, Run next or Start held behind it), so the activation never runs inside the
Companion it may restart. It delivers and advances once, as a worker's exit does.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harmony import task_execution  # noqa: E402
from harmony import task_queue  # noqa: E402

NOT_OWNER_EXIT = 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow-dir", required=True, type=Path)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--board-root", type=Path, help="the Companion repository owning the shared task store")
    parser.add_argument("--runs-dir", required=True, type=Path)
    parser.add_argument("--task-id", type=int)
    parser.add_argument("--workflow-id")
    parser.add_argument("--token")
    parser.add_argument("--lock-fd", type=int, help="the task's worker lock, inherited from the dispatcher")
    parser.add_argument("--deliver", action="store_true",
                        help="no worker: deliver due reviewed results, then advance the queue (spawn_delivery)")
    args = parser.parse_args(argv)
    if not args.deliver and None in (args.task_id, args.workflow_id, args.token):
        parser.error("--task-id, --workflow-id and --token are required for a worker")
    board = task_execution.store.Board(args.workflow_dir, args.project_root, runs_dir=args.runs_dir,
                                       board_root=args.board_root)
    enter_frozen_package(board, args.workflow_id or "delivery", sys.argv[1:] if argv is None else argv)
    if args.deliver:
        advance_queue(board, args.runs_dir)
        return 0
    lock = os.fdopen(args.lock_fd, "a+") if args.lock_fd is not None else None
    sys.stdout.flush()
    child = os.fork()
    if child == 0:
        os._exit(work(board, args, lock))
    if lock is not None:
        lock.close()  # the child's copy keeps the lock held; the supervisor must not
    return supervise(board, args.runs_dir, args.task_id, args.workflow_id, child)


def enter_frozen_package(board, workflow_id: str, argv: list[str]) -> None:
    """Replaces this process with the frozen package's runner; the inherited lock stays held across the exec."""
    try:
        package = task_execution.runtime_package(board)
    except OSError as exc:  # what is imported stays one version; dispatching a successor reports this again
        print(f"workflow {workflow_id}: the package could not be frozen, staying on this copy: {exc}", flush=True)
        return
    if package != task_execution.PACKAGE:
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, str(package / Path(__file__).name), *argv])


def work(board, args, lock) -> int:
    """The worker itself; its exit status tells the supervisor what happened."""
    try:
        state = task_execution.run_worker(board, args.task_id, args.workflow_id, args.token, runs_dir=args.runs_dir,
                                          lock=lock)
        print(f"workflow {args.workflow_id}: {state}", flush=True)
        if state == "not_owner":
            return NOT_OWNER_EXIT
        return 0 if state in ("awaiting_gate", "completed") else 1
    except BaseException as exc:  # noqa: BLE001 - the claim's evidence settles it; the supervisor still advances
        print(f"workflow {args.workflow_id}: worker failed: {exc}", flush=True)
        return 1


def supervise(board, runs_dir: Path, task_id: int, workflow_id: str, child: int) -> int:
    _, status = os.waitpid(child, 0)
    code = os.waitstatus_to_exitcode(status)
    if code == NOT_OWNER_EXIT:
        return 1
    wait_for_release(board.workflow, task_id)
    if code < 0:
        print(f"workflow {workflow_id}: its worker was killed by signal {-code}", flush=True)
    advance_queue(board, runs_dir, exited=(task_id, workflow_id))
    return code if code >= 0 else 1


def wait_for_release(workflow_dir: Path, task_id: int) -> None:
    """Blocks until no worker or recorder of the task holds its lock; holds nothing afterwards."""
    import fcntl

    path = Path(workflow_dir) / "executions" / f".{int(task_id)}.worker.lock"
    with open(path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def advance_queue(board, runs_dir: Path, exited: tuple | None = None) -> None:
    """A worker's end is the one non-human event that advances the execution queue (task_queue.py).

    `exited` names the workflow that exited, so its failure pauses the queue even when the queue did not start it.
    Without a queue, a reviewed served result its approval covers is still delivered.
    """
    board = task_execution.store.Board(board.workflow, board.board_root, runs_dir=runs_dir)
    try:
        if exited:
            board.sync_completion(exited[0], now=task_execution._now())
        result = task_queue.advance(
            board, task_execution.load_config(board.project_root), live=task_execution.live_runs(runs_dir),
            actor="execution-queue", now=task_execution._now(), runs_dir=runs_dir, exited=exited,
            dispatch=lambda b, task_id, workflow_id: task_execution.spawn_worker(b, task_id, workflow_id,
                                                                                 runs_dir=runs_dir))
        print(f"execution queue: {result['message']}", flush=True)
    except Exception as exc:  # noqa: BLE001 - the queue keeps its state; Run next re-checks it
        print(f"execution queue not advanced: {exc}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())

"""Execution queue: run approved To Do tasks one after another, after the current workflow.

Start stays "run now". Queue is a separate explicit human action on a To Do
card: it records the task's place in this checkout's execution queue and, when
the task is not yet authorized, requests its execution approval (request only,
the same `task_execution.request_execution` preparation request). Being in To
Do never queues a task, and being queued never authorizes one: a queued task
becomes eligible to launch only once its own execution approval (or an
explicit grant) covers exactly its current definition and settings.

State: `<workflow>/execution-queue/queue.json`, written atomically under
`<workflow>/execution-queue/.queue.lock`. Lock order: queue -> board -> ledger
-> graph; nothing that holds the board or a ledger lock takes the queue lock,
and no subprocess starts while the queue lock is held.

    entries   the waiting tasks, in order (never the running one)
    current   the one queued workflow in flight: dispatching (the in-flight
              marker, durable before the claim) or dispatched (workflow id)
    parked    safely stopped tasks and their required human decisions
    paused    uncertain execution holding the checkout and its recovery decision
    history   the last outcomes, newest last
    seen      per task, the ended workflow ids the queue has already judged

Dispatch (`advance`) happens only on an explicit human action (Queue, Run
next, an Approve of a queued task's execution request, a Retry or Skip
decision) or when a workflow worker exits (task_execution_runner.py). Polls,
reloads and board reads never launch or settle anything; the one thing they
may write is `reconcile`.

Reconciliation drops queue state the task's own records have overtaken, by
canonical task id. A Done task leaves the waiting, parked, paused and current
places, unless its execution is live or uncertain. A parked attempt that a later
workflow replaced stops being outstanding, or takes that workflow's failure in
its single row. It runs on refresh, restart, completion and every advance, is
idempotent, and only edits queue.json: tickets, ledgers, graphs, approvals and
correction budgets stay as they are, so failed attempts remain in the execution
history. `view` applies the same step in memory, so a read that could not take
the lock still shows the reconciled queue.

At most one queued workflow runs at a time per checkout, and none starts while
other work occupies the checkout (`slot_problem`): any task's claimed workflow
that is pending, launching, active or recovery required, a workflow whose
worker still holds its lock, any live or uncertain recorder run (whoever
started it), or a an excluded experimental runner run. The check runs once before and again inside
`task_execution.kickoff`'s board and ledger locks, where every claim is made,
so a queued claim never overlaps another claim committed first.

Every dispatch goes through `kickoff` with a fresh request id, the card's
current revision and `request_approval=False`, so the scope, acceptance
criteria, effective models, authorization, environment readiness, blockers,
cancellation and the task graph are all re-checked at dispatch, and the
ledger's request memory makes a retried dispatch idempotent.

The queue advances after independent review or parks a safely stopped task
that needs human intervention. Parked tasks retain their reason and decision
in durable state and never retry themselves; use Inspect's existing task
approval/continuation flow. Unapproved waiting entries keep their order but do
not prevent a later independently authorized task from being checked. Every
candidate still passes the same kickoff guards. A dependency blocker refuses
that candidate; it never authorizes dependent work.

Uncertain execution pauses the whole checkout with an explanation. Worker
locks and live/uncertain recorder evidence are checked even when a workflow
already has a terminal ledger row. A safely stopped outside failure is parked
and acknowledged once; an uncertain outside workflow holds the queue. Old
failure pauses migrate to parking only on an explicit advance with safe
process evidence. Polls and reloads remain non-launching.

Restart and recovery: the state survives restarts. A `dispatching` marker
found later is resolved from the ledger's memory of its request id (the claim
was made: continue judging it; it was not: the task returns to the head). A
claim that was never dispatched is re-dispatched by replaying its own request,
which `begin_dispatch` turns into at most one worker. Nothing is launched by a
restart itself.

Removing or reordering waiting tasks never touches their tickets. an excluded experimental runner
keeps its own queue and schedule; only its run lock is read here.

With `execution.branches` set (task_branches.py), an advance first checks the
checkout outside the queue lock and makes the previous task's already authorized
checkpoint. A checkout that is not safe to leave holds the queue with the next
action; the waiting order and every ticket stay as they were.

`checkpoint_authorizations` holds a human's standing authorization for those
checkpoints, so a task that passed independent review hands over at its worker's
exit with no per-task commit click, wrap or Run next. One covers workflows the
queue dispatches after it was recorded, or the tasks it names; never an earlier
workflow by itself. It permits only commits of reviewed changes on the task's own
branch (never a push, merge or deployment) and leaves execution approval, release
and final review as they are. Each commit is an ordinary `commit` approval whose
decision names the authorization. Revoking stops further commits only.

With `execution.unattended` set, a queued workflow whose worker was lost after
its evidence settled it is resumed by the next advance, within the limit its
approval covers (`task_execution.resume_interrupted`). The worker's supervisor
makes that advance even when the worker itself was killed (task_execution_runner.py).
Past the limit, or when a resume's checks fail, the task parks with the reason.
`results` is the read-only account of the session: which tasks finished, what
validated and reviewed, and which decisions are actually needed, derived from
the tickets, ledgers and graphs the work already wrote.

A parked task carries its stopped-run account (task_outcome.py), so its one summary in the panel says what happened,
what remains and what to decide. An authorized continuation that starts takes the task off the parked list; if it
fails, the task parks again. `notices` lists the terminal outcomes and required decisions a connected Codex session
should hear about once; `claim_notices` records that it did, in `execution-queue/notices.json`.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import functools
import json
import os
import secrets
import tempfile
from pathlib import Path

from harmony import task_branches
from harmony import task_evidence
from harmony import task_execution as te
from harmony import task_outcome
from harmony import project_settings

store = te.store

KIND = "execution-queue/v1"
MAX_ENTRIES = 50
MAX_HISTORY = 400  # a long session of MAX_ENTRIES tasks, each with its few outcome rows
NOTICES_KIND = "queue-notices/v1"
MAX_NOTICE_RECORDS = 500
DECISIONS = ("retry", "skip")
OUTSIDE_DECISIONS = ("continue",)  # a pause on a workflow the queue did not start
SERIAL_DECISIONS = ("continue", "skip", "stop")
# Ledger states that occupy the checkout whatever their worker lock says.
BUSY_STATES = ("dispatch_pending", "launching", "active", "recovery_required")
RUNNING_STATES = ("dispatch_pending", "launching", "active")
FAILED_OUTCOMES = ("failed", "review_failed", "launch_failed")
PROVIDER_NAMES = {"claude": "Claude Code", "codex": "Codex"}


class QueueError(store.StoreError):
    pass


class StaleQueue(QueueError):
    def __init__(self, expected: object, actual: int):
        super().__init__(f"the execution queue changed (revision {actual}, expected {expected}); reload and retry",
                         code=409)
        self.actual = actual


# --------------------------------------------------------------------------
# durable state
# --------------------------------------------------------------------------


class QueueStore:
    def __init__(self, workflow_dir: Path):
        self.dir = Path(workflow_dir) / "execution-queue"
        self.path = self.dir / "queue.json"

    @contextlib.contextmanager
    def locked(self, *, blocking: bool = True):
        """Hold the queue lock; yields whether it is held (False only when `blocking` is off and another holds it)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".queue.lock", "a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def load(self) -> dict:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"kind": KIND, "revision": 0, "sequence": 0, "entries": [], "current": None, "paused": None,
                    "history": [], "parked": []}
        except (OSError, ValueError) as exc:
            raise QueueError(f"the execution queue is unreadable ({exc}); it is not overwritten", code=409) from None
        if not (isinstance(doc, dict) and doc.get("kind") == KIND and isinstance(doc.get("entries"), list)
                and isinstance(doc.get("history"), list)
                and doc.get("serial_run") in (None, "staged", "running")
                and isinstance(doc.get("parked", []), list)
                and isinstance(doc.get("disabled_providers", []), list)
                and all(isinstance(p, str) and p in PROVIDER_NAMES for p in doc.get("disabled_providers", []))
                and isinstance(doc.get("checkpoint_authorizations", []), list)
                and all(isinstance(g, dict) and isinstance(g.get("id"), str)
                        for g in doc.get("checkpoint_authorizations", []))
                and all(isinstance(e, dict) and isinstance(e.get("task_id"), int) for e in doc.get("parked", []))
                and all(isinstance(e, dict) and isinstance(e.get("task_id"), int) for e in doc["entries"])
                and (doc.get("current") is None or isinstance(doc["current"], dict))
                and (doc.get("paused") is None or isinstance(doc["paused"], dict))
                and (doc.get("orchestration_stop") is None or (isinstance(doc["orchestration_stop"], dict)
                     and isinstance(doc["orchestration_stop"].get("at"), str)
                     and isinstance(doc["orchestration_stop"].get("by"), str)
                     and isinstance(doc.get("operator_pause"), dict)))
                and (doc.get("seen") is None or (isinstance(doc["seen"], dict) and all(
                    isinstance(v, list) for v in doc["seen"].values())))):
            raise QueueError("the execution queue has an unsupported shape; it is not overwritten", code=409)
        _restore_serial_head(doc)
        return doc

    def write(self, doc: dict) -> None:
        doc["revision"] = int(doc.get("revision", 0)) + 1
        self.dir.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(self.dir), prefix=".queue.",
                                             suffix=".tmp", delete=False)
        try:
            with handle:
                handle.write(json.dumps(doc, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(handle.name, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(handle.name)
            raise
        store._fsync_directory(self.dir)


def _check_revision(doc: dict, expected: object) -> None:
    if not isinstance(expected, int) or isinstance(expected, bool):
        raise QueueError("expected_revision (the queue revision shown) is required")
    if doc["revision"] != expected:
        raise StaleQueue(expected, doc["revision"])


def managed_provider_problem(doc: dict) -> str | None:
    disabled = doc.get("disabled_providers", [])
    if all(provider in disabled for provider in PROVIDER_NAMES):
        return "Managed Start needs at least one provider. Select Claude Code or Codex in Settings."
    return None


def provider_wait_message(provider: str) -> str:
    return f"Waiting for {PROVIDER_NAMES[provider]} to be enabled in Settings."


def set_provider_enabled(board, *, provider, enabled, expected_revision) -> dict:
    if not isinstance(provider, str) or provider not in PROVIDER_NAMES or type(enabled) is not bool:
        raise QueueError("Choose Claude Code or Codex and specify whether it is enabled.")
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        disabled = set(doc.get("disabled_providers", []))
        if (provider not in disabled) != enabled:
            if enabled:
                disabled.discard(provider)
            else:
                disabled.add(provider)
            doc["disabled_providers"] = sorted(disabled)
            qstore.write(doc)
    return {"message": f"{PROVIDER_NAMES[provider]} {'enabled' if enabled else 'disabled'} for this project."}


def _queued_ids(doc: dict) -> list[int]:
    ids = [e["task_id"] for e in doc["entries"] + doc.get("parked", [])]
    if doc.get("current"):
        ids.append(doc["current"]["task_id"])
    return ids


def _log(doc: dict, task_id: int, outcome: str, reason: str | None, now: str, workflow_id: str | None = None) -> None:
    doc["history"] = (doc["history"] + [{"task_id": task_id, "workflow_id": workflow_id, "outcome": outcome,
                                         "reason": reason, "at": now}])[-MAX_HISTORY:]


# --------------------------------------------------------------------------
# what occupies the checkout
# --------------------------------------------------------------------------




def slot_problem(board, live, *, probe_workers: bool, exclude: int | None = None,
                 delivering: bool = False) -> str | None:
    """Why no queued workflow may be claimed now, or None. Reads only.

    `probe_workers` also tries the worker lock of every workflow resting at a
    gate or stopped (a worker that has not exited yet still holds it). It is
    used only under the board lock, where no claim can change concurrently.
    `exclude` leaves out the task asking (a worker checking for other writers).
    A local delivery in progress holds the checkout too, except for the
    delivery itself (`delivering`).
    """
    if not delivering:
        held = te.delivery_problem(board.workflow)
        if held:
            return held
    ledgers = sorted(Path(board.workflow, "executions").glob("*.json"))
    for path in ledgers:
        if not path.stem.isdigit():
            continue
        task_id = int(path.stem)
        if task_id == exclude:
            continue
        try:
            active = te.Ledger(board.workflow, task_id).load().get("active")
        except te.ExecutionError as exc:
            return f"Task #{task_id}'s execution ledger cannot be read ({exc.message})"
        if probe_workers and not te._worker_gone(board.workflow, task_id):
            return f"Task #{task_id}'s workflow has not released its worker yet"
        if active is None:
            continue
        if not isinstance(active, dict):
            return f"Task #{task_id}'s execution ledger has an unsupported active workflow"
        state = active.get("state")
        if state in BUSY_STATES:
            return f"Task #{task_id} has workflow {active.get('workflow_id')} {te.LABELS.get(state, state)}"
    seen = sorted({str(run.get("task_id")) for run in live or ()} - {str(exclude)})
    for task_id in seen:
        activity = te.task_activity(live, task_id)
        if activity:
            shown = activity[0]
            return f"the recorder shows Task #{task_id}'s run {shown['run_id']} {shown['state']}"
    return None


# --------------------------------------------------------------------------
# judging the queued workflow in flight
# --------------------------------------------------------------------------


def _judge(board, current: dict, live) -> tuple[str, str | None]:
    """(verdict, reason) for the queue's current entry; reads only.

    verdicts: running (wait), redispatch (a claim never dispatched), not_claimed
    (the dispatch marker never became a claim), refused (its dispatch was refused), recoverable (settled from
    evidence after its worker was lost, within its limit), succeeded, failed, uncertain.
    """
    task_id = current["task_id"]
    try:
        ledger = te.Ledger(board.workflow, task_id).load()
    except te.ExecutionError as exc:
        return "uncertain", f"its execution ledger cannot be read ({exc.message})"
    workflow_id = current.get("workflow_id")
    if workflow_id is None:
        known = (ledger.get("requests") or {}).get(current.get("request_id"))
        if known is None:
            return "not_claimed", None
        outcome = known.get("outcome") or {}
        intent = ledger.get("pending_intent") or {}
        if ((current.get("continuation") or intent.get("fresh")) and outcome.get("outcome") == "awaiting_approval"
                and intent.get("request_id") == current.get("request_id")):
            # Selection was persisted before activation. Re-admission below
            # rechecks the exact consent and current task state.
            return "not_claimed", None
        if outcome.get("outcome") != "dispatched":
            return "refused", outcome.get("message") or "the dispatch was refused"
        workflow_id = outcome.get("workflow_id")
        if not isinstance(workflow_id, str) or not workflow_id:
            return "uncertain", "the dispatch record does not name a workflow"
        current["workflow_id"] = workflow_id
        current["state"] = "dispatched"
    execution = te.execution_view(board.workflow, board.runs_dir, task_id, live=live, board=board,
                                  workflow_id=workflow_id, ledger=ledger)
    if not execution:
        return "uncertain", f"workflow {workflow_id} is not in the task's execution ledger"
    state, reason = execution.get('record_state'), execution.get('reason')
    worker = execution.get('worker')
    if execution['state'] == 'running':
        return "running", None
    if worker == 'held':
        return "running", reason if execution['state'] == 'waiting_provider' else f"Workflow {workflow_id} has not released its worker yet"
    if execution.get('ledger_problem') or worker == 'unknown' or execution['state'] == 'uncertain':
        return "uncertain", reason or f"workflow {workflow_id}'s worker ownership is uncertain"
    if execution['state'] == 'dispatch_held':
        return 'held', reason
    if state in ('launching', 'active'):
        return "uncertain", reason or f"workflow {workflow_id} recorded a launch but its worker is gone"
    if execution.get('continue_action') == 'dispatch':
        return "redispatch", reason
    if state in ('awaiting_gate', 'completed'):
        return "succeeded", reason or te.LABELS.get(state)
    if state == 'recovery_required':
        return "uncertain", reason or te.LABELS[state]
    if state == 'stopped' and execution.get('continue_action') in ('resume', 'investigate'):
        return "recoverable", reason
    return "failed", f"workflow {workflow_id} {execution['label']}: {reason or 'no reason'}"


def _pause(doc: dict, task_id: int, kind: str, reason: str, now: str, *, workflow_id: str | None = None,
           problems: list | None = None, decisions: tuple = DECISIONS) -> None:
    doc["paused"] = {"task_id": task_id, "kind": kind, "reason": reason, "problems": list(problems or [reason]),
                     "workflow_id": workflow_id, "at": now, "decisions": list(decisions)}
    _log(doc, task_id, "paused_" + kind, reason, now, workflow_id)


def _serial_parked(doc: dict) -> list[dict]:
    if not doc.get("serial_run"):
        return []
    # Older Continue dropped the pause but left the parked head and its
    # serial-failure receipt. Reuse their order, within this queue session.
    started = doc.get("session_started_at") or ""
    failures = {(row.get("task_id"), row.get("workflow_id"), row.get("at")) for row in doc["history"]
                if isinstance(row, dict) and row.get("outcome") == "paused_serial_failure"
                and (row.get("at") or "") >= started}
    return [entry for entry in doc.get("parked", [])
            if entry.get("serial_head") or (entry["task_id"], entry.get("workflow_id"), entry.get("at")) in failures]


def _restore_serial_head(doc: dict) -> None:
    paused = doc.get("paused") or {}
    blocked = _serial_parked(doc)
    if doc.get("current") or not blocked or paused.get("kind") not in (None, "serial_failure"):
        return
    first = blocked[0]
    if (paused.get("task_id"), paused.get("workflow_id")) != (first["task_id"], first.get("workflow_id")):
        doc["paused"] = {**{key: first.get(key) for key in ("task_id", "workflow_id", "reason", "at")},
                         "kind": "serial_failure", "problems": [first["reason"]]}
    doc["paused"]["decisions"] = list(SERIAL_DECISIONS if doc["serial_run"] == "running" else SERIAL_DECISIONS[:2])


def _park(board, doc: dict, task_id: int, kind: str, reason: str, now: str,
          *, workflow_id: str | None = None, queued: bool = False) -> None:
    """Park once; this never resumes work, grants approval or changes a graph."""
    parked = doc.setdefault("parked", [])
    if any(e["task_id"] == task_id for e in parked):
        return
    if _is_done(board, task_id):  # nothing is left to decide; a failed attempt stays in the task's own history
        doc["entries"] = [e for e in doc["entries"] if e["task_id"] != task_id]
        return
    queued = queued or any(e["task_id"] == task_id for e in doc["entries"])
    active = te.Ledger(board.workflow, task_id).load().get("active") or {}
    queued = queued or bool(active.get("project_pause"))
    action = (f"Inspect Task #{task_id}'s retained queue outcome. If work remains, resolve the blocker and explicitly "
              "authorize the required task continuation before requeueing. The queue will not retry this task "
              "automatically. Remove clears only this queue entry.")
    if queued:
        action = (f"Inspect Task #{task_id}'s retained reason. Resolve the named requirement. Run next rechecks "
                  "recoverable holds under existing consent and limits. When scope, permissions or exhausted limits "
                  "must change, explicitly authorize the required task continuation before requeueing. "
                  "Remove clears only this queue entry.")
    if kind == "repository_paused":
        action = "Choose Managed and Resume for this repository in Settings. The same approved workflow and its evidence are retained."
    serial_head = queued and doc.get("serial_run") == "running"
    parked.append({"task_id": task_id, "kind": kind, "reason": reason, "next_action": action,
                   "queued_operation": queued,
                   "workflow_id": workflow_id, "at": now})
    doc["entries"] = [e for e in doc["entries"] if e["task_id"] != task_id]
    _log(doc, task_id, "parked_" + kind, reason, now, workflow_id)
    if serial_head:
        parked[-1]["serial_head"] = True
        if not doc.get("paused"):
            _pause(doc, task_id, "serial_failure", reason, now, workflow_id=workflow_id, decisions=SERIAL_DECISIONS)
    # Evidence-backed board projection only; preserve unrelated holds, reasons,
    # approvals and all failed reviews. A stale edit never overwrites a human.
    try:
        ticket = board.read_ticket(task_id)
        metadata = store._normalise_board(ticket.get("board"), ticket)
        if ticket.get("status") not in ("DONE", "CANCELLED") and metadata["stage"] != "Blocked":
            blocker = store._dict(ticket.get("blocker"))
            existing_gate = metadata.get("gate") not in (None, "", "unknown")
            existing_action = metadata.get("next_action")
            preserve_action = (store._has_blocker(ticket.get("blocker")) or existing_gate) and existing_action not in (
                None, "", "unknown")
            board.update(task_id, {"stage": "Blocked",
                                  "gate": store._blocker_gate(ticket.get("blocker")) or (
                                      metadata["gate"] if existing_gate else reason),
                                  "next_action": blocker.get("human_action") or (
                                      existing_action if preserve_action else action[:1500])},
                         expected_revision=metadata["revision"], actor="execution-queue", now=now)
    except store.StoreError:
        pass  # durable queue reason remains visible; do not overwrite a newer board edit


def _ended_workflows(board) -> list[tuple[int, str, str | None]]:
    """(task_id, workflow_id, request_id) of every workflow that has ended or rests at a guarded end. Reads only;
    an unreadable ledger is skipped here because slot_problem already holds the checkout for it."""
    ended = []
    for path in sorted(Path(board.workflow, "executions").glob("*.json")):
        if not path.stem.isdigit():
            continue
        try:
            ledger = te.Ledger(board.workflow, int(path.stem)).load()
        except te.ExecutionError:
            continue
        rows = [r for r in ledger.get("history") or [] if isinstance(r, dict)]
        active = ledger.get("active")
        if isinstance(active, dict) and active.get("state") in te.GUARDED_ENDS:
            rows.append(active)
        ended += [(int(path.stem), r["workflow_id"], r.get("request_id")) for r in rows
                  if isinstance(r.get("workflow_id"), str)]
    return ended


def park_project_pause(board, task_id: int, workflow_id: str, reason: str, now: str) -> None:
    """Retain an explicitly started operation while its repository is paused, including Starts outside the queue."""
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _park(board, doc, task_id, "repository_paused", reason, now, workflow_id=workflow_id, queued=True)
        qstore.write(doc)


def _acknowledge(doc: dict, task_id: int, workflow_id: str | None) -> None:
    if workflow_id:
        seen = doc.setdefault("seen", {}).setdefault(str(task_id), [])
        if workflow_id not in seen:
            seen.append(workflow_id)


def _baseline(board, doc: dict, *, fresh: bool = False) -> None:
    """Workflows that ended while the queue held nothing are not its concern (no queued task could have started
    after them); every later one is judged once. `fresh` re-takes the baseline when the queue is idle."""
    if fresh or not isinstance(doc.get("seen"), dict):
        doc["seen"] = {}
        for task_id, workflow_id, _ in _ended_workflows(board):
            _acknowledge(doc, task_id, workflow_id)


def _unseen_outside(board, doc: dict, live) -> list[tuple[int, str, str, str | None]]:
    """(task_id, workflow_id, verdict, reason) of ended workflows the queue has not judged yet, its own current
    workflow excepted. Reads only.

    This records outside outcomes and holds uncertain execution without relying on
    that worker's exit callback (which a crash, a kill or an error can miss):
    every advance, and the admission check inside kickoff's locks, scan the
    ledgers themselves.
    """
    seen = doc.get("seen")
    if not isinstance(seen, dict):
        return []
    current = doc.get("current") or {}
    paused = doc.get("paused") or {}
    found = []
    for task_id, workflow_id, request_id in _ended_workflows(board):
        if workflow_id in (seen.get(str(task_id)) or ()):
            continue
        if paused.get("task_id") == task_id and paused.get("workflow_id") == workflow_id:
            continue  # retain the already recorded reason and decision while migrating an old pause
        if current.get("task_id") == task_id and (workflow_id == current.get("workflow_id")
                                                  or request_id == current.get("request_id")):
            continue  # the queue's own workflow: judged as current
        verdict, reason = _judge(board, {"task_id": task_id, "workflow_id": workflow_id, "request_id": None}, live)
        found.append((task_id, workflow_id, verdict, reason))
    return found


def _outside_problem(board, doc: dict, live) -> str | None:
    for task_id, workflow_id, verdict, reason in _unseen_outside(board, doc, live):
        if verdict == "uncertain":
            return f"Task #{task_id}'s workflow {workflow_id}, started outside the queue, {verdict}: {reason}"
    return None


def _settle_outside(board, doc: dict, live, now: str) -> None:
    """Park safe outside failures; hold uncertain outcomes without relying on callbacks."""
    holds_work = bool(doc["entries"] or doc.get("current"))
    resumed = doc.get("resumed") if isinstance(doc.get("resumed"), dict) else {}
    for task_id, workflow_id, verdict, reason in _unseen_outside(board, doc, live):
        if verdict == "running":
            continue
        _acknowledge(doc, task_id, workflow_id)
        own = resumed.get(str(task_id)) == workflow_id
        if own:  # a continuation of a parked task: its failure comes back to the queue even with nothing waiting
            del resumed[str(task_id)]
        if verdict not in ("failed", "uncertain", "recoverable") or not (holds_work or own):
            continue
        reason = (f"Task #{task_id}'s workflow {workflow_id}" + (" (an authorized continuation)" if own else
                                                                 ", started outside the queue,")
                  + f" {verdict}: {reason}")
        if verdict in ("failed", "recoverable"):
            _park(board, doc, task_id, "outside_failed", reason, now, workflow_id=workflow_id)
        elif doc.get("paused"):
            _log(doc, task_id, "outside_uncertain", reason, now, workflow_id)
        else:
            _pause(doc, task_id, "outside_uncertain", reason, now, workflow_id=workflow_id,
                   decisions=OUTSIDE_DECISIONS)


# --------------------------------------------------------------------------
# reconciling queue state with the task's own records
# --------------------------------------------------------------------------


def _is_done(board, task_id: int) -> bool:
    """The canonical ticket status, after the store's own completion sync. An unreadable task is not Done."""
    try:
        return board.card(task_id).get("status") == "DONE"
    except store.StoreError:
        return False


def _execution_settled(board, task_id: int, live) -> bool:
    """Whether nothing of this task is live or uncertain: no recorder activity, busy claim or held worker lock."""
    if te.task_activity(live, task_id):
        return False
    try:
        active = te.Ledger(board.workflow, task_id).load().get("active")
    except store.StoreError:
        return False
    if active is not None and not (isinstance(active, dict) and active.get("state") not in BUSY_STATES):
        return False
    return te._worker_gone(board.workflow, task_id)


def _replaced_by(board, entry: dict) -> dict | None:
    """The later workflow that replaced the attempt a parked entry stopped on, or None."""
    try:
        ledger = te.Ledger(board.workflow, entry["task_id"]).load()
    except store.StoreError:
        return None
    rows = [r for r in ledger.get("history") or [] if isinstance(r, dict)]
    if isinstance(ledger.get("active"), dict):
        rows.append(ledger["active"])
    if not rows:
        return None
    latest, stopped = rows[-1], entry.get("workflow_id")
    if stopped is None:  # refused before it started: only a workflow claimed after the refusal replaces it
        return latest if str(latest.get("claimed_at") or "") > str(entry.get("at") or "") else None
    known = [r.get("workflow_id") for r in rows]
    return latest if stopped in known and latest.get("workflow_id") != stopped else None


def _reconcile_settled(board, doc: dict, live, now: str) -> None:
    """Drop what the task's records have overtaken, in `doc` only. Idempotent; launches and grants nothing."""
    done = functools.cache(lambda task_id: _is_done(board, task_id))
    settled = functools.cache(lambda task_id: _execution_settled(board, task_id, live))

    def finished(task_id: int) -> bool:
        return done(task_id) and settled(task_id)

    def acknowledge(task_id: int, workflow_id: str | None) -> None:
        if isinstance(doc.get("seen"), dict):  # a missing baseline is still taken by the next advance
            _acknowledge(doc, task_id, workflow_id)

    cleared: dict[int, str | None] = {}
    current = doc.get("current")
    if current and finished(current["task_id"]):
        verdict, _ = _judge(board, copy.deepcopy(current), live)
        if verdict in ("succeeded", "failed", "refused", "not_claimed", "recoverable"):
            cleared[current["task_id"]] = current.get("workflow_id")
            acknowledge(current["task_id"], current.get("workflow_id"))
            doc["current"] = current = None
    paused = doc.get("paused")
    if paused and finished(paused["task_id"]):
        verdict, _ = _judge(board, {"task_id": paused["task_id"], "workflow_id": paused.get("workflow_id"),
                                    "request_id": None}, live)
        if verdict not in ("running", "uncertain", "redispatch"):
            cleared[paused["task_id"]] = paused.get("workflow_id")
            acknowledge(paused["task_id"], paused.get("workflow_id"))
            doc["paused"] = None

    # One row per task: a parked task or the one in flight is not also waiting, and the one in flight is not parked.
    in_flight = current["task_id"] if current else None
    parked = []
    for task_id, entry in {e["task_id"]: e for e in doc.get("parked", []) if e["task_id"] != in_flight}.items():
        if finished(task_id):
            cleared[task_id] = entry.get("workflow_id")
            continue
        replaced = None if done(task_id) else _replaced_by(board, entry)
        if replaced is None:
            parked.append(entry)
        elif replaced.get("outcome") in FAILED_OUTCOMES:
            workflow_id = replaced.get("workflow_id")
            reason = (f"workflow {workflow_id} {te.LABELS.get(replaced['outcome'], replaced['outcome'])}: "
                      f"{replaced.get('reason') or 'no reason'}")
            parked.append({**entry, "workflow_id": workflow_id, "reason": reason, "at": now})
            _log(doc, task_id, "parked_superseded", reason, now, workflow_id)
        else:
            _log(doc, task_id, "superseded", f"workflow {replaced.get('workflow_id')} replaced the parked attempt; "
                 "that attempt stays in the task's execution history", now, entry.get("workflow_id"))
    if parked != doc.get("parked", []):
        doc["parked"] = parked

    held = {e["task_id"] for e in parked} | ({in_flight} if in_flight is not None else set())
    waiting: dict[int, dict] = {}
    for entry in doc["entries"]:
        if finished(entry["task_id"]):
            cleared.setdefault(entry["task_id"], None)
        elif entry["task_id"] not in held:
            waiting.setdefault(entry["task_id"], entry)
    if list(waiting.values()) != doc["entries"]:
        doc["entries"] = list(waiting.values())

    for task_id, workflow_id in cleared.items():
        _log(doc, task_id, "done_reconciled", "the task is Done; its stale queue state was cleared and its execution "
             "history is unchanged", now, workflow_id)


def reconcile(board, live=(), now: str | None = None) -> bool:
    """Persist `_reconcile_settled`; True when it wrote. Unchanged state is not rewritten.

    Safe on a poll: it never waits for the lock, because its holder is a queue action that reconciles for itself and
    a later read retries. Call without holding the board or a ledger lock (lock order queue -> board -> ledger).
    """
    qstore = QueueStore(board.workflow)
    if not qstore.path.exists():
        return False
    with qstore.locked(blocking=False) as held:
        if not held:
            return False
        doc = qstore.load()
        before = json.dumps(doc, sort_keys=True)
        _reconcile_settled(board, doc, live, now or te._now())
        if json.dumps(doc, sort_keys=True) == before:
            return False
        qstore.write(doc)
    return True


# --------------------------------------------------------------------------
# advancing (explicit human actions and worker exits only)
# --------------------------------------------------------------------------


def approved_continuation(board, config, task_id):
    """An exact approved pending operation, not a parked outcome or new consent."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    from . import task_continuation as tc
    ticket = board.read_ticket(task_id)
    ledger = te.Ledger(board.workflow, task_id).load()
    intent = ledger.get("pending_intent") or {}
    if not intent.get("continuation"):
        return None
    proposed = tc._execution_ticket(ticket, intent["continuation"])
    settings, problems = te.effective_settings(config, proposed)
    auth = te.authorization(ticket, store._normalise_board(ticket.get("board"), ticket)["revision"],
                            te.execution_digest(proposed, settings), ledger)
    if problems or auth[:2] != ("authorized_approval", intent.get("approval_request_id")):
        return None
    if not intent.get("activation"):
        tc._eligible(board, task_id, ticket, ledger, board.graph(task_id)[0], intent["continuation"])
    return intent


def _authorized(board, config: dict, task_id: int) -> tuple[bool, str]:
    """Whether the task's own execution authorization covers its current definition and settings. Reads only."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    ticket = board.read_ticket(task_id)
    settings, _ = te.effective_settings(config, ticket)
    revision = store._normalise_board(ticket.get("board"), ticket)["revision"]
    ledger = te.Ledger(board.workflow, task_id).load()
    if approved_continuation(board, config, task_id):
        return True, "the exact approved continuation is waiting for admission"
    auth = te.reopened_authorization(te.authorization(ticket, revision, te.execution_digest(ticket, settings), ledger),
                                     ticket, te._load_graph(board, task_id)[0], board.graph_raw(task_id), ledger)
    active = ledger.get("active")
    if isinstance(active, dict) and active.get("state") == "stopped":
        problems = te._consent_problems(ticket, active)
        if te.execution_digest(ticket, settings) != active.get("execution_sha"):
            problems.append("the stopped workflow's definition or execution settings changed")
        if te.held_decision(board, task_id, active):
            problems.append("the stopped workflow needs its recorded scope or permission decision")
        if problems:
            return False, "; ".join(problems)
        return True, "the stopped workflow's exact consent still holds"
    previous = te.continuity_claim(ledger)
    decision = te.held_decision(board, task_id, previous)
    if decision and not te.resolves_decision(ticket, te.decision_binding(previous["workflow_id"], decision), auth):
        return False, "the saved operation still needs its specific scope or permission decision"
    from . import task_transition
    if auth[0].startswith("authorized"):
        if problem := task_transition.scoped_authority_problem(board, task_id, settings, auth):
            return False, problem
    return auth[0].startswith("authorized"), auth[2]


def _project_hold(board, task_id: int, *, serial_run: bool) -> str | None:
    """Serial runs can use each task's existing pause exception. They never resume the repository."""
    from . import task_transition

    problem = project_settings.managed_problem(board, task_id)
    if problem and serial_run and task_transition.preparation_problem(board, task_id) is None:
        scope = board.read_ticket(task_id).get("execution_scoped_run")
        if task_transition.scoped_allowed(board, task_id, {"scoped_execution": scope}):
            return None
        if scope:
            return f"Task #{task_id}'s task-only approval no longer matches the repository pause. Review a fresh offer."
    return problem


def _recover_parked(board, config, doc, live, now, probe, runs_dir):
    """An explicit advance re-admits an already queued operation whose recoverable hold cleared.

    Polls never call this. No consent, retry or budget is created; kickoff and
    the worker recheck admission. Exhaustion/diagnosis/decisions stay parked.
    """
    for entry in list(doc.get("parked") or []):
        try:
            _recover_parked_entry(board, config, doc, live, now, probe, runs_dir, entry)
        except (store.StoreError, OSError, ValueError, TypeError) as exc:
            _log(doc, entry["task_id"], "recovery_held", f"Recovery state could not be established: {exc}; inspect this task's evidence", now,
                 entry.get("workflow_id"))


def _recover_parked_entry(board, config, doc, live, now, probe, runs_dir, entry):
    from . import task_cancellation as cancellation
    from harmony import task_projects
    task_id = entry["task_id"]
    board, config = task_projects.context(board, config, task_id)
    if not entry.get("queued_operation"):
        return  # recording an outside failure is not authorization to resume it
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active")
    previous = te.continuity_claim(ledger)
    dispatch_retry = False
    if previous is None and ledger.get("history"):
        last = ledger["history"][-1]
        limits = te._limits(last) or {}
        if last.get("pre_provider_failure") and last.get("outcome") == "launch_failed" \
                and not last.get("attempts") and te._recovery(last).get("recovery_retries", 0) < limits.get("recovery_retries", 0):
            previous, dispatch_retry = last, True
    waiting_retry = previous is None and entry.get("workflow_id") is None and entry.get("kind") == "refused"
    if (not previous and not waiting_retry) or (active and active.get("state") != "stopped") or not _execution_settled(board, task_id, live):
        return
    if active:
        # Active stopped claims have one recovery authority. Parked-queue
        # selection must not clear a hold, move its card or grant retry itself.
        if doc.get('current') or doc.get('paused'): return
        from . import task_transition
        recovered = task_transition.continue_task(board, config, task_id, actor='execution-queue',
            now=now, live=live, probe=probe, launch=True, automatic=True)
        if recovered.get('dispatch'):
            doc['current'] = {'task_id': task_id, 'workflow_id': active['workflow_id'],
                'request_id': active['request_id'], 'expected_revision': board.read_ticket(task_id)['board']['revision'],
                'state': 'dispatched'}
            doc['parked'].remove(entry)
            _log(doc, task_id, 'blocker_cleared', recovered.get('message'), now, active['workflow_id'])
        return
    if any(e.get("kind") == te.NO_PROGRESS or e.get("classification") == "budget"
           or e.get("limits_exhausted") or e.get("placement_changed")
           for e in te._recovery(previous or {}).get("events") or []):
        return
    if active and (active.get("interruption") or (not active.get("project_pause")
                   and te._recovery(active).get("recovery_retries", 0) >= (te._limits(active) or {}).get("recovery_retries", 0))):
        return
    if previous and any(e.get("kind") == "escalation" and e.get("classification") in
                        (te.task_recovery.MISSING_EVIDENCE, te.task_recovery.RUNTIME)
                        for e in te._recovery(previous).get("events") or []) and \
            te._recovery(previous).get("validation_retries", 0) >= (te._limits(previous) or {}).get("validation_retries", 0):
        return
    ticket = board.read_ticket(task_id)
    if store._has_blocker(ticket.get("blocker")) or te.definition_operation_problem(ticket, ledger):
        return
    if not _authorized(board, config, task_id)[0]:
        return
    proof = cancellation.strict_proof(runs_dir)(task_id, cancellation._run_ids(ledger))
    if proof["problems"] or te.task_activity(proof["live"], task_id) or cancellation._attempt_reasons(previous or {"attempts": []}, task_id, proof["runs_dir"]):
        return
    settings = te.effective_settings(config, ticket)[0]
    from . import task_readiness
    evidence = task_readiness.evidence_check(board, config, ticket, settings)
    if evidence and evidence.get("state") == "problem":
        return
    problems = (te.preflight(board, config, task_id, active, live, probe)[0] if active else
                te.definition_problems(ticket) + te.dependency_problems(board, ticket)
                + te.capability_problems(board.project_root, settings, probe))
    graph = te._load_graph(board, task_id)[0]
    if problems or te.graph_problems(graph, settings, previous):
        return
    metadata = store._normalise_board(ticket.get("board"), ticket)
    if metadata["stage"] not in ("Next", "Blocked", "In Progress"):
        return
    if metadata["stage"] != "Next":
        board.update(task_id, {"stage": "Next", "gate": None, "next_action": None},
                     expected_revision=metadata["revision"], actor="execution-queue", now=now)
    if dispatch_retry or active:
        ledger_store = te.Ledger(board.workflow, task_id)
        with ledger_store.locked():
            fresh = ledger_store.load()
            if active:
                if (fresh.get("active") or {}).get("workflow_id") != active["workflow_id"] or fresh["active"].get("state") != "stopped":
                    return
                fresh["active"]["queued_recovery"] = True
            else:
                if fresh.get("active") or fresh.get("history", [])[-1].get("workflow_id") != previous["workflow_id"]:
                    return
                fresh["continuation_workflow"] = previous["workflow_id"]
            ledger_store.write(fresh)
    doc["sequence"] = int(doc.get("sequence", 0)) + 1
    doc["entries"].append({"entry_id": f"q{doc['sequence']}", "task_id": task_id,
                           "queued_at": now, "queued_by": "execution-queue"})
    doc["parked"].remove(entry)
    _log(doc, task_id, "blocker_cleared", "settled hold cleared; resumes the same approved workflow", now,
             (previous or {}).get("workflow_id"))


def _stale_workers(board, config: dict) -> list[dict]:
    policy = config.get("branches")
    return task_branches.stale_workers(board, policy) if policy else []


def _runtime_holder(board, paused: dict) -> str | None:
    """Why a runtime hold must stay, or None: its worker still holds the task's lock, or its runner (the older
    supervisor, which outlives that lock to advance the queue once the worker exits) still runs. Call under the queue
    lock: that supervisor's advance takes it, so a holder found gone here can no longer start anything from its older
    copy, and one still running finds the hold in place. Reads only."""
    task_id = paused["task_id"]
    if not te._worker_gone(board.workflow, task_id):
        return f"Task #{task_id}'s worker of an older Harmony still runs"
    if _supervisor_outlives(board, paused):
        return f"Task #{task_id}'s older Harmony supervisor has not finished advancing the queue after its worker ended"
    return None


def _supervisor_outlives(board, paused: dict) -> bool:
    """The held worker's lock is free but its runner still runs: the older supervisor's exit advance is still due.
    (A worker still holding its lock is judged by stale_workers, which the caller has.)"""
    return bool(paused.get("workflow_id")) and te._worker_gone(board.workflow, paused["task_id"]) \
        and te.runner_lives(paused["task_id"], paused["workflow_id"])


def _hold_runtime(board, doc: dict, stale: list[dict], now: str) -> None:
    """Hold the queue while a live worker runs an older package (task_branches.stale_workers): its supervisor, older
    code this one cannot change, advances the queue when it exits and would start the next task from that copy. Every
    Harmony's advance launches nothing while the queue is paused, so the next task is started by an advance of the
    accepted version. The hold lifts itself in that advance only once the worker and its supervisor have ended
    (stale_workers, then _supervisor_outlives under the queue lock); Continue is refused until then (decide). Another pause is never
    overwritten."""
    paused = doc.get("paused")
    if paused and paused.get("kind") == "runtime" and not any(
            (w["task_id"], w["workflow_id"]) == (paused["task_id"], paused.get("workflow_id")) for w in stale) \
            and not _supervisor_outlives(board, paused):
        doc["paused"] = None
        _log(doc, paused["task_id"], "runtime_released", "its worker ended; the next task starts from the accepted "
             "version", now, paused.get("workflow_id"))
    if stale and not doc.get("paused"):
        worker = stale[0]
        _pause(doc, worker["task_id"], "runtime",
               f"Task #{worker['task_id']}'s live worker {worker['workflow_id'] or ''} runs an older Harmony "
               f"({worker['problem']}), so its exit must not start the next task from that copy. Next action: let it "
               "finish (it is not interrupted), then choose Run next in the Companion, which starts the next task "
               "from the accepted version", now, workflow_id=worker["workflow_id"], decisions=OUTSIDE_DECISIONS)


def hold_stale_runtimes(board, config: dict, now: str) -> None:
    """When a Companion of the accepted version starts (it may replace one an older worker's activation restarted),
    hold the queue for any live worker of an older package (_hold_runtime) before that worker's exit can advance it.
    It only adds or lifts that hold; nothing is launched or settled. No queue, nothing to hold."""
    qstore = QueueStore(board.workflow)
    if not qstore.path.exists():
        return
    stale = _stale_workers(board, config)
    with qstore.locked():
        doc = qstore.load()
        before = json.dumps(doc, sort_keys=True)
        _hold_runtime(board, doc, stale, now)
        if json.dumps(doc, sort_keys=True) != before:
            qstore.write(doc)


def recover_approved_intents(board, config: dict, *, live, actor: str, now: str, probe=None) -> None:
    """Recover a decision persisted before its HTTP continuation/queue write. No new consent or identity."""
    for path in (Path(board.workflow) / "executions").glob("*.json"):
        if not path.stem.isdigit():
            continue
        number = int(path.stem)
        try:
            ledger = te.Ledger(board.workflow, number).load()
            intent = ledger.get("pending_intent") or {}
            request_id = intent.get("approval_request_id")
            if not request_id or request_id in ledger.get("consumed", []) or contains(board, number):
                continue
            from harmony import task_projects
            scoped, settings = task_projects.context(board, config, number)
            if project_settings.managed_problem(scoped, number):
                continue
            ticket = scoped.read_ticket(number)
            effective, problems = te.effective_settings(settings, ticket)
            revision = ticket["board"]["revision"]
            auth = te.authorization(ticket, revision, te.execution_digest(ticket, effective), ledger)
            if not problems and auth[:2] == ("authorized_approval", request_id):
                enqueue(board, config, number, expected_revision=revision, actor=actor, now=now, live=live, probe=probe)
        except (store.StoreError, OSError, ValueError):
            continue  # uncertain or changed approvals remain held, never silently renewed


def _recover_standalone_exit(board, config, qstore, snapshot, exited, runs_dir, *, live, actor, now, probe):
    """Recover only the workflow named by this supervisor, outside queue ownership."""
    task_id, workflow_id = exited
    if (snapshot.get('operator_pause') or snapshot.get('orchestration_stop') or snapshot.get('paused')
            or snapshot.get('current') or any(row['task_id'] == task_id
                for row in snapshot['entries'] + snapshot.get('parked', []))):
        return None
    from . import task_projects
    scoped, settings = task_projects.context(board, config, task_id)
    te.reconcile(scoped, task_id, runs_dir, live, now=now)
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get('active') or {}
    if (active.get('workflow_id'), active.get('state')) != (workflow_id, 'stopped'):
        return None
    ticket = scoped.read_ticket(task_id)
    recovery = task_outcome.environment_recovery(scoped, task_id, ticket, ledger)
    if not recovery and not active.get('interruption'):
        return None
    held = task_branches.start_problem(scoped, settings, task_id, live)

    def admit():
        if qstore.load() != snapshot:
            return 'The queue changed during standalone recovery'
        if recovery and scoped.read_ticket(task_id)['board']['revision'] != recovery['expected_revision']:
            return 'The stopped workflow or approval changed during recovery'
        return held

    return te.resume_interrupted(scoped, config, task_id, workflow_id, live=live, actor=actor,
                                 now=now, probe=probe, admit=admit, verify_environment=bool(recovery),
                                 from_worker_exit=True, standalone=True)


def advance(board, config: dict, *, live, actor: str, now: str, dispatch, probe=None,
            runs_dir: Path | None = None, exited: tuple | None = None, deliver: bool = True) -> dict:
    """Settle the queue's current workflow and launch the next eligible task when the checkout is free.

    Call only from an explicit human action or a worker's exit; `exited` is (task_id, workflow_id) of the
    worker that exited. Every advance scans the ledgers, so a failure of a workflow
    started outside the queue is still judged when its exit never reached the queue. `dispatch(board,
    task_id, workflow_id)` is the product dispatcher (or a simulated one); it is called after the queue lock is
    released. With `deliver` and a runs directory, a reviewed served UI result due for delivery on the checkout as
    it is is delivered locally (`deliver_due`) after the queue's current workflow is settled and before anything is
    dispatched, so the activation sees a settled queue; the served Companion itself passes False, so it never
    activates over its own requests. Returns {"dispatched": [(task_id, workflow_id)], "message": ..., "outcome":
    kickoff outcome or None}.
    """
    from . import task_transition
    qstore = QueueStore(board.workflow)
    snapshot = qstore.load()
    recovery = None
    if exited and runs_dir is not None:
        try:
            recovery = _recover_standalone_exit(board, config, qstore, snapshot, exited, runs_dir,
                                                live=live, actor=actor, now=now, probe=probe)
        except (OSError, store.StoreError):
            recovery = None  # unreadable evidence remains held by the normal queue/claim checks
        if recovery and recovery.get('dispatch'):
            admitted = dispatch(board, *exited)
            return {'dispatched': [exited] if admitted is not False else [], 'outcome': recovery,
                    'message': recovery['message'] if admitted is not False else 'Standalone recovery was not admitted'}
    serial = snapshot.get("serial_run") and (snapshot["entries"] or snapshot.get("current") or snapshot.get("paused"))
    if not serial:
        recover_approved_intents(board, config, live=live, actor=actor, now=now, probe=probe)
        transition = task_transition.advance_approved(board, config, actor=actor, now=now, live=live, probe=probe, dispatch=dispatch)
        if transition:
            return transition
    delivering = deliver and runs_dir is not None
    if not qstore.path.exists():
        if delivering:  # a Start outside the queue is delivered too
            deliver_due(board, live, now)
        task_branches.finalize_projects(board, config, live=live, actor=actor, now=now)
        return {"dispatched": [], "message": recovery['message'] if recovery else "the execution queue is empty",
                "outcome": recovery}
    with qstore.locked():
        snapshot = qstore.load()
        if snapshot.get("operator_pause") and not project_settings.repository_controls(board):
            return {"dispatched": [], "message": "Automatic dispatch is paused by the operator; resume explicitly after review", "outcome": None}
        completion_candidate = (snapshot.get("current") or {}).get("task_id")
    if completion_candidate:
        # Freshness may inspect Git/runtime; never hold the queue lock for it.
        # Completion grants/dispatches nothing; admission rechecks pause below.
        board.sync_completion(completion_candidate, now=now)
    deliver_first = delivering and task_evidence.awaiting_delivery(board) is not None
    finalized_projects = task_branches.finalize_projects(board, config, live=live, actor=actor, now=now)
    to_dispatch, message, outcome = [], None, None
    gate = task_branches.queue_gate(board, config, live, settle=True, actor=actor, now=now,
                                    authority=functools.partial(checkpoint_authority, board))  # git: never under the lock
    finalized = finalized_projects.get(str(Path(board.project_root).resolve()))
    if gate and finalized and gate.get("owner") == finalized["owner"]:
        gate["checkpoint"] = gate.get("checkpoint") or finalized["checkpoint"]
    from harmony import task_projects
    project_gates = {}
    for entry in [*snapshot.get("entries", []), *snapshot.get("parked", [])]:
        scoped, settings = task_projects.context(board, config, entry["task_id"])
        if scoped.project_root != board.project_root:
            project_gates[entry["task_id"]] = task_branches.queue_gate(
                scoped, settings, live, settle=True, actor=actor, now=now,
                authority=functools.partial(checkpoint_authority, scoped))
            finalized = finalized_projects.get(str(Path(scoped.project_root).resolve()))
            project_gate = project_gates[entry["task_id"]]
            if project_gate and finalized and project_gate.get("owner") == finalized["owner"]:
                project_gate["checkpoint"] = project_gate.get("checkpoint") or finalized["checkpoint"]
    stale = _stale_workers(board, config)  # git too
    with qstore.locked():
        doc = qstore.load()
        if doc.get("operator_pause") and not project_settings.repository_controls(board):
            return {"dispatched": [], "message": "Automatic dispatch is paused by the operator; resume explicitly after review", "outcome": None}
        before = json.dumps(doc, sort_keys=True)
        _baseline(board, doc)
        _log_handoff(doc, gate, now)
        for project_gate in project_gates.values():
            _log_handoff(doc, project_gate, now)
        if exited and runs_dir is not None:
            with contextlib.suppress(Exception):  # a killed worker settled nothing itself; evidence only, never launches
                te.reconcile(board, exited[0], runs_dir, live)
        _settle_outside(board, doc, live, now)
        _hold_runtime(board, doc, stale, now)
        _reconcile_settled(board, doc, live, now)
        _restore_serial_head(doc)
        if not doc.get("serial_run"):
            _recover_parked(board, config, doc, live, now, probe, runs_dir)
        paused = doc.get("paused")
        if paused and paused.get("kind") in ("failed", "refused", "outside_failed"):
            verdict, _ = _judge(board, {"task_id": paused["task_id"],
                                        "workflow_id": paused.get("workflow_id"), "request_id": None}, live)
            if (verdict == "failed" or (paused.get("kind") == "refused" and paused.get("workflow_id") is None)) \
                    and slot_problem(board, live, probe_workers=True) is None:
                _park(board, doc, paused["task_id"], paused["kind"], paused["reason"], now,
                      workflow_id=paused.get("workflow_id"))
                _acknowledge(doc, paused["task_id"], paused.get("workflow_id"))
                doc["paused"] = None
        current = doc.get("current")
        if current:
            if runs_dir is not None:
                with contextlib.suppress(Exception):  # evidence-only settling; never launches
                    te.reconcile(board, current["task_id"], runs_dir, live)
            verdict, reason = _judge(board, current, live)
            if doc.get("paused") and verdict not in ("running", "not_claimed", "succeeded"):
                # A pending decision comes first: nothing is launched, and a second failure is not overwritten
                # onto it; the current entry is judged again after the decision.
                message = "Paused: " + doc["paused"]["reason"]
            elif verdict == 'held':
                message = reason
            elif verdict == "running":
                message = f"Task #{current['task_id']} is still running" + (f": {reason}" if reason else "")
            elif verdict == "redispatch":
                if current.get("continuation"):
                    outcome = te.replay_start(board, current["task_id"], current["request_id"])
                else:
                    outcome = te.kickoff(board, config, current["task_id"], request_id=current["request_id"],
                                     expected_revision=current["expected_revision"], actor=actor, now=now,
                                     live=live, probe=probe, request_approval=False)
                if outcome.get("dispatch"):
                    to_dispatch.append((current["task_id"], current["workflow_id"]))
                message = f"Task #{current['task_id']}'s claimed workflow was dispatched again"
            elif verdict == "recoverable":
                resumed = te.resume_interrupted(board, config, current["task_id"], current["workflow_id"], live=live,
                                                now=now, probe=probe)
                message = resumed.get("message")
                if resumed["dispatch"]:
                    _log(doc, current["task_id"], "recovered", message, now, current["workflow_id"])
                    to_dispatch.append((current["task_id"], current["workflow_id"]))
                elif resumed["outcome"] in ("refused", "held"):
                    doc["current"] = None
                    _acknowledge(doc, current["task_id"], current["workflow_id"])
                    _park(board, doc, current["task_id"], "failed", message, now, workflow_id=current["workflow_id"], queued=True)
            elif verdict == "not_claimed":
                position = current.get("waiting_position", 0)  # old markers always selected the head
                if not isinstance(position, int) or isinstance(position, bool) or position < 0:
                    raise QueueError("the dispatch marker has an invalid waiting position; inspect recovery evidence",
                                     code=409)
                doc["entries"].insert(min(position, len(doc["entries"])), {
                    k: current[k] for k in ("entry_id", "task_id", "queued_at", "queued_by")})
                doc["current"] = None
                _log(doc, current["task_id"], "requeued", "its dispatch never became a claim", now)
            elif verdict == "succeeded":
                if doc.get("serial_run") == "running" and not _is_done(board, current["task_id"]):
                    message = _serial_completion_message(current["task_id"])
                else:
                    doc["current"] = None
                    _acknowledge(doc, current["task_id"], current.get("workflow_id"))
                    _log(doc, current["task_id"], "succeeded", reason, now, current.get("workflow_id"))
            else:
                doc["current"] = None
                _acknowledge(doc, current["task_id"], current.get("workflow_id"))
                if verdict == "uncertain":
                    _pause(doc, current["task_id"], verdict, reason, now, workflow_id=current.get("workflow_id"))
                else:
                    _park(board, doc, current["task_id"], verdict, reason, now,
                          workflow_id=current.get("workflow_id"), queued=True)
        _reconcile_settled(board, doc, live, now)
        _restore_serial_head(doc)
        if not doc.get("serial_run"):
            _recover_parked(board, config, doc, live, now, probe, runs_dir)
        if doc.get("paused") and message is None:
            message = "Paused: " + doc["paused"]["reason"]
        deliver_first = deliver_first and not to_dispatch  # a settled claim is dispatched again first, as before
        if doc.get("serial_run") == "staged" and doc["entries"] and not message:
            message = "Queue prepared. Approve the waiting tasks, then choose Start queue."
        if (doc.get("serial_run") != "staged" and doc.get("current") is None and not doc.get("paused")
                and doc["entries"] and not deliver_first):
            message, outcome, launched = _dispatch_ready(board, config, doc, qstore, live=live, actor=actor, now=now,
                                                        probe=probe, gate=gate, project_gates=project_gates)
            to_dispatch += launched
        if json.dumps(doc, sort_keys=True) != before:
            qstore.write(doc)
    if deliver_first:  # settled, nothing dispatched: deliver, then hand on the checkout as a fresh advance would
        deliver_due(board, live, now)
        return advance(board, config, live=live, actor=actor, now=now, dispatch=dispatch, probe=probe,
                       runs_dir=runs_dir, deliver=False)
    if delivering:  # one that was not due on this checkout before (no queue work waited for it)
        deliver_due(board, live, now)
    # A settled worker can investigate its own serial hold. A board read,
    # idle restart or repeated poll never starts recovery.
    paused = doc.get('paused') or {}
    if (exited and not to_dispatch and doc.get('serial_run') == 'running'
            and paused.get('kind') == 'serial_failure' and (paused.get('task_id'), paused.get('workflow_id')) == exited):
        task_id = paused['task_id']
        try:
            ticket = board.read_ticket(task_id)
            ledger = te.Ledger(board.workflow, task_id).load()
            recovery = task_outcome.environment_recovery(board, task_id, ticket, ledger)
            if recovery and recovery['workflow_id'] == paused.get('workflow_id'):
                outcome = investigate_environment(board, config, task_id, recovery, actor=actor, now=now,
                    live=live, probe=probe, queue_revision=doc['revision'], from_exit=True)
                message = outcome['message']
                if outcome['dispatch']:
                    to_dispatch.append((task_id, recovery['workflow_id']))
        except store.StoreError as exc:
            message = exc.message
    for task_id, workflow_id in to_dispatch:
        admitted = dispatch(board.for_task(task_id), task_id, workflow_id)
        ledger = te.Ledger(board.workflow, task_id).load()
        active = ledger.get("active") or {}
        if admitted is False or (active.get("workflow_id") == workflow_id and active.get("state") == "dispatch_pending"):
            # Selection is not launch admission. A pause that won the race at
            # begin_dispatch leaves this operation available for redispatch.
            return {"dispatched": [], "message": "This dispatch was not admitted; selected work remains pending if paused, or was already admitted by another advance", "outcome": outcome}
        last = (ledger.get("history") or [{}])[-1]
        if not ledger.get("active") and last.get("workflow_id") == workflow_id and last.get("pre_provider_failure"):
            # No worker exists to send an exit callback. Settle that exact failed
            # dispatch now; existing recovery allowances bound any replacement.
            settled = advance(board, config, live=live, actor=actor, now=now, dispatch=dispatch, probe=probe,
                              runs_dir=runs_dir, deliver=False)
            return {**settled, "dispatched": to_dispatch + settled["dispatched"]}
    return {"dispatched": to_dispatch, "message": message, "outcome": outcome}


def deliver_due(board, live, now: str) -> None:
    """Automatic local delivery before the next dispatch: the worker has released the checkout, which still holds
    the reviewed result, so activating and verifying it now neither races a writer nor proves another task's work.
    Never under the queue lock (git, the activation command and Chrome are slow); each delivery holds the delivery
    and checkout locks, so no claim is admitted meanwhile (task_evidence.deliver), and retries within its approved
    attempts by itself. A failure is recorded in the task's served record; independent queued work then proceeds."""
    def free() -> bool:
        return slot_problem(board, live, probe_workers=True, delivering=True) is None
    for task_id in task_evidence.due_deliveries(board):
        if not free():
            return
        try:
            task_evidence.deliver(board, task_id, now=now, free=free)
        except (te.ExecutionError, store.StoreError, OSError, ValueError) as exc:
            print(f"execution queue: Task #{task_id} was not delivered locally: {exc}", flush=True)


def _log_handoff(doc: dict, gate: dict | None, now: str) -> None:
    """The checkpoint this advance made and, once per reason, why the checkout held; polls never reach this."""
    if not gate:
        return
    checkpoint = gate.get("checkpoint")
    if checkpoint:
        reason = (f"checkpoint {checkpoint['sha'][:12]} of {len(checkpoint['paths'])} path(s)"
                  + (f" under {checkpoint['authorization']}" if checkpoint.get("authorization") else ""))
        if not any(row.get("outcome") == "checkpointed" and row.get("task_id") == gate["owner"]
                   and (row.get("checkpoint_sha") == checkpoint["sha"] or row.get("reason") == reason)
                   for row in doc["history"]):
            _log(doc, gate["owner"], "checkpointed", reason, now)
            doc["history"][-1]["checkpoint_sha"] = checkpoint["sha"]
    waiting = doc["entries"][0]["task_id"] if doc["entries"] else None
    task_id = gate["owner"] if gate["owner"] is not None else waiting
    if gate["problem"] and task_id is not None and waiting is not None:
        rows = [row for row in doc["history"] if row.get("outcome") == "handoff_held" and row["task_id"] == task_id]
        if not rows or rows[-1]["reason"] != gate["problem"]:
            _log(doc, task_id, "handoff_held", gate["problem"], now)


def _dispatch_ready(board, config, doc, qstore, *, live, actor, now, probe, gate=None, project_gates=None):
    """Preserve waiting order; check each candidate once, dispatch at most one."""
    problem = managed_provider_problem(doc)
    if problem:
        return problem, None, []
    last_message, outcome = None, None
    order = {e["task_id"]: index for index, e in enumerate(doc["entries"])}
    candidates = doc["entries"][:1] if doc.get("serial_run") == "running" else list(doc["entries"])
    for candidate in candidates:
        project_hold = _project_hold(board, candidate["task_id"], serial_run=doc.get("serial_run") == "running")
        if project_hold:
            last_message = project_hold
            continue
        authorized = False
        try:
            authorized, _ = _authorized(board, config, candidate["task_id"])
        except store.StoreError as exc:
            _park(board, doc, candidate["task_id"], "refused", exc.message, now)
            continue
        if not authorized:
            last_message = f"Waiting: Task #{candidate['task_id']} needs execution approval; review it in Inspect"
            continue
        held = task_branches.holds((project_gates or {}).get(candidate["task_id"], gate), candidate["task_id"])
        if held:
            return f"Held before Task #{candidate['task_id']}: {held}", None, []
        position = doc["entries"].index(candidate)
        doc["entries"].remove(candidate)
        doc["entries"].insert(0, candidate)
        last_message, outcome, dispatched = _dispatch_head(board, config, doc, qstore, live=live, actor=actor,
                                                          now=now, probe=probe, waiting_position=position)
        doc["entries"].sort(key=lambda e: order[e["task_id"]])
        if dispatched or doc.get("current") or (outcome or {}).get("outcome") == "not_admitted":
            return last_message, outcome, dispatched
        if candidate in doc["entries"]:  # occupied checkout: no other candidate can start either
            return last_message, outcome, []
    return last_message or "No ready authorized tasks; inspect parked tasks for required decisions", outcome, []


def _dispatch_head(board, config, doc, qstore, *, live, actor, now, probe, waiting_position=0):
    from . import task_transition

    head = doc["entries"][0]
    task_id = head["task_id"]
    busy = slot_problem(board, live, probe_workers=False) or te.delivery_hold(board, exclude=task_id)
    if busy:
        return f"Waiting: {busy}; the queue runs Task #{task_id} once the checkout is free", None, []
    try:
        authorized, why = _authorized(board, config, task_id)
    except store.StoreError as exc:
        reason = f"Task #{task_id} cannot be read: {exc.message}"
        _park(board, doc, task_id, "refused", reason, now)
        return reason, None, []
    if not authorized:
        return (f"Waiting: Task #{task_id} needs execution approval ({why}); approve its request in Inspect", None, [])
    ticket = board.read_ticket(task_id)
    revision = store._normalise_board(ticket.get("board"), ticket)["revision"]
    doc["sequence"] = int(doc.get("sequence", 0)) + 1
    continuation = approved_continuation(board, config, task_id)
    transition = task_transition.plan(board, config, task_id)
    intent = continuation or (transition["intent"] if transition["state"] == "fresh_waiting" else None)
    request_id = (intent["request_id"] if intent
                  else f"queue-{task_id}-{doc['sequence']}-{secrets.token_hex(4)}")
    current = {**head, "request_id": request_id, "expected_revision": revision, "workflow_id": None,
               "state": "dispatching", "at": now, "waiting_position": waiting_position}
    if continuation:
        current["continuation"] = True
    doc["entries"].pop(0)
    doc["current"] = current
    qstore.write(doc)  # the in-flight marker is durable before the claim can exist
    try:
        if continuation:
            outcome = te.after_decision(board, config, task_id, approval_request_id=continuation["approval_request_id"],
                                        decision="approve", actor=actor, now=now, live=live, probe=probe)
        else:
            outcome = te.kickoff(board, config, task_id, request_id=request_id, expected_revision=revision, actor=actor,
                             now=now, live=live, probe=probe, request_approval=False,
                             admit=lambda: (slot_problem(board, live, probe_workers=True)
                                            or _outside_problem(board, doc, live)))
    except store.StaleEdit as exc:
        outcome = {"outcome": "stale", "dispatch": False, "message": exc.message, "problems": [exc.message]}
    except store.StoreError as exc:
        outcome = {"outcome": "refused", "dispatch": False, "message": exc.message, "problems": [exc.message]}
    if outcome.get("outcome") == "dispatched":
        current.update(state="dispatched", workflow_id=outcome["workflow_id"])
        _log(doc, task_id, "dispatched", outcome.get("message"), now, outcome["workflow_id"])
        launched = [(task_id, outcome["workflow_id"])] if outcome.get("dispatch") else []
        return f"Started Task #{task_id} from the queue (workflow {outcome['workflow_id']})", outcome, launched
    doc["current"] = None
    doc["entries"].insert(0, head)
    if outcome.get("outcome") == "not_admitted":
        return "Waiting: " + "; ".join(outcome["problems"]), outcome, []
    problems = outcome.get("problems") or [outcome.get("message") or outcome.get("outcome")]
    reason = f"Task #{task_id} was not started at dispatch: " + "; ".join(str(p) for p in problems)
    if "only a To Do card has Start" in (outcome.get("message") or ""):
        reason += ". Move the card to To Do, then Retry"
    _park(board, doc, task_id, "refused", reason, now)
    return reason, outcome, []


# --------------------------------------------------------------------------
# human queue edits (none of them touches a ticket)
# --------------------------------------------------------------------------


def set_operator_pause(board, *, paused: bool, expected_revision, actor: str, now: str, reason: str = ""):
    """Durable dispatch hold, separate from uncertain-worker safety holds. Does not stop a live worker."""
    if type(paused) is not bool:
        raise QueueError("paused must be boolean")
    if project_settings.repository_controls(board):
        raise QueueError("Global pause controls were removed. Use the repository mode and Pause / Resume in Settings", code=410)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        if not paused and doc.get("orchestration_stop"):
            raise QueueError("Orchestration was stopped; use Resume orchestration after shutdown is confirmed", code=409)
        if bool(doc.get("operator_pause")) != paused:
            doc["operator_pause"] = {"by": actor, "at": now, "reason": reason} if paused else None
            qstore.write(doc)
    return {"message": "Automatic queue dispatch paused" if paused else "Queue dispatch may advance on the next explicit action"}


def orchestration_status(board, doc=None, live=None):
    """Read-only stop settlement. A free worker/recorder lock proves exit, not a stale PID."""
    doc = doc if doc is not None else QueueStore(board.workflow).load()
    stop = doc.get("orchestration_stop")
    reasons = []
    running = False
    with te.delivery_lock(board.workflow) as free:
        if not free:
            running = True
            reasons.append("Managed local delivery has not confirmed exit")
    live = te.live_runs(board.runs_dir) if live is None else live
    for path in sorted((board.workflow / "executions").glob("*.json")):
        if not path.stem.isdigit():
            continue
        try:
            ledger = te.Ledger(board.workflow, int(path.stem)).load()
            if not te._worker_gone(board.workflow, int(path.stem)):
                running = True
                reasons.append(f"Task #{path.stem}: managed worker/recorder has not confirmed exit")
            active = ledger.get("active") or {}
            owned_runs = {a.get("run_id") for work in [active, *(ledger.get("history") or [])]
                          for a in work.get("attempts") or [] if isinstance(a, dict)}
            if any(r.get("run_id") in owned_runs for r in te.task_activity(live, int(path.stem))):
                reasons.append(f"Task #{path.stem}: managed recorder is live or its exit is uncertain")
            owner = active.get("owner") or {}
            if active.get("state") in ("launching", "active") and owner.get("host") not in (None, te.socket.gethostname()):
                reasons.append(f"Task #{path.stem}: worker belongs to another host; shutdown is unconfirmed")
        except (store.StoreError, OSError, ValueError, TypeError, AttributeError):
            reasons.append(f"Task #{path.stem}: execution ownership cannot be established")
    if project_settings.repository_controls(board):
        enabled = any(row['mode'] == 'managed' and not row['paused']
                      for row in project_settings.load(board)['projects'].values())
        return {"state": "idle" if enabled else "paused", "system_state": "running" if running else "unknown" if reasons else "ready",
                "can_stop": False, "can_resume": False, "reasons": reasons, "scope": "repositories"}
    if not stop and not doc.get("operator_pause"):
        return {"state": "idle", "system_state": "running" if running else "unknown" if reasons else "ready",
                "can_stop": True, "can_resume": False, "reasons": reasons}
    if not stop:
        return {"state": "paused", "can_stop": bool(reasons), "can_resume": not reasons, "reasons": reasons}
    return {"state": "stopping" if reasons else "stopped", "can_stop": False,
            "can_resume": not reasons, "reasons": reasons, "requested_at": stop.get("at")}


def stop_orchestration(board, *, expected_revision, actor, now):
    if project_settings.repository_controls(board):
        raise QueueError("Global stop was removed. Pause the repository in Settings", code=410)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        doc["stop_generation"] = doc.get("stop_generation", 0) + 1
        if not doc.get("orchestration_stop"):
            doc["orchestration_stop"] = {"at": now, "by": actor,
                                         "previous_pause": copy.deepcopy(doc.get("operator_pause"))}
            doc["operator_pause"] = {"at": now, "by": actor, "reason": "Stop orchestration requested"}
            _log(doc, None, "orchestration_stop", "Managed workers must stop; direct sessions remain available", now)
            qstore.write(doc)
        else:
            qstore.write(doc)
    return {"message": "Stop requested. Direct sessions and Companion remain available."}


def resume_orchestration(board, *, expected_revision, actor, now):
    if project_settings.repository_controls(board):
        raise QueueError("Global resume was removed. Resume the repository in Settings", code=410)
    qstore = QueueStore(board.workflow)
    # Process/recorder probes can be slow. Stop stays durable throughout this
    # read; revision is checked again under the admission lock before clearing.
    snapshot = qstore.load()
    _check_revision(snapshot, expected_revision)
    status = orchestration_status(board, snapshot)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        stop = doc.get("orchestration_stop")
        if not stop and not doc.get("operator_pause"):
            return {"message": "No orchestration stop to clear; nothing started"}
        if not status["can_resume"]:
            reason = "Still stopping: " if stop else "Cannot resume while managed work is active: "
            raise QueueError(reason + "; ".join(status["reasons"]), code=409)
        doc.pop("orchestration_stop", None)
        doc["operator_pause"] = stop.get("previous_pause") if stop else None
        lifted = "Stop lifted" if stop else "Dispatch pause lifted"
        _log(doc, None, "orchestration_resume", lifted + "; Start/Resume work separately", now)
        qstore.write(doc)
    return {"message": lifted + ". Use Start/Resume or Run next explicitly; no work was launched."}


def enqueue(board, config: dict, task_id: object, *, expected_revision: object, actor: str, now: str, live=(),
            probe=None, stage_only=False, confirmation=None) -> dict:
    """Queue a To Do task after the current workflow, requesting its execution approval when it needs one.

    Never claims or dispatches by itself (the caller advances afterwards). Returns
    {"queued": bool, "approval": request_execution outcome, "message": ...}.
    """
    if type(stage_only) is not bool:
        raise QueueError("stage_only must be a boolean")
    task_id = store.parse_task_id(task_id)
    from . import task_transition, task_projects
    scoped, settings = task_projects.context(board, config, task_id)
    transition = task_transition.plan(scoped, settings, task_id)
    if transition["state"] in ("additional_offer", "awaiting_approval"):
        offer = task_transition.prepare(scoped, settings, task_id, expected_revision=expected_revision,
                                        actor=actor, now=now, live=live)
        return {"queued": False, "outcome": "awaiting_approval", "approval": offer, "message": offer["message"]}
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        if confirmation and doc.get('confirmed_enqueues', {}).get(confirmation) == task_id:
            return {'queued': True, 'message': f'Task #{task_id} was already queued.'}
        operational = [e["task_id"] for e in doc["entries"] + _serial_parked(doc)]
        if doc.get("current"):
            operational.append(doc["current"]["task_id"])
        if task_id in operational:
            raise QueueError(f"Task #{task_id} is already in the execution queue", code=409)
        idle = not (doc["entries"] or doc.get("current") or doc.get("paused"))
        result = _enqueue_locked(board, config, doc, task_id, expected_revision=expected_revision, actor=actor, now=now,
                                 live=live, probe=probe, preserve_start_offer=stage_only)
        if result["queued"]:
            if idle:
                if stage_only:
                    doc["serial_run"] = "staged"
                else:
                    doc.pop("serial_run", None)
            doc["parked"] = [e for e in doc.get("parked", []) if e["task_id"] != task_id]
            if confirmation:
                doc.setdefault('confirmed_enqueues', {})[confirmation] = task_id
            qstore.write(doc)
    if result["queued"] and approved_continuation(board, config, task_id):
        te.sync_workflow_placement(board, task_id, live, now)
    return result


def _enqueue_locked(board, config: dict, doc: dict, task_id: int, *, expected_revision: object, actor: str, now: str,
                    live, probe, preserve_start_offer=False) -> dict:
    """enqueue under the caller's queue lock: changes `doc` only when it returns queued; the caller writes it."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    problem = managed_provider_problem(doc)
    if problem:
        return {"queued": False, "outcome": "missing_config", "problems": [problem], "message": problem}
    if len(doc["entries"]) + len(doc.get("parked", [])) >= MAX_ENTRIES:
        raise QueueError(f"the execution queue holds at most {MAX_ENTRIES} waiting tasks", code=409)
    ticket = board.read_ticket(task_id)
    board_state = store._normalise_board(ticket.get("board"), ticket)
    continuation = approved_continuation(board, config, task_id)
    if (board_state["stage"] != "Next" and not continuation) or ticket.get("status") in ("DONE", "CANCELLED") or board_state.get(
            "archived"):
        raise QueueError(f"Task #{task_id} is not an open To Do card; only a To Do card can be queued", code=409)
    if board_state["revision"] != expected_revision:
        raise store.StaleEdit(task_id, expected_revision, board_state["revision"])
    problems = te.definition_problems({**ticket, "blocker": None} if continuation else ticket)
    if problems:
        return {"queued": False, "outcome": "missing_config", "problems": problems,
                "message": "Not queued: " + "; ".join(problems)}
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active")
    if isinstance(active, dict) and active.get("state") != "stopped" and not continuation:
        raise QueueError(f"Task #{task_id} already has workflow {active.get('workflow_id')} "
                         f"({te.LABELS.get(active.get('state'), active.get('state'))}); it is not queued",
                         code=409)
    approval = None
    authorized, _ = _authorized(board, config, task_id)
    if not authorized:
        # Lock order queue -> board -> ledger: request_execution takes board and ledger itself.
        approval = te.request_execution(board, config, task_id, expected_revision=expected_revision, actor=actor,
                                        now=now, live=live, probe=probe, preserve_start_offer=preserve_start_offer)
        if approval["outcome"] == "missing_config":
            return {"queued": False, "outcome": "missing_config", "problems": approval.get("problems") or [],
                    "approval": approval, "message": approval["message"].replace("No approval was requested",
                                                                                 "Not queued")}
    idle = not (doc["entries"] or doc.get("current") or doc.get("paused"))
    _baseline(board, doc, fresh=idle)
    if idle:
        doc["session_started_at"] = now
    doc["sequence"] = int(doc.get("sequence", 0)) + 1
    doc["entries"].append({"entry_id": f"q{doc['sequence']}", "task_id": task_id, "queued_at": now,
                           "queued_by": actor})
    _log(doc, task_id, "queued", None, now)
    position = len(doc["entries"])
    message = (f"Task #{task_id} queued at position {position}"
               + ("; approve its execution beside it in the queue before it can run" if approval
                  and approval["outcome"] == "awaiting_approval" else "")
               + ". Its ticket is unchanged.")
    return {"queued": True, "outcome": "queued", "position": position, "approval": approval, "message": message}


RUN_AGAIN = ("failed", "launch_failed")  # stops a fresh, separately approved run may follow


def run_again_problem(board, task_id: int, entry: dict | None) -> str | None:
    """Why this parked task cannot be queued to run again from the queue, or None. Reads only.

    Only a workflow that ended on a failure (a recovery limit reached, or a phase that could not launch) qualifies:
    an exhausted review has its own bounded continuation, and an uncertain or guarded workflow is decided first.
    """
    if entry is None:
        return f"Task #{task_id} is not parked in the execution queue"
    ledger = te.Ledger(board.workflow, task_id).load()
    history = ledger.get("history") or []
    last = history[-1] if history and isinstance(history[-1], dict) else {}
    if ledger.get("active") or ledger.get("pending_intent") or ledger.get("cancel"):
        return f"Task #{task_id} has a workflow or decision in progress; decide that first"
    if last.get("outcome") not in RUN_AGAIN or (entry.get("workflow_id") and last.get("workflow_id")
                                                 != entry["workflow_id"]):
        return f"Task #{task_id}'s parked workflow did not end on a failure a new run may follow"
    ticket = board.read_ticket(task_id)
    if ticket.get("status") in ("DONE", "CANCELLED") or store.cancellation_problem(ticket):
        return f"Task #{task_id} is completed or cancelled"
    if store._has_blocker(ticket.get("blocker")):
        return f"Task #{task_id} has a blocker: {store._blocker_gate(ticket.get('blocker')) or 'unknown'}"
    return None


def run_again(board, config: dict, task_id: object, *, expected_revision: object, actor: str, now: str, live=(),
              probe=None) -> dict:
    """Queue a parked task whose workflow failed to run once more, under a new execution approval.

    The failed workflow, its graph, recovery record and consumed approval stay as history; nothing starts here and
    no limit is reset by itself. Its card returns from the queue's own Blocked projection to To Do, the parked entry
    becomes a waiting one, and the queue asks for the task's execution approval as it does when queueing.
    """
    task_id = store.parse_task_id(task_id)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        entry = next((e for e in doc.get("parked", []) if e["task_id"] == task_id), None)
        problem = run_again_problem(board, task_id, entry)
        if problem:
            raise QueueError(problem + "; nothing was queued", code=409)
        ticket = board.read_ticket(task_id)
        metadata = store._normalise_board(ticket.get("board"), ticket)
        if metadata["stage"] == "Blocked":
            board.update(task_id, {"stage": "Next", "gate": None, "next_action": None},
                         expected_revision=metadata["revision"], actor="execution-queue", now=now)
            metadata = store._normalise_board(board.read_ticket(task_id).get("board"), ticket)
        doc["parked"] = [e for e in doc["parked"] if e["task_id"] != task_id]
        result = _enqueue_locked(board, config, doc, task_id, expected_revision=metadata["revision"], actor=actor,
                                 now=now, live=live, probe=probe)
        if result["queued"]:
            _log(doc, task_id, "run_again", f"queued to run again after workflow {entry.get('workflow_id')}", now,
                 entry.get("workflow_id"))
            qstore.write(doc)
    return result


def remove(board, task_id: object, *, expected_revision: object, now: str) -> dict:
    """Take a waiting task out of the queue. Its ticket, approvals and any workflow are untouched."""
    task_id = store.parse_task_id(task_id)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        if doc.get("current") and doc["current"]["task_id"] == task_id:
            raise QueueError(f"Task #{task_id} is running from the queue; use Cancel on its card to stop further "
                             "phases", code=409)
        if any(entry["task_id"] == task_id for entry in _serial_parked(doc)):
            raise QueueError(f"Task #{task_id} is held in the serial queue; use Skip when it is at the head", code=409)
        if task_id not in [e["task_id"] for e in doc["entries"] + doc.get("parked", [])]:
            raise QueueError(f"Task #{task_id} is not waiting in the execution queue", code=404)
        doc["entries"] = [e for e in doc["entries"] if e["task_id"] != task_id]
        doc["parked"] = [e for e in doc.get("parked", []) if e["task_id"] != task_id]
        if doc.get("paused") and doc["paused"].get("task_id") == task_id:
            doc["paused"] = None
        _log(doc, task_id, "removed", "removed from the queue; the ticket is unchanged", now)
        qstore.write(doc)
    return {"message": f"Task #{task_id} removed from the execution queue; its ticket is unchanged"}


def reorder(board, order: object, *, expected_revision: object, now: str) -> dict:
    """Set the waiting order to exactly `order` (the same task ids)."""
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        waiting = [e["task_id"] for e in doc["entries"]]
        if not (isinstance(order, list) and all(isinstance(t, int) and not isinstance(t, bool) for t in order)
                and sorted(order) == sorted(waiting) and len(set(order)) == len(order)):
            raise QueueError("order must list exactly the waiting task ids, each once")
        by_id = {e["task_id"]: e for e in doc["entries"]}
        doc["entries"] = [by_id[t] for t in order]
        if order != waiting:
            _log(doc, order[0], "reordered", "waiting order: " + ", ".join(f"#{t}" for t in order), now)
            qstore.write(doc)
    return {"message": "Queue order saved; nothing was started"}


def decide(board, decision: object, task_id: object, *, expected_revision: object, now: str,
           config=None, live=(), probe=None, actor="execution-queue", admit=None) -> dict:
    """The explicit continuation decision for a paused queue: retry or skip the task it paused on, or continue
    past a workflow started outside the queue."""
    task_id = store.parse_task_id(task_id)
    if decision not in DECISIONS + SERIAL_DECISIONS:
        raise QueueError("decision must be retry, skip, continue or stop")
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        paused = doc.get("paused")
        if not paused or paused.get("task_id") != task_id:
            raise QueueError(f"the execution queue is not paused on Task #{task_id}", code=409)
        offered = paused.get("decisions") or list(DECISIONS)
        if decision not in offered:
            raise QueueError(f"this pause is continued by {' or '.join(offered)}, not {decision}", code=409)
        if paused.get("kind") == "serial_failure":
            result = _decide_serial(board, config, doc, paused, decision, live=live, probe=probe, actor=actor,
                                    now=now, admit=admit)
            qstore.write(doc)
            return result
        holder = _runtime_holder(board, paused) if paused.get("kind") == "runtime" else None
        if holder:  # lifted only under the lock its supervisor's advance needs, and only once that has ended
            raise QueueError(f"{holder}, so the queue stays held: its exit must not start the next task from that "
                             "copy. Next action: let it finish (it is not interrupted), then choose Run next", code=409)
        doc["paused"] = None
        listed = [e["task_id"] for e in doc["entries"]]
        if decision == "retry" and task_id not in listed:
            doc["sequence"] = int(doc.get("sequence", 0)) + 1
            doc["entries"].insert(0, {"entry_id": f"q{doc['sequence']}", "task_id": task_id, "queued_at": now,
                                      "queued_by": "retry"})
        elif decision == "skip":
            doc["entries"] = [e for e in doc["entries"] if e["task_id"] != task_id]
        _log(doc, task_id, decision, f"continuation decision: {decision}", now, paused.get("workflow_id"))
        qstore.write(doc)
    return {"message": {"retry": f"Retrying Task #{task_id}: it is re-checked before anything starts",
                        "skip": f"Skipped Task #{task_id}; it left the queue and its ticket is unchanged",
                        "continue": f"Continuing the queue past Task #{task_id}'s workflow; its ticket is unchanged "
                                    "and the next task is re-checked before it starts"}[decision]}


def _activate_serial_head(doc: dict, task_id: int, workflow_id: str, request_id: str, now: str) -> None:
    doc["sequence"] += 1
    doc["current"] = {"entry_id": f"q{doc['sequence']}", "task_id": task_id,
                      "queued_at": now, "queued_by": "execution-queue", "request_id": request_id,
                      "workflow_id": workflow_id, "continuation": True, "state": "dispatched", "at": now}
    doc["parked"] = [entry for entry in doc["parked"] if entry["task_id"] != task_id]
    doc["paused"] = None
    doc["serial_run"] = "running"


def serial_recovery_view(board, paused, live):
    """Read the exact stopped head. An old queue reason does not authorize its recovery."""
    if paused.get('kind') != 'serial_failure' or not paused.get('workflow_id'):
        return {}
    return te.execution_view(board.workflow, board.runs_dir, paused['task_id'], live=live,
                             board=board, workflow_id=paused['workflow_id']) or {}


def _decide_serial(board, config, doc, paused, decision, *, live, probe, actor, now, admit):
    task_id, workflow_id = paused["task_id"], paused.get("workflow_id")
    if doc.get("current"):
        raise QueueError("A queue workflow still owns the active slot. Wait for it to finish.", code=409)
    if decision == "stop":
        doc["serial_run"] = "staged"
        _log(doc, task_id, "serial_stopped", "Stopped the serial queue and retained its blocked head", now, workflow_id)
        return {"advance": False, "message": f"Queue stopped at Task #{task_id}."}
    if decision == "skip":
        if not _execution_settled(board, task_id, live):
            raise QueueError(f"Task #{task_id} still owns execution; its stop must settle before Skip", code=409)
        for entry in [*_serial_parked(doc), *doc["entries"]]:
            successor = entry["task_id"]
            if successor != task_id and board._dependency_cycle(task_id, successor) is not None:
                raise QueueError(f"Cannot skip Task #{task_id}: queued Task #{successor} depends on it", code=409)
        doc["parked"] = [entry for entry in doc.get("parked", []) if entry["task_id"] != task_id]
        doc["entries"] = [entry for entry in doc["entries"] if entry["task_id"] != task_id]
        doc["paused"] = None
        _restore_serial_head(doc)
        _log(doc, task_id, "skip", "Skipped the blocked serial head; its workflow and approval are retained", now, workflow_id)
        return {"advance": doc["serial_run"] == "running", "message": f"Skipped Task #{task_id}."}

    execution = serial_recovery_view(board, paused, live)
    recovery = {"dispatch": False, "outcome": "held",
                "message": execution.get('reason') or f"Review Task #{task_id} in Inspect to resolve its recorded blocker."}
    action = execution.get('continue_action')
    if not action and execution.get('worker') in ('unknown', 'held'):
        raise QueueError("Continue is held because worker ownership is " + execution['worker']
                         + ". Inspect the retained worker before retrying.", code=409)
    if action == 'dispatch':
        busy = slot_problem(board, live, probe_workers=True, exclude=task_id) or (admit() if admit else None)
        if busy:
            recovery['message'] = busy
        else:
            recovery = te.replay_start(board, task_id, execution['request_id']) or recovery
    elif action == 'resume':
        if config is None:
            raise QueueError("Continue requires the current execution configuration", code=409)
        recovery = te.resume_interrupted(board, config, task_id, workflow_id, live=live, now=now,
                                         probe=probe, actor=actor, explicit=True, admit=admit)
    if recovery.get("dispatch"):
        _activate_serial_head(doc, task_id, workflow_id, execution['request_id'], now)
        _log(doc, task_id, "continued", recovery["message"], now, workflow_id)
        recovery = {**recovery, "task_id": task_id, "workflow_id": workflow_id}
    return {"advance": False, "recovery": recovery, "message": recovery["message"]}


def attach_serial_continuation(board, task_id: int, workflow_id: str, *, now: str,
                               expected_revision: int | None = None) -> bool:
    """Attach an admitted same-workflow Continue to its queue head before dispatch."""
    qstore = QueueStore(board.workflow)
    if not qstore.path.exists():
        return expected_revision is None
    with qstore.locked():
        doc = qstore.load()
        if expected_revision is not None and doc["revision"] != expected_revision:
            return False
        if not any(entry["task_id"] == task_id for entry in _serial_parked(doc)):
            return expected_revision is None
        paused = doc.get("paused") or {}
        if (doc.get("current") or (doc.get("serial_run") != "running" and expected_revision is None)
                or (paused.get("kind"), paused.get("task_id"), paused.get("workflow_id"))
                != ("serial_failure", task_id, workflow_id)):
            return False
        active = te.Ledger(board.workflow, task_id).load().get("active") or {}
        if active.get("state") != "dispatch_pending" or active.get("workflow_id") != workflow_id:
            return False
        _activate_serial_head(doc, task_id, workflow_id, active["request_id"], now)
        _log(doc, task_id, "continued", "an authorized continuation of the serial head started", now, workflow_id)
        qstore.write(doc)
        return True


def investigate_environment(board, config, task_id, recovery, *, actor, now, live, probe,
                            queue_revision=None, from_exit=False):
    """Inspect the exact stop, then verify approved checks or offer the configured validation change."""
    from . import task_projects, task_validation_amendment

    board, config = task_projects.context(board, config, task_id)
    qstore = QueueStore(board.workflow)
    workflow_id = recovery['workflow_id']
    queue = qstore.load()
    head = (queue.get('paused') or {})
    if queue_revision is not None:
        _check_revision(queue, queue_revision)
    if any(e['task_id'] == task_id for e in _serial_parked(queue)):
        if (head.get('kind'), head.get('task_id'), head.get('workflow_id')) != ('serial_failure', task_id, workflow_id):
            raise QueueError('This workflow must be the blocked queue head before it can resume', code=409)
        queue_revision = queue['revision']
    elif queue_revision is not None:
        raise QueueError('The blocked queue head changed', code=409)
    held = task_branches.start_problem(board, config, task_id, live)
    ticket = board.read_ticket(task_id)
    ledger = te.Ledger(board.workflow, task_id).load()
    if task_outcome.environment_recovery(board, task_id, ticket, ledger) != recovery:
        raise QueueError('The stopped workflow changed. Continue from the current blocker', code=409)

    def admit():
        if board.read_ticket(task_id)['board']['revision'] != recovery['expected_revision']:
            return 'The task changed during recovery'
        if queue_revision is not None and qstore.load()['revision'] != queue_revision:
            return 'The queue changed during recovery'
        return held

    result = {'task_id': task_id, 'workflow_id': workflow_id, 'dispatch': False}
    if problem := admit() or slot_problem(board, live, probe_workers=True, exclude=task_id):
        return {**result, 'outcome': 'held', 'message': problem}
    active = ledger['active']
    settings, problems = te.effective_settings(config, ticket, claim=active)
    if not problems and te.execution_digest(ticket, settings) != active['execution_sha']:
        if (te._environment_hold(board, task_id, active) or {}).get('boundary') != 'worker_readiness':
            with qstore.locked():
                if problem := admit():
                    return {**result, 'outcome': 'held', 'message': problem}
                proposed = task_validation_amendment.request(board, config, task_id,
                    request_id='recovery-' + te._digest({'stop': recovery['binding'], 'profile': settings.get('validation')}),
                    expected_revision=recovery['expected_revision'], actor=actor, now=now, live=live, use_project=True)
            if proposed:
                return {**result, **proposed}
        return {**result, 'outcome': 'held', 'message': 'Harmony found changed execution terms outside the supported validation-only decision.'}
    outcome = te.resume_interrupted(board, config, task_id, workflow_id, live=live, now=now, probe=probe,
                                    admit=admit, actor=actor, explicit=True, verify_environment=True,
                                    from_worker_exit=from_exit)
    if outcome['dispatch'] and not attach_serial_continuation(board, task_id, workflow_id, now=now,
                                                               expected_revision=queue_revision):
        outcome = {'dispatch': False, 'outcome': 'held', 'message': 'The queue changed during recovery. The workflow stays held.'}
    return {**result, **outcome}


def continuation_started(board, task_id: object, workflow_id: str, *, now: str, serial_request: str | None = None) -> None:
    """An approved continuation of a parked task started: its entry's decision is made, so it leaves the parked list.
    Takes the queue lock; call with no board or ledger lock held. Its ticket, graph and history are untouched."""
    task_id = store.parse_task_id(task_id)
    qstore = QueueStore(board.workflow)
    if not qstore.path.exists():
        return
    with qstore.locked():
        doc = qstore.load()
        if not any(e["task_id"] == task_id for e in doc.get("parked", [])):
            return
        paused = doc.get("paused") or {}
        serial = (serial_request and doc.get("serial_run") == "running" and not doc.get("current")
                  and (paused.get("kind"), paused.get("task_id"), paused.get("workflow_id"))
                  == ("serial_failure", task_id, workflow_id))
        if serial:
            _activate_serial_head(doc, task_id, workflow_id, serial_request, now)
        else:
            if any(entry["task_id"] == task_id for entry in _serial_parked(doc)):
                return  # only the matching serial head can leave the held order
            doc["parked"] = [e for e in doc["parked"] if e["task_id"] != task_id]
            doc.setdefault("resumed", {})[str(task_id)] = workflow_id
        _log(doc, task_id, "continued", "an authorized continuation of this parked task started", now, workflow_id)
        qstore.write(doc)


def _active_grants(doc: dict) -> list[dict]:
    return [g for g in doc.get("checkpoint_authorizations", []) if not g.get("revoked_at")]


def checkpoint_authority(board, task_id: int, workflow_id: str | None) -> tuple[dict | None, str | None]:
    """The standing authorization covering this task's workflow, or None and why not. Reads only."""
    ledger = te.Ledger(board.workflow, task_id).load()
    for row in [ledger.get("active"), *(ledger.get("history") or [])]:
        if not isinstance(row, dict) or row.get("workflow_id") != workflow_id:
            continue
        request_id = store._dict(row.get("authorization")).get("approval_request_id")
        request = store._approved_request(board.read_ticket(task_id), request_id)
        option = store._dict(store._dict(request).get("execution_offer")).get("checkpoint_option") or {}
        decision = store._dict(store._dict(request).get("decision"))
        if (decision.get("local_checkpoint") is True and option.get("kind") == "reviewed-local/v1"
                and option.get("task_id") == task_id
                and option.get("project_root") == str(Path(board.for_task(task_id).project_root).resolve())):
            return {"id": request_id + ":checkpoint", "by": decision["by"], "at": decision["at"],
                    "scope": "workflow", "workflow_id": workflow_id}, None
    doc = QueueStore(board.workflow).load()
    grants = _active_grants(doc)
    for grant in grants:
        if isinstance(grant.get("tasks"), list) and task_id in grant["tasks"]:
            return {"id": grant["id"], "by": grant["by"], "at": grant["at"], "scope": "task"}, None
    for grant in grants:
        if grant.get("tasks") is None and any(
                row.get("outcome") == "dispatched" and row["task_id"] == task_id
                and row.get("workflow_id") == workflow_id and workflow_id not in grant.get("not_covering", ())
                for row in doc["history"]):
            return {"id": grant["id"], "by": grant["by"], "at": grant["at"], "scope": "queue"}, None
    action = (f"Next action: record `nlh task branch authorize-checkpoints --task-id {task_id} --by NAME` or approve "
              "the commit in Inspect")
    if grants:
        return None, f"the standing authorization covers workflows the queue dispatches after it, not {workflow_id}. {action}"
    return None, f"no standing checkpoint authorization is recorded. {action}"


def authorize_checkpoints(board, *, by: object, via: str, now: str, tasks: object = None,
                          expected_revision: object = None) -> dict:
    """A human's standing permission for reviewed scoped checkpoints: queued workflows dispatched from now on, or the
    named tasks. Asked again it is the same record. Dispatches nothing, and touches no ticket or approval."""
    if not (isinstance(by, str) and by.strip()):
        raise QueueError("a standing checkpoint authorization names the human who gives it")
    if tasks is not None:
        tasks = sorted({store.parse_task_id(task_id) for task_id in tasks})
        if not tasks:
            raise QueueError("name at least one task, or none for the whole queue")
        for task_id in tasks:
            board.read_ticket(task_id)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        if expected_revision is not None:
            _check_revision(doc, expected_revision)
        for grant in _active_grants(doc):
            if grant.get("tasks") == tasks:
                return {"authorization": grant, "created": False,
                        "message": f"Standing checkpoint authorization {grant['id']} is already recorded"}
        grants = doc.setdefault("checkpoint_authorizations", [])
        grant = {"id": f"checkpoints-{len(grants) + 1}", "by": by.strip(), "at": now, "via": via, "tasks": tasks,
                 "scope": ("automatic commit of reviewed changes on the task's own branch, only as independent review "
                           "saw them; no push, pull request, merge or deployment"), "revoked_at": None,
                 "not_covering": sorted({row["workflow_id"] for row in doc["history"]  # what was dispatched before it
                                         if row.get("outcome") == "dispatched" and row.get("workflow_id")})}
        grants.append(grant)
        qstore.write(doc)
    return {"authorization": grant, "created": True,
            "message": (f"Reviewed checkpoints are authorized by {grant['by']} ({grant['id']}) for "
                        + ("queued workflows dispatched from now on" if tasks is None
                           else ", ".join(f"Task #{task_id}" for task_id in tasks))
                        + ". Nothing is pushed, merged or deployed.")}


def revoke_checkpoints(board, *, by: object, now: str, expected_revision: object = None) -> dict:
    """End every standing authorization; records stay. Commits already made and approvals already decided are unchanged."""
    if not (isinstance(by, str) and by.strip()):
        raise QueueError("revoking names the human who does it")
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        if expected_revision is not None:
            _check_revision(doc, expected_revision)
        grants = _active_grants(doc)
        for grant in grants:
            grant.update(revoked_at=now, revoked_by=by.strip())
        if grants:
            qstore.write(doc)
    return {"revoked": [grant["id"] for grant in grants],
            "message": "Automatic checkpoints stopped; reviewed work now holds the queue until a commit is approved"
            if grants else "No standing checkpoint authorization was recorded"}


def check_advance(board, *, expected_revision: object, config=None) -> None:
    """Run next, or arm a prepared serial run once its visible entries are approved."""
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        doc = qstore.load()
        _check_revision(doc, expected_revision)
        if doc.get("serial_run") != "staged" or not doc["entries"]:
            return
        if doc.get("paused") or (doc.get("operator_pause") and not project_settings.repository_controls(board)):
            raise QueueError("The queue is paused. Resolve the hold before starting it", code=409)
        for entry in doc["entries"]:
            task_id = entry["task_id"]
            project_hold = _project_hold(board, task_id, serial_run=True)
            if project_hold:
                raise QueueError(project_hold, code=409)
            authorized, why = _authorized(board, config, task_id)
            if not authorized:
                raise QueueError(f"Review execution approval for queued Task #{task_id} before starting: {why}", code=409)
        doc["serial_run"] = "running"
        qstore.write(doc)


def _serial_completion_message(task_id: int) -> str:
    return f"Waiting for Task #{task_id} to complete. Check Inspect for required decisions before the queue continues."


def contains(board, task_id: int) -> bool:
    try:
        doc = QueueStore(board.workflow).load()
        return (any(e["task_id"] == int(task_id) for e in doc["entries"] + _serial_parked(doc))
                or bool(doc.get("current") and doc["current"]["task_id"] == int(task_id)))
    except (QueueError, ValueError, TypeError):
        return False


# --------------------------------------------------------------------------
# read-only view (polls and reloads)
# --------------------------------------------------------------------------


def _session_tasks(doc: dict) -> list[int]:
    """The tasks of this session in the order the queue met them; a task removed from the queue is not one."""
    started = doc.get("session_started_at")
    latest: dict[int, str] = {}
    for row in doc["history"]:
        if started and str(row.get("at")) >= started and type(row.get("task_id")) is int and row["task_id"] > 0:
            latest[row["task_id"]] = row.get("outcome")
    ordered = [task_id for task_id, outcome in latest.items() if outcome != "removed"]
    return list(dict.fromkeys(ordered + _queued_ids(doc)))  # each task once, whatever rows it has


def _reviews(board, graph: dict | None) -> dict:
    """What the graph's recorded reviews say. A pass is only ever a reviewer's own verdict line."""
    rounds = [n for n in (graph or {}).get("nodes", []) if n["type"] == "review" and n["state"] == "completed"]
    independent, validation = [], 0
    for node in rounds:
        doc = {}
        for ref in te.task_graph.own_review_refs(graph, node)[-1:]:
            with contextlib.suppress(OSError, ValueError):
                doc = json.loads((Path(board.project_root) / ref).read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("source") == "validation":
            validation += 1
        else:
            independent.append({"id": node["id"], "outcome": node["outcome"],
                                "summary": doc.get("summary") if isinstance(doc, dict) else None,
                                "evidence": node["evidence_refs"][-1:]})
    corrections = [n for n in (graph or {}).get("nodes", []) if n["type"] == "correct" and n["state"] == "completed"]
    return {"outcome": independent[-1]["outcome"] if independent else "not_run", "rounds": len(independent),
            "validation_failures": validation, "corrections": len(corrections),
            "summary": independent[-1]["summary"] if independent else None,
            "evidence": independent[-1]["evidence"] if independent else []}


def _continued(ticket: dict, workflow: dict) -> bool:
    """Whether the workflow is an approved continuation: a legacy claim carries the offer in its settings; a fresh
    cycle keeps that provenance only in the approval request it was started from, which the ticket's audit entry
    names by the continuation's own request id (kept on the claim and on its finished history row alike)."""
    settings = workflow.get("settings") if isinstance(workflow.get("settings"), dict) else {}
    if settings.get("continuation"):
        return True
    requests = {r.get("id"): r for r in ticket.get("approval_requests") or [] if isinstance(r, dict)}
    authorization = workflow.get("authorization") if isinstance(workflow.get("authorization"), dict) else {}
    named = [requests.get(authorization.get("approval_request_id"))]
    request_id = workflow.get("request_id")
    for entry in ticket.get("history") or []:
        if isinstance(entry, dict) and entry.get("action") == "approval_request" \
                and request_id is not None and entry.get("kickoff_request_id") == request_id:
            request = store._dict(entry.get("request"))
            named.append(requests.get(request.get("id"), request))
    return any(store._dict(store._dict(r).get("execution_offer")).get("continuation") for r in named if r)


def _task_result(board, doc: dict, entries: list[dict], task_id: int, fingerprint) -> dict:
    scoped = board.for_task(task_id)
    if scoped.project_root != board.project_root:
        fingerprint = functools.cache(lambda: task_evidence.FINGERPRINT(scoped.project_root))
    board = scoped
    ticket = board.read_ticket(task_id)
    metadata = store._normalise_board(ticket.get("board"), ticket)
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active") if isinstance(ledger.get("active"), dict) else None
    last = (ledger.get("history") or [None])[-1]
    workflow = active or (last if isinstance(last, dict) else {})
    settings = workflow.get("settings") if isinstance(workflow.get("settings"), dict) else {}
    earlier = [{k: row.get(k) for k in ("workflow_id", "outcome", "reason", "ended_at")}
               for row in ledger.get("history") or [] if isinstance(row, dict) and row.get("outcome") in FAILED_OUTCOMES
               and row.get("workflow_id") != workflow.get("workflow_id")]
    graph, _ = te._load_graph(board, task_id)
    reviews = _reviews(board, graph)
    parked = next((e for e in doc.get("parked", []) if e["task_id"] == task_id), None)
    paused = doc.get("paused") if (doc.get("paused") or {}).get("task_id") == task_id else None
    waiting = next((e for e in entries if e["task_id"] == task_id), None)
    decision, reason = None, None
    if paused or parked:
        status, reason = "needs_decision", (paused or parked)["reason"]
        decision = ("Decide Retry or Skip in the queue panel." if paused else metadata.get("next_action")
                    if metadata["stage"] == "Blocked" and metadata.get("next_action") not in (None, "", "unknown")
                    else parked["next_action"])
    elif active is None and te.pending_reopen(ledger) and ticket.get("status") != "DONE":
        status, reason = "unfinished", te.REOPEN_INTERRUPTED  # never the completed cycle it replaces
        decision = "Start the task again; it finishes the recorded transition and claims the revised cycle."
    elif ticket.get("status") == "DONE" or (workflow.get("outcome") == "completed"
                                            and not te.reopened_cycle(ticket, graph)):  # a reopened cycle is history
        status = "completed"
    elif workflow.get("state") == "awaiting_gate" and te.task_graph.review_passed(graph or {"nodes": []}):
        served, why = (task_evidence.served_proof(board, task_id, workflow)
                       if task_evidence.served_needed(workflow, ticket) else ({}, None))
        if served is None and task_evidence.delivery_exhausted(board, task_id, workflow):
            status, reason = "needs_decision", f"Automatic local delivery stopped: served version {why}."
            decision = ("Fix what the check found in the local runtime, then choose Verify served version on the "
                        "task's card: final review is offered once the exact reviewed version runs and renders at "
                        "desktop and narrow widths. Nothing is committed, merged or deployed.")
        elif served is None:  # tests and review alone never make a served UI change usable
            status, reason = "awaiting_activation", f"Served version {why}."
            decision = ("Not ready for final review yet: this UI change is used through the local runtime, so "
                        "Harmony activates the reviewed result locally once no worker or recorder holds it, and "
                        "verifies the exact running version at desktop and narrow widths. Independent queued work "
                        "continues meanwhile; nothing is committed, merged or deployed.")
        elif not store.human_acceptance_required(ticket):
            problems = store._gate_problems(ticket, graph)
            status = "needs_decision" if problems else "waiting"
            reason = "Verified local completion pending" + (": " + "; ".join(problems) if problems else "; evidence and worker settlement must pass")
            decision = ("Resolve " + "; ".join(problems) + ". No routine final approval is required." if problems else None)
        else:
            status = "ready_for_review"
            decision = ("Final human review: select Review on the task's card and decide its release gate. Commit, "
                        "merge, release and deployment each stay separate."
                        + (f" Served and verified as runtime {served['runtime_version']}." if served else ""))
    elif (doc.get("current") or {}).get("task_id") == task_id or workflow.get("state") in RUNNING_STATES:
        status = "running"
    elif waiting:
        status = "waiting"
        if not waiting["eligible"]:
            decision = f"Select Review approval on its queue row to review current execution terms ({waiting['reason']})."
    elif (_continued(ticket, workflow) and metadata["stage"] == "Blocked"
          and metadata.get("next_action") not in (None, "", "unknown")):
        # A failed explicit continuation the queue never started: still this one task, with its real next action.
        status, reason, decision = "needs_decision", workflow.get("reason"), metadata["next_action"]
    else:
        status, reason = "unfinished", workflow.get("reason")
    recovery = workflow.get("recovery") or {}
    branch = ledger.get("branch") if isinstance(ledger.get("branch"), dict) else {}
    links = [link for link in metadata.get("links") or [] if isinstance(link, dict) and link.get("kind") in
             ("pr", "issue", "doc")]
    return {"task_id": task_id, "title": ticket.get("title"), "status": status, "workflow_id": workflow.get("workflow_id"),
            "reason": reason, "decision": decision, "review": reviews, "earlier_attempts": earlier,
            "validation": task_evidence.account(workflow.get("evidence_plan"), ledger.get("validation_evidence"),
                                                fingerprint,
                                                lambda: task_evidence.RUNTIME(Path(board.project_root), settings),
                                                project_root=board.project_root, settings=settings),
            "recovery": {"validation_retries": recovery.get("validation_retries", 0),
                         "recovery_retries": recovery.get("recovery_retries", 0),
                         "correction_rounds": reviews["corrections"], "correction_ceiling": settings.get("correction_ceiling"),
                         "limits": copy.deepcopy(settings.get("unattended")), "budget": te.effective_budget(workflow),
                         "usage": copy.deepcopy(recovery.get("usage")),
                         "events": copy.deepcopy(recovery.get("events") or [])},
            "links": copy.deepcopy(links), "branch": branch.get("name"),
            "checkpoints": [c.get("sha") for c in branch.get("checkpoints") or [] if isinstance(c, dict)]}


RESULT_LABELS = {"completed": "completed", "ready_for_review": "ready for your review",
                 "awaiting_activation": "awaiting local activation", "needs_decision": "need a decision",
                 "running": "running", "waiting": "waiting", "unfinished": "unfinished", "unreadable": "unreadable"}


def _results(board, doc: dict, entries: list[dict]) -> dict:
    tasks = []
    fingerprint = functools.cache(lambda: task_evidence.FINGERPRINT(Path(board.project_root)))  # once, only if needed
    for task_id in _session_tasks(doc):
        try:
            tasks.append(_task_result(board, doc, entries, task_id, fingerprint))
        except store.StoreError as exc:  # never reported as finished, and never hides the other tasks
            tasks.append({"task_id": task_id, "status": "unreadable", "reason": exc.message,
                          "decision": f"Inspect Task #{task_id}: its records cannot be read."})
    counts = {status: sum(t["status"] == status for t in tasks) for status in RESULT_LABELS}
    return {"session_started_at": doc.get("session_started_at"), "tasks": tasks, "counts": counts,
            "headline": " · ".join(f"{count} {RESULT_LABELS[status]}" for status, count in counts.items() if count),
            "decisions": [{"task_id": t["task_id"], "title": t.get("title"), "decision": t["decision"]}
                          for t in tasks if t.get("decision")]}


def results(board, config: dict, live=()) -> dict:
    """The session's concise result account from existing task and run records. Reads only."""
    summary = view(board, config, live)
    return summary.get("results") or {"tasks": [], "counts": {}, "headline": summary.get("message"), "decisions": []}


# --------------------------------------------------------------------------
# terminal-outcome notices (a follow-up for Codex, not a desktop push)
# --------------------------------------------------------------------------


def _clip(text: object, limit: int = 240) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0] + "…"


def _notice(task: dict, outcome: dict | None) -> dict | None:
    """The one notice a session task's current result deserves. Running and approved waiting work has none."""
    status, task_id = task["status"], task["task_id"]
    name = f"Task #{task_id}" + (f" ({_clip(task.get('title'), 80)})" if task.get("title") else "")
    route = f"/#inspect/{task_id}"
    if status == "completed":
        kind, headline = "completed", f"{name} completed."
    elif status == "ready_for_review":
        kind, headline, route = "decision_required", f"{name} passed independent review and needs your final review.", \
            route + "/decision"
    elif status == "awaiting_activation":  # automatic delivery is pending; no human decision yet
        return None
    elif outcome is not None:  # our own words about a recorded stop; a reviewer's text never enters a prompt
        kind, headline, route = "failed", f"{name} stopped. {outcome['summary']}", route + "/outcome"
    elif status == "needs_decision" or status == "unreadable" or task.get("decision"):
        kind, headline, route = "decision_required", f"{name} needs a decision.", route + "/decision"
    else:
        return None
    return {"key": f"{task_id}:{task.get('workflow_id') or '-'}:{kind}:{status}", "task_id": task_id,
            "workflow_id": task.get("workflow_id"), "kind": kind, "headline": _clip(headline, 360), "path": route}


def notices(board, config: dict, live=()) -> dict:
    """This queue session's terminal outcomes and required decisions, each with whether Codex was already told.
    Reads only. Delivered marks survive restarts; a result that does not change never produces a second notice."""
    summary = view(board, config, live)
    found = []
    outcomes = {e["task_id"]: e.get("outcome") for e in summary.get("parked") or []}
    for task in (summary.get("results") or {}).get("tasks") or []:
        outcome = outcomes.get(task["task_id"])
        if outcome is None and task["status"] == "unfinished":
            with contextlib.suppress(store.StoreError):
                outcome = task_outcome.account(board, config, task["task_id"], live=live)
        notice = _notice(task, outcome)
        if notice:
            found.append(notice)
    delivered = _load_delivered(QueueStore(board.workflow))
    return {"notices": [{**n, "delivered": delivered.get(n["key"])} for n in found],
            "delivery": ("Codex shows these on the next prompt through its Harmony prompt hook, or when an agent calls "
                         "get_queue_notices. Harmony does not send a desktop push.")}


def _notices_path(qstore: QueueStore) -> Path:
    return qstore.dir / "notices.json"


def _load_delivered(qstore: QueueStore) -> dict:
    try:
        doc = json.loads(_notices_path(qstore).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise QueueError(f"the notice record is unreadable ({exc}); nothing is delivered twice", code=409) from None
    if not (isinstance(doc, dict) and isinstance(doc.get("delivered"), dict)):
        raise QueueError("the notice record has an unsupported shape; nothing is delivered twice", code=409)
    return doc["delivered"]


def claim_notices(board, config: dict, *, via: str, now: str, live=(), limit: int | None = None) -> dict:
    """Mark undelivered notices delivered and return those: at most one delivery per outcome, across restarts.
    `limit` is how many the caller will show; the rest stay undelivered for its next claim and `remaining` counts them.
    A lost reply leaves that outcome visible in the Companion and readable with `notices`."""
    if limit is not None and (type(limit) is not int or limit < 1):
        raise QueueError("limit must be a positive whole number", code=400)
    current = notices(board, config, live)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        delivered = _load_delivered(qstore)
        undelivered = [n for n in current["notices"] if n["key"] not in delivered]
        fresh = undelivered[:limit]
        if fresh:
            for notice in fresh:
                delivered[notice["key"]] = {"at": now, "via": via}
            keep = dict(list(delivered.items())[-MAX_NOTICE_RECORDS:])
            qstore.dir.mkdir(parents=True, exist_ok=True)
            store._replace_atomically(_notices_path(qstore), {"kind": NOTICES_KIND, "delivered": keep})
    return {"notices": fresh, "remaining": len(undelivered) - len(fresh), "delivery": current["delivery"]}


def _parked_view(board, config: dict, doc: dict, live, title) -> list[dict]:
    """Each parked task once, with its recorded account. An entry whose task has since started a new workflow has
    nothing left to decide (a crash can separate that start from the entry's removal)."""
    shown, fingerprint = [], functools.cache(lambda: task_evidence.FINGERPRINT(Path(board.project_root)))
    paused = (doc.get("paused") or {}).get("task_id")
    for entry in doc.get("parked", []):
        task_id = entry["task_id"]
        if task_id == paused:  # the pause carries this task's one decision
            continue
        item = {**copy.deepcopy(entry), "title": title(task_id), "outcome": None}
        try:
            active = te.Ledger(board.workflow, task_id).load().get("active")
            if isinstance(active, dict) and active.get("state") in BUSY_STATES \
                    and active.get("workflow_id") != entry.get("workflow_id"):
                continue
            item["outcome"] = task_outcome.account(board, config, task_id, live=live, fingerprint=fingerprint)
        except store.StoreError as exc:
            item["outcome_problem"] = exc.message
        shown.append(item)
    return shown


def _pending_execution(board, task_id: int, config=None) -> dict | None:
    """The waiting task's current execution request, exactly as its decision must bind it; None when there is
    none (a continuation offer is decided with its own account, not here). Reads only."""
    try:
        if config is not None:
            from . import task_projects, task_transition
            board, config = task_projects.context(board, config, task_id)
        ticket = board.read_ticket(task_id)
        if config is not None:
            settings, problems = te.effective_settings(config, ticket)
            if problems or (settings.get('scoped_execution') and not task_transition.scoped_allowed(board, task_id, settings)):
                return None
            digest = te.execution_digest(ticket, settings)
        revision = store._normalise_board(ticket.get("board"), ticket)["revision"]
        graph_raw = board.graph_raw(task_id)
        for request in reversed(board._requests(task_id, ticket)):
            if (request.get("action") == "task_execute" and request.get("state") == "pending"
                    and (config is None or store._dict(request.get("execution_offer")).get("execution_sha") == digest)
                    and not store._dict(request.get("execution_offer")).get("continuation")
                    and store.binding_holds(request.get("binding"), ticket, revision, graph_raw,
                                            action="task_execute")):
                offer = store._dict(request.get("execution_offer"))
                return {"id": request.get("id"), "action": "task_execute", "gate_id": request.get("gate_id"),
                        "binding_token": request.get("binding_token"), "summary": request.get("summary"),
                        "checks": store._dict(store._dict(offer.get("validation")).get("scope")).get("summary"),
                        # The local delivery terms the stored offer binds, never the live configuration.
                        **{key: offer[key] for key in ("delivery", "unattended") if key in offer}}
    except store.StoreError:
        return None
    return None


def review_approval(board, config, task_id, *, expected_revision, actor, now, live=(), probe=None):
    """Prepare the waiting row's current offer without changing membership or granting execution."""
    task_id = store.parse_task_id(task_id)
    qstore = QueueStore(board.workflow)
    with qstore.locked():
        if not any(e['task_id'] == task_id for e in qstore.load()['entries']):
            raise QueueError('This task is no longer waiting in the queue. Reload the board.', code=409)
        result = te.request_execution(board, config, task_id, expected_revision=expected_revision,
                                      actor=actor, now=now, live=live, probe=probe, preserve_start_offer=True)
        if result['outcome'] != 'awaiting_approval':
            raise QueueError(result['message'], code=409)
        ticket = board.read_ticket(task_id)
        return {'offer': result['settings'], 'approval_request': result['approval_request'],
                'definition': {key: ticket.get(key) for key in store.INTAKE_DEFINITION_FIELDS},
                'grants_execution': False}


def _hold(gate: dict | None, waiting_id: int) -> dict | None:
    """Why the next task cannot have this checkout, for people. The gate's full account stays as `detail`."""
    problem = task_branches.holds(gate, waiting_id)
    if not problem:
        return None
    hold = {"task_id": waiting_id, "owner": gate.get("owner"), "summary": problem, "detail": problem}
    if gate.get("failed_owner"):
        owner = gate["owner"]
        hold["summary"] = (f"Task #{waiting_id} cannot start yet. Task #{owner}'s failed run left uncommitted work in "
                           f"this checkout ({gate['dirty']}), and starting another task here could mix or lose it. "
                           "That work has not been committed, discarded or moved, and no branch was switched. Decide "
                           f"Task #{owner}'s recovery below. Task #{waiting_id} stays waiting if you defer, until you "
                           "commit or move that work yourself.")
    return hold


def view(board, config: dict, live=()) -> dict:
    """What the board shows: order, eligibility, the running entry and why the queue waits or paused. Reads only."""
    qstore = QueueStore(board.workflow)
    try:
        doc = qstore.load()
    except QueueError as exc:
        return {"available": False, "state": "unreadable", "message": exc.message, "entries": [], "revision": None}
    _reconcile_settled(board, doc, live, te._now())  # in memory: shown reconciled even when not yet persisted
    _restore_serial_head(doc)
    titles = {}

    def title(task_id: int) -> str | None:
        if task_id not in titles:
            try:
                titles[task_id] = board.card(task_id).get("title")
            except store.StoreError:
                titles[task_id] = None
        return titles[task_id]

    entries = []
    for position, entry in enumerate(doc["entries"], 1):
        try:
            eligible, why = _authorized(board, config, entry["task_id"])
        except store.StoreError as exc:
            eligible, why = False, exc.message
        approval = None if eligible else _pending_execution(board, entry['task_id'], config)
        entries.append({"task_id": entry["task_id"], "title": title(entry["task_id"]), "position": position,
                        "project_hold": _project_hold(board, entry["task_id"], serial_run=bool(doc.get("serial_run"))),
                        "queued_at": entry.get("queued_at"), "eligible": eligible,
                        "eligibility": "approved" if eligible else "awaiting approval" if approval else "approval required", "reason": why,
                        "approval": approval})
    current, hold = None, None
    state, message = "idle", None
    if doc.get("current"):
        cur = copy.deepcopy(doc["current"])
        verdict, reason = _judge(board, cur, live)
        current = {"task_id": cur["task_id"], "title": title(cur["task_id"]), "workflow_id": cur.get("workflow_id"),
                   "verdict": verdict, "reason": reason}
        state = "running"
        message = {"running": f"Running Task #{cur['task_id']}" + (f" ({reason})" if reason else ""),
                   "redispatch": f"Task #{cur['task_id']}'s claim has not launched; Run next dispatches it",
                   "not_claimed": f"Task #{cur['task_id']}'s dispatch did not complete; Run next re-checks it",
                   "recoverable": f"Task #{cur['task_id']}'s execution stopped ({reason}); Run next checks recovery "
                                  "within its approved limit",
                   "succeeded": f"Task #{cur['task_id']} passed independent review ({reason}); Run next continues",
                   }.get(verdict, f"Task #{cur['task_id']} needs a decision: {reason}")
        if verdict == 'held' or (verdict == "running" and reason in map(provider_wait_message, PROVIDER_NAMES)):
            state, message = "waiting", reason
        if verdict == "succeeded" and doc.get("serial_run") == "running":
            state, message = "waiting", _serial_completion_message(cur["task_id"])
    paused = copy.deepcopy(doc.get("paused"))
    outside = None if paused or not (entries or current) else _outside_problem(board, doc, live)
    if paused:
        paused["title"] = title(paused["task_id"])
        state, message = "paused", "Paused: " + paused["reason"]
        if paused["kind"] == "serial_failure" and doc["serial_run"] == "staged":
            message = "Queue stopped: " + paused["reason"]
        if paused["kind"] == "serial_failure":
            with contextlib.suppress(store.StoreError):
                execution = serial_recovery_view(board, paused, live)
                if execution.get('continue_action') == 'investigate':
                    paused['environment_recovery'] = True
                paused['execution'] = {key: execution[key] for key in
                    ('state', 'reason', 'next_action', 'continue_action', 'approval_request_id') if key in execution}
                if execution.get('state') == 'approved_waiting' and execution.get('reason'):
                    paused['reason'] = execution['reason']
                    message = 'Paused: ' + paused['reason']
    elif outside:  # not yet recorded as a pause (its worker's exit did not reach the queue); nothing launches
        state, message = "attention", f"Needs a decision: {outside}; Run next records it and offers Continue"
    elif not current and entries:
        head = (entries[0] if doc.get("serial_run") else
                next((entry for entry in entries if entry["eligible"] and not entry.get("project_hold")), entries[0]))
        busy = slot_problem(board, live, probe_workers=False) or te.delivery_hold(board, exclude=head["task_id"])
        if head.get("project_hold"):
            state, message = "waiting", head["project_hold"]
        elif busy:
            state, message = "waiting", f"Waiting: {busy}"
        elif not head["eligible"]:
            state, message = "waiting", f"Waiting: Task #{head['task_id']} needs execution approval ({head['reason']})"
        else:
            state, message = "ready", f"Task #{head['task_id']} is approved and next; Run next starts it"
            authority = functools.partial(checkpoint_authority, board)
            from harmony import task_projects
            scoped, settings = task_projects.context(board, config, head["task_id"])
            hold = _hold(task_branches.queue_gate(scoped, settings, live, authority=authority), head["task_id"])
            if hold:
                state, message = "waiting", f"Held before Task #{head['task_id']}: {hold['detail']}"
    elif not current:
        state, message = "empty", "No tasks are queued; blocked work remains on the task board"
    can_advance = (not paused and (bool(outside) or (current is None and bool(entries) and state == "ready")
                                   or (current is not None and current["verdict"] in
                                       ("redispatch", "not_claimed", "recoverable", "succeeded", "failed",
                                        "uncertain"))))
    if current and current["verdict"] == "succeeded" and doc.get("serial_run") == "running":
        can_advance = False
    if doc.get("serial_run") == "staged" and entries:
        can_advance = can_advance and all(e["eligible"] and not e["project_hold"] for e in entries)
        if state == "ready" and can_advance:
            message = "All queued tasks are approved. Choose Start queue."
        elif state == "ready":
            state, message = "waiting", "Approve the remaining queued tasks before starting the queue."
    if doc.get("operator_pause") and not project_settings.repository_controls(board):
        state, message, can_advance = "paused", "Automatic dispatch paused by the operator; resume explicitly after review", False
    elif not current and (problem := managed_provider_problem(doc)):
        state, message, can_advance = "waiting", problem, False
    blocked = [{"task_id": e["task_id"], "title": title(e["task_id"])} for e in _serial_parked(doc)
               if not paused or e["task_id"] != paused["task_id"]]
    return {"available": True, "revision": doc["revision"], "state": state, "message": message,
            "serial_run": doc.get("serial_run"),
            "orchestration": orchestration_status(board, doc, live),
            "operator_pause": copy.deepcopy(doc.get("operator_pause")),
            "entries": entries, "current": current, "paused": paused, "blocked_entries": blocked,
            "can_advance": can_advance, "hold": hold,
            "parked": _parked_view(board, config, doc, live, title),
            "history": doc["history"][-10:], "results": _results(board, doc, entries),
            "checkpoints": copy.deepcopy(_active_grants(doc)),
            "note": ("Queued tasks run one at a time, after the current workflow, each only with its own execution "
                     "approval. Queue order is not authorization; the release gate, commit, merge and publication "
                     "stay separate.")}

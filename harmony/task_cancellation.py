"""Cooperative task cancellation: one revision-safe, idempotent service for HTTP and the CLI.

Cancel is requested on one task at the board revision the human saw. It is
cooperative and never stops a process: Harmony has no force-stop, so nothing
here kills, signals or waits for anything.

1. Request (`request_cancellation`). Under the board lock and then the task's
   ledger lock (the order every launch commit uses) the ticket records the
   barrier `lifecycle.cancellation = {state: "requested", ...}` with a
   `cancel_request` history entry, and pending approval requests are withdrawn.
   The ledger then records `cancel` and drops a pending Start intent. The
   ticket barrier is written first and holds even when the ledger cannot be
   written (a malformed ledger, a write failure). Nothing is read or settled
   before the barrier is durable. From then on kickoff, approval continuation,
   dispatch claiming, every phase commit of a running worker, automatic and
   Codex completion, activity sync, archive and restore refuse. A phase whose
   launch was already committed (`invoking`) may still run and finish: its
   real result and usage are kept, and the task is never marked complete
   because of it.

2. Finalize (`finalize_cancellation`, also retried on the board's read path).
   Under the board lock, the ledger lock and -- taken without waiting and held
   through every write -- the task's worker lock, the recorder's evidence is
   read fresh (`strict_proof`; never a snapshot taken earlier) and the
   cancellation becomes final only when every proof is positively settled:
   the worker lock is free, the runs directory exists and is readable, no
   record that may be this task's is unreadable, malformed, reserved without
   an outcome or of an unknown status, the recorder shows no live or uncertain
   run of the task, the ledger is readable and its active workflow, if any,
   has not launched, is stopped or awaits a gate, and every phase attempt is
   well formed, in a recognised settled state and -- when it ran -- confirmed
   by its own genuine recorder record (`check_record`, held to the invoker's
   persisted exit code). Anything unknown leaves it pending (unarchived) with
   the reasons. A pid or a stage is never that proof.

   Final, in this order: the ledger moves the active workflow to its history
   as `cancelled` and journals the cancellation once under its request id;
   then the ticket becomes CANCELLED and archived with a `cancel_final`
   history entry and the proof. A failed ticket write leaves it pending; the
   retry finds the journal entry for the same request id, checks the proof
   afresh and completes the ticket without a second journal entry.

The ticket, graph, attempts, evidence, usage, approvals and history are all
kept; nothing is deleted or repaired, no review, graph result or approval is
invented and a cancelled task never counts as Done. An explicit Reopen
(store) brings a cancelled task back to To Do without launching anything.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from harmony import task_execution as te

store = te.store

SETTLED_ATTEMPTS = te.SETTLED_ATTEMPTS
UNSETTLED_ATTEMPTS = te.IN_FLIGHT_ATTEMPTS
FINALIZABLE_STATES = te.QUIESCENT_STATES  # the card view's quiescent states: one list, never two
# The recorder outcome each settled (ran) attempt state must still match.
EXPECTED_KIND = {"recorded": "success", "no_verdict": "success", "failed": "failed", "refused": "refused",
                 "launch_failed": "launch_failed"}
TERMINAL_RECORD_STATUSES = (None, "launch_failed")  # None: the recorder's final record (build_record)
CLI_OUTCOMES = ("success", "error", "unknown")  # what build_record / the Codex record can say
PENDING_ACTION = ("Nothing needs to be stopped by hand: wait for the running phase to end. The board settles the "
                  "cancellation from the recorder's evidence on its next refresh. If it stays pending, open Inspect: "
                  "a missing runs directory, or an unreadable, malformed or uncertain run record, needs a person to "
                  "check it (Harmony never deletes or rewrites it).")
_TASK_PREFIX = re.compile(r"^(\d+)-")


# --------------------------------------------------------------------------
# proof readers: called inside finalize_cancellation's locks, never earlier
# --------------------------------------------------------------------------


def strict_proof(runs_dir: Path | None, *, probe=None):
    """The default proof reader: the recorder's evidence for one task, read now and failing closed.

    Returns `read(task_id, run_ids) -> {"live", "problems", "runs_dir"}`. A
    missing, unreadable or non-directory runs directory is a problem, never
    "nothing runs". Every record that is, or may be, this task's (its task id,
    a `<task>-` run id, one of the ledger's own attempt run ids, or any record
    whose owner cannot be read) must be readable, of the recorder schema and
    a complete terminal record (`record_problem`); a reserved, running,
    interrupted, unknown or incomplete record is a problem. Records are only
    read.
    """
    def read(task_id: int, run_ids=()) -> dict:
        run_ids = set(run_ids or ())
        if runs_dir is None:
            return {"live": [], "runs_dir": None, "problems": [
                "no runs directory is configured, so the recorder's evidence cannot be checked"]}
        directory = Path(runs_dir)
        if not directory.is_dir():
            what = "does not exist" if not directory.exists() else "is not a directory"
            return {"live": [], "runs_dir": None, "problems": [
                f"the runs directory {directory} {what}, so the recorder's evidence cannot be checked"]}
        try:
            paths = sorted(directory.iterdir())
        except OSError as exc:
            return {"live": [], "runs_dir": None, "problems": [
                f"the runs directory {directory} cannot be read ({type(exc).__name__}: {exc})"]}
        problems = []
        tracking = set()
        for path in paths:
            name = path.name
            if name.startswith(".") or not name.endswith(".json") or name.endswith(".stream.json"):
                continue
            stem = name[:-len(".json")]
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raw, unreadable = None, exc
            else:
                unreadable = None
            relevance = record_relevance(raw if isinstance(raw, dict) else None, stem, task_id, run_ids)
            if relevance == "other":
                continue  # confidently another task's record: nothing in it points at this task
            if unreadable is not None:
                problems.append(f"run record {name} cannot be read ({type(unreadable).__name__}); it may be this "
                                "task's evidence")
            elif not isinstance(raw, dict) or raw.get("schema") != te.recorder.SCHEMA:
                problems.append(f"run record {name} is not a recorder record of the supported schema; it may be "
                                "this task's evidence")
            elif relevance == "conflict":
                problems.append(identity_problem(raw, stem, task_id))
            else:
                # Interactive hooks observe a user's separate CLI; cancelling its
                # card detaches tracking, rather than attesting that Claude exited.
                # A managed attempt can never use this exception.
                if stem not in run_ids and _interactive_observation(raw):
                    tracking.add(stem)
                    continue
                problem = record_problem(raw, stem, task_id)
                if problem:
                    problems.append(problem)
        try:
            live = te.run_observability.live_runs(directory, task_id=str(task_id), probe=probe)
        except Exception as exc:  # noqa: BLE001 - unavailable live proof fails closed
            live = []
            problems.append(f"live recorder runs could not be read ({type(exc).__name__}: {exc})")
        live = [row for row in live if row.get('run_id') not in tracking]
        return {"live": live, "problems": problems, "runs_dir": directory,
                "detached_tracking": sorted(tracking)}
    return read


def _interactive_observation(raw):
    marker = raw.get('interactive_tracking')
    return (raw.get('role') == 'direct' and raw.get('provider') == 'claude'
            and re.fullmatch(r'claude-interactive-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:-task-[1-9][0-9]*)?', str(raw.get('run_id')))
            and isinstance(marker, dict) and type(marker.get('observed')) is int
            and marker['observed'] > 0 and te._when(raw.get('started_at')) is not None
            and raw.get('status') in (None, 'tracking'))


def _digits_hint(text: str) -> str | None:
    """The task a run of digits may mean (leading zeros dropped); a hint only, never an attribution."""
    return str(int(text)) if text.isascii() and text.isdigit() and int(text) > 0 else None


def _id_task(value: object) -> tuple[str | None, bool]:
    """(hint, canonical) of a run id's `<task>-` prefix: canonical only for a store task id (no zero padding)."""
    match = _TASK_PREFIX.match(value) if isinstance(value, str) else None
    if not match:
        return None, False
    return _digits_hint(match.group(1)), bool(store.TASK_ID_TEXT.fullmatch(match.group(1)))


def _owner(raw: dict | None) -> tuple[str, str | None]:
    """(state, task) of a record's task_id, judged by the store's canonical task-id rules.

    "absent": no task_id (a reservation, an unreadable file). "valid": exactly
    the recorder's representation of a canonical id (a string, or an integer,
    1-999999999, no sign, padding or whitespace). "invalid": anything else
    (text such as "unknown", zero, negative, padded or spaced numbers,
    floats, booleans, containers); it never attributes the record, and its
    task is only a hint when it is plainly a number for some task.
    """
    if raw is None or raw.get("task_id") is None:
        return "absent", None
    value = raw["task_id"]
    if isinstance(value, int) and not isinstance(value, bool):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        return "invalid", None
    if store.TASK_ID_TEXT.fullmatch(text):  # fullmatch: "$" alone would accept a trailing newline
        return "valid", text
    return "invalid", _digits_hint(text.strip())


def record_relevance(raw: dict | None, stem: str, task_id: int, run_ids=()) -> str:
    """Whether a record may concern this task: "other", "mine" or "conflict" (never skipped).

    Every ownership hint counts: the file name's `<task>-` prefix, the
    record's own run id (its prefix), its task id and the ledger's attempt
    run ids. A record is skipped as "other" only when no hint points at this
    task and it is attributable by canonical task ids only: its task id is a
    valid id of another task, or (with no task id, e.g. a reservation, or an
    unreadable file) its file name -- and its run id, if any -- carry a
    canonical prefix of another task. "mine": every hint agrees on this task
    and its owner is this task's canonical id (or it is this task's own
    reservation). Anything else -- contradictory hints, an invalid owner
    ("unknown", 0, -5, " 5", "05", 5.0, true, a list), a non-canonical
    prefix, an unprefixed name without an owner -- is "conflict" and fails
    closed. A non-canonical number for this task (e.g. "05") is still a hint
    that makes the record relevant. Nothing is read beyond the record.
    """
    me, run_ids = str(task_id), set(run_ids or ())
    run = raw.get("run_id") if raw is not None else None
    owner_state, owner = _owner(raw)
    (file_task, file_canonical), (run_task, run_canonical) = _id_task(stem), _id_task(run)
    points_here = (file_task == me or run_task == me or owner == me or stem in run_ids
                   or (isinstance(run, str) and run in run_ids))
    if not points_here:
        if owner_state == "valid":
            return "other"
        if (owner_state == "absent" and file_canonical
                and (run is None or (isinstance(run, str) and run_canonical))):
            return "other"  # no owner recorded (a reservation, an unreadable file): named for another task
        return "conflict"  # unattributable: it may be this task's
    if raw is None:
        return "conflict"  # unreadable, named for this task; reported as unreadable
    names_agree = (run == stem and file_task in (None, me) and run_task in (None, me)
                   and (file_task is None or file_canonical))
    if names_agree and owner_state == "valid" and owner == me:
        return "mine"
    if names_agree and owner_state == "absent" and raw.get("status") == "reserved":
        return "mine"
    return "conflict"


def identity_problem(raw: dict, stem: str, task_id: int) -> str:
    owner_state, owner = _owner(raw)
    owner_text = {"valid": owner, "absent": "no task"}.get(owner_state) or f"invalid {raw.get('task_id')!r}"
    return (f"run record {stem}.json has a conflicting or unreadable identity (file {stem!r}, run id "
            f"{raw.get('run_id')!r}, task {owner_text}) and may be Task #{task_id}'s evidence, so it cannot "
            "establish that nothing of this task runs (the record is kept as is)")


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def record_problem(raw: dict, stem: str, task_id: int) -> str | None:
    """Why one of this task's recorder records does not prove its run ended (None when it does).

    Only the shapes the recorder itself writes count as an ended run, judged
    as check_record judges an attempt's record: the final record (no status)
    from `build_record`, with its identity, start and end, and a CLI outcome
    and exit code that agree; or `launch_failed`, with its identity, start
    and error. `reserved`, `running` and `interrupted` are never final, and an
    unknown status, a missing or malformed field or an inconsistent outcome
    keeps the cancellation pending. The record is only read.
    """
    run = raw.get("run_id") if isinstance(raw.get("run_id"), str) else stem
    status = raw.get("status")
    if status == "reserved":
        return f"run {run} is reserved without a final record, so it cannot be established as stopped"
    if status in ("running", "interrupted"):
        return (f"run {run} has only a {status} record and no final record, so its end is not proven (it is kept "
                "as is; a person can check it in Inspect)")
    if status not in TERMINAL_RECORD_STATUSES:
        return f"run {run} has an unknown status {status!r}"
    missing = []
    if raw.get("run_id") != stem:
        missing.append("a run id matching its file")
    if not (isinstance(raw.get("task_id"), str) and raw["task_id"] == str(task_id)):
        missing.append("this task's id")
    if not (isinstance(raw.get("role"), str) and raw["role"].strip()):
        missing.append("a role")
    if raw.get("provider") not in ("claude", "codex"):
        missing.append("a known provider")
    started = te._when(raw.get("started_at"))
    if started is None:
        missing.append("a start time")
    if status == "launch_failed":
        if not (isinstance(raw.get("error"), str) and raw["error"].strip()):
            missing.append("the launch error")
    else:
        ended = te._when(raw.get("ended_at"))
        if ended is None:
            missing.append("an end time")
        elif started is not None and ended < started:
            missing.append("an end time not before its start")
        if not isinstance(raw.get("model"), dict):
            missing.append("its model record")
        outcome = raw.get("outcome")
        cli = outcome.get("cli") if isinstance(outcome, dict) else None
        if not isinstance(cli, dict):
            missing.append("a CLI outcome")
        else:
            value, code = cli.get("value"), cli.get("exit_code")
            if value not in CLI_OUTCOMES:
                missing.append("a known CLI outcome")
            if not _int(code):
                missing.append("the provider's exit code")
            elif (value == "success" and code != 0) or (code != 0 and value != "error"):
                missing.append(f"a CLI outcome consistent with exit code {code}")
    if missing:
        what = "final" if status is None else status
        return (f"run {run}'s {what} record lacks " + ", ".join(missing) + ", so it does not prove the run ended "
                "(the record is kept as is)")
    return None


def fixed_proof(live=(), problems=(), runs_dir: Path | None = None):
    """A proof reader with given evidence, for simulations. Still called inside the finalization locks."""
    def read(task_id: int, run_ids=()) -> dict:
        return {"live": list(live), "problems": list(problems), "runs_dir": runs_dir}
    return read


# --------------------------------------------------------------------------
# the service
# --------------------------------------------------------------------------


def _outcome(task_id: int, outcome: str, *, message: str, reasons=(), replayed: bool = False,
             ledger_note: str | None = None) -> dict:
    result = {"task_id": task_id, "outcome": outcome, "replayed": replayed, "reasons": list(reasons),
              "message": message, "limitation": store.FORCE_STOP_UNSUPPORTED}
    if outcome == "pending":
        result["action"] = PENDING_ACTION
    if ledger_note:
        result["ledger_note"] = ledger_note
    return result


def _pending(task_id: int, reasons: list) -> dict:
    return _outcome(task_id, "pending", reasons=reasons,
                    message=f"Cancellation pending for Task #{task_id}: " + "; ".join(reasons))


def request_cancellation(board, task_id: object, *, request_id: object, expected_revision: object, actor: str,
                         now: str, reason: object = None, runs_dir: Path | None = None, proof=None) -> dict:
    """Record the cancellation barrier once, then try to finalize it. Idempotent; never stops anything.

    `proof` is the reader finalization calls inside its locks (default:
    `strict_proof(runs_dir)`).
    """
    task_id = store.parse_task_id(task_id)
    if not valid_request_id(request_id):
        raise store.StoreError("request_id (8-80 letters, digits, - or _) is required for a Cancel")
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
        raise store.StoreError("expected_revision (an integer) is required")
    reason = store._clean_text(reason, "reason", limit=500) or None
    proof = proof or strict_proof(runs_dir)
    ledger_store = te.Ledger(board.workflow, task_id)
    ledger_note = None
    replayed = False
    with store._Lock(board.lock_path), ledger_store.locked():
        ticket = board.read_ticket(task_id)
        existing = store.cancellation(ticket)
        if existing is not None:
            replayed = True  # requested or final already: no second barrier, no new history
        else:
            board_state = store._normalise_board(ticket.get("board"), ticket)
            if board_state["revision"] != expected_revision:
                raise store.StaleEdit(task_id, expected_revision, board_state["revision"])
            if ticket.get("status") == "DONE":
                raise store.StoreError(f"Task #{task_id} is DONE; completed work is reopened, not cancelled",
                                       code=409)
            # A request id names one cancellation generation: one reused after a Reopen would be mistaken for
            # the earlier, already finalized one. Refused before any barrier is written.
            prior = None
            if ledger_store.path.exists() or ledger_store.path.is_symlink():
                try:
                    prior = ledger_store.load()
                except (store.StoreError, OSError, ValueError, TypeError):
                    prior = None  # the ticket's own record still shows reuse; the ledger is reported below
            if _request_used(ticket, prior, request_id):
                raise store.StoreError(f"Task #{task_id}: request id {request_id} belongs to an earlier cancellation "
                                       "of this task; send a new request id", code=409)
            lifecycle = ticket.get("lifecycle")
            if lifecycle is not None and not isinstance(lifecycle, dict):
                raise store.StoreError(f"Task #{task_id}: its lifecycle record has an unsupported shape and is not "
                                       "overwritten", code=409)
            history = board._audit(task_id, ticket)
            requests = board._requests(task_id, ticket)
            revision = expected_revision + 1
            doc = copy.deepcopy(ticket)
            withdrawn = []
            updated = copy.deepcopy(requests)
            for request in updated:
                if request.get("state") == "pending":
                    request["state"] = "withdrawn"
                    request["decision"] = {"decision": "withdrawn", "at": now, "by": actor,
                                           "reason": "the task's cancellation was requested"}
                    withdrawn.append(request.get("id"))
            if withdrawn:
                doc["approval_requests"] = updated
            doc["lifecycle"] = {**(lifecycle or {}), "cancellation": {
                "state": "requested", "request_id": request_id, "requested_at": now, "requested_by": actor,
                "reason": reason, "previous_status": ticket.get("status"),
                "previous_stage": board_state["stage"]}}
            doc["board"] = store.Board._bumped(board_state, revision, actor, now)
            doc["updated_at"] = now
            entry = {"at": now, "by": actor, "action": "cancel_request", "revision": revision,
                     "request_id": request_id, "reason": reason}
            if withdrawn:
                entry["withdrawn_approval_requests"] = withdrawn
            doc["history"] = history + [entry]
            # The ticket barrier first: it stands even if the ledger below cannot record its own.
            store._replace_atomically(board.tickets / f"{task_id}.json", doc)
            if ledger_store.path.exists() or ledger_store.path.is_symlink():
                try:
                    ledger = ledger_store.load()
                    ledger["cancel"] = {"request_id": request_id, "at": now, "by": actor}
                    if _intent_problem(ledger) is None and ledger.get("pending_intent") is not None:
                        # Only a well-formed intent is withdrawn; an unsupported one stays for finalization
                        # to report.
                        ledger["cancel"]["withdrew_intent"] = copy.deepcopy(ledger["pending_intent"])
                        ledger["pending_intent"] = None
                    ledger_store.write(ledger)
                except (store.StoreError, OSError, ValueError, TypeError, AttributeError) as exc:
                    ledger_note = (f"the execution ledger could not record the cancellation "
                                   f"({getattr(exc, 'message', exc)}); the ticket's barrier still blocks every "
                                   "further phase, dispatch and approval")
    _settle_gone_worker(board, task_id, proof, now)
    result = finalize_cancellation(board, task_id, actor=actor, now=now, proof=proof)
    result["replayed"] = replayed
    if ledger_note:
        result["ledger_note"] = ledger_note
    return result


def _settle_gone_worker(board, task_id: int, proof, now: str) -> None:
    """After the barrier: settle a gone worker's attempt from its own evidence when the proof is available.

    Never launches anything; any failure leaves the workflow as it was, and
    finalization (which reads the proof again under its locks) stays pending.
    """
    try:
        evidence = proof(task_id, ())
    except Exception:  # noqa: BLE001 - unavailable proof: nothing is settled here
        return
    if evidence.get("problems") or evidence.get("runs_dir") is None:
        return
    try:
        te.reconcile(board, task_id, evidence["runs_dir"], evidence.get("live") or [], now)
    except Exception:  # noqa: BLE001 - the guard stays; finalization reports why it is pending
        pass


# One schema with the card view (task_execution), so the first commit, every retry and the view accept
# exactly the same stored attempts, history rows and request ids.
_text = te._text
valid_request_id = te.valid_request_id
_attempt_shape_problem = te.attempt_problem


def _generation_problem(record: dict) -> str | None:
    """The ticket's stored cancellation generation, checked whether or not the task has a ledger: a full
    request id and an aware ISO time requested_at. Nothing is trimmed or repaired."""
    if record.get("malformed"):
        return "the ticket's cancellation record has an unsupported shape"
    problem = te.generation_problem(record, "the ticket's cancellation")
    return f"{problem}; the request is kept as is" if problem else None


def _attempt_reasons(active: dict, task_id: int, runs_dir: Path | None) -> list:
    """Every reason the workflow's phase attempts are not positively settled (empty only when all are)."""
    attempts = active.get("attempts")
    if not isinstance(attempts, list):
        return ["the workflow's phase attempts have an unsupported shape"]
    reasons = []
    run_ids = [a.get("run_id") for a in attempts if isinstance(a, dict)]
    duplicated = sorted({r for r in run_ids if isinstance(r, str) and run_ids.count(r) > 1})
    if duplicated:
        reasons.append(f"run id {', '.join(duplicated)} appears in more than one phase attempt")
    for index, attempt in enumerate(attempts):
        problem = _attempt_shape_problem(attempt, index, task_id)
        if problem:
            reasons.append(problem)
            continue
        state, run_id, node = attempt.get("state"), attempt.get("run_id"), attempt.get("node")
        label = f"phase {node} ({run_id})"
        if state in UNSETTLED_ATTEMPTS:
            reasons.append(f"{label} is {state}; its result is not settled from the recorder's record")
            continue
        if state not in SETTLED_ATTEMPTS:
            reasons.append(f"{label} is in an unknown state {state!r}")
            continue
        if runs_dir is None:
            reasons.append(f"{label} cannot be checked against the recorder's record")
            continue
        record_exists = any((Path(runs_dir) / f"{run_id}{s}").exists() for s in (".json", ".stream.jsonl"))
        if state == "not_launched":
            if record_exists:
                reasons.append(f"{label} is marked not launched, but the recorder has a record of it")
            continue
        if attempt.get("role") == "validator" and attempt.get("provider") == "local" and state == "recorded" \
                and not record_exists:
            continue  # Harmony's own suite run: no provider ran, so the recorder has nothing to prove
        try:
            kind, why = te.check_record(te._read_record(runs_dir, run_id), attempt, runs_dir,
                                        attempt.get("exit_code"))
        except Exception as exc:  # noqa: BLE001 - an attempt that cannot be checked fails closed
            reasons.append(f"{label} cannot be checked ({type(exc).__name__})")
            continue
        if kind != EXPECTED_KIND[state]:
            reasons.append(f"{label} is recorded as {state}, but its recorder evidence says {kind}: {why}")
    return reasons


def _ledger_reasons(ledger: dict, task_id: int, runs_dir: Path | None) -> list:
    active = ledger.get("active")
    if active is None:
        return []
    if not (isinstance(active, dict) and _text(active.get("workflow_id"))):
        return ["the execution ledger's active workflow has an unsupported shape (no workflow id); it is kept as is"]
    reasons = []
    if active.get("state") not in FINALIZABLE_STATES:
        reasons.append(f"workflow {active['workflow_id']} is {active.get('state')} and not settled")
    return reasons + _attempt_reasons(active, task_id, runs_dir)


def _run_ids(ledger: dict | None) -> set:
    active = (ledger or {}).get("active")
    attempts = active.get("attempts") if isinstance(active, dict) else None
    return {a["run_id"] for a in attempts or () if isinstance(a, dict) and isinstance(a.get("run_id"), str)} \
        if isinstance(attempts, list) else set()


def _journal(ledger: dict | None, request_id: object) -> tuple[dict | None, str | None]:
    """(entry, problem): the ledger's finalization entry for this cancellation request, if already written.

    A malformed journal, an entry without a valid request id (null, text,
    an empty or unidentified record: it could be this request's), or more
    than one entry for the request is a problem (kept as is, never repaired
    or replaced) rather than "not journaled yet".
    """
    if ledger is None or ledger.get("cancellations") is None:
        return None, None
    if not valid_request_id(request_id):
        return None, "the ticket's cancellation request has no valid request id"
    entries = ledger["cancellations"]
    if not isinstance(entries, list):
        return None, "the execution ledger's cancellation journal has an unsupported shape; it is kept as is"
    unidentified = [i + 1 for i, e in enumerate(entries)
                    if not (isinstance(e, dict) and valid_request_id(e.get("request_id")))]
    if unidentified:
        return None, (f"cancellation journal entr{'y' if len(unidentified) == 1 else 'ies'} "
                      f"{', '.join(map(str, unidentified))} cannot be identified (it may be this request's); the "
                      "journal is kept as is")
    matches = [e for e in entries if e["request_id"] == request_id]
    if len(matches) > 1:
        return None, f"the cancellation journal has {len(matches)} entries for request {request_id}; it is kept as is"
    return (matches[0] if matches else None), None


BINDING_VERSION = 3
_BINDING_KEYS = ("version", "request_id", "requested_at", "workflow_id", "attempts")


def _generation(record: dict) -> dict:
    """The explicit identity of one cancellation generation: its request id and when it was requested.

    Request ids are never reused across generations (request_cancellation
    refuses that), so this pair, not a timestamp, says which finalization a
    journal entry or history row belongs to.
    """
    return {"request_id": record.get("request_id"), "requested_at": record.get("requested_at")}


def _binding(record: dict, active: object) -> dict:
    """What a finalization checked, journaled so every retry rechecks it: the request's generation and the
    exact workflow and phase attempts it moved to history."""
    workflow = active if isinstance(active, dict) else {}
    return {"version": BINDING_VERSION, **_generation(record), "workflow_id": workflow.get("workflow_id"),
            "attempts": copy.deepcopy(workflow.get("attempts") or [])}


def _history_problem(ledger: dict, task_id: int) -> str | None:
    """A history the shared check rejects (row shape, outcome, attempts, cancellation identity, or a workflow id
    repeated in history or shared with the active workflow) is uncertain. One check for the card view, the
    first commit (so everything it accepts its retry can attribute) and the retry."""
    return te.history_problem(ledger.get("history"), task_id, ledger.get("active"))


def _intent_problem(ledger: dict) -> str | None:
    """A pending approval intent other than None or the shape Start writes is uncertain, never discarded."""
    intent = ledger.get("pending_intent")
    if intent is None or (isinstance(intent, dict) and _text(intent.get("approval_request_id"))):
        return None
    return "the execution ledger's pending approval intent has an unsupported shape; it is kept as is"


def _rows_of_request(ledger: dict, request_id: str) -> list:
    """History rows written by a finalization of this request id (any generation); needs a valid history."""
    return [h for h in ledger.get("history") or []
            if isinstance(h.get("cancellation"), dict) and h["cancellation"].get("request_id") == request_id]


def _journal_attempts(ledger: dict, journal: dict, record: dict, task_id: int) -> tuple[list, list]:
    """(attempts, problems) of a journaled finalization, every part cross-checked before it is trusted.

    The binding must be exactly the supported version with every key and the
    attempt shape the first commit accepts; it must belong to this request
    generation (the ticket's request id and requested_at), agree with the
    journal's proof about the workflow, and the ledger history must hold
    exactly what it moved there, identified by the row's cancellation
    identity: the bound workflow once, cancelled with the same attempts, or
    no row of this request for an empty binding. Anything missing, unknown or
    contradicted (an older journal entry, a reused request id, an edited
    history) stays pending; nothing is repaired.
    """
    def kept(why: str) -> tuple[list, list]:
        return [], [f"{why}; the journal and history are kept as is and the cancellation stays pending"]

    binding = journal.get("binding")
    if not isinstance(binding, dict) or any(key not in binding for key in _BINDING_KEYS):
        return kept("the cancellation journal has no usable workflow and attempt binding (it may predate it)")
    version = binding["version"]
    if type(version) is not int or version != BINDING_VERSION:
        return kept(f"the cancellation journal's binding has the unsupported version {version!r}")
    generation = te.generation_problem(binding, "the cancellation journal's bound")
    if generation:
        return kept(generation)
    request_id, requested_at = record.get("request_id"), record.get("requested_at")
    if not (binding["request_id"] == request_id and binding["requested_at"] == requested_at
            and journal.get("request_id") == request_id):
        return kept(f"the cancellation journal entry for request {request_id} belongs to an earlier cancellation of "
                    "this task")
    workflow_id, attempts = binding["workflow_id"], binding["attempts"]
    if not (workflow_id is None or _text(workflow_id)):
        return kept("the cancellation journal's bound workflow id has an unsupported shape")
    if not isinstance(attempts, list):
        return kept("the cancellation journal's bound attempts have an unsupported shape")
    shape = next((p for p in (_attempt_shape_problem(a, i, task_id) for i, a in enumerate(attempts)) if p), None)
    if shape:
        return kept(f"the cancellation journal's bound attempts have an unsupported shape ({shape})")
    if len({a["run_id"] for a in attempts}) != len(attempts):
        return kept("the cancellation journal binds one run id more than once")
    if workflow_id is None and attempts:
        return kept("the cancellation journal binds attempts without a workflow")
    finalized_at, proof = journal.get("finalized_at"), journal.get("proof")
    if not (isinstance(finalized_at, str) and finalized_at and isinstance(proof, dict) and "workflow" in proof):
        return kept("the cancellation journal lacks its finalization time or proof")
    proved = proof["workflow"]
    if proved is None:
        proved_id = None
    elif isinstance(proved, dict) and isinstance(proved.get("workflow_id"), str) and proved["workflow_id"]:
        proved_id = proved["workflow_id"]
    else:
        return kept("the cancellation journal's proof names its workflow in an unsupported shape")
    if proved_id != workflow_id:
        return kept(f"the cancellation journal's proof names workflow {proved_id} but its binding names "
                    f"{workflow_id}")
    history_problem = _history_problem(ledger, task_id)
    if history_problem:
        return attempts, [history_problem]
    # History rows are attributed by their explicit cancellation identity, never by a shared timestamp.
    mine = _rows_of_request(ledger, request_id)
    if any(h["cancellation"] != _generation(record) for h in mine):
        return kept(f"the ledger history holds a finalization of request {request_id} from another generation")
    if workflow_id is None:
        if mine:
            names = ", ".join(str(h.get("workflow_id")) for h in mine)
            return kept(f"the ledger history holds workflow {names} cancelled by this request, but the journal "
                        "binds none")
        return [], []
    same = [h for h in ledger.get("history") or [] if h.get("workflow_id") == workflow_id]
    if not (len(mine) == 1 and len(same) == 1 and same[0] is mine[0] and mine[0].get("outcome") == "cancelled"):
        return attempts, [f"the ledger history does not hold workflow {workflow_id} exactly once as cancelled by this "
                          "request"]
    if same[0].get("attempts") != attempts:
        return attempts, [f"the ledger history's attempts of workflow {workflow_id} differ from the ones this "
                          "cancellation finalized"]
    return attempts, []


def _request_used(ticket: dict, ledger: dict | None, request_id: str) -> bool:
    """Whether an earlier cancellation generation of this task already used this request id."""
    life = ticket.get("lifecycle") if isinstance(ticket.get("lifecycle"), dict) else {}
    earlier = life.get("previous_cancellations")
    seen = [e for e in (earlier if isinstance(earlier, list) else []) if isinstance(e, dict)]
    history = ticket.get("history")
    seen += [e for e in (history if isinstance(history, list) else [])
             if isinstance(e, dict) and str(e.get("action", "")).startswith("cancel")]
    journal = (ledger or {}).get("cancellations")
    seen += [e for e in (journal if isinstance(journal, list) else []) if isinstance(e, dict)]
    return any(e.get("request_id") == request_id for e in seen)


def finalize_cancellation(board, task_id: object, *, actor: str, now: str, proof) -> dict:
    """Make a requested cancellation final once nothing of the task can still run; else report it pending.

    Locks: board, ledger, then the worker lock without waiting, held through
    every write so no worker can take the task in between. `proof` is called
    here, inside the locks; there is no default evidence.
    """
    task_id = store.parse_task_id(task_id)
    ledger_store = te.Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ledger_store.locked():
        ticket = board.read_ticket(task_id)
        record = store.cancellation(ticket)
        if record is None:
            raise store.StoreError(f"Task #{task_id} has no cancellation request", code=409)
        if record["state"] == "cancelled":
            return _outcome(task_id, "cancelled", replayed=True,
                            message=f"Task #{task_id} is already cancelled; nothing changed")
        held = te._worker_lock(board.workflow, task_id)
        try:
            reasons = []
            # The stored generation first, for every task alike (with or without a ledger).
            generation_problem = _generation_problem(record)
            if generation_problem:
                reasons.append(generation_problem)
            if held is None:
                reasons.append("a workflow worker or recorder of this task is still alive (its worker lock is held)")
            ledger, ledger_problem = None, None
            if ledger_store.path.exists() or ledger_store.path.is_symlink():
                try:
                    ledger = ledger_store.load()
                except store.StoreError as exc:
                    ledger_problem = exc.message + "; the cancellation stays pending until it is repaired"
                except (OSError, ValueError, TypeError) as exc:
                    ledger_problem = f"the execution ledger cannot be read ({type(exc).__name__})"
            request_id = record.get("request_id")
            # The shared history check (rows, attempts, generations, workflow identity against the active one),
            # for every loaded ledger: the first commit accepts only what its retry can attribute.
            history_problem = _history_problem(ledger, task_id) if ledger is not None else None
            # A retry after a failed ticket write finds the request's journal entry. The attempts that entry
            # finalized have moved to the ledger history; its binding keeps them, so they are rechecked here
            # (identity, outcome and exit code via check_record) and their run ids stay ownership hints.
            journal, journal_problem, bound = None, None, []
            if ledger is not None and generation_problem is None:
                journal, journal_problem = _journal(ledger, request_id)
                if journal_problem:
                    reasons.append(journal_problem)
                elif journal is not None:
                    bound, binding_problems = _journal_attempts(ledger, journal, record, task_id)
                    reasons += binding_problems
                    active = ledger.get("active")
                    if active is not None:
                        # Finalized already, yet a workflow is active again: it is never archived under the
                        # earlier proof, and the ledger is left as it is.
                        name = active.get("workflow_id") if isinstance(active, dict) else None
                        reasons.append(f"workflow {name or '(unidentified)'} is active after this cancellation was "
                                       "finalized in the ledger; it is not cancelled under the earlier proof")
                elif history_problem is None and _rows_of_request(ledger, request_id):
                    # This request already moved a workflow to history, but its journal entry is gone:
                    # finalizing again would bind nothing and drop that workflow's attempts.
                    reasons.append(f"the ledger history holds a workflow cancelled by request {request_id}, but "
                                   "the cancellation journal has no entry for it; both are kept as is")
            hints = _run_ids(ledger) | {a["run_id"] for a in bound
                                        if isinstance(a, dict) and isinstance(a.get("run_id"), str)}
            try:
                evidence = proof(task_id, hints)
            except Exception as exc:  # noqa: BLE001 - unavailable proof fails closed
                evidence = {"live": [], "runs_dir": None,
                            "problems": [f"the recorder's evidence could not be read ({type(exc).__name__})"]}
            reasons += list(evidence.get("problems") or [])
            activity = te.task_activity(evidence.get("live") or [], task_id)
            if activity:
                reasons.append(te._activity_problem(activity))
            if ledger_problem:
                reasons.append(ledger_problem)
            elif ledger is not None:
                if history_problem and history_problem not in reasons:  # a retry's binding check may name it
                    reasons.append(history_problem)
                reasons += _ledger_reasons(ledger, task_id, evidence.get("runs_dir"))
                intent_problem = _intent_problem(ledger)
                if intent_problem:
                    reasons.append(intent_problem)
                if journal is not None and bound:
                    reasons += _attempt_reasons({"attempts": bound}, task_id, evidence.get("runs_dir"))
            if reasons:
                return _pending(task_id, reasons)
            fresh = {"worker_lock": "free", "recorder_activity": "none", "checked_at": now}
            if evidence.get('detached_tracking'):
                fresh['detached_interactive_tracking'] = evidence['detached_tracking']
                fresh['tracking_scope'] = 'Card tracking detached; no Claude process exit or CLI outcome asserted'
            if journal is not None:
                # A retry after a failed ticket write: the same request's journal entry, checked afresh.
                proof_record = {**store._dict(journal.get("proof")), **fresh}
            elif ledger is not None:
                active = ledger.get("active")
                proof_record = {**fresh, "workflow": ({"workflow_id": active.get("workflow_id"),
                                                       "state": active.get("state")}
                                                      if active is not None else None)}
                binding = _binding(record, active)
                te._finish(ledger, "cancelled", "the task was cancelled; nothing of this workflow runs", now)
                if active is not None:
                    # The new history row names the cancellation generation that ended it (older rows are
                    # left as written).
                    ledger["history"][-1]["cancellation"] = _generation(record)
                cancel = ledger.pop("cancel", None)
                ledger["cancellations"] = (ledger.get("cancellations") or []) + [{
                    **store._dict(cancel), "request_id": request_id, "finalized_at": now, "proof": proof_record,
                    "binding": binding}]
                ledger["pending_intent"] = None
                try:
                    ledger_store.write(ledger)
                except (store.StoreError, OSError, ValueError) as exc:
                    return _pending(task_id, [f"the execution ledger could not be written "
                                              f"({getattr(exc, 'message', exc)}); nothing was finalized"])
            else:
                proof_record = {**fresh, "workflow": None}
            board_state = store._normalise_board(ticket.get("board"), ticket)
            revision = board_state["revision"] + 1
            doc = copy.deepcopy(ticket)
            final = {**record, "state": "cancelled", "finalized_at": now, "proof": proof_record}
            doc["lifecycle"] = {**doc["lifecycle"], "cancellation": final}
            doc["status"] = store.CANCELLED
            new_board = store.Board._bumped(board_state, revision, actor, now)
            new_board["archived"] = True
            doc["board"] = new_board
            doc["updated_at"] = now
            doc["history"] = board._audit(task_id, ticket) + [{
                "at": now, "by": actor, "action": "cancel_final", "revision": revision,
                "request_id": request_id,
                "changes": {"status": {"from": ticket.get("status"), "to": store.CANCELLED},
                            "board.archived": {"from": board_state.get("archived"), "to": True}},
                "proof": proof_record}]
            try:
                store._replace_atomically(board.tickets / f"{task_id}.json", doc)
            except (store.StoreError, OSError, ValueError) as exc:
                return _pending(task_id, [f"the ticket could not be written ({getattr(exc, 'message', exc)}); "
                                          "the cancellation stays requested and the next attempt completes it"])
        finally:
            if held is not None:
                held.close()
    return _outcome(task_id, "cancelled", message=f"Task #{task_id} cancelled and archived. Its history, graph, "
                    "attempts, evidence and approvals are kept; it does not count as Done.")


def settle_on_read(board, task_id: int, *, runs_dir: Path | None, actor: str, now: str, proof=None) -> dict | None:
    """The board read path's retry of a pending cancellation; None when the task has none pending."""
    try:
        record = store.cancellation(board.read_ticket(task_id))
    except store.StoreError:
        return None
    if record is None or record["state"] != "requested":
        return None
    proof = proof or strict_proof(runs_dir)
    _settle_gone_worker(board, task_id, proof, now)
    try:
        return finalize_cancellation(board, task_id, actor=actor, now=now, proof=proof)
    except (store.StoreError, OSError, ValueError) as exc:
        message = getattr(exc, "message", str(exc))
        return _pending(task_id, [message])

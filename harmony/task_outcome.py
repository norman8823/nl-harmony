"""A stopped workflow's account for people: what happened, what the reviewers found, what remains and what to do.

Everything is derived from what the work already recorded: the execution ledger, the task graph, the review and
validation evidence and the ticket's approval requests. `account` reads only. A finding is only ever a reviewer's own
recorded text; when it cannot be read the account says so instead of filling the gap, and a check that failed, was
skipped or was not collected stays visible as what it is.

`prepare` is the one write: it asks `task_continuation.request` for the existing request-only offer, with its remaining
scope and evidence taken from the recorded findings and its validation from the task's effective settings. It grants
nothing. Only the existing task_execute decision on that exact offer can start anything, under the existing guards.

`evidence` gives the page the recorded evidence of this account. A client names one of the account's own items, never
a path; only files under this task's execution records and its own graph can be returned.
"""
from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import json
from pathlib import Path

from harmony import task_continuation
from harmony import task_evidence
from harmony import task_execution as te

store = te.store

ENDED = ("failed", "review_failed", "launch_failed")  # how a stopped workflow reads in history
GUARDED = ("stopped", "recovery_required")  # a stopped workflow that keeps its claim
STATES = ENDED + GUARDED
MAX_EVIDENCE_BYTES = 64 * 1024
MAX_SCOPE = 4000

NO_TIME_LIMIT = "Harmony sets no clock limit on these runs; they end when each phase ends."
NO_SPEND_LIMIT = "Harmony sets no spend limit on these runs. They use your configured provider accounts at their usual rates."
NOT_CHANGED = ("The exhausted workflow, its graph, limits and findings stay on record. Nothing is committed, merged, "
               "pushed or deployed. Completion follows the approved completion policy.")


def _workflow(ledger: dict) -> tuple[dict | None, str | None]:
    """The workflow whose stop this task is resting on, and how it stopped."""
    active = ledger.get("active")
    if active is not None:
        state = active.get("state") if isinstance(active, dict) else None
        return (active, state) if state in GUARDED else (None, None)
    history = ledger.get("history") or []
    last = history[-1] if history else None
    if isinstance(last, dict) and last.get("outcome") in ENDED:
        return last, last["outcome"]
    return None, None


def _rounds(board, graph: dict | None) -> list[dict]:
    """Every completed review round, with its evidence's own words. Unreadable evidence has no words."""
    rounds = []
    for node in (graph or {}).get("nodes", []):
        if node["type"] != "review" or node["state"] != "completed":
            continue
        doc, ref = None, None
        for candidate in reversed(te.task_graph.own_review_refs(graph, node)):
            ref = candidate
            with contextlib.suppress(OSError, ValueError):
                doc = json.loads((Path(board.project_root) / candidate).read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                break
            doc = None
        summary = doc.get("summary") if doc else None
        rounds.append({"node": node["id"], "outcome": node["outcome"], "run_id": (node.get("run_ids") or [None])[-1],
                       "source": "validation" if doc and doc.get("source") == "validation" else "review",
                       "summary": summary if isinstance(summary, str) and summary.strip() else None,
                       "at": doc.get("at") if doc else node.get("completed_at"), "ref": ref,
                       "evidence": f"review/{node['id']}" if ref else None})
    return rounds


def _public(round_: dict) -> dict:
    return {key: round_[key] for key in ("node", "outcome", "run_id", "source", "summary", "at", "evidence")}


def _findings(rounds: list[dict], graph: dict | None, graph_problem: str | None) -> dict:
    if graph is None:
        return {"state": "unavailable", "outstanding": [], "earlier": [],
                "note": f"The task graph cannot be read ({graph_problem or 'it is missing'}), so no findings are shown."}
    last = rounds[-1] if rounds else None
    if last is None:
        return {"state": "none", "outstanding": [], "earlier": [], "note": "No review ran before this workflow stopped."}
    earlier = [_public(r) for r in rounds[:-1]]
    if last["outcome"] == "pass":
        return {"state": "none", "outstanding": [], "earlier": earlier,
                "note": "The latest review passed; it recorded no outstanding findings."}
    if last["summary"] is None:
        return {"state": "unavailable", "outstanding": [_public(last)], "earlier": earlier,
                "note": f"{last['node']} failed, but its findings cannot be read from its evidence. None are shown "
                        "in their place."}
    return {"state": "recorded", "outstanding": [_public(last)], "earlier": earlier, "note": None}


def _validation(row: dict, ledger: dict, fingerprint, runtime=None, *, project_root=None) -> dict:
    checks = task_evidence.account(row.get("evidence_plan"), ledger.get("validation_evidence"), fingerprint, runtime,
                                   project_root=project_root, settings=row.get("settings") or {})
    states = [c["state"] for c in checks]
    rows = [{**c, "evidence": f"check/{c['id']}" if c.get("log") else None} for c in checks]
    if not checks:
        return {"state": "not_collected", "checks": [], "passed": 0, "total": 0,
                "text": "Harmony recorded no required checks for this workflow, so no pass is implied."}
    passed = states.count("passed")
    total = len(checks)
    failed, missing, stale = states.count("failed"), states.count("missing"), states.count("stale")
    state = "failed" if failed else "incomplete" if missing or stale else "passed"
    parts = [f"{passed} of {total} required checks passed on this checkout"]
    parts += [f"{count} {label}" for count, label in ((failed, "failed"), (missing, "not run or skipped"),
                                                      (stale, "passed only on an earlier checkout or runtime")) if count]
    return {"state": state, "checks": rows, "passed": passed, "total": total, "text": "; ".join(parts) + "."}


def _remaining(findings: dict, validation: dict, graph: dict | None, ticket: dict) -> list[str]:
    remaining = []
    if findings["outstanding"]:
        node = findings["outstanding"][0]["node"]
        remaining.append(f"Resolve what {node} recorded, then pass a new independent review.")
    if validation["state"] in ("failed", "incomplete"):
        remaining.append("Get every required check passing on the final checkout: " + validation["text"])
    elif validation["state"] == "not_collected":
        remaining.append("Collect validation for the final result; none is recorded for this workflow.")
    pending = [n["id"] for n in (graph or {}).get("nodes", []) if n["state"] in ("pending", "blocked", "failed", "running")
               and n["type"] != "release"]
    if pending:
        remaining.append("Phases that did not finish: " + ", ".join(pending) + ".")
    criteria = ticket.get("acceptance_criteria")
    if isinstance(criteria, list) and criteria:
        remaining.append(f"The task's {len(criteria)} acceptance criteria require passing validation and independent review."
                         + (" Final human acceptance was explicitly requested." if store.human_acceptance_required(ticket)
                            else " Passing them completes the task automatically."))
    return remaining


def _summary(state: str, row: dict, graph: dict | None, rounds: list[dict]) -> tuple[str, str]:
    """(what happened, why progression stopped) in plain words; the recorded reason stays beside them."""
    workflow, reason = row.get("workflow_id"), row.get("reason") or "no reason was recorded"
    if state == "review_failed":
        ceiling = ((graph or {}).get("config") or {}).get("correction_ceiling")
        limit = f"its limit of {ceiling} automatic correction{'' if ceiling == 1 else 's'}" if ceiling is not None \
            else "its automatic correction limit"
        last = rounds[-1] if rounds else None
        if te.decision_escalated(row):
            return (f"Workflow {workflow} stopped: {last['node'] if last else 'the last review'} asked for a scope or "
                    f"permission decision, and {limit} is used up. Only a human can decide it.", reason)
        if te.no_progress(row):
            return (f"Workflow {workflow} stopped: {last['node'] if last else 'the last review'} repeated the same "
                    "finding on an unchanged checkout, so Harmony diagnosed it instead of spending more corrections.",
                    reason)
        if te.claim_refuted(row):
            return (f"Workflow {workflow} stopped: every code finding of {last['node'] if last else 'the last review'} "
                    "is contradicted by Harmony's current passing evidence, so no correction was spent on it. A human "
                    "decides whether the review or the evidence stands.", reason)
        if last and last["source"] == "validation":
            return (f"Workflow {workflow} stopped: required validation still failed after {limit}. No reviewer judged "
                    "the last attempt.",
                    f"The last attempt failed validation at {last['node']} and {limit} is used up. Harmony never adds "
                    "correction rounds by itself, so it stopped instead of spending more.")
        count = sum(r["source"] == "review" and r["outcome"] == "fail" for r in rounds)
        at = f" at {last['node']}" if last else ""
        return (f"Workflow {workflow} did not pass independent review: {count} review{'' if count == 1 else 's'} "
                f"failed and {limit} is used up.",
                f"The last review failed{at} and {limit} is used up. Harmony never adds correction rounds by itself, "
                "so it stopped instead of spending more.")
    if state == "launch_failed":
        return f"A phase of workflow {workflow} could not be launched.", reason
    if state == "failed":
        return f"Workflow {workflow} ended on a failure before it finished.", reason
    if state == "stopped":
        return f"Workflow {workflow} stopped before its next phase.", reason
    return f"Harmony cannot establish how workflow {workflow} ended, so it holds the task.", reason


def _latest_offer(board, task_id: int, ticket: dict, workflow_id: str) -> dict | None:
    latest = None
    for request in board._requests(task_id, ticket):
        offer = store._dict(request.get("execution_offer")).get("continuation")
        if (isinstance(offer, dict) and not offer.get("kind") and offer.get("previous_workflow") == workflow_id
                and request.get("state") != "superseded"):
            latest = request
    return latest


def _terms(request: dict) -> dict:
    """What authorizing this exact offer covers, from the offer itself."""
    offer = store._dict(request.get("execution_offer"))
    continuation = store._dict(offer.get("continuation"))
    roles = store._dict(offer.get("roles"))
    limits = offer.get("unattended")
    validation = store._dict(offer.get("validation"))
    return {"request_id": request.get("id"), "binding_token": request.get("binding_token"),
            "gate_id": request.get("gate_id"), "execution_sha": offer.get("execution_sha"),
            "previous_workflow": continuation.get("previous_workflow"), "scope": continuation.get("scope"),
            # The exact escalated review this approval also decides (the offer names it before anyone approves).
            "resolves_decision": copy.deepcopy(continuation.get("resolves_decision") or offer.get("resolves_decision")),
            "evidence": sorted(store._dict(continuation.get("evidence"))),
            "roles": {role: copy.deepcopy(roles.get(role)) for role in ("writer", "reviewer", "correction")},
            "runs": ("Existing implementation adopted; " if offer.get("adopted_implementation") else "One writer run; ")
                    + "required validation, independent review and up to " + str(offer.get("correction_ceiling", 0)) + " corrections in this graph; budgeted follow-through retains the approved limits and no-progress guard.",
            "correction_ceiling": offer.get("correction_ceiling"), "validation": list(validation.get("commands") or []),
            "retries": ("Without asking again, up to {validation_retries} validation and {recovery_retries} recovery "
                        "retries, as already approved for this project.").format(**limits) if isinstance(limits, dict)
            else "No unattended retries: a failed phase stops and asks.",
            "time": (str(offer["budget"]["max_minutes"]) + " provider minutes in this grant; "
                     + str((offer.get("budget_terms") or {}).get("additional_allowance", {}).get("max_minutes", offer["budget"]["max_minutes"]))
                     + " additional provider minutes. Phase admission limit, not hard runtime termination."
                     if (offer.get("budget") or {}).get("max_minutes") is not None else NO_TIME_LIMIT),
            "spend": (str(offer["budget"]["max_usd"]) + " estimated USD grant limit" if (offer.get("budget") or {}).get("max_usd") is not None else NO_SPEND_LIMIT),
            "activation_terms": offer.get("activation_terms"), "budget_terms": copy.deepcopy(offer.get("budget_terms")),
            "unchanged": NOT_CHANGED}


def environment_recovery(board, task_id: int, ticket: dict, ledger: dict) -> dict | None:
    """Bind automatic recovery to the exact stopped claim and approval."""
    active = ledger.get("active") or {}
    approval = (active.get("authorization") or {}).get("approval_request_id")
    if (active.get("state") != "stopped" or not approval or not active.get("execution_sha")
            or ledger.get("pending_intent") or ledger.get("cancel") or store.cancellation_problem(ticket)
            or te._consent_problems(ticket, active)):
        return None
    from . import task_validation_amendment
    if task_validation_amendment.budget_proposal(ticket) and te.held_decision(board, task_id, active):
        return None  # Rechecking the environment cannot grant a scope or time amendment.
    hold = te._environment_hold(board, task_id, active)
    if not hold or (not active.get("evidence_plan", {}).get("checks") and hold.get("boundary") != "worker_readiness"):
        return None
    resolution = {"workflow_id": active["workflow_id"], "approval_request_id": approval,
                  "execution_sha": active["execution_sha"], "decision_sha": te._digest(hold),
                  "stop_sha": te.recovery_stop_sha(active)}
    revision = store._normalise_board(ticket.get("board"), ticket)["revision"]
    time_offer = {}
    cap = (te.effective_budget(active) or {}).get('max_minutes')
    offered_minutes = 90
    if cap and cap < offered_minutes and te._time_estimate_review(active, hold, board.graph_raw(task_id)):
        time_offer = {'provider_time_offer': {'base_minutes': cap, 'total_minutes': offered_minutes,
                                   'execution_sha': active['execution_sha'], 'stop_sha': resolution['stop_sha']}}
    return {**time_offer, "state": "environment_recovery", "workflow_id": active["workflow_id"], "expected_revision": revision,
            "binding": te._digest({"task_id": task_id, "revision": revision, **resolution}), "resolution": resolution}


def _offer(board, config: dict, task_id: int, ticket: dict, ledger: dict, row: dict, state: str, graph: dict | None,
           live) -> dict:
    """Where the recovery decision stands: can be prepared, pending, stale, approved and waiting, or not available."""
    if state != "review_failed":
        if state == "stopped" and (recovery := environment_recovery(board, task_id, ticket, ledger)):
            return {k: v for k, v in recovery.items() if k != "resolution"}
        from harmony import task_queue  # the queue shows this account; imported here only
        try:
            entry = next((e for e in task_queue.QueueStore(board.workflow).load().get("parked", [])
                          if e["task_id"] == task_id), None)
            runnable = entry is not None and task_queue.run_again_problem(board, task_id, entry) is None
        except store.StoreError:  # an unreadable queue offers nothing from it
            runnable = False
        if runnable:
            return {"state": "run_again", "run_again": True,
                    "reason": "A bounded continuation only follows an exhausted review. This failed run can be queued "
                              "again; applicable consent is reused and any missing authorization is explained before dispatch."}
        return {"state": "not_available", "reason": "A bounded continuation only follows an exhausted review."}
    workflow_id = row["workflow_id"]
    request = _latest_offer(board, task_id, ticket, workflow_id)
    intent = store._dict(ledger.get("pending_intent"))
    decided = None
    if request is not None:
        request_state = request.get("state")
        revision = store._normalise_board(ticket.get("board"), ticket)["revision"]
        if request_state == "pending":
            holds = store.binding_holds(request.get("binding"), ticket, revision, board.graph_raw(task_id),
                                       action="task_execute")
            if holds and intent.get("approval_request_id") == request.get("id"):
                return {"state": "pending", **_terms(request), "held": _held(board, config, task_id, live)}
            decided = {"state": "stale", "request_id": request.get("id"),
                       "text": "The earlier offer no longer matches this task, so it cannot be decided. Prepare a "
                               "new one."}
        elif request_state == "approved" and intent.get("approval_request_id") == request.get("id"):
            return {"state": "approved", **_terms(request), "held": _held(board, config, task_id, live)}
        elif request_state in ("deferred", "changes_requested"):
            decision = store._dict(request.get("decision"))
            label = "deferred" if request_state == "deferred" else "sent back with requested changes"
            decided = {"state": request_state, "request_id": request.get("id"), "at": decision.get("at"),
                       "note": decision.get("note"),
                       "text": f"The last offer was {label}. Nothing started and the task stays blocked."}
    problem = task_continuation.offer_problem(board, config, task_id, ticket, ledger, graph)
    if problem:
        return {"state": "not_available", "reason": problem, "decided": decided}
    return {"state": "can_prepare", "decided": decided, "expected_revision": store._normalise_board(
        ticket.get("board"), ticket)["revision"]}


def _held(board, config: dict, task_id: int, live) -> str | None:
    """Why this checkout could not take the continuation right now. Reads only; the real check runs at activation."""
    from harmony import task_branches
    try:
        return (task_continuation.admission_problem(board, task_id, live)
                or task_branches.start_problem(board, config, task_id, live))
    except store.StoreError as exc:
        return exc.message


def _recommended(state: str, row: dict, offer: dict) -> str:
    if offer["state"] == "environment_recovery":
        return "Continue lets Harmony investigate the blocker and verify recovery under the existing approval."
    kind = offer["state"]
    if kind == "pending":
        return ("Read the offer and choose Authorize continuation to run it, or Defer to keep the task blocked. "
                "Nothing has started." + (f" If you authorize now it will wait: {offer['held']}." if offer.get("held") else ""))
    if kind == "approved":
        return ("You authorized this continuation, but it has not started: " + offer["held"] + ". Clear that, then "
                "choose Start authorized continuation." if offer.get("held")
                else "You authorized this continuation and the checkout is free. Choose Start authorized continuation.")
    if kind == "can_prepare":
        return ("Prepare a bounded continuation offer to see exactly what it would run. Preparing grants nothing and "
                "starts nothing; until you authorize it the task stays blocked.")
    if state == "review_failed":
        return "No continuation can be offered yet: " + offer["reason"] + ". Resolve that, then reload this page."
    if state in ("launch_failed", "failed") and offer.get("run_again"):
        return (("Fix the launch problem above, then choose Run again" if state == "launch_failed" else
                 "Read the reason above. If the work should run again, choose Run again")
                + ": the task returns to the queue, reuses applicable consent, and explains any additional "
                  "authorization it needs. Required checks run or reuse fresh passing evidence before review. "
                  "The failed run and its consumed limits stay on record.")
    if state == "launch_failed":
        return "Fix the launch problem above, then move the card to To Do and Start it. Start re-checks everything."
    if state == "failed":
        return "Read the reason above, then move the card to To Do and Start it if the work should run again."
    if state == "recovery_required":
        return "Check the run evidence below before doing anything else. Nothing restarts by itself."
    if row.get("interruption"):
        return ("Choose Continue for this task. Harmony rechecks ownership, Stop, retained authority and remaining "
                "budget before resuming its unfinished phase. General queue dispatch stays as configured.")
    return ("Resolve the recorded blocker, then choose Continue for this task. Harmony rechecks the existing "
            "authority, Stop, environment and remaining budget; changed scope or permissions need their own "
            "approval. General queue dispatch stays as configured.")


def _evidence_items(rounds: list[dict], validation: dict, row: dict) -> list[dict]:
    items = [{"id": r["evidence"], "label": f"Full record of {r['node']} ({r['outcome']})"}
             for r in reversed(rounds) if r["evidence"]]
    items += [{"id": c["evidence"], "label": f"Output of {c['id']} ({c['state']})"}
              for c in validation["checks"] if c["evidence"]]
    items.append({"id": "graph", "label": f"Workflow {row.get('workflow_id')} phase record"})
    return items


def account(board, config: dict, task_id: object, *, live=(), fingerprint=None) -> dict | None:
    """This task's stopped-run account, or None when it is not resting on a stopped workflow. Reads only."""
    task_id = store.parse_task_id(task_id)
    ledger_store = te.Ledger(board.workflow, task_id)
    if not ledger_store.path.exists():
        return None
    ledger = ledger_store.load()
    row, state = _workflow(ledger)
    if row is None:
        return None
    from harmony import task_projects

    previous_root = board.project_root
    board, config = task_projects.context(board, config, task_id)
    if board.project_root != previous_root:
        fingerprint = lambda: task_evidence.FINGERPRINT(board.project_root)
    ticket = board.read_ticket(task_id)
    if ticket.get("status") in ("DONE", "CANCELLED") or store.cancellation_problem(ticket):
        return None
    graph, problem = te._load_graph(board, task_id)
    if graph is not None and row.get("graph_created_at") not in (None, graph.get("created_at")):
        graph, problem = None, f"it is no longer the graph of workflow {row.get('workflow_id')}"
    if fingerprint is None:
        fingerprint = functools.cache(lambda: task_evidence.FINGERPRINT(Path(board.project_root)))
    rounds = _rounds(board, graph)
    findings = _findings(rounds, graph, problem)
    runtime = functools.cache(lambda: task_evidence.RUNTIME(Path(board.project_root), row.get("settings") or {}))
    validation = _validation(row, ledger, fingerprint, runtime, project_root=board.project_root)
    offer = _offer(board, config, task_id, ticket, ledger, row, state, graph, live)
    summary, why = _summary(state, row, graph, rounds)
    return {"task_id": task_id, "workflow_id": row.get("workflow_id"), "state": state,
            "label": te.outcome_label(row, state), "summary": summary, "why": why, "reason": row.get("reason"),
            "findings": findings, "validation": validation, "remaining": _remaining(findings, validation, graph, ticket),
            "recommended": _recommended(state, row, offer), "offer": offer,
            "evidence": _evidence_items(rounds, validation, row)}


# --------------------------------------------------------------------------
# preparing the offer (request only)
# --------------------------------------------------------------------------


def _scope(rounds: list[dict]) -> str:
    last = rounds[-1]
    what = "the validation failure" if last["source"] == "validation" else "the findings"
    prefix = f"Resolve {what} recorded by {last['node']}, and only those: "
    return (prefix + last["summary"])[:MAX_SCOPE]


def prepare(board, config: dict, task_id: object, *, expected_revision: object, actor: str, now: str, live=(), additional_budget=None, run_only=None) -> dict:
    """Prepare through the same transition planner as chat, CLI, queue and Start."""
    from . import task_transition, task_projects
    task_id = store.parse_task_id(task_id)
    board, config = task_projects.context(board, config, task_id)
    return task_transition.prepare(board, config, task_id, expected_revision=expected_revision,
                                   actor=actor, now=now, live=live, additional_budget=additional_budget, run_only=run_only)


# --------------------------------------------------------------------------
# recorded evidence for the page
# --------------------------------------------------------------------------


def _confined(board, ref: object, root: Path) -> Path:
    """The file a recorded reference names, only when it is inside `root`; symlinks do not lead out."""
    path = (Path(board.project_root) / str(ref or "")).resolve()
    if not (path.is_file() and path.is_relative_to(root.resolve())):
        raise OSError("it is not a record of this task")
    return path


def _read_tail(path: Path) -> tuple[str, bool]:
    with path.open("rb") as handle:
        size = handle.seek(0, 2)
        handle.seek(max(0, size - MAX_EVIDENCE_BYTES))
        return handle.read().decode("utf-8", "replace"), size > MAX_EVIDENCE_BYTES


def _review_text(path: Path, runs_dir: Path | None) -> str:
    doc = json.loads(path.read_text(encoding="utf-8"))
    parts = [f"Verdict: {doc.get('verdict')}", f"Run: {doc.get('run_id')}", f"Recorded: {doc.get('at')}", "",
             str(doc.get("summary") or "No summary was recorded.")]
    stream = Path(runs_dir) / f"{doc.get('run_id')}.stream.jsonl" if runs_dir and doc.get("run_id") else None
    if stream is not None and stream.is_file() and doc.get("stream_sha256"):
        if hashlib.sha256(stream.read_bytes()).hexdigest() == doc["stream_sha256"]:
            final = te.final_text(stream)
            if final and final.strip() != str(doc.get("summary") or "").strip():
                parts += ["", "The reviewer's full final message:", "", final]
        else:
            parts += ["", "The captured run no longer matches this record, so its full message is not shown."]
    return "\n".join(parts)


def evidence(board, config: dict, task_id: object, item: object, *, runs_dir: Path | None = None, live=()) -> dict:
    """One evidence item of the task's current account: {id, label, text, truncated}. 404 for anything else."""
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    found = account(board, config, task_id, live=live)
    listed = {e["id"]: e for e in (found or {}).get("evidence", [])}
    if item not in listed:
        raise store.StoreError(f"Task #{task_id} has no such evidence item", code=404)
    executions = Path(board.workflow) / "executions" / str(task_id)
    text, truncated = "", False
    try:
        if item == "graph":
            text, truncated = _read_tail(Path(board.workflow) / "graphs" / f"{task_id}.json")
        elif item.startswith("review/"):
            graph, _ = te._load_graph(board, task_id)
            node_id = item.split("/", 1)[1]
            ref = next(r["ref"] for r in _rounds(board, graph) if r["node"] == node_id)
            text = _review_text(_confined(board, ref, executions), runs_dir)
            truncated = len(text.encode("utf-8")) > MAX_EVIDENCE_BYTES
            text = text[-MAX_EVIDENCE_BYTES:]
        else:
            check_id = item.split("/", 1)[1]
            check = next(c for c in found["validation"]["checks"] if c["id"] == check_id)
            text, truncated = _read_tail(_confined(board, check["log"], executions))
    except (OSError, ValueError, StopIteration) as exc:
        raise store.StoreError(f"this evidence cannot be read ({exc})", code=409) from None
    return {"id": item, "label": listed[item]["label"], "text": text, "truncated": truncated}

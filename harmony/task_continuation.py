"""Explicit, approval-bound continuation of an exhausted selected-task workflow.

Requesting never clears a blocker or starts work. Only the existing human
task_execute decision can activate the offer. The old graph is archived byte
for byte before a new graph with its explicitly approved correction allowance
is installed. Old ledger history, approval requests and run/review evidence
remain intact. Routine recovery retains accumulated budget usage. A newly approved
additional grant adds only its stated allowance (plus known unused allowance),
measured from activation, while lifetime history and unknown measurements remain intact.

A workflow whose independent review passed but whose result the human has not
accepted has no failure to continue from, and its claim refuses a new Start. The
same offer, with `kind` RETURN_FOR_CORRECTIONS, returns it for corrections: its
PASS stands as evidence and is never rewritten. Requesting changes nothing but the
pending decision. Only explicit approval supersedes the claim, archives its exact
graph, supersedes the now obsolete completion offers and claims a new correction
workflow with its approved allowance. Unattended retries continue counting from
the old claim and every existing grant is left as it is. That activation is journaled in the ledger, so a
retry of the same request after an interruption finishes it rather than repeating
any step. Completion is automatic after validation and independent review unless explicitly requested otherwise.
"""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path

from . import task_execution as te

RETURN_FOR_CORRECTIONS = "return_for_corrections"


def validation_profile(value):
    """The shared validation shape (task_execution.validation_shape), with jsdom required and present."""
    value = te.validation_shape(value, "validation", require_jsdom=False)
    if value.get("jsdom_path") and not (Path(value["jsdom_path"]) / "jsdom" / "package.json").is_file():
        raise te.ExecutionError("jsdom_path must be an existing absolute node_modules directory containing jsdom")
    return value


def apply_settings(settings, ticket, problems):
    """An activated continuation stays bound to the original effective config."""
    continuation = ticket.get("execution_continuation")
    if continuation is None:
        return settings
    if not isinstance(continuation, dict) or continuation.get("base_settings_sha") not in (te.settings_digest(settings), te._digest(settings)):
        problems.append("continuation configuration changed; a new explicit offer is required")
        return settings
    # Older offers deliberately covered no corrections. Only a new offer carrying
    # an explicit allowance may use the configured rounds; never enlarge old consent.
    ceiling = continuation.get("correction_ceiling", 0)
    if "correction_ceiling" in continuation and (
            type(ceiling) is not int or not 0 <= ceiling <= te.task_graph.MAX_CEILING or
            (ceiling != settings["correction_ceiling"] and not (continuation.get("fresh_cycle") and continuation.get("additional_budget")))):
        problems.append("continuation correction allowance changed; a new explicit offer is required")
        return settings
    result = copy.deepcopy(settings)
    if continuation.get("fresh_cycle") is True:
        # A new approval covers an ordinary task cycle. Keep the continuation
        # provenance in its request/history, rather than making every worker
        # understand a new continuation-specific execution contract.
        result["validation"] = copy.deepcopy(continuation["validation"])
        result["correction_ceiling"] = ceiling
        if continuation.get("additional_budget"):
            result["budget"] = copy.deepcopy(continuation.get("grant_limit", continuation["additional_budget"]))
            result["budget_grant_id"] = continuation["budget_grant_id"]
        if continuation.get("run_only"):
            result["scoped_execution"] = copy.deepcopy(continuation["run_only"])
        return result
    result.update(correction_ceiling=ceiling, continuation=copy.deepcopy(continuation))
    result["sources"]["correction_ceiling"] = (
        "approved continuation" if "correction_ceiling" in continuation
        else "approved continuation (old ceiling unchanged)")
    return result


def _execution_ticket(ticket, continuation):
    proposed = {**copy.deepcopy(ticket), "execution_continuation": copy.deepcopy(continuation),
                "blocker": None, "status": "IMPLEMENTING"}
    if continuation.get("fresh_cycle") is True:
        proposed["completion_policy"] = te.store.completion_policy(proposed)
        proposed.pop("execution_continuation", None)
        if continuation.get("additional_budget"):
            proposed["execution_budget_grant"] = {"id": continuation["budget_grant_id"], "allowance": copy.deepcopy(continuation.get("grant_limit", continuation["additional_budget"]))}
        if continuation.get("run_only"):
            proposed["execution_scoped_run"] = copy.deepcopy(continuation["run_only"])
        proposed["execution_settings"] = {**proposed.get("execution_settings", {}),
                                          "validation": copy.deepcopy(continuation["validation"]),
                                          "correction_ceiling": continuation["correction_ceiling"]}
    return proposed


def launched_terms(ticket, active):
    """The approved remaining scope, evidence and validation a fresh continuation cycle runs under, read from the
    request that authorized its claim (task_execution._phase_prompt).

    A fresh cycle's ticket carries no execution_continuation: its provenance stays in the approved request and the
    kickoff history, so a later ordinary Start is not held by a spent offer. Every prompt the cycle launches still
    keeps those constraints: the writer implements the approved delta, not the original full task, the reviewer
    inspects the named evidence, and nothing beyond the approved validation profile is asked for. None for a claim
    an ordinary Start authorized, or one whose ticket still carries the offer (apply_settings reads that)."""
    if not isinstance(ticket, dict) or ticket.get("execution_continuation") is not None:
        return None
    request_id = te.store._dict(te.store._dict(active).get("authorization")).get("approval_request_id")
    request = te.store._approved_request(ticket, request_id) if request_id else None
    terms = te.store._dict(te.store._dict((request or {}).get("execution_offer")).get("continuation"))
    if (terms.get("fresh_cycle") is not True or not isinstance(terms.get("scope"), str)
            or not isinstance(terms.get("evidence"), dict) or not isinstance(terms.get("validation"), dict)):
        return None
    return copy.deepcopy(terms)


def _eligible_return(board, task_id, ticket, ledger, graph, continuation=None):
    """A passed, unaccepted workflow at rest whose claim, graph and recorded review agree exactly."""
    active = ledger.get("active")
    if ledger.get("cancel"):
        raise te.ExecutionError("a task with a cancellation claim cannot be returned for corrections", code=409)
    if not isinstance(active, dict) or active.get("state") != "awaiting_gate" or active.get("interruption"):
        raise te.ExecutionError("only a workflow resting at its release gate can be returned for corrections", code=409)
    if not te.re.fullmatch(str(task_id) + r"-w[1-9][0-9]*", str(active.get("workflow_id"))):
        raise te.ExecutionError("unsupported workflow identity", code=409)
    problem = (te.claim_contract_problem(active) or te.history_problem(ledger.get("history"), task_id, active)
               or te.attempts_problem(active.get("attempts"), task_id)
               or te.workflow_attempts_problem("awaiting_gate", active.get("attempts")))
    if problem:
        raise te.ExecutionError(problem, code=409)
    if ticket.get("status") in ("DONE", "CANCELLED") or te.store.cancellation_problem(ticket):
        raise te.ExecutionError("completed or cancelled tasks cannot be returned for corrections", code=409)
    if te.store._has_blocker(ticket.get("blocker")):
        raise te.ExecutionError("a return for corrections cannot clear an unrelated ticket blocker", code=409)
    if not graph or graph.get("created_at") != active.get("graph_created_at") \
            or graph.get("revision") != active.get("graph_revision"):
        raise te.ExecutionError("the task graph is not the one this workflow rests on", code=409)
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    release = next((n for n in graph["nodes"] if n["type"] == "release"), None)
    if (not reviews or reviews[-1]["outcome"] != "pass" or release is None
            or release["state"] not in ("pending", "blocked") or any(n["state"] == "running" for n in graph["nodes"])):
        raise te.ExecutionError("only a passed workflow still waiting at its release gate can be returned", code=409)
    attempts = active.get("attempts") or []
    if not attempts or attempts[-1]["run_id"] not in reviews[-1]["run_ids"]:
        raise te.ExecutionError("the passed review does not match the workflow's recorded attempt", code=409)
    digest = te._digest(graph)
    if any(r.get("action") == "workflow_complete" and r.get("state") == "approved"
           and te.store._dict(r.get("binding")).get("graph_sha") == digest for r in ticket.get("approval_requests") or []
           if isinstance(r, dict)):
        raise te.ExecutionError("this result is already accepted; it cannot be returned for corrections", code=409)
    if continuation and (continuation.get("previous_workflow") != active["workflow_id"]
                         or continuation.get("graph_sha") != digest):
        raise te.ExecutionError("the passed workflow or graph changed since the offer", code=409)
    return active


def _eligible(board, task_id, ticket, ledger, graph, continuation=None, kind=None):
    if kind == RETURN_FOR_CORRECTIONS or (continuation or {}).get("kind") == RETURN_FOR_CORRECTIONS:
        return _eligible_return(board, task_id, ticket, ledger, graph, continuation)
    if ledger.get("active") or ledger.get("cancel"):
        raise te.ExecutionError("continuation requires a settled workflow with no active or cancellation claim", code=409)
    problem = te.history_problem(ledger.get("history"), task_id)
    if problem:
        raise te.ExecutionError(problem, code=409)
    last = (ledger.get("history") or [{}])[-1]
    if last.get("outcome") != "review_failed" or not te.review_exhausted(graph, last):
        raise te.ExecutionError("only an exhausted failed-review workflow can request continuation", code=409)
    if not te.re.fullmatch(str(task_id) + r"-w[1-9][0-9]*", last.get("workflow_id", "")):
        raise te.ExecutionError("unsupported previous workflow identity", code=409)
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    attempts = last.get("attempts") or []
    if not attempts or not reviews or attempts[-1]["run_id"] not in reviews[-1]["run_ids"]:
        raise te.ExecutionError("failed review graph does not match the last workflow's recorded attempt", code=409)
    blocker = ticket.get("blocker")
    if not (isinstance(blocker, dict) and blocker.get("workflow_id") == last.get("workflow_id")
            and blocker.get("reason") in te.EXHAUSTED_BLOCKERS):
        raise te.ExecutionError("continuation cannot clear an unrelated or missing ticket blocker", code=409)
    if te.store.cancellation_problem(ticket) or ticket.get("status") in ("DONE", "CANCELLED"):
        raise te.ExecutionError("completed or cancelled tasks cannot continue", code=409)
    if continuation and (continuation.get("previous_workflow") != last.get("workflow_id")
                         or continuation.get("graph_sha") != te._digest(graph)):
        raise te.ExecutionError("the failed workflow or graph changed since the continuation offer", code=409)
    if continuation and continuation.get("resolves_decision") != _decision_binding(last):
        raise te.ExecutionError("the continuation offer does not name the scope or permission decision this workflow "
                                "stopped on; request a new offer", code=409)
    return last


def _decision_binding(row: dict) -> dict | None:
    """The exact scope or permission question an exhausted workflow stopped on, as its offer must name it."""
    hold = te.decision_escalated(row)
    return te.decision_binding(row["workflow_id"], hold) if hold else None


def offered_validation(config, ticket):
    """The validation a continuation offer carries: the task's own effective profile, unchanged."""
    base = copy.deepcopy(ticket)
    base.pop("execution_continuation", None)
    settings, _ = te.effective_settings(config, base)
    if settings.get("validation") is None:
        raise te.ExecutionError("the project has no validation profile (execution.validation) for a continuation to run")
    return validation_profile(settings["validation"])


def offer_problem(board, config, task_id, ticket, ledger, graph):
    """Why no continuation offer can be made now, or None. Reads only."""
    try:
        _eligible(board, task_id, ticket, ledger, graph)
        offered_validation(config, ticket)
        base = copy.deepcopy(ticket)
        base.pop("execution_continuation", None)
        problems = te.effective_settings(config, base)[1]
        return "; ".join(problems) if problems else None
    except te.ExecutionError as exc:
        return exc.message


def approval_ticket(board, task_id, ticket, request, graph):
    """Only this exact exhausted-review blocker may be resolved by this offer."""
    continuation = te.store._dict(request.get("execution_offer")).get("continuation")
    if continuation is None:
        return ticket
    ledger = te.Ledger(board.workflow, task_id).load()
    _eligible(board, task_id, ticket, ledger, graph, continuation)
    result = copy.deepcopy(ticket)
    result["blocker"] = None
    return result


def _replay_return(board, config, task_id, ledger, ls, known, request_id, *, actor, now, live, probe, admit):
    """The same return request again: finishes an approved activation, else reports what it already did."""
    intent = ledger.get("pending_intent") or {}
    if intent.get("request_id") == request_id and te.store._approved_request(
            board.read_ticket(task_id), intent.get("approval_request_id")) is not None:
        try:
            return activate_locked(board, config, task_id, ledger, ls, intent, actor=actor, now=now, live=live,
                                   probe=probe, approval_request_id=intent["approval_request_id"], admit=admit)
        except (OSError, ValueError) as exc:
            raise te.ExecutionError(f"The return for corrections stays interrupted; no provider was dispatched: {exc}",
                                    code=409) from None
    outcome = copy.deepcopy(known["outcome"])
    active = ledger.get("active") or {}
    # A claim whose dispatch never began is resumed by its own retry; nothing else relaunches.
    outcome["dispatch"] = (outcome.get("workflow_id") == active.get("workflow_id") is not None
                           and active.get("state") == "dispatch_pending"
                           and te.cancel_barrier(board, task_id, ledger) is None)
    outcome["replayed"] = True
    return outcome


def request(board, config, task_id, *, request_id, expected_revision, scope, evidence, validation,
            actor, now, live=(), kind=None, probe=None, admit=None, reuse_implementation=False, runs_dir=None,
            additional_budget=None, run_only=False, expected_settings_sha=None):
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    task_id = te.store.parse_task_id(task_id)
    if not te.valid_request_id(request_id):
        raise te.ExecutionError("a unique request_id is required")
    if type(expected_revision) is not int:
        raise te.ExecutionError("expected_revision must be an integer")
    if type(reuse_implementation) is not bool:
        raise te.ExecutionError("reuse_implementation must be true or false")
    if reuse_implementation and kind is not None:
        raise te.ExecutionError("implementation reuse applies only to an exhausted failed-review cycle")
    if not isinstance(scope, str) or not 1 <= len(scope.strip()) <= 4000:
        raise te.ExecutionError("remaining scope is required (1..4000 characters)")
    validation = validation_profile(validation)
    if additional_budget is not None:
        additional_budget = te.additional_budget_limits(additional_budget)
    if type(run_only) is not bool:
        raise te.ExecutionError("run_only must be true or false")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 20:
        raise te.ExecutionError("1..20 project evidence paths are required")
    refs = {}
    for ref in evidence:
        if not isinstance(ref, str) or Path(ref).is_absolute():
            raise te.ExecutionError("evidence must be a relative project file")
        path = (board.project_root / ref).resolve()
        if (not path.is_relative_to(board.project_root.resolve()) and not path.is_relative_to(board.workflow.resolve())) or not path.is_file():
            raise te.ExecutionError("continuation evidence must exist inside this project")
        refs[ref] = hashlib.sha256(path.read_bytes()).hexdigest()
    fingerprint = te._digest(dict(expected_revision=expected_revision, scope=scope, evidence=refs, validation=validation,
                                  **({"kind": kind} if kind else {}),
                                  **({"reuse_implementation": True} if reuse_implementation else {}),
                                  additional_budget=additional_budget, run_only=run_only,
                                  **({"expected_settings_sha": expected_settings_sha} if expected_settings_sha else {})))
    ls = te.Ledger(board.workflow, task_id)
    with te.store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        known = ledger["requests"].get(request_id)
        if known:
            if known["fingerprint"] != fingerprint:
                existing = known.get("outcome", {}).get("settings", {})
                terms = existing.get("continuation", {})
                if not (request_id.startswith("continue-") and terms.get("additional_budget") == additional_budget
                        and bool(terms.get("run_only")) == run_only and terms.get("scope") == scope.strip()):
                    raise te.ExecutionError("request_id already used for a different offer", code=409)
            if kind:
                return _replay_return(board, config, task_id, ledger, ls, known, request_id, actor=actor, now=now,
                                      live=live, probe=probe, admit=admit)
            return {**copy.deepcopy(known["outcome"]), "dispatch": False, "replayed": True}
        with te._graphs(board).locked(str(task_id)):
            return _new_offer(board, config, task_id, ledger, ls, request_id, fingerprint, expected_revision, scope,
                              refs, validation, actor, now, live, kind, reuse_implementation, runs_dir, additional_budget, run_only,
                              expected_settings_sha)


def _new_offer(board, config, task_id, ledger, ls, request_id, fingerprint, expected_revision, scope, refs, validation,
               actor, now, live, kind, reuse_implementation=False, runs_dir=None, additional_budget=None, run_only=False,
               expected_settings_sha=None):
    """Record the pending decision, under the board, ledger and graph locks. Starts and clears nothing."""
    ticket = board.read_ticket(task_id)
    metadata = te.store._normalise_board(ticket.get("board"), ticket)
    if metadata["revision"] != expected_revision:
        raise te.store.StaleEdit(task_id, expected_revision, metadata["revision"])
    graph, why = board.graph(task_id)
    last = _eligible(board, task_id, ticket, ledger, graph, kind=kind)
    pending = ledger.get("pending_intent") or {}
    if kind and pending and not pending.get("continuation"):
        raise te.ExecutionError("a Start's execution decision is pending; decide it in Inspect first", code=409)
    activity = te.task_activity(live, task_id)
    lock = te._worker_lock(board.workflow, task_id)
    if lock is None:
        raise te.ExecutionError("previous worker/recorder lock is still held; nothing was changed", code=409)
    try:
        if activity:
            raise te.ExecutionError(te._activity_problem(activity), code=409)
        base = copy.deepcopy(ticket)
        base.pop("execution_continuation", None)
        base.pop("execution_adoption", None)
        settings, problems = te.effective_settings(config, base)
        if expected_settings_sha is not None and expected_settings_sha != te.settings_digest(settings):
            raise te.ExecutionError("Correction terms changed. Review the updated terms before sending again.", code=409)
        if not additional_budget:
            problems += te.offer_problems(settings, None)
        if problems:
            raise te.ExecutionError("; ".join(problems))
        continuation = dict(previous_workflow=last["workflow_id"], graph_sha=te._digest(graph),
                            base_settings_sha=te.settings_digest(settings), scope=scope.strip(), evidence=refs,
                            validation=validation, correction_ceiling=(te.DEFAULT_CEILING if additional_budget and not config.get("ceiling_explicit", True) and "correction_ceiling" not in (base.get("execution_settings") or {}) else settings["correction_ceiling"]),
                            fresh_cycle=True)
        resolves = _decision_binding(last) if not kind else None
        if resolves:  # the offer names the exact question it answers, before anyone approves it
            continuation["resolves_decision"] = resolves
        if kind:
            continuation.update(kind=kind, expected_revision=expected_revision, passed_review=dict(
                node=[n["id"] for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"][-1],
                run_id=last["attempts"][-1]["run_id"]))
        if additional_budget:
            continuation["additional_budget"] = copy.deepcopy(additional_budget)
            continuation["budget_grant_id"] = request_id
            previous_settings = last.get("settings") or {}
            previous_budget = previous_settings.get("budget") or {}
            prior_ledger = copy.deepcopy(ledger)
            prior_ledger["history"] = [r for r in prior_ledger.get("history", []) if r.get("workflow_id") != last["workflow_id"]]
            prior_usage = te._account_budget(prior_ledger, copy.deepcopy(last), Path(runs_dir or board.runs_dir or board.board_root / ".direct-runs"))
            carried = {}
            for key, measured, unknown in (("max_minutes", "minutes", "runs_without_time"), ("max_usd", "usd", "runs_without_cost")):
                if key in additional_budget and key in previous_budget and not prior_usage[unknown]:
                    carried[key] = max(0, previous_budget[key] - prior_usage[measured])
            continuation["carried_allowance"] = carried
            continuation["grant_limit"] = {key: value + carried.get(key, 0) for key, value in additional_budget.items()}
        if run_only:
            from . import task_transition
            continuation["run_only"] = {**task_transition.stop_snapshot(board, task_id), "operation_id": request_id}
        proposed = {**base, "execution_continuation": continuation}
        if reuse_implementation:
            from . import task_evidence
            writer = next((a for a in last.get("attempts", []) if a.get("role") == "writer"
                           and a.get("state") == "recorded"), None)
            if not writer:
                runs = te.task_graph.node(graph, "implement").get("run_ids") or []
                if te.task_graph.node(graph, "implement")["state"] == "completed" and runs:
                    writer = {"run_id": runs[-1]}
            if not writer:
                raise te.ExecutionError("the exhausted workflow has no completed writer to reuse")
            directory = Path(runs_dir) if runs_dir is not None else board.project_root / ".direct-runs"
            recorded, problem = te.recorded_writer_run(directory, task_id, writer["run_id"],
                not_before=te.store._dict(te.store._dict(ticket.get("lifecycle")).get("reopened")).get("at"))
            if problem:
                raise te.ExecutionError(problem)
            path = directory / (writer["run_id"] + ".json")
            proposed["execution_adoption"] = dict(kind=te.ADOPTION_KIND, run_id=writer["run_id"],
                record=os.path.relpath(path, board.project_root),
                record_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                reopened_at=te.store._dict(te.store._dict(ticket.get("lifecycle")).get("reopened")).get("at"),
                started_at=recorded.get("started_at"), ended_at=recorded.get("ended_at"))
            continuation["adopted_checkout"] = task_evidence.FINGERPRINT(board.project_root)
        settings, problems = te.effective_settings(config, proposed)
        problems += te.offer_problems(settings, None)
        if problems:
            raise te.ExecutionError("; ".join(problems))
        digest = te.execution_digest(proposed, settings)
        offer = te.execution_offer(proposed, settings, digest, board.project_root)
        offer["continuation"] = copy.deepcopy(continuation)
        if additional_budget:
            offer["budget_terms"] = {"additional_allowance": copy.deepcopy(additional_budget),
                "carried_allowance": copy.deepcopy(continuation.get("carried_allowance", {})),
                "total_grant_limit": copy.deepcopy(continuation.get("grant_limit", additional_budget)),
                "measurement_start": "activation of this grant", "lifetime_history": "preserved; unknown history remains unknown",
                "admission": "Provider-minute limits gate the next phase; an admitted phase may finish over the allowance."}
        if run_only:
            offer["activation_terms"] = "Run only this approved operation while all other tasks remain paused. A subsequent Stop revokes it."
        # A return offer is an alternative to accepting the current workflow,
        # not a canonical execution-term change until it is approved.
        request_ticket = ticket if kind == RETURN_FOR_CORRECTIONS else proposed
        doc, approval = te._execution_request(board, task_id, request_ticket, metadata, expected_revision,
                                              offer, request_id, actor, now,
                                              bind_offer=kind == RETURN_FOR_CORRECTIONS)
        # This is a request, not a Start or authorization. Keep the original blocker and graph.
        verb = "Return " + last["workflow_id"] + " for corrections: " if kind else "Continue after " + last["workflow_id"] + ": "
        approval["summary"] = verb + scope.strip()
        approval["evidence"] = list(refs)
        approval["via"] = kind or "continuation"
        doc["approval_requests"][-1] = copy.deepcopy(approval)
        if kind != RETURN_FOR_CORRECTIONS:
            doc["execution_continuation"] = copy.deepcopy(continuation)
        doc["history"][-1]["request"] = copy.deepcopy(approval)
        doc["history"][-1]["via"] = kind or "continuation"
        doc["board"].update(stage="Blocked")
        if not kind:  # a passed workflow's next action follows its decisions; a stored one would outlive a Defer
            doc["board"].update(next_action="Review the bounded continuation offer in Inspect; Approve, Request Changes or Defer.")
        outcome = dict(task_id=task_id, request_id=request_id, outcome="awaiting_approval", dispatch=False,
                       replayed=False, settings=offer, approval_request=approval,
                       message=("Approval required; the passed workflow, its claim and its graph are unchanged" if kind else
                                "Continuation approval required; the exhausted workflow and its ceiling are unchanged"))
        ledger["pending_intent"] = dict(request_id=request_id, approval_request_id=approval["id"],
                                         execution_sha=digest, at=now, continuation=continuation)
        te.store._replace_atomically(board.tickets / f"{task_id}.json", doc)
        te._remember(ledger, request_id, fingerprint, outcome, now)
        ls.write(ledger)
        return outcome
    finally:
        lock.close()


def admission_problem(board, task_id, live, admit=None):
    """Why this checkout cannot take a continued or returned workflow now: the rule a queued start obeys, plus its
    branch's."""
    from . import task_queue
    doc = task_queue.QueueStore(board.workflow).load()
    current = doc.get("current")
    selected = current and current.get("task_id") == task_id and current.get("state") == "dispatching" and current.get("workflow_id") is None
    if current and not selected:
        return f"the execution queue has not yet handed over Task #{current['task_id']}; Run next, then retry"
    if any(entry["task_id"] == task_id for entry in doc["entries"]):
        return "the task is waiting in the execution queue; remove it first"
    return task_queue.slot_problem(board, live, probe_workers=True, exclude=task_id) or (admit() if admit else None)


def _activate_return(board, config, task_id, ledger, ls, intent, ticket, metadata, continuation, *, approval_request_id,
                     actor, now, live, probe, admit):
    """Journal -> archive -> new graph -> ticket -> old claim superseded and new claim, in one ledger write.

    A retry recognizes what is already done from the journal and the ticket's history, and repeats none of it.
    """
    journal = intent.get("activation")
    old_path = board.workflow / "graphs" / f"{task_id}.json"
    archive = board.workflow / "executions" / str(task_id) / (continuation["previous_workflow"] + ".graph.json")
    graph, why = board.graph(task_id)
    installed = bool(journal and graph and graph.get("created_at") == journal["graph_created_at"])
    if installed:
        graph = te.json.loads(archive.read_text(encoding="utf-8"))
    old_claim = _eligible(board, task_id, ticket, ledger, graph, continuation)
    activity = te.task_activity(live, task_id)
    if activity:
        raise te.ExecutionError(te._activity_problem(activity), code=409)
    for ref, digest in continuation["evidence"].items():
        if hashlib.sha256((board.project_root / ref).read_bytes()).hexdigest() != digest:
            raise te.ExecutionError("evidence changed; request a new offer", code=409)
    held = admission_problem(board, task_id, live, admit)
    if held:
        return {"task_id": task_id, "outcome": "not_admitted", "dispatch": False, "problems": [held], "message": "Approved; waiting: " + held}
    proposed = _execution_ticket(ticket, continuation)
    settings, problems = te.effective_settings(config, proposed)
    problems += te.definition_problems(proposed)
    problems += te.capability_problems(board.project_root, settings, probe)
    digest = te.execution_digest(proposed, settings)
    auth = te.authorization(ticket, metadata["revision"], digest, ledger)
    if problems or digest != intent["execution_sha"] or auth[:2] != ("authorized_approval", approval_request_id):
        raise te.ExecutionError("definition, settings, readiness or approval changed; nothing started"
                                + (": " + "; ".join(problems) if problems else ""), code=409)
    if not journal:
        journal = intent["activation"] = dict(graph_created_at=te._stamp(), at=now)
        ls.write(ledger)
    if not installed:
        archive.parent.mkdir(parents=True, exist_ok=True)
        original = old_path.read_bytes()
        if archive.exists():
            if archive.read_bytes() != original:
                raise te.ExecutionError("existing graph archive differs; nothing overwritten", code=409)
        else:
            with archive.open("xb") as handle:
                handle.write(original)
                handle.flush()
                os.fsync(handle.fileno())
            te.store._fsync_directory(archive.parent)
        new_graph = te.task_graph.new_graph(str(task_id), correction_ceiling=settings["correction_ceiling"],
                                             investigators=0, release=True)
        new_graph["created_at"] = new_graph["updated_at"] = journal["graph_created_at"]
        te._graphs(board).write(new_graph)
    new_graph, why = board.graph(task_id)
    if why or new_graph is None:
        raise te.ExecutionError(f"the new graph cannot be read: {why}", code=409)
    preserved = os.path.relpath(archive, board.project_root)
    if not any(e.get("action") == "kickoff" and e.get("approval_request_id") == approval_request_id
               for e in board._audit(task_id, ticket)):
        requests = copy.deepcopy(board._requests(task_id, ticket))
        superseded = []
        for old in requests:
            if old.get("state") == "pending" and old.get("action") == "workflow_complete":
                old["state"] = "superseded"
                old["decision"] = {"decision": "superseded", "at": now, "by": actor, "by_request": approval_request_id}
                superseded.append(old["id"])
        revision = metadata["revision"] + 1
        proposed["board"], entry = te._kickoff_entry(metadata, revision, actor, now,
            outcome=RETURN_FOR_CORRECTIONS, previous_workflow=continuation["previous_workflow"],
            preserved_graph=preserved, approval_request_id=approval_request_id, superseded=superseded)
        proposed["board"].update(gate=None, next_action="Run the approved corrections, validation and independent review.")
        proposed["approval_requests"] = requests
        proposed["lifecycle"] = {k: v for k, v in te.store._dict(ticket.get("lifecycle")).items() if k != "workflow_hold"}
        proposed["updated_at"] = now
        proposed["history"] = board._audit(task_id, ticket) + [entry]
        te.store._replace_atomically(board.tickets / f"{task_id}.json", proposed)
    else:
        proposed = ticket
    recovery = copy.deepcopy(old_claim.get("recovery"))
    te._finish(ledger, "superseded", f"returned for corrections by approved request {approval_request_id}", now)
    ledger["history"][-1]["returned_for_corrections"] = dict(
        approval_request_id=approval_request_id, passed_review=continuation["passed_review"],
        graph_sha=continuation["graph_sha"], preserved_graph=preserved)
    active = te._claim(ledger, proposed, settings, digest, auth, intent["request_id"], now, new_graph)
    te.carry_usage(active, ledger["history"][-1])  # nor does it start the approved budget afresh
    if recovery:  # the new claim spends the same unattended retries; approving a return does not refill them
        active["recovery"] = recovery
    outcome = dict(task_id=task_id, request_id=intent["request_id"], outcome="dispatched", dispatch=True,
                   workflow_id=active["workflow_id"], replayed=False,
                   message="Approved return for corrections; the passed workflow's graph is preserved at " + preserved)
    previous = ledger["requests"].get(intent["request_id"], {})
    te._remember(ledger, intent["request_id"], previous.get("fingerprint", ""), outcome, now)
    ls.write(ledger)
    return outcome


def activate_locked(board, config, task_id, ledger, ls, intent, *, approval_request_id, actor, now, live, probe=None,
                    admit=None):
    """Only explicit approval activates; interrupted writes reconcile the same ledger operation."""
    if intent["continuation"].get("kind") != RETURN_FOR_CORRECTIONS:
        from . import task_transition
        return task_transition.activate_locked(board, config, task_id, ledger, ls, intent,
            approval_request_id=approval_request_id, actor=actor, now=now, live=live, probe=probe, admit=admit)
    ticket = board.read_ticket(task_id)
    metadata = te.store._normalise_board(ticket.get("board"), ticket)
    lock = te._worker_lock(board.workflow, task_id)
    if lock is None:
        raise te.ExecutionError("worker/recorder lock still held; approved continuation waits", code=409)
    try:
        with te._graphs(board).locked(str(task_id)):
            return _activate_return(board, config, task_id, ledger, ls, intent, ticket, metadata, intent["continuation"],
                approval_request_id=approval_request_id, actor=actor, now=now, live=live, probe=probe, admit=admit)
    finally:
        lock.close()


def start_approved(board, config, task_id, *, approval_request_id, actor, now, live=(), probe=None, admit=None):
    """Retry the start of a continuation a human already approved, re-checking everything. It authorizes nothing:
    without that exact approved request and its still-pending intent nothing can start, and a started one cannot
    start again."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    task_id = te.store.parse_task_id(task_id)
    ls = te.Ledger(board.workflow, task_id)
    with te.store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        intent = ledger.get("pending_intent") or {}
        if not (intent.get("continuation") and intent.get("approval_request_id") == approval_request_id
                and not intent["continuation"].get("kind")
                and te.store._approved_request(board.read_ticket(task_id), approval_request_id) is not None):
            raise te.ExecutionError("no approved continuation is waiting to start; reload the task", code=409)
        try:
            return activate_locked(board, config, task_id, ledger, ls, intent, approval_request_id=approval_request_id,
                                   actor=actor, now=now, live=live, probe=probe, admit=admit)
        except (OSError, ValueError) as exc:
            raise te.ExecutionError("Continuation activation interrupted; no provider was dispatched: " + str(exc),
                                    code=409) from None


# --------------------------------------------------------------------------
# validation-only recovery of a workflow whose review reported only missing evidence
# --------------------------------------------------------------------------
#
# A workflow recorded before reviews were typed (task_execution.review_routing) could spend its whole correction
# budget on a finding no code change can close: evidence that only the activated runtime produces. Its exact failing
# review, read as recorded, may show that its sole finding was such missing evidence. Under the very consent that
# workflow ran on (nothing is approved again), it may then continue with validation only: its graph is archived byte
# for byte, a zero-correction graph whose implement phase is that workflow's own recorded writer work is claimed, and
# the worker collects validation and runs one independent read-only review. No writer runs and no budget is refilled.
# Its passing review then rests for the coordinator's activation and live checks, then for completion under its existing policy.

VALIDATION_RECOVERY = "validation_recovery"
PRE_REVIEW_VALIDATION = "validation before the first independent review"


def _recovery_review(board, task_id, last, review_run_id, review_sha256, criterion):
    """The exhausted workflow's own last review, exactly as recorded, and how its finding reads."""
    attempt = (last.get("attempts") or [{}])[-1]
    before_review = criterion is None and attempt.get("role") == "validator"
    if criterion is None and not before_review:
        raise te.ExecutionError("only validation that stopped before any independent review can use its unspent review",
                                code=409)
    if attempt.get("run_id") != review_run_id or not (before_review or attempt.get("role") == "reviewer"):
        raise te.ExecutionError(f"{review_run_id} is not {last.get('workflow_id')}'s last recorded review", code=409)
    path = board.workflow / "executions" / str(task_id) / f"{review_run_id}.review.json"
    try:
        doc = te.json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise te.ExecutionError(f"the review evidence {path.name} cannot be read", code=409) from None
    if before_review:
        if (not isinstance(doc, dict) or doc.get("run_id") != review_run_id or doc.get("verdict") != "fail"
                or doc.get("source") != "validation" or not doc.get("checks")
                or hashlib.sha256(path.read_bytes()).hexdigest() != review_sha256
                or any(a.get("role") == "reviewer" for a in last.get("attempts") or [])):
            raise te.ExecutionError("validation recovery cannot repeat an independent review or change its evidence",
                                    code=409)
        return PRE_REVIEW_VALIDATION, os.path.relpath(path, board.project_root)
    if not (isinstance(doc, dict) and doc.get("run_id") == review_run_id and doc.get("verdict") == "fail"
            and doc.get("source") != "validation" and doc.get("stream_sha256") == review_sha256):
        raise te.ExecutionError("the review evidence is not that independent review's recorded failure", code=409)
    from harmony import task_evidence
    if doc.get("classification") is not None:
        raise te.ExecutionError("the review's findings were malformed or unclassified; they are never read as missing "
                                "evidence", code=409)
    if doc.get("findings") is not None:
        findings = te.typed_findings(doc["findings"])
        if not findings or any(f["kind"] != "missing_evidence" or f["criterion"] != criterion for f in findings):
            raise te.ExecutionError("the review recorded a code finding or another criterion; it goes to corrections, "
                                    "not to validation recovery", code=409)
        return "typed findings", os.path.relpath(path, board.project_root)
    if task_evidence.legacy_missing_evidence(doc.get("summary")) != criterion:
        raise te.ExecutionError(f"the review's recorded words do not report only missing evidence for {criterion}; "
                                "nothing was classified or changed", code=409)
    return "recorded summary: " + doc["summary"].strip(), os.path.relpath(path, board.project_root)


def _recovery_consent(board, config, task_id, ticket, ledger, last, probe):
    """(settings, digest, approval id): the consent the exhausted workflow itself ran on, standing unchanged."""
    settings, problems = te.effective_settings(config, ticket)
    problems += te.capability_problems(board.project_root, settings, probe)
    if problems:
        raise te.ExecutionError("; ".join(problems), code=409)
    if te._digest(settings) != te._digest(last.get("settings")):
        raise te.ExecutionError("the effective settings differ from those the workflow ran under; recovery "
                                "covers only the same consent", code=409)
    digest = te.execution_digest(ticket, settings)
    approval = te.store._dict(te.store._dict(ticket.get("approvals")).get("task_execute"))
    approval_id = approval.get("request_id")
    started = te.store._dict(te.store._dict(ledger["requests"].get(last.get("request_id"))).get("outcome"))
    if not (approval_id and approval.get("execution_sha") == digest and (ledger.get("consumed") or [None])[-1]
            == approval_id and started.get("workflow_id") == last["workflow_id"]):
        raise te.ExecutionError(f"the execution approval that started {last['workflow_id']} is not the current, "
                                "unchanged consent; a new approval is needed", code=409)
    problems = te._consent_problems(ticket, {"authorization": {"state": "authorized_approval",
                                                               "approval_request_id": approval_id},
                                             "execution_sha": digest})
    if problems:
        raise te.ExecutionError("; ".join(problems), code=409)
    return settings, digest, approval_id


def recover_validation(board, config, task_id, *, request_id, workflow_id, review_run_id, review_sha256, criterion,
                       checks, actor, now, live=(), probe=None, admit=None):
    """Continue an exhausted workflow whose failing review reported only missing evidence: validation and an
    independent read-only review, under its own consent. Named and idempotent; a repeat never duplicates work."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    task_id = te.store.parse_task_id(task_id)
    if not te.valid_request_id(request_id):
        raise te.ExecutionError("a unique request_id is required")
    if not (isinstance(checks, list) and 1 <= len(checks) <= 8 and all(isinstance(c, str) for c in checks)):
        raise te.ExecutionError("checks names 1..8 live check ids of the evidence plan")
    if criterion is not None and not (isinstance(criterion, str) and te.re.fullmatch(r"AC[1-9][0-9]?", criterion)):
        raise te.ExecutionError("criterion is the unmet acceptance criterion, as AC<n>")
    if not all(isinstance(v, str) and v for v in (workflow_id, review_run_id, review_sha256)):
        raise te.ExecutionError("workflow_id, review_run_id and review_sha256 name the exact recorded review")
    fingerprint = te._digest(dict(kind=VALIDATION_RECOVERY, workflow_id=workflow_id, review_run_id=review_run_id,
                                  review_sha256=review_sha256, criterion=criterion, checks=sorted(checks)))
    ls = te.Ledger(board.workflow, task_id)
    with te.store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        known = ledger["requests"].get(request_id)
        if known:
            if known["fingerprint"] != fingerprint:
                raise te.ExecutionError("request_id already used for a different request", code=409)
            outcome = copy.deepcopy(known["outcome"])
            active = ledger.get("active") or {}
            # A claim whose dispatch never began is resumed by its own retry; nothing else relaunches.
            outcome["dispatch"] = (outcome.get("workflow_id") == active.get("workflow_id") is not None
                                   and active.get("state") == "dispatch_pending"
                                   and te.cancel_barrier(board, task_id, ledger) is None)
            outcome["replayed"] = True
            return outcome
        journal = ledger.get(VALIDATION_RECOVERY)
        if journal is not None and not (journal.get("request_id") == request_id
                                        and journal.get("fingerprint") == fingerprint):
            raise te.ExecutionError("another validation recovery of this task is unfinished; repeat that request",
                                    code=409)
        lock = te._worker_lock(board.workflow, task_id)
        if lock is None:
            raise te.ExecutionError("a worker or recorder of this task still holds its lock; nothing was changed",
                                    code=409)
        try:
            with te._graphs(board).locked(str(task_id)):
                outcome = _recover_locked(board, config, task_id, ledger, ls, journal, request_id=request_id,
                                          fingerprint=fingerprint, workflow_id=workflow_id,
                                          review_run_id=review_run_id, review_sha256=review_sha256,
                                          criterion=criterion, checks=sorted(checks), actor=actor, now=now,
                                          live=live, probe=probe, admit=admit)
        except (OSError, ValueError) as exc:
            raise te.ExecutionError(f"The validation recovery stays interrupted; nothing was dispatched: {exc}. "
                                    "Repeat the same request to finish it", code=409) from None
        finally:
            lock.close()
    from harmony import task_queue  # with no lock held: its parked entry's decision is made
    task_queue.continuation_started(board, task_id, outcome["workflow_id"], now=now)
    return outcome


def _recover_locked(board, config, task_id, ledger, ls, journal, *, request_id, fingerprint, workflow_id,
                    review_run_id, review_sha256, criterion, checks, actor, now, live, probe, admit):
    """Journal -> archive -> new graph -> ticket -> claim (with the outcome), under every lock. A retry recognizes
    each step from the journal, the graph and the ticket's history, and repeats none of them."""
    ticket = board.read_ticket(task_id)
    metadata = te.store._normalise_board(ticket.get("board"), ticket)
    old_path = board.workflow / "graphs" / f"{task_id}.json"
    archive = board.workflow / "executions" / str(task_id) / f"{workflow_id}.graph.json"
    graph, why = board.graph(task_id)
    installed = bool(journal and graph and graph.get("created_at") == journal["graph_created_at"])
    if installed:
        graph = te.json.loads(archive.read_text(encoding="utf-8"))
    if ledger.get("pending_intent"):
        raise te.ExecutionError("an execution decision is pending for this task; decide it first", code=409)
    audit = board._audit(task_id, ticket)
    ticket_done = any(e.get("action") == "kickoff" and e.get("outcome") == VALIDATION_RECOVERY
                      and e.get("request_id") == request_id for e in audit if isinstance(e, dict))
    if ticket_done:  # its exact blocker was already cleared by this request; judge the rest as it was
        last = (ledger.get("history") or [{}])[-1]
        if not (journal and last.get("workflow_id") == journal["workflow_id"]):
            raise te.ExecutionError("the recovered workflow is no longer the last one; nothing was changed", code=409)
    else:
        last = _eligible(board, task_id, ticket, ledger, graph)
    if last.get("workflow_id") != workflow_id:
        raise te.ExecutionError(f"{workflow_id} is not the task's exhausted workflow", code=409)
    if journal and journal.get("graph_sha") != te._digest(graph):
        raise te.ExecutionError("the exhausted workflow's graph changed since recovery began", code=409)
    classification, review_ref = _recovery_review(board, task_id, last, review_run_id, review_sha256, criterion)
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    if not reviews or review_run_id not in reviews[-1]["run_ids"] or reviews[-1].get("outcome") != "fail":
        raise te.ExecutionError("the graph's last failed review is not that review", code=409)
    from harmony import task_evidence
    settings, digest, approval_id = _recovery_consent(board, config, task_id, ticket, ledger, last, probe)
    plan = task_evidence.derive(ticket, settings, board.project_root)
    if classification == PRE_REVIEW_VALIDATION:
        recorded = te.json.loads((board.project_root / review_ref).read_text(encoding="utf-8"))
        required = sorted(recorded["checks"])
        if not set(required) <= {c["id"] for c in plan["checks"]}:
            raise te.ExecutionError("the failed source checks are not in the unchanged approved plan", code=409)
    else:
        criteria = ticket.get("acceptance_criteria") or []
        number = int(criterion[2:])
        if not (number <= len(criteria) and task_evidence.LIVE_CRITERION_RE.search(str(criteria[number - 1]))):
            raise te.ExecutionError(f"{criterion} asks for no evidence from the actual runtime", code=409)
        required = sorted(c["id"] for c in plan["live_checks"] if c.get("required"))
    if plan["gaps"] or not required or checks != required:
        raise te.ExecutionError("the checks must be exactly the recorded recovery checks ("
                                + (", ".join(required) or "none") + ")"
                                + ("; " + "; ".join(plan["gaps"]) if plan["gaps"] else ""), code=409)
    writers = [a["run_id"] for a in last.get("attempts") or []
               if a.get("role") in ("writer", "correction") and a.get("state") == "recorded"]
    if not writers:
        raise te.ExecutionError(f"{workflow_id} recorded no writer work to validate", code=409)
    activity = te.task_activity(live, task_id)
    if activity:
        raise te.ExecutionError(te._activity_problem(activity), code=409)
    held = admission_problem(board, task_id, live, admit)
    if held:
        raise te.ExecutionError("not started: " + held + ". Repeat this request to retry", code=409)
    preserved = os.path.relpath(archive, board.project_root)
    if not journal:
        journal = ledger[VALIDATION_RECOVERY] = dict(
            request_id=request_id, fingerprint=fingerprint, workflow_id=workflow_id, review_run_id=review_run_id,
            review_sha256=review_sha256, review=review_ref, criterion=criterion, checks=checks,
            classification=classification, approval_request_id=approval_id, execution_sha=digest,
            graph_sha=te._digest(graph), archive=preserved, implement_runs=writers,
            graph_created_at=te._stamp(), at=now, by=actor)
        ls.write(ledger)  # durable first: every later step is recognized from it
    if not installed:
        original = old_path.read_bytes()
        archive.parent.mkdir(parents=True, exist_ok=True)
        if archive.exists():
            if archive.read_bytes() != original:
                raise te.ExecutionError("an existing graph archive differs; nothing overwritten", code=409)
        else:
            with archive.open("xb") as handle:
                handle.write(original)
                handle.flush()
                os.fsync(handle.fileno())
            te.store._fsync_directory(archive.parent)
        te._graphs(board).write(te.adopted_graph(task_id, correction_ceiling=0,
                                                 created_at=journal["graph_created_at"], run_ids=writers,
                                                 evidence=[preserved, review_ref]))
    new_graph, why = board.graph(task_id)
    if why or new_graph is None or new_graph.get("created_at") != journal["graph_created_at"]:
        raise te.ExecutionError(f"the recovery graph cannot be read: {why}", code=409)
    if not ticket_done:
        proposed = {**copy.deepcopy(ticket), "blocker": None, "status": "IMPLEMENTING"}
        revision = metadata["revision"] + 1
        proposed["board"], entry = te._kickoff_entry(
            metadata, revision, actor, now, outcome=VALIDATION_RECOVERY, request_id=request_id,
            previous_workflow=workflow_id, preserved_graph=preserved, approval_request_id=approval_id,
            review=review_ref, criterion=criterion, classification=classification, checks=checks,
            cleared_blocker=copy.deepcopy(ticket.get("blocker")))
        proposed["board"].update(gate=None, next_action="Harmony collects validation and runs one independent "
                                 "read-only review; no writer runs. Then the live checks run on the activated result.")
        proposed["lifecycle"] = {k: v for k, v in te.store._dict(ticket.get("lifecycle")).items()
                                 if k != "workflow_hold"}
        proposed["updated_at"] = now
        proposed["history"] = audit + [entry]
        te.store._replace_atomically(board.tickets / f"{task_id}.json", proposed)
        ticket = proposed
    consumed = list(ledger.get("consumed") or [])
    active = te._claim(ledger, ticket, settings, digest,
                       ("authorized_approval", approval_id, f"same consent as {workflow_id}: validation-only recovery"),
                       request_id, now, new_graph)
    ledger["consumed"] = consumed  # the same consent continues; it is not consumed a second time
    active["validation_recovery"] = {k: journal[k] for k in ("workflow_id", "review_run_id", "criterion", "checks",
                                                             "classification", "archive")}
    if last.get("recovery"):  # the same unattended retries continue; recovery does not refill them
        active["recovery"] = copy.deepcopy(last["recovery"])
    te.carry_usage(active, last)  # nor the approved budget
    ledger.pop(VALIDATION_RECOVERY, None)  # its history row stays exactly as it ended
    ledger.setdefault("validation_recoveries", []).append({**journal, "claimed": active["workflow_id"]})
    outcome = dict(task_id=task_id, request_id=request_id, outcome="dispatched", dispatch=True,
                   workflow_id=active["workflow_id"], replayed=False, kind=VALIDATION_RECOVERY,
                   message=(f"Validation-only recovery of {workflow_id} under {approval_id}; its graph is preserved "
                            f"at {preserved}. No writer runs; validation and one independent review follow."))
    te._remember(ledger, request_id, fingerprint, outcome, now)
    ls.write(ledger)
    return outcome


# --------------------------------------------------------------------------
# a reopened task's recorded repair as its new cycle's implement phase
# --------------------------------------------------------------------------


def adopt_recorded_implementation(board, task_id, *, request_id, run_id, expected_revision, actor, now, live=(),
                                  runs_dir=None):
    """Name a reopened task's recorded, finished writer run as its next cycle's implement phase.

    Request only: it starts and approves nothing. The next execution offer discloses the adoption and its digest
    binds it, so the human's fresh approval covers exactly it; the claim lays out a graph whose implement phase is
    that run (no writer runs again), then validation, independent review and completion under its existing policy follow. The
    completed cycle's spent continuation offer, which would otherwise hold every new Start, is retired with it,
    audited and kept in the ticket history. Idempotent by request_id."""
    task_id = te.store.parse_task_id(task_id)
    from harmony import task_projects
    board, _ = task_projects.context(board, None, task_id)
    if not te.valid_request_id(request_id):
        raise te.ExecutionError("a unique request_id is required")
    if type(expected_revision) is not int:
        raise te.ExecutionError("expected_revision must be an integer")
    with te.store._Lock(board.lock_path):
        ticket = board.read_ticket(task_id)
        audit = board._audit(task_id, ticket)
        done = next((e for e in audit if isinstance(e, dict) and e.get("action") == "adopt_implementation"
                     and e.get("request_id") == request_id), None)
        if done:
            if done.get("run_id") != run_id or done.get("expected_revision") != expected_revision:
                raise te.ExecutionError("request_id already used for a different adoption", code=409)
            return dict(task_id=task_id, request_id=request_id, outcome="adopted", replayed=True,
                        adoption=copy.deepcopy(ticket.get("execution_adoption")))
        metadata = te.store._normalise_board(ticket.get("board"), ticket)
        if metadata["revision"] != expected_revision:
            raise te.store.StaleEdit(task_id, expected_revision, metadata["revision"])
        ledger = te.Ledger(board.workflow, task_id).load()
        graph, why = board.graph(task_id)
        reopened = te.store._dict(te.store._dict(ticket.get("lifecycle")).get("reopened")).get("at")
        if why or not reopened or not te.reopened_cycle(ticket, graph) or ledger.get("active") \
                or te.pending_reopen(ledger) or ledger.get("pending_intent"):
            raise te.ExecutionError("only a reopened task resting on its completed cycle, with no claim or pending "
                                    "decision, can adopt a recorded implementation", code=409)
        if te.task_activity(live, task_id):
            raise te.ExecutionError(te._activity_problem(te.task_activity(live, task_id)), code=409)
        runs_dir = Path(runs_dir) if runs_dir is not None else board.project_root / ".direct-runs"
        record, problem = te.recorded_writer_run(runs_dir, task_id, run_id, not_before=reopened)
        if problem:
            raise te.ExecutionError(problem + "; nothing was adopted", code=409)
        path = runs_dir / f"{run_id}.json"
        adoption = dict(kind=te.ADOPTION_KIND, run_id=run_id, record=os.path.relpath(path, board.project_root),
                        record_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), reopened_at=reopened,
                        started_at=record.get("started_at"), ended_at=record.get("ended_at"))
        history = ledger.get("history") or []
        stale = ticket.get("execution_continuation")
        retired = None
        if stale is not None:  # spent: a later workflow of the completed cycle already ran under it
            previous = te.store._dict(stale).get("previous_workflow")
            ids = [h.get("workflow_id") for h in history]
            if previous not in ids or ids.index(previous) == len(ids) - 1:
                raise te.ExecutionError("the task's continuation offer is not spent by its completed cycle; decide "
                                        "it first", code=409)
            retired = dict(previous_workflow=previous, sha256=te._digest(stale))
        proposed = copy.deepcopy(ticket)
        proposed.pop("execution_continuation", None)
        proposed["execution_adoption"] = adoption
        revision = metadata["revision"] + 1
        proposed["board"] = te.store.Board._bumped(metadata, revision, actor, now)
        proposed["board"]["next_action"] = ("Recorded implementation " + run_id + " adopted for the reopened "
                                            "cycle; move to To Do and Start: the execution offer names it and needs "
                                            "your approval. No writer runs again.")
        entry = {"at": now, "by": actor, "action": "adopt_implementation", "revision": revision,
                 "request_id": request_id, "run_id": run_id, "expected_revision": expected_revision,
                 "adoption": copy.deepcopy(adoption), "retired_continuation": retired,
                 **({"retired_offer": copy.deepcopy(stale)} if stale is not None else {})}
        proposed["updated_at"] = now
        proposed["history"] = audit + [entry]
        te.store._replace_atomically(board.tickets / f"{task_id}.json", proposed)
        return dict(task_id=task_id, request_id=request_id, outcome="adopted", replayed=False,
                    adoption=adoption, retired_continuation=retired)


def validation_args(role, settings):
    """Fixed permissions profile; no global settings or arbitrary command templates (task_execution.permission_args)."""
    return te.permission_args(role, settings)

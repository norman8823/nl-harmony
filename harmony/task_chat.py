"""Start and approve a task's execution from chat, through the board's own guarded services.

Chat is another surface on the same engine, not another orchestrator. The connected adapter's
`offer_task_execution` and `decide_task_execution` tools (local_mcp.py) reach two Companion routes
(POST /api/tasks/<id>/chat/offer and /chat/decide), which call only what the board already uses:

    offer   readiness and preparation (task_readiness), then the board's Start in offer mode
            (`task_execution.kickoff(launch=False)`): an unauthorized To Do task gets the same revision-bound
            task_execute request and launch intent a board Start records; an authorized one is only shown.
            When the checkout is busy, the queue's request-only path (`request_execution`) instead. An offer
            never claims, dispatches, queues or grants anything.
    decide  the human's explicit chat answer to exactly that offer: `store.Board.decide` (via "chat") on its
            bound request, then `task_execution.after_decision`, which continues exactly the Start that request
            answered, as the board's Approve does. A busy checkout queues the approved task (`task_queue.enqueue`;
            the caller advances the queue, which dispatches only when the checkout is free) or reports its hold.

A pending request that still offers exactly the current terms is presented again when only the checkout's
availability changed, whichever path issued it, so a free/busy flip never replaces an offer or asks for consent twice.

Retries reconcile the same request: a repeated decision is reported as recorded (store), an interrupted
continuation is finished from the still-pending launch intent, and a claim that was made but never dispatched is
dispatched by replaying its own Start request (`replay_start`), which `begin_dispatch` turns into at most one
worker. Decline or defer starts nothing. When the bound terms changed (binding, definition, settings, revision) the
decision is refused and a fresh offer is returned, also when they changed after the approval was recorded but before
its Start claimed: consent is never carried over to changed work. Checkout occupancy is checked again under the
board and ledger locks at the moment of the claim, so overlapping approvals queue instead of competing. Final acceptance,
commit, merge and deployment stay separate gates.
"""

from __future__ import annotations

import secrets
import copy

from harmony import task_execution as te, task_queue, task_readiness

store = te.store

VIA = "chat"
DECISIONS = ("approve", "defer", "request_changes")
NEXT_OFFER = "Show this offer and open its Companion card for the operator's decision."


def new_request_id(task_id: int) -> str:
    return f"chat-{task_id}-{secrets.token_hex(8)}"


def _request(ticket: dict, request_id: object) -> dict | None:
    found = [r for r in ticket.get("approval_requests") or [] if isinstance(r, dict) and r.get("id") == request_id
             and r.get("action") == "task_execute"]
    return found[0] if len(found) == 1 else None


def _terms(request: dict | None) -> dict | None:
    """What an explicit chat decision must name: the bound request and the exact offer it carries."""
    if request is None:
        return None
    return {"approval_request_id": request["id"], "gate_id": request.get("gate_id"),
            "binding_token": request.get("binding_token"),
            "execution_sha": store._dict(request.get("execution_offer")).get("execution_sha")}


def _current_sha(config: dict, ticket: dict) -> str:
    settings = te.effective_settings(config, ticket)[0]
    return te.execution_digest(ticket, settings)


def _holding_request(board, config: dict, task_id: int, ticket: dict, revision: int) -> dict | None:
    """The pending task_execute request that still offers exactly the current terms, whichever path issued it.

    Approving either kind continues the same way in `decide` (a Start request's intent, or a fresh guarded Start
    covered by the approval), so a change in checkout availability alone never replaces it.
    """
    sha = _current_sha(config, ticket)
    graph_raw = board.graph_raw(task_id)
    for request in board._requests(task_id, ticket):
        if (request.get("state") == "pending" and request.get("action") == "task_execute"
                and store._dict(request.get("execution_offer")).get("execution_sha") == sha
                and store.binding_holds(request.get("binding"), ticket, revision, graph_raw, action="task_execute")):
            return request
    return None


def _awaiting(out: dict, request: dict, held: str | None) -> dict:
    return {**out, "offer": store._dict(request.get("execution_offer")) or None, "hold": held or None,
            "on_approve": "queue" if held else "start", "state": "awaiting_approval", "terms": _terms(request),
            "next": NEXT_OFFER,
            "message": ("Execution approval needed for exactly this offer. "
                        + (f"The checkout is busy ({held}): approving queues the task to run once it is free. "
                           if held else "Approving starts the same guarded workflow as the board's Start. ")
                        + "Nothing has started")}


def offer(board, config: dict, task_id: object, *, request_id: object = None, actor: str, now: str, live=(),
          probe=None, hold=None, admit=None, additional_budget=None, run_only=None) -> dict:
    """The task's execution offer for chat. Never launches, queues or grants.

    `hold` is the checkout's admission answer, taken outside every lock (the queue's slot check and the branch
    check); `admit` the branch check kickoff re-evaluates under its locks.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    if request_id is None:
        request_id = new_request_id(task_id)
    if not te.valid_request_id(request_id):
        raise te.ExecutionError("request_id (8-80 letters, digits, - or _) is required")
    ticket = board.read_ticket(task_id)
    board_state = store._normalise_board(ticket.get("board"), ticket)
    revision = board_state["revision"]
    report = task_readiness.readiness(board, config, task_id, live=live, probe=probe)
    out = {"task_id": task_id, "title": ticket.get("title"), "request_id": request_id, "revision": revision,
           "stage": board_state["stage"], "status": ticket.get("status"), "launched": False,
           "definition": {"scope": report["definition"]["scope"],
                          "acceptance_criteria": report["definition"]["acceptance_criteria"],
                          "provenance": report["definition"]["provenance"]},
           "readiness": {"ready": report["ready"], "problems": report["problems"], "actions": report["actions"]}}

    def awaiting(request, held):
        # Preparation can persist the task-only operation and advance the
        # ticket revision. Return its current report, not the earlier paused
        # repository guidance or pre-preparation revision.
        fresh = task_readiness.readiness(board, config, task_id, live=live, probe=probe)
        current = {**out, "revision": fresh["revision"],
                   "readiness": {k: fresh[k] for k in ("ready", "problems", "actions")}}
        return _awaiting(current, request, held)
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active")
    if active:
        from . import task_budget
        out["budget_terms"] = task_budget.view(ledger, active, board.runs_dir)
        out["effective_budget"] = te.effective_budget(active)
    if (active and te.recovery_route(active) == "progress") or te.task_activity(live, task_id):
        return {**out, "state": "already_active", "workflow_id": (active or {}).get("workflow_id"),
                "message": "This task already has work claimed or running; nothing was offered or started again"}
    if not report["definition"]["complete"]:
        preparation = task_readiness.prepare(board, task_id, expected_revision=revision, now=now, via=VIA)
        return {**out, "state": "needs_definition", "preparation": preparation,
                "message": "Not offered: " + (report["definition"]["next_step"] or "the definition is incomplete")
                           + ". Nothing was started"}
    from . import task_transition, task_validation_amendment
    if task_validation_amendment.saved_scope_candidate(ledger):
        recovery = task_validation_amendment.offer_saved_scope(board, config, task_id, actor=actor, now=now, live=live)
        if recovery:
            request = recovery["approval_request"]
            return {**awaiting(request, None), "state": "awaiting_approval" if request["state"] == "pending"
                    else "approved_waiting", "message": recovery["message"]}
    transition = task_transition.plan(board, config, task_id)
    if transition['state'] == 'fresh_waiting':
        return {**awaiting(transition['request'], hold() if hold else None),
                'state': 'approved_waiting', 'message': 'Existing task-specific approval retained; waiting for safe admission. Nothing launched.'}
    if transition["state"] in ("held", "uncertain"):
        return {**out, "state": transition["state"], "workflow_id": active["workflow_id"],
                "message": active.get("reason") or "Recorded gate or worker ownership requires resolution"}
    if transition["state"] == "resume":
        intent = ledger.get('pending_intent') or {}
        amendment = _request(ticket, intent.get('approval_request_id')) if intent.get('validation_amendment') else None
        if amendment and amendment.get('state') in ('pending', 'approved'):
            return {**awaiting(amendment, None),
                    'state': 'awaiting_approval' if amendment['state'] == 'pending' else 'approved_waiting',
                    'message': 'Approve the exact task-only validation exceptions to resume independent review.'}
        from . import task_budget
        workflow = transition["workflow"]
        budget = task_budget.view(ledger, workflow, board.runs_dir)
        if budget:
            out['budget_terms'] = budget
        elif additional_budget is not None:
            return {**out, 'state': 'budget_authorization_required',
                    'additional_budget': te.additional_budget_limits(additional_budget),
                    'message': 'Record the increment in Companion or with nlh task extend-budget. No increment was applied.'}
        request = _request(ticket, store._dict(workflow.get("authorization")).get("approval_request_id"))
        return {**out, "state": "authorized_resume", "workflow_id": workflow["workflow_id"],
                "offer": {**copy.deepcopy((request or {}).get("execution_offer") or {}),
                          'budget': te.effective_budget(workflow), **({'budget_terms': budget} if budget else {})}, "terms": _terms(request),
                "recovery": {"decision_sha": te._digest(te._environment_hold(board, task_id, workflow)),
                             "stop_sha": te.recovery_stop_sha(workflow), "reason": workflow.get("reason")},
                "message": "Existing approval is retained. Continue verifies ownership, Stop, terms, budget and the recorded blocker before recovery; nothing has launched."}
    if transition["state"] in ("additional_offer", "awaiting_approval", "approved_waiting", "recovering"):
        prepared = task_transition.prepare(board, config, task_id, expected_revision=revision, actor=actor, now=now, live=live,
                                           additional_budget=additional_budget, run_only=run_only)
        request = prepared["approval_request"]
        return {**awaiting(request, hold() if hold else None), "revision": board.read_ticket(task_id)["board"]["revision"],
                "state": "awaiting_approval" if request["state"] == "pending" else transition["state"],
                "message": prepared["message"]}
    pending = _holding_request(board, config, task_id, ticket, revision)
    if pending is not None and store._dict(pending.get("execution_offer")).get("continuation"):
        return awaiting(pending, hold() if hold is not None else None)
    if board_state["stage"] != "Next" or ticket.get("status") in ("DONE", store.CANCELLED) or board_state.get(
            "archived"):
        return {**out, "state": "not_todo",
                "message": f"Task #{task_id} is in {board_state['stage']} ({ticket.get('status')}); only an open To Do "
                           "card is offered for execution. Nothing was started"}
    if task_queue.contains(board, task_id):
        pending = next((r for r in board._requests(task_id, ticket) if r.get("state") == "pending"
                        and r.get("action") == "task_execute"), None)
        return {**out, "state": "queued", "on_approve": "queue", "terms": _terms(pending),
                "offer": store._dict((pending or {}).get("execution_offer")) or None,
                "message": f"Task #{task_id} is already in the execution queue"
                           + ("; its execution approval is pending" if pending else "") + ". Nothing was started"}
    held = hold() if hold is not None else None
    pending = _holding_request(board, config, task_id, ticket, revision)
    if pending is not None and (pending.get("via") == "preparation") != bool(held):
        # The checkout's availability changed since this exact offer was made; the other path would supersede it.
        return awaiting(pending, held)
    if held:
        # Busy: the queue's own request-only path, so approving queues the task instead of starting it now.
        result = te.request_execution(board, config, task_id, expected_revision=revision, actor=actor, now=now,
                                      live=live, probe=probe)
        on_approve = "queue"
    else:
        result = te.kickoff(board, config, task_id, request_id=new_request_id(task_id), expected_revision=revision,
                            actor=actor, now=now, live=live, probe=probe, admit=admit, launch=False)
        on_approve = "start"
        if result["outcome"] == "not_admitted":  # the checkout became busy under the locks; nothing was written
            held = "; ".join(result.get("problems") or [])
            if pending is not None:
                return awaiting(pending, held)
            result = te.request_execution(board, config, task_id, expected_revision=revision, actor=actor, now=now,
                                          live=live, probe=probe)
            on_approve = "queue"
    if result["outcome"] == "awaiting_approval":
        return awaiting(result["approval_request"], held)
    out.update(offer=result.get("settings"), hold=held or None, on_approve=on_approve)
    outcome = result["outcome"]
    if outcome in ("authorized", "already_authorized"):
        return {**out, "state": "authorized", "authorization": result.get("authorization"),
                "terms": {"approval_request_id": None, "execution_sha": (result.get("settings") or {}).get(
                    "execution_sha")}, "next": "Use decide_task_execution to continue this existing grant.",
                "message": "Execution of exactly this offer is already authorized; nothing has started. Continuing "
                           + ("queues it until the checkout is free" if held else "starts it now")}
    if outcome == "already_active":
        return {**out, "state": "already_active", "workflow_id": result.get("workflow_id"),
                "message": result.get("message")}
    return {**out, "state": "missing_config", "problems": result.get("problems") or [],
            "message": result.get("message") or "Not offered; nothing was started"}


def _reoffer(board, config: dict, task_id: int, why: str, **common) -> dict:
    fresh = offer(board, config, task_id, **common)
    return {"task_id": task_id, "state": "reoffered", "launched": False, "reason": why, "offer": fresh,
            "message": f"Not started: {why}. The current offer is returned for a fresh explicit decision; the earlier "
                       "consent does not carry over"}


def _enqueue(board, config: dict, task_id: int, base: dict, held: str, *, actor: str, now: str, live,
             probe) -> dict:
    """The approved task waits in the execution queue while the checkout is busy, or its real hold is reported."""
    latest = board.read_ticket(task_id)
    current = store._normalise_board(latest.get("board"), latest)["revision"]
    result = task_queue.enqueue(board, config, task_id, expected_revision=current, actor=actor, now=now,
                                live=live, probe=probe)
    if not result["queued"]:
        return {**base, "state": "held", "hold": held, "problems": result.get("problems"),
                "message": f"Approved, but not queued or started: {result['message']}"}
    return {**base, "state": "queued", "queued": True, "hold": held, "position": result.get("position"),
            "message": f"Approved. The checkout is busy ({held}), so Task #{task_id} was queued at position "
                       f"{result.get('position')}; it starts once the checkout is free"}


def decide(board, config: dict, task_id: object, *, request_id: object, decision: object,
           approval_request_id: object = None, binding_token: object = None, execution_sha: object = None,
           expected_revision: object = None, note: object = None, actor: str, now: str, live=(), probe=None,
           hold=None, admit=None, environment_resolution=None, operator=True) -> dict:
    """Record the user's explicit chat decision on the offer and continue exactly that Start, once.

    Returns {state, kickoff?, queue?...}; the caller dispatches `kickoff` when it says so and advances the queue
    when `queued` is true, after every lock is released, as the board does.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    if decision not in DECISIONS:
        raise te.ExecutionError(f"decision must be one of {', '.join(DECISIONS)}")
    if not te.valid_request_id(request_id):
        raise te.ExecutionError("request_id from offer_task_execution is required")
    if not isinstance(execution_sha, str) or not execution_sha:
        raise te.ExecutionError("execution_sha from the offer's terms is required: decide exactly what was offered")
    common = {"request_id": new_request_id(task_id), "actor": actor, "now": now, "live": live, "probe": probe,
              "hold": hold, "admit": admit}
    base = {"task_id": task_id, "request_id": request_id, "decision": decision, "launched": False}
    ticket = board.read_ticket(task_id)
    request = None
    if approval_request_id is not None:
        request = _request(ticket, approval_request_id)
        if request is None:
            raise te.ExecutionError(f"Task #{task_id} has no execution request {approval_request_id!r}", code=404)
        offered = store._dict(request.get("execution_offer")).get("execution_sha")
        if offered != execution_sha or (binding_token is not None and binding_token != request.get("binding_token")):
            return _reoffer(board, config, task_id, "the decision names other terms than this request offered",
                            **common)
        state = request.get("state")
        if state in ("superseded",) or (state in ("deferred", "changes_requested") and decision == "approve"):
            return _reoffer(board, config, task_id, f"execution request {request['id']} is {state}", **common)
        if state == "approved" and decision != "approve":
            raise te.ExecutionError(f"execution request {request['id']} is already approved; a decision is final. "
                                    "Use Cancel to stop the task", code=409)
        if state == "pending":
            if not operator:
                return {**base, "state": "approval_required",
                        "message": "Review and decide this existing offer in Companion. No decision was recorded."}
            if (decision == "approve" and not request.get('execution_offer', {}).get('validation_amendment')
                    and offered != _current_sha(config, ticket)):
                return _reoffer(board, config, task_id, "the task or its effective settings changed since the offer",
                                **common)
            try:
                board.decide(task_id, request_id=request["id"], action="task_execute", gate=request.get("gate_id"),
                             binding=request.get("binding_token"), decision=decision, note=note, actor=actor,
                             now=now, via=VIA)
            except store.StoreError as exc:
                if exc.code == 409 and "stale" in exc.message:
                    return _reoffer(board, config, task_id, exc.message, **common)
                raise
        if decision != "approve":
            closed = te.after_decision(board, config, task_id, approval_request_id=request["id"], decision=decision,
                                       actor=actor, now=now, live=live, probe=probe)
            return {**base, "state": "declined", "kickoff": closed,
                    "message": f"Execution {decision.replace('_', ' ')}: nothing was started"}
    elif decision != "approve":
        return {**base, "state": "declined", "message": "Not approved: nothing was recorded or started"}
    elif execution_sha != _current_sha(config, ticket):
        return _reoffer(board, config, task_id, "the task or its effective settings changed since the offer", **common)

    if request and request.get('execution_offer', {}).get('validation_amendment') and environment_resolution is None:
        kicked = te.after_decision(board, config, task_id, approval_request_id=request['id'], decision='approve',
                                   actor=actor, now=now, live=live, probe=probe, admit=admit)
        return {**base, 'state': 'started' if (kicked or {}).get('dispatch') else 'approved_waiting',
                'kickoff': kicked, 'launched': bool((kicked or {}).get('dispatch')),
                'message': (kicked or {}).get('message', 'The validation amendment is already recorded.')}

    # Approved (now or by an earlier delivery of this same decision): reconcile before starting anything new.
    from . import task_transition
    transition = task_transition.plan(board, config, task_id)
    if transition['state'] == 'resume' and request and request.get('state') == 'approved':
        kicked = task_transition.continue_task(board, config, task_id, actor=actor, now=now, live=live, probe=probe,
            launch=True, environment_resolution=environment_resolution, admit=admit)
        return {**base, 'state': 'started' if kicked.get('dispatch') else 'held', 'kickoff': kicked,
                'launched': bool(kicked.get('dispatch')), 'message': kicked.get('message')}
    if request and request.get('execution_offer', {}).get('scoped_execution') and not request['execution_offer'].get('continuation'):
        from . import task_transition
        kicked = task_transition.start_fresh(board, config, task_id, approval_request_id=request['id'],
                                            actor=actor, now=now, live=live, probe=probe, admit=admit)
        return {**base, 'state': 'started' if kicked.get('dispatch') else 'approved_waiting',
                'kickoff': kicked, 'launched': bool(kicked.get('dispatch')), 'message': kicked.get('message')}
    if task_queue.contains(board, task_id):
        return {**base, "state": "queued", "queued": True,
                "message": f"Task #{task_id} is in the execution queue; it runs once the checkout is free"}
    if request and store._dict(request.get("execution_offer")).get("continuation"):
        from . import task_transition
        if task_transition.plan(board, config, task_id)["state"] == "resume":
            kicked = task_transition.continue_task(board, config, task_id, actor=actor, now=now, live=live, probe=probe, launch=True,
                environment_resolution=environment_resolution, admit=admit)
            return {**base, "state": "started" if kicked.get("dispatch") else "held", "kickoff": kicked,
                    "launched": bool(kicked.get("dispatch")), "message": kicked.get("message")}
        kicked = te.after_decision(board, config, task_id, approval_request_id=request["id"], decision="approve",
                                  actor=actor, now=now, live=live, probe=probe, admit=admit)
        if kicked:
            return {**base, "state": "approved_waiting" if kicked["outcome"] == "not_admitted" else "started",
                    "kickoff": kicked, "launched": bool(kicked.get("dispatch")), "message": kicked.get("message")}
    held = hold() if hold is not None else None
    if held:
        if not task_queue._authorized(board, config, task_id)[0]:
            return _reoffer(board, config, task_id, "the task, its settings or its card changed since the approval",
                            **common)
        return _enqueue(board, config, task_id, base, held, actor=actor, now=now, live=live, probe=probe)

    def admit_claim():
        # Re-checked under the board and ledger locks, so overlapping approvals never claim competing workflows.
        return ((admit() if admit is not None else None)
                or task_queue.slot_problem(board, live, probe_workers=True, exclude=task_id))

    kicked = None
    if request is not None:
        # The launch intent the approved request answered, if an interrupted delivery left it pending.
        kicked = te.after_decision(board, config, task_id, approval_request_id=request["id"], decision="approve",
                                   actor=actor, now=now, live=live, probe=probe, admit=admit, admit_claim=admit_claim)
        if kicked is None:  # already continued: replay the Start it continued (dispatches only an undispatched claim)
            started = te.approved_start(board.read_ticket(task_id), request["id"])
            kicked = te.replay_start(board, task_id, started) if started else None
    if kicked is None:
        kicked = te.replay_start(board, task_id, request_id)
    if kicked is not None and (kicked.get("terms_changed") or kicked["outcome"] == "not_authorized"):
        # The approval does not cover the current terms (a retry replays that answer): offer them afresh.
        return _reoffer(board, config, task_id, kicked.get("reason") or "the task or its effective settings "
                        "changed since the approval", **common)
    if kicked is not None and kicked["outcome"] == "not_admitted":
        return _enqueue(board, config, task_id, base, "; ".join(kicked.get("problems") or []), actor=actor,
                        now=now, live=live, probe=probe)
    if kicked is None:
        latest = board.read_ticket(task_id)
        revision = expected_revision if request is None else store._normalise_board(latest.get("board"),
                                                                                     latest)["revision"]
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise te.ExecutionError("expected_revision from the offer is required to start an authorized task")
        try:
            kicked = te.kickoff(board, config, task_id, request_id=request_id, expected_revision=revision,
                                actor=actor, now=now, live=live, probe=probe, admit=admit_claim,
                                request_approval=False)
        except store.StaleEdit:
            return _reoffer(board, config, task_id, "the card changed since the offer", **common)
        if kicked["outcome"] == "not_authorized":
            return _reoffer(board, config, task_id, kicked["reason"], **common)
        if kicked["outcome"] == "not_admitted":
            return _enqueue(board, config, task_id, base, "; ".join(kicked.get("problems") or []), actor=actor,
                            now=now, live=live, probe=probe)
    state = {"dispatched": "started"}.get(kicked["outcome"], kicked["outcome"])
    return {**base, "state": state, "kickoff": kicked, "launched": bool(kicked.get("dispatch")),
            "message": kicked.get("message")}

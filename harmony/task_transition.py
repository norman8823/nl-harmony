"""Shared managed transition planning and recoverable activation in the execution ledger.

Preparation never admits a worker. Approval covers semantic execution terms; graph
placement and evidence freshness are not a second consent. All durable work uses
the existing board -> ledger -> graph locks and the existing dispatch token/lock.
"""
from __future__ import annotations

import copy
import hashlib
import os
import tempfile
from pathlib import Path

from . import task_execution as te


def plan(board, config, task_id):
    """Read-only next obligation, independent of lane, queue pause and checkout occupancy."""
    ticket = board.read_ticket(task_id)
    ledger = te.Ledger(board.workflow, task_id).load()
    if te.store.cancellation_problem(ticket) or ledger.get("cancel"):
        return {"state": "blocked", "reason": "Task cancellation must be resolved explicitly"}
    intent = ledger.get("pending_intent") or {}
    if intent.get('fresh'):
        request = next((r for r in board._requests(task_id, ticket)
                        if r.get('id') == intent.get('approval_request_id')), None)
        if request and request.get('state') == 'approved':
            return {'state': 'fresh_waiting', 'request': request, 'intent': intent}
    if intent.get("continuation"):
        request = next((r for r in board._requests(task_id, ticket)
                        if r.get("id") == intent.get("approval_request_id")), None)
        if request and request.get("state") in ("pending", "approved"):
            return {"state": "recovering" if intent.get("activation") else
                    "approved_waiting" if request["state"] == "approved" else "awaiting_approval",
                    "request": request, "intent": intent}
    active = ledger.get("active")
    if active:
        return {"state": te.recovery_route(active), "workflow": active}
    last = (ledger.get("history") or [{}])[-1]
    graph, why = te._load_graph(board, task_id)
    if why:
        return {"state": "blocked", "reason": why}
    if last.get("outcome") == "review_failed" and te.review_exhausted(graph, last):
        from . import task_continuation
        try:
            task_continuation._eligible(board, task_id, ticket, ledger, graph)
        except te.ExecutionError as exc:
            return {"state": "blocked", "reason": exc.message}
        return {"state": "additional_offer", "workflow": last, "graph": graph}
    return {"state": "ordinary"}


def stop_snapshot(board, task_id):
    from . import project_settings, task_queue, task_projects
    root = task_projects.repository(board, task_id)
    if root is None:
        raise te.ExecutionError("A scoped run requires an unambiguous repository")
    controls = project_settings.load(board)
    row = controls.get("projects", {}).get(str(root.resolve()), {})
    if row.get("mode") != "managed" and project_settings.repository_controls(board):
        raise te.ExecutionError("A scoped run permits pause bypass only; choose Managed for this repository first")
    queue = task_queue.QueueStore(board.workflow).load()
    return {"task_id": int(task_id), "repository": str(root.resolve()),
            "queue_stop": copy.deepcopy(queue.get("orchestration_stop")),
            "stop_generation": queue.get("stop_generation", 0),
            "repository_stop_generation": row.get("stop_generation", 0)}


def scoped_allowed(board, task_id, settings):
    """An operation-scoped pause exception, revoked by a subsequent Stop or repository pause."""
    scope = (settings or {}).get("scoped_execution")
    if not isinstance(scope, dict) or not scope.get("operation_id") or scope.get("task_id") != int(task_id):
        return False
    try:
        current = stop_snapshot(board, task_id)
        return all(scope.get(k) == v for k, v in current.items())
    except (OSError, ValueError, te.store.StoreError):
        return False


def preparation_problem(board, task_id):
    """Preparation may pass pause, never Off/Track only or an ambiguous repository."""
    from . import project_settings, task_projects
    problem = project_settings.managed_problem(board, task_id)
    root = task_projects.repository(board, task_id)
    if root is not None:
        row = project_settings.preference(board, root)
        if row.get('mode') == 'managed' and row.get('paused'):
            return None
    return problem


def paused(board, task_id):
    from . import project_settings, task_projects, task_queue
    queue = task_queue.QueueStore(board.workflow).load()
    root = task_projects.repository(board, task_id)
    row = project_settings.preference(board, root) if root is not None else {}
    return bool(queue.get('operator_pause') or queue.get('orchestration_stop') or row.get('paused'))


def fresh_ticket(board, config, task_id, ticket, *, run_only=None):
    """Project fresh offer terms without granting authority or changing persistent control state."""
    proposed = copy.deepcopy(ticket)
    if proposed.get('execution_continuation'):
        return proposed
    if run_only is None:
        run_only = paused(board, task_id) or bool(ticket.get('execution_scoped_run'))
    if run_only:
        proposed.pop('execution_scoped_run', None)
        settings, problems = te.effective_settings(config, proposed)
        if problems:
            raise te.ExecutionError('; '.join(problems))
        stop = stop_snapshot(board, task_id)
        operation = 'fresh-' + te._digest({'execution': te.execution_digest(proposed, settings), 'stop': stop})
        proposed['execution_scoped_run'] = {**stop, 'operation_id': operation}
    return proposed


def scoped_authority_problem(board, task_id, settings, authorization):
    if not (settings or {}).get('scoped_execution'):
        return None
    if not scoped_allowed(board, task_id, settings):
        return 'A subsequent Stop revoked this operation\'s task-specific permission; prepare a new offer'
    if authorization[0] != 'authorized_approval':
        return 'Task-specific execution approval is required for this operation while general dispatch is paused'
    return None


def start_fresh(board, config, task_id, *, approval_request_id, actor, now, live=(), probe=None, admit=None):
    """Persist one explicit fresh launch intention, then use ordinary recoverable Start activation."""
    from . import task_projects, task_continuation
    board, config = task_projects.context(board, config, task_id)
    ls = te.Ledger(board.workflow, task_id)
    with te.store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        te._settle_start_ticket(board, task_id, ledger, ls)
        ticket = board.read_ticket(task_id)
        request = te.store._approved_request(ticket, approval_request_id)
        settings, problems = te.effective_settings(config, ticket)
        digest = te.execution_digest(ticket, settings)
        scope = settings.get('scoped_execution') or {}
        if not request or request['execution_offer'].get('execution_sha') != digest or not scope:
            raise te.ExecutionError('No approved matching task-specific fresh operation', code=409)
        known = ledger['requests'].get(scope['operation_id'])
        active = ledger.get('active') or {}
        if active.get('authorization', {}).get('approval_request_id') == approval_request_id:
            known = ledger['requests'].get(active.get('request_id')) or known
        if not known:
            prior = next((row for row in reversed(ledger.get('history', []))
                          if row.get('authorization', {}).get('approval_request_id') == approval_request_id), None)
            if prior:
                known = ledger['requests'].get(prior.get('request_id'))
        if known:
            return te._replayed(board, task_id, ledger, known)
        auth = te.authorization(ticket, ticket['board']['revision'], digest, ledger)
        why = scoped_authority_problem(board, task_id, settings, auth)
        if problems or why:
            raise te.ExecutionError('; '.join(problems + ([why] if why else [])), code=409)
        pending = ledger.get('pending_intent')
        if pending and pending.get('approval_request_id') != approval_request_id:
            raise te.ExecutionError('Another execution operation is pending; reconcile it first', code=409)
        ledger['pending_intent'] = {'fresh': True, 'request_id': (pending or {}).get('request_id') or scope['operation_id'],
            'approval_request_id': approval_request_id, 'execution_sha': digest, 'at': now}
        ls.write(ledger)
    return te.after_decision(board, config, task_id, approval_request_id=approval_request_id,
        decision='approve', actor=actor, now=now, live=live, probe=probe,
        admit_claim=lambda: task_continuation.admission_problem(board, task_id, live, admit))


def prepare(board, config, task_id, *, expected_revision, actor, now, live=(),
            additional_budget=None, run_only=None):
    """One request-only continuation offer for every interface; no card movement or admission."""
    from . import task_continuation as tc, task_queue, project_settings, task_projects
    task_id = te.store.parse_task_id(task_id)
    board, config = task_projects.context(board, config, task_id)
    decision = plan(board, config, task_id)
    if decision.get("request"):
        request = decision["request"]
        if type(expected_revision) is not int:
            raise te.ExecutionError("expected_revision must be an integer")
        terms = decision["intent"]["continuation"]
        proposed = tc._execution_ticket(board.read_ticket(task_id), terms)
        current, problems = te.effective_settings(config, proposed)
        changed = (problems or te.execution_digest(proposed, current) != decision["intent"]["execution_sha"]
                   or (additional_budget is not None and additional_budget != terms.get("additional_budget"))
                   or (run_only is not None and run_only != bool(terms.get("run_only"))))
        if not changed:
            return {"task_id": task_id, "outcome": decision["state"], "dispatch": False, "replayed": True,
                    "approval_request": copy.deepcopy(request), "settings": copy.deepcopy(request["execution_offer"]),
                    "message": "Existing continuation operation; approval is retained" if request["state"] == "approved"
                    else "This complete continuation offer is already awaiting your decision"}
        if decision["intent"].get("activation"):
            raise te.ExecutionError("Material execution terms changed during interrupted activation; resolve the recorded conflict before dispatch", code=409)
        ledger = te.Ledger(board.workflow, task_id).load()
        graph, why = te._load_graph(board, task_id)
        if why: raise te.ExecutionError(why, code=409)
        tc._eligible(board, task_id, board.read_ticket(task_id), ledger, graph)
        decision = {"state": "additional_offer", "workflow": ledger["history"][-1], "graph": graph}
    if decision["state"] != "additional_offer":
        raise te.ExecutionError(decision.get("reason") or "No exhausted continuation obligation is recorded", code=409)
    row, graph = decision["workflow"], decision["graph"]
    ticket = board.read_ticket(task_id)
    attempt = row["attempts"][-1]
    doc = te._read_json_file(board.workflow / "executions" / str(task_id) / (attempt["run_id"] + ".review.json"))
    if not doc:
        raise te.ExecutionError("Last validation/review evidence cannot be read; no terms guessed", code=409)
    validation = tc.offered_validation(config, ticket)
    base = copy.deepcopy(ticket); base.pop("execution_continuation", None)
    settings, problems = te.effective_settings(config, base)
    if problems:
        raise te.ExecutionError("; ".join(problems))
    allowance = te.additional_budget_limits((settings.get("budget") or {"max_minutes": 20}) if additional_budget is None else additional_budget)
    queue = task_queue.QueueStore(board.workflow).load()
    if run_only is None:
        run_only = bool(project_settings.managed_problem(board, task_id) or queue.get("operator_pause")
                        or queue.get("orchestration_stop"))
    ref = os.path.relpath(board.workflow / "executions" / str(task_id) / (attempt["run_id"] + ".review.json"),
                          board.project_root)
    scope = ("Preserve and validate the existing implementation. Complete all required validation and independent "
             "review, then reproduce and correct actionable findings and return to independent review within the "
             "approved additional allowance. Preserve the original execution and all evidence. No commit, push, "
             "merge, publication or release. Historical validator failures are not independent reviews. "
             "Last recorded " + ("validation: " if doc.get("source") == "validation" else "review: ") + str(doc.get("summary") or "No summary")[:1200])
    operation = "continue-" + te._digest({"workflow": row["workflow_id"], "definition": ticket.get("scope"),
        "criteria": ticket.get("acceptance_criteria"), "settings": settings, "allowance": allowance,
        "run_only": run_only, "declined": [(r.get("id"), r.get("state")) for r in ticket.get("approval_requests", [])
            if r.get("state") in ("deferred", "changes_requested", "superseded")
            and te.store._dict(te.store._dict(r.get("execution_offer")).get("continuation")).get("previous_workflow") == row["workflow_id"]]})
    return tc.request(board, config, task_id, request_id=operation, expected_revision=expected_revision,
        scope=scope, evidence=[ref], validation=validation, actor=actor, now=now, live=live,
        reuse_implementation=True, runs_dir=board.runs_dir, additional_budget=allowance, run_only=run_only)


def activate_locked(board, config, task_id, ledger, ls, intent, *, approval_request_id,
                    actor, now, live=(), probe=None, admit=None):
    """Finish the same approved operation after any interrupted write; never authorizes a new one."""
    from . import task_continuation as tc, task_evidence
    ticket = board.read_ticket(task_id)
    continuation = intent["continuation"]
    request = te.store._approved_request(ticket, approval_request_id)
    if not request or te.store._dict(request.get("execution_offer")).get("continuation") != continuation:
        raise te.ExecutionError("No approved matching continuation operation", code=409)
    lock = te._worker_lock(board.workflow, task_id)
    if lock is None:
        return {"task_id": task_id, "outcome": "not_admitted", "dispatch": False,
                "problems": ["Worker ownership is still held; wait for recorder/worker evidence"],
                "message": "Approved; waiting for known worker ownership to settle"}
    try:
        with te._graphs(board).locked(str(task_id)):
            if te.task_activity(live, task_id):
                raise te.ExecutionError("Live or uncertain recorder evidence prevents another worker", code=409)
            proposed = tc._execution_ticket(ticket, continuation)
            settings, problems = te.effective_settings(config, proposed)
            problems += te.definition_problems(proposed) + te.dependency_problems(board, proposed)
            problems += te.capability_problems(board.project_root, settings, probe)
            digest = te.execution_digest(proposed, settings)
            if problems or digest != intent["execution_sha"]:
                raise te.ExecutionError("Approved semantic terms changed or access unavailable: " +
                                        "; ".join(problems or ["definition/provider/operations/limits changed"]), code=409)
            from . import project_settings
            if continuation.get("run_only") and not scoped_allowed(board, task_id, settings):
                raise te.ExecutionError("A subsequent Stop revoked this operation's scoped run permission", code=409)
            held = tc.admission_problem(board, task_id, live, admit)
            if not scoped_allowed(board, task_id, settings):
                held = project_settings.managed_problem(board, task_id) or held
            if held:
                return {"task_id": task_id, "outcome": "not_admitted", "dispatch": False,
                        "problems": [held], "message": "Approved; waiting: " + held}
            journal = intent.get("activation")
            graph, why = te._load_graph(board, task_id)
            if why:
                raise te.ExecutionError(why, code=409)
            archive = board.workflow / "executions" / str(task_id) / (continuation["previous_workflow"] + ".graph.json")
            if not journal:
                tc._eligible(board, task_id, ticket, ledger, graph, continuation)
                auth = te.authorization(ticket, te.store._normalise_board(ticket.get("board"), ticket)["revision"], digest, ledger)
                if auth[:2] != ("authorized_approval", approval_request_id):
                    raise te.ExecutionError("The continuation's original approval no longer holds: " + auth[2], code=409)
                # Evidence changes invalidate verification, not consent. The successful writer record itself is immutable.
                adoption = proposed.get("execution_adoption")
                if adoption:
                    source = board.project_root / adoption["record"]
                    if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != adoption["record_sha256"]:
                        raise te.ExecutionError("Adopted writer record changed; provenance must be resolved", code=409)
                    if task_evidence.FINGERPRINT(board.project_root) is None:
                        raise te.ExecutionError("Current checkout cannot be verified for implementation adoption", code=409)
                created = te._stamp()
                new_graph = (te.adopted_graph(task_id, correction_ceiling=settings["correction_ceiling"],
                    created_at=created, run_ids=[adoption["run_id"]], evidence=[os.path.relpath(archive, board.project_root), adoption["record"]])
                    if adoption else te.task_graph.new_graph(str(task_id), correction_ceiling=settings["correction_ceiling"], investigators=0, release=True))
                if not adoption:
                    new_graph["created_at"] = new_graph["updated_at"] = created
                journal = intent["activation"] = {"operation_id": intent["request_id"], "at": now,
                    "old_graph": (board.workflow / "graphs" / f"{task_id}.json").read_text(),
                    "old_graph_sha": te._digest(graph), "new_graph": new_graph, "execution_sha": digest,
                    "authorization": auth, "state": "approved"}
                ls.write(ledger)  # durable BEFORE the first archive/graph/ticket write
            if graph is None or te._digest(graph) not in (journal["old_graph_sha"], te._digest(journal["new_graph"])):
                raise te.ExecutionError("Activation found a conflicting graph; preserved for diagnosis", code=409)
            preserve_graph(archive, journal["old_graph"].encode())
            journal["state"] = "archived"; ls.write(ledger)
            if te._digest(graph) == journal["old_graph_sha"]:
                te._graphs(board).write(journal["new_graph"])
            journal["state"] = "graph_installed"; ls.write(ledger)
            metadata = te.store._normalise_board(ticket.get("board"), ticket)
            if not any(e.get("action") == "kickoff" and e.get("approval_request_id") == approval_request_id
                       for e in board._audit(task_id, ticket)):
                proposed["board"], entry = te._kickoff_entry(metadata, metadata["revision"] + 1, actor, now,
                    outcome="continued", previous_workflow=continuation["previous_workflow"],
                    preserved_graph=os.path.relpath(archive, board.project_root), approval_request_id=approval_request_id)
                proposed["board"].update(gate=None, next_action="Validate preserved implementation, then independent review and bounded corrections.")
                proposed["history"] = board._audit(task_id, ticket) + [entry]
                te.store._replace_atomically(board.tickets / f"{task_id}.json", proposed)
            journal["state"] = "ticket_installed"; ls.write(ledger)
            active = te._claim(ledger, proposed, settings, digest, journal["authorization"], intent["request_id"], now, journal["new_graph"])
            te.carry_usage(active, (ledger.get("history") or [None])[-1])
            if continuation.get("additional_budget"):
                active["budget_grant"] = {"id": intent["request_id"], "activated_at": journal["at"],
                    "allowance": copy.deepcopy(continuation.get("grant_limit", continuation["additional_budget"])),
                    "additional_allowance": copy.deepcopy(continuation["additional_budget"]),
                    "carried_allowance": copy.deepcopy(continuation.get("carried_allowance", {}))}
                ledger.setdefault("budget_grants", []).append(copy.deepcopy(active["budget_grant"]))
            active["transition_id"] = intent["request_id"]
            journal["state"] = "claimed"; journal["workflow_id"] = active["workflow_id"]
            ledger.setdefault("transitions", {})[intent["request_id"]] = copy.deepcopy(journal)
            outcome = {"task_id": task_id, "request_id": intent["request_id"], "outcome": "dispatched",
                "dispatch": True, "workflow_id": active["workflow_id"], "replayed": False,
                "message": "Approved continuation activated; implementation and historical execution preserved"}
            previous = ledger["requests"].get(intent["request_id"], {})
            te._remember(ledger, intent["request_id"], previous.get("fingerprint", ""), outcome, now)
            ls.write(ledger)
            return outcome
    finally:
        lock.close()


def advance_approved(board, config, *, actor, now, live=(), probe=None, dispatch=None):
    """Explicit queue/worker-exit advancement, never a poll. At most one approved operation."""
    from . import task_queue, task_projects
    def dispatched(scoped, task_id, workflow_id, outcome):
        if dispatch:
            admitted = dispatch(scoped, task_id, workflow_id)
            active = te.Ledger(scoped.workflow, task_id).load().get("active") or {}
            if admitted is False or (active.get("workflow_id") == workflow_id
                                     and active.get("state") == "dispatch_pending"):
                return {"dispatched": [], "outcome": outcome,
                        "message": "This dispatch was not admitted; selected work remains pending if paused, or was already admitted by another advance"}
        return {"dispatched": [(task_id, workflow_id)], "outcome": outcome,
                "message": outcome.get("message")}

    queue = task_queue.QueueStore(board.workflow).load()
    for path in sorted((board.workflow / "executions").glob("[0-9]*.json")):
        if not path.stem.isdigit():
            continue
        task_id = int(path.stem)
        if task_id not in board.ticket_ids():
            continue  # retain orphaned execution evidence; it cannot authorize an operation
        scoped, settings = task_projects.context(board, config, task_id)
        if scoped.runs_dir is not None:
            te.reconcile(scoped, task_id, scoped.runs_dir, live=live, now=now)
        decision = plan(scoped, settings, task_id)
        if decision["state"] in ("resume", "progress"):
            active = decision["workflow"]
            pause_permission = scoped_allowed(scoped, task_id, active.get("settings"))
            if (queue.get("operator_pause") or queue.get("orchestration_stop")) and not pause_permission:
                continue
            if decision["state"] == "resume":
                outcome = te.resume_interrupted(scoped, settings, task_id, active["workflow_id"], live=live, now=now, probe=probe)
            elif active.get("state") == "dispatch_pending" and active.get("transition_id"):
                outcome = te.replay_start(scoped, task_id, active["request_id"])
            else:
                continue
            if outcome and outcome.get("dispatch"):
                return dispatched(scoped, task_id, active["workflow_id"], outcome)
            continue
        if decision['state'] == 'fresh_waiting':
            scope = decision['request']['execution_offer'].get('scoped_execution')
            if not scoped_allowed(scoped, task_id, {'scoped_execution': scope}):
                continue
            outcome = start_fresh(scoped, settings, task_id, approval_request_id=decision['request']['id'],
                                  actor=actor, now=now, live=live, probe=probe)
            if outcome.get('dispatch'):
                return dispatched(scoped, task_id, outcome['workflow_id'], outcome)
            continue
        if decision["state"] not in ("approved_waiting", "recovering"):
            continue
        terms = te.store._dict(decision["request"].get("execution_offer")).get("continuation", {})
        pause_permission = scoped_allowed(scoped, task_id, {"scoped_execution": terms.get("run_only")})
        if (queue.get("operator_pause") or queue.get("orchestration_stop")) and not pause_permission:
            continue
        outcome = te.after_decision(scoped, settings, task_id, approval_request_id=decision["request"]["id"],
            decision="approve", actor=actor, now=now, live=live, probe=probe)
        if outcome and outcome.get("dispatch"):
            return dispatched(scoped, task_id, outcome["workflow_id"], outcome)
    return None


def continue_task(board, config, task_id, *, actor, now, live=(), probe=None, launch=False,
                  additional_budget=None, run_only=None, environment_resolution=None, admit=None, automatic=False):
    """Shared explicit Continue action. Preparation never launches; launch never creates consent."""
    from . import task_projects
    task_id = te.store.parse_task_id(task_id)
    board, config = task_projects.context(board, config, task_id)
    from . import task_budget
    if launch:
        extended = task_budget.activate(board, config, task_id, actor=actor, now=now, live=live, probe=probe)
        if extended and extended.get('outcome') == 'busy':
            return {'task_id': task_id, **extended}
    decision = plan(board, config, task_id)
    if decision["state"] == "blocked":
        return {"task_id": task_id, "outcome": "blocked", "dispatch": False, "message": decision["reason"]}
    if (launch and decision['state'] == 'uncertain' and isinstance(environment_resolution, dict)
            and environment_resolution.get('kind') == 'reconcile_provider_time'):
        active = decision['workflow']
        outcome = te.resume_interrupted(board, config, task_id, active['workflow_id'], live=live, now=now,
            probe=probe, environment_resolution=environment_resolution, admit=admit, actor=actor, explicit=True)
        return {'task_id': task_id, 'workflow_id': active['workflow_id'], **outcome}
    if decision['state'] in ('held', 'uncertain'):
        return {'task_id': task_id, 'outcome': decision['state'], 'dispatch': False,
                'message': decision['workflow'].get('reason') or 'Existing gate or ownership evidence must be resolved'}
    if decision["state"] in ("progress", "resume"):
        active = decision["workflow"]
        if launch and active.get("state") == "dispatch_pending" and active.get("transition_id"):
            return te.replay_start(board, task_id, active["request_id"])
        if launch and decision["state"] == "resume":
            ticket = board.read_ticket(task_id)
            hold = te.held_decision(board, task_id, active)
            if (not automatic and environment_resolution is None and hold
                    and te._environment_hold(board, task_id, active) is None):
                # A review's scope question requires the existing fresh-consent
                # offer, not an unchanged-environment recovery attempt.
                return te.kickoff(board, config, task_id,
                    request_id='decision-' + te._digest({'task': task_id, 'revision': ticket['board']['revision'], 'hold': hold}),
                    expected_revision=ticket['board']['revision'], actor=actor, now=now,
                    live=live, probe=probe, admit=admit, prepare_changed_terms=True)
            settings, problems = te.effective_settings(config, ticket, claim=active)
            if (not automatic and environment_resolution is None and not problems
                    and te.execution_digest(ticket, settings) != active.get('execution_sha')):
                # A different offer is preparation, never recovery under old consent.
                return te.kickoff(board, config, task_id,
                    request_id='changed-' + te._digest({'task': task_id, 'revision': ticket['board']['revision']}),
                    expected_revision=ticket['board']['revision'], actor=actor, now=now, live=live, probe=probe,
                    admit=admit, prepare_changed_terms=True)
            # Explicit Continue can verify a managed validation stop using the same
            # guarded recheck as the environment action. It grants no automatic
            # retries and cannot resolve a writer/reviewer's permission decision.
            validation_hold = te._environment_hold(board, task_id, active) or {}
            verify_validation = (not automatic and environment_resolution is None and not hold
                and validation_hold.get('kind') == 'escalation'
                and validation_hold.get('classification') == te.task_recovery.MISSING_EVIDENCE
                and bool((active.get('evidence_plan') or {}).get('checks')))
            outcome = te.resume_interrupted(board, config, task_id, active["workflow_id"], live=live, now=now, probe=probe,
                environment_resolution=environment_resolution, admit=admit, actor=actor, explicit=not automatic,
                verify_environment=verify_validation)
            return {"task_id": task_id, "workflow_id": active["workflow_id"], **outcome}
        if decision['state'] == 'resume':
            return {'task_id': task_id, 'workflow_id': active['workflow_id'], 'outcome': 'recovery_required',
                    'state': 'stopped', 'dispatch': False, 'message': active.get('reason') or 'Stopped; verify recovery prerequisites'}
        return {"task_id": task_id, "workflow_id": active["workflow_id"], "outcome": "already_active",
                "dispatch": False, "state": active["state"], "message": "Existing authorized progress retained; nothing duplicated"}
    if decision["state"] in ("additional_offer", "awaiting_approval", "approved_waiting", "recovering"):
        outcome = prepare(board, config, task_id, expected_revision=board.read_ticket(task_id)["board"]["revision"],
            actor=actor, now=now, live=live, additional_budget=additional_budget, run_only=run_only)
        request = outcome["approval_request"]
        if launch and request.get("state") == "approved":
            return te.after_decision(board, config, task_id, approval_request_id=request["id"], decision="approve",
                                     actor=actor, now=now, live=live, probe=probe)
        return outcome
    return te.kickoff(board, config, task_id, request_id="continue-" + te._digest({"task": task_id, "revision": board.read_ticket(task_id)["board"]["revision"]}),
        expected_revision=board.read_ticket(task_id)["board"]["revision"], actor=actor, now=now, live=live, probe=probe,
        launch=launch)


def preserve_graph(archive, original):
    """Publish exact historical bytes atomically. Interrupted temporary writes never become the archive."""
    archive = Path(archive)
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        if archive.read_bytes() != original:
            raise te.ExecutionError("Preserved graph archive conflicts with transition journal", code=409)
        return
    handle = tempfile.NamedTemporaryFile(dir=archive.parent, prefix=".archive-", delete=False)
    try:
        with handle:
            handle.write(original); handle.flush(); os.fsync(handle.fileno())
        try: os.link(handle.name, archive)
        except FileExistsError:
            if archive.read_bytes() != original:
                raise te.ExecutionError("Concurrent archive conflicts with original graph", code=409)
        te.store._fsync_directory(archive.parent)
    finally:
        Path(handle.name).unlink(missing_ok=True)

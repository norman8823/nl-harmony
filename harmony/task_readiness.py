"""Task preparation and readiness: one service for the Companion, `nlh task` and the MCP tools.

Preparation records a task's definition (scope and acceptance criteria) for a
task that lacks one, through a separate, revision-bound path:

  propose  an agent (or anyone) records a proposal, labelled unreviewed and
           bound to the definition it was based on. The definition, grants,
           approvals and ledger are untouched.
  save     a human saves a definition: an unreviewed proposal as proposed or
           edited, or a definition typed directly. Only the definition and its
           provenance change; the original brief is kept.
  reject   a human declines a proposal; nothing else changes.
  prepare  what Start's preparation step shows: the saved definition, the current
           unreviewed proposal, or an unreviewed proposal copied verbatim from the
           brief's labelled Acceptance criteria list (else guidance to type them).

Nothing here starts work, records a launch intent, or changes the graph.
An explicit human combined-review save may also move a preparation-only task
to To Do. A saved definition changes the execution digest, so earlier consent
does not silently cover it. A human can explicitly approve a clarification
with a note under unchanged execution settings; that exact decision is
recoverable through the existing approval handler. No automatic migration, no
heuristic criteria and no model call: a proposal is only ever what its author
stated.

`readiness` is the shared, read-only check of everything a paid run needs, with
a concrete remedy for each problem: the definition, the task's state and
activity, the effective configuration and models, the permissions the actual
invocations carry, cheap environment probes (task_execution.capability_checks),
whether the evidence the criteria require can exist (evidence_check: missing
verification infrastructure apart from proof tests the implementation is to
create) and the task graph check Start and dispatch share (dispatch_graph_problems).
"""

from __future__ import annotations

import copy
import contextlib

from . import task_execution as te

store = te.store

ACTIONS = ("propose", "save", "reject")
PREPARER = "harmony-preparation"  # proposals copied from the brief are never recorded as a human's
EXTRACTED_RATIONALE = ("Copied verbatim from the brief's labelled 'Acceptance criteria' list; nothing was inferred "
                       "or added. Review it before saving.")
labeled_criteria = store.labeled_criteria  # the one parser, shared with intake


def _definition_changes(ticket: dict, definition: dict) -> dict:
    return {key: {"from": copy.deepcopy(ticket.get(key)), "to": copy.deepcopy(value)}
            for key, value in definition.items() if ticket.get(key) != value}


def _proposals(task_id: int, ticket: dict) -> list:
    raw = ticket.get("definition_proposals")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(p, dict) for p in raw):
        raise store.StoreError(f"Task #{task_id}: its definition proposals have an unsupported shape and are not "
                               "overwritten", code=409)
    return copy.deepcopy(raw)


def _open_problem(ticket: dict) -> str | None:
    if ticket.get("status") == "DONE":
        return "the task is DONE; Reopen it before preparing its definition"
    return store.cancellation_problem(ticket)


def _clean_note(value: object, label: str) -> str | None:
    return store._clean_text(value, label, limit=1000) or None


def propose(board, task_id: object, *, definition: object, expected_revision: object, actor: str, now: str,
            via: str, rationale: object = None) -> dict:
    """Record one unreviewed definition proposal. Idempotent for the same content on the same definition."""
    task_id = store.parse_task_id(task_id)
    proposed = store.clean_definition(definition, require_any=True)
    rationale = _clean_note(rationale, "rationale")
    if type(expected_revision) is not int:
        raise store.StoreError("expected_revision (an integer) is required")
    with store._Lock(board.lock_path):
        ticket = board.read_ticket(task_id)
        proposals = _proposals(task_id, ticket)
        base = store.definition_sha(ticket)
        for existing in proposals:
            if existing.get("state") == "unreviewed" and existing.get("proposed") == proposed \
                    and existing.get("base_definition_sha") == base:
                return {"task_id": task_id, "proposal": existing, "replayed": True, "card": board.card(task_id)}
        metadata = store._normalise_board(ticket.get("board"), ticket)
        if metadata["revision"] != expected_revision:
            raise store.StaleEdit(task_id, expected_revision, metadata["revision"])
        problem = _open_problem(ticket)
        if problem:
            raise store.StoreError(f"Not proposed: {problem}", code=409)
        if not _definition_changes(ticket, proposed):
            raise store.StoreError("the proposal equals the stored definition; nothing to review", code=409)
        revision = metadata["revision"] + 1
        superseded = []
        for old in proposals:
            if old.get("state") == "unreviewed":
                old["state"] = "superseded"
                superseded.append(old["id"])
        proposal = {"id": f"{task_id}-definition-{len(proposals) + 1}", "state": "unreviewed",
                    "proposed": proposed, "base_definition_sha": base, "base_revision": metadata["revision"],
                    "proposed_by": actor, "proposed_at": now, "via": via, "rationale": rationale, "review": None}
        doc = copy.deepcopy(ticket)
        doc["definition_proposals"] = proposals + [proposal]
        doc["board"] = store.Board._bumped(metadata, revision, actor, now)
        doc["updated_at"] = now
        entry = {"at": now, "by": actor, "action": "definition_proposal", "revision": revision, "via": via,
                 "proposal_id": proposal["id"]}
        if superseded:
            entry["superseded"] = superseded
        doc["history"] = board._audit(task_id, ticket) + [entry]
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
    return {"task_id": task_id, "proposal": proposal, "replayed": False, "card": board.card(task_id),
            "message": "Recorded as an unreviewed proposal. The definition is unchanged until a human saves it; "
                       "nothing was started or authorized."}


def _reviewable(task_id: int, proposals: list, proposal_id: object, ticket: dict) -> dict:
    proposal = next((p for p in proposals if p.get("id") == proposal_id), None)
    if proposal is None:
        raise store.StoreError(f"Task #{task_id} has no definition proposal {proposal_id!r}", code=404)
    if proposal.get("state") != "unreviewed":
        raise store.StoreError(f"proposal {proposal_id} is {proposal.get('state')}; only an unreviewed proposal "
                               "can be reviewed", code=409)
    if proposal.get("base_definition_sha") != store.definition_sha(ticket):
        raise store.StoreError(f"proposal {proposal_id} was made for a definition that has since changed; review "
                               "the current definition and propose again", code=409)
    return proposal


def _finish_clarification(board, task_id, operation, actor, now, note):
    """Complete the same explicitly approved save, including after a process restart."""
    ticket = board.read_ticket(task_id)
    provenance = store._dict(ticket.get("definition_provenance"))
    if provenance.get("operation_id") != operation:
        return
    request_id = provenance.get("clarification_request")
    if not request_id:
        return
    request = next(r for r in board._requests(task_id, ticket) if r.get("id") == request_id)
    if request.get("state") == "approved":
        return
    try:
        board.decide(task_id, request_id=request_id, action="task_execute", gate=request["gate_id"],
                     binding=request["binding_token"], decision="approve", actor=actor, now=now,
                     via="definition-clarification", note=note)
    except store.StoreError:
        # A concurrent retry may have completed this same exact decision.
        if store._approved_request(board.read_ticket(task_id), request_id) is None:
            raise


def save(board, task_id: object, *, expected_revision: object, actor: str, now: str, via: str,
         proposal_id: object = None, definition: object = None, note: object = None,
         runs_dir=None, config=None, approve_clarification=False, move_to_todo=False) -> dict:
    """A human saves the definition: a proposal as proposed (or edited), or one stated directly.

    Scope, acceptance_criteria, provenance and the proposal's review record change.
    An implementation adopted for the old definition is retired into history.
    Never Start or dispatch. Explicit approve_clarification records the human's
    approval for this exact clarification under unchanged execution settings.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    if type(expected_revision) is not int:
        raise store.StoreError("expected_revision (an integer) is required")
    if type(move_to_todo) is not bool:
        raise store.StoreError("move_to_todo must be boolean")
    if proposal_id is None and definition is None:
        raise store.StoreError("save needs a proposal_id or a definition")
    edited = store.clean_definition(definition, require_any=True) if definition is not None else None
    note = _clean_note(note, "note")
    if type(approve_clarification) is not bool or (approve_clarification and not note):
        raise store.StoreError("approve_clarification must be boolean and requires a note explaining the approved clarification")
    operation = te._digest({"task_id": task_id, "revision": expected_revision, "proposal": proposal_id,
                            "definition": edited, "note": note, "actor": actor,
                            "approve_clarification": approve_clarification,
                            **({"move_to_todo": True} if move_to_todo else {})})
    ledger_store = te.Ledger(board.workflow, task_id)
    replayed = False
    with store._Lock(board.lock_path), ledger_store.locked(), contextlib.ExitStack() as locks:
        ticket = board.read_ticket(task_id)
        ledger = ledger_store.load()
        metadata = store._normalise_board(ticket.get("board"), ticket)
        replayed = store._dict(ticket.get("definition_provenance")).get("operation_id") == operation
        if replayed:
            # The ticket write may have succeeded before the journal/approval write.
            ledger["definition_operation"] = {**store._dict(ledger.get("definition_operation")),
                                               "id": operation, "state": "saved"}
            ledger_store.write(ledger)
        else:
            result = _save_locked(board, task_id, ticket, metadata, ledger, ledger_store, locks,
                                expected_revision=expected_revision, actor=actor, now=now, via=via,
                                proposal_id=proposal_id, edited=edited, note=note, operation=operation,
                                runs_dir=runs_dir, config=config, approve_clarification=approve_clarification,
                                move_to_todo=move_to_todo)
    _finish_clarification(board, task_id, operation, actor, now, note)
    if not replayed:
        result.pop("clarification_pending", None)
        result["card"] = board.card(task_id)
        return result
    return {"task_id": task_id, "saved": {k: ticket[k] for k in store.INTAKE_DEFINITION_FIELDS if k in ticket},
            "card": board.card(task_id), "replayed": replayed, "message": "This exact definition save is already recorded; nothing was launched."}


def _save_locked(board, task_id, ticket, metadata, ledger, ledger_store, locks, *, expected_revision,
                 actor, now, via, proposal_id, edited, note, operation, runs_dir, config, approve_clarification,
                 move_to_todo=False):
    # Shared save transaction. The caller holds board -> ledger -> worker locks.
    pending = store._dict(ledger.get("definition_operation"))
    if ledger.get("pending_ticket_commit"):
        raise store.StoreError("Not saved: retry the original interrupted Start to settle its ticket write first; no new approval is needed", code=409)
    resuming = pending.get("id") == operation and pending.get("state") == "prepared"
    if metadata["revision"] != expected_revision and not (resuming and te._revisions_bookkeeping(ticket, expected_revision, metadata["revision"])):
        raise store.StaleEdit(task_id, expected_revision, metadata["revision"])
    if pending.get("state") == "prepared" and pending.get("id") != operation:
        raise store.StoreError("Retry the pending definition save with its original content before another save", code=409)
    problem = _open_problem(ticket)
    if problem:
        raise store.StoreError(f"Not saved: {problem}", code=409)
    active = ledger.get("active")
    if ledger.get("cancel"):
        raise store.StoreError("Not saved: cancellation is pending; settle it first", code=409)
    if active:
        from . import task_cancellation as cancellation
        if active.get("state") != "stopped":
            raise store.StoreError(f"Not saved: workflow {active.get('workflow_id')} is {active.get('state')}; its definition is not changed while it is claimed", code=409)
        lock = te._worker_lock(board.workflow, task_id)
        if lock is None:
            raise store.StoreError("Not saved: the stopped workflow still has a worker-lock holder", code=409)
        locks.callback(lock.close)
        proof = cancellation.strict_proof(runs_dir)(task_id, cancellation._run_ids(ledger))
        problems = list(proof["problems"]) + cancellation._attempt_reasons(active, task_id, proof["runs_dir"])
        if te.task_activity(proof["live"], task_id):
            problems.append(te._activity_problem(te.task_activity(proof["live"], task_id)))
        if problems:
            raise store.StoreError("Not saved: ownership is not settled: " + "; ".join(problems), code=409)
    proposals = _proposals(task_id, ticket)
    proposal = _reviewable(task_id, proposals, proposal_id, ticket) if proposal_id is not None else None
    chosen = edited if edited is not None else copy.deepcopy(proposal["proposed"])
    if resuming and pending.get("definition") != chosen:
        raise store.StoreError("The pending definition save must be retried with its exact original content", code=409)
    changes = _definition_changes(ticket, chosen)
    if not changes:
        raise store.StoreError("the definition is unchanged; nothing to save", code=409)
    doc, revision = reviewed_definition(board, task_id, ticket, metadata, proposals, proposal, chosen,
                                        changes, operation, actor, now, via, note, move_to_todo, active)
    if approve_clarification:
        if config is None:
            raise store.StoreError("Execution settings are required to approve a clarification")
        settings, problems = te.effective_settings(config, ticket)
        auth = te.authorization(ticket, metadata["revision"], te.execution_digest(ticket, settings),
                                {**ledger, "consumed": []})
        if problems or auth[0] != "authorized_approval":
            raise store.StoreError("Not saved: this clarification has no applicable prior approval under unchanged settings; review a specific execution offer", code=409)
        offer = te.execution_offer(doc, settings, te.execution_digest(doc, settings), board.project_root)
        previous_claim = te.continuity_claim(ledger)
        decision = te.held_decision(board, task_id, previous_claim)
        if decision:
            offer["resolves_decision"] = te.decision_binding(previous_claim["workflow_id"], decision)
        doc, request = te._execution_request(board, task_id, doc, doc["board"], revision, offer,
                                             None, actor, now, via="preparation")
        doc["definition_provenance"].update(clarification_request=request["id"],
                                            previous_approval=auth[1], clarification_note=note)
        # Provenance is authoritative ticket content, so bind only after it
        # includes the exact operation and decision being saved.
        request["binding"] = store.current_binding(doc, doc["board"]["revision"], board.graph_raw(task_id))
        request["binding_token"] = store.binding_token(request["binding"])
        doc["history"][-1]["request"] = copy.deepcopy(request)
    ledger["definition_operation"] = {"id": operation, "state": "prepared", "definition": copy.deepcopy(chosen),
                                       "expected_revision": expected_revision, "proposal_id": proposal_id,
                                       "approve_clarification": approve_clarification, "note": note}
    if ledger.get("pending_intent"):
        ledger["definition_operation"]["retired_start_intent"] = copy.deepcopy(ledger["pending_intent"])
        ledger["pending_intent"] = None  # the old offer cannot start the changed definition
    if active:
        ledger["continuation_workflow"] = active["workflow_id"]
        te._finish(ledger, "superseded", f"settled for definition save {operation}; evidence retained", now)
    ledger_store.write(ledger)
    store._replace_atomically(board.tickets / f"{task_id}.json", doc)
    ledger["definition_operation"]["state"] = "saved"
    ledger_store.write(ledger)
    # The outer locks must be released before Board.decide takes the board lock.
    return {"task_id": task_id, "saved": copy.deepcopy(chosen), "card": board.card(task_id),
            "message": ("Definition saved; the explicit clarification approval is recorded. Nothing was launched. Only Start runs it."
                        if approve_clarification else "Definition saved. Nothing was started or authorized. Only Start runs it."),
            "clarification_pending": approve_clarification}


def reject(board, task_id: object, *, proposal_id: object, expected_revision: object, actor: str, now: str,
           via: str, note: object = None) -> dict:
    """A human declines one unreviewed proposal; the definition stays as it is."""
    task_id = store.parse_task_id(task_id)
    if type(expected_revision) is not int:
        raise store.StoreError("expected_revision (an integer) is required")
    note = _clean_note(note, "note")
    with store._Lock(board.lock_path):
        ticket = board.read_ticket(task_id)
        metadata = store._normalise_board(ticket.get("board"), ticket)
        if metadata["revision"] != expected_revision:
            raise store.StaleEdit(task_id, expected_revision, metadata["revision"])
        proposals = _proposals(task_id, ticket)
        proposal = next((p for p in proposals if p.get("id") == proposal_id), None)
        if proposal is None:
            raise store.StoreError(f"Task #{task_id} has no definition proposal {proposal_id!r}", code=404)
        if proposal.get("state") != "unreviewed":
            raise store.StoreError(f"proposal {proposal_id} is {proposal.get('state')}; nothing to reject", code=409)
        revision = metadata["revision"] + 1
        proposal.update(state="rejected", review={"decision": "reject", "by": actor, "at": now, "via": via,
                                                  "note": note})
        doc = copy.deepcopy(ticket)
        doc["definition_proposals"] = proposals
        doc["board"] = store.Board._bumped(metadata, revision, actor, now)
        doc["updated_at"] = now
        doc["history"] = board._audit(task_id, ticket) + [{"at": now, "by": actor, "action": "definition_review",
                                                           "revision": revision, "via": via,
                                                           "proposal_id": proposal["id"], "decision": "reject"}]
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
    return {"task_id": task_id, "proposal": proposal, "card": board.card(task_id),
            "message": "Proposal rejected; the definition is unchanged."}


def _action(action_id: str, task_id: int, setup_project: str | None = None) -> dict:
    """A structured next step a UI renders as a control (never a command to copy)."""
    if action_id == "configure" and setup_project:
        return {"id": "configure", "kind": "guidance", "label": "Prepare validation checks",
                "project_path": setup_project,
                "detail": "Your coding agent prepares the repository checks. Review the commands with the execution offer."}
    if action_id == "migrate_project_checks" and setup_project:
        return {"id": action_id, "kind": "configure_project", "label": "Update project checks",
                "project_path": setup_project,
                "detail": "Open this repository in Settings to update the stock wrappers with the existing commands."}
    return copy.deepcopy({
        "prepare": {"id": "prepare", "kind": "navigate", "label": "Review the definition in Prepare",
                    "target": f"#inspect/{task_id}/prepare"},
        "request_execution": {"id": "request_execution", "kind": "request_execution",
                              "label": "Inspect execution terms",
                              "detail": "Review the proposed work, budget and checks. Choose Start or Queue on the task to authorize it."},
        "setup": {"id": "setup", "kind": "setup", "label": "Open Settings",
                  "detail": "Setup checks the provider CLIs and the coding-agent connection. It cannot verify "
                            "sign-in; that stays unknown until a run."},
        "recheck": {"id": "recheck", "kind": "recheck", "label": "Check readiness again"},
        "reopen_pre_run": {"id": "reopen_pre_run", "kind": "reopen_pre_run",
                           "label": "Return unstarted task to To Do",
                           "detail": "Only changes the board stage. Does not grant execution or start a provider."},
        "configure": {"id": "configure", "kind": "guidance", "label": "Project configuration needed",
                      "detail": "Use the readiness details to correct the project profile or environment, then "
                                "check again. The next execution approval covers the resulting settings."},
    }[action_id])


_CONFIG_CHECKS = ("configuration", "validation", "interpreter", "jsdom", "tmpdir", "evidence", "providers")


def next_actions(task_id: int, checks: list, *, setup_project: str | None = None) -> list:
    """The deduplicated structured actions for a set of readiness checks, most relevant first."""
    wanted: list[str] = []
    for check in checks:
        cid, state = check.get("id", ""), check.get("state")
        if cid in ("definition", "proposals") and state != "ok":
            wanted.append("prepare")
        elif cid == "repository_mode" and state == "problem":
            if check.get("action") != "request_execution":
                wanted.append("setup")
            wanted.append("recheck")
        elif state == "problem" and check.get("action") == "migrate_project_checks" and setup_project:
            wanted += ["migrate_project_checks", "recheck"]
        elif state == "problem" and (cid in _CONFIG_CHECKS or cid.startswith(("permissions:", "suite:"))):
            wanted += ["configure", "recheck"]
        elif state == "problem" and cid.startswith("executable:"):
            wanted += ["setup", "recheck"]
        elif cid == "state" and state == "problem" and check.get("action") == "reopen_pre_run":
            wanted += ["reopen_pre_run", "recheck"]
        elif state == "problem":
            wanted.append("recheck")
    # A paused Managed repository may review an offer bound to this task and stop snapshot.
    # Other prerequisites still block that offer, and the readiness report still reports the pause.
    blocks_offer = any(c.get("state") == "problem" and not (
        c.get("id") == "repository_mode" and c.get("action") == "request_execution") for c in checks)
    if not blocks_offer and "prepare" not in wanted:
        wanted.insert(0, "request_execution")
    return [_action(a, task_id, setup_project) for a in dict.fromkeys(wanted)]


def prepare(board, task_id: object, *, expected_revision: object, now: str, via: str,
            actor: str = PREPARER, validation_checks=None, project_path=None) -> dict:
    """What a human needs to prepare this task's definition, recording at most one unreviewed proposal.

    A saved definition is reported as is; a current unreviewed proposal is reused; else the brief's labelled
    Acceptance criteria list is copied verbatim into an unreviewed proposal (revision-bound, through `propose`);
    else nothing is recorded and the human is told to state the criteria. Never saves, accepts, overwrites the
    definition, starts, records a launch intent or grants anything; never infers criteria or calls a model.
    """
    task_id = store.parse_task_id(task_id)
    if type(expected_revision) is not int:
        raise store.StoreError("expected_revision (an integer) is required")
    if validation_checks is not None:
        from harmony import project_settings, project_setup, task_projects, task_queue
        # Use the same queue lock as Managed setup; never change mode, pause,
        # approval, or queue membership when preparing a validation profile.
        with task_queue.QueueStore(board.workflow).locked(), store._Lock(board.lock_path):
            ticket = board.read_ticket(task_id)
            rev = store._normalise_board(ticket.get("board"), ticket)["revision"]
            if rev != expected_revision:
                raise store.StaleEdit(task_id, expected_revision, rev)
            root = task_projects.repository(board, task_id)
            if not root or str(root) != project_path:
                raise store.StoreError("Prepare checks for the task's current assigned project", code=409)
            preference = project_settings.preference(board, root)
            ledger = te.Ledger(board.workflow, task_id).load()
            if (preference["mode"] != "managed" or preference.get("hidden") or _open_problem(ticket)
                    or ledger.get("active") or ledger.get("pending_intent")):
                raise store.StoreError("Prepare checks on an open, unstarted Managed task", code=409)
            try:
                setup = project_setup.prepare(root, proposed_checks=validation_checks)
            except (OSError, ValueError) as exc:
                raise store.StoreError(str(exc), code=409) from exc
            if setup["state"] != "ready":
                raise store.StoreError(setup["message"], code=409)
    ticket = board.read_ticket(task_id)
    view = store.definition_view(ticket)
    out = {"task_id": task_id, "proposal": None, "replayed": False, "grants_execution": False}
    if validation_checks is not None:
        out["validation"] = {"project_path": project_path, "commands": setup["checks"]}
    if view["complete"]:
        return {**out, "source": "saved", "actions": [_action("request_execution", task_id)],
                "message": "The definition is saved. Review the execution approval as a separate step; nothing "
                           "starts until you press Start."}
    current = next((p for p in view["proposals"] if p.get("state") == "unreviewed"), None)
    if current is not None:
        return {**out, "source": "existing", "proposal": current, "replayed": True, "actions": [],
                "message": f"Review proposal {current['id']}: save it as proposed, edit it or reject it. Nothing "
                           "is saved or started until you choose."}
    if "acceptance_criteria" not in view["missing"]:
        items, why = None, "only the scope summary is missing, and a scope is never copied from other text"
    else:
        brief = store._dict(ticket.get("scope")).get("summary") or ticket.get("details")
        items, why = labeled_criteria(brief)
    if items:
        proposed = {"acceptance_criteria": items}
        rejected = next((p for p in view["proposals"] if p.get("state") == "rejected"
                         and p.get("proposed") == proposed and p.get("base_definition_sha") == view["definition_sha"]),
                        None)
        if rejected is not None:
            items, why = None, f"the brief's labelled criteria were rejected in {rejected['id']}"
    if items:
        result = propose(board, task_id, definition={"acceptance_criteria": items}, expected_revision=expected_revision,
                         actor=actor, now=now, via=via, rationale=EXTRACTED_RATIONALE)
        return {**out, "source": "extracted", "proposal": result["proposal"], "replayed": result["replayed"],
                "actions": [], "message": f"Found {len(items)} acceptance criteria in the brief's labelled list and "
                                          f"recorded them unchanged as unreviewed proposal {result['proposal']['id']}. "
                                          "Review them; nothing is saved or started until you choose."}
    return {**out, "source": "none", "actions": [], "reason": why,
            "message": "No acceptance criteria are recorded and none could be taken from the brief (" + why + "). "
                       "Type the criteria the requester stated, one per line, and save them; nothing is invented "
                       "and nothing starts."}


def _check(check_id: str, label: str, state: str, detail: str, remedy: str | None = None) -> dict:
    return {"id": check_id, "label": label, "state": state, "detail": detail, "remedy": remedy}


def adapter_check(status: dict) -> dict:
    """Whether the connected coding-agent adapters offer this Companion's intake schema.

    A paid run does not use the adapter, so this is never a problem that blocks one; it says why an agent may be
    unable to send structured fields, so a stale install is not mistaken for a source defect.
    """
    expected = store._dict(status.get("expected"))
    label = "connected coding-agent adapter"
    remedy = ("reinstall Harmony from this version (`bash install-local.sh`) and restart the coding-agent session; a "
              "running session keeps the tool list it loaded")
    if not status.get("reachable", True):
        return _check("adapter", label, "unknown", "no running Companion for this project reports its adapters",
                      "start the Companion, then check again")
    if status.get("predates_report"):
        return _check("adapter", label, "unknown", "the running Companion is older than this code: it does not report "
                      "its adapters, so its intake and readiness may differ from this install",
                      "restart the Companion from this version once no work is running, then check again")
    stale =status.get("unidentified", 0) + len(status.get("mismatched") or [])
    if stale:
        found = ", ".join(f"{a.get('version')} schema {a.get('schema')}" for a in status.get("mismatched") or [])
        return _check("adapter", label, "unknown",
                      f"{stale} of {status.get('clients')} connected session(s) run an adapter other than this "
                      f"Companion's ({expected.get('version')} schema {expected.get('schema')})"
                      + (f": {found}" if found else "; older adapters do not report a schema")
                      + ". They may not offer every intake field; a labelled criteria list in the details is still "
                        "saved as structured criteria", remedy)
    if not status.get("clients"):
        return _check("adapter", label, "unknown", "no coding-agent adapter is connected, so its schema is not known",
                      "open or restart the coding-agent session, then check again")
    return _check("adapter", label, "ok", f"{status.get('clients')} connected session(s) offer this Companion's "
                                          f"intake schema ({expected.get('version')} schema {expected.get('schema')}), "
                                          "including its chat execution offer and decision tools")


def evidence_check(board, config: dict, ticket: dict, settings: dict) -> dict | None:
    """Whether the evidence the task's criteria require can exist (task_evidence.feasibility): missing verification
    infrastructure is a problem wherever Harmony enforces the plan (it collects evidence itself, or attests it before
    a branch's first phase), else unknown; proof tests the approved implementation is to create are expected, never a
    problem, and still must exist and pass before completion. None without a validation profile, which the
    validation check already reports."""
    from . import task_evidence
    found = task_evidence.feasibility(ticket, settings, board.project_root)
    if found is None:
        return None
    label = "evidence plan"
    tests = "; ".join(f"{p['criterion']}: {', '.join(p['tests'])} ({p['check']})" for p in found["implementation_tests"])
    created = ("proof tests the approved implementation is to create, each required to exist and pass before "
               "completion: " + tests) if tests else ""
    if found["infrastructure"]:
        enforced = found["collected_by_harmony"] or bool(config.get("branches"))
        return _check("evidence", label, "problem" if enforced else "unknown",
                      "missing verification infrastructure, which no implementation supplies: "
                      + "; ".join(found["infrastructure"])
                      + ("" if enforced else "; Harmony collects no evidence under these settings (no unattended "
                                             "limits or budget), so this does not stop a run, but those criteria have "
                                             "no planned proof")
                      + (f". Not missing: {created}" if created else ""),
                      "correct execution.validation (or execution.delivery) in harmony.json, then check again; the "
                      "corrected profile becomes part of what the execution approval covers")
    live = len(found["live_checks"])
    return _check("evidence", label, "ok", created or (
        f"every criterion's planned proof exists: {len(found['checks'])} source check(s)"
        + (f" and {live} required live check(s)" if live else "")))


def _pre_run_problem(board, task_id, ticket, metadata, ledger, queue, activity) -> str | None:
    """Why this card cannot be returned to To Do as an unstarted intake task."""
    from . import task_queue

    if metadata["stage"] != "Blocked":
        return "only a Blocked card can be returned to To Do this way"
    problems = te.definition_problems(ticket)
    if problems:
        return "; ".join(problems)
    if ticket.get("status") not in store.REOPEN_STATUSES:
        return f"the task status is {ticket.get('status')}; inspect its recorded state"
    if activity:
        return te._activity_problem(activity)
    if ledger.get("cancel"):
        return "cancellation is pending"
    if ledger.get("pending_intent") is not None:
        return "the task has a pending execution intent; inspect the existing execution request"
    pending = te.definition_operation_problem(ticket, ledger)
    if pending:
        return pending
    if (ledger.get("active") is not None or ledger.get("history") not in (None, []) or ledger.get("sequence")
            or ledger.get("branch") or ledger.get("consumed") or ledger.get("reopen_cycle")):
        return "the task has a managed workflow record; inspect its execution history"
    history = board._audit(task_id, ticket)
    if any(isinstance(row, dict) and row.get("action") == "kickoff" and row.get("workflow_id") for row in history):
        return "a managed workflow is recorded in the task history; inspect its execution history"
    if queue.get("current") is not None and type(queue["current"].get("task_id")) is not int:
        return "the execution queue has an unidentified current task; inspect the queue"
    if task_id in task_queue._queued_ids(queue) or store._dict(queue.get("paused")).get("task_id") == task_id:
        return "the execution queue has an entry or decision for this task; inspect it in the queue"
    if any(isinstance(row, dict) and row.get("task_id") == task_id and row.get("workflow_id")
           for row in queue.get("history", [])):
        return "a managed workflow is recorded in the execution queue history; inspect the previous workflow"
    graph, problem = te._load_graph(board, task_id)
    if problem:
        return problem
    if graph and any(node["state"] != "pending" or node["run_ids"] for node in graph["nodes"]):
        return "the task graph records phase activity; inspect it before moving the card"
    # A readiness GET must not create worker lock files on a new board. The
    # guarded write holds queue and ledger locks, which also serialize dispatch.
    worker_lock = board.workflow / "executions" / f".{task_id}.worker.lock"
    if worker_lock.exists() and not te._worker_gone(board.workflow, task_id):
        return "a worker still holds this task's execution lock"
    return None


def reopen_pre_run(board, task_id: object, *, expected_revision, actor: str, now: str, live=None) -> dict:
    """Return one unstarted Blocked card to To Do. Recheck execution ownership at the write."""
    from . import task_queue

    task_id = store.parse_task_id(task_id)
    if type(expected_revision) is not int:
        raise store.StoreError("expected_revision (an integer) is required")
    board = board.for_task(task_id)
    queue = task_queue.QueueStore(board.workflow)
    ledger = te.Ledger(board.workflow, task_id)
    with queue.locked(), store._Lock(board.lock_path), ledger.locked(), te._graphs(board).locked(str(task_id)):
        ticket = board.read_ticket(task_id)
        metadata = store._normalise_board(ticket.get("board"), ticket)
        if expected_revision != metadata["revision"]:
            raise store.StaleEdit(task_id, expected_revision, metadata["revision"])
        runs = live() if live is not None else te.live_runs(board.runs_dir)
        problem = _pre_run_problem(board, task_id, ticket, metadata, ledger.load(), queue.load(),
                                   te.task_activity(runs, task_id))
        if problem:
            raise store.StoreError(f"Cannot return this task to To Do: {problem}", code=409)
        doc = board._apply(task_id, ticket, metadata, {"stage": "Next"}, action="edit", actor=actor,
                           now=now, note=None, system={}, revision=expected_revision + 1)
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
    return board.card(task_id)


def readiness(board, config: dict, task_id: object, *, live=(), probe=None, adapters: dict | None = None) -> dict:
    """Everything a paid run of this task needs, checked now. Reads only; starts, writes and grants nothing.

    `ready` is true only when no check is a problem; unknown checks (e.g.
    authentication) are reported with a remedy and never claimed as passing.
    `adapters` is the connected-adapter report, for surfaces that show it.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    ticket = board.read_ticket(task_id)
    metadata = store._normalise_board(ticket.get("board"), ticket)
    view = store.definition_view(ticket)
    checks = []
    if view["complete"]:
        provenance = store._dict(view["provenance"])
        reviewed = provenance.get("reviewed")
        checks.append(_check("definition", "scope and acceptance criteria", "ok",
                             f"{len(view['acceptance_criteria'])} acceptance criteria recorded"
                             + ("" if reviewed is not False else
                                "; stated at intake, shown for review in Start's execution offer")))
    else:
        checks.append(_check("definition", "scope and acceptance criteria", "problem", view["next_step"],
                             store.PREPARATION_REMEDY))
    pending = [p["id"] for p in view["proposals"] if p["state"] == "unreviewed"]
    if pending:
        checks.append(_check("proposals", "definition proposals", "unknown",
                             "unreviewed proposal(s) " + ", ".join(pending) + " await a human review",
                             "review them in Inspect (Prepare) or with `nlh task prepare save|reject`"))
    from . import task_queue
    queue_error = None
    try:
        queue = task_queue.QueueStore(board.workflow).load()
    except task_queue.QueueError as exc:
        queue, queue_error = {}, exc.message
    activity = te.task_activity(live, task_id)
    ledger_error = None
    try:
        ledger = te.Ledger(board.workflow, task_id).load()
        active = ledger.get("active")
        if active is not None and not (isinstance(active, dict) and active.get("workflow_id")
                                       and active.get("state") in te.ACTIVE_STATES):
            raise store.StoreError("The execution ledger's active workflow has an unsupported shape", code=409)
        problem = te.history_problem(ledger.get("history"), task_id, active)
        if problem:
            raise store.StoreError(problem, code=409)
    except store.StoreError as exc:
        ledger, active, ledger_error = {}, None, exc.message
    state_problems = [p for p in te.definition_problems(ticket)
                      if not p.startswith(("the scope is not defined", "the ticket has no acceptance criteria"))]
    pre_run_blocked = False
    if metadata["stage"] != "Next" and not state_problems:
        if metadata["stage"] == "Blocked":
            why = ledger_error or queue_error or _pre_run_problem(board, task_id, ticket, metadata, ledger, queue, activity)
            pre_run_blocked = why is None
            state_problems.append(why or "the task is Blocked before managed execution; no managed workflow is recorded")
        else:
            state_problems.append(f"the task is in {metadata['stage']}; inspect its state before requesting execution")
    state_remedy = ("After resolving setup requirements, move this pre-run task back to Next and recheck readiness"
                    if pre_run_blocked else "resolve the blocker, Reopen or wait for cancellation to settle")
    state_check = _check("state", "task state", "problem" if state_problems else "ok",
                         "; ".join(state_problems) or f"status {ticket.get('status')}, stage {metadata['stage']}, "
                                                      "no blocker or cancellation",
                         state_remedy if state_problems else None)
    if pre_run_blocked:
        state_check["action"] = "reopen_pre_run"
    checks.append(state_check)
    if ledger_error:
        detail = "; ".join(filter(None, (te._activity_problem(activity), ledger_error)))
        checks.append(_check("activity", "running work", "problem", detail,
                             "repair or inspect the execution ledger; it is never overwritten"))
    elif activity:
        checks.append(_check("activity", "running work", "problem", te._activity_problem(activity),
                             "wait for the recorder to show the run ended"))
    elif active:
        checks.append(_check("activity", "running work", "problem",
                             f"workflow {active.get('workflow_id')} is {active.get('state')}",
                             "inspect the workflow; only evidence ends its guard"))
    else:
        checks.append(_check("activity", "running work", "ok", "no claimed workflow or live run of this task"))
    settings, config_problems = te.effective_settings(config, ticket)
    from harmony import project_settings
    # Use the resolved execution checkout, including legacy single-project cards.
    # An ambiguous assignment, unavailable checkout or removed row has no usable Settings destination.
    project = project_settings.preference(board, board.project_root)
    settings_destination = (config.get("_execution_root") if (board.project_root / ".git").exists()
                            and not project.get("hidden") else None)
    setup_project = None
    if not settings.get("validation"):
        setup_project = settings_destination
    setup_remedy = "Have the coding agent inspect the repository and use prepare_task_definition with project_path and validation_checks. Review the commands in the execution offer."
    config_remedy = setup_remedy if setup_project else "complete execution in harmony.json (docs/workflow.md, Start setup)"
    provider_problem = queue_error or task_queue.managed_provider_problem(queue)
    if provider_problem:
        checks.append(_check("providers", "managed providers", "problem", provider_problem,
                             "check provider availability in Settings"))
    models = "; ".join(f"{role}: {s['provider']} {s['model']} {s['effort']}"
                       for role, s in settings["roles"].items())
    checks.append(_check("configuration", "execution configuration and models",
                         "problem" if config_problems else "ok",
                         "; ".join(config_problems) if config_problems else "effective roles " + models,
                         config_remedy if config_problems else None))
    capabilities = te.capability_checks(board.project_root, settings, probe)
    if setup_project:
        for check in capabilities:
            if check["id"] == "validation" and check["state"] == "problem":
                check["remedy"] = setup_remedy
    if project.get("mode") == "managed" and any(c.get("action") == "migrate_project_checks" for c in capabilities):
        setup_project = settings_destination
    checks += capabilities
    project_problem = project_settings.managed_problem(board, task_id)
    from harmony import task_transition
    scoped = settings.get("scoped_execution")
    scope_valid = bool(scoped and task_transition.scoped_allowed(board, task_id, settings))
    if scope_valid:
        project_problem = None
    elif scoped and project_settings.preference(board, board.project_root).get("mode") == "managed":
        project_problem = "The task-only operation was revoked by Stop or repository pause; prepare a new task-specific offer"
    mode_check = _check("repository_mode", "repository mode", "problem" if project_problem else "ok",
                        project_problem or ("Task-only operation prepared while general dispatch remains paused; exact execution approval still required"
                                            if scope_valid else "Managed mode is enabled for this repository"),
                        ("Review a new task-specific execution offer; keep general dispatch paused" if scoped else
                         "Choose Managed for this repository in Settings") if project_problem else None)
    if (project_problem and project_settings.preference(board, board.project_root).get("paused")
            and task_transition.preparation_problem(board, task_id) is None):
        if not scoped:
            mode_check["detail"] = f"Managed workflows for {board.project_root.name} are paused"
        mode_check.update(action="request_execution",
                          remedy="Keep this repository paused and review the execution approval for this task only")
    checks.append(mode_check)
    evidence = evidence_check(board, config, ticket, settings)
    if evidence is not None:
        checks.append(evidence)
    approved = te.authorization(ticket, metadata["revision"], te.execution_digest(ticket, settings),
                                ledger)[0] == "authorized_approval"
    # the check Start and dispatch apply
    graph_problems = te.dispatch_graph_problems(board, task_id, settings, ticket, ledger, approved=approved)
    reopened = not graph_problems and (te.reopened_cycle(ticket, te._load_graph(board, task_id)[0]) or bool(
        te.pending_reopen(ledger)))
    checks.append(_check("graph", "task graph", "problem" if graph_problems else "ok",
                         "; ".join(graph_problems) or (
                             "the completed graph of the cycle before Reopen is history: it is archived unchanged and "
                             "a new cycle is laid out when Start runs under a fresh execution approval" if reopened else
                             "no task graph blocks a new workflow (an existing compatible "
                             "graph is continued, else a new one is laid out at Start)"),
                         "inspect the task graph in Inspect; it is never rewritten by a readiness check"
                         if graph_problems else None))
    if adapters is not None:
        checks.append(adapter_check(adapters))
    problems = [c for c in checks if c["state"] == "problem"]
    return {"task_id": task_id, "revision": metadata["revision"], "ready": not problems,
            "problems": [c["detail"] + (f" ({c['remedy']})" if c.get("remedy") else "") for c in problems],
            "checks": checks, "actions": next_actions(task_id, checks, setup_project=setup_project), "definition": view,
            "settings": {"roles": copy.deepcopy(settings["roles"]), "sources": copy.deepcopy(settings["sources"]),
                         "correction_ceiling": settings["correction_ceiling"],
                         "validation": copy.deepcopy(settings.get("validation")),
                         "budget": te.effective_budget(active) if active else copy.deepcopy(settings.get("budget")),
                         "complex": bool(settings.get("complex"))},
            "grants_execution": False,
            "note": "A readiness check never starts, authorizes or calls a model. Start still requires the execution "
                    "approval for exactly this definition and these settings."}


def reviewed_definition(board, task_id, ticket, metadata, proposals, proposal, chosen, changes,
                        operation, actor, now, via, note, move_to_todo=False, active=None):
    """Build the audited saved definition for the caller's atomic ticket commit."""
    revision = metadata["revision"] + 1
    previous = store._dict(ticket.get("definition_provenance"))
    old_summary = store._dict(ticket.get("scope")).get("summary")
    original = previous.get("original_brief")
    if original is None and "scope" in changes and isinstance(old_summary, str) and old_summary.strip():
        original = old_summary  # the brief the task was created with is kept beside the saved scope
    doc = copy.deepcopy(ticket)
    doc.update(copy.deepcopy(chosen))
    if move_to_todo:
        problems = te.definition_problems(doc)
        if (problems or active or metadata.get("archived")
                or metadata["stage"] not in ("Next", "Blocked")):
            raise store.StoreError("Cannot prepare this task for execution: "
                                   + ("; ".join(problems) or "resolve its current workflow or task state first"), code=409)
    doc["definition_provenance"] = {
        "origin": "preparation", "reviewed": True, "by": actor, "at": now, "via": via,
        "proposal_id": proposal["id"] if proposal else None,
        "edited": bool(proposal) and chosen != proposal["proposed"], "original_brief": original,
        "previous": copy.deepcopy(ticket.get("definition_provenance")), "operation_id": operation}
    if proposal:
        target = next(p for p in proposals if p["id"] == proposal["id"])
        target.update(state="accepted", review={"decision": "accept", "by": actor, "at": now, "via": via,
                                                "edited": doc["definition_provenance"]["edited"], "note": note})
        doc["definition_proposals"] = proposals
    doc["board"] = store.Board._bumped(metadata, revision, actor, now)
    if move_to_todo:
        doc["board"].update(stage="Next", next_action="Review the managed execution offer; execution requires approval.")
    doc["updated_at"] = now
    entry = {"at": now, "by": actor, "action": "definition_save", "revision": revision, "via": via,
             "changes": changes}
    if move_to_todo:
        entry["board_fields"] = ["stage", "next_action"]
    # Adoption skips the writer. Work recorded for the previous definition
    # cannot silently stand in for implementation of newly requested work.
    # Keep the record in history so it remains available for deliberate reuse.
    if "execution_adoption" in doc:
        entry["retired_adoption"] = doc.pop("execution_adoption")
    if proposal:
        entry["proposal_id"] = proposal["id"]
    doc["history"] = board._audit(task_id, ticket) + [entry]
    return doc, revision

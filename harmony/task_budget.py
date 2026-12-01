"""Supplemental user-authorized budget increments on the existing execution ledger.

Recording consent never dispatches. Activation is a recoverable transition at a
worker-free boundary; it preserves the approved settings, graph and accounting epoch.
"""
from __future__ import annotations

import copy
from . import task_execution as te

KIND = 'additive_total'


def _pending(ledger, workflow_id):
    return sorted([g for g in (ledger.get('transitions') or {}).values()
                   if g.get('kind') == 'budget_extension' and g.get('workflow_id') == workflow_id],
                  key=lambda g: (g['at'], g['id']))


def _check_binding(board, config, task_id, active, grant):
    from . import task_transition
    if (active.get('workflow_id') != grant['workflow_id']
            or active.get('execution_sha') != grant['execution_sha']
            or (active.get('authorization') or {}).get('approval_request_id') != grant['approval_request_id']):
        raise te.ExecutionError('Budget authorization no longer names this execution', code=409)
    ticket = board.read_ticket(task_id)
    settings, problems = te.effective_settings(config, ticket, claim=active)
    if te.execution_digest(ticket, settings) != grant['execution_sha']:
        problems.append('approved semantic execution terms changed')
    if task_transition.stop_snapshot(board, task_id) != grant['stop']:
        problems.append('Stop revoked the budget extension')
    problems += te._consent_problems(ticket, active)
    if te.cancel_barrier(board, task_id, te.Ledger(board.workflow, task_id).load()):
        problems.append('Task cancellation revoked the budget extension')
    if problems:
        raise te.ExecutionError('; '.join(problems), code=409)


def _budget_stop_placement(ticket, active, ledger, base, runs_dir):
    """Only the recorded budget stop owns its generated board hold, never a later user edit."""
    metadata = te.store._normalise_board(ticket.get('board'), ticket)
    latest = (te._recovery(active)['events'] or [{}])[-1]
    hold = te.store._dict(te.store._dict(ticket.get('lifecycle')).get('workflow_hold'))
    owned = (hold.get('workflow_id') == active.get('workflow_id')
             and all(metadata.get(k) == hold.get(k) for k in ('revision', 'stage', 'gate', 'next_action')))
    budget_stop = (active.get('state') == 'stopped' and latest.get('kind') == 'escalation'
                   and latest.get('classification') == 'budget'
                   and not te.store._has_blocker(ticket.get('blocker'))
                   and bool(te.task_recovery.budget_problem(base, te._account_budget(ledger, copy.deepcopy(active), runs_dir)))
                   and (metadata.get('gate') in (None, 'unknown') or owned))
    return {'budget_stop': budget_stop, 'recovery_stop_sha': te.recovery_stop_sha(active),
            'placement': {k: metadata.get(k) for k in ('revision', 'stage', 'gate', 'next_action')}}


def record_authorization(board, config, task_id, *, authorization_ref, additional_budget,
                         execution_sha, expected_revision, note, actor, now):
    """Record an already explicit user's increment, never inferred from an offer or evidence.

    authorization_ref identifies the same user decision across interfaces/retries.
    Callers must supply the user's actual instruction; this is not an agent's proposal.
    """
    from . import task_projects, task_transition
    task_id = te.store.parse_task_id(task_id)
    board, config = task_projects.context(board, config, task_id)
    increment = te.additional_budget_limits(additional_budget)
    if (not isinstance(authorization_ref, str) or not 8 <= len(authorization_ref) <= 240
            or not isinstance(note, str) or not note.strip() or len(note) > 2000):
        raise te.ExecutionError('An explicit user authorization reference and instruction are required')
    operation = 'budget-' + te._digest({'task': task_id, 'authorization': authorization_ref})
    ls = te.Ledger(board.workflow, task_id)
    with te.store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        known = (ledger.get('transitions') or {}).get(operation)
        if known:
            if (known['authorization_ref'] != authorization_ref or known['additional_allowance'] != increment
                    or known['execution_sha'] != execution_sha):
                raise te.ExecutionError('This user authorization already names different budget terms', code=409)
            active = ledger.get('active') or {}
            _check_binding(board, config, task_id, active, known)
            return {'task_id': task_id, 'grant_id': operation, 'replayed': True,
                    'budget_terms': view(ledger, active, board.runs_dir), 'launched': False}
        if any(g['state'] != 'applied' for g in _pending(ledger, (ledger.get('active') or {}).get('workflow_id'))):
            raise te.ExecutionError('Reconcile the existing authorized increment before recording another decision', code=409)
        ticket = board.read_ticket(task_id)
        revision = te.store._normalise_board(ticket.get('board'), ticket)['revision']
        if type(expected_revision) is not int or revision != expected_revision:
            raise te.store.StaleEdit(task_id, expected_revision, revision)
        active = ledger.get('active') or {}
        if active.get('state') not in ('stopped', 'dispatch_pending', 'launching', 'active'):
            raise te.ExecutionError('Budget extension requires an existing unfinished authorized execution', code=409)
        settings, problems = te.effective_settings(config, ticket, claim=active)
        if (active.get('execution_sha') != execution_sha
                or te.execution_digest(ticket, settings) != execution_sha):
            problems.append('The budget instruction names stale execution terms')
        problems += te._consent_problems(ticket, active)
        if te.cancel_barrier(board, task_id, ledger):
            problems.append('Task is cancelled or stopped by its owner')
        if problems:
            raise te.ExecutionError('; '.join(problems), code=409)
        base = te.effective_budget(active) or {}
        if any(key not in base for key in increment):
            raise te.ExecutionError('An increment must extend an existing bounded budget dimension')
        total = {**base, **{key: base[key] + amount for key, amount in increment.items()}}
        restoration = _budget_stop_placement(ticket, active, ledger, base, board.runs_dir)
        grant = {'kind': 'budget_extension', 'id': operation, 'state': 'authorized',
                 'authorization_ref': authorization_ref, 'source': 'user', 'note': note.strip(), 'by': actor,
                 'at': now, 'workflow_id': active['workflow_id'], 'execution_sha': execution_sha,
                 'approval_request_id': (active.get('authorization') or {}).get('approval_request_id'),
                 'graph_created_at': active.get('graph_created_at'), 'base_allowance': base,
                 'additional_allowance': increment, 'allowance': total,
                 'base_grant_id': (active.get('budget_grant') or {}).get('id'),
                 **restoration,
                 'stop': task_transition.stop_snapshot(board, task_id)}
        _check_binding(board, config, task_id, active, grant)
        ledger.setdefault('transitions', {})[operation] = grant
        ls.write(ledger)
    return {'task_id': task_id, 'grant_id': operation, 'replayed': False,
            'budget_terms': view(ledger, active, board.runs_dir), 'launched': False}


def view(ledger, active, runs_dir):
    """One read-only budget view; pending consent is distinguished from effective allowance."""
    active = copy.deepcopy(active)
    grants = _pending(ledger, active.get('workflow_id'))
    if not grants:
        return None
    applied = active.get('budget_grant') or {}
    pending = [g for g in grants if g['state'] != 'applied']
    latest = pending[-1] if pending else next((g for g in grants if g['id'] == applied.get('id')), grants[-1])
    usage = te._account_budget(ledger, active, runs_dir)
    allowance = te.effective_budget(active) or {}
    return {'grant_id': latest['id'], 'authorization_ref': latest['authorization_ref'],
            'state': latest['state'], 'original_allowance': copy.deepcopy(active['settings'].get('budget')),
            'additional_allowance': copy.deepcopy(latest['additional_allowance']),
            'effective_allowance': copy.deepcopy(allowance), 'authorized_allowance': copy.deepcopy(latest['allowance']),
            'usage': usage, 'remaining': {key: max(0, amount - usage.get(
                'minutes' if key == 'max_minutes' else 'usd', 0)) for key, amount in allowance.items()},
            'effective': applied.get('id') == latest['id'], 'history': 'preserved; no usage reset'}


def authority_problem(board, task_id, active):
    """An applied increment retains its original Stop boundary for every provider admission."""
    from . import task_transition
    grant = active.get('budget_grant') or {}
    approval_id = (active.get('authorization') or {}).get('approval_request_id')
    ticket = board.read_ticket(task_id)
    request = te.store._approved_request(ticket, approval_id) or {}
    offer = request.get('execution_offer') or {}
    amendment = offer.get('validation_amendment') or {}
    if amendment.get('additional_budget'):
        if (not te.store._execution_offer_holds(request)
                or (ticket.get('definition_provenance') or {}).get('proposal_id') != amendment.get('proposal_id')
                or any(ticket.get(k) != v for k, v in amendment['definition'].items())
                or offer.get('execution_sha') != active.get('execution_sha')):
            return 'Amended execution scope no longer matches the recorded approval'
        if grant.get('authorization_ref') != approval_id and grant.get('id'):
            # A later independently authorized extension can supersede this cap.
            ledger = te.Ledger(board.workflow, task_id).load()
            later = (ledger.get('transitions') or {}).get(grant['id']) or {}
        else:
            later = {}
        authorized_cap = (later.get('allowance') if later.get('state') == 'applied'
                          and later.get('kind') == 'budget_extension'
                          and later.get('approval_request_id') == approval_id else amendment['total_budget'])
        if (grant.get('mode') != KIND or grant.get('approval_request_id') != approval_id
                or grant.get('execution_sha') != active.get('execution_sha')
                or te.effective_budget(active) != authorized_cap):
            return 'Effective provider cap does not match the recorded amendment approval'
    if (grant.get('mode') != KIND or grant.get('execution_sha') != active.get('execution_sha')
            or grant.get('approval_request_id') != (active.get('authorization') or {}).get('approval_request_id')):
        return None  # a carried old grant is accounting history, not this new approval's authority
    if task_transition.stop_snapshot(board, task_id) != grant['stop']:
        return 'Stop revoked this execution budget extension; no further dispatch or provider admission'
    return None


def activate(board, config, task_id, *, actor, now, live=(), probe=None):
    """Apply recorded consent once, under the existing worker, board and ledger locks.

    The journal precedes the effective write. A crash before or after either
    write reconciles the same grant; it never creates a new graph or allowance.
    """
    from . import task_projects
    board, config = task_projects.context(board, config, task_id)
    ls = te.Ledger(board.workflow, task_id)
    snapshot = ls.load()
    active = snapshot.get('active') or {}
    candidates = [g for g in _pending(snapshot, active.get('workflow_id')) if g['state'] != 'applied']
    if not candidates:
        return None
    worker = te._worker_lock(board.workflow, task_id)
    if worker is None:
        return {'outcome': 'busy', 'dispatch': False, 'message': 'Budget consent retained; worker ownership is held'}
    try:
        if te.runner_lives(task_id, active.get('workflow_id')) or te.task_activity(live, task_id):
            return {'outcome': 'busy', 'dispatch': False, 'message': 'Budget consent retained; recorder/worker is live or uncertain'}
        with te.store._Lock(board.lock_path), ls.locked():
            ledger = ls.load()
            active = ledger.get('active') or {}
            grants = [g for g in _pending(ledger, active.get('workflow_id')) if g['state'] != 'applied']
            for grant in grants:
                _check_binding(board, config, task_id, active, grant)
                if te.effective_budget(active) != grant['base_allowance'] or (
                        (active.get('budget_grant') or {}).get('id') != grant.get('base_grant_id')):
                    raise te.ExecutionError('Budget base changed; another increment cannot consume stale consent', code=409)
                grant['state'] = 'applying'
                ls.write(ledger)  # recoverable intention, before effective allowance changes
                _check_binding(board, config, task_id, active, grant)
                applied = applied_grant(active, grant, now)
                # Consent may wait behind a worker. Re-read the actual stop/hold at activation.
                restoration = _budget_stop_placement(board.read_ticket(task_id), active, ledger, grant['base_allowance'], board.runs_dir)
                if (te.recovery_stop_sha(active) == grant['recovery_stop_sha']
                        and restoration['placement'] != grant['placement']):
                    restoration['budget_stop'] = False  # later user edits do not become our hold
                applied.update(restoration)
                active['budget_grant'] = applied
                if not any(g['id'] == applied['id'] for g in ledger.setdefault('budget_grants', [])):
                    ledger['budget_grants'].append(copy.deepcopy(applied))
                grant.update(state='applied', applied_at=now, applied_by=actor)
                ls.write(ledger)
            return {'outcome': 'budget_extended', 'dispatch': False,
                    'budget_terms': view(ledger, active, board.runs_dir)}
    finally:
        worker.close()


def applied_grant(active, grant, now):
    previous = active.get('budget_grant') or {}
    epoch = (previous.get('accounting_grant_id') if previous.get('mode') == KIND else previous.get('id'))
    applied = {'id': grant['id'], 'mode': KIND, 'allowance': copy.deepcopy(grant['allowance']),
               'execution_sha': grant['execution_sha'], 'approval_request_id': grant['approval_request_id'],
               'additional_allowance': copy.deepcopy(grant['additional_allowance']),
               'accounting_grant_id': epoch, 'activated_at': now,
               'authorization_ref': grant['authorization_ref'], 'placement': copy.deepcopy(grant['placement']),
               'budget_stop': grant['budget_stop'], 'recovery_stop_sha': grant['recovery_stop_sha'],
               'stop': copy.deepcopy(grant['stop'])}
    return applied

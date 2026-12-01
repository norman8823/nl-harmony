"""One human decision for the displayed definition and managed execution terms."""
import copy

from harmony import task_projects, task_readiness as readiness
from harmony import task_execution as te, task_transition

store = te.store


def preview(board, config, task_id, *, expected_revision, proposal_id=None, execution_settings=None, intent="start", live=(), probe=None):
    board, config = task_projects.context(board, config, task_id)
    if intent not in ("start", "queue"):
        raise store.StoreError("Choose Start or Queue")
    ticket = board.read_ticket(task_id)
    metadata = store._normalise_board(ticket.get('board'), ticket)
    if type(expected_revision) is not int:
        raise store.StoreError('expected_revision must be an integer')
    if metadata['revision'] != expected_revision:
        raise store.StaleEdit(task_id, expected_revision, metadata['revision'])
    ledger = te.Ledger(board.workflow, task_id).load()
    if (ledger.get('active') or ledger.get('pending_intent') or ledger.get('cancel')
            or te.task_activity(live, task_id) or metadata.get('archived')
            or metadata['stage'] not in ('Blocked', 'Next')):
        raise store.StoreError('Resolve the current workflow or task state before reviewing a new managed run', code=409)
    chosen = None
    if proposal_id is not None:
        chosen = readiness._reviewable(task_id, readiness._proposals(task_id, ticket), proposal_id, ticket)['proposed']
    projected = copy.deepcopy(ticket)
    if chosen:
        projected.update(copy.deepcopy(chosen))
        projected.pop('execution_adoption', None)
    if execution_settings is not None:
        if not isinstance(execution_settings, dict):
            raise store.StoreError('execution_settings must be an object')
        projected['execution_settings'] = copy.deepcopy(execution_settings)
    projected = task_transition.fresh_ticket(board, config, task_id, projected)
    problems = te.definition_problems(projected)
    mode_problem = task_transition.preparation_problem(board, task_id)
    if mode_problem:
        problems.append(mode_problem)
    settings, errors = te.effective_settings(config, projected)
    problems += errors + te.dependency_problems(board, projected)
    problems += te.capability_problems(board.project_root, settings, probe)
    if problems:
        raise store.StoreError('Cannot prepare managed run: ' + '; '.join(problems), code=409)
    offer = te.execution_offer(projected, settings, te.execution_digest(projected, settings), board.project_root)
    binding = te._digest({'ticket': ticket, 'definition': chosen, 'offer': offer,
                          'graph': board.graph_raw(task_id), 'intent': intent})
    return {'task_id': task_id, 'expected_revision': expected_revision, 'proposal_id': proposal_id,
            'review_token': binding, 'definition': {k: projected.get(k) for k in store.INTAKE_DEFINITION_FIELDS},
            'execution_settings': copy.deepcopy(projected.get('execution_settings')),
            'scoped_execution': copy.deepcopy(projected.get('execution_scoped_run')),
            'offer': offer, 'grants_execution': False}


def approve(board, config, task_id, *, expected_revision, review_token, proposal_id=None,
            execution_settings=None, intent="start", actor, now, live=(), probe=None, runs_dir=None, admit=None):
    board, config = task_projects.context(board, config, task_id)
    import re
    if not isinstance(review_token, str) or not re.fullmatch('[a-f0-9]{16,64}', review_token):
        raise store.StoreError('Invalid managed review token', code=409)
    operation = 'intake-' + review_token
    ls = te.Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        te._settle_start_ticket(board, task_id, ledger, ls)
        journal = ledger.setdefault('transitions', {}).get(operation)
        if journal:
            if (journal['expected_revision'] != expected_revision or journal['proposal_id'] != proposal_id
                    or journal['input_settings'] != execution_settings):
                raise store.StoreError('This approval operation names different terms', code=409)
            if journal.get('intent', 'start') != intent:
                raise store.StoreError('Review the selected action again', code=409)
            if journal.get('queue_result'):
                return {**journal['queue_result'], 'replayed': True}
            known = ledger['requests'].get(journal.get('start_id'))
            if known:
                return te._replayed(board, task_id, ledger, known)
            shown = journal['shown']
        else:
            shown = preview(board, config, task_id, expected_revision=expected_revision,
                            proposal_id=proposal_id, execution_settings=execution_settings, intent=intent, live=live, probe=probe)
            if review_token != shown['review_token']:
                raise store.StoreError('The task or execution terms changed. Review again before approving', code=409)
            journal = {'kind': 'fresh_intake', 'intent': intent, 'expected_revision': expected_revision, 'proposal_id': proposal_id,
                       'input_settings': copy.deepcopy(execution_settings), 'shown': copy.deepcopy(shown),
                       'original_definition': {k: board.read_ticket(task_id).get(k) for k in store.INTAKE_DEFINITION_FIELDS},
                       'original_settings': copy.deepcopy(board.read_ticket(task_id).get('execution_settings')),
                       'original_scope': copy.deepcopy(board.read_ticket(task_id).get('execution_scoped_run')),
                       'state': 'review_approved', 'at': now, 'actor': actor}
            ledger['transitions'][operation] = journal
            ls.write(ledger)
    current = board.read_ticket(task_id)
    if current['board'].get('archived') or current.get('status') in ('DONE', store.CANCELLED) or store.cancellation_problem(current):
        raise store.StoreError('The task was archived, completed or cancelled during approval; no launch', code=409)
    definition = {k: current.get(k) for k in store.INTAKE_DEFINITION_FIELDS}
    if definition not in (journal['original_definition'], shown['definition']):
        raise store.StoreError('Definition changed during managed approval; review again', code=409)
    if current.get('execution_settings') not in (journal['original_settings'], shown['execution_settings']):
        raise store.StoreError('Execution settings changed during managed approval; review again', code=409)
    if shown['scoped_execution'] and not task_transition.scoped_allowed(
            board, task_id, {'scoped_execution': shown['scoped_execution']}):
        raise store.StoreError('A subsequent Stop revoked the reviewed task-specific permission', code=409)
    if proposal_id is not None:
        if current.get('definition_provenance', {}).get('proposal_id') != proposal_id:
            readiness.save(board, task_id, expected_revision=expected_revision, proposal_id=proposal_id,
                           actor=actor, now=now, via='companion', runs_dir=runs_dir, config=config, move_to_todo=True)
        card = board.card(task_id)
    elif current['board']['stage'] != 'Next':
        card = board.update(task_id, {'stage': 'Next',
                            'next_action': 'Reviewing the approved managed run.'},
                            expected_revision=expected_revision, actor=actor, now=now,
                            note='Human approved the displayed task definition and managed execution terms.')
    else:
        card = board.card(task_id)
    with store._Lock(board.lock_path), ls.locked():
        current = board.read_ticket(task_id)
        ledger = ls.load()
        te._settle_start_ticket(board, task_id, ledger, ls)
        known = ledger['requests'].get(ledger.get('transitions', {}).get(operation, {}).get('start_id'))
        if known:
            return te._replayed(board, task_id, ledger, known)
        if (current['board'].get('archived') or current.get('status') in ('DONE', store.CANCELLED)
                or store.cancellation_problem(current) or ledger.get('cancel') or ledger.get('active')):
            raise store.StoreError('Task state changed during approval; reconcile the existing operation', code=409)
        if ({k: current.get(k) for k in store.INTAKE_DEFINITION_FIELDS} != shown['definition']
                or current.get('execution_settings') not in (journal['original_settings'], shown['execution_settings'])):
            raise store.StoreError('Task definition or execution settings changed during approval; review again', code=409)
        if current.get('execution_scoped_run') not in (journal.get('original_scope'), shown['scoped_execution']):
            raise store.StoreError('Another task-specific operation changed during approval', code=409)
        if shown['scoped_execution'] and not task_transition.scoped_allowed(board, task_id, {'scoped_execution': shown['scoped_execution']}):
            raise store.StoreError('A subsequent Stop revoked the reviewed task-specific permission', code=409)
        if task_transition.preparation_problem(board, task_id):
            raise store.StoreError(task_transition.preparation_problem(board, task_id), code=409)
        proposed = copy.deepcopy(current)
        if shown['execution_settings'] is not None:
            proposed['execution_settings'] = copy.deepcopy(shown['execution_settings'])
        if shown['scoped_execution']:
            proposed['execution_scoped_run'] = copy.deepcopy(shown['scoped_execution'])
        settings, errors = te.effective_settings(config, proposed)
        if errors or te.execution_digest(proposed, settings) != shown['offer']['execution_sha']:
            raise store.StoreError('Approved semantic execution terms changed; no launch', code=409)
        if proposed != current:
            metadata = store._normalise_board(current.get('board'), current)
            revision = metadata['revision'] + 1
            proposed['board'] = store.Board._bumped(metadata, revision, actor, now)
            proposed['history'] = board._audit(task_id, current) + [{'action': 'fresh_execution_terms',
                'operation_id': operation, 'revision': revision, 'at': now, 'by': actor}]
            store._replace_atomically(board.tickets / f'{task_id}.json', proposed)
        card = board.card(task_id)
    requested = te.request_execution(board, config, task_id, expected_revision=card['board']['revision'],
                                     actor=actor, now=now, live=live, probe=probe)
    if requested['outcome'] == 'missing_config':
        return requested
    if requested['settings']['execution_sha'] != shown['offer']['execution_sha']:
        raise store.StoreError('Definition saved, but execution terms changed. No execution approval recorded; review again', code=409)
    if requested['outcome'] == 'awaiting_approval':
        request = requested['approval_request']
        card = board.decide(task_id, request_id=request['id'], action='task_execute', gate=request['gate_id'],
                            binding=request['binding_token'], decision='approve', actor=actor, now=now,
                            via='companion')['card']
    else:
        card = board.card(task_id)
    if intent == 'queue':
        from harmony import task_queue
        result = task_queue.enqueue(board, config, task_id, expected_revision=card['board']['revision'],
                                    actor=actor, now=now, live=live, probe=probe, confirmation=operation)
        if not result['queued']:
            raise store.StoreError(result['message'], code=409)
        result = {'queued': True, 'outcome': 'queued', 'message': result['message']}
        with ls.locked():
            ledger = ls.load()
            ledger['transitions'][operation]['queue_result'] = result
            ls.write(ledger)
        return result
    if shown['scoped_execution']:
        with ls.locked():
            ledger = ls.load()
            ledger['transitions'][operation]['start_id'] = shown['scoped_execution']['operation_id']
            ls.write(ledger)
        request = next(r for r in board._requests(task_id, board.read_ticket(task_id))
                       if r.get('state') == 'approved' and r.get('execution_offer', {}).get('execution_sha') == shown['offer']['execution_sha'])
        return task_transition.start_fresh(board, config, task_id, approval_request_id=request['id'],
                                          actor=actor, now=now, live=live, probe=probe, admit=admit)
    with ls.locked():
        ledger = ls.load(); ledger['transitions'][operation]['start_id'] = 'start-' + review_token[:24]; ls.write(ledger)
    return te.kickoff(board, config, task_id, request_id='start-' + review_token[:24],
                       expected_revision=card['board']['revision'], actor=actor, now=now,
                       live=live, probe=probe, admit=admit)

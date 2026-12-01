"""Offer an evidenced validation-only change to a stopped managed claim."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

from . import project_setup, task_evidence, task_execution as te, task_projects, task_transition

KIND = 'validation_amendment'
CASE = re.compile(r'tests/(?:[A-Za-z0-9_-]+/)*test_[A-Za-z0-9_]+\.py(?:::[A-Za-z0-9_]+)+(?:\[[^\]\r\n]+\])?')
FAILURE = re.compile(r'^(FAILED|ERROR) (tests/\S+) - ([^\r\n]+)$', re.MULTILINE)
PYTEST_EXACT = """import sys, pytest
separator = sys.argv.index('--')
excluded = frozenset(sys.argv[1:separator])
class ApprovedExclusions:
    def pytest_collection_modifyitems(self, config, items):
        omitted = [item for item in items if item.nodeid in excluded]
        items[:] = [item for item in items if item.nodeid not in excluded]
        if omitted:
            config.hook.pytest_deselected(items=omitted)
raise SystemExit(pytest.main(sys.argv[separator + 1:], plugins=[ApprovedExclusions()]))
"""


def _error(message):
    return te.ExecutionError(message, code=409)


def _read(path):
    try:
        return path.read_bytes()
    except OSError as exc:
        raise _error(f'Cannot read validation evidence {path.name}: {exc.strerror}') from None


def _summary(path):
    try:
        return {node: (state, diagnostic) for state, node, diagnostic
                in FAILURE.findall(_read(path).decode())}
    except UnicodeError:
        raise _error(f'Validation evidence {path.name} must be UTF-8') from None


def _check_log(board, active, result):
    """Identify the check output retained by this workflow, not a later recovery run."""
    if result.get('workflow_id') != active['workflow_id'] or not result.get('log'):
        return None
    folder = Path(board.workflow).resolve() / 'executions' / str(active['task_id'])
    path = (board.project_root / result['log']).resolve()
    stem = Path(result['id']).stem
    if path.parent == folder and path.name.startswith(f"{active['workflow_id']}-validate-{stem}-"):
        return path
    return None


def _amended_profile(board, active, ref):
    """Only deselect individual pytest outcomes reproduced in the retained and baseline logs."""
    root = Path(board.workflow).resolve()
    if not isinstance(ref, str) or Path(ref).is_absolute():
        raise _error('Provide an evidence path relative to the board workflow directory')
    path = (root / ref).resolve()
    if not path.is_relative_to(root):
        raise _error('Validation evidence must be within the board workflow directory')
    raw = _read(path)
    try:
        report = json.loads(raw)
    except (ValueError, UnicodeError):
        raise _error('Validation amendment evidence must be a JSON object') from None
    workflow_id = active['workflow_id']
    if (not isinstance(report, dict) or report.get('task_id') != active.get('task_id')
            or report.get('workflow_id') != workflow_id or not isinstance(report.get('base_commit'), str)
            or not re.fullmatch('[0-9a-f]{40,64}', report['base_commit'])):
        raise _error('Evidence must name this task, the stopped workflow and the unchanged baseline commit')
    profile = copy.deepcopy(te.active_validation(active['settings']))
    reports = report.get('matching_check_results')
    if not profile or not isinstance(reports, list) or not reports:
        raise _error('Name at least one baseline-confirmed managed check')
    suites = {s['pattern']: (i, s) for i, s in enumerate(profile['test_suites'])}
    excluded, evidence = {}, {ref: hashlib.sha256(raw).hexdigest()}
    from .worker_readiness import native_argv
    for row in reports:
        name = row.get('check') if isinstance(row, dict) else None
        if not isinstance(name, str) or name not in suites or name in excluded:
            raise _error('Each exception must name a distinct, currently approved check')
        index, suite = suites[name]
        check = suite.get('project_check')
        native = native_argv(check) if check else []
        if native[1:3] != ['-m', 'pytest']:
            raise _error('An exception can name only individual tests in a generated pytest check')
        baseline_name = row.get('baseline_log')
        if not isinstance(baseline_name, str) or Path(baseline_name).name != baseline_name:
            raise _error('Each reported check needs its baseline log next to the evidence file')
        baseline_log = (path.parent / baseline_name).resolve()
        result = te.Ledger(board.workflow, active['task_id']).load().get('validation_evidence', {}).get(f'.workflow/managed-checks/{name}', {})
        original = _check_log(board, active, result)
        if not baseline_log.is_relative_to(root) or not original:
            raise _error('Cannot identify a unique retained validation log for this check')
        baseline = _summary(baseline_log)
        recorded = _summary(original)
        rows = row.get('nodes')
        if not isinstance(rows, list) or not rows:
            raise _error('Name the exact pytest nodes to exclude')
        nodes = []
        for item in rows:
            node = item.get('node') if isinstance(item, dict) else None
            if (not isinstance(node, str) or not CASE.fullmatch(node) or node in nodes
                    or recorded.get(node) != (item.get('outcome'), item.get('diagnostic'))
                    or baseline.get(node) != recorded[node]):
                raise _error('Each exclusion needs the same test outcome and diagnostic in both logs')
            nodes.append(node)
        # Pytest's --deselect takes prefixes. Select exact node IDs so a case
        # added later with the same prefix remains required.
        prefix = check['argv'][:len(check['argv']) - len(native)]
        command = {**check, 'argv': [*prefix, native[0], '-c', PYTEST_EXACT, *sorted(nodes), '--', *native[3:]]}
        try:
            replacement = project_setup.adapter_suite(project_setup.command_shape(command))
        except ValueError as exc:
            raise _error(str(exc)) from None
        profile['test_suites'][index] = {**replacement, **{k: suite[k] for k in ('freshness',) if k in suite}}
        excluded[name] = sorted(nodes)
        for log in (baseline_log, original):
            evidence[str(log.relative_to(root))] = hashlib.sha256(_read(log)).hexdigest()
    return te.validation_shape(profile), {'baseline': report['base_commit'], 'excluded': excluded, 'evidence': evidence}


def _stopped(board, task_id, ledger, ticket, live, *, scope_amendment=False):
    active = ledger.get('active') or {}
    hold = te._environment_hold(board, task_id, active)
    graph = board.graph_raw(task_id)
    next_node = te._next_node(graph) if graph else None
    if (active.get('state') != 'stopped' or not hold or not active.get('evidence_plan', {}).get('checks')
            or not graph or graph.get('created_at') != active.get('graph_created_at')
            or graph.get('revision') != active.get('graph_revision')
            or not next_node or (not scope_amendment and next_node['type'] != 'review')):
        if scope_amendment:
            raise _error('Scope and time recovery requires the unchanged stopped graph and an unfinished phase')
        raise _error('A validation amendment requires a stopped environment hold with an independent review ready')
    last = (active.get('attempts') or [{}])[-1]
    retry_correction = (next_node.get('type') == 'correct' and next_node.get('state') == 'failed'
                        and last.get('role') == 'correction' and last.get('state') == 'recorded'
                        and last.get('run_id') == hold.get('run_id') and last.get('node') == next_node['id']
                        and str(next_node.get('reason')).startswith(last['run_id'] + ':'))
    if scope_amendment and ((hold.get('diagnosis') or {}).get('class') != 'scope_permission_decision'
                            or (next_node.get('state') != 'pending' and not retry_correction)):
        raise _error('The recorded scope decision does not lead to a fresh unfinished phase')
    problems = [te.cancel_barrier(board, task_id, ledger), te._activity_problem(te.task_activity(live, task_id)),
                te._replacement_ownership_problem(board, task_id, active)]
    if any(problems) or te.store._has_blocker(ticket.get('blocker')):
        raise _error(next((p for p in problems if p), 'The ticket has a separate blocker'))
    return active, hold, graph


def saved_scope_candidate(ledger):
    """Recognize a definition save that retired the workflow it was meant to clarify."""
    op = ledger.get('definition_operation') or {}
    row = (ledger.get('history') or [{}])[-1]
    return (not ledger.get('active') and op.get('state') == 'saved'
            and op.get('approve_clarification') is False and bool(op.get('proposal_id'))
            and row.get('workflow_id') == ledger.get('continuation_workflow')
            and row.get('outcome') == 'superseded'
            and row.get('reason') == f"settled for definition save {op.get('id')}; evidence retained")


def _saved_scope(board, config, task_id, ledger, ticket, live):
    from . import task_budget

    if not saved_scope_candidate(ledger):
        raise _error('No workflow was retired by the current saved scope clarification')
    op, row = ledger['definition_operation'], ledger['history'][-1]
    proposal_id = op['proposal_id']
    provenance = ticket.get('definition_provenance') or {}
    proposal = next((p for p in ticket.get('definition_proposals') or [] if p.get('id') == proposal_id), {})
    event = next((e for e in reversed(ticket.get('history') or []) if e.get('action') == 'definition_save'), {})
    changes = event.get('changes') or {}
    definition = op.get('definition')
    expected = {'scope': ticket.get('scope')}
    if isinstance(definition, dict) and 'acceptance_criteria' in definition:
        expected['acceptance_criteria'] = ticket.get('acceptance_criteria')
    if (provenance.get('operation_id') != op['id'] or provenance.get('proposal_id') != proposal_id
            or not provenance.get('reviewed') or proposal.get('state') != 'accepted'
            or event.get('proposal_id') != proposal_id or set(changes) != {'scope'}
            or changes['scope'].get('to') != ticket.get('scope')
            or definition != expected or proposal.get('proposed') != definition):
        raise _error('The reviewed saved scope no longer matches the definition save that retired the workflow')
    hold = te.held_decision(board, task_id, row)
    graph, issue = te._load_graph(board, task_id)
    if (issue or not graph or graph.get('created_at') != row.get('graph_created_at')
            or not hold or (hold.get('diagnosis') or {}).get('class') != 'scope_permission_decision'):
        raise _error('Recovery requires the original graph and its recorded scope decision')
    next_node = te._next_node(graph) or {}
    attempts = row['attempts']
    last = attempts[-1] if attempts else {}
    retry = (next_node.get('type') == 'correct' and next_node.get('state') == 'failed'
             and last.get('node') == next_node['id'] and last.get('role') == 'correction'
             and last.get('state') == 'recorded' and last.get('run_id') == hold.get('run_id')
             and str(next_node.get('reason')).startswith(str(last['run_id']) + ':'))
    review = (next_node.get('type') == 'review'
              and all(n['type'] in ('review', 'release') or n['state'] in ('completed', 'skipped')
                      for n in graph['nodes']))
    combined_review = ('Budget draft:' in (proposal.get('rationale') or '') and next_node.get('type') == 'review'
                       and hold.get('run_id') == last.get('run_id') and last.get('node') in next_node['deps'])
    if not (retry or review or combined_review):
        raise _error('The next unfinished phase does not match the recorded scope stop')
    proof = {(a['node'], a['run_id']) for a in attempts if a['state'] == 'recorded'}
    segment_start = 0
    if row.get('follow_through'):
        journal = next((j for key, j in ledger.get('transitions', {}).items()
                        if key.startswith(row['workflow_id'] + '.follow-') and j.get('state') == 'settled'
                        and j.get('new_graph', {}).get('created_at') == graph['created_at']), None)
        if not journal or journal.get('old_created_at') not in row.get('budget_graphs', []):
            raise _error('The follow-through graph has no matching settled transition')
        segment_start = journal['segment_start']
        if type(segment_start) is not int or not 0 < segment_start <= len(attempts):
            raise _error('The follow-through attempt boundary cannot be verified')
        prior = {a['run_id'] for a in attempts[:segment_start] if a['state'] == 'recorded'}
        proof = {(a['node'], a['run_id']) for a in attempts[segment_start:] if a['state'] == 'recorded'}
        # Rollover adopts the prior writer and review under fresh node IDs.
        for seed in journal['new_graph']['nodes']:
            proof.update((seed['id'], run) for run in seed['run_ids'] if run in prior)
    if (any((node['id'], run) not in proof for node in graph['nodes'] for run in node.get('run_ids', []))
            or not any(run == hold.get('run_id') for _, run in proof)):
        raise _error('The retained attempts do not prove the original graph and scope decision')
    problems = [te.history_problem(ledger.get('history'), task_id), te.cancel_barrier(board, task_id, ledger),
                te._activity_problem(te.task_activity(live, task_id)),
                te._replacement_ownership_problem(board, task_id, row), task_budget.authority_problem(board, task_id, row)]
    if any(problems) or te.store._has_blocker(ticket.get('blocker')):
        raise _error(next((p for p in problems if p), 'The ticket has a separate blocker'))
    if not row.get('evidence_plan', {}).get('checks'):
        raise _error('The retained workflow has no modern approved validation plan')
    archived = copy.deepcopy(row)
    archived.update(contract=te.CLAIM_CONTRACT, graph_revision=graph['revision'],
                    default_ceiling=te.DEFAULT_CEILING if row['settings'].get('budget') else te.HISTORICAL_DEFAULT_CEILING)
    if segment_start:
        archived['segment_start'] = segment_start
    settings, issues = te.effective_settings(config, ticket, claim=archived)
    before = {**ticket, 'scope': changes['scope'].get('from')}
    if (issues or settings != row['settings']
            or te.execution_digest(before, settings) != row.get('execution_sha')):
        raise _error('Execution settings or the prior approved definition changed independently of the saved scope')
    before_paths = te.store._dict(before['scope']).get('in_scope') or []
    after_paths = te.store._dict(ticket['scope']).get('in_scope') or []
    terms = {'source': 'saved_scope', 'definition_operation': op['id'], 'archived_sha': te._digest(row),
             'added_scope': [path for path in after_paths if path not in before_paths],
             'removed_scope': [path for path in before_paths if path not in after_paths],
             'total_budget': te.effective_budget(archived)}
    if 'Budget draft:' in (proposal.get('rationale') or ''):
        accounting = {**ledger, 'history': ledger['history'][:-1]}
        terms.update(_budget_draft(board, task_id, accounting, archived, proposal),
                     proposal_id=proposal_id, definition=definition, next_node=next_node['id'])
    if retry:
        terms.update(next_node=next_node['id'], retry_after_run=last['run_id'])
    return archived, hold, graph, settings, terms


def _projected(board, config, ticket, active, validation, *, use_project=False):
    from . import project_settings
    original_config = {**config, 'validation': active['settings'].get('validation')} if use_project else config
    original, problems = te.effective_settings(original_config, ticket, claim=active)
    if problems or te.execution_digest(ticket, original) != active['execution_sha']:
        raise _error('Other execution terms changed since the stopped workflow was approved')
    proposed = copy.deepcopy(ticket)
    if not use_project:
        proposed['execution_settings'] = {**te.store._dict(ticket.get('execution_settings')), 'validation': validation}
    settings, problems = te.effective_settings(config, proposed, claim=active)
    if not task_transition.scoped_allowed(board, ticket['id'], settings):
        problem = project_settings.managed_problem(board, ticket['id'])
        if problem:
            problems.append(problem)
    if problems:
        raise _error('; '.join(problems))
    return proposed, settings, te.execution_digest(proposed, settings)


def _project_profile(board, config, ticket, active):
    """Discover the configured replacement and check its stock wrappers without running new commands."""
    old = te.active_validation(active['settings'])
    new = config.get('validation')
    if not old or not new or te.store._dict(ticket.get('execution_settings')).get('validation') is not None:
        return None
    _, settings, digest = _projected(board, config, ticket, active, new, use_project=True)
    if digest == active['execution_sha']:
        return None
    proposed = te.active_validation(settings)
    old_checks = old.get('test_suites') or []
    new_checks = (proposed or {}).get('test_suites') or []
    if not old_checks or len(old_checks) != len(new_checks) or any(
            not suite.get('project_check') for suite in old_checks + new_checks):
        raise _error('Changing required check coverage needs a separate validated proposal')
    command_fields = {'test_suites', 'readiness'}
    if {k: v for k, v in old.items() if k not in command_fields} != {
            k: v for k, v in proposed.items() if k not in command_fields}:
        raise _error('The project changed validation requirements beyond its generated commands')
    def probe_shape(profile):
        return [(row.get('kind'), row.get('cwd')) for row in profile.get('readiness', [])]
    if probe_shape(old) != probe_shape(proposed):
        raise _error('The project changed the scope of its validation readiness probes')
    for suite in new_checks:
        if problem := project_setup.adapter_problem(board.project_root, suite):
            raise _error(f"Current project validation is not ready: {suite['pattern']}: {problem}")
    def native_command(suite):
        from .worker_readiness import native_argv
        return native_argv(suite['project_check'])
    changes = [{'from': prior['pattern'], 'to': current['pattern'],
                'previous_command': native_command(prior), 'current_command': native_command(current)}
               for prior, current in zip(old_checks, new_checks) if current != prior]
    if not changes:
        return None
    return proposed, {'source': 'project_profile', 'profile_sha': te._digest(proposed), 'changes': changes,
                      'readiness_changed': old.get('readiness') != proposed.get('readiness')}


def budget_proposal(ticket, state='unreviewed'):
    return next((p for p in ticket.get('definition_proposals') or [] if p.get('state') == state
                 and 'Budget draft:' in (p.get('rationale') or '')), None)


def _budget_draft(board, task_id, ledger, active, proposal):
    from . import task_budget
    # Legacy scope proposals carry their non-authorizing budget draft in rationale.
    draft = re.findall(r'Budget draft: \+(\d+) minutes, cap (\d+) with prior usage retained', proposal.get('rationale') or '')
    if len(draft) != 1:
        raise _error('The proposal needs one explicit additional-minute draft and total cap')
    extra, cap = map(int, draft[0])
    increment = te.additional_budget_limits({'max_minutes': extra}) if extra else {'max_minutes': 0}
    base = te.effective_budget(active) or {}
    if base.get('max_minutes', 0) <= 0 or base['max_minutes'] + extra != cap:
        raise _error('The proposed cap does not equal the current allowance plus the proposed minutes')
    if any(g['state'] != 'applied' for g in task_budget._pending(ledger, active['workflow_id'])):
        raise _error('A separate budget decision is pending')
    if problem := task_budget.authority_problem(board, task_id, active):
        raise _error(problem)
    return dict(base_budget=base, additional_budget=increment, total_budget={**base, 'max_minutes': cap},
                usage=te._account_budget(ledger, copy.deepcopy(active), board.runs_dir),
                stop=task_transition.stop_snapshot(board, task_id))


def _scope_budget(board, config, task_id, ledger, ticket, proposal_id, live):
    from . import task_queue, task_readiness
    active, hold, graph = _stopped(board, task_id, ledger, ticket, live, scope_amendment=True)
    proposal = task_readiness._reviewable(task_id, task_readiness._proposals(task_id, ticket), proposal_id, ticket)
    chosen = proposal['proposed']
    if set(task_readiness._definition_changes(ticket, chosen)) != {'scope'}:
        raise _error('The proposal must change scope and retain the saved acceptance criteria')
    budget_terms = _budget_draft(board, task_id, ledger, active, proposal)
    q = task_queue.QueueStore(board.workflow).load()
    head = q.get('paused') or {}
    if q.get('current') or (head.get('kind'), head.get('task_id'), head.get('workflow_id')) != (
            'serial_failure', task_id, active['workflow_id']):
        raise _error('The stopped workflow no longer owns the paused queue position')
    projected = {**ticket, **chosen}
    settings, problems = te.effective_settings(config, projected, claim=active)
    if problems or settings != active['settings'] or te.execution_digest(ticket, settings) != active['execution_sha']:
        raise _error('The original execution settings or definition changed')
    old_paths = ticket['scope'].get('in_scope') or []
    new_paths = chosen['scope'].get('in_scope') or []
    terms = dict(source='scope_budget', proposal_id=proposal_id, definition=chosen, **budget_terms,
                 added_scope=[item for item in new_paths if item not in old_paths],
                 removed_scope=[item for item in old_paths if item not in new_paths], queue_revision=q['revision'],
                 next_node=te._next_node(graph)['id'], amended_sha=te.execution_digest(projected, settings))
    if te._next_node(graph)['state'] == 'failed':
        terms['retry_after_run'] = hold['run_id']
    return active, hold, graph, settings, terms


def request(board, config, task_id, *, request_id, expected_revision, evidence=None, actor, now, live=(),
            use_project=False, use_saved_scope=False, proposal_id=None):
    board, config = task_projects.context(board, config, task_id)
    if not te.valid_request_id(request_id) or type(expected_revision) is not int:
        raise _error('A unique request_id and current expected_revision are required')
    ls = te.Ledger(board.workflow, task_id)
    with te.store._Lock(board.lock_path), ls.locked():
        ledger = ls.load()
        ticket = board.read_ticket(task_id)
        known = ledger['requests'].get(request_id)
        fingerprint = te._digest({'revision': expected_revision, 'evidence': evidence, 'use_project': use_project,
                                  **({'saved_scope': True} if use_saved_scope else {}),
                                  **({'proposal_id': proposal_id} if proposal_id else {})})
        if known:
            if known['fingerprint'] != fingerprint:
                raise _error('This request_id already names different terms')
            return {**known['outcome'], 'dispatch': False, 'replayed': True}
        metadata = te.store._normalise_board(ticket.get('board'), ticket)
        if metadata['revision'] != expected_revision:
            raise te.store.StaleEdit(task_id, expected_revision, metadata['revision'])
        if proposal_id:
            active, hold, graph, settings, terms = _scope_budget(board, config, task_id, ledger, ticket, proposal_id, live)
            proposed, digest = {**ticket, **terms['definition']}, terms['amended_sha']
        elif use_saved_scope:
            active, hold, graph, settings, terms = _saved_scope(board, config, task_id, ledger, ticket, live)
        else:
            active, hold, graph = _stopped(board, task_id, ledger, ticket, live)
        problems = te._consent_problems(ticket, active)
        if problems or ledger.get('pending_intent') or not active.get('authorization', {}).get('approval_request_id'):
            raise _error('The stopped workflow must still have its original consent and no other pending intent')
        if use_saved_scope:
            from . import task_queue
            queue = task_queue.QueueStore(board.workflow).load()
            head = queue.get('paused') or {}
            if (head.get('kind'), head.get('task_id'), head.get('workflow_id')) != (
                    'serial_failure', task_id, active['workflow_id']) or queue.get('current'):
                raise _error('The retired workflow must still be the blocked serial queue head')
            terms['queue_revision'] = queue['revision']
            proposed, digest = ticket, te.execution_digest(ticket, settings)
        elif use_project:
            profile = _project_profile(board, config, ticket, active)
            if not profile:
                return None
            validation, terms = profile
            from . import task_queue
            queue = task_queue.QueueStore(board.workflow).load()
            head = queue.get('paused') or {}
            if (head.get('kind'), head.get('task_id'), head.get('workflow_id')) == (
                    'serial_failure', task_id, active['workflow_id']):
                terms['queue_revision'] = queue['revision']
            for prior in ticket.get('approval_requests') or []:
                prior_terms = (prior.get('execution_offer') or {}).get('validation_amendment') or {}
                if (prior.get('state') in ('changes_requested', 'deferred')
                        and prior_terms.get('profile_sha') == terms['profile_sha']
                        and prior_terms.get('stop_sha') == te.recovery_stop_sha(active)):
                    return {'outcome': 'held', 'dispatch': False,
                            'message': 'The proposed project validation profile was rejected. The workflow remains held.'}
        elif not proposal_id:
            validation, terms = _amended_profile(board, {**active, 'task_id': task_id}, evidence)
        if not use_saved_scope and not proposal_id:
            proposed, settings, digest = _projected(board, config, ticket, active, validation, use_project=use_project)
        terms.update(workflow_id=active['workflow_id'], stop_sha=te.recovery_stop_sha(active),
                     decision_sha=te._digest(hold), graph_sha=te._digest(graph),
                     checkout=task_evidence.FINGERPRINT(board.project_root),
                     original_approval=active['authorization']['approval_request_id'])
        if not terms['checkout']:
            raise _error('The stopped checkout cannot be fingerprinted')
        offer = te.execution_offer(proposed, settings, digest)
        offer.update(project_root=str(board.project_root), validation_amendment=terms)
        if use_saved_scope or proposal_id:
            offer.update(resolves_decision=te.decision_binding(active['workflow_id'], hold))
            if terms['total_budget']:
                offer['budget'] = terms['total_budget']
        doc, approval = te._execution_request(board, task_id, ticket, metadata, expected_revision, offer,
                                             request_id, actor, now, via=KIND, bind_offer=True)
        if proposal_id:
            approval['summary'] = f"Approve {proposal_id} and continue {active['workflow_id']} at {terms['next_node']}"
        elif use_saved_scope:
            phase = terms.get('next_node') or 'independent review'
            approval['summary'] = f"Authorize execution of the saved scope for {active['workflow_id']} and resume at {phase}"
        elif use_project:
            approval['summary'] = (f"Use the current project validation profile for {active['workflow_id']}. "
                                   "Its generated check commands differ from those approved for this stopped workflow.")
        else:
            approval['summary'] = f"Approve task-only validation exceptions and resume {active['workflow_id']} at independent review"
            approval['evidence'] = [evidence]
        doc['approval_requests'][-1] = copy.deepcopy(approval)
        doc['history'][-1]['request'] = copy.deepcopy(approval)
        outcome = dict(task_id=task_id, request_id=request_id, outcome='awaiting_approval', dispatch=False,
                       settings=offer, approval_request=approval, message=approval['summary'])
        ledger['pending_intent'] = dict(request_id=request_id, approval_request_id=approval['id'],
                                       execution_sha=digest, at=now,
                                       validation_amendment=terms['source'] if use_saved_scope or use_project or proposal_id else evidence)
        te._commit_start(board, task_id, ledger, ls, ticket, doc, request_id, fingerprint, outcome, now)
        return outcome


def _bound_profile(board, config, task_id, ledger, ticket, request, live):
    intent = ledger.get('pending_intent') or {}
    terms = te.store._dict(request.get('execution_offer')).get('validation_amendment') or {}
    if (not terms or not request.get('binding', {}).get('execution_offer_sha')
            or request.get('id') != intent.get('approval_request_id') or not intent.get('validation_amendment')
            or not te.store._execution_offer_holds(request)):
        raise _error('The decision must name the exact pending validation amendment')
    if terms.get('source') == 'scope_budget':
        active, hold, graph, validation, verified = _scope_budget(board, config, task_id, ledger, ticket, terms['proposal_id'], live)
        if request.get('state') == 'pending' and te._consent_problems(ticket, active):
            raise _error('Original execution consent changed')
    elif terms.get('source') == 'saved_scope':
        active, hold, graph, validation, verified = _saved_scope(board, config, task_id, ledger, ticket, live)
        if request.get('state') == 'pending' and te._consent_problems(ticket, active):
            raise _error('The prior workflow consent has changed')
    else:
        active, hold, graph = _stopped(board, task_id, ledger, ticket, live)
    if 'queue_revision' in terms:
        from . import task_queue
        q = task_queue.QueueStore(board.workflow).load()
        head = q.get('paused') or {}
        if (q['revision'] != terms['queue_revision'] or q.get('current')
                or (head.get('kind'), head.get('task_id'), head.get('workflow_id')) !=
                ('serial_failure', task_id, active['workflow_id'])):
            raise _error('The queue changed after Harmony proposed recovery. The held workflow stays in place.')
    if terms.get('source') == 'project_profile':
        profile = _project_profile(board, config, ticket, active)
        if not profile:
            raise _error('The offered project validation profile is no longer current')
        validation, verified = profile
    elif terms.get('source') not in ('saved_scope', 'scope_budget'):
        validation, verified = _amended_profile(board, {**active, 'task_id': task_id}, intent['validation_amendment'])
    if 'additional_budget' in verified:
        if any(terms.get(k) != verified.get(k) for k in ('base_budget', 'additional_budget', 'total_budget', 'usage')):
            raise _error('The provider allowance or prior usage changed after the combined offer was displayed')
        if any(terms.get(k) != verified.get(k) for k in ('definition', 'proposal_id', 'next_node')):
            raise _error('The scope proposal or next unfinished phase changed after the combined offer was displayed')
    if (any(terms.get(k) != v for k, v in verified.items())
            or terms['workflow_id'] != active['workflow_id'] or terms['stop_sha'] != te.recovery_stop_sha(active)
            or terms['decision_sha'] != te._digest(hold) or terms['graph_sha'] != te._digest(graph)
            or terms['checkout'] != task_evidence.FINGERPRINT(board.project_root)
            or terms['original_approval'] != active['authorization']['approval_request_id']):
        raise _error('The stopped workflow, checkout or evidence changed since review')
    return active, graph, terms, validation


def verify_decision(board, task_id, ticket, request):
    """Keep the workflow's existing consent if the offered evidence has gone stale."""
    board, config = task_projects.context(board, te.load_config(board.board_root), task_id)
    _bound_profile(board, config, task_id, te.Ledger(board.workflow, task_id).load(), ticket, request, ())


def activate(board, config, task_id, ledger, ls, intent, *, approval_request_id, actor, now, live, probe, admit):
    from . import task_continuation, task_queue
    ticket = board.read_ticket(task_id)
    metadata = te.store._normalise_board(ticket.get('board'), ticket)
    approved = te.store._approved_request(ticket, approval_request_id) or {}
    if not approved:
        raise _error('The exact validation amendment must be explicitly approved')
    active, graph, terms, validation = _bound_profile(board, config, task_id, ledger, ticket, approved, live)
    use_project = terms.get('source') == 'project_profile'
    saved_scope = terms.get('source') == 'saved_scope'
    combined = 'additional_budget' in terms
    if combined and not saved_scope:
        from . import task_readiness
        proposals = task_readiness._proposals(task_id, ticket)
        proposal = task_readiness._reviewable(task_id, proposals, terms['proposal_id'], ticket)
        chosen = proposal['proposed']
        proposed, _ = task_readiness.reviewed_definition(board, task_id, ticket, metadata, proposals, proposal,
            chosen, task_readiness._definition_changes(ticket, chosen), intent['request_id'], actor, now,
            KIND, approved['summary'])
        settings, digest = validation, te.execution_digest(proposed, validation)
    elif saved_scope:
        proposed, settings = ticket, validation
        digest = te.execution_digest(ticket, settings)
    else:
        proposed, settings, digest = _projected(board, config, ticket, active, validation, use_project=use_project)
    auth = te.authorization(ticket, metadata['revision'], digest, ledger)
    if digest != intent['execution_sha'] or auth[:2] != ('authorized_approval', approval_request_id):
        raise _error('The current execution approval does not cover this validation amendment')
    q = task_queue.QueueStore(board.workflow).load()
    paused = q.get('paused') or {}
    problem = task_continuation.admission_problem(board, task_id, live, admit)
    if paused and (paused.get('kind'), paused.get('task_id'), paused.get('workflow_id')) != ('serial_failure', task_id, active['workflow_id']):
        problem = 'The queue is held at a different decision'
    budget = terms['total_budget'] if combined else te.effective_budget(active)
    if not problem and budget:
        from . import task_recovery
        accounting = {**ledger, 'history': ledger['history'][:-1]} if saved_scope else ledger
        problem = task_recovery.budget_problem(budget, te._account_budget(accounting, active, board.runs_dir))
    if not problem and (saved_scope or combined) and not task_transition.scoped_allowed(board, task_id, settings):
        from . import project_settings
        problem = project_settings.managed_problem(board, task_id)
    outcome = dict(task_id=task_id, request_id=intent['request_id'], workflow_id=active['workflow_id'],
                   validation_amendment=True, dispatch=False)
    if 'queue_revision' in terms:
        outcome['serial_revision'] = terms['queue_revision']
    if problem:
        return {**outcome, 'outcome': 'not_admitted', 'message': problem, 'problems': [problem]}
    worker = te._worker_lock(board.workflow, task_id)
    if worker is None:
        raise _error('Prior worker still holds the task')
    try:
        if not use_project and not saved_scope and not combined:
            current_suites = te.active_validation(active['settings'])['test_suites']
            replacements = [suite for suite, old in zip(validation['test_suites'], current_suites) if suite != old]
            if issue := project_setup._ensure_adapters(board.project_root, replacements):
                raise _error(issue)
        problems = (te.capability_problems(board.project_root, settings, probe) + te.definition_problems(proposed)
                    + te.dependency_problems(board, proposed) + te.graph_problems(graph, settings, active))
        if problems:
            raise _error('; '.join(problems))
        note = ('Approved saved scope and restored the same workflow' if saved_scope else
                'Approved current project validation profile for this workflow' if use_project else
                'Approved baseline-confirmed test exceptions for this workflow only')
        if combined:
            from . import task_budget
            hold = te.held_decision(board, task_id, active)
            if not te.resolves_decision(ticket, te.decision_binding(active['workflow_id'], hold), auth):
                raise _error('Approval does not bind the proposed scope to the stopped decision')
            grant = dict(id='budget-' + approval_request_id, kind='budget_extension', workflow_id=active['workflow_id'],
                authorization_ref=approval_request_id, base_allowance=terms['base_budget'],
                additional_allowance=terms['additional_budget'], allowance=budget, execution_sha=digest,
                approval_request_id=approval_request_id, stop=terms['stop'], placement={}, budget_stop=False,
                recovery_stop_sha=terms['stop_sha'], state='applied', at=now, by=actor)
            active['budget_grant'] = task_budget.applied_grant(active, grant, now)
            ledger.setdefault('budget_grants', []).append(copy.deepcopy(active['budget_grant']))
            ledger.setdefault('transitions', {})[grant['id']] = grant
            te._record_resolution(active, active, hold, auth, now)
            if terms.get('retry_after_run'):
                active['recovery_resume'] = {'run_id': hold['run_id'], 'retry_after_run': terms['retry_after_run'],
                                             'approval_request_id': approval_request_id}
            note = 'Approved amended scope and provider allowance'
        if saved_scope:
            hold = te.held_decision(board, task_id, active)
            if not te.resolves_decision(ticket, te.decision_binding(active['workflow_id'], hold), auth):
                raise _error('The approval does not resolve the saved scope decision')
            retired = ledger['history'].pop()
            ledger.pop('continuation_workflow', None)
            te._record_resolution(active, active, hold, auth, now)
            active['restored_scope_save'] = {'operation_id': terms['definition_operation'],
                'outcome': active.pop('outcome'), 'ended_at': active.pop('ended_at'), 'reason': retired['reason'],
                'archived_sha': terms['archived_sha']}
            if terms.get('retry_after_run'):
                active['restored_scope_save']['retry_after_run'] = terms['retry_after_run']
            if budget and active.get('budget_grant', {}).get('allowance') == budget:
                active['budget_grant'].update(execution_sha=digest, approval_request_id=approval_request_id)
            ledger['active'] = active
        active['recovery'] = te._recovery_event(active, 'decision_resolution' if saved_scope or combined else 'environment_resolution', note, now,
            decision_sha=terms['decision_sha'], resolution_kind=KIND, approval_request_id=approval_request_id,
            original_approval=terms['original_approval'], evidence=terms.get('evidence', {}),
            profile_sha=terms.get('profile_sha'))
        active.pop('interruption', None)
        if not saved_scope and not combined:
            active.pop('evidence_plan', None)
        active.update(settings=settings, execution_sha=digest, state='dispatch_pending', owner=None, dispatch=None,
                      reason=None, updated_at=now, request_id=intent['request_id'],
                      authorization={'state': auth[0], 'approval_request_id': auth[1], 'basis': auth[2]})
        if combined:
            if te.effective_budget(active) != terms['total_budget']:
                raise _error('Effective provider budget does not match the approved total')
        elif not saved_scope:
            proposed['board'], entry = te._kickoff_entry(metadata, metadata['revision'] + 1, actor, now,
                outcome=KIND, workflow_id=active['workflow_id'], request_id=intent['request_id'],
                approval_request_id=approval_request_id)
            proposed['board'].update(gate=None, next_action='Run the approved checks and independent review.')
            proposed.get('lifecycle', {}).pop('workflow_hold', None)
            proposed['history'] = board._audit(task_id, ticket) + [entry]
        ledger['pending_intent'] = None
        ledger['consumed'].append(approval_request_id)
        outcome.update(outcome='dispatched', dispatch=True, message=note + '; resuming ' + (terms.get('next_node') or 'independent review'))
        fingerprint = ledger['requests'][intent['request_id']]['fingerprint']
        te._commit_start(board, task_id, ledger, ls, ticket, proposed, intent['request_id'], fingerprint, outcome, now)
        return outcome
    finally:
        worker.close()


def offer_saved_scope(board, config, task_id, *, actor, now, live=(), expected_queue_revision=None):
    from . import task_queue

    queue = task_queue.QueueStore(board.workflow)
    with queue.locked():
        doc = queue.load()
        if expected_queue_revision is not None:
            task_queue._check_revision(doc, expected_queue_revision)
        ledger = te.Ledger(board.workflow, task_id).load()
        if not saved_scope_candidate(ledger):
            return None
        ticket = board.read_ticket(task_id)
        intent = ledger.get('pending_intent') or {}
        if intent.get('validation_amendment') == 'saved_scope':
            pending = next((r for r in ticket.get('approval_requests') or []
                            if r.get('id') == intent.get('approval_request_id')), None)
            if pending and pending.get('state') in ('pending', 'approved'):
                return {'approval_request': pending, 'dispatch': False,
                        'message': 'The saved scope recovery decision is already recorded'}
        if any(r.get('state') in ('deferred', 'changes_requested')
               and (r.get('execution_offer', {}).get('validation_amendment') or {}).get('definition_operation')
               == ledger['definition_operation']['id'] for r in ticket.get('approval_requests') or []):
            raise _error('The saved scope recovery was declined; the workflow remains held')
        revision = ticket['board']['revision']
        return request(board, config, task_id, request_id=f"scope-recovery-{ledger['definition_operation']['id']}-{revision}",
                       expected_revision=revision, actor=actor, now=now, live=live, use_saved_scope=True)

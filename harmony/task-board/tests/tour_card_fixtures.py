"""Pure fixture construction: no Board writes or lifecycle operations."""
import copy
from datetime import datetime, timedelta, timezone
import json
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT/'harmony/task-board'), str(ROOT/'harmony/direct-workflow')]
import store
import task_graph
import direct_run_recorder as rec
import run_observability as obs
STAMP = '2026-10-01T12:00:00Z'

def stamp(seconds):
    return (datetime(2026, 10, 1, 12, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat().replace('+00:00', 'Z')


def graph_for(task_id, stage, review_passed=False):
    if stage == 'Next':
        return None
    graph = task_graph.new_graph(str(task_id), correction_ceiling=1, investigators=0, release=False)
    graph.update(created_at=STAMP, updated_at=STAMP, revision={'In Progress': 2, 'Blocked': 5, 'Done': 9}[stage])
    for index, n in enumerate(graph['nodes']):
        if stage == 'In Progress' and n['type'] == 'implement':
            n.update(state='running', started_at=STAMP)
        elif stage in ('Blocked', 'Done') and (stage == 'Done' or n['id'] in ('implement', 'review-1')):
            n.update(state='completed', started_at=stamp(index*45), completed_at=stamp((index+1)*45),
                     run_ids=[f'sample-{task_id}-{n["id"]}'], evidence_refs=[f'sample/evidence/{task_id}-{n["id"]}.md'])
            if n['type'] == 'review':
                n['outcome'] = 'fail' if n['id'] == 'review-1' and not review_passed else 'pass'
    graph['updated_at'] = stamp(180 if stage == 'Done' else 90 if stage == 'Blocked' else 18)
    task_graph.validate(graph, str(task_id))
    return graph


def metrics_for(task_id, stage, graph):
    records = []
    completed = [n for n in (graph or {}).get('nodes', []) if n['state'] == 'completed']
    if not completed and stage == 'Done':
        completed = [{'id': 'writer', 'role': 'writer', 'run_ids': [f'sample-{task_id}-writer'], 'outcome': None, 'started_at': STAMP, 'completed_at': stamp(45)}]
    for n in completed:
        reviewer = n['role'] == 'reviewer'
        if reviewer:
            events = [{'type': 'item.completed', 'item': {'type': 'agent_message',
                       'text': 'PASS' if n['outcome'] == 'pass' else 'FAIL: F-01 inconsistent dates'}},
                      {'type': 'turn.completed', 'usage': {'input_tokens': 1200, 'cached_input_tokens': 1000, 'output_tokens': 180}}]
        else:
            events = [{'type': 'result', 'subtype': 'success', 'is_error': False,
                      'session_id': n['run_ids'][0], 'usage': {'input_tokens': 20,
                      'cache_creation_input_tokens': 100, 'cache_read_input_tokens': 1000, 'output_tokens': 180}}]
        records.append(rec.build_record(task_id=str(task_id), run_id=n['run_ids'][0],
            role=n['role'], model_requested='fixture-model', events=events, exit_code=0,
            wall_duration_ms=45000, started_at=n['started_at'], ended_at=n['completed_at'], argv=['codex', 'exec', '--json', '-'] if reviewer else None,
            stream_path=None, api_key_env_present=False, provider='codex' if reviewer else 'claude'))
    activity = obs.freshness.run_activity({'last_event_at': stamp(17)}, STAMP, obs.freshness.timestamp(stamp(18)))
    live = [{'task_id': str(task_id), 'run_id': f'sample-{task_id}-active', 'state': 'running',
             'active': {'confirmed': True, 'basis': 'isolated recorder fixture'},
             'role': 'writer', 'role_label': 'Implementer', 'elapsed_ms': 18000,
             'activity': activity}] if stage == 'In Progress' else []
    summary = obs.summarize_task(records, str(task_id))
    return records, live, obs.card_metrics(summary, live if stage != 'Done' else None)


def fixture(task_id=9101, stage='Next', title='Add CSV export', closure=None, next_action=None):
    status = {'Next': 'READY', 'In Progress': 'IMPLEMENTING', 'Blocked': 'BLOCKED', 'Done': 'DONE'}[stage]
    # 9105 waits on a human commit decision after a passing review (a genuinely supported request).
    commit_sample = stage == 'Blocked' and task_id == 9105
    graph = graph_for(task_id, stage, review_passed=commit_sample) if closure not in ('manual', 'codex') else None
    ticket = {'schema_version': 2, 'id': task_id, 'title': title, 'status': status,
        'scope': {'summary': 'Isolated tour fixture. Export CSV with consistent ISO 8601 dates.'},
        'acceptance_criteria': ['Exported dates use ISO 8601', 'CSV tests and independent review pass'],
        'authorization': {'granted': closure not in ('manual', 'codex')},
        'blocker': None, 'board': {'stage': stage, 'revision': 1, 'verification': 'unknown',
          'owner': 'unknown', 'gate': 'unknown', 'next_action': 'unknown', 'links': [], 'linked_defects': []},
        'history': [], 'approval_requests': []}
    board = ticket['board']
    if stage == 'Next':
        board['next_action'] = 'Implement export_csv() with the assessed column and ISO 8601 date requirements.'
    elif stage == 'In Progress':
        board['next_action'] = 'Implement export_csv() and add ISO 8601 date tests.'
    elif stage == 'Blocked':
        ticket['blocker'] = {'reason': 'Independent review found inconsistent date formatting (F-01).',
          'required_resolution': 'Normalize exported dates to ISO 8601 and rerun tests.',
          'human_action': 'Address finding F-01 and request a fresh review.'}
        ticket['review'] = {'status': 'fail', 'evidence': f'sample/evidence/{task_id}-review-1.md'}
        board['next_action'] = 'Address finding F-01 and request a fresh review.'
        board['gate'] = ticket['blocker']['reason'] + ' Resolution: ' + ticket['blocker']['required_resolution']
        board['linked_defects'] = [{'id': task_id - 8600, 'state': 'open', 'title': 'F-01: Inconsistent CSV date formatting',
                                    'note': 'Normalize dates; rerun tests and independent review.'}]
        board['links'] = [{'label': 'Review evidence', 'target': f'sample/evidence/{task_id}-review-1.md', 'external': False}]
    elif closure in ('manual', 'codex'):
        ticket['lifecycle'] = {'closure': {'kind': closure, 'label': store.MANUAL_CLOSURE if closure == 'manual' else 'Completed by Codex',
             'by': 'human' if closure == 'manual' else 'codex-lifecycle', 'at': stamp(180),
             'previous_status': 'IMPLEMENTING', 'note': 'Isolated example: administrative closure.' if closure == 'manual' else 'Isolated example: reported implementation and checks complete.'}}
    else:
        ticket.update(testing_required=True, gates={'tests': {'status': 'passed'}}, review={'status': 'pass'})
        cycle = store.finished_cycle(graph)
        ticket['lifecycle'] = {'closure': {'kind': 'automatic', 'cycle': cycle,
            'label': 'Isolated graph-completion fixture', 'at': stamp(180)}, 'auto_done_cycle': cycle}
        board['verification'] = 'verified'
        board['links'] = [{'label': 'Passing review', 'target': f'sample/evidence/{task_id}-review-2.md', 'external': False}]
        board['linked_defects'] = [{'id': task_id - 8600, 'state': 'closed', 'title': 'F-01: CSV dates normalized to ISO 8601', 'note': 'Fresh review passed.'}]
    if next_action is not None:
        board['next_action'] = next_action
    board['linked_defects'] = [store._clean_defect(d) for d in board['linked_defects']]
    approvals = []
    if commit_sample:
        # A pending commit request that the real approval rules accept (authorized, implementation completed,
        # last review passed). Retired task_close is never presented as a current action.
        ticket['blocker'] = {'reason': 'Human approval is needed before committing the reviewed CSV export.',
                             'required_resolution': 'Approve the pending commit request, or request changes, in Inspect.'}
        ticket['review'] = {'status': 'pass', 'evidence': f'sample/evidence/{task_id}-review-1.md'}
        board.update(next_action='Decide the pending commit request in Inspect.',
                     gate='Human approval pending: commit the reviewed CSV export.', linked_defects=[],
                     links=[{'label': 'Passing review', 'target': f'sample/evidence/{task_id}-review-1.md', 'external': False}])
        binding = store.current_binding(ticket, board['revision'], graph)
        request = {'id': f'sample-commit-{task_id}', 'task_id': task_id, 'action': 'commit',
            'gate_id': store.default_gate('commit'), 'scope': store.ACTION_SCOPES['commit'], 'binding': binding,
            'binding_token': store.binding_token(binding), 'summary': 'Commit the reviewed CSV export',
            'evidence': [f'sample/evidence/{task_id}-review-1.md'], 'content_ref': None,
            'resolves_blocker': None, 'requested_at': STAMP, 'requested_by': 'fixture', 'via': 'fixture',
            'state': 'pending', 'decision': None, 'execution': None}
        ticket['approval_requests'] = [request]
        approvals = [store._request_view(request, True)]
    ticket['history'] = [{'action': 'sample_snapshot', 'stage': stage, 'status': status, 'at': STAMP}]
    records, live, metrics = metrics_for(task_id, stage, graph)
    normal = store._normalise_board(board, ticket)
    check = store.completion_check(ticket, graph)
    completion = store.completion_view(ticket, check)
    card = {'id': task_id, 'display': f'Task #{task_id}', 'title': title, 'ticket_title': title,
            'status': status, 'details': ticket['scope']['summary'], 'board': normal,
            'meta': store.card_meta(ticket, normal, graph, approvals, None),
            'completion': completion, 'auto_done': check, 'approvals': approvals, 'observability': metrics}
    evidence = {ref: 'Illustrative fixture evidence; never a workspace execution.'
                for n in (graph or {}).get('nodes', []) for ref in n['evidence_refs']}
    return {'ticket': ticket, 'graph': graph, 'approvals': approvals, 'run_records': records, 'live': live,
            'evidence': evidence, 'card': card}


def build():
    frames = [fixture(stage=s) for s in ('Next', 'In Progress', 'Blocked', 'Done')]
    extras = [fixture(9102, 'Next', 'Plan CSV column selection', next_action='Implement the agreed CSV column order and add acceptance tests.'),
              fixture(9103, 'In Progress', 'Implement CSV column mapping', next_action='Implement selected-column mapping in export_csv(); test header order.'),
              fixture(9104, 'Blocked', 'Add CSV export to reports'),
              fixture(9105, 'Blocked', 'Commit reviewed CSV export'),
              fixture(9106, 'Done', 'Normalize CSV download dates'),
              fixture(9107, 'Done', 'Add export tests', closure='codex'),
              fixture(9108, 'Done', 'Close obsolete prototype', closure='manual')]
    return {'schema_version': 1, 'sample_only': True, 'representative_id': 9101,
            'frames': frames, 'extras': extras}

if __name__ == '__main__':
    Path(sys.argv[1]).write_text(json.dumps(build(), indent=2)+'\n')

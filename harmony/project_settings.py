"""Remembered repository opt-in and independent managed execution controls.

All writes share the execution queue lock, including phase admission. Discovery
stores paths and last-seen provider timestamps only. It never creates a task.
"""
from __future__ import annotations

import json
from pathlib import Path

MODES = ('off', 'track', 'managed')


def load(board) -> dict:
    from harmony.task_execution import store
    try:
        doc = json.loads((board.workflow / 'projects.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'version': 1, 'revision': 0, 'projects': {}}
    except (OSError, ValueError) as exc:
        raise store.StoreError(f'Repository settings cannot be read. {exc}', code=409) from None
    if not isinstance(doc, dict) or doc.get('version') != 1 or type(doc.get('revision')) is not int or not isinstance(doc.get('projects'), dict):
        raise store.StoreError('Repository settings have an unsupported format', code=409)
    for path, row in doc['projects'].items():
        if not Path(path).is_absolute() or not isinstance(row, dict) or row.get('mode') not in MODES or type(row.get('paused')) is not bool:
            raise store.StoreError('Repository settings contain an invalid project', code=409)
        if not isinstance(row.get('providers', {}), dict) or not all(isinstance(at, str) for at in row.get('providers', {}).values()):
            raise store.StoreError('Repository settings contain invalid provider activity', code=409)
    return doc


def _save(board, doc):
    from harmony.task_execution import store
    store._replace_atomically(board.workflow / 'projects.json', doc)


def initialize(board, paths) -> None:
    """Migrate already-known repositories once. Later discoveries require opt-in."""
    from harmony import task_queue
    with task_queue.QueueStore(board.workflow).locked():
        if (board.workflow / 'projects.json').exists():
            return
        doc = load(board)
        existing_work = bool(board.ticket_ids())
        for path in {str(Path(p).resolve()) for p in paths} | {str(board.board_root.resolve())}:
            mode = ('managed' if path == str(board.board_root.resolve()) else 'track') if existing_work else 'off'
            doc['projects'][path] = {'mode': mode, 'paused': False, 'providers': {}, 'chosen': existing_work}
        doc['revision'] = 1
        _save(board, doc)


def repository_controls(board) -> bool:
    return load(board).get('controls') == 'repository'


def migrate_global_controls(board) -> None:
    """Transfer a legacy global hold into repo pauses before retiring the global fields.

    Write repo pauses first, so an interrupted migration cannot enable work.
    Existing managed choices remain paused until the user resumes those repos.
    """
    from harmony import task_execution as te, task_queue
    qstore = task_queue.QueueStore(board.workflow)
    with qstore.locked():
        queue = qstore.load()
        doc = load(board)
        legacy_hold = bool(queue.get('orchestration_stop') or queue.get('operator_pause'))
        if doc.get('controls') != 'repository':
            if legacy_hold:
                ledger_ids = [int(path.stem) for path in (board.workflow / 'executions').glob('*.json') if path.stem.isdigit()]
                if any(not te._worker_gone(board.workflow, task_id) for task_id in ledger_ids):
                    raise te.store.StoreError('Wait for managed workers to finish before upgrading repository controls', code=409)
                for row in doc['projects'].values():
                    if row['mode'] == 'managed':
                        row['paused'] = True
                for task_id in ledger_ids:
                    ledger_store = te.Ledger(board.workflow, task_id)
                    if not ledger_store.path.exists():
                        continue
                    with ledger_store.locked():
                        ledger = ledger_store.load()
                        active = ledger.get('active') or {}
                        reason = (active.get('interruption') or {}).get('reason') or active.get('reason') or ''
                        if (active.get('state') == 'stopped' and reason.startswith('Orchestration stopped by the operator')
                                and all(attempt.get('state') in te.SETTLED_ATTEMPTS for attempt in active.get('attempts') or [])):
                            active['project_pause'] = True
                            active.pop('interruption', None)
                            ledger_store.write(ledger)
            doc['controls'] = 'repository'
            doc['revision'] += 1
            _save(board, doc)
        if 'orchestration_stop' in queue or 'operator_pause' in queue:
            queue.pop('orchestration_stop', None)
            queue.pop('operator_pause', None)
            qstore.write(queue)


def preference(board, path: Path) -> dict:
    doc = load(board)
    # CLI installations with no registry keep their pre-existing execution behavior.
    default = 'managed' if doc['revision'] == 0 else 'off'
    return doc['projects'].get(str(path.resolve()), {'mode': default, 'paused': False, 'providers': {}})


def include_paths(board, paths) -> None:
    """Make repositories known from task cards available for opt-in too."""
    from harmony import task_queue
    with task_queue.QueueStore(board.workflow).locked():
        doc = load(board)
        missing = {str(Path(path).resolve()) for path in paths} - doc['projects'].keys()
        for path in missing:
            doc['projects'][path] = {'mode': 'off', 'paused': False, 'providers': {}, 'chosen': False}
        if missing:
            _save(board, doc)


def discover(board, path: Path, provider: str, now: str) -> dict:
    from harmony import task_queue
    from harmony.task_execution import store
    if provider not in ('codex', 'claude', 'terminal') or not path.is_absolute():
        raise store.StoreError('Discovery requires a repository path and a supported provider')
    with task_queue.QueueStore(board.workflow).locked():
        doc = load(board)
        key = str(path.resolve())
        row = doc['projects'].setdefault(key, {'mode': 'off', 'paused': False, 'providers': {}, 'chosen': False})
        if provider == 'terminal' and (row.get('hidden') or row['mode'] == 'off'):
            row.update(hidden=False, chosen=False)
            doc['revision'] += 1
        row.setdefault('providers', {})[provider] = now
        _save(board, doc)
        return dict(row)


def update(board, path: str, *, mode: str, paused: bool, expected_revision: int,
           setup_answer=None, setup_retry: bool = False) -> dict:
    from harmony import task_queue
    from harmony.task_execution import store
    with task_queue.QueueStore(board.workflow).locked():
        doc = load(board)
        if type(expected_revision) is not int or doc['revision'] != expected_revision:
            raise store.StoreError('Repository settings changed. Reload Settings and try again', code=409)
        if not isinstance(path, str) or path not in doc['projects'] or mode not in MODES or type(paused) is not bool:
            raise store.StoreError('Choose a detected repository, mode and pause state')
        row = doc['projects'][path]
        if row.get('hidden'):
            raise store.StoreError('Restore the removed repository before choosing a mode', code=409)
        same_controls = row['mode'] == mode and row['paused'] == paused
        if type(setup_retry) is not bool or (setup_retry and (mode != 'managed' or not same_controls)):
            raise store.StoreError('Retry setup with the current Managed mode and pause state', code=409)
        setup_only = same_controls and (setup_retry or setup_answer is not None)
        dispatch_resumed = mode == 'managed' and not paused and not same_controls
        if mode == 'managed' and (row['mode'] != mode or row['paused'] == paused or setup_answer is not None):
            from harmony import project_setup
            try:
                row['setup'] = project_setup.prepare(Path(path), answer=setup_answer)
            except (OSError, ValueError) as exc:
                row['setup'] = {'state': 'error', 'message': str(exc)}
        elif setup_answer is not None:
            raise store.StoreError('Test choices apply only to Managed mode')
        # Choosing checks while paused preserves the stop snapshot. An explicit
        # repeat Pause still revokes an operation scoped to the previous snapshot.
        if (paused or mode != 'managed') and not setup_only:
            row["stop_generation"] = row.get("stop_generation", 0) + 1
        row.update(mode=mode, paused=paused if mode == 'managed' else False, chosen=True)
        doc['revision'] += 1
        _save(board, doc)
        return {**doc, 'dispatch_resumed': dispatch_resumed}


def set_removed(board, path: str, *, removed: bool, expected_revision: int) -> None:
    from harmony import task_queue
    from harmony.task_execution import store
    with task_queue.QueueStore(board.workflow).locked():
        doc = load(board)
        if type(expected_revision) is not int or doc['revision'] != expected_revision:
            raise store.StoreError('Repository settings changed. Reload Settings and try again', code=409)
        if path not in doc['projects']:
            raise store.StoreError('Choose a known repository')
        doc['projects'][path].update(hidden=removed, mode='off', paused=False, chosen=removed)
        doc['revision'] += 1
        _save(board, doc)


def managed_problem(board, task_id: int) -> str | None:
    from harmony import task_projects
    root = task_projects.repository(board, task_id)
    if root is None:
        return 'Assign an unambiguous project in Inspect before Start'
    row = preference(board, root)
    if row['mode'] != 'managed':
        return f'{root.name} is in {"Off" if row["mode"] == "off" else "Track only"} mode. Choose Managed in Settings to run approved tasks'
    if row['paused']:
        return f'Managed workflows for {root.name} are paused. Resume this repository in Settings'
    return None


def view(board) -> dict:
    from harmony import task_execution as te
    from harmony import task_queue
    doc = load(board)
    projects, removed = [], []
    for path, row in sorted(doc['projects'].items()):
        if row.get('hidden'):
            removed.append({'path': path, 'name': Path(path).name})
            continue
        config = te.load_config(Path(path))
        setup = row.get('setup')
        validation = config.get('validation') or {}
        generated = any(s.get('project_check') for s in validation.get('test_suites', []))
        if (setup and (validation or setup.get('state') == 'ready')) or (row['mode'] == 'managed' and generated):
            from harmony import project_setup
            setup = project_setup.inspect(Path(path))
        projects.append({'path': path, 'name': Path(path).name, **row,
                         **({'setup': setup} if setup else {}),
                         'execution_configured': config.get('enabled') is True and bool(config.get('validation')),
                         'configuration_problem': config.get('problem')})
    return {'revision': doc['revision'], 'projects': projects, 'removed': removed,
            'provider_problem': task_queue.managed_provider_problem(task_queue.QueueStore(board.workflow).load())}

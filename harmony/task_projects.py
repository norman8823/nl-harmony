"""Project membership and execution context for a board shared by repositories."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

_PROJECT_ORIGIN = re.compile(
    r"""\borigin(?:ating)?(?:\s+(?:project|session))?\s*:?\s*("/[^"]+"|'/[^']+'|`/[^`]+`|/[^\s"'\x60;]+|[\w-]+)""",
    re.IGNORECASE,
)
_PROJECT_SCOPE = re.compile(r"^(?:In ([\w-]+),|([\w-]+) only\b)", re.IGNORECASE)


def project_references(details: object) -> list[str]:
    if not isinstance(details, str):
        return []
    refs = [ref.strip("\"'`") for ref in _PROJECT_ORIGIN.findall(details)]
    scope = _PROJECT_SCOPE.match(details)
    return [scope[1] or scope[2]] if not refs and scope else refs


def card_projects(cards: list[dict], board_project: Path, runs_dir: Path | None, record_reader,
                  *, known_paths=(), snapshot=None) -> dict:
    """Derive membership from saved origin links without migrating or rewriting tickets."""
    from harmony.task_execution import run_observability

    by_run = {}
    if runs_dir is not None and run_observability is not None:
        records = snapshot if snapshot is not None else run_observability.record_snapshot(runs_dir, record_reader=record_reader)
        for _, record in records:
            repo = record.get("repository")
            root = record.get("origin_project") or (repo.get("repository") if isinstance(repo, dict) else None)
            if isinstance(root, str) and Path(root).is_absolute():
                by_run.setdefault(str(record.get("task_id")), set()).add(os.path.normpath(root))

    origins = {card["id"]: project_references(card.get("details")) for card in cards}
    paths = {str(board_project.resolve()), *known_paths}
    paths.update(assignment for card in cards
                 if isinstance(assignment := (card.get("board") or {}).get("project_assignment"), str)
                 and Path(assignment).is_absolute())
    paths.update(path for roots in by_run.values() for path in roots)
    for refs in origins.values():
        paths.update(os.path.normpath(ref.rstrip(".,)")) for ref in refs if ref.startswith("/"))
    names = {}
    for path in paths:
        names.setdefault(Path(path).name.casefold(), set()).add(path)

    projects = {}
    for card in cards:
        task_id = card["id"]
        assignment = (card.get("board") or {}).get("project_assignment")
        if isinstance(assignment, str) and Path(assignment).is_absolute():
            projects[task_id] = assignment
            continue
        candidates = set()
        for ref in origins[task_id]:
            if ref.startswith("/"):
                candidates.add(os.path.normpath(ref.rstrip(".,)")))
            else:
                candidates.update(names.get(ref.casefold(), ()))
        candidates = candidates or by_run.get(str(task_id), set())
        if not candidates and card.get("origin_project"):
            candidates = {card["origin_project"]}
        projects[task_id] = next(iter(candidates)) if len(candidates) == 1 else None
    return projects



def _scope_summary(ticket: dict):
    """Legacy malformed scope is display metadata, not a reason to crash board edits."""
    scope = ticket.get("scope")
    return scope.get("summary") if isinstance(scope, dict) else None


def assignments(board) -> dict:
    cards = []
    for task_id in board.ticket_ids():
        ticket = board.read_ticket(task_id)
        cards.append({"id": task_id, "details": _scope_summary(ticket),
                      "origin_project": (ticket.get("lifecycle") or {}).get("origin_project"),
                      "board": ticket.get("board") or {}})
    return card_projects(cards, board.board_root, board.runs_dir,
                         lambda path: json.loads(path.read_text(encoding="utf-8")))


def repository(board, task_id: int, *, assignment_reader=None) -> Path | None:
    ticket = board.read_ticket(task_id)
    assigned = (ticket.get("board") or {}).get("project_assignment")
    if assigned:
        return Path(assigned).resolve()
    # Older single-project tickets without origin metadata keep their existing target.
    references = project_references(_scope_summary(ticket))
    absolute = {os.path.normpath(ref.rstrip(".,)")) for ref in references if ref.startswith("/")}
    if absolute and len(absolute) == len(set(references)):
        return Path(next(iter(absolute))).resolve() if len(absolute) == 1 else None
    if not references and not board.runs_dir and not (ticket.get("lifecycle") or {}).get("origin_project"):
        return board.board_root.resolve()
    found = (assignment_reader() if assignment_reader is not None else assignments(board)).get(task_id)
    if found:
        return Path(found).resolve()
    if references:
        return None
    return board.board_root.resolve()


def context(board, config: dict, task_id: int):
    """Keep the canonical store and queue, selecting this task's repo and its execution configuration.

    An unresolved assignment disables execution. External repositories use their own configuration,
    never the control repository's tests, permissions or delivery commands.
    """
    from harmony import task_execution as te
    from harmony import task_queue

    if config is None:
        config = te.load_config(board.board_root)
    def selected(config):
        disabled = task_queue.QueueStore(board.workflow).load().get('disabled_providers', [])
        return {**config, '_selected_providers': [p for p in ('claude', 'codex') if p not in disabled],
                '_execution_root': str(root)}
    root = repository(board, int(task_id))
    if root is None:
        return board, {**config, "enabled": False, "problem": "Assign an unambiguous project in Inspect before Start"}
    if root == board.board_root.resolve():
        if board.project_root.resolve() != root:
            board = type(board)(board.workflow, root, runs_dir=board.runs_dir, board_root=board.board_root)
            config = te.load_config(root)
        return board, selected(config)
    if board.project_root.resolve() != root:
        board = type(board)(board.workflow, root, runs_dir=board.runs_dir, board_root=board.board_root)
    config = te.load_config(root)
    config = {**config, "project_root": str(root)}
    if not config.get("enabled"):
        config["problem"] = f"Execution in {root} needs configuration. " + str(config.get("problem") or "Check harmony.json")
    if not root.is_dir() or not (root / ".git").exists():
        config.update(enabled=False, problem=f"Assigned repository is unavailable or is not a Git checkout: {root}")
    return board, selected(config)

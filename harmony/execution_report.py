"""Read-only, deterministic Inspect reports from tickets and captured run events.

Only public agent messages and execution/tool results are extracted. Reasoning,
provider init payloads and arbitrary evidence paths on tickets are not exposed.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

MAX_STREAM_BYTES = 8 * 1024 * 1024
MAX_TEXT = 16000


def _time(value):
    from datetime import datetime
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def _time_key(value):
    from datetime import datetime, timezone
    return _time(value) or datetime.min.replace(tzinfo=timezone.utc)


def _owned_recorder_path(root, path, task_id, run_id=None, *, owned_ids=(), owned_paths=()):
    if root is None or not isinstance(path, (str, Path)):
        return False
    path, root = Path(path), Path(root).resolve()
    try:
        resolved = path.resolve()
        return (not path.is_symlink() and resolved.is_relative_to(root)
                and (resolved in owned_paths or resolved.name.startswith(task_id + "-")
                     or any(resolved.name.startswith(rid + ".") for rid in owned_ids))
                and (run_id is None or resolved.name.startswith(run_id + ".")))
    except (OSError, ValueError, RuntimeError):
        return False


def _recorder_ownership(records, skipped, root, task_id):
    ids, paths = set(), set()
    skipped_records = [dict(r, _path=row["path"]) for row in skipped if (r := read_object(Path(row["path"])))]
    for record in records + skipped_records:
        rid = record.get("run_id")
        source = record.get("_path")
        if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", rid):
            continue
        owner = record.get("task_id")
        if str(owner) != task_id and not (owner is None and rid.startswith(task_id + "-")):
            continue
        if source:
            path = Path(source)
            if not path.is_symlink() and path.resolve().is_relative_to(Path(root).resolve()):
                ids.add(rid); paths.add(path.resolve())
    return ids, paths


def text(value, limit=MAX_TEXT):
    if not isinstance(value, str):
        return ""
    return value if len(value) <= limit else value[:limit] + "\n[Excerpt truncated]"


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def test_result(output, *, failed=False):
    """Recognize actual runner summaries, never an agent's prose about tests."""
    matches = list(re.finditer(r"(?m)^Ran (\d+) tests? in [^\n]+\n\s*\n(OK(?: \([^\n]*\))?|FAILED \([^\n]*\))\s*$", output))
    if matches:
        match = matches[-1]
        return {"runner": "unittest", "tests": int(match[1]) if len(matches) == 1 else None,
                "result": "pass" if all(m[2].startswith("OK") for m in matches) and not failed else "fail",
                "summary": "; ".join(f"{m[1]} test{'s' if m[1] != '1' else ''} · {m[2]}" for m in matches)}
    # pytest summary can follow other commands in the same captured shell invocation.
    matches = re.findall(r"(?m)^=+ ([^\n]*\b(?:passed|failed|error|errors)\b[^\n]* in [^\n]+) =+\s*$", output)
    if matches:
        summary = matches[-1]
        return {"runner": "pytest", "tests": None,
                "result": "fail" if failed or any(re.search(r"\b(?:failed|errors?)\b", part) for part in matches) else "pass",
                "summary": "; ".join(matches)}
    return None


def extract_run(record, *, health=None):
    from harmony.observability_freshness import note_failure
    run = {key: record.get(key) for key in ("run_id", "role", "provider", "started_at", "ended_at")}
    run.update(model=record.get("model") or {}, outcome=record.get("outcome") or {},
               actions=[], messages=[], checks=[], issues=[], evidence=[], gaps=[])
    source = record.get("_path")
    if source:
        run["evidence"].append({"path": source, "label": "Run record"})
    stream = record.get("stream_path")
    if not isinstance(stream, str) or not Path(stream).is_absolute():
        run["gaps"].append("Captured stream path is missing or not absolute; execution detail is unavailable.")
        return run
    path = Path(stream)
    tools = {}
    malformed = 0
    try:
        # Never follow paths named in output. Read only this run's explicitly recorded stream.
        if path.stat().st_size > MAX_STREAM_BYTES:
            run["gaps"].append("Stream exceeds the 8 MiB reporting limit; execution detail was not extracted.")
            return run
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                try:
                    event = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(event, dict):
                    malformed += 1
                    continue
                ref = {"path": stream, "line": number}
                if event.get("type") == "item.completed":
                    item = event.get("item") or {}
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                        run["messages"].append({"text": text(item["text"], MAX_STREAM_BYTES), "source": ref})
                    if item.get("type") == "command_execution":
                        action = {"kind": "command", "command": text(item.get("command")),
                                  "output": text(item.get("aggregated_output")), "exit_code": item.get("exit_code"),
                                  "status": item.get("status", "unknown"), "source": ref}
                        _command(run, action, raw_output=item.get("aggregated_output"))
                message = event.get("message")
                blocks = message.get("content") if isinstance(message, dict) else None
                if isinstance(blocks, list):
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        if event.get("type") == "assistant" and block.get("type") == "text":
                            run["messages"].append({"text": text(block.get("text"), MAX_STREAM_BYTES), "source": ref})
                        if event.get("type") == "assistant" and block.get("type") == "tool_use":
                            name, args = block.get("name"), block.get("input")
                            if name not in ("Read", "Edit", "Write", "Bash") or not isinstance(args, dict):
                                continue
                            action = {"kind": name.lower(), "source": ref, "status": "requested"}
                            if name == "Bash":
                                action.update(kind="command", command=text(args.get("command")))
                            else:
                                action["file"] = text(args.get("file_path"))
                            if name == "Edit":
                                action.update(before=text(args.get("old_string")), after=text(args.get("new_string")))
                            # Write payloads may be large; content belongs in the original stream.
                            tools[block.get("id")] = action
                            run["actions"].append(action)
                        if block.get("type") == "tool_result" and event.get("type") == "user":
                            action = tools.get(block.get("tool_use_id"))
                            if action is None:
                                continue
                            content = block.get("content")
                            if isinstance(content, list):
                                content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                            action.update(output=text(content), status="failed" if block.get("is_error") is True else "tool_confirmed",
                                          result_source=ref)
                            if action["kind"] == "command":
                                _command(run, action, append=False, raw_output=content)
                            elif action["status"] == "failed":
                                run["issues"].append({"text": text(content, 1200), "source": ref})
                if event.get("type") == "result":
                    if isinstance(event.get("result"), str):
                        run["messages"].append({"text": text(event["result"], MAX_STREAM_BYTES), "source": ref})
                    for denial in event.get("permission_denials") or []:
                        if isinstance(denial, dict):
                            tool = tools.get(denial.get("tool_use_id"))
                            if tool is not None:
                                tool["status"] = "denied"
                            args = denial.get("tool_input") or {}
                            run["issues"].append({"text": "Permission denied: " + str(denial.get("tool_name", "tool"))
                                                  + " " + text(args.get("file_path")), "source": ref})
                if event.get("type") in ("error", "turn.failed"):
                    error = event.get("error")
                    run["issues"].append({"text": text(error.get("message") if isinstance(error, dict) else error or event.get("message")), "source": ref})
        run["evidence"].append({"path": stream, "label": "Captured execution stream"})
    except (OSError, UnicodeError):
        note_failure(health, "logs")
        run["gaps"].append("Captured execution stream cannot be read; metadata alone does not verify work.")
    if any("[Excerpt truncated]" in str(a.get("output", "")) for a in run["actions"]):
        run["gaps"].append("Long command output is excerpted; consult the captured stream for the full output.")
    if malformed:
        note_failure(health, "logs", malformed)
        run["gaps"].append(f"{malformed} malformed stream lines were skipped.")
    run["narrative"] = run["messages"][-1] if run["messages"] else None
    if not run["narrative"]:
        run["gaps"].append("No public agent output was captured.")
    # Command arguments in recorder metadata are already redacted; allowlisted tool scopes only.
    argv = record.get("argv") or []
    run["permission_rules"] = [arg for arg in argv if isinstance(arg, str) and arg.startswith(("Edit(", "Write("))]
    return run


def _command(run, action, *, append=True, raw_output=None):
    if append:
        run["actions"].append(action)
    failed = action.get("status") == "failed" or action.get("exit_code") not in (None, 0)
    output = raw_output if isinstance(raw_output, str) else action.get("output", "")
    result = test_result(output, failed=failed)
    if result:
        run["checks"].append({**result, "command": action.get("command"), "exit_code": action.get("exit_code"),
                              "basis": "captured command output" if "exit_code" in action else "captured tool result (exit code not recorded)",
                              "source": action.get("result_source", action["source"])})
    if failed:
        run["issues"].append({"text": "Command failed" + (f" (exit {action['exit_code']})" if action.get("exit_code") is not None else "")
                              + ": " + text(action.get("command"), 500), "source": action.get("result_source", action["source"])})


def build_report(workflow, runs_dir, task_id):
    import run_observability
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
        raise ValueError("invalid task id")
    ticket_path = workflow / "tickets" / f"{task_id}.json"
    ticket = read_object(ticket_path) or {}
    health = {}
    records, skipped = run_observability.load_task_records(runs_dir, task_id, health=health) if runs_dir else ([], [])
    owned_ids, owned_paths = _recorder_ownership(records, skipped, runs_dir, task_id) if runs_dir else (set(), set())
    scoped = []
    for record in records:
        record = dict(record)
        rid = record.get("run_id") or ""
        source = record.get("_path")
        record["_path"] = source if _owned_recorder_path(runs_dir, source, task_id, owned_ids=owned_ids, owned_paths=owned_paths) else None
        if rid not in owned_ids or not _owned_recorder_path(runs_dir, record.get("stream_path"), task_id, rid, owned_ids=owned_ids, owned_paths=owned_paths):
            record["stream_path"] = None
        scoped.append(record)
    runs = [extract_run(r, health=health) for r in sorted(scoped, key=lambda r: (_time_key(r.get("started_at")), r.get("run_id") or ""))]
    # Reuse Observability's own provider-aware attribution and duration logic.
    # A run can have several model rows; its exact ID groups that partition once.
    summary = run_observability.summarize_task(records, task_id, skipped=skipped)
    rows = summary["attribution"]["rows"]
    groups = {group["run_id"]: group for group in run_observability.aggregate_attribution(rows, ("run_id",))}
    task_groups = run_observability.aggregate_attribution(rows, ())
    accounting = {
        "runs": {run["run_id"]: {"duration_ms": run["duration_ms"],
                                 "processed_tokens": groups[run["run_id"]]["total"],
                                 "partial_subagent_runs": groups[run["run_id"]]["partial_subagent_runs"]}
                 for run in summary["runs"]},
        "task_processed_tokens": task_groups[0]["total"] if task_groups else None,
        "partial_subagent_runs": summary["tokens"]["partial_subagent_runs"],
        "basis": summary["attribution"]["basis"],
    }
    previous_rules = []
    for run in runs:
        rules = run.get("permission_rules", [])
        if run["role"] == "correction" and rules and previous_rules and rules != previous_rules:
            run["permission_change"] = {"before": previous_rules, "after": rules}
        if rules:
            previous_rules = rules
    checks = [{**check, "run_id": run["run_id"], "role": run["role"]} for run in runs for check in run["checks"]]
    cycles = workflow_projection(workflow, runs_dir, task_id, ticket, runs, accounting)
    model_metrics = list(accounting["runs"].values())
    durations = [m["duration_ms"]["value"] for m in model_metrics if isinstance(m.get("duration_ms", {}).get("value"), (int, float))]
    accounting.update(model_duration_ms=sum(durations) if durations else None,
                      measured_duration_runs=len(durations), model_runs=len(model_metrics))
    starts, ends = [c.get("started_at") for c in cycles], [c.get("ended_at") for c in cycles]
    accounting["wall_ms"] = _elapsed(min(starts, key=_time_key), max(ends, key=_time_key)) if starts and all(_time(t) for t in starts + ends) else None
    accounting["wall_basis"] = "first recorded workflow claim to last recorded workflow end, including validation, waiting and gaps between cycles"
    reviews = [{"run_id": run["run_id"], "workflow_id": run.get("workflow_id"),
                "evidence": run.get("review_evidence"), "verdict": run["outcome"].get("review", {}).get("value"),
                "basis": run["outcome"].get("review", {}).get("source"), "narrative": run.get("narrative")}
               for run in runs if run["role"] == "reviewer" and run.get("phase") != "validation"]
    reviews += [step['graph_review'] for cycle in cycles for step in cycle['steps'] if step.get('graph_review')]
    reviews.sort(key=lambda r: _time_key((r.get('evidence') or {}).get('at') or r.get('at')
                                      or next((run.get('started_at') for run in runs if run['run_id'] == r.get('run_id')), None)))
    changes = [{**action, "run_id": run["run_id"]} for run in runs for action in run["actions"]
               if action["kind"] in ("edit", "write") and action["status"] == "tool_confirmed"]
    checkpoint_path, graph_path = (workflow / directory / f"{task_id}.json" for directory in ("checkpoints", "graphs"))
    checkpoint, graph = read_object(checkpoint_path), read_object(graph_path)
    current = current_state(workflow, runs_dir, task_id, ticket, checks, reviews)
    # Reference availability is metadata, never a captured check or review verdict.
    from harmony import task_execution as te
    import os
    tc, cstore = te.store.Board(workflow, Path(workflow).parent, runs_dir=runs_dir).for_task(int(task_id))._checkpoints()
    handoff = (checkpoint or {}).get("handoff")
    snapshot = (checkpoint or {}).get("ticket")
    metadata_problem = None
    if handoff is not None and not isinstance(handoff, dict) or snapshot is not None and not isinstance(snapshot, dict):
        metadata_problem = "Unreadable checkpoint metadata; raw historical record retained."
    handoff = handoff if isinstance(handoff, dict) else {}
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    reference_values = handoff.get("evidence_refs")
    if reference_values is None:
        reference_values = []
    if not isinstance(reference_values, list) or any(not isinstance(ref, str) for ref in reference_values):
        metadata_problem = "Unreadable checkpoint reference metadata; raw historical record retained."
        reference_values = []
    refs = []
    for ref in reference_values:
        if not isinstance(ref, str) or ref in {r["ref"] for r in refs}:
            continue
        try:
            item = tc.evidence_status(cstore, ref)
            if item["status"] == "present" and not os.access(item["path"], os.R_OK):
                item["status"] = "unreadable"
        except (OSError, ValueError, RuntimeError):
            item = {"ref": ref, "status": "unreadable", "path": None}
        refs.append(item)
        if len(refs) >= 20:  # The checkpoint's existing compact reference limit.
            break
    current["verification"]["references"] = refs
    # Coordinator validation is captured separately from provider tool streams.
    # Preserve its historical cycle attribution, including after a fixture is removed.
    recorded_validation = [{"workflow_id": cycle["workflow_id"], "run_id": step["run_id"],
                            **step["recorded_detail"]}
                           for cycle in cycles for step in cycle["steps"]
                           if step.get("phase") == "validation" and step.get("provider") == "local"
                           and step.get("recorded_detail", {}).get("outcome") in ("passed", "failed")]
    current["verification"]["recorded_validation"] = recorded_validation
    gaps = []
    if not ticket.get("acceptance_criteria"):
        gaps.append("No structured acceptance criteria on the ticket. Any criteria quoted below come from captured agent output.")
    if not graph:
        gaps.append("No readable task graph recorded; workflow gates cannot be reconstructed from run order.")
    if not checkpoint:
        gaps.append("No readable checkpoint recorded.")
    if metadata_problem:
        gaps.append(metadata_problem)
    if not ticket.get("approval_requests"):
        gaps.append("No structured approval requests or decisions on this ticket. Board notes and completion text are claims, not approval grants.")
    if not reviews:
        gaps.append("No reviewer run recorded; CLI success alone does not establish a passing review.")
    if not checks and not recorded_validation:
        gaps.append("No recognized test-runner result in captured command output; captured test verification is unavailable. "
                    "Any checks described in completion prose remain reported only.")
    if skipped:
        gaps.append(f"{len(skipped)} incomplete run records are excluded from completed execution history; see live telemetry and record diagnostics.")
    for run in runs:
        gaps.extend(f"{run['run_id']}: {gap}" for gap in run["gaps"])
    if any(not (r["model"].get("reported") or {}).get("value") for r in runs):
        gaps.append("Some model identities are requested-only; the provider did not report a model identity for those runs.")
    goal = next((match[1].strip() for entry in (ticket.get("scope") or {}).get("in_scope") or []
                 if isinstance(entry, str) and (match := re.search(r'^## Goal\s*\n+([^\n]+)', entry))), None)
    return {"task_id": task_id, "objective": (ticket.get("scope") or {}).get("summary"), "purpose": goal,
            "acceptance_criteria": ticket.get("acceptance_criteria"), "blocker": ticket.get("blocker"),
            "runs": runs, "cycles": cycles, "changes": changes, "checks": checks, "reviews": reviews, "accounting": accounting,
            "current": current, "completion": current["completion"], "verification": current["verification"],
            "gaps": gaps, "skipped_records": skipped, "read_health": health,
            "records": {"ticket": {"path": str(ticket_path), "data": ticket or None},
                        "checkpoint": {"path": str(checkpoint_path), "data": checkpoint,
                                       "metadata_problem": metadata_problem,
                                       "snapshot": {"revision": (checkpoint or {}).get("revision"),
                                                    "at": (checkpoint or {}).get("updated_at"),
                                                    "status": snapshot.get("status")}},
                        "graph": {"path": str(graph_path), "data": graph}},
            "basis": "Historical recorded evidence. Inspect does not run tests or agents and does not independently attest to current file contents."}


def current_state(workflow, runs_dir, task_id, ticket, checks, reviews):
    """Current canonical state beside the historical timeline; never infer proof
    from completion prose or turn an earlier stopped cycle into a live blocker.
    Uses the same graph, completion and evidence rules as the board.
    """
    from harmony import task_execution as te, task_evidence
    board = te.store.Board(workflow, Path(workflow).parent, runs_dir=runs_dir).for_task(int(task_id))
    metadata = te.store._normalise_board(ticket.get("board"), ticket)
    graph, problem = te._load_graph(board, int(task_id))
    completion = te.store.completion_view(ticket, te.store.completion_check(ticket, graph, problem))
    ledger = read_object(Path(workflow) / "executions" / f"{task_id}.json") or {}
    active = ledger.get("active") if isinstance(ledger.get("active"), dict) else None
    history = ledger.get("history") or []
    row = active or (history[-1] if history else {})
    settings = row.get("settings") or {}
    validation = task_evidence.account(row.get("evidence_plan"), ledger.get("validation_evidence"),
        lambda: task_evidence.FINGERPRINT(board.project_root),
        lambda: task_evidence.RUNTIME(board.project_root, settings),
        project_root=board.project_root, settings=settings)
    direct = bool(completion and completion["kind"] == "codex")
    closure = te.store.closure_record(ticket)
    reported = {"basis": "Codex completion summary; reported only", "text": closure.get("note")} if direct else None
    current_runs = {rid for n in (graph or {}).get("nodes", []) for rid in n.get("run_ids", [])}
    graph_key = 'graph:' + str((graph or {}).get('created_at'))
    independent = [r for r in reviews if (r.get("run_id") in current_runs
                   or str(r.get("step_id") or "").startswith(graph_key + ':'))
                   and (r.get("evidence") or {}).get("state") == "recorded"
                   and (r.get("evidence") or {}).get("applicability") != "prior_definition"
                   and r.get("basis") in ("structured workflow review evidence", "recorded independent graph review")]
    verification = {"reported": reported, "captured_checks": len(checks),
                    "worker_access": [{"run_id": a.get("run_id"), "role": a.get("role"), "result": a["worker_readiness_result"]}
                                      for a in row.get("attempts", []) if a.get("worker_readiness_result")],
                    "current_validation": validation,
                    "independent_review": independent[-1] if independent else None,
                    "basis": "Captured command results and bound review records are separate from reported completion prose."}
    done = ticket.get("status") == "DONE"
    node = next((n for n in (graph or {}).get("nodes", []) if n.get("state") == "running"), None)
    if node is None and graph:
        node = te._next_node(graph)
    phase = (node or {}).get("id")
    if (active or {}).get("state") == "awaiting_gate":
        phase = "awaiting_acceptance" if te.store.human_acceptance_required(ticket) else "completion_checks"
    return {"status": ticket.get("status"), "stage": metadata["stage"],
            "phase": "complete" if done else phase,
            "workflow_state": (active or {}).get("state"),
            "blocker": ticket.get("blocker"), "next_action": None if done else metadata.get("next_action"),
            "budget": {"allowance": te.effective_budget(row), "usage": (row.get("recovery") or {}).get("usage")},
            "completion": completion, "verification": verification}


def _elapsed(start, end):
    a, b = _time(start), _time(end)
    return int((b - a).total_seconds() * 1000) if a is not None and b is not None and b >= a else None


def workflow_projection(workflow, runs_dir, task_id, ticket, runs, accounting):
    """Read the existing ledger/graph/evidence relationships; do not reinterpret failure policy."""
    import hashlib
    ledger = read_object(workflow / 'executions' / f'{task_id}.json') or {}
    rows = list(ledger.get('history') or [])
    if isinstance(ledger.get('active'), dict):
        rows.append(ledger['active'])
    owners = {a.get('run_id'): (row, a) for row in rows for a in row.get('attempts') or []}
    cycles = {row['workflow_id']: {'workflow_id': row['workflow_id'], 'started_at': row.get('claimed_at'),
        'ended_at': row.get('ended_at'), 'outcome': row.get('outcome') or row.get('state'), 'steps': []} for row in rows}
    defined_at = (ticket.get('definition_provenance') or {}).get('at')
    graph_paths = [workflow / 'graphs' / f'{task_id}.json'] + list((workflow / 'executions' / task_id).glob('*.graph.json'))
    graphs = [g for p in graph_paths if (g := read_object(p))]
    for run in runs:
        row, attempt = owners.get(run['run_id'], ({}, {}))
        wid = row.get('workflow_id')
        run.update(workflow_id=wid, node=attempt.get('node'), phase=run.get('role'))
        if run['role'] == 'reviewer':
            path = workflow / 'executions' / task_id / (run['run_id'] + '.review.json')
            proof = read_object(path)
            if proof and proof.get('run_id') == run['run_id']:
                node = next((n for g in graphs if g.get('created_at') == row.get('graph_created_at')
                             for n in g.get('nodes', []) if run['run_id'] in (n.get('run_ids') or [])
                             and n.get('id') == attempt.get('node') and n.get('type') == 'review'), None)
                valid = bool(node and node.get('outcome') == (proof.get('code_review') or proof.get('verdict')))
                digest = proof.get('stream_sha256')
                if digest:
                    stream = next((e['path'] for e in run.get('evidence', []) if e['label'] == 'Captured execution stream'), None)
                    try:
                        source = Path(stream).resolve()
                        valid = valid and bool(runs_dir and source.is_relative_to(Path(runs_dir).resolve())
                                     and hashlib.sha256(source.read_bytes()).hexdigest() == digest)
                    except (OSError, TypeError):
                        valid = False
                run['review_evidence'] = {'path': str(path), 'state': 'recorded' if valid else 'unverified',
                    'workflow_id': wid, 'graph_created_at': row.get('graph_created_at'),
                    'at': proof.get('at'),
                    'summary': proof.get('summary'), 'findings': proof.get('findings') or [],
                    'advisories': proof.get('advisories') or [],
                    'validation_pending': proof.get('validation_pending') or attempt.get('validation_pending') or [],
                    'applicability': ('prior_definition' if _time(defined_at) > _time(proof.get('at')) else 'recorded_cycle')
                        if _time(defined_at) is not None and _time(proof.get('at')) is not None else 'scope_time_unverified'}
                if proof.get('source') == 'validation':
                    run['phase'] = 'validation'
                    run['outcome']['review'] = {'value': None, 'source': 'validation, not independent review'}
                elif valid and proof.get('code_review', proof.get('verdict')) in ('pass', 'fail'):
                    run['outcome']['review'] = {'value': (proof.get('code_review') or proof.get('verdict')),
                                              'source': 'structured workflow review evidence'}
                elif not valid:
                    run['outcome']['review'] = {'value': None, 'source': 'retained review evidence does not establish matching cycle, graph verdict and stream'}
        key = wid or 'unassociated'
        cycles.setdefault(key, {'workflow_id': key, 'started_at': run.get('started_at'), 'ended_at': None,
                                'outcome': 'association not recorded', 'steps': []})['steps'].append(run)
    for n, event in enumerate(ledger.get('validation_runs') or []):
        wid = event.get('workflow_id')
        if wid not in cycles:
            continue
        # These are coordinator collections, not provider runs; no model tokens are invented.
        identity = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()[:12]
        cycles[wid]['steps'].append({'run_id': f'{wid}-validation-{identity}', 'phase': 'validation', 'role': 'validator',
            'provider': 'local', 'recorded_at': event.get('at'), 'started_at': None, 'ended_at': event.get('at'),
            'outcome': {'cli': {'value': event.get('outcome', 'recorded')}}, 'actions': [], 'issues': [],
            'messages': [], 'checks': [], 'evidence': [], 'gaps': [], 'recorded_detail': event,
            'step_summary': f"Required validation: {event.get('outcome', 'result not recorded')}",
            'metrics': {'duration_ms': {'value': int(event['elapsed_s'] * 1000) if isinstance(event.get('elapsed_s'), (int, float)) else None,
                                        'basis': 'recorded coordinator collection elapsed time'}, 'processed_tokens': None}})
    for row in rows:
        wid = row['workflow_id']
        served_path = workflow / 'executions' / task_id / f'{wid}.served.json'
        served = read_object(served_path)
        if served and served.get('workflow_id') == wid:
            cycles[wid]['steps'].append({'run_id': wid + '-activation', 'phase': 'activation', 'role': 'other',
                'recorded_at': served.get('at'), 'provider': 'local', 'outcome': {'cli': {'value': served.get('state', 'recorded')}},
                'step_summary': 'Local activation and verification: ' + str(served.get('state', 'not recorded')),
                'recorded_detail': served, 'actions': [], 'issues': [], 'evidence': [{'path': str(served_path), 'label': 'Activation evidence'}]})
        if row.get('ended_at'):
            cycles[wid]['steps'].append({'run_id': wid + '-closeout', 'phase': 'closeout', 'role': 'other',
                'ended_at': row['ended_at'], 'provider': 'local', 'outcome': {'cli': {'value': row.get('outcome', 'recorded')}},
                'step_summary': 'Workflow closeout: ' + str(row.get('outcome', 'not recorded')),
                'recorded_detail': {'reason': row.get('reason'), 'outcome': row.get('outcome'), 'workflow_id': wid},
                'actions': [], 'issues': [], 'evidence': []})
    current_graph = read_object(workflow / 'graphs' / f'{task_id}.json') or {}
    if current_graph:
        import task_graph
        try:
            task_graph.validate(current_graph, task_id)
        except (task_graph.Refused, ValueError, TypeError, KeyError):
            current_graph = {}
    direct_nodes = [n for n in current_graph.get('nodes', []) if n.get('state') == 'completed']
    if direct_nodes and not any(n.get('run_ids') for n in current_graph.get('nodes', [])):
        # Direct agent work can have graph/evidence handoffs without provider
        # records. Report those graph facts, never invent a model run or usage.
        key = 'graph:' + str(current_graph.get('created_at'))
        handoff = {'cycle_id': key, 'workflow_id': None, 'label': 'Recorded graph handoff',
                   'started_at': None, 'ended_at': None, 'recorded_at': None, 'outcome': 'recorded', 'steps': []}
        for node in direct_nodes:
            phase = {'implement': 'writer', 'review': 'reviewer', 'correct': 'correction', 'release': 'closeout'}.get(node['type'], node['type'])
            step = {'run_id': key + ':' + node['id'], 'is_graph_handoff': True, 'phase': phase, 'role': node.get('role'),
                    'provider': 'direct', 'recorded_at': node.get('completed_at'), 'outcome': {'cli': {'value': 'handoff recorded'}},
                    'step_summary': phase.capitalize() + ' handoff recorded', 'recorded_detail': {'graph_node': node},
                    'actions': [], 'issues': [], 'evidence': [{'path': ref, 'label': 'Graph evidence'} for ref in node.get('evidence_refs') or []]}
            if node['type'] == 'review':
                refs = [ref for ref in node.get('evidence_refs') or [] if isinstance(ref, str)]
                for ref in refs:
                    path = (workflow.parent / ref).resolve()
                    if not path.is_relative_to((workflow / 'evidence' / f'task-{task_id}').resolve()):
                        continue
                    proof = read_object(path)
                    if proof and proof.get('source') == 'independent-review' and proof.get('verdict') == node.get('outcome'):
                        at = proof.get('at') or node.get('completed_at')
                        applicability = ('prior_definition' if _time(defined_at) > _time(at) else 'recorded_cycle') if _time(defined_at) and _time(at) else 'scope_time_unverified'
                        evidence = {'path': ref, 'state': 'recorded', 'applicability': applicability, 'at': at}
                        step.update(step_summary=proof.get('summary') or 'Independent review: ' + str(node.get('outcome')),
                                    graph_review={'run_id': None, 'step_id': step['run_id'], 'workflow_id': None,
                                                  'verdict': node.get('outcome'), 'basis': 'recorded independent graph review', 'evidence': evidence})
                        step['recorded_detail']['review_record'] = proof
                        step['outcome']['review'] = {'value': node.get('outcome'), 'source': 'recorded independent graph review'}
                        break
            handoff['steps'].append(step)
        handoff['recorded_at'] = max((s.get('recorded_at') for s in handoff['steps'] if _time(s.get('recorded_at'))), key=_time_key, default=None)
        cycles[key] = handoff
    for cycle in cycles.values():
        cycle['steps'].sort(key=lambda s: (_time_key(s.get('started_at') or s.get('recorded_at') or s.get('ended_at')), s['run_id']))
        ids = {r['run_id'] for r in cycle['steps'] if r.get('provider') in ('claude', 'codex')}
        measured = [accounting['runs'].get(i, {}) for i in ids]
        durations = [m['duration_ms']['value'] for m in measured if isinstance(m.get('duration_ms', {}).get('value'), (int, float))]
        tokens = [m['processed_tokens'] for m in measured if isinstance(m.get('processed_tokens'), (int, float))]
        missing = sum(m.get('partial_subagent_runs', 0) for m in measured)
        cycle['metrics'] = {'wall_ms': _elapsed(cycle.get('started_at'), cycle.get('ended_at')),
            'wall_basis': 'recorded claim start to workflow end, including validation and waiting',
            'model_duration_ms': sum(durations) if durations else None, 'model_runs': len(ids),
            'measured_duration_runs': len(durations), 'processed_tokens': sum(tokens) if tokens and not missing else None,
            'measured_token_runs': len(tokens), 'partial_subagent_runs': missing}
        # Provider payloads already live once in report.runs. Cycles retain
        # stable references rather than doubling transcripts in every response.
        run_ids = {run['run_id'] for run in runs}
        cycle['steps'] = [{'run_id': step['run_id'], 'phase': step.get('phase'),
                           'started_at': step.get('started_at'), 'reference': True}
                          if step['run_id'] in run_ids else step for step in cycle['steps']]
    return sorted(cycles.values(), key=lambda c: (_time_key(c.get("started_at") or c.get("recorded_at")), c.get("cycle_id") or c["workflow_id"]))


# Credential-like structured fields and known token/header forms are never exported.
secret_key = re.compile(r'^(?:[a-z0-9]+[_-])*(?:api[_-]?key|token|password|secret|authorization|secret[_-]?access[_-]?key)$', re.I)
token = re.compile(r'\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,})\b|(?i:Bearer\s+)[A-Za-z0-9._~+/-]{12,}')
assignment = re.compile(r'(?i)(?<![a-z0-9_])([a-z0-9_]*?(?:api[_-]?key|token|password|secret|secret[_-]?access[_-]?key)\s*[=:]\s*)(["\']?)[^\s"\']+\2')
quoted_assignment = re.compile(r"""(?i)(?<![a-z0-9_])(["']?[a-z0-9_]*?(?:api[_-]?key|token|password|secret|authorization|secret[_-]?access[_-]?key)["']?\s*[:=]\s*)(["'])(?:\\.|(?!\2)[^\\\r\n])*\2""")
authorization = re.compile(r'(?i)(\bAuthorization\s*:\s*)(?:Basic|Bearer|Token)\s+[A-Za-z0-9._~+/=-]+')
private_key = re.compile(r'-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?-----END [^-]*PRIVATE KEY-----')
def _scrub_known_forms(value):
    value = private_key.sub('[REDACTED PRIVATE KEY]', value)
    value = quoted_assignment.sub(r'\1\2[REDACTED]\2', value)
    return authorization.sub(r'\1[REDACTED CREDENTIAL]', assignment.sub(r'\1[REDACTED]', token.sub('[REDACTED CREDENTIAL]', value)))


def scrub_evidence_string(value):
    # Scrub BEFORE truncation/line splitting, including multiline PEM secrets.
    # Incomplete streams can end inside a quoted credential or a PEM block.
    value = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)', '[REDACTED PRIVATE KEY]', value)
    value = re.sub(r"""(?i)(?<![a-z0-9_])(["']?[a-z0-9_]*?(?:api[_-]?key|token|password|secret|authorization|secret[_-]?access[_-]?key)["']?\s*[:=]\s*)(["'])(?:\\.|(?!\2)[\s\S])*(?:\2|$)""", r'\1[REDACTED]', value)
    value = re.sub(r'(?im)(\b(?:set-cookie|cookie)\s*:\s*)[^\r\n]+', r'\1[REDACTED]', value)
    text = _scrub_known_forms(value)
    text = re.sub(r'(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)[^/\s@]*@', r'\1[REDACTED]@', text)
    text = re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '[REDACTED JWT]', text)
    text = re.sub(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b', '[REDACTED CREDENTIAL]', text)
    return text


def scrub_evidence(value):
    if isinstance(value, dict):
        if value.get('type') in ('thinking', 'redacted_thinking', 'reasoning') or value.get('channel') in ('analysis', 'reasoning'):
            return {'type': 'redacted_private_reasoning'}
        return {scrub_evidence_string(k): '[REDACTED]' if secret_key.fullmatch(k) or
                re.search(r'(?i)(?:cookie|credential|signature|encrypted_content)', k)
                else scrub_evidence(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_evidence(v) for v in value]
    return scrub_evidence_string(value) if isinstance(value, str) else value

def export_bundle(workflow, runs_dir, task_id, *, include_evidence=False):
    """Export diagnostic outcomes by default, with task-owned evidence by explicit request."""
    import hashlib
    import io
    import zipfile
    if not re.fullmatch(r'[1-9][0-9]{0,8}', task_id):
        raise ValueError('invalid task id')
    workflow = Path(workflow).resolve()
    runs_dir = Path(runs_dir).resolve() if runs_dir else None
    if not include_evidence:
        def record(directory):
            path = workflow / directory / f"{task_id}.json"
            return {} if path.is_symlink() or path.parent.is_symlink() else read_object(path) or {}

        ticket, ledger, graph = (record(d) for d in ("tickets", "executions", "graphs"))
        completion = ticket.get("status")
        checks, history, nodes = (ledger.get("validation_runs"), ledger.get("history"), graph.get("nodes"))
        checks = checks if isinstance(checks, list) else []
        history = history if isinstance(history, list) else []
        nodes = nodes if isinstance(nodes, list) else []
        review_nodes = [n for n in nodes if isinstance(n, dict) and n.get("type") == "review"]
        summary = {
            "task_id": task_id,
            "completed": completion == "DONE",
            "cancelled": completion == "CANCELLED",
            "recorded_validation_collections": len(checks),
            "passed_validation_collections": sum(isinstance(check, dict) and check.get("outcome") == "passed"
                                                 for check in checks),
            "recorded_review_outcomes": [n["outcome"] for n in review_nodes if n.get("outcome") in ("pass", "fail")],
            "recorded_workflow_cycles": len(history) + isinstance(ledger.get("active"), dict),
        }
        output = io.BytesIO()
        data = json.dumps(summary, indent=2).encode()
        manifest = {"kind": "harmony-task-evidence-bundle/v1", "task_id": task_id, "mode": "summary",
                    "files": [{"path": "summary.json", "export_bytes": len(data),
                               "sha256": hashlib.sha256(data).hexdigest()}], "unavailable": [],
                    "note": "Raw logs, screenshots, file paths and free-form task records are excluded."}
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("summary.json", data)
            archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        return output.getvalue(), manifest
    candidates = {}
    owned_ids, owned_paths = set(), set()
    omissions = []
    conflicting_runs = set()
    if runs_dir and runs_dir.is_dir():
        for candidate in runs_dir.glob(task_id + '-*.json'):
            if candidate.is_symlink():
                continue
            identity = read_object(candidate)
            if identity and identity.get('task_id') is not None and str(identity['task_id']) != task_id:
                conflicting_runs.add(candidate.stem)
    def include(path, root, prefix):
        path = Path(path)
        if runs_dir is not None and root == runs_dir and not _owned_recorder_path(root, path, task_id, owned_ids=owned_ids, owned_paths=owned_paths):
            omissions.append({'source': str(path), 'reason': 'not this task recorder file; not read'})
            return
        if runs_dir is not None and root == runs_dir and any(path.name.startswith(rid + '.') for rid in conflicting_runs):
            omissions.append({'source': str(path), 'reason': 'conflicting recorder ownership; sidecar not exported'})
            return
        if runs_dir is not None and root == runs_dir and path.suffix == '.json':
            owner = read_object(path)
            if owner and owner.get('task_id') is not None and str(owner['task_id']) != task_id:
                omissions.append({'source': str(path), 'reason': 'conflicting recorder task identity; not exported'})
                return
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or path.is_symlink():
                omissions.append({'source': str(path), 'reason': 'outside task evidence root or symbolic link'})
                return
            candidates[str(resolved)] = (resolved, prefix + '/' + str(resolved.relative_to(root)))
        except (OSError, ValueError):
            omissions.append({'source': str(path), 'reason': 'unresolvable evidence path'})
    for directory in ('tickets', 'graphs', 'checkpoints', 'executions'):
        include(workflow / directory / f'{task_id}.json', workflow, 'workflow')
    for directory in (workflow / 'executions' / task_id, workflow / 'evidence' / f'task-{task_id}'):
        if directory.is_dir():
            for path in sorted(directory.rglob('*')):
                if path.is_file() and path.suffix.lower() in ('.json', '.jsonl', '.log', '.txt', '.md', '.html', '.png'):
                    include(path, directory, 'workflow/' + str(directory.relative_to(workflow)))
    skipped = []
    if runs_dir and runs_dir.is_dir():
        import run_observability
        records, skipped = run_observability.load_task_records(runs_dir, task_id)
        owned_ids, owned_paths = _recorder_ownership(records, skipped, runs_dir, task_id)
        selected = set(runs_dir.glob(task_id + '-*')) | owned_paths
        for rid in owned_ids:
            selected.update(runs_dir.glob(rid + '.*'))
        for path in sorted(selected):
            if path.is_file() and path.suffix.lower() in ('.json', '.jsonl', '.log', '.txt'):
                include(path, runs_dir, 'runs')
        for record in records:
            for key in ('_path', 'stream_path'):
                if record.get(key):
                    if _owned_recorder_path(runs_dir, record[key], task_id, None if key == '_path' else record.get('run_id'), owned_ids=owned_ids, owned_paths=owned_paths):
                        include(record[key], runs_dir, 'runs')
                    else:
                        omissions.append({'source': str(record[key]), 'reason': 'recorder reference does not match this task/run; not read'})
    else:
        omissions.append({'source': str(runs_dir), 'reason': 'recorder directory unavailable'})
    # Explicit evidence references are relationships, not permission to read an
    # arbitrary file. Include task-owned targets and name unavailable/external ones.
    references = set()
    def referenced(value, key=''):
        if isinstance(value, dict):
            for k, v in value.items(): referenced(v, k)
        elif isinstance(value, list):
            for v in value: referenced(v, key)
        elif isinstance(value, str) and key in ('evidence_refs', 'evidence', 'log', 'record', 'stream_path', 'path'):
            target = value.split('#', 1)[0]
            if target and '\n' not in target and ('/' in target or Path(target).suffix):
                references.add(target)
    for directory in ('tickets', 'graphs', 'checkpoints', 'executions'):
        referenced(read_object(workflow / directory / f'{task_id}.json'))
    for target in sorted(references):
        path = Path(target) if Path(target).is_absolute() else workflow.parent / target
        try:
            resolved = path.resolve()
        except (OSError, ValueError, RuntimeError):
            omissions.append({'source': target, 'reason': 'unresolvable reference; not read'})
            continue
        if str(resolved) in candidates:
            continue
        allowed = (workflow / 'executions' / task_id, workflow / 'evidence' / f'task-{task_id}')
        if any(resolved.is_relative_to(root) for root in allowed):
            include(path, workflow, 'workflow')
        elif runs_dir and resolved.is_relative_to(runs_dir):
            include(path, runs_dir, 'runs')
        else:
            omissions.append({'source': target, 'reason': 'referenced outside this task export; not read'})
    scrub, scrub_string = scrub_evidence, scrub_evidence_string
    output = io.BytesIO()
    manifest = {'kind': 'harmony-task-evidence-bundle/v1', 'task_id': task_id, 'mode': 'expanded',
                'files': [], 'unavailable': omissions,
                'incomplete_run_diagnostics': skipped,
                'limits': {'per_file_bytes': 64 * 1024 * 1024, 'total_source_bytes': 256 * 1024 * 1024},
                'note': 'Canonical task/run IDs and paths are retained. Credential-like content and private reasoning are redacted; no model or tests ran.'}
    total = 0
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for source, (path, name) in sorted(candidates.items()):
            try:
                if scrub_string(name) != name:
                    omissions.append({'reason': 'credential-like archive path; file not included'})
                    continue
                size = path.stat().st_size
                if size > manifest['limits']['per_file_bytes'] or total + size > manifest['limits']['total_source_bytes']:
                    omissions.append({'source': source, 'reason': 'export byte limit; file not included', 'bytes': size})
                    continue
                raw = path.read_bytes(); total += len(raw)
                redacted = False
                omitted_lines = 0
                if path.suffix.lower() == '.png':
                    data = raw
                else:
                    decoded = raw.decode('utf-8')
                    if path.suffix.lower() == '.json':
                        try:
                            original = json.loads(decoded); cleaned = scrub(original); redacted = cleaned != original
                            data = (json.dumps(cleaned, ensure_ascii=False, indent=2) + '\n').encode()
                        except ValueError:
                            data = b'{"unavailable":"Malformed JSON; original retained on disk"}\n'
                            redacted = True
                            omissions.append({'source': source, 'reason': 'malformed JSON could not be safely inspected; placeholder included'})
                    elif path.suffix.lower() == '.jsonl':
                        lines = []
                        for line in decoded.splitlines():
                            try:
                                original = json.loads(line); cleaned = scrub(original); redacted |= cleaned != original
                                lines.append(json.dumps(cleaned, ensure_ascii=False))
                            except ValueError:
                                omitted_lines += 1; redacted = True
                                lines.append(json.dumps({'type': 'unavailable_event', 'reason': 'malformed event line; original retained on disk'}))
                        data = ('\n'.join(lines) + '\n').encode()
                    else:
                        data = scrub_string(decoded).encode(); redacted = data != raw
                archive.writestr(name, data)
                manifest['files'].append({'path': name, 'source': source, 'source_bytes': len(raw), 'export_bytes': len(data),
                    'sha256': hashlib.sha256(data).hexdigest(), 'redacted': redacted, 'omitted_malformed_lines': omitted_lines,
                    'redacted_or_normalized': data != raw, 'truncated': False})
            except (OSError, UnicodeError) as exc:
                omissions.append({'source': source, 'reason': type(exc).__name__ + ': record unavailable'})
        manifest = scrub(manifest)
        archive.writestr('manifest.json', json.dumps(manifest, indent=2))
    return output.getvalue(), manifest

"""`nlh` — Harmony's command line: companion, task inspection and approvals.

    nlh companion [--no-browser] [--port N]
    nlh inspect <task-id>
    nlh follow [--task-id ID] [--backlog N] [--once]   live terminal view of running and queued work (read only)
    nlh record --task-id ID --role ROLE [--base-commit SHA] -- claude ... | codex exec --json ...
    nlh approval request|decide|execute|show <task-id> ...   revision-bound human approvals
    nlh task relate <task-id> --follow-up-of <id> | nlh task resolve [--task-id ID]
    nlh task archive|restore <task-id> [--expected-revision N]   board visibility only
    nlh task cancel <task-id> --expected-revision N [--reason TEXT] [--request-id KEY] [--json]
    nlh task list [--all] [--json]
    nlh task start [--task-id ID | --new] [--title TITLE] [--source codex|terminal]
                   [--external-id KEY] [--json] [--known-context-version V] [-- COMMAND ...]
    nlh task checkpoint get --task-id ID [--known-context-version V] [--force] [--json]
    nlh task checkpoint update --task-id ID --expected-revision N [--from FILE|-] [--reset] [--json]

Every command resolves one project: `--config <harmony.json>`, else the nearest
`harmony.json` at or above `--project` (default: the current directory), else
that directory with default paths. Paths in the config are relative to the
config file's directory. The commands reuse the bundled scripts; nothing here
schedules, publishes or authorizes anything.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.util
import json
import os
import subprocess
import sys
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from . import __version__

PACKAGE = Path(__file__).resolve().parent
WORKFLOW_PKG = PACKAGE / "direct-workflow"
BOARD_PKG = PACKAGE / "task-board"
CONFIG_NAME = "harmony.json"

if str(WORKFLOW_PKG) not in sys.path:
    sys.path.insert(0, str(WORKFLOW_PKG))


class ConfigError(Exception):
    pass


def find_config(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        candidate = directory / CONFIG_NAME
        if candidate.is_file():
            return candidate
    return None


def resolve_project(project: Path | None, config: Path | None) -> dict[str, Any]:
    start = (project or Path.cwd()).resolve()
    path = config.resolve() if config else find_config(start)
    raw: dict[str, Any] = {}
    root = start
    if path is not None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: expected a JSON object")
        root = path.parent

    def rel(value: Any, default: str | None) -> Path | None:
        if value is None:
            value = default
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ConfigError("paths in harmony.json must be non-empty strings")
        candidate = Path(value).expanduser()
        return (candidate if candidate.is_absolute() else root / candidate).resolve()

    roles = raw.get("roles") or {}
    if not isinstance(roles, dict):
        raise ConfigError("roles must be an object")
    board = raw.get("board") or {}
    return {
        "config": str(path) if path else None,
        "root": root,
        "workflow_dir": rel(raw.get("workflow_dir"), ".workflow"),
        "runs_dir": rel(raw.get("runs_dir"), ".direct-runs"),
        "roles": roles,
        "port": int(board.get("port", 8765)),
    }


def _load_board_server():
    spec = importlib.util.spec_from_file_location("harmony_task_board_server", BOARD_PKG / "server.py")
    if spec is None or spec.loader is None:  # pragma: no cover - packaging error
        raise ConfigError("task board is missing from this installation")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- commands ------------------------------------------------------------------


def cmd_companion(project: dict[str, Any], args: argparse.Namespace) -> int:
    server = _load_board_server()
    (project["workflow_dir"] / "tickets").mkdir(parents=True, exist_ok=True)
    port = project["port"] if args.port is None else args.port
    try:
        httpd = server.build_server(
            project["root"], project["workflow_dir"], port=port, session="nlh-companion", actor="ui",
            runs_dir=project["runs_dir"],
        )
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise ConfigError(f"Companion port {port} is already in use. Stop the existing Companion "
                              "with Ctrl+C in its terminal, then restart using the same board directory. "
                              "To identify the listener on macOS/Linux, run: "
                              f"lsof -nP -iTCP:{port} -sTCP:LISTEN") from None
        raise
    httpd.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    print(f"Harmony companion on {httpd.url}  (Ctrl-C to stop)", flush=True)
    print(f"  project:     {project['root']}", flush=True)
    print(f"  config:      {project['config'] or 'none (defaults)'}", flush=True)
    print(f"  workflow:    {project['workflow_dir']}", flush=True)
    print(f"  run records: {project['runs_dir']}", flush=True)
    for role, value in sorted(project["roles"].items()):
        print(f"  role {role}: {json.dumps(value, sort_keys=True)}", flush=True)
    try:
        from .codex_bridge import advertise, operator_page
        httpd.prepare_observability()
        with advertise(httpd, project) as record:
            page = operator_page(record)
            if not args.no_browser:
                webbrowser.open(page)
            else:
                print(f"  browser:     {page}", flush=True)
            httpd.start_quota()  # weekly allowance is collected from startup
            httpd.recover_on_startup()
            httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
    return 0


def cmd_codex(args: argparse.Namespace) -> int:
    from . import codex_bridge

    home = (args.codex_home or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))).expanduser()
    try:
        if args.codex_cmd == "install":
            probe = subprocess.run(["codex", "features", "list"], capture_output=True, text=True, timeout=10)
            if probe.returncode or not any(line.split()[:1] == ["hooks"] for line in probe.stdout.splitlines()):
                raise ConfigError("this Codex CLI does not expose supported lifecycle hooks; update Codex first. "
                                  "No configuration was changed")
            path = codex_bridge.install(home)
            print(f"Harmony prompt hook installed in {path}. Restart existing Codex sessions once. "
                  "With Companion running, new Codex prompts receive task intake automatically.")
        else:
            installed = codex_bridge.is_installed(home)
            active = codex_bridge.active_companions()
            print(json.dumps({"hook_installed": installed, "active_boards": [
                {"project": item["project"], "workflow_dir": item["workflow_dir"], "port": item["port"]}
                for item in active], "ready": installed and len(active) == 1}))
        return 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"Codex connection: {exc}") from exc


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import onboarding
    from . import claude_sensor

    report = onboarding.readiness_report(args.codex_home, check_auth=args.check_auth)
    report["claude_sensor"] = claude_sensor.doctor()
    try:
        from . import local_mcp
        report["adapter"] = local_mcp.companion_parity()
    except (OSError, ValueError) as exc:
        report["adapter"] = {"error": str(exc)}
    if args.json:
        print(json.dumps(report))
    else:
        for item in report["checks"]:
            print(f"{'PASS' if item['ok'] else 'NEEDS ATTENTION'}  {item['id']}: {item['detail']}")
        print("Harmony local setup checks pass." if report["ready"] else "Harmony local setup is incomplete.")
        for provider, status in report["authentication"].items():
            print(f"{provider} authentication: {status['state']} — {status['detail']}")
        print(report["execution"]["detail"])
        sensor = report["claude_sensor"]
        message = ("recent heartbeat received" if sensor["fresh"] else "no recent heartbeat; open a Claude session after setup")
        if sensor["setup"].get("reason"):
            message = sensor["setup"]["reason"] + "; using existing usage collectors"
        print(f"Claude sensor ({sensor['version'] or 'version unknown'}): {message}")
        _print_adapter_parity(report["adapter"])
    return 0 if report["ready"] else 1


def _print_adapter_parity(parity: dict) -> None:
    """Installed adapter against each running Companion: a mismatch is reported, never a setup failure."""
    if "error" in parity:
        print(f"Harmony adapter: not compared ({parity['error']})")
        return
    mine = parity["installed"]
    print(f"Harmony adapter: this install is version {mine['version']} schema {mine['schema']}.")
    for board in parity["companions"]:
        if board.get("version_matches") is False:
            print(f"  Companion on port {board['port']} for {board['project']}: running build "
                  f"{board['build_version']} differs from installed nlh {mine['version']}.")
        if board["matches"] is None:
            print(f"  Companion for {board['project']}: reports no schema (older or unreachable); restart it to compare.")
        elif board["matches"]:
            print(f"  Companion for {board['project']}: same intake schema.")
        else:
            print(f"  Companion for {board['project']}: expects {board['companion'].get('version')} schema "
                  f"{board['companion'].get('schema')}. Reinstall Harmony, restart the coding-agent session and the "
                  "Companion from the same version before assuming a source defect.")


def cmd_skill(args: argparse.Namespace) -> int:
    from . import onboarding

    try:
        path = onboarding.install_skill(args.codex_home)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Harmony setup skill: {exc}") from exc
    print(f"Harmony setup skill installed at {path}")
    return 0




def cmd_inspect(project: dict[str, Any], args: argparse.Namespace) -> int:
    import run_observability
    import task_checkpoint
    import task_graph

    task_id = args.task_id
    workflow = project["workflow_dir"]
    common = ["--task-id", task_id, "--project-root", str(project["root"]), "--workflow-dir", str(workflow)]
    graph_dirs: list[str] = []
    graph_dir, checkpoint_dir = workflow / "graphs", workflow / "checkpoints"
    checkpoint_dirs: list[str] = []
    records, _ = run_observability.load_task_records(project["runs_dir"], task_id) \
        if project["runs_dir"].is_dir() else ([], [])
    recorded = [workflow / "tickets" / f"{task_id}.json", checkpoint_dir / f"{task_id}.json",
                graph_dir / f"{task_id}.json"]
    if not records and not any(path.is_file() for path in recorded):
        print(f"nlh inspect: nothing recorded for task {task_id!r} under {workflow}", file=sys.stderr)
        return 1
    sections = [
        ("checkpoint", task_checkpoint.main, ["bootstrap", *common, *checkpoint_dirs, *graph_dirs]),
        ("graph", task_graph.main,
         ["status", *common, *graph_dirs, "--records-dir", str(project["runs_dir"])]),
        (f"runs (direct run records in {project['runs_dir']})",
         run_observability.main,
         ["summarize-task", "--task-id", task_id, "--records-dir", str(project["runs_dir"])]),
    ]
    for title, main, argv in sections:
        print(f"== {title}", flush=True)
        with contextlib.suppress(SystemExit):
            main(argv)
        sys.stdout.flush()
        print()
    return 0


def cmd_record(project: dict[str, Any], args: argparse.Namespace) -> int:
    """Run one managed `claude`/`codex exec` invocation through the recorder.

    Exactly the recorder's `run`, with this project's run-record directory, so
    the companion shows the run live. Every recorder refusal (explicit model,
    machine output, explicit-model Claude writer behind the PR guard, no API-key env,
    read-only investigator with an explicit --base-commit) applies. An investigator's
    base commit is resolved in this project's repository (`--project-root`), never
    in the current directory's.
    """
    import direct_run_recorder

    _check_record_task(project, args.task_id)
    argv = ["run", "--task-id", args.task_id, "--role", args.role,
            "--records-dir", str(project["runs_dir"])]
    if args.run_id:
        argv += ["--run-id", args.run_id]
    if args.prior_result:
        argv += ["--prior-result", args.prior_result]
    if args.base_commit:
        argv += ["--base-commit", args.base_commit]
    if args.role == direct_run_recorder.INVESTIGATOR_ROLE:  # the base commit is resolved in this project
        argv += ["--project-root", str(project["root"]), "--workflow-dir", str(project["workflow_dir"])]
    command = list(args.wrapped)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise ConfigError("give the command to record after `--`, e.g. `-- codex exec --json -m MODEL -`")
    return direct_run_recorder.main(argv + ["--", *command])


def _check_record_task(project: dict[str, Any], task_id: str) -> None:
    """A recorded run continues an explicitly named task; nothing here creates or guesses one.

    A numeric id is a canonical task and its ticket must exist -- also when the
    project has no tickets directory at all. A plain non-numeric id is
    a legacy standalone record and is kept working. Anything else is refused.
    """
    import task_checkpoint

    if not task_checkpoint.TASK_ID_RE.match(task_id) or len(task_id) > 128:
        raise ConfigError(f"unsafe task id {task_id!r}: use an existing task's id")
    tickets = project["workflow_dir"] / "tickets"
    if task_id.isdigit() and not (tickets / f"{task_id}.json").is_file():
        raise ConfigError(
            f"Task #{task_id} does not exist in {tickets}. A run, review or correction continues an "
            "existing task by its explicit id; a new task is created only explicitly (Add task in the "
            "companion). Nothing was recorded.")


def _store():
    if str(BOARD_PKG) not in sys.path:
        sys.path.insert(0, str(BOARD_PKG))
    import store

    return store


def _now() -> str:
    import datetime as dt

    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def cmd_approval(project: dict[str, Any], args: argparse.Namespace) -> int:
    """Record or decide a revision-bound approval request; the same store call the companion makes."""
    store = _store()
    board = store.Board(project["workflow_dir"], project["root"], runs_dir=project.get("runs_dir"))
    try:
        if args.action_cmd == "request":
            result = board.request_approval(
                args.task_id, action=args.action, gate=args.gate, summary=args.summary, evidence=args.evidence,
                content_ref=args.content_ref, resolves_blocker=args.resolves_blocker, actor=args.by,
                now=_now(), via="cli")
            if args.json:
                print(json.dumps({k: v for k, v in result.items() if k != "card"}, indent=2))
            else:
                if not result["created"]:
                    print("(This exact request is already pending; nothing was written.)")
                for old in result.get("superseded") or []:
                    print(f"(Superseded stale request {old}; it stays in the ticket's history.)")
                print(result["offer"])
            return 0
        if args.action_cmd == "decide":
            decision = "approve" if args.approve else "request_changes" if args.request_changes else "defer"
            result = board.decide(
                args.task_id, request_id=args.request, action=args.action, gate=args.gate, binding=args.binding,
                decision=decision, note=args.note, actor=args.by, now=_now(), via="cli")
            if args.json:
                print(json.dumps({k: v for k, v in result.items() if k != "card"}, indent=2))
            else:
                request = result["request"]
                print(f"Task #{request['task_id']}: {request['id']} {request['state']} "
                      f"({request['action']} at gate {request['gate_id']}, binding {request['binding_token']})")
                for line in result["performed"]:
                    print(f"  recorded: {line}")
                print(result["next_step"])
            return 0
        if args.action_cmd == "execute":
            result = board.record_execution(
                args.task_id, request_id=args.request, action=args.action, binding=args.binding,
                outcome="succeeded" if args.succeeded else "failed", evidence=args.evidence,
                result_ref=args.result_ref, note=args.note, actor=args.by, now=_now(), via="cli")
            if args.json:
                print(json.dumps({k: v for k, v in result.items() if k != "card"}, indent=2))
            else:
                execution = result["execution"]
                print(f"Task #{result['request']['task_id']}: {execution['action']} {execution['outcome']} "
                      f"recorded on {execution['request_id']}" + (f" ({execution['result_ref']})"
                                                                  if execution["result_ref"] else ""))
                print(result["next_step"])
            return 0
        card = board.card(store.parse_task_id(args.task_id))
        if args.json:
            print(json.dumps(card["approvals"], indent=2))
            return 0
        if not card["approvals"]:
            print(f"Task #{card['id']}: no approval requests")
        for request in card["approvals"]:
            print(f"{request['id']}  {request['effective_state']}  {request['action']} at gate {request['gate_id']}"
                  f"  binding {request['binding_token']}")
            if request["effective_state"] == "pending":
                print(store.approval_offer(card["id"], card["ticket_title"], request))
        return 0
    except store.StoreError as exc:
        print(f"nlh approval: {exc.message}", file=sys.stderr)
        return 1 if exc.code == 404 else 2


def cmd_task(project: dict[str, Any], args: argparse.Namespace) -> int:
    """Explicit task identity: relate a follow-up to its earlier task, or resolve which task is meant."""
    store = _store()
    board = store.Board(project["workflow_dir"], project["root"], runs_dir=project.get("runs_dir"))
    try:
        if args.task_cmd == "list":
            tasks = []
            for task_id in board.ticket_ids():
                ticket = board.read_ticket(task_id)
                if not args.all and ticket.get("status") in ("DONE", "CANCELLED"):
                    continue
                tasks.append({"task_id": task_id, "title": ticket.get("title"),
                              "status": ticket.get("status"), "scope": ticket.get("scope"),
                              "acceptance_criteria": ticket.get("acceptance_criteria"),
                              "definition_missing": store.definition_missing(ticket),
                              "lifecycle": ticket.get("lifecycle")})
            if args.json:
                print(json.dumps({"ok": True, "tasks": tasks}))
            else:
                for item in tasks:
                    print(f"#{item['task_id']} [{item['status']}] {item['title']}")
            return 0
        if args.task_cmd == "start":
            given = args.task_id or (None if args.new else os.environ.get("HARMONY_TASK_ID"))
            source = args.source or ("codex" if os.environ.get("CODEX_THREAD_ID") else "terminal")
            external_id = args.external_id
            # An explicit task wins over session context: one thread can work
            # on several distinct problems. Only bind a supplied external id
            # when the caller has already selected the task.
            if external_id is None and source == "codex" and not args.new and not given:
                external_id = os.environ.get("CODEX_THREAD_ID")
            command = list(args.wrapped)
            if command and command[0] == "--":
                command.pop(0)
            if args.json and command:
                raise ConfigError("--json cannot be combined with a wrapped command")
            # Do not bypass a project's custom intake allocator with a local allocation.
            if not given and _load_board_server().intake_path(project["root"]).is_file():
                raise ConfigError("this project uses an intake allocator; create through Companion first, "
                                  "then pass --task-id (and propose its definition with `nlh task prepare propose`)")
            card, created = board.start_work(
                {"title": args.title, "details": args.details, **_stated_definition(args)},
                source=source, external_id=external_id,
                task_id=store.parse_task_id(given) if given else None, actor="nlh-start", now=_now())
            result = {"ok": True, "task_id": card["id"], "created": created,
                      "status": card["status"], "title": card["ticket_title"], "definition": card["definition"]}
            if args.json:
                # The selected start carries the compact continuation context (same view as checkpoint get).
                try:
                    result["context"] = board.deliver_checkpoint(
                        card["id"], known_context_version=args.known_context_version)
                except store.StoreError as exc:
                    result["context_error"] = exc.message
                print(json.dumps(result))
            else:
                print(f"{'Created' if created else 'Reusing'} Task #{card['id']} "
                      f"[{card['status']}] {card['ticket_title']}", flush=True)
                if card["definition"]["next_step"]:
                    print(card["definition"]["next_step"], flush=True)
            if command:
                try:
                    result_code = subprocess.run(command, cwd=project["root"],
                                                 env={**os.environ, "HARMONY_TASK_ID": str(card["id"])}).returncode
                except OSError as exc:
                    raise ConfigError(f"Task #{card['id']} retained; cannot launch command: {exc}") from exc
                return result_code if result_code >= 0 else 128 - result_code
            return 0
        if args.task_cmd == "checkpoint":
            return _cmd_checkpoint(board, args)
        if args.task_cmd == "branch":
            return _cmd_task_branch(project, board, args)
        if args.task_cmd == "readiness":
            from harmony import local_mcp, task_execution, task_readiness  # noqa: PLC0415 - execution modules only when needed
            report = task_readiness.readiness(board, task_execution.load_config(Path(project["root"])), args.task_id,
                                              live=task_execution.live_runs(project["runs_dir"]),
                                              adapters=local_mcp.project_adapters(project["root"]))
            if args.json:
                print(json.dumps({"ok": True, "readiness": report}))
            else:
                print(f"Task #{report['task_id']} (revision {report['revision']}): "
                      + ("ready for Start's approval" if report["ready"] else "not ready"))
                for check in report["checks"]:
                    print(f"  [{check['state']}] {check['label']}: {check['detail']}")
                    if check["remedy"] and check["state"] != "ok":
                        print(f"      remedy: {check['remedy']}")
                print(report["note"])
            return 0 if report["ready"] else 3
        if args.task_cmd == "completion-policy":
            result = board.set_completion_policy(store.parse_task_id(args.task_id),
                human_acceptance_required=args.human_acceptance == "required", expected_revision=args.expected_revision,
                note=args.note, actor=args.by, now=_now(), via="cli")
            print(json.dumps(result)); return 0
        if args.task_cmd == "extend-budget":
            from harmony import task_budget, task_execution, task_projects
            task_id = store.parse_task_id(args.task_id)
            scoped, config = task_projects.context(board, task_execution.load_config(board.project_root), task_id)
            result = task_budget.record_authorization(scoped, config, task_id,
                authorization_ref=args.authorization_ref, additional_budget={'max_minutes': args.additional_minutes},
                execution_sha=args.execution_sha, expected_revision=args.expected_revision,
                note=args.note, actor=args.by, now=_now())
            print(json.dumps({'ok': True, **result})); return 0
        if args.task_cmd == "continue":
            from harmony import task_transition, task_execution, task_projects
            task_id = store.parse_task_id(args.task_id)
            scoped, config = task_projects.context(board, task_execution.load_config(board.project_root), task_id)
            live = task_execution.live_runs(project["runs_dir"])
            try:
                outcome = task_transition.continue_task(scoped, config, task_id,
                    actor=args.by, now=_now(), live=live, launch=args.dispatch,
                    additional_budget={"max_minutes": args.additional_minutes} if args.additional_minutes is not None else None,
                    run_only=True if args.run_only else None,
                    environment_resolution=json.loads(Path(args.environment_resolution).read_text()) if args.environment_resolution else None)
                if outcome.get("dispatch"):
                    task_execution.spawn_worker(scoped, task_id, outcome["workflow_id"], runs_dir=project["runs_dir"])
            except store.StoreError as exc:
                print(json.dumps({"ok": False, "error": exc.message})); return 2
            print(json.dumps({"ok": True, **outcome})); return 0
        if args.task_cmd == "results":
            from harmony import task_execution, task_queue  # noqa: PLC0415 - execution modules only when needed
            results = task_queue.results(board, task_execution.load_config(Path(project["root"])),
                                         task_execution.live_runs(project["runs_dir"]))
            if args.json:
                print(json.dumps({"ok": True, "results": results}))
                return 0
            print(results["headline"] or "No tasks in this queue session.")
            for task in results["tasks"]:
                print(f"  #{task['task_id']} {task.get('title') or ''}: {task['status']}"
                      + (f" · review {task['review']['outcome']}" if task.get("review") else "")
                      + (f" · {task['reason']}" if task.get("reason") else ""))
                for link in task.get("links") or []:
                    print(f"      {link.get('target')}")
            for item in results["decisions"]:
                print(f"Decision needed, #{item['task_id']}: {item['decision']}")
            return 0
        if args.task_cmd == "served":
            from harmony import task_evidence, task_execution, task_queue  # noqa: PLC0415 - only when needed
            try:
                busy = task_queue.slot_problem(board, task_execution.live_runs(project["runs_dir"]), probe_workers=True)
                if busy:
                    raise task_execution.ExecutionError(f"not verified while {busy}")
                record = task_evidence.verify_served(board, store.parse_task_id(args.task_id), now=_now())
            except store.StoreError as exc:
                print(json.dumps({"ok": False, "error": exc.message}) if args.json else f"Not recorded: {exc.message}")
                return 2
            if args.json:
                print(json.dumps({"ok": True, "served": record}))
            else:
                print(f"Task #{record['task_id']} workflow {record['workflow_id']}: served version "
                      f"{record['runtime_version']} {record['state']}")
                for problem in record["problems"]:
                    print(f"  {problem}")
            return 0 if record["state"] == "verified" else 3
        if args.task_cmd in ("recover-validation", "adopt-implementation"):
            from harmony import task_continuation, task_execution  # noqa: PLC0415 - only when needed
            live = task_execution.live_runs(project["runs_dir"])
            try:
                if args.task_cmd == "recover-validation":
                    outcome = task_continuation.recover_validation(
                        board, task_execution.load_config(board.project_root), args.task_id,
                        request_id=args.request_id, workflow_id=args.workflow_id, review_run_id=args.review_run_id,
                        review_sha256=args.review_sha256, criterion=args.criterion, checks=args.check, actor=args.by,
                        now=_now(), live=live)
                    if args.dispatch and outcome.get("dispatch"):  # the activated runtime's own bounded worker
                        task_execution.spawn_worker(board, outcome["task_id"], outcome["workflow_id"],
                                                    runs_dir=project["runs_dir"])
                        outcome["dispatched"] = True
                else:
                    outcome = task_continuation.adopt_recorded_implementation(
                        board, args.task_id, request_id=args.request_id, run_id=args.run_id,
                        expected_revision=args.expected_revision, actor=args.by, now=_now(), live=live,
                        runs_dir=project["runs_dir"])
            except store.StoreError as exc:
                print(json.dumps({"ok": False, "error": exc.message}) if args.json else f"Not changed: {exc.message}")
                return 2
            print(json.dumps({"ok": True, **outcome}) if args.json else outcome.get("message") or
                  f"Task #{outcome['task_id']}: {outcome['outcome']}")
            return 0
        if args.task_cmd == "prepare":
            return _cmd_prepare(board, args, project)
        if args.task_cmd == "relate":
            card = board.relate(args.task_id, follow_up_of=args.follow_up_of, depends_on=args.depends_on, actor=args.by, now=_now(),
                                note=args.note, runs_dir=project["runs_dir"])
            print(f"Task #{card['id']}: recorded {'depends_on' if args.depends_on else 'follow_up_of'} "
                  f"Task #{args.depends_on or args.follow_up_of}; that ticket is unchanged.")
            return 0
        if args.task_cmd == "remove-dependency":
            card = board.remove_dependency(args.task_id, depends_on=args.depends_on,
                                          expected_revision=args.expected_revision, actor=args.by,
                                          now=_now(), note=args.note, runs_dir=project["runs_dir"])
            print(f"Task #{card['id']}: dependency #{args.depends_on} is absent; revision {card['board']['revision']}. "
                  "Execution consent is reassessed; nothing was launched.")
            return 0
        if args.task_cmd == "cancel":
            from harmony import task_cancellation  # noqa: PLC0415 - loads the execution modules only when needed
            result = task_cancellation.request_cancellation(
                board, args.task_id, request_id=args.request_id or f"cli-{os.urandom(8).hex()}",
                expected_revision=args.expected_revision, reason=args.reason, actor=args.by, now=_now(),
                runs_dir=project["runs_dir"])
            if args.json:
                print(json.dumps({"ok": True, **result}))
            else:
                print(result["message"])
                if result["outcome"] == "pending":
                    print(result["action"])
                print(result["limitation"])
            return 0
        if args.task_cmd in ("archive", "restore"):
            task_id = store.parse_task_id(args.task_id)
            revision = args.expected_revision
            if revision is None:
                revision = board.card(task_id)["board"]["revision"]
            card = getattr(board, args.task_cmd)(task_id, expected_revision=revision, actor=args.by, now=_now())
            print(f"Task #{card['id']} {'archived' if args.task_cmd == 'archive' else 'restored to the board'} "
                  f"(revision {card['board']['revision']}); its ticket, id, history and graph are unchanged.")
            return 0
        # resolve: an explicit id (or HARMONY_TASK_ID), never a guess or a text match.
        given = args.task_id or os.environ.get("HARMONY_TASK_ID")
        if not given:
            open_ids = [(i, board.read_ticket(i)) for i in board.ticket_ids()]
            print("nlh task resolve: no task id given and none in HARMONY_TASK_ID. Ask which task this "
                  "work continues; nothing is guessed. Open tasks:", file=sys.stderr)
            for task_id, ticket in open_ids:
                if ticket.get("status") != "DONE":
                    print(f"  #{task_id} [{ticket.get('status')}] {ticket.get('title')}", file=sys.stderr)
            return 2
        card = board.card(store.parse_task_id(given))
        print(f"Task #{card['id']} [{card['status']}] {card['ticket_title']}")
        return 0
    except store.StoreError as exc:
        print(f"nlh task: {exc.message}", file=sys.stderr)
        return 1 if exc.code == 404 else 2


def _cmd_task_branch(project: dict[str, Any], board: Any, args: argparse.Namespace) -> int:
    """A task's recorded branch, its authorized checkpoints and the closeout plan (task_branches.py)."""
    from harmony import task_branches, task_execution  # noqa: PLC0415 - execution modules only when needed
    config = task_execution.load_config(Path(project["root"]))
    live = task_execution.live_runs(project["runs_dir"])
    if args.branch_cmd == "status":
        result = task_branches.status(board, config, args.task_id, live)
        text = json.dumps(result, indent=2)
    elif args.branch_cmd == "adopt-direct":
        result = task_branches.adopt_direct_branch(board, config, args.task_id, actor=args.by, now=_now(), live=live)
        text = json.dumps(result, indent=2)
    elif args.branch_cmd == "checkpoint":
        if args.wip and not args.by:
            raise ConfigError("--wip is an explicit authorization: --by must name the human who gave it")
        result = task_branches.request_checkpoint(board, config, args.task_id, paths=args.path, message=args.message,
                                                  actor=args.by or "conversation", now=_now(), live=live,
                                                  wip=args.wip)
        text = result["offer"] or result["message"]
    elif args.branch_cmd == "apply":
        result = task_branches.perform_checkpoint(board, config, args.task_id, actor=args.by, now=_now(), live=live)
        text = result["message"]
    elif args.branch_cmd == "publish":
        result = task_branches.request_publish(board, config, args.task_id, actor=args.by, now=_now())
        text = result["offer"]
    elif args.branch_cmd == "reconcile":
        result = task_branches.reconcile(board, config, args.task_id, state=args.state, why=args.why, actor=args.by,
                                         now=_now(), commit=args.commit, into_task=args.into_task)
        text = result["message"]
    elif args.branch_cmd == "audit":
        result = {"completed_work": task_branches.completed_work(board)}
        text = json.dumps(result, indent=2)
    elif args.branch_cmd == "authorize-checkpoints":
        from harmony import task_queue  # noqa: PLC0415 - execution modules only when needed
        if args.revoke:
            result = task_queue.revoke_checkpoints(board, by=args.by, now=_now())
        else:
            result = task_queue.authorize_checkpoints(board, by=args.by, via="cli", now=_now(), tasks=args.task_id)
        text = result["message"]
    else:
        if args.push and not args.authorized_by and not args.publish_approved_only:
            raise ConfigError("--push needs --authorized-by NAME (this closeout's explicit push authorization) or "
                              "--publish-approved-only")
        result = task_branches.wrap_plan(board, config)
        if args.push:
            authorized_by = None if args.publish_approved_only else args.authorized_by
            result["push"] = task_branches.wrap_push(board, config, authorized_by=authorized_by, actor=args.by,
                                                     now=_now())
        text = json.dumps(result, indent=2)
    print(json.dumps({"ok": True, **result}) if args.json else text)
    return 0


def _stated_definition(args: argparse.Namespace) -> dict:
    """An explicit definition from --criterion/--in-scope/--out-of-scope (and --details as its summary)."""
    definition: dict = {}
    if args.in_scope or args.out_of_scope:
        if not (args.details or "").strip():
            raise ConfigError("--in-scope/--out-of-scope need --details (the scope summary)")
        definition["scope"] = {"summary": args.details, **({"in_scope": args.in_scope} if args.in_scope else {}),
                               **({"out_of_scope": args.out_of_scope} if args.out_of_scope else {})}
    if args.criterion:
        definition["acceptance_criteria"] = args.criterion
    return definition


def _cmd_prepare(board, args: argparse.Namespace, project=None) -> int:
    """Task preparation (task_readiness): propose, save or reject a definition. Never starts or authorizes."""
    from harmony import task_readiness, task_execution  # noqa: PLC0415
    if args.prepare_cmd == "brief":
        result = task_readiness.prepare(board, args.task_id, expected_revision=args.expected_revision, now=_now(),
                                        via="cli")
        print(json.dumps({"ok": True, **result}) if args.json else result["message"])
        return 0
    definition: dict = {}
    if getattr(args, "source", None):
        text = sys.stdin.read() if args.source == "-" else Path(args.source).read_text(encoding="utf-8")
        try:
            definition = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"--from is not valid JSON: {exc}") from None
        if not isinstance(definition, dict):
            raise ConfigError("--from must hold a JSON object with scope and/or acceptance_criteria")
    if args.prepare_cmd != "reject":
        stated = _stated_definition(args)
        if args.details and "scope" not in stated:
            stated["scope"] = {"summary": args.details}
        if stated and definition:
            raise ConfigError("give the definition either with --from or with the flags, not both")
        definition = definition or stated
    common = {"expected_revision": args.expected_revision, "actor": args.by, "now": _now(), "via": "cli"}
    if args.prepare_cmd == "propose":
        result = task_readiness.propose(board, args.task_id, definition=definition, rationale=args.rationale,
                                        **common)
    elif args.prepare_cmd == "save":
        result = task_readiness.save(board, args.task_id, proposal_id=args.proposal, definition=definition or None,
                                     note=args.note, approve_clarification=getattr(args, "approve_clarification", False),
                                     runs_dir=project["runs_dir"] if project else None,
                                     config=task_execution.load_config(board.project_root), **common)
    else:
        result = task_readiness.reject(board, args.task_id, proposal_id=args.proposal, note=args.note, **common)
    if args.json:
        print(json.dumps({"ok": True, **{k: v for k, v in result.items() if k != "card"},
                          "revision": result["card"]["board"]["revision"],
                          "definition": result["card"]["definition"]}))
    else:
        if result.get("replayed"):
            print("(This exact proposal is already recorded; nothing was written.)")
        if "proposal" in result:
            print(f"Task #{result['task_id']}: {result['proposal']['id']} {result['proposal']['state']}")
        print(result.get("message") or "")
        print(f"Board revision is now {result['card']['board']['revision']}.")
    return 0


def _cmd_checkpoint(board, args: argparse.Namespace) -> int:
    """The selected task's compact context (`get`, read-only) or a revision-checked handoff `update`.

    The same store calls as the Companion's /api/tasks/<id>/checkpoint, so CLI
    and MCP return the same view. A caller may pass back the context_version it
    already holds (also across processes) to receive only an unchanged envelope.
    """
    if args.checkpoint_cmd == "get":
        context = board.deliver_checkpoint(args.task_id, known_context_version=args.known_context_version,
                                           force=args.force)
        print(json.dumps(context, indent=None if args.json else 2))
        return 0
    handoff: dict[str, Any] = {}
    if args.source:
        try:
            raw = sys.stdin.read() if args.source == "-" else Path(args.source).read_text(encoding="utf-8")
            handoff = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read handoff {args.source}: {exc}") from exc
        if not isinstance(handoff, dict):
            raise ConfigError("handoff input must be a JSON object")
    if args.phase is not None:
        handoff["phase"] = args.phase
    if args.next_action is not None:
        handoff["next_action"] = args.next_action
    result = board.update_checkpoint(args.task_id, handoff, expected_revision=args.expected_revision,
                                     reset=args.reset)
    print(json.dumps({"ok": True, **result}) if args.json else
          f"Task #{result['task_id']} checkpoint revision {result['revision']} ({result['context_version']})")
    return 0






def companion_main(argv: list[str] | None = None) -> int:
    """Installed `harmony` shortcut, using the same project resolution as `nlh`."""
    parser = argparse.ArgumentParser(prog="harmony", description="Launch Harmony Companion")
    parser.add_argument("--version", action="version", version=f"harmony {__version__}")
    parser.add_argument("--project", type=Path, help="board project directory (default: cwd)")
    parser.add_argument("--config", type=Path, help=f"explicit {CONFIG_NAME}")
    parser.add_argument("--port", type=int, help="default: board.port or 8765; 0 picks a free port")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    args = parser.parse_args(argv)
    try:
        if args.project is None and args.config is None and args.port is None:
            from harmony import codex_bridge
            companions = codex_bridge.active_companions()
            if len(companions) == 1:
                companion = companions[0]
                url = f"http://127.0.0.1:{companion['port']}"
                request = codex_bridge.companion_request(companion, "/api/projects/discover",
                    data=json.dumps({"instance": companion["instance"], "cwd": str(Path.cwd()), "provider": "terminal"}).encode())
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(request, timeout=5) as response:
                    project = json.load(response)
                if project['mode'] == 'off':
                    print(f"Harmony found {project['project']}. Choose Managed or Track only in the Companion notification.")
                else:
                    print(f"Harmony connected to {project['project']} in {project['mode']} mode.")
                print(url)
                if not args.no_browser:
                    webbrowser.open(codex_bridge.operator_page(companion))
                return 0
            if len(companions) > 1:
                raise ConfigError("Multiple Companions are running. Open the intended Companion and use its project list.")
        return cmd_companion(resolve_project(args.project, args.config), args)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"harmony: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nlh", description="Harmony by NL Intelligence")
    parser.add_argument("--version", action="version", version=f"nlh {__version__}")
    parser.add_argument("--project", type=Path, default=None, help="project directory (default: cwd)")
    parser.add_argument("--config", type=Path, default=None, help=f"explicit {CONFIG_NAME}")
    sub = parser.add_subparsers(dest="command", required=True)

    comp = sub.add_parser("companion", help="start the local board for this project and open it")
    comp.add_argument("--port", type=int, default=None, help="default: board.port or 8765; 0 picks a free port")
    comp.add_argument("--no-browser", action="store_true", help="do not open a browser")

    codex = sub.add_parser("codex", help="connect ordinary Codex prompts to the running Companion")
    codex_sub = codex.add_subparsers(dest="codex_cmd", required=True)
    for name in ("install", "status"):
        connection = codex_sub.add_parser(name)
        connection.add_argument("--codex-home", type=Path, help="default: CODEX_HOME or ~/.codex")

    claude = sub.add_parser("claude", help="connect direct Claude Code sessions to Harmony")
    claude.add_argument("action", choices=("install", "uninstall"), help="set up Claude tracking or remove the live usage plugin")

    doctor = sub.add_parser("doctor", help="read-only local Harmony setup readiness checks")
    doctor.add_argument("--json", action="store_true", help="print machine-readable readiness report")
    doctor.add_argument("--check-auth", action="store_true", help="run read-only CLI login status commands; no model calls")
    doctor.add_argument("--codex-home", type=Path, help="default: CODEX_HOME or ~/.codex")

    skill = sub.add_parser("skill", help="install the bundled Codex skill")
    skill_sub = skill.add_subparsers(dest="skill_cmd", required=True)
    skill_install = skill_sub.add_parser("install", help="register $harmony-setup in Codex")
    skill_install.add_argument("--codex-home", type=Path, help="default: CODEX_HOME or ~/.codex")

    setup = sub.add_parser("setup", help="record and verify an explicitly approved onboarding workflow")
    setup_sub = setup.add_subparsers(dest="setup_cmd", required=True)
    begin = setup_sub.add_parser("begin")
    begin.add_argument("--task-id", required=True)
    verify = setup_sub.add_parser("verify")
    verify.add_argument("--run-id", action="append", required=True)
    verify.add_argument("check", nargs=argparse.REMAINDER, help="-- LOCAL_TEST_COMMAND (executed locally)")

    ins = sub.add_parser("inspect", help="checkpoint, graph and run summary for one task")
    ins.add_argument("task_id")

    fol = sub.add_parser("follow", aliases=["watch"],
                         help="follow running and queued work live in this terminal (read only; Ctrl-C stops "
                              "only the view)")
    fol.add_argument("--task-id", type=int, help="follow only this task (default: every task and the queue)")
    fol.add_argument("--backlog", type=int, default=12, help="lines of the running phase shown on attach")
    fol.add_argument("--once", action="store_true", help="print the current state once and exit")
    fol.add_argument("--no-color", action="store_true")

    import direct_run_recorder

    rec = sub.add_parser(
        "record", help="run one claude/codex invocation and record it live for the companion",
        epilog=("Writer and correction runs must be explicit-model Claude runs that load the PR guard: "
                f"--settings {direct_run_recorder.RELEASE_SETTINGS}. Codex runs record as planner, reviewer, "
                "investigator or other. Investigator runs need --base-commit SHA (a commit of this project's "
                "repository) and a read-only argv: Codex `-s read-only`; Claude `--restricted --tools "
                "Read,Grep,Glob`, `--disallowedTools "
                f"{','.join(direct_run_recorder.CLAUDE_DENIED_TOOLS)}`, `--strict-mcp-config --mcp-config "
                "'{\"mcpServers\":{}}'`, `--settings '{\"disableAllHooks\":true}' --setting-sources ''`, "
                "no --add-dir. Configured git filter commands are refused."))
    rec.add_argument("--task-id", required=True)
    rec.add_argument("--role", required=True, choices=direct_run_recorder.ROLES,
                     help="writer = Implementer; correction = Correction")
    rec.add_argument("--run-id")
    rec.add_argument("--prior-result", help="previous result of the same resumed Claude session")
    rec.add_argument("--base-commit", help="investigator only (required): a commit SHA of the selected "
                     "project's repository, checked out as the run's clean temporary worktree outside this "
                     "checkout; never guessed from HEAD")
    rec.add_argument("wrapped", nargs=argparse.REMAINDER, metavar="-- COMMAND ...")

    appr = sub.add_parser("approval", help="request or decide a revision-bound human approval for one task")
    appr_sub = appr.add_subparsers(dest="action_cmd", required=True)
    req = appr_sub.add_parser("request", help="record a request and print the Approve / Request Changes / Defer offer")
    req.add_argument("task_id", help="the explicit existing task id")
    req.add_argument("--action", required=True, choices=("task_close", "workflow_complete", "commit", "merge", "publish"))
    req.add_argument("--gate", help="default: release for workflow_complete, else the action name")
    req.add_argument("--summary", required=True, help="completion summary the human is deciding on")
    req.add_argument("--evidence", action="append", default=[], help="verification evidence path or URL")
    req.add_argument("--content-ref", help="what exactly is bound (e.g. a diff digest or commit id)")
    req.add_argument("--resolves-blocker", action="store_true",
                     help="workflow_complete only: approving this gate is exactly what clears the ticket's blocker")
    dec = appr_sub.add_parser("decide", help="record the human's decision on one pending request")
    dec.add_argument("task_id")
    dec.add_argument("--request", help="request id (required when it would otherwise be ambiguous)")
    # task_execute is decided here as a permission only; a Start in the Companion requests it and its
    # Approve there continues that Start.
    dec.add_argument("--action", required=True,
                     choices=("task_close", "workflow_complete", "commit", "merge", "publish", "task_execute"))
    dec.add_argument("--gate", required=True)
    dec.add_argument("--binding", required=True, help="the binding token the offer showed")
    choice = dec.add_mutually_exclusive_group(required=True)
    choice.add_argument("--approve", action="store_true")
    choice.add_argument("--request-changes", action="store_true")
    choice.add_argument("--defer", action="store_true")
    dec.add_argument("--note", help="feedback (at most 1000 characters); required with --request-changes")
    exe = appr_sub.add_parser(
        "execute", help="after performing and verifying an approved commit/merge/publish, record its result",
        epilog="Records evidence only; nothing is executed. The approval itself is never evidence of success.")
    exe.add_argument("task_id")
    exe.add_argument("--request", required=True, help="the approved request id")
    exe.add_argument("--action", required=True, choices=("commit", "merge", "publish"))
    exe.add_argument("--binding", required=True, help="the approved request's binding token")
    outcome = exe.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--succeeded", action="store_true", help="performed and verified")
    outcome.add_argument("--failed", action="store_true")
    exe.add_argument("--result-ref", help="the result, e.g. the commit SHA (required with --succeeded)")
    exe.add_argument("--evidence", action="append", default=[], help="verification evidence path or URL")
    exe.add_argument("--note")
    show = appr_sub.add_parser("show", help="approval requests on one task and their current state")
    show.add_argument("task_id")
    for p in (req, dec, exe, show):
        p.add_argument("--json", action="store_true")
    for p in (req, dec, exe):
        p.add_argument("--by", default="conversation", help="who decided or asked (recorded on the ticket)")

    task = sub.add_parser("task", help="explicit task identity (follow-up relation, id resolution) and archive")
    task_sub = task.add_subparsers(dest="task_cmd", required=True)
    start = task_sub.add_parser("start", help="create or reuse a work card, optionally launch a command with its id")
    start.add_argument("--title", help="required for a new task; never used for deduplication")
    start.add_argument("--details", default="", help="the scope summary")
    definition_help = {"criterion": "an acceptance criterion the user stated (repeat); never invent one",
                       "in_scope": "an in-scope item (repeat; needs --details)",
                       "out_of_scope": "an out-of-scope item (repeat; needs --details)"}
    start.add_argument("--criterion", action="append", default=[], help=definition_help["criterion"])
    start.add_argument("--in-scope", action="append", default=[], help=definition_help["in_scope"])
    start.add_argument("--out-of-scope", action="append", default=[], help=definition_help["out_of_scope"])
    identity = start.add_mutually_exclusive_group()
    identity.add_argument("--task-id", help="continue an existing task (default: HARMONY_TASK_ID)")
    identity.add_argument("--new", action="store_true", help="separate problem: ignore inherited task/thread ids")
    start.add_argument("--source", choices=("codex", "terminal"),
                       help="default: codex when CODEX_THREAD_ID is set, otherwise terminal")
    start.add_argument("--external-id", help="stable work identity; codex defaults to CODEX_THREAD_ID")
    start.add_argument("--json", action="store_true",
                       help="print task_id, created and the compact checkpoint context as JSON; no wrapped command")
    start.add_argument("--known-context-version",
                       help="context_version you already hold; an unchanged context is then not repeated")
    start.add_argument("wrapped", nargs=argparse.REMAINDER, metavar="-- COMMAND ...")
    cp = task_sub.add_parser("checkpoint", help="read or update one task's compact handoff checkpoint")
    cp_sub = cp.add_subparsers(dest="checkpoint_cmd", required=True)
    cp_get = cp_sub.add_parser("get", help="compact continuation context (read-only; never creates a checkpoint)")
    cp_get.add_argument("--known-context-version", help="return only an unchanged envelope if this is current")
    cp_get.add_argument("--force", action="store_true", help="always return the full context")
    cp_up = cp_sub.add_parser("update", help="revision-checked handoff update; refused when stale")
    cp_up.add_argument("--expected-revision", type=int, required=True,
                       help="checkpoint revision you read (0 = none yet or revisionless)")
    cp_up.add_argument("--from", dest="source", help="handoff JSON file, or - for stdin")
    cp_up.add_argument("--phase")
    cp_up.add_argument("--next-action")
    cp_up.add_argument("--reset", action="store_true", help="replace the whole handoff; nothing carries over")
    for p in (cp_get, cp_up):
        p.add_argument("--task-id", required=True)
        p.add_argument("--json", action="store_true")
    branch = task_sub.add_parser("branch", help="a task's recorded branch, authorized checkpoints and closeout plan; "
                                                "never merges, deploys or force-pushes")
    branch_sub = branch.add_subparsers(dest="branch_cmd", required=True)
    br_direct = branch_sub.add_parser("adopt-direct", help="associate the current feature branch with direct task work; grants no commit permission")
    br_direct.add_argument("--by", default="conversation")
    br_status = branch_sub.add_parser("status", help="the recorded branch and whether the checkout could move (read-only)")
    br_check = branch_sub.add_parser("checkpoint", help="bind exact paths and content and request the commit approval; "
                                                        "commits nothing")
    br_check.add_argument("--path", action="append", required=True, help="a repository path to include (repeat)")
    br_check.add_argument("--message", required=True, help="one-line commit message")
    br_check.add_argument("--wip", action="store_true", help="human only: authorize an unfinished commit, labelled WIP "
                                                             "with its real review state, instead of requesting approval")
    br_check.add_argument("--by", help="who asks; with --wip, the human authorizing it")
    br_apply = branch_sub.add_parser("apply", help="make the one authorized checkpoint commit; refused if anything changed")
    br_apply.add_argument("--by", default="conversation")
    br_publish = branch_sub.add_parser("publish", help="request approval to push the branch's exact current tip; "
                                                       "pushes nothing")
    br_publish.add_argument("--by", default="conversation")
    br_rec = branch_sub.add_parser("reconcile", help="human only: record how a completed task's work is held when its "
                                                     "ledger cannot carry it (integrated, restored or deferred); "
                                                     "writes that task's ledger only, never a commit or ref")
    br_rec.add_argument("--state", required=True, choices=["integrated", "restored", "deferred"])
    br_rec.add_argument("--commit", help="the commit holding the work (integrated: in the base; restored: its source)")
    br_rec.add_argument("--into-task", help="restored: the task whose change restores it")
    br_rec.add_argument("--why", required=True, help="the reason, kept with the record")
    br_rec.add_argument("--by", required=True, help="the human recording it")
    br_audit = branch_sub.add_parser("audit", help="every completed task's work and how it is accounted for (read-only)")
    br_auth = branch_sub.add_parser("authorize-checkpoints",
                                    help="human only: standing authorization for reviewed scoped checkpoints of queued "
                                         "work, so tasks hand over without a commit approval each; no push or merge")
    br_auth.add_argument("--by", required=True, help="the human authorizing it")
    br_auth.add_argument("--task-id", action="append", help="cover only this task, even if the queue did not start its "
                                                            "workflow (repeat); default: workflows the queue "
                                                            "dispatches from now on")
    br_auth.add_argument("--revoke", action="store_true", help="end every standing authorization")
    br_auth.add_argument("--json", action="store_true")
    br_wrap = branch_sub.add_parser("wrap", help="end-of-day plan from the recorded branches and commits (read-only "
                                                 "unless --push); draft PRs are prepared, not created")
    br_wrap.add_argument("--push", action="store_true", help="push permitted task branches: fast-forward only, verified")
    br_wrap.add_argument("--authorized-by", help="the human who authorized this closeout's pushes")
    br_wrap.add_argument("--publish-approved-only", action="store_true",
                         help="push only branches whose exact tip holds a current publish approval")
    br_wrap.add_argument("--by", default="conversation")
    for p in (br_direct, br_status, br_check, br_apply, br_publish, br_rec):
        p.add_argument("--task-id", required=True)
    for p in (br_direct, br_status, br_check, br_apply, br_publish, br_wrap, br_rec, br_audit):
        p.add_argument("--json", action="store_true")
    ready = task_sub.add_parser("readiness", help="read-only check of what a paid run of the task needs "
                                                  "(exit 3 when not ready); never starts or calls a model")
    ready.add_argument("--task-id", required=True)
    ready.add_argument("--json", action="store_true")
    results = task_sub.add_parser("results", help="read-only account of this execution-queue session: finished and "
                                                  "unfinished tasks, validation, reviews and decisions needed")
    results.add_argument("--json", action="store_true")
    served = task_sub.add_parser("served", help="Verify served version: check, read only, that the approved local "
                                                "runtime runs and serves this task's reviewed UI result and renders "
                                                "at desktop and narrow widths, and record it (exit 3 when it fails). "
                                                "Activates, grants and starts nothing")
    served.add_argument("--task-id", required=True)
    served.add_argument("--json", action="store_true")
    policy = task_sub.add_parser("completion-policy", help="record an explicit user completion choice and reconcile existing proof; never dispatches")
    policy.add_argument("--task-id", required=True)
    policy.add_argument("--expected-revision", required=True, type=int)
    policy.add_argument("--human-acceptance", choices=("required", "automatic"), required=True)
    policy.add_argument("--note", required=True)
    policy.add_argument("--by", required=True)
    extend = task_sub.add_parser("extend-budget", help="record an explicitly authorized user increment; Continue activates it, no usage reset")
    extend.add_argument("--task-id", required=True)
    extend.add_argument("--additional-minutes", type=float, required=True)
    extend.add_argument("--authorization-ref", required=True)
    extend.add_argument("--execution-sha", required=True)
    extend.add_argument("--expected-revision", type=int, required=True)
    extend.add_argument("--note", required=True)
    extend.add_argument("--by", required=True)
    continuing = task_sub.add_parser("continue", help="prepare or reconcile the shared continuation operation; preparation never launches")
    continuing.add_argument("--task-id", required=True)
    continuing.add_argument("--additional-minutes", type=float)
    continuing.add_argument("--run-only", action="store_true", help="offer permission for this operation while other tasks stay paused")
    continuing.add_argument("--environment-resolution", help="JSON evidence-backed resolution of the exact unchanged environment hold; never a new execution approval")
    continuing.add_argument("--dispatch", action="store_true", help="reconcile and dispatch only an already approved operation")
    continuing.add_argument("--by", default="operator")
    continuing.add_argument("--json", action="store_true")
    recover = task_sub.add_parser("recover-validation", help="recover missing runtime evidence or a validation stop "
                                  "before the first independent review: validation and one independent "
                                  "read-only review under its own unchanged consent; no writer runs, no budget is "
                                  "refilled, nothing is approved. Idempotent by --request-id")
    recover.add_argument("--task-id", required=True)
    recover.add_argument("--request-id", required=True)
    recover.add_argument("--workflow-id", required=True, help="the exhausted workflow, e.g. 102-w3")
    recover.add_argument("--review-run-id", required=True, help="its last recorded review run")
    recover.add_argument("--review-sha256", required=True, help="review stream_sha256, or the validator evidence file SHA256")
    recovery_kind = recover.add_mutually_exclusive_group(required=True)
    recovery_kind.add_argument("--criterion", help="the unmet runtime criterion, as AC<n>")
    recovery_kind.add_argument("--before-review", action="store_true", help="the recorded validator stopped before any independent review")
    recover.add_argument("--check", action="append", required=True, help="a required live check or recorded failed source check (repeatable)")
    recover.add_argument("--dispatch", action="store_true", help="hand the claim to the activated runtime's worker")
    recover.add_argument("--by", default="operator")
    recover.add_argument("--json", action="store_true")
    adopt = task_sub.add_parser("adopt-implementation", help="name a reopened task's finished recorded writer run as "
                                "its next cycle's implement phase (request only; Start and a fresh approval follow)")
    adopt.add_argument("--task-id", required=True)
    adopt.add_argument("--request-id", required=True)
    adopt.add_argument("--run-id", required=True)
    adopt.add_argument("--expected-revision", required=True, type=int)
    adopt.add_argument("--by", default="operator")
    adopt.add_argument("--json", action="store_true")
    prep = task_sub.add_parser("prepare", help="propose, save or reject a task definition (scope and acceptance "
                                               "criteria); never starts work or grants execution")
    prep_sub = prep.add_subparsers(dest="prepare_cmd", required=True)
    pp = prep_sub.add_parser("propose", help="record an unreviewed proposal for a human to review")
    ps = prep_sub.add_parser("save", help="human: save a proposal (--proposal, optionally edited) or a definition")
    pr = prep_sub.add_parser("reject", help="human: decline an unreviewed proposal")
    pb = prep_sub.add_parser("brief", help="show what preparing needs, copying the brief's labelled Acceptance "
                                           "criteria list into an unreviewed proposal when there is one")
    for p in (pp, ps, pr, pb):
        p.add_argument("--task-id", required=True)
        p.add_argument("--expected-revision", type=int, required=True, help="board revision you read")
        p.add_argument("--json", action="store_true")
    for p in (pp, ps):
        p.add_argument("--details", help="the scope summary")
        p.add_argument("--criterion", action="append", default=[], help=definition_help["criterion"])
        p.add_argument("--in-scope", action="append", default=[], help=definition_help["in_scope"])
        p.add_argument("--out-of-scope", action="append", default=[], help=definition_help["out_of_scope"])
        p.add_argument("--from", dest="source", help="JSON file (or - for stdin) with scope and/or acceptance_criteria")
    pp.add_argument("--rationale", help="why, e.g. where the user stated these criteria")
    pp.add_argument("--by", default="nlh-agent", help="who proposes (recorded as unreviewed)")
    ps.add_argument("--proposal", help="the proposal id to accept; omit to save the definition given")
    ps.add_argument("--approve-clarification", action="store_true", help="human: explicitly approve this clarification under unchanged execution settings; requires --note")
    pr.add_argument("--proposal", required=True)
    for p in (ps, pr):
        p.add_argument("--note")
        p.add_argument("--by", default="conversation", help="the human who reviewed (recorded on the ticket)")
    listing = task_sub.add_parser("list", help="inspect existing tasks before starting or continuing work")
    listing.add_argument("--all", action="store_true", help="include DONE and archived tickets")
    listing.add_argument("--json", action="store_true")
    rel = task_sub.add_parser("relate", help="record that a task is a follow-up of an earlier one")
    rel.add_argument("task_id")
    relation = rel.add_mutually_exclusive_group(required=True)
    relation.add_argument("--follow-up-of")
    relation.add_argument("--depends-on", help="explicit execution prerequisite; prose references are historical only")
    rel.add_argument("--note")
    rel.add_argument("--by", default="nlh-cli")
    remove = task_sub.add_parser("remove-dependency", help="remove an explicit prerequisite with a revision check; grants nothing")
    remove.add_argument("task_id")
    remove.add_argument("--depends-on", required=True)
    remove.add_argument("--expected-revision", required=True, type=int)
    remove.add_argument("--note")
    remove.add_argument("--by", default="nlh-cli")
    res = task_sub.add_parser("resolve", help="confirm an explicit task id; with none, list tasks and ask")
    res.add_argument("--task-id")
    for name, text in (("archive", "hide a DONE task in the board's Archived view (visibility only)"),
                       ("restore", "show an archived task on the board again")):
        vis = task_sub.add_parser(name, help=text)
        vis.add_argument("task_id")
        vis.add_argument("--expected-revision", type=int, help="board revision you saw (default: the current one)")
        vis.add_argument("--by", default="nlh-cli")
    can = task_sub.add_parser("cancel", help="cancel a task: stops further phases; never force-stops a running one")
    can.add_argument("task_id")
    can.add_argument("--expected-revision", type=int, required=True, help="board revision you saw")
    can.add_argument("--request-id", help="idempotency key (8-80 letters, digits, - or _); default: a new one")
    can.add_argument("--reason")
    can.add_argument("--by", default="nlh-cli")
    can.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "codex":
            return cmd_codex(args)
        if args.command == "doctor":
            return cmd_doctor(args)
        if args.command == "skill":
            return cmd_skill(args)
        if args.command == "claude":
            from . import claude_sensor, claude_tracking
            if args.action == "uninstall":
                try:
                    setup = claude_sensor.uninstall()
                except (OSError, ValueError) as exc:
                    raise ConfigError("Harmony sensor uninstall could not update its local setup state") from exc
                if setup["state"] != "removed":
                    raise ConfigError(f"Harmony sensor: {setup['reason']}")
                print("Harmony telemetry plugin removed. New Claude sessions use the existing fallback.")
                return 0
            try:
                path = claude_tracking.install()
            except (OSError, ValueError) as exc:
                raise ConfigError(f"Claude Code tracking: {exc}") from exc
            print(f"Harmony tracking hooks installed in {path}.")
            setup = claude_sensor.install()
            if setup["state"] == "installed":
                print("Harmony telemetry plugin installed. Open a new Claude Code session.")
            else:
                print(f"Harmony sensor: {setup['reason']}. Transcript tracking remains available.", file=sys.stderr)
            return 0
        project = resolve_project(args.project, args.config)
        if args.command == "setup":
            from . import onboarding
            try:
                state = (onboarding.begin_workflow(project, args.task_id) if args.setup_cmd == "begin"
                         else onboarding.verify_workflow(project, args.run_id,
                              args.check[1:] if args.check[:1] == ["--"] else args.check))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                raise ConfigError(f"setup: {exc}") from exc
            print(json.dumps(state))
            return 0
        if args.command == "companion":
            return cmd_companion(project, args)
        if args.command == "record":
            return cmd_record(project, args)
        if args.command == "approval":
            return cmd_approval(project, args)
        if args.command == "task":
            return cmd_task(project, args)
        if args.command in ("follow", "watch"):
            from . import task_follow
            return task_follow.follow(project, task_id=args.task_id, backlog=args.backlog, once=args.once,
                                      color=False if args.no_color else None)
        return cmd_inspect(project, args)
    except ConfigError as exc:
        print(f"nlh: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

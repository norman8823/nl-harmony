"""Claude Code hooks for direct task and usage tracking."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
import urllib.request
import urllib.error
import uuid

from .codex_bridge import _private_dir, active_companions, companion_request, registry_dir
from . import claude_sensor


EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")
COUNTERS = ("uncached_input", "cache_creation_input", "cached_input", "output")
HOOK_MODULE = "harmony.claude_tracking"
HOOK_STATUS = "Updating Harmony"
EXISTING_TASK = re.compile(r"^Harmony task #?([0-9]+)\s*:", re.IGNORECASE)
NEW_TASK = re.compile(r"^Harmony new task:\s*([^\r\n]+)", re.IGNORECASE)


def _ours(hook: object) -> bool:
    return (isinstance(hook, dict) and hook.get("type") == "command"
            and HOOK_MODULE in str(hook.get("command", "")) and hook.get("statusMessage") == HOOK_STATUS)


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def _has_hooks(path: Path) -> bool:
    try:
        hooks = json.loads(path.read_text(encoding="utf-8")).get("hooks", {})
        return all(any(_ours(hook) for group in hooks.get(event, []) for hook in group.get("hooks", []))
                   for event in EVENTS)
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def is_installed(project: Path | None = None) -> bool:
    return _has_hooks(_claude_home() / "settings.json") or (
        project is not None and _has_hooks(project / ".claude" / "settings.local.json"))


def install(project: Path | None = None, workflow: Path | None = None) -> Path:
    """Add only Harmony's hooks, with user settings as the default scope."""
    if project is None:
        path = _claude_home() / "settings.json"
        backup_dir = path.parent / "harmony-backups"
    else:
        project = project.resolve()
        path = project / ".claude" / "settings.local.json"
        backup_dir = (workflow or project / ".workflow") / "local-settings-backups"
    original = path.read_text(encoding="utf-8") if path.exists() else "{}"
    settings = json.loads(original)
    if not isinstance(settings, dict):
        raise ValueError("Claude Code settings must be a JSON object")
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Claude Code hooks must be a JSON object")
    package_root = str(Path(__file__).resolve().parents[1])
    project_arg = str(project) if project is not None else None
    entrypoint = (f"import sys; sys.path.insert(0, {package_root!r}); "
                  f"from {HOOK_MODULE} import main; main({project_arg!r})")
    command = shlex.join([sys.executable, "-B", "-P", "-c", entrypoint])
    for event in EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"Claude Code {event} hooks must be a list")
        for group in groups[:]:
            commands = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(commands, list):
                raise ValueError(f"Invalid Claude Code {event} hook group")
            retained = [hook for hook in commands if not _ours(hook)]
            if len(retained) != len(commands):
                if retained:
                    group["hooks"] = retained
                else:
                    groups.remove(group)
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 5,
                                  "statusMessage": HOOK_STATUS}]})
    updated = json.dumps(settings, indent=2) + "\n"
    if updated != original:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".harmony-claude-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(updated)
        try:
            if path.exists():
                if path.is_symlink() or path.read_text(encoding="utf-8") != original:
                    raise ValueError("Claude Code settings changed during installation")
                backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                backup_path = backup_dir / f"claude-settings-{uuid.uuid4().hex}.json"
                with open(backup_path, "x", encoding="utf-8",
                          opener=lambda name, flags: os.open(name, flags, 0o600)) as backup:
                    backup.write(original)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def _session_usage(path: object, *, health=None) -> list[int] | None:
    spec = importlib.util.spec_from_file_location(
        "harmony_claude_statusline", Path(__file__).with_name("direct-workflow") / "statusline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.session_usage(path, health=health)


def project_root(cwd: Path) -> Path:
    return next((directory for directory in (cwd, *cwd.parents)
                 if (directory / ".git").exists() or (directory / "harmony.json").is_file()), cwd)


def _select_board(cwd: Path, session: str, boards: list[dict]) -> dict | None:
    """Prefer a matching project, otherwise use the only open board. Keep resumed sessions on their board."""
    if not boards:
        return None
    directory = registry_dir().parent / "claude-sessions"
    _private_dir(directory.parent)
    _private_dir(directory)
    pin = directory / f"{session}.json"
    try:
        workflow = json.loads(pin.read_text(encoding="utf-8"))
    except FileNotFoundError:
        matches = [board for board in boards if cwd.is_relative_to(Path(board["project"]))]
        if matches:
            depth = max(len(Path(board["project"]).parts) for board in matches)
            matches = [board for board in matches if len(Path(board["project"]).parts) == depth]
        elif cwd != Path.home().resolve() and cwd != cwd.parent:
            matches = boards
        if len(matches) != 1:
            return None
        workflow = matches[0]["workflow_dir"]
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory) as out:
            json.dump(workflow, out)
            out.flush()
            try:
                os.link(out.name, pin)
            except FileExistsError:
                workflow = json.loads(pin.read_text(encoding="utf-8"))
    return next((board for board in boards if board["workflow_dir"] == workflow), None)


def _send(payload: dict, project: Path | None) -> dict | None:
    if os.environ.get("HARMONY_RECORDING_RUN") or os.environ.get("HARMONY_ORCHESTRATION_QUEUE") or payload.get("agent_id"):
        return
    event = payload.get("hook_event_name")
    if event not in EVENTS:
        return
    starting = event == "SessionStart"
    if starting and payload.get("source") == "compact":
        return
    unavailable = {"systemMessage": "Harmony not connected. Open Companion and check which boards are running."}
    prompt = payload.get("prompt", "") if event == "UserPromptSubmit" else ""
    task = EXISTING_TASK.match(prompt.lstrip())
    new_task = NEW_TASK.match(prompt.lstrip())
    explicit = task is not None or new_task is not None
    session = str(uuid.UUID(payload["session_id"]))
    cwd = Path(payload["cwd"]).resolve()
    if project is not None:
        # An upgraded user hook owns the session, even in a project with the older hook.
        if is_installed() or not cwd.is_relative_to(project):
            return
        boards = [board for board in active_companions() if Path(board["project"]) == project]
        board = boards[0] if len(boards) == 1 else None
    else:
        board = _select_board(cwd, session, active_companions())
    if board is None:
        if starting:
            return unavailable
        return {"decision": "block", "reason": "Open this project's Companion before selecting a Harmony task."} if explicit else None
    observed = time.time_ns()
    health = {}
    sensor = claude_sensor.Collector().sample(session) if not starting else {}
    usage = None if starting or sensor.get("value") is not None else _session_usage(payload.get("transcript_path"), health=health)
    data = {"instance": board["instance"], "session": session, "event": event, "cwd": str(cwd),
            "observed": observed, "usage": usage, "task_id": os.environ.get("HARMONY_TASK_ID")}
    if "unreadable" in health:
        data["unreadable_transcript"] = health["unreadable"]
    if project is None:
        data["user_hook"] = True
    if task:
        data["select_task"] = task[1]
    elif new_task:
        data["new_task"] = new_task[1].strip()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        request = companion_request(board, "/api/claude-tracking", data=json.dumps(data).encode())
        with opener.open(request, timeout=1.5) as reply:
            result = json.loads(reply.read(16384))
    except urllib.error.HTTPError as error:
        if starting:
            return unavailable
        if explicit:
            result = json.loads(error.read(16384))
            return {"decision": "block", "reason": result.get("error") or "Harmony could not select the task."}
        return None
    except OSError:
        if starting:
            return unavailable
        return {"decision": "block", "reason": "Harmony could not confirm the task switch."} if explicit else None
    if starting:
        if result.get("connected") is True:
            return {"systemMessage": "Harmony connected"}
        if result.get("reason") == "project_off":
            return {"systemMessage": "Harmony is Off for this repository. Choose Track only or Managed in Companion Settings."}
        if result.get("reason") == "provider_selection":
            return {"systemMessage": "Harmony tracking is off. Select only Claude Code in Companion Setup."}
        return unavailable
    if explicit:
        task_id = result.get("task_id")
        if task_id is None:
            return {"decision": "block", "reason": "Choose Track only or Managed for this repository in Settings."}
        return {"systemMessage": f"Harmony is tracking this work on task #{task_id}."}
    if event == "UserPromptSubmit" and result.get("reason") in ("task_selection_required", "task_cancelled"):
        return {"systemMessage": "Use Harmony intake to link this problem to an existing task or create a titled task from the user's request. Session tracking does not create task cards. A cancelled task stays cancelled."}
    return None


def main(project: str | None = None) -> None:
    try:
        payload = json.loads(sys.stdin.buffer.read(1 << 20))
        if isinstance(payload, dict):
            result = _send(payload, Path(project) if project is not None else None)
            if result:
                print(json.dumps(result))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Ordinary prompts still work when tracking is unavailable.
        pass

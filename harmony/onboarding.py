"""Read-only setup readiness checks shared by `nlh doctor` and Companion."""
from __future__ import annotations

import os
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from . import codex_bridge


SKILL_SOURCE = Path(__file__).resolve().parent / "skills" / "harmony-setup" / "SKILL.md"
# Stock manifest shipped before diagnostic scope and executable selection were clarified.
PREVIOUS_SKILL_SHA256 = "2143190a7726afb213e68bda592c111447e0f82ef84bd8563966cdb3baa4db2f"
STOCK_SKILL_HASHES = {PREVIOUS_SKILL_SHA256, "714aa7049c6271142c921cf992c7c14c8363425bb2a66a40bacf56d945c195c8",
                      "b4a4a8667ad8ad0f3ab7405e7271fd2410e117b38400a3295700497384d35fb2"}


def codex_home(value: Path | None = None) -> Path:
    return (value or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))).expanduser()


def skill_destination(home: Path) -> Path:
    return home / "skills" / "harmony-setup" / "SKILL.md"


def _skill_manifest_valid(contents: bytes) -> bool:
    try:
        lines = contents.decode("utf-8").splitlines()
        if not lines or lines[0] != "---":
            return False
        end = lines.index("---", 1)
    except (UnicodeError, ValueError):
        return False
    fields = dict(line.split(":", 1) for line in lines[1:end] if ":" in line)
    return (fields.get("name", "").strip().strip("\"'") == "harmony-setup"
            and bool(fields.get("description", "").strip()))


def _authentication(provider: str, executable: str | None) -> dict:
    """Run status commands only, returning a small allowlist of nonsecret fields."""
    result = {"state": "unknown", "scope": "current_process"}
    if executable is None:
        return {**result, "detail": "CLI unavailable; authentication was not checked"}
    command = [executable, "auth", "status", "--json"] if provider == "claude" else [executable, "login", "status"]
    try:
        completed = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        if provider == "claude":
            status = json.loads(completed.stdout)
            logged_in = status.get("loggedIn") if isinstance(status, dict) else None
            if logged_in is True and completed.returncode == 0:
                return {**result, "state": "authenticated", "method": status.get("authMethod"),
                        "subscription": status.get("subscriptionType"), "detail": "Claude reports an authenticated session"}
            if logged_in is not False:
                return {**result, "detail": "Claude authentication status was not recognized"}
        else:
            output = completed.stdout + "\n" + completed.stderr
            if completed.returncode == 0 and re.search(r"(?m)^Logged in using (ChatGPT|.*API key)", output):
                return {**result, "state": "authenticated", "detail": "Codex reports an authenticated session"}
            if not re.search(r"(?mi)^Not logged in\b", output):
                return {**result, "detail": "Codex authentication status was not recognized"}
        restricted = bool(os.environ.get("CODEX_SANDBOX") or os.environ.get("APP_SANDBOX_CONTAINER_ID"))
        return {**result, "state": "unknown" if restricted else "not_authenticated",
                "detail": "No login was visible to this process. Verify in a normal terminal; sandbox credential access can differ."}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {**result, "detail": "Authentication status unavailable; verify in a normal terminal"}


def readiness_report(home: Path | None = None, *, check_auth: bool = False) -> dict:
    """Inspect local prerequisites without launching agents or changing files."""
    home = codex_home(home)
    checks = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"id": name, "ok": bool(ok), "detail": detail})

    codex = shutil.which("codex")
    claude = shutil.which("claude")
    add("codex", codex is not None, f"Codex CLI found at {codex}" if codex else "Codex CLI not found on PATH")
    add("claude", claude is not None, f"Claude Code found at {claude}" if claude else "Claude Code not found on PATH")
    try:
        hook_ready = codex_bridge.is_installed(home)
        hook_detail = ("Codex prompt hook and harmony_local MCP server are configured (live execution not verified)"
                       if hook_ready else "Run `nlh codex install` to configure the Codex connection")
    except (OSError, ValueError) as exc:
        hook_ready, hook_detail = False, f"Cannot read Codex connection settings: {exc}"
    add("codex_connection", hook_ready, hook_detail)
    skill = skill_destination(home)
    try:
        installed = skill.read_bytes() if skill.is_file() else b""
        skill_ready = _skill_manifest_valid(installed)
        update_available = skill_ready and installed != SKILL_SOURCE.read_bytes()
    except OSError:
        skill_ready = False
        update_available = False
    add("harmony_setup_skill", skill_ready,
        f"`$harmony-setup` is installed at {skill.parent}" + (" (bundled update available)" if update_available else "") if skill_ready
        else "Run `nlh skill install` to install the bundled $harmony-setup skill")
    checks[-1]["update_available"] = update_available
    authentication = {provider: _authentication(provider, executable) if check_auth else
                      {"state": "not_checked", "detail": "Use --check-auth for read-only CLI authentication checks"}
                      for provider, executable in (("codex", codex), ("claude", claude))}
    return {"ok": all(item["ok"] for item in checks), "ready": all(item["ok"] for item in checks),
            "readiness_scope": "local_setup", "checks": checks, "authentication": authentication,
            "execution": {"state": "not_verified", "verified": False,
                          "detail": "Multi-agent execution is not verified by setup checks. Review recorded task runs separately."}}


def install_skill(home: Path | None = None) -> Path:
    """Install the bundled skill idempotently, preserving unrelated user skills."""
    destination = skill_destination(codex_home(home))
    if not SKILL_SOURCE.is_file():
        raise OSError(f"bundled Harmony setup skill is missing: {SKILL_SOURCE}")
    contents = SKILL_SOURCE.read_bytes()
    previous = None
    if destination.exists():
        if destination.is_symlink() or not destination.is_file():
            raise ValueError(f"refusing to replace non-file skill destination: {destination}")
        previous = destination.read_bytes()
        if previous == contents:
            return destination
        previous_hash = hashlib.sha256(previous).hexdigest()
        if previous_hash not in STOCK_SKILL_HASHES:
            raise ValueError(f"a different harmony-setup skill already exists at {destination}; preserved it")
        backup = destination.with_name(f"SKILL.md.harmony-backup-{previous_hash[:12]}")
        if not backup.exists():
            with backup.open("xb") as stream:
                stream.write(previous)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
    try:
        with temporary.open("xb") as stream:
            stream.write(contents)
        # A concurrent installer or user may create the destination after the
        # first check. Linking is exclusive; unlike replace(), it cannot clobber it.
        if previous is None:
            os.link(temporary, destination)
        else:
            if destination.is_symlink() or destination.read_bytes() != previous:
                raise ValueError(f"skill changed during installation at {destination}; preserved it")
            os.replace(temporary, destination)
    except FileExistsError:
        raise ValueError(f"a skill appeared at {destination} during installation; preserved it") from None
    finally:
        temporary.unlink(missing_ok=True)
    return destination


# Onboarding is separate from task/run history. Only this module writes its marker.
def read_state(workflow: Path) -> dict:
    try:
        value = json.loads((workflow / "onboarding.json").read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(workflow: Path, changes: dict, *, expected_workflow: dict | None = None,
               first_launch: bool = False) -> dict:
    import fcntl
    import uuid
    workflow.mkdir(parents=True, exist_ok=True)
    # Skip and CLI verification can save concurrently; merge under the same lock.
    with (workflow / ".onboarding.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if first_launch and (workflow / "onboarding.json").exists():
            raise FileExistsError("first launch already handled")
        state = read_state(workflow)
        if expected_workflow is not None and state.get("workflow") != expected_workflow:
            raise ValueError("setup changed during verification; reassess the current workflow")
        state.update(changes)
        path = workflow / "onboarding.json"
        temporary = workflow / f".onboarding-{uuid.uuid4().hex}.tmp"
        try:
            temporary.write_text(json.dumps(state, indent=2) + "\n")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return state


def _binding(root: Path) -> str:
    """A copied marker or changed connection cannot verify a new installation."""
    home = codex_home()
    values = [str(root.resolve()), str(home.resolve())]
    for path in (home / "config.toml", home / "hooks.json", root / "harmony.json"):
        values.append(hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "")
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def begin_workflow(project: dict, task_id: str) -> dict:
    import time
    import run_observability
    if not re.fullmatch(r"[1-9][0-9]*", task_id) or not (project["workflow_dir"] / "tickets" / f"{task_id}.json").is_file():
        raise ValueError("select an existing task for this setup workflow")
    existing = list(run_observability.iter_record_paths(project["runs_dir"]))
    return save_state(project["workflow_dir"], {"workflow": {
        "state": "in_progress", "task_id": task_id, "started_at": time.time(),
        "binding": _binding(project["root"]),
        "excluded_records": [str(path.resolve()) for path in existing]}})


def verify_workflow(project: dict, run_ids: list[str], check: list[str]) -> dict:
    """Validate recorder evidence and independently execute the requested local check."""
    import time
    import run_observability
    import direct_run_recorder
    from datetime import datetime
    state = read_state(project["workflow_dir"]).get("workflow", {})
    if not isinstance(state, dict) or state.get("state") != "in_progress" or state.get("binding") != _binding(project["root"]):
        raise ValueError("begin setup for the current installation before verifying")
    if len(run_ids) != 3 or len(set(run_ids)) != 3 or not check:
        raise ValueError("select three distinct planner/implementer/reviewer runs and a local verification command")
    records, _ = run_observability.load_task_records(project["runs_dir"], state["task_id"])
    selected = []
    evidence = []
    for run_id in run_ids:
        record = next((r for r in records if r.get("run_id") == run_id), None)
        if record is None:
            raise ValueError(f"completed task run not found: {run_id}")
        path = Path(record["_path"]).resolve()
        try:
            started = datetime.fromisoformat(record["started_at"].replace("Z", "+00:00")).timestamp()
            ended = datetime.fromisoformat(record["ended_at"].replace("Z", "+00:00")).timestamp()
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"run start time missing: {run_id}") from None
        if started < state["started_at"] or ended < started:
            raise ValueError(f"run is historical: {run_id}")
        outcome = record.get("outcome", {})
        if (str(path) in state["excluded_records"] or path.stat().st_mtime < state["started_at"]
                or outcome.get("cli", {}).get("value") != "success"
                or outcome.get("cli", {}).get("exit_code") != 0):
            raise ValueError(f"run is historical or unsuccessful: {run_id}")
        stream = Path(record.get("stream_path") or "")
        if not stream.is_absolute():
            stream = project["root"] / stream
        events = [json.loads(line) for line in stream.read_text().splitlines() if line.strip()]
        if not events or not all(isinstance(event, dict) for event in events) or any(event.get("permission_denials") for event in events):
            raise ValueError(f"missing stream evidence or denied permissions: {run_id}")
        rebuilt = direct_run_recorder.build_record(
            task_id=state["task_id"], run_id=run_id, role=record["role"],
            model_requested=None, events=events, exit_code=0, wall_duration_ms=None,
            started_at=record.get("started_at"), ended_at=record.get("ended_at"),
            argv=record.get("argv"), stream_path=str(stream), api_key_env_present=None,
            provider=record.get("provider"))
        if (rebuilt["outcome"]["cli"]["value"] != "success" or
                (record.get("provider") == "codex" and
                 rebuilt.get("session_id", {}).get("value") != record.get("session_id", {}).get("value"))):
            raise ValueError(f"stream does not establish successful execution: {run_id}")
        role_group = {"writer", "correction"} if record.get("role") in {"writer", "correction"} else {record.get("role")}
        later = [r for r in records if r.get("role") in role_group
                 and (r.get("started_at") or "") > record["started_at"]]
        if later:
            raise ValueError(f"a newer {record['role']} run requires reassessment")
        selected.append(record)
        evidence.extend({"path": str(p), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                        for p in (path, stream))
    roles = {(r.get("role"), r.get("provider")) for r in selected}
    if not ({("planner", "codex"), ("reviewer", "codex")} <= roles
            and any((role, "claude") in roles for role in ("writer", "correction"))):
        raise ValueError("require a Codex planner, Claude implementer and independent Codex reviewer")
    reviewer = next(r for r in selected if r["role"] == "reviewer")
    planner = next(r for r in selected if r["role"] == "planner")
    if (not reviewer.get("session_id", {}).get("value") or
            reviewer.get("session_id", {}).get("value") == planner.get("session_id", {}).get("value")):
        raise ValueError("review requires an independent recorded Codex session")
    if reviewer["outcome"].get("review", {}).get("value") != "pass":
        raise ValueError("recorded independent review must pass")
    ordered = sorted(selected, key=lambda r: r.get("started_at") or "")
    if [r["role"] for r in ordered] not in (["planner", "writer", "reviewer"], ["planner", "correction", "reviewer"]):
        raise ValueError("review must follow implementation and planning")
    if any(datetime.fromisoformat(a["ended_at"].replace("Z", "+00:00")) >
           datetime.fromisoformat(b["started_at"].replace("Z", "+00:00"))
           for a, b in zip(ordered, ordered[1:])):
        raise ValueError("each role must finish before the next starts")
    result = subprocess.run(check, cwd=project["root"], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=300)
    if result.returncode != 0:
        raise ValueError("local verification command failed; setup remains in progress")
    return save_state(project["workflow_dir"], {"workflow": {**state, "state": "verified",
        "verified_at": time.time(), "run_ids": run_ids, "evidence": evidence,
        "check": {"argv": check, "exit_code": 0,
                  "output_sha256": hashlib.sha256(result.stdout + result.stderr).hexdigest()}}}, expected_workflow=state)


def workflow_status(root: Path, workflow: Path, ready: bool) -> dict:
    saved = read_state(workflow)
    marker = saved.get("workflow")
    marker = marker if isinstance(marker, dict) else {}
    try:
        valid_binding = marker.get("binding") == _binding(root)
    except OSError:
        valid_binding = False
    verified = (valid_binding and marker.get("state") == "verified" and bool(marker.get("evidence"))
                and isinstance(marker.get("run_ids"), list) and len(marker["run_ids"]) == 3
                and isinstance(marker.get("check"), dict) and marker["check"].get("exit_code") == 0)
    if verified:
        try:
            verified = all(hashlib.sha256(Path(e["path"]).read_bytes()).hexdigest() == e["sha256"]
                           for e in marker["evidence"])
        except (OSError, KeyError, TypeError):
            verified = False
    status = "workflow_verified" if verified else "setup_in_progress" if valid_binding else "prerequisites_ready" if ready else "prerequisites_missing"
    return {"dismissed": saved.get("dismissed") is True, "setup_status": status,
            "workflow": {"verified": bool(verified), "task_id": marker.get("task_id"),
                         "verified_at": marker.get("verified_at") if verified else None}}

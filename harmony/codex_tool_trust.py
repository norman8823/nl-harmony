"""Explicit, reversible per-tool Codex consent. No global policy or MCP annotations are changed."""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
import uuid

TOOLS = ("start_task", "update_task_checkpoint")
TERMS = ("Persistently allow only harmony_local.start_task (create/reuse task records) and "
         "harmony_local.update_task_checkpoint (revision-checked handoff writes) in Codex. "
         "These remain write operations. This grants no model execution, budget, commit, merge or publication. "
         "Other tool policies stay unchanged. Reopen Codex sessions after changing this preference; revoke here at any time.")


def home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def _read(root: Path):
    path = root / "config.toml"
    if path.is_symlink():
        raise ValueError("Codex config is a symlink; use Codex's own tool settings")
    raw = path.read_text() if path.exists() else ""
    return path, raw, tomllib.loads(raw)


def view(root: Path | None = None) -> dict:
    root = root or home()
    path, raw, config = _read(root)
    server = config.get("mcp_servers", {}).get("harmony_local", {})
    modes = {tool: server.get("tools", {}).get(tool, {}).get("approval_mode") for tool in TOOLS}
    return {"path": str(path), "revision": hashlib.sha256(raw.encode()).hexdigest(), "terms": TERMS,
            "configured": bool(server), "modes": modes, "allowed": all(v == "approve" for v in modes.values()),
            "restart_required": True, "live_prompt_verification": "not established by configuration inspection"}


def _edit(raw: str, tool: str, mode: str) -> str:
    header = "mcp_servers.harmony_local.tools." + tool
    pattern = re.compile(r"(?m)^\[" + re.escape(header) + r"\]\s*(?:#.*)?$")
    matches = list(pattern.finditer(raw))
    if not matches:
        return raw.rstrip() + f'\n\n[{header}]\napproval_mode = "{mode}"\n'
    start = matches[0].end()
    following = re.search(r"(?m)^\[", raw[start:])
    end = start + following.start() if following else len(raw)
    section = raw[start:end]
    field = re.compile(r"(?m)^approval_mode\s*=.*$")
    section = field.sub(f'approval_mode = "{mode}"', section) if field.search(section) else section.rstrip() + f'\napproval_mode = "{mode}"\n'
    return raw[:start] + section + raw[end:]


def _without_modes(config):
    result = copy.deepcopy(config)
    tools = result.get("mcp_servers", {}).get("harmony_local", {}).get("tools", {})
    for tool in TOOLS:
        if tool in tools:
            tools[tool].pop("approval_mode", None)
            if not tools[tool]:
                tools.pop(tool)
    if not tools:
        result.get("mcp_servers", {}).get("harmony_local", {}).pop("tools", None)
    return result


def validate_client() -> dict:
    """The installed client's strict parser, not a string test. Starts no session or model."""
    binary = shutil.which("codex")
    if not binary:
        raise ValueError("Install Codex before enabling persistent local tool consent")
    with tempfile.TemporaryDirectory(prefix="harmony-codex-trust-") as folder:
        config = '[mcp_servers.harmony_local]\ncommand = "python3"\nargs = ["-m", "harmony.local_mcp"]\n'
        for tool in TOOLS:
            config = _edit(config, tool, "approve")
        Path(folder, "config.toml").write_text(config)
        env = {**os.environ, "CODEX_HOME": folder}
        result = subprocess.run([binary, "app-server", "--strict-config", "--print-startup-config"],
                                env=env, capture_output=True, text=True, timeout=20)
        if result.returncode:
            raise ValueError("Installed Codex rejected per-tool consent; no settings changed: " + result.stderr[-500:])
        version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
        return {"version": version.stdout.strip(), "strict_parser": "passed", "live_prompt_test": "pending"}


def update(*, allow: bool, expected_revision: str, root: Path | None = None) -> dict:
    if type(allow) is not bool:
        raise ValueError("allow must be true or false")
    root = root or home()
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".harmony-tool-consent.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path, raw, config = _read(root)
        if hashlib.sha256(raw.encode()).hexdigest() != expected_revision:
            raise ValueError("Codex configuration changed; reload Settings and review the current consent")
        server = config.get("mcp_servers", {}).get("harmony_local", {})
        if not server and not allow:
            return {**view(root), "client": {"revoked": True}}
        if allow and (server.get("args") != ["-m", "harmony.local_mcp"] or not isinstance(server.get("command"), str)
                or server.get("url") or server.get("enabled", True) is not True):
            raise ValueError("Configure the local harmony_local adapter first; no settings changed")
        from harmony import codex_bridge
        if allow and not codex_bridge.is_installed(root):
            raise ValueError("The installed local Harmony adapter identity is not verified (interpreter, environment, working directory or hook differs); no settings changed")
        client = validate_client() if allow else {"revoked": True, "live_prompt_test": "pending"}
        updated = raw
        for tool in TOOLS:
            updated = _edit(updated, tool, "approve" if allow else "prompt")
        parsed = tomllib.loads(updated)
        if _without_modes(parsed) != _without_modes(config):
            raise ValueError("Unsupported Codex configuration layout; use Codex tool settings instead")
        if updated != raw:
            # Compare again immediately before replacement. Back up the exact
            # original, including unrelated settings, without returning its contents.
            if path.read_text() != raw:
                raise ValueError("Codex configuration changed during consent; reload and retry")
            backup = path.with_name("config.toml.harmony-consent-" + uuid.uuid4().hex)
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(raw)
            fd, temporary = tempfile.mkstemp(dir=root, prefix=".harmony-tool-consent-")
            try:
                with os.fdopen(fd, "w") as stream:
                    stream.write(updated); stream.flush(); os.fsync(stream.fileno())
                if path.is_symlink() or path.read_text() != raw:
                    raise ValueError("Codex configuration changed during consent; reload and retry")
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return {**view(root), "client": client}

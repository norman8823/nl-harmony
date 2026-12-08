"""Read the bundled Claude mod's local counter-only journal."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import observability_freshness as freshness
from .codex_bridge import _private_dir


SOURCE = "Claude Code Harmony sensor"
SESSION = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\Z")
MINIMUM_VERSION = (2, 1, 335)
MAX_BYTES = 512 * 1024  # One segment may carry a full heartbeat and a full event.
MAX_SESSIONS = 96
COUNTERS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
MARKETPLACE = Path(__file__).with_name("claude-marketplace")
PLUGIN = "harmony-telemetry@harmony-local"
SETUP_MESSAGES = {
    "installed": None,
    "removed": "removed with nlh claude uninstall",
    "missing": "Claude Code is unavailable",
    "old": "requires Claude Code 2.1.335 or newer",
    "disabled": "Claude Code plugins or hooks are disabled",
    "failed": "Claude Code could not install the bundled plugin",
    "timeout": "Claude Code plugin setup timed out",
    "uninstall_failed": "Claude Code could not remove the bundled plugin",
}


def directory() -> Path:
    return Path.home() / ".harmony" / "telemetry" / "claude"


def cli_version(executable=None):
    executable = executable or shutil.which("claude")
    if not executable:
        return None
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=3, check=True)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    match = re.match(r"(\d+)\.(\d+)\.(\d+)\b", result.stdout.strip())
    return tuple(map(int, match.groups())) if match else None


def _claude_home():
    from .claude_tracking import _claude_home as configured_home
    return configured_home()


def _setup_path():
    return directory().parents[1] / "claude-sensor-setup.json"


def setup_status():
    try:
        path = _setup_path()
        if not private(path.parent.lstat(), regular=False):
            return {}
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not private(os.fstat(handle.fileno()), regular=True):
                return {}
            state = json.loads(handle.read(4096)).get("state")
        return {"state": state, "reason": SETUP_MESSAGES[state]} if state in SETUP_MESSAGES else {}
    except (OSError, TypeError, ValueError, AttributeError):
        return {}


@contextmanager
def _setup_lock():
    path = _setup_path()
    _private_dir(path.parent)
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as handle:
        if not private(os.fstat(handle.fileno()), regular=True):
            raise ValueError("Claude sensor setup lock is not owner-only")
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield path


def _save_setup(path, state):
    from .task_execution import store
    store._replace_atomically(path, {"state": state})
    return {"state": state, "reason": SETUP_MESSAGES[state]}


def _plugin_command(executable, *args):
    result = subprocess.run([executable, "plugin", *args, "--json"], cwd=Path.home(),
                            capture_output=True, text=True, timeout=8, check=True)
    return json.loads(result.stdout)


def _installed_plugin(executable):
    plugins = _plugin_command(executable, "list")
    if not isinstance(plugins, list):
        raise ValueError("Unrecognized Claude plugin inventory")
    return next((row for row in plugins if isinstance(row, dict) and row.get("id") == PLUGIN
                 and row.get("scope") == "user"), None)


def _plugins_disabled():
    managed = (Path("/Library/Application Support/ClaudeCode/managed-settings.json")
               if sys.platform == "darwin" else Path("/etc/claude-code/managed-settings.json"))
    for path in (managed, _claude_home() / "settings.json"):
        try:
            settings = json.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        if settings.get("disableAllHooks") is True or (settings.get("enabledPlugins") or {}).get(PLUGIN) is False:
            return True
    return False


def _copy_marketplace():
    root = directory()
    for parent in (root.parents[1], root.parent, root):
        _private_dir(parent)
    # The local source stays stable across wheel and venv replacements.
    catalog = root.parents[1] / "claude-marketplace"
    _private_dir(catalog)
    from .task_execution import store
    for source in MARKETPLACE.rglob("*.json"):
        target = catalog / source.relative_to(MARKETPLACE)
        for parent in reversed(target.relative_to(catalog).parents):
            _private_dir(catalog / parent)
        store._replace_atomically(target, json.loads(source.read_bytes()))
    hook = catalog / "sensor/hooks/register.js"
    with tempfile.NamedTemporaryFile(dir=hook.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_bytes((MARKETPLACE / "sensor/hooks/register.js").read_bytes())
        temporary.replace(hook)
    finally:
        temporary.unlink(missing_ok=True)
    return catalog


def _install_state(executable):
    version = cli_version(executable)
    if not version:
        return "missing"
    if version < MINIMUM_VERSION:
        return "old"
    if _plugins_disabled():
        return "disabled"
    current = _installed_plugin(executable)
    if current is not None and current.get("enabled") is not True:
        return "disabled"
    root = directory()
    if current is not None:
        for parent in (root.parents[1], root.parent, root):
            _private_dir(parent)
        return "installed"
    catalog = _copy_marketplace()
    _plugin_command(executable, "marketplace", "add", str(catalog), "--scope", "user")
    _plugin_command(executable, "install", PLUGIN, "--scope", "user")
    current = _installed_plugin(executable)
    if current is None:
        return "failed"
    return "installed" if current.get("enabled") is True else "disabled"


def install(executable=None, *, automatic=False):
    """Use the same local user-scope install on startup and from the CLI."""
    executable = executable or shutil.which("claude")
    try:
        with _setup_lock() as path:
            previous = setup_status()
            if automatic and previous.get("state") == "removed":
                return previous
            try:
                state = _install_state(executable)
            except subprocess.TimeoutExpired:
                state = "timeout"
            except subprocess.CalledProcessError as exc:
                detail = f"{exc.stdout or ''} {exc.stderr or ''}"
                state = "disabled" if re.search(r"(plugins?|hooks?).{0,45}disabled", detail, re.I) else "failed"
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
                state = "failed"
            if previous.get("state") == state:
                return previous
            return _save_setup(path, state)
    except (OSError, ValueError):
        return {"state": "failed", "reason": SETUP_MESSAGES["failed"]}


def uninstall(executable=None):
    """Remove only this plugin, keeping Classic tracking and the uninstall choice."""
    executable = executable or shutil.which("claude")
    with _setup_lock() as path:
        try:
            if executable and _installed_plugin(executable) is not None:
                _plugin_command(executable, "uninstall", PLUGIN, "--scope", "user", "--keep-data")
                if _installed_plugin(executable) is not None:
                    raise ValueError("Plugin remains installed")
            return _save_setup(path, "removed")
        except (OSError, ValueError, subprocess.SubprocessError):
            return _save_setup(path, "uninstall_failed")


def private(info, *, regular):
    return (info.st_uid == os.getuid() and not info.st_mode & 0o077
            and (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 if regular else stat.S_ISDIR(info.st_mode)))


def _turn_counts(turn):
    usage = turn.get("usage") if isinstance(turn, dict) else None
    values = [usage.get(key) for key in COUNTERS] if isinstance(usage, dict) else []
    return values if len(values) == len(COUNTERS) and all(type(n) is int and n >= 0 for n in values) else None


class Collector:
    def __init__(self, root=None, *, clock=time.time):
        self.root = Path(root) if root is not None else directory()
        self.clock = clock
        self.startup_setup = {}
        self._cache = {}
        self._lock = threading.Lock()

    @staticmethod
    def _read_segment(path, session_id):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not private(info, regular=True) or info.st_size > MAX_BYTES:
                raise ValueError("invalid sensor file")
            lines = handle.read(MAX_BYTES + 1)
        if len(lines) > MAX_BYTES:
            raise ValueError("sensor file exceeds the read limit")
        rows, error = [], None
        for line in lines.splitlines(keepends=True):
            try:
                row = json.loads(line)
                measured = freshness.timestamp(row.get("measured_at")) if isinstance(row, dict) else None
                if (not line.endswith(b"\n") or measured is None or measured <= 0 or row.get("version") != 1
                        or row.get("session_id") != session_id or row.get("event") not in {"start", "heartbeat", "turn", "end"}
                        or type(row.get("running")) is not bool or not isinstance(row.get("usage"), dict)
                        or not isinstance(row.get("agents"), list)):
                    raise ValueError("invalid sensor row")
                rows.append((line, {**row, "measured_at": measured / 1000}))
            except (ValueError, RecursionError):
                error = "Some Claude sensor rows could not be read"
        return rows, error

    def _session(self, session_id):
        if not isinstance(session_id, str) or SESSION.fullmatch(session_id) is None:
            return [], None
        current = self.root / (session_id + ".jsonl")
        try:
            if not private(self.root.lstat(), regular=False):
                raise ValueError("sensor directory is not owner-only")
            # Capture the current segment first; a rotation publishes its archive
            # before replacing this file, so overlapping reads can only duplicate.
            def paths():
                yield current
                yield from (p for p in self.root.glob(session_id + ".*.jsonl")
                            if p.name.removesuffix(".jsonl").split(".")[-1].isalnum())
            with self._lock:
                prior = self._cache.get(session_id, {})
                segments, rows, seen, error = {}, [], set(), None
                for path in paths():
                    try:
                        inode = path.lstat()
                        if not private(inode, regular=True):
                            raise ValueError("sensor file is not owner-only")
                        stamp = inode.st_dev, inode.st_ino, inode.st_size, inode.st_mtime_ns
                        cached = prior.get(path)
                        if cached and cached[0] == stamp:
                            parsed, problem = cached[1:]
                        else:
                            parsed, problem = self._read_segment(path, session_id)
                    except FileNotFoundError:
                        continue
                    except (OSError, ValueError):
                        error = "Claude sensor file could not be read"
                        continue
                    error = error or problem
                    segments[path] = stamp, parsed, problem
                    rows.extend((path == current, row) for line, row in parsed if line not in seen)
                    seen.update(line for line, _ in parsed)
                if len(self._cache) >= MAX_SESSIONS and session_id not in self._cache:
                    self._cache.pop(next(iter(self._cache)))
                self._cache[session_id] = segments
                rows.sort(key=lambda item: (item[1]["measured_at"], item[0]))
                return [row for _, row in rows], error
        except FileNotFoundError:
            return [], None
        except (OSError, ValueError):
            return [], "Claude sensor file could not be read"

    def sessions(self):
        try:
            if not private(self.root.lstat(), regular=False):
                return []
            with os.scandir(self.root) as contents:
                rows = [(entry.stat(follow_symlinks=False).st_mtime_ns, entry.name[:-6]) for entry in contents
                        if entry.name.endswith(".jsonl") and SESSION.fullmatch(entry.name[:-6])]
            return [session for _, session in sorted(rows, reverse=True)[:MAX_SESSIONS]]
        except OSError:
            return []

    def sample(self, session_id, *, since=None):
        now = self.clock()
        rows, error = self._session(session_id)
        if not rows:
            return freshness.reading(None, SOURCE, None, None, now=now, error=error)
        latest = rows[-1]
        value = {key: latest[key] for key in ("usage", "agents", "running", "event")}
        if since is not None:
            value["turn_usage"] = self._turn_window(rows, since, now)
        return freshness.reading(value, SOURCE, latest["measured_at"], 10 if latest["running"] else 120,
                                 now=now, error=error, inclusive_age=True)

    def health(self):
        now = self.clock()
        samples = [self.sample(session_id) for session_id in self.sessions()]
        recent = [sample for sample in samples if sample["value"] and 0 <= now - sample["measured_at"] <= 86400]
        return {"fresh": sum(s["state"] == "fresh" for s in recent),
                "down": sum(s["state"] == "stale" and s["value"]["event"] != "end"
                            and now - s["measured_at"] >= s["max_age"] for s in recent),
                "unreadable": sum(bool(s["error"]) for s in samples)}

    def sessions_without_heartbeat(self):
        """Count local interactive Claude processes which never loaded the sensor."""
        now = self.clock()
        missing = set()
        known = self.sessions()
        for path in (_claude_home() / "sessions").glob("[0-9]*.json"):
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 32768:
                    continue
                row = json.loads(path.read_bytes())
                pid, session = row.get("pid"), row.get("sessionId")
                started = freshness.timestamp(row.get("startedAt"))
                if (row.get("kind") != "interactive" or type(pid) is not int or pid < 2 or path.stem != str(pid)
                        or not isinstance(session, str) or not SESSION.fullmatch(session)
                        or started is None or now - started / 1000 < 10):
                    continue
                os.kill(pid, 0)
                sample = self.sample(session) if session in known else {}
                if sample.get("measured_at") is None or sample["measured_at"] < started / 1000 - 1:
                    missing.add(session)
            except (OSError, ValueError, AttributeError):
                continue
        return len(missing)

    def weekly(self):
        readings = []
        for session in self.sessions():
            rows, _ = self._session(session)
            last = None
            for row in rows:
                limits = row["usage"].get("rateLimits")
                if not isinstance(limits, list):
                    continue
                for limit in limits:
                    if not isinstance(limit, dict) or limit.get("kind") != "seven_day":
                        continue
                    used = freshness.timestamp(limit.get("percentUsed"))
                    reset = freshness.timestamp(limit.get("resetsAt"))
                    if used is not None and 0 <= used <= 100:
                        key = used, reset
                        if last is None or last[1] != key:
                            stamp = freshness.timestamp(row.get("rate_limits_measured_at"))
                            measured = stamp / 1000 if stamp and 0 < stamp / 1000 <= row["measured_at"] else row["measured_at"]
                            last = measured, key
            if last:
                readings.append(last)
        if not readings:
            return None
        _, key = max(readings, key=lambda item: item[0])
        measured = min(sample[0] for sample in readings if sample[1] == key)
        return measured, *key

    def turn_usage(self, session_id, start_ns, end_ns):
        """Return a finished main turn plus observed child turns in one linkage window."""
        rows, error = self._session(session_id)
        if error:
            return None
        window = self._turn_window(rows, start_ns / 1e9, end_ns / 1e9)
        return window["total"] if window else None

    @staticmethod
    def _turn_window(rows, start, end):
        turns = {}
        for row in rows:
            turn = row.get("turn")
            if (row["event"] == "turn" and start <= row["measured_at"] <= end
                    and isinstance(turn, dict) and isinstance(turn.get("id"), str)):
                turns[turn["id"]] = turn
        main = [_turn_counts(t) for t in turns.values() if not t.get("agentId")]
        children = [_turn_counts(t) for t in turns.values() if t.get("agentId")]
        if not main or any(counts is None for counts in main + children):
            return None
        def counts(group):
            return [sum(row[i] for row in group) for i in range(len(COUNTERS))]
        return {"main": counts(main), "subagents": counts(children), "total": counts(main + children),
                "turns": len(turns)}


def doctor(executable=None):
    version = cli_version(executable)
    supported = version is not None and version >= MINIMUM_VERSION
    health = Collector().health() if supported else {"fresh": 0, "down": 0, "unreadable": 0}
    setup = setup_status()
    if not setup:
        state = "missing" if version is None else "old" if not supported else None
        if state:
            setup = {"state": state, "reason": SETUP_MESSAGES[state]}
    return {"version": ".".join(map(str, version)) if version else None, "supported": supported,
            "setup": setup, **health}

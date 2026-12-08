#!/usr/bin/env python3
"""Bounded worker access probe; stdlib-only so frozen/cross-project workers can run it.

Runs only after execution consent. Collection imports project code, but never
executes test bodies or requires future implementation assertions to pass.
Explicit readiness commands must be read-only; their exact terms are approved
with the validation profile. This helper never provisions or selects a database.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ENV = "HARMONY_WORKER_READINESS"
MARK = "HARMONY_READINESS_RESULT "
VERSION = 1
TIMEOUT = 45

LOAD = r'''
import json,sys,unittest
from pathlib import Path
root=Path.cwd()
sys.path.insert(0,str(root))
directory,pattern=sys.argv[1:3]
loader=unittest.TestLoader()
loader.discover(directory,pattern=pattern)
# No test or setUp body is executed. Preserve import failures separately from
# ordinary failing assertions which the approved implementation may fix.
print(json.dumps({'errors': loader.errors}))
raise SystemExit(1 if loader.errors else 0)
'''


def identity(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:24]


def fixture_signals(root, suites):
    """Conservative, bounded inspection of the selected Python harness only.
    A known DB fixture signal requires a declared disposable-fixture probe;
    absence of a signal never proves an arbitrary project has no dependencies.
    """
    paths = set()
    for suite in suites:
        native = suite.get("project_check")
        if native:
            directory = root / native["cwd"] / "tests"
            candidates = directory.rglob("*.py")
        else:
            directory = root / suite["directory"]
            candidates = directory.glob(suite["pattern"])
        for path in candidates:
            if len(paths) >= 1000:
                return ["unknown: selected harness too broad to establish fixture requirements; declare them explicitly"]
            if path.resolve().is_relative_to(root) and path.is_file():
                paths.add(path)
        for parent in (directory, *directory.parents):
            if parent.is_relative_to(root) and (parent / "conftest.py").is_file():
                paths.add(parent / "conftest.py")
    found = []
    for path in sorted(paths):
        try:
            if path.stat().st_size > 512000:
                return ["unknown: selected harness source too large to establish fixture requirements"]
            text = path.read_text()
        except (OSError, UnicodeError):
            return ["unknown: selected harness source unreadable; fixture requirements unknown"]
        connection = re.search(r"(?:create_(?:async_)?engine|(?:psycopg\w*|asyncpg)\.connect)\s*\(", text)
        external = re.search(r"postgres(?:ql)?|DATABASE_URL|PGHOST", text, re.I)
        if (connection and external) or re.search(r"@pytest\.mark\.(?:db|database)\b", text) or (
                path.name.endswith("_db.py") and re.search(r"sqlalchemy|postgres|database", text, re.I)):
            found.append(str(path.relative_to(root)))
    return found


def native_argv(native):
    """The executable behind a fixed env assignment prefix; never interpret a shell."""
    argv = native.get("argv", [])
    if argv and Path(argv[0]).name == "env":
        argv = argv[1:]
        while argv and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0], re.S):
            argv = argv[1:]
        if not argv or argv[0].startswith("-"):
            return []  # env options/shells are not a known Python runner
    return argv


def native_runner(native):
    argv = native_argv(native)
    flags = 1
    while flags < len(argv) and argv[flags] in ("-B", "-I", "-E", "-s", "-S", "-u"):
        flags += 1
    runner = (argv[flags + 1] if len(argv) > flags + 1 and argv[flags] == "-m"
              and argv[flags + 1] in ("pytest", "unittest") else None)
    return None if runner == "unittest" and "discover" not in argv else runner


def dependency_contract(root, validation):
    suites = validation.get("test_suites", [])
    signals = fixture_signals(Path(root).resolve(), suites)
    unknown = any(s.get("project_check") and native_runner(s["project_check"]) is None for s in suites)
    required = set(validation.get("requires", []))
    if any(not s.startswith("unknown:") for s in signals):
        required.add("disposable_fixture")
    if unknown or any(s.startswith("unknown:") for s in signals):
        required.add("environment")
    return sorted(required), signals


def spec_for(board, task_id, settings, ticket):
    root = Path(board.project_root).resolve()
    refs = list(ticket.get("evidence_refs") or [])
    refs += list((ticket.get("execution_continuation") or {}).get("evidence") or [])
    paths = []
    for ref in dict.fromkeys(r for r in refs if isinstance(r, str)):
        # Non-file references stay in the compact handoff, never become probes.
        if "://" in ref or ref.startswith("#"):
            continue
        base = Path(board.board_root) if ref.startswith(".workflow/") else root
        paths.append(str((base / ref).resolve()))
    checkpoint = Path(board.workflow) / "checkpoints" / f"{task_id}.json"
    if checkpoint.is_file():
        paths.append(str(checkpoint.resolve()))
    from harmony import task_execution as te
    validation = te.active_validation(settings) or {}
    suites = validation.get("test_suites", [])
    required, signals = dependency_contract(root, validation)
    if not any(r.get("provider") == "codex" for r in settings.get("roles", {}).values()):
        required = sorted(set(required) | {"environment"})
    return {"version": VERSION, "project_root": str(root), "paths": list(dict.fromkeys(paths)),
            "suites": suites, "probes": validation.get("readiness", []), "fixture_signals": signals,
            "requires": required, **({"restoration": validation["restoration"]} if "restoration" in validation else {})}


def _run(argv, cwd, environment):
    try:
        with tempfile.TemporaryFile(mode="w+") as output:
            result = subprocess.run(argv, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=TIMEOUT)
            # Error output may contain credentials or test data. It is not
            # copied into the compact result, even when a probe fails.
            return result.returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def inspect(spec, *, collect=False, dependencies=True):
    checks = []
    root = Path(spec["project_root"])

    def add(name, ok, detail):
        checks.append({"id": name, "state": "ok" if ok else "problem", "detail": detail})

    add("cwd", Path.cwd().resolve() == root, "worker working directory matches assigned repository")
    add("interpreter", bool(sys.executable), "canonical outer interpreter: " + sys.executable)
    if spec.get("restoration"):
        # Standalone frozen execution can import the sibling helper as well.
        try:
            from harmony import environment_restoration
        except ImportError:
            import environment_restoration
        add(environment_restoration.CHECK, environment_restoration.ready(root, spec["restoration"]),
            "approved disposable file fixture identity; no provisioning or database access")
    declared = {p["kind"] for p in spec.get("probes", [])}
    for kind in spec.get("requires", []):
        add(f"dependency-contract:{kind}", kind in declared,
            f"required {kind} needs an explicit approved read-only probe; no production fallback")
    for number, name in enumerate(spec.get("paths", [])):
        try:
            with open(name, "rb") as handle:
                handle.read(1)
            ok = True
        except OSError:
            ok = False
        add(f"required-path:{number}", ok, name)
    try:
        with tempfile.TemporaryFile() as handle:
            handle.write(b"probe")
        ok = True
    except OSError:
        ok = False
    add("temporary-files", ok, "temporary file creation")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    # Discovery and the native runner get the same repository import root. A
    # frozen Harmony package is never substituted for the project's package.
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    # Prove declared fixture/measurement dependencies before importing a harness.
    for number, probe in enumerate(spec.get("probes", [])):
        if not dependencies and probe["kind"] != "environment":
            continue  # database connectivity belongs to actual approved worker
        cwd = (root / probe["cwd"]).resolve()
        code = _run(probe["argv"], cwd, env) if cwd.is_relative_to(root) else None
        add(f"{probe['kind']}:{number}", code == 0,
            f"declared read-only {probe['kind']} probe exited {code}; no provisioning or fallback")
    if collect and all(c["state"] == "ok" for c in checks):
        for number, suite in enumerate(spec.get("suites", [])):
            files = list((root / suite["directory"]).glob(suite["pattern"]))
            if not files and suite.get("creates"):
                checks.append({"id": f"harness:{number}", "state": "unknown",
                               "detail": "declared future proof module absent; canonical pass required after implementation"})
                continue
            native = suite.get("project_check")
            if native and native_runner(native) == "pytest":
                argv = [*native["argv"], "--collect-only"]
                cwd = (root / native["cwd"]).resolve()
            elif native and native_runner(native) == "unittest":
                args = native_argv(native)
                directory = args[args.index("-s") + 1] if "-s" in args else "tests"
                pattern = args[args.index("-p") + 1] if "-p" in args else "test*.py"
                prefix = native["argv"][:len(native["argv"]) - len(args)]
                argv = [*prefix, args[0], "-B", "-c", LOAD, directory, pattern]
                cwd = (root / native["cwd"]).resolve()
            elif native:
                checks.append({"id": f"harness:{number}", "state": "unknown",
                               "detail": "native harness has no safe collection entry point; declare a read-only readiness probe"})
                continue
            else:
                argv = [sys.executable, "-B", "-c", LOAD, suite["directory"], suite["pattern"]]
                cwd = root
            code = _run(argv, cwd, env)
            # A bound test the implementation is to create need not import yet.
            # Its canonical pass remains mandatory after implementation.
            add(f"harness:{number}", code == 0,
                f"existing harness collection/import exited {code}; no test bodies run")
    elif not collect:
        checks.append({"id": "harness-imports", "state": "unknown",
                       "detail": "project imports are checked separately in the network-disabled model-free sandbox"})
    if not any(p["kind"] == "disposable_fixture" for p in spec.get("probes", [])):
        checks.append({"id": "fixtures", "state": "unknown", "detail": "no disposable fixture probe declared; fixture availability is not established"})
    return {"version": VERSION, "spec_sha": identity(spec), "ok": all(c["state"] != "problem" for c in checks),
            "checks": checks}


def captured(record, command, spec):
    """Stream the first shell command/result, independently of report UI limits.

    Only captured tool output proves access. Stop reading after that receipt;
    unrelated later logs cannot invalidate the already observed boundary.
    """
    expected = {"cwd", "interpreter", "temporary-files",
                *[f"required-path:{i}" for i in range(len(spec.get("paths", [])))],
                *[f"{p['kind']}:{i}" for i, p in enumerate(spec.get("probes", []))]}

    def exact(value):
        try:
            if not isinstance(value, str):
                return False
            argv = shlex.split(value)
            # Codex records its actual shell invocation, Claude its Bash input.
            # Unwrap one ordinary shell only; compound/extra commands still
            # fail the complete inner argv comparison.
            if len(argv) == 3 and Path(argv[0]).name in ("sh", "bash", "zsh") and argv[1] in ("-c", "-lc"):
                argv = shlex.split(argv[2])
            return argv == shlex.split(command)
        except ValueError:
            return False

    def receipt(output):
        if not isinstance(output, str):
            return None
        for line in output.splitlines():
            if not line.startswith(MARK):
                continue
            try:
                result = json.loads(line[len(MARK):])
                checks = result.get("checks")
                if (result.get("version") == VERSION and result.get("spec_sha") == identity(spec)
                        and result.get("ok") is True and isinstance(checks, list)
                        and all(isinstance(c, dict) and c.get("state") in ("ok", "unknown") for c in checks)
                        and expected <= {c.get("id") for c in checks if c.get("state") == "ok"}):
                    return result
            except (ValueError, TypeError, AttributeError):
                pass
        return None

    pending = None
    try:
        with Path(record["stream_path"]).open() as source:
            for number, line in enumerate(source, 1):
                # A malformed/oversized prefix establishes no command order.
                if len(line) > 2 << 20 or number > 10000:
                    return None
                event = json.loads(line)
                if not isinstance(event, dict):
                    return None
                item = event.get("item") or {}
                if item.get("type") in ("file_change", "file_edit"):
                    return None
                if item.get("type") == "command_execution":
                    if not exact(item.get("command")):
                        return None
                    if event.get("type") == "item.completed":
                        return receipt(item.get("aggregated_output")) if item.get("exit_code") == 0 and item.get("status") == "completed" else None
                message = event.get("message") or {}
                for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        if block.get("name") in ("Edit", "Write", "NotebookEdit"):
                            return None
                        if block.get("name") == "Bash":
                            if pending is not None or not exact((block.get("input") or {}).get("command")):
                                return None
                            pending = block.get("id")
                    if block.get("type") == "tool_result" and pending and block.get("tool_use_id") == pending:
                        if block.get("is_error"):
                            return None
                        output = block.get("content")
                        if isinstance(output, list):
                            output = "\n".join(b.get("text", "") for b in output if isinstance(b, dict))
                        return receipt(output)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return None
    return None


def before_model(board, role, settings, spec):
    """Model-free check when an actual Codex role sandbox is available. A
    reviewer's sandbox is labelled as such; it never proves Claude tool access.
    Claude-only installations rely on the mandatory actual worker command.
    """
    from harmony import task_execution as te
    if settings.get("worker_readiness") == VERSION and settings["roles"][role]["provider"] == "claude":
        invocation = te.build_invocation(role, settings)
        command = f"Bash({te.worker_readiness_command()})"
        if "--allowedTools" not in invocation or command not in invocation[invocation.index("--allowedTools") + 1:]:
            return {"ok": False, "basis": "configured Claude role invocation",
                    "checks": [{"id": "readiness-command", "state": "problem",
                                "detail": "The configured role does not authorize the exact readiness command."}]}
    missing = set(spec.get("requires", [])) - {p["kind"] for p in spec.get("probes", [])}
    if missing:
        return {"ok": False, "basis": "selected harness dependency contract",
                "checks": [{"id": "required-dependencies", "state": "problem",
                            "detail": "Declare read-only readiness probes for required " + ", ".join(sorted(missing))
                                      + "; selected harness signals: " + ", ".join(spec.get("fixture_signals", [])[:5])}]}
    chosen = role if settings["roles"][role]["provider"] == "codex" else next(
        (r for r in te.ROLES if settings["roles"][r]["provider"] == "codex"), None)
    if chosen is None:
        return {"ok": True, "basis": "static invocation only; actual worker access unproven",
                "checks": [{"id": "worker-access", "state": "unknown"}]}
    profile = "continuation" if settings.get("continuation") else "validation"
    argv = ["codex", "sandbox", "-P", profile, "-C", str(board.project_root), *te.permission_args(chosen, settings),
            "-c", 'permissions.' + ("continuation" if settings.get("continuation") else "validation") + '.network={enabled=false}',
            "-c", 'features.network_proxy=false',
            "--", "python3", "-B", str(te.PACKAGE / "worker_readiness.py")]
    try:
        run = subprocess.run(argv, cwd=board.project_root, env={**os.environ, **te.invocation_environment(settings),
            ENV: json.dumps(spec), "HARMONY_READINESS_IMPORTS": "1"}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        for line in run.stdout.splitlines():
            if line.startswith(MARK):
                result = json.loads(line[len(MARK):])
                if result.get("spec_sha") == identity(spec):
                    return {**result, "basis": f"model-free read-only validation filesystem profile with networking disabled using configured Codex CLI; actual {role} access/dependency probe still required"}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {"ok": False, "basis": f"model-free {chosen} Codex permission profile",
            "checks": [{"id": "sandbox-command", "state": "problem",
                        "detail": "approved sandbox probe unavailable; restore its executable/profile before paid work"}]}


if __name__ == "__main__":
    try:
        specification = json.loads(os.environ[ENV])
        imports = os.environ.get("HARMONY_READINESS_IMPORTS") == "1"
        result = inspect(specification, collect=imports, dependencies=not imports)
    except (KeyError, ValueError, TypeError, OSError):
        result = {"version": VERSION, "ok": False, "checks": [], "error": "worker readiness specification unavailable or invalid"}
    print(MARK + json.dumps(result, separators=(",", ":")), flush=True)
    raise SystemExit(0 if result["ok"] else 1)

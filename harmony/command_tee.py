#!/usr/bin/env python3
"""A phase's live command output: the shell prefix Harmony gives a Claude phase (CLAUDE_CODE_SHELL_PREFIX), and
the zsh startup hook it gives a Codex phase (ZDOTDIR).

Claude Code runs each Bash command as `<prefix> <command>`; Codex's zsh hands it here from its .zshenv as
`<shell> [-l] -c <command>`. Either way, an exact validation command can be handled by the writing phase's
coordinator (HARMONY_PHASE_VALIDATION_SOCKET), which runs and records the check itself, so the writer's own run is
the evidence Harmony reuses before review instead of a second run.
Other commands run unchanged (same shell, working directory, environment, stdin, stdout, stderr and
exit status) and appends what it prints, line by line as it is printed, to the
phase's command log (HARMONY_COMMAND_LOG), which `nlh follow` tails. The provider
stream only reports a command's output once the command returns; this log has it
while the command runs.

If the log cannot be written an ordinary command runs without a copy. A background process that outlives the command
keeps its output going to the provider as before.

A test-runner command (unittest or pytest, TEST_RUNNER_RE) whose output is large hands the provider a bounded view
instead (bounded_test_output): its runner results and failing-test details, and the head and tail of any other output
(a compound command's other commands), each within its own byte budget, with the complete output saved beside the
command log and named, so hundreds of passing-test lines never reach the conversation; a run that stopped before its
runner result (a crash or fatal error) is bounded the same way, its error and last lines kept. Output too large to
hold (HELD_BYTES) is spilled to that file as it arrives and the view read from its head and tail. Its exit status is
unchanged; small output or a full copy that cannot be saved reaches the provider exactly as printed.

Standard library only: the provider runs it with whatever python3 its PATH has.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

LOG_ENV = "HARMONY_COMMAND_LOG"
PREFIX_ENV = "CLAUDE_CODE_SHELL_PREFIX"
USER_ZDOTDIR_ENV = "HARMONY_USER_ZDOTDIR"  # a Codex phase: the user's own ZDOTDIR, restored before their startup
VALIDATION_SOCKET_ENV = "HARMONY_PHASE_VALIDATION_SOCKET"
SHELLS = ("bash", "zsh")
GRACE_S = 0.5    # after the command exits, how long its output may still arrive before it is left to a background copy
PARTIAL = 4096   # a line longer than this (or a progress bar without newlines) is copied without waiting for its end
# A test runner's output up to this size reaches the provider as printed; above it, the bounded view does.
SHOWN_BYTES, SHOWN_LINES = 6000, 60
DETAIL_BYTES = 12_000  # the failing-test details a bounded view may show; whole blocks, then a count of the rest
# Past this much held output a test command's output is spilled to its full-output file, which keeps the rest; the
# bounded view then reads its first and last SPILL_WINDOW bytes (_spilled_text), so memory stays bounded too
HELD_BYTES = 64 << 20
SPILL_WINDOW = 4 << 20
# A simple command that starts unittest or pytest: at the start, after a ; & | ( or newline command boundary or a
# then/do/else/!/{ keyword, and after optional env/time wrappers and VAR=value assignments
TEST_RUNNER_RE = re.compile(r"(?:^|[;&|(\n])\s*(?:(?:env|time|exec|command|then|do|else|!|\{)\s+)*(?:\w+=\S*\s+)*"
                            r"(?:\S*/)?(?:python[\d.]*(?:\s+-\S+)*\s+-m\s+(?:unittest|pytest)|pytest)\b")
# unittest's footer and pytest's summary, delimited (=== 1 failed, 300 passed in 0.20s ===) or quiet (-q: bare)
_PYTEST_COUNTS = r"\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?|rerun)"
RUNNER_RESULT_RE = re.compile(r"^(?:Ran \d+ tests? in \S+|OK(?: \(.*\))?|FAILED \(.*\)"
                              r"|=+ .*\b(?:passed|failed|errors?|skipped|no tests ran)\b.* in [\d.]+s.* =+"
                              rf"|(?:{_PYTEST_COUNTS}(?:, {_PYTEST_COUNTS})*|no tests ran) in [\d.]+s(?: \(.*\))?)$")
FAILURE_HEAD_RE = re.compile(r"^(?:FAIL|ERROR): ")
PYTEST_DETAIL_RE = re.compile(r"^=+ (?:FAILURES|ERRORS) =+$")
PYTEST_SHORT_RE = re.compile(r"^(?:FAILED|ERROR) \S+::\S")  # pytest's one-line failure summary
SEPARATOR_RE = re.compile(r"^={20,}$")
SKIPPED_RE = re.compile(r"\.\.\. skipped (.+)$")
# A line that only reports a passing (or skipped) test, the runner's progress or its session header: left out
PROGRESS_RE = re.compile(r"(?: \.\.\. (?:ok|skipped\b.*|expected failure)|^ok"
                         r"|^(?:\S+\.py )?[.sxXuEF]+\s*(?:\[\s*\d+%\])?"
                         r"|^\S+::\S+ (?:PASSED|SKIPPED|XFAIL|XPASS)\b.*"
                         r"|^=+ test session starts =+|^(?:platform \S+ -- Python|rootdir:|cachedir:|plugins:|"
                         r"configfile:|collect(?:ed|ing) \d+ items?).*)$")
VERBOSE_HEAD_RE = re.compile(r"^\w+ \([\w.]+\)$")  # unittest -v's name line above a docstring's result line
OTHER_BYTES = 4000  # any other output (a compound command's other commands) the view keeps: its head and tail
RESULT_BYTES = 2000  # the runner result lines (or a run's last lines) likewise, however many suites ran
SHORT_BYTES = 2000  # pytest's one-line failure summaries likewise
LINE_BYTES = 1000  # any one line longer than this is shown cut, the rest of it counted
NO_RESULT_TAIL = 5  # a run with no runner result: its last lines, passing or not, are shown (within RESULT_BYTES)


def _detail_blocks(lines: list[str]) -> list[list[int]]:
    """The failing tests' detail, block by block, as line indexes: each unittest FAIL/ERROR block (from its =====
    rule to the next block or the run's footer) and a pytest FAILURES/ERRORS section up to its result line."""
    blocks, current = [], None
    for i, line in enumerate(lines):
        if (SEPARATOR_RE.match(line) and i + 1 < len(lines) and FAILURE_HEAD_RE.match(lines[i + 1])) \
                or PYTEST_DETAIL_RE.match(line):
            current = [i]
            blocks.append(current)
        elif current is not None:
            if RUNNER_RESULT_RE.match(line.strip()) or (re.match(r"^-{20,}$", line) and i + 1 < len(lines)
                                                       and lines[i + 1].startswith("Ran ")):
                current = None
            else:
                current.append(i)
    return blocks


def _clip(line: str) -> str:
    """A line as a bounded view shows it: whole up to LINE_BYTES, else cut there with the rest counted."""
    data = line.encode()
    if len(data) <= LINE_BYTES:
        return line
    return (data[:LINE_BYTES].decode(errors="ignore")
            + f"…[{len(data) - LINE_BYTES} more byte(s) of this line in the full output]")


def _within(shown: list[str], indexes: list[int], budget: int) -> tuple[list[int], int | None, int]:
    """Of `indexes`, the lines shown (`shown`, already _clip-ped) within `budget` bytes: all when they fit, else their
    head (a quarter of it) and tail (the rest, where a failure message or the final result usually is); also where
    the left-out middle starts and how many lines it holds."""
    if sum(len(shown[i].encode()) + 1 for i in indexes) <= budget:
        return indexes, None, 0
    head, tail, used = [], [], 0
    for i in indexes:
        used += len(shown[i].encode()) + 1
        if used > budget // 4:
            break
        head.append(i)
    used = 0
    for i in reversed(indexes[len(head):]):
        used += len(shown[i].encode()) + 1
        if used > budget - budget // 4:
            break
        tail.insert(0, i)
    gap = indexes[len(head)] if len(head) < len(indexes) else None
    return head + tail, gap, len(indexes) - len(head) - len(tail)


def _other_lines(lines: list[str], taken: set[int]) -> list[int]:
    """The output that is neither a test result, failing-test detail (`taken`) nor a passing, progress or blank line
    (PROGRESS_RE): another command's output in a compound command, a test's own warnings."""
    return [i for i, line in enumerate(lines) if i not in taken and line.strip() and not PROGRESS_RE.search(line)
            and not (VERBOSE_HEAD_RE.match(line) and i + 1 < len(lines) and PROGRESS_RE.search(lines[i + 1]))]


def bounded_test_output(text: str, full: str, *, force: bool = False, unread: int = 0) -> str | None:
    """A test runner's output as the provider should see it, in its own order: the runner result lines (within
    RESULT_BYTES), pytest's one-line failure summaries (SHORT_BYTES), each failing test's detail (whole blocks within
    DETAIL_BYTES, the first always, cut if it alone is larger; a count of the rest) and any other output, such as a
    compound command's other commands (_other_lines, OTHER_BYTES), headed by how many lines were left out, up to five
    distinct skip reasons and where the complete output is (`full`). Each budget keeps its category's head and tail
    (_within) and counts the rest; any one line is cut at LINE_BYTES (_clip). So a view stays within about 22 KB
    however much was printed. A run with no runner result (it stopped before its footer: a crash, a fatal error, a
    kill) is bounded the same way, headed as such and ending with its last NO_RESULT_TAIL lines, which show where it
    stopped. `unread` is how many bytes in the middle of a spilled output `text` leaves out (_spilled_text).
    None, so the output is shown as printed, only when it is small (unless `force`)."""
    lines = text.splitlines()
    if not force and len(text.encode()) <= SHOWN_BYTES and len(lines) <= SHOWN_LINES:
        return None
    shown = [_clip(line) for line in lines]
    results = [i for i, line in enumerate(lines) if RUNNER_RESULT_RE.match(line.strip())]
    result = bool(results)
    if not result:
        results = [i for i, line in enumerate(lines) if line.strip()][-NO_RESULT_TAIL:]
    # unittest's footer reads `Ran N tests in T`, a blank line, then OK/FAILED: kept as one, as runners print it
    results = sorted(set(results).union(i + 1 for i in results if lines[i].startswith("Ran ") and i + 1 < len(lines)
                                        and not lines[i + 1].strip()))
    taken = set(results)
    shorts = [i for i, line in enumerate(lines) if i not in taken and PYTEST_SHORT_RE.match(line)]
    blocks = _detail_blocks(lines)
    others = _other_lines(lines, taken.union(shorts, *blocks))
    kept, notes = set(), {}
    for indexes, budget, what in ((results, RESULT_BYTES, "result"), (shorts, SHORT_BYTES, "failure summary"),
                                  (others, OTHER_BYTES, "other output")):
        within, gap, dropped = _within(shown, indexes, budget)
        kept.update(within)
        if gap is not None:
            notes.setdefault(gap, []).append(f"…[{dropped} {what} line(s) not shown; the full output has them]")
    room, more = DETAIL_BYTES, 0
    for block in blocks:
        size = sum(len(shown[i].encode()) + 1 for i in block)
        if size > room and room < DETAIL_BYTES:
            more += 1
            continue
        if size > room:  # the first block alone is larger than the allowance: shown up to it, then cut
            used = 0
            for i in block:
                used += len(shown[i].encode()) + 1
                if used > room:
                    notes.setdefault(i, []).append("…[failing test detail cut; the full output has the rest]")
                    break
                kept.add(i)
            room = 0
            continue
        room -= size
        kept.update(block)
    skips = list(dict.fromkeys(m.group(1).strip() for m in map(SKIPPED_RE.search, lines) if m))
    out = [f"[Harmony: test output bounded; {'' if result else 'the run reported no result (it stopped early); '}"
           + (f"{unread} byte(s) in the middle of its output were not read for this view; " if unread else "")
           + f"{len(lines) - len(kept)} passing, progress or excess line(s) omitted. Full output: {full}]"]
    if skips:
        out.append("Skipped: " + "; ".join(s[:200] for s in skips[:5])
                   + (f"; and {len(skips) - 5} more reason(s)" if len(skips) > 5 else ""))
    for i, line in enumerate(shown):
        out.extend(notes.get(i, ()))
        if i in kept:
            out.append(line)
    if more:
        out.append(f"[{more} more failing test detail block(s) not shown; see the full output]")
    return "\n".join(out) + "\n"


def _full_output(log: str) -> str:
    """Where one command's complete output is kept beside the phase's command log (never a *.log a follower globs)."""
    return f"{log}.{time.time_ns()}-{os.getpid()}.out"


def _spilled_text(path: str, size: int) -> tuple[str, int]:
    """What of a spilled output (its first `size` bytes at `path`) a bounded view reads: all of it up to twice
    SPILL_WINDOW, else its first and last SPILL_WINDOW bytes at line boundaries (where a compound command's earlier
    output, and the failing tests' detail and runner results, are); also how many bytes between them it left unread."""
    with open(path, "rb") as saved:
        if size <= 2 * SPILL_WINDOW:
            return saved.read(size).decode(errors="replace"), 0
        head = saved.read(SPILL_WINDOW)
        head = head[:head.rfind(b"\n") + 1]
        saved.seek(size - SPILL_WINDOW)
        tail = saved.read(SPILL_WINDOW)
        tail = tail[tail.find(b"\n") + 1:]
    return (head + tail).decode(errors="replace"), size - len(head) - len(tail)


def _save_all(fd: int, data: bytes) -> None:
    """Write all of `data` to `fd`, raising OSError if it cannot be (unlike _write_all)."""
    while data:
        data = data[os.write(fd, data):]


def _install(path: str, body: str, mode: int) -> None:
    """Write `path` atomically, unless it already holds exactly `body`."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    current = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            current = handle.read()
    if current != body:
        temp = f"{path}.{os.getpid()}"
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(temp, mode)
        os.replace(temp, path)


def _zshenv(launcher: str) -> str:
    """Codex runs each command as `<user shell> -lc <command>`, and zsh reads $ZDOTDIR/.zshenv before anything else.
    This one restores the user's own ZDOTDIR and runs the same command, with the same login flag, through the
    launcher; that shell then reads the user's startup files as it would have. A shell without a command string
    (a script, an interactive shell) just continues with the user's own .zshenv."""
    return (
        "# Written by Harmony (command_tee.py): copies this phase's command output to its command log.\n"
        f"if [[ -n ${{{USER_ZDOTDIR_ENV}+x}} ]]; then export ZDOTDIR=\"${USER_ZDOTDIR_ENV}\"; else unset ZDOTDIR; fi\n"
        f"unset {USER_ZDOTDIR_ENV}\n"
        f"if [[ -n $ZSH_EXECUTION_STRING && -n ${LOG_ENV} && -x '{launcher}' ]]; then\n"
        f"  if [[ -o login ]]; then exec '{launcher}' \"$ZSH_ARGZERO\" -l -c \"$ZSH_EXECUTION_STRING\"; fi\n"
        f"  exec '{launcher}' \"$ZSH_ARGZERO\" -c \"$ZSH_EXECUTION_STRING\"\n"
        "fi\n"
        "if [[ -r \"${ZDOTDIR:-$HOME}/.zshenv\" ]]; then source \"${ZDOTDIR:-$HOME}/.zshenv\"; fi\n")


def _codex_log(log: str) -> str:
    """Where a Codex phase's commands may write their copy. Its sandbox may write only temporary directories, so
    the copy goes to a private one and `log` (where `nlh follow` looks) is a link to it."""
    target = os.path.join(os.path.realpath(tempfile.mkdtemp(prefix="harmony-commands-")), os.path.basename(log))
    open(target, "ab").close()
    temp = f"{log}.{os.getpid()}.link"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temp)
    os.symlink(target, temp)
    os.replace(temp, log)
    return target


def environment(provider: str, log: os.PathLike | str, bin_dir: os.PathLike | str) -> dict:
    """The environment a phase adds so its commands' output is copied to `log` as it is printed.

    Claude Code reads a shell prefix; a prefix the user already set is theirs and is kept (the log then stays
    empty). Codex has no prefix: a ZDOTDIR whose .zshenv hands each `zsh -lc` command to the launcher (a user
    whose shell is not zsh keeps an empty log). Either way the launcher in `bin_dir` runs this file with this
    interpreter."""
    if provider not in ("claude", "codex") or (provider == "claude" and os.environ.get(PREFIX_ENV)):
        return {}
    bin_dir = os.path.abspath(bin_dir)
    launcher = os.path.join(bin_dir, "harmony-command-tee")
    script = os.path.abspath(__file__)
    if not sys.executable or any(c in launcher for c in " '\"\\$`") or "'" in sys.executable + script:
        return {}  # not safely quotable: the phase runs without a live copy rather than with a broken shell
    log = os.path.abspath(log)
    try:
        _install(launcher, f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n", 0o755)
        os.makedirs(os.path.dirname(log), exist_ok=True)
        if provider == "claude":
            open(log, "ab").close()  # exists from the start, so a follower can tail it before the first command
            return {PREFIX_ENV: launcher, LOG_ENV: log}
        zdotdir = os.path.join(bin_dir, "zdotdir")
        _install(os.path.join(zdotdir, ".zshenv"), _zshenv(launcher), 0o644)
        env = {"ZDOTDIR": zdotdir, LOG_ENV: _codex_log(log)}
    except OSError:
        return {}
    if "ZDOTDIR" in os.environ:
        env[USER_ZDOTDIR_ENV] = os.environ["ZDOTDIR"]
    return env


def _argv(args: list[str]) -> list[str]:
    if len(args) != 1:
        return args
    shell = os.environ.get("SHELL") or ""
    return [shell if os.path.basename(shell) in SHELLS else "/bin/bash", "-c", args[0]]


def _command_string(args: list[str]) -> str | None:
    """The one shell command `args` runs, whichever provider hands it over: Claude Code's `<prefix> <command>` (one
    argument) or the `<shell> [-l] -c <command>` a Codex phase's .zshenv execs (_zshenv). None for anything else."""
    if len(args) == 1:
        return args[0]
    flags = args[1:-1]
    if (len(args) >= 3 and os.path.basename(args[0]) in SHELLS and flags
            and all(re.fullmatch(r"-[lc]+", flag) for flag in flags) and any("c" in flag for flag in flags)):
        return args[-1]
    return None


def _write_all(fd: int, data: bytes) -> None:
    try:
        while data:
            data = data[os.write(fd, data):]
    except OSError:
        pass  # the provider stopped reading: nothing to copy to it any more


def validation_command(command: str, approved) -> str | None:
    """Match a planned command with optional output-only wrappers. Never execute shell supplied suffixes."""
    for check in approved:
        if command.strip() == check:
            return check
        if not command.startswith(check + " "):
            continue
        suffix = command[len(check):].strip()
        if suffix.startswith("2>&1"):
            suffix = suffix[4:].strip()
        if not suffix:
            return check
        # Managed validation returns the runner's status and full evidence, even when a display filter was requested.
        if not suffix.startswith("|") or any(c in suffix for c in "\n;`$&<>"):
            continue
        try:
            lexer = shlex.shlex(suffix[1:], posix=True, punctuation_chars="|")
            lexer.whitespace_split = True
            words = list(lexer)
        except ValueError:
            continue
        filters, current = [], []
        for word in words + ["|"]:
            if word == "|":
                filters.append(current)
                current = []
            else:
                current.append(word)
        def display_filter(args):
            if not args:
                return False
            if args[0] in ("tail", "head"):
                return bool(re.fullmatch(r"(?:-n )?-?\d+", " ".join(args[1:])))
            return (args[0] == "grep" and len(args) in (2, 3)
                    and (len(args) == 2 or re.fullmatch(r"-[vEF]+", args[1])))
        if filters and all(display_filter(args) for args in filters):
            return check
    return None


def request_validation(address: str, command: str) -> dict | None:
    """Offer an exact shell command to the coordinator. Only it can return reusable validation."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1)
        try:
            client.connect(address)
        except OSError:
            return None
        try:
            client.settimeout(None)
            client.sendall(json.dumps({"command": command, "cwd": os.getcwd()}).encode() + b"\n")
            with client.makefile("rb") as reader:
                reply = json.loads(reader.readline(256_000))
            return reply if reply.get("handled") else None
        except (OSError, ValueError, AttributeError):
            # The coordinator may already have run the check. Never invoke it again on a lost response.
            return {"output": "Harmony lost the validation response. Read the coordinator's log.\n", "exit_code": 1}


def main(args: list[str]) -> int:
    if not args:
        return 0
    command = _command_string(args)
    if (command is not None and command.lstrip().startswith("python3 -B -m unittest discover -s ")
            and (address := os.environ.get(VALIDATION_SOCKET_ENV))):
        reply = request_validation(address, command.strip())
        if reply is not None:
            output = reply["output"].encode()
            _write_all(1, output)
            with contextlib.suppress(KeyError, OSError):
                with open(os.environ[LOG_ENV], "ab") as log:
                    log.write(output)
            return reply["exit_code"]
    argv = _argv(args)
    try:
        log = os.open(os.environ[LOG_ENV], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    except (KeyError, OSError):
        os.execvp(argv[0], argv)  # no copy possible: exactly the command, as without the prefix
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    try:
        child = subprocess.Popen(argv, stdout=out_w, stderr=err_w)
    except OSError as exc:
        print(f"{argv[0]}: {exc.strerror or exc}", file=sys.stderr)
        return 127
    finally:
        os.close(out_w)
        os.close(err_w)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda signum, _frame: child.poll() is None and child.send_signal(signum))
    targets, partial = {out_r: 1, err_r: 2}, {out_r: b"", err_r: b""}
    # A test runner's output is held for the provider (which only sees it once the command returns anyway), so a
    # large one can be handed over bounded; the command log still gets every line as it is printed.
    held = [] if command is not None and TEST_RUNNER_RE.search(command) else None
    held_bytes = 0
    spill = None  # [path, fd, bytes saved] once the held output outgrew HELD_BYTES and went to its full-output file

    def copy(fd: int, data: bytes) -> None:
        text = partial[fd] + data
        cut = text.rfind(b"\n") + 1 if len(text) <= PARTIAL else len(text)
        partial[fd] = text[cut:]
        if cut:
            _write_all(log, text[:cut])

    def save(data: bytes) -> None:
        """Append to the spilled full output. If it cannot be, what it holds and the rest reach the provider as
        printed: a bounded view never names an incomplete copy."""
        nonlocal spill
        try:
            _save_all(spill[1], data)
            spill[2] += len(data)
            return
        except OSError:
            path, fd, size = spill
            spill = None
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError), open(path, "rb") as saved:
            while size > 0 and (block := saved.read(min(65536, size))):
                _write_all(1, block)
                size -= len(block)
        with contextlib.suppress(OSError):
            os.unlink(path)
        _write_all(1, data)

    def spill_out() -> None:
        """Move the held output to its full-output file, where the rest of it goes too (save), so a very large test
        run still reaches the provider bounded while memory stays bounded; without the file, release it as printed."""
        nonlocal held, spill
        path = _full_output(os.environ[LOG_ENV])
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except OSError:
            release(False)
            return
        chunks, held, spill = held, None, [path, fd, 0]
        for target, data in chunks:
            if spill is None:
                _write_all(target, data)
            else:
                save(data)

    def release(bound: bool) -> None:
        """Hand the held output to the provider: bounded when it is a large test run whose complete copy could be
        saved, else exactly as printed, in order, each part to its own stream. A spilled output is always bounded."""
        nonlocal held, spill
        if spill is not None:
            path, fd, size = spill
            spill = None
            with contextlib.suppress(OSError):
                os.close(fd)
            try:
                text, unread = _spilled_text(path, size)
                view = bounded_test_output(text, path, force=True, unread=unread)
            except OSError:
                view = f"[Harmony: test output bounded; it could not be read back for a view. Full output: {path}]\n"
            _write_all(1, view.encode())
            return
        chunks, held = held, None
        if not chunks:
            return
        view = None
        if bound:
            raw = b"".join(data for _, data in chunks)
            full = _full_output(os.environ[LOG_ENV])
            view = bounded_test_output(raw.decode(errors="replace"), full)
            if view is not None:
                try:
                    with open(full, "xb") as saved:
                        saved.write(raw)
                except OSError:
                    view = None  # never bounded without the complete copy it names
        if view is None:
            for target, data in chunks:
                _write_all(target, data)
        else:
            _write_all(1, view.encode())

    exited, background = None, False
    while targets:
        for fd in select.select(list(targets), [], [], 0.1)[0]:
            data = os.read(fd, 65536)
            if not data:
                if partial[fd]:
                    _write_all(log, partial[fd] + b"\n")
                os.close(fd)
                del targets[fd]
                continue
            if spill is not None:
                save(data)
            elif held is None:
                _write_all(targets[fd], data)
            else:
                held.append((targets[fd], data))
                held_bytes += len(data)
                if held_bytes > HELD_BYTES:
                    spill_out()
            copy(fd, data)
        if background:
            continue
        if exited is None and child.poll() is not None:
            exited = time.monotonic()
        if exited is not None and targets and time.monotonic() - exited > GRACE_S:
            # Something the command started still holds its output open: a copy keeps passing it on, as it would
            # have reached the provider directly, while this returns the command's own status now.
            release(True)
            if os.fork() == 0:
                background = True
                continue
            break
    if background:
        os._exit(0)
    release(True)
    code = child.wait()
    if code < 0:
        signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

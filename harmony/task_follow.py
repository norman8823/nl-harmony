"""`nlh follow`: one persistent terminal view of the execution Harmony is already running.

Start it once and leave it open. It follows whatever the UI, desktop chat or CLI
starts or approves: queued tasks one after another, reviews, corrections,
validation and idle periods, without being restarted between them.

It only reads. It never starts, claims, dispatches, settles, advances or stops
anything, takes no lock (not even a worker lock's probe) and writes no file, so
stopping it (Ctrl-C, closing the terminal) leaves the execution exactly as it
was, and starting it again simply attaches to the same execution: nothing runs
twice. On attach it shows the last few lines of what is running now, then
everything new as it is written.

What it reads, each from the file its writer already keeps:

    executions/<task>.json        the execution ledger: workflow state, phases,
                                  recovery and validation results
                                  (task_execution.execution_view gives the label)
    execution-queue/queue.json    the queue: running, next, parked and paused tasks
    <runs>/<run>.stream.jsonl     each provider run's events, written as they
                                  happen by the recorder: messages, the commands
                                  it runs and their output
    executions/<task>/*.log       Harmony's own validation and live-check suites,
                                  written line by line while they run
                                  (task_evidence.run_suite)
    executions/<task>.<wf>.log    the worker's own messages (its copy of the
                                  provider stream is skipped: the stream file has it)
    executions/<task>/<run>.commands.log
                                  a phase's shell command output, copied line
                                  by line while each command runs (command_tee.py:
                                  a Claude phase's shell prefix, a Codex phase's
                                  zsh startup; a Codex log links to its sandbox's
                                  temporary directory)
    executions/delivery.log       local delivery of reviewed results

Every status line names one of five states: RUNNING (a phase or check is in
flight), WAITING (approval, a release gate or a queue turn), BLOCKED (a human
decision is needed: stopped, failed, recovery required, uncertain, parked or a
paused queue), FINISHED (completed, cancelled or superseded) and IDLE (nothing
to follow). Output appears while it is printed: a phase's commands and tests
(lines marked ┆, Claude's and Codex's alike) and Harmony's own suites. A command
whose output did not reach the log (a user's own shell prefix, a shell other than
zsh for Codex) shows it when the command returns; meanwhile the follower names
the command it is waiting on.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, TextIO

from harmony import task_execution as te
from harmony import observability_freshness as freshness, task_queue

RUNNING, WAITING, BLOCKED, FINISHED, IDLE = "RUNNING", "WAITING", "BLOCKED", "FINISHED", "IDLE"
CATEGORIES = {
    "running": RUNNING, "launching": RUNNING, "pending": RUNNING, "between_phases": RUNNING,
    "awaiting_approval": WAITING, "awaiting_gate": WAITING,
    "stopped": BLOCKED, "recovery_required": BLOCKED, "uncertain": BLOCKED, "failed": BLOCKED,
    "review_failed": BLOCKED, "launch_failed": BLOCKED, "start_interrupted": BLOCKED,
    "completed": FINISHED, "cancelled": FINISHED, "superseded": FINISHED,
}
COLORS = {RUNNING: "32", WAITING: "33", BLOCKED: "31", FINISHED: "36", IDLE: "2"}
POLL_S = 0.5            # files are tailed this often
STATUS_S = 2.0          # ledgers, live runs and the queue are re-read this often
QUIET_S = 60.0          # a running phase with no new output for this long gets a "still running" line
SUITE_STALE_S = 300.0   # a suite log with no result and no write for this long is no proof of a running suite
MAX_READ = 1 << 20      # at most this much of one file per poll; the rest follows on the next
BACKLOG_BYTES = 256 << 10
RESULT_HEAD, RESULT_TAIL = 6, 18
TEXT_LINES = 40
WIDTH = 400


def _clip(text: str, width: int = WIDTH) -> str:
    text = text.rstrip("\r")
    return text if len(text) <= width else text[:width - 1] + "…"


def _lines(text: object) -> list[str]:
    return [_clip(line) for line in str(text or "").splitlines()]


def _excerpt(lines: list[str], head: int = RESULT_HEAD, tail: int = RESULT_TAIL) -> list[str]:
    if len(lines) <= head + tail + 1:
        return lines
    return lines[:head] + [f"… {len(lines) - head - tail} more lines …"] + (lines[-tail:] if tail else [])


def _tool_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(block.get("text") or "") for block in content
                         if isinstance(block, dict) and block.get("type") == "text")
    return ""


def _tool_call(name: str, args: dict) -> str:
    if name == "Bash":
        return "$ " + _clip(" ".join(str(args.get("command") or "").split()))
    for key in ("file_path", "path", "pattern", "url", "query", "description", "prompt"):
        if isinstance(args.get(key), str):
            return f"→ {name} {_clip(' '.join(args[key].split()), 200)}"
    return f"→ {name}"


def render_event(event: dict, *, command_shown: bool = False, shown_live: frozenset = frozenset()) -> list[str]:
    """The public lines of one provider stream event (Claude stream-json or Codex exec --json).

    `command_shown`: a Codex command's completion whose start was already shown repeats only its output.
    `shown_live`: the tool calls (Claude) or command items (Codex) whose output the phase's command log already
    showed while they ran; their result is one line, not the same output again."""
    kind = event.get("type")
    out: list[str] = []
    if kind == "system" and event.get("subtype") == "init":
        out.append(f"session started ({event.get('model') or 'model not reported'})")
    elif kind == "assistant":
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and str(block.get("text") or "").strip():
                out += _excerpt(_lines(block["text"]), TEXT_LINES, 0)
            elif block.get("type") == "tool_use":
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                out.append(_tool_call(str(block.get("name") or "tool"), args))
    elif kind == "user":
        for block in (event.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                mark = "✗ " if block.get("is_error") else ""
                if block.get("tool_use_id") in shown_live:
                    out.append(f"  │ {mark}returned" + (" an error" if mark else "") + " (its output is shown live, ┆)")
                    continue
                body = _excerpt(_lines(_tool_text(block.get("content"))))
                out += [f"  │ {mark}{line}" for line in body] or ([f"  │ {mark}(no output)"] if mark else [])
    elif kind == "result":
        seconds = (event.get("duration_ms") or 0) / 1000
        out.append(f"provider finished: {event.get('subtype') or 'result'}"
                   + (" (error)" if event.get("is_error") else "") + (f" after {seconds:.0f}s" if seconds else ""))
    elif kind in ("item.started", "item.completed"):
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        itype, started = item.get("type"), kind == "item.started"
        if itype == "command_execution":
            if started or not command_shown:
                out.append("$ " + _clip(str(item.get("command") or "")))
            failed = item.get("exit_code") not in (None, 0)
            if not started and str(item.get("id")) in shown_live:
                out.append("  │ " + (f"✗ returned exit {item.get('exit_code')}" if failed else "returned")
                           + " (its output is shown live, ┆)")
            elif not started:
                out += [f"  │ {line}" for line in _excerpt(_lines(item.get("aggregated_output")))]
                if failed:
                    out.append(f"  │ ✗ exit {item.get('exit_code')}")
        elif itype == "agent_message" and not started:
            out += _excerpt(_lines(item.get("text")), TEXT_LINES, 0)
        elif itype == "file_change" and not started:
            out += [f"→ {c.get('kind') or 'change'} {c.get('path')}" for c in item.get("changes") or []
                    if isinstance(c, dict)]
        elif itype == "mcp_tool_call" and started:
            out.append(f"→ {item.get('server')}.{item.get('tool')}")
        elif itype == "web_search" and started:
            out.append(f"→ search {_clip(str(item.get('query') or ''), 200)}")
    elif kind in ("turn.failed", "error"):
        error = event.get("error") if isinstance(event.get("error"), dict) else {}
        out.append("✗ " + _clip(str(error.get("message") or event.get("message") or kind)))
    prefix = "  ↳ " if event.get("parent_tool_use_id") else ""  # a subagent's activity
    return [prefix + line for line in out]


class Tail:
    """Complete lines appended to one file since the last read; a truncated or replaced file is read again.

    With `backlog` (attaching to a file already being written) reading starts at its end, and `backlog` holds its
    last few complete lines."""

    def __init__(self, path: Path, *, backlog: int | None = None):
        self.path, self.offset, self.partial, self.identity, self.backlog = Path(path), 0, b"", None, []
        self.unreadable = False
        if backlog is None:
            return
        try:
            with open(self.path, "rb") as handle:
                stat = os.fstat(handle.fileno())
                start = max(0, stat.st_size - BACKLOG_BYTES)
                handle.seek(start)
                data = handle.read(stat.st_size - start)
        except FileNotFoundError:
            return
        except OSError:
            self.unreadable = True
            return
        lines = data.split(b"\n")
        self.partial = lines.pop()
        if start:
            lines = lines[1:]  # cut by the backlog window
        self.offset, self.identity = start + len(data), (stat.st_ino, stat.st_dev)
        self.backlog = [line.decode("utf-8", "replace") for line in lines[-backlog:]] if backlog else []

    def read(self) -> list[str]:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            self.unreadable = self.identity is not None
            return []
        except OSError:
            self.unreadable = True
            return []
        self.unreadable = False
        if (self.identity is not None and (stat.st_ino, stat.st_dev) != self.identity) or stat.st_size < self.offset:
            self.offset, self.partial = 0, b""
        self.identity = (stat.st_ino, stat.st_dev)
        if stat.st_size == self.offset:
            return []
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.offset)
                data = handle.read(min(stat.st_size - self.offset, MAX_READ))
        except OSError:
            self.unreadable = True
            return []
        self.offset += len(data)
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        return [line.decode("utf-8", "replace") for line in lines]


class Source:
    """One followed file, the task it belongs to and how its lines are shown."""

    def __init__(self, path: Path, label: str, kind: str, task_id: int | None, tail: Tail):
        self.path, self.label, self.kind, self.task_id, self.tail = path, label, kind, task_id, tail
        self.commands: set[str] = set()
        self.running: dict[str, str] = {}      # stream: commands started and not yet returned, id -> command
        self.live: Source | None = None        # stream: the same phase's command log (kind "commands")
        self.marks: dict[str, int] = {}        # stream: Bash call id -> lines its command log had shown at its start
        self.lines = 0                         # lines shown from this source
        self.pending: list[str] = []           # commands: read in this pass, shown after its stream's lines

    def render(self, raw: str) -> list[str]:
        if self.kind == "stream":
            try:
                event = json.loads(raw)
            except ValueError:
                return [_clip(raw)] if raw.strip() else []
            if not isinstance(event, dict):
                return []
            return render_event(event, command_shown=self._command_shown(event), shown_live=self._shown_live(event))
        if self.kind == "commands":
            return [f"  ┆ {_clip(raw)}"]  # a command's own output, as it printed it (blank lines included)
        text = raw.strip()
        if self.kind == "worker" and text.startswith("{"):
            return []  # the recorder's copy of the provider stream: shown from the stream file
        return [_clip(raw)] if text else []

    def _command_shown(self, event: dict) -> bool:
        """Whether this Codex command item was shown before (its start, or an earlier event of it)."""
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if item.get("type") != "command_execution":
            return False
        shown = str(item.get("id")) in self.commands
        self.commands.add(str(item.get("id")))
        return shown

    def _shown_live(self, event: dict) -> frozenset:
        """The Bash calls (Claude) and command items (Codex) whose command log has shown output since they started;
        also tracks those running."""
        # The log's lines read in this pass count too: they are shown right after this stream's lines.
        live = self.live.lines + len(self.live.pending) if self.live is not None else 0
        shown = set()
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if item.get("type") == "command_execution":
            item_id = str(item.get("id"))
            if event.get("type") == "item.started":
                self.marks[item_id] = live
                self.running[item_id] = str(item.get("command") or "")
            elif event.get("type") == "item.completed":
                self.running.pop(item_id, None)
                mark = self.marks.pop(item_id, None)
                if mark is not None and live > mark:
                    shown.add(item_id)
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                self.marks[str(block.get("id"))] = live
                self.running[str(block.get("id"))] = str(args.get("command") or "")
            elif block.get("type") == "tool_result":
                self.running.pop(str(block.get("tool_use_id")), None)
                mark = self.marks.pop(str(block.get("tool_use_id")), None)
                if mark is not None and live > mark:
                    shown.add(block.get("tool_use_id"))
        return frozenset(shown)


def _ago(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


class Follower:
    """Polls the project's execution files and writes what changed. `poll` is one pass; `run` loops."""

    def __init__(self, workflow_dir: Path, runs_dir: Path | None, project_root: Path, out: TextIO, *,
                 task_id: int | None = None, backlog: int = 12, color: bool = False,
                 clock: Callable[[], float] = time.monotonic):
        self.workflow, self.runs_dir, self.root = Path(workflow_dir), runs_dir, Path(project_root)
        self.out, self.only, self.backlog, self.color, self.clock = out, task_id, backlog, color, clock
        self.board = te.store.Board(self.workflow, self.root)  # read only: tickets and their approval requests
        self.executions = self.workflow / "executions"
        self.sources: dict[Path, Source] = {}   # followed now
        self.retired: dict[Path, Source] = {}   # read to the end; kept so a return resumes, never repeats
        self.states: dict[int, tuple] = {}      # task -> (category, state, workflow, phase, active)
        self.attempts: dict[int, dict[str, str]] = {}
        self.recoveries: dict[int, tuple] = {}
        self.evidence: dict[int, set] = {}
        self.titles: dict[int, str | None] = {}
        self.ledger_marks: dict[int, int | None] = {}
        self.queue_line: tuple | None = None
        self.status_checked = float("-inf")
        self.last_output: dict[int, float] = {}
        self.quiet_said: dict[int, float] = {}
        self.run_health: dict[str, int] = {}
        self.read_health: dict[str, int] = {}
        self.attached = self.idle_said = False

    # -- output ------------------------------------------------------------------------------------------------

    def emit(self, line: str) -> None:
        self.out.write(line + "\n")

    def status(self, category: str, text: str) -> None:
        tag = f"[{category}]"
        if self.color:
            tag = f"\033[{COLORS[category]};1m{tag}\033[0m"
        self.emit(f"{dt.datetime.now():%H:%M:%S} ══ {tag} {text}")

    def note(self, text: str) -> None:
        self.emit(f"{dt.datetime.now():%H:%M:%S} ── {text}")

    def _title(self, task_id: int) -> str:
        if task_id not in self.titles:
            try:
                ticket = json.loads((self.workflow / "tickets" / f"{task_id}.json").read_text(encoding="utf-8"))
                self.titles[task_id] = ticket.get("title") if isinstance(ticket, dict) else None
            except (OSError, ValueError):
                self.titles[task_id] = None
        title = self.titles[task_id]
        return f"Task #{task_id}" + (f" «{_clip(str(title), 80)}»" if title else "")

    # -- tasks ---------------------------------------------------------------------------------------------------

    def _ledger_ids(self) -> list[int]:
        try:
            names = [p.name for p in self.executions.iterdir()]
        except OSError:
            return []
        return sorted(int(n[:-5]) for n in names if n.endswith(".json") and n[:-5].isdigit())

    def _check_tasks(self, live: list[dict], now: float) -> None:
        live_tasks = {int(r["task_id"]) for r in live if str(r.get("task_id") or "").isdigit()}
        for task_id in sorted(set(self._ledger_ids()) | live_tasks):
            if self.only is not None and task_id != self.only:
                continue
            try:
                mark = (self.executions / f"{task_id}.json").stat().st_mtime_ns
            except OSError:
                mark = None
            previous = self.states.get(task_id)
            if (self.attached and mark == self.ledger_marks.get(task_id) and task_id not in live_tasks
                    and not (previous and previous[4])):
                continue  # nothing of it changed and no workflow of it is active
            self.ledger_marks[task_id] = mark
            try:
                ledger = te.Ledger(self.workflow, task_id).load()
            except te.ExecutionError:
                ledger = {}
            view = te.execution_view(self.workflow, self.runs_dir, task_id, live=live)
            self._follow_task(task_id, view, ledger, live, now)

    def _suite_logs(self, task_id: int, workflow_id: str, ledger: dict) -> list[tuple[Path, bool]]:
        """The workflow's validation and live-check logs, each with whether its result is recorded yet."""
        folder = self.executions / str(task_id)
        if not folder.is_dir():
            return []
        recorded = {str(r.get("log")) for r in (ledger.get("validation_evidence") or {}).values()
                    if isinstance(r, dict)}
        logs = sorted(log for pattern in (f"{workflow_id}-validate-*.log", f"{workflow_id}-live-*.log")
                      for log in folder.glob(pattern) if not log.name.endswith(".commands.log"))
        return [(log, os.path.relpath(log, self.root) in recorded) for log in logs]

    def _suite_running(self, logs: list[tuple[Path, bool]], workflow_id: str) -> str | None:
        """The check whose log has no recorded result yet and was written recently, if any."""
        newest = None
        for log, recorded in logs:
            try:
                age = time.time() - log.stat().st_mtime
            except OSError:
                continue
            if not recorded and age < SUITE_STALE_S and (newest is None or age < newest[0]):
                newest = (age, log)
        return self._suite_label(workflow_id, newest[1]) if newest else None

    @staticmethod
    def _suite_label(workflow_id: str, log: Path) -> str:
        return log.stem[len(workflow_id) + 1:].rsplit("-", 1)[0]

    def _follow_task(self, task_id: int, view: dict | None, ledger: dict, live: list[dict], now: float) -> None:
        active = ledger.get("active") if isinstance(ledger.get("active"), dict) else None
        workflow_id = (active or {}).get("workflow_id")
        attempts = [a for a in (active or {}).get("attempts") or [] if isinstance(a, dict)]
        current = attempts[-1] if attempts else None
        logs = self._suite_logs(task_id, workflow_id, ledger) if workflow_id else []
        if view is None:
            self.states.pop(task_id, None)
        else:
            state, label = view.get("state"), view.get("label") or view.get("state")
            suite = self._suite_running(logs, workflow_id)
            if suite and state in ("launching", "uncertain", "between_phases"):
                # Between provider phases the worker runs Harmony's own checks: the ledger is not touched meanwhile.
                state, label = "running", "running Harmony's validation"
            category = CATEGORIES.get(state, BLOCKED)
            if state == "running" and not suite:
                samples = [run.get("activity") or {} for run in live if str(run.get("task_id")) == str(task_id)
                           and (run.get("active") or {}).get("confirmed") is True]
                if samples and not any(sample.get("state") == "fresh" for sample in samples):
                    since = max((sample.get("measured_at") or sample.get("quiet_since") or 0 for sample in samples), default=0)
                    state = "quiet"
                    label = f"quiet since {dt.datetime.fromtimestamp(since):%H:%M:%S}" if since else "no model activity recorded"
            phase = None
            if category == RUNNING and suite:
                phase = suite
            elif category == RUNNING and current and current.get("state") in ("prepared", "invoking"):
                model = f" {current['model']}" if current.get("model") else ""
                phase = f"{current.get('node')} ({current.get('role')}, {current.get('provider')}{model})"
            elif category == RUNNING and view.get("node"):
                phase = str(view["node"])
            key = (category, state, view.get("workflow_id"), phase, bool(view.get("active")))
            show = self.attached or view.get("active") or state == "awaiting_approval"
            if self.states.get(task_id) != key and show:
                text = f"{self._title(task_id)}: {label}" + (f" · {phase}" if phase else "")
                if view.get("workflow_id"):
                    text += f" · workflow {view['workflow_id']}"
                if category != RUNNING and view.get("reason"):
                    text += f"\n         {_clip(str(view['reason']), 600)}"
                if view.get("next_action"):
                    text += f"\n         next: {_clip(str(view['next_action']), 400)}"
                self.status(category, text)
                self.last_output[task_id] = now
                self.quiet_said.pop(task_id, None)
            self.states[task_id] = key
        self._follow_attempts(task_id, attempts)
        self._follow_recovery(task_id, active)
        self._follow_evidence(task_id, ledger)
        if workflow_id:
            self._want(self.executions / f"{task_id}.{workflow_id}.log", f"#{task_id} worker", "worker", task_id)
            for log, recorded in logs:
                self._want(log, f"#{task_id} {self._suite_label(workflow_id, log)}", "suite", task_id,
                           current=not recorded)
            for attempt in attempts:
                if attempt.get("stream"):
                    label = f"#{task_id} {attempt.get('node')}"
                    stream = self._want(Path(str(attempt["stream"])), label, "stream", task_id,
                                        current=attempt is current)
                    if attempt.get("run_id") and attempt.get("provider") in ("claude", "codex"):
                        stream.live = self._want(te.command_log(self.workflow, task_id, str(attempt["run_id"])),
                                                 label, "commands", task_id, current=attempt is current)
        for run in live:
            if str(run.get("task_id")) == str(task_id) and self.runs_dir is not None and run.get("run_id"):
                self._want(Path(self.runs_dir) / f"{run['run_id']}.stream.jsonl",
                           f"#{task_id} {run.get('role') or 'run'}", "stream", task_id, current=True)

    def _follow_attempts(self, task_id: int, attempts: list[dict]) -> None:
        seen = self.attempts.setdefault(task_id, {})
        for attempt in attempts:
            run_id, state = str(attempt.get("run_id")), str(attempt.get("state"))
            before = seen.get(run_id)
            seen[run_id] = state
            if before == state or (not self.attached and state not in ("prepared", "invoking")):
                continue
            node = f"#{task_id} {attempt.get('node')}"
            if attempt.get("role") == "validator":
                if before is None:
                    self.note(f"{node}: Harmony's validation found failing checks; they go back to correction")
            elif state in ("prepared", "invoking"):
                if before is None:
                    model = f" {attempt['model']}" if attempt.get("model") else ""
                    self.note(f"{node} started: {attempt.get('role')} on {attempt.get('provider')}{model}"
                              f" (run {run_id})")
            else:
                code = attempt.get("exit_code")
                self.note(f"{node} ended: {state}" + (f" (exit {code})" if code is not None else ""))

    def _follow_recovery(self, task_id: int, active: dict | None) -> None:
        events = [e for e in ((active or {}).get("recovery") or {}).get("events") or [] if isinstance(e, dict)]
        workflow_id = (active or {}).get("workflow_id")
        before = self.recoveries.get(task_id)
        self.recoveries[task_id] = (workflow_id, len(events))
        if not self.attached:
            return
        shown = before[1] if before and before[0] == workflow_id else 0
        for event in events[shown:]:
            kind = str(event.get("kind") or "recovery").replace("_", " ")
            self.note(f"#{task_id} {kind}: {_clip(str(event.get('reason') or ''), 600)}")

    def _follow_evidence(self, task_id: int, ledger: dict) -> None:
        records = [r for r in (ledger.get("validation_evidence") or {}).values() if isinstance(r, dict)]
        keys = {(str(r.get("id")), str(r.get("at")), str(r.get("log"))) for r in records}
        known = self.evidence.get(task_id)
        self.evidence[task_id] = keys
        if known is None and not self.attached:
            return
        for record in records:
            if (str(record.get("id")), str(record.get("at")), str(record.get("log"))) in (known or set()):
                continue
            self.note(f"#{task_id} check {record.get('id')}: {str(record.get('state')).upper()}"
                      f" — {_clip(str(record.get('why') or ''), 400)}" + (f" (log {record['log']})"
                                                                           if record.get("log") else ""))

    # -- queue -------------------------------------------------------------------------------------------------

    def _check_queue(self) -> None:
        """The queue's line from its own file and the tasks' states. Not task_queue.view: that judges the current
        entry by probing worker locks, and the follower never touches a lock."""
        qstore = task_queue.QueueStore(self.workflow)
        if not qstore.path.exists():
            return  # no queue was ever used here
        try:
            doc = qstore.load()
        except task_queue.QueueError as exc:
            line = (BLOCKED, f"queue: {exc.message}")
        else:
            def task(task_id: int) -> str:
                state = self.states.get(task_id)
                pending = (state and state[1] == "awaiting_approval") or task_queue._pending_execution(
                    self.board, task_id) is not None
                return f"#{task_id}" + (" (awaiting approval)" if pending else "")
            waiting = ", ".join(task(e["task_id"]) for e in doc["entries"])
            parked = "; ".join(f"#{p['task_id']} ({_clip(str(p.get('reason') or 'stopped'), 200)})"
                               for p in doc.get("parked") or [] if p.get("task_id") != (doc.get("paused") or {})
                               .get("task_id"))
            if doc.get("paused"):
                line = [BLOCKED, f"queue paused at Task #{doc['paused'].get('task_id')}: "
                                 f"{_clip(str(doc['paused'].get('reason') or ''), 600)} · decide it in Harmony"]
            elif doc.get("current"):
                line = [RUNNING, f"queue running Task #{doc['current'].get('task_id')}"]
            elif waiting:
                line = [WAITING, "queue waiting for its next task to be approved or started"]
            elif parked:
                line = [BLOCKED, "queue stopped: parked tasks need your decision"]
            else:
                line = [IDLE, "queue empty"]
            if waiting:
                line[1] += f" · next: {waiting}"
            if parked:
                line[1] += f" · parked, needs your decision: {parked}"
            line = tuple(line)
        if line != self.queue_line:
            self.queue_line = line
            if self.attached or line[0] != IDLE:
                self.status(*line)

    # -- files -------------------------------------------------------------------------------------------------

    def _want(self, path: Path, label: str, kind: str, task_id: int | None, *, current: bool = False) -> Source:
        if kind != "commands":  # a command log has one name only; a Codex one links to where its sandbox writes it
            path = Path(os.path.realpath(path))  # one file under two spellings (a ledger's and a live run's) is one
        if path in self.sources:
            return self.sources[path]
        if path in self.retired:  # followed before: resume where it was left, never repeat it
            source = self.sources[path] = self.retired.pop(path)
            return source
        if self.attached:
            tail = Tail(path)
            if kind == "suite" and current:
                self.note(f"{label}: Harmony is running this check (log {os.path.relpath(path, self.root)})")
        else:  # attaching to work already under way: the last lines of what runs now, nothing older
            tail = Tail(path, backlog=self.backlog if current else 0)
        source = self.sources[path] = Source(path, label, kind, task_id, tail)
        if tail.backlog:
            self.note(f"{label}: attached; its last " + ("command output" if kind == "commands" else "lines")
                      + " so far")
            self._show(source, tail.backlog)
        return source

    def _show(self, source: Source, raw_lines: list[str]) -> bool:
        shown = False
        for raw in raw_lines:
            for line in source.render(raw):
                self.emit(f"{source.label} │ {line}")
                source.lines += 1
                shown = True
        return shown

    # -- loop --------------------------------------------------------------------------------------------------

    def _live(self) -> list[dict]:
        self.run_health = {}
        if self.runs_dir is None:
            return []
        reader = te.run_observability
        snapshot = reader.record_snapshot(self.runs_dir, health=self.run_health)
        runs = reader.live_runs(self.runs_dir, snapshot=snapshot)
        return [r for r in runs if self.only is None or str(r.get("task_id")) == str(self.only)]

    def poll(self, *, force_status: bool = False) -> None:
        now = self.clock()
        if force_status or now - self.status_checked >= STATUS_S:
            self.status_checked = now
            live = self._live()
            self._check_tasks(live, now)
            if self.only is None:
                self._check_queue()
                self._want(self.executions / "delivery.log", "delivery", "worker", None)
            self.attached = True
            self._idle()
        for source in self.sources.values():
            if source.kind == "commands":  # read first, shown after its stream: a quick command's result is
                source.pending = source.tail.read()  # then known to have been shown live
        for path, source in list(self.sources.items()):
            if source.kind == "commands":
                read, source.pending = source.pending, []
            else:
                read = source.tail.read()
            if self._show(source, read) and source.task_id is not None:
                self.last_output[source.task_id] = now
                self.quiet_said.pop(source.task_id, None)
            if not read and not source.tail.unreadable and source.task_id is not None and self.states.get(source.task_id, (None,))[0] != RUNNING:
                self.retired[path] = self.sources.pop(path)  # read to the end of a phase that no longer runs
        health = dict(self.run_health)
        for source in self.sources.values():
            if source.tail.unreadable:
                freshness.note_failure(health, "logs")
        if health != self.read_health:
            self.read_health = health
            if health:
                self.note("Observability read health · unreadable " + ", ".join(f"{count} {name}" for name, count in health.items()))
        self._quiet(now)
        self.out.flush()

    def _idle(self) -> None:
        busy = any(state[0] in (RUNNING, WAITING) and state[4] for state in self.states.values()) \
            or (self.queue_line is not None and self.queue_line[0] != IDLE)
        if busy:
            self.idle_said = False
        elif not self.idle_said:
            self.idle_said = True
            what = f"Task #{self.only}" if self.only is not None else "a task"
            self.status(IDLE, f"nothing is running; still following — when {what} is started or approved in "
                              "Harmony it appears here")

    def _quiet(self, now: float) -> None:
        for task_id, state in self.states.items():
            if state[0] != RUNNING or state[1] == "quiet":
                continue
            since = self.last_output.setdefault(task_id, now)
            said = self.quiet_said.get(task_id, since)
            if now - since >= QUIET_S and now - said >= QUIET_S:
                self.quiet_said[task_id] = now
                phase = f" {state[3]}" if state[3] else ""
                running = [(s, command) for s in self.sources.values() if s.task_id == task_id and s.kind == "stream"
                           for command in s.running.values()]
                waiting = ""
                if running:
                    stream, command = running[-1]
                    waiting = f"; waiting on $ {_clip(' '.join(command.split()), 200)}"
                    if stream.live is None:  # no command log: its provider reports the output only on return
                        waiting += " (its provider reports the output when it returns)"
                self.note(f"#{task_id}{phase} still running; no new output for {_ago(now - since)}{waiting}")

    def run(self, *, once: bool = False) -> int:
        scope = f"Task #{self.only}" if self.only is not None else "every task and the execution queue"
        self.emit(f"Harmony follower: {scope} in {self.root}  (read only; Ctrl-C stops only this view)")
        try:
            self.poll(force_status=True)
            while not once:
                time.sleep(POLL_S)
                self.poll()
        except KeyboardInterrupt:
            self.emit("\nfollower stopped; the execution itself is unaffected and continues")
        except BrokenPipeError:  # the reader went away (e.g. `| head`): nothing to stop but this view
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def follow(project: dict, *, task_id: int | None = None, backlog: int = 12, once: bool = False,
           color: bool | None = None, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    if color is None:
        color = out.isatty() and not os.environ.get("NO_COLOR")
    return Follower(project["workflow_dir"], project["runs_dir"], project["root"], out, task_id=task_id,
                    backlog=backlog, color=color).run(once=once)

#!/usr/bin/env python3
"""Local task board: one command, one loopback URL, no dependencies.

    python3 task-board/server.py        ->  http://127.0.0.1:8765

Standard library only. Loopback-bound, no scheduler and no
task runner: it serves a Kanban view of the Tasks in `.workflow/tickets` and
writes back only the board key and the manual lifecycle fields `store.py`
allows (title, details, status, closure record, history). It never executes,
merges or publishes a Task, never authorizes one, and never reaches the network.

Endpoints
  GET  /                  the board
  GET  /api/board         every canonical Task as a card; a DONE Task, and an
                          active one with run records, also carries
                          `observability`: its compact run line computed by
                          direct-workflow/run_observability.py
  GET  /api/observability per task with run records: per-invocation usage by
                          provider, exact model id and role (fresh input,
                          cache reads/writes, output, cached share), running
                          snapshots with a confirmed-active proof (context,
                          cumulative tokens, time series, last measured
                          time) and graph phases; read-only
  GET  /api/board/<id>    the selected Task's card exactly as /api/board shows
                          it, without reading every other card (Inspect)
  GET  /api/observability/<id>  that Task's /api/observability entry (`task`,
                          null without records) and every live run (`live`)
  GET  /help/troubleshooting  docs/troubleshooting.md as a read-only page
  GET  /api/inspect/<id>  read-only engineering report from tickets and captured run streams
  GET  /api/quota         weekly allowance remaining per provider, from official
                          sources only (direct-workflow/quota_telemetry.py):
                          Codex app-server, read by one background worker at
                          start and every minute (requests never wait for
                          it), and Claude's CLI /usage, read every 5 minutes
                          by one Companion per installation, with the Claude
                          status-line snapshot as fallback; read-only
  POST /api/tasks         add a Task: through the repo's intake allocator when
                          it is installed (unassessed => BLOCKED at intake),
                          otherwise a canonical BACKLOG ticket under the next
                          unused id, with no authorization
  PATCH /api/tasks/<id>   update board metadata and the canonical title,
                          details (scope.summary) and status; never to DONE
                          or CANCELLED, and never the status of a DONE or
                          CANCELLED task (409)
  GET  /api/tasks/<id>/checkpoint  the selected task's compact continuation
                          context (?known_context_version=V returns a small
                          unchanged envelope; &force=true always the full view);
                          read-only, never creates a checkpoint
  PATCH /api/tasks/<id>/checkpoint  revision-checked handoff update
                          ({expected_revision, handoff, reset}); ticket, board,
                          gates and graph untouched
  POST /api/tasks/<id>/done    retired Mark Done: always 409; nothing is closed
  POST /api/tasks/<id>/complete  Codex completion through the declared gates
  POST /api/tasks/<id>/reopen  reopen a DONE or CANCELLED Task to BACKLOG or
                          READY in To Do; nothing is launched
  POST /api/tasks/<id>/cancel  Cancel ({request_id, expected_revision,
                          reason?}): records the barrier at once (idempotent),
                          final (CANCELLED, archived) only once nothing of the
                          task can run; 202 while pending. No force-stop:
                          nothing is killed or signalled (task_cancellation.py)
  POST /api/tasks/<id>/archive|restore  hide a DONE Task in Archived, or show it
                          again; visibility only (id, ticket, history kept)
  POST /api/tasks/archive archive several DONE Tasks, all or none, each at its
                          expected revision
  POST /api/tasks/<id>/approval/request  record a revision-bound approval request
                          (the same store call as `nlh approval request`)
  POST /api/tasks/<id>/return-for-corrections  request (only) the approval to return a
                          passed, unaccepted workflow; repeated, it finishes an approved
                          activation that was interrupted or refused for now
  POST /api/tasks/<id>/approval/final-review  offer the final review again; requests only
  POST /api/tasks/<id>/approval/decide  Approve / Request Changes / Defer exactly
                          one pending request (as `nlh approval decide`); an
                          approved commit, merge or publish is a permission
                          only: nothing here runs git or any other command.
                          An Approve of a Start's task_execute request continues
                          exactly that Start (harmony/task_execution.py)
  POST /api/tasks/<id>/start   Start on a To Do card ({request_id,
                          expected_revision}): the one route that may launch the
                          task's selected-task workflow (or request its
                          execution approval). Every other write, poll and
                          reload is inert: a read only settles a workflow whose
                          worker is gone from the recorder's evidence, never
                          launching anything
  POST /api/tasks/<id>/chat/offer  ({request_id?}) chat's execution offer
                          (task_chat.py): the plan, models, checks, limits and
                          local activation terms bound to the same task_execute
                          request a Start records. Never launches or queues
  POST /api/tasks/<id>/chat/decide  ({request_id, decision, execution_sha,
                          approval_request_id?, binding_token?,
                          expected_revision?, note?}) the user's explicit chat
                          decision on that offer: an approval continues exactly
                          that Start, or queues it while the checkout is busy;
                          retries reconcile the same request, changed terms are
                          re-offered and nothing else is granted
  POST /api/tasks/start   agent intake ({title, details?, scope?,
                          acceptance_criteria?, task_id?, source, external_id?}):
                          an explicit definition is validated and stored with
                          its provenance; none is invented, and a reused card's
                          definition is never changed (409 with the remedy)
  GET  /api/tasks/<id>/readiness  read-only check of everything a paid run
                          needs (definition, state, activity, configuration and
                          models, invocation permissions, cheap environment
                          probes), each problem with a remedy (task_readiness.py)
  POST /api/tasks/<id>/reopen-pre-run  ({expected_revision}) return an eligible
                          unstarted Blocked card to To Do after fresh execution
                          ownership checks. Never grants, requests or starts work
  POST /api/tasks/<id>/definition/propose|save|reject  task preparation, bound to
                          expected_revision: an unreviewed proposal, a human save
                          of a proposal or a typed definition, or a rejection.
                          Only the definition record changes: never Start, a
                          launch intent, a grant or an approval
  POST /api/tasks/<id>/definition/prepare  ({expected_revision}) the saved
                          definition, the current unreviewed proposal, or one
                          copied verbatim from the brief's labelled Acceptance
                          criteria list (unreviewed); else guidance. A Start
                          refused for preparation does the same and returns
                          structured next actions
  POST /api/tasks/<id>/execution/request  ({expected_revision}) request only: the
                          task_execute approval request for the prepared
                          definition, settings, validation and binding. Never a
                          dispatch or launch intent, whatever grant or earlier
                          Start exists; approving it starts nothing (Start does)
  GET  /api/queue         the execution queue: waiting order, each task's
                          eligibility, the queued workflow in flight and why
                          the queue waits or paused; read-only (task_queue.py)
  POST /api/queue/add     Queue on a To Do card ({task_id, expected_revision}):
                          run after the current workflow; requests the task's
                          execution approval (request only) when it needs one
  POST /api/queue/remove|reorder  take a waiting task out, or set the waiting
                          order ({expected_revision} of the queue); tickets are
                          never touched
  POST /api/queue/decide  continue a paused queue ({decision: retry|skip|continue,
                          task_id, expected_revision})
  POST /api/queue/run_again  queue a parked task whose workflow failed once more
                          ({task_id, expected_revision} of the queue): its card
                          returns to To Do and its new execution approval is
                          requested; the failed run stays as history
  POST /api/queue/advance Start queue or Run next ({expected_revision}). The
                          first add with stage_only starts preparation, and
                          approval leaves that queue waiting for Start queue.
                          An advancement dispatches at most one workflow after
                          rechecking the same kickoff conditions as Start.
  GET  /api/queue/notices the queue's terminal outcomes and required decisions
                          for Codex, without marking them delivered; read-only
  POST /api/queue/notices ({via, limit?}) take up the undelivered ones, at most
                          limit, so each is reported once and the rest wait.
                          Grants nothing; not a desktop push
  POST /api/queue/checkpoints  a human's standing authorization for reviewed
                          scoped checkpoints of queued work ({allow,
                          expected_revision}); no push, merge or deployment
  GET  /api/tasks/<id>/evidence?item=  one listed record of a stopped run's
                          account, by id and never by path (task_outcome.py)
  POST /api/tasks/<id>/continuation/prepare ({expected_revision}) request only:
                          the bounded offer derived from the recorded failed
                          review. Grants and starts nothing
  GET  /api/runtime       what this running Companion runs and serves: the
                          sha256 of each loaded Harmony module (as it was when
                          loaded) and served static file. Read-only; local
  POST /api/tasks/<id>/served/verify ({}) Verify served version: check, read
                          only, that the local runtime runs and serves the
                          task's reviewed UI result and renders at desktop and
                          narrow widths. Activates, grants and starts nothing
  POST /api/tasks/<id>/continuation/start ({approval_request_id}) start a
                          continuation already authorized by its task_execute
                          decision once what held it clears, re-checking every
                          guard. It authorizes nothing and cannot start twice
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import functools
import hashlib
import hmac
import html
import json
import os
import posixpath
import re
import shutil
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import store  # noqa: E402
from harmony import onboarding, execution_report, local_mcp, task_execution, task_cancellation, task_readiness  # noqa: E402
from harmony import task_branches, task_chat, task_continuation, task_evidence, task_outcome, task_queue  # noqa: E402
from harmony import __version__, claude_sensor, claude_tracking, observability_freshness  # noqa: E402
from harmony import project_settings, task_projects  # noqa: E402
from harmony.task_projects import card_projects, project_references  # noqa: E402

# The run-record summary is not reimplemented here: the board imports the
# same library the `run_observability.py` CLI uses.
OBSERVABILITY_DIR = HERE.parent / "direct-workflow"
try:
    sys.path.insert(0, str(OBSERVABILITY_DIR))
    import run_observability  # noqa: E402
except ImportError:  # pragma: no cover - the board still works without it
    run_observability = None
try:
    import quota_telemetry  # noqa: E402
except ImportError:  # pragma: no cover
    quota_telemetry = None

HOST = "127.0.0.1"
PORT = 8765


@functools.lru_cache(maxsize=1)
def installed_cli_version(_minute: int) -> str | None:
    """Use the same installed command the operator runs, even for a source Companion."""
    cli = shutil.which("nlh")
    if cli is None:
        return None
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME")}
    try:
        result = subprocess.run([cli, "--version"], env=env, capture_output=True, text=True, check=True, timeout=2)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    match = re.fullmatch(r"nlh ([a-zA-Z0-9][a-zA-Z0-9.+-]{0,39})", result.stdout.strip())
    return match[1] if match else None


STATIC = HERE / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/tour-workflow.png": ("tour-workflow.png", "image/png"),
    "/tour-card-fixtures.json": ("tour-card-fixtures.json", "application/json"),
}

RUNTIME_ROOT = HERE.parent.parent.resolve()  # the folder holding harmony/: a checkout or a runtime artifact
_LOADED: dict[str, str] = {}  # relative path -> sha256 of each Harmony module, as first seen after its import


def _note_loaded() -> None:
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        path = Path(file).resolve() if isinstance(file, str) else None
        if path is None or path.suffix != ".py" or RUNTIME_ROOT not in path.parents:
            continue
        if "tests" in path.relative_to(RUNTIME_ROOT).parts:
            continue
        rel = path.relative_to(RUNTIME_ROOT).as_posix()
        if rel not in _LOADED:
            with contextlib.suppress(OSError):
                _LOADED[rel] = hashlib.sha256(path.read_bytes()).hexdigest()


def runtime_report(board) -> dict:
    """What this running Companion runs and serves, in its own words (task_evidence.verify_served compares it with
    a reviewed checkout): the project it serves, each Harmony module it loaded, hashed as it was right after import,
    so a file replaced on disk without a restart does not read as running; each module of its package it has not
    loaded yet, as it would be imported now (by it, or by a worker it starts from this package); and each static file
    as it is served now."""
    _note_loaded()
    files, served = dict(_LOADED), {}
    for path in sorted((RUNTIME_ROOT / "harmony").rglob("*.py")):
        rel = path.relative_to(RUNTIME_ROOT)
        if "tests" in rel.parts or "__pycache__" in rel.parts or rel.as_posix() in files:
            continue
        with contextlib.suppress(OSError):
            files[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    for url_path, (name, _) in STATIC_FILES.items():
        path = (STATIC / name).resolve()
        if url_path == "/" or RUNTIME_ROOT not in path.parents:
            continue  # "/" serves the same file as /index.html
        try:
            files[path.relative_to(RUNTIME_ROOT).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        served[url_path] = path.relative_to(RUNTIME_ROOT).as_posix()
    return {"kind": task_evidence.RUNTIME_KIND, "build_version": __version__, "project": str(Path(board.project_root).resolve()),
            "root": str(RUNTIME_ROOT), "files": files, "served": served}


_note_loaded()  # everything imported above is what this process runs

MAX_BODY = 256 * 1024

# Setup's help link serves exactly one canonical document. An installed wheel
# carries a build-time copy (setup.py); a source checkout reads docs/ directly.
HELP_PATH = "/help/troubleshooting"
HELP_SOURCES = (HERE.parent / "docs" / "troubleshooting.md",
                HERE.parent.parent / "docs" / "troubleshooting.md")


def _help_slug(text: str, seen: dict) -> str:
    """GitHub-style heading anchor, so in-document links keep working."""
    slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
    count = seen.get(slug, 0)
    seen[slug] = count + 1
    return f"{slug}-{count}" if count else slug


def _help_inline(text: str) -> str:
    """Escape everything; only code, bold and validated links become markup."""
    out = []
    for i, part in enumerate(re.split(r"(`[^`]+`)", text)):
        if i % 2:
            out.append(f"<code>{html.escape(part[1:-1])}</code>")
            continue

        def link(match: re.Match) -> str:
            label, target = match.group(1), html.unescape(match.group(2))
            if target.startswith("https://"):
                return (f'<a href="{html.escape(target)}" target="_blank" '
                        f'rel="noopener noreferrer">{label}</a>')
            if target.startswith("#"):
                return f'<a href="{html.escape(target)}">{label}</a>'
            # Other repository documents are not served; name the file instead.
            name = posixpath.normpath(posixpath.join("docs", target.split("#")[0]))
            return f'{label} (<code>{html.escape(name)}</code> in the Harmony folder)'

        part = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, html.escape(part))
        out.append(re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", part))
    return "".join(out)


def render_help(markdown: str) -> str:
    """Readable HTML for docs/troubleshooting.md's own subset of Markdown."""
    body, seen, lines, i = [], {}, markdown.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
        elif line.startswith("```"):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("```")), len(lines))
            body.append("<pre><code>" + html.escape("\n".join(lines[i + 1:end])) + "</code></pre>")
            i = end + 1
        elif heading := re.match(r"(#{1,3}) (.+)", line):
            level, text = len(heading.group(1)), heading.group(2)
            slug = _help_slug(re.sub(r"[`*]", "", text), seen)
            body.append(f'<h{level} id="{html.escape(slug)}">{_help_inline(text)}</h{level}>')
            i += 1
        elif line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split(" | ")]
                if not all(re.fullmatch(r":?-+:?", c) for c in cells):
                    tag = "th" if not rows else "td"
                    rows.append("<tr>" + "".join(f"<{tag}>{_help_inline(c)}</{tag}>" for c in cells) + "</tr>")
                i += 1
            body.append("<table>" + "".join(rows) + "</table>")
        elif re.match(r"(- |\d+\. )", line):
            tag = "ol" if line[0].isdigit() else "ul"
            items = []
            while i < len(lines) and lines[i].strip():
                if re.match(r"(- |\d+\. )", lines[i]):
                    items.append(re.sub(r"^(- |\d+\. )", "", lines[i]))
                else:
                    items[-1] += " " + lines[i].strip()
                i += 1
            body.append(f"<{tag}>" + "".join(f"<li>{_help_inline(t)}</li>" for t in items) + f"</{tag}>")
        else:
            quote = line.startswith(">")
            para = []
            while (i < len(lines) and lines[i].strip() and lines[i].startswith(">") == quote
                   and not re.match(r"(#|```|\||- |\d+\. )", lines[i])):
                para.append(lines[i].lstrip("> ").strip() if quote else lines[i].strip())
                i += 1
            text = f"<p>{_help_inline(' '.join(para))}</p>"
            body.append(f"<blockquote>{text}</blockquote>" if quote else text)
    return ('<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<meta name="referrer" content="no-referrer">\n<title>Harmony troubleshooting</title>\n'
            '<link rel="stylesheet" href="/styles.css">\n</head>\n<body>\n<main class="help-doc">\n'
            '<p><a href="/">← Back to Harmony Companion</a></p>\n'
            + "\n".join(body) + "\n</main>\n</body>\n</html>\n")


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def allowed_origins(port: int) -> set[str]:
    return {f"http://{host}:{port}" for host in ("127.0.0.1", "localhost", "[::1]")}


def allowed_hosts(port: int) -> set[str]:
    return {f"{host}:{port}" for host in ("127.0.0.1", "localhost", "[::1]")}


# --------------------------------------------------------------------------
# creating a Task: the existing allocator, never max+1
# --------------------------------------------------------------------------


class IntakeUnavailable(store.StoreError):
    pass


def intake_path(repo: Path) -> Path:
    return repo / "agent-orchestrator" / "intake.py"


def allocate_task(repo: Path, workflow: Path, request_text: str, session: str) -> dict:
    """Create a Task through `agent-orchestrator/intake.py`.

    Identity comes from intake's durable, locked high-water allocator -- never
    from max+1 and never from a second sequence. With no assessment attached the
    new Task is deliberately unassessed and therefore BLOCKED at intake: the
    board is asking for planning visibility, and a human title is not an
    assessment. It fabricates no acceptance criteria, no grant and no routing.
    """
    intake = intake_path(repo)
    if not intake.exists():
        raise IntakeUnavailable(
            f"The intake allocator at {intake} is not installed here; Add task then creates "
            "the ticket in the canonical store instead.",
            code=501,
        )

    sys.path.insert(0, str(repo / "agent-orchestrator"))
    import intake as intake_module  # noqa: PLC0415

    # A human title that merely mentions an existing Task must not be parsed as
    # a continuation of it: that would silently attach the card to someone
    # else's record and allocate nothing.
    references = intake_module.parse_references(request_text)
    if references.task_ids:
        named = ", ".join(f"Task #{number}" for number in references.task_ids)
        raise store.StoreError(
            f"This title names an existing Task ({named}), which intake reads as a "
            "continuation rather than a new card, so nothing would be allocated. "
            "Rephrase without the '#' reference (write 'task 12' or describe the work), "
            "or edit that Task's existing card instead.",
            code=409,
        )

    completed = subprocess.run(
        [
            sys.executable,
            str(intake),
            "create",
            "--request",
            request_text,
            "--session",
            session,
            "--repo",
            str(repo),
            "--workflow-dir",
            str(workflow),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    # 0 = READY, 2 = allocated but implementation must not begin. Both mean a
    # Task exists; only 2 is expected here, because the board never assesses.
    if completed.returncode not in (0, 2):
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise store.StoreError(
            "intake refused to allocate a Task: " + (" | ".join(detail[:6]) or "no detail"),
            code=400,
        )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise store.StoreError("intake produced output the board could not read", code=500) from None
    return payload


# --------------------------------------------------------------------------
# completed-card metrics: the shared run-record summary, nothing computed here
# --------------------------------------------------------------------------


def card_run_summary(card: dict, runs_dir: Path | None, record_reader=None, *, snapshot=None) -> dict:
    if runs_dir is None or run_observability is None:
        return {}
    try:
        return run_observability.summarize_task_dir(runs_dir, str(card["id"]), record_reader=record_reader, snapshot=snapshot)
    except run_observability.ObservabilityError:
        return {}


def completed_card_metrics(card: dict, runs_dir: Path | None, live: list | None = None, *,
                           record_reader=None, summary=None) -> dict | None:
    """Shared provider accounting for the card, separate from its elapsed clock."""
    if run_observability is None:
        return None
    if summary is None:
        summary = card_run_summary(card, runs_dir, record_reader)
    if not summary and runs_dir is None:
        return None
    if card.get("status") == "DONE":
        return run_observability.card_metrics(summary)
    mine = [run for run in (live or []) if run.get("task_id") == str(card["id"])]
    return run_observability.card_metrics(summary, mine)


def completed_app_url(board: store.Board, card: dict, ledger: dict) -> str | None:
    """Openable local result only for this completion cycle's independently verified delivery.

    Never treat scope prose, arbitrary board links or an old workflow's server as the
    current task's product. This is a read-only pointer, not a claim the server is
    still alive or a new deployment authorization.
    """
    if card.get("status") != "DONE" or not (card.get("completion") or {}).get("verified"):
        return None
    cycle = (card.get("closure") or {}).get("cycle") or {}
    created = cycle.get("graph_created_at")
    if not isinstance(created, str) or not created:
        return None
    history = ledger.get("history") or []
    if not isinstance(history, list):
        return None
    completed = next((row for row in reversed(history) if isinstance(row, dict)
                      and row.get("outcome") == "completed" and row.get("graph_created_at") == created), None)
    if completed is None:
        return None
    try:
        proof, _ = task_evidence.served_proof(board, card["id"], completed)
    except (OSError, ValueError, KeyError, TypeError, task_execution.ExecutionError):
        return None
    if not proof or proof.get("state") != "verified":
        return None
    delivery = task_evidence.delivery(completed) or {}
    raw_url, page = delivery.get("url"), delivery.get("page", "/")
    if not isinstance(raw_url, str) or not isinstance(page, str) or proof.get("url") != raw_url:
        return None
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        if (parsed.scheme != "http" or parsed.hostname not in task_evidence.LOOPBACK
                or parsed.username is not None or parsed.password is not None
                or parsed.port is None or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            return None
        if not (page.startswith("/") and not page.startswith("//")) and not page.startswith("#"):
            return None
        result = urllib.parse.urljoin(raw_url.rstrip("/") + "/", page)
        resolved = urllib.parse.urlsplit(result)
        if resolved.scheme != parsed.scheme or resolved.netloc != parsed.netloc:
            return None
    except ValueError:
        return None
    return result


def card_elapsed(card: dict, ledger: dict, summary: dict, live: list) -> dict | None:
    """Project durable execution and terminal timestamps without using provider durations."""
    history, raw_active = ledger.get("history", []), ledger.get("active")
    if (not isinstance(history, list) or any(not isinstance(row, dict) for row in history)
            or (raw_active is not None and not isinstance(raw_active, dict))):
        return {"state": "unavailable"}
    active = ledger.get("active") or {}
    for workflow in [*history, active]:
        attempts, owner = workflow.get("attempts"), workflow.get("owner")
        if (attempts is not None and (not isinstance(attempts, list)
                                     or any(not isinstance(row, dict) for row in attempts))
                or (owner is not None and not isinstance(owner, dict))
                or (workflow.get("interruption") is not None and not isinstance(workflow["interruption"], dict))):
            return {"state": "unavailable"}
    starts = []
    missing_start = False
    for workflow in [*history, active]:
        if workflow.get("pre_provider_failure") and not workflow.get("started_at"):
            continue
        start = task_execution._when(workflow.get("started_at"))
        if start is None and workflow is active:
            owner_start = task_execution._when((active.get("owner") or {}).get("at"))
            earlier = [task_execution._when(a.get("invoked_at")) for a in active.get("attempts") or []]
            if owner_start and all(at and at >= owner_start for at in earlier):
                start = owner_start
        if start:
            starts.append(start)
        elif workflow.get("attempts") or workflow.get("owner"):
            missing_start = True

    recorded = [run for run in summary.get("runs", []) if run.get("status") != "launch_failed"]
    recorded += [run for run in live if run.get("task_id") == str(card["id"])
                 and run_observability.confirmed_running(run)]
    for run in recorded:
        start = task_execution._when(run.get("started_at"))
        if start:
            starts.append(start)
        else:
            missing_start = True

    status = card.get("status")
    terminal = status in ("DONE", "CANCELLED")
    end = None
    if status == "DONE":
        end = (card.get("closure") or {}).get("at")
    elif status == "CANCELLED":
        end = (card.get("cancellation") or {}).get("finalized_at")
    elif active.get("state") == "stopped":
        interruption = active.get("interruption") or {}
        if str(interruption.get("reason") or "").startswith("Orchestration stopped by the operator"):
            reopened = [task_execution._when(row.get("at")) for row in card.get("history", [])
                        if row.get("action") == "reopen"]
            stop = task_execution._when(interruption.get("at"))
            if not stop or not any(at and at > stop for at in reopened):
                terminal, end = True, interruption.get("at")

    if not starts and not missing_start and status != "DONE" and not ledger.get("unreadable"):
        return None
    end = task_execution._when(end)
    if not starts or missing_start or ledger.get("unreadable") or (terminal and (not end or end < min(starts))):
        return {"state": "unavailable"}
    return {"state": "frozen" if terminal else "running", "started_at": min(starts).isoformat(),
            "ended_at": end.isoformat() if terminal else None}


def read_graph(workflow: Path, task_id: str, *, health=None) -> dict | None:
    # The id comes from a run record; only a plain id may name a file.
    if not run_observability.recorder.RUN_ID_RE.match(task_id):
        return None
    try:
        graph = json.loads((workflow / "graphs" / f"{task_id}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        graph = None
    if (isinstance(graph, dict) and isinstance(graph.get("nodes"), list)
            and all(isinstance(node, dict) for node in graph["nodes"])):
        return graph
    observability_freshness.note_failure(health, "graphs")
    return None


def _claude_sensor_payload(sensor, health):
    status = sensor.health() if sensor else {"down": 0, "unreadable": 0}
    if status["unreadable"]:
        observability_freshness.note_failure(health, "Claude sensor files", status["unreadable"])
    if sensor:
        setup = claude_sensor.setup_status() or sensor.startup_setup
        if setup.get("reason"):
            status["setup_reason"] = setup["reason"]
        if setup.get("state") == "installed":
            status["restart_sessions"] = sensor.sessions_without_heartbeat()
    return status


def _claude_sensor_links(snapshot):
    direct = {}
    for _, record in snapshot:
        tracking = record.get("interactive_tracking")
        if not isinstance(tracking, dict):
            continue
        identity = record.get("session_id")
        session = identity.get("value") if isinstance(identity, dict) else None
        if session is None:
            session = str(record.get("run_id", "")).removeprefix("claude-interactive-").split("-task-", 1)[0]
        if not isinstance(session, str) or not claude_sensor.SESSION.fullmatch(session):
            continue
        prior = direct.get(session, {})
        if tracking.get("observed", 0) >= (prior.get("interactive_tracking") or {}).get("observed", 0):
            direct[session] = record
    links = {}
    for session, record in direct.items():
        links.setdefault(str(record.get("task_id")), []).append(session)
    return links


def observability_payload(workflow: Path, runs_dir: Path | None, cards: list[dict], *, sensor=None) -> dict:
    """Per-task observability from the shared library; the server computes nothing itself."""
    if runs_dir is None or run_observability is None:
        return {"available": False, "tasks": []}
    titles = {str(card["id"]): card for card in cards}
    health = {}
    snapshot = run_observability.record_snapshot(runs_dir, health=health)
    links = _claude_sensor_links(snapshot) if sensor else {}
    task_ids = sorted(set(run_observability.task_ids_with_records(runs_dir, snapshot=snapshot)) | set(links))
    tasks = [_task_view(workflow, runs_dir, task_id, titles.get(task_id), snapshot=snapshot, health=health,
                        sensor=sensor, sessions=links.get(task_id, ()))
             for task_id in task_ids]
    tasks = [view for view in tasks if view["live"] or view["summary"]["run_count"] or view.get("claude_sensor")]
    for task_id in titles.keys() - set(task_ids):
        read_graph(workflow, task_id, health=health)
    # Running work first, then the most recently started.
    def latest(view: dict) -> str:
        return max([run.get("started_at") or "" for run in view["live"] + view["summary"]["runs"]] or [""])

    tasks.sort(key=latest, reverse=True)
    tasks.sort(key=lambda view: any(run["state"] != "interrupted" for run in view["live"]), reverse=True)
    return {"available": True, "runs_dir": str(runs_dir), "tasks": tasks, "read_health": health,
            "sensor_health": _claude_sensor_payload(sensor, health)}


def _task_view(workflow: Path, runs_dir: Path, task_id: str, card: dict | None, *, snapshot=None, health=None,
               sensor=None, sessions=()) -> dict:
    graph_health = {}
    graph = read_graph(workflow, task_id, health=graph_health)
    view = run_observability.task_observability(runs_dir, task_id, graph=graph, snapshot=snapshot)
    view["graph_state"] = "unreadable" if graph_health else "absent" if graph is None else "fresh"
    if graph_health:
        observability_freshness.note_failure(health, "graphs")
    view["title"] = card["title"] if card else None
    view["status"] = card["status"] if card else None
    if sensor:
        for run in view["live"]:
            session = run.get("session_id")
            if run.get("provider") == "claude" and session:
                run["claude_sensor"] = sensor.sample(session, since=observability_freshness.timestamp(run.get("started_at")))
        attached = [sensor.sample(session) for session in sessions]
        attached = [sample for sample in attached if sample["state"] != "absent"]
        if attached:
            view["claude_sensor"] = max(attached, key=lambda sample: (sample["state"] == "fresh", sample["measured_at"] or 0))
    return view


def task_observability_payload(workflow: Path, runs_dir: Path | None, card: dict | None, task_id: str, *, sensor=None) -> dict:
    """One task's entry of `observability_payload` (None when it has no records), and every live run.

    `live` is all Harmony-managed running records, so the header's run state stays whole while Inspect
    reads only the selected task.
    """
    if runs_dir is None or run_observability is None:
        return {"available": False, "task": None, "live": []}
    health = {}
    snapshot = run_observability.record_snapshot(runs_dir, health=health)
    sessions = _claude_sensor_links(snapshot).get(task_id, ()) if sensor else ()
    view = _task_view(workflow, runs_dir, task_id, card, snapshot=snapshot, health=health, sensor=sensor, sessions=sessions)
    # observability_payload lists a task only when a completed or running record names it.
    if not view["summary"]["runs"] and not view["live"] and not view.get("claude_sensor"):
        view = None
    return {"available": True, "runs_dir": str(runs_dir), "task": view,
            "live": run_observability.live_runs(runs_dir, snapshot=snapshot), "read_health": health,
            "sensor_health": _claude_sensor_payload(sensor, health)}


def _final_review_hold(execution: dict | None) -> str | None:
    """Why a workflow still in flight or uncertain keeps the final review from being offered, or None."""
    if not execution or not execution.get("active") or execution.get("state") in ("awaiting_gate", "stopped"):
        return None
    return f"its workflow is {execution.get('label') or execution.get('state')}; await or recover it first"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "TaskBoard/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------

    @property
    def board(self) -> store.Board:
        return self.server.board  # type: ignore[attr-defined]

    def _send(self, code: int, body: bytes, content_type: str, *, headers=None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        # No remote origin, no inline script, no framing: the page only ever
        # loads its own two static files.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self'; form-action 'none'; frame-ancestors 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _legacy_offer_browser(self):
        return (self.headers.get("Sec-Fetch-Mode") in ("cors", "same-origin")
                and self.headers.get("X-Harmony-Offer-UI") != "scope-budget-v1")

    @staticmethod
    def _legacy_offer_notice(card):
        for request in card.get("approvals", []):
            terms = (request.get("execution_offer") or {}).get("validation_amendment") or {}
            if request.get("effective_state") == "pending" and (
                    terms.get("source") == "scope_budget" or "additional_budget" in terms):
                request["effective_state"] = "reload_required"
                request["next_step"] = "Reload Companion to review the amended scope and provider time."
                if card.get("execution"):
                    card["execution"]["next_action"] = request["next_step"]

    def _json(self, code: int, payload: dict) -> None:
        if isinstance(payload, dict) and self._legacy_offer_browser():
            # Project an instruction to reload only in browser responses. The stored decision stays pending.
            for card in payload.get("cards", []):
                self._legacy_offer_notice(card)
            if isinstance(payload.get("card"), dict):
                self._legacy_offer_notice(payload["card"])
        self._send(code, json.dumps(payload, indent=2).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, code: int, message: str, **extra) -> None:
        self._json(code, {"ok": False, "error": message, **extra})

    def _guard(self) -> bool:
        """Apply browser-origin checks and authenticate the local client."""
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].strip().lower() not in allowed_hosts(port):
            self._error(403, f"refused: unexpected Host header; open {self.server.url}")
            return False
        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1 or origins and origins[0].strip().lower() not in allowed_origins(port):
            self._error(403, "refused: cross-origin request")
            return False
        if self.command in ("POST", "PATCH"):
            kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if kind != "application/json":
                self._error(415, "refused: this API only accepts application/json")
                return False
        path = self.path.partition("?")[0]
        method = "GET" if self.command == "HEAD" else self.command
        if method == "GET" and (path in STATIC_FILES or path == HELP_PATH):
            return True
        credentials = self.headers.get_all("Authorization", [])
        if len(credentials) != 1:
            self._error(401, "Companion authentication required. Open Companion using the Harmony launcher.")
            return False
        credential = credentials[0].encode("utf-8")
        self.operator = hmac.compare_digest(credential, b"Bearer " + self.server.operator_token.encode("ascii"))
        if self.operator:
            return True
        if not hmac.compare_digest(credential, b"Bearer " + self.server.agent_token.encode("ascii")):
            self._error(401, "Companion session expired. Reopen Companion using the Harmony launcher.")
            return False
        # The shipped adapter's operations. New routes need an explicit choice
        # here before a machine credential can use them.
        agent_routes = {
            "GET": r"/api/(?:harmony-connection|mcp-status(?:/adapters)?|runtime|board|queue(?:/notices)?|tasks/[0-9]+/(?:checkpoint|readiness))",
            "POST": r"/api/(?:mcp-status|claude-tracking|projects/discover|queue/notices|tasks/start|tasks/[0-9]+/(?:complete|definition/(?:propose|prepare)|chat/(?:offer|decide)))",
            "PATCH": r"/api/tasks/[0-9]+(?:/checkpoint)?",
        }
        if not re.fullmatch(agent_routes.get(method, r"(?!)"), path):
            remedy = ("Use Companion or nlh task extend-budget." if path.endswith("/budget/authorize") else
                      "Use nlh task completion-policy." if path.endswith("/completion-policy") else
                      "Open the task in Companion.")
            self._error(403, f"This operation requires the operator. {remedy}")
            return False
        return True

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise store.StoreError("a valid Content-Length is required") from None
        if length <= 0:
            raise store.StoreError("the request body is empty")
        if length > MAX_BODY:
            raise store.StoreError("the request body is too large", code=413)
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise store.StoreError(f"the request body is not valid JSON: {exc}") from None
        if not isinstance(payload, dict):
            raise store.StoreError("the request body must be a JSON object")
        return payload

    # -- routes ----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?")[0]
        if path in STATIC_FILES:
            name, content_type = STATIC_FILES[path]
            try:
                body = (STATIC / name).read_bytes()
            except OSError:
                self._error(500, f"missing static asset {name}")
                return
            self._send(200, body, content_type)
            return
        if path == HELP_PATH:
            source = next((p for p in HELP_SOURCES if p.is_file()), None)
            try:
                text = source.read_text(encoding="utf-8") if source else None
            except (OSError, UnicodeError):
                text = None
            if text is None:
                self._error(404, "troubleshooting guide is not included in this installation; "
                                 "see docs/troubleshooting.md in the Harmony folder")
                return
            self._send(200, render_help(text).encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/projects":
            try:
                project_settings.include_paths(self.board, self._project_paths())
                self._json(200, project_settings.view(self.board))
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
            return
        if path == "/api/codex-tool-consent":
            from harmony import codex_tool_trust
            try:
                self._json(200, {"ok": True, **codex_tool_trust.view()})
            except (OSError, ValueError) as exc:
                self._error(409, str(exc))
            return
        if path == "/api/harmony-connection":
            record = getattr(self.server, "harmony_connection", None)
            if record is None:
                self._error(404, "this Companion has not enabled Codex prompt discovery")
            else:
                self._json(200, record)
            return
        if path == task_evidence.RUNTIME_PATH:
            self._json(200, runtime_report(self.board))
            return
        if path == "/api/mcp-status":
            self._json(200, self.server.mcp_status())
            return
        if path == "/api/mcp-status/adapters":
            self._json(200, self.server.mcp_adapters())
            return
        if path == "/api/tour":
            self._json(200, self.server.tour_state())
            return
        if path == "/api/setup":
            self._json(200, self.server.setup_state(check_auth=self.path == "/api/setup?check_auth=1"))
            return
        if path == "/api/board":
            self._json(200, self._board_payload())
            return
        console = re.fullmatch(r"/api/execution-log/([1-9][0-9]{0,8})", path)
        if console:
            from harmony import execution_log
            activity = [run for run in self._live()
                        if run["task_id"] == console[1] and run_observability.confirmed_running(run)]
            self._json(200, {"ok": True, **execution_log.payload(
                self.board.workflow, self.server.execution_runs_dir, console[1],
                activities=activity,
                cursor=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("cursor", [None])[0])})
            return
        # Inspect's scoped reads: the selected task only, never every card or every task's records.
        scoped = re.fullmatch(r"/api/(board|observability)/(\d+)", path)
        if scoped:
            self._scoped(scoped.group(1), int(scoped.group(2)))
            return
        bundle = re.fullmatch(r"/api/inspect/([1-9][0-9]{0,8})/logs.zip", path)
        if bundle:
            try:
                task_id = bundle[1]
                self.board.read_ticket(int(task_id))
                expanded = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("include_evidence") == ["1"]
                data, manifest = execution_report.export_bundle(self.board.workflow, self.server.execution_runs_dir, task_id,
                                                                include_evidence=expanded)
            except (store.StoreError, ValueError) as exc:
                self._error(getattr(exc, "code", 400), str(exc))
                return
            filename = "raw-evidence" if expanded else "logs"
            self._send(200, data, "application/zip", headers={
                "Content-Disposition": f'attachment; filename="Harmony-Task-{task_id}-{filename}.zip"',
                "X-Harmony-Unavailable-Records": str(len(manifest["unavailable"]))})
            return
        if path.startswith("/api/inspect/"):
            task_id = path.removeprefix("/api/inspect/")
            try:
                report = execution_report.build_report(self.board.workflow, self.server.execution_runs_dir, task_id)
            except ValueError:
                self._error(400, "invalid task id")
                return
            self._json(200, {"ok": True, "report": report})
            return
        if path == "/api/observability":
            payload = observability_payload(self.board.workflow, self.server.runs_dir,  # type: ignore[attr-defined]
                                            self.board.cards(), sensor=self.server.claude_sensor)
            self._json(200, {"ok": True, "generated_at": now_iso(), **payload})
            return
        if path == "/api/quota":
            source = self.server.quota  # type: ignore[attr-defined]
            payload = source.payload() if source is not None else {"providers": None}
            self._json(200, {"ok": True, "generated_at": now_iso(), **payload})
            return
        if path == "/api/queue":
            self._json(200, {"ok": True, "queue": self._queue_view(read_only=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("read_only") == ["1"])})
            return
        if path == "/api/queue/notices":
            try:
                result = task_queue.notices(self.board, self.server.execution_config(), self._live())  # type: ignore[attr-defined]
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
                return
            self._json(200, {"ok": True, **result})
            return
        parts = [part for part in path.strip("/").split("/") if part]
        if len(parts) == 6 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "approval" and parts[5] == "review":
            try:
                task_id = int(parts[2])
                ticket = self.board.read_ticket(task_id)
                request = next((r for r in self.board._requests(task_id, ticket) if r["id"] == parts[4]), None)
                if request is None or request.get("action") not in ("commit", "workflow_complete"):
                    raise store.StoreError("No matching local commit review request", code=404)
                result = task_branches.local_commit_review(self.board, task_id, request)
                if request["action"] == "workflow_complete":
                    result["handoff"] = "Accepts this completed direct result only. No managed execution, commit, push, merge or publication is authorized."
                self._json(200, {"ok": True, **result})
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "checkpoint":
            self._checkpoint_get(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "evidence":
            self._evidence(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "readiness":
            self._readiness(int(parts[2]))
            return
        # There is deliberately no file-serving route: no repository path can be
        # fetched through this server. /evidence takes one of a stopped run's
        # listed record ids, never a path (task_outcome.py).
        self._error(404, f"no such path {path!r}")

    do_HEAD = do_GET

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        if self.path == "/api/codex-tool-consent":
            from harmony import codex_tool_trust
            try:
                payload = self._body()
                store._refuse_fields(payload, ("allow", "expected_revision"))
                self._json(200, {"ok": True, **codex_tool_trust.update(**payload)})
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
                self._error(409, str(exc))
            return
        if self.path in ("/api/projects", "/api/projects/discover", "/api/projects/remove", "/api/projects/restore"):
            try:
                payload = self._body()
                if self.path.endswith("/discover"):
                    store._refuse_fields(payload, ("instance", "cwd", "provider"))
                    connection = getattr(self.server, "harmony_connection", None)
                    if not connection or payload.get("instance") != connection["instance"]:
                        raise store.StoreError("Discovery belongs to another Companion", code=409)
                    cwd = payload.get("cwd")
                    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                        raise store.StoreError("A repository directory is required")
                    root = claude_tracking.project_root(Path(cwd).resolve())
                    row = project_settings.discover(self.board, root, payload.get("provider"), now_iso())
                    self._json(200, {"project": str(root), **row})
                elif self.path in ("/api/projects/remove", "/api/projects/restore"):
                    if set(payload) != {"path", "expected_revision"}:
                        raise store.StoreError("Supply the repository and settings revision")
                    project_settings.set_removed(self.board, removed=self.path.endswith("/remove"), **payload)
                    self._json(200, project_settings.view(self.board))
                else:
                    required = {"path", "mode", "paused", "expected_revision"}
                    allowed = required | {"setup_answer", "setup_retry"}
                    if not required <= set(payload) <= allowed:
                        raise store.StoreError("Supply the repository, mode, pause state and settings revision")
                    store._refuse_fields(payload, allowed)
                    result = project_settings.update(self.board, **payload)
                    self._json(200, project_settings.view(self.board))
                    if result["dispatch_resumed"]:
                        self._advance_queue()
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
            return
        if self.path == "/api/claude-tracking":
            try:
                result = self._track_claude(self._body())
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
                return
            except (OSError, ValueError):
                self._error(500, "Claude tracking could not save its local record")
                return
            self._json(200, {"ok": True, **result})
            return
        if self.path == "/api/tour":
            try:
                data = self._body()
                if data == {"status": "started"}:
                    try:
                        onboarding.save_state(self.board.workflow, {"tour": {"version": 1, "status": "started",
                                              "updated_at": now_iso()}}, first_launch=True)
                        claimed = True
                    except FileExistsError:
                        claimed = False
                    self._json(200, {**self.server.tour_state(), "claimed": claimed})
                    return
                if set(data) != {"status"} or data["status"] not in ("completed", "skipped"):
                    raise store.StoreError("tour accepts only status completed or skipped")
                self.server.save_tour_state(data["status"])
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
                return
            self._json(200, self.server.tour_state())
            return
        if self.path == "/api/setup":
            try:
                data = self._body()
                if set(data) != {"dismissed"} or type(data["dismissed"]) is not bool:
                    raise store.StoreError("dismissed must be a boolean")
                self.server.save_setup_state(data["dismissed"])
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
                return
            except OSError as exc:
                self._error(500, f"could not save setup state: {exc.strerror or exc}")
                return
            self._json(200, self.server.setup_state())
            return
        if self.path == "/api/mcp-status":
            try:
                data = self._body()
                record = getattr(self.server, "harmony_connection", None)
                if record is None or data.get("instance") != record["instance"]:
                    raise store.StoreError("MCP heartbeat belongs to a different Companion", code=409)
                session = data.get("session")
                if (not isinstance(session, str) or len(session) != 32
                        or any(c not in "0123456789abcdef" for c in session)
                        or type(data.get("connected")) is not bool):
                    raise store.StoreError("invalid MCP heartbeat")
                adapter = data.get("adapter")  # absent from adapters older than the schema report
                if adapter is not None and not (isinstance(adapter, dict) and all(
                        isinstance(adapter.get(key), str) and 0 < len(adapter[key]) <= 64
                        for key in ("version", "schema"))):
                    raise store.StoreError("invalid MCP heartbeat")
                self.server.mcp_heartbeat(session, data["connected"], adapter)
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
                return
            self._json(200, {"ok": True})
            return
        if self.path == "/api/tasks/start":
            try:
                data = self._body()
                store._refuse_fields(data, ("title", "details", "task_id", "source", "external_id",
                                            "known_context_version") + store.INTAKE_DEFINITION_FIELDS,
                                     owned=store.INTAKE_DEFINITION_FIELDS)
                if data.get("task_id") is None and intake_path(self.server.repo).is_file():
                    raise store.StoreError("This project uses its intake allocator; create through Add task first, "
                                           "then supply task_id (and propose its definition: "
                                           + store.PREPARATION_REMEDY + ")", code=409)
                card, created = self.board.start_work(
                    {"title": data.get("title"), "details": data.get("details", ""),
                     **{key: data[key] for key in store.INTAKE_DEFINITION_FIELDS if key in data}},
                    source=data.get("source", "codex"), external_id=data.get("external_id"),
                    task_id=data.get("task_id"), actor="codex-intake", now=now_iso())
            except store.StoreError as exc:
                self._error(exc.code, exc.message)
                return
            # Only the selected start carries continuation context; a bad checkpoint never undoes the start.
            result = {"ok": True, "card": card, "created": created}
            try:
                result["context"] = self.board.deliver_checkpoint(
                    card["id"], known_context_version=data.get("known_context_version"))
            except store.StoreError as exc:
                result["context_error"] = exc.message
            self._json(200, result)
            return
        path = self.path.split("?")[0]
        if path.startswith("/api/queue/") and path.count("/") == 3:
            self._queue_action(path.rsplit("/", 1)[-1])
            return
        parts = [part for part in path.strip("/").split("/") if part]
        if (len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit()
                and parts[3] in ("done", "complete", "reopen", "archive", "restore")):
            self._lifecycle_action(int(parts[2]), parts[3])
            return
        if parts == ["api", "tasks", "archive"]:
            self._archive_many()
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "approval"
                and parts[4] in ("request", "decide")):
            self._approval(parts[2], parts[4])
            return
        if parts[:2] == ["api", "tasks"] and parts[3:] == ["approval", "final-review"]:
            self._final_review(parts[2])
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "continuation":
            self._continuation(int(parts[2]))
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "continuation"
                and parts[4] in ("prepare", "start")):
            (self._prepare_continuation if parts[4] == "prepare" else self._start_continuation)(int(parts[2]))
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[2].isdigit()
                and parts[3:] == ["continuation", "environment"]):
            self._environment_continuation(int(parts[2]))
            return
        if parts[:2] == ["api", "tasks"] and len(parts) == 5 and parts[2].isdigit() and parts[3:] == ["served", "verify"]:
            self._verify_served(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "finalize":
            self._finalize(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "validation-recovery":
            self._validation_recovery(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "return-for-corrections":
            self._return_for_corrections(int(parts[2]))
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[2].isdigit()
                and parts[3:] == ["budget", "authorize"]):
            self._budget_authorization(int(parts[2]))
            return
        if (len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit()
                and parts[3] == "reopen-pre-run"):
            self._reopen_pre_run(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "start":
            self._start(int(parts[2]))
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "chat"
                and parts[4] in ("offer", "decide")):
            self._chat_execution(int(parts[2]), parts[4])
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "definition"
                and parts[4] in task_readiness.ACTIONS):
            self._definition(int(parts[2]), parts[4])
            return
        if parts[:2] == ["api", "tasks"] and len(parts) == 5 and parts[2].isdigit() \
                and parts[3:] == ["definition", "prepare"]:
            self._prepare(int(parts[2]))
            return
        if parts[:2] == ["api", "tasks"] and len(parts) == 5 and parts[2].isdigit() \
                and parts[3:] == ["execution", "request"]:
            self._request_execution(int(parts[2]))
            return
        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[2].isdigit()
                and parts[3] == "managed-review" and parts[4] in ("preview", "approve")):
            self._managed_review(int(parts[2]), parts[4])
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "cancel":
            self._cancel(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "completion-policy":
            self._completion_policy(int(parts[2]))
            return
        if path != "/api/tasks":
            self._error(404, f"no such path {self.path!r}")
            return
        try:
            fields = store.clean_new_task(self._body())
            result = self._create(fields)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(201, result)

    def _track_claude(self, event: dict) -> dict:
        connection = getattr(self.server, "harmony_connection", None)
        if not connection or event.get("instance") != connection["instance"]:
            raise store.StoreError("This Claude hook belongs to a different Companion", code=409)
        session, cwd = event.get("session"), event.get("cwd")
        observed, usage, name = event.get("observed"), event.get("usage"), event.get("event")
        unreadable = event.get("unreadable_transcript")
        if unreadable is not None and (type(unreadable) is not int or not 0 <= unreadable <= 2**31 - 1):
            raise store.StoreError("Invalid Claude transcript health count")
        if (not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session)
                or not isinstance(cwd, str) or not Path(cwd).is_absolute()
                or name not in claude_tracking.EVENTS or type(observed) is not int or observed <= 0
                or (usage is not None and (not isinstance(usage, list) or len(usage) != len(claude_tracking.COUNTERS)
                    or any(type(count) is not int or not 0 <= count < 2**53 for count in usage)))):
            raise store.StoreError("Invalid Claude tracking event")
        cwd_path = Path(cwd).resolve()
        origin = claude_tracking.project_root(cwd_path)
        external = origin != self.server.repo.resolve()
        if external and event.get("user_hook") is not True:
            raise store.StoreError("Claude is running outside this project", code=409)
        policy = project_settings.discover(self.board, origin, "claude", now_iso())
        if self.server.runs_dir is None or run_observability is None:
            return {"task_id": None}
        linked_task = event.get("task_id")
        if linked_task is not None:
            linked_task = store.parse_task_id(linked_task)
        selected = event.get("select_task")
        title = event.get("new_task")
        if selected is not None or title is not None:
            if name != "UserPromptSubmit" or (selected is not None and title is not None):
                raise store.StoreError("Select or create one task per Claude prompt")
            if selected is not None:
                selected = store.parse_task_id(selected)
            if title is not None and (not isinstance(title, str) or not title.strip()):
                raise store.StoreError("Give the new Harmony task a title")
        queue = task_queue.QueueStore(self.board.workflow)
        if name == "SessionStart":
            if policy["mode"] == "off":
                return {"connected": False, "reason": "project_off"}
            return {"connected": True}
        with queue.locked():
            if project_settings.preference(self.board, origin)["mode"] == "off":
                return {"task_id": None}
            run_id = "claude-interactive-" + session
            records = {}
            paths = [self.server.runs_dir / f"{run_id}.json",
                     *self.server.runs_dir.glob(f"{run_id}-task-*.json")]
            for path in paths:
                if not path.exists():
                    continue
                record = run_observability.load_record(path)
                record.pop("_path", None)
                tracking = record.get("interactive_tracking")
                if record.get("run_id") != path.stem or not isinstance(tracking, dict):
                    raise store.StoreError("The Claude session record belongs to another run", code=409)
                records[int(record["task_id"])] = record
            active = max(records.values(), key=lambda row: row["interactive_tracking"]["observed"], default=None)
            if active is not None and observed <= active["interactive_tracking"]["observed"]:
                return {"task_id": int(active["task_id"])}
            record = active if title is None else None
            if selected is not None:
                record = records.get(selected)
            if record is None:
                if name != "UserPromptSubmit":
                    return {"task_id": None}
                target = selected
                if target is None and title is None:
                    target = linked_task
                if target is None and title is None:
                    return {"task_id": None, "reason": "task_selection_required"}
                if target is None and (intake_path(self.server.repo).is_file() or intake_path(origin).is_file()):
                    raise IntakeUnavailable("Use the board's task allocator, then select the new task by ID", code=409)
                now = now_iso()
                identity = run_id
                if title is not None:
                    identity = f"{run_id}:{observed}"
                elif target is not None:
                    identity = f"{run_id}:task:{target}"
                card, created = self.board.start_work(
                    {"title": title or f"Task #{target}",
                     "details": f"Origin {origin}" if external else ""},
                    source="terminal", external_id=identity,
                    task_id=target, actor="claude-tracking", now=now)
                if created:
                    self.board.update(card["id"], {"stage": "In Progress"}, expected_revision=card["board"]["revision"],
                                      actor="claude-tracking", now=now)
                record_id = f"{run_id}-task-{card['id']}" if records else run_id
                record = {"schema": run_observability.recorder.SCHEMA, "run_id": record_id,
                          "task_id": str(card["id"]), "role": "direct", "provider": "claude",
                          "started_at": now, "status": "tracking", "interactive_tracking": {},
                          "origin_project": str(origin)}
            if store.cancellation(self.board.read_ticket(int(record['task_id']))) is not None:
                return {"task_id": None, "reason": "task_cancelled"}
            tracking = record["interactive_tracking"]
            record["session_id"] = {"value": session, "source": "Claude Code task linkage"}
            if unreadable is not None:
                record["unreadable_transcript"] = unreadable
            sensor = self.server.claude_sensor
            sensor_active = any(row["interactive_tracking"].get("usage_authority") == "sensor"
                                for row in records.values()) or sensor.sample(session)["value"] is not None
            if sensor_active:
                tracking["usage_authority"] = "sensor"
                # This session may have started on an older Companion. Keep
                # legacy counters for inspection, outside the usage aggregates.
                for row in [*records.values(), record]:
                    tokens = row.get("tokens") or {}
                    if tokens.get("source") not in {"claude_code.transcript", "Claude sensor and transcript"}:
                        continue
                    row["interactive_tracking"]["previous_usage"] = row.pop("tokens")
                    if row is not record:
                        store._replace_atomically(self.server.runs_dir / f"{row['run_id']}.json", row)
            if name == "UserPromptSubmit":
                tracking["sensor_started"] = observed
                tracking["baseline"] = (None if sensor_active or (unreadable and usage is None) else
                                        usage if usage is not None else [0] * len(claude_tracking.COUNTERS))
            else:
                start = tracking.get("sensor_started")
                source = claude_sensor.SOURCE if sensor_active else "claude_code.transcript"
                delta = sensor.turn_usage(session, start, observed) if sensor_active and start else None
                if not sensor_active and usage is not None and tracking.get("baseline") is not None:
                    delta = [current - prior for current, prior in zip(usage, tracking["baseline"])]
                if delta is not None and all(value >= 0 for value in delta):
                    tokens = record.setdefault("tokens", {"source": source, "scope": "observed direct session turns"})
                    for field, value in zip(claude_tracking.COUNTERS, delta):
                        tokens[field] = tokens.get(field, 0) + value
                    record.pop("status", None)
                    record["ended_at"] = now_iso()
                    tracking["baseline"] = usage
                    tracking.pop("sensor_started", None)
            tracking["observed"] = observed
            path = self.server.runs_dir / f"{record['run_id']}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            store._replace_atomically(path, record)
            return {"task_id": int(record["task_id"])}

    def _lifecycle_action(self, task_id: int, action: str) -> None:
        """Mark Done, Reopen, Archive or Restore. Only the ticket is written; nothing is started."""
        try:
            payload = self._body()
            allowed = {"done": {"expected_revision", "note"}, "complete": {"expected_revision", "note"},
                       "reopen": {"expected_revision", "status"}}.get(
                action, {"expected_revision"})
            unknown = sorted(set(payload) - allowed)
            if unknown:
                raise store.StoreError(f"{action} accepts only {', '.join(sorted(allowed))}: " + ", ".join(unknown))
            common = {"expected_revision": payload.get("expected_revision"),
                      "actor": self.server.actor, "now": now_iso()}  # type: ignore[attr-defined]
            if action == "done":
                card = self.board.close(task_id, note=store._clean_text(payload.get("note"), "note", limit=500),
                                        **common)
            elif action == "complete":
                card = self.board.complete_work(task_id, note=payload.get("note"),
                                                **{**common, "actor": "codex-lifecycle"})
            elif action == "reopen":
                card = self.board.reopen(task_id, status=payload.get("status"), **common)
            else:
                card = getattr(self.board, action)(task_id, **common)
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        if action == "complete":
            self._reconcile_queue()
        self._json(200, {"ok": True, "card": card})

    def _archive_many(self) -> None:
        """Archive completed Tasks all or none; one stale or open Task refuses the whole request."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("tasks",))
            cards = self.board.archive_many(payload.get("tasks"), actor=self.server.actor,  # type: ignore[attr-defined]
                                            now=now_iso())
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "cards": cards})

    def _approval(self, task_id: str, kind: str) -> None:
        """Record bound consent, then continue its canonical execution/checkpoint outside approval locks."""
        allowed = ({"action", "gate_id", "summary", "evidence", "content_ref", "resolves_blocker"} if kind == "request"
                   else {"request_id", "action", "gate_id", "binding", "decision", "note", "local_checkpoint"})
        try:
            payload = self._body()
            # Grants, approvals and gates are written only by the decision itself, never named by a client.
            store._refuse_fields(payload, tuple(allowed))
            common = {"actor": self.server.actor, "now": now_iso(), "via": "companion"}  # type: ignore[attr-defined]
            if kind == "request":
                result = self.board.request_approval(
                    task_id, action=payload.get("action"), gate=payload.get("gate_id"),
                    summary=payload.get("summary"), evidence=payload.get("evidence"),
                    content_ref=payload.get("content_ref"),
                    resolves_blocker=payload.get("resolves_blocker", False), **common)
            else:
                result = self.board.decide(
                    task_id, request_id=payload.get("request_id"), action=payload.get("action"),
                    gate=payload.get("gate_id"), binding=payload.get("binding"),
                    decision=payload.get("decision"), note=payload.get("note"),
                    expected_revision=payload.get("expected_revision"),
                    local_checkpoint=payload.get("local_checkpoint"), **common)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        if kind == "decide" and result.get("closed_automatically"):
            serial_current = False
            with contextlib.suppress(store.StoreError):
                queue_doc = task_queue.QueueStore(self.board.workflow).load()
                serial_current = queue_doc.get("serial_run") == "running" and (
                    queue_doc.get("current") or {}).get("task_id") == int(task_id)
            self._reconcile_queue()
            if serial_current:
                result["queue"] = self._advance_queue()
        if kind == "decide" and payload.get("action") == "task_execute":
            # Only this Companion decision continues the Start it answers; a CLI or MCP decision grants only.
            # Identical replays can recover an interrupted delivery; canonical
            # claims and checkpoint journals prevent duplicate execution.
            try:
                live = self._live()
                self._reconcile(task_id, live)
                held = task_branches.start_problem(self.board, self.server.execution_config(), task_id, live) \
                    if payload.get("decision") == "approve" else None  # git reads: before any lock  # type: ignore[attr-defined]

                def admit_claim():
                    if task_queue.contains(self.board, int(task_id)):
                        return f"Task #{task_id} already has a place in the execution queue"
                    return held or task_queue.slot_problem(self.board, live, probe_workers=True, exclude=int(task_id))

                kickoff = task_execution.after_decision(
                    self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                    approval_request_id=result["request"]["id"], decision=payload.get("decision"),
                    actor=self.server.actor, now=now_iso(), live=live,  # type: ignore[attr-defined]
                    probe=self._probe(), admit=lambda: held, admit_claim=admit_claim)
            except store.StoreError as exc:
                kickoff = {"outcome": "error", "dispatch": False, "message": exc.message}
            if kickoff is not None:
                result["kickoff"] = self._continued(kickoff)
                result["card"] = self._card_with_execution(int(task_id))
            elif (payload.get("decision") == "approve"
                  and (result["request"].get("via") != "preparation" or task_queue.contains(self.board, int(task_id)))
                  and result["request"]["id"] not in task_execution.Ledger(self.board.workflow, int(task_id)).load().get("consumed", [])):
                # The approval makes a queued task eligible; the queue starts it only when the checkout is free.
                if not task_queue.contains(self.board, int(task_id)):
                    ticket = self.board.read_ticket(task_id)
                    task_queue.enqueue(self.board, self.server.execution_config(), task_id,
                        expected_revision=ticket["board"]["revision"], actor=self.server.actor, now=now_iso(),
                        live=self._live(), probe=self._probe())
                result["queue"] = self._advance_queue()
                result["card"] = self._card_with_execution(int(task_id))
        if (kind == "decide" and payload.get("action") == "commit" and payload.get("decision") == "approve"
                and str(result["request"].get("content_ref") or "").startswith("checkpoint ")):
            # Replays finish an interrupted approved intent/commit through the
            # same journal; no Git runs while the approval's locks are held.
            try:
                result["finalization"] = task_branches.finalize_reviewed(
                    self.board, self.server.execution_config(), int(task_id), live=self._live(),
                    actor=self.server.actor, now=now_iso())
            except OSError as exc:
                result["finalization"] = {"state": "held", "ready": False,
                    "problem": "Commit approval was recorded; checkpoint persistence was interrupted. Retry checkpoint in Inspect: " + str(exc)}
            finalized = result["finalization"] or {}
            result["queue"] = self._advance_queue() if finalized.get("state") != "held" else self._queue_view(read_only=True)
            result["next_step"] = ("Checkpoint " + finalized["sha"] + " recorded. Already-approved queued work continues when eligible."
                                   if finalized.get("state") == "checkpointed" else finalized.get("problem") or
                                   "Commit approval recorded. Use checkpoint recovery in Inspect if the checkout remains held.")
            result["card"] = self._card_with_execution(int(task_id))
        self._json(201 if kind == "request" and result["created"] else 200, {"ok": True, **result})

    def _finalize(self, task_id: int) -> None:
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision", "refresh", "paths", "revalidate"))
            if any(type(payload.get(key, False)) is not bool for key in ("refresh", "revalidate")):
                raise store.StoreError("refresh and revalidate must be true or false")
            revision = self.board.read_ticket(task_id)["board"]["revision"]
            if payload.get("expected_revision") != revision:
                raise store.StaleEdit(task_id, payload.get("expected_revision"), revision)
            result = task_branches.finalize_reviewed(self.board, self.server.execution_config(), task_id,
                live=self._live(), actor=self.server.actor, now=now_iso(), refresh=payload.get("refresh", False),
                paths=payload.get("paths"), revalidate=payload.get("revalidate", False))
            queue = self._advance_queue() if (result or {}).get("state") != "held" else self._queue_view(read_only=True)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "finalization": result, "queue": queue,
                         "card": self._card_with_execution(task_id)})

    def _continued(self, outcome: dict) -> dict:
        """Dispatch a decision's outcome; a started continuation leaves the queue's parked list, once."""
        if outcome.get("serial_revision") is not None:
            return self._dispatch(outcome, serial_revision=outcome["serial_revision"])
        if outcome.get("outcome") == "not_admitted" and not outcome.get("validation_amendment"):
            task_id = outcome["task_id"]
            if not task_queue.contains(self.board, task_id):
                ticket = self.board.read_ticket(task_id)
                queued = task_queue.enqueue(self.board, self.server.execution_config(), task_id,
                    expected_revision=ticket["board"]["revision"], actor=self.server.actor, now=now_iso(),
                    live=self._live(), probe=self._probe())
                if not queued["queued"]:
                    return {**outcome, "message": queued["message"]}
            return {**outcome, "outcome": "queued", "queued": True, "message": "Approved continuation queued; it starts once the checkout is free", "queue": self._advance_queue()}
        if outcome.get("dispatch") and outcome.get("workflow_id"):
            task_queue.continuation_started(self.board, outcome["task_id"], outcome["workflow_id"], now=now_iso(),
                serial_request=outcome["request_id"] if outcome.get("validation_amendment") else None)
        return self._dispatch(outcome)

    def _dispatch(self, outcome: dict, *, serial_revision: int | None = None) -> dict:
        """Hand a fresh claim to the dispatcher once every lock is released; report what is known."""
        if outcome.get("dispatch") and not task_queue.attach_serial_continuation(
                self.board, outcome["task_id"], outcome["workflow_id"], now=now_iso(), expected_revision=serial_revision):
            reason = "Queue position retained. Use Continue when this task is the blocked head."
            with contextlib.suppress(store.StoreError, OSError):
                task_execution.record_dispatch_hold(self.board, outcome['task_id'], outcome['workflow_id'], reason)
            outcome = {**outcome, "dispatch": False,
                       "message": reason}
        if outcome.get("dispatch"):
            try:
                self.server.execution_dispatch(self.board.for_task(outcome["task_id"]), outcome["task_id"], outcome["workflow_id"])  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - the claim stays; its state shows what is known
                outcome["message"] = (f"Dispatch of {outcome['workflow_id']} is uncertain ({exc}); it is not retried "
                                      "automatically. Check Inspect before acting")
        outcome["execution"] = task_execution.execution_view(
            self.board.workflow, self.server.execution_runs_dir, outcome["task_id"],  # type: ignore[attr-defined]
            live=self._live()) if "task_id" in outcome else None
        if outcome.get("dispatch"):
            from harmony import task_continuation
            active = task_execution.Ledger(self.board.workflow, outcome["task_id"]).load().get("active") or {}
            terms = task_continuation.launched_terms(self.board.read_ticket(outcome["task_id"]), active)
            if (terms or {}).get("kind") == task_continuation.RETURN_FOR_CORRECTIONS and active.get("state") == "dispatch_pending" and active.get("reason"):
                outcome.update(dispatch=False, outcome="not_admitted",
                    message="Correction authorized, but not started: " + active["reason"]
                    + " Review the hold in Inspect; use the existing Continue action when ready. Global dispatch remains unchanged.")
        return outcome

    def _live(self) -> list:
        """The recorder's running records with their live proof (never a pid alone)."""
        return task_execution.live_runs(self.server.execution_runs_dir)  # type: ignore[attr-defined]

    def _reconcile(self, task_id: object, live: list, *, scoped=None) -> bool:
        """Evidence-only settling of a workflow whose worker is gone; it never launches. Failures leave it as is."""
        try:
            return task_execution.reconcile(scoped or self.board, task_id, self.server.execution_runs_dir, live)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - a board read never fails on one task's damaged evidence
            return False  # the guard stays; the card's execution view shows what is known

    def _reconcile_final_review(self, card: dict, execution: dict | None) -> dict:
        """Prepare the request a passed review is ready for; repeated polls change nothing and decide nothing."""
        review = card.get("final_review") or {}
        if review.get("state") != "ready":
            return card
        hold = _final_review_hold(execution)
        if hold:
            card["final_review"] = {**review, "state": "unmet", "problems": [hold], "can_offer": False,
                                    "gate": "Not ready for final review: " + hold,
                                    "next_action": f"Before final review: {hold}."}
            card["meta"] = {**card["meta"], "gate": {"value": card["final_review"]["gate"], "source": "final_review"},
                            "next_action": {"value": card["final_review"]["next_action"], "source": "final_review"}}
            card["meta"]["blocker"] = {"shown": True, **card["meta"]["gate"]}
            return card
        try:
            prepared = self.board.prepare_final_review(card["id"], actor="final-review-sync", now=now_iso(),
                                                       via="final_review_sync")
        except store.StoreError:
            return card  # the card still says `ready`, and Inspect offers it
        return {**prepared["card"], "followed_up_by": card["followed_up_by"]}

    def _final_review(self, task_id: str) -> None:
        """A human's explicit offer of the final review from Inspect. It requests; only a decision grants."""
        try:
            parsed = store.parse_task_id(task_id)
            if self._body():
                raise store.StoreError("offering a final review takes no fields")
            hold = _final_review_hold(task_execution.execution_view(
                self.board.workflow, self.server.execution_runs_dir, parsed, live=self._live()))  # type: ignore[attr-defined]
            if hold:
                raise store.StoreError(f"Task #{parsed}: final review cannot be offered: {hold}. Nothing was written.",
                                       code=409)
            result = self.board.prepare_final_review(parsed, actor=self.server.actor, now=now_iso(),  # type: ignore[attr-defined]
                                                     via="companion", reoffer=True)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        result["card"] = self._card_with_execution(parsed)
        self._json(201 if result["created"] else 200, {"ok": True, **result})

    def _cancellation_proof(self):
        """The proof reader finalization calls inside its locks; the strict recorder read unless a test injects one."""
        return getattr(self.server, "cancellation_proof", None)  # None: strict_proof(runs_dir)

    def _settle_cancellation(self, card: dict) -> dict:
        """Retry a pending cancellation from fresh proof; the card says why it is still pending."""
        result = task_cancellation.settle_on_read(self.board, card["id"],
                                                  runs_dir=self.server.execution_runs_dir,  # type: ignore[attr-defined]
                                                  proof=self._cancellation_proof(),
                                                  actor="cancellation-sync", now=now_iso())
        if result is None:
            return card
        if result["outcome"] == "cancelled":
            return self.board.card(card["id"])
        card["cancellation"].update(pending_reasons=result["reasons"], action=result.get("action"))
        return card

    def _cancel(self, task_id: int) -> None:
        """Cancel one task: the barrier at once, final only once nothing of it can run. Never stops a process."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("request_id", "expected_revision", "reason"))
            # The barrier is recorded first; evidence is read afterwards, fresh, inside finalization's locks.
            result = task_cancellation.request_cancellation(
                self.board, task_id, request_id=payload.get("request_id"),
                expected_revision=payload.get("expected_revision"), reason=payload.get("reason"),
                actor=self.server.actor, now=now_iso(),  # type: ignore[attr-defined]
                runs_dir=self.server.execution_runs_dir, proof=self._cancellation_proof())  # type: ignore[attr-defined]
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        card = self._card_with_execution(task_id)
        if result["outcome"] == "pending" and card.get("cancellation"):
            card["cancellation"].update(pending_reasons=result["reasons"], action=result.get("action"))
        self._json(202 if result["outcome"] == "pending" else 200, {"ok": True, **result, "card": card})

    def _card_with_execution(self, task_id: int) -> dict:
        card = self.board.card(task_id)
        live = self._live()
        card["execution"] = task_execution.execution_view(self.board.workflow, self.server.execution_runs_dir,  # type: ignore[attr-defined]
                                                          task_id, live=live, board=self.board)
        card = task_execution.project_execution_card(self.board, card, card['execution'])
        return self._with_outcome(card, live)

    def _with_outcome(self, card: dict, live: list, fingerprint=None) -> dict:
        """A stopped workflow's account for Inspect. Damaged evidence is said, and never fails a board read."""
        try:
            found = task_outcome.account(self.board, self.server.execution_config(), card["id"],  # type: ignore[attr-defined]
                                         live=live, fingerprint=fingerprint)
            if found:
                card["outcome"] = found
        except Exception as exc:  # noqa: BLE001
            card["outcome_problem"] = f"The stopped run's account cannot be shown ({exc}); its records are unchanged"
        return card

    def _evidence(self, task_id: int) -> None:
        """One recorded evidence item of the task's stopped-run account, by the id the account listed."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        try:
            found = task_outcome.evidence(self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                                          (query.get("item") or [None])[0], runs_dir=self.server.execution_runs_dir,  # type: ignore[attr-defined]
                                          live=self._live())
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **found})

    def _prepare_continuation(self, task_id: int) -> None:
        """Request only: derive and record the bounded offer of an exhausted workflow. Grants and starts nothing."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision",))
            outcome = task_outcome.prepare(self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                                           expected_revision=payload.get("expected_revision"),
                                           actor=self.server.actor, now=now_iso(), live=self._live())  # type: ignore[attr-defined]
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    def _verify_served(self, task_id: int) -> None:
        """Verify served version: check, read only, that the local runtime runs and serves this task's reviewed
        result and renders at desktop and narrow widths, and record it. Activates, grants and starts nothing."""
        try:
            store._refuse_fields(self._body(), ())
            busy = task_queue.slot_problem(self.board, self._live(), probe_workers=True)
            if busy:
                raise store.StoreError(f"Not verified while {busy}; the reviewed checkout is checked once it is free",
                                       code=409)
            record = task_evidence.verify_served(self.board, task_id, now=now_iso())
            if record["state"] == "verified":
                task_branches.finalize_reviewed(self.board, self.server.execution_config(), task_id,
                    live=self._live(), actor=self.server.actor, now=now_iso())
                self._advance_queue()
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "served": record, "card": self._card_with_execution(task_id)})

    def _start_continuation(self, task_id: int) -> None:
        """Start a continuation a human already authorized once what held it has cleared. It authorizes nothing."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("approval_request_id", "workflow_id", "expected_revision"))
            live = self._live()
            self._reconcile(task_id, live)
            config, actor, now = self.server.execution_config(), self.server.actor, now_iso()  # type: ignore[attr-defined]
            held = task_branches.start_problem(self.board, config, task_id, live)
            execution = task_execution.execution_view(self.board.workflow, self.board.runs_dir, task_id,
                                                      live=live, board=self.board) or {}
            approval_id = payload.get('approval_request_id')
            action = execution.get('continue_action')
            if payload.get('workflow_id') is not None:
                ticket = self.board.read_ticket(task_id)
                revision = store._normalise_board(ticket.get('board'), ticket)['revision']
                if type(payload.get('expected_revision')) is not int or payload['expected_revision'] != revision:
                    raise store.StaleEdit(task_id, payload.get('expected_revision'), revision)
                if approval_id or execution.get('workflow_id') != payload['workflow_id'] or action not in ('dispatch', 'resume'):
                    raise store.StoreError(execution.get('reason') or 'This workflow is not ready to continue.', code=409)
                if task_queue.contains(self.board, task_id):
                    raise store.StoreError('This workflow has a queue position. Continue it from the queue.', code=409)
                if action == 'dispatch':
                    busy = held or task_queue.slot_problem(self.board, live, probe_workers=True, exclude=task_id)
                    if busy:
                        raise store.StoreError(busy, code=409)
                    outcome = task_execution.replay_start(self.board, task_id, execution['request_id'])
                else:
                    outcome = task_execution.resume_interrupted(self.board, config, task_id, execution['workflow_id'],
                        live=live, now=now, probe=self._probe(), actor=actor, explicit=True, admit=lambda: held)
                if not outcome:
                    raise store.StoreError('The retained workflow changed. Reload before continuing.', code=409)
                outcome = {**outcome, 'task_id': task_id, 'workflow_id': execution['workflow_id']}
            elif action == 'activate_approved' and execution['approval_request_id'] == approval_id:
                outcome = task_execution.after_decision(self.board, config, task_id, approval_request_id=approval_id,
                    decision='approve', actor=actor, now=now, live=live, probe=self._probe(), admit=lambda: held)
                if outcome is None:
                    raise store.StoreError('The approved recovery changed. Reload before continuing.', code=409)
            else:
                outcome = task_continuation.start_approved(self.board, config, task_id, approval_request_id=approval_id,
                    actor=actor, now=now, live=live, probe=self._probe(), admit=lambda: held)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        outcome = self._continued(outcome)
        self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    def _claim_notices(self) -> None:
        """Take up the queue's undelivered terminal outcomes for one channel: each is reported to Codex once."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("via", "limit"))
            result = task_queue.claim_notices(self.board, self.server.execution_config(), via=payload.get("via"),  # type: ignore[attr-defined]
                                              now=now_iso(), live=self._live(), limit=payload.get("limit"))
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **result})

    def _completion_policy(self, task_id: int) -> None:
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision", "human_acceptance_required", "note"))
            result = self.board.set_completion_policy(task_id, **payload, actor=self.server.actor,
                                                       now=now_iso(), via="companion")
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **result})

    def _continuation(self, task_id: int) -> None:
        """Request only: an exhausted workflow needs a fresh explicit human decision."""
        from harmony import task_continuation
        try:
            payload = self._body()
            if 'validation_evidence' in payload:
                from harmony import task_validation_amendment
                store._refuse_fields(payload, ('request_id', 'expected_revision', 'validation_evidence'))
                outcome = task_validation_amendment.request(self.board, self.server.execution_config(), task_id,
                    request_id=payload.get('request_id'), expected_revision=payload.get('expected_revision'),
                    evidence=payload['validation_evidence'], actor=self.server.actor, now=now_iso(), live=self._live())
                self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})
                return
            store._refuse_fields(payload, ("request_id", "expected_revision", "remaining_scope", "evidence", "validation",
                                           "reuse_implementation"))
            if set(payload) - {"reuse_implementation"} != {"request_id", "expected_revision", "remaining_scope", "evidence", "validation"}:
                raise store.StoreError("continuation requires request_id, expected_revision, remaining_scope, evidence and validation")
            payload["scope"] = payload.pop("remaining_scope")
            outcome = task_continuation.request(self.board, self.server.execution_config(), task_id,
                **payload, actor=self.server.actor, now=now_iso(), live=self._live(),
                runs_dir=self.server.execution_runs_dir)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    def _validation_recovery(self, task_id: int) -> None:
        """Validation-only recovery of an exhausted workflow under its own consent (task_continuation.recover_validation).
        It approves nothing and runs no writer; a repeat of the same request never duplicates work."""
        from harmony import task_continuation
        fields = ("request_id", "workflow_id", "review_run_id", "review_sha256", "criterion", "checks")
        try:
            payload = self._body()
            store._refuse_fields(payload, fields)
            if set(payload) != set(fields):
                raise store.StoreError("a validation recovery requires " + ", ".join(fields))
            live = self._live()
            self._reconcile(task_id, live)
            held = task_branches.start_problem(self.board, self.server.execution_config(), task_id, live)  # type: ignore[attr-defined]
            outcome = task_continuation.recover_validation(
                self.board, self.server.execution_config(), task_id, **payload,  # type: ignore[attr-defined]
                actor=self.server.actor, now=now_iso(), live=live, probe=self._probe(),  # type: ignore[attr-defined]
                admit=lambda: held)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        outcome = self._dispatch(outcome)
        self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    def _environment_continuation(self, task_id: int) -> None:
        """Investigate an exact stopped workflow without operator-supplied evidence."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision", "binding"))
            live = self._live()
            execution = task_execution.execution_view(self.board.workflow, self.board.runs_dir, task_id,
                                                      live=live, board=self.board) or {}
            recovery = execution.get('environment_recovery')
            if (recovery is None or payload.get("binding") != recovery["binding"]
                    or type(payload.get("expected_revision")) is not int
                    or payload.get("expected_revision") != recovery["expected_revision"]):
                raise store.StoreError("The stopped workflow or its approval changed. Reload before continuing.", code=409)
            outcome = task_queue.investigate_environment(self.board, self.server.execution_config(), task_id,
                recovery, actor=self.server.actor, now=now_iso(), live=live, probe=self._probe())
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **self._dispatch(outcome)})

    def _return_for_corrections(self, task_id: int) -> None:
        """Asks to return a passed workflow, which stays as it is until a human approves. Only a repeat after that
        approval can start anything: it finishes that same approved activation."""
        from harmony import task_continuation
        fields = ("request_id", "expected_revision", "remaining_scope", "evidence", "validation", "expected_settings_sha")
        try:
            payload = self._body()
            store._refuse_fields(payload, fields)
            required = ("request_id", "expected_revision", "remaining_scope")
            if not set(required).issubset(payload):
                raise store.StoreError("a return for corrections requires " + ", ".join(required))
            # Inspect reuses the task's effective checks and passed-review evidence.
            # Explicit API callers may still supply their existing full payload.
            board, config = task_projects.context(self.board, self.server.execution_config(), task_id)
            if "validation" not in payload:
                payload["validation"] = task_continuation.offered_validation(config, board.read_ticket(task_id))
            if "evidence" not in payload:
                graph, _ = board.graph(task_id)
                reviews = [n for n in (graph or {}).get("nodes", [])
                           if n["type"] == "review" and n["state"] == "completed"]
                payload["evidence"] = list((reviews[-1] if reviews else {}).get("evidence_refs") or [])
            payload["scope"] = payload.pop("remaining_scope")
            live = self._live()
            self._reconcile(task_id, live)
            held = task_branches.start_problem(self.board, self.server.execution_config(), task_id, live)  # type: ignore[attr-defined]
            outcome = task_continuation.request(
                self.board, self.server.execution_config(), task_id, **payload,  # type: ignore[attr-defined]
                actor=self.server.actor, now=now_iso(), live=live, probe=self._probe(),  # type: ignore[attr-defined]
                kind=task_continuation.RETURN_FOR_CORRECTIONS, admit=lambda: held)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        outcome = self._dispatch(outcome)
        self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    def _budget_authorization(self, task_id: int) -> None:
        """Record an explicit existing user increment; grants no new task execution or dispatch."""
        from harmony import task_budget
        try:
            payload = self._body()
            fields = ('authorization_ref', 'additional_budget', 'execution_sha', 'expected_revision', 'note')
            store._refuse_fields(payload, fields)
            if set(payload) != set(fields):
                raise store.StoreError('Budget authorization requires ' + ', '.join(fields))
            result = task_budget.record_authorization(self.board, self.server.execution_config(), task_id,
                **payload, actor=self.server.actor, now=now_iso())
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {'ok': True, **result})

    def _start(self, task_id: int) -> None:
        """The explicit Start on a To Do card: the only request that may launch work."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("request_id", "expected_revision", "environment_resolution"))
            # The recorder's proof is taken before any lock; a gone worker's attempt is settled from evidence first.
            live = self._live()
            self._reconcile(task_id, live)
            # Git reads happen here, before kickoff takes its locks; a refusal claims and consumes nothing.
            held = task_branches.start_problem(self.board, self.server.execution_config(), task_id, live)  # type: ignore[attr-defined]
            outcome = task_execution.kickoff(
                self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                request_id=payload.get("request_id"), expected_revision=payload.get("expected_revision"),
                actor=self.server.actor, now=now_iso(), live=live,  # type: ignore[attr-defined]
                probe=self._probe(), admit=lambda: held, environment_resolution=payload.get("environment_resolution"))
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        outcome = self._dispatch(outcome)
        if outcome["outcome"] == "not_admitted":
            self._kick_delivery()
        if outcome["outcome"] == "missing_config":
            self._preparation_step(task_id, outcome, payload.get("expected_revision"))
        self._json(202 if outcome["outcome"] == "dispatched" else 200,
                   {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    def _chat_execution(self, task_id: int, action: str) -> None:
        """Chat's execution offer or the user's explicit decision on it (task_chat.py): the same kickoff, decision,
        continuation and queue as the board; the offer never launches, and only an approval of it may."""
        fields = {"offer": ("request_id", "additional_budget", "run_only"),
                  "decide": ("request_id", "decision", "approval_request_id", "binding_token", "execution_sha",
                             "expected_revision", "note", "environment_resolution")}[action]
        try:
            payload = self._body()
            store._refuse_fields(payload, fields)
            live = self._live()
            self._reconcile(task_id, live)
            # Git and ledger reads happen here, before any lock: the branch check and the queue's own slot check.
            held = task_branches.start_problem(self.board, self.server.execution_config(), task_id, live)  # type: ignore[attr-defined]
            slot = task_queue.slot_problem(self.board, live, probe_workers=False, exclude=task_id)
            common = {"actor": self.server.actor, "now": now_iso(), "live": live, "probe": self._probe(),  # type: ignore[attr-defined]
                      "hold": lambda: slot or held, "admit": lambda: held}
            if action == "offer":
                result = task_chat.offer(self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                                         request_id=payload.get("request_id"), additional_budget=payload.get("additional_budget"),
                                         run_only=payload.get("run_only"), **common)
            else:
                result = task_chat.decide(self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                                          operator=self.operator, **{key: payload.get(key) for key in fields}, **common)
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        if result.get("kickoff") and result["kickoff"].get("task_id") is not None:
            kickoff = result["kickoff"]
            result["kickoff"] = self._continued(kickoff) if kickoff.get("validation_amendment") else self._dispatch(kickoff)
            result["launched"] = bool(result["kickoff"].get("dispatch"))
            if result["kickoff"].get("outcome") == "not_admitted":
                self._kick_delivery()
        if result.get("queued"):
            result["queue"] = self._advance_queue()
        self._json(200, {"ok": True, **result, "card": self._card_with_execution(task_id)})

    def _preparation_step(self, task_id: int, outcome: dict, expected_revision: object) -> None:
        """A refused Start says what to do next, as structured actions from the shared readiness service; a
        missing definition is prepared (an unreviewed proposal at most). Never a launch, intent or grant."""
        try:
            report = task_readiness.readiness(self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                                              live=self._live(), probe=self._probe())
            outcome["actions"] = report["actions"]
            if not report["definition"]["complete"] or any(p["state"] == "unreviewed"
                                                           for p in report["definition"]["proposals"]):
                outcome["preparation"] = task_readiness.prepare(self.board, task_id,
                                                                expected_revision=expected_revision,
                                                                now=now_iso(), via="start")
        except store.StoreError as exc:
            outcome.setdefault("actions", [])
            outcome["preparation"] = {"source": "error", "proposal": None, "grants_execution": False,
                                      "message": "Preparation could not be checked: " + exc.message}

    def _prepare(self, task_id: int) -> None:
        """Show (or record, unreviewed) what preparing this definition needs. Nothing is saved or started."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision", "validation_checks", "project_path"))
            result = task_readiness.prepare(self.board, task_id, expected_revision=payload.get("expected_revision"),
                                            now=now_iso(), via="companion", validation_checks=payload.get("validation_checks"),
                                            project_path=payload.get("project_path"))
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **result, "card": self._card_with_execution(task_id)})

    def _reopen_pre_run(self, task_id: int) -> None:
        """Return an unstarted blocked card to To Do without granting or dispatching work."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision",))
            card = task_readiness.reopen_pre_run(
                self.board, task_id, expected_revision=payload.get("expected_revision"),
                actor=self.server.actor, now=now_iso(), live=self._live)
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "card": card})

    def _managed_review(self, task_id: int, action: str) -> None:
        from harmony import kanban_intake
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision", "proposal_id", "execution_settings", "intent")
                                  + (("review_token",) if action == "approve" else ()), owned=('execution_settings',))
            common = dict(expected_revision=payload.get("expected_revision"), intent=payload.get('intent', 'start'),
                          proposal_id=payload.get("proposal_id"), execution_settings=payload.get('execution_settings'),
                          live=self._live(), probe=self._probe())
            config = self.server.execution_config()
            if action == "preview" and common['intent'] == 'queue_review':
                result = task_queue.review_approval(self.board, config, task_id,
                    expected_revision=common['expected_revision'], actor=self.server.actor, now=now_iso(),
                    live=common['live'], probe=common['probe'])
            elif action == "preview":
                result = kanban_intake.preview(self.board, config, task_id, **common)
            else:
                held = task_branches.start_problem(self.board, config, task_id, common['live'])
                queue_hold = None
                now = now_iso()

                def admit():
                    nonlocal queue_hold
                    if task_queue.contains(self.board, task_id):
                        queue_hold = f"Task #{task_id} already has a place in the execution queue"
                    else:
                        queue_hold = task_continuation.admission_problem(self.board, task_id, common['live'])
                    return queue_hold or held

                result = kanban_intake.approve(self.board, config, task_id, **common,
                    review_token=payload.get("review_token"), actor=self.server.actor, now=now,
                    runs_dir=self.server.execution_runs_dir, admit=admit)
                if result.get('queued') and not result.get('replayed'):
                    result['queue'] = self._advance_queue()
                if ("intent" not in payload and result.get("outcome") == "not_admitted"
                        and (queue_hold or task_queue.contains(self.board, task_id))):
                    if not task_queue.contains(self.board, task_id):
                        ticket = self.board.read_ticket(task_id)
                        added = task_queue.enqueue(self.board, config, task_id,
                            expected_revision=ticket["board"]["revision"], actor=self.server.actor,
                            now=now, live=common["live"], probe=common["probe"])
                        if not added["queued"]:
                            raise store.StoreError(added["message"], code=409)
                    result.update(outcome="queued", queued=True,
                                  message=f"Task #{task_id} is approved and waiting in the execution queue.")
                    advanced = self._advance_queue()
                    result["queue"] = advanced
                    if any(launched == task_id for launched, _ in advanced["dispatched"]):
                        result["message"] = advanced["message"]
                result = self._dispatch(result)
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, **result, "card": self._card_with_execution(task_id)})

    def _request_execution(self, task_id: int) -> None:
        """Request only: the execution approval request for the prepared definition. Never dispatches."""
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision",))
            live = self._live()
            self._reconcile(task_id, live)
            outcome = task_execution.request_execution(
                self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                expected_revision=payload.get("expected_revision"), actor=self.server.actor,  # type: ignore[attr-defined]
                now=now_iso(), live=live, probe=self._probe())
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        if outcome["outcome"] == "missing_config":
            try:
                outcome["actions"] = task_readiness.readiness(
                    self.board, self.server.execution_config(), task_id, live=live,  # type: ignore[attr-defined]
                    probe=self._probe())["actions"]
            except store.StoreError:
                outcome["actions"] = []
        self._json(200, {"ok": True, **outcome, "card": self._card_with_execution(task_id)})

    # -- execution queue -------------------------------------------------

    def _queue_view(self, live: list | None = None, *, read_only=False) -> dict:
        """Reconciles overtaken state, otherwise reads; a damaged queue or ticket never fails a board read, and is
        never shown as empty."""
        try:
            live = self._live() if live is None else live
            if not read_only:
                task_queue.reconcile(self.board, live, now_iso())
            queue = task_queue.view(self.board, self.server.execution_config(), live)  # type: ignore[attr-defined]
            control = queue.get("orchestration")
            if control:
                now = time.time()
                control["reading"] = observability_freshness.reading(
                    {"state": control["state"], "system_state": control.get("system_state")}, "workflow coordinator",
                    now, observability_freshness.LIVE_MAX_AGE, now=now)
            return queue
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "state": "unreadable", "entries": [], "revision": None,
                    "message": f"The execution queue cannot be shown ({exc}); nothing is started from it"}

    def _reconcile_queue(self) -> None:
        """A completion clears the task's overtaken queue state now; after a failure here the next read does."""
        try:
            task_queue.reconcile(self.board, self._live(), now_iso())
        except Exception:  # noqa: BLE001 - the completion stands and `view` still shows the reconciled queue
            pass

    def _advance_queue(self) -> dict:
        """Advance after an explicit human action: settle the queued workflow, dispatch at most one."""
        try:
            result = task_queue.advance(
                self.board, self.server.execution_config(), live=self._live(),  # type: ignore[attr-defined]
                actor=self.server.actor, now=now_iso(), probe=self._probe(),  # type: ignore[attr-defined]
                runs_dir=self.server.execution_runs_dir,  # type: ignore[attr-defined]
                dispatch=self.server.execution_dispatch,  # type: ignore[attr-defined]
                deliver=False)  # this process is the served runtime: the worker's exit delivers, never a request
        except store.StoreError as exc:
            return {"dispatched": [], "message": "The queue was not advanced: " + exc.message, "error": True}
        self._kick_delivery()
        return {"dispatched": [list(item) for item in result["dispatched"]], "message": result["message"]}

    def _kick_delivery(self) -> None:
        """A writer held behind a due local delivery gets it delivered: in its own detached process, which then
        advances the queue as a worker's exit does, since the activation may restart this server."""
        server = self.server
        deliver = server.execution_deliver  # type: ignore[attr-defined]
        if deliver is None and server.execution_dispatch is server._product_dispatch:  # type: ignore[attr-defined]
            deliver = lambda board: task_execution.spawn_delivery(board, runs_dir=server.execution_runs_dir)  # type: ignore[attr-defined]  # noqa: E731
        if deliver is None:
            return
        with contextlib.suppress(store.StoreError, OSError):
            if task_evidence.awaiting_delivery(self.board):
                deliver(self.board)

    def _queue_action(self, action: str) -> None:
        """Queue, remove, reorder, decide, Run again or Run next. Only queue state changes, except that Run again
        returns its card from the queue's own Blocked projection to To Do; tickets are otherwise never edited here."""
        if action == "notices":
            self._claim_notices()
            return
        allowed = {"add": ("task_id", "expected_revision", "stage_only"), "remove": ("task_id", "expected_revision"),
                   "reorder": ("order", "expected_revision"), "decide": ("decision", "task_id", "expected_revision", "provider_time_offer"),
                   "run_again": ("task_id", "expected_revision"), "advance": ("expected_revision",),
                   "checkpoints": ("allow", "expected_revision"),
                   "providers": ("provider", "enabled", "expected_revision"),
                   "pause": ("paused", "expected_revision", "reason"),
                   "stop": ("expected_revision",), "resume_stop": ("expected_revision",)}
        if action not in allowed:
            self._error(404, f"no such path {self.path!r}")
            return
        try:
            payload = self._body()
            store._refuse_fields(payload, allowed[action])
            now = now_iso()
            advanced = None
            if action in ("stop", "resume_stop"):
                handler = task_queue.stop_orchestration if action == "stop" else task_queue.resume_orchestration
                result = handler(self.board, expected_revision=payload.get("expected_revision"),
                                 actor=self.server.actor, now=now)
            elif action == "providers":
                result = task_queue.set_provider_enabled(self.board, provider=payload.get("provider"),
                            enabled=payload.get("enabled"), expected_revision=payload.get("expected_revision"))
            elif action == "pause":
                result = task_queue.set_operator_pause(self.board, paused=payload.get("paused"),
                            expected_revision=payload.get("expected_revision"), actor=self.server.actor,
                            now=now, reason=store._clean_text(payload.get("reason"), "reason", limit=1000) or "")
            elif action == "add":
                result = task_queue.enqueue(self.board, self.server.execution_config(), payload.get("task_id"),  # type: ignore[attr-defined]
                                            expected_revision=payload.get("expected_revision"),
                                            actor=self.server.actor, now=now, live=self._live(),  # type: ignore[attr-defined]
                                            probe=self._probe(), stage_only=payload.get("stage_only", False))
                if result["queued"] and not payload.get("stage_only"):
                    advanced = self._advance_queue()
                elif not result["queued"]:
                    try:
                        result["actions"] = task_readiness.readiness(
                            self.board, self.server.execution_config(), payload.get("task_id"),  # type: ignore[attr-defined]
                            live=self._live(), probe=self._probe())["actions"]
                    except store.StoreError:
                        result["actions"] = []
            elif action == "remove":
                result = task_queue.remove(self.board, payload.get("task_id"),
                                           expected_revision=payload.get("expected_revision"), now=now)
            elif action == "reorder":
                result = task_queue.reorder(self.board, payload.get("order"),
                                            expected_revision=payload.get("expected_revision"), now=now)
            elif action == "decide":
                config, live = self.server.execution_config(), self._live()
                recovery, held, saved_scope, approved = None, None, None, None
                if payload.get("decision") == "continue":
                    task_id = store.parse_task_id(payload.get("task_id"))
                    document = task_queue.QueueStore(self.board.workflow).load()
                    current = document.get("current") or {}
                    if current.get("task_id") == task_id:
                        ledger = task_execution.Ledger(self.board.workflow, task_id).load()
                        active = ledger.get("active") or {}
                        auth_id = (active.get("authorization") or {}).get("approval_request_id")
                        request = store._approved_request(self.board.read_ticket(task_id), auth_id) or {}
                        terms = (request.get("execution_offer") or {}).get("validation_amendment") or {}
                        revision = payload.get("expected_revision")
                        if (terms.get("source") in ("scope_budget", "saved_scope")
                                and active.get("workflow_id") == current.get("workflow_id") == terms.get("workflow_id")
                                and type(revision) is int and revision in (document["revision"], terms.get("queue_revision"))):
                            view = task_execution.execution_view(self.board.workflow, self.server.execution_runs_dir,
                                task_id, live=live, board=self.board, ledger=ledger) or {}
                            self._json(200, {"ok": True, "message": "This amended workflow already owns the serial slot.",
                                "recovery": {"dispatch": False, "workflow_id": active["workflow_id"],
                                             "run_id": view.get("run_id"), "execution": view}})
                            return
                    paused = document.get("paused") or {}
                    if paused.get("kind") == "serial_failure" and paused.get("task_id") == task_id:
                        execution = task_queue.serial_recovery_view(self.board, paused, live)
                        action = execution.get('continue_action')
                        if action in ('scope_budget', 'saved_scope', 'investigate', 'activate_approved'):
                            queue_revision = payload.get("expected_revision")
                            if type(queue_revision) is not int:
                                raise store.StoreError("Continue requires the current queue revision", code=409)
                            task_queue._check_revision(task_queue.QueueStore(self.board.workflow).load(), queue_revision)
                        if self._legacy_offer_browser() and (action == 'scope_budget' or
                                (execution.get('approval_request_id') and any(
                                    (r.get('execution_offer', {}).get('validation_amendment') or {}).get('additional_budget')
                                    for r in self.board.read_ticket(task_id).get('approval_requests', [])
                                    if r['id'] == execution['approval_request_id']))):
                            raise store.StoreError('Reload Companion to review the amended scope and provider time.', code=409)
                        if 'provider_time_offer' in payload:
                            offer = (execution.get('environment_recovery') or {}).get('provider_time_offer')
                            if action != 'investigate' or not offer or payload['provider_time_offer'] != offer:
                                raise store.StoreError('The provider-time offer changed. Reload the card.', code=409)
                            from harmony import task_budget
                            task_budget.record_authorization(self.board, config, task_id,
                                authorization_ref=f"kanban-time-{offer['total_minutes']}-{offer['stop_sha']}",
                                additional_budget={'max_minutes': offer['total_minutes'] - offer['base_minutes']},
                                execution_sha=offer['execution_sha'],
                                expected_revision=execution['environment_recovery']['expected_revision'],
                                note=f"Operator chose Continue with a {offer['total_minutes']}-minute total provider allowance; retain prior usage.",
                                actor=self.server.actor, now=now)
                            grant = task_budget.activate(self.board, config, task_id, actor=self.server.actor,
                                                         now=now, live=live, probe=self._probe())
                            if grant and grant.get('outcome') == 'busy':
                                raise store.StoreError(grant['message'], code=409)
                            execution = task_queue.serial_recovery_view(self.board, paused, live)
                        if action == 'scope_budget':
                            from harmony import task_validation_amendment
                            revision = self.board.read_ticket(task_id)['board']['revision']
                            proposal_id = execution['proposal_id']
                            saved_scope = task_validation_amendment.request(self.board, config, task_id,
                                request_id=f'scope-budget-{revision}-{proposal_id}', expected_revision=revision,
                                proposal_id=proposal_id, actor=self.server.actor, now=now, live=live)
                        elif action == 'saved_scope':
                            from harmony import task_validation_amendment
                            saved_scope = task_validation_amendment.offer_saved_scope(
                                self.board, config, task_id, actor=self.server.actor, now=now,
                                live=live, expected_queue_revision=queue_revision)
                        elif action == 'investigate':
                            recovery = execution['environment_recovery']
                        elif action == 'activate_approved':
                            held = task_branches.start_problem(self.board, config, task_id, live)
                            approved = task_execution.after_decision(self.board, config, task_id,
                                approval_request_id=execution['approval_request_id'], decision='approve',
                                actor=self.server.actor, now=now, live=live, probe=self._probe(), admit=lambda: held)
                            if approved is None:
                                raise store.StoreError('The approved recovery changed. Reload before continuing.', code=409)
                        else:
                            held = task_branches.start_problem(self.board, config, task_id, live)
                if saved_scope:
                    result = {"recovery": saved_scope, "message": saved_scope["message"]}
                elif approved:
                    outcome = self._continued(approved)
                    result = {"recovery": outcome, "message": outcome['message']}
                elif recovery:
                    outcome = self._dispatch(task_queue.investigate_environment(self.board, config, task_id, recovery,
                        actor=self.server.actor, now=now, live=live, probe=self._probe(), queue_revision=queue_revision))
                    result = {"recovery": outcome, "message": outcome["message"]}
                else:
                    result = task_queue.decide(self.board, payload.get("decision"), payload.get("task_id"),
                        expected_revision=payload.get("expected_revision"), now=now,
                        config=config, live=live, probe=self._probe(), actor=self.server.actor, admit=lambda: held)
                    if (recovery := result.get("recovery")) and recovery.get("dispatch"):
                        result["recovery"] = self._dispatch(recovery)
                    if result.pop("advance", True):
                        advanced = self._advance_queue()
            elif action == "run_again":  # request only: a new execution approval, never a launch by itself
                result = task_queue.run_again(self.board, self.server.execution_config(), payload.get("task_id"),  # type: ignore[attr-defined]
                                              expected_revision=payload.get("expected_revision"),
                                              actor=self.server.actor, now=now, live=self._live(),  # type: ignore[attr-defined]
                                              probe=self._probe())
                if result["queued"]:
                    advanced = self._advance_queue()
            elif action == "checkpoints":
                if type(payload.get("allow")) is not bool:
                    raise store.StoreError("allow must be true or false")
                if payload["allow"]:
                    result = task_queue.authorize_checkpoints(self.board, by=self.server.actor, via="companion", now=now,  # type: ignore[attr-defined]
                                                              expected_revision=payload.get("expected_revision"))
                else:
                    result = task_queue.revoke_checkpoints(self.board, by=self.server.actor, now=now,  # type: ignore[attr-defined]
                                                           expected_revision=payload.get("expected_revision"))
            else:
                task_queue.check_advance(self.board, expected_revision=payload.get("expected_revision"),
                                         config=self.server.execution_config())
                result = {"message": None}
                advanced = self._advance_queue()
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except task_queue.StaleQueue as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        if advanced is not None:
            result["advanced"] = advanced
        self._json(200, {"ok": True, **result, "queue": self._queue_view()})

    def _probe(self):
        """The cheap environment probe readiness uses; task_execution.PROBE unless a test injects one."""
        return getattr(self.server, "readiness_probe", None)

    def _scoped(self, kind: str, task_id: int) -> None:
        """Read-only: the selected task's board card, or its run records plus every live run."""
        try:
            if kind == "board":
                self._json(200, self._board_card_payload(task_id))
                return
            try:
                ticket = self.board.read_ticket(task_id)
                label = {"title": store._dict(ticket.get("board")).get("display_title") or ticket.get("title"),
                         "status": ticket.get("status")}
            except store.StoreError:
                label = None  # run records may name a task with no ticket
            payload = task_observability_payload(self.board.workflow, self.server.runs_dir, label,  # type: ignore[attr-defined]
                                                 str(task_id), sensor=self.server.claude_sensor)
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "generated_at": now_iso(), **payload})

    def _readiness(self, task_id: int) -> None:
        """Read-only: what a paid run of this task still needs. Never starts, writes or grants."""
        try:
            report = task_readiness.readiness(self.board, self.server.execution_config(), task_id,  # type: ignore[attr-defined]
                                              live=self._live(), probe=self._probe(),
                                              adapters=self.server.mcp_adapters())  # type: ignore[attr-defined]
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "readiness": report})

    def _definition(self, task_id: int, action: str) -> None:
        """Propose, save or reject a task definition. Only the definition record changes; nothing is started."""
        allowed = {"propose": ("expected_revision", "rationale") + store.INTAKE_DEFINITION_FIELDS,
                   "save": ("expected_revision", "proposal_id", "note", "approve_clarification", "move_to_todo") + store.INTAKE_DEFINITION_FIELDS,
                   "reject": ("expected_revision", "proposal_id", "note")}[action]
        try:
            payload = self._body()
            store._refuse_fields(payload, allowed, owned=store.INTAKE_DEFINITION_FIELDS)
            definition = {key: payload[key] for key in store.INTAKE_DEFINITION_FIELDS if key in payload}
            common = {"expected_revision": payload.get("expected_revision"), "actor": self.server.actor,  # type: ignore[attr-defined]
                      "now": now_iso(), "via": "companion"}
            if action == "propose":
                # Proposals come from agents (MCP) as well; they are never recorded as the human's.
                common.update(actor="codex-intake", via="api")
                result = task_readiness.propose(self.board, task_id, definition=definition,
                                                rationale=payload.get("rationale"), **common)
            elif action == "save":
                result = task_readiness.save(self.board, task_id, proposal_id=payload.get("proposal_id"),
                                             definition=definition or None, note=payload.get("note"),
                                             approve_clarification=payload.get("approve_clarification", False),
                                             move_to_todo=payload.get("move_to_todo", False),
                                             runs_dir=self.server.execution_runs_dir, config=self.server.execution_config(), **common)
            else:
                result = task_readiness.reject(self.board, task_id, proposal_id=payload.get("proposal_id"),
                                               note=payload.get("note"), **common)
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        result["card"] = self._card_with_execution(task_id)
        self._json(200, {"ok": True, **result})

    def _checkpoint_get(self, task_id: int) -> None:
        """Read-only selected-task continuation context; never initializes a checkpoint."""
        query = urllib.parse.parse_qs(self.path.partition("?")[2], keep_blank_values=True)
        try:
            unknown = sorted(set(query) - {"known_context_version", "force"})
            if unknown or any(len(values) != 1 for values in query.values()):
                raise store.StoreError("checkpoint accepts only one known_context_version and one force")
            force = query.get("force", ["false"])[0]
            if force not in ("true", "false"):
                raise store.StoreError("force must be true or false")
            context = self.board.deliver_checkpoint(
                task_id, known_context_version=query.get("known_context_version", [None])[0], force=force == "true")
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "context": context})

    def _checkpoint_patch(self, task_id: int) -> None:
        try:
            payload = self._body()
            store._refuse_fields(payload, ("expected_revision", "handoff", "reset"))
            if "expected_revision" not in payload or "handoff" not in payload:
                raise store.StoreError("checkpoint update needs expected_revision and handoff")
            result = self.board.update_checkpoint(task_id, payload["handoff"],
                                                  expected_revision=payload["expected_revision"],
                                                  reset=payload.get("reset", False))
        except store.StoreError as exc:
            extra = ({"stale": True, "stored_revision": exc.stored_revision}
                     if getattr(exc, "stored_revision", None) is not None else {})
            self._error(exc.code, exc.message, **extra)
            return
        self._json(200, {"ok": True, **result})

    def do_PATCH(self) -> None:  # noqa: N802
        if not self._guard():
            return
        parts = [part for part in self.path.split("?")[0].strip("/").split("/") if part]
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "checkpoint":
            self._checkpoint_patch(int(parts[2]))
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[2].isdigit() and parts[3] == "project":
            self._project_assignment(int(parts[2]))
            return
        if len(parts) != 3 or parts[:2] != ["api", "tasks"] or not parts[2].isdigit():
            self._error(404, f"no such path {self.path!r}")
            return
        try:
            payload = self._body()
            patch = store.clean_patch(payload)
            if not patch:
                raise store.StoreError("nothing to change")
            card = self.board.update(
                int(parts[2]),
                patch,
                expected_revision=payload.get("expected_revision"),
                actor=self.server.actor,  # type: ignore[attr-defined]
                now=now_iso(),
            )
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "card": card})

    def _project_assignment(self, task_id: int) -> None:
        try:
            payload = self._body()
            if set(payload) != {"project_path", "expected_revision"}:
                raise store.StoreError("Select a project and supply the current task revision")
            path = payload["project_path"]
            if path is not None and (not isinstance(path, str) or path not in self._project_paths()):
                raise store.StoreError("Select one of the projects shown in Companion")
            card = self.board.update(task_id, {"project_assignment": path},
                                     expected_revision=payload["expected_revision"],
                                     actor=self.server.actor, now=now_iso(), action="project_assignment")
        except store.StaleEdit as exc:
            self._error(exc.code, exc.message, stale=True, stored_revision=exc.actual)
            return
        except store.StoreError as exc:
            self._error(exc.code, exc.message)
            return
        self._json(200, {"ok": True, "card": card})






    # -- payloads --------------------------------------------------------

    def _board_payload(self) -> dict:
        runs_dir = self.server.runs_dir  # type: ignore[attr-defined]
        health = {}
        snapshot = run_observability.record_snapshot(runs_dir, health=health) if runs_dir is not None and run_observability else []
        live = run_observability.live_runs(runs_dir, snapshot=snapshot) if runs_dir is not None and run_observability else []
        # Only the recorder proof moves a task to In Progress; the store re-checks it and every hold.
        for run in live:
            if run.get("state") == "running" and (run.get("active") or {}).get("confirmed") is True:
                self.board.sync_activity(run.get("task_id"), run)
        cards = self.board.cards()
        execution_live = live if self.server.execution_runs_dir == runs_dir else self._live()  # type: ignore[attr-defined]
        fingerprint = functools.cache(lambda: task_evidence.FINGERPRINT(Path(self.board.project_root)))
        records_by_task = {}
        for path, record in snapshot:
            owner = record.get("task_id")
            if owner is None and record.get("status") is not None:
                owner = str(record.get("run_id") or "").partition("-")[0]
            records_by_task.setdefault(str(owner), []).append((path, record))
        projects = card_projects(cards, self.board.project_root, runs_dir, None, snapshot=snapshot)
        cards = [self._board_card(card, live, execution_live, fingerprint, snapshot=records_by_task.get(str(card["id"]), ()),
                                  scoped=self.board.for_task(card['id'], projects=projects)) for card in cards]
        for card in cards:
            card["project_path"] = projects[card["id"]]
            read_graph(self.board.workflow, str(card["id"]), health=health)
        return {
            # Polls never launch or settle; they only drop queue state the task's records have overtaken.
            "queue": self._queue_view(execution_live),
            "ok": True,
            "generated_at": now_iso(),
            "read_health": health,
            "sensor_health": _claude_sensor_payload(self.server.claude_sensor, health),
            "stages": list(store.STAGES),
            "workflow_dir": str(self.board.workflow),
            # Add task uses the repo's intake allocator when it is installed,
            # otherwise the canonical store's own locked allocation.
            "intake_available": intake_path(self.server.repo).is_file(),  # type: ignore[attr-defined]
            "create_mode": "intake" if intake_path(self.server.repo).is_file() else "canonical",  # type: ignore[attr-defined]
            "cards": cards,
            "counts": {stage: sum(1 for c in cards if c["board"]["stage"] == stage and not c["board"]["archived"])
                       for stage in store.STAGES},
            "archived": sum(1 for c in cards if c["board"]["archived"]),
            "note": (
                "A stage is a visibility label only. It is not execution authorization and "
                "does not record a routing event. A task reaches Done only through gated "
                "completion; Cancel stops further phases but never force-stops a running one."
            ),
        }

    def _board_card(self, card: dict, live: list, execution_live: list, fingerprint=None, *, read_only=False,
                    record_reader=None, scoped=None, snapshot=None, prepare_final_review=False) -> dict:
        """One board card with its execution, metrics and outcome, as the board shows it."""
        runs_dir = self.server.runs_dir  # type: ignore[attr-defined]
        execution_runs = self.server.execution_runs_dir  # type: ignore[attr-defined]
        # The ledger and the recorder's proof, independent of the card's stage; a workflow whose worker is
        # gone is settled from evidence only, and nothing is launched.
        if not read_only and self._reconcile(card["id"], execution_live, scoped=scoped):
            refreshed = self.board.card(card["id"])
            refreshed["followed_up_by"] = card["followed_up_by"]
            card = refreshed
        if not read_only and (card.get("cancellation") or {}).get("pending"):
            card = self._settle_cancellation(card)
        try:
            ledger = task_execution.Ledger(self.board.workflow, card["id"]).load()
        except task_execution.ExecutionError:
            ledger = {"unreadable": True}
        scoped = scoped or self.board
        execution = task_execution.execution_view(self.board.workflow, execution_runs, card["id"], live=execution_live,
                                                  board=scoped, ledger=ledger if not ledger.get('unreadable') else None)
        if execution and execution.get("recorder_activity"):
            activity = {run["run_id"]: run.get("activity") or {} for run in execution_live
                        if str(run.get("task_id")) == str(card["id"])}
            for run in execution["recorder_activity"]:
                sample = activity.get(run["run_id"])
                if sample:
                    run["telemetry_state"] = observability_freshness.activity_summary(sample)
        from harmony import task_continuation
        terms = task_continuation.launched_terms(scoped.read_ticket(card["id"]), ledger.get("active"))
        returned = (terms or {}).get("kind") == task_continuation.RETURN_FOR_CORRECTIONS
        if not read_only or returned or prepare_final_review:
            card = self._reconcile_final_review(card, execution)
        if returned:
            card["correction_result"] = True
        # Read-only terms for the final-review editor. No offer or consent is
        # recorded until Send; the request checks this settings digest under lock.
        if (card.get("final_review") or {}).get("state") in ("pending", "changes_requested", "ready"):
            try:
                ticket = scoped.read_ticket(card["id"])
                graph, _ = scoped.graph(card["id"])
                task_continuation._eligible_return(scoped, card["id"], ticket, ledger, graph)
                base = {k: v for k, v in ticket.items() if k not in ("execution_continuation", "execution_adoption")}
                _, config = task_projects.context(self.board, self.server.execution_config(), card["id"])
                settings, problems = task_execution.effective_settings(config, base)
                if not problems:
                    card["correction"] = {"settings_sha": task_execution.settings_digest(settings),
                        "offer": task_execution.execution_offer(base, settings,
                            task_execution.execution_digest(base, settings), scoped.project_root)}
            except store.StoreError:
                pass  # manual/legacy workflows keep their existing feedback controls
        summary = card_run_summary(card, runs_dir, record_reader, snapshot=snapshot)
        card["observability"] = completed_card_metrics(card, runs_dir, live, summary=summary)
        card["elapsed"] = card_elapsed(card, ledger, summary, live)
        card["app_url"] = completed_app_url(scoped, card, ledger)
        card["execution"] = execution
        card = task_execution.project_execution_card(scoped, card, execution)
        return self._with_outcome(card, execution_live, fingerprint)

    def _board_card_payload(self, task_id: int) -> dict:
        """The selected task's card for Inspect, without reading every other card (`/api/board/<id>`)."""
        runs_dir = self.server.runs_dir  # type: ignore[attr-defined]
        live = run_observability.live_runs(runs_dir) if runs_dir is not None and run_observability else []
        execution_live = live if self.server.execution_runs_dir == runs_dir else self._live()  # type: ignore[attr-defined]
        card = self.board.single_card(task_id, read_only=True)
        known_paths = set()
        if any(not ref.startswith("/") for ref in project_references(card.get("details"))):
            # A legacy short name needs the same path catalogue as the board filter.
            for other_id in self.board.ticket_ids():
                with contextlib.suppress(store.StoreError):
                    scope = self.board.read_ticket(other_id).get("scope")
                    if isinstance(scope, dict):
                        known_paths.update(os.path.normpath(ref.rstrip(".,)"))
                                           for ref in project_references(scope.get("summary")) if ref.startswith("/"))
        @functools.cache
        def record_reader(path):
            return json.loads(path.read_text(encoding="utf-8"))
        project_path = card_projects([card], self.board.project_root, runs_dir, record_reader,
                                     known_paths=known_paths)[task_id]
        scoped = self.board.for_task(task_id, projects={task_id: project_path})
        card = self._board_card(card, live, execution_live, read_only=True, record_reader=record_reader, scoped=scoped,
                                prepare_final_review=self.operator and self.command == 'GET')
        card["project_path"] = project_path
        options = self._project_paths(record_reader) if project_path is None or card["board"].get("project_assignment") else []
        return {"ok": True, "generated_at": now_iso(), "card": {**card, "project_options": options}}

    def _project_paths(self, record_reader=None) -> list[str]:
        cards = []
        for task_id in self.board.ticket_ids():
            with contextlib.suppress(store.StoreError):
                ticket = self.board.read_ticket(task_id)
                scope, lifecycle, board = (ticket.get(key) for key in ("scope", "lifecycle", "board"))
                cards.append({"id": task_id, "details": scope.get("summary") if isinstance(scope, dict) else None,
                              "origin_project": lifecycle.get("origin_project") if isinstance(lifecycle, dict) else None,
                              "board": board if isinstance(board, dict) else {}})
        if record_reader is None:
            def record_reader(path):
                return json.loads(path.read_text(encoding="utf-8"))
        projects = card_projects(cards, self.board.project_root, self.server.runs_dir, record_reader)
        return sorted({str(self.board.project_root.resolve()), *(path for path in projects.values() if path)})

    def _create(self, fields: dict) -> dict:
        repo = self.server.repo  # type: ignore[attr-defined]
        if not intake_path(repo).is_file():
            card = self.board.create(fields, actor=self.server.actor, now=now_iso())  # type: ignore[attr-defined]
            return {
                "ok": True,
                "card": card,
                "allocated_id": card["id"],
                "created_by": "canonical",
                "note": (
                    "Created in the canonical ticket store under the next unused id: BACKLOG, not authorized, "
                    + ("acceptance criteria copied from the details' labelled list, unreviewed"
                       if card["definition"]["acceptance_criteria"] else "no acceptance criteria")
                    + " and no review recorded. Nothing was started."
                ),
            }
        title = fields["title"]
        request_text = title
        extra = "\n\n".join(text for text in (fields["details"], fields["notes"]) if text)
        if extra:
            request_text = f"{title}\n\n{extra}"
        result = allocate_task(repo, self.board.workflow, request_text, self.server.session)  # type: ignore[attr-defined]
        task_id = result["task"]["id"]
        board_patch = store.clean_patch(
            {
                "stage": "Next",
                # The card shows exactly what the human typed. The ticket title
                # intake derives from the raw request (prefixed UNASSESSED, and
                # padded with the request body) stays the durable record and is
                # still reported as ticket_title.
                "display_title": title,
                "owner": fields["owner"] or store.UNKNOWN,
                "next_action": fields["next_action"] or store.UNKNOWN,
                # The gate the user typed is kept as their own business gate. The
                # mandatory intake warning is a separate system field, so neither
                # one can quietly replace the other.
                "gate": fields["gate"] or store.UNKNOWN,
                "verification": store.UNKNOWN,
                "notes": fields["notes"],
                "priority": 500,
            }
        )
        card = self.board.update(
            task_id,
            board_patch,
            expected_revision=0,
            actor=self.server.actor,  # type: ignore[attr-defined]
            now=now_iso(),
            system={"intake_notice": store.INTAKE_NOTICE},
        )
        # The allocator's identity stands; only a missing checkpoint is added, never a second card.
        self.board.ensure_checkpoint(task_id)
        return {
            "ok": True,
            "card": card,
            "allocated_id": task_id,
            "created_by": "intake",
            "intake_status": result["task"]["status"],
            "intake_reason": result.get("reason"),
            "raw_request_saved_to": result["task"].get("request"),
            "note": (
                "Identity came from the existing durable allocator. The raw request text is "
                "kept verbatim and the Task is BLOCKED until a real assessment exists."
            ),
        }

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


class BoardServer(ThreadingHTTPServer):
    """Threaded on purpose.

    The page keeps its HTTP/1.1 connection alive between requests. On a
    single-threaded server one idle keep-alive connection blocks the accept loop,
    so the next asset or API request stalls until the browser gives up. A thread
    per connection is the standard-library fix; board writes are still serialised
    by the store's file lock and its revision check.
    """

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, repo: Path, workflow: Path, session: str, actor: str,
                 runs_dir: Path | None = None, quota=None,
                 execution_config: dict | None = None, execution_dispatch=None, execution_deliver=None):
        if address[0] not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Companion binds loopback only")
        super().__init__(address, Handler)
        self.operator_token = secrets.token_urlsafe(32)
        self.agent_token = secrets.token_urlsafe(32)
        self.claude_sensor = claude_sensor.Collector()
        self._uses_default_quota = quota is None
        self.quota = quota if quota is not None else default_quota(workflow, sensor=self.claude_sensor)
        self.repo = repo
        self.runs_dir = runs_dir
        self.execution_runs_dir = runs_dir or Path(repo) / ".direct-runs"  # where Start's recorder runs live
        self._execution_config = execution_config
        # The product dispatcher starts one detached bounded worker; tests inject a simulated one.
        self.execution_dispatch = execution_dispatch or (
            lambda board, task_id, workflow_id: task_execution.spawn_worker(
                board, task_id, workflow_id, runs_dir=self.execution_runs_dir))
        # A due local delivery a human's request held behind runs detached, only beside the product dispatcher:
        # a simulated dispatcher (set here or later) never starts a real process.
        self._product_dispatch = self.execution_dispatch if execution_dispatch is None else None
        self.execution_deliver = execution_deliver
        self.board = store.Board(workflow, repo, runs_dir=self.execution_runs_dir)
        project_settings.initialize(self.board, (path for path in task_projects.assignments(self.board).values() if path))
        project_settings.migrate_global_controls(self.board)
        if execution_dispatch is None:  # now, while the checkout still holds the code this server loaded
            with contextlib.suppress(OSError):  # a failed dispatch records it
                task_execution.runtime_package(self.board)
            with contextlib.suppress(store.StoreError, OSError):  # every later advance holds it too
                task_queue.hold_stale_runtimes(self.board, self.execution_config(), now_iso())
        self.session = session
        self.actor = actor
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self._mcp_lock = threading.Lock()
        self._mcp_sessions = {}
        self._mcp_adapters = {}  # session -> {version, schema} as its heartbeat reports them
        self._mcp_seen = False

    def execution_config(self) -> dict:
        """Kickoff configuration: as given, else the repo's harmony.json read at each Start."""
        if self._execution_config is not None:
            return self._execution_config
        return task_execution.load_config(Path(self.repo))

    @property
    def setup_path(self) -> Path:
        return self.board.workflow / "onboarding.json"

    def setup_state(self, *, check_auth=False) -> dict:
        report = onboarding.readiness_report(check_auth=check_auth)
        preferences = None
        with contextlib.suppress(task_queue.QueueError):
            queue = task_queue.QueueStore(self.board.workflow).load()
            preferences = {"revision": queue["revision"], "disabled": queue.get("disabled_providers", [])}
        return {**report, **onboarding.workflow_status(self.repo, self.board.workflow, report["ready"]),
                "provider_preferences": preferences, "claude_tracking_installed": claude_tracking.is_installed(self.repo)}

    def save_setup_state(self, dismissed: bool) -> None:
        onboarding.save_state(self.board.workflow, {"dismissed": dismissed})

    def tour_state(self) -> dict:
        tour = onboarding.read_state(self.board.workflow).get("tour")
        if not isinstance(tour, dict) or tour.get("status") not in ("started", "completed", "skipped"):
            return {"status": "not_started", "first_launch": not self.setup_path.exists()}
        return {"status": tour["status"]}

    def save_tour_state(self, status: str) -> None:
        # A replay skip must not erase an earlier completion. Setup proof is untouched.
        if self.tour_state()["status"] == "completed":
            return
        onboarding.save_state(self.board.workflow, {"tour": {"version": 1, "status": status, "updated_at": now_iso()}})

    def mcp_heartbeat(self, session: str, connected: bool, adapter: dict | None = None) -> None:
        with self._mcp_lock:
            now = time.monotonic()
            self._mcp_sessions = {key: seen for key, seen in self._mcp_sessions.items() if now - seen < 15}
            self._mcp_adapters = {key: value for key, value in self._mcp_adapters.items() if key in self._mcp_sessions}
            self._mcp_seen = True
            if connected:
                if session not in self._mcp_sessions and len(self._mcp_sessions) >= 512:
                    raise store.StoreError("too many MCP sessions", code=429)
                self._mcp_sessions[session] = now
                if adapter is not None:
                    self._mcp_adapters[session] = {"version": adapter["version"], "schema": adapter["schema"]}
            else:
                self._mcp_sessions.pop(session, None)
                self._mcp_adapters.pop(session, None)

    def mcp_status(self) -> dict:
        installed = installed_cli_version(int(time.monotonic() // 60))
        with self._mcp_lock:
            checked = time.monotonic()
            current = [key for key, seen in self._mcp_sessions.items() if checked - seen < 15]
            count = len(current)
            state = "connected" if count else "disconnected" if self._mcp_seen else "unverified"
            adapters = sorted({self._mcp_adapters[key]["version"] for key in current if key in self._mcp_adapters})
            now = time.time()
            last = now - (checked - max(self._mcp_sessions.values())) if self._mcp_sessions else None
            heartbeat = observability_freshness.reading(count if last is not None else None, "MCP heartbeat", last, 15,
                                                       now=now, expires_at=last + 15 if last is not None else None)
            return {"state": state, "clients": count, "build_version": __version__, "installed_version": installed,
                    "adapter_versions": adapters, "version_mismatch": installed is not None and installed != __version__,
                    "heartbeat": heartbeat}

    def mcp_adapters(self) -> dict:
        """Which intake schema the connected adapters offer, against this Companion's own. Reads only."""
        expected = local_mcp.adapter_identity()
        with self._mcp_lock:
            live = [self._mcp_adapters.get(session) for session, seen in self._mcp_sessions.items()
                    if time.monotonic() - seen < 15]
        known = [adapter for adapter in live if adapter is not None]
        return {"expected": expected, "clients": len(live), "unidentified": len(live) - len(known),
                "current": sum(adapter["schema"] == expected["schema"] for adapter in known),
                "mismatched": [adapter for adapter in known if adapter["schema"] != expected["schema"]]}

    def prepare_observability(self) -> None:
        """Apply the bundled usage upgrade before the first Companion response."""
        if self.runs_dir is not None and run_observability is not None:
            run_observability.refresh_retained_claude_usage(self.runs_dir)
        setup = claude_sensor.install(automatic=True)
        self.claude_sensor.startup_setup = setup
        if self._uses_default_quota and setup["state"] != "installed":
            if self.quota is not None:
                self.quota.close()
            self.quota = default_quota(self.board.workflow, claude_fallback=True)

    def start_quota(self) -> None:
        """Start background quota collection (the default source's Codex worker)."""
        start = getattr(self.quota, "start", None)
        if start is not None:
            start()

    def recover_on_startup(self) -> None:
        """An explicit startup event, outside GET/poll. The existing detached coordinator owns recovery."""
        if self.execution_dispatch is not self._product_dispatch:
            return
        preferences = project_settings.load(self.board).get("projects", {})
        if not any(row.get("mode") == "managed" and not row.get("paused") for row in preferences.values()):
            return
        q = task_queue.QueueStore(self.board.workflow).load()
        if q.get("operator_pause"):
            return
        if q.get("entries") or q.get("current") or any((self.board.workflow / "executions").glob("*.json")):
            task_execution.spawn_delivery(self.board, runs_dir=self.execution_runs_dir)

    def server_close(self) -> None:
        super().server_close()
        # TCPServer calls this during failed construction, before quota exists.
        close = getattr(getattr(self, "quota", None), "close", None)
        if close is not None:
            close()  # stops the worker and any app-server read in progress


def default_quota(workflow: Path, *, sensor=None, claude_fallback=False):
    """Keep rc4's Claude collector when the sensor is unavailable."""
    if quota_telemetry is None:
        return None
    env = os.environ.get(quota_telemetry.CLAUDE_QUOTA_ENV)
    claude = Path(env) if env else workflow / "telemetry" / "claude-quota.json"
    codex = None if os.environ.get(quota_telemetry.CODEX_QUOTA_ENV) == "0" else quota_telemetry.CodexQuota()
    worker = quota_telemetry.QuotaWorker(codex) if codex is not None else None
    cli = None
    if os.environ.get(quota_telemetry.CLAUDE_CLI_ENV, "1" if claude_fallback else "0") != "0":
        root, state_dir = quota_telemetry.install_state()
        cli = quota_telemetry.ClaudeCliQuota(state_dir, cwd=workflow.parent, root=root)
    cli_worker = quota_telemetry.QuotaWorker(cli, interval=quota_telemetry.CLAUDE_TICK) if cli is not None else None
    return quota_telemetry.QuotaSource(claude, codex, worker=worker, claude_cli=cli, claude_worker=cli_worker,
                                       claude_sensor=sensor)


def build_server(repo: Path, workflow: Path, *, host: str = HOST, port: int = PORT, session: str, actor: str,
                 runs_dir: Path | None = None, quota=None,
                 execution_config: dict | None = None, execution_dispatch=None, execution_deliver=None):
    return BoardServer((host, port), repo, workflow, session, actor, runs_dir, quota,
                       execution_config, execution_dispatch, execution_deliver)


def main(argv: list[str] | None = None) -> int:
    repo_default = HERE.parent
    parser = argparse.ArgumentParser(prog="task-board/server.py", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=repo_default)
    parser.add_argument("--workflow-dir", type=Path, default=None, help="defaults to <repo>/.workflow")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--host", default=HOST, help="loopback only; refuses any other address")
    parser.add_argument("--session", default="task-board-ui", help="session identity recorded by intake")
    parser.add_argument(
        "--runs-dir", type=Path, default=None,
        help="direct-workflow run records; defaults to $DIRECT_RUN_RECORDS_DIR, else <repo>/.direct-runs",
    )
    args = parser.parse_args(argv)

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("the board binds loopback only; --host must be 127.0.0.1, localhost or ::1")

    repo = args.repo.resolve()
    workflow = (args.workflow_dir or repo / ".workflow").resolve()
    board = store.Board(workflow)
    env_runs = os.environ.get("DIRECT_RUN_RECORDS_DIR")
    runs_dir = (args.runs_dir or (Path(env_runs) if env_runs else repo / ".direct-runs")).resolve()

    httpd = build_server(repo, workflow, host=args.host, port=args.port, session=args.session, actor="ui",
                         runs_dir=runs_dir)
    httpd.prepare_observability()
    httpd.start_quota()
    httpd.recover_on_startup()
    try:
        task_queue.reconcile(board, task_execution.live_runs(runs_dir))  # what completed while the board was down
    except store.StoreError as exc:
        print(f"  execution queue not reconciled: {exc.message}", flush=True)
    print(f"Task board on {httpd.url}  (Ctrl-C to stop)", flush=True)
    print(f"  tickets: {board.tickets}", flush=True)
    print(f"  run records: {runs_dir}"
          + ("" if run_observability else " (run_observability.py not found; no card metrics)"), flush=True)
    from harmony.codex_bridge import advertise, operator_page
    try:
        with advertise(httpd, {"root": repo, "workflow_dir": workflow, "config": None}) as record:
            print(f"Open this local file in your browser: {operator_page(record)}", flush=True)
            httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

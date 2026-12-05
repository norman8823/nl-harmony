#!/usr/bin/env python3
"""Board metadata and the manual task lifecycle over `.workflow/tickets/<id>.json`.

There is no second task list. A ticket file is the single durable record; this
module reads it leniently and, under one lock and one revision counter, writes
back only:

  * `board` -- visibility metadata (stage, owner, notes, links, the
    `archived` flag a human sets on a DONE task and only Restore or an explicit Reopen clears, ...);
  * three canonical lifecycle fields: `title` (the first title is kept as
    `lifecycle.original_title`), `scope.summary` (the task's details) and
    `status` (DONE only through gated completion, CANCELLED only through the
    cancellation service in `task_cancellation`, leaving either only by reopening);
  * `lifecycle` (origin, closure record, completion-cycle markers) and an
    appended `history` audit list;
  * `approval_requests`, `relations` and -- only through a human decision on a
    matching, revision-bound approval request -- the decided approval's
    `approvals` entry, its one `authorization` flag, the blocker that request
    named and the graph's release gate (see the approval bridge below);
    and the execution evidence an agent records on an approved commit, merge
    or publish request after performing and verifying that action.

Every other key -- authorization, blocker, acceptance criteria, routing,
approvals, evidence, unknown future fields -- is otherwise carried through
untouched and is refused if a client names it. Historical records that predate the current
schema stay readable and are written back with their contents preserved.

Board stage is a *visibility label*. It is not execution authorization, it is
not a routing event, and moving a card is never a review or an approval. A
DONE task always shows in Done and only a DONE task does.

There is no manual Mark Done: a raw edit to DONE or CANCELLED, the retired
`/done` route and a task_close approval are refused. Historical manual closures
stay readable and unchanged. Codex completion (`complete_work`) passes the
declared gates under the lock. Only a positively completed task graph -- every node
finished, a passed review, a completed release with release approval where
release is required, explicit execution authorization, no blocker and every
declared approval positively approved -- closes a task automatically, once per
graph completion cycle. Nothing here starts, merges or publishes anything.

Archive is visibility only: the ticket keeps its path, id, history, evidence,
approvals and graph, nothing is archived automatically and nothing is deleted
or renumbered. It never freezes Reopen, Edit or activity sync, and it stays set
across status changes until a human Restores the card; an Archive/Restore
alone does not make a pending approval binding stale. A confirmed running recorder for a task moves an open,
authorized, unheld task to In Progress (`sync_activity`); it never touches a
DONE task.

Standard library only.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

# The graph rules are not reimplemented here: completion is judged on a graph
# the shared task_graph module validates.
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "direct-workflow"))
    import task_graph  # noqa: E402
except ImportError:  # pragma: no cover - without it nothing closes automatically
    task_graph = None

BOARD_VERSION = 1

STAGES = ("Next", "In Progress", "Blocked", "Done")

# Lifecycle status -> a read-only lane guess, used only when a ticket carries no
# board metadata at all. A guess is always reported as unverified.
STAGE_FROM_STATUS = {
    "BACKLOG": "Next",
    "READY": "Next",
    "INVESTIGATING": "In Progress",
    "IMPLEMENTING": "In Progress",
    "REVIEW": "In Progress",
    "BLOCKED": "Blocked",
    "DONE": "Done",
}

UNKNOWN = "unknown"

# Only these keys may ever be written, and only inside `board`. Everything else
# in a ticket -- id, status, routing, authorization, grants, acceptance -- is
# out of reach of this module and of the HTTP API on top of it.
EDITABLE_FIELDS = (
    "stage",
    "display_title",
    "next_action",
    "owner",
    "gate",
    "verification",
    "notes",
    "links",
    "linked_defects",
    "priority",
)

VERIFICATIONS = ("verified", "unknown")

# Written only by the creation path, never accepted from a client payload, so the
# warning that an unassessed card is not execution authorization cannot be edited
# away. It is displayed next to -- not instead of -- the editable business gate.
SYSTEM_FIELDS = ("intake_notice",)

INTAKE_NOTICE = (
    "Unassessed at intake and therefore BLOCKED: no assessment, acceptance criteria "
    "or authorization exist. Next means planning visibility only and implies no "
    "permission to begin work."
)

LINK_KINDS = ("pr", "issue", "evidence", "path", "doc")

# A link is either an http(s) URL or a repository-relative path shown as
# copyable text. Nothing else is accepted, so no executable scheme can reach
# an anchor element.
_HTTP = re.compile(r"^https?://[^\s<>\"']+$")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/#:\- ]*$")

CANONICAL_TICKET = re.compile(r"^(\d+)\.json$")
# Any file named for a task id: canonical tickets, archives (`12.closeout.json`),
# graphs and checkpoints. An id seen anywhere is never allocated again.
TASK_ID_PREFIX = re.compile(r"^(\d+)(?:\.|$)")

STATUSES = ("BACKLOG", "READY", "INVESTIGATING", "IMPLEMENTING", "REVIEW", "BLOCKED", "DONE")
REOPEN_STATUSES = ("BACKLOG", "READY")
# Terminal and written only by the cancellation service, never by an edit. A
# cancelled task is archived, never DONE and never a completion.
CANCELLED = "CANCELLED"
MANUAL_DONE_RETIRED = (
    "Mark Done is retired: a task reaches DONE only through gated agent or workflow completion "
    "(POST /api/tasks/<id>/complete, the task graph). Use Cancel for work that will not be done.")
FORCE_STOP_UNSUPPORTED = (
    "Force-stop is not supported: Harmony never kills or signals a running phase. Cancellation stops "
    "further phases, dispatch and approvals; a phase already launched runs to its own end.")

# The canonical fields the board may change, each under its own rule. `details`
# is the ticket's `scope.summary`; board `notes` stay board-only.
LIFECYCLE_FIELDS = ("title", "details", "status")

# Named so the refusal says why: gates, grants, routing, evidence and the audit
# record itself are never written from a client payload.
PROTECTED_FIELDS = (
    "id", "authorization", "blocker", "acceptance_criteria", "routing", "review", "reviews",
    "release", "release_granted", "approvals", "required_approvals", "gates", "grants",
    "evidence_refs", "source_refs", "history", "lifecycle", "scope", "board", "schema_version",
    "updated_at", "created_at", "graph", "checkpoint", "intake_notice", "revision", "derived",
    "updated_by", "board_version", "approval_requests", "relations", "commit_granted", "merge_granted",
    "publish_granted", "execution_settings", "definition_provenance", "definition_proposals",
)

NEW_TASK_FIELDS = ("title", "details", "owner", "next_action", "gate", "notes")
# Agent intake may also state the definition explicitly. From the details only an explicitly labelled criteria list
# is ever taken, verbatim (labeled_criteria); nothing is inferred from other prose.
INTAKE_DEFINITION_FIELDS = ("scope", "acceptance_criteria")
SCOPE_KEYS = ("summary", "in_scope", "out_of_scope")
DEFINITION_ITEMS_LIMIT = 30
PREPARATION_REMEDY = ("propose them for review with `nlh task prepare propose` or the MCP propose_task_definition "
                      "tool, then save the reviewed definition in Inspect (Prepare) or with `nlh task prepare save`; "
                      "saving grants no execution")

MANUAL_CLOSURE = (
    "Manual closure: administrative only. No review, approval, authorization or release is "
    "recorded; any blocking release gate and the graph's release stay as they are."
)
AUTOMATIC_CLOSURE = (
    "Closed automatically: the task graph completed with a passed review and every declared "
    "gate positively approved."
)
RECORDED_CLOSURE = "DONE as recorded on the ticket; the board holds no closure record for it."
MANUAL_AUTHORIZATION = "Manual board task: nothing has authorized execution."

SYNC_ACTOR = "graph-sync"
_POSITIVE = ("approved", "granted", "pass", "passed")


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class StoreError(Exception):
    """A request that cannot be honoured. `code` is the HTTP status to use."""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code


class StaleEdit(StoreError):
    """Someone else wrote this card since the editor loaded it."""

    def __init__(self, task_id: int, expected: int, actual: int):
        super().__init__(
            f"Task #{task_id} changed since you loaded it "
            f"(you have revision {expected}, stored revision is {actual}). "
            "Reload the card and re-apply your edit.",
            code=409,
        )
        self.expected = expected
        self.actual = actual


# --------------------------------------------------------------------------
# locking and atomic replacement
# --------------------------------------------------------------------------


class _Lock:
    """Advisory lock over the whole ticket directory for board writes.

    Board writes are rare and human-paced, so one coarse lock is simpler and
    safer than per-file locks and cannot deadlock against itself.
    """

    def __init__(self, path: Path):
        self.path = path
        self._handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a+")
        fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None
        return False


def _replace_atomically(path: Path, document: dict) -> None:
    """Write a whole ticket, then swap it in. A crash leaves the old file."""
    text = json.dumps(document, indent=2) + "\n"
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(handle.name)
        raise
    _fsync_directory(path.parent)


def _create_exclusively(path: Path, document: dict) -> None:
    """Write a whole new ticket under `path`, failing if that name exists.

    The complete document is written to a temporary file first and then hard
    linked into place, which fails with FileExistsError instead of replacing an
    existing ticket: a crash never leaves a half-written or overwritten record.
    """
    text = json.dumps(document, indent=2) + "\n"
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(handle.name, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(handle.name)
    _fsync_directory(path.parent)


def _fsync_directory(directory_path: Path) -> None:
    directory = os.open(str(directory_path), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


# --------------------------------------------------------------------------
# validation of the only thing we accept from a client
# --------------------------------------------------------------------------


def _clean_text(value: object, label: str, limit: int = 2000) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise StoreError(f"{label} must be text")
    # Control characters are stripped rather than rejected: they carry no
    # meaning on a card and would only ever confuse a terminal or a log.
    text = "".join(ch for ch in value if ch >= " " or ch == "\n").strip()
    if len(text) > limit:
        raise StoreError(f"{label} is too long (limit {limit} characters)")
    return text


def _clean_link(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise StoreError("each link must be an object")
    target = _clean_text(raw.get("target"), "link target", limit=500)
    if not target:
        raise StoreError("a link needs a target")
    label = _clean_text(raw.get("label"), "link label", limit=200) or target
    kind = raw.get("kind") or "evidence"
    if kind not in LINK_KINDS:
        raise StoreError(f"link kind must be one of {', '.join(LINK_KINDS)}")
    if _HTTP.match(target):
        return {"label": label, "target": target, "kind": kind, "external": True}
    if _SAFE_PATH.match(target) and ":" not in target.split("/")[0]:
        # A repository-relative path. It is shown as copyable text; this server
        # never reads or serves it, so no path can leak a file's contents.
        return {"label": label, "target": target, "kind": kind, "external": False}
    raise StoreError(
        "a link must be an http(s) URL or a plain repository-relative path; "
        "other schemes are refused"
    )


def _clean_defect(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise StoreError("each linked defect must be an object")
    number = raw.get("id")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise StoreError("a linked defect needs a positive integer id")
    return {
        "type": "github_issue",
        "id": number,
        "state": _clean_text(raw.get("state"), "defect state", limit=40) or UNKNOWN,
        "title": _clean_text(raw.get("title"), "defect title", limit=300) or UNKNOWN,
        "url": _clean_link({"target": raw["url"], "kind": "issue"})["target"] if raw.get("url") else None,
        "note": _clean_text(raw.get("note"), "defect note", limit=500) or None,
    }


def _refuse_fields(raw: dict, allowed: tuple[str, ...], owned: tuple[str, ...] = ()) -> None:
    """Refuse protected and unknown fields. `owned` names the protected fields this one route owns (the
    definition at intake and preparation); every other route still refuses them."""
    keys = set(raw) - {"expected_revision"}
    protected = sorted(keys & (set(PROTECTED_FIELDS) - set(owned)))
    if protected:
        raise StoreError(
            "protected fields are never changed from the board (gates, grants, routing, evidence "
            "and the audit record have their own owners): " + ", ".join(protected),
            code=403,
        )
    unknown = sorted(keys - set(allowed))
    if unknown:
        raise StoreError("these fields are not editable from the board: " + ", ".join(unknown))


def _clean_title(value: object) -> str:
    title = _clean_text(value, "title", limit=500)
    if len(title) < 3:
        raise StoreError("a title needs at least 3 characters")
    return title


def clean_new_task(raw: object) -> dict:
    """The fields a new manual task may start with. Nothing that grants or gates."""
    if not isinstance(raw, dict):
        raise StoreError("expected a JSON object")
    _refuse_fields(raw, NEW_TASK_FIELDS)
    fields = {"title": _clean_title(raw.get("title"))}
    for field, limit in (("details", 4000), ("owner", 200), ("next_action", 2000), ("gate", 2000), ("notes", 4000)):
        fields[field] = _clean_text(raw.get(field), field, limit=limit)
    return fields


def _clean_items(value: object, label: str, *, minimum: int) -> list[str]:
    if not isinstance(value, list):
        raise StoreError(f"{label} must be a list of text items")
    if not minimum <= len(value) <= DEFINITION_ITEMS_LIMIT:
        raise StoreError(f"{label} needs {minimum}..{DEFINITION_ITEMS_LIMIT} items")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise StoreError(f"each {label} item must be text")
        text = _clean_text(item, f"{label} item", limit=1000)
        if len(text) < 3:
            raise StoreError(f"each {label} item needs at least 3 characters")
        if text in items:
            raise StoreError(f"{label} repeats {text!r}")
        items.append(text)
    return items


def clean_definition(raw: object, *, require_any: bool = False) -> dict:
    """The one validation of an explicit task definition, for intake, proposals and saves alike.

    Accepts `scope` ({summary, in_scope?, out_of_scope?}) or `details` (the
    summary alone) and `acceptance_criteria` (1..30 distinct items). Returns
    only what was given: {"scope": ...} and/or {"acceptance_criteria": [...]}.
    Nothing is derived from the details or invented.
    """
    if not isinstance(raw, dict):
        raise StoreError("expected a JSON object")
    out: dict = {}
    scope = raw.get("scope")
    details = raw.get("details")
    if scope is not None:
        if not isinstance(scope, dict) or set(scope) - set(SCOPE_KEYS):
            raise StoreError("scope must be an object with summary and optional in_scope and out_of_scope lists")
        summary = _clean_text(scope.get("summary"), "scope summary", limit=4000)
        if not summary:
            raise StoreError("scope.summary is required")
        out["scope"] = {"summary": summary}
        for key in ("in_scope", "out_of_scope"):
            if scope.get(key) is not None:
                items = _clean_items(scope[key], key.replace("_", " "), minimum=0)
                if items:
                    out["scope"][key] = items
        if details not in (None, "") and _clean_text(details, "details", limit=4000) != summary:
            raise StoreError("details and scope.summary differ; give the summary once")
    elif details is not None:
        summary = _clean_text(details, "details", limit=4000)
        if summary:
            out["scope"] = {"summary": summary}
    if raw.get("acceptance_criteria") is not None:
        out["acceptance_criteria"] = _clean_items(raw["acceptance_criteria"], "acceptance criteria", minimum=1)
    if require_any and not out:
        raise StoreError("give acceptance_criteria and/or a scope (summary) to record")
    return out


# Only an explicitly labelled section counts: a line that is just "Acceptance criteria" (optionally a Markdown
# heading or bold, optionally ending in a colon), followed by numbered or bulleted items.
_CRITERIA_LABEL = re.compile(r"^\s*(?:#{1,6}\s+)?(?:\*\*|__)?acceptance criteria\s*:?\s*(?:\*\*|__)?\s*:?\s*$", re.I)
_ITEM = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+(\S.*?)\s*$")


def labeled_criteria(text: object) -> tuple[list[str] | None, str]:
    """The items of the brief's one labelled Acceptance criteria list, verbatim, else (None, why).

    No heuristic over other prose and no model: an unlabelled, ambiguous (several labels), empty or oversized
    list yields nothing. Wrapped (indented) item lines are joined to their item.
    """
    if not isinstance(text, str) or not text.strip():
        return None, "the task has no brief to read criteria from"
    lines = text.splitlines()
    labels = [i for i, line in enumerate(lines) if _CRITERIA_LABEL.match(line)]
    if not labels:
        return None, "the brief has no labelled 'Acceptance criteria' list"
    if len(labels) > 1:
        return None, "the brief has more than one 'Acceptance criteria' label, so none is chosen"
    items: list[str] = []
    gap = False
    for line in lines[labels[0] + 1:]:
        if not line.strip():
            gap = True
            continue
        match = _ITEM.match(line)
        if match:
            items.append(match.group(1))
            gap = False
        elif items and not gap and line[:1].isspace():
            items[-1] += " " + line.strip()
        else:
            break
    if not items:
        return None, "the 'Acceptance criteria' label is not followed by a numbered or bulleted list"
    if len(items) > DEFINITION_ITEMS_LIMIT:
        return None, f"the labelled list has more than {DEFINITION_ITEMS_LIMIT} items"
    try:
        return clean_definition({"acceptance_criteria": items})["acceptance_criteria"], ""
    except StoreError as exc:
        return None, f"the labelled list is not a valid set of criteria ({exc.message})"


def clean_intake(raw: object) -> dict:
    """New agent intake: the board's new-task fields plus an explicit definition, validated together."""
    if not isinstance(raw, dict):
        raise StoreError("expected a JSON object")
    rest = {k: v for k, v in raw.items() if k not in INTAKE_DEFINITION_FIELDS}
    fields = clean_new_task(rest)
    definition = clean_definition({k: raw.get(k) for k in ("scope", "details", "acceptance_criteria")})
    if "scope" in definition:
        fields["details"] = definition["scope"]["summary"]
    fields["definition"] = definition
    return fields


def definition_missing(ticket: dict) -> list[str]:
    """Which parts of the definition a Start needs are missing: scope and/or acceptance_criteria."""
    missing = []
    summary = _dict(ticket.get("scope")).get("summary")
    if not (isinstance(summary, str) and summary.strip()):
        missing.append("scope")
    criteria = ticket.get("acceptance_criteria")
    if not (isinstance(criteria, list) and criteria and all(isinstance(c, str) and c.strip() for c in criteria)):
        missing.append("acceptance_criteria")
    return missing


def definition_sha(ticket: dict) -> str:
    """What a definition proposal is based on: the stored scope and acceptance criteria."""
    return _digest({"scope": ticket.get("scope"), "acceptance_criteria": ticket.get("acceptance_criteria")})


# A To Do card's one-line description, taken from the canonical details by fixed text rules (never a model).
DESCRIPTION_LIMIT = 160
# The brief proper (criteria, validation, scope lists) starts here; the description never reaches into it.
_BRIEF_START = re.compile(r"\n\s*(?:acceptance criteria|validation(?: commands?)?|in scope|out of scope|criteria)\b", re.I)
# Routing and provenance say where a task came from or what it may not do, not what it changes.
_ROUTING = re.compile(
    r"^(?:backlog\b|queue only\b|to do only\b|origin\b|distinct from\b|separate from\b|do not\b|don't\b|never\b|no (?:implementation|model)\b|"
    r"use a dedicated\b|preserve unrelated\b|check for an existing\b|acceptance\b|task #?\d+\b)"
    r"|\bfollow[- ]up (?:to|of)\b|(?:^|[\s(])~?/[\w.-]+/", re.I)
_LEAD_IN = re.compile(r"^(?:continue after [^:]{1,40}|add a (?:backlog )?task|approve execution of [^:]{1,120}):\s*", re.I)
_SENTENCE_END = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"”’)\]]))\s+(?=[\"“(\[]?[A-Z0-9])")
# Boilerplate that fits any task, so it says nothing about this one's intended change.
_GENERIC = re.compile(
    r"^(?:(?:keep|preserve|retain|maintain|leave)\b(?=.*\b(?:existing|current|unchanged|intact|as[- ]is|same|other|everything|alone)\b)"
    r"|(?:existing|current|other|everything)\b.*\b(?:unchanged|intact|as[- ]is|same|preserved|untouched|alone)\b"
    r"|no (?:\w+ )?(?:changes?|regressions?)\b|(?:avoid|ensure no|without) (?:\w+ )?(?:changes?|regressions?)\b"
    r"|(?:follow|match|use) (?:the )?(?:existing|current)\b"
    r"|(?:add|update|write|run|fix) (?:the |any )?(?:\w+ )?tests?\b|(?:all |the )?tests? (?:must |should |still )?pass\b"
    r"|(?:see|refer to) (?:the )?(?:title|above|below|details|ticket|task|inspect)\b|(?:more )?details? to follow\b"
    r"|(?:make|get) (?:it|this) work\b|(?:fix|implement|do|improve|handle|complete|finish|address|resolve) "
    r"(?:it|this|that|the (?:task|issue|problem|ticket|bug))\W*$)", re.I)
_PLACEHOLDERS = {"unknown", "unset", "not set", "not recorded", "not yet recorded", "none recorded", "nothing recorded",
                 "no next action", "no next action recorded", "no next step", "next action", "next step", "not specified",
                 "not provided", "not available", "not applicable", "no description", "no details", "placeholder",
                 "n a", "na", "none", "nil", "null", "pending", "tbd", "tbc", "tba", "to be determined", "to be decided",
                 "to be defined", "to be confirmed", "todo", "to do"}
_FIELD_LABEL = re.compile(r"^(?:next (?:action|step)|description|details|summary) ")


def is_placeholder(value: object) -> bool:
    """Text standing in for a missing value ("Not recorded", "TBD", "Next action: unknown", "-"), not a value."""
    if not isinstance(value, str):
        return True
    return _FIELD_LABEL.sub("", re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()) in {"", *_PLACEHOLDERS}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _shorten(sentence: str) -> str:
    if len(sentence) <= DESCRIPTION_LIMIT:
        return sentence
    # Prefer a whole clause, then a comma phrase, and only then cut between words.
    for pattern, floor in ((r":\s|;\s|\s[—–]\s", 30), (r",\s", 60)):
        cuts = [m.start() for m in re.finditer(pattern, sentence) if floor <= m.start() < DESCRIPTION_LIMIT]
        if cuts:
            return sentence[:cuts[0] if floor == 30 else cuts[-1]].rstrip(" ,;:—–") + "."
    return sentence[:DESCRIPTION_LIMIT - 1].rsplit(" ", 1)[0].rstrip(" ,;:—–") + "…"


def card_description(title: object, details: object) -> str | None:
    """A concise, preferably one-sentence description of the intended change, or None when none is suitable.

    The first sentence of the canonical details that is neither routing/provenance, a lead-in to a list, a
    placeholder, generic boilerplate nor a restatement of the title. The full brief and criteria stay in Inspect."""
    if not isinstance(details, str) or not details.strip():
        return None
    title_words = _words(title) if isinstance(title, str) else set()
    brief = _BRIEF_START.split("\n" + details.strip(), maxsplit=1)[0]
    for line in brief.splitlines():
        for sentence in _SENTENCE_END.split(line.strip()):
            previous = None
            while previous != sentence:
                previous, sentence = sentence, _LEAD_IN.sub("", sentence.strip()).strip("\"“” ")
            words = _words(sentence)
            if (len(words) < 3 or is_placeholder(sentence) or sentence.endswith(":") or _ROUTING.search(sentence)
                    or _GENERIC.search(sentence)):
                continue
            if title_words and (words <= title_words or len(words & title_words) / len(words | title_words) >= 0.75):
                continue
            return _shorten(sentence)
    return None


def definition_view(ticket: dict) -> dict:
    """The card's definition: as stored, where it came from, what is missing and any proposals. Reads only."""
    missing = definition_missing(ticket)
    current = definition_sha(ticket)
    raw = ticket.get("definition_proposals")
    proposals = []
    for proposal in raw if isinstance(raw, list) else []:
        if not isinstance(proposal, dict):
            continue
        view = copy.deepcopy(proposal)
        if view.get("state") == "unreviewed" and view.get("base_definition_sha") != current:
            view["state"] = "stale"  # the definition changed since; it cannot be accepted
        view["label"] = {"unreviewed": "Unreviewed proposal", "stale": "Stale proposal (definition changed)",
                         "accepted": "Accepted", "rejected": "Rejected", "superseded": "Superseded"}.get(
                             view.get("state"), str(view.get("state")))
        proposals.append(view)
    criteria = ticket.get("acceptance_criteria")
    scope = ticket.get("scope")
    return {"scope": copy.deepcopy(scope) if isinstance(scope, dict) else None,
            "acceptance_criteria": copy.deepcopy(criteria) if isinstance(criteria, list) else None,
            "provenance": copy.deepcopy(ticket.get("definition_provenance")),
            "definition_sha": current, "missing": missing, "complete": not missing,
            "proposals": proposals,
            "next_step": (None if not missing else "Not ready for Start: " + " and ".join(
                m.replace("_", " ") for m in missing) + " missing. Nothing is invented: " + PREPARATION_REMEDY)}


def clean_patch(raw: object) -> dict:
    """Reduce a client payload to the board fields and lifecycle fields it may change.

    Protected fields are refused with 403 and anything else unknown with 400,
    before anything is read or written.
    """
    if not isinstance(raw, dict):
        raise StoreError("expected a JSON object")
    _refuse_fields(raw, EDITABLE_FIELDS + LIFECYCLE_FIELDS)
    patch: dict = {}
    if "title" in raw:
        patch["title"] = _clean_title(raw["title"])
    if "details" in raw:
        patch["details"] = _clean_text(raw["details"], "details", limit=4000)
    if "status" in raw:
        if raw["status"] == "DONE":
            raise StoreError(MANUAL_DONE_RETIRED, code=409)
        if raw["status"] == CANCELLED:
            raise StoreError("CANCELLED is set only by Cancel (POST /api/tasks/<id>/cancel)", code=409)
        if raw["status"] not in STATUSES:
            raise StoreError(f"status must be one of {', '.join(STATUSES)}")
        patch["status"] = raw["status"]
    if "stage" in raw:
        if raw["stage"] not in STAGES:
            raise StoreError(f"stage must be one of {', '.join(STAGES)}")
        patch["stage"] = raw["stage"]
    if "verification" in raw:
        if raw["verification"] not in VERIFICATIONS:
            raise StoreError(f"verification must be one of {', '.join(VERIFICATIONS)}")
        patch["verification"] = raw["verification"]
    for field, limit in (
        ("next_action", 2000),
        ("owner", 200),
        ("gate", 2000),
        ("notes", 4000),
        ("display_title", 500),
    ):
        if field in raw:
            patch[field] = _clean_text(raw[field], field, limit=limit)
    if "priority" in raw:
        value = raw["priority"]
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 999:
            raise StoreError("priority must be an integer between 0 and 999")
        patch["priority"] = value
    for field, cleaner in (("links", _clean_link), ("linked_defects", _clean_defect)):
        if field in raw:
            items = raw[field]
            if not isinstance(items, list):
                raise StoreError(f"{field} must be a list")
            if len(items) > 30:
                raise StoreError(f"{field} is limited to 30 entries")
            patch[field] = [cleaner(item) for item in items]
    return patch


# --------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------


def _blocker_gate(blocker: object) -> str | None:
    """The human gate a blocker names, read without assuming its shape.

    A blocker object names it in `required_resolution` or `human_action`; an
    older record may hold the blocker as plain text, which is shown as is.
    Anything else is not guessed at: the caller reports it as unknown.
    """
    if isinstance(blocker, dict):
        return blocker.get("required_resolution") or blocker.get("human_action")
    if isinstance(blocker, str) and blocker.strip():
        return blocker.strip()
    return None


def default_board(ticket: dict) -> dict:
    """A read-only lane guess for a ticket nobody has curated yet.

    Every field it cannot know says so. `derived` marks the whole card as a
    guess; the first edit persists real metadata and clears the flag.
    """
    status = ticket.get("status")
    gate = _blocker_gate(ticket.get("blocker"))
    return {
        "board_version": BOARD_VERSION,
        "derived": True,
        "stage": STAGE_FROM_STATUS.get(status, "Next"),
        "display_title": None,
        "next_action": UNKNOWN,
        "owner": UNKNOWN,
        "gate": gate or UNKNOWN,
        "intake_notice": None,
        "verification": UNKNOWN,
        "notes": "",
        "links": [],
        "linked_defects": [],
        "priority": 500,
        "archived": False,
        "revision": 0,
        "updated_at": None,
        "updated_by": None,
    }


def _normalise_board(stored: object, ticket: dict) -> dict:
    """Merge stored board metadata onto the derived shape, preserving extras."""
    derived = default_board(ticket)
    if not isinstance(stored, dict):
        return derived
    # Unrecognised keys written by a future version of the board survive a
    # round trip unchanged rather than being dropped on read.
    board = {**derived, **stored, "derived": False}
    for key, fallback in derived.items():
        if board.get(key) is None and fallback is not None:
            board[key] = fallback
    if board.get("stage") not in STAGES:
        board["stage"] = derived["stage"]
    if not isinstance(board.get("revision"), int) or isinstance(board.get("revision"), bool):
        board["revision"] = 1
    board["stage"] = effective_stage(ticket.get("status"), board["stage"])
    # Visibility only: the flag stays across status changes until a human Restores the card.
    # A cancelled task is always archived; only an explicit Reopen brings it back.
    board["archived"] = board.get("archived") is True or ticket.get("status") == CANCELLED
    return board


def cancellation(ticket: dict) -> dict | None:
    """The ticket's cancellation barrier: requested (pending) or cancelled, else None.

    A record there that is not recognised still counts as a requested barrier,
    so a malformed record fails closed rather than open.
    """
    lifecycle = ticket.get("lifecycle")
    raw = lifecycle.get("cancellation") if isinstance(lifecycle, dict) else None
    if ticket.get("status") == CANCELLED:
        return {**_dict(raw), "state": "cancelled"}
    if raw is None:
        return None
    if isinstance(raw, dict) and raw.get("state") == "requested":
        return raw
    return {"state": "requested", "malformed": True}


def cancellation_view(ticket: dict) -> dict | None:
    """What a card says about cancellation: the recorded barrier plus the force-stop limitation."""
    record = cancellation(ticket)
    if record is None:
        return None
    view = {key: copy.deepcopy(record.get(key)) for key in (
        "state", "request_id", "requested_at", "requested_by", "reason", "previous_status", "previous_stage",
        "pending_reason", "finalized_at", "proof", "malformed")}
    view["pending"] = record["state"] == "requested"
    view["limitation"] = FORCE_STOP_UNSUPPORTED
    return view


def cancellation_problem(ticket: dict) -> str | None:
    """Why nothing more may run, be approved or complete on this task, or None."""
    record = cancellation(ticket)
    if record is None:
        return None
    if record["state"] == "cancelled":
        return f"Task #{ticket.get('id')} is CANCELLED; Reopen it explicitly before any further work"
    return (f"cancellation was requested for Task #{ticket.get('id')}; no further phase, dispatch, approval or "
            "completion is allowed while it is pending")


def effective_stage(status: object, stored: str) -> str:
    """The lane a card shows: a DONE task is in Done, and only a DONE task is.

    A stored stage that contradicts the canonical status (an older card moved
    to Done by hand, a DONE ticket last seen in Next) is read as the status
    says; the next write stores the corrected stage.
    """
    if status == "DONE":
        return "Done"
    if stored == "Done":
        return STAGE_FROM_STATUS.get(status, "Next") if isinstance(status, str) else "Next"
    return stored


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


# --------------------------------------------------------------------------
# automatic completion: only from a positively completed graph and gates
# --------------------------------------------------------------------------


def _has_blocker(blocker: object) -> bool:
    return blocker not in (None, False, "", {}, [])


_DECISION_FLAGS = ("approved", "granted", "passed")
_DECISION_WORDS = ("status", "state", "outcome", "decision")


def _positive(value: object) -> bool:
    """An explicit approval or pass. Anything else, including unknown, is not.

    In an object, every recognised decision field present must be positive and
    at least one must be present; a conflict (`approved: true` with `decision:
    "rejected"`) fails closed. Other keys (`source`, `name`, `required`, notes)
    are metadata and ignored.
    """
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _POSITIVE
    if isinstance(value, dict):
        flags = [value[key] for key in _DECISION_FLAGS if key in value]
        words = [value[key] for key in _DECISION_WORDS if key in value]
        if not flags and not words:
            return False
        return (all(flag is True for flag in flags)
                and all(isinstance(word, str) and word.strip().lower() in _POSITIVE for word in words))
    return False


def _gate_problems(ticket: dict, graph: object = None, *, executed: bool = True) -> list[str]:
    """Declared approvals, gates and a ticket-level review not positively passed.

    With `executed` (completion), a declared commit, merge or publish approval
    also needs verified successful execution recorded on its approved request:
    an approval is permission, never the result. Approval prerequisites pass
    False and judge permissions only, so a workflow approval may come first.
    """
    problems = []
    approvals = ticket.get("approvals")
    if approvals is not None and not isinstance(approvals, dict):
        problems.append("approvals have an unsupported shape")
        approvals = {}
    approvals = approvals or {}
    required = ticket.get("required_approvals")
    if required is not None and not (isinstance(required, list) and all(isinstance(n, str) and n for n in required)):
        problems.append("required_approvals have an unsupported shape")
        required = []
    # Every declared approval counts unless it is explicitly optional (`required: false`) and
    # not named in required_approvals; a named one missing from approvals is not approved.
    names = list(required or [])
    names += [name for name, value in approvals.items()
              if name not in names and not (isinstance(value, dict) and value.get("required") is False)]
    if _dict(ticket.get("completion_policy")).get("source") == "user" and not human_acceptance_required(ticket):
        names = [name for name in names if name != "workflow_complete"]
    problems += [f"required approval {name!r} is not positively approved"
                 for name in names if not _positive(approvals.get(name))]
    gates = ticket.get("gates")
    entries: list | None = []
    if gates is not None:
        if isinstance(gates, dict):
            entries = list(gates.items())
        elif isinstance(gates, list):
            entries = [(_dict(gate).get("name", index), gate) for index, gate in enumerate(gates)]
        else:
            entries = None
            problems.append("gates have an unsupported shape")
        problems += [f"gate {name!r} is not positively passed" for name, gate in entries or [] if not _positive(gate)]
    # Declared testing needs a recorded, passed `tests` gate; a missing one blocks like a failed one.
    if ticket.get("testing_required") is True:
        if not any(name == "tests" for name, _ in entries or []):
            problems.append("testing is required and no passed 'tests' gate is recorded")
    if ticket.get("review") is not None and not _positive(ticket["review"]):
        problems.append("the ticket's review is not positively passed")
    if executed:
        # An earlier work cycle's commit, merge or publish that was performed and verified then is that cycle's
        # history, not a gate of this one; one named in required_approvals is required of every cycle.
        problems += execution_problems(ticket, [name for name in names if name in EXECUTED_ACTIONS and (
            name in (required or []) or not settled_earlier_cycle(ticket, name, graph))], graph)
    return problems


def finished_cycle(graph: dict | None) -> dict | None:
    """The completion cycle of a graph whose every node finished, else None.

    A cycle is the graph's creation time plus its latest node completion time.
    The revision is deliberately not part of it: `link` raises the revision
    without advancing the workflow, and must not count as a new completion.
    """
    if graph is None or any(n["state"] not in ("completed", "skipped") for n in graph["nodes"]):
        return None
    stamps = [n["completed_at"] for n in graph["nodes"] if isinstance(n.get("completed_at"), str)]
    return {"graph_created_at": graph.get("created_at"), "completed_at": max(stamps) if stamps else None}


def _skip_problems(graph: dict) -> list[str]:
    """Skipped nodes the workflow does not allow to count as finished work.

    Investigations may be skipped. Implementation never may. A correction or
    re-review counts as skipped only after an earlier review passed (the skip
    a pass records). A skipped release is refused by the release rule.
    """
    problems = []
    passed = False
    for n in graph["nodes"]:
        if n["state"] == "skipped":
            if n["type"] == "implement":
                problems.append(f"{n['id']} was skipped; the implementation never completed")
            elif n["type"] in ("correct", "review") and not passed:
                problems.append(f"{n['id']} was skipped without an earlier passing review")
        if n["type"] == "review" and n["state"] == "completed" and n["outcome"] == "pass":
            passed = True
    return problems


AUTO_LOCAL_COMPLETION = "Verified local completion; no human acceptance required"


def _explicit_acceptance(text: str) -> bool:
    # Historical generated offers promised "your final review". That is not a
    # user choice. Recognise an actual human requirement, including hyphenated
    # legacy wording, without turning "no final human approval" into a gate.
    for clause in re.split(r"[.;\n]", text):
        if re.search(r"(?:no|without)\s+(?:routine\s+|final\s+)?human[ -]+(?:acceptance|approval|review)|human[ -]+(?:acceptance|approval|review)\s+(?:is\s+)?not\s+required", clause, re.I):
            continue
        if re.search(r"(?:require[sd]?|preserve|await|pending|explicit|final)\s+(?:final\s+)?human[ -]+(?:completion[ -]+)?(?:acceptance|approval|review)"
                     r"|human[ -]+(?:completion[ -]+)?(?:acceptance|approval|review)\s+(?:(?:is|remains)\s+)?(?:explicitly\s+)?(?:required|mandatory)", clause, re.I):
            return True
    return False


def completion_policy(ticket: dict) -> dict:
    """One completion choice, separate from authority to execute or publish.

    A separately recorded user instruction supersedes old boilerplate without
    rewriting the old offer. Legacy explicit gates remain conservative; newly
    generated offers state automatic completion and its provenance explicitly.
    """
    saved = ticket.get("completion_policy")
    if saved is not None:
        if not isinstance(saved, dict) or type(saved.get("human_acceptance_required")) is not bool:
            return {"human_acceptance_required": True, "source": "invalid_policy"}
        if saved.get("source") not in ("user", "legacy", "default"):
            return {"human_acceptance_required": True, "source": "invalid_policy"}
        if saved.get("source") in ("user", "legacy"):
            return copy.deepcopy(saved)
    explicit = (ticket.get("release_required") is not None and ticket.get("release_required") is not False
                or "release_granted" in _dict(ticket.get("authorization"))
                or "workflow_complete" in (ticket.get("required_approvals") or [])
                or "workflow_complete" in _dict(ticket.get("approvals"))
                or any(_dict(r).get("action") == "workflow_complete"
                       and not (r.get("requested_by") == "final-review-sync" and r.get("state") == "pending" and not r.get("decision"))
                       for r in ticket.get("approval_requests") or []))
    scope = _dict(ticket.get("scope"))
    text = "\n".join([str(scope.get("summary") or "")]
                     + [str(c) for c in scope.get("in_scope") or []]
                     + [str(c) for c in ticket.get("acceptance_criteria") or []])
    # A custom, explicitly approved continuation may add a human requirement.
    # Default generated offers carry structured automatic policy, never prose
    # that silently adds another approval.
    continuation = _dict(ticket.get("execution_continuation"))
    if not continuation:
        latest = next((r for r in reversed(ticket.get("approval_requests") or [])
                       if _dict(r).get("action") == "task_execute" and r.get("state") == "approved"), {})
        offer = _dict(latest.get("execution_offer"))
        policy = _dict(offer.get("completion_policy"))
        if policy.get("source") in ("user", "legacy") and type(policy.get("human_acceptance_required")) is bool:
            return copy.deepcopy(policy)
        continuation = _dict(offer.get("continuation"))
    explicit = explicit or _explicit_acceptance(text) or _explicit_acceptance(str(continuation.get("scope") or ""))
    return {"human_acceptance_required": bool(explicit), "source": "legacy" if explicit else "default"}


def human_acceptance_required(ticket: dict) -> bool:
    return completion_policy(ticket)["human_acceptance_required"]



def local_completion_recorded(ticket: dict, graph: dict | None) -> bool:
    release = next((n for n in (graph or {}).get("nodes", []) if n["type"] == "release"), {})
    return (not human_acceptance_required(ticket) and release.get("state") == "completed"
            and release.get("reason") == AUTO_LOCAL_COMPLETION)


def direct_handoff(ticket: dict, graph: dict | None) -> bool:
    """A reviewed direct result may be accepted without granting managed execution.

    Uses the existing graph/evidence/approval path. No provider runs or execution
    consent are invented. The review digest and scoped file hashes fail closed.
    """
    if not graph or graph.get("source") != "direct-codex" or any(n.get("run_ids") for n in graph["nodes"]):
        return False
    implementation = next((n for n in graph["nodes"] if n["type"] == "implement"), {})
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    if implementation.get("state") != "completed" or not implementation.get("evidence_refs") or not reviews or reviews[-1].get("outcome") != "pass":
        return False
    try:
        if not all(Path(ref).is_absolute() and Path(ref).is_file() and Path(ref).stat().st_size
                   for ref in implementation["evidence_refs"]):
            return False
        for ref in reviews[-1].get("evidence_refs") or []:
            path = Path(ref)
            if not path.is_absolute() or path.stat().st_size > 2_000_000:
                continue
            raw = path.read_bytes()
            review = json.loads(raw)
            files = review.get("files")
            if (hashlib.sha256(raw).hexdigest() != graph.get("review_evidence_sha256")
                    or review.get("source") != "independent-review" or review.get("verdict") != "pass"
                    or review.get("definition_sha") != definition_sha(ticket) or not isinstance(files, list) or not 1 <= len(files) <= 60):
                continue
            if all(Path(row["path"]).is_absolute() and hashlib.sha256(Path(row["path"]).read_bytes()).hexdigest() == row["sha256"]
                   and Path(row["path"]).stat().st_mode & 0o777 == row["mode"]
                   for row in files):
                return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return False


def completion_check(ticket: dict, graph: dict | None, graph_problem: str | None = None) -> dict:
    """Whether the task graph positively completed this task, with every reason it did not.

    Unknown is never success: no graph, an invalid graph, no passed review, a
    required release without release approval, a missing grant, a blocker or
    an unreadable gate each keep the task open. A completion cycle already
    closed automatically, or reopened by a human, never closes it again.
    """
    reasons = []
    if graph and graph.get("source") == "direct-codex" and not direct_handoff(ticket, graph):
        reasons.append("direct review evidence is missing, stale or does not match the saved scope and files")
    if graph is None:
        reasons.append(graph_problem or "no task graph")
    else:
        unfinished = [n["id"] for n in graph["nodes"] if n["state"] not in ("completed", "skipped")]
        if unfinished:
            reasons.append("task graph not complete: " + ", ".join(unfinished))
        reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
        if not reviews or reviews[-1]["outcome"] != "pass":
            reasons.append("no review recorded as pass")
        reasons += _skip_problems(graph)
    auth = _dict(ticket.get("authorization"))
    if auth.get("granted") is not True and not direct_handoff(ticket, graph):
        reasons.append("execution authorization is not explicitly granted on the ticket")
    if _has_blocker(ticket.get("blocker")):
        reasons.append("the ticket has a blocker")
    release = next((n for n in graph["nodes"] if n["type"] == "release"), None) if graph else None
    if release is not None or "release_granted" in auth or ticket.get("release_required") is True:
        if graph is not None and (release is None or release["state"] != "completed"):
            reasons.append("release is required and not completed in the task graph")
        if auth.get("release_granted") is not True and not local_completion_recorded(ticket, graph):
            reasons.append("release approval (authorization.release_granted) is not recorded")
    reasons += _gate_problems(ticket, graph)
    cycle = finished_cycle(graph)
    reasons += _workflow_scope_problems(ticket, cycle)
    lifecycle = _dict(ticket.get("lifecycle"))
    if cycle is not None and cycle in (lifecycle.get("suppressed_cycle"), lifecycle.get("auto_done_cycle")):
        reasons.append("this graph completion was already closed or reopened; waiting for a new graph cycle")
    blocked_by_cancel = cancellation_problem(ticket)
    if blocked_by_cancel:
        reasons.append(blocked_by_cancel)
    if ticket.get("status") == "DONE":
        reasons.insert(0, "already DONE")
    return {"eligible": not reasons, "reasons": reasons, "cycle": cycle,
            "graph_revision": graph.get("revision") if graph else None}


def reported_completion_reasons(ticket: dict, reasons: list[str]) -> list[str]:
    """Direct reported completion is explicit; automatic cycle suppression is not its gate.

    An engine-created release node alone never creates a human approval requirement.
    Explicit human contracts and every other quality/authorization blocker remain.
    """
    if human_acceptance_required(ticket):
        return list(reasons)
    return [r for r in reasons if r != "release approval (authorization.release_granted) is not recorded"
            and not r.startswith("this graph completion was already closed or reopened")]


_BOOKKEEPING_REASONS = ("already DONE", "this graph completion was already closed or reopened")


def closure_record(ticket: dict) -> dict:
    closure = copy.deepcopy(_dict(_dict(ticket.get("lifecycle")).get("closure"))) or {"kind": "recorded"}
    # Earlier Codex completions used the manual storage path. Correct their
    # presentation without rewriting historical records or human closures.
    if closure.get("kind") == "codex" or (closure.get("kind") == "manual"
                                          and closure.get("by") == "codex-lifecycle"):
        closure.update(kind="codex", label="Completed by Codex")
    return closure


def completion_view(ticket: dict, check: dict) -> dict | None:
    """How a DONE card labels its completion, judged again from the workflow records now.

    `verified` only while the same rules automatic completion uses still hold
    (validated graph, passed review, gates, approvals, execution evidence) and,
    for an automatic closure, for the graph cycle it closed. A board checkbox,
    a manual closure or an agent's claim never verifies anything. Read only.
    """
    if ticket.get("status") != "DONE":
        return None
    closure = closure_record(ticket)
    kind = closure.get("kind") if closure.get("kind") in ("manual", "automatic", "codex") else "recorded"
    reasons = [r for r in check["reasons"] if not r.startswith(_BOOKKEEPING_REASONS)]
    verified = not reasons and (kind != "automatic" or closure.get("cycle") == check["cycle"])
    if kind == "codex":
        label = "Completed by Codex"
        # These are prerequisites for graph verification, not missing work or
        # another review required by Companion for a Codex-reported completion.
        reasons = [r for r in reported_completion_reasons(ticket, reasons) if r not in (
            "no task graph", "execution authorization is not explicitly granted on the ticket")]
    elif kind == "automatic":
        label = "Verified complete" if verified else "Closed by graph · records changed"
    else:
        label = ("Closed manually" if kind == "manual" else "Done as recorded") + (
            " · Verified" if verified else " · Unverified")
    # Authorizations the current canonical records still lack, named for a compact badge.
    pending = [action for action, marks in _AUTHORIZATION_MARKS if any(m in r for m in marks for r in reasons)]
    return {"kind": kind, "verified": verified, "label": label,
            "detail": (closure.get("note") or label) if kind == "codex" else closure.get("label") or RECORDED_CLOSURE,
            "reasons": reasons,
            "release_unauthorized": "release" in pending, "pending_authorization": pending}


_AUTHORIZATION_MARKS = (
    ("release", ("release is required", "release approval", "required approval 'release'",
                 "required approval 'workflow_complete'")),
    ("commit", ("required approval 'commit'", "approved commit ")),
    ("merge", ("required approval 'merge'", "approved merge ")),
    ("publish", ("required approval 'publish'", "approved publish ")),
)


# A running record moves a task only through this one check and only with the
# recorder proof (run_observability's `active.confirmed`); the store does not
# re-derive it.
ACTIVITY_ACTOR = "activity-sync"
ACTIVE_STATUSES = ("INVESTIGATING", "IMPLEMENTING", "REVIEW")
ACTIVITY_STATUS = {"investigator": "INVESTIGATING", "planner": "INVESTIGATING", "reviewer": "REVIEW"}


def activity_hold(ticket: dict, board: dict, run: object) -> str | None:
    """Why a running record must not move this task to In Progress, or None."""
    run = _dict(run)
    if (run.get("state") != "running" or _dict(run.get("active")).get("confirmed") is not True
            or not run.get("run_id")):
        return "the run is not confirmed active"
    if str(run.get("task_id")) != str(ticket.get("id")):
        return "the run is bound to another task"
    status = ticket.get("status")
    if status == "DONE":
        return "the task is DONE; a running record never reopens it"
    if cancellation(ticket) is not None:
        return "the task is cancelled or its cancellation is pending; a running record never resumes it"
    # Archived is visibility only: an explicitly reopened, archived task moves like any other.
    if status not in ("BACKLOG", "READY") + ACTIVE_STATUSES:
        return f"status {status!r} holds the task"
    if _dict(ticket.get("authorization")).get("granted") is not True:
        return "execution is not authorized on the ticket"
    if _has_blocker(ticket.get("blocker")):
        return "the ticket has a blocker"
    if board.get("stage") == "Blocked":
        return "the card is held in Blocked"
    requests = ticket.get("approval_requests")
    if isinstance(requests, list) and any(isinstance(r, dict) and r.get("state") == "pending" for r in requests):
        return "a human approval decision is pending"
    if _dict(_dict(ticket.get("lifecycle")).get("activity_run")).get("run_id") == run.get("run_id"):
        return "already moved for this run"
    if status in ACTIVE_STATUSES and board.get("stage") == "In Progress":
        return "already in progress"
    return None


def reopen_status(ticket: dict) -> str:
    """READY only for a granted, unblocked task with acceptance criteria; else BACKLOG."""
    criteria = ticket.get("acceptance_criteria")
    if (_dict(ticket.get("authorization")).get("granted") is True and not _has_blocker(ticket.get("blocker"))
            and isinstance(criteria, list) and criteria):
        return "READY"
    return "BACKLOG"


def manual_ticket(task_id: int, fields: dict, *, actor: str, now: str) -> dict:
    """A new canonical ticket for a manually added task.

    BACKLOG, not authorized, no blocker, and no acceptance criteria or review
    invented on anyone's behalf. An explicit agent-intake definition
    (`fields["definition"]`, from clean_intake) is stored as given, with its
    provenance, and still grants nothing. Without explicit criteria, the
    details' one labelled Acceptance criteria list is copied into the
    structured field verbatim (the details are kept), whichever adapter sent
    them; it is recorded as unreviewed and grants nothing either.
    """
    changes = {"title": {"from": None, "to": fields["title"]}, "status": {"from": None, "to": "BACKLOG"}}
    document: dict = {"id": task_id, "title": fields["title"], "status": "BACKLOG"}
    definition = fields.get("definition") or {}
    if fields.get("details"):
        document["scope"] = {"summary": fields["details"]}
        changes["details"] = {"from": None, "to": fields["details"]}
    if set(definition.get("scope") or {}) - {"summary"}:
        document["scope"] = copy.deepcopy(definition["scope"])
        changes["scope"] = {"from": None, "to": copy.deepcopy(definition["scope"])}
    criteria = definition.get("acceptance_criteria")
    copied = None if criteria else labeled_criteria(fields.get("details"))[0]
    if criteria or copied:
        document["acceptance_criteria"] = list(criteria or copied)
        changes["acceptance_criteria"] = {"from": None, "to": list(criteria or copied)}
    if "acceptance_criteria" in changes or "scope" in changes:
        document["definition_provenance"] = {
            "origin": "agent_intake" if "definition" in fields else "board_intake",
            "by": actor, "at": now, "reviewed": False,
            "note": "Stated explicitly at agent intake; not reviewed by a human. Start's execution offer shows "
                    "it before any approval."}
        if copied:
            document["definition_provenance"].update(
                criteria_source="labelled_details",
                note="Criteria copied verbatim from the details' labelled list at intake; not reviewed by a human. "
                     "Start's execution offer shows them before any approval.")
    document.update({
        "authorization": {"granted": False, "source": MANUAL_AUTHORIZATION},
        "blocker": None,
        "updated_at": now,
        "lifecycle": {"origin": "manual", "created_at": now, "created_by": actor, "closure": None},
        "history": [{"at": now, "by": actor, "action": "create", "revision": 1, "changes": changes}],
    })
    board = default_board(document)
    board.update(
        derived=False, stage="Next", owner=fields.get("owner") or UNKNOWN,
        next_action=fields.get("next_action") or UNKNOWN, gate=fields.get("gate") or UNKNOWN,
        notes=fields.get("notes") or "", revision=1, updated_at=now, updated_by=actor,
    )
    document["board"] = board
    return document


# --------------------------------------------------------------------------
# conversation approval bridge: one revision-bound request and decision record
# --------------------------------------------------------------------------
#
# An agent that reaches a human gate records an approval request on the
# canonical ticket (`approval_requests`) for one explicit task, one gate and one
# typed action, bound to the task revision, the ticket's gate-relevant content
# and the task graph's revision and content. The human answers Approve, Request
# Changes or Defer -- in the conversation (`nlh approval decide`) or in Inspect
# -- and both paths call the same `Board.decide`. A decision must name the
# pending request, its task, gate, action and binding exactly; anything stale,
# ambiguous or mismatched is refused before anything is written. Nothing here
# runs git, a worker or a shell: an approved commit, merge or publish is a
# recorded permission the existing agent then acts on with its ordinary tools.
# The agent executes it at once, verifies the result and records execution
# evidence on that exact approved request (`nlh approval execute`); only a
# recorded, verified success counts toward completion, never the approval.

APPROVAL_ACTIONS = ("task_close", "workflow_complete", "commit", "merge", "publish", "task_execute")
# task_execute is the initial execution approval. Only a human Start on a To Do
# card requests it (with the exact offer: scope, criteria, effective role
# settings); approving it records authorization.granted and approvals.task_execute
# bound to that offer. No other approval authorizes execution.
DECISIONS = ("approve", "request_changes", "defer")
DECIDED_STATE = {"approve": "approved", "request_changes": "changes_requested", "defer": "deferred"}
# The one explicit permission each approved action records. release_granted is
# written only by workflow_complete; commit, merge and publish never imply it.
GRANT_FLAGS = {"workflow_complete": "release_granted", "commit": "commit_granted",
               "merge": "merge_granted", "publish": "publish_granted"}
ACTION_SCOPES = {
    "task_close": "close the task administratively (the existing manual closure); records no review, "
                  "release, commit, merge or publication",
    "workflow_complete": "complete the task graph's ready release gate and record release approval "
                         "(authorization.release_granted); the task then closes automatically if every "
                         "other gate holds. Nothing is committed, merged or published",
    "commit": "permit the existing agent to make one git commit of the bound content; this record "
              "performs no git operation",
    "merge": "permit the existing agent to merge the bound, already committed content; this record "
             "performs no git operation",
    "publish": "permit the existing agent to push/publish the bound, already committed content; this "
               "record performs no git operation",
    "task_execute": "authorize one run of the task's selected-task workflow for exactly the offered scope, "
                    "acceptance criteria and role settings; grants no release, commit, merge or publication",
}
TASK_ID_TEXT = re.compile(r"^[1-9][0-9]{0,8}$")
_GATE_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Written by requests and decisions themselves (and the board revision is bound
# separately), so they are not part of the gate-relevant ticket content.
# Definition proposals are suggestions awaiting review; until one is saved the definition is unchanged.
_UNBOUND = ("board", "history", "approval_requests", "updated_at", "definition_proposals")
# Ticket writes that change no gate-relevant content (they carry no `changes`).
METADATA_ACTIONS = ("archive", "restore", "work_link", "definition_proposal", "definition_review", "project_assignment")
# Requests a board-only edit (no `changes`) leaves current: see binding_holds.
BOARD_EDIT_UNBOUND = ("task_execute", "workflow_complete")
_REQUEST_KEYS = ("id", "task_id", "action", "gate_id", "scope", "binding", "binding_token", "summary",
                 "evidence", "content_ref", "resolves_blocker", "requested_at", "requested_by", "via",
                 "state", "decision", "execution", "execution_offer")
# Approved actions the existing agent must then perform, verify and record.
EXECUTED_ACTIONS = ("commit", "merge", "publish")
EXECUTION_OUTCOMES = ("succeeded", "failed")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{7,64}$")


def parse_task_id(value: object) -> int:
    """A canonical task id given explicitly: a positive integer, never guessed or allocated."""
    text = str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not TASK_ID_TEXT.match(text):
        raise StoreError(f"an explicit existing task id (a positive integer) is required, not {value!r}")
    return int(text)


def default_gate(action: str) -> str:
    return "release" if action == "workflow_complete" else action


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def current_binding(ticket: dict, revision: int, graph_raw: object) -> dict:
    """What a request is bound to: task revision, gate-relevant ticket content, graph revision and content."""
    content = {key: value for key, value in ticket.items() if key not in _UNBOUND}
    if isinstance(content.get("lifecycle"), dict):
        # Session identity is bookkeeping; a continuation does not alter the
        # problem, its approval scope or its completion cycle.
        content["lifecycle"] = {key: value for key, value in content["lifecycle"].items()
                                if key != "work_sources"}
    return {
        "task_revision": revision,
        "ticket_sha": _digest(content),
        "graph_revision": graph_raw.get("revision") if isinstance(graph_raw, dict) else None,
        "graph_sha": _digest(graph_raw) if graph_raw is not None else None,
    }


_SCOPE_UNBOUND = _UNBOUND + ("status", "lifecycle")


def scope_digest(ticket: dict) -> str:
    """The task's substantive content, as an approved workflow is bound to it.

    Leaves out bookkeeping (board, history, approval requests, timestamps), the
    status and closure record a completion derives, and the action approvals and
    grant flags themselves -- including the workflow approval's own record -- so
    the scope never invalidates itself and never hashes its own hash.
    """
    doc = {key: value for key, value in ticket.items() if key not in _SCOPE_UNBOUND}
    if isinstance(doc.get("approvals"), dict):
        doc["approvals"] = {k: v for k, v in doc["approvals"].items() if k not in GRANT_FLAGS}
    if isinstance(doc.get("authorization"), dict):
        doc["authorization"] = {k: v for k, v in doc["authorization"].items() if k not in GRANT_FLAGS.values()}
    return _digest(doc)


def _workflow_scope_problems(ticket: dict, cycle: dict | None) -> list[str]:
    """A managed workflow approval authorizes only the content and graph cycle it approved.

    A ticket with no approval recorded through a request keeps the legacy rule
    (an explicit release_granted). One recorded through a request counts only
    while the substantive content and the completed graph cycle are the ones
    it was granted for: a reopen with changed content or a new cycle needs a
    new approval. Request and decision bookkeeping changes neither.
    """
    if _dict(ticket.get("completion_policy")).get("source") == "user" and not human_acceptance_required(ticket):
        return []  # the user removed only the local completion requirement, not Git/release permissions
    approval = _dict(ticket.get("approvals")).get("workflow_complete")
    if not (isinstance(approval, dict) and approval.get("request_id")):
        return []
    scope = approval.get("scope")
    if (isinstance(scope, dict) and cycle is not None and scope.get("cycle") == cycle
            and scope.get("ticket_sha") == scope_digest(ticket)):
        return []
    return [f"the workflow approval ({approval.get('request_id')}) was granted for other task content or "
            "another graph cycle; request a new workflow_complete approval"]


def execution_scope(ticket: dict) -> str:
    """The content an approved action and its execution evidence are bound to.

    The scope digest without the blocker: a workflow approval that clears the
    gate's blocker does not change what was committed, merged or published.
    """
    return scope_digest({key: value for key, value in ticket.items() if key != "blocker"})


def work_cycle(graph: object) -> dict | None:
    """The work cycle an approved action and its execution belong to: the task graph's identity.

    Only the graph's creation time, so the expected release-gate transition
    within one graph keeps the cycle, while a rebuilt graph starts a new one.
    """
    return {"graph_created_at": graph.get("created_at")} if isinstance(graph, dict) else None


def _approved_request(ticket: dict, request_id: object) -> dict | None:
    requests = ticket.get("approval_requests")
    found = [r for r in requests if isinstance(r, dict) and r.get("id") == request_id] \
        if isinstance(requests, list) else []
    return found[0] if (len(found) == 1 and found[0].get("state") == "approved"
                        and _execution_offer_holds(found[0])) else None


def _execution_offer_holds(request: dict) -> bool:
    """Check supplemental proposed terms even after activation changes canonical state."""
    binding = _dict(request.get("binding"))
    if "execution_offer_sha" not in binding:
        # The supplemental token must never downgrade to an old binding when
        # its offer hash is lost. Genuine legacy tokens keep their contract.
        return "-e" not in str(request.get("binding_token") or "")
    return (request.get("action") == "task_execute"
            and isinstance(request.get("execution_offer"), dict)
            and request.get("binding_token") == binding_token(binding)
            and binding["execution_offer_sha"] == _digest(request["execution_offer"]))


def _matches_request(ticket: dict, action: str, approval: dict, request: dict) -> bool:
    """The approval and its approved request name the same task, action and binding, decided Approve on it."""
    token = approval.get("binding_token")
    decision = _dict(request.get("decision"))
    return (_positive(approval) and isinstance(token, str) and bool(token)
            and request.get("task_id") == ticket.get("id") and request.get("action") == action and request.get("binding_token") == token
            and decision.get("decision") == "approve" and decision.get("binding_token") == token)


def settled_earlier_cycle(ticket: dict, action: str, graph: object) -> bool:
    """Whether the ticket's approved `action` belongs to an earlier work cycle and was performed and verified there.

    Only then is it history the current cycle need not repeat: its whole chain holds for the cycle it was granted
    for (request, decision, binding, a complete succeeded execution), and that cycle is not the current graph's.
    An unexecuted, failed or mismatched earlier approval, or one of the current cycle, stays a gate.
    """
    approval = _dict(ticket.get("approvals")).get(action)
    cycle = work_cycle(graph)
    if action not in EXECUTED_ACTIONS or not isinstance(approval, dict) or cycle is None \
            or not isinstance(approval.get("cycle"), dict) or approval["cycle"] == cycle:
        return False
    request = _approved_request(ticket, approval.get("request_id")) if approval.get("request_id") else None
    if request is None or not _matches_request(ticket, action, approval, request):
        return False
    execution = _dict(request.get("execution"))
    return execution.get("outcome") == "succeeded" and _execution_complete(execution, approval, action)


def approval_bound_problem(ticket: dict, action: str, approval: dict, request: dict, cycle: dict | None) -> str | None:
    """Why an approved action's permission does not hold for this task, content and work cycle, or None.

    The approval and its request must agree (task, action, binding, a positive
    decision on that binding). An approval without a recorded content scope and
    work cycle predates that binding and cannot be shown current: it needs a
    fresh approval rather than being stamped with today's content.
    """
    if not _matches_request(ticket, action, approval, request):
        return (f"approved {action} ({approval.get('request_id')}) does not match its request (task, action, "
                f"binding or decision); request a fresh {action} approval")
    if not isinstance(approval.get("scope_sha"), str) or "cycle" not in approval:
        return (f"approved {action} ({approval.get('request_id')}) predates content and work-cycle binding; "
                f"request a fresh {action} approval")
    if approval["scope_sha"] != execution_scope(ticket) or approval["cycle"] != cycle:
        return (f"approved {action} ({approval.get('request_id')}) was granted for other task content or another "
                f"work cycle; request a fresh {action} approval")
    return None


def _execution_complete(execution: dict, approval: dict, action: str) -> bool:
    """A success record that names exactly its approval, a result and verification evidence."""
    result, evidence = execution.get("result_ref"), execution.get("evidence")
    return (execution.get("request_id") == approval.get("request_id") and execution.get("action") == action
            and execution.get("binding_token") == approval.get("binding_token")
            and execution.get("scope_sha") == approval.get("scope_sha")
            and execution.get("cycle") == approval.get("cycle")
            and isinstance(result, str) and bool(result.strip())
            and (action != "commit" or bool(_COMMIT_SHA.match(result)))
            and isinstance(evidence, list) and bool(evidence)
            and all(isinstance(item, str) and item.strip() for item in evidence))


def execution_problems(ticket: dict, actions: list[str], graph: object = None) -> list[str]:
    """Declared commit, merge or publish approvals without verified successful execution.

    Success counts only when the whole chain holds: the approval, its own
    approved request and the execution recorded on it name the same task,
    action and binding, the decision approved that binding, the approval is
    bound to the current content and work cycle, and the success names its
    result and evidence. Nothing is grandfathered: a request-less (legacy) or
    pre-binding approval, no execution, a failed, incomplete or earlier-cycle
    one leaves the task open. A legacy approval is migrated by a fresh
    approved request plus recorded, verified execution.
    """
    problems = []
    for action in actions:
        approval = _dict(ticket.get("approvals")).get(action)
        request_id = approval.get("request_id") if isinstance(approval, dict) else None
        request = _approved_request(ticket, request_id) if request_id else None
        if request is None:
            problems.append(f"approved {action} has no approved request to carry execution evidence; request "
                            f"and approve {action}, perform it, verify and record it (nlh approval execute)")
            continue
        stale = approval_bound_problem(ticket, action, approval, request, work_cycle(graph))
        if stale:
            problems.append(stale)
            continue
        execution = _dict(request.get("execution"))
        if execution.get("outcome") == "succeeded":
            if not _execution_complete(execution, approval, action):
                problems.append(f"the recorded {action} execution on {request_id} is incomplete or does not match "
                                "its approval (request, action, binding, content, work cycle, result and "
                                "evidence must all match); record a verified execution")
        elif execution.get("outcome") == "failed":
            problems.append(f"approved {action} ({request_id}) failed when executed; fix it, {action} again, "
                            "verify and record a successful result")
        else:
            problems.append(f"approved {action} ({request_id}) has no verified successful execution recorded; the "
                            f"agent must {action} now, verify it and record it (nlh approval execute)")
    return problems


def binding_holds(binding: object, ticket: dict, revision: int, graph_raw: object,
                  *, action: str | None = None) -> bool:
    """Whether a request's binding still describes the task and graph exactly.

    The gate-relevant ticket content and the graph must be identical. The task
    revision may have moved only through revisions written by approval requests
    and decisions themselves (their audit entries carry those revisions), or by
    an Archive/Restore or work-session link that changed metadata only (no `changes`), so a
    second request or a view change does not make the first one stale; any
    other write does. For task_execute and workflow_complete, a board-only edit
    (notes, next action, stage) is bookkeeping: the execution approval is bound
    to the unchanged task definition and effective settings, and its worker
    checks both again before every provider start; the final review is bound to
    the unchanged content and graph, and its gate's prerequisites are checked
    again when it is decided. Commit, merge and publish keep the strict rule.
    """
    if not isinstance(binding, dict):
        return False
    # A pending return keeps the current workflow's canonical terms intact.
    # Its execution decision additionally binds the complete proposed offer.
    requests = ticket.get("approval_requests")
    matches = [r for r in requests if isinstance(r, dict) and r.get("action") == "task_execute"
               and r.get("binding") == binding] if isinstance(requests, list) else []
    supplemental = ("execution_offer_sha" in binding
                    or any("-e" in str(r.get("binding_token") or "") for r in matches))
    if supplemental and (action != "task_execute" or len(matches) != 1
                         or not _execution_offer_holds(matches[0])):
        return False
    now = current_binding(ticket, revision, graph_raw)
    if any(binding.get(key) != now[key] for key in ("ticket_sha", "graph_revision", "graph_sha")):
        return False
    bound = binding.get("task_revision")
    if not isinstance(bound, int) or isinstance(bound, bool) or bound > revision:
        return False
    history = ticket.get("history") if isinstance(ticket.get("history"), list) else []
    own = {entry.get("revision") for entry in history if isinstance(entry, dict)
           and (entry.get("action") in ("approval_request", "approval_decision", "approval_execution")
                or (entry.get("action") in METADATA_ACTIONS and "changes" not in entry)
                or (action in BOARD_EDIT_UNBOUND and entry.get("action") == "edit" and "changes" not in entry))}
    return all(r in own for r in range(bound + 1, revision + 1))


def binding_token(binding: dict) -> str:
    """A readable identifier of the binding (not a secret): t<rev>.<ticket>-g<rev>.<graph>."""
    graph = f"g{binding['graph_revision']}.{binding['graph_sha']}" if binding.get("graph_sha") else "g-none"
    offer = f"-e{binding['execution_offer_sha']}" if "execution_offer_sha" in binding else ""
    served = f"-s{binding['served_fingerprint']}" if binding.get("served_fingerprint") else ""
    return f"t{binding['task_revision']}.{binding['ticket_sha']}-{graph}{offer}{served}"


def _clean_evidence(items: object) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > 20:
        raise StoreError("evidence must be a list of at most 20 repository paths or http(s) URLs")
    return [_clean_link({"target": item, "kind": "evidence"})["target"] for item in items]


def reopened_acceptance(ticket: dict, graph: dict | None) -> bool:
    """A fresh human decision may reaccept the same reviewed, completed scope.

    Reopening still suppresses automatic closure. This predicate grants nothing:
    request/decision binding and all other approval prerequisites remain required.
    Changed scope or a different graph cannot borrow the previous acceptance.
    """
    life = _dict(ticket.get("lifecycle"))
    cycle = finished_cycle(graph)
    return (ticket.get("status") not in ("DONE", CANCELLED)
            and bool(life.get("reopened")) and cycle is not None
            and life.get("suppressed_cycle") == cycle
            and (bool(_dict(_dict(ticket.get("approvals")).get("workflow_complete")).get("request_id"))
                 or (direct_handoff(ticket, graph) and any(
                     n.get("type") == "release" and n.get("reason") == AUTO_LOCAL_COMPLETION
                     for n in (graph or {}).get("nodes", []))))
            and not _workflow_scope_problems(ticket, cycle))


def approval_problems(action: str, gate: str, ticket: dict, graph: dict | None, graph_problem: str | None,
                      *, resolves_blocker: object = None, release_hold=None) -> list[str]:
    """Every prerequisite the action's gate does not meet now. Checked before anything is written.

    `release_hold()`, given by the board, says why the execution layer still holds this task's final review (a
    reviewed served UI result not yet proved to run locally), or None."""
    problems = []
    auth = ticket.get("authorization")
    if auth is not None and not isinstance(auth, dict):
        problems.append("authorization has an unsupported shape")
    auth = _dict(auth)
    if action == "workflow_complete" and graph and graph.get("source") == "direct-codex" and not direct_handoff(ticket, graph):
        problems.append("direct review evidence is missing, stale or does not match the saved scope and files")
    if gate != default_gate(action):
        problems.append(f"{action} is decided at gate {default_gate(action)!r}, not {gate!r}")
    if action == "task_close":
        problems.append("task_close (manual closure) is retired; completion goes through the gated Complete "
                        "path or the task graph")
    if action in ("task_close", "workflow_complete", "task_execute") and ticket.get("status") == "DONE":
        problems.append("the task is already DONE")
    blocked_by_cancel = cancellation_problem(ticket)
    if blocked_by_cancel:
        problems.append(blocked_by_cancel)
    if action == "task_execute":
        if _has_blocker(ticket.get("blocker")):
            problems.append(f"the ticket has a blocker: {_blocker_gate(ticket.get('blocker')) or 'unknown'}")
        summary = _dict(ticket.get("scope")).get("summary")
        criteria = ticket.get("acceptance_criteria")
        if not (isinstance(summary, str) and summary.strip()):
            problems.append("the scope is not defined")
        if not (isinstance(criteria, list) and criteria and all(isinstance(c, str) and c.strip() for c in criteria)):
            problems.append("the ticket has no acceptance criteria")
    if (action in ("workflow_complete", "commit", "merge", "publish") and auth.get("granted") is not True
            and not (action == "workflow_complete" and direct_handoff(ticket, graph))):
        problems.append("execution authorization is not explicitly granted on the ticket")
    if action in ("workflow_complete", "commit"):
        if graph is None:
            problems.append(graph_problem or "no task graph")
        else:
            reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
            if not reviews or reviews[-1]["outcome"] != "pass":
                problems.append("no review recorded as pass")
            problems += _skip_problems(graph)
            if task_graph.node(graph, "implement")["state"] != "completed":
                problems.append("the implementation is not completed")
    if action == "workflow_complete" and graph is not None:
        release = next((n for n in graph["nodes"] if n["type"] == "release"), None)
        if release is None or release["id"] != gate:
            problems.append(f"the task graph has no release gate {gate!r}")
        else:
            if release["state"] not in ("pending", "blocked") and not (
                    release["state"] == "completed" and reopened_acceptance(ticket, graph)):
                problems.append(f"release gate {gate!r} is {release['state']}, not waiting for approval")
            unfinished = [n["id"] for n in graph["nodes"] if n is not release and n["state"] not in ("completed", "skipped")]
            if unfinished:
                problems.append("required nodes not finished: " + ", ".join(unfinished))
        held = release_hold() if release_hold is not None else None
        if held:
            problems.append(held)
        # Its own approval is what this decision supplies: judge every other gate as if it were given.
        prospective = copy.deepcopy(ticket)
        if ticket.get("approvals") is None or isinstance(ticket.get("approvals"), dict):
            prospective["approvals"] = {**_dict(ticket.get("approvals")), action: {"decision": "approved"}}
        problems += _gate_problems(prospective, executed=False)
        blocker = ticket.get("blocker")
        if _has_blocker(blocker) and resolves_blocker is None:
            problems.append(f"the ticket has a blocker this request does not resolve ({blocker!r}); request "
                            "with resolves_blocker only when approving this gate is exactly what clears it")
        elif resolves_blocker is not None and blocker != resolves_blocker:
            problems.append("the blocker this request resolves is no longer the ticket's blocker")
    if action in ("merge", "publish") and auth.get("commit_granted") is not True:
        problems.append("commit has not been approved (authorization.commit_granted)")
    return problems


def approval_offer(task_id: int, title: str, request: dict) -> str:
    """The human-readable Approve / Request Changes / Defer offer for one pending request."""
    base = (f"nlh approval decide {task_id} --request {request['id']} --action {request['action']} "
            f"--gate {request['gate_id']} --binding {request['binding_token']}")
    binding = request["binding"]
    lines = [
        f"Approval requested for Task #{task_id} — {title}",
        f"  Action:   {request['action']} — {request['scope']}",
        f"  Gate:     {request['gate_id']}",
        f"  Request:  {request['id']}",
        f"  Binding:  {request['binding_token']} (task revision {binding['task_revision']}, graph revision "
        f"{binding['graph_revision'] if binding['graph_sha'] else 'none'})",
        f"  Summary:  {request['summary']}",
    ]
    if request.get("content_ref"):
        lines.append(f"  Content:  {request['content_ref']}")
    lines += ["  Evidence: " + (", ".join(request["evidence"]) or "none given")]
    if request.get("resolves_blocker") is not None:
        lines.append(f"  Approving also clears this blocker: {_blocker_gate(request['resolves_blocker']) or request['resolves_blocker']}")
    lines += [
        "Reply Approve, Request Changes or Defer:",
        f"  Approve          {base} --approve",
        f"  Request Changes  {base} --request-changes --note \"...\"",
        f"  Defer            {base} --defer",
        "The same request shows in the Companion under Inspect. Nothing is approved until a human decides.",
    ]
    return "\n".join(lines)


def _request_view(request: dict, holds: bool) -> dict:
    view = {key: copy.deepcopy(request.get(key)) for key in _REQUEST_KEYS}
    state = request.get("state")
    view["effective_state"] = "stale" if state == "pending" and not holds else state
    return view


FINAL_REVIEW_HELD = {"changes_requested": "changes requested", "deferred": "deferred"}


def final_review_view(ticket: dict, graph: dict | None, graph_problem: str | None, approvals: list[dict],
                      graph_raw: object, *, archived: bool = False, release_hold=None) -> dict | None:
    """Where a task whose independent review passed stands on its final review. Read only.

    None unless the last completed review passed and the release gate still
    waits. `pending` has a current request; `ready` needs one (a stale request
    counts as none); `unmet` says what stands in the way, in the gate's own
    prerequisite checks. A Defer or Request Changes on this same graph stands
    until a human offers the review again or the graph moves on: reconciliation
    never answers a decision with a new prompt.
    """
    if graph is None or archived or ticket.get("status") in ("DONE", CANCELLED):
        return None
    gate = default_gate("workflow_complete")
    release = next((n for n in graph["nodes"] if n["type"] == "release"), None)
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    if (release is None or release["state"] not in ("pending", "blocked")
            or not reviews or reviews[-1]["outcome"] != "pass"):
        return None
    if not human_acceptance_required(ticket):
        # Automatic completion still needs a read-only retry button when all approved
        # delivery attempts failed. It is verification, not a new human release gate.
        served_hold = release_hold() if release_hold is not None else None
        problems = approval_problems("workflow_complete", gate, ticket, graph, graph_problem,
                                    release_hold=(lambda: served_hold) if release_hold is not None else None)
        retry_served = bool(served_hold and ("the reviewed UI result is not proved to run locally" in served_hold
                                           or "the reviewed UI result is not yet served and verified locally" in served_hold))
        return {"state": "automatic_pending", "request_id": None, "problems": problems, "can_offer": False,
                "resolves_blocker": None, "gate": "Awaiting verified local completion",
                "next_action": ("Resolve: " + "; ".join(problems) if problems else
                                "Required evidence and stopped-worker safety are checked before automatic completion."),
                "verify_served": retry_served}
    offers = [a for a in approvals if a.get("action") == "workflow_complete" and a.get("gate_id") == gate
              and a.get("state") != "superseded"]
    latest = offers[-1] if offers else None
    state = latest.get("effective_state") if latest else None
    served_hold = release_hold() if release_hold is not None else None  # asked once per view
    from harmony import task_evidence
    release_hold = (lambda: served_hold) if release_hold is not None else None
    if state == "pending" and not served_hold:  # a request offered before the hold existed is not decidable now
        return {"state": "pending", "request_id": latest["id"], "problems": [], "can_offer": False,
                "resolves_blocker": None, "gate": None, "next_action": None, "verify_served": False}
    same_graph = latest is not None and _dict(latest.get("binding")).get("graph_sha") == _digest(graph_raw)
    if state == "approved" and same_graph:
        return None  # the release write is what remains; completion fails closed rather than asking again
    blocker = ticket.get("blocker")
    named = latest.get("resolves_blocker") if state == "stale" else None
    resolves = named if named is not None and named == blocker else None
    problems = [f"resolve the ticket's blocker: {_blocker_gate(blocker) or repr(blocker)}"
                if problem.startswith("the ticket has a blocker this request") else problem
                for problem in approval_problems("workflow_complete", gate, ticket, graph, graph_problem,
                                                 resolves_blocker=resolves, release_hold=release_hold)]
    unmet = "; ".join(problems)
    held = FINAL_REVIEW_HELD.get(state) if same_graph else None
    if held:
        note = _dict(latest.get("decision")).get("note")
        said = f": {note}" if note else ""
        recorded = (f"Changes requested on workflow_complete{said}" if state == "changes_requested"
                    else f"workflow_complete deferred{said}")
        step = ("Unmet before it can be offered again: " + unmet if problems
                else "Offer the review again from Inspect when ready")
        view = {"state": state, "gate": f"Final review {held}{said}",
                "next_action": f"{recorded}. {step}. A new passing review offers it automatically."}
    elif problems:
        view = {"state": "unmet", "gate": "Not ready for final review: " + unmet,
                "next_action": f"Before final review: {unmet}. Review appears here once these are met."}
    else:
        view = {"state": "ready", "gate": "Final review is being prepared",
                "next_action": "Independent review passed; the Review button appears once its request is prepared."}
    return {**view, "request_id": latest["id"] if latest else None, "problems": problems,
            "can_offer": not problems, "resolves_blocker": copy.deepcopy(resolves),
            "verify_served": served_hold is not None and served_hold != task_evidence.outdated_plan_hold(ticket.get("id"))}


def final_review_content(graph: dict, view: dict, approvals: list[dict], graph_raw: object,
                         project_root: Path) -> dict:
    """What an automatic request says: a stale request's own words while its graph stands, else the passed review."""
    stale = next((a for a in reversed(approvals) if a.get("id") == view["request_id"]
                  and a.get("effective_state") == "stale"), None)
    if stale is not None and _dict(stale.get("binding")).get("graph_sha") == _digest(graph_raw):
        return {"summary": stale.get("summary"), "evidence": stale.get("evidence") or [],
                "content_ref": stale.get("content_ref"), "resolves_blocker": view["resolves_blocker"]}
    review = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"][-1]
    evidence = []
    for ref in review.get("evidence_refs") or []:
        with contextlib.suppress(ValueError, TypeError):  # a recorder path outside the repository is not a citation
            ref = str(Path(ref).relative_to(project_root)) if Path(ref).is_absolute() else ref
        with contextlib.suppress(StoreError):
            evidence += _clean_evidence([ref])
    runs = ", ".join(review.get("run_ids") or [])
    return {"summary": f"Independent review {review['id']} passed" + (f" (run {runs})" if runs else "")
                       + "; the workflow is ready for final human review.",
            "evidence": evidence[:20], "content_ref": None, "resolves_blocker": view["resolves_blocker"]}


def card_meta(ticket: dict, board: dict, graph: dict | None, approvals: list[dict],
              checkpoint: dict | None, final_review: dict | None = None) -> dict:
    """What a card shows when its board fields are unknown, and where each value came from.

    Read only: nothing here is written back, so presentation never changes a
    gate. Board values win; then a pending or decided approval request, the
    ticket blocker, the checkpoint handoff and the graph's next step. A missing
    owner is Unassigned; nothing is called approved unless a decision says so.
    While a final review stands, the workflow's own release-gate hold gives way
    to it, so the card never shows only a release-gate message; a value a human
    wrote on the board still wins.
    """
    def pick(*candidates, missing=_is_unknown):
        for source, value in candidates:
            if isinstance(value, str) and value.strip() and not missing(value):
                return {"value": value.strip(), "source": source}
        return {"value": UNKNOWN, "source": "unknown"}

    stage = _dict(board).get("stage")
    board = _dict(ticket.get("board"))  # as stored: a value the board derived itself is not a board value
    pending = [a for a in approvals if a["state"] == "pending"]
    # The card names a decision the human can take now: a current request over a stale one, and the final
    # review over a commit prompt. Commit requests keep their own place and are never created for a card.
    current_pending = [a for a in pending if a["effective_state"] == "pending"]
    if current_pending:
        pending = [a for a in current_pending if a["action"] != "workflow_complete"] \
            + [a for a in current_pending if a["action"] == "workflow_complete"]
    # Card metadata describes actionable decisions only. Settled grants remain
    # in approvals/Inspect, so every card rendering path omits the redundant badge.
    decided = [a for a in approvals if a["state"] in ("changes_requested", "deferred")]
    approval_next = approval_gate = None
    current = _dict(ticket.get("approvals"))
    latest = {a["action"]: a["id"] for a in approvals}
    awaiting = [a for a in approvals if latest.get(a["action"]) == a["id"]
                and a["state"] == "approved" and a["action"] in EXECUTED_ACTIONS
                and _dict(current.get(a["action"])).get("request_id") == a["id"]
                and _dict(a.get("execution")).get("outcome") != "succeeded"]
    if awaiting:
        a = awaiting[-1]
        failed = _dict(a.get("execution")).get("outcome") == "failed"
        approval_next = ((f"Approved {a['action']} failed when executed; fix it, " if failed else
                          f"Execute approved {a['action']} now: ")
                         + f"{a['action']} exactly the bound content with ordinary tools, verify it, then record: "
                         f"nlh approval execute {a['task_id']} --request {a['id']} --action {a['action']} "
                         f"--binding {a['binding_token']} --succeeded --result-ref <ref> --evidence <path>")
        approval_gate = f"Execution pending: approved {a['action']} ({a['id']})"
    elif pending:
        a = pending[-1]
        if a["effective_state"] == "stale":
            approval_next = (f"Approval request {a['id']} is stale (the task or graph changed); reissue it with "
                             f"nlh approval request {a['task_id']} --action {a['action']}")
            approval_gate = "Approval stale — task or workflow changed; reissue the offer in Inspect"
        else:
            purpose = {
                "task_execute": "execution of this task",
                "workflow_complete": "workflow completion",
                "commit": "a commit",
                "merge": "a merge",
                "publish": "publication",
            }.get(a["action"], "the requested action")
            approval_next = f"Review the pending approval for {purpose} in Inspect; choose Approve, Request changes, or Defer."
            approval_gate = f"Approval pending — {purpose} requires your decision in Inspect"
    elif decided:
        a = decided[-1]
        note = _dict(a.get("decision")).get("note")
        if a["state"] == "changes_requested":
            approval_next = (f"Changes requested on {a['action']}" + (f": {note}" if note else "")
                             + "; address them, then reissue the approval request")
        elif a["state"] == "deferred":
            approval_next = f"{a['action']} deferred" + (f": {note}" if note else "") + "; reissue the request when ready"
        elif a["action"] in EXECUTED_ACTIONS:
            execution = _dict(a.get("execution"))
            approval_next = (f"{a['action']} executed and verified ({execution.get('result_ref')}); evidence "
                             f"recorded on request {a['id']}" if execution.get("outcome") == "succeeded" else
                             f"Approved {a['action']} only (request {a['id']}): the agent may now {a['action']} "
                             "the bound content with its ordinary tools; the record performed nothing")
    blocker = ticket.get("blocker")
    blocker_next = blocker.get("human_action") if isinstance(blocker, dict) else None
    plan = _dict(_dict(checkpoint).get("handoff")).get("plan")
    graph_next = None
    if graph is not None and task_graph is not None:
        graph_next = "Graph: " + task_graph.next_action(graph)
    later = [("blocker", blocker_next), ("blocker", _blocker_gate(blocker)),
             ("checkpoint", plan[0] if isinstance(plan, list) and plan else None), ("graph", graph_next)]
    if ticket.get("status") == "DONE":  # an old handoff or graph step is not a next action for a closed task
        later = [("status", "Nothing further: the task is DONE")]
    elif ticket.get("status") == CANCELLED:
        later = [("status", "Nothing further: the task is CANCELLED")]
    board_next, board_gate = board.get("next_action"), board.get("gate")
    review_next = review_gate = None
    if final_review:
        hold = _dict(_dict(ticket.get("lifecycle")).get("workflow_hold"))
        board_next = None if board_next == hold.get("next_action") else board_next
        board_gate = None if board_gate == hold.get("gate") else board_gate
        if not awaiting and not current_pending:  # an action to execute or a current decision comes first
            review_next, review_gate = final_review["next_action"], final_review["gate"]
    missing = is_placeholder if stage == "Next" else _is_unknown
    next_action = pick(("board", board_next), ("final_review", review_next), ("approval_request", approval_next), *later, missing=missing)
    gate = pick(("board", board_gate), ("final_review", review_gate), ("approval_request", approval_gate),
                ("blocker", _blocker_gate(blocker)),
                ("blocker", blocker.get("reason") if isinstance(blocker, dict) else None), missing=missing)
    return {
        "next_action": next_action,
        "gate": gate,
        "blocker": blocker_row(ticket, stage, gate, next_action),
        "owner": pick(("board", board.get("owner"))) if not _is_unknown(board.get("owner"))
        else {"value": "Unassigned", "source": "missing"},
        "approval": pending[-1]["effective_state"] if pending else (decided[-1]["state"] if decided else None),
        "approval_action": (pending or decided)[-1]["action"] if (pending or decided) else None,
    }


BLOCKER_NOT_RECORDED = "Blocker reason not recorded"
TEXT_ONLY_PROVENANCE = ("Recorded only as text in the board's Next action; no structured blocker, approval "
                        "request or decision is recorded")


def blocker_row(ticket: dict, stage: object, gate: dict, next_action: dict) -> dict:
    """The card's blocker/approval row: shown only when something blocks the task. Read only.

    A recorded gate, approval request or ticket blocker shows as recorded. A
    Blocked card with none, whose board Next action text says what it waits
    for, shows that text labelled as text only: prose is never turned into an
    approval request, decision or button. A Blocked card with neither says so.
    """
    # Retained stop metadata belongs to history after a terminal transition.
    if ticket.get("status") in ("DONE", CANCELLED):
        return {"shown": False, "value": None, "source": "none"}
    if gate["source"] != "unknown":
        return {"shown": True, **gate}
    blocked = stage == "Blocked" or ticket.get("status") == "BLOCKED"
    if not blocked or ticket.get("status") in ("DONE", CANCELLED):
        return {"shown": False, "value": None, "source": "none"}
    if next_action["source"] == "board":
        return {"shown": True, "value": next_action["value"], "source": "next_action_text",
                "provenance": TEXT_ONLY_PROVENANCE}
    return {"shown": True, "value": BLOCKER_NOT_RECORDED, "source": "missing"}


def _is_unknown(value: object) -> bool:
    return not isinstance(value, str) or not value.strip() or value.strip().lower() == UNKNOWN


class Board:
    def __init__(self, workflow_dir: Path, project_root: Path | None = None, *, runs_dir: Path | None = None,
                 board_root: Path | None = None):
        self.workflow = Path(workflow_dir)
        self.runs_dir = Path(runs_dir) if runs_dir is not None else None
        # The configured project root resolves project-relative evidence; legacy
        # callers keep the old default of the workflow directory's parent.
        self.project_root = Path(project_root) if project_root is not None else self.workflow.parent
        self.board_root = Path(board_root) if board_root is not None else self.project_root
        self.tickets = self.workflow / "tickets"
        self.lock_path = self.workflow / "tickets" / ".task-board.lock"

    def for_task(self, task_id: int, *, projects: dict | None = None):
        """A repository view of this same canonical board, without allocating another store."""
        from harmony import task_projects
        if getattr(self, "_project_task_id", None) == task_id:
            return self
        root = projects.get(task_id) if projects is not None else task_projects.repository(self, int(task_id))
        if root and Path(root).resolve() == self.project_root.resolve():
            root = self.project_root
        scoped = Board(self.workflow, Path(root) if root else self.board_root,
                       runs_dir=self.runs_dir, board_root=self.board_root)
        scoped._project_task_id = task_id
        return scoped

    # -- reading ---------------------------------------------------------

    def ticket_ids(self) -> list[int]:
        """Canonical integer tickets only.

        Other files (`12.closeout.json`, `12.notes.md`, `LEGACY-A.json`) are
        archives or legacy records: they are never cards and are never touched.
        """
        if not self.tickets.is_dir():
            return []
        found = []
        for path in self.tickets.iterdir():
            match = CANONICAL_TICKET.match(path.name)
            if match:
                found.append(int(match.group(1)))
        return sorted(found)

    def read_ticket(self, task_id: int) -> dict:
        path = self.tickets / f"{task_id}.json"
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise StoreError(f"Task #{task_id} does not exist", code=404) from None
        except json.JSONDecodeError as exc:
            raise StoreError(f"Task #{task_id} is not readable JSON: {exc}", code=500) from None
        if not isinstance(document, dict):
            raise StoreError(f"Task #{task_id} is not a ticket object", code=500)
        return document

    def graph(self, task_id: int) -> tuple[dict | None, str | None]:
        """The task's graph as task_graph validates it, or None and why not."""
        path = self.workflow / "graphs" / f"{task_id}.json"
        if not path.is_file():
            return None, "no task graph"
        if task_graph is None:
            return None, "the task graph library is unavailable"
        try:
            graph = json.loads(path.read_text(encoding="utf-8"))
            task_graph.validate(graph, str(task_id))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, task_graph.Refused) as exc:
            return None, f"task graph unreadable or invalid: {exc}"
        return graph, None

    def graph_raw(self, task_id: int) -> object:
        """The graph file's content as stored (for binding), or None when there is no graph."""
        path = self.workflow / "graphs" / f"{task_id}.json"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            return json.loads(data)
        except ValueError:
            return {"unreadable_sha256": hashlib.sha256(data).hexdigest()}

    def completion(self, task_id: int, ticket: dict) -> dict:
        graph, problem = self.graph(task_id)
        return completion_check(ticket, graph, problem)

    def _requests(self, task_id: int, ticket: dict) -> list:
        requests = ticket.get("approval_requests")
        if requests is None:
            return []
        if not isinstance(requests, list) or not all(isinstance(r, dict) for r in requests):
            raise StoreError(f"Task #{task_id}: its approval requests have an unsupported shape and are not "
                             "overwritten", code=409)
        return requests

    def approvals(self, task_id: int, ticket: dict, revision: int) -> list[dict]:
        """Every approval request on the ticket, with pending ones checked against the current binding."""
        try:
            requests = self._requests(task_id, ticket)
        except StoreError:
            return []
        graph_raw = self.graph_raw(task_id)
        return [_request_view(request, request.get("state") != "pending" or
                              self._request_holds(task_id, ticket, revision, graph_raw, request))
                for request in requests]

    def _served_fingerprint(self, task_id, ticket):
        from harmony import task_evidence, task_execution
        board = self.for_task(task_id)
        active = task_execution.Ledger(board.workflow, task_id).load().get("active")
        if active and active.get("state") == "awaiting_gate" and task_evidence.served_needed(active, ticket):
            proof, _ = task_evidence.served_proof(board, task_id, active)
            return proof["fingerprint"] if proof else None
        return None

    def _request_holds(self, task_id, ticket, revision, graph_raw, request):
        binding = request.get("binding")
        if not binding_holds(binding, ticket, revision, graph_raw, action=request.get("action")):
            return False
        if request.get("action") != "workflow_complete":
            return True
        try:
            return binding.get("served_fingerprint") == self._served_fingerprint(task_id, ticket)
        except StoreError:
            return False  # malformed execution evidence cannot authorize final review or break board reads

    def _checkpoint(self, task_id: int) -> dict | None:
        try:
            value = json.loads((self.workflow / "checkpoints" / f"{task_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def card(self, task_id: int) -> dict:
        self = self.for_task(task_id)
        ticket = self.read_ticket(task_id)
        board = _normalise_board(ticket.get("board"), ticket)
        graph, graph_problem = self.graph(task_id)
        check = completion_check(ticket, graph, graph_problem)
        approvals = self.approvals(task_id, ticket, board["revision"])
        relations = ticket.get("relations")
        blocker = ticket.get("blocker")
        summary = _dict(ticket.get("scope")).get("summary")
        details = summary.strip() if isinstance(summary, str) and summary.strip() else None
        lifecycle = _dict(ticket.get("lifecycle"))
        history = ticket.get("history")
        status = ticket.get("status") or UNKNOWN
        closure = None
        if status == "DONE":
            closure = closure_record(ticket)
        final_review = final_review_view(ticket, graph, graph_problem, approvals, self.graph_raw(task_id),
                                         archived=bool(board.get("archived")),
                                         release_hold=lambda: self.release_hold(task_id, ticket))
        if final_review and final_review["state"] == "automatic_pending":
            problems = final_review["problems"] + self._local_execution_problems(task_id, ticket, graph)
            if problems:
                final_review = {**final_review, "problems": list(dict.fromkeys(problems)),
                                "next_action": "Resolve before local completion: " + "; ".join(dict.fromkeys(problems))}
        out = {
            "id": task_id,
            "display": f"Task #{task_id}",
            # A board display title (set at intake) overrides the ticket title
            # for reading until the canonical title is edited.
            "title": board.get("display_title") or ticket.get("title") or UNKNOWN,
            "ticket_title": ticket.get("title") or UNKNOWN,
            "original_title": lifecycle.get("original_title"),
            "status": status,
            "updated_at": ticket.get("updated_at"),
            "scope_summary": details or UNKNOWN,
            # Canonical details (`scope.summary`); board notes are separate.
            "details": details,
            # The To Do card's one-line description, derived from the details by text rules; None when unsuitable.
            "description": card_description(board.get("display_title") or ticket.get("title"), details),
            # The explicit definition, its provenance and proposals awaiting human review.
            "definition": definition_view(ticket),
            "authorization_granted": bool(_dict(ticket.get("authorization")).get("granted")),
            "blocker_reason": blocker.get("reason") if isinstance(blocker, dict) else None,
            "closure": closure,
            "cancellation": cancellation_view(ticket),
            "origin": lifecycle.get("origin"),
            "origin_project": lifecycle.get("origin_project"),
            "history": history if isinstance(history, list) else [],
            "auto_done": check,
            "completion": completion_view(ticket, check),
            "approvals": approvals,
            "final_review": final_review,
            "relations": [r for r in relations if isinstance(r, dict)] if isinstance(relations, list) else [],
            "followed_up_by": [],
            "meta": card_meta(ticket, board, graph, approvals, self._checkpoint(task_id), final_review),
            "ticket_path": f".workflow/tickets/{task_id}.json",
            "source_refs": ticket.get("source_refs") or [],
            "board": board,
        }
        from harmony import task_branches
        out["local_checkpoint"] = task_branches.checkpoint_status(self, task_id)
        if out["completion"] and out["completion"].get("verified") and out["local_checkpoint"]:
            out["completion"]["label"] = out["local_checkpoint"]["label"]
            out["completion"]["successor_ready"] = out["local_checkpoint"]["ready"]
            if not out["local_checkpoint"]["ready"]:
                problems = task_branches.checkpoint_problems(self, task_id)
                if problems:
                    out["completion"].update(verified=False, label="Verification requires attention / checkpoint held",
                                             reasons=problems)
        # A decided request keeps saying what it authorized, from its stored decision, on every reload.
        for view in approvals:
            if view.get("state") in DECIDED_STATE.values():
                problem = None
                if view.get("state") == "approved" and view.get("action") in EXECUTED_ACTIONS:
                    grant = _dict(_dict(ticket.get("approvals")).get(view["action"]))
                    problem = ("a newer approval supersedes this request" if grant.get("request_id") != view["id"]
                               else approval_bound_problem(ticket, view["action"], grant, view, work_cycle(graph)))
                view["next_step"] = ("Historical approval: " + problem + ". It does not authorize current content."
                                     if problem else _next_step(task_id, view, out))
        return out

    def cards(self) -> list[dict]:
        """Every card, after the read path's one explicit completion sync per task."""
        from harmony import task_projects
        projects = task_projects.assignments(self)
        out = []
        for task_id in self.ticket_ids():
            scoped = self.for_task(task_id, projects=projects)
            scoped.sync_completion(task_id)
            out.append(scoped.card(task_id))
        # A follow-up is recorded on the later task only; the earlier one shows it read-only.
        by_id = {card["id"]: card for card in out}
        for card in out:
            for relation in card["relations"]:
                if relation.get("type") == "follow_up_of" and relation.get("task_id") in by_id:
                    by_id[relation["task_id"]]["followed_up_by"].append(card["id"])
        return out

    def single_card(self, task_id: int, *, read_only: bool = False) -> dict:
        """One card exactly as `cards()` shows it, reading only the other tickets' relations."""
        if not read_only:
            self.sync_completion(task_id)
        card = self.card(task_id)
        for other in self.ticket_ids():
            try:
                relations = self.read_ticket(other).get("relations")
            except StoreError:
                continue
            if isinstance(relations, list) and any(
                    isinstance(r, dict) and r.get("type") == "follow_up_of" and r.get("task_id") == task_id
                    for r in relations):
                card["followed_up_by"].append(other)
        return card

    # -- writing ---------------------------------------------------------

    def update(
        self,
        task_id: int,
        patch: dict,
        *,
        expected_revision: object,
        actor: str,
        now: str,
        system: dict | None = None,
        action: str = "edit",
        note: str | None = None,
        dry_run: bool = False,
        pending_checkpoint: str | None = None,
    ) -> dict:
        """Apply a board and lifecycle patch under lock, rejecting a stale edit.

        `expected_revision` is required: without it two editors would silently
        overwrite each other. Pass the revision the editor loaded.

        `action` is `edit`, `done` (manual closure), `reopen`, `archive` or
        `restore`. Every check runs on a copy before the single atomic write,
        so a refusal changes nothing.

        `system` carries fields the creation path owns (`SYSTEM_FIELDS`). They are
        never reachable from a client payload, because `clean_patch` refuses them.
        """
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
            raise StoreError("expected_revision (an integer) is required so stale edits are not lost")
        if action == "done":
            raise StoreError(MANUAL_DONE_RETIRED, code=409)
        if action not in ("edit", "complete_work", "reopen", "archive", "restore", "project_assignment"):
            raise StoreError(f"unknown lifecycle action {action!r}")
        if action == "project_assignment" and (set(patch) != {"project_assignment"} or system):
            raise StoreError("Project assignment changes only the task's repository")
        for field in system or {}:
            if field not in SYSTEM_FIELDS:
                raise StoreError(f"{field} is not a system field")
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            board = _normalise_board(ticket.get("board"), ticket)
            if board["revision"] != expected_revision:
                raise StaleEdit(task_id, expected_revision, board["revision"])
            if action == "project_assignment" and board.get("project_assignment") == patch["project_assignment"]:
                return self.card(task_id)
            if action == "project_assignment":
                from harmony import task_execution
                ledger = task_execution.Ledger(self.workflow, task_id).load()
                if ledger.get("active") or ledger.get("history") or ledger.get("branch"):
                    raise StoreError("This task has managed execution history. Keep its repository and create a new task for another project", code=409)
            if action == "complete_work":
                note = _clean_text(note, "completion summary", limit=500)
                if not note:
                    raise StoreError("a completion summary is required")
                if ticket.get("status") == "DONE":
                    return self.card(task_id)
                graph, problem = self.graph(task_id)
                check = completion_check(ticket, graph, problem)
                graph_path = self.workflow / "graphs" / f"{task_id}.json"
                reasons = reported_completion_reasons(ticket, check["reasons"])
                if local_completion_recorded(ticket, graph):
                    reasons += self._local_execution_problems(task_id, ticket, graph)
                latest_requests = {(request.get("action"), request.get("gate_id")): request
                                   for request in self._requests(task_id, ticket)}
                has_graph = graph_path.exists() or graph_path.is_symlink() or ticket.get("graph") is not None
                pending = [request for request in latest_requests.values() if request.get("state") != "approved"]
                if not has_graph and any(request.get("action") == "task_execute" for request in pending):
                    from harmony import task_execution
                    # An unused managed Start offer is not acceptance of work completed directly.
                    # Preserve it verbatim: closing grants no execution and never launches its workflow.
                    ledger = task_execution.Ledger(self.workflow, task_id).load()
                    if not ledger.get("active") and task_execution._worker_gone(self.workflow, task_id):
                        pending = [request for request in pending if request.get("action") != "task_execute"]
                if pending:
                    reasons = [*reasons, "human approval requests remain unresolved"]
                if not has_graph:
                    # Simple intake cards can be closed administratively after
                    # reported work. That never fabricates a graph, authorization
                    # or verified completion; all declared gates still apply.
                    reasons = [reason for reason in reasons if reason not in (
                        "no task graph", "execution authorization is not explicitly granted on the ticket")]
                if dry_run and pending_checkpoint:
                    reasons = [reason for reason in reasons if not reason.startswith(
                        f"approved commit ({pending_checkpoint}) has no verified successful execution recorded;")]
                if reasons:
                    raise StoreError("Task cannot complete: " + "; ".join(reasons), code=409)
            document = self._apply(task_id, ticket, board, dict(patch), action=action, actor=actor, now=now,
                                   note=note, system=system or {}, revision=expected_revision + 1)
            if not dry_run:
                _replace_atomically(self.tickets / f"{task_id}.json", document)
        return self.card(task_id)

    def close(self, task_id: int, *, expected_revision: object, actor: str, now: str,
              note: str | None = None) -> dict:
        """Retired Mark Done: always refused, so no caller can manufacture a completion."""
        raise StoreError(MANUAL_DONE_RETIRED, code=409)

    def complete_work(self, task_id: int, *, expected_revision: object, actor: str, now: str,
                      note: str | None = None) -> dict:
        """Codex-reported completion, guarded by declared gates under lock."""
        self = self.for_task(task_id)
        from harmony import task_branches, task_execution
        rec = task_branches.record(self, task_id)
        if rec and rec.get("mode") == "direct" and rec.get("intent"):
            # Check declared completion gates and the caller's revision before touching Git.
            self.update(task_id, {}, expected_revision=expected_revision, actor=actor, now=now,
                        action="complete_work", note=note, dry_run=True,
                        pending_checkpoint=rec["intent"].get("request_id"))
            before = self.read_ticket(task_id)
            task_branches.perform_checkpoint(self, task_execution.load_config(Path(self.project_root)),
                                             task_id, actor=actor, now=now,
                                             live=task_execution.live_runs(self.runs_dir or Path(self.project_root) / ".direct-runs"))
            after = self.read_ticket(task_id)
            added = after.get("history", [])[len(before.get("history", [])):]
            # Advance only over this operation's own execution record; concurrent edits remain stale.
            if all((row.get("action") == "approval_execution" and row.get("by") == actor
                    and row.get("request_id") == rec["intent"].get("request_id"))
                   or (row.get("action") == "auto_close" and row.get("by") == SYNC_ACTOR)
                   for row in added):
                expected_revision += len(added)
        return self.update(task_id, {}, expected_revision=expected_revision, actor=actor, now=now,
                           action="complete_work", note=note)

    def reopen(self, task_id: int, *, expected_revision: object, actor: str, now: str,
               status: str | None = None) -> dict:
        """Reopen a DONE or CANCELLED task to BACKLOG or READY in To Do (Next).

        Nothing is granted, launched or deleted: the closure or cancellation
        stays in the lifecycle record and the history, and the graph is untouched.
        """
        if status is not None and status not in REOPEN_STATUSES:
            raise StoreError("a DONE or CANCELLED task reopens to BACKLOG or READY only")
        return self.update(task_id, {"status": status} if status else {}, expected_revision=expected_revision,
                           actor=actor, now=now, action="reopen")

    def archive(self, task_id: int, *, expected_revision: object, actor: str, now: str) -> dict:
        """Hide a DONE task in Archived. Visibility only: id, path, history, graph and approvals stay."""
        return self.update(task_id, {}, expected_revision=expected_revision, actor=actor, now=now, action="archive")

    def restore(self, task_id: int, *, expected_revision: object, actor: str, now: str) -> dict:
        """Show an archived task on the board again; nothing else changes."""
        return self.update(task_id, {}, expected_revision=expected_revision, actor=actor, now=now, action="restore")

    def archive_many(self, items: object, *, actor: str, now: str) -> list[dict]:
        """Archive several DONE tasks, all or none.

        `items` is `[{"id": n, "expected_revision": r}, ...]`. Under one lock
        every task is read and checked (exists, DONE, not archived, revision
        current) before anything is written; one refusal writes nothing. A
        write failure part way puts back the tickets already written.
        """
        if not isinstance(items, list) or not items:
            raise StoreError("tasks must be a non-empty list of {id, expected_revision}")
        if len(items) > 500:
            raise StoreError("at most 500 tasks can be archived at once")
        wanted = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {"id", "expected_revision"}:
                raise StoreError("each task is {id, expected_revision}")
            revision = item.get("expected_revision")
            if not isinstance(revision, int) or isinstance(revision, bool):
                raise StoreError("expected_revision (an integer) is required for every task")
            wanted.append((parse_task_id(item.get("id")), revision))
        if len({task_id for task_id, _ in wanted}) != len(wanted):
            raise StoreError("a task is named more than once")
        with _Lock(self.lock_path):
            planned = []
            for task_id, expected in wanted:
                ticket = self.read_ticket(task_id)
                board = _normalise_board(ticket.get("board"), ticket)
                if board["revision"] != expected:
                    raise StaleEdit(task_id, expected, board["revision"])
                planned.append((task_id, ticket, self._apply(task_id, ticket, board, {}, action="archive",
                                                             actor=actor, now=now, note=None, system={},
                                                             revision=expected + 1)))
            written = []
            try:
                for task_id, ticket, document in planned:
                    _replace_atomically(self.tickets / f"{task_id}.json", document)
                    written.append((task_id, ticket))
            except BaseException:
                for task_id, ticket in written:
                    _replace_atomically(self.tickets / f"{task_id}.json", ticket)
                raise
        return [self.card(task_id) for task_id, _ in wanted]

    def _apply(self, task_id: int, ticket: dict, board: dict, patch: dict, *, action: str, actor: str,
               now: str, note: str | None, system: dict, revision: int) -> dict:
        """The new ticket document for one write, or a refusal. Nothing is written here."""
        doc = copy.deepcopy(ticket)
        board = copy.deepcopy(board)
        lifecycle_patch = {field: patch.pop(field) for field in LIFECYCLE_FIELDS if field in patch}
        if action in ("done", "complete_work"):
            lifecycle_patch["status"] = "DONE"
        elif action == "reopen":
            lifecycle_patch.setdefault("status", reopen_status(doc))

        life = doc.get("lifecycle")
        life = {} if life is None else life
        history = doc.get("history")
        history = [] if history is None else history
        if lifecycle_patch:
            if not isinstance(life, dict):
                raise StoreError(f"Task #{task_id}: its lifecycle record has an unsupported shape and is "
                                 "not overwritten", code=409)
            if not isinstance(history, list):
                raise StoreError(f"Task #{task_id}: its history has an unsupported shape and is not "
                                 "overwritten", code=409)

        old_status = doc.get("status")
        new_status = lifecycle_patch.get("status", old_status)
        terminal = ("DONE", CANCELLED)
        if action == "edit" and new_status != old_status and (new_status in terminal or old_status in terminal):
            raise StoreError(MANUAL_DONE_RETIRED if new_status == "DONE" else
                             f"Task #{task_id} is {old_status}; only Reopen changes its status" if old_status in terminal
                             else "CANCELLED is set only by Cancel", code=409)
        pending_cancel = cancellation(doc)
        if (pending_cancel is not None and pending_cancel["state"] == "requested"
                and (action not in ("edit", "project_assignment") or new_status != old_status
                     or patch.get("stage") not in (None, board.get("stage")))):
            raise StoreError(f"Task #{task_id} has a pending cancellation; its status, lane and lifecycle stay as "
                             "they are until the cancellation is final", code=409)
        if old_status == CANCELLED and action == "edit" and patch.get("stage") not in (None, board.get("stage")):
            raise StoreError(f"Task #{task_id} is CANCELLED; only Reopen brings it back to the board", code=409)
        closing = new_status == "DONE" and old_status != "DONE"
        reopening = old_status in terminal and new_status not in terminal
        if action == "reopen" and not reopening:
            raise StoreError(f"Task #{task_id} is not DONE or CANCELLED; there is nothing to reopen", code=409)
        if reopening and new_status not in REOPEN_STATUSES:
            raise StoreError("a DONE or CANCELLED task reopens to BACKLOG or READY only")
        archived = board.get("archived") is True
        if action == "archive":
            if old_status != "DONE":
                raise StoreError(f"Task #{task_id} is not DONE; only a completed task can be archived", code=409)
            if archived:
                raise StoreError(f"Task #{task_id} is already archived", code=409)
            patch["archived"] = True
        elif action == "restore":
            if old_status == CANCELLED:
                raise StoreError(f"Task #{task_id} is CANCELLED and stays archived; Reopen it explicitly to bring "
                                 "it back", code=409)
            if not archived:
                raise StoreError(f"Task #{task_id} is not archived; there is nothing to restore", code=409)
            patch["archived"] = False

        # The lane never contradicts the canonical status, and a move is never a closure.
        requested = patch.get("stage")
        if new_status == "DONE":
            if requested not in (None, "Done"):
                raise StoreError(f"Task #{task_id} is DONE, so it stays in Done; Reopen it first", code=409)
            patch["stage"] = "Done"
        elif requested == "Done":
            raise StoreError("Done is a completion, not a move: a task reaches Done only through gated "
                             "completion. Moving a card is never a review or an approval.", code=409)
        elif reopening:
            # Reopen returns the card to To Do, visible again (an archived Done or a Cancelled task
            # alike); its closure, archive and cancellation history stay. It never launches anything.
            patch["stage"] = "Next"
            if board.get("archived") is True:
                patch["archived"] = False

        changes: dict = {}
        if "title" in lifecycle_patch:
            title = lifecycle_patch["title"]
            if title != doc.get("title"):
                life.setdefault("original_title", doc.get("title"))
                changes["title"] = {"from": doc.get("title"), "to": title}
                doc["title"] = title
            if board.get("display_title"):
                # The card label follows the edited canonical title from now on.
                changes["board.display_title"] = {"from": board["display_title"], "to": None}
                patch["display_title"] = None
        if "details" in lifecycle_patch:
            scope = doc.get("scope")
            if scope is not None and not isinstance(scope, dict):
                raise StoreError(f"Task #{task_id}: its scope has an unsupported shape; details are not "
                                 "overwritten", code=409)
            scope = dict(scope or {})
            old, new = scope.get("summary"), lifecycle_patch["details"] or None
            if new != old:
                if new is None:
                    scope.pop("summary", None)
                else:
                    scope["summary"] = new
                doc["scope"] = scope
                changes["details"] = {"from": old, "to": new}
        if new_status != old_status:
            changes["status"] = {"from": old_status, "to": new_status}
            doc["status"] = new_status
        if closing:
            codex_completion = action == "complete_work"
            life["closure"] = {"kind": "codex" if codex_completion else "manual",
                               "label": "Completed by Codex" if codex_completion else MANUAL_CLOSURE,
                               "at": now, "by": actor,
                               "previous_status": old_status, "note": note or None}
        if reopening and old_status == CANCELLED:
            # The stored final record as it was (doc's status is already the reopened one here).
            previous = {**_dict(life.get("cancellation")), "state": "cancelled"}
            changes["cancellation"] = {"from": previous, "to": None}
            earlier = life.get("previous_cancellations")
            life["previous_cancellations"] = (earlier if isinstance(earlier, list) else []) + [
                {**previous, "reopened_at": now, "reopened_by": actor}]
            life["cancellation"] = None
            life["reopened"] = {"at": now, "by": actor, "status": new_status, "from": CANCELLED}
        elif reopening:
            previous = life.get("closure")
            changes["closure"] = {"from": previous if isinstance(previous, dict) else
                                  {"kind": "recorded", "label": RECORDED_CLOSURE}, "to": None}
            life["closure"] = None
            life["reopened"] = {"at": now, "by": actor, "status": new_status}
            # A graph that is complete now has been seen; only a new completion cycle may close again.
            cycle = finished_cycle(self.graph(task_id)[0])
            if cycle is not None:
                life["suppressed_cycle"] = cycle

        board_fields = sorted(field for field, value in patch.items() if board.get(field) != value)
        board.update(patch)
        board.update(system)
        board["board_version"] = BOARD_VERSION
        board["derived"] = False
        board["revision"] = revision
        board["updated_at"] = now
        board["updated_by"] = actor
        doc["board"] = board
        if changes:
            doc["lifecycle"] = life
            doc["updated_at"] = now
        if (changes or board_fields) and isinstance(history, list):
            entry = {"at": now, "by": actor,
                     "action": ("codex_complete" if action == "complete_work" else "manual_close") if closing else "reopen" if reopening
                     else action if action in ("archive", "restore", "project_assignment") else "edit",
                     "revision": revision}
            if changes:
                entry["changes"] = changes
            if board_fields:
                entry["board_fields"] = board_fields
            doc["history"] = history + [entry]
        return doc

    def create(self, fields: dict, *, actor: str, now: str) -> dict:
        """A new manual task in BACKLOG under the next never-used numeric id.

        Under the board lock; the id is above every id seen in tickets (archives
        included), graphs and checkpoints, and the file is created exclusively,
        so an existing ticket is never replaced and an id is never reused.
        """
        with _Lock(self.lock_path):
            task_id = self._create_locked(fields, actor=actor, now=now, origin_project=self.project_root.resolve())
        return self.card(task_id)

    def _create_locked(self, fields: dict, *, actor: str, now: str, work_source: dict | None = None,
                       origin_project: Path | None = None) -> int:
        self.tickets.mkdir(parents=True, exist_ok=True)
        task_id = max(self._used_ids(), default=0) + 1
        for _ in range(1000):
            ticket = manual_ticket(task_id, fields, actor=actor, now=now)
            if origin_project is not None:
                ticket["lifecycle"]["origin_project"] = str(origin_project)
            if work_source is not None:
                ticket["lifecycle"]["work_sources"] = [work_source]
            try:
                _create_exclusively(self.tickets / f"{task_id}.json", ticket)
            except FileExistsError:
                task_id += 1
                continue
            # The ticket exists from here on: a checkpoint failure reports it, never allocates another.
            self.ensure_checkpoint(task_id)
            return task_id
        raise StoreError("no free task id could be reserved", code=500)

    # -- checkpoints (task_checkpoint.py; lock order board -> checkpoint) -

    def _checkpoints(self):
        if task_graph is None:  # pragma: no cover - packaging error
            raise StoreError("the task checkpoint library is unavailable", code=500)
        return task_graph.tc, task_graph.tc.Store(self.project_root, self.workflow, None)

    def ensure_checkpoint(self, task_id: int) -> bool:
        """A minimal all-unknown checkpoint when the task has none; an existing file is never touched."""
        tc, cstore = self._checkpoints()
        try:
            return tc.ensure(cstore, str(task_id))
        except (tc.Refused, OSError) as exc:
            raise StoreError(f"Task #{task_id} exists and is kept, but its checkpoint could not be initialized: "
                             f"{exc}. Continue with task_id {task_id} (starting it again retries); "
                             "do not create another task.", code=500) from None

    def checkpoint_context(self, task_id: object) -> dict:
        """The shared compact continuation view (task_checkpoint.compact_context). Writes nothing."""
        task_id = parse_task_id(task_id)
        self = self.for_task(task_id)
        card = self.card(task_id)
        board = card["board"]
        live = {"stage": board.get("stage"), "gate": board.get("gate"), "next_action": board.get("next_action"),
                "blocker_reason": card.get("blocker_reason"), "archived": board.get("archived"),
                "intake_notice": board.get("intake_notice"),
                "approvals": [{k: a.get(k) for k in ("id", "action", "gate_id", "effective_state")}
                              for a in card["approvals"]]}
        tc, cstore = self._checkpoints()
        try:
            return tc.compact_context(cstore, str(task_id), live)
        except tc.Refused as exc:
            raise StoreError(f"Task #{task_id}: checkpoint unreadable, refused and left as is: {exc}", code=409) from None

    def deliver_checkpoint(self, task_id: object, *, known_context_version: object = None,
                           force: object = False) -> dict:
        tc, _ = self._checkpoints()
        try:
            tc.check_known_version(known_context_version)
            return tc.deliver(self.checkpoint_context(task_id), known_context_version, force)
        except tc.Refused as exc:
            raise StoreError(str(exc)) from None

    def update_checkpoint(self, task_id: object, handoff: object, *, expected_revision: object,
                          reset: object = False) -> dict:
        """One revision-checked handoff write. The ticket, board, gates and graph are not touched.

        A write that records changes, failed approaches or verified results without naming their code revision is
        tied to the checkout as it is now (the content fingerprint validation evidence uses), or to an unknown one
        when that cannot be established; a write of other fields carries the earlier revision over with them. Such a
        write that would carry earlier results it omits over to a different revision is refused, nothing written:
        they hold for the revision they were recorded at, so the write restates or drops them ([]), names the
        revision itself, or resets."""
        task_id = parse_task_id(task_id)
        self = self.for_task(task_id)
        self.read_ticket(task_id)  # 404 for an unknown task
        if type(reset) is not bool:
            raise StoreError("reset must be a boolean")
        tc, cstore = self._checkpoints()
        results = ("changes", "failed_approaches", "verified")
        if isinstance(handoff, dict) and "code_revision" not in handoff and any(handoff.get(k) for k in results):
            from harmony import task_evidence  # noqa: PLC0415 - the execution layer only when results are recorded
            fingerprint = task_evidence.FINGERPRINT(Path(self.project_root))
            revision = f"checkout {fingerprint}" if fingerprint else None
            try:
                previous = None if reset else cstore.load_checkpoint(str(task_id))
            except (tc.Refused, OSError, ValueError):
                previous = None  # unreadable: the update itself refuses it
            # Only the checkpoint this write replaces; a newer one makes the update itself refuse it as stale.
            prior = ((previous or {}).get("handoff") or {}) \
                if previous and tc.checkpoint_revision(previous) == expected_revision else {}
            retained = [k for k in results if k not in handoff and prior.get(k)]
            if retained and prior.get("code_revision") != revision:
                raise StoreError(
                    f"Task #{task_id}: checkpoint update refused, nothing written: the retained "
                    f"{', '.join(retained)} hold for {prior.get('code_revision') or 'an unknown code revision'}, "
                    f"not {revision or 'an unknown code revision'}; restate them for this checkout, drop them "
                    "([]), name code_revision explicitly, or reset", code=409)
            handoff = {**handoff, "code_revision": revision}
        try:
            checkpoint = tc.update(cstore, str(task_id), handoff, no_ticket=False, reset=reset,
                                   expected_revision=expected_revision)
        except tc.StaleRevision as exc:
            error = StoreError(f"Task #{task_id}: {exc}", code=409)
            error.stored_revision = exc.actual
            raise error from None
        except (tc.Refused, OSError) as exc:
            raise StoreError(f"Task #{task_id}: checkpoint update refused, nothing written: {exc}") from None
        return {"task_id": task_id, "revision": checkpoint["revision"],
                "context_version": self.checkpoint_context(task_id)["context_version"]}

    def start_work(self, fields: dict, *, source: str, external_id: str | None,
                   task_id: int | None, actor: str, now: str) -> tuple[dict, bool]:
        """Create or reuse an intake card without granting execution permission.

        Identity is scoped to this store and an explicit source/id pair, never
        a title match. Lookup and allocation share the board lock so concurrent
        starts cannot create duplicate cards. Identity lives on the ticket,
        including after archive, rather than in a second task database.
        """
        if source not in ("codex", "terminal"):
            raise StoreError("source must be codex or terminal")
        if external_id is not None:
            if not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 500:
                raise StoreError("external id must be non-empty and at most 500 characters")
            if any(ord(c) < 32 or ord(c) == 127 for c in external_id):
                raise StoreError("external id must not contain control characters")
        identity = {"source": source, "external_id": external_id} if external_id is not None else None
        if task_id is not None:
            task_id = parse_task_id(task_id)
        # The explicit definition is validated before anything is read or written, created or reused.
        stated = clean_definition({k: fields.get(k) for k in INTAKE_DEFINITION_FIELDS}) \
            if isinstance(fields, dict) else {}
        created = False
        with _Lock(self.lock_path):
            matches = []
            if identity is not None:
                for candidate in self.ticket_ids():
                    ticket = self.read_ticket(candidate)
                    lifecycle = ticket.get("lifecycle") or {}
                    sources = lifecycle.get("work_sources", []) if isinstance(lifecycle, dict) else None
                    if not isinstance(sources, list):
                        raise StoreError(f"Task #{candidate} has invalid work_sources")
                    if identity in sources:
                        matches.append(candidate)
                if len(matches) > 1:
                    raise StoreError("external identity belongs to multiple tasks; repair the tickets first")
                if matches and task_id is not None and task_id != matches[0]:
                    raise StoreError(f"external identity already belongs to Task #{matches[0]}")
            if task_id is None and matches:
                task_id = matches[0]
            if task_id is None:
                fields = clean_intake(fields)
                task_id = self._create_locked(fields, actor=actor, now=now, work_source=identity)
                created = True
            else:
                ticket = self.read_ticket(task_id)
                # Intake never rewrites an existing definition; a repeat of the identical one is inert.
                differs = [key for key, value in stated.items() if ticket.get(key) != value]
                if differs:
                    raise StoreError(f"Task #{task_id} already exists and intake never changes its definition "
                                     f"({', '.join(differs)} differ): " + PREPARATION_REMEDY, code=409)
                if identity is not None and not matches:
                    lifecycle = ticket.setdefault("lifecycle", {})
                    if not isinstance(lifecycle, dict) or not isinstance(lifecycle.get("work_sources", []), list):
                        raise StoreError(f"Task #{task_id} has invalid work_sources")
                    lifecycle.setdefault("work_sources", []).append(identity)
                    board = _normalise_board(ticket.get("board"), ticket)
                    board.update(revision=board["revision"] + 1, updated_at=now, updated_by=actor)
                    ticket["board"] = board
                    ticket["updated_at"] = now
                    history = ticket.get("history", [])
                    if not isinstance(history, list):
                        raise StoreError(f"Task #{task_id} has invalid history")
                    ticket["history"] = history + [{"at": now, "by": actor, "action": "work_link",
                                                    "revision": board["revision"], "work_source": identity}]
                    _replace_atomically(self.tickets / f"{task_id}.json", ticket)
                # A legacy task gains a minimal checkpoint once; an existing one is left byte-for-byte.
                self.ensure_checkpoint(task_id)
        return self.card(task_id), created

    def _used_ids(self) -> set[int]:
        used = set()
        for directory in (self.tickets, self.workflow / "graphs", self.workflow / "checkpoints"):
            if directory.is_dir():
                for path in directory.iterdir():
                    match = TASK_ID_PREFIX.match(path.name)
                    if match:
                        used.add(int(match.group(1)))
        return used

    def release_hold(self, task_id: int, ticket: dict) -> str | None:
        """Why the execution layer still holds this task's final review, or None. Reads only.

        A reviewed served UI change whose approval covered local delivery is offered, and its release approved, only
        once the exact reviewed version is proved to run locally (harmony/task_evidence.py). Every final-review path
        -- the automatic offer, a requested gate and the decision itself -- asks this same question.
        """
        self = self.for_task(task_id)
        from harmony import task_evidence  # noqa: PLC0415 - the execution layer only when a release is judged
        return task_evidence.release_hold(self, task_id, ticket)

    def sync_completion(self, task_id: int, *, now: str | None = None) -> bool:
        """Close a task its graph positively completed. True when it wrote.

        The one explicit synchronisation, made on the board's read path: a
        cheap check first, then the same check again under the lock before
        writing. It only ever moves a task to DONE -- never out of it, so a
        manual closure is never undone -- and records the completion cycle,
        so a human reopen is not closed again until the graph completes anew.
        The verified local gate is settled first when no explicit human acceptance
        is required. No human grant/review is written and nothing is started.
        """
        self = self.for_task(task_id)
        try:
            if self.read_ticket(task_id).get("status") == "DONE":
                return False
            self._complete_verified_local(task_id, now=now)
            if not self.completion(task_id, self.read_ticket(task_id))["eligible"]:
                return False
            with _Lock(self.lock_path):
                ticket = self.read_ticket(task_id)
                check = self.completion(task_id, ticket)
                graph, _ = self.graph(task_id)
                # The local gate may have been written before a crash. Recheck
                # current execution/validation proof before the ticket write too.
                if local_completion_recorded(ticket, graph) and self._local_execution_problems(task_id, ticket, graph):
                    return False
                life = ticket.get("lifecycle")
                life = {} if life is None else copy.deepcopy(life)
                history = ticket.get("history")
                history = [] if history is None else history
                if not check["eligible"] or not isinstance(life, dict) or not isinstance(history, list):
                    return False
                board = _normalise_board(ticket.get("board"), ticket)
                stamp = now or utc_now()
                revision = board["revision"] + 1
                previous = ticket.get("status")
                life["closure"] = {"kind": "automatic", "label": AUTOMATIC_CLOSURE, "at": stamp, "by": SYNC_ACTOR,
                                   "previous_status": previous, "cycle": check["cycle"],
                                   "graph_revision": check["graph_revision"]}
                life["auto_done_cycle"] = check["cycle"]
                board.update(stage="Done", board_version=BOARD_VERSION, derived=False, revision=revision,
                             updated_at=stamp, updated_by=SYNC_ACTOR)
                doc = copy.deepcopy(ticket)
                doc.update(status="DONE", updated_at=stamp, lifecycle=life, board=board)
                doc["history"] = list(history) + [{
                    "at": stamp, "by": SYNC_ACTOR, "action": "auto_close", "revision": revision,
                    "changes": {"status": {"from": previous, "to": "DONE"}}, "cycle": check["cycle"]}]
                _replace_atomically(self.tickets / f"{task_id}.json", doc)
                return True
        except (StoreError, OSError):
            return False

    def _complete_verified_local(self, task_id: int, *, now: str | None = None) -> bool:
        """Settle the existing local gate without manufacturing a human approval.

        Lock order is board -> graph. A crash after the graph write is recovered
        by sync_completion's normal idempotent closure on its next call.
        No dispatch, provider call or authorization change occurs here.
        """
        from harmony import task_execution as te, task_evidence
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            if ticket.get("status") in ("DONE", CANCELLED) or human_acceptance_required(ticket):
                return False
            gs = te._graphs(self)
            with gs.locked(str(task_id)):
                graph, problem = self.graph(task_id)
                if not graph or problem:
                    return False
                release = next((n for n in graph["nodes"] if n["type"] == "release"), None)
                if not release or release["state"] != "pending":
                    return False
                # Use the same authorization, review, criteria/gates and delivery
                # prerequisites as an actual final acceptance, plus execution safety.
                if approval_problems("workflow_complete", release["id"], ticket, graph, problem,
                                     release_hold=lambda: self.release_hold(task_id, ticket)):
                    return False
                if _gate_problems(ticket, graph):
                    return False
                if self._local_execution_problems(task_id, ticket, graph):
                    return False
                reviews = [n for n in graph["nodes"] if n["type"] == "review" and n.get("outcome") == "pass"]
                task_graph.apply(graph, "start", release["id"], ticket=ticket, reason=AUTO_LOCAL_COMPLETION)
                task_graph.apply(graph, "complete", release["id"], evidence=reviews[-1]["evidence_refs"],
                                 reason=AUTO_LOCAL_COMPLETION)
                release["reason"] = AUTO_LOCAL_COMPLETION
                graph["revision"] += 2
                graph["updated_at"] = now or utc_now()
                task_graph.validate(graph, str(task_id))
                gs.write(graph)
                return True

    def _local_execution_problems(self, task_id: int, ticket: dict, graph: dict) -> list[str]:
        """Fresh proof at both local-gate and ticket-close boundaries; no writes.

        Use the configured execution recorder directory. Guessing a default or
        trusting an earlier ledger state cannot establish that a run is settled.
        """
        self = self.for_task(task_id)
        from harmony import task_execution as te, task_evidence, task_cancellation
        ledger = te.Ledger(self.workflow, task_id).load()
        active = ledger.get("active")
        if active and active.get("state") != "awaiting_gate":
            return [f"workflow {active.get('workflow_id')} is {active.get('state')}; reconcile its stopped or uncertain ownership first"]
        if not te._worker_gone(self.workflow, task_id):
            return ["the worker or recorder still holds its execution lock; wait for it to finish"]
        row = active or next((r for r in reversed(ledger.get("history") or [])
                             if r.get("outcome") == "completed" and r.get("graph_created_at") == graph.get("created_at")), None)
        if not row:
            return []  # a direct graph handoff has no managed provider run to certify
        if row.get("graph_created_at") != graph.get("created_at"):
            return ["the execution belongs to another graph cycle"]
        proof = task_cancellation.strict_proof(self.runs_dir)(task_id, task_cancellation._run_ids(ledger))
        problems = list(proof["problems"]) + task_cancellation._attempt_reasons(row, task_id, proof["runs_dir"])
        activity = te.task_activity(proof["live"], task_id)
        if activity:
            problems.append(te._activity_problem(activity))
        problems += te._consent_problems(ticket, row)
        plan = row.get("evidence_plan")
        if not plan and te.active_validation(row.get("settings") or {}):
            problems.append("the required validation evidence plan is missing")
        if plan:
            if plan.get("gaps") or task_evidence.still_to_create(plan):
                problems.append("the validation plan is incomplete or outdated; collect current required proof")
            elif task_evidence.plan_outdated(plan, row.get("settings")):
                problems.append(task_evidence.outdated_plan_hold(task_id))
            records = task_evidence.account(plan, ledger.get("validation_evidence") or {},
                lambda: task_evidence.FINGERPRINT(self.project_root),
                lambda: task_evidence.RUNTIME(self.project_root, row["settings"]),
                project_root=self.project_root, settings=row["settings"])
            problems += [f"validation {r['id']} is {r['state']}: {r['why']}" for r in records if r["state"] != "passed"]
        hold = self.release_hold(task_id, ticket)
        if hold and hold not in problems:
            problems.append(hold)
        if task_evidence.served_needed(row, ticket):
            proof, why = task_evidence.served_proof(self, task_id, row)
            if proof is None:
                problems.append("required local activation/runtime proof is missing or stale: " + str(why))
        return problems

    def sync_activity(self, task_id: object, run: dict, *, now: str | None = None) -> bool:
        """Move a directly tracked task with a confirmed running recorder to In Progress.

        `run` is a `run_observability.live_runs` entry; only one whose
        `active.confirmed` proof holds and that names this task counts. The
        canonical status becomes an active one (BACKLOG/READY -> by role,
        else kept) and the lane In Progress, once per run, unless the task is
        DONE, unauthorized, blocked, held in Blocked or waiting on a
        pending approval (`activity_hold`). Checked again under the lock.
        Nothing closes, grants or starts anything here.
        """
        from harmony import task_execution
        try:
            task_id = parse_task_id(task_id)
            ledger = task_execution.Ledger(self.workflow, task_id)
            if ledger.path.exists() and ledger.load().get('active') is not None:
                return False  # Managed placement is derived from this claim and its recorder.
            ticket = self.read_ticket(task_id)
            if activity_hold(ticket, _normalise_board(ticket.get("board"), ticket), run):
                return False
            with _Lock(self.lock_path):
                if ledger.path.exists() and ledger.load().get('active') is not None:
                    return False
                ticket = self.read_ticket(task_id)
                board = _normalise_board(ticket.get("board"), ticket)
                life = ticket.get("lifecycle")
                life = {} if life is None else copy.deepcopy(life)
                history = ticket.get("history")
                history = [] if history is None else history
                if (activity_hold(ticket, board, run) or not isinstance(life, dict)
                        or not isinstance(history, list)):
                    return False
                stamp = now or utc_now()
                revision = board["revision"] + 1
                old = ticket.get("status")
                new = old if old in ACTIVE_STATUSES else ACTIVITY_STATUS.get(run.get("role"), "IMPLEMENTING")
                changes = {"status": {"from": old, "to": new}} if new != old else {}
                fields = ["stage"] if board.get("stage") != "In Progress" else []
                life["activity_run"] = {"run_id": run["run_id"], "role": run.get("role"), "at": stamp}
                board.update(stage="In Progress", board_version=BOARD_VERSION, derived=False, revision=revision,
                             updated_at=stamp, updated_by=ACTIVITY_ACTOR)
                doc = copy.deepcopy(ticket)
                doc.update(status=new, updated_at=stamp, lifecycle=life, board=board)
                entry = {"at": stamp, "by": ACTIVITY_ACTOR, "action": "activity_start", "revision": revision,
                         "run_id": run["run_id"], "role": run.get("role"),
                         "basis": _dict(run.get("active")).get("basis")}
                if changes:
                    entry["changes"] = changes
                if fields:
                    entry["board_fields"] = fields
                doc["history"] = list(history) + [entry]
                _replace_atomically(self.tickets / f"{task_id}.json", doc)
                return True
        except (StoreError, OSError):
            return False

    # -- approval requests and decisions (one implementation for CLI and HTTP) --

    def _audit(self, task_id: int, ticket: dict) -> list:
        history = ticket.get("history")
        if history is None:
            return []
        if not isinstance(history, list):
            raise StoreError(f"Task #{task_id}: its history has an unsupported shape and is not overwritten",
                             code=409)
        return list(history)

    @staticmethod
    def _bumped(board: dict, revision: int, actor: str, now: str) -> dict:
        board = copy.deepcopy(board)
        board.update(board_version=BOARD_VERSION, derived=False, revision=revision, updated_at=now,
                     updated_by=actor)
        return board

    def request_approval(self, task_id: object, *, action: object, gate: object = None, summary: object,
                         evidence: object = None, content_ref: object = None, resolves_blocker: bool = False,
                         actor: str, now: str, via: str) -> dict:
        """Record (or return the identical pending) approval request for one explicit task.

        Prerequisites are checked first; a refusal writes nothing. The same
        bound request asked again is returned unchanged. A pending request for
        the same action and gate whose binding or content changed is kept,
        marked superseded, and a new one is issued.
        """
        task_id = parse_task_id(task_id)
        if action not in APPROVAL_ACTIONS:
            raise StoreError(f"action must be one of {', '.join(APPROVAL_ACTIONS)}")
        gate = default_gate(action) if gate in (None, "") else gate
        if not isinstance(gate, str) or not _GATE_TEXT.match(gate):
            raise StoreError("gate must be a plain identifier")
        summary = _clean_text(summary, "summary", limit=2000)
        if len(summary) < 3:
            raise StoreError("a request needs a completion summary (at least 3 characters)")
        evidence = _clean_evidence(evidence)
        content_ref = _clean_text(content_ref, "content_ref", limit=300) or None
        if not isinstance(resolves_blocker, bool):
            raise StoreError("resolves_blocker must be true or false")
        if action == "task_execute":
            raise StoreError("task_execute is requested only by Start on the task's To Do card, which offers the "
                             "exact scope, criteria and role settings to approve", code=409)
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            requests = self._requests(task_id, ticket)
            history = self._audit(task_id, ticket)
            board = _normalise_board(ticket.get("board"), ticket)
            graph, graph_problem = self.graph(task_id)
            blocker = copy.deepcopy(ticket.get("blocker")) if resolves_blocker and _has_blocker(ticket.get("blocker")) else None
            if resolves_blocker and blocker is None:
                raise StoreError(f"Task #{task_id} has no blocker for this request to resolve", code=409)
            if resolves_blocker and action != "workflow_complete":
                raise StoreError("only a workflow_complete approval clears the gate's blocker", code=409)
            problems = approval_problems(action, gate, ticket, graph, graph_problem, resolves_blocker=blocker,
                                         release_hold=lambda: self.release_hold(task_id, ticket))
            if problems:
                raise StoreError(f"Task #{task_id}: {action} cannot be requested at gate {gate!r} yet: "
                                 + "; ".join(problems), code=409)
            graph_raw = self.graph_raw(task_id)
            content = {"summary": summary, "evidence": evidence, "content_ref": content_ref,
                       "resolves_blocker": blocker}
            same = [r for r in requests if r.get("state") == "pending" and r.get("action") == action
                    and r.get("gate_id") == gate]
            for request in same:
                if (self._request_holds(task_id, ticket, board["revision"], graph_raw, request)
                        and all(request.get(k) == v for k, v in content.items())):
                    return {"created": False, "request": copy.deepcopy(request),
                            "offer": approval_offer(task_id, ticket.get("title") or UNKNOWN, request),
                            "card": self.card(task_id)}
            request, superseded = self._issue_request(task_id, ticket, requests, history, board, graph_raw, action,
                                                      gate, content, actor=actor, now=now, via=via)
        return {"created": True, "superseded": superseded, "request": request,
                "offer": approval_offer(task_id, ticket.get("title") or UNKNOWN, request), "card": self.card(task_id)}

    def _issue_request(self, task_id: int, ticket: dict, requests: list, history: list, board: dict, graph_raw: object,
                       action: str, gate: str, content: dict, *, actor: str, now: str, via: str) -> tuple[dict, list]:
        """Write one new pending request, superseding (and keeping) any pending one. Called under the board lock."""
        revision = board["revision"] + 1
        binding = current_binding(ticket, revision, graph_raw)
        if action == "workflow_complete":
            served = self._served_fingerprint(task_id, ticket)
            if served:
                binding["served_fingerprint"] = served
        request = {
            "id": f"{task_id}-{action}-{len(requests) + 1}", "task_id": task_id, "action": action,
            "gate_id": gate, "scope": ACTION_SCOPES[action], "binding": binding,
            "binding_token": binding_token(binding), **content, "requested_at": now, "requested_by": actor,
            "via": via, "state": "pending", "decision": None,
        }
        doc = copy.deepcopy(ticket)
        updated = copy.deepcopy(requests)
        superseded = []
        for old in updated:
            if old.get("state") == "pending" and old.get("action") == action and old.get("gate_id") == gate:
                old["state"] = "superseded"
                old["decision"] = {"decision": "superseded", "at": now, "by": actor, "by_request": request["id"]}
                superseded.append(old["id"])
        doc["approval_requests"] = updated + [request]
        doc["board"] = self._bumped(board, revision, actor, now)
        entry = {"at": now, "by": actor, "action": "approval_request", "revision": revision, "via": via,
                 "request": copy.deepcopy(request)}
        if superseded:
            entry["superseded"] = superseded
        doc["history"] = history + [entry]
        _replace_atomically(self.tickets / f"{task_id}.json", doc)
        return request, superseded

    def set_completion_policy(self, task_id: object, *, human_acceptance_required: bool,
                              expected_revision: int, note: str, actor: str, now: str, via: str) -> dict:
        """Record an explicit user choice and reconcile existing proof. Never launch or grant execution.

        Original offers, approvals, graphs and execution records are immutable.
        A completed task is rechecked against the same evidence before recording
        a clarification; stale evidence is diagnosed, never rerun for bookkeeping.
        """
        task_id = parse_task_id(task_id)
        self = self.for_task(task_id)
        if type(human_acceptance_required) is not bool or type(expected_revision) is not int:
            raise StoreError("completion policy requires a boolean and expected_revision")
        note = _clean_text(note, "user completion instruction", limit=2000)
        if not note or not actor:
            raise StoreError("completion policy needs the explicit user's instruction and actor")
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            board = _normalise_board(ticket.get("board"), ticket)
            old = _dict(ticket.get("completion_policy"))
            same = (old.get("source") == "user" and old.get("human_acceptance_required") is human_acceptance_required
                    and old.get("note") == note and old.get("by") == actor)
            if board["revision"] != expected_revision and not same:
                raise StaleEdit(task_id, expected_revision, board["revision"])
            policy = {"human_acceptance_required": human_acceptance_required, "source": "user",
                      "note": note, "by": actor, "at": now, "via": via}
            proposed = {**ticket, "completion_policy": policy}
            if ticket.get("status") == "DONE":
                graph, problem = self.graph(task_id)
                check = completion_check(proposed, graph, problem)
                reasons = [r for r in check["reasons"] if not r.startswith(_BOOKKEEPING_REASONS)]
                reasons += self._local_execution_problems(task_id, proposed, graph) if graph else []
                if reasons:
                    raise StoreError("completion policy not reconciled: " + "; ".join(reasons), code=409)
            if not same:
                revision = board["revision"] + 1
                proposed["board"] = self._bumped(board, revision, actor, now)
                if ticket.get("status") == "DONE":
                    proposed["board"].update(gate="unknown", next_action="Done: approved implementation, validation and independent review verified. Git delivery and deployment retain separate authorization.")
                proposed["history"] = self._audit(task_id, ticket) + [{"action": "completion_policy", "revision": revision,
                    "at": now, "by": actor, "via": via, "previous": copy.deepcopy(ticket.get("completion_policy")),
                    "policy": copy.deepcopy(policy)}]
                _replace_atomically(self.tickets / f"{task_id}.json", proposed)
        self.sync_completion(task_id, now=now)
        return {"task_id": task_id, "replayed": same, "completion_policy": completion_policy(self.read_ticket(task_id)),
                "card": self.card(task_id), "launched": False}


    def prepare_final_review(self, task_id: object, *, actor: str, now: str, via: str, reoffer: bool = False) -> dict:
        """Prepare the current workflow_complete request of a task its final review is ready for.

        Idempotent, and the whole judgment runs under the board lock, so it can
        never answer a decision being recorded: a current request stays as it
        is, a stale one is superseded (kept in history), and a Defer or Request
        Changes on this graph stands unless a human asks to offer again
        (`reoffer`). This only asks: it grants, closes and starts nothing.
        """
        task_id = parse_task_id(task_id)
        self = self.for_task(task_id)
        if not human_acceptance_required(self.read_ticket(task_id)):
            self.sync_completion(task_id, now=now)
            return {"created": False, "request": None, "card": self.card(task_id)}
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            board = _normalise_board(ticket.get("board"), ticket)
            graph, graph_problem = self.graph(task_id)
            graph_raw = self.graph_raw(task_id)
            approvals = self.approvals(task_id, ticket, board["revision"])
            view = final_review_view(ticket, graph, graph_problem, approvals, graph_raw,
                                     archived=bool(board.get("archived")),
                                     release_hold=lambda: self.release_hold(task_id, ticket))
            offerable = view is not None and view["can_offer"] and (
                view["state"] == "ready" or (reoffer and view["state"] in FINAL_REVIEW_HELD))
            request = None
            if offerable:
                content = final_review_content(graph, view, approvals, graph_raw, self.project_root)
                request, _ = self._issue_request(
                    task_id, ticket, self._requests(task_id, ticket), self._audit(task_id, ticket), board, graph_raw,
                    "workflow_complete", default_gate("workflow_complete"), content, actor=actor, now=now, via=via)
            elif reoffer and (view is None or view["state"] != "pending"):
                reason = "; ".join(view["problems"]) if view and view["problems"] else (
                    "its independent review has not passed with the release gate waiting")
                raise StoreError(f"Task #{task_id}: final review cannot be offered: {reason}. Nothing was written.",
                                 code=409)
        return {"created": request is not None, "request": request, "card": self.card(task_id)}

    def decide(self, task_id: object, *, request_id: object, action: object, gate: object, binding: object,
               decision: object, actor: str, now: str, via: str, note: object = None,
               local_checkpoint: object = None, expected_revision: object = None) -> dict:
        """Approve, Request Changes or Defer one pending request, exactly as it was bound.

        Every check -- the request exists on this task, is pending, names the
        same gate and action, carries the same binding token, and the task and
        graph still match that binding; for Approve, every prerequisite of the
        gate -- runs before anything is written. Locks: the board lock, then the
        task's graph lock (the order every writer here uses).
        """
        task_id = parse_task_id(task_id)
        self = self.for_task(task_id)
        if local_checkpoint is not None and (type(local_checkpoint) is not bool or action != "task_execute"
                                             or decision != "approve"):
            raise StoreError("local_checkpoint is an optional boolean on execution approval only")
        if decision not in DECISIONS:
            raise StoreError(f"decision must be one of {', '.join(DECISIONS)}")
        if action not in APPROVAL_ACTIONS:
            raise StoreError(f"action must be one of {', '.join(APPROVAL_ACTIONS)}")
        if not isinstance(gate, str) or not _GATE_TEXT.match(gate):
            raise StoreError("the gate the request names is required")
        if not isinstance(binding, str) or not binding:
            raise StoreError("the request's binding token is required")
        if request_id is not None and not (isinstance(request_id, str) and _GATE_TEXT.match(request_id)):
            raise StoreError("request id must be a plain identifier")
        note = _clean_text(note, "note", limit=1000) or None
        # Request Changes must say what to change, whichever path (CLI, companion) decides.
        if decision == "request_changes" and note is None:
            raise StoreError("Request Changes needs feedback: say what must change (1-1000 characters). "
                             "Nothing was decided.")
        graph_lock = contextlib.nullcontext()
        gstore = None
        if task_graph is not None and (self.workflow / "graphs" / f"{task_id}.json").is_file():
            gstore = task_graph.GraphStore(task_graph.tc.Store(self.project_root, self.workflow, None),
                                           self.workflow / "graphs")
            graph_lock = gstore.locked(str(task_id))
        with contextlib.ExitStack() as locks:
            locks.enter_context(_Lock(self.lock_path))
            locks.enter_context(graph_lock)
            ticket = self.read_ticket(task_id)
            requests = self._requests(task_id, ticket)
            # Under the same locks as the write, so two overlapping identical submissions cannot both see it
            # pending: a repeat (double click, network retry) of the decision already recorded is reported as
            # recorded and writes or starts nothing. A different decision still meets "a decision is final" below.
            replay = self._replayed_decision(task_id, requests, request_id, action, gate, binding, decision, note)
            if replay is not None:
                if bool(_dict(replay.get("decision")).get("local_checkpoint")) != bool(local_checkpoint):
                    raise StoreError("Checkpoint consent differs from the recorded decision; it cannot be changed by replay", code=409)
                locks.close()  # the card reads the board itself; build it outside the locks
                card = self.card(task_id)
                return {"request": replay, "performed": [], "already_recorded": True, "closed_automatically": False,
                        "next_step": "This decision was already recorded; nothing new was written or started. "
                                     + _next_step(task_id, replay, card), "card": card}
            history = self._audit(task_id, ticket)
            board = _normalise_board(ticket.get("board"), ticket)
            request = self._match_request(task_id, requests, request_id, action, gate)
            if expected_revision is not None and (type(expected_revision) is not int
                                                  or expected_revision != board["revision"]):
                raise StaleEdit(task_id, expected_revision, board["revision"])
            if local_checkpoint:
                option = _dict(_dict(request.get("execution_offer")).get("checkpoint_option"))
                if (option.get("kind") != "reviewed-local/v1" or option.get("task_id") != task_id
                        or option.get("project_root") != str(Path(self.project_root).resolve())):
                    raise StoreError("This execution offer contains no applicable scoped checkpoint option", code=409)
            if request.get("binding_token") != binding:
                raise StoreError(f"binding {binding!r} does not match request {request['id']} "
                                 f"({request.get('binding_token')}); decide exactly what was offered", code=409)
            graph_raw = self.graph_raw(task_id)
            if not self._request_holds(task_id, ticket, board["revision"], graph_raw, request):
                raise StoreError(f"request {request['id']} is stale: Task #{task_id} or its graph changed since it "
                                 "was requested. Nothing was decided; reissue the request.", code=409)
            graph, graph_problem = self.graph(task_id)
            if decision == "approve":
                if action in ("commit", "workflow_complete") and str(request.get("content_ref") or "").startswith(("local-commit-review:", "checkpoint ")):
                    from harmony import task_branches
                    reviewed = task_branches.local_commit_review(self, task_id, request)
                    if not reviewed["current"]:
                        raise StoreError("Reviewed changes are stale: " + "; ".join(reviewed["problems"])
                                         + ". Prepare a fresh review request; nothing was approved.", code=409)
                approval_ticket = ticket
                if action == "task_execute" and _dict(request.get("execution_offer")).get("validation_amendment"):
                    from harmony import task_validation_amendment
                    task_validation_amendment.verify_decision(self, task_id, ticket, request)
                if action == "task_execute" and _dict(request.get("execution_offer")).get("continuation"):
                    from harmony import task_continuation
                    approval_ticket = task_continuation.approval_ticket(self, task_id, ticket, request, graph)
                problems = approval_problems(action, gate, approval_ticket, graph, graph_problem,
                                             resolves_blocker=request.get("resolves_blocker"),
                                             release_hold=lambda: self.release_hold(task_id, ticket))
                if problems:
                    raise StoreError(f"Task #{task_id}: {action} cannot be approved: " + "; ".join(problems)
                                     + ". Nothing was written.", code=409)
            revision = board["revision"] + 1
            decided = copy.deepcopy(request)
            decided["state"] = DECIDED_STATE[decision]
            decided["decision"] = {"decision": decision, "at": now, "by": actor, "via": via, "note": note,
                                   "binding_token": binding}
            if local_checkpoint is not None:
                decided["decision"]["local_checkpoint"] = local_checkpoint
            entry = {"at": now, "by": actor, "action": "approval_decision", "revision": revision, "via": via,
                     "request_id": request["id"], "approval_action": action, "gate_id": gate,
                     "decision": decision, "note": note}
            performed: list[str] = []
            new_graph = None
            if decision == "approve" and action == "task_close":  # refused above; never a closure
                raise StoreError(MANUAL_DONE_RETIRED, code=409)
            doc = copy.deepcopy(ticket)
            doc["board"] = self._bumped(board, revision, actor, now)
            doc["history"] = history
            if decision == "approve" and action == "task_execute":
                approvals = doc.get("approvals")
                if approvals is not None and not isinstance(approvals, dict):
                    raise StoreError(f"Task #{task_id}: its approvals have an unsupported shape", code=409)
                offer = _dict(request.get("execution_offer"))
                if not isinstance(offer.get("execution_sha"), str):
                    raise StoreError(f"request {request['id']} carries no execution offer; nothing was approved",
                                     code=409)
                doc["authorization"] = {**_dict(doc.get("authorization")), "granted": True,
                                        "source": f"approved execution request {request['id']}"}
                doc["approvals"] = {**(approvals or {}), action: {
                    "decision": "approved", "gate_id": gate, "request_id": request["id"],
                    "binding_token": binding, "execution_sha": offer["execution_sha"], "revision": revision,
                    "at": now, "by": actor, "via": via}}
                entry["grants"] = ["authorization.granted", "approvals.task_execute"]
                performed.append("recorded execution authorization for the offered scope, criteria and settings; "
                                 "nothing was released, committed, merged or published")
                doc["updated_at"] = now
            elif decision == "approve" and action != "task_close":
                flag = GRANT_FLAGS[action]
                approvals = doc.get("approvals")
                if approvals is not None and not isinstance(approvals, dict):
                    raise StoreError(f"Task #{task_id}: its approvals have an unsupported shape", code=409)
                doc["authorization"] = {**_dict(doc.get("authorization")), flag: True}
                doc["approvals"] = {**(approvals or {}), action: {
                    "decision": "approved", "gate_id": gate, "request_id": request["id"],
                    "binding_token": binding, "at": now, "by": actor, "via": via}}
                if action in EXECUTED_ACTIONS:  # the content and work cycle its execution must later match
                    doc["approvals"][action]["scope_sha"] = execution_scope(doc)
                    doc["approvals"][action]["cycle"] = work_cycle(graph_raw)
                entry["grants"] = [f"authorization.{flag}", f"approvals.{action}"]
                performed.append(f"recorded authorization.{flag} and approvals.{action}")
                doc["updated_at"] = now
                if action == "workflow_complete":
                    if request.get("resolves_blocker") is not None:
                        entry["blocker"] = {"from": doc.get("blocker"), "to": None}
                        doc["blocker"] = None
                        performed.append("cleared the blocker this request named")
                    new_graph = self._complete_release(task_id, gstore, gate, request, doc,
                                                       reaccept=reopened_acceptance(ticket, graph))
                    if reopened_acceptance(ticket, graph):
                        life = copy.deepcopy(_dict(doc.get("lifecycle")))
                        entry["reaccepted_reopen"] = {
                            "reopened": copy.deepcopy(life.get("reopened")),
                            "suppressed_cycle": life.pop("suppressed_cycle", None),
                            "auto_done_cycle": life.pop("auto_done_cycle", None),
                        }
                        doc["lifecycle"] = life
                        performed.append("recorded fresh acceptance of the reopened, unchanged reviewed scope")
                    # The active grant: the post-approval content and the graph cycle it completes.
                    doc["approvals"]["workflow_complete"]["scope"] = {
                        "ticket_sha": scope_digest(doc), "cycle": finished_cycle(new_graph)}
                    entry["graph"] = {"node": gate, "state": "completed", "revision": new_graph["revision"]}
                    performed.append(f"completed graph gate {gate} (graph revision {new_graph['revision']})")
            doc["approval_requests"] = [decided if r is request else copy.deepcopy(r) for r in requests]
            doc["history"] = list(doc.get("history") or []) + [entry]
            # The ticket first: if the graph write then failed, the release stays incomplete and
            # automatic completion fails closed.
            _replace_atomically(self.tickets / f"{task_id}.json", doc)
            if new_graph is not None and new_graph != graph:
                gstore.write(new_graph)
        closed = False
        if decision == "approve" and action == "workflow_complete":
            closed = self.sync_completion(task_id, now=now)
        card = self.card(task_id)
        return {"request": decided, "performed": performed, "closed_automatically": closed,
                "next_step": _next_step(task_id, decided, card), "card": card}

    def record_execution(self, task_id: object, *, request_id: object, action: object, binding: object,
                         outcome: object, evidence: object = None, result_ref: object = None, note: object = None,
                         actor: str, now: str, via: str) -> dict:
        """Record that the existing agent performed, and verified, one approved action -- or that it failed.

        Evidence is attached to the exact approved request: the request must
        exist on this task, be approved (not pending, superseded or declined),
        still be the current approval for its action, carry the same binding,
        and the task content must be the content it was approved for. A success
        names its result (a commit SHA for commit) and its verification
        evidence. Nothing is executed here. Afterwards the existing completion
        sync runs, so an already authorized workflow closes without another
        approval -- and only if every other condition holds.
        """
        task_id = parse_task_id(task_id)
        if action not in EXECUTED_ACTIONS:
            raise StoreError(f"execution is recorded for {', '.join(EXECUTED_ACTIONS)} only")
        if outcome not in EXECUTION_OUTCOMES:
            raise StoreError(f"outcome must be one of {', '.join(EXECUTION_OUTCOMES)}")
        if not (isinstance(request_id, str) and _GATE_TEXT.match(request_id)):
            raise StoreError("the approved request's id is required")
        if not isinstance(binding, str) or not binding:
            raise StoreError("the approved request's binding token is required")
        evidence = _clean_evidence(evidence)
        result_ref = _clean_text(result_ref, "result_ref", limit=300) or None
        note = _clean_text(note, "note", limit=1000) or None
        if outcome == "succeeded":
            if not result_ref:
                raise StoreError("a successful execution names its result (--result-ref, e.g. the commit SHA)")
            if action == "commit" and not _COMMIT_SHA.match(result_ref):
                raise StoreError("a commit's result reference is its hexadecimal commit SHA")
            if not evidence:
                raise StoreError("a successful execution needs its verification evidence (--evidence)")
        elif not (evidence or note):
            raise StoreError("a failed execution needs evidence or a note saying what failed")
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            requests = self._requests(task_id, ticket)
            history = self._audit(task_id, ticket)
            board = _normalise_board(ticket.get("board"), ticket)
            request = self._find_request(task_id, requests, request_id)
            if request.get("action") != action:
                raise StoreError(f"request {request_id} is for {request.get('action')}, not {action}", code=409)
            if request.get("binding_token") != binding:
                raise StoreError(f"binding {binding!r} does not match request {request_id} "
                                 f"({request.get('binding_token')}); record exactly what was approved", code=409)
            if request.get("state") != "approved":
                raise StoreError(f"request {request_id} is {request.get('state')}, not approved; nothing it "
                                 "covers may be executed or recorded", code=409)
            approval = _dict(ticket.get("approvals")).get(action)
            if not (isinstance(approval, dict) and approval.get("request_id") == request_id
                    and approval.get("binding_token") == binding and _positive(approval)):
                raise StoreError(f"request {request_id} is not the current {action} approval of Task #{task_id}; "
                                 "a superseded approval's execution is not recorded", code=409)
            stale = approval_bound_problem(ticket, action, approval, request, work_cycle(self.graph_raw(task_id)))
            if stale:
                raise StoreError(f"request {request_id} is stale: {stale}. Nothing was recorded.", code=409)
            previous = _dict(request.get("execution"))
            if previous.get("outcome") == "succeeded":
                raise StoreError(f"{action} for request {request_id} is already recorded as succeeded "
                                 f"({previous.get('result_ref')}); a new {action} needs a new approval", code=409)
            revision = board["revision"] + 1
            execution = {"outcome": outcome, "request_id": request_id, "action": action, "binding_token": binding,
                         "result_ref": result_ref, "evidence": evidence, "note": note,
                         "scope_sha": approval["scope_sha"], "cycle": copy.deepcopy(approval["cycle"]), "at": now, "by": actor, "via": via}
            updated = copy.deepcopy(request)
            updated["execution"] = execution
            doc = copy.deepcopy(ticket)
            doc["approval_requests"] = [updated if r is request else copy.deepcopy(r) for r in requests]
            doc["board"] = self._bumped(board, revision, actor, now)
            doc["history"] = history + [{"at": now, "by": actor, "action": "approval_execution",
                                         "revision": revision, "via": via, "request_id": request_id,
                                         "approval_action": action, "execution": copy.deepcopy(execution)}]
            _replace_atomically(self.tickets / f"{task_id}.json", doc)
        closed = self.sync_completion(task_id, now=now) if outcome == "succeeded" else False
        card = self.card(task_id)
        if outcome == "failed":
            step = (f"Recorded failed {action} for Task #{task_id}. The approval still stands for the same bound "
                    f"content (do not ask again): fix the cause, {action} again, verify and record the result.")
        elif closed:
            step = (f"Recorded verified {action} ({result_ref}) for Task #{task_id}; every remaining condition held, "
                    "so the task closed automatically.")
        elif card["status"] == "DONE":
            step = f"Recorded verified {action} ({result_ref}) for Task #{task_id}; the task was already DONE."
        else:
            step = (f"Recorded verified {action} ({result_ref}) for Task #{task_id}; it stays open: "
                    + "; ".join(card["auto_done"]["reasons"]))
        return {"request": updated, "execution": execution, "closed_automatically": closed, "next_step": step,
                "card": card}

    def _find_request(self, task_id: int, requests: list, request_id: str) -> dict:
        found = [r for r in requests if r.get("id") == request_id]
        if not found:
            owner = request_id.split("-", 1)[0]
            if owner.isdigit() and int(owner) != task_id:
                raise StoreError(f"request {request_id} belongs to Task #{owner}, not Task #{task_id}", code=409)
            raise StoreError(f"Task #{task_id} has no approval request {request_id}", code=404)
        if len(found) > 1:
            raise StoreError(f"Task #{task_id} has more than one request {request_id}; nothing decided", code=409)
        request = found[0]
        if request.get("task_id") != task_id:
            raise StoreError(f"request {request.get('id')} is bound to task {request.get('task_id')!r}, not "
                             f"Task #{task_id}", code=409)
        return request

    def _replayed_decision(self, task_id: int, requests: list, request_id: str | None, action: str, gate: str,
                           binding: str, decision: str, note: str | None) -> dict | None:
        """The named request, if it already carries exactly this decision on this binding (and the same feedback
        for Request Changes); else None. Only an explicitly named request is reconciled."""
        if request_id is None:
            return None
        found = [r for r in requests if r.get("id") == request_id]
        if len(found) != 1:
            return None
        request, recorded = found[0], _dict(found[0].get("decision"))
        same = (request.get("task_id") == task_id and request.get("action") == action
                and request.get("gate_id") == gate and request.get("binding_token") == binding
                and request.get("state") == DECIDED_STATE[decision] and recorded.get("decision") == decision
                and recorded.get("binding_token") == binding
                and (decision != "request_changes" or recorded.get("note") == note))
        return copy.deepcopy(request) if same else None

    def _match_request(self, task_id: int, requests: list, request_id: str | None, action: str, gate: str) -> dict:
        if request_id is None:
            matches = [r for r in requests if r.get("state") == "pending" and r.get("action") == action
                       and r.get("gate_id") == gate]
            if not matches:
                raise StoreError(f"Task #{task_id} has no pending {action} request at gate {gate!r}", code=409)
            if len(matches) > 1:
                raise StoreError(f"Task #{task_id} has {len(matches)} pending {action} requests at gate {gate!r} "
                                 "(" + ", ".join(str(r.get("id")) for r in matches) + "); name one", code=409)
            request = matches[0]
        else:
            request = self._find_request(task_id, requests, request_id)
        if request.get("task_id") != task_id:
            raise StoreError(f"request {request.get('id')} is bound to task {request.get('task_id')!r}, not "
                             f"Task #{task_id}", code=409)
        if request.get("action") != action:
            raise StoreError(f"request {request['id']} is for {request.get('action')}, not {action}", code=409)
        if request.get("gate_id") != gate:
            raise StoreError(f"request {request['id']} is for gate {request.get('gate_id')!r}, not {gate!r}", code=409)
        if request.get("state") != "pending":
            raise StoreError(f"request {request['id']} is already {request.get('state')}; a decision is final",
                             code=409)
        return request

    def _complete_release(self, task_id: int, gstore, gate: str, request: dict, doc: dict,
                          *, reaccept: bool = False) -> dict:
        """The graph with its release gate completed through the shared transitions; not yet written."""
        graph = gstore.load(str(task_id))
        if task_graph.node(graph, gate)["state"] == "completed" and reaccept:
            return graph  # Preserve the original graph and review evidence verbatim.
        evidence = list(request.get("evidence") or [])[:task_graph.tc.MAX_ITEMS - 1]
        evidence.append(f".workflow/tickets/{task_id}.json#approval_requests/{request['id']}")
        try:
            if task_graph.node(graph, gate)["state"] == "blocked":
                task_graph.apply(graph, "unblock", gate)
                graph["revision"] += 1
            task_graph.apply(graph, "start", gate, ticket=doc)
            graph["revision"] += 1
            task_graph.apply(graph, "complete", gate, ticket=doc, evidence=evidence)
            graph["revision"] += 1
            graph["updated_at"] = task_graph._now()
            task_graph.validate(graph, str(task_id))
        except task_graph.Refused as exc:
            raise StoreError(f"Task #{task_id}: the release gate refused the transition: {exc}. Nothing was "
                             "written.", code=409) from None
        return graph

    @contextlib.contextmanager
    def _dependency_edit(self, task_id, runs_dir=None):
        """Under the board lock, exclude claims and live workers while changing scope."""
        from harmony import task_execution as te
        ledger_store = te.Ledger(self.workflow, task_id)
        with ledger_store.locked(), contextlib.ExitStack() as locks:
            ledger = ledger_store.load()
            if ledger.get("active") or ledger.get("pending_ticket_commit") or ledger.get("cancel"):
                raise StoreError(f"Task #{task_id}: dependency changes are refused while a workflow is claimed "
                                 "or unsettled; finish its recovery or use the supported task cancellation before editing dependencies", code=409)
            lock = te._worker_lock(self.workflow, task_id)
            if lock is None:
                raise StoreError(f"Task #{task_id}: a worker still holds the task; dependencies are unchanged", code=409)
            locks.callback(lock.close)
            activity = te.task_activity(te.live_runs(runs_dir or self.project_root / ".direct-runs"), task_id)
            if activity:
                raise StoreError(f"Task #{task_id}: live or uncertain recorder evidence prevents a dependency change", code=409)
            yield

    def _dependency_cycle(self, task_id, earlier):
        """Find a deterministic target-to-source path while the board lock is held."""
        pending, seen = [(earlier, [task_id, earlier])], set()
        while pending:
            current, path = pending.pop()
            if current == task_id:
                return path
            if current in seen:
                continue
            seen.add(current)
            ticket = self.read_ticket(current)
            relations = ticket.get("relations") or []
            if not isinstance(relations, list):
                raise StoreError(f"Task #{current}: its relations have an unsupported shape", code=409)
            dependencies = sorted({parse_task_id(r.get("task_id")) for r in relations
                                   if isinstance(r, dict) and r.get("type") == "depends_on"}, reverse=True)
            pending.extend((other, path + [other]) for other in dependencies)
        return None

    def relate(self, task_id: object, *, follow_up_of: object = None, depends_on: object = None,
               actor: str, now: str, note: object = None, runs_dir=None) -> dict:
        """Record on a later task that it continues an earlier one. The earlier ticket is not touched."""
        if (follow_up_of is None) == (depends_on is None):
            raise StoreError("specify exactly one of follow_up_of or depends_on")
        relation_type = "depends_on" if depends_on is not None else "follow_up_of"
        task_id, earlier = parse_task_id(task_id), parse_task_id(depends_on if depends_on is not None else follow_up_of)
        if task_id == earlier:
            raise StoreError(f"dependency cycle: #{task_id} -> #{task_id}" if depends_on is not None
                             else "a task cannot be a follow-up of itself")
        note = _clean_text(note, "note", limit=1000) or None
        with _Lock(self.lock_path):
            self.read_ticket(earlier)
            ticket = self.read_ticket(task_id)
            relations = ticket.get("relations")
            if relations is not None and not isinstance(relations, list):
                raise StoreError(f"Task #{task_id}: its relations have an unsupported shape", code=409)
            relations = list(relations or [])
            if any(isinstance(r, dict) and r.get("type") == relation_type and r.get("task_id") == earlier
                   for r in relations):
                return self.card(task_id)
            with self._dependency_edit(task_id, runs_dir) if depends_on is not None else contextlib.nullcontext():
                if depends_on is not None:
                    cycle = self._dependency_cycle(task_id, earlier)
                    if cycle:
                        raise StoreError("dependency cycle: " + " -> ".join(f"#{i}" for i in cycle), code=409)
                history = self._audit(task_id, ticket)
                board = _normalise_board(ticket.get("board"), ticket)
                relation = {"type": relation_type, "task_id": earlier, "at": now, "by": actor, "note": note}
                doc = copy.deepcopy(ticket)
                doc["relations"] = relations + [relation]
                doc["board"] = self._bumped(board, board["revision"] + 1, actor, now)
                doc["history"] = history + [{"at": now, "by": actor, "action": "relate",
                                             "revision": board["revision"] + 1, "relation": relation}]
                _replace_atomically(self.tickets / f"{task_id}.json", doc)
        return self.card(task_id)

    def remove_dependency(self, task_id: object, *, depends_on: object, expected_revision: object,
                          actor: str, now: str, note: object = None, runs_dir=None) -> dict:
        """Revision-bound removal; replay of the immediately preceding exact operation is a no-op."""
        task_id, earlier = parse_task_id(task_id), parse_task_id(depends_on)
        if type(expected_revision) is not int:
            raise StoreError("expected_revision (an integer) is required")
        note = _clean_text(note, "note", limit=1000) or None
        with _Lock(self.lock_path):
            ticket = self.read_ticket(task_id)
            board = _normalise_board(ticket.get("board"), ticket)
            history = self._audit(task_id, ticket)
            previous = history[-1] if history else {}
            operation = {"task_id": earlier, "expected_revision": expected_revision, "note": note}
            if board["revision"] != expected_revision:
                if (board["revision"] == expected_revision + 1 and previous.get("action") == "remove_dependency"
                        and previous.get("by") == actor and previous.get("operation") == operation):
                    return self.card(task_id)
                raise StaleEdit(task_id, expected_revision, board["revision"])
            relations = ticket.get("relations") or []
            if not isinstance(relations, list):
                raise StoreError(f"Task #{task_id}: its relations have an unsupported shape", code=409)
            retained = [r for r in relations if not (isinstance(r, dict) and r.get("type") == "depends_on"
                                                    and r.get("task_id") == earlier)]
            if retained == relations:
                return self.card(task_id)
            with self._dependency_edit(task_id, runs_dir):
                doc = copy.deepcopy(ticket)
                doc["relations"] = retained
                # Removing a prerequisite broadens admission. Even an old
                # unbound grant must not authorize that broader operation.
                auth = _dict(doc.get("authorization"))
                if auth.get("granted") is True:
                    doc["authorization"] = {**auth, "granted": False}
                doc["board"] = self._bumped(board, board["revision"] + 1, actor, now)
                doc["history"] = history + [{"at": now, "by": actor, "action": "remove_dependency",
                                             "revision": board["revision"] + 1, "operation": operation,
                                             "execution_consent_invalidated": True,
                                             "removed": [r for r in relations if r not in retained]}]
                _replace_atomically(self.tickets / f"{task_id}.json", doc)
        return self.card(task_id)


def _next_step(task_id: int, request: dict, card: dict) -> str:
    """What happens next after a decision, in words an agent and a human can act on."""
    action, state, note = request["action"], request["state"], _dict(request.get("decision")).get("note")
    if state == "changes_requested":
        return (f"Changes requested on {action} for Task #{task_id}" + (f": {note}" if note else "")
                + f". Nothing was granted. Address them, then reissue: nlh approval request {task_id} "
                f"--action {action} --summary \"...\"")
    if state == "deferred":
        return (f"{action} for Task #{task_id} deferred" + (f": {note}" if note else "")
                + ". Nothing was granted, closed or run; reissue the request when ready.")
    if action == "task_close":
        return (f"Task #{task_id} closed (historical manual closure; task_close is now retired). Nothing was "
                "released, committed, merged or published.")
    if action == "task_execute":
        return (f"Execution approved for Task #{task_id} for exactly the offered scope, criteria and settings. The "
                "workflow starts from the Companion's Approve on that Start, or the next Start on its To Do card; "
                "release, commit, merge and publication each keep their own approval.")
    if action == "workflow_complete":
        if card["status"] == "DONE":
            return (f"Release gate {request['gate_id']} completed and release approval recorded; Task #{task_id} "
                    "closed automatically. Nothing was committed, merged or published.")
        return (f"Release gate {request['gate_id']} completed and release approval recorded; Task #{task_id} stays "
                "open: " + "; ".join(card["auto_done"]["reasons"]))
    execution = _dict(request.get("execution"))
    if execution.get("outcome") == "succeeded":
        return (f"Approved {action} for Task #{task_id} was performed and recorded ({execution.get('result_ref')}). "
                "Nothing further is authorized by this request.")
    content = request.get("content_ref") or request.get("summary")
    only = (" It permits this one commit only; merge and publish each need their own approval."
            if action == "commit" else "")
    return (f"Authorized next action: the existing agent may now {action} exactly the bound content ({content}) "
            f"for Task #{task_id} with its ordinary tools. Do it now, verify it, then record the result: "
            f"nlh approval execute {task_id} --request {request['id']} --action {action} --binding "
            f"{request['binding_token']} --succeeded --result-ref <ref> --evidence <path> (or --failed). This "
            "approval record performed no git operation and is not evidence that it happened; the task cannot "
            "complete until a verified success is recorded." + only)

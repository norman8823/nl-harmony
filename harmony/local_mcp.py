"""Native Codex tool adapter for the existing loopback Companion; no SDK or daemon.

The adapter runs as Codex's configured stdio tool, so intake does not need to
write into another repository from inside the agent's filesystem sandbox.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import __version__
from .codex_bridge import active_companions


class CompanionRefused(ValueError):
    """An actionable error from the selected local Companion."""


class UnsupportedArguments(CompanionRefused):
    """Arguments this adapter's own schema lacks: often an older adapter, not a source defect."""


REQUEST_TIMEOUT = 5
BOARD_REQUEST_TIMEOUT = 30  # Full retained board history can exceed the short point-read deadline.
GUARDED_REQUEST_TIMEOUT = 30
GUARDED_OPERATIONS = {"offer_task_execution", "decide_task_execution", "prepare_task_definition", "record_budget_extension"}


class ConnectionHeartbeat:
    """Report an initialized stdio client, including while it is idle.

    A prompt hook or browser refresh is never evidence of an MCP connection.
    Leases expire at the Companion if this process is killed without EOF.
    """

    interval = 5

    def __init__(self):
        self.session = uuid.uuid4().hex
        # context_version delivered in this session per (board instance, task id); never persisted,
        # so a fresh session always receives the full context once.
        self.delivered = {}
        self.board = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def select(self, board):
        with self.lock:
            if self.board and self.board["instance"] != board["instance"]:
                self._send(self.board, False)
            self.board = board
            self._send(board, True)

    def _send(self, board, connected):
        data = json.dumps({"instance": board["instance"], "session": self.session,
                           "connected": connected, "adapter": adapter_identity()}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{board['port']}/api/mcp-status",
                                         data=data, headers={"Content-Type": "application/json"})
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=1) as response:
                response.read(1024)
        except (OSError, ValueError):
            pass  # Status reporting must never break intake or the MCP protocol.

    def _run(self):
        while not self.stopped.is_set():
            try:
                boards = active_companions()
                with self.lock:
                    matches = [b for b in boards if self.board and b["instance"] == self.board["instance"]]
                    if matches:
                        self.board = matches[0]
                    elif len(boards) == 1:
                        self.board = boards[0]
                    else:
                        self.board = None
                    if self.board:
                        self._send(self.board, True)
            except (OSError, ValueError):
                pass
            self.stopped.wait(self.interval)

    def close(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(timeout=4)
        with self.lock:
            if self.board:
                self._send(self.board, False)


def tool_definitions():
    board = {"type": "string", "description": "Companion instance from list_boards; omit when only one board is running"}
    task = {"type": "integer", "minimum": 1}
    revision = {"type": "integer", "minimum": 1, "description": "Revision returned by start_task/list_tasks; refresh on conflict"}
    known = {"type": "string", "maxLength": 100,
             "description": "context_version you already hold; an unchanged context is then returned as a small envelope"}
    items = {"type": "array", "maxItems": 30, "items": {"type": "string", "minLength": 3, "maxLength": 1000}}
    scope = {"type": "object", "additionalProperties": False, "required": ["summary"],
             "description": "The task's scope as the user stated it; use instead of details",
             "properties": {"summary": {"type": "string", "minLength": 1, "maxLength": 4000},
                            "in_scope": items, "out_of_scope": items}}
    criteria = {**items, "minItems": 1,
                "description": "Acceptance criteria the user stated or agreed; never invent them. Omit when unknown "
                               "and propose them later with propose_task_definition"}
    return [
        {"name": "list_boards", "description": "Find running Harmony boards on this computer. Never selects an arbitrary board.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "list_tasks", "description": "Inspect existing task scopes before creating a card; includes completed/archived tasks.",
         "inputSchema": {"type": "object", "properties": {"board_instance": board}, "additionalProperties": False}},
        {"name": "start_task", "description": "Continue a known task_id, or create only a genuinely new problem after checking existing tasks. "
         "Multiple prompts, turns and runs reuse the existing card. Grants no execution permission. "
         "Returns the task's compact checkpoint context once per session (later unchanged starts return "
         "context.unchanged); the ticket/board/graph fields in it are authoritative over the handoff. "
         "A new card may carry an explicit scope and acceptance_criteria; put the user's stated criteria in "
         "acceptance_criteria, not only in details. An existing card's definition is "
         "never changed here (use propose_task_definition). The result's definition says what is still missing.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "properties": {"board_instance": board, "task_id": {"type": "integer", "minimum": 1},
                                        "title": {"type": "string", "minLength": 3, "maxLength": 200},
                                        "details": {"type": "string", "maxLength": 4000,
                                                    "description": "The scope summary; stated criteria belong in "
                                                                   "acceptance_criteria"},
                                        "scope": scope, "acceptance_criteria": criteria,
                                        "external_id": {"type": "string", "minLength": 1, "maxLength": 500},
                                        "known_context_version": known}}},
        {"name": "get_task_readiness", "description": "Read-only check of everything a paid run of the task needs: "
         "definition, state, running work, configuration and models, the permissions the actual invocations carry "
         "and cheap environment probes, each problem with a remedy. Never starts, authorizes or calls a model.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["task_id"],
                         "properties": {"board_instance": board, "task_id": task}}},
        {"name": "propose_task_definition", "description": "Propose a task's scope and/or acceptance criteria for a "
         "human to review. Recorded as an unreviewed proposal; the definition, approvals and grants are unchanged "
         "until the human saves it in Inspect or with `nlh task prepare save`. Only state what the user said or "
         "agreed. Never starts work.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["task_id", "expected_revision"],
                         "properties": {"board_instance": board, "task_id": task, "expected_revision": revision,
                                        "scope": scope, "acceptance_criteria": criteria,
                                        "rationale": {"type": "string", "maxLength": 1000}}}},
        {"name": "prepare_task_definition", "description": "What preparing an incomplete task needs: its saved "
         "definition, its current unreviewed proposal, or an unreviewed proposal copied verbatim from the brief's "
         "labelled Acceptance criteria list (else guidance). The same step as Start's preparation. For missing project validation, inspect the task repository and supply its exact project_path and validation_checks. The existing execution offer shows these checks. A human still "
         "saves the definition. Never starts work or grants execution.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["task_id", "expected_revision"],
                         "properties": {"board_instance": board, "task_id": task, "expected_revision": revision,
                                        "project_path": {"type": "string"},
                                        "validation_checks": {"type": "array", "minItems": 1, "maxItems": 8,
                                            "items": {"type": "object", "required": ["argv", "cwd"],
                                                      "additionalProperties": False, "properties": {
                                                          "argv": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                                                          "cwd": {"type": "string"}}}}}}},
        {"name": "record_budget_extension", "description": "Record an explicit user's already-authorized increment on an unfinished execution. Use only when the user actually authorized this exact increment; never infer consent from a proposal, evidence file or request for status. Preserve original approval and usage. authorization_ref is the stable identity of that same user decision across retries/interfaces; note quotes their instruction. Records consent only: Continue performs guarded activation and dispatch.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "required": ["task_id", "expected_revision", "execution_sha", "authorization_ref", "additional_budget", "note"],
                         "properties": {"board_instance": board, "task_id": task, "expected_revision": revision,
                                        "execution_sha": {"type": "string"}, "authorization_ref": {"type": "string", "minLength": 8},
                                        "additional_budget": {"type": "object", "properties": {"max_minutes": {"type": "number", "exclusiveMinimum": 0}, "max_usd": {"type": "number", "exclusiveMinimum": 0}}, "additionalProperties": False},
                                        "note": {"type": "string", "minLength": 1}}}},
        {"name": "offer_task_execution", "description": "When the user asks to start a task in chat (e.g. 'start "
         "task80'): retrieve its card and present the execution offer bound to it -- plan (scope, acceptance "
         "criteria), models per role, the validation checks, bounded limits and any local activation terms -- "
         "through the board's own Start and readiness. Never launches, queues or grants: an unauthorized task gets "
         "the same pending execution request a board Start records. For new work, create the card with start_task "
         "(scope and acceptance_criteria) first; a request only to add work to the backlog never needs this tool. "
         "Show the user the offer and its message, then ask for an explicit decision. Repeating it is safe.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["task_id"],
                         "properties": {"board_instance": board, "task_id": task,
                                        "additional_budget": {"type": "object", "properties": {"max_minutes": {"type": "number", "exclusiveMinimum": 0}, "max_usd": {"type": "number", "exclusiveMinimum": 0}}, "additionalProperties": False},
                                        "run_only": {"type": "boolean", "description": "Offer permission for only this operation while general dispatch stays paused"},
                                        "request_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{7,79}$",
                                                       "description": "Reuse the request_id of an earlier offer of "
                                                                      "this task in this conversation; omit otherwise"}}}},
        {"name": "decide_task_execution", "description": "Record the user's explicit chat decision on the offer "
         "returned by offer_task_execution. Call approve only after the user explicitly approved exactly that "
         "offer in their own words; never infer approval. Approve starts the same guarded workflow as the board's "
         "Approve (the card moves to In Progress), or queues it when the checkout is busy and reports the hold. "
         "defer or request_changes (with a note) starts nothing. A retry of the same decision never starts work "
         "twice; when the terms changed, nothing starts and a fresh offer is returned for a new decision. Final "
         "acceptance, commit, merge and deployment remain separate gates.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "required": ["task_id", "request_id", "decision", "execution_sha"],
                         "properties": {"board_instance": board, "task_id": task,
                                        "request_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{7,79}$",
                                                       "description": "request_id returned by the offer"},
                                        "decision": {"type": "string", "enum": ["approve", "defer", "request_changes"]},
                                        "approval_request_id": {"type": "string", "maxLength": 200,
                                                                "description": "terms.approval_request_id of the offer, "
                                                                               "when it has one"},
                                        "binding_token": {"type": "string", "maxLength": 200,
                                                          "description": "terms.binding_token of the offer"},
                                        "execution_sha": {"type": "string", "maxLength": 200,
                                                          "description": "terms.execution_sha of the offer"},
                                        "expected_revision": {**revision, "description": "the offer's revision"},
                                        "environment_resolution": {"type": "object", "additionalProperties": False,
                                            "required": ["workflow_id", "decision_sha", "stop_sha", "execution_sha", "approval_request_id", "kind", "note", "evidence"],
                                            "description": "Explicit resolution of a stopped environment hold only; exact recorded decision digest and supporting evidence. Existing authority and validation are rechecked; this does not approve changed scope.",
                                            "properties": {"workflow_id": {"type": "string"}, "decision_sha": {"type": "string"},
                                                       "stop_sha": {"type": "string"}, "execution_sha": {"type": "string"},
                                                       "approval_request_id": {"type": "string"},
                                                       "kind": {"type": "string", "enum": ["restore_approved_environment"]},
                                                "note": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}},
                                        "note": {"type": "string", "maxLength": 1000,
                                                 "description": "the user's words; required for request_changes"}}}},
        {"name": "get_queue_notices", "description": "The monitored execution queue's terminal outcomes and required "
         "decisions (completion, failure, decision needed), each with a Companion link and whether Codex was already "
         "told. Running and waiting work has no notice. With acknowledge true, returns only the undelivered ones and "
         "marks them delivered, so each outcome is reported once. Grants nothing, and is not a desktop push.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "properties": {"board_instance": board, "acknowledge": {"type": "boolean"}}}},
        {"name": "get_task_checkpoint", "description": "Read one task's compact continuation context (handoff, "
         "live ticket/board authority, graph position, evidence pointers, context_version). Read-only; never "
         "creates a checkpoint. Use force after context compaction or when you no longer hold the content.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["task_id"],
                         "properties": {"board_instance": board, "task_id": task, "known_context_version": known,
                                        "force": {"type": "boolean"}}}},
        {"name": "update_task_checkpoint", "description": "Replace fields of the task's concise handoff at an "
         "approved plan, implementation/review handoff, blocker, completion or deliberate session handoff: "
         "plan, phase, decisions, relevant_files, review_findings, evidence_refs, open_questions, next_action, "
         "failed_approaches (what was tried, why it failed), verified (results with the check that showed them) "
         "and code_revision (set to the current checkout when changes, failed approaches or verified results are "
         "recorded without one; refused when earlier ones it omits hold for another checkout: restate, drop ([]) "
         "or reset them). Pointers only -- no transcripts, logs or diffs. Fields given replace, omitted carry over (reset "
         "replaces all). Refused when stale: re-read with get_task_checkpoint, reassess, never overwrite blindly. "
         "Cannot change status, gates, authorization or the graph.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "required": ["task_id", "expected_revision", "handoff"],
                         "properties": {"board_instance": board, "task_id": task,
                                        "expected_revision": {"type": "integer", "minimum": 0,
                                                              "description": "checkpoint.revision you read; 0 when there is none"},
                                        "handoff": {"type": "object"}, "reset": {"type": "boolean"}}}},
        {"name": "update_task", "description": "Update an existing card's progress: In Progress when work begins, "
         "Blocked when waiting, Next when deferred. Does not grant execution or verify completion.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "required": ["task_id", "expected_revision", "stage"],
                         "properties": {"board_instance": board, "task_id": task, "expected_revision": revision,
                                        "stage": {"type": "string", "enum": ["Next", "In Progress", "Blocked"]},
                                        "next_action": {"type": "string", "maxLength": 2000},
                                        "notes": {"type": "string", "maxLength": 4000}}}},
        {"name": "set_task_completion_policy", "description": "Record an explicit user-requested final acceptance choice or removal, separately from the original offer/history. Never infer it from Harmony boilerplate. Reconciles existing evidence without launching, granting execution or rerunning providers.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "required": ["task_id", "expected_revision", "human_acceptance_required", "note"],
                         "properties": {"board_instance": board, "task_id": task, "expected_revision": revision,
                                        "human_acceptance_required": {"type": "boolean"},
                                        "note": {"type": "string", "minLength": 1, "maxLength": 2000}}}},
        {"name": "complete_task", "description": "Move completed work to Done with a factual summary. "
         "Refuses unresolved blockers, gates or incomplete graphs. Records Completed by Codex with your summary, "
         "without inventing review, release approval or test evidence. Do not use just because a turn/run ended.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "required": ["task_id", "expected_revision", "summary"],
                         "properties": {"board_instance": board, "task_id": task, "expected_revision": revision,
                                        "summary": {"type": "string", "minLength": 1, "maxLength": 500}}}},
    ]


# MCP hints describe effects, not whether Harmony's human execution gate has passed.
# Codex may use these to avoid unnecessary prompts for genuinely read-only calls.
_READ_ONLY_TOOLS = frozenset({
    "list_boards", "list_tasks", "get_task_readiness",
    "get_queue_notices", "get_task_checkpoint",
})


def _annotate_tool(tool):
    name = tool["name"]
    read_only = name in _READ_ONLY_TOOLS
    return {
        **tool,
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": not read_only,
            "idempotentHint": read_only,
            "openWorldHint": False,
        },
    }


_original_tool_definitions = tool_definitions


def tool_definitions():
    """Advertise conservative MCP effects for Codex approval decisions."""
    return [_annotate_tool(tool) for tool in _original_tool_definitions()]


def adapter_identity():
    """This code's version and a digest of the tool schemas it offers: what a heartbeat reports and doctor compares."""
    schemas = {tool["name"]: tool["inputSchema"] for tool in tool_definitions()}
    digest = hashlib.sha256(json.dumps(schemas, sort_keys=True).encode()).hexdigest()
    return {"version": __version__, "schema": digest[:16]}


def _companion_adapters(board):
    """A Companion's connected-adapter report, or None when it is unreachable or predates the report."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{board['port']}/api/mcp-status/adapters", timeout=1) as response:
            report = json.load(response)
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def project_adapters(project_root):
    """The connected-adapter report of the Companion running for this project, for `nlh task readiness`."""
    root = Path(project_root).resolve()
    try:
        boards = [b for b in active_companions() if Path(b["project"]).resolve() == root]
    except (OSError, ValueError, KeyError, TypeError):
        boards = []
    if len(boards) != 1:
        return {"reachable": False}
    # Discovery just verified this Companion is running, so no report means it runs code older than the report.
    return _companion_adapters(boards[0]) or {"reachable": True, "predates_report": True}


def companion_parity():
    """For `nlh doctor`: does this installed code offer the schema each running Companion expects? Reads only."""
    mine, compared = adapter_identity(), []
    for board in active_companions():
        expected = (_companion_adapters(board) or {}).get("expected")
        compared.append({"project": board["project"], "companion": expected,
                         "matches": None if expected is None else expected.get("schema") == mine["schema"]})
    return {"installed": mine, "companions": compared}


def _definition_summary(view):
    """The card's definition, compact: what is stated, what is missing and the next step. No proposal bodies."""
    if not isinstance(view, dict):
        return None
    return {"scope": view.get("scope"), "acceptance_criteria": view.get("acceptance_criteria"),
            "missing": view.get("missing"), "complete": view.get("complete"), "next_step": view.get("next_step"),
            "unreviewed_proposals": [p.get("id") for p in view.get("proposals") or [] if p.get("state") == "unreviewed"]}


def call_tool(name: str, arguments: dict, *, connection=None):
    definitions = {tool["name"]: tool for tool in tool_definitions()}
    if name not in definitions or not isinstance(arguments, dict):
        raise ValueError("unknown Harmony tool or invalid arguments")
    unsupported = sorted(set(arguments) - set(definitions[name]["inputSchema"]["properties"]))
    if unsupported:
        identity = adapter_identity()
        raise UnsupportedArguments(
            f"unsupported Harmony tool arguments for {name}: {', '.join(unsupported)}. This adapter is version "
            f"{identity['version']} schema {identity['schema']}; compare it with `nlh doctor` and the task's readiness "
            "report before assuming a defect. If it is older than the Companion, reinstall Harmony and restart this "
            "session. Do not move these values into another field.")
    if any(field not in arguments for field in definitions[name]["inputSchema"].get("required", [])):
        raise ValueError("required Harmony tool arguments are missing")
    boards = active_companions()
    if name == "list_boards":
        return {"boards": [{"instance": b["instance"], "project": b["project"]} for b in boards]}
    instance = arguments.get("board_instance")
    selected = [b for b in boards if b["instance"] == instance] if instance is not None else boards
    if len(selected) != 1:
        raise ValueError("No unique running Companion selected. Use list_boards; ask which board if several are running.")
    board = selected[0]
    if connection is not None:
        connection.select(board)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{board['port']}"
    method = "GET"
    known = arguments.get("known_context_version")
    if known is not None and not isinstance(known, str):
        raise ValueError("known_context_version must be a string")
    if "force" in arguments and type(arguments["force"]) is not bool:
        raise ValueError("force must be a boolean")
    delivered = connection.delivered if connection is not None else {}
    if name in ("get_task_checkpoint", "update_task_checkpoint") or (
            name == "start_task" and arguments.get("task_id") is not None):
        task_id = arguments["task_id"]
        if type(task_id) is not int or task_id <= 0:
            raise ValueError("task_id must be a positive integer")
        # Explicit known version wins; otherwise what this session already received; force asks for all.
        if known is None and not arguments.get("force"):
            known = delivered.get((board["instance"], task_id))
    if name == "list_tasks":
        path, body = "/api/board", None
    elif name == "get_queue_notices":
        if "acknowledge" in arguments and type(arguments["acknowledge"]) is not bool:
            raise ValueError("acknowledge must be a boolean")
        path, body = "/api/queue/notices", None
        if arguments.get("acknowledge"):
            method, body = "POST", json.dumps({"via": "codex_mcp"}).encode()
    elif name == "get_task_checkpoint":
        query = {"force": "true" if arguments.get("force") else "false"}
        if known is not None and not arguments.get("force"):
            query["known_context_version"] = known
        path, body = f"/api/tasks/{task_id}/checkpoint?" + urllib.parse.urlencode(query), None
    elif name == "update_task_checkpoint":
        data = {k: arguments[k] for k in ("expected_revision", "handoff", "reset") if k in arguments}
        path, method, body = f"/api/tasks/{task_id}/checkpoint", "PATCH", json.dumps(data).encode()
    elif name in ("update_task", "complete_task", "set_task_completion_policy", "get_task_readiness", "propose_task_definition",
                  "prepare_task_definition", "offer_task_execution", "decide_task_execution", "record_budget_extension"):
        task_id = arguments["task_id"]
        if type(task_id) is not int or task_id <= 0:
            raise ValueError("task_id must be a positive integer")
        data = {k: value for k, value in arguments.items() if k not in ("board_instance", "task_id")}
        if name == "get_task_readiness":
            path, body = f"/api/tasks/{task_id}/readiness", None
        elif name == "propose_task_definition":
            path, method = f"/api/tasks/{task_id}/definition/propose", "POST"
        elif name == "prepare_task_definition":
            path, method = f"/api/tasks/{task_id}/definition/prepare", "POST"
        elif name == "record_budget_extension":
            path, method = f"/api/tasks/{task_id}/budget/authorize", "POST"
        elif name in ("offer_task_execution", "decide_task_execution"):
            path, method = f"/api/tasks/{task_id}/chat/{name.split('_')[0]}", "POST"
        elif name == "set_task_completion_policy":
            path, method = f"/api/tasks/{task_id}/completion-policy", "POST"
        elif name == "complete_task":
            data["note"] = data.pop("summary")
            path, method = f"/api/tasks/{task_id}/complete", "POST"
        else:
            if data["stage"] not in ("Next", "In Progress", "Blocked"):
                raise ValueError("use complete_task for guarded completion")
            path, method = f"/api/tasks/{task_id}", "PATCH"
        body = json.dumps(data).encode() if method != "GET" else None
    else:
        data = {k: value for k, value in arguments.items() if k not in ("board_instance", "known_context_version")}
        if known is not None:
            data["known_context_version"] = known
        data["source"] = "codex"
        path, body, method = "/api/tasks/start", json.dumps(data).encode(), "POST"
    request = urllib.request.Request(base + path, data=body, method=method, headers={"Content-Type": "application/json"})
    timeout = (BOARD_REQUEST_TIMEOUT if name == "list_tasks" else
               GUARDED_REQUEST_TIMEOUT if name in GUARDED_OPERATIONS else REQUEST_TIMEOUT)
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read(16384)).get("error")
        except (ValueError, AttributeError):
            error = None
        detail = error[:1000] if isinstance(error, str) else "request refused"
        raise CompanionRefused(f"Companion HTTP {exc.code}: {detail}. Refresh the task before retrying; "
                               "do not create a replacement card.") from None
    except (TimeoutError, urllib.error.URLError) as exc:
        if isinstance(exc, urllib.error.URLError) and not isinstance(exc.reason, TimeoutError):
            raise
        raise CompanionRefused(
            f"Companion response timed out after {timeout} seconds. The operation may already be recorded; "
            "its outcome is unknown. Refresh this same task and reconcile the same request before retrying. "
            "Do not create a replacement card or infer that execution started, failed or needs new consent.") from None
    if name == "list_tasks":
        return {"board_instance": board["instance"], "project": board["project"], "tasks": [
            {"task_id": c["id"], "title": c["ticket_title"], "status": c["status"],
             "details": c.get("details"), "archived": c["board"]["archived"],
             "stage": c["board"]["stage"], "revision": c["board"]["revision"],
             "next_action": c["board"]["next_action"], "blocker": c.get("blocker_reason"),
             "approvals": c.get("approvals"), "gate": c["board"].get("gate"),
             "completion": c.get("completion"), "auto_done": c.get("auto_done"),
             "definition": _definition_summary(c.get("definition"))} for c in payload["cards"]]}
    if name == "get_queue_notices":
        return {"board_instance": board["instance"], "delivery": payload["delivery"], "notices": [
            {**notice, "open": base + notice["path"]} for notice in payload["notices"]]}
    if name == "get_task_readiness":
        return {"board_instance": board["instance"], **payload["readiness"]}
    if name == "propose_task_definition":
        return {"board_instance": board["instance"], "task_id": payload["task_id"], "proposal": payload["proposal"],
                "replayed": payload.get("replayed", False), "revision": payload["card"]["board"]["revision"],
                "message": payload.get("message")}
    if name == "prepare_task_definition":
        return {"board_instance": board["instance"], "task_id": payload["task_id"], "source": payload["source"],
                "proposal": payload.get("proposal"), "grants_execution": payload["grants_execution"],
                **({"validation": payload["validation"]} if "validation" in payload else {}),
                "revision": payload["card"]["board"]["revision"], "message": payload.get("message")}
    if name == "update_task_checkpoint":
        return {"board_instance": board["instance"], **{k: v for k, v in payload.items() if k != "ok"}}
    if name == "record_budget_extension":
        return {"board_instance": board["instance"], **{k: v for k, v in payload.items() if k != "ok"}}
    if name in ("offer_task_execution", "decide_task_execution"):
        card = payload.get("card") or {}
        return {"board_instance": board["instance"],
                **{k: v for k, v in payload.items() if k not in ("ok", "card")},
                "card": {"stage": card.get("board", {}).get("stage"), "status": card.get("status"),
                         "revision": card.get("board", {}).get("revision"),
                         "execution": (card.get("execution") or {}).get("state"),
                         "open": f"{base}/#inspect/{payload.get('task_id')}"}}
    if name == "get_task_checkpoint":
        context = payload["context"]
        delivered[(board["instance"], task_id)] = context["context_version"]
        return {"board_instance": board["instance"], **context}
    card = payload["card"]
    result = {"board_instance": board["instance"], "task_id": card["id"],
              "title": card["ticket_title"], "status": card["status"],
              "stage": card["board"]["stage"], "revision": card["board"]["revision"],
              "completion": card.get("completion")}
    if "created" in payload:
        result["created"] = payload["created"]
    if name == "start_task":
        result["definition"] = _definition_summary(card.get("definition"))
    for key in ("context", "context_error"):
        if key in payload:
            result[key] = payload[key]
    if "context" in payload:
        context, key = payload["context"], (board["instance"], card["id"])
        # A start without task_id resolves its task only now (e.g. the same external_id again): if this
        # session already received this exact version, return the same small envelope. An explicit
        # known_context_version was already decided by the Companion and wins.
        if (arguments.get("known_context_version") is None and not context.get("unchanged")
                and delivered.get(key) == context["context_version"]):
            result["context"] = {k: context[k] for k in ("kind", "task_id", "context_version")} | {"unchanged": True}
        delivered[key] = context["context_version"]
    return result


def dispatch(message: dict, *, connection=None):
    if not isinstance(message, dict) or "id" not in message:
        return None
    request_id = message["id"]
    method, params = message.get("method"), message.get("params", {})
    result = None
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "invalid parameters"}}
    if method == "initialize":
        version = params.get("protocolVersion")
        if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            version = "2024-11-05"
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "harmony-local", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_definitions()}
    elif method == "tools/call":
        try:
            payload = call_tool(params.get("name"), params.get("arguments", {}), connection=connection)
            result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        except CompanionRefused as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        except (OSError, ValueError, KeyError, TypeError):
            result = {"content": [{"type": "text", "text": "Harmony intake failed: no unique reachable board, "
                       "invalid input, stale revision or unmet completion gate. Refresh list_tasks and inspect the task's blockers/approvals; "
                       "do not create a local fallback or claim success."}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "unknown method"}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main():
    connection = ConnectionHeartbeat()
    initialized = False
    try:
        while True:
            line = sys.stdin.readline(1024 * 1024 + 1)
            if not line:
                return 0
            try:
                if len(line) > 1024 * 1024:
                    return 1
                message = json.loads(line)
                response = dispatch(message, connection=connection if connection.thread is not None else None)
                if isinstance(message, dict) and message.get("method") == "initialize" and response and "result" in response:
                    initialized = True
                if (initialized and isinstance(message, dict)
                        and message.get("method") == "notifications/initialized" and "id" not in message):
                    connection.start()
            except ValueError:
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "invalid JSON"}}
            if response is not None:
                print(json.dumps(response), flush=True)
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())

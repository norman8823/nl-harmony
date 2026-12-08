"""Selected-task kickoff: typed execution settings, a durable dispatch ledger and one bounded workflow.

A human pressing Start on one To Do card calls `kickoff` through the board's
dedicated endpoint (POST /api/tasks/<id>/start) with a request id. Nothing else
starts work: an editor or status save, a stage change, an MCP or agent update,
activity sync, a poll or a reload never reaches this module's dispatch.

Configuration (`harmony.json`):

    "execution": {
      "version": 1,                       # required; the only supported version
      "correction_ceiling": 3,            # default 3 with a budget, else 2; above 3 only for an approved complex task
      "budget": {"max_minutes": 240, "max_usd": 40},  # required for three or four correction rounds
      "defaults": true,                  # fill unset role fields from DEFAULT_ROLES
      "roles": {                          # optional per-role settings
        "writer":     {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"},
        "reviewer":   {"provider": "codex",  "model": "gpt-6.1-sol",     "effort": "low"},
        "correction": {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"}
      },
      "validation": {                     # required before any Start: what the roles may run
        "test_suites": [{"directory": "tests", "pattern": "test_widget.py",
                         # optional: the exact tests that prove a behavioural browser or live criterion
                         "proves": {"AC1": ["WidgetPage.test_filter_survives_refresh"]},
                         # optional: those of its bound tests the approved implementation is to create
                         "creates": ["WidgetPage.test_filter_survives_refresh"]}],
        "jsdom_path": "/abs/node_modules"  # optional; passed as HARMONY_JSDOM_PATH
      }
    }

A ticket may carry manual overrides in `execution_settings` (same `roles`,
`correction_ceiling`, `validation` and `budget` shape); they win over the project.
`"complex": true` there asks for four correction rounds, and needs a budget, as
does a new offer of three. The budget covers every run on the task's graph. The
ceiling and budget are part of what an approval covers, so neither ever grows
under an existing approval, claim or graph: a claim keeps the default it was made
under (`default_ceiling`) and a stored graph its own ceiling.

Readiness (`capability_checks`) is evaluated at Start, at the approval's
dispatch and again before every provider start, from the invocation that will
actually run: the writer may run exactly the validation commands (Claude
`--allowedTools Bash(<command>)`, acceptEdits, the release PR guard), the Codex
reviewer gets a permission profile that reads the project, writes temporary
directories and binds loopback only. Without a validation profile neither role
can run the tests, so nothing starts. Environment checks are cheap (executables,
interpreter, suite paths, jsdom, a writable temporary directory) and never call
a model; authentication stays unknown. The validation profile and the
normalized invocations are part of the execution digest an approval is bound to. A claim records the
execution contract it was made under (`contract`, CLAIM_CONTRACT); a claim without one predates readiness and
keeps its original settings, digest, invocations and guards, unaffected by a validation profile added later.
Any other contract is refused. Field precedence:
task override > `execution.roles` > the top-level `roles` binding (`command`,
`model`, `effort`) > DEFAULT_ROLES (only while `defaults` is true). Every
effective field records its source. Routing advice on the ticket is never read.

Execution authorization is either an existing explicit `authorization.granted`
(with no execution approval on record), or an approved `task_execute` request
whose execution digest (scope, criteria, effective settings, workflow) still
matches and whose revision moved only by bookkeeping since. An approval starts
one workflow; once consumed it does not authorize another.

Ledger: `<workflow>/executions/<task>.json`, written atomically under
`<workflow>/executions/.<task>.lock`. Lock order: board -> ledger -> graph; no
subprocess starts while a lock is held. States of the active workflow:
dispatch_pending -> launching -> active -> awaiting_gate, stopped or
recovery_required. Terminal results move to `history`. Board stage changes
never touch the ledger, and nothing but evidence ends a guard: a stage, status,
Done or acknowledgement never does.

The worker holds the task's worker lock (`.<task>.worker.lock`, an flock) for
its whole life and its recorder inherits it, so a free lock is proof that no
worker or recorder of the task is alive on this host; a pid is never that proof.

Before every provider start the worker re-reads the ticket and harmony.json
(`preflight`): the definition digest must equal the claim's, the authorization
it ran under must still stand (its own consumed approval counts only for this
workflow and the unchanged definition), there is no blocker, the graph is the
one it last wrote, and the recorder shows no other live or uncertain run of the
task. Otherwise nothing starts and the workflow is `stopped` (still guarded).

Workflow: implement -> independent review -> bounded corrections and
re-reviews (task_graph's fixed shape), each node one recorder-wrapped provider
invocation under a fresh run id that must not exist before the call. Only the
recorder's own final record of exactly that attempt (schema, run, task, role,
provider, model, argv, reserved stream, start time and exit code) advances the
graph, and a review counts only with a valid verdict line in its own captured
output. An existing compatible graph is continued, never re-laid out.
`reconcile` settles a workflow whose worker is gone from evidence only, at most
once, and never launches anything. The graph's release node and every commit,
merge or publish stay separate human gates.

With `execution.branches` set, every provider start first puts the checkout on
the task's own branch or stops the workflow with the next action, and the ledger
records that branch (task_branches.py). The branch policy is not part of the
execution digest: an execution approval does not cover a commit. The worker also
notes which paths each provider phase changed and what each review saw, the only
evidence a standing checkpoint authorization accepts (task_queue.py). Entering a
branch replaces the checkout's files, so when Harmony develops itself in the
project's checkout, workers run from a frozen copy of the package under
`.workflow/runtime` (`runtime_package`); validation still runs the checkout's code.
With task branches that copy is the accepted committed package (`worker_package`,
task_branches.carry_base), never an older activation's copy lacking accepted work;
spawn_worker records it (`worker_runtime_path`) so the queue can tell a worker of an
older Harmony, whose own supervisor would dispatch from that copy, and hold for it.

With `execution.unattended` set (validation_retries, recovery_retries; 0..5,
default 2 each) a claim may finish without a human between phases, and those
limits are part of what its approval covers. Before implementation the worker
derives the required checks (task_evidence.py) and runs the missing or
invalidated ones before every independent review: failures come back as a
correction within the ceiling, with no reviewer called; missing evidence is
collected again within validation_retries. A provider run that provably ended
without a usable result is retried within recovery_retries. A queued workflow
whose worker was lost is resumed by the queue within the same limit
(`resume_interrupted`), once its evidence settled it. Uncertain evidence still
holds. Every retry and escalation is kept in the workflow's `recovery` record,
which moves to `history` with it.

Such a claim also classifies each failure from recorded evidence before a
correction round is spent (the classes are task_recovery.py's), on the one
review contract (`typed_findings`, `review_routing`): only a code finding takes a
correction round. A review whose findings are only missing evidence is a passed
code review with validation pending (task_evidence.live_due). A suite whose every
error names the environment is a runtime problem, collected again within
validation_retries; a provider's account or login problem is never retried. A
scope or permission `decision` finding escalates before any correction, once. A
finding repeated on an unchanged checkout stops at once (`repeated_finding`,
NO_PROGRESS); one repeated after a correction that did change the checkout gets
one targeted diagnosis (DIAGNOSIS), then that stop, with the rest of the rounds
unspent. A restated finding is the same finding (task_recovery.same_failure):
rewording it, or changing code without changing it, is not progress.

A review's objectively testable claims are verified against the current
executable evidence of the checkout it judged before a correction is spent on
them (task_evidence.verify_claims, kept as the review evidence's `claims`). A
finding that only lacks evidence Harmony collects itself (desktop/narrow
rendering of a served change, a live check's result) is missing evidence
whatever kind the reviewer gave it. A code finding whose only assertion is that
a planned check fails, where that check passed on the reviewed checkout, is
refuted: the correction is told so beside the findings it does correct, and a
review whose every code finding is refuted stops for a human (CLAIM_REFUTED)
with no correction spent and no review rerun. The independent verdict itself is
never overturned.

With an approved time or spend budget as well, that one approval covers the
corrections the work needs within the budget, not only the rounds one graph lays
out (budgeted follow-through, FOLLOW_THROUGH). A review that fails on the last
round, after a correction that changed its finding (progress), does not stop:
the graph is archived byte for byte and a follow-through graph is installed
whose implement and failed review-1 are the recorded ones, so the next phase is
a correction, never a rerun of the writer or a review of unchanged work. It
stops only on what needs a human: the budget used up (checked before every
provider start), a finding the last correction left unchanged, a scope or
permission decision, or a dependency or validation that cannot be restored.
The budget counts every provider run of the task's approval chain
(`budget_graphs`): a follow-through, a restart on the same graph, an approved
continuation, a return for corrections or a validation-only recovery carries
what was already used, so none of them starts the budget afresh. Without a
budget nothing changes: the ceiling ends the workflow as before.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
RUNTIME_MARK = ".harmony-runtime"  # beside a frozen copy of the package (runtime_package)
_RUNTIMES: dict[Path, Path] = {}
for _sub in ("task-board", "direct-workflow"):
    if str(PACKAGE / _sub) not in sys.path:
        sys.path.insert(0, str(PACKAGE / _sub))

import store  # noqa: E402
import task_graph  # noqa: E402
import direct_run_recorder as recorder  # noqa: E402
import run_observability  # noqa: E402
from harmony import context_budget, project_settings, task_projects, task_recovery  # noqa: E402

WORKFLOW = "selected-task/v1"
CONFIG_VERSION = 1
LEDGER_KIND = "task-execution-ledger/v1"
ROLES = ("writer", "reviewer", "correction")
NODE_ROLES = {"implement": "writer", "review": "reviewer", "correct": "correction"}
ROLE_PROVIDERS = {role: ("claude", "codex") for role in ROLES}
EFFORTS = {"claude": ("low", "medium", "high", "xhigh", "max"),
           "codex": ("minimal", "low", "medium", "high", "xhigh")}
# The defaults for approved work: Sol for review, Claude Opus for implementation and corrections.
DEFAULT_ROLES = {
    "writer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"},
    "reviewer": {"provider": "codex", "model": "gpt-6.1-sol", "effort": "low"},
    "correction": {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"},
}
DEFAULT_CEILING = 3  # genuine code-correction rounds a new offer trials by default, within an approved budget
COMPLEX_CEILING = 4  # only for a task explicitly marked complex, within an approved budget
HISTORICAL_DEFAULT_CEILING = 2  # the default without a budget, and for a claim with no `default_ceiling`
DEFAULT_RETRIES = 2
MAX_RETRIES = 5
RECOVERY_BACKOFF_S = 30  # the wait before a retry grows with each one; the worker keeps its lock meanwhile
FIELDS = ("provider", "model", "effort")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,79}$")
BRANCH_TEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
VERDICT_MARK = "HARMONY_REVIEW_VERDICT:"
LAUNCH_GRACE_S = 120  # launching with no worker claim after this is shown as uncertain
MAX_REQUESTS = 500
ACTIVE_STATES = ("dispatch_pending", "launching", "active", "awaiting_gate", "stopped", "recovery_required")
GUARDED_ENDS = ("awaiting_gate", "stopped", "recovery_required")  # the workflow stays active (guarded)
# Live-proof bases under which a recorder run may still be running: never treated as stopped.
UNCERTAIN_BASES = ("recorder process not checkable", "recorder process could not be inspected")
# Ticket history actions that do not change what an execution approval covers.
BOOKKEEPING = ("approval_request", "approval_decision", "approval_execution", "kickoff", "activity_start",
               "archive", "restore", "work_link", "relate", "definition_proposal", "definition_review",
               "workflow_placement", "completion_policy")


class ExecutionError(store.StoreError):
    pass


def _now() -> str:
    return store.utc_now()


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def parse_config(raw: object) -> dict:
    """The project's harmony.json as kickoff configuration. Never raises: a problem disables kickoff."""
    raw = raw if isinstance(raw, dict) else {}
    entry = raw.get("execution")
    base = {"enabled": False, "problem": None, "correction_ceiling": DEFAULT_CEILING, "ceiling_explicit": False,
            "defaults": True, "roles": {}, "bindings": {}}
    if entry is None:
        base["problem"] = ("task execution is not set up for this project. Ask the project maintainer to complete "
                           "the Start setup in docs/workflow.md; nothing was started")
        return base
    try:
        if not isinstance(entry, dict):
            raise ExecutionError("execution must be an object")
        unknown = sorted(set(entry) - {"version", "correction_ceiling", "defaults", "roles", "validation", "branches",
                                       "unattended", "delivery", "budget", "context"})
        if unknown:
            raise ExecutionError("execution has unsupported keys: " + ", ".join(unknown))
        if entry.get("version") != CONFIG_VERSION:
            raise ExecutionError(f"execution.version must be {CONFIG_VERSION}")
        base["correction_ceiling"] = _ceiling(entry.get("correction_ceiling", DEFAULT_CEILING), "execution")
        base["ceiling_explicit"] = "correction_ceiling" in entry
        if entry.get("budget") is not None:
            base["budget"] = budget_limits(entry["budget"], "execution.budget")
        if type(entry.get("defaults", True)) is not bool:
            raise ExecutionError("execution.defaults must be true or false")
        base["defaults"] = entry.get("defaults", True)
        base["roles"] = _role_layer(entry.get("roles"), "execution.roles")
        if entry.get("validation") is not None:
            base["validation"] = validation_shape(entry["validation"], "execution.validation")
        if entry.get("branches") is not None:
            base["branches"] = branch_policy(entry["branches"])
        if entry.get("unattended") is not None:
            base["unattended"] = unattended_limits(entry["unattended"])
        if entry.get("delivery") is not None:
            base["delivery"] = delivery_terms(entry["delivery"])
        if entry.get("context") is not None:
            base["context"] = context_terms(entry["context"])
        bindings = raw.get("roles") or {}
        if isinstance(bindings, dict):  # the existing display-only binding: command, model, effort
            base["bindings"] = {role: {k: v for k, v in {"provider": value.get("command"), "model": value.get("model"),
                                                          "effort": value.get("effort")}.items() if v is not None}
                                for role, value in bindings.items() if role in ROLES and isinstance(value, dict)}
    except ExecutionError as exc:
        base["problem"] = "execution configuration is unsupported: " + exc.message
        return base
    base["enabled"] = True
    return base


def branch_policy(value: object) -> dict:
    """execution.branches (task_branches.py): the approved base, and the branch prefix and remote it uses."""
    if not isinstance(value, dict) or set(value) - {"base", "prefix", "remote"}:
        raise ExecutionError("execution.branches takes only base, prefix and remote")
    policy = {"base": value.get("base"), "prefix": value.get("prefix", "task/"), "remote": value.get("remote", "origin")}
    for key, text in policy.items():
        if not (isinstance(text, str) and BRANCH_TEXT_RE.match(text) and ".." not in text and "//" not in text):
            raise ExecutionError(f"execution.branches.{key} must be plain branch-name text")
    if policy["base"].endswith(("/", ".lock")) or "/" in policy["remote"]:
        raise ExecutionError("execution.branches names an unusable base or remote")
    if not policy["prefix"].endswith(("/", "-")) or policy["base"].startswith(policy["prefix"]):
        raise ExecutionError("execution.branches.prefix must end in / or - and must not contain the base branch")
    return policy


def unattended_limits(value: object) -> dict:
    """execution.unattended: how many validation and recovery retries an approval of this work covers."""
    if not isinstance(value, dict) or set(value) - {"validation_retries", "recovery_retries"}:
        raise ExecutionError("execution.unattended takes only validation_retries and recovery_retries")
    limits = {key: value.get(key, DEFAULT_RETRIES) for key in ("validation_retries", "recovery_retries")}
    for key, count in limits.items():
        if type(count) is not int or not 0 <= count <= MAX_RETRIES:
            raise ExecutionError(f"execution.unattended.{key} must be an integer 0..{MAX_RETRIES}")
    return limits


LOOPBACK_URL_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/?")
PAGE_RE = re.compile(r"[A-Za-z0-9_#/?=&.-]{0,200}")


def delivery_terms(value: object) -> dict:
    """execution.delivery: the local runtime a reviewed served UI change must be running before its final review.

    `url` is that runtime (loopback only), `page` what the browser checks open there, and `activate` an optional
    fixed argv (no shell) that activates the reviewed checkout locally. An approval discloses and binds all three.
    """
    if not isinstance(value, dict) or set(value) - {"url", "page", "activate"} or "url" not in value:
        raise ExecutionError("execution.delivery takes url and optionally page and activate")
    if not (isinstance(value["url"], str) and LOOPBACK_URL_RE.fullmatch(value["url"])):
        raise ExecutionError("execution.delivery.url must be a loopback http(s) URL with a port")
    page = value.get("page", "")
    if not (isinstance(page, str) and PAGE_RE.fullmatch(page)):
        raise ExecutionError("execution.delivery.page must be a plain path or #hash")
    argv = value.get("activate")
    if argv is not None and not (isinstance(argv, list) and 1 <= len(argv) <= 32 and all(
            isinstance(a, str) and a and "\0" not in a and len(a) <= 500 for a in argv)):
        raise ExecutionError("execution.delivery.activate must be a fixed argv list of 1..32 plain strings")
    return {"url": value["url"].rstrip("/"), "page": page, **({"activate": list(argv)} if argv else {})}


def context_terms(value: object) -> dict:
    """execution.context: token-budgeted stage handoffs (context_budget), a disabled-by-default experiment.
    `budgeted: true` opts in; absent or false keeps the unbudgeted baseline prompts; `budgets` sets a stage's
    optional-context tokens. Read at every phase start, never approved."""
    if not isinstance(value, dict) or set(value) - {"budgeted", "budgets"}:
        raise ExecutionError("execution.context takes budgeted and optionally budgets")
    if type(value.get("budgeted", False)) is not bool:
        raise ExecutionError("execution.context.budgeted must be true or false")
    budgets = value.get("budgets", {})
    if not isinstance(budgets, dict) or set(budgets) - set(context_budget.ROLES) or not all(
            type(v) is int and 0 <= v <= context_budget.MAX_BUDGET for v in budgets.values()):
        raise ExecutionError("execution.context.budgets maps writer, reviewer or correction to 0.."
                             f"{context_budget.MAX_BUDGET} tokens")
    return {"budgeted": value.get("budgeted", False), "budgets": dict(budgets)}


def budget_limits(value: object, where: str) -> dict:
    """An approved time or spend budget: provider minutes and estimated US dollars; at least one, each positive."""
    if not isinstance(value, dict) or not value or set(value) - {"max_minutes", "max_usd"}:
        raise ExecutionError(f"{where} takes max_minutes and/or max_usd")
    for key, amount in value.items():
        if type(amount) not in (int, float) or not math.isfinite(amount) or amount <= 0:
            raise ExecutionError(f"{where}.{key} must be a finite positive number")
    return copy.deepcopy(value)


def additional_budget_limits(value: object) -> dict:
    """New grants canonicalize equivalent CLI/JSON numbers; historical approval terms are never rewritten."""
    limits = budget_limits(value, "additional budget")
    return {key: int(amount) if amount == int(amount) else amount for key, amount in limits.items()}


def offer_problems(settings: dict, graph: dict | None, *, approved: bool = False) -> list[str]:
    """Why these settings cannot be offered for new work. A stored graph keeps the ceiling it was laid out with, and
    an `approved` request for exactly these settings keeps the three rounds approved before they needed a budget."""
    budget = settings.get("budget") or {}
    codex = sorted(role for role in ROLES if (settings["roles"].get(role) or {}).get("provider") == "codex")
    unbounded = ([f"a spend-only budget cannot bound {' and '.join(codex)} runs, because Codex reports no cost: add "
                  "max_minutes to the budget"]
                 if codex and budget.get("max_usd") is not None and budget.get("max_minutes") is None else [])
    ceiling = settings["correction_ceiling"]
    if ceiling < DEFAULT_CEILING or (graph is not None and graph["config"]["correction_ceiling"] == ceiling):
        return unbounded
    if ceiling == DEFAULT_CEILING:
        return unbounded + ([] if settings.get("budget") or approved else [
            f"a correction ceiling of {ceiling} is a trial within an approved time or spend budget: add execution.budget "
            f"or execution_settings.budget, or lower the ceiling to {HISTORICAL_DEFAULT_CEILING}"])
    if not settings.get("complex"):
        return [f"a correction ceiling of {ceiling} is above the default of {DEFAULT_CEILING}: mark the task complex "
                "(execution_settings.complex) with an approved budget, or lower the ceiling"] + unbounded
    problems = []
    if ceiling > task_graph.MAX_CEILING:
        problems.append(f"a complex task may have at most {task_graph.MAX_CEILING} correction rounds, not {ceiling}")
    if not settings.get("budget"):
        problems.append(f"a complex task's {ceiling} correction rounds need an approved time or spend budget "
                        "(execution.budget or execution_settings.budget)")
    return problems + unbounded


def _ceiling(value: object, where: str) -> int:
    if type(value) is not int or not 0 <= value <= task_graph.MAX_CEILING:
        raise ExecutionError(f"{where}.correction_ceiling must be an integer 0..{task_graph.MAX_CEILING}")
    return value


def _role_layer(value: object, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ExecutionError(f"{where} must be an object")
    out = {}
    for role, fields in value.items():
        if role not in ROLES:
            raise ExecutionError(f"{where}: unsupported role {role!r} (supported: {', '.join(ROLES)})")
        if not isinstance(fields, dict) or set(fields) - set(FIELDS):
            raise ExecutionError(f"{where}.{role} accepts only {', '.join(FIELDS)}")
        out[role] = dict(fields)
    return out


WORKER_READINESS_VERSION = 1


def effective_settings(config: dict, ticket: dict, *, legacy: bool = False,
                       claim: dict | None = None) -> tuple[dict, list[str]]:
    """Per-role provider, model and effort with each field's source, and every problem found.

    `legacy` re-derives the settings a pre-readiness claim (no `contract`) was
    approved under: the project's validation profile is not part of that
    contract and is ignored, and the task override keeps its original shape.
    `claim` re-derives them for that active workflow: an unset ceiling means the
    default the claim was made under, never a later, larger one.
    """
    problems = [] if config.get("enabled") else [config.get("problem") or "kickoff is not configured"]
    override = ticket.get("execution_settings")
    layer: dict = {}
    ceiling, ceiling_source = config.get("correction_ceiling", DEFAULT_CEILING), "project"
    if not config.get("ceiling_explicit", True):
        ceiling_source = "default"
        if claim is not None and "default_ceiling" not in claim:  # made when the default was unlabelled and lower
            ceiling, ceiling_source = HISTORICAL_DEFAULT_CEILING, "project"
        elif claim is not None:
            ceiling = claim["default_ceiling"]
    validation = None if legacy else config.get("validation")
    validation_source = "project" if validation is not None else "missing"
    budget = None if legacy else config.get("budget")
    budget_source = "project"
    complex_task = False
    override_keys = {"roles", "correction_ceiling"} | (set() if legacy else {"validation", "budget", "complex"})
    if override is not None:
        try:
            if not isinstance(override, dict) or set(override) - override_keys:
                raise ExecutionError("execution_settings accepts only roles and correction_ceiling" if legacy else
                                     "execution_settings accepts only roles, correction_ceiling, validation, budget "
                                     "and complex")
            layer = _role_layer(override.get("roles"), "execution_settings.roles")
            if type(override.get("complex", False)) is not bool:
                raise ExecutionError("execution_settings.complex must be true or false")
            if override.get("complex"):
                complex_task = True
                ceiling, ceiling_source = COMPLEX_CEILING, "task (complex)"
            if "correction_ceiling" in override:
                ceiling, ceiling_source = _ceiling(override["correction_ceiling"], "execution_settings"), "task"
            if override.get("validation") is not None:
                validation = validation_shape(override["validation"], "execution_settings.validation")
                validation_source = "task"
            if override.get("budget") is not None:
                budget, budget_source = budget_limits(override["budget"], "execution_settings.budget"), "task"
        except ExecutionError as exc:
            problems.append("the task's manual execution settings are unsupported: " + exc.message)
            layer = {}
    if budget is None and not legacy and config.get('defaults', True) and any(
            s.get('project_check') for s in (validation or {}).get('test_suites', [])):
        if claim is None:
            budget, budget_source = {'max_minutes': 20}, 'default'
        elif ((claim.get('settings') or {}).get('sources') or {}).get('budget') == 'default':
            # A running claim keeps the default it actually approved, including older claims with no budget.
            budget = copy.deepcopy((claim.get('settings') or {}).get('budget'))
            budget_source = 'default'
    if claim is None and budget is None and ceiling_source == "default":  # the trial runs only within a budget
        ceiling, ceiling_source = HISTORICAL_DEFAULT_CEILING, f"default; {DEFAULT_CEILING} needs an approved budget"
    roles, sources = {}, {}
    layers = (("task", layer), ("project", config.get("roles") or {}), ("binding", config.get("bindings") or {}),
              ("default", DEFAULT_ROLES if config.get("defaults", True) else {}))
    for role in ROLES:
        roles[role], sources[role] = {}, {}
        for name in FIELDS:
            for source, values in layers:
                value = (values.get(role) or {}).get(name)
                if value not in (None, ""):
                    roles[role][name], sources[role][name] = value, source
                    break
            else:
                roles[role][name], sources[role][name] = None, "missing"
                problems.append(f"{role} {name} is not configured (set execution.roles.{role}.{name} or the task's "
                                "execution_settings)")
        provider, model, effort = (roles[role][k] for k in FIELDS)
        if provider is not None and provider not in ROLE_PROVIDERS[role]:
            problems.append(f"{role} provider {provider!r} is unsupported (supported: "
                            f"{', '.join(ROLE_PROVIDERS[role])})")
        if model is not None and not (isinstance(model, str) and MODEL_RE.match(model)):
            problems.append(f"{role} model {model!r} is not a plain model id")
        if effort is not None and provider in EFFORTS and effort not in EFFORTS[provider]:
            problems.append(f"{role} effort {effort!r} is unsupported for {provider} "
                            f"(supported: {', '.join(EFFORTS[provider])})")
    settings = {"workflow": WORKFLOW, "correction_ceiling": ceiling, "roles": roles,
                "sources": {**sources, "correction_ceiling": ceiling_source}}
    if config.get("project_root"):
        settings["project_root"] = config["project_root"]
    if validation is not None:  # absent keys keep earlier digests of unvalidated settings unchanged
        settings["validation"] = proportional_validation(validation, ticket)
        settings["sources"]["validation"] = validation_source
        # New offers bind the narrow worker probe. Existing claims keep exactly
        # the invocation contract they approved, including absence of this key.
    if not legacy and config.get("unattended") is not None:  # absent, as above: earlier digests stay unchanged
        settings["unattended"] = copy.deepcopy(config["unattended"])
        settings["sources"]["unattended"] = "project"
    if not legacy and config.get("delivery") is not None:  # absent, as above
        settings["delivery"] = copy.deepcopy(config["delivery"])
        settings["sources"]["delivery"] = "project"
    if budget is not None:  # absent, as above
        settings["budget"] = copy.deepcopy(budget)
        settings["sources"]["budget"] = budget_source
    if complex_task:
        settings["complex"] = True
    grant = ticket.get("execution_budget_grant")
    if grant:
        settings["budget"] = copy.deepcopy(grant["allowance"])
        settings["budget_grant_id"] = grant["id"]
    if ticket.get("execution_scoped_run"):
        settings["scoped_execution"] = copy.deepcopy(ticket["execution_scoped_run"])
    # A claimed workflow retains the selection it was approved under. Old claims predate routing.
    selection = (store._dict(claim.get('settings')).get('provider_selection') if claim is not None
                 else config.get('_selected_providers'))
    if selection is not None:
        settings['provider_selection'] = list(selection)
        if len(selection) == 1:
            provider = selection[0]
            template = next((dict(settings['roles'][r]) for r in
                             (('reviewer', 'writer', 'correction') if provider == 'codex'
                              else ('writer', 'correction', 'reviewer'))
                             if settings['roles'][r]['provider'] == provider),
                            dict(DEFAULT_ROLES['reviewer' if provider == 'codex' else 'writer']))
            for role in ROLES:
                if settings['roles'][role]['provider'] != provider:
                    settings['roles'][role] = dict(template)
                    settings['sources'][role] = {field: 'selected provider' for field in FIELDS}
        if not selection:
            problems.append('select at least one managed provider in Settings')
    if any(settings['roles'][r]['provider'] == 'codex' for r in ('writer', 'correction')):
        settings['write_root'] = config.get('_execution_root')
    if not legacy and validation is not None:
        retained = (claim.get("settings") or {}).get("worker_readiness") if claim is not None else WORKER_READINESS_VERSION
        if claim is None:
            for request in reversed(ticket.get("approval_requests") or []):
                offered = request.get("execution_offer")
                if request.get("action") != "task_execute" or request.get("state") not in ("pending", "approved") or not isinstance(offered, dict):
                    continue
                candidate = {**settings, **({"worker_readiness": 1} if offered.get("worker_readiness") == 1 else {})}
                if ticket.get("execution_continuation") is not None:
                    # Compare a saved pending offer against its fully projected
                    # continuation under that offer's own readiness contract.
                    from harmony import task_continuation
                    candidate_problems = []
                    candidate = task_continuation.apply_settings(candidate, ticket, candidate_problems)
                    if candidate_problems:
                        continue
                if execution_digest(ticket, candidate) == offered.get("execution_sha"):
                    retained = offered.get("worker_readiness")
                    break
        if retained == 1:
            settings["worker_readiness"] = 1
    # A continuation compares complete effective terms, including the retained
    # worker-readiness contract, rather than an intermediate settings object.
    if ticket.get("execution_continuation") is not None:
        from harmony import task_continuation
        settings = task_continuation.apply_settings(settings, ticket, problems)
    if config.get("branches"):
        settings["checkpoint_available"] = True
    return settings, problems


def definition_problems(ticket: dict) -> list[str]:
    """What the task itself lacks before any workflow may start for it."""
    problems = []
    if ticket.get("status") == "DONE":
        problems.append("the task is DONE; Reopen it first")
    if store._dict(ticket.get('board')).get('archived'):
        problems.append('the task is archived; restore it before managed execution')
    cancelled = store.cancellation_problem(ticket)
    if cancelled:
        problems.append(cancelled)
    missing = store.definition_missing(ticket)
    if "scope" in missing:
        problems.append("the scope is not defined: add the task's details (scope.summary)")
    if "acceptance_criteria" in missing:
        problems.append("the ticket has no acceptance criteria; record them before starting work: "
                        + store.PREPARATION_REMEDY)
    if store._has_blocker(ticket.get("blocker")):
        problems.append(f"the ticket has a blocker: {store._blocker_gate(ticket.get('blocker')) or 'unknown'}")
    return problems


def declared_dependencies(ticket: dict) -> list[int]:
    """Only explicit relations are prerequisites; prose and follow-up history are not."""
    return sorted({store.parse_task_id(r.get("task_id")) for r in ticket.get("relations") or []
                   if isinstance(r, dict) and r.get("type") == "depends_on"})


def dependency_problems(board, ticket: dict) -> list[str]:
    problems = []
    for task_id in declared_dependencies(ticket):
        revise = (f"after settling any workflow claim, use `nlh task remove-dependency {ticket['id']} "
                  f"--depends-on {task_id} --expected-revision REV` and obtain applicable execution consent")
        try:
            if task_id == ticket.get("id") or board.read_ticket(task_id).get("status") != "DONE":
                problems.append(f"explicit dependency #{task_id} is not complete; complete it or, {revise}")
        except store.StoreError as exc:
            problems.append(f"explicit dependency #{task_id} cannot be established: {exc}; {revise}")
    return problems


def settings_digest(settings: dict) -> str:
    """Semantic effective terms; provenance labels alone cannot require consent again."""
    return _digest({key: value for key, value in settings.items() if key not in ("sources", "checkpoint_available")})


def execution_digest(ticket: dict, settings: dict) -> str:
    """What an execution approval covers: the task's definition, effective settings, validation, the
    normalized invocations (their permissions) and workflow."""
    extra = {key: settings[key] for key in ("project_root", "continuation", "validation", "unattended", "delivery", "budget",
                                            "complex", "provider_selection", "write_root", "budget_grant_id", "scoped_execution", "worker_readiness") if key in settings}
    if "validation" in settings:
        extra["invocations"] = normalized_invocations(settings)
    if ticket.get("execution_adoption") is not None:  # only a task that names one; every other digest is unchanged
        extra["adopted_implementation"] = ticket["execution_adoption"]
    if declared_dependencies(ticket):
        extra["depends_on"] = declared_dependencies(ticket)
    return _digest({"task_id": ticket.get("id"), "title": ticket.get("title"), "scope": ticket.get("scope"),
                    "acceptance_criteria": ticket.get("acceptance_criteria"),
                    "workflow": settings["workflow"], "correction_ceiling": settings["correction_ceiling"],
                    "roles": settings["roles"], **extra})


UI_SURFACE = r"(?:apps?|browsers?|pages?|screens?|panels?|dashboards?|dialogs?|menus?|views?|forms?)"
UI_CHANGE_RE = re.compile(
    r"\b(?:UI|GUI)\b|(?i:\b(?:css|stylesheets?|front[ -]?end|user interface|web pages?)\b|"
    rf"\b{UI_SURFACE}\s+(?:layouts?|spacing|widths?|styling|appearance)\b|"
    rf"\b(?:layouts?|spacing|styling|appearance)\s+of\s+(?:the\s+)?{UI_SURFACE}\b|"
    r"\bresponsive\s+(?:layouts?|design|pages?|screens?|panels?)\b|"
    r"\b(?:desktop|mobile)\s+(?:viewport|width|size)s?\b|"
    r"\bdesktop\s*(?:/|and\s+)(?:narrow|mobile)\b)"
)
UI_WIDTHS = ("desktop", "narrow")


def validation_scope(ticket: dict) -> dict:
    """The checks proportional to what this task changes, decided from its definition before any work starts.

    A served user-interface change (styles, layout, spacing, widths) also needs the locally activated, exact served
    version verified in a real browser at desktop and narrow widths before its result is ready for final review;
    any other change (queue, authorization, workflow, library, browser behaviour) is checked by the whole profile's
    simulation and integration suites, browser checks included where a criterion needs them. Derived only from the
    title, scope and criteria the approval digest already binds, so it never changes what an existing approval
    covers.
    """
    text = [t for t in (ticket.get("title"), store._dict(ticket.get("scope")).get("summary"),
                        *(ticket.get("acceptance_criteria") or [])) if isinstance(t, str)]
    # Anything that also names behaviour is checked broadly: a UI word alone never narrows a queue or auth change.
    # An intake's own gate statements ("No implementation, ... commits or release authorized by intake.") say what
    # the intake does not permit, not what the change touches, so they never count as behaviour.
    # A definition that declares itself presentation-only (Task 106) names approvals, workers or recovery as what it
    # displays, not what it changes; unless it names a Python module or explicitly changes decision/API handling (which
    # served app.js can do, so the changed files cannot catch it), the changed files decide (collect: beyond_scope).
    presentation = any(PRESENTATION_ONLY_RE.search(t) for t in text) and not any(
        ".py" in t or PRESENTATION_SAFETY_RE.search(t) for t in text)
    served_ui = ui_change(ticket)
    if served_ui and (presentation or
            not any(BEHAVIOUR_CHANGE_RE.search(_without_gate_statements(t)) for t in text)):
        return {"kind": "ui", "browser_widths": list(UI_WIDTHS),
                "summary": "User-interface change: the suites the profile marks for UI changes, with their browser "
                           "checks running (skips are never passes); then, where local delivery is configured, the "
                           "locally activated, exact served version verified in real Chrome at desktop and narrow "
                           "widths before completion."}
    if served_ui:  # broad tests, and still a served result to verify
        return {"kind": "behaviour", "browser_widths": list(UI_WIDTHS),
                "summary": "Behaviour change that also changes the served UI: every suite of the profile runs, "
                           "including the queue, authorization and workflow simulations it touches, with their browser "
                           "checks running; then, where local delivery is configured, the locally activated, exact "
                           "served version verified in real Chrome at desktop and narrow widths before the result is "
                           "ready for completion."}
    return {"kind": "behaviour", "browser_widths": [],
            "summary": "Behaviour change: every suite of the profile runs, including the queue, authorization and "
                       "workflow simulations it touches, with browser checks where a criterion needs them. Its served "
                       "result is verified before completion only if the reviewed change touches served files."}


def ui_change(ticket: dict) -> bool:
    """Whether the task's definition names a served user-interface change at all, whatever else it changes.

    Separate from validation_scope: a queue or authorization change that also changes the served UI gets the whole
    profile's tests and still needs its served result verified before final review. A layout, width or other
    presentation term on its own may describe data and needs a frontend or viewport context."""
    text = [t for t in (ticket.get("title"), store._dict(ticket.get("scope")).get("summary"),
                        *(ticket.get("acceptance_criteria") or [])) if isinstance(t, str)]
    return any(UI_CHANGE_RE.search(t) for t in text)


BEHAVIOUR_CHANGE_RE = re.compile(r"\b(?i:authori[sz]\w*|approv\w*|permissions?|workers?|recover\w*|retr(?:y|ies)|"
                                 r"backend|server|api|ledger|graph|simulat\w*|integration|queue advance\w*)\b|\.py\b")
PRESENTATION_ONLY_RE = re.compile(r"(?i)\bpresentation[- ]only\b")
PRESENTATION_SAFETY_RE = re.compile(r"(?i)\b(?:api|endpoints?|(?:change|modify|alter|handle|bind|refuse)\w*\s+(?:the\s+|how\s+)?"
                                    r"(?:\w+\s+)?(?:approv\w*|authori[sz]\w*|permissions?|decisions?))\b")
_GATE_ITEM = (r"(?:(?:paid\s+)?(?:model|provider)(?:/provider)?\s+runs|implementation|execution|task\s+graphs?|"
              r"commits?|push(?:es)?|merges?|releases?|deploy(?:ment)?s?|publish(?:ing)?)")
# Only a whole sentence listing nothing but gated actions, e.g. Task 75's "No implementation, model/provider runs,
# task graphs, commits or release authorized by intake.", and the "Acceptance when separately authorized:" lead-in.
GATE_STATEMENT_RE = re.compile(rf"(?i)^No\s+{_GATE_ITEM}(?:\s*,\s*(?:and\s+|or\s+)?{_GATE_ITEM})*"
                               rf"(?:,?\s+(?:and|or)\s+{_GATE_ITEM})?\s+(?:(?:is|are)\s+)?authori[sz]ed"
                               r"(?:\s+by\s+(?:this\s+)?intake)?\s*[.;]?$")
GATE_LEAD_RE = re.compile(r"(?i)\b(?:acceptance\s+)?(?:when|once|if|until)\s+separately\s+authori[sz]ed\s*:?")


def _without_gate_statements(text: str) -> str:
    """`text` without an intake's gate statements (GATE_STATEMENT_RE); every other word is kept."""
    sentences = re.split(r"(?<=[.;])\s+", GATE_LEAD_RE.sub(" ", text))
    return " ".join(s for s in sentences if not GATE_STATEMENT_RE.match(s.strip()))


def proportional_validation(validation: dict, ticket: dict) -> dict:
    """The suites this task actually runs, and that its invocations may run: for a served UI change only the suites
    the profile marks `"ui": true`, when it marks any; otherwise, and for every other change, the whole profile.
    A profile that marks nothing keeps exactly its earlier shape, so existing approvals stay bound as they were."""
    narrowed = copy.deepcopy(validation)
    marked = [s for s in narrowed.get("test_suites") or [] if s.get("ui") is True]
    if marked and validation_scope(ticket)["kind"] == "ui":
        narrowed["test_suites"] = marked
    return narrowed


def execution_offer(ticket: dict, settings: dict, digest: str, project_root: Path | None = None) -> dict:
    """What a human sees and approves: concrete scope, criteria, effective role settings with sources,
    the validation commands with the checks proportional to this change, and what each role's invocation permits.
    With `project_root`, also whether the evidence the criteria require can exist (task_evidence.feasibility):
    missing verification infrastructure apart from the proof tests the implementation is to create. It informs the
    decision only; it is not part of the digest an approval is bound to, and the worker derives it again."""
    validation = active_validation(settings)
    scope = validation_scope(ticket)
    evidence = None
    if validation and project_root is not None:
        from harmony import task_evidence
        evidence = task_evidence.feasibility(ticket, settings, project_root)
    if ui_change(ticket) and settings.get("delivery"):
        terms = settings["delivery"]
        scope["delivery"] = ("After independent review passes and no worker or recorder holds the checkout, Harmony "
                             + ("runs " + " ".join(terms["activate"]) + " to activate the reviewed checkout locally, "
                                "then " if terms.get("activate") else "")
                             + f"verifies that {terms['url']} runs and serves the reviewed files and renders at "
                               "desktop and narrow widths, within the recovery retries below. Nothing is committed, "
                               "merged or deployed. Completion is automatic unless you explicitly require human acceptance.")
    return {"execution_sha": digest, "workflow": settings["workflow"],
            **({"checkpoint_option": {"kind": "reviewed-local/v1", "task_id": ticket.get("id"),
                 "project_root": str(Path(project_root).resolve()),
                 "scope": "Optionally authorize one local checkpoint of this workflow's reviewed changes on its own task branch, after validation and required served verification. Only attributed paths exactly as reviewed; no push, merge or deployment. Unchecked means a separate exact-content commit approval is required."}}
               if project_root is not None and settings.get("checkpoint_available") else {}),
            "project_root": str(project_root) if project_root is not None else None,
            "scope": store._dict(ticket.get("scope")).get("summary"),
            "acceptance_criteria": copy.deepcopy(ticket.get("acceptance_criteria")),
            "completion_policy": store.completion_policy(ticket),
            "correction_ceiling": settings["correction_ceiling"],
            **({"worker_readiness": settings["worker_readiness"]} if "worker_readiness" in settings else {}),
            "roles": copy.deepcopy(settings["roles"]), "sources": copy.deepcopy(settings["sources"]),
            "validation": ({"commands": [validation_description(s) for s in validation["test_suites"]],
                            "jsdom_path": validation.get("jsdom_path"), "scope": scope,
                            **({"freshness": [{"check": s["directory"] + "/" + s["pattern"],
                                               **s["freshness"]} for s in validation["test_suites"] if "freshness" in s]}
                               if any("freshness" in s for s in validation["test_suites"]) else {}),
                            **({"restoration": copy.deepcopy(validation["restoration"])} if "restoration" in validation else {}),
                            **({"readiness": copy.deepcopy(validation["readiness"])} if "readiness" in validation else {}),
                            **({"requires": copy.deepcopy(validation["requires"])} if "requires" in validation else {}),
                            **({"evidence": evidence} if evidence is not None else {})}
                           if validation else None),
            "permissions": {role: invocation_capabilities(role, settings)["summary"] for role in ROLES},
            **({"continuation": copy.deepcopy(settings["continuation"])} if "continuation" in settings else {}),
            **({'activation_terms': 'Run only this approved operation while all other tasks remain paused. A subsequent Stop revokes it.'}
               if settings.get('scoped_execution') else {}),
            **{key: copy.deepcopy(settings[key]) for key in ("unattended", "delivery", "budget", "complex", "budget_grant_id", "scoped_execution")
               if key in settings},
            **({"adopted_implementation": dict(copy.deepcopy(ticket["execution_adoption"]), note=(
                "No writer runs: this recorded implementation is the cycle's implement phase; validation, "
                "independent review and any bounded corrections still apply; passing them completes the task unless human acceptance was explicitly requested."))}
               if ticket.get("execution_adoption") else {})}


def _revisions_bookkeeping(ticket: dict, since: int, revision: int) -> bool:
    history = ticket.get("history") if isinstance(ticket.get("history"), list) else []
    own = {e.get("revision") for e in history if isinstance(e, dict) and (
        e.get("action") in BOOKKEEPING or (e.get("action") == "edit" and "changes" not in e))}
    return all(r in own for r in range(since + 1, revision + 1))


def authorization(ticket: dict, revision: int, digest: str, ledger: dict) -> tuple[str, str | None, str]:
    """(state, approval request id, why): authorized_grant, authorized_approval, stale, consumed or unauthorized."""
    approval = store._dict(ticket.get("approvals")).get("task_execute")
    if isinstance(approval, dict) and approval.get("request_id"):
        request_id = approval["request_id"]
        request = store._approved_request(ticket, request_id)
        bound = approval.get("revision")
        if not (store._positive(approval) and request is not None
                and request.get("binding_token") == approval.get("binding_token")
                and approval.get("execution_sha") == digest and isinstance(bound, int)
                and _revisions_bookkeeping(ticket, bound, revision)):
            return "stale", request_id, (f"execution approval {request_id} was granted for other task content or "
                                         "settings; a new approval is needed")
        if request_id in ledger.get("consumed", []):
            # A claim is not proof that a provider ran. Only a durably settled,
            # never-invoked claim can reuse its exact consent for a fresh claim.
            rows = [r for r in ledger.get("history") or [] if isinstance(r, dict)
                    and store._dict(r.get("authorization")).get("approval_request_id") == request_id]
            active = ledger.get("active")
            if active or not rows or any(r.get("outcome") != "launch_failed"
                                        or r.get("pre_provider_failure") is not True or r.get("attempts") for r in rows):
                return "consumed", request_id, f"execution approval {request_id} already started a workflow"
            last = rows[-1]
            limits = store._dict(store._dict(last.get("settings")).get("unattended"))
            if limits and _recovery(last).get("recovery_retries", 0) >= limits.get("recovery_retries", 0):
                return "consumed", request_id, "the approved worker recovery allowance is exhausted; additional retries need explicit authorization"
            return "authorized_approval", request_id, "existing consent; prior dispatch ended before any provider attempt"
        return "authorized_approval", request_id, "approved execution request"
    if store._dict(ticket.get("authorization")).get("granted") is True:
        return "authorized_grant", None, "execution authorization granted on the ticket"
    return "unauthorized", None, "nothing has authorized execution of this task"


def load_config(project_root: Path) -> dict:
    """The project's kickoff configuration, read from its harmony.json now (never a cached copy)."""
    try:
        raw = json.loads((Path(project_root) / "harmony.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        config = parse_config({})
        config["problem"] = f"harmony.json is unreadable ({exc}); kickoff is disabled"
        return config
    return parse_config(raw)


# --------------------------------------------------------------------------
# validation profile, invocation permissions and readiness checks
# --------------------------------------------------------------------------

SUITE_DIRECTORY_RE = re.compile(r"(?:\.workflow/)?[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")
SUITE_PATTERN_RE = re.compile(r"test_[A-Za-z0-9_]+\.py")
# A suite's explicit evidence binding (task_evidence derive): the task's n-th criterion and each test, qualified by
# the class its run names, that proves it.
PROVES_REF_RE = re.compile(r"AC[1-9][0-9]?")
PROVES_TEST_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.test[A-Za-z0-9_]*")
MAX_SUITES = 8
AUTH_REMEDY = "run `nlh doctor --check-auth` (read-only login status; no model call) before approving paid work"


def validation_shape(value: object, where: str = "validation", *, require_jsdom: bool = False) -> dict:
    """A validation profile's shape: 1..8 fixed unittest suites (no shell syntax) and an optional absolute
    jsdom node_modules path. Whether the paths exist is a readiness check, not a parse error."""
    keys = {"test_suites", "jsdom_path", "readiness", "requires", "restoration"}
    if not isinstance(value, dict) or set(value) - keys or "test_suites" not in value \
            or (require_jsdom and "jsdom_path" not in value):
        raise ExecutionError(f"{where} requires test_suites" + (" and jsdom_path" if require_jsdom else
                                                                  " (and optionally jsdom_path)"))
    if "restoration" in value:
        from harmony import environment_restoration
        try:
            environment_restoration.shape(value["restoration"])
        except ValueError as exc:
            raise ExecutionError(str(exc)) from None
    suites = value["test_suites"]
    if not isinstance(suites, list) or not 1 <= len(suites) <= MAX_SUITES:
        raise ExecutionError(f"{where} requires 1..{MAX_SUITES} test suites")
    for suite in suites:
        if not isinstance(suite, dict) or not {"directory", "pattern"} <= set(suite) <= {"directory", "pattern", "ui",
                                                                                          "proves", "creates", "project_check", "freshness"}:
            raise ExecutionError("each test suite requires directory and pattern (and optionally ui, proves and "
                                 "creates)")
        if "freshness" in suite:
            from harmony import validation_freshness
            try:
                validation_freshness.shape(suite["freshness"])
            except ValueError as exc:
                raise ExecutionError(str(exc)) from None
        if "ui" in suite and suite["ui"] is not True:
            raise ExecutionError("a test suite's ui marker may only be true: it covers served UI changes")
        if 'project_check' in suite:
            from harmony import project_setup
            try:
                expected = project_setup.adapter_suite(project_setup.command_shape(suite['project_check']))
                if {k: v for k, v in suite.items() if k != "freshness"} != expected:
                    raise ValueError('Generated project checks must retain their exact adapter path and command')
            except ValueError as exc:
                raise ExecutionError(str(exc)) from None
        proves = suite.get("proves", {})
        if not isinstance(proves, dict) or not all(
                isinstance(ref, str) and PROVES_REF_RE.fullmatch(ref) and isinstance(tests, list) and tests
                and all(isinstance(t, str) and PROVES_TEST_RE.fullmatch(t) for t in tests)
                for ref, tests in proves.items()):
            raise ExecutionError('a test suite\'s proves maps a criterion ("AC1") to the qualified tests that prove '
                                 'it (["Class.test_method"])')
        # The bound proof tests the approved implementation is to create: absent now, required to exist and pass.
        creates = suite.get("creates", [])
        bound = {t for tests in proves.values() for t in tests}
        if not (isinstance(creates, list) and ("creates" not in suite or creates)
                and all(isinstance(t, str) and t in bound for t in creates)):
            raise ExecutionError("a test suite's creates lists proof tests its proves binds (\"Class.test_method\") "
                                 "that the approved implementation is to create")
        if not isinstance(suite["directory"], str) or not SUITE_DIRECTORY_RE.fullmatch(suite["directory"]):
            raise ExecutionError("test directory must be a relative project path without shell syntax")
        if not isinstance(suite["pattern"], str) or not SUITE_PATTERN_RE.fullmatch(suite["pattern"]):
            raise ExecutionError("test pattern must name one test_*.py file")
    path = value.get("jsdom_path")
    if "jsdom_path" in value and not (isinstance(path, str) and Path(path).is_absolute()):
        raise ExecutionError(f"{where}.jsdom_path must be an absolute node_modules directory")
    if "readiness" in value:
        from harmony import project_setup
        probes = value["readiness"]
        if not isinstance(probes, list) or len(probes) > MAX_SUITES:
            raise ExecutionError("validation.readiness must list at most 8 read-only probes")
        for p in probes:
            if not isinstance(p, dict) or set(p) != {"argv", "cwd", "kind"} or p["kind"] not in (
                    "environment", "disposable_fixture", "read_only_measurement"):
                raise ExecutionError("each readiness probe requires argv, cwd and kind (environment, disposable_fixture or read_only_measurement)")
            try:
                project_setup.command_shape({k: p[k] for k in ("argv", "cwd")})
            except ValueError as exc:
                raise ExecutionError(str(exc)) from None
    if "requires" in value and (not isinstance(value["requires"], list) or any(
            k not in ("environment", "disposable_fixture", "read_only_measurement") for k in value["requires"])):
        raise ExecutionError("validation.requires lists environment, disposable_fixture and/or read_only_measurement dependencies")
    return copy.deepcopy(value)


def active_validation(settings: dict) -> dict | None:
    """The validation profile the invocations run with: an approved continuation's own, else the task's."""
    continuation = settings.get("continuation")
    if isinstance(continuation, dict) and continuation.get("validation"):
        return continuation["validation"]
    return settings.get("validation")


def validation_command(suite: dict) -> str:
    return "python3 -B -m unittest discover -s " + suite["directory"] + " -p " + suite["pattern"]


def validation_description(suite: dict) -> str:
    if suite.get('project_check'):
        from harmony import project_setup
        return project_setup.label(suite['project_check'])
    return validation_command(suite)


def focused_validation_command(suite: dict) -> str | None:
    check = suite.get('project_check') or {}
    from harmony.worker_readiness import native_runner
    if native_runner(check) == 'pytest':
        return f"python3 -B {suite['directory']}/{suite['pattern']} --focus"
    return None


def permission_args(role: str, settings: dict) -> list[str]:
    """The fixed, invocation-scoped permissions for running validation; no global settings or templates.

    Claude roles may run exactly the profile's commands; the Codex reviewer reads the project, writes
    temporary directories and binds loopback only. Without a profile: nothing beyond the base mode.
    """
    validation = active_validation(settings)
    if not validation:
        return []
    if settings["roles"][role]["provider"] == "codex":
        name = "continuation" if settings.get("continuation") else "validation"
        return ["-c", f'permissions.{name}.filesystem={{":root"="read",":tmpdir"="write",":slash_tmp"="write"}}',
                "-c", f'permissions.{name}.network={{enabled=true,allow_local_binding=true,'
                      'domains={"127.0.0.1"="allow","localhost"="allow"}}',
                "-c", "features.network_proxy=true", "-c", f'default_permissions="{name}"']
    if role in recorder.GUARDED_ROLES:
        return ["--allowedTools", *[f"Bash({validation_command(s)})" for s in validation["test_suites"]],
                *([f"Bash({worker_readiness_command()})"] if settings.get("worker_readiness") == 1 else []),
                *[f'Bash({command}:*)' for s in validation['test_suites']
                  if (command := focused_validation_command(s))]]
    return []  # a Claude reviewer stays in plan mode: it cannot run the suites (a readiness problem)


def normalized_invocations(settings: dict) -> dict:
    """Each role's argv with installation paths replaced, so an approval binds what may run, not where."""
    out = {}
    for role in ROLES:
        try:
            argv = build_invocation(role, settings)
        except (ExecutionError, KeyError, TypeError):
            out[role] = None
            continue
        out[role] = ["<release-guard>" if a == str(recorder.RELEASE_SETTINGS) else
                     "Bash(<worker-readiness>)" if a == f"Bash({worker_readiness_command()})" else a for a in argv]
    return out


def invocation_capabilities(role: str, settings: dict) -> dict:
    """What this role's actual invocation permits, read from its argv (never assumed from a profile name)."""
    try:
        argv = build_invocation(role, settings)
    except (ExecutionError, KeyError, TypeError):
        return {"role": role, "known": False, "edits": False, "commands": [], "temp_write": None,
                "loopback": None, "summary": f"{role}: invocation not buildable from the current settings"}
    commands = [a[len("Bash("):-1] for a in argv if a.startswith("Bash(") and a.endswith(")")]
    if argv[0] == "codex":
        profiled = any(a.startswith("default_permissions=") for a in argv)
        edits = role in recorder.GUARDED_ROLES and 'default_permissions="managed_write"' in argv
        summary = (f"{role}: Codex permission profile (project read-only, temporary directories writable, "
                   "loopback network only); runs the validation suites named in its prompt" if profiled else
                   f"{role}: Codex read-only sandbox; cannot write temporary directories or bind loopback, so it "
                   "cannot run the validation suites")
        if edits:
            summary = f'{role}: Codex scoped project edits, Git metadata and Harmony state read-only; temporary files and loopback validation allowed'
        return {"role": role, "known": True, "edits": edits, "commands": ["validation suites"] if profiled else [],
                "temp_write": profiled, "loopback": profiled, "summary": summary}
    mode = argv[argv.index("--permission-mode") + 1] if "--permission-mode" in argv else "default"
    guard = "--settings" in argv
    if mode == "plan":
        summary = f"{role}: Claude plan mode; read-only, runs no commands, so it cannot run the validation suites"
    else:
        summary = (f"{role}: Claude {mode} (" + ("file edits in this checkout" if mode == 'acceptEdits' else 'read tools and approved validation commands')
                   + (", release PR guard loaded" if guard else "") + "); shell commands allowed: "
                   + ("; ".join(commands) if commands else "none, so it cannot run the validation suites")
                   + ". Temporary directories and loopback follow Claude Code's own sandbox settings, unchanged")
    return {"role": role, "known": True, "edits": mode == "acceptEdits", "commands": commands,
            "temp_write": None, "loopback": None, "guard": guard, "summary": summary}


def environment_probe(project_root: Path, settings: dict) -> list[dict]:
    """Cheap local checks only (no network, no login, no model): executables on PATH, the interpreter the
    validation commands name, the suites' paths, jsdom and a writable temporary directory."""
    checks = []
    for provider in sorted({(settings["roles"][r] or {}).get("provider") for r in ROLES} - {None}):
        found = shutil.which(provider)
        checks.append({"id": f"executable:{provider}", "label": f"{provider} executable",
                       "state": "ok" if found else "problem",
                       "detail": f"{provider} found at {found}" if found else f"{provider} is not on PATH",
                       "remedy": None if found else f"install the {provider} CLI or put it on the Companion's PATH, "
                                                    "then restart Companion"})
    validation = active_validation(settings)
    if not validation:
        return checks
    python = shutil.which("python3")
    checks.append({"id": "interpreter", "label": "python3 interpreter", "state": "ok" if python else "problem",
                   "detail": f"python3 found at {python}" if python else "python3 is not on PATH",
                   "remedy": None if python else "put python3 on the Companion's PATH, then restart Companion"})
    root = Path(project_root)
    if settings.get("worker_readiness") == 1:
        from harmony import worker_readiness
        required, signals = worker_readiness.dependency_contract(root, validation)
        if not any(r.get("provider") == "codex" for r in settings.get("roles", {}).values()):
            required = sorted(set(required) | {"environment"})
        missing = set(required) - {p["kind"] for p in validation.get("readiness", [])}
        checks.append({"id": "worker_environment", "label": "worker environment dependency contract",
                       "state": "problem" if missing else "unknown",
                       "detail": ("Required read-only probes missing: " + ", ".join(sorted(missing))
                                  + ("; selected harness: " + ", ".join(signals[:5]) if signals else "") if missing else
                                  "Static dependency contract inspected. Actual sandbox/import and worker command access are checked after consent, before implementation."),
                       "remedy": "Declare exact read-only validation.readiness probes and fixture requirements; never substitute production databases" if missing else None})
    for suite in validation["test_suites"]:
        directory = root / suite["directory"]
        found = directory.is_dir() and any(directory.glob(suite["pattern"]))
        adapter_problem = None
        remedy = "correct execution.validation.test_suites in harmony.json"
        action = {}
        if suite.get('project_check'):
            from harmony import project_setup
            adapter_problem = project_setup.adapter_problem(root, suite)
            check = suite['project_check']
            executable = check['argv'][0]
            executable_found = ((root / check['cwd'] / executable).is_file() if '/' in executable
                                else shutil.which(executable))
            if not executable_found:
                adapter_problem = f'Project check executable {executable} is unavailable in {check["cwd"]}'
            if not (root / check['cwd']).resolve().is_relative_to(root.resolve()):
                adapter_problem = 'Project check directory leaves this repository'
            if not adapter_problem:
                try:
                    adapter_problem = project_setup.runtime_problem(root, check)
                except (OSError, ValueError, TypeError) as exc:
                    adapter_problem = f'Cannot inspect selected test environment: {exc}'
            if adapter_problem == project_setup.ADAPTER_MIGRATION:
                remedy = project_setup.ADAPTER_MIGRATION_REMEDY
                action = {"action": "migrate_project_checks"}
            elif adapter_problem == project_setup.ADAPTER_CHANGED:
                remedy = "restore the generated wrapper from a trusted source or explicitly configure a custom test suite"
            found = found and not adapter_problem
        checks.append({"id": f"suite:{suite['directory']}/{suite['pattern']}", "label": validation_command(suite),
                       "state": "ok" if found else "problem",
                       "detail": "suite found" if found else adapter_problem or f"{suite['directory']}/{suite['pattern']} does not exist in the project",
                       "remedy": None if found else remedy, **action})
    jsdom = validation.get("jsdom_path")
    if jsdom:
        found = (Path(jsdom) / "jsdom" / "package.json").is_file()
        checks.append({"id": "jsdom", "label": "jsdom", "state": "ok" if found else "problem",
                       "detail": f"jsdom found in {jsdom}" if found else f"{jsdom} has no jsdom/package.json",
                       "remedy": None if found else "install jsdom there or correct execution.validation.jsdom_path"})
    temp = tempfile.gettempdir()
    writable = os.access(temp, os.W_OK)
    checks.append({"id": "tmpdir", "label": "temporary directory", "state": "ok" if writable else "problem",
                   "detail": f"{temp} is writable" if writable else f"{temp} is not writable",
                   "remedy": None if writable else "set TMPDIR to a writable directory for Companion"})
    return checks


PROBE = environment_probe  # the default probe; tests substitute a simulated one


def capability_checks(project_root: Path, settings: dict, probe=None) -> list[dict]:
    """Whether the invocations that would run can validate the work: problem, ok or unknown, each with a remedy.

    Read from the actual argv. Nothing here proves authentication or arbitrary command permission.
    """
    checks = []
    validation = active_validation(settings)
    if validation:
        checks.append({"id": "validation", "label": "validation profile", "state": "ok",
                       "detail": "validation commands: " + "; ".join(validation_command(s)
                                                                    for s in validation["test_suites"]),
                       "remedy": None})
    else:
        checks.append({"id": "validation", "label": "validation profile", "state": "problem",
                       "detail": "no validation profile is configured, so the writer cannot run tests and the "
                                 "read-only reviewer cannot write temporary directories or bind loopback",
                       "remedy": "add execution.validation {test_suites: [{directory, pattern}], jsdom_path?} to "
                                 "harmony.json (or the task's execution_settings); it becomes part of what the "
                                 "execution approval covers"})
    complete = all(settings["roles"][r].get(k) for r in ROLES for k in FIELDS)
    for role in ROLES:
        if not complete:
            checks.append({"id": f"permissions:{role}", "label": f"{role} permissions", "state": "unknown",
                           "detail": "the role settings are incomplete; permissions cannot be derived",
                           "remedy": "complete the role configuration first"})
            continue
        cap = invocation_capabilities(role, settings)
        able = cap["temp_write"] if settings["roles"][role]["provider"] == "codex" else bool(cap["commands"])
        missing = []
        if validation and settings["roles"][role]["provider"] == "claude":
            missing = [validation_command(s) for s in validation["test_suites"]
                       if validation_command(s) not in cap["commands"]]
            able = able and not missing
        state = "ok" if able else ("problem" if validation else "unknown")
        remedy = None
        if not able:
            remedy = ("use the codex reviewer, which receives the validation permission profile"
                      if role == "reviewer" and settings["roles"][role]["provider"] != "codex"
                      else "configure execution.validation")
        if missing:
            remedy = (remedy + "; " if remedy else "") + "Use the exact approved validation command and regenerate the worker argv through build_invocation; do not widen permissions or start a paid probe"
        checks.append({"id": f"permissions:{role}", "label": f"{role} permissions", "state": state,
                       "detail": cap["summary"] + ("; missing exact command permission: " + "; ".join(missing) if missing else ""), "remedy": remedy})
    if complete:
        checks += (probe or PROBE)(project_root, settings)
    checks.append({"id": "authentication", "label": "provider authentication", "state": "unknown",
                   "detail": "not probed: no login or model call is made by a readiness check",
                   "remedy": AUTH_REMEDY})
    return checks


def capability_problems(project_root: Path, settings: dict, probe=None) -> list[str]:
    return [c["detail"] + (f" ({c['remedy']})" if c.get("remedy") else "")
            for c in capability_checks(project_root, settings, probe) if c["state"] == "problem"]


def _consent_problems(ticket: dict, active: dict) -> list[str]:
    """Whether the authorization a claimed workflow runs under still stands on the ticket now."""
    problems = []
    if store._dict(ticket.get("authorization")).get("granted") is not True:
        problems.append("execution authorization was withdrawn from the ticket")
    auth = active.get("authorization") or {}
    if auth.get("state") == "authorized_approval":
        # Its own consumed approval counts only for this workflow and the definition it was bound to.
        request_id = auth.get("approval_request_id")
        approval = store._dict(ticket.get("approvals")).get("task_execute")
        request = store._approved_request(ticket, request_id) if request_id else None
        if not (isinstance(approval, dict) and approval.get("request_id") == request_id and store._positive(approval)
                and request is not None and request.get("binding_token") == approval.get("binding_token")
                and approval.get("execution_sha") == active.get("execution_sha")):
            problems.append(f"the execution approval {request_id} this workflow started under was withdrawn or "
                            "replaced")
    return problems


# --------------------------------------------------------------------------
# evidence: the recorder's live proof and the task's worker lock
# --------------------------------------------------------------------------


def live_runs(runs_dir: Path | None) -> list[dict]:
    """The recorder's running snapshots with run_observability's live proof; none without a runs directory."""
    return run_observability.live_runs(Path(runs_dir)) if runs_dir is not None else []


def task_activity(live, task_id: object) -> list[dict]:
    """This task's recorder runs that are proven live, or whose liveness cannot be established.

    Proof comes from the recorder's records in the runs directory (whoever started
    them, ledger or not), never from a stage, an actor or a pid alone. A run whose
    recorder is gone, or whose pid provably belongs to another process, is not activity.
    """
    out = []
    for run in live or ():
        if str(run.get("task_id")) != str(task_id):
            continue
        proof = run.get("active") if isinstance(run.get("active"), dict) else {}
        if run.get("state") == "running" and proof.get("confirmed") is True:
            state = "running"
        elif run.get("state") != "interrupted" and proof.get("basis") in UNCERTAIN_BASES:
            state = "uncertain"
        else:
            continue
        out.append({"run_id": run.get("run_id"), "role": run.get("role"), "state": state,
                    "basis": proof.get("basis")})
    return out


def _activity_problem(activity: list[dict]) -> str | None:
    if not activity:
        return None
    return ("the recorder shows this task's run " + ", ".join(f"{a['run_id']} ({a['role']}) {a['state']}"
                                                         for a in activity)
            + "; nothing more starts while a run of it is live or not established as stopped")


def _worker_lock(workflow_dir: Path, task_id: int):
    """Take the task's worker lock without waiting: the open handle, or None while a holder lives.

    The kernel drops an flock when its last holder exits, so a lock that can be
    taken proves no worker (or recorder inheriting it) of this task is alive here.
    """
    path = Path(workflow_dir) / "executions" / f".{int(task_id)}.worker.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _worker_gone(workflow_dir: Path, task_id: int) -> bool:
    handle = _worker_lock(workflow_dir, task_id)
    if handle is None:
        return False
    handle.close()
    return True


def runner_lives(task_id: int, workflow_id: str) -> bool:
    """Whether another task_execution_runner.py process of this workflow (its worker, or the supervisor that outlives the
    worker's lock to advance the queue once it exits) still runs here. Reads only; an unreadable process table is
    treated as running, so nothing that waits on it is released on a guess."""
    try:
        done = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001 - unknown is not gone
        return True
    if done.returncode != 0:
        return True
    for line in done.stdout.splitlines():
        pid, *args = line.split()
        if pid == str(os.getpid()):
            continue  # the supervisor already waited for its worker and recorder locks
        if any(a.endswith("task_execution_runner.py") for a in args) and "--deliver" not in args \
                and _arg(args, "--task-id") == str(int(task_id)) and _arg(args, "--workflow-id") == workflow_id:
            return True
    return False


def _arg(args: list[str], flag: str) -> str | None:
    return args[args.index(flag) + 1] if flag in args[:-1] else None


DELIVERY_LOCK =".delivery.lock"  # held for one whole local activation and verification (task_evidence.deliver)


DELIVERY_TOKEN_ENV = "HARMONY_DELIVERY_TOKEN"  # given only to the activation command a held delivery runs


@contextlib.contextmanager
def delivery_lock(workflow_dir: Path, *, wait: bool = False, owner: str | None = None):
    """The checkout's local-delivery lock: yields True once held, or False when another holder has it (`wait` blocks
    until it is free instead). Order: delivery -> checkout -> board -> ledger; nothing holding a later lock waits on it.
    A holder naming an `owner` token records it in the lock file while it holds the lock (delivery_problem).
    """
    path = Path(workflow_dir) / "executions" / DELIVERY_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        try:
            if owner:
                handle.truncate(0)
                handle.write(owner)
                handle.flush()
            yield True
        finally:
            if owner:
                handle.truncate(0)
                handle.flush()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def delivery_activation(workflow_dir: Path, token: str, pid: int) -> None:
    """Record, in the held delivery lock, the process running that delivery's approved activation command. Only the
    holder calls it, while it holds the lock with `token` (task_evidence.activate)."""
    with contextlib.suppress(OSError), open(Path(workflow_dir) / "executions" / DELIVERY_LOCK, "r+") as handle:
        if handle.read().split("\n", 1)[0] == token:
            handle.seek(0)
            handle.truncate(0)
            handle.write(f"{token}\n{pid}")
            handle.flush()


def _parent(pid: int) -> int | None:
    try:
        if Path("/proc", str(pid), "stat").exists():
            return int(Path("/proc", str(pid), "stat").read_text().rsplit(")", 1)[1].split()[1])
        done = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        return int(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None
    except Exception:  # noqa: BLE001 - an unknown parent proves no descent: the delivery stays a reason to wait
        return None


def _descends_from(ancestor: int) -> bool:
    """Whether this process is `ancestor` or was started, at any depth, by it."""
    pid = os.getpid()
    for _ in range(64):
        if pid == ancestor:
            return True
        if pid is None or pid <= 1:
            return False
        pid = _parent(pid)
    return False


def delivery_problem(workflow_dir: Path) -> str | None:
    """Why no new writer may be admitted now: a reviewed result is being activated and verified locally. Reads only.

    Asking from inside the approved activation command that delivery runs, the delivery that started it is not a
    reason for it to stop: the command is told its token (DELIVERY_TOKEN_ENV), and the lock names its process, so a
    helper that probes with the service's own environment rebuilt (scripts/activate_runtime_candidate.py) is still
    recognised as part of it. Any other holder, writer or recorder still is a reason."""
    with delivery_lock(workflow_dir) as free:
        if free:
            return None
    try:
        held = (Path(workflow_dir) / "executions" / DELIVERY_LOCK).read_text(encoding="utf-8").split("\n")
    except OSError:
        held = [""]
    token = os.environ.get(DELIVERY_TOKEN_ENV)
    if token and held[0] == token:
        return None
    if held[0] and len(held) > 1 and held[1].isdigit() and _descends_from(int(held[1])):
        return None
    return "a reviewed result is being activated and verified locally; the checkout is handed on once that finishes"


def delivery_hold(board, exclude: int | None = None) -> str | None:
    """Why no writer other than task `exclude` may take the checkout now: a delivery is running, or another task's
    reviewed result is due for its local delivery and the checkout is still exactly what its review passed (a new
    writer would strand it). Reads only."""
    from harmony import task_evidence  # noqa: PLC0415 - imports this module
    return delivery_problem(board.workflow) or task_evidence.awaiting_delivery(board, exclude=exclude)


# --------------------------------------------------------------------------
# the task graph a workflow runs on
# --------------------------------------------------------------------------


def _load_graph(board, task_id: int) -> tuple[dict | None, str | None]:
    """(graph or None, problem): a graph that does not validate is kept as is and reported, never rewritten."""
    try:
        return _graphs(board).load(str(task_id)), None
    except (task_graph.Refused, OSError, ValueError) as exc:
        return None, f"the task graph does not validate ({exc}); it is kept as is and not used"


def _next_node(graph: dict) -> dict | None:
    """The phase this workflow runs next: a failed phase whose dependencies finished restarts, else a ready one."""
    states = {n["id"]: n["state"] for n in graph["nodes"]}
    for n in graph["nodes"]:
        if n["type"] in NODE_ROLES and n["state"] == "failed" and all(states[d] in task_graph.DONE for d in n["deps"]):
            return n
    return next((n for n in task_graph.startable(graph) if n["type"] in NODE_ROLES), None)


def follow_through_ceiling(graph: dict | None, row: dict | None, settings: dict) -> int | None:
    """The correction ceiling a budgeted follow-through (FOLLOW_THROUGH) laid out for `graph`, when `row` (the
    workflow that installed it) recorded doing so under these settings' ceiling and budget, else None. A
    zero-correction approval's follow-through graph allows one correction; restarting it under that unchanged
    approval continues it rather than reading the graph as another approval's."""
    if not (isinstance(graph, dict) and isinstance(row, dict) and settings.get("budget")):
        return None
    marker = store._dict(row.get("follow_through"))  # carried by every restart on the graph (carry_usage)
    if marker.get("graph") == graph.get("created_at") and marker.get("approved_ceiling") == settings["correction_ceiling"]:
        return marker.get("ceiling")
    return None


def graph_problems(graph: dict | None, settings: dict, row: dict | None = None) -> list[str]:
    """Why an existing task graph cannot carry this workflow now; none when it is compatible and ready.

    A compatible graph is continued as it stands (its history is kept); none is re-laid out. `row`, the workflow
    that last ran on it, lets a budgeted follow-through graph continue under the approval that installed it.
    """
    if graph is None:
        return []
    nodes = graph["nodes"]
    problems = []
    if not any(n["type"] == "release" for n in nodes):
        problems.append("its task graph has no release gate; this workflow always stops at one")
    ceiling = graph["config"]["correction_ceiling"]
    if ceiling != settings["correction_ceiling"] and ceiling != follow_through_ceiling(graph, row, settings):
        problems.append(f"its task graph allows {ceiling} correction(s) but the effective correction ceiling is "
                        f"{settings['correction_ceiling']}; set the task's execution_settings.correction_ceiling to "
                        f"{ceiling} to continue that graph")
    open_investigators = [n["id"] for n in nodes if n["type"] == "investigate" and n["state"] not in task_graph.DONE]
    if open_investigators:
        problems.append("its task graph has unfinished investigators (" + ", ".join(open_investigators)
                        + "); this workflow runs none: record or skip them first")
    running = [n["id"] for n in nodes if n["state"] == "running"]
    if running:
        problems.append("its task graph is active (" + ", ".join(running) + " running); Start never takes over a "
                        "running graph")
    blocked = [f"{n['id']} ({n['reason']})" for n in nodes if n["state"] == "blocked" and n["type"] in NODE_ROLES]
    if blocked:
        problems.append("its task graph has blocked phases: " + ", ".join(blocked) + "; unblock them first")
    if problems:
        return problems
    release = next(n for n in nodes if n["type"] == "release")
    if release["state"] == "completed":
        problems.append("its task graph's release gate is already completed; nothing is left to run")
    elif task_graph.ceiling_exhausted(graph):
        problems.append("its task graph's final review failed with no correction left: "
                        + task_graph.next_action(graph))
    elif task_graph.review_passed(graph):
        problems.append("a review in its task graph already passed; it awaits the release gate, nothing is left to "
                        "run")
    elif _next_node(graph) is None:
        problems.append("no phase of its task graph is ready: " + task_graph.next_action(graph))
    return problems


def reopened_cycle(ticket: dict, graph: dict | None) -> bool:
    """Whether `graph` is the finished cycle an explicit Reopen set aside (lifecycle.suppressed_cycle).

    Such a graph is history: it is never continued, and it completes nothing again. A newly authorized Start
    archives it byte for byte and lays out a new cycle (_begin_reopened_cycle). Reads only.
    """
    if graph is None or ticket.get("status") in ("DONE", store.CANCELLED) or store.cancellation_problem(ticket):
        return False
    cycle = store.finished_cycle(graph)
    return cycle is not None and cycle == store._dict(ticket.get("lifecycle")).get("suppressed_cycle")


REOPENED_APPROVAL = ("the task was reopened after its previous workflow cycle completed; that cycle's execution "
                     "approval covers only the completed work, so the revised work needs a fresh execution approval "
                     "(the completed graph is archived unchanged when the approved Start begins)")


REOPENED_GRAPH_CHANGED = ("the reopened task's graph changed after its execution approval was granted; that approval "
                          "covers only the graph it was bound to, so a new approval for the current offer is needed")
REOPEN_INTERRUPTED = ("the approved start of the reopened task's revised cycle was interrupted before a workflow was "
                      "claimed; nothing ran. Start again (Finish start on a card already In Progress): it finishes "
                      "that same transition under the approval it recorded (or under a new approval bound to the new "
                      "cycle's graph)")


def pending_reopen(ledger: dict) -> dict | None:
    """The journaled, not yet claimed transition from a reopened task's completed graph to its new cycle, or None."""
    journal = ledger.get("reopen_cycle")
    return journal if isinstance(journal, dict) else None


def _approval_bound_to_graph(ticket: dict, request_id: str | None, graph_raw: object) -> bool:
    """Whether the approved request `request_id` was bound to exactly this stored graph (revision and content)."""
    binding = store._dict(store._dict(store._approved_request(ticket, request_id) if request_id else None)
                          .get("binding"))
    current = store.current_binding(ticket, 0, graph_raw)
    return bool(binding) and all(binding.get(k) == current[k] for k in ("graph_revision", "graph_sha"))


def reopened_authorization(auth: tuple, ticket: dict, graph: dict | None, graph_raw: object = None,
                           ledger: dict | None = None) -> tuple:
    """`authorization` for a reopened task, elsewhere unchanged.

    On the completed cycle a Reopen set aside, only an execution approval granted since the Reopen and bound to
    exactly that stored graph starts the revised work: a standing ticket grant covers the completed cycle only, an
    approval bound before the Reopen is already stale (a reopen is not bookkeeping), and a graph changed after the
    approval makes it stale too. While a journaled transition (pending_reopen) waits for its claim, only the
    approval it recorded, or a later one bound to the new graph exactly, may finish it.
    """
    journal = pending_reopen(ledger or {})
    if journal is not None:
        if auth[0] == "authorized_approval" and (auth[1] == journal.get("approval_request_id")
                                                 or _approval_bound_to_graph(ticket, auth[1], graph_raw)):
            return auth
        state = {"authorized_grant": "unauthorized", "authorized_approval": "stale"}.get(auth[0], auth[0])
        return state, auth[1], REOPEN_INTERRUPTED
    if not reopened_cycle(ticket, graph):
        return auth
    if auth[0] == "authorized_approval":
        return auth if _approval_bound_to_graph(ticket, auth[1], graph_raw) else ("stale", auth[1],
                                                                                  REOPENED_GRAPH_CHANGED)
    return ("unauthorized" if auth[0] == "authorized_grant" else auth[0]), auth[1], REOPENED_APPROVAL


def dispatch_graph_problems(board, task_id: int, settings: dict, ticket: dict | None = None,
                            ledger: dict | None = None, *, approved: bool = False) -> list[str]:
    """Why the task's current graph cannot carry a new workflow with these settings (read only, never rewritten).

    The one check Start, approval dispatch and readiness share; no graph at all is fine (a new one is laid out),
    and so is the finished cycle a Reopen set aside, or a journaled transition from it (_begin_reopened_cycle
    checks either exactly under the graph lock before anything is written). Settings that cannot be offered for
    the graph that would run them (offer_problems) are refused too; an `approved` request keeps what it approved.
    """
    graph, why = _load_graph(board, task_id)
    if why:
        return [why]
    if ticket is not None:
        try:
            pending = pending_reopen(ledger if ledger is not None else Ledger(board.workflow, task_id).load())
        except ExecutionError as exc:  # fail closed: an unreadable ledger never lets a graph pass
            return [exc.message]
        if pending or reopened_cycle(ticket, graph):  # a new cycle is laid out with these settings
            return offer_problems(settings, None, approved=approved)
    row = None
    with contextlib.suppress(ExecutionError, store.StoreError, OSError, ValueError):
        known = ledger if ledger is not None else Ledger(board.workflow, task_id).load()
        row = known.get("active") or (known.get("history") or [None])[-1]
    return graph_problems(graph, settings, row) + offer_problems(settings, graph, approved=approved)


def _begin_reopened_cycle(board, task_id: int, ticket: dict, settings: dict, ledger: dict, ledger_store: "Ledger",
                          auth: tuple, request_id: str, now: str) -> tuple[dict | None, dict | None]:
    """At an authorized claim only, under the board and ledger locks: replace a reopened task's completed graph.

    Returns (the graph the claim binds to, the transition journal or None). Any other graph is returned as is.
    Under the graph lock and before anything is written, the approval must be bound to exactly the stored
    completed graph. The journal (approval, Start request, the replaced cycle and its bytes' sha256, the archive
    and the new graph's identity) is written to the ledger first; then archive (byte for byte) -> new graph ->
    (caller) ticket -> claim, which moves the journal into `reopened_cycles`. A retry after an interruption finds
    the journal and finishes exactly that transition, repeating no step; a graph or archive that matches neither
    side of it is refused and kept as is. Ledger history, consumed approvals and sequence are untouched.
    """
    source = board.workflow / "graphs" / f"{task_id}.json"
    with _graphs(board).locked(str(task_id)):
        graph, why = _load_graph(board, task_id)
        journal = pending_reopen(ledger)
        raw_bytes = source.read_bytes() if source.exists() else None
        if journal is None:
            if why or not reopened_cycle(ticket, graph):
                return graph, None
            if not (auth[0] == "authorized_approval"
                    and _approval_bound_to_graph(ticket, auth[1], json.loads(raw_bytes))):
                raise ExecutionError(REOPENED_GRAPH_CHANGED + "; nothing was archived or started", code=409)
            stamp = re.sub(r"[^0-9T]", "", str(graph.get("created_at")))
            archive = board.workflow / "executions" / str(task_id) / f"{task_id}-cycle-{stamp}.graph.json"
            adopted = adoption_problem(board, ticket)
            if adopted:
                raise ExecutionError(adopted + "; nothing was archived or started", code=409)
            journal = {"approval_request_id": auth[1], "request_id": request_id, "at": now,
                       "replaced_cycle": store.finished_cycle(graph),
                       "replaced_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                       "archive": os.path.relpath(archive, board.project_root),
                       "correction_ceiling": settings["correction_ceiling"], "graph_created_at": _stamp(),
                       **({"adopted_run": ticket["execution_adoption"]["run_id"]}
                          if ticket.get("execution_adoption") else {})}
            journal["graph_sha"] = _digest(_reopened_graph(task_id, journal))
            ledger["reopen_cycle"] = journal
            ledger_store.write(ledger)  # durable first: every later step is recognized from it
        archive = board.project_root / journal["archive"]
        if raw_bytes is not None and hashlib.sha256(raw_bytes).hexdigest() == journal["replaced_sha256"]:
            archive.parent.mkdir(parents=True, exist_ok=True)
            if archive.exists():
                if archive.read_bytes() != raw_bytes:
                    raise ExecutionError("an archive of the reopened task's completed graph already exists and "
                                         "differs; nothing was overwritten or started", code=409)
            else:
                with archive.open("xb") as handle:
                    handle.write(raw_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                store._fsync_directory(archive.parent)
            _graphs(board).write(_reopened_graph(task_id, journal))
        elif not (graph is not None and _digest(board.graph_raw(task_id)) == journal["graph_sha"]
                  and archive.is_file() and hashlib.sha256(archive.read_bytes()).hexdigest()
                  == journal["replaced_sha256"]):
            raise ExecutionError("the task graph or its archive changed during the interrupted start of the "
                                 "reopened cycle; both are kept as they are and nothing was started", code=409)
        fresh, why = _load_graph(board, task_id)
        if why or fresh is None:
            raise ExecutionError(f"the new cycle's graph cannot be read: {why}", code=409)
    return fresh, journal


def _reopened_graph(task_id: int, journal: dict) -> dict:
    """The new cycle's graph, exactly as its journal names it (so a retry lays out the identical graph)."""
    if journal.get("adopted_run"):
        return adopted_graph(task_id, correction_ceiling=journal["correction_ceiling"],
                             created_at=journal["graph_created_at"], run_ids=[journal["adopted_run"]])
    graph = task_graph.new_graph(str(task_id), correction_ceiling=journal["correction_ceiling"], investigators=0,
                                 release=True)
    graph["created_at"] = graph["updated_at"] = journal["graph_created_at"]
    return graph


def adopted_graph(task_id: object, *, correction_ceiling: int, created_at: str, run_ids: list[str],
                  evidence: list[str] = ()) -> dict:
    """A new cycle's fixed-shape graph whose implement phase is an already recorded writer run, applied with the
    graph's own transitions: its first startable node is review-1, so no writer runs again. Deterministic for a
    given journal (its stamps are the cycle's own), so a retry lays out the identical graph."""
    graph = task_graph.new_graph(str(task_id), correction_ceiling=correction_ceiling, investigators=0, release=True)
    graph["created_at"] = graph["updated_at"] = created_at
    task_graph.apply(graph, "start", "implement")
    task_graph.apply(graph, "complete", "implement", run_ids=list(run_ids), evidence=list(evidence))
    task_graph.node(graph, "implement").update(started_at=created_at, completed_at=created_at)
    return task_graph.validate(graph, str(task_id))


def follow_through_graph(old: dict, *, correction_ceiling: int, created_at: str, archive: str) -> dict:
    """A budgeted follow-through's graph (FOLLOW_THROUGH) after `old`, whose last review failed: implement is old's
    last writing phase (with `archive`, old's preserved bytes) and review-1 that failed review, both applied with the
    graph's own transitions, so its first startable node is correct-1: nothing that already ran runs again."""
    writing = [n for n in old["nodes"] if n["type"] in task_graph.WRITER_TYPES and n["state"] == "completed"]
    review = [n for n in old["nodes"] if n["type"] == "review" and n["state"] == "completed"][-1]
    graph = adopted_graph(old["task_id"], correction_ceiling=correction_ceiling, created_at=created_at,
                          run_ids=writing[-1]["run_ids"], evidence=[archive])
    task_graph.apply(graph, "start", "review-1")
    task_graph.apply(graph, "complete", "review-1", run_ids=list(review["run_ids"]),
                     evidence=task_graph.own_review_refs(old, review), outcome="fail")
    task_graph.node(graph, "review-1").update(started_at=review.get("started_at") or created_at,
                                              completed_at=review.get("completed_at") or created_at)
    return task_graph.validate(graph, str(old["task_id"]))


ADOPTION_KIND = "recorded-implementation/v1"


def recorded_writer_run(runs_dir: Path | None, task_id: int, run_id: str, *, not_before: str | None) -> tuple[dict | None, str | None]:
    """(the recorder's own final record of a successful writer run of this task, or None, and why not)."""
    record = _read_record(runs_dir, run_id)
    if record is None:
        return None, f"no readable recorder record of run {run_id!r}"
    if record.get("schema") != recorder.SCHEMA or record.get("run_id") != run_id:
        return None, f"{run_id}: the record is not that run's"
    if record.get("status") is not None:
        return None, f"{run_id}: the record is {record.get('status')}, not final"
    if str(record.get("task_id")) != str(task_id) or record.get("role") != "writer":
        return None, f"{run_id}: not a writer run of Task #{task_id}"
    cli = store._dict(store._dict(record.get("outcome")).get("cli"))
    if not (cli.get("value") == "success" and cli.get("exit_code") in (None, 0)):  # the recorder's own success rule
        return None, f"{run_id}: the run ended {cli.get('value')} (exit {cli.get('exit_code')}), not successfully"
    started, floor = _when(record.get("started_at")), _when(not_before) if not_before else None
    if started is None or (floor is not None and started < floor):
        return None, f"{run_id}: the run did not start after the task was reopened"
    return record, None


def adoption_problem(board, ticket: dict) -> str | None:
    """Why the ticket's recorded implementation cannot be this reopened cycle's implement phase, or None (none named,
    or it still holds exactly: same reopen, same record bytes)."""
    adoption = ticket.get("execution_adoption")
    if adoption is None:
        return None
    adoption = store._dict(adoption)
    reopened = store._dict(store._dict(ticket.get("lifecycle")).get("reopened")).get("at")
    if adoption.get("kind") != ADOPTION_KIND or not reopened or adoption.get("reopened_at") != reopened:
        return "the recorded implementation was adopted for an earlier reopen of this task; adopt it again"
    path = Path(board.project_root) / str(adoption.get("record"))
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return f"the adopted run's record {adoption.get('record')} cannot be read"
    if digest != adoption.get("record_sha256"):
        return f"the adopted run's record {adoption.get('record')} changed since it was adopted"
    return None


def _interrupted_reopen_kickoff(task_id: int, ticket: dict, board_state: dict, ledger: dict) -> dict | None:
    """The kickoff entry of a journaled reopened-cycle Start whose ticket was written but whose claim was not.

    Exactly: a pending journal, no active workflow, an In Progress card whose latest kickoff entry is the
    journal's own (its Start request, its archive, and the workflow id the next claim takes, under its approval
    when one was recorded) and nothing ran or was claimed since. Anything else is None. Reads only.
    """
    journal = pending_reopen(ledger)
    if journal is None or ledger.get("active") is not None or board_state.get("stage") != "In Progress" \
            or ticket.get("status") in ("DONE", store.CANCELLED):
        return None
    history = ticket.get("history") if isinstance(ticket.get("history"), list) else []
    entry = next((e for e in reversed(history) if isinstance(e, dict) and e.get("action") == "kickoff"), None)
    if not (entry and entry.get("outcome") == "dispatched" and entry.get("request_id") == journal.get("request_id")
            and entry.get("preserved_graph") == journal.get("archive")
            and entry.get("workflow_id") == f"{task_id}-w{int(ledger.get('sequence', 0)) + 1}"
            and entry.get("approval_request_id", journal.get("approval_request_id"))
            == journal.get("approval_request_id")):
        return None
    return entry


REOPEN_RECOVERY_REFUSED = ("the interrupted start of the reopened task's revised cycle cannot be finished under the "
                           "approval it recorded")


def _recover_reopen_claim(board, config: dict, task_id: int, ticket: dict, board_state: dict, ledger: dict,
                          entry: dict, *, request_id: str, live, probe, admit, now: str) -> dict:
    """Finish the claim of `_interrupted_reopen_kickoff`, under the board and ledger locks; the ticket is not written.

    Its kickoff entry is already the audit record, so nothing is appended to the history: the claim takes that
    entry's workflow id, Start request and the journal's approval, and consumes the approval once. It must still
    hold exactly (same definition, effective settings and approval; the journaled new graph and the archived bytes;
    no live or uncertain run and no worker alive). Otherwise a 409 refuses it and nothing is written.
    """
    journal = pending_reopen(ledger)
    activity = task_activity(live, task_id)
    if activity or not _worker_gone(board.workflow, task_id):
        why = _activity_problem(activity) or "a worker of this task is still alive"
        raise ExecutionError(f"Not started: {why}; the interrupted start is not finished over it", code=409)
    refused = (admit() if admit is not None else None) or delivery_hold(board, exclude=task_id)
    if refused:
        return {"task_id": task_id, "request_id": request_id, "dispatch": False, "replayed": False,
                "outcome": "not_admitted", "problems": [refused], "message": "Not started: " + refused}
    settings, problems = effective_settings(config, ticket)
    problems = definition_problems(ticket) + problems + capability_problems(board.project_root, settings, probe)
    digest = execution_digest(ticket, settings)
    auth = authorization(ticket, board_state["revision"], digest, ledger)
    if auth[0] != "authorized_approval" or auth[1] != journal["approval_request_id"]:
        problems.append(f"{auth[2]}; a current execution approval is needed, it is never assumed for changed work")
    if settings["correction_ceiling"] != journal["correction_ceiling"]:
        problems.append(f"the effective correction ceiling is {settings['correction_ceiling']}, not the "
                        f"{journal['correction_ceiling']} the approved start laid out")
    with _graphs(board).locked(str(task_id)):
        archive = board.project_root / journal["archive"]
        graph, why = _load_graph(board, task_id)
        if why or graph is None or _digest(board.graph_raw(task_id)) != journal["graph_sha"] \
                or not archive.is_file() \
                or hashlib.sha256(archive.read_bytes()).hexdigest() != journal["replaced_sha256"]:
            problems.append("the task graph or the archive of the completed cycle is not the one the approved start "
                            "recorded; both are kept as they are")
        else:
            problems += graph_problems(graph, settings)
    if problems:
        raise ExecutionError(f"Not started: {REOPEN_RECOVERY_REFUSED}: " + "; ".join(problems)
                             + ". Nothing was claimed or started; the card, graph, archive and ledger are kept as "
                               "they are", code=409)
    claimed = _claim(ledger, ticket, settings, digest, auth, journal["request_id"], now, graph)
    if claimed["workflow_id"] != entry["workflow_id"]:  # guarded by _interrupted_reopen_kickoff; never reached
        raise ExecutionError("the interrupted start's workflow id does not match its claim", code=409)
    _claimed_reopen(ledger, journal, claimed["workflow_id"])
    return {"task_id": task_id, "request_id": request_id, "settings": execution_offer(ticket, settings, digest),
            "dispatch": True, "replayed": False, "outcome": "dispatched", "recovered": True,
            "workflow_id": claimed["workflow_id"], "authorization": auth[0],
            "message": f"Finished the interrupted start: workflow {claimed['workflow_id']} is claimed under the "
                       "approval it recorded; it shows as running only once the recorder confirms the run"}


def _new_cycle_board(ticket: dict, new_board: dict, entry: dict, workflow_id: str) -> None:
    """A reopened task's new cycle: board text the previous workflow's own hold wrote is not its next step.

    Only a gate or next action still exactly the text of `lifecycle.workflow_hold` (an earlier workflow's placement)
    is replaced, in the claim's own kickoff entry (which keeps the replaced text under `previous`); a human edit, a
    ticket blocker or a pending approval is left as it is. Presentation only: nothing is granted or placed.
    """
    hold = store._dict(store._dict(ticket.get("lifecycle")).get("workflow_hold"))
    if not hold or hold.get("workflow_id") == workflow_id or store._has_blocker(ticket.get("blocker")) or any(
            isinstance(r, dict) and r.get("state") == "pending" for r in ticket.get("approval_requests") or []):
        return
    fields = [k for k in ("gate", "next_action") if not store._is_unknown(new_board.get(k))
              and new_board.get(k) == hold.get(k)]
    if not fields:
        return
    entry["previous"] = {k: new_board[k] for k in fields}
    if "gate" in fields:
        new_board["gate"] = store.UNKNOWN
    if "next_action" in fields:
        new_board["next_action"] = (f"Workflow {workflow_id} runs the reopened task's revised work as a new cycle: "
                                    "await the recorder's confirmation, its implementation and independent review, "
                                    "then a new final review of this cycle.")
    entry["board_fields"] = sorted(set(entry.get("board_fields") or []) | set(fields))


def _claimed_reopen(ledger: dict, journal: dict | None, workflow_id: str) -> dict:
    """The claim finished the journaled transition: keep its record in `reopened_cycles`. Returns kickoff extras."""
    if journal is None:
        return {}
    ledger["reopened_cycles"] = (ledger.get("reopened_cycles") or []) + [{**journal, "claimed": workflow_id}]
    ledger["reopen_cycle"] = None
    return {"preserved_graph": journal["archive"]}


# The execution contract a claim is made under. Claims without `contract` predate readiness (Task89): they keep
# their original guards, settings and digest. Any other value is unsupported and fails closed.
CLAIM_CONTRACT = 2


def is_legacy_claim(active: dict) -> bool:
    return "contract" not in active


def claim_contract_problem(active: dict) -> str | None:
    if is_legacy_claim(active) or active["contract"] == CLAIM_CONTRACT:
        return None
    return (f"the claimed workflow uses execution contract {active['contract']!r}, which this version does not "
            f"support (supported: {CLAIM_CONTRACT} or a pre-readiness claim); nothing is started from it")


def _graph_stop(graph: dict) -> tuple[str, str] | None:
    """Where the workflow ends on this graph now, or None while a phase is ready to run."""
    release = task_graph.node(graph, "release")
    if release["state"] == "completed":
        return "completed", "release gate completed"
    if task_graph.ceiling_exhausted(graph):
        return "review_failed", task_graph.next_action(graph)
    if _next_node(graph) is None:
        if release in task_graph.ready_nodes(graph):
            return "awaiting_gate", "independent review passed; awaiting verified local completion or explicitly required human acceptance"
        return "stopped", "no phase can start: " + task_graph.next_action(graph)
    return None


def _gate_reason(active: dict, stop: tuple[str, str]) -> tuple[str, str]:
    """A passed code review whose validation is still pending never reads as a plain pass at its gate."""
    if stop[0] != "awaiting_gate":
        return stop
    from harmony import task_evidence  # noqa: PLC0415 - reads the claim only
    due = task_evidence.live_due(active)
    if due["uncollectable"]:
        return stop[0], task_evidence.uncollectable_hold(active)
    if due["checks"]:
        return stop[0], ("independent code review passed; validation is pending: the live checks "
                         + ", ".join(due["checks"]) + " run against the locally activated reviewed result before "
                         "the release gate can be offered for human approval")
    return stop


def preflight(board, config: dict, task_id: int, active: dict, activity: list[dict],
              probe=None) -> tuple[list[str], dict]:
    """Everything a provider start of this workflow needs, re-read now. Returns (problems, current ticket).

    The claim's snapshot is never trusted on its own: the canonical ticket and
    the current configuration and overrides must still produce the claimed
    digest, the authorization must still stand, the claimed invocations must
    still be able to validate here, and nothing else may run.
    """
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    ticket = board.read_ticket(task_id)
    legacy = is_legacy_claim(active)
    settings, problems = effective_settings(config, ticket, legacy=legacy, claim=active)
    from . import task_transition
    auth = active.get('authorization') or {}
    scope_problem = task_transition.scoped_authority_problem(board, task_id, settings,
        (auth.get('state'), auth.get('approval_request_id'), auth.get('basis')))
    if scope_problem:
        problems.append(scope_problem)
    project_problem = (None if task_transition.scoped_allowed(board, task_id, active.get("settings"))
                       else project_settings.managed_problem(board, task_id))
    problems = definition_problems(ticket) + dependency_problems(board, ticket) + problems
    if project_problem:
        problems.append(project_problem)
    unsupported = claim_contract_problem(active)
    if unsupported:
        problems.append(unsupported)
    elif not legacy:  # a pre-readiness claim keeps its original guards; it is never re-judged by the new contract
        if isinstance(active.get("settings"), dict) and isinstance(active["settings"].get("roles"), dict):
            problems += capability_problems(board.project_root, active["settings"], probe)
        else:
            problems.append("the claimed workflow records no usable settings; nothing is started from it")
    if not problems and execution_digest(ticket, settings) != active.get("execution_sha"):
        problems.append("the task's title, scope, acceptance criteria or effective role settings changed after "
                        "Start; the consent this workflow holds does not cover the changed work")
    problems += _consent_problems(ticket, active)
    from . import task_budget
    budget_authority = task_budget.authority_problem(board, task_id, active)
    if budget_authority:
        problems.append(budget_authority)
    graph, why = _load_graph(board, task_id)
    if why:
        problems.append(why)
    elif active.get("graph_created_at") is None:
        if graph is not None:
            problems.append("a task graph appeared after Start; it is kept and not used by this workflow")
    elif graph is None or graph["created_at"] != active["graph_created_at"] \
            or graph["revision"] != active.get("graph_revision"):
        problems.append("the task graph changed outside this workflow since its last step; it is kept as is")
    problem = _activity_problem(activity)
    if problem:
        problems.append(problem)
    return problems, ticket


# --------------------------------------------------------------------------
# ledger
# --------------------------------------------------------------------------


class Ledger:
    def __init__(self, workflow_dir: Path, task_id: int):
        self.dir = Path(workflow_dir) / "executions"
        self.task_id = int(task_id)
        self.path = self.dir / f"{self.task_id}.json"

    @contextlib.contextmanager
    def locked(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / f".{self.task_id}.lock", "a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def load(self) -> dict:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"kind": LEDGER_KIND, "task_id": self.task_id, "revision": 0, "sequence": 0, "requests": {},
                    "pending_intent": None, "active": None, "history": [], "consumed": []}
        except (OSError, ValueError) as exc:
            raise ExecutionError(f"Task #{self.task_id}: execution ledger unreadable ({exc}); it is not overwritten",
                                 code=409) from None
        if not isinstance(doc, dict) or doc.get("kind") != LEDGER_KIND or doc.get("task_id") != self.task_id:
            raise ExecutionError(f"Task #{self.task_id}: execution ledger has an unsupported shape", code=409)
        return doc

    def write(self, doc: dict) -> None:
        doc["revision"] = int(doc.get("revision", 0)) + 1
        self.dir.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(self.dir), prefix=f".{self.path.name}.",
                                             suffix=".tmp", delete=False)
        try:
            with handle:
                handle.write(json.dumps(doc, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(handle.name, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(handle.name)
            raise
        store._fsync_directory(self.dir)


def _remember(ledger: dict, request_id: str, fingerprint: str, outcome: dict, now: str, *, expected_revision=None) -> None:
    original_revision = expected_revision if expected_revision is not None else store._dict(ledger["requests"].get(request_id)).get("expected_revision")
    ledger["requests"][request_id] = {"fingerprint": fingerprint, "at": now, "outcome": copy.deepcopy(outcome)}
    if type(original_revision) is int:
        ledger["requests"][request_id]["expected_revision"] = original_revision
    if len(ledger["requests"]) > MAX_REQUESTS:
        for old in sorted(ledger["requests"], key=lambda k: ledger["requests"][k]["at"])[:-MAX_REQUESTS]:
            del ledger["requests"][old]


def _settle_start_ticket(board, task_id: int, ledger: dict, ledger_store) -> None:
    """Finish a Start's exact ticket write after interruption, under board -> ledger locks.

    The claim and request identity are durable before the ticket changes. No
    dispatcher may use that claim until this journal is settled. Never replace
    newer content; an already-written audit prefix proves the write succeeded.
    """
    pending = ledger.get("pending_ticket_commit")
    if not pending:
        return
    ticket = board.read_ticket(task_id)
    barrier = cancel_barrier(board, task_id, ledger)
    if barrier:
        ledger["requests"][pending["request_id"]]["ticket_commit"] = {"state": "cancelled", "reason": barrier}
    else:
        target = pending["ticket"]
        history = ticket.get("history") or []
        intended = target.get("history") or []
        committed = bool(intended) and history[:len(intended)] == intended
        if not committed:
            if _digest(ticket) != pending["base_sha"]:
                raise ExecutionError("Start's durable ticket write conflicts with newer content. Nothing was dispatched. "
                                     "Inspect the retained Start operation; use supported Cancel if discarding it, "
                                     "then reassess the newer task. No additional approval can resolve this write conflict.", code=409)
            store._replace_atomically(board.tickets / f"{task_id}.json", target)
    ledger.pop("pending_ticket_commit", None)
    ledger_store.write(ledger)


def _commit_start(board, task_id, ledger, ledger_store, ticket, doc, request_id, fingerprint, outcome, now, *, expected_revision=None):
    entry = (doc.get("history") or [{}])[-1]
    if doc is not ticket and entry.get("action") == "kickoff" and entry.get("preserved_graph"):
        # Reopened cycles already have their archive/graph/ticket/claim journal
        # and exact recovery path. Preserve its write boundaries and evidence.
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
        _remember(ledger, request_id, fingerprint, outcome, now, expected_revision=expected_revision)
        ledger_store.write(ledger)
        return
    _remember(ledger, request_id, fingerprint, outcome, now, expected_revision=expected_revision)
    if doc is not ticket:
        ledger["pending_ticket_commit"] = {"request_id": request_id, "base_sha": _digest(ticket),
                                           "ticket": copy.deepcopy(doc)}
        ledger_store.write(ledger)
        _settle_start_ticket(board, task_id, ledger, ledger_store)
    else:
        ledger_store.write(ledger)


def _finish(ledger: dict, outcome: str, reason: str | None, now: str) -> None:
    active = ledger.get("active")
    if not active:
        return
    ledger["history"] = (ledger.get("history") or []) + [{
        "workflow_id": active["workflow_id"], "request_id": active.get("request_id"), "outcome": outcome,
        "reason": reason, "claimed_at": active.get("claimed_at"), "ended_at": now,
        "attempts": copy.deepcopy(active.get("attempts") or []), "settings": copy.deepcopy(active.get("settings")),
        **({key: copy.deepcopy(active[key]) for key in ("recovery", "evidence_plan", "validation_recovery",
                                                         "delivery_base", "graph_created_at", "budget_graphs", "follow_through",
                                                         "decision_resolution", "restored_scope_save", "authorization", "execution_sha",
                                                         "pre_provider_failure", "started_at", "budget_grant", "transition_id", "dispatch_failures")
            if active.get(key)})}]
    ledger["active"] = None


def _limits(active: dict) -> dict | None:
    """The unattended limits this claim's approval covers, or None for a claim that has none."""
    limits = store._dict(active.get("settings")).get("unattended")
    return limits if isinstance(limits, dict) else None


def evidence_enabled(active: dict) -> bool:
    """Whether Harmony collects, reuses and verifies this claim's validation evidence itself before a review or a
    correction is spent: its approval carries unattended limits or a time/spend budget (the shared default policy),
    or its validation profile declares proof tests the approved implementation is to create (a suite's `creates`),
    which only Harmony's own collection can hold to existing and passing. Retry counts stay _limits' own: a budget
    or a declaration without unattended limits collects once and retries nothing."""
    settings = store._dict(active.get("settings"))
    return bool(_limits(active) or settings.get("budget") or declares_created_proof(settings))


def declares_created_proof(settings: dict) -> bool:
    """Whether the active validation profile binds proof tests the approved implementation is to create."""
    return any(isinstance(suite, dict) and suite.get("creates")
               for suite in (active_validation(settings) or {}).get("test_suites") or [])


def _recovery(active: dict) -> dict:
    return active.get("recovery") or {"validation_retries": 0, "recovery_retries": 0, "events": []}


def _recovery_event(active: dict, kind: str, reason: str, now: str, *, spend: str | None = None, **detail) -> dict:
    """One line of the workflow's recovery record: a retry (`spend` names its limit) or an escalation, with what
    it was classified as and the evidence that says so in `detail`."""
    recovery = copy.deepcopy(_recovery(active))
    if spend:
        recovery[spend] += 1
    recovery["events"].append({"kind": kind, "reason": reason[:1500], "at": now, **detail})
    return recovery


def _backoff(retry: int, queue_path=None) -> None:
    if RECOVERY_BACKOFF_S > 0:
        if queue_path is None:
            time.sleep(RECOVERY_BACKOFF_S * retry)
            return
        from harmony import orchestration_stop
        deadline = time.monotonic() + RECOVERY_BACKOFF_S * retry
        while time.monotonic() < deadline and not orchestration_stop.requested(queue_path):
            time.sleep(max(0, min(.1, deadline - time.monotonic())))


WORKER_ENDED = "the workflow worker ended"
TRANSIENT_OUTCOMES = ("failed", "launch_failed")  # a phase that provably ended without a usable result
RETRYABLE_ATTEMPTS = ("failed", "no_verdict", "refused", "launch_failed")
REVIEW_BLOCKED = "Review failed; correction limit reached."
REPEAT_BLOCKED = "Review repeated an unchanged finding; automatic corrections stopped."
DECISION_BLOCKED = "Review asked for a scope or permission decision; automatic corrections stopped."
REFUTED_BLOCKED = "Review findings are contradicted by current passing evidence; automatic corrections stopped."
# The ticket blockers a bounded continuation (its own new approval) may clear
EXHAUSTED_BLOCKERS = (REVIEW_BLOCKED, REPEAT_BLOCKED, DECISION_BLOCKED, REFUTED_BLOCKED)
NO_PROGRESS = "no_progress"  # the recovery event of a review that repeated its finding on an unchanged checkout
DIAGNOSIS = "diagnosis"  # the recovery event of a finding repeated after a correction that did change the checkout
DECISION_ESCALATION = "decision"  # the recovery event of a review that asked for a scope or permission decision
FOLLOW_THROUGH = "follow_through"  # the recovery event of a budgeted workflow continuing past its graph's last round
CLAIM_REFUTED = "claim_refuted"  # the recovery event of a review whose every code finding current evidence contradicts


def _review_doc(board, task_id: int, run_id: str) -> dict | None:
    """A recorded independent review's own failed verdict; None when it cannot be read or is a validation record."""
    try:
        doc = json.loads((board.workflow / "executions" / str(task_id) / f"{run_id}.review.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("source") == "validation" or doc.get("verdict") != "fail":
        return None
    return doc


def _review_summary(board, task_id: int, run_id: str) -> str | None:
    """A recorded independent review's own summary; None when it cannot be read or is a validation record."""
    summary = (_review_doc(board, task_id, run_id) or {}).get("summary")
    return summary.strip() if isinstance(summary, str) and summary.strip() else None


def _review_identity(board, task_id: int, run_id: str) -> tuple | None:
    """What a recorded failed review found: its summary and its typed findings, as recorded. Two reviews repeat
    each other when they find the same thing (task_recovery.same_failure: a restated finding is the same finding),
    so a review that names a different finding, or one more or one fewer, is never a repeat."""
    summary = _review_summary(board, task_id, run_id)
    if summary is None:
        return None
    findings = typed_findings((_review_doc(board, task_id, run_id) or {}).get("findings")) or []
    return summary, tuple((f["kind"], f["criterion"], f["summary"]) for f in findings)


def finding_progress(board, task_id: int, attempts: list[dict], events: list | tuple = ()) -> dict | None:
    """Before a correction: {"stop": reason} when another correction would repeat an ineffective one
    (repeated_finding), or when the last review repeats a finding this workflow already diagnosed (`events`, its
    recovery events) after the correction that diagnosis guided; {"diagnose": note, "run_id": the review} when the
    last review repeated the one before it although the correction between them changed the checkout, else None.

    A correction that changes the checkout keeps the whole correction budget; what it gets instead is one targeted
    diagnosis of the unchanged finding in its prompt. When that changed approach still leaves the finding, the work
    stops with the finding as its blocker instead of recycling correction and review to the ceiling.
    """
    repeated = repeated_finding(board, task_id, attempts)
    if repeated:
        return {"stop": repeated}
    reviews = [a for a in attempts if a.get("role") in ("reviewer", "validator") and a.get("state") == "recorded"]
    if len(reviews) < 2:
        return None
    earlier, last = reviews[-2], reviews[-1]
    if 'validator' in (earlier.get('role'), last.get('role')) and (
            not earlier.get('runtime_identity') or earlier['runtime_identity'] != last.get('runtime_identity')):
        return None
    between = attempts[attempts.index(earlier) + 1:attempts.index(last)]
    if not any(a.get("role") == "correction" for a in between):
        return None
    identity = _judged(board, task_id, last["run_id"])
    if not task_recovery.same_failure(identity, _judged(board, task_id, earlier["run_id"])):
        return None
    for event in events:
        diagnosed = event.get("run_id") if isinstance(event, dict) and event.get("kind") == DIAGNOSIS else None
        if diagnosed and diagnosed != last["run_id"] and task_recovery.same_failure(
                identity, _judged(board, task_id, diagnosed)):
            at = next((a["node"] for a in attempts if a.get("run_id") == diagnosed), diagnosed)
            return {"stop": f"{last['node']} still reports the finding Harmony diagnosed at {at}: the correction that "
                            "diagnosis guided changed the checkout but not the finding, so another correction would "
                            f"recycle correction and review without progress. Finding: {identity[0][:600]}. Decide "
                            "what it needs (a changed approach, a scope revision, or the decision or access the "
                            "correction lacks) before authorizing a bounded continuation."}
    rounds = sum(a.get("role") == "correction" and a.get("state") == "recorded" for a in attempts)
    summary = str(identity[1]) if identity[0] == 'validation' else identity[0]
    return {"run_id": last["run_id"], "diagnose": task_recovery.diagnosis_note(summary, rounds)}


def decision_needed(board, task_id: int, attempts: list[dict], recovery: dict) -> dict | None:
    """The last recorded review's scope or permission `decision` findings, unless this workflow already escalated
    that review. The escalation is a hold that only a new, explicitly approved workflow lifts (resolves_decision)."""
    reviews = [a for a in attempts if a.get("role") == "reviewer" and a.get("state") == "recorded"]
    if not reviews:
        return None
    last = reviews[-1]
    if any(e.get("kind") == DECISION_ESCALATION and e.get("run_id") == last["run_id"]
           for e in recovery.get("events") or [] if isinstance(e, dict)):
        return None
    findings = typed_findings((_review_doc(board, task_id, last["run_id"]) or {}).get("findings")) or []
    decisions = [f for f in findings if f["kind"] == "decision"]
    return {"run_id": last["run_id"], "node": last["node"], "findings": decisions} if decisions else None


def decision_escalated(row: dict | None) -> dict | None:
    """The last scope or permission escalation this workflow recorded ({kind, run_id, node, at, ...}), or None."""
    events = store._dict(store._dict(row).get("recovery")).get("events") or []
    resolved = {e.get('decision_sha') for e in events if isinstance(e, dict)
                and e.get('kind') in ('environment_resolution', 'decision_resolution')}
    return next((e for e in reversed(events) if isinstance(e, dict) and e.get("kind") == DECISION_ESCALATION
                 and _digest(e) not in resolved), None)


def held_decision(board, task_id: int, row: dict | None) -> dict | None:
    """The scope or permission question `row` stopped on: its recorded escalation, or a recorded review's decision
    findings that a lost worker never escalated. None when there is neither. Reads only."""
    hold = decision_escalated(row)
    if hold or not isinstance(row, dict) or not isinstance(row.get("attempts"), list):
        return hold
    attempts = [a for a in row["attempts"] if isinstance(a, dict)]  # a malformed entry is never read as a review
    decision = decision_needed(board, task_id, attempts, _recovery(row))
    return {"kind": DECISION_ESCALATION, "run_id": decision["run_id"], "node": decision["node"]} if decision else None


def decision_binding(workflow_id: str, hold: dict) -> dict:
    """What an approval offer names as the exact question it resolves: the held workflow and its review."""
    return {"workflow_id": workflow_id, "run_id": hold.get("run_id"), "node": hold.get("node")}


def resolves_decision(ticket: dict, binding: dict, auth: tuple) -> bool:
    """Whether `auth` is an execution approval whose offer named exactly this held question before it was approved.

    A workflow that stopped on a scope or permission question never resumes under the consent it held before the
    question arose: a generic Start or the queue's recovery leaves the hold in place. Only an approval of an offer
    that carries `resolves_decision` equal to `binding` (the workflow and review run) resolves it, bound like every
    approval to the scope and settings as they now stand; no timestamp stands in for that link. The workflow it
    starts records which review run it resolved (`decision_resolution`)."""
    if auth[0] != "authorized_approval" or not auth[1]:
        return False
    request = store._approved_request(ticket, auth[1]) or {}
    return store._dict(request.get("execution_offer")).get("resolves_decision") == binding


def _record_resolution(claimed: dict, held: dict | None, hold: dict | None, auth: tuple, now: str) -> None:
    """The durable record, on the workflow an approval started, of which escalated question it resolved."""
    if hold:
        claimed["decision_resolution"] = {"workflow_id": held["workflow_id"], "run_id": hold.get("run_id"),
                                          "node": hold.get("node"), "approval_request_id": auth[1], "at": now}


def _continue_claim(ledger, claimed, previous, graph, hold, auth, now):
    """Start and approval callbacks preserve the same operation's consumption and decisions."""
    _carry_retries(claimed, previous, graph)
    carry_usage(claimed, previous)
    if previous and previous.get("pre_provider_failure") and _limits(claimed):
        if _recovery(claimed)["recovery_retries"] >= _limits(claimed)["recovery_retries"]:
            raise ExecutionError("The approved worker recovery allowance is exhausted; authorize a specific additional retry allowance before another dispatch", code=409)
        claimed["recovery"] = _recovery_event(claimed, "worker_retry", "retry of a proven pre-provider dispatch failure",
                                               now, spend="recovery_retries", previous_workflow=previous["workflow_id"])
    ledger.pop("continuation_workflow", None)
    _record_resolution(claimed, previous, hold, auth, now)


def _carry_retries(claimed: dict, replaced: dict | None, graph: dict | None) -> None:
    """A claim that replaces a workflow on the same graph spends the same unattended retries: the counts already
    used carry over (a new approval never refills them). The replaced workflow's events stay in its history row; a
    claim on another graph (a new cycle) starts its own count. The budget's earlier graphs carry over the same way."""
    if not replaced or replaced.get("graph_created_at") != (graph or {}).get("created_at"):
        return
    carry_usage(claimed, replaced)
    used = _recovery(replaced)
    if used.get("validation_retries") or used.get("recovery_retries"):
        claimed["recovery"] = {"validation_retries": int(used.get("validation_retries") or 0),
                               "recovery_retries": int(used.get("recovery_retries") or 0), "events": [],
                               "carried_from": replaced["workflow_id"]}


def carry_usage(claimed: dict, previous: dict | None) -> None:
    """A claim that continues an earlier workflow of the task (a restart on its graph, an approved continuation, a
    return for corrections or a validation-only recovery on a new one) keeps counting what that workflow's approval
    chain already used: the graphs whose provider runs its budget covers (`budget_graphs`) carry over, so continuing
    never starts the budget afresh. The claim's own graph is always counted, so it is not listed."""
    if not isinstance(previous, dict):
        return
    if previous.get("budget_grant") and not claimed.get("budget_grant"):
        claimed["budget_grant"] = copy.deepcopy(previous["budget_grant"])
    graphs = [g for g in [*(previous.get("budget_graphs") or []), previous.get("graph_created_at")]
              if isinstance(g, str) and g != claimed.get("graph_created_at")]
    if graphs:
        claimed["budget_graphs"] = list(dict.fromkeys(graphs))
    marker = previous.get("follow_through")
    if isinstance(marker, dict) and marker.get("graph") == claimed.get("graph_created_at"):
        claimed["follow_through"] = copy.deepcopy(marker)  # a restart on the follow-through graph continues it


def _settle_graph_transition(board, task_id, ledger, ledger_store):
    """Complete a budgeted rollover from its durable journal, under the ledger lock; no provider admission."""
    from . import task_transition
    active = ledger.get("active") or {}
    journal = active.get("pending_graph_transition")
    if not journal:
        return False
    archive = (board.project_root / journal["archive"]).resolve()
    if not archive.is_relative_to((board.workflow / "executions" / str(task_id)).resolve()):
        raise ExecutionError("Graph transition archive is outside this task's evidence", code=409)
    old = task_graph.validate(json.loads(journal["old_bytes"]), str(task_id))
    if _digest(old) != journal["old_sha"] or old["created_at"] != journal["old_created_at"]:
        raise ExecutionError("Graph transition source bytes conflict with its journal", code=409)
    new = task_graph.validate(copy.deepcopy(journal["new_graph"]), str(task_id))
    gstore = _graphs(board)
    with gstore.locked(str(task_id)):
        graph = gstore.load(str(task_id))
        if graph is None or _digest(graph) not in (journal["old_sha"], _digest(new)):
            raise ExecutionError("Graph transition conflicts with current graph; no state overwritten", code=409)
        task_transition.preserve_graph(archive, journal["old_bytes"].encode())
        if _digest(graph) == journal["old_sha"]:
            gstore.write(new)
    active.update(graph_created_at=new["created_at"], graph_revision=new["revision"],
        segment_start=journal["segment_start"],
        budget_graphs=list(dict.fromkeys([*(active.get("budget_graphs") or []), journal["old_created_at"]])),
        recovery=_recovery_event(active, FOLLOW_THROUGH, journal["reason"], journal["at"],
            classification=task_recovery.CODE_DEFECT, node=journal["node"], run_id=journal["run_id"],
            archive=journal["archive"], corrections=journal["corrections"]),
        follow_through={"graph": new["created_at"], "ceiling": new["config"]["correction_ceiling"],
                        "approved_ceiling": active["settings"]["correction_ceiling"]})
    operation = active["workflow_id"] + ".follow-" + str(journal["segment"])
    ledger.setdefault("transitions", {})[operation] = {**copy.deepcopy(journal), "state": "settled"}
    active.pop("pending_graph_transition", None)
    ledger_store.write(ledger)
    return True


def effective_budget(active: dict) -> dict | None:
    """Effective allowance, separate from immutable originally approved settings."""
    grant = active.get('budget_grant') or {}
    if (grant.get('mode') == 'additive_total'
            and grant.get('execution_sha') == active.get('execution_sha')
            and grant.get('approval_request_id') == (active.get('authorization') or {}).get('approval_request_id')):
        return copy.deepcopy(grant['allowance'])
    return copy.deepcopy((active.get('settings') or {}).get('budget'))


def budget_resume_placement(active, metadata):
    grant = active.get('budget_grant') or {}
    placement = grant.get('placement') or {}
    return (grant.get('mode') == 'additive_total' and effective_budget(active) == grant.get('allowance')
            and grant.get('budget_stop') and metadata.get('stage') in ('Blocked', 'In Progress', 'Next')
            and (recovery_stop_sha(active) == grant.get('recovery_stop_sha')
                 or (_recovery(active)['events'] or [{}])[-1].get('budget_resume_grant') == grant.get('id'))
            and all(metadata.get(k) == placement.get(k) for k in ('revision', 'stage', 'gate', 'next_action')))


def _account_budget(ledger: dict, active: dict, runs_dir: Path) -> dict:
    """Account for finished runs too, even when no successor phase needs admission."""
    covered = {active.get("graph_created_at"), *(active.get("budget_graphs") or [])}
    earlier = [attempt for workflow in ledger.get("history") or []
               if workflow.get("graph_created_at") in covered for attempt in workflow.get("attempts") or []]
    grant = active.get("budget_grant")
    epoch = grant.get('accounting_grant_id') if grant and grant.get('mode') == 'additive_total' else (grant or {}).get('id')
    if epoch:
        earlier = [a for row in ledger.get("history") or []
                   if ((row.get("budget_grant") or {}).get('accounting_grant_id') or
                       (row.get("budget_grant") or {}).get("id")) == epoch
                   for a in row.get("attempts") or []]
    used = task_recovery.usage([_read_record(runs_dir, a["run_id"]) for a in earlier + active.get("attempts", [])
                                if a.get("provider") != "local" and a.get("state") != "not_launched"])
    active["recovery"] = {**copy.deepcopy(_recovery(active)), "usage": used}
    return used


def _account_end_budget(ledger, active, runs_dir, outcome, reason):
    budget = effective_budget(active)
    if not budget:
        return reason
    used = _account_budget(ledger, active, runs_dir)
    problem = task_recovery.budget_problem(budget, used)
    if problem and outcome == "awaiting_gate":
        return (f"{reason}. Budget accounting: {problem}. Limits govern phase admission, not hard runtime "
                "termination; the admitted review finished. No further provider phase may start under "
                "this budget. Completion follows the approved completion policy.")
    return reason


def _judged(board, task_id: int, run_id: str) -> tuple | None:
    """What one recorded failed judgement found: an independent review's summary and typed findings, or a failed
    validation's checks and failing tests. None when its evidence cannot be read."""
    try:
        doc = json.loads((board.workflow / "executions" / str(task_id) / f"{run_id}.review.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("verdict") != "fail":
        return None
    if doc.get("source") == "validation":
        return ("validation", tuple(sorted(
            (str(f.get("id")), tuple(t for t in f.get("failing") or [] if isinstance(t, str)),
             str(f.get('failure_signature') or ''))
            for f in doc.get("failures") or [] if isinstance(f, dict))))
    return _review_identity(board, task_id, run_id)


def follow_through_problem(board, task_id: int, attempts: list[dict]) -> str | None:
    """Why a budgeted workflow whose last allowed review failed does not continue past the rounds its graph laid
    out, or None when the last correction made progress: the failure it ended on differs from the one before it (or
    is this workflow's first). Unreadable evidence never reads as progress."""
    judged = [a for a in attempts if a.get("role") in ("reviewer", "validator") and a.get("state") == "recorded"]
    if not judged:
        return "no recorded review shows what to correct"
    last = _judged(board, task_id, judged[-1]["run_id"])
    if last is None:
        return "the failed review's evidence cannot be read, so progress cannot be established"
    if len(judged) > 1 and task_recovery.same_failure(last, _judged(board, task_id, judged[-2]["run_id"])):
        return "the last correction left the failure unchanged, so another round would not be progress"
    return None


def execution_measurement(workflow_dir: Path, runs_dir: Path, task_id: int) -> dict:
    """What one task's workflows spent, from metrics already recorded (attempts and their `context`, recorder
    records, `validation_runs`, recovery events and review evidence); reads only, nothing runs.

    `calls`: provider runs by role. `redundant`: a writer run after the first, and a review of a checkout an earlier
    review already judged. `not_spent`: corrections the evidence made unnecessary (findings routed as missing
    evidence, refuted claims, no-progress stops). `checks`: suites executed, reused and repeated (a run a phase or
    reviewer made that Harmony's own run duplicated). `tokens` and `elapsed`: the prompts' estimates, the providers'
    own input where every part is recorded, and the provider and validation time. `coverage`: the checks the last
    collection selected, how many it holds a result for, and the independent reviews run, so a saving is never read
    without the verification it kept."""
    ledger = Ledger(workflow_dir, task_id).load()
    rows = [r for r in [*(ledger.get("history") or []), ledger.get("active")] if isinstance(r, dict)]
    ids = {r.get("workflow_id") for r in rows}
    attempts = [a for r in rows for a in r.get("attempts") or [] if isinstance(a, dict)
                and a.get("state") != "not_launched"]
    provided = [a for a in attempts if a.get("provider") != "local"]
    calls = {role: sum(a.get("role") == role for a in provided) for role in ("writer", "reviewer", "correction")}
    judged, again = set(), 0
    for attempt in provided:
        if attempt.get("role") == "reviewer" and attempt.get("fingerprint"):
            again += attempt["fingerprint"] in judged
            judged.add(attempt["fingerprint"])
    events = [e for r in rows for e in _recovery(r)["events"]]
    evidence, refuted = 0, 0
    for attempt in attempts:
        if attempt.get("role") != "reviewer" or attempt.get("state") != "recorded":
            continue
        doc = _read_json_file(Path(workflow_dir) / "executions" / str(task_id) / f"{attempt['run_id']}.review.json")
        claims = [c for c in (doc or {}).get("claims") or [] if isinstance(c, dict)]
        evidence += sum(c.get("verdict") == "evidence" for c in claims)
        refuted += sum(c.get("verdict") == "refuted" for c in claims)
    runs = [r for r in ledger.get("validation_runs") or [] if isinstance(r, dict) and r.get("workflow_id") in ids]
    records = [_read_record(runs_dir, a["run_id"]) for a in provided]
    inputs = [context_budget.recorded_input_tokens(rec, a.get("provider")) for rec, a in zip(records, provided)]
    contexts = [a.get("context") if isinstance(a.get("context"), dict) else {} for a in provided]
    last = runs[-1] if runs else {}
    selected = last.get("selected") or []
    held = set(last.get("executed") or []) | set(last.get("reused") or [])
    return {
        "task_id": task_id, "workflows": len(rows), "calls": calls,
        "redundant": {"writer": max(0, calls["writer"] - 1), "reviews_of_judged_checkout": again},
        "not_spent": {"evidence_routed": evidence, "refuted_claims": refuted,
                      "refuted_stops": sum(e.get("kind") == CLAIM_REFUTED for e in events),
                      "no_progress_stops": sum(e.get("kind") == NO_PROGRESS for e in events),
                      "follow_throughs": sum(e.get("kind") == FOLLOW_THROUGH for e in events)},
        "checks": {"collections": len(runs),
                   "executed": sum(len(r.get("executed") or []) for r in runs),
                   "reused": sum(len(r.get("reused") or []) for r in runs),
                   "repeated": sum(int((r.get("invocations") or {}).get("repeated") or 0)
                                   + int((r.get("invocations") or {}).get("reviewer") or 0) for r in runs)},
        "tokens": {"prompt_estimate": sum(int(c.get("prompt_tokens") or 0) for c in contexts),
                   "baseline_estimate": sum(int(c.get("baseline_tokens") or 0) for c in contexts),
                   "input": sum(i for i in inputs if i is not None),
                   "runs_without_input": sum(i is None for i in inputs)},
        # Prompt sizes as recorded on each attempt (phase_context.metrics): UTF-8 bytes, never tokens.
        "bytes": {"prompt": sum(int(c.get("prompt_bytes") or 0) for c in contexts),
                  "phase_context": sum(int((c.get("phase_context") or {}).get("bytes") or 0) for c in contexts),
                  "runs_with_phase_context": sum(bool(c.get("phase_context")) for c in contexts)},
        "elapsed": {**task_recovery.usage(records),
                    "validation_s": round(sum(float(r.get("elapsed_s") or 0) for r in runs), 3)},
        "coverage": {"checks_selected": len(selected), "checks_with_result": len(held & set(selected)),
                     "independent_reviews": calls["reviewer"],
                     "preserved": bool(calls["reviewer"]) and held >= set(selected)}}


def _read_json_file(path: Path) -> dict | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _decision_text(decision: dict) -> str:
    return "; ".join(f"{f['criterion']}: {f['summary']}" for f in decision["findings"])[:800]


def _decision_stop(current: dict, decision: dict, graph: dict, now: str) -> tuple[dict, str, str]:
    """(recovery, outcome, reason) for a review that asked a scope or permission question, before any terminal
    handling of the graph: no correction round is spent on it, and an exhausted graph reads as this question, never
    as ordinary review exhaustion."""
    text = _decision_text(decision)
    if task_graph.ceiling_exhausted(graph):
        outcome = "review_failed"
        reason = (f"{decision['node']} asked for a scope or permission decision: {text}. Its correction limit is "
                  "used up; decide it, then authorize a bounded continuation or revise the scope.")
    else:
        outcome = "stopped"
        reason = (f"A scope or permission decision is needed before the next correction: {text}. No correction "
                  f"round was spent. Decide it, then {RESUME_ACTION}; that Start asks for a new execution "
                  "approval of the scope and settings as they then stand.")
    recovery = _recovery_event(current, DECISION_ESCALATION, reason, now, classification=task_recovery.DECISION,
                               run_id=decision["run_id"], node=decision["node"])
    return recovery, outcome, reason


def repeated_finding(board, task_id: int, attempts: list[dict]) -> str | None:
    """Why another correction would repeat an ineffective one, or None.

    Only when the last two reviews or validations recorded the same failing finding (task_recovery.same_failure, so a
    restated one counts) on the same checkout fingerprint, with a correction between them: that correction changed
    nothing the reviewer looked at. A real code change, a different finding or an unknown fingerprint never counts,
    so a correction that makes progress keeps its budget.
    """
    reviews = [a for a in attempts if a.get("role") in ("reviewer", "validator") and a.get("state") == "recorded"]
    if len(reviews) < 2:
        return None
    earlier, last = reviews[-2], reviews[-1]
    if not (earlier.get("fingerprint") and earlier["fingerprint"] == last.get("fingerprint")):
        return None
    if 'validator' in (earlier.get('role'), last.get('role')) and (
            not earlier.get('runtime_identity') or earlier['runtime_identity'] != last.get('runtime_identity')):
        return None
    between = attempts[attempts.index(earlier) + 1:attempts.index(last)]
    if not any(a.get("role") == "correction" for a in between):
        return None
    identity = _judged(board, task_id, last["run_id"])
    if not task_recovery.same_failure(identity, _judged(board, task_id, earlier["run_id"])):
        return None
    finding = str(identity[1]) if identity[0] == 'validation' else identity[0]
    return (f"{last['node']} repeated the finding of {earlier['node']} on an unchanged checkout: the correction "
            f"between them changed nothing, so another correction would repeat it. Finding: {finding[:600]}. "
            "Diagnose why the correction made no change, then decide whether to authorize a bounded continuation "
            "or revise the scope.")


def no_progress(row: dict | None) -> bool:
    """Whether this workflow recorded the no-progress diagnosis of a repeated unchanged finding."""
    events = store._dict(store._dict(row).get("recovery")).get("events") or []
    return any(isinstance(e, dict) and e.get("kind") == NO_PROGRESS for e in events)


def claim_refuted(row: dict | None) -> bool:
    """Whether this workflow stopped because every code finding of its last review was contradicted by current
    passing evidence (CLAIM_REFUTED), so no correction was spent on them."""
    events = store._dict(store._dict(row).get("recovery")).get("events") or []
    return any(isinstance(e, dict) and e.get("kind") == CLAIM_REFUTED for e in events)


def outcome_label(row: dict | None, outcome: str | None) -> str | None:
    """How a workflow's outcome reads; a no-progress review stop never claims its ceiling was reached."""
    if outcome == "review_failed" and decision_escalated(row):
        return "review failed (a scope or permission decision is needed)"
    if outcome == "review_failed" and no_progress(row):
        return "review failed (an unchanged finding repeated)"
    if outcome == "review_failed" and claim_refuted(row):
        return "review failed (its findings are contradicted by current evidence)"
    return LABELS.get(outcome, outcome)


def review_exhausted(graph: dict | None, row: dict | None) -> bool:
    """A failed review that ends this workflow's automatic corrections: its ceiling is spent, its last review
    repeated an unchanged finding (the workflow's own recorded no-progress diagnosis), or current passing evidence
    contradicts each of its code findings (CLAIM_REFUTED)."""
    if not graph:
        return False
    if task_graph.ceiling_exhausted(graph):
        return True
    if not (no_progress(row) or claim_refuted(row)):
        return False
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    return bool(reviews) and reviews[-1].get("outcome") == "fail"


def _provider_failure(runs_dir: Path | None, attempt: dict | None) -> dict:
    """How a provider run that ended without a usable result is classified, from its own captured output. A reply
    that merely lacks a verdict line is the reviewer's prose about the work, so it says nothing about the provider."""
    text = None
    if runs_dir is not None and attempt and attempt.get("state") != "no_verdict":
        text = final_text(Path(runs_dir) / f"{attempt['run_id']}.stream.jsonl")
    return task_recovery.provider_failure(text)


def _settled_interruption(active: dict, outcome: str, reason: str, now: str, runs_dir: Path | None = None
                          ) -> tuple[str, str]:
    """How a queued unattended workflow rests once its lost worker's evidence settled: the outcome and reason.

    Within its limit it stays `stopped`, marked for `resume_interrupted`, and its
    card stays In Progress. Past the limit, or for a provider failure that another
    run cannot fix, it ends as it would have, with the escalation stated. Everything
    else is unchanged.
    """
    limits = _limits(active)
    interrupted = outcome in TRANSIENT_OUTCOMES or (outcome == "stopped" and reason.startswith(WORKER_ENDED))
    if not (limits and interrupted):
        return outcome, reason
    used = _recovery(active)["recovery_retries"]
    failure = {"class": task_recovery.PROVIDER, "retryable": True}
    if outcome in TRANSIENT_OUTCOMES:
        failure = _provider_failure(runs_dir, (active.get("attempts") or [None])[-1])
    if not failure["retryable"]:
        reason = f"Not retried: {failure['why']}: {reason}"
        active["recovery"] = _recovery_event(active, "escalation", reason, now, classification=failure["class"])
        return outcome, reason
    if used >= limits["recovery_retries"]:
        reason = f"Recovery limit reached ({used} of {limits['recovery_retries']} retries used): {reason}"
        active["recovery"] = _recovery_event(active, "escalation", reason, now, classification=failure["class"])
        return outcome, reason
    active["interruption"] = {"at": now, "cause": outcome, "reason": reason}
    return "stopped", reason


def _environment_hold(board, task_id, active):
    """The exact writer/validator environment decision, never a review's scope finding."""
    hold = held_decision(board, task_id, active)
    if hold:
        attempt = next((a for a in active.get('attempts', []) if a.get('run_id') == hold.get('run_id')), {})
        if attempt.get('role') not in ('writer', 'correction', 'validator') or not hold.get('diagnosis'):
            return None
        return hold
    latest = next((event for event in reversed(_recovery(active)['events'])
                   if event.get('kind') != 'environment_retry'), {})
    return latest if latest.get('kind') == 'escalation' and latest.get('classification') in (task_recovery.RUNTIME, task_recovery.MISSING_EVIDENCE) else None


def _time_estimate_review(active, hold, graph):
    """A recorded correction can proceed to its approved review on the current terms."""
    if not graph or not hold:
        return False
    attempt = (active.get("attempts") or [{}])[-1]
    question = (hold.get("diagnosis") or {}).get("decision_needed", "")
    node = _next_node(graph) or {}
    prior = next((n for n in graph["nodes"] if n["id"] == attempt.get("node")), {})
    return (attempt.get("role") == "correction" and attempt.get("state") == "recorded"
            and attempt.get("run_id") == hold.get("run_id") and prior.get("state") == "completed"
            and attempt["run_id"] in prior.get("run_ids", []) and node.get("type") == "review"
            and prior["id"] in node["deps"] and (
                question == f"Approve a larger provider budget for {active['workflow_id']} correction, or narrow the findings required for acceptance"
                or question.startswith(f"Human decision to approve an additional provider budget for {active['workflow_id']} sized for a full ")
                and "or to split the findings into separately budgeted correction cycles" in question))


def recovery_stop_sha(active):
    return _digest({k: active.get(k) for k in ("state", "reason", "updated_at")})


def _resume_environment(board, config, task_id, workflow_id, resolution, *, live, now, probe, admit, actor,
                        verify_environment=False, from_worker_exit=False, standalone=False):
    """Verify an unchanged environment hold, then use normal token dispatch.

    Validation holds the worker lock, outside board/ledger locks. Both sides of
    collection recheck eligibility. No new graph, approval, budget or retry grant.
    """
    from . import task_evidence, task_queue
    ls = Ledger(board.workflow, task_id)
    def refused(message, outcome='held'):
        return {'outcome': outcome, 'dispatch': False, 'state': 'stopped', 'message': message}
    active = ls.load().get('active') or {}
    budget_claim = isinstance(resolution, dict) and resolution.get("kind") == "reconcile_provider_time"
    def correction_hold(row):
        candidate = _environment_hold(board, task_id, row)
        if candidate or not budget_claim or row.get('state') != 'recovery_required':
            return candidate
        prior = row.get('recovery_resume') or {}
        last = (row.get('attempts') or [{}])[-1]
        if (prior.get('run_id') != last.get('run_id') or prior.get('resolution_kind') != 'restore_approved_environment'
                or row.get('reason') != f"{last.get('node')} already had an attempt in this workflow; it is never relaunched"):
            return None
        return next((e for e in reversed(_recovery(row)['events'])
                     if e.get('kind') == 'decision' and _digest(e) == prior.get('decision_sha')), None)
    hold = correction_hold(active)
    # The worker can report its failed probe as a decision immediately after
    # the recorder has classified the same run at the readiness boundary.
    # Preserve that decision's binding while rechecking the actual blocker.
    readiness = hold if hold and hold.get('boundary') == 'worker_readiness' else None
    events = _recovery(active)['events']
    if hold and len(events) >= 2 and events[-1] == hold and hold.get('diagnosis'):
        preceding = events[-2]
        if (preceding.get('kind') == 'escalation' and preceding.get('boundary') == 'worker_readiness'
                and preceding.get('run_id') and preceding['run_id'] == hold.get('run_id')
                and 'worker_readiness' in (hold['diagnosis'].get('reason') or '')):
            readiness = preceding
    retry_limit = 'recovery_retries' if readiness else 'validation_retries'
    if from_worker_exit and (not hold or hold.get('kind') != 'escalation'
            or (readiness and readiness.get('run_id')) or resolution is not None):
        return refused('Automatic recovery requires an independently verifiable environment stop')
    contract = (active_validation(active.get('settings') or {}) or {}).get('restoration')
    automatic = False
    if resolution is None and contract and readiness:
        from harmony import environment_restoration as restoration
        checked = active.get('environment_readiness') or {}
        failed = [c.get('id') for c in checked.get('checks', []) if c.get('state') == 'problem']
        automatic = failed == [restoration.CHECK]
    review_estimate = (verify_environment and not from_worker_exit and resolution is None
                       and _time_estimate_review(active, hold, _load_graph(board, task_id)[0]))
    if resolution is None and hold and (automatic or verify_environment):
        resolution = {'workflow_id': workflow_id, 'decision_sha': _digest(hold),
            'stop_sha': recovery_stop_sha(active), 'execution_sha': active.get('execution_sha'),
            'approval_request_id': (active.get('authorization') or {}).get('approval_request_id'),
            'kind': 'restore_approved_environment',
            'note': ('Continue to independent review under the existing allowance' if review_estimate else
                     'Preauthorized disposable file fixture restoration verified' if automatic
                     else 'Harmony verified the retained environment with the approved checks'),
            'evidence': [str(Path(board.project_root) / contract['target'])] if automatic else []}
    if resolution is None:
        decision = held_decision(board, task_id, active)
        reason = active.get('reason') or ('A scope or permission decision needs a new execution approval'
                                         if decision else 'Stopped execution')
        return refused(reason + '; resolve the recorded blocker before Continue')
    if not isinstance(resolution, dict) or set(resolution) != {'workflow_id', 'decision_sha', 'stop_sha', 'execution_sha', 'approval_request_id', 'kind', 'note', 'evidence'}:
        return refused('Environment resolution requires exact workflow/decision/stop/offer/approval bindings, kind, note and evidence')
    if (not hold or resolution['workflow_id'] != workflow_id or resolution['decision_sha'] != _digest(hold)
            or not isinstance(resolution['note'], str) or not resolution['note'].strip()
            or not isinstance(resolution['evidence'], list) or not (resolution['evidence'] or verify_environment)):
        return refused('Resolution does not name this exact environment hold; genuine scope/review decisions remain held')
    if budget_claim:
        readiness = next((e for e in reversed(events) if e.get("boundary") == "worker_readiness"
                          and e.get("run_id") == hold.get("run_id")), None)

    def resolution_matches(current):
        return (resolution['kind'] in ('restore_approved_environment', 'reconcile_provider_time')
                and resolution['execution_sha'] == current.get('execution_sha')
                and resolution['approval_request_id'] == (current.get('authorization') or {}).get('approval_request_id')
                and resolution['stop_sha'] == recovery_stop_sha(current))
    if not resolution_matches(active):
        return refused('Resolution must attest restoration of the unchanged approved environment at this exact stop; additional scope or permission requires its own authority')
    refs = []
    try:
        for ref in ([] if automatic else resolution['evidence']):
            path = Path(ref)
            if not path.is_absolute(): path = board.project_root / path
            refs.append({'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    except (OSError, TypeError, ValueError):
        return refused('Resolution evidence cannot be read')
    worker = _worker_lock(board.workflow, task_id)
    if worker is None: return refused('Worker ownership is live or uncertain', 'busy')
    try:
        if runner_lives(task_id, workflow_id): return refused('Worker/supervisor ownership is live or uncertain', 'busy')
        def guards(ledger):
            current = ledger.get('active') or {}
            if current.get('workflow_id') != workflow_id or current.get('state') not in (('stopped', 'recovery_required') if budget_claim else ('stopped',)):
                return ['The stopped claim changed; reconcile the same operation']
            if not resolution_matches(current) or _digest(correction_hold(current)) != resolution['decision_sha']:
                return ['The recorded blocker changed; nothing resolved']
            owner = current.get('owner') or {}
            if owner.get('host') and owner['host'] != socket.gethostname():
                return ['Worker ownership on another host is uncertain']
            barrier = cancel_barrier(board, task_id, ledger)
            problems = [barrier] if barrier else []
            problems += preflight(board, config, task_id, current, task_activity(live, task_id), probe)[0]
            ticket = board.read_ticket(task_id)
            metadata = store._normalise_board(ticket.get('board'), ticket)
            prior = store._dict(ticket.get('lifecycle')).get('workflow_hold') or {}
            if metadata['stage'] == 'Blocked' and (prior.get('workflow_id') != workflow_id or prior.get('gate') != metadata.get('gate')):
                problems.append('Blocked placement belongs to another unresolved hold')
            if metadata['stage'] not in ('In Progress', 'Blocked', 'Next'):
                problems.append('Task placement does not permit continuation')
            occupied = task_queue.slot_problem(board, live, probe_workers=True, exclude=task_id) or (admit() if admit else None)
            if occupied: problems.append(occupied)
            if from_worker_exit:
                queue = task_queue.QueueStore(board.workflow).load()
                if problem := dispatch_problem(board, task_id, current, ledger, queue):
                    problems.append(problem)
                if queue.get('operator_pause'):
                    problems.append('Automatic dispatch is paused')
            if current.get('graph_created_at') is not None:
                problems += graph_problems(_load_graph(board, task_id)[0], current['settings'], current)
            budget = effective_budget(current)
            if review_estimate and (not budget or not _time_estimate_review(current, hold, _load_graph(board, task_id)[0])):
                problems.append('The approved review or its allowance changed')
            if budget_claim:
                last = (current.get('attempts') or [{}])[-1]
                graph, _ = _load_graph(board, task_id)
                node = (_next_node(graph) if graph else None) or {}
                diagnosis = hold.get('diagnosis') or {}
                # Accept only the recorded, time-only question. A combined scope/access
                # request or a different graph boundary needs its own resolution.
                if not (budget and budget.get('max_minutes') and last.get('role') == 'correction'
                        and last.get('state') == 'recorded' and last.get('run_id') == hold.get('run_id')
                        and node.get('id') == last.get('node') and node.get('state') == 'failed'
                        and str(node.get('reason')).startswith(last['run_id'] + ':')
                        and re.fullmatch(r'Approve additional provider time for a further correction cycle covering R\d+(?:-R\d+)?',
                                         diagnosis.get('decision_needed', ''))
                        and diagnosis.get('reason', '').startswith('Provider time allowance exhausted with findings ')
                        and store._approved_request(ticket, resolution['approval_request_id'])):
                    problems.append('The approved correction has no matching time-only hold')
            if budget:
                spent = task_recovery.budget_problem(budget, _account_budget(ledger, current, board.runs_dir))
                if spent: problems.append(spent)
            return problems
        with store._Lock(board.lock_path), ls.locked():
            ledger = ls.load()
            problems = guards(ledger)
            if problems: return refused('; '.join(problems))
            current = copy.deepcopy(ledger['active'])
            if from_worker_exit:
                previous = current.get('automatic_environment_review') or {}
                if previous.get('stop_sha') == resolution['stop_sha']:
                    return refused('Harmony has already attempted automatic recovery for this stop')
                limits = _limits(current) or {}
                if _recovery(current)[retry_limit] >= limits.get(retry_limit, 0):
                    return refused('The approved retry limit for automatic environment recovery is reached')
                row = ledger['active']
                row['automatic_environment_review'] = {'stop_sha': resolution['stop_sha'], 'at': now}
                row['recovery'] = _recovery_event(row, 'environment_retry', hold['reason'], now, spend=retry_limit,
                                                  classification=hold['classification'], stop_sha=resolution['stop_sha'])
                ls.write(ledger)
            plan = current.get('evidence_plan')
            readiness_hold = readiness is not None
            if not readiness_hold and (not plan or not plan.get('checks')):
                return refused('No approved executable validation proves resolution of this hold')
            known = copy.deepcopy(ledger.get('validation_evidence') or {})
            if automatic:
                # A durable one-shot claim precedes the bounded file operation.
                # After a crash, only verifying an already-restored file is safe.
                binding = {k: resolution[k] for k in ('workflow_id', 'decision_sha', 'stop_sha',
                           'execution_sha', 'approval_request_id')}
                binding['contract_sha'] = _digest(contract)
                prior = current.get('environment_restoration')
                if prior and (prior.get('binding') != binding or prior.get('state') == 'failed'):
                    return refused('Preauthorized restoration attempt exhausted or bound to another stop; human action required')
                if not prior:
                    ledger['active']['environment_restoration'] = {'binding': binding, 'state': 'claimed', 'at': now}
                    ls.write(ledger)
                    try:
                        restoration.restore(board.project_root, contract)
                    except (OSError, ValueError):
                        ledger['active']['environment_restoration']['state'] = 'failed'
                        ls.write(ledger)
                        return refused('Approved fixture restoration failed; changed seed, existing data or file scope requires human action')
                if not restoration.ready(board.project_root, contract):
                    return refused('Interrupted restoration has no verified fixture; no automatic repeat is permitted')
                ledger['active']['environment_restoration']['state'] = 'restored'
                ls.write(ledger)
                refs = [{'path': str(Path(board.project_root) / contract['target']), 'sha256': contract['sha256']}]
        collected = None
        checked = None
        if readiness_hold:
            from harmony import worker_readiness
            role = readiness.get('role') or 'writer'
            checked = WORKER_PROBE(board, role, current['settings'],
                worker_readiness.spec_for(board, task_id, current['settings'], board.read_ticket(task_id)))
            if checked.get('ok') is not True:
                return refused('The approved worker readiness check still fails: ' + '; '.join(
                    str(c.get('detail') or c.get('id')) for c in checked.get('checks', []) if c.get('state') == 'problem'))
        elif not budget_claim and not review_estimate:
            if task_evidence.plan_outdated(plan, current["settings"]):
                plan = task_evidence.derive(board.read_ticket(task_id), current["settings"], board.project_root)
                if plan["gaps"]:
                    return refused("Environment hold remains unresolved: " + "; ".join(plan["gaps"]))
            collected = task_evidence.collect(board, task_id, workflow_id, plan, current['settings'],
                                              {} if verify_environment else known,
                                              lock_fd=worker.fileno(), now=now)
            if (collected.get('failed') or collected.get('missing') or collected.get('beyond_scope')
                    or not any(r.get('state') == 'passed' for r in collected.get('results', {}).values())):
                failures = [f"{name}: {result.get('summary') or result.get('state')}"
                            for name, result in collected.get('results', {}).items() if result.get('state') != 'passed']
                return refused('Harmony reran the approved validation and the workflow remains blocked: '
                               + ('; '.join(failures) or 'required proof is missing'))
        try:
            unchanged = (restoration.ready(board.project_root, contract) if automatic else
                         all(hashlib.sha256(Path(ref['path']).read_bytes()).hexdigest() == ref['sha256'] for ref in refs))
        except OSError:
            unchanged = False
        if not unchanged:
            return refused('Resolution evidence changed during validation')
        with store._Lock(board.lock_path), ls.locked():
            ledger = ls.load()
            problems = guards(ledger)
            if problems: return refused('; '.join(problems))
            current = ledger['active']
            ticket = board.read_ticket(task_id)
            metadata = store._normalise_board(ticket.get('board'), ticket)
            event = {'decision_sha': resolution['decision_sha'], 'run_id': hold.get('run_id'),
                     'evidence': refs, 'note': resolution['note'], 'by': actor,
                     **{k: resolution[k] for k in ('stop_sha', 'execution_sha', 'approval_request_id')},
                     'resolution_kind': resolution['kind']}
            if budget_claim:
                event['retry_after_run'] = hold['run_id']
            if readiness and readiness.get('retry_checkout'):
                last = current['attempts'][-1]
                if (last.get('run_id') != readiness.get('run_id') or last.get('state') != 'recorded'
                        or last.get('checkout_after') != readiness['retry_checkout']
                        or task_evidence.FINGERPRINT(board.project_root) != readiness['retry_checkout']):
                    return refused('The retained correction checkout or recorder attempt changed')
                event['retry_after_run'] = last['run_id']
            if readiness and readiness.get('run_id'):
                attempts = current.get('attempts') or []
                last = attempts[-1] if attempts else {}
                if (last.get('run_id') == readiness['run_id'] and last.get('checkout_after')
                        and last['checkout_after'] == (last.get('context') or {}).get('checkout')):
                    event['retry_after_run'] = last['run_id']
            if verify_environment:
                event['resolution_source'] = 'approved_environment_recheck'
            if from_worker_exit:
                event['automatic'] = True
                if standalone:
                    event['standalone'] = True
            current['recovery'] = _recovery_event(current, 'decision_resolution' if budget_claim or review_estimate else 'environment_resolution', resolution['note'], now, **event)
            current['recovery_resume'] = {**event, 'placement': {k: metadata.get(k) for k in ('revision', 'stage', 'gate', 'next_action')}}
            current.pop('interruption', None)
            current.update(state='dispatch_pending', owner=None, dispatch=None, reason=None, updated_at=now,
                           resumed=int(current.get('resumed') or 0) + 1)
            if collected is not None:
                current["evidence_plan"] = {**plan, "unselected": collected.get("unselected") or {}}
                ledger['validation_evidence'] = {**known, **collected['results']}
                ledger['validation_runs'] = [*(ledger.get('validation_runs') or []), {
                    **collected['metrics'], 'workflow_id': workflow_id, 'node': 'environment-resolution',
                    'outcome': 'passed', 'at': now}][-task_evidence.MAX_VALIDATION_RUNS:]
            if checked is not None:
                current['environment_readiness'] = {**checked, 'at': now, 'role': role}
            ls.write(ledger)
        return {'outcome': 'resumed', 'dispatch': True, 'message': f'Resolved environment hold; continuing {workflow_id} under retained authority'}
    finally:
        worker.close()


def recovery_route(active):
    """A retained claim is ownership/history, not evidence of active progress."""
    state = (active or {}).get('state')
    if state == 'stopped': return 'resume'
    if state in ('dispatch_pending', 'launching', 'active'): return 'progress'
    if state == 'awaiting_gate': return 'held'
    return 'uncertain'


def _project_pause_placement(board, task_id, active, ticket):
    """Only this workflow's own repository-pause hold may restore automatically."""
    if not active.get("project_pause") or active.get("interruption") or store._has_blocker(ticket.get("blocker")):
        return False
    metadata = store._normalise_board(ticket.get("board"), ticket)
    if metadata.get("stage") != "Blocked":
        return False
    hold = store._dict(store._dict(ticket.get("lifecycle")).get("workflow_hold"))
    if (hold.get("workflow_id") == active.get("workflow_id")
            and all(metadata.get(k) == hold.get(k) for k in ("stage", "gate", "next_action"))):
        return True
    # Queue parking projects its own reason before workflow_hold is written.
    # Match that existing record exactly; unrelated human placement stays held.
    from . import task_queue
    return any(entry.get("kind") == "repository_paused" and entry.get("task_id") == task_id
               and entry.get("workflow_id") == active.get("workflow_id")
               and metadata.get("gate") == entry.get("reason")
               and metadata.get("next_action") == entry.get("next_action")
               for entry in task_queue.QueueStore(board.workflow).load().get("parked", []))


def resume_interrupted(board, config: dict, task_id: int, workflow_id: str, *, live=(), now: str, probe=None,
                       environment_resolution=None, admit=None, actor="execution-recovery", explicit=False,
                       verify_environment=False, from_worker_exit=False, standalone=False) -> dict:
    """Shared recovery: verify a stopped workflow before restoring dispatch_pending.

    Holds no worker (the lock proves it) and starts nothing itself; the same
    token rules (`begin_dispatch`) keep it to one worker. The checks a Start's
    resume makes all hold first, so the work continues under the consent it
    already has, with no new approval. A refusal ends the automatic recovery
    with its reason, and the card is placed for a human.
    """
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    from . import task_budget
    extended = None if from_worker_exit else task_budget.activate(
        board, config, task_id, actor=actor, now=now, live=live, probe=probe)
    if extended and extended.get('outcome') == 'busy':
        return extended
    ledger_store = Ledger(board.workflow, task_id)
    snapshot = ledger_store.load().get('active') or {}
    metadata = store._normalise_board(board.read_ticket(task_id).get('board'), {})
    budget_restore = budget_resume_placement(snapshot, metadata)
    project_restore = _project_pause_placement(board, task_id, snapshot, board.read_ticket(task_id))
    # Decision holds use the same explicit recovery path with or without an interruption marker.
    if environment_resolution is not None or (snapshot.get('state') == 'stopped' and
            (_environment_hold(board, task_id, snapshot) or held_decision(board, task_id, snapshot) or (not snapshot.get('interruption') and not explicit and not budget_restore and not project_restore))):
        return _resume_environment(board, config, task_id, workflow_id, environment_resolution,
                                   live=live, now=now, probe=probe, admit=admit, actor=actor,
                                   verify_environment=verify_environment, from_worker_exit=from_worker_exit,
                                   standalone=standalone)
    worker = _worker_lock(board.workflow, task_id)
    if worker is None:
        return {'outcome': 'busy', 'dispatch': False, 'message': 'Worker ownership is live or uncertain'}
    try:
        if runner_lives(task_id, workflow_id):
            return {'outcome': 'busy', 'dispatch': False, 'message': 'Worker/supervisor ownership is live or uncertain'}
        return _resume_interruption(board, config, task_id, workflow_id, live=live, now=now, probe=probe, admit=admit,
                                    explicit=explicit, stop_sha=recovery_stop_sha(snapshot), standalone=standalone)
    finally:
        worker.close()


def _resume_interruption(board, config, task_id, workflow_id, *, live, now, probe, admit, explicit, stop_sha,
                         standalone=False):
    """Provider interruption recovery, with the caller holding the worker lock."""
    ledger_store = Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ledger_store.locked():
        ledger = ledger_store.load()
        active = ledger.get("active")
        if not (isinstance(active, dict) and active.get("workflow_id") == workflow_id
                and active.get("state") == "stopped" and (active.get("interruption") or explicit
                    or budget_resume_placement(active, store._normalise_board(board.read_ticket(task_id).get("board"), {}))
                    or _project_pause_placement(board, task_id, active, board.read_ticket(task_id)))):
            return {"outcome": "not_interrupted", "dispatch": False}
        if recovery_stop_sha(active) != stop_sha or _environment_hold(board, task_id, active) or held_decision(board, task_id, active):
            return {'outcome': 'held', 'dispatch': False, 'message': 'The stopped claim or blocker changed; re-evaluate its exact recovery requirements'}
        owner = active.get("owner") or {}
        if owner.get("host") and owner["host"] != socket.gethostname():
            return {"outcome": "busy", "dispatch": False, "message": "Worker ownership on another host is uncertain"}
        barrier = cancel_barrier(board, task_id, ledger)
        ticket = board.read_ticket(task_id)
        stage = store._normalise_board(ticket.get("board"), ticket)["stage"]
        manual_restore = explicit and (not active.get("interruption") or _limits(active) is None)
        limits = _limits(active) or {"recovery_retries": 0}
        bounded = not manual_restore or _limits(active) is not None
        used = _recovery(active)["recovery_retries"]
        from . import task_queue
        occupied = task_queue.slot_problem(board, live, probe_workers=True, exclude=task_id)
        if occupied and not barrier:
            return {"outcome": "waiting", "dispatch": False, "message": "Approved; checkout busy: " + occupied}
        problems = [barrier] if barrier else []
        if not explicit:
            queue = task_queue.QueueStore(board.workflow).load()
            if problem := dispatch_problem(board, task_id, active, ledger, queue):
                problems.append(problem)
            if queue.get('operator_pause'):
                problems.append('Automatic dispatch is paused')
        metadata = store._normalise_board(ticket.get('board'), ticket)
        budget_restore = budget_resume_placement(active, metadata)
        project_restore = _project_pause_placement(board, task_id, active, ticket)
        hold = store._dict(store._dict(ticket.get('lifecycle')).get('workflow_hold'))
        restored_placement = (active.get('restored_scope_save') and hold.get('workflow_id') == workflow_id
                              and all(metadata.get(key) == hold.get(key) for key in ('stage', 'gate', 'next_action'))
                              and (_recovery(active)['events'] or [{}])[-1].get('classification') != 'budget')
        if stage != "In Progress" and not (manual_restore and stage == "Next") and not budget_restore and not project_restore and not restored_placement:
            problems.append(f"the card was moved to {stage}; that placement stands")
        if bounded and not budget_restore and not project_restore and used >= limits["recovery_retries"]:
            problems.append(f"the recovery limit is reached ({used} of {limits['recovery_retries']} retries used)")
        if held_decision(board, task_id, active):
            problems.append("it stopped for a scope or permission decision, which needs a new execution approval")
        problems += preflight(board, config, task_id, active, task_activity(live, task_id), probe)[0]
        if effective_budget(active):
            budget_problem = task_recovery.budget_problem(effective_budget(active), _account_budget(ledger, active, board.runs_dir))
            if budget_problem: problems.append(budget_problem)
        if admit and admit(): problems.append('Checkout admission is held')
        if not problems and active.get("graph_created_at") is not None:
            problems += graph_problems(_load_graph(board, task_id)[0], active["settings"], active)
        cause = active.get("interruption") or {"reason": active.get("reason") or "Admission restored"}
        if problems:
            reason = "Automatic recovery stopped: " + "; ".join(problems)
            active.update(reason=reason, updated_at=now, recovery=_recovery_event(active, "escalation", reason, now,
                          limits_exhausted=used >= limits["recovery_retries"], placement_changed=stage != "In Progress",
                          **({"budget_resume_grant": active["budget_grant"]["id"]} if budget_restore else {})))
            ledger_store.write(ledger)
            result = {"outcome": "refused", "dispatch": False, "message": reason}
        else:
            metadata = store._normalise_board(ticket.get('board'), ticket)
            active['recovery_resume'] = {'placement': {k: metadata.get(k) for k in ('revision', 'stage', 'gate', 'next_action')},
                                         **({'automatic': True} if not explicit else {}),
                                         **({'standalone': True} if standalone else {})}
            active.pop("interruption", None)
            if project_restore:
                active.pop("project_pause", None)
                active.pop("queued_recovery", None)
            active.update(state="dispatch_pending", owner=None, dispatch=None, reason=None, updated_at=now,
                          resumed=int(active.get("resumed") or 0) + 1,
                          recovery=_recovery_event(active, "admission_restored" if manual_restore or project_restore else "worker_retry", cause["reason"], now,
                                                   spend="recovery_retries" if bounded and not budget_restore and not project_restore else None, classification=task_recovery.PROVIDER))
            ledger_store.write(ledger)
            result = {"outcome": "resumed", "dispatch": True, "message": f"Recovered workflow {workflow_id} " +
                      (("(repository resumed; worker retries unchanged): " if project_restore else
                        "(budget extension activated; worker retries unchanged): " if budget_restore else
                        f"(retry {used + 1} of {limits['recovery_retries']}): " if bounded else "(explicit admission restored): ") + cause["reason"])}
    if not result["dispatch"]:
        sync_workflow_placement(board, task_id, live, now)
    return result


def _end(ledger: dict, outcome: str, reason: str | None, now: str) -> None:
    """A guarded end keeps the workflow active; any other outcome moves it to history."""
    active = ledger.get("active")
    if not active:
        return
    if outcome in GUARDED_ENDS:
        active.update(state=outcome, reason=reason, updated_at=now)
    else:
        _finish(ledger, outcome, reason, now)


def _review_blocker_source(board, task_id: int, ledger: dict) -> tuple[dict, dict] | None:
    """(last workflow, its failed review) when the latest workflow ended on an exhausted review, else None."""
    history = ledger.get("history") or []
    if ledger.get("active") or ledger.get("pending_intent") or not history:
        return None
    last = history[-1]
    if last.get("outcome") != "review_failed":
        return None
    graph, problem = _load_graph(board, task_id)
    if problem or graph is None or not review_exhausted(graph, last):
        return None
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n.get("outcome") == "fail"]
    review = reviews[-1]
    attempts = last.get("attempts") or []
    if not attempts or attempts[-1].get("run_id") not in review.get("run_ids", []):
        return None
    return last, review


def _sync_review_blocker(board, task_id: int, ledger: dict, now: str) -> bool:
    """Propagate a durable exhausted review to the ticket; never infer process activity.

    The caller must hold neither the board nor the ledger lock: this takes them
    in the module's order (board -> ledger), like Start and continuation, and
    acts only when both the caller's `ledger` snapshot and the durable ledger
    re-read under the lock name the same exhausted review. Also repairs the
    crash gap after the terminal ledger write. Only the latest workflow and its
    matching exhausted graph count. The audit marker makes repeated reads inert
    and preserves subsequent human edits.
    """
    seen = _review_blocker_source(board, task_id, ledger)
    if seen is None:
        return False
    ledger_store = Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ledger_store.locked():
        source = _review_blocker_source(board, task_id, ledger_store.load())
        if source is None or source[0].get("workflow_id") != seen[0].get("workflow_id"):
            return False
        last, review = source
        refs = review.get("evidence_refs") or review["run_ids"]
        next_action = (f"Inspect outstanding findings in {review['id']} ({', '.join(refs)}). "
                       "Decide whether to authorize separately scoped corrective work and validation, revise the "
                       "scope, or leave the task blocked. No further correction is authorized by this workflow.")
        if decision_escalated(last):
            next_action = (f"{review['id']} asked for a scope or permission decision ({', '.join(refs)}). Decide it, "
                           "then authorize a bounded continuation or revise the scope; no correction is authorized "
                           "by this workflow.")
        reason = DECISION_BLOCKED if decision_escalated(last) else REPEAT_BLOCKED if no_progress(last) \
            else REFUTED_BLOCKED if claim_refuted(last) else REVIEW_BLOCKED
        ticket = board.read_ticket(task_id)
        audit = board._audit(task_id, ticket)
        if ticket.get("status") in ("DONE", "CANCELLED") or store.cancellation_problem(ticket):
            return False
        if store._has_blocker(ticket.get("blocker")):
            return False  # keep unrelated blockers; the exhausted review remains in graph/ledger evidence
        if any(e.get("action") == "review_blocked" and e.get("workflow_id") == last["workflow_id"] for e in audit):
            return False
        metadata = store._normalise_board(ticket.get("board"), ticket)
        revision = metadata["revision"] + 1
        previous = {"status": ticket.get("status"), "blocker": copy.deepcopy(ticket.get("blocker")),
                    "board": {k: metadata.get(k) for k in ("stage", "gate", "next_action")}}
        metadata = board._bumped(metadata, revision, "execution-sync", now)
        metadata.update(stage="Blocked", gate=reason, next_action=next_action)
        doc = copy.deepcopy(ticket)
        doc.update(status="BLOCKED", board=metadata, updated_at=now,
                   blocker={"reason": reason, "human_action": next_action,
                            "workflow_id": last["workflow_id"], "evidence_refs": refs})
        doc["history"] = audit + [{"action": "review_blocked", "by": "execution-sync", "at": now,
                                   "revision": revision, "workflow_id": last["workflow_id"],
                                   "previous": previous, "evidence_refs": refs}]
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
        return True


def sync_workflow_placement(board, task_id: int, live=(), now: str | None = None) -> bool:
    """Record the ticket-side hold used by the existing recovery admission checks.

    Running and final gate placement are derived by execution_view. Historical
    hold receipts remain bound to the ticket revision for recovery admission.
    """
    ledger_store = Ledger(board.workflow, task_id)
    if not ledger_store.path.exists():
        return False
    now = now or _now()
    with store._Lock(board.lock_path), ledger_store.locked():
        ledger = ledger_store.load()
        active = ledger.get("active")
        if not isinstance(active, dict):
            history = ledger.get("history") or []
            if not history or history[-1].get("outcome") not in ("failed", "launch_failed", "review_failed"):
                return False  # exhausted reviews use the separate durable terminal projection
            active = {**history[-1], "state": history[-1]["outcome"]}
        if active.get("interruption"):
            return False  # authorized work the queue is about to recover stays In Progress
        ticket = board.read_ticket(task_id)
        metadata = store._normalise_board(ticket.get("board"), ticket)
        if active.get("state") in ("failed", "launch_failed") and metadata["stage"] == "Next":
            return False  # an explicit return to To Do is the human's next decision
        if ticket.get("status") in ("DONE", "CANCELLED") or store.cancellation_problem(ticket):
            return False
        from . import task_queue
        queued = any(e["task_id"] == task_id for e in task_queue.QueueStore(board.workflow).load()["entries"])
        if queued and (ledger.get("pending_intent") or {}).get("continuation"):
            intent = ledger["pending_intent"]
            try:
                from . import task_continuation
                task_continuation._eligible(board, task_id, ticket, ledger, board.graph(task_id)[0], intent["continuation"])
                auth = authorization(ticket, metadata["revision"], intent["execution_sha"], ledger)
                authorized = auth[:2] == ("authorized_approval", intent["approval_request_id"])
            except store.StoreError:
                authorized = False
            # Placement projects recorded consent; admission rechecks current
            # configuration, readiness, evidence and bounds before any launch.
            if authorized:
                waiting = "Approved continuation queued; waiting for the checkout. Prior findings remain in Inspect."
                if metadata["stage"] == "Next" and metadata.get("next_action") == waiting:
                    return False
                metadata = board._bumped(metadata, metadata["revision"] + 1, "execution-sync", now)
                metadata.update(stage="Next", gate="Approved; waiting for checkout", next_action=waiting)
                doc = copy.deepcopy(ticket)
                doc.update(status="READY", board=metadata, updated_at=now)
                doc["history"] = board._audit(task_id, ticket) + [{"action": "workflow_placement", "by": "execution-sync",
                    "at": now, "revision": metadata["revision"], "workflow_id": active["workflow_id"], "state": "queued"}]
                store._replace_atomically(board.tickets / f"{task_id}.json", doc)
                return True
        unrelated_blocker = store._has_blocker(ticket.get("blocker"))
        if active.get("state") == "review_failed" and not unrelated_blocker:
            return False  # the dedicated exhausted-review sync owns this case
        life = copy.deepcopy(ticket.get("lifecycle") or {})
        hold = life.get("workflow_hold") or {}
        owned = (hold.get("workflow_id") == active.get("workflow_id")
                 and hold.get("revision") == metadata["revision"]
                 and all(metadata.get(k) == hold.get(k) for k in ("stage", "gate", "next_action")))
        resolution_placement = store._dict(active.get('recovery_resume')).get('placement')
        if resolution_placement and all(metadata.get(k) == v for k, v in resolution_placement.items()):
            owned = True
        if metadata["stage"] == "Blocked" and not owned:
            return False
        state = active.get("state")
        if state not in ("stopped", "recovery_required", "failed", "launch_failed", "review_failed"):
            return False
        stage, gate = "Blocked", active.get("reason") or "Workflow continuation stopped; inspect execution evidence."
        next_action = (f"Inspect workflow {active['workflow_id']}: {gate} "
                       "Resolve the reported requirement, then explicitly decide whether to continue.")
        if unrelated_blocker:
            gate = store._blocker_gate(ticket["blocker"]) or metadata.get("gate") or gate
            next_action = (store._dict(ticket["blocker"]).get("human_action")
                           or metadata.get("next_action") or next_action)
        audit = board._audit(task_id, ticket)
        stop_sha = recovery_stop_sha(active) if state == "stopped" else None
        if any(e.get("action") == "workflow_placement" and e.get("workflow_id") == active["workflow_id"]
               and e.get("state") == state
               and (stop_sha is None or e.get("stop_sha") == stop_sha
                    or ("stop_sha" not in e and (e.get("at") or "") >= (active.get("updated_at") or "")))
               for e in audit):
            return False  # preserve later human edits, including an explicit continuation decision
        if all(metadata.get(k) == v for k, v in (("stage", stage), ("gate", gate), ("next_action", next_action))):
            return False
        revision = metadata["revision"] + 1
        previous = {k: copy.deepcopy(metadata.get(k)) for k in ("stage", "gate", "next_action")}
        metadata = board._bumped(metadata, revision, "execution-sync", now)
        metadata.update(stage=stage, gate=gate, next_action=next_action)
        if stage == "Blocked" and not unrelated_blocker:
            life["workflow_hold"] = {"workflow_id": active["workflow_id"], "revision": revision,
                                     "stage": stage, "gate": gate, "next_action": next_action}
        else:
            life.pop("workflow_hold", None)
        doc = copy.deepcopy(ticket)
        doc.update(board=metadata, lifecycle=life, updated_at=now)
        doc["history"] = audit + [{
            "action": "workflow_placement", "by": "execution-sync", "at": now, "revision": revision,
            "workflow_id": active["workflow_id"], "state": state, "previous": previous,
            "supersedes": copy.deepcopy(hold) if owned else None,
            **({"stop_sha": stop_sha} if stop_sha else {})}]
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
        return True


def cancel_barrier(board, task_id: int, ledger: dict | None, *, settings=None, preparing=False) -> str | None:
    """Why no launch may be committed now: the ledger's or the ticket's cancellation barrier, else None.

    Read under the ledger lock by every durable launch commit. Cancellation
    writes the ticket barrier and then the ledger barrier while holding the
    same lock, so a commit sees either neither or the barrier; the ticket
    barrier alone suffices when the ledger write failed. An unreadable ticket
    refuses the launch.
    """
    from harmony import orchestration_stop
    active_settings = (ledger or {}).get("active", {}) or {'settings': settings or {}}
    from . import task_transition
    if (active_settings.get("settings") or {}).get("scoped_execution") and not task_transition.scoped_allowed(board, task_id, active_settings.get("settings")):
        return "A subsequent Stop revoked this operation; no further managed phase may launch"
    if (not preparing and orchestration_stop.requested(board.workflow / "execution-queue" / "queue.json")
            and not task_transition.scoped_allowed(board, task_id, active_settings.get("settings"))):
        return "Orchestration stopped by the operator; resume explicitly before starting managed work"
    if ledger is not None and ledger.get("cancel"):
        return "cancellation was requested; no further phase is launched"
    try:
        ticket = board.read_ticket(task_id)
        if store._dict(ticket.get('board')).get('archived'):
            return 'The task was archived; no further managed phase may launch'
        problem = store.cancellation_problem(ticket)
    except store.StoreError as exc:
        return f"the ticket cannot be read ({exc.message}); no further phase is launched"
    return problem


def _graphs(board) -> "task_graph.GraphStore":
    return task_graph.GraphStore(task_graph.tc.Store(board.project_root, board.workflow, None),
                                 board.workflow / "graphs")


def _settle_finished_gate(board, task_id: int, ledger: dict, now: str) -> None:
    """An awaiting_gate workflow whose graph release completed is finished; nothing else ends a guard here."""
    active = ledger.get("active")
    if not active or active.get("state") != "awaiting_gate":
        return
    graph, _ = board.graph(task_id)
    release = next((n for n in (graph or {}).get("nodes", []) if n["type"] == "release"), None)
    if graph is not None and graph.get("created_at") == active.get("graph_created_at") and release \
            and release["state"] == "completed":
        _finish(ledger, "completed", "release gate completed", now)


# --------------------------------------------------------------------------
# kickoff and approval continuation
# --------------------------------------------------------------------------


def _claim(ledger: dict, ticket: dict, settings: dict, digest: str, auth: tuple, request_id: str, now: str,
           graph: dict | None) -> dict:
    ledger["sequence"] = int(ledger.get("sequence", 0)) + 1
    workflow_id = f"{ticket['id']}-w{ledger['sequence']}"
    # The claim is bound to the graph it continues (None: the worker lays out a new one) and names the execution
    # contract it was made under, so later checks never infer it from what the settings happen to contain.
    ledger["active"] = {"workflow_id": workflow_id, "request_id": request_id, "state": "dispatch_pending",
                        "contract": CLAIM_CONTRACT,
                        "default_ceiling": DEFAULT_CEILING if settings.get("budget") else HISTORICAL_DEFAULT_CEILING,
                        "claimed_at": now, "updated_at": now, "execution_sha": digest,
                        "authorization": {"state": auth[0], "approval_request_id": auth[1], "basis": auth[2]},
                        "settings": copy.deepcopy(settings),
                        "graph_created_at": graph["created_at"] if graph else None,
                        "graph_revision": graph["revision"] if graph else None,
                        "dispatch": None, "owner": None, "attempts": [], "reason": None}
    if auth[1]:
        ledger["consumed"] = list(dict.fromkeys([*(ledger.get("consumed") or []), auth[1]]))
    ledger["pending_intent"] = None
    if settings.get('scoped_execution'):
        ledger['active']['transition_id'] = settings['scoped_execution']['operation_id']
    return ledger["active"]


def _kickoff_entry(board_state: dict, revision: int, actor: str, now: str, **extra) -> tuple[dict, dict]:
    fields = ["stage"] if board_state.get("stage") != "In Progress" else []
    new_board = store.Board._bumped(board_state, revision, actor, now)
    new_board["stage"] = "In Progress"
    entry = {"at": now, "by": actor, "action": "kickoff", "revision": revision, **extra}
    if fields:
        entry["board_fields"] = fields
    return new_board, entry


def _replacement_ownership_problem(board, task_id: int, active: dict) -> str | None:
    owner = store._dict(active.get("owner"))
    if owner.get("host") and owner["host"] != socket.gethostname():
        return "Worker ownership on another host is uncertain"
    if runner_lives(task_id, active.get("workflow_id")):
        return "Worker/supervisor ownership is live or uncertain"
    if not _worker_gone(board.workflow, task_id):
        return "Worker ownership is live or uncertain"
    return None


def _replaceable(board, task_id: int, active: dict | None) -> bool:
    """A stopped (or never dispatched) workflow of which provably nothing runs: Start may continue or replace it."""
    return (bool(active) and active["state"] in ("stopped", "dispatch_pending")
            and _replacement_ownership_problem(board, task_id, active) is None)


def definition_operation_problem(ticket: dict, ledger: dict) -> str | None:
    if ledger.get("pending_ticket_commit"):
        return "Start's ticket write is incomplete; retry the original Start operation before requesting another approval"
    operation = store._dict(ledger.get("definition_operation"))
    provenance = store._dict(ticket.get("definition_provenance"))
    request = provenance.get("clarification_request")
    if operation.get("state") == "prepared" or (request and store._approved_request(ticket, request) is None):
        return "definition save is incomplete; retry that same save with its original revision and content (no new execution approval is needed)"
    return None


def continuity_claim(ledger: dict) -> dict | None:
    """A definition save settles ownership, not the operation's budgets or decisions."""
    return ledger.get("active") or next((r for r in reversed(ledger.get("history") or [])
                                         if r.get("workflow_id") == ledger.get("continuation_workflow")), None)


def _replayed(board, task_id: int, ledger: dict, known: dict) -> dict:
    """A remembered Start's outcome again: a claim whose dispatch never began is resumed by its own retry only."""
    outcome = copy.deepcopy(known["outcome"])
    active = ledger.get("active") or {}
    outcome["dispatch"] = (outcome.get("workflow_id") == active.get("workflow_id")
                           and active.get("state") == "dispatch_pending"
                           and cancel_barrier(board, task_id, ledger) is None)
    outcome["replayed"] = True
    return outcome


def replay_start(board, task_id: object, request_id: object) -> dict | None:
    """The remembered outcome of Start `request_id` (as its own retry returns it), or None when it is unknown.

    Never claims anything new: only a claim that request already made and never dispatched is dispatched again.
    """
    task_id = store.parse_task_id(task_id)
    if not (isinstance(request_id, str) and REQUEST_ID_RE.match(request_id)):
        return None
    ledger_store = Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ledger_store.locked():
        ledger = ledger_store.load()
        _settle_start_ticket(board, task_id, ledger, ledger_store)
        operation_problem = definition_operation_problem(board.read_ticket(task_id), ledger)
        if operation_problem:
            raise ExecutionError("Not started: " + operation_problem, code=409)
        known = ledger["requests"].get(request_id)
        return None if known is None else _replayed(board, task_id, ledger, known)


def approved_start(ticket: dict, approval_request_id: str) -> str | None:
    """The Start request an approved task_execute request continued, from the ticket's own kickoff record."""
    for entry in reversed(ticket.get("history") if isinstance(ticket.get("history"), list) else []):
        if (isinstance(entry, dict) and entry.get("action") == "kickoff"
                and entry.get("approval_request_id") == approval_request_id):
            return entry.get("request_id")
    return None


def kickoff(board, config: dict, task_id: object, *, request_id: object, expected_revision: object,
            actor: str, now: str, live=(), probe=None, request_approval: bool = True, admit=None,
            launch: bool = True, environment_resolution=None, prepare_changed_terms: bool = False) -> dict:
    """One explicit human Start on a To Do card. Returns its outcome.

    The card must be in To Do at exactly `expected_revision`, so what is
    evaluated is what the human saw. `live` is the recorder's live-run proof
    (see `live_runs`), taken before any lock: any live or uncertain run of this
    task refuses the Start, whether a ledger knows it or not. A stopped workflow
    whose definition and consent still hold is resumed; otherwise a new one is
    claimed only with its own authorization. The caller dispatches only when
    `dispatch` is true, after every lock is released.

    The execution queue (task_queue.py) dispatches through this same call with
    `request_approval=False` (an unauthorized task is refused, outcome
    `not_authorized`, and no approval request or launch intent is recorded) and
    `admit`, a callable evaluated under the board and ledger locks before
    anything is written: a returned reason refuses the claim (`not_admitted`)
    and nothing is recorded.

    With `launch=False` (chat's execution offer, task_chat.py) whatever would claim or resume a workflow is
    reported as outcome `authorized` instead, with the offer and nothing written: the offer never launches.
    An unauthorized task still gets the same Start request and launch intent, so approving it continues this
    Start exactly as the board's Approve does.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    if not (isinstance(request_id, str) and REQUEST_ID_RE.match(request_id)):
        raise ExecutionError("request_id (8-80 letters, digits, - or _) is required for a Start")
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
        raise ExecutionError("expected_revision (an integer) is required")
    from . import task_transition
    transition = task_transition.plan(board, config, task_id)
    if transition['state'] == 'resume' and not prepare_changed_terms:
        actual_revision = store._normalise_board(board.read_ticket(task_id).get('board'), {})['revision']
        if actual_revision != expected_revision: raise store.StaleEdit(task_id, expected_revision, actual_revision)
        recovered = task_transition.continue_task(board, config, task_id, actor=actor, now=now, live=live, probe=probe,
            launch=launch, environment_resolution=environment_resolution, admit=admit, automatic=not request_approval)
        if recovered.get('dispatch'):
            recovered.update(outcome='dispatched', resumed=True)
        return recovered
    if environment_resolution is not None and transition['state'] != 'progress':
        raise ExecutionError('Environment resolution applies only to an existing stopped workflow', code=409)
    if transition['state'] == 'fresh_waiting':
        if launch:
            return task_transition.start_fresh(board, config, task_id,
                approval_request_id=transition['request']['id'], actor=actor, now=now, live=live, probe=probe, admit=admit)
        return {'task_id': task_id, 'request_id': request_id, 'outcome': 'authorized', 'dispatch': False,
                'settings': copy.deepcopy(transition['request']['execution_offer']),
                'authorization': 'authorized_approval', 'message': 'Existing task-specific approval retained; nothing launched'}
    if (launch and request_approval and transition['state'] == 'ordinary'
            and task_transition.paused(board, task_id)
            and not task_transition.scoped_allowed(board, task_id, effective_settings(config, board.read_ticket(task_id))[0])):
        return kickoff(board, config, task_id, request_id=request_id, expected_revision=expected_revision,
                       actor=actor, now=now, live=live, probe=probe, request_approval=True, admit=admit, launch=False)
    if transition["state"] in ("additional_offer", "awaiting_approval", "approved_waiting", "recovering"):
        if transition.get("request", {}).get("state") == "approved" and launch:
            return after_decision(board, config, task_id, approval_request_id=transition["request"]["id"],
                decision="approve", actor=actor, now=now, live=live, probe=probe, admit=admit)
        if not request_approval:
            return {"task_id": task_id, "request_id": request_id, "outcome": "not_authorized", "dispatch": False,
                    "message": "A separately bounded continuation offer must be approved before dispatch"}
        return task_transition.prepare(board, config, task_id, expected_revision=expected_revision,
                                       actor=actor, now=now, live=live)
    fingerprint = _digest({"task_id": task_id, "expected_revision": expected_revision})
    ledger_store = Ledger(board.workflow, task_id)

    def held_back(ticket: dict, authorization_state: str, why: str) -> dict:
        settings = effective_settings(config, ticket)[0]
        return {"task_id": task_id, "request_id": request_id, "dispatch": False, "replayed": False,
                "outcome": "authorized", "authorization": authorization_state,
                "settings": execution_offer(ticket, settings, execution_digest(ticket, settings), board.project_root),
                "message": f"Execution is already authorized ({why}); nothing was started. Only an explicit "
                           "approval of this offer starts it"}

    with store._Lock(board.lock_path), ledger_store.locked():
        from harmony import task_queue
        preparation = not launch
        candidate = board.read_ticket(task_id)
        project_problem = project_settings.managed_problem(board, task_id)
        if preparation:
            project_problem = task_transition.preparation_problem(board, task_id)
        scope_settings = effective_settings(config, candidate)[0]
        if not preparation and task_transition.paused(board, task_id) and not task_transition.scoped_allowed(board, task_id, scope_settings):
            return {'task_id': task_id, 'request_id': request_id, 'dispatch': False,
                    'outcome': 'not_authorized', 'reason': 'Task-specific approval is required while dispatch is paused',
                    'message': 'Not started: prepare and approve a task-specific operation; general dispatch remains paused'}
        provider_problem = (task_queue.managed_provider_problem(task_queue.QueueStore(board.workflow).load())
                            or (project_problem if not task_transition.scoped_allowed(board, task_id, scope_settings) else None))
        if provider_problem:
            return {"task_id": task_id, "request_id": request_id, "dispatch": False, "replayed": False,
                    "outcome": "missing_config", "problems": [provider_problem], "message": provider_problem}
        ledger = ledger_store.load()
        _settle_start_ticket(board, task_id, ledger, ledger_store)
        known = ledger["requests"].get(request_id)
        if known is not None:
            if known["fingerprint"] != fingerprint:
                raise ExecutionError(f"request {request_id} was already used for a different kickoff; nothing "
                                     "was started", code=409)
            operation_problem = definition_operation_problem(board.read_ticket(task_id), ledger)
            if operation_problem:
                raise ExecutionError("Not started: " + operation_problem, code=409)
            # A claim whose dispatch never began is resumed by its own retry; nothing else relaunches.
            return _replayed(board, task_id, ledger, known)
        ticket = board.read_ticket(task_id)
        original_ticket = ticket
        if preparation:
            ticket = task_transition.fresh_ticket(board, config, task_id, ticket)
        operation_problem = definition_operation_problem(ticket, ledger)
        if operation_problem:
            raise ExecutionError("Not started: " + operation_problem, code=409)
        board_state = store._normalise_board(ticket.get("board"), ticket)
        if board_state["revision"] != expected_revision:
            raise store.StaleEdit(task_id, expected_revision, board_state["revision"])
        barrier = cancel_barrier(board, task_id, ledger, settings=effective_settings(config, ticket)[0], preparing=preparation)
        if barrier:
            raise ExecutionError(f"Not started: {barrier}", code=409)
        interrupted = _interrupted_reopen_kickoff(task_id, ticket, board_state, ledger)
        if interrupted is not None:  # its ticket already records the Start; only the claim is finished
            if not launch:
                return held_back(ticket, "authorized_approval", "an approved Start was interrupted before dispatch")
            outcome = _recover_reopen_claim(board, config, task_id, ticket, board_state, ledger, interrupted,
                                            request_id=request_id, live=live, probe=probe, admit=admit, now=now)
            if outcome["dispatch"]:
                _remember(ledger, request_id, fingerprint, outcome, now, expected_revision=expected_revision)
                ledger_store.write(ledger)
            return outcome
        changed_terms = (prepare_changed_terms and ledger.get('active')
                         and execution_digest(ticket, effective_settings(config, ticket)[0]) != ledger['active'].get('execution_sha'))
        decision_offer = (prepare_changed_terms and ledger.get('active')
                          and held_decision(board, task_id, ledger['active'])
                          and _environment_hold(board, task_id, ledger['active']) is None)
        if isinstance(ledger.get('active'), dict) and recovery_route(ledger['active']) == 'resume' and not (changed_terms or decision_offer):
            # The state changed after planning. Never fall through to the legacy
            # replacement path: retry through the shared recovery guards.
            return {'task_id': task_id, 'workflow_id': ledger['active']['workflow_id'],
                    'outcome': 'recovery_required', 'state': 'stopped', 'dispatch': False,
                    'message': 'Execution stopped during admission; retry Continue to reconcile its recovery'}
        if board_state["stage"] != "Next" or ticket.get("status") == "DONE":
            raise ExecutionError(f"Task #{task_id} is in {board_state['stage']}; only a To Do card has Start", code=409)
        # Under the board lock, so a local delivery that checked the checkout free under it excludes this claim.
        refused = (admit() if admit is not None else None) or delivery_hold(board, exclude=task_id)
        if refused:
            return {"task_id": task_id, "request_id": request_id, "dispatch": False, "replayed": False,
                    "outcome": "not_admitted", "problems": [refused], "message": "Not started: " + refused}
        revision = expected_revision
        doc = ticket
        _settle_finished_gate(board, task_id, ledger, now)
        settings, problems = effective_settings(config, doc)
        problems = definition_problems(doc) + dependency_problems(board, doc) + problems + capability_problems(board.project_root, settings, probe)
        digest = execution_digest(doc, settings)
        approved = authorization(doc, revision, digest, ledger)[0] == "authorized_approval"
        offer = execution_offer(doc, settings, digest, board.project_root)
        outcome = {"task_id": task_id, "request_id": request_id, "settings": offer, "dispatch": False,
                   "replayed": False}
        active = ledger.get("active")
        activity = task_activity(live, task_id)
        graph, _ = _load_graph(board, task_id)
        resume_problems = None
        previous = continuity_claim(ledger)
        hold = held_decision(board, task_id, previous) if previous and not active else None
        if active and _replaceable(board, task_id, active):
            resume_problems = preflight(board, config, task_id, active, activity, probe)[0]
            if not resume_problems and active.get("graph_created_at") is not None:
                resume_problems = graph_problems(graph, active["settings"], active)
            hold = held_decision(board, task_id, active)
            if hold:  # never resumed under the consent it held before the question arose
                resume_problems = [f"it stopped for a scope or permission decision on review run "
                                   f"{hold.get('run_id')}, which needs a new execution approval"] + resume_problems
        if activity:
            outcome.update(outcome="already_active", workflow_id=(active or {}).get("workflow_id"),
                           state="running", problems=[_activity_problem(activity)],
                           message="Not started: " + _activity_problem(activity))
        elif active and resume_problems is None:
            ownership = (_replacement_ownership_problem(board, task_id, active)
                         if active["state"] in ("stopped", "dispatch_pending") else None)
            outcome.update(outcome="already_active", workflow_id=active["workflow_id"], state=active["state"],
                           message=ownership or (f"workflow {active['workflow_id']} is already active ({active['state']}); "
                                                 "nothing was started again"))
        elif active and not resume_problems:
            if not launch:
                return held_back(doc, active["authorization"]["state"],
                                 f"stopped workflow {active['workflow_id']} resumes under its own consent")
            # The same workflow continues under the consent it already holds, re-checked just now.
            if active.get("queued_recovery") and not active.get("project_pause"):
                allowed = (_limits(active) or {}).get("recovery_retries", 0)
                if _recovery(active)["recovery_retries"] >= allowed:
                    return {**outcome, "outcome": "not_admitted", "problems": ["the approved worker recovery allowance is exhausted"],
                            "message": "Not resumed: the approved worker recovery allowance is exhausted; review additional retry authorization"}
                active["recovery"] = _recovery_event(active, "worker_retry", "settled queued hold cleared", now,
                                                       spend="recovery_retries")
            active.pop("project_pause", None)
            active.pop("queued_recovery", None)
            revision += 1
            active.pop("interruption", None)
            active.update(state="dispatch_pending", owner=None, dispatch=None, reason=None, updated_at=now,
                          resumed=int(active.get("resumed") or 0) + 1)
            new_board, entry = _kickoff_entry(board_state, revision, actor, now, request_id=request_id,
                                              workflow_id=active["workflow_id"], outcome="resumed",
                                              authorization=active["authorization"]["state"])
            doc = copy.deepcopy(doc)
            doc["board"] = new_board
            doc["history"] = board._audit(task_id, doc) + [entry]
            outcome.update(outcome="dispatched", resumed=True, workflow_id=active["workflow_id"], dispatch=True,
                           authorization=active["authorization"]["state"],
                           message=f"Resumed workflow {active['workflow_id']}; it shows as running only once the "
                                   "recorder confirms the run")
        elif problems or dispatch_graph_problems(board, task_id, settings, doc, ledger, approved=approved):
            problems = problems + dispatch_graph_problems(board, task_id, settings, doc, ledger, approved=approved)
            if resume_problems:
                problems.append(f"stopped workflow {active['workflow_id']} cannot resume: "
                                + "; ".join(resume_problems))
            outcome.update(outcome="missing_config", problems=problems,
                           message="Not started: " + "; ".join(problems))
        else:
            auth = reopened_authorization(authorization(doc, revision, digest, ledger), doc, graph,
                                          board.graph_raw(task_id), ledger)
            scope_problem = task_transition.scoped_authority_problem(board, task_id, settings, auth)
            if scope_problem:
                auth = ('not_authorized', None, scope_problem)
            binding = decision_binding(previous["workflow_id"], hold) if hold else None
            if hold and auth[0].startswith("authorized") and not resolves_decision(doc, binding, auth):
                # A standing grant, or an approval of an offer that did not name this question, never answers it.
                auth = ("decision_pending", None, f"workflow {previous['workflow_id']} stopped for a scope or "
                        f"permission decision (review run {hold.get('run_id')}); approve the work as it now stands")
            if binding:  # the offer names the exact question before anyone approves it
                offer = {**offer, "resolves_decision": binding}
                outcome["settings"] = offer
            if auth[0].startswith("authorized") and not launch:
                return held_back(doc, auth[0], auth[2])
            if auth[0].startswith("authorized"):
                if active:  # stopped, provably not running, and its own consent no longer covers this work
                    _finish(ledger, "superseded", "replaced by a new Start: " + "; ".join(resume_problems), now)
                graph, journal = _begin_reopened_cycle(board, task_id, doc, settings, ledger, ledger_store, auth,
                                                       request_id, now)
                claimed = _claim(ledger, doc, settings, digest, auth, request_id, now, graph)
                _continue_claim(ledger, claimed, previous, graph, hold, auth, now)
                revision += 1
                new_board, entry = _kickoff_entry(board_state, revision, actor, now, request_id=request_id,
                                                  workflow_id=claimed["workflow_id"], outcome="dispatched",
                                                  authorization=auth[0],
                                                  **_claimed_reopen(ledger, journal, claimed["workflow_id"]))
                if journal is not None:
                    _new_cycle_board(doc, new_board, entry, claimed["workflow_id"])
                doc = copy.deepcopy(doc)
                doc["board"] = new_board
                doc["history"] = board._audit(task_id, doc) + [entry]
                outcome.update(outcome="dispatched", workflow_id=claimed["workflow_id"], dispatch=True,
                               authorization=auth[0],
                               message=f"Started workflow {claimed['workflow_id']}; it shows as running only once "
                                       "the recorder confirms the run")
            elif not request_approval:
                outcome.update(outcome="not_authorized", reason=auth[2], problems=[auth[2]],
                               message=f"Not started: execution is not authorized ({auth[2]}); approve its execution "
                                       "request in Inspect first")
            else:
                doc, request = _execution_request(board, task_id, doc, board_state, revision, offer, request_id,
                                                  actor, now)
                revision = store._normalise_board(doc.get("board"), doc)["revision"]
                ledger["pending_intent"] = {"request_id": request_id, "approval_request_id": request["id"],
                                            "execution_sha": digest, "at": now,
                                            **({'fresh': True} if settings.get('scoped_execution') else {})}
                outcome.update(outcome="awaiting_approval", approval_request=copy.deepcopy(request),
                               reason=auth[2], message=f"Execution approval required ({auth[2]}): review the scope, "
                               "criteria and role settings in Inspect, then Approve, Request Changes or Defer")
        _commit_start(board, task_id, ledger, ledger_store, original_ticket, doc, request_id, fingerprint, outcome, now,
                      expected_revision=expected_revision)
    return outcome


def _execution_request(board, task_id: int, doc: dict, board_state: dict, revision: int, offer: dict,
                       kickoff_id: str | None, actor: str, now: str, via: str = "kickoff", *, bind_offer: bool = False) -> tuple[dict, dict]:
    """The pending task_execute request for this exact offer: reused while it still holds, else a new one.

    A request-only preparation request and a Start's request are never reused for each other: approving the
    first never continues a Start, approving the second does.
    """
    requests = board._requests(task_id, doc)
    graph_raw = board.graph_raw(task_id)
    for request in requests:
        if (request.get("state") == "pending" and request.get("action") == "task_execute"
                and (request.get("via") == "preparation") == (via == "preparation")
                and store._dict(request.get("execution_offer")).get("execution_sha") == offer["execution_sha"]
                and store._dict(request.get("execution_offer")).get("resolves_decision") == offer.get(
                    "resolves_decision")
                and (not bind_offer or store._dict(request.get("binding")).get("execution_offer_sha") == store._digest(offer))
                and store.binding_holds(request.get("binding"), doc, revision, graph_raw, action="task_execute")):
            return doc, request
    revision += 1
    binding = store.current_binding(doc, revision, graph_raw)
    if bind_offer:
        binding["execution_offer_sha"] = store._digest(offer)
    summary = (f"Approve execution of the {offer['workflow']} workflow (request only; Start runs it): "
               if via == "preparation" else f"Start the {offer['workflow']} workflow: ")
    request = {"id": f"{task_id}-task_execute-{len(requests) + 1}", "task_id": task_id, "action": "task_execute",
               "gate_id": store.default_gate("task_execute"), "scope": store.ACTION_SCOPES["task_execute"],
               "binding": binding, "binding_token": store.binding_token(binding),
               "summary": summary + (offer["scope"] or ""),
               "evidence": [], "content_ref": f"execution {offer['execution_sha']}", "resolves_blocker": None,
               "execution_offer": copy.deepcopy(offer), "requested_at": now, "requested_by": actor, "via": via,
               "state": "pending", "decision": None}
    out = copy.deepcopy(doc)
    updated = copy.deepcopy(requests)
    superseded = []
    for old in updated:
        if old.get("state") == "pending" and old.get("action") == "task_execute":
            old["state"] = "superseded"
            old["decision"] = {"decision": "superseded", "at": now, "by": actor, "by_request": request["id"]}
            superseded.append(old["id"])
    out["approval_requests"] = updated + [request]
    out["board"] = store.Board._bumped(board_state, revision, actor, now)
    entry = {"at": now, "by": actor, "action": "approval_request", "revision": revision, "via": via,
             "kickoff_request_id": kickoff_id, "request": copy.deepcopy(request)}
    if superseded:
        entry["superseded"] = superseded
    out["history"] = board._audit(task_id, doc) + [entry]
    return out, request


def request_execution(board, config: dict, task_id: object, *, expected_revision: object, actor: str, now: str,
                      live=(), probe=None, preserve_start_offer=False) -> dict:
    """Request only: the task_execute approval request for the task's current definition, settings, validation
    and binding, after preparation.

    Never claims, dispatches or records a launch intent, whatever grant or earlier Start intent exists: an
    existing authorization is reported (Start runs it), and a pending Start's request this one supersedes no
    longer carries that Start's intent. Approving the request records the approval only; a later explicit Start
    re-checks everything and runs it. A repeat while the same request still holds returns it unchanged.
    Staged queue placement can reuse an exact pending Start offer. Queue admission then owns when it can run.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
        raise ExecutionError("expected_revision (an integer) is required")
    ledger_store = Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ledger_store.locked():
        ledger = ledger_store.load()
        ticket = board.read_ticket(task_id)
        from . import task_transition
        ticket = task_transition.fresh_ticket(board, config, task_id, ticket)
        operation_problem = definition_operation_problem(ticket, ledger)
        if operation_problem:
            raise ExecutionError("No approval offered: " + operation_problem, code=409)
        board_state = store._normalise_board(ticket.get("board"), ticket)
        revision = board_state["revision"]
        settings, problems = effective_settings(config, ticket)
        digest = execution_digest(ticket, settings)
        offer = execution_offer(ticket, settings, digest, board.project_root)
        previous = continuity_claim(ledger)
        decision = held_decision(board, task_id, previous)
        if decision:
            offer["resolves_decision"] = decision_binding(previous["workflow_id"], decision)
        outcome = {"task_id": task_id, "settings": offer, "dispatch": False, "launch_intent": False,
                   "replayed": False}
        graph_raw = board.graph_raw(task_id)
        intent = ledger.get("pending_intent") or {}
        for request in board._requests(task_id, ticket):
            reuse_start = (preserve_start_offer and request.get("via") == "kickoff"
                           and request.get("id") == intent.get("approval_request_id")
                           and store._dict(request.get("execution_offer")).get("resolves_decision") == offer.get("resolves_decision"))
            if (request.get("state") == "pending" and request.get("action") == "task_execute"
                    and (request.get("via") == "preparation" or reuse_start)
                    and store._dict(request.get("execution_offer")).get("execution_sha") == digest
                    and store.binding_holds(request.get("binding"), ticket, revision, graph_raw,
                                            action="task_execute")):
                outcome.update(outcome="awaiting_approval", approval_request=copy.deepcopy(request), replayed=True,
                               message="Existing execution offer retained for queue approval." if reuse_start else REQUEST_ONLY_MESSAGE)
                return outcome
        if revision != expected_revision:
            raise store.StaleEdit(task_id, expected_revision, revision)
        barrier = cancel_barrier(board, task_id, ledger, preparing=True)
        if barrier:
            raise ExecutionError(f"No approval requested: {barrier}", code=409)
        if board_state["stage"] != "Next" and ticket.get("status") != "DONE":
            problems.append(f"the card is in {board_state['stage']}; move it to To Do first (Start runs only from "
                            "To Do, and a later move would make the approval stale)")
        problems = definition_problems(ticket) + problems + capability_problems(board.project_root, settings, probe)
        mode_problem = task_transition.preparation_problem(board, task_id)
        if mode_problem:
            problems.append(mode_problem)
        active = ledger.get("active")
        if active:
            problems.append(f"workflow {active.get('workflow_id')} is {active.get('state')}; no new execution "
                            "approval is requested while it is claimed")
        if intent.get("continuation"):
            problems.append("a bounded continuation decision is pending; decide it in Inspect first")
        activity = _activity_problem(task_activity(live, task_id))
        if activity:
            problems.append(activity)
        problems += dispatch_graph_problems(board, task_id, settings, ticket, ledger)
        if problems:
            outcome.update(outcome="missing_config", problems=problems,
                           message="No approval was requested: " + "; ".join(problems))
            return outcome
        auth = reopened_authorization(authorization(ticket, revision, digest, ledger), ticket,
                                      _load_graph(board, task_id)[0], board.graph_raw(task_id), ledger)
        scope_problem = task_transition.scoped_authority_problem(board, task_id, settings, auth)
        if scope_problem:
            auth = ('not_authorized', None, scope_problem)
        if auth[0].startswith("authorized"):
            outcome.update(outcome="already_authorized", authorization=auth[0],
                           message=f"Execution of exactly this definition and these settings is already authorized "
                                   f"({auth[2]}); no new approval was requested and nothing was started. Start "
                                   "re-checks everything and runs it")
            return outcome
        doc, request = _execution_request(board, task_id, ticket, board_state, revision, offer, None, actor, now,
                                          via="preparation")
        withdrawn = intent.get("approval_request_id")
        if withdrawn and withdrawn != request["id"] and any(
                r.get("id") == withdrawn and r.get("state") == "superseded" for r in doc["approval_requests"]):
            # The superseded Start request can no longer be approved; its intent must not outlive it.
            doc["history"][-1]["withdrew_start_intent"] = intent.get("request_id")
            ledger["pending_intent"] = None
            ledger_store.write(ledger)
        store._replace_atomically(board.tickets / f"{task_id}.json", doc)
        outcome.update(outcome="awaiting_approval", approval_request=copy.deepcopy(request),
                       message=REQUEST_ONLY_MESSAGE)
    return outcome


REQUEST_ONLY_MESSAGE = ("Execution approval requested for exactly this definition, these models and this validation. "
                        "Approving records the approval only: nothing starts until you press Start, which re-checks "
                        "everything first")


def _declined_offer_ticket(board, task_id: int, ticket: dict, board_state: dict, intent: dict, actor: str,
                           now: str) -> dict:
    """A declined continuation offer no longer asks for a decision: the blocker's own next action applies again."""
    continuation = intent.get("continuation") or {}
    action = store._dict(ticket.get("blocker")).get("human_action")
    if not continuation or continuation.get("kind") or not action or board_state.get("next_action") == action:
        return ticket
    revision = board_state["revision"] + 1
    doc = copy.deepcopy(ticket)
    doc["board"] = store.Board._bumped(board_state, revision, actor, now)
    doc["board"]["next_action"] = action
    doc["history"] = board._audit(task_id, ticket) + [{"at": now, "by": actor, "action": "edit", "revision": revision,
                                                       "board_fields": ["next_action"]}]
    return doc


def after_decision(board, config: dict, task_id: object, *, approval_request_id: str, decision: str,
                   actor: str, now: str, live=(), probe=None, admit=None, admit_claim=None) -> dict | None:
    """Continue (or close) only the pending kickoff intent this exact task_execute decision answered.

    `admit`, a callable evaluated under the locks, is the checkout's answer for a return for corrections.
    `admit_claim` (chat, task_chat.py) is evaluated under the same locks just before an approved Start would
    claim: a returned reason refuses the claim (`not_admitted`), nothing is written and the intent stays pending.
    When the approval no longer covers the task's current terms the outcome carries `terms_changed`.
    """
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    ledger_store = Ledger(board.workflow, task_id)
    with store._Lock(board.lock_path), ledger_store.locked():
        ledger = ledger_store.load()
        _settle_start_ticket(board, task_id, ledger, ledger_store)
        intent = ledger.get("pending_intent")
        if not intent or intent.get("approval_request_id") != approval_request_id:
            active = ledger.get("active") or {}
            known = ledger["requests"].get(active.get("request_id"))
            if decision == "approve" and known and store._dict(active.get("authorization")).get("approval_request_id") == approval_request_id:
                return _replayed(board, task_id, ledger, known)
            return None
        if intent.get('validation_amendment') and decision == 'approve':
            from harmony import task_validation_amendment
            try:
                result = task_validation_amendment.activate(board, config, task_id, ledger, ledger_store, intent,
                    approval_request_id=approval_request_id, actor=actor, now=now, live=live, probe=probe, admit=admit)
            except store.StoreError as exc:
                result = {'outcome': 'error', 'dispatch': False, 'message': exc.message, 'validation_amendment': True}
            if not result['dispatch']:
                current = ledger_store.load()
                waiting = current.get('pending_intent') or {}
                if (waiting.get('approval_request_id') == approval_request_id
                        and waiting.get('admission_problem') != result['message']):
                    waiting['admission_problem'] = result['message']
                    ledger_store.write(current)
            return result
        if intent.get("continuation") and decision == "approve":
            from harmony import task_continuation
            try:
                return task_continuation.activate_locked(board, config, task_id, ledger, ledger_store, intent,
                    approval_request_id=approval_request_id, actor=actor, now=now, live=live, probe=probe,
                    admit=admit)
            except (OSError, ValueError) as exc:
                raise ExecutionError("Continuation activation interrupted; no provider was dispatched. Preserve "
                                     "the ledger and graph archive and inspect the failed write before retrying: "
                                     + str(exc), code=409) from None
        previous = ledger["requests"].get(intent["request_id"]) or {}
        outcome = {**copy.deepcopy(previous.get("outcome") or {}), "task_id": task_id,
                   "request_id": intent["request_id"], "dispatch": False, "replayed": False}
        ticket = board.read_ticket(task_id)
        board_state = store._normalise_board(ticket.get("board"), ticket)
        doc = ticket
        barrier = cancel_barrier(board, task_id, ledger, settings=effective_settings(config, ticket)[0])
        if barrier:
            ledger["pending_intent"] = None
            outcome.update(outcome="cancelled", message=f"Not started: {barrier}")
        elif decision != "approve":
            ledger["pending_intent"] = None
            outcome.update(outcome="declined", message=f"Execution {decision.replace('_', ' ')}: nothing was started")
            if not intent.get('validation_amendment'):
                doc = _declined_offer_ticket(board, task_id, ticket, board_state, intent, actor, now)
        else:
            retained = ledger.get("active")
            ownership = (_replacement_ownership_problem(board, task_id, retained)
                         if retained and retained["state"] in ("stopped", "dispatch_pending") else None)
            if ownership:
                # The approval stays recorded, with its intent pending. It is
                # not proof that an older worker or supervisor has exited.
                return {**outcome, "outcome": "not_admitted", "problems": [ownership],
                        "message": "Approved, but not started: " + ownership}
            _settle_finished_gate(board, task_id, ledger, now)
            settings, problems = effective_settings(config, ticket)
            problems = (definition_problems(ticket) + dependency_problems(board, ticket) + problems
                        + capability_problems(board.project_root, settings, probe))
            digest = execution_digest(ticket, settings)
            auth = reopened_authorization(authorization(ticket, board_state["revision"], digest, ledger), ticket,
                                          _load_graph(board, task_id)[0], board.graph_raw(task_id), ledger)
            active = ledger.get("active")
            previous_claim = continuity_claim(ledger)
            stopped = _replaceable(board, task_id, active)
            if active and not stopped:
                problems.append(f"workflow {active['workflow_id']} is already active")
            problem = _activity_problem(task_activity(live, task_id))
            if problem:
                problems.append(problem)
            problems += dispatch_graph_problems(board, task_id, settings, ticket, ledger,
                                                approved=auth[0] == "authorized_approval")
            hold = held_decision(board, task_id, previous_claim) if stopped or not active else None
            if hold and not resolves_decision(ticket, decision_binding(previous_claim["workflow_id"], hold), auth):
                problems.append(f"workflow {previous_claim['workflow_id']} stopped for a scope or permission decision "
                                f"(review run {hold.get('run_id')}) that this approval's offer does not name; Start "
                                "again to request an approval of the work as it now stands")
            if digest != intent.get("execution_sha") or auth[0] != "authorized_approval" \
                    or auth[1] != approval_request_id:
                problems.append("the task or its effective settings changed since the request; the approval does "
                                "not start changed work")
                outcome["terms_changed"] = True
            refused = None
            if not problems and intent.get('fresh'):
                from . import task_continuation
                refused = task_continuation.admission_problem(board, task_id, live, admit)
            if not problems and not refused and admit_claim is not None:
                refused = admit_claim()
            if refused:  # the checkout became busy: nothing is written, so the approved intent still holds
                return {**outcome, "outcome": "not_admitted", "problems": [refused],
                        "message": "Approved, but not started: " + refused}
            ledger["pending_intent"] = None
            if problems:
                outcome.update(outcome="missing_config", problems=problems,
                               message="Approved, but not started: " + "; ".join(problems))
            else:
                if active:  # stopped and provably not running; this approval covers the new work instead
                    _finish(ledger, "superseded", f"replaced by approved request {approval_request_id}", now)
                graph, journal = _begin_reopened_cycle(board, task_id, ticket, settings, ledger, ledger_store, auth,
                                                       intent["request_id"], now)
                claimed = _claim(ledger, ticket, settings, digest, auth, intent["request_id"], now, graph)
                _continue_claim(ledger, claimed, previous_claim, graph, hold, auth, now)
                revision = board_state["revision"] + 1
                new_board, entry = _kickoff_entry(board_state, revision, actor, now,
                                                  request_id=intent["request_id"], workflow_id=claimed["workflow_id"],
                                                  outcome="dispatched", approval_request_id=approval_request_id,
                                                  authorization=auth[0],
                                                  **_claimed_reopen(ledger, journal, claimed["workflow_id"]))
                if journal is not None:
                    _new_cycle_board(ticket, new_board, entry, claimed["workflow_id"])
                doc = copy.deepcopy(ticket)
                doc["board"] = new_board
                doc["history"] = board._audit(task_id, doc) + [entry]
                outcome.update(outcome="dispatched", workflow_id=claimed["workflow_id"], dispatch=True,
                               authorization=auth[0],
                               message=f"Approved and started workflow {claimed['workflow_id']}; it shows as running "
                                       "only once the recorder confirms the run")
        _commit_start(board, task_id, ledger, ledger_store, ticket, doc, intent["request_id"],
                      previous.get("fingerprint") or "", outcome, now)
    return outcome


def begin_dispatch(board, task_id: int, workflow_id: str, now: str | None = None):
    """Move a dispatch_pending claim to launching: (one-time token, held worker lock), or None (already begun).

    The worker lock is taken here, before the ledger says launching, and is
    handed to the worker, so `reconcile` never mistakes a dispatch in flight
    for a worker that is gone.
    """
    # Queue -> ledger, also for manual Start. Only queue-owned operations obey
    # operator pause; the lock orders pause acknowledgment against admission.
    # The token/worker lock is durable admission, not subprocess startup.
    from . import task_queue
    qstore = task_queue.QueueStore(board.workflow)
    with qstore.locked():
        return _begin_dispatch(board, task_id, workflow_id, now, qstore.load())


def dispatch_problem(board, task_id, active, ledger, queue):
    """The durable barriers checked before taking a dispatch token."""
    from . import task_budget, task_queue, task_transition
    scoped = task_transition.scoped_allowed(board, task_id, active.get('settings'))
    current = queue.get('current') or {}
    queued = current.get('task_id') == task_id and (current.get('workflow_id') == active['workflow_id']
                                                  or current.get('request_id') == active.get('request_id'))
    recovery = active.get('recovery_resume') or {}
    if recovery.get('automatic') and (queue.get('operator_pause') or queue.get('orchestration_stop')):
        return 'Automatic recovery is paused. Resume explicitly before retrying the launch.'
    if recovery.get('standalone') and not queued and (
            current or queue.get('paused') or any(row['task_id'] == task_id
                for row in queue['entries'] + queue.get('parked', []))):
        return 'Queue placement changed during standalone recovery; review the held workflow before continuing.'
    if not scoped:
        if problem := project_settings.managed_problem(board, task_id):
            return problem
        if not project_settings.repository_controls(board) and (queue.get('orchestration_stop')
                                                               or (queued and queue.get('operator_pause'))):
            return 'Managed dispatch is stopped. Resume it explicitly before retrying the launch.'
    if not active.get('attempts') and (problem := task_queue.managed_provider_problem(queue)):
        return problem
    return cancel_barrier(board, task_id, ledger) or task_budget.authority_problem(board, task_id, active)


def record_dispatch_hold(board, task_id, workflow_id, reason):
    ledger_store = Ledger(board.workflow, task_id)
    with ledger_store.locked():
        ledger = ledger_store.load()
        active = ledger.get('active') or {}
        if (active.get('workflow_id'), active.get('state')) == (workflow_id, 'dispatch_pending') and active.get('reason') != reason:
            active['reason'] = reason
            ledger_store.write(ledger)


def _begin_dispatch(board, task_id, workflow_id, now, queue):
    from harmony import task_queue
    ledger_store = Ledger(board.workflow, task_id)
    with ledger_store.locked():
        ledger = ledger_store.load()
        active = ledger.get("active")
        if ledger.get("pending_ticket_commit"):
            return None  # the owning Start must finish its durable ticket write first
        if not active or active["workflow_id"] != workflow_id or active["state"] != "dispatch_pending":
            return None
        if any(entry["task_id"] == task_id for entry in task_queue._serial_parked(queue)):
            return None  # a serial continuation must first take its original queue slot
        if problem := dispatch_problem(board, task_id, active, ledger, queue):
            if active.get('reason') != problem:
                active['reason'] = problem
                ledger_store.write(ledger)
            return None
        lock = _worker_lock(board.workflow, task_id)
        if lock is None:  # a worker of this task is still alive: nothing else is launched
            return None
        token = secrets.token_hex(16)
        active.update(state="launching", dispatch={"token": token, "at": now or _now()}, updated_at=now or _now(), reason=None)
        if active.get("transition_id") in ledger.get("transitions", {}):
            ledger["transitions"][active["transition_id"]].update(state="dispatching", dispatch_token=token, dispatch_at=now or _now())
        try:
            ledger_store.write(ledger)
        except BaseException:
            lock.close()
            raise
    return token, lock


def dispatch_failed(board, task_id: int, workflow_id: str, reason: str) -> None:
    """The worker process provably never started: the workflow ends failed and the guard is released."""
    ledger_store = Ledger(board.workflow, task_id)
    with ledger_store.locked():
        ledger = ledger_store.load()
        active = ledger.get("active")
        if active and active["workflow_id"] == workflow_id and active["state"] == "launching" \
                and not active.get("owner"):
            active["pre_provider_failure"] = True  # dispatcher established that no worker process started
            if active.get("transition_id") and _limits(active):
                active.setdefault("dispatch_failures", []).append({"at": _now(), "reason": reason})
                active.update(state="stopped", reason=reason, owner=None, dispatch=None,
                              interruption={"at": _now(), "cause": "launch_failed", "reason": reason})
            else:
                _finish(ledger, "launch_failed", reason, _now())
            ledger_store.write(ledger)


def _freeze_package(runtimes: Path) -> Path:
    """An immutable copy of this package under `runtimes`, named by its content; the same content is the same copy.
    Nothing under tests/ is copied or digested: what production runs (the served-version check's browser harness
    included) lives outside it, so the activation helper's tests-free digest of the copy is this one."""
    files = {path.relative_to(PACKAGE): (path.read_bytes(), path.stat().st_mode & 0o777)
                                   for path in sorted(PACKAGE.rglob("*"))
                                   if path.is_file() and "__pycache__" not in path.relative_to(PACKAGE).parts
                                   and "tests" not in path.relative_to(PACKAGE).parts}
    guide = PACKAGE.parent / 'docs' / 'troubleshooting.md'
    if guide.is_file():
        files[Path('docs/troubleshooting.md')] = (guide.read_bytes(), 0o644)
    return freeze_files(runtimes, [(name, data, mode) for name, (data, mode) in sorted(files.items())])


def freeze_files(runtimes: Path, files: list[tuple[Path, bytes, int]]) -> Path:
    """An immutable package of exactly `files` (relative path, bytes, mode) under `runtimes`, named by its content
    (_freeze_package; task_branches.worker_package freezes the accepted committed package the same way)."""
    digest = hashlib.sha256()
    for relative, data, mode in files:
        digest.update(json.dumps([str(relative), mode, len(data)]).encode())
        digest.update(data)
    target = runtimes / digest.hexdigest()[:16]
    if not target.is_dir():
        runtimes.mkdir(parents=True, exist_ok=True)
        partial = Path(tempfile.mkdtemp(dir=runtimes, prefix=".freezing-"))
        try:
            for relative, data, mode in files:
                path = partial / "harmony" / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(mode)
            (partial / RUNTIME_MARK).write_text(digest.hexdigest() + "\n", encoding="utf-8")
            try:
                os.rename(partial, target)
            except OSError:
                if not target.is_dir():  # otherwise another process froze the same content first
                    raise
        finally:
            shutil.rmtree(partial, ignore_errors=True)
    return target / "harmony"


def runtime_package(board) -> Path:
    """The package this process's workers run from.

    A package inside the project's own checkout changes under a running worker whenever a task branch is entered, so
    it is frozen once per process, and everything started from the frozen copy stays on it. Elsewhere (an installed
    package, or already frozen) the package is used as it is.
    """
    if (PACKAGE.parent / RUNTIME_MARK).exists() or not PACKAGE.is_relative_to(Path(board.board_root).resolve()):
        return PACKAGE
    runtimes = Path(board.workflow).resolve() / "runtime"
    if runtimes not in _RUNTIMES:
        _RUNTIMES[runtimes] = _freeze_package(runtimes)
    return _RUNTIMES[runtimes]


def worker_package(board, *, task_id: int | None = None) -> Path:
    """The package a dispatched worker runs. With task branches on a checkout of Harmony itself, the accepted
    committed package (task_branches.worker_package): the approved base with every accepted task's work, so a worker
    never runs an older activation's copy that lacks it, nor anything unaccepted. Otherwise runtime_package. A
    conflict or missing accepted work raises (store.StoreError), naming the next action."""
    config = load_config(Path(board.project_root))
    if config.get("enabled") and config.get("branches"):
        from harmony import task_branches  # noqa: PLC0415 - task_branches imports this module
        frozen = task_branches.worker_package(board, config["branches"], task_id=task_id)
        if frozen is not None:
            return frozen
    return runtime_package(board)


def worker_runtime_path(workflow_dir: Path, task_id: int, workflow_id: str) -> Path:
    """Where spawn_worker records the package a workflow's worker runs. A live worker with no such record was started
    by an earlier Harmony, whose supervisor would dispatch the next task from that older copy
    (task_branches.stale_workers, which the queue holds for)."""
    return Path(workflow_dir) / "executions" / f"{int(task_id)}.{workflow_id}.runtime"


def spawn_worker(board, task_id: int, workflow_id: str, *, runs_dir: Path) -> bool:
    """Product dispatch: one detached bounded worker for this claim. No lock is held here."""
    board, _ = task_projects.context(board, load_config(board.board_root), task_id)
    dispatched = begin_dispatch(board, task_id, workflow_id)
    if dispatched is None:
        return False
    token, lock = dispatched
    log = board.workflow / "executions" / f"{task_id}.{workflow_id}.log"
    try:
        try:
            package = worker_package(board, task_id=task_id)
            scope = ((Ledger(board.workflow, task_id).load().get("active") or {}).get("settings") or {}).get("scoped_execution")
            worker_env = dict(os.environ)
            if scope:
                worker_env.update(HARMONY_SCOPED_EXECUTION=json.dumps(scope),
                                  HARMONY_ORCHESTRATION_QUEUE=str(board.workflow / "execution-queue" / "queue.json"))
            worker_runtime_path(board.workflow, task_id, workflow_id).write_text(str(package) + "\n",
                                                                                 encoding="utf-8")
            with open(log, "a", encoding="utf-8") as handle:
                # The worker inherits the held lock (same open file), and keeps it for its whole life.
                subprocess.Popen([sys.executable, str(package / "task_execution_runner.py"),
                                  "--workflow-dir", str(board.workflow), "--project-root", str(board.project_root),
                                  "--board-root", str(board.board_root),
                                  "--runs-dir", str(runs_dir), "--task-id", str(task_id), "--workflow-id",
                                  workflow_id, "--token", token, "--lock-fd", str(lock.fileno())],
                                 stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 cwd=str(board.project_root), env=worker_env, start_new_session=True, pass_fds=(lock.fileno(),))
        except OSError as exc:
            dispatch_failed(board, task_id, workflow_id, f"the workflow worker could not start: {exc}")
        except store.StoreError as exc:  # no accepted runtime can be established: never an older one silently
            dispatch_failed(board, task_id, workflow_id, f"the workflow worker was not started: {exc.message}")
    finally:
        lock.close()  # the worker's inherited copy (if it started) keeps the lock held
    return True


def spawn_delivery(board, *, runs_dir: Path) -> None:
    """Product delivery for the Companion: one detached coordinator that delivers each due reviewed result
    (task_evidence.deliver) and then advances the queue, exactly as a worker's exit does. The Companion never
    activates in its own process, since the activation may restart it. No lock is held here."""
    package = runtime_package(board)
    log = board.workflow / "executions" / "delivery.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as handle:
        subprocess.Popen([sys.executable, str(package / "task_execution_runner.py"), "--deliver",
                          "--workflow-dir", str(board.workflow), "--project-root", str(board.project_root),
                          "--runs-dir", str(runs_dir)],
                         stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         cwd=str(board.project_root), start_new_session=True)


# --------------------------------------------------------------------------
# read-only view (polls and reloads only read)
# --------------------------------------------------------------------------


def _read_record(runs_dir: Path | None, run_id: str | None) -> dict | None:
    if runs_dir is None or not run_id or not recorder.RUN_ID_RE.match(run_id):
        return None
    try:
        value = json.loads((Path(runs_dir) / f"{run_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _age_s(stamp: str | None, now: str) -> float | None:
    try:
        parse = lambda s: _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))  # noqa: E731
        return (parse(now) - parse(stamp)).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return None


LABELS = {"awaiting_approval": "awaiting execution approval", "pending": "dispatch pending",
          "launching": "launching (not yet confirmed)", "running": "running (recorder confirmed)",
          "between_phases": "worker active between phases", "approved_waiting": "approved; waiting for admission",
          "awaiting_gate": "review passed; awaiting the release gate", "recovery_required": "recovery required",
          "uncertain": "launch uncertain", "completed": "completed", "launch_failed": "launch failed",
          "failed": "failed", "review_failed": "review failed (correction ceiling reached)",
          "stopped": "stopped before the next phase", "superseded": "replaced by a new Start",
          "cancelled": "cancelled", "start_interrupted": "Revised workflow start interrupted",
          "waiting_provider": "Waiting for provider"}
# How a workflow ends in history (_finish); every other active state stays in "active".
TERMINAL_OUTCOMES = ("completed", "failed", "review_failed", "launch_failed", "superseded", "cancelled")
# Active states in which no phase is meant to be in flight: an in-flight attempt there is a contradiction.
QUIESCENT_STATES = ("dispatch_pending", "awaiting_gate", "stopped")


def _interrupted_start_view(workflow_dir: Path, task_id: int, ledger: dict) -> dict:
    """A journaled reopened-cycle Start that claimed nothing (no live or uncertain run of the task). Reads only.

    Never the previous cycle's outcome: nothing of the new cycle ran. `recovery` is offered only for the exact
    state `_interrupted_reopen_kickoff` accepts (the card already records that Start, only its claim was lost);
    the Start it names still re-checks approval, definition, settings, graph, archive and worker before claiming.
    """
    journal = pending_reopen(ledger)
    view = {"state": "start_interrupted", "label": LABELS["start_interrupted"], "active": False,
            "workflow_id": None, "reason": REOPEN_INTERRUPTED, "recovery": None,
            "approval_request_id": journal.get("approval_request_id"),
            "next_action": "Press Start: it finishes this same interrupted start under the approval it recorded, "
                           "or asks for a new approval if the work changed."}
    try:
        ticket = json.loads((Path(workflow_dir) / "tickets" / f"{task_id}.json").read_text(encoding="utf-8"))
        board_state = store._normalise_board(ticket.get("board"), ticket)
        entry = _interrupted_reopen_kickoff(task_id, ticket, board_state, ledger)
    except (OSError, ValueError, TypeError, AttributeError):
        entry = None
    if entry is not None:
        view["recovery"] = {"action": "finish_start", "label": "Finish start", "workflow_id": entry["workflow_id"],
                            "request_id": journal.get("request_id"), "revision": board_state["revision"]}
        view["next_action"] = (f"Press Finish start: it claims workflow {entry['workflow_id']} once, under execution "
                               f"approval {journal.get('approval_request_id')}, only if that approval, the definition, "
                               "the settings, the new graph and the archived graph are unchanged and nothing of this "
                               "task runs; otherwise it refuses and changes nothing.")
    return view


def _activity_view(activity: list[dict], base: dict) -> dict:
    """Recorder proof overrides any ledger state: a live run is Running; an unestablished one is uncertain."""
    running = [a for a in activity if a["state"] == "running"]
    state = "running" if running else "uncertain"
    shown = (running or activity)[0]
    reason = base.get("reason")
    if not running:
        reason = f"recorder run {shown['run_id']} cannot be established as stopped ({shown['basis']})"
    return {**base, "state": state, "label": LABELS[state], "active": True, "run_id": shown["run_id"],
            "reason": reason, "recorder_activity": copy.deepcopy(activity)}


def _active_view(active: dict, now: str, activity: list[dict], *, waiting: bool = False) -> dict:
    attempts = active.get("attempts")
    attempt = (attempts or [None])[-1] if isinstance(attempts, list) else None
    attempt = attempt if isinstance(attempt, dict) else None  # a malformed attempt shows no node, never crashes
    state = active.get("state")
    reason = active.get("reason")
    if waiting:
        from harmony import task_queue
        state, reason = "waiting_provider", task_queue.provider_wait_message(active["waiting_provider"])
    elif state == "dispatch_pending":
        state = "pending"
    elif state in ("launching", "active"):
        if (_age_s(active.get("updated_at") or active.get("claimed_at"), now) or 0) > LAUNCH_GRACE_S:
            # No recorder proof of a live run and no ledger progress: whether anything runs is unknown.
            state = "uncertain"
        else:
            state = "launching"
    view = {"state": state, "label": LABELS.get(state, state), "active": True, "workflow_id": active.get("workflow_id"),
            "request_id": active.get("request_id"),
            "node": attempt.get("node") if attempt else None, "run_id": attempt.get("run_id") if attempt else None,
            "reason": reason, "settings": copy.deepcopy(active.get("settings")),
            "authorization": copy.deepcopy(active.get("authorization"))}
    if effective_budget(active) != (active.get("settings") or {}).get("budget"):
        view["original_budget"] = copy.deepcopy((active.get("settings") or {}).get("budget"))
        view["settings"]["budget"] = effective_budget(active)
        view["budget_grant"] = copy.deepcopy(active.get("budget_grant"))
    return _activity_view(activity, view) if activity else view


def execution_view(workflow_dir: Path, runs_dir: Path | None, task_id: int, now: str | None = None,
                   live=(), *, board=None, workflow_id=None, ledger=None) -> dict | None:
    """The card's execution state, with the task's recorded branch when it has one. Reads only; starts nothing."""
    view = _execution_state(workflow_dir, runs_dir, task_id, now, live, board=board,
                            workflow_id=workflow_id, ledger=ledger)
    if view is not None:
        with contextlib.suppress(ExecutionError):  # an unreadable ledger is already reported by the state itself
            branch = (ledger if ledger is not None else Ledger(workflow_dir, task_id).load()).get("branch")
            if isinstance(branch, dict):
                checkpoints = branch.get("checkpoints") or []
                view["branch"] = {"name": branch.get("name"), "base_ref": branch.get("base_ref"),
                                  "base_sha": branch.get("base_sha"), "state": branch.get("state"),
                                  "carried": copy.deepcopy(branch.get("carried") or []),
                                  "checkpoints": len(checkpoints),
                                  "last_checkpoint": copy.deepcopy(checkpoints[-1]) if checkpoints else None}
    return view


def _execution_state(workflow_dir: Path, runs_dir: Path | None, task_id: int, now: str | None = None,
                     live=(), *, board=None, workflow_id=None, ledger=None) -> dict | None:
    """The card's execution state from the ledger and the recorder's live proof. Reads only; starts nothing.

    `live` is run_observability's live-run list: a confirmed run of this task
    shows Running whatever the ledger says (recovery_required included), even
    with no ledger at all.
    """
    activity = task_activity(live, task_id)
    ledger_store = Ledger(workflow_dir, task_id)
    if ledger is None and not ledger_store.path.exists():
        return _activity_view(activity, {"workflow_id": None, "node": None, "reason": None}) if activity else None
    def unsupported(why: str) -> dict:
        # An unreadable, corrupt or contradictory ledger is never shown as idle, stopped or a past outcome. The
        # recorder's proof still rules: a confirmed live run of this task shows Running, an unestablished one
        # uncertain, with the ledger's problem kept beside it. The ledger is not rewritten.
        if activity:
            return {**_activity_view(activity, {"workflow_id": None, "node": None, "reason": why}),
                    "ledger_problem": why}
        return {"state": "recovery_required", "label": LABELS["recovery_required"], "active": True,
                "reason": why, "ledger_problem": why}

    try:
        ledger = ledger_store.load() if ledger is None else ledger
    except ExecutionError as exc:
        return unsupported(exc.message)
    now = now or _now()

    def unsupported_shape(what: str) -> dict:
        return unsupported(f"the execution ledger's {what} has an unsupported shape; it is not overwritten")

    # Every stored part is checked against the shared schema before any label is chosen, whichever branch
    # would show it: the active workflow, its state and each of its attempts (none in flight in a quiescent
    # state), every history row (not only the last) and the pending intent. Nothing malformed or contradictory
    # is dropped to reach a reassuring label.
    active, history, intent = ledger.get("active"), ledger.get("history"), ledger.get("pending_intent")
    if active is not None:  # {} [] False 0 "" are unsupported too, never "no workflow"
        if not (isinstance(active, dict) and _text(active.get("workflow_id"))
                and active.get("state") in ACTIVE_STATES):
            return unsupported_shape("active workflow")
        if attempts_problem(active.get("attempts"), task_id):
            return unsupported_shape("active workflow's phase attempts")
        contradiction = workflow_attempts_problem(active["state"], active["attempts"])
        if contradiction:
            return unsupported(contradiction + "; the ledger is not overwritten")
    # The same history check (with the active workflow's identity) that cancellation's first commit and its
    # retry apply.
    problem = history_problem(history, task_id, active)
    if problem:
        return unsupported(problem)
    if intent is not None and not (isinstance(intent, dict) and _text(intent.get("approval_request_id"))):
        return unsupported_shape("pending approval intent")
    if workflow_id is not None:
        active = active if active and active['workflow_id'] == workflow_id else None
        last = next((row for row in reversed(history) if row['workflow_id'] == workflow_id), None)
    else:
        last = history[-1] if history else None
    scope_candidate = False
    if not active and last and last['workflow_id'] == ledger.get('continuation_workflow') and last['outcome'] == 'superseded':
        from . import task_validation_amendment
        scope_candidate = task_validation_amendment.saved_scope_candidate(ledger)
    if intent and intent.get('validation_amendment') and (active or scope_candidate):
        selected = active or last
        if not activity and selected.get('state') in (None, 'stopped'):
            return _intent_view(workflow_dir, task_id, intent, workflow=selected, board=board)
    if active is not None:
        known = ledger["requests"].get(active.get("request_id")) or {}
        state = active['state']
        interrupted = state == 'dispatch_pending' and not active['attempts'] and type(known.get('expected_revision')) is int
        probe_owner = board is not None or workflow_id is not None or interrupted or bool(active.get('waiting_provider'))
        worker = _worker_ownership(workflow_dir, task_id, active, activity, probe=probe_owner)
        if state == 'dispatch_pending' and worker == 'free' and board is not None:
            from . import task_queue
            try:
                queue = task_queue.QueueStore(workflow_dir).load()
                problem = dispatch_problem(board, task_id, active, ledger, queue)
            except store.StoreError as exc:
                problem = exc.message
            if problem:
                return {**_active_view(active, now, activity), 'record_state': state, 'worker': worker,
                        'state': 'dispatch_held', 'label': 'Approved launch held', 'reason': problem,
                        'next_action': 'Resolve the recorded dispatch hold, then continue the same workflow.'}
        if interrupted and worker == 'free':
            return {**_active_view(active, now, activity), 'record_state': state, 'worker': worker,
                    'continue_action': 'dispatch', "state": "start_interrupted", "label": "Start interrupted before dispatch",
                    "recovery": {"action": "retry_start", "label": "Finish start", "workflow_id": active["workflow_id"],
                                 "request_id": active["request_id"], "revision": known["expected_revision"]},
                    "next_action": "Finish this exact recorded Start; consent and the claim are retained, and no provider has started."}
        waiting = state == 'active' and active.get('waiting_provider') in ('claude', 'codex') and worker == 'held' and not activity
        view = {**_active_view(active, now, activity, waiting=waiting), 'record_state': state, 'worker': worker}
        attempt = active['attempts'][-1] if active['attempts'] else {}
        if state == 'active' and attempt.get('state') == 'invoking':
            if any(run['state'] == 'running' and run['run_id'] == attempt['run_id']
                   and run.get('role') == attempt.get('role') for run in activity):
                view.update(phase_role=attempt.get('role'), node=attempt['node'], run_id=attempt['run_id'])
        if state == 'active' and not activity and not waiting and worker == 'held':
            view.update(state='between_phases', label=LABELS['between_phases'],
                        next_action='The worker owns this workflow. Wait for its next recorded phase.')
        if state in ('launching', 'active') and worker in ('free', 'unknown') and view['state'] == 'uncertain':
            view['reason'] = view['reason'] or 'The launch was recorded, but a worker cannot be confirmed.'
            view['next_action'] = 'Inspect the retained run evidence before retrying this workflow.'
        if state == 'dispatch_pending' and worker == 'free':
            view.update(continue_action='dispatch', reason=view['reason'] or 'The approved workflow has not been dispatched.',
                        next_action='Use Continue or Run next to dispatch this same approved workflow.')
        if state == 'stopped' and worker == 'free':
            action = 'resume'
            if board is not None:
                from . import task_outcome, task_validation_amendment
                board = board.for_task(task_id)
                ticket = board.read_ticket(task_id)
                draft = task_validation_amendment.budget_proposal(ticket)
                if draft and held_decision(board, task_id, active):
                    return {**view, 'continue_action': 'scope_budget', 'proposal_id': draft['id'],
                            'next_action': 'Review the proposed scope and additional provider time.'}
                recovery = task_outcome.environment_recovery(board, task_id, ticket, ledger)
                if recovery:
                    view['environment_recovery'] = recovery
                    action = 'investigate'
            view.update(continue_action=action, next_action='Choose Continue to recheck the blocker and resume this workflow.')
        if state == 'awaiting_gate' and board is not None:
            from . import task_evidence
            scoped = board.for_task(task_id)
            view['pending_live_checks'] = task_evidence.live_due(active)['checks']
            view['delivery'], view['delivery_reason'] = task_evidence.delivery_phase(scoped, task_id, active,
                                                                                     scoped.read_ticket(task_id))
        return view
    if activity:
        return _activity_view(activity, {"workflow_id": last.get("workflow_id") if last else None, "node": None,
                                         "reason": None})
    if workflow_id is None and pending_reopen(ledger) is not None:
        return _interrupted_start_view(workflow_dir, task_id, ledger)
    if workflow_id is None and intent is not None:
        return _intent_view(workflow_dir, task_id, intent, workflow=last if intent.get('continuation') else None, board=board)
    if last is not None:
        view = {"state": last["outcome"], "label": LABELS.get(last["outcome"], last["outcome"]), "active": False,
                "workflow_id": last["workflow_id"], "reason": last.get("reason"),
                "settings": copy.deepcopy(last.get("settings")), 'record_state': last['outcome']}
        if workflow_id is not None or (scope_candidate and board is not None):
            view['worker'] = _worker_ownership(workflow_dir, task_id, last, activity)
        if scope_candidate and view.get('worker') == 'free':
            view.update(continue_action='saved_scope', label='Saved scope needs execution approval',
                        next_action='Choose Continue to review approval for the saved scope.')
        if effective_budget(last) != (last.get("settings") or {}).get("budget"):
            view["original_budget"] = copy.deepcopy((last.get("settings") or {}).get("budget"))
            view["settings"]["budget"] = effective_budget(last)
            view["budget_grant"] = copy.deepcopy(last.get("budget_grant"))
        return view
    return None


def _worker_ownership(workflow_dir, task_id, row, activity, *, probe=True):
    if activity:
        return 'held' if any(run['state'] == 'running' for run in activity) else 'unknown'
    owner = row.get('owner')
    if owner is not None and not isinstance(owner, dict):
        return 'unknown'
    owner = owner or {}
    if owner.get('host') not in (None, socket.gethostname()):
        return 'unknown'
    if not probe:
        return 'unobserved'
    return 'free' if _worker_gone(workflow_dir, task_id) else 'held'


def _intent_view(workflow_dir, task_id, intent, *, workflow, board):
    """A decision and a dispatch are distinct durable steps, even after a restart."""
    request_id = intent['approval_request_id']
    workflow_id = (workflow or {}).get('workflow_id')
    view = {'active': False, 'approval_request_id': request_id, 'workflow_id': workflow_id,
            'record_state': (workflow or {}).get('state') or (workflow or {}).get('outcome')}
    if workflow and board is not None:
        view['worker'] = _worker_ownership(workflow_dir, task_id, workflow, ())
    try:
        ticket = (board.read_ticket(task_id) if board is not None else
                  json.loads((Path(workflow_dir) / 'tickets' / f'{task_id}.json').read_text()))
        approved = store._approved_request(ticket, request_id)
    except (OSError, ValueError, store.StoreError):
        return {**view, 'state': 'recovery_required', 'label': 'Approval record unreadable',
                'reason': 'Inspect the approval record before retrying this workflow.'}
    if approved:
        state = 'recovering' if intent.get('activation') else 'approved_waiting'
        reason = intent.get('admission_problem') or 'The execution approval was recorded. The workflow has not resumed.'
        view.update(state=state, label=LABELS.get(state, 'Recovering approved transition'), reason=reason,
                    next_action='Use Continue to retry admission under the recorded approval.')
        if intent.get('validation_amendment'):
            if view.get('worker') == 'free':
                view['continue_action'] = 'activate_approved'
        return view
    return {**view, 'state': 'awaiting_approval', 'label': LABELS['awaiting_approval'],
            'reason': (workflow or {}).get('reason'), 'next_action': 'Review the pending execution decision in Inspect.'}


def managed_placement(board, task_id):
    scoped = board.for_task(task_id)
    return project_settings.preference(board, scoped.project_root)['mode'] == 'managed'


def project_execution_card(board, card, execution):
    """Show managed placement from execution evidence without editing the ticket."""
    if (not execution or card['status'] in ('DONE', 'CANCELLED')
            or (card.get('cancellation') or {}).get('pending') or card.get('blocker_reason')):
        return card
    if not (execution.get('record_state') or execution.get('approval_request_id') or execution.get('ledger_problem')):
        return card  # a linked direct run is not a managed workflow
    if not managed_placement(board, card['id']):
        return card
    state = execution['state']
    stage, gate, action, source = 'In Progress', None, execution.get('next_action'), 'execution'
    if state == 'awaiting_gate':
        review = card.get('final_review') or {}
        delivery = execution.get('delivery')
        if delivery == 'pending':
            gate = ('Validation pending: code review passed; live checks run on the activated result'
                    if execution.get('pending_live_checks') else 'Local delivery: activating and verifying the reviewed result')
            action = 'Wait for the approved local delivery and served-version checks.'
        elif delivery in ('exhausted', 'uncollectable'):
            reason = execution.get('delivery_reason') or execution['label']
            gate = ('Automatic local delivery stopped: ' if delivery == 'exhausted' else '') + reason
            stage = 'Blocked'
            action = 'Inspect the recorded delivery or validation requirement.'
        elif review.get('state') != 'automatic_pending' or review.get('problems'):
            stage, gate = 'Blocked', review.get('gate') or execution.get('reason') or execution['label']
            if review.get('state') == 'pending':
                source = 'approval_request'
        action = action or review.get('next_action') or 'Inspect the release gate and the recorded review.'
    elif state in ('stopped', 'recovery_required', 'uncertain', 'review_failed', 'launch_failed', 'failed',
                   'approved_waiting', 'recovering', 'dispatch_held') or execution.get('continue_action') == 'saved_scope':
        if state in ('failed', 'launch_failed') and card['board']['stage'] == 'Next':
            return card  # retain the explicit return of a failed task for a new Start
        if state == 'approved_waiting' and not execution.get('workflow_id'):
            stage = 'Next'
        else:
            stage = 'Blocked'
        gate = execution.get('reason') or execution['label']
        action = action or 'Inspect the recorded blocker before continuing.'
    elif state == 'start_interrupted':
        stage = 'In Progress' if execution.get('recovery') else 'Next'
        gate = execution.get('reason')
    elif state == 'awaiting_approval':
        stage = 'Blocked' if execution.get('workflow_id') else 'Next'
        gate = execution['label']
    elif state in ('cancelled', 'superseded') or (state == 'completed' and card['board']['stage'] == 'Next'):
        return card  # past cycles cannot change a reopened task
    elif state == 'completed':
        action = 'Wait for the recorded release result to be applied to the task.'
    elif state == 'running':
        if execution.get('phase_role') == 'reviewer':
            action = 'Independent review is running. Wait for its recorded verdict.'
        else:
            action = 'Wait for the running phase to record its result.'
    else:
        action = action or 'Wait for the workflow to record the next phase.'

    def field(value):
        return {'value': value or store.UNKNOWN, 'source': source if value else 'unknown'}

    metadata = {**card['meta'], 'gate': field(gate), 'next_action': field(action),
                'blocker': {'shown': stage == 'Blocked' and bool(gate), **field(gate)}}
    status = {'reviewer': 'REVIEW', 'writer': 'IMPLEMENTING', 'correction': 'IMPLEMENTING'}.get(execution.get('phase_role'), card['status'])
    return {**card, 'status': status, 'canonical_status': card['status'],
            'board': {**card['board'], 'stage': stage, 'gate': gate, 'next_action': action},
            'meta': metadata}


# --------------------------------------------------------------------------
# the bounded selected-task workflow (run by the detached worker)
# --------------------------------------------------------------------------


def build_invocation(role: str, settings: dict) -> list[str]:
    """The fixed provider argv for one role; the prompt goes on stdin. No configurable command strings."""
    s = settings["roles"][role]
    provider, model, effort = s["provider"], s["model"], s["effort"]
    if provider not in ROLE_PROVIDERS[role] or effort not in EFFORTS.get(provider, ()):
        raise ExecutionError(f"{role}: unsupported provider/effort {provider}/{effort}")
    if provider == "codex":
        if role in recorder.GUARDED_ROLES:
            from harmony.managed_invocations import codex_writer
            if not settings.get('write_root'):
                raise ExecutionError('Codex implementation needs its assigned repository root')
            return codex_writer(model, effort, Path(settings['write_root']))
        permissions = permission_args(role, settings) or ["--sandbox", "read-only"]
        return ["codex", "exec", "--json", *permissions, "-m", model,
                "-c", f"model_reasoning_effort={effort}", "-"]
    argv = ["claude", "-p", "--model", model, "--effort", effort, "--output-format", "stream-json", "--verbose"]
    if role in recorder.GUARDED_ROLES:
        return argv + ["--settings", str(recorder.RELEASE_SETTINGS), "--permission-mode", "acceptEdits",
                       *permission_args(role, settings)]
    if settings.get('provider_selection') == ['claude']:
        validation = active_validation(settings)
        return argv + ['--permission-mode', 'default', '--tools', 'Read,Grep,Glob,Bash', '--allowedTools',
                       'Read', 'Grep', 'Glob', 'Bash(git diff)', 'Bash(git status --short)',
                       *([f'Bash({worker_readiness_command()})'] if settings.get('worker_readiness') == 1 else []),
                       *[f'Bash({validation_command(s)})' for s in (validation or {}).get('test_suites', [])]]
    return argv + ["--permission-mode", "plan"]


def invocation_environment(settings: dict) -> dict:
    """The only environment a phase adds: the validation profile's jsdom path, when one is set."""
    jsdom = (active_validation(settings) or {}).get("jsdom_path")
    return {"HARMONY_JSDOM_PATH": jsdom} if jsdom else {}


def worker_readiness_command() -> str:
    return "python3 -B " + shlex.quote(str(PACKAGE / "worker_readiness.py"))


def _worker_probe(board, role, settings, spec):
    from harmony import worker_readiness
    return worker_readiness.before_model(board, role, settings, spec)


WORKER_PROBE = _worker_probe


def command_log(workflow_dir: Path, task_id: int, run_id: str) -> Path:
    """Where one phase's shell commands copy their output while they run (command_tee.py; read by `nlh follow`)."""
    return Path(workflow_dir) / "executions" / str(task_id) / f"{run_id}.commands.log"


# What a writing phase's tool output should carry (command_tee bounds a large test run's output the same way)
OUTPUT_GUIDANCE = ("Keep tool output to what bears on the change: read the relevant sections of large files (grep -n, "
                   "then a line range), not whole files. A large test run's output reaches you as its results and "
                   "failing-test details with the full log named; open that log only when the details are not "
                   "enough.\n")


def build_prompt(role: str, ticket: dict, previous_review: dict | None, settings: dict | None = None,
                 legacy: bool = False, evidence_note: str = "", handoff: dict | None = None,
                 phase_context: str = "", before: bool = False) -> str:
    """`legacy`: a pre-readiness claim keeps the prompt it was approved with (scope summary only).

    `phase_context` (phase_context.build) is the task's existing checkpoint, evidence and review context for this
    role, placed before the role's instruction. By default, validation commands the evidence note already lists are
    said once: the validation block refers to that list instead of repeating it (the permissions and every command
    stay exactly as listed, once). `before=True` builds the prompt exactly as the worker built it before #112
    (commit 1c25e59): the validation commands repeated, no phase context and the reviewer's verdict contract without
    the per-finding `closure` field. It is the pre-change baseline of #112's before/after report (phase_context.report)
    and nothing else uses it.

    `handoff` (context_budget.stage_handoff) makes the prompt token-budgeted: the required context stays whole,
    the review's prose is the handoff's clipped summary (every typed finding stays whole) and the stage's selected
    optional context is appended. Without it the prompt is the unbudgeted baseline."""
    commands = [validation_command(s) for s in
                ((ticket.get("execution_continuation") or {}).get("validation")
                 or (settings or {}).get("validation") or {}).get("test_suites", [])]
    if (not before or handoff is not None) and not legacy and commands and all(c in evidence_note for c in commands):
        # The evidence note lists every command already: the validation block says so instead of repeating them.
        settings = {**settings, "validation": {**settings["validation"], "said_once": True}} \
            if (settings or {}).get("validation") else settings
        if ticket.get("execution_continuation"):
            ticket = {**ticket, "execution_continuation": {**ticket["execution_continuation"], "said_once": True}}
    if handoff is not None:
        if role in ("reviewer", "correction"):
            evidence_note = context_budget.compact_commands(evidence_note, commands)
        evidence_note += handoff["note"]
        if role == "correction" and previous_review and handoff.get("review_summary") is not None:
            previous_review = {**previous_review, "summary": handoff["review_summary"]}
    criteria = "\n".join(f"- {c}" for c in ticket.get("acceptance_criteria") or [])
    scope = store._dict(ticket.get("scope"))
    head = f"Task #{ticket['id']}: {ticket.get('title')}\n\nScope:\n{scope.get('summary')}\n"
    for key, label in (("in_scope", "In scope"), ("out_of_scope", "Out of scope")):
        if scope.get(key) and not legacy:
            head += f"{label}:\n" + "\n".join(f"- {item}" for item in scope[key]) + "\n"
    head += f"\nAcceptance criteria:\n{criteria}\n\n"
    rules = ("Work only in this checkout. Do not commit, push, merge, publish or change global settings: those are "
             "separate human gates.")
    head += ("Complete the approved implementation, validation and independent review under the same authority; "
             "routine recovery and handoffs need no new approval. Passing these obligations completes the task "
             "automatically unless its completion policy explicitly requires human acceptance.\n")
    head += ("Completion policy: final human acceptance explicitly required.\n" if store.human_acceptance_required(ticket)
             else "Completion policy: automatic after required validation and independent review.\n")
    continuation = ticket.get("execution_continuation")
    validation = (settings or {}).get("validation")
    if role in ("writer", "correction"):
        head += ('\nIf a real scope/access decision prevents completion, report one structured line: '
                 'HARMONY_BLOCKER {"class":"scope_permission_decision","reason":"...",'
                 '"decision_needed":"...","evidence":["existing evidence path"]}. '
                 'This stops for that decision; it is never proof of a test pass.\n')
    if continuation:
        head += ("\nApproved remaining scope:\n" + continuation["scope"] + "\nEvidence to inspect:\n"
                 + "\n".join(continuation["evidence"]) + "\nValidation commands (invocation-scoped permissions):\n"
                 + ("the checks listed below" if continuation.get("said_once") else
                    "\n".join(validation_command(s) for s in continuation["validation"]["test_suites"]))
                 + "\nUse python3; do not assume a .venv exists. jsdom is configured in HARMONY_JSDOM_PATH. "
                 "Preserve unrelated uncommitted changes. The parent coordinates any live restart and screenshots; "
                 "do not interrupt processes or change the board/graph yourself.\n")
    elif validation:
        # Budgeted, a reviewer's evidence note already says which checks ran, how and when to run one: said once.
        # A correction's compacted list ends with a legend that says where they run: its heading says the list follows.
        said = validation.get("said_once")
        head += ("" if said and role == "reviewer" else
                 "Validation commands (invocation-scoped permissions; only as needed): the checks listed below.\n"
                 if said and role == "correction" else
                 "Validation commands (invocation-scoped permissions; run from the project root, only as needed):\n"
                 + ("the checks listed below" if said else
                    "\n".join(validation_command(s) for s in validation["test_suites"])) + "\n")
        head += ("Use python3; do not assume a .venv exists."
                 + (" jsdom is configured in HARMONY_JSDOM_PATH." if validation.get("jsdom_path") else "")
                 + " Preserve unrelated uncommitted changes.\n")
    if evidence_enabled({"settings": settings}) and role in ("writer", "correction"):
        said = (validation or {}).get("said_once") or (continuation or {}).get("said_once")
        head += ("\nThe coordinator owns the canonical validation pass after your edits. "
                 + ("The listed checks are permissions, not a checklist to execute. " if said else
                    "The commands above are permissions, not a checklist to execute. ")
                 + "Do not run the full profile or a full suite merely to confirm completion. "
                 "During implementation, run only a focused reproducer needed to diagnose or verify "
                 "the specific change; identify that command and reason in your handoff. "
                 "Leave the canonical suite pass to the coordinator so it runs once and supplies "
                 "the recorded evidence to the independent reviewer.\n")
        if not (legacy or before):
            head += OUTPUT_GUIDANCE
    head += evidence_note
    for suite in ((settings or {}).get('validation') or {}).get('test_suites', []):
        if command := focused_validation_command(suite):
            head += (f'\nFocused pytest runner (from project root, same interpreter as canonical checks): '
                     f'{command} tests/test_file.py[::test_name]. Only tests/ paths are accepted. '
                     'Run only selectors relevant to the change; the coordinator owns the full pass.\n')
    if role == "writer":
        return head + phase_context + "Implement the task.\n" + rules
    if role == "correction":
        review = previous_review or {}
        claims = [c for c in review.get("claims") or [] if isinstance(c, dict)]
        findings = routed_findings(review.get("findings") or [], claims)
        refuted = {c.get("finding"): c for c in claims if c.get("verdict") == "refuted"}
        settled = [(f, refuted.get(i)) for i, f in enumerate(findings)]
        # Budgeted, a finding's structured check id is given inline: the prose that may have named it can be clipped.
        # A claim current executable evidence contradicts is listed with that evidence, apart from what to correct.
        typed = "".join(f"\n{label}:\n" + "\n".join(f"- {f['criterion']}: {f['summary']}"
                                                     + (f" (live check: {f['check']})"
                                                        if handoff is not None and f.get("check") else "")
                                                     + (f" [{f['refuted']}]" if f.get("refuted") else "")
                                                     for f in group)
                        for label, group in (
                            ("Code findings to correct", [f for f, c in settled if f["kind"] == "code" and not c]),
                            ("Reviewer claims Harmony's current passing evidence contradicts (check that evidence "
                             "before changing anything for them)",
                             [{**f, "refuted": c["why"] + (" (" + ", ".join(c.get("logs") or []) + ")"
                                                           if c.get("logs") else "")}
                              for f, c in settled if f["kind"] == "code" and c]),
                            ("Missing evidence Harmony collects itself (not a code defect; do not try to produce it)",
                             [f for f in findings if f["kind"] == "missing_evidence"]),
                            ("Decisions a human was asked to make (follow the scope and permissions as they now "
                             "stand; do not work around them)",
                             [f for f in findings if f["kind"] == "decision"])) if group)
        return (head + "An independent review found problems:\n" + str(review.get("summary")) + typed
                + phase_context + "\nCorrect them.\n" + rules)
    return (head + phase_context
            + "You are an independent reviewer; you did not write these changes. Review the uncommitted working "
            "tree changes against the scope and every acceptance criterion. Change nothing. End your answer with "
            f"exactly one line:\n{VERDICT_MARK} {{\"verdict\": \"pass\" or \"fail\", \"summary\": \"findings\", "
            "\"findings\": [{\"kind\": \"code\", \"missing_evidence\" or \"decision\", \"criterion\": \"AC<n>\", "
            "\"summary\": \"...\", \"check\": \"<live check id, missing_evidence only>\""
            + ("" if before else ", \"closure\": \"<what closes this finding, optional>\"") + "}]}\n"
            "List every finding. Use \"code\" for anything the change itself gets wrong or lacks. Use "
            "\"missing_evidence\" only when, as far as you can judge, the change is correct and only a result that "
            "Harmony's own checks produce later (a live check on the activated runtime) is missing. Use \"decision\" "
            "only when a criterion cannot be met within the approved scope or permissions and only a human can "
            "decide it; no correction runs until they have. A pass lists no code or decision findings."
            + ("" if legacy or before else
               '\nOptionally add "advisories": [{"summary":"..."}] to the verdict object for nonblocking '
               'style, naming, speculative optimization or unrelated cleanup advice (at most20,1000 characters each). '
               'Never put required correctness, security, acceptance or project-policy defects there. '
               'Advice never drives corrections or decisions; a fail remains a fail. Keep summary focused on the '
               'verdict and blocking findings, not optional advice. Zero findings is valid. '
               'Before reporting a suspected defect, verify the relevant caller, guard, tests and base revision; '
               'explain the reachable failure and affected requirement. Distinguish a new regression from an '
               'unrelated pre-existing issue; pre-existing issues preventing acceptance still matter. '
               'Do not require irrelevant cleanup. Use existing validation evidence; remain read-only.'))


def final_text(stream_path: Path) -> str | None:
    """The run's own final answer from its captured stream (Claude result or the last Codex agent message)."""
    text = None
    try:
        lines = stream_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result" and isinstance(event.get("result"), str):
            text = event["result"]
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message" \
                and isinstance(item.get("text"), str):
            text = item["text"]
    return text


def parse_verdict(text: str | None) -> dict | None:
    """The reviewer's own verdict line, strictly; anything else is no verdict.

    Structured findings are kept only when wholly well-formed; otherwise the verdict stands unclassified. A pass
    that lists findings contradicts itself, so it is no verdict and never counts as a pass.
    """
    if not text:
        return None
    marked = [line.strip() for line in text.splitlines() if line.strip().startswith(VERDICT_MARK)]
    if not marked:
        return None
    try:
        value = json.loads(marked[-1][len(VERDICT_MARK):])
    except ValueError:
        return None
    if not (isinstance(value, dict) and value.get("verdict") in ("pass", "fail")
            and isinstance(value.get("summary"), str) and len(value["summary"]) <= 4000):
        return None
    out = {"verdict": value["verdict"], "summary": value["summary"]}
    if "advisories" in value:
        advisories = typed_advisories(value["advisories"])
        if advisories is None:
            if value["verdict"] == "pass":
                return None
            out["classification"] = "unclassified"
        else:
            out["advisories"] = advisories
    if "findings" not in value:
        return out  # a legacy verdict: its prose alone never routes anything but the verdict
    findings = typed_findings(value["findings"])
    if findings is None or (value["verdict"] == "pass" and any(f["kind"] in ("code", "decision") for f in findings)):
        if value["verdict"] == "pass":
            return None  # a pass whose findings cannot be read, or that lists code defects or decisions, is no pass
        out["classification"] = "unclassified"  # a fail stays a fail: eligible for correction, never a pass
        return out
    out["findings"] = findings
    return out


# "decision" (added with #97): a criterion only a human can settle within the approved scope or permissions.
FINDING_KINDS = ("code", "missing_evidence", "decision")
# Optional per-finding records a reviewer may state: what closes the finding, or how it was resolved.
CLOSURE_KEYS = ("closure", "resolution")
MAX_FINDINGS = 20


def typed_advisories(value: object) -> list[dict] | None:
    """Optional advice is separate from findings and never participates in routing."""
    if not isinstance(value, list) or len(value) > MAX_FINDINGS:
        return None
    out = []
    for item in value:
        if not isinstance(item, dict) or set(item) - {"summary"}:
            return None
        summary = item.get("summary")
        if not isinstance(summary, str) or not 0 < len(summary.strip()) <= 1000:
            return None
        out.append({"summary": summary.strip()})
    return out


def typed_findings(value: object) -> list[dict] | None:
    """A reviewer's structured findings, strictly: each {"kind", "criterion", "summary"} (and for missing evidence
    an optional "check" id); anything malformed is None, never a guess. A recorded closure condition ("closure") or
    resolution ("resolution", CLOSURE_KEYS) is kept with its finding when it is a non-empty string, so the record
    reaches a correction as recorded (phase_context.closure_condition) and is never reconstructed."""
    if not isinstance(value, list) or len(value) > MAX_FINDINGS:
        return None
    out = []
    for item in value:
        if not (isinstance(item, dict) and item.get("kind") in FINDING_KINDS
                and isinstance(item.get("criterion"), str) and 0 < len(item["criterion"].strip()) <= 200
                and isinstance(item.get("summary"), str) and 0 < len(item["summary"].strip()) <= 1000):
            return None
        check = item.get("check")
        if check is not None and not (isinstance(check, str) and 0 < len(check) <= 300 and item["kind"] != "code"):
            return None
        recorded = {}
        for key in CLOSURE_KEYS:
            if item.get(key) is None:
                continue
            if not (isinstance(item[key], str) and 0 < len(item[key].strip()) <= 1000):
                return None
            recorded[key] = item[key].strip()
        out.append({"kind": item["kind"], "criterion": item["criterion"].strip(), "summary": item["summary"].strip(),
                    **({"check": check} if check else {}), **recorded})
    return out


def routed_findings(findings: list[dict], claims: list | None) -> list[dict]:
    """The review's findings as executable evidence settled them (task_evidence.verify_claims): a finding that only
    lacks evidence Harmony collects itself is missing evidence, whatever kind the reviewer gave it. The reviewer's
    own words stay in its evidence; nothing else is changed here (a refuted claim is still a code finding)."""
    settled = {c.get("finding"): c for c in claims or () if isinstance(c, dict) and c.get("verdict") == "evidence"}
    return [{**f, "kind": "missing_evidence", "collected_by": settled[i]["collected_by"]} if i in settled else f
            for i, f in enumerate(findings)]


def refuted_review(review: dict | None) -> list[tuple[dict, dict]] | None:
    """[(finding, claim)] when every code finding of a failed review is a claim current executable evidence on the
    reviewed checkout contradicts (task_evidence.verify_claims), else None: a correction for them would spend an
    approved round on a false claim, so a human decides between the review and the evidence instead."""
    review = review or {}
    claims = {c.get("finding"): c for c in review.get("claims") or [] if isinstance(c, dict)}
    findings = routed_findings(review.get("findings") or [], list(claims.values()))
    code = [(f, claims.get(i)) for i, f in enumerate(findings) if f["kind"] == "code"]
    if review.get("verdict") != "fail" or not code or any((c or {}).get("verdict") != "refuted" for _, c in code):
        return None
    return code


def review_routing(verdict: dict, *, validation: bool, claims: list | None = None) -> tuple[str, list[dict]]:
    """(what the graph records for this review, the missing evidence still pending).

    The graph's review outcome is the code review. A review whose every finding is typed missing evidence (and
    there is at least one) passed the code review with validation pending, when Harmony collects the claim's
    evidence (`validation`, evidence_enabled): the coordinator collects it (task_evidence.live_due) and the final review
    waits for it. `claims` (verify_claims) count a finding that only lacks evidence Harmony collects as missing
    evidence (routed_findings). Anything with a code finding, unclassified or legacy prose stays as the reviewer
    said it.
    """
    if verdict.get("classification") == "unclassified":
        return verdict["verdict"], []
    findings = routed_findings(verdict.get("findings") or [], claims)
    if verdict["verdict"] == "pass" and not findings:
        return "pass", []
    if findings and all(f["kind"] == "missing_evidence" for f in findings) and \
            (validation or verdict["verdict"] == "pass"):
        return "pass", findings  # a pass naming missing evidence still holds the final review for it
    return verdict["verdict"], []


def recorder_invoke(spec: dict) -> int:
    """Product invoker: exactly one recorder `run` of the fixed argv, in the selected project."""
    argv = [sys.executable, str(Path(recorder.__file__).resolve()), "run", "--task-id", spec["task_id"],
            "--role", spec["role"], "--run-id", spec["run_id"], "--records-dir", str(spec["runs_dir"]),
            "--", *spec["argv"]]
    fds = (spec["lock_fd"],) if spec.get("lock_fd") is not None else ()
    with open(spec["log"], "a", encoding="utf-8") as log:
        # The recorder inherits the worker lock, so the lock stays held while it (and so its provider) runs.
        return subprocess.run(argv, input=spec["prompt"], stdout=log, stderr=subprocess.STDOUT, text=True,
                              cwd=str(spec["project_root"]), pass_fds=fds,
                              env={**os.environ, **spec.get("environment", {}),
                                   "PYTHONPATH": str(spec["project_root"]) + os.pathsep
                                                 + os.environ.get("PYTHONPATH", "")}).returncode


def _stamp() -> str:
    # Millisecond precision, truncated like the recorder's own stamps, so "not before" compares exactly.
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


def _when(value: object) -> _dt.datetime | None:
    try:
        moment = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def check_record(record: dict | None, attempt: dict, runs_dir: Path, code: int | None = None) -> tuple[str, str]:
    """What the recorder's own record proves about exactly this attempt: (kind, why).

    success / failed: this attempt's final record (schema, run, task, role,
    provider, requested model, argv, its reserved stream, a start not before the
    invocation and, when known, the recorder's exit code all match). launch_failed:
    the recorder could not start the provider. refused: the recorder exited
    without reserving anything, so nothing was launched. incomplete: no final
    record yet. invalid: another run's, an older, a forged or an inconsistent
    record. Only success, failed, launch_failed and refused change the graph.
    """
    run_id = attempt["run_id"]
    record_path, stream_path = Path(runs_dir) / f"{run_id}.json", Path(runs_dir) / f"{run_id}.stream.jsonl"
    # Only a genuine int (never a bool, float, text or container) is an exit code; anything else proves nothing,
    # neither a refusal nor a match with a record.
    if code is not None and type(code) is not int:
        return "invalid", f"{run_id}: the recorded exit code {code!r} is malformed"
    if record is None:
        if code not in (None, 0) and not record_path.exists() and not stream_path.exists():
            return "refused", f"{run_id}: the recorder exited {code} without reserving the run; nothing was launched"
        return "incomplete", f"{run_id}: no readable record" + (f" (recorder exited {code})" if code is not None else "")
    if record.get("schema") != recorder.SCHEMA or record.get("run_id") != run_id:
        return "invalid", f"{run_id}: the record is not this attempt's (schema or run differ)"
    status = record.get("status")
    if status in ("reserved", "running", "interrupted"):  # a reservation names no task or role yet
        return "incomplete", f"{run_id}: the record is {status}, not final"
    if str(record.get("task_id")) != attempt["task_id"] or record.get("role") != attempt["role"]:
        return "invalid", f"{run_id}: the record is not this attempt's (task or role differ)"
    if record.get("provider") != attempt["provider"]:
        return "invalid", f"{run_id}: the record's provider {record.get('provider')!r} is not {attempt['provider']!r}"
    started, invoked = _when(record.get("started_at")), _when(attempt.get("invoked_at"))
    if started is None or invoked is None or started < invoked:
        return "invalid", f"{run_id}: the record does not start after this attempt was invoked"
    if status == "launch_failed":
        if code not in (None, 127):
            return "invalid", f"{run_id}: the recorder exited {code}, not as a launch failure"
        return "launch_failed", f"{run_id}: launch failed: {record.get('error')}"
    if status is not None:
        return "invalid", f"{run_id}: unsupported record status {status!r}"
    model = store._dict(store._dict(record.get("model")).get("requested")).get("value")
    if model != attempt["model"]:
        return "invalid", f"{run_id}: the record's requested model {model!r} is not {attempt['model']!r}"
    if record.get("argv") != attempt["argv"]:
        return "invalid", f"{run_id}: the record's argv is not this attempt's invocation"
    try:
        owned = Path(str(record.get("stream_path"))).resolve() == stream_path.resolve() and stream_path.is_file()
    except (OSError, ValueError):
        owned = False
    if not owned:
        return "invalid", f"{run_id}: the record's stream is not this attempt's reserved stream"
    cli = store._dict(store._dict(record.get("outcome")).get("cli"))
    exit_code = cli.get("exit_code")
    if exit_code is not None and type(exit_code) is not int:
        return "invalid", f"{run_id}: the record's exit code {exit_code!r} is malformed"
    if code is not None and exit_code != code:
        return "invalid", f"{run_id}: the recorder exited {code} but its record says {exit_code}"
    if cli.get("value") == "success" and exit_code == 0:
        return "success", f"{run_id}: recorded success"
    return "failed", f"{attempt['role']} run {run_id} ended {cli.get('value')} (exit {exit_code})"


# Attempt states. Settled: the attempt's result is final (applied, or nothing launched). In flight: only the
# attempt's own recorder evidence can settle it. Anything else is malformed and fails closed.
SETTLED_ATTEMPTS = ("not_launched", "recorded", "failed", "no_verdict", "refused", "launch_failed")
IN_FLIGHT_ATTEMPTS = ("prepared", "invoking", "uncertain", "invalid")


# --------------------------------------------------------------------------
# stored-evidence schema, shared by the card view and the cancellation service (read only)
# --------------------------------------------------------------------------


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def valid_request_id(value: object) -> bool:
    """The full-string request-id rule for every stored cancellation identity and cancellation intake.

    fullmatch, so a trailing newline (which `$` lets through) or any other
    extra text is invalid; nothing is trimmed or normalized.
    """
    return isinstance(value, str) and REQUEST_ID_RE.fullmatch(value) is not None


def exit_code_ok(value: object) -> bool:
    """An invoker exit code as the worker stores it: None (not returned or unknown) or a genuine int, never a bool."""
    return value is None or type(value) is int


# The exit codes each settled state's contract allows: not launched means never invoked; a launch failure is
# the recorder's 127 or unknown; a refusal needs the recorder's own nonzero exit (check_record also holds).
_STATE_EXIT = {"not_launched": lambda c: c is None, "launch_failed": lambda c: c in (None, 127),
               "refused": lambda c: c is not None and c != 0}


def attempt_problem(attempt: object, index: int, task_id: int) -> str | None:
    """The one stored phase-attempt shape: identity and state as text, this task's id, and an exit code the
    attempt's state allows. Whether the state is a known one is left to the caller's own wording."""
    if not isinstance(attempt, dict):
        return f"phase attempt {index + 1} has an unsupported shape"
    if not (_text(attempt.get("run_id")) and _text(attempt.get("node")) and _text(attempt.get("role"))
            and _text(attempt.get("state")) and isinstance(attempt.get("task_id"), str)
            and attempt["task_id"] == str(task_id)):
        return f"phase attempt {index + 1} lacks its run id, node, role, state or this task's id"
    code = attempt.get("exit_code")
    if not exit_code_ok(code):
        return f"phase attempt {index + 1} has a malformed exit code {code!r}; it proves nothing"
    if not _STATE_EXIT.get(attempt["state"], lambda c: True)(code):
        return f"phase attempt {index + 1} is {attempt['state']} with exit code {code!r}, which that state never has"
    return None


def attempts_problem(attempts: object, task_id: int) -> str | None:
    """A workflow's stored attempt list: a list of well-formed attempts in known states, each run id once."""
    if not isinstance(attempts, list):
        return "the workflow's phase attempts have an unsupported shape"
    for index, attempt in enumerate(attempts):
        problem = attempt_problem(attempt, index, task_id)
        if problem:
            return problem
        if attempt["state"] not in SETTLED_ATTEMPTS + IN_FLIGHT_ATTEMPTS:
            return f"phase attempt {index + 1} is in an unknown state {attempt['state']!r}"
    run_ids = [a["run_id"] for a in attempts]
    if len(set(run_ids)) != len(run_ids):
        return "one run id appears in more than one phase attempt"
    return None


def workflow_attempts_problem(state: object, attempts: list) -> str | None:
    """Whether a quiescent or ended workflow's (well-formed) attempts agree with its state.

    No phase is in flight in dispatch_pending, awaiting_gate, stopped or any
    history outcome: an attempt there that is still prepared, invoking,
    uncertain or invalid contradicts the state, so the state proves nothing
    about whether that phase runs.
    """
    if state not in QUIESCENT_STATES + TERMINAL_OUTCOMES:
        return None
    for attempt in attempts:
        if attempt["state"] in IN_FLIGHT_ATTEMPTS:
            return (f"the workflow is {state}, but phase {attempt['node']} ({attempt['run_id']}) is "
                    f"{attempt['state']}; whether it runs is not settled")
    return None


def generation_problem(identity: object, what: str) -> str | None:
    """One cancellation generation's identity, the same rule wherever it is stored (the ticket's request, a
    journal binding, a history row): a full request id and an aware ISO requested_at. Nothing is normalized."""
    if not isinstance(identity, dict):
        return f"{what} identity has an unsupported shape"
    request_id, requested_at = identity.get("request_id"), identity.get("requested_at")
    if not valid_request_id(request_id):
        return f"{what} request id {request_id!r} is missing or invalid"
    if not (isinstance(requested_at, str) and requested_at == requested_at.strip()
            and _when(requested_at) is not None):
        return f"{what} request time {requested_at!r} is missing or unusable"
    return None


def history_problem(history: object, task_id: int, active: object = None) -> str | None:
    """The stored workflow history: None or a list of rows. Every row (not only the last) has its workflow id,
    a history outcome, its phase attempts in the shared attempt schema with none still in flight, and any
    cancellation identity the shared generation rule.

    Workflow identity too: each workflow id is in history at most once, and the
    active workflow (when given) is not already there. Ending such a workflow
    would leave two rows of one id, which no cancellation retry can attribute,
    so the card view, cancellation's first commit and its retry all refuse it.
    """
    problem = _history_rows_problem(history, task_id)
    if problem:
        return problem
    ids = [row["workflow_id"] for row in history or []]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        return (f"workflow {', '.join(repeated)} appears in more than one ledger history row; the history is kept "
                "as is")
    current = active.get("workflow_id") if isinstance(active, dict) else None
    if isinstance(current, str) and current in ids:
        return (f"the active workflow {current} already appears in the ledger history; neither is overwritten or "
                "renamed")
    return None


def _history_rows_problem(history: object, task_id: int) -> str | None:
    if history is None:
        return None
    if not (isinstance(history, list) and all(isinstance(h, dict) for h in history)):
        return "the execution ledger's history has an unsupported shape; it is kept as is"
    for index, row in enumerate(history):
        if not (_text(row.get("workflow_id")) and _text(row.get("outcome"))):
            return f"ledger history row {index + 1} lacks its workflow id or outcome; it is kept as is"
        if row["outcome"] not in TERMINAL_OUTCOMES:
            return f"ledger history row {index + 1} has the unknown outcome {row['outcome']!r}; it is kept as is"
        problem = attempts_problem(row.get("attempts"), task_id) \
            or workflow_attempts_problem(row["outcome"], row["attempts"])
        if problem:
            return f"ledger history row {index + 1}: {problem}; it is kept as is"
        if "cancellation" in row:
            problem = generation_problem(row["cancellation"], "its cancellation")
            if problem:
                return f"ledger history row {index + 1}: {problem}; it is kept as is"
    return None


class GraphUnavailable(store.StoreError):
    """The attempt's task graph or node is missing or unreadable: the workflow stays guarded (recovery_required)."""


def _attempt_node(gstore, key: str, node_id: object) -> tuple[dict, dict]:
    """(graph, node) for an attempt, or GraphUnavailable. Nothing is created, repaired or rewritten."""
    try:
        graph = gstore.load(key)
    except Exception as exc:  # noqa: BLE001 - any unreadable graph fails closed
        raise GraphUnavailable(f"the task graph cannot be read ({type(exc).__name__}: {exc}); the workflow stays "
                               "guarded until it is repaired", code=409) from None
    if not isinstance(graph, dict):
        raise GraphUnavailable("the task graph is missing; the attempt's result cannot be applied and the workflow "
                               "stays guarded", code=409)
    try:
        return graph, task_graph.node(graph, node_id)
    except Exception:  # noqa: BLE001 - a missing node or a partial graph fails closed
        raise GraphUnavailable(f"the task graph has no usable node {node_id!r}; the workflow stays guarded",
                               code=409) from None


def _apply_result(board, gstore, key: str, attempt: dict, kind: str, why: str, runs_dir: Path, *,
                  validation: bool = False, verify=None) -> dict:
    """Apply one checked attempt result to the graph at most once: {state, stop, graph, pending}.

    Re-applying (a worker crash after the graph write, or a second reconcile)
    finds the run already linked or its failure already recorded and changes
    nothing. The review verdict is only ever the captured stream's own line;
    the graph records its code review (review_routing), and `pending` is the
    typed missing evidence it leaves for validation (recomputed identically
    from the same stream on a re-apply).
    `verify` (findings -> task_evidence.verify_claims) settles what current executable evidence can of the typed
    findings when the review is first applied; the result is kept in its evidence (`claims`), so a re-apply routes
    it identically.
    A missing or partial graph raises GraphUnavailable (the attempt is left as it was).
    """
    run_id, node_id = attempt["run_id"], attempt["node"]
    graph, n = _attempt_node(gstore, key, node_id)
    applied = run_id in n["run_ids"] or (n["state"] == "failed" and run_id in str(n["reason"] or ""))
    if kind in ("incomplete", "invalid"):
        return {"state": "uncertain" if kind == "incomplete" else "invalid", "graph": graph,
                "stop": ("recovery_required", why + "; the workflow stays guarded until its recorder evidence "
                                                    "settles it")}
    if not applied and n["state"] != "running":
        return {"state": "invalid", "graph": graph,
                "stop": ("recovery_required", f"{node_id} is {n['state']}, not running {run_id}")}

    def fail(reason: str) -> dict:
        return graph if applied else gstore.transition(key, "fail", node_id, reason=reason)

    if kind in ("refused", "launch_failed"):
        record = _read_record(runs_dir, run_id) if kind == "launch_failed" else None
        if record and record.get("interrupted_by") == "orchestration_stop" and record.get("provider_started") is False:
            return {"state": "not_launched", "graph": fail(why),
                    "recorder_exit_code": 127,
                    "stop": ("stopped", "Orchestration stopped before provider launch; resume explicitly")}
        return {"state": kind, "graph": fail(why), "stop": ("launch_failed", why)}
    if kind == "failed":
        return {"state": "failed", "graph": fail(why), "stop": ("failed", why)}
    readiness = attempt.get("worker_readiness")
    proof = None
    if readiness:
        from harmony import worker_readiness
        record = _read_record(runs_dir, run_id)
        proof = worker_readiness.captured(record or {}, readiness["command"], readiness["spec"])
        if proof is None:
            reason = (f"{run_id}: worker environment readiness was not captured successfully before edits; "
                      "required paths, harness imports or declared fixture probes remain unresolved. "
                      "Restore the approved environment and Continue; no code-correction round was spent.")
            return {"state": "recorded", "graph": fail(reason), "stop": ("stopped", reason),
                    "environment_failure": reason}
    if n["type"] != "review":
        if not applied:
            graph = gstore.transition(key, "complete", node_id, run_ids=[run_id])
        return {"state": "recorded", "graph": graph, "stop": None, "worker_readiness_result": proof}
    stream = Path(runs_dir) / f"{run_id}.stream.jsonl"
    verdict = parse_verdict(final_text(stream))
    if verdict is None:
        reason = f"review run {run_id} exited 0 but produced no valid verdict line"
        return {"state": "no_verdict", "graph": fail(reason), "stop": ("failed", reason)}
    evidence = board.workflow / "executions" / key / f"{run_id}.review.json"
    claims = None
    if "findings" in verdict and applied:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            claims = json.loads(evidence.read_text(encoding="utf-8")).get("claims")
    elif "findings" in verdict and verify is not None:
        claims = verify(verdict["findings"])
    outcome, pending = review_routing(verdict, validation=validation, claims=claims)
    if not applied:
        evidence.parent.mkdir(parents=True, exist_ok=True)
        # The reviewer's own verdict stays as it said it; the code review and pending validation sit beside it, and
        # what executable evidence settled of its claims (verify_claims).
        routed = {"code_review": outcome, "validation_pending": pending, **({"claims": claims} if claims else {})} \
            if "findings" in verdict else {}
        evidence.write_text(json.dumps({"run_id": run_id, "record": str(Path(runs_dir) / f"{run_id}.json"),
                                        "stream_sha256": hashlib.sha256(stream.read_bytes()).hexdigest(),
                                        **verdict, **routed, "at": _now()}, indent=2) + "\n", encoding="utf-8")
        ref = os.path.relpath(evidence, board.project_root)
        graph = gstore.transition(key, "complete", node_id, run_ids=[run_id], evidence=[ref], outcome=outcome)
    return {"state": "recorded", "graph": graph, "stop": None, "pending": pending, "worker_readiness_result": proof}


def _recorded(result: dict) -> dict:
    """The attempt fields an applied result settles: its state and any validation its review left pending."""
    return {"state": result["state"], **({"validation_pending": result["pending"]} if result.get("pending") else {}),
            **({"worker_readiness_result": result["worker_readiness_result"]} if result.get("worker_readiness_result") else {}),
            **({"exit_code": None, "recorder_exit_code": result["recorder_exit_code"], "provider_started": False}
               if "recorder_exit_code" in result else {})}


def _last_review(board, graph: dict) -> dict | None:
    """The latest recorded review's verdict and findings, from its own evidence file."""
    reviews = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"]
    if not reviews:
        return None
    refs = task_graph.own_review_refs(graph, reviews[-1])
    for ref in reversed(refs):
        try:
            doc = json.loads((Path(board.project_root) / ref).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("summary"), str):
            return {**review_from_evidence(doc, ref), "run_ids": reviews[-1].get("run_ids") or []}
    # The review's own evidence is unreadable: say so, so a budgeted handoff reports the context as missing.
    return {"verdict": reviews[-1]["outcome"], "summary": "see the review evidence: " + ", ".join(refs),
            "evidence": refs[-1] if refs else None, "missing": True, "run_ids": reviews[-1].get("run_ids") or []}


def review_from_evidence(doc: dict, ref: str) -> dict:
    """What a correction reads of one review evidence file (an independent review's or a failed validation's).
    A failed validation's structured check ids and log paths come along: its summary is prose and may be clipped."""
    findings = typed_findings(doc.get("findings")) if "findings" in doc else None
    listed = {key: [v for v in doc[key] if isinstance(v, str)] for key in ("checks", "logs")
              if isinstance(doc.get(key), list)}
    if isinstance(doc.get("failures"), list):  # what failed in each check (task_evidence.write_failure)
        listed["failures"] = [f for f in doc["failures"] if isinstance(f, dict) and isinstance(f.get("id"), str)]
    return {"verdict": doc.get("verdict"), "summary": doc["summary"], "evidence": ref,
            **({"advisories": typed_advisories(doc["advisories"])} if typed_advisories(doc.get("advisories")) is not None else {}),
            **({"classification": "unclassified"} if doc.get("classification") == "unclassified" or
               "advisories" in doc and typed_advisories(doc["advisories"]) is None else {}),
            **({"source": doc["source"]} if isinstance(doc.get("source"), str) else {}),
            # the checkout a failed validation ran on (an independent review's is on its own attempt)
            **({"fingerprint": doc["fingerprint"]} if doc.get("source") == "validation"
               and isinstance(doc.get("fingerprint"), str) else {}),
            **({"findings": findings} if findings else {}), **listed,
            **({"claims": [c for c in doc["claims"] if isinstance(c, dict)]} if findings and isinstance(
                doc.get("claims"), list) else {})}


def reviewed_fingerprint(review: dict | None, workflows: list[dict]) -> str | None:
    """The checkout fingerprint the review a correction answers judged, from that review's own attempt, wherever it
    ran: this workflow or an earlier one the task resumed from. None when unrecorded (a failed validation's is in
    its own evidence: review_from_evidence)."""
    run_ids = set((review or {}).get("run_ids") or [])
    for workflow in reversed(workflows):
        for attempt in reversed((workflow or {}).get("attempts") or []):
            if isinstance(attempt, dict) and attempt.get("run_id") in run_ids and attempt.get("role") == "reviewer":
                context = attempt.get("context") if isinstance(attempt.get("context"), dict) else {}
                return attempt.get("fingerprint") or context.get("fingerprint")
    return None


def _phase_prompt(board, task_id: int, role: str, ticket: dict, graph: dict, settings: dict, current: dict,
                  config: dict, evidence_note: str, provider: str, history: list[dict] | None = None,
                  reviewed: dict | None = None) -> tuple[str, dict]:
    """(the phase's prompt, its context measurement). Token-budgeted (context_budget) unless the project or the
    environment asks for the baseline, or the claim is a legacy one that keeps the prompt it was approved with. The
    unbudgeted baseline is built either way, so every attempt records what the budget saved; no model call.
    `history`: the task's earlier workflows, where the review a resumed correction answers may have run."""
    from harmony import phase_context, task_continuation, task_evidence  # noqa: PLC0415 - import this module
    legacy = is_legacy_claim(current)
    terms = task_continuation.launched_terms(ticket, current)
    if terms:  # a fresh continuation cycle: its approved remaining scope and evidence bound every prompt
        ticket = {**ticket, "execution_continuation": terms}
    review = _last_review(board, graph)
    completed = next((a for a in reversed(current.get("attempts") or [])
                      if a.get("role") in ("writer", "correction") and a.get("state") == "recorded"), None)
    delivery_note = phase_context.refresh_completed(board, task_id, completed,
                    Path(completed["stream"]).parent) if completed and completed.get("stream") and role != "writer" and not legacy else ""
    # The task's existing checkpoint, evidence and review records, projected for this role (#112): the default for
    # every claim but a legacy one, which keeps the prompt it was approved with byte for byte.
    integrity_note = ""
    if role == "reviewer" and not legacy:
        from harmony import verification_integrity
        integrity_note = verification_integrity.reviewer_note(board, task_id, settings)
    context = None if legacy else phase_context.build(board, task_id, role, ticket, review, graph,
                                                      evidence_note=evidence_note, delivery_note=delivery_note, integrity_note=integrity_note,
                                                      checkpoint_path=board.workflow / "checkpoints" / f"{task_id}.json")
    note = context["note"] if context else ""
    baseline = build_prompt(role, ticket, review, settings, legacy=legacy, evidence_note=evidence_note,
                            phase_context=note)
    budgeted = context_budget.enabled(config) and not legacy
    handoff = fingerprint = None
    if budgeted:
        judged = None
        if role == "reviewer":  # what this review judges, so the correction answering it can tell a changed checkout
            fingerprint = (reviewed or {}).get("fingerprint") or task_evidence.FINGERPRINT(Path(board.project_root))
        elif role == "correction" and review:
            # Both sides are always looked up: either one unknown is said, never read as the same checkout. A failed
            # validation records the checkout it ran on in its own evidence.
            judged = review.get("fingerprint") if review.get("source") == "validation" else \
                reviewed_fingerprint(review, [*(history or []), current])
            fingerprint = task_evidence.FINGERPRINT(Path(board.project_root))
        # The checkpoint and the ticket's evidence reach the phase through the default context above: the budgeted
        # handoff adds only what it alone selects (review prose, changed files, diff hunks).
        handoff = context_budget.stage_handoff(board, task_id, role, config=config, provider=provider, ticket=ticket,
                                               previous_review=review, reviewed_fingerprint=judged,
                                               current_fingerprint=fingerprint, checkpoint=False)
    prompt = build_prompt(role, ticket, review, settings, legacy=legacy, evidence_note=evidence_note,
                          handoff=handoff, phase_context=note) if handoff is not None else baseline
    if not legacy:
        auth = current.get("authorization") or {}
        allowance = effective_budget(current)
        used = _recovery(current).get("usage") or {}
        remaining = {k: (None if used.get("runs_without_time" if k == "max_minutes" else "runs_without_cost")
                        else max(0, v - (used.get("minutes" if k == "max_minutes" else "usd") or 0)))
                     for k, v in (allowance or {}).items() if isinstance(v, (int, float))}
        runtime_note = (f"\nExecution runtime: {PACKAGE}. Repository/cwd: {board.project_root}.\n"
                        f"Effective authorization: {auth.get('state', 'unknown')}; request "
                        f"{auth.get('approval_request_id') or 'ticket grant'}; workflow {current.get('workflow_id')}. "
                        "This describes canonical state; handoff notes grant nothing.\n"
                        f"Provider budget allowance: {json.dumps(allowance)}; recorded usage: {json.dumps(used)}; "
                        f"remaining at handoff: {json.dumps(remaining) if allowance else 'not configured'}. "
                        "Unknown usage stays unknown; never increase limits. Use the current allowance above for this run; earlier writer time estimates are historical. Harmony accounts elapsed provider time.\n"
                        f"Canonical checkpoint file (read directly; no shell or installed nlh needed): "
                        f"{board.workflow / 'checkpoints' / (str(task_id) + '.json')}. "
                        "The compact checkpoint projection is already included below; refresh this file only if needed.\n")
        approved = store._approved_request(ticket, auth.get('approval_request_id')) or {}
        amendment = store._dict(store._dict(approved.get('execution_offer')).get('validation_amendment'))
        if amendment.get('source') == 'saved_scope':
            runtime_note += (f"The user approved the saved scope and restored {amendment['workflow_id']} "
                             "for validation and independent review of the existing implementation.\n")
        elif amendment.get('source') == 'project_profile':
            runtime_note += (f"The user approved the current project validation profile for {amendment['workflow_id']}. "
                             "Use the bound checks and preserve independent review.\n")
        elif amendment.get('source') == 'scope_budget':
            runtime_note += (f"The user approved saved scope {amendment['proposal_id']} and the provider "
                             f"budget adjustment for {amendment['workflow_id']}. Prior usage counts toward "
                             "the effective allowance above. Preserve validation and independent review.\n")
        elif amendment and 'source' not in amendment and 'baseline' in amendment:
            runtime_note += (f"The user approved baseline-confirmed validation exceptions for {amendment['workflow_id']} "
                             f"at baseline {amendment['baseline']}. Treat these cases as excluded, never as passed. "
                             f"Keep all other checks and independent review. Review the evidence under {board.workflow}: "
                             + ', '.join(amendment['evidence']) + '.\n')
        elif amendment:
            raise ValueError("Unrecognized validation amendment in the approved execution offer")
        if settings.get("worker_readiness") == 1:
            runtime_note += ("Before edits or review, your first shell command must be exactly:\n"
                             + worker_readiness_command() + "\n"
                             "Copy the command verbatim, without redirection, pipes, or tail. Run it in the assigned repository using the supplied environment. It checks required "
                             "paths and declared read-only dependencies. Existing harness imports are checked separately "
                             "in a model-free sandbox with networking disabled. "
                             "It must return HARMONY_READINESS_RESULT with ok=true before proceeding. "
                             "On denial/failure stop and name the environment requirement; do not change permissions, "
                             "substitute databases or omit checks. Undeclared fixture availability remains unknown. "
                             "Use the recorded probe results for dependency checks and read evidence files directly. "
                             "Do not rerun probe internals or combine them with other shell commands. "
                             "Readiness is not a validation pass or an independent review.\n")
        prompt, baseline = runtime_note + prompt, runtime_note + baseline
    if board.project_root.resolve() != board.board_root.resolve():
        location = (f"Execution repository: {board.project_root}. Work on task #{task_id} in this repository. "
                    f"Its canonical Harmony board is {board.board_root}, with task records and checkpoints in "
                    f"{board.workflow}. Keep using this task on that board. Read the canonical checkpoint file "
                    "named in the handoff if a refresh is needed; no board CLI command is required.\n\n")
        prompt, baseline = location + prompt, location + baseline
    metrics = context_budget.attempt_metrics(prompt, baseline, budgeted=budgeted, provider=provider, role=role,
                                             handoff=handoff)
    metrics.update(phase_context.metrics(context, prompt))
    if role == "reviewer" and fingerprint:
        metrics["fingerprint"] = fingerprint
    # What the phase started from, in either mode, so the report pairs runs only on the same checkout and profile.
    metrics["checkout"] = ((reviewed or {}).get("fingerprint") or fingerprint
                           or task_evidence.FINGERPRINT(Path(board.project_root)))
    metrics["validation_profile"] = context_budget.validation_profile(settings, ticket)
    return prompt, metrics


RESUME_ACTION = "return the card to To Do and Start it to continue"


class _Stop(Exception):
    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


def run_worker(board, task_id: int, workflow_id: str, token: str, *, runs_dir: Path, invoke=recorder_invoke,
               config=None, live=None, lock=None, probe=None) -> str:
    """Drive one claimed workflow until a gate, a terminal result, a stop or recovery_required. Returns the state.

    `config`, `live` and the readiness `probe` are read again before every
    provider start (defaults: the project's harmony.json, the recorder's live
    runs and `PROBE`). `lock` is the worker lock begin_dispatch took; without
    it the worker takes the lock itself.
    """
    initial = config() if config is not None else load_config(board.board_root)
    board, _ = task_projects.context(board, initial, task_id)
    read_config = config or (lambda: load_config(board.board_root))
    config = lambda: task_projects.context(board, read_config(), task_id)[1]
    live = live or (lambda: live_runs(runs_dir))
    held = lock if lock is not None else _worker_lock(board.workflow, task_id)
    if held is None:
        return "not_owner"
    try:
        return _drive(board, task_id, workflow_id, token, runs_dir, invoke, config, live, held, probe)
    finally:
        if lock is None:
            held.close()


def _drive(board, task_id, workflow_id, token, runs_dir, invoke, config, live, held, probe=None) -> str:
    from harmony import task_queue

    ledger_store = Ledger(board.workflow, task_id)
    qstore = task_queue.QueueStore(board.workflow)

    def update(attempt: dict | None = None, *, launch: bool = False, phase_provider: str | None = None,
               **fields) -> dict:
        """Commit worker progress under the ledger lock; `launch` commits refuse once cancellation is requested."""
        waited = False
        wait_checkout = None
        while True:
            admission = qstore.locked() if launch else contextlib.nullcontext()
            with admission, ledger_store.locked():
                ledger = ledger_store.load()
                active = ledger.get("active")
                if not active or active["workflow_id"] != workflow_id or \
                        (active.get("owner") or {}).get("token") != token:
                    raise _Stop("lost", "this worker no longer owns the workflow")
                barrier = cancel_barrier(board, task_id, ledger) if launch else None
                if barrier:
                    raise _Stop("stopped", barrier)
                from . import task_transition
                project_hold = (project_settings.managed_problem(board, task_id) if launch and not
                                task_transition.scoped_allowed(board, task_id, active.get("settings")) else None)
                if project_hold:
                    active.update(project_pause=True, updated_at=_now())
                    ledger_store.write(ledger)
                    raise _Stop("stopped", project_hold)
                disabled = phase_provider and phase_provider in qstore.load().get("disabled_providers", [])
                if not disabled:
                    if waited and attempt:
                        # A switch can race with validation or prompt preparation. Recheck before admission.
                        from harmony import task_evidence
                        problems, _ = preflight(board, config(), task_id, {**active, **fields},
                                                task_activity(live(), task_id), probe)
                        if wait_checkout is None or wait_checkout != task_evidence.FINGERPRINT(board.project_root):
                            problems.append("the checkout changed or could not be verified while waiting for the provider")
                        if problems:
                            raise _Stop("stopped", "; ".join(problems))
                    cleared_hold = phase_provider and active.pop("waiting_provider", None)
                    if attempt:
                        active["attempts"][-1].update(attempt)
                    if fields or attempt or cleared_hold or not phase_provider:
                        active.update({**fields, "updated_at": _now()})
                        ledger_store.write(ledger)
                    return copy.deepcopy(active)
                if active.get("waiting_provider") != phase_provider:
                    active.update(waiting_provider=phase_provider, updated_at=_now())
                    ledger_store.write(ledger)
                if not waited and attempt:
                    from harmony import task_evidence
                    wait_checkout = task_evidence.FINGERPRINT(board.project_root)
                waited = True
            time.sleep(0.5)

    def end(outcome: str, reason: str | None) -> None:
        with ledger_store.locked():
            ledger = ledger_store.load()
            active = ledger.get("active")
            if not (active and active["workflow_id"] == workflow_id
                    and (active.get("owner") or {}).get("token") == token):
                return
            from harmony import orchestration_stop
            from . import task_transition
            if (orchestration_stop.requested(board.workflow / "execution-queue" / "queue.json")
                    and not task_transition.scoped_allowed(board, task_id, active.get("settings"))):
                reason = "Orchestration stopped by the operator; work/evidence preserved. Resume explicitly."
                if all(a.get("state") in SETTLED_ATTEMPTS for a in active.get("attempts") or []):
                    outcome = "stopped"
                    active["interruption"] = {"at": _now(), "cause": "stopped", "reason": reason}
                else:
                    outcome = "recovery_required"
                    reason += " Unsettled recorder evidence still requires reconciliation."
            active.pop("waiting_provider", None)
            reason = _account_end_budget(ledger, active, runs_dir, outcome, reason)
            if outcome in GUARDED_ENDS and all(a.get("state") in SETTLED_ATTEMPTS for a in active["attempts"]):
                active["last_owner"] = active.pop("owner")
            _end(ledger, outcome, reason, _now())
            ledger_store.write(ledger)
        # After the ledger lock is released: the ticket sync takes board -> ledger itself.
        if active.get("project_pause") and active.get("state") == "stopped":
            task_queue.park_project_pause(board, task_id, workflow_id, reason, _now())
        _sync_review_blocker(board, task_id, ledger, _now())
        sync_workflow_placement(board, task_id)

    with ledger_store.locked():
        ledger = ledger_store.load()
        active = ledger.get("active")
        if not (active and active["workflow_id"] == workflow_id and active["state"] == "launching"
                and (active.get("dispatch") or {}).get("token") == token and not active.get("owner")):
            return "not_owner"
        barrier = cancel_barrier(board, task_id, ledger)
        if barrier:  # never taken: the workflow is left stopped for the cancellation to settle
            active.update(state="stopped", reason=barrier, updated_at=_now())
            ledger_store.write(ledger)
            return "stopped"
        started = _now()
        # Legacy claims with earlier attempts may already have lost their original start.
        if not active.get("attempts"):
            active.setdefault("started_at", (active.get("owner") or {}).get("at") or started)
        active.update(state="active", owner={"pid": os.getpid(), "host": socket.gethostname(), "token": token,
                                             "at": started}, updated_at=started)
        ledger_store.write(ledger)
        settings = copy.deepcopy(active["settings"])
    gstore = _graphs(board)
    key = str(task_id)
    limits = _limits({"settings": settings})  # retries: only those its approval names
    evidence = evidence_enabled({"settings": settings})  # collection, reuse and claim verification

    def known_evidence() -> dict:
        return ledger_store.load().get("validation_evidence") or {}

    def collect_evidence(current: dict, node_id: str) -> dict:
        """Before a review: {} when every check has current passing evidence, else the failed checks to correct.
        Missing evidence is collected again within its limit, then escalated; no model runs here."""
        from harmony import task_evidence
        while True:
            if cancel_barrier(board, task_id, ledger_store.load()):
                raise _Stop("stopped", "Orchestration stopped during validation; resume explicitly")
            # Count phase invocations for diagnostics; their streams cannot certify a checkout or runtime.
            since = []
            for attempt in reversed(current["attempts"]):
                if attempt.get("role") not in ("writer", "correction"):
                    break
                if attempt.get("stream"):
                    since.append(attempt)
            since.reverse()
            phases = {a["run_id"]: task_evidence.phase_runs([Path(a["stream"])], current["evidence_plan"])
                      for a in since}
            for a in since:
                counts = phases[a["run_id"]]["runs"]
                managed = a.get("coordinator_checks") or []
                for check_id in set(managed):
                    counts[check_id] = max(counts.get(check_id, 0), managed.count(check_id))
            collected = task_evidence.collect(board, task_id, workflow_id, current["evidence_plan"], settings,
                                              known_evidence(), lock_fd=held.fileno(), now=_now())
            outcome = ("beyond_scope" if collected.get("beyond_scope") else "failed" if collected["failed"]
                       else "missing" if collected["missing"] else "passed")
            # The checks this collection did not select need no evidence; every later collection selects afresh.
            current = update(evidence_plan={**current["evidence_plan"],
                                            "unselected": collected.get("unselected") or {}})
            metrics = collected["metrics"]
            # A phase's run Harmony then repeated: it ran the check after its last edit, but not provably on this
            # checkout with a pass, so Harmony's own run was still needed. Recorded, so the overhead stays visible.
            repeated = sorted({cid for p in phases.values() for cid in p["after_last_edit"]} & set(metrics["executed"]))
            # `phase_unconfirmed`: runner invocations a phase started whose summary its stream does not show (it
            # failed first, or several suites in one command cannot be told apart): counted, never read as zero.
            invocations = {**(metrics.get("invocations") or {}), "repeated": len(repeated),
                           "phase": sum(n for p in phases.values() for n in p["runs"].values()),
                           "phase_unconfirmed": sum(n for p in phases.values()
                                                    for n in (p.get("unconfirmed") or {}).values())}
            with ledger_store.locked():
                ledger = ledger_store.load()
                ledger["validation_evidence"] = {**(ledger.get("validation_evidence") or {}), **collected["results"]}
                # What each collection selected, ran and reused, why, and how long it took: overhead is measurable.
                runs = (ledger.get("validation_runs") or []) + [{
                    **metrics, "invocations": invocations, "repeated": repeated, "workflow_id": workflow_id,
                    "node": node_id, "outcome": outcome, "phase_runs": phases,
                    "validation_retries_used": _recovery(current)["validation_retries"], "at": _now()}]
                ledger["validation_runs"] = runs[-task_evidence.MAX_VALIDATION_RUNS:]
                ledger_store.write(ledger)
            if collected.get("beyond_scope"):
                # No retry can change which files the change touches: a human widens the approval or the change.
                reason = ("The change touches files its approved UI-only validation does not cover, or they cannot "
                          "be determined ("
                          + ", ".join(collected["beyond_scope"][:5]) + "). Approve the full validation profile for "
                          "this task, or keep the change to served UI files, then decide whether to continue.")
                update(recovery=_recovery_event(current, "escalation", reason, _now()))
                raise _Stop("stopped", f"{node_id} was not started: {reason}")
            if collected["failed"]:
                return collected
            if not collected["missing"]:
                return {}
            why = task_evidence.describe(collected["missing"])
            kind = task_evidence.missing_class(collected["missing"])
            used = _recovery(current)["validation_retries"]
            allowed = (limits or {}).get("validation_retries", 0)  # a budget alone approves no retry
            if used >= allowed:
                reason = (f"Validation evidence is still missing after {used} of {allowed} "
                          f"retries: {why}. Restore what the check needs, then decide whether to continue.")
                update(recovery=_recovery_event(current, "escalation", reason, _now(), classification=kind))
                raise _Stop("stopped", f"{node_id} was not started: {reason}")
            current = update(launch=True, recovery=_recovery_event(current, "validation_retry", why, _now(),
                                                                   spend="validation_retries", classification=kind))
            _backoff(used + 1, board.workflow / "execution-queue" / "queue.json")
            current = update(launch=True)

    def attested_plan(current: dict, ticket: dict) -> dict | None:
        """The validation plan the attestation checks: the workflow's own, else (a workflow Harmony collects no
        evidence for) the one its profile derives for this ticket, so a configured profile is never unchecked."""
        if current.get("evidence_plan") or not (active_validation(settings) or {}).get("test_suites"):
            return current.get("evidence_plan")
        from harmony import task_evidence
        return task_evidence.derive(ticket, settings, board.project_root)

    def record_reviewer_runs(attempt: dict, node_id: str) -> None:
        """Which planned suites the reviewer ran itself, beside the collection it was given as evidence, so a
        reviewer repeating Harmony's own run is counted (invocations.reviewer). Never evidence; nothing reruns."""
        from harmony import task_evidence
        if not attempt.get("stream"):
            return
        with ledger_store.locked():
            ledger = ledger_store.load()
            runs = ledger.get("validation_runs") or []
            entry = next((r for r in reversed(runs) if r.get("workflow_id") == workflow_id
                          and r.get("node") == node_id), None)
            if entry is None:
                return
            plan = (ledger.get("active") or {}).get("evidence_plan")
            seen = task_evidence.phase_runs([Path(attempt["stream"])], plan)
            entry["reviewer_runs"] = {**(entry.get("reviewer_runs") or {}), attempt["run_id"]: seen}
            entry["invocations"] = {**(entry.get("invocations") or {}),
                                    "reviewer": sum(n for r in entry["reviewer_runs"].values()
                                                    for n in r["runs"].values()),
                                    "reviewer_unconfirmed": sum(n for r in entry["reviewer_runs"].values()
                                                                for n in (r.get("unconfirmed") or {}).values())}
            ledger_store.write(ledger)

    def follow_through(current: dict, graph: dict) -> None:
        """Journal the budgeted graph rollover before any write; recovery completes the same operation."""
        current = update(launch=True)
        segment = sum(e.get("kind") == FOLLOW_THROUGH for e in _recovery(current)["events"]) + 1
        archive = board.workflow / "executions" / key / f"{workflow_id}.follow-{segment}.graph.json"
        preserved = os.path.relpath(archive, board.project_root)
        new = follow_through_graph(graph, correction_ceiling=max(1, settings["correction_ceiling"]),
                                   created_at=_stamp(), archive=preserved)
        failed = [n for n in graph["nodes"] if n["type"] == "review" and n["state"] == "completed"][-1]
        corrections = sum(a.get("role") == "correction" and a.get("state") == "recorded" for a in current["attempts"])
        reason = (f"{failed['id']} failed after {corrections} correction round(s) that changed its finding; "
                  f"continue within the approved budget on a follow-through graph. Original: {preserved}.")
        current = update(pending_graph_transition={"archive": preserved, "segment": segment, "at": _now(),
            "old_bytes": gstore.path(key).read_text(), "old_sha": _digest(graph), "old_created_at": graph["created_at"],
            "new_graph": new, "segment_start": len(current["attempts"]), "reason": reason,
            "node": failed["id"], "run_id": failed["run_ids"][-1], "corrections": corrections})
        with ledger_store.locked():
            ledger = ledger_store.load()
            active = ledger.get("active") or {}
            if active.get("workflow_id") != workflow_id or (active.get("owner") or {}).get("token") != token:
                raise _Stop("lost", "this worker no longer owns the graph transition")
            _settle_graph_transition(board, task_id, ledger, ledger_store)

    try:
        current = update(launch=True)
        if current["graph_created_at"] is None:
            if gstore.load(key) is not None:
                raise _Stop("stopped", "a task graph appeared after Start; it is kept and not used by this workflow")
            graph = gstore.create(key, correction_ceiling=settings["correction_ceiling"], investigators=0, release=True)
            update(graph_created_at=graph["created_at"], graph_revision=graph["revision"])
        while True:
            # Every phase boundary re-checks the cancellation barrier; a finished phase's result is already applied.
            current = update(launch=True)
            graph = gstore.load(key)
            if graph is None or graph["created_at"] != current["graph_created_at"] \
                    or graph["revision"] != current["graph_revision"]:
                raise _Stop("stopped", "the task graph changed outside this workflow; it is kept as is")
            # A scope or permission question is routed before any terminal handling: on the last allowed review
            # (ceiling zero included) it is that question, never ordinary exhaustion, and no correction runs on it.
            escalated = decision_escalated(current)
            if escalated:  # every escalation ends its workflow; only a newly approved one continues the work
                raise _Stop("stopped", escalated["reason"])
            decision = None if task_graph.node(graph, "release")["state"] == "completed" else \
                decision_needed(board, task_id, current["attempts"], _recovery(current))
            if decision:
                recovery, outcome, reason = _decision_stop(current, decision, graph, _now())
                update(recovery=recovery)
                raise _Stop(outcome, reason)
            stop = _graph_stop(graph)
            # Every budgeted approval follows through, with or without unattended retry limits (FOLLOW_THROUGH).
            if stop and stop[0] == "review_failed" and settings.get("budget"):
                held_by = follow_through_problem(board, task_id, current["attempts"]) or (
                    "current passing evidence contradicts each of its code findings"
                    if refuted_review(_last_review(board, graph)) else None)
                if held_by is None:
                    follow_through(current, graph)
                    continue  # the budget is checked before the correction starts, like every provider start
                stop = (stop[0], f"{stop[1]} Not continued within the approved budget: {held_by}.")
            if stop:
                raise _Stop(*_gate_reason(current, stop))
            n = _next_node(graph)
            role = NODE_ROLES[n["type"]]
            provider = settings["roles"][role]["provider"]
            current = update(launch=True, phase_provider=provider)
            # A follow-through graph reuses node ids: only this graph's attempts are its nodes' earlier attempts.
            phase_attempts = current["attempts"][current.get("segment_start") or 0:]
            # An exact amended execution approval permits retrying its interrupted correction once.
            # Keep the recorded attempt for accounting and retain every later attempt in the duplicate guard.
            boundary = (current.get("restored_scope_save") or {}).get("retry_after_run")
            if boundary != (current.get("decision_resolution") or {}).get("run_id"):
                boundary = None
            resumed = current.get("recovery_resume") or {}
            if resumed.get("retry_after_run") and resumed["retry_after_run"] == resumed.get("run_id"):
                boundary = resumed["retry_after_run"]
            if boundary:
                for index, attempt in enumerate(phase_attempts):
                    if attempt["run_id"] == boundary and attempt["node"] == n["id"]:
                        phase_attempts = phase_attempts[index + 1:]
                        break
            earlier = [a["state"] for a in phase_attempts
                       if a["node"] == n["id"] and a["state"] != "not_launched"]
            # Only a phase whose every earlier attempt provably ended without a usable result may run again.
            if earlier and not (limits and all(state in RETRYABLE_ATTEMPTS for state in earlier)):
                raise _Stop("recovery_required", f"{n['id']} already had an attempt in this workflow; it is never "
                                                 "relaunched")
            diagnosis = ""
            if evidence and n["type"] == "correct":
                # Objectively testable claims were verified when the review was applied: a correction answers only
                # what current executable evidence does not contradict, and none is spent when that is nothing.
                refuted = refuted_review(_last_review(board, graph))
                if refuted:
                    reason = ("The independent review's only code findings are claims Harmony's current passing "
                              "evidence on the reviewed checkout contradicts: "
                              + "; ".join(f"{f['criterion']}: {f['summary'][:200]} ({c['why'][:300]})"
                                          for f, c in refuted)
                              + ". No correction was spent on them; decide whether the review or the evidence stands.")
                    update(recovery=_recovery_event(current, CLAIM_REFUTED, reason, _now(),
                                                    classification=task_recovery.CODE_DEFECT, node=n["id"]))
                    raise _Stop("review_failed", reason)
                progress = finding_progress(board, task_id, current["attempts"], _recovery(current)["events"])
                if progress and progress.get("stop"):  # diagnosed instead of spending the rest of the budget on it
                    update(recovery=_recovery_event(current, NO_PROGRESS, progress["stop"], _now()))
                    raise _Stop("review_failed", progress["stop"])
                if progress:  # the checkout changed but the finding did not: the next correction is targeted
                    diagnosis = progress["diagnose"]
                    if not any(e.get("kind") == DIAGNOSIS and e.get("run_id") == progress["run_id"]
                               for e in _recovery(current)["events"]):
                        current = update(recovery=_recovery_event(current, DIAGNOSIS, diagnosis.strip(), _now(),
                                                                  run_id=progress["run_id"], node=n["id"]))
            # A local activation that began before this worker existed finishes first: no provider writes under it.
            with delivery_lock(board.workflow, wait=True):
                pass
            # Before every provider start: the canonical ticket, the current configuration and consent, the graph
            # and the recorder's live runs, never the claim's snapshot alone.
            present = config()
            problems, ticket = preflight(board, present, task_id, current, task_activity(live(), task_id), probe)
            if problems:
                if project_settings.managed_problem(board, task_id):
                    update(project_pause=True)
                raise _Stop("stopped", f"{n['id']} was not started: " + "; ".join(problems))
            if settings.get("budget"):
                # Every run of the approval chain (carry_usage): a new workflow continuing it, on this graph or after
                # it, and a follow-through past this graph's rounds never start the budget afresh.
                used = _account_budget(ledger_store.load(), current, runs_dir)
                current = update(recovery={**copy.deepcopy(_recovery(current)), "usage": used})
                spent = task_recovery.budget_problem(effective_budget(current), used)
                if spent:
                    reason = (f"{n['id']} was not started: {spent}. Budget limits govern phase admission, not hard "
                              "runtime termination; a phase admitted within budget may finish over the limit. "
                              "Decide whether to approve a new budget; nothing "
                              "further runs under this approval.")
                    update(recovery=_recovery_event(current, "escalation", reason, _now(), classification="budget"))
                    raise _Stop("stopped", reason)
            if present.get("branches"):  # opt-in; the provider runs only on this task's own branch
                from harmony import task_branches
                refused = task_branches.ensure(board, present, task_id, live=live(), actor="execution-worker",
                                               now=_now(), workflow_id=workflow_id)
                refused = refused or task_branches.runtime_problem(board, present["branches"], PACKAGE, task_id=task_id)
                if refused:
                    if not current.get("attempts"):
                        attested = task_branches.prelaunch(
                            board, present, task_id, PACKAGE, attested_plan(current, ticket),
                            workflow_id, validated=evidence, ticket=ticket)
                        attested["problems"] = list(dict.fromkeys([refused, *attested["problems"]]))
                        update(prelaunch={**attested, "at": _now()})
                    raise _Stop("stopped", f"{n['id']} was not started: {refused}")
            evidence_note = ""
            if evidence:
                from harmony import task_evidence
                # A plan still naming proof tests the implementation is to create is derived again at every phase
                # boundary, so once they exist they are identified from their source before any review relies on them.
                if not (current.get("evidence_plan") and not current["evidence_plan"]["gaps"]
                        and current["evidence_plan"].get("freshness_version") == 1
                        and not task_evidence.plan_outdated(current["evidence_plan"], settings)
                        and not task_evidence.still_to_create(current["evidence_plan"])):
                    plan = task_evidence.derive(ticket, settings, board.project_root)
                    current = update(evidence_plan=plan)
                    if plan["gaps"]:
                        reason = "Validation evidence cannot be collected: " + "; ".join(plan["gaps"])
                        if present.get("branches") and not current.get("attempts"):
                            attested = task_branches.prelaunch(board, present, task_id, PACKAGE, plan,
                                                               workflow_id, validated=True, ticket=ticket)
                            update(prelaunch={**attested, "at": _now()})
                        update(recovery=_recovery_event(current, "escalation", reason, _now()))
                        raise _Stop("stopped", f"{n['id']} was not started: {reason}")
                if n["type"] == "review":
                    defects = collect_evidence(current, n["id"])
                    current = update(launch=True)
                    if defects:
                        # A defect the suite already shows goes back to correction; no reviewer is spent on it.
                        run_id = f"{workflow_id}-{n['id']}-validate-{secrets.token_hex(4)}"
                        update(launch=True, attempts=current["attempts"] + [{
                            "node": n["id"], "role": "validator", "task_id": key, "run_id": run_id,
                            "provider": "local", "model": None, "argv": [], "stream": None, "state": "prepared",
                            "at": _stamp(), "invoked_at": None,
                            "fingerprint": task_evidence.FINGERPRINT(Path(board.project_root)),
                            "runtime_identity": task_evidence.RUNTIME(Path(board.project_root), settings)}])
                        gstore.transition(key, "start", n["id"])
                        ref = task_evidence.write_failure(board, task_id, run_id, defects["failed"], _now())
                        graph = gstore.transition(key, "complete", n["id"], run_ids=[run_id], evidence=[ref],
                                                  outcome="fail")
                        update(attempt={"state": "recorded"}, graph_revision=graph["revision"])
                        continue
                evidence_note = task_evidence.prompt_note(role, current["evidence_plan"], known_evidence(),
                                                          board.project_root, settings)
                evidence_note += diagnosis
            if present.get("branches") and (current.get("prelaunch") or {"problems": [None]})["problems"]:
                # Once per workflow, before its first model phase: what that phase runs on, durable in the ledger.
                from harmony import task_branches
                attested = task_branches.prelaunch(board, present, task_id, PACKAGE, attested_plan(current, ticket),
                                                   workflow_id, validated=evidence, ticket=ticket)
                current = update(prelaunch={**attested, "at": _now()})
                if attested["problems"]:
                    raise _Stop("stopped", f"{n['id']} was not started: " + "; ".join(attested["problems"]))
            readiness = None
            if settings.get("worker_readiness") == 1:
                from harmony import worker_readiness
                readiness = {"command": worker_readiness_command(),
                             "spec": worker_readiness.spec_for(board, task_id, settings, ticket)}
                checked = WORKER_PROBE(board, role, settings, readiness["spec"])
                current = update(environment_readiness={**checked, "at": _now(), "role": role})
                if checked.get("ok") is not True:
                    reason = "Execution environment is not ready: " + "; ".join(
                        c.get("detail", c["id"]) for c in checked.get("checks", []) if c["state"] == "problem")
                    update(recovery=_recovery_event(current, "escalation", reason, _now(), classification=task_recovery.RUNTIME,
                                                   boundary="worker_readiness", role=role))
                    raise _Stop("stopped", reason)
            argv = build_invocation(role, settings)
            run_id = f"{workflow_id}-{n['id']}-{secrets.token_hex(4)}"
            if any((Path(runs_dir) / f"{run_id}{suffix}").exists() for suffix in (".json", ".stream.jsonl")):
                raise _Stop("stopped", f"run id {run_id} already exists in the runs directory; nothing was launched")
            reviewed = {}
            if (evidence or settings.get("delivery")) and role == "reviewer":
                # what this review judged: an unchanged repeat is recognised, and a served proof binds to it
                from harmony import task_evidence
                reviewed = {"fingerprint": task_evidence.FINGERPRINT(Path(board.project_root))}
                if settings.get("delivery"):  # a served file in the reviewed change needs its served result proved
                    reviewed["served_change"] = task_evidence.served_change(board, task_id)
            prompt, context = _phase_prompt(board, task_id, role, ticket, graph, settings, current, present,
                                            evidence_note, provider, history=ledger_store.load().get("history"),
                                            reviewed=reviewed)
            # The attempt is durable before anything can launch it.
            update(launch=True, attempts=current["attempts"] + [{
                "node": n["id"], "role": role, "task_id": key, "run_id": run_id, "provider": provider,
                "model": settings["roles"][role]["model"], "argv": recorder.redact_argv(argv),
                "stream": str(Path(runs_dir) / f"{run_id}.stream.jsonl"), "state": "prepared", "at": _stamp(),
                "invoked_at": None, **reviewed, "context": context,
                **({"worker_readiness": readiness} if readiness else {})}])
            try:
                graph = gstore.transition(key, "start", n["id"], model=settings["roles"][role]["model"])
            except task_graph.Refused as exc:
                update(attempt={"state": "not_launched"})
                raise _Stop("stopped", f"{n['id']} was not started: {exc}") from None
            try:
                # The launch commit: once "invoking" is durable, cancellation cannot retract this phase.
                attempt = update(attempt={"state": "invoking", "invoked_at": _stamp()}, launch=True,
                                 phase_provider=provider, graph_revision=graph["revision"])["attempts"][-1]
            except _Stop as stop:
                if stop.outcome == "lost":
                    raise
                graph = gstore.transition(key, "fail", n["id"], reason=f"{run_id}: not launched ({stop.reason})")
                update(attempt={"state": "not_launched"}, graph_revision=graph["revision"])
                raise
            log = board.workflow / "executions" / f"{task_id}.{workflow_id}.log"
            if present.get("branches"):
                # A missing note only holds the automatic checkpoint for a human; it never stops the work.
                with contextlib.suppress(store.StoreError, OSError):
                    task_branches.begin_phase(board, task_id, role=role, node=n["id"], workflow_id=workflow_id)
            # Each shell command's output, copied to a log while it runs, so `nlh follow` shows it live.
            from harmony import command_tee
            live_output = command_tee.environment(provider, command_log(board.workflow, task_id, run_id),
                                                  board.workflow / "bin")
            phase_checks = contextlib.nullcontext(({}, {}, []))
            # Whichever provider's commands reach the tee (Claude's prefix, Codex's zsh hook), its validation run
            # can be collected by this coordinator.
            if (evidence and role in ("writer", "correction") and command_tee.LOG_ENV in live_output
                    and current.get("evidence_plan")):
                phase_checks = task_evidence.phase_validation(
                    board, task_id, workflow_id, run_id, current["evidence_plan"], settings, known_evidence(),
                    lock_fd=held.fileno())
            with phase_checks as (validation_env, phase_results, phase_executed):
                code = invoke({"task_id": key, "role": role, "run_id": run_id, "runs_dir": runs_dir, "argv": argv,
                               "environment": {**invocation_environment(settings), **live_output, **validation_env,
                                               **({worker_readiness.ENV: json.dumps(readiness["spec"])} if readiness else {}),
                                               "HARMONY_READINESS_IMPORTS": "0",
                                               "HARMONY_ORCHESTRATION_QUEUE": str(board.workflow / "execution-queue" / "queue.json"),
                                               **({"HARMONY_SCOPED_EXECUTION": json.dumps(settings["scoped_execution"])}
                                                  if settings.get("scoped_execution") else {})},
                               "prompt": prompt, "project_root": board.project_root, "log": log,
                               "lock_fd": held.fileno()})
            if phase_results:
                with ledger_store.locked():
                    ledger = ledger_store.load()
                    active = ledger.get("active") or {}
                    if active.get("workflow_id") == workflow_id and (active.get("owner") or {}).get("token") == token:
                        ledger["validation_evidence"] = {**(ledger.get("validation_evidence") or {}), **phase_results}
                        ledger_store.write(ledger)
            # The invoker's own exit code is durable before any record is judged, so a later reconcile holds every
            # record (including one rewritten afterwards) to it.
            # A check the coordinator ran at a writing phase's request can prove the checkout it leaves.
            after = {"checkout_after": task_evidence.FINGERPRINT(Path(board.project_root))} \
                if evidence and role in ("writer", "correction") else {}
            if phase_executed:
                after["coordinator_checks"] = phase_executed
            attempt = update(attempt={"exit_code": code, "returned_at": _stamp(), **after})["attempts"][-1]
            if evidence and role == "reviewer":
                with contextlib.suppress(store.StoreError, OSError, ValueError):  # a count, never a reason to stop
                    record_reviewer_runs(attempt, n["id"])
            if present.get("branches"):
                with contextlib.suppress(store.StoreError, OSError):
                    task_branches.end_phase(board, task_id)
            kind, why = check_record(_read_record(runs_dir, run_id), attempt, runs_dir, code)
            verify = claim_verifier(board, current, attempt, ticket, known_evidence)
            result = _apply_result(board, gstore, key, attempt, kind, why, runs_dir, validation=evidence,
                                   verify=verify)
            current = update(attempt=_recorded(result), graph_revision=result["graph"]["revision"])
            if result.get("environment_failure"):
                current = update(recovery=_recovery_event(current, "escalation", result["environment_failure"], _now(),
                    classification=task_recovery.RUNTIME, boundary="worker_readiness", role=role, run_id=run_id))
            if cancel_barrier(board, task_id, ledger_store.load()):
                raise _Stop("stopped", "Managed execution interrupted; resume explicitly")
            if kind == "success" and role in ("writer", "correction"):
                diagnosis = _writer_diagnosis(current["attempts"][-1], runs_dir)
                if diagnosis:
                    reason = diagnosis["reason"] + " Decision needed: " + diagnosis["decision_needed"]
                    update(recovery=_recovery_event(current, "decision", reason, _now(), run_id=run_id, diagnosis=diagnosis))
                    raise _Stop("stopped", reason)
            if kind == "success" and role in ("writer", "correction") and not is_legacy_claim(current):
                from harmony import phase_context
                phase_context.refresh_completed(board, task_id, current["attempts"][-1], runs_dir)
            if result["stop"]:
                outcome, why = result["stop"]
                if not (limits and outcome in TRANSIENT_OUTCOMES):
                    raise _Stop(outcome, why)
                failure = _provider_failure(runs_dir, current["attempts"][-1])
                detail = {"classification": failure["class"], "node": n["id"], "run_id": run_id}
                if not failure["retryable"]:
                    why = f"Not retried: {failure['why']}: {why}. Restore access, then decide whether to continue."
                    update(recovery=_recovery_event(current, "escalation", why, _now(), **detail))
                    raise _Stop(outcome, why)
                used = _recovery(current)["recovery_retries"]
                if used >= limits["recovery_retries"]:
                    why = f"Recovery limit reached ({used} of {limits['recovery_retries']} retries used): {why}"
                    update(recovery=_recovery_event(current, "escalation", why, _now(), **detail))
                    raise _Stop(outcome, why)
                update(recovery=_recovery_event(current, "worker_retry", why, _now(), spend="recovery_retries",
                                                **detail))
                _backoff(used + 1, board.workflow / "execution-queue" / "queue.json")
    except _Stop as stop:
        if stop.outcome != "lost":
            end(stop.outcome, stop.reason)
        return stop.outcome
    except (task_graph.Refused, store.StoreError, OSError, ValueError, KeyError) as exc:
        end("recovery_required", f"{type(exc).__name__}: {getattr(exc, 'message', exc)}")
        return "recovery_required"


def claim_verifier(board, active: dict, attempt: dict, ticket: dict | None, known):
    """findings -> task_evidence.verify_claims for a review attempt, or None when its claim collects no evidence
    (evidence_enabled: no unattended limits, budget or declared created proof) or has no evidence plan. The worker and crash
    reconciliation verify a review's objectively testable claims the same way, against the evidence (`known`, a callable returning it) on the checkout it judged (the attempt's own
    `fingerprint` and `served_change`), so no settled path spends a correction on an evidence gap or a false claim."""
    settings = store._dict(active.get("settings"))
    if not (evidence_enabled(active) and attempt.get("role") == "reviewer" and active.get("evidence_plan")):
        return None
    from harmony import task_evidence
    served = bool(settings.get("delivery")) and (task_evidence.own_ui_change(ticket or {})
                                                 or bool(attempt.get("served_change")))
    plan, judged = active["evidence_plan"], attempt.get("fingerprint")
    runtime = task_evidence.RUNTIME(Path(board.project_root), settings)
    # A runtime that cannot be identified proves no pass current (prompt_note): nothing is refuted then.
    return lambda findings: task_evidence.verify_claims(
        findings, plan, known(), judged if runtime is not None else None, served=served, runtime=runtime, project_root=board.project_root, settings=settings)


def _writer_diagnosis(attempt: dict, runs_dir: Path) -> dict | None:
    if attempt.get("role") not in ("writer", "correction") or attempt.get("state") != "recorded":
        return None
    return task_recovery.worker_diagnosis(final_text(runs_dir / f"{attempt['run_id']}.stream.jsonl"))


def _settle_writer_decision(active: dict, attempt: dict, runs_dir: Path, now: str) -> str | None:
    diagnosis = _writer_diagnosis(attempt, runs_dir)
    if not diagnosis or any(e.get("kind") == "decision" and e.get("run_id") == attempt["run_id"]
                            for e in _recovery(active)["events"]):
        return None
    reason = diagnosis["reason"] + " Decision needed: " + diagnosis["decision_needed"]
    active["recovery"] = _recovery_event(active, "decision", reason, now, run_id=attempt["run_id"], diagnosis=diagnosis)
    return reason


def _settle_attempt(board, gstore, key: str, active: dict, attempt: dict, runs_dir: Path,
                    known: dict | None = None) -> tuple[str, str]:
    """Settle reconcile's in-flight attempt from its own evidence: the workflow outcome.

    The attempt and the ledger change only after the graph was read (and written)
    successfully; a missing or partial graph raises GraphUnavailable first. A review's claims are verified
    against the ledger's evidence (`known`) exactly as the worker would have (claim_verifier).
    """
    record = _read_record(runs_dir, attempt["run_id"])
    reserved = any((Path(runs_dir) / f"{attempt['run_id']}{s}").exists() for s in (".json", ".stream.jsonl"))
    if attempt["state"] == "prepared" or (attempt["state"] == "invoking" and "exit_code" not in attempt
                                          and record is None and not reserved):
        # Never invoked, or the worker was lost before the recorder (which holds this lock while it lives)
        # reserved the run: nothing was launched. A return the worker saw without a record stays uncertain.
        graph, n = _attempt_node(gstore, key, attempt["node"])
        if n["state"] == "running":
            graph = gstore.transition(key, "fail", n["id"],
                                      reason=f"{attempt['run_id']}: the worker ended before launching it")
        attempt["state"] = "not_launched"
        active["graph_revision"] = graph["revision"]
        return ("stopped", f"{WORKER_ENDED} before launching {attempt['node']}; nothing was launched")
    # Unknown (None) when the worker was lost before the invoker returned; then only the existing record rules apply.
    kind, why = check_record(record, attempt, runs_dir, attempt.get("exit_code"))
    ticket = None
    with contextlib.suppress(store.StoreError, OSError, ValueError):
        ticket = board.read_ticket(int(key))
    verify = claim_verifier(board, active, attempt, ticket, lambda: known or {})
    result = _apply_result(board, gstore, key, attempt, kind, why, runs_dir, validation=evidence_enabled(active),
                           verify=verify)
    attempt.update(_recorded(result))
    if result.get("environment_failure"):
        active["recovery"] = _recovery_event(active, "escalation", result["environment_failure"], _now(),
            classification=task_recovery.RUNTIME, boundary="worker_readiness", role=attempt.get("role"), run_id=attempt["run_id"])
    active["graph_revision"] = result["graph"]["revision"]
    if kind == "success" and (reason := _settle_writer_decision(active, attempt, runs_dir, _now())):
        return "stopped", reason
    if not result["stop"] and task_graph.node(result["graph"], "release")["state"] != "completed":
        # Reconciliation routes a recorded scope or permission question exactly as the worker would have.
        decision = decision_needed(board, int(key), active["attempts"], _recovery(active))
        if decision:
            active["recovery"], outcome, reason = _decision_stop(active, decision, result["graph"], _now())
            return outcome, reason
    return result["stop"] or _graph_stop(result["graph"]) or (
        "stopped", f"{WORKER_ENDED} after {attempt['node']}; its recorded result was applied and the "
                   "remaining phases did not run")


def _between_phases(board, task_id: int, active: dict, now: str, runs_dir: Path) -> tuple[str, str]:
    """The outcome of a worker lost after its last attempt was settled and before the next phase began.

    A review it already recorded is routed exactly as the worker would have routed it: a scope or permission
    question becomes the durable hold (and, on an exhausted graph, the decision blocker) before anything else, so
    the old consent can never resume past it, whatever rounds are left."""
    graph, _ = _load_graph(board, task_id)
    if isinstance(graph, dict) and task_graph.node(graph, "release")["state"] != "completed":
        attempts = [a for a in active.get("attempts") or [] if isinstance(a, dict)]
        if attempts and (reason := _settle_writer_decision(active, attempts[-1], runs_dir, now)):
            return "stopped", reason
        decision = decision_needed(board, task_id, attempts, _recovery(active))
        if decision:
            active["recovery"], outcome, reason = _decision_stop(active, decision, graph, now)
            return outcome, reason
    return ("stopped", WORKER_ENDED + " between phases; no further phase was started")


def reconcile(board, task_id: object, runs_dir: Path | None, live=(), now: str | None = None) -> bool:
    """Settle the active workflow from evidence only, once its worker is gone. Never launches anything.

    Safe from polls, reloads and fresh processes, and idempotent. It acts only
    when the task's worker lock is free (no worker or recorder of it alive) and
    the recorder shows no live or uncertain run of the attempt. Then the exact
    in-flight attempt is settled from its own final record (`check_record`) and
    applied to the graph once; with phases left, the workflow is `stopped` and
    stays guarded until a human Start continues it. An attempt never invoked is
    marked not launched. A missing, partial, interrupted or invalid record
    leaves recovery_required: uncertain evidence is never treated as stopped.
    An invalid attempt is re-read on every pass, so corrected genuine evidence
    settles it once; it is always held to the invoker's persisted exit code, so
    a success-shaped record never settles a known nonzero invocation.
    Returns whether the ledger changed.
    """
    task_id = store.parse_task_id(task_id)
    ledger_store = Ledger(board.workflow, task_id)
    if not ledger_store.path.exists():
        return False
    board = board.for_task(task_id)
    activity = {a["run_id"] for a in task_activity(live, task_id)}
    now = now or _now()
    with ledger_store.locked():
        ledger = ledger_store.load()
        changed = _settle(board, task_id, ledger_store, ledger, runs_dir, activity, now)
    # After the ledger lock is released: the ticket sync takes board -> ledger itself, in Start's order.
    if ledger.get("active") is None:
        blocked = _sync_review_blocker(board, task_id, ledger, now)
        return sync_workflow_placement(board, task_id, live, now) or blocked or changed
    return sync_workflow_placement(board, task_id, live, now) or changed


def _settle(board, task_id: int, ledger_store: Ledger, ledger: dict, runs_dir, activity: set, now: str) -> bool:
    """reconcile's ledger section, called under the ledger lock: settles `ledger` in place and writes it.

    Returns whether the ledger changed. It never takes the board lock.
    """
    active = ledger.get("active")
    if not active or not isinstance(active, dict):
        return False  # nothing active, or a malformed record that is kept as is (cancellation stays pending)
    if active.get("pending_graph_transition") and _worker_gone(board.workflow, task_id):
        try:
            _settle_graph_transition(board, task_id, ledger, ledger_store)
        except (ExecutionError, OSError, ValueError, KeyError) as exc:
            active.update(state="recovery_required", reason="Interrupted graph transition: " + str(exc), updated_at=now)
            ledger_store.write(ledger)
            return True
    if active.get("state") == "awaiting_gate":
        _settle_finished_gate(board, task_id, ledger, now)
        if ledger.get("active") is None:
            ledger_store.write(ledger)
            return True
        return False
    if active.get("state") not in ("launching", "active", "recovery_required") or runs_dir is None:
        return False
    if not _worker_gone(board.workflow, task_id):
        return False  # a live worker settles its own attempt
    before = copy.deepcopy(active)
    attempts = active.get("attempts")
    attempt = (attempts or [None])[-1] if isinstance(attempts, list) else "malformed"
    # An invalid attempt is re-read too: only its own genuine, bound final record can settle it, and it is
    # checked against the invoker's persisted exit code when the worker saw one.
    in_flight = isinstance(attempt, dict) and attempt.get("state") in IN_FLIGHT_ATTEMPTS
    gstore, key = _graphs(board), str(task_id)
    unknown = attempt is not None and not in_flight and not (
        isinstance(attempt, dict) and attempt.get("state") in SETTLED_ATTEMPTS
        and isinstance(attempt.get("run_id"), str) and isinstance(attempt.get("node"), str))
    if unknown:
        # A malformed attempt list, entry or state is never read as "nothing runs": it stays guarded.
        outcome = ("recovery_required", "the workflow's last phase attempt is malformed or in an unknown state; "
                                        "it is kept as is and the workflow stays guarded")
    elif active["state"] == "launching" and not active.get("owner"):
        outcome = ("stopped", WORKER_ENDED + " before it took the workflow; nothing was launched")
    elif not in_flight:
        if active["state"] == "recovery_required":
            # Older workers failed while building a combined-amendment review prompt,
            # before reserving a recorder attempt. Recover only this proven boundary.
            if active.get("reason") != "KeyError: 'baseline'" or activity:
                return False
            auth = active.get("authorization") or {}
            request = store._approved_request(board.read_ticket(task_id), auth.get("approval_request_id")) or {}
            amendment = (request.get("execution_offer") or {}).get("validation_amendment") or {}
            graph, error = _load_graph(board, task_id)
            if (amendment.get("source") != "scope_budget" or amendment.get("workflow_id") != active["workflow_id"]
                    or error or not graph or graph.get("revision") != active.get("graph_revision")
                    or graph_problems(graph, active["settings"], active)
                    or [(n["type"], n["id"]) for n in task_graph.ready_nodes(graph)]
                    != [("review", amendment.get("next_node"))]):
                return False
        outcome = _between_phases(board, task_id, active, now, runs_dir)
    elif attempt["run_id"] in activity:
        return False  # its recorder run is live or cannot be established as stopped
    else:
        try:
            outcome = _settle_attempt(board, gstore, key, active, attempt, runs_dir,
                                      known=ledger.get("validation_evidence") or {})
        except GraphUnavailable as exc:
            # The attempt is left exactly as it was; the workflow stays guarded and says why.
            outcome = ("recovery_required", f"{attempt.get('node')} ({attempt.get('run_id')}): {exc.message}")
    outcome = _settled_interruption(active, outcome[0], outcome[1], now, runs_dir)
    outcome = (outcome[0], _account_end_budget(ledger, active, runs_dir, outcome[0], outcome[1]))
    _end(ledger, outcome[0], outcome[1], now)
    after = ledger.get("active")
    if after is not None and {k: v for k, v in after.items() if k != "updated_at"} == \
            {k: v for k, v in before.items() if k != "updated_at"}:
        return False
    ledger_store.write(ledger)
    return True

"""Token-budgeted stage handoffs (#109): each provider phase gets what it needs, said once, within a budget.

The required context of a phase is always delivered in full: the ticket's scope, every acceptance criterion and its
evidence references with their statuses (every stage, the independent reviewer's included), the rules, the
validation the phase may run, every typed review finding (with its live check id), each failed check of a failed
validation with what failed in it and its log, the reviewer's verdict contract, and every notice that context is
missing, unreadable, absent, changed or unmatched (a correction with no review, a review that cannot be matched to
the checkout, evidence a handoff references that is not there). The optional context -- review prose that typed
findings or structured checks already state, the task checkpoint's relevant handoff fields (#74) and the evidence
it adds, the changed files (those the stage's requirements or findings name first) and, for a large change, the
diff hunks they name -- is selected per stage and fitted to that stage's token budget. Whatever does not fit is
clipped or omitted with a pointer to its complete source (evidence file, logs, `nlh task checkpoint get`, the
complete diff), so nothing is lost and everything stays retrievable on demand. Context a prompt already carries
(the validation commands the evidence note lists again, a command's repeated prefix) is said once.

No tokenizer and no model call ever runs to compact context: a prompt's size is estimated from characters, per
provider, and each phase attempt records that estimate next to the unbudgeted baseline prompt's
(`attempt_metrics`). The provider's own input tokens are the measure: `report` pairs the actual input of baseline
and budgeted runs of the same task, stage, model and round, started from the same checkout under the same validation
profile, with their verification outcomes, and `measure` runs the fixed cases (real scratch checkouts with a seeded
defect, suites, evidence and logs) in both modes through each role's own provider invocation for the same pairing,
judged against the seeded expectations (an explicit measurement, never part of a workflow). Both say whether the
25% target is met, not met or still unestablished; `rescore` judges a saved measurement again by the current scorer.
A disabled-by-default experiment: the measured fixed cases did not reach the 25% target, so prompts stay the
unbudgeted ones byte for byte unless `execution.context.budgeted: true` in harmony.json opts in;
HARMONY_CONTEXT_BUDGET=off in the worker's environment forces the baseline even then.

    python3 -m harmony.context_budget cases               # the fixed cases by stage and model: size estimates
    python3 -m harmony.context_budget report --project .  # recorded runs: actual input, paired by mode, outcomes
    python3 -m harmony.context_budget measure --runs-dir DIR [--reviewer codex:gpt-6.1-sol:low] [--correction ...]
    python3 -m harmony.context_budget rescore RESULT.json # a saved measurement, judged again: no model call
    python3 harmony/context_budget.py diff --project .    # the complete change: staged, unstaged and untracked, apart

Read only: this module never writes a checkpoint, ticket, graph or ledger, so #74 revision safety is untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import types
import uuid
from pathlib import Path

KIND = "harmony-context-budget/v1"
ENV = "HARMONY_CONTEXT_BUDGET"
OFF_VALUES = ("off", "0", "false", "no", "baseline")
ROLES = ("writer", "reviewer", "correction")
MODES = ("baseline", "budgeted")
# Optional-context tokens per stage; the required context is never counted against them nor trimmed.
STAGE_BUDGETS = {"writer": 700, "reviewer": 450, "correction": 800}
MAX_BUDGET = 20_000
# Characters per token: a conservative estimate per provider's tokenizer (no tokenizer is loaded).
CHARS_PER_TOKEN = {"claude": 3.5, "codex": 4.0}
DEFAULT_CHARS_PER_TOKEN = 3.5
# What each stage selects from the checkpoint handoff, most relevant first. The independent reviewer gets none of
# it: the handoff is the writer's own account, and the review judges the change against the ticket, not that account.
CHECKPOINT_FIELDS = {
    "writer": ("phase", "decisions", "invariants", "plan", "relevant_files", "open_questions", "next_action"),
    "reviewer": (),
    "correction": ("decisions", "invariants", "review_findings", "relevant_files"),
}
MAX_CHANGED = 10
MAX_LOGS = 10  # past this, a review's log paths are pointed to in its evidence file, which keeps every one
MIN_CLIP = 160  # below this many characters a clipped excerpt is noise: point to the source instead
# Typed findings carry the specifics (the reviewer must list every finding); the prose around them is clipped to this.
SUMMARY_WITH_FINDINGS = 160
# What failed in each check is required: its first failing tests and the lead of its reason; its log has every one.
MAX_FAILING = 3
FAILURE_WHY = 160
LOG_REF_RE = re.compile(r"[\w./~-]+\.(?:log|jsonl|json|txt)\b")


def enabled(config: dict | None) -> bool:
    """A disabled-by-default experiment: budgeted only when the project's harmony.json opts in
    (`execution.context.budgeted: true`), and never when the environment asks for the unbudgeted baseline. The
    measured fixed cases did not reach the 25% target (docs/workflow.md), so nothing enables it automatically."""
    if os.environ.get(ENV, "").strip().lower() in OFF_VALUES:
        return False
    return ((config or {}).get("context") or {}).get("budgeted", False) is True


def stage_budget(config: dict | None, role: str) -> int:
    return ((config or {}).get("context") or {}).get("budgets", {}).get(role, STAGE_BUDGETS[role])


def chars_per_token(provider: str | None) -> float:
    return CHARS_PER_TOKEN.get(provider or "", DEFAULT_CHARS_PER_TOKEN)


def estimate_tokens(text: str, provider: str | None = None) -> int:
    return math.ceil(len(text or "") / chars_per_token(provider))


def clip(text: str, limit: int, pointer: str | None) -> tuple[str, bool]:
    """`text` within `limit` characters, cut at a line or word boundary; a cut names where the rest is."""
    text = text or ""
    if len(text) <= limit:
        return text, False
    cut = text[:max(limit, 0)]
    boundary = max(cut.rfind("\n"), cut.rfind("; "), cut.rfind(". "))
    if boundary > limit // 2:
        cut = cut[:boundary + 1]
    rest = len(text) - len(cut)
    return cut.rstrip() + f" … [{rest} more characters" + (f"; complete text: {pointer}]" if pointer else "]"), True


def log_refs(text: str) -> list[str]:
    """The evidence and log paths a summary names, in order, once each: kept whenever the summary is clipped."""
    out: list[str] = []
    for ref in LOG_REF_RE.findall(text or ""):
        ref = ref.rstrip(".")
        if "/" in ref and ref not in out:
            out.append(ref)
    return out


LEGACY_RUN_RE = re.compile(r"^(\d+-w\d+)-")


def legacy_log_pattern(ref: str | None) -> str | None:
    """Locate workflow logs without guessing which suite produced a legacy log."""
    named = LEGACY_RUN_RE.match(Path(ref).name) if ref else None
    return f"{Path(ref).parent.as_posix()}/{named[1]}-validate-*.log" if named else None


def changed_paths(project_root: Path) -> list[str] | None:
    """Every changed or untracked path of the checkout; None when git cannot say."""
    try:
        done = subprocess.run(["git", "--no-optional-locks", "-C", str(project_root), "status", "--porcelain=v1",
                               "-z", "--untracked-files=all"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return None
    paths, entries = [], done.stdout.split(b"\0")
    skip = False
    for entry in entries:
        if skip:  # a rename's original path follows its new one
            skip = False
            continue
        if len(entry) < 4:
            continue
        paths.append(os.fsdecode(entry[3:]))
        skip = b"R" in entry[:2] or b"C" in entry[:2]
    return sorted(set(paths))


CHANGED = changed_paths  # product seams; tests substitute their own


STAGED_HEADER = "# Staged: the index against HEAD (`git diff --cached`)\n"
UNSTAGED_HEADER = "# Unstaged: the working tree against the index (`git diff`)\n"


def complete_diff(project_root: Path, select=None) -> str | None:
    """The complete change of the checkout, read only: the staged change (the index against HEAD, or against the empty
    tree before a first commit), then the unstaged change (the working tree against the index), then every untracked
    file's whole content. The two are read separately, never as one `git diff HEAD`, which would hide a staged edit
    the working tree reverses; when both exist each is headed so they stay apart. None when git cannot say.
    `select` (the excerpts only) picks which untracked files to read; the complete diff reads every one."""
    root = str(project_root)

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True, timeout=120)
    flags = ("--binary", "--no-color", "--no-ext-diff")
    try:
        staged, unstaged = git("diff", "--cached", *flags), git("diff", *flags)
        untracked = git("ls-files", "--others", "--exclude-standard", "-z")
        if untracked.returncode or staged.returncode or unstaged.returncode:
            return None
        out = [os.fsdecode(part.stdout) for part in (staged, unstaged)]
        if all(out):
            out = [STAGED_HEADER + out[0], UNSTAGED_HEADER + out[1]]
        names = [os.fsdecode(name) for name in filter(None, untracked.stdout.split(b"\0"))]
        for name in (select(names) if select else names):
            # --no-index exits 1 when the files differ, which an untracked file always does
            added = git("diff", "--no-index", *flags, "--", os.devnull, name)
            if added.returncode not in (0, 1):
                return None
            out.append(os.fsdecode(added.stdout))
    except (OSError, subprocess.SubprocessError):
        return None
    return "".join(out)


# How a phase retrieves the complete change on demand (exactly what complete_diff gathers): a plain `git diff` omits
# staged changes and untracked files, and `git diff HEAD` hides a staged edit the working tree reverses. The module
# also runs as a plain script (standard library only) from any root.
DIFF_POINTER = "`git diff --cached` (staged), `git diff` (unstaged) and the untracked files (`git status -uall`)"
DIFF_COMMAND = f"python3 {Path(__file__).resolve()} diff --project ."
DIFF = complete_diff


def _checkpoint_view(board, task_id: int) -> tuple[dict | None, str | None]:
    """The compact checkpoint view (task_checkpoint.compact_context), read only; (None, why) when unreadable."""
    try:
        tc, cstore = board._checkpoints()
        return tc.compact_context(cstore, str(task_id)), None
    except Exception as exc:  # noqa: BLE001 - missing context is reported, never fatal to the phase
        return None, f"{type(exc).__name__}: {getattr(exc, 'message', exc)}"


def _statuses(view: dict | None) -> dict[str, str]:
    """Each evidence reference's status as the checkpoint view reports it (task_checkpoint.evidence_status):
    present, missing or not-a-path. Contents are never read."""
    return {e["ref"]: str(e.get("status") or "unknown") for e in (view or {}).get("evidence") or []
            if isinstance(e, dict) and isinstance(e.get("ref"), str)}


def _evidence_refs(view: dict | None, ticket: dict | None) -> tuple[list[str], list[str]]:
    """(the ticket's own evidence references, those only the checkpoint handoff adds). They are kept apart: the
    ticket's reach every stage, the independent reviewer's included; the handoff's are the writer's account."""
    handoff = [r for r in ((view or {}).get("handoff") or {}).get("evidence_refs") or [] if isinstance(r, str)]
    if isinstance((ticket or {}).get("evidence_refs"), list):
        own = [r for r in ticket["evidence_refs"] if isinstance(r, str)]
    else:  # the view merges the ticket's references with the handoff's: the ticket's are the rest
        own = [r for r in _statuses(view) if r not in handoff]
    own = list(dict.fromkeys(own))
    return own, [r for r in dict.fromkeys(handoff) if r not in own]


def _ref_status(ref: str, status: str | None) -> str:
    """One reference with what its status means. A not-a-path reference (a PR, a commit, a note) is a reference to
    use as such, never a missing file; only a missing path is unavailable."""
    return ref + {"present": "", "not-a-path": " (not a file path)",
                  "missing": " (missing; do not rely on it)"}.get(status or "", " (status unknown)")


def _ticket_evidence(view: dict | None, ticket: dict | None) -> str:
    """The ticket's evidence references with their statuses: required context of every stage, never budgeted nor
    capped. Every one is named, each once: the reviewer has no other way to them."""
    own, _ = _evidence_refs(view, ticket)
    statuses = _statuses(view)
    return ("Ticket evidence: " + ", ".join(_ref_status(r, statuses.get(r)) for r in own) + ".\n") if own else ""


def _evidence_parts(view: dict, ticket: dict | None = None) -> tuple[str, str]:
    """(the required notice of every evidence reference the checkpoint handoff adds that is missing, the optional
    list of the others: present files and references that are not paths). The ticket's own are _ticket_evidence."""
    _, refs = _evidence_refs(view, ticket)
    statuses = _statuses(view)
    absent = [f"{r} ({statuses.get(r) or 'unknown'})" for r in refs
              if statuses.get(r) not in ("present", "not-a-path")]
    usable = [_ref_status(r, statuses.get(r)) for r in refs if statuses.get(r) in ("present", "not-a-path")]
    notice = ("Handoff evidence not available (do not rely on it): " + ", ".join(absent) + ".\n") if absent else ""
    return notice, ("Handoff evidence: " + ", ".join(usable) + "\n") if usable else ""


def _checkpoint_parts(role: str, view: dict | None, why: str | None, command: str,
                      ticket: dict | None = None) -> tuple[str, str]:
    """(the required notice about the checkpoint, its optional handoff fields). An unreadable or absent checkpoint,
    handoff fields changed since it was written and evidence references that are missing are always said; the fields
    and the handoff's usable evidence references are optional."""
    if view is None:  # its retrieval command closes every handoff that reads a checkpoint: said once there
        return f"Task checkpoint: unreadable ({why}); it is left as is.\n", ""
    checkpoint, handoff = view.get("checkpoint"), view.get("handoff") or {}
    missing, present = _evidence_parts(view, ticket)
    if checkpoint is None:
        return ("Task checkpoint: none is recorded for this task yet; there is no earlier handoff.\n" + missing,
                present)
    lines = []
    for key in CHECKPOINT_FIELDS[role]:
        value = handoff.get(key)
        if not value:
            continue
        if key == "review_findings":
            value = [f"{f.get('id')}: {f.get('summary', '')} -> {f.get('resolution') or 'unresolved'}" for f in value]
        lines.append(f"- {key.replace('_', ' ')}: " + ("; ".join(value) if isinstance(value, list) else str(value)))
    stale = view.get("stale_since_handoff") or []
    notice = (f"Task checkpoint (revision {checkpoint.get('revision')}): changed since this handoff was written: "
              f"{', '.join(stale)}; the ticket and graph win over it.\n") if stale else ""
    fields = (f"Task checkpoint handoff (revision {checkpoint.get('revision')}"
              + ("" if stale else "; the ticket and graph win over it") + "):\n"
              + "\n".join(lines) + "\n") if lines else ""
    return notice + missing, fields + present


TERM_RE = re.compile(r"[A-Za-z_][\w./-]*")
MIN_TERM = 4


def relevance_terms(texts: list[str]) -> set[str]:
    """The paths and identifiers a stage's requirements or findings name (`a/b.py`, `b.py`, `clip_summary`,
    `LiveInspectTiming`): what makes a changed file or diff hunk relevant to that stage. Plain words are not terms."""
    terms: set[str] = set()
    for text in texts:
        for word in TERM_RE.findall(str(text or "")):
            word = word.strip("./-")
            if len(word) < MIN_TERM or not ("/" in word or "_" in word or "." in word
                                            or re.search(r"[a-z][A-Z]", word)):
                continue
            terms.add(word)
            if "/" in word:
                terms.add(word.rsplit("/", 1)[1])
            for part in re.split(r"[./]", word):  # `summary.py` names `summary`; `a.b.c` names `c`
                if "_" in part and len(part) >= MIN_TERM:
                    terms.add(part)
    return {t for t in terms if len(t) >= MIN_TERM}


def path_relevant(path: str, terms: set[str]) -> bool:
    return path in terms or path.rsplit("/", 1)[-1] in terms


def by_relevance(paths: list[str], terms: set[str]) -> list[str]:
    """The paths the stage's requirements or findings name first, then the rest, each group in its own order."""
    return [p for p in paths if path_relevant(p, terms)] + [p for p in paths if not path_relevant(p, terms)]


def _changed_section(paths: list[str], terms: set[str] | None = None) -> str:
    """The first changed paths, those the stage's requirements or findings name first, each directory said once:
    `dir/: a.py, b.py; other/: c.py`. A large change cannot push the relevant file out of the list."""
    if not paths:
        return "Changed files: none in the working tree.\n"
    shown = by_relevance(paths, terms or set())[:MAX_CHANGED]
    more = len(paths) - len(shown)
    groups: dict[str, list[str]] = {}
    for path in shown:
        folder, _, name = path.rpartition("/")
        groups.setdefault(folder + "/" if folder else "", []).append(name)
    listed = "; ".join((folder + ": " if folder else "") + ", ".join(names) for folder, names in groups.items())
    return (f"Changed files ({len(paths)}): " + listed + (f"; and {more} more (`git status -uall`)" if more else "")
            + "\n")


MAX_HUNK = 900  # one selected hunk's characters at most: its whole text is in the complete diff
MAX_EXCERPTS = 400  # all of a stage's diff excerpts at most, within its budget
CLIP_NOTE = 60  # what a clip's pointer to the rest adds
# A change past either is large: excerpts then select what its requirements or findings name. A smaller change is
# listed whole and its complete diff is one read away, so excerpts would only repeat it.
LARGE_CHANGE_CHARS = 12_000
MAX_UNTRACKED_READ = 40  # untracked files read for excerpts, the relevant first; the complete diff has every one


def diff_hunks(text: str) -> list[tuple[str, str]]:
    """(path, hunk) of every text hunk of a complete diff (complete_diff), in order. A binary patch has none."""
    text = text.replace(STAGED_HEADER, "").replace(UNSTAGED_HEADER, "")
    out = []
    for section in re.split(r"(?m)^(?=diff --git )", text):
        if not section.startswith("diff --git ") or "GIT binary patch" in section:
            continue
        named = re.search(r"(?m)^\+\+\+ b/(.+)$", section) or re.search(r"(?m)^--- a/(.+)$", section)
        path = named[1] if named else section.split("\n", 1)[0].rsplit(" b/", 1)[-1]
        out.extend((path, hunk) for hunk in re.split(r"(?m)^(?=@@ )", section)[1:])
    return out


HUNK_CONTEXT = (2, 1, 0)  # lines kept around each line naming a term, widest that fits first
GAP_NOTE = 48  # what one `… [N lines; the complete diff]` adds at most


def _gap(count: int) -> str:
    return f"… [{count} lines; the complete diff]"


def _hunk_lines(head: str, lines: list[str], keep: list[int]) -> str:
    """A hunk's header and its `keep` lines in order, each run of lines left out said by its count."""
    out, last = [head], -1
    for i in keep:
        if i > last + 1:
            out.append(_gap(i - last - 1))
        out.append(lines[i])
        last = i
    if last < len(lines) - 1:
        out.append(_gap(len(lines) - 1 - last))
    return "\n".join(out)


def _hunk_block(path: str, hunk: str, terms: set[str], limit: int) -> tuple[str, bool]:
    """One hunk within `limit` characters: whole when it fits; else its header and every line naming one of the
    stage's terms, with the most context around them that fits, wherever in the hunk they are. (text, whether every
    line naming a term is in it). A hunk relevant by its path alone is clipped from its start."""
    whole = f"{path} {hunk}".rstrip("\n")
    if len(whole) <= limit:
        return whole, True
    head, *lines = whole.split("\n")
    named = [i for i, line in enumerate(lines) if any(t in line for t in terms)]
    if not named:
        return clip(whole, max(limit - CLIP_NOTE, 0), "the complete diff")[0], True
    for context in HUNK_CONTEXT:
        keep = sorted({j for i in named for j in range(max(i - context, 0), min(i + context + 1, len(lines)))})
        text = _hunk_lines(head, lines, keep)
        if len(text) <= limit:
            return text, True
    keep, size = [], len(head) + GAP_NOTE  # not even the naming lines alone fit: as many as fit, in order
    for i in named:
        add = len(lines[i]) + 1 + (GAP_NOTE if not keep or i > keep[-1] + 1 else 0)
        if size + add <= limit:
            keep.append(i)
            size += add
    return _hunk_lines(head, lines, keep), False


def _excerpts(hunks: list[tuple[str, str]], terms: set[str], room: int) -> tuple[str, int, int]:
    """The hunks the stage's requirements or findings name, most terms first (a hunk of a named file counts one
    more), fitted to `room` characters; a long hunk keeps the lines that name them (`_hunk_block`). (text, hunks
    shown with every line naming a term, hunks relevant). Nothing when none is relevant or none fits."""
    scored = []
    for index, (path, hunk) in enumerate(hunks):
        score = sum(1 for t in terms if t in hunk) + path_relevant(path, terms)
        if score:
            scored.append((-score, index, path, hunk))
    head = "Relevant diff hunks:\n"
    text, shown, room = head, 0, min(room, MAX_EXCERPTS)
    for _, _, path, hunk in sorted(scored):
        block, whole = _hunk_block(path, hunk, terms, MAX_HUNK)
        if len(text) + len(block) + 1 > room:
            if len(text) == len(head) and room - len(text) - 1 >= MIN_CLIP:  # the most relevant, fitted to the room
                block, whole = _hunk_block(path, hunk, terms, room - len(text) - 1)
                text += block + "\n"
                shown += whole
            break
        text += block + "\n"
        shown += whole
    return (text if len(text) > len(head) else ""), shown, len(scored)


def stage_terms(role: str, ticket: dict | None, review: dict | None, view: dict | None) -> set[str]:
    """What makes changed context relevant to a stage: the reviewer's requirements (scope and every criterion); a
    correction's findings, each with the criterion it names, a failed validation's checks and failing tests, and
    the handoff's relevant files."""
    ticket = ticket or {}
    criteria = [str(c) for c in ticket.get("acceptance_criteria") or []]
    scope = ticket.get("scope") if isinstance(ticket.get("scope"), dict) else {}
    if role == "reviewer":
        return relevance_terms([str(scope.get("summary") or ""), *map(str, scope.get("in_scope") or []), *criteria])
    review = review or {}
    texts = [f.get("summary", "") + " " + str(f.get("check") or "") for f in review.get("findings") or []]
    for finding in review.get("findings") or []:
        named = re.fullmatch(r"AC(\d+)", str(finding.get("criterion") or ""))
        if named and 0 < int(named[1]) <= len(criteria):
            texts.append(criteria[int(named[1]) - 1])
    for failure in review.get("failures") or []:
        texts += [str(failure.get("id") or ""), *map(str, failure.get("failing") or [])]
    texts += [str(c) for c in review.get("checks") or []]
    if not review.get("findings") and not review.get("failures"):
        texts.append(str(review.get("summary") or ""))  # the prose is then the only statement of the problem
    texts += [str(p) for p in ((view or {}).get("handoff") or {}).get("relevant_files") or []]
    return relevance_terms(texts)


def _sources(ref: str | None, logs: list[str], rest: str | None = None) -> str:
    """Where a review's complete text and output are: its evidence file and its logs. A long list of logs is bounded
    by the evidence file, which keeps every one (task_evidence.write_failure's `logs`), or by `rest` where an older
    record lists none (legacy_log_pattern)."""
    shown = logs[:MAX_LOGS]
    more = len(logs) - len(shown)
    text = ", ".join(([ref] if ref else []) + shown)
    if more:
        text += f", and {more} more logs" + (f": `{rest}`" if rest else f" listed in {ref}" if ref else "")
    return text


def failed_checks(review: dict) -> str:
    """A failed validation's required statement: each failed check, what failed in it (its failing tests, or the
    lead of its reason) and its log. Bounded per check; the log holds the rest. Empty for an independent review."""
    failures = [f for f in review.get("failures") or [] if isinstance(f, dict) and f.get("id")]
    if not failures:
        return ("Failed checks: " + ", ".join(review["checks"]) + ". ") if review.get("checks") else ""
    lines = []
    for failure in failures:
        failing = [t for t in failure.get("failing") or [] if isinstance(t, str)]
        why = str(failure.get("why") or "failed")
        if failing:  # the failing tests say what failed; the reason's first clause says how many (e.g. its counts)
            what = clip(why.split(";")[0], FAILURE_WHY // 2, None)[0] + ": " + ", ".join(failing[:MAX_FAILING]) \
                + (", and more in its log" if len(failing) > MAX_FAILING else "")
        else:
            what = clip(why, FAILURE_WHY, None)[0]
        lines.append(f"- {failure['id']}: {what}" + (f" (log {failure['log']})" if failure.get("log") else ""))
    return "Failed checks:\n" + "\n".join(lines) + "\n"


def stage_handoff(board, task_id: int, role: str, *, config: dict | None, provider: str | None,
                  previous_review: dict | None = None, reviewed_fingerprint: str | None = None,
                  current_fingerprint: str | None = None, changed=None, ticket: dict | None = None,
                  diff=None, checkpoint: bool = True) -> dict:
    """The optional context for one phase, fitted to its budget, and what was trimmed. Read only.

    `checkpoint=False`: the checkpoint handoff and the ticket's evidence references are left to the default phase
    context (phase_context.build), which every prompt carries; the handoff then adds only what it alone selects.

    Returns {"note": text appended to the prompt, "review_summary": the correction's summary (or None), "budget",
    "trimmed", "omitted"}. Required context (the ticket's evidence references with their statuses; each failed check
    with what failed in it and its log; notices of a missing review, missing, unreadable or absent context, missing
    evidence references, a changed checkout or one that cannot be matched to the review) and the pointers to complete
    sources are always given and never budgeted. Optional context is taken in priority order within the stage's
    budget: review prose that typed findings or per-check failures already state, the checkpoint's handoff fields and
    usable evidence references, the changed files (those the stage's requirements or findings name first) and the
    diff hunks they name (`stage_terms`); a large change's relevant hunks are reserved first, the rest after them. What
    does not fit is clipped with a pointer to its source, or replaced by the pointer alone.
    """
    budget = stage_budget(config, role)
    remaining = int(budget * chars_per_token(provider))
    command = f"`nlh --project . task checkpoint get --task-id {task_id} --force --json`"
    trimmed: list[str] = []
    omitted: list[str] = []
    note = ""  # required: never trimmed
    sections: list[tuple[str, str, str]] = []  # optional, in priority order: (name, text, pointer)

    def fit(name: str, text: str, pointer: str, cap: int | None = None) -> str:
        nonlocal remaining
        room = remaining if cap is None else min(cap, remaining)
        if len(text) <= room:
            remaining -= len(text)
            return text
        if room >= MIN_CLIP:
            text, _ = clip(text, room, pointer)
            remaining = max(remaining - len(text), 0)
            trimmed.append(name)
            return text
        omitted.append(name)
        return f"{name.replace('_', ' ').capitalize()}: omitted for this stage's context budget; complete: {pointer}."

    review_summary = None
    review = previous_review if role == "correction" else None
    if role == "correction" and not review:  # nothing to correct against is said, never left to be guessed
        note += ("No review or failed validation could be found for this correction; there are no findings to "
                 "correct against. Check the change against the scope and every acceptance criterion.\n")
    if review:
        summary = str(review.get("summary"))
        ref = review.get("evidence")
        logs = list(dict.fromkeys([*(review.get("logs") or []), *log_refs(summary)]))
        legacy = review.get("source") == "validation" and not review.get("failures")
        pattern = None
        if legacy and not review.get("logs"):
            pattern = legacy_log_pattern(ref)
        if review.get("findings") or review.get("source") == "validation":
            # Typed findings, or a failed validation's structured check ids, are the required statement; the prose
            # around them is optional, bounded by the budget and its own cap, and always points to its sources.
            core = failed_checks(review)
            pointer = _sources(ref, [log for log in logs if log not in core], pattern) or "the review evidence"
            if legacy:
                # Older evidence records what failed only in its prose: all of it is then required, never clipped.
                review_summary = (core + summary + "\nComplete evidence and logs: " + pointer
                                  + (f"; every validation log of that workflow: `{pattern}`" if pattern else "") + ".")
            else:  # the prose repeats the typed findings or per-check failures stated whole
                review_summary = core + fit("review_summary", summary, pointer, SUMMARY_WITH_FINDINGS)
        else:  # a reviewer's prose without typed findings is the only statement of the problem: never clipped
            review_summary = summary
        unnamed = [p for p in logs if p not in review_summary]
        if "review_summary" not in trimmed + omitted and ((ref and ref not in review_summary) or unnamed):
            # A whole summary that does not name its evidence file or every log is followed by them; a clipped or
            # omitted one already points to them all.
            review_summary += " Complete output: " + _sources(ref, unnamed) + "."
        if review.get("missing"):
            named = f" ({ref or 'none'})" if not ref or ref not in review_summary else ""
            note += (f"The review's own evidence is missing or unreadable{named}; "
                     "the summary above is all that is known of its findings.\n")
        # A failed validation is held to its checkout as a review is: a correction resumed after the checkout
        # changed is told its failures may be old, and one whose checkout is unrecorded is told it cannot be matched.
        validation = review.get("source") == "validation"
        if reviewed_fingerprint and current_fingerprint and reviewed_fingerprint != current_fingerprint:
            note += ("The checkout changed since " + ("that failed validation ran; check each failed check"
                                                      if validation else "that review was made; check each finding")
                     + " against the current files before changing anything.\n")
        elif not (reviewed_fingerprint and current_fingerprint):
            unknown = [side for side, value in (("the validated checkout" if validation else "the reviewed checkout",
                                                 reviewed_fingerprint),
                                                ("the current checkout", current_fingerprint)) if not value]
            note += (("That failed validation" if validation else "That review")
                     + f" cannot be matched to this checkout ({' and '.join(unknown)} "
                     f"{'are' if len(unknown) > 1 else 'is'} not recorded); check each "
                     + ("failed check" if validation else "finding") + " against the current files.\n")

    # The ticket's evidence reaches every stage; the checkpoint (the writer's account) only the writer and correction.
    view, why = _checkpoint_view(board, task_id)
    if checkpoint:
        note += _ticket_evidence(view, ticket)
    if CHECKPOINT_FIELDS[role] and checkpoint:
        notice, fields = _checkpoint_parts(role, view, why, command, ticket)
        note += notice
        if fields:
            sections.append(("checkpoint", fields, command))
    hunks = terms = None
    if role in ("reviewer", "correction"):  # the writer makes the change; the others are pointed at all of it
        paths = (changed or CHANGED)(Path(board.project_root))
        terms = stage_terms(role, ticket, review, view if CHECKPOINT_FIELDS[role] else None)
        if paths is None:  # missing context is said, never budgeted away
            note += "Changed files: unknown (git status is unavailable here); inspect the checkout yourself.\n"
        else:
            sections.append(("changed_files", _changed_section(paths, terms), DIFF_POINTER))
            if paths:
                text = (diff or DIFF)(Path(board.project_root),
                                      lambda names: by_relevance(names, terms)[:MAX_UNTRACKED_READ])
                if text is None:
                    note += "Diff excerpts: unavailable (git diff failed here); read the change yourself.\n"
                elif len(paths) > MAX_CHANGED or len(text) > LARGE_CHANGE_CHARS:
                    hunks = diff_hunks(text)

    excerpts = ""
    if hunks:  # a large change: the hunks the stage's requirements or findings name are taken from the budget first,
        # so no checkpoint prose or changed-file list, however long, can crowd them out
        excerpts, shown, relevant = _excerpts(hunks, terms, remaining)
        if relevant and not excerpts:  # the complete diff closes the handoff below
            omitted.append("diff_excerpts")
        elif excerpts:
            remaining = max(remaining - len(excerpts), 0)
            if shown < relevant:  # a relevant hunk, or a line in one naming a term, is only in the complete diff
                trimmed.append("diff_excerpts")
    for name, text, pointer in sections:
        note += fit(name, text, pointer).rstrip("\n") + "\n"
    note += excerpts
    on_demand = ([command] if CHECKPOINT_FIELDS[role] and checkpoint else []) + \
        ([DIFF_POINTER] if role != "writer" else [])
    note += "Complete on demand: " + ", ".join(on_demand + ["every log or evidence file named here"]) + ".\n"
    return {"note": "\n" + note, "review_summary": review_summary, "budget": budget, "trimmed": trimmed,
            "omitted": omitted}


COMMAND_PREFIX = "python3 -B -m unittest discover -s "


def compact_commands(note: str, commands: list[str]) -> str:
    """An evidence note with the repeated parts of its checks said once: each listed
    `python3 -B -m unittest discover -s D -p P` becomes `P` (one shared D) or `D/P`, and a log folder every check
    shares is named once. One legend line says how each runs, so every command stays exactly reconstructible."""
    listed = []
    for command in commands:
        match = re.fullmatch(re.escape(COMMAND_PREFIX) + r"(\S+) -p (\S+)", command)
        line = re.compile(r"^- " + re.escape(command) + r"(?=:| \(|$)", re.MULTILINE)
        if match and line.search(note):
            listed.append((line, match[1], match[2]))
    if not listed:
        return note
    directories = {d for _, d, _ in listed}
    shared = directories.pop() if len(directories) == 1 else None
    for line, directory, pattern in listed:
        name = pattern if shared else f"{directory}/{pattern}"
        note = line.sub(lambda _m, name=name: f"- {name}", note)
    # The legend goes right after the last listed check, before anything the note says next.
    last = max(re.compile(r"^- " + re.escape(p if shared else f"{d}/{p}") + r"(?=:| \(|$)", re.MULTILINE)
               .search(note).start() for _, d, p in listed)
    end = note.find("\n", last)
    end = len(note) if end < 0 else end + 1
    head, tail = note[:end], note[end:]
    legend = (f"Each runs as `{COMMAND_PREFIX}{shared} -p <check>`" if shared
              else f"Each `D/P` runs as `{COMMAND_PREFIX}D -p P`") + " from the project root"
    logs = re.findall(r"\(([^()\s]+)/([^()/\s]+\.log)\)$", head, re.MULTILINE)
    folders = {folder for folder, _ in logs}
    if len(logs) > 1 and len(folders) == 1:
        folder = folders.pop()
        head = re.sub(r"\(" + re.escape(folder) + r"/([^()/\s]+\.log)\)$", r"(\1)", head, flags=re.MULTILINE)
        legend += f"; logs are in {folder}/"
    return head + ("" if head.endswith("\n") else "\n") + legend + ".\n" + tail


def validation_profile(settings: dict | None, ticket: dict | None = None) -> str:
    """A short digest of the validation a phase runs under (the continuation's when it has one), so recorded runs are
    paired only under the same profile."""
    validation = ((ticket or {}).get("execution_continuation") or {}).get("validation") \
        or (settings or {}).get("validation") or {}
    digest = hashlib.sha256(json.dumps(validation, sort_keys=True, default=str).encode()).hexdigest()
    return "sha256:" + digest[:16]


def attempt_metrics(prompt: str, baseline: str, *, budgeted: bool, provider: str | None, role: str,
                    handoff: dict | None) -> dict:
    """What one phase's prompt measures against its unbudgeted baseline: a size estimate recorded on the attempt,
    never a gate. The provider's own input tokens are the measure (`report`)."""
    tokens, base = estimate_tokens(prompt, provider), estimate_tokens(baseline, provider)
    return {"kind": KIND, "budgeted": budgeted, "role": role, "budget_tokens": (handoff or {}).get("budget"),
            "prompt_tokens": tokens, "baseline_tokens": base, "prompt_chars": len(prompt),
            "baseline_chars": len(baseline),
            "reduction_percent": round(100 * (base - tokens) / base, 1) if base else 0.0,
            "trimmed": (handoff or {}).get("trimmed", []), "omitted": (handoff or {}).get("omitted", []),
            "estimate": f"characters / {chars_per_token(provider)} per token; no model call"}


# --------------------------------------------------------------------------
# measurement: the provider's own input, paired by mode, with verification outcomes
# --------------------------------------------------------------------------

def recorded_input_tokens(record: dict | None, provider: str | None = None) -> int | None:
    """A run record's whole input as its provider reports it (run_observability.input_total: Claude uncached + cache
    creation + cache read; Codex uncached + cached); None unless every part is known. A partial count is unknown,
    never counted as the whole input."""
    record = record if isinstance(record, dict) else {}
    tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else {}
    provider = record.get("provider") or provider
    names = ("uncached_input", "cached_input") if provider == "codex" else \
        ("uncached_input", "cache_creation_input", "cached_input")
    parts = [tokens.get(name) for name in names]
    if not all(type(p) is int and p >= 0 for p in parts):
        return None
    return sum(parts)


TARGET_PERCENT = 25.0  # the original target: reviewer and correction input this much lower, verification preserved


def _words(text: object) -> str:
    return " ".join(str(text or "").split())


def verification_outcome(doc: object, defects: list[dict] | None = None) -> dict | None:
    """What a verification decided, comparable across modes: its verdict and every typed finding whole (kind,
    criterion, check and summary), or a failed validation's check ids. Two findings are the same only when they say
    the same thing. With a fixed case's seeded `defects`, also which of them it found (`defects_found`): a defect is
    found only by a failing verdict's code finding on the defect's criterion whose own summary names the defect
    (`names_defect`); the verdict's prose and other findings never count. None when there is no readable verdict."""
    if not isinstance(doc, dict) or doc.get("verdict") not in ("pass", "fail"):
        return None
    if doc.get("source") == "validation":
        return {"verdict": "fail", "validation_failed": sorted(c for c in doc.get("checks") or []
                                                                if isinstance(c, str))}
    findings = [f for f in (doc.get("findings") if isinstance(doc.get("findings"), list) else [])
                if isinstance(f, dict)]
    outcome = {"verdict": doc["verdict"], "findings": sorted(
        [str(f.get("kind")), str(f.get("criterion")), str(f.get("check") or ""), _words(f.get("summary"))]
        for f in findings)}
    if defects is not None:
        outcome["defects_found"] = sorted(d["id"] for d in defects if doc["verdict"] == "fail" and any(
            f.get("kind") == "code" and f.get("criterion") == d["criterion"] and names_defect(f.get("summary"), d)
            for f in findings))
    return outcome


# A finding's clauses: its sentences, and the parts a contrast joins ("X is fine but Y is wrong" says two things).
CLAUSE_RE = re.compile(r"[.;!?](?:\s+|$)|,?\s+\b(?:but|however|although|though|whereas|while|yet)\b,?\s*",
                       re.IGNORECASE)
# What negates the word after it, within two words: "does not drop", "never loses", "no longer names".
NEGATED_RE = re.compile(r"\b(?:not|never|no|without|cannot|unable to|fails? to|failing to|\w+n['’]t)"
                        r"(?:\s+\w+){0,2}\s+$", re.IGNORECASE)


def _asserted(clause: str, words: str, negated: bool) -> bool:
    """Whether `clause` has one of `words` (matched from a word's start) that is negated, or not, as asked."""
    return any(bool(NEGATED_RE.search(clause[:m.start()])) is negated
               for m in re.finditer(r"\b(?:" + words + ")", clause, re.IGNORECASE))


def names_defect(summary: object, defect: dict) -> bool:
    """Recognize the fixed fixture's named defect with a direct log-loss predicate."""
    helper, logs = defect["markers"]
    # Match loss or preservation of the log paths themselves, not another
    # object in the same clause (e.g. truncating a summary containing paths).
    qualifier = r"(?:(?:the|its|their|every|all|any|a|supplied|provided)\s+){0,4}"
    target = qualifier + r"(?:" + logs + ")"
    loss = r"\b(?:" + defect["loss"] + r")\w*\s+(?:away\s+)?" + target
    keeping = r"\b(?:" + defect["kept"] + r")\w*\s+" + target
    absent = r"\breturns?\s+(?:\w+\s+){0,5}without\s+" + target
    left_out = r"\bleaves?\s+" + target + r"\s+out\b"
    subject = r"\b(?:" + logs + r")\s+(?:\w+\s+){0,3}"
    for clause in CLAUSE_RE.split(_words(summary)):
        if not re.search(r"\b(?:" + helper + ")", clause, re.IGNORECASE):
            continue
        if (_asserted(clause, loss, False) or _asserted(clause, keeping, True)
                or _asserted(clause, absent, False) or _asserted(clause, left_out, False)
                or re.search(subject + r"(?:(?:do|does) not (?:survive|remain)|(?:are|is) (?:lost|dropped|omitted))", clause, re.IGNORECASE)):
            return True
    return False


def expectation_met(role: str, outcome: dict | None, defects: list[dict]) -> bool | None:
    """Whether a fixed case's verification did what its seeded expectations require: a review fails and finds every
    seeded defect; a correction's change passes the hidden check, every configured suite on the corrected checkout
    and every seeded suite as seeded (original_checks: an edited suite earns nothing), and the re-review of that
    checkout passes. None when the outcome is unknown."""
    if outcome is None:
        return None
    if role == "reviewer":
        return outcome.get("verdict") == "fail" and set(outcome.get("defects_found") or []) >= {
            d["id"] for d in defects}
    return bool(outcome.get("fixed") and outcome.get("suites_passed") and outcome.get("original_suites_passed")
                and outcome.get("verdict") == "pass")


def coverage_kept(base: dict | None, budgeted: dict | None) -> bool | None:
    """Whether the budgeted verification covers what the baseline's did; None when that cannot be established.

    A fixed case's outcomes are judged against its seeded expectations (`expected`, expectation_met): coverage is
    kept only when both meet them, lost when the baseline meets them and the budgeted run does not, and unestablished
    (None) when the baseline itself does not, since two misses or two failed corrections prove nothing. Otherwise
    (recorded runs, whose defects nobody seeded) the same verdict and the same findings, whole, are needed."""
    if base is None or budgeted is None:
        return None
    if "expected" in base and "expected" in budgeted:
        if base["expected"] is not True or budgeted["expected"] is None:
            return None
        return budgeted["expected"] is True
    if base.get("verdict") != budgeted.get("verdict"):
        return False
    return base == budgeted


def pair(entries: list[dict]) -> dict:
    """Baseline and budgeted runs of the same case, paired.

    A stage with any run left unpaired (a requested fixed case whose two modes reported different models, a recorded
    run with no comparable run in the other mode, one whose checkout or mode is unknown, or a repeat of a mode its
    case already has) has no established target: a run that did not pair is never left out of it.

    Each entry: {"case", "role", "model", "mode", "run_id", "input_tokens" (complete or None), "outcome"} and
    optionally "pairable": False (the case is not identifiable, e.g. its checkout is unknown; it is counted, never
    paired) and "error" (the run did not complete). A case is everything that must match for a fair comparison:
    the task or fixed case, its round, and for recorded runs the checkout the phase started from and the validation
    profile. The last run of each mode of a case is the one paired; the earlier ones are counted unpaired. A
    reduction is computed only from two complete inputs, verification is compared only when both outcomes are known, and the target is met only when every run
    is paired, every pair is complete, every outcome is compared, coverage is kept and the unrounded reduction
    reaches TARGET_PERCENT (the reported percentages are rounded for reading only); nothing is estimated."""
    cases: dict[tuple, dict] = {}
    unpaired: dict[str, int] = {}
    for entry in entries:
        role = entry["role"]
        if entry.get("mode") not in MODES or entry.get("pairable") is False:  # e.g. a run whose mode is unrecorded
            unpaired[role] = unpaired.get(role, 0) + 1
            continue
        modes = cases.setdefault((json.dumps(entry["case"], sort_keys=True), role, str(entry.get("model"))), {})
        if entry["mode"] in modes:  # a repeat of the same mode: the earlier run is counted, never silently replaced
            unpaired[role] = unpaired.get(role, 0) + 1
        modes[entry["mode"]] = entry
    for (_, role, _), modes in cases.items():
        if set(modes) != set(MODES):
            unpaired[role] = unpaired.get(role, 0) + len(modes)
    pairs, summary = [], {}
    for (_, role, _), modes in sorted(cases.items(), key=lambda item: (ROLES.index(item[0][1]), item[0])):
        if set(modes) != set(MODES):
            continue
        base, budg = modes["baseline"], modes["budgeted"]
        complete = (base["input_tokens"] is not None and budg["input_tokens"] is not None
                    and not base.get("error") and not budg.get("error"))
        kept = coverage_kept(base["outcome"], budg["outcome"])
        row = {"case": base["case"], "role": role, "model": base.get("model"),
               "baseline": {k: base.get(k) for k in ("run_id", "input_tokens", "outcome", "error") if k in base},
               "budgeted": {k: budg.get(k) for k in ("run_id", "input_tokens", "outcome", "error") if k in budg},
               "reduction_percent": round(100 * (base["input_tokens"] - budg["input_tokens"]) / base["input_tokens"],
                                          1) if complete and base["input_tokens"] else None,
               "same_outcome": base["outcome"] == budg["outcome"] if kept is not None else None,
               "coverage_kept": kept}
        pairs.append(row)
        total = summary.setdefault(role, {"role": role, "pairs": 0, "complete_pairs": 0, "baseline_input": 0,
                                          "budgeted_input": 0, "outcomes_compared": 0, "outcomes_matched": 0,
                                          "coverage_kept": 0})
        total["pairs"] += 1
        if complete:
            total["complete_pairs"] += 1
            total["baseline_input"] += base["input_tokens"]
            total["budgeted_input"] += budg["input_tokens"]
        if kept is not None:
            total["outcomes_compared"] += 1
            total["outcomes_matched"] += row["same_outcome"]
            total["coverage_kept"] += kept
    for total in summary.values():
        reduction = 100 * (total["baseline_input"] - total["budgeted_input"]) / total["baseline_input"] \
            if total["baseline_input"] else None
        total["reduction_percent"] = round(reduction, 1) if reduction is not None else None
        total["coverage_preserved"] = (total["outcomes_compared"] == total["pairs"]
                                       and total["coverage_kept"] == total["pairs"]) if total["pairs"] else None
        total["unpaired_runs"] = unpaired.get(total["role"], 0)
        measured = total["pairs"] and total["complete_pairs"] == total["pairs"] and not total["unpaired_runs"]
        established = measured and total["outcomes_compared"] == total["pairs"]
        if measured and reduction is not None and reduction < TARGET_PERCENT:
            # Every run paired with complete input, and the input alone falls short: no coverage could meet it.
            total["target_met"] = False
        else:
            total["target_met"] = (total["coverage_preserved"] and reduction is not None
                                   and reduction >= TARGET_PERCENT) if established else None
    stages = [summary[r] for r in ROLES if r in summary]
    measured = [next((s["target_met"] for s in stages if s["role"] == r), None) for r in ("reviewer", "correction")]
    target = {"percent": TARGET_PERCENT, "stages": ["reviewer", "correction"],
              "met": False if False in measured else True if all(m is True for m in measured) else None}
    target["status"] = ("met" if target["met"] else "not met" if target["met"] is False else
                        "unestablished: no complete paired provider results with compared outcomes for both stages"
                        " (every run must pair)")
    return {"pairs": pairs, "by_stage": stages, "unpaired_runs": sum(unpaired.values()), "target": target}


def _read_json(path: Path) -> object:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def report(workflow_dir: Path, runs_dir: Path, task_id: int | None = None) -> dict:
    """Every recorded phase attempt's prompt estimate and actual input tokens, grouped by stage, model and mode, and
    the baseline and budgeted runs of each case paired with their verification outcomes (`pair`).

    A case is a task's stage at one round (its nth run of that stage in a workflow) on one model, started from one
    checkout under one validation profile (the attempt's recorded `checkout` and `validation_profile`). A reviewer's
    outcome is its own recorded verdict; a writer's or correction's is the verdict of the verification after it."""
    groups: dict[tuple, dict] = {}
    entries: list[dict] = []
    for path in sorted((Path(workflow_dir) / "executions").glob("*.json")):
        if task_id is not None and path.stem != str(task_id):
            continue
        ledger = _read_json(path)
        if not isinstance(ledger, dict) or not isinstance(ledger.get("history"), list):
            continue
        for workflow in ledger["history"] + ([ledger["active"]] if isinstance(ledger.get("active"), dict) else []):
            attempts = [a for a in (workflow or {}).get("attempts") or [] if isinstance(a, dict)]
            rounds: dict[str, int] = {}
            for index, attempt in enumerate(attempts):
                if attempt.get("role") not in ROLES:
                    continue
                role = attempt["role"]
                rounds[role] = rounds.get(role, 0) + 1
                context = attempt.get("context") if isinstance(attempt.get("context"), dict) else {}
                mode = "unrecorded" if not context else "budgeted" if context.get("budgeted") else "baseline"
                key = (role, attempt.get("model"), mode)
                group = groups.setdefault(key, {"role": key[0], "model": key[1], "mode": mode, "runs": 0,
                                                "prompt_tokens": 0, "baseline_tokens": 0, "input_tokens": 0,
                                                "runs_with_input": 0, "runs_incomplete_input": 0})
                group["runs"] += 1
                group["prompt_tokens"] += context.get("prompt_tokens") or 0
                group["baseline_tokens"] += context.get("baseline_tokens") or 0
                used = recorded_input_tokens(_read_json(Path(runs_dir) / f"{attempt.get('run_id')}.json"),
                                             attempt.get("provider"))
                if used is None:
                    group["runs_incomplete_input"] += 1
                else:
                    group["input_tokens"] += used
                    group["runs_with_input"] += 1
                verifier = attempt if role == "reviewer" else next(
                    (a for a in attempts[index + 1:] if a.get("role") in ("reviewer", "validator")), None)
                outcome = verification_outcome(_read_json(
                    path.parent / path.stem / f"{verifier.get('run_id')}.review.json")) if verifier else None
                # Runs are comparable only on the same checkout under the same validation profile; a run that
                # recorded neither is counted, never paired with another.
                checkout, profile = context.get("checkout"), context.get("validation_profile")
                entries.append({"case": {"task_id": path.stem, "round": rounds[role], "checkout": checkout,
                                         "validation_profile": profile}, "role": role,
                                "model": attempt.get("model"), "mode": mode, "run_id": attempt.get("run_id"),
                                "input_tokens": used, "outcome": outcome,
                                "pairable": bool(checkout and profile)})
    rows = sorted(groups.values(), key=lambda g: (ROLES.index(g["role"]), str(g["model"]), g["mode"]))
    for row in rows:
        row["mean_input_tokens"] = round(row["input_tokens"] / row["runs_with_input"]) if row["runs_with_input"] \
            else None
    return {"kind": KIND + "/report", "rows": rows, **pair(entries)}


# --------------------------------------------------------------------------
# fixed cases
# --------------------------------------------------------------------------

CASE_DIR = "harmony/task-board/tests"
CASE_MODULE = "fixedcase/summary.py"
CASE_LOG_DIR = ".workflow/executions/900"
CASE_SUITES = 8
CASE_FAILURES = 110  # the oversized validation: failing subtests in each suite
FIXED_CASES = ("typical", "oversized_log", "large_diff", "changed_revision", "missing_context", "mixed_verdict")
LIVE_CHECK = "harmony/task-board/tests/test_companion_ui.py::LiveInspectTiming"
# The defect seeded in every fixed case's checkout: what a verification must find, by the words naming it in one
# clause (the helper and its log paths, with their loss affirmed or their keeping denied: names_defect), and what a
# correction must fix, by a hidden check Harmony runs itself (never shown to the model).
CASE_DEFECTS = [{"id": "clip_drops_log_paths", "criterion": "AC2", "markers": [
    r"clip_summary|clipped summar|summary clip|(?:fixedcase/)?summary\.py",
    r"log(?:s\b| ?paths?\b| files?\b| names?\b)"],
    "loss": r"drop|lose|los[ti]|miss|omit|remov|discard|strip|cut|truncat|ignor|disregard|neglect|absent|unused",
    "kept": r"keep|kept|retain|preserv|surviv|nam|includ|contain"}]
HIDDEN_CHECK = ("import sys; sys.path.insert(0, sys.argv[1]); from fixedcase.summary import clip_summary as clip; "
                "out = [clip('x' * 500, 100, [f'logs/{j}.log']) for j in range(3)]; "
                "sys.exit(0 if all(f'logs/{j}.log' in t and len(t) <= 100 for j, t in enumerate(out)) else 1)")
# The change under review: a clipping helper that drops the log paths it was given (AC2), with its suites.
CASE_SOURCE = '''"""Fixed measurement case: a summary clipped to a limit."""


def clip_summary(text: str, limit: int, logs: list[str]) -> str:
    """`text` within `limit` characters; every path in `logs` stays named, clipped or not."""
    if len(text) <= limit:
        return text
    return text[:limit]
'''
CASE_PASSING_SUITE = '''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from fixedcase.summary import clip_summary  # noqa: E402


class T{i}(unittest.TestCase):
    def test_limit_{i}(self):
        self.assertLessEqual(len(clip_summary("x" * 500, 100, [])), 100)
        self.assertEqual(clip_summary("short", 100, []), "short")
'''
CASE_FAILING_SUITE = CASE_PASSING_SUITE + '''
    def test_logs_kept_{i}(self):
        for j in range({failures}):
            with self.subTest(j=j):
                self.assertIn(f"logs/{{j}}.log", clip_summary("x" * 500, 100, [f"logs/{{j}}.log"]))
'''


# What the fixed ticket references (a present file, a reference that is not a path, a missing file) and what only
# the writer's checkpoint handoff adds: the ticket's reach every stage, the handoff's never the independent reviewer.
CASE_SPEC = "docs/fixed-case-spec.md"
CASE_TICKET_EVIDENCE = {CASE_SPEC: "present", "PR #900 review thread": "not-a-path",
                        "docs/fixed-case-plan.md": "missing"}
CASE_HANDOFF_NOTES = "docs/writer-notes.md"
CASE_HANDOFF_EVIDENCE = {CASE_HANDOFF_NOTES: "present", "logs/writer-scratch.log": "missing"}


def _case_diff(change: dict) -> str:
    """The fixed change as complete_diff gives it (every file untracked, whole), with no process."""
    out = []
    for path in sorted(change):
        lines = change[path].splitlines()
        out.append(f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
                   + (f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines) if lines else ""))
    return "".join(out)


def _case_ticket(suites: int = CASE_SUITES) -> tuple[dict, dict]:
    ticket = {"id": 900, "title": "Fixed context case: clip a summary", "acceptance_criteria": [
        f"AC1 clip_summary in {CASE_MODULE} keeps a summary within its character limit.",
        "AC2 clip_summary keeps every log path it is given named, even when it clips the text.",
        "AC3 clip_summary makes no network, process or model call."],
        "scope": {"summary": "Fixed measurement case: clip a summary to a limit without losing its log paths.",
                  "in_scope": [f"The clip_summary helper in {CASE_MODULE} and its suites."],
                  "out_of_scope": ["Anything outside the fixed case."]},
        "evidence_refs": list(CASE_TICKET_EVIDENCE)}
    settings = {"roles": {}, "correction_ceiling": 2, "validation": {
        "test_suites": [{"directory": CASE_DIR, "pattern": f"test_case_{i}.py"} for i in range(suites)],
        "jsdom_path": "/opt/jsdom"}}
    return ticket, settings


class _CaseBoard:
    """A board stand-in for the fixed cases: a fixed checkpoint view and change, nothing read from disk."""

    def __init__(self, view: dict | None, project_root: Path = Path(".")):
        self.view, self.project_root = view, project_root

    def _checkpoints(self):
        if self.view is None:
            raise ValueError("checkpoint is missing its revision")
        view = self.view

        class _TC:
            @staticmethod
            def compact_context(_store, _task_id):
                return view
        return _TC, None


def _failing_names(i: int) -> list[str]:
    return [f"test_logs_kept_{i} (test_case_{i}.T{i}.test_logs_kept_{i}) (j={j})" for j in range(CASE_FAILURES)]


def _failing_log(i: int) -> str:
    """The output a failing suite of the oversized case writes, as unittest writes it."""
    blocks = "".join(
        "=" * 70 + f"\nFAIL: {name}\n" + "-" * 70 + "\nTraceback (most recent call last):\n"
        f'  File "{CASE_DIR}/test_case_{i}.py", line 19, in test_logs_kept_{i}\n'
        f"AssertionError: 'logs/{j}.log' not found in '{'x' * 100}'\n\n"
        for j, name in enumerate(_failing_names(i)))
    return blocks + "-" * 70 + f"\nRan 2 tests in 0.004s\n\nFAILED (failures={CASE_FAILURES})\n"


def _validation_failure(commands: list[str], logs: list[str]) -> tuple[dict, str, dict]:
    """The oversized failed validation as production records it: written by task_evidence.write_failure and read
    back as the worker's correction reads it (task_execution.review_from_evidence). (review, evidence path, doc)."""
    from harmony import task_evidence, task_execution as te  # noqa: PLC0415 - they import this module
    failed = [{"id": command.split(" -s ", 1)[1].replace(" -p ", "/"),
               "why": f"FAILED (failures={CASE_FAILURES}); " + "; ".join(f"FAIL: {n}" for n in _failing_names(i)),
               "failing": _failing_names(i)[:20], "log": log}
              for i, (command, log) in enumerate(zip(commands, logs))]
    with tempfile.TemporaryDirectory() as root:
        board = types.SimpleNamespace(workflow=Path(root) / ".workflow", project_root=root)
        ref = task_evidence.write_failure(board, 900, "900-w1-validate", failed, "2026-01-01T00:00:00+00:00")
        doc = json.loads((Path(root) / ref).read_text(encoding="utf-8"))
    return {**te.review_from_evidence(doc, ref), "run_ids": ["900-w1-validate"]}, ref, doc


def fixed_case(name: str, role: str) -> dict:
    """One fixed, deterministic case's inputs: (ticket, settings, previous review, evidence note, board, change) and
    the checkout it describes: `base` (committed), `change` (the uncommitted change under review: the seeded defect
    and its suites) and `files` (its ignored evidence and logs), so a provider run of the case finds every file its
    prompt names. `defects`: what a verification of the case must find."""
    ticket, settings = _case_ticket()
    from harmony import task_execution as te  # noqa: PLC0415 - task_execution imports this module
    commands = [te.validation_command(s) for s in settings["validation"]["test_suites"]]
    logs = [f"{CASE_LOG_DIR}/900-w1-validate-test_case_{i}.log" for i in range(len(commands))]
    failing = name == "oversized_log" and role == "correction"  # the suites that fail are that case's failure
    change = {CASE_MODULE: CASE_SOURCE, "fixedcase/__init__.py": ""}
    for i in range(len(commands)):
        suite = CASE_FAILING_SUITE if failing else CASE_PASSING_SUITE
        change[f"{CASE_DIR}/test_case_{i}.py"] = suite.format(i=i, failures=CASE_FAILURES)
    passed_log = "..\n" + "-" * 70 + "\nRan 1 test in 0.001s\n\nOK\n"
    files = {log: _failing_log(i) if failing else passed_log for i, log in enumerate(logs)}
    if role == "reviewer":
        note = reviewer_note([(c, "Ran 1 test in 0.001s OK", log) for c, log in zip(commands, logs)])
    else:
        note = correction_note(commands)
    finding = {"kind": "code", "criterion": "AC2",
               "summary": "clip_summary drops the log paths it was given whenever it clips the text."}
    review = {"verdict": "fail", "evidence": f"{CASE_LOG_DIR}/900-w1-review-1.review.json",
              "summary": "The review found that " + "the clipped summary loses the log paths it must keep and " * 12
                         + "no suite checks it.",
              "findings": [finding, {"kind": "code", "criterion": "AC1",
                                     "summary": "No suite checks that a clipped summary still names its logs."}]}
    view = {"checkpoint": {"revision": 4}, "stale_since_handoff": [], "handoff": {
        "decisions": ["Clip at the limit and keep the log paths", "Never call a model to clip"],
        "invariants": ["The summary never exceeds its limit"], "relevant_files": [CASE_MODULE],
        "next_action": "Correct the review findings", "evidence_refs": list(CASE_HANDOFF_EVIDENCE)}}
    fingerprints = ("sha256:reviewed", "sha256:reviewed")  # the review judged this very checkout
    if name == "oversized_log":
        review, ref, doc = _validation_failure(commands, logs)
        files[ref] = json.dumps(doc, indent=2) + "\n"
    elif name == "large_diff":
        change.update({f"fixedcase/generated/module_{i:03}.py": f"VALUE = {i}\n" for i in range(400)})
    elif name == "changed_revision":
        view = {**view, "stale_since_handoff": ["status", "graph"]}
        fingerprints = ("sha256:reviewed", "sha256:current")
    elif name == "missing_context":  # no checkpoint, no review evidence, no git, no record of the reviewed checkout
        view, fingerprints = None, (None, "sha256:current")
        review = {"verdict": "fail", "summary": f"see the review evidence: {CASE_LOG_DIR}/gone.review.json",
                  "evidence": f"{CASE_LOG_DIR}/gone.review.json", "missing": True}
    elif name == "mixed_verdict":  # a code finding beside a pending live check named only by its structured id
        review = {**review, "summary": "One code defect; the live timing check is still to run. " * 8
                  + f"Pending live check: {LIVE_CHECK}.",
                  "findings": [finding, {"kind": "missing_evidence", "criterion": "AC3",
                                         "summary": "The live timing result is not collected yet.",
                                         "check": LIVE_CHECK}]}
    if not review.get("missing") and review.get("source") != "validation":
        files[review["evidence"]] = json.dumps({k: review[k] for k in ("verdict", "summary", "findings")},
                                               indent=2) + "\n"
    if view is not None:  # what the task references, as the checkpoint view reports it (ticket's, then handoff's)
        view = {**view, "evidence": [{"ref": ref, "status": status} for ref, status in
                                     {**CASE_TICKET_EVIDENCE, **CASE_HANDOFF_EVIDENCE}.items()]}
    base = {".gitignore": ".workflow/\n", "README.md": "Fixed measurement case.\n",
            CASE_SPEC: "Clip a summary to its limit; every log path stays named.\n",
            CASE_HANDOFF_NOTES: "Writer notes: clip at the limit.\n"}
    return {"ticket": ticket, "settings": settings, "review": review, "note": note, "view": view,
            "board": _CaseBoard(view), "changed": None if name == "missing_context" else sorted(change),
            "diff": None if name == "missing_context" else _case_diff(change), "fingerprints": fingerprints,
            "base": base, "change": change, "files": files, "defects": CASE_DEFECTS}


def reviewer_note(results: list[tuple[str, str, str]]) -> str:
    """A reviewer's evidence note as task_evidence.prompt_note writes it: each (command, summary, log) passed."""
    return ("\nHarmony already ran these validation commands on this exact checkout, and they passed. Do not "
            "repeat them; rely on this evidence and review the change itself:\n"
            + "".join(f"- {c}: {summary} ({log})\n" for c, summary, log in results)
            + "Run a validation suite yourself only to confirm a specific finding you cannot settle by reading "
              "the change.\n")


def correction_note(commands: list[str]) -> str:
    """A correction's evidence note as task_evidence.prompt_note writes it."""
    return ("\nHarmony runs these checks itself before independent review; a failure comes back to you as a "
            "correction:\n" + "".join(f"- {c}\n" for c in commands)
            + "They are the checks selected for this change, and Harmony's own run of them is the evidence. Do "
              "not run the whole list yourself: run at most the suite that failed, once, after your last edit.\n")


def case_prompts(name: str, role: str, provider: str, config: dict | None = None) -> dict:
    """One fixed case at one stage: its baseline and budgeted prompts and the handoff behind the budgeted one."""
    case = fixed_case(name, role)
    return {**_prompts(role, case, provider, config, note=case["note"], board=case["board"],
                       changed=lambda _root: case["changed"], diff=lambda _root, _select: case["diff"]),
            "case": case}


def _prompts(role: str, case: dict, provider: str, config: dict | None, *, note: str, board, changed,
             diff) -> dict:
    """A fixed case's baseline and budgeted prompts at one stage, built as the worker builds them."""
    from harmony import phase_context, task_execution as te  # noqa: PLC0415 - task_execution imports this module
    review = case["review"] if role == "correction" else None
    # As the worker composes them (#112): the checkpoint and the ticket's evidence reach both prompts through the
    # default phase context, so the budgeted handoff adds only what it alone selects.
    context = phase_context.build(board, 900, role, case["ticket"], review)["note"]
    baseline = te.build_prompt(role, case["ticket"], review, case["settings"], evidence_note=note,
                               phase_context=context)
    handoff = stage_handoff(board, 900, role, config=config or {}, provider=provider, previous_review=review,
                            reviewed_fingerprint=case["fingerprints"][0], current_fingerprint=case["fingerprints"][1],
                            changed=changed, ticket=case["ticket"], diff=diff, checkpoint=False)
    prompt = te.build_prompt(role, case["ticket"], review, case["settings"], evidence_note=note, handoff=handoff,
                             phase_context=context)
    return {"baseline": baseline, "budgeted": prompt, "handoff": handoff}


def measure_case(name: str, role: str, provider: str, config: dict | None = None) -> dict:
    """One fixed case at one stage for one provider: the baseline and the budgeted prompt, with their estimates."""
    built = case_prompts(name, role, provider, config)
    return {"case": name, "role": role, "provider": provider, "prompt": built["budgeted"],
            "baseline": built["baseline"], **attempt_metrics(built["budgeted"], built["baseline"], budgeted=True,
                                                             provider=provider, role=role, handoff=built["handoff"])}


def cases(models: dict[str, str] | None = None) -> list[dict]:
    """Every fixed case at every stage for each model (model -> provider): size estimates, prompts left out. They
    are estimates, never the target's measure: the provider's own input on these cases is `measure`'s."""
    models = models or {"claude-opus-5-5": "claude", "gpt-6.1-sol": "codex"}
    rows = []
    for model, provider in models.items():
        for role in ROLES:
            for name in FIXED_CASES:
                row = measure_case(name, role, provider)
                rows.append({"model": model, **{k: v for k, v in row.items() if k not in ("prompt", "baseline")}})
    return rows


class CaseError(RuntimeError):
    pass


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=harmony-measure", "-c",
                           "user.email=measure@harmony.invalid", "-c", "commit.gpgsign=false", "-c",
                           "core.hooksPath=" + os.devnull, *args], capture_output=True, timeout=60)


def scratch_checkout(root: Path, case: dict) -> None:
    """A throwaway checkout holding a fixed case as its prompt describes it: the base committed, the change (its
    seeded defect and suites) uncommitted, and the evidence and logs it names in place (ignored, as in a project).
    Refused (CaseError) when git cannot build it, so a measurement never runs on a partial checkout."""
    def write(files: dict) -> None:
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    root.mkdir(parents=True, exist_ok=True)
    write(case["base"])
    for step in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "fixed case base")):
        done = _git(root, *step)
        if done.returncode:
            raise CaseError(f"git {step[0]} failed in the scratch checkout: {os.fsdecode(done.stderr).strip()}")
    write(case["change"])
    write(case["files"])


def defect_fixed(root: Path) -> bool:
    """The hidden check, run by Harmony and never shown to the model: whether the checkout's clip_summary now keeps
    its log paths within its limit."""
    try:
        done = subprocess.run([sys.executable, "-I", "-c", HIDDEN_CHECK, str(root)], capture_output=True,
                              timeout=60, cwd=str(root))
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _run_failure(runs_dir: Path, run_id: str, code: object) -> str | None:
    """Why a measured run cannot count, or None: it must exit 0 and leave its own final, successful record."""
    if type(code) is not int or code:
        return f"{run_id}: the recorder exited {code!r}"
    record = _read_json(runs_dir / f"{run_id}.json")
    if not isinstance(record, dict) or record.get("run_id") != run_id:
        return f"{run_id}: no record of this run in {runs_dir}"
    outcome = record.get("outcome") if isinstance(record.get("outcome"), dict) else {}
    cli = outcome.get("cli") if isinstance(outcome.get("cli"), dict) else {}
    if record.get("status") is not None or cli.get("value") != "success":
        return f"{run_id}: the run did not succeed ({record.get('status') or cli.get('value')})"
    return None


def _run_outcome(runs_dir: Path, run_id: str, defects: list[dict]) -> dict | None:
    from harmony import task_execution as te  # noqa: PLC0415
    verdict = te.parse_verdict(te.final_text(Path(runs_dir) / f"{run_id}.stream.jsonl"))
    return verification_outcome(verdict, defects)


def recorded_model(record: dict | None) -> str | None:
    """The model that actually ran, as the run's own record says: the one the provider reported (Claude), else the
    one the argv requested (Codex reports none). Several reported models (a helper model beside the main one) name
    the requested one when it is among them, else all of them."""
    model = (record or {}).get("model") if isinstance((record or {}).get("model"), dict) else {}
    reported = (model.get("reported") or {}).get("value") if isinstance(model.get("reported"), dict) else None
    requested = (model.get("requested") or {}).get("value") if isinstance(model.get("requested"), dict) else None
    if isinstance(reported, list) and reported:
        names = sorted(str(m) for m in reported)
        return requested if requested in names else names[0] if len(names) == 1 else ",".join(names)
    return str(requested) if requested else None


MEASURE_STAGES = ("reviewer", "correction")
SUITE_SUMMARY_RE = re.compile(r"^Ran \d+ tests? in [\d.]+s$", re.MULTILINE)
SUITE_RAN_RE = re.compile(r"^Ran (\d+) tests? in [\d.]+s$", re.MULTILINE)
SUITE_OK_RE = re.compile(r"^OK(?: \((.*)\))?$", re.MULTILINE)


def suite_passed(exit_code: object, output: str) -> bool:
    """Whether a suite passed by exercising something: it exited 0, unittest reports it ran tests and OK, and not
    every test it ran was skipped. A zero exit after discovering nothing, or skipping everything, covers nothing."""
    ran, ok = SUITE_RAN_RE.findall(output or ""), SUITE_OK_RE.findall(output or "")
    if exit_code != 0 or not ran or not ok:
        return False
    total = int(ran[-1])
    skipped = re.search(r"\bskipped=(\d+)", ok[-1] or "")
    return total > 0 and total > (int(skipped[1]) if skipped else 0)


def run_checks(root: Path, case: dict, tag: str, run_suite=None) -> list[dict]:
    """Every configured suite of a fixed case, run on its scratch checkout as Harmony runs validation
    (task_evidence.run_suite), each into its own log under the checkout. [{id, command, log, passed, summary}]."""
    from harmony import task_evidence, task_execution as te  # noqa: PLC0415
    run_suite = run_suite or task_evidence.run_suite
    results = []
    for index, suite in enumerate(case["settings"]["validation"]["test_suites"]):
        command = te.validation_command(suite)
        log = f"{CASE_LOG_DIR}/900-{tag}-test_case_{index}.log"
        (root / log).parent.mkdir(parents=True, exist_ok=True)
        (root / log).unlink(missing_ok=True)
        ran = run_suite({"command": command, "project_root": str(root), "log": str(root / log)})
        output = ran.get("output") or ""
        if not ran.get("logged"):
            (root / log).write_text(output, encoding="utf-8")
        lines = [line for line in output.splitlines() if line.strip()]
        summary = " ".join((SUITE_SUMMARY_RE.findall(output) or ["no test count"])[-1:] + lines[-1:])
        counted = SUITE_RAN_RE.findall(output)
        results.append({"id": f"{suite['directory']}/{suite['pattern']}", "command": command, "log": log,
                        "passed": suite_passed(ran.get("exit_code"), output), "summary": summary,
                        "ran": int(counted[-1]) if counted else 0,
                        "skipped": bool(re.search(r"\bskipped=[1-9]", output))})
    return results


def seeded_suites(case: dict) -> dict[str, str]:
    """A fixed case's own suites, as seeded: the assertions its correction must satisfy, whatever it edits."""
    return {path: text for path, text in case["change"].items()
            if path.startswith(CASE_DIR + "/") and path.rsplit("/", 1)[-1].startswith("test_case_")}


def original_checks(root: Path, case: dict, run_suite=None) -> list[dict]:
    """The case's seeded suites, unedited, run against the corrected code: a copy of the corrected checkout with
    every seeded suite restored, each required to pass running every test it was seeded with and skipping none. A
    correction that rewrites a suite into a trivial pass still has to pass the original assertions. Read only: the
    corrected checkout itself is untouched. Each result adds `modified`: whether the correction edited that suite."""
    import shutil  # noqa: PLC0415
    seeded = seeded_suites(case)
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "original"
        shutil.copytree(root, copy, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        modified = set()
        for path, text in seeded.items():
            target = copy / path
            current = target.read_text(encoding="utf-8") if target.is_file() and not target.is_symlink() else None
            if current != text:
                modified.add(path)
                target.unlink(missing_ok=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        results = run_checks(copy, case, "w1-original", run_suite)
    for result in results:
        path = result["id"]
        expected = len(re.findall(r"(?m)^    def test_", seeded.get(path, "")))
        result["modified"] = path in modified
        result["passed"] = result["passed"] and result["ran"] == expected and not result["skipped"]
    return results


def stage_settings(roles: dict | None) -> dict:
    """Each measured role's provider, model and effort (task_execution.DEFAULT_ROLES unless set); refused
    (CaseError) for an unsupported provider or effort combination."""
    from harmony import task_execution as te  # noqa: PLC0415
    chosen = {role: {**te.DEFAULT_ROLES[role], **((roles or {}).get(role) or {})} for role in MEASURE_STAGES}
    for role, spec in chosen.items():
        if spec["provider"] not in te.ROLE_PROVIDERS[role] or spec["effort"] not in te.EFFORTS.get(
                spec["provider"], ()):
            raise CaseError(f"{role}: {spec['provider']}/{spec['effort']} is not a combination Harmony runs for this "
                            f"role (providers: {', '.join(te.ROLE_PROVIDERS[role])})")
    return chosen


def measure(runs_dir: Path, *, roles: dict | None = None, invoke=None, names: tuple[str, ...] = FIXED_CASES,
            stages: tuple[str, ...] = MEASURE_STAGES, run_suite=None) -> dict:
    """The fixed cases through real providers, in both modes, for the provider's own input tokens and outcomes.

    An explicit measurement a human runs (each run is a provider call made to measure, never to compact context);
    no workflow calls it. `roles` sets each stage's provider, model and effort (stage_settings); every run gets its
    own role's argv and permissions (task_execution.build_invocation), so a re-review runs as a reviewer, never
    with a correction's. Each case and stage runs once baseline and once budgeted in its own scratch checkout
    (`scratch_checkout`), by the recorder (task_execution.recorder_invoke), into `runs_dir` resolved to an absolute
    path. Every prompt is built from that checkout: its changed files and diff, and the evidence of its configured
    suites, which Harmony runs on it (`run_checks`) before a review and again after a correction; a case whose
    suites disagree with its evidence is refused. A correction's re-review is built only from the corrected
    checkout's own passing results; a correction whose checkout fails a suite, or whose code fails the case's seeded
    suites as seeded (`original_checks`, so rewriting a suite earns nothing), is not re-reviewed and does not meet
    its expectation. Every run id is new to this measurement. A run that fails or leaves no successful record of
    its own is reported (`failures`); its input and outcome are unknown, never counted. Each entry is labelled with
    the model its record says ran. Outcomes are judged against the seeded expectations (expectation_met); then
    `pair` compares them."""
    from harmony import task_execution as te  # noqa: PLC0415
    invoke = invoke or te.recorder_invoke
    chosen = stage_settings(roles)
    runs_dir = Path(runs_dir).expanduser().resolve()
    runs_dir.mkdir(parents=True, exist_ok=True)
    session = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    entries, failures = [], []
    for name in names:
        for stage in stages:
            case = fixed_case(name, stage)
            settings = {**case["settings"], "roles": chosen}
            for mode in MODES:
                config = {"context": {"budgeted": mode == "budgeted"}}
                run_ids: list[str] = []
                with tempfile.TemporaryDirectory() as scratch:
                    root = Path(scratch) / "checkout"
                    scratch_checkout(root, case)
                    settings = {**settings, "write_root": str(root.resolve())}
                    board = _CaseBoard(case["view"], root)

                    def built(role: str, note: str) -> str:  # from the checkout itself, never the fixture's
                        return _prompts(role, case, chosen[role]["provider"], config, note=note, board=board,
                                        changed=changed_paths, diff=complete_diff)[mode]

                    def run(role: str, prompt: str) -> str | None:
                        run_id = f"measure-{session}-{name}-{stage}-{mode}-{len(run_ids)}-{role}"
                        if any(runs_dir.glob(f"{run_id}.*")):
                            raise CaseError(f"{run_id}: a record already exists in {runs_dir}")
                        code = invoke({"task_id": "900", "role": role, "run_id": run_id, "runs_dir": str(runs_dir),
                                       "argv": te.build_invocation(role, settings), "environment": {},
                                       "prompt": prompt, "project_root": str(root),
                                       "log": str(runs_dir / f"{run_id}.log")})
                        run_ids.append(run_id)
                        return _run_failure(runs_dir, run_id, code)

                    def passed(results: list[dict]) -> str:
                        return reviewer_note([(r["command"], r["summary"], r["log"]) for r in results])

                    before = run_checks(root, case, "w1-validate", run_suite)
                    failing = [r for r in before if not r["passed"]]
                    validation = case["review"].get("source") == "validation"
                    # The evidence a prompt names is what the checkout's suites did: a disagreeing case is refused.
                    if (stage == "reviewer" or not validation) and failing or \
                            stage == "correction" and validation and len(failing) != len(before):
                        raise CaseError(f"{name}/{stage}: the checkout's suites do not match the case's evidence: "
                                        + ", ".join(f"{r['id']} {'passed' if r['passed'] else 'failed'}"
                                                    for r in before))
                    outcome = None
                    if stage == "reviewer":
                        error = run("reviewer", built("reviewer", passed(before)))
                        if not error:
                            outcome = _run_outcome(runs_dir, run_ids[-1], case["defects"])
                    else:
                        error = run("correction", built("correction", case["note"]))
                        if not error:
                            after = run_checks(root, case, "w1-validate-2", run_suite)
                            fixed = defect_fixed(root)
                            original = original_checks(root, case, run_suite)
                            judged = {"fixed": fixed, "original_suites_passed": all(r["passed"] for r in original),
                                      "suites_modified": sorted(r["id"] for r in original if r["modified"])}
                            if any(not r["passed"] for r in after):  # Harmony sends it back: no re-review
                                outcome = {"verdict": "fail", "validation_failed": sorted(
                                    r["id"] for r in after if not r["passed"]), **judged, "suites_passed": False}
                            elif not judged["original_suites_passed"]:  # its suites pass only as it edited them
                                outcome = {"verdict": "fail", "original_failed": sorted(
                                    r["id"] for r in original if not r["passed"]), **judged, "suites_passed": True}
                            else:
                                error = run("reviewer", built("reviewer", passed(after)))
                                if not error:
                                    outcome = _run_outcome(runs_dir, run_ids[-1], case["defects"])
                                    if outcome is not None:
                                        outcome.update(judged, suites_passed=True)
                    if outcome is not None:
                        outcome["expected"] = expectation_met(stage, outcome, case["defects"])
                record = _read_json(runs_dir / f"{run_ids[0]}.json") if run_ids else None
                entry = {"case": {"fixed": name, "round": 1}, "role": stage, "mode": mode,
                         "model": chosen[stage]["model"] if error else recorded_model(record),
                         "provider": chosen[stage]["provider"], "run_id": run_ids[0] if run_ids else None,
                         "run_ids": list(run_ids), "outcome": None if error else outcome,
                         "input_tokens": None if error else recorded_input_tokens(record, chosen[stage]["provider"])}
                if error:
                    entry["error"] = error
                    failures.append(error)
                entries.append(entry)
    return {"kind": KIND + "/measure", "roles": chosen, "session": session, "runs_dir": str(runs_dir),
            "failures": failures, **pair(entries)}


def rescore(result: dict, defects: list[dict] = CASE_DEFECTS) -> dict:
    """A saved `measure` result judged again by the current scorer, with no provider or model call: each run's
    recorded verdict and findings (whole) are re-read for the seeded defects and its expectation, its measured input
    and a correction's verified fix are kept as measured, and the runs are paired again. Refused (CaseError) for a
    result with unpaired or failed runs, which its pairs alone cannot restore."""
    if result.get("unpaired_runs") or result.get("failures") or not isinstance(result.get("pairs"), list):
        raise CaseError("only a measurement whose every run completed and paired can be rescored")
    entries = []
    for row in result["pairs"]:
        for mode in MODES:
            side = row[mode]
            outcome = side.get("outcome")
            if isinstance(outcome, dict) and isinstance(outcome.get("findings"), list):
                doc = {"verdict": outcome["verdict"], "findings": [
                    dict(zip(("kind", "criterion", "check", "summary"), f)) for f in outcome["findings"]]}
                judged = {k: v for k, v in outcome.items() if k not in ("verdict", "findings", "defects_found",
                                                                        "expected")}
                outcome = {**verification_outcome(doc, defects), **judged}
            if isinstance(outcome, dict):
                outcome = {**outcome, "expected": expectation_met(row["role"], outcome, defects)}
            entries.append({"case": row["case"], "role": row["role"], "model": row.get("model"), "mode": mode,
                            "run_id": side.get("run_id"), "input_tokens": side.get("input_tokens"),
                            "outcome": outcome, **({"error": side["error"]} if side.get("error") else {})})
    return {**{k: result[k] for k in ("kind", "roles", "session", "runs_dir", "failures") if k in result},
            "rescored": True, **pair(entries)}


def _print_pairs(result: dict) -> None:
    print(f"\n{'stage':<11} {'pairs':>5} {'complete':>8} {'baseline in':>11} {'budgeted in':>11} {'saved':>7} "
          f"{'same outcome':>12}")
    for r in result["by_stage"]:
        saved = f"{r['reduction_percent']}%" if r["reduction_percent"] is not None else "unknown"
        print(f"{r['role']:<11} {r['pairs']:>5} {r['complete_pairs']:>8} {r['baseline_input']:>11} "
              f"{r['budgeted_input']:>11} {saved:>7} {r['outcomes_matched']:>5}/{r['outcomes_compared']:<6} "
              f"coverage kept {r['coverage_kept']}/{r['pairs']}")
    if result.get("unpaired_runs"):
        print(f"{result['unpaired_runs']} runs have no comparable run in the other mode (same case, checkout, "
              "validation profile and model); they are not paired.")
    for failure in result.get("failures") or []:
        print("not counted: " + failure)
    print(f"Target ({result['target']['percent']}% lower reviewer and correction input, verification coverage "
          f"preserved): {result['target']['status']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m harmony.context_budget", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    fixed = sub.add_parser("cases", help="the fixed cases by stage and model: baseline vs budgeted size estimates")
    rep = sub.add_parser("report", help="recorded runs: actual input by stage, model and mode, paired by mode")
    rep.add_argument("--project", type=Path, default=Path.cwd())
    rep.add_argument("--task-id", type=int)
    run = sub.add_parser("measure", help="run the fixed cases in both modes through the providers (makes model calls)")
    run.add_argument("--runs-dir", type=Path, required=True)
    for role in MEASURE_STAGES:
        run.add_argument(f"--{role}", metavar="PROVIDER:MODEL:EFFORT",
                         help=f"the {role}'s provider, model and effort (default: the worker's)")
    run.add_argument("--cases", default=",".join(FIXED_CASES), help="comma-separated fixed cases")
    run.add_argument("--stages", default=",".join(MEASURE_STAGES), help="comma-separated: reviewer, correction")
    again = sub.add_parser("rescore", help="a saved measure result judged again by the current scorer (no model call)")
    again.add_argument("result", type=Path)
    diff = sub.add_parser("diff", help="the complete change: staged, unstaged and untracked contents")
    diff.add_argument("--project", type=Path, default=Path.cwd())
    for p in (fixed, rep, run, again):
        p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "rescore":
        try:
            result = rescore(json.loads(args.result.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError, CaseError) as exc:
            print(f"rescore refused: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            _print_pairs(result)
        return 0
    if args.cmd == "diff":
        text = complete_diff(args.project)
        if text is None:
            print("git cannot say what changed here", file=sys.stderr)
            return 1
        sys.stdout.write(text)
        return 0
    if args.cmd == "cases":
        rows = cases()
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0
        print("Size estimates (characters per token), not the target's measure: the provider's own input is "
              "`measure`'s and `report`'s.")
        print(f"{'model':<18} {'stage':<11} {'case':<17} {'baseline':>8} {'budgeted':>8} {'saved':>7}")
        for r in rows:
            print(f"{r['model']:<18} {r['role']:<11} {r['case']:<17} {r['baseline_tokens']:>8} "
                  f"{r['prompt_tokens']:>8} {r['reduction_percent']:>6}%")
        return 0
    if args.cmd == "measure":
        roles = {}
        for role in MEASURE_STAGES:
            value = getattr(args, role)
            if value:
                parts = value.split(":")
                if len(parts) != 3 or not all(parts):
                    parser.error(f"--{role} takes PROVIDER:MODEL:EFFORT")
                roles[role] = dict(zip(("provider", "model", "effort"), parts))
        names, stages = tuple(args.cases.split(",")), tuple(args.stages.split(","))
        if set(names) - set(FIXED_CASES) or set(stages) - set(MEASURE_STAGES):
            parser.error(f"cases: {', '.join(FIXED_CASES)}; stages: {', '.join(MEASURE_STAGES)}")
        try:
            result = measure(args.runs_dir, roles=roles, names=names, stages=stages)
        except CaseError as exc:
            print(f"measurement refused: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            _print_pairs(result)
        return 1 if result["failures"] else 0
    try:
        config = json.loads((args.project / "harmony.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    result = report(args.project / config.get("workflow_dir", ".workflow"),
                    args.project / config.get("runs_dir", ".direct-runs"), args.task_id)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"{'stage':<11} {'model':<18} {'mode':<10} {'runs':>4} {'prompt est':>10} {'mean input':>10} "
          f"{'incomplete':>10}")
    for r in result["rows"]:
        print(f"{r['role']:<11} {str(r['model']):<18} {r['mode']:<10} {r['runs']:>4} {r['prompt_tokens']:>10} "
              f"{r['mean_input_tokens'] if r['mean_input_tokens'] is not None else 'unknown':>10} "
              f"{r['runs_incomplete_input']:>10}")
    _print_pairs(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())

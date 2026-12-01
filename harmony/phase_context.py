"""Default phase context (#112): what every automated writer, reviewer and correction prompt carries of the task's
existing checkpoint, evidence and review records, built deterministically from the canonical stores and nothing else.

The context is a projection, never another store: it reads the task checkpoint's compact view
(task_checkpoint.compact_context, through the board), the ticket, the task graph's recorded reviews and their own
evidence files, and writes nothing. The ticket, board and graph stay authoritative and win over the handoff; the
context grants nothing and advances no gate. It is tailored by role:

  * the writer gets the handoff's next action, decisions, invariants, relevant files, plan and open questions;
  * the independent reviewer gets the writer's recorded changes, relevant files, open questions and decisions,
    plus constraints, failed approaches and revision-bound reported verification,
    labelled as the author's unverified claims: independent inspection is required and no claim settles a criterion;
  * the correction gets the approved remaining scope of its cycle, each actionable finding's recorded closure
    condition (the review evidence's own, else the checkpoint handoff's for the same finding; a shared criterion is
    not identity), the findings whose resolution the checkpoint handoff records, with the earlier review of this
    cycle that recorded each one where there is one and the statement that none does otherwise (so a fresh or
    continued graph with no or one earlier review still delivers them; an earlier finding the latest review merely
    no longer lists is named as such, not treated as resolved, and a finding the latest review still lists stays
    open whatever the handoff records), the findings a correction of this cycle already failed to resolve
    (failed_approaches), and the handoff's decisions, failed approaches, verified results with the code revision
    they hold for, invariants and relevant files. The writer gets those failed approaches and verified results too.

Required content is never discarded: the checkpoint's status (absent, unreadable or changed since its handoff), the
handoff's unresolved review findings, the ticket's evidence references with their statuses, handoff evidence that
is missing, the approved remaining scope, closure conditions and resolved-finding evidence. Only the handoff's
supplementary fields and its usable evidence references are bounded, together, to a fixed number of UTF-8 bytes per
role; an item or reference that does not fit stays whole and is replaced by an explicit overflow count and the
retrieval command for the complete checkpoint. Absent records are named as absent, never reconstructed. No
transcript, log or diff is ever included; evidence stays pointers.

Identical inputs give byte-identical context and the same `version` (a digest of the rendered sections, the
authoritative ticket fields, the review answered and the current validation results, version_of); any meaningful
change to the subprocess context changes it. `bytes` and `sections` are UTF-8 byte counts of prompt text, not tokens.

    python3 -m harmony.phase_context report   # before/after prompt sizes on the fixed cases, no process or model

Standard library only. Projection is read only; the coordinator's completed-run
helper writes only through the existing revision-checked checkpoint handler.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

KIND = "harmony-phase-context/v1"
ROLES = ("writer", "reviewer", "correction")
# UTF-8 bytes each role's supplementary handoff fields may take; required content is never counted against them.
SUPPLEMENTARY_BYTES = {"writer": 6000, "reviewer": 3000, "correction": 6000}
# The handoff fields each role gets, most relevant first; each item whole or counted in the overflow.
FIELDS = {
    "writer": ("next_action", "decisions", "failed_approaches", "verified", "code_revision", "invariants",
               "relevant_files", "plan", "open_questions", "phase"),
    "reviewer": ("invariants", "failed_approaches", "verified", "changes", "relevant_files",
                 "open_questions", "decisions"),
    "correction": ("changes", "decisions", "failed_approaches", "verified", "code_revision", "invariants", "relevant_files",
                   "next_action", "open_questions"),
}
UNIT = "UTF-8 bytes of prompt text; not tokens"
UNRESOLVED = ("", "unresolved", "open", "pending", "todo")


def retrieval(task_id: object) -> str:
    return f"`nlh --project . task checkpoint get --task-id {task_id} --force --json`"


def _words(value: object) -> str:
    return " ".join(str(value or "").split())


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def checkpoint_view(board, task_id: int) -> tuple[dict | None, str | None]:
    """The compact checkpoint view, read only; (None, why) when the checkpoint is unreadable (it is never repaired)."""
    from harmony import context_budget  # noqa: PLC0415 - shared read-only seam

    return context_budget._checkpoint_view(board, task_id)


def refresh_completed(board, task_id: int, attempt: dict | None, runs_dir: Path) -> str:
    """Record a completed writer's claims using the existing revision-checked checkpoint.

    Called at settlement and before receiving prompts, so a crash between graph
    settlement and this write is recoverable. No model, inferred verification or
    assumed handoff filename. One conflict reread merges with newer context;
    persistent conflict/unreadable context is reported in the receiving prompt.
    """
    from harmony import task_execution as te
    import re

    if not attempt or attempt.get("role") not in ("writer", "correction") or attempt.get("state") != "recorded":
        return ""
    rid = attempt["run_id"]
    marker = f"Completed implementation [{rid}]"
    stream = Path(runs_dir) / f"{rid}.stream.jsonl"
    source = str(stream)
    claims, refs = [], [source]
    try:
        record = te._read_record(runs_dir, rid)
        kind, why = te.check_record(record, attempt, runs_dir, attempt.get("exit_code"))
        text = te.final_text(stream) if kind == "success" else None
        if text:
            claims.append("Writer result (unverified): " + _words(text)[:330])
            # Explicit path references from the final response, not a guessed
            # implementation-handoff filename or a scan of arbitrary files.
            paths = re.findall(r"(?<![\w/])(?:\.?[\w.-]+/)+[\w.-]+\.(?:json|md|txt|log)\b", text)
            for ref in dict.fromkeys(paths):
                if len(ref) > 500:
                    continue
                refs.append(ref)
                path = (Path(board.project_root) / ref).resolve()
                if not path.is_relative_to(Path(board.project_root).resolve()):
                    claims.append(f"Handoff {ref}: outside project; not read.")
                    continue
                try:
                    if path.stat().st_size > 65536:
                        claims.append(f"Handoff {ref}: too large for compact context; retrieve separately.")
                    elif path.suffix == ".json":
                        value = json.loads(path.read_text(encoding="utf-8"))
                        if not isinstance(value, dict):
                            raise ValueError("not an object")
                        for key in ("summary", "verification_limits", "verification", "risks", "next_action"):
                            if value.get(key):
                                claims.append(f"Writer handoff {key} (unverified): " + _words(value[key])[:330])
                    else:
                        claims.append(f"Writer evidence pointer (unverified): {ref}")
                except (OSError, ValueError, UnicodeError):
                    claims.append(f"Handoff {ref}: missing, unreadable or malformed; do not infer its contents.")
        else:
            claims.append("Writer result unavailable: no usable recorded final response; inspect the source record.")
    except (OSError, ValueError, UnicodeError):
        claims.append("Writer result unavailable: recorded source missing or malformed; no result inferred.")
    claims.append("Verification limits are writer claims only; canonical validation and independent review remain required.")
    # The checkpoint's own item/byte bounds remain authoritative. Overflow is
    # explicit and the complete public response remains in the recorder stream.
    entries = [(marker + ": " + c)[:590] for c in claims[:8]]
    if len(claims) > 8:
        entries[-1] = marker + f": additional handoff claims not projected; full result: {source}"
    fallback = "\n".join(entries) + f"\nFull public result: {source}.\n"
    first_action = None
    for retry in range(2):
        view, why = checkpoint_view(board, task_id)
        if why:
            return f"\nCompleted-run checkpoint refresh unavailable ({_words(why)[:200]}).\n" + fallback
        handoff = (view or {}).get("handoff") or {}
        if any(str(c).startswith(marker + ":") for c in handoff.get("changes") or []):
            return ""
        action = handoff.get("next_action")
        if retry == 0:
            first_action = action
        changes = entries + [c for c in handoff.get("changes") or [] if not str(c).startswith("Completed implementation [")]
        patch = {"changes": changes, "evidence_refs": list(dict.fromkeys([*(handoff.get("evidence_refs") or []), *refs])),
                 # Existing verified/failed results keep their original binding;
                 # these new writer claims have their own run/stream identity.
                 "code_revision": handoff.get("code_revision") or "checkout " + str(attempt.get("checkout_after") or "unknown")}
        obsolete = bool(re.search(r"let current implementation finish|wait for (?:the )?(?:current )?implementation", str(action), re.I))
        if action == first_action and obsolete:
            patch["next_action"] = "Implementation phase finished; collect current validation and independently review the result. Corrections remain bounded by approved scope and actionable findings."
        try:
            board.update_checkpoint(task_id, patch, expected_revision=((view or {}).get("checkpoint") or {}).get("revision", 0))
            return ""
        except te.store.StoreError as exc:
            if getattr(exc, "stored_revision", None) is not None and retry == 0:
                continue
            return f"\nCompleted-run checkpoint refresh not saved ({_words(exc)[:200]}). Newer checkpoint state is preserved.\n" + fallback
    return ""


def _status(role: str, view: dict | None, why: str | None, task_id: object, complete_ref=None) -> str:
    """The required line about the checkpoint itself: absent, unreadable, or its revision and what changed since."""
    if view is None:
        return (f"Task checkpoint: unreadable ({why}); it is left as is and never repaired by a phase. "
                f"Complete: {complete_ref or retrieval(task_id)}.\n")
    checkpoint = view.get("checkpoint")
    if checkpoint is None:
        return "Task checkpoint: none is recorded for this task yet; there is no earlier handoff.\n"
    stale = [str(s) for s in view.get("stale_since_handoff") or []]
    changed = (f" The ticket or graph changed since this handoff was written ({', '.join(stale)}): the ticket, "
               "board and graph win." if stale else "")
    complete = f" Complete: {complete_ref or retrieval(task_id)}."
    if role == "reviewer":
        return (f"Writer's checkpoint handoff (revision {checkpoint.get('revision')}): the author's own unverified "
                "claims. Inspect the change yourself; no claim here settles a criterion or establishes a pass, and "
                f"nothing here grants execution or widens the approved scope.{changed}{complete}\n")
    return (f"Task checkpoint handoff (revision {checkpoint.get('revision')}): the ticket, board and graph are "
            f"authoritative and win over it; nothing here grants execution or widens the approved scope."
            f"{changed}{complete}\n")


def _findings(view: dict | None) -> list[dict]:
    handoff = (view or {}).get("handoff") or {}
    return [f for f in handoff.get("review_findings") or [] if isinstance(f, dict) and f.get("id")]


def _unresolved(view: dict | None) -> str:
    """Required for every role: the handoff's review findings recorded without a resolution."""
    open_ = [f for f in _findings(view) if _words(f.get("resolution")).lower() in UNRESOLVED]
    if not open_:
        return ""
    return ("Unresolved findings recorded in the handoff (not settled by anything here):\n"
            + "".join(f"- {f['id']}: {_words(f.get('summary')) or 'no summary recorded'}\n" for f in open_))


def _supplementary(role: str, view: dict | None, task_id: object, usable: list[str] = (), complete_ref=None) -> tuple[str, list[str]]:
    """The role's handoff fields, most relevant first, then the handoff's usable evidence references (`usable`, each
    with its status), every item or reference whole within the role's one byte bound; what does not fit is counted
    in an explicit overflow line that names where the complete checkpoint is. (text, overflow)."""
    handoff = (view or {}).get("handoff") or {}
    room = SUPPLEMENTARY_BYTES[role]
    lines: list[str] = []
    overflow: list[str] = []

    def fit(head: str, parts: list[str], tail: str = "") -> list[str]:
        """The leading parts that fit, whole; the head and tail are counted with the first part."""
        kept: list[str] = []
        nonlocal room
        for part in parts:
            needed = _size(part) + (_size(head) + _size(tail) if not kept else 0)
            if needed > room:
                break
            room -= needed
            kept.append(part)
        return kept

    for key in FIELDS[role]:
        value = handoff.get(key)
        items = [value] if isinstance(value, str) else [v for v in value if isinstance(v, str)] \
            if isinstance(value, list) else []
        items = [i for i in map(_words, items) if i]
        if not items:
            continue
        label = ("reported verification (unverified)" if role == "reviewer" and key == "verified"
                 else key.replace("_", " "))
        listed = isinstance(value, list)
        head = f"- {label}:" + ("\n" if listed else " ")
        kept = fit(head, [f"  - {item}\n" if listed else f"{item}\n" for item in items])
        if kept:
            lines.append(head + "".join(kept))
        more = len(items) - len(kept)
        if more:
            overflow.append(f"{label}: {more} of {len(items)} item(s) not shown")
    refs = [r for r in usable if r]
    if refs:  # the references the handoff adds that are usable; counted like any supplementary item, each whole
        head, tail = "Handoff evidence: ", "\n"
        kept = fit(head, [refs[0], *(", " + r for r in refs[1:])], tail)
        if kept:
            lines.append(head + "".join(kept) + tail)
        more = len(refs) - len(kept)
        if more:
            overflow.append(f"handoff evidence: {more} of {len(refs)} reference(s) not shown")
    text = "".join(lines)
    if overflow:
        text += ("Handoff overflow (bounded supplementary context; nothing required was dropped): "
                 + "; ".join(overflow) + f". Complete: {complete_ref or retrieval(task_id)}.\n")
    return text, overflow


def _evidence(view: dict | None, ticket: dict | None) -> tuple[str, list[str]]:
    """(required: the ticket's evidence references with statuses and the handoff's missing ones; supplementary: the
    handoff's usable references, each with its status, for _supplementary to bound). Statuses come from the
    checkpoint view, as context_budget._evidence_parts reads them; contents are never read."""
    from harmony import context_budget  # noqa: PLC0415

    required = context_budget._ticket_evidence(view, ticket)
    if view is None:
        return required, []
    missing, _ = context_budget._evidence_parts(view, ticket)
    _, refs = context_budget._evidence_refs(view, ticket)
    statuses = context_budget._statuses(view)
    usable = [context_budget._ref_status(r, statuses.get(r)) for r in refs
              if statuses.get(r) in ("present", "not-a-path")]
    return required + missing, usable


def remaining_scope(ticket: dict | None) -> str:
    """Required for a correction: the approved remaining scope its cycle runs under, or that none is recorded."""
    continuation = (ticket or {}).get("execution_continuation")
    scope = continuation.get("scope") if isinstance(continuation, dict) else None
    if isinstance(scope, str) and scope.strip():
        return ("Approved remaining scope (binding for this correction; the ticket scope above is context, not an "
                f"instruction to implement the original task again): {_words(scope)}\n")
    return ("Approved remaining scope: none recorded for this cycle (an ordinary Start authorized the ticket scope "
            "above). This correction answers the findings listed, not the whole task again.\n")


def actionable(review: dict | None) -> list[dict]:
    """The code findings a correction answers, in the order the prompt lists them: refuted claims are not among them
    (task_execution.routed_findings), nor missing evidence Harmony collects itself, nor decisions for a human."""
    from harmony import task_execution as te  # noqa: PLC0415 - imports this module

    review = review or {}
    claims = [c for c in review.get("claims") or [] if isinstance(c, dict)]
    findings = te.routed_findings(review.get("findings") or [], claims)
    refuted = {c.get("finding") for c in claims if c.get("verdict") == "refuted"}
    return [f for i, f in enumerate(findings) if f.get("kind") == "code" and i not in refuted]


def _same_finding(recorded: dict, finding: dict) -> bool:
    """Finding identity between a checkpoint handoff finding and a review finding: the same summary text (spacing
    and case aside). A shared criterion alone is not identity; unrelated defects share criteria."""
    summary = _words(finding.get("summary")).lower()
    return bool(summary) and _words(recorded.get("summary")).lower() == summary


def _recorded_resolution(recorded: dict) -> str:
    """The handoff finding's recorded resolution text, or "" when it records none (or only that it is unresolved)."""
    resolution = _words(recorded.get("resolution"))
    return resolution if resolution.lower() not in UNRESOLVED else ""


def closure_condition(finding: dict, review: dict | None, view: dict | None) -> str | None:
    """A finding's recorded closure condition, or None when none is recorded: the review evidence's own `closure` or
    `resolution` text (task_execution.CLOSURE_KEYS, kept by typed_findings), else the checkpoint handoff's review
    finding that is the same finding (_same_finding) and records a resolution. Nothing is inferred: a handoff finding
    that merely shares the criterion is not this finding."""
    for key in ("closure", "resolution"):
        value = finding.get(key)
        if isinstance(value, str) and value.strip():
            return f"recorded in the review evidence: {_words(value)}"
    for recorded in _findings(view):
        resolution = _recorded_resolution(recorded)
        if resolution and _same_finding(recorded, finding):
            return f"recorded in the checkpoint handoff ({recorded['id']}): {resolution}"
    return None


def closures(review: dict | None, view: dict | None) -> str:
    """Required for a correction: each actionable finding with its recorded closure condition, or that none is. A
    failed validation types checks, not findings: its recorded closure is each failed check passing."""
    if (review or {}).get("source") == "validation":
        failures = [f for f in review.get("failures") or [] if isinstance(f, dict) and f.get("id")]
        if failures:
            return ("Failed validation: the recorded closure of each failed check is that check passing on the "
                    "corrected checkout:\n" + "".join(f"- {f['id']}" + (f" (log {f['log']})" if f.get("log") else "")
                                                     + "\n" for f in failures))
        checks = [c for c in review.get("checks") or [] if isinstance(c, str)]
        if checks:
            return "Failed validation: closure is the recorded failed check(s) passing: " + ", ".join(checks) + ".\n"
        return "Failed validation: no failed check is recorded in its evidence; see its summary.\n"
    findings = actionable(review)
    if not findings:
        return "Actionable findings: none typed in the latest review; correct what its summary states.\n"
    lines = []
    for index, finding in enumerate(findings, 1):
        condition = closure_condition(finding, review, view)
        lines.append(f"- finding {index} ({finding.get('criterion')}): "
                     + (f"closure {condition}" if condition else
                        f"closure condition: none recorded (not reconstructed); the next independent review judges "
                        f"it against {finding.get('criterion')}"))
    return "Actionable findings and their recorded closure conditions:\n" + "\n".join(lines) + "\n"


def _recorded_findings(board, graph: dict, node: dict) -> tuple[list[dict] | None, str | None, str | None]:
    """(a recorded review's typed findings, its evidence path, why none): None findings for an unreadable record or a
    failed validation (which types checks, not findings)."""
    import task_graph  # noqa: PLC0415 - the task-board package path, as task_execution imports it
    from harmony import task_execution as te  # noqa: PLC0415

    refs = task_graph.own_review_refs(graph, node)
    for ref in reversed(refs):
        try:
            doc = json.loads((Path(board.project_root) / ref).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("verdict") not in ("pass", "fail"):
            continue
        if doc.get("source") == "validation":
            return None, ref, "a failed validation records checks, not typed findings"
        typed = te.typed_findings(doc.get("findings")) if "findings" in doc else None
        return typed if typed is not None else [], ref, None if typed is not None else "no typed findings recorded"
    return None, refs[-1] if refs else None, "its evidence is unreadable"


def resolved(board, graph: dict | None, review: dict | None, view: dict | None = None) -> str:
    """Required for a correction: the findings whose resolution the checkpoint handoff records (its review findings
    with a resolution), each with its applicable evidence: the earlier review of this graph that recorded the same
    finding (_same_finding) and that review's evidence file, or the statement that no review of this cycle records
    it (a fresh or continued graph with no or one earlier review, or a finding carried over from an earlier cycle),
    in which case the checkpoint record is the only one. The latest review still listing a finding keeps it open
    whatever the handoff records, and that is said. Resolution is never inferred: an earlier finding the latest
    review no longer lists, with no recorded resolution, is named as such and not treated as resolved (a reworded
    finding may still be open). When the latest record is a failed validation or has no typed findings, or an
    earlier record cannot be read, that is said instead."""
    reviews = [n for n in (graph or {}).get("nodes") or [] if n.get("type") == "review"
               and n.get("state") == "completed"]
    latest = review or {}
    validation = latest.get("source") == "validation"
    comparable = not validation and isinstance(latest.get("findings"), list)
    listed = [f for f in latest["findings"] if isinstance(f, dict)] if comparable else []
    now = {_key(f) for f in listed}
    handoff = [r for r in _findings(view) if _recorded_resolution(r)]
    resolved_, unlisted, unknown, seen, carried = [], [], [], set(), []
    for node in reviews[:-1]:
        findings, ref, why = _recorded_findings(board, graph, node)
        if findings is None:
            unknown.append(f"{node.get('id')}: {why}" + (f" ({ref})" if ref else ""))
            continue
        for f in findings:
            key = _key(f)
            if key in seen or key in now:  # still listed by the latest review: open, whatever else is recorded
                continue
            seen.add(key)
            where = f"recorded by {node.get('id')}, {ref}"
            record = next((r for r in handoff if _same_finding(r, f)), None)
            if record is not None:
                carried.append(record)
                resolved_.append(f"- {f.get('criterion')}: {f.get('summary')} ({where}; resolution recorded in the "
                                 f"checkpoint handoff ({record['id']}): {_recorded_resolution(record)})")
            elif comparable:
                unlisted.append(f"- {f.get('criterion')}: {f.get('summary')} ({where}; not listed by the latest "
                                f"review, {latest.get('evidence') or 'its evidence'})")
    # The handoff's other recorded resolutions: no earlier review of this cycle records the finding (none exists on
    # a fresh or continued graph, or it was recorded in an earlier cycle), so the checkpoint record is delivered as
    # the only one, unless the latest review still lists the finding, which keeps it open.
    still_open = []
    for record in handoff:
        if any(record is c for c in carried):
            continue
        summary = _words(record.get("summary")) or "no summary recorded"
        if any(_same_finding(record, f) for f in listed):
            still_open.append(f"- {record['id']}: {summary}")
        else:
            resolved_.append(f"- {record['id']}: {summary} (no readable review of this cycle records it; resolution "
                             f"recorded in the checkpoint handoff ({record['id']}): {_recorded_resolution(record)})")
    text = ""
    if resolved_:
        text += "Resolved findings (resolution recorded in the checkpoint handoff):\n" + "\n".join(resolved_) + "\n"
    elif len(reviews) < 2 and not handoff:
        text += "Resolved findings: none recorded (no earlier review in this cycle).\n"
    else:
        text += "Resolved findings: none recorded.\n"
    if still_open:
        text += ("Findings the checkpoint handoff records as resolved that the latest review still lists (open; the "
                 "review's finding stands, not the handoff's resolution):\n" + "\n".join(still_open) + "\n")
    if len(reviews) >= 2 or handoff:  # there is something whose listing by the latest record matters
        if validation:
            text += ("The latest record is a failed validation, which types checks, not findings: whether earlier "
                     "findings are still listed cannot be established.\n")
        elif not comparable:
            text += ("The latest review records no typed findings: whether earlier findings are still listed cannot "
                     "be established.\n")
    if unlisted:
        text += ("Earlier findings the latest review no longer lists, with no recorded resolution (not treated as "
                 "resolved; a reworded finding may still be open):\n" + "\n".join(unlisted) + "\n")
    if unknown:
        text += "Earlier reviews whose findings cannot be compared: " + "; ".join(unknown) + ".\n"
    return text


def failed_approaches(board, graph: dict | None) -> str:
    """Required for a correction: each code finding a correction of this cycle did not resolve, with the review that
    recorded it, the correction between and the later review that still reports it (the same kind and criterion and
    the same finding, task_recovery.same_text), so the next attempt takes a different approach or names its blocker
    instead of repeating an investigation. Drawn only from the graph's recorded reviews and their own evidence; a
    review whose findings cannot be read breaks the chain rather than being guessed."""
    from harmony import task_recovery  # noqa: PLC0415

    lines, previous, corrected = [], None, False
    for node in (graph or {}).get("nodes") or []:
        if node.get("state") != "completed":
            continue
        if node.get("type") == "correct":
            corrected = True
            continue
        if node.get("type") != "review":
            continue
        findings, ref, _ = _recorded_findings(board, graph, node)
        if findings is None:
            previous, corrected = None, False
            continue
        if previous is not None and corrected:
            for f in findings:
                if f.get("kind") == "code" and any(
                        p.get("kind") == "code" and p.get("criterion") == f.get("criterion")
                        and task_recovery.same_text(p.get("summary"), f.get("summary")) for p in previous[1]):
                    lines.append(f"- {f.get('criterion')}: {_words(f.get('summary'))[:300]} (recorded by "
                                 f"{previous[0].get('id')}; the correction after it did not resolve it; still reported "
                                 f"by {node.get('id')}, {ref})")
        previous, corrected = (node, findings), False
    if not lines:
        return ""
    return ("Failed approaches (findings a correction of this cycle did not resolve; do not repeat that approach: "
            "change it, or name the decision or access the finding needs):\n" + "\n".join(lines) + "\n")


def _key(finding: dict) -> tuple:
    return finding.get("kind"), finding.get("criterion"), _words(finding.get("summary")).lower()


# The ticket fields and review fields the prompt delivers beside the rendered sections; part of the version.
TICKET_VERSIONED = ("id", "title", "scope", "acceptance_criteria", "execution_continuation")
REVIEW_VERSIONED = ("verdict", "summary", "source", "findings", "claims", "failures", "checks", "evidence")


def version_of(role: str, sections: dict[str, str], ticket: dict | None, review: dict | None,
               evidence_note: str) -> str:
    """The deterministic version of everything the phase context delivers or stands beside in the subprocess prompt:
    the rendered sections, the authoritative ticket fields (scope, acceptance criteria, the approved remaining
    scope), the review a correction answers (verdict, summary, typed findings, claims, failed checks; only the
    correction prompt carries it) and the current validation results (the evidence note). Identical inputs give the
    same version; any change to one changes it."""
    body = json.dumps({"kind": KIND, "role": role, "sections": sections,
                       "ticket": {k: (ticket or {}).get(k) for k in TICKET_VERSIONED},
                       "review": {k: (review or {}).get(k) for k in REVIEW_VERSIONED} if role == "correction" else None,
                       "validation": evidence_note},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def build(board, task_id: int, role: str, ticket: dict | None, review: dict | None = None,
          graph: dict | None = None, *, view: dict | None = None, why: str | None = None,
          read_checkpoint: bool = True, evidence_note: str = "", delivery_note: str = "", integrity_note: str = "", checkpoint_path=None) -> dict:
    """The phase context for one role: {"note": prompt text, "sections": {name: UTF-8 bytes}, "overflow",
    "version", "bytes", "kind"}. Read only; `view`/`why` stand in for the checkpoint read (tests, fixed cases).
    `evidence_note` (the current validation results the prompt carries) is part of the version only."""
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    if read_checkpoint and view is None and why is None:
        view, why = checkpoint_view(board, task_id)
    direct = (f"read canonical checkpoint file `{checkpoint_path}` directly; no installed board CLI is needed"
              if checkpoint_path is not None else None)
    sections: dict[str, str] = {"checkpoint": _status(role, view, why, task_id, direct)}
    if role == "reviewer" and view is not None:
        handoff = view.get("handoff") or {}
        # Required provenance cannot be crowded out by supplementary claims. This
        # is the handoff's recorded binding, never an assertion of current truth.
        revision = _words(handoff.get("code_revision")) or "unknown (no revision recorded)"
        sections["reported_provenance"] = (
            f"Reported verification and failed approaches: recorded code revision {revision}. "
            "These remain unverified handoff claims, not independent evidence of the current checkout. "
            "Inspect referenced evidence and its revision before relying on it; a present file alone proves no result.\n")
    if role == "reviewer" and integrity_note:
        sections["verification_integrity"] = integrity_note
    if delivery_note:
        sections['completed_result'] = delivery_note
    if role == "correction":
        sections["remaining_scope"] = remaining_scope(ticket)
        sections["closures"] = closures(review, view)
        sections["resolved"] = resolved(board, graph, review, view)
        sections["failed_approaches"] = failed_approaches(board, graph)
    sections["unresolved_findings"] = _unresolved(view)
    required, usable = _evidence(view, ticket)
    sections["evidence"] = required
    handoff, overflow = _supplementary(role, view, task_id, usable, direct)
    sections["handoff"] = handoff
    note = "".join(sections.values())
    return {"kind": KIND, "note": ("\n" + note) if note else "", "overflow": overflow,
            "sections": {name: _size(text) for name, text in sections.items() if text},
            "version": version_of(role, sections, ticket, review, evidence_note), "bytes": _size(note),
            "unit": UNIT}


def metrics(context: dict | None, prompt: str) -> dict:
    """What an attempt records of its phase context, beside context_budget's estimates: sizes in UTF-8 bytes (never
    labelled tokens), section sizes, the overflow and the deterministic version."""
    out = {"prompt_bytes": _size(prompt)}
    if context:
        out["phase_context"] = {k: context[k] for k in ("kind", "version", "bytes", "sections", "overflow", "unit")}
    return out


# --------------------------------------------------------------------------
# before/after report on the fixed cases (context_budget.fixed_case): sizes only, no process, no model
# --------------------------------------------------------------------------

def report() -> dict:
    """Each fixed case at each stage: the unbudgeted prompt exactly as the worker built it before #112 (commit
    1c25e59; `build_prompt(before=True)`, which repeats the validation commands, carries no phase context and keeps
    the pre-#112 reviewer verdict contract) and the same prompt with this context, in UTF-8 bytes, with the context's
    section sizes and version. Sizes, never measured tokens."""
    from harmony import context_budget, task_execution as te  # noqa: PLC0415

    rows = []
    for name in context_budget.FIXED_CASES:
        for role in ROLES:
            case = context_budget.fixed_case(name, role)
            review = case["review"] if role == "correction" else None
            before = te.build_prompt(role, case["ticket"], review, case["settings"], evidence_note=case["note"],
                                     before=True)
            view, why = (None, "ValueError: checkpoint is missing its revision") if case["view"] is None \
                else (case["view"], None)
            context = build(case["board"], 900, role, case["ticket"], review, None, view=view, why=why,
                            evidence_note=case["note"])
            after = te.build_prompt(role, case["ticket"], review, case["settings"], evidence_note=case["note"],
                                    phase_context=context["note"])
            rows.append({"case": name, "role": role, "before_bytes": _size(before), "after_bytes": _size(after),
                         "context_bytes": context["bytes"], "sections": context["sections"],
                         "overflow": context["overflow"], "version": context["version"]})
    return {"kind": KIND + "/report", "unit": UNIT, "rows": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m harmony.phase_context", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("report", help="before/after prompt sizes on the fixed cases (bytes; no process or model)")
    args = parser.parse_args(argv)
    if args.cmd == "report":
        print(json.dumps(report(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

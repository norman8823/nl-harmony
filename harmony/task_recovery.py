"""What a failure is, from recorded evidence, and what bounds its recovery. Pure: no store, process or model.

Used only by a claim whose approved settings carry `execution.unattended`
(task_execution._drive); the records themselves stay in the workflow's existing
`recovery` entry of the execution ledger. The routing itself is the reviewer
contract's (task_execution.typed_findings / review_routing); this module only
names the classes and reads the evidence those paths need:

    class                       path                                          spends
    code_defect                 a correction (typed "code")                   a correction round
    missing_evidence            validation_pending -> collected (live_due)    validation_retries
    runtime_environment         a suite failing only on its environment       validation_retries
    transient_provider          run the phase again                           recovery_retries
    scope_permission_decision   a typed "decision", or a provider login       nothing (a human decides)

A suite's errors are a runtime problem only when every failure is an error whose
final exception names the environment (`suite_failure_class`); one assertion
failure, or one unrecognised error, keeps the whole suite a code defect.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
from pathlib import Path

CODE_DEFECT = "code_defect"
MISSING_EVIDENCE = "missing_evidence"
RUNTIME = "runtime_environment"
PROVIDER = "transient_provider"
DECISION = "scope_permission_decision"
CLASSES = (CODE_DEFECT, MISSING_EVIDENCE, RUNTIME, PROVIDER, DECISION)

_FAILURE_RE = re.compile(r"^(FAIL|ERROR): (.+)$", re.MULTILINE)
_SEPARATOR_RE = re.compile(r"^(?:={20,}|Ran \d+ tests? in .*)$", re.MULTILINE)
_EXCEPTION_RE = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Timeout|timeout|Interrupt|Exit))\b:?\s*(.*)$",
                           re.MULTILINE)
_RUNTIME_EXCEPTIONS = ("ConnectionRefusedError", "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError",
                       "TimeoutError", "socket.timeout", "socket.gaierror", "http.client.RemoteDisconnected")
_RUNTIME_MESSAGE_RE = re.compile(
    r"address already in use|no space left on device|too many open files|read-only file system"
    r"|connection refused|name or service not known|stale (?:runtime|server|companion)"
    r"|(?:no such file or directory|not found):? '?(?:node|chrome|chromium|python3)\b", re.IGNORECASE)
_MODULE_RE = re.compile(r"No module named '([A-Za-z_][\w]*)")
_ACCOUNT_RE = re.compile(r"not logged in|please run .{0,20}login|invalid api key|authentication (?:failed|error|required)"
                         r"|unauthori[sz]ed|\b401\b|\b403\b|credit balance|billing|quota exceeded", re.IGNORECASE)
_CAPACITY_RE = re.compile(r"rate.?limit|too many requests|\b429\b|\b503\b|\b529\b|overloaded|capacity"
                          r"|temporarily unavailable|timed? ?out|econnreset|connection (?:reset|refused|error)"
                          r"|network error", re.IGNORECASE)


def _failure_blocks(output: str) -> list[tuple[str, str, str]]:
    """Each failure unittest reported: (FAIL or ERROR, test, the text of its block)."""
    blocks = []
    for match in _FAILURE_RE.finditer(output):
        stop = _SEPARATOR_RE.search(output, match.end())
        blocks.append((match.group(1), match.group(2).strip(), output[match.end():stop.start() if stop else None]))
    return blocks


def failing_tests(output: str) -> list[str]:
    return sorted({test for _, test, _ in _failure_blocks(output)})


def failure_signature(output: str) -> str:
    """Native exceptions and failed test details, excluding durations and the wrapper's generic assertion."""
    details = [line.strip() for line in output.splitlines()
               if (re.match(r'^(?:E\s+|FAILED |[A-Za-z_][\w.]*(?:Error|Exception):)', line)
                   and 'Existing project check failed' not in line)]
    return '\n'.join(details)[:4000]


_TOOLS = r"(?:npm|node|sha256sum|psql|postgres|python3?(?:\.\d+)?)"
_MISSING_TOOL = re.compile(r"\b" + _TOOLS + r"\b(?: not found on PATH|.*(?:not found|No such file or directory))", re.I)
_LAUNCH_TOOL = re.compile(r"(?:execvp\(\) of|env:) [^\n]*[/' ]" + _TOOLS + r"[' :][^\n]*(?:No such file or directory|not found)", re.I)


def _environment_exception(name: str, message: str) -> bool:
    return (name in _RUNTIME_EXCEPTIONS or bool(_RUNTIME_MESSAGE_RE.search(message))
            or bool(_MISSING_TOOL.search(message))
            or bool(re.search(r"(?:EPERM|EACCES|operation not permitted|permission denied).*node_modules/\.(?:vite(?:-temp)?|vitest)(?:/|'|$)", message, re.I)))


def _wrapped_environment(output: str) -> bool:
    """Read a custom wrapper's native diagnostics, never its generic RuntimeError.

    Exact tool launch errors and pytest.fail capability checks are environmental.
    A real/mixed assertion, unknown failure, or unverifiable wrapper stays code.
    """
    blocks = _failure_blocks(output)
    if len(blocks) != 1 or blocks[0][0] != 'ERROR':
        return False
    native = output[:_FAILURE_RE.search(output).start()]
    if re.search(r'^(?:E\s+AssertionError|FAIL:)', native, re.M):
        return False
    failed = re.findall(r'^FAILED [^\n]+', native, re.M)
    if failed:
        sections = re.split(r'^_{5,} [^\n]+ _{5,}\s*$', native, flags=re.M)[1:]
        if len(sections) != len(failed):
            return False
        for section in sections:
            errors = re.findall(r'^E\s+([A-Za-z_][\w.]*):\s*(.*)$', section, re.M)
            if not errors or not _environment_exception(*errors[-1]):
                return False
        return True
    # Startup failed before the native runner could execute any test. Do not
    # infer a pass from it, and do not reinterpret a native assertion failure.
    return bool(_LAUNCH_TOOL.search(native) or re.search(
        r'(?:EPERM|EACCES|operation not permitted|permission denied)[^\n]*node_modules/\.(?:vite(?:-temp)?|vitest)(?:/|\x27|$)', native, re.I))


def _names_the_environment(block: str, project_root: Path | None) -> bool:
    found = _EXCEPTION_RE.findall(block)
    if not found:
        return False
    name, message = found[-1]
    if _environment_exception(name, message):
        return True
    module = _MODULE_RE.search(message) if name in ("ModuleNotFoundError", "ImportError") else None
    if module and project_root is not None:  # an import of the project's own code is the code's defect
        root = Path(project_root)
        return not ((root / module.group(1)).exists() or (root / f"{module.group(1)}.py").exists())
    return False


def suite_failure_class(output: str, project_root: Path | None = None) -> str:
    """A failing suite's class. RUNTIME only when every reported failure is an error naming the environment."""
    # Generated adapters preserve the native runner's output. Their own assertion reports the subprocess
    # status; it is not evidence that an assertion failed in the project. Never unwrap a mixed failure.
    if _wrapped_environment(output):
        return RUNTIME
    outer = _failure_blocks(output)
    adapter = (len(outer) == 1 and outer[0][0] == 'FAIL'
               and re.fullmatch(r'test_existing_project_checks \(test_project_[a-f0-9]+\.ProjectChecks\.test_existing_project_checks\)', outer[0][1])
               and re.search(r'AssertionError: -?\d+ != 0 : Existing project check failed', outer[0][2]))
    if adapter:
        framed = re.findall(r'HARMONY_PROJECT_CHECK_BEGIN\n(.*?)\nHARMONY_PROJECT_CHECK_END exit_code=(-?\d+)\n',
                            output, re.S)
        if len(framed) == 1 and int(framed[0][1]) != 0:
            output = framed[0][0]
        elif 'HARMONY_PROJECT_CHECK_BEGIN' not in output:
            # Existing approved runs may still hold the original stock adapter. Preserve their terms and read
            # its native output, before the wrapper's only FAIL block, by the same conservative rule.
            output = output[:_FAILURE_RE.search(output).start()]
        else:
            return CODE_DEFECT
    blocks = _failure_blocks(output)
    if blocks and all(kind == "ERROR" and _names_the_environment(text, project_root) for kind, _, text in blocks):
        return RUNTIME
    # Pytest collection errors have a different shape from unittest. Recognise every error section and refuse
    # to turn a mixed assertion/import failure or an unreadable collection failure into environment recovery.
    sections = re.split(r'^_+ ERROR (?:collecting|at (?:setup|teardown) of) .*?_+\s*$', output, flags=re.M)[1:]
    if not blocks and sections and not re.search(r'\bFAILED\b|\b\d+ failed\b', output):
        if all(_names_the_environment(re.sub(r'^E\s+', '', s, flags=re.M), project_root) for s in sections):
            return RUNTIME
    return CODE_DEFECT


def provider_failure(text: str | None) -> dict:
    """A provider run that ended without a usable result, from its own final output: {class, retryable, why}.

    An account or login problem cannot be fixed by running again; everything else stays a bounded retry.
    """
    text = text or ""
    if _ACCOUNT_RE.search(text):
        return {"class": DECISION, "retryable": False, "why": "the provider reported an account, login or quota problem"}
    if _CAPACITY_RE.search(text):
        return {"class": PROVIDER, "retryable": True, "why": "the provider reported capacity or a connection problem"}
    return {"class": PROVIDER, "retryable": True, "why": "the run ended without a usable result"}


# Words that restate a finding without changing it ("still", "again"); never a negation or a name
_RESTATING = frozenset({"a", "an", "the", "still", "again", "yet", "now", "also", "currently", "remains", "remain",
                        "continues", "continue", "to"})
_WORD_RE = re.compile(r"[a-z0-9]+(?:[_#./-][a-z0-9]+)*")
# Words that state a finding's condition: one more, fewer or different and it is another finding, however alike
# the rest reads ("n't" is read as "not")
_CONDITION = frozenset({"not", "no", "never", "without", "none", "nor", "neither", "cannot", "unless", "except",
                        "only", "all", "any", "every", "before", "after", "above", "below", "more", "less", "fewer",
                        "true", "false", "pass", "passes", "passed", "fail", "fails", "failed", "missing", "empty",
                        "enabled", "disabled", "allowed", "refused", "same", "different"})
SAME_FINDING_RATIO = 0.85  # how alike two findings' other words must read (difflib ratio) to be one restated finding
# Words that only carry a restatement's grammar: one replaced by another (or by nothing) changes no substance
_FILLER = frozenset({"is", "are", "was", "were", "be", "being", "been", "has", "have", "had", "does", "do", "did",
                     "it", "its", "this", "that", "these", "those", "which", "there", "here", "and", "so", "then"})
# Words that only emphasise a restatement ("the whole conversation"): added, left out or replaced, they narrow or
# widen nothing. Any other word of substance added or left out does ("during shutdown", "partial")
_EMPHASIS = frozenset({"whole", "entire", "entirely", "full", "fully", "complete", "completely", "really", "actually",
                       "clearly", "obviously", "evidently", "indeed", "very", "just", "even", "simply", "thus",
                       "therefore", "hence", "however", "consequently"})
_INFLECTIONS = frozenset({"", "e", "s", "es", "d", "ed", "ing", "er", "ers", "ly"})


def _finding_words(text: object) -> list[str]:
    text = re.sub(r"n['’]t\b", " not", str(text or "").lower())
    return [w for w in _WORD_RE.findall(text) if w not in _RESTATING]


def _anchors(words: list[str]) -> list[str]:
    """A finding's identifiers (any word with a digit or a joined name or path: queue.py, update_checkpoint, AC2)
    and condition words, which a restatement keeps exactly (in any order)."""
    return sorted(w for w in words if w in _CONDITION or any(c.isdigit() for c in w) or re.search(r"[_#./-]", w))


def _inflected(first: str, second: str) -> bool:
    """Whether two words are one word, inflected (drops, dropped, dropping): the same stem of three or more letters
    followed only by an inflection, after a doubled final consonant."""
    if first == second:
        return True
    stem = len(os.path.commonprefix((first, second)))

    def inflection(rest: str) -> bool:
        return (rest[1:] if rest[:1] == first[stem - 1:stem] else rest) in _INFLECTIONS

    return stem >= 3 and inflection(first[stem:]) and inflection(second[stem:])


def _substituted(a: list[str], b: list[str]) -> bool:
    """Whether one finding (its words, _finding_words) states a different thing of substance than the other, grammar
    (_FILLER), emphasis (_EMPHASIS) and inflections aside: a replaced word (stdout for stderr, read for write) with no
    form of it in the replacement; or a word added or left out that is not the same word moved, one for one, from
    elsewhere in the diff, so a target or condition narrowed or widened (stdout and stderr to stderr; on cancellation
    to on cancellation during shutdown, even when another clause already says on cancellation) is another finding, and
    a reordered list or added emphasis ("the whole conversation") the same one."""
    left_out, added = [], []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        old = [w for w in a[i1:i2] if w not in _FILLER and w not in _EMPHASIS]
        new = [w for w in b[j1:j2] if w not in _FILLER and w not in _EMPHASIS]
        if op == "replace":
            if not all(any(_inflected(w, v) for v in new) for w in old) \
                    or not all(any(_inflected(v, w) for w in old) for v in new):
                return True
            continue
        (left_out if op == "delete" else added).extend(old + new)
    for word in left_out:  # a moved word is left out in one place and added in another; anything else is substance
        moved = next((v for v in added if _inflected(word, v) or _inflected(v, word)), None)
        if moved is None:
            return True
        added.remove(moved)
    return bool(added)


def same_text(first: object, second: object) -> bool:
    """Whether two finding texts state the same thing: the same words, case, punctuation and restating words aside,
    or nearly so (SAME_FINDING_RATIO), with exactly the same identifiers and condition words (_anchors) and no word
    of substance substituted, added or left out (_substituted). A different name, number, path, negation or plain
    word in its place (stdout for stderr), or one target or condition fewer or more (stdout and stderr, then stderr;
    on cancellation, then on cancellation during shutdown), keeps two findings apart however long they are."""
    a, b = _finding_words(first), _finding_words(second)
    if not a or not b:
        return False
    if a == b:
        return True
    return _anchors(a) == _anchors(b) and _same_conditions(first, second) and not _substituted(a, b) \
        and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= SAME_FINDING_RATIO


def _same_conditions(first: object, second: object) -> bool:
    """Keep a condition attached to its target. Moving the same words between clauses is progress,
    not a paraphrase. Unknown paraphrases conservatively remain distinct; no semantic model is used."""
    conditional = re.compile(r"\b(?:during|when|while|on|under|before|after|unless|except|if)\b", re.I)
    if not (conditional.search(str(first)) or conditional.search(str(second))):
        return True
    def clauses(text):
        # A conjunction in a target list (stdout and stderr when ...) is not
        # a boundary. Split only where each side carries its own condition.
        for boundary in re.finditer(r"[;,\n]+|(?<=[.!?])\s+|\b(?:and|or)\b", text):
            left, right = text[:boundary.start()], text[boundary.end():]
            if conditional.search(left) and conditional.search(right):
                return clauses(left) + clauses(right)
        return [[w for w in _finding_words(text) if w not in _FILLER and w not in _EMPHASIS]]
    def same_clause(left, right):
        # Once a condition starts, preserve its order relative to subsequent
        # targets too. Unrecognized conjunctions must not turn moved conditions
        # into an equivalent word bag. Target lists before it may still reorder.
        def condition_tail(words):
            return next((words[i:] for i, word in enumerate(words) if conditional.fullmatch(word)), [])
        left_tail, right_tail = condition_tail(left), condition_tail(right)
        if len(left_tail) != len(right_tail) or not all(
                _inflected(a, b) for a, b in zip(left_tail, right_tail)):
            return False
        remaining = list(right)
        for word in left:
            match = next((i for i, other in enumerate(remaining) if _inflected(word, other)), None)
            if match is None:
                return False
            remaining.pop(match)
        return not remaining
    remaining = clauses(str(second).lower())
    for clause in clauses(str(first).lower()):
        match = next((i for i, other in enumerate(remaining) if same_clause(clause, other)), None)
        if match is None:
            return False
        remaining.pop(match)
    return not remaining


def same_failure(first: tuple | None, second: tuple | None) -> bool:
    """Whether two recorded failed judgements found the same thing, so the work between them made no progress on it.

    A review is (summary, typed findings as (kind, criterion, summary)): with typed findings, each of one matches one
    of the other of the same kind and criterion whose text is the same finding (same_text), and neither has one more;
    without, the summaries are. A failed validation is ("validation", its checks and failing tests): exactly equal.
    Unknown (None) is never the same, so unreadable evidence never stops work."""
    if first is None or second is None:
        return False
    if first == second:
        return True
    if "validation" in (first[0], second[0]):
        return False
    (summary_a, findings_a), (summary_b, findings_b) = first, second
    if not (findings_a or findings_b):
        return same_text(summary_a, summary_b)
    if len(findings_a) != len(findings_b):
        return False
    remaining = list(findings_b)
    for kind, criterion, summary in findings_a:
        match = next((f for f in remaining if f[0] == kind and f[1] == criterion and same_text(f[2], summary)), None)
        if match is None:
            return False
        remaining.remove(match)
    return True


def diagnosis_note(finding: str, rounds: int) -> str:
    """The targeted diagnosis a correction gets when the review after the last one repeated its finding exactly,
    although that correction changed the checkout."""
    return ("\nTargeted diagnosis: the review's finding is unchanged after " + str(rounds) + " correction round(s), "
            "although the last correction changed the checkout: " + " ".join(str(finding).split())[:800] + ". Do not "
            "repeat the previous approach. Reproduce the finding, find its root cause and correct that. If it cannot "
            "be fixed within the approved scope, say exactly what decision or access it needs instead of changing "
            "unrelated code. This is the finding's one diagnosis: if the next review still reports it, automatic "
            "corrections stop and it is surfaced as a blocker; change the approach rather than its wording.\n")


def _measured(value: object) -> bool:
    """A usable measurement: a finite, non-negative number. NaN, infinity or a negative figure is unknown."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def usage(records: list[dict | None]) -> dict:
    """What the workflow's provider runs used, from their own recorder records. Unknown is reported, never zero."""
    seconds, usd, unknown_time, unknown_cost = 0.0, 0.0, 0, 0
    for record in records:
        record = record if isinstance(record, dict) else {}
        if record.get("status") == "launch_failed":  # the provider never started, so it used nothing
            continue
        wall = ((record.get("duration_ms") or {}).get("wall") or {}).get("value")
        if _measured(wall):
            seconds += wall / 1000
        else:
            unknown_time += 1
        cost = ((record.get("cost") or {}).get("estimated_list_cost_usd") or {}).get("value")
        if _measured(cost):
            usd += cost
        else:
            unknown_cost += 1
    return {"minutes": round(seconds / 60, 2), "usd": round(usd, 4), "runs_without_time": unknown_time,
            "runs_without_cost": unknown_cost}


def budget_problem(budget: dict | None, used: dict) -> str | None:
    """Why the approved time or spend budget does not cover another provider start, or None.

    An unknown is never read as nothing used: at least one approved limit must have measured every run so far, or
    no limit bounds the next start. With both limits, the one that measured every run bounds it.
    """
    if not budget:
        return None
    minutes, usd = budget.get("max_minutes"), budget.get("max_usd")
    invalid = [key for key, limit in (("max_minutes", minutes), ("max_usd", usd))
               if limit is not None and not (_measured(limit) and limit > 0)]
    if invalid:  # a stored limit no comparison can bound (NaN, infinity) never reads as budget left
        return "the approved budget cannot be checked: " + " and ".join(invalid) + " is not a finite positive number"
    no_time, no_cost = used["runs_without_time"], used["runs_without_cost"]
    if minutes is not None and used["minutes"] >= minutes:
        return (f"the approved budget is used up: {used['minutes']} of {minutes} approved provider minutes are used"
                + (f" (a lower bound: {no_time} run(s) report no time)" if no_time else ""))
    if usd is not None and used["usd"] >= usd:
        return (f"the approved budget is used up: ${used['usd']} of ${usd} approved spend is used"
                + (f" (a lower bound: {no_cost} run(s) report no cost)" if no_cost else ""))
    if (minutes is None or no_time) and (usd is None or no_cost):
        unknown = ([f"{no_time} run(s) report no time"] if minutes is not None else []) + (
            [f"{no_cost} run(s) report no cost"] if usd is not None else [])
        return "the approved budget cannot be checked: " + " and ".join(unknown)
    return None


def worker_diagnosis(text):
    """A worker's explicit actionable stop, not a test result or permission grant."""
    if not isinstance(text, str): return None
    lines = [line[len("HARMONY_BLOCKER "):] for line in text.splitlines() if line.startswith("HARMONY_BLOCKER ")]
    if len(lines) != 1: return None
    try: value = json.loads(lines[0])
    except ValueError: return None
    if not isinstance(value, dict) or value.get("class") != DECISION: return None
    if not all(isinstance(value.get(k), str) and 1 <= len(value[k].strip()) <= 2000 for k in ("reason", "decision_needed")):
        return None
    if not isinstance(value.get("evidence"), list) or not value["evidence"] or not all(isinstance(p, str) and p for p in value["evidence"]):
        return None
    return {k: value[k] for k in ("class", "reason", "decision_needed", "evidence")}

"""Validation evidence for unattended work: derive the checks, collect what is missing, reuse what is current.

Used only by a claim whose approved settings carry `execution.unattended` or a
budget (task_execution.evidence_enabled; a budget alone retries nothing). The
worker derives the required checks before implementation, from the task's
acceptance criteria and its validation profile, and collects them before every
independent review. No model is called here: each check is the profile's fixed
unittest command, run directly under the task's worker lock.

Each result is one of three states, and each has a different next step:

    passed   the suite ran and passed; reused while the checkout, check and runtime are unchanged
    failed   the runner reported failures or errors: a code defect (correction attempts)
    missing  no usable result: no runner summary, no tests, a timeout, a required browser
             or viewport test that skipped or did not pass, a checkout or runtime that
             changed meanwhile, or errors that all name the environment (`failure_class`
             runtime_environment); never a correction (validation retries)

Results live in the task's execution ledger (`validation_evidence`), one per
check, and the full output in a log beside the review evidence. The ledger keeps
every earlier result, so a pass counts as current only for a check of the plan,
with the plan's command, on the checkout as it is now (`current_records`, `account`);
reuse also needs the same interpreter, jsdom, browser and project configuration
(`runtime_identity`). A pass of an earlier checkout of the same branch base is
reused too when none of the files changed since is imported, named or tested by
that suite (`suite_surface`), or reaches it only broadly (`relevance`: through
shared code whose changed definitions its tests never name, nor use through
anything that uses them: `reaching`), so a correction
reruns only what it can affect, and a check none of the task's change reaches
concretely is not selected at all.

Live checks are test classes that run only against a running local runtime
(skipUnless HARMONY_LIVE_COMPANION). A source-suite run skips them, so that skip is
never their pass: they are planned separately (`live_checks`), required when a
criterion asks for proof on the actual runtime, and run by the coordinator itself,
read only, against the approved loopback delivery URL once the reviewed checkout
is activated (verify_served). An independent review whose only findings are such
missing evidence is a passed code review with validation pending (live_due), never
a code correction and never a final-review pass by itself.
"""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from harmony import execution_report, command_tee
from harmony import task_execution as te
from harmony import task_recovery

SUITE_TIMEOUT_S = 1800
BROWSER_CRITERION_RE = re.compile(r"\b(?:(?i:browser|jsdom|screenshots?|chrome)|DOM|UI)\b")
# What served rendering at desktop and narrow widths can show (verify_served), and what only an interaction can.
# A criterion counts as visual only when it names the first and none of the second; anything else fails closed.
VISUAL_CRITERION_RE = re.compile(r"\b(?:css|stylesheets?|layouts?|spacing|padding|margins?|responsive|desktop|"
                                 r"narrow|widths?|visual(?:ly)?|screenshots?|render(?:s|ed|ing)?|overflow\w*|"
                                 r"appearance|looks?|align\w*|fonts?|colou?rs?|holds?)\b", re.IGNORECASE)
INTERACTION_RE = re.compile(r"\b(?:click\w*|tap\w*|press\w*|select\w*|switch\w*|open\w*|clos\w*|refresh\w*|"
                            r"reload\w*|typ(?:e|es|ed|ing)|drag\w*|scroll\w*|submit\w*|navigat\w*|focus\w*|hover\w*|"
                            r"keyboard|toggl\w*|expand\w*|collaps\w*|interact\w*|after|when|then|transition\w*|"
                            r"updat\w*|loads?|loading|times?|timings?|first|sooner|faster|"
                            # Persistence is behaviour too: what a reload, a restart or another session still shows.
                            r"persist\w*|sav(?:e|es|ed|ing)|stor(?:e|es|ed|ing|age)|remember\w*|retain\w*|keep\w*|"
                            r"kept|surviv\w*|restor\w*|preserv\w*|cach\w*|remain\w*|across)\b", re.IGNORECASE)
BROWSER_SUITE_RE = re.compile(r"jsdom|chrome|browser_harness|dom_harness", re.IGNORECASE)
SKIP_RE = re.compile(r"\bskipped ['\"](.+?)['\"]\s*$", re.MULTILINE)
SKIP_COUNT_RE = re.compile(r"\bskipped=(\d+)")
BROWSER_SKIP_RE = re.compile(r"jsdom|chrome|chromium|browser|\bnode\b", re.IGNORECASE)
SKIP_GUARDS = ("skip", "skipIf", "skipUnless")
DEFECT_LINE_RE = re.compile(r"^(?:FAIL|ERROR): .+$", re.MULTILINE)
TESTS_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
MAX_VALIDATION_RUNS = 100  # the ledger keeps this many collections' metrics (task_execution: validation_runs)
# Other evidence a criterion can require of a source suite: what names it, the suite that exercises it, and the skip
# that means it did not run. A served UI change's widths are proved on the served result instead (verify_served).
OTHER_REQUIREMENTS = {
    "viewport": {"criterion": re.compile(r"\b(?:desktop|narrow|mobile|viewport|responsive)\b", re.IGNORECASE),
                 # Actually setting one: a page's <meta name="viewport"> or a constant's name exercises nothing.
                 "suite": re.compile(r"[\"']viewport[\"']\s*:|setDeviceMetricsOverride"),
                 "skip": re.compile(BROWSER_SKIP_RE.pattern + r"|viewport|desktop|narrow|mobile|responsive",
                                    re.IGNORECASE)},
}
# A viewport requirement is per width: how a criterion names each, and the test name that proves it ran at that width.
WIDTH_CRITERIA = {"desktop": re.compile(r"\bdesktop\b", re.IGNORECASE),
                  "narrow": re.compile(r"\b(?:narrow|mobile)\b", re.IGNORECASE)}
WIDTH_TESTS = {"desktop": re.compile(r"desktop"), "narrow": re.compile(r"narrow|mobile")}
OUTCOME_LINE_RE = re.compile(r"^\s*((?:test|setUp|tearDown)\w*) \(([\w.]*)")
OK_RE = re.compile(r"(?:^|\.\.\. )ok$")
RUNTIME_PREFIX = "runtime or environment problem: "
MAX_SUMMARY = 3500
MAX_REVIEW_SUMMARY = 4000  # what a reviewer's own verdict summary may hold (task_execution.parse_verdict)
MAX_FAILURE_WHY = 600  # one failed check's reason as its validation evidence keeps it; its log keeps all of it
LIVE_ENV = "HARMONY_LIVE_COMPANION"  # a live check's gate: the running runtime's loopback origin
LIVE_ENV_PREFIX = "HARMONY_LIVE_"  # never inherited by a source-suite run, so it cannot turn into a live run
LIVE_CRITERION_RE = re.compile(r"\b(?:actual|live|running|installed)\s+(?:Companion|runtime|server|service|"
                               r"app(?:lication)?)\b", re.IGNORECASE)
# Check receipts keep the version-2, criterion-keyed rule: all named tests must pass.
# Version-3 plans retain all approved bindings, including existing ordinary tests.
PROOF_VERSION = 2
PLAN_PROOF_VERSION = 3
LIVE_SKIP_RE = re.compile(LIVE_ENV + r"|running companion", re.IGNORECASE)  # a live class's expected source-run skip
# A clause handing something to another task ("UI/chat approval consistency remains #111's", "is #105's
# responsibility") says what this task does not change, so none of its words decides this task's evidence.
DEFERRED_RE = re.compile(r"[^.;]*(?:\b(?:remains?|stays?|is|are)\s+(?:task\s+)?#\d+['’]s\b|#\d+['’]s\s+"
                         r"(?:responsibility|job|work|scope))[^.;]*[.;]?", re.IGNORECASE)


def _own_text(criterion: str) -> str:
    """The part of a criterion about this task: every clause that defers to another task removed."""
    return DEFERRED_RE.sub(" ", criterion)


def own_ui_change(ticket: dict) -> bool:
    """te.ui_change of what the task itself changes: a criterion's clause deferring to another task never counts."""
    return te.ui_change({**ticket, "acceptance_criteria": [_own_text(c) for c in ticket.get("acceptance_criteria")
                                                           or [] if isinstance(c, str)]})


def _suite_matches(project_root: Path, suite: dict, pattern: re.Pattern) -> bool:
    directory = Path(project_root) / suite["directory"]
    try:
        return any(pattern.search(path.read_text(encoding="utf-8", errors="replace"))
                   for path in directory.glob(suite["pattern"]))
    except OSError:
        return False


def _named_widths(criteria: list[str]) -> list[str]:
    """The widths these criteria require; one that names no width ("responsive", "viewport") requires them all."""
    required = set()
    for criterion in criteria:
        required.update([width for width, pattern in WIDTH_CRITERIA.items() if pattern.search(criterion)] or WIDTH_CRITERIA)
    return sorted(required)


def _browser_tests(project_root: Path, suite: dict) -> list[str]:
    """The tests that need a browser to run: a class (`Class`, with its subclasses in that file) or test (`Class.test`)
    under a skip decorator that names one. A mere mention, such as a comment or a fixture's jsdom_path, is not one."""
    def guarded(node: ast.AST) -> bool:
        return any(isinstance(d, ast.Call) and ast.unparse(d.func).rsplit(".", 1)[-1] in SKIP_GUARDS
                   and BROWSER_SKIP_RE.search(ast.unparse(d)) for d in node.decorator_list)
    found = set()
    for path in (Path(project_root) / suite["directory"]).glob(suite["pattern"]):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        classes = set()
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            if guarded(node) or any(isinstance(base, ast.Name) and base.id in classes for base in node.bases):
                classes.add(node.name)
            found.update(f"{node.name}.{member.name}" for member in node.body
                         if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and member.name.startswith("test") and guarded(member))
        found |= classes
    return sorted(found)


def _defined_tests(project_root: Path, suite: dict) -> set[str]:
    """Every `Class.test` the suite's files define, as its run names it: a class's own test methods and those it
    inherits from a class of the same files. Read from the source; nothing is imported or run."""
    found: set[str] = set()
    for path in (Path(project_root) / suite["directory"]).glob(suite["pattern"]):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        methods: dict[str, set[str]] = {}
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            own = {m.name for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and m.name.startswith("test")}
            for base in node.bases:
                if isinstance(base, ast.Name):
                    own |= methods.get(base.id, set())
            methods[node.name] = own
            found.update(f"{node.name}.{name}" for name in own)
    return found


def _width_test(name: str) -> list[str]:
    """The widths a test (`Class.test` or a method) is named for, as a run of it proves that width (_width_gap)."""
    method = name.rsplit(".", 1)[-1]
    return [w for w, pattern in WIDTH_TESTS.items() if re.match(r"test\w*(?:" + pattern.pattern + ")", method)]


def _created_widths(project_root: Path, suite: dict) -> set[str]:
    """The widths the tests the suite declares the approved implementation is to create (`creates`), and does not
    define yet, are named for."""
    defined = _defined_tests(project_root, suite)
    return {w for t in suite.get("creates") or () if t not in defined for w in _width_test(t)}


def criterion_refs(ticket: dict) -> dict[str, str]:
    """The task's acceptance criteria by their stable identifier ("AC<n>": the n-th one, as reviews name them). Every
    proof is keyed by this identifier; a criterion's text is only ever shown, never a key, so two criteria that
    begin alike can never share or overwrite each other's evidence."""
    return {f"AC{n}": c for n, c in enumerate(ticket.get("acceptance_criteria") or [], 1) if isinstance(c, str)}


def _bindings(ticket: dict, suite: dict, defined: set[str]) -> tuple[dict[str, list[str]], list[str],
                                                                     dict[str, list[str]]]:
    """The suite's explicit proofs ({"AC<n>": [Class.test]}) from its `proves` (the task's n-th acceptance criterion,
    each test qualified by the class its run names), why any binding cannot stand (a criterion the task does not
    have, or a test the suite does not define), and which bound tests are still to be created ({"AC<n>": [...]}):
    ones the suite does not define yet but its `creates` declares the approved implementation adds. Those are bound
    like any other and must pass; an undefined test it does not declare is a broken binding. Nothing is inferred
    from names."""
    criteria = ticket.get("acceptance_criteria") or []
    creates = set(suite.get("creates") or ())
    bound, problems, pending = {}, [], {}
    for ref, tests in (suite.get("proves") or {}).items():
        n = int(ref[2:]) if isinstance(ref, str) and te.PROVES_REF_RE.fullmatch(ref) else 0
        if not (1 <= n <= len(criteria) and isinstance(criteria[n - 1], str) and isinstance(tests, list)):
            problems.append(f"{suite['pattern']} binds {ref}, which this task does not have")
            continue
        missing = [t for t in tests if t not in defined]
        undeclared = [t for t in missing if t not in creates]
        if undeclared:
            problems.append(f"{suite['pattern']} binds {ref} to {', '.join(undeclared)}, which it does not define "
                            "(list a test the approved implementation is to create in the suite's creates)")
            continue
        bound[ref] = sorted(set(tests))
        if missing:
            pending[ref] = sorted(set(missing))
    return bound, problems, pending


def _live_classes(project_root: Path, suite: dict) -> list[str]:
    """The suite's test classes gated on a running runtime (a decorator naming LIVE_ENV), from its source."""
    names = []
    try:
        for path in sorted((Path(project_root) / suite["directory"]).glob(suite["pattern"])):
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            names += [node.name for node in tree.body if isinstance(node, ast.ClassDef) and any(
                isinstance(c, ast.Constant) and c.value == LIVE_ENV for d in node.decorator_list for c in ast.walk(d))]
    except (OSError, SyntaxError, ValueError):
        return []
    return names


def loopback(url: object) -> bool:
    from urllib.parse import urlparse  # noqa: PLC0415
    try:
        parsed = urlparse(str(url))
    except ValueError:
        return False
    return parsed.scheme == "http" and parsed.hostname in LOOPBACK


def derive(ticket: dict, settings: dict, project_root: Path) -> dict:
    """The checks this task requires: {"checks", "live_checks", "browser_criteria", "live_criteria", "delivery_url",
    "requirements", "gaps", "pending_tests"?}. Reads only.

    `gaps` is missing verification infrastructure: nothing the implementation does can close one. `pending_tests`
    (present only when there are some) is the bound proof the approved implementation is to create (a suite's
    `creates`): never a gap, but each test stays in its check's `criterion_tests` (`created_tests`), so its run must
    show it passing like any other, and a plan holding any is derived again until they exist (still_to_create). That
    holds for an ordinary (non-browser, non-runtime) criterion too: all explicitly bound source tests must pass,
    whether they are already present or the implementation must create them.

    Every suite of the task's proportional profile applies (task_execution.proportional_validation). A criterion
    that names browser behaviour needs a suite with a browser test (one identified by `_browser_tests`: a mere
    mention proves nothing, and its run must show that test passing) and a jsdom path to run it with, or else a
    required live check when the criterion itself asks for proof on the actual runtime. Served rendering
    (verify_served: the reviewed bytes, layout, overflow and page errors at two widths) exercises no interaction, so
    it stands in only for a purely visual criterion of a served UI change (`VISUAL_CRITERION_RE`, naming no
    interaction or persistence), and for a served UI change that names no browser criterion at all; those still need
    a suite that exercises the browser. Every other browser criterion is behaviour, proved only by the tests a suite
    explicitly binds to it (`proves`: {"AC<n>": ["Class.test"]}, `_bindings`), each of which must pass; never by a
    test that is not bound to it, whatever it is called. An interaction a criterion asks to see on the actual runtime
    is proved only by bound tests of a live class, never by a source run. Every proof is keyed by the criterion's
    identifier ("AC<n>"), never its text, and the plan records the rule it was derived under (`proof_version`;
    plan_outdated). A profile without them is a gap
    no retry can close, reported before any model runs. A criterion naming desktop/narrow behaviour of a change that
    is not a served UI change (whose widths verify_served renders) needs a suite test for each width it names. Each
    live-gated class of those suites is a live check, required when a criterion asks for proof on the actual
    runtime; a required one needs the approval's loopback delivery URL to run against, else that is a gap too.
    """
    validation = te.active_validation(settings) or {}
    criteria = [c for c in ticket.get("acceptance_criteria") or [] if isinstance(c, str)]
    own = {c: _own_text(c) for c in criteria}  # what each criterion asks of this task; its text is still shown whole
    browser_criteria = [c for c in criteria if BROWSER_CRITERION_RE.search(own[c])]
    ui = own_ui_change(ticket)  # never another task's UI
    if not browser_criteria and ui:
        browser_criteria = ["a served UI change is checked in the browser"]
    served_widths = ui  # its desktop and narrow proof is the served rendering (verify_served)
    # Browser behaviour served rendering cannot prove: every named browser criterion except a purely visual one of a
    # served UI change. Each needs an identified, passing browser test or a criterion-specific live check.
    # Keyed by the criterion's identifier ("AC<n>"), never by its text. An interaction a criterion asks to see on the
    # actual runtime is behaviour too, whether or not it names the browser, and only a bound live test proves it.
    refs = criterion_refs(ticket)
    mine = {ref: _own_text(c) for ref, c in refs.items()}
    behaviour = [ref for ref, c in mine.items()
                 if (BROWSER_CRITERION_RE.search(c)
                     and not (served_widths and VISUAL_CRITERION_RE.search(c) and not INTERACTION_RE.search(c)))
                 or (LIVE_CRITERION_RE.search(c) and INTERACTION_RE.search(c))]
    runtime_refs = [ref for ref, c in mine.items() if LIVE_CRITERION_RE.search(c)]
    on_runtime = [ref for ref in behaviour if ref in runtime_refs]
    named = {kind: [] if served_widths else [c for c in criteria if spec["criterion"].search(own[c])]
             for kind, spec in OTHER_REQUIREMENTS.items()}
    jsdom = validation.get("jsdom_path")
    widths = _named_widths(named["viewport"])
    checks, binding_problems = [], []
    for suite in validation.get("test_suites") or []:
        browser_tests = _browser_tests(project_root, suite) if browser_criteria else []
        browser = bool(browser_criteria) and (bool(browser_tests) or _suite_matches(project_root, suite, BROWSER_SUITE_RE))
        requires = [kind for kind, spec in OTHER_REQUIREMENTS.items()
                    if named[kind] and _suite_matches(project_root, suite, spec["suite"])]
        # A suite covers a width only with a test named for it: that name is what its run has to show passing. One the
        # approved implementation is to create (its `creates`) covers it too once the suite already sets a viewport:
        # pending proof, not missing infrastructure, and its run must still show it passing (_width_gap).
        future_widths = _created_widths(project_root, suite) if "viewport" in requires else set()
        covers = [width for width in widths if "viewport" in requires and (width in future_widths or _suite_matches(
            project_root, suite, re.compile(r"def test\w*(?:" + WIDTH_TESTS[width].pattern + ")")))]
        if not covers and "viewport" in requires:
            requires.remove("viewport")
        command = te.validation_command(suite)
        freshness = freshness_declaration(suite, validation, project_root)
        freshness_fields = {"freshness": freshness} if freshness else {}
        # Absent when nothing more is required, so a pass recorded before them is still of the same check.
        extra = {"requires": requires, **({"widths": covers} if covers else {})} if requires else {}
        identified = {"browser_tests": browser_tests} if browser_tests else {}
        # Which tests prove which behavioural criterion: only the suite's explicit binding names them, and each of
        # them must pass in this suite's run (_criterion_gap). A bound test of a live class only is a live check's
        # proof (below); one that is neither a browser test nor live proves no browser behaviour at all.
        # Read explicit bindings even when no criterion uses a browser or runtime keyword.
        bound, problems, pending = (_bindings(ticket, suite, _defined_tests(project_root, suite))
                                    if suite.get("proves") else ({}, [], {}))
        live_names = set(_live_classes(project_root, suite)) if bound else set()
        binding_problems += problems
        for ref, tests in bound.items():
            if ref not in behaviour:
                gated = [t for t in tests if t.split(".")[0] in live_names]
                if gated and ref not in runtime_refs:
                    binding_problems.append(f"{suite['pattern']} binds {', '.join(gated)} to {ref}, a test of a "
                                            f"live class (gated on {LIVE_ENV}), which no source run exercises")
                source = [t for t in tests if t not in gated]
                if source:
                    identified.setdefault("criterion_tests", {})[ref] = source
                continue
            # A test still to be created has no source to identify it by: outside a live class it stands as this
            # check's browser proof until it exists, when the plan is derived again and it is identified (or the
            # binding fails closed) like any other.
            future = set(pending.get(ref, ()))
            browsed = [t for t in tests if _is_browser_test(identified, t) or (
                t in future and ref not in on_runtime and t.split(".")[0] not in live_names)]
            neither = [t for t in tests if t not in browsed and t.split(".")[0] not in live_names and t not in future]
            if neither:
                binding_problems.append(f"{suite['pattern']} binds {', '.join(neither)}, which is no browser test "
                                        "(skipped unless jsdom or Chrome is there)")
            elif browsed:
                identified.setdefault("criterion_tests", {})[ref] = browsed
        created = sorted({t for ref, tests in (identified.get("criterion_tests") or {}).items() for t in tests
                          if t in pending.get(ref, ())})
        if created:
            identified["created_tests"] = created
            # Its run must show each one passing, so it is a browser check even before they exist, when one of
            # them proves browser behaviour.
            browser = browser or any(ref in behaviour and set(tests) & set(created)
                                     for ref, tests in identified["criterion_tests"].items())
        if identified.get("criterion_tests"):  # proof under this rule only: an earlier rule's pass is another check
            identified["proof_version"] = PROOF_VERSION
        checks.append({"id": f"{suite['directory']}/{suite['pattern']}", "command": command, "browser": browser,
                       **({'project_check': suite['project_check']} if suite.get('project_check') else {}),
                       **({"ui": True} if suite.get("ui") is True else {}),
                       **extra, **identified, **freshness_fields,
                       "sha": te._digest({"command": command, "jsdom_path": jsdom, "browser": browser, **extra,
                                          **identified, **freshness_fields})})
    terms = settings.get("delivery") if isinstance(settings.get("delivery"), dict) else {}
    url = terms.get("url")
    live_criteria = [refs[ref] for ref in runtime_refs]
    generic_live_proof = any(ref not in on_runtime for ref in runtime_refs)
    live = []
    for suite in validation.get("test_suites") or []:
        classes = _live_classes(project_root, suite)
        bound, _, pending = (_bindings(ticket, suite, _defined_tests(project_root, suite)) if runtime_refs and classes
                             else ({}, [], {}))
        for name in classes:
            command = te.validation_command(suite) + " -k " + name
            # Any explicit live binding of a runtime criterion must pass, including a read-only health check.
            proves = {ref: own for ref in runtime_refs
                      for own in [[t for t in bound.get(ref, ()) if t.split(".")[0] == name]] if own}
            created = sorted({t for ref, tests in proves.items() for t in tests if t in pending.get(ref, ())})
            identified = ({"criteria": sorted(proves), "criterion_tests": proves, "proof_version": PROOF_VERSION,
                           **({"created_tests": created} if created else {})} if proves else {})
            freshness_fields = next(({"freshness": c["freshness"]} for c in checks
                                     if c["id"] == f"{suite['directory']}/{suite['pattern']}" and "freshness" in c), {})
            live.append({"id": f"{suite['directory']}/{suite['pattern']}::{name}", "command": command, "live": True,
                         "required": bool(proves) or generic_live_proof, **identified, **freshness_fields,
                         "sha": te._digest({"command": command, "url": url, "live": True, **identified, **freshness_fields})})
    # Each behavioural criterion is proved by its own evidence: the tests the validation profile explicitly binds to
    # it (`proves`), every one of which must pass. One asking for the actual runtime is proved only by bound tests of
    # a required live check (a jsdom or source run is not the actual runtime, so a source binding never stands in);
    # any other by bound identified browser tests run with jsdom. A test that is not bound to it proves nothing of
    # it, whatever its name, and a binding that names an unknown criterion or test is itself a gap.
    # Preserve the missing-proof signal until every runtime interaction has an explicit live binding.
    # Once bound, unrelated live classes stay optional.
    bound_live_refs = {ref for check in live for ref in check.get("criteria", ())}
    if any(ref not in bound_live_refs for ref in on_runtime):
        for check in live:
            check["required"] = True
    live_proved = {ref for lc in live if lc["required"] for ref in lc.get("criteria", ())}
    source_proved = {ref for check in checks for ref in check.get("criterion_tests", {})} if jsdom else set()
    untested = [ref for ref in behaviour if ref not in (live_proved if ref in on_runtime else source_proved)]
    gaps = []
    if binding_problems:
        gaps.append("the validation profile's evidence binding cannot stand: " + "; ".join(binding_problems)[:600]
                    + "; correct its proves in execution.validation and approve the changed profile")
    if untested:
        ref = untested[0]
        what = (f"binds no test of a live class (gated on {LIVE_ENV}) to it, and only that runs on the actual runtime"
                if ref in on_runtime else "binds no browser test (skipped unless jsdom or Chrome is there) to it"
                if jsdom else "has no jsdom_path")
        gaps.append(f"a criterion needs {'actual-runtime' if ref in on_runtime else 'browser'} evidence ({ref}: "
                    + refs[ref][:200] + ") but the validation profile " + what
                    + (f": name the tests that prove it in a suite's proves ({{\"{ref}\": [\"Class.test_method\"]}})"
                       if ref in on_runtime or jsdom else "")
                    + "; served rendering exercises no interaction, so add such a suite to execution.validation and "
                      "approve the changed profile")
    elif browser_criteria and not untested and not (jsdom and any(c["browser"] for c in checks)):
        gaps.append("a criterion needs browser evidence (" + browser_criteria[0][:200] + ") but the validation profile "
                    + ("names no suite that exercises the browser" if jsdom else "has no jsdom_path")
                    + "; add it to execution.validation and approve the changed profile")
    requirements = ([{"kind": "browser", "criterion": browser_criteria[0][:200],
                      "checks": [c["id"] for c in checks if c["browser"]],
                      "proven_by": [c["id"] for c in checks if c.get("browser_tests")],
                      **({"behaviour": [{"criterion": ref, "text": refs[ref][:200],
                                         "proof": "live" if ref in on_runtime else "browser",
                                         "tests": [t for check in checks
                                                   for t in check.get("criterion_tests", {}).get(ref, ())],
                                         "live": [lc["id"] for lc in live if ref in lc.get("criteria", ())]}
                                        for ref in behaviour]} if behaviour else {})}]
                    if browser_criteria else [])
    for kind, found in named.items():
        if not found:
            continue
        covering = [c["id"] for c in checks if kind in c.get("requires", ())]
        requirements.append({"kind": kind, "criterion": found[0][:200], "checks": covering, "widths": widths})
        uncovered = [w for w in widths if not any(w in c.get("widths", ()) for c in checks)]
        if not covering or uncovered:
            what = f"{' and '.join(uncovered)} viewport" if uncovered else kind
            gaps.append(f"a criterion needs {what} evidence ({found[0][:200]}) but the validation profile names no "
                        "suite that exercises it; add one to execution.validation and approve the changed profile")
    if any(c["required"] for c in live) and not loopback(url):
        gaps.append("a criterion needs evidence from the actual runtime (" + live_criteria[0][:200] + ") but the "
                    "approval covers no loopback local delivery URL to run its live checks against; add "
                    "execution.delivery and approve the changed terms")
    if ui and not loopback(url):
        # Visual criteria are proved by real desktop and narrow rendering of the served result (verify_served), which
        # needs a delivery to render; without one that proof can never exist, so nothing starts.
        gaps.append("a served UI change needs desktop and narrow browser verification of its served result, but the "
                    "approval covers no loopback local delivery URL to render it at; add execution.delivery and "
                    "approve the changed terms")
    scope = te.validation_scope(ticket)["kind"]
    suites = validation.get("test_suites") or []
    # Proof the approved implementation is to create: no gap, but each test is bound and must exist and pass.
    pending_tests = [{"criterion": ref, "text": refs[ref][:200], "check": check["id"], "tests": created,
                      "proof": "live" if check.get("live") else "browser" if ref in behaviour else "viewport"
                      if set(check.get("widths", ())) & {w for t in created for w in _width_test(t)} else "source"}
                     for check in checks + live for ref, tests in sorted((check.get("criterion_tests") or {}).items())
                     for created in [[t for t in tests if t in check.get("created_tests", ())]] if created]
    return {"checks": checks, "live_checks": live, "browser_criteria": browser_criteria,
            "live_criteria": live_criteria, "delivery_url": url, "requirements": requirements, "gaps": gaps,
            "scope": scope, "proof_version": PLAN_PROOF_VERSION, "freshness_version": 1,
            **({"pending_tests": pending_tests} if pending_tests else {}),
            # Only UI-marked suites were selected (proportional_validation), so the change must stay within served
            # UI files (collect: beyond_scope).
            "narrowed": scope == "ui" and bool(suites) and all(s.get("ui") is True for s in suites)}


def plan_outdated(plan: dict, settings: dict | None = None) -> bool:
    """Re-derive old browser/live proof and plans that could have discarded ordinary source bindings."""
    plan = plan if isinstance(plan, dict) else {}
    version = plan.get("proof_version")
    if version == PROOF_VERSION:
        # V2 omitted ordinary bindings. Compare against the retained approval before
        # invalidating a held gate or reusing a prior pass. Source and live checks
        # share the same suite ID before the optional ::Class suffix.
        validation = te.active_validation(settings or {})
        if not validation:
            return True
        retained = set()
        for check in [*(plan.get("checks") or []), *(plan.get("live_checks") or [])]:
            if not isinstance(check, dict) or not isinstance(check.get("id"), str):
                return True
            if check.get("live") and not check.get("required"):
                continue
            suite_id = check["id"].split("::", 1)[0]
            for ref, tests in te.store._dict(check.get("criterion_tests")).items():
                retained.update((suite_id, ref, test) for test in tests)
        if any((suite["directory"] + "/" + suite["pattern"], ref, test) not in retained
               for suite in validation.get("test_suites", [])
               for ref, tests in (suite.get("proves") or {}).items() for test in tests):
            return True
    behavioural = bool(plan.get("browser_criteria") or plan.get("live_criteria")
                       or any(isinstance(c, dict) and c.get("criteria") for c in plan.get("live_checks") or [])
                       or any(isinstance(r, dict) and r.get("kind") == "browser" for r in plan.get("requirements") or []))
    return any(r.get("kind") == "browser" and "proven_by" not in r for r in plan.get("requirements") or []) or (
        bool(plan.get("browser_criteria")) and "requirements" not in plan) or (
        behavioural and version not in (PROOF_VERSION, PLAN_PROOF_VERSION))


def still_to_create(plan: dict | None) -> bool:
    """A stored plan holding proof tests the implementation was to create, which did not exist when it was derived:
    derive it again before relying on it, so a test that exists by now is identified from its own source."""
    return bool(isinstance(plan, dict) and plan.get("pending_tests"))


def outdated_plan_hold(task_id: int) -> str:
    return (f"the validation plan predates required criterion-keyed proof (version {PLAN_PROOF_VERSION}); "
            f"request validation of the missing proof through POST /api/tasks/{task_id}/return-for-corrections")


def feasibility(ticket: dict, settings: dict, project_root: Path) -> dict | None:
    """Whether the evidence the plan requires can exist, for preparation before any approval (readiness, the
    execution offer): its missing verification infrastructure (`infrastructure`: the plan's gaps, which nothing the
    implementation does closes) apart from the proof tests the approved implementation is to create
    (`implementation_tests`, each of which must exist and pass before completion). None without a validation
    profile. Reads only; the worker derives the same plan again before any model runs."""
    if not (te.active_validation(settings) or {}).get("test_suites"):
        return None
    plan = derive(ticket, settings, project_root)
    return {"infrastructure": list(plan["gaps"]), "implementation_tests": list(plan.get("pending_tests") or []),
            "checks": [c["id"] for c in plan["checks"]],
            "live_checks": [c["id"] for c in plan["live_checks"] if c.get("required")],
            "collected_by_harmony": te.evidence_enabled({"settings": settings})}


def checkout_fingerprint(project_root: Path) -> str | None:
    """A hash of the checkout's content: every file as it is now, tracked or untracked, by its path, mode and git
    blob id. Commits are not part of it, so a checkpoint commit of identical content keeps the evidence of that
    content current, while any change to a file's bytes, mode or presence moves it. None when it cannot be
    established. Untracked logs generated by _suite_log are output evidence, not checkout inputs;
    tracked files still count even when named like a generated log."""
    root = str(project_root)

    def git(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
        # Results read this on board polls: never take the index lock from a worker that is using it. Nothing here
        # writes an object (hash-object without -w).
        return subprocess.run(["git", "--no-optional-locks", "-C", root, *args], input=stdin, capture_output=True,
                              timeout=120)
    try:
        if git("rev-parse", "--is-inside-work-tree").returncode != 0:
            return None
        entries: dict[bytes, bytes] = {}
        if git("rev-parse", "--verify", "-q", "HEAD").returncode == 0:
            tree = git("ls-tree", "-r", "-z", "--full-tree", "HEAD")
            if tree.returncode != 0:
                return None
            for item in filter(None, tree.stdout.split(b"\0")):
                meta, name = item.split(b"\t", 1)
                mode, _, sha = meta.split(b" ")
                entries[name] = mode + b" " + sha
            changed = git("diff", "HEAD", "--name-only", "--no-renames", "-z")  # staged or not, against HEAD
        else:
            changed = git("ls-files", "-z")  # nothing committed yet: every tracked file is a change
        untracked = git("ls-files", "--others", "--exclude-standard", "-z")
        if changed.returncode != 0 or untracked.returncode != 0:
            return None
        regular = []
        # Only Harmony's generated suite logs: never all of .workflow (managed-checks
        # contains executable project inputs), nor arbitrary project *.log files.
        generated_log = re.compile(
            rb"\.workflow/executions/([0-9]+)/\1-w[0-9]+-(?:validate|live)-[^/]+-[0-9a-f]{8}\.log")
        inputs = [name for name in untracked.stdout.split(b"\0") if not generated_log.fullmatch(name)]
        for name in sorted(set(filter(None, changed.stdout.split(b"\0") + inputs))):
            entries.pop(name, None)  # a deleted file is simply absent
            full = Path(root) / os.fsdecode(name)
            if full.is_symlink():
                link = git("hash-object", "--stdin", stdin=os.fsencode(os.readlink(full)))
                if link.returncode != 0:
                    return None
                entries[name] = b"120000 " + link.stdout.strip()
            elif full.is_file() and b"\n" in name:  # --stdin-paths cannot name it; its bytes still count
                odd = git("hash-object", "--stdin", stdin=full.read_bytes())
                if odd.returncode != 0:
                    return None
                entries[name] = b"100644 " + odd.stdout.strip()
            elif full.is_file():
                regular.append(name)
        if regular:
            hashed = git("hash-object", "--stdin-paths", stdin=b"\n".join(regular) + b"\n")
            shas = hashed.stdout.split()
            if hashed.returncode != 0 or len(shas) != len(regular):
                return None
            for name, sha in zip(regular, shas):
                executable = os.stat(Path(root) / os.fsdecode(name)).st_mode & 0o111
                entries[name] = (b"100755 " if executable else b"100644 ") + sha
        digest = hashlib.sha256()
        for name in sorted(entries):
            digest.update(name + b"\0" + entries[name] + b"\0")
        return digest.hexdigest()[:32]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def run_suite(spec: dict) -> dict:
    """Product runner: the profile's command with -v, so skip reasons are visible. The suite inherits the worker
    lock, so a free lock still proves nothing of the task runs. Returns exit_code (None: no result) and output.

    With `log`, each line is appended to that file as the suite prints it, so a follower (task_follow.py) sees
    test output while the suite runs; `logged` then tells the caller the log already holds the whole output."""
    argv = shlex.split(spec["command"])
    argv[argv.index("discover") + 1:argv.index("discover") + 1] = ["-v"]
    fds = (spec["lock_fd"],) if spec.get("lock_fd") is not None else ()
    # A live gate is never inherited: only a live check's own spec points a suite at a running runtime.
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(LIVE_ENV_PREFIX)}
    # Unbuffered, so the suite's own prints reach the log when they happen (unittest's -v lines already do).
    environment = {**inherited, "PYTHONUNBUFFERED": "1", **spec.get("environment", {})}
    environment["PYTHONPATH"] = str(Path(spec["project_root"]).resolve()) + os.pathsep + environment.get("PYTHONPATH", "")
    log = spec.get("log")
    try:
        sink = open(log, "a", encoding="utf-8") if log else None
    except OSError:
        sink = None
    from harmony import orchestration_stop
    stop_queue = spec.get("stop_queue")
    stop_check = spec.get("stop_check")
    if orchestration_stop.requested(stop_queue) or (stop_check and stop_check()):
        if sink is not None:
            sink.close()
        return {"exit_code": None, "output": "", "error": "Orchestration stopped; validation not launched"}
    lines, expired = [], threading.Event()
    watch_done, interrupted = threading.Event(), threading.Event()
    watcher = None
    try:
        try:
            child = subprocess.Popen(argv, cwd=str(spec["project_root"]), env=environment, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                     pass_fds=fds, start_new_session=bool(stop_queue or stop_check))
        except OSError as exc:
            return {"exit_code": None, "output": "", "error": str(exc)}
        timer = threading.Timer(SUITE_TIMEOUT_S, lambda: (expired.set(), child.kill()))
        timer.start()
        if stop_queue or stop_check:
            watcher = threading.Thread(target=orchestration_stop.monitor,
                args=(child, stop_queue, watch_done, interrupted, stop_check), daemon=True)
            watcher.start()
        try:
            for line in child.stdout:
                lines.append(line)
                if sink is not None:
                    sink.write(line)
                    sink.flush()
            code = child.wait()
            if stop_queue or stop_check:
                orchestration_stop.wait_group(child, interrupted)
        finally:
            timer.cancel()
            watch_done.set()
            if watcher is not None:
                watcher.join(timeout=3)
            child.stdout.close()
    finally:
        if sink is not None:
            sink.close()
    output = "".join(lines)
    if interrupted.is_set():
        return {"exit_code": None, "output": output, "error": "Orchestration stopped during validation",
                "logged": sink is not None}
    if expired.is_set():
        return {"exit_code": None, "output": output, "error": f"timed out after {SUITE_TIMEOUT_S}s",
                "logged": sink is not None}
    return {"exit_code": code, "output": output, "error": None, "logged": sink is not None}


def _suite_log(board, task_id: int, name: str) -> Path:
    """A fresh, empty log for one suite run, created before it starts so a follower can tail it from the start."""
    log = board.workflow / "executions" / str(task_id) / f"{name}-{secrets.token_hex(4)}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.touch()
    return log


def _executable_identity(path: str | None) -> str:
    """Which executable `path` is: its resolved location and that file's identity, so a replacement at the same
    path (an upgrade, a reinstall) reads as another one. "absent" when there is none; raises OSError when one is
    named but cannot be read."""
    if not path:
        return "absent"
    real = os.path.realpath(path)
    stat = os.stat(real)
    return f"{real}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ino}"


def _which(name: str | None, environment: dict, cwd: str) -> str | None:
    """The executable a process started in `cwd` with `environment` runs for `name`, as exec resolves it there: a
    name with a slash is taken relative to `cwd`, and so is every relative or empty entry of that PATH."""
    if not name:
        return None
    if os.sep in name:
        candidates = [os.path.join(cwd, name)]
    else:
        entries = (environment.get("PATH") if "PATH" in environment else os.defpath).split(os.pathsep)
        candidates = [os.path.join(cwd, entry or os.curdir, name) for entry in entries]
    return next((os.path.abspath(c) for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)


def _chrome_candidates(environment: dict | None = None, cwd: str | None = None) -> list[str]:
    """The browsers the harness (and the suites' own browser checks) select from, in their order of preference.

    With `environment` and `cwd`, as a suite started there resolves them (relative paths from its working directory);
    without, as this process does."""
    import shutil
    if environment is None:
        return [c for c in (os.environ.get("HARMONY_CHROME_PATH"),
                            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                            "/Applications/Chromium.app/Contents/MacOS/Chromium",
                            *(shutil.which(n) for n in ("google-chrome", "google-chrome-stable", "chromium",
                                                        "chromium-browser")))
                if c]
    named = environment.get("HARMONY_CHROME_PATH")
    return [c for c in ((os.path.join(cwd, named) if named else None),
                        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                        "/Applications/Chromium.app/Contents/MacOS/Chromium",
                        *(_which(n, environment, cwd) for n in ("google-chrome", "google-chrome-stable", "chromium",
                                                                "chromium-browser")))
            if c]


def suite_environment(settings: dict) -> dict:
    """The environment a source suite runs with (run_suite): this process's, without a live gate, plus the phase's."""
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(LIVE_ENV_PREFIX)}
    return {**inherited, "PYTHONUNBUFFERED": "1", **te.invocation_environment(settings)}


def runtime_identity(project_root: Path, settings: dict) -> str | None:
    """What else a source-suite pass depends on besides the checkout, or None when it cannot be established.

    The interpreter the suite subprocess actually runs (its command's executable resolved as exec resolves it in
    that subprocess: from its working directory, the project root, on the PATH of the environment it gets; never
    this coordinator's own directory), the Node and browser the browser checks select there, jsdom and the
    (untracked) project configuration. A pass from another one is collected again, and none counts while the
    interpreter or a selected browser cannot be identified. A live check depends on this too (its client side) and,
    besides, on the served runtime (collect_live: runtime_version)."""
    validation = te.active_validation(settings) or {}
    interpreter = shlex.split(te.validation_command({"directory": ".", "pattern": "x"}))[0]
    environment, cwd = suite_environment(settings), str(Path(project_root).resolve())
    environment["PYTHONPATH"] = cwd + os.pathsep + environment.get("PYTHONPATH", "")
    try:
        resolved = _which(interpreter, environment, cwd)
        if resolved is None:
            return None
        chrome = next((c for c in _chrome_candidates(environment, cwd) if os.access(c, os.X_OK)), None)
        parts = [_executable_identity(resolved), _executable_identity(_which("node", environment, cwd)),
                 _executable_identity(chrome)]
    except OSError:
        return None
    digest = hashlib.sha256("\0".join(parts).encode())
    # Hash environment inputs, never expose their values (DSNs may contain
    # credentials). Identical code with changed import/dependency/fixture
    # selection cannot reuse an earlier validation pass.
    inputs = {k: v for k, v in environment.items() if k in (
        "PATH", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "TMPDIR", "NODE_PATH",
        "DATABASE_URL", "TEST_DATABASE_URL", "PGHOST", "PGPORT", "PGDATABASE", "PGUSER",
        "PGSERVICE", "PGSERVICEFILE", "HARMONY_JSDOM_PATH")}
    digest.update(json.dumps(inputs, sort_keys=True).encode())
    from harmony import project_setup
    for suite in validation.get('test_suites', []):
        if check := suite.get('project_check'):
            try:
                from harmony.worker_readiness import native_argv
                argv = native_argv(check)
                native = _which(argv[0], environment, str(Path(project_root) / check['cwd'])) if argv else None
                if native is None:
                    return None
                digest.update(_executable_identity(native).encode())
                digest.update(json.dumps(project_setup.runtime_inputs(project_root, check), sort_keys=True).encode())
            except OSError:
                return None
    config = Path(project_root) / "harmony.json"
    try:
        relevant = json.loads(config.read_text()) if config.exists() else {}
        relevant.pop("roles", None)
        if isinstance(relevant.get("execution"), dict):
            relevant["execution"] = {k: v for k, v in relevant["execution"].items()
                                     if k not in ("roles", "defaults")}
        digest.update(json.dumps(relevant, sort_keys=True).encode())
    except (OSError, ValueError, AttributeError):
        return None
    paths = []
    if validation.get("jsdom_path"):
        paths.append(Path(cwd) / validation["jsdom_path"] / "jsdom" / "package.json")
    for config in paths:
        with contextlib.suppress(OSError):
            digest.update(b"\0" + config.read_bytes())
    digest.update(b"\0" + str(environment.get("HARMONY_CHROME_PATH")).encode())
    return digest.hexdigest()[:16]


FINGERPRINT = checkout_fingerprint  # the product seams; tests substitute simulated ones
RUN_SUITE = run_suite
RUNTIME = runtime_identity


def _classify(check: dict, ran: dict, project_root: Path | None = None) -> tuple[str, str, str | None, list[str]]:
    """(state, why, runner summary, skip reasons) from the runner's own summary and tracebacks, never from anyone's
    prose. Errors are a runtime problem only when every failure names the environment (task_recovery)."""
    output = ran.get("output") or ""
    code = ran.get("exit_code")
    result = execution_report.test_result(output, failed=code != 0)
    found = SKIP_RE.findall(output)
    skips = sorted(set(found))
    if result is None:
        why = ran.get("error") or f"the suite reported no result (exit {code})"
        return "missing", why, None, skips
    if result["result"] == "fail":
        lines = DEFECT_LINE_RE.findall(output)[:20]
        why = result["summary"] + ("; " + "; ".join(lines) if lines else "")
        if task_recovery.suite_failure_class(output, project_root) == task_recovery.RUNTIME:
            cause = task_recovery.failure_signature(output)
            return "missing", RUNTIME_PREFIX + why + ('; ' + cause[:500] if cause else ''), result["summary"], skips
        return "failed", why, result["summary"], skips
    if result["tests"] == 0:
        return "missing", "the suite ran no tests", result["summary"], skips
    if check.get("live"):  # a live check proves nothing by skipping, whatever the reason
        if skips:
            return "missing", "the live check was skipped: " + skips[0], result["summary"], skips
        if SKIP_COUNT_RE.search(result["summary"]):
            return "missing", "the live check reported skipped tests", result["summary"], skips
    if not check.get("live") and _uncreated(check, output):
        # A proof test the implementation was to create that a passing source run does not show at all is unwritten
        # work: a code defect for correction, never evidence a retry could collect (nor a width or browser gap).
        return "failed", _criterion_gap(check, output), result["summary"], skips
    required = [("browser", BROWSER_SKIP_RE)] if check.get("browser") else []
    required += [(kind, OTHER_REQUIREMENTS[kind]["skip"]) for kind in check.get("requires", ())]
    if required:
        for label, pattern in required:
            matching = [s for s in skips if pattern.search(s) and not LIVE_SKIP_RE.search(s)]
            if matching:
                return "missing", f"{label} checks were skipped: " + matching[0], result["summary"], skips
        reported = sum(int(count) for count in SKIP_COUNT_RE.findall(result["summary"]))
        if reported > len(found):  # a skip whose reason cannot be read cannot be called unrelated to the browser
            return "missing", f"{reported} tests were skipped but only {len(found)} name a reason", result["summary"], skips
        why = _width_gap(check, output) or _browser_gap(check, output)
        if why:
            return "missing", why, result["summary"], skips
        # A reason that is not the optional live run cannot be called unrelated to what this check requires.
        unexplained = [s for s in skips if not LIVE_SKIP_RE.search(s)]
        if unexplained:
            return "missing", "a required check's suite skipped tests: " + unexplained[0], result["summary"], skips
    why = _criterion_gap(check, output)  # source and live checks alike
    if why:
        return "missing", why, result["summary"], skips
    return "passed", result["summary"], result["summary"], skips


def _test_outcomes(output: str, *, owners: bool = False) -> tuple[set[str], list[tuple[str, str]]]:
    """From the verbose runner's lines: the tests that passed whole, and each (test, reason) skip. A test whose
    subtests all skipped still ends in `ok`, so any skip within a test means it did not pass. `owners` names each
    `Class.test`; a width reads the method alone, so a class's name proves nothing about its other widths."""
    passed, skipped, current = set(), [], None
    for line in output.splitlines():
        start = OUTCOME_LINE_RE.match(line)
        if start:
            method = start.group(1)
            parts = [part for part in start.group(2).split(".") if part != method]
            current = f"{parts[-1]}.{method}" if owners and parts else method
        skip = SKIP_RE.search(line)
        if skip and current:
            skipped.append((current, skip.group(1)))
        elif current and OK_RE.search(line):
            passed.add(current)
    return passed - {name for name, _ in skipped}, skipped


def _width_gap(check: dict, output: str) -> str | None:
    """Why this run does not prove every width the check covers: a test named for it skipped (other than a live
    class's expected source-run skip), or none passed."""
    passed, skipped = _test_outcomes(output)
    for width in check.get("widths", ()):
        pattern = WIDTH_TESTS[width]
        for name, reason in skipped:
            if pattern.search(name) and not LIVE_SKIP_RE.search(reason):
                return f"{width} viewport checks were skipped: {name}: {reason}"
        if not any(pattern.search(name) for name in passed):
            return f"no {width} viewport test passed"
    return None


def _is_browser_test(check: dict, name: str) -> bool:
    return name in check.get("browser_tests", ()) or name.split(".")[0] in check.get("browser_tests", ())


def _browser_evidence(check: dict, output: str) -> list[str]:
    """The identified browser tests that passed whole in this run: what proves the check's browser requirement."""
    return sorted(name for name in _test_outcomes(output, owners=True)[0] if _is_browser_test(check, name))


def _browser_gap(check: dict, output: str) -> str | None:
    """Why this run does not prove the browser requirement: no identified browser test passed. Another identified
    test skipped only because no live Companion was named is the optional live run, as long as one of them passed."""
    passed = _browser_evidence(check, output) if check.get("browser_tests") else []
    if check.get("browser_tests") and not passed:
        for name, reason in _test_outcomes(output, owners=True)[1]:
            if _is_browser_test(check, name):
                return f"browser checks were skipped: {name}: {reason}"
        return "no identified browser test passed"
    return None


def _criterion_gap(check: dict, output: str) -> str | None:
    """Why this run does not prove a criterion the check is bound to: one of the exact tests bound to it
    (`Class.test`, as the run names it) did not pass whole. Another test passing proves nothing of it."""
    passed, skipped = _test_outcomes(output, owners=True)
    uncreated = _uncreated(check, output)
    for ref, tests in (check.get("criterion_tests") or {}).items():  # keyed by "AC<n>"
        for test in tests:
            if test in uncreated:
                return (f"the proof test the approved implementation was to create for {str(ref)[:20]} does not "
                        f"exist: {test}; create it, and it must pass")
            if test not in passed:
                reason = next((why for name, why in skipped if name == test), None)
                return (f"the test bound to {str(ref)[:20]} did not pass: {test}"
                        + (f" (skipped: {reason})" if reason else ""))
    return None


def _uncreated(check: dict, output: str) -> list[str]:
    """The proof tests the implementation was to create (`created_tests`) of which this run shows no outcome at all."""
    passed, skipped = _test_outcomes(output, owners=True)
    seen = passed | {name for name, _ in skipped}
    return [t for t in check.get("created_tests") or () if t not in seen]


def ui_scope_file(path: str) -> bool:
    """Whether a changed path stays within what a UI-only validation covers: a served static asset, stylesheet or
    page, a test, or documentation. Anything else (a Python module, configuration, a harness) needs broader checks."""
    parts, suffix = Path(path).parts, Path(path).suffix.lower()
    return "static" in parts or suffix in SERVED_SUFFIXES or "tests" in parts or suffix == ".md"


# What a suite can depend on (suite_surface): the files its test module imports, transitively, and every file it or
# they name. A suite run is `unittest discover -s <directory> -p <pattern>`: only its own test file is loaded, so
# another suite's test file, or a module nothing it imports or names, cannot change its result.
SURFACE_SKIP_DIRS = {"__pycache__", "node_modules"}
ENUMERATING_CALLS = {"glob", "rglob", "iterdir", "listdir", "scandir", "walk"}
DYNAMIC_IMPORTS = {"import_module", "__import__"}
# Code loaded from a path rather than imported by name: without a literal path, what it runs cannot be known.
PATH_LOADERS = {"spec_from_file_location", "run_path", "SourceFileLoader", "load_source"}
RENAMING_CALLS = {"with_name", "with_stem"}  # a computed name replaces the whole file name
# A file name built at run time ("test_{n}.py", name + ".json", "%s.js" % stem): it may be any project file whose
# name matches it with the computed part as a wildcard, so that pattern joins what the suite depends on.
FILE_SUFFIX_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")
FORMAT_SLOT_RE = re.compile(r"%[-#0 +]*\d*[sdr]|\{[^{}]*\}")
HOLE = "\0"
NAME_TOKEN_RE = re.compile(r"[^\s/\\'\"`(),:;=<>\[\]{}|&!#$%^+]+")
DOTTED_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
MAX_SURFACE_BYTES = 4_000_000
AT_BASE = "base"  # a path a change manifest does not list is as its branch base has it


def _project_files(root: Path) -> list[str] | None:
    """Every file of the project as Git sees it: tracked or untracked, never one it ignores (a build/lib copy, a
    virtualenv), so a same-named copy no suite runs is never followed. None outside a Git checkout."""
    try:
        done = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "ls-files", "-z", "--cached", "--others",
                               "--exclude-standard"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    paths = {os.fsdecode(p) for p in done.stdout.split(b"\0") if p}
    return sorted(p for p in paths if (root / p).is_file())  # a tracked file deleted in the checkout is not there


def _project_index(root: Path) -> dict[str, list[str]]:
    """Every project file by its name, so a file named anywhere in a suite's code joins what it depends on. In a Git
    checkout, the files Git does not ignore; elsewhere every file outside hidden and cache directories."""
    index: dict[str, list[str]] = {}
    listed = _project_files(root)
    if listed is not None:
        for rel in listed:
            index.setdefault(posixpath.basename(rel), []).append(rel)
        return index
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SURFACE_SKIP_DIRS]
        for name in files:
            index.setdefault(name, []).append(Path(directory, name).relative_to(root).as_posix())
    return index


def _rendered(node: ast.AST) -> str | None:
    """A string expression's text with HOLE for each part computed at run time; None when it has no literal text."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else HOLE
                       for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _rendered(node.left), _rendered(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else HOLE) + (right if right is not None else HOLE)
    return None


def _computed_name(rendered: str | None) -> str | None:
    """The wildcard pattern of a file name computed at run time ("test_*.py"), or None when the file name itself is
    literal (any literal name is a name the suite mentions) or names no file (it has no suffix)."""
    if rendered is None:
        return None
    name = posixpath.basename(FORMAT_SLOT_RE.sub(HOLE, rendered).replace("\\", "/"))
    if HOLE not in name or not FILE_SUFFIX_RE.search(name.replace(HOLE, "")):
        return None
    return re.sub(HOLE + "+", "*", name)


# Reading a file by a path built at run time (_computed_reads): `open(p)`, `p.read_text()`, `p.read_bytes()`,
# `p.open()` and a copy's source. Path building: `a / b`, Path(a, b), os.path.join(a, b), a.joinpath(b).
READ_METHODS = {"read_text", "read_bytes", "open"}
COPY_CALLS = {"copy", "copy2", "copyfile", "copytree"}
PATH_CALLS = {"Path", "PurePath", "PosixPath", "join", "joinpath"}
SAME_PATH_METHODS = {"resolve", "absolute", "expanduser"}
ANCHOR_CALLS = {"cwd", "getcwd"}  # suites run from the project root
UNBOUND = object()  # a name bound some way that is not followed (a parameter, a loop over computed values)
MAX_PATH_DEPTH = 6
# Dependency analysis is bounded work: it runs synchronously before every collection, so a module whose bindings
# would take longer to follow than a suite takes to run is given up as unknown (its suite then runs), never waited
# for. Steps count every node and binding followed in one file; the deadline bounds one suite's whole surface.
MAX_SURFACE_STEPS = 400_000
SURFACE_TIMEOUT_S = 20.0


class AnalysisBudget(Exception):
    """One file's dependency analysis exceeded its bounded work (MAX_SURFACE_STEPS or SURFACE_TIMEOUT_S)."""


class _Budget:
    """The work one file's analysis may do: each followed node or binding is a step (_step), and past the step
    limit or the deadline the analysis is abandoned (AnalysisBudget) and the file reads as unknown."""
    __slots__ = ("steps", "limit", "deadline")

    def __init__(self, limit: int | None = None, deadline: float | None = None):
        self.steps, self.limit, self.deadline = 0, MAX_SURFACE_STEPS if limit is None else limit, deadline

    def step(self) -> None:
        self.steps += 1
        if self.steps > self.limit:
            raise AnalysisBudget(f"more than {self.limit} analysis steps")
        if self.deadline is not None and self.steps % 256 == 0 and time.monotonic() > self.deadline:
            raise AnalysisBudget(f"longer than {SURFACE_TIMEOUT_S:g} s")


def _step(budget: _Budget | None) -> None:
    if budget is not None:
        budget.step()


def _name_bindings(tree: ast.AST) -> dict[str, list]:
    """Every value each name (and `.attribute`) is bound to anywhere in the module, scope aside: a name bound more
    than one way has every one of them. A loop over literal strings binds each; any other binding is UNBOUND."""
    found: dict[str, list] = {}

    def key(target: ast.AST) -> str | None:
        return target.id if isinstance(target, ast.Name) else "." + target.attr \
            if isinstance(target, ast.Attribute) else None

    def bind(target: ast.AST, value) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            items = value.elts if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts) \
                else [UNBOUND] * len(target.elts)
            for sub, item in zip(target.elts, items):
                bind(sub, item)
        elif key(target):
            found.setdefault(key(target), []).append(value)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
            bind(node.target, node.value if not isinstance(node, ast.AugAssign) else UNBOUND)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            literal = isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)) and all(
                isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.iter.elts)
            for value in (node.iter.elts if literal else [UNBOUND]):
                bind(node.target, value)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    bind(item.optional_vars, UNBOUND)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                        *filter(None, [node.args.vararg, node.args.kwarg])]:
                found.setdefault(arg.arg, []).append(UNBOUND)
        elif isinstance(node, ast.ImportFrom):
            # A project constant imported by name (ROOT, STATIC) may be a project location this module cannot see.
            for alias in node.names:
                name = alias.asname or alias.name
                found.setdefault(name, []).append("anchor" if name.isupper() else UNBOUND)
    return found


def _call_name(node: ast.AST) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _path_parts(node: ast.AST) -> tuple[ast.AST | None, ast.AST] | None:
    """(the directory part, the last component) of a path-building expression, or None when it builds no path."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return node.left, node.right
    if isinstance(node, ast.Call) and _call_name(node) in PATH_CALLS and node.args:
        if _call_name(node) == "joinpath" and isinstance(node.func, ast.Attribute):
            return (ast.BinOp(node.func.value, ast.Div(), node.args[-2]) if len(node.args) > 1
                    else node.func.value), node.args[-1]
        if len(node.args) == 1:
            return None, node.args[0]
        return ast.Call(node.func, node.args[:-1], []), node.args[-1]
    return None


def _unwrap(node: ast.AST) -> ast.AST:
    """The path an expression names when it only normalises another (p.resolve(), Path(p), str(p))."""
    while isinstance(node, ast.Call):
        name = _call_name(node)
        if name in SAME_PATH_METHODS and isinstance(node.func, ast.Attribute) and not node.args:
            node = node.func.value
        elif name in ("Path", "PurePath", "PosixPath", "str", "fspath", "join") and len(node.args) == 1:
            node = node.args[0]
        else:
            break
    return node


def _directory(node: ast.AST | None, here: str, bound: dict, depth: int = 0, budget: _Budget | None = None) -> str | None:
    """The project directory (relative, POSIX) a path expression names, or None when it cannot be told. `__file__`
    is this module; a relative literal or the working directory is the project root, where suites run. A name bound
    more than once names a directory only when every binding names the same one."""
    if node is None:
        return ""
    if depth > MAX_PATH_DEPTH:
        return None
    _step(budget)
    node = _unwrap(node)
    found = None
    if isinstance(node, ast.Name) and node.id == "__file__":
        found = here
    elif isinstance(node, ast.Constant) and isinstance(node.value, str) and not node.value.startswith(("/", "~")):
        found = node.value
    elif isinstance(node, ast.Call) and _call_name(node) in ANCHOR_CALLS:
        found = "."
    elif isinstance(node, ast.Call) and _call_name(node) == "Path" and not node.args:
        found = "."
    elif isinstance(node, ast.Attribute) and node.attr == "parent":
        inner = _directory(node.value, here, bound, depth + 1, budget)
        found = posixpath.dirname(posixpath.normpath(inner)) if inner is not None else None
    elif isinstance(node, ast.Call) and _call_name(node) == "dirname" and len(node.args) == 1:
        inner = _directory(node.args[0], here, bound, depth + 1, budget)
        found = posixpath.dirname(posixpath.normpath(inner)) if inner is not None else None
    elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents" \
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
        inner = _directory(node.value.value, here, bound, depth + 1, budget)
        if inner is not None:
            inner = posixpath.normpath(inner)
            for _ in range(node.slice.value + 1):
                inner = posixpath.dirname(inner)
        found = inner
    elif isinstance(node, (ast.Name, ast.Attribute)):
        values = bound.get(node.id if isinstance(node, ast.Name) else "." + node.attr) or []
        if values and all(isinstance(v, ast.AST) for v in values):
            named = {_directory(v, here, bound, depth + 1, budget) for v in values}
            found = named.pop() if len(named) == 1 else None
    else:
        parts = _path_parts(node)
        if parts and isinstance(parts[1], ast.Constant) and isinstance(parts[1].value, str):
            inner = _directory(parts[0], here, bound, depth + 1, budget)
            found = posixpath.join(inner, parts[1].value) if inner is not None else None
    if found is None:
        return None
    found = posixpath.normpath(found or ".")
    return None if found == ".." or found.startswith("../") else "" if found == "." else found


def _anchored(node: ast.AST | None, bound: dict, depth: int = 0, budget: _Budget | None = None) -> bool:
    """Whether a path expression may name a project location: it involves `__file__`, the working directory, a
    relative literal, or a name bound to such a value (or a project constant imported by name). A location built
    only from values handed in at run time (a temporary directory, an argument) is not the project's."""
    if node is None or depth > MAX_PATH_DEPTH:
        return node is not None
    _step(budget)
    node = _unwrap(node)
    if any((isinstance(n, ast.Name) and n.id == "__file__") or (isinstance(n, ast.Attribute) and n.attr == "__file__")
           or (isinstance(n, ast.Call) and _call_name(n) in ANCHOR_CALLS) for n in ast.walk(node)):
        return True
    rendered = _rendered(node)
    if rendered is not None:  # a relative literal, or a relative name with computed parts ("fixtures/{n}.json")
        return not rendered.startswith(("/", "~", HOLE)) and "://" not in rendered  # a URL is no project path
    if isinstance(node, ast.Call) and _call_name(node) == "Path" and not node.args:
        return True
    if isinstance(node, (ast.Name, ast.Attribute)):
        values = bound.get(node.id if isinstance(node, ast.Name) else "." + node.attr) or []
        if any(v == "anchor" or (isinstance(v, ast.AST) and _anchored(v, bound, depth + 1, budget)) for v in values):
            return True
        return isinstance(node, ast.Attribute) and _anchored(node.value, bound, depth + 1, budget) \
            and node.attr not in ("name", "stem", "suffix")
    if isinstance(node, ast.Attribute) or isinstance(node, ast.Subscript):
        return _anchored(node.value, bound, depth + 1, budget)
    parts = _path_parts(node)
    return bool(parts) and parts[0] is not None and _anchored(parts[0], bound, depth + 1, budget)


def _last_names(node: ast.AST, bound: dict, depth: int = 0, budget: _Budget | None = None) -> list[str | None]:
    """The file names the last component of a path may be, HOLE for each computed part; None for a name computed
    entirely at run time."""
    if depth > MAX_PATH_DEPTH:
        return [None]
    _step(budget)
    node = _unwrap(node)
    rendered = _rendered(node)
    if rendered is not None:
        return [posixpath.basename(FORMAT_SLOT_RE.sub(HOLE, rendered).replace("\\", "/"))]
    parts = _path_parts(node)
    if parts:
        return _last_names(parts[1], bound, depth + 1, budget)
    if isinstance(node, (ast.Name, ast.Attribute)):
        values = bound.get(node.id if isinstance(node, ast.Name) else "." + node.attr) or [UNBOUND]
        return [name for v in values
                for name in (_last_names(v, bound, depth + 1, budget) if isinstance(v, ast.AST) else [None])]
    return [None]


def _read_targets(node: ast.Call) -> list[ast.AST]:
    """The paths a call reads: open's first argument unless opened only to write, a read method's receiver, a
    copy's source."""
    name = _call_name(node)
    module_open = isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
        and node.func.value.id in ("io", "codecs", "os", "builtins")
    if name == "open" and (isinstance(node.func, ast.Name) or module_open) and node.args:
        target, modes = node.args[0], node.args[1:2] + [k.value for k in node.keywords if k.arg == "mode"]
    elif name in READ_METHODS and isinstance(node.func, ast.Attribute):
        target, modes = node.func.value, node.args[:1] + [k.value for k in node.keywords if k.arg == "mode"]
    elif name in COPY_CALLS and node.args:
        return [node.args[0]]
    elif name in PATH_LOADERS:  # code loaded from a path: the location is read like any file
        location = node.args[0] if name == "run_path" and node.args else node.args[1] if len(node.args) > 1 else None
        location = next((k.value for k in node.keywords if k.arg in ("location", "path", "pathname", "path_name")),
                        location)
        return [location] if location is not None else []
    else:
        return []
    mode = modes[0].value if modes and isinstance(modes[0], ast.Constant) and isinstance(modes[0].value, str) else "r"
    return [] if set(mode) & set("wax") and "+" not in mode else [target]


def _project_anchor(node: ast.AST, bound: dict, memo: dict, budget: _Budget | None = None) -> bool:
    """Whether an expression is or derives from the project's own location: `__file__`, the working directory,
    Path(), or a project constant imported by name, directly or through names bound to them. Unlike _anchored, a
    plain relative string (a URL, a ref name, a label) is not one.

    Build reverse binding edges once, then propagate known anchors to their users. Each edge is followed once;
    cycles without an anchor remain false, including cycles with many branches. No recursive binding walk is
    needed, and every inspected node and edge counts against the file's analysis budget."""
    def references(expression):
        keys, anchored = set(), False
        for n in ast.walk(expression):
            _step(budget)
            anchored |= ((isinstance(n, (ast.Name, ast.Attribute))
                          and getattr(n, "id", getattr(n, "attr", None)) == "__file__")
                         or (isinstance(n, ast.Call) and (_call_name(n) in ANCHOR_CALLS
                             or (_call_name(n) == "Path" and not n.args))))
            if isinstance(n, ast.Name):
                keys.add(n.id)
            elif isinstance(n, ast.Attribute):
                keys.add("." + n.attr)
        return keys, anchored

    if not memo.get("__anchors_ready__"):
        users, pending = {}, []
        for key, values in bound.items():
            memo[key] = False
            for value in values:
                _step(budget)
                if value == "anchor":
                    pending.append(key)
                elif isinstance(value, ast.AST):
                    keys, anchored = references(value)
                    if anchored:
                        pending.append(key)
                    for dependency in keys:
                        users.setdefault(dependency, set()).add(key)
        while pending:
            key = pending.pop()
            _step(budget)
            if memo.get(key):
                continue
            memo[key] = True
            pending.extend(users.get(key, ()))
        memo["__anchors_ready__"] = True
    keys, anchored = references(node)
    return anchored or any(memo.get(key, False) for key in keys)


def _builds_path(node: ast.AST) -> bool:
    """Whether an expression joins a directory and a name: `a / b`, Path(a, b), os.path.join(a, b), a.joinpath(b)."""
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, ast.Div)
    return isinstance(node, ast.Call) and _call_name(node) in PATH_CALLS \
        and (len(node.args) > 1 or (_call_name(node) == "joinpath" and bool(node.args)))


def _enumerated(node: ast.Call, here: str, bound: dict, budget: _Budget | None = None) -> str | None:
    """The project directory a listing call enumerates (`os.listdir(d)`, `d.iterdir()`, `d.glob(p)`, `os.walk(d)`),
    or None when it cannot be told: `listdir()` and `scandir()` alone list the working directory, the project root."""
    name = _call_name(node)
    if name in ("iterdir", "glob", "rglob"):
        return _directory(node.func.value, here, bound, budget=budget) if isinstance(node.func, ast.Attribute) \
            else None
    if node.args:
        return _directory(node.args[0], here, bound, budget=budget)
    return "" if name in ("listdir", "scandir") else None


def _computed_reads(tree: ast.AST, here: str, budget: _Budget | None = None,
                    bound: dict | None = None) -> tuple[list[str], list[str]]:
    """(file-name patterns, project-path patterns) of every project file this module may read, load as code or name
    by a path computed at run time. A path whose directory is known is confined to it ("harmony/static/*");
    otherwise any file whose name fits may be it ("*" for a name computed entirely). A literal name is already one
    the module names.

    A project path is assembled in code before anything reads it, so it is followed where it is assembled, not only
    where it is read: every join of a project location (_anchored) with a computed name, and every string built
    from a project location or a relative directory with a computed name ("docs/" + name, f"{ROOT}/{name}"),
    counts wherever it appears. A function reading a path its caller passes (`def load(p): Path(p).read_text()`)
    therefore adds nothing itself: what it can read is what some caller assembles (a literal name, a computed
    pattern or such a join), each counted at that caller. A value from a temporary directory or an argument alone
    is not the project's."""
    bound = bound if bound is not None else _name_bindings(tree)
    names, paths, anchors = [], [], {}

    def place(folder: str | None, last_names: list[str | None]) -> None:
        for name in last_names:
            if name is not None and HOLE not in name:
                continue  # a literal name: already one the module names
            pattern = re.sub(HOLE + "+", "*", name) if name else "*"
            if folder is not None:
                paths.append(posixpath.join(folder, pattern) if folder else pattern)
            else:
                names.append(pattern)

    def relative_head(rendered: str) -> str | None:
        """The literal relative directory before a computed name ("docs" of "docs/{name}"), else None."""
        head = posixpath.dirname(FORMAT_SLOT_RE.sub(HOLE, rendered).replace("\\", "/"))
        if not head or HOLE in head or head.startswith(("/", "~")):
            return None
        head = posixpath.normpath(head)
        return None if head == ".." or head.startswith("../") else "" if head == "." else head

    def expand(target: ast.AST, depth: int = 0) -> list[tuple[ast.AST | None, ast.AST]]:
        """(directory, last component) of each path a read target may be: a name is each value bound to it; one
        bound by a parameter or a loop over computed values is not a project location (_anchored)."""
        _step(budget)
        target = _unwrap(target)
        parts = _path_parts(target)
        if parts:
            return [parts]
        values = bound.get(target.id if isinstance(target, ast.Name) else "." + target.attr) or [] \
            if isinstance(target, (ast.Name, ast.Attribute)) and depth < MAX_PATH_DEPTH else []
        if values:
            return [p for v in values if isinstance(v, ast.AST) for p in expand(v, depth + 1)] \
                + ([(None, target)] if "anchor" in values else [])
        return [(None, target)] if _anchored(target, bound, budget=budget) else []

    for node in ast.walk(tree):
        _step(budget)
        targets = _read_targets(node) if isinstance(node, ast.Call) else []
        if _builds_path(node):
            targets.append(node)
        for target in targets:
            for directory, last in expand(target):
                _step(budget)
                if directory is not None and not _anchored(directory, bound, budget=budget):
                    continue
                if directory is None and not _anchored(last, bound, budget=budget):
                    continue
                folder = _directory(directory, here, bound, budget=budget) if directory is not None else None
                rendered = _rendered(_unwrap(last)) if directory is None else None
                head = relative_head(rendered) if rendered is not None else None
                if head is not None:  # "docs/{name}": the literal directory before the computed name
                    folder = head
                place(folder, _last_names(last, bound, budget=budget))
        rendered = _rendered(node) if isinstance(node, ast.JoinedStr) or (
            isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)) else None
        if rendered is None or HOLE not in rendered:
            continue
        text = FORMAT_SLOT_RE.sub(HOLE, rendered).replace("\\", "/")
        last = posixpath.basename(text)
        if HOLE not in last or "/" not in text:
            continue  # a computed name without a directory is a pattern already (_computed_name), or no path
        # A path string built from a project location (f"{ROOT}/{name}", HERE + "/" + name) or from a relative
        # directory ("docs/" + name): its computed name may be any file there, or of that name anywhere. One walk
        # of the expression covers every name and call in it.
        from_project = _project_anchor(node, bound, anchors, budget)
        head = relative_head(text) if not text.startswith(HOLE) and "://" not in text else None
        if from_project or head is not None:
            place(None if from_project else head, [last])
    return names, paths


def _python_refs(source: str, here: str = "", deadline: float | None = None) -> dict | None:
    """What one Python file (`here`, project-relative) imports and names, from its source (nothing is imported or
    run); None when an import's module name is computed at run time, so what it loads cannot be known, or when
    following its bindings exceeds the bounded work (AnalysisBudget: MAX_SURFACE_STEPS, or `deadline`, a monotonic
    time). Code loaded from a path (spec_from_file_location, run_path) is a read of that path (_computed_reads): a
    literal location is a name it mentions, and one its caller passes is counted where that caller assembles it. A
    file name it computes ("test_{n}.py") is a pattern: any project file matching it may be one it reads, and so may
    any file a path computed from a project location can reach (_computed_reads). A directory it lists is every
    file there (`paths`) when the directory is known, else `enumerates`: any file at all."""
    tree = ast.parse(source)
    budget = _Budget(deadline=deadline)
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    refs = {"imports": [], "strings": [], "patterns": [], "paths": [], "enumerates": False}
    bound = _name_bindings(tree)
    refs["patterns"], refs["paths"] = _computed_reads(tree, here, budget, bound)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs["imports"] += [(alias.name, 0) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            prefix = node.module + "." if node.module else ""
            refs["imports"] += [(node.module or "", node.level)] + [(prefix + a.name, node.level) for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            refs["strings"].append(node.value)
            pattern = _computed_name(node.value) if FORMAT_SLOT_RE.search(node.value) else None
            if pattern:  # a "%s.py" or "{}.json" template
                refs["patterns"].append(pattern)
        elif isinstance(node, (ast.JoinedStr, ast.BinOp)):
            pattern = _computed_name(_rendered(node))
            if pattern:
                refs["patterns"].append(pattern)
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            first = node.args[0] if node.args else None
            literal = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
            if name in DYNAMIC_IMPORTS:
                if literal is None:
                    return None
                refs["imports"].append((literal, 0))
            elif name in ENUMERATING_CALLS:
                if name in ("glob", "rglob") and literal is not None:
                    folder = _enumerated(node, here, bound, budget)
                    pattern = posixpath.normpath(posixpath.join(folder, literal)) if folder else None
                    if folder and not literal.startswith("/") and pattern != ".." and not pattern.startswith("../"):
                        # A generic suffix is concrete inside a known project
                        # directory. Keep that boundary rather than making it
                        # an unbounded basename pattern (e.g. *.json).
                        refs["paths"].append(pattern)
                    else:
                        refs["patterns"].append(posixpath.basename(literal))
                else:  # a directory listing may read any file in it, by no name: a module there too
                    folder = _enumerated(node, here, bound, budget)
                    if folder is None:
                        refs["enumerates"] = True
                    else:
                        refs["paths"].append(posixpath.join(folder, "*") if folder else "*")
            elif name in RENAMING_CALLS and literal is None:
                refs["patterns"].append("*")  # a file named entirely at run time may be any file
            elif name == "with_suffix" and literal:
                refs["patterns"].append("*" + literal)  # its stem is computed: any file with that suffix
    return refs


def _module_files(root: Path, roots: list[Path], module: str, known: set[str] | None = None) -> list[str]:
    """The project files importing `module` from these search roots may load: the module and its packages' inits.
    Search-path edits can expose another project copy, so include every matching project module and follow its
    imports too. Only project files (`known`, when given) count; ignored build copies never become dependencies."""
    parts = [part for part in module.split(".") if part]
    search_roots = list(roots)
    if known is not None and parts:
        stem = "/".join(parts)
        for rel in known:
            if rel == stem + ".py" or rel.endswith("/" + stem + ".py"):
                base = (root / rel).parents[len(parts) - 1]
            elif rel == stem + "/__init__.py" or rel.endswith("/" + stem + "/__init__.py"):
                base = (root / rel).parents[len(parts)]
            else:
                continue
            if base not in search_roots:
                search_roots.append(base)
    found = []
    for base in search_roots:
        for n in range(1, len(parts) + 1):
            stem = base.joinpath(*parts[:n])
            for candidate in (Path(str(stem) + ".py"), stem / "__init__.py"):
                with contextlib.suppress(OSError, ValueError):
                    if candidate.is_file():
                        rel = candidate.resolve().relative_to(root).as_posix()
                        if known is None or rel in known:
                            found.append(rel)
    return found


def suite_surface(project_root: Path, directory: str, pattern: str, *, index: dict | None = None,
                  memo: dict | None = None, unknown: dict | None = None) -> dict | None:
    """What one suite's result can depend on, read from source: {"files", "names", "modules", "patterns",
    "enumerates"}; None when it cannot be established (an import or loaded path computed at run time, unparsable
    source, a file it depends on that cannot be read whole, or dependency analysis past its bounded work:
    SURFACE_TIMEOUT_S for the suite, MAX_SURFACE_STEPS for one file), with why in `unknown["why"]` when given.

    `files` are its test module and, transitively, every project file it imports (searched from the importing file's
    directory, the suite directory and each of its parents up to the project root) or names in a string; `names` and
    `modules` every file and module name its code mentions, so a module put on sys.path some other way still counts.
    `patterns` are file names and `paths` project paths a computed name may be (_computed_reads). `enumerates` says
    some of that code lists a directory without a literal pattern. Only project files are followed (_project_index):
    a same-named copy Git ignores (build/lib) is not code the suite runs."""
    root = Path(project_root).resolve()
    start = root / directory
    ancestors = [start] + [p for p in start.parents if p == root or root in p.parents]
    index = index if index is not None else _project_index(root)
    known = {rel for paths in index.values() for rel in paths}
    memo = memo if memo is not None else {}
    surface = {"files": set(), "names": set(), "modules": set(), "patterns": set(), "paths": set(),
               "enumerates": False}
    unknown = unknown if unknown is not None else {}
    queue = [path.relative_to(root).as_posix() for path in start.rglob(pattern) if path.is_file()]
    if not queue:
        unknown["why"] = f"no suite matches {directory}/{pattern}"
        return None
    # unittest discovery can import nested packages, including their load_tests hooks.
    queue.extend(path.relative_to(root).as_posix() for path in start.rglob("__init__.py"))
    deadline = time.monotonic() + SURFACE_TIMEOUT_S
    while queue:
        rel = queue.pop()
        if rel in surface["files"]:
            continue
        surface["files"].add(rel)
        path = root / rel
        if rel not in memo:
            if time.monotonic() > deadline:  # the suite's whole surface is bounded work, not only each file's
                unknown["why"] = f"reading its dependencies took longer than {SURFACE_TIMEOUT_S:g} s (at {rel})"
                return None
            # A file that cannot be read whole (gone, unreadable, too large) may name anything: nothing is known.
            try:
                if path.stat().st_size > MAX_SURFACE_BYTES:
                    raise ValueError("too large to read")
                text = path.read_text(encoding="utf-8", errors="replace")
                memo[rel] = _python_refs(text, rel, deadline) if rel.endswith(".py") else {
                    "imports": [], "strings": [text], "patterns": [], "paths": [], "enumerates": False}
            except AnalysisBudget as exc:
                memo[rel] = None
                unknown["why"] = f"following {rel}'s bindings took {exc}"
            except (OSError, SyntaxError, ValueError, RecursionError) as exc:
                memo[rel] = None
                unknown["why"] = f"{rel} cannot be read whole ({exc.__class__.__name__})"
        refs = memo[rel]
        if refs is None:
            unknown.setdefault("why", f"what {rel} loads is computed at run time, or it could not be read")
            return None
        surface["enumerates"] |= refs["enumerates"]
        surface["patterns"].update(refs["patterns"])
        surface["paths"].update(refs["paths"])
        for module, level in refs["imports"]:
            surface["modules"].update(part for part in module.split(".") if part)
            queue += _module_files(root, [path.parents[level - 1]] if level else [path.parent, *ancestors], module,
                                   known)
        for text in refs["strings"]:
            for token in NAME_TOKEN_RE.findall(text):
                surface["names"].add(token)
                queue += index.get(token, [])
                if DOTTED_RE.fullmatch(token):  # `-m harmony.cli`, a module named in a string
                    surface["modules"].update(token.split("."))
                    queue += _module_files(root, ancestors, token, known)
    return surface


def affecting(surface: dict, delta: list[str]) -> list[str]:
    """The changed paths that may change this suite's result: a file it loads or names, a module it imports by name,
    a file matching a pattern it lists or a project path a computed read (or a listing of a known directory) may
    reach, or, when it lists a directory that cannot be told, any file at all. A listing sees every file there by
    presence and name, a module included (`len(os.listdir("pkg"))` changes when pkg/new.py appears), and may read
    any of them; only a module it neither imports, names, lists nor reads never counts."""
    hits = []
    for path in delta:
        name = posixpath.basename(path)
        stem, suffix = posixpath.splitext(name)
        module = posixpath.basename(posixpath.dirname(path)) if name == "__init__.py" else stem
        if (surface["enumerates"] or path in surface["files"] or name in surface["names"]
                or any(fnmatch.fnmatchcase(name, pattern) for pattern in surface["patterns"])
                or any(fnmatch.fnmatchcase(path, pattern) for pattern in surface.get("paths") or ())
                or (suffix == ".py" and module in surface["modules"])):
            hits.append(path)
    return hits


# What `affecting` finds is everything a suite may reach, so a module every suite loads through shared code, or a
# directory listing nobody can tell, makes every change touch every suite. A reason to run a suite is narrower
# (relevance): its own test code (suite_test_code) changed or names what changed in a module it loads, or uses
# anything that uses what changed there (reaching: a caller, a constant's reader, a subclass, an alias, through every
# module it loads), or it names or reads a changed file specifically. A module's change is the top-level definitions whose source differs
# (_definitions, changed_definitions); a change to anything else in it (an import, a statement run on import), a
# deleted module, or a version that cannot be read is the whole module's, and then every suite loading it is
# affected, as before. Only how a suite reaches a change is judged here: a check carrying a criterion's proof runs
# whatever the change (_obligation), and every collection selects again from the whole plan.
GENERIC_PATTERN_RE = re.compile(r"\*+(?:\.[A-Za-z0-9]+)?")  # "*", "*.json": any file (of a kind) at all
ABSENT = object()  # a module version that does not exist: the module is new, or was deleted


def _definitions(source: str | None) -> dict[str, list[str]] | None:
    """A module's top-level definitions by the name each binds (functions, classes, a class's methods also under
    their own name, and assignments to plain names), each a digest of its code as Python parses it (comments,
    blank lines and positions excluded); "" collects every other statement but the module docstring. None when
    there is no source or it cannot be parsed."""
    if source is None:
        return None
    try:
        body = ast.parse(source).body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            body = body[1:]
        found: dict[str, list[str]] = {}

        def add(name: str, node: ast.AST) -> None:
            found.setdefault(name, []).append(hashlib.sha256(ast.dump(node).encode()).hexdigest()[:16])
        for node in body:
            targets = node.targets if isinstance(node, ast.Assign) else \
                [node.target] if isinstance(node, ast.AnnAssign) else []
            names = [n for target in targets for n in (target.elts if isinstance(target, ast.Tuple) else [target])]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                add(node.name, node)
                for member in node.body if isinstance(node, ast.ClassDef) else ():
                    # A method is reached on an instance by its name; a dunder one by the class it belongs to.
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                            and not (member.name.startswith("__") and member.name.endswith("__")):
                        add(member.name, member)
            elif names and all(isinstance(n, ast.Name) for n in names):
                for n in names:
                    add(n.id, node)
            else:
                add("", node)
        return found
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def changed_definitions(earlier: object, now: object, module: str) -> set[str] | None:
    """The definitions a module's change touches between two versions (_definitions, or ABSENT): the names whose
    definitions differ. A new module is its own name only: what reaches it is whatever imports or names it. None when
    the change is the whole module's: a version that cannot be read, a deleted module, or a changed statement that
    is no definition."""
    if earlier is ABSENT and isinstance(now, dict):
        return {module}
    if not (isinstance(earlier, dict) and isinstance(now, dict)) or earlier.get("", []) != now.get("", []):
        return None
    return {name for name in set(earlier) | set(now) if earlier.get(name) != now.get(name)}


def _mentions(source: str) -> set[str]:
    """Every name a module's code reaches by name: each attribute it reads, each name it imports (its dotted parts
    and alias), and each part of every name-like word in its strings (a patch target "harmony.te.build_prompt", a
    path "harmony/phase_context.py"). A plain variable name is its own, never another module's."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.update(part for part in node.name.split(".") + [node.asname or ""] if part)
            if node.name == "*":
                found.add(STAR_IMPORT)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.update(node.module.split("."))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for token in NAME_TOKEN_RE.findall(node.value):
                found.update(part for part in re.split(r"[./\\]", token) if part)
    return found


STAR_IMPORT = "import *"  # what _mentions holds for code importing every name of a module (no string part has a space)


MUTATING_METHODS = {"append", "extend", "insert", "update", "setdefault", "add", "pop", "popitem", "remove", "clear",
                    "discard", "sort", "reverse"}


# What code uses is a set of qualified names (module, name): a module by its file's stem, "" for the module itself;
# METHOD for a method, or an attribute of an object whose class cannot be told (any class's method of that name);
# ANY for an attribute of what an imported module holds (os.path.join, te.store.read): any module's.
METHOD = "."
ANY = "*"
ATTRIBUTE_CALLS = {"getattr", "hasattr", "setattr", "delattr"}
# A method every dict, list, set or string has (update, get, pop, items, ...): called on an object that is certainly
# one of those (_builtin_value), it is the built-in one, not any class's of that name. On any other object (a
# parameter, an attribute, what a call returns, a name such as `dict` or `str` that the module or an import may
# rebind) the class cannot be told, so it may be a class's own (Settings.get).
BUILTIN_METHODS = {name for kind in (dict, list, set, frozenset, str, bytes, tuple) for name in dir(kind)
                   if not name.startswith("_")}
BUILTIN_LITERALS = (ast.Dict, ast.List, ast.Set, ast.Tuple, ast.DictComp, ast.ListComp, ast.SetComp, ast.JoinedStr)


def _builtin_value(node: ast.AST, containers: set[str]) -> bool:
    """Whether an expression is certainly a built-in container or string by its own syntax: a literal, a
    comprehension, an f-string, or a local name every binding of which is one of those (`containers`). A call or a
    name (`dict(x)`, `str.join`) is never one: what the name stands for is not told by the name."""
    if isinstance(node, BUILTIN_LITERALS) or isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return True
    return isinstance(node, ast.Name) and node.id in containers


COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _scope_parts(n: ast.AST) -> tuple[list, list] | None:
    """What of a function, lambda, class or comprehension runs in the scope holding it (decorators, defaults,
    annotations, bases, a comprehension's first iterable) and what in its own: (outer, inner); None for other code."""
    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = n.args
        every = args.posonlyargs + args.args + args.kwonlyargs + [a for a in (args.vararg, args.kwarg) if a]
        outer = args.defaults + [d for d in args.kw_defaults if d] + [a.annotation for a in every if a.annotation]
        if isinstance(n, ast.Lambda):
            return outer, [n.body]
        return [*n.decorator_list, *outer, *([n.returns] if n.returns else []), *getattr(n, "type_params", [])], n.body
    if isinstance(n, ast.ClassDef):
        return [*n.decorator_list, *n.bases, *n.keywords, *getattr(n, "type_params", [])], n.body
    if isinstance(n, COMPREHENSIONS):
        first, *rest = n.generators
        return [first.iter], [*([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]), first.target,
                              *first.ifs, *rest]
    return None


def _walrus_targets(code: list) -> set[str]:
    """The names a comprehension's own code (`code`) binds by `:=`, which bind them in the scope holding it, as do
    those of a comprehension it holds (but not those of a function, lambda or class it holds)."""
    found: set[str] = set()
    todo = list(code)
    while todo:
        n = todo.pop()
        if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
            found.add(n.target.id)
        if not isinstance(n, SCOPES):
            todo += ast.iter_child_nodes(n)
    return found


def _scope_bindings(node: ast.AST) -> tuple[set[str], set[str], set[str]]:
    """What a function, lambda, class or comprehension (`node`; any other code: what it binds where it runs) binds in
    its own scope, not in one it holds: (the names it binds other than by an import, those it declares global, the
    local names it binds only by plain assignments of a built-in container or string, _builtin_value: `out = {}` then
    `out.update(x)`). A name bound any other way (a parameter, a loop, `with` or comprehension target, an augmented,
    unpacking or `:=` assignment, an import, a definition, an exception), or declared nonlocal or global there or in
    any scope it holds (which may rebind it), is not such a container."""
    plain: set[int] = set()  # the Name targets of plain assignments of a built-in container or string
    literal: set[str] = set()  # names bound by one of those
    others: set[str] = set()  # names bound any other way, an import too
    imported: set[str] = set()
    declared: set[str] = set()
    globals_: set[str] = set()
    parts = _scope_parts(node)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = node.args
        others |= {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg] if a}
    todo = list(parts[1]) if parts else [node]
    while todo:
        n = todo.pop()
        held = _scope_parts(n)
        if held is not None:  # its own names are its own; what runs here (outer), and its `:=` targets, are this one's
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                others.add(n.name)
            if isinstance(n, COMPREHENSIONS):
                others |= _walrus_targets(held[1])
            declared |= {name for m in ast.walk(n) if isinstance(m, (ast.Global, ast.Nonlocal)) for name in m.names}
            todo += held[0]
            continue
        if isinstance(n, ast.NamedExpr) and isinstance(node, COMPREHENSIONS):
            todo.append(n.value)  # its target binds in the scope holding the comprehension (_walrus_targets)
            continue
        if isinstance(n, ast.Global):
            globals_.update(n.names)
        if isinstance(n, (ast.Global, ast.Nonlocal)):
            declared.update(n.names)
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            (literal if id(n) in plain else others).add(n.id)
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            others.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            others.add(n.rest)
        elif isinstance(n, ast.alias):
            imported.add(n.asname or n.name.split(".")[0])
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) \
            and n.value is not None else []
        if targets and _builtin_value(n.value, set()):
            plain.update(id(target) for target in targets if isinstance(target, ast.Name))
        todo += ast.iter_child_nodes(n)
    return (literal | others) - globals_, globals_, literal - others - imported - declared


def _scoped(node: ast.AST, either: set[str] = frozenset()):
    """Every node of a piece of code with (the names local where it runs, those of them certainly a built-in container
    or string there: _scope_bindings), `either` naming what the class body it runs in binds (code a module-level
    class holds, analysed on its own). A function's, lambda's, class's or comprehension's own names are local only
    within it, never in the code holding it (an unused nested `settings = {}` says nothing of the `settings` around
    it); a function's or comprehension's also in the functions and comprehensions it holds unless declared global
    there, a class's in neither. Only a function's or comprehension's own plain assignments make a name such a
    container, never an enclosing one's: a use there before the assignment fails. A class body's use of a name it
    binds is the module's until it binds it (`result = settings.get()` before `settings = {}`), so a class body's
    names are never its own local nor such a container, but may be either the module's or the class's own (the
    third set yielded with them)."""
    # + the locals a held function sees
    todo: list[tuple[ast.AST, set, set, set, set]] = [(node, set(), set(), set(either), set())]
    while todo:
        n, own, containers, either, visible = todo.pop()
        yield n, own, containers, either
        parts = _scope_parts(n)
        if parts is None:
            todo += [(child, own, containers, either, visible) for child in ast.iter_child_nodes(n)]
            continue
        bound, globals_, literal = _scope_bindings(n)
        todo += [(child, own, containers, either, visible) for child in parts[0]]
        if isinstance(n, ast.ClassDef):
            todo += [(child, visible - bound - globals_, set(), bound - globals_, visible) for child in parts[1]]
        else:
            inner = (bound | visible) - globals_
            todo += [(child, inner, literal, set(), inner) for child in parts[1]]


def _import_aliases(node: ast.Import | ast.ImportFrom) -> dict[str, tuple[set, set, str, bool]]:
    """What each name an import binds stands for: {name: (what the import uses, what naming it uses, the module an
    attribute of it belongs to, whether it is certainly a module)}."""
    found = {}
    for alias in node.names:
        parts = [p for p in alias.name.split(".") if p]
        if isinstance(node, ast.ImportFrom):  # a name of a module, or a submodule of a package
            source = node.module.split(".")[-1] if node.module else ANY
            refs = {(source, alias.name), (alias.name, "")}
            found[alias.asname or alias.name] = (refs, refs, alias.name, False)
        elif parts:
            named = parts[-1] if alias.asname else parts[0]
            found[alias.asname or parts[0]] = ({(parts[-1], "")}, {(named, "")}, named, True)
    return found


SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _scope_imports(node: ast.AST) -> tuple[list, list]:
    """The imports of a piece of code: (those binding a name in its own scope, those in a function, lambda or class
    it holds, which bind that name only there)."""
    own: list = []
    inner: list = []
    todo = [(child, False) for child in ast.iter_child_nodes(node)]
    while todo:
        n, nested = todo.pop()
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            (inner if nested else own).append(n)
        todo += [(child, nested or isinstance(n, SCOPES)) for child in ast.iter_child_nodes(n)]
    return own, inner


def _either(first: tuple, second: tuple) -> tuple[set, set, str, bool]:
    """What a name stands for when it may be either of two bindings (_import_aliases): what both use and name, an
    attribute of it any module's unless both are the same module's, a module only when both certainly are."""
    return (first[0] | second[0], first[1] | second[1], first[2] if first[2] == second[2] else ANY,
            first[3] and second[3])


def _rebound(nodes: list[ast.AST]) -> set[str]:
    """The names module-level code (`nodes`) binds other than by an import (_scope_bindings): assigned, deleted, a
    loop, `with`, exception or match target, defined, a `:=` target where the module runs it (a definition's
    decorator, default, annotation or base, or a comprehension: `def f(v=(settings := make()))`), or declared global
    anywhere (a function may rebind it); never a function's, lambda's or class's own local. An import alias of one
    of those may stand for something else by the time code uses it."""
    module = ast.Module(body=list(nodes), type_ignores=[])
    bound, globals_, _ = _scope_bindings(module)
    return bound | globals_ | {name for n in ast.walk(module) if isinstance(n, ast.Global) for name in n.names}


def _refs(node: ast.AST, module: str, aliases: dict, local: bool,
          either: set[str] = frozenset()) -> set[tuple[str, str]]:
    """What a piece of `module`'s code uses, qualified: a name not local where it is used (_scoped: a function's
    parameters and assignments are its own, a nested one's only its own) is the module's, or what an import binding
    it stands for (`aliases`, and
    a function's own imports; module-level ones are `aliases` already, as _uses tells them); an attribute of an
    imported module is that module's, any other attribute (a literal getattr
    name too) any class's method (METHOD), but not a built-in one's (BUILTIN_METHODS) on what is certainly a built-in
    object (_builtin_value: `{}.get`, `"".join`, a local only ever assigned a literal); an import
    uses what it imports; a string that is a dotted target ("harmony.te.build") the module and name it ends with,
    and a module a string names as a file or dotted path what running it as a program uses (MAIN_BLOCK). A plain
    word is data (a dict key "status") and a docstring prose, never a reference. Which binding a name holds is only
    trusted when one import of the code's own scope binds it: imported twice there or into a global, or imported only
    in a function, lambda or class it holds (which binds it there alone), the name may stand for either (_either).
    Code a module-level class body holds is passed with what that body binds (`either`), as _scoped tells it."""
    declared: set[str] = set()
    if local:
        declared = {name for n in ast.walk(node) if isinstance(n, (ast.Global, ast.Nonlocal)) for name in n.names}
    scope = dict(aliases)
    here: set[str] = set()
    own_imports, inner_imports = _scope_imports(node)
    for imports, inner in ((own_imports, False), (inner_imports, True)):
        for name, alias in (item for n in imports for item in _import_aliases(n).items()):
            # Outside this code the name is the module's own, or what a module-level import binds (`aliases`).
            other = scope.get(name, (set(), {(module, name)}, alias[2], False))
            if local and not inner and name not in here and name not in declared:
                scope[name] = alias  # the function's own import: the name is that import throughout the function
            else:
                scope[name] = _either(other, alias)
            here.add(name)
    prose = {id(n.body[0].value) for n in ast.walk(node)  # docstrings: what they mention is not what runs
             if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body
             and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    found: set[tuple[str, str]] = set()

    def attribute(receiver: ast.AST, name: str, own: set[str], containers: set[str], either: set[str]) -> None:
        root = receiver
        while isinstance(root, ast.Attribute):
            root = root.value
        imported = scope.get(root.id) if isinstance(root, ast.Name) and root.id not in own else None
        if imported:  # an attribute of an imported module (te.build_prompt), or of whatever it holds: any module's
            found.add((imported[2], name) if receiver is root else (ANY, name))
        # A class body's name may also be what the class binds it to: not certainly the imported module then.
        if not (imported and imported[3] and receiver is root and root.id not in either) and (
                name not in BUILTIN_METHODS or not _builtin_value(receiver, containers)):
            found.add((METHOD, name))
    for n, own, containers, either in _scoped(node, either):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            if n.id in scope and n.id not in own:
                found |= scope[n.id][1]
            elif n.id not in own:
                found.add((module, n.id))
        elif isinstance(n, ast.Attribute):
            attribute(n.value, n.attr, own, containers, either)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ATTRIBUTE_CALLS \
                and len(n.args) > 1 and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str):
            attribute(n.args[0], n.args[1].value, own, containers, either)  # getattr(te, "build_prompt")
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            found |= {ref for refs, *_ in _import_aliases(n).values() for ref in refs}
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in prose:
            if DOTTED_RE.fullmatch(n.value):  # a target ("harmony.task_execution.build_prompt"): that module's
                parts = n.value.split(".")
                found.add((parts[-2], parts[-1]))
            for token in NAME_TOKEN_RE.findall(n.value):
                # A module named as a file or a dotted path may be run as a program (`-m harmony.cli`, "server.py").
                stem = posixpath.basename(token.replace("\\", "/"))[:-3] if token.endswith(".py") \
                    else token.rsplit(".", 1)[-1] if DOTTED_RE.fullmatch(token) else ""
                if stem.isidentifier():
                    found |= {(stem, ""), (stem, MAIN_BLOCK + stem)}
    return found


def _changed_in_place(node: ast.AST) -> tuple[set[str], set[str]]:
    """What a piece of code changes: (the names it binds: assigned, deleted, defined or imported; the names whose
    object it changes in place: declared global, or the object an attribute or item store or a mutating method call,
    MUTATING_METHODS, changes)."""
    bound: set[str] = set()
    changed: set[str] = set()
    for n in ast.walk(node):
        target = None
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            bound.add(n.id)
        elif isinstance(n, ast.Global):
            changed.update(n.names)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(n.name)
        elif isinstance(n, ast.alias):
            bound.add(n.asname or n.name.split(".")[0])
        elif isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load):
            target = n.value
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in MUTATING_METHODS:
            target = n.func.value
        while isinstance(target, (ast.Attribute, ast.Subscript)):
            target = target.value
        if isinstance(target, ast.Name):
            changed.add(target.id)
    return bound, changed


IMPLICIT_METHODS = {"setUp", "tearDown", "setUpClass", "tearDownClass", "asyncSetUp", "asyncTearDown"}
MAIN_BLOCK = "__main__ "  # + a module's name: what running it as a program uses (_uses); no other name has a space


def _implicit(name: str) -> bool:
    """Whether a method runs without being named: a dunder method, or a test fixture's set-up or tear-down."""
    return (name.startswith("__") and name.endswith("__")) or name in IMPLICIT_METHODS


def _uses(source: str, module: str) -> tuple[list[tuple[set, set]], set[str]] | None:
    """What a module's top-level code uses, so a change reaches what depends on it (reaching): ([(the qualified names
    it binds, those it uses: _refs)], the modules it imports anywhere, by every dotted part) per definition as
    _definitions groups them, each method also on its own (as METHOD). A class uses what its bases, decorators, attributes and the methods that run without being named
    (_implicit) use; any other method is reached by its own name, its header (run in the class body) read with what
    that body binds. A function or method also binds the names the
    module assigns that it changes in place (a registry it appends to, a global it sets), and a module-level
    definition what its decorators, defaults or bases bind in the module (`:=`). An import binds its alias
    from what it imports. Any other statement (run on import) binds what it assigns and the objects it changes in
    place, but never an imported one (a store into another module's state is not followed). The
    `if __name__ == "__main__"` block binds MAIN_BLOCK + `module`, which code naming the module in a string
    (`-m harmony.cli`, "server.py") uses (_refs). None when the source cannot be parsed."""
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    method = (ast.FunctionDef, ast.AsyncFunctionDef)
    aliases: dict = {}
    for node in body:  # the module scope's imports (a function an `if` holds binds its own only there: _refs)
        if not isinstance(node, (method, ast.ClassDef)):
            for n in ([node] if isinstance(node, (ast.Import, ast.ImportFrom)) else _scope_imports(node)[0]):
                for name, alias in _import_aliases(n).items():  # imported twice (try/except): either
                    aliases[name] = _either(aliases[name], alias) if name in aliases else alias
    # An alias the module also binds otherwise (`import types as settings` then `settings = Settings()`) may not be
    # the import when code uses it: it is also the module's own name, and certainly a module no longer.
    rebound = _rebound(body)
    for name in rebound & set(aliases):
        refs, naming, owner, _ = aliases[name]
        aliases[name] = (refs, naming | {(module, name)}, owner, False)
    pairs: list[tuple[set, set]] = []
    functions: list[tuple[ast.AST, tuple[str, str], set[str]]] = []
    assigned: set[str] = set()
    for node in body:
        if isinstance(node, ast.ClassDef):
            header = {(module, n) for n in _rebound(_scope_parts(node)[0])}  # `class C(base := make())`
            # Its body's names may be the class's own or the module's (_scoped): `settings = make()` there leaves
            # `settings.get()` there any class's method, not the imported module's attribute.
            bound, globals_, _ = _scope_bindings(node)
            pairs.append(({(module, node.name)} | header, set().union(*(
                _refs(child, module, aliases, isinstance(child, method),
                      bound - globals_ if child in node.body else set()) for child in ast.iter_child_nodes(node)
                if not (isinstance(child, method) and not _implicit(child.name))))))
            # A method's header (decorators, defaults) runs in the class body too: what that body binds holds there.
            functions += [(m, (METHOD, m.name), bound - globals_) for m in node.body if isinstance(m, method)]
        elif isinstance(node, method):
            functions.append((node, (module, node.name), set()))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            pairs += [({(module, name)}, refs) for name, (refs, *_) in _import_aliases(node).items()]
        elif isinstance(node, ast.If) and isinstance(node.test, ast.Compare) \
                and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__":
            pairs.append(({(module, MAIN_BLOCK + module)}, _refs(node, module, aliases, False)))
        else:
            bound, changed = _changed_in_place(node)
            assigned |= bound
            pairs.append(({(module, n) for n in bound | (changed - (set(aliases) - rebound))},
                          _refs(node, module, aliases, False)))
    for item, name, either in functions:
        changed = _changed_in_place(item)[1] & (assigned - (set(aliases) - rebound))
        # A module-level function's header runs in the module: what it binds there (`v=(settings := make())`) too.
        header = _rebound(_scope_parts(item)[0]) if name[0] == module else set()
        pairs.append(({name} | {(module, n) for n in changed | header}, _refs(item, module, aliases, True, either)))
    imports = {part for node in body for n in ast.walk(node) if isinstance(n, (ast.Import, ast.ImportFrom))
               for part in ((n.module or "").split(".") if isinstance(n, ast.ImportFrom) else [])
               + [p for alias in n.names for p in alias.name.split(".")] if part}
    return pairs, imports


def read_uses(project_root: Path, files: set[str] | list[str], uses: dict) -> dict:
    """Each Python file of `files` (project-relative) as _uses reads it now, into `uses` (rel: what it uses and
    imports, None when it cannot be read or parsed), reading each file once; returns `uses`."""
    root = Path(project_root)
    for rel in files:
        if rel.endswith(".py") and rel not in uses:
            try:
                uses[rel] = _uses((root / rel).read_text(encoding="utf-8", errors="replace"), _stem(rel))
            except (OSError, ValueError):
                uses[rel] = None
    return uses


def _stem(rel: str) -> str:
    """The module name of a project-relative Python file (a package's for its __init__.py)."""
    name = posixpath.basename(rel)
    return posixpath.basename(posixpath.dirname(rel)) if name == "__init__.py" else posixpath.splitext(name)[0]


def reaching(uses: dict, files: set[str] | list[str], module: str, touched: set[str],
             tests: set[str] | list[str]) -> set[str] | None:
    """What the test code `tests` uses that a change of `module`'s definitions `touched` reaches through the Python
    modules of `files` and `tests` (by rel, read into `uses` by read_uses): those definitions (as the module's, and
    as methods) and, transitively, every definition using one of them (a caller, a reader of a changed constant, a
    subclass, an alias, a statement run on import, a program's main block as test code runs it), by qualified name
    (_refs), so an unrelated local variable or word of the same name does not count. A program the product itself
    starts as another process (a worker it spawns) is a boundary not crossed: the suites that run or name that
    program are those it reaches. A method, or an attribute of what an imported
    module holds, is reached only from a module that imports the module defining it, directly or through others (an
    object of a module a module cannot load is not one it is handed: a test's fixture method is not reached from the
    product code). A new module (its own name only: changed_definitions) reaches what imports it. Names as the test
    code uses them, a module by its own name; None when one of those modules was not or cannot be read: what
    reaches the change is then unknown."""
    users: dict[str, list[tuple[str, str, set]]] = {}
    imports: dict[str, set[str]] = {}
    for rel in set(files) | set(tests):
        if not rel.endswith(".py"):
            continue
        read = uses.get(rel)
        if read is None:
            return None
        pairs, imported = read
        imports.setdefault(_stem(rel), set()).update(imported)
        for binds, used in pairs:
            for qualifier, name in used:
                users.setdefault(name, []).append((qualifier, _stem(rel), binds))
    loads: dict[str, set[str]] = {}

    def loaded(stem: str) -> set[str]:
        if stem not in loads:
            seen, queue = {stem}, [stem]
            while queue:
                for other in imports.get(queue.pop(), ()):
                    if other in imports and other not in seen:
                        seen.add(other)
                        queue.append(other)
            loads[stem] = seen
        return loads[stem]

    def reaches(used: str, qualifier: str, defined: str, where: str) -> bool:
        return used == qualifier != METHOD or (used == ANY or used == qualifier == METHOD) and defined in loaded(where)
    found = {((q, name), module) for name in touched for q in (module, METHOD)} | (
        {((module, ""), module)} if module in touched else set())
    queue = list(found)
    testing = {_stem(rel) for rel in tests}
    while queue:
        (qualifier, name), defined = queue.pop()
        for used, where, binds in users.get(name, ()):
            if name.startswith(MAIN_BLOCK) and where not in testing:
                continue  # a process the product starts (a worker): not what this code itself runs
            if reaches(used, qualifier, defined, where):
                for bound in binds:
                    if (bound, where) not in found:
                        found.add((bound, where))
                        queue.append((bound, where))
    by_name: dict[str, list[tuple[str, str]]] = {}
    for (qualifier, name), defined in found:
        by_name.setdefault(name, []).append((qualifier, defined))
    return {name or used for rel in tests if rel.endswith(".py") for _, refs in uses[rel][0]
            for used, name in refs for qualifier, defined in by_name.get(name, ())
            if reaches(used, qualifier, defined, _stem(rel))}


def suite_test_code(project_root: Path, directory: str, pattern: str, *, index: dict | None = None,
                    memo: dict | None = None) -> set[str] | None:
    """The suite's own test code: its test modules and, transitively, every module of its directory they import (its
    fixtures and helpers), never a file a string merely names. None when one of them cannot be read."""
    root = Path(project_root).resolve()
    start = root / directory
    ancestors = [start] + [p for p in start.parents if p == root or root in p.parents]
    index = index if index is not None else _project_index(root)
    known = {rel for paths in index.values() for rel in paths}
    memo = memo if memo is not None else {}
    inside = directory.strip("/") + "/" if directory.strip("/") not in ("", ".") else ""
    queue = [path.relative_to(root).as_posix() for path in start.rglob(pattern) if path.is_file()]
    code: set[str] = set()
    while queue:
        rel = queue.pop()
        if rel in code or not rel.startswith(inside) or not rel.endswith(".py"):
            continue
        code.add(rel)
        if rel not in memo:
            try:
                memo[rel] = _python_refs((root / rel).read_text(encoding="utf-8", errors="replace"), rel)
            except (OSError, SyntaxError, ValueError, RecursionError, AnalysisBudget):
                memo[rel] = None
        if memo[rel] is None:
            return None
        path = root / rel
        for module, level in memo[rel]["imports"]:
            queue += _module_files(root, [path.parents[level - 1]] if level else [path.parent, *ancestors], module,
                                   known)
    return code


def own_refs(memo: dict, files: list[str]) -> dict:
    """What a suite's own test modules (`files`, read by suite_test_code into `memo`) name and read: {"names": every
    name-like word of their strings, "patterns", "paths"}."""
    refs = [memo.get(rel) or {} for rel in files]
    return {"names": {token for r in refs for text in r.get("strings", ()) for token in NAME_TOKEN_RE.findall(text)},
            "patterns": {p for r in refs for p in r.get("patterns", ())},
            "paths": {p for r in refs for p in r.get("paths", ())}}


def _specific(surface: dict, path: str) -> bool:
    """Whether a file name or project-path pattern of `surface`, other than one any file fits, matches `path`."""
    name = posixpath.basename(path)
    return (any(fnmatch.fnmatchcase(name, p) for p in surface["patterns"] if not GENERIC_PATTERN_RE.fullmatch(p))
            or any(fnmatch.fnmatchcase(path, p) for p in surface.get("paths") or ()
                   if not GENERIC_PATTERN_RE.fullmatch(p)))


DOC_SUFFIXES = (".md", ".rst")  # documentation: read by no code a suite runs, only, at most, by a test itself


def relevance(surface: dict, hits: list[str], test_code: set[str], mentions: set[str],
              changes: dict[str, set[str] | None], own: dict | None = None,
              directory: str = "", *, uses: dict) -> tuple[dict[str, str], dict[str, str]]:
    """Which of a suite's hits (affecting) are concrete reasons to run it and which are only broad reach, each with
    why: ({path: why}, {path: why}).

    Concrete: test code the suite runs (`test_code`); a Python module it loads whose change is the whole module's
    or touches a definition its test code names (`mentions`, of `changes`: changed_definitions per module, absent
    meaning the whole module), or that its test code uses through anything using one (reaching, through every
    module it loads, the changed one and its test code, as `uses` holds them: read_uses; a module missing there, or
    test code importing every name of a module, leaves what is used unknown, and so concrete); documentation its own test modules name or read (`own`:
    own_refs); another test module of its `directory` they read by a specific path; any other file it names, or reads
    by a specific path or pattern.
    Broad: a module whose changed definitions its test code never names, nor anything using them, reached only
    through the shared code that loads it; documentation that shared code merely mentions (a message naming docs/workflow.md); another suite's test
    module this suite neither imports nor reads by a specific path, only names as data (a profile's `-p test_x.py`),
    builds a name like or lists with its folder; a file reached only by a directory listing that cannot be told or a
    pattern any file fits ("*", "*.json")."""
    concrete, broad = {}, {}
    own = own if own is not None else {"names": set(), "patterns": set(), "paths": set()}
    inside = directory.strip("/") + "/" if directory.strip("/") not in ("", ".") else ""
    scope = set(surface["files"]) | {path for path in hits if path.endswith(".py")}
    for path in hits:
        name = posixpath.basename(path)
        stem, suffix = posixpath.splitext(name)
        module = posixpath.basename(posixpath.dirname(path)) if name == "__init__.py" else stem
        if path in test_code:
            concrete[path] = "test code it runs"
        elif inside and path.startswith(inside) and suffix == ".py":
            # Another suite's file, named as data (a profile's `-p test_x.py`): only reading it there is a dependency,
            # never a file name it builds ("test_{name}.py", a scratch suite of its own) or a listing of the folder.
            if _specific({"patterns": (), "paths": {p for p in own["paths"] if not p.endswith("/*")}}, path):
                concrete[path] = "a test module it does not import, which its tests read"
            else:
                broad[path] = "a test module it neither imports nor reads"
        elif suffix.lower() in DOC_SUFFIXES:
            if name in own["names"] or _specific(own, path):
                concrete[path] = "documentation its tests name or read"
            else:
                broad[path] = "documentation its tests neither name nor read"
        elif suffix == ".py" and (path in surface["files"] or module in surface["modules"]):
            touched = changes.get(path)
            reached = reaching(uses, scope, module, touched, test_code) if touched and not touched & mentions else None
            reached = reached and {n[len(MAIN_BLOCK):] + " as a program" if n.startswith(MAIN_BLOCK) else n
                                   for n in reached}
            if touched is None:
                concrete[path] = "a module it loads, changed beyond its named definitions"
            elif touched & mentions:
                concrete[path] = "its tests name " + ", ".join(sorted(touched & mentions)[:5])
            elif touched and STAR_IMPORT in mentions:
                concrete[path] = "its tests import every name of a module, so what they name cannot be told"
            elif touched and reached is None:
                concrete[path] = ("a module it loads, changed (" + ", ".join(sorted(touched)[:5]) + "), and what uses "
                                  "that in the code it loads cannot be told")
            elif touched and reached:
                concrete[path] = ("its tests use " + ", ".join(sorted(reached)[:5]) + ", which use what changed "
                                  "there (" + ", ".join(sorted(touched)[:5]) + ")")
            else:
                broad[path] = ("only through shared code; its tests name none of the definitions changed there ("
                               + (", ".join(sorted(touched)[:5]) + (", ..." if len(touched) > 5 else "")
                                  + ") or anything using them" if touched else "none: no definition changed)"))
        elif path in surface["files"] or name in surface["names"] or _specific(surface, path):
            concrete[path] = "a file it names or reads"
        else:
            broad[path] = "only by a directory listing or a file pattern any file fits"
    return concrete, broad


def _definitions_dir(board, task_id: int) -> Path:
    return board.workflow / "executions" / str(task_id) / "definitions"


def _base_source(root: Path, base: str, rel: str) -> object:
    """A file's content at the branch base: its text, ABSENT when the base has no such file, None when unknown."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args], capture_output=True, timeout=60)
    try:
        listed = git("ls-tree", "-z", base, "--", rel)
        if listed.returncode != 0:
            return None
        entry = listed.stdout.split(b"\0", 1)[0]
        if not entry:
            return ABSENT
        meta = entry.split(b"\t", 1)[0].split()
        if len(meta) != 3 or meta[1] != b"blob":
            return None
        shown = git("cat-file", "blob", meta[2].decode())
        return shown.stdout.decode("utf-8", errors="replace") if shown.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def definition_changes(board, task_id: int, manifest: dict | None, paths: list[str],
                       earlier: dict | None = None) -> dict[str, set[str] | None]:
    """For each Python module of `paths`, the definitions its change touches (changed_definitions) from `earlier`
    (a change manifest; None: the branch base) to `manifest`, the checkout now. The version now is read from the
    checkout and recorded by its content hash, so a later collection reads back the version an earlier manifest
    held; the base's version comes from Git. A version neither holds is unknown: the change is the whole module's."""
    root, out = Path(board.project_root), {}
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        return out
    store_dir = _definitions_dir(board, task_id)

    def recorded(entry: object) -> object:
        if entry is None:
            return ABSENT
        digest = str(entry).rsplit(" ", 1)[-1]
        try:
            return json.loads((store_dir / f"{digest}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def version(state: dict | None, rel: str) -> object:
        files = state.get("files") if isinstance(state, dict) else None
        if isinstance(files, dict) and rel in files:
            return recorded(files[rel])
        if state is not None and not isinstance(files, dict):
            return None
        base = (state or manifest).get("base")
        source = _base_source(root, base, rel) if isinstance(base, str) and base else None
        return source if source is None or source is ABSENT else _definitions(source)

    for rel in paths:
        if not rel.endswith(".py"):
            continue
        entry = manifest["files"].get(rel, AT_BASE)
        if entry == AT_BASE:
            now = version(None, rel)
        elif entry is None:
            now = ABSENT
        else:
            digest, now = str(entry).rsplit(" ", 1)[-1], None
            try:
                data = (root / rel).read_bytes()
            except OSError:
                data = None
            # Only the content the manifest names is recorded under its hash: a file changed since is unknown here
            # (and that collection's evidence is rejected anyway, as the checkout changed while it ran).
            if data is not None and hashlib.sha256(data).hexdigest() == digest:
                now = _definitions(data.decode("utf-8", errors="replace"))
            if isinstance(now, dict):
                with contextlib.suppress(OSError):
                    store_dir.mkdir(parents=True, exist_ok=True)
                    (store_dir / f"{digest}.json").write_text(json.dumps(now), encoding="utf-8")
        before = version(earlier, rel)
        module = posixpath.basename(posixpath.dirname(rel)) if rel.endswith("/__init__.py") else \
            posixpath.splitext(posixpath.basename(rel))[0]
        out[rel] = None if now is ABSENT else changed_definitions(before, now, module)
    return out


def _branch_base(board, task_id: int) -> str | None:
    from harmony import task_branches  # noqa: PLC0415 - the branch record only when evidence is collected
    try:  # an unreadable record only means the change since an earlier pass is unknown: nothing is reused for it
        base = te.store._dict(task_branches.record(board, task_id)).get("base_sha")
    except (te.ExecutionError, OSError, ValueError):
        return None
    return base if isinstance(base, str) and base else None


BASE = _branch_base  # a product seam, like CHANGED


def change_manifest(board, task_id: int) -> dict | None:
    """The checkout as its branch base plus the task's change: {"base", "files": {path: mode and content hash, or
    None when deleted}}; every path it does not list is as the base has it. None without a base or a known change."""
    base = BASE(board, task_id)
    changed = CHANGED(board, task_id) if base else None
    if changed is None:
        return None
    root, files = Path(board.project_root), {}
    for rel in changed:
        path = root / rel
        try:
            if path.is_symlink():
                files[rel] = "120000 " + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            elif path.is_file():
                files[rel] = ("100755 " if os.stat(path).st_mode & 0o111 else "100644 ") \
                    + hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                files[rel] = None
        except OSError:
            return None
    return {"base": base, "files": files}


MANIFEST = change_manifest


def change_between(earlier: object, now: object) -> list[str] | None:
    """Every path whose content differs between two manifests of the same branch base; None when they cannot be
    compared (no manifest, or another base)."""
    if not (isinstance(earlier, dict) and isinstance(now, dict) and earlier.get("base") == now.get("base")
            and isinstance(earlier.get("files"), dict) and isinstance(now.get("files"), dict)):
        return None
    before, after = earlier["files"], now["files"]
    return sorted(p for p in set(before) | set(after) if before.get(p, AT_BASE) != after.get(p, AT_BASE))


def _rerun_reason(prior: object, check: dict, fingerprint: str | None, runtime: str | None = None) -> str:
    """Why an earlier result of this check is not reused (collect)."""
    if not isinstance(prior, dict):
        return "no earlier result"
    if prior.get("check_sha") != check["sha"]:
        return "the check changed since its earlier result"
    if prior.get("state") != "passed":
        return f"its earlier result was {prior.get('state')}"
    if fingerprint is None:
        return "the checkout's content cannot be established"
    if prior.get("fingerprint") == fingerprint and runtime is None:
        return "the runtime (its interpreter or browser) cannot be identified"
    if prior.get("fingerprint") == fingerprint and prior.get("runtime") != runtime:
        return "the runtime or configuration changed since it passed"
    return "the checkout changed since it passed"


def _obligation(check: dict) -> str | None:
    """Why a check runs whatever the change: it carries proof a criterion requires (bound or identified browser
    tests, a width or other required evidence), which only its own passing run gives."""
    if check.get("criterion_tests"):
        return "it holds the tests bound to " + ", ".join(sorted(check["criterion_tests"]))
    if check.get("browser_tests"):
        return "it holds the browser tests a browser criterion needs"
    if check.get("requires"):
        return "it is required for " + ", ".join(check["requires"]) + " evidence"
    return None


def planned_checks(plan: dict | None) -> list[dict]:
    """The plan's checks this change needs evidence of: every one, less those its last collection did not select
    because the change cannot affect them (`unselected`, recorded with why)."""
    plan = plan if isinstance(plan, dict) else {}
    unselected = plan.get("unselected") if isinstance(plan.get("unselected"), dict) else {}
    return [check for check in plan.get("checks") or [] if check["id"] not in unselected]


EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def _result_text(content: object) -> str:
    if isinstance(content, list):
        return "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return content if isinstance(content, str) else ""


def _stream_actions(stream: Path) -> list[dict] | None:
    """A phase's tool use in order, from its captured stream: {"kind": "command", "text", "output", "failed"} for
    each shell command (its output and whether the tool reported it failed, once its result is in the stream) and
    {"kind": "edit", "text": path} for each file change, Claude and Codex alike; None when the stream cannot be
    read."""
    try:
        lines = Path(stream).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    actions, pending = [], {}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        content = (event.get("message") or {}).get("content") if event.get("type") in ("assistant", "user") else None
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_result" and part.get("tool_use_id") in pending:
                pending.pop(part["tool_use_id"]).update(output=_result_text(part.get("content")),
                                                        failed=bool(part.get("is_error")))
                continue
            if part.get("type") != "tool_use":
                continue
            given = part.get("input") if isinstance(part.get("input"), dict) else {}
            if part.get("name") == "Bash" and isinstance(given.get("command"), str):
                actions.append({"kind": "command", "text": given["command"], "output": None, "failed": None})
                pending[part.get("id")] = actions[-1]
            elif part.get("name") in EDIT_TOOLS:
                actions.append({"kind": "edit", "text": str(given.get("file_path") or given.get("notebook_path") or "")})
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "command_execution" and isinstance(item.get("command"), str):
                actions.append({"kind": "command", "text": item["command"],
                                "output": item.get("aggregated_output") if isinstance(item.get("aggregated_output"),
                                                                                      str) else None,
                                "failed": item.get("exit_code") != 0})
            elif item.get("type") == "file_change":
                actions.append({"kind": "edit", "text": ", ".join(str(c.get("path")) for c in item.get("changes") or []
                                                                  if isinstance(c, dict))})
    return actions


SHELL_WORD_OR_SEPARATOR = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\[\s\S]|(?<!\S)\#[^\n]*|&&|\|\||[;\n|]""")
SHELL_SEPARATORS = {"&&", "||", ";", "\n", "|"}
PYTEST_SUMMARY = re.compile(r"^=+ .*\b\d+ (?:passed|failed|skipped|error)s?\b.* in \d[^\n]*=+\s*$", re.MULTILINE)
TEE_REPLY_RE = re.compile(r"^Harmony (?:reused |did not select |runs the remaining |lost the validation )", re.MULTILINE)


def _test_invocations(command: str, depth: int = 0) -> list[list[str]]:
    """Recognize direct unittest/pytest calls in tool commands. Other shell constructs stay unclassified."""
    parts, start = [], 0
    for match in SHELL_WORD_OR_SEPARATOR.finditer(command):
        if match.group() in SHELL_SEPARATORS:
            parts.append(command[start:match.start()])
            start = match.end()
    parts.append(command[start:])
    found = []
    for part in parts:
        try:
            words = shlex.split(part, comments=True)
        except ValueError:
            continue
        while words and (re.match(r"^[a-zA-Z_]\w*=", words[0]) or words[0] in ("env", "command", "time", "exec")):
            words.pop(0)
        if not words:
            continue
        executable = Path(words[0]).name
        if depth < 3 and executable in ("bash", "sh", "zsh") and len(words) >= 3 \
                and re.fullmatch(r"-[lc]+", words[1]) and "c" in words[1]:
            found.extend(_test_invocations(words[2], depth + 1))
        elif re.fullmatch(r"pytest(?:-\d+(?:\.\d+)*)?", executable):
            found.append(words[1:])
        elif re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable) and "-m" in words:
            module = words.index("-m") + 1
            options = words[1:module - 1]
            if (module < len(words) and words[module] in ("unittest", "pytest")
                    and all(option.startswith("-") and option not in ("-c", "--", "-") for option in options)):
                found.append(words[module + 1:])
    return found


def _invoked_checks(action: dict, checks: list[dict]) -> tuple[list[list[str]], list[list[str]]]:
    """(confirmed, unconfirmed): the planned checks of each identifiable runner invocation in the command. Confirmed
    by a runner summary in the command's own output, never a string printed by a different tool; unconfirmed when
    the runner was started, or may have been, but its summary is not there (it failed before printing one, the
    result is not in the stream yet, or one summary among several suites cannot be told apart). Neither is evidence;
    an unconfirmed invocation is accounted for, never silently dropped."""
    calls = []
    for args in _test_invocations(action["text"]):
        matching = []
        for check in checks:
            directory, _, pattern = check["id"].rpartition("/")
            if any(Path(arg).name == pattern or arg.split(".")[0] == Path(pattern).stem for arg in args):
                matching.append(check["id"])
            elif directory in args and "-p" not in args and "--pattern" not in args \
                    and not any(Path(arg).name.startswith("test_") for arg in args):
                matching.append(check["id"])
        calls.append(matching)
    if not calls:
        return [], []
    output = action.get("output")
    if output is None:
        return [], calls  # the command's result is not in the stream: started, outcome unknown
    summaries = len(TESTS_RAN_RE.findall(output)) + len(PYTEST_SUMMARY.findall(output))
    # A reply the coordinator gave the command tee (command_tee.main) instead of a run: accounted for, nothing ran.
    handled = len(TEE_REPLY_RE.findall(output))
    if summaries >= len(calls):
        return calls, []
    identical = all(call == calls[0] for call in calls)
    if summaries + handled >= len(calls):
        return (calls[:summaries], []) if identical else ([], [])
    if identical:
        return calls[:summaries], calls[summaries + handled:]  # the observed ones are exact, the rest unknown
    return [], calls  # incomplete output cannot tell which of several suites ran: each is accounted as uncertain


def phase_runs(streams: list[Path], plan: dict | None) -> dict:
    """Which planned checks a model phase ran itself, from its streams: {"runs": {check id: count of invocations
    with an observed runner summary}, "unconfirmed": {check id: count of invocations started without one},
    "after_last_edit": [check ids it ran after its last file change, which Harmony's own run repeats],
    "unreadable": count}. These runs are not evidence; the ledger records them so duplicates and accounting
    uncertainty are visible."""
    checks = (plan or {}).get("checks") or []
    runs, unconfirmed, after, unreadable = {}, {}, set(), 0
    for stream in streams:
        actions = _stream_actions(stream)
        if actions is None:
            unreadable += 1
            continue
        last_edit = max((i for i, a in enumerate(actions) if a["kind"] == "edit"), default=-1)
        for i, action in enumerate(actions):
            if action["kind"] != "command":
                continue
            confirmed, uncertain = _invoked_checks(action, checks)
            for invoked in confirmed:
                for check_id in invoked:
                    runs[check_id] = runs.get(check_id, 0) + 1
                    if i > last_edit:
                        after.add(check_id)
            for invoked in uncertain:
                for check_id in invoked:
                    unconfirmed[check_id] = unconfirmed.get(check_id, 0) + 1
    return {"runs": runs, "unconfirmed": unconfirmed, "after_last_edit": sorted(after), "unreadable": unreadable}


@contextlib.contextmanager
def phase_validation(board, task_id: int, workflow_id: str, run_id: str, plan: dict, settings: dict, known: dict,
                     *, lock_fd: int | None):
    """Let the command tee request one approved check from this worker during a writing phase.

    The worker runs the ordinary collector with its own environment and records the result itself.
    The phase can name a command, never provide a result, fingerprint, runtime or environment.
    """
    from harmony import command_tee

    commands = {check["command"]: check for check in plan["checks"]}
    records, executed = {}, []
    root = Path(board.project_root).resolve()
    selected = None

    def handle(request: dict) -> dict:
        nonlocal selected
        command = request.get("command")
        command = command_tee.validation_command(command, commands) if isinstance(command, str) else None
        check = commands.get(command)
        if check is None:
            return {"handled": False}
        if request.get("cwd") != str(root):
            return reply("Run the approved check from the task checkout.", 1)
        if selected is not None and selected != command:
            return reply("Harmony runs the remaining relevant checks before review.", 1)
        selected = command
        evidence = collect(board, task_id, workflow_id, {**plan, "checks": [check]}, settings,
                           {**known, **records}, lock_fd=lock_fd, now=te._now())
        if evidence.get("beyond_scope"):
            return reply("The checkout is outside the approved validation scope.", 1)
        record = evidence["results"].get(check["id"])
        if record is None:
            return reply("Harmony did not select this check for the current change.", 0)
        status = 0 if record["state"] == "passed" else record.get("exit_code") or 1
        if check["id"] not in evidence["metrics"]["executed"]:
            return reply(f"Harmony reused {record['summary']}. Log: {record['log']}", status)
        executed.append(check["id"])
        records[check["id"]] = {**record, "coordinator_phase": run_id}
        # The writer gets the result and the failing tests' detail, never the passing lines; the log keeps it all.
        with contextlib.suppress(OSError):
            text = (root / record["log"]).read_bytes().decode(errors="replace")
            # A run with no runner result is bounded too: its error and last lines show where it stopped.
            bounded = command_tee.bounded_test_output(text, record["log"], force=True)
            return reply(f"Harmony ran this check: {record['state']} "
                         f"({record.get('summary') or str(record['why'])[:300]}).\n"
                         + bounded, status)
        return reply(record["summary"], status)

    def reply(output: str, status: int) -> dict:
        return {"handled": True, "output": output.rstrip() + "\n", "exit_code": status}

    class Request(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(2)
            try:
                request = json.loads(self.rfile.readline(8192))
                result = handle(request) if isinstance(request, dict) else {"handled": False}
                self.wfile.write(json.dumps(result).encode() + b"\n")
            except (OSError, ValueError):
                pass

    with contextlib.ExitStack() as stack:
        try:
            directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="nlh-check-", dir="/tmp"))
            address = str(Path(directory) / "check.sock")
            server = stack.enter_context(socketserver.UnixStreamServer(address, Request))
        except OSError:
            yield {}, records, executed
            return
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield {command_tee.VALIDATION_SOCKET_ENV: address}, records, executed
        finally:
            server.shutdown()
            thread.join()


def collect(board, task_id: int, workflow_id: str, plan: dict, settings: dict, known: dict, *, lock_fd: int | None,
            now: str, stop_queue=None, stop_check=None) -> dict:
    """Run every required check without current evidence: {"results", "reused", "unselected", "failed",
    "missing", "metrics"} and, for a UI-narrowed plan whose change touches anything else, "beyond_scope" (those
    paths; nothing runs).

    A check is selected for the actual change: one with no earlier result of it that none of the files this task
    changes since its branch base can affect (suite_surface), or that they reach only broadly (relevance: through
    shared code whose changed definitions its tests never name, nor anything using them, or a listing any file
    fits), is not run and needs
    no evidence (`unselected`, with why), unless it carries a criterion's proof (_obligation). Every collection
    selects again from the whole plan, so a correction that reaches such a check runs it. A pass is reused for an
    unchanged checkout, check and runtime, or, on the same runtime, when what changed since it passed reaches the
    suite not at all or only broadly.
    Phase shell output is counted separately. Only coordinator results establish a pass, including checks
    it ran itself at a writing phase's request.

    `metrics` records what was selected, executed, reused (`phase_reused`: collected during a phase) and not selected,
    why each ran, was reused or was not selected, the invocation counts, the tests executed and the elapsed seconds,
    so validation overhead is measurable from the ledger alone."""
    root = Path(board.project_root)
    selected = [check["id"] for check in plan["checks"]]
    metrics = {"selected": selected, "executed": [], "reused": [], "phase_reused": [], "unselected": [],
               "reasons": {}, "tests_executed": 0, "elapsed_s": 0.0}
    if plan.get("narrowed"):
        changed = CHANGED(board, task_id)
        # A change that cannot be established (no branch base, or Git cannot say) may touch anything: never narrowed.
        beyond = ["(the changed files cannot be determined)"] if changed is None else sorted(
            p for p in changed if not ui_scope_file(p))
        if beyond:
            return {"results": {}, "reused": [], "failed": [], "missing": [], "beyond_scope": beyond,
                    "metrics": metrics}
    started = time.monotonic()
    fingerprint = FINGERPRINT(root)
    runtime = RUNTIME(root, settings)
    manifest = MANIFEST(board, task_id)  # after the fingerprint: a change meanwhile rejects this collection below
    change = sorted(manifest["files"]) if manifest else []  # every path this task changes since its branch base
    results, reused, unselected = {}, [], {}
    index, memo, mentioned, changes, uses = None, {}, {}, {}, {}
    # Each changed module's definitions now, recorded by content, so a later collection can tell what changed since.
    for rel, touched in definition_changes(board, task_id, manifest, [p for p in change if p.endswith(".py")]).items():
        changes[(id(None), rel)] = touched

    def hits_of(check: dict, paths: list[str], earlier: dict | None = None) -> tuple[list[str] | None, str | None,
                                                                                     dict, dict]:
        """(the paths of `paths` that concretely may change this check's result (relevance), None when what it
        depends on is unknown; why it is unknown; why each such path counts; why each path it reaches only broadly
        does not). `earlier`: the manifest `paths` changed from (None: the branch base). Dependency analysis is
        bounded work (suite_surface): past it the check simply runs."""
        if (check.get("ui") and not _obligation(check) and paths
                and all(Path(path).suffix.lower() == ".css" and "static" in Path(path).parts for path in paths)):
            # A UI-labelled check always covers stylesheet changes. Other checks still
            # need dependency analysis because they can read those stylesheets directly.
            return paths, None, {}, {}
        nonlocal index
        if check.get('project_check'):
            return None, 'native project checks may depend on any project file', {}, {}
        index = index if index is not None else _project_index(root.resolve())
        directory, _, pattern = check["id"].rpartition("/")
        unknown = {}
        surface = suite_surface(root, directory, pattern, index=index, memo=memo, unknown=unknown)
        if surface is None:
            return None, unknown.get("why"), {}, {}
        hits = affecting(surface, paths)
        code = suite_test_code(root, directory, pattern, index=index, memo=memo) if hits else None
        names: set[str] | None = set()
        for rel in code or ():
            if rel not in mentioned:
                try:
                    mentioned[rel] = _mentions((root / rel).read_text(encoding="utf-8", errors="replace"))
                except (OSError, SyntaxError, ValueError, RecursionError):
                    mentioned[rel] = None
            names = None if mentioned[rel] is None or names is None else names | mentioned[rel]
        if code is None or names is None:  # its own test code cannot be told: every path it reaches counts
            return hits, None, {}, {}
        key = id(earlier)
        missing = [p for p in hits if (key, p) not in changes]
        for rel, touched in definition_changes(board, task_id, manifest, missing, earlier).items():
            changes[(key, rel)] = touched
        own = own_refs(memo, [p.relative_to(root.resolve()).as_posix()
                              for p in (root.resolve() / directory).rglob(pattern) if p.is_file()])
        read_uses(root, set(surface["files"]) | set(hits) | set(code), uses)
        concrete, broad = relevance(surface, hits, code, names,
                                    {p: changes.get((key, p)) for p in hits if p.endswith(".py")}, own, directory,
                                    uses=uses)
        return [p for p in hits if p in concrete], None, concrete, broad

    def listed(paths: list[str]) -> str:
        return ", ".join(paths[:5]) + (", ..." if len(paths) > 5 else "")

    def named(concrete: dict) -> str:
        """The changed definitions a check's tests name or use through what uses them, for why it runs."""
        whys = [f"{path}: {why}" for path, why in concrete.items()
                if why.startswith(("its tests name ", "its tests use "))]
        return "; " + "; ".join(whys[:3]) if whys else ""

    def set_aside(broad: dict) -> str:
        """The paths a check reaches only broadly, for why it is not selected or its pass stands."""
        return "; ".join(f"{path} {why}" for path, why in list(broad.items())[:3]) + ("; ..." if len(broad) > 3 else "")

    freshness_before = {c["id"]: declared_freshness(c, root, settings) for c in plan["checks"]}
    for check in plan["checks"]:
        observed = freshness_before[check["id"]]
        prior = known.get(check["id"]) if isinstance(known, dict) else None
        if isinstance(prior, dict) and prior.get("from_phase"):
            prior = {**prior, "state": "missing"}  # Historical phase logs do not prove checkout or runtime.
        during_phase = bool(isinstance(prior, dict) and prior.get("coordinator_phase")
                            and prior.get("workflow_id") == workflow_id)
        reusable = isinstance(prior, dict) and (prior.get("state") == "passed"
                                               or during_phase and prior.get("state") == "failed")
        fresh = freshness_matches(prior, observed) and (observed is None or observed["reusable"])
        if (reusable and fresh and fingerprint is not None
                and runtime is not None and prior.get("fingerprint") == fingerprint
                and prior.get("check_sha") == check["sha"] and prior.get("runtime") == runtime):
            results[check["id"]] = prior
            reused.append(check["id"])
            if during_phase:
                metrics["phase_reused"].append(check["id"])
            metrics["reasons"][check["id"]] = (
                f"reused: unchanged checkout, check and runtime ({prior['state']} {prior.get('at')})")
            continue
        why = (_rerun_reason(prior, check, fingerprint, runtime) if fresh else
               "declared freshness inputs changed, are unavailable, or external state is mutable")
        # Where it last actually ran and passed: a reuse keeps that checkout, so the change is always measured from it.
        passed_on = (prior.get("passed_manifest") or prior.get("manifest")) if isinstance(prior, dict) else None
        delta = change_between(passed_on, manifest) if why == "the checkout changed since it passed" else None
        if delta and (not fresh or runtime is None or prior.get("runtime") != runtime):
            # A pass on another interpreter, browser or configuration, or on one that cannot be named now, says
            # nothing about this runtime, whatever changed since.
            why += (", and the runtime it passed on cannot be compared with this one" if runtime is None
                    else ", on a runtime or configuration other than this one")
            delta = None
        if delta:
            # The same check passed on the same runtime for an earlier checkout of this branch base: only what
            # changed since can change its result.
            hits, unknown, concrete, broad = hits_of(check, delta, passed_on)
            if hits == []:
                results[check["id"]] = {**prior, "fingerprint": fingerprint, "manifest": manifest,
                                        "passed_manifest": passed_on,
                                        "reused": {"at": now, "passed_on": (prior.get("reused") or {}).get(
                                            "passed_on") or prior.get("fingerprint"), "unaffected_by": delta[:20]}}
                reused.append(check["id"])
                if during_phase:
                    metrics["phase_reused"].append(check["id"])
                metrics["reasons"][check["id"]] = (
                    f"reused: passed {prior.get('at')}; " + (
                        f"the {len(delta)} files changed since (" + listed(delta) + ") reach this suite only "
                        "broadly, not through anything its tests name: " + set_aside(broad) if broad else
                        f"none of the {len(delta)} files changed since (" + listed(delta)
                        + ") is imported, named or tested by this suite"))
                continue
            why = (f"its dependencies cannot be established from its source ({unknown}), and the checkout changed "
                   "since it passed" if hits is None
                   else "the change since it passed touches what it imports, names or tests (" + listed(hits) + ")"
                   + named(concrete))
        elif observed is None and change and not (isinstance(prior, dict) and prior.get("check_sha") == check["sha"]):
            # No result of this check yet: it runs only if this task's change can affect it, or it carries proof.
            duty = _obligation(check)
            hits, unknown, concrete, broad = (None, None, {}, {}) if duty else hits_of(check, change)
            if hits == []:
                unselected[check["id"]] = (
                    f"the {len(change)} files this task changes since its branch base (" + listed(change)
                    + ") reach this suite only broadly, not through anything its tests name: " + set_aside(broad)
                    if broad else f"none of the {len(change)} files this task changes since its branch base ("
                    + listed(change) + ") is imported, named or tested by this suite")
                metrics["reasons"][check["id"]] = "not selected: " + unselected[check["id"]]
                continue
            why += ("; " + duty if duty else f"; its dependencies cannot be established from its source ({unknown})"
                    if hits is None else "; this task's change touches what it imports, names or tests ("
                    + listed(hits) + ")" + named(concrete))
        metrics["reasons"][check["id"]] = "ran: " + why
        log = _suite_log(board, task_id, f"{workflow_id}-validate-{Path(check['id']).stem}")
        began = time.monotonic()
        ran = RUN_SUITE({"command": check["command"], "project_root": root, "lock_fd": lock_fd,
                         "stop_queue": stop_queue or (str(board.workflow / "execution-queue" / "queue.json") if lock_fd is not None else None),
                         **({"stop_check": stop_check} if stop_check is not None else {}),
                         "environment": te.invocation_environment(settings), "log": log})
        elapsed = round(time.monotonic() - began, 3)
        tests = TESTS_RAN_RE.findall(ran.get("output") or "")
        metrics["executed"].append(check["id"])
        metrics["tests_executed"] += int(tests[-1]) if tests else 0
        state, why, summary, skips = _classify(check, ran, root)
        if not ran.get("logged"):
            log.write_text(ran.get("output") or "", encoding="utf-8")
        results[check["id"]] = {"id": check["id"], "command": check["command"], "state": state, "why": why,
                                "summary": summary, "exit_code": ran.get("exit_code"), "skipped": skips[:5],
                                "failure_class": _failure_class(state, why),
                                "failing": task_recovery.failing_tests(ran.get("output") or "")[:20],
                                "fingerprint": fingerprint, "runtime": runtime, "check_sha": check["sha"],
                                "manifest": manifest, "workflow_id": workflow_id,
                                **({"freshness": observed} if observed is not None else {}),
                                **({"browser_evidence": _browser_evidence(check, ran.get("output") or "")[:20]}
                                   if check.get("browser_tests") else {}),
                                "log": os.path.relpath(log, board.project_root), "at": now, "elapsed_s": elapsed,
                                "tests": int(tests[-1]) if tests else 0}
    if FINGERPRINT(root) != fingerprint:  # evidence of a checkout that is no longer this one proves nothing
        reused = []
        for rid, record in results.items():
            if record["state"] == "passed":
                results[rid] = {**record, "state": "missing", "why": "the checkout changed while validation ran"}
                metrics["reasons"][rid] += "; rejected: the checkout changed while validation ran"
    elif runtime is None or RUNTIME(root, settings) != runtime:
        # Nor does evidence of a runtime that changed meanwhile, or whose interpreter or browser cannot be identified.
        what = "the runtime cannot be identified" if runtime is None else "the runtime changed while validation ran"
        reused = []
        for rid, record in results.items():
            if record["state"] == "passed":
                results[rid] = {**record, "state": "missing", "failure_class": task_recovery.RUNTIME,
                                "why": RUNTIME_PREFIX + what}
                metrics["reasons"][rid] += "; rejected: " + what
    for check in plan["checks"]:
        observed = freshness_before[check["id"]]
        record = results.get(check["id"])
        if observed is not None and record and record["state"] == "passed" and (
                observed["identity"] is None or declared_freshness(check, root, settings) != observed):
            record.update(state="missing", failure_class=task_recovery.RUNTIME,
                          why=RUNTIME_PREFIX + "declared freshness inputs unavailable or changed during validation")
            if check["id"] in reused:
                reused.remove(check["id"])
            metrics["reasons"][check["id"]] += "; rejected: declared freshness inputs changed or unavailable"
    states = {state: [r for r in results.values() if r["state"] == state] for state in ("failed", "missing")}
    chosen = [cid for cid in selected if cid not in unselected]
    metrics["phase_reused"] = [cid for cid in metrics["phase_reused"] if cid in reused]
    metrics.update(selected=chosen, unselected=sorted(unselected), reused=list(reused),
                   elapsed_s=round(time.monotonic() - started, 3),
                   invocations={"planned": len(selected), "selected": len(chosen), "executed": len(metrics["executed"]),
                                "reused": len(reused), "phase_reused": len(metrics["phase_reused"]),
                                "not_selected": len(unselected)})
    return {"results": results, "reused": reused, "unselected": unselected, **states, "metrics": metrics}


def _failure_class(state: str, why: str) -> str | None:
    if state == "failed":
        return task_recovery.CODE_DEFECT
    if state == "missing":
        return task_recovery.RUNTIME if why.startswith(RUNTIME_PREFIX) else task_recovery.MISSING_EVIDENCE
    return None


def missing_class(records: list[dict]) -> str:
    """Why evidence is missing, for the record: a runtime problem when any check says so."""
    classes = {r.get("failure_class") for r in records}
    return task_recovery.RUNTIME if task_recovery.RUNTIME in classes else task_recovery.MISSING_EVIDENCE


def freshness_declaration(suite, validation, root):
    freshness = dict(suite.get("freshness") or {})
    if "external" not in freshness:
        from harmony import worker_readiness
        external = (set(validation.get("requires", [])) & {"disposable_fixture", "read_only_measurement"}
                    or any(p.get("kind") in ("disposable_fixture", "read_only_measurement")
                           for p in validation.get("readiness", []))
                    or worker_readiness.fixture_signals(Path(root).resolve(), [suite]))
        if external:
            freshness["external"] = {"mode": "mutable"}
    return freshness


def declared_freshness(check, root, settings):
    # Older persisted plans did not carry freshness. Apply the retained approved
    # settings conservatively at every consumer, even before a worker re-derives
    # its plan. This grants no new commands and never trusts an old unbound pass.
    declaration = check.get("freshness")
    if root is not None and settings is not None:
        validation = te.active_validation(settings) or {}
        suite = next((s for s in validation.get("test_suites", [])
                      if f"{s['directory']}/{s['pattern']}" == check["id"].split("::")[0]), None)
        if suite is not None:
            declaration = freshness_declaration(suite, validation, root)
    if not declaration:
        return None
    from harmony import validation_freshness
    if root is None or settings is None:
        return {"identity": None, "reusable": False, "external": "unknown"}
    return validation_freshness.observe(root, declaration, suite_environment(settings))


def freshness_matches(record, observed):
    return observed is None or (observed["identity"] is not None and record is not None
                                and record.get("freshness") == observed)


def _planned_records(plan: dict | None, known: dict | None) -> list[tuple[dict, dict | None]]:
    """Each check of the plan this change needs (planned_checks) with its record, or None when no record is of this
    check as now defined."""
    checks = planned_checks(plan)
    known = known if isinstance(known, dict) else {}
    pairs = []
    for check in checks:
        record = known.get(check["id"])
        pairs.append((check, record if isinstance(record, dict) and record.get("check_sha") == check["sha"] else None))
    return pairs


def current_records(plan: dict | None, known: dict | None, fingerprint: str | None,
                    runtime: str | None = None, *, project_root=None, settings=None) -> list[dict]:
    """The passes that prove something about this checkout: of the plan's checks and on this exact fingerprint
    (and this exact runtime, when one is named)."""
    if fingerprint is None or plan_outdated(plan or {}, settings):
        return []
    return [record for check, record in _planned_records(plan, known)
            if record and not record.get("from_phase") and record.get("state") == "passed"
            and record.get("fingerprint") == fingerprint
            and (runtime is None or record.get("runtime") == runtime)
            and freshness_matches(record, declared_freshness(check, project_root, settings))]


def account(plan: dict | None, known: dict | None, fingerprint, runtime=None, *, project_root=None, settings=None) -> list[dict]:
    """One result per check of the plan; `fingerprint` and `runtime` are called only if a pass needs them.

    A pass of an earlier checkout or runtime reads `stale`, and a check with no record of it as now defined reads
    `missing`. A failure stays as recorded: it is the last thing known of that check.
    """
    rows = []
    outdated = plan_outdated(plan or {}, settings)
    for check, record in _planned_records(plan, known):
        if record is None:
            rows.append({"id": check["id"], "state": "missing", "why": "not collected for this plan", "skipped": [],
                         "log": None, "at": None})
            continue
        row = {key: record.get(key) for key in ("id", "state", "why", "skipped", "log", "at")}
        if record.get("failure_class"):
            row["failure_class"] = record["failure_class"]
        if record.get("state") == "passed" and outdated:
            row.update(state="stale", why=f"passed ({record.get('why')}) under an earlier evidence rule; collected "
                                          "again when the workflow resumes")
        elif record.get("state") == "passed" and not current_records(plan, {check["id"]: record}, fingerprint(), project_root=project_root, settings=settings):
            row.update(state="stale", why=f"passed on an earlier checkout or declared inputs ({record.get('why')}); not current")
        elif record.get("state") == "passed" and runtime is not None:
            now = runtime()
            if now is None or record.get("runtime") != now:
                row.update(state="stale", why=f"passed on an earlier runtime ({record.get('why')}); not current"
                           if now is not None else f"passed ({record.get('why')}), but the current runtime "
                           "cannot be identified; not current")
        rows.append(row)
    return rows


def describe(records: list[dict]) -> str:
    return "; ".join(f"{r['id']}: {r['why']}" for r in records)[:MAX_SUMMARY]


def write_failure(board, task_id: int, run_id: str, failed: list[dict], now: str) -> str:
    """The failed validation's evidence in the review evidence's own shape: the correction reads its summary, and
    `source` keeps it distinct from an independent review. Returns its project-relative path."""
    evidence = board.workflow / "executions" / str(task_id) / f"{run_id}.review.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    # The summary is the one an unbudgeted correction has always read; `logs` and `failures` sit beside it, so a
    # budgeted correction (context_budget) is told every log and what failed in each check whatever the summary's limit.
    summary = ("Validation failed before independent review; no reviewer ran. " + describe(failed)
               + ". Full output: " + ", ".join(r["log"] for r in failed))[:MAX_REVIEW_SUMMARY]
    logs = [r["log"] for r in failed if r.get("log")]
    failures = [{"id": r["id"], "why": str(r.get("why") or "")[:MAX_FAILURE_WHY],
                 "failing": [t for t in r.get("failing") or [] if isinstance(t, str)][:20],
                 **({"log": r["log"]} if r.get("log") else {})} for r in failed]
    for failure in failures:
        if failure.get('log'):
            with contextlib.suppress(OSError):
                output = (Path(board.project_root) / failure['log']).read_text(errors='replace')
                failure['failure_signature'] = task_recovery.failure_signature(output)
    # The checkout the checks failed on, when they all ran on one: a correction resumed on another is told so.
    ran_on = {r.get("fingerprint") for r in failed}
    fingerprint = ran_on.pop() if len(ran_on) == 1 else None
    evidence.write_text(json.dumps({"run_id": run_id, "source": "validation", "verdict": "fail", "summary": summary,
                                    "checks": [r["id"] for r in failed], "logs": logs, "failures": failures,
                                    **({"fingerprint": fingerprint} if isinstance(fingerprint, str) else {}),
                                    "at": now}, indent=2) + "\n", encoding="utf-8")
    return os.path.relpath(evidence, board.project_root)


def live_due(active: dict | None) -> dict:
    """The live evidence this resting workflow still owes before its final review: {"checks": [live check ids],
    "uncollectable": [findings]}. Reads only. A validation recovery (task_continuation.recover_validation) names the
    criterion and checks a legacy review left missing; they stay due for the recovered workflow.

    Due: every required live check of its plan, and each one its last recorded independent review named as missing
    evidence (task_execution.review_routing). A missing-evidence finding naming no check is covered by the required
    ones, else by every live check of the plan; one naming a check the plan does not have, or with no live check at
    all, is uncollectable: no deterministic check can supply it, so it waits for a human, never for a code writer.
    One that only lacks the desktop/narrow rendering of the served result (`collected_by: served`, verify_claims) is
    covered by verify_served under the approval's delivery, so no live check is due for it.
    """
    active = te.store._dict(active)
    plan = te.store._dict(active.get("evidence_plan"))
    live = [c for c in plan.get("live_checks") or [] if isinstance(c, dict) and isinstance(c.get("id"), str)]
    ids = [c["id"] for c in live]
    due = [c["id"] for c in live if c.get("required")]
    due += [cid for cid in te.store._dict(active.get("validation_recovery")).get("checks") or []
            if cid in ids and cid not in due]
    reviews = [a for a in active.get("attempts") or []
               if isinstance(a, dict) and a.get("role") == "reviewer" and a.get("state") == "recorded"]
    uncollectable = []
    for finding in (reviews[-1].get("validation_pending") or []) if reviews else []:
        if te.store._dict(finding).get("collected_by") == "served" and delivery(active):
            continue  # desktop/narrow rendering of the served result: verify_served collects it (verify_claims)
        named = te.store._dict(finding).get("check")
        covered = [named] if named in ids else [] if named else (due or ids)
        if not covered:
            uncollectable.append(finding)
        due += [cid for cid in covered if cid not in due]
    return {"checks": due, "uncollectable": uncollectable}


# Task 110: what executable evidence settles of a reviewer's finding before a correction is spent on it (verify_claims).
CLAIMED_FAILURE_RE = re.compile(r"\b(?:fail(?:s|ed|ing|ures?)?\b(?!\s+to\b)|errors?\b|erroring\b|(?:does|did|do)(?:n't| not) "
                                r"pass\b|not passing\b|skipped\b|(?:was|were|is|are)(?:n't| not) run\b|never ran\b|"
                                r"did(?:n't| not) run\b|is red\b)", re.IGNORECASE)
EVIDENCE_GAP_RE = re.compile(r"\b(?:missing|unverified|not verified|incomplete|absent|not (?:yet )?(?:run|collected|"
                             r"captured|recorded))\b", re.IGNORECASE)
EVIDENCE_NOUN_RE = re.compile(r"\b(?:verification|validation|checks?|evidence|screenshots?|proof|tests?)\b", re.IGNORECASE)
RENDERED_EVIDENCE_RE = re.compile(r"\b(?:desktop|narrow|mobile|screenshots?|rendered|viewports?)\b", re.IGNORECASE)
LIVE_EVIDENCE_RE = re.compile(r"\b(?:live|actual (?:Companion|runtime)|running (?:Companion|runtime))\b", re.IGNORECASE)
# A behaviour the change itself gets wrong: only a correction (or a human) settles it, never a recorded pass.
CLAIMED_DEFECT_RE = re.compile(r"\b(?:bug\w*|defect\w*|regress\w*|crash\w*|wrong|incorrect\w*|drops?|dropped|discard\w*|"
                               r"loses?|lost|race|exceptions?|overflow\w*|broken|breaks?|leaks?|hangs?|clips?|"
                               r"clipped|overlap\w*|truncat\w*|misalign\w*|unreadable|illegible|cut off|cramped|"
                               r"obscur\w*|hidden|hides?|unusable)\b", re.IGNORECASE)
# A finding is settled only as a whole: each of its clauses must assert nothing but what evidence settles.
CLAUSE_SPLIT_RE = re.compile(r"[;:,]|\.(?=\s|$)|\s(?:and|but|while|whereas|although|because|since|so|which|"
                             r"where|when)\s", re.IGNORECASE)
# A clause that only labels the finding or says its criterion is not yet met ("P2", "Criterion 11 remains unmet").
NEUTRAL_CLAUSE_RE = re.compile(r"\W*(?:(?:P\d+|AC\d+|criteri(?:on|a)(?:\s+\d+)?|the|this|it|still|remains?|stays?|is|"
                               r"are|unmet|not|yet|met|satisfied|demonstrated|shown|proven|proved|unproven|fully)"
                               r"\b\W*)*", re.IGNORECASE)
# What remains of a check-failure clause once its check names and failure words are removed: no behaviour.
FAILURE_FILLER_RE = re.compile(r"\W*(?:(?:the|a|an|its?|this|that|current|reviewed|change[sd]?|checkout|branch|diff|"
                               r"on|in|with|after|under|still|now|also|suite|tests?|checks?|validation|command|run|"
                               r"named|planned|required|step|unit|browser|is|are|was|were|has|have|been)\b\W*)*",
                               re.IGNORECASE)
# A rendering-evidence fragment split off a gap clause ("desktop" of "desktop and narrow screenshots are missing").
EVIDENCE_FRAGMENT_RE = re.compile(r"\W*(?:(?:the|a|an|both|at|on|in|of|for|desktop|narrow|mobile|wide|widths?|"
                                  r"viewports?|browser|rendered|rendering|screenshots?|checks?|evidence|proof|tests?)"
                                  r"\b\W*)+", re.IGNORECASE)
# A whole clause that only says evidence is absent: closed evidence subjects and absence predicates, nothing else.
# "queue" keeps Task 88's recorded wording ("rendered desktop/narrow queue browser checks are missing"). Unfamiliar
# prose is not read as a gap: it stays a code finding for the independent review.
_WIDTH = r"(?:desktop|narrow|mobile|wide)(?:/(?:desktop|narrow|mobile|wide))*"
_GAP_SUBJECT = (r"(?:(?:the|a|an|any|both|its|this|that|current|rendered|rendering|served|live|actual|visual|browser|"
                r"end-to-end|queue|" + _WIDTH + r"|widths?|viewports?|screenshots?)\s+)*"
                r"(?:verification|validation|checks?|evidence|screenshots?|proof|tests?)"
                r"(?:\s+(?:on|against|of|from)\s+(?:the|that|this)\s+(?:(?:actual|running|live|served|activated|"
                r"reviewed)\s+)?(?:Companion|runtime|result|version|checkout))?"
                r"(?:\s+at\s+(?:both\s+)?(?:" + _WIDTH + r"\s+)?widths?)?")
_GAP_PREDICATE = (r"(?:missing|unverified|not verified|incomplete|absent|not (?:yet )?(?:run|collected|captured|"
                  r"recorded))")
GAP_CLAUSE_RE = re.compile(r"\W*(?:(?:P\d+|AC\d+)\s+)?(?:" + _GAP_SUBJECT
                           + r"\s+(?:(?:is|are|was|were|remains?|stays?)\s+)?(?:still\s+)?(?:yet\s+)?" + _GAP_PREDICATE
                           + r"|(?:still\s+)?missing\s+" + _GAP_SUBJECT + r")\W*", re.IGNORECASE)


def _clauses(text: str) -> list[str]:
    return [c for c in (part.strip() for part in CLAUSE_SPLIT_RE.split(text)) if c]


def _only_evidence_gap(text: str) -> bool:
    """Whether a finding says nothing but that evidence is missing: each clause labels it, says its criterion is
    unmet, is wholly an evidence gap (GAP_CLAUSE_RE) or is a fragment of one. Any other assertion (a layout or
    behaviour the change gets wrong), even inside the gap's own clause, keeps it a code finding, whatever evidence it
    also says is missing."""
    clauses = _clauses(text)
    gaps = [c for c in clauses if GAP_CLAUSE_RE.fullmatch(c)]
    return bool(gaps) and all(c in gaps or NEUTRAL_CLAUSE_RE.fullmatch(c) or EVIDENCE_FRAGMENT_RE.fullmatch(c)
                              for c in clauses)


def _only_check_failure(text: str, named: list[dict]) -> bool:
    """Whether a finding's only assertion is that the named checks fail (or did not run): what a pass of exactly
    those checks settles. A clause asserting a behaviour beside it ("fails for refresh", "the badge stays stale")
    is one no recorded pass shows the suite covers, so such a finding is never refuted."""
    names = sorted({name for check in named for name in (
        check["id"], check["command"], check["id"].rsplit("/", 1)[-1], *(check.get("browser_tests") or ()),
        *(t for bound in (check.get("criterion_tests") or {}).values() for t in bound)) if name}, key=len,
        reverse=True)
    failing = 0
    for clause in _clauses(text):
        if NEUTRAL_CLAUSE_RE.fullmatch(clause):
            continue
        bare = clause
        for name in names:
            bare = bare.replace(name, " ")
        if bare == clause or not CLAIMED_FAILURE_RE.search(bare):
            return False
        if not FAILURE_FILLER_RE.fullmatch(CLAIMED_FAILURE_RE.sub(" ", bare)):
            return False
        failing += 1
    return bool(failing)


def _named_checks(plan: dict | None, text: str) -> list[dict]:
    """The planned checks a finding names: by id, command, suite file or one of its identified tests."""
    named = []
    for check in planned_checks(plan):
        tests = [*(check.get("browser_tests") or ()),
                 *(t for bound in (check.get("criterion_tests") or {}).values() for t in bound)]
        names = {check["id"], check["command"], check["id"].rsplit("/", 1)[-1], *tests}
        if any(name and name in text for name in names):
            named.append(check)
    return named


def verify_claims(findings: list, plan: dict | None, known: dict | None, fingerprint: str | None, *,
                  runtime: str | None = None, served: bool = False, project_root=None, settings=None) -> list[dict]:
    """What current executable evidence settles of a review's typed findings, before any correction is spent on them.
    Reads only; no model, suite or browser runs. One entry per settled finding (`finding`: its index):

    - "refuted": a code finding whose only assertion is that planned checks fail (or did not run), each of which
      passed on the reviewed checkout (`fingerprint`, and `runtime` when named): the claim is false as stated.
    - "confirmed": such a claim a recorded failure on the reviewed checkout bears out (it stays a code finding).
    - "evidence": a finding, naming no check and no defect, that only evidence Harmony collects itself is missing:
      desktop/narrow rendering of a served change (`served`: verify_served renders both widths) or, for a code
      finding, a result of the plan's live checks. It is missing evidence, never a code defect.

    A finding that also names a behaviour the change gets wrong is never settled here: a pass does not disprove it.
    Only a whole finding is settled: a refuted one asserts nothing beside the named checks failing
    (_only_check_failure), and a code finding read as evidence nothing beside the gap (_only_evidence_gap)."""
    current = {r["id"]: r for r in current_records(plan, known, fingerprint, runtime, project_root=project_root, settings=settings)
               if (r.get("freshness") or {}).get("external") != "mutable"} if fingerprint else {}
    recorded = {check["id"]: record for check, record in _planned_records(plan, known)}
    live = bool((plan or {}).get("live_checks"))
    claims = []
    for index, finding in enumerate(findings or []):
        text = finding["summary"]
        if CLAIMED_DEFECT_RE.search(text):
            continue
        named = _named_checks(plan, text) if finding["kind"] == "code" else []
        if named and CLAIMED_FAILURE_RE.search(text):
            ids = [c["id"] for c in named]
            if fingerprint and all(cid in current for cid in ids) and _only_check_failure(text, named):
                claims.append({"finding": index, "verdict": "refuted", "checks": ids,
                               "logs": [current[cid].get("log") for cid in ids if current[cid].get("log")],
                               "why": "passed on the reviewed checkout: " + describe([current[cid] for cid in ids])})
                continue
            failed = [cid for cid in ids if (recorded.get(cid) or {}).get("state") == "failed"
                      and (recorded.get(cid) or {}).get("fingerprint") == fingerprint]
            if fingerprint and failed:
                claims.append({"finding": index, "verdict": "confirmed", "checks": failed,
                               "logs": [recorded[cid].get("log") for cid in failed if recorded[cid].get("log")],
                               "why": "failed on the reviewed checkout"})
            continue
        if finding.get("check") or not (EVIDENCE_GAP_RE.search(text) and EVIDENCE_NOUN_RE.search(text)):
            continue
        if finding["kind"] == "code" and not _only_evidence_gap(text):
            continue  # a concrete defect beside the gap: routing it as evidence would pass a failed code review
        if served and RENDERED_EVIDENCE_RE.search(text):
            claims.append({"finding": index, "verdict": "evidence", "collected_by": "served",
                           "why": "Harmony renders the served result at desktop and narrow widths after review"})
        elif finding["kind"] == "code" and live and LIVE_EVIDENCE_RE.search(text):
            claims.append({"finding": index, "verdict": "evidence", "collected_by": "live",
                           "why": "Harmony runs the plan's live checks against the activated runtime after review"})
    return claims


def describe_pending(findings: list) -> str:
    return "; ".join(f"{te.store._dict(f).get('criterion') or 'criterion'}: {te.store._dict(f).get('summary')}"
                     + (f" (check {te.store._dict(f)['check']})" if te.store._dict(f).get("check") else "")
                     for f in findings)[:MAX_SUMMARY]


# A legacy (prose-only) review that reported one unmet criterion whose only gap is actual-runtime evidence. Exact
# wording shapes that were recorded; anything else, or any defect word anywhere, is not classified at all.
LEGACY_EVIDENCE_RE = re.compile(
    r"^AC(?P<n>[1-9][0-9]?) (?:remains )?unmet: (?:measurement tooling was added but not run; )?(?:missing )?"
    r"actual Companion before/after [^.;]*?timings[^.;]*?desktop/narrow verification(?: on that Companion)?"
    r"(?:, are still missing| are still missing)?\.(?P<rest>.*)$", re.DOTALL)
LEGACY_DEFECT_RE = re.compile(r"\b(?i:discard\w*|los[est]\w*|bug\w*|defect\w*|regress\w*|broken|incorrect\w*|wrong|"
                              r"crash\w*|errors?|exceptions?|fail\w*|race|unmet|missing|breaks?)\b")


def legacy_missing_evidence(summary: object) -> str | None:
    """The criterion ("AC<n>") a recorded prose-only review reported as unmet only for missing actual-runtime
    evidence, or None. Reads the recorded words as they are; it never rewrites them. The first sentence must say the
    evidence is missing (or was not run), and nothing after it may report another unmet criterion or a defect."""
    if not isinstance(summary, str):
        return None
    match = LEGACY_EVIDENCE_RE.match(summary.strip())
    if not match:
        return None
    head, rest = summary.strip()[:len(summary.strip()) - len(match.group("rest"))], match.group("rest").strip()
    # After it, at most one sentence crediting other criteria as addressed: anything else may be a finding.
    if not re.search(r"\bmissing\b|\bnot run\b", head) or LEGACY_DEFECT_RE.search(rest) \
            or (rest and not re.fullmatch(r"[^.;]*\baddress(?:es)?\b[^.;]*\.", rest)):
        return None
    return "AC" + match.group("n")


def collect_live(board, task_id: int, active: dict, *, url: str, directory: Path, fingerprint: str | None,
                 runtime_version: str | None, now: str) -> list[dict]:
    """Run each due live check against the activated runtime at `url`, read only, and record it: one row each.

    Only the coordinator calls this, after the served version was proved to be the reviewed checkout. A pass is
    reused only for the same reviewed checkout, served runtime version, client runtime (the interpreter, Node and
    browser the check itself runs with: runtime_identity, as for a source suite) and check; with the client runtime
    unknown every due check runs again. The gate itself (LIVE_ENV) is given only here. Results join the ledger's
    validation evidence; a skip or a missing result is never a pass.
    """
    plan = te.store._dict(active.get("evidence_plan"))
    due = live_due(active)["checks"]
    ledger_store = te.Ledger(board.workflow, task_id)
    known = ledger_store.load().get("validation_evidence") or {}
    settings = te.store._dict(active.get("settings"))
    client = RUNTIME(Path(board.project_root), settings)
    rows, results = [], {}
    for check in plan.get("live_checks") or []:
        if not (isinstance(check, dict) and check.get("id") in due):
            continue
        observed = declared_freshness(check, board.project_root, settings)
        prior = known.get(check["id"]) if isinstance(known, dict) else None
        if (isinstance(prior, dict) and freshness_matches(prior, observed)
                and (observed is None or observed["reusable"]) and prior.get("state") == "passed" and fingerprint is not None
                and prior.get("fingerprint") == fingerprint and prior.get("check_sha") == check.get("sha")
                and prior.get("runtime_version") == runtime_version
                and client is not None and prior.get("client_runtime") == client):
            rows.append({**prior, "reused": True})
            continue
        evidence = Path(directory) / "live"
        environment = {**te.invocation_environment(settings), LIVE_ENV: url.rstrip("/"),
                       "HARMONY_BROWSER_EVIDENCE": str(evidence)}
        log = _suite_log(board, task_id, f"{active.get('workflow_id')}-live-{check['id'].rsplit('::', 1)[-1]}")
        ran = RUN_SUITE({"command": check["command"], "project_root": Path(board.project_root), "lock_fd": None,
                         "stop_queue": str(_delivery_workflow / "execution-queue" / "queue.json") if _delivery_workflow else None,
                         "environment": environment, "log": log})
        state, why, summary, skips = _classify(check, ran, Path(board.project_root))
        if not ran.get("logged"):
            log.write_text(ran.get("output") or "", encoding="utf-8")
        results[check["id"]] = {"id": check["id"], "command": check["command"], "state": state, "why": why,
                                "summary": summary, "exit_code": ran.get("exit_code"), "skipped": skips[:5],
                                "failure_class": _failure_class(state, why),
                                "fingerprint": fingerprint, "check_sha": check.get("sha"), "live": True, "url": url,
                                "runtime_version": runtime_version, "client_runtime": client,
                                "workflow_id": active.get("workflow_id"),
                                **({"freshness": observed} if observed is not None else {}),
                                "evidence": str(evidence), "log": os.path.relpath(log, board.project_root), "at": now}
        if observed is not None and state == "passed" and (observed["identity"] is None
                or declared_freshness(check, board.project_root, settings) != observed):
            results[check["id"]].update(state="missing", failure_class=task_recovery.RUNTIME,
                why=RUNTIME_PREFIX + "declared freshness inputs unavailable or changed during validation")
        rows.append(results[check["id"]])
    for row in rows:
        check = next(c for c in plan.get("live_checks", []) if c["id"] == row["id"])
        observed = declared_freshness(check, board.project_root, settings)
        if row.get("state") == "passed" and not freshness_matches(row, observed):
            row.update(state="missing", failure_class=task_recovery.RUNTIME,
                       why=RUNTIME_PREFIX + "declared inputs changed during live collection", reused=False)
            results[row["id"]] = row
    if results:
        with ledger_store.locked():
            ledger = ledger_store.load()
            ledger["validation_evidence"] = {**(ledger.get("validation_evidence") or {}), **results}
            ledger_store.write(ledger)
    return rows


# --------------------------------------------------------------------------
# served-version proof: a reviewed UI result is usable only once it is served
# --------------------------------------------------------------------------
#
# Only a task whose approved settings carry `execution.delivery` and whose definition is a served UI change
# (task_execution.validation_scope) needs it. Nothing a caller says is trusted: the reviewed checkout is the one the
# passing review recorded, the running version is what the runtime itself reports at RUNTIME_PATH and serves, and
# the desktop and narrow checks are a real headless Chrome rendering of that runtime, read only.

SERVED_KIND = "harmony-served-proof/v2"
RUNTIME_KIND = "harmony-runtime/v1"
RUNTIME_PATH = "/api/runtime"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
VIEWPORTS = {"desktop": (1280, 900), "narrow": (390, 844)}
BROWSER_HARNESS = Path(__file__).resolve().parent / "task-board" / "browser_harness.js"  # packaged, never a test file
CHROME_UNAVAILABLE = 77  # browser_harness.js: Chrome itself never started, so nothing was rendered
ACTIVATION_TIMEOUT_S = 600


def fetch_served(url: str) -> bytes:
    """The bytes a local server serves at `url` now; loopback only, nothing is sent elsewhere."""
    import urllib.parse
    import urllib.request
    target = urllib.parse.urlsplit(url)
    request = urllib.request.Request(url)
    if target.scheme == "http" and target.path == RUNTIME_PATH and target.hostname in ("127.0.0.1", "localhost"):
        from .codex_bridge import active_companions, companion_request
        record = next((row for row in active_companions() if row["port"] == target.port), None)
        if record is not None:
            request = companion_request(record, RUNTIME_PATH)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return response.read()


def _chrome() -> str | None:
    """HARMONY_CHROME_PATH, else an installed Chrome or Chromium; the harness needs Node 22+ (global WebSocket)."""
    import shutil
    if not shutil.which("node"):
        return None
    probe = subprocess.run(["node", "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"],
                           capture_output=True, timeout=30)
    if probe.returncode:
        return None
    return next((c for c in _chrome_candidates() if os.access(c, os.X_OK)), None)


# The application has loaded, not just its shell: the page is complete, shows text, and no visible text still says
# it is loading or that loading failed (hidden panels do not count: innerText leaves them out). A page that never
# gets there times out, and that width fails.
PAGE_READY = ("document.readyState === 'complete' && !!document.body && (() => {"
              " const text = document.body.innerText.trim();"
              r" return text.length > 0 && !/\bLoading(?:…|\.\.\.|\s*$)|Could not load/im.test(text); })()")
READY_TIMEOUT_MS = 20000


def check_browser(url: str, page: str, directory: Path) -> dict:
    """Render the running runtime in real headless Chrome at each width, read only (every non-GET is refused before
    it leaves the browser). {"available", "why", "widths": {width: {"ok", "detail", "screenshot"}}}."""
    chrome = _chrome()
    if not chrome or not BROWSER_HARNESS.is_file():
        return {"available": False, "widths": {},
                "why": "headless Chrome, Node 22+ or the browser harness is not available (set HARMONY_CHROME_PATH)"}
    directory.mkdir(parents=True, exist_ok=True)
    steps = []
    for width, (w, h) in VIEWPORTS.items():
        steps += [{"viewport": {"width": w, "height": h}}, {"goto": page},
                  {"waitFor": PAGE_READY, "timeout": READY_TIMEOUT_MS}, {"layout": width},
                  {"screenshot": str(directory / f"{width}.png")}]
    try:
        payload = json.dumps({"chrome": chrome, "origin": url.rstrip("/"), "readOnly": True, "steps": steps})
        if _delivery_workflow is None:
            done = subprocess.run(["node", str(BROWSER_HARNESS)], capture_output=True, text=True, timeout=180,
                                  input=payload)
        else:
            from harmony import orchestration_stop
            queue_path = _delivery_workflow / "execution-queue" / "queue.json"
            if orchestration_stop.requested(queue_path):
                return {"available": False, "widths": {}, "why": "Orchestration stopped; browser check not launched"}
            child = subprocess.Popen(["node", str(BROWSER_HARNESS)], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            try:
                (output, error), interrupted = orchestration_stop.communicate(child, queue_path, input=payload, timeout=180)
            except subprocess.TimeoutExpired:
                child.kill(); child.communicate()
                raise
            if interrupted:
                return {"available": False, "widths": {}, "why": "Orchestration stopped during browser verification"}
            done = subprocess.CompletedProcess(child.args, child.returncode, output, error)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "widths": {}, "why": f"the browser check could not run ({exc})"}
    if done.returncode == CHROME_UNAVAILABLE:
        return {"available": False, "widths": {}, "why": "Chrome could not start: " + done.stderr.strip()[-300:]}
    if done.returncode != 0:
        return {"available": True, "why": None, "widths": {
            width: {"ok": False, "detail": "the page did not render: " + done.stderr.strip()[-300:], "screenshot": None}
            for width in VIEWPORTS}}
    out = json.loads(done.stdout)
    errors = [str(e) for e in out.get("errors") or []]
    widths = {}
    for width, (w, _) in VIEWPORTS.items():
        layout, shot = (out.get("snapshots") or {}).get(width) or {}, directory / f"{width}.png"
        problems = []
        if not layout.get("found"):
            problems.append("the page did not render")
        elif layout.get("pageScrollWidth", 0) > w or layout.get("overflowing"):
            problems.append(f"content overflows the {w}px width: " + ", ".join(layout.get("overflowing") or [
                f"page {layout.get('pageScrollWidth')}px wide"])[:300])
        if not (shot.is_file() and shot.stat().st_size > 0):
            problems.append("no screenshot was taken")
        if errors:
            problems.append("page errors: " + "; ".join(errors[:3])[:400])
        widths[width] = {"ok": not problems, "screenshot": str(shot) if shot.is_file() else None,
                         "detail": "; ".join(problems) or f"rendered at {w}px without overflow or page errors"}
    return {"available": True, "why": None, "widths": widths}


_delivery_token: str | None = None  # the held delivery's token while its activation runs (deliver)
_delivery_workflow: Path | None = None  # and the workflow directory whose delivery lock it holds


def activate(argv: list[str], project_root: Path) -> dict:
    """Run the approved activation command (no shell). {"exit_code": int | None, "output": tail}.

    It is told the token of the delivery that holds the checkout for it (te.DELIVERY_TOKEN_ENV), and the held lock
    names its process (te.delivery_activation), so its own idle checks recognise that delivery, even from a probe that
    rebuilds the service's environment, and still refuse every other writer or recorder."""
    from harmony import orchestration_stop
    queue_path = _delivery_workflow / "execution-queue" / "queue.json" if _delivery_workflow else None
    if orchestration_stop.requested(queue_path):
        return {"exit_code": None, "output": "Orchestration stopped; activation not launched"}
    env = {**os.environ, te.DELIVERY_TOKEN_ENV: _delivery_token,
           orchestration_stop.ENV: str(queue_path)} if _delivery_token else None
    try:
        child = subprocess.Popen(argv, cwd=str(project_root), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, errors="replace", env=env,
                                 start_new_session=bool(queue_path))
    except OSError as exc:
        return {"exit_code": None, "output": str(exc)}
    if _delivery_token and _delivery_workflow is not None:
        te.delivery_activation(_delivery_workflow, _delivery_token, child.pid)
    try:
        if queue_path:
            (output, _), interrupted = orchestration_stop.communicate(child, queue_path, timeout=ACTIVATION_TIMEOUT_S)
            if interrupted:
                return {"exit_code": child.returncode or None, "output": "Orchestration stopped: " + (output or "")[-1500:]}
        else:
            output, _ = child.communicate(timeout=ACTIVATION_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        return {"exit_code": None, "output": f"timed out after {ACTIVATION_TIMEOUT_S}s"}
    return {"exit_code": child.returncode, "output": (output or "")[-2000:]}


FETCH = fetch_served  # product seams, like FINGERPRINT and RUN_SUITE
BROWSER = check_browser
ACTIVATE = activate


def _served_path(board, task_id: int, workflow_id: str) -> Path:
    return board.workflow / "executions" / str(task_id) / f"{workflow_id}.served.json"


def _file_sha(board, relative: str) -> str | None:
    root = Path(board.project_root).resolve()
    path = (root / relative).resolve()
    try:
        if root not in path.parents or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def delivery(active: dict | None) -> dict | None:
    """The local delivery this workflow's approval covers, or None (no served proof is needed for it)."""
    value = te.store._dict(te.store._dict(active).get("settings")).get("delivery")
    return value if isinstance(value, dict) and value.get("url") else None


def served_needed(active: dict | None, ticket: dict) -> bool:
    """Whether this workflow's reviewed result is usable only once its exact version is served: its approval
    disclosed local delivery, and the task changes the served UI, by its definition (whatever else it changes, and
    however broadly it is tested), or its last independent review saw a file the runtime runs or serves changed
    (runtime_file: a backend module counts; docs and tests do not)."""
    if delivery(active) is None:
        return False
    reviews = [a for a in te.store._dict(active).get("attempts") or []
               if isinstance(a, dict) and a.get("role") == "reviewer" and a.get("state") == "recorded"]
    return own_ui_change(ticket) or bool(reviews and reviews[-1].get("served_change")) \
        or bool(live_due(active)["checks"])


SERVED_SUFFIXES = (".css", ".html", ".htm")


def runtime_file(path: str) -> bool:
    """Whether a changed path is something the local runtime runs or serves: a static asset, a stylesheet or a page,
    or a Harmony module outside its tests (the Companion and the workers it starts run them). Docs and tests are not."""
    parts = Path(path).parts
    if "static" in parts or Path(path).suffix.lower() in SERVED_SUFFIXES:
        return True
    return Path(path).suffix == ".py" and parts[:1] == ("harmony",) and "tests" not in parts


def served_change(board, task_id: int) -> bool | None:
    """Whether the task's change from its branch base touches a file the runtime runs or serves (runtime_file); None
    when the change cannot be determined. Recorded with each review (task_execution._drive)."""
    board = board.for_task(task_id)
    changed = CHANGED(board, task_id)
    if changed is None:
        return None
    return any(runtime_file(p) for p in changed)


def reviewed_fingerprint(active: dict | None) -> str | None:
    """The checkout the workflow's last independent review judged, as that review recorded it; None if unknown."""
    reviews = [a for a in te.store._dict(active).get("attempts") or []
               if isinstance(a, dict) and a.get("role") == "reviewer" and a.get("state") == "recorded"]
    return reviews[-1].get("fingerprint") if reviews else None


def _changed_paths(board, task_id: int) -> list[str] | None:
    """Every path the task's branch changed from its recorded base, committed or not; None without a base."""
    from harmony import task_branches  # noqa: PLC0415 - the branch record only when a proof is checked
    base = te.store._dict(task_branches.record(board, task_id)).get("base_sha")
    if not base:
        # Legacy runs on an existing checkout can have independently recovered
        # delivery provenance without owning a task branch or its checkpoints.
        ledger = te.Ledger(board.workflow, task_id).load()
        row = ledger.get("active") or next(iter(reversed(ledger.get("history") or [])), {})
        recovered = row.get("delivery_base") or {}
        if (not recovered.get("fingerprint") or recovered["fingerprint"] != reviewed_fingerprint(row)
                or recovered.get("workflow_id") != row.get("workflow_id")
                or recovered.get("project") != str(board.project_root)):
            return None
        base = recovered.get("base_sha")
        if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
            return None
    root = str(board.project_root)
    try:
        diff = subprocess.run(["git", "--no-optional-locks", "-C", root, "diff", "--name-only", "--no-renames", "-z",
                               base, "--"], capture_output=True, timeout=120)
        untracked = subprocess.run(["git", "--no-optional-locks", "-C", root, "ls-files", "--others",
                                    "--exclude-standard", "-z"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if diff.returncode or untracked.returncode:
        return None
    return sorted({os.fsdecode(n) for n in diff.stdout.split(b"\0") + untracked.stdout.split(b"\0") if n})


CHANGED = _changed_paths  # a product seam, like FETCH


def _runtime(url: str) -> tuple[dict | None, str | None]:
    """The runtime's own account of what it runs and serves, or why it cannot be read."""
    try:
        report = json.loads(FETCH(url.rstrip("/") + RUNTIME_PATH))
    except Exception as exc:  # noqa: BLE001 - an unreadable runtime is a failed check, never a pass
        return None, f"the runtime at {url} did not report its version ({type(exc).__name__}: {exc})"
    files, served = (report.get(k) if isinstance(report, dict) else None for k in ("files", "served"))
    if not (isinstance(report, dict) and report.get("kind") == RUNTIME_KIND and isinstance(files, dict)
            and isinstance(served, dict) and all(isinstance(v, str) for v in (*files.values(), *served.values()))
            and isinstance(report.get("project"), str)):
        return None, f"the runtime at {url} reported an unsupported version shape (or no project)"
    return report, None


def _project(path: object) -> str:
    try:
        return str(Path(str(path)).resolve())
    except (OSError, RuntimeError):
        return str(path)


def verify_served(board, task_id: int, *, now: str, activation: dict | None = None) -> dict:
    """Check what the local runtime runs and serves for this workflow's reviewed result, and record it.

    The current checkout must still be the one the passing review recorded. Every file of the reviewed change the
    runtime runs or serves (runtime_file, a changed backend module included) must be in the runtime's own report with
    the reviewed bytes, and served ones fetched from it must be those bytes too; a changed file beside the files it
    serves must be served as well. Without a recorded branch base nothing can
    say what was reviewed, so the check fails.
    The served UI must then render in real Chrome at desktop and narrow widths. Anything unproven is recorded as a
    failure, never a pass. Starts and grants nothing.
    """
    board = board.for_task(task_id)
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active") if isinstance(ledger.get("active"), dict) else None
    if active is None:
        latest = next(iter(reversed(ledger.get("history") or [])), {})
        if latest.get("outcome") == "completed":
            active = latest  # refresh proof for the same completed result; never reopen or launch
    if not active or (active.get("state") != "awaiting_gate" and active.get("outcome") != "completed"):
        raise te.ExecutionError("only a reviewed result awaiting its final review can be proved served", code=409)
    graph, _ = te._load_graph(board, task_id)
    if active.get("graph_created_at") != (graph or {}).get("created_at"):
        raise te.ExecutionError("the reviewed result belongs to another graph cycle", code=409)
    if not te.task_graph.review_passed(graph or {"nodes": []}):
        raise te.ExecutionError("its independent review has not passed; nothing is served for final review", code=409)
    terms = delivery(active)
    if terms is None:
        raise te.ExecutionError("this workflow's approval covers no local delivery to verify", code=409)
    url, workflow_id = terms["url"], active["workflow_id"]
    reviewed, problems, rows = reviewed_fingerprint(active), [], []
    if activation and activation.get("exit_code") != 0:
        problems.append("activation did not succeed (exit " + str(activation.get("exit_code")) + "): "
                        + (activation.get("output") or "")[-400:])
    current = FINGERPRINT(Path(board.project_root))
    if reviewed is None:
        problems.append("the passing review recorded no checkout, so no served version can be bound to it")
    elif current != reviewed:
        problems.append("the checkout is not the one the independent review passed; only reviewed content is proved")
    report, why = _runtime(url)
    if why:
        problems.append(why)
    elif _project(report["project"]) != _project(board.project_root):
        # Identical package bytes serving another project are not this project's usable result.
        problems.append(f"the runtime at {url} serves the project {report['project']}, not this project "
                        f"{_project(board.project_root)}")
        report = None
    runtime_version = None
    if report is not None:
        runtime_version = hashlib.sha256(json.dumps(report["files"], sort_keys=True).encode()).hexdigest()[:16]
        changed = CHANGED(board, task_id)
        served_at = {path: served for served, path in report["served"].items()}
        if changed is None:
            problems.append("the reviewed change cannot be determined (no recorded branch base), so no served "
                            "version can be bound to it")
            changed = []
        compared = sorted(set(report["files"]) & set(changed))
        served_dirs = {str(Path(p).parent) for p in report["served"].values()}
        for path in sorted(set(changed) - set(report["files"])):
            if _file_sha(board, path) is None:
                continue  # deleted by the change: nothing of it is run or served
            if str(Path(path).parent) in served_dirs:
                problems.append(f"{path} is part of the reviewed change but the runtime does not serve it")
            elif runtime_file(path):
                problems.append(f"{path} is part of the reviewed change but the runtime does not report running or "
                                "serving it")
        if changed and not compared:
            problems.append("the runtime runs and serves none of the reviewed change")
        for path in compared:
            expected, running, fetched = _file_sha(board, path), report["files"][path], None
            if path in served_at:
                try:
                    fetched = hashlib.sha256(FETCH(url.rstrip("/") + served_at[path])).hexdigest()
                except Exception as exc:  # noqa: BLE001 - any failure to read the served bytes is a failed check
                    problems.append(f"{served_at[path]} could not be fetched ({type(exc).__name__}: {exc})")
            if expected is None:
                problems.append(f"{path} is missing from the reviewed checkout")
            elif running != expected:
                problems.append(f"the runtime runs other bytes of {path} than the reviewed checkout")
            elif fetched is not None and fetched != expected:
                problems.append(f"{served_at[path]} serves other bytes than the reviewed {path}")
            rows.append({"path": path, "served": served_at.get(path), "reviewed_sha256": expected,
                         "runtime_sha256": running, "served_sha256": fetched})
    browser = {"available": False, "why": "not checked: the runtime does not run the reviewed version", "widths": {}}
    if not problems:
        shots = board.workflow / "executions" / str(task_id) / f"{workflow_id}-served-{secrets.token_hex(4)}"
        browser = BROWSER(url, terms.get("page", ""), shots)
        if not browser.get("available"):
            problems.append("the desktop and narrow browser checks did not run: " + str(browser.get("why")))
        for width in VIEWPORTS:
            row = (browser.get("widths") or {}).get(width)
            if browser.get("available") and not (row and row.get("ok") and row.get("screenshot")
                                                 and Path(row["screenshot"]).is_file()):
                problems.append(f"{width}: " + ((row or {}).get("detail") or "not rendered"))
    due, live_rows = live_due(active), []
    if plan_outdated(te.store._dict(active.get("evidence_plan")), active.get("settings")):
        # Its live proof was decided by an earlier rule: nothing is collected or reused for it until it is derived
        # again, which only the workflow itself does when it resumes.
        problems.append(outdated_plan_hold(task_id))
    if due["uncollectable"]:
        problems.append("the independent review named missing evidence that no live check of the plan collects: "
                        + describe_pending(due["uncollectable"]))
    if due["checks"] and not loopback(url):
        problems.append(f"the live checks need a loopback delivery URL, not {url}")
    elif due["checks"] and not problems:  # only the proved, reviewed version is measured
        live_rows = collect_live(board, task_id, active, url=url, directory=shots, fingerprint=reviewed,
                                 runtime_version=runtime_version, now=now)
        problems += [f"live check {r['id']}: {r['why']}" for r in live_rows if r.get("state") != "passed"]
        problems += [f"live check {cid}: not in the plan" for cid in due["checks"]
                     if cid not in {r["id"] for r in live_rows}]
    path = _served_path(board, task_id, workflow_id)
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prior = {}
    attempts = int(prior.get("attempts", 0)) if isinstance(prior, dict) and prior.get("fingerprint") == reviewed else 0
    record = {"kind": SERVED_KIND, "task_id": task_id, "workflow_id": workflow_id, "fingerprint": reviewed,
              "url": url, "runtime_version": runtime_version, "files": rows,
              "browser": {w: {k: v for k, v in r.items()} for w, r in (browser.get("widths") or {}).items()},
              "live_checks": [{k: r.get(k) for k in ("id", "state", "why", "summary", "log", "evidence", "reused",
                                                     "client_runtime", "freshness", "check_sha", "at")}
                              for r in live_rows],
              "activation": activation, "state": "failed" if problems else "verified", "problems": problems,
              "attempts": attempts + 1, "at": now}
    path.parent.mkdir(parents=True, exist_ok=True)
    te.store._replace_atomically(path, record)
    return record


def _record(board, task_id: int, workflow_id: str) -> dict | None:
    try:
        record = json.loads(_served_path(board, task_id, workflow_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("kind") == SERVED_KIND \
        and record.get("workflow_id") == workflow_id else None


def served_proof(board, task_id: int, active: dict | None) -> tuple[dict | None, str]:
    """(the verified proof of this workflow's reviewed checkout, or None, and why not). Reads only: no git."""
    board = board.for_task(task_id)
    workflow_id = te.store._dict(active).get("workflow_id")
    if not workflow_id:
        return None, "no reviewed workflow"
    if not _served_path(board, task_id, workflow_id).exists():
        return None, "not yet activated and verified"
    record = _record(board, task_id, workflow_id)
    if record is None:
        return None, "its served-version record cannot be read"
    if record.get("fingerprint") is None or record["fingerprint"] != reviewed_fingerprint(active):
        return None, "the verified version is not the one the latest independent review passed"
    if record.get("state") != "verified":
        return None, "the last served check failed: " + "; ".join(record.get("problems") or ["no reason"])
    for check in (active.get("evidence_plan") or {}).get("live_checks", []):
        observed = declared_freshness(check, board.project_root, active.get("settings") or {})
        if observed is not None:
            saved = next((r for r in record.get("live_checks", []) if r.get("id") == check["id"]), None)
            observed = declared_freshness(check, board.project_root, active.get("settings") or {})
            if (not saved or saved.get("check_sha") != check["sha"]
                    or not freshness_matches(saved, observed)):
                return None, "declared live validation inputs changed or cannot be established"
    passed = {r.get("id") for r in record.get("live_checks") or [] if isinstance(r, dict) and r.get("state") == "passed"}
    owed = [cid for cid in live_due(active)["checks"] if cid not in passed]
    if owed:  # a proof recorded before these were due proves nothing about them
        return None, "its live checks have not passed on the served version: " + ", ".join(owed)
    return record, "verified"


def delivery_attempts(active: dict | None) -> int:
    """How many automatic activation and verification attempts this workflow's approval covers."""
    limits = te.store._dict(te.store._dict(active).get("settings")).get("unattended")
    return 1 + int(te.store._dict(limits).get("recovery_retries", 0))


def delivery_exhausted(board, task_id: int, active: dict | None) -> bool:
    """Whether automatic delivery of this reviewed checkout failed as often as its approval allows."""
    board = board.for_task(task_id)
    record = _record(board, task_id, te.store._dict(active).get("workflow_id") or "")
    return bool(record and (record.get("state") == "failed" or (record.get("state") == "verified"
                    and served_proof(board, task_id, active)[0] is None)) and record.get("fingerprint") is not None
                and record["fingerprint"] == reviewed_fingerprint(active)
                and int(record.get("attempts", 0)) >= delivery_attempts(active))


def release_hold(board, task_id: int, ticket: dict) -> str | None:
    """Why the final review of this task cannot be offered or approved yet, or None: its reviewed served UI
    result is not proved to be what the local runtime runs. The store's gates ask this; it reads only."""
    board = board.for_task(task_id)
    try:
        active = te.Ledger(board.workflow, task_id).load().get("active")
    except te.ExecutionError as exc:
        return f"its execution ledger cannot be read ({exc.message})"
    if not (isinstance(active, dict) and active.get("state") == "awaiting_gate"):
        return None
    if plan_outdated(active.get("evidence_plan") or {}, active.get("settings")):
        return outdated_plan_hold(task_id)
    if live_due(active)["uncollectable"]:
        return uncollectable_hold(active)
    if not served_needed(active, ticket):
        return None
    proof, why = served_proof(board, task_id, active)
    if proof is not None:
        return None
    if live_due(active)["checks"] and not delivery_exhausted(board, task_id, active):
        return ("the independent code review passed, but its validation is pending (" + why + "); Harmony activates "
                "the reviewed result locally once no worker holds the checkout and runs its live checks against it")
    if delivery_exhausted(board, task_id, active):
        return ("the reviewed UI result is not proved to run locally (" + why + "); automatic delivery stopped "
                "after its approved attempts: fix the local runtime, then choose Verify served version")
    return ("the reviewed UI result is not yet served and verified locally (" + why + "); Harmony activates and "
            "verifies it automatically once no worker holds the checkout")


def uncollectable_hold(active: dict) -> str:
    return ("the independent code review passed, but it named missing evidence that no deterministic check of the "
            "approved plan collects (" + describe_pending(live_due(active)["uncollectable"]) + "); no code writer "
            "runs for it: add a live check to execution.validation and approve the changed terms, or decide")


def _attempts_left(board, task_id: int, active: dict) -> int:
    """How many automatic delivery attempts of the reviewed checkout remain; 0 once verified."""
    prior = _record(board, task_id, active["workflow_id"])
    if not (prior and prior.get("fingerprint") is not None and prior["fingerprint"] == reviewed_fingerprint(active)):
        return delivery_attempts(active)
    if prior.get("state") == "verified" and served_proof(board, task_id, active)[0] is not None:
        return 0
    return max(0, delivery_attempts(active) - int(prior.get("attempts", 0)))


def deliver(board, task_id: int, *, now: str, free=lambda: True) -> dict | None:
    """The coordinator's automatic local delivery of one reviewed served UI result: the last record it made, or None
    when nothing was due or the checkout was not free.

    Holds the delivery lock (task_execution.delivery_lock, which every claim's admission checks and every worker waits
    for before a provider starts) and the checkout lock for the whole activation and verification, after `free()`
    said, under the board lock, that no worker or recorder holds the checkout: no new writer can start in between.
    Then, while the checkout is still the reviewed one, it runs the approved activation command (if any) and
    verify_served, and retries a failure by itself, with the recovery backoff, until it is verified or the approved
    attempts are spent; no further event or Run next is needed. A failure is recorded and never reads as a pass.
    """
    board = board.for_task(task_id)
    from harmony import orchestration_stop
    from harmony import project_settings
    if project_settings.managed_problem(board, task_id):
        return None
    queue_path = board.workflow / "execution-queue" / "queue.json"
    if orchestration_stop.requested(queue_path):
        return None
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active") if isinstance(ledger.get("active"), dict) else None
    if not active or active.get("state") != "awaiting_gate" or not served_needed(active, board.read_ticket(task_id)):
        return None
    graph, _ = te._load_graph(board, task_id)
    if not te.task_graph.review_passed(graph or {"nodes": []}):
        return None
    reviewed = reviewed_fingerprint(active)
    if reviewed is None or not _attempts_left(board, task_id, active) or live_due(active)["uncollectable"]:
        return None  # an uncollectable item waits for a human: activating could not supply it
    from harmony import task_branches  # noqa: PLC0415 - its checkout lock only when a delivery is due
    global _delivery_token, _delivery_workflow
    record, token = None, f"{os.getpid()}-{secrets.token_hex(8)}"
    with te.delivery_lock(board.workflow, owner=token) as held:
        if not held:
            return None  # another process is delivering; it hands the checkout on when it finishes
        with task_branches._checkout_lock(board):
            for attempt in range(_attempts_left(board, task_id, active)):
                if attempt:
                    te._backoff(attempt, queue_path)
                if orchestration_stop.requested(queue_path):
                    break
                if FINGERPRINT(Path(board.project_root)) != reviewed:
                    break  # another task's work is on the checkout; nothing is activated on unreviewed content
                with te.store._Lock(board.lock_path):  # claims are admitted under it: none slips past this check
                    if not free():
                        break
                argv = delivery(active).get("activate")
                _delivery_token, _delivery_workflow = token, Path(board.workflow)
                try:
                    activation = ACTIVATE(list(argv), Path(board.project_root)) if argv else None
                    record = verify_served(board, task_id, now=now, activation=activation)
                finally:
                    _delivery_token = _delivery_workflow = None
                if record["state"] == "verified":
                    break
    return record


def delivery_phase(board, task_id: int, active: dict | None, ticket: dict) -> tuple[str | None, str | None]:
    """Where this resting workflow's authorized local delivery stands: (None when none is needed, "pending",
    "verified", "exhausted" or "uncollectable"; why). Reads only: no git and no runtime."""
    if isinstance(active, dict) and active.get("state") == "awaiting_gate" and live_due(active)["uncollectable"]:
        return "uncollectable", uncollectable_hold(active)
    if not (isinstance(active, dict) and active.get("state") == "awaiting_gate" and served_needed(active, ticket)):
        return None, None
    proof, why = served_proof(board, task_id, active)
    if proof is not None:
        return "verified", why
    if delivery_exhausted(board, task_id, active):
        return "exhausted", why
    return "pending", why


def due_deliveries(board) -> list[int]:
    """Tasks resting at their final review whose served proof may still be attempted. Reads only."""
    due = []
    for path in sorted(Path(board.workflow, "executions").glob("*.json")):
        if not path.stem.isdigit():
            continue
        try:
            active = te.Ledger(board.workflow, int(path.stem)).load().get("active")
        except te.ExecutionError:
            continue
        if isinstance(active, dict) and active.get("state") == "awaiting_gate" and delivery(active):
            due.append(int(path.stem))
    return due


def awaiting_delivery(board, exclude: int | None = None) -> str | None:
    """Why another writer must wait: a task other than `exclude` has a reviewed served result whose local delivery is
    still due, and the checkout is still exactly what its review passed, so a new writer now would strand it. Reads
    only (git for the fingerprint, and only while such a delivery is due)."""
    fingerprints = {}
    from harmony import project_settings
    target = board.for_task(exclude).project_root.resolve() if exclude is not None else None
    for task_id in due_deliveries(board):
        if task_id == exclude:
            continue
        root = board.for_task(task_id).project_root
        if (target is not None and root.resolve() != target) or project_settings.managed_problem(board, task_id):
            continue
        try:
            active = te.Ledger(board.workflow, task_id).load().get("active")
            phase, _ = delivery_phase(board, task_id, active, board.read_ticket(task_id))
        except (te.ExecutionError, te.store.StoreError):
            continue
        reviewed = reviewed_fingerprint(active)
        if phase != "pending" or reviewed is None:
            continue
        graph, _ = te._load_graph(board, task_id)
        if not te.task_graph.review_passed(graph or {"nodes": []}):
            continue
        if root not in fingerprints:
            fingerprints[root] = FINGERPRINT(root)
        if fingerprints[root] == reviewed:
            return (f"Task #{task_id}'s reviewed result is being delivered locally first (activated and verified on "
                    "this checkout); the next task starts once that finishes")
    return None


def prompt_note(role: str, plan: dict | None, known: dict | None, project_root: Path,
                settings: dict | None = None) -> str:
    """What this phase needs to know about the evidence; empty without a plan. With `settings`, a pass counts as
    current only on the same runtime too (runtime_identity)."""
    if not plan:
        return ""
    live = [c for c in plan.get("live_checks") or [] if isinstance(c, dict)]
    live_note = ("\nAfter independent review, Harmony activates the reviewed checkout locally"
                 + (f" at {plan['delivery_url']}" if plan.get("delivery_url") else "")
                 + " and runs these live checks against it itself, read only (no phase can run them; their skip in a "
                 "source-suite run is expected and is not their result):\n"
                 + "\n".join(f"- {c['id']}" + (" (required)" if c.get("required") else "") for c in live) + "\n"
                 if live else "")
    unselected = plan.get("unselected") if isinstance(plan.get("unselected"), dict) else {}
    not_needed = "".join(f"- {c['command']}: {unselected[c['id']]}\n" for c in plan.get("checks") or []
                         if c["id"] in unselected)
    if role == "reviewer":
        runtime = RUNTIME(Path(project_root), settings) if settings is not None else None
        # A runtime that cannot be identified proves no earlier pass current.
        current = [] if settings is not None and runtime is None else \
            current_records(plan, known, FINGERPRINT(Path(project_root)), runtime, project_root=project_root, settings=settings)
        note = ("\nHarmony recorded these passing validation observations on this checkout. Mutable external state "
                "is not proven unchanged; historical measurements describe only their identified snapshot. Do not "
                "repeat them; rely on this evidence and review the change itself:\n"
                + "\n".join(f"- {r['command']}: {r['summary']} ({r['log']})"
                            + (f"; external policy: {r['freshness']['external']}; observed at {r.get('at')}"
                               if r.get("freshness") else "")
                            + ("; passed on an earlier checkout, and nothing changed since reaches what this suite's "
                               "tests name or read" if r.get("reused") else "")
                            + (f"; collected by Harmony at writing phase {r['coordinator_phase']}'s request"
                               if r.get("coordinator_phase") else "") for r in current) + "\n") \
            if current else ""
        if current:
            note += ("Run a validation suite yourself only to confirm a specific finding you cannot settle by "
                     "reading the change.\n")
        if not_needed:
            note += ("Harmony did not select these checks, because this change does not reach anything their tests "
                     "name or read (they are not missing evidence; why follows each):\n" + not_needed)
        if live:
            note += live_note + ("If a criterion is unmet only because such a live result does not exist yet, report "
                                 "it as a missing_evidence finding naming that check, not as a code finding.\n")
        return note
    def demands(check: dict) -> str:
        kinds = ["browser"] * bool(check["browser"]) + list(check.get("requires", ()))
        return f" ({', '.join(kinds)} checks must run, not skip)" if kinds else ""
    lines = [f"- {c['command']}" + demands(c) for c in plan["checks"]]
    focus = ("the suite that failed" if role == "correction" else "the one suite that covers the files you change")
    created = "".join(f"- {p['criterion']}: {', '.join(p['tests'])} ({p['check']})\n"
                      for p in plan.get("pending_tests") or [])
    created_note = ("The approved validation profile binds these proof tests, which do not exist yet: this "
                    "implementation must create each one, exactly so named, and it must pass in Harmony's run:\n"
                    + created if created else "")
    return ("\nHarmony runs these checks itself before independent review; a failure comes back to you as a "
            "correction:\n" + "\n".join(lines) + "\n"
            "They are the checks this change may need; Harmony runs only those your change can affect (or that carry "
            "a criterion's proof) and reuses current results. Do "
            f"not run the whole list yourself. If you need {focus}, request its exact listed command from the "
            "task checkout, with no wrapper, pipe or redirection. Harmony can record and reuse a check it runs at "
            "your request. Leave routine verification to Harmony.\n"
            + ("Visual criteria are proven by these browser checks and Harmony's desktop and narrow verification of "
               "the served result, not by other suites.\n" if plan.get("scope") == "ui" else "")
            + created_note + live_note)

"""Task 93's remaining workflow gaps, asserted through what the user sees and the existing public routes.

Production queue, worker, recorder, graph, ledger, store and page code; only the providers, the validation suites,
the checkout fingerprint and the local runtime (what it reports, serves and renders in Chrome) are simulated
(test_unattended_queue.Simulated and Smoothing below), so no model, real suite, browser or activation runs. The
content fingerprint itself is checked against a disposable real Git repository.

Already covered elsewhere and reused, not repeated here: reopened completed cycles (test_reopened_cycle), inline
decisions on an exhausted review's continuation offer (test_task_continuation), and no new approval for retries and
corrections inside one approved workflow (test_unattended_queue.Limits).
"""
import contextlib
import hashlib
import http.server
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

import test_task_lifecycle as tl
from test_task_kickoff import codex_events, claude_events, store, task_graph, te, todo_ticket, verdict
from test_task_branches import BRANCHED, BranchFixture, run_git
from test_unattended_queue import BROWSER_PROFILE, PASS, SKIPPED, Simulated

from harmony import cli, command_tee, context_budget, task_branches, task_evidence, task_queue

UI_CHANGE = {"title": "Tighten queue panel spacing", "scope": {"summary": "CSS-only spacing change to the queue panel"},
             "acceptance_criteria": ["The queue panel layout holds in the browser at desktop and narrow widths"]}
QUEUE_CHANGE = {"title": "Advance past parked tasks", "scope": {"summary": "Queue advancement rule in task_queue.py"},
                "acceptance_criteria": ["the queue advances past a parked task", "tests pass"]}
# Task 93's own shape: it names CSS and desktop/narrow as examples, but it changes queue and authorization behaviour.
MIXED_CHANGE = {"title": "Reliable unattended queued runs", "scope": {"summary": "Queue and authorization workflow"},
                "acceptance_criteria": ["A CSS change needs desktop/narrow verification; authorization changes "
                                        "warrant broader simulation checks"]}
LIBRARY_CHANGE = ["the guide is improved", "tests pass"]
REPEATED = "Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(
    {"verdict": "fail", "summary": "queue.py:42 still drops the parked entry"})
SERVED_PROOF = re.compile(r"served|running version|runtime|activat", re.I)
DELIVERY = {"url": "http://127.0.0.1:8765", "page": "#kanban"}
ACTIVATE = ["python3", "scripts/activate_runtime.py", "--reviewed"]


def argv_shown(argv: list[str]) -> str:
    """How the UI discloses a bound activation argv: JSON.stringify's form, so argument boundaries stay exact."""
    return json.dumps(argv, separators=(",", ":"), ensure_ascii=False)

REPO_ROOT = te.PACKAGE.parent


def activation_helper():
    """The approved activation helper itself (scripts/activate_runtime_candidate.py), not a stand-in."""
    import importlib.util  # noqa: PLC0415
    spec = importlib.util.spec_from_file_location("activate_runtime_candidate",
                                                  REPO_ROOT / "scripts" / "activate_runtime_candidate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def edit_event(path: str) -> dict:
    """A Claude phase's file edit, as its stream records it."""
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"edit-{path}", "name": "Edit",
                                                          "input": {"file_path": path}}]}}


def bash_events(tool_id: str, command: str, output: str, *, error: bool = False) -> list[dict]:
    """A Claude phase's shell command and its result, as its stream records them."""
    return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": "Bash",
                                                           "input": {"command": command}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                                      "content": output, "is_error": error}]}}]


REAL_RUNNER_LIVES = te.runner_lives


class Smoothing(Simulated):
    """Simulated: a local runtime that reports what it runs (/api/runtime), serves bytes and renders in Chrome."""
    ceiling = 3  # the approved project default for new work (Task 97 policy)
    delivery = DELIVERY
    BUDGET = {"max_minutes": 240}  # Task 97: three rounds are a trial within an approved budget

    def write(self, doc):
        # Historical intake examples name the real Harmony checkout. Their
        # execution belongs to this isolated fixture, including project lookup.
        doc = json.loads(json.dumps(doc).replace('/opt/harmony-fixture/project', str(self.repo)))
        super().write(doc)

    def configure(self, raw: dict, **kwargs) -> None:
        execution = raw.get("execution")
        if isinstance(execution, dict) and (execution.get("correction_ceiling") or 0) > te.HISTORICAL_DEFAULT_CEILING:
            raw = {**raw, "execution": {"budget": self.BUDGET, **execution}}
        super().configure(raw, **kwargs)

    def setUp(self) -> None:
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE, "delivery": self.delivery}})
        (self.repo / "app.css").write_text("a{}")
        self.changed = ["app.css", "tests/test_widget.py"]  # the reviewed branch's change from its base
        self.changes = {}  # a task's own change, where it differs (a library change touches no served file)
        self.project = str(self.repo.resolve())  # the project the runtime reports serving
        self.runtime, self.served, self.activations, self.fetched = {}, {}, [], []
        self.browser = {"available": True, "desktop": True, "narrow": True}
        self.run_old()
        for name, value in (("FETCH", self.fetch), ("BROWSER", self.render), ("ACTIVATE", self.activate),
                            ("CHANGED", lambda board, task_id: self.changes.get(task_id, self.changed))):
            patcher = mock.patch.object(task_evidence, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def requests(self, task_id: int) -> int:
        """Execution approval prompts; the explicit final-review gate is not a routine prompt."""
        return sum(r.get("action") == "task_execute" for r in self.ticket(task_id).get("approval_requests") or [])

    def corrections(self, calls: list[dict]) -> int:
        return [c["role"] for c in calls].count("correction")

    # -- the simulated local runtime ------------------------------------------------------------

    def run_old(self) -> None:
        """The runtime runs and serves an earlier app.css, not the reviewed one."""
        self.runtime = {"app.css": sha(b"old")}
        self.served = {"/app.css": b"old"}

    def run_checkout(self) -> None:
        """What a successful activation leaves: the runtime runs and serves the checkout's app.css."""
        data = (self.repo / "app.css").read_bytes()
        self.runtime = {"app.css": sha(data)}
        self.served = {"/app.css": data}

    def fetch(self, url: str) -> bytes:
        path = urlparse(url).path
        self.fetched.append(path)
        if path == task_evidence.RUNTIME_PATH:
            return json.dumps({"kind": task_evidence.RUNTIME_KIND, "project": self.project, "root": "/runtime",
                               "files": self.runtime,
                               "served": {p: p.lstrip("/") for p in self.served}}).encode()
        return self.served[path]

    def render(self, url: str, page: str, directory: Path) -> dict:
        if not self.browser["available"]:
            return {"available": False, "why": "Chrome could not start", "widths": {}}
        directory.mkdir(parents=True, exist_ok=True)
        widths = {}
        for width in ("desktop", "narrow"):
            shot = directory / f"{width}.png"
            if self.browser[width]:
                shot.write_bytes(b"\x89PNG")
            widths[width] = {"ok": self.browser[width], "screenshot": str(shot) if self.browser[width] else None,
                             "detail": "rendered" if self.browser[width] else "content overflows the 390px width"}
        return {"available": True, "why": None, "widths": widths}

    def activate(self, argv: list[str], root: Path) -> dict:
        self.activations.append(list(argv))
        self.run_checkout()
        return {"exit_code": 0, "output": "activated"}

    def final_review(self, task_id: int = 5) -> dict | None:
        return self.board()[task_id]["final_review"]

    def served_record(self, task_id: int = 5) -> dict:
        return json.loads((self.workflow / "executions" / str(task_id) / f"{task_id}-w1.served.json").read_text())


@unittest.skipUnless(tl.JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class SmoothingPage(Smoothing):
    page = tl.LifecyclePage.page
    real = tl.LifecyclePage.real


class ProportionalProfile(Smoothing):
    def test_a_ui_change_and_a_queue_change_disclose_task_appropriate_checks_before_approval(self):
        offers = {}
        for task_id, ticket in ((5, UI_CHANGE), (6, QUEUE_CHANGE)):
            self.write(todo_ticket(task_id, granted=False, **ticket))
            offers[task_id] = self.add(task_id)[1]["approval"]["approval_request"]["execution_offer"]
        for offer in offers.values():
            self.assertTrue(offer["validation"]["commands"])
            self.assertEqual(offer["unattended"], self.limits)
        ui, backend = (json.dumps(offers[i]["validation"]).lower() for i in (5, 6))
        self.assertNotEqual(ui, backend, "a CSS change and a queue change disclose the identical validation profile")
        for width in ("desktop", "narrow"):
            self.assertIn(width, ui, f"the UI change's offer does not disclose {width} verification")
            self.assertNotIn(width, backend)
        # The UI offer discloses the local delivery its approval covers; the queue change needs none.
        self.assertIn("127.0.0.1:8765", offers[5]["validation"]["scope"]["delivery"])
        self.assertNotIn("delivery", offers[6]["validation"]["scope"])

    def test_a_ui_change_runs_and_may_run_only_the_suites_the_profile_marks_for_ui(self):
        for name in ("test_widget.py", "test_queue.py", "test_auth.py"):
            (self.repo / "tests" / name).write_text("# uses the jsdom browser_harness\n")
        profile = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py", "ui": True},
                                   {"directory": "tests", "pattern": "test_queue.py"},
                                   {"directory": "tests", "pattern": "test_auth.py"}],
                   "jsdom_path": "/abs/node_modules"}
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": profile, "delivery": self.delivery}})
        offers = {}
        for task_id, ticket in ((5, UI_CHANGE), (6, QUEUE_CHANGE), (7, MIXED_CHANGE)):
            self.write(todo_ticket(task_id, granted=False, **ticket))
            offers[task_id] = self.add(task_id)[1]["approval"]["approval_request"]["execution_offer"]
        everything = [te.validation_command(s) for s in profile["test_suites"]]
        widget = everything[:1]
        self.assertEqual(offers[5]["validation"]["commands"], widget)
        self.assertEqual(offers[6]["validation"]["commands"], everything)
        self.assertEqual(offers[7]["validation"]["commands"], everything)  # a UI word alone never narrows
        # What the writer's invocation may run is the same narrowed set, not a description of it.
        self.assertIn(widget[0], offers[5]["permissions"]["writer"])
        for command in everything[1:]:
            self.assertNotIn(command, offers[5]["permissions"]["writer"])
            self.assertIn(command, offers[6]["permissions"]["writer"])

        for task_id in (5, 6):
            self.decide_approval(task_id, self.ticket(task_id)["approval_requests"][-1])
        self.chain()
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertEqual({run["command"] for run in self.suite_runs}, set(widget))  # what actually ran

    def test_a_profile_without_ui_marks_keeps_its_approved_shape_and_digest(self):
        config = self.httpd.execution_config()
        settings, problems = te.effective_settings(config, todo_ticket(5, **UI_CHANGE))
        self.assertEqual(problems, [])
        self.assertEqual(settings["validation"], config["validation"])  # existing approvals stay bound as they were
        self.assertEqual(te.validation_scope(todo_ticket(5, **MIXED_CHANGE))["kind"], "behaviour")
        with self.assertRaises(te.ExecutionError):
            te.validation_shape({"test_suites": [{"directory": "tests", "pattern": "test_a.py", "ui": "yes"}]})


class NoRepeatedFindingLoop(Smoothing):
    def test_an_unchanged_finding_is_diagnosed_instead_of_spending_every_correction(self):
        self.queued(5, 6, acceptance_criteria=LIBRARY_CHANGE)

        def reply(n, spec):
            return (codex_events(REPEATED), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        invoke, calls = self.genuine(reply)
        before = self.requests(5)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.assertIn(state, ("review_failed", "stopped"))
        self.assertEqual(self.requests(5), before)  # no routine prompt while it corrects
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])  # independent work still proceeds
        self.assertEqual(self.corrections(calls), 1, "corrections kept repeating an unchanged finding")
        self.assertRegex(self.queue()["parked"][0]["reason"], re.compile(r"repeat|unchanged", re.I))


class FinalReviewReadiness(Smoothing):
    def test_a_usable_result_needs_local_runtime_proof_before_it_is_ready_for_final_review(self):
        self.queued(5, **UI_CHANGE)
        self.queued(6, acceptance_criteria=LIBRARY_CHANGE)
        self.changes[6] = ["docs/guide.md"]
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.chain()
        self.tree = "tree-6"
        self.assertEqual(self.run_to_end(6), "awaiting_gate")
        self.chain()
        # A library change with passing checks and review is ready, and final gates stay explicit.
        self.assertEqual(self.result(6)["status"], "ready_for_review")
        for task_id in (5, 6):
            self.assertEqual(task_graph.node(self.graph(task_id), "release")["state"], "pending")
        self.assertEqual(self.queue()["results"]["counts"]["completed"], 0)
        # A served UI change is not offered for final review on tests and review alone.
        ui = self.result(5)
        self.assertNotEqual(ui["status"], "ready_for_review",
                            "a UI result is ready for final review without proof of the served version")
        self.assertRegex(ui["decision"] or "", SERVED_PROOF)


class FinalReviewBinding(Smoothing):
    """Task 93's completion 8->9: a notes edit re-issued an identical final review. Bookkeeping keeps the offer; a real
    change still makes it stale and is offered afresh."""
    delivery = None

    def offers(self, state="pending") -> list[dict]:
        return [r for r in self.ticket(5)["approval_requests"]
                if r["action"] == "workflow_complete" and r["state"] == state]

    def edit(self, **fields) -> None:
        status, body = self.call("PATCH", "/api/tasks/5", {**fields, "expected_revision": self.rev(5)})
        self.assertEqual(status, 200, body)
        self.board()  # the poll that would re-offer a stale final review

    def rev(self, task_id: int) -> int:
        return self.ticket(task_id)["board"]["revision"]

    def test_notes_and_next_action_keep_the_final_review_and_a_real_change_makes_it_stale(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE}})
        self.queued(5, acceptance_criteria=LIBRARY_CHANGE)
        self.changes[5] = ["docs/guide.md"]
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.board()
        [offer] = self.offers()
        self.edit(notes="checked the guide by hand", next_action="Decide the final review")  # Task 93's revision 46
        self.edit(stage="In Progress", next_action="Finish the closeout")  # and its revision 49
        self.assertEqual([r["id"] for r in self.offers()], [offer["id"]])  # the same offer, not a regenerated one
        self.assertEqual(self.offers("superseded"), [])
        self.assertEqual((self.final_review()["state"], self.final_review()["request_id"]), ("pending", offer["id"]))
        before = self.requests(5)
        status, body = self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=offer["id"], action="workflow_complete", gate_id=offer["gate_id"],
            binding=offer["binding_token"], decision="approve"))
        self.assertEqual((status, body["request"]["state"]), (200, "approved"), body)
        self.assertEqual(self.requests(5), before)  # no execution prompt was added along the way

    def test_a_real_change_still_makes_the_final_review_stale(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE}})
        self.queued(5, acceptance_criteria=LIBRARY_CHANGE)
        self.changes[5] = ["docs/guide.md"]
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.board()
        [offer] = self.offers()
        self.edit(title="Reliable unattended queued runs, renamed")
        status, body = self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=offer["id"], action="workflow_complete", gate_id=offer["gate_id"],
            binding=offer["binding_token"], decision="approve"))
        self.assertEqual(status, 409, body)  # stale, and already superseded by the poll's fresh offer
        self.assertEqual([r["id"] for r in self.offers("superseded")], [offer["id"]])
        [fresh] = self.offers()
        self.assertNotEqual(fresh["binding"]["ticket_sha"], offer["binding"]["ticket_sha"])
        self.assertNotEqual(task_graph.node(self.graph(5), "release")["state"], "completed")


class QueueDecisionsInPlace(SmoothingPage):
    def test_a_queued_task_awaiting_approval_is_approved_beside_its_reason(self):
        self.write(todo_ticket(5, granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        queue = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["queue"]
        self.assertEqual([i["id"] for i in queue["items"]], ["5"])
        self.assertIn("awaiting approval", queue["text"])
        self.assertIsNone(self.ledger(5)["active"])  # rendering it starts nothing
        self.assertNotIn("Inspect", self.result(5)["decision"] or "")
        self.assertIn("Approve execution", queue["text"], "the queue offers no execution approval")
        self.assertIn("Request changes", queue["shown"])
        self.assertIn("Defer", queue["shown"])  # all current bound decisions stay available
        shots = self.page("#kanban", self.real(), [
            {"click": '#exec-queue-list [data-id="5"] button[data-decision="approve"]'}, {"snapshot": "after"}])
        posted = [r for r in shots["after"]["requests"] if r["path"] == "/api/tasks/5/approval/decide"]
        self.assertEqual([(p["body"]["request_id"], p["body"]["binding"]) for p in posted],
                         [(request["id"], request["binding_token"])])

    def delivery_shown(self, hash_: str) -> str:
        shot = self.page(hash_, self.real(), [
            {"eval": "document.querySelectorAll('#exec-queue-list details, #inspect-body details').forEach(d => d.open = true)"},
            {"snapshot": "s"}])["s"]
        return shot["queue"]["shown"] if hash_ == "#kanban" else shot["visibleReport"]

    def test_the_bound_local_delivery_terms_are_shown_before_execution_approval(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE, "delivery": {**DELIVERY, "activate": ACTIVATE}}})
        self.write(todo_ticket(5, granted=False, **UI_CHANGE))
        request = self.add(5)[1]["approval"]["approval_request"]
        offer = request["execution_offer"]
        attempts = task_evidence.delivery_attempts({"settings": offer})  # what the run itself will allow
        self.assertEqual(attempts, 3)
        # The live configuration changes after the offer: the decision still shows only what it binds.
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling,
                                      "unattended": {"validation_retries": 0, "recovery_retries": 0},
                                      "validation": BROWSER_PROFILE,
                                      "delivery": {"url": "http://127.0.0.1:9999", "activate": ["sh", "other"]}}})
        # Current queue approvals share the full approval renderer with Inspect.
        # Inspect every bound term and ensure the changed live configuration leaks none.
        queue = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["queue"]
        self.assertIn("Local delivery", queue["shown"])
        self.assertIn(argv_shown(ACTIVATE), queue["text"])
        for unbound in ("9999", argv_shown(["sh", "other"]), "at most 1 attempt"):
            self.assertNotIn(unbound, queue["text"])
        for hash_ in ("#kanban", "#inspect/5"):
            shown = self.delivery_shown(hash_)
            self.assertIn("target http://127.0.0.1:8765#kanban", shown, hash_)
            self.assertIn(argv_shown(ACTIVATE), shown)
            self.assertIn(f"at most {attempts} attempts", shown, hash_)
            for unbound in ("9999", argv_shown(["sh", "other"]), "at most 1 attempt"):
                self.assertNotIn(unbound, shown, hash_)
        self.assertIsNone(self.ledger(5)["active"])  # showing the terms starts nothing
        # One decision, bound exactly as offered: no second approval or confirmation step.
        for hash_, selector in (("#kanban", '#exec-queue-list [data-id="5"] button[data-decision="approve"]'),
                                ("#inspect/5", f'#inspect-body [data-request="{request["id"]}"] '
                                               'button[data-decision="approve"]')):
            shots = self.page(hash_, self.real(), [{"click": selector}, {"snapshot": "after"}])
            posted = [r for r in shots["after"]["requests"] if r["path"] == "/api/tasks/5/approval/decide"]
            self.assertEqual([(p["body"]["request_id"], p["body"]["binding"]) for p in posted],
                             [(request["id"], request["binding_token"])], hash_)

    def test_each_bound_activation_argv_is_shown_exactly_with_its_argument_boundaries(self):
        argvs = {5: ["tool", "a b"], 6: ["tool", "a", "b"],
                 7: [sys.executable, "-B", "-c", 'import sys\nprint("served  ok", sys.argv[1:])', "it's", " -x "]}
        requests = {}
        for task_id, argv in argvs.items():  # each offer binds the configuration live when it was made
            self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                          "validation": BROWSER_PROFILE, "delivery": {**DELIVERY, "activate": argv}}})
            self.write(todo_ticket(task_id, granted=False, **UI_CHANGE))
            requests[task_id] = self.add(task_id)[1]["approval"]["approval_request"]
            self.assertEqual(requests[task_id]["execution_offer"]["delivery"]["activate"], argv)
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE,
                                      "delivery": {**DELIVERY, "activate": ["sh", "unbound"]}}})
        self.assertNotEqual(argv_shown(argvs[5]), argv_shown(argvs[6]))  # the joined forms were identical
        queue = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertEqual(queue["deliveryActivate"]["queue"], [argv_shown(argv) for argv in argvs.values()])
        self.assertNotIn("unbound", queue["queue"]["text"])
        for task_id, argv in argvs.items():
            shot = self.page(f"#inspect/{task_id}", self.real(), [{"snapshot": "s"}])["s"]
            self.assertEqual(shot["deliveryActivate"]["inspect"], [argv_shown(argv)], task_id)
            self.assertEqual(json.loads(shot["deliveryActivate"]["inspect"][0]), argv, task_id)  # newline, quotes, spaces
        self.assertIsNone(self.ledger(7)["active"])  # showing the terms starts nothing
        # Still one decision in place, bound exactly as offered.
        for hash_, selector in (("#kanban", '#exec-queue-list [data-id="7"] button[data-decision="approve"]'),
                                ("#inspect/7", f'#inspect-body [data-request="{requests[7]["id"]}"] '
                                               'button[data-decision="approve"]')):
            shots = self.page(hash_, self.real(), [{"click": selector}, {"snapshot": "after"}])
            posted = [r for r in shots["after"]["requests"] if r["path"] == "/api/tasks/7/approval/decide"]
            self.assertEqual([(p["body"]["request_id"], p["body"]["binding"]) for p in posted],
                             [(requests[7]["id"], requests[7]["binding_token"])], hash_)

    def test_a_delivery_without_activation_or_retries_says_so_and_no_delivery_shows_none(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling,
                                      "validation": BROWSER_PROFILE, "delivery": DELIVERY}})
        self.write(todo_ticket(5, granted=False, **UI_CHANGE))
        self.add(5)
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE}})
        self.write(todo_ticket(6, granted=False, **QUEUE_CHANGE))
        self.assertNotIn("delivery", self.add(6)[1]["approval"]["approval_request"]["execution_offer"])
        for hash_ in ("#kanban", "#inspect/5"):
            shown = self.delivery_shown(hash_)
            self.assertIn("no activation command", shown, hash_)
            self.assertIn("at most 1 attempt.", shown, hash_)
        none = self.page("#inspect/5", self.real(), [{"snapshot": "s"}])["s"]["deliveryActivate"]["inspect"]
        self.assertEqual(len(none), 1)
        self.assertTrue(none[0].startswith("none (no activation command"), none)
        # An offer without local delivery (older offers included) discloses none and still decides in place.
        self.assertNotIn("Local delivery", self.delivery_shown("#inspect/6"))
        queue = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["queue"]
        self.assertEqual(queue["text"].count("Local delivery"), 1)  # task 5's only, under Exact delivery terms
        self.assertEqual(queue["shown"].count("Local delivery"), 1)
        self.assertNotIn("Approving also covers local delivery", queue["text"])
        self.page("#kanban", self.real(), [{"eval": "if(document.querySelectorAll('#exec-queue-list button[data-decision=approve]').length!==2) throw Error('one bound approval control per task required')"}])

    def test_a_recovery_limit_stop_offers_its_next_step_beside_its_reason(self):
        self.queued(5, 6, acceptance_criteria=LIBRARY_CHANGE)

        def reply(n, spec):
            return claude_events("boom", subtype="error_during_execution"), 1
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.assertEqual((state, len(calls)), ("failed", 3))  # bounded: the first run and its two retries
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        parked = self.page("#inspect/5", self.real(), [{"snapshot": "s"}])["s"]["visibleReport"]
        self.assertIn("Recovery limit reached", parked)
        self.assertNotIn("move the card to To Do", parked)
        shots = self.page("#inspect/5", self.real(), [
            {"click": '#inspect-body .outcome-recovery button'}, {"snapshot": "after"}])
        self.assertTrue([r for r in shots["after"]["requests"] if "/5/" in r["path"]
                         or (r["body"] or {}).get("task_id") == 5])

    def test_a_stopped_delivery_offers_verify_served_version_beside_its_findings(self):
        self.queued(5, **UI_CHANGE)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        for _ in range(4):
            self.chain()
        review = self.final_review()
        self.assertTrue(review["verify_served"])
        self.assertFalse(review["can_offer"])
        responses = self.real()
        responses["/api/tasks/5/served/verify"] = {"body": {"ok": True, "served": self.served_record()}}
        shots = self.page("#inspect/5", responses, [{"snapshot": "before"}, {"click": "#decision-5 .verify-served"},
                                                    {"snapshot": "after"}])
        text = json.dumps(shots["before"]["inspect"])
        self.assertIn("Verify served version", text)
        self.assertIn("other bytes", text)  # the actual finding, where the decision is made
        posted = [r for r in shots["after"]["requests"] if r["path"] == "/api/tasks/5/served/verify"]
        self.assertEqual([(p["method"], p["body"]) for p in posted], [("POST", {})])
        self.assertIn("Served version not verified", json.dumps(shots["after"]["inspect"]))


class MixedQueue(Smoothing):
    delivery = {**DELIVERY, "activate": ACTIVATE}

    def test_a_controlled_mixed_queue_recovers_advances_and_presents_only_usable_results(self):
        self.queued(5, **UI_CHANGE)  # a small UI change whose browser evidence is missing at first
        self.queued(6, 7, 8, 9, acceptance_criteria=LIBRARY_CHANGE)
        self.changes.update({t: ["docs/guide.md"] for t in (6, 7, 8, 9)})
        blocked = self.ticket(7)
        blocked["blocker"] = {"reason": "Dependency is incomplete", "human_action": "Complete the dependency first"}
        self.write(blocked)
        prompts = {task_id: self.requests(task_id) for task_id in (5, 6, 7, 8, 9)}

        self.suite_outputs = [SKIPPED]
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertEqual(self.ledger(5)["active"]["recovery"]["validation_retries"], 1)
        # Not ready before its local delivery; the worker's exit activates and verifies it, then 6 starts.
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(self.activations, [ACTIVATE])
        self.assertEqual(self.result(5)["status"], "ready_for_review")

        self.tree = "tree-6"  # the reviewer repeats one finding on a checkout corrections do not change
        roles = []

        def repeated(n, spec):
            roles.append(spec["role"])
            return (codex_events(REPEATED), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        self.assertIn(self.run_to_end(6, repeated), ("review_failed", "stopped"))
        self.assertEqual(self.chain()["dispatched"], [(8, "8-w1")])  # 7, blocked in the middle, is parked
        self.assertEqual(self.ticket(7)["blocker"], blocked["blocker"])

        self.tree = "tree-8"  # the worker is lost after implementing; the same workflow resumes once
        self.assertEqual(len(self.lose_worker(8, 1)), 1)
        self.assertEqual(self.chain()["dispatched"], [(8, "8-w1")])
        self.assertEqual(self.run_to_end(8), "awaiting_gate")
        self.assertEqual(self.chain()["dispatched"], [(9, "9-w1")])

        self.tree = "tree-9"
        self.assertEqual(self.run_to_end(9), "awaiting_gate")
        for _ in range(3):
            self.assertEqual(self.chain()["dispatched"], [])
            self.board()

        # Safe advancement, preserved history, no duplicate launch or activation and no routine prompt anywhere.
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1", "6-w1", "8-w1", "8-w1", "9-w1"])
        self.assertEqual(self.activations, [ACTIVATE])  # only the UI change, once, never over another's checkout
        self.assertEqual({t: self.requests(t) for t in prompts}, prompts)
        self.assertEqual(self.result(8)["recovery"]["recovery_retries"], 1)
        self.assertEqual({d["task_id"]: d["decision"] for d in self.queue()["results"]["decisions"]}[7],
                         "Complete the dependency first")
        for task_id in (5, 8, 9):
            self.assertEqual(self.result(task_id)["status"], "ready_for_review")
        self.assertIn(self.served_record(5)["runtime_version"], self.result(5)["decision"])
        self.assertEqual(self.queue()["results"]["counts"]["completed"], 0)  # final acceptance stays explicit
        for task_id in (5, 8, 9):
            self.assertEqual(task_graph.node(self.graph(task_id), "release")["state"], "pending")
        self.assertEqual(roles.count("correction"), 1, "corrections kept repeating an unchanged finding")


class RepeatedFindingDecision(Smoothing):
    def run_reviewed(self, correction=None) -> tuple[str, list[dict]]:
        self.queued(5, 6, acceptance_criteria=LIBRARY_CHANGE)

        def reply(n, spec):
            if spec["role"] == "correction" and correction:
                correction()
            return (codex_events(REPEATED), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.chain()
        return state, calls

    def test_a_diagnosed_repeat_shows_its_finding_and_offers_the_bounded_continuation(self):
        jsdom = self.repo / "node_modules"  # a continuation offer requires an existing jsdom install
        (jsdom / "jsdom").mkdir(parents=True)
        (jsdom / "jsdom" / "package.json").write_text("{}")
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}],
                                                     "jsdom_path": str(jsdom)}}})
        state, calls = self.run_reviewed()
        self.assertEqual((state, self.corrections(calls)), ("review_failed", 1))
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REPEAT_BLOCKED)
        events = self.ledger(5)["history"][-1]["recovery"]["events"]
        self.assertEqual([e["kind"] for e in events], [te.NO_PROGRESS])
        outcome = self.queue()["parked"][0]["outcome"]
        self.assertEqual(outcome["label"], "review failed (an unchanged finding repeated)")
        self.assertNotIn("ceiling", outcome["label"])
        self.assertIn("queue.py:42", outcome["findings"]["outstanding"][0]["summary"])
        self.assertEqual(outcome["offer"]["state"], "can_prepare", outcome["offer"].get("reason"))
        status, body = self.call("POST", "/api/tasks/5/continuation/prepare",
                                 {"expected_revision": outcome["offer"]["expected_revision"]})
        self.assertEqual((status, body["outcome"]), (200, "awaiting_approval"))
        self.assertIsNone(self.ledger(5)["active"])  # preparing starts nothing

    def test_a_correction_that_changes_the_checkout_gets_one_diagnosis_then_stops_on_the_same_finding(self):
        # Task 113: changing code without changing the finding is not progress. The repeat gets one targeted
        # diagnosis; when the correction it guided still leaves the finding, the rest of the rounds are not spent
        # recycling correction and review, and the finding is surfaced as the blocker.
        trees = iter(["tree-2", "tree-3", "tree-4"])

        def change():
            self.tree = next(trees)
        state, calls = self.run_reviewed(change)
        self.assertEqual((state, self.corrections(calls)), ("review_failed", 2))
        self.assertLess(self.corrections(calls), self.ceiling)
        self.assertIn("Targeted diagnosis", [c for c in calls if c["role"] == "correction"][1]["prompt"])
        self.assertEqual(self.ticket(5)["blocker"]["reason"], te.REPEAT_BLOCKED)
        row = self.ledger(5)["history"][-1]
        self.assertTrue(te.no_progress(row))
        events = row["recovery"]["events"]
        self.assertEqual([e["kind"] for e in events], [te.DIAGNOSIS, te.NO_PROGRESS])
        self.assertIn("review-3 still reports the finding Harmony diagnosed at review-2", events[-1]["reason"])
        self.assertIn("queue.py:42 still drops the parked entry", events[-1]["reason"])


class ServedVersion(Smoothing):
    def reviewed(self) -> None:
        self.queued(5, **UI_CHANGE)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")

    def verify(self) -> dict:
        return task_evidence.verify_served(self.board_obj(), 5, now="now")

    def test_final_review_cannot_be_offered_requested_or_approved_before_the_served_proof(self):
        self.reviewed()
        board = self.board_obj()
        review = self.final_review()
        self.assertEqual((review["state"], review["can_offer"], review["verify_served"]), ("unmet", False, True))
        self.assertRegex(review["next_action"], SERVED_PROOF)
        status, _ = self.call("POST", "/api/tasks/5/approval/final-review", {})
        self.assertEqual(status, 409)
        with self.assertRaises(te.store.StoreError):
            board.request_approval(5, action="workflow_complete", summary="done", actor="t", now="now", via="test")
        # A request offered before the hold applied is no longer decidable while it holds.
        with mock.patch.object(task_evidence, "release_hold", lambda *a: None):
            request = board.request_approval(5, action="workflow_complete", summary="done", actor="t", now="now",
                                             via="test")["request"]
        self.assertEqual(self.final_review()["state"], "unmet")
        with self.assertRaises(te.store.StoreError) as refused:
            board.decide(5, request_id=request["id"], action="workflow_complete", gate=request["gate_id"],
                         binding=request["binding_token"], decision="approve", actor="t", now="now", via="test")
        self.assertIn("not yet served", refused.exception.message)
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")
        self.assertNotEqual(self.ticket(5)["status"], "DONE")

        self.run_checkout()
        self.assertEqual(self.verify()["state"], "verified")
        self.assertIsNone(board.release_hold(5, self.ticket(5)))
        # Verification moved the card out of local delivery, so that early request is stale; the final review is
        # offered afresh, and only a human decides it.
        with self.assertRaises(te.store.StoreError):
            board.decide(5, request_id=request["id"], action="workflow_complete", gate=request["gate_id"],
                         binding=request["binding_token"], decision="approve", actor="t", now="now", via="test")
        review = self.final_review()
        self.assertEqual((review["state"], review["verify_served"]), ("pending", False))
        request = next(r for r in self.ticket(5)["approval_requests"] if r["id"] == review["request_id"])
        self.assertEqual(request["state"], "pending")
        approved = board.decide(5, request_id=request["id"], action="workflow_complete", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="t", now="now", via="test")
        self.assertEqual(approved["request"]["state"], "approved")  # the human's explicit final decision

    def test_the_proof_binds_the_reviewed_checkout_and_what_the_runtime_itself_runs_and_serves(self):
        self.reviewed()
        self.run_checkout()
        self.tree = "tree-2"  # a checkout no review passed
        self.assertIn("not the one the independent review passed", " ".join(self.verify()["problems"]))
        self.tree = "tree-1"
        self.served["/app.css"] = b"other"  # it reports the reviewed bytes but serves others
        self.assertIn("/app.css serves other bytes", " ".join(self.verify()["problems"]))
        self.run_checkout()
        self.runtime["app.css"] = sha(b"stale")  # it serves the reviewed bytes but runs others
        self.assertIn("runs other bytes of app.css", " ".join(self.verify()["problems"]))
        self.run_checkout()
        (self.repo / "other.css").write_text("b{}")
        self.runtime, self.served = {"other.css": sha(b"b{}")}, {"/other.css": b"b{}"}  # only an unrelated file
        problems = " ".join(self.verify()["problems"])
        self.assertIn("app.css is part of the reviewed change but the runtime does not serve it", problems)
        self.run_checkout()
        self.changed = None  # no recorded branch base: nothing can say what was reviewed
        self.assertIn("cannot be determined", " ".join(self.verify()["problems"]))
        self.changed = ["app.css"]
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")

        self.browser["narrow"] = False  # a real rendering, not a label, decides each width
        self.assertEqual(self.verify()["problems"], ["narrow: content overflows the 390px width"])
        self.browser.update(narrow=True, available=False)
        self.assertIn("did not run", " ".join(self.verify()["problems"]))  # a skip is never a pass
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")

        self.browser["available"] = True
        record = self.verify()
        self.assertEqual((record["state"], record["problems"]), ("verified", []))
        self.assertEqual(record["runtime_version"], hashlib.sha256(json.dumps(
            self.runtime, sort_keys=True).encode()).hexdigest()[:16])  # measured, never a caller's label
        self.assertEqual([r["path"] for r in record["files"]], ["app.css"])
        for width in ("desktop", "narrow"):
            self.assertTrue(Path(record["browser"][width]["screenshot"]).is_file())
        result = self.result(5)
        self.assertEqual(result["status"], "ready_for_review")
        self.assertIn(record["runtime_version"], result["decision"])
        self.tree = "tree-2"  # independent work may take the checkout; the proof stays bound to what was reviewed
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")  # final review stays explicit

    def test_automatic_delivery_is_bounded_explains_itself_and_never_runs_over_another_checkout(self):
        self.reviewed()
        notices = self.call("GET", "/api/queue/notices")[1]
        self.assertEqual([n for n in notices["notices"] if n["task_id"] == 5], [])  # nothing for a human yet
        for _ in range(5):
            self.chain()
        record = self.served_record()
        self.assertEqual((record["state"], record["attempts"]), ("failed", 3))  # 1 + its recovery retries, no more
        result = self.result(5)
        self.assertEqual(result["status"], "needs_decision")
        self.assertIn("runs other bytes of app.css", result["reason"])  # the actual finding, not a generic stop
        self.assertIn("Verify served version", result["decision"])
        notices = self.call("GET", "/api/queue/notices")[1]
        self.assertEqual(len([n for n in notices["notices"] if n["task_id"] == 5]), 1)

        self.run_checkout()  # the human fixed the runtime: Verify served version on the card
        status, body = self.call("POST", "/api/tasks/5/served/verify", {})
        self.assertEqual((status, body["served"]["state"]), (200, "verified"))
        self.assertEqual(self.result(5)["status"], "ready_for_review")

    def test_activation_waits_for_a_free_reviewed_checkout(self):
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE, "delivery": {**DELIVERY, "activate": ACTIVATE}}})
        self.reviewed()
        self.tree = "tree-2"  # another task's work is on the checkout: nothing is activated over it
        self.chain()
        self.assertEqual(self.activations, [])
        self.tree = "tree-1"
        with mock.patch("harmony.task_queue.slot_problem", lambda *a, **k: "Task #6 is running"):
            self.chain()
        self.assertEqual(self.activations, [])  # never while a worker or recorder holds it
        self.chain()
        self.assertEqual(self.activations, [ACTIVATE])
        self.assertEqual(self.served_record()["state"], "verified")
        self.chain()
        self.assertEqual(self.activations, [ACTIVATE])  # a verified proof is not activated again

    def test_the_command_line_verifies_without_trusting_any_label(self):
        self.reviewed()

        def nlh() -> tuple[int, dict]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["--project", str(self.repo), "task", "served", "--task-id", "5", "--json"])
            return code, json.loads(out.getvalue())
        code, body = nlh()
        self.assertEqual((code, body["served"]["state"]), (3, "failed"))  # a failed check never exits as a pass
        self.run_checkout()
        code, body = nlh()
        self.assertEqual((code, body["served"]["state"], body["served"]["workflow_id"]), (0, "verified", "5-w1"))
        self.assertEqual(self.result(5)["status"], "ready_for_review")

    def test_no_proof_is_recorded_before_an_independent_review_passed_or_without_approved_delivery(self):
        self.queued(5, **UI_CHANGE)
        with self.assertRaises(te.ExecutionError):
            self.verify()
        self.assertEqual(self.fetched, [])  # nothing was asked of the runtime

    def test_a_ui_change_without_local_delivery_stops_before_any_model_or_correction(self):
        # Its desktop and narrow proof could never exist: validation recovery escalates, no round is spent on it.
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": BROWSER_PROFILE}})
        self.queued(5, **UI_CHANGE)
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual((state, calls, self.suite_runs), ("stopped", [], []))
        self.assertEqual((self.activations, self.fetched), ([], []))
        recovery = self.ledger(5)["active"]["recovery"]
        self.assertEqual(recovery["events"][-1]["kind"], "escalation")
        self.assertIn("desktop and narrow browser verification", recovery["events"][-1]["reason"])
        with self.assertRaises(te.ExecutionError):
            self.verify()


class RuntimeReport(Smoothing):
    def test_the_companion_reports_the_code_it_loaded_and_the_files_it_serves(self):
        status, report = self.call("GET", task_evidence.RUNTIME_PATH)
        self.assertEqual((status, report["kind"]), (200, task_evidence.RUNTIME_KIND))
        self.assertEqual(report["project"], str(self.repo.resolve()))  # bound to the project it serves
        root = Path(tl.server.__file__).resolve().parent.parent.parent
        for path in ("harmony/task-board/server.py", "harmony/task_evidence.py", "harmony/task-board/static/app.js"):
            self.assertEqual(report["files"][path], sha((root / path).read_bytes()), path)
        self.assertEqual(report["served"]["/app.js"], "harmony/task-board/static/app.js")
        self.assertEqual(sha(self.request("GET", "/app.js")[1]), report["files"]["harmony/task-board/static/app.js"])
        # Every module of its package, loaded or not (its workers run them too), and none of its tests.
        modules = {p.relative_to(root).as_posix() for p in (root / "harmony").rglob("*.py")
                   if "tests" not in p.relative_to(root).parts and "__pycache__" not in p.parts}
        self.assertLessEqual(modules, set(report["files"]))
        self.assertEqual(report["files"]["harmony/task_execution_runner.py"],
                         sha((root / "harmony/task_execution_runner.py").read_bytes()))
        self.assertNotIn("harmony/task-board/tests/test_reopened_cycle.py", report["files"])  # not loaded here


class DeliveryCorrections(Smoothing):
    """The independent review's findings on local delivery, each through the product path it named."""
    delivery = {**DELIVERY, "activate": ACTIVATE}

    def reviewed(self, **ticket) -> None:
        self.queued(5, **(ticket or UI_CHANGE))
        self.assertEqual(self.run_to_end(5), "awaiting_gate")

    def stage(self, task_id: int = 5) -> tuple[str, str]:
        board = self.board()[task_id]["board"]
        return board["stage"], board.get("gate") or ""

    def test_no_claim_or_provider_phase_starts_while_a_reviewed_result_is_activated(self):
        self.reviewed()
        self.queued(6, acceptance_criteria=LIBRARY_CHANGE)
        seen = []

        def activate(argv, root):  # what a Start or a queue claim would be told mid-activation
            seen.append((te.delivery_problem(self.workflow),
                         task_queue.slot_problem(self.board_obj(), [], probe_workers=False)))
            return Smoothing.activate(self, argv, root)
        with mock.patch.object(task_evidence, "ACTIVATE", activate):
            self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])  # dispatched only after it is verified
        self.assertEqual(len(seen), 1)
        for held in seen[0]:
            self.assertRegex(held or "", r"activated and verified locally")
        self.assertEqual(self.served_record()["state"], "verified")

        with te.delivery_lock(self.workflow) as held:  # a delivery in another process holds the checkout
            self.assertTrue(held)
            self.assertRegex(te.delivery_hold(self.board_obj()) or "", r"activated and verified locally")
            waiting = threading.Thread(target=lambda: te.delivery_lock(self.workflow, wait=True).__enter__())
            waiting.daemon = True
            waiting.start()  # a worker about to start its provider waits for it
            waiting.join(0.3)
            self.assertTrue(waiting.is_alive())
        waiting.join(5)
        self.assertFalse(waiting.is_alive())

    def test_the_activation_sees_a_settled_queue_and_its_own_delivery_as_not_busy(self):
        self.reviewed()
        self.queued(6, acceptance_criteria=LIBRARY_CHANGE)
        seen = []

        def activate(argv, root):  # what the approved helper's own idle preflight is told
            env = dict(os.environ, **{te.DELIVERY_TOKEN_ENV: task_evidence._delivery_token or ""})
            with mock.patch.dict(os.environ, env):
                seen.append((task_queue.QueueStore(self.workflow).load().get("current"),
                             te.delivery_problem(self.workflow)))
            seen.append(te.delivery_problem(self.workflow))  # anyone else is still held off
            return Smoothing.activate(self, argv, root)
        with mock.patch.object(task_evidence, "ACTIVATE", activate):
            self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        self.assertEqual(seen[0], (None, None))  # Task 5 settled first; its own token is not busy
        self.assertRegex(seen[1] or "", r"activated and verified locally")
        with mock.patch.dict(os.environ, {te.DELIVERY_TOKEN_ENV: "another-delivery"}), \
                te.delivery_lock(self.workflow, owner="the-real-one"):
            self.assertRegex(te.delivery_problem(self.workflow) or "", r"activated and verified locally")

    def test_the_frozen_runtime_carries_the_browser_harness_no_tests_and_the_helpers_digest(self):
        runtimes = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, runtimes, ignore_errors=True)
        frozen = te._freeze_package(runtimes)
        self.assertEqual(task_evidence.BROWSER_HARNESS, te.PACKAGE / "task-board" / "browser_harness.js")
        self.assertTrue((frozen / "task-board" / "browser_harness.js").is_file())
        self.assertFalse([p for p in frozen.rglob("*") if "tests" in p.relative_to(frozen).parts])
        # The approved activation helper accepts exactly this artifact: its tests-free digest is the freezer's.

    def test_an_installed_package_carries_the_browser_harness(self):
        import tomllib  # noqa: PLC0415 - Python 3.11+, like the browser checks
        from fnmatch import fnmatch  # noqa: PLC0415
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]
        relative = task_evidence.BROWSER_HARNESS.relative_to(te.PACKAGE).as_posix()
        self.assertTrue(task_evidence.BROWSER_HARNESS.is_file())
        self.assertNotIn("tests", Path(relative).parts)
        self.assertTrue(any(Path(relative).parent == Path(pattern).parent and fnmatch(Path(relative).name,
                                                                                     Path(pattern).name)
                            for pattern in data["harmony"]), f"{relative} is not package data")


    def test_a_human_queue_action_never_hands_a_due_delivery_s_checkout_to_another_task(self):
        kicks = []
        self.httpd.execution_deliver = lambda board: kicks.append(board.workflow)  # the detached delivery
        self.reviewed()
        self.queued(6, acceptance_criteria=LIBRARY_CHANGE)  # Queue: the server advances, but never activates
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])
        self.assertIn("delivered locally first", self.queue()["message"])
        self.assertTrue(kicks, "nothing was started to deliver it")
        self.assertEqual(self.act("advance")[0], 200)  # Run next holds the same way
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])  # what the detached delivery runs
        self.assertEqual((self.activations, self.served_record()["state"]), ([ACTIVATE], "verified"))

    def test_a_transient_delivery_failure_is_retried_without_another_event(self):
        self.reviewed()
        outcomes = iter([{"exit_code": 1, "output": "port busy"}])

        def activate(argv, root):
            self.activations.append(list(argv))
            failed = next(outcomes, None)
            if failed:
                return failed
            self.run_checkout()
            return {"exit_code": 0, "output": "activated"}
        with mock.patch.object(task_evidence, "ACTIVATE", activate):
            self.chain()  # the worker's exit: one advance, no Run next
        self.assertEqual(self.activations, [ACTIVATE, ACTIVATE])
        record = self.served_record()
        self.assertEqual((record["state"], record["attempts"]), ("verified", 2))
        self.assertEqual(self.result(5)["status"], "ready_for_review")

    def test_without_a_queue_the_workers_exit_still_delivers(self):
        from harmony import task_execution_runner  # noqa: PLC0415
        self.reviewed()
        task_queue.QueueStore(self.workflow).path.unlink()  # a Start outside any queue
        task_execution_runner.advance_queue(self.board_obj(), self.runs)
        self.assertEqual(self.activations, [ACTIVATE])
        self.assertEqual(self.served_record()["state"], "verified")

    def test_a_runtime_serving_another_project_is_never_verified(self):
        self.reviewed()
        self.run_checkout()
        self.project = "/elsewhere/another-project"  # identical package bytes, another project's Companion
        record = task_evidence.verify_served(self.board_obj(), 5, now="now")
        self.assertEqual(record["state"], "failed")
        self.assertIn("serves the project /elsewhere/another-project", " ".join(record["problems"]))
        self.project = None  # an older runtime that does not say which project it serves
        self.assertIn("no project", " ".join(task_evidence.verify_served(self.board_obj(), 5, now="now")["problems"]))

    def test_a_change_naming_ui_and_behaviour_runs_everything_and_still_needs_its_served_proof(self):
        scope = te.validation_scope(todo_ticket(5, **MIXED_CHANGE))
        self.assertEqual(scope["kind"], "behaviour")
        self.assertEqual(sorted(scope["browser_widths"]), ["desktop", "narrow"])
        self.write(todo_ticket(6, granted=False, **MIXED_CHANGE))
        offer = self.add(6)[1]["approval"]["approval_request"]["execution_offer"]
        self.assertIn("127.0.0.1:8765", offer["validation"]["scope"]["delivery"])  # disclosed before approval

        self.reviewed(**MIXED_CHANGE)
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")
        self.assertTrue(self.final_review()["verify_served"])

    def test_a_behaviour_change_whose_review_saw_served_files_needs_its_served_proof(self):
        self.changes[5] = ["harmony/task-board/static/app.js", "harmony/task_queue.py"]
        self.reviewed(**QUEUE_CHANGE)
        self.assertTrue(self.ledger(5)["active"]["attempts"][-1]["served_change"])
        self.assertTrue(self.final_review()["verify_served"])
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")

    def test_a_backend_manager_change_needs_proof_that_the_runtime_runs_the_reviewed_module(self):
        module = self.repo / "harmony" / "task_queue.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text("REVIEWED = True\n")
        self.changes[5] = ["harmony/task_queue.py", "harmony/task-board/tests/test_queue.py", "docs/queue.md"]
        self.reviewed(**QUEUE_CHANGE)  # no UI words, no static file: the running manager is still the result
        self.assertTrue(self.ledger(5)["active"]["attempts"][-1]["served_change"])
        self.assertTrue(self.final_review()["verify_served"])
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")

        self.runtime = {"harmony/task_queue.py": sha(b"REVIEWED = False\n")}  # still the old manager
        record = task_evidence.verify_served(self.board_obj(), 5, now="now")
        self.assertIn("runs other bytes of harmony/task_queue.py", " ".join(record["problems"]))

        def activate(argv, root):  # the restarted manager runs the reviewed module
            self.activations.append(list(argv))
            self.runtime = {"harmony/task_queue.py": sha(module.read_bytes())}
            return {"exit_code": 0, "output": "activated"}
        with mock.patch.object(task_evidence, "ACTIVATE", activate):
            self.chain()
        self.assertEqual((self.activations, self.served_record()["state"]), ([ACTIVATE], "verified"))
        self.assertEqual(self.result(5)["status"], "ready_for_review")

    def test_a_changed_backend_module_the_runtime_does_not_report_is_never_verified(self):
        module = self.repo / "harmony" / "task_queue.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text("REVIEWED = True\n")
        self.changes[5] = ["app.css", "harmony/task_queue.py", "harmony/removed.py", "docs/queue.md"]
        self.reviewed()
        self.run_checkout()  # the stylesheet is served as reviewed, but the runtime says nothing of the module
        record = task_evidence.verify_served(self.board_obj(), 5, now="now")
        self.assertEqual(record["state"], "failed")
        self.assertEqual([p for p in record["problems"] if "harmony/" in p],
                         ["harmony/task_queue.py is part of the reviewed change but the runtime does not report "
                          "running or serving it"])  # a deleted module and docs need nothing
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")

        self.runtime["harmony/task_queue.py"] = sha(module.read_bytes())
        self.assertEqual(task_evidence.verify_served(self.board_obj(), 5, now="now")["state"], "verified")

    def test_a_change_of_only_docs_and_tests_needs_no_activation(self):
        self.changes[5] = ["docs/queue.md", "harmony/task-board/tests/test_queue.py", "tests/test_widget.py"]
        self.reviewed(**QUEUE_CHANGE)
        self.chain()
        self.assertEqual(self.activations, [])
        self.assertEqual(self.result(5)["status"], "ready_for_review")

    def test_the_card_stays_in_progress_until_delivery_is_verified_or_stops(self):
        self.reviewed()
        stage, gate = self.stage()
        self.assertEqual(stage, "In Progress", gate)  # nothing for a human yet: delivery is still due
        self.assertIn("Local delivery", gate)
        with mock.patch.object(task_evidence, "ACTIVATE", lambda argv, root: {"exit_code": 1, "output": "no"}):
            self.chain()
        stage, gate = self.stage()
        self.assertEqual(stage, "Blocked")  # only once its approved attempts are spent
        self.assertIn("Automatic local delivery stopped", gate)
        self.run_checkout()
        self.assertEqual(self.call("POST", "/api/tasks/5/served/verify", {})[0], 200)
        self.assertNotIn("Automatic local delivery stopped", self.stage()[1])


class OverlappingDecisions(Smoothing):
    def test_an_identical_decision_arriving_while_the_first_is_deciding_is_reported_recorded_once(self):
        """The second submission runs at the first moment the first one releases the board lock inside decide:
        an exact interleaving, not a timed race. Both succeed; one decision, grant and launch are saved."""
        self.write(todo_ticket(5, granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.assertEqual(self.launches, [])
        board_lock = self.board_obj().lock_path
        original_decide, original_exit = store.Board.decide, store._Lock.__exit__
        first, overlapping = {}, []

        def decide(board, *args, **kwargs):
            first.setdefault("thread", threading.get_ident())
            return original_decide(board, *args, **kwargs)

        def released(lock, *exc):
            result = original_exit(lock, *exc)
            if (first.get("thread") == threading.get_ident() and lock.path == board_lock
                    and not overlapping):
                overlapping.append(None)  # once; the nested request runs on another server thread
                overlapping[0] = self.decide_approval(5, request)
            return result

        with mock.patch.object(store.Board, "decide", decide), mock.patch.object(store._Lock, "__exit__", released):
            status, body = self.decide_approval(5, request)
        self.assertEqual(len(overlapping), 1)
        second_status, second = overlapping[0]
        self.assertEqual((status, second_status), (200, 200), (body, second))
        self.assertEqual(sorted([bool(body.get("already_recorded")), bool(second.get("already_recorded"))]),
                         [False, True])
        self.assertEqual((body["request"]["state"], second["request"]["state"]), ("approved", "approved"))
        ticket = self.ticket(5)
        decisions = [h for h in ticket["history"] if h.get("action") == "approval_decision"]
        self.assertEqual([(h["request_id"], h["decision"]) for h in decisions], [(request["id"], "approve")])
        self.assertEqual(ticket["approvals"]["task_execute"]["request_id"], request["id"])
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1")])
        # A different decision on the same request is still final.
        self.assertEqual(self.decide_approval(5, request, "defer")[0], 409)


class StandingCheckpoints(Smoothing):
    def test_automatic_checkpoints_are_a_recorded_human_authorization_from_the_queue_panel(self):
        self.queued(5, acceptance_criteria=LIBRARY_CHANGE)
        status, body = self.act("checkpoints", allow=True)
        self.assertEqual(status, 200, body)
        grants = self.queue()["checkpoints"]
        self.assertEqual([(g["by"], g["tasks"], g["revoked_at"]) for g in grants], [(self.httpd.actor, None, None)])
        self.assertIn("5-w1", grants[0]["not_covering"])  # never an earlier workflow by itself
        self.assertEqual(self.act("checkpoints", allow=True)[1]["created"], False)  # asked again: the same record
        self.assertEqual(self.act("checkpoints", allow="yes")[0], 400)
        status, body = self.act("checkpoints", allow=False)
        self.assertEqual((status, body["revoked"]), (200, [grants[0]["id"]]))
        self.assertEqual(self.queue()["checkpoints"], [])


class AutomaticCompletionRetryVisibility(unittest.TestCase):
    """Automatic completion can still recheck a reviewed local UI without a new human grant."""

    def test_served_failure_exposes_readonly_retry_but_not_a_human_gate(self):
        ticket = {"id": 2, "status": "REVIEW"}
        graph = {"nodes": [{"type": "review", "state": "completed", "outcome": "pass"},
                           {"type": "release", "state": "pending"}]}
        with mock.patch.object(store, "human_acceptance_required", return_value=False), \
             mock.patch.object(store, "approval_problems", return_value=["served proof missing"]):
            failed = store.final_review_view(ticket, graph, None, [], graph,
                release_hold=lambda: "the reviewed UI result is not proved to run locally (last served check failed)")
            self.assertEqual(failed["state"], "automatic_pending")
            self.assertTrue(failed["verify_served"])
            self.assertFalse(failed["can_offer"])
            self.assertIsNone(failed["request_id"])
            outdated = store.final_review_view(ticket, graph, None, [], graph,
                release_hold=lambda: task_evidence.outdated_plan_hold(2))
            self.assertFalse(outdated["verify_served"])
            clear = store.final_review_view(ticket, graph, None, [], graph, release_hold=lambda: None)
            self.assertFalse(clear["verify_served"])


@unittest.skipUnless(task_evidence._chrome(), "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class LoadingIsNotReady(unittest.TestCase):
    """The real Chrome check on a real loopback page: an application shell still loading is not a usable result."""

    def serve(self, body: str) -> str:
        page = body.encode()

        class Page(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *args):
                pass
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def check(self, body: str) -> dict:
        shots = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, shots)
        with mock.patch.object(task_evidence, "READY_TIMEOUT_MS", 3000):
            result = task_evidence.check_browser(self.serve(body), "#kanban", shots)
        self.assertTrue(result["available"], result.get("why"))  # this check ran; it is not a skip
        return result["widths"]

    def test_a_page_showing_only_loading_fails_at_both_widths(self):
        for body in ("<main><p>Loading…</p></main>", "<main><p>Could not load the board</p></main>"):
            widths = self.check("<!doctype html><title>Harmony</title>" + body)
            self.assertEqual(sorted(widths), ["desktop", "narrow"])
            for width, row in widths.items():
                self.assertFalse(row["ok"], f"{width} passed a page that never loaded: {body}")

    def test_a_loaded_page_passes_at_both_widths(self):
        widths = self.check("<!doctype html><title>Harmony</title><main><h1>Execution queue</h1>"
                            "<p>No tasks are queued</p></main>")
        for width, row in widths.items():
            self.assertTrue(row["ok"], f"{width}: {row['detail']}")

    def test_approved_root_slash_renders_in_real_chrome_without_double_slash(self):
        # The calculator release profile declares page='/' rather than '#kanban'.
        # Before the fix the harness navigated to // and then waited forever for /.
        shots = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, shots)
        url = self.serve("<!doctype html><title>Calculator</title><main><h1>Calculator ready</h1></main>")
        with mock.patch.object(task_evidence, "READY_TIMEOUT_MS", 3000):
            result = task_evidence.check_browser(url, "/", shots)
        self.assertTrue(result["available"], result.get("why"))
        for width in ("desktop", "narrow"):
            self.assertTrue(result["widths"][width]["ok"], f"{width}: {result['widths'][width]['detail']}")
            self.assertTrue(Path(result["widths"][width]["screenshot"]).is_file())



@unittest.skipUnless(shutil.which("git"), "git not available")
class ContentFingerprint(unittest.TestCase):
    """The real fingerprint on a disposable repository: content, not commits, decides whether evidence is current."""

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=/dev/null", "-C", str(self.root), *args], check=True,
                       capture_output=True)

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.git("init", "-q")
        (self.root / "app.css").write_text("a{}")
        self.git("add", "app.css")
        self.git("commit", "-q", "-m", "base")

    def fingerprint(self) -> str | None:
        return task_evidence.checkout_fingerprint(self.root)

    def test_a_checkpoint_of_identical_content_keeps_evidence_current_and_any_real_change_moves_it(self):
        base = self.fingerprint()
        self.assertIsNotNone(base)
        (self.root / "app.css").write_text("a{color:red}")
        (self.root / "new.js").write_text("x()")
        changed = self.fingerprint()
        self.assertNotEqual(changed, base)
        self.git("add", "app.css", "new.js")
        self.assertEqual(self.fingerprint(), changed)  # staging changes nothing
        self.git("commit", "-q", "-m", "checkpoint")
        self.assertEqual(self.fingerprint(), changed)  # nor does the checkpoint commit of the same content
        (self.root / "new.js").write_text("y()")
        self.assertNotEqual(self.fingerprint(), changed)
        (self.root / "new.js").write_text("x()")
        self.assertEqual(self.fingerprint(), changed)
        (self.root / "new.js").chmod(0o755)
        self.assertNotEqual(self.fingerprint(), changed)  # a mode is content too
        (self.root / "new.js").chmod(0o644)
        (self.root / "new.js").unlink()
        self.assertNotEqual(self.fingerprint(), changed)  # and so is a deletion
        self.git("checkout", "-q", "--", "new.js")
        self.git("checkout", "-q", "HEAD~1", "--", "app.css")
        self.git("rm", "-q", "--cached", "new.js")
        (self.root / "new.js").unlink()
        self.assertEqual(self.fingerprint(), base)  # the base content again, on a later commit

    def test_reused_evidence_survives_a_checkpoint_commit_but_not_a_change(self):
        (self.root / "app.css").write_text("a{color:red}")
        plan = {"checks": [{"id": "tests/test_widget.py", "command": "cmd", "browser": False, "sha": "s"}]}
        known = {"tests/test_widget.py": {"id": "tests/test_widget.py", "state": "passed", "check_sha": "s",
                                          "fingerprint": self.fingerprint()}}
        self.git("commit", "-q", "-am", "checkpoint")
        self.assertEqual(len(task_evidence.current_records(plan, known, self.fingerprint())), 1)
        (self.root / "app.css").write_text("a{color:blue}")
        self.assertEqual(task_evidence.current_records(plan, known, self.fingerprint()), [])


class RunAgain(Smoothing):
    def fail_to_the_limit(self) -> dict:
        def reply(n, spec):
            return claude_events("boom", subtype="error_during_execution"), 1
        invoke, calls = self.genuine(reply)
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.worker_exits()
        self.chain()
        self.assertEqual((state, len(calls)), ("failed", 3))
        outcome = self.queue()["parked"][0]["outcome"]
        self.assertEqual(outcome["offer"]["state"], "run_again")
        self.assertIn("Run again", outcome["recommended"])
        return outcome

    def test_a_recovery_limit_stop_runs_again_only_under_a_new_approval_and_keeps_its_history(self):
        self.write(todo_ticket(5, granted=False, acceptance_criteria=LIBRARY_CHANGE))
        self.decide_approval(5, self.add(5)[1]["approval"]["approval_request"])
        self.chain()
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])
        self.fail_to_the_limit()
        prompts = self.requests(5)

        status, body = self.act("run_again", task_id=5)
        self.assertEqual((status, body["queued"]), (200, True))
        self.assertEqual(body["queue"]["parked"], [])
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])  # nothing starts before approval
        self.assertEqual(self.requests(5), prompts + 1)  # the consumed approval never covers the new run
        approval = body["queue"]["entries"][0]["approval"]
        self.assertEqual(self.ledger(5)["history"][-1]["workflow_id"], "5-w1")  # the failed run stays on record
        self.assertEqual(self.act("run_again", task_id=5)[0], 409)  # no second entry, no duplicate

        self.decide_approval(5, approval)
        self.chain()
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1", "5-w2"])
        self.assertEqual(self.ledger(5)["history"][-1]["recovery"]["recovery_retries"], 2)  # no limit was reset

    def test_a_standing_grant_runs_again_without_a_new_prompt(self):
        self.queued(5, acceptance_criteria=LIBRARY_CHANGE)
        self.fail_to_the_limit()
        prompts = self.requests(5)
        status, body = self.act("run_again", task_id=5)
        self.assertEqual((status, body["queued"]), (200, True))
        self.assertEqual(self.requests(5), prompts)  # the ticket's own grant is preserved, not expanded
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1", "5-w2"])


# Task 102's shape: its suites pass with the live check skipped, and the reviewer reports only AC2's runtime evidence.
LIVE_CHANGE = {"title": "Faster Inspect loading", "scope": {"summary": "Show the selected task first in Inspect"},
               "acceptance_criteria": ["Inspect shows the selected task first",
                                       "Record before/after timings on the actual Companion; verify desktop and "
                                       "narrow layouts"],
               # Task-scoped: its actual-runtime timing criterion (AC2) is proved by the bound live test only.
               "execution_settings": {"validation": {
                   "test_suites": [{"directory": "tests", "pattern": "test_widget.py",
                                    "proves": {"AC2": ["LiveTiming.test_open"]}}],
                   "jsdom_path": BROWSER_PROFILE["jsdom_path"]}}}
LIVE_CHECK = "tests/test_widget.py::LiveTiming"
LIVE_SUITE = ("# uses the jsdom browser_harness\nimport os\nimport unittest\n\n\n"
              "@unittest.skipUnless(os.environ.get(\"HARMONY_LIVE_COMPANION\"), \"set HARMONY_LIVE_COMPANION\")\n"
              "class LiveTiming(unittest.TestCase):\n    def test_open(self): pass\n")
LIVE_PASS = "test_open (m.LiveTiming) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"  # the bound live test, run live
LIVE_SKIPPED = ("test_open (m.LiveTiming) ... skipped 'set HARMONY_LIVE_COMPANION to a running Companion'\n\n"
                "Ran 3 tests in 0.1s\n\nOK (skipped=1)\n")
MISSING = {"kind": "missing_evidence", "criterion": "AC2", "check": LIVE_CHECK,
           "summary": "actual Companion before/after timings and desktop/narrow verification are missing"}
CODE = {"kind": "code", "criterion": "AC1", "summary": "inspect.js:40 drops the selected task on refresh"}


def typed(value: str, *findings: dict) -> str:
    return "Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(
        {"verdict": value, "summary": "AC2 unmet: live evidence missing", "findings": list(findings)})


class LiveValidationRouting(Smoothing):
    """Missing runtime evidence is validation: it never spends a correction, a writer or another approval."""
    delivery = {**DELIVERY, "activate": ACTIVATE}

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "tests" / "test_widget.py").write_text(LIVE_SUITE)
        self.live, self.live_outputs = [], []

    def run_suite(self, spec: dict) -> dict:
        if task_evidence.LIVE_ENV in (spec.get("environment") or {}):
            self.live.append(spec)
            output = self.live_outputs.pop(0) if self.live_outputs else LIVE_PASS
            return {"exit_code": 0, "output": output, "error": None}
        return super().run_suite(spec)

    def reviewed(self, *replies: str) -> tuple[str, list[str]]:
        """The queued Task 102 shape runs to its rest; each review answers the next reply (the last repeats)."""
        self.queued(5, **LIVE_CHANGE)
        self.suite_outputs = [LIVE_SKIPPED] * 4  # the plain-profile suites pass; the live check skips
        roles, answers = [], list(replies)

        def reply(n, spec):
            roles.append(spec["role"])
            if spec["role"] == "reviewer":
                return codex_events(answers.pop(0) if len(answers) > 1 else answers[0]), 0
            return claude_events(), 0
        state = self.run_to_end(5, reply)
        return state, roles

    def test_only_missing_live_evidence_is_collected_by_the_coordinator_then_offered_for_final_review(self):
        state, roles = self.reviewed(typed("fail", MISSING))
        prompts = self.requests(5)
        self.assertEqual((state, roles), ("awaiting_gate", ["writer", "reviewer"]))  # no correction, no writer
        graph = self.graph(5)
        self.assertEqual(task_graph.node(graph, "review-1")["outcome"], "pass")  # the code review passed
        self.assertTrue(all(n["state"] == "skipped" for n in graph["nodes"] if n["type"] == "correct"))
        doc = json.loads((self.repo / task_graph.own_review_refs(graph, task_graph.node(graph, "review-1"))[-1])
                         .read_text())
        self.assertEqual((doc["verdict"], doc["code_review"], doc["validation_pending"]), ("fail", "pass", [MISSING]))
        self.assertEqual(self.live, [])  # the source suites never ran the live check
        plan = self.ledger(5)["active"]["evidence_plan"]
        self.assertEqual([(c["id"], c["required"]) for c in plan["live_checks"]], [(LIVE_CHECK, True)])
        self.assertEqual(plan["live_checks"][0]["criterion_tests"], {"AC2": ["LiveTiming.test_open"]})
        # Code review PASS with validation pending is not overall acceptance.
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")
        self.assertRegex(self.board()[5]["board"]["gate"] or "", re.compile(r"validation pending", re.I))
        self.assertIsNone(self.final_review()["request_id"] if self.final_review() else None)
        # The worker's exit hands the checkout to the coordinator: activation, served proof, then the live check.
        self.chain()
        self.assertEqual(self.activations, [ACTIVATE])
        self.assertEqual([s["environment"][task_evidence.LIVE_ENV] for s in self.live], [DELIVERY["url"]])
        self.assertIn("-k LiveTiming", self.live[0]["command"])
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual(self.served_record()["live_checks"][0]["state"], "passed")
        for _ in range(2):  # a current pass is reused, never rerun
            self.chain()
            self.board()
        self.assertEqual(len(self.live), 1)
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")  # the human decides
        self.assertEqual(self.requests(5), prompts)  # no execution approval was added
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])

    def test_a_live_pass_is_reused_only_by_the_same_client_runtime_and_never_while_it_is_unknown(self):
        self.reviewed(typed("fail", MISSING))
        self.chain()
        self.assertEqual(len(self.live), 1)
        record = self.served_record()["live_checks"][0]
        self.assertEqual((record["state"], record["client_runtime"]),
                         ("passed", task_evidence.runtime_identity(self.repo, self.ledger(5)["active"]["settings"])))

        def verify() -> dict:
            served = self.call("POST", "/api/tasks/5/served/verify", {})
            self.assertEqual(served[0], 200, served[1])
            return self.served_record()["live_checks"][0]
        self.assertTrue(verify().get("reused"))  # same checkout, served version and client: reused
        self.assertEqual(len(self.live), 1)
        # Another Python, Node or Chrome on the client side (the served version is unchanged) runs the check again.
        with mock.patch.object(task_evidence, "RUNTIME", lambda root, settings: "another-client"):
            self.assertFalse(verify().get("reused"))
        self.assertEqual(len(self.live), 2)
        # An unknown client runtime never reuses, not even its own previous pass.
        with mock.patch.object(task_evidence, "RUNTIME", lambda root, settings: None):
            self.assertFalse(verify().get("reused"))
            self.assertFalse(verify().get("reused"))
        self.assertEqual(len(self.live), 4)
        self.assertEqual(self.served_record()["live_checks"][0]["state"], "passed")

    def test_a_failing_live_check_waits_in_validation_and_never_returns_to_a_writer(self):
        self.live_outputs = [LIVE_SKIPPED] * 10  # the runtime cannot give the check a result: never a pass
        state, roles = self.reviewed(typed("fail", MISSING))
        self.assertEqual(state, "awaiting_gate")
        for _ in range(3):
            self.chain()
        attempts = len(self.live)
        self.assertTrue(1 <= attempts <= 1 + self.limits["recovery_retries"], attempts)  # within its retries
        self.assertNotEqual(self.result(5)["status"], "ready_for_review")
        self.assertIsNone(self.ticket(5)["blocker"])
        self.assertEqual(self.served_record()["live_checks"][0]["state"], "missing")
        self.assertEqual(roles, ["writer", "reviewer"])
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])  # no writer, no new workflow
        self.live_outputs = []  # the runtime is reachable again: validation, not code, is what is retried
        served = self.call("POST", "/api/tasks/5/served/verify", {})
        self.assertEqual(served[0], 200, served[1])
        self.assertEqual(len(self.live), attempts + 1)
        self.assertEqual(self.result(5)["status"], "ready_for_review")
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])

    def test_a_code_finding_still_goes_to_correction(self):
        state, roles = self.reviewed(typed("fail", CODE, MISSING), typed("fail", MISSING))
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual(roles, ["writer", "reviewer", "correction", "reviewer"])  # one real correction only
        graph = self.graph(5)
        self.assertEqual([task_graph.node(graph, n)["outcome"] for n in ("review-1", "review-2")], ["fail", "pass"])

    def test_an_uncollectable_finding_holds_for_a_human_not_a_writer(self):
        state, roles = self.reviewed(typed("fail", {**MISSING, "check": "tests/test_widget.py::NoSuchCheck"}))
        self.assertEqual((state, roles), ("awaiting_gate", ["writer", "reviewer"]))
        self.chain()
        self.assertEqual((self.activations, self.live), ([], []))
        card = self.board()[5]
        self.assertEqual(card["board"]["stage"], "Blocked")
        self.assertIn("no deterministic check of the approved plan collects", card["board"]["gate"])
        self.assertEqual([launch[1] for launch in self.launches], ["5-w1"])

    def test_malformed_or_unclassified_findings_never_pass(self):
        self.assertIsNone(te.parse_verdict(te.VERDICT_MARK + " " + json.dumps(
            {"verdict": "pass", "summary": "ok", "findings": [{"kind": "nit"}]})))
        self.assertIsNone(te.parse_verdict(te.VERDICT_MARK + " " + json.dumps(
            {"verdict": "pass", "summary": "ok", "findings": [CODE]})))
        failed = te.parse_verdict(te.VERDICT_MARK + " " + json.dumps(
            {"verdict": "fail", "summary": "bad", "findings": "AC2"}))
        self.assertEqual((failed["verdict"], failed.get("classification")), ("fail", "unclassified"))
        self.assertEqual(te.review_routing(failed, validation=True), ("fail", []))
        legacy = te.parse_verdict(te.VERDICT_MARK + " " + json.dumps({"verdict": "fail", "summary": "AC2 unmet"}))
        self.assertEqual(te.review_routing(legacy, validation=True), ("fail", []))  # prose stays as it was said


# Task 104: replays of Task 75 (a CSS width change) and Task 93 (queue, authorization and recovery), with their
# recorded definitions verbatim, against the project's own eight-suite profile. Each simulated suite reports the test
# count and takes the time Task 93's last full validation recorded for it (.workflow/executions/93/93-w5-validate-*),
# on a simulated clock, so before/after overhead is compared deterministically without any model or real suite.
PROJECT_SUITES = {  # pattern: (tests, seconds), the recorded run
    "test_task_readiness.py": (47, 34.689), "test_task_kickoff.py": (226, 167.078),
    "test_companion_ui.py": (61, 76.107), "test_approval_placement.py": (13, 24.617),
    "test_task_continuation.py": (46, 34.139), "test_unattended_queue.py": (45, 22.690),
    "test_reopened_cycle.py": (48, 29.128), "test_workflow_smoothing.py": (52, 41.337)}
PROJECT_PROFILE = {"test_suites": [{"directory": "tests", "pattern": p,
                                    **({"ui": True} if p == "test_companion_ui.py" else {})} for p in PROJECT_SUITES],
                   "jsdom_path": "/abs/node_modules"}
GATE_INTAKE = ("No implementation, model/provider runs, task graphs, commits or release authorized by intake.")
TASK_75 = {"title": "Match Observability and Tasks content widths",
           "scope": {"summary": "QUEUE ONLY — origin /opt/harmony-fixture/project. Observability main content is "
                                "noticeably narrower than Tasks when switching tabs. Make their main content areas use "
                                "consistent available width and horizontal alignment; this concerns view content, not "
                                "tab-button widths. Preserve responsive behavior. Acceptance when separately authorized: "
                                "verify both views at desktop and narrow sizes, consistent content geometry/alignment "
                                "and no responsive regressions. " + GATE_INTAKE + " Keep BACKLOG / Next (To Do); "
                                "preserve Task #74 and existing work. Existing scopes inspected: no matching queued "
                                "task."},
           "acceptance_criteria": ["Acceptance when separately authorized: verify both views at desktop and narrow "
                                   "sizes, consistent content geometry/alignment and no responsive regressions. "
                                   + GATE_INTAKE]}
TASK_106 = {"title": "Show clear, consistent task execution status badges",  # saved title, constraints and criteria
            "scope": {"summary": "Constraints: Prefer a small presentation-only change using existing data. No new "
                                 "orchestrator, workflow lifecycle changes, permission changes, broad refactor or "
                                 "invented runtime evidence."},
            "acceptance_criteria": [
                "Show one clear primary current phase on task cards, such as Queued, Implementing, Validating, "
                "Reviewing, Waiting for decision or Finished, based on available authoritative evidence. Queue "
                "membership and previously granted approval must not appear as competing execution states.",
                "For the #103 fixture, implementation finished plus confirmed ongoing validation displays Validating "
                "— implementation finished, without Launch uncertain or a misleading idle-workflow label. When no "
                "agent is active, distinguish No model currently running from no workflow activity. Do not infer "
                "validation from In Progress alone; if existing data cannot prove the phase, show a truthful neutral "
                "transition/unknown state and identify the missing signal before expanding scope.",
                "Keep actual uncertain launches, stopped workers and actionable blockers visible; do not hide real "
                "problems or falsely claim a running agent. Hide redundant settled approval badges while preserving "
                "approval details in Inspect. Keep task card, queue and Observability wording consistent about "
                "workflow phase versus provider activity.",
                "Verify queued, launching, implementing, between phases, validating, reviewing, genuine uncertainty, "
                "blocked and completed states with focused frontend fixtures including #103, plus actual desktop/narrow "
                "presentation and refresh transitions. No paid runner fixtures or unrelated full backend suite.",
                "When a confirmed live repair or recovery run is linked to the task, show Repairing (or the "
                "specifically evidenced current phase) as its current status in the card, queue, Observability and "
                "Inspect. For the 106-w1 failure plus active 106-local-base-repair fixture, clearly distinguish the "
                "repair from badge implementation not yet started; keep the earlier launch failure accessible as "
                "historical context rather than the current headline or a competing Run again action. Use existing "
                "recorder/workflow evidence, not In Progress alone. When the repair finishes, stops or loses confirmed "
                "liveness, refresh to the truthful next state and retain genuine blockers. Verify these transitions "
                "with focused fixtures and desktop/narrow checks."]}
TASK_93 = {"title": "Reliable unattended queued runs and results",
           # Only this ticket owns AC7. Other tasks reuse the same suites with their own criteria.
           "execution_settings": {"validation": {**PROJECT_PROFILE, "test_suites": [
               {**suite, "proves": {"AC7": ["T.test_widget"]}} if suite.get("ui") else suite
               for suite in PROJECT_PROFILE["test_suites"]]}},
           "scope": {"summary": "Origin /opt/harmony-fixture/project. Reopened Task93: finish the remaining workflow "
                                "gaps so the user can approve agreed work, leave a queue running for a long session, and "
                                "return to usable results ready for final review. Success means no routine mid-run "
                                "approval prompts, safe queue advancement, clear exceptions and results ready for final "
                                "review. Reuse existing93/97/98/99/100 behavior; compare source, settings and active "
                                "runtime before changing it. First repair the reopened-task lifecycle exposed by82/93, "
                                "preserving the same card and historical runs. Then address only missing authorization, "
                                "proportional-validation, bounded-recovery, inline-action and local-activation behavior. "
                                "No duplicate orchestrator, permanent Session results section, or broad dashboard "
                                "redesign. Preserve explicit final acceptance, merge and deployment gates. No merge, push "
                                "or deployment authorized. Updating this definition does not extend an old execution "
                                "approval to revised work."},
           "acceptance_criteria": [
               "An approved queue can run unattended through implementation, required validation and independent "
               "review, advancing between eligible tasks without redundant user actions. Reuse the existing queue and "
               "approval mechanisms.",
               "Before implementation, derive the required evidence checks from the task's acceptance criteria and "
               "existing validation profile. Run applicable missing or invalidated checks before independent review; "
               "reuse current evidence rather than repeat valid checks.",
               "Distinguish missing validation evidence, code defects and transient worker failures. Collect missing "
               "evidence through validation; use separately bounded validation/recovery retries and code-correction "
               "attempts. Keep authorized work In Progress and record a specific escalation when its limits or "
               "authorization are exhausted.",
               "Recover automatically from safely recoverable interruptions within the approved limits, without "
               "duplicate execution or loss of evidence. Preserve holds for uncertain active execution; use human "
               "intervention only for an actual decision, exhausted recovery or unresolved safety uncertainty. "
               "Integrate with existing parking and independent-task advancement rather than rebuild them.",
               "Retain final human review and separate commit, merge, release and deployment permissions. Work already "
               "covered by a valid execution authorization does not require another approval merely to perform its "
               "approved validation, routine corrections or re-review.",
               "Provide a concise session result summary using existing task/run records: completed and unfinished "
               "tasks, validation/review outcomes, relevant result or PR links, and decisions needed. Record recovery "
               "attempts and escalation reasons in execution history without creating a second tracking system.",
               "Verify the whole unattended handoff with simulated runners, covering missing browser evidence, repeated "
               "review findings, a recoverable worker interruption and a blocked middle-of-queue task. Confirm bounded "
               "recovery, continued eligible work, truthful results and no duplicate launch; reuse existing test "
               "coverage where sufficient."]}
HIGH_RISK_SUITES = {"test_task_readiness.py", "test_task_kickoff.py", "test_approval_placement.py",
                    "test_task_continuation.py", "test_unattended_queue.py", "test_reopened_cycle.py",
                    "test_workflow_smoothing.py"}


class ValidationOverhead(Smoothing):
    def setUp(self) -> None:
        super().setUp()
        for pattern in PROJECT_SUITES:
            (self.repo / "tests" / pattern).write_text(
                # As the real suite: a browser test skipped unless jsdom is there (Task 97 identification).
                '@unittest.skipUnless(JSDOM, "jsdom required")\nclass T(unittest.TestCase):\n'
                '    def test_widget(self): pass\n'
                if pattern == "test_companion_ui.py" else "# simulation\n")
        self.configure({"execution": {"version": 1, "correction_ceiling": self.ceiling, "unattended": self.limits,
                                      "validation": PROJECT_PROFILE, "delivery": self.delivery}})
        self.clock = 0.0
        clock = mock.patch.object(task_evidence, "time", mock.Mock(monotonic=lambda: self.clock))
        clock.start()
        self.addCleanup(clock.stop)

    def run_suite(self, spec: dict) -> dict:
        pattern = spec["command"].rsplit(" ", 1)[-1]
        tests, seconds = PROJECT_SUITES.get(pattern, (3, 0.1))
        self.clock += seconds
        ran = super().run_suite(spec)
        return {**ran, "output": ran["output"].replace("Ran 3 tests", f"Ran {tests} tests")}

    def ran(self) -> list[str]:
        return [run["command"].rsplit(" ", 1)[-1] for run in self.suite_runs]

    def collections(self, task_id: int) -> list[dict]:
        return self.ledger(task_id)["validation_runs"]

    def replay(self, task_id: int, ticket: dict, *, before: bool = False, reply=None) -> str:
        """Queue and run `ticket` to its end; `before` classifies it as Harmony did before Task 104."""
        with contextlib.ExitStack() as stack:
            if before:  # the intake's gate statements counted as behaviour
                stack.enter_context(mock.patch.object(te, "_without_gate_statements", lambda text: text))
            self.queued(task_id, **ticket)
            if not self.launched(task_id):  # the earlier replay has just ended: the queue advances to this one
                self.chain()
            return self.run_to_end(task_id, reply)

    def test_a_stylesheet_change_also_selects_a_non_ui_suite_that_reads_it(self):
        sheet = self.repo / "static" / "theme.css"
        sheet.parent.mkdir()
        sheet.write_text("body {}\n")
        with (self.repo / "tests" / "test_task_kickoff.py").open("a") as check:
            check.write("open('static/theme.css')\n")
        self.changes[5] = ["static/theme.css"]
        task = {"title": "Adjust the queue renderer's dependency",
                "scope": {"summary": "Change the queue renderer."},
                "acceptance_criteria": ["The queue continues to report its state."]}
        with mock.patch.object(task_evidence, "BASE", return_value="base-1"):
            self.assertEqual(self.replay(5, task), "awaiting_gate")
        self.assertEqual(self.collections(5)[0]["executed"],
                         ["tests/test_task_kickoff.py", "tests/test_companion_ui.py"])

    def test_task_75_css_only_runs_only_its_ui_suite_and_needs_desktop_and_narrow_browser_proof(self):
        self.assertEqual(te.validation_scope(todo_ticket(5, **TASK_75))["kind"], "ui")
        self.changes[5] = ["app.css"]  # Task 75 changed only a stylesheet
        self.assertEqual(self.replay(5, TASK_75), "awaiting_gate")
        self.assertEqual(self.ran(), ["test_companion_ui.py"])  # no queue, authorization or execution suite
        plan = self.ledger(5)["active"]["evidence_plan"]
        self.assertEqual((plan["scope"], plan["narrowed"]), ("ui", True))
        self.assertTrue(all(check["browser"] for check in plan["checks"]))  # its browser checks must run
        # The visual criterion is proven on the served result in a real browser at both widths, before final review.
        review = self.final_review()
        self.assertEqual((review["state"], review["can_offer"], review["verify_served"]), ("unmet", False, True))
        self.run_checkout()
        record = task_evidence.verify_served(self.board_obj(), 5, now="now")
        self.assertEqual(record["state"], "verified")
        self.assertEqual(set(record["browser"]) & {"desktop", "narrow"}, {"desktop", "narrow"})
        self.browser["narrow"] = False
        self.assertEqual(task_evidence.verify_served(self.board_obj(), 5, now="now")["problems"],
                         ["narrow: content overflows the 390px width"])

    def test_task_75_writer_and_reviewer_are_told_the_selected_scope_not_the_whole_suite(self):
        self.write(todo_ticket(5, **TASK_75))
        self.assertEqual(self.add(5)[1]["queued"], True)
        invoke, calls = self.genuine()
        te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[0])
        writer, reviewer = calls[0]["prompt"], calls[1]["prompt"]
        self.assertIn("Do not run the whole list yourself", writer)
        self.assertIn("Visual criteria are proven by these browser checks", writer)
        for pattern in set(PROJECT_SUITES) - {"test_companion_ui.py"}:
            self.assertNotIn(pattern, writer)  # neither listed nor permitted
            self.assertNotIn(pattern, reviewer)
        self.assertIn("Do not repeat them", reviewer)

    def test_a_ui_scoped_change_touching_other_code_escalates_before_any_review_or_correction(self):
        self.changes[5] = ["app.css", "harmony/task_queue.py"]
        self.queued(5, **TASK_75)
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual(state, "stopped")
        self.assertEqual([c["role"] for c in calls], ["writer"])  # no reviewer, no correction round spent
        self.assertEqual(self.suite_runs, [])  # narrowed checks cannot prove a queue change, so none pretend to
        recovery = self.ledger(5)["active"]["recovery"]
        self.assertEqual((recovery["validation_retries"], recovery["events"][-1]["kind"]), (0, "escalation"))
        self.assertIn("harmony/task_queue.py", recovery["events"][-1]["reason"])
        self.assertEqual(self.collections(5)[-1]["outcome"], "beyond_scope")

    def test_a_ui_scoped_change_whose_files_cannot_be_determined_is_never_narrowed(self):
        # No branch base, or Git cannot inspect the change: it may touch anything, so nothing narrowed runs.
        self.queued(5, **TASK_75)
        invoke, calls = self.genuine()
        with mock.patch.object(task_evidence, "CHANGED", lambda board, task_id: None):
            state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs,
                                  invoke=invoke, config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual((state, [c["role"] for c in calls], self.suite_runs), ("stopped", ["writer"], []))
        recovery = self.ledger(5)["active"]["recovery"]
        self.assertEqual((recovery["validation_retries"], recovery["events"][-1]["kind"]), (0, "escalation"))
        self.assertIn("cannot be determined", recovery["events"][-1]["reason"])
        self.assertEqual(self.collections(5)[-1]["outcome"], "beyond_scope")

    def test_task_93_high_risk_keeps_every_integration_and_safety_suite_required(self):
        self.assertEqual(te.validation_scope(todo_ticket(6, **TASK_93))["kind"], "behaviour")
        self.assertEqual(self.replay(6, TASK_93), "awaiting_gate")
        self.assertEqual(set(self.ran()), set(PROJECT_SUITES))
        self.assertTrue(HIGH_RISK_SUITES < set(self.ran()))
        plan = self.ledger(6)["active"]["evidence_plan"]
        self.assertFalse(plan["narrowed"])
        browser = [c["id"] for c in plan["checks"] if c["browser"]]  # "missing browser evidence" is a criterion
        self.assertEqual(browser, ["tests/test_companion_ui.py"])
        # Its browser criterion is proved by the bound test only; without the binding the plan has a gap.
        self.assertEqual([b["tests"] for b in plan["requirements"][0]["behaviour"]], [["T.test_widget"]])
        gaps = task_evidence.derive(todo_ticket(6, **TASK_93), {"validation": PROJECT_PROFILE}, self.repo)["gaps"]
        self.assertTrue(any("binds no browser test" in g and '"AC7"' in g for g in gaps), gaps)
        # A UI word in a high-risk definition never narrows it, with or without intake gate statements.
        mixed = {**TASK_93, "acceptance_criteria": TASK_93["acceptance_criteria"] + [
            "The queue panel layout holds at desktop and narrow widths. " + GATE_INTAKE]}
        self.assertEqual(te.validation_scope(todo_ticket(7, **mixed))["kind"], "behaviour")

    def test_task_106_presentation_only_is_narrowed_but_its_changed_files_still_escalate(self):
        self.assertEqual(te.validation_scope(todo_ticket(8, **TASK_106))["kind"], "ui")
        # Without the presentation-only declaration the same approval/worker/recovery words keep the whole profile,
        # and a declared presentation change naming a Python module is never narrowed.
        undeclared = {**TASK_106, "scope": {"summary": "Change approval and recovery handling for workers."}}
        self.assertEqual(te.validation_scope(todo_ticket(8, **undeclared))["kind"], "behaviour")
        named = {**TASK_106, "acceptance_criteria": TASK_106["acceptance_criteria"] + ["Retry in task_queue.py."]}
        self.assertEqual(te.validation_scope(todo_ticket(8, **named))["kind"], "behaviour")
        # Declared presentation-only but explicitly changing frontend approval/API decision handling (app.js alone,
        # which the changed-file check accepts): the whole profile, approval placement included, still runs.
        mixed = {**TASK_106, "acceptance_criteria": TASK_106["acceptance_criteria"] + [
            "Change the approval decision handling so a stale API decision is refused."]}
        self.assertEqual(te.validation_scope(todo_ticket(8, **mixed))["kind"], "behaviour")
        self.assertEqual(te.proportional_validation(PROJECT_PROFILE, todo_ticket(8, **mixed)), PROJECT_PROFILE)
        self.changes[8] = ["harmony/task-board/static/app.js", "harmony/task_queue.py"]
        self.queued(8, **TASK_106)
        invoke, calls = self.genuine()
        state = te.run_worker(self.board_obj(), 8, "8-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual((state, self.suite_runs), ("stopped", []))
        self.assertEqual(self.collections(8)[-1]["outcome"], "beyond_scope")
        self.assertIn("harmony/task_queue.py", self.ledger(8)["active"]["recovery"]["events"][-1]["reason"])

    def test_gate_statements_are_ignored_only_when_they_list_nothing_but_gated_actions(self):
        css = "Make the queue panel narrower at desktop widths."
        for gate in (GATE_INTAKE, "No merge, push or deployment authorized.", "No commits or release authorized."):
            with self.subTest(gate=gate):
                self.assertEqual(te.validation_scope(todo_ticket(5, title=css, scope={"summary": gate},
                                                                 acceptance_criteria=[css]))["kind"], "ui")
        for behaviour in ("No task starts unless its approval is authorized.", "No worker runs without approval.",
                          "Keep the authorization check.", "Change server.py widths"):
            with self.subTest(behaviour=behaviour):
                self.assertEqual(te.validation_scope(todo_ticket(5, title=css, scope={"summary": behaviour},
                                                                 acceptance_criteria=[css]))["kind"], "behaviour")

    def test_unchanged_evidence_is_reused_and_stale_evidence_is_rejected_with_its_reason(self):
        self.changes[5] = ["app.css"]
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events("Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(
                    {"verdict": next(reviews), "summary": "AC1: alignment"})), 0
            return claude_events(), 0
        self.assertEqual(self.replay(5, TASK_75, reply=reply), "awaiting_gate")
        self.assertEqual(self.ran(), ["test_companion_ui.py"])  # the correction left the checkout unchanged
        first, second = self.collections(5)
        self.assertEqual((first["executed"], first["reasons"]["tests/test_companion_ui.py"]),
                         (["tests/test_companion_ui.py"], "ran: no earlier result"))
        self.assertEqual((second["executed"], second["reused"]), ([], ["tests/test_companion_ui.py"]))
        self.assertTrue(second["reasons"]["tests/test_companion_ui.py"].startswith("reused: unchanged checkout"))
        self.assertEqual(second["elapsed_s"], 0)

        plan, known = self.ledger(5)["active"]["evidence_plan"], self.ledger(5)["validation_evidence"]
        self.tree = "tree-2"  # any real change makes the pass stale
        stale = task_evidence.collect(self.board_obj(), 5, "5-w1", plan, {}, known, lock_fd=None, now="n")
        self.assertEqual(stale["reused"], [])
        self.assertEqual(stale["metrics"]["reasons"]["tests/test_companion_ui.py"],
                         "ran: the checkout changed since it passed")
        self.assertEqual(task_evidence.account(plan, known, lambda: "tree-2")[0]["state"], "stale")
        changed = {**plan, "checks": [{**plan["checks"][0], "sha": "other-profile"}]}
        rerun = task_evidence.collect(self.board_obj(), 5, "5-w1", changed, {}, stale["results"], lock_fd=None, now="n")
        self.assertEqual(rerun["metrics"]["reasons"]["tests/test_companion_ui.py"],
                         "ran: the check changed since its earlier result")

    def test_missing_browser_evidence_is_collected_by_validation_not_a_code_correction(self):
        self.changes[5] = ["app.css"]
        self.suite_outputs = [SKIPPED]  # jsdom was unavailable for the first run
        invoke, calls = self.genuine()
        self.queued(5, **TASK_75)
        te.run_worker(self.board_obj(), 5, "5-w1", self.launches[0][2], runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])  # no correction round consumed
        recovery = self.ledger(5)["active"]["recovery"]
        self.assertEqual((recovery["validation_retries"], recovery["events"][0]["kind"]), (1, "validation_retry"))
        self.assertIn("browser checks were skipped", recovery["events"][0]["reason"])
        self.assertEqual([(r["outcome"], r["validation_retries_used"]) for r in self.collections(5)],
                         [("missing", 0), ("passed", 1)])

    def delivered(self, task_id: int) -> None:
        """The replay's reviewed result is served and verified, so the queue may advance past it."""
        self.run_checkout()
        self.assertEqual(task_evidence.verify_served(self.board_obj(), task_id, now="now")["state"], "verified")

    def test_before_and_after_suite_executions_and_elapsed_validation_time(self):
        self.changes.update({5: ["app.css"], 6: ["app.css"]})
        self.assertEqual(self.replay(5, TASK_75, before=True), "awaiting_gate")
        before = self.collections(5)[0]
        self.delivered(5)
        self.assertEqual(self.replay(6, TASK_75), "awaiting_gate")
        after = self.collections(6)[0]
        self.delivered(6)
        self.assertEqual((len(before["executed"]), before["tests_executed"], before["elapsed_s"]), (8, 538, 429.785))
        self.assertEqual((len(after["executed"]), after["tests_executed"], after["elapsed_s"]), (1, 61, 76.107))
        self.assertEqual(after["selected"], after["executed"])  # what was selected is exactly what ran
        # The high-risk replay keeps its full cost: nothing was saved by dropping a relevant check.
        self.assertEqual(self.replay(7, TASK_93), "awaiting_gate")
        self.assertEqual(self.collections(7)[0]["tests_executed"], 538)

    def test_a_correction_reruns_only_the_suites_its_change_can_affect(self):
        # A small behaviour task: the whole profile is planned. Its retry module is imported by the kickoff and UI
        # suites, and the readiness suite imports the kickoff suite's module; no other suite loads or names either.
        (self.repo / "harmony").mkdir(exist_ok=True)
        (self.repo / "harmony" / "retry.py").write_text("LIMIT = 1\n")
        (self.repo / "tests" / "test_task_kickoff.py").write_text("from harmony import retry\n# simulation\n")
        (self.repo / "tests" / "test_task_readiness.py").write_text("from test_task_kickoff import retry\n")
        with (self.repo / "tests" / "test_companion_ui.py").open("a") as handle:
            handle.write("from harmony import retry\n")
        self.changes[5] = ["harmony/retry.py", "tests/test_task_kickoff.py"]
        base = mock.patch.object(task_evidence, "BASE", lambda board, task_id: "base-1")
        base.start()
        self.addCleanup(base.stop)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events("Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(
                    {"verdict": next(reviews), "summary": "AC1: the retry is not asserted"})), 0
            if spec["role"] == "correction":  # the correction adds the missing assertion to one test module
                with (self.repo / "tests" / "test_task_kickoff.py").open("a") as handle:
                    handle.write("assert retry.LIMIT == 1\n")
                self.tree = "tree-2"
            return claude_events(), 0
        small = {"title": "Retry a dropped queue entry once",
                 "scope": {"summary": "Retry a dropped queue entry once instead of parking it."},
                 "acceptance_criteria": ["A dropped queue entry is retried once."]}
        self.assertEqual(self.replay(5, small, reply=reply), "awaiting_gate")
        first, second = self.collections(5)
        suites = [f"tests/{p}" for p in PROJECT_SUITES]
        rerun = ["tests/test_task_readiness.py", "tests/test_task_kickoff.py"]
        chosen = rerun + ["tests/test_companion_ui.py"]
        idle = sorted(s for s in suites if s not in chosen)
        # The first collection runs only the suites the task's change can affect; the other five need no evidence.
        self.assertEqual((first["selected"], first["executed"], first["reused"], first["unselected"]),
                         (chosen, chosen, [], idle))
        self.assertEqual(first["invocations"], {"planned": 8, "selected": 3, "executed": 3, "reused": 0,
                                                "phase_reused": 0, "not_selected": 5, "repeated": 0, "phase": 0,
                                                "phase_unconfirmed": 0, "reviewer": 0, "reviewer_unconfirmed": 0})
        for suite in rerun:
            self.assertEqual(first["reasons"][suite], "ran: no earlier result; this task's change touches what it "
                                                      "imports, names or tests (harmony/retry.py, "
                                                      "tests/test_task_kickoff.py)")
        for suite in idle:
            self.assertEqual(first["reasons"][suite], "not selected: none of the 2 files this task changes since its "
                                                      "branch base (harmony/retry.py, tests/test_task_kickoff.py) is "
                                                      "imported, named or tested by this suite")
        self.assertEqual((second["selected"], second["executed"]), (chosen, rerun))
        self.assertEqual((second["reused"], second["unselected"]), (["tests/test_companion_ui.py"], idle))
        self.assertEqual(second["invocations"], {"planned": 8, "selected": 3, "executed": 2, "reused": 1,
                                                 "phase_reused": 0, "not_selected": 5, "repeated": 0, "phase": 0,
                                                 "phase_unconfirmed": 0, "reviewer": 0, "reviewer_unconfirmed": 0})
        self.assertEqual(len(self.ran()), 5)  # 16 when every suite ran initially and again after the correction
        for suite in rerun:  # the readiness suite imports the changed test module, so it reruns too
            self.assertEqual(second["reasons"][suite], "ran: the change since it passed touches what it imports, "
                                                       "names or tests (tests/test_task_kickoff.py)")
        self.assertTrue(second["reasons"]["tests/test_companion_ui.py"].startswith("reused: passed "))
        self.assertIn("(tests/test_task_kickoff.py) is imported, named or tested by this suite",
                      second["reasons"]["tests/test_companion_ui.py"])
        # What the writer and then the correction ran themselves is recorded beside Harmony's own runs.
        self.assertEqual((len(first["phase_runs"]), len(second["phase_runs"])), (1, 1))
        # The reviewer is told what was not selected and why, and nothing unselected counts as missing evidence.
        plan = self.ledger(5)["active"]["evidence_plan"]
        self.assertEqual(sorted(plan["unselected"]), idle)
        self.assertEqual([r["id"] for r in task_evidence.account(plan, self.ledger(5)["validation_evidence"],
                                                                 lambda: "tree-2")], chosen)
        note = task_evidence.prompt_note("reviewer", plan, {}, self.repo)
        self.assertIn("Harmony did not select these checks, because this change does not reach anything their tests "
                      "name or read", note)
        # The reused pass is recorded as holding for this checkout, with what it was judged unaffected by.
        evidence = self.ledger(5)["validation_evidence"]["tests/test_companion_ui.py"]
        self.assertEqual((evidence["fingerprint"], evidence["reused"]["passed_on"], evidence["reused"]["unaffected_by"]),
                         ("tree-2", "tree-1", ["tests/test_task_kickoff.py"]))
        self.assertEqual(self.ledger(5)["validation_evidence"]["tests/test_task_kickoff.py"]["fingerprint"], "tree-2")
        # Without a branch base the change since cannot be established: every suite reruns, as before.
        plan, known = self.ledger(5)["active"]["evidence_plan"], self.ledger(5)["validation_evidence"]
        self.tree = "tree-3"
        with mock.patch.object(task_evidence, "BASE", lambda board, task_id: None):
            again = task_evidence.collect(self.board_obj(), 5, "5-w1", plan, {}, known, lock_fd=None, now="n")
        self.assertEqual((again["reused"], len(again["metrics"]["executed"])), ([], 8))

    def test_a_pass_on_another_runtime_is_never_reused_across_a_change(self):
        (self.repo / "harmony").mkdir(exist_ok=True)
        (self.repo / "harmony" / "retry.py").write_text("LIMIT = 1\n")
        self.changes[5] = ["harmony/retry.py"]
        plan = task_evidence.derive(todo_ticket(5), {"validation": PROJECT_PROFILE}, self.repo)
        board = self.board_obj()
        with mock.patch.object(task_evidence, "BASE", lambda board, task_id: "base-1"):
            earlier = task_evidence.change_manifest(board, 5)
            (self.repo / "harmony" / "retry.py").write_text("LIMIT = 2\n")  # no suite imports or names it
            known = {c["id"]: {"id": c["id"], "command": c["command"], "state": "passed", "fingerprint": "tree-0",
                               "check_sha": c["sha"], "manifest": earlier, "runtime": "client-1", "at": "then",
                               "summary": "OK", "log": "x.log"} for c in plan["checks"]}
            for runtime, reused in (("client-1", 8), ("client-2", 0), (None, 0)):
                with mock.patch.object(task_evidence, "RUNTIME", lambda root, settings: runtime):
                    got = task_evidence.collect(board, 5, "5-w1", plan, {}, known, lock_fd=None, now="n")
                self.assertEqual(len(got["reused"]), reused, runtime)
        self.assertTrue(all(why.endswith("on a runtime or configuration other than this one")
                            for why in collected_reasons(self, "client-2", plan, known)))

    def test_phase_commands_are_counted_but_do_not_certify_validation(self):
        # The small task and correction above, but the correction runs the kickoff suite's own command twice after
        # its last edit and it passes; the reviewer then runs the readiness suite itself.
        (self.repo / "harmony").mkdir(exist_ok=True)
        (self.repo / "harmony" / "retry.py").write_text("LIMIT = 1\n")
        (self.repo / "tests" / "test_task_kickoff.py").write_text("from harmony import retry\n# simulation\n")
        (self.repo / "tests" / "test_task_readiness.py").write_text("from test_task_kickoff import retry\n")
        with (self.repo / "tests" / "test_companion_ui.py").open("a") as handle:
            handle.write("from harmony import retry\n")
        self.changes[5] = ["harmony/retry.py", "tests/test_task_kickoff.py"]
        base = mock.patch.object(task_evidence, "BASE", lambda board, task_id: "base-1")
        base.start()
        self.addCleanup(base.stop)
        kickoff = te.validation_command({"directory": "tests", "pattern": "test_task_kickoff.py"})
        readiness = te.validation_command({"directory": "tests", "pattern": "test_task_readiness.py"})
        reviews = iter(["fail", "pass"])
        reviewer_runs = iter([[], [{"type": "item.completed", "item": {
            "id": "item_c", "type": "command_execution", "command": f"bash -lc '{readiness}'", "exit_code": 0,
            "aggregated_output": "Ran 5 tests in 0.1s\n\nOK\n"}}]])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                events = codex_events("Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps(
                    {"verdict": next(reviews), "summary": "AC1: the retry is not asserted"}))
                return events[:1] + next(reviewer_runs) + events[1:], 0
            if spec["role"] == "correction":
                with (self.repo / "tests" / "test_task_kickoff.py").open("a") as handle:
                    handle.write("assert retry.LIMIT == 1\n")
                self.tree = "tree-2"
                return [edit_event("tests/test_task_kickoff.py"),
                        *bash_events("k1", f"cd {self.repo} && {kickoff} 2>&1 | tail -5; {kickoff}",
                                     "Ran 4 tests in 0.2s\n\nOK\nRan 4 tests in 0.2s\n\nOK"),
                        *bash_events("k2", "git status --short", " M tests/test_task_kickoff.py"),
                        *bash_events("k3", f"echo '{kickoff}; {kickoff}'", f"{kickoff}; {kickoff}"),
                        *claude_events()], 0
            return claude_events(), 0
        small = {"title": "Retry a dropped queue entry once",
                 "scope": {"summary": "Retry a dropped queue entry once instead of parking it."},
                 "acceptance_criteria": ["A dropped queue entry is retried once."]}
        self.assertEqual(self.replay(5, small, reply=reply), "awaiting_gate")
        first, second = self.collections(5)
        self.assertEqual(first["executed"], ["tests/test_task_readiness.py", "tests/test_task_kickoff.py",
                                             "tests/test_companion_ui.py"])
        # A piped phase command is counted, but only the coordinator can certify the checkout.
        self.assertEqual(second["executed"], ["tests/test_task_readiness.py", "tests/test_task_kickoff.py"])
        self.assertEqual(second["phase_reused"], [])
        self.assertEqual(second["reused"], ["tests/test_companion_ui.py"])
        self.assertEqual(second["invocations"], {"planned": 8, "selected": 3, "executed": 2, "reused": 1,
                                                 "phase_reused": 0, "not_selected": 5, "repeated": 1, "phase": 2,
                                                 "phase_unconfirmed": 0, "reviewer": 1, "reviewer_unconfirmed": 0})
        self.assertEqual(first["invocations"]["reviewer"], 0)
        evidence = self.ledger(5)["validation_evidence"]["tests/test_task_kickoff.py"]
        self.assertEqual((evidence["state"], evidence["fingerprint"]), ("passed", "tree-2"))
        self.assertNotIn("from_phase", evidence)

    def test_an_old_phase_pass_is_not_current_evidence(self):
        plan = task_evidence.derive(todo_ticket(5), {"validation": PROJECT_PROFILE}, self.repo)
        check = next(c for c in plan["checks"] if c["id"] == "tests/test_task_kickoff.py")
        result = {"state": "passed", "fingerprint": "tree-1", "check_sha": check["sha"]}
        self.assertTrue(task_evidence.current_records(plan, {check["id"]: result}, "tree-1"))
        self.assertFalse(task_evidence.current_records(
            plan, {check["id"]: {**result, "from_phase": "unattested-run"}}, "tree-1"))

    def test_a_check_the_coordinator_runs_for_the_writer_is_reused_before_review(self):
        self.changes[5] = ["tests/test_task_kickoff.py"]
        command = te.validation_command({"directory": "tests", "pattern": "test_task_kickoff.py"})

        def reply(n, spec):
            if spec["role"] == "reviewer":
                self.assertIn("collected by Harmony at writing phase", spec["prompt"])
                return codex_events("Reviewed.\n" + te.VERDICT_MARK + ' {"verdict":"pass","summary":"Verified."}'), 0
            self.assertIn(command_tee.VALIDATION_SOCKET_ENV, spec["environment"])
            invocation = [sys.executable, "-B", str(te.PACKAGE / "command_tee.py"), command]
            env = {**os.environ, **spec["environment"]}
            first = subprocess.run(invocation, cwd=self.repo, env=env, capture_output=True, text=True, check=True)
            again = subprocess.run(invocation, cwd=self.repo, env=env, capture_output=True, text=True, check=True)
            self.assertIn("Ran ", first.stdout)
            # Task 113: the result and failing-test details, never the passing lines; the log is named for the rest.
            self.assertTrue(first.stdout.startswith("Harmony ran this check: passed ("), first.stdout)
            self.assertRegex(first.stdout, r"Full output: \S*executions/5/5-w1-validate-test_task_kickoff-\w+\.log\]")
            self.assertNotIn("... ok", first.stdout)
            self.assertIn("Harmony reused", again.stdout)
            for suffix in (" 2>&1 | tail -60", " 2>&1 | grep -v '^127.0.0.1\\|^\\.127' | tail -30"):
                wrapped = subprocess.run(invocation[:-1] + [command + suffix], cwd=self.repo, env=env,
                                         capture_output=True, text=True, check=True)
                self.assertIn("Harmony reused", wrapped.stdout)
            # As a Codex phase's .zshenv hook hands the same command over (`<shell> -l -c <command>`), the tee asks
            # the coordinator too (Codex reviews only, ROLE_PROVIDERS; the tee does not depend on that).
            hooked = subprocess.run(invocation[:-1] + ["/bin/zsh", "-l", "-c", command], cwd=self.repo, env=env,
                                    capture_output=True, text=True, check=True)
            self.assertIn("Harmony reused", hooked.stdout)
            return [*bash_events("k1", command, first.stdout), *bash_events("k2", command, again.stdout),
                    *claude_events()], 0

        task = {"title": "Adjust queue reporting", "scope": {"summary": "Adjust the queue reporting check."},
                "acceptance_criteria": ["The queue continues to report its state."]}
        # A shell prefix the user set themselves (this suite may run inside a Claude Code session) is theirs and
        # keeps the tee out of a Claude phase; the phase under test gets Harmony's own.
        with mock.patch.object(task_evidence, "BASE", return_value="base-1"), mock.patch.dict(os.environ):
            for name in (command_tee.PREFIX_ENV, command_tee.LOG_ENV):
                os.environ.pop(name, None)
            self.assertEqual(self.replay(5, task, reply=reply), "awaiting_gate")
        result = self.collections(5)[0]
        check_id = "tests/test_task_kickoff.py"
        self.assertEqual(self.ran(), ["test_task_kickoff.py"])
        self.assertEqual((result["executed"], result["phase_reused"]), ([], [check_id]))
        self.assertEqual((result["invocations"]["phase"], result["invocations"]["repeated"],
                          result["invocations"]["phase_unconfirmed"]), (1, 0, 0))

    def test_managed_display_wrappers_keep_failures_and_reject_other_shell_work(self):
        command = "python3 -B -m unittest discover -s tests -p test_widget.py"
        for suffix in (" | grep OK|touch /tmp/x", " | grep OK extra_file", " | tail -1; true"):
            self.assertIsNone(command_tee.validation_command(command + suffix, [command]))
        wrapped = command + " 2>&1 | grep -v '^127.0.0.1\\|^\\.127' | tail -30"
        self.assertEqual(command_tee.validation_command(wrapped, [command]), command)
        with mock.patch.dict(os.environ, {command_tee.VALIDATION_SOCKET_ENV: "socket"}), \
                mock.patch.object(command_tee, "request_validation", return_value={"output": "FAILED\n", "exit_code": 1}), \
                mock.patch.object(command_tee, "_write_all") as output:
            self.assertEqual(command_tee.main([wrapped]), 1)
            output.assert_called_once_with(1, b"FAILED\n")

    def test_a_criterion_deferred_to_another_task_asks_this_one_for_no_proof(self):
        # Task 110's AC8 deferrals, as saved: its UI consistency is Task 111's, so it needs no browser evidence.
        ticket = todo_ticket(10, title="Apply the shared policy", acceptance_criteria=[
            "Apply and verify the policy. Automatic completion remains #105's responsibility and UI/chat approval "
            "consistency remains #111's."])
        plan = task_evidence.derive(ticket, {"validation": PROJECT_PROFILE}, self.repo)
        self.assertEqual(plan["browser_criteria"], [])
        self.assertFalse([gap for gap in plan["gaps"] if "browser" in gap])
        # The same words as the task's own criterion still ask for that proof.
        own = todo_ticket(11, title="Approval consistency", acceptance_criteria=[
            "UI/chat approval consistency remains intact when an approval is decided."])
        self.assertTrue(task_evidence.derive(own, {"validation": PROJECT_PROFILE}, self.repo)["browser_criteria"])


def collected_reasons(case, runtime, plan, known) -> list[str]:
    """Why each check ran in one collection of `plan` on `runtime`, with a branch base."""
    with mock.patch.object(task_evidence, "BASE", lambda board, task_id: "base-1"), \
            mock.patch.object(task_evidence, "RUNTIME", lambda root, settings: runtime):
        got = task_evidence.collect(case.board_obj(), 5, "5-w1", plan, {}, known, lock_fd=None, now="n")
    return [got["metrics"]["reasons"][cid] for cid in got["metrics"]["executed"]]


class SuiteSurface(unittest.TestCase):
    """What a suite can depend on, read from source: only a change outside it lets an earlier pass stand."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        for rel, text in {"pkg/__init__.py": "", "pkg/core.py": "from pkg import util\n", "pkg/util.py": "",
                          "pkg/cli.py": "", "pkg/lonely.py": "", "static/app.js": "", "docs/guide.md": "",
                          "tests/helper.py": "import pkg.core\n",
                          "tests/test_a.py": "import helper\nimport subprocess\n"
                                             "subprocess.run(['python3', '-m', 'pkg.cli'])\nopen('app.js')\n",
                          "tests/test_b.py": "", "tests/test_dynamic.py": "import importlib\n"
                                                                          "importlib.import_module(NAME)\n",
                          "tests/test_lists.py": "import os\nos.listdir(ROOT)\n"}.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)

    def affecting(self, pattern: str, delta: list[str]) -> list[str] | None:
        surface = task_evidence.suite_surface(self.root, "tests", pattern)
        return None if surface is None else task_evidence.affecting(surface, delta)

    def test_discovery_follows_nested_tests_and_package_initializers(self):
        package = self.root / "tests" / "nested"
        package.mkdir()
        (package / "__init__.py").write_text("from pkg import util\n")
        (package / "test_b.py").write_text("from pkg import lonely\n")
        self.assertEqual(self.affecting("test_b.py", ["pkg/util.py", "pkg/lonely.py", "pkg/cli.py"]),
                         ["pkg/util.py", "pkg/lonely.py"])

    def test_imports_named_files_and_modules_count_and_nothing_else_does(self):
        delta = ["pkg/__init__.py", "pkg/core.py", "pkg/util.py", "pkg/cli.py", "static/app.js", "tests/helper.py",
                 "tests/test_a.py", "pkg/lonely.py", "tests/test_b.py", "docs/guide.md"]
        # Transitive imports, package inits, a module named in a subprocess argv and a file it opens by name count.
        self.assertEqual(self.affecting("test_a.py", delta), delta[:7])
        self.assertEqual(self.affecting("test_b.py", delta), ["tests/test_b.py"])
        # An import computed at run time: what it depends on cannot be known, so nothing it ran is reused.
        self.assertIsNone(self.affecting("test_dynamic.py", delta))
        # A listing of a directory that cannot be told sees any file at all, a module included (it is in the listing
        # by name whether or not it runs), so nothing lets the suite's earlier pass stand.
        self.assertEqual(self.affecting("test_lists.py", delta), delta)

    def test_a_listing_of_a_known_directory_counts_every_file_there_and_a_module_added_to_it(self):
        (self.root / "tests" / "test_count.py").write_text(  # the finding: len(os.listdir('pkg')) changes with pkg/new.py
            "import os\nfrom pathlib import Path\nassert len(os.listdir('pkg')) == 4\n"
            "HERE = Path(__file__).parent\nlist(HERE.iterdir())\n")
        (self.root / "tests" / "test_cwd.py").write_text("import os\nos.listdir()\n")
        delta = ["pkg/new.py", "pkg/__init__.py", "tests/helper.py", "docs/guide.md", "static/app.js"]
        self.assertEqual(self.affecting("test_count.py", delta), ["pkg/new.py", "pkg/__init__.py", "tests/helper.py"])
        surface = task_evidence.suite_surface(self.root, "tests", "test_count.py")
        self.assertEqual((surface["paths"], surface["enumerates"]), ({"pkg/*", "tests/*"}, False))
        # A listing of the working directory, the project root, is every file.
        self.assertEqual(self.affecting("test_cwd.py", delta), delta)

    def test_imports_from_an_added_search_path_include_transitive_project_dependencies(self):
        (self.root / "src").mkdir()
        (self.root / "logic.py").write_text("VALUE = 99\n")
        (self.root / "src" / "logic.py").write_text("import helper\ndef value():\n    return helper.VALUE\n")
        (self.root / "src" / "helper.py").write_text("VALUE = 1\n")
        (self.root / "tests" / "test_src.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
            "import logic\nassert logic.value() == 1\n")
        surface = task_evidence.suite_surface(self.root, "tests", "test_src.py")
        self.assertIsNotNone(surface)
        self.assertTrue({"src/logic.py", "src/helper.py"} <= surface["files"])
        self.assertEqual(task_evidence.affecting(surface, ["src/helper.py", "pkg/lonely.py", "docs/guide.md"]),
                         ["src/helper.py"])

    def test_dependency_analysis_is_bounded_work_and_a_name_bound_in_terms_of_itself_is_settled_once(self):
        # Thirty names each bound two ways in terms of the one before: every binding followed again for each
        # name it is reached from would be 2^30 steps; each name settled once ("no" included) is linear.
        chain = "".join(f"    self.p{i} = self.p{i - 1}.parent\n    self.p{i} = self.p{i - 1} / 'x'\n"
                        for i in range(1, 31))
        unanchored = ("from pathlib import Path\ndef build(self, scratch, n):\n    self.p0 = Path(scratch)\n"
                      + chain + "    open(f'{self.p30}/{n}.json')\n")
        (self.root / "tests" / "test_deep.py").write_text(unanchored)
        delta = ["docs/x.json", "pkg/lonely.py"]
        began = time.monotonic()
        # The project-anchor walk settles this chain as false. The separate, depth-limited path analysis
        # conservatively keeps a matching file when it cannot resolve the deep expression.
        tree = task_evidence.ast.parse(unanchored)
        self.assertFalse(task_evidence._project_anchor(tree, task_evidence._name_bindings(tree), {}))
        self.assertEqual(self.affecting("test_deep.py", delta), ["docs/x.json"])
        self.assertLess(time.monotonic() - began, 5, "a settled name is never followed again")
        # Bound first in terms of the end of its own chain, then to the project's own location: the cycle is
        # skipped while open and settles with the name it returns to, and the chain then reaches every .json file.
        (self.root / "tests" / "test_deep.py").write_text(
            unanchored.replace("Path(scratch)", "self.p30.parent") + "    self.p0 = Path(__file__).parent\n")
        self.assertEqual(self.affecting("test_deep.py", delta), ["docs/x.json"])
        # Past the bounded work, a file's dependencies are unknown (its suite then runs), with why, never waited for.
        unknown = {}
        with mock.patch.object(task_evidence, "MAX_SURFACE_STEPS", 50):
            self.assertIsNone(task_evidence.suite_surface(self.root, "tests", "test_deep.py", unknown=unknown))
        self.assertIn("more than 50 analysis steps", unknown["why"])
        with mock.patch.object(task_evidence, "SURFACE_TIMEOUT_S", -1.0):
            unknown = {}
            self.assertIsNone(task_evidence.suite_surface(self.root, "tests", "test_a.py", unknown=unknown))
        self.assertIn("longer than", unknown["why"])

    def test_this_checkout_s_own_suites_are_analysed_within_the_bound(self):
        # The finding: the Companion UI suite's surface stalled, and task_branches.py alone took over 30 s.
        root = Path(__file__).resolve().parents[3]
        began = time.monotonic()
        refs = task_evidence._python_refs((root / "harmony" / "task_branches.py").read_text(encoding="utf-8"),
                                          "harmony/task_branches.py")
        elapsed = time.monotonic() - began
        self.assertIsNotNone(refs, "task_branches.py is readable statically")
        self.assertLess(elapsed, 10, f"task_branches.py took {elapsed:.1f} s")
        began = time.monotonic()
        unknown = {}
        surface = task_evidence.suite_surface(root, "harmony/task-board/tests", "test_companion_ui.py", unknown=unknown)
        elapsed = time.monotonic() - began
        self.assertLess(elapsed, task_evidence.SURFACE_TIMEOUT_S + 5, f"the surface took {elapsed:.1f} s: {unknown}")
        self.assertIsNotNone(surface, f"the Companion UI suite's surface is known ({unknown})")
        self.assertIn("harmony/task-board/server.py", surface["files"])

    def test_a_computed_file_name_is_a_pattern_and_an_unreadable_dependency_is_unknown(self):
        (self.root / "tests" / "fixtures").mkdir()
        (self.root / "tests" / "fixtures" / "case_one.json").write_text("{}")
        (self.root / "tests" / "test_fixture.py").write_text(
            "from pathlib import Path\nNAME = 'one'\nPath(f'fixtures/case_{NAME}.json').read_text()\n"
            "Path(__file__).with_suffix('.snap')\n")
        (self.root / "tests" / "test_loader.py").write_text(  # code loaded from a path computed at run time
            "import runpy\nfrom pathlib import Path\ndef load(location):\n    runpy.run_path(location)\n"
            "load(Path(__file__).parent / 'plugins' / NAME)\n")
        delta = ["tests/fixtures/case_one.json", "tests/fixtures/other.json", "tests/test_fixture.snap",
                 "docs/guide.md"]
        # Any file the computed name may be counts, and nothing else does.
        self.assertEqual(self.affecting("test_fixture.py", delta), ["tests/fixtures/case_one.json",
                                                                   "tests/test_fixture.snap"])
        # Loaded code is a read of its location, counted where that location is assembled: known, not unknown, so a
        # suite reaching such a loader (a dynamic adapter loader) is still selected by what it can load.
        self.assertEqual(self.affecting("test_loader.py", [*delta, "tests/plugins/adapter.py", "pkg/lonely.py"]),
                         ["tests/plugins/adapter.py"])
        # A file it depends on that cannot be read whole may name anything: nothing it ran is reused.
        with mock.patch.object(task_evidence, "MAX_SURFACE_BYTES", 8):
            self.assertIsNone(self.affecting("test_a.py", delta))
        helper = self.root / "tests" / "helper.py"
        helper.chmod(0)
        self.addCleanup(helper.chmod, 0o644)
        if not os.access(helper, os.R_OK):  # an unreadable file is unknown, never an empty one
            self.assertIsNone(self.affecting("test_a.py", delta))

    def test_a_same_named_copy_git_ignores_is_never_followed(self):
        # A setuptools build/lib copy of the package: same file names, and one it cannot read statically.
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        (self.root / ".gitignore").write_text("build/\n")
        for rel, text in {"build/lib/pkg/core.py": "import importlib\nimportlib.import_module(NAME)\n",
                          "build/lib/pkg/__init__.py": "", "tests/test_named.py": "import pkg.core\n'core.py'\n"}.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)
        delta = ["pkg/core.py", "pkg/util.py", "pkg/lonely.py"]
        # Known, not unknown: the copy that cannot be read statically is never one the suite runs.
        self.assertEqual(self.affecting("test_named.py", delta), ["pkg/core.py", "pkg/util.py"])
        # Untracked project files still count; only what Git ignores is left out.
        self.assertIn("tests/helper.py", task_evidence._project_index(self.root)["helper.py"])
        self.assertNotIn("build/lib/pkg/core.py", task_evidence._project_index(self.root)["core.py"])

    def test_a_read_of_a_computed_name_from_a_project_location_reaches_every_file_there(self):
        (self.root / "static" / "sub").mkdir(parents=True)
        (self.root / "static" / "sub" / "x.css").write_text("")
        (self.root / "tests" / "test_static.py").write_text(
            "from pathlib import Path\nimport tempfile\n"
            "STATIC = Path(__file__).resolve().parents[1] / 'static'\n"
            "def page(name):\n    return (STATIC / name).read_text()\n"
            "def scratch(name):\n    return (Path(tempfile.mkdtemp()) / name).read_text()\n"
            "def written(name):\n    (STATIC / name).write_text('x')\n    open(STATIC / name, 'w')\n")
        (self.root / "tests" / "test_docs.py").write_text("def doc(name):\n    return open(f'docs/{name}').read()\n")
        (self.root / "tests" / "test_server.py").write_text("import serve\n")
        (self.root / "tests" / "serve.py").write_text(  # the module the suite imports reads it, not the test
            "import os\nHERE = os.path.dirname(__file__)\n"
            "def body(name):\n    with open(os.path.join(HERE, 'files', name), 'rb') as f:\n        return f.read()\n")
        delta = ["static/app.js", "static/sub/x.css", "docs/guide.md", "pkg/lonely.py", "tests/files/a.txt"]
        # Every file under the directory it reads by a computed name, and nothing else.
        self.assertEqual(self.affecting("test_static.py", delta), ["static/app.js", "static/sub/x.css"])
        self.assertEqual(self.affecting("test_docs.py", delta), ["docs/guide.md"])
        self.assertEqual(self.affecting("test_server.py", delta), ["tests/files/a.txt"])
        # The known temporary directory is outside the checkout and a write reads nothing.
        surface = task_evidence.suite_surface(self.root, "tests", "test_static.py")
        self.assertEqual((surface["paths"], surface["patterns"]), ({"static/*"}, set()))
        # A computed read whose directory cannot be told may be any project file of that name.
        (self.root / "tests" / "test_any.py").write_text(
            "from config import ROOT\ndef load(name):\n    return (ROOT / name).read_text()\n")
        self.assertEqual(self.affecting("test_any.py", delta), delta)
        # A read of a path its caller passes is whatever a caller assembles: nothing, until one assembles a project
        # path, and then every file that path may be.
        reader = "from pathlib import Path\ndef load(name):\n    return Path(name).read_text()\n"
        parameter = self.root / "tests" / "test_parameter.py"
        parameter.write_text(reader)
        self.assertEqual(self.affecting("test_parameter.py", delta), [])
        parameter.write_text(reader + "load('docs/' + KIND)\n")
        self.assertEqual(self.affecting("test_parameter.py", delta), ["docs/guide.md"])
        parameter.write_text(reader + "HERE = Path(__file__).parent\nload(str(HERE) + '/files/' + KIND)\n")
        self.assertEqual(self.affecting("test_parameter.py", delta), delta)
        parameter.write_text(reader + "import os\nload(os.path.join(os.getcwd(), 'pkg', KIND))\n")
        self.assertEqual(self.affecting("test_parameter.py", delta), ["pkg/lonely.py"])

    def test_two_checkouts_of_one_base_differ_exactly_where_their_changes_differ(self):
        earlier = {"base": "b", "files": {"a.py": "100644 1", "gone.py": None, "reverted.py": "100644 2"}}
        now = {"base": "b", "files": {"a.py": "100644 1", "gone.py": None, "new.py": "100644 3"}}
        self.assertEqual(task_evidence.change_between(earlier, now), ["new.py", "reverted.py"])
        self.assertIsNone(task_evidence.change_between(earlier, {**now, "base": "other"}))
        self.assertIsNone(task_evidence.change_between(None, now))


# Task 112's approved profile and its actual change, as the proportionality audit recorded them
# (.workflow/evidence/task-112/validation-proportionality-audit.json): every suite was selected and run.


class ProportionalSelection(unittest.TestCase):
    """A check runs for a concrete reason: its test code changed, its tests name a definition the change touches in
    a module it loads, or it names or reads a changed file specifically. Shared code every suite loads, or a listing
    any file fits, is not one by itself (Task 104's selection repair, after Task 112's eight-suite pass)."""

    BASE = {"pkg/__init__.py": "",
            "pkg/shared.py": "import os\n\nLIMIT = 1\n\n\ndef alpha():\n    return LIMIT\n\n\n"
                             "def beta():\n    return 'beta'\n\n\ndef _suffix():\n    return ''\n",
            "pkg/a.py": "from pkg import shared\n\n\ndef value():\n    return shared.alpha()\n",
            "pkg/b.py": "from pkg import shared\n\n\ndef render():\n    return 'b' + shared._suffix()\n",
            "static/app.js": "", "docs/guide.md": "", "docs/other.md": "",
            "tests/test_alpha.py": "import unittest\nfrom pkg import a, shared\n\n\nclass Alpha(unittest.TestCase):\n"
                                   "    def test_alpha(self):\n        self.assertEqual(a.value(), shared.alpha())\n",
            "tests/test_beta.py": "import unittest\nfrom pkg import b\n\n\nclass Beta(unittest.TestCase):\n"
                                  "    def test_render(self):\n        self.assertEqual(b.render(), 'b')\n",
            "tests/test_page.py": "import os\nimport unittest\nfrom pkg import shared\n"
                                  "LISTED = os.listdir(os.environ.get('SCRATCH', '.'))\n"
                                  "PAGE = open('static/app.js').read()\nGUIDE = open('docs/guide.md').read()\n"}

    def setUp(self) -> None:
        self.root, workflow = (Path(tempfile.mkdtemp()).resolve() for _ in range(2))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, workflow, True)
        self.write(self.BASE)
        run_git(self.root, "init", "-q")
        run_git(self.root, "add", ".")
        run_git(self.root, "-c", "user.email=f@localhost", "-c", "user.name=F", "commit", "-qm", "base")
        self.base = run_git(self.root, "rev-parse", "HEAD").stdout.strip()
        self.board = mock.Mock(project_root=self.root, workflow=workflow)
        self.plan = task_evidence.derive(todo_ticket(5), {"validation": {"test_suites": [
            {"directory": "tests", "pattern": f"test_{n}.py"} for n in ("alpha", "beta", "page")]}}, self.root)
        self.runs = []

    def write(self, files: dict) -> None:
        for rel, text in files.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)

    def manifest(self) -> dict:
        changed = [line[3:] for line in run_git(self.root, "status", "--porcelain", "-uall").stdout.splitlines()]
        return {"base": self.base, "files": {rel: "100644 " + sha((self.root / rel).read_bytes()) for rel in changed}}

    def collect(self, known: dict | None = None, tree: str = "tree-1") -> dict:
        manifest = self.manifest()
        ran = {"exit_code": 0, "output": "Ran 1 test in 0.1s\n\nOK\n", "logged": False}
        with mock.patch.object(task_evidence, "MANIFEST", lambda board, task_id: manifest), \
                mock.patch.object(task_evidence, "FINGERPRINT", lambda root: tree), \
                mock.patch.object(task_evidence, "RUNTIME", lambda root, settings: "runtime-1"), \
                mock.patch.object(task_evidence, "RUN_SUITE", lambda spec: self.runs.append(spec["command"]) or ran):
            return task_evidence.collect(self.board, 5, "5-w1", self.plan, {}, known or {}, lock_fd=None, now="n")

    def test_a_shared_module_s_change_runs_only_the_suites_whose_tests_name_what_changed(self):
        alpha, beta, page = (f"tests/test_{n}.py" for n in ("alpha", "beta", "page"))
        # beta() changes: every suite loads pkg/shared.py, but no test names beta, so none is run for it.
        self.write({"pkg/shared.py": self.BASE["pkg/shared.py"].replace("'beta'", "'beta!'")})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([], [alpha, beta, page]))
        self.assertEqual(got["metrics"]["reasons"][beta],
                         "not selected: the 1 files this task changes since its branch base (pkg/shared.py) reach this "
                         "suite only broadly, not through anything its tests name: pkg/shared.py only through shared "
                         "code; its tests name none of the definitions changed there (beta) or anything using them")
        # alpha() changes too: the suite naming it runs, and its reason says what it names.
        self.write({"pkg/shared.py": self.BASE["pkg/shared.py"].replace("'beta'", "'beta!'").replace(
            "return LIMIT", "return LIMIT + 0")})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([alpha], [beta, page]))
        self.assertEqual(got["metrics"]["reasons"][alpha],
                         "ran: no earlier result; this task's change touches what it imports, names or tests "
                         "(pkg/shared.py); pkg/shared.py: its tests name alpha")
        # A comment changes no definition; a top-level import is a change of the whole module, so every suite
        # loading it runs, as before.
        self.write({"pkg/shared.py": "# note\n" + self.BASE["pkg/shared.py"]})
        self.assertEqual(self.collect()["metrics"]["executed"], [])
        self.write({"pkg/shared.py": "import json\n" + self.BASE["pkg/shared.py"]})
        self.assertEqual(self.collect()["metrics"]["executed"], [alpha, beta, page])

    def test_new_modules_documentation_files_and_listings_count_only_where_a_suite_names_or_reads_them(self):
        alpha, beta, page = (f"tests/test_{n}.py" for n in ("alpha", "beta", "page"))
        # A new module is reached through what imports it (alpha(), which test_alpha names) or names it.
        self.write({"pkg/fresh.py": "def made():\n    return 1\n",
                    "pkg/shared.py": self.BASE["pkg/shared.py"].replace(
                        "    return LIMIT\n", "    from pkg import fresh\n    return LIMIT + fresh.made() - 1\n")})
        got = self.collect()
        self.assertEqual(got["metrics"]["executed"], [alpha])
        for suite in (beta, page):
            self.assertIn("pkg/fresh.py only through shared code; its tests name none of the definitions changed "
                          "there (fresh)", got["metrics"]["reasons"][suite])
        run_git(self.root, "checkout", "-q", "--", ".")
        (self.root / "pkg" / "fresh.py").unlink()
        # Documentation counts only for the suite whose own tests name or read it; a listing of a directory no one
        # can tell (test_page's os.listdir) reaches every file but is no reason by itself; a named asset is one.
        self.write({"docs/guide.md": "changed\n", "docs/other.md": "changed\n"})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([page], [alpha, beta]))
        self.write({"docs/guide.md": "", "static/app.js": "changed\n"})
        self.assertEqual(self.collect()["metrics"]["executed"], [page])
        self.write({"static/app.js": "", "static/extra.txt": "new\n"})
        got = self.collect()
        self.assertEqual(got["metrics"]["executed"], [])
        self.assertIn("static/extra.txt only by a directory listing or a file pattern any file fits",
                      got["metrics"]["reasons"][page])

    def test_a_correction_reruns_only_what_its_own_change_reaches_and_reuses_the_rest(self):
        alpha, beta, page = (f"tests/test_{n}.py" for n in ("alpha", "beta", "page"))
        # The task changes alpha() and b.render(): the two suites naming them run, the page suite is not selected.
        self.write({"pkg/shared.py": self.BASE["pkg/shared.py"].replace("return LIMIT", "return LIMIT * 1"),
                    "pkg/b.py": self.BASE["pkg/b.py"].replace("'b'", "'b' * 1")})
        first = self.collect()
        self.assertEqual((first["metrics"]["executed"], first["metrics"]["unselected"]), ([alpha, beta], [page]))
        # The correction changes beta(), which no test names: both passes stand, with why; nothing runs again.
        self.write({"pkg/shared.py": self.BASE["pkg/shared.py"].replace("return LIMIT", "return LIMIT * 1")
                    .replace("'beta'", "'beta?'")})
        second = self.collect(first["results"], "tree-2")
        self.assertEqual((second["metrics"]["executed"], sorted(second["reused"])), ([], [alpha, beta]))
        for suite in (alpha, beta):
            self.assertEqual(second["metrics"]["reasons"][suite],
                             "reused: passed n; the 1 files changed since (pkg/shared.py) reach this suite only "
                             "broadly, not through anything its tests name: pkg/shared.py only through shared code; "
                             "its tests name none of the definitions changed there (beta) or anything using them")
        self.assertEqual(second["metrics"]["unselected"], [page])
        # The definitions it passed on are read back by content: reverting alpha() is a change of alpha() again.
        self.write({"pkg/shared.py": self.BASE["pkg/shared.py"].replace("'beta'", "'beta?'")})
        third = self.collect(second["results"], "tree-3")
        self.assertEqual((third["metrics"]["executed"], third["reused"]), ([alpha], [beta]))
        self.assertIn("pkg/shared.py: its tests name alpha", third["metrics"]["reasons"][alpha])
        self.assertEqual(len(self.runs), 3)  # 2 + 1, where every suite loading pkg/shared.py ran each time before

    def test_a_changed_helper_or_constant_reaches_the_suites_naming_what_uses_it(self):
        alpha, beta, page = (f"tests/test_{n}.py" for n in ("alpha", "beta", "page"))
        shared = self.BASE["pkg/shared.py"]
        # No test names LIMIT, but alpha() reads it and a.value() calls alpha(): the suite naming those runs.
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2")})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([alpha], [beta, page]))
        self.assertEqual(got["metrics"]["reasons"][alpha],
                         "ran: no earlier result; this task's change touches what it imports, names or tests "
                         "(pkg/shared.py); pkg/shared.py: its tests use alpha, value, which use what changed there "
                         "(LIMIT)")
        self.assertIn("pkg/shared.py only through shared code; its tests name none of the definitions changed there "
                      "(LIMIT) or anything using them", got["metrics"]["reasons"][beta])
        # No test names the private helper _suffix(), but b.render() calls it: the suite naming render() runs.
        self.write({"pkg/shared.py": shared.replace("return ''", "return '!'")})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([beta], [alpha, page]))
        self.assertTrue(got["metrics"]["reasons"][beta].endswith(
            "pkg/shared.py: its tests use render, which use what changed there (_suffix)"), got["metrics"]["reasons"])
        # What the change reaches cannot be told: a module it loads cannot be read, or its tests import every name.
        surface = task_evidence.suite_surface(self.root, "tests", "test_alpha.py")
        code = task_evidence.suite_test_code(self.root, "tests", "test_alpha.py")
        names = task_evidence._mentions((self.root / alpha).read_text())
        changed = {"pkg/shared.py": {"_suffix"}}
        uses = task_evidence.read_uses(self.root, set(surface["files"]) | set(code), {})
        self.assertEqual(task_evidence.relevance(surface, ["pkg/shared.py"], code, names, changed, uses=uses)[0], {})
        self.assertEqual(task_evidence._mentions("from pkg.shared import *\nGLOB = '*.py'\n") & {"*", "import *"},
                         {"*", task_evidence.STAR_IMPORT})
        self.assertNotIn(task_evidence.STAR_IMPORT, task_evidence._mentions("GLOB = '*.py'\n"))
        for unknown, star in (({**uses, "pkg/a.py": None}, set()), (uses, {task_evidence.STAR_IMPORT})):
            concrete = task_evidence.relevance(surface, ["pkg/shared.py"], code, names | star, changed, uses=unknown)[0]
            self.assertEqual(list(concrete), ["pkg/shared.py"], concrete)
        # A use is a string that is a target, or an update() on an object whose class cannot be told (self, a
        # parameter, what a call returns); never a docstring or the update() of what is certainly a dict.
        import ast  # noqa: PLC0415

        def refs(source: str) -> set:
            return task_evidence._refs(ast.parse(source).body[0], "m", {}, True) & {
                ("shared", "alpha"), (task_evidence.METHOD, "update")}
        update = {(task_evidence.METHOD, "update")}
        self.assertEqual(refs('def f(x):\n    "pkg.shared.alpha"\n    d = {}\n    d.update(a=1)\n'), set())
        self.assertEqual(refs('def f(self):\n    self.update()\n    return "pkg.shared.alpha"\n'),
                         {("shared", "alpha"), *update})
        for code in ("def f(d):\n    d.update(a=1)\n", "def f():\n    make().update()\n",
                     "def f(x):\n    d = {}\n    d = x\n    d.update()\n", "def f(x):\n    for d in x:\n        d.update()\n",
                     "def f():\n    dict = Settings\n    dict().update()\n",
                     # A name such as dict is not told to be the built-in one: the module or an import may rebind it.
                     "def f(x):\n    dict(x).update()\n", "def f(x):\n    d = dict(x)\n    d.update()\n",
                     "def f():\n    dict.update({}, a=1)\n"):
            self.assertEqual(refs(code), update, code)
        for code in ("def f(x):\n    {}.update(x)\n", "def f(x):\n    {k: 1 for k in x}.update()\n",
                     "def f(x):\n    d: dict = {}\n    d.update(x)\n    return ''.join(x) + str.upper('a')\n"):
            self.assertEqual(refs(code), set(), code)

    SHADOWED_API = ("from pkg import shared\n\ndict = shared.Settings\n\n\ndef public(options):\n    known = {}\n"
                    "    known.update(options)\n    return dict().get() + len(known)\n")

    def custom_get(self, api: str = "") -> tuple[str, str]:
        """Settings.get() reads LIMIT and api.public() calls it on a Settings it makes (or on what `api`, its module
        instead, has it make): a class's own method named like dict.get. Committed as the branch base, with a suite
        for api; returns that suite and the shared module."""
        self.write({"pkg/shared.py": self.BASE["pkg/shared.py"] + "\n\nclass Settings:\n    def get(self):\n"
                                                                   "        return LIMIT\n",
                    "pkg/api.py": api or "from pkg import shared\n\n\ndef public(options):\n    known = {}\n"
                                         "    known.update(options)\n    return shared.Settings().get() + len(known)\n",
                    "tests/test_api.py": "import unittest\nfrom pkg import api\n\n\nclass Api(unittest.TestCase):\n"
                                         "    def test_public(self):\n        self.assertEqual(api.public({}), 1)\n"})
        run_git(self.root, "add", ".")
        run_git(self.root, "-c", "user.email=f@localhost", "-c", "user.name=F", "commit", "-qm", "settings")
        self.base = run_git(self.root, "rev-parse", "HEAD").stdout.strip()
        self.plan = task_evidence.derive(todo_ticket(5), {"validation": {"test_suites": [
            {"directory": "tests", "pattern": f"test_{n}.py"} for n in ("alpha", "beta", "api")]}}, self.root)
        return "tests/test_api.py", (self.root / "pkg" / "shared.py").read_text()

    def test_a_custom_method_named_like_a_built_in_one_carries_a_change_to_its_callers(self):
        alpha, beta = (f"tests/test_{n}.py" for n in ("alpha", "beta"))
        api, shared = self.custom_get()
        # LIMIT changes: Settings.get() reads it and api.public() calls it, so the api suite is selected, with why.
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2")})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([alpha, api], [beta]))
        self.assertTrue(got["metrics"]["reasons"][api].endswith(
            "pkg/shared.py: its tests use public, which use what changed there (LIMIT)"), got["metrics"]["reasons"])

    def test_a_pass_does_not_stand_once_a_custom_built_in_named_method_it_uses_changed(self):
        alpha, beta = (f"tests/test_{n}.py" for n in ("alpha", "beta"))
        api, shared = self.custom_get()
        self.write({"pkg/api.py": (self.root / "pkg" / "api.py").read_text().replace("len(known)", "len(known) * 1")})
        first = self.collect()
        self.assertEqual((first["metrics"]["executed"], first["metrics"]["unselected"]), ([api], [alpha, beta]))
        # The correction changes only LIMIT, which no api test names: its pass no longer stands, and api reruns.
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2")})
        second = self.collect(first["results"], "tree-2")
        self.assertEqual((second["metrics"]["executed"], second["reused"]), ([alpha, api], []))
        self.assertEqual(second["metrics"]["reasons"][api],
                         "ran: the change since it passed touches what it imports, names or tests (pkg/shared.py); "
                         "pkg/shared.py: its tests use public, which use what changed there (LIMIT)")
        # A change since that only beta() holds leaves both passes standing.
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2").replace("'beta'", "'beta!'")})
        third = self.collect(second["results"], "tree-3")
        self.assertEqual((third["metrics"]["executed"], sorted(third["reused"])), ([], [alpha, api]))
        self.assertEqual(len(self.runs), 3)

    # `import types as settings` names a module, but the module rebinds settings to a Settings before public() runs.
    SHADOWED_IMPORT = ("import types as settings\nfrom pkg import shared\n\nsettings = shared.Settings()\n\n\n"
                       "def public(options):\n    known = {}\n    known.update(options)\n"
                       "    return settings.get() + len(known)\n")

    def test_a_module_rebinding_a_built_in_name_carries_a_change_to_its_callers(self):
        """api binds `dict = shared.Settings` at module level and public() returns dict().get(): the name dict does
        not make the receiver the built-in one, so a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_API)

    def test_a_module_rebinding_an_imported_alias_carries_a_change_to_its_callers(self):
        """api imports a module as settings, then rebinds settings to a Settings: settings.get() is not the
        module's attribute, so a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_IMPORT)

    def test_a_pass_does_not_stand_once_a_method_a_rebound_imported_alias_reaches_changed(self):
        self.shadowed_invalidates(self.SHADOWED_IMPORT)

    # As SHADOWED_IMPORT, but the module rebinds settings in a function's default, which runs where it is defined.
    SHADOWED_DEFAULT = ("import types as settings\nfrom pkg import shared\n\n\n"
                        "def capture(value=(settings := shared.Settings())):\n    return value\n\n\n"
                        "def public(options):\n    known = {}\n    known.update(options)\n"
                        "    return settings.get() + len(known)\n")

    def test_a_definition_s_default_rebinding_an_imported_alias_carries_a_change_to_its_callers(self):
        """capture()'s default rebinds settings to a Settings in the module before public() runs: settings.get()
        is not the module's attribute, so a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_DEFAULT)

    def test_a_pass_does_not_stand_once_a_method_a_default_rebound_alias_reaches_changed(self):
        self.shadowed_invalidates(self.SHADOWED_DEFAULT)

    # As SHADOWED_IMPORT, with an unused function in public() that imports types as settings for itself alone.
    SHADOWED_NESTED_IMPORT = SHADOWED_IMPORT.replace(
        "    known = {}", "    def unused():\n        import types as settings\n        return settings\n"
                         "    known = {}")

    def test_a_nested_function_s_import_does_not_tell_what_a_rebound_name_is_outside_it(self):
        """public()'s settings is the module-level Settings whatever an import in a function it holds binds there:
        a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_NESTED_IMPORT)

    def test_a_pass_does_not_stand_once_a_method_reached_past_a_nested_import_changed(self):
        self.shadowed_invalidates(self.SHADOWED_NESTED_IMPORT)

    # The module binds settings to a Settings; public() holds an unused function binding a settings dict of its own.
    SHADOWED_NESTED_LITERAL = ("from pkg import shared\n\nsettings = shared.Settings()\n\n\n"
                               "def public(options):\n    def unused():\n        settings = {}\n        return settings\n\n"
                               "    known = {}\n    known.update(options)\n    return settings.get() + len(known)\n")

    def test_a_nested_function_s_literal_does_not_tell_what_a_module_level_name_is_outside_it(self):
        """public()'s settings is the module-level Settings whatever a function it holds assigns its own settings:
        a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_NESTED_LITERAL)

    def test_a_pass_does_not_stand_once_a_method_reached_past_a_nested_literal_changed(self):
        self.shadowed_invalidates(self.SHADOWED_NESTED_LITERAL)

    # public() holds a class whose body reads settings before binding its own settings dict: that read is the
    # module-level Settings.
    SHADOWED_CLASS_BODY = ("from pkg import shared\n\nsettings = shared.Settings()\n\n\n"
                           "def public(options):\n    class Holder:\n        result = settings.get()\n"
                           "        settings = {}\n\n    known = {}\n    known.update(options)\n"
                           "    return Holder.result + len(known)\n")

    def test_a_class_body_s_own_literal_does_not_tell_what_it_reads_before_binding_it(self):
        """Holder's result = settings.get() runs before Holder binds settings = {}, so it calls the module-level
        Settings' get(): a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_CLASS_BODY)

    def test_a_pass_does_not_stand_once_a_method_a_class_body_reaches_before_its_literal_changed(self):
        self.shadowed_invalidates(self.SHADOWED_CLASS_BODY)

    # `import types as settings` names a module, but a module-level class binds its own settings to a Settings and
    # reads it there: that read is the Settings' get(), not the module's attribute.
    SHADOWED_MODULE_CLASS = ("import types as settings\nfrom pkg import shared\n\n\nclass Holder:\n"
                             "    settings = shared.Settings()\n    result = settings.get()\n\n\n"
                             "def public(options):\n    known = {}\n    known.update(options)\n"
                             "    return Holder.result + len(known)\n")

    def test_a_module_level_class_rebinding_an_imported_alias_carries_a_change_to_its_callers(self):
        """Holder binds settings = shared.Settings() then reads settings.get(): the class's own settings, not the
        imported module, so a change Settings.get() reads selects the api suite."""
        self.shadowed_selects(self.SHADOWED_MODULE_CLASS)

    def test_a_pass_does_not_stand_once_a_method_a_module_level_class_body_reaches_changed(self):
        self.shadowed_invalidates(self.SHADOWED_MODULE_CLASS)

    # As SHADOWED_MODULE_CLASS, but the read is an ordinary method's default, which runs in the class body too.
    SHADOWED_METHOD_HEADER = ("import types as settings\nfrom pkg import shared\n\n\nclass Holder:\n"
                              "    settings = shared.Settings()\n\n    def capture(value=settings.get()):\n"
                              "        return value\n\n\n"
                              "def public(options):\n    known = {}\n    known.update(options)\n"
                              "    return Holder.capture() + len(known)\n")

    def test_a_method_s_default_reading_its_class_s_binding_carries_a_change_to_its_callers(self):
        """capture()'s default settings.get() runs in Holder's body, where settings is a Settings, not the imported
        module: a change Settings.get() reads reaches public() through capture(), so the api suite is selected."""
        self.shadowed_selects(self.SHADOWED_METHOD_HEADER)

    def test_a_pass_does_not_stand_once_a_method_a_method_s_default_reaches_changed(self):
        self.shadowed_invalidates(self.SHADOWED_METHOD_HEADER)

    def test_a_module_level_class_body_s_binding_leaves_its_receiver_unresolved(self):
        def holder(source: str) -> set:
            pairs, _ = task_evidence._uses(source, "api")
            return next(refs for names, refs in pairs if ("api", "Holder") in names)
        get = (task_evidence.METHOD, "get")
        self.assertIn(get, holder(self.SHADOWED_MODULE_CLASS))
        # A method that runs unnamed is its own scope: only its header (a default) runs in the class body.
        self.assertIn(get, holder("import types as settings\n\n\nclass Holder:\n    settings = make()\n\n"
                                  "    def __init__(self, value=settings.get()):\n        self.value = value\n"))
        # A class that never binds the name reads the import, a module: its attribute, not a method.
        trusted = holder("import types as settings\n\n\nclass Holder:\n    result = settings.get()\n")
        self.assertIn(("types", "get"), trusted)
        self.assertNotIn(get, trusted)

        # An ordinary method's header runs in the class body as well, its own body does not.
        def capture(source: str) -> set:
            pairs, _ = task_evidence._uses(source, "api")
            return next(refs for names, refs in pairs if (task_evidence.METHOD, "capture") in names)
        self.assertIn(get, capture(self.SHADOWED_METHOD_HEADER))
        for unbound in ("import types as settings\n\n\nclass Holder:\n    def capture(value=settings.get()):\n"
                        "        return value\n",
                        "import types as settings\n\n\nclass Holder:\n    settings = make()\n\n"
                        "    def capture(self):\n        return settings.get()\n"):
            self.assertIn(("types", "get"), capture(unbound), unbound)
            self.assertNotIn(get, capture(unbound), unbound)

    def test_a_name_is_local_or_a_built_in_container_only_in_the_scope_binding_it(self):
        def public(source: str) -> set:
            pairs, _ = task_evidence._uses(source, "api")
            return next(refs for names, refs in pairs if ("api", "public") in names)
        get, settings = (task_evidence.METHOD, "get"), ("api", "settings")
        module = "from pkg import shared\n\nsettings = shared.Settings()\n\n\ndef public(xs):\n{}    return settings.get()\n"
        # A nested function, lambda, class or comprehension binding settings binds it there alone: public()'s
        # settings is still the module's, and its get() any class's.
        for nested in ("    def unused():\n        settings = {}\n        return settings\n",
                       "    def unused(settings=None):\n        return settings\n",
                       "    unused = lambda settings: settings\n", "    class Unused:\n        settings = {}\n",
                       "    [settings for settings in xs]\n", "    {settings: 1 for settings in xs}\n",
                       "    def unused():\n        for settings in xs:\n            pass\n"):
            self.assertLessEqual({get, settings}, public(module.format(nested)), nested)
        # What a name is where it is not its scope's own local cannot be told certainly: get() is kept.
        for unresolved in (
                "def public(xs):\n    d = {}\n    def g(d):\n        return d.get(1)\n    return g\n",
                "def public(xs):\n    d = {}\n    return [d.get(1) for d in xs]\n",
                "def public(xs):\n    d = {}\n    def g():\n        nonlocal d\n        d = xs\n    g()\n    return d.get(1)\n",
                "def public(xs):\n    d = {}\n    [(d := x) for x in xs]\n    return d.get(1)\n",
                "def public(xs):\n    d = {}\n    def g():\n        d = xs\n        return d.get(1)\n    return g\n",
                "def public(xs):\n    settings = {}\n    def g():\n        global settings\n        return settings.get()\n"
                "    return g\n"):
            self.assertIn(get, public(unresolved), unresolved)
        # A class body's name is the module's until the class binds it, so neither its literal nor its own binding
        # tells what it reads: the module's settings and get() are kept, at module level or in a function.
        for body in ("    class Holder:\n        result = settings.get()\n        settings = {}\n",
                     "    class Holder:\n        settings = {}\n        result = settings.get()\n"):
            for source in (module.format(body).replace("    return settings.get()\n", "    return Holder\n"),
                           "from pkg import shared\n\nsettings = shared.Settings()\n\n\n" + body.replace(
                               "    class", "class").replace("\n        ", "\n    ").replace("Holder", "public")):
                self.assertLessEqual({get, settings}, public(source), source)
        # A global declared in a nested function is the module's there; a default runs where the function is defined.
        self.assertIn(settings, public("def public():\n    settings = {}\n    def g():\n        global settings\n"
                                       "        return settings\n    return g\n"))
        self.assertIn(settings, public("def public(settings=settings):\n    return settings\n"))
        # An enclosing function's local is not the module's in a function it holds.
        self.assertNotIn(settings, public("def public(xs):\n    settings = xs\n    def g():\n        return settings\n"
                                          "    return g\n"))
        # A scope's own plain literal is still certainly a built-in container there, nested or not.
        for literal in ("def public(xs):\n    d = {}\n    d.update(xs)\n    return d.get(1)\n",
                        "def public(xs):\n    def g():\n        d = {}\n        return d.get(1)\n    return g\n",
                        "def public(xs):\n    return [{}.get(x) for x in xs]\n"):
            self.assertNotIn(get, public(literal), literal)

    def test_an_import_alias_is_trusted_as_a_module_only_while_nothing_else_binds_it(self):
        def public(source: str) -> set:
            pairs, _ = task_evidence._uses(source, "api")
            return next(refs for names, refs in pairs if ("api", "public") in names)
        trusted = "import types as settings\n\n\ndef public():\n    return settings.get()\n"
        self.assertIn(("types", "get"), public(trusted))
        self.assertNotIn((task_evidence.METHOD, "get"), public(trusted))  # a module's attribute, not a method
        for rebinding in ("settings = make()\n", "for settings in x:\n    pass\n", "del settings\n",
                          "def settings():\n    pass\n", "class settings:\n    pass\n",
                          "try:\n    pass\nexcept E as settings:\n    pass\n",
                          "def reset():\n    global settings\n    settings = make()\n",
                          # A definition's header runs in the module: a `:=` there rebinds the module's name.
                          "def capture(value=(settings := make())):\n    return value\n",
                          "def capture(*, value=[(settings := x) for x in make()]):\n    return value\n",
                          "@register(settings := make())\ndef capture():\n    pass\n",
                          "class Capture(settings := make()):\n    pass\n", "values = [(settings := x) for x in xs]\n"):
            got = public(trusted + "\n\n" + rebinding)
            self.assertLessEqual({(task_evidence.METHOD, "get"), ("api", "settings")}, got, rebinding)
        # The definition whose header rebinds it binds the module's name, so a change it uses reaches its readers.
        pairs, _ = task_evidence._uses(trusted + "\n\ndef capture(value=(settings := make())):\n    return value\n"
                                       "\n\nclass Capture(base := make()):\n    pass\n", "api")
        self.assertIn({("api", "capture"), ("api", "settings")}, [names for names, _ in pairs])
        self.assertIn({("api", "Capture"), ("api", "base")}, [names for names, _ in pairs])
        # A function's own local or import of that name, or an unrelated module-level name, leaves the import trusted;
        # so does a `:=` in a function's, lambda's or class's own body, which binds it there alone.
        for unrelated in ("def other():\n    settings = make()\n    return settings\n", "other = make()\n",
                          "def other():\n    import json as settings\n    return settings\n",
                          "def other():\n    return (settings := make())\n", "other = lambda: (settings := make())\n",
                          "class Other:\n    value = (settings := make())\n"):
            self.assertNotIn((task_evidence.METHOD, "get"), public(trusted + "\n\n" + unrelated), unrelated)
        # A function's own import is what the name is throughout it.
        own = "def public():\n    import types as settings\n    return settings.get()\n"
        self.assertIn(("types", "get"), public(own))
        self.assertNotIn((task_evidence.METHOD, "get"), public(own))
        # An import a nested function (or one an `if` holds) makes binds the name only there, and one imported twice
        # may be either: none of them tells what the name is where public() uses it.
        for unresolved in ("def public():\n    def g():\n        import types as settings\n    return settings.get()\n",
                           "if x:\n    def g():\n        import types as settings\n\n\n"
                           "def public():\n    return settings.get()\n",
                           "def public():\n    if x:\n        import types as settings\n    else:\n"
                           "        from pkg import settings\n    return settings.get()\n",
                           "import types as settings\n\nsettings = make()\n\n\ndef public():\n"
                           "    def g():\n        import types as settings\n    return settings.get()\n",
                           # A class body binding the name may read either the module's import or its own.
                           "import types as settings\n\n\ndef public():\n    class H:\n        settings = make()\n"
                           "        r = settings.get()\n    return H\n"):
            self.assertIn((task_evidence.METHOD, "get"), public(unresolved), unresolved)
        # A nested function importing another module as that name: public()'s settings is a module either way.
        either = trusted.replace("    return", "    def g():\n        import json as settings\n    return")
        self.assertIn((task_evidence.ANY, "get"), public(either))

    def shadowed_selects(self, source: str) -> None:
        alpha, beta = (f"tests/test_{n}.py" for n in ("alpha", "beta"))
        api, shared = self.custom_get(source)
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2")})
        got = self.collect()
        self.assertEqual((got["metrics"]["executed"], got["metrics"]["unselected"]), ([alpha, api], [beta]))
        self.assertTrue(got["metrics"]["reasons"][api].endswith(
            "pkg/shared.py: its tests use public, which use what changed there (LIMIT)"), got["metrics"]["reasons"])

    def test_a_pass_does_not_stand_once_a_method_a_rebound_built_in_name_reaches_changed(self):
        self.shadowed_invalidates(self.SHADOWED_API)

    def shadowed_invalidates(self, source: str) -> None:
        alpha, beta = (f"tests/test_{n}.py" for n in ("alpha", "beta"))
        api, shared = self.custom_get(source)
        self.write({"pkg/api.py": source.replace("len(known)", "len(known) * 1")})
        first = self.collect()
        self.assertEqual((first["metrics"]["executed"], first["metrics"]["unselected"]), ([api], [alpha, beta]))
        # The correction changes only LIMIT, which Settings.get() reads: api's pass no longer stands, and api reruns.
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2")})
        second = self.collect(first["results"], "tree-2")
        self.assertEqual((second["metrics"]["executed"], second["reused"]), ([alpha, api], []))
        self.assertEqual(second["metrics"]["reasons"][api],
                         "ran: the change since it passed touches what it imports, names or tests (pkg/shared.py); "
                         "pkg/shared.py: its tests use public, which use what changed there (LIMIT)")
        # A change since that only beta() holds still leaves both passes standing.
        self.write({"pkg/shared.py": shared.replace("LIMIT = 1", "LIMIT = 2").replace("'beta'", "'beta!'")})
        third = self.collect(second["results"], "tree-3")
        self.assertEqual((third["metrics"]["executed"], sorted(third["reused"])), ([], [alpha, api]))
        self.assertEqual(len(self.runs), 3)

    def test_a_pass_stands_only_while_nothing_it_uses_changed_since(self):
        alpha, beta = (f"tests/test_{n}.py" for n in ("alpha", "beta"))
        shared = self.BASE["pkg/shared.py"]
        self.write({"pkg/shared.py": shared.replace("return LIMIT", "return LIMIT * 1")})
        first = self.collect()
        self.assertEqual((first["metrics"]["executed"], first["metrics"]["unselected"][:1]), ([alpha], [beta]))
        # The correction changes only LIMIT, which no test names: alpha() reads it, so alpha's pass no longer stands.
        self.write({"pkg/shared.py": shared.replace("return LIMIT", "return LIMIT * 1").replace("LIMIT = 1",
                                                                                              "LIMIT = 2")})
        second = self.collect(first["results"], "tree-2")
        self.assertEqual((second["metrics"]["executed"], second["reused"]), ([alpha], []))
        self.assertEqual(second["metrics"]["reasons"][alpha],
                         "ran: the change since it passed touches what it imports, names or tests (pkg/shared.py); "
                         "pkg/shared.py: its tests use alpha, value, which use what changed there (LIMIT)")
        # A change since that only b.render()'s helper uses leaves alpha's pass standing, and runs the beta suite.
        self.write({"pkg/shared.py": shared.replace("return LIMIT", "return LIMIT * 1").replace(
            "LIMIT = 1", "LIMIT = 2").replace("return ''", "return '!'")})
        third = self.collect(second["results"], "tree-3")
        self.assertEqual((third["metrics"]["executed"], third["reused"]), ([beta], [alpha]))
        self.assertIn("(_suffix) or anything using them", third["metrics"]["reasons"][alpha])
        self.assertEqual(len(self.runs), 3)

    def test_portable_context_change_runs_its_relevant_suites(self):
        """Portable counterpart of the historical context-change selection regression."""
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            sources = {
                'harmony/__init__.py': '',
                'harmony/context_budget.py': 'def stage_handoff(): return 1\ndef _prompts(): return 1\n',
                'harmony/phase_context.py': 'from harmony import context_budget\ndef phase_context(): return context_budget.stage_handoff()\n',
                'harmony/task_execution.py': 'from harmony.phase_context import phase_context\nGUIDE = "docs/workflow.md"\nCLOSURE_KEYS = 1\ndef _phase_prompt(): return CLOSURE_KEYS\ndef run_worker(): return _phase_prompt()\ndef build_prompt(): return phase_context()\ndef execution_measurement(): return 1\ndef typed_findings(): return 1\ndef unrelated(): return 0\n',
                'harmony/store.py': 'from harmony import task_execution\ndef board(): return task_execution.unrelated()\n',
                'docs/workflow.md': 'Portable guide\n',
                'harmony/task-board/static/app.js': 'const visible = true;\n',
            }
            cases = {
                'test_reopened_cycle.py': 'from harmony.task_execution import run_worker\ndef test_case(): run_worker()\n',
                'test_task_continuation.py': 'from harmony.task_execution import build_prompt\nfrom harmony.phase_context import phase_context\ndef test_case(): build_prompt(); phase_context()\n',
                'test_task_kickoff.py': 'from harmony.task_execution import run_worker\nGUIDE = "docs/workflow.md"\ndef test_case(): run_worker()\n',
                'test_task_readiness.py': 'from harmony.task_execution import run_worker\ndef test_case(): run_worker()\n',
                'test_unattended_queue.py': 'from harmony.task_execution import run_worker\ndef test_case(): run_worker()\n',
                'test_workflow_smoothing.py': 'from harmony.task_execution import execution_measurement\ndef test_case(): execution_measurement()\n',
                'test_companion_ui.py': 'from harmony.store import board\nASSET = "harmony/task-board/static/app.js"\ndef test_case(): board()\n',
                'test_approval_placement.py': 'from harmony.store import board\ndef test_case(): board()\n',
            }
            directory = 'harmony/task-board/tests'
            for name, text in sources.items():
                path = tree/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)
            for name, text in cases.items():
                path = tree/directory/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)
            index, memo, uses = task_evidence._project_index(tree), {}, {}
            def selection(changed, touched):
                out = {}
                for pattern in cases:
                    surface = task_evidence.suite_surface(tree,directory,pattern,index=index,memo=memo,unknown={})
                    self.assertIsNotNone(surface)
                    hits = task_evidence.affecting(surface,changed)
                    code = task_evidence.suite_test_code(tree,directory,pattern,index=index,memo=memo)
                    names = set().union(*(task_evidence._mentions((tree/rel).read_text())for rel in code))
                    own = task_evidence.own_refs(memo,[directory+'/'+pattern])
                    task_evidence.read_uses(tree,set(surface['files'])|set(hits)|set(code),uses)
                    concrete,broad = task_evidence.relevance(surface,hits,code,names,touched,own,directory,uses=uses)
                    out[pattern] = (hits,concrete,broad)
                return out
            changed = ['harmony/phase_context.py','harmony/context_budget.py','harmony/task_execution.py',directory+'/test_task_continuation.py','docs/workflow.md']
            touched = {'harmony/phase_context.py':{'phase_context'},'harmony/context_budget.py':{'stage_handoff','_prompts'},'harmony/task_execution.py':{'CLOSURE_KEYS','_phase_prompt','build_prompt','execution_measurement','typed_findings'}}
            # New module and changed-definition detection are part of the original failure mode.
            phase = task_evidence.changed_definitions(task_evidence.ABSENT,task_evidence._definitions(sources['harmony/phase_context.py']),'phase_context')
            self.assertEqual(phase,{'phase_context'})
            actual = selection(changed,touched)
            self.assertTrue(all(hits for hits,_,_ in actual.values()),actual)
            self.assertEqual(sorted(p for p,(_,concrete,_)in actual.items()if concrete),sorted(set(cases)-{'test_companion_ui.py','test_approval_placement.py'}))
            self.assertEqual(actual['test_task_continuation.py'][1][directory+'/test_task_continuation.py'],'test code it runs')
            self.assertIn('docs/workflow.md',actual['test_task_kickoff.py'][1])
            for pattern in ('test_companion_ui.py','test_approval_placement.py'):
                self.assertEqual(actual[pattern][1],{})
                self.assertIn('harmony/task_execution.py',actual[pattern][2])
            ui = selection(['harmony/task-board/static/app.js'],{})
            self.assertIn('harmony/task-board/static/app.js',ui['test_companion_ui.py'][1])
            worker = selection(['harmony/task_execution.py'],{'harmony/task_execution.py':{'run_worker'}})
            for pattern in ('test_task_kickoff.py','test_unattended_queue.py'):
                self.assertEqual(worker[pattern][1],{'harmony/task_execution.py':'its tests name run_worker'})
            whole = selection(['harmony/task_execution.py'],{'harmony/task_execution.py':None})
            self.assertTrue(all(concrete for _,concrete,_ in whole.values()))



class PhaseRuns(unittest.TestCase):
    """What a phase ran itself is counted per suite invocation with an observed runner summary, never per command;
    an invocation started without one is accounted as unconfirmed, never read as zero."""

    def test_invocations_are_counted_per_suite_run_with_a_summary_not_per_command(self):
        run_a = "python3 -B -m unittest discover -s tests -p test_a.py"
        run_b = run_a.replace("test_a", "test_b")
        plan = {"checks": [{"id": "tests/test_a.py", "command": run_a}, {"id": "tests/test_b.py", "command": run_b}]}
        summary = "Ran 3 tests in 0.010s\n\nOK\n"
        events = [*bash_events("t1", f"{run_a} && {run_a}", summary + summary),  # two runs in one command: two
                  *bash_events("t2", f'echo "{run_b}"', run_b + "\n"),  # printing the command runs nothing
                  *bash_events("t3", run_b, "Traceback: ImportError\n", error=True),  # started, no summary: unconfirmed
                  *bash_events("t4", "cat log.txt", summary),  # a summary another tool prints is not a run
                  *bash_events("t5", f"{run_a}; {run_b}", summary),  # one summary for two suites: both unconfirmed
                  # the coordinator reused evidence for the second call: accounted for, nothing ran
                  *bash_events("t7", f"{run_a} && {run_a}", summary + "Harmony reused 3 tests · OK. Log: x.log\n"),
                  edit_event("tests/test_a.py"),
                  *bash_events("t6", f"bash -lc '{run_b}'", summary),
                  *bash_events("t8", run_b, "")[:1]]  # its result is not in the stream (yet): unconfirmed
        stream = Path(tempfile.mkdtemp()) / "phase.stream.jsonl"
        self.addCleanup(shutil.rmtree, stream.parent, True)
        stream.write_text("".join(json.dumps(event) + "\n" for event in events))
        self.assertEqual(task_evidence.phase_runs([stream], plan),
                         {"runs": {"tests/test_a.py": 3, "tests/test_b.py": 1},
                          "unconfirmed": {"tests/test_a.py": 1, "tests/test_b.py": 3},
                          "after_last_edit": ["tests/test_b.py"], "unreadable": 0})
        self.assertEqual(task_evidence.phase_runs([stream.with_name("gone.jsonl")], plan),
                         {"runs": {}, "unconfirmed": {}, "after_last_edit": [], "unreadable": 1})


RULE, THIN = "=" * 70, "-" * 70
PASSING = "".join(f"test_ok_{i:03d} (m.T.test_ok_{i:03d}) ... ok\n" for i in range(300))
LIVE_SKIP = "test_live (m.Live.test_live) ... skipped 'set HARMONY_LIVE_COMPANION to run against a companion'\n"


def failure_block(name: str, detail: str = "AssertionError: 1 != 2") -> str:
    return (f"{RULE}\nFAIL: {name} (m.T.{name})\n{THIN}\nTraceback (most recent call last):\n"
            f'  File "m.py", line 9, in {name}\n    self.assertEqual(1, 2)\n{detail}\n\n')


class BoundedTestOutput(unittest.TestCase):
    """Task 113: a large test run reaches the conversation as its results and failing-test details, never its
    passing lines, with the complete output kept and named; the runner summaries Harmony's accounting reads stay."""

    def test_a_passing_run_is_its_result_and_skip_reasons_with_the_full_log_named(self):
        output = PASSING + LIVE_SKIP + f"\n{THIN}\nRan 301 tests in 1.200s\n\nOK (skipped=1)\n"
        view = command_tee.bounded_test_output(output, ".workflow/executions/5/x.log")
        self.assertTrue(view.startswith("[Harmony: test output bounded; "), view)
        self.assertIn("Full output: .workflow/executions/5/x.log]", view)
        self.assertIn("Skipped: 'set HARMONY_LIVE_COMPANION to run against a companion'\n", view)
        self.assertIn("Ran 301 tests in 1.200s\n\nOK (skipped=1)\n", view)
        self.assertNotIn("... ok", view)
        self.assertLess(len(view), 600)
        from harmony import execution_report
        self.assertEqual(execution_report.test_result(view), execution_report.test_result(output))
        self.assertEqual(len(task_evidence.TESTS_RAN_RE.findall(view)), 1)  # phase_runs still confirms the run

    def test_a_failing_run_keeps_each_failing_test_and_drops_the_passing_lines(self):
        output = (PASSING + "test_bad (m.T.test_bad) ... FAIL\n\n" + failure_block("test_bad")
                  + failure_block("test_worse", "ValueError: no title") + f"{THIN}\nRan 302 tests in 1.200s\n\n"
                  "FAILED (failures=2)\n")
        view = command_tee.bounded_test_output(output, "full.log")
        for kept in ("FAIL: test_bad (m.T.test_bad)", "AssertionError: 1 != 2", "FAIL: test_worse (m.T.test_worse)",
                     "ValueError: no title", 'File "m.py", line 9, in test_worse', "Ran 302 tests in 1.200s\n\n"
                     "FAILED (failures=2)\n"):
            self.assertIn(kept, view)
        self.assertNotIn("test_ok_150", view)
        self.assertLess(view.index("ValueError: no title"), view.index("Ran 302 tests"))  # in the runner's order
        from harmony import execution_report
        self.assertEqual(execution_report.test_result(view, failed=True)["result"], "fail")
        # Very many failures: whole blocks within the allowance, the first always, the rest counted.
        many = PASSING + "".join(failure_block(f"test_bad_{i:02d}", "AssertionError: " + "x" * 900)
                                 for i in range(40)) + f"{THIN}\nRan 340 tests in 2.0s\n\nFAILED (failures=40)\n"
        bounded = command_tee.bounded_test_output(many, "full.log")
        self.assertIn("FAIL: test_bad_00 ", bounded)
        self.assertNotIn("FAIL: test_bad_39 ", bounded)
        self.assertRegex(bounded, r"\[\d+ more failing test detail block\(s\) not shown; see the full output\]")
        self.assertLess(len(bounded.encode()), command_tee.DETAIL_BYTES + 1000)
        self.assertIn("FAILED (failures=40)", bounded)

    def test_a_compound_commands_other_output_survives_the_bounding(self):
        # Task 113 review 2: a passing test run followed by a failing non-test command keeps that command's failure.
        output = (PASSING + f"{THIN}\nRan 300 tests in 1.200s\n\nOK\n"
                  + "Building widget bundle\nerror: src/widget.ts(12,3): Type 'number' is not assignable\n"
                  + "make: *** [bundle] Error 2\n")
        view = command_tee.bounded_test_output(output, "full.log")
        for kept in ("Ran 300 tests in 1.200s\n\nOK\n", "Building widget bundle\n",
                     "error: src/widget.ts(12,3): Type 'number' is not assignable\n", "make: *** [bundle] Error 2\n"):
            self.assertIn(kept, view)
        self.assertNotIn("... ok", view)
        self.assertLess(view.index("OK\n"), view.index("make: ***"))  # in the order printed
        # However much the other command prints, its head and tail are shown, the middle counted.
        noisy = (PASSING + "Ran 300 tests in 1.200s\n\nOK\n" + "Compiling module\n"
                 + "".join(f"warning {i}: unused import\n" for i in range(1000)) + "fatal: bundle failed\n")
        bounded = command_tee.bounded_test_output(noisy, "full.log")
        self.assertIn("Compiling module\n", bounded)
        self.assertIn("fatal: bundle failed\n", bounded)
        self.assertRegex(bounded, r"…\[\d+ other output line\(s\) not shown; the full output has them\]")
        self.assertLess(len(bounded.encode()), command_tee.OTHER_BYTES + 1000)

    def test_quiet_pytest_results_are_recognised_and_bounded_with_their_failures(self):
        # Task 113 review 2: pytest -q prints its summary without === rules.
        progress = "".join("." * 50 + f" [{p:3d}%]\n" for p in range(1, 101))
        output = (progress + "=" * 30 + " FAILURES " + "=" * 30 + "\n" + "_" * 20 + " test_title " + "_" * 20
                  + "\n\n    def test_title():\n>       assert clip('title') == 'tit'\nE       AssertionError\n\n"
                  "tests/test_widget.py:7: AssertionError\n" + "=" * 20 + " short test summary info " + "=" * 20
                  + "\nFAILED tests/test_widget.py::test_title - AssertionError\n1 failed, 5000 passed in 0.20s\n")
        for summary in ("1 failed, 5000 passed in 0.20s", "300 passed in 0.20s", "2 passed, 1 skipped, 3 warnings "
                        "in 1.23s", "no tests ran in 0.01s", "1 error in 0.10s (0:00:00)"):
            self.assertRegex(summary, command_tee.RUNNER_RESULT_RE)
        view = command_tee.bounded_test_output(output, ".workflow/executions/5/x.out")
        self.assertIn("Full output: .workflow/executions/5/x.out]", view)
        for kept in ("assert clip('title') == 'tit'", "tests/test_widget.py:7: AssertionError",
                     "FAILED tests/test_widget.py::test_title - AssertionError\n", "1 failed, 5000 passed in 0.20s\n"):
            self.assertIn(kept, view)
        self.assertNotIn("%]", view)
        self.assertLess(len(view), 1200)

    def test_a_run_that_stops_before_its_result_is_bounded_with_its_error_and_last_lines(self):
        # Task 113 review 3: 300 passing lines then a fatal error, and no runner footer, stays bounded.
        output = (PASSING + "test_crash (m.T.test_crash) ... Fatal Python error: Segmentation fault\n\n"
                  "Current thread 0x0001 (most recent call first):\n  File \"m.py\", line 40 in test_crash\n")
        view = command_tee.bounded_test_output(output, ".workflow/executions/5/x.out")
        self.assertTrue(view.startswith("[Harmony: test output bounded; the run reported no result (it stopped "
                                        "early); "), view)
        self.assertIn("Full output: .workflow/executions/5/x.out]", view)
        for kept in ("Fatal Python error: Segmentation fault", 'File "m.py", line 40 in test_crash'):
            self.assertIn(kept, view)
        self.assertNotIn("test_ok_150", view)
        self.assertLess(len(view), 800)
        # A run killed silently mid-way still shows where it stopped, its last lines.
        killed = command_tee.bounded_test_output(PASSING, "full.log")
        self.assertIn("test_ok_299 (m.T.test_ok_299) ... ok", killed)
        self.assertNotIn("test_ok_150", killed)
        lines = command_tee.bounded_test_output("line\n" * 500, "full.log")
        self.assertLess(len(lines), 4 * command_tee.OTHER_BYTES // 3)

    def test_every_kept_category_stays_within_its_budget(self):
        # Task 113 review 4: results, pytest's failure summaries, a run's last lines and any one line are bounded too.
        limit = 22_000
        few = "".join(PASSING.splitlines(True)[:50])
        loops = "".join(few + f"{THIN}\nRan 3 tests in 0.1s\n\nOK\n" for _ in range(1000))
        shorts = ("".join(f"FAILED tests/test_w.py::test_{i:04d} - AssertionError: title\n" for i in range(1000))
                  + "1000 failed in 9.00s\n")
        fatal = PASSING + "Fatal Python error: " + "x" * 100_000 + "\n"
        huge = PASSING + f"{THIN}\nRan 300 tests in 1.2s\n\nOK\n" + "error: " + "y" * 100_000 + "\n"
        for name, output in (("loops", loops), ("shorts", shorts), ("fatal", fatal), ("huge", huge)):
            view = command_tee.bounded_test_output(output, ".workflow/executions/5/x.out")
            self.assertLess(len(view.encode()), limit, name)
            self.assertLess(view.count("\n"), 400, name)
            self.assertIn("Full output: .workflow/executions/5/x.out]", view, name)
        view = command_tee.bounded_test_output(loops, "full.log")
        self.assertTrue(view.rstrip().endswith("Ran 3 tests in 0.1s\n\nOK"), view[-200:])  # the last result stays
        self.assertRegex(view, r"…\[\d+ result line\(s\) not shown; the full output has them\]")
        view = command_tee.bounded_test_output(shorts, "full.log")
        for kept in ("FAILED tests/test_w.py::test_0000 ", "FAILED tests/test_w.py::test_0999 ", "1000 failed in 9.00s"):
            self.assertIn(kept, view)
        self.assertRegex(view, r"…\[\d+ failure summary line\(s\) not shown; the full output has them\]")
        for output in (fatal, huge):
            view = command_tee.bounded_test_output(output, "full.log")
            self.assertRegex(view, r"(?:Fatal Python error|error): [xy]{900,}…\[\d+ more byte\(s\) of this line in "
                                   r"the full output\]")
        # A spilled output's unread middle is named.
        self.assertIn("8 byte(s) in the middle of its output were not read for this view; ",
                      command_tee.bounded_test_output(PASS, "full.log", force=True, unread=8))

    def test_small_output_is_shown_as_printed(self):
        self.assertIsNone(command_tee.bounded_test_output(PASS, "full.log"))
        self.assertIn("Ran 3 tests in 0.1s\n\nOK\n", command_tee.bounded_test_output(PASS, "full.log", force=True))
        for command in ("python3 -B -m unittest discover -s tests -p test_a.py", "cd repo && python3 -m pytest -q",
                        "PYTHONPATH=. pytest tests", "env X=1 python3 -m unittest",
                        # Task 113 review 4: a newline is a command boundary, as are then/do/else
                        "cd repo\npython3 -m unittest discover -s tests", "cd repo &&\n  pytest -q",
                        "if true; then python3 -m pytest; fi", "for s in a b; do PYTHONPATH=. pytest $s; done"):
            self.assertRegex(command, command_tee.TEST_RUNNER_RE)
        for command in ("grep -n pytest notes.md", "cat unittest.log", "git log --grep 'python3 -m unittest'",
                        "python3 -c 'print(1)'", "cd repo\ngrep -n pytest notes.md", "echo done\ncat unittest.log"):
            self.assertNotRegex(command, command_tee.TEST_RUNNER_RE)

    def test_the_tee_bounds_a_large_test_run_keeps_its_status_and_saves_the_whole_output(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "tests").mkdir()
        (root / "tests" / "test_many.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            + "".join(f"    def test_ok_{i:03d}(self): pass\n" for i in range(150))
            + "    def test_bad(self): self.assertEqual('title', 'tit')\n")
        log = root / "run.commands.log"
        env = {k: v for k, v in os.environ.items()
               if k not in (command_tee.PREFIX_ENV, command_tee.VALIDATION_SOCKET_ENV)}
        env[command_tee.LOG_ENV] = str(log)
        tee = [sys.executable, "-B", str(te.PACKAGE / "command_tee.py")]
        command = "python3 -B -m unittest discover -s tests -p test_many.py -v"
        ran = subprocess.run(tee + [command], cwd=root, env=env, capture_output=True, text=True)
        self.assertEqual(ran.returncode, 1, ran.stdout + ran.stderr)  # the command's own status
        shown = ran.stdout + ran.stderr
        self.assertIn("FAIL: test_bad (test_many.T", shown)
        self.assertIn("AssertionError: 'title' != 'tit'", shown)
        self.assertIn("Ran 151 tests in ", shown)
        self.assertIn("FAILED (failures=1)", shown)
        self.assertNotIn("test_ok_100", shown)
        full = Path(re.search(r"Full output: (\S+)\]", shown).group(1))
        self.assertEqual(full.parent, root)
        self.assertFalse(full.name.endswith(".log"))  # never a suite log a follower globs
        self.assertIn("test_ok_100", full.read_text())
        self.assertIn("test_ok_100", log.read_text())  # the live command log still has every line
        # Task 113 review 4: a test run on its own line after another command (cd) is bounded the same way.
        lined = subprocess.run(tee + [f"cd .\n{command}"], cwd=root, env=env, capture_output=True, text=True)
        self.assertEqual(lined.returncode, 1)
        self.assertIn("[Harmony: test output bounded; ", lined.stdout)
        self.assertIn("FAILED (failures=1)", lined.stdout)
        self.assertNotIn("test_ok_100", lined.stdout + lined.stderr)
        # Any other command's output, however large, reaches the provider exactly as printed.
        listing = subprocess.run(tee + ["python3 -c 'print(\"\\n\".join(map(str, range(2000))))'"], cwd=root,
                                 env=env, capture_output=True, text=True)
        self.assertEqual((listing.returncode, listing.stdout), (0, "".join(f"{i}\n" for i in range(2000))))
        # A small test run too.
        (root / "tests" / "test_one.py").write_text("import unittest\nclass T(unittest.TestCase):\n"
                                                    "    def test_ok(self): pass\n")
        one = subprocess.run(tee + ["python3 -B -m unittest discover -s tests -p test_one.py"], cwd=root, env=env,
                             capture_output=True, text=True)
        self.assertEqual(one.returncode, 0)
        self.assertNotIn("[Harmony:", one.stdout + one.stderr)
        self.assertIn("Ran 1 test in ", one.stderr)
        # A large run that aborts before its footer: bounded, its fatal error shown, its status and full copy kept.
        (root / "tests" / "test_abort.py").write_text(
            "import os, sys, unittest\nclass T(unittest.TestCase):\n"
            + "".join(f"    def test_ok_{i:03d}(self): pass\n" for i in range(300))
            + "    def test_zz(self):\n        sys.stderr.write('\\nFatal Python error: boom\\n')\n"
            "        sys.stderr.flush()\n        os._exit(134)\n")
        aborted = subprocess.run(tee + ["python3 -B -m unittest discover -s tests -p test_abort.py -v"], cwd=root,
                                 env=env, capture_output=True, text=True)
        self.assertEqual(aborted.returncode, 134)
        shown = aborted.stdout + aborted.stderr
        self.assertIn("the run reported no result", shown)
        self.assertIn("Fatal Python error: boom", shown)
        self.assertNotIn("test_ok_150", shown)
        full = Path(re.search(r"Full output: (\S+)\]", shown).group(1))
        self.assertIn("test_ok_150", full.read_text())
        # Task 113 review 4: output past HELD_BYTES is spilled to the full copy, never streamed through unbounded.
        line, repeat, rounds = "test_x (m.T.test_x) ... ok\n", 27_000, 100
        (root / "tests" / "test_flood.py").write_text(
            "import sys, unittest\nclass T(unittest.TestCase):\n    def test_flood(self):\n"
            f"        for _ in range({rounds}):\n            sys.stdout.write({line!r} * {repeat})\n"
            "        sys.stdout.flush()\n    def test_zz(self): self.assertEqual('title', 'tit')\n")
        flooded = subprocess.run(tee + ["python3 -B -m unittest discover -s tests -p test_flood.py"], cwd=root,
                                 env=env, capture_output=True, text=True)
        self.assertEqual(flooded.returncode, 1)
        shown = flooded.stdout + flooded.stderr
        self.assertLess(len(shown.encode()), 24_000)
        self.assertGreater(len(line) * repeat * rounds, command_tee.HELD_BYTES)
        for kept in ("byte(s) in the middle of its output were not read for this view", "FAIL: test_zz (test_flood.T",
                     "AssertionError: 'title' != 'tit'", "Ran 2 tests in ", "FAILED (failures=1)"):
            self.assertIn(kept, shown)
        full = Path(re.search(r"Full output: (\S+)\]", shown).group(1))
        self.assertGreater(full.stat().st_size, len(line) * repeat * rounds)  # every byte, the footer too
        with full.open("rb") as saved:
            saved.seek(-200, os.SEEK_END)
            self.assertIn(b"FAILED (failures=1)", saved.read())


class CarryForward(BranchFixture):
    """Task 104's handoff: accepted work reaches the next task's branch and the runtime its worker runs, in real git.

    Task 104's accepted checkpoint, sibling accepted work (Tasks 80 and 101) and work that is not accepted (Task
    103 awaiting its final review, a failed workflow, a WIP and a failed review) are recorded as the ledger records
    them; no model, activation or real Companion runs."""
    CLAIMED, AT, ENDED = "2026-11-03T21:08:18Z", "2026-11-03T21:53:21Z", "2026-11-03T22:56:08Z"

    def setUp(self):
        super().setUp()
        for task_id in (5, 76, 80, 101, 103, 104, 106):
            self.write(todo_ticket(task_id))

    def work(self, task_id: int, files: dict, *, outcome: str | None = "completed", label: str = "reviewed",
             review: str = "passed", base: str = "main") -> str:
        """Commit `files` on the task's own branch from `base` and record it as that task's ledger does."""
        self.write(todo_ticket(task_id))  # project ownership is resolved from canonical tickets
        name = f"task/{task_id}-work"
        self.git("switch", "--quiet", "-c", name, base)
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        self.git("add", *files)
        self.git("commit", "--quiet", "-m", f"Task #{task_id}")
        sha = self.sha()
        self.git("switch", "--quiet", "main")
        ledger_store = te.Ledger(self.workflow, task_id)
        with ledger_store.locked():
            ledger = ledger_store.load()
            ledger["branch"] = {"kind": task_branches.KIND, "task_id": task_id, "name": name, "base_ref": "main",
                                "base_sha": self.sha(base), "state": "ready", "generation": 1,
                                "workflows": [f"{task_id}-w1"], "previous": [],
                                "checkpoints": [{"sha": sha, "label": label, "review": review, "at": self.AT}]}
            ledger["history"] = [{"workflow_id": f"{task_id}-w1", "outcome": outcome, "claimed_at": self.CLAIMED,
                                  "ended_at": self.ENDED}] if outcome else []
            ledger_store.write(ledger)
        return sha

    def policy(self) -> dict:
        return self.config()["branches"]

    def contains(self, older: str, newer: str) -> bool:
        return run_git(self.repo, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def test_accepted_ancestry_does_not_prove_reverted_content_is_present(self):
        accepted = self.work(104, {"validation.txt": "reviewed validation\n"})
        self.git("merge", "--ff-only", accepted)
        self.git("revert", "--no-edit", accepted)
        self.assertTrue(self.contains(accepted, self.sha()))
        with self.assertRaisesRegex(task_branches.BranchError, r"Task #104's accepted work .* is not established in"):
            task_branches.carry_base(self.board_obj(), self.policy())

    def test_moving_an_accepted_file_does_not_count_as_reverting_it(self):
        accepted = self.work(104, {"validation.txt": "reviewed validation\n"})
        self.git("merge", "--ff-only", accepted)
        self.git("mv", "validation.txt", "validation-record.txt")
        self.git("commit", "--quiet", "-m", "Move validation record")
        self.assertEqual(task_branches.carry_base(self.board_obj(), self.policy())["sha"], self.sha())

    def test_a_similar_rename_cannot_hide_reverted_accepted_logic(self):
        padding = "".join(f"# retained line {n}\n" for n in range(80))
        accepted = self.work(104, {"behavior.py": "ENABLED = True\n" + padding})
        self.git("merge", "--ff-only", accepted)
        self.git("mv", "behavior.py", "renamed.py")
        (self.repo / "renamed.py").write_text("ENABLED = False\n" + padding)
        self.git("add", "renamed.py")
        self.git("commit", "--quiet", "-m", "Rename beside reverted accepted logic")
        self.assertIn("R", self.git("diff", "--name-status", "-M", accepted, self.sha()))
        self.assertIn("behavior.py", task_branches._reverted_paths(self.repo, accepted, self.sha()))
        with self.assertRaisesRegex(task_branches.BranchError, r"is not established in behavior.py"):
            task_branches.carry_base(self.board_obj(), self.policy())

    def test_reverting_accepted_logic_beside_an_unrelated_edit_holds_the_handoff(self):
        path = self.repo / "behavior.py"
        path.write_text("ENABLED = False\n\ndef other():\n    return 1\n")
        self.git("add", "behavior.py")
        self.git("commit", "--quiet", "-m", "Behavior base")
        accepted = self.work(104, {"behavior.py": "ENABLED = True\n\ndef other():\n    return 1\n"})
        self.git("merge", "--ff-only", accepted)
        path.write_text("ENABLED = False\n\ndef other():\n    return 2\n")
        self.git("commit", "--quiet", "-am", "Revert behavior beside an unrelated edit")
        self.assertTrue(self.contains(accepted, self.sha()))
        with self.assertRaisesRegex(task_branches.BranchError,
                                    r"Task #104's accepted work .* is not established in behavior.py"):
            task_branches.carry_base(self.board_obj(), self.policy())
        # The attestation before a successor's first model phase says the same of its HEAD and recorded base.
        self.write(todo_ticket(5))
        problems = task_branches.prelaunch(self.board_obj(), self.config(), 5, te.PACKAGE, None, "5-w1",
                                           validated=False, ticket=todo_ticket(5))["problems"]
        self.assertTrue(any("is not established in behavior.py" in p for p in problems), problems)

    def behavior_base(self) -> str:
        path = self.repo / "behavior.py"
        path.write_text("ENABLED = False\n\ndef other():\n    return 1\n")
        self.git("add", "behavior.py")
        self.git("commit", "--quiet", "-m", "Behavior base")
        accepted = self.work(104, {"behavior.py": "ENABLED = True\n\ndef other():\n    return 1\n"})
        self.git("merge", "--ff-only", accepted)
        return accepted

    def test_a_later_accepted_edit_supersedes_only_what_its_review_saw_established(self):
        accepted = self.behavior_base()
        # Task 109's reviewed change was made on a tree holding Task 104's edit and changed it: that is deliberate.
        later = self.work(109, {"behavior.py": "ENABLED = 'later'\n\ndef other():\n    return 1\n"}, base=accepted)
        self.assertEqual(task_branches.carry_base(self.board_obj(), self.policy())["sha"], later)

    def test_a_later_accepted_edit_made_after_accepted_work_was_lost_does_not_supersede_it(self):
        accepted = self.behavior_base()
        self.git("revert", "--no-edit", accepted)
        # Task 109's reviewed change was made once Task 104's edit was already gone, and touched another line only:
        # its review never saw that edit, so the file is not established, whatever its later accepted content.
        self.work(109, {"behavior.py": "ENABLED = False\n\ndef other():\n    return 2\n"})
        with self.assertRaisesRegex(task_branches.BranchError,
                                    r"Task #104's accepted work .* is not established in behavior.py"):
            task_branches.carry_base(self.board_obj(), self.policy())

    def test_the_next_task_branch_carries_accepted_work_only_and_names_it(self):
        accepted = {80: self.work(80, {"report.txt": "80\n"}), 101: self.work(101, {"follow.txt": "101\n"}),
                    104: self.work(104, {"validation.txt": "104 selection and metrics\n"})}
        refused = [self.work(103, {"chat.txt": "awaiting final review\n"}, outcome=None),
                   self.work(90, {"failed.txt": "x\n"}, outcome="failed"),
                   self.work(91, {"wip.txt": "x\n"}, label="wip", review="pending"),
                   self.work(92, {"unreviewed.txt": "x\n"}, review="failed")]
        self.assertEqual(self.run_task()[0], "awaiting_gate")
        rec = self.rec()
        self.assertEqual([(c["task_id"], c["sha"]) for c in rec["carried"]], sorted(accepted.items()))
        self.assertTrue(all(self.contains(sha, rec["base_sha"]) for sha in accepted.values()))
        self.assertFalse(any(self.contains(sha, rec["base_sha"]) for sha in refused))
        self.assertTrue(self.contains(self.base, rec["base_sha"]))
        self.assertEqual(rec["base_ref"], "main")
        self.assertEqual((self.repo / "validation.txt").read_text(), "104 selection and metrics\n")
        for name in ("chat.txt", "failed.txt", "wip.txt", "unreviewed.txt"):
            self.assertFalse((self.repo / name).exists(), name)
        # The successor's own change is measured from the carried base: carried work is never reviewed as its own.
        self.assertEqual(task_evidence._changed_paths(self.board_obj(), 5), ["task-5.txt"])
        log = self.git("log", "--format=%an|%s", rec["base_sha"]).splitlines()
        self.assertIn(f"{task_branches.CARRY_NAME}|Harmony carry-forward: accepted Task #104", log)
        # Every sibling's history is kept, and the same accepted work gives the same commit again.
        self.assertEqual(task_branches.carry_base(self.board_obj(), self.policy(), exclude=5)["sha"], rec["base_sha"])
        self.assertEqual(self.sha("main"), self.base)  # the approved base itself is never moved
        self.assertEqual(self.ledger()["active"]["state"], "awaiting_gate")
        self.assertEqual(te.execution_view(self.workflow, self.runs, 5)["branch"]["carried"], rec["carried"])
        # A project that is not Harmony itself keeps the Companion's own package for its workers.
        self.assertIsNone(task_branches.worker_package(self.board_obj(), self.policy()))
        self.assertIsNone(task_branches.runtime_problem(self.board_obj(), self.policy(), te.PACKAGE))

    def test_one_line_of_accepted_work_is_used_as_it_is_without_a_carry_commit(self):
        first = self.work(80, {"report.txt": "80\n"})
        later = self.work(104, {"validation.txt": "104\n"}, base=first)
        carry = task_branches.carry_base(self.board_obj(), self.policy())
        self.assertEqual((carry["sha"], [c["task_id"] for c in carry["carried"]]), (later, [80, 104]))
        self.git("merge", "--quiet", "--ff-only", later)  # once the base has it, nothing is carried
        self.assertEqual(task_branches.carry_base(self.board_obj(), self.policy()),
                         {"sha": later, "base_sha": later, "carried": []})

    def test_conflicting_accepted_work_holds_new_work_explicitly_and_changes_nothing(self):
        self.work(101, {"README.md": "follow\n"})
        self.work(104, {"README.md": "metrics\n"})
        before = (self.branches(), self.head(), self.git("status", "--porcelain"))
        self.write(todo_ticket(5))
        problem = task_branches.start_problem(self.board_obj(), self.config(), 5, [])
        self.assertIn("Task #104's accepted work conflicts with main and accepted Tasks #101 (in README.md)", problem)
        self.assertIn("Next action: combine them on main yourself", problem)
        self.assertEqual(self.ensure(), problem)
        self.assertIsNone(self.rec())
        self.assertEqual((self.branches(), self.head(), self.git("status", "--porcelain")), before)

    def test_accepted_work_that_is_gone_is_named_never_skipped(self):
        self.work(104, {"validation.txt": "104\n"})
        ledger_store = te.Ledger(self.workflow, 104)
        with ledger_store.locked():
            ledger = ledger_store.load()
            ledger["branch"]["checkpoints"][0]["sha"] = "0123456789abcdef0123456789abcdef01234567"
            ledger_store.write(ledger)
        self.write(todo_ticket(5))
        self.assertIn("Task #104's accepted checkpoint 0123456789ab is not in this repository",
                      task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        self.assertIsNone(self.rec())

    def harmony_project(self) -> dict:
        """This project is Harmony itself: its base holds an older package; Task 104's accepted checkpoint holds the
        real validation selection and metrics code of this checkout; Task 103's work still awaits its final review."""
        package = {"harmony/task_execution_runner.py": "# runner\n", "harmony/task_evidence.py": "# before 104\n",
                   "harmony/task_execution.py": "# before 104\n", "harmony/tests/test_x.py": "# a test\n"}
        for path, text in package.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "older package")
        self.base = self.sha("main")
        accepted = {f"harmony/{name}": (te.PACKAGE / name).read_text() for name in ("task_evidence.py",
                                                                                     "task_execution.py")}
        self.work(104, accepted)
        self.work(103, {"harmony/chat_start.py": "# awaiting final review\n"}, outcome=None)
        return accepted

    def test_the_successor_worker_runs_the_accepted_package_with_104s_selection_and_metrics(self):
        accepted = self.harmony_project()
        package = task_branches.worker_package(self.board_obj(), self.policy())
        self.assertTrue((package.parent / te.RUNTIME_MARK).is_file())
        self.assertEqual(package.parent.parent, (self.workflow / "runtime").resolve())
        evidence = (package / "task_evidence.py").read_text()
        self.assertEqual(evidence, accepted["harmony/task_evidence.py"])
        for code in ("def ui_scope_file", "MAX_VALIDATION_RUNS", '"tests_executed"', '"elapsed_s"'):
            self.assertIn(code, evidence)
        self.assertIn('ledger["validation_runs"]', (package / "task_execution.py").read_text())
        self.assertFalse((package / "chat_start.py").exists())  # unaccepted work is never promoted
        self.assertFalse((package / "tests").exists())
        self.assertIsNone(task_branches.runtime_problem(self.board_obj(), self.policy(), package))
        self.assertEqual(task_branches.worker_package(self.board_obj(), self.policy()), package)  # one copy
        # The product dispatcher reads harmony.json and chooses that same package for every worker.
        (self.repo / "harmony.json").write_text(json.dumps(BRANCHED))
        self.assertEqual(te.worker_package(self.board_obj()), package)
        (self.repo / "harmony.json").write_text(json.dumps({"execution": {"version": 1}}))
        self.assertEqual(te.worker_package(self.board_obj()), te.runtime_package(self.board_obj()))

    def test_a_worker_on_an_older_runtime_stops_before_any_provider_runs(self):
        self.harmony_project()
        older = te.freeze_files(self.workflow / "runtime", [
            (Path("task_execution_runner.py"), b"# runner\n", 0o644),
            (Path("task_evidence.py"), b"# before 104\n", 0o644), (Path("task_execution.py"), b"# before 104\n", 0o644)])
        problem = task_branches.runtime_problem(self.board_obj(), self.policy(), older)
        self.assertIn("lacks accepted work of Tasks #104 (harmony/task_evidence.py, harmony/task_execution.py)",
                      problem)
        self.write(todo_ticket(5))
        self.assertEqual(self.start(5, "start-000000000005")[0], 202)
        invoke, calls = self.genuine(self.writer())
        with mock.patch.object(te, "PACKAGE", older):
            state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs,
                                  invoke=invoke, config=self.httpd.execution_config, lock=self.locks[-1])
        self.assertEqual((state, calls), ("stopped", []))
        self.assertIn("would run an older Harmony", self.ledger()["active"]["reason"])
        self.assertIn("Next action:", self.ledger()["active"]["reason"])

    def older_runtime(self) -> Path:
        return te.freeze_files(self.workflow / "runtime", [
            (Path("task_execution_runner.py"), b"# runner\n", 0o644),
            (Path("task_evidence.py"), b"# before 104\n", 0o644), (Path("task_execution.py"), b"# before 104\n", 0o644)])

    def test_once_the_base_holds_accepted_work_an_older_runtime_is_still_refused(self):
        self.harmony_project()
        self.git("merge", "--quiet", "--ff-only", self.ledger(104)["branch"]["checkpoints"][0]["sha"])
        carry = task_branches.carry_base(self.board_obj(), self.policy())
        self.assertEqual(carry["carried"], [])  # nothing is carried any more: the base has it
        problem = task_branches.runtime_problem(self.board_obj(), self.policy(), self.older_runtime())
        self.assertIn("lacks the approved base main (harmony/task_evidence.py, harmony/task_execution.py)", problem)
        package = task_branches.worker_package(self.board_obj(), self.policy())
        self.assertIsNone(task_branches.runtime_problem(self.board_obj(), self.policy(), package))

    def test_an_existing_branch_lacking_later_accepted_work_is_held_explicitly_and_untouched(self):
        self.work(5, {"task-5.txt": "earlier work\n"}, outcome=None)  # made before Task 104's work was accepted
        self.work(104, {"validation.txt": "104\n"})
        self.write(todo_ticket(5))
        before = (self.branches(), self.head(), self.sha("task/5-work"), self.git("status", "--porcelain"))
        problem = task_branches.start_problem(self.board_obj(), self.config(), 5, [])
        self.assertIn("Task #5's branch task/5-work was made before accepted work of Tasks #104, which it lacks",
                      problem)
        self.assertIn("Next action: while no worker runs, `git switch task/5-work` and `git merge", problem)
        self.assertEqual(self.ensure(), problem)  # every provider start refuses it too
        self.assertEqual((self.branches(), self.head(), self.sha("task/5-work"), self.git("status", "--porcelain")),
                         before)
        self.git("switch", "--quiet", "task/5-work")
        self.git("merge", "--quiet", "--no-edit", self.ledger(104)["branch"]["checkpoints"][0]["sha"])
        self.git("switch", "--quiet", "main")
        self.assertIsNone(task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        self.assertIsNone(self.ensure())
        self.assertEqual(self.head(), "task/5-work")

    def test_a_live_worker_of_an_older_runtime_holds_the_queue_until_it_ends(self):
        """An older supervisor dispatches from its own copy when its worker exits, and no newer code runs in it; every
        Harmony's advance launches nothing while the queue is paused, so the queue holds until that worker ends."""
        self.harmony_project()
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            doc = qstore.load()
            doc["entries"] = [{"entry_id": "q1", "task_id": 5, "queued_at": self.AT, "queued_by": "human"}]
            qstore.write(doc)
        board, held = self.board_obj(), te._worker_lock(self.workflow, 104)  # Task 104's old worker still lives
        try:
            task_queue.hold_stale_runtimes(board, self.config(), te._now())
            paused = qstore.load()["paused"]
            self.assertEqual((paused["kind"], paused["task_id"], paused["workflow_id"], paused["decisions"]),
                             ("runtime", 104, "104-w1", ["continue"]))
            self.assertIn("an earlier Harmony started it", paused["reason"])
            self.assertIn("Next action: let it finish (it is not interrupted)", paused["reason"])
            dispatch = mock.Mock()
            result = task_queue.advance(board, self.config(), live=[], actor="test", now=te._now(), dispatch=dispatch,
                                        runs_dir=self.runs)
            self.assertEqual((result["dispatched"], dispatch.called), ([], False))
            self.assertEqual(qstore.load()["paused"]["kind"], "runtime")
            # A human Continue while it lives never lifts the hold, not even for a moment: the old supervisor's exit
            # advance can come between any two queue-lock holders, so the hold is kept under the lock.
            before = qstore.load()
            with self.assertRaises(task_queue.QueueError) as refused:
                task_queue.decide(board, "continue", 104, expected_revision=before["revision"], now=te._now())
            self.assertEqual(refused.exception.code, 409)
            self.assertIn("worker of an older Harmony still runs", str(refused.exception))
            self.assertEqual(qstore.load(), before)
            # A worker recorded as running the accepted package holds nothing; an older recorded one does.
            marker = te.worker_runtime_path(self.workflow, 104, "104-w1")
            marker.write_text(f"{task_branches.worker_package(board, self.policy())}\n")
            task_queue.hold_stale_runtimes(board, self.config(), te._now())
            self.assertIsNone(qstore.load()["paused"])
            marker.write_text(f"{self.older_runtime()}\n")
            task_queue.hold_stale_runtimes(board, self.config(), te._now())
            self.assertIn("would run an older Harmony", qstore.load()["paused"]["reason"])
        finally:
            held.close()
        # The worker's lock is free, but its older supervisor has yet to run its exit advance: Continue and the
        # accepted version's own advance both keep the hold, and that supervisor's advance (every version launches
        # nothing while the queue is paused) then finds it in place and starts nothing from its older copy.
        with mock.patch.object(te, "runner_lives", return_value=True) as lives:
            with self.assertRaises(task_queue.QueueError) as refused:
                task_queue.decide(board, "continue", 104, expected_revision=qstore.load()["revision"], now=te._now())
            self.assertIn("supervisor has not finished advancing the queue", str(refused.exception))
            task_queue.hold_stale_runtimes(board, self.config(), te._now())
            self.assertEqual(qstore.load()["paused"]["kind"], "runtime")
            dispatch = mock.Mock()
            result = task_queue.advance(board, self.config(), live=[], actor="execution-queue", now=te._now(),
                                        dispatch=dispatch, runs_dir=self.runs, exited=(104, "104-w1"))
            self.assertEqual((result["dispatched"], dispatch.called), ([], False))
            self.assertEqual(qstore.load()["paused"]["kind"], "runtime")
            lives.assert_called_with(104, "104-w1")
        with mock.patch.object(te, "runner_lives", return_value=False):
            task_queue.hold_stale_runtimes(board, self.config(), te._now())  # both ended: the hold lifts itself
        doc = qstore.load()
        self.assertIsNone(doc["paused"])
        self.assertEqual(doc["history"][-1]["outcome"], "runtime_released")
        self.assertEqual([e["task_id"] for e in doc["entries"]], [5])  # the queued task is kept, never skipped

    def test_a_runner_is_found_by_its_task_and_workflow_and_an_unreadable_process_table_is_not_gone(self):
        table = ("/usr/bin/python3 /x/.workflow/runtime/abc/harmony/task_execution_runner.py --workflow-dir /x "
                 "--task-id 104 --workflow-id 104-w1 --token t --lock-fd 5\n"
                 "/usr/bin/python3 /x/harmony/task_execution_runner.py --deliver --task-id 7 --workflow-id 7-w1\n")
        # KickoffFixture replaces runner_lives for its fake dispatcher. Restore
        # the actual helper for this direct process-table contract test.
        with mock.patch.object(te.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=table)):
            self.assertTrue(REAL_RUNNER_LIVES(104, "104-w1"))
            self.assertFalse(REAL_RUNNER_LIVES(104, "104-w2"))
            self.assertFalse(REAL_RUNNER_LIVES(10, "104-w1"))
            self.assertFalse(REAL_RUNNER_LIVES(7, "7-w1"))  # a delivery run supervises no worker
        with mock.patch.object(te.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertTrue(REAL_RUNNER_LIVES(104, "104-w2"))
        with mock.patch.object(te.subprocess, "run", side_effect=OSError("no ps")):
            self.assertTrue(REAL_RUNNER_LIVES(104, "104-w2"))

    def test_the_product_dispatcher_records_the_accepted_package_its_worker_runs(self):
        self.harmony_project()
        (self.repo / "harmony.json").write_text(json.dumps(BRANCHED))
        self.write(todo_ticket(5))
        board = self.board_obj()
        with mock.patch.object(te, "begin_dispatch", return_value=("token", open(self.workflow / ".l", "a+"))), \
                mock.patch.object(te.subprocess, "Popen") as popen:
            te.spawn_worker(board, 5, "5-w1", runs_dir=self.runs)
        package = task_branches.worker_package(board, self.policy())
        self.assertEqual(popen.call_args.args[0][1], str(package / "task_execution_runner.py"))
        self.assertEqual(te.worker_runtime_path(self.workflow, 5, "5-w1").read_text().strip(), str(package))

    def amend(self, task_id: int, change) -> None:
        ledger_store = te.Ledger(self.workflow, task_id)
        with ledger_store.locked():
            ledger = ledger_store.load()
            change(ledger)
            ledger_store.write(ledger)

    LATE = "2026-11-03T23:10:00Z"  # after ENDED: Tasks 85, 95 and 109 were checkpointed after their final review

    def test_a_checkpoint_made_after_its_completed_workflow_ended_is_accepted(self):
        sha = self.work(109, {"budget.txt": "default off\n"})
        self.work(90, {"failed.txt": "x\n"}, outcome="failed")
        for task_id in (109, 90):
            self.amend(task_id, lambda ledger: ledger["branch"]["checkpoints"][0].update(at=self.LATE))
        self.assertEqual(task_branches.accepted_work(self.board_obj()), [{"task_id": 109, "sha": sha}])
        # A checkpoint naming its workflow is that workflow's, whenever it was made.
        self.amend(90, lambda ledger: ledger["branch"]["checkpoints"][0].update(workflow_id="90-w1"))
        self.assertEqual([w["task_id"] for w in task_branches.accepted_work(self.board_obj())], [109])
        self.assertEqual(self.run_task()[0], "awaiting_gate")
        self.assertEqual([(c["task_id"], c["sha"]) for c in self.rec()["carried"]], [(109, sha)])

    def reviewed_only(self, task_id: int, files: dict) -> None:
        """A completed workflow whose reviewed change was never checkpointed (Task 106): its ledger as recorded."""
        owned = {path: "file:False:" + sha(text.encode()) for path, text in files.items()}
        self.amend(task_id, lambda ledger: ledger.update(
            branch={"kind": task_branches.KIND, "task_id": task_id, "name": f"task/{task_id}-work", "base_ref": "main",
                    "base_sha": self.base, "state": "ready", "generation": 1, "workflows": [f"{task_id}-w2"],
                    "previous": [], "checkpoints": [],
                    "changes": {"owned": owned, "mixed": {}, "open": None,
                                "reviewed": {"node": "review-3", "workflow_id": f"{task_id}-w2",
                                             "head_sha": self.base, "owned": owned}}},
            history=[{"workflow_id": f"{task_id}-w2", "outcome": "completed", "claimed_at": self.CLAIMED,
                      "ended_at": self.ENDED}]))
        self.git("branch", f"task/{task_id}-work", self.base)

    def human_commit(self, branch: str, files: dict) -> str:
        self.git("switch", "--quiet", "-c", branch, self.base)
        for path, text in files.items():
            (self.repo / path).write_text(text)
        self.git("add", *files)
        self.git("commit", "--quiet", "-m", "Preserve reviewed work")
        commit = self.sha()
        self.git("switch", "--quiet", "main")
        return commit

    def test_a_completed_reviewed_change_without_a_checkpoint_is_carried_from_its_exact_commit_or_held(self):
        files = {"badge.js": "phase badge\n", "badge.css": ".badge{}\n"}
        self.reviewed_only(106, files)
        self.amend(94, lambda ledger: ledger.update(  # a completed workflow that changed nothing
            branch={"kind": task_branches.KIND, "task_id": 94, "name": "task/94-work", "base_ref": "main",
                    "base_sha": self.base, "state": "ready", "generation": 1, "workflows": ["94-w2"], "previous": [],
                    "checkpoints": []},
            history=[{"workflow_id": "94-w2", "outcome": "completed", "claimed_at": self.CLAIMED,
                      "ended_at": self.ENDED}]))
        self.git("branch", "task/94-work", self.base)
        # Nothing holds the reviewed change: no new work starts without it, and none is told it is fine.
        self.human_commit("codex/other", {"badge.js": "something else\n", "badge.css": ".badge{}\n"})
        self.write(todo_ticket(5))
        problem = task_branches.start_problem(self.board_obj(), self.config(), 5, [])
        self.assertIn("Task #106's workflow 106-w2 completed with a reviewed change no checkpoint or commit holds "
                      "(badge.css, badge.js)", problem)
        self.assertIn("Open that task's Inspect in Companion to prepare or approve its reviewed checkpoint", problem)
        self.assertIn("Already-approved queued work continues automatically when eligible", problem)
        self.assertIsNone(self.rec())
        # A human's commit of exactly the reviewed change on its reviewed head is that work, and is carried.
        commit = self.human_commit("codex/preserve-106", files)
        audit = {w["task_id"]: w for w in task_branches.completed_work(self.board_obj(), exclude=5)}
        self.assertEqual((audit[106]["state"], audit[106]["sha"]), ("reviewed_commit", commit))
        self.assertEqual(audit[94]["state"], "no_code")
        self.assertEqual(self.run_task()[0], "awaiting_gate")
        self.assertEqual([(c["task_id"], c["sha"]) for c in self.rec()["carried"]], [(106, commit)])
        self.assertEqual((self.repo / "badge.js").read_text(), "phase badge\n")

    def test_a_branch_with_no_work_of_its_own_is_moved_to_later_accepted_work(self):
        # Task 110's branch was made 23 seconds before Task 109's checkpoint and holds nothing of its own yet.
        self.amend(5, lambda ledger: ledger.update(branch={
            "kind": task_branches.KIND, "task_id": 5, "name": "task/5-early", "base_ref": "main",
            "base_sha": self.base, "state": "ready", "generation": 1, "workflows": [], "previous": [],
            "checkpoints": [], "carried": []}))
        self.git("branch", "task/5-early", self.base)
        sha = self.work(109, {"budget.txt": "default off\n"})
        self.write(todo_ticket(5))
        self.assertIsNone(task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        self.assertIsNone(self.ensure())
        rec = self.rec()
        self.assertEqual((self.head(), self.sha("task/5-early"), rec["base_sha"]), ("task/5-early", sha, sha))
        self.assertEqual(([(c["task_id"], c["sha"]) for c in rec["carried"]], rec["rebased"][0]["from"]),
                         ([(109, sha)], self.base))

    def test_the_first_model_phase_is_preceded_by_an_attestation_of_what_it_runs(self):
        sha = self.work(104, {"validation.txt": "104\n"})
        seen = []
        real = task_branches.prelaunch

        def attest(*args, **kwargs):
            seen.append(len(self.ledger()["active"]["attempts"]))
            return real(*args, **kwargs)
        with mock.patch.object(task_branches, "prelaunch", side_effect=attest):
            self.assertEqual(self.run_task()[0], "awaiting_gate")
        self.assertEqual(seen, [0])  # once per workflow, before any attempt
        attested = self.ledger()["active"]["prelaunch"]
        self.assertEqual((attested["workflow_id"], attested["problems"], attested["runtime_problem"]),
                         ("5-w1", [], None))
        self.assertEqual(attested["accepted"], [{"task_id": 104, "sha": sha, "in_head": True, "in_base": True}])
        self.assertEqual(attested["context_budget"], {"enabled": False, "configured": False,
                                                      "default_off": True})  # Task 109: off
        self.assertEqual(attested["package"], str(te.PACKAGE))
        self.assertEqual(attested["head_sha"], self.rec()["base_sha"])

    def test_the_attestation_refuses_a_base_lacking_accepted_work_no_plan_and_an_unrequested_experiment(self):
        accepted = self.work(104, {"validation.txt": "104\n"})
        # Task 110's branch as recorded: made on the older base, before Task 104 was accepted.
        self.amend(5, lambda ledger: ledger.update(branch={
            "kind": task_branches.KIND, "task_id": 5, "name": "task/5-early", "base_ref": "main",
            "base_sha": self.base, "state": "ready", "generation": 1, "workflows": [], "previous": [],
            "checkpoints": [], "carried": []}))
        self.git("branch", "task/5-early", self.base)
        self.amend(76, lambda ledger: ledger.update(history=[{  # completed before branches were recorded
            "workflow_id": "76-w3", "outcome": "completed", "claimed_at": self.CLAIMED, "ended_at": self.ENDED}]))
        config = {**self.config(), "validation": {"test_suites": [{"directory": "tests", "pattern": "test_x.py"}]}}

        def problems(plan=None, **kwargs):
            return task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, plan, "5-w1", **kwargs)["problems"]
        found = problems()
        self.assertIn(f"Task #104's accepted work {accepted[:12]} is not in the recorded execution base "
                      f"{self.base[:12]}", found)
        self.assertIn(f"Task #104's accepted work {accepted[:12]} is not in this checkout's HEAD", found)
        self.assertIn("the project's validation profile is configured, but no validation plan was derived for this "
                      "workflow, so its changes would be checked by nothing", found)
        self.assertIn("the validation plan selects no check, so this workflow's changes would be checked by nothing",
                      problems({"checks": [], "gaps": []}))
        self.assertIn("the validation plan has gaps: no jsdom", problems({"checks": [{"id": "x"}], "gaps": ["no jsdom"]}))
        # An attended workflow (Harmony collects no evidence itself) still needs the plan its profile derives.
        self.assertIn("the project's validation profile is configured, but no validation plan was derived for this "
                      "workflow, so its changes would be checked by nothing", problems(validated=False))
        experiment = "the context experiment is enabled by default; it requires an explicit opt-in"
        with mock.patch.object(context_budget, "enabled", return_value=True):
            self.assertIn(experiment, problems())
        # The default stays off. The separate explicit opt-in still works.
        opted = {**config, "context": {"budgeted": True}}
        self.assertNotIn(experiment, task_branches.prelaunch(self.board_obj(), opted, 5, te.PACKAGE, None,
                                                             "5-w1")["problems"])
        attested = task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, None, "5-w1")
        self.assertEqual([(w["task_id"], w["state"]) for w in attested["unaccounted"]], [(76, "unbranched")])
        # Entered, the branch is moved to the base with Task 104's work; then the attestation holds.
        self.assertIsNone(self.ensure())
        self.assertEqual(problems({"checks": [{"id": "x"}], "gaps": []}), [])
        self.assertEqual(problems({"checks": [{"id": "x"}], "gaps": []}, validated=False), [])

    def test_the_attestation_checks_each_predecessor_the_ticket_names_by_task(self):
        accepted = self.work(104, {"validation.txt": "104\n"})
        self.amend(85, lambda ledger: ledger.update(history=[{
            "workflow_id": "85-w1", "outcome": "completed", "claimed_at": self.CLAIMED, "ended_at": self.ENDED}]))
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure())
        ticket = todo_ticket(5, details="Builds on #104's validation and #109's experiment, which stays off.",
                             acceptance_criteria=["Verify #104 and #109 are present. UI consistency remains #111's."],
                             relations=[{"type": "depends_on", "task_id": n} for n in (104, 109)])
        config = {**self.config(), "validation": {"test_suites": [{"directory": "tests", "pattern": "test_x.py"}]}}
        plan = {"checks": [{"id": "x"}], "gaps": []}

        def attest(ticket):
            return task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, plan, "5-w1", ticket=ticket)
        self.assertEqual(task_branches.named_predecessors(ticket, 5), [104, 109])  # never #111, deferred to it
        attested = attest(ticket)
        self.assertEqual(attested["problems"], ["Task #109 is a declared dependency but has no accepted workflow to "
                                                "carry (no execution ledger of it exists here)"])
        self.assertEqual([(r["task_id"], r["state"], r["sha"], r["in_base"], r["in_head"], r["in_runtime"])
                          for r in attested["required"]],
                         [(104, "checkpoint", accepted, True, True, True),
                          (109, "unknown", None, False, False, False)])
        # A named predecessor whose completed work is not carried holds the start, even though discovery alone
        # would only list it as unaccounted.
        found = attest({**ticket, "details": "Builds on #85.",
                        "relations": [{"type": "depends_on", "task_id": 85}]})["problems"]
        self.assertTrue([p for p in found if p.startswith("Task #85, which this task builds on, has completed work "
                                                          "that is not carried (unbranched")], found)

    def test_a_harmony_successor_requires_its_coordinator_to_collect_evidence(self):
        self.work(104, {"validation.txt": "104\n"})
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure())
        (self.repo / "harmony").mkdir(exist_ok=True)
        (self.repo / "harmony" / "task_execution_runner.py").write_text("# Harmony fixture\n")
        config = {**self.config(), "validation": {"test_suites": [{"directory": "tests", "pattern": "test_x.py"}]}}
        ticket = todo_ticket(5, scope={"summary": "Consume #104's validation plan."},
                             relations=[{"type": "depends_on", "task_id": 104}])
        plan = {"checks": [{"id": "x"}], "gaps": []}
        result = task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, plan, "5-w1",
                                          ticket=ticket, validated=False)
        refused = ("this workflow of Harmony itself does not collect validation (its approval carries no unattended "
                   "limits), so its change and the work it declares it builds on would be verified by nothing before "
                   "review")
        self.assertIn(refused, result["problems"])
        self.assertFalse(result["validation"]["collected_by_harmony"])
        # A derived plan nobody runs is no validation, whether or not the task declares dependencies.
        plain = task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, plan, "5-w1",
                                         ticket=todo_ticket(5), validated=False)
        self.assertIn(refused.replace(" and the work it declares it builds on", ""), plain["problems"])
        self.assertEqual(task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, plan, "5-w1",
                                                 ticket=ticket, validated=True)["problems"], [])

    def test_the_attestation_holds_task_110_until_each_declared_predecessor_is_established(self):
        # Task 110's definition as saved: it consumes #104's mechanism, uses #109 as a regression case and only
        # mentions #97. A task with no execution ledger here is unknown, never one that completed without a change.
        accepted = self.work(104, {"validation.txt": "104\n"})
        self.write(todo_ticket(5))
        self.assertIsNone(self.ensure())
        ticket = todo_ticket(5, scope={"summary": "Verify and close remaining deterministic evidence-driven review "
                                                  "gaps in completed #97/#104.",
                                       "in_scope": ["Use #109's repeated stops as a regression case."]},
                             acceptance_criteria=["Consume #104's current-evidence reuse and validation plan."],
                             relations=[{"type": "depends_on", "task_id": n} for n in (97, 104, 109)])
        config = {**self.config(), "validation": {"test_suites": [{"directory": "tests", "pattern": "test_x.py"}]}}
        plan = {"checks": [{"id": "x"}], "gaps": []}

        def attest():
            return task_branches.prelaunch(self.board_obj(), config, 5, te.PACKAGE, plan, "5-w1", ticket=ticket)
        self.assertEqual(task_branches.named_predecessors(ticket, 5), [97, 104, 109])
        attested = attest()
        self.assertEqual([(r["task_id"], r["state"]) for r in attested["required"]],
                         [(97, "unknown"), (104, "checkpoint"), (109, "unknown")])
        unknown = "Task #{} is a declared dependency but has no accepted workflow to carry (no execution ledger of it " \
                  "exists here)"
        self.assertEqual(attested["problems"], [unknown.format(97), unknown.format(109)])
        self.amend(109, lambda ledger: ledger.update(history=[{  # a ledger whose workflows never completed
            "workflow_id": "109-w1", "outcome": "failed", "claimed_at": self.CLAIMED, "ended_at": self.ENDED}]))
        attested = attest()
        self.assertEqual([r["state"] for r in attested["required"] if r["task_id"] == 109], ["not_completed"])
        self.assertEqual(attested["problems"], [unknown.format(97),
                                                "Task #109 is a declared dependency but has no accepted workflow to carry"])
        # Once their checkpoints are accepted and the branch holds them, the attestation establishes each predecessor
        # everywhere the first model phase runs: the recorded base, HEAD and the worker's runtime.
        policy = self.work(97, {"policy.txt": "three rounds\n"})
        budget = self.work(109, {"budget.txt": "default off\n"})
        self.assertIsNone(self.ensure())
        attested = attest()
        self.assertEqual(attested["problems"], [])
        self.assertEqual([(r["task_id"], r["sha"], r["in_base"], r["in_head"], r["in_runtime"])
                          for r in attested["required"]],
                         [(97, policy, True, True, True), (104, accepted, True, True, True),
                          (109, budget, True, True, True)])
        self.assertEqual(attested["context_budget"]["default_off"], True)

    def test_a_standing_checkpoint_covers_mixed_and_restored_paths_only_as_the_review_saw_them(self):
        """Task 104's handoff: a path its writer changed that already held other work (task_execution.py) and the
        paths it restores for Task 106 (a human's reconciliation) are checkpointed under the standing authorization
        once a passing review saw exactly their content; changed since, they hold for a human as before. The
        reconciliation named the bytes of an earlier draft (Task 95's server.py after a correction): the human's
        record still establishes the path, and the checkpoint brings the record to what it commits."""
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "branches": {"base": "main"}}})
        self.reviewed_only(106, {"badge.js": "phase badge\n"})
        adapted = "phase badge, adapted to the accepted base\n"
        draft = "file:False:" + sha(b"phase badge, first draft\n")
        self.amend(106, lambda ledger: ledger.update(reconciliation={
            "state": "restored", "why": "reapplied in Task 5", "by": "Norman", "at": self.LATE,
            "workflow_id": "106-w2", "into_task": 5, "source": self.base, "restoration_entries": {"badge.js": draft}}))
        self.write(todo_ticket(5))
        self.assertEqual(self.start(5, "start-000000000005")[0], 202)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                outcome = next(reviews)
                if outcome == "fail":  # other work appears in the tree while the first review runs
                    (self.repo / "shared.txt").write_text("someone else's\n")
                    (self.repo / "badge.js").write_text(adapted)
                return codex_events(verdict(outcome)), 0
            if spec["role"] == "correction":
                (self.repo / "shared.txt").write_text("someone else's\nand the correction's\n")
            (self.repo / "task-5.txt").write_text(spec["role"] + "\n")
            return claude_events(), 0
        invoke, _ = self.genuine(reply)
        lock = self.locks[-1]
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=lock)
        lock.close()
        self.assertEqual(state, "awaiting_gate")
        changes = self.rec()["changes"]
        mixed = {"shared.txt": "it held other uncommitted work before this task's writer changed it"}
        self.assertEqual((sorted(changes["owned"]), changes["mixed"]), (["task-5.txt"], mixed))
        self.assertEqual(sorted(changes["reviewed"]["seen"]), ["badge.js", "shared.txt", "task-5.txt"])
        self.assertEqual(changes["reviewed"]["mixed"], {"shared.txt": "file:False:" + sha(
            b"someone else's\nand the correction's\n")})
        grant = {"id": "checkpoints-1", "by": "norman", "at": self.LATE}

        def settle():
            return task_branches.queue_gate(self.board_obj(), self.config(), [], settle=True, now=te._now(),
                                            authority=lambda task_id, workflow_id: (grant, None))
        # Edited after the review, the mixed path is ambiguous again: nothing is committed, and the reason says so.
        (self.repo / "shared.txt").write_text("someone else's\nand the correction's\nand later\n")
        tip = self.sha()
        gate = settle()
        self.assertIn("ownership of shared.txt is ambiguous (shared.txt: it held other uncommitted work before this "
                      "task's writer changed it), and the last independent review did not see its current content",
                      gate["problem"])
        self.assertEqual((self.sha(), self.rec()["checkpoints"], gate.get("checkpoint")), (tip, [], None))
        # As the passing review saw them, the mixed path and the restored path are this task's reviewed change.
        (self.repo / "shared.txt").write_text("someone else's\nand the correction's\n")
        gate = settle()
        self.assertIsNone(gate["problem"])
        checkpoint = gate["checkpoint"]
        self.assertEqual(checkpoint["paths"], ["badge.js", "shared.txt", "task-5.txt"])
        self.assertEqual(checkpoint["covers"], {"mixed": mixed, "restored": {"badge.js": 106}})
        self.assertEqual(self.git("show", "--name-only", "--format=", checkpoint["sha"]).split(), checkpoint["paths"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.rec()["checkpoints"][0]["covers"], checkpoint["covers"])
        # The human's record now names the bytes reviewed and committed; the earlier record and its author are kept.
        self.assertEqual(checkpoint["refreshed_restorations"], [{"task_id": 106, "paths": ["badge.js"]}])
        record = self.ledger(106)["reconciliation"]
        self.assertEqual(record["restoration_entries"], {"badge.js": "file:False:" + sha(adapted.encode())})
        self.assertEqual((record["refreshed"]["checkpoint"], record["refreshed"]["paths"], record["refreshed"]["task_id"],
                          record["at"], record["by"], record["why"]),
                         (checkpoint["sha"], ["badge.js"], 5, self.LATE, "Norman", "reapplied in Task 5"))
        self.assertEqual([r["restoration_entries"] for r in self.ledger(106)["reconciliations"]], [{"badge.js": draft}])
        # Task 106's restoration rests on this checkpoint: once Task 5 completes, its work carries Task 106's.
        with self.assertRaises(task_branches.BranchError):
            task_branches.accepted_work(self.board_obj())
        self.amend(5, lambda ledger: te._finish(ledger, "completed", None, "2026-11-04T01:00:00Z"))
        self.assertEqual([w["task_id"] for w in task_branches.accepted_work(self.board_obj())], [5])
        self.assertEqual(task_branches.carry_base(self.board_obj(), self.policy())["carried"],
                         [{"task_id": 5, "sha": checkpoint["sha"]}])

    def test_unattributed_paths_hold_the_queue_named_until_a_human_names_them_as_the_task_s_work(self):
        """Task 104's own 104-w10 record: an uncommitted path no recorded phase changed and no reconciliation restores
        (work the branch inherited, or a human prepared) is never swept into the automatic checkpoint, however the
        passing review saw it: the review judged the candidate, not whose work each file is. It holds the queue,
        named with why, until a human names it as this task's work; the standing authorization then commits it where
        the review saw its content. A review recorded before what it saw was noted counts as having seen the checkout
        only while its attempt's content fingerprint is still the checkout's."""
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "branches": {"base": "main"}}})
        self.write(todo_ticket(5))
        self.assertEqual(self.start(5, "start-000000000005")[0], 202)
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                outcome = next(reviews)
                if outcome == "fail":  # other work appears in the tree while the first review runs; no phase touches it
                    (self.repo / "inherited.txt").write_text("prepared by hand\n")
                return codex_events(verdict(outcome)), 0
            (self.repo / "task-5.txt").write_text(spec["role"] + "\n")
            return claude_events(), 0
        invoke, _ = self.genuine(reply)
        lock = self.locks[-1]
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=lock)
        lock.close()
        self.assertEqual(state, "awaiting_gate")
        changes = self.rec()["changes"]
        self.assertEqual((sorted(changes["owned"]), changes["mixed"]), (["task-5.txt"], {}))
        self.assertEqual(sorted(changes["reviewed"]["seen"]), ["inherited.txt", "task-5.txt"])
        grant = {"id": "checkpoints-1", "by": "norman", "at": self.LATE}
        authority = lambda task_id, workflow_id: (grant, None)  # noqa: E731
        # As recorded now: the review saw the inherited path, but nothing attributes it to this task, so the plan
        # covers the owned path only and names the inherited one as left where it is.
        plan = task_branches._standing_plan(self.board_obj(), 5, self.rec(), task_branches.snapshot(self.repo), [],
                                            authority, probing=False)
        self.assertEqual((plan["paths"], {k: v for k, v in plan["covers"].items() if v}, plan["unattributed"]),
                         (["task-5.txt"], {}, ["inherited.txt"]))
        # As recorded before `seen` existed (Task 104's 104-w10 review): only the fingerprint its attempt judged. Its
        # owned path also went stale in the record when a direct repair changed it outside any phase (mixed).
        judged = task_evidence.FINGERPRINT(self.repo)
        outside = "it changed outside any recorded phase of this task"

        def legacy(ledger):
            changes = ledger["branch"]["changes"]
            reviewed = changes["reviewed"]
            reviewed.pop("seen")
            reviewed.pop("mixed", None)
            changes["owned"]["task-5.txt"] = reviewed["owned"]["task-5.txt"] = "file:False:" + sha(b"stale\n")
            changes["mixed"]["task-5.txt"] = outside
            attempt = next(a for a in ledger["active"]["attempts"]
                           if a["role"] == "reviewer" and a["node"] == reviewed["node"])
            attempt["fingerprint"] = judged
        self.amend(5, legacy)

        def settle():
            return task_branches.queue_gate(self.board_obj(), self.config(), [], settle=True, now=te._now(),
                                            authority=authority)
        # Edited since: the checkout is not the one the review judged, so nothing is known of what it saw.
        (self.repo / "inherited.txt").write_text("prepared by hand, then edited\n")
        gate = settle()
        self.assertIsNone(gate.get("checkpoint"))
        self.assertIn("No automatic checkpoint was made: ownership of task-5.txt is ambiguous", gate["problem"])
        self.assertEqual(self.rec()["checkpoints"], [])
        # Exactly the content the review judged again: the mixed path is registered by what the review saw (not its
        # stale owned entry). The inherited path stays where it is and holds the queue, named with why and the next
        # action; nothing establishes whose work it is.
        (self.repo / "inherited.txt").write_text("prepared by hand\n")
        gate = settle()
        checkpoint = gate["checkpoint"]
        self.assertEqual((checkpoint["paths"], checkpoint["covers"]), (["task-5.txt"], {"mixed": {"task-5.txt": outside}}))
        self.assertEqual(self.git("show", "--name-only", "--format=", checkpoint["sha"]).split(), ["task-5.txt"])
        self.assertEqual(self.git("status", "--porcelain"), "?? inherited.txt")
        self.assertIn("has uncommitted work outside any authorized checkpoint", gate["problem"])
        self.assertIn(f"inherited.txt: {task_branches.UNATTRIBUTED}; name it with `nlh task branch checkpoint "
                      "--task-id 5` if it is this task's work", gate["problem"])
        self.assertEqual(self.rec()["checkpoints"][0]["covers"], checkpoint["covers"])
        # A human names it as this task's work: the standing authorization commits it, as the review saw it, and
        # records who named it and why it counts.
        task_branches.request_checkpoint(self.board_obj(), self.config(), 5, paths=["inherited.txt"],
                                         message="Task 5: the prepared file", actor="norman", now=te._now())
        (self.repo / "inherited.txt").write_text("prepared by hand, then edited\n")
        gate = settle()  # edited after the review: the human's naming does not commit what the review did not see
        self.assertIn("names inherited.txt, outside the reviewed changes", gate["problem"])
        self.assertEqual(len(self.rec()["checkpoints"]), 1)
        (self.repo / "inherited.txt").write_text("prepared by hand\n")
        gate = settle()
        self.assertIsNone(gate["problem"])
        named = {"named": {"inherited.txt": f"named by norman; {task_branches.UNATTRIBUTED}"}}
        self.assertEqual((gate["checkpoint"]["paths"], gate["checkpoint"]["covers"]), (["inherited.txt"], named))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual([c["covers"] for c in self.rec()["checkpoints"]], [checkpoint["covers"], named])

    def test_a_retired_generation_s_checkpoint_is_still_the_task_s_accepted_work(self):
        accepted = self.work(109, {"budget.txt": "default off\n"})

        def retire(ledger):  # its work merged, the generation was retired; the next one holds no checkpoint yet
            rec = ledger["branch"]
            ledger["branch"] = {**rec, "name": "task/109-work-g2", "generation": 2, "checkpoints": [],
                                "previous": [{key: rec[key] for key in ("name", "base_sha", "workflows",
                                                                        "checkpoints")}]}
        self.amend(109, retire)
        self.assertEqual(task_branches.accepted_work(self.board_obj()), [{"task_id": 109, "sha": accepted}])

    def test_an_older_checkpoint_never_stands_for_a_later_completed_workflow_s_change(self):
        older = self.work(104, {"validation.txt": "104 first\n"})
        owned = {"later.txt": "file:False:" + sha(b"reopened\n")}

        def reopen(ledger):  # a reopened workflow completed with a reviewed change it never checkpointed
            ledger["history"].append({"workflow_id": "104-w2", "outcome": "completed", "claimed_at": self.LATE,
                                      "ended_at": "2026-11-04T01:00:00Z"})
            ledger["branch"]["changes"] = {"owned": owned, "mixed": {}, "open": None, "reviewed": {
                "node": "review-1", "workflow_id": "104-w2", "head_sha": older, "owned": owned}}
        self.amend(104, reopen)
        self.write(todo_ticket(5))
        self.assertIn("Task #104's workflow 104-w2 completed with a reviewed change no checkpoint or commit holds "
                      f"(later.txt); its earlier checkpoint {older[:12]} does not hold it",
                      task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        self.git("switch", "--quiet", "-c", "keep-104", older)
        (self.repo / "later.txt").write_text("reopened\n")
        self.git("add", "later.txt")
        self.git("commit", "--quiet", "-m", "Keep the reopened work")
        kept = self.sha()
        self.git("switch", "--quiet", "main")
        audit = {w["task_id"]: w for w in task_branches.completed_work(self.board_obj())}
        self.assertEqual((audit[104]["state"], audit[104]["sha"]), ("reviewed_commit", kept))

    def test_a_checkpoint_of_part_of_its_own_workflow_s_reviewed_change_never_stands_for_the_rest(self):
        # The workflow's review saw validation.txt and later.txt; a checkpoint committed validation.txt only, so the
        # record keeps later.txt as reviewed but uncommitted (_without). That checkpoint is not the full result.
        older = self.work(104, {"validation.txt": "104 first\n"})
        owned = {"later.txt": "file:False:" + sha(b"left out\n")}

        def partial(ledger):
            ledger["branch"]["checkpoints"][0].update(workflow_id="104-w1", paths=["validation.txt"])
            ledger["branch"]["changes"] = {"owned": owned, "mixed": {}, "open": None, "reviewed": {
                "node": "review-1", "workflow_id": "104-w1", "head_sha": older, "owned": owned}}
        self.amend(104, partial)
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"], work["paths"]), ("missing", "104-w1", ["later.txt"]))
        self.assertIn(f"its checkpoint {older[:12]} holds only part of", work["why"])
        self.write(todo_ticket(5))
        self.assertIn("holds only part of; no checkpoint or commit holds the rest (later.txt)",
                      task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        # The rest committed on the checkpoint, exactly as reviewed, is the work: carrying it carries both.
        self.git("switch", "--quiet", "-c", "keep-104", older)
        (self.repo / "later.txt").write_text("left out\n")
        self.git("add", "later.txt")
        self.git("commit", "--quiet", "-m", "Commit the rest of the reviewed change")
        kept = self.sha()
        self.git("switch", "--quiet", "main")
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["sha"]), ("reviewed_commit", kept))
        self.assertTrue(self.contains(older, kept))
        self.assertEqual(self.run_task()[0], "awaiting_gate")
        self.assertEqual([(c["task_id"], c["sha"]) for c in self.rec()["carried"]], [(104, kept)])

    def test_a_later_completed_workflow_with_clean_but_unrecorded_commits_holds_the_handoff(self):
        older = self.work(104, {"validation.txt": "first change\n"})
        self.git("switch", "--quiet", "task/104-work")
        (self.repo / "validation.txt").write_text("later committed change\n")
        self.git("commit", "--quiet", "-am", "Later change")
        tip = self.sha()
        self.git("switch", "--quiet", "main")

        def complete_later(ledger):
            ledger["history"].append({"workflow_id": "104-w2", "outcome": "completed", "claimed_at": self.LATE,
                                      "ended_at": "2026-11-04T01:00:00Z"})
            ledger["branch"]["changes"] = {"reviewed": {"workflow_id": "104-w2", "head_sha": tip, "owned": {}}}

        self.amend(104, complete_later)
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "104-w2"))
        self.assertIn(f"earlier checkpoint {older[:12]}", work["why"])
        with self.assertRaisesRegex(task_branches.BranchError, "unrecorded commits"):
            task_branches.accepted_work(self.board_obj())
        # Committed after the review instead (the review saw the checkpoint head): the branch tip itself says so.
        self.amend(104, lambda ledger: ledger["branch"]["changes"]["reviewed"].update(head_sha=older))
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "104-w2"))
        self.assertIn(f"unrecorded commits at {tip[:12]}", work["why"])

    def test_a_completed_workflow_s_reviewed_change_survives_a_later_review_in_the_same_generation(self):
        files = {"badge.js": "phase badge\n"}
        self.reviewed_only(106, files)
        self.write(todo_ticket(106))

        def reopen(ledger):  # a reopened workflow of the same branch generation starts and reaches its review
            ledger["history"].append({"workflow_id": "106-w3", "outcome": None, "claimed_at": self.LATE})
        self.amend(106, reopen)
        task_branches.begin_phase(self.board_obj(), 106, role="reviewer", node="review-1", workflow_id="106-w3")
        changes = self.rec(106)["changes"]
        self.assertEqual(changes["reviewed"]["workflow_id"], "106-w3")
        self.assertEqual([c["workflow_id"] for c in changes["reviewed_earlier"]], ["106-w2"])
        # 106-w2 completed with that reviewed change: it is still named, never silently dropped.
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "106-w2"))
        commit = self.human_commit("codex/preserve-106", files)
        self.assertEqual(task_branches.completed_work(self.board_obj())[0]["sha"], commit)

    def test_a_completed_mixed_only_reviewed_change_survives_a_later_review_and_is_never_no_code(self):
        # The writer changed only a path that already held other work: its reviewed change is mixed, with no owned path.
        why = "it held other uncommitted work before this task's writer changed it"
        mixed = {"badge.js": "file:False:" + sha(b"phase badge\n")}
        self.amend(106, lambda ledger: ledger.update(
            branch={"kind": task_branches.KIND, "task_id": 106, "name": "task/106-work", "base_ref": "main",
                    "base_sha": self.base, "state": "ready", "generation": 1, "workflows": ["106-w2"],
                    "previous": [], "checkpoints": [],
                    "changes": {"owned": {}, "mixed": {"badge.js": why}, "open": None,
                                "reviewed": {"node": "review-3", "workflow_id": "106-w2", "head_sha": self.base,
                                             "owned": {}, "mixed": mixed, "seen": mixed}}},
            history=[{"workflow_id": "106-w2", "outcome": "completed", "claimed_at": self.CLAIMED,
                      "ended_at": self.ENDED}]))
        self.git("branch", "task/106-work", self.base)
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "106-w2"))
        self.assertIn("badge.js", work["why"])
        self.write(todo_ticket(106))
        self.amend(106, lambda ledger: ledger["history"].append(
            {"workflow_id": "106-w3", "outcome": None, "claimed_at": self.LATE}))
        task_branches.begin_phase(self.board_obj(), 106, role="reviewer", node="review-1", workflow_id="106-w3")
        changes = self.rec(106)["changes"]
        self.assertEqual(changes["reviewed"]["workflow_id"], "106-w3")
        # The completed workflow's mixed-only review record is kept, with the content it saw, not overwritten.
        self.assertEqual([(c["workflow_id"], c["mixed"]) for c in changes["reviewed_earlier"]], [("106-w2", mixed)])
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "106-w2"))
        # A human's commit of exactly the mixed content the review saw, on its reviewed head, is that work.
        commit = self.human_commit("codex/preserve-106", {"badge.js": "phase badge\n"})
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["sha"]), ("reviewed_commit", commit))

        def only_mixed(ledger):  # a ledger whose sole recorded change is mixed, with no review record of it
            ledger["branch"]["changes"].update(mixed={"badge.js": why}, reviewed=None, reviewed_earlier=[])
        self.amend(106, only_mixed)
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual(work["state"], "unplaced")  # never "no_code": the ledger records a change
        self.assertIn("badge.js", work["why"])

    def test_a_commit_of_only_the_owned_part_of_a_mixed_reviewed_change_is_not_that_work(self):
        # The review saw an owned path and a mixed one: a commit holding the owned path alone is partial, and taking
        # it as the accepted result would let the mixed work disappear from successor branches and the runtime.
        self.reviewed_only(106, {"badge.js": "phase badge\n"})
        mixed = {"shared.css": "file:False:" + sha(b".badge{}\n")}
        self.amend(106, lambda ledger: ledger["branch"]["changes"]["reviewed"].update(mixed=mixed))
        self.human_commit("codex/partial-106", {"badge.js": "phase badge\n"})
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "106-w2"))
        self.assertIn("(badge.js, shared.css)", work["why"])
        commit = self.human_commit("codex/preserve-106", {"badge.js": "phase badge\n", "shared.css": ".badge{}\n"})
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["sha"]), ("reviewed_commit", commit))

    def test_a_reviewed_path_both_owned_and_mixed_holds_the_content_the_review_saw(self):
        # The writer's path was edited outside any recorded phase before the review: begin_phase keeps the stale owned
        # bytes and records the current ones under mixed. The review saw the current ones, so those are the work.
        self.reviewed_only(106, {"badge.js": "phase badge\n"})
        current = {"badge.js": "file:False:" + sha(b"phase badge, edited\n")}
        self.amend(106, lambda ledger: ledger["branch"]["changes"]["reviewed"].update(mixed=current))
        self.assertEqual(task_branches._reviewed_paths(self.rec(106)["changes"]["reviewed"]), current)
        self.human_commit("codex/stale-106", {"badge.js": "phase badge\n"})
        self.assertEqual(task_branches.completed_work(self.board_obj())[0]["state"], "missing")
        commit = self.human_commit("codex/preserve-106", {"badge.js": "phase badge, edited\n"})
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["sha"]), ("reviewed_commit", commit))

    def test_an_older_recovered_reviewed_commit_never_stands_for_a_later_completed_workflow_s_commits(self):
        files = {"badge.js": "phase badge\n"}
        self.reviewed_only(106, files)
        kept = self.human_commit("codex/preserve-106", files)
        self.assertEqual(task_branches.completed_work(self.board_obj())[0]["sha"], kept)
        self.git("switch", "--quiet", "task/106-work")
        (self.repo / "later.txt").write_text("committed before its review\n")
        self.git("add", "later.txt")
        self.git("commit", "--quiet", "-m", "Later change")
        tip = self.sha()
        self.git("switch", "--quiet", "main")

        def complete_later(ledger):  # a reopened workflow committed its change before its review, which saw nothing
            ledger["history"].append({"workflow_id": "106-w3", "outcome": "completed", "claimed_at": self.LATE,
                                      "ended_at": "2026-11-04T01:00:00Z"})
            changes = ledger["branch"]["changes"]
            changes["reviewed_earlier"] = [changes["reviewed"]]
            changes["reviewed"] = {"node": "review-1", "workflow_id": "106-w3", "head_sha": tip, "owned": {},
                                   "mixed": {}, "seen": {}}
        self.amend(106, complete_later)
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "106-w3"))
        self.assertIn(f"unrecorded commits at {tip[:12]}; its earlier reviewed commit {kept[:12]}", work["why"])
        with self.assertRaisesRegex(task_branches.BranchError, "unrecorded commits"):
            task_branches.accepted_work(self.board_obj())
        # Committed after the review instead (the review saw the reviewed head): the branch tip itself says so.
        self.amend(106, lambda ledger: ledger["branch"]["changes"]["reviewed"].update(head_sha=self.base))
        work = task_branches.completed_work(self.board_obj())[0]
        self.assertEqual((work["state"], work["workflow_id"]), ("missing", "106-w3"))
        self.assertIn(f"unrecorded commits at {tip[:12]}", work["why"])

    def reconcile(self, task_id: int, state: str, **kwargs) -> dict:
        return task_branches.reconcile(self.board_obj(), self.config(), task_id, state=state, actor="Norman",
                                       now=te._now(), **{"why": "audited", **kwargs})

    def test_completed_work_the_ledger_cannot_place_is_reconciled_with_its_provenance(self):
        # Task 76 completed before branches were recorded; its work was committed into the base by hand.
        self.amend(76, lambda ledger: ledger.update(history=[{
            "workflow_id": "76-w3", "outcome": "completed", "claimed_at": self.CLAIMED, "ended_at": self.ENDED}]))
        audit = {w["task_id"]: w for w in task_branches.completed_work(self.board_obj())}
        self.assertEqual(audit[76]["state"], "unbranched")  # never "no_code": nothing says it changed nothing
        self.assertIn("record where it is (`nlh task branch reconcile`)", audit[76]["why"])
        (self.repo / "quota.txt").write_text("quota\n")
        self.git("add", "quota.txt")
        self.git("commit", "--quiet", "-m", "Checkpoint reviewed Companion workflows")
        integrated = self.sha("main")
        elsewhere = self.work(77, {"other.txt": "x\n"}, outcome=None)
        with self.assertRaises(task_branches.BranchError) as refused:
            self.reconcile(76, "integrated", commit=elsewhere)
        self.assertIn("is not in the approved base main", refused.exception.message)
        with self.assertRaises(task_branches.BranchError):
            self.reconcile(76, "integrated", commit=integrated, why=" ")
        entry = self.reconcile(76, "integrated", commit=integrated, why="checkpointed in 283f5ae")["reconciliation"]
        self.assertEqual((entry["found"]["state"], entry["by"], entry["provenance"]["paths"]["quota.txt"]["committed"]),
                         ("unbranched", "Norman", "file:False:" + sha(b"quota\n")))
        audit = {w["task_id"]: w for w in task_branches.completed_work(self.board_obj())}
        self.assertEqual((audit[76]["state"], audit[76]["sha"], audit[76]["found"]), ("integrated", integrated,
                                                                                       "unbranched"))
        self.assertEqual(task_branches.accepted_work(self.board_obj()), [{"task_id": 76, "sha": integrated}])
        self.assertEqual(task_branches.carry_base(self.board_obj(), self.policy())["carried"], [])  # already there
        # Task 85's reviewed checkpoint, rediscovered, conflicts with the base: new work holds until a human says how.
        rediscovered = self.work(85, {"README.md": "concise\n"})
        (self.repo / "README.md").write_text("base moved on\n")
        self.git("commit", "--quiet", "-am", "Later base work")
        self.write(todo_ticket(5))
        self.assertIn("Task #85's accepted work conflicts with main",
                      task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        self.reconcile(85, "deferred", commit=rediscovered, why="conflicts with the current base; recovered separately")
        self.assertIsNone(task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        audit = {w["task_id"]: w for w in task_branches.completed_work(self.board_obj(), exclude=5)}
        self.assertEqual((audit[85]["state"], audit[85]["source"], audit[85]["found"]),
                         ("deferred", rediscovered, "checkpoint"))
        # A later completed workflow is new work: the earlier record does not cover it.
        self.amend(85, lambda ledger: ledger["history"].append({
            "workflow_id": "85-w2", "outcome": "completed", "claimed_at": self.LATE, "ended_at": self.LATE}))
        self.assertEqual(task_branches.completed_work(self.board_obj())[1]["state"], "checkpoint")
        self.assertEqual(len(self.ledger(85).get("reconciliations") or []), 0)

    def test_work_restored_by_another_task_is_carried_by_it_and_holds_other_work_until_then(self):
        self.reviewed_only(106, {"badge.js": "phase badge\n", "badge.css": ".badge{}\n"})
        # Preserved by hand with one file changed after its review (Task 106's 475fec2): not the reviewed change.
        preserved = self.human_commit("codex/preserve-106", {"badge.js": "phase badge\n", "badge.css": ".badge{ }\n"})
        self.assertEqual(task_branches.completed_work(self.board_obj())[0]["state"], "missing")
        self.work(104, {"validation.txt": "104\n", "badge.js": "phase badge\n", "badge.css": ".badge{ }\n"},
                  outcome=None)
        with self.assertRaises(task_branches.BranchError):
            self.reconcile(106, "restored", commit=preserved, into_task=106)
        self.git("switch", "--quiet", "task/104-work")
        entry = self.reconcile(106, "restored", commit=preserved, into_task=104,
                               why="reconciled with the current base in Task 104")["reconciliation"]
        self.git("switch", "--quiet", "main")
        self.assertEqual({p: e["as_reviewed"] for p, e in entry["provenance"]["paths"].items()},
                         {"badge.css": False, "badge.js": True})
        self.assertEqual((entry["source"], entry["into_task"], entry["found"]["state"]), (preserved, 104, "missing"))
        # Task 104 itself is restoring it, so its own work goes on; nothing else starts without it.
        self.assertEqual(task_branches.accepted_work(self.board_obj(), exclude=104), [])
        self.write(todo_ticket(5))
        self.assertIn(f"Task #106's completed work is being restored by Task #104 from {preserved[:12]}, whose "
                      "accepted commit does not establish the recorded restoration",
                      task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        # Once Task 104 is accepted after that record, its work carries Task 106's.
        self.amend(104, lambda ledger: ledger.update(history=[{
            "workflow_id": "104-w1", "outcome": "completed", "claimed_at": self.CLAIMED,
            "ended_at": "2099-01-01T00:00:00Z"}]))
        with mock.patch.object(task_branches, "_tree_entries", return_value={"badge.js": "wrong bytes"}):
            with self.assertRaises(task_branches.BranchError):
                task_branches.accepted_work(self.board_obj())
        self.assertEqual([w["task_id"] for w in task_branches.accepted_work(self.board_obj())], [104])
        self.assertIsNone(task_branches.start_problem(self.board_obj(), self.config(), 5, []))
        # A later accepted result of Task 104 that no longer holds the restored bytes does not carry Task 106's work,
        # wherever in its history the restoration was committed.
        self.git("switch", "--quiet", "task/104-work")
        (self.repo / "badge.js").write_text("reverted\n")
        self.git("commit", "--quiet", "-am", "Later Task 104 work")
        later = self.sha()
        self.git("switch", "--quiet", "main")
        self.amend(104, lambda ledger: ledger["branch"]["checkpoints"].append(
            {"sha": later, "label": "reviewed", "review": "passed", "at": self.AT, "workflow_id": "104-w1"}))
        with self.assertRaises(task_branches.BranchError):
            task_branches.accepted_work(self.board_obj())


# The provider CLI stand-in for WorkflowScenario: the one piece of that workflow that is not the runtime's
# own code. As the writer it changes two independently tested modules (one of them wrongly); as the correction it
# fixes the one module and runs that module's check through Harmony's command tee twice; as the reviewer it passes.
PROVIDER_STAND_IN = r'''
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

provider = sys.argv[1]
if len(sys.argv) > 2 and sys.argv[2] == "sandbox":
    raise SystemExit(subprocess.call(sys.argv[sys.argv.index("--") + 1:]))
state = Path(os.environ["HARMONY_PROVIDER_STAND_IN"])
prompt = sys.stdin.read()  # the phase prompt
counter = state / (provider + ".count")
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))
project = Path.cwd()


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


if os.environ.get("HARMONY_WORKER_READINESS"):
    mark = "HARMONY_READINESS_RESULT "
    command = next(line for line in prompt.splitlines() if line.startswith('python3 -B ') and line.endswith('worker_readiness.py'))
    checked = subprocess.run(shlex.split(command), capture_output=True, text=True)
    output = checked.stdout.strip()
    result = json.loads(next(line[len(mark):] for line in output.splitlines() if line.startswith(mark)))
    if provider == "codex":
        emit({"type":"item.completed","item":{"type":"command_execution","command":command,
              "status":"completed","exit_code":0,"aggregated_output":output}})
    else:
        emit({"type":"assistant","message":{"content":[{"type":"tool_use","id":"probe","name":"Bash","input":{"command":command}}]}})
        emit({"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"probe","content":output}]}})
    if not result["ok"]: raise SystemExit(1)

if provider == "codex":
    verdict = {"verdict": "pass", "summary": "Both modules keep their expected value."}
    emit({"type": "thread.started", "thread_id": "stand-in-%d" % n})
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message",
                                             "text": "Reviewed.\nHARMONY_REVIEW_VERDICT: " + json.dumps(verdict)}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 3, "cached_input_tokens": 0, "output_tokens": 2}})
    sys.exit(0)
emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "stand-in-%d" % n})
if n == 1:  # the writer: a small change to two independently tested modules, one of them wrong, and one definition
    # of the module all three load, which only the view suite's tests name
    (project / "logic.py").write_text("import common\n\nVALUE = 2\n")
    (project / "view.py").write_text("import common\n\nVALUE = 1  # adjusted\n")
    (project / "common.py").write_text((project / "common.py").read_text().replace(
        "def view_scale():\n    return 1", "def view_scale():\n    return int('1')"))
    text = "Implemented."
else:  # the correction: fix the one module, then run its own check through the tee, twice
    (project / "logic.py").write_text("import common\n\nVALUE = 1  # corrected\n")
    text = "Corrected."
    prefix = os.environ.get("CLAUDE_CODE_SHELL_PREFIX")
    command = "python3 -B -m unittest discover -s tests -p test_logic.py"
    for i in ((1, 2) if prefix else ()):
        done = subprocess.run(["/bin/sh", "-c", shlex.quote(prefix) + " " + shlex.quote(command)],
                              capture_output=True, text=True)
        output = done.stdout + done.stderr
        (state / ("tee-%d.log" % i)).write_text(output)
        emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tee-%d" % i, "name": "Bash",
                                                            "input": {"command": command}}]}})
        emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tee-%d" % i,
                                                       "content": output, "is_error": done.returncode != 0}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": "stand-in-%d" % n,
      "num_turns": 1, "duration_ms": 5, "duration_api_ms": 4, "usage": {"input_tokens": 3, "output_tokens": 2}})
'''


class WorkflowScenario:
    """The selected-task workflow run end to end by a frozen runtime package on a small task with a corrective pass.

    Not a simulation of the coordinator: the product dispatch (task_execution.spawn_worker) starts the package's
    own task_execution_runner.py as a detached process on a scratch project, and that worker runs its recorder, its
    validation collection (real unittest subprocesses), its phase-validation socket for the command tee, its graph
    and its ledger exactly as it does for any task. The only stand-in is the provider CLI (PROVIDER_STAND_IN): a
    scripted `claude` and `codex` on PATH, so no model is called.

    What the scratch ledger's validation_runs then show, and run_scenario asserts, is the accounting the task
    requires: the first collection selects only the suites the writer's change concretely reaches (all three load the
    shared module it changes, but only one suite's tests name the definition changed there), with why each ran or was
    not selected; the corrective pass runs nothing itself, reusing the suite the correction already ran through the
    tee (collected by the coordinator during the phase) and the suite the correction's change cannot affect, with the
    invocation counts (planned, selected, executed, reused, phase_reused, not_selected, phase, repeated).

    Which package runs it decides what it proves: LiveActivatedAccounting, against the activated runtime, is the live
    proof; SourceWorkflowValidation, the package frozen from this checkout, is a source fixture only.
    """

    WAIT_S = 300
    SUITES = ("logic", "view", "other")

    def setUp(self) -> None:
        self.scratch = Path(tempfile.mkdtemp(prefix="harmony-activated-")).resolve()
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.project, self.workflow, self.runs = self.scratch / "project", self.scratch / "workflow", self.scratch / "runs"
        self.state, self.bin = self.scratch / "provider", self.scratch / "bin"
        for directory in (self.project / "tests", self.workflow / "tickets", self.runs, self.state, self.bin):
            directory.mkdir(parents=True)

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(self.project), "-c", "user.email=fixture@localhost",
                                        "-c", "user.name=Fixture", *args], text=True).strip()

    def scratch_project(self) -> tuple[str, str]:
        """Three modules, each with its own suite, all loading one shared module whose definitions each suite names
        its own of, committed as the branch base: (base sha, branch)."""
        (self.project / "common.py").write_text("".join(f"def {name}_scale():\n    return 1\n\n\n"
                                                        for name in self.SUITES))
        for name in self.SUITES:
            (self.project / f"{name}.py").write_text("import common\n\nVALUE = 1\n")
            (self.project / "tests" / f"test_{name}.py").write_text(
                f"import unittest\nimport common\nimport {name}\n\n\nclass {name.title()}Check(unittest.TestCase):\n"
                f"    def test_value(self):\n        self.assertEqual({name}.VALUE * common.{name}_scale(), 1)\n")
        (self.project / ".gitignore").write_text("__pycache__/\n")
        config = {"execution": {"version": 1, "correction_ceiling": 1,
                                "unattended": {"validation_retries": 0, "recovery_retries": 0},
                                "validation": {"test_suites": [{"directory": "tests", "pattern": f"test_{name}.py"}
                                                               for name in self.SUITES]}}}
        (self.project / "harmony.json").write_text(json.dumps(config, indent=1))
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "Base")
        return self.git("rev-parse", "HEAD"), self.git("branch", "--show-current")

    def stand_in(self) -> dict:
        """The scripted provider CLIs on PATH, and the environment the worker inherits."""
        script = self.bin / "provider.py"
        script.write_text(PROVIDER_STAND_IN)
        for provider in ("claude", "codex"):
            launcher = self.bin / provider
            launcher.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{script}' {provider} \"$@\"\n")
            launcher.chmod(0o755)
        # No user shell prefix (the tee is the phase's own), and no API key: the recorder refuses either.
        env = {k: v for k, v in os.environ.items()
               if k not in (command_tee.PREFIX_ENV, command_tee.LOG_ENV, *te.recorder.API_KEY_ENV,
                            *te.recorder.CODEX_API_KEY_ENV)}
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["HARMONY_PROVIDER_STAND_IN"] = str(self.state)
        return env

    def worker_log(self, workflow_id: str) -> str:
        with contextlib.suppress(OSError):
            return (self.workflow / "executions" / f"5.{workflow_id}.log").read_text(encoding="utf-8")[-4000:]
        return ""

    def dispatch(self, board, workflow_id: str, package: Path) -> subprocess.Popen:
        """The product dispatch (spawn_worker) from `package`, keeping the handle of the detached supervisor it
        starts so the test can wait for it and stop it (with its whole session) if the wait fails."""
        started, popen = [], subprocess.Popen

        def capture(*args, **kwargs):
            process = popen(*args, **kwargs)
            started.append(process)
            return process

        with mock.patch.object(te, "PACKAGE", package), mock.patch.object(te.subprocess, "Popen", capture):
            te.spawn_worker(board, 5, workflow_id, runs_dir=self.runs)
        self.assertEqual(len(started), 1, f"the worker was not started:\n{self.worker_log(workflow_id)}")

        def stop() -> None:
            import signal  # noqa: PLC0415
            if started[0].poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(started[0].pid, signal.SIGTERM)  # its own session: the worker and recorder with it
        self.addCleanup(stop)
        return started[0]

    def wait_for_the_worker(self, supervisor: subprocess.Popen, workflow_id: str) -> str:
        """The workflow's resting state once its worker has ended and its supervisor has advanced and exited."""
        try:
            supervisor.wait(timeout=self.WAIT_S)
        except subprocess.TimeoutExpired:
            self.fail(f"the worker did not finish within {self.WAIT_S} s:\n{self.worker_log(workflow_id)}")
        ledger = te.Ledger(self.workflow, 5).load()
        active = ledger.get("active")
        return active["state"] if active else (ledger.get("history") or [{}])[-1].get("outcome")

    def runs_this_checkout(self, package: Path) -> bool:
        """Whether a frozen package carries exactly this checkout's harmony code: every module of the checkout's
        package is there, and every module there is the checkout's, byte for byte."""
        source = REPO_ROOT / "harmony"
        frozen = {p.relative_to(package).as_posix() for p in package.rglob("*.py") if "__pycache__" not in p.parts}
        mine = {p.relative_to(source).as_posix() for p in source.glob("*.py")}
        return mine <= frozen and all((source / rel).is_file() and (source / rel).read_bytes()
                                      == (package / rel).read_bytes() for rel in frozen)

    def run_scenario(self, package: Path) -> dict:
        """The small task and its correction run by `package`'s worker, its accounting asserted: the record of it."""
        base, branch = self.scratch_project()
        board = store.Board(self.workflow, self.project)
        task_branches._store_record(board, 5, {"kind": task_branches.KIND, "name": branch, "state": "ready",
                                               "base_sha": base})
        (self.workflow / "tickets" / "5.json").write_text(json.dumps(todo_ticket(
            5, title="Update two independent behaviours",
            scope={"summary": "Update two independently tested modules; the third stays as it is."},
            acceptance_criteria=["Both modules preserve their expected value."])))
        config = te.parse_config(json.loads((self.project / "harmony.json").read_text()))
        self.assertTrue(config["enabled"], config.get("problem"))
        with mock.patch.dict(os.environ, self.stand_in(), clear=True):
            started = te.kickoff(board, config, 5, request_id="activated-validation-0001", expected_revision=1,
                                 actor="test", now=store.utc_now())
            self.assertEqual((started.get("outcome"), started.get("dispatch")), ("dispatched", True), started)
            workflow_id = started["workflow_id"]
            supervisor = self.dispatch(board, workflow_id, package)  # the product dispatch, from that package
        recorded = te.worker_runtime_path(self.workflow, 5, workflow_id).read_text(encoding="utf-8").strip()
        self.assertEqual(Path(recorded), package)
        state = self.wait_for_the_worker(supervisor, workflow_id)
        ledger = te.Ledger(self.workflow, 5).load()
        log = self.worker_log(workflow_id)
        self.assertEqual(state, "awaiting_gate", log)
        attempts = [(a["node"], a["role"], a["state"]) for a in ledger["active"]["attempts"]]
        self.assertEqual([a[1] for a in attempts if a[1] != "validator"], ["writer", "correction", "reviewer"], attempts)
        self.assertEqual([a[2] for a in attempts], ["recorded"] * len(attempts), attempts)
        runs = ledger.get("validation_runs") or []
        self.assertEqual([(r["node"], r["outcome"]) for r in runs], [("review-1", "failed"), ("review-2", "passed")],
                         log)
        logic, view, other = (f"tests/test_{name}.py" for name in self.SUITES)
        first, second = runs
        # The small task: only the two suites the writer's change can affect are selected, with why.
        self.assertEqual((sorted(first["executed"]), first["reused"], first["unselected"]), ([logic, view], [], [other]))
        self.assertEqual({k: first["invocations"][k] for k in ("planned", "selected", "executed", "reused",
                                                                 "phase_reused", "not_selected", "phase", "repeated")},
                         {"planned": 3, "selected": 2, "executed": 2, "reused": 0, "phase_reused": 0,
                          "not_selected": 1, "phase": 0, "repeated": 0})
        self.assertIn("ran: ", first["reasons"][logic])
        self.assertIn("this task's change touches what it imports, names or tests (logic.py); logic.py: its tests "
                      "name VALUE", first["reasons"][logic])
        # Every suite loads common.py, but only the view suite's tests name the definition the writer changed there;
        # view.py's own change is a comment, which changes no definition.
        self.assertIn("this task's change touches what it imports, names or tests (common.py); common.py: its tests "
                      "name view_scale", first["reasons"][view])
        self.assertEqual(first["reasons"][other],
                         "not selected: the 3 files this task changes since its branch base (common.py, logic.py, "
                         "view.py) reach this suite only broadly, not through anything its tests name: common.py "
                         "only through shared code; its tests name none of the definitions changed there "
                         "(view_scale) or anything using them")
        self.assertGreater(first["tests_executed"], 0)
        # The corrective pass: the correction ran the failed suite through the tee (collected once by the
        # coordinator, then reused by the tee's second run), the unaffected suite's pass stands, nothing is run again.
        self.assertEqual((second["executed"], sorted(second["reused"]), second["phase_reused"], second["unselected"]),
                         ([], [logic, view], [logic], [other]))
        self.assertEqual({k: second["invocations"][k] for k in ("planned", "selected", "executed", "reused",
                                                                  "phase_reused", "not_selected", "phase", "repeated")},
                         {"planned": 3, "selected": 2, "executed": 0, "reused": 2, "phase_reused": 1,
                          "not_selected": 1, "phase": 1, "repeated": 0})
        self.assertIn("reused: unchanged checkout, check and runtime (passed ", second["reasons"][logic])
        self.assertRegex(second["reasons"][view], r"^reused: passed .*; none of the 1 files changed since \(logic\.py\)"
                                                   r" is imported, named or tested by this suite$")
        self.assertEqual(second["tests_executed"], 0)
        tee = {f"tee-{i}": (self.state / f"tee-{i}.log").read_text(encoding="utf-8") for i in (1, 2)}
        self.assertIn("Ran 1 test", tee["tee-1"])
        self.assertIn("Harmony reused", tee["tee-2"])
        evidence = {name: {k: record.get(k) for k in ("state", "why", "at", "workflow_id", "coordinator_phase",
                                                       "reused", "elapsed_s", "tests")}
                    for name, record in (ledger.get("validation_evidence") or {}).items()}
        return {"at": store.utc_now(), "runtime": {"package": str(package), "runtime_id": package.parent.name,
                                                   "worker_runtime_record": recorded},
                "workflow": {"id": workflow_id, "state": state, "attempts": attempts,
                             "correction_ceiling": config["correction_ceiling"]},
                "validation_runs": runs, "validation_evidence": evidence, "tee": tee,
                "worker_log": log, "ledger": ledger}

    def record(self, report: dict, package: Path, activated: bool) -> None:
        """Keep the records for review (the checkout's ignored .workflow/evidence, else a temporary directory): a live
        record of the activated runtime in activated-validation/, a source fixture's only in its source-fixture/."""
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        report["runtime"]["activated"] = activated
        report["proof"] = ("live: the activated runtime serving this project ran this checkout's code" if activated
                           else "source fixture: the package frozen from this checkout, not the activated runtime; "
                                "not live acceptance")
        try:
            directory = REPO_ROOT / ".workflow" / "evidence" / "activated-validation"
            directory = directory if activated else directory / "source-fixture"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{stamp}-{package.parent.name}.json"
            path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            (directory / "latest.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        except OSError:  # a read-only checkout (a reviewer's sandbox): the record still exists somewhere readable
            path = Path(tempfile.mkdtemp(prefix="activated-validation-")) / f"{stamp}-{package.parent.name}.json"
            path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        counts = [{k: r["invocations"][k] for k in ("planned", "selected", "executed", "reused", "phase_reused",
                                                    "not_selected", "phase", "repeated")} for r in report["validation_runs"]]
        print(f"\nactivated-validation: runtime {package.parent.name} "
              f"({'served by the activated Companion' if activated else 'frozen from this checkout: source fixture'}"
              f"); review-1 {counts[0]}; review-2 {counts[1]}; record {path}")


class SourceWorkflowValidation(WorkflowScenario, unittest.TestCase):
    """A source fixture, not live acceptance: the scenario run by the package frozen from this checkout, as the
    activation command freezes it, whatever a local Companion runs. It shows this checkout's code accounts so; only
    LiveActivatedAccounting shows the activated runtime does, and its record (activated=false, in source-fixture/)
    never stands in for that."""

    def test_the_checkout_s_frozen_package_selects_reuses_and_accounts_for_checks_on_a_small_task_and_its_correction(
            self):
        package = te._freeze_package(self.scratch / "runtime")
        report = self.run_scenario(package)
        self.record(report, package, activated=False)
        self.assertEqual((report["runtime"]["activated"], report["proof"].split(":")[0]), (False, "source fixture"))


@unittest.skipUnless(os.environ.get("HARMONY_LIVE_COMPANION"), "set HARMONY_LIVE_COMPANION to a running Companion")
class LiveActivatedAccounting(WorkflowScenario, unittest.TestCase):
    """The live proof: the scenario run by the exact runtime the activated Companion at HARMONY_LIVE_COMPANION runs,
    read only. That runtime must serve this project and be a frozen activated package whose code is this checkout's,
    byte for byte, as both its own report (/api/runtime: what it loaded, or would load) and its files on disk say;
    anything else fails, never falls back to a frozen copy of the checkout. Its record (activated=true, the runtime's
    identity: package, report version as collect_live names it, checkout fingerprint) is kept in
    .workflow/evidence/activated-validation/."""

    def activated_identity(self, url: str) -> dict:
        self.assertTrue(task_evidence.loopback(url), f"{url} is not a loopback address")
        report, why = task_evidence._runtime(url)
        self.assertIsNone(why, why)
        self.assertEqual(task_evidence._project(report["project"]), task_evidence._project(REPO_ROOT),
                         "the activated runtime serves another project")
        package = Path(str(report.get("root"))) / "harmony"
        self.assertTrue((package / "task_execution_runner.py").is_file() and (package.parent / te.RUNTIME_MARK).is_file(),
                        f"the runtime at {url} reports no frozen activated package ({report.get('root')})")
        checkout = {f"harmony/{p.name}": sha(p.read_bytes()) for p in (REPO_ROOT / "harmony").glob("*.py")}
        running = {rel: digest for rel, digest in report["files"].items() if rel in checkout}
        self.assertEqual(running, checkout, "the activated runtime does not run this checkout's harmony code")
        self.assertTrue(self.runs_this_checkout(package), f"{package} does not hold this checkout's harmony code")
        return {"url": url, "package": str(package), "runtime_id": package.parent.name, "project": report["project"],
                "runtime_version": hashlib.sha256(json.dumps(report["files"], sort_keys=True).encode()).hexdigest()[:16],
                "checkout_fingerprint": task_evidence.checkout_fingerprint(REPO_ROOT)}

    def test_the_activated_runtime_selects_reuses_and_accounts_for_checks_on_a_small_task_and_its_correction(self):
        identity = self.activated_identity(os.environ[task_evidence.LIVE_ENV].rstrip("/"))
        package = Path(identity["package"])
        report = self.run_scenario(package)
        # The worker the product dispatch started ran that package, and nothing changed it meanwhile.
        self.assertEqual(Path(report["runtime"]["worker_runtime_record"]), package)
        self.assertEqual(self.activated_identity(identity["url"]), identity)
        report["runtime"]["identity"] = identity
        self.record(report, package, activated=True)
        self.assertIs(report["runtime"]["activated"], True)


if __name__ == "__main__":
    unittest.main()

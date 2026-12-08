#!/usr/bin/env python3
"""The Kanban preparation journey: Start on a task without a reviewed definition opens Prepare with a proposal
(copied only from the brief's labelled Acceptance criteria list), a human saves it, and the execution approval is
then requested as a separate, request-only step. Saving, preparing and requesting never dispatch or record a
launch intent, whatever grant or earlier Start intent exists; only a later explicit Start runs the task.

Temporary tickets, workflow and run directories and an ephemeral loopback server with the production routes (the
kickoff fixture). Dispatch is the fixture's fake dispatcher, the environment probe is simulated and a tripwire
fails any test that would start a process. The page tests run the served app.js in jsdom against responses the
real server returned for the same steps. No model is called and no real ticket is touched.

    PYTHONPATH=. HARMONY_JSDOM_PATH=/path/to/node_modules \
        python3 -B -m unittest discover -s harmony/task-board/tests -p test_preparation_journey.py
"""

from __future__ import annotations

import json
import os
import unittest
import urllib.request
from pathlib import Path

from test_task_kickoff import KickoffFixture, te, todo_ticket
import test_companion_ui as ui

import store  # noqa: E402
from harmony import local_mcp, task_readiness  # noqa: E402

CRITERIA = ["Keep Start as “run now”; add an explicit Queue action.",
            "Show queued tasks and their order, with controls to reorder or remove waiting tasks.",
            "Validate with simulated runners and desktop/narrow browser checks."]
BRIEF = ("BACKLOG FEATURE ONLY. Do not implement or launch model workflows yet; the queue should feel fast.\n\n"
         "Acceptance criteria:\n"
         f"1. {CRITERIA[0]}\n"
         "2. Show queued tasks and their order, with controls to reorder\n"
         "   or remove waiting tasks.\n"
         f"3. {CRITERIA[2]}\n\n"
         "Existing tasks checked: #78 covers immediate Start. No execution authorization is granted by this intake.")


def brief_ticket(summary: str = BRIEF, **extra) -> dict:
    return todo_ticket(granted=False, acceptance_criteria=None, scope={"summary": summary}, **extra)


class Extraction(unittest.TestCase):
    """Only an explicitly labelled list counts; nothing is inferred from other prose."""

    def test_labelled_lists_are_copied_verbatim(self):
        self.assertEqual(task_readiness.labeled_criteria(BRIEF), (CRITERIA, ""))
        for label in ("## Acceptance criteria", "**Acceptance criteria:**", "ACCEPTANCE CRITERIA"):
            with self.subTest(label):
                text = f"Intro prose.\n{label}\n- the CSV downloads\n* the export tests pass\n\nLater prose."
                self.assertEqual(task_readiness.labeled_criteria(text)[0],
                                 ["the CSV downloads", "the export tests pass"])

    def test_unlabelled_ambiguous_empty_or_oversized_lists_yield_nothing(self):
        cases = {
            "prose only": "The acceptance criteria are that it is fast and the tests pass.",
            "list without label": "Goals:\n1. it is fast\n2. tests pass",
            "inline label": "Acceptance criteria: it is fast and tests pass",
            "label without list": "Acceptance criteria:\nIt should be fast and pass tests.",
            "two labels": "Acceptance criteria:\n1. it is fast\n\nAcceptance criteria:\n1. tests pass",
            "too many": "Acceptance criteria:\n" + "\n".join(f"- criterion number {n}" for n in range(31)),
            "duplicate items": "Acceptance criteria:\n- tests pass\n- tests pass",
            "no brief": None,
        }
        for name, text in cases.items():
            with self.subTest(name):
                items, why = task_readiness.labeled_criteria(text)
                self.assertIsNone(items)
                self.assertTrue(why)


class Journey(KickoffFixture):
    def revision(self, task_id: int = 5) -> int:
        return self.ticket(task_id)["board"]["revision"]

    def offer(self, revision: int | None = None):
        return self.call("POST", "/api/tasks/5/execution/request",
                         {"expected_revision": self.revision() if revision is None else revision})

    def decide(self, request: dict, decision: str = "approve"):
        return self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": decision})

    def inert(self) -> None:
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual((self.launches, self.dispatched), ([], []))

    def test_start_prepare_save_offer_decide_then_only_start_runs(self):
        self.write(brief_ticket())
        status, out = self.start()
        self.assertEqual((status, out["outcome"]), (200, "missing_config"), out)
        self.assertIn({"id": "prepare", "kind": "navigate", "label": "Review the definition in Prepare",
                       "target": "#inspect/5/prepare"}, out["actions"])
        preparation = out["preparation"]
        self.assertEqual(preparation["source"], "extracted")
        proposal = preparation["proposal"]
        self.assertEqual(proposal["proposed"], {"acceptance_criteria": CRITERIA})  # verbatim, nothing added
        self.assertEqual((proposal["state"], proposal["proposed_by"], proposal["via"]),
                         ("unreviewed", "harmony-preparation", "start"))
        doc = self.ticket(5)
        self.assertIsNone(doc.get("acceptance_criteria"))  # never auto-accepted
        self.assertEqual(doc["scope"]["summary"], BRIEF)  # the brief is kept
        self.assertFalse(doc.get("approval_requests"))
        self.assertEqual(doc["authorization"]["granted"], False)
        self.inert()
        # A repeat Start reuses the same unreviewed proposal; nothing new is recorded.
        again = self.start(request_id="start-000000000002")[1]
        self.assertEqual((again["preparation"]["source"], again["preparation"]["proposal"]["id"]),
                         ("existing", proposal["id"]))
        self.assertEqual(len(self.ticket(5)["definition_proposals"]), 1)
        # Requesting execution before the definition is saved records nothing and points back to Prepare.
        before = self.ticket(5)
        refused = self.offer()[1]
        self.assertEqual(refused["outcome"], "missing_config")
        self.assertIn("prepare", [a["id"] for a in refused["actions"]])
        self.assertEqual(self.ticket(5), before)
        # The human saves the proposal: only the definition changes.
        saved = self.call("POST", "/api/tasks/5/definition/save",
                          {"expected_revision": self.revision(), "proposal_id": proposal["id"]})
        self.assertEqual(saved[0], 200, saved[1])
        self.assertIn("Nothing was started or authorized", saved[1]["message"])
        self.assertEqual(self.ticket(5)["acceptance_criteria"], CRITERIA)
        self.inert()
        readiness = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
        self.assertEqual(readiness["actions"][0]["id"], "request_execution")
        # The separate offer: a request bound to the current definition, settings and validation.
        seen = self.revision()
        status, offered = self.offer()
        self.assertEqual((status, offered["outcome"], offered["launch_intent"], offered["dispatch"]),
                         (200, "awaiting_approval", False, False), offered)
        request = offered["approval_request"]
        self.assertEqual(request["via"], "preparation")
        self.assertEqual(request["execution_offer"]["acceptance_criteria"], CRITERIA)
        self.assertEqual(request["execution_offer"]["validation"]["commands"],
                         ["python3 -B -m unittest discover -s tests -p test_widget.py"])
        self.assertEqual(request["execution_offer"]["sources"]["validation"], "project")
        self.inert()
        # A duplicate (even with the revision the human saw before) returns the same request and writes nothing.
        after_offer = self.ticket(5)
        duplicate = self.offer(revision=seen)[1]
        self.assertEqual((duplicate["replayed"], duplicate["approval_request"]["id"]), (True, request["id"]))
        self.assertEqual(self.ticket(5), after_offer)
        # Approving records the approval only: no kickoff, no claim, no dispatch.
        status, decided = self.decide(request)
        self.assertEqual(status, 200, decided)
        self.assertNotIn("kickoff", decided)
        self.assertEqual(self.ticket(5)["approvals"]["task_execute"]["request_id"], request["id"])
        self.inert()
        # Only the explicit Start runs it, under that approval.
        started = self.start(request_id="start-000000000003")[1]
        self.assertEqual((started["outcome"], started["authorization"]), ("dispatched", "authorized_approval"))
        self.assertEqual(len(self.launches), 1)

    def test_an_existing_grant_is_reported_and_nothing_starts(self):
        self.write(todo_ticket(granted=True))
        before = self.ticket(5)
        status, out = self.offer()
        self.assertEqual((status, out["outcome"]), (200, "already_authorized"), out)
        self.assertIn("nothing was started", out["message"])
        self.assertEqual(self.ticket(5), before)  # no request recorded either
        self.inert()

    def test_a_pending_start_intent_is_withdrawn_and_never_continued(self):
        self.write(todo_ticket(granted=False))
        start_request = self.start()[1]["approval_request"]
        self.assertEqual(self.ledger()["pending_intent"]["approval_request_id"], start_request["id"])
        out = self.offer()[1]
        request = out["approval_request"]
        self.assertNotEqual(request["id"], start_request["id"])
        doc = self.ticket(5)
        states = {r["id"]: r["state"] for r in doc["approval_requests"]}
        self.assertEqual(states, {start_request["id"]: "superseded", request["id"]: "pending"})
        self.assertEqual(doc["history"][-1]["withdrew_start_intent"], "start-000000000001")
        self.inert()
        self.assertEqual(self.decide(start_request)[0], 409)  # the Start's request can no longer be approved
        status, decided = self.decide(request)
        self.assertEqual(status, 200, decided)
        self.assertNotIn("kickoff", decided)
        self.inert()

    def test_a_start_after_an_offer_keeps_run_now_semantics_with_its_own_request(self):
        self.write(todo_ticket(granted=False))
        offered = self.offer()[1]["approval_request"]
        out = self.start()[1]
        self.assertEqual(out["outcome"], "awaiting_approval")
        self.assertNotEqual(out["approval_request"]["id"], offered["id"])  # never reuses a request-only offer
        self.assertEqual(out["approval_request"]["via"], "kickoff")
        body = self.decide(out["approval_request"])[1]
        self.assertEqual(body["kickoff"]["outcome"], "dispatched")  # the original Start behaviour is unchanged
        self.assertEqual(len(self.launches), 1)

    def test_stale_unprepared_and_misplaced_offers_record_nothing(self):
        self.write(todo_ticket(granted=False))
        stale = self.offer(revision=self.revision() + 3)
        self.assertEqual(stale[0], 409, stale[1])
        self.assertTrue(stale[1].get("stale"))
        self.write(todo_ticket(granted=False, board={"stage": "In Progress", "revision": 1}))
        out = self.offer()[1]
        self.assertEqual(out["outcome"], "missing_config")
        self.assertIn("move it to To Do", out["message"])
        self.write(todo_ticket(granted=False, blocker={"reason": "wait", "human_action": "Decide"}))
        self.assertEqual(self.offer()[1]["outcome"], "missing_config")
        self.assertFalse(self.ticket(5).get("approval_requests"))
        self.inert()

    def test_saving_with_a_pending_offer_makes_that_offer_stale(self):
        self.write(todo_ticket(granted=False))
        request = self.offer()[1]["approval_request"]
        self.assertEqual(self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.revision(), "acceptance_criteria": ["a different criterion"]})[0], 200)
        self.assertEqual(self.decide(request)[0], 409)
        self.inert()

    def test_a_brief_without_a_labelled_list_records_no_proposal(self):
        self.write(brief_ticket("Make the widget faster. It should pass the tests and feel quick."))
        out = self.start()[1]
        self.assertEqual(out["preparation"]["source"], "none")
        self.assertIn("Type the criteria", out["preparation"]["message"])
        self.assertFalse(self.ticket(5).get("definition_proposals"))
        self.inert()

    def test_a_rejected_extraction_is_not_proposed_again(self):
        self.write(brief_ticket())
        proposal = self.start()[1]["preparation"]["proposal"]
        self.assertEqual(self.call("POST", "/api/tasks/5/definition/reject",
                                   {"expected_revision": self.revision(), "proposal_id": proposal["id"]})[0], 200)
        out = self.call("POST", "/api/tasks/5/definition/prepare", {"expected_revision": self.revision()})[1]
        self.assertEqual(out["source"], "none")
        self.assertIn("rejected", out["message"])
        self.assertEqual(len(self.ticket(5)["definition_proposals"]), 1)

    def test_a_stale_proposal_is_not_reused_and_stale_prepare_is_refused(self):
        self.write(brief_ticket(definition_proposals=[{
            "id": "5-definition-1", "state": "unreviewed", "proposed": {"acceptance_criteria": ["old criterion"]},
            "base_definition_sha": "for-another-definition"}]))
        stale = self.call("POST", "/api/tasks/5/definition/prepare", {"expected_revision": self.revision() + 1})
        self.assertEqual(stale[0], 409, stale[1])
        out = self.call("POST", "/api/tasks/5/definition/prepare", {"expected_revision": self.revision()})[1]
        self.assertEqual((out["source"], out["proposal"]["proposed"]), ("extracted", {"acceptance_criteria": CRITERIA}))
        states = [p["state"] for p in self.ticket(5)["definition_proposals"]]
        self.assertEqual(states, ["superseded", "unreviewed"])
        refused = self.call("POST", "/api/tasks/5/definition/prepare",
                            {"expected_revision": self.revision(), "acceptance_criteria": ["x y z"]})
        self.assertIn(refused[0], (400, 403), refused[1])  # prepare never takes a definition from the client

    def test_setup_problems_return_honest_actions(self):
        self.write(todo_ticket(granted=False))
        self.configure({"execution": {"version": 1}}, validation=False)
        out = self.start()[1]
        ids = [a["id"] for a in out["actions"]]
        self.assertEqual(out["outcome"], "missing_config")
        self.assertIn("configure", ids)
        self.assertIn("recheck", ids)
        self.assertNotIn("setup", ids)  # Setup does not configure validation; it is not offered as a dead end
        self.assertNotIn("preparation", out)
        self.configure({"execution": {"version": 1}})
        te.PROBE = lambda root, settings: [{"id": "executable:claude", "label": "claude executable",
                                            "state": "problem", "detail": "claude is not on PATH", "remedy": "x"}]
        ids = [a["id"] for a in self.start(request_id="start-000000000002")[1]["actions"]]
        self.assertIn("setup", ids)
        report = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
        self.assertEqual(next(c for c in report["checks"] if c["id"] == "authentication")["state"], "unknown")
        self.inert()

    def test_the_project_profile_binds_an_approval_and_a_task_override_replaces_it(self):
        self.write(todo_ticket(granted=False))
        request = self.offer()[1]["approval_request"]
        self.decide(request)
        self.configure({"execution": {"version": 1, "validation": {
            "test_suites": [{"directory": "tests", "pattern": "test_other.py"}]}}})
        out = self.start()[1]
        self.assertEqual(out["outcome"], "awaiting_approval")  # the approval does not cover the changed profile
        self.assertEqual(self.launches, [])
        # A task override is what the offer shows and binds; a later project change does not alter it.
        override = {"test_suites": [{"directory": "tests", "pattern": "test_task.py"}]}
        self.write({**todo_ticket(granted=False), "execution_settings": {"validation": override}})
        self.ledger_reset()
        request = self.offer()[1]["approval_request"]
        offer = request["execution_offer"]
        self.assertEqual((offer["validation"]["commands"], offer["sources"]["validation"]),
                         (["python3 -B -m unittest discover -s tests -p test_task.py"], "task"))
        self.decide(request)
        self.configure({"execution": {"version": 1}})
        self.assertEqual(self.start(request_id="start-000000000009")[1]["outcome"], "dispatched")

    def queue_add(self, task_id: int = 5):
        return self.call("POST", "/api/queue/add", {"task_id": task_id, "expected_revision": self.revision(task_id)})

    def test_a_legacy_task_prepares_saves_and_queues_without_launching(self):
        self.write(brief_ticket(history=[{"at": "2026-01-01T00:00:00Z", "by": "human", "action": "create"}]))
        original = self.ticket(5)
        # Queueing the unprepared task is refused, with the way forward, and records nothing.
        status, refused = self.queue_add()
        self.assertEqual((status, refused["queued"]), (200, False), refused)
        self.assertIn("prepare", [a["id"] for a in refused["actions"]])
        self.assertEqual(self.ticket(5), original)
        proposal = self.call("POST", "/api/tasks/5/definition/prepare",
                             {"expected_revision": self.revision()})[1]["proposal"]
        self.assertEqual(proposal["proposed"], {"acceptance_criteria": CRITERIA})
        self.assertEqual(self.call("POST", "/api/tasks/5/definition/save",
                                   {"expected_revision": self.revision(), "proposal_id": proposal["id"]})[0], 200)
        doc = self.ticket(5)
        # Identity, the brief and the history are kept; only the definition and its record were added.
        self.assertEqual((doc["id"], doc["title"], doc["scope"]), (5, original["title"], original["scope"]))
        self.assertEqual(doc["history"][:len(original["history"])], original["history"])
        self.assertEqual(doc["acceptance_criteria"], CRITERIA)
        self.assertFalse(doc["authorization"]["granted"])
        self.inert()
        # Queueing asks for the separate bound approval; it does not grant one or launch anything.
        status, queued = self.queue_add()
        self.assertEqual((status, queued["queued"]), (200, True), queued)
        self.assertEqual(queued["approval"]["outcome"], "awaiting_approval")
        self.assertEqual(queued["approval"]["approval_request"]["execution_offer"]["acceptance_criteria"], CRITERIA)
        self.assertFalse(self.ticket(5)["authorization"]["granted"])
        self.assertNotIn("task_execute", self.ticket(5).get("approvals") or {})
        self.assertEqual(queued["advanced"]["dispatched"], [])
        self.inert()

    def test_a_new_details_only_task_is_ready_to_queue_and_still_needs_its_approval(self):
        created = self.call("POST", "/api/tasks/start", {"source": "codex", "title": "Queue feature", "details": BRIEF})[1]
        task_id = created["card"]["id"]
        self.assertEqual(self.ticket(task_id)["acceptance_criteria"], CRITERIA)
        status, queued = self.queue_add(task_id)
        self.assertEqual((status, queued["queued"]), (200, True), queued)
        self.assertEqual(queued["approval"]["approval_request"]["execution_offer"]["acceptance_criteria"], CRITERIA)
        self.assertEqual(queued["advanced"]["dispatched"], [])
        self.assertFalse(self.ticket(task_id)["authorization"]["granted"])
        self.assertEqual((self.launches, self.dispatched), ([], []))

    def ledger_reset(self) -> None:
        ledger = self.ledger()
        ledger["pending_intent"] = None
        te.Ledger(self.workflow, 5).write(ledger)

@unittest.skipUnless(ui.JSDOM, "jsdom required")
class JourneyPage(KickoffFixture):
    """The page, clicked through, against what the production routes returned for the same steps."""

    page = ui.CompanionPage.page
    SCROLLS = "window.__scrolled = []; Element.prototype.scrollIntoView = function () { window.__scrolled.push(this.id); };"

    def body(self, method: str, path: str, payload: dict | None = None) -> dict:
        status, body = self.call(method, path, payload)
        self.assertLess(status, 400, body)
        return body

    def responses(self) -> dict:
        out = ui.payloads([], [])
        out["/api/board"] = {"body": self.body("GET", "/api/board")}
        out["/api/tasks/5/readiness"] = {"body": self.body("GET", "/api/tasks/5/readiness")}
        return out

    def recorded(self) -> tuple[dict, dict]:
        return ({"body": self.body("GET", "/api/board")}, {"body": self.body("GET", "/api/tasks/5/readiness")})

    def test_preparation_shows_saved_definition_and_read_only_execution_terms(self):
        self.write(brief_ticket())
        prepared = self.body("POST", "/api/tasks/5/definition/prepare", {"expected_revision": self.ticket(5)["board"]["revision"]})
        self.body("POST", "/api/tasks/5/definition/save", {"expected_revision": self.ticket(5)["board"]["revision"],
                  "proposal_id": prepared["proposal"]["id"]})
        before = self.ticket(5)
        revision = before["board"]["revision"]
        responses = self.responses()
        preview = self.body("POST", "/api/tasks/5/managed-review/preview", {"expected_revision": revision})
        responses["/api/tasks/5/managed-review/preview"] = {"body": preview}
        shot = self.page("#inspect/5/prepare", responses, [
            {"click": ".prep-action-request_execution"},
            {"eval": "const d=document.querySelector('.execution-confirmation[open]'); if(!d || d.querySelector('.primary') || !d.textContent.includes('Provider time cap:'))throw Error('expected read-only terms and budget')"},
            {"snapshot": "terms"}])["terms"]
        self.assertEqual([r["path"] for r in shot["requests"]], ["/api/tasks/5/managed-review/preview"])
        self.assertEqual(self.ticket(5), before)
        self.assertEqual(self.launches, [])

    def test_setup_problems_show_actions_not_commands(self):
        self.write(todo_ticket(granted=False))
        self.configure({"execution": {"version": 1}}, validation=False)
        shots = self.page("#inspect/5/prepare", self.responses(), [
            {"wait": 80}, {"snapshot": "shown"}, {"click": ".prep-action-recheck"}, {"wait": 80},
            {"snapshot": "rechecked"}])
        shown = shots["shown"]
        self.assertIn("Project configuration needed", shown["inspect"])
        self.assertIn("Check readiness again", shown["inspect"])
        self.assertIn("Technical detail", shown["inspect"])
        self.assertNotIn("Review execution approval", shown["inspect"])
        self.assertEqual(shots["rechecked"]["requests"], [])  # a recheck only reads


READY_ADAPTER = '.preparation [data-check="adapter"]'
WIDTHS = {"desktop": {"width": 1280, "height": 800}, "narrow": {"width": 390, "height": 844}}


def evidence_dir() -> Path | None:
    """Screenshots for review go to HARMONY_BROWSER_EVIDENCE, else the checkout's ignored .workflow, else nowhere."""
    configured = os.environ.get("HARMONY_BROWSER_EVIDENCE")
    workflow = Path(__file__).parents[3] / ".workflow"
    if configured:
        return Path(configured)
    return workflow / "browser-evidence" / "preparation" if workflow.is_dir() else None


def shoot(name: str) -> list:
    folder = evidence_dir()
    return [{"screenshot": str(folder / f"{name}.png")}] if folder else []


class RenderedChecks(unittest.TestCase):
    """What every rendered width must satisfy, on a fixture board and on a running Companion alike."""

    def assert_fits(self, shot: dict, name: str) -> None:
        self.assertTrue(shot["found"], name)
        self.assertLessEqual(shot["pageScrollWidth"], shot["viewport"]["width"], f"{name}: page scrolls sideways")
        self.assertEqual(shot["overflowing"], [], f"{name}: wider than the viewport")

    def inspect_read_only(self, origin: str, task_id: int, label: str) -> dict:
        """Read-only desktop or narrow views of one task's Kanban card and Prepare panel. Non-GET is refused."""
        steps = [{"viewport": WIDTHS[label]}, {"goto": "#kanban"},
                 {"waitFor": f'!!document.querySelector(\'#lanes .card[data-id="{task_id}"]\')'},
                 {"layout": "kanban", "within": "#lanes"}, *shoot(f"live-{label}-kanban"),
                 {"goto": f"#inspect/{task_id}/prepare"}, {"waitFor": f"!!document.querySelector('{READY_ADAPTER}')"},
                 {"layout": "prepare", "within": ".preparation"}, *shoot(f"live-{label}-prepare")]
        out = ui.run_browser(self, origin=origin, readOnly=True, steps=steps)
        for name, shot in out["snapshots"].items():
            self.assert_fits(shot, f"{label} {name}")
        return out


@unittest.skipUnless(ui.CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class JourneyRendered(KickoffFixture, RenderedChecks):
    """New and legacy tasks clicked through real Chrome against the real server on a temporary board, at desktop
    and narrow widths. The dispatcher is the fixture's, the probe is simulated and a tripwire fails any launch."""

    def setUp(self) -> None:
        super().setUp()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.assertEqual(self.call("POST", "/api/setup", {"dismissed": True})[0], 200)  # as an installed Companion

    def drive(self, label: str, steps: list) -> dict:
        out = ui.run_browser(self, origin=self.origin, steps=[{"viewport": WIDTHS[label]}, *steps])
        self.assertEqual(out["errors"], [])
        for name, shot in out["snapshots"].items():
            self.assert_fits(shot, f"{label} {name}")
        return out["snapshots"]

    def journey(self, label: str) -> None:
        # Legacy: refused by Queue with the way forward, prepared, saved by a human, then queued for its approval.
        self.write(brief_ticket(history=[{"at": "2026-01-01T00:00:00Z", "by": "human", "action": "create"}]))
        original = self.ticket(5)
        card = '#lanes .card[data-id="5"]'
        shots = self.drive(label, [
            {"goto": "#kanban"}, {"waitFor": f"!!document.querySelector('{card} .queue:not([hidden])')"},
            {"layout": "kanban", "within": "#lanes"}, *shoot(f"{label}-1-kanban"),
            {"click": f"{card} .queue"}, {"waitFor": "!!document.querySelector('.preparation')"},
            {"waitFor": f"!!document.querySelector('{READY_ADAPTER}')"},
            {"layout": "refused", "within": ".preparation"}, *shoot(f"{label}-2-refused"),
            {"waitFor": "!!document.querySelector('.prep-find, .prep-accept')"},
            {"eval": "document.querySelector('.prep-find')?.click()"},
            {"waitFor": "!!document.querySelector('.prep-accept')"},
            {"layout": "proposal", "within": ".preparation"}, *shoot(f"{label}-3-proposal"),
            {"click": ".prep-accept"},
            {"waitFor": "!!document.querySelector('.preparation [data-check=\"definition\"].readiness-ok')"},
            {"layout": "saved", "within": ".preparation"}, *shoot(f"{label}-4-saved")])
        for text in CRITERIA:
            self.assertIn(text, shots["proposal"]["text"])
            self.assertIn(text, shots["saved"]["text"])
        self.assertIn("connected coding-agent adapter".upper(), shots["refused"]["text"].upper())
        self.assertIn("Readiness is read-only", shots["saved"]["text"])
        doc = self.ticket(5)
        self.assertEqual(doc["acceptance_criteria"], CRITERIA)
        self.assertEqual((doc["id"], doc["title"], doc["scope"]), (5, original["title"], original["scope"]))
        self.assertEqual(doc["history"][:len(original["history"])], original["history"])
        self.assertFalse(doc["authorization"]["granted"])
        self.assertEqual((self.launches, self.dispatched), ([], []))

        shown = self.drive(label, [
            {"goto": "#kanban"}, {"waitFor": f"!!document.querySelector('{card} .queue:not([hidden])')"},
            {"click": f"{card} .queue"}, {"waitFor": "!!document.querySelector('.execution-confirmation[open]')"},
            {"layout": "offer", "within": ".execution-confirmation"}, *shoot(f"{label}-5-offer"),
            {"click": ".execution-confirmation .primary"},
            {"waitFor": "!document.querySelector('.execution-confirmation')"}])["offer"]
        self.assertIn("Approve & queue", shown["text"])
        self.assertIn("task_execute", self.ticket(5)["approvals"])
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertEqual(len(self.launches), 1)

        # New tasks arrive through agent intake; the removed manual editor is not restored.
        ids = set(self.board_obj().ticket_ids())
        stated = ["The export downloads a CSV.", "The export tests pass."]
        status, intake = self.call('POST', '/api/tasks/start', {
            'title': 'Export report', 'scope': {'summary': 'Export the report as CSV'},
            'acceptance_criteria': stated, 'source': 'codex'})
        self.assertLess(status, 400, intake)
        created = (set(self.board_obj().ticket_ids()) - ids).pop()
        shots = self.drive(label, [
            {'goto': '#kanban'},
            {'waitFor': "/Export report/.test(document.getElementById('lanes').innerText)"},
            {'eval': "if(document.getElementById('new-card'))throw Error('Retired manual editor returned');"},
            {'layout': 'created', 'within': '#lanes'}, *shoot(f'{label}-6-agent-intake'),
            {'goto': f'#inspect/{created}/prepare'},
            {'waitFor': "document.querySelector('.preparation')?.textContent.includes('The export downloads a CSV.')"},
            {'eval': "const prep=document.querySelector('.preparation');for(let parent=prep;parent;parent=parent.parentElement){if(parent.tagName==='DETAILS')parent.open=true;}prep.querySelectorAll('details').forEach(d=>d.open=true);"},
            {'waitFor': "document.querySelector('.preparation')?.innerText.includes('The export downloads a CSV.')"},
            {'layout': 'prepared', 'within': '.preparation'}, *shoot(f'{label}-7-prepared')])
        for criterion in stated:
            self.assertIn(criterion, shots['prepared']['text'])
        self.assertEqual(self.ticket(created)['acceptance_criteria'], stated)
        self.assertFalse(self.ticket(created)['authorization']['granted'])
        self.assertEqual(len(self.launches), 1)

    def test_new_and_legacy_journey_at_desktop_width(self):
        self.journey("desktop")

    def test_new_and_legacy_journey_at_narrow_width(self):
        self.journey("narrow")

    def test_the_read_only_check_refuses_writes_before_they_leave_the_browser(self):
        self.write(brief_ticket())
        before = self.ticket(5)
        steps = [{"viewport": WIDTHS["narrow"]}, {"goto": "#inspect/5/prepare"},
                 {"waitFor": f"!!document.querySelector('{READY_ADAPTER}')"},
                 {"eval": "fetch('/api/tasks/5/definition/prepare', {method: 'POST', body: '{}'}).catch(() => null)"}]
        out = ui.run_browser(self, origin=self.origin, readOnly=True, steps=steps)
        self.assertEqual(out["refused"], [f"POST {self.origin}/api/tasks/5/definition/prepare"])
        self.assertEqual(self.ticket(5), before)
        self.inspect_read_only(self.origin, 5, "desktop")
        self.assertEqual(self.ticket(5), before)


@unittest.skipUnless(ui.CHROME and os.environ.get("HARMONY_LIVE_COMPANION"),
                     "set HARMONY_LIVE_COMPANION=http://127.0.0.1:8766 to check a running Companion, read-only")
class LiveCompanion(RenderedChecks):
    """The installed Companion itself. Every non-GET request is refused before it leaves the browser, so this reads
    the real board and starts, saves and queues nothing. HARMONY_LIVE_TASK picks the task (default 85)."""

    def test_it_serves_this_code_and_renders_prepare_at_desktop_and_narrow_widths(self):
        origin = os.environ["HARMONY_LIVE_COMPANION"].rstrip("/")
        task_id = int(os.environ.get("HARMONY_LIVE_TASK", "85"))
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(f"{origin}/api/mcp-status/adapters")
        if access := ui.operator_access(origin):
            request.add_unredirected_header("Authorization", "Bearer " + access)
        with opener.open(request, timeout=5) as response:  # a 404 is an older Companion
            self.assertEqual(json.load(response)["expected"], local_mcp.adapter_identity())
        for label in WIDTHS:
            with self.subTest(label):
                self.inspect_read_only(origin, task_id, label)


if __name__ == "__main__":
    unittest.main()

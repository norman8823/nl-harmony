#!/usr/bin/env python3
"""Task preparation and readiness: explicit intake definitions, the revision-bound propose/save/reject path,
and the shared readiness checks before paid execution and before each phase.

Temporary tickets, workflow and run directories and an ephemeral loopback server (the kickoff fixture). Every
provider is simulated and the environment probe is injected, so nothing on this machine is probed and no model
is called. A tripwire fails any test that would start a process.

    python3 -B -m unittest discover -s harmony/task-board/tests -p 'test_task_readiness.py'
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from test_task_kickoff import KickoffFixture, WorkerFixture, default_reply, te, todo_ticket
import test_companion_ui as ui
from test_board_observability import BoardFixture

import store  # noqa: E402
from harmony import cli, local_mcp, project_setup, task_readiness  # noqa: E402

SCOPE = {"summary": "Export the report as CSV", "in_scope": ["CSV button"], "out_of_scope": ["PDF export"]}
CRITERIA = ["the CSV downloads", "the export tests pass"]


def problem_probe(project_root, settings) -> list[dict]:
    """A simulated environment where a validation dependency is missing."""
    return [{"id": "jsdom", "label": "jsdom", "state": "problem", "detail": "/nowhere has no jsdom/package.json",
             "remedy": "install jsdom there or correct execution.validation.jsdom_path"}]


class Intake(KickoffFixture):
    def intake(self, **fields):
        return self.call("POST", "/api/tasks/start", {"source": "codex", **fields})

    def test_explicit_definition_is_stored_with_provenance_and_grants_nothing(self):
        status, body = self.intake(title="Export report", scope=SCOPE, acceptance_criteria=CRITERIA,
                                   external_id="thread-a")
        self.assertEqual(status, 200, body)
        task_id = body["card"]["id"]
        doc = self.ticket(task_id)
        self.assertEqual((doc["scope"], doc["acceptance_criteria"]), (SCOPE, CRITERIA))
        self.assertEqual(doc["details"] if "details" in doc else doc["scope"]["summary"], SCOPE["summary"])
        provenance = doc["definition_provenance"]
        self.assertEqual((provenance["origin"], provenance["reviewed"]), ("agent_intake", False))
        self.assertEqual((doc["status"], doc["authorization"]["granted"]), ("BACKLOG", False))
        self.assertEqual(body["card"]["definition"]["missing"], [])
        self.assertIsNone(self.ledger(task_id)["pending_intent"])
        self.assertEqual(self.launches, [])
        # An identical repeat is inert; a different definition is never written by intake.
        again = self.intake(title="Export report", scope=SCOPE, acceptance_criteria=CRITERIA, external_id="thread-a")
        self.assertEqual((again[0], again[1]["created"]), (200, False))
        self.assertEqual(self.ticket(task_id), doc)
        status, refused = self.intake(task_id=task_id, acceptance_criteria=["something else entirely"])
        self.assertEqual(status, 409, refused)
        self.assertIn("nlh task prepare propose", refused["error"])
        self.assertEqual(self.ticket(task_id), doc)

    def test_invalid_definitions_are_refused_before_anything_is_written(self):
        cases = {
            "criteria not a list": {"acceptance_criteria": "tests pass"},
            "empty criteria": {"acceptance_criteria": []},
            "too short": {"acceptance_criteria": ["ok"]},
            "duplicate": {"acceptance_criteria": ["tests pass", "tests pass"]},
            "too many": {"acceptance_criteria": [f"criterion {n}" for n in range(31)]},
            "non-text item": {"acceptance_criteria": ["tests pass", 7]},
            "unknown scope key": {"scope": {"summary": "x", "owner": "me"}},
            "scope without summary": {"scope": {"in_scope": ["a thing"]}},
            "details disagree": {"details": "one thing", "scope": {"summary": "another thing"}},
        }
        before = self.board_obj().ticket_ids()
        for name, fields in cases.items():
            with self.subTest(name):
                status, body = self.intake(title="Invalid intake", **fields)
                self.assertEqual(status, 400, body)
        self.assertEqual(self.board_obj().ticket_ids(), before)
        status, body = self.intake(title="Unknown field", acceptance="tests pass")
        self.assertIn(status, (400, 403), body)
        self.assertEqual(self.board_obj().ticket_ids(), before)

    def test_incomplete_intake_guides_to_preparation_and_invents_nothing(self):
        status, body = self.intake(title="Legacy style intake", details="Make the widget faster")
        self.assertEqual(status, 200, body)
        task_id = body["card"]["id"]
        doc = self.ticket(task_id)
        self.assertFalse(doc.get("acceptance_criteria"))
        definition = body["card"]["definition"]
        self.assertEqual(definition["missing"], ["acceptance_criteria"])
        self.assertIn("Nothing is invented", definition["next_step"])
        self.assertIn("propose_task_definition", definition["next_step"])
        # Start explains the remedy instead of running on an invented definition.
        self.write({**self.ticket(task_id), "status": "READY", "authorization": {"granted": True}})
        out = self.start(task_id)[1]
        self.assertEqual(out["outcome"], "missing_config")
        self.assertIn("no acceptance criteria", out["message"])
        self.assertIn("nlh task prepare", out["message"])
        self.assertEqual(self.launches, [])


LABELLED_BRIEF = ("Export the report as CSV.\n\nAcceptance criteria:\n1. the CSV downloads\n- the export\n"
                  "  tests pass\n\nNo execution is authorized by this intake.")
LABELLED_ITEMS = ["the CSV downloads", "the export tests pass"]


class LabelledIntake(KickoffFixture):
    """Criteria stated only in the details reach the structured field through every intake, however old the adapter."""

    def intake(self, **fields):
        return self.call("POST", "/api/tasks/start", {"source": "codex", **fields})

    def test_a_details_only_adapter_still_saves_structured_criteria_and_grants_nothing(self):
        status, body = self.intake(title="Export report", details=LABELLED_BRIEF, external_id="stale-adapter")
        self.assertEqual(status, 200, body)
        task_id = body["card"]["id"]
        doc = self.ticket(task_id)
        self.assertEqual(doc["acceptance_criteria"], LABELLED_ITEMS)
        self.assertEqual(doc["scope"]["summary"], LABELLED_BRIEF)  # the requester's own text is kept
        provenance = doc["definition_provenance"]
        self.assertEqual((provenance["origin"], provenance["reviewed"], provenance["criteria_source"]),
                         ("agent_intake", False, "labelled_details"))
        self.assertEqual(doc["history"][0]["changes"]["acceptance_criteria"]["to"], LABELLED_ITEMS)
        self.assertEqual(body["card"]["definition"]["missing"], [])
        self.assertEqual((doc["status"], doc["authorization"]["granted"], doc.get("approvals")),
                         ("BACKLOG", False, None))
        self.assertIsNone(self.ledger(task_id)["pending_intent"])
        self.assertEqual((self.launches, self.dispatched), ([], []))
        # Readiness says it is unreviewed, and Start still asks for the bound approval showing exactly these.
        report = self.call("GET", f"/api/tasks/{task_id}/readiness")[1]["readiness"]
        check = next(c for c in report["checks"] if c["id"] == "definition")
        self.assertEqual(check["state"], "ok")
        self.assertIn("shown for review", check["detail"])
        out = self.start(task_id)[1]
        self.assertEqual(out["outcome"], "awaiting_approval", out)
        self.assertEqual(out["approval_request"]["execution_offer"]["acceptance_criteria"], LABELLED_ITEMS)
        self.assertEqual(self.launches, [])

    def test_explicit_criteria_win_and_unusable_lists_invent_nothing(self):
        explicit = self.intake(title="Explicit wins", details=LABELLED_BRIEF, acceptance_criteria=CRITERIA)[1]
        doc = self.ticket(explicit["card"]["id"])
        self.assertEqual(doc["acceptance_criteria"], CRITERIA)
        self.assertNotIn("criteria_source", doc["definition_provenance"])
        for name, details in {"prose": "The acceptance criteria are that it is fast and tests pass.",
                              "inline": "Acceptance criteria: it is fast",
                              "two labels": "Acceptance criteria:\n- tests pass\n\nAcceptance criteria:\n- it is fast",
                              "duplicates": "Acceptance criteria:\n- tests pass\n- tests pass"}.items():
            with self.subTest(name):
                body = self.intake(title=f"Unusable {name}", details=details)[1]
                doc = self.ticket(body["card"]["id"])
                self.assertFalse(doc.get("acceptance_criteria"))
                self.assertNotIn("definition_provenance", doc)
                self.assertEqual(body["card"]["definition"]["missing"], ["acceptance_criteria"])

    def test_reusing_a_card_never_rewrites_its_definition(self):
        task_id = self.intake(title="Legacy brief", details="Make it faster", external_id="t")[1]["card"]["id"]
        before = self.ticket(task_id)
        self.assertEqual(self.intake(title="Legacy brief", details=LABELLED_BRIEF, external_id="t")[1]["created"], False)
        self.assertEqual(self.ticket(task_id), before)

    def test_add_task_uses_the_same_rule_and_keeps_its_field_guard(self):
        status, body = self.call("POST", "/api/tasks", {"title": "Board task", "details": LABELLED_BRIEF})
        self.assertEqual(status, 201, body)
        doc = self.ticket(body["allocated_id"])
        self.assertEqual(doc["acceptance_criteria"], LABELLED_ITEMS)
        self.assertEqual((doc["definition_provenance"]["origin"], doc["definition_provenance"]["reviewed"]),
                         ("board_intake", False))
        self.assertIn("copied from the details", body["note"])
        self.assertEqual(self.call("POST", "/api/tasks", {"title": "Direct", "acceptance_criteria": CRITERIA})[0], 403)
        plain = self.call("POST", "/api/tasks", {"title": "Plain", "details": "Make it faster"})[1]
        self.assertNotIn("definition_provenance", self.ticket(plain["allocated_id"]))
        self.assertIn("no acceptance criteria", plain["note"])

    def test_cli_intake_prepare_and_readiness_match_the_companion(self):
        def nlh(*argv):
            out = io.StringIO()
            # The CLI reads harmony.json, absent in the fixture: give it the configuration the fixture server uses.
            with contextlib.redirect_stdout(out), mock.patch.object(local_mcp, "active_companions", return_value=[]), \
                    mock.patch.object(te, "load_config", return_value=self.httpd.execution_config()):
                code = cli.main(["--project", str(self.repo), "task", *argv])
            return code, json.loads(out.getvalue())

        created = nlh("start", "--title", "CLI intake", "--details", LABELLED_BRIEF, "--source", "terminal", "--json")[1]
        doc = self.ticket(created["task_id"])
        self.assertEqual(doc["acceptance_criteria"], LABELLED_ITEMS)
        self.assertEqual(doc["definition_provenance"]["origin"], "agent_intake")
        # A legacy task: the same preparation step Start and the Companion use; proposal only, nothing saved.
        self.write(todo_ticket(granted=False, acceptance_criteria=None, scope={"summary": LABELLED_BRIEF}))
        revision = self.ticket(5)["board"]["revision"]
        code, prepared = nlh("prepare", "brief", "--task-id", "5", "--expected-revision", str(revision), "--json")
        self.assertEqual((code, prepared["source"], prepared["grants_execution"]), (0, "extracted", False))
        self.assertEqual(prepared["proposal"]["proposed"], {"acceptance_criteria": LABELLED_ITEMS})
        self.assertIsNone(self.ticket(5).get("acceptance_criteria"))
        self.assertEqual(self.launches, [])
        code, ready = nlh("readiness", "--task-id", "5", "--json")
        self.assertEqual(code, 3)
        companion = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
        shared = ("definition", "proposals", "state", "activity", "configuration", "graph")
        self.assertEqual([c for c in ready["readiness"]["checks"] if c["id"] in shared],
                         [c for c in companion["checks"] if c["id"] in shared])


class AdapterParity(KickoffFixture):
    """The connected adapter's schema is diagnosed, not assumed; the adapter's tools reach the same services."""

    def setUp(self):
        super().setUp()
        self.registration = self.register_companion()

    def board_record(self) -> dict:
        return self.registration

    def tool(self, name: str, **arguments):
        with mock.patch.object(local_mcp, "active_companions", return_value=[self.board_record()]):
            return local_mcp.call_tool(name, arguments)

    def adapter_check(self) -> dict:
        report = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
        return next(c for c in report["checks"] if c["id"] == "adapter")

    def heartbeat(self, **fields):
        return self.call("POST", "/api/mcp-status", {"instance": self.registration["instance"], "session": "a" * 32, "connected": True,
                                                     **fields})

    def test_the_identity_reflects_the_schema_and_the_status_payload_is_unchanged(self):
        identity = local_mcp.adapter_identity()
        self.assertEqual(set(identity), {"version", "schema"})
        with mock.patch.object(local_mcp, "tool_definitions", return_value=[{"name": "start_task", "inputSchema": {}}]):
            self.assertNotEqual(local_mcp.adapter_identity()["schema"], identity["schema"])
        self.assertEqual(self.heartbeat(adapter=identity)[0], 200)
        status = self.call("GET", "/api/mcp-status")[1]
        self.assertEqual((status["state"], status["clients"]), ("connected", 1))
        report = self.call("GET", "/api/mcp-status/adapters")[1]
        self.assertEqual((report["expected"], report["current"], report["unidentified"], report["mismatched"]),
                         (identity, 1, 0, []))

    def test_readiness_reports_each_adapter_state_and_none_blocks_a_run(self):
        self.write(todo_ticket())
        identity = local_mcp.adapter_identity()
        self.assertEqual(self.adapter_check()["state"], "unknown")  # nothing connected
        cases = {"older adapter, no report": ({}, "unknown", "older adapters do not report"),
                 "different schema": ({"adapter": {"version": "0.0.1", "schema": "0" * 16}}, "unknown", "0.0.1"),
                 "same schema": ({"adapter": identity}, "ok", "offer this Companion's")}
        for name, (fields, state, detail) in cases.items():
            with self.subTest(name):
                self.httpd.mcp_heartbeat("a" * 32, False)
                self.assertEqual(self.heartbeat(**fields)[0], 200)
                check = self.adapter_check()
                self.assertEqual(check["state"], state, check)
                self.assertIn(detail, check["detail"])
                if state != "ok":
                    self.assertIn("install-local.sh", check["remedy"])
                report = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
                self.assertTrue(report["ready"], report["problems"])
                self.assertNotIn("recheck", [a["id"] for a in report["actions"]])

    def test_a_malformed_adapter_report_is_refused(self):
        for adapter in ("0.1", {"version": "0.1"}, {"version": 1, "schema": "x"}, {"version": "v", "schema": "x" * 65}):
            with self.subTest(adapter=adapter):
                self.assertEqual(self.heartbeat(adapter=adapter)[0], 400)
        self.assertEqual(self.call("GET", "/api/mcp-status/adapters")[1]["clients"], 0)

    def test_tools_create_structured_criteria_and_prepare_through_the_same_services(self):
        created = self.tool("start_task", title="MCP details only", details=LABELLED_BRIEF)
        self.assertEqual(created["definition"]["acceptance_criteria"], LABELLED_ITEMS)
        self.write(todo_ticket(granted=False, acceptance_criteria=None, scope={"summary": LABELLED_BRIEF}))
        prepared = self.tool("prepare_task_definition", task_id=5, expected_revision=self.ticket(5)["board"]["revision"])
        self.assertEqual((prepared["source"], prepared["grants_execution"]), ("extracted", False))
        self.assertEqual(prepared["proposal"]["proposed"], {"acceptance_criteria": LABELLED_ITEMS})
        self.assertIsNone(self.ticket(5).get("acceptance_criteria"))
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertEqual(self.launches, [])
        self.assertNotIn("save_task_definition", [t["name"] for t in local_mcp.tool_definitions()])
        report = self.tool("get_task_readiness", task_id=5)
        self.assertIn("adapter", [c["id"] for c in report["checks"]])

    def test_an_unsupported_argument_names_itself_and_the_adapter(self):
        reply = local_mcp.dispatch({"id": 1, "method": "tools/call",
                                    "params": {"name": "start_task", "arguments": {"title": "Bad", "criteria": ["x y"]}}})
        text = reply["result"]["content"][0]["text"]
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("criteria", text)
        self.assertIn(local_mcp.adapter_identity()["schema"], text)
        self.assertIn("Do not move these values", text)
        self.assertEqual(self.board_obj().ticket_ids(), [1, 2, 3, 4])

    def test_parity_helpers_read_the_running_companion(self):
        with mock.patch.object(local_mcp, "active_companions", return_value=[self.board_record()]):
            report = local_mcp.project_adapters(self.repo)
            parity = local_mcp.companion_parity()
        self.assertEqual(report["expected"], local_mcp.adapter_identity())
        self.assertEqual(parity["companions"][0]["matches"], True)
        with mock.patch.object(local_mcp, "active_companions", return_value=[]):
            self.assertEqual(local_mcp.project_adapters(self.repo), {"reachable": False})
        check = task_readiness.adapter_check({"reachable": False})
        self.assertEqual((check["state"], check["id"]), ("unknown", "adapter"))

    def test_doctor_warns_for_version_mismatch_even_with_matching_schema(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from harmony.cli import _print_adapter_parity
        board = self.board_record()
        expected = {**local_mcp.adapter_identity(), "version": "0.1.0rc1"}
        with mock.patch.object(local_mcp, "active_companions", return_value=[board]), \
                mock.patch.object(local_mcp, "_companion_adapters", return_value={"expected": expected}):
            parity = local_mcp.companion_parity()
        self.assertTrue(parity["companions"][0]["matches"])
        self.assertFalse(parity["companions"][0]["version_matches"])
        out = StringIO()
        with redirect_stdout(out):
            _print_adapter_parity(parity)
        self.assertIn("running build 0.1.0rc1 differs from installed nlh", out.getvalue())

    def test_a_running_companion_older_than_the_report_is_diagnosed_as_needing_a_restart(self):
        board = self.board_record()
        with mock.patch.object(local_mcp, "active_companions", return_value=[board]), \
                mock.patch.object(local_mcp, "_companion_adapters", return_value=None):
            report = local_mcp.project_adapters(self.repo)
            parity = local_mcp.companion_parity()
        self.assertEqual(report, {"reachable": True, "predates_report": True})
        self.assertIsNone(parity["companions"][0]["matches"])
        check = task_readiness.adapter_check(report)
        self.assertEqual(check["state"], "unknown")
        self.assertIn("older than this code", check["detail"])
        self.assertIn("restart the Companion", check["remedy"])
        self.assertNotIn("start the Companion, then", check["remedy"])


class Preparation(KickoffFixture):
    def setUp(self) -> None:
        super().setUp()
        self.write(todo_ticket(acceptance_criteria=None, approvals={"x_kept": {"note": "kept"}},
                               history=[{"at": "2026-01-01T00:00:00Z", "by": "human", "action": "create"}]))

    def revision(self) -> int:
        return self.ticket(5)["board"]["revision"]

    def propose(self, **fields):
        return self.call("POST", "/api/tasks/5/definition/propose",
                         {"expected_revision": self.revision(), "acceptance_criteria": CRITERIA, **fields})

    def untouched(self, before: dict, after: dict) -> None:
        for key in ("authorization", "approvals", "approval_requests", "status", "blocker"):
            self.assertEqual(before.get(key), after.get(key), key)
        self.assertEqual(before["board"]["stage"], after["board"]["stage"])
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual((self.launches, self.dispatched), ([], []))

    def test_a_proposal_is_unreviewed_and_changes_no_definition_or_grant(self):
        before = self.ticket(5)
        status, body = self.propose(rationale="the user listed these in the brief")
        self.assertEqual(status, 200, body)
        proposal = body["proposal"]
        self.assertEqual((proposal["state"], proposal["proposed_by"]), ("unreviewed", "codex-intake"))
        after = self.ticket(5)
        self.assertIsNone(after.get("acceptance_criteria"))
        self.untouched(before, after)
        self.assertEqual(after["board"]["revision"], before["board"]["revision"] + 1)
        self.assertEqual(after["history"][-1]["action"], "definition_proposal")
        self.assertEqual(body["card"]["definition"]["proposals"][0]["label"], "Unreviewed proposal")
        # The same proposal again writes nothing; a stale revision is refused as stale.
        replay = self.call("POST", "/api/tasks/5/definition/propose",
                           {"expected_revision": before["board"]["revision"], "acceptance_criteria": CRITERIA})
        self.assertEqual((replay[0], replay[1]["replayed"]), (200, True))
        self.assertEqual(self.ticket(5), after)
        stale = self.call("POST", "/api/tasks/5/definition/propose",
                          {"expected_revision": before["board"]["revision"], "acceptance_criteria": ["other criterion"]})
        self.assertEqual(stale[0], 409, stale[1])
        self.assertTrue(stale[1].get("stale"))

    def test_saving_a_proposal_saves_the_definition_only_and_never_starts(self):
        proposal = self.propose()[1]["proposal"]
        before = self.ticket(5)
        status, body = self.call("POST", "/api/tasks/5/definition/save",
                                 {"expected_revision": self.revision(), "proposal_id": proposal["id"]})
        self.assertEqual(status, 200, body)
        after = self.ticket(5)
        self.assertEqual(after["acceptance_criteria"], CRITERIA)
        self.assertEqual(after["scope"], before["scope"])  # only what was proposed changes
        provenance = after["definition_provenance"]
        self.assertEqual((provenance["origin"], provenance["reviewed"], provenance["proposal_id"],
                          provenance["edited"]), ("preparation", True, proposal["id"], False))
        self.assertEqual(after["definition_proposals"][0]["state"], "accepted")
        self.assertEqual(after["history"][-1]["action"], "definition_save")
        self.assertEqual(after["history"][-1]["changes"]["acceptance_criteria"]["to"], CRITERIA)
        self.assertEqual(after["history"][:len(before["history"])], before["history"])  # history preserved
        self.untouched(before, after)
        self.assertIn("Nothing was started or authorized", body["message"])
        # Only the explicit Start may launch, and it still checks the (now complete) definition.
        out = self.start()[1]
        self.assertEqual(out["outcome"], "dispatched", out)
        self.assertEqual(len(self.launches), 1)

    def test_an_edited_save_keeps_the_original_brief_and_marks_the_edit(self):
        proposal = self.propose()[1]["proposal"]
        status, body = self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.revision(), "proposal_id": proposal["id"],
            "scope": {"summary": "Add the widget, keyboard accessible"}, "acceptance_criteria": ["widget renders"]})
        self.assertEqual(status, 200, body)
        doc = self.ticket(5)
        self.assertEqual(doc["scope"]["summary"], "Add the widget, keyboard accessible")
        self.assertEqual(doc["definition_provenance"]["original_brief"], "Add the widget")
        self.assertTrue(doc["definition_provenance"]["edited"])
        self.assertTrue(doc["definition_proposals"][0]["review"]["edited"])

    def test_changed_definition_retires_adoption_without_losing_history_or_starting(self):
        adoption = {"kind": "recorded-implementation/v1", "run_id": "old-implementation"}
        ticket = self.ticket(5)
        ticket["execution_adoption"] = adoption
        self.write(ticket)
        before = self.ticket(5)
        status, body = self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.revision(), "acceptance_criteria": CRITERIA})
        self.assertEqual(status, 200, body)
        after = self.ticket(5)
        self.assertNotIn("execution_adoption", after)
        self.assertEqual(after["history"][-1]["retired_adoption"], adoption)
        self.untouched(before, after)

    def test_stale_or_reviewed_proposals_cannot_be_saved(self):
        first = self.propose()[1]["proposal"]
        # A human saves another definition directly: the earlier proposal no longer applies.
        self.assertEqual(self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.revision(), "acceptance_criteria": ["widget renders"]})[0], 200)
        view = self.board()[5]["definition"]["proposals"][0]
        self.assertEqual(view["state"], "stale")
        status, body = self.call("POST", "/api/tasks/5/definition/save",
                                 {"expected_revision": self.revision(), "proposal_id": first["id"]})
        self.assertEqual(status, 409, body)
        self.assertIn("since changed", body["error"])
        # A stale board revision is refused before anything is read into the save.
        status, body = self.call("POST", "/api/tasks/5/definition/save",
                                 {"expected_revision": self.revision() - 1, "acceptance_criteria": CRITERIA})
        self.assertEqual(status, 409, body)
        self.assertTrue(body.get("stale"))

    def test_reject_records_the_review_and_keeps_the_definition(self):
        proposal = self.propose()[1]["proposal"]
        before = self.ticket(5)
        status, body = self.call("POST", "/api/tasks/5/definition/reject", {
            "expected_revision": self.revision(), "proposal_id": proposal["id"], "note": "not what was agreed"})
        self.assertEqual(status, 200, body)
        after = self.ticket(5)
        self.assertEqual(after["definition_proposals"][0]["state"], "rejected")
        self.assertIsNone(after.get("acceptance_criteria"))
        self.assertEqual(after["history"][-1]["action"], "definition_review")
        self.untouched(before, after)
        again = self.call("POST", "/api/tasks/5/definition/reject",
                          {"expected_revision": self.revision(), "proposal_id": proposal["id"]})
        self.assertEqual(again[0], 409)

    def test_ordinary_board_edits_cannot_write_the_definition_record(self):
        for field in ("acceptance_criteria", "definition_proposals", "definition_provenance"):
            with self.subTest(field):
                status, body = self.call("PATCH", "/api/tasks/5", {"expected_revision": self.revision(),
                                                                   field: ["tests pass"]})
                self.assertEqual(status, 403, body)
        for path, extra in (("propose", {"authorization": {"granted": True}}), ("save", {"status": "READY"}),
                            ("save", {"request_id": "start-000000000001"})):
            with self.subTest(path=path, extra=extra):
                status, body = self.call("POST", f"/api/tasks/5/definition/{path}",
                                         {"expected_revision": self.revision(), "acceptance_criteria": CRITERIA,
                                          **extra})
                self.assertIn(status, (400, 403), body)
        self.assertIsNone(self.ticket(5).get("acceptance_criteria"))

    def test_no_save_while_a_workflow_is_claimed_or_after_done(self):
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        status, body = self.call("POST", "/api/tasks/5/definition/save",
                                 {"expected_revision": self.revision(), "acceptance_criteria": ["other criterion"]})
        self.assertEqual(status, 409, body)
        self.assertIn("claimed", body["error"])
        self.assertEqual(self.ticket(5)["acceptance_criteria"], todo_ticket()["acceptance_criteria"])

    def test_saving_after_an_approval_request_makes_that_approval_start_nothing(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        self.assertEqual(self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": self.revision(), "acceptance_criteria": ["a different criterion"]})[0], 200)
        status, body = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual(status, 409, body)  # the request no longer matches the task
        self.assertEqual(self.launches, [])


class Readiness(KickoffFixture):
    def readiness(self, task_id: int = 5) -> dict:
        status, body = self.call("GET", f"/api/tasks/{task_id}/readiness")
        self.assertEqual(status, 200, body)
        return body["readiness"]

    def states(self, report: dict) -> dict:
        return {check["id"]: check["state"] for check in report["checks"]}

    def test_pre_run_blocked_card_does_not_claim_a_managed_run_exists(self):
        ticket = todo_ticket(granted=False, board={"stage": "Blocked", "revision": 1})
        self.write(ticket)
        report = self.readiness()
        state = next(c for c in report["checks"] if c["id"] == "state")
        self.assertEqual(state["state"], "problem")
        self.assertIn("before managed execution", state["detail"])
        self.assertIn("move this pre-run task back to Next", state["remedy"])
        self.assertIn("reopen_pre_run", [action["id"] for action in report["actions"]])
        self.assertNotIn("review the managed run", state["detail"])
        self.assertFalse(report["ready"])
        self.assertEqual(self.launches, [])

    def test_first_run_setup_recovery_preserves_definition_and_offers_execution(self):
        self.configure({"execution": {"version": 1}}, validation=False)
        ticket = todo_ticket(granted=False, board={"stage": "Blocked", "revision": 1})
        self.write(ticket)
        initial = self.readiness()
        self.assertFalse(initial["ready"])
        self.assertEqual(self.states(initial)["configuration"], "ok")
        self.assertEqual(self.states(initial)["validation"], "problem")
        self.assertEqual(self.states(initial)["state"], "problem")
        self.assertEqual(self.launches, [])
        # A configured validation profile alone must not erase the explicit
        # Blocked state; an authorized user moves the unstarted task to Next.
        self.configure({"execution": {"version": 1}})
        self.assertFalse(self.readiness()["ready"])
        self.to_todo()
        recovered = self.readiness()
        self.assertTrue(recovered["ready"], recovered["problems"])
        self.assertEqual(self.ticket(5)["acceptance_criteria"], ticket["acceptance_criteria"])
        status, offer = self.start()
        self.assertEqual(status, 200, offer)
        self.assertEqual(offer["outcome"], "awaiting_approval", offer)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.dispatched, [])

    def test_a_complete_task_is_ready_and_authentication_stays_unknown(self):
        self.write(todo_ticket())
        before = self.ticket(5)
        report = self.readiness()
        self.assertTrue(report["ready"], report["problems"])
        self.assertFalse(report["grants_execution"])
        states = self.states(report)
        self.assertEqual(states["authentication"], "unknown")
        self.assertEqual((states["permissions:writer"], states["permissions:reviewer"]), ("ok", "ok"))
        self.assertEqual(report["settings"]["roles"]["writer"]["model"], "claude-opus-5-5")
        self.assertEqual(report["settings"]["roles"]["reviewer"]["effort"], "low")
        self.assertEqual(self.ticket(5), before)  # read-only
        self.assertEqual(self.launches, [])

    def test_missing_definition_config_model_permission_and_dependency_are_problems_with_remedies(self):
        cases = {
            "criteria": (lambda: self.write(todo_ticket(acceptance_criteria=[])), "definition", None),
            "validation": (lambda: self.configure({"execution": {"version": 1}}, validation=False),
                           "validation", "add execution.validation"),
            "model": (lambda: self.configure({"execution": {"version": 1, "defaults": False}}),
                      "configuration", "complete execution"),
            "reviewer permission": (lambda: self.configure({"execution": {"version": 1, "roles": {"reviewer": {
                "provider": "claude", "model": "claude-opus-5-5", "effort": "medium"}}}}),
                "permissions:reviewer", "codex reviewer"),
            "dependency": (lambda: setattr(te, "PROBE", problem_probe), "jsdom", "install jsdom"),
            "blocker": (lambda: self.write(todo_ticket(blocker={"reason": "wait", "human_action": "Decide"})),
                        "state", "resolve the blocker"),
        }
        for name, (arrange, check, remedy) in cases.items():
            with self.subTest(name):
                self.setUp()
                try:
                    self.write(todo_ticket())
                    arrange()
                    report = self.readiness()
                    self.assertFalse(report["ready"])
                    problem = next(c for c in report["checks"] if c["id"] == check)
                    self.assertEqual(problem["state"], "problem", problem)
                    if remedy:
                        self.assertIn(remedy, problem["remedy"])
                    # Start refuses the same problem; nothing is requested or launched.
                    out = self.start()[1]
                    self.assertIn(out["outcome"], ("missing_config", "awaiting_approval"), out)
                    self.assertNotEqual(out["outcome"], "dispatched")
                    self.assertEqual(self.launches, [])
                finally:
                    self.doCleanups()

    BROWSER_CRITERION = "clicking a queue filter in the browser preserves its selection across refresh"
    PROOF = "Browser.test_filter_survives_refresh"

    def evidence_profile(self, suite: dict, *, unattended: bool = True, jsdom: bool = True,
                         granted: bool = True) -> None:
        """A browser-behaviour criterion whose proof the validation profile binds (task_evidence.derive's input)."""
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_widget.py").write_text(
            'import unittest\n@unittest.skipUnless(JSDOM, "jsdom required")\nclass Browser(unittest.TestCase):\n'
            '    def test_queue_heading(self): pass\n')
        validation = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py", **suite}],
                      **({"jsdom_path": "/x"} if jsdom else {})}
        self.configure({"execution": {"version": 1, "validation": validation,
                                      **({"unattended": {}} if unattended else {})}})
        self.write(todo_ticket(acceptance_criteria=[self.BROWSER_CRITERION], granted=granted))

    def evidence(self, report: dict) -> dict:
        return next(c for c in report["checks"] if c["id"] == "evidence")

    def test_legacy_stock_wrapper_has_a_migration_action_and_custom_wrapper_stays_blocked(self):
        (self.repo / '.git').mkdir()
        check = {'argv': ['python3', '-B', '-m', 'unittest'], 'cwd': '.'}
        suite = project_setup.adapter_suite(check)
        path = self.repo / suite['directory'] / suite['pattern']
        path.parent.mkdir(parents=True)
        self.configure({'execution': {'version': 1, 'validation': {'test_suites': [suite]}}})
        self.write(todo_ticket())
        source = project_setup.adapter_source(check, append_focus=True)
        with mock.patch.object(te, 'PROBE', te.environment_probe):
            path.write_text(source)
            report = self.readiness()
            self.assertFalse(report['ready'])
            wrapper = next(c for c in report['checks'] if c['id'].startswith('suite:'))
            self.assertEqual(wrapper['action'], 'migrate_project_checks')
            self.assertIn('Companion Settings', wrapper['remedy'])
            action = next(a for a in report['actions'] if a['id'] == wrapper['action'])
            self.assertEqual((action['kind'], action['project_path']), ('configure_project', str(self.repo.resolve())))
            self.assertEqual(path.read_text(), source)
            path.write_text(source + '# custom change\n')
            report = self.readiness()
            wrapper = next(c for c in report['checks'] if c['id'].startswith('suite:'))
            self.assertEqual(wrapper['state'], 'problem')
            self.assertIn('trusted source', wrapper['remedy'])
            self.assertNotIn('migrate_project_checks', [a['id'] for a in report['actions']])
            self.assertEqual(self.launches, [])

    def test_data_layout_keeps_all_checks_and_prepares_without_browser_or_delivery(self):
        suites = [{'directory': 'tests', 'pattern': 'test_data.py'},
                  {'directory': 'tests', 'pattern': 'test_page.py', 'ui': True}]
        self.configure({'execution': {'version': 1, 'unattended': {}, 'validation': {'test_suites': suites}}})
        for criterion in ('Select filings stratified by source/servicer/year/layout.',
                          'Parse each fixed-width file layout and preserve source column widths.',
                          'Keep the new fixture layout compatible with historic XML.'):
            with self.subTest(criterion=criterion):
                self.write(todo_ticket(title='Freeze source semantics and independent validation corpus',
                                       scope={'summary': 'Freeze source filing semantics and fixtures.'},
                                       acceptance_criteria=[criterion], granted=False))
                before = self.ticket(5)
                self.assertFalse(te.ui_change(before))
                self.assertEqual(te.proportional_validation({'test_suites': suites}, before)['test_suites'], suites)
                report = self.readiness()
                self.assertTrue(report['ready'], report['problems'])
                self.assertEqual(self.evidence(report)['state'], 'ok')
                self.assertEqual(self.ticket(5), before)
        self.assertEqual(self.launches, [])

    def test_frontend_context_retains_browser_and_delivery_requirements(self):
        self.configure({'execution': {'version': 1, 'unattended': {}, 'validation': {
            'test_suites': [{'directory': 'tests', 'pattern': 'test_widget.py'}]}}})
        for title, criterion in (('Improve the dashboard layout', 'Cards fit the available width'),
                                 ('Improve the frontend', 'The layout stays readable'),
                                 ('Improve the queue', 'The panel fits at desktop and narrow widths')):
            with self.subTest(title=title, criterion=criterion):
                self.write(todo_ticket(title=title, scope={'summary': title}, acceptance_criteria=[criterion]))
                self.assertTrue(te.ui_change(self.ticket(5)))
                report = self.readiness()
                self.assertFalse(report['ready'])
                evidence = self.evidence(report)
                self.assertIn('has no jsdom_path', evidence['detail'])
                self.assertIn('no loopback local delivery URL', evidence['detail'])
        self.assertEqual(self.launches, [])

    def test_missing_verification_infrastructure_is_shown_before_execution_approval(self):
        # A binding to a test nobody declared the implementation creates is a broken profile, not future work.
        self.evidence_profile({"proves": {"AC1": [self.PROOF]}}, granted=False)
        report = self.readiness()
        self.assertFalse(report["ready"])
        check = self.evidence(report)
        self.assertEqual(check["state"], "problem")
        self.assertIn("missing verification infrastructure", check["detail"])
        self.assertIn(f"{self.PROOF}, which it does not define", check["detail"])
        self.assertIn("creates", check["detail"])
        self.assertIn("execution.validation", check["remedy"])
        self.assertIn("configure", [a["id"] for a in report["actions"]])
        # The approval being prepared shows the same gap before anyone approves it; nothing starts.
        offer = self.start()[1]["approval_request"]["execution_offer"]
        evidence = offer["validation"]["evidence"]
        self.assertTrue(any(f"{self.PROOF}, which it does not define" in g for g in evidence["infrastructure"]))
        self.assertEqual(evidence["implementation_tests"], [])
        self.assertEqual(self.launches, [])
        # Without collection by Harmony the gap does not stop a run, but it is still shown, never claimed as ok.
        self.evidence_profile({"proves": {"AC1": [self.PROOF]}}, unattended=False)
        self.assertEqual(self.evidence(self.readiness())["state"], "unknown")

    def test_a_proof_test_the_implementation_creates_is_shown_apart_from_missing_infrastructure(self):
        self.evidence_profile({"proves": {"AC1": [self.PROOF]}, "creates": [self.PROOF]}, granted=False)
        report = self.readiness()
        self.assertTrue(report["ready"], report["problems"])
        check = self.evidence(report)
        self.assertEqual(check["state"], "ok")
        self.assertIn("the approved implementation is to create", check["detail"])
        self.assertIn(f"AC1: {self.PROOF} (tests/test_widget.py)", check["detail"])
        self.assertIn("exist and pass before completion", check["detail"])
        offer = self.start()[1]["approval_request"]["execution_offer"]
        evidence = offer["validation"]["evidence"]
        self.assertEqual(evidence["infrastructure"], [])
        self.assertEqual(evidence["implementation_tests"], [{
            "criterion": "AC1", "text": self.BROWSER_CRITERION, "check": "tests/test_widget.py",
            "tests": [self.PROOF], "proof": "browser"}])
        self.assertEqual(self.launches, [])
        # A test the implementation creates never supplies missing infrastructure: both are named, apart.
        self.evidence_profile({"proves": {"AC1": [self.PROOF]}, "creates": [self.PROOF]}, jsdom=False)
        check = self.evidence(self.readiness())
        self.assertEqual(check["state"], "problem")
        self.assertIn("has no jsdom_path", check["detail"])
        self.assertIn("Not missing: proof tests the approved implementation is to create", check["detail"])
        # Declared proof is always collected by Harmony, so without unattended limits or a budget its gap still stops
        # the run rather than being shown as unenforced.
        self.evidence_profile({"proves": {"AC1": [self.PROOF]}, "creates": [self.PROOF]}, jsdom=False,
                              unattended=False)
        self.assertEqual(self.evidence(self.readiness())["state"], "problem")

    def test_readiness_reports_running_work_and_pending_proposals(self):
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        report = self.readiness()
        self.assertEqual(self.states(report)["activity"], "problem")
        self.write({**self.ticket(5), "definition_proposals": [{
            "id": "5-definition-1", "state": "unreviewed", "proposed": {"acceptance_criteria": ["other criterion"]},
            "base_definition_sha": store.definition_sha(self.ticket(5))}]})
        self.assertEqual(self.states(self.readiness())["proposals"], "unknown")


class Dispatch(KickoffFixture):
    def decide(self, request: dict):
        return self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})

    def test_the_offer_shows_validation_and_actual_permissions(self):
        self.write(todo_ticket(granted=False))
        offer = self.start()[1]["approval_request"]["execution_offer"]
        self.assertEqual(offer["validation"]["commands"],
                         ["python3 -B -m unittest discover -s tests -p test_widget.py"])
        self.assertIn("Codex permission profile", offer["permissions"]["reviewer"])
        self.assertIn("python3 -B -m unittest discover", offer["permissions"]["writer"])

    def test_a_validation_change_between_approval_and_dispatch_starts_nothing(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        self.configure({"execution": {"version": 1, "validation": {
            "test_suites": [{"directory": "tests", "pattern": "test_other.py"}]}}})
        body = self.decide(request)[1]
        self.assertEqual(body["kickoff"]["outcome"], "missing_config")
        self.assertEqual(self.launches, [])

    def test_a_dependency_lost_between_approval_and_dispatch_starts_nothing(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        te.PROBE = problem_probe  # restored by the fixture's patcher
        body = self.decide(request)[1]
        self.assertEqual(body["kickoff"]["outcome"], "missing_config")
        self.assertIn("jsdom", body["kickoff"]["message"])
        self.assertEqual(self.launches, [])

    def test_an_injected_server_probe_is_used(self):
        self.write(todo_ticket())
        self.httpd.readiness_probe = problem_probe
        self.addCleanup(lambda: setattr(self.httpd, "readiness_probe", None))
        out = self.start()[1]
        self.assertEqual(out["outcome"], "missing_config")
        self.assertFalse(self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]["ready"])


class Phases(WorkerFixture):
    def test_a_readiness_problem_between_phases_stops_before_the_next_provider_start(self):
        reply = default_reply()

        def writer_then_lose_dependency(n, spec):
            out = reply(n, spec)
            if n == 1:
                te.PROBE = problem_probe  # restored by the fixture's patcher
            return out
        state, calls = self.drive(writer_then_lose_dependency)
        self.assertEqual(state, "stopped")
        self.assertEqual([c["role"] for c in calls], ["writer"])
        active = self.ledger()["active"]
        self.assertEqual(active["state"], "stopped")
        self.assertIn("jsdom", active["reason"])


PRE89_CONFIG = {"execution": {"version": 1}}  # the settings a pre-Task89 claim was approved under: no validation


class LegacyClaims(WorkerFixture):
    """A claim made before readiness keeps its own contract; new claims carry an explicit, checked one."""

    def legacy_claim(self, **ticket_extra) -> dict:
        """A genuine pre-Task89 claim: old settings, the old digest formula, no `contract` key (as _claim wrote it)."""
        self.configure(PRE89_CONFIG, validation=False)
        self.write(todo_ticket(scope=SCOPE, **ticket_extra))
        ticket = self.ticket(5)
        settings, problems = te.effective_settings(self.httpd.execution_config(), ticket)
        self.assertEqual(problems, [])
        self.assertNotIn("validation", settings)
        digest = te.execution_digest(ticket, settings)
        pre89 = te._digest({"task_id": 5, "title": ticket["title"], "scope": ticket["scope"],
                            "acceptance_criteria": ticket["acceptance_criteria"], "workflow": settings["workflow"],
                            "correction_ceiling": settings["correction_ceiling"], "roles": settings["roles"]})
        self.assertEqual(digest, pre89)  # its approval digest is unchanged by Task89
        ledger_store = te.Ledger(self.workflow, 5)
        with ledger_store.locked():
            ledger = ledger_store.load()
            auth = te.authorization(ticket, ticket["board"]["revision"], digest, ledger)
            self.assertEqual(auth[0], "authorized_grant")
            active = te._claim(ledger, ticket, settings, digest, auth, "start-pre89", store.utc_now(), None)
            del active["contract"]  # pre-Task89 claims never recorded one
            ledger_store.write(ledger)
        self.fake_dispatch(self.board_obj(), 5, "5-w1")
        return active

    def test_a_pre89_claim_keeps_running_unchanged_after_validation_is_added_for_new_work(self):
        self.legacy_claim()
        self.configure({"execution": {"version": 1}})  # the coordinator adds execution.validation for new tasks
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        writer, reviewer = calls[0]["argv"], calls[1]["argv"]
        # Its original invocations: no added permissions, the read-only reviewer, the release guard kept.
        self.assertIn(str(te.recorder.RELEASE_SETTINGS), writer)
        self.assertNotIn("--allowedTools", writer)
        self.assertEqual(reviewer[reviewer.index("--sandbox") + 1], "read-only")
        self.assertFalse(any(a.startswith("default_permissions=") for a in reviewer))
        self.assertNotIn("Validation commands", calls[0]["prompt"])
        self.assertNotIn("In scope", calls[0]["prompt"])  # the prompt it was approved with
        self.assertNotIn("contract", self.ledger()["active"])

    def test_a_pre89_claim_keeps_its_original_guards(self):
        cases = {
            "changed criteria": lambda: self.write({**self.ticket(5), "acceptance_criteria": ["other"]}),
            "withdrawn grant": lambda: self.write({**self.ticket(5), "authorization": {"granted": False}}),
            "task validation override": lambda: self.write({**self.ticket(5), "execution_settings": {
                "validation": {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}}}),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.setUp()
                try:
                    self.legacy_claim()
                    mutate()
                    invoke, calls = self.genuine()
                    self.assertEqual(self.work(invoke), "stopped")
                    self.assertEqual(calls, [])
                finally:
                    self.doCleanups()

    def test_a_new_claim_records_the_contract_and_is_never_treated_as_legacy(self):
        self.claim()
        active = self.ledger()["active"]
        self.assertEqual(active["contract"], te.CLAIM_CONTRACT)
        # Validation missing from a contract claim's settings is a problem, not a sign of a legacy claim.
        ledger_store = te.Ledger(self.workflow, 5)
        with ledger_store.locked():
            ledger = ledger_store.load()
            del ledger["active"]["settings"]["validation"]
            ledger_store.write(ledger)
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "stopped")
        self.assertEqual(calls, [])
        self.assertIn("no validation profile", self.ledger()["active"]["reason"])

    def test_an_unsupported_contract_fails_closed(self):
        self.claim()
        ledger_store = te.Ledger(self.workflow, 5)
        with ledger_store.locked():
            ledger = ledger_store.load()
            ledger["active"]["contract"] = 99
            ledger_store.write(ledger)
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "stopped")
        self.assertEqual(calls, [])
        self.assertIn("execution contract 99", self.ledger()["active"]["reason"])


class GraphReadiness(KickoffFixture):
    """Readiness applies the same graph check as Start and dispatch, and never rewrites the graph."""

    def lay_out(self, ceiling: int = te.HISTORICAL_DEFAULT_CEILING) -> dict:
        return self.graph_store().create("5", correction_ceiling=ceiling, investigators=0, release=True)

    def step(self, node: str, outcome: str | None = None) -> None:
        gs = self.graph_store()
        gs.transition("5", "start", node, model="m")
        extra = {"evidence": [f"evidence/{node}.md"], "outcome": outcome} if outcome else {}
        gs.transition("5", "complete", node, run_ids=[f"5-manual-{node}"], **extra)

    def graph_check(self) -> tuple[dict, dict]:
        report = self.call("GET", "/api/tasks/5/readiness")[1]["readiness"]
        return report, next(c for c in report["checks"] if c["id"] == "graph")

    def test_a_task_without_a_graph_is_ready_and_none_is_created(self):
        self.write(todo_ticket())
        report, check = self.graph_check()
        self.assertEqual(check["state"], "ok")
        self.assertTrue(report["ready"], report["problems"])
        self.assertFalse((self.workflow / "graphs" / "5.json").exists())

    def test_graphs_dispatch_refuses_are_not_ready(self):
        def exhausted():
            self.configure({"execution": {"version": 1, "correction_ceiling": 1}})
            self.lay_out(ceiling=1)
            self.step("implement")
            self.step("review-1", "fail")
            self.step("correct-1")
            self.step("review-2", "fail")

        def blocked():
            self.lay_out()
            self.graph_store().transition("5", "block", "implement", reason="waiting on a human")

        def completed():
            self.lay_out()
            self.step("implement")
            self.step("review-1", "pass")
            self.step("release")

        cases = {
            "mismatched ceiling": (lambda: self.lay_out(ceiling=1), "allows 1 correction(s)"),
            "malformed": (lambda: (self.workflow / "graphs").mkdir(parents=True, exist_ok=True)
                          or (self.workflow / "graphs" / "5.json").write_text("{not json"), "does not validate"),
            "exhausted": (exhausted, "no correction left"),
            "blocked": (blocked, "blocked phases"),
            "completed": (completed, "already completed"),
        }
        for name, (arrange, why) in cases.items():
            with self.subTest(name):
                self.setUp()
                try:
                    self.write(todo_ticket())
                    arrange()
                    before = (self.workflow / "graphs" / "5.json").read_bytes()
                    report, check = self.graph_check()
                    self.assertEqual(check["state"], "problem", check)
                    self.assertIn(why, check["detail"])
                    self.assertFalse(report["ready"])
                    self.assertEqual((self.workflow / "graphs" / "5.json").read_bytes(), before)  # never mutated
                    # Start refuses the same graph for the same reason; nothing is requested or launched.
                    out = self.start()[1]
                    self.assertEqual(out["outcome"], "missing_config", out)
                    self.assertIn(why, out["message"])
                    self.assertEqual(self.launches, [])
                finally:
                    self.doCleanups()


class Service(KickoffFixture):
    """The service itself, as `nlh task prepare` calls it (no HTTP)."""

    def test_propose_save_reject_refuse_done_and_cancelled_tasks(self):
        for extra in ({"status": "DONE"}, {"lifecycle": {"cancellation": {"requested_at": "2026-01-01T00:00:00Z",
                                                                          "requested_by": "human"}}}):
            with self.subTest(extra=list(extra)):
                self.write(todo_ticket(acceptance_criteria=None, **extra))
                with self.assertRaises(store.StoreError) as caught:
                    task_readiness.propose(self.board_obj(), 5, definition={"acceptance_criteria": CRITERIA},
                                           expected_revision=1, actor="agent", now=store.utc_now(), via="test")
                self.assertEqual(caught.exception.code, 409)

    def test_a_proposal_equal_to_the_stored_definition_is_refused(self):
        self.write(todo_ticket())
        with self.assertRaises(store.StoreError):
            task_readiness.propose(self.board_obj(), 5, definition={"acceptance_criteria": ["widget renders",
                                                                                            "tests pass"]},
                                   expected_revision=1, actor="agent", now=store.utc_now(), via="test")

    def test_bookkeeping_does_not_stale_a_pending_execution_approval(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        revision = self.ticket(5)["board"]["revision"]
        task_readiness.propose(self.board_obj(), 5, definition={"acceptance_criteria": ["other criterion"]},
                               expected_revision=revision, actor="agent", now=store.utc_now(), via="test")
        status, body = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["kickoff"]["outcome"], "dispatched")


@unittest.skipUnless(ui.JSDOM, "jsdom required")
class PreparationPage(BoardFixture):
    page = ui.CompanionPage.page

    def scenario(self, *, criteria=None, proposals=(), ready=False, scope=None):
        definition = {"scope": scope or {"summary": "Add the widget"}, "acceptance_criteria": criteria,
                      "provenance": {"origin": "agent_intake", "by": "codex-intake", "at": "2026-10-01T00:00:00Z"},
                      "missing": [] if criteria else ["acceptance_criteria"], "complete": bool(criteria),
                      "proposals": list(proposals),
                      "next_step": None if criteria else "Not ready for Start: acceptance criteria missing."}
        card = dict(id=5, title="Fixture task", details="Add the widget", status="BACKLOG", approvals=[],
                    board=dict(stage="Next", revision=4), definition=definition)
        responses = ui.payloads([], [card])
        responses["/api/tasks/5/readiness"] = {"body": {"readiness": {
            "ready": ready, "checks": [
                {"id": "definition", "label": "scope and acceptance criteria", "state": "ok" if criteria else "problem",
                 "detail": "recorded" if criteria else "acceptance criteria missing", "remedy": "nlh task prepare"},
                {"id": "authentication", "label": "provider authentication", "state": "unknown",
                 "detail": "not probed", "remedy": "run `nlh doctor --check-auth`"}]}}}
        responses["/api/tasks/5/definition/save"] = {"body": {"message": "Definition saved. Nothing was started."}}
        responses["/api/tasks/5/definition/reject"] = {"body": {"message": "Proposal rejected."}}
        return responses

    def add_task_responses(self, stored=None) -> dict:
        definition = {"acceptance_criteria": stored, "missing": [] if stored else ["acceptance_criteria"]}
        card = dict(id=5, display="#5", title="Fixture task", status="BACKLOG", approvals=[],
                    board=dict(stage="Next", revision=1), definition=definition)
        responses = ui.payloads([], [])
        responses["/api/tasks"] = {"body": {"ok": True, "card": card, "allocated_id": 5}}
        responses["/api/tasks/5/definition/save"] = {"body": {"message": "Definition saved."}}
        return responses

    def test_add_task_saves_stated_criteria_through_the_bound_save_and_never_starts(self):
        # Agent intake supplies the existing card; human Prepare saves criteria.
        shots = self.page("#inspect/5", self.scenario(), [
            {"click": ".prep-open"}, {"type": "#prep-criteria-5", "text": "the CSV downloads\n\n  the export tests pass  "},
            {"click": ".prep-save"}, {"snapshot": "saved"}])
        requests = shots["saved"]["requests"]
        self.assertEqual([r["path"] for r in requests], ["/api/tasks/5/definition/save"])
        self.assertEqual(requests[0]["body"]["expected_revision"], 4)
        self.assertEqual(requests[0]["body"]["acceptance_criteria"], CRITERIA)
        self.assertIn("Nothing was started", shots["saved"]["inspect"])

    def test_add_task_without_criteria_or_with_the_same_copied_list_posts_only_create(self):
        for stored in (None, CRITERIA):
            with self.subTest(stored=stored):
                shots = self.page("#inspect/5", self.scenario(criteria=stored), [{"snapshot": "shown"}])
                self.assertEqual(shots["shown"]["requests"], [])
                self.assertIn("Preparation & readiness", shots["shown"]["inspect"])
                if stored:
                    for criterion in stored: self.assertIn(criterion, shots["shown"]["inspect"])
                else: self.assertIn("acceptance criteria missing", shots["shown"]["inspect"])

    def test_a_refused_criteria_save_keeps_the_card_and_says_what_to_do(self):
        responses = self.scenario()
        responses["/api/tasks/5/definition/save"] = {"status": 400, "body": {"error": "acceptance criteria repeats"}}
        shot = self.page("#inspect/5", responses, [{"click": ".prep-open"},
            {"type": "#prep-criteria-5", "text": "tests pass\ntests pass"}, {"click": ".prep-save"},
            {"snapshot": "saved"}])["saved"]
        self.assertIn("acceptance criteria repeats", shot["inspect"])
        self.assertIn("Task #5", shot["inspect"])
        self.assertEqual([r["path"] for r in shot["requests"]], ["/api/tasks/5/definition/save"])

    def test_missing_criteria_are_shown_with_readiness_and_no_start_is_sent(self):
        shot = self.page("#inspect/5", self.scenario(), [{"wait": 50}, {"snapshot": "open"}])["open"]
        self.assertIn("Preparation & readiness", shot["inspect"])
        self.assertIn("None recorded; nothing is invented.", shot["inspect"])
        self.assertIn("Stated at agent intake", shot["inspect"])
        self.assertIn("UNKNOWN · provider authentication", shot["inspect"])
        self.assertIn("Not ready for a paid run.", shot["inspect"])
        self.assertEqual(shot["requests"], [])

    def test_saving_a_proposal_posts_only_the_bound_save(self):
        proposal = {"id": "5-definition-1", "state": "unreviewed", "label": "Unreviewed proposal",
                    "proposed": {"acceptance_criteria": CRITERIA}, "proposed_by": "codex-intake",
                    "proposed_at": "2026-10-01T00:00:00Z"}
        shots = self.page("#inspect/5", self.scenario(proposals=[proposal]), [
            {"wait": 50}, {"click": ".prep-accept"}, {"wait": 50}, {"snapshot": "saved"}])
        self.assertEqual(shots["saved"]["requests"], [{"path": "/api/tasks/5/definition/save", "method": "POST",
                                                       "body": {"expected_revision": 4,
                                                                "proposal_id": "5-definition-1"}}])

    def test_editing_a_proposal_keeps_its_scope_boundaries_and_shows_them_first(self):
        stored = {"summary": "Add the widget", "in_scope": ["stored boundary"], "out_of_scope": ["stored exclusion"]}
        proposal = {"id": "5-definition-1", "state": "unreviewed", "label": "Unreviewed proposal",
                    "proposed": {"scope": SCOPE, "acceptance_criteria": CRITERIA}, "proposed_by": "codex-intake",
                    "proposed_at": "2026-10-01T00:00:00Z"}
        shots = self.page("#inspect/5", self.scenario(proposals=[proposal], scope=stored, criteria=["old"]), [
            {"wait": 50}, {"snapshot": "shown"}, {"click": ".prep-edit"}, {"wait": 50},
            {"type": "#prep-criteria-5", "text": "the CSV downloads\nthe export tests pass\nedited criterion"},
            {"click": ".prep-save"}, {"wait": 50}, {"snapshot": "saved"}])
        for boundary in ("CSV button", "PDF export"):  # visible before "Save as proposed"
            self.assertIn(boundary, shots["shown"]["inspect"])
        self.assertEqual(shots["shown"]["requests"], [])
        requests = shots["saved"]["requests"]
        self.assertEqual([r["path"] for r in requests], ["/api/tasks/5/definition/save"])  # no Start, no grant
        self.assertEqual(requests[0]["body"], {
            "expected_revision": 4, "proposal_id": "5-definition-1", "scope": SCOPE,
            "acceptance_criteria": ["the CSV downloads", "the export tests pass", "edited criterion"]})

    def test_a_typed_definition_is_saved_with_the_revision_and_never_starts(self):
        shots = self.page("#inspect/5", self.scenario(), [
            {"wait": 50}, {"click": ".prep-open"}, {"wait": 50},
            {"type": "#prep-criteria-5", "text": "the widget renders\ntests pass"},
            {"click": ".prep-save"}, {"wait": 50}, {"snapshot": "saved"}])
        requests = shots["saved"]["requests"]
        self.assertEqual([r["path"] for r in requests], ["/api/tasks/5/definition/save"])
        body = requests[0]["body"]
        self.assertEqual((body["expected_revision"], body["acceptance_criteria"]),
                         (4, ["the widget renders", "tests pass"]))
        self.assertEqual(body["scope"]["summary"], "Add the widget")


if __name__ == "__main__":
    unittest.main()

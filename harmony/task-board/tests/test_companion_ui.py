#!/usr/bin/env python3
"""Companion page behaviour: the served index.html + app.js run in jsdom.

The overview (two weekly allowance cards, the current task, its confirmed
active runs and compact usage rows; no chart) and the
secondary Inspect Task view are checked as rendered DOM, against canned
payloads for selection edge cases and the real server's payloads for Inspect.
Skipped when node or jsdom is unavailable; point HARMONY_JSDOM_PATH (or
NODE_PATH) at a node_modules directory that contains jsdom.

    HARMONY_JSDOM_PATH=/path/to/node_modules python3 -B -m unittest discover -s tests -p 'test_*.py'
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_board_observability import BoardFixture, add_running_review, rec, server

STATUSLINE = Path(__file__).resolve().parents[2] / "direct-workflow" / "statusline.py"

HARNESS = Path(__file__).with_name("dom_harness.js")
NODE_PATH = os.environ.get("HARMONY_JSDOM_PATH") or os.environ.get("NODE_PATH", "")


def jsdom_available() -> bool:
    if not shutil.which("node"):
        return False
    probe = subprocess.run(["node", "-e", "require('jsdom')"], capture_output=True,
                           env={**os.environ, "NODE_PATH": NODE_PATH})
    return probe.returncode == 0


JSDOM = jsdom_available()
T = "2026-10-08T20:{:02d}:{:02d}Z".format


def telemetry(*, ctx=None, window=None, percent=None, model=None, cum=None, provisional=None, scope=None,
              series=(), measured=None, phase=None, seen=()) -> dict:
    cumulative = {"processed_input": None, "output": None, "provisional": provisional, "basis": "fixture"}
    cumulative.update(cum or {})
    if scope:
        cumulative["scope_unverified"] = scope
    return {"context": {"tokens": ctx, "window": window, "percent": percent, "model": model, "basis": "fixture"},
            "cumulative": cumulative, "series": list(series), "last_measured_at": measured,
            "measured_at_basis": "provider event timestamp", "last_event_at": measured, "phase": phase,
            "events": 3, "models_seen": list(seen)}


def live(run_id, provider, role, started, *, state="running", model=None, tele=None, elapsed=None,
         active=False) -> dict:
    labels = {"writer": "Implementer", "correction": "Correction", "planner": "Planner", "reviewer": "Reviewer"}
    return {"run_id": run_id, "task_id": run_id.split("-")[0], "role": role, "role_label": labels[role],
            "provider": provider, "model_requested": model, "models_seen": (tele or {}).get("models_seen", []),
            "started_at": started, "state": state, "state_basis": "fixture", "elapsed_ms": elapsed,
            "active": {"confirmed": active, "basis": "fixture"}, "telemetry": tele or telemetry(),
            "activity": {"state": "fresh" if active and state == "running" else "absent",
                         "value": tele or telemetry()}}


def group(provider, model, role, tokens, *, name=None, source="reported", share=None, total=None) -> dict:
    labels = {"writer": "Implementer", "correction": "Correction", "planner": "Planner", "reviewer": "Reviewer"}
    return {"provider": provider, "model": model, "model_name": name, "model_source": source, "role": role,
            "role_label": labels[role], "runs": ["r"], "reasoning_output": None, "input_total": None,
            "tokens": dict(zip(("uncached_input", "cache_creation_input", "cached_input", "output"), tokens)),
            "cached_share": share, "total": total}


def done(run_id, provider, role, started, *, model=None, reported=None, tokens=(None, None, None, None),
         outcome="success") -> dict:
    labels = {"writer": "Implementer", "correction": "Correction", "planner": "Planner", "reviewer": "Reviewer"}
    return {"run_id": run_id, "role": role, "role_label": labels[role], "provider": provider, "model": model,
            "model_reported": reported, "started_at": started, "duration_ms": {"value": 1000},
            "tokens": dict(zip(("uncached_input", "cache_creation_input", "cached_input", "output"), tokens)),
            "outcome_cli": outcome, "outcome_review": None}


def view(task_id, *, live_runs=(), runs=(), tele=None, phases=None, title=None, status=None, groups=()) -> dict:
    return {"task_id": task_id, "title": title, "status": status, "live": list(live_runs), "phases": phases,
            "telemetry": tele or {},
            "summary": {"run_count": len(runs), "runs": list(runs), "unknowns": [],
                        "tokens": {"processed_input": None, "output": None}, "duration_ms": {"value": None},
                        "attribution": {"by_provider_model": [], "by_role": [], "basis": "",
                                        "by_provider_model_role": list(groups)}}}


def card(task_id, stage, status="IMPLEMENTING", title=None) -> dict:
    return {"id": task_id, "display": f"#{task_id}", "title": title or f"Card {task_id}", "ticket_title": "t",
            "status": status, "observability": None,
            **({"closure": {"kind": "codex", "at": T(55, 0)}} if status == "DONE" else {}),
            "board": {"stage": stage, "verification": "unknown", "next_action": "unknown", "owner": "unknown",
                      "gate": "unknown", "links": [], "linked_defects": [], "revision": 0}}


SETUP_CHECKS = ("codex", "claude", "codex_connection", "harmony_setup_skill")


def setup_body(missing=(), auth=None, detail="diagnostic", **fields) -> dict:
    """A simulated /api/setup payload. Sign-in defaults to not_checked, as the real API reports."""
    checks = [{"id": name, "ok": name not in missing, "detail": f"{detail} {name}"} for name in SETUP_CHECKS]
    checks[-1]["update_available"] = False
    authentication = {provider: {"state": (auth or {}).get(provider, "not_checked"), "detail": "simulated fixture"}
                      for provider in ("codex", "claude")}
    return {"ready": not missing, "readiness_scope": "local_setup", "dismissed": False, "checks": checks,
            "authentication": authentication, "setup_status": "prerequisites_ready" if not missing else "prerequisites_missing",
            "workflow": {"verified": False, "task_id": None, "verified_at": None}, **fields}


def payloads(views, cards, quota=None) -> dict:
    return {"/api/quota": {"body": {"ok": True, "providers": quota or {}}},"/api/observability": {"body": {"ok": True, "available": True, "generated_at": T(59, 0),
                                            "runs_dir": "/tmp/runs", "tasks": views}},
            "/api/board": {"body": {"cards": cards, "intake_available": False,
                                    "counts": {s: 0 for s in ("Next", "In Progress", "Blocked", "Done")}}}}


@unittest.skipUnless(JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class CompanionPage(BoardFixture):
    def setUp(self) -> None:
        super().setUp()
        add_running_review(self)

    def real_payloads(self) -> dict:
        return {"/api/observability": {"body": json.loads(self.request("GET", "/api/observability")[1])},
                "/api/board": {"body": json.loads(self.request("GET", "/api/board")[1])}}

    def test_continue_investigates_without_opening_a_form(self):
        task = card(5, "Blocked")
        task["outcome"] = {
            "workflow_id": "5-w1", "state": "stopped", "summary": "Stopped before review",
            "why": "The approved disposable fixture needs repair.",
            "findings": {"state": "none", "outstanding": [], "earlier": []},
            "validation": {"state": "failed", "text": "Fixture not ready", "checks": []},
            "remaining": [], "recommended": "Repair the fixture.", "evidence": [],
            "offer": {"state": "environment_recovery", "workflow_id": "5-w1",
                      "binding": "current-stop", "expected_revision": 12},
        }
        responses = payloads([], [task])
        responses["/api/board/5"] = {"body": {"card": task}}
        responses["/api/board"]["body"]["queue"] = {
            "available": True, "entries": [], "state": "paused", "serial_run": "running", "revision": 2,
            "paused": {"task_id": 5, "kind": "serial_failure", "reason": "Fixture not ready",
                       "environment_recovery": True, "decisions": ["continue", "skip", "stop"]},
        }
        route = "/api/queue/decide"
        responses[route + ":POST"] = {"body": {"recovery": {"dispatch": False, "outcome": "held"},
                                                 "message": "Harmony reran the fixture check."}}
        shots = self.page("#kanban", responses, [
            {"snapshot": "queue"},
            {"click": "#exec-queue-continue"},
            {"snapshot": "checked"},
        ])
        self.assertIn("Continue", shots["queue"]["queue"]["decisions"])
        self.assertEqual(shots["checked"]["requests"], [{
            "path": route, "method": "POST",
            "body": {"expected_revision": 2, "task_id": 5, "decision": "continue"},
        }])

    def test_project_filter_groups_existing_cards_from_origin_and_run_records(self):
        project = self.tmp.resolve() / "Legacy Project"
        for task_id, summary in ((1, f'Origin "{project}". Existing task.'), (2, "Origin Other. Follow-up.")):
            path = self.workflow / "tickets" / f"{task_id}.json"
            ticket = json.loads(path.read_text())
            ticket["scope"] = {"summary": summary}
            path.write_text(json.dumps(ticket))
        other = self.tmp.resolve() / "Other"
        run = self.runs / "4-writer.json"
        record = json.loads(run.read_text())
        record["origin_project"] = str(other)
        run.write_text(json.dumps(record))

        responses = self.real_payloads()
        shots = self.page("#kanban", responses, [
            {"snapshot": "all"},
            {"select": "#task-project", "value": str(project)}, {"snapshot": "legacy"},
            {"select": "#task-project", "value": str(other)}, {"snapshot": "other"},
            {"select": "#task-project", "value": "unassigned"}, {"snapshot": "unassigned"},
        ])
        for name, ids in (("all", {"1", "2", "3", "4"}), ("legacy", {"1"}),
                          ("other", {"2", "4"}), ("unassigned", {"3"})):
            self.assertEqual(set(shots[name]["kanban"]["lanes"]), ids)
        scoped = json.loads(self.request("GET", "/api/board/2")[1])
        self.assertEqual(scoped["card"]["project_path"], str(other))
        responses["/api/board/2"] = {"body": scoped}
        inspect = self.page("#inspect/2", responses, [{"snapshot": "task"}])
        self.assertIn("Project · Other", inspect["task"]["inspect"])

    def test_queue_and_lanes_share_project_selection_and_preserve_serial_order(self):
        tasks = [dict(card(i, "Next"), project_path="/repos/" + project)
                 for i, project in [(1, "A"), (2, "B"), (3, "A")]]
        responses = payloads([], tasks)
        responses["/api/board"]["body"]["queue"] = {
            "available": True, "state": "paused", "serial_run": "running",
            "paused": {"task_id": 1, "kind": "serial_failure", "title": "First",
                       "reason": "Decision needed", "decisions": ["continue", "skip", "stop"]},
            "entries": [{"task_id": i, "title": str(i), "position": i, "eligible": True} for i in [2, 3]],
        }
        shots = self.page("#kanban", responses, [
            {"select": "#task-project", "value": "/repos/B"},
            {"eval": """const q = document.querySelector('#exec-queue');
                if (!(document.querySelector('#project-filter').compareDocumentPosition(q) & 4)
                    || q.querySelector('#exec-queue-count').textContent !== '1'
                    || q.querySelector('.exec-queue-pos').textContent !== '2'
                    || q.querySelector('.queue-up,.queue-down')
                    || !q.querySelector('#exec-queue-checkpoints').closest('[hidden]'))
                    throw Error('Project scope or serial position is incorrect');"""},
            {"snapshot": "b"}, {"select": "#task-project", "value": "/repos/A"},
            {"snapshot": "a"}, {"select": "#task-project", "value": ""}, {"snapshot": "all"},
        ])
        self.assertEqual(set(shots["b"]["kanban"]["lanes"]), {"2"})
        self.assertIsNone(shots["b"]["queue"]["paused"])
        self.assertEqual([item["id"] for item in shots["b"]["queue"]["items"]], ["2"])
        self.assertIn("#1", shots["a"]["queue"]["paused"])
        self.assertEqual(shots["a"]["queue"]["decisions"], ["Continue"])
        self.assertEqual([item["id"] for item in shots["all"]["queue"]["items"]], ["2", "3"])
        self.assertEqual(shots["all"]["requests"], [])

    def test_project_row_shows_scoped_run_and_recent_completion(self):
        running = dict(card(2, "In Progress"), project_path="/repos/Alpha",
                       execution={"active": True, "state": "running", "label": "Running", "workflow_id": "w-2",
                                  "recorder_activity": [{"run_id": "w-2-review", "role": "reviewer", "state": "running", "telemetry_state": {"state": "fresh"}}]})
        completed = dict(card(3, "Done", "DONE"), project_path="/repos/Beta",
                         closure={"kind": "codex", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        idle = dict(card(4, "Next"), project_path="/repos/Gamma")
        responses = payloads([], [running, completed, idle])
        shots = self.page("#kanban", responses, [
            {"snapshot": "all"},
            {"select": "#task-project", "value": "/repos/Beta"}, {"snapshot": "completed"},
            {"select": "#task-project", "value": "/repos/Gamma"}, {"snapshot": "idle"},
        ])
        self.assertEqual(shots["all"]["kanban"]["projectUpdate"], {"text": "Alpha · #2 · Reviewing", "href": "#inspect/2"})
        self.assertEqual(shots["completed"]["kanban"]["projectUpdate"], {"text": "#3 · Completed", "href": "#inspect/3"})
        self.assertEqual(shots["idle"]["kanban"]["projectUpdate"], {"text": "No active runs", "href": None})

    def test_mcp_status_is_independent_of_auto_refresh_and_run_state(self):
        responses = payloads([], [])
        responses["/api/mcp-status"] = {"body": {"state": "unverified", "clients": 0}}
        shots = self.page("#kanban", responses, [
            {"snapshot": "unverified"},
            {"respond": "/api/mcp-status", "with": {"body": {"state": "connected", "clients": 1}}},
            {"eval": "__tick(3000)"}, {"snapshot": "connected"},
            {"respond": "/api/mcp-status", "with": {"body": {"state": "disconnected", "clients": 0}}},
            {"eval": "__tick(3000)"}, {"snapshot": "disconnected"},
            {"respond": "/api/mcp-status", "with": {"fail": True}},
            {"eval": "__tick(3000)"}, {"snapshot": "unavailable"},
            {"respond": "/api/mcp-status", "with": {"body": {"state": "connected", "clients": 2}}},
            {"eval": "__tick(3000)"}, {"snapshot": "reconnected"},
        ], fake_timers=True)
        self.assertEqual(shots["unverified"]["mcpState"]["text"], "MCP not verified")
        self.assertIsNone(shots["connected"]["autoRefresh"])  # routine polling has no permanent label
        self.assertEqual(shots["connected"]["mcpState"]["text"], "MCP connected")
        self.assertEqual(shots["connected"]["runState"]["state"], "unknown")
        self.assertEqual(shots["disconnected"]["mcpState"]["text"], "MCP disconnected")
        self.assertEqual(shots["unavailable"]["mcpState"]["state"], "unknown")
        self.assertEqual(shots["unavailable"]["mcpState"]["text"], "MCP status unavailable")
        self.assertIn("2 coding agent", shots["reconnected"]["mcpState"]["title"])

    def test_tour_offered_only_after_verified_setup_and_respects_saved_choice(self):
        for setup, saved, expected in [
            ({"ready": True, "dismissed": True}, "not_started", False),
            ({"ready": True, "dismissed": True, "setup_status": "workflow_verified", "workflow": {"verified": False}}, "not_started", False),
            ({"ready": True, "dismissed": True, "setup_status": "workflow_verified", "workflow": {"verified": True}}, "not_started", True),
            ({"ready": True, "dismissed": True, "setup_status": "workflow_verified", "workflow": {"verified": True}}, "skipped", False),
            ({"ready": True, "dismissed": True, "setup_status": "workflow_verified", "workflow": {"verified": True}}, "completed", False),
        ]:
            with self.subTest(saved=saved, setup=setup):
                responses = payloads([], [])
                responses["/api/setup"] = {"body": setup}
                responses["/api/tour"] = {"body": {"status": saved}}
                shot = self.page("", responses, [{"snapshot": "s"}])["s"]
                self.assertEqual(shot["tour"]["offer"], expected)
                self.assertFalse(shot["tour"]["open"])
                self.assertEqual(shot["requests"], [])

    def test_verified_setup_dialog_offers_tour_without_modifying_setup_state(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": {"ready": True, "dismissed": False,
            "setup_status": "workflow_verified", "workflow": {"verified": True}}}
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        shots = self.page("", responses, [
            {"snapshot": "setup"}, {"click": "#setup-tour-start"}, {"snapshot": "tour"},
            {"key": "Escape"}, {"snapshot": "closed"},
        ])
        self.assertTrue(shots["setup"]["setup"]["open"])
        self.assertTrue(shots["tour"]["tour"]["open"])
        self.assertFalse(shots["tour"]["setup"]["open"])
        self.assertEqual(shots["closed"]["focus"]["id"], "tour-open")
        self.assertEqual(shots["closed"]["requests"], [{"path": "/api/tour", "method": "POST", "body": {"status": "skipped"}}])

    def test_tour_five_manual_steps_keyboard_finish_and_replay(self):
        responses = payloads([], [])
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "completed"}}
        responses["/api/setup?check_auth=1"] = {"body": setup_body(auth={"codex": "authenticated"})}
        shots = self.page("#inspect/1", responses, [
            {"click": "#tour-open"}, {"snapshot": "first"},
            {"key": "ArrowRight"}, {"snapshot": "tasks"},
            {"click": "#tour-next"}, {"snapshot": "obs"},
            {"click": "#tour-back"}, {"snapshot": "back"},
            {"click": "#tour-next"}, {"click": "#tour-next"}, {"snapshot": "entry"},
            {"click": "#tour-next"}, {"snapshot": "inspect"},
            {"click": "#tour-finish"}, {"snapshot": "finished"},
            {"click": "#tour-open"}, {"snapshot": "replay"},
        ], fake_timers=True)
        self.assertEqual([shots[k]["tour"]["title"] for k in ("first", "tasks", "obs", "entry", "inspect")],
                         ["Better Together", "Tasks", "Observability", "Inspect", "Engineering Execution Report"])
        self.assertTrue(shots["first"]["tour"]["backDisabled"])
        self.assertTrue(shots["first"]["tour"]["diagram"])
        self.assertFalse(shots["first"]["tour"]["screenshot"])
        self.assertEqual(shots["first"]["tour"]["image"], "/tour-workflow.png")
        self.assertEqual(shots["first"]["tour"]["nodes"], [])
        self.assertTrue(shots["tasks"]["tour"]["demo"])
        self.assertEqual(shots["tasks"]["tour"]["demoStages"], ["To Do", "In Progress", "Blocked", "Done"])
        self.assertTrue(shots["tasks"]["tour"]["demoSafe"])
        self.assertFalse(shots["obs"]["tour"]["demo"])
        self.assertFalse(shots["finished"]["tour"]["demoActive"])
        for step in ("first", "tasks", "obs", "inspect"):
            self.assertFalse(shots[step]["tour"]["highlight"])
        for step in ("tasks", "obs", "inspect"):
            self.assertFalse(shots[step]["tour"]["diagram"])
            self.assertFalse(shots[step]["tour"]["screenshot"])
            self.assertTrue(shots[step]["tour"]["contextual"])
        self.assertEqual(shots["back"]["tour"]["title"], "Tasks")
        self.assertEqual(shots["inspect"]["tour"]["dots"], 5)
        self.assertEqual(shots["inspect"]["tour"]["current"], "5: Engineering Execution Report")
        self.assertTrue(shots["entry"]["tour"]["next"])
        self.assertFalse(shots["entry"]["tour"]["finish"])
        self.assertFalse(shots["inspect"]["tour"]["next"])
        self.assertTrue(shots["inspect"]["tour"]["finish"])
        self.assertIn("adapted from a completed run", shots["inspect"]["tour"]["copy"])
        for step in ("first", "tasks", "obs", "inspect"):
            self.assertNotIn("#66", shots[step]["tour"]["copy"])
        self.assertFalse(shots["finished"]["tour"]["open"])
        self.assertEqual(shots["finished"]["focus"]["id"], "tab-kanban")
        self.assertEqual(shots["replay"]["tour"]["title"], "Better Together")
        self.assertEqual(shots["replay"]["hash"], "#kanban")
        self.assertEqual(shots["finished"]["requests"], [{"path": "/api/tour", "method": "POST", "body": {"status": "completed"}}])

    def test_tour_example_is_identical_with_empty_or_populated_history(self):
        signatures = []
        for responses in (payloads([], []), self.real_payloads()):
            responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
            shots = self.page("#observability", responses, [
                {"snapshot": "before"}, {"click": "#tour-open"},
                {"click": "#tour-next"}, {"click": "#tour-demo-controls button:nth-child(4)"}, {"snapshot": "tasks"},
                {"click": "#tour-next"}, {"snapshot": "usage"},
                {"click": "#tour-next"}, {"snapshot": "entry"},
                {"click": "#tour-next"},
                {"eval": "if(!document.querySelector('#tour-example-report .execution-entry[data-run-id=example-plan]')) throw Error('example run missing'); if(!document.querySelector('#tour-example-report').textContent.includes('713,357')) throw Error('example usage missing');"},
                {"snapshot": "report"}, {"click": "#tour-close"}, {"snapshot": "exit"}])
            self.assertEqual(shots["tasks"]["tour"]["sample"]["stage"], "Done")
            self.assertTrue(shots["tasks"]["tour"]["demoSafe"])
            self.assertIsNone(shots["entry"]["tour"]["targetHref"])
            self.assertEqual(shots["report"]["hash"], "#observability")
            self.assertEqual(shots["exit"]["current"], shots["before"]["current"])
            self.assertFalse(any(p.startswith("/api/inspect/") for p in shots["report"]["fetches"]))
            self.assertEqual(shots["report"]["fetches"].get("/api/observability"), 1)
            signatures.append(shots["report"]["tour"]["copy"])
        self.assertEqual(signatures[0], signatures[1])

    def test_sample_board_dismissal_restores_live_board_without_writes(self):
        responses = payloads([], [card(12, "Done", "DONE", "Real task stays intact")])
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        shots = self.page("#kanban", responses, [
            {"snapshot": "before"}, {"click": "#tour-open"}, {"click": "#tour-next"},
            {"snapshot": "demo"}, {"eval": "for(let i=0;i<5;i++) __tick(3000)"}, {"snapshot": "refresh"},
            {"click": "#tour-close"}, {"snapshot": "closed"},
        ], fake_timers=True)
        self.assertTrue(shots["demo"]["tour"]["demoActive"])
        self.assertTrue(shots["refresh"]["tour"]["demo"])
        self.assertFalse(shots["closed"]["tour"]["demoActive"])
        self.assertFalse(shots["closed"]["tour"]["demo"])
        self.assertTrue(shots["closed"]["tour"]["demoSafe"])
        self.assertEqual(shots["closed"]["requests"], [{"path": "/api/tour", "method": "POST", "body": {"status": "skipped"}}])
        self.assertEqual(shots["closed"]["hash"], "#kanban")
        self.assertEqual(shots["before"]["tour"]["liveTitles"], ["Real task stays intact"])
        self.assertEqual(shots["before"]["tour"]["liveTitles"], shots["demo"]["tour"]["liveTitles"])
        self.assertEqual(shots["before"]["tour"]["liveTitles"], shots["closed"]["tour"]["liveTitles"])

    def test_demo_uses_one_consistent_card_without_real_controls_or_history(self):
        responses = payloads([], [card(12, "Done", "DONE", "Real task stays intact")])
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        shots = self.page("#kanban", responses, [
            {"click": "#tour-open"}, {"click": "#tour-next"}, {"click": "#tour-demo-controls button:nth-child(4)"}, {"snapshot": "sample"},
            {"eval": "if(document.querySelectorAll('#tour-demo .card').length!==1) throw Error('multiple examples'); document.querySelectorAll('#tour-demo button').forEach(b=>b.click());"},
            {"snapshot": "safe"}, {"click": "#tour-close"}, {"snapshot": "exit"}])
        self.assertEqual(shots["sample"]["tour"]["sample"]["stage"], "Done")
        self.assertIn("Completed by Codex", shots["sample"]["tour"]["sample"]["flags"])
        self.assertTrue(shots["sample"]["tour"]["demoSafe"])
        self.assertEqual(shots["safe"]["requests"], [])
        self.assertEqual(shots["safe"]["confirms"], [])
        self.assertEqual(shots["exit"]["tour"]["liveTitles"], ["Real task stays intact"])

    def test_every_tour_exit_clears_samples_and_returns_real_observability(self):
        for exit_kind in ("skip", "finish", "escape", "close", "native"):
            with self.subTest(exit=exit_kind):
                responses = payloads([], [card(12, "Done", "DONE", "Real task")])
                responses["/api/tour"] = {"body": {"status": "not_started"}}
                saved = "completed" if exit_kind == "finish" else "skipped"
                responses["/api/tour:POST"] = {"body": {"status": saved}}
                steps = [{"click": "#tour-open"}, {"click": "#tour-next"}]
                if exit_kind == "finish":
                    steps += [{"click": "#tour-next"}] * 3
                steps += [{"key": "Escape"}] if exit_kind == "escape" else ([{"eval": "document.querySelector('#product-tour').close()"}] if exit_kind == "native" else [{"click": "#tour-" + ("close" if exit_kind == "skip" else exit_kind)}])
                steps += [{"snapshot": "exit"}, {"eval": "__tick(3000)"}, {"snapshot": "later"}, {"click": "#tour-open"}, {"snapshot": "replay"}]
                shots = self.page("#inspect/12", responses, steps, fake_timers=True)
                for key in ("exit", "later"):
                    shot = shots[key]
                    self.assertEqual(shot["hash"], "#inspect/12")
                    self.assertFalse(shot["visible"]["observability"])
                    self.assertTrue(shot["visible"]["inspect"])
                    self.assertFalse(shot["tour"]["open"])
                    self.assertFalse(shot["tour"]["demoActive"])
                    self.assertIsNone(shot["tour"]["sample"])
                    self.assertIsNone(shot["tour"]["target"])
                self.assertEqual(shots["exit"]["requests"], [{"path": "/api/tour", "method": "POST", "body": {"status": saved}}])
                self.assertEqual(shots["replay"]["tour"]["title"], "Better Together")

    def test_tour_report_explains_evidence_without_phase_or_details_substeps(self):
        responses = self.real_payloads()
        report = json.loads(self.request("GET", "/api/inspect/1")[1])
        report["report"]["runs"][0]["narrative"] = {"text": "Recorded implementation result."}
        responses["/api/inspect/1"] = {"body": report}
        responses["/api/tour:POST"] = {"body": {"status": "completed"}}
        steps = [{"click": "#tour-open"}] + [{"click": "#tour-next"} for _ in range(4)]
        steps += [{"snapshot": "report"}, {"click": "#tour-back"}, {"snapshot": "back"},
                  {"click": "#tour-next"}, {"click": "#tour-finish"}, {"snapshot": "exit"},
                  {"click": "#tab-kanban"}, {"click": ".card[data-id='1'] .inspect"},
                  {"open": ".execution-supporting"}, {"snapshot": "details"}]
        shots = self.page("#observability", responses, steps)
        guide = shots["report"]["tour"]
        for phrase in ("execution history", "results", "verification evidence", "usage", "timing", "ZIP"):
            self.assertIn(phrase, guide["copy"])
        self.assertEqual(guide["runGuide"]["stages"], [])
        self.assertFalse(guide["runGuide"]["disclosure"])
        self.assertFalse(guide["next"])
        self.assertTrue(guide["finish"])
        self.assertEqual(shots["back"]["tour"]["title"], "Inspect")
        self.assertFalse(shots["exit"]["tour"]["open"])
        self.assertTrue(any(shots["details"]["reportDetails"].values()))
        self.assertIn("Run details", shots["details"]["inspect"])
        self.assertNotIn("Download HTML", shots["details"]["inspect"])
        self.assertIn("Download logs", shots["details"]["inspect"])

    def test_tour_does_not_scan_reports_to_enter_observability(self):
        responses = payloads([view(str(i), runs=[done(f"{i}-writer", "codex", "writer", T(i, 0))])
                              for i in (2, 9)], [card(2, "Done", "DONE"), card(9, "Done", "DONE")])
        shots = self.page("#observability", responses, [{"click": "#tour-open"}]
            + [{"click": "#tour-next"} for _ in range(3)] + [{"snapshot": "entry"}])
        self.assertIsNone(shots["entry"]["tour"]["targetHref"])
        self.assertFalse(any(path.startswith("/api/inspect/") for path in shots["entry"]["fetches"]))
        # Initial page and one tour view load; the Inspect entry step does not repeat it.
        self.assertEqual(shots["entry"]["fetches"]["/api/observability"], 1)  # initial page only

    def test_tour_tab_focus_wraps_forward_and_backward(self):
        responses = payloads([], [])
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        shots = self.page("", responses, [
            {"click": "#tour-open"},
            {"eval": "document.querySelector('#tour-next').focus()"},
            {"key": "Tab"}, {"snapshot": "first"},
            {"eval": "document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Tab', shiftKey:true, bubbles:true}))"},
            {"snapshot": "last"},
        ])
        self.assertEqual(shots["first"]["focus"]["id"], "tour-close")
        self.assertEqual(shots["last"]["focus"]["id"], "tour-next")

    def test_tour_restores_the_clicked_opener_even_without_pointer_focus(self):
        responses = self.real_payloads()
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        shot = self.page("#inspect/1", responses, [
            {"eval": "document.querySelector('#inspect-title').focus();document.querySelector('#tour-open').click()"},
            {"key": "Escape"}, {"snapshot": "s"},
        ])["s"]
        self.assertEqual(shot["focus"]["id"], "tour-open")
        self.assertEqual(shot["hash"], "#inspect/1")

    def test_tour_escape_saves_skip_and_returns_home_without_changing_setup(self):
        responses = self.real_payloads()
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        shots = self.page("#inspect/1", responses, [
            {"click": "#tour-open"}, {"key": "Escape"}, {"snapshot": "closed"},
            {"eval": "__tick(3000)"}, {"snapshot": "later"},
        ], fake_timers=True)
        self.assertEqual(shots["closed"]["hash"], "#inspect/1")
        self.assertFalse(shots["closed"]["tour"]["open"])
        self.assertFalse(shots["later"]["tour"]["offer"])
        self.assertEqual(shots["closed"]["requests"], [{"path": "/api/tour", "method": "POST", "body": {"status": "skipped"}}])

    def test_tour_does_not_advance_on_refresh_and_reports_failed_persistence(self):
        responses = payloads([], [])
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"fail": True}
        shots = self.page("", responses, [{"click": "#tour-open"},
            {"eval": "__tick(3000)"}, {"snapshot": "still_first"},
            {"click": "#tour-close"}, {"snapshot": "closed"}], fake_timers=True)
        self.assertEqual(shots["still_first"]["tour"]["title"], "Better Together")
        self.assertFalse(shots["closed"]["tour"]["open"])
        self.assertIn("could not be saved", shots["closed"]["tour"]["notice"])

    # -- Setup. Provider fixtures are simulated API payloads, never live sign-in or workflow evidence. --

    def test_setup_paired_readiness_is_installed_not_connected_with_two_compact_rows(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body(detail="/private/installation")}
        shots = self.page("#observability", responses, [
            {"snapshot": "ready"}, {"click": "#setup-copy"}, {"snapshot": "copied"},
            {"open": "#setup-troubleshooting"}, {"wait": 20}, {"snapshot": "details"}])
        ready = shots["ready"]["setup"]
        self.assertTrue(ready["open"])
        self.assertEqual(ready["title"], "Settings")
        self.assertEqual(ready["brand"], "🤝 Harmony")
        self.assertEqual(list(ready["rows"]), ["codex", "claude"])
        self.assertEqual(len(ready["checks"]), 2)
        self.assertEqual(ready["rows"]["codex"]["status"], "Codex · Installed")
        self.assertEqual(ready["rows"]["claude"]["status"], "Claude Code · Installed")
        self.assertIsNone(ready["rows"]["codex"]["note"])
        self.assertIsNone(ready["rows"]["claude"]["note"])
        # Installed and configured are never presented as connected, signed in or complete.
        for claim in ("Connected", "Signed in", "signed out", "Logged out", "Harmony setup complete!",
                      "Guided setup skill", "/private"):
            self.assertNotIn(claim, ready["primary"])
        self.assertIn("Harmony checks sign-in separately.", ready["result"])
        self.assertEqual(ready["command"], "$harmony-setup Copy Run this inside Codex in your project. "
                         "It checks sign-in and shows the models before asking to run them.")
        self.assertFalse(ready["codexOnly"])
        self.assertFalse(ready["diagnosticsOpen"])
        for label in ("Codex CLI", "Claude Code CLI", "Harmony connection to Codex", "$harmony-setup skill",
                      "/private/installation", "Codex sign-in: not checked"):
            self.assertIn(label, ready["diagnostics"])
        self.assertEqual(shots["copied"]["setup"]["clipboard"], "$harmony-setup")
        self.assertEqual(shots["copied"]["setup"]["copyLabel"], "Copied")
        self.assertNotIn("/api/codex-tool-consent", shots["ready"]["fetches"])
        self.assertEqual(shots["details"]["fetches"]["/api/codex-tool-consent"], 1)
        self.assertTrue(shots["details"]["setup"]["diagnosticsOpen"])
        self.assertEqual(shots["details"]["requests"], [])

    def test_setup_help_link_opens_the_served_troubleshooting_guide(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body()}
        help_ = self.page("#observability", responses, [{"snapshot": "s"}])["s"]["setup"]["help"]
        self.assertEqual(help_["text"], "Need help? Troubleshooting")
        self.assertEqual(help_["target"], "_blank")
        path, fragment = help_["href"].split("#")
        status, page = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertIn(f'id="{fragment}"', page.decode())

    def test_setup_connected_requires_cli_reported_sign_in_and_unknown_is_not_signed_out(self):
        cases = [
            ({"codex": "authenticated", "claude": "authenticated"}, (), "Codex · Connected", "Claude Code · Connected", None),
            # Signed in, but Harmony's own Codex prerequisite is missing: still only Installed.
            ({"codex": "authenticated", "claude": "unknown"}, ("codex_connection",), "Codex · Installed",
             "Claude Code · Installed", "nlh codex install"),
            ({"codex": "not_authenticated", "claude": "unknown"}, (), "Codex · Installed",
             "Claude Code · Installed", "No sign-in was visible to Companion"),
        ]
        for auth, missing, codex, claude, note in cases:
            with self.subTest(auth=auth, missing=missing):
                responses = payloads([], [])
                responses["/api/setup"] = {"body": setup_body(missing=missing, auth=auth)}
                shot = self.page("#observability", responses, [{"snapshot": "s"}])["s"]["setup"]
                self.assertEqual(shot["rows"]["codex"]["status"], codex)
                self.assertEqual(shot["rows"]["claude"]["status"], claude)
                if note:
                    self.assertIn(note, shot["rows"]["codex"]["note"])
                if auth["claude"] == "unknown":
                    self.assertIsNone(shot["rows"]["claude"]["note"])
                self.assertNotRegex(shot["primary"], r"(?i)logged out|signed out|not signed in")
                self.assertNotEqual(shot["title"], "Harmony setup complete!")

    def test_setup_each_missing_provider_has_one_actionable_row(self):
        cases = [(("claude",), "Claude Code · Not installed", "https://code.claude.com/docs/en/quickstart", True,
                  "Connect Claude Code for implementation"),
                 (("codex",), "Codex · Not installed", "https://developers.openai.com/codex/cli/", False,
                  "Continue with Claude only"),
                 (("codex", "claude"), "Codex · Not installed", "https://developers.openai.com/codex/cli/", False,
                  "Install Codex, then choose Recheck")]
        for missing, status, link, codex_only, result in cases:
            with self.subTest(missing=missing):
                responses = payloads([], [])
                responses["/api/setup"] = {"body": setup_body(missing=missing)}
                shot = self.page("#observability", responses, [{"snapshot": "s"}])["s"]["setup"]
                provider = "claude" if missing == ("claude",) else "codex"
                self.assertEqual(shot["rows"][provider]["status"], status)
                self.assertEqual(shot["rows"][provider]["state"], "setup-missing")
                self.assertIn(link, shot["links"])
                self.assertEqual(shot["codexOnly"], codex_only)
                self.assertEqual(shot["claudeOnly"], missing == ("codex",))
                self.assertIsNone(shot["command"])
                self.assertIn(result, shot["result"])
                if missing == ("claude",):
                    self.assertIn("Connect Claude Code", shot["checks"][1])
                    self.assertIn("Continue with Codex only", shot["primary"])

    def test_setup_missing_connection_or_skill_explained_on_codex_row_with_diagnostics(self):
        for missing, note, label in [(("codex_connection",), "nlh codex install", "Harmony connection to Codex: Needs setup"),
                                     (("harmony_setup_skill",), "nlh skill install", "$harmony-setup skill: Needs setup")]:
            with self.subTest(missing=missing):
                responses = payloads([], [])
                responses["/api/setup"] = {"body": setup_body(missing=missing, detail="/private/custom")}
                shot = self.page("#observability", responses, [{"snapshot": "s"}])["s"]["setup"]
                self.assertEqual(shot["rows"]["codex"]["status"], "Codex · Installed")
                self.assertIn(note, shot["rows"]["codex"]["note"])
                self.assertIsNone(shot["command"])
                self.assertIn("Finish the Codex step above", shot["result"])
                self.assertIn(label, shot["diagnostics"])
                self.assertNotIn("/private", shot["primary"])

    def test_setup_completion_refreshes_automatically_and_reopens_for_diagnostics(self):
        responses = payloads([], [])
        checks = [{"id": name, "ok": True, "detail": "ready"} for name in
                  ("codex", "claude", "codex_connection", "harmony_setup_skill")]
        responses["/api/setup"] = {"body": {"ready": True, "dismissed": True,
            "checks": checks, "setup_status": "setup_in_progress", "workflow": {"verified": False}}}
        shots = self.page("", responses, [
            {"click": "#setup-open"}, {"snapshot": "progress"},
            {"respond": "/api/setup", "with": {"body": {"ready": True, "dismissed": True,
                "checks": checks, "setup_status": "workflow_verified", "workflow": {"verified": True}}}},
            {"eval": "__tick(3000)"}, {"snapshot": "verified"},
            {"click": "#setup-close"}, {"eval": "__tick(3000)"}, {"snapshot": "closed"},
            {"click": "#setup-open"}, {"snapshot": "reopened"},
        ], fake_timers=True)
        self.assertIn("Setup in progress", shots["progress"]["setup"]["result"])
        self.assertEqual(shots["progress"]["setup"]["title"], "Settings")
        self.assertEqual(shots["verified"]["setup"]["result"], "Harmony setup complete!")
        self.assertEqual(shots["verified"]["setup"]["title"], "Settings")
        self.assertFalse(shots["verified"]["setup"]["next"])
        self.assertFalse(shots["closed"]["setup"]["open"])
        self.assertTrue(shots["reopened"]["setup"]["open"])
        self.assertIn("Codex", shots["reopened"]["setup"]["diagnostics"])
        # Already dismissed: Close only closes, it does not write again.
        self.assertEqual(shots["reopened"]["requests"], [])

    def test_setup_complete_only_for_verified_workflow_never_for_readiness(self):
        for fields, complete in [({}, False), ({"setup_status": "prerequisites_ready"}, False),
                                 ({"setup_status": "prerequisites_ready", "workflow": {"verified": True}}, False),
                                 ({"setup_status": "workflow_verified", "workflow": {"verified": False}}, False),
                                 ({"setup_status": "workflow_verified"}, False),
                                 ({"setup_status": "workflow_verified", "workflow": {"verified": True}}, True)]:
            with self.subTest(fields=fields):
                responses = payloads([], [])
                responses["/api/setup"] = {"body": setup_body(**fields)}
                shot = self.page("#observability", responses, [{"snapshot": "s"}])["s"]["setup"]
                self.assertEqual(shot["title"], "Settings")
                self.assertEqual("Harmony setup complete!" in shot["result"], complete)

    def test_setup_close_and_escape_persist_dismissal_across_refresh_and_reopen(self):
        for action in ({"click": "#setup-close"},
                       {"eval": "document.getElementById('setup-wizard').dispatchEvent(new Event('cancel', {cancelable: true}))"}):
            with self.subTest(action=action):
                responses = payloads([], [])
                responses["/api/setup"] = {"body": setup_body(missing=("claude",))}
                responses["/api/setup:POST"] = {"body": setup_body(missing=("claude",), dismissed=True)}
                shots = self.page("#observability", responses, [{"snapshot": "first"}, action, {"snapshot": "closed"}])
                self.assertTrue(shots["first"]["setup"]["open"])
                self.assertFalse(shots["closed"]["setup"]["open"])
                self.assertEqual(shots["closed"]["requests"], [{"path": "/api/setup", "method": "POST", "body": {"dismissed": True}}])
                # Replay the saved choice through the real server, then refresh the page from its state.
                self.assertEqual(self.request("POST", "/api/setup", shots["closed"]["requests"][0]["body"])[0], 200)
                dismissed = json.loads(self.request("GET", "/api/setup")[1])["dismissed"]
                self.assertIs(dismissed, True)
                responses["/api/setup"] = {"body": setup_body(missing=("claude",), dismissed=dismissed)}
                shots = self.page("#observability", responses, [
                    {"snapshot": "refreshed"}, {"click": "#setup-open"}, {"snapshot": "reopened"}])
                self.assertFalse(shots["refreshed"]["setup"]["open"])
                self.assertTrue(shots["reopened"]["setup"]["open"])
                self.assertEqual(shots["reopened"]["setup"]["rows"]["claude"]["status"], "Claude Code · Not installed")
                self.assertEqual(shots["reopened"]["requests"], [])
                (self.workflow / "onboarding.json").unlink()

    def test_setup_failed_save_keeps_dialog_open_with_actionable_error(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body()}
        responses["/api/setup:POST"] = {"fail": True}
        shots = self.page("#observability", responses, [
            {"click": "#setup-close"}, {"snapshot": "close"},
            {"respond": "/api/setup:POST", "with": {"status": 500, "body": {"ok": False, "error": "could not save"}}},
            {"click": "#setup-close"}, {"snapshot": "skip"},
            {"respond": "/api/setup:POST", "with": {"body": setup_body(dismissed=True)}},
            {"click": "#setup-close"}, {"snapshot": "saved"}])
        for name in ("close", "skip"):
            self.assertTrue(shots[name]["setup"]["open"])
            self.assertIn("Couldn’t save your choice, so Settings stayed open", shots[name]["setup"]["result"])
            self.assertIn("Companion terminal", shots[name]["setup"]["result"])
        self.assertFalse(shots["saved"]["setup"]["open"])
        self.assertEqual(len(shots["saved"]["requests"]), 3)

    def test_setup_dismissal_holds_when_polling_reads_lose_it(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body()}
        responses["/api/setup:POST"] = {"body": setup_body(dismissed=True)}
        shots = self.page("", responses, [
            {"click": "#setup-close"},
            {"respond": "/api/setup", "with": {"body": setup_body(missing=("claude",))}},
            {"eval": "__tick(3000)"}, {"snapshot": "polled"},
            {"respond": "/api/setup", "with": {"fail": True}},
            {"eval": "__tick(3000)"}, {"snapshot": "unreadable"}], fake_timers=True)
        self.assertFalse(shots["polled"]["setup"]["open"])
        self.assertFalse(shots["unreadable"]["setup"]["open"])

    def test_setup_codex_only_is_secondary_and_does_not_change_configuration(self):
        responses = payloads([], [])
        checks = [{"id": name, "ok": name != "claude", "detail": "diagnostic"}
                  for name in ("codex", "claude", "codex_connection", "harmony_setup_skill")]
        responses["/api/setup"] = {"body": {"ready": False, "dismissed": False, "checks": checks}}
        shots = self.page("#observability", responses, [
            {"snapshot": "initial"}, {"click": "#setup-codex-only"}, {"snapshot": "codex"},
            {"respond": "/api/setup", "with": {"body": {"ready": True, "dismissed": False,
                "checks": [{**c, "ok": True} for c in checks]}}},
            {"click": "#setup-recheck"}, {"snapshot": "paired"}])
        self.assertFalse(shots["initial"]["setup"]["next"])
        self.assertTrue(shots["initial"]["setup"]["codexOnly"])
        self.assertIn("Connect Claude Code", shots["initial"]["setup"]["result"])
        self.assertIn("every managed workflow role", shots["codex"]["setup"]["result"])
        self.assertTrue(shots["codex"]["setup"]["next"])
        self.assertFalse(shots["codex"]["setup"]["codexOnly"])
        self.assertEqual(shots["codex"]["setup"]["rows"]["claude"]["status"], "Claude Code · Not installed")
        self.assertNotIn("Connected", shots["codex"]["setup"]["primary"])
        self.assertFalse(shots["paired"]["setup"]["codexOnly"])
        self.assertIn("Both tools are installed", shots["paired"]["setup"]["result"])
        self.assertEqual(shots["paired"]["requests"], [])

    def test_setup_claude_only_guides_direct_recording_then_restores_paired_setup(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body(missing=("codex", "codex_connection", "harmony_setup_skill"))}
        shots = self.page("#kanban", responses, [
            {"snapshot": "initial"}, {"click": "#setup-claude-only"}, {"snapshot": "claude"},
            {"respond": "/api/setup", "with": {"body": setup_body(missing=("codex_connection",))}},
            {"click": "#setup-recheck"}, {"snapshot": "codexUnconfigured"},
            {"respond": "/api/setup", "with": {"body": setup_body()}},
            {"click": "#setup-recheck"}, {"snapshot": "paired"}])
        self.assertTrue(shots["initial"]["setup"]["claudeOnly"])
        self.assertFalse(shots["initial"]["setup"]["claudeNext"])
        selected = shots["claude"]["setup"]
        self.assertTrue(selected["claudeNext"])
        self.assertIn("Track only", selected["primary"])
        self.assertIn("every managed workflow role", selected["result"])
        self.assertFalse(selected["next"])
        self.assertFalse(shots["codexUnconfigured"]["setup"]["claudeNext"])
        self.assertFalse(shots["codexUnconfigured"]["setup"]["next"])
        self.assertFalse(shots["paired"]["setup"]["claudeOnly"])
        self.assertFalse(shots["paired"]["setup"]["claudeNext"])
        self.assertTrue(shots["paired"]["setup"]["next"])
        self.assertEqual(shots["paired"]["requests"], [])

    def test_claude_only_observability_shows_usage_and_allowance(self):
        task = view("7", runs=[done("7-writer", "claude", "writer", T(30, 0), tokens=(18, 10079, 38085, 77))],
                    groups=[group("claude", "claude-opus-5-5", "writer", (18, 10079, 38085, 77), total=48259)])
        now = time.time()
        responses = payloads([task], [card(7, "Done", "DONE")], {
            "claude": {"available": True, "state": "fresh", "value": 73, "used_percent": 27,
                       "measured_at": now - 5, "resets_at": now + 86400, "window_minutes": 10080},
        })
        responses["/api/setup"] = {"body": setup_body(missing=("codex", "codex_connection", "harmony_setup_skill"),
                                                     dismissed=True)}
        shot = self.page("#observability", responses, [{"snapshot": "claude"}])["claude"]
        self.assertEqual([(row["provider"], row["total"]) for row in shot["usage"]], [("claude", "48.3k")])
        self.assertEqual(shot["quota"]["claude"]["big"], "73%")

    def test_setup_provider_switch_persists_tracking_choice(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body(provider_preferences={"revision": 3, "disabled": []})}
        responses["/api/queue/providers:POST"] = {"body": {"ok": True}}
        shots = self.page("#kanban", responses, [
            {"waitFor": "['codex', 'claude'].every(id => document.querySelector("
                        "'#setup-checks [data-provider=' + id + '] strong + label #setup-enable-' + id)"
                        "?.labels[0].textContent === 'Use this provider')"},
            {"snapshot": "paired"},
            {"respond": "/api/setup", "with": {"body": setup_body(provider_preferences={"revision": 4,
                                                                                      "disabled": ["codex"]})}},
            {"click": "#setup-enable-codex"}, {"snapshot": "direct"},
        ])
        self.assertIn("Both selected: Claude and Codex work together", shots["paired"]["setup"]["primary"])
        self.assertIn("Run nlh claude install once", shots["direct"]["setup"]["primary"])
        self.assertIn("One selected: Claude Code handles all managed workflow roles", shots["direct"]["setup"]["primary"])
        self.assertEqual(shots["direct"]["requests"], [{"path": "/api/queue/providers", "method": "POST",
            "body": {"provider": "codex", "enabled": False, "expected_revision": 3}}])

    def test_setup_clipboard_and_readiness_read_failures(self):
        responses = payloads([], [])
        responses["/api/setup"] = {"body": setup_body()}
        shots = self.page("#observability", responses, [
            {"click": "#setup-copy"}, {"snapshot": "copyFailed"},
            {"respond": "/api/setup", "with": {"fail": True}},
            {"click": "#setup-recheck"}, {"snapshot": "offline"}], clipboard_fails=True)
        self.assertIn("Copy unavailable", shots["copyFailed"]["setup"]["result"])
        self.assertIsNone(shots["copyFailed"]["setup"]["clipboard"])
        self.assertEqual(shots["copyFailed"]["setup"]["copyLabel"], "Copy")
        self.assertTrue(shots["offline"]["setup"]["open"])
        self.assertFalse(shots["offline"]["setup"]["next"])
        self.assertIn("Companion", " ".join(shots["offline"]["setup"]["checks"]))
        self.assertIn("then choose Recheck", shots["offline"]["setup"]["result"])
        self.assertEqual(shots["offline"]["requests"], [])
        # A failed first read never opens Setup or claims anything.
        responses["/api/setup"] = {"fail": True}
        shot = self.page("#observability", responses, [{"snapshot": "s"}])["s"]["setup"]
        self.assertFalse(shot["open"])

    def test_setup_skill_update_is_visible_without_exposing_diagnostic_path(self):
        responses = payloads([], [])
        body = setup_body(detail="/private/custom/skills")
        body["checks"][-1]["update_available"] = True
        responses["/api/setup"] = {"body": body}
        shot = self.page("#observability", responses, [{"snapshot": "outdated"}])["outdated"]["setup"]
        self.assertIn("A newer $harmony-setup is available", shot["rows"]["codex"]["note"])
        self.assertNotIn("/private", shot["primary"])
        self.assertIn("$harmony-setup skill: Update available", shot["diagnostics"])

    def page(self, hash_: str, responses: dict, steps: list, fake_timers: bool = False,
             clipboard_fails: bool = False, storage: dict | None = None, fixture_port: int | None = None) -> dict:
        responses.setdefault("/tour-card-fixtures.json", {"body": json.loads((Path(__file__).parents[1] / "static/tour-card-fixtures.json").read_text())})
        storage = dict(storage or {})
        if fixture_port:
            self.assertEqual(fixture_port, self.httpd.server_address[1])
            storage["harmony-companion-access"] = self.httpd.operator_token
        source = {"html": self.request("GET", "/")[1].decode(), "script": self.request("GET", "/app.js")[1].decode(),
                  "hash": hash_, "responses": responses, "steps": steps, "fakeTimers": fake_timers,
                  "clipboardFails": clipboard_fails, "storage": storage, "fixturePort": fixture_port}
        done_ = subprocess.run(["node", str(HARNESS)], input=json.dumps(source), capture_output=True, text=True,
                               timeout=60, env={**os.environ, "NODE_PATH": NODE_PATH}, check=True)
        out = json.loads(done_.stdout)
        self.assertEqual(out["errors"], [])
        return out["snapshots"]

    # -- overview: weekly allowance, the task, its active runs, its usage rows --

    def test_overview_weekly_cards_task_line_active_run_and_usage_rows_without_chart(self):
        series = [{"t": T(30, 0), "context_tokens": 20000, "processed_input": 20000, "output": 400},
                  {"t": T(30, 10), "context_tokens": 23506, "processed_input": 48522, "output": 1700}]
        writer = live("7-impl", "claude", "writer", T(30, 0), model="claude-opus-5-5", elapsed=600000, active=True,
                      tele=telemetry(ctx=23506, model="claude-opus-5-5", cum={"processed_input": 48522, "output": 1700},
                                     provisional=True, series=series, measured=T(30, 10), phase="responding",
                                     seen=("claude-opus-5-5",)))
        # Alive by pid but not proven to be this task's recorder: no active line for it.
        planner = live("7-plan", "codex", "planner", T(31, 0), model="gpt-5.5", elapsed=5000)
        seven = view("7", live_runs=[writer, planner], runs=[
            done("7-review", "codex", "reviewer", T(20, 0), model="gpt-5.5", tokens=(2954, None, 12288, 5))],
            phases=[{"id": "implement", "type": "implement", "state": "running"},
                    {"id": "review-1", "type": "review", "state": "pending"}],
            # Completion-only Codex (cache writes not reported) and an exact Claude id.
            groups=[group("codex", "gpt-5.5", "reviewer", (2954, None, 12288, 5), name="GPT-5.5",
                          source="requested", share=0.8062, total=15247),
                    group("claude", "claude-opus-5-5", "writer", (18, 10079, 38085, 77), name="Opus 5.5",
                          share=0.7904, total=48259)])
        now = time.time()
        quota = {"codex": {"available": True, "state": "fresh", "value": 71, "used_percent": 29,
                           "resets_at": now + 3 * 86400 + 8 * 3600 + 120, "measured_at": now - 120,
                           "source": "codex app-server account/rateLimits", "window_minutes": 10080,
                           "refresh_error": None},
                 "claude": {"available": False, "state": "absent", "note": "No Claude Code status-line reading captured"}}
        shot = self.page("", payloads([seven], [card(7, "In Progress", title="Seven")], quota),
                         [{"snapshot": "s"}])["s"]

        self.assertEqual(shot["order"], ["quota", "current", "active-runs", "usage"])
        self.assertEqual(shot["quotaOrder"], ["codex", "claude"])
        codex, claude = shot["quota"]["codex"], shot["quota"]["claude"]
        self.assertEqual((codex["state"], codex["big"], codex["meter"], codex["reset"]),
                         ("fresh", "71%", "71", "Resets in 3d 8h"))
        self.assertIn("CodexPlanner / Reviewer71%Weekly allowance left", codex["text"])
        self.assertTrue(codex["measured"].startswith("Measured ") and "2m" in codex["measured"])
        self.assertEqual((claude["state"], claude["meter"], claude["big"]), ("absent", None, None))
        self.assertEqual(claude["note"], "Weekly allowance unavailable · No Claude Code status-line reading captured")
        self.assertTrue(claude["text"].startswith("ClaudeImplementer / Correction"))

        self.assertEqual((shot["current"], shot["phase"]), ("Task #7 · Seven", "Phase implement · running"))
        self.assertEqual((shot["overviewInspectHref"], shot["overviewInspectText"]), ("#inspect/7", "Inspect ›"))
        # No cumulative-token chart, no tables, no context or run ids; unknown parts are left out calmly.
        self.assertIsNone(shot["chart"])
        self.assertEqual((shot["overviewCharts"], shot["overviewTables"], shot["tabs"]), (0, 0, 2))
        for absent in ("Context", "23.5k", "48.5k", "7-", "unknown", "provisional", "$"):
            self.assertNotIn(absent, shot["overview"])
        self.assertEqual(shot["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertEqual(shot["active"], ["Running · Claude Implementer · 10m 00s"])
        self.assertEqual(shot["usage"], [
            {"provider": "codex", "who": "Codex · Reviewer", "model": "GPT-5.5 · gpt-5.5 (requested; not reported)",
             "total": "15.2k", "parts": "fresh in 3.0k · cache read 12.3k · out 5 · 80.6% cached input"},
            {"provider": "claude", "who": "Claude · Implementer", "model": "Opus 5.5 · claude-opus-5-5",
             "total": "48.3k", "parts": "fresh in 18 · cache read 38.1k · cache write 10.1k · out 77 · 79% cached input"}])
        # Bars: each group's share of the recorded processed tokens (15,247 + 48,259 = 63,506).
        self.assertEqual([(b["share"], b["label"]) for b in shot["usageBars"]],
                         [("24%", "24% share of recorded processed tokens"),
                          ("76%", "76% share of recorded processed tokens")])
        for bar, total in zip(shot["usageBars"], (15247, 48259)):
            self.assertAlmostEqual(float(bar["width"].rstrip("%")), 100 * total / 63506)
        self.assertTrue(shot["usageBars"][1]["title"].startswith(
            "48,259 recorded processed tokens (input 48,182 + output 77) · 1 completed run"), shot["usageBars"][1])
        self.assertIn("Shares of recorded processed tokens", shot["usageCaption"])
        self.assertIn("input + output · completed runs", shot["usageCaption"])
        # Weighted: (12,288 + 38,085) / (15,242 + 48,182) = 79.4%, not the 79.8% mean of 80.6% and 79%;
        # Codex did not report cache writes, so no cache-write amount is claimed.
        self.assertEqual(shot["usageCache"], "Cache reuse: 79.4% of measured input")

        # Without a known cached share or any counter: the share and the total are omitted, never 0.
        seven["summary"]["attribution"]["by_provider_model_role"] = [
            group("codex", "gpt-5.5", "reviewer", (None, None, None, None), source="requested"),
            group("claude", "claude-fable-5-1 + claude-haiku-4-5-20251001", "correction", (5, None, 500, 9),
                  name="Fable 5.1 + Haiku 4.5", source="mixed")]
        seven["live"] = []
        shot = self.page("", payloads([seven], [card(7, "In Progress", title="Seven")]), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["order"], ["quota", "current", "usage"])  # nothing proven active: no line
        self.assertEqual(shot["usage"], [
            {"provider": "codex", "who": "Codex · Reviewer", "model": "gpt-5.5 (requested; not reported)",
             "total": "", "parts": "no usage reported"},
            {"provider": "claude", "who": "Claude · Correction",
             "model": "Fable 5.1 + Haiku 4.5 · claude-fable-5-1 + claude-haiku-4-5-20251001 (not split)",
             "total": "", "parts": "fresh in 5 · cache read 500 · out 9"}])
        self.assertNotIn("unknown", shot["overview"])
        # No known total: no denominator, so no shares and no bars (never zero-width ones), and no cache line.
        self.assertEqual([(b["share"], b["width"]) for b in shot["usageBars"]], [(None, None), (None, None)])
        self.assertIn("2 groups without a recorded total are excluded", shot["usageCaption"])
        self.assertIsNone(shot["usageCache"])

    def test_usage_bars_zero_and_missing_totals_backend_input_and_weighted_cache(self):
        def with_input(g, input_total):
            return {**g, "input_total": input_total}
        groups = [
            with_input(group("claude", "claude-opus-5-5", "writer", (100, 0, 100, 100), name="Opus 5.5",
                             share=0.5, total=300), 200),
            with_input(group("codex", "gpt-5.5", "reviewer", (0, None, 0, 0), source="requested", total=0), 0),
            group("claude", "claude-fable-5-1 + claude-haiku-4-5-20251001", "correction", (None, None, None, None),
                  source="mixed"),
            with_input(group("codex", "gpt-5.5", "planner", (40, None, 50, 10), name="GPT-5.5", share=0.5556,
                             total=100), 90)]
        seven = view("7", runs=[done("7-x", "claude", "writer", T(20, 0))], groups=groups)
        shot = self.page("", payloads([seven], [card(7, "In Progress", title="Seven")]), [{"snapshot": "s"}])["s"]
        bars = shot["usageBars"]
        # Denominator 300 + 0 + 100 = 400 (the missing total is not counted as zero).
        self.assertEqual([(b["share"], b["width"]) for b in bars],
                         [("75%", "75%"), ("0%", "0%"), (None, None), ("25%", "25%")])
        self.assertTrue(bars[0]["title"].startswith("300 recorded processed tokens (input 200 + output 100)"))
        self.assertTrue(bars[2]["title"].startswith("No recorded total; excluded from the shares"))
        # Provenance stays: exact ids, readable names and the requested / not split qualifiers.
        self.assertEqual([u["model"] for u in shot["usage"]],
                         ["Opus 5.5 · claude-opus-5-5", "gpt-5.5 (requested; not reported)",
                          "claude-fable-5-1 + claude-haiku-4-5-20251001 (not split)", "GPT-5.5 · gpt-5.5"])
        self.assertIn("1 group without a recorded total is excluded", shot["usageCaption"])
        # (100 + 0 + 50) / (200 + 0 + 90) = 51.7%, not the 52.8% mean of 50% and 55.6%; the mixed group has
        # no measured input and is named as excluded; cache writes are not all measured, so none are claimed.
        self.assertEqual(shot["usageCache"],
                         "Cache reuse: 51.7% of measured input · 1 group without measured input or cache reads excluded")
        for absent in ("saved", "$", "allowance used", "unknown"):
            self.assertNotIn(absent, shot["overview"])

    def test_usage_rows_from_real_records_completion_only_codex_multi_model_and_resumed(self):
        fable, haiku = "claude-fable-5-1", "claude-haiku-4-5-20251001"
        usage = lambda *n: dict(zip(("input_tokens", "cache_creation_input_tokens",  # noqa: E731
                                     "cache_read_input_tokens", "output_tokens"), n))
        per_model = lambda *n: dict(zip(("inputTokens", "cacheCreationInputTokens",  # noqa: E731
                                         "cacheReadInputTokens", "outputTokens"), n))

        def claude(run_id, role, started, used, model_usage, argv):
            result = {"type": "result", "subtype": "success", "is_error": False, "session_id": run_id,
                      "usage": used, "modelUsage": model_usage}
            return rec.build_record(task_id="2", run_id=run_id, role=role, model_requested="opus", events=[result],
                                    exit_code=0, wall_duration_ms=1000, started_at=started, ended_at=None,
                                    argv=argv, stream_path=None, api_key_env_present=False)

        # Codex reports usage once at turn end, here without a cache-write field.
        codex = rec.build_record(
            task_id="2", run_id="2-plan", role="reviewer", model_requested="gpt-5.5", provider="codex",
            events=[{"type": "thread.started", "thread_id": "t"},
                    {"type": "turn.completed", "usage": {"input_tokens": 15242, "cached_input_tokens": 12288,
                                                         "output_tokens": 5}}],
            exit_code=0, wall_duration_ms=1000, started_at="2026-10-01T01:00:00Z", ended_at=None,
            argv=["codex", "exec", "--json", "-m", "gpt-5.5", "-"], stream_path=None, api_key_env_present=False)
        records = [
            codex,
            # A fresh run with a Haiku subagent: modelUsage sums exactly to usage, so it splits by model.
            claude("2-correction", "correction", "2026-10-01T02:00:00Z", usage(18, 10079, 38085, 77),
                   {fable: per_model(15, 10079, 37085, 70), haiku: per_model(3, 0, 1000, 7)}, ["claude", "-p", "x"]),
            # A resumed run: modelUsage is session-cumulative and never summed.
            claude("2-resumed", "investigator", "2026-10-01T03:00:00Z", usage(5, 0, 500, 9),
                   {fable: per_model(900, 50000, 400000, 8000)}, ["claude", "-p", "x", "--resume", "s"])]
        for record in records:
            (self.runs / f"{record['run_id']}.json").write_text(json.dumps(record))
        real = self.real_payloads()
        task = next(t for t in real["/api/observability"]["body"]["tasks"] if t["task_id"] == "2")
        plan = next(r for r in task["summary"]["attribution"]["rows"] if r["run_id"] == "2-plan")
        self.assertIsNone(plan["tokens"]["cache_creation_input"])  # unknown kept in the data, not zero

        shot = self.page("", real, [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["current"], "Task #2 · Fixture 2")
        self.assertEqual(shot["active"], [])  # the running record's pid is alive but is not its recorder
        self.assertEqual(shot["usage"], [
            {"provider": "claude", "who": "Claude · Implementer",
             "model": "Opus 5.5 · claude-opus-5-5 (requested; not reported)", "total": "1.1k",
             "parts": "fresh in 10 · cache read 1.0k · cache write 100 · out 7 · 90.1% cached input"},
            {"provider": "codex", "who": "Codex · Reviewer", "model": "GPT-5.5 · gpt-5.5 (requested; not reported)",
             "total": "15.2k", "parts": "fresh in 3.0k · cache read 12.3k · out 5 · 80.6% cached input"},
            {"provider": "claude", "who": "Claude · Correction", "model": "Fable 5.1 · claude-fable-5-1",
             "total": "47.2k", "parts": "fresh in 15 · cache read 37.1k · cache write 10.1k · out 70 · 78.6% cached input"},
            {"provider": "claude", "who": "Claude · Correction", "model": "Haiku 4.5 · claude-haiku-4-5-20251001",
             "total": "1.0k", "parts": "fresh in 3 · cache read 1.0k · cache write 0 · out 7 · 99.7% cached input"},
            {"provider": "claude", "who": "Claude · Investigator", "model": "Fable 5.1 · claude-fable-5-1",
             "total": "514", "parts": "fresh in 5 · cache read 500 · cache write 0 · out 9 · 99% cached input"}])
        for cumulative in ("400.0k", "8.0k", "50.0k"):
            self.assertNotIn(cumulative, shot["overview"])

    def test_weekly_cards_unavailable_expired_zero_full_and_failed_refresh(self):
        now = time.time()
        reading = lambda remaining, **extra: {"available": True, "state": "fresh", "value": remaining,  # noqa: E731
                                              "used_percent": 100 - remaining, "resets_at": None,
                                              "measured_at": now - 30, "source": "s", "window_minutes": 10080,
                                              "refresh_error": None, **extra}
        quota = {"codex": reading(0), "claude": reading(100, state="stale", refresh_error="Codex app-server timed out")}
        shot = self.page("", payloads([], [], quota), [{"snapshot": "s"}])["s"]
        codex, claude = shot["quota"]["codex"], shot["quota"]["claude"]
        self.assertEqual((codex["big"], codex["meter"], codex["reset"]), ("0%", "0", None))
        self.assertEqual((claude["big"], claude["meter"]), ("100%", "100"))
        self.assertEqual((codex["state"], claude["state"]), ("fresh", "stale"))
        self.assertIn("· not refreshed: Codex app-server timed out", claude["measured"])
        self.assertTrue(claude["measured"].startswith("Last measured "))
        # The server sends an expired state with historical timestamps but withholds the value.
        quota = {"codex": reading(40, state="expired", value=None, used_percent=None, resets_at=now - 5),
                 "claude": {"available": False, "state": "expired",
                            "note": "Weekly window has reset; a new reading is needed",
                            "measured_at": now - 932 * 3600}}
        shot = self.page("", payloads([], [], quota), [{"snapshot": "s"}])["s"]
        for provider in ("codex", "claude"):
            card_ = shot["quota"][provider]
            self.assertEqual((card_["state"], card_["meter"], card_["big"]), ("expired", None, None))
            self.assertEqual(card_["note"], "Weekly window has reset · a new reading is needed")
            self.assertNotIn("ago", card_["measured"])
        self.assertEqual(shot["quota"]["claude"]["measured"], "waiting for the next check")
        self.assertNotIn("932h", shot["quota"]["claude"]["text"])
        self.assertNotIn("40%", shot["quota"]["codex"]["text"])
        # After a reset, a failed read says why and when the next bounded check is due; the old value stays hidden.
        quota = {"codex": reading(40),
                 "claude": {"available": False, "state": "expired",
                            "note": "Weekly window has reset; a new reading is needed",
                            "measured_at": now - 3 * 86400, "last_resets_at": now - 120,
                            "refresh_error": "Claude /usage did not show a completed refresh",
                            "checked_at": now - 60, "next_check_at": now + 240,
                            "action": "Run claude in a terminal, then wait for the next check"}}
        claude = self.page("", payloads([], [], quota), [{"snapshot": "s"}])["s"]["quota"]["claude"]
        self.assertEqual((claude["state"], claude["meter"], claude["big"]), ("expired", None, None))
        self.assertIn("not refreshed: Claude /usage did not show a completed refresh · next check in ",
                      claude["measured"])
        self.assertNotIn("ago", claude["measured"].split("next check")[1])  # a future attempt, not a past event
        self.assertTrue(claude["text"].endswith("Run claude in a terminal, then wait for the next check"))
        # The same guidance accompanies a reason when there is no reading at all.
        quota["claude"] = {"available": False, "state": "unreadable", "note": "Claude CLI not found",
                           "action": "Install Claude Code, then restart the Companion"}
        claude = self.page("", payloads([], [], quota), [{"snapshot": "s"}])["s"]["quota"]["claude"]
        self.assertEqual(claude["note"], "Weekly allowance unavailable · Claude CLI not found")
        self.assertIn("Install Claude Code, then restart the Companion", claude["text"])
        # No /api/quota at all (older server or failure): unavailable, never a 0% meter.
        responses = payloads([], [])
        del responses["/api/quota"]
        shot = self.page("", responses, [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["quota"]["codex"]["note"],
                         "Weekly allowance unavailable · the companion server could not be reached")
        self.assertNotIn("0%", shot["quota"]["claude"]["text"])
        self.assertEqual(shot["overview"], "Nothing is running or in progress, and no runs are recorded yet.")

    def test_weekly_pending_fetch_failure_stale_recovery_and_old_reading(self):
        now = time.time()
        fresh = {"available": True, "state": "fresh", "stale": False, "value": 58, "used_percent": 42,
                 "resets_at": now + 86400 + 3600 + 120, "measured_at": now - 20, "source": "s",
                 "window_minutes": 10080, "refresh_error": None}
        pending = {"available": False, "state": "absent", "pending": True, "note": "Checking weekly allowance"}
        responses = payloads([], [], {"codex": pending, "claude": {"available": False, "state": "absent",
                                                                   "note": "No Claude Code status-line reading captured"}})
        good = {"body": {"ok": True, "providers": {"codex": fresh, "claude": dict(fresh, value=12,
                                                                                  used_percent=88)}}}
        shots = self.page("", responses, [
            {"snapshot": "pending"},
            {"respond": "/api/quota", "with": good}, {"eval": "__app.loadQuota()"}, {"snapshot": "fresh"},
            {"respond": "/api/quota", "with": {"fail": True}}, {"eval": "__app.loadQuota()"}, {"snapshot": "down"},
            {"respond": "/api/quota", "with": good}, {"eval": "__app.loadQuota()"}, {"snapshot": "back"}])
        self.assertEqual(shots["pending"]["quota"]["codex"]["note"], "Checking weekly allowance…")
        self.assertIsNone(shots["pending"]["quota"]["codex"]["meter"])
        self.assertEqual(shots["pending"]["quota"]["claude"]["note"],
                         "Weekly allowance unavailable · No Claude Code status-line reading captured")
        codex = shots["fresh"]["quota"]["codex"]
        self.assertEqual((codex["state"], codex["big"], codex["reset"]), ("fresh", "58%", "Resets in 1d 1h"))
        self.assertEqual(shots["fresh"]["quota"]["claude"]["big"], "12%")
        # Without a current state from the server, the last percentage is withheld.
        down = shots["down"]["quota"]["codex"]
        self.assertEqual((down["state"], down["big"], down["meter"]), ("unreadable", None, None))
        self.assertIn("the companion server could not be reached", down["note"])
        self.assertEqual(shots["back"]["quota"]["codex"]["state"], "fresh")
        # The original failure: an older running server without the endpoint (404), no earlier payload.
        old = dict(payloads([], []), **{"/api/quota": {"status": 404, "body": {"ok": False, "error": "no such path"}}})
        shot = self.page("", old, [{"snapshot": "s"}])["s"]
        for provider in ("codex", "claude"):
            self.assertEqual(shot["quota"][provider]["note"], "Weekly allowance unavailable · this companion server "
                             "predates weekly allowance; restart the companion")
        # A browser clock skew does not reclassify the server reading.
        aged = dict(fresh, measured_at=now - 600)
        shot = self.page("", payloads([], [], {"codex": aged, "claude": aged}), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["quota"]["codex"]["state"], "fresh")
        # A source polled every 5 minutes (Claude /usage) says how long it stays current; the layout is the same.
        polled = dict(fresh, measured_at=now - 300, stale_after_seconds=600)
        late = dict(polled, measured_at=now - 700, state="stale")
        shot = self.page("", payloads([], [], {"codex": late, "claude": polled}), [{"snapshot": "s"}])["s"]
        self.assertEqual((shot["quota"]["claude"]["state"], shot["quota"]["codex"]["state"]), ("fresh", "stale"))

    def test_weekly_allowance_is_asked_on_every_live_3s_tick(self):
        # The page opened before the server's background read finished: first answer pending.
        now = time.time()
        pending = {"available": False, "state": "absent", "pending": True, "note": "Checking weekly allowance"}
        fresh = {"available": True, "state": "fresh", "value": 70, "used_percent": 30, "resets_at": None,
                 "measured_at": now - 5, "source": "s", "window_minutes": 10080, "refresh_error": None}
        claude = {"available": False, "state": "absent", "note": "No Claude Code status-line reading captured"}
        good = {"body": {"ok": True, "providers": {"codex": fresh, "claude": claude}}}
        live = "Object.defineProperty(document, 'hidden', {configurable:true, value: "
        shots = self.page("#kanban", payloads([], [], {"codex": pending, "claude": claude}), [
            {"snapshot": "first"},
            {"eval": live + "true})"}, {"eval": "__tick(3000)"}, {"snapshot": "paused"},
            {"eval": live + "false})"}, {"respond": "/api/quota", "with": good},
            {"eval": "__tick(3000)"}, {"snapshot": "next"},
            {"eval": "__tick(3000)"}, {"snapshot": "again"},
            {"eval": "__clock(57000); __tick(3000)"}, {"snapshot": "minute"}], fake_timers=True)
        self.assertEqual(shots["first"]["quota"]["codex"]["state"], "absent")
        self.assertEqual(shots["first"]["fetches"]["/api/quota"], 1)
        self.assertEqual(shots["paused"]["fetches"]["/api/quota"], 1)  # paused Live never fetches
        codex = shots["next"]["quota"]["codex"]
        self.assertEqual((codex["state"], codex["big"], shots["next"]["fetches"]["/api/quota"]), ("fresh", "70%", 2))
        # A fresh reading is still asked for on the next tick: a new status-line snapshot shows within 3 s.
        self.assertEqual(shots["again"]["fetches"]["/api/quota"], 3)
        self.assertEqual(shots["minute"]["fetches"]["/api/quota"], 4)
        self.assertEqual(shots["minute"]["quota"]["codex"]["state"], "fresh")

    def test_weekly_allowance_loads_at_startup_on_kanban_too(self):
        now = time.time()
        reading = {"available": True, "state": "fresh", "value": 33, "used_percent": 67, "resets_at": None,
                   "measured_at": now - 5, "source": "s", "window_minutes": 10080, "refresh_error": None}
        shot = self.page("#kanban", payloads([], [], {"codex": reading, "claude": reading}), [{"snapshot": "s"}])["s"]
        self.assertTrue(shot["visible"]["kanban"])
        self.assertEqual((shot["quota"]["codex"]["state"], shot["quota"]["codex"]["big"]), ("fresh", "33%"))

    def test_quota_and_console_requests_abort_at_their_deadline(self):
        self.page("", payloads([], []), [{"eval": """
            (async () => {
              const timer = window.setTimeout.bind(window);
              const seen = [];
              window.setTimeout = (fn, ms) => { seen.push(ms); return timer(fn, 0); };
              window.fetch = (path, options) => new Promise((resolve, reject) => {
                if (!options.signal) return reject(new Error('missing signal'));
                options.signal.addEventListener('abort', () => reject(new Error('aborted')), {once:true});
              });
              for (const path of ['/api/quota', '/api/execution-log/2?cursor=demo']) {
                const result = await __app.api(path).catch(error => error.message);
                if (result !== 'aborted' || seen.at(-1) !== 10000) throw new Error('missing deadline for ' + path);
              }
            })()
        """}])

    def test_fallback_health_and_running_build_warning_are_visible(self):
        reading = {"state": "fresh", "value": 33, "used_percent": 67, "source": "status line",
                   "measured_at": time.time(), "primary_error": "fixture collector timeout"}
        responses = payloads([], [], {"claude": reading})
        responses["/api/observability"]["body"]["read_health"] = {"run records": 2, "graphs": 1}
        responses["/api/observability"]["body"]["sensor_health"] = {"down": 1}
        responses["/api/mcp-status"] = {"body": {"state": "connected", "clients": 1,
            "build_version": "0.1.1rc4", "installed_version": "0.1.0rc1", "version_mismatch": True}}
        shots = self.page("", responses, [{"snapshot": "s"}, {"eval": """
            if (document.querySelectorAll('#observability-health').length !== 1 ||
              !document.querySelector('#observability-health').textContent.includes('2 run records, 1 graphs') ||
              !document.querySelector('#observability-health').textContent.includes('1 Claude sensor down'))
              throw new Error('missing aggregate health');
            if (!document.querySelector('#companion-build').textContent.includes('Version mismatch with installed nlh 0.1.0rc1'))
              throw new Error('missing build mismatch');
        """}])
        self.assertEqual(shots["s"]["quota"]["claude"]["big"], "33%")
        self.assertIn("Claude /usage refresh failed · fixture collector timeout", shots["s"]["quota"]["claude"]["text"])

    def test_supported_feed_fixture_through_capture_server_api_and_page(self):
        # SUPPORTED-FEED FIXTURE, not an account reading: the documented status-line payload shape.
        fixture = {"model": {"id": "claude-opus-5-5"}, "context_window": {"used_percentage": 12},
                   "rate_limits": {"seven_day": {"used_percentage": 27, "resets_at": time.time() + 2 * 86400}}}
        quota_file = self.workflow / "telemetry" / "claude-quota.json"
        done = subprocess.run([sys.executable, str(STATUSLINE), "--capture-only", "--quota-file", str(quota_file)],
                              input=json.dumps(fixture).encode(), capture_output=True, timeout=30)
        self.assertEqual((done.stdout, done.returncode), (b"", 0))
        # This status-line fixture must not read the installation's real shared /usage cache.
        with mock.patch.dict(os.environ, {"HARMONY_CODEX_QUOTA": "0", "HARMONY_CLAUDE_QUOTA_FILE": "",
                                          "HARMONY_CLAUDE_CLI_QUOTA": "0"}):
            self.httpd.quota = server.default_quota(self.workflow)
        api = json.loads(self.request("GET", "/api/quota")[1])
        claude = api["providers"]["claude"]
        self.assertEqual((claude["state"], claude["remaining_percent"]), ("fresh", 73.0))
        self.assertEqual(api["providers"]["codex"]["note"], "Codex reading is turned off")
        responses = dict(payloads([], []), **{"/api/quota": {"body": api}})
        shot = self.page("", responses, [{"snapshot": "s"}])["s"]
        self.assertEqual((shot["quota"]["claude"]["state"], shot["quota"]["claude"]["big"],
                          shot["quota"]["claude"]["reset"]), ("fresh", "73%", "Resets in 1d 23h"))
        self.assertEqual(shot["quota"]["codex"]["note"], "Weekly allowance unavailable · Codex reading is turned off")

    def test_header_requires_controller_evidence_independent_of_model_snapshots(self):
        maybe = view("8", live_runs=[live("8-review", "codex", "reviewer", T(40, 0), state="running (process not checkable)")])
        five = view("5", runs=[done("5-impl", "claude", "writer", T(50, 0))])
        shots = self.page("", payloads([maybe, five], [card(5, "Done", "DONE"), card(9, "In Progress")]),
                          [{"snapshot": "s"}, {"eval": "__tick(3000)"}, {"snapshot": "refreshed"}],
                          fake_timers=True)
        shot = shots["s"]
        self.assertEqual(shot["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertEqual((shot["current"], shot["phase"]), ("Task #9 · Card 9", "Status In Progress"))
        self.assertIsNone(shot["chart"])
        self.assertEqual(shots["refreshed"]["runState"], {"state": "unknown", "text": "Status unknown"})
        # Alive by pid but not proven its recorder (reused pid, other process, `ps` denied): amber, and the
        # newer run never takes the current task from the In Progress card.
        pid_only = view("8", live_runs=[live("8-review", "codex", "reviewer", T(58, 0))])
        shot = self.page("", payloads([pid_only, five], [card(9, "In Progress")]), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertEqual((shot["current"], shot["active"]), ("Task #9 · Card 9", []))
        proven = view("8", live_runs=[live("8-review", "codex", "reviewer", T(58, 0), active=True)])
        shot = self.page("", payloads([proven, five], [card(9, "In Progress")]), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertEqual(shot["current"], "Task #8")
        mixed = view("8", live_runs=[live("8-review", "codex", "reviewer", T(58, 0), active=True),
                                     live("8-plan", "codex", "planner", T(57, 0))])
        shot = self.page("", payloads([mixed], []), [{"snapshot": "s"}])["s"]
        self.assertEqual(shot["runState"], {"state": "unknown", "text": "Status unknown"})
        idle = self.page("", payloads([five], []), [{"snapshot": "s"}])["s"]
        self.assertEqual(idle["runState"], {"state": "unknown", "text": "Status unknown"})
        interrupted = self.page("", payloads([view("7", live_runs=[live("7-impl", "claude", "writer", T(30, 0),
                                                                            state="interrupted")])], []),
                                [{"snapshot": "s"}])["s"]
        self.assertEqual(interrupted["runState"], {"state": "unknown", "text": "Status unknown"})
        broken = dict(payloads([five], []), **{"/api/observability": {"status": 500, "body": {"error": "boom"}}})
        self.assertEqual(self.page("", broken, [{"snapshot": "s"}])["s"]["runState"],
                         {"state": "unknown", "text": "Status unknown"})

    def test_no_active_task_is_a_calm_empty_state_or_the_last_completed_task(self):
        older = view("7", live_runs=[live("7-impl", "claude", "writer", T(30, 0), state="interrupted")])
        newer = view("5", runs=[done("5-impl", "claude", "writer", T(50, 0), model="claude-opus-5-5")])
        shot = self.page("", payloads([older, newer], [card(5, "Done", "DONE"), card(7, "Next")]),
                         [{"snapshot": "s"}])["s"]
        # Idle: the completed task is shown and named "Last completed", never as active or running.
        self.assertEqual(shot["current"], "Task #5 · Card 5")
        picker = shot["picker"]
        self.assertEqual((picker["label"], picker["single"], picker["singleState"], picker["dropdown"], picker["name"],
                          picker["options"], picker["stored"]),
                         ("Last completed", "#5", "completed", False, "Card 5", [], None))
        self.assertEqual(picker["countState"], "idle")
        # Task 7's interrupted run is not idle-completed history; the header states only what it proves.
        self.assertEqual(shot["execStatus"], {"state": "idle", "text": "Completion recorded"})
        # Without a completed task: the calm empty state.
        idle = self.page("", payloads([older], [card(7, "Next")]), [{"snapshot": "s"}])["s"]
        self.assertIsNone(idle["current"])
        self.assertEqual((idle["picker"]["label"], idle["picker"]["single"], idle["picker"]["singleState"]),
                         ("Task shown", "No active tasks", "empty"))
        self.assertEqual(idle["overview"], "No task is running or In Progress.")
        empty = self.page("", payloads([], [card(3, "Next")]), [{"snapshot": "s"}])["s"]
        self.assertEqual(empty["overview"], "Nothing is running or in progress, and no runs are recorded yet.")
        self.assertEqual(empty["picker"]["single"], "No active tasks")

    # -- task selector: always one specific available task, chosen by number --

    @staticmethod
    def selector_fleet(*, ids=(8, 9, 11), eight_running=True) -> dict:
        """8: two confirmed runs and usage; 9: In Progress with only an unconfirmed pid; 11: In Progress
        with no run records and a long name; 5: Done. `ids` picks which of 8, 9 and 11 are present."""
        eight = view("8", title="Eight", live_runs=[
            live("8-plan", "codex", "planner", T(40, 0), active=True),
            live("8-review", "codex", "reviewer", T(41, 0), active=True)] if eight_running else [],
            groups=[group("claude", "claude-opus-5-5", "writer", (10, 20, 30, 40), total=100)])
        nine = view("9", title="Nine", live_runs=[live("9-review", "codex", "reviewer", T(45, 0))])
        five = view("5", title="Five", runs=[done("5-impl", "claude", "writer", T(10, 0))])
        long_name = "Eleven: simplify Observability task selection so the full name wraps below the selector"
        cards = [card(5, "Done", "DONE", title="Five")]
        cards += [c for i, c in ((9, card(9, "In Progress", title="Nine")),
                                 (11, card(11, "In Progress", title=long_name))) if i in ids]
        views = [v for i, v in ((8, eight), (9, nine)) if i in ids] + [five]
        return payloads(views, cards)

    def test_task_selector_numbers_only_lowest_default_and_no_mixed_task_data(self):
        steps = [{"snapshot": "start"}, {"select": "#task-select", "value": "11"}, {"snapshot": "eleven"},
                 {"select": "#task-select", "value": "9"}, {"snapshot": "nine"}]
        shots = self.page("", self.selector_fleet(), steps)
        start = shots["start"]
        picker = start["picker"]
        # Several tasks: a list of task numbers only, ascending, with no Auto; the lowest is shown first.
        self.assertTrue(picker["dropdown"])
        self.assertIsNone(picker["single"])
        self.assertEqual(picker["options"], [["8", "#8"], ["9", "#9"], ["11", "#11"]])
        self.assertEqual((picker["value"], picker["name"], picker["label"]), ("8", "Eight", "Task shown"))
        self.assertEqual(start["current"], "Task #8 · Eight")
        self.assertEqual(start["execStatus"]["state"], "running")
        self.assertNotEqual(start["usage"], [])
        self.assertEqual(picker["count"], "1 task with confirmed running activity")

        eleven = shots["eleven"]
        self.assertEqual((eleven["picker"]["value"], eleven["picker"]["stored"]), ("11", "11"))
        # The full name, never truncated, below the selector.
        self.assertEqual(eleven["picker"]["name"],
                         "Eleven: simplify Observability task selection so the full name wraps below the selector")
        self.assertTrue(eleven["current"].startswith("Task #11 · "))
        self.assertEqual(eleven["overviewInspectHref"], "#inspect/11")
        # Only #11's data: none of #8's runs or usage, and In Progress alone is never called running.
        self.assertEqual((eleven["active"], eleven["usage"]), ([], []))
        self.assertEqual(eleven["execStatus"], {"state": "unknown",
                         "text": "Live activity data unavailable"})
        nine = shots["nine"]
        self.assertEqual((nine["picker"]["name"], nine["current"]), ("Nine", "Task #9 · Nine"))
        self.assertEqual(nine["execStatus"]["state"], "unconfirmed")
        self.assertEqual((nine["active"], nine["usage"]), ([], []))
        for name, shot in shots.items():
            self.assertEqual(shot["requests"], [], name)  # choosing a task never writes

    def test_task_selector_keeps_choice_and_falls_back_through_zero_one_and_several(self):
        fleet = self.selector_fleet
        refresh = lambda responses: [  # noqa: E731
            {"respond": "/api/observability", "with": responses["/api/observability"]},
            {"respond": "/api/board", "with": responses["/api/board"]},
            {"eval": "__tick(3000)"}, {"wait": 40}]
        steps = [
            {"select": "#task-select", "value": "11"}, {"snapshot": "chosen"},
            *refresh(fleet()), {"snapshot": "refreshed"},
            # The chosen task leaves: the lowest-numbered available task is selected.
            *refresh(fleet(ids=(8, 9))), {"snapshot": "removed"},
            # Only #9 remains: its number as plain text, no list; keyboard focus is kept on the selector.
            *refresh(fleet(ids=(8, 9), eight_running=False)), {"snapshot": "one"},
            *refresh(fleet(ids=(), eight_running=False)), {"snapshot": "zero"},
            *refresh(fleet(ids=(9, 11))), {"snapshot": "several_again"},
        ]
        shots = self.page("", fleet(), steps, fake_timers=True)
        chosen, refreshed = shots["chosen"], shots["refreshed"]
        self.assertEqual((chosen["picker"]["value"], chosen["picker"]["focused"]), ("11", True))
        self.assertEqual((refreshed["picker"]["value"], refreshed["picker"]["stored"]), ("11", "11"))
        self.assertTrue(refreshed["picker"]["focused"])  # options unchanged, so the list is not rebuilt
        self.assertTrue(refreshed["current"].startswith("Task #11 · "))

        removed = shots["removed"]
        self.assertEqual([v for v, _ in removed["picker"]["options"]], ["8", "9"])
        self.assertEqual((removed["picker"]["value"], removed["picker"]["stored"], removed["current"]),
                         ("8", None, "Task #8 · Eight"))

        one = shots["one"]
        self.assertEqual((one["picker"]["dropdown"], one["picker"]["single"], one["picker"]["name"]),
                         (False, "#9", "Nine"))
        self.assertEqual((one["current"], one["picker"]["stored"]), ("Task #9 · Nine", None))
        self.assertEqual(one["focus"]["id"], "task-single")

        # No active task: the last completed one (#5), not stored as a choice; none of #9's data.
        zero = shots["zero"]
        self.assertEqual((zero["picker"]["label"], zero["picker"]["single"], zero["picker"]["name"],
                          zero["picker"]["stored"]), ("Last completed", "#5", "Five", None))
        self.assertEqual(zero["current"], "Task #5 · Five")
        self.assertEqual((zero["active"], zero["usage"]), ([], []))
        self.assertEqual(zero["focus"]["id"], "task-single")

        again = shots["several_again"]
        self.assertTrue(again["picker"]["dropdown"])
        self.assertEqual((again["picker"]["value"], again["current"]), ("9", "Task #9 · Nine"))
        for name, shot in shots.items():
            self.assertEqual(shot["requests"], [], name)

    def test_task_selector_restores_the_choice_after_reload_and_failed_reads(self):
        key = "harmony.observability.task"
        kept = self.page("", self.selector_fleet(), [{"snapshot": "s"}], storage={key: "11"})["s"]
        self.assertEqual((kept["picker"]["value"], kept["picker"]["stored"]), ("11", "11"))
        self.assertTrue(kept["current"].startswith("Task #11 · "))
        gone = self.page("", self.selector_fleet(), [{"snapshot": "s"}], storage={key: "42"})["s"]
        self.assertEqual((gone["picker"]["value"], gone["picker"]["stored"], gone["current"]),
                         ("8", None, "Task #8 · Eight"))
        # A failed read is not a disappearance: the chosen task stays, with its status unknown.
        steps = [{"respond": "/api/observability", "with": {"fail": True}},
                 {"respond": "/api/board", "with": {"fail": True}},
                 {"eval": "__tick(3000)"}, {"wait": 40}, {"snapshot": "down"}]
        down = self.page("", self.selector_fleet(), steps, fake_timers=True, storage={key: "11"})["down"]
        self.assertEqual((down["picker"]["value"], down["picker"]["stored"]), ("11", "11"))
        self.assertEqual([v for v, _ in down["picker"]["options"]], ["8", "9", "11"])
        self.assertEqual(down["execStatus"], {'state': 'unknown',
                         'text': 'Execution status unknown · run records could not be read'})
        self.assertEqual((down["active"], down["usage"]), (kept["active"], kept["usage"]))
        # Nothing read yet and nothing to keep: the selector does not claim there are no tasks.
        offline = self.page("", {"/api/observability": {"fail": True}, "/api/board": {"fail": True}},
                            [{"snapshot": "s"}])["s"]
        self.assertEqual((offline["picker"]["single"], offline["picker"]["singleState"]),
                         ("Active tasks unknown", "unknown"))
        self.assertIsNone(offline["current"])

    def test_walkthrough_example_keeps_selector_name_and_overview_on_one_task(self):
        responses = self.selector_fleet()
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        responses["/api/inspect/5"] = {"body": {"report": {"task_id": "5", "runs": [
            {"run_id": "5-impl", "provider": "claude", "role": "writer",
             "narrative": {"text": "Recorded change."}, "actions": [], "messages": []}]}}}
        shots = self.page("", responses, [
            {"select": "#task-select", "value": "11"}, {"snapshot": "chosen"},
            {"click": "#tour-open"}, {"click": "#tour-next"}, {"click": "#tour-next"}, {"snapshot": "usage"},
            {"eval": "__tick(3000)"}, {"wait": 80}, {"snapshot": "refreshed"},
            {"click": "#tour-next"}, {"wait": 80}, {"snapshot": "inspect_step"},
            {"click": "#tour-close"}, {"wait": 80}, {"snapshot": "after"},
        ], fake_timers=True)
        self.assertEqual((shots["chosen"]["picker"]["value"], shots["chosen"]["picker"]["dropdown"]), ("11", True))
        fixture = json.loads((Path(__file__).parents[1] / "static/tour-card-fixtures.json").read_text())["report_example"]["card"]
        expected = f"Task #{fixture['id']} · {fixture['title']}"
        self.assertNotEqual(str(fixture["id"]), "11")
        # The bundled example is isolated from the live selector and its stored choice.
        for name in ("usage", "refreshed", "inspect_step"):
            self.assertTrue(shots[name]["tour"]["exampleVisible"], name)
            self.assertEqual(shots[name]["tour"]["exampleCurrent"], expected)
            self.assertEqual(shots[name]["picker"]["stored"], "11")
            self.assertTrue(shots[name]["current"].startswith("Task #11 · "))
        after = shots["after"]
        self.assertEqual((after["picker"]["label"], after["picker"]["dropdown"], after["picker"]["value"],
                          after["picker"]["name"], after["picker"]["stored"]),
                         ("Task shown", True, "11", "Eleven: simplify Observability task selection so the full name"
                          " wraps below the selector", "11"))
        self.assertTrue(after["current"].startswith("Task #11 · "))

    def test_phase_line_is_truthful_about_review_and_release(self):
        phases = [{"id": "implement", "type": "implement", "state": "completed"},
                  {"id": "review-1", "type": "review", "state": "completed", "outcome": "fail"},
                  {"id": "correct-1", "type": "correct", "state": "completed"},
                  {"id": "review-2", "type": "review", "state": "completed", "outcome": "pass"},
                  {"id": "release", "type": "release", "state": "blocked"}]
        seven = view("7", runs=[done("7-review", "codex", "reviewer", T(20, 0))], phases=phases)
        phase = lambda: self.page("", payloads([seven], [card(7, "In Progress")]),  # noqa: E731
                                  [{"snapshot": "s"}])["s"]["phase"]
        self.assertEqual(phase(), "Review complete · Awaiting approval")

        phases[3]["outcome"] = "fail"
        self.assertEqual(phase(), "Phase release · blocked")
        phases[3]["outcome"], phases[2]["state"] = "pass", "running"
        self.assertEqual(phase(), "Phase correct-1 · running")
        phases[2]["state"], phases[4]["state"] = "skipped", "skipped"
        self.assertEqual(phase(), "All phases completed")
        phases[4]["state"] = "pending"
        self.assertEqual(phase(), "Review complete · Awaiting approval")

    def test_direct_codex_progress_and_completion_do_not_require_managed_run_telemetry(self):
        progress = card(154, 'In Progress', 'BACKLOG', title='Prepare repositories')
        completed = card(154, 'Done', 'DONE', title='Prepare repositories')
        completed['completion'] = {'kind': 'codex', 'verified': False, 'label': 'Completed by Codex',
                                   'detail': 'Implementation and local checks complete'}
        responses = payloads([], [progress])
        shots = self.page('', responses, [
            {'snapshot': 'working'},
            {'respond': '/api/board', 'with': payloads([], [completed])['/api/board']},
            {'eval': '__tick(3000)'}, {'wait': 40}, {'snapshot': 'completed'},
        ], fake_timers=True, storage={'harmony.observability.task': '154'})
        working = shots['working']
        self.assertEqual(working['phase'], 'Status In Progress')
        self.assertEqual(working['picker']['count'], '1 task in progress')
        self.assertEqual(working['execStatus'], {'state': 'unknown', 'text': 'Live activity data unavailable'})
        for phrase in ('BACKLOG', 'No recorded run', 'does not mean an agent', 'No task has confirmed'):
            self.assertNotIn(phrase, working['overview'] + working['picker']['count'])
        done_shot = shots['completed']
        self.assertEqual(done_shot['phase'], 'Status Done')
        self.assertEqual(done_shot['execStatus'], {'state': 'idle', 'text': 'Completed by Codex'})
        self.assertNotIn('Verified complete', done_shot['overview'])
        self.assertEqual(done_shot['requests'], [])

    # -- Inspect Task ---------------------------------------------------------

    def test_engineering_report_evidence_and_expanded_records_survive_refresh(self):
        record = json.loads((self.runs / "1-writer.json").read_text())
        stream = self.runs / "1-writer.stream.jsonl"
        events = [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "edit", "name": "Edit",
             "input": {"file_path": "arithmetic.py", "old_string": "raise NotImplementedError", "new_string": "return a + b"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "edit", "content": "File updated"}]}},
            {"type": "result", "subtype": "success", "result": "Changed add(a, b) in arithmetic.py. Tests require independent verification."},
        ]
        stream.write_text("\n".join(json.dumps(e) for e in events))
        record["stream_path"] = str(stream)
        (self.runs / "1-writer.json").write_text(json.dumps(record))
        responses = self.real_payloads()
        status, body = self.request("GET", "/api/inspect/1")
        self.assertEqual(status, 200)
        responses["/api/inspect/1"] = {"body": json.loads(body)}
        shots = self.page("#inspect/1", responses, [
            {"snapshot": "report"},
            {"open": "details[data-detail-key='run-1-writer']"},
            {"open": "details[data-detail-key='telemetry']"},
            {"open": "details.run-telemetry"},
            {"open": "details[data-detail-key='ticket']"},
            {"eval": "document.querySelector('[data-detail-key=run-1-writer] > summary').focus(); __app.loadInspect()"},
            {"snapshot": "refreshed"},
        ], fake_timers=True)
        initial = shots["report"]
        self.assertIn("ENGINEERING EXECUTION REPORT", initial["inspect"])
        self.assertIn("return a + b", initial["inspect"])
        self.assertIn("requested only", initial["inspect"])
        self.assertIn("No recognized test results", initial["inspect"])
        self.assertIn("No captured independent review verdict is recorded", initial["inspect"])
        self.assertFalse(initial["reportDetails"]["telemetry"])
        self.assertLess(initial["inspect"].index("Execution history"), initial["inspect"].index("Usage by provider"))
        for key in ("run-1-writer", "telemetry", "ticket"):
            self.assertTrue(shots["refreshed"]["reportDetails"][key])
        self.assertTrue(shots["refreshed"]["inspectDetails"][0]["open"])
        self.assertEqual(shots["refreshed"]["reportFocus"], "run-1-writer")

    def test_refined_report_collapses_criteria_and_nested_original_output_with_exact_metrics(self):
        record = json.loads((self.runs / "1-writer.json").read_text())
        original = "Plan: implement add(a, b) in arithmetic.py.\n\nAcceptance criteria:\n- add(2, 3) returns 5.\n- preserve the signature."
        stream = self.runs / "1-plan.stream.jsonl"
        stream.write_text(json.dumps({"type": "result", "subtype": "success", "result": original}))
        record.update(run_id="1-plan", role="planner", stream_path=str(stream))
        (self.runs / "1-plan.json").write_text(json.dumps(record))
        responses = self.real_payloads()
        responses["/api/inspect/1"] = {"body": json.loads(self.request("GET", "/api/inspect/1")[1])}
        shots = self.page("#inspect/1", responses, [
            {"snapshot": "default"}, {"open": "[data-detail-key='run-1-plan']"}, {"snapshot": "evidence"},
            {"open": "[data-detail-key='original-1-plan']"},
            {"open": "[data-detail-key='criteria-1-plan']"},
            {"eval": "document.querySelector('[data-detail-key=original-1-plan] > summary').focus(); __app.loadInspect()"},
            {"snapshot": "expanded"},
        ], fake_timers=True)
        initial = shots["default"]
        run = next(r for r in initial["executionRuns"] if r["id"] == "1-plan")
        self.assertEqual(run["visible"].count("Plan: implement add(a, b) in arithmetic.py."), 1)
        self.assertNotIn("add(2, 3) returns 5", initial["visibleReport"])
        self.assertNotIn("Full public agent response", initial["inspect"])
        self.assertIn("Run details", initial["inspect"])
        self.assertTrue(run["originalNested"])
        self.assertFalse(initial["reportDetails"]["run-1-plan"])
        self.assertFalse(initial["reportDetails"]["original-1-plan"])
        self.assertFalse(initial["reportDetails"]["criteria-1-plan"])
        self.assertNotIn("preserve the signature", shots["evidence"]["visibleReport"])
        expected = responses["/api/inspect/1"]["body"]["report"]["accounting"]["runs"]
        for shown in initial["executionRuns"]:
            self.assertEqual(shown["tokens"], str(expected[shown["id"]]["processed_tokens"]))
            self.assertEqual(shown["duration"], str(expected[shown["id"]]["duration_ms"]["value"]))
            self.assertIn("Outcome: CLI success", shown["resources"])
        for key in ("run-1-plan", "original-1-plan", "criteria-1-plan"):
            self.assertTrue(shots["expanded"]["reportDetails"][key])
        self.assertEqual(shots["expanded"]["reportFocus"], "original-1-plan")
        self.assertIn("Done as recorded · Unverified", initial["visibleReport"])

    def test_refined_report_unknown_metrics_are_not_zero_or_matched_by_array_position(self):
        responses = self.real_payloads()
        report = json.loads(self.request("GET", "/api/inspect/1")[1])["report"]
        report["accounting"]["runs"] = {"different-run": {"processed_tokens": 123, "duration_ms": {"value": 123}}}
        responses["/api/inspect/1"] = {"body": {"report": report}}
        shot = self.page("#inspect/1", responses, [{"snapshot": "s"}])["s"]
        for run in shot["executionRuns"]:
            self.assertEqual(run["tokens"], "unknown")
            self.assertEqual(run["duration"], "unknown")
            self.assertIn("Processed tokens Not recorded", run["resources"])

    def test_inspect_from_overview_keeps_the_full_report_and_escape_returns(self):
        shots = self.page("", self.real_payloads(), [
            {"snapshot": "overview"}, {"click": "#overview a[data-inspect]"}, {"snapshot": "inspect"},
            {"key": "Escape"}, {"snapshot": "back"}])
        overview, inspect, back = shots["overview"], shots["inspect"], shots["back"]
        self.assertEqual(overview["current"], "Task #2 · Fixture 2")
        # The live record's pid (this test runner) is alive but is not its recorder: never green, no active line.
        self.assertEqual(overview["runState"], {"state": "idle", "text": "Ready"})
        self.assertIsNone(overview["chart"])
        self.assertEqual(overview["active"], [])
        self.assertEqual(overview["phase"], "Phase review-1 · unconfirmed")

        self.assertEqual(inspect["hash"], "#inspect/2")
        self.assertEqual(inspect["visible"], {"observability": False, "kanban": False, "inspect": True})
        self.assertEqual(inspect["focus"]["id"], "inspect-title")
        self.assertEqual(inspect["back"], "← Back to Observability")
        for text in ("Task #2 — Fixture 2", "review-1", "Completed runs", "Telemetry · Implementer · 2-writer",
                     "Usage by provider and model", "Usage by role", "requested gpt-5.5", "Task total",
                     "Cached share", "Cache write", "Est. list cost (not a charge)",
                     # Only requested (no reported id in the record): the Inspect model cell says so.
                     "Opus 5.5 (claude-opus-5-5) (requested; not reported)", "Activity unconfirmed"):
            self.assertIn(text, inspect["inspect"])
        self.assertEqual(inspect["inspectTables"], 3)

        self.assertEqual(back["hash"], "#observability")
        self.assertEqual(back["visible"], {"observability": True, "kanban": False, "inspect": False})
        self.assertEqual((back["focus"]["inspect"], back["focus"]["inPanel"]), ("2", "panel-observability"))

    def test_inspect_from_kanban_back_button_and_details_stay_open_across_polls(self):
        responses = self.real_payloads()
        shots = self.page("#kanban", responses, [
            {"snapshot": "kanban"}, {"click": '#lanes a[data-inspect="1"]'}, {"snapshot": "inspect"},
            {"open": 'details.run-telemetry[data-run-id="1-writer"]'}, {"eval": "__app.loadInspect()"},
            {"snapshot": "polled"},
            {"respond": "/api/observability", "with": {"status": 500, "body": {"error": "boom"}}},
            {"eval": "__app.loadInspect()"}, {"snapshot": "failed"},
            {"click": "#inspect-back"}, {"snapshot": "back"},
            {"click": "#tab-observability"}, {"snapshot": "observability"}])
        kanban = shots["kanban"]["kanban"]
        # No general Move control and no card editor: the footer holds only the stage's actions.
        self.assertEqual((kanban["cards"], kanban["inspectLinks"], kanban["edit"], kanban["move"]), (4, 4, 0, 0))
        self.assertTrue(kanban["footer"])
        self.assertNotIn("Mark Done", json.dumps(kanban["actions"]))
        self.assertFalse(kanban["filters"])
        self.assertEqual(shots["kanban"]["tabLabels"], ["Observability", "Tasks"])
        self.assertEqual(shots["inspect"]["back"], "← Back to Tasks")
        self.assertEqual({d["id"]: d["open"] for d in shots["polled"]["inspectDetails"]},
                         {"1-writer": True, "1-correction": False})
        failed = shots["failed"]
        self.assertIn("showing the last loaded report", failed["inspectMeta"])
        self.assertIn("Completed runs", failed["inspect"])
        back = shots["back"]
        self.assertEqual((back["hash"], back["visible"]["kanban"], back["visible"]["inspect"]), ("#kanban", True, False))
        self.assertEqual((back["focus"]["inspect"], back["focus"]["inPanel"]), ("1", "panel-kanban"))
        # Board feedback stays in Tasks and a healthy read leaves it hidden.
        self.assertEqual(shots["kanban"]["status"]["inPanel"], "panel-kanban")
        self.assertTrue(shots["kanban"]["status"]["hidden"])
        obs = shots["observability"]
        self.assertEqual(obs["status"]["count"], 1)
        self.assertEqual(obs["visible"], {"observability": True, "kanban": False, "inspect": False})
        self.assertTrue(obs["status"]["hidden"])  # effectively hidden with its panel
        self.assertTrue(shots["inspect"]["status"]["hidden"])


    def test_inspect_without_runs_missing_task_and_api_failure_are_calm(self):
        real = self.real_payloads()
        no_runs = self.page("#inspect/3", real, [{"snapshot": "s"}, {"key": "Escape"}, {"snapshot": "back"}])
        self.assertIn("Task #3 — Fixture 3", no_runs["s"]["inspect"])
        self.assertIn("No runs recorded for this task yet.", no_runs["s"]["inspect"])
        self.assertEqual(no_runs["back"]["hash"], "#kanban")
        missing = self.page("#inspect/99", real, [{"snapshot": "s"}])["s"]
        self.assertEqual(missing["inspect"], "Task #99 was not found on the board or in run records.")
        broken = dict(real, **{"/api/observability": {"status": 500, "body": {"error": "boom"}}})
        failed = self.page("#inspect/3", broken, [{"snapshot": "s"}])["s"]
        self.assertIn("Run records could not be loaded: boom", failed["inspect"])
        down = {"/api/observability": {"fail": True}, "/api/board": {"fail": True}}
        offline = self.page("#inspect/2", down, [{"snapshot": "s"},
                                                 {"respond": "/api/board", "with": real["/api/board"]},
                                                 {"respond": "/api/observability", "with": real["/api/observability"]},
                                                 {"click": "#inspect-body .inspect-retry"}, {"snapshot": "retried"}])
        self.assertTrue(offline["s"]["inspect"].startswith("Could not load this task: Failed to fetch"))
        self.assertIn("Try again", offline["s"]["inspect"])
        # Recoverable: Try again reads the task once more and shows it.
        self.assertIn("Task #2 — Fixture 2", offline["retried"]["inspect"])
        self.assertNotIn("Could not load", offline["retried"]["inspect"])
        overview = self.page("", broken, [{"snapshot": "s"}])["s"]
        self.assertIn("Run records could not be loaded: boom", overview["overview"])
        self.assertIsNone(overview["current"])
        self.assertEqual(overview["picker"]["singleState"], "unknown")  # unavailable activity stays unknown

    def test_scoped_reads_match_the_whole_board_and_observability(self):
        board = json.loads(self.request("GET", "/api/board")[1])
        whole = json.loads(self.request("GET", "/api/observability")[1])
        for task_id in ("1", "2", "3"):
            status, raw = self.request("GET", "/api/board/" + task_id)[:2]
            self.assertEqual(status, 200)
            card = json.loads(raw)["card"]
            expected = next(c for c in board["cards"] if str(c["id"]) == task_id)
            for key in ("id", "title", "status", "definition", "approvals", "final_review", "meta", "completion",
                        "followed_up_by", "board", "relations"):
                self.assertEqual(card[key], expected[key], (task_id, key))
            self.assertEqual("execution" in card, "execution" in expected)
            scoped = json.loads(self.request("GET", "/api/observability/" + task_id)[1])
            entry = next((v for v in whole["tasks"] if v["task_id"] == task_id), None)
            if entry is None:
                self.assertIsNone(scoped["task"])
            else:
                for key in ("summary", "phases", "title", "status"):
                    self.assertEqual(scoped["task"][key], entry[key], (task_id, key))
            # Every live run, for the header's run state, whichever task is open.
            self.assertEqual(sorted(r["run_id"] for r in scoped["live"]),
                             sorted(r["run_id"] for v in whole["tasks"] for r in v["live"]))
            self.assertEqual((scoped["available"], scoped["runs_dir"]), (True, whole["runs_dir"]))
        self.assertEqual(self.request("GET", "/api/board/99")[0], 404)
        self.assertIsNone(json.loads(self.request("GET", "/api/observability/99")[1])["task"])

    def test_inspect_reads_only_the_selected_task_and_shows_it_before_its_evidence(self):
        responses = self.real_payloads()
        report = json.loads(self.request("GET", "/api/inspect/2")[1])
        responses["/api/inspect/2"] = {"body": report, "delay": 600}
        shots = self.page("#inspect/2", responses, [{"snapshot": "early"}, {"wait": 800}, {"snapshot": "full"}])
        early, full = shots["early"], shots["full"]
        # The task, its definition and its controls are shown while its execution evidence is still loading.
        self.assertIn("Task #2 — Fixture 2", early["inspect"])
        self.assertIn("Preparation & readiness", early["inspect"])
        self.assertEqual(early["inspectMeta"], "Loading run records and execution evidence…")
        self.assertNotIn("ENGINEERING EXECUTION REPORT", early["inspect"])
        self.assertIn("ENGINEERING EXECUTION REPORT", full["inspect"])
        self.assertIn("Completed runs", full["inspect"])
        self.assertIn("Page refreshed", full["inspectMeta"])
        # Nothing on the critical path reads every card or every task's records.
        for path in ("/api/board", "/api/observability"):
            self.assertNotIn(path, full["fetches"])
        for path in ("/api/board/2", "/api/observability/2", "/api/inspect/2", "/api/tasks/2/readiness"):
            self.assertIn(path, full["fetches"])
        # The header's run state still covers every live run.
        self.assertEqual(full["runState"], {"state": "idle", "text": "Ready"})

    def test_input_on_the_early_display_survives_the_full_report(self):
        responses = self.real_payloads()
        responses["/api/inspect/2"] = {"body": json.loads(self.request("GET", "/api/inspect/2")[1]), "delay": 600}
        kept = ("(() => { const e = window.__editor; if (!e || !e.isConnected || document.activeElement !== e"
                " || e.value !== 'Typed while loading') throw Error('input discarded'); })()")
        shots = self.page("#inspect/2", responses, [
            # Opened on the card-only display, while the evidence is still loading: the editor is not lost.
            {"snapshot": "early"}, {"click": "#inspect-body .prep-open"}, {"wait": 1500}, {"snapshot": "editor"},
            # A refresh that lands while someone types never replaces the field under them ...
            {"eval": "void window.__app.loadInspect()"},  # not awaited: it is still loading while they type
            {"type": "#inspect-body .prep-input", "text": "Typed while loading"},
            {"eval": "window.__editor = document.activeElement"},
            {"wait": 900}, {"eval": kept}, {"snapshot": "typing"},
            # ... and runs once they leave it, keeping what they typed.
            {"eval": "document.activeElement.blur()"}, {"wait": 900},
            {"eval": "(() => { const e = document.querySelector('#inspect-body .prep-input');"
                     " if (e === window.__editor || e.value !== 'Typed while loading') throw Error('draft lost'); })()"},
            {"snapshot": "after"}])
        self.assertEqual(shots["early"]["inspectMeta"], "Loading run records and execution evidence…")
        self.assertIn("ENGINEERING EXECUTION REPORT", shots["editor"]["inspect"])
        self.assertIn("Scope summary", shots["editor"]["inspect"])
        self.assertEqual(shots["typing"]["inspectMeta"], shots["editor"]["inspectMeta"])  # not redrawn
        self.assertIn("Scope summary", shots["after"]["inspect"])
        self.assertNotEqual(shots["after"]["inspectMeta"], shots["editor"]["inspectMeta"])  # the held refresh ran
        self.assertEqual(shots["after"]["fetches"]["/api/inspect/2"], 4)

    def test_switching_inspected_task_does_not_wait_for_the_previous_one(self):
        responses = self.real_payloads()
        responses["/api/inspect/2"] = {"body": json.loads(self.request("GET", "/api/inspect/2")[1]), "delay": 1200}
        shots = self.page("#inspect/2", responses, [
            {"eval": "location.hash = '#inspect/3'"}, {"wait": 200}, {"snapshot": "switched"},
            {"wait": 1300}, {"snapshot": "settled"}])
        for name in ("switched", "settled"):
            shot = shots[name]
            self.assertEqual(shot["hash"], "#inspect/3")
            self.assertIn("Task #3 — Fixture 3", shot["inspect"], name)
            self.assertNotIn("Fixture 2", shot["inspect"], name)  # the earlier, slower read never lands
        self.assertIn("No runs recorded for this task yet.", shots["settled"]["inspect"])

    def test_scope_unverified_usage_stays_labelled_in_inspect(self):
        usage = {"input_tokens": 100, "cached_input_tokens": 20, "cache_write_input_tokens": 0, "output_tokens": 7}
        record = rec.build_record(
            task_id="4", run_id="4-resumed", role="reviewer", model_requested="gpt-5.5", provider="codex",
            events=[{"type": "turn.completed", "usage": usage}], exit_code=0, wall_duration_ms=1000,
            started_at="2026-10-01T00:00:00Z", ended_at=None,
            argv=["codex", "exec", "--json", "-m", "m", "resume", "old"], stream_path=None, api_key_env_present=False)
        (self.runs / "4-resumed.json").write_text(json.dumps(record))
        shot = self.page("#inspect/4", self.real_payloads(), [{"open": "details.run-telemetry"}, {"snapshot": "s"}])["s"]
        self.assertIn("Reported, scope unverified", shot["inspect"])
        self.assertIn("Cumulativeunknown", shot["inspect"])  # label and value cells, joined by textContent


BROWSER_HARNESS = Path(__file__).resolve().parent.parent / "browser_harness.js"  # the packaged production asset


def chrome_path() -> str | None:
    """HARMONY_CHROME_PATH, else an installed Chrome or Chromium. The harness needs Node 22+ (global WebSocket)."""
    probe = subprocess.run(["node", "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"],
                           capture_output=True) if shutil.which("node") else None
    if not probe or probe.returncode:
        return None
    candidates = [os.environ.get("HARMONY_CHROME_PATH"),
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Chromium.app/Contents/MacOS/Chromium",
                  *(shutil.which(name) for name in ("google-chrome", "google-chrome-stable", "chromium",
                                                    "chromium-browser"))]
    return next((c for c in candidates if c and os.access(c, os.X_OK)), None)


CHROME = chrome_path()
CHROME_UNAVAILABLE = 77  # browser_harness.js: Chrome itself never started, so nothing was rendered


def queue_read(board: dict) -> dict:
    """What /api/queue answers beside this canned whole board: the same queue view it carries."""
    return {"body": {"ok": True, "queue": board["body"].get("queue")}}


def run_browser(test: unittest.TestCase, chrome: str | None = None, timeout: int = 180, **harness) -> dict:
    """Run the Chrome harness. A machine that cannot start Chrome (a sandboxed run) skips, naming why: a skip here
    means this check did not run, not that the layout passed. A page that fails still fails."""
    if harness.get("origin") and "operatorAccess" not in harness:
        httpd = getattr(test, "httpd", None)
        if httpd and harness["origin"] == httpd.url:
            harness["operatorAccess"] = httpd.operator_token
        else:
            harness["operatorAccess"] = operator_access(harness["origin"])
    done_ = subprocess.run(["node", str(BROWSER_HARNESS)], capture_output=True, text=True, timeout=timeout,
                           input=json.dumps({"chrome": chrome or CHROME, **harness}))
    if done_.returncode == CHROME_UNAVAILABLE:
        test.skipTest("Chrome could not start here, so this browser check did not run: "
                      + done_.stderr.strip().splitlines()[0][:300])
    test.assertEqual(done_.returncode, 0, done_.stderr[-3000:])
    return json.loads(done_.stdout)


def operator_access(origin):
    from urllib.parse import unquote, urlsplit
    from harmony.codex_bridge import active_companions, operator_page

    target = urlsplit(origin)
    if target.hostname not in ("127.0.0.1", "localhost"):
        return None
    registration = next((row for row in active_companions() if row["port"] == target.port), None)
    if registration:
        uri = urlsplit(operator_page(registration))
        if uri.scheme == "file":
            match = re.search(r"#access=([A-Za-z0-9_-]{43})", Path(unquote(uri.path)).read_text())
            return match[1] if match else None
    return None


class ChromeLaunchFailure(unittest.TestCase):
    """A browser that cannot start is told apart from a page that fails, using a stand-in for Chrome."""

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_chrome_killed_before_devtools_is_retried_then_reported_as_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            marks, chrome = Path(tmp) / "launches", Path(tmp) / "chrome"
            chrome.write_text(f'#!/bin/sh\necho launched >> "{marks}"\nkill -ABRT $$\n')
            chrome.chmod(0o755)
            done_ = subprocess.run(["node", str(BROWSER_HARNESS)], capture_output=True, text=True, timeout=60,
                                   input=json.dumps({"chrome": str(chrome), "static": {}, "responses": {}, "steps": []}))
            self.assertEqual(done_.returncode, CHROME_UNAVAILABLE, done_.stderr)
            self.assertIn("chrome exited SIGABRT", done_.stderr)  # the signal, not "null"
            self.assertEqual(len(marks.read_text().splitlines()), 2)
            with self.assertRaises(unittest.SkipTest) as skipped:
                run_browser(self, chrome=str(chrome), static={}, responses={}, steps=[])
            self.assertIn("did not run", str(skipped.exception))

    @unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available")
    def test_profile_removal_waits_for_the_owned_browser_to_close(self):
        """A late close notification must not turn successful browser work into an ENOTEMPTY failure."""
        with tempfile.TemporaryDirectory() as tmp:
            preload, marks = Path(tmp) / "late-close.cjs", Path(tmp) / "profiles.json"
            preload.write_text(r'''
const fs = require("fs"), cp = require("child_process");
const spawn = cp.spawn, remove = fs.rmSync, profiles = new Map();
cp.spawn = function(command, args, options) {
  const child = spawn.call(this, command, args, options);
  const arg = args.find(v => v.startsWith("--user-data-dir="));
  if (!arg) return child;
  const profile = arg.slice("--user-data-dir=".length);
  profiles.set(profile, {pid: child.pid, closed: false});
  fs.writeFileSync(__MARKS__, JSON.stringify([...profiles.entries()]));
  const emit = child.emit;
  child.emit = function(event, ...values) {
    if (event !== "close") return emit.call(this, event, ...values);
    setTimeout(() => {
      profiles.get(profile).closed = true;
      emit.call(this, event, ...values);
    }, 1800);
    return true;
  };
  return child;
};
fs.rmSync = function(target, options) {
  if (profiles.has(String(target)) && !profiles.get(String(target)).closed) {
    const error = new Error("ENOTEMPTY: profile removal before owned Chrome closed");
    error.code = "ENOTEMPTY";
    throw error;
  }
  return remove.call(this, target, options);
};
'''.replace("__MARKS__", json.dumps(str(marks))))
            try:
                with mock.patch.dict(os.environ, {"NODE_OPTIONS": f"--require={preload}"}):
                    result = run_browser(self, static={}, responses={}, steps=[])
                self.assertEqual(result["errors"], [])
                self.assertTrue(marks.is_file())
                self.assertTrue(all(not Path(profile).exists() for profile, _ in json.loads(marks.read_text())))
            finally:
                # On the negative control the harness already signalled its browser;
                # remove only its recorded temporary profile after that process exits.
                for profile, state in json.loads(marks.read_text()) if marks.exists() else []:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        try:
                            os.kill(state["pid"], 0)
                        except ProcessLookupError:
                            shutil.rmtree(profile, ignore_errors=True)
                            break
                        time.sleep(.05)


@unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class TaskSelectorRendered(unittest.TestCase):
    """The task selector as laid out and operated in real Chrome: jsdom has no layout or native controls.
    Screenshots, as evidence for review, go to HARMONY_BROWSER_EVIDENCE, else to the checkout's ignored
    .workflow/browser-evidence/task-selector when .workflow exists, else nowhere."""

    DESKTOP, NARROW, SMALLEST = {"width": 1280, "height": 800}, {"width": 390, "height": 844}, \
        {"width": 320, "height": 640}
    LONG_NAME = "Eleven: simplify Observability task selection so the full name wraps below the selector"

    def browser(self, responses: dict, steps: list) -> dict:
        static = Path(__file__).parents[1] / "static"
        files = {"/" + p.name: p.read_text() for p in static.iterdir() if p.suffix in (".html", ".js", ".css", ".json")}
        workflow = Path(__file__).parents[3] / ".workflow"  # the checkout's ignored operational directory
        evidence = os.environ.get("HARMONY_BROWSER_EVIDENCE") or (
            str(workflow / "browser-evidence" / "task-selector") if workflow.is_dir() else None)
        steps =[s for s in steps if "screenshot" not in s or evidence]
        for s in steps:
            if "screenshot" in s:
                s["screenshot"] = str(Path(evidence) / s["screenshot"])
        out = run_browser(self, static=files, responses=responses, steps=steps)
        self.assertEqual(out["errors"], [])
        return out["snapshots"]

    @staticmethod
    def refresh(responses: dict) -> list:
        return [{"respond": "/api/observability", "with": responses["/api/observability"]},
                {"respond": "/api/board", "with": responses["/api/board"]},
                {"eval": "loadObservability()"}]

    def assert_fits(self, shot: dict, name: str) -> None:
        width = shot["viewport"]["width"]
        self.assertLessEqual(shot["pageScrollWidth"], width, f"{name}: page scrolls sideways")
        for part, box in shot["boxes"].items():
            if box["shown"]:
                self.assertGreaterEqual(box["left"], 0, f"{name}: {part}")
                self.assertLessEqual(box["right"], width, f"{name}: {part} overflows")

    def assert_name_below(self, shot: dict, control: str, name: str) -> None:
        boxes = shot["boxes"]
        self.assertTrue(boxes[control]["shown"] and boxes["current-heading"]["shown"], name)
        self.assertGreaterEqual(boxes["current-heading"]["top"], boxes[control]["bottom"] - 0.5, f"{name}: name not below")
        self.assertLessEqual(abs(boxes["current-heading"]["left"] - boxes["task-picker-label"]["left"]), 0.5,
                             f"{name}: name not aligned with the selector row")

    def test_layout_at_desktop_and_narrow_widths_for_zero_one_and_several_tasks(self):
        fleet = CompanionPage.selector_fleet
        key = "harmony.observability.task"
        for label, viewport in (("desktop", self.DESKTOP), ("narrow", self.NARROW), ("smallest", self.SMALLEST)):
            with self.subTest(label):
                shots = self.browser(fleet(), [
                    {"viewport": viewport}, {"goto": "#observability", "storage": {key: "11"}},
                    {"eval": "const s=document.getElementById('task-select');s.value='11';s.dispatchEvent(new Event('change'));"}, {"snapshot": "several"}, {"screenshot": f"{label}-several.png"},
                    *self.refresh(fleet(ids=(9,), eight_running=False)),
                    {"waitFor": "!document.getElementById('task-single').hidden"},
                    {"snapshot": "one"}, {"screenshot": f"{label}-one.png"},
                    *self.refresh(fleet(ids=(), eight_running=False)),
                    {"waitFor": "document.getElementById('task-single').dataset.state === 'completed'"},
                    {"snapshot": "last"}, {"screenshot": f"{label}-last-completed.png"},
                    *self.refresh(payloads([], [])),
                    {"waitFor": "document.getElementById('task-single').dataset.state === 'empty'"},
                    {"snapshot": "zero"}, {"screenshot": f"{label}-zero.png"}])
                several, one, last, zero = shots["several"], shots["one"], shots["last"], shots["zero"]
                for name, shot in shots.items():
                    self.assert_fits(shot, f"{label} {name}")
                # Several: a list of numbers only, the restored choice, its full name wrapping below.
                self.assertEqual(several["options"], [["8", "#8"], ["9", "#9"], ["11", "#11"]])
                self.assertEqual((several["value"], several["boxes"]["task-single"]["shown"]), ("11", False))
                self.assertEqual(several["boxes"]["task-name"]["text"], self.LONG_NAME)
                self.assert_name_below(several, "task-select", label)
                self.assertTrue(several["current"].startswith("Task #11 · "))
                if viewport["width"] < 600:
                    self.assertGreater(several["boxes"]["current-heading"]["lines"], 1, f"{label}: long name not wrapped")
                # One: plain number text, no list, name below it.
                self.assertFalse(one["boxes"]["task-select"]["shown"])
                self.assertEqual(one["boxes"]["task-single"]["text"], "#9")
                self.assertEqual(one["boxes"]["task-name"]["text"], "Nine")
                self.assert_name_below(one, "task-single", label)
                self.assertEqual(one["current"], "Task #9 · Nine")
                # No active task: the last completed one, visibly labelled, its name below.
                self.assertFalse(last["boxes"]["task-select"]["shown"])
                self.assertEqual((last["boxes"]["task-picker-label"]["text"], last["boxes"]["task-single"]["text"],
                                  last["boxes"]["task-name"]["text"]), ("Last completed", "#5", "Five"))
                self.assert_name_below(last, "task-single", label)
                self.assertEqual(last["current"], "Task #5 · Five")
                # Zero, with no completed history either: the calm empty state only.
                self.assertFalse(zero["boxes"]["task-select"]["shown"])
                self.assertFalse(zero["boxes"]["task-name"]["shown"])
                self.assertEqual(zero["boxes"]["task-single"]["text"], "No active tasks")
                self.assertIsNone(zero["current"])

    def test_native_keyboard_reaches_operates_and_keeps_focus_through_transitions(self):
        fleet = CompanionPage.selector_fleet
        value = lambda v: f"document.getElementById('task-select').value === '{v}'"  # noqa: E731
        # Real Tab presses from the top of the page reach the list.
        steps =[{"viewport": self.DESKTOP}, {"goto": "#observability"}, {"tabUntil": "task-select"},
                 {"snapshot": "reached"},
                  {"screenshot": "desktop-keyboard-focus.png"},
                  # Typing a number selects it on every platform, without opening the list.
                  {"type": "#9"}, {"waitFor": value("9")}, {"snapshot": "down"},
                  {"eval": "new Promise((r) => setTimeout(r, 1100))"},  # the typeahead buffer resets
                  {"type": "#11"}, {"waitFor": value("11")}, {"snapshot": "typed"},
                  # Arrow keys step a closed list except on macOS, where they open the native menu,
                  # which the DevTools protocol cannot drive.
                  *([] if sys.platform == "darwin" else
                    [{"key": "ArrowUp"}, {"waitFor": value("9")}, {"snapshot": "arrow"}]),
                  {"eval": "new Promise((r) => setTimeout(r, 1100))"},
                  {"type": "#9"}, {"waitFor": value("9")},
                  # A refresh with the same tasks leaves focus and the choice in the list.
                  *self.refresh(fleet()), {"snapshot": "refreshed"},
                  # Down to one task while the list has focus: focus moves to the number shown, not the page.
                  *self.refresh(fleet(ids=(9,), eight_running=False)),
                  {"waitFor": "!document.getElementById('task-single').hidden"}, {"snapshot": "one"},
                  {"key": "Tab", "shift": True}, {"key": "Tab"}, {"snapshot": "after_tabs"},
                  *self.refresh(fleet(ids=(9, 11))),
                  {"waitFor": "!document.getElementById('task-select').hidden"}, {"snapshot": "several_again"}]
        shots = self.browser(fleet(), steps)
        reached = shots["reached"]
        self.assertEqual((reached["focus"]["id"], reached["value"]), ("task-select", "8"))
        self.assertTrue(reached["focus"]["focusVisible"] and reached["focus"]["outline"], "no visible focus ring")
        down, typed = shots["down"], shots["typed"]
        self.assertEqual((down["value"], down["stored"], down["current"]), ("9", "9", "Task #9 · Nine"))
        self.assertEqual(down["focus"]["id"], "task-select")
        self.assertEqual((typed["value"], typed["stored"], typed["boxes"]["task-name"]["text"]),
                         ("11", "11", self.LONG_NAME))
        self.assertTrue(typed["current"].startswith("Task #11 · "))
        if "arrow" in shots:
            self.assertEqual((shots["arrow"]["value"], shots["arrow"]["current"]), ("9", "Task #9 · Nine"))
        refreshed = shots["refreshed"]
        self.assertEqual((refreshed["focus"]["id"], refreshed["value"], refreshed["current"]),
                         ("task-select", "9", "Task #9 · Nine"))
        one = shots["one"]
        self.assertEqual((one["focus"]["id"], one["boxes"]["task-single"]["text"]), ("task-single", "#9"))
        # The plain number is not a tab stop (tabindex -1): Tab order skips it and stays within the page.
        self.assertNotEqual(shots["after_tabs"]["focus"]["id"], "task-single")
        self.assertNotEqual(shots["after_tabs"]["focus"]["tag"], "body")
        again = shots["several_again"]
        self.assertEqual((again["value"], again["options"]), ("9", [["9", "#9"], ["11", "#11"]]))


# -- a readable Engineering Execution Report (Task #80) ------------------------------------------------------------
# Low-level material every scenario records, which the default view must keep out of sight but never delete.
HIDDEN = {"edit excerpt": "BEFORE_EXCERPT_7f", "command": "/opt/homebrew/bin/python3", "temporary path": "/private/var/folders/zz",
          "permission rule": "Edit(harmony/task-board/**)", "model identity": "claude-opus-5-5 (reported)",
          "adapter diagnostic": "ADAPTER_DIAGNOSTIC claude 2.1.3", "tool output": "TOOL_OUTPUT_LINE"}
SUMMARY_HEADINGS = ("Where it stands", "Review & verification", "Next step")
# Readiness problems a completed task always has: what a new run would need after Reopen, never an execution failure.
DONE_PREFLIGHT = {"state": "the task is DONE; Reopen it first",
                  "graph": "RELEASE_ALREADY_COMPLETED: the task graph's release is already completed"}
TASK79_BRIEF = ("QUEUE ONLY — origin /opt/harmony-fixture/example/Harmony-dev. Finish Kanban card actions, cancellation and status cleanup "
                "so each card offers only the controls its recorded state allows. Acceptance: cards never offer Start while "
                "a run is active; cancellation stays pending until nothing runs; DEEP_BRIEF_DETAIL every status badge comes "
                "from the ticket; verify desktop and narrow layouts. Separate from #70. Backlog / To Do only; no "
                "implementation/model run authorized.")
# The user-supplied Task75 report, as recorded while its writer ran (.workflow/tickets/75.json and executions/75.json
# at IMPLEMENTING): the real brief, its one criterion, the approved and superseded execution offers with their full
# role, permission and validation configuration, and readiness diagnostics. Only the run's live telemetry is canned.
TASK75_BRIEF = (
    "QUEUE ONLY — origin /opt/harmony-fixture/project. Observability main content is noticeably narrower than "
    "Tasks when switching tabs. Make their main content areas use consistent available width and horizontal alignment; "
    "this concerns view content, not tab-button widths. Preserve responsive behavior. Acceptance when separately "
    "authorized: verify both views at desktop and narrow sizes, consistent content geometry/alignment and no responsive "
    "regressions. No implementation, model/provider runs, task graphs, commits or release authorized by intake. Keep "
    "BACKLOG / Next (To Do); preserve Task #74 and existing work. Existing scopes inspected: no matching queued task.")
TASK75_CRITERION = ("Acceptance when separately authorized: verify both views at desktop and narrow sizes, consistent "
                    "content geometry/alignment and no responsive regressions. No implementation, model/provider runs, "
                    "task graphs, commits or release authorized by intake.")
TASK75_SUITES = ("test_task_readiness.py", "test_task_kickoff.py", "test_companion_ui.py", "test_approval_placement.py",
                 "test_execution_lock_order.py", "test_task_continuation.py", "test_preparation_journey.py")
TASK75_COMMANDS = [f"python3 -B -m unittest discover -s harmony/task-board/tests -p {suite}" for suite in TASK75_SUITES]
TASK75_JSDOM = NODE_PATH
TASK75_WRITER_PERMISSION = ("Claude acceptEdits (file edits in this checkout, release PR guard loaded); shell commands "
                            "allowed: " + "; ".join(TASK75_COMMANDS) + ". Temporary directories and loopback follow "
                            "Claude Code's own sandbox settings, unchanged")
# Configuration density the supplied Task75 report showed in its main view: out of the default view, never out of
# the record.
TASK75_DENSE = {"permission profile": "Codex permission profile (project read-only", "jsdom path": TASK75_JSDOM,
                "validation command": "-p test_execution_lock_order.py", "reviewer model": "gpt-6.1-sol",
                "binding token": "t6.8533daa6eb737a44-g-none", "provenance": "Saved by a human by ui",
                "readiness diagnostic": "codex-cli 0.98.0 at /opt/homebrew/bin/codex"}


def task75_offer(sha: str, unattended: bool) -> dict:
    roles = {"writer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"},
             "reviewer": {"provider": "codex", "model": "gpt-6.1-sol", "effort": "low"},
             "correction": {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"}}
    offer = {"execution_sha": sha, "workflow": "selected-task/v1", "scope": TASK75_BRIEF,
             "acceptance_criteria": [TASK75_CRITERION], "correction_ceiling": 2, "roles": roles,
             "sources": {**{role: {"provider": "project", "model": "project", "effort": "project"} for role in roles},
                         "correction_ceiling": "project", "validation": "project"},
             "validation": {"commands": TASK75_COMMANDS, "jsdom_path": TASK75_JSDOM},
             "permissions": {"writer": "writer: " + TASK75_WRITER_PERMISSION,
                             "reviewer": "reviewer: Codex permission profile (project read-only, temporary directories "
                                         "writable, loopback network only); runs the validation suites named in its prompt",
                             "correction": "correction: " + TASK75_WRITER_PERMISSION}}
    if unattended:
        offer["unattended"] = {"validation_retries": 2, "recovery_retries": 2}
    return offer


def task75_approvals() -> list:
    common = {"task_id": 75, "action": "task_execute", "gate_id": "task_execute", "via": "preparation",
              "requested_by": "ui", "evidence": [], "resolves_blocker": None,
              "scope": "authorize one run of the task's selected-task workflow for exactly the offered scope, acceptance "
                       "criteria and role settings; grants no release, commit, merge or publication",
              "summary": "Approve execution of the selected-task/v1 workflow (request only; Start runs it): " + TASK75_BRIEF}
    return [{**common, "id": "75-task_execute-1", "binding_token": "t5.8533daa6eb737a44-g-none",
             "content_ref": "execution 90cf63127a0c51f5", "requested_at": "2026-10-30T06:57:04Z",
             "state": "superseded", "effective_state": "superseded", "execution_offer": task75_offer("90cf63127a0c51f5", False),
             "decision": {"decision": "superseded", "at": "2026-11-02T22:45:41Z", "by": "ui", "by_request": "75-task_execute-2"}},
            {**common, "id": "75-task_execute-2", "binding_token": "t6.8533daa6eb737a44-g-none",
             "content_ref": "execution bd36ed0da7f58217", "requested_at": "2026-11-02T22:45:41Z",
             "state": "approved", "effective_state": "approved", "execution_offer": task75_offer("bd36ed0da7f58217", True),
             "decision": {"decision": "approve", "at": "2026-11-02T22:45:53Z", "by": "ui", "via": "companion", "note": None,
                          "binding_token": "t6.8533daa6eb737a44-g-none"}}]


def task75_readiness() -> dict:
    return {"ready": True, "checks": [
        {"id": "definition", "label": "scope and acceptance criteria", "state": "ok",
         "detail": "recorded; reviewed by ui at 2026-10-30T06:56:11Z via companion", "remedy": "nlh task prepare"},
        {"id": "execution", "label": "execution configuration", "state": "ok",
         "detail": "selected-task/v1 · correction ceiling 2 · validation: " + "; ".join(TASK75_COMMANDS),
         "remedy": "harmony.json execution"},
        {"id": "writer", "label": "writer adapter", "state": "ok",
         "detail": "claude 2.1.3 at /opt/homebrew/bin/claude · claude-opus-5-5 · effort medium", "remedy": "nlh doctor"},
        {"id": "reviewer", "label": "reviewer adapter", "state": "ok",
         "detail": TASK75_DENSE["readiness diagnostic"] + " · gpt-6.1-sol · effort low", "remedy": "nlh doctor"},
        {"id": "browser", "label": "browser checks", "state": "ok", "detail": "jsdom at " + TASK75_JSDOM,
         "remedy": "set HARMONY_JSDOM_PATH"},
        {"id": "permissions", "label": "permissions", "state": "ok",
         "detail": "writer: " + TASK75_WRITER_PERMISSION, "remedy": "harmony.json execution.permissions"}]}


def report_check(run_id, role, result, summary):
    return {"run_id": run_id, "role": role, "result": result, "summary": summary, "basis": "unittest summary line",
            "source": {"path": f"/tmp/runs/{run_id}.stream.jsonl", "line": 9}}


def report_run(run_id, role, minute, *, review=None, issues=(), narrative="Recorded the work.") -> dict:
    source = {"path": f"/tmp/runs/{run_id}.stream.jsonl", "line": 4}
    actions = [{"kind": "edit", "file": "/opt/harmony-fixture/example/Harmony-dev/harmony/task-board/static/styles.css",
                "status": "tool_confirmed", "before": HIDDEN["edit excerpt"], "after": ".shell { width: 100% }", "source": source},
               {"kind": "command", "command": HIDDEN["command"] + " -B -m unittest TMPDIR=" + HIDDEN["temporary path"],
                "status": "tool_confirmed", "exit_code": 0, "output": HIDDEN["tool output"], "source": source}]
    return {"run_id": run_id, "role": role, "provider": "claude", "started_at": T(minute, 0),
            "model": {"requested": {"value": "claude-opus-5-5"}, "reported": {"value": ["claude-opus-5-5"]}},
            "outcome": {"cli": {"value": "success", "exit_code": 0},
                        **({"review": {"value": review, "source": "verdict file"}} if review else {})},
            "actions": actions if role in ("writer", "correction") else [], "checks": [],
            "issues": [{"text": text, "source": {"path": source["path"], "line": 7}} for text in issues],
            "narrative": {"text": narrative, "source": source}, "evidence": [], "gaps": [],
            "permission_rules": [HIDDEN["permission rule"]]}


def report_scenario(name: str) -> tuple[int, dict]:
    """One task's canned board card, execution report, records and readiness, as the server returns them."""
    task_id = {"task79": 79, "task75": 75, "blocked": 81, "pending": 82, "running": 83, "incomplete": 84,
               "superseded": 85, "rerun": 86, "skipped": 87, "unskipped": 88}[name]
    brief = {"task79": TASK79_BRIEF, "task75": TASK75_BRIEF}.get(
        name, f"Make scenario {name} readable in Inspect for the people who decide what happens next. Keep every record "
              "retained, list each technical diagnostic and validation command in full, and preserve the provenance of "
              "every field exactly as it is recorded today. DEEP_BRIEF_DETAIL.")
    status = {"task79": "DONE", "task75": "IMPLEMENTING", "running": "IMPLEMENTING", "blocked": "IMPLEMENTING",
              "superseded": "REVIEW", "rerun": "REVIEW", "skipped": "REVIEW", "unskipped": "REVIEW"}.get(name, "BACKLOG")
    complete = name != "incomplete"
    item = card(task_id, {"blocked": "Blocked", "running": "In Progress", "task75": "In Progress"}.get(
        name, "Done" if status == "DONE" else "Next"), status=status, title=f"Scenario {name}")
    criteria = [TASK75_CRITERION] if name == "task75" else ["The report is readable."] if complete else None
    item.update(details=brief, approvals=[], definition={
        "scope": {"summary": brief}, "acceptance_criteria": criteria,
        "provenance": {"origin": "preparation", "reviewed": True, "by": "ui", "at": "2026-10-30T06:56:11Z", "via": "companion"}
        if name == "task75" else {"origin": "agent_intake", "by": "codex-intake", "at": T(0, 0)}, "complete": complete,
        "missing": [] if complete else ["acceptance_criteria"], "proposals": [],
        "next_step": None if complete else "Not ready for Start: acceptance criteria missing."})
    item["meta"] = {"next_action": {"value": "Wait for the user's API key, then resume the correction.", "source": "board"}
                    if name == "blocked" else {"value": "unknown", "source": "unknown"}}
    runs, checks, reviews, live_runs = [], [], [], []
    if name == "task79":
        runs = [report_run("79-w1-implement", "writer", 1, narrative="Finished the card actions.")]
        checks = [report_check("79-w1-implement", "writer", "pass", "Ran 52 tests — OK")]
        item["completion"] = {"label": "Completed by Codex", "verified": False, "kind": "codex"}
    elif name == "task75":
        item["approvals"] = task75_approvals()
        item["meta"]["approval"] = "approved"
        live_runs = [live("75-w1-implement-5f32e560", "claude", "writer", "2026-11-02T22:45:53Z",
                          model="claude-opus-5-5", active=True)]
        item["execution"] = {"state": "running", "label": "Running", "active": True, "node": "implement",
                             "run_id": "75-w1-implement-5f32e560", "workflow_id": "75-w1",
                             "recorder_activity": [{"role": "writer", "state": "running", "telemetry_state": {"state": "fresh"}}]}
    elif name in ("superseded", "rerun"):
        # A review passed after failures: only a later passing run of the same command resolves a failed check.
        rerun = name == "rerun"
        runs = [report_run(f"{task_id}-w1-implement", "writer", 1), report_run(f"{task_id}-w1-review-1", "reviewer", 2, review="pass")]
        runs[0]["actions"].append({"kind": "command", "command": "python3 -B -m unittest test_layout", "status": "failed",
                                   "exit_code": 1, "output": "FAILED", "source": runs[0]["narrative"]["source"]})
        runs[0]["issues"].append({"text": "Command failed (exit 1): python3 -B -m unittest test_layout",
                                  "source": runs[0]["narrative"]["source"]})
        checks = [{**report_check(f"{task_id}-w1-implement", "writer", "fail", "UNRESOLVED_FAILURE test_layout 1 failed"),
                   "command": "python3 -B -m unittest test_layout"}]
        if rerun:
            runs[0]["actions"].append({**runs[0]["actions"][-1], "status": "tool_confirmed", "exit_code": 0, "output": "OK"})
            checks.append({**report_check(f"{task_id}-w1-implement", "writer", "pass", "test_layout OK"),
                           "command": "python3 -B -m unittest test_layout"})
        reviews = [{"run_id": f"{task_id}-w1-review-1", "verdict": "pass", "basis": "verdict file"}]
    elif name in ("skipped", "unskipped"):
        # A required browser suite skipped, then another check ran. With no outcome panel, only the summary names it;
        # only a later skip-free passing run of the same command clears it.
        runs = [report_run(f"{task_id}-w1-implement", "writer", 1), report_run(f"{task_id}-w1-review-1", "reviewer", 2, review="pass")]
        checks = [{**report_check(f"{task_id}-w1-implement", "writer", "pass", "40 tests · OK (skipped=3) SKIPPED_BROWSER_SUITE"),
                   "command": "python3 -B -m unittest test_companion_ui"},
                  {**report_check(f"{task_id}-w1-implement", "writer", "pass", "12 tests · OK"),
                   "command": "python3 -B -m unittest test_task_kickoff"}]
        if name == "unskipped":
            checks.append({**report_check(f"{task_id}-w1-review-1", "reviewer", "pass", "40 tests · OK"),
                           "command": "python3 -B -m unittest test_companion_ui"})
        reviews = [{"run_id": f"{task_id}-w1-review-1", "verdict": "pass", "basis": "verdict file"}]
    elif name == "blocked":
        runs = [report_run("81-w1-implement", "writer", 1),
                report_run("81-w1-review-1", "reviewer", 2, review="fail", issues=["The export still drops the header row."])]
        checks = [report_check("81-w1-implement", "writer", "fail", "test_export: 1 failed")]
        reviews = [{"run_id": "81-w1-review-1", "verdict": "fail", "basis": "verdict file"}]
        item["meta"]["blocker"] = {"shown": True, "value": "Waiting on the user's API key", "source": "blocker"}
    elif name == "pending":
        item["approvals"] = [{"id": "82-task_execute-1", "action": "task_execute", "gate_id": "task_execute",
                              "binding_token": "exact-binding", "effective_state": "pending", "scope": "Bound scope",
                              "summary": "Approve execution of the selected-task/v1 workflow", "evidence": [],
                              "execution_offer": {"acceptance_criteria": [], "roles": {}}}]
        item["meta"].update(approval="pending", approval_action="task_execute",
                            next_action={"value": "Review the request", "source": "approval_request"})
    elif name == "running":
        runs = [report_run("83-w1-plan", "planner", 1)]
        live_runs = [live("83-w1-implement", "claude", "writer", T(2, 0), active=True)]
        item["execution"] = {"state": "running", "label": "Running", "active": True, "node": "implement",
                             "run_id": "83-w1-implement", "workflow_id": "83-w1",
                             "recorder_activity": [{"role": "writer", "state": "running", "telemetry_state": {"state": "fresh"}}]}
    report = {"task_id": task_id, "objective": brief, "acceptance_criteria": criteria or ["The report is readable."], "runs": runs,
              "checks": checks, "reviews": reviews, "gaps": ["Codex token usage was not recorded."],
              "changes": [{"file": "harmony/task-board/static/styles.css", "kind": "edit", "before": HIDDEN["edit excerpt"],
                           "after": ".shell { width: 100% }"}] if runs else [],
              "basis": "From captured streams.", "accounting": {"runs": {}, "task_processed_tokens": None}, "records": {},
              "blocker": "Waiting on the user's API key" if name == "blocked" else None}
    readiness = task75_readiness() if name == "task75" else {"ready": complete, "checks": [
        {"id": "adapter", "label": "provider adapter", "state": "ok", "detail": HIDDEN["adapter diagnostic"], "remedy": "nlh doctor"},
        {"id": "definition", "label": "scope and acceptance criteria", "state": "ok" if complete else "problem",
         "detail": "recorded" if complete else "acceptance criteria missing", "remedy": "nlh task prepare"}]}
    if name == "task79":  # what the server reports for a DONE task: a restart preflight, not an execution failure
        readiness["ready"] = False
        readiness["checks"] += [
            {"id": "state", "label": "task state", "state": "problem", "detail": DONE_PREFLIGHT["state"],
             "remedy": "resolve the blocker, Reopen or wait for cancellation to settle"},
            {"id": "graph", "label": "task graph", "state": "problem", "detail": DONE_PREFLIGHT["graph"],
             "remedy": "inspect the task graph in Inspect; it is never rewritten by a readiness check"}]
    elif name == "incomplete":  # a material problem whose detail is a full permission and command list
        readiness["checks"].append({"id": "permissions:writer", "label": "writer permissions", "state": "problem",
                                    "detail": "writer: " + TASK75_WRITER_PERMISSION, "remedy": "configure execution.validation"})
    responses = payloads([view(str(task_id), live_runs=live_runs, title=item["title"], status=status)], [item])
    responses[f"/api/inspect/{task_id}"] = {"body": {"report": report}}
    responses[f"/api/tasks/{task_id}/readiness"] = {"body": {"readiness": readiness}}
    return task_id, responses


# What each scenario's default view must still say: its state, its validation, and anything to act on.
REPORT_EXPECTED = {
    "task79": ("Completed by Codex", "Captured checks remain in their recorded cycles"),
    "task75": ("Implementing", "Implementation is running; await its recorded result"),
    "blocked": ("Waiting on the user's API key", "Recorded independent review: FAIL", "Wait for the user's API key, then resume the correction."),
    "pending": ("Start this execution?", "Not started for the current definition"),
    "running": ("Implementing", "Implementation is running; await its recorded result"),
    "incomplete": ("Scope and acceptance criteria are not fully recorded", "Define scope & criteria"),
    # Command history alone establishes neither a current defect nor its resolution.
    "superseded": ("Recorded independent review: PASS", "Earlier execution contains failures or skipped checks whose current relevance is unverified"),
    "rerun": ("Recorded independent review: PASS", "Earlier execution contains failures or skipped checks whose current relevance is unverified"),
    "skipped": ("Recorded independent review: PASS", "Earlier execution contains failures or skipped checks whose current relevance is unverified"),
    "unskipped": ("Recorded independent review: PASS", "Earlier execution contains failures or skipped checks whose current relevance is unverified"),
}

BRIEF_MARKER = {"task75": "Existing scopes inspected: no matching queued task"}


@unittest.skipUnless(JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class ReadableExecutionReport(BoardFixture):
    """The default report says what a reader needs to understand or decide; the rest stays retained, collapsed."""
    page = CompanionPage.page

    def test_coordinator_validation_without_provider_checks_remains_visible(self):
        task_id, responses = report_scenario("task79")
        report = responses[f"/api/inspect/{task_id}"]["body"]["report"]
        report["checks"] = []
        report["verification"] = {"recorded_validation": [
            {"workflow_id": "167-w1", "outcome": "passed", "tests_executed": 2,
             "at": "2026-11-13T03:38:26Z"}], "current_validation": [{"state": "stale"}]}
        shots = self.page(f"#inspect/{task_id}", responses, [{"snapshot": "default"},
            {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
            {"snapshot": "expanded"}])
        self.assertIn("Workflow validation results are recorded in their execution cycles", shots["default"]["visibleReport"])
        self.assertNotIn("Captured verification has not been recorded", shots["default"]["visibleReport"])
        self.assertIn("1 workflow validations", shots["expanded"]["visibleReport"])
        self.assertIn("2 tests executed", shots["expanded"]["visibleReport"])
        self.assertIn("Historical coordinator record", shots["expanded"]["visibleReport"])

    def test_direct_checks_are_labelled_reported_and_not_independent_review(self):
        task_id, responses = report_scenario("task79")
        report = responses[f"/api/inspect/{task_id}"]["body"]["report"]
        report["checks"] = []
        report["verification"] = {"reported": {"text": "147 reported checks passed directly."}, "independent_review": None}
        shots = self.page(f"#inspect/{task_id}", responses, [{"snapshot": "direct"},
            {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
            {"snapshot": "expanded"}])
        self.assertIn("Checks were reported in the direct Codex completion", shots["direct"]["visibleReport"])
        self.assertNotIn("Recorded independent review: PASS", shots["direct"]["visibleReport"])
        self.assertIn("147 reported checks", shots["expanded"]["visibleReport"])

    def test_exact_readiness_probe_terms_are_visible_in_execution_approval(self):
        task_id, responses = report_scenario("pending")
        offer = responses["/api/board"]["body"]["cards"][0]["approvals"][0]["execution_offer"]
        offer["worker_readiness"] = 1
        offer.setdefault("validation", {"commands": []})
        offer["validation"]["requires"] = ["disposable_fixture"]
        offer["validation"]["readiness"] = [{"kind": "disposable_fixture", "cwd": "backend",
                                             "argv": ["python3", "verify_synthetic_fixture.py"]}]
        shots = self.page(f"#inspect/{task_id}", responses, [
            {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
            {"snapshot": "offer"}])
        shown = shots["offer"]["visibleReport"]
        for text in ("disposable_fixture", "cwd backend", "verify_synthetic_fixture.py", "networking disabled"):
            self.assertIn(text, shown)

    def shots(self, name: str) -> dict:
        task_id, responses = report_scenario(name)
        return self.page(f"#inspect/{task_id}", responses, [
            {"wait": 80}, {"snapshot": "default"},
            {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
            {"snapshot": "expanded"}])

    def test_each_scenario_shows_its_state_and_decisions_and_keeps_technical_records_one_click_away(self):
        for name, expected in REPORT_EXPECTED.items():
            with self.subTest(name):
                shots = self.shots(name)
                shown, everything = shots["default"]["visibleReport"], shots["default"]["inspect"]
                for heading in SUMMARY_HEADINGS:
                    self.assertIn(heading, shown)
                for words in expected:
                    self.assertIn(words, shown, words)
                for label, detail in HIDDEN.items():  # out of the default view, never out of the record
                    self.assertNotIn(detail, shown, label)
                    if name in ("task79", "blocked", "superseded", "rerun") or (
                            label == "adapter diagnostic" and name != "task75"):  # recorded edits; generic readiness
                        self.assertIn(detail, shots["expanded"]["visibleReport"], label)
                # The full brief, scope, criteria and provenance are in collapsed disclosures, unchanged.
                marker = BRIEF_MARKER.get(name, "DEEP_BRIEF_DETAIL")
                self.assertNotIn(marker, shown)
                self.assertIn(marker, everything)
                self.assertIn(marker, shots["expanded"]["visibleReport"])
                self.assertEqual(shots["default"]["requests"], [])  # rendering posts nothing and calls no model

    def test_supplied_task75_report_keeps_its_configuration_out_of_the_default_view(self):
        shots = self.shots("task75")
        shown, expanded = shots["default"]["visibleReport"], shots["expanded"]["visibleReport"]
        for label, detail in TASK75_DENSE.items():
            self.assertNotIn(detail, shown, label)
            self.assertIn(detail, expanded, label)
        for command in TASK75_COMMANDS:  # each validation command is retained, and none is in the main view
            self.assertNotIn(command, shown)
            self.assertIn(command, expanded)
        self.assertNotIn(TASK75_CRITERION, shown)
        self.assertIn(TASK75_CRITERION, expanded)
        self.assertLess(len(shown), len(expanded) / 4, "the default view should be a short summary of the record")

    def test_preparation_stays_collapsed_and_its_decisions_are_named_in_the_summary(self):
        for name in ("incomplete", "pending", "task75", "running"):
            with self.subTest(name):
                default = self.shots(name)["default"]
                self.assertFalse(default["reportDetails"]["preparation"])
                self.assertNotIn("provider adapter", default["visibleReport"])
                self.assertNotIn("Stated at agent intake", default["visibleReport"])  # provenance
                self.assertNotIn("The report is readable.", default["visibleReport"].split("Detailed records")[0])
                self.assertIn("Preparation & readiness", default["visibleReport"])
        # The summary's control opens the collapsed preparation at its definition.
        task_id, responses = report_scenario("incomplete")
        opened = self.page(f"#inspect/{task_id}", responses, [
            {"wait": 80}, {"click": "#inspect-body .report-summary .summary-prep"}, {"wait": 40}, {"snapshot": "opened"}])
        self.assertTrue(opened["opened"]["reportDetails"]["preparation"])
        self.assertIn("Find labelled criteria in the brief", opened["opened"]["visibleReport"])

    def test_a_completed_task_shows_its_readiness_as_a_collapsed_restart_preflight_not_a_failure(self):
        task_id, responses = report_scenario("task79")
        shots = self.page(f"#inspect/{task_id}", responses, [
            {"wait": 80}, {"snapshot": "default"},
            {"eval": "document.querySelector('#inspect-body details.preparation-details').open = true"},
            {"snapshot": "prep"},
            {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
            {"snapshot": "expanded"}])
        for part in ("default", "prep", "expanded"):
            with self.subTest(part):
                shown = shots[part]["visibleReport"]
                for alarm in ("PROBLEM ·", "Not ready for a paid run", "Not ready for a run"):
                    self.assertNotIn(alarm, shown)
        self.assertNotIn("Restart preflight", shots["default"]["visibleReport"])
        prep = shots["prep"]["visibleReport"]
        self.assertIn("no run is waiting", prep)
        self.assertIn("Restart preflight · 4 checks, 2 to resolve before a new run", prep)
        for detail in DONE_PREFLIGHT.values():  # retained, one click further, worded as a preflight
            self.assertNotIn(detail, prep)
            self.assertIn(detail, shots["expanded"]["visibleReport"])
        self.assertIn("Before a new run · task state", shots["expanded"]["visibleReport"])
        self.assertEqual(shots["expanded"]["requests"], [])

    def test_a_long_readiness_problem_is_named_while_its_command_list_stays_under_technical_detail(self):
        task_id, responses = report_scenario("incomplete")
        shots = self.page(f"#inspect/{task_id}", responses, [
            {"wait": 80}, {"snapshot": "default"},
            {"eval": "document.querySelector('#inspect-body details.preparation-details').open = true"},
            {"snapshot": "prep"},
            {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
            {"snapshot": "expanded"}])
        default, prep = shots["default"]["visibleReport"], shots["prep"]["visibleReport"]
        # The material problem stays in the summary, without its command list.
        self.assertNotIn("writer permissions", default)  # an unstarted preflight is not a failed execution
        self.assertIn("PROBLEM · writer permissions", prep)
        self.assertIn("writer: Claude acceptEdits (file edits in this checkout, release PR guard loaded)…", prep)
        self.assertNotIn("python3 -B", prep.split("Detailed records")[0])  # not even a fragment of a command
        for command in TASK75_COMMANDS:
            self.assertNotIn(command, default)
            self.assertNotIn(command, prep)
            self.assertIn(command, shots["expanded"]["visibleReport"])

    def test_the_purpose_skips_queue_origin_and_authorization_boilerplate(self):
        for name, start, status in (("task79", "Finish Kanban card actions", "DONE"),
                                    ("task75", "Observability main content is noticeably narrower", "IMPLEMENTING")):
            with self.subTest(name):
                shot = self.shots(name)["default"]
                purpose = shot["visibleReport"].split("Scenario " + name, 1)[1]
                self.assertTrue(purpose.split("Project · Unassigned", 1)[1].strip().startswith(start), purpose[:240])
                for boilerplate in ("QUEUE ONLY", "BACKLOG / To Do only", "/opt/harmony-fixture/example", "origin /Users"):
                    self.assertNotIn(boilerplate, purpose.split("What happened")[0].split("Where it stands")[0])


@unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class ReadableExecutionReportRendered(unittest.TestCase):
    """The same scenarios laid out in real Chrome at desktop and narrow widths. Screenshots go to
    HARMONY_BROWSER_EVIDENCE, else the checkout's ignored .workflow/browser-evidence/execution-report."""

    WIDTHS = {"desktop": {"width": 1280, "height": 900}, "narrow": {"width": 390, "height": 844}}

    def test_default_and_expanded_reports_fit_and_read_at_desktop_and_narrow_widths(self):
        static = Path(__file__).parents[1] / "static"
        files = {"/" + p.name: p.read_text() for p in static.iterdir() if p.suffix in (".html", ".js", ".css", ".json")}
        workflow = Path(__file__).parents[3] / ".workflow"
        evidence = os.environ.get("HARMONY_BROWSER_EVIDENCE") or (
            str(workflow / "browser-evidence" / "execution-report") if workflow.is_dir() else None)
        loaded = "document.getElementById('inspect-meta').textContent.startsWith('Page refreshed')"
        for name, expected in REPORT_EXPECTED.items():
            task_id, responses = report_scenario(name)
            responses["/api/queue"] = queue_read(responses["/api/board"])
            for label, viewport in self.WIDTHS.items():
                with self.subTest(f"{name} {label}"):
                    shoot = lambda part: [{"screenshot": str(Path(evidence) / f"{name}-{label}-{part}.png")}] if evidence else []  # noqa: E731
                    out = run_browser(self, static=files, responses=responses, steps=[
                        # Canned runs start on Observability (the harness waits for it), then open Inspect.
                        {"viewport": viewport}, {"goto": "#observability"},
                        {"eval": f"location.hash = '#inspect/{task_id}'"}, {"waitFor": loaded},
                        {"layout": "default", "within": "#inspect-body"}, *shoot("default"),
                        {"eval": "document.querySelectorAll('#inspect-body details').forEach(d => { d.open = true; })"},
                        {"layout": "expanded", "within": "#inspect-body"}, *shoot("expanded")])
                    self.assertEqual(out["errors"], [])
                    for part in ("default", "expanded"):
                        shot = out["snapshots"][part]
                        self.assertTrue(shot["found"])
                        self.assertEqual(shot["overflowing"], [], part)
                        self.assertLessEqual(shot["pageScrollWidth"], viewport["width"], part)
                    shown = " ".join(out["snapshots"]["default"]["text"].split())
                    for heading in SUMMARY_HEADINGS:
                        self.assertIn(heading.upper(), shown.upper())
                    for words in expected:
                        self.assertIn(words, shown, words)
                    dense = TASK75_DENSE if name == "task75" else HIDDEN
                    for detail in dense.values():
                        self.assertNotIn(detail, shown)
                    expanded = " ".join(out["snapshots"]["expanded"]["text"].split())
                    self.assertIn(BRIEF_MARKER.get(name, "DEEP_BRIEF_DETAIL"), expanded)
                    self.assertIn(dense["readiness diagnostic" if name == "task75" else "adapter diagnostic"], expanded)


# -- one clear primary execution phase per task (Task #106) --------------------------------------------------------
# Execution views exactly as task_execution.execution_view shapes them; only the ledger, the recorder's live proof and
# the queue's worker check are given, never a stage-derived phase. No runner or model is involved.
EXEC_LABELS = {"launching": "launching (not yet confirmed)", "running": "running (recorder confirmed)",
               "uncertain": "launch uncertain", "awaiting_gate": "review passed; awaiting the release gate",
               "stopped": "stopped before the next phase", "launch_failed": "launch failed"}
UNATTENDED = {"workflow": "selected-task/v1", "unattended": {"validation_retries": 2, "recovery_retries": 2},
              "validation": {"test_suites": [{"directory": "harmony/task-board/tests", "pattern": "test_companion_ui.py",
                                              "ui": True}]}}
REPAIR_RUN = "106-local-base-repair-20261104"
W1_FAILURE = ("the workflow worker was not started: Task #97's accepted work conflicts with "
              "codex/93-reviewed-queue-base; nothing was combined or created, and no work starts without it")


def execution(state, workflow, *, node=None, run_id=None, activity=(), settings=None, reason=None, active=True):
    return {"state": state, "label": EXEC_LABELS[state], "active": active, "workflow_id": workflow, "node": node,
            "run_id": run_id or (activity[0]["run_id"] if activity else None), "reason": reason,
            "settings": settings, "recorder_activity": list(activity)}


def recorder(run_id, role, state="running"):
    return {"run_id": run_id, "role": role, "state": state, "telemetry_state": {"state": "fresh"},
            "basis": "recorder process alive" if state == "running" else "recorder process not checkable"}


def phase_card(task_id, stage="In Progress", *, run=None, approval=None, status="IMPLEMENTING", **extra) -> dict:
    out = card(task_id, stage, status, title=f"Phase {task_id}")
    out["meta"] = {"approval": approval, "approval_action": "task_execute" if approval else None}
    if run:
        out["execution"] = run
    out.update(extra)
    return out


def phase_board(cards, queue=None) -> dict:
    return {"body": {"cards": cards, "intake_available": False, "queue": queue,
                     "counts": {s: 0 for s in ("Next", "In Progress", "Blocked", "Done")}}}


def queue_running(task_id, workflow, verdict="running", reason=None, entries=()) -> dict:
    return {"available": True, "state": "running", "message": f"Running Task #{task_id}", "entries": list(entries),
            "parked": [], "current": {"task_id": task_id, "title": f"Phase {task_id}", "workflow_id": workflow,
                                      "verdict": verdict, "reason": reason}}


def card_103(run, approvals=True) -> dict:
    """Task #103 as reproduced: its execution approval long granted, started from the queue."""
    granted = [{"id": "103-task_execute-1", "action": "task_execute", "effective_state": "approved", "gate_id": "execute",
                "binding_token": "t103", "scope": "Start and approve task execution entirely from chat",
                "summary": "Run #103", "evidence": []}] if approvals else []
    return phase_card(103, run=run, approval="approved", approvals=granted)


VALIDATING_103 = execution("uncertain", "103-w1", node="implement", run_id="103-w1-implement-bf1b527c",
                           settings=UNATTENDED)


def outcome_106() -> dict:
    return {"task_id": 106, "workflow_id": "106-w1", "state": "launch_failed", "label": "launch failed",
            "summary": "Workflow 106-w1 did not start.", "why": W1_FAILURE, "reason": W1_FAILURE,
            "findings": {"state": "none", "note": "", "outstanding": [], "earlier": []},
            "validation": {"state": "none", "text": "No validation ran.", "checks": []}, "remaining": [],
            "recommended": "Combine the accepted work, then run it again.",
            "offer": {"state": "run_again", "reason": "Queue this task once more under its approval."}, "evidence": []}


REPAIRING_106 = execution("running", "106-w1", activity=[recorder(REPAIR_RUN, "writer")])
FAILED_106 = execution("launch_failed", "106-w1", reason=W1_FAILURE, active=False)
UNSURE_106 = execution("uncertain", "106-w1", activity=[recorder(REPAIR_RUN, "writer", "uncertain")],
                       reason=f"recorder run {REPAIR_RUN} cannot be established as stopped (recorder process not checkable)")
STOP_REASON = "implement was not started: the local base is still unreconciled"
STOPPED_106 = execution("stopped", "106-w1", reason=STOP_REASON)
OTHER_RUN = "106-adhoc-review-20261104"  # outside the workflow, with no recorded repair purpose


def parked_106() -> dict:
    """The queue's hold on 106 after its launch failure, with the retained outcome and its own decision."""
    return {"available": True, "state": "idle", "entries": [], "current": None, "parked": [{
        "task_id": 106, "title": "Phase 106", "reason": W1_FAILURE, "outcome": outcome_106(),
        "next_action": "Combine the accepted work, then decide whether to queue it once more."}]}


def phase_fleet() -> list:
    """One card per state the badge must tell apart, none started from the queue."""
    return [
        phase_card(201, "Next", status="READY"),
        phase_card(202, run=execution("launching", "202-w1")),
        phase_card(203, run=execution("running", "203-w1", node="implement",
                                      activity=[recorder("203-w1-implement-1a2b3c4d", "writer")]), approval="stale"),
        phase_card(204, run=execution("launching", "204-w1", node="implement", run_id="204-w1-implement-5e6f7a8b",
                                      settings=UNATTENDED)),
        phase_card(206, run=execution("running", "206-w1", node="review-1",
                                      activity=[recorder("206-w1-review-1-9c0d1e2f", "reviewer")])),
        phase_card(207, run=execution("uncertain", "207-w1")),
        phase_card(208, run=execution("uncertain", "208-w1", node="implement",
                                      activity=[recorder("208-w1-implement-0a0b0c0d", "writer", "uncertain")],
                                      reason="recorder run 208-w1-implement-0a0b0c0d cannot be established as stopped")),
        phase_card(209, "Blocked", status="BLOCKED",
                   run=execution("stopped", "209-w1", node="review-1", reason="review-1 was not started: approval "
                                 "withdrawn"),
                   ),
        phase_card(210, "Next", status="READY", approval="deferred"),
        phase_card(211, "Done", status="DONE", completion={"label": "Completed by Codex", "kind": "codex",
                                                           "verified": True, "detail": "Completed", "reasons": []}),
        phase_card(212, run=execution("awaiting_gate", "212-w1", node="review-2")),
        phase_card(213, run=execution("uncertain", "213-w1", node="implement", run_id="213-w1-implement-3c3c3c3c",
                                      settings=UNATTENDED)),
    ]


@unittest.skipUnless(JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class ExecutionPhaseBadges(BoardFixture):
    """Task cards, the queue, Observability and Inspect name one primary current phase from recorded evidence."""

    page = CompanionPage.page

    def responses(self, cards, queue=None, views=()) -> dict:
        return {"/api/board": phase_board(cards, queue), "/api/quota": {"body": {"ok": True, "providers": {}}},
                "/api/observability": {"body": {"ok": True, "available": True, "generated_at": T(59, 0),
                                                "runs_dir": "/tmp/runs", "tasks": list(views)}}}

    def test_each_state_shows_one_primary_phase_from_its_evidence(self):
        queue = {"available": True, "state": "idle", "entries": [{"task_id": 201, "title": "Phase 201", "position": 1,
                                                                 "eligible": True, "reason": None}], "parked": []}
        shot = self.page("#kanban", self.responses(phase_fleet(), queue), [{"snapshot": "s"}])["s"]["kanban"]
        flags, titles = shot["flags"], shot["flagTitles"]
        self.assertEqual(flags["201"], "Queued #1")
        self.assertEqual(flags["202"], "launching (not yet confirmed)")  # a launch, not yet a running model
        self.assertEqual(flags["203"], "Implementing")  # the stale earlier execution request is not a second state
        self.assertIn("Recorder-confirmed run 203-w1-implement-1a2b3c4d", titles["203"]["Implementing"])
        # Within the launch grace period after a phase, nothing proves which step runs: a neutral transition.
        self.assertEqual(flags["204"], "Between phases")
        self.assertIn("Missing signal: whether this workflow's worker is alive", titles["204"]["Between phases"])
        self.assertEqual(flags["206"], "Reviewing")
        self.assertEqual(flags["207"], "launch uncertain")  # a genuine uncertain launch stays visible
        self.assertEqual(flags["208"], "Run uncertain")
        self.assertIn("cannot establish whether 208-w1-implement-0a0b0c0d", titles["208"]["Run uncertain"])
        self.assertEqual(flags["209"], "stopped before the next phase")
        self.assertIn("approval withdrawn", titles["209"]["stopped before the next phase"])
        self.assertEqual(flags["210"], "Approval deferred")  # no workflow carries it: the decision stays in view
        self.assertEqual(flags["211"], "Completed by Codex")
        self.assertEqual(flags["212"], "Review passed · final gate")
        # In Progress alone never proves validation: without the worker check it stays an unknown step.
        self.assertEqual(flags["213"], "Phase unconfirmed")
        # A configured validation profile and an attempted implementation never prove validation runs now.
        self.assertIn("Missing signal: no record says whether the implementation finished",
                      titles["213"]["Phase unconfirmed"])
        self.assertNotIn("Validating", " ".join(flags.values()))
        self.assertNotIn("finished", " ".join(flags.values()))
        for task_id in ("202", "203", "204", "206", "207", "208", "212", "213"):
            self.assertNotIn("No confirmed run", flags[task_id], task_id)
        for task_id in ("202", "204", "207", "212", "213"):
            self.assertIn("No model currently running", next(iter(titles[task_id].values())), task_id)

    def test_task_103_after_implementation_reads_the_same_neutral_phase_everywhere(self):
        queue = queue_running(103, "103-w1", entries=[{"task_id": 104, "title": "Phase 104", "position": 1,
                                                       "eligible": True, "reason": None}])
        cards = [card_103(VALIDATING_103), phase_card(104, "Next", status="READY", approval="approved")]
        views = [view("103", title="Phase 103", runs=[done("103-w1-implement-bf1b527c", "claude", "writer", T(10, 0))])]
        responses = self.responses(cards, queue, views)
        shots = self.page("#kanban", responses, [{"snapshot": "kanban"}, {"eval": "location.hash = '#observability'"},
                                                 {"wait": 200}, {"snapshot": "obs"},
                                                 {"eval": "location.hash = '#inspect/103'"}, {"wait": 300},
                                                 {"snapshot": "inspect"}])
        kanban = shots["kanban"]["kanban"]
        # The worker's claim, the expired grace period, the last attempted node and the configured validation do not
        # prove the implementation finished or that validation runs now: a neutral transition naming the missing signal.
        self.assertEqual(kanban["flags"]["103"], "Between phases")
        for wrong in ("launch uncertain", "Launch uncertain", "No confirmed run", "Running from queue", "Approved",
                      "Idle", "Validating", "finished"):
            self.assertNotIn(wrong, kanban["flags"]["103"])
        title = kanban["flagTitles"]["103"]["Between phases"]
        self.assertIn("No model currently running", title)
        self.assertIn("The queue confirms this workflow's worker still holds its claim", title)
        self.assertIn("Missing signal: no record says whether the implementation finished or which step runs now", title)
        self.assertIn("Last phase started: implement (run 103-w1-implement-bf1b527c)", title)
        self.assertEqual(kanban["fields"]["103"]["next"],
                         "The workflow is between phases; await its next recorder-confirmed run.")
        self.assertEqual(kanban["flags"]["104"], "Queued #1")
        queue_line = shots["kanban"]["queue"]["current"]
        self.assertIn("Between phases · No model currently running", queue_line)
        obs = shots["obs"]
        self.assertEqual(obs["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertEqual(obs["execStatus"], {"state": "idle", "text": "No model currently running · the workflow is "
                                                                       "still active"})
        self.assertIn("Workflow phase: Between phases", obs["overview"])
        self.assertNotIn("Validating", obs["overview"])
        inspect = shots["inspect"]
        self.assertIn("Current phase: Between phases · No model currently running", inspect["inspect"])
        self.assertNotIn("Validating", inspect["inspect"])
        self.assertIn("103-task_execute-1 · approved", inspect["inspect"])  # the settled approval stays in Inspect

    def test_task_103_refresh_moves_through_its_phases_and_never_invents_one(self):
        def board(run, verdict="running", reason=None):
            return phase_board([card_103(run)], queue_running(103, "103-w1", verdict, reason))
        steps = []
        stages = [("launching", execution("launching", "103-w1")),
                  ("implementing", execution("running", "103-w1", node="implement",
                                             activity=[recorder("103-w1-implement-bf1b527c", "writer")])),
                  ("validating", VALIDATING_103),
                  ("between", execution("uncertain", "103-w1", node="review-1", run_id="103-w1-review-1-10505128",
                                        settings=UNATTENDED)),
                  ("reviewing", execution("running", "103-w1", node="review-1",
                                          activity=[recorder("103-w1-review-1-10505128", "reviewer")])),
                  ("decision", execution("awaiting_gate", "103-w1", node="review-1"))]
        for name, run in stages:
            steps += [{"respond": "/api/board", "with": board(run)}, {"eval": "__app.load()"}, {"wait": 100},
                      {"snapshot": name}]
        # The worker is gone: the queue no longer confirms it, so not even an active workflow is claimed.
        steps += [{"respond": "/api/board", "with": board(VALIDATING_103, "uncertain", "its worker is gone")},
                  {"eval": "__app.load()"}, {"wait": 100}, {"snapshot": "lost"}]
        shots = self.page("#kanban", self.responses([card_103(execution("launching", "103-w1"))],
                                                    queue_running(103, "103-w1")), steps)
        expected = {"launching": "launching (not yet confirmed)", "implementing": "Implementing",
                    "validating": "Between phases", "between": "Between phases",
                    "reviewing": "Reviewing", "decision": "Review passed · final gate", "lost": "Phase unconfirmed"}
        for name, text in expected.items():
            self.assertEqual(shots[name]["kanban"]["flags"]["103"], text, name)

    def test_live_repair_is_the_current_phase_and_the_launch_failure_is_history(self):
        cards = [phase_card(106, run=REPAIRING_106, approval="approved", outcome=outcome_106())]
        views = [view("106", title="Phase 106", live_runs=[live(REPAIR_RUN, "claude", "writer", T(20, 0), active=True)])]
        steps = [{"snapshot": "kanban"}, {"eval": "location.hash = '#observability'"}, {"wait": 200},
                 {"snapshot": "obs"}, {"eval": "location.hash = '#inspect/106'"}, {"wait": 300},
                 {"snapshot": "inspect"},
                 # The repair ends: the earlier failure is the truthful state again, with its own action.
                 {"respond": "/api/board", "with": phase_board([phase_card(106, run=FAILED_106, approval="approved",
                                                                           outcome=outcome_106())])},
                 {"eval": "window.__app.loadInspect()"}, {"wait": 300}, {"snapshot": "ended"},
                 # Liveness is lost: an uncertain run, never Repairing.
                 {"respond": "/api/board", "with": phase_board([phase_card(106, run=UNSURE_106, approval="approved",
                                                                           outcome=outcome_106())])},
                 {"eval": "window.__app.loadInspect()"}, {"wait": 300}, {"snapshot": "unsure"},
                 {"click": "#inspect-back"}, {"wait": 100}, {"eval": "location.hash = '#kanban'"}, {"wait": 100},
                 {"eval": "__app.load()"}, {"wait": 100}, {"snapshot": "unsure_card"}]
        shots = self.page("#kanban", self.responses(cards, None, views), steps)
        kanban = shots["kanban"]["kanban"]
        self.assertEqual(kanban["flags"]["106"], "Repairing")
        title = kanban["flagTitles"]["106"]["Repairing"]
        self.assertIn(f"recorder-confirmed run {REPAIR_RUN} (writer) is linked to this task outside workflow 106-w1",
                      title)
        self.assertIn("not this task's own implementation", title)
        self.assertEqual(kanban["fields"]["106"]["next"], "A repair or recovery run is active for this task; await its "
                                                          "recorded result. The task's own work has not resumed.")
        obs = shots["obs"]
        self.assertEqual(obs["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertIn("Workflow phase: Repairing", obs["overview"])
        inspect = shots["inspect"]
        self.assertIn("Current phase: Repairing · model running (recorder confirmed)", inspect["visibleReport"])
        self.assertNotIn("Implementer is running", inspect["visibleReport"])  # not the task's own implementation
        self.assertIn(f"Recorder-confirmed repair run {REPAIR_RUN} · last workflow 106-w1", inspect["inspect"])
        self.assertIn("Earlier: workflow 106-w1 launch failed (history, not the current state)", inspect["inspect"])
        self.assertNotIn("Recommended next", inspect["visibleReport"])  # the failure is not the headline
        self.assertNotIn("Run again", inspect["inspect"])  # and offers no competing action
        self.assertIn(W1_FAILURE, inspect["inspect"])  # yet stays one click away
        ended = shots["ended"]
        self.assertIn("Current phase: launch failed", ended["inspect"])
        self.assertIn("Run again", ended["inspect"])
        self.assertNotIn("Repairing", ended["inspect"])
        unsure = shots["unsure"]
        self.assertIn("Current phase: Run uncertain", unsure["inspect"])
        self.assertNotIn("Repairing", unsure["inspect"])
        self.assertEqual(shots["unsure_card"]["kanban"]["flags"]["106"], "Run uncertain")

    def test_queue_shows_the_repair_then_its_finish_stop_and_lost_liveness(self):
        def board(run, stage="In Progress"):
            return phase_board([phase_card(106, stage, run=run, approval="approved", outcome=outcome_106())],
                               parked_106())
        steps = [{"snapshot": "repairing"}]
        for name, run, stage in (("finished", FAILED_106, "In Progress"), ("stopped", STOPPED_106, "Blocked"),
                                 ("unsure", UNSURE_106, "In Progress"), ("again", REPAIRING_106, "In Progress")):
            steps += [{"respond": "/api/board", "with": board(run, stage)}, {"eval": "__app.load()"}, {"wait": 100},
                      {"snapshot": name}]
        shots = self.page("#kanban", self.responses(board(REPAIRING_106)["body"]["cards"], parked_106()), steps)
        expected = {"repairing": "Repairing", "again": "Repairing",
                    "finished": "launch failedNo confirmed run", "stopped": "stopped before the next phase",
                    "unsure": "Run uncertain"}
        for name, flag in expected.items():
            self.assertEqual(shots[name]["kanban"]["flags"]["106"], flag, name)
            self.assertIsNone(shots[name]["queue"]["parked"], name)
            self.assertTrue(shots[name]["queue"]["hidden"], name)
        self.assertIn(STOP_REASON, shots["stopped"]["kanban"]["flagTitles"]["106"]["stopped before the next phase"])

    def test_unproven_phases_and_uncertain_launches_are_never_reported_as_active_workflows(self):
        # Neither the queue's worker check nor a recorded gate proves any of these workflows still active.
        cards = [phase_card(204, run=execution("launching", "204-w1", node="implement", run_id="204-w1-implement-5e6f7a8b")),
                 phase_card(207, run=execution("uncertain", "207-w1")),
                 phase_card(213, run=execution("uncertain", "213-w1", node="implement",
                                               run_id="213-w1-implement-3c3c3c3c", settings=UNATTENDED))]
        views = [view("213", title="Phase 213", runs=[done("213-w1-implement-3c3c3c3c", "claude", "writer", T(10, 0))])]
        shots = self.page("#kanban", self.responses(cards, None, views), [
            {"eval": "location.hash = '#observability'"}, {"wait": 200}, {"snapshot": "obs"}])
        obs = shots["obs"]
        self.assertEqual(obs["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertNotIn("still active", json.dumps(obs))

    def test_inspect_refresh_reads_the_queue_again_and_drops_a_vanished_worker(self):
        alive = queue_running(103, "103-w1")
        gone = queue_running(103, "103-w1", "uncertain", "its worker is gone")
        shots = self.page("#kanban", self.responses([card_103(VALIDATING_103)], alive), [
            {"eval": "location.hash = '#inspect/103'"}, {"wait": 300}, {"snapshot": "alive"},
            # Only the queue's own read changes: the board's earlier queue view still says the worker is alive.
            {"respond": "/api/queue", "with": {"body": {"ok": True, "queue": gone}}},
            {"eval": "window.__app.loadInspect()"}, {"wait": 300}, {"snapshot": "gone"}])
        self.assertIn("Current phase: Between phases · No model currently running", shots["alive"]["inspect"])
        gone_text = shots["gone"]["inspect"]
        self.assertIn("Current phase: Phase unconfirmed", gone_text)
        self.assertNotIn("Between phases", gone_text)
        self.assertNotIn("still holds its claim", gone_text)

    def test_a_repair_run_without_a_workflow_id_is_still_repairing(self):
        run = execution("running", None, activity=[recorder(REPAIR_RUN, "writer")])
        shot = self.page("#kanban", self.responses([phase_card(106, run=run, approval="approved")]),
                         [{"snapshot": "s"}])["s"]["kanban"]
        self.assertEqual(shot["flags"]["106"], "Repairing")
        self.assertIn("not this task's own implementation", shot["flagTitles"]["106"]["Repairing"])
        self.assertNotIn("Implementing", shot["flags"]["106"])

    def test_a_separate_run_without_repair_evidence_is_not_called_repairing(self):
        run = execution("running", "106-w1", activity=[recorder(OTHER_RUN, "reviewer")])
        cards = [phase_card(106, run=run, approval="approved", outcome=outcome_106())]
        views = [view("106", title="Phase 106", live_runs=[live(OTHER_RUN, "claude", "reviewer", T(20, 0), active=True)])]
        shots = self.page("#kanban", self.responses(cards, parked_106(), views),
                          [{"snapshot": "kanban"}, {"eval": "location.hash = '#inspect/106'"}, {"wait": 300},
                           {"snapshot": "inspect"}])
        kanban = shots["kanban"]
        self.assertEqual(kanban["kanban"]["flags"]["106"], "Reviewing — separate run")
        title = kanban["kanban"]["flagTitles"]["106"]["Reviewing — separate run"]
        self.assertIn(f"Recorder-confirmed run {OTHER_RUN} (reviewer) is linked to this task outside workflow 106-w1",
                      title)
        self.assertIn("its records do not say whether it is repair work", title)
        self.assertIsNone(kanban["queue"]["parked"])  # recovery remains in Inspect
        inspect = shots["inspect"]
        self.assertNotIn("Repair", inspect["inspect"].replace("repair work", ""))
        self.assertIn("Current phase: Reviewing — separate run · model running (recorder confirmed)",
                      inspect["inspect"])
        self.assertIn("Next step", inspect["visibleReport"])
        self.assertIn("Run again", inspect["inspect"])


@unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class ExecutionPhaseBadgesRendered(unittest.TestCase):
    """The phase badges, queue line and Observability lines laid out in real Chrome at desktop and narrow widths,
    through a refresh from validating to reviewing. Screenshots go to HARMONY_BROWSER_EVIDENCE, else the checkout's
    ignored .workflow/browser-evidence/execution-phase."""

    WIDTHS = {"desktop": {"width": 1280, "height": 900}, "narrow": {"width": 390, "height": 844}}

    def badge_assets(self):
        static = Path(__file__).parents[1] / "static"
        return {"/" + p.name: p.read_text() for p in static.iterdir() if p.suffix in (".html", ".js", ".css", ".json")}

    def test_phase_badges_fit_and_refresh_at_desktop_and_narrow_widths(self):
        files = self.badge_assets()
        workflow = Path(__file__).parents[3] / ".workflow"
        evidence = os.environ.get("HARMONY_BROWSER_EVIDENCE") or (
            str(workflow / "browser-evidence" / "execution-phase") if workflow.is_dir() else None)
        card_106 = lambda run, stage="In Progress": phase_card(106, stage, run=run, outcome=outcome_106())  # noqa: E731
        cards = [card_103(VALIDATING_103), card_106(REPAIRING_106), *phase_fleet()]
        reviewing = execution("running", "103-w1", node="review-1",
                              activity=[recorder("103-w1-review-1-10505128", "reviewer")])
        after = [card_103(reviewing), *cards[1:]]
        # 106 stays parked in the queue after its launch failure while its repair runs, finishes, stops or goes unsure.
        repair_steps = [(name, [after[0], card_106(run, stage), *cards[2:]]) for name, run, stage in (
            ("repair-finished", FAILED_106, "In Progress"), ("repair-stopped", STOPPED_106, "Blocked"),
            ("repair-unsure", UNSURE_106, "In Progress"))]
        queue = {**queue_running(103, "103-w1", entries=[{"task_id": 201, "title": "Phase 201", "position": 1,
                                                          "eligible": True, "reason": None}]),
                 "parked": parked_106()["parked"]}
        views = [view("103", title="Phase 103", runs=[done("103-w1-implement-bf1b527c", "claude", "writer", T(10, 0))])]
        responses = {"/api/board": phase_board(cards, queue), "/api/queue": queue_read(phase_board(cards, queue)),
                     "/api/quota": {"body": {"ok": True, "providers": {}}},
                     "/api/observability": {"body": {"ok": True, "available": True, "generated_at": T(59, 0),
                                                     "runs_dir": "/tmp/runs", "tasks": views}}}
        badge = "document.querySelector('#lanes .card[data-id=\"103\"] .flags')?.textContent"
        badge_106 = "document.querySelector('#lanes .card[data-id=\"106\"] .flags')?.textContent"
        expected_106 = {"repair-finished": "launch failed",
                        "repair-stopped": "stopped before the next phase",
                        "repair-unsure": "Run uncertain"}
        for label, viewport in self.WIDTHS.items():
            with self.subTest(label):
                shoot = lambda part: [{"screenshot": str(Path(evidence) / f"{label}-{part}.png")}] if evidence else []  # noqa: E731
                repairs = []
                for name, board_cards in repair_steps:
                    repairs += [{"respond": "/api/board", "with": phase_board(board_cards, queue)},
                                {"respond": "/api/queue", "with": queue_read(phase_board(board_cards, queue))},
                                {"eval": "load()"},
                                {"waitFor": f"({badge_106} || '').startsWith({json.dumps(expected_106[name])})"},
                                {"layout": name, "within": "#lanes"},
                                {"layout": name + "-queue", "within": "#exec-queue"}, *shoot(name)]
                out = run_browser(self, static=files, responses=responses, steps=[
                    # Canned runs start on Observability (the harness waits for it), then open the board.
                    {"viewport": viewport}, {"goto": "#observability"},
                    {"waitFor": "document.querySelector('#overview .workflow-phase')"},
                    {"eval": "const s=document.getElementById('task-select');s.value='103';s.dispatchEvent(new Event('change'));"}, {"layout": "observability", "within": "#overview"}, *shoot("observability"),
                    {"eval": "location.hash = '#kanban'"},
                    {"waitFor": f"({badge} || '').includes('Between phases')"},
                    {"layout": "lanes", "within": "#lanes"}, {"layout": "queue", "within": "#exec-queue"},
                    *shoot("between-phases"),
                    {"respond": "/api/board", "with": phase_board(after, queue)},
                    {"respond": "/api/queue", "with": queue_read(phase_board(after, queue))}, {"eval": "load()"},
                    {"waitFor": f"({badge} || '').includes('Reviewing')"},
                    {"layout": "refreshed", "within": "#lanes"}, *shoot("reviewing"), *repairs])
                self.assertEqual(out["errors"], [])
                shots = out["snapshots"]
                for name, shot in shots.items():
                    self.assertTrue(shot["found"], name)
                    self.assertEqual(shot["overflowing"], [], f"{label} {name}")
                    self.assertLessEqual(shot["pageScrollWidth"], viewport["width"], f"{label} {name}")
                lanes = " ".join(shots["lanes"]["text"].split())
                for words in ("Repairing", "Queued", "Between phases", "Phase unconfirmed",
                              "launch uncertain", "Review passed · final gate", "Completed by Codex"):
                    self.assertIn(words, lanes)
                self.assertNotIn("Validating", lanes)
                self.assertNotIn("No confirmed run", lanes.split("Phase 104")[0] if "Phase 104" in lanes else "")
                queue_text = " ".join(shots["queue"]["text"].split())
                self.assertIn("Between phases · No model currently running", queue_text)
                self.assertNotIn("Now: Repairing", queue_text)
                self.assertNotIn("Run again", queue_text)
                refreshed = " ".join(shots["refreshed"]["text"].split())
                self.assertIn("Reviewing", refreshed)
                self.assertNotIn("Between phases — ", refreshed)
                self.assertIn("Workflow phase: Between phases", " ".join(shots["observability"]["text"].split()))
                for name in expected_106:
                    self.assertIn(expected_106[name], " ".join(shots[name]["text"].split()), f"{label} {name}")
                    after_repair = " ".join(shots[name + "-queue"]["text"].split())
                    self.assertNotIn("Repairing", after_repair, f"{label} {name}")
                    self.assertNotIn("Now: ", after_repair, f"{label} {name}")
                self.assertNotIn("Run again", " ".join(shots["repair-finished-queue"]["text"].split()))


@unittest.skipUnless(os.environ.get("HARMONY_LIVE_COMPANION") and CHROME,
                     "requires a running Companion and Chrome")
class LiveExecutionPhaseBadges(ExecutionPhaseBadgesRendered):
    """Run the badge interaction fixture using the activated Companion's served assets."""

    def badge_assets(self):
        from harmony import task_evidence
        from urllib.request import build_opener, ProxyHandler

        origin = os.environ["HARMONY_LIVE_COMPANION"].rstrip("/")
        self.assertTrue(task_evidence.loopback(origin), origin)
        opener = build_opener(ProxyHandler({}))
        assets = {}
        for name in ("/", "/app.js", "/styles.css"):
            with opener.open(origin + name, timeout=30) as response:
                assets["/index.html" if name == "/" else name] = response.read().decode()
        return assets


@unittest.skipUnless(os.environ.get("HARMONY_LIVE_COMPANION"),
                     "set HARMONY_LIVE_COMPANION=http://127.0.0.1:8766 to time Inspect on a running Companion, read-only")
class LiveInspectTiming(unittest.TestCase):
    """Inspect's loading time on the installed Companion, before and after reading only the selected task.

    Before: the four reads the earlier Inspect awaited together (the whole board, every task's records, the
    report and readiness), so its first display took the slowest. After: the selected task shows when
    /api/board/<id> arrives, and the report fills in once its scoped reads have. Both read sets are timed on the
    same Companion for first open, switching and refresh; then real Chrome opens, switches, refreshes and reloads
    Inspect at desktop and narrow widths, refusing every non-GET request. Results and screenshots go to
    HARMONY_BROWSER_EVIDENCE, else the checkout's ignored .workflow/browser-evidence/inspect-timing.
    HARMONY_LIVE_TASK (default 102) is opened, HARMONY_LIVE_SWITCH_TASK (default 93) is switched to and
    HARMONY_LIVE_ROUNDS (default 2) repeats the HTTP timings. Against a Companion still serving the earlier
    server, only the before timings are recorded, and the check fails asking for a restart."""

    WIDTHS = {"desktop": {"width": 1280, "height": 800}, "narrow": {"width": 390, "height": 844}}

    def setUp(self) -> None:
        import urllib.request
        self.origin = os.environ["HARMONY_LIVE_COMPANION"].rstrip("/")
        self.access = operator_access(self.origin)
        self.task = os.environ.get("HARMONY_LIVE_TASK", "102")
        self.other = os.environ.get("HARMONY_LIVE_SWITCH_TASK", "93")
        self.rounds = int(os.environ.get("HARMONY_LIVE_ROUNDS", "2"))
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        workflow = Path(__file__).parents[3] / ".workflow"
        self.evidence = Path(os.environ.get("HARMONY_BROWSER_EVIDENCE")
                             or workflow / "browser-evidence" / "inspect-timing")

    def get(self, path: str) -> tuple[str, dict]:
        import urllib.error
        start = time.perf_counter()
        try:
            import urllib.request
            request = urllib.request.Request(self.origin + path)
            if access := self.access:
                request.add_unredirected_header("Authorization", "Bearer " + access)
            with self.opener.open(request, timeout=180) as response:
                status, size = response.status, len(response.read())
        except urllib.error.HTTPError as exc:
            status, size = exc.code, len(exc.read())
        return path, {"status": status, "seconds": round(time.perf_counter() - start, 3), "bytes": size}

    def together(self, paths: list) -> dict:
        """The reads Inspect issues at once, timed concurrently as the page issues them."""
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(len(paths)) as pool:
            return dict(pool.map(self.get, paths))

    @staticmethod
    def legacy(task: str) -> list:
        return ["/api/observability", "/api/board", f"/api/inspect/{task}", f"/api/tasks/{task}/readiness"]

    @staticmethod
    def scoped(task: str) -> list:
        return [f"/api/board/{task}", f"/api/observability/{task}", f"/api/inspect/{task}",
                f"/api/tasks/{task}/readiness"]

    def http_timings(self, scoped: bool) -> dict:
        """Per scenario and round: the before reads' slowest (its first display) and, when served, the selected
        card's read (the first display now) and the scoped reads' slowest (the full report now)."""
        from statistics import median
        scenarios = {"first open": self.task, "switch": self.other, "refresh": self.task}
        out = {}
        for name, task in scenarios.items():
            rounds = []
            for _ in range(self.rounds):
                before = self.together(self.legacy(task))
                entry = {"before": before, "before_first_display": max(r["seconds"] for r in before.values())}
                if scoped:
                    after = self.together(self.scoped(task))
                    entry.update(after=after, after_first_display=after[f"/api/board/{task}"]["seconds"],
                                 after_full=max(r["seconds"] for r in after.values()))
                rounds.append(entry)
            summary = {key: median(r[key] for r in rounds)
                       for key in ("before_first_display", "after_first_display", "after_full") if key in rounds[0]}
            out[name] = {"task": task, "rounds": rounds, "median": summary}
        return out

    def browser_steps(self, label: str) -> list:
        a, b = self.task, self.other
        body, meta = "document.getElementById('inspect-body')", "document.getElementById('inspect-meta')"
        shown = lambda task: f"{body}.dataset.shown === '{task}'"  # noqa: E731
        full = lambda task: f"{shown(task)} && {meta}.textContent.startsWith('Page refreshed')"  # noqa: E731
        # Milliseconds since navigation, or since window.__t0 when a step set it; polled every 25 ms.
        mark = lambda name: {"eval": f"(window.__marks ||= {{}})[{json.dumps(name)}]"  # noqa: E731
                                     " = Math.round(performance.now() - (window.__t0 || 0))"}
        dump = lambda name: [  # noqa: E731
            {"eval": "(() => { let n = document.getElementById('inspect-timing'); if (!n) { n ="
                     " document.createElement('pre'); n.id = 'inspect-timing'; n.hidden = true;"
                     " document.body.append(n); } n.textContent = JSON.stringify(window.__marks || {}); })()"},
            {"layout": f"timing-{name}", "within": "#inspect-timing"}]
        shot = lambda name: [{"layout": name, "within": "#inspect"},  # noqa: E731
                             {"screenshot": str(self.evidence / f"{label}-{name}.png")}]
        wait = lambda js: {"waitFor": js, "timeout": 60000}  # noqa: E731
        switch = lambda task, name: [  # noqa: E731
            {"eval": f"window.__t0 = performance.now(); location.hash = '#inspect/{task}'"},
            wait(shown(task)), mark(f"{name}_card"), wait(full(task)), mark(f"{name}_full"), *shot(name)]
        return [
            {"viewport": self.WIDTHS[label]},
            {"goto": f"#inspect/{a}"}, wait(shown(a)), mark("first_open_card"), shot("first-open-card")[1],
            wait(full(a)), mark("first_open_full"), *shot("first-open"),
            *switch(b, "switch"), *switch(a, "switch_back"),
            # Live refresh, as the 3-second poll does: what is shown stays until the new read lands.
            {"eval": f"{meta}.textContent = ''; window.__t0 = performance.now(); void loadInspect()"},
            wait(full(a)), mark("refresh_full"), *shot("refresh"), *dump("session"),
            # Reloading the page opens Inspect from nothing again.
            {"goto": f"#inspect/{a}"}, wait(shown(a)), mark("reload_card"), wait(full(a)), mark("reload_full"),
            *shot("reload"), *dump("reload")]

    def write(self, result: dict) -> None:
        self.evidence.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        (self.evidence / f"inspect-timing-{stamp}.json").write_text(json.dumps(result, indent=2) + "\n")
        lines = [f"# Inspect loading time on {self.origin} ({stamp})", "",
                 f"Opened #{self.task}, switched to #{self.other}; {self.rounds} HTTP round(s), medians in seconds.",
                 "Before = the earlier Inspect's reads (whole board, all observability, report, readiness), which it",
                 "awaited together. After = first display on the selected card's read; full = all scoped reads.", "",
                 "| Scenario | Before: first display | After: first display | After: full report |",
                 "| --- | --- | --- | --- |"]
        for name, entry in result["http"].items():
            m = entry["median"]
            lines.append(f"| {name} (#{entry['task']}) | {m['before_first_display']} | "
                         f"{m.get('after_first_display', 'not served')} | {m.get('after_full', 'not served')} |")
        for label, view in result.get("browser", {}).items():
            lines += ["", f"## Chrome, {label} {self.WIDTHS[label]['width']}x{self.WIDTHS[label]['height']} (ms)", "",
                      "| Step | ms |", "| --- | --- |", *(f"| {k} | {v} |" for k, v in view["marks"].items()),
                      "", "Fits the viewport: " + ", ".join(f"{k} {'yes' if v else 'NO'}" for k, v in view["fits"].items())]
        (self.evidence / f"inspect-timing-{stamp}.md").write_text("\n".join(lines) + "\n")
        print("\n".join(lines), file=sys.stderr)

    def test_inspect_shows_the_selected_task_sooner_at_desktop_and_narrow_widths(self):
        status = self.get(f"/api/board/{self.task}")[1]["status"]
        result = {"origin": self.origin, "serves_scoped_reads": status == 200, "http": {}}
        result["http"] = self.http_timings(scoped=status == 200)
        if status != 200:
            self.write(result)
            self.fail(f"GET /api/board/{self.task} answered {status}: this Companion serves the earlier server. "
                      "Only the before timings were recorded; restart it to record the after timings.")
        if not CHROME:
            self.write(result)
            self.fail("headless Chrome or Node 22+ is needed for the desktop and narrow checks (set HARMONY_CHROME_PATH)")
        result["browser"] = {}
        for label in self.WIDTHS:
            # Nine waits of up to a minute each on a busy Companion: the run gets their sum, not 180 s.
            out = run_browser(self, origin=self.origin, readOnly=True, steps=self.browser_steps(label), timeout=900)
            shots = out["snapshots"]
            marks = {**json.loads(shots["timing-session"]["text"]), **json.loads(shots["timing-reload"]["text"])}
            fits = {name: shot["pageScrollWidth"] <= shot["viewport"]["width"] and not shot["overflowing"]
                    for name, shot in shots.items() if not name.startswith("timing-")}
            result["browser"][label] = {"marks": marks, "fits": fits, "errors": out["errors"],
                                        "refused": out["refused"],
                                        "text": {n: s["text"][:400] for n, s in shots.items()
                                                 if not n.startswith("timing-")}}
        self.write(result)
        for name, entry in result["http"].items():
            m = entry["median"]
            self.assertLess(m["after_first_display"], m["before_first_display"], f"{name}: no sooner")
        for label, view in result["browser"].items():
            with self.subTest(label):
                self.assertEqual((view["errors"], view["refused"]), ([], []))
                self.assertTrue(all(view["fits"].values()), view["fits"])
                for name, task in (("first-open", self.task), ("switch", self.other), ("switch_back", self.task),
                                   ("refresh", self.task), ("reload", self.task)):
                    self.assertIn(f"Task #{task}", view["text"][name], f"{label} {name}")
                    self.assertNotIn("Could not load this task", view["text"][name], f"{label} {name}")


class CardDescriptionRules(unittest.TestCase):
    """A To Do card's description is the first suitable sentence of the canonical details, by text rules only."""

    describe = staticmethod(lambda title, details: server.store.card_description(title, details))

    def test_routing_and_provenance_are_skipped_and_long_sentences_cut_at_a_phrase(self):
        details = ("BACKLOG / To Do only — origin /opt/harmony-fixture/someone/main/Harmony-dev. Follow-up to completed Kanban "
                   "cleanup #79; distinct from Inspect report summary task #80. Show a concise, preferably one-sentence "
                   "description beneath each To Do card title explaining the intended change, derived from canonical "
                   "task content without repeating the title or exposing the full implementation brief. Omit it.")
        self.assertEqual(self.describe("Show concise task descriptions on To Do cards", details),
                         "Show a concise, preferably one-sentence description beneath each To Do card title "
                         "explaining the intended change.")
        self.assertEqual(self.describe("Simplify selector", "BACKLOG / To Do only. Origin Harmony-dev; follow-up to "
                                       "completed Task #77. Simplify the existing Observability task selector: zero "
                                       "selectable tasks shows “No active tasks”; one shows its task number without a "
                                       "dropdown; multiple shows a dropdown of task numbers only."),
                         "Simplify the existing Observability task selector.")
        self.assertEqual(self.describe("Report", "QUEUE ONLY — origin /opt/harmony-fixture/x/repo. Make Engineering Execution "
                                       "Report summaries readable in Inspect. Task #79 demonstrates the problem."),
                         "Make Engineering Execution Report summaries readable in Inspect.")
        self.assertEqual(self.describe("Task 88", "Continue after 88-w1: Finalize the queue repair, then assess "
                                       "overnight readiness."), "Finalize the queue repair, then assess overnight readiness.")

    def test_absent_placeholder_title_only_and_brief_only_details_give_nothing(self):
        for details in (None, "", "   ", "unknown", "Not recorded.", "fixture",
                        "Fix the login redirect.",  # only restates the title
                        "BACKLOG FEATURE ONLY. Origin: /opt/harmony-fixture/x/repo. Do not implement yet.\n\nAcceptance criteria:\n"
                        "1. Keep Start as run now."):
            self.assertIsNone(self.describe("Fix the login redirect", details), details)
        # The brief after its criteria heading is never used, even when nothing precedes it.
        self.assertEqual(self.describe("X", "Rename the export button to Download.\nAcceptance criteria:\n- a"),
                         "Rename the export button to Download.")
        self.assertTrue(len(self.describe("X", "Change " + "the very long thing " * 30)) <= 160)

    def test_generic_boilerplate_is_not_a_description_but_a_specific_sentence_after_it_is(self):
        title = "Fix the login redirect"
        for generic in ("Keep existing behavior unchanged.", "Preserve all existing functionality.",
                        "Leave everything else as is.", "Existing behaviour stays unchanged.", "No behavior changes.",
                        "Avoid regressions.", "Follow existing patterns.", "Update the tests.", "All tests must pass.",
                        "See the title.", "Details to follow.", "Make it work.", "Fix this."):
            self.assertIsNone(self.describe(title, f"{title}. {generic}"), generic)
            self.assertIsNone(self.describe(title, f"{title}\n{generic}"), generic)
            self.assertEqual(self.describe(title, f"{generic} Return signed-out users to the page they asked for."),
                             "Return signed-out users to the page they asked for.", generic)
        # A real change that merely opens with one of these verbs or words stays.
        self.assertEqual(self.describe("Sessions", "Keep sessions alive across a browser restart."),
                         "Keep sessions alive across a browser restart.")
        self.assertEqual(self.describe("Layout", "Fix the failing export button on narrow screens."),
                         "Fix the failing export button on narrow screens.")
        # What another task shows and what would be accepted are not this task's change.
        self.assertIsNone(self.describe("Make report summaries readable", "QUEUE ONLY. Make report summaries readable. "
                                        "Task #79 demonstrates the problem: one dense paragraph. Separate from cleanup "
                                        "#79 and redesign #70. Acceptance: short lists."))
        # A sentence closed inside a quotation still ends there, so routing after it stays out.
        self.assertEqual(self.describe("remove subtitle", "Add a backlog task: “Remove the explanatory line from Setup.” "
                                       "Check for an existing matching task first; do not implement yet."),
                         "Remove the explanatory line from Setup.")

    def test_placeholder_text_is_recognized_in_its_stored_forms(self):
        for text in (None, "", "  ", "unknown", "Not recorded", "not recorded.", "TBD", "tbd.", "N/A", "none", "TODO",
                     "To do", "-", "—", "?", "Next action: TBD", "Next action not recorded", "To be determined."):
            self.assertTrue(server.store.is_placeholder(text), text)
        for text in ("Confirm the copy with design first", "TBD whether design signs off: ask Sam", "None of the above: ask"):
            self.assertFalse(server.store.is_placeholder(text), text)


class TodoCardFixture(BoardFixture):
    def write(self, ticket_id: int, status: str, summary: str | None, board: dict, **fields) -> None:
        raw = {"schema_version": 2, "id": ticket_id, "title": f"Fixture task {ticket_id}", "status": status,
               "acceptance_criteria": ["fixture"], "authorization": {"granted": False}, "blocker": None,
               "board": {"revision": 1, **board}, **fields}
        if summary is not None:
            raw["scope"] = {"summary": summary}
        (self.workflow / "tickets" / f"{ticket_id}.json").write_text(json.dumps(raw))

    def tickets(self) -> dict:
        return {p.name: p.read_bytes() for p in (self.workflow / "tickets").glob("*.json")}

    def responses(self) -> dict:
        return {"/api/observability": {"body": json.loads(self.request("GET", "/api/observability")[1])},
                "/api/board": {"body": json.loads(self.request("GET", "/api/board")[1])}, "/api/quota": {"body": {"ok": True, "providers": {}}},
                "/api/setup": {"body": setup_body(dismissed=True)}, "/api/tour": {"body": {"status": "skipped"}}}


@unittest.skipUnless(JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class TodoCardDescriptionPage(TodoCardFixture):
    """To Do cards: a description under the title, and no Next action row unless one is recorded."""

    page = CompanionPage.page

    def test_stored_placeholder_next_actions_are_hidden_on_to_do_and_blockers_kept(self):
        for ticket_id, stored in enumerate(("Not recorded", "TBD", "tbd.", "N/A", "unknown", "Next action: TBD", "—"), 20):
            self.write(ticket_id, "BACKLOG", None, {"stage": "Next", "next_action": stored})
        self.write(30, "BACKLOG", None, {"stage": "Next", "next_action": "Confirm the copy with design first"})
        self.write(31, "BACKLOG", None, {"stage": "Next", "next_action": "TBD", "gate": "Waiting on legal sign-off"})
        self.write(32, "BLOCKED", None, {"stage": "Next", "next_action": "Not recorded"},
                   blocker={"reason": "The vendor API key expired", "human_action": "TBD"})
        self.write(33, "IMPLEMENTING", None, {"stage": "In Progress", "next_action": "TBD"})
        self.write(34, "BACKLOG", None, {"stage": "Next", "gate": "Not recorded"})
        before = self.tickets()
        kanban = self.page("#kanban", self.responses(), [{"snapshot": "s"}])["s"]["kanban"]
        fields = kanban["fields"]
        for ticket_id in range(20, 27):
            self.assertTrue(fields[str(ticket_id)]["nextHidden"], ticket_id)
            self.assertTrue(kanban["fieldsHidden"][str(ticket_id)], ticket_id)
        self.assertEqual((fields["30"]["next"], fields["30"]["nextHidden"]), ("Confirm the copy with design first", False))
        # The placeholder goes; what actually blocks the card stays.
        self.assertTrue(fields["31"]["nextHidden"])
        self.assertEqual(kanban["blocker"]["31"]["text"], "Waiting on legal sign-off")
        self.assertFalse(kanban["fieldsHidden"]["31"])
        self.assertIn("The vendor API key expired", kanban["blocker"]["32"]["text"])
        self.assertTrue(fields["32"]["nextHidden"])
        # Only To Do changes: another lane still shows what was recorded.
        self.assertEqual((fields["33"]["next"], fields["33"]["nextHidden"]), ("TBD", False))
        # A placeholder gate is neither a row nor a badge on To Do.
        self.assertIsNone(kanban["blocker"]["34"])
        self.assertNotIn("gate", kanban["flags"]["34"])
        self.assertIn("gate", kanban["flags"]["31"])
        self.assertEqual(before, self.tickets())  # stored values are untouched

    def test_placeholder_next_action_falls_through_to_a_pending_approval_on_to_do(self):
        self.write(5, "BACKLOG", "Rename the export button to Download.", {"stage": "Next", "next_action": "TBD"})
        # A real Start files this request through its offer; only how the card shows it matters here.
        request = {"id": "5-task_execute-1", "task_id": 5, "action": "task_execute", "state": "pending",
                   "effective_state": "pending"}
        responses = self.responses()
        shown = next(c for c in responses["/api/board"]["body"]["cards"] if c["id"] == 5)
        shown["meta"] = server.store.card_meta(json.loads((self.workflow / "tickets" / "5.json").read_text()),
                                               shown["board"], None, [request], None)
        self.assertEqual(shown["meta"]["next_action"]["source"], "approval_request")
        kanban = self.page("#kanban", responses, [{"snapshot": "s"}])["s"]["kanban"]
        self.assertFalse(kanban["fields"]["5"]["nextHidden"])
        self.assertIn("Review the pending approval", kanban["fields"]["5"]["next"])
        self.assertIn("Approval pending", kanban["blocker"]["5"]["text"])

    def test_long_calculator_delivery_diagnostic_stays_in_inspect_not_task_card(self):
        trace = ("Resolve before local completion: the reviewed UI result is not proved to run locally "
                 "(the last served check failed: desktop: the page did not render: "
                 "127.0.0.1:8767// at waitFor (browser_harness.js:221:17); "
                 "narrow: the page did not render: 127.0.0.1:8767// at waitFor "
                 "(browser_harness.js:221:17)); automatic delivery stopped after its approved attempts")
        self.write(35, "REVIEW", "Build a modern calculator web app.",
                   {"stage": "Blocked", "next_action": trace, "gate": "Awaiting verified local completion"})
        before = self.tickets()
        responses = self.responses()
        kanban = self.page("#kanban", responses, [{"snapshot": "s"}])["s"]["kanban"]
        action = kanban["fields"]["35"]["next"]
        self.assertEqual(action, "Fix desktop/phone browser verification; then select Verify served version in Inspect.")
        self.assertLess(len(action), 100)
        self.assertNotIn("waitFor", action)
        self.assertEqual(kanban["blocker"]["35"]["text"], "Awaiting verified local completion")
        inspect = self.page("#inspect/35", responses, [{"snapshot": "s"}])["s"]["inspect"]
        self.assertIn("browser_harness.js:221:17", inspect)
        self.assertEqual(before, self.tickets())

    def test_inspect_keeps_the_full_brief_and_criteria_of_a_described_card(self):
        brief = ("BACKLOG / To Do only — origin /opt/harmony-fixture/x/repo. Rename the export button to Download. Keep the old label "
                 "in history. Keep existing behavior unchanged.")
        self.write(5, "BACKLOG", brief, {"stage": "Next"}, acceptance_criteria=["The button says Download.", "History keeps Export."])
        responses = self.responses()
        shots = self.page("#inspect/5", responses, [{"snapshot": "s"}])
        self.assertIn(brief, shots["s"]["inspect"])
        for criterion in ("The button says Download.", "History keeps Export."):
            self.assertIn(criterion, shots["s"]["inspect"])

    def test_rendering_and_refresh_call_no_model_and_write_nothing(self):
        self.write(5, "BACKLOG", "Rename the export button to Download.", {"stage": "Next"})
        self.write(6, "BACKLOG", "Fixture task 6. Keep existing behavior unchanged.", {"stage": "Next", "next_action": "TBD"})
        before = self.tickets()
        # The server derives both by text rules: no process starts and nothing leaves this machine while it reads.
        with mock.patch("subprocess.Popen", side_effect=AssertionError("a process was started")), \
                mock.patch("socket.create_connection", wraps=__import__("socket").create_connection) as dialled:
            board = json.loads(self.request("GET", "/api/board")[1])
        self.assertEqual({c["id"]: c["description"] for c in board["cards"] if c["id"] in (5, 6)},
                         {5: "Rename the export button to Download.", 6: None})
        self.assertTrue(all(call.args[0][0] in ("127.0.0.1", "localhost") for call in dialled.call_args_list))
        shots = self.page("#kanban", self.responses(), [{"snapshot": "first"}, {"eval": "__app.loadObservability()"},
                                                        {"wait": 60}, {"snapshot": "refreshed"}])
        for name, shot in shots.items():
            self.assertEqual(shot["requests"], [], name)  # no POST, PATCH or other write from the page
            self.assertEqual([f for f in shot["fetches"] if "model" in f.lower() or "provider" in f.lower()], [], name)
        self.assertEqual(shots["first"]["kanban"]["fields"], shots["refreshed"]["kanban"]["fields"])
        self.assertEqual(before, self.tickets())

    def test_todo_cards_show_derived_description_and_drop_unrecorded_next_action(self):
        self.write(5, "BACKLOG", "BACKLOG / To Do only — origin /opt/harmony-fixture/x/repo. Rename the export button to "
                   "Download. Keep the old label in history.\nAcceptance criteria:\n- secret brief", {"stage": "Next"})
        self.write(6, "BACKLOG", None, {"stage": "Next", "next_action": "Confirm the copy with design first"})
        self.write(7, "BLOCKED", "Rename the import button to Upload.", {"stage": "Blocked"})
        tickets = {p.name: p.read_bytes() for p in (self.workflow / "tickets").glob("*.json")}
        board = json.loads(self.request("GET", "/api/board")[1])
        responses = {"/api/observability": {"body": json.loads(self.request("GET", "/api/observability")[1])},
                     "/api/board": {"body": board}}
        kanban = self.page("#kanban", responses, [{"snapshot": "s"}])["s"]["kanban"]
        fields = kanban["fields"]
        self.assertEqual(fields["5"]["description"], "Rename the export button to Download.")
        self.assertTrue(fields["5"]["nextHidden"])
        self.assertTrue(kanban["fieldsHidden"]["5"])  # nothing left to show in the field list
        self.assertNotIn("secret brief", json.dumps(fields["5"]))
        # No suitable text: no description and no placeholder; a specific next action is kept.
        self.assertIsNone(fields["6"]["description"])
        self.assertEqual((fields["6"]["next"], fields["6"]["nextHidden"]), ("Confirm the copy with design first", False))
        # Other lanes are unchanged: no description, and a missing next action is still said to be missing.
        self.assertIsNone(fields["7"]["description"])
        self.assertEqual((fields["7"]["next"], fields["7"]["nextHidden"]), ("Next action not recorded", False))
        self.assertEqual(kanban["actions"]["5"][:3], ["Start", "Queue", "Inspect"])  # actions unchanged
        # The full brief stays canonical and in the payload Inspect reads; rendering wrote nothing.
        card = next(c for c in board["cards"] if c["id"] == 5)
        self.assertIn("secret brief", card["details"])
        self.assertEqual(tickets, {p.name: p.read_bytes() for p in (self.workflow / "tickets").glob("*.json")})


@unittest.skipUnless(CHROME, "headless Chrome or Node 22+ not available (set HARMONY_CHROME_PATH)")
class TodoCardDescriptionRendered(TodoCardFixture):
    """Simulated To Do cards laid out in real Chrome at desktop and narrow widths, using the real server's payload.
    This is fixture evidence only; the actual Companion is checked read-only by the LiveCompanion test."""

    WIDTHS = {"desktop": {"width": 1280, "height": 800}, "narrow": {"width": 390, "height": 844}}
    LONG = ("Show a concise, preferably one-sentence description beneath each To Do card title explaining the intended "
            "change, derived from canonical task content without repeating the title.")

    def test_compact_layout_with_every_description_and_next_action_case(self):
        self.write(5, "BACKLOG", f"BACKLOG / To Do only — origin /opt/harmony-fixture/x/repo. {self.LONG}", {"stage": "Next"})
        self.write(6, "BACKLOG", None, {"stage": "Next", "next_action": "Not recorded"})
        self.write(7, "BACKLOG", "Fixture task 7. Keep existing behavior unchanged.", {"stage": "Next", "next_action": "TBD"})
        self.write(8, "BACKLOG", "Rename the export button to Download.", {"stage": "Next", "next_action": "Confirm "
                   "the copy with design first, including " + "averyveryverylongunbrokenidentifier" * 3})
        self.write(9, "BACKLOG", "Rename the import button to Upload.", {"stage": "Next", "gate": "Waiting on legal sign-off"})
        before = self.tickets()
        static = Path(__file__).parents[1] / "static"
        files = {"/" + p.name: p.read_text() for p in static.iterdir() if p.suffix in (".html", ".js", ".css", ".json")}
        workflow = Path(__file__).parents[3] / ".workflow"
        evidence = os.environ.get("HARMONY_BROWSER_EVIDENCE") or (
            str(workflow / "browser-evidence" / "todo-description") if workflow.is_dir() else None)
        card = '#lanes .card[data-id="{}"]'.format
        below_title = (f"(() => {{ const c = document.querySelector('{card(5)}'); "
                       "const t = c.querySelector('.title').getBoundingClientRect(), "
                       "d = c.querySelector('.description').getBoundingClientRect(); "
                       "return d.top >= t.bottom - 1 && d.top - t.bottom < 12 && d.height > 0 && d.height <= 100; })()")
        # A card with neither description nor rows stays no taller than its id, title and footer need.
        compact = f"document.querySelector('{card(6)}').getBoundingClientRect().height < 150"
        contained = (f"(() => {{ const c = document.querySelector('{card(8)}'), box = c.getBoundingClientRect(); "
                     "return [...c.querySelectorAll('*')].every((n) => n.getBoundingClientRect().right <= box.right + 0.5); })()")
        for label, viewport in self.WIDTHS.items():
            with self.subTest(label):
                steps = [{"viewport": viewport}, {"goto": "#observability"}, {"eval": "location.hash = '#kanban'"},
                         {"waitFor": f"!!document.querySelector('{card(9)}')"},
                         {"waitFor": below_title, "timeout": 1000}, {"waitFor": compact, "timeout": 1000},
                         {"waitFor": contained, "timeout": 1000}, {"layout": "lanes", "within": "#lanes"},
                         {"layout": "todo", "within": '#lanes .lane[data-stage="Next"]'}]
                if evidence:
                    steps.append({"screenshot": str(Path(evidence) / f"{label}-kanban.png")})
                out = run_browser(self, static=files, responses=self.responses(), steps=steps)
                self.assertEqual(out["errors"], [])
                shot = out["snapshots"]["lanes"]
                self.assertLessEqual(shot["pageScrollWidth"], viewport["width"])
                self.assertEqual(shot["overflowing"], [])
                todo = out["snapshots"]["todo"]["text"]
                self.assertNotIn("Keep existing behavior unchanged", todo)
                self.assertNotIn("not recorded", todo.lower())
                self.assertNotIn("TBD", todo)
                self.assertIn("Confirm the copy with design first", todo)
                self.assertIn("Waiting on legal sign-off", todo)
                self.assertIn("Rename the export button to Download.", todo)
        self.assertEqual(before, self.tickets())


if __name__ == "__main__":
    unittest.main()

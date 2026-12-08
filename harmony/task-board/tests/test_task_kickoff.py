#!/usr/bin/env python3
"""Start on a To Do card: the one explicit kickoff, its approval, dedupe, guard and bounded workflow.

Temporary tickets, workflow and run directories and an ephemeral loopback
server. Every provider is simulated: the dispatcher is injected, and the
recorder is the genuine direct_run_recorder run in-process around a simulated
provider (JSON events, no process), so every record is the recorder's own
build_record output. A tripwire fails any test that would start a provider,
recorder or worker process; the multi-process tests start only Python children
that run the ledger code under the same tripwire.

    python3 -B -m unittest discover -s task-board/tests -p 'test_task_kickoff.py'
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import socket
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from test_task_lifecycle import LifecycleFixture, LifecyclePage, graph_ticket  # noqa: F401
from test_board_observability import server  # noqa: F401

ROOT = Path(__file__).resolve().parents[2].parent
sys.path.insert(0, str(ROOT))
from harmony import task_execution as te  # noqa: E402

import run_observability  # noqa: E402
import store  # noqa: E402
import task_graph  # noqa: E402

CONFIG = {"execution": {"version": 1}}
# Every Start needs a validation profile (no false readiness); fixtures add this one unless a test gives its own.
VALIDATION = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}


def with_validation(raw: dict) -> dict:
    """The raw harmony.json with the fixture validation profile added to a version-1 execution entry."""
    entry = raw.get("execution") if isinstance(raw, dict) else None
    if isinstance(entry, dict) and "validation" not in entry:
        return {**raw, "execution": {**entry, "validation": VALIDATION}}
    return raw


def ok_probe(project_root, settings) -> list[dict]:
    """The simulated environment probe: every cheap local check passes. No PATH lookups or file probes."""
    return [{"id": "simulated", "label": "simulated environment", "state": "ok", "detail": "simulated probe",
             "remedy": None}]


def todo_ticket(task_id: int = 5, *, granted: bool = True, **extra) -> dict:
    doc = {"schema_version": 2, "id": task_id, "title": f"Kickoff task {task_id}", "status": "READY",
           "scope": {"summary": "Add the widget"}, "acceptance_criteria": ["widget renders", "tests pass"],
           "authorization": {"granted": granted, "source": "fixture"}, "blocker": None,
           "board": {"stage": "Next", "revision": 1}, "release_required": True}
    doc.update(extra)
    return doc


def tripwire(*args, **kwargs):  # pragma: no cover - only reached by a regression
    raise AssertionError(f"a real process was started in a simulated test: {args!r}")


def verdict(value: str) -> str:
    return "Reviewed.\n" + te.VERDICT_MARK + " " + json.dumps({"verdict": value, "summary": f"{value} findings"})


def claude_events(text: str = "Implemented.", *, subtype: str = "success") -> list[dict]:
    return [{"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "sim-session"},
            {"type": "result", "subtype": subtype, "is_error": subtype != "success", "result": text,
             "session_id": "sim-session", "num_turns": 1, "duration_ms": 5, "duration_api_ms": 4,
             "usage": {"input_tokens": 3, "output_tokens": 2}}]


def codex_events(text: str) -> list[dict]:
    return [{"type": "thread.started", "thread_id": "sim-thread"},
            {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": text}},
            {"type": "turn.completed", "usage": {"input_tokens": 3, "cached_input_tokens": 0, "output_tokens": 2}}]


def default_reply(review: str = "pass"):
    def reply(n: int, spec: dict):
        if spec["role"] == "reviewer":
            return codex_events(verdict(review)), 0
        return claude_events(), 0
    return reply


class SimulatedProvider:
    """Stands in for the provider CLI inside the genuine recorder: scripted JSON events, never a process."""

    def __init__(self, argv, events, code):
        if os.path.basename(argv[0]) not in ("claude", "codex"):
            raise AssertionError(f"the recorder would have launched {argv!r}")
        self.argv = argv
        self.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events))
        self.code = code

    def wait(self, timeout=None):
        return self.code

    def poll(self):
        return self.code


def run_recorder(spec: dict, events: list[dict], code: int = 0, *, argv: list[str] | None = None,
                 runs_dir: Path | None = None, popen=None) -> int:
    """The genuine recorder `run` in-process; only its provider launch is simulated."""
    def launch(provider_argv, **kwargs):
        if popen is not None:
            return popen(provider_argv)
        return SimulatedProvider(provider_argv, events, code)

    fake = types.SimpleNamespace(Popen=launch, run=tripwire, PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT,
                                 DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
                                 SubprocessError=subprocess.SubprocessError)
    keys = te.recorder.API_KEY_ENV + te.recorder.CODEX_API_KEY_ENV
    env = {k: v for k, v in os.environ.items() if k not in keys}
    with mock.patch.object(te.recorder, "subprocess", fake), mock.patch.dict(os.environ, env, clear=True), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return te.recorder.main(["run", "--task-id", spec["task_id"], "--role", spec["role"], "--run-id",
                                 spec["run_id"], "--records-dir", str(runs_dir or spec["runs_dir"]), "--",
                                 *(argv or spec["argv"])])


def running_record(runs: Path, task_id: int, run_id: str, role: str = "writer", host: str | None = None) -> None:
    """The recorder's own `running` snapshot shape (as cmd_run's write_running writes it)."""
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
    (runs / f"{run_id}.json").write_text(json.dumps({
        "schema": te.recorder.SCHEMA, "run_id": run_id, "task_id": str(task_id), "role": role, "provider": "claude",
        "status": "running", "started_at": now, "model": {"requested": {"value": "claude-opus-5-5", "source": "argv"}},
        "recorder": {"pid": os.getpid(), "host": host or socket.gethostname()}, "snapshot_at": now,
        "telemetry": {}}))


def recorder_alive(task_id: int, run_id: str, role: str = "writer"):
    """run_observability's process probe sees this task's recorder (the confirm_active proof runs unchanged)."""
    words = [sys.executable, "direct_run_recorder.py", "run", "--task-id", str(task_id), "--role", role,
             "--run-id", run_id, "--", "claude"]
    return mock.patch.object(run_observability, "process_probe", lambda pid: (5, words))


class Died(BaseException):
    """The worker process is lost at this point (nothing in the worker catches it)."""


class KickoffFixture(LifecycleFixture):
    def setUp(self) -> None:
        super().setUp()
        # The kickoff module's own subprocess handle only (the DOM harness still runs node).
        fake = types.SimpleNamespace(Popen=tripwire, run=tripwire, STDOUT=subprocess.STDOUT,
                                     DEVNULL=subprocess.DEVNULL)
        patcher = mock.patch.object(te, "subprocess", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        probe = mock.patch.object(te, "PROBE", ok_probe)  # readiness never probes this machine in a test
        probe.start()
        self.addCleanup(probe.stop)
        # Existing provider fixtures simulate the pre-readiness contract. Real
        # access/receipt boundaries are exercised by test_worker_readiness.
        readiness = mock.patch.object(te, "WORKER_READINESS_VERSION", 0)
        readiness.start(); self.addCleanup(readiness.stop)
        runner = mock.patch.object(te, "runner_lives", return_value=False)  # fake dispatcher has no supervisor
        runner.start(); self.addCleanup(runner.stop)
        self.launches: list[tuple[int, str, str]] = []
        self.locks: list = []
        self.dispatched: list[tuple[int, str]] = []
        self.httpd.execution_dispatch = self.fake_dispatch
        self.configure(CONFIG)

    def configure(self, raw: dict, *, validation: bool = True) -> None:
        self.httpd._execution_config = te.parse_config(with_validation(raw) if validation else raw)

    def fake_dispatch(self, board, task_id: int, workflow_id: str) -> bool:
        """The product dispatcher's claim step without a process: a token (and the worker lock) at most once.

        The held lock stands for the live worker; closing it is that worker exiting.
        """
        self.dispatched.append((task_id, workflow_id))
        got = te.begin_dispatch(board, task_id, workflow_id)
        if got is not None:
            token, lock = got
            self.addCleanup(lock.close)
            self.launches.append((task_id, workflow_id, token))
            self.locks.append(lock)
        return got is not None

    def worker_exits(self) -> None:
        for lock in self.locks:
            lock.close()

    def start(self, task_id: int = 5, request_id: str = "start-000000000001", revision: int | None = None):
        if revision is None:
            revision = self.ticket(task_id)["board"]["revision"]
        return self.call("POST", f"/api/tasks/{task_id}/start",
                         {"request_id": request_id, "expected_revision": revision})

    def to_todo(self, task_id: int = 5) -> None:
        rev = self.ticket(task_id)["board"]["revision"]
        self.assertEqual(self.call("PATCH", f"/api/tasks/{task_id}", {"stage": "Next", "expected_revision": rev})[0],
                         200)

    def ledger(self, task_id: int = 5) -> dict:
        return te.Ledger(self.workflow, task_id).load()

    def board_obj(self) -> store.Board:
        return store.Board(self.workflow, self.repo, runs_dir=self.runs)

    def graph_store(self) -> task_graph.GraphStore:
        return task_graph.GraphStore(task_graph.tc.Store(self.repo, self.workflow, None), self.workflow / "graphs")

    def graph(self, task_id: int = 5) -> dict | None:
        return self.graph_store().load(str(task_id))

    def genuine(self, reply=None):
        """An invoker running the genuine recorder around a simulated provider; returns (invoke, calls)."""
        reply = reply or default_reply()
        calls: list[dict] = []

        def invoke(spec):
            calls.append(spec)
            events, code = reply(len(calls), spec)
            return run_recorder(spec, events, code)
        return invoke, calls

    def work(self, invoke, *, workflow_id: str = "5-w1") -> str:
        """The dispatched worker runs to its end and exits (its lock is released, as a process exit does).

        A worker lost mid-way (an exception escaping run_worker) keeps the lock
        until the test says it exited (`worker_exits`).
        """
        lock = self.locks[-1]
        state = te.run_worker(self.board_obj(), 5, workflow_id, self.launches[-1][2], runs_dir=self.runs,
                              invoke=invoke, config=self.httpd.execution_config, lock=lock)
        lock.close()
        return state


class StartAuthorized(KickoffFixture):
    def test_start_on_an_authorized_defined_task_launches_once_without_confirmation(self):
        self.write(todo_ticket())
        status, body = self.start()
        self.assertEqual((status, body["outcome"]), (202, "dispatched"), body)
        self.assertEqual(self.launches, [(5, "5-w1", self.launches[0][2])])
        doc = self.ticket(5)
        # The card moves to In Progress; the canonical status is not rewritten by a Start.
        self.assertEqual((doc["board"]["stage"], doc["status"]), ("In Progress", "READY"))
        entry = doc["history"][-1]
        self.assertEqual((entry["action"], entry["workflow_id"], entry["authorization"]),
                         ("kickoff", "5-w1", "authorized_grant"))
        self.assertEqual(body["card"]["execution"]["state"], "launching")  # never Running without proof
        roles = body["settings"]["roles"]
        self.assertEqual(roles["writer"], {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"})
        self.assertEqual(roles["reviewer"], {"provider": "codex", "model": "gpt-6.1-sol", "effort": "low"})
        self.assertEqual(body["settings"]["sources"]["writer"]["model"], "default")

    def test_repeated_and_retried_start_never_launches_twice(self):
        self.write(todo_ticket())
        first = self.start(request_id="start-retry-0001")[1]
        replay = self.start(request_id="start-retry-0001", revision=first["card"]["board"]["revision"] - 1)
        # The retry gets the stored outcome back; the claim had already been dispatched, so nothing relaunches.
        self.assertEqual((replay[1]["outcome"], replay[1]["replayed"], replay[1]["dispatch"]),
                         ("dispatched", True, False))
        again = self.start(request_id="start-second-001")
        self.assertEqual(again[0], 409)  # the card left To Do; Start is for To Do only
        self.assertEqual(len(self.launches), 1)
        other = self.start(request_id="start-retry-0001", revision=99)
        self.assertEqual(other[0], 409)
        self.assertEqual(len(self.launches), 1)

    def test_active_workflow_blocks_a_new_start_even_after_the_card_returns_to_todo(self):
        self.write(todo_ticket())
        self.start()
        self.to_todo()  # a label only; the claim stays
        status, body = self.start(request_id="start-after-move")
        self.assertEqual((status, body["outcome"]), (200, "already_active"))
        self.assertEqual(len(self.launches), 1)
        self.assertTrue(self.ledger()["active"])

    def test_concurrent_starts_launch_exactly_one_workflow(self):
        self.write(todo_ticket())
        results = []
        threads = [threading.Thread(target=lambda i=i: results.append(
            self.start(request_id=f"start-concurrent-{i:02d}", revision=1))) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        outcomes = sorted(str(body.get("outcome", status)) for status, body in results)
        self.assertEqual(len(outcomes), 8)
        self.assertEqual(outcomes.count("dispatched"), 1, results)
        self.assertEqual(len(self.launches), 1)

    def test_a_restart_resumes_only_an_undispatched_claim_with_its_own_request(self):
        self.write(todo_ticket())
        self.httpd.execution_dispatch = lambda *a: None  # the server died before dispatching
        self.start(request_id="start-crash-gap1")
        self.assertEqual(self.ledger()["active"]["state"], "dispatch_pending")
        self.httpd.execution_dispatch = self.fake_dispatch  # "restarted"
        self.call("GET", "/api/board")  # polls never dispatch
        self.assertEqual(self.launches, [])
        replay = self.start(request_id="start-crash-gap1", revision=1)[1]
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.launches), 1)
        self.start(request_id="start-crash-gap1", revision=1)
        self.assertEqual(len(self.launches), 1)


class StartNeedsApproval(KickoffFixture):
    def test_board_only_progress_update_keeps_execution_offer_decidable(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        revision = self.ticket(5)["board"]["revision"]
        status, _ = self.call("PATCH", "/api/tasks/5", {
            "stage": "Blocked", "next_action": "Review this execution approval",
            "notes": "No execution has started", "expected_revision": revision})
        self.assertEqual(status, 200)
        card = self.call("GET", "/api/board")[1]["cards"]
        self.assertEqual(next(c for c in card if c["id"] == 5)["approvals"][0]["effective_state"], "pending")
        status, body = self.decide(request)
        self.assertEqual((status, body["kickoff"]["outcome"]), (200, "dispatched"))
        self.assertEqual(len(self.launches), 1)

    def test_unauthorized_start_offers_scope_criteria_and_settings_and_starts_nothing(self):
        self.write(todo_ticket(granted=False))
        status, body = self.start()
        self.assertEqual((status, body["outcome"]), (200, "awaiting_approval"), body)
        self.assertEqual(self.launches, [])
        request = body["approval_request"]
        offer = request["execution_offer"]
        self.assertEqual((request["action"], request["state"]), ("task_execute", "pending"))
        self.assertEqual((offer["scope"], offer["acceptance_criteria"]), ("Add the widget",
                                                                         ["widget renders", "tests pass"]))
        self.assertEqual(offer["roles"]["correction"]["model"], "claude-opus-5-5")
        self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
        self.assertEqual(body["card"]["execution"]["state"], "awaiting_approval")
        again = self.start(request_id="start-000000000002")[1]
        self.assertEqual(again["approval_request"]["id"], request["id"])

    def decide(self, request: dict, decision: str = "approve", **extra):
        return self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": decision, **extra})

    def test_companion_approve_continues_exactly_that_start_once(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        status, body = self.decide(request)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["kickoff"]["outcome"], "dispatched")
        self.assertEqual(len(self.launches), 1)
        doc = self.ticket(5)
        self.assertEqual(doc["approvals"]["task_execute"]["request_id"], request["id"])
        self.assertTrue(doc["authorization"]["granted"])
        self.assertEqual(doc["board"]["stage"], "In Progress")
        self.assertIn(request["id"], self.ledger()["consumed"])
        # The approval started one workflow; it never authorizes another.
        with te.Ledger(self.workflow, 5).locked():
            ledger = self.ledger()
            te._finish(ledger, "failed", "simulated", store.utc_now())
            te.Ledger(self.workflow, 5).write(ledger)
        self.to_todo()
        again = self.start(request_id="start-after-consume")[1]
        self.assertEqual(again["outcome"], "awaiting_approval")
        self.assertIn("already started", again["reason"])
        self.assertEqual(len(self.launches), 1)

    def test_the_consumed_approval_carries_its_own_workflow_through_every_phase(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        self.decide(request)
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])

    def test_request_changes_and_defer_start_nothing(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        status, body = self.decide(request, "defer")
        self.assertEqual((status, body["kickoff"]["outcome"]), (200, "declined"))
        self.assertEqual(self.launches, [])
        self.assertIsNone(self.ledger()["pending_intent"])

    def test_changed_settings_make_the_approval_start_nothing(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        self.configure({"execution": {"version": 1, "roles": {"writer": {"model": "claude-sonnet-5-5"}}}})
        body = self.decide(request)[1]
        self.assertEqual(body["kickoff"]["outcome"], "missing_config")
        self.assertIn("changed since the request", body["kickoff"]["message"])
        self.assertEqual(self.launches, [])
        again = self.start(request_id="start-new-settings")[1]
        self.assertEqual(again["outcome"], "awaiting_approval")
        self.assertIn("other task content or settings", again["reason"])

    def test_changed_criteria_make_the_request_stale(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        doc = self.ticket(5)
        doc["acceptance_criteria"] = ["something else"]
        self.write(doc)
        status, body = self.decide(request)
        self.assertEqual(status, 409, body)
        self.assertIn("stale", body["error"])
        self.assertEqual(self.launches, [])

    def test_cli_decision_grants_permission_only_and_the_next_start_uses_it(self):
        self.write(todo_ticket(granted=False))
        request = self.start()[1]["approval_request"]
        self.board_obj().decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="cli",
                                now=store.utc_now(), via="cli")
        self.assertEqual(self.launches, [])  # a CLI or MCP decision never launches
        body = self.start(request_id="start-after-cli1")[1]
        self.assertEqual((body["outcome"], body["authorization"]), ("dispatched", "authorized_approval"))
        self.assertEqual(len(self.launches), 1)

    def test_completion_and_release_approvals_are_not_execution_authorization(self):
        self.write(todo_ticket(granted=False, authorization={"granted": False, "release_granted": True,
                                                             "commit_granted": True},
                               approvals={"workflow_complete": {"decision": "approved"}}))
        self.assertEqual(self.start()[1]["outcome"], "awaiting_approval")
        self.assertEqual(self.launches, [])

    def test_task_execute_is_never_requested_outside_start(self):
        self.write(todo_ticket(granted=False))
        status, body = self.call("POST", "/api/tasks/5/approval/request",
                                 {"action": "task_execute", "summary": "please run"})
        self.assertEqual(status, 409, body)


class StartConfiguration(KickoffFixture):
    def test_missing_configuration_is_actionable_and_starts_nothing(self):
        self.write(todo_ticket())
        self.httpd._execution_config = None  # read harmony.json: absent in the fixture repo
        status, body = self.start()
        self.assertEqual((status, body["outcome"]), (200, "missing_config"))
        self.assertIn("task execution is not set up for this project", body["message"])
        self.assertIn("docs/workflow.md", body["message"])
        self.assertEqual(self.ticket(5)["board"]["stage"], "Next")
        self.assertEqual(self.launches, [])

    def test_unspecified_model_without_defaults_and_unsupported_values_are_strict(self):
        self.write(todo_ticket())
        self.configure({"execution": {"version": 1, "defaults": False,
                                      "roles": {"writer": {"provider": "unknown", "model": "x", "effort": "low"}}}})
        body = self.start()[1]
        self.assertEqual(body["outcome"], "missing_config")
        text = " ".join(body["problems"])
        self.assertIn("reviewer model is not configured", text)
        self.assertIn("writer provider 'unknown' is unsupported", text)
        self.configure({"execution": {"version": 2}})
        self.assertIn("version must be 1", self.start(request_id="start-version-02")[1]["message"])

    def test_undefined_task_needs_scope_and_criteria(self):
        self.write(todo_ticket(acceptance_criteria=[]))
        body = self.start()[1]
        self.assertEqual(body["outcome"], "missing_config")
        self.assertIn("acceptance criteria", body["message"])

    def test_manual_override_wins_and_routing_advice_is_ignored(self):
        self.write(todo_ticket(execution_settings={"roles": {"writer": {"model": "claude-sonnet-5-5",
                                                                        "effort": "high"}}},
                               routing={"recommended_model": "something-else", "blocking": True}))
        self.configure({"execution": {"version": 1, "roles": {"writer": {"model": "claude-opus-5-5"}}}})
        body = self.start()[1]
        self.assertEqual(body["outcome"], "dispatched", body)
        self.assertEqual(body["settings"]["roles"]["writer"]["model"], "claude-sonnet-5-5")
        self.assertEqual(body["settings"]["sources"]["writer"], {"provider": "default", "model": "task",
                                                                 "effort": "task"})

    def test_project_role_binding_is_preserved(self):
        self.write(todo_ticket())
        self.configure({"roles": {"reviewer": {"command": "claude", "model": "claude-opus-5-5"}},
                        "execution": {"version": 1}})
        roles = self.start()[1]["settings"]
        self.assertEqual(roles["roles"]["reviewer"]["provider"], "claude")
        self.assertEqual(roles["sources"]["reviewer"]["provider"], "binding")

    def test_the_example_configuration_enables_the_documented_roles(self):
        raw = json.loads((ROOT / "examples" / "harmony.example.json").read_text())
        config = te.parse_config(raw)
        settings, problems = te.effective_settings(config, todo_ticket())
        self.assertEqual(problems, [])
        self.assertEqual(settings["roles"]["reviewer"], {"provider": "codex", "model": "gpt-6.1-sol",
                                                         "effort": "low"})
        self.assertEqual(settings["sources"]["writer"]["model"], "project")


class EverythingElseIsInert(KickoffFixture):
    def test_status_and_stage_saves_polls_sync_and_reopen_never_launch(self):
        self.write(todo_ticket())
        rev = lambda: self.ticket(5)["board"]["revision"]  # noqa: E731
        for patch in ({"stage": "In Progress"}, {"stage": "Next"}, {"status": "IMPLEMENTING"},
                      {"status": "REVIEW", "stage": "Blocked"}, {"status": "READY", "stage": "Next"},
                      {"next_action": "do it", "verification": "verified"}):
            status, body = self.call("PATCH", "/api/tasks/5", {**patch, "expected_revision": rev()})
            self.assertEqual(status, 200, (patch, body))
        for _ in range(3):
            self.call("GET", "/api/board")
        # The retired Mark Done is refused; Reopen of a task that is not Done or Cancelled is refused.
        self.assertEqual(self.call("POST", "/api/tasks/5/done", {"expected_revision": rev()})[0], 409)
        self.assertEqual(self.call("POST", "/api/tasks/5/reopen", {"expected_revision": rev()})[0], 409)
        self.assertFalse(any(e["action"] == "manual_close" for e in self.ticket(5)["history"]))
        # A historical Done reopened by hand goes to To Do and still launches nothing.
        doc = self.ticket(5)
        self.write({**doc, "status": "DONE", "board": {**doc["board"], "stage": "Done"}})
        status, body = self.call("POST", "/api/tasks/5/reopen", {"expected_revision": rev()})
        self.assertEqual((status, body["card"]["board"]["stage"]), (200, "Next"))
        self.assertEqual((self.dispatched, self.launches), ([], []))
        self.assertEqual(list((self.workflow / "executions").glob("*.json")), [])

    def test_start_is_refused_off_todo_and_for_done_cards(self):
        self.write(todo_ticket(board={"stage": "In Progress", "revision": 1}))
        self.assertEqual(self.start()[0], 409)
        self.write(todo_ticket(status="DONE", board={"stage": "Done", "revision": 1}))
        self.assertEqual(self.start(request_id="start-done-00001")[0], 409)
        self.assertEqual(self.start(request_id="bad")[0], 400)
        self.assertEqual(self.launches, [])

    def test_done_is_refused_and_never_discards_an_active_claim(self):
        self.write(todo_ticket())
        self.start()
        revision = self.ticket(5)["board"]["revision"]
        self.assertEqual(self.call("POST", "/api/tasks/5/done", {"expected_revision": revision})[0], 409)
        self.assertEqual(self.call("PATCH", "/api/tasks/5", {"stage": "Done", "expected_revision": revision})[0], 409)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
        self.assertTrue(self.board()[5]["execution"]["active"])  # nothing manual establishes a stop

    def test_there_is_no_release_route_or_acknowledgement(self):
        self.write(todo_ticket())
        self.start()
        for body in ({"workflow_id": "5-w1"}, {"workflow_id": "5-w1", "acknowledge": True}):
            self.assertEqual(self.call("POST", "/api/tasks/5/execution/release", body)[0], 404)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
        self.assertFalse(hasattr(te, "release_guard"))


class RecorderActivity(KickoffFixture):
    """Confirmed recorder runs protect their task whether or not a ledger or graph knows them (finding 2)."""

    def test_a_task_with_only_recorder_activity_cannot_start_a_workflow(self):
        self.write(todo_ticket())
        self.write(todo_ticket(6))
        running_record(self.runs, 5, "5-writer-manual")
        with recorder_alive(5, "5-writer-manual"):
            status, body = self.start()
            self.assertEqual((status, body["outcome"]), (200, "already_active"), body)
            self.assertIn("5-writer-manual", body["message"])
            self.assertEqual(body["card"]["execution"]["state"], "running")  # proof, with no ledger claim
            self.assertIsNone(self.ledger()["active"])
            # An independent task is unaffected.
            self.assertEqual(self.start(6, request_id="start-task6-0001")[1]["outcome"], "dispatched")
        self.assertEqual([launch[:2] for launch in self.launches], [(6, "6-w1")])

    def test_uncertain_recorder_activity_also_blocks_start(self):
        self.write(todo_ticket())
        running_record(self.runs, 5, "5-writer-elsewhere", host="another-host")
        body = self.start()[1]
        self.assertEqual(body["outcome"], "already_active")
        self.assertEqual(body["card"]["execution"]["state"], "uncertain")
        self.assertEqual(self.launches, [])

    def test_a_dead_recorder_record_is_not_activity(self):
        self.write(todo_ticket())
        running_record(self.runs, 5, "5-writer-old")
        with mock.patch.object(run_observability, "process_probe", lambda pid: (5, ["/bin/zsh"])):
            self.assertEqual(self.start()[1]["outcome"], "dispatched")  # the pid is provably another process

    def test_the_worker_stops_before_a_phase_while_another_run_of_the_task_is_live(self):
        self.write(todo_ticket())
        self.start()
        reply = default_reply()

        def writer_then_outside_run(n, spec):
            if n == 1:
                running_record(self.runs, 5, "5-reviewer-manual", role="reviewer")
            return reply(n, spec)
        invoke, calls = self.genuine(writer_then_outside_run)
        with recorder_alive(5, "5-reviewer-manual", role="reviewer"):
            self.assertEqual(self.work(invoke), "stopped")
            self.assertEqual(self.board()[5]["execution"]["state"], "running")
        self.assertEqual([c["role"] for c in calls], ["writer"])
        self.assertIn("5-reviewer-manual", self.ledger()["active"]["reason"])


class WorkerFixture(KickoffFixture):
    def claim(self, ceiling: int = 2):
        self.configure({"execution": {"version": 1, "correction_ceiling": ceiling}})
        self.write(todo_ticket())
        self.start()

    def drive(self, reply=None, ceiling: int = 2) -> tuple[str, list[dict]]:
        self.claim(ceiling)
        invoke, calls = self.genuine(reply)
        return self.work(invoke), calls


class Worker(WorkerFixture):
    def test_provider_switch_blocks_start_with_none_and_allows_one(self):
        self.write(todo_ticket())
        status, result = self.call("POST", "/api/queue/providers", {
            "provider": "codex", "enabled": False, "expected_revision": 0,
        })
        self.assertEqual(status, 200, result)
        self.assertEqual(result["queue"]["revision"], 1)
        status, setup = self.call("GET", "/api/setup")
        self.assertEqual(status, 200)
        self.assertEqual(setup["provider_preferences"], {"revision": 1, "disabled": ["codex"]})
        self.call("POST", "/api/queue/providers", {
            "provider": "claude", "enabled": False, "expected_revision": 1,
        })
        status, result = self.start()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["outcome"], "missing_config")
        self.assertIn("at least one provider", result["message"])
        self.assertEqual(self.launches, [])
        status, result = self.call("POST", "/api/queue/providers", {
            "provider": "codex", "enabled": True, "expected_revision": 2,
        })
        self.assertEqual(status, 200, result)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.start()[1]["outcome"], "dispatched")

    def test_worker_waits_for_disabled_reviewer_then_uses_original_claim(self):
        from harmony import task_queue

        self.claim()
        board = self.board_obj()
        queue = task_queue.QueueStore(self.workflow)
        approved = self.ledger()["active"]
        reply = default_reply()

        def disable_after_writer(n, spec):
            if spec["role"] == "writer":
                task_queue.set_provider_enabled(board, provider="codex", enabled=False,
                                                expected_revision=queue.load()["revision"])
            return reply(n, spec)

        invoke, calls = self.genuine(disable_after_writer)

        def release_hold(_):
            active = self.ledger()["active"]
            self.assertEqual([call["role"] for call in calls], ["writer"])
            self.assertEqual(active["waiting_provider"], "codex")
            self.assertEqual(active["authorization"], approved["authorization"])
            self.assertEqual(active["execution_sha"], approved["execution_sha"])
            self.assertEqual(te.execution_view(self.workflow, self.runs, 5)["state"], "waiting_provider")
            task_queue.set_provider_enabled(board, provider="codex", enabled=True,
                                            expected_revision=queue.load()["revision"])

        with mock.patch.object(te.time, "sleep", side_effect=release_hold) as wait:
            self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual(wait.call_count, 1)
        self.assertEqual([call["role"] for call in calls], ["writer", "reviewer"])
        self.assertEqual(self.ledger()["active"]["workflow_id"], approved["workflow_id"])
        self.assertNotIn("waiting_provider", self.ledger()["active"])

    def test_pass_reaches_the_release_gate_with_recorded_independent_review(self):
        state, calls = self.drive()
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertTrue(calls[0]["run_id"].startswith("5-w1-implement-"))
        self.assertTrue(calls[1]["run_id"].startswith("5-w1-review-1-"))
        writer, reviewer = calls[0]["argv"], calls[1]["argv"]
        self.assertEqual(writer[:4], ["claude", "-p", "--model", "claude-opus-5-5"])
        self.assertIn(str(te.recorder.RELEASE_SETTINGS), writer)
        self.assertEqual(writer[writer.index("--effort") + 1], "medium")
        # Models as configured; the validation profile adds only narrowly scoped, invocation-level permissions.
        self.assertEqual(reviewer[:3], ["codex", "exec", "--json"])
        self.assertEqual(reviewer[reviewer.index("-m") + 1], "gpt-6.1-sol")
        self.assertIn("model_reasoning_effort=low", reviewer)
        self.assertNotIn("--sandbox", reviewer)
        self.assertIn('default_permissions="validation"', reviewer)
        self.assertIn('permissions.validation.filesystem={":root"="read",":tmpdir"="write",":slash_tmp"="write"}',
                      reviewer)
        command = "python3 -B -m unittest discover -s tests -p test_widget.py"
        self.assertEqual(writer[writer.index("--allowedTools") + 1:writer.index("--allowedTools") + 2],
                         [f"Bash({command})"])
        self.assertIn(command, calls[0]["prompt"])
        # The records are the recorder's own final records of exactly these attempts.
        record = json.loads((self.runs / f"{calls[1]['run_id']}.json").read_text())
        self.assertEqual((record["schema"], record["provider"], record["outcome"]["cli"]["value"]),
                         (te.recorder.SCHEMA, "codex", "success"))
        self.assertIsNone(record["outcome"]["review"]["value"])  # no annotation stands in for the verdict
        graph = self.graph()
        review = task_graph.node(graph, "review-1")
        self.assertEqual((review["state"], review["outcome"]), ("completed", "pass"))
        self.assertTrue(review["evidence_refs"][0].endswith(calls[1]["run_id"] + ".review.json"))
        self.assertEqual(task_graph.node(graph, "release")["state"], "pending")  # a human gate, not passed
        self.assertEqual(self.ledger()["active"]["state"], "awaiting_gate")  # the guard persists at the gate

    def test_failed_review_corrects_then_passes_within_the_ceiling(self):
        reviews = iter(["fail", "pass"])

        def reply(n, spec):
            if spec["role"] == "reviewer":
                return codex_events(verdict(next(reviews))), 0
            return claude_events(), 0
        state, calls = self.drive(reply)
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer", "correction", "reviewer"])
        self.assertIn("fail findings", calls[2]["prompt"])

    def test_exhausted_ceiling_ends_review_failed_and_releases_the_guard(self):
        state, calls = self.drive(default_reply("fail"), ceiling=0)
        self.assertEqual((state, len(calls)), ("review_failed", 2))
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["history"][-1]["outcome"], "review_failed")
        ticket = self.ticket(5)
        self.assertEqual((ticket["status"], ticket["board"]["stage"]), ("BLOCKED", "Blocked"))
        self.assertEqual(ticket["blocker"]["reason"], "Review failed; correction limit reached.")
        self.assertIn(calls[-1]["run_id"], ticket["board"]["next_action"])
        self.assertIn("Decide whether", ticket["board"]["next_action"])
        self.assertTrue(ticket["authorization"]["granted"])
        self.assertFalse(te.reconcile(self.board_obj(), 5, self.runs))
        self.assertEqual(ticket, self.ticket(5))

    def test_terminal_review_repair_is_durable_and_keeps_execution_separate(self):
        self.drive(default_reply("fail"), ceiling=2)
        ticket = self.ticket(5)
        # Simulate the crash gap: the ledger and graph settled, ticket write absent.
        ticket["history"] = [e for e in ticket["history"] if e["action"] != "review_blocked"]
        ticket.update(status="IMPLEMENTING", blocker=None)
        ticket["board"].update(stage="In Progress", gate="unknown", next_action="old instruction")
        self.write(ticket)
        before = self.ledger()
        card = self.board()[5]
        self.assertEqual(card["board"]["stage"], "Blocked")
        self.assertEqual(card["meta"]["blocker"]["value"], "Review failed; correction limit reached.")
        self.assertEqual(self.ledger(), before)
        self.assertEqual(len(before["history"][-1]["attempts"]), 6)
        proof = [{"task_id": "5", "run_id": "5-other", "state": "running",
                  "active": {"confirmed": True, "basis": "fixture"}}]
        self.assertEqual(te.execution_view(self.workflow, self.runs, 5, live=proof)["state"], "running")
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")

    def test_only_the_latest_exhausted_review_propagates(self):
        self.drive(default_reply("fail"), ceiling=0)
        ticket = self.ticket(5)
        ticket["history"] = [e for e in ticket["history"] if e["action"] != "review_blocked"]
        ticket.update(status="IMPLEMENTING", blocker=None)
        ticket["board"]["stage"] = "In Progress"
        self.write(ticket)
        for outcome in ("completed", "failed", "launch_failed", "cancelled", "superseded"):
            with self.subTest(outcome=outcome):
                ledger = self.ledger()
                ledger["history"][-1]["outcome"] = outcome
                self.assertFalse(te._sync_review_blocker(self.board_obj(), 5, ledger, "now"))
                self.assertEqual(self.ticket(5), ticket)
        ledger = self.ledger()
        ledger["active"] = {"workflow_id": "5-w2"}
        self.assertFalse(te._sync_review_blocker(self.board_obj(), 5, ledger, "now"))
        self.assertEqual(self.ticket(5), ticket)

    def test_exit_zero_without_a_verdict_is_not_a_review(self):
        def reply(n, spec):
            return (codex_events("Looks fine to me") if spec["role"] == "reviewer" else claude_events()), 0
        state, _ = self.drive(reply)
        self.assertEqual(state, "failed")
        self.assertIn("no valid verdict", self.ledger()["history"][-1]["reason"])

    def test_a_provider_error_fails_the_phase(self):
        state, _ = self.drive(lambda n, spec: (claude_events("boom", subtype="error_during_execution"), 1))
        self.assertEqual(state, "failed")
        self.assertEqual(task_graph.node(self.graph(), "implement")["state"], "failed")

    def test_launch_failure_is_truthful_and_the_graph_is_kept_for_the_next_start(self):
        self.claim()

        def missing(argv):
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        invoke, _ = self.genuine()
        state = self.work(lambda spec: run_recorder(spec, [], popen=missing))
        self.assertEqual(state, "launch_failed")
        self.assertEqual(self.board()[5]["execution"]["state"], "launch_failed")
        graph = self.graph()
        self.assertEqual(task_graph.node(graph, "implement")["state"], "failed")  # history kept
        self.to_todo()
        body = self.start(request_id="start-after-launch-fail")[1]
        self.assertEqual((body["outcome"], body["workflow_id"]), ("dispatched", "5-w2"), body)
        self.assertEqual(self.ledger()["active"]["graph_created_at"], graph["created_at"])
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")  # the failed phase restarts
        self.assertEqual(self.graph()["created_at"], graph["created_at"])

    def test_a_missing_record_is_recovery_required_and_never_retried(self):
        self.claim()
        calls = []
        self.assertEqual(self.work(lambda spec: calls.append(spec) or 0), "recovery_required")
        self.assertEqual(len(calls), 1)
        self.to_todo()
        self.assertEqual(self.start(request_id="start-during-recovery")[1]["outcome"], "already_active")
        self.assertEqual(len(self.launches), 1)

    def test_running_only_with_the_recorders_live_proof_whatever_the_ledger_state(self):
        self.claim()
        seen = {}

        def invoke(spec):
            plain = te.execution_view(self.workflow, self.runs, 5)
            proof = [{"task_id": "5", "run_id": spec["run_id"], "role": spec["role"], "state": "running",
                      "active": {"confirmed": True, "basis": "simulated proof"}}]
            seen.setdefault("plain", plain["state"])
            seen.setdefault("proved", te.execution_view(self.workflow, self.runs, 5, live=proof)["state"])
            return 0  # and no record: recovery_required
        self.assertEqual(self.work(invoke), "recovery_required")
        self.assertEqual(seen, {"plain": "launching", "proved": "running"})
        proof = [{"task_id": "5", "run_id": "anything", "role": "writer", "state": "running",
                  "active": {"confirmed": True, "basis": "simulated proof"}}]
        self.assertEqual(te.execution_view(self.workflow, self.runs, 5)["state"], "recovery_required")
        self.assertEqual(te.execution_view(self.workflow, self.runs, 5, live=proof)["state"], "running")

    def test_a_second_worker_with_the_wrong_token_does_not_own_the_claim(self):
        self.claim()
        self.assertEqual(te.run_worker(self.board_obj(), 5, "5-w1", "wrong-token", runs_dir=self.runs,
                                       invoke=lambda spec: self.fail("must not invoke"), lock=self.locks[-1]),
                         "not_owner")
        # Without the dispatcher's lock a second worker cannot even take it while the first lives.
        self.assertEqual(te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=self.runs,
                                       invoke=lambda spec: self.fail("must not invoke")), "not_owner")

    def test_product_spawn_records_a_proven_launch_failure(self):
        self.write(todo_ticket())
        self.httpd.execution_dispatch = lambda *a: None
        self.start()
        with mock.patch.object(te.subprocess, "Popen", side_effect=OSError("no python")):
            te.spawn_worker(self.board_obj(), 5, "5-w1", runs_dir=self.runs)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["history"][-1]["outcome"], "launch_failed")

    def test_product_spawn_hands_the_worker_lock_to_the_worker(self):
        self.write(todo_ticket())
        self.httpd.execution_dispatch = lambda *a: None
        self.start()
        seen = {}

        def popen(argv, **kwargs):
            seen["fd"] = argv[argv.index("--lock-fd") + 1]
            seen["pass_fds"] = kwargs["pass_fds"]
            seen["held"] = not te._worker_gone(self.workflow, 5)
            return None
        with mock.patch.object(te.subprocess, "Popen", popen):
            te.spawn_worker(self.board_obj(), 5, "5-w1", runs_dir=self.runs)
        self.assertEqual((seen["pass_fds"], seen["held"]), ((int(seen["fd"]),), True))
        self.assertEqual(self.ledger()["active"]["state"], "launching")

    def test_product_spawn_runs_the_frozen_package_and_records_a_failure_to_freeze_it(self):
        self.write(todo_ticket())
        self.httpd.execution_dispatch = lambda *a: None
        self.start()
        with mock.patch.object(te, "runtime_package", side_effect=OSError("disk full")):
            te.spawn_worker(self.board_obj(), 5, "5-w1", runs_dir=self.runs)
        self.assertEqual(self.ledger()["history"][-1]["outcome"], "launch_failed")
        self.write(todo_ticket(6))
        self.assertEqual(self.start(6, "start-000000000006")[0], 202)
        seen = {}

        def popen(argv, **kwargs):
            seen["script"] = argv[1]
        with mock.patch.object(te.subprocess, "Popen", popen), \
                mock.patch.object(te, "runtime_package", return_value=Path("/frozen/harmony")):
            te.spawn_worker(self.board_obj(), 6, "6-w1", runs_dir=self.runs)
        self.assertEqual(seen["script"], "/frozen/harmony/task_execution_runner.py")


class Revalidation(WorkerFixture):
    """The canonical ticket, configuration and consent are re-read before every provider start (finding 1)."""

    def changed_after_claim(self, mutate) -> tuple[str, list[dict]]:
        self.claim()
        mutate()
        invoke, calls = self.genuine()
        return self.work(invoke), calls

    def changed_between_phases(self, mutate) -> tuple[str, list[dict]]:
        reply = default_reply()

        def writer_then_change(n, spec):
            out = reply(n, spec)
            if n == 1:
                mutate()
            return out
        return self.drive(writer_then_change)

    def edit(self, **fields):
        def mutate():
            doc = self.ticket(5)
            for key, value in fields.items():
                doc[key] = value
            self.write(doc)
        return mutate

    def assertStopped(self, state, calls, expected_calls, why):
        self.assertEqual(state, "stopped")
        self.assertEqual(len(calls), expected_calls)
        active = self.ledger()["active"]
        self.assertEqual(active["state"], "stopped")  # still guarded, with the reason
        self.assertIn(why, active["reason"])
        self.assertEqual(self.board()[5]["execution"]["state"], "stopped")

    def test_changed_scope_after_the_claim_is_never_sent(self):
        state, calls = self.changed_after_claim(self.edit(scope={"summary": "UNAPPROVED_CHANGED_SCOPE"}))
        self.assertStopped(state, calls, 0, "changed after Start")

    def test_changes_between_phases_stop_before_the_next_provider_start(self):
        cases = {
            "criteria": (self.edit(acceptance_criteria=["something else"]), "changed after Start"),
            "task model override": (self.edit(execution_settings={"roles": {"reviewer": {"model": "gpt-other"}}}),
                                    "changed after Start"),
            "project model": (lambda: self.configure({"execution": {"version": 1, "roles": {
                "reviewer": {"model": "gpt-other"}}}}), "changed after Start"),
            "authorization": (self.edit(authorization={"granted": False}), "authorization was withdrawn"),
            "blocker": (self.edit(blocker={"reason": "wait", "human_action": "Decide"}), "blocker"),
        }
        for name, (mutate, why) in cases.items():
            with self.subTest(name):
                self.setUp()
                try:
                    state, calls = self.changed_between_phases(mutate)
                    self.assertStopped(state, calls, 1, why)
                    self.assertNotIn("gpt-other", json.dumps([c["argv"] for c in calls]))
                finally:
                    self.doCleanups()

    def test_unchanged_work_resumes_the_same_workflow_by_start(self):
        doc = todo_ticket()
        state, calls = self.changed_between_phases(self.edit(acceptance_criteria=["something else"]))
        self.assertEqual(state, "stopped")
        self.write({**self.ticket(5), "acceptance_criteria": doc["acceptance_criteria"]})  # restored
        self.to_todo()
        body = self.start(request_id="start-resume-0001")[1]
        self.assertEqual((body["outcome"], body["workflow_id"], body.get("resumed")), ("dispatched", "5-w1", True))
        invoke, more = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in more], ["reviewer"])  # the graph continues; nothing reruns

    def test_changed_work_needs_its_own_authorization_and_continues_the_graph(self):
        self.write({**todo_ticket(granted=False)})
        request = self.start()[1]["approval_request"]
        self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        reply = default_reply()

        def writer_then_change(n, spec):
            out = reply(n, spec)
            self.edit(scope={"summary": "A different widget"})()
            return out
        invoke, calls = self.genuine(writer_then_change)
        self.assertEqual(self.work(invoke), "stopped")
        self.to_todo()
        body = self.start(request_id="start-changed-0001")[1]
        self.assertEqual(body["outcome"], "awaiting_approval")  # the consumed approval covers only its workflow
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")  # still guarded meanwhile
        self.assertEqual(len(self.launches), 1)


class RecordBinding(WorkerFixture):
    """Only the recorder's own final record of exactly the reserved attempt advances the graph (finding 4)."""

    def assertNotAdvanced(self, state, why):
        self.assertEqual(state, "recovery_required")
        self.assertIn(why, self.ledger()["active"]["reason"])
        implement = task_graph.node(self.graph(), "implement")
        self.assertEqual((implement["state"], implement["run_ids"]), ("running", []))

    def test_a_run_id_collision_is_refused_before_invoking(self):
        self.claim()
        old = {"task_id": "5", "role": "writer", "run_id": "5-w1-implement-deadbeef", "runs_dir": self.runs,
               "argv": te.build_invocation("writer", self.ledger()["active"]["settings"])}
        self.assertEqual(run_recorder(old, claude_events()), 0)  # a genuine earlier success under that id
        with mock.patch.object(te.secrets, "token_hex", lambda n: "deadbeef"):
            state = self.work(lambda spec: self.fail("a colliding run id must never be invoked"))
        self.assertEqual(state, "stopped")
        self.assertIn("already exists", self.ledger()["active"]["reason"])
        self.assertEqual(task_graph.node(self.graph(), "implement")["state"], "pending")

    def test_a_nonzero_recorder_exit_never_consumes_an_earlier_success_record(self):
        self.claim()
        earlier = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)

        def invoke(spec):
            # A genuine success record for this id that predates the invocation, and a refusing recorder.
            with mock.patch.object(te.recorder, "_now", lambda: earlier.isoformat(timespec="milliseconds")):
                run_recorder(spec, claude_events())
            return 2
        self.assertNotAdvanced(self.work(invoke), "does not start after")

    def test_an_exit_code_that_contradicts_the_record_is_not_proof(self):
        self.claim()

        def invoke(spec):
            self.assertEqual(run_recorder(spec, claude_events()), 0)  # the record says exit 0 ...
            return 2  # ... but the recorder invocation reported 2
        self.assertNotAdvanced(self.work(invoke), "but its record says 0")

    def test_wrong_provider_model_or_stream_is_not_proof(self):
        def as_claude(spec):
            argv = ["claude", "-p", "--model", spec["argv"][spec["argv"].index("-m") + 1], "--output-format",
                    "stream-json", "--verbose", "--permission-mode", "plan"]
            return run_recorder(spec, claude_events(verdict("pass")), argv=argv)

        def other_model(spec):
            argv = list(spec["argv"])
            argv[argv.index("--model") + 1] = "claude-other"
            return run_recorder(spec, claude_events(), argv=argv)

        def other_stream(spec):
            elsewhere = self.tmp / "elsewhere"
            code = run_recorder(spec, claude_events(), runs_dir=elsewhere)
            (self.runs / f"{spec['run_id']}.json").write_text((elsewhere / f"{spec['run_id']}.json").read_text())
            return code

        default = default_reply()
        for name, writer, reviewer, why in (
                ("provider", None, as_claude, "provider 'claude' is not 'codex'"),
                ("model", other_model, None, "requested model 'claude-other'"),
                ("stream", other_stream, None, "not this attempt's reserved stream")):
            with self.subTest(name):
                self.setUp()
                try:
                    self.claim()

                    def invoke(spec, writer=writer, reviewer=reviewer):
                        custom = writer if spec["role"] == "writer" else reviewer
                        if custom is not None:
                            return custom(spec)
                        return run_recorder(spec, *default(0, spec))
                    state = self.work(invoke)
                    self.assertEqual(state, "recovery_required")
                    self.assertIn(why, self.ledger()["active"]["reason"])
                    graph = self.graph()
                    self.assertFalse(task_graph.review_passed(graph))
                finally:
                    self.doCleanups()


class ExistingGraphs(WorkerFixture):
    """A compatible, ready existing graph is continued as it stands; others get specific reasons (finding 5)."""

    def lay_out(self, **kwargs) -> dict:
        return self.graph_store().create("5", **{"correction_ceiling": te.HISTORICAL_DEFAULT_CEILING, "investigators": 0,
                                                 "release": True, **kwargs})

    def test_a_ready_existing_graph_is_continued_without_rewriting_its_history(self):
        self.write(todo_ticket())
        created = self.lay_out()
        self.graph_store().transition("5", "start", "implement", model="claude-opus-5-5")
        self.graph_store().transition("5", "complete", "implement", run_ids=["5-manual-writer-1"])
        before = self.graph()
        body = self.start()[1]
        self.assertEqual(body["outcome"], "dispatched", body)
        active = self.ledger()["active"]
        self.assertEqual((active["graph_created_at"], active["graph_revision"]),
                         (created["created_at"], before["revision"]))
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["reviewer"])  # independent review still runs
        graph = self.graph()
        self.assertEqual(graph["created_at"], created["created_at"])
        self.assertEqual(task_graph.node(graph, "implement")["run_ids"], ["5-manual-writer-1"])

    def test_an_active_graph_is_refused_and_left_alone(self):
        self.write(todo_ticket())
        self.lay_out()
        self.graph_store().transition("5", "start", "implement", model="claude-opus-5-5")
        before = (self.workflow / "graphs" / "5.json").read_bytes()
        body = self.start()[1]
        self.assertEqual(body["outcome"], "missing_config")
        self.assertIn("is active (implement running)", body["message"])
        self.assertEqual((self.workflow / "graphs" / "5.json").read_bytes(), before)
        self.assertEqual(self.launches, [])

    def test_incompatible_history_gets_specific_reasons_and_no_deletion_advice(self):
        self.write(todo_ticket())
        self.lay_out(investigators=1, correction_ceiling=1)
        body = self.start()[1]
        self.assertEqual(body["outcome"], "missing_config")
        text = " ".join(body["problems"])
        self.assertIn("unfinished investigators (investigate-1)", text)
        self.assertIn(f"allows 1 correction(s) but the effective correction ceiling is {te.HISTORICAL_DEFAULT_CEILING}",
                      text)
        self.assertNotIn("delete", text.lower())
        self.assertNotIn("remove", text.lower())
        self.assertEqual(self.launches, [])

    def test_a_graph_laid_out_under_the_old_default_is_not_silently_expanded(self):
        self.configure({"execution": {"version": 1, "budget": {"max_minutes": 240}}})  # the trial's three rounds
        self.write(todo_ticket())
        self.lay_out(correction_ceiling=2)
        before = (self.workflow / "graphs" / "5.json").read_bytes()
        body = self.start()[1]
        self.assertEqual(body["outcome"], "missing_config")
        self.assertIn("execution_settings.correction_ceiling to 2", " ".join(body["problems"]))
        self.assertEqual((self.workflow / "graphs" / "5.json").read_bytes(), before)
        self.assertEqual(self.launches, [])

    def test_a_graph_already_past_review_has_nothing_to_run(self):
        self.write(todo_ticket())
        self.lay_out()
        self.graph_store().transition("5", "start", "implement", model="m")
        self.graph_store().transition("5", "complete", "implement", run_ids=["5-manual-writer-1"])
        self.graph_store().transition("5", "start", "review-1", model="m")
        self.graph_store().transition("5", "complete", "review-1", run_ids=["5-manual-review-1"],
                                      evidence=["evidence/review.md"], outcome="pass")
        self.assertIn("nothing is left to run", self.start()[1]["message"])


class Reconciliation(WorkerFixture):
    """Evidence-only settling after the worker is lost; nothing is launched from it (finding 6)."""

    CHILD = r'''
import json, sys, time, types
from pathlib import Path
root, workflow, repo, runs, mode, arg, gate = sys.argv[1:8]
sys.path.insert(0, root)
from harmony import task_execution as te

def tripwire(*a, **k):
    raise AssertionError("a process was started: %r" % (a,))

te.subprocess = types.SimpleNamespace(Popen=tripwire, run=tripwire)
te.recorder.subprocess = types.SimpleNamespace(Popen=tripwire, run=tripwire)
te.run_observability.subprocess = types.SimpleNamespace(run=tripwire)
te.PROBE = lambda project_root, settings: []  # simulated environment probe: nothing on this machine is probed
board = te.store.Board(Path(workflow), Path(repo))
while not Path(gate).exists():
    time.sleep(0.005)
if mode == "kickoff":
    try:
        config = {"execution": {"version": 1, "validation": {
            "test_suites": [{"directory": "tests", "pattern": "test_widget.py"}]}}}
        out = te.kickoff(board, te.parse_config(config), 5, request_id=arg,
                         expected_revision=1, actor="process", now=te.store.utc_now())
        print(json.dumps({"outcome": out["outcome"]}))
    except te.store.StoreError as exc:
        print(json.dumps({"outcome": "refused", "code": exc.code}))
elif mode == "dispatch":
    got = te.begin_dispatch(board, 5, arg)
    print(json.dumps({"token": got is not None}), flush=True)
    time.sleep(0.5)  # hold the worker lock as a live worker would
elif mode == "reconcile":
    print(json.dumps({"changed": te.reconcile(board, 5, Path(runs), [])}))
'''

    def processes(self, mode: str, args: list[str]) -> list[dict]:
        script = self.tmp / "child.py"
        script.write_text(self.CHILD)
        gate = self.tmp / f"gate-{mode}"
        children = [subprocess.Popen([sys.executable, "-B", str(script), str(ROOT), str(self.workflow),
                                      str(self.repo), str(self.runs), mode, arg, str(gate)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for arg in args]
        gate.write_text("go")
        out = []
        for child in children:
            stdout, stderr = child.communicate(timeout=60)
            self.assertEqual(child.returncode, 0, stderr)
            out.append(json.loads(stdout.strip().splitlines()[-1]))
        return out

    def fresh_reconcile(self) -> bool:
        return self.processes("reconcile", ["-"])[0]["changed"]

    def lose_worker_after(self, n_dies: int, *, record: bool = True, reserve_only: bool = False):
        reply = default_reply()
        invoke, calls = self.genuine()

        def dying(spec):
            calls.append(spec)
            if len(calls) == n_dies:
                if reserve_only:
                    te.recorder._reserve(Path(spec["runs_dir"]), spec["run_id"])
                elif record:
                    run_recorder(spec, *reply(len(calls), spec))
                raise Died()
            return run_recorder(spec, *reply(len(calls), spec))
        self.claim()
        with self.assertRaises(Died):
            self.work(dying)
        self.worker_exits()
        return calls

    def test_multi_process_starts_claim_exactly_one_workflow(self):
        self.write(todo_ticket())
        outcomes = [o["outcome"] for o in self.processes("kickoff", [f"start-process-{i:02d}" for i in range(6)])]
        self.assertEqual(outcomes.count("dispatched"), 1, outcomes)
        self.assertEqual(self.ledger()["sequence"], 1)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")

    def test_multi_process_dispatch_issues_one_token(self):
        self.write(todo_ticket())
        self.httpd.execution_dispatch = lambda *a: None
        self.start()
        tokens = [o["token"] for o in self.processes("dispatch", ["5-w1"] * 5)]
        self.assertEqual(tokens.count(True), 1, tokens)

    def test_a_completed_attempt_is_applied_once_from_a_fresh_process(self):
        calls = self.lose_worker_after(1)
        active = self.ledger()["active"]
        self.assertEqual((active["state"], active["attempts"][-1]["state"]), ("active", "invoking"))
        self.assertTrue(self.fresh_reconcile())
        graph = self.graph()
        implement = task_graph.node(graph, "implement")
        self.assertEqual((implement["state"], implement["run_ids"]), ("completed", [calls[0]["run_id"]]))
        active = self.ledger()["active"]
        self.assertEqual((active["state"], active["attempts"][-1]["state"]), ("stopped", "recorded"))
        # Idempotent, from polls or another fresh process alike; nothing is launched.
        self.assertFalse(self.fresh_reconcile())
        self.call("GET", "/api/board")
        self.assertEqual(self.graph()["revision"], graph["revision"])
        self.assertEqual(len(self.launches), 1)
        # Start continues the same workflow with the remaining phase only.
        self.to_todo()
        body = self.start(request_id="start-after-loss-1")[1]
        self.assertEqual((body["outcome"], body["workflow_id"]), ("dispatched", "5-w1"), body)
        invoke, more = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in more], ["reviewer"])

    def test_a_lost_review_is_applied_to_the_gate_from_its_own_verdict(self):
        self.lose_worker_after(2)
        self.assertTrue(self.fresh_reconcile())
        self.assertEqual(self.ledger()["active"]["state"], "awaiting_gate")
        review = task_graph.node(self.graph(), "review-1")
        self.assertEqual((review["state"], review["outcome"]), ("completed", "pass"))

    def test_nothing_is_settled_while_the_worker_lives(self):
        self.claim()
        invoke, _ = self.genuine()

        def dying(spec):
            invoke(spec)
            raise Died()
        with self.assertRaises(Died):
            self.work(dying)
        self.assertFalse(self.fresh_reconcile())  # the worker lock is still held
        self.call("GET", "/api/board")
        self.assertEqual(self.ledger()["active"]["attempts"][-1]["state"], "invoking")

    def test_the_fault_gap_before_the_recorder_reserved_is_settled_as_not_launched(self):
        self.lose_worker_after(1, record=False)
        self.call("GET", "/api/board")  # a poll settles it; nothing is launched
        active = self.ledger()["active"]
        self.assertEqual((active["state"], active["attempts"][-1]["state"]), ("stopped", "not_launched"))
        self.assertEqual(task_graph.node(self.graph(), "implement")["state"], "failed")
        self.to_todo()
        self.assertEqual(self.start(request_id="start-after-gap-01")[1]["workflow_id"], "5-w1")
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])

    def test_a_reserved_run_without_a_final_record_stays_guarded(self):
        self.lose_worker_after(1, reserve_only=True)
        self.assertTrue(self.fresh_reconcile())
        self.assertEqual(self.ledger()["active"]["state"], "recovery_required")
        self.assertFalse(self.fresh_reconcile())
        # Status changes, the retired Done and Start never discard uncertain protection.
        self.assertEqual(self.call("POST", "/api/tasks/5/done",
                                   {"expected_revision": self.ticket(5)["board"]["revision"]})[0], 409)
        self.assertEqual(self.call("POST", "/api/tasks/5/reopen",
                                   {"expected_revision": self.ticket(5)["board"]["revision"]})[0], 409)
        self.to_todo()
        self.assertEqual(self.start(request_id="start-uncertain-1")[1]["outcome"], "already_active")
        self.assertEqual(self.ledger()["active"]["state"], "recovery_required")

    def test_uncertain_live_evidence_is_never_treated_as_stopped(self):
        calls = self.lose_worker_after(1, reserve_only=True)
        live = [{"task_id": "5", "run_id": calls[0]["run_id"], "role": "writer", "state": "running (process not "
                 "checkable)", "active": {"confirmed": False, "basis": "recorder process not checkable"}}]
        self.assertFalse(te.reconcile(self.board_obj(), 5, self.runs, live))
        self.assertEqual(self.ledger()["active"]["attempts"][-1]["state"], "invoking")

    def invalid_writer(self, code: int, tamper) -> tuple[Path, bytes]:
        """The writer's genuine record is replaced by an invalid one and the invoker reports `code`."""
        self.claim()
        saved: dict = {}

        def invoke(spec):
            self.assertEqual(run_recorder(spec, claude_events()), 0)
            path = self.runs / f"{spec['run_id']}.json"
            saved.update(path=path, genuine=path.read_bytes())
            record = json.loads(saved["genuine"])
            tamper(record)
            path.write_text(json.dumps(record))
            return code
        self.assertEqual(self.work(invoke), "recovery_required")
        attempt = self.ledger()["active"]["attempts"][-1]
        self.assertEqual((attempt["state"], attempt["exit_code"]), ("invalid", code))  # the original exit is durable
        return saved["path"], saved["genuine"]

    def assertStillGuarded(self) -> None:
        ledger = te.Ledger(self.workflow, 5).path.read_bytes()
        graph = self.graph()
        self.assertFalse(self.fresh_reconcile())
        self.call("GET", "/api/board")
        self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), ledger)  # nothing rewritten
        self.assertEqual(self.graph()["revision"], graph["revision"])
        active = self.ledger()["active"]
        self.assertEqual((active["state"], active["attempts"][-1]["state"]), ("recovery_required", "invalid"))
        implement = task_graph.node(self.graph(), "implement")
        self.assertEqual((implement["state"], implement["run_ids"]), ("running", []))

    def test_an_invalid_attempt_settles_once_from_corrected_genuine_evidence(self):
        def other_model(record):
            record["model"]["requested"]["value"] = "claude-other"
        path, genuine = self.invalid_writer(0, other_model)
        run_id = self.ledger()["active"]["attempts"][-1]["run_id"]
        self.assertStillGuarded()  # the unchanged invalid record never settles it
        path.write_bytes(genuine)  # the attempt's own genuine, bound final record arrives
        self.assertTrue(self.fresh_reconcile())
        implement = task_graph.node(self.graph(), "implement")
        self.assertEqual((implement["state"], implement["run_ids"]), ("completed", [run_id]))
        active = self.ledger()["active"]
        self.assertEqual((active["state"], active["attempts"][-1]["state"]), ("stopped", "recorded"))
        revision = self.graph()["revision"]
        self.assertFalse(self.fresh_reconcile())  # exactly once
        self.call("GET", "/api/board")
        self.assertEqual(self.graph()["revision"], revision)
        self.assertEqual(len(self.launches), 1)  # evidence only: no launch, no retry
        self.assertEqual(len(self.ledger()["active"]["attempts"]), 1)

    def test_a_known_nonzero_invocation_never_advances_on_success_shaped_evidence(self):
        def other_model(record):
            record["model"]["requested"]["value"] = "claude-other"
        path, genuine = self.invalid_writer(2, other_model)
        self.assertStillGuarded()
        # A success-shaped record (exit 0), however well bound otherwise, contradicts the persisted exit 2.
        path.write_bytes(genuine)
        self.fresh_reconcile()  # re-read: at most the recovery reason is updated
        self.assertStillGuarded()
        self.assertIn("the recorder exited 2 but its record says 0", self.ledger()["active"]["reason"])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.ledger()["active"]["attempts"]), 1)

    def test_the_dispatch_gap_is_settled_only_after_the_worker_is_gone(self):
        self.claim()
        self.assertFalse(self.fresh_reconcile())  # the dispatched worker (its lock) is alive
        self.worker_exits()
        self.assertTrue(self.fresh_reconcile())
        self.assertEqual(self.ledger()["active"]["state"], "stopped")
        self.to_todo()
        self.assertEqual(self.start(request_id="start-after-dispatch-gap")[1]["workflow_id"], "5-w1")
        self.assertEqual(len(self.launches), 2)


class StartPage(KickoffFixture):
    page = LifecyclePage.page  # the shared jsdom page driver, without LifecyclePage's own tests
    real = LifecyclePage.real

    def start_preview(self):
        self.write(todo_ticket(granted=False))
        responses = self.real()
        path = "/api/tasks/5/managed-review/preview"
        status, offer = self.call("POST", path, {"expected_revision": 1, "intent": "start"})
        self.assertEqual(status, 200, offer)
        responses[path] = {"body": offer}
        return responses

    def test_start_shows_on_todo_cards_only_and_opens_the_bound_offer(self):
        shots = self.page("#kanban", self.start_preview(), [
            {"snapshot": "before"}, {"click": '#lanes .card[data-id="5"] .start'},
            {"eval": "if(document.querySelector('.execution-confirmation .primary')?.textContent !== 'Approve & start') throw Error('Missing approval')"},
            {"snapshot": "after"}])
        before = shots["before"]["kanban"]
        self.assertEqual(before["move"], 0)
        self.assertEqual(before["start"]["5"], {"text": "Start", "disabled": False})
        self.assertIsNone(before["start"]["2"])
        self.assertIsNone(before["start"]["1"])
        self.assertEqual(shots["after"]["requests"], [{
            "path": "/api/tasks/5/managed-review/preview", "method": "POST",
            "body": {"expected_revision": 1, "intent": "start"}}])
        self.assertEqual(self.launches, [])

    def test_handoff_link_only_opens_the_start_confirmation(self):
        shots = self.page("#kanban/start/5", self.start_preview(), [
            {"waitFor": "document.querySelector('.execution-confirmation[open] .primary')?.textContent === 'Approve & start'"},
            {"click": ".execution-confirmation .ghost"}, {"snapshot": "dismissed"}])
        self.assertEqual([r["path"] for r in shots["dismissed"]["requests"]],
                         ["/api/tasks/5/managed-review/preview"])
        self.assertEqual(self.launches, [])

    def test_a_network_failure_retries_the_same_review_token(self):
        responses = self.start_preview()
        confirm = ".execution-confirmation .primary"
        shots = self.page("#kanban", responses, [
            {"click": '#lanes .card[data-id="5"] .start'}, {"click": confirm},
            {"eval": "if (!document.querySelector('.execution-confirmation .error') || document.querySelector('.execution-confirmation .primary').disabled) throw Error('Missing retry')"},
            {"click": confirm}, {"snapshot": "retried"}])
        first, second = [r for r in shots["retried"]["requests"] if r["path"].endswith("/approve")]
        self.assertEqual(first["body"], second["body"])
        self.assertEqual(first["body"]["review_token"],
                         responses["/api/tasks/5/managed-review/preview"]["body"]["review_token"])

    def test_a_stopped_workflow_keeps_start_enabled_and_others_disable_it(self):
        self.write(todo_ticket())
        responses = self.real()
        board = responses["/api/board"]["body"]
        card = next(c for c in board["cards"] if c["id"] == 5)
        card["execution"] = {"state": "stopped", "label": te.LABELS["stopped"], "active": True,
                             "workflow_id": "5-w1"}
        stopped = self.page("#kanban", responses, [{"snapshot": "s"}])["s"]["kanban"]["start"]["5"]
        card["execution"] = {"state": "recovery_required", "label": te.LABELS["recovery_required"], "active": True,
                             "workflow_id": "5-w1"}
        guarded = self.page("#kanban", responses, [{"snapshot": "s"}])["s"]["kanban"]["start"]["5"]
        self.assertEqual((stopped["disabled"], guarded["disabled"]), (False, True))

    def test_a_stopped_card_moves_to_todo_with_a_stage_only_patch_that_launches_nothing(self):
        self.write(todo_ticket(board={"stage": "In Progress", "revision": 1, "verification": "verified"}))
        responses = self.real()
        card = next(c for c in responses["/api/board"]["body"]["cards"] if c["id"] == 5)
        card["execution"] = {"state": "stopped", "label": te.LABELS["stopped"], "active": True, "workflow_id": "5-w1"}
        responses["/api/tasks/5"] = {"body": {"ok": True, "card": self.board()[5]}}
        shots = self.page("#kanban", responses, [
            {"snapshot": "before"}, {"click": '#lanes .card[data-id="5"] .to-todo'}, {"snapshot": "saved"}])
        self.assertEqual(shots["before"]["kanban"]["actions"]["5"], ["Inspect", "Move to To Do", "Cancel"])
        self.assertEqual(shots["before"]["kanban"]["edit"], 0)  # no card editor
        patches = [r for r in shots["saved"]["requests"] if r["method"] == "PATCH"]
        self.assertEqual(patches, [{"path": "/api/tasks/5", "method": "PATCH",
                                    "body": {"stage": "Next", "expected_revision": 1}}])
        self.assertIn("Nothing was started", shots["saved"]["status"]["text"])
        self.assertEqual(self.launches, [])

    def test_inspect_shows_the_manual_audit_and_the_execution_offer_without_a_release_control(self):
        self.write(todo_ticket(granted=False, board={"stage": "Next", "revision": 1, "verification": "verified"}))
        self.start()
        text = self.page("#inspect/5", self.real(), [{"snapshot": "s"}])["s"]["inspect"]
        blob = json.dumps(text)
        self.assertIn("Manual audit", blob)
        self.assertIn("Record checked", blob)
        self.assertIn("widget renders", blob)
        self.assertIn("gpt-6.1-sol", blob)
        self.assertIn("awaiting execution approval", blob)
        self.assertNotIn("confirmed not running", blob)


# --------------------------------------------------------------------------
# Execution queue (harmony/task_queue.py): Queue after the current workflow, one at a time, each only with its
# own approval. Dispatch is the same kickoff as Start. A worker's exit is simulated by `chain`, the same
# task_queue.advance call the worker runner makes after releasing its lock.
# --------------------------------------------------------------------------

from harmony import task_queue  # noqa: E402


def failing_probe(project_root, settings) -> list[dict]:
    return [{"id": "simulated", "label": "simulated environment", "state": "problem",
             "detail": "simulated: the validation interpreter is missing", "remedy": "install it"}]


class QueueFixture(WorkerFixture):
    def setUp(self) -> None:
        super().setUp()
        self.configure({"execution": {"version": 1, "correction_ceiling": 0}})

    def queue(self) -> dict:
        return self.call("GET", "/api/queue")[1]["queue"]

    def add(self, task_id: int, revision: int | None = None):
        if revision is None:
            revision = self.ticket(task_id)["board"]["revision"]
        return self.call("POST", "/api/queue/add", {"task_id": task_id, "expected_revision": revision})

    def act(self, action: str, **body):
        body.setdefault("expected_revision", self.queue()["revision"])
        return self.call("POST", f"/api/queue/{action}", body)

    def chain(self, exited: tuple | None = None) -> dict:
        """What the worker runner does after releasing its lock: one queue advance, naming the exited workflow."""
        return task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=te.live_runs(self.runs),
                                  actor="execution-queue", now=te._now(), dispatch=self.fake_dispatch,
                                  runs_dir=self.runs, probe=ok_probe, exited=exited)

    def run_to_end(self, task_id: int, reply=None) -> str:
        """The last dispatched worker of `task_id` runs to its end and exits, releasing its lock."""
        index = max(i for i, launch in enumerate(self.launches) if launch[0] == task_id)
        _, workflow_id, token = self.launches[index]
        invoke, _ = self.genuine(reply)
        lock = self.locks[index]
        state = te.run_worker(self.board_obj(), task_id, workflow_id, token, runs_dir=self.runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=lock)
        lock.close()
        return state

    def decide_approval(self, task_id: int, request: dict, decision: str = "approve"):
        return self.call("POST", f"/api/tasks/{task_id}/approval/decide", {
            "request_id": request["id"], "action": "task_execute", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": decision})


class QueueAction(QueueFixture):
    def test_queue_when_idle_runs_the_approved_task_and_start_stays_run_now(self):
        self.write(todo_ticket(5))
        self.write(todo_ticket(6))
        status, body = self.add(5)
        self.assertEqual((status, body["queued"]), (200, True), body)
        self.assertEqual(self.launches[0][:2], (5, "5-w1"))
        self.assertEqual(body["queue"]["current"]["task_id"], 5)
        self.assertEqual(self.ticket(5)["history"][-1]["action"], "kickoff")  # the same kickoff as Start
        # Queue while it runs: the second task waits; it is not started.
        self.assertTrue(self.add(6)[1]["queued"])
        self.assertEqual(len(self.launches), 1)
        view = self.queue()
        self.assertEqual(([e["task_id"] for e in view["entries"]], view["state"]), ([6], "running"))
        # Start is still "run now": it is never routed through the queue.
        self.write(todo_ticket(7))
        status, body = self.start(7, request_id="start-run-now-0007")
        self.assertEqual((status, body["outcome"]), (202, "dispatched"))
        self.assertEqual([launch[0] for launch in self.launches], [5, 7])
        self.assertFalse(task_queue.contains(self.board_obj(), 7))

    def test_to_do_is_not_the_queue_and_polls_and_moves_never_queue_or_launch(self):
        self.write(todo_ticket(5))
        self.write(todo_ticket(6, board={"stage": "Blocked", "revision": 1}))
        self.to_todo(6)
        for _ in range(3):
            self.call("GET", "/api/board")
            self.call("GET", "/api/queue")
        self.assertEqual(self.launches, [])
        self.assertFalse(task_queue.QueueStore(self.workflow).path.exists())
        self.assertEqual(self.queue()["state"], "empty")
        # Only a To Do card can be queued, and only once.
        self.write(todo_ticket(7, board={"stage": "In Progress", "revision": 1}))
        self.assertEqual(self.add(7)[0], 409)
        self.add(5)
        self.assertEqual(self.add(5)[0], 409)

    def test_an_unauthorized_task_is_queued_with_a_request_only_approval_and_runs_once_approved(self):
        self.write(todo_ticket(5, granted=False))
        status, body = self.add(5)
        self.assertEqual((status, body["queued"]), (200, True), body)
        request = body["approval"]["approval_request"]
        self.assertEqual((request["action"], request["via"]), ("task_execute", "preparation"))
        self.assertEqual(self.launches, [])
        entry = body["queue"]["entries"][0]
        self.assertEqual((entry["eligible"], body["queue"]["state"]), (False, "waiting"))
        self.assertIn("needs execution approval", body["queue"]["message"])
        self.assertIsNone(self.ledger(5)["pending_intent"])  # never a Start intent
        self.act("advance")  # Run next does nothing for an unapproved head
        self.assertEqual(self.launches, [])
        status, decided = self.decide_approval(5, request)
        self.assertEqual(status, 200, decided)
        self.assertEqual(decided["queue"]["dispatched"], [[5, "5-w1"]])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.ledger(5)["active"]["authorization"]["state"], "authorized_approval")

    def test_a_deferred_approval_starts_nothing(self):
        self.write(todo_ticket(5, granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.decide_approval(5, request, "defer")
        self.act("advance")
        self.assertEqual(self.launches, [])
        self.assertFalse(self.queue()["entries"][0]["eligible"])

    def test_an_undefined_task_is_not_queued_and_preparation_is_offered(self):
        self.write(todo_ticket(5, acceptance_criteria=[]))
        status, body = self.add(5)
        self.assertEqual((status, body["queued"]), (200, False))
        self.assertIn("acceptance criteria", body["message"])
        self.assertTrue(body["actions"])
        self.assertEqual(self.queue()["entries"], [])


class PreparedSerialQueue(QueueFixture):
    def setUp(self):
        super().setUp()
        from harmony import task_evidence
        self.configure({"execution": {"version": 1, "correction_ceiling": 0, "budget": {"max_minutes": 20},
                                      "unattended": {"validation_retries": 0, "recovery_retries": 0}}})
        (self.repo / "tests").mkdir(exist_ok=True)
        self.suite = self.repo / "tests/test_widget.py"
        self.suite.write_text("import unittest\nclass Check(unittest.TestCase):\n def test_result(self): self.assertTrue(True)\n")
        fingerprint = mock.patch.object(task_evidence, "FINGERPRINT", return_value="unchanged-fixture-checkout")
        fingerprint.start()
        self.addCleanup(fingerprint.stop)

    def prepare_queue(self, *, human_acceptance=()):
        requests = {}
        for task_id in (5, 6, 7):
            self.write(todo_ticket(task_id, granted=False, release_required=task_id in human_acceptance))
            status, result = self.call("POST", "/api/queue/add", {
                "task_id": task_id, "expected_revision": 1, "stage_only": True})
            self.assertEqual(status, 200, result)
            requests[task_id] = result["approval"]["approval_request"]
        for task_id in (5, 6):
            self.assertEqual(self.decide_approval(task_id, requests[task_id])[0], 200)
        self.assertEqual(self.act("advance")[0], 409)
        self.assertEqual(self.decide_approval(7, requests[7])[0], 200)
        staged = self.queue()
        self.assertEqual(staged["serial_run"], "staged")
        self.assertTrue(staged["can_advance"])
        self.assertTrue(all(e["eligible"] for e in staged["entries"]))
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.launches, [])
        status, result = self.act("advance")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["advanced"]["dispatched"], [[5, "5-w1"]])
        return requests

    def test_three_upfront_approvals_then_one_start_and_two_automatic_handoffs(self):
        requests = self.prepare_queue()
        # Replaying an approval during work cannot launch a successor.
        self.assertEqual(self.decide_approval(6, requests[6])[0], 200)
        self.assertEqual([entry[0] for entry in self.launches], [5])
        for task_id, next_id in ((5, 6), (6, 7), (7, None)):
            self.run_to_end(task_id)
            result = self.chain(exited=(task_id, f"{task_id}-w1"))
            self.assertEqual(self.ticket(task_id)["status"], "DONE", self.ledger(task_id))
            self.assertEqual(result["dispatched"], [(next_id, f"{next_id}-w1")] if next_id else [])
            ledger = self.ledger(task_id)
            self.assertEqual(ledger["consumed"], [requests[task_id]["id"]])
            self.assertTrue(any(record["state"] == "passed" for record in ledger["validation_evidence"].values()))
        self.assertEqual([entry[0] for entry in self.launches], [5, 6, 7])
        self.assertEqual(self.queue()["state"], "empty")
        self.assertEqual(self.chain()["dispatched"], [])

    def test_staging_existing_start_offer_keeps_its_binding_and_runs_in_order_while_paused(self):
        from harmony import project_settings

        board = self.board_obj()
        project_settings.discover(board, self.repo.resolve(), "codex", te._now())
        def pause():
            project_settings.update(board, str(self.repo.resolve()), mode="managed", paused=True,
                                    expected_revision=project_settings.load(board)["revision"])
        pause()
        for task_id in (5, 6, 7):
            self.write(todo_ticket(task_id, granted=False, release_required=False))
        direct_offer = self.start()[1]["approval_request"]
        self.assertIn("scoped_execution", direct_offer["execution_offer"])
        original_ticket, original_ledger = self.ticket(5), self.ledger(5)

        def stage(task_id):
            status, result = self.call("POST", "/api/queue/add", {
                "task_id": task_id, "expected_revision": self.ticket(task_id)["board"]["revision"], "stage_only": True})
            self.assertEqual(status, 200, result)
            self.assertNotIn("advanced", result)
            return result["approval"]["approval_request"]

        self.assertEqual(stage(5), direct_offer)
        self.assertEqual((self.ticket(5), self.ledger(5)), (original_ticket, original_ledger))
        self.assertEqual(self.act("remove", task_id=5)[0], 200)
        self.assertEqual((self.ticket(5), self.ledger(5)), (original_ticket, original_ledger))
        requests = {task_id: stage(task_id) for task_id in (5, 6, 7)}
        self.assertEqual(requests[5], direct_offer)
        self.assertEqual(self.act("reorder", order=[5, 7, 6])[0], 200)
        for task_id in (5, 6, 7):
            self.assertEqual(self.decide_approval(task_id, requests[task_id])[0], 200)
        view = self.queue()
        self.assertTrue(view["can_advance"], view["message"])
        self.assertEqual([e["task_id"] for e in view["entries"]], [5, 7, 6])
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.launches, [])
        original_start = original_ledger["pending_intent"]["request_id"]
        self.assertEqual(task_queue._judge(board, {"task_id": 5, "request_id": original_start}, []),
                         ("not_claimed", None))

        status, result = self.act("advance")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["advanced"]["dispatched"], [[5, "5-w1"]])
        self.assertEqual(self.ledger(5)["active"]["request_id"], original_ledger["pending_intent"]["request_id"])
        for task_id, next_id in ((5, 7), (7, 6), (6, None)):
            self.assertEqual([r["id"] for r in self.ticket(task_id)["approval_requests"] if r["action"] == "task_execute"],
                             [requests[task_id]["id"]])
            self.run_to_end(task_id)
            result = self.chain(exited=(task_id, f"{task_id}-w1"))
            self.assertEqual(self.ticket(task_id)["status"], "DONE", result)
            self.assertEqual(result["dispatched"], [(next_id, f"{next_id}-w1")] if next_id else [])
        self.assertEqual([entry[0] for entry in self.launches], [5, 7, 6])
        self.assertTrue(project_settings.preference(board, self.repo)["paused"])

        self.write(todo_ticket(8, granted=False))
        self.assertEqual(self.decide_approval(8, stage(8))[0], 200)
        self.assertTrue(self.queue()["can_advance"])
        pause()  # a later explicit Pause revokes only the stored pause exception
        view = self.queue()
        self.assertFalse(view["can_advance"])
        self.assertIn("Review a fresh offer", view["message"])
        self.assertEqual(self.act("advance")[0], 409)
        self.assertEqual([entry[0] for entry in self.launches], [5, 7, 6])

    def test_failed_required_check_pauses_before_the_approved_successor(self):
        self.prepare_queue()
        self.run_to_end(5)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.suite.write_text(self.suite.read_text().replace("assertTrue(True)", "assertTrue(False)"))
        self.run_to_end(6)
        self.assertEqual(self.chain(exited=(6, "6-w1"))["dispatched"], [])
        view = self.queue()
        self.assertEqual((view["paused"]["task_id"], view["paused"]["kind"]), (6, "serial_failure"))
        self.assertTrue(any(record["state"] == "failed" for record in self.ledger(6)["validation_evidence"].values()))
        self.assertEqual([entry["task_id"] for entry in view["entries"]], [7])
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual([entry[0] for entry in self.launches], [5, 6])
        self.suite.write_text(self.suite.read_text().replace("assertTrue(False)", "assertTrue(True)"))
        status, result = self.act("decide", decision="continue", task_id=6)
        self.assertEqual(status, 200, result)
        self.assertNotIn("advanced", result)
        self.assertFalse(result["recovery"]["dispatch"])
        self.assertEqual(self.queue()["paused"]["task_id"], 6)
        self.assertEqual([entry[0] for entry in self.launches], [5, 6])

        original = self.ledger(6)
        ticket = self.ticket(6)
        self.assertEqual(self.act("remove", task_id=6)[0], 409)
        status, result = self.act("decide", decision="stop", task_id=6)
        self.assertEqual(status, 200, result)
        self.assertNotIn("advanced", result)
        self.assertEqual(self.queue()["serial_run"], "staged")
        self.assertEqual(self.queue()["paused"]["task_id"], 6)
        self.assertEqual(self.chain()["dispatched"], [])
        status, result = self.act("decide", decision="skip", task_id=6)
        self.assertEqual(status, 200, result)
        self.assertNotIn("advanced", result)
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.ledger(6), original)
        self.assertEqual(self.ticket(6), ticket)
        self.assertEqual(self.act("advance")[1]["advanced"]["dispatched"], [[7, "7-w1"]])

    def test_required_human_acceptance_holds_the_successor_until_resolved(self):
        self.prepare_queue(human_acceptance=(6,))
        self.run_to_end(5)
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [(6, "6-w1")])
        self.run_to_end(6)
        self.assertEqual(self.chain(exited=(6, "6-w1"))["dispatched"], [])
        self.assertEqual(self.queue()["current"]["task_id"], 6)
        self.assertEqual(self.queue()["state"], "waiting")
        card = self.board()[6]
        request = next(a for a in card["approvals"] if a["action"] == "workflow_complete"
                       and a["effective_state"] == "pending")
        status, result = self.call("POST", "/api/tasks/6/approval/decide", {
            "request_id": request["id"], "action": "workflow_complete", "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.ticket(6)["status"], "DONE")
        self.assertEqual([entry[0] for entry in self.launches], [5, 6, 7])

    def test_combined_approve_and_start_while_busy_is_queued(self):
        self.write(todo_ticket(6))
        self.assertEqual(self.add(6)[0], 200)
        self.write(todo_ticket(5, granted=False))
        status, shown = self.call("POST", "/api/tasks/5/managed-review/preview", {"expected_revision": 1})
        self.assertEqual(status, 200, shown)
        status, result = self.call("POST", "/api/tasks/5/managed-review/approve", {
            key: shown[key] for key in ("expected_revision", "proposal_id", "review_token")})
        self.assertEqual((status, result.get("outcome"), result.get("dispatch")), (200, "queued", False), result)
        self.assertEqual([entry[0] for entry in self.launches], [6])
        self.assertFalse(self.locks[0].closed)
        self.assertEqual([(e["task_id"], e["eligible"]) for e in self.queue()["entries"]], [(5, True)])
        self.run_to_end(6)
        self.assertEqual(self.chain(exited=(6, "6-w1"))["dispatched"], [(5, "5-w1")])


class QueueSequencing(QueueFixture):
    def queue_two(self):
        self.write(todo_ticket(5))
        self.write(todo_ticket(6))
        self.add(5)
        self.add(6)

    def test_advances_after_passed_review_once_the_claim_is_released(self):
        self.queue_two()
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        # The release gate, commit, merge and publication stay separate: Task 5 still awaits its human gate.
        self.assertEqual(self.ledger(5)["active"]["state"], "awaiting_gate")
        self.assertEqual(task_graph.node(self.graph(5), "release")["state"], "pending")
        self.assertIn("succeeded", [h["outcome"] for h in self.queue()["history"]])
        self.assertEqual(self.chain()["dispatched"], [])  # never twice

    def test_nothing_advances_while_the_worker_still_holds_its_claim(self):
        self.queue_two()
        # The workflow reaches the gate, but its worker has not exited (the dispatcher's lock is still held).
        invoke, _ = self.genuine()
        _, workflow_id, token = self.launches[0]
        te.run_worker(self.board_obj(), 5, workflow_id, token, runs_dir=self.runs, invoke=invoke,
                      config=self.httpd.execution_config, lock=self.locks[0])
        self.assertEqual(self.ledger(5)["active"]["state"], "awaiting_gate")
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.queue()["state"], "running")
        self.worker_exits()
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])

    def test_a_failed_review_parks_with_its_reason_and_independent_work_continues(self):
        self.queue_two()
        self.assertEqual(self.run_to_end(5, default_reply("fail")), "review_failed")
        self.assertEqual(self.chain()["dispatched"], [(6, "6-w1")])
        view = self.queue()
        self.assertIsNone(view["paused"])
        self.assertEqual(view["parked"][0]["task_id"], 5)
        self.assertIn("review failed", view["parked"][0]["reason"])
        self.assertIn("explicitly authorize", view["parked"][0]["next_action"])
        before = self.ticket(5)
        self.assertEqual(self.act("remove", task_id=5)[0], 200)
        self.assertEqual(self.ticket(5), before)

    def test_a_refusal_at_dispatch_parks_and_requires_an_explicit_requeue(self):
        self.queue_two()
        self.httpd.readiness_probe = failing_probe
        self.run_to_end(5)
        self.act("advance")
        view = self.queue()
        self.assertIsNone(view["paused"])
        self.assertEqual((view["parked"][0]["task_id"], view["parked"][0]["kind"]), (6, "refused"))
        self.assertIn("validation interpreter is missing", view["parked"][0]["reason"])
        self.assertEqual(view["entries"], [])
        self.httpd.readiness_probe = None
        self.assertEqual(self.act("decide", decision="retry", task_id=6)[0], 409)
        self.assertEqual(len(self.launches), 1)
        self.act("remove", task_id=6)
        self.to_todo(6)
        self.assertEqual(self.add(6)[1]["queue"]["current"]["task_id"], 6)

    def test_unapproved_head_does_not_stall_and_changed_definition_stays_ineligible(self):
        self.write(todo_ticket(5, granted=False))
        request = self.add(5)[1]["approval"]["approval_request"]
        self.write(todo_ticket(6))
        self.add(6)
        self.assertEqual([x[0] for x in self.launches], [6])
        doc = self.ticket(5)
        doc["acceptance_criteria"] = ["something else"]
        doc["board"]["revision"] += 1
        doc["history"] = (doc.get("history") or []) + [{"action": "edit", "revision": doc["board"]["revision"],
                                                        "changes": {"acceptance_criteria": {}}}]
        self.write(doc)
        self.decide_approval(5, request)
        self.assertEqual([x[0] for x in self.launches], [6])
        self.assertFalse(self.queue()["entries"][0]["eligible"])

    def test_a_parked_failure_never_offers_a_queue_retry(self):
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(5, default_reply("fail")); self.chain()
        self.assertEqual(self.act("decide", decision="retry", task_id=5)[0], 409)
        self.assertIn("continuation", self.queue()["parked"][0]["next_action"])
        self.assertEqual(len(self.launches), 1)


class QueueOneAtATime(QueueFixture):
    def test_work_started_outside_the_queue_holds_the_queue(self):
        self.write(todo_ticket(7))
        self.start(7, request_id="start-outside-0007")
        self.write(todo_ticket(5))
        self.add(5)
        self.assertEqual([launch[0] for launch in self.launches], [7])
        view = self.queue()
        self.assertEqual(view["state"], "waiting")
        self.assertIn("Task #7", view["message"])
        self.run_to_end(7)
        self.assertEqual(self.chain(exited=(7, "7-w1"))["dispatched"], [(5, "5-w1")])

    def test_a_safely_failed_outside_workflow_is_parked_and_independent_work_continues(self):
        self.write(todo_ticket(7)); self.start(7, request_id="start-outside-0007")
        self.write(todo_ticket(5)); self.add(5)
        self.assertEqual(self.run_to_end(7, default_reply("fail")), "review_failed")
        ticket = self.ticket(7)
        self.assertEqual(self.chain(exited=(7, "7-w1"))["dispatched"], [(5, "5-w1")])
        view = self.queue()
        self.assertIsNone(view["paused"])
        self.assertEqual((view["parked"][0]["task_id"], view["parked"][0]["kind"]), (7, "outside_failed"))
        self.assertEqual(self.ticket(7), ticket)
        self.assertEqual(self.chain()["dispatched"], [])

    def test_a_missed_outside_exit_callback_parks_safe_failure_before_next_dispatch(self):
        self.write(todo_ticket(7)); self.start(7, request_id="start-outside-0007")
        for i in (5, 6): self.write(todo_ticket(i))
        self.add(5)
        self.run_to_end(7, default_reply("fail"))
        view = self.queue()
        self.assertEqual(view["state"], "ready")
        self.assertTrue(view["can_advance"])
        self.assertEqual(self.act("advance")[1]["advanced"]["dispatched"], [[5, "5-w1"]])
        self.assertEqual(self.queue()["parked"][0]["task_id"], 7)
        self.add(6)
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual([x[0] for x in self.launches], [7, 5])

    def test_safe_outside_failure_does_not_block_admission_but_remains_recorded(self):
        self.write(todo_ticket(7)); self.start(7, request_id="start-outside-0007")
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(7, default_reply("fail"))
        with mock.patch.object(task_queue, "_settle_outside", lambda *a, **k: None):
            result = self.chain()
        self.assertEqual(result["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.ledger(7)["history"][-1]["outcome"], "review_failed")
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual(self.queue()["parked"][0]["task_id"], 7)

    def test_failures_while_the_queue_held_nothing_are_not_its_concern(self):
        self.write(todo_ticket(7))
        self.start(7, request_id="start-outside-0007")
        self.run_to_end(7, default_reply("fail"))  # no queue existed: nothing to pause
        self.write(todo_ticket(5))
        self.assertEqual(self.add(5)[1]["queue"]["current"]["task_id"], 5)
        self.assertEqual(self.launches[-1][:2], (5, "5-w1"))

    def test_continue_is_not_a_decision_for_a_parked_failure(self):
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(5, default_reply("fail")); self.chain(exited=(5, "5-w1"))
        self.assertEqual(self.queue()["parked"][0]["kind"], "failed")
        self.assertEqual(self.act("decide", decision="continue", task_id=5)[0], 409)

    def test_multiple_safe_failures_keep_each_parked_decision(self):
        for i in (5, 6, 7): self.write(todo_ticket(i))
        self.add(5); self.add(6)
        self.run_to_end(5, default_reply("fail")); self.chain(exited=(5, "5-w1"))
        self.assertEqual(self.launches[-1][:2], (6, "6-w1"))
        self.start(7, request_id="start-outside-0007")
        self.run_to_end(7, default_reply("fail")); self.chain(exited=(7, "7-w1"))
        self.run_to_end(6, default_reply("fail")); self.chain(exited=(6, "6-w1"))
        self.assertIsNone(self.queue()["paused"])
        self.assertEqual([p["task_id"] for p in self.queue()["parked"]], [5, 7, 6])

    def test_uncertain_recorder_activity_of_the_queued_workflow_pauses_for_a_decision(self):
        for task_id in (5, 6):
            self.write(todo_ticket(task_id))
        self.add(5)
        self.add(6)
        self.assertEqual(self.run_to_end(5), "awaiting_gate")
        running_record(self.runs, 5, "5-writer-elsewhere", host="another-host")  # liveness cannot be established
        view = self.queue()
        self.assertEqual(view["current"]["verdict"], "uncertain")
        self.assertTrue(view["can_advance"])  # Run next settles it into an explicit decision
        self.assertEqual(self.chain(exited=(5, "5-w1"))["dispatched"], [])
        view = self.queue()
        self.assertEqual((view["state"], view["paused"]["task_id"], view["paused"]["kind"]),
                         ("paused", 5, "uncertain"))
        self.assertIn("5-writer-elsewhere", view["paused"]["reason"])
        self.assertEqual(view["paused"]["decisions"], ["retry", "skip"])
        # Skip is accepted, but the checkout stays held while the run is not established as stopped.
        reply = self.act("decide", decision="skip", task_id=5)
        self.assertEqual(reply[0], 200, reply)
        self.assertEqual(reply[1]["advanced"]["dispatched"], [])
        view = self.queue()
        self.assertEqual(view["state"], "waiting")
        self.assertIn("5-writer-elsewhere", view["message"])
        (self.runs / "5-writer-elsewhere.json").unlink()
        self.assertEqual(self.act("advance")[1]["advanced"]["dispatched"], [[6, "6-w1"]])

    def test_a_live_recorder_run_of_any_task_holds_the_queue(self):
        running_record(self.runs, 9, "9-direct-writer")
        self.write(todo_ticket(5))
        with recorder_alive(9, "9-direct-writer"):
            self.add(5)
            self.assertEqual(self.launches, [])
            self.assertIn("9-direct-writer", self.queue()["message"])
        (self.runs / "9-direct-writer.json").unlink()
        self.assertEqual(self.act("advance")[1]["advanced"]["dispatched"], [[5, "5-w1"]])

    def test_concurrent_advances_launch_one_workflow(self):
        for task_id in (5, 6, 7):
            self.write(todo_ticket(task_id))
        self.start(7, request_id="start-holder-0007")  # holds the checkout while both are queued
        self.add(5)
        self.add(6)
        self.run_to_end(7)
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.chain())) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(len(r["dispatched"]) for r in results), 1, results)
        self.assertEqual([launch[0] for launch in self.launches], [7, 5])

    def test_a_recovery_required_workflow_pauses_as_uncertain(self):
        self.write(todo_ticket(5))
        self.add(5)
        ledger_store = te.Ledger(self.workflow, 5)
        with ledger_store.locked():
            ledger = ledger_store.load()
            ledger["active"].update(state="recovery_required", reason="simulated: the record is missing")
            ledger_store.write(ledger)
        self.worker_exits()
        self.chain()
        paused = self.queue()["paused"]
        self.assertEqual((paused["kind"], paused["task_id"]), ("uncertain", 5))
        self.assertIn("record is missing", paused["reason"])


class QueueOrderAndRecovery(QueueFixture):
    def setUp(self) -> None:
        super().setUp()
        for task_id in (5, 6, 7, 8):
            self.write(todo_ticket(task_id))
        self.start(8, request_id="start-holder-0008")  # the checkout is busy: everything queued waits
        for task_id in (5, 6, 7):
            self.add(task_id)

    def order(self) -> list[int]:
        return [e["task_id"] for e in self.queue()["entries"]]

    def test_reorder_and_remove_never_touch_tickets(self):
        tickets = {t: self.ticket(t) for t in (5, 6, 7)}
        reply = self.act("reorder", order=[7, 5, 6])
        self.assertEqual(reply[0], 200, reply)
        self.assertEqual(self.order(), [7, 5, 6])
        self.assertEqual(self.act("remove", task_id=5)[0], 200)
        self.assertEqual(self.order(), [7, 6])
        self.assertEqual({t: self.ticket(t) for t in (5, 6, 7)}, tickets)
        self.assertEqual(self.act("reorder", order=[6])[0], 400)  # exactly the waiting ids
        self.assertEqual(self.act("reorder", order=[6, 7], expected_revision=1)[0], 409)  # a stale view
        self.run_to_end(8)
        self.assertEqual(self.chain()["dispatched"], [(7, "7-w1")])
        self.assertEqual(self.act("remove", task_id=7)[0], 409)  # running: Cancel is the card's control

    def test_state_survives_a_restart_and_an_interrupted_dispatch_is_requeued(self):
        self.run_to_end(8)
        qstore = task_queue.QueueStore(self.workflow)
        # The process died after the in-flight marker was written, before kickoff claimed anything.
        with qstore.locked():
            doc = qstore.load()
            head = doc["entries"].pop(0)
            doc["current"] = {**head, "request_id": "queue-5-lost-0001", "expected_revision": 1,
                              "workflow_id": None, "state": "dispatching", "at": te._now()}
            qstore.write(doc)
        self.assertEqual(self.queue()["current"]["verdict"], "not_claimed")  # a read changes nothing
        self.assertEqual(self.order(), [6, 7])
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.order(), [6, 7])

    def test_a_claim_never_dispatched_is_dispatched_once_on_recovery(self):
        self.run_to_end(8)
        self.httpd.execution_dispatch = lambda *a: None  # the Companion died before dispatching
        self.act("advance")
        self.assertEqual(self.ledger(5)["active"]["state"], "dispatch_pending")
        self.httpd.execution_dispatch = self.fake_dispatch  # restarted
        for _ in range(2):
            self.call("GET", "/api/board")
        self.assertEqual([launch[0] for launch in self.launches], [8])  # polls never dispatch
        self.assertEqual(self.chain()["dispatched"], [(5, "5-w1")])
        self.assertEqual(self.chain()["dispatched"], [])
        self.assertEqual([launch[0] for launch in self.launches], [8, 5])

    def test_an_unreadable_queue_is_never_shown_empty_or_overwritten(self):
        task_queue.QueueStore(self.workflow).path.write_text("{not json")
        view = self.call("GET", "/api/board")[1]["queue"]
        self.assertEqual((view["available"], view["state"]), (False, "unreadable"))
        self.assertEqual(self.add(5)[0], 409)
        self.assertEqual(task_queue.QueueStore(self.workflow).path.read_text(), "{not json")


class QueuePage(QueueFixture):
    page = LifecyclePage.page
    real = LifecyclePage.real

    def test_queue_button_and_panel_with_order_controls(self):
        for task_id in (5, 6):
            self.write(todo_ticket(task_id))
        self.write(todo_ticket(7, granted=False))
        self.start(5, request_id="start-holder-0005")  # a busy checkout
        self.add(6)
        self.add(7)
        shots = self.page("#kanban", self.real(), [
            {"eval": "if(document.getElementById('exec-queue-count').textContent !== '2') throw Error('Queue count includes a nonmember')"},
            {"snapshot": "s"}])["s"]
        queue, kanban = shots["queue"], shots["kanban"]
        self.assertFalse(queue["hidden"])
        self.assertTrue(queue["beforeLanes"])
        self.assertEqual([i["id"] for i in queue["items"]], ["6", "7"])
        self.assertEqual([i["tag"] for i in queue["items"]], ["approved", "awaiting approval"])
        self.assertEqual(queue["items"][0]["disabled"], ["queue-up"])
        self.assertEqual(queue["items"][1]["disabled"], ["queue-down"])
        self.assertEqual(queue["state"], "waiting")
        self.assertIn("Queued #1", kanban["flags"]["6"])
        self.assertNotIn("7", kanban["flags"])  # pending execution lives in the queue decision
        self.assertNotIn("Queue", kanban["actions"]["6"])  # already queued
        self.assertEqual((kanban["lanes"]["6"], self.ticket(7)["board"]["stage"]), ("Next", "Next"))  # the queue is not a lane

    def test_queue_click_requires_confirmation_and_waits_behind_the_current_worker(self):
        for task_id in (5, 6):
            self.write(todo_ticket(task_id))
        self.start(5, request_id="start-holder-0005")
        responses = self.real()
        path = "/api/tasks/6/managed-review/"
        terms = {"expected_revision": 1, "intent": "queue"}
        status, offer = self.call("POST", path + "preview", terms)
        self.assertEqual(status, 200, offer)
        responses[path + "preview"] = {"body": offer}
        self.assertEqual(self.queue()["entries"], [])
        shots = self.page("#kanban", responses, [
            {"click": '#lanes .card[data-id="6"] .queue'}, {"snapshot": "offered"},
            {"eval": "if(document.querySelector('.execution-confirmation .primary')?.textContent !== 'Approve & queue') throw Error('Missing queue confirmation')"},
            {"click": ".execution-confirmation .primary"}, {"snapshot": "confirmed"}])
        self.assertEqual(shots["offered"]["requests"], [{"path": path + "preview", "method": "POST", "body": terms}])
        confirmation = shots["confirmed"]["requests"][-1]
        self.assertEqual(confirmation, {"path": path + "approve", "method": "POST",
                                        "body": {**terms, "review_token": offer["review_token"]}})
        for _ in range(2):
            status, queued = self.call("POST", confirmation["path"], confirmation["body"])
            self.assertEqual(status, 200, queued)
        self.assertEqual([entry["task_id"] for entry in self.queue()["entries"]], [6])
        self.assertEqual([task_id for task_id, _, _ in self.launches], [5])

    def test_remove_returns_pending_card_to_todo_and_preserves_three_approved_entries(self):
        requests = {}
        for task_id in (5, 6, 7, 8):
            self.write(todo_ticket(task_id, granted=False))
            status, result = self.call("POST", "/api/queue/add", {
                "task_id": task_id, "expected_revision": 1, "stage_only": True})
            self.assertEqual(status, 200, result)
            requests[task_id] = result["approval"]["approval_request"]
        for task_id in (5, 6, 7):
            self.assertEqual(self.decide_approval(task_id, requests[task_id])[0], 200)
        responses = self.real()
        revision = responses["/api/board"]["body"]["queue"]["revision"]
        tickets = {t: self.ticket(t) for t in requests}
        status, removed = self.act("remove", task_id=8, expected_revision=revision)
        self.assertEqual(status, 200, removed)
        after = self.real()["/api/board"]
        responses["/api/queue/remove"] = {"body": removed}
        shots = self.page("#kanban", responses, [
            {"eval": "if(document.getElementById('exec-queue-count').textContent !== '4') throw Error('Wrong initial count')"},
            {"respond": "/api/board", "with": after},
            {"click": '#exec-queue [data-id="8"] .queue-remove'},
            {"eval": "if(document.getElementById('exec-queue-count').textContent !== '3') throw Error('Wrong count after removal')"},
            {"eval": "const card = document.querySelector('#lanes .lane[data-stage=\"Next\"] .card[data-id=\"8\"]'); if (!card || card.querySelector('[data-decision=\"approve\"]')) throw Error('Unqueued card must require Start or Queue')"},
            {"snapshot": "removed"}])["removed"]
        self.assertEqual(shots["requests"], [{"path": "/api/queue/remove", "method": "POST",
                                            "body": {"task_id": 8, "expected_revision": revision}}])
        self.assertEqual([(e["id"], e["tag"]) for e in shots["queue"]["items"]],
                         [(str(t), "approved") for t in (5, 6, 7)])
        self.assertIn("Queue", shots["kanban"]["actions"]["8"])
        self.assertEqual({t: self.ticket(t) for t in requests}, tickets)
        self.assertEqual(self.launches, [])

    def test_prepared_queue_offers_approval_then_one_start_control(self):
        self.write(todo_ticket(5, granted=False))
        status, result = self.call("POST", "/api/queue/add", {
            "task_id": 5, "expected_revision": 1, "stage_only": True})
        self.assertEqual(status, 200, result)
        awaiting = self.page("#kanban", self.real(), [
            {"eval": "if (document.querySelector('#exec-queue [data-decision=approve]')) throw Error('Approval requires review dialog');"},
            {"snapshot": "awaiting"}])["awaiting"]
        self.assertIn("Review approval", awaiting["queue"]["shown"])
        self.assertFalse(awaiting["queue"]["advance"])
        self.assertEqual(self.decide_approval(5, result["approval"]["approval_request"])[0], 200)
        revision = self.queue()["revision"]
        responses = self.real()
        responses["/api/queue/advance"] = {"body": {"ok": True, "message": "Queue started"}}
        ready = self.page("#kanban", responses, [
            {"eval": "if (document.getElementById('exec-queue-advance').textContent !== 'Start queue') throw Error('Missing Start queue');"},
            {"click": "#exec-queue-advance"}, {"snapshot": "ready"}])["ready"]
        self.assertEqual(ready["requests"], [{"path": "/api/queue/advance", "method": "POST",
                                              "body": {"expected_revision": revision}}])

    def test_a_parked_failure_explains_and_offers_inspect_and_remove(self):
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(5, default_reply("fail")); self.chain()
        shots = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertIsNone(shots["queue"]["parked"])
        self.assertEqual(self.ticket(5)["board"]["stage"], "Blocked")
        self.assertTrue(self.ledger()["history"])
        self.assertEqual(shots["requests"], [])

    def test_an_outside_failure_is_visible_as_parked_without_a_queue_retry(self):
        self.write(todo_ticket(7)); self.start(7, request_id="start-outside-0007")
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(7, default_reply("fail")); self.chain(exited=(7, "7-w1"))
        shots = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertIsNone(shots["queue"]["paused"])
        self.assertIsNone(shots["queue"]["parked"])
        self.assertEqual(self.ticket(7)["board"]["stage"], "Blocked")
        self.assertEqual(shots["requests"], [])

    def test_missed_safe_outside_failure_read_offers_run_next_without_launching(self):
        self.write(todo_ticket(7)); self.start(7, request_id="start-outside-0007")
        self.write(todo_ticket(5)); self.add(5)
        self.run_to_end(7, default_reply("fail"))
        shots = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertEqual(shots["queue"]["state"], "ready")
        self.assertTrue(shots["queue"]["advance"])
        self.assertIsNone(shots["queue"]["paused"])
        self.assertEqual(shots["requests"], [])
        self.assertEqual([x[0] for x in self.launches], [7])

    def test_queue_layout_wraps_for_narrow_screens_and_keeps_controls_reachable(self):
        # jsdom does not lay out; these are the rules the desktop and narrow layouts rely on.
        css = (Path(server.__file__).parent / "static" / "styles.css").read_text()
        self.assertRegex(css, r"\.exec-queue-item \{[^}]*flex-wrap: wrap")
        self.assertRegex(css, r"\.exec-queue-name \{[^}]*min-width: 0[^}]*overflow-wrap: anywhere")
        self.assertRegex(css, r"@media \(max-width: 600px\) \{ \.exec-queue-controls \{[^}]*width: 100%")
        self.assertRegex(css, r"@media \(pointer: coarse\) \{ \.exec-queue-controls button \{[^}]*min-height: 40px")
        self.assertRegex(css, r'\.exec-queue-state\[data-state="attention"\]')

    def test_an_empty_queue_stays_out_of_the_way(self):
        self.write(todo_ticket(5))
        shots = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]
        self.assertTrue(shots["queue"]["hidden"])
        self.assertEqual(shots["kanban"]["actions"]["5"], ["Start", "Queue", "Inspect", "Cancel"])


class FinalReview(WorkerFixture):
    """A passed independent review offers its current request; only a human decision grants anything."""

    def awaiting(self, task_id: int = 5, **extra) -> None:
        blocker = extra.pop("blocker", None)  # a graph refuses to start under one; it arrives afterwards
        self.write(graph_ticket(task_id, **{"authorization": {"granted": True}, "release_required": True, **extra}))
        self.run_graph(task_id, finish_release=False)
        if blocker:
            self.write({**self.ticket(task_id), "blocker": blocker})

    def poll(self, task_id: int = 5) -> dict:
        return self.cards()[task_id]

    def requests(self, task_id: int = 5) -> list[tuple[str, str]]:
        return [(r["id"], r["state"]) for r in self.ticket(task_id).get("approval_requests", [])]

    def decide(self, card: dict, decision: str, note: str | None = None) -> tuple[int, dict]:
        request = next(a for a in card["approvals"] if a["effective_state"] == "pending")
        body = {"request_id": request["id"], "action": request["action"], "gate_id": request["gate_id"],
                "binding": request["binding_token"], "decision": decision}
        if note:
            body["note"] = note
        return self.call("POST", f"/api/tasks/{card['id']}/approval/decide", body)

    def edit_board(self, task_id: int = 5) -> None:
        revision = self.ticket(task_id)["board"]["revision"]
        status, body = self.call("PATCH", f"/api/tasks/{task_id}", {"owner": "Someone", "expected_revision": revision})
        self.assertEqual(status, 200, body)

    def edit_content(self, task_id: int = 5) -> None:
        """A gate-relevant ticket change: unlike a board-only edit, it makes a workflow_complete request stale."""
        self.write({**self.ticket(task_id), "x_future_field": {"kept": True, "edited": True}})

    def restart(self) -> None:
        """The same stores under a new Companion process's server."""
        httpd = server.build_server(self.repo, self.workflow, port=0, session="restarted", actor="test",
                                    runs_dir=self.runs, quota=self.quota)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.httpd = httpd
        self.port = httpd.server_address[1]

    def test_operator_inspect_prepares_once_and_leaves_the_acceptance_pending(self):
        self.awaiting()
        self.assertEqual(self.request("GET", "/api/board/5", credential="agent")[0], 403)
        self.assertEqual(self.request("HEAD", "/api/board/5")[0], 200)
        self.assertEqual(self.requests(), [])
        for _ in range(2):
            status, body = self.call("GET", "/api/board/5")
            self.assertEqual(status, 200)
            self.assertEqual(body['card']['final_review']['state'], 'pending')
        self.assertEqual(self.requests(), [('5-workflow_complete-1', 'pending')])
        self.assertNotEqual(self.ticket(5)['status'], 'DONE')
        self.assertEqual(self.launches, [])

    def test_simulated_workflow_reaches_review_and_approval_closes_it_without_other_grants(self):
        self.write(todo_ticket())
        self.start()
        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke), "awaiting_gate")
        launches = list(self.launches)
        card = self.poll()
        request = card["approvals"][-1]
        self.assertEqual((card["final_review"]["state"], request["action"], request["via"], request["requested_by"]),
                         ("pending", "workflow_complete", "final_review_sync", "final-review-sync"))
        self.assertEqual((card["meta"]["approval"], card["meta"]["approval_action"]), ("pending", "workflow_complete"))
        # The workflow's own release-gate message gives way to the decision.
        self.assertEqual((card["meta"]["gate"]["source"], card["meta"]["next_action"]["source"]),
                         ("approval_request", "approval_request"))
        self.assertTrue(all(not ref.startswith("/") for ref in request["evidence"]), request["evidence"])
        before = self.ticket(5)
        self.assertNotIn("release_granted", before["authorization"])
        self.assertNotEqual(before["status"], "DONE")
        status, body = self.decide(card, "approve")
        self.assertEqual((status, body["closed_automatically"]), (200, True), body)
        done = self.poll()
        self.assertEqual((done["status"], done["final_review"], done["meta"]["approval"]), ("DONE", None, None))
        doc = self.ticket(5)
        self.assertEqual(self.launches, launches)
        for flag in ("commit_granted", "merge_granted", "publish_granted"):
            self.assertNotIn(flag, doc["authorization"])
        self.assertEqual({r["action"] for r in doc["approval_requests"]}, {"workflow_complete"})
        self.assertEqual([e["action"] for e in doc["history"] if e["action"].startswith("approval_")],
                         ["approval_request", "approval_decision"])
        self.assertIsNone(self.ledger()["active"])

    def test_existing_awaiting_task_gets_one_request_across_polls_and_restart(self):
        self.awaiting()
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.poll()["final_review"]["state"], "pending")
        self.assertEqual(self.requests(), [("5-workflow_complete-1", "pending")])
        stored = self.path(5).read_bytes()
        self.poll()
        self.restart()
        card = self.poll()
        self.assertEqual(card["meta"]["approval"], "pending")
        self.assertEqual(self.path(5).read_bytes(), stored)
        self.assertEqual(self.launches, [])

    def test_a_request_an_agent_already_prepared_is_kept(self):
        self.awaiting()
        self.board_obj().request_approval(5, action="workflow_complete", summary="Agent summary", evidence=["ev/a.md"],
                                          actor="agent", now=store.utc_now(), via="cli")
        stored = self.path(5).read_bytes()
        card = self.poll()
        self.assertEqual((card["final_review"]["state"], card["approvals"][-1]["summary"]), ("pending", "Agent summary"))
        self.assertEqual(self.path(5).read_bytes(), stored)

    def test_unmet_requirements_are_actionable_and_clearing_them_prepares_the_request(self):
        cases = {
            "execution authorization": {"authorization": {"granted": False}},
            "'security' is not positively approved": {"required_approvals": ["security"]},
            "resolve the ticket's blocker: Wait for legal": {"blocker": {"reason": "x", "human_action": "Wait for legal"}},
        }
        for task_id, (text, extra) in enumerate(cases.items(), start=5):
            with self.subTest(text):
                self.awaiting(task_id, **extra)
                card = self.poll(task_id)
                review = card["final_review"]
                self.assertEqual((review["state"], review["can_offer"]), ("unmet", False))
                self.assertIn(text, "; ".join(review["problems"]))
                self.assertEqual(card["meta"]["blocker"]["source"], "final_review")
                self.assertIn(text, card["meta"]["blocker"]["value"])
                self.assertIn(text, card["meta"]["next_action"]["value"])
                self.assertIsNone(card["meta"]["approval"])
                self.assertEqual(self.requests(task_id), [])
                status, body = self.call("POST", f"/api/tasks/{task_id}/approval/final-review", {})
                self.assertEqual(status, 409, body)
                self.assertIn(text, body["error"])
                self.assertEqual(self.requests(task_id), [])
                self.write(graph_ticket(task_id, release_required=True, authorization={"granted": True}))
                self.assertEqual(self.poll(task_id)["final_review"]["state"], "pending")

    def test_nothing_is_offered_before_a_passed_review_or_after_the_task_settled(self):
        cases = {
            5: lambda: self.run_graph(5, review="fail", finish_release=False),
            6: lambda: None,  # no graph at all
            7: lambda: self.run_graph(7, release=False),
        }
        for task_id, build in cases.items():
            self.write(graph_ticket(task_id, authorization={"granted": True}))
            build()
        self.awaiting(8, status="DONE")
        self.awaiting(9, status="CANCELLED")
        self.awaiting(10, board={"stage": "Done", "archived": True, "revision": 1})
        cards = self.cards()
        for task_id in range(5, 11):
            with self.subTest(task=task_id):
                self.assertIsNone(cards[task_id]["final_review"])
                self.assertEqual(self.requests(task_id), [])

    def test_stale_binding_is_refreshed_once_keeping_its_words_and_history(self):
        self.awaiting()
        self.board_obj().request_approval(5, action="workflow_complete", summary="Agent summary", evidence=["ev/a.md"],
                                          actor="agent", now=store.utc_now(), via="cli")
        old = self.ticket(5)["approval_requests"][0]
        self.edit_content()
        card = self.poll()
        self.assertEqual(self.requests(), [(old["id"], "superseded"), ("5-workflow_complete-2", "pending")])
        fresh = card["approvals"][-1]
        self.assertEqual((fresh["effective_state"], fresh["summary"], fresh["evidence"]),
                         ("pending", "Agent summary", ["ev/a.md"]))
        self.assertNotEqual(fresh["binding_token"], old["binding_token"])
        self.assertEqual(self.ticket(5)["history"][-1]["superseded"], [old["id"]])
        stored = self.path(5).read_bytes()
        self.poll()
        self.assertEqual(self.path(5).read_bytes(), stored)
        status, _ = self.call("POST", "/api/tasks/5/approval/decide",
                              {"request_id": old["id"], "action": "workflow_complete", "gate_id": "release",
                               "binding": old["binding_token"], "decision": "approve"})
        self.assertEqual(status, 409)
        self.assertNotIn("release_granted", self.ticket(5)["authorization"])

    def test_stale_binding_is_not_refreshed_while_ineligible(self):
        self.awaiting()
        self.poll()
        self.write({**self.ticket(5), "authorization": {"granted": False}})
        card = self.poll()
        self.assertEqual((card["final_review"]["state"], card["meta"]["approval"]), ("unmet", "stale"))
        self.assertEqual(self.requests(), [("5-workflow_complete-1", "pending")])
        self.write({**self.ticket(5), "authorization": {"granted": True}})
        self.edit_content()
        self.assertEqual(self.poll()["final_review"]["state"], "pending")
        self.assertEqual(self.requests(), [("5-workflow_complete-1", "superseded"), ("5-workflow_complete-2", "pending")])

    def test_stale_request_naming_the_current_blocker_keeps_naming_it(self):
        blocker = {"reason": "Human release gate", "human_action": "Approve the release"}
        self.awaiting(blocker=blocker)
        self.board_obj().request_approval(5, action="workflow_complete", summary="Agent summary", resolves_blocker=True,
                                          actor="agent", now=store.utc_now(), via="cli")
        self.edit_board()
        card = self.poll()
        self.assertEqual((card["final_review"]["state"], card["approvals"][-1]["resolves_blocker"]), ("pending", blocker))

    def test_defer_and_request_changes_stand_until_a_human_offers_again_or_the_graph_moves_on(self):
        for task_id, (decision, note, state) in enumerate((("defer", None, "deferred"),
                                                           ("request_changes", "Add proof", "changes_requested")), 5):
            with self.subTest(decision):
                self.awaiting(task_id)
                status, body = self.decide(self.poll(task_id), decision, note)
                self.assertEqual(status, 200, body)
                stored = self.path(task_id).read_bytes()
                for _ in range(2):
                    card = self.poll(task_id)
                self.restart()
                card = self.poll(task_id)
                self.assertEqual(self.path(task_id).read_bytes(), stored)
                review = card["final_review"]
                self.assertEqual((review["state"], review["can_offer"], card["meta"]["approval"]), (state, True, state))
                self.assertEqual(card["meta"]["next_action"]["source"], "final_review")
                self.assertIn("Offer the review again from Inspect", card["meta"]["next_action"]["value"])
                if note:
                    self.assertIn(note, card["meta"]["next_action"]["value"])
                self.assertNotIn("release_granted", self.ticket(task_id)["authorization"])
                self.assertNotEqual(self.ticket(task_id)["status"], "DONE")

                status, body = self.call("POST", f"/api/tasks/{task_id}/approval/final-review", {})
                self.assertEqual((status, body["created"]), (201, True), body)
                self.assertEqual(self.requests(task_id), [(f"{task_id}-workflow_complete-1", state),
                                                          (f"{task_id}-workflow_complete-2", "pending")])
                self.assertEqual(self.call("POST", f"/api/tasks/{task_id}/approval/final-review", {})[1]["created"], False)
                self.assertEqual(len(self.requests(task_id)), 2)

    def test_a_new_passing_review_offers_again_after_a_decision(self):
        self.awaiting()
        self.decide(self.poll(), "defer")
        path = self.graph_store().path("5")
        path.unlink()
        self.run_graph(5, finish_release=False)
        path.write_text(json.dumps({**json.loads(path.read_text()), "created_at": "2026-01-01T00:00:00Z"}))
        self.assertEqual(self.poll()["final_review"]["state"], "pending")
        self.assertEqual(self.requests(), [("5-workflow_complete-1", "deferred"), ("5-workflow_complete-2", "pending")])

    def test_workflow_in_flight_or_uncertain_holds_the_offer(self):
        self.assertIsNone(server._final_review_hold(None))
        self.assertIsNone(server._final_review_hold({"active": True, "state": "awaiting_gate"}))
        self.awaiting()
        running = {"active": True, "state": "recovery_required", "label": "recovery required"}
        with mock.patch.object(server.task_execution, "execution_view", return_value=running):
            card = self.poll()
            status, body = self.call("POST", "/api/tasks/5/approval/final-review", {})
        self.assertEqual((card["final_review"]["state"], card["final_review"]["can_offer"]), ("unmet", False))
        self.assertIn("recovery required", card["meta"]["blocker"]["value"])
        self.assertEqual(status, 409, body)
        self.assertEqual(self.requests(), [])

    def test_reconciliation_never_creates_a_commit_prompt_and_the_card_names_the_final_review(self):
        self.awaiting()
        self.assertEqual({r["action"] for r in self.poll()["approvals"]}, {"workflow_complete"})
        self.board_obj().request_approval(5, action="commit", summary="Checkpoint", actor="agent",
                                          now=store.utc_now(), via="cli")
        card = self.poll()
        self.assertEqual(sorted(a["action"] for a in card["approvals"] if a["effective_state"] == "pending"),
                         ["commit", "workflow_complete"])
        self.assertEqual(card["meta"]["approval_action"], "workflow_complete")
        self.assertNotIn("commit_granted", self.ticket(5)["authorization"])


def load_tests(loader, tests, pattern):
    """Kickoff's validation command also covers its branch lifecycle (test_task_branches.py) and unattended queues
    (test_unattended_queue.py), separately and enabled together (test_branch_unattended_queue.py), and Start and
    approval from chat (test_chat_execution.py)."""
    import test_branch_unattended_queue  # noqa: PLC0415 - it imports this module's fixtures
    import test_chat_execution  # noqa: PLC0415 - it imports this module's fixtures
    tests.addTests(loader.loadTestsFromModule(test_chat_execution))
    import test_task_branches  # noqa: PLC0415 - it imports this module's fixtures
    import test_unattended_queue  # noqa: PLC0415 - it imports this module's fixtures
    tests.addTests(loader.loadTestsFromModule(test_task_branches))
    tests.addTests(loader.loadTestsFromModule(test_unattended_queue))
    tests.addTests(loader.loadTestsFromModule(test_branch_unattended_queue))
    return tests


if __name__ == "__main__":
    unittest.main()

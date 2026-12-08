#!/usr/bin/env python3
"""Cancel: one cooperative, revision-safe, idempotent cancellation for the board and the CLI.

The barrier is recorded at once; the task becomes CANCELLED (and archived) only
once the worker lock is free, the recorder shows no live or uncertain run and
the ledger is settled. Active or uncertain work stays pending with its reasons.
Nothing is ever stopped: dispatch and every invoker are simulated (the genuine
recorder around a simulated provider), and the kickoff tripwire fails any test
that would start a process.

    python3 -B -m unittest discover -s task-board/tests -p 'test_task_cancellation.py'
"""

from __future__ import annotations

import contextlib
import io
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

import test_task_lifecycle as tl  # the shared page driver, without collecting LifecyclePage's tests here
from test_task_kickoff import Died, KickoffFixture, todo_ticket
from test_task_kickoff import te  # noqa: F401  (the module under test, with its tripwire)

from harmony import cli
from harmony import task_cancellation as tcx

import store  # noqa: E402
import task_graph  # noqa: E402

NOW = "2026-10-28T00:00:00Z"


class CancelFixture(KickoffFixture):
    def cancel(self, task_id: int = 5, request_id: str = "cancel-000000000001", revision: int | None = None,
               **extra):
        if revision is None:
            revision = self.ticket(task_id)["board"]["revision"]
        return self.call("POST", f"/api/tasks/{task_id}/cancel",
                         {"request_id": request_id, "expected_revision": revision, **extra})

    def payload(self) -> dict:
        return self.call("GET", "/api/board")[1]

    def actions(self, task_id: int = 5) -> list[str]:
        return [e["action"] for e in self.ticket(task_id).get("history") or []]

    def pending(self, task_id: int = 5) -> None:
        doc = self.ticket(task_id)
        self.assertEqual(doc["lifecycle"]["cancellation"]["state"], "requested")
        self.assertNotEqual(doc["status"], store.CANCELLED)
        self.assertFalse((doc.get("board") or {}).get("archived"))

    def final(self, task_id: int = 5) -> dict:
        doc = self.ticket(task_id)
        self.assertEqual((doc["status"], doc["board"]["archived"], doc["lifecycle"]["cancellation"]["state"]),
                         (store.CANCELLED, True, "cancelled"))
        self.assertEqual(doc["lifecycle"]["cancellation"]["proof"]["worker_lock"], "free")
        self.assertIsNone(doc["lifecycle"].get("closure"))  # never Done, never a fabricated success
        return doc

    def dispatch_nothing(self) -> None:
        """Start records the claim, but no dispatch happens yet (the claim stays dispatch_pending)."""
        self.httpd.execution_dispatch = lambda board, task_id, workflow_id: self.dispatched.append(
            (task_id, workflow_id))


class IdleCancel(CancelFixture):
    def test_cancel_detaches_interactive_observation_without_inventing_exit(self):
        self.write(todo_ticket())
        run = 'claude-interactive-12345678-1234-1234-1234-123456789abc'
        raw = {'schema': te.recorder.SCHEMA, 'run_id': run, 'task_id': '5',
               'role': 'direct', 'provider': 'claude', 'started_at': NOW,
               'status': 'tracking', 'interactive_tracking': {'observed': 1}}
        path = self.runs / (run + '.json')
        path.write_text(json.dumps(raw))
        before = path.read_bytes()
        proof = tcx.strict_proof(self.runs)(5, [run])
        self.assertTrue(proof['problems'])  # a managed attempt cannot use telemetry as proof
        with mock.patch.object(te.run_observability, 'live_runs', return_value=[{'run_id': run, 'task_id': '5'}]):
            self.assertEqual(tcx.strict_proof(self.runs)(5)['live'], [])
        raw.pop('status')
        raw['ended_at'] = NOW  # historical hook record, still no model or CLI result
        path.write_text(json.dumps(raw))
        before = path.read_bytes()
        self.assertEqual(self.cancel()[0], 200)
        final = self.final()
        self.assertEqual(final['lifecycle']['cancellation']['proof']['detached_interactive_tracking'], [run])
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn('outcome', json.loads(path.read_text()))

    def test_idle_cancel_is_final_archived_never_done_and_keeps_history(self):
        self.write(todo_ticket())
        done_before = self.payload()["counts"]["Done"]
        status, body = self.cancel(reason="No longer needed")
        self.assertEqual((status, body["outcome"], body["replayed"]), (200, "cancelled", False), body)
        self.assertIn("Force-stop is not supported", body["limitation"])
        doc = self.final()
        self.assertEqual(self.actions(), ["cancel_request", "cancel_final"])
        self.assertEqual(doc["lifecycle"]["cancellation"]["reason"], "No longer needed")
        self.assertEqual(doc["lifecycle"]["cancellation"]["previous_status"], "READY")
        for kept in ("scope", "acceptance_criteria", "authorization"):
            self.assertEqual(doc[kept], todo_ticket()[kept], kept)
        payload = self.payload()
        card = {c["id"]: c for c in payload["cards"]}[5]
        self.assertEqual(payload["counts"]["Done"], done_before)  # a cancelled task never counts as Done
        self.assertIsNone(card["completion"])
        self.assertEqual((card["cancellation"]["state"], card["cancellation"]["pending"]), ("cancelled", False))
        self.assertEqual((self.dispatched, self.launches), ([], []))

    def test_repeated_stale_and_done_cancels(self):
        self.write(todo_ticket())
        self.assertEqual(self.cancel(revision=7)[0], 409)  # stale: nothing written
        self.assertNotIn("history", self.ticket(5))
        self.assertEqual(self.cancel()[0], 200)
        raw = self.path(5).read_bytes()
        for request_id, revision in (("cancel-000000000001", 1), ("cancel-000000000002", 99)):
            status, body = self.cancel(request_id=request_id, revision=revision)
            self.assertEqual((status, body["outcome"], body["replayed"]), (200, "cancelled", True))
        self.assertEqual(self.path(5).read_bytes(), raw)  # replays write nothing
        # A DONE task is reopened, not cancelled.
        before = self.path(1).read_bytes()
        status, body = self.cancel(1, revision=self.ticket(1).get("board", {}).get("revision", 0))
        self.assertEqual(status, 409)
        self.assertIn("reopened, not cancelled", body["error"])
        self.assertEqual(self.path(1).read_bytes(), before)
        for bad in ({"request_id": "x"}, {"request_id": "cancel-000000000003", "expected_revision": "1"}):
            self.assertEqual(self.call("POST", "/api/tasks/2/cancel", {"expected_revision": 0, **bad})[0], 400)

    def test_concurrent_cancels_record_one_barrier(self):
        self.write(todo_ticket())
        board, results, errors = self.board_obj(), [], []

        def go(n: int) -> None:
            try:
                results.append(tcx.request_cancellation(board, 5, request_id=f"cancel-concurrent-{n:04d}",
                                                        expected_revision=1, actor="t", now=NOW,
                                                        runs_dir=self.runs))
            except Exception as exc:  # noqa: BLE001 - collected and asserted below
                errors.append(exc)
        threads = [threading.Thread(target=go, args=(n,)) for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(r["replayed"] for r in results), [False] + [True] * 5)
        self.assertEqual(self.actions(), ["cancel_request", "cancel_final"])
        self.final()

    def test_cli_cancel_uses_the_same_service(self):
        self.write(todo_ticket())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "1",
                             "--reason", "duplicate", "--json"])
        result = json.loads(out.getvalue())
        self.assertIn(code, (0,), err.getvalue())
        self.assertIn(result["outcome"], ("cancelled", "pending"))
        doc = self.ticket(5)
        self.assertEqual(doc["lifecycle"]["cancellation"]["reason"], "duplicate")
        self.assertEqual(doc["history"][0]["action"], "cancel_request")
        self.assertEqual(self.launches, [])


class PendingStaysUnarchived(CancelFixture):
    def test_a_confirmed_or_uncertain_recorder_run_keeps_it_pending_until_the_run_ends(self):
        board = self.board_obj()
        cases = {
            5: {"task_id": "5", "run_id": "5-manual", "role": "writer", "state": "running",
                "active": {"confirmed": True, "basis": "fixture proof"}},
            6: {"task_id": "6", "run_id": "6-manual", "role": "writer", "state": "running (process not checkable)",
                "active": {"confirmed": False, "basis": "recorder process not checkable"}},
        }
        for task_id, run in cases.items():
            with self.subTest(task=task_id):
                self.write(todo_ticket(task_id))
                result = tcx.request_cancellation(board, task_id, request_id=f"cancel-live-{task_id:06d}",
                                                  expected_revision=1, actor="t", now=NOW,
                                                  proof=tcx.fixed_proof([run], runs_dir=self.runs))
                self.assertEqual(result["outcome"], "pending")
                self.assertTrue(result["reasons"], result)
                self.assertIn("Nothing needs to be stopped by hand", result["action"])
                self.pending(task_id)
                # Proof that the run ended settles it; the same request is never written twice.
                done = tcx.finalize_cancellation(board, task_id, actor="t", now=NOW,
                                                 proof=tcx.strict_proof(self.runs))
                self.assertEqual(done["outcome"], "cancelled")
                self.final(task_id)
                self.assertEqual(self.actions(task_id), ["cancel_request", "cancel_final"])

    def test_unavailable_live_proof_or_a_malformed_ledger_stays_pending(self):
        board = self.board_obj()
        self.write(todo_ticket())
        result = tcx.request_cancellation(board, 5, request_id="cancel-noproof-01", expected_revision=1,
                                          actor="t", now=NOW, runs_dir=None)
        self.assertEqual(result["outcome"], "pending")
        self.assertIn("no runs directory is configured", " ".join(result["reasons"]))
        with self.assertRaises(TypeError):  # finalization has no default evidence: a reader is required
            tcx.finalize_cancellation(board, 5, actor="t", now=NOW)
        self.pending()
        self.write(todo_ticket(6))
        (self.workflow / "executions").mkdir(exist_ok=True)
        (self.workflow / "executions" / "6.json").write_text("{not json")
        result = tcx.request_cancellation(board, 6, request_id="cancel-badledger-1", expected_revision=1,
                                          actor="t", now=NOW, runs_dir=self.runs)
        self.assertEqual(result["outcome"], "pending")
        self.assertIn("ledger_note", result)  # the ledger could not record it; the ticket barrier holds
        self.pending(6)
        self.assertEqual(self.start(6, request_id="start-badledger-01")[0], 409)
        # The board read keeps it pending and says why (read-only: no repeated writes).
        revision = self.ticket(6)["board"]["revision"]
        card = {c["id"]: c for c in self.payload()["cards"]}[6]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertTrue(card["cancellation"]["pending_reasons"])
        self.assertIn("Force-stop is not supported", card["cancellation"]["limitation"])
        self.assertEqual(self.ticket(6)["board"]["revision"], revision)

    def test_a_held_worker_lock_or_an_unsettled_workflow_stays_pending(self):
        self.write(todo_ticket())
        self.start()  # dispatched: the held worker lock stands for the live worker
        calls = []

        def dying(spec):  # the recorder reserved the run, then the worker was lost (no final record)
            calls.append(spec)
            te.recorder._reserve(Path(spec["runs_dir"]), spec["run_id"])
            raise Died()
        with self.assertRaises(Died):
            self.work(dying)
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("worker lock is held", " ".join(body["reasons"]))
        self.assertTrue(body["card"]["cancellation"]["pending"])
        self.pending()
        # Once the worker is gone the uncertain attempt is recovery_required, which never finalizes.
        self.worker_exits()
        for _ in range(2):
            card = {c["id"]: c for c in self.payload()["cards"]}[5]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertIn("recovery_required", " ".join(card["cancellation"]["pending_reasons"]))
        self.pending()
        self.assertEqual(self.ledger()["active"]["state"], "recovery_required")  # protection kept
        self.assertEqual(len(calls), 1)


class Races(CancelFixture):
    def test_cancel_before_dispatch_finalizes_and_the_claim_is_never_dispatched(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        self.assertEqual(self.ledger()["active"]["state"], "dispatch_pending")
        self.assertEqual(self.cancel()[1]["outcome"], "cancelled")
        self.final()
        self.assertIsNone(te.begin_dispatch(self.board_obj(), 5, "5-w1"))
        ledger = self.ledger()
        self.assertIsNone(ledger["active"])
        self.assertEqual(ledger["history"][-1]["outcome"], "cancelled")
        self.assertEqual(self.launches, [])

    def test_dispatched_worker_stops_at_ownership_without_invoking(self):
        self.write(todo_ticket())
        self.start()
        self.assertEqual(self.cancel()[1]["outcome"], "pending")
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "stopped")
        self.assertEqual(calls, [])  # no provider was invoked
        self.payload()  # the board read settles it once the worker is gone
        self.final()
        self.assertEqual(self.ledger()["history"][-1]["outcome"], "cancelled")

    def _cancel_inside(self, *, after_recorder: bool):
        """Cancel while the simulated writer runs; returns (worker state, provider calls)."""
        self.write(todo_ticket())
        self.start()
        genuine, calls = self.genuine()
        seen = {}

        def invoke(spec):
            if not after_recorder:
                seen["status"], seen["body"] = self.cancel()
            code = genuine(spec)
            if after_recorder:
                seen["status"], seen["body"] = self.cancel()
            return code
        state = self.work(invoke)
        self.assertEqual((seen["status"], seen["body"]["outcome"]), (202, "pending"))  # the worker is alive
        return state, calls

    def test_cancel_during_the_invoker_keeps_the_real_result_and_launches_no_further_phase(self):
        state, calls = self._cancel_inside(after_recorder=False)
        self.assertEqual(state, "stopped")
        self.assertEqual([c["role"] for c in calls], ["writer"])  # the reviewer never started
        self.payload()
        doc = self.final()
        self.assertNotEqual(doc["lifecycle"]["cancellation"]["previous_status"], "DONE")
        attempts = self.ledger()["history"][-1]["attempts"]
        self.assertEqual(attempts[-1]["node"], "implement")
        self.assertNotIn(attempts[-1]["state"], tcx.UNSETTLED_ATTEMPTS)
        self.assertEqual(task_graph.node(self.graph(), "implement")["state"], "completed")  # real result kept
        self.assertNotEqual(task_graph.node(self.graph(), "review-1")["state"], "completed")  # nothing invented

    def test_cancel_between_phases_stops_before_the_next_launch(self):
        state, calls = self._cancel_inside(after_recorder=True)
        self.assertEqual((state, [c["role"] for c in calls]), ("stopped", ["writer"]))
        self.payload()
        self.final()
        self.assertEqual(task_graph.node(self.graph(), "implement")["state"], "completed")

    def test_a_late_execution_approval_never_launches(self):
        self.write(todo_ticket(granted=False))
        status, body = self.start()
        self.assertEqual(self.ledger()["pending_intent"]["request_id"], "start-000000000001", body)
        request = next(r for r in self.ticket(5)["approval_requests"] if r["state"] == "pending")
        self.assertEqual(self.cancel()[1]["outcome"], "cancelled")
        doc = self.final()
        withdrawn = next(r for r in doc["approval_requests"] if r["id"] == request["id"])
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.assertIsNone(self.ledger()["pending_intent"])
        status, _ = self.call("POST", "/api/tasks/5/approval/decide", {
            "request_id": request["id"], "action": request["action"], "gate_id": request.get("gate_id"),
            "binding": request.get("binding_token"), "decision": "approve"})
        self.assertNotEqual(status, 200)
        self.assertIsNone(te.after_decision(self.board_obj(), self.httpd.execution_config(), 5,
                                            approval_request_id=request["id"], decision="approve",
                                            actor="t", now=NOW))
        self.assertEqual((self.dispatched, self.launches), ([], []))


class SharedGuards(CancelFixture):
    def test_a_pending_cancellation_refuses_start_completion_edits_archive_and_restore(self):
        self.write(todo_ticket())
        self.start()
        self.assertEqual(self.cancel()[1]["outcome"], "pending")
        revision = self.ticket(5)["board"]["revision"]
        raw = self.path(5).read_bytes()
        refused = [
            ("POST", "/api/tasks/5/start", {"request_id": "start-while-cancel", "expected_revision": revision}),
            ("POST", "/api/tasks/5/complete", {"expected_revision": revision, "note": "all done"}),
            ("PATCH", "/api/tasks/5", {"stage": "Next", "expected_revision": revision}),
            ("PATCH", "/api/tasks/5", {"status": "BACKLOG", "expected_revision": revision}),
            ("POST", "/api/tasks/5/archive", {"expected_revision": revision}),
            ("POST", "/api/tasks/5/restore", {"expected_revision": revision}),
            ("POST", "/api/tasks/5/reopen", {"expected_revision": revision}),
        ]
        for method, path, body in refused:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.call(method, path, body)[0], 409)
        self.assertEqual(self.path(5).read_bytes(), raw)
        board = self.board_obj()
        with self.assertRaises(store.StoreError):
            board.complete_work(5, expected_revision=revision, actor="codex-lifecycle", now=NOW, note="done")
        self.assertIn("cancellation", json.dumps(store.completion_check(self.ticket(5), None)))
        self.assertEqual(len(self.launches), 1)

    def test_cancelled_tasks_reopen_to_todo_but_never_restore(self):
        self.write(todo_ticket())
        self.cancel()
        revision = self.ticket(5)["board"]["revision"]
        self.assertEqual(self.call("POST", "/api/tasks/5/restore", {"expected_revision": revision})[0], 409)
        self.assertEqual(self.call("PATCH", "/api/tasks/5", {"stage": "In Progress",
                                                              "expected_revision": revision})[0], 409)
        status, body = self.call("POST", "/api/tasks/5/reopen", {"expected_revision": revision})
        self.assertEqual((status, body["card"]["board"]["stage"], body["card"]["board"]["archived"]),
                         (200, "Next", False), body)
        doc = self.ticket(5)
        self.assertIsNone(doc["lifecycle"]["cancellation"])
        self.assertEqual(doc["lifecycle"]["previous_cancellations"][0]["state"], "cancelled")
        self.assertEqual(self.actions(), ["cancel_request", "cancel_final", "reopen"])
        self.assertEqual(self.launches, [])
        # Start is again the only kickoff, and works on the reopened card.
        self.assertEqual(self.start(request_id="start-after-reopen")[1]["outcome"], "dispatched")


class StrictProof(CancelFixture):
    """Finalization reads the recorder's evidence itself, inside its locks, and unknown evidence stays pending."""

    def claimed(self, task_id: int = 5) -> None:
        """A Start claim that is never dispatched: an active, unlaunched workflow with no worker."""
        self.dispatch_nothing()
        self.write(todo_ticket(task_id))
        self.assertEqual(self.start(task_id)[1]["outcome"], "dispatched")

    def set_active(self, task_id: int = 5, **fields) -> None:
        ledger_store = te.Ledger(self.workflow, task_id)
        with ledger_store.locked():
            ledger = ledger_store.load()
            ledger["active"].update(fields)
            ledger_store.write(ledger)

    def attempt(self, **fields) -> dict:
        return {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-w1-implement-0001",
                "provider": "claude", "model": "m", "state": "recorded", **fields}

    def test_unknown_missing_non_dict_or_malformed_attempts_never_finalize(self):
        self.claimed()
        self.set_active(state="stopped", attempts=[self.attempt(state="unrecognized")])
        # The reviewer's reproduction: a stopped workflow with an unrecognized attempt state.
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("unknown state 'unrecognized'", " ".join(body["reasons"]))
        board, proof = self.board_obj(), tcx.strict_proof(self.runs)
        no_state = self.attempt()
        no_state.pop("state")
        no_ids = self.attempt(state="not_launched")
        no_ids.pop("run_id")
        cases = {
            "missing state": [no_state],
            "non-dict entry": ["implement"],
            "malformed array": "not-a-list",
            "missing run id": [no_ids],
            "another task's id": [self.attempt(state="not_launched", task_id="6")],
            "unknown before a settled last": [self.attempt(state="mystery"), self.attempt(state="not_launched")],
            "recorded without its record": [self.attempt(state="recorded", exit_code=0)],
        }
        for label, attempts in cases.items():
            with self.subTest(label):
                self.set_active(state="stopped", attempts=attempts)
                result = tcx.finalize_cancellation(board, 5, actor="t", now=NOW, proof=proof)
                self.assertEqual(result["outcome"], "pending", result)
                self.pending()
                self.assertEqual(self.ledger()["active"]["attempts"], attempts)  # kept as is, nothing invented
        # A well-formed, settled history finalizes.
        self.set_active(state="stopped", attempts=[self.attempt(state="not_launched")])
        self.assertEqual(tcx.finalize_cancellation(board, 5, actor="t", now=NOW, proof=proof)["outcome"],
                         "cancelled")
        self.final()
        self.assertEqual(self.launches, [])

    def test_a_reconciled_unknown_attempt_stays_guarded_and_the_board_reads(self):
        self.claimed()
        self.set_active(state="active", owner="5-w1-owner", attempts=[self.attempt(state="unrecognized")])
        self.assertTrue(te.reconcile(self.board_obj(), 5, self.runs, []))
        self.assertEqual(self.ledger()["active"]["state"], "recovery_required")
        self.set_active(attempts="not-a-list")
        self.assertEqual(self.call("GET", "/api/board")[0], 200)
        self.assertEqual(self.cancel()[1]["outcome"], "pending")
        self.pending()

    def test_a_missing_unreadable_or_malformed_runs_directory_or_record_stays_pending(self):
        self.write(todo_ticket())
        missing = self.tmp / "no-such-runs"
        self.httpd.execution_runs_dir = missing
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("does not exist", " ".join(body["reasons"]))
        self.assertEqual(self.call("GET", "/api/board")[0], 200)
        self.pending()
        self.assertFalse(missing.exists())  # never created
        self.httpd.execution_runs_dir = self.runs
        bad = {"5-broken.json": "{not json",
               "5-unknown.json": json.dumps({"schema": te.recorder.SCHEMA, "run_id": "5-unknown", "task_id": "5",
                                             "status": "paused"}),
               "5-reserved.json": json.dumps({"schema": te.recorder.SCHEMA, "run_id": "5-reserved",
                                              "status": "reserved"}),
               "anonymous.json": json.dumps(["not", "a", "record"])}
        board = self.board_obj()
        for name, text in bad.items():
            with self.subTest(name):
                (self.runs / name).write_text(text)
                result = tcx.finalize_cancellation(board, 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                self.assertIn(name.split(".")[0], " ".join(result["reasons"]))
                self.assertEqual((self.runs / name).read_text(), text)  # never rewritten or deleted
                self.pending()
                (self.runs / name).unlink()  # the test removes its own fixture
        # Another task's unreadable record says nothing about this one.
        (self.runs / "7-broken.json").write_text("{not json")
        self.payload()  # the board read retries with a fresh strict read
        self.final()
        self.assertEqual((self.runs / "7-broken.json").read_text(), "{not json")

    def test_the_proof_is_read_inside_the_locks_and_an_earlier_snapshot_is_ignored(self):
        self.write(todo_ticket())
        reads = []
        live_run = {"task_id": "5", "run_id": "5-late", "role": "writer", "state": "running",
                    "active": {"confirmed": True, "basis": "fixture proof"}}

        def reader(task_id, run_ids=()):
            probe = te._worker_lock(self.workflow, task_id)
            inside = probe is None  # finalization holds the worker lock
            if probe is not None:
                probe.close()
            reads.append(inside)
            # Before the locks nothing runs (a stale snapshot); inside them the fresh read sees the run.
            return {"live": [live_run] if inside else [], "problems": [], "runs_dir": self.runs}
        self.httpd.cancellation_proof = reader
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn(True, reads)
        self.pending()
        self.assertEqual(self.launches, [])


START, END = "2026-10-28T00:00:00Z", "2026-10-28T00:01:00Z"
MINIMAL = {"schema": "direct-run-record/v2", "task_id": "5", "run_id": "5-bad"}  # the review's reproduction


def genuine_record(run_id: str, *, task: str = "5", code: int = 0, provider: str = "claude") -> dict:
    """A final record from the recorder's own factory (build_record), as the recorder writes it."""
    if provider == "codex":
        events = [{"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0,
                                                       "output_tokens": 5}}]
    else:
        events = [{"type": "result", "subtype": "success" if code == 0 else "error_during_execution",
                   "is_error": code != 0, "session_id": run_id,
                   "usage": {"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                             "output_tokens": 5}}]
    return te.recorder.build_record(task_id=task, run_id=run_id, role="writer", model_requested="fixture-model",
                                    events=events, exit_code=code, wall_duration_ms=60000, started_at=START,
                                    ended_at=END, argv=None, stream_path=None, api_key_env_present=False,
                                    provider=provider)


def recorder_snapshot(run_id: str, status: str) -> dict:
    """The recorder's literal launch_failed / interrupted / running writes (it has no factory for them)."""
    base = {"schema": te.recorder.SCHEMA, "run_id": run_id, "task_id": "5", "role": "writer", "provider": "claude",
            "status": status, "started_at": START}
    if status == "launch_failed":
        return {**base, "error": "claude: command not found"}
    if status == "interrupted":
        return {**base, "interrupted_by": "SIGTERM", "ended_at": END, "exit_code": None,
                "stream_path": f"/runs/{run_id}.stream.jsonl", "telemetry": {}, "repository": None,
                "isolated_worktree_removed": None}
    return {**base, "model": {"requested": {"value": "m", "source": "argv"}},
            "recorder": {"pid": 1, "host": "fixture"}, "snapshot_at": START, "telemetry": {}}


class TerminalRecordProof(CancelFixture):
    """A record proves its run ended only in the shapes the recorder writes for an ended run."""

    def put(self, record: dict, name: str | None = None) -> Path:
        path = self.runs / f"{name or record['run_id']}.json"
        path.write_text(json.dumps(record))
        return path

    def test_only_complete_terminal_records_prove_an_end(self):
        accepted = {"claude success": genuine_record("5-ok"), "claude error": genuine_record("5-ok", code=1),
                    "codex success": genuine_record("5-ok", provider="codex"),
                    "codex error": genuine_record("5-ok", provider="codex", code=2),
                    "launch_failed": recorder_snapshot("5-ok", "launch_failed")}
        for label, record in accepted.items():
            with self.subTest(label):
                self.assertIsNone(tcx.record_problem(record, "5-ok", 5))

        def bad(**changes):
            record = genuine_record("5-ok")
            for key, value in changes.items():
                if value is KeyError:
                    record.pop(key, None)
                else:
                    record[key] = value
            return record
        cli = genuine_record("5-ok")["outcome"]["cli"]
        rejected = {
            "minimal": {**MINIMAL, "run_id": "5-ok"},
            "reserved": {"schema": te.recorder.SCHEMA, "run_id": "5-ok", "status": "reserved"},
            "running": recorder_snapshot("5-ok", "running"),
            "interrupted": recorder_snapshot("5-ok", "interrupted"),
            "unknown status": bad(status="finished"),
            "no end": bad(ended_at=KeyError),
            "malformed end": bad(ended_at="yesterday"),
            "end before start": bad(ended_at="2026-10-27T00:00:00Z"),
            "no start": bad(started_at=KeyError),
            "no outcome": bad(outcome=KeyError),
            "cli not a dict": bad(outcome={"cli": "success"}),
            "no exit code": bad(outcome={"cli": {**cli, "exit_code": None}}),
            "string exit code": bad(outcome={"cli": {**cli, "exit_code": "0"}}),
            "success with nonzero exit": bad(outcome={"cli": {**cli, "exit_code": 3}}),
            "unknown cli outcome": bad(outcome={"cli": {**cli, "value": "done"}}),
            "no role": bad(role=KeyError),
            "unknown provider": bad(provider="other"),
            "integer task id": bad(task_id=5),
            "another task": bad(task_id="6"),
            "run id not its file": bad(run_id="5-other"),
            "no model": bad(model=KeyError),
            "launch_failed without error": {**recorder_snapshot("5-ok", "launch_failed"), "error": ""},
            "launch_failed without start": {k: v for k, v in recorder_snapshot("5-ok", "launch_failed").items()
                                            if k != "started_at"},
        }
        for label, record in rejected.items():
            with self.subTest(label):
                self.assertTrue(tcx.record_problem(record, "5-ok", 5))

    def assertPendingUnarchived(self, before_done: int) -> None:
        self.pending()
        payload = self.payload()
        card = {c["id"]: c for c in payload["cards"]}[5]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertIn("5-bad", " ".join(card["cancellation"]["pending_reasons"]))
        self.assertIsNone(card["completion"])
        self.assertEqual(payload["counts"]["Done"], before_done)  # never counted as a success
        self.assertEqual((self.dispatched, self.launches), ([], []))  # nothing relaunched

    def test_http_minimal_record_stays_pending_until_genuine_evidence(self):
        self.write(todo_ticket())
        before_done = self.payload()["counts"]["Done"]
        bad = self.put(MINIMAL)
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("5-bad", " ".join(body["reasons"]))
        self.assertPendingUnarchived(before_done)
        self.assertEqual(json.loads(bad.read_text()), MINIMAL)  # never rewritten or deleted
        # Each malformed terminal subfield keeps it pending through the board's retry too.
        for label, record in (("no end", {k: v for k, v in genuine_record("5-bad").items() if k != "ended_at"}),
                              ("bad exit", {**genuine_record("5-bad"),
                                            "outcome": {"cli": {"value": "success", "exit_code": None}}}),
                              ("interrupted", recorder_snapshot("5-bad", "interrupted"))):
            with self.subTest(label):
                self.put(record)
                self.assertPendingUnarchived(before_done)
        # Genuine terminal evidence (the recorder's own final record) settles it.
        self.put(genuine_record("5-bad", code=1))
        self.put(recorder_snapshot("5-launch", "launch_failed"))
        self.payload()
        self.final()
        self.assertEqual(self.launches, [])

    def test_cli_minimal_record_stays_pending(self):
        self.write(todo_ticket())
        runs = self.repo / ".direct-runs"  # the CLI's configured runs directory in this fixture project
        runs.mkdir()
        (runs / "5-bad.json").write_text(json.dumps(MINIMAL))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "1",
                             "--json"])
        self.assertEqual(code, 0, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn("5-bad", " ".join(result["reasons"]))
        self.pending()
        self.assertEqual(json.loads((runs / "5-bad.json").read_text()), MINIMAL)
        self.assertEqual(self.launches, [])

    def test_partial_ticket_write_retry_rechecks_terminal_evidence(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.start()
        real = store._replace_atomically

        def failing(path, doc, *args, **kwargs):
            if isinstance(doc, dict) and doc.get("status") == store.CANCELLED:
                raise OSError("simulated ticket write failure")
            return real(path, doc, *args, **kwargs)
        with mock.patch.object(store, "_replace_atomically", failing):
            self.assertEqual(self.cancel()[1]["outcome"], "pending")
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        # Incomplete evidence appears before the retry: the journal is not used to finalize.
        self.put(MINIMAL)
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.pending()
        self.payload()
        self.pending()
        # The recorder's genuine final record then settles it, with the one original journal entry.
        self.put(genuine_record("5-bad"))
        self.payload()
        self.final()
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        self.assertEqual(self.actions(), ["kickoff", "cancel_request", "cancel_final"])
        self.assertEqual(self.launches, [])


CONFLICT = {"schema": "direct-run-record/v2", "task_id": "6", "run_id": "5-bad", "status": "running"}  # review3


class IdentityProof(CancelFixture):
    """Every ownership hint counts; conflicting identities that may concern the task fail closed."""

    def put(self, record, name: str) -> Path:
        path = self.runs / f"{name}.json"
        path.write_text(record if isinstance(record, str) else json.dumps(record))
        return path

    def test_relevance_matrix(self):
        def rec(task, run, **extra):
            record = {"schema": te.recorder.SCHEMA, "run_id": run, **extra}
            if task is not KeyError:
                record["task_id"] = task
            return record
        cases = [
            ("review3 repro", CONFLICT, "5-bad", (), "conflict"),
            ("genuine own", genuine_record("5-ok"), "5-ok", (), "mine"),
            ("genuine other", genuine_record("6-ok", task="6"), "6-ok", (), "other"),
            ("other, unprefixed legacy name", genuine_record("task6-plan", task="6"), "task6-plan", (), "other"),
            ("own file and task, other run id", rec("5", "6-x"), "5-x", (), "conflict"),
            ("own task, other file", rec("5", "6-x"), "6-x", (), "conflict"),
            ("other file and task, own run id", rec("6", "5-y"), "6-x", (), "conflict"),
            ("other task, file is a ledger attempt", rec("6", "6-x"), "6-x", ("6-x",), "conflict"),
            ("other task, run id is a ledger attempt", rec("6", "abc"), "abc", ("abc",), "conflict"),
            ("other reservation", rec(KeyError, "6-r", status="reserved"), "6-r", (), "other"),
            ("own reservation", rec(KeyError, "5-r", status="reserved"), "5-r", (), "mine"),
            ("unattributable reservation", rec(KeyError, "abc", status="reserved"), "abc", (), "conflict"),
            ("no owner, own name, not reserved", rec(KeyError, "5-x"), "5-x", (), "conflict"),
            ("no owner, other file, own run id", rec(KeyError, "5-x"), "6-x", (), "conflict"),
            ("malformed owner on an other-task name", rec(["5"], "7-x"), "7-x", (), "conflict"),
            ("boolean owner", rec(True, "7-x"), "7-x", (), "conflict"),
            ("empty owner", rec("", "7-x"), "7-x", (), "conflict"),
            ("zero-padded own id (a hint, not a canonical owner)", rec("05", "5-x"), "5-x", (), "conflict"),
            ("zero-padded own file", rec("6", "6-x"), "05-x", (), "conflict"),
            ("unreadable, other name", None, "7-broken", (), "other"),
            ("unreadable, own name", None, "5-broken", (), "conflict"),
            ("unreadable, unprefixed", None, "broken", (), "conflict"),
            ("unreadable, ledger attempt", None, "7-broken", ("7-broken",), "conflict"),
        ]
        for label, raw, stem, run_ids, expected in cases:
            with self.subTest(label):
                self.assertEqual(tcx.record_relevance(raw, stem, 5, run_ids), expected)
        # A zero-padded own id is relevant, but not the recorder's exact identity: still pending.
        self.assertTrue(tcx.record_problem({**genuine_record("5-x"), "task_id": "05"}, "5-x", 5))

    def test_strict_reader_blocks_conflicts_but_not_genuine_other_tasks(self):
        read = tcx.strict_proof(self.runs)
        # Genuine records of other tasks, an other-task reservation and an unreadable other-task file never block.
        self.put(genuine_record("6-writer", task="6"), "6-writer")
        self.put(genuine_record("task7-plan", task="7"), "task7-plan")
        self.put({"schema": te.recorder.SCHEMA, "run_id": "8-r", "status": "reserved"}, "8-r")
        self.put("{not json", "9-broken")
        self.assertEqual(read(5, ())["problems"], [])
        self.put(CONFLICT, "5-bad")
        problems = read(5, ())["problems"]
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("conflicting or unreadable identity", problems[0])
        self.assertEqual(json.loads((self.runs / "5-bad.json").read_text()), CONFLICT)  # kept as is
        (self.runs / "5-bad.json").unlink()
        # A ledger attempt naming an other-task record makes it relevant.
        self.put(genuine_record("abc-run", task="6"), "abc-run")
        self.assertEqual(read(5, ())["problems"], [])
        self.assertIn("abc-run", " ".join(read(5, ("abc-run",))["problems"]))

    def assertPendingUnarchived(self, before_done: int) -> None:
        self.pending()
        payload = self.payload()
        card = {c["id"]: c for c in payload["cards"]}[5]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertIn("5-bad", " ".join(card["cancellation"]["pending_reasons"]))
        self.assertIsNone(card["completion"])
        self.assertEqual(payload["counts"]["Done"], before_done)
        self.assertEqual((self.dispatched, self.launches), ([], []))

    def test_http_conflicting_identity_stays_pending(self):
        self.write(todo_ticket())
        before_done = self.payload()["counts"]["Done"]
        self.put(genuine_record("6-writer", task="6"), "6-writer")  # does not block
        self.put(CONFLICT, "5-bad")
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("5-bad", " ".join(body["reasons"]))
        self.assertPendingUnarchived(before_done)
        for label, record in (("own task, other run id", {**CONFLICT, "task_id": "5", "run_id": "6-bad"}),
                              ("malformed owner", {**CONFLICT, "task_id": ["5"]})):
            with self.subTest(label):
                self.put(record, "5-bad")
                self.assertPendingUnarchived(before_done)
        (self.runs / "5-bad.json").unlink()  # the test removes its own fixture
        self.payload()
        self.final()

    def test_cli_conflicting_identity_stays_pending(self):
        self.write(todo_ticket())
        runs = self.repo / ".direct-runs"
        runs.mkdir()
        (runs / "5-bad.json").write_text(json.dumps(CONFLICT))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "1",
                             "--json"])
        self.assertEqual(code, 0, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn("conflicting or unreadable identity", " ".join(result["reasons"]))
        self.pending()
        self.assertEqual(self.launches, [])

    def test_partial_ticket_write_retry_rechecks_identity(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.start()
        real = store._replace_atomically

        def failing(path, doc, *args, **kwargs):
            if isinstance(doc, dict) and doc.get("status") == store.CANCELLED:
                raise OSError("simulated ticket write failure")
            return real(path, doc, *args, **kwargs)
        with mock.patch.object(store, "_replace_atomically", failing):
            self.assertEqual(self.cancel()[1]["outcome"], "pending")
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        self.put(CONFLICT, "5-bad")
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.payload()
        self.pending()
        (self.runs / "5-bad.json").unlink()
        self.payload()
        self.final()
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        self.assertEqual(self.actions(), ["kickoff", "cancel_request", "cancel_final"])
        self.assertEqual(self.launches, [])


LEGACY = {"schema": "direct-run-record/v2", "task_id": "unknown", "run_id": "legacy-run", "status": "running"}  # review4


class InvalidOwnerProof(CancelFixture):
    """Only a canonical task id (store.TASK_ID_TEXT) attributes a record to another task."""

    def put(self, record, name: str) -> Path:
        path = self.runs / f"{name}.json"
        path.write_text(record if isinstance(record, str) else json.dumps(record))
        return path

    INVALID_OWNERS = ["unknown", "", "   ", "0", "00", "-5", "-6", "+6", " 6", "6 ", "6\n", "06", "6.0", "6e0",
                      "0x6", "６", "1234567890", 0, -6, 1234567890, 6.0, True, False, ["6"], {"id": 6}]

    def test_invalid_owners_are_never_another_task(self):
        for owner in self.INVALID_OWNERS:
            for stem, run in (("legacy-run", "legacy-run"), ("6-run", "6-run"), ("abc", None)):
                raw = {"schema": te.recorder.SCHEMA, "task_id": owner, "status": "running"}
                if run is not None:
                    raw["run_id"] = run
                with self.subTest(owner=owner, stem=stem):
                    self.assertEqual(tcx.record_relevance(raw, stem, 5), "conflict")
        # Canonical owners of other tasks, as the recorder writes them, stay attributable.
        for owner in ("6", "999999999", 6):
            with self.subTest(owner=owner):
                self.assertEqual(tcx.record_relevance({**LEGACY, "task_id": owner}, "legacy-run", 5), "other")
        # Non-canonical filename prefixes never attribute an ownerless record.
        for stem in ("0-r", "00-r", "06-r", "1234567890-r"):
            with self.subTest(stem=stem):
                self.assertEqual(tcx.record_relevance({"schema": te.recorder.SCHEMA, "run_id": stem,
                                                       "status": "reserved"}, stem, 5), "conflict")
                self.assertEqual(tcx.record_relevance(None, stem, 5), "conflict")  # unreadable
        # Leading-zero hints for this task keep the record relevant (pending), never "other".
        for raw, stem in (({**LEGACY, "task_id": "05"}, "legacy-run"), ({**LEGACY, "task_id": "6"}, "05-x"),
                          ({**LEGACY, "task_id": "6", "run_id": "005-x"}, "005-x")):
            with self.subTest(stem=stem, owner=raw["task_id"]):
                self.assertEqual(tcx.record_relevance(raw, stem, 5), "conflict")

    def test_strict_reader_blocks_invalid_owners_and_keeps_bytes(self):
        read = tcx.strict_proof(self.runs)
        self.put(genuine_record("6-writer", task="6"), "6-writer")  # genuine other task: no problem
        self.put(genuine_record("task7-plan", task="7"), "task7-plan")
        self.assertEqual(read(5, ())["problems"], [])
        for owner in self.INVALID_OWNERS:
            with self.subTest(owner=owner):
                path = self.put({**LEGACY, "task_id": owner}, "legacy-run")
                raw = path.read_bytes()
                problems = read(5, ())["problems"]
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("legacy-run", problems[0])
                self.assertEqual(path.read_bytes(), raw)  # only read
        path.unlink()  # the test removes its own fixture
        self.assertEqual(read(5, ())["problems"], [])

    def assertPendingUnarchived(self, before_done: int) -> None:
        self.pending()
        payload = self.payload()
        card = {c["id"]: c for c in payload["cards"]}[5]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertIn("legacy-run", " ".join(card["cancellation"]["pending_reasons"]))
        self.assertIsNone(card["completion"])
        self.assertEqual(payload["counts"]["Done"], before_done)
        self.assertEqual((self.dispatched, self.launches), ([], []))

    def test_http_invalid_owner_stays_pending(self):
        self.write(todo_ticket())
        before_done = self.payload()["counts"]["Done"]
        self.put(genuine_record("6-writer", task="6"), "6-writer")
        path = self.put(LEGACY, "legacy-run")
        raw = path.read_bytes()
        status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("invalid 'unknown'", " ".join(body["reasons"]))
        self.assertPendingUnarchived(before_done)
        for owner in ("0", "-6", " 6", "6.0", 6.0, ["6"]):
            with self.subTest(owner=owner):
                self.put({**LEGACY, "task_id": owner}, "legacy-run")
                self.assertPendingUnarchived(before_done)
        path.write_bytes(raw)
        self.assertPendingUnarchived(before_done)
        self.assertEqual(path.read_bytes(), raw)
        path.unlink()
        self.payload()
        self.final()

    def test_cli_invalid_owner_stays_pending(self):
        self.write(todo_ticket())
        runs = self.repo / ".direct-runs"
        runs.mkdir()
        path = runs / "legacy-run.json"
        path.write_text(json.dumps(LEGACY))
        raw = path.read_bytes()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "1",
                             "--json"])
        self.assertEqual(code, 0, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn("legacy-run", " ".join(result["reasons"]))
        self.pending()
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(self.launches, [])

    def test_partial_ticket_write_retry_rechecks_owner(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.start()
        real = store._replace_atomically

        def failing(path, doc, *args, **kwargs):
            if isinstance(doc, dict) and doc.get("status") == store.CANCELLED:
                raise OSError("simulated ticket write failure")
            return real(path, doc, *args, **kwargs)
        with mock.patch.object(store, "_replace_atomically", failing):
            self.assertEqual(self.cancel()[1]["outcome"], "pending")
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        path = self.put(LEGACY, "legacy-run")
        raw = path.read_bytes()
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.payload()
        self.pending()
        self.assertEqual(path.read_bytes(), raw)
        path.unlink()
        self.payload()
        self.final()
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        self.assertEqual(self.actions(), ["kickoff", "cancel_request", "cancel_final"])
        self.assertEqual(self.launches, [])


class MissingGraph(CancelFixture):
    def test_a_lost_worker_with_a_missing_or_corrupt_graph_records_the_barrier_and_the_board_reads(self):
        for damage in ("missing", "corrupt"):
            with self.subTest(damage):
                self.setUp_task(damage)

    def setUp_task(self, damage: str) -> None:
        task_id = 5 if damage == "missing" else 6
        self.write(todo_ticket(task_id))
        self.assertEqual(self.start(task_id, request_id=f"start-graph-{damage}")[1]["outcome"], "dispatched")
        invoke, calls = self.genuine()

        def dying(spec):  # the genuine recorder finishes, then the worker is lost before settling
            invoke(spec)
            raise Died()
        lock = self.locks[-1]
        with self.assertRaises(Died):
            te.run_worker(self.board_obj(), task_id, f"{task_id}-w1", self.launches[-1][2], runs_dir=self.runs,
                          invoke=dying, config=self.httpd.execution_config, lock=lock)
        lock.close()  # the worker process is gone
        self.assertEqual(self.ledger(task_id)["active"]["attempts"][-1]["state"], "invoking")
        graph_path = self.graph_store().path(str(task_id))
        if damage == "missing":
            graph_path.unlink()
        else:
            graph_path.write_text("{not json")
        status, body = self.cancel(task_id, request_id=f"cancel-graph-{damage}")
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertEqual(self.ticket(task_id)["lifecycle"]["cancellation"]["state"], "requested")  # barrier kept
        self.pending(task_id)
        board_status, payload = self.call("GET", "/api/board")
        self.assertEqual(board_status, 200, payload)
        card = {c["id"]: c for c in payload["cards"]}[task_id]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertEqual(card["execution"]["state"], "recovery_required")  # never a false Stopped
        active = self.ledger(task_id)["active"]
        self.assertEqual((active["state"], active["attempts"][-1]["state"]), ("recovery_required", "invoking"))
        self.assertIn("graph", active["reason"])
        if damage == "missing":
            self.assertFalse(graph_path.exists())  # no graph is created or repaired
        else:
            self.assertEqual(graph_path.read_text(), "{not json")
        self.assertEqual(len(calls), 1)  # no further provider call, nothing stopped
        self.assertEqual(self.start(task_id, request_id=f"start-again-{damage}")[0], 409)


class IdempotentFinalization(CancelFixture):
    def test_a_failed_ticket_write_is_retried_with_one_journal_entry(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.start()
        real = store._replace_atomically

        def failing(path, doc, *args, **kwargs):
            if isinstance(doc, dict) and doc.get("status") == store.CANCELLED:
                raise OSError("simulated ticket write failure")
            return real(path, doc, *args, **kwargs)
        with mock.patch.object(store, "_replace_atomically", failing):
            status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("ticket could not be written", " ".join(body["reasons"]))
        self.pending()  # the barrier stands; nothing is reported cancelled
        ledger = self.ledger()
        self.assertEqual(len(ledger["cancellations"]), 1)
        self.assertIsNone(ledger["active"])
        self.assertEqual(self.start(request_id="start-during-retry")[0], 409)
        # Retries (the board read and an explicit one) complete the ticket, never journaling twice.
        self.payload()
        self.final()
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual((result["outcome"], result["replayed"]), ("cancelled", True))
        ledger = self.ledger()
        self.assertEqual(len(ledger["cancellations"]), 1)
        self.assertEqual(ledger["cancellations"][0]["request_id"], "cancel-000000000001")
        self.assertEqual([h["outcome"] for h in ledger["history"]], ["cancelled"])
        self.assertEqual(self.actions(), ["kickoff", "cancel_request", "cancel_final"])
        self.assertEqual(self.launches, [])

    def test_the_retry_rechecks_safety_before_using_the_journal(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.start()
        real = store._replace_atomically

        def failing(path, doc, *args, **kwargs):
            if isinstance(doc, dict) and doc.get("status") == store.CANCELLED:
                raise OSError("simulated ticket write failure")
            return real(path, doc, *args, **kwargs)
        with mock.patch.object(store, "_replace_atomically", failing):
            self.cancel()
        run = {"task_id": "5", "run_id": "5-other", "role": "writer", "state": "running",
               "active": {"confirmed": True, "basis": "fixture proof"}}
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                           proof=tcx.fixed_proof([run], runs_dir=self.runs))
        self.assertEqual(result["outcome"], "pending")
        self.pending()
        self.assertEqual(len(self.ledger()["cancellations"]), 1)


class RetryFixture(CancelFixture):
    """review5: a retry after a failed ticket write rechecks the attempts the journal finalized.

    The genuine recorder (around a simulated provider) writes the writer and
    reviewer records; finalization moves those attempts to the ledger history
    and journals their binding. Every retry rechecks them and hints their run
    ids, so deleted, other-task or contradicted evidence keeps it pending.
    """

    def failing_ticket_write(self):
        real = store._replace_atomically

        def failing(path, doc, *args, **kwargs):
            if isinstance(doc, dict) and doc.get("status") == store.CANCELLED:
                raise OSError("simulated ticket write failure")
            return real(path, doc, *args, **kwargs)
        return mock.patch.object(store, "_replace_atomically", failing)

    def run_to_gate(self, runs: Path) -> None:
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        invoke, calls = self.genuine()
        lock = self.locks[-1]
        state = te.run_worker(self.board_obj(), 5, "5-w1", self.launches[-1][2], runs_dir=runs, invoke=invoke,
                              config=self.httpd.execution_config, lock=lock)
        lock.close()
        self.assertEqual(state, "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])

    def partial(self) -> dict:
        """Cancel at the gate over HTTP with the ticket write failing: the ledger is finalized, the ticket not."""
        self.run_to_gate(self.runs)
        self.before = {"done": self.payload()["counts"]["Done"], "launches": list(self.launches),
                       "dispatched": list(self.dispatched)}
        with self.failing_ticket_write():
            status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("ticket could not be written", " ".join(body["reasons"]))
        ledger = self.ledger()
        self.assertIsNone(ledger["active"])
        self.assertEqual(len(ledger["cancellations"]), 1)
        binding = ledger["cancellations"][0]["binding"]
        record = self.ticket(5)["lifecycle"]["cancellation"]
        self.assertEqual((binding["version"], binding["request_id"], binding["requested_at"], binding["workflow_id"]),
                         (3, record["request_id"], record["requested_at"], "5-w1"))
        self.assertEqual(ledger["history"][-1]["cancellation"],  # the new row names its generation explicitly
                         {"request_id": record["request_id"], "requested_at": record["requested_at"]})
        self.assertEqual(ledger["cancellations"][0]["proof"]["workflow"]["workflow_id"], "5-w1")
        self.assertEqual(binding["attempts"], ledger["history"][-1]["attempts"])
        self.assertEqual([a["state"] for a in binding["attempts"]], ["recorded", "recorded"])
        self.pending()
        return binding

    def record(self, attempt: dict, runs: Path | None = None) -> Path:
        return (runs or self.runs) / f"{attempt['run_id']}.json"

    def retry_stays_pending(self, needle: str, *, journal: bool = True) -> None:
        """The explicit service retry, the board read retry and a repeated HTTP cancel all stay pending.

        `journal=False` is for a deliberately malformed journal: then the ledger must stay byte for byte.
        """
        ledger_raw = te.Ledger(self.workflow, 5).path.read_bytes()
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn(needle, " ".join(result["reasons"]))
        payload = self.payload()
        card = {c["id"]: c for c in payload["cards"]}[5]
        self.assertTrue(card["cancellation"]["pending"])
        self.assertIsNone(card["completion"])
        self.assertEqual(payload["counts"]["Done"], self.before["done"])
        status, body = self.cancel(revision=0)
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.pending()
        if journal:
            self.assertUnchangedExecution()
        else:
            self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), ledger_raw)
            self.assertEqual((self.launches, self.dispatched), (self.before["launches"], self.before["dispatched"]))

    def assertUnchangedExecution(self) -> None:
        ledger = self.ledger()
        self.assertEqual(len(ledger["cancellations"]), 1)  # one journal entry, one history finalization
        self.assertEqual([h["outcome"] for h in ledger["history"]], ["cancelled"])
        self.assertEqual(self.actions().count("cancel_final"), 0 if self.ticket(5)["status"] != store.CANCELLED
                         else 1)
        self.assertEqual((self.launches, self.dispatched), (self.before["launches"], self.before["dispatched"]))

    def settles(self) -> None:
        self.payload()
        self.final()
        self.assertUnchangedExecution()
        self.assertEqual(self.actions()[-2:], ["cancel_request", "cancel_final"])
        self.assertEqual(self.payload()["counts"]["Done"], self.before["done"])

    def cli_cancel(self, request_id: str) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "0",
                             "--request-id", request_id, "--json"])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())


class BoundAttemptRetry(RetryFixture):
    def test_a_deleted_record_of_a_finalized_attempt_stays_pending(self):
        binding = self.partial()
        for attempt in binding["attempts"]:
            with self.subTest(attempt["node"]):
                path = self.record(attempt)
                raw = path.read_bytes()
                path.unlink()
                self.retry_stays_pending(attempt["run_id"])
                self.assertFalse(path.exists())  # nothing is recreated
                path.write_bytes(raw)
        self.settles()
        for attempt in binding["attempts"]:  # evidence kept byte for byte
            self.assertTrue(self.record(attempt).exists())

    def test_another_tasks_identity_on_a_finalized_run_id_stays_pending(self):
        binding = self.partial()
        path = self.record(binding["attempts"][0])
        raw = path.read_bytes()
        for owner in ("6", "999999999"):
            with self.subTest(owner=owner):
                path.write_text(json.dumps({**json.loads(raw), "task_id": owner}))
                self.retry_stays_pending(binding["attempts"][0]["run_id"])
                self.assertEqual(json.loads(path.read_text())["task_id"], owner)  # only read
        path.write_bytes(raw)
        self.settles()
        self.assertEqual(path.read_bytes(), raw)

    def test_contradicted_outcome_or_identity_of_a_finalized_attempt_stays_pending(self):
        binding = self.partial()
        path = self.record(binding["attempts"][0])
        raw = path.read_bytes()
        original = json.loads(raw)
        cli_outcome = original["outcome"]["cli"]

        def without(key):
            return {k: v for k, v in original.items() if k != key}
        mutations = {
            "failed exit": {**original, "outcome": {**original["outcome"],
                                                    "cli": {**cli_outcome, "value": "error", "exit_code": 1}}},
            "string exit": {**original, "outcome": {**original["outcome"], "cli": {**cli_outcome, "exit_code": "0"}}},
            "other provider": {**original, "provider": "codex"},
            "other role": {**original, "role": "reviewer"},
            "other run id": {**original, "run_id": "5-w1-elsewhere"},
            "no end": without("ended_at"),
            "no start": without("started_at"),
            "no model": without("model"),
            "no outcome": without("outcome"),
            "running": {**original, "status": "running"},
            "interrupted": {**original, "status": "interrupted"},
        }
        for label, record in mutations.items():
            with self.subTest(label):
                path.write_text(json.dumps(record))
                self.retry_stays_pending(binding["attempts"][0]["run_id"])
        path.write_bytes(raw)
        self.settles()

    def test_a_missing_malformed_or_contradicted_binding_or_history_stays_pending(self):
        binding = self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        entry = good["cancellations"][0]

        def with_entry(**changes):
            return {**good, "cancellations": [{**entry, **changes}]}

        def without_binding():
            return {**good, "cancellations": [{k: v for k, v in entry.items() if k != "binding"}]}
        changed = [dict(a) for a in binding["attempts"]]
        changed[0]["exit_code"] = 1
        last = good["history"][0]
        without_key = {k: v for k, v in binding.items() if k != "workflow_id"}
        cases = {
            "no binding (an older journal entry)": without_binding(),
            "binding not a dict": with_entry(binding=["5-w1"]),
            "binding null": with_entry(binding=None),
            "empty binding": with_entry(binding={}),
            "legacy version 1 binding": with_entry(binding={"version": 1, "workflow_id": "5-w1",
                                                            "attempts": binding["attempts"]}),
            "legacy version 2 binding": with_entry(binding={**binding, "version": 2}),
            "unknown binding version": with_entry(binding={**binding, "version": 0}),
            "boolean binding version": with_entry(binding={**binding, "version": True}),
            "text binding version": with_entry(binding={**binding, "version": "3"}),
            "float binding version": with_entry(binding={**binding, "version": 3.0}),
            "attempt without role": with_entry(binding={**binding, "attempts": [
                {k: v for k, v in binding["attempts"][0].items() if k != "role"}] + binding["attempts"][1:]}),
            "attempt with an integer task id": with_entry(binding={**binding, "attempts": [
                {**binding["attempts"][0], "task_id": 5}] + binding["attempts"][1:]}),
            "attempt with another task id": with_entry(binding={**binding, "attempts": [
                {**binding["attempts"][0], "task_id": "6"}] + binding["attempts"][1:]}),
            "attempt without state": with_entry(binding={**binding, "attempts": [
                {k: v for k, v in binding["attempts"][0].items() if k != "state"}] + binding["attempts"][1:]}),
            "journal entry null": {**good, "cancellations": [None]},
            "journal entry text": {**good, "cancellations": ["cancel-000000000001"]},
            "journal entry empty": {**good, "cancellations": [{}]},
            "journal entry without request id": {**good, "cancellations": [
                {k: v for k, v in entry.items() if k != "request_id"}]},
            "journal entry with an invalid request id": {**good, "cancellations": [{**entry, "request_id": 5}]},
            "journal entry with an empty request id": {**good, "cancellations": [{**entry, "request_id": ""}]},
            "valid entry beside a null one": {**good, "cancellations": [entry, None]},
            "missing workflow_id key": with_entry(binding=without_key),
            "missing request generation": with_entry(binding={k: v for k, v in binding.items()
                                                              if k != "requested_at"}),
            "attempts not a list": with_entry(binding={**binding, "attempts": "all"}),
            "attempt not a dict": with_entry(binding={**binding, "attempts": ["5-w1-implement"]}),
            "attempt without run id": with_entry(binding={**binding, "attempts": [{"node": "implement"}]}),
            "run id bound twice": with_entry(binding={**binding, "attempts": binding["attempts"][:1] * 2}),
            "workflow id not text": with_entry(binding={**binding, "workflow_id": 5}),
            "empty workflow id": with_entry(binding={**binding, "workflow_id": ""}),
            "attempts without a workflow": with_entry(binding={**binding, "workflow_id": None}),
            "null workflow and no attempts (proof names 5-w1)": with_entry(
                binding={**binding, "workflow_id": None, "attempts": []}),
            "null workflow, null proof, history holds 5-w1": with_entry(
                binding={**binding, "workflow_id": None, "attempts": []}, proof={**entry["proof"], "workflow": None}),
            "another workflow bound": with_entry(binding={**binding, "workflow_id": "5-w9"}),
            "earlier request generation": with_entry(binding={**binding, "requested_at": "2020-01-01T00:00:00Z"}),
            "another request id bound": with_entry(binding={**binding, "request_id": "cancel-000000000009"}),
            "proof missing": with_entry(proof=None),
            "proof without workflow": with_entry(proof={"worker_lock": "free"}),
            "proof names another workflow": with_entry(proof={**entry["proof"], "workflow": {"workflow_id": "5-w9"}}),
            "proof workflow malformed": with_entry(proof={**entry["proof"], "workflow": ["5-w1"]}),
            "finalization time missing": with_entry(finalized_at=None),
            "binding differs from history": with_entry(binding={**binding, "attempts": changed}),
            "history attempts edited": {**good, "history": [{**last, "attempts": changed}]},
            "history entry missing": {**good, "history": []},
            "history entry twice": {**good, "history": good["history"] * 2},
            "history not cancelled": {**good, "history": [{**last, "outcome": "completed"}]},
            "history row without its cancellation identity": {**good, "history": [
                {k: v for k, v in last.items() if k != "cancellation"}]},
            "history row of another generation": {**good, "history": [
                {**last, "cancellation": {**last["cancellation"], "requested_at": "2020-01-01T00:00:00Z"}}]},
            "history row of another request": {**good, "history": [
                {**last, "cancellation": {**last["cancellation"], "request_id": "cancel-000000000009"}}]},
            "history row with an unusable cancellation identity": {**good, "history": [
                {**last, "cancellation": "cancel-000000000001"}]},
            "history entry without workflow_id": {**good, "history": [{k: v for k, v in last.items()
                                                                       if k != "workflow_id"}]},
            "history entry not a dict": {**good, "history": good["history"] + ["5-w1"]},
            "history not a list": {**good, "history": {"5-w1": last}},
            "history text": {**good, "history": "5-w1"},
            "journal entry twice": {**good, "cancellations": [entry, entry]},
            "journal not a list": {**good, "cancellations": {"cancel-000000000001": entry}},
        }
        history_shape = {"history entry without workflow_id", "history entry not a dict", "history not a list",
                         "history text"}
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()
        for name in (binding["attempts"][0]["run_id"], binding["attempts"][1]["run_id"]):
            for suffix in (".json", ".stream.jsonl"):
                if (self.runs / f"{name}{suffix}").exists():
                    (cli_runs / f"{name}{suffix}").write_bytes((self.runs / f"{name}{suffix}").read_bytes())
        evidence = {p.name: p.read_bytes() for p in self.runs.iterdir()}
        for n, (label, ledger) in enumerate(cases.items()):
            with self.subTest(label):
                ledger_path.write_text(json.dumps(ledger))
                mutated = ledger_path.read_bytes()
                result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                # The board read, a repeated HTTP cancel and the CLI all stay available and pending.
                status, payload = self.call("GET", "/api/board")
                self.assertEqual(status, 200, payload)
                card = {c["id"]: c for c in payload["cards"]}[5]
                self.assertTrue(card["cancellation"]["pending"])
                self.assertTrue(card["cancellation"]["pending_reasons"])
                self.assertEqual(payload["counts"]["Done"], self.before["done"])
                if label in history_shape:  # never shown as idle or a past outcome
                    self.assertEqual(card["execution"]["state"], "recovery_required", card["execution"])
                status, body = self.cancel(revision=0)
                self.assertEqual((status, body["outcome"]), (202, "pending"), body)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "0",
                                     "--request-id", f"cli-matrix-{n:06d}", "--json"])
                self.assertEqual(code, 0, err.getvalue())
                self.assertEqual(json.loads(out.getvalue())["outcome"], "pending")
                self.pending()
                self.assertEqual(ledger_path.read_bytes(), mutated)  # kept as is: no blind repair
                self.assertEqual({p.name: p.read_bytes() for p in self.runs.iterdir()}, evidence)
                self.assertEqual((self.launches, self.dispatched),
                                 (self.before["launches"], self.before["dispatched"]))
        ledger_path.write_text(json.dumps(good))
        self.settles()

    def test_an_empty_binding_never_discards_a_finalized_attempt_with_a_missing_record(self):
        """review6 P1: workflow_id null / attempts [] next to proof and history naming 5-w1."""
        binding = self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        entry = good["cancellations"][0]
        path = self.record(binding["attempts"][0])
        raw = path.read_bytes()
        path.unlink()
        for label, proof in (("proof names 5-w1", entry["proof"]),
                             ("proof also emptied", {**entry["proof"], "workflow": None})):
            with self.subTest(label):
                ledger_path.write_text(json.dumps({**good, "cancellations": [{
                    **entry, "proof": proof, "binding": {**binding, "workflow_id": None, "attempts": []}}]}))
                self.retry_stays_pending("5-w1")
                self.assertFalse(path.exists())
        ledger_path.write_text(json.dumps(good))
        self.retry_stays_pending(binding["attempts"][0]["run_id"])  # the genuine binding still rechecks it
        path.write_bytes(raw)
        self.settles()

    def test_a_workflow_active_again_after_the_journal_is_never_archived_under_the_old_proof(self):
        """review6 P2: an active workflow (e.g. 5-w2) next to an already finalized journal stays guarded."""
        self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        actives = {
            "dispatch_pending": {"workflow_id": "5-w2", "state": "dispatch_pending", "attempts": [],
                                 "claimed_at": NOW},
            "awaiting_gate": {"workflow_id": "5-w2", "state": "awaiting_gate", "attempts": [], "claimed_at": NOW},
            "no workflow id": {"state": "dispatch_pending", "attempts": []},
            "not a dict": ["5-w2"],
        }
        for label, active in actives.items():
            with self.subTest(label):
                ledger_path.write_text(json.dumps({**good, "active": active}))
                mutated = ledger_path.read_bytes()
                self.retry_stays_pending("after this cancellation was finalized")
                self.assertEqual(ledger_path.read_bytes(), mutated)  # the active workflow is left as it is
                card = {c["id"]: c for c in self.payload()["cards"]}[5]
                self.assertNotEqual(card["execution"]["state"], "cancelled")
        ledger_path.write_text(json.dumps(good))
        self.settles()

    def test_a_request_id_is_never_reused_by_a_later_cancellation_after_reopen(self):
        """review6 P2: Reopen, a new workflow, then the old request id: refused before any barrier."""
        # The first generation: 5-w1 is cancelled before dispatch, across a failed ticket write and a retry.
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        self.before = {"done": self.payload()["counts"]["Done"]}
        with self.failing_ticket_write():
            self.assertEqual(self.cancel()[1]["outcome"], "pending")
        self.payload()
        self.final()
        revision = self.ticket(5)["board"]["revision"]
        self.assertEqual(self.call("POST", "/api/tasks/5/reopen", {"expected_revision": revision})[0], 200)
        self.assertEqual(self.start(request_id="start-after-reopen")[1]["outcome"], "dispatched")
        self.assertEqual((self.ledger()["active"]["workflow_id"], self.ledger()["active"]["state"]),
                         ("5-w2", "dispatch_pending"))
        ticket_raw, ledger_raw = self.path(5).read_bytes(), te.Ledger(self.workflow, 5).path.read_bytes()
        launches = list(self.launches)
        revision = self.ticket(5)["board"]["revision"]
        status, body = self.cancel(revision=revision)  # the first generation's request id again
        self.assertEqual(status, 409, body)
        self.assertIn("earlier cancellation", body["error"])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision",
                             str(revision), "--request-id", "cancel-000000000001", "--json"])
        self.assertNotEqual(code, 0)
        self.assertEqual(self.path(5).read_bytes(), ticket_raw)  # no barrier, no history
        self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), ledger_raw)  # old journal kept
        card = {c["id"]: c for c in self.payload()["cards"]}[5]
        self.assertIsNone(card["cancellation"])
        self.assertEqual(card["execution"]["workflow_id"], "5-w2")
        # A new request id is a new generation: it finalizes 5-w2 with its own journal entry.
        status, body = self.cancel(request_id="cancel-000000000002", revision=revision)
        self.assertEqual((status, body["outcome"]), (200, "cancelled"), body)
        self.final()
        ledger = self.ledger()
        self.assertIsNone(ledger["active"])
        self.assertEqual([(e["request_id"], e["binding"]["workflow_id"]) for e in ledger["cancellations"]],
                         [("cancel-000000000001", "5-w1"), ("cancel-000000000002", "5-w2")])
        self.assertEqual([(h["workflow_id"], h["outcome"]) for h in ledger["history"]],
                         [("5-w1", "cancelled"), ("5-w2", "cancelled")])
        self.assertEqual(self.actions().count("cancel_final"), 2)
        self.assertEqual(self.launches, launches)
        self.assertEqual(self.payload()["counts"]["Done"], self.before["done"])
        # Replays of the current generation still deduplicate.
        status, body = self.cancel(request_id="cancel-000000000002", revision=0)
        self.assertEqual((status, body["outcome"], body["replayed"]), (200, "cancelled", True))
        self.assertEqual(len(self.ledger()["cancellations"]), 2)

    def test_a_crafted_barrier_reusing_an_old_request_id_stays_pending(self):
        """A ticket barrier written with an earlier generation's request id never adopts the old journal."""
        self.partial()
        self.settles()
        revision = self.ticket(5)["board"]["revision"]
        self.assertEqual(self.call("POST", "/api/tasks/5/reopen", {"expected_revision": revision})[0], 200)
        doc = self.ticket(5)
        doc["lifecycle"]["cancellation"] = {"state": "requested", "request_id": "cancel-000000000001",
                                            "requested_at": "2026-10-29T00:00:00Z", "requested_by": "t",
                                            "reason": None, "previous_status": doc["status"],
                                            "previous_stage": doc["board"]["stage"]}
        self.write(doc)
        ledger_raw = te.Ledger(self.workflow, 5).path.read_bytes()
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn("earlier cancellation", " ".join(result["reasons"]))
        self.payload()
        self.assertEqual(self.cancel(revision=0)[1]["outcome"], "pending")
        self.pending()
        self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), ledger_raw)

    def test_an_unidentifiable_journal_entry_is_never_replaced_even_with_a_missing_record(self):
        """review7 P1 (the parent's repro): cancellations [null] and a vanished attempt record stay pending."""
        binding = self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        path = self.record(binding["attempts"][0])
        raw = path.read_bytes()
        path.unlink()
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()
        for shape in ([None], ["cancel-000000000001"], [{}], [{"request_id": None}], [None, good["cancellations"][0]]):
            with self.subTest(shape=shape):
                ledger_path.write_text(json.dumps({**good, "cancellations": shape}))
                mutated = ledger_path.read_bytes()
                self.retry_stays_pending("cannot be identified", journal=False)
                self.assertEqual(self.cli_cancel("cli-journal-000001")["outcome"], "pending")
                self.pending()
                self.assertEqual(ledger_path.read_bytes(), mutated)  # no replacement entry, bytes kept
                self.assertFalse(path.exists())
        ledger_path.write_text(json.dumps(good))
        self.retry_stays_pending(binding["attempts"][0]["run_id"])
        path.write_bytes(raw)
        self.settles()

    def test_a_deleted_journal_entry_never_refinalizes_with_an_empty_binding(self):
        """The request's history row survives but its journal entry is gone: nothing is bound anew."""
        self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        for label, journal in (("no entries", []), ("journal removed", None)):
            with self.subTest(label):
                ledger = {**good, "cancellations": journal} if journal is not None else \
                    {k: v for k, v in good.items() if k != "cancellations"}
                ledger_path.write_text(json.dumps(ledger))
                mutated = ledger_path.read_bytes()
                self.retry_stays_pending("no entry for it", journal=False)
                self.assertEqual(ledger_path.read_bytes(), mutated)
        ledger_path.write_text(json.dumps(good))
        self.settles()


class SameTimestampGenerations(RetryFixture):
    """review7 P2: distinct request generations finalized at one frozen second are never conflated."""

    def first_generation(self) -> None:
        """5-w1, cancelled at the frozen NOW across a failed ticket write and a retry, then reopened."""
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        self.before = {"done": self.payload()["counts"]["Done"], "launches": [], "dispatched": list(self.dispatched)}
        board = self.board_obj()
        with self.failing_ticket_write():
            result = tcx.request_cancellation(board, 5, request_id="cancel-gen1-000001", expected_revision=self.ticket(
                5)["board"]["revision"], actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.assertEqual(tcx.finalize_cancellation(board, 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))["outcome"], "cancelled")
        revision = self.ticket(5)["board"]["revision"]
        self.assertEqual(self.call("POST", "/api/tasks/5/reopen", {"expected_revision": revision})[0], 200)

    def second_generation(self, expect_workflow: str | None) -> dict:
        board = self.board_obj()
        with self.failing_ticket_write():
            result = tcx.request_cancellation(board, 5, request_id="cancel-gen2-000002", expected_revision=self.ticket(
                5)["board"]["revision"], actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn("ticket could not be written", " ".join(result["reasons"]))
        self.pending()
        ledger = self.ledger()
        self.assertEqual([e["request_id"] for e in ledger["cancellations"]],
                         ["cancel-gen1-000001", "cancel-gen2-000002"])
        self.assertEqual([e["finalized_at"] for e in ledger["cancellations"]], [NOW, NOW])  # one shared second
        self.assertEqual(ledger["cancellations"][1]["binding"]["workflow_id"], expect_workflow)
        return ledger

    def retry_succeeds_once(self, history: list) -> None:
        raw = te.Ledger(self.workflow, 5).path.read_bytes()
        status, body = self.cancel(request_id="cancel-gen2-000002", revision=0)  # the HTTP retry
        self.assertEqual((status, body["outcome"]), (200, "cancelled"), body)
        self.final()
        self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), raw)  # the journal is reused, not rewritten
        self.assertEqual(self.cli_cancel("cli-gen2-replay1")["outcome"], "cancelled")  # CLI replay
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual((result["outcome"], result["replayed"]), ("cancelled", True))
        ledger = self.ledger()
        self.assertEqual(len(ledger["cancellations"]), 2)
        self.assertEqual([(h["workflow_id"], h["cancellation"]["request_id"]) for h in ledger["history"]], history)
        self.assertEqual(self.actions().count("cancel_final"), 2)
        self.assertEqual((self.launches, self.payload()["counts"]["Done"]), ([], self.before["done"]))

    def test_a_second_workflow_cancelled_in_the_same_second_finalizes_on_retry(self):
        self.first_generation()
        self.assertEqual(self.start(request_id="start-gen2-00001")[1]["outcome"], "dispatched")
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w2")
        self.second_generation("5-w2")
        self.retry_succeeds_once([("5-w1", "cancel-gen1-000001"), ("5-w2", "cancel-gen2-000002")])

    def test_a_no_workflow_cancellation_in_the_same_second_finalizes_on_retry(self):
        self.first_generation()
        self.assertIsNone(self.ledger()["active"])
        self.second_generation(None)
        self.payload()  # the board retry
        self.final()
        self.retry_succeeds_once([("5-w1", "cancel-gen1-000001")])

    def test_the_empty_binding_contradiction_guard_still_holds_across_generations(self):
        self.first_generation()
        self.second_generation(None)
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        # Attributing gen1's 5-w1 row to gen2 contradicts gen2's empty binding.
        forged = {**good, "history": [{**good["history"][0],
                                       "cancellation": {"request_id": "cancel-gen2-000002", "requested_at": NOW}}]}
        ledger_path.write_text(json.dumps(forged))
        result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW, proof=tcx.strict_proof(self.runs))
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn("binds none", " ".join(result["reasons"]))
        self.payload()
        self.pending()
        self.assertEqual(ledger_path.read_bytes(), json.dumps(forged).encode())
        ledger_path.write_text(json.dumps(good))
        self.payload()
        self.final()


class InitialWorkflowIdentity(RetryFixture):
    """review7 P1: the first commit validates exactly what every retry's binding validator accepts."""

    ATTEMPT = {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-w1-implement-x",
               "state": "not_launched"}
    ACTIVES = {
        "empty workflow id (the reviewer's repro)": {"workflow_id": "", "state": "stopped", "attempts": []},
        "no workflow id": {"state": "stopped", "attempts": []},
        "null workflow id": {"workflow_id": None, "state": "stopped", "attempts": []},
        "integer workflow id": {"workflow_id": 1, "state": "stopped", "attempts": []},
        "attempts null": {"workflow_id": "5-w1", "state": "stopped", "attempts": None},
        "attempt with an empty role": {"workflow_id": "5-w1", "state": "stopped",
                                       "attempts": [{**ATTEMPT, "role": ""}]},
        "attempt with an integer task id": {"workflow_id": "5-w1", "state": "stopped",
                                            "attempts": [{**ATTEMPT, "task_id": 5}]},
        "attempt with an empty run id": {"workflow_id": "5-w1", "state": "stopped",
                                         "attempts": [{**ATTEMPT, "run_id": ""}]},
        "attempt without a state": {"workflow_id": "5-w1", "state": "stopped",
                                    "attempts": [{k: v for k, v in ATTEMPT.items() if k != "state"}]},
        "one run id twice": {"workflow_id": "5-w1", "state": "stopped", "attempts": [ATTEMPT, ATTEMPT]},
    }

    def test_a_malformed_initial_workflow_stays_pending_and_unchanged(self):
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        self.before = {"done": self.payload()["counts"]["Done"], "launches": [], "dispatched": list(self.dispatched)}
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()
        first = True
        for label, active in self.ACTIVES.items():
            with self.subTest(label):
                ledger_path.write_text(json.dumps({**good, "active": active, **(
                    {"cancel": {"request_id": "cancel-000000000001", "at": NOW, "by": "t"}} if not first else {})}))
                if first:
                    status, body = self.cancel()  # the barrier and the first finalization attempt
                    first = False
                else:
                    status, body = self.cancel(revision=0)
                self.assertEqual((status, body["outcome"]), (202, "pending"), body)
                mutated = ledger_path.read_bytes()
                result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                status, payload = self.call("GET", "/api/board")
                self.assertEqual(status, 200, payload)
                card = {c["id"]: c for c in payload["cards"]}[5]
                self.assertTrue(card["cancellation"]["pending"])
                self.assertEqual(self.cli_cancel("cli-initial-000001")["outcome"], "pending")
                self.pending()
                ledger = self.ledger()
                self.assertEqual(ledger_path.read_bytes(), mutated)  # nothing finished or journaled
                self.assertEqual(ledger["active"], active)
                self.assertNotIn("cancellations", ledger)
                self.assertEqual(ledger.get("history"), good.get("history"))
                self.assertEqual(self.launches, [])
                self.assertEqual(payload["counts"]["Done"], self.before["done"])


def _attempt(state: str, run_id: str = "5-r", **extra) -> dict:
    """A well-formed stored phase attempt of task 5 in `state`."""
    return {"node": "implement", "role": "writer", "task_id": "5", "run_id": run_id, "state": state, **extra}


# A history row exactly as _finish writes it (attempts always present).
PRIOR_ROW = {"workflow_id": "5-w0", "request_id": "start-old-000001", "outcome": "completed", "reason": None,
             "claimed_at": NOW, "ended_at": NOW, "attempts": [], "settings": None}
# Attempts that are not settled: only their own recorder evidence can say whether the phase runs.
IN_FLIGHT = {"prepared": _attempt("prepared", invoked_at=None),
             "invoking (reserved, not returned)": _attempt("invoking", invoked_at=NOW),
             "invoking (returned, not settled)": _attempt("invoking", invoked_at=NOW, exit_code=0, returned_at=NOW),
             "uncertain": _attempt("uncertain", invoked_at=NOW),
             "invalid": _attempt("invalid", invoked_at=NOW, exit_code=1)}
SETTLED = [_attempt("recorded", "5-a", exit_code=0), _attempt("failed", "5-b", exit_code=1),
           _attempt("no_verdict", "5-c", exit_code=0), _attempt("not_launched", "5-d"),
           _attempt("refused", "5-e", exit_code=2), _attempt("launch_failed", "5-f", exit_code=127)]
OLD_CANCEL = {"request_id": "cancel-old-000001", "requested_at": NOW}
# History rows the shared history schema rejects: their attempts or cancellation identity prove nothing.
BAD_HISTORY_ROWS = {
    **{f"attempts {v!r}": {**PRIOR_ROW, "attempts": v} for v in ([None], ["unreadable"], [[]], None, "x", {})},
    "without attempts": {k: v for k, v in PRIOR_ROW.items() if k != "attempts"},
    "with an attempt without run id": {**PRIOR_ROW, "attempts": [
        {k: v for k, v in _attempt("recorded", exit_code=0).items() if k != "run_id"}]},
    "with an attempt of another task": {**PRIOR_ROW, "attempts": [{**_attempt("recorded", exit_code=0),
                                                                   "task_id": "6"}]},
    **{f"with an attempt exit code {v!r}": {**PRIOR_ROW, "attempts": [_attempt("failed", exit_code=v)]}
       for v in ("1", True, False, 1.0, [1])},
    "with a refused attempt without exit code": {**PRIOR_ROW, "attempts": [_attempt("refused")]},
    "with an attempt in an unknown state": {**PRIOR_ROW, "attempts": [_attempt("finished")]},
    "with one run id twice": {**PRIOR_ROW, "attempts": [_attempt("not_launched")] * 2},
    **{f"with the unknown outcome {v!r}": {**PRIOR_ROW, "outcome": v} for v in ("running", "stopped", "active")},
    **{f"cancellation requested_at {v!r}": {**PRIOR_ROW, "outcome": "cancelled",
                                            "cancellation": {**OLD_CANCEL, "requested_at": v}}
       for v in ("unknown", "2026-10-28T00:00:00", "2026-10-28", NOW + "\n", " " + NOW, "", 0, None, [NOW])},
    "cancellation without requested_at": {**PRIOR_ROW, "outcome": "cancelled",
                                          "cancellation": {"request_id": "cancel-old-000001"}},
    **{f"cancellation {v!r}": {**PRIOR_ROW, "outcome": "cancelled", "cancellation": v} for v in (None, "x", [])},
}


class MalformedProjection(CancelFixture):
    """review7 P2: every non-None unsupported active value (or intent, or history) shows recovery_required."""

    PRIOR = PRIOR_ROW

    def ledger_with(self, **parts) -> None:
        doc = {"kind": te.LEDGER_KIND, "task_id": 5, "revision": 1, "sequence": 1, "requests": {},
               "pending_intent": None, "active": None, "history": [self.PRIOR], "consumed": [], **parts}
        (self.workflow / "executions").mkdir(exist_ok=True)
        te.Ledger(self.workflow, 5).path.write_text(json.dumps(doc))

    CASES = {
        **{f"active {v!r}": {"active": v} for v in ({}, [], False, 0, "", "5-w1", 1, True)},
        "active without a state": {"active": {"workflow_id": "5-w1", "attempts": []}},
        "active with an empty workflow id": {"active": {"workflow_id": "", "state": "stopped", "attempts": []}},
        **{f"intent {v!r}": {"pending_intent": v} for v in ({}, [], False, 0, "", "x")},
        "intent without its approval request": {"pending_intent": {"request_id": "start-x-000001"}},
        "history dict": {"history": {"5-w0": PRIOR}},
        "history text": {"history": "5-w0"},
        "history row not a dict": {"history": [PRIOR, None]},
        "history row without outcome": {"history": [{k: v for k, v in PRIOR.items() if k != "outcome"}]},
        # review9: attempts of an otherwise valid active workflow, and every history row (not only the last).
        **{f"stopped with attempts {v!r}": {"active": {"workflow_id": "5-w1", "state": "stopped", "attempts": v}}
           for v in ([None], ["unreadable"], "unreadable", None, [{}], [[]], {"0": {}})},
        "stopped without attempts": {"active": {"workflow_id": "5-w1", "state": "stopped"}},
        **{f"stopped with an attempt {label}": {"active": {"workflow_id": "5-w1", "state": "stopped",
                                                           "attempts": [attempt]}}
           for label, attempt in (
               ("without run id", {"node": "implement", "role": "writer", "task_id": "5", "state": "recorded"}),
               ("of another task", {"node": "implement", "role": "writer", "task_id": "6", "run_id": "5-r",
                                    "state": "recorded"}),
               ("with an integer task id", {"node": "implement", "role": "writer", "task_id": 5, "run_id": "5-r",
                                            "state": "recorded"}),
               ("with a text exit code", {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-r",
                                          "state": "recorded", "exit_code": "0"}),
               ("with a boolean exit code", {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-r",
                                             "state": "failed", "exit_code": True}),
               ("refused without an exit code", {"node": "implement", "role": "writer", "task_id": "5",
                                                 "run_id": "5-r", "state": "refused"}),
               ("in an unknown state", {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-r",
                                        "state": "finished"}))},
        "stopped with one run id twice": {"active": {"workflow_id": "5-w1", "state": "stopped", "attempts": [
            {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-r", "state": "not_launched"}] * 2}},
        "an empty earlier history row": {"history": [{}, PRIOR]},
        "an earlier history row without workflow id": {"history": [
            {k: v for k, v in PRIOR.items() if k != "workflow_id"}, PRIOR]},
        "an earlier history row with an empty outcome": {"history": [{**PRIOR, "outcome": ""}, PRIOR]},
        "an earlier history row with a newline cancellation id": {"history": [
            {**PRIOR, "cancellation": {"request_id": "cancel-000000000001\n", "requested_at": NOW}}, PRIOR]},
        "a valid active beside a bad earlier history row": {
            "active": {"workflow_id": "5-w1", "state": "awaiting_gate", "attempts": []}, "history": [{}, PRIOR]},
        # review10: a quiescent workflow whose attempt is still in flight never shows its quiescent label, and
        # every history row's attempts and cancellation time follow the shared schema.
        **{f"{state} with an attempt {label}": {"active": {"workflow_id": "5-w1", "state": state,
                                                          "attempts": SETTLED[:1] + [attempt]}}
           for state in ("stopped", "awaiting_gate", "dispatch_pending") for label, attempt in IN_FLIGHT.items()},
        **{f"active in the unknown state {v!r}": {"active": {"workflow_id": "5-w1", "state": v, "attempts": []}}
           for v in ("running", "completed", "cancelled")},
        **{f"history row {label}": {"history": [PRIOR_ROW, row]} for label, row in BAD_HISTORY_ROWS.items()},
        **{f"earlier history row {label}": {"history": [row, PRIOR_ROW]} for label, row in BAD_HISTORY_ROWS.items()},
        # review11: one workflow id is in history at most once and never also the active workflow's.
        "two history rows of one workflow": {"history": [PRIOR_ROW, PRIOR_ROW]},
        "an active workflow already in history": {
            "active": {"workflow_id": "5-w0", "state": "stopped", "attempts": []}, "history": [PRIOR_ROW]},
        **{f"{outcome} history row with an attempt {label}": {"history": [
            {**PRIOR_ROW, "outcome": outcome, "attempts": SETTLED[:1] + [attempt],
             **({"cancellation": OLD_CANCEL} if outcome == "cancelled" else {})}]}
           for outcome in te.TERMINAL_OUTCOMES for label, attempt in IN_FLIGHT.items()},
    }

    # Positive boundaries: consistent, well-formed evidence keeps its own label (and no reassurance it cannot prove).
    GOOD = {
        "stopped with settled attempts": ({"active": {"workflow_id": "5-w1", "state": "stopped",
                                                      "attempts": SETTLED}}, "stopped", "stopped before the next phase"),
        "awaiting_gate with settled attempts": ({"active": {"workflow_id": "5-w1", "state": "awaiting_gate",
                                                            "attempts": SETTLED}}, "awaiting_gate", None),
        "dispatch_pending resumed after settled attempts": ({"active": {"workflow_id": "5-w1",
                                                                        "state": "dispatch_pending",
                                                                        "attempts": SETTLED}}, "pending", None),
        "completed with settled attempts": ({"history": [{**PRIOR_ROW, "attempts": SETTLED}]}, "completed", None),
        "cancelled with an aware cancellation time": ({"history": [
            {**PRIOR_ROW, "outcome": "superseded"}, {**PRIOR_ROW, "outcome": "launch_failed", "workflow_id": "5-w1"},
            {**PRIOR_ROW, "outcome": "cancelled", "workflow_id": "5-w2", "attempts": SETTLED,
             "cancellation": {**OLD_CANCEL, "requested_at": "2026-10-28T02:00:00.123+02:00"}}]},
            "cancelled", "cancelled"),
    }

    def test_board_and_cancel_show_recovery_required_never_idle_or_a_past_outcome(self):
        for n, (label, parts) in enumerate(self.CASES.items()):
            with self.subTest(label):
                self.write(todo_ticket())
                self.ledger_with(**parts)
                path = te.Ledger(self.workflow, 5).path
                raw = path.read_bytes()
                status, payload = self.call("GET", "/api/board")
                self.assertEqual(status, 200, payload)
                done = payload["counts"]["Done"]
                view = {c["id"]: c for c in payload["cards"]}[5]["execution"]
                self.assertEqual(view["state"], "recovery_required", view)
                self.assertEqual(path.read_bytes(), raw)  # never rewritten
                status, body = self.cancel(request_id=f"cancel-proj-{n:06d}")
                self.assertEqual(status, 202, body)
                self.assertEqual(body["outcome"], "pending", body)
                self.assertEqual(body["card"]["execution"]["state"], "recovery_required", body["card"]["execution"])
                self.assertTrue(body["card"]["cancellation"]["pending"])
                self.pending()
                payload = self.payload()
                card = {c["id"]: c for c in payload["cards"]}[5]
                self.assertEqual(card["execution"]["state"], "recovery_required")
                self.assertEqual(payload["counts"]["Done"], done)
                self.assertEqual((self.dispatched, self.launches), ([], []))
                # Only the cancellation barrier may be added; the evidence itself is kept exactly as it was.
                before, after = json.loads(raw), json.loads(path.read_bytes())
                if isinstance(after, dict) and "cancel" in after:
                    self.assertEqual({k: v for k, v in after.items() if k not in ("cancel", "revision")},
                                     {k: v for k, v in before.items() if k != "revision"})
                else:
                    self.assertEqual(path.read_bytes(), raw)
                self.assertNotIn("cancellations", after)

    def test_consistent_evidence_keeps_its_own_label(self):
        for label, (parts, state, text) in self.GOOD.items():
            with self.subTest(label):
                self.write(todo_ticket())
                self.ledger_with(**parts)
                raw = te.Ledger(self.workflow, 5).path.read_bytes()
                view = {c["id"]: c for c in self.payload()["cards"]}[5]["execution"]
                self.assertEqual(view["state"], state, view)
                self.assertEqual(view["label"], text or te.LABELS[state])
                self.assertNotIn("nothing of it runs", view["label"])
                self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), raw)
                self.assertEqual((self.dispatched, self.launches), ([], []))

    # Ledgers Ledger.load refuses: the card's recovery view, never a reason to hide the recorder's proof.
    UNREADABLE = {"invalid JSON": b"{not json", "a JSON list": b"[]\n", "not UTF-8": b"\xff\xfe\x00",
                  "another kind": json.dumps({"kind": "other", "task_id": 5}).encode(),
                  "another task's ledger": json.dumps({"kind": te.LEDGER_KIND, "task_id": 6}).encode()}

    def test_an_unreadable_ledger_keeps_a_confirmed_live_run_running(self):
        from test_task_kickoff import recorder_alive, running_record
        running_record(self.runs, 5, "5-writer-live")
        path = te.Ledger(self.workflow, 5).path
        path.parent.mkdir(parents=True, exist_ok=True)
        for n, (label, raw) in enumerate(self.UNREADABLE.items()):
            with self.subTest(label):
                self.write(todo_ticket())
                path.write_bytes(raw)
                with recorder_alive(5, "5-writer-live"):
                    payload = self.payload()
                    done = payload["counts"]["Done"]
                    view = {c["id"]: c for c in payload["cards"]}[5]["execution"]
                    self.assertEqual((view["state"], view["run_id"]), ("running", "5-writer-live"), view)
                    self.assertIn("execution ledger", view["ledger_problem"])
                    status, body = self.cancel(request_id=f"cancel-unread-{n:06d}")
                    self.assertEqual(self.payload()["counts"]["Done"], done)
                self.assertEqual((status, body["outcome"]), (202, "pending"), body)
                self.assertEqual(body["card"]["execution"]["state"], "running", body["card"]["execution"])
                self.assertIn("execution ledger", body["card"]["execution"]["ledger_problem"])
                self.assertIn("5-writer-live", " ".join(body["reasons"]))
                self.pending()
                self.assertEqual(path.read_bytes(), raw)  # never rewritten or replaced
                self.assertEqual((self.dispatched, self.launches), ([], []))

    def test_an_unreadable_ledger_keeps_unestablished_activity_uncertain(self):
        from test_task_kickoff import running_record
        path = te.Ledger(self.workflow, 5).path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.write(todo_ticket())
        path.write_bytes(self.UNREADABLE["invalid JSON"])
        view = {c["id"]: c for c in self.payload()["cards"]}[5]["execution"]  # no activity: recovery
        self.assertEqual(view["state"], "recovery_required", view)
        self.assertIn("execution ledger", view["ledger_problem"])
        running_record(self.runs, 5, "5-writer-elsewhere", host="another-host")
        view = {c["id"]: c for c in self.payload()["cards"]}[5]["execution"]
        self.assertEqual((view["state"], view["run_id"]), ("uncertain", "5-writer-elsewhere"), view)
        self.assertIn("execution ledger", view["ledger_problem"])
        status, body = self.cancel(request_id="cancel-unread-uncert1")
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertEqual(body["card"]["execution"]["state"], "uncertain")
        self.pending()
        self.assertEqual(path.read_bytes(), self.UNREADABLE["invalid JSON"])
        self.assertEqual((self.dispatched, self.launches), ([], []))

    def test_no_workflow_label_claims_nothing_runs(self):
        self.assertFalse([k for k, v in te.LABELS.items() if "nothing" in v])

    def test_a_confirmed_live_run_still_shows_running_beside_a_malformed_active(self):
        from test_task_kickoff import recorder_alive, running_record
        running_record(self.runs, 5, "5-writer-live")
        for label, parts in (("empty active", {"active": {}}),
                             ("bad attempt", {"active": {"workflow_id": "5-w1", "state": "stopped",
                                                         "attempts": [None]}}),
                             ("bad earlier history row", {"history": [{}, self.PRIOR]}),
                             ("stopped with an invoking attempt", {"active": {
                                 "workflow_id": "5-w1", "state": "stopped",
                                 "attempts": [IN_FLIGHT["invoking (reserved, not returned)"]]}}),
                             ("history row attempts [None]", {"history": [BAD_HISTORY_ROWS["attempts [None]"]]}),
                             ("history row cancellation time 'unknown'", {"history": [
                                 BAD_HISTORY_ROWS["cancellation requested_at 'unknown'"]]})):
            with self.subTest(label):
                self.write(todo_ticket())
                self.ledger_with(**parts)
                raw = te.Ledger(self.workflow, 5).path.read_bytes()
                with recorder_alive(5, "5-writer-live"):
                    view = {c["id"]: c for c in self.payload()["cards"]}[5]["execution"]
                self.assertEqual(view["state"], "running", view)
                self.assertEqual(te.Ledger(self.workflow, 5).path.read_bytes(), raw)


class NoLedgerGeneration(CancelFixture):
    """review9 P1: the stored cancellation generation is checked whether or not the task has a ledger."""

    GOOD = {"state": "requested", "request_id": "cancel-000000000001", "requested_at": NOW, "requested_by": "t",
            "reason": None, "previous_status": "READY", "previous_stage": "Next"}

    def barrier(self, record: dict) -> None:
        doc = todo_ticket()
        doc["lifecycle"] = {**(doc.get("lifecycle") or {}), "cancellation": record}
        doc["board"] = {"stage": "Next", "revision": 2}
        self.write(doc)

    def without(self, key: str) -> dict:
        return {k: v for k, v in self.GOOD.items() if k != key}

    def test_an_unusable_stored_generation_stays_pending_without_a_ledger(self):
        cases = {
            **{f"request id {v!r}": {**self.GOOD, "request_id": v}
               for v in ("cancel-000000000001\n", "cancel-000000000001 ", "", "short", "c" * 81, None, 12345678,
                         ["cancel-000000000001"], {"id": "cancel-000000000001"}, True)},
            "request id missing": self.without("request_id"),
            **{f"requested_at {v!r}": {**self.GOOD, "requested_at": v}
               for v in ("", "yesterday", "2026-10-29T00:00:00", None, 0, ["2026-10-29T00:00:00Z"],
                         {"at": NOW}, NOW + "\n")},
            "requested_at missing": self.without("requested_at"),
        }
        ledger_path = te.Ledger(self.workflow, 5).path
        done = self.payload()["counts"]["Done"]
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()
        for n, (label, record) in enumerate(cases.items()):
            with self.subTest(label):
                self.barrier(record)
                raw = self.path(5).read_bytes()
                result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                self.assertIn("the ticket's cancellation request", " ".join(result["reasons"]))
                status, payload = self.call("GET", "/api/board")  # the board read retry
                self.assertEqual(status, 200, payload)
                card = {c["id"]: c for c in payload["cards"]}[5]
                self.assertTrue(card["cancellation"]["pending"])
                self.assertEqual(payload["counts"]["Done"], done)
                status, body = self.cancel(request_id=f"cancel-noledger-{n:04d}", revision=0)  # HTTP retry
                self.assertEqual((status, body["outcome"]), (202, "pending"), body)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision", "0",
                                     "--request-id", f"cli-noledger-{n:04d}", "--json"])
                self.assertEqual(code, 0, err.getvalue())
                self.assertEqual(json.loads(out.getvalue())["outcome"], "pending")
                self.pending()
                self.assertEqual(self.path(5).read_bytes(), raw)  # unchanged: nothing trimmed or replaced
                self.assertFalse(ledger_path.exists())  # no ledger or journal is created
                self.assertEqual((self.dispatched, self.launches), ([], []))
        # A well-formed stored generation without a ledger still finalizes, once.
        self.barrier(dict(self.GOOD))
        self.payload()
        self.final()
        self.assertEqual(self.actions().count("cancel_final"), 1)
        self.assertFalse(ledger_path.exists())

    def test_a_new_valid_idle_cancel_still_finalizes_and_invalid_input_writes_nothing(self):
        self.write(todo_ticket())
        raw = self.path(5).read_bytes()
        for value in ("cancel-000000000001\n", ["cancel-000000000001"], None):
            with self.subTest(value=value):
                self.assertEqual(self.cancel(request_id=value, revision=1)[0], 400)
                self.assertEqual(self.path(5).read_bytes(), raw)
        status, body = self.cancel(revision=1)
        self.assertEqual((status, body["outcome"]), (200, "cancelled"), body)
        self.final()
        self.assertFalse(te.Ledger(self.workflow, 5).path.exists())


class BoundAttemptRetryRecords(RetryFixture):
    def test_a_not_launched_bound_attempt_with_a_new_record_stays_pending(self):
        binding = self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good = json.loads(ledger_path.read_bytes())
        ghost = {**binding["attempts"][-1], "node": "review-2", "run_id": "5-w1-review-2-ghost",
                 "state": "not_launched", "exit_code": None, "returned_at": None}
        attempts = binding["attempts"] + [ghost]
        ledger = {**good, "history": [{**good["history"][0], "attempts": attempts}],
                  "cancellations": [{**good["cancellations"][0], "binding": {**binding, "attempts": attempts}}]}
        ledger_path.write_text(json.dumps(ledger))
        for suffix in (".stream.jsonl", ".json"):
            with self.subTest(suffix):
                path = self.runs / f"{ghost['run_id']}{suffix}"
                path.write_text("{}\n" if suffix == ".stream.jsonl" else json.dumps(genuine_record(ghost["run_id"])))
                self.retry_stays_pending(ghost["run_id"])
                path.unlink()  # the test removes its own fixture
        self.settles()

    def test_cli_retry_rechecks_the_bound_attempts(self):
        runs = self.repo / ".direct-runs"  # the CLI's configured runs directory in this fixture project
        runs.mkdir()
        self.run_to_gate(runs)
        self.before = {"done": self.payload()["counts"]["Done"], "launches": list(self.launches),
                       "dispatched": list(self.dispatched)}

        def cli_cancel(request_id: str) -> dict:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--project", str(self.repo), "task", "cancel", "5", "--expected-revision",
                                 str(self.ticket(5)["board"]["revision"]), "--request-id", request_id, "--json"])
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())
        with self.failing_ticket_write():
            self.assertEqual(cli_cancel("cli-cancel-000001")["outcome"], "pending")
        binding = self.ledger()["cancellations"][0]["binding"]
        path = self.record(binding["attempts"][1], runs)
        raw = path.read_bytes()
        path.unlink()
        result = cli_cancel("cli-cancel-000002")
        self.assertEqual(result["outcome"], "pending", result)
        self.assertIn(binding["attempts"][1]["run_id"], " ".join(result["reasons"]))
        path.write_text(json.dumps({**json.loads(raw), "task_id": "6"}))
        result = cli_cancel("cli-cancel-000003")
        self.assertEqual(result["outcome"], "pending", result)
        self.pending()
        self.assertUnchangedExecution()
        path.write_bytes(raw)
        self.assertEqual(cli_cancel("cli-cancel-000004")["outcome"], "cancelled")
        self.final()
        self.assertUnchangedExecution()
        self.assertEqual(self.ticket(5)["lifecycle"]["cancellation"]["request_id"], "cli-cancel-000001")
        self.assertEqual(path.read_bytes(), raw)


MALFORMED_EXIT_CODES = ["0", "1", "garbage", "", [], [1], {}, {"code": 1}, True, False, 1.0, 0.0, 127.0]


class ExitCodeProof(RetryFixture):
    """review8 P1: only a genuine int exit code (never bool/float/text/container) proves anything."""

    REFUSED = {"node": "implement", "role": "writer", "task_id": "5", "run_id": "5-w1-implement-refused",
               "provider": "claude", "model": "fixture-model", "argv": ["claude"], "state": "refused",
               "at": START, "invoked_at": START, "exit_code": 2, "returned_at": START}

    def test_check_record_requires_a_genuine_int_exit_code(self):
        attempt = dict(self.REFUSED)
        for code in MALFORMED_EXIT_CODES:
            with self.subTest(code=code):  # no record and no files: only the exit code could prove a refusal
                kind, why = te.check_record(None, attempt, self.runs, code)
                self.assertEqual(kind, "invalid", why)
                self.assertIn("malformed", why)
        for code in (2, 1, -9, 255):
            with self.subTest(code=code):
                self.assertEqual(te.check_record(None, attempt, self.runs, code)[0], "refused")
        self.assertEqual(te.check_record(None, attempt, self.runs, None)[0], "incomplete")
        self.assertEqual(te.check_record(None, attempt, self.runs, 0)[0], "incomplete")

    def test_check_record_rejects_malformed_codes_beside_a_genuine_record(self):
        self.run_to_gate(self.runs)
        attempt = self.ledger()["active"]["attempts"][0]
        record = te._read_record(self.runs, attempt["run_id"])
        self.assertEqual(te.check_record(record, attempt, self.runs, 0)[0], "success")
        self.assertEqual(te.check_record(record, attempt, self.runs, None)[0], "success")
        for code in MALFORMED_EXIT_CODES:
            with self.subTest(attempt_code=code):
                self.assertEqual(te.check_record(record, attempt, self.runs, code)[0], "invalid")
        cli_outcome = record["outcome"]["cli"]
        for code in (False, True, "0", 0.0, "null", []):
            with self.subTest(record_code=code):
                forged = {**record, "outcome": {**record["outcome"], "cli": {**cli_outcome, "exit_code": code}}}
                self.assertEqual(te.check_record(forged, attempt, self.runs, None)[0], "invalid")

    def test_every_settled_state_rejects_a_malformed_exit_code_in_the_shared_shape(self):
        base = {k: v for k, v in self.REFUSED.items() if k != "exit_code"}
        for state in tcx.SETTLED_ATTEMPTS:
            for code in MALFORMED_EXIT_CODES:
                with self.subTest(state=state, code=code):
                    problem = tcx._attempt_shape_problem({**base, "state": state, "exit_code": code}, 0, 5)
                    self.assertIn("malformed exit code", problem or "")
        allowed = {"not_launched": [None], "launch_failed": [None, 127], "refused": [1, 2, -9],
                   "recorded": [None, 0, 1], "no_verdict": [None, 0], "failed": [None, 0, 3]}
        for state, codes in allowed.items():
            for code in codes:
                with self.subTest(allowed=state, code=code):
                    self.assertIsNone(tcx._attempt_shape_problem({**base, "state": state, "exit_code": code}, 0, 5))
        for state, code in (("not_launched", 0), ("not_launched", 1), ("launch_failed", 1), ("refused", 0),
                            ("refused", None)):
            with self.subTest(contradiction=state, code=code):
                self.assertIn("never has", tcx._attempt_shape_problem({**base, "state": state, "exit_code": code},
                                                                     0, 5) or "")
        missing = tcx._attempt_shape_problem(base | {"state": "refused"}, 0, 5)  # no exit code key: None
        self.assertIn("never has", missing or "")

    def start_refused(self, code) -> Path:
        """5-w1 stopped with one refused attempt (no recorder files) carrying `code`; only it decides."""
        self.dispatch_nothing()
        self.write(todo_ticket())
        self.assertEqual(self.start()[1]["outcome"], "dispatched")
        self.before = {"done": self.payload()["counts"]["Done"], "launches": [], "dispatched": list(self.dispatched)}
        ledger_path = te.Ledger(self.workflow, 5).path
        ledger = json.loads(ledger_path.read_bytes())
        ledger["active"] = {**ledger["active"], "state": "stopped", "attempts": [{**self.REFUSED, "exit_code": code}]}
        ledger_path.write_text(json.dumps(ledger))
        return ledger_path

    def test_a_malformed_initial_exit_code_stays_pending_through_every_shared_path(self):
        ledger_path = self.start_refused("0")
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()
        evidence = sorted(p.name for p in self.runs.iterdir())
        first = True
        for code in MALFORMED_EXIT_CODES + ["missing"]:
            with self.subTest(code=code):
                ledger = json.loads(ledger_path.read_bytes())
                attempt = {**self.REFUSED, "exit_code": code}
                if code == "missing":
                    attempt.pop("exit_code")
                ledger["active"]["attempts"] = [attempt]
                ledger_path.write_text(json.dumps(ledger))
                status, body = self.cancel(revision=self.ticket(5)["board"]["revision"] if first else 0)
                first = False
                self.assertEqual((status, body["outcome"]), (202, "pending"), body)
                needle = "never has" if code == "missing" else "malformed exit code"
                self.assertIn(needle, " ".join(body["reasons"]))  # the exit-code guard itself decides
                mutated = ledger_path.read_bytes()
                result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                card = {c["id"]: c for c in self.payload()["cards"]}[5]
                self.assertTrue(card["cancellation"]["pending"])
                self.assertEqual(self.cli_cancel("cli-exitcode-00001")["outcome"], "pending")
                self.pending()
                self.assertEqual(ledger_path.read_bytes(), mutated)
                self.assertNotIn("cancellations", self.ledger())
                self.assertEqual(sorted(p.name for p in self.runs.iterdir()), evidence)
                self.assertEqual((self.launches, self.payload()["counts"]["Done"]), ([], self.before["done"]))
        # A genuine nonzero int refusal is still cancellable, once.
        ledger = json.loads(ledger_path.read_bytes())
        ledger["active"]["attempts"] = [{**self.REFUSED, "exit_code": 2}]
        ledger_path.write_text(json.dumps(ledger))
        self.payload()
        self.final()
        ledger = self.ledger()
        self.assertEqual(len(ledger["cancellations"]), 1)
        self.assertEqual(ledger["history"][-1]["attempts"][0]["exit_code"], 2)
        self.assertEqual(self.actions().count("cancel_final"), 1)

    def test_a_malformed_bound_exit_code_after_a_partial_write_stays_pending(self):
        ledger_path = self.start_refused(2)
        with self.failing_ticket_write():
            status, body = self.cancel()
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("ticket could not be written", " ".join(body["reasons"]))
        good = json.loads(ledger_path.read_bytes())
        self.assertEqual(good["cancellations"][0]["binding"]["attempts"][0]["exit_code"], 2)
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()
        for code in MALFORMED_EXIT_CODES:
            with self.subTest(code=code):
                # Binding and history stay consistent with each other: only the exit code is malformed.
                attempts = [{**self.REFUSED, "exit_code": code}]
                ledger = {**good, "history": [{**good["history"][0], "attempts": attempts}],
                          "cancellations": [{**good["cancellations"][0],
                                             "binding": {**good["cancellations"][0]["binding"],
                                                         "attempts": attempts}}]}
                ledger_path.write_text(json.dumps(ledger))
                self.retry_stays_pending("malformed exit code", journal=False)
                self.assertEqual(self.cli_cancel("cli-exitbound-0001")["outcome"], "pending")
                self.assertEqual(len(self.ledger()["cancellations"]), 1)
        ledger_path.write_text(json.dumps(good))
        self.payload()
        self.final()
        self.assertEqual(len(self.ledger()["cancellations"]), 1)
        self.assertEqual(self.actions().count("cancel_final"), 1)
        self.assertEqual(self.launches, [])


INVALID_REQUEST_IDS = ["cancel-000000000001\n", "cancel-000000000001\r\n", " cancel-000000000001",
                       "cancel-000000000001 ", "-cancel-00000001", "short", "c" * 81, "cancel/00000001", "",
                       "cancel-ünicode-01"]


class RequestIdentity(RetryFixture):
    """review8 P2: one full-string request-id rule for intake and every stored identity."""

    def test_the_helper_is_full_string(self):
        for value in INVALID_REQUEST_IDS + [None, 12345678, ["cancel-000000000001"]]:
            with self.subTest(value=value):
                self.assertFalse(tcx.valid_request_id(value))
        for value in ("cancel-000000000001", "c" * 80, "a1234567", "cli-0123456789abcdef"):
            self.assertTrue(tcx.valid_request_id(value))

    def test_invalid_new_request_ids_are_refused_before_any_write(self):
        self.write(todo_ticket())
        raw = self.path(5).read_bytes()
        for value in INVALID_REQUEST_IDS:
            with self.subTest(value=value):
                status, body = self.cancel(request_id=value, revision=1)
                self.assertEqual(status, 400, body)
                if value:  # an empty --request-id means "generate one" in the CLI
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        try:
                            code = cli.main(["--project", str(self.repo), "task", "cancel", "5",
                                             "--expected-revision", "1", f"--request-id={value}", "--json"])
                        except SystemExit as exc:  # argparse refusing the value is a refusal too
                            code = exc.code
                    self.assertNotEqual(code, 0)
                with self.assertRaises(store.StoreError):
                    tcx.request_cancellation(self.board_obj(), 5, request_id=value, expected_revision=1, actor="t",
                                             now=NOW, runs_dir=self.runs)
                self.assertEqual(self.path(5).read_bytes(), raw)  # no barrier, no history
        self.assertFalse(te.Ledger(self.workflow, 5).path.exists())

    def test_invalid_stored_identities_stay_pending_and_are_kept(self):
        self.partial()
        ledger_path = te.Ledger(self.workflow, 5).path
        good_ledger, good_ticket = json.loads(ledger_path.read_bytes()), self.ticket(5)
        entry, row = good_ledger["cancellations"][0], good_ledger["history"][0]
        rid = entry["request_id"]
        cli_runs = self.repo / ".direct-runs"
        cli_runs.mkdir()

        def ticket_with(value):
            doc = json.loads(json.dumps(good_ticket))
            doc["lifecycle"]["cancellation"]["request_id"] = value
            return doc
        cases = {}
        for bad in ("cancel-old-0001\n", rid + "\n", "c" * 81, " " + rid):
            cases[f"journal entry {bad!r}"] = (good_ticket, {**good_ledger, "cancellations": [
                entry, {**entry, "request_id": bad}]}, "cannot be identified")
            cases[f"history identity {bad!r}"] = (good_ticket, {**good_ledger, "history": [
                {**row, "cancellation": {**row["cancellation"], "request_id": bad}}]}, "its cancellation request id")
            # The shared generation rule names the malformed bound id (it was once reported as an earlier one).
            cases[f"binding request id {bad!r}"] = (good_ticket, {**good_ledger, "cancellations": [
                {**entry, "binding": {**entry["binding"], "request_id": bad}}]}, "bound request id")
        for bad in (rid + "\n", "c" * 81):
            # The ticket's own identity (the barrier) with every stored copy left as it was.
            cases[f"current ticket request id {bad!r}"] = (ticket_with(bad), good_ledger, "request id")
            # Every copy consistently invalid: still pending, never normalized.
            cases[f"all copies {bad!r}"] = (ticket_with(bad), {
                **good_ledger, "cancellations": [{**entry, "request_id": bad,
                                                  "binding": {**entry["binding"], "request_id": bad}}],
                "history": [{**row, "cancellation": {**row["cancellation"], "request_id": bad}}]}, "request id")
        for n, (label, (ticket, ledger, needle)) in enumerate(cases.items()):
            with self.subTest(label):
                self.write(ticket)
                ledger_path.write_text(json.dumps(ledger))
                ticket_raw, ledger_raw = self.path(5).read_bytes(), ledger_path.read_bytes()
                result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                self.assertIn(needle, " ".join(result["reasons"]))
                status, payload = self.call("GET", "/api/board")
                self.assertEqual(status, 200, payload)
                self.assertTrue({c["id"]: c for c in payload["cards"]}[5]["cancellation"]["pending"])
                self.assertEqual(self.cancel(request_id=f"cancel-stored-{n:06d}", revision=0)[1]["outcome"],
                                 "pending")
                self.assertEqual(self.cli_cancel(f"cli-stored-{n:06d}")["outcome"], "pending")
                self.assertEqual((self.path(5).read_bytes(), ledger_path.read_bytes()), (ticket_raw, ledger_raw))
                self.assertEqual((self.launches, payload["counts"]["Done"]),
                                 (self.before["launches"], self.before["done"]))
        self.write(good_ticket)
        ledger_path.write_text(json.dumps(good_ledger))
        self.settles()


class ReopenArchivedDone(CancelFixture):
    def test_reopening_an_archived_done_task_makes_it_visible_in_todo_without_launching(self):
        self.write({**tl.graph_ticket(8, status="DONE"), "board": {"stage": "Done", "revision": 4, "archived": True}})
        before = self.ticket(8)
        status, body = self.call("POST", "/api/tasks/8/reopen", {"expected_revision": 4})
        self.assertEqual((status, body["card"]["board"]["stage"], body["card"]["board"]["archived"]),
                         (200, "Next", False), body)
        doc = self.ticket(8)
        self.assertEqual(doc["history"][:-1], before.get("history") or [])  # history kept
        self.assertEqual(doc["history"][-1]["action"], "reopen")
        card = {c["id"]: c for c in self.payload()["cards"]}[8]
        self.assertEqual((card["board"]["stage"], card["board"]["archived"]), ("Next", False))
        self.assertEqual((self.dispatched, self.launches), ([], []))
        self.assertFalse(te.Ledger(self.workflow, 8).path.exists())


@unittest.skipUnless(tl.JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class ReopenArchivedDonePage(CancelFixture):
    page = tl.LifecyclePage.page
    real = tl.LifecyclePage.real

    def test_a_reopened_archived_done_card_is_shown_in_todo(self):
        self.write({**tl.graph_ticket(8, status="DONE"), "board": {"stage": "Done", "revision": 4, "archived": True}})
        hidden = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["kanban"]
        self.assertNotIn("8", hidden["lanes"])
        self.call("POST", "/api/tasks/8/reopen", {"expected_revision": 4})
        shown = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["kanban"]
        self.assertIn("8", shown["lanes"])
        self.assertNotIn("Restore", shown["actions"]["8"])
        self.assertEqual(self.launches, [])


@unittest.skipUnless(tl.JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class CancelPage(CancelFixture):
    page = tl.LifecyclePage.page
    real = tl.LifecyclePage.real

    def test_cancel_asks_first_then_posts_once_and_shows_pending_and_final_feedback(self):
        self.write(todo_ticket())
        responses = self.real()
        pending_card = {**self.board()[5], "cancellation": {
            "state": "requested", "pending": True, "pending_reasons": ["a workflow worker is alive"],
            "limitation": store.FORCE_STOP_UNSUPPORTED, "action": tcx.PENDING_ACTION}}
        responses["/api/tasks/5/cancel"] = {"body": {
            "ok": True, "outcome": "pending", "reasons": ["a workflow worker is alive"],
            "limitation": store.FORCE_STOP_UNSUPPORTED, "card": pending_card}}
        shots = self.page("#kanban", responses, [
            {"snapshot": "before"}, {"click": '#lanes .card[data-id="5"] .cancel'}, {"snapshot": "pending"}])
        self.assertEqual(shots["before"]["kanban"]["actions"]["5"], ["Start", "Queue", "Inspect", "Cancel"])
        self.assertEqual(len(shots["pending"]["confirms"]), 1)
        self.assertIn("Force-stop is not supported", shots["pending"]["confirms"][0])
        cancel = [r for r in shots["pending"]["requests"] if r["path"] == "/api/tasks/5/cancel"]
        self.assertEqual(len(cancel), 1)
        self.assertEqual(sorted(cancel[0]["body"]), ["expected_revision", "request_id"])
        self.assertTrue(cancel[0]["body"]["request_id"].startswith("cancel-"))
        pending = shots["pending"]["kanban"]
        self.assertEqual(pending["actions"]["5"], ["Inspect"])  # nothing else while it settles
        self.assertIn("Cancellation pending", pending["flags"]["5"])
        self.assertIn("a workflow worker is alive", pending["cancellation"]["5"])
        self.assertIn("cancellation pending", shots["pending"]["status"]["text"])

    def test_a_declined_confirmation_sends_nothing(self):
        self.write(todo_ticket())
        source = {"confirm": False}
        shots = self._page_with(source, self.real(), [{"click": '#lanes .card[data-id="5"] .cancel'},
                                                      {"snapshot": "s"}])
        self.assertEqual(len(shots["s"]["confirms"]), 1)
        self.assertEqual([r for r in shots["s"]["requests"] if r["method"] == "POST"], [])

    def _page_with(self, extra: dict, responses: dict, steps: list) -> dict:
        import os
        import subprocess
        from test_companion_ui import HARNESS, NODE_PATH
        source = {"html": self.request("GET", "/")[1].decode(), "script": self.request("GET", "/app.js")[1].decode(),
                  "hash": "#kanban", "responses": responses, "steps": steps, **extra}
        done = subprocess.run(["node", str(HARNESS)], input=json.dumps(source), capture_output=True, text=True,
                              timeout=60, env={**os.environ, "NODE_PATH": NODE_PATH}, check=True)
        out = json.loads(done.stdout)
        self.assertEqual(out["errors"], [])
        return out["snapshots"]

    def test_archived_cards_offer_safe_actions_only(self):
        self.write(todo_ticket())
        self.cancel()
        self.call("POST", "/api/tasks/1/archive", {"expected_revision": 0})
        shots = self.page("#kanban", self.real(), [{"click": "#show-archived"}, {"snapshot": "s"}])
        kanban = shots["s"]["kanban"]
        self.assertEqual(kanban["actions"]["5"], ["Inspect", "Reopen"])  # archived Cancelled
        self.assertEqual(kanban["actions"]["1"], ["Inspect", "Reopen", "Restore"])  # archived Done
        self.assertIn("Cancelled", kanban["flags"]["5"])
        self.assertNotIn("Done", kanban["flags"]["5"])
        self.assertTrue(kanban["footer"])


@unittest.skipUnless(tl.JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class CardProjectionPage(CancelFixture):
    """Badges and the blocker row come only from recorded facts; the projection never writes."""

    page = tl.LifecyclePage.page
    real = tl.LifecyclePage.real

    def test_blocked_text_only_next_action_missing_blocker_and_structured_approval(self):
        # A Blocked card whose only record is a free-text board next action (no blocker, gate or request).
        self.write({**todo_ticket(40, status="BLOCKED"),
                    "board": {"stage": "Blocked", "revision": 1,
                              "next_action": "Waiting for the operator to confirm the release window"}})
        self.write({**todo_ticket(41, status="BLOCKED"), "board": {"stage": "Blocked", "revision": 1}})
        # A structured pending approval request (commit) on an In Progress task.
        # (An unmet required approval keeps its final review from being prepared alongside.)
        self.write(tl.graph_ticket(42, authorization={"granted": True}, required_approvals=["security"]))
        self.run_graph(42, finish_release=False)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--project", str(self.repo), "approval", "request", "42", "--action", "commit",
                             "--summary", "Verified and ready", "--evidence", "ev/report.md", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        raw = {p.name: p.read_bytes() for p in (self.workflow / "tickets").glob("*.json")}
        kanban = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["kanban"]
        text_only = kanban["blocker"]["40"]
        self.assertEqual((text_only["text"], text_only["source"], text_only["labelHidden"]),
                         ("Waiting for the operator to confirm the release window", "next_action_text", False))
        self.assertIn("no structured blocker, approval request or decision", text_only["title"])
        self.assertEqual(kanban["actions"]["40"], ["Inspect", "Cancel"])  # no fabricated approval controls
        self.assertEqual(kanban["approvalButtons"], 0)
        self.assertEqual((kanban["blocker"]["41"]["text"], kanban["blocker"]["41"]["source"]),
                         ("Blocker reason not recorded", "missing"))
        self.assertEqual(kanban["fields"]["41"]["next"], "Next action not recorded")
        self.assertEqual(kanban["actions"]["42"], ["Inspect", "Review", "Cancel"])
        # Cards with nothing blocking hide the row (and its label).
        self.assertIsNone(kanban["blocker"]["2"])
        for task_id in ("40", "41", "42"):
            self.assertNotIn("BLOCKED", kanban["flags"][task_id])  # no raw status badges
            self.assertNotIn("IMPLEMENTING", kanban["flags"][task_id])
        self.assertEqual({p.name: p.read_bytes() for p in (self.workflow / "tickets").glob("*.json")}, raw)

    def test_phase_badges_need_a_recorder_confirmed_role(self):
        from test_task_kickoff import recorder_alive, running_record
        unconfirmed = self.page("#kanban", self.real(), [{"snapshot": "s"}])["s"]["kanban"]
        self.assertIn("No confirmed run", unconfirmed["flags"]["2"])  # In Progress by label only
        self.assertNotIn("Implementing", unconfirmed["flags"]["2"])
        running_record(self.runs, 2, "2-live-writer", "writer")
        path = self.runs / "2-live-writer.json"
        record = json.loads(path.read_text())
        record["telemetry"]["last_event_at"] = record["snapshot_at"]
        path.write_text(json.dumps(record))
        with recorder_alive(2, "2-live-writer"):
            responses = self.real()
        confirmed = self.page("#kanban", responses, [{"snapshot": "s"}])["s"]["kanban"]
        self.assertIn("Implementing", confirmed["flags"]["2"])
        self.assertNotIn("No confirmed run", confirmed["flags"]["2"])
        self.assertIn("Recorder-confirmed run 2-live-writer", confirmed["flagTitles"]["2"]["Implementing"])


class WorkflowIdentity(RetryFixture):
    """review11 P2: the first commit refuses a workflow identity its retry could never attribute."""

    COLLISIONS = {
        "the active workflow's id in history": ([{**PRIOR_ROW, "workflow_id": "5-w1"}],
                                                "already appears in the ledger history"),
        "the active workflow's id in an earlier row": ([{**PRIOR_ROW, "workflow_id": "5-w1"}, PRIOR_ROW],
                                                       "already appears in the ledger history"),
        "the active workflow's id in a cancelled row": (
            [{**PRIOR_ROW, "workflow_id": "5-w1", "outcome": "cancelled", "cancellation": OLD_CANCEL}],
            "already appears in the ledger history"),
        "one historical workflow id twice": ([PRIOR_ROW, PRIOR_ROW], "appears in more than one ledger history row"),
    }

    def test_a_colliding_workflow_identity_stays_pending_and_the_valid_one_settles(self):
        self.run_to_gate(self.runs)  # genuine recorder records; the active workflow 5-w1 awaits the gate
        path = te.Ledger(self.workflow, 5).path
        self.before = {"done": self.payload()["counts"]["Done"], "launches": list(self.launches),
                       "dispatched": list(self.dispatched)}
        evidence = {p.name: p.read_bytes() for p in self.runs.iterdir()}
        cli_runs = self.repo / ".direct-runs"  # the CLI's configured runs directory: the same genuine records
        cli_runs.mkdir()
        for name, data in evidence.items():
            (cli_runs / name).write_bytes(data)
        for n, (label, (history, needle)) in enumerate(self.COLLISIONS.items()):
            with self.subTest(label):
                doc = {**json.loads(path.read_bytes()), "history": history}
                path.write_text(json.dumps(doc))
                with self.failing_ticket_write():  # never reached: nothing is committed for a collision
                    status, body = self.cancel() if n == 0 else self.cancel(revision=0)
                self.assertEqual((status, body["outcome"]), (202, "pending"), body)
                self.assertIn(needle, " ".join(body["reasons"]))
                self.assertNotIn("ticket could not be written", " ".join(body["reasons"]))
                self.assertEqual(body["card"]["execution"]["state"], "recovery_required", body["card"]["execution"])
                raw = path.read_bytes()
                kept = json.loads(raw)
                self.assertNotIn("cancellations", kept)  # no journal, no history row, no renamed workflow
                self.assertEqual({k: v for k, v in kept.items() if k not in ("cancel", "revision")},
                                 {k: v for k, v in doc.items() if k not in ("cancel", "revision")})
                result = tcx.finalize_cancellation(self.board_obj(), 5, actor="t", now=NOW,
                                                   proof=tcx.strict_proof(self.runs))
                self.assertEqual(result["outcome"], "pending", result)
                self.assertIn(needle, " ".join(result["reasons"]))
                self.assertEqual(self.cli_cancel(f"cli-ident-{n:06d}")["outcome"], "pending")
                payload = self.payload()
                card = {c["id"]: c for c in payload["cards"]}[5]
                self.assertEqual(card["execution"]["state"], "recovery_required", card["execution"])
                self.assertIn(needle, card["execution"]["reason"])
                self.assertTrue(card["cancellation"]["pending"])
                self.assertEqual(payload["counts"]["Done"], self.before["done"])
                self.pending()
                self.assertEqual(path.read_bytes(), raw)  # the retries wrote nothing
                self.assertEqual({p.name: p.read_bytes() for p in self.runs.iterdir()}, evidence)
                self.assertEqual((self.launches, self.dispatched),
                                 (self.before["launches"], self.before["dispatched"]))
        # The consistent ledger: the first commit (ticket write failing) journals once and its retry settles.
        path.write_text(json.dumps({**json.loads(path.read_bytes()), "history": []}))
        with self.failing_ticket_write():
            status, body = self.cancel(revision=0)
        self.assertEqual((status, body["outcome"]), (202, "pending"), body)
        self.assertIn("ticket could not be written", " ".join(body["reasons"]))
        ledger = self.ledger()
        self.assertEqual((len(ledger["cancellations"]), [h["workflow_id"] for h in ledger["history"]]),
                         (1, ["5-w1"]))
        self.assertEqual(ledger["cancellations"][0]["binding"]["workflow_id"], "5-w1")
        self.settles()
        self.assertEqual({p.name: p.read_bytes() for p in self.runs.iterdir()}, evidence)


if __name__ == "__main__":
    unittest.main()

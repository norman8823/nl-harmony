"""Worker access boundaries using the existing kickoff/recorder fixtures."""
import contextlib
import json
import os
import shlex
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from test_task_kickoff import WorkerFixture, te, claude_events, codex_events, verdict
from harmony import worker_readiness as wr, task_evidence, task_transition, phase_context


class Access(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.spec = {"version": 1, "project_root": str(self.root), "paths": [], "suites": [], "probes": []}

    def inspect(self):
        with contextlib.chdir(self.root):
            return wr.inspect(self.spec, collect=True)

    def test_claude_preflight_checks_the_exact_readiness_command_on_the_actual_role(self):
        settings = {"worker_readiness": 1, "roles": {role: {"provider": "claude"} for role in te.ROLES}}
        with mock.patch.object(te, "build_invocation", return_value=["claude", "--allowedTools", "Bash(other)"]):
            result = wr.before_model(None, "writer", settings, self.spec)
            self.assertEqual(result["checks"][0]["id"], "readiness-command")
            self.assertFalse(result["ok"])
        command = f"Bash({te.worker_readiness_command()})"
        with mock.patch.object(te, "build_invocation", return_value=["claude", "--allowedTools", command]):
            result = wr.before_model(None, "writer", settings, self.spec)
            self.assertTrue(result["ok"])
            self.assertEqual(result["checks"][0]["state"], "unknown")

    def test_checkpoint_evidence_or_command_unavailable_holds_before_import(self):
        for name in ("checkpoint.json", "evidence.json"):
            with self.subTest(name=name), mock.patch.object(wr, "_run") as run:
                self.spec["paths"] = [str(self.root / name)]
                result = self.inspect()
                self.assertFalse(result["ok"])
                run.assert_not_called()
        self.spec["paths"] = []
        self.spec["probes"] = [{"argv": ["/nonexistent/readiness"], "cwd": ".", "kind": "environment"}]
        self.assertFalse(self.inspect()["ok"])

    def test_snapshot_import_root_works_without_executing_unimplemented_test(self):
        (self.root / "snapshot_pkg").mkdir()
        (self.root / "snapshot_pkg/__init__.py").write_text("VALUE=42\n")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_snapshot.py").write_text(
            "import unittest\nimport snapshot_pkg\nclass Future(unittest.TestCase):\n"
            " def test_future(self):\n  raise AssertionError('not implemented')\n")
        self.spec["suites"] = [{"directory": "tests", "pattern": "test_snapshot.py"}]
        result = self.inspect()
        self.assertTrue(result["ok"], result)
        self.assertEqual(next(c for c in result["checks"] if c["id"] == "harness:0")["state"], "ok")
        (self.root / "snapshot_pkg/__init__.py").unlink()
        (self.root / "snapshot_pkg").rmdir()
        self.assertFalse(self.inspect()["ok"])

    def test_unavailable_fixture_does_not_import_harness_or_fallback(self):
        self.spec["probes"] = [{"argv": [sys.executable, "-c", "raise SystemExit(1)"],
                                "cwd": ".", "kind": "disposable_fixture"}]
        self.spec["suites"] = [{"directory": "tests", "pattern": "test_fixture.py"}]
        result = self.inspect()
        self.assertFalse(result["ok"])
        self.assertTrue(any(c["id"] == "disposable_fixture:0" for c in result["checks"]))
        self.assertFalse(any(c["id"].startswith("harness:") for c in result["checks"]))

    def test_successful_measurement_containing_data_failures_is_not_code_failure(self):
        self.spec["probes"] = [{"argv": [sys.executable, "-c", "print('data quality: FAIL; measured successfully')"],
                                "cwd": ".", "kind": "read_only_measurement"}]
        result = self.inspect()
        self.assertTrue(result["ok"], result)
        self.assertNotIn("data quality", json.dumps(result))  # no raw potentially sensitive output
        self.assertEqual(task_evidence._classify({}, {"exit_code": 0,
            "output": "Measured data quality: FAIL\nRan 1 test in 0.1s\n\nOK\n"})[0], "passed")

    def test_future_proof_import_is_unknown_and_still_required_after_implementation(self):
        self.spec["suites"] = [{"directory": "tests", "pattern": "test_future.py", "creates": ["Future.test_new"]}]
        result = self.inspect()
        self.assertTrue(result["ok"], result)
        self.assertEqual(next(c for c in result["checks"] if c["id"] == "harness:0")["state"], "unknown")

    def captured(self, events):
        path = self.root / "run.stream.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        return wr.captured({"stream_path": str(path), "role": "writer"}, "python3 probe.py", self.spec)

    def proof_events(self, *, ok=True, sha=None):
        result = {"version": 1, "spec_sha": sha or wr.identity(self.spec), "ok": ok,
                  "checks": [{"id": name, "state": "ok"} for name in ("cwd", "interpreter", "temporary-files")]}
        return [{"type": "item.completed", "item": {"type": "command_execution", "command": "python3 probe.py",
                 "status": "completed", "exit_code": 0, "aggregated_output": wr.MARK + json.dumps(result)}}]

    def test_only_captured_matching_successful_command_proves_worker_access(self):
        self.assertIsNotNone(self.captured(self.proof_events()))
        self.assertIsNone(self.captured(self.proof_events(ok=False)))
        self.assertIsNone(self.captured(self.proof_events(sha="different-environment")))
        prose = self.proof_events()[0]["item"]["aggregated_output"]
        self.assertIsNone(self.captured(codex_events(prose)))
        edited = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "edit",
                  "name": "Edit", "input": {"file_path": "app.py"}}]}},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "edit", "content": "updated"}]}}]
        self.assertIsNone(self.captured(edited + self.proof_events()))
        shell_write = {"type": "item.completed", "item": {"type": "command_execution", "command": "touch app.py",
                       "status": "completed", "exit_code": 0, "aggregated_output": ""}}
        self.assertIsNone(self.captured([shell_write] + self.proof_events()))
        self.assertIsNone(self.captured([{"type": "item.completed", "item": {"type": "file_change", "changes": []}}]
                                       + self.proof_events()))

    def test_real_codex_shell_wrapper_preserves_exact_command_and_rejects_compounds(self):
        events = self.proof_events()
        events[0]["item"]["command"] = "/bin/zsh -lc " + shlex.quote("python3 probe.py")
        self.assertIsNotNone(self.captured(events))
        events[0]["item"]["command"] = "/bin/zsh -lc " + shlex.quote("touch app.py; python3 probe.py")
        self.assertIsNone(self.captured(events))
        events[0]["item"]["command"] = "/bin/bash -c " + shlex.quote("python3 probe.py && touch app.py")
        self.assertIsNone(self.captured(events))

    def test_creates_does_not_hide_existing_harness_dependency_failure(self):
        (self.root / "tests").mkdir()
        (self.root / "tests/test_future.py").write_text("import missing_dependency_xyz\n")
        self.spec["suites"] = [{"directory": "tests", "pattern": "test_future.py", "creates": ["Future.test_new"]}]
        self.assertFalse(self.inspect()["ok"])

    def test_direct_checkpoint_fallback_does_not_rewrite_historical_failure(self):
        historical = phase_context.retrieval(5) + " failed with PermissionError"
        view = {"checkpoint": {"revision": 1}, "handoff": {"failed_approaches": [historical]}}
        context = phase_context.build(None, 5, "writer", {"id": 5}, view=view, read_checkpoint=False,
                                      checkpoint_path="/canonical/checkpoints/5.json")
        self.assertIn(historical, context["note"])
        self.assertIn("Complete: read canonical checkpoint file `/canonical/checkpoints/5.json`", context["note"])

    def test_actual_worker_does_not_implicitly_import_database_hooks(self):
        (self.root / "tests").mkdir()
        (self.root / "tests/test_db.py").write_text("raise RuntimeError('database import hook must not run')\n")
        self.spec["suites"] = [{"directory": "tests", "pattern": "test_db.py"}]
        with contextlib.chdir(self.root):
            result = wr.inspect(self.spec)
        self.assertTrue(result["ok"])
        self.assertEqual(next(c for c in result["checks"] if c["id"] == "harness-imports")["state"], "unknown")

    def test_known_database_harness_requires_explicit_disposable_fixture_probe(self):
        tests = self.root / "tests"; tests.mkdir()
        (tests / "test_metrics_db.py").write_text("from sqlalchemy import create_engine\nURL='postgresql://fixture'\n")
        suites = [{"directory": "tests", "pattern": "test_metrics_db.py"}]
        self.assertEqual(wr.fixture_signals(self.root, suites), ["tests/test_metrics_db.py"])
        self.spec["requires"] = ["disposable_fixture"]
        self.spec["probes"] = [{"kind": "read_only_measurement", "cwd": ".", "argv": [sys.executable, "-c", "pass"]}]
        self.assertFalse(self.inspect()["ok"])  # production measurement is not a fixture
        self.spec["probes"] = [{"kind": "disposable_fixture", "cwd": ".", "argv": [sys.executable, "-c", "pass"]}]
        self.assertTrue(self.inspect()["ok"])


class WorkerBoundary(WorkerFixture):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(te, "WORKER_READINESS_VERSION", 1)
        patch.start(); self.addCleanup(patch.stop)
        probe = mock.patch.object(te, "WORKER_PROBE", return_value={"ok": True, "basis": "simulated", "checks": []})
        self.probe = probe.start(); self.addCleanup(probe.stop)

    def test_model_free_failure_stops_without_paid_phase(self):
        self.claim()
        self.probe.return_value = {"ok": False, "checks": [{"id": "fixture", "state": "problem", "detail": "fixture unavailable"}]}
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "stopped")
        self.assertEqual(calls, [])
        self.assertIn("fixture unavailable", self.ledger()["active"]["reason"])
        self.assertEqual(self.graph()["nodes"][0]["state"], "pending")

    def test_missing_actual_worker_proof_is_environment_hold_not_completed_implementation(self):
        self.claim()
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke), "stopped")
        self.assertEqual([c["role"] for c in calls], ["writer"])
        self.assertEqual(self.graph()["nodes"][0]["state"], "failed")
        self.assertFalse(self.graph()["nodes"][0]["run_ids"])
        self.assertFalse(self.ledger()["active"].get("recovery", {}).get("correction_rounds"))
        self.assertIn("Canonical checkpoint file", calls[0]["prompt"])
        self.assertNotIn("nlh --project . task checkpoint get", calls[0]["prompt"])
        self.assertIn(te.worker_readiness_command(), calls[0]["prompt"])
        self.assertIn(wr.ENV, calls[0]["environment"])
        te.sync_workflow_placement(self.board_obj(), 5, [], te._now())
        old = self.ledger()["active"]
        hold = te._environment_hold(self.board_obj(), 5, old)
        self.assertEqual(hold["boundary"], "worker_readiness")
        (self.repo / "restored.txt").write_text("Approved command and required files restored")
        resolution = {"workflow_id": old["workflow_id"], "decision_sha": te._digest(hold),
                      "stop_sha": te.recovery_stop_sha(old), "execution_sha": old["execution_sha"],
                      "approval_request_id": old["authorization"]["approval_request_id"],
                      "kind": "restore_approved_environment", "note": "Restore unchanged approved environment",
                      "evidence": ["restored.txt"]}
        before_graph = self.graph()
        with mock.patch.object(task_evidence, "collect", side_effect=AssertionError("unfinished assertions must not be required to pass")):
            result = task_transition.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
                actor="test", now=te._now(), environment_resolution=resolution, probe=te.PROBE, launch=True)
        self.assertTrue(result["dispatch"], result)
        self.assertEqual(self.graph(), before_graph)
        self.assertEqual(self.ledger()["sequence"], 1)

    def test_readiness_decision_rechecks_the_failed_probe_and_binds_retry(self):
        self.claim()
        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke), "stopped")
        ls = te.Ledger(self.workflow, 5)
        ledger = ls.load()
        current = ledger["active"]
        attempt = current["attempts"][-1]
        attempt["context"]["checkout"] = attempt["checkout_after"] = "unchanged-checkout"
        # A worker can also report the failed boundary in its final response.
        reason = "worker_readiness.py returned ok=false: disposable fixture unavailable"
        current["recovery"] = te._recovery_event(current, "decision", reason, te._now(),
            run_id=attempt["run_id"], diagnosis={"reason": reason})
        ls.write(ledger)
        te.sync_workflow_placement(self.board_obj(), 5, [], te._now())
        with mock.patch.object(task_evidence, "collect", side_effect=AssertionError("unrelated project validation")):
            result = te.resume_interrupted(self.board_obj(), self.httpd.execution_config(), 5,
                current["workflow_id"], live=[], now=te._now(), probe=te.PROBE, verify_environment=True)
        self.assertTrue(result["dispatch"], result)
        self.assertEqual(self.ledger()["active"]["recovery_resume"]["retry_after_run"], attempt["run_id"])

    def test_successful_actual_probe_allows_normal_implementation_and_review(self):
        self.claim()
        def reply(n, spec):
            data = json.loads(spec["environment"][wr.ENV])
            with contextlib.chdir(self.repo):
                result = wr.inspect(data)
            self.assertTrue(result["ok"], result)
            command = te.worker_readiness_command()
            if spec["role"] == "reviewer":
                return ([{"type": "item.completed", "item": {"type": "command_execution", "command": command,
                    "status": "completed", "exit_code": 0, "aggregated_output": wr.MARK + json.dumps(result)}}]
                    + codex_events(verdict("pass"))), 0
            return ([{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "probe", "name": "Bash",
                        "input": {"command": command}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "probe",
                        "content": wr.MARK + json.dumps(result)}]}}] + claude_events()), 0
        invoke, calls = self.genuine(reply)
        self.assertEqual(self.work(invoke), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertEqual(self.graph()["nodes"][0]["state"], "completed")

    def test_existing_claim_keeps_original_command_authority(self):
        with mock.patch.object(te, "WORKER_READINESS_VERSION", 0):
            self.claim()
        old = self.ledger()["active"]
        settings, problems = te.effective_settings(self.httpd.execution_config(), self.ticket(5), claim=old)
        self.assertFalse(problems)
        self.assertNotIn("worker_readiness", settings)
        self.assertEqual(te.execution_digest(self.ticket(5), settings), old["execution_sha"])
        self.assertFalse(any("worker_readiness.py" in a for a in te.build_invocation("writer", settings)))

    def test_only_matching_live_old_offer_retains_old_probe_contract(self):
        self.write(__import__('test_task_kickoff').todo_ticket(granted=False))
        ticket = self.ticket(5)
        config = self.httpd.execution_config()
        with mock.patch.object(te, "WORKER_READINESS_VERSION", 0):
            old, _ = te.effective_settings(config, ticket)
        request = {"action": "task_execute", "state": "pending",
                   "execution_offer": te.execution_offer(ticket, old, te.execution_digest(ticket, old))}
        ticket["approval_requests"] = [request]
        self.assertNotIn("worker_readiness", te.effective_settings(config, ticket)[0])
        request["state"] = "declined"
        self.assertEqual(te.effective_settings(config, ticket)[0]["worker_readiness"], 1)
        request["state"] = "pending"
        ticket["scope"]["summary"] += " Changed scope."
        self.assertEqual(te.effective_settings(config, ticket)[0]["worker_readiness"], 1)

    def test_large_later_output_does_not_invalidate_initial_access_receipt(self):
        access = Access('test_only_captured_matching_successful_command_proves_worker_access')
        access.setUp(); self.addCleanup(access.doCleanups)
        self.assertIsNotNone(access.captured(access.proof_events() + codex_events('x' * (9 << 20))))

    def test_probe_terms_are_bound_and_unknown_fixture_is_not_claimed_ready(self):
        validation = {"test_suites": [{"directory": "tests", "pattern": "test_widget.py"}],
                      "readiness": [{"argv": ["python3", "check_fixture.py"], "cwd": ".", "kind": "disposable_fixture"}]}
        self.assertEqual(te.validation_shape(validation), validation)
        changed = json.loads(json.dumps(validation)); changed["readiness"][0]["kind"] = "read_only_measurement"
        self.assertNotEqual(te.settings_digest({"validation": validation}), te.settings_digest({"validation": changed}))
        changed["readiness"][0]["cwd"] = "../production"
        with self.assertRaises(te.ExecutionError):
            te.validation_shape(changed)

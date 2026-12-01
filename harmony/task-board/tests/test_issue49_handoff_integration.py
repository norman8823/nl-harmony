"""Issue #49: direct Task #2 completion followed by approved, queued Task #3.

Real temporary Git, Companion HTTP handlers, worker/recorder, validation and
served-version Chrome checks. Provider events and worker process dispatch use
the existing BranchFixture (including its simulated readiness probe). No live
task, provider, application or user Git configuration is modified. The no-grant
contract is intentionally red before the fix; a task-scoped grant is a passing
control for the existing checkpoint and inheritance safeguards.
"""
import hashlib
import http.server
import json
import os
import shutil
import threading
import unittest
from pathlib import Path
from unittest import mock

from test_task_branches import BranchFixture
from test_companion_ui import JSDOM, NODE_PATH, run_browser
from test_task_kickoff import claude_events, codex_events, te, todo_ticket, verdict
from harmony import task_branches, task_evidence, task_queue


ASSETS = {
    "static/index.html": '<!doctype html><meta name="viewport" content="width=device-width">'
                         '<link rel="stylesheet" href="/static/styles.css">'
                         '<main><h1>Calculator</h1><output id="result">0</output>'
                         '<button onclick="calculate()">2 + 3</button></main>'
                         '<script src="/static/calculator.js"></script>',
    "static/calculator.js": 'function calculate(){document.querySelector("#result").textContent=2+3;}',
    "static/styles.css": 'body{margin:16px;font-family:sans-serif}main{max-width:400px}button{padding:12px}',
}
SUITE = '''import pathlib
import unittest


class Calculator(unittest.TestCase):
    def test_calculator_assets(self):
        self.assertIn('id="result"', pathlib.Path("static/index.html").read_text())
        self.assertIn("2+3", pathlib.Path("static/calculator.js").read_text())
        self.assertIn("max-width", pathlib.Path("static/styles.css").read_text())
'''


class DirectCompletionHandoff(BranchFixture):
    def setUp(self):
        super().setUp()
        if not task_evidence._chrome():
            self.skipTest("real Chrome and Node 22+ required for served-version integration")
        if not JSDOM:
            self.skipTest("validation profile requires jsdom; set HARMONY_JSDOM_PATH")
        # BranchFixture's historical sample records are unrelated to this case.
        for directory in (self.workflow / "tickets", self.runs):
            for path in directory.glob("*.json"):
                path.unlink()
        tests = self.repo / "tests"
        tests.mkdir()
        root = self.repo
        overrides = self.served_overrides = {}

        class Application(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(root), **kwargs)

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path in overrides:
                    body = overrides[self.path]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/":
                    self.path = "/static/index.html"
                if self.path != task_evidence.RUNTIME_PATH:
                    return super().do_GET()
                files = {path: hashlib.sha256((root / path).read_bytes()).hexdigest()
                         for path in ASSETS if (root / path).is_file()}
                body = json.dumps({"kind": task_evidence.RUNTIME_KIND, "project": str(root),
                                   "files": files, "served": {"/" + path: path for path in files}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Application)
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{app.server_port}"
        self.application_url = url
        browser_suite = f'''
import sys
sys.path.insert(0, {str(te.PACKAGE.parent)!r})
from harmony import task_evidence


@unittest.skipUnless(task_evidence._chrome(), "Chrome required")
class CalculatorBrowser(unittest.TestCase):
    def test_responsive_layout(self):
        result = task_evidence.check_browser({url!r}, "",
                                            pathlib.Path(".workflow/validation-browser"))
        self.assertTrue(result["available"], result)
        for width in ("desktop", "narrow"):
            self.assertTrue(result["widths"][width]["ok"], result)
'''
        (tests / "test_calculator.py").write_text(SUITE + browser_suite)
        self.git("add", "tests")
        self.git("commit", "--quiet", "-m", "calculator acceptance suite")
        self.base = self.sha("main")
        self.configure({"execution": {
            "version": 1, "correction_ceiling": 0, "branches": {"base": "main"},
            "unattended": {"validation_retries": 1, "recovery_retries": 1},
            "validation": {"jsdom_path": NODE_PATH,
                           "test_suites": [{"directory": "tests", "pattern": "test_calculator.py"}]},
            "delivery": {"url": url, "page": ""},
        }})
        evidence = os.environ.get("HARMONY_ISSUE49_EVIDENCE_DIR")
        if evidence:
            self.addCleanup(self.save_evidence, Path(evidence) / self._testMethodName)

    def save_evidence(self, directory):
        """Opt-in retention before the temporary fixture's normal cleanup."""
        directory.mkdir(parents=True, exist_ok=True)
        for source, name in ((self.workflow, "workflow"), (self.runs, "runs")):
            shutil.copytree(source, directory / name, dirs_exist_ok=True)
        self.git("bundle", "create", str(directory / "repository.bundle"), "--all")
        for relative in ASSETS:
            source = self.repo / relative
            if source.is_file():
                target = directory / "working-tree" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        (directory / "git.json").write_text(json.dumps({
            "base": self.base, "head": self.sha(), "branch": self.head(),
            "status": self.git("status", "--porcelain"),
            "log": self.git("log", "--all", "--format=%H %s"),
            "launched": [row[:2] for row in self.launches],
            "provider_processes": 0,
        }, indent=2) + "\n")
        timeline = {"kind": "issue49-offline-lifecycle/v1", "real_provider_processes": 0,
                    "real_provider_model_invocations": 0, "mcp_permission_prompts": None,
                    "mcp_prompt_verification": "not exercised by this HTTP/provider-response fixture",
                    "human_interventions": None, "real_provider_budget_verification": "not exercised",
                    "tasks": {}, "launches": [row[:2] for row in self.launches]}
        for task_id in (2, 3):
            if not self.path(task_id).exists():
                continue
            ticket, ledger = self.ticket(task_id), self.ledger(task_id)
            timeline["tasks"][str(task_id)] = {
                "status": ticket["status"], "stage": ticket["board"]["stage"],
                "execution_offers": sum(r["action"] == "task_execute" for r in ticket.get("approval_requests") or []),
                "execution_approvals": sum(r["action"] == "task_execute" and r["state"] == "approved"
                                           for r in ticket.get("approval_requests") or []),
                "commit_decisions": [{"id": r["id"], "state": r["state"], "execution": r.get("execution")}
                                     for r in ticket.get("approval_requests") or [] if r["action"] == "commit"],
                "validation_runs": ledger.get("validation_runs"),
                "checkpoints": (ledger.get("branch") or {}).get("checkpoints"),
                "recorded_workflows": [{"workflow_id": row["workflow_id"],
                    "attempts": [{key: attempt.get(key) for key in
                                  ("node", "role", "provider", "state", "run_id")}
                                 for attempt in row.get("attempts") or []],
                    "recovery": row.get("recovery"), "usage": row.get("usage")}
                    for row in [*(ledger.get("history") or []), *([ledger["active"]] if ledger.get("active") else [])]],
            }
        timeline["queue_history"] = task_queue.QueueStore(self.workflow).load()["history"]
        (directory / "timeline.json").write_text(json.dumps(timeline, indent=2) + "\n")

    def predecessor(self, *, commit_grant=False, offer_grant=False, deliver=True, browser_consent=False):
        self.write(todo_ticket(2, granted=False, release_required=False,
                              title="Build calculator", scope={"summary": "Build calculator UI"},
                              acceptance_criteria=["Calculator renders at desktop and narrow widths; tests pass."]))
        if commit_grant:
            # The current HTTP control grants queue-only authority. Use the
            # existing canonical task-scoped grant to isolate finalization.
            task_queue.authorize_checkpoints(self.board_obj(), by="fixture-human", via="test",
                                             now=te._now(), tasks=[2])
        status, body = self.start(2, "issue49-direct-2")
        self.assertEqual((status, body["outcome"]), (200, "awaiting_approval"), body)
        self.assertEqual(self.launches, [])
        request = body["approval_request"]
        if offer_grant or browser_consent:
            self.assertIn("checkpoint_option", request["execution_offer"])
        if browser_consent:
            self.call("POST", "/api/tour", {"status": "skipped"})
            self.call("POST", "/api/setup", {"dismissed": True})
            shots = self.workflow / "evidence/companion"
            shots.mkdir(parents=True, exist_ok=True)
            result = run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=[
                {"goto": "#inspect/2"},
                {"waitFor": "document.querySelector('#inspect .checkpoint-consent input')"},
                {"click": "#inspect .checkpoint-consent input"},
                {"screenshot": str(shots / "initial-consent-desktop.png")},
                {"viewport": {"width": 390, "height": 844}},
                {"eval": "if(document.documentElement.scrollWidth>390) throw Error('initial offer overflows narrow width');"},
                {"screenshot": str(shots / "initial-consent-narrow.png")},
                {"click": '#inspect .approval[data-action="task_execute"] [data-decision="approve"]'},
                {"waitFor": "document.querySelector('#inspect-body').textContent.includes('Approved and started workflow')"}])
            self.assertEqual(result["errors"], [])
        else:
            status, body = self.commit_decision(request, **({"local_checkpoint": True} if offer_grant else {}))
            self.assertEqual(status, 200, body)
        self.assertEqual([row[:2] for row in self.launches], [(2, "2-w1")])
        self.assertFalse(self.queue()["entries"])
        self.assertIsNone(self.queue()["current"])  # Task #2 was never queued.

        def provider(n, spec):
            if spec["role"] == "reviewer":
                # A deterministic independent provider response, only after it
                # inspects the actual writer output and canonical test evidence.
                for path, expected in ASSETS.items():
                    self.assertEqual((self.repo / path).read_text(), expected)
                self.assertTrue(self.ledger(2)["validation_evidence"])
                return codex_events(verdict("pass")), 0
            for path, content in ASSETS.items():
                target = self.repo / path
                target.parent.mkdir(exist_ok=True)
                target.write_text(content)
            return claude_events(), 0

        state = self.run_to_end(2, provider)
        logs = "\n".join(p.read_text() for p in (self.workflow / "executions" / "2").glob("*validate*.log"))
        self.assertEqual(state, "awaiting_gate", logs or self.ledger(2))
        if not deliver:
            return
        self.assertEqual(self.chain(exited=(2, "2-w1"))["dispatched"], [])
        ledger = self.ledger(2)
        finished = ledger.get("active") or ledger["history"][-1]
        self.assertEqual([a["role"] for a in finished["attempts"]], ["writer", "reviewer"])
        evidence = list(ledger["validation_evidence"].values())
        self.assertTrue(evidence)
        self.assertTrue(all(row["state"] == "passed" for row in evidence), evidence)
        # This is persisted proof from real fetching and rendering, not injected flags.
        proofs = list((self.workflow / "executions" / "2").glob("**/*served*.json"))
        self.assertTrue(proofs, list((self.workflow / "executions" / "2").rglob("*")))
        proof = json.loads(proofs[-1].read_text())
        self.assertEqual(proof["state"], "verified", proof)
        self.assertEqual({row["path"] for row in proof["files"]}, set(ASSETS))
        for row in proof["files"]:
            self.assertEqual(row["served"], "/" + row["path"])
            self.assertTrue(row["served_sha256"], row)
            self.assertEqual(row["served_sha256"], row["reviewed_sha256"])
            self.assertEqual(row["runtime_sha256"], row["reviewed_sha256"])
        for width in ("desktop", "narrow"):
            self.assertTrue(proof["browser"][width]["ok"], proof)
            self.assertTrue(Path(proof["browser"][width]["screenshot"]).is_file())
        self.assertEqual(self.board()[2]["status"], "DONE")
        self.assertEqual(sum(r["action"] == "task_execute" for r in self.ticket(2)["approval_requests"]), 1)
        return proof

    def commit_decision(self, request, decision="approve", **extra):
        return self.call("POST", f"/api/tasks/{request['task_id']}/approval/decide", {
            "request_id": request["id"], "action": request["action"], "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": decision, **extra})

    def commit_request(self):
        return next(r for r in reversed(self.ticket(2)["approval_requests"]) if r["action"] == "commit")

    def assert_successor_once(self):
        for _ in range(2):
            self.chain(); self.board()
        self.assertEqual([row[:2] for row in self.launches], [(2, "2-w1"), (3, "3-w1")])
        checkpoints = self.rec(2)["checkpoints"]
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(sorted(checkpoints[0]["paths"]), sorted(ASSETS))
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..{checkpoints[0]['sha']}"), "1")
        for path, content in ASSETS.items():
            self.assertEqual((self.repo / path).read_text(), content)

    def successor(self):
        self.write(todo_ticket(3, granted=False, release_required=False,
                              title="Add calculation history", scope={"summary": "Add calculator history"},
                              acceptance_criteria=["View previous calculations."]))
        status, body = self.add(3)
        self.assertEqual((status, body.get("queued")), (200, True), body)
        request = next(r for r in self.ticket(3)["approval_requests"] if r["action"] == "task_execute")
        status, body = self.decide_approval(3, request)
        self.assertEqual(status, 200, body)
        self.assertEqual(sum(r["action"] == "task_execute" for r in self.ticket(3)["approval_requests"]), 1)
        return body

    def test_no_commit_grant_exposes_immediate_commit_decision_and_holds_successor(self):
        self.predecessor()
        approvals_at_completion = self.board()[2]["approvals"]
        # Reproduce through the second approval before asserting the new contract.
        self.successor()
        self.assertEqual([row[:2] for row in self.launches], [(2, "2-w1")])
        self.assertEqual(self.sha(), self.base)
        for path, content in ASSETS.items():
            self.assertEqual((self.repo / path).read_text(), content)
        self.assertEqual([row["task_id"] for row in self.queue()["entries"]], [3])
        self.assertTrue(self.ticket(3)["authorization"]["granted"])
        self.assertTrue(any(r["action"] == "commit" and r["effective_state"] == "pending"
                            for r in approvals_at_completion),
                        "Verified Task #2 closed without an actionable local commit decision; "
                        f"Task #3 cannot inherit it: {self.queue()['message']}")
        self.assertFalse(self.board()[2]["completion"]["successor_ready"])
        request = self.commit_request()
        status, result = self.commit_decision(request)
        self.assertEqual(status, 200, result)
        self.assert_successor_once()
        for _ in range(2):
            self.assertEqual(self.commit_decision(request)[0], 200)
        self.assert_successor_once()

    def test_task_scoped_grant_checkpoints_direct_predecessor_and_dispatches_successor_once(self):
        self.predecessor(commit_grant=True)
        self.successor()
        checkpoints = self.rec(2).get("checkpoints") or []
        self.assertTrue(checkpoints, "Direct Task #2 has explicit scoped commit authority but no durable checkpoint")
        sha = checkpoints[-1]["sha"]
        self.assertEqual(sorted(self.git("show", "--name-only", "--format=", sha).splitlines()), sorted(ASSETS))
        for _ in range(2):
            self.chain()
            self.board()
        self.assertEqual([row[:2] for row in self.launches], [(2, "2-w1"), (3, "3-w1")])
        for path, content in ASSETS.items():
            self.assertEqual(self.git("show", f"HEAD:{path}"), content)
        self.assertEqual(self.sha("main"), self.base)
        self.assertEqual(self.git("remote"), "")

    def test_initial_offer_checkpoint_consent_is_scoped_to_one_workflow(self):
        self.predecessor(browser_consent=True)
        self.successor()
        self.assert_successor_once()
        checkpoint = self.rec(2)["checkpoints"][0]
        self.assertEqual(checkpoint["authorization"], "2-task_execute-1:checkpoint")
        self.assertEqual(task_queue.QueueStore(self.workflow).load().get("checkpoint_authorizations", []), [])
        self.assertIsNone(task_queue.checkpoint_authority(self.board_obj(), 2, "2-w2")[0])
        self.assertIsNone(task_queue.checkpoint_authority(self.board_obj(), 3, "3-w1")[0])

    def test_commit_approval_in_companion_starts_already_approved_successor(self):
        self.predecessor()
        self.successor()
        self.call("POST", "/api/tour", {"status": "skipped"})
        self.call("POST", "/api/setup", {"dismissed": True})
        shots = self.workflow / "evidence/companion"
        shots.mkdir(parents=True, exist_ok=True)
        steps = [{"viewport": {"width": 1280, "height": 900}}, {"goto": "#kanban"},
                 {"waitFor": "document.querySelector('.card[data-id=\"2\"] .inspect')"},
                 {"click": '.card[data-id="2"] .inspect'},
                 {"waitFor": "document.querySelector('#inspect .approval[data-action=\"commit\"] [data-decision=\"approve\"]')?.disabled === false"},
                 {"screenshot": str(shots / "pending-commit-desktop.png")},
                 {"click": '#inspect .approval[data-action="commit"] [data-decision="approve"]'},
                 {"waitFor": "document.querySelector('#inspect .checkpoint-state')?.textContent === 'Verified / Checkpointed'"},
                 {"viewport": {"width": 390, "height": 844}},
                 {"eval": "if(document.documentElement.scrollWidth>390) throw Error('narrow overflow');"},
                 {"screenshot": str(shots / "checkpointed-narrow.png")}]
        result = run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=steps)
        self.assertEqual(result["errors"], [])
        self.assert_successor_once()

    def test_failed_served_verification_cannot_commit_under_initial_consent(self):
        self.predecessor(offer_grant=True, deliver=False)
        with mock.patch.object(task_evidence, "BROWSER", return_value={"available": False, "why": "fixture refusal"}):
            self.chain(exited=(2, "2-w1"))
        self.assertEqual(self.rec(2)["checkpoints"], [])
        self.assertEqual(self.sha(), self.base)
        self.assertNotEqual(self.board()[2]["status"], "DONE")

    def test_stale_http_bytes_hold_checkpoint_and_approved_successor_until_companion_verification(self):
        self.predecessor(offer_grant=True, deliver=False)
        self.served_overrides["/static/calculator.js"] = b"// stale served artifact\n"
        self.successor()
        self.chain(exited=(2, "2-w1"))
        proof = json.loads((self.workflow / "executions/2/2-w1.served.json").read_text())
        self.assertEqual(proof["state"], "failed", proof)
        self.assertIn("serves other bytes", " ".join(proof["problems"]))
        row = next(r for r in proof["files"] if r["path"] == "static/calculator.js")
        self.assertEqual(row["runtime_sha256"], row["reviewed_sha256"])
        self.assertTrue(row["served_sha256"])
        self.assertNotEqual(row["served_sha256"], row["reviewed_sha256"])
        (self.workflow / "stale-served-proof.json").write_text(json.dumps(proof))
        self.assertEqual(self.rec(2)["checkpoints"], [])
        self.assertEqual(self.sha(), self.base)
        self.assertNotEqual(self.ticket(2)["status"], "DONE")
        self.assertEqual([r[0] for r in self.launches], [2])
        self.assertEqual(self.queue()["entries"][0]["task_id"], 3)
        self.served_overrides.clear()
        status, result = self.call("POST", "/api/tasks/2/served/verify", {})
        self.assertEqual(status, 200, result)
        self.assert_successor_once()

    def test_changed_reviewed_bytes_hold_approved_successor_without_reapproval(self):
        self.predecessor()
        self.successor()
        path = self.repo / "static/calculator.js"
        path.write_text("// changed after review\n")
        status, result = self.commit_decision(self.commit_request())
        self.assertEqual(status, 409, result)  # exact-content consent is refused before stale bytes can be approved
        self.assertEqual(self.rec(2)["checkpoints"], [])
        self.assertEqual([row[0] for row in self.launches], [2])
        path.write_text(ASSETS["static/calculator.js"])
        # Restore the reviewed bytes and reuse the same commit and successor approvals.
        self.assertEqual(self.commit_decision(self.commit_request())[0], 200)
        self.assert_successor_once()

    def test_commit_hook_refusal_recovers_from_companion_retry(self):
        self.predecessor(); self.successor()
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n"); hook.chmod(0o755)
        self.assertEqual(self.commit_decision(self.commit_request())[0], 200)
        self.assertEqual(self.rec(2)["checkpoints"], [])
        self.assertEqual([row[0] for row in self.launches], [2])
        hook.unlink()
        status, result = self.call("POST", "/api/tasks/2/finalize", {
            "expected_revision": self.ticket(2)["board"]["revision"]})
        self.assertEqual(status, 200, result)
        self.assert_successor_once()

    def test_crash_after_commit_before_branch_record_is_recovered_by_approval_replay(self):
        self.predecessor(); self.successor()
        request = self.commit_request()
        self.board_obj().decide(2, request_id=request["id"], action="commit", gate=request["gate_id"],
            binding=request["binding_token"], decision="approve", actor="fixture-human", now=te._now(), via="test")
        original = task_branches._store_record
        def crash(board, task_id, rec):
            if rec.get("checkpoints"):
                raise OSError("fixture crash after verified commit")
            return original(board, task_id, rec)
        with mock.patch.object(task_branches, "_store_record", side_effect=crash), self.assertRaises(OSError):
            task_branches.finalize_reviewed(self.board_obj(), self.config(), 2, actor="test", now=te._now())
        self.assertNotEqual(self.sha(), self.base)
        self.assertEqual(self.commit_decision(request)[0], 200)
        self.assert_successor_once()

    def test_decline_then_explicit_fresh_commit_request_keeps_successor_approval(self):
        self.predecessor(); self.successor()
        first = self.commit_request()
        self.assertEqual(self.commit_decision(first, "defer")[0], 200)
        self.chain()
        self.assertEqual(self.sha(), self.base)
        status, result = self.call("POST", "/api/tasks/2/finalize", {
            "expected_revision": self.ticket(2)["board"]["revision"], "refresh": True})
        self.assertEqual(status, 200, result)
        self.assertNotEqual(self.commit_request()["id"], first["id"])
        self.assertEqual(self.commit_decision(self.commit_request())[0], 200)
        self.assert_successor_once()

    def test_approved_commit_waits_for_fresh_served_proof_and_companion_verification_resumes_queue(self):
        self.predecessor(); self.successor()
        request = self.commit_request()
        self.board_obj().decide(2, request_id=request["id"], action="commit", gate=request["gate_id"],
            binding=request["binding_token"], decision="approve", actor="fixture-human", now=te._now(), via="test")
        path = self.workflow / "executions/2/2-w1.served.json"
        proof = json.loads(path.read_text()); proof["state"] = "failed"
        path.write_text(json.dumps(proof))
        self.assertEqual(self.act("advance")[0], 200)
        self.assertEqual(self.sha(), self.base)
        self.assertEqual([row[0] for row in self.launches], [2])
        status, result = self.call("POST", "/api/tasks/2/served/verify", {})
        self.assertEqual(status, 200, result)
        self.assert_successor_once()

    def test_approval_write_interruption_recovers_from_queue_without_another_start(self):
        self.write(todo_ticket(2, granted=False, release_required=False))
        request = self.start(2, "approval-crash-2")[1]["approval_request"]
        self.board_obj().decide(2, request_id=request["id"], action="task_execute", gate=request["gate_id"],
            binding=request["binding_token"], decision="approve", actor="fixture-human", now=te._now(), via="test")
        # A new coordinator discovers the persisted pending intent itself.
        self.chain()
        self.chain()
        self.assertEqual([row[:2] for row in self.launches], [(2, "2-w1")])
        self.assertEqual(len([r for r in self.ticket(2)["approval_requests"] if r["action"] == "task_execute"]), 1)

    def test_real_runner_finalizes_a_direct_result_without_a_queue_file(self):
        from harmony import task_execution_runner as runner
        self.predecessor(deliver=False)
        task_queue.QueueStore(self.workflow).path.unlink(missing_ok=True)
        with mock.patch.object(te, "load_config", return_value=self.config()), \
             mock.patch.object(te, "spawn_worker", side_effect=AssertionError("no successor exists")):
            runner.advance_queue(self.board_obj(), self.runs, exited=(2, "2-w1"))
        self.assertEqual(self.ticket(2)["status"], "DONE")
        self.assertEqual(self.commit_request()["state"], "pending")

    def test_both_tasks_finish_with_verified_checkpoints_and_only_one_execution_approval_each(self):
        self.predecessor(offer_grant=True)
        self.successor()
        first = self.rec(2)["checkpoints"][0]["sha"]
        history = ('\n(()=>{const list=document.createElement("ol");list.id="history";'
                   'list.textContent="2 + 3 = 5";document.querySelector("main").append(list)})();')
        expected = ASSETS["static/calculator.js"] + history
        def provider(n, spec):
            self.assertEqual((self.repo / "static/index.html").read_text(), ASSETS["static/index.html"])
            if spec["role"] == "reviewer":
                self.assertEqual((self.repo / "static/calculator.js").read_text(), expected)
                return codex_events(verdict("pass")), 0
            (self.repo / "static/calculator.js").write_text(expected)
            return claude_events(), 0
        self.assertEqual(self.run_to_end(3, provider), "awaiting_gate")
        self.chain(exited=(3, "3-w1"))
        self.assertEqual(self.ticket(3)["status"], "DONE")
        request = next(r for r in self.ticket(3)["approval_requests"] if r["action"] == "commit")
        self.assertEqual(self.commit_decision(request)[0], 200)
        self.assertEqual(len(self.rec(3)["checkpoints"]), 1)
        second = self.rec(3)["checkpoints"][0]
        self.assertEqual(second["paths"], ["static/calculator.js"])
        self.assertEqual(self.git("show", f"{second['sha']}:static/calculator.js"), expected)
        self.git("merge-base", "--is-ancestor", first, second["sha"])
        browser = run_browser(self, origin=self.application_url, steps=[{"goto": ""},
            {"waitFor": "document.querySelector('#history')?.textContent === '2 + 3 = 5'"}])
        self.assertEqual(browser["errors"], [])
        for task_id in (2, 3):
            self.assertEqual(sum(r["action"] == "task_execute" for r in self.ticket(task_id)["approval_requests"]), 1)
            self.assertTrue(self.board()[task_id]["local_checkpoint"]["ready"])
            proof = json.loads((self.workflow / f"executions/{task_id}/{task_id}-w1.served.json").read_text())
            for row in proof["files"]:
                self.assertTrue(row["served_sha256"], row)
                self.assertEqual(row["served_sha256"], row["reviewed_sha256"])
        self.assertEqual([row[:2] for row in self.launches], [(2, "2-w1"), (3, "3-w1")])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.sha("main"), self.base)

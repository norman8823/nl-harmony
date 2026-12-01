"""Issue #49 through real detached workers; only provider CLI responses are scripted."""
import contextlib
import hashlib
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from test_board_observability import BoardFixture, FakeQuota, server
from test_companion_ui import JSDOM, NODE_PATH, run_browser
from test_issue49_handoff_integration import ASSETS, SUITE
from test_task_kickoff import claude_events, codex_events, te, todo_ticket, verdict
from harmony import project_settings, task_evidence, task_queue

HISTORY = '''
var historyList = document.createElement("ol"); historyList.id = "history";
document.querySelector("main").append(historyList);
var originalCalculate = calculate;
calculate = function() {
  originalCalculate();
  var row = document.createElement("li");
  row.textContent = "2 + 3 = " + document.querySelector("#result").textContent;
  historyList.append(row);
};
'''
HISTORY_TEST = '''import os, subprocess, unittest
class History(unittest.TestCase):
    def test_calculation_is_retained(self):
        script = """const {JSDOM}=require('jsdom'),fs=require('fs');
const dom=new JSDOM(fs.readFileSync('static/index.html','utf8'),{runScripts:'outside-only'});
dom.window.eval(fs.readFileSync('static/calculator.js','utf8')); dom.window.calculate();
if(dom.window.document.querySelector('#history').textContent !== '2 + 3 = 5') process.exit(1);
"""
        subprocess.run(['node', '-e', script], check=True,
                       env={**os.environ, 'NODE_PATH': os.environ['HARMONY_JSDOM_PATH']})
'''
PROVIDER = r'''#!@PYTHON@
import json, os, re, shlex, subprocess, sys, time
from pathlib import Path
provider = @PROVIDER@
assets = @ASSETS@
writer_events, reviewer_events = @WRITER_EVENTS@, @REVIEWER_EVENTS@
if len(sys.argv) > 1 and sys.argv[1] == '--version':
    print('codex 0.171.0' if provider == 'codex' else '2.1.0 (Claude Code)'); raise SystemExit(0)
if sys.argv[1:3] == ['auth', 'status']:
    print(json.dumps({'loggedIn': True, 'authMethod': 'test'})); raise SystemExit(0)
if sys.argv[1:3] == ['login', 'status']:
    print('Logged in using ChatGPT'); raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == 'sandbox':
    raise SystemExit(subprocess.call(sys.argv[sys.argv.index('--') + 1:]))
prompt = sys.stdin.read()
head = subprocess.check_output(['git', 'symbolic-ref', '--short', 'HEAD'], text=True)
match = re.search(r'task/(\d+)-', head)
task = int(match.group(1)) if match else None
with open(os.environ['HARMONY_TEST_PROVIDER_LOG'], 'a') as log:
    log.write(json.dumps({'task': task, 'provider': provider, 'pid': os.getpid(),
                          'at': time.time(), 'readiness_required': bool(os.environ.get('HARMONY_WORKER_READINESS'))}) + '\n')
if os.environ.get('HARMONY_WORKER_READINESS'):
    from harmony import worker_readiness as wr
    command = next(line for line in prompt.splitlines()
                   if line.startswith('python3 -B ') and line.endswith('worker_readiness.py'))
    checked = subprocess.run(shlex.split(command), capture_output=True, text=True)
    output = checked.stdout.strip()
    proof = json.loads(next(line[len(wr.MARK):] for line in output.splitlines() if line.startswith(wr.MARK)))
    if provider == 'claude':
        events = [{'type':'assistant','message':{'content':[{'type':'tool_use','id':'probe','name':'Bash','input':{'command':command}}]}},
                  {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'probe','content':output}]}}]
    else:
        events = [{'type':'item.completed','item':{'type':'command_execution','command':command,
                  'status':'completed','exit_code':checked.returncode,'aggregated_output':output}}]
    for event in events: print(json.dumps(event), flush=True)
    if not proof['ok']: raise SystemExit(1)
if provider == 'claude':
    if task == 2:
        for name, content in assets.items():
            path = Path(name); path.parent.mkdir(parents=True, exist_ok=True); path.write_text(content)
        deadline = time.monotonic() + 180
        while not Path('.workflow/release-predecessor').exists():
            if time.monotonic() > deadline: raise SystemExit('test did not release predecessor')
            time.sleep(.05)
    elif task == 3:
        for name, content in assets.items(): assert Path(name).read_text() == content, name
        Path('static/calculator.js').write_text(assets['static/calculator.js'] + @HISTORY@)
        suite = Path('tests/test_calculator.py')
        suite.write_text(suite.read_text() + @HISTORY_TEST@)
    else: raise SystemExit('unexpected task branch')
else:
    for name, content in assets.items():
        expected = content + @HISTORY@ if task == 3 and name == 'static/calculator.js' else content
        assert Path(name).read_text() == expected, name
    if task == 3: assert Path('tests/test_calculator.py').read_text().endswith(@HISTORY_TEST@)
for event in writer_events if provider == 'claude' else reviewer_events: print(json.dumps(event), flush=True)
'''


@unittest.skipUnless(JSDOM and task_evidence._chrome(), "real Chrome, Node 22+ and jsdom required")
class ProcessLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="harmony-process-journey-")).resolve()
        self.repo, self.runs = self.tmp / "repo", self.tmp / "runs"
        self.workflow, self.cli_directory = self.repo / ".workflow", self.tmp / "bin"
        for directory in (self.workflow / "tickets", self.runs, self.cli_directory, self.tmp / "tmp"):
            directory.mkdir(parents=True)
        self.jobs, self.servers = [], []
        self.httpd = None
        self.client_actions, self.browser_actions = [], []
        retained = os.environ.get("HARMONY_PROCESS_JOURNEY_EVIDENCE")
        self.evidence_directory = Path(retained) / self._testMethodName if retained else None
        credentials = (*te.recorder.API_KEY_ENV, *te.recorder.CODEX_API_KEY_ENV)
        environment = {k: v for k, v in os.environ.items() if k not in credentials and not k.startswith(
            ("GIT_", "HARMONY_", "DIRECT_RUN", "ANTHROPIC_", "CLAUDE", "CODEX_"))}
        environment["PATH"] = str(self.cli_directory) + os.pathsep + environment.get("PATH", "")
        environment["HARMONY_JSDOM_PATH"] = NODE_PATH
        environment["TMPDIR"] = str(self.tmp / "tmp")
        patch = mock.patch.dict(os.environ, environment, clear=True)
        patch.start(); self.addCleanup(patch.stop)
        self.runtime = te._freeze_package(self.tmp / "runtime")
        runtime = mock.patch.object(te, "PACKAGE", self.runtime)
        runtime.start(); self.addCleanup(runtime.stop)
        self.addCleanup(self.finish_fixture)
        self.provider_log = self.workflow / "provider-calls.jsonl"
        os.environ["HARMONY_TEST_PROVIDER_LOG"] = str(self.provider_log)
        for name in ("claude", "codex"):
            program = PROVIDER
            for marker, value in {"@PYTHON@": sys.executable, "@PROVIDER@": repr(name),
                    "@ASSETS@": repr(ASSETS), "@HISTORY@": repr(HISTORY), "@HISTORY_TEST@": repr(HISTORY_TEST),
                    "@WRITER_EVENTS@": repr(claude_events()), "@REVIEWER_EVENTS@": repr(codex_events(verdict("pass")))}.items():
                program = program.replace(marker, value)
            target = self.cli_directory / name; target.write_text(program); target.chmod(0o755)
        self.git("init", "--quiet", "-b", "main")
        self.git("config", "user.name", "Test"); self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", ".git/hooks")
        self.git("config", "core.fsmonitor", "false")
        (self.repo / ".gitignore").write_text(".workflow/\nharmony.json\n__pycache__/\n")
        (self.repo / "README.md").write_text("base\n")
        root = self.repo
        class Application(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs): super().__init__(*args, directory=str(root), **kwargs)
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path == "/": self.path = "/static/index.html"
                if self.path != task_evidence.RUNTIME_PATH: return super().do_GET()
                files = {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in ASSETS if (root / p).is_file()}
                body = json.dumps({"kind": task_evidence.RUNTIME_KIND, "project": str(root),
                                   "files": files, "served": {"/" + p: p for p in files}}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Application)
        self.servers.append(app)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.application_url = f"http://127.0.0.1:{app.server_port}"
        tests = self.repo / "tests"; tests.mkdir()
        browser = f'''
import sys
sys.path.insert(0, {str(te.PACKAGE.parent)!r})
from harmony import task_evidence
@unittest.skipUnless(task_evidence._chrome(), "Chrome required")
class CalculatorBrowser(unittest.TestCase):
    def test_desktop_and_narrow(self):
        result = task_evidence.check_browser({self.application_url!r}, "", pathlib.Path(".workflow/browser-proof"))
        self.assertTrue(result["available"], result)
        for width in ("desktop", "narrow"): self.assertTrue(result["widths"][width]["ok"], result)
'''
        (tests / "test_calculator.py").write_text(SUITE + browser)
        (self.repo / "harmony.json").write_text(json.dumps({"execution": {"version": 1,
            "correction_ceiling": 0, "branches": {"base": "main"},
            "unattended": {"validation_retries": 1, "recovery_retries": 1},
            "validation": {"jsdom_path": NODE_PATH, "test_suites": [
                {"directory": "tests", "pattern": "test_calculator.py", "ui": True}]},
            "delivery": {"url": self.application_url, "page": ""}}}))
        configured = te.load_config(self.repo)
        self.assertTrue(configured["enabled"], configured.get("problem"))
        self.git("add", "."); self.git("commit", "--quiet", "-m", "calculator acceptance base")
        self.base = self.git("rev-parse", "main")
        board = te.store.Board(self.workflow, self.repo, runs_dir=self.runs)
        project_settings.discover(board, self.repo.resolve(), "codex", te._now())
        project_settings.update(board, str(self.repo.resolve()), mode="managed", paused=False,
                                expected_revision=project_settings.load(board)["revision"])
        self.httpd = server.build_server(self.repo, self.workflow, port=0, session="process-journey",
                                         actor="fixture-human", runs_dir=self.runs, quota=FakeQuota())
        self.port = self.httpd.server_address[1]
        self.servers.append(self.httpd)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        product = self.httpd.execution_dispatch
        self.assertIs(self.httpd._product_dispatch, product)
        def observe_dispatch(board, task_id, workflow_id):
            popen = subprocess.Popen
            def capture(*args, **kwargs):
                process = popen(*args, **kwargs)
                if kwargs.get("start_new_session"): self.jobs.append(process)
                return process
            with mock.patch.object(te.subprocess, "Popen", capture):
                return product(board, task_id, workflow_id)
        self.httpd.execution_dispatch = self.httpd._product_dispatch = observe_dispatch

    request = BoardFixture.request

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def call(self, method, path, body=None):
        self.client_actions.append({"method": method, "path": path})
        status, body = self.request(method, path, body)
        return status, json.loads(body)

    def ticket(self, task_id): return self.httpd.board.read_ticket(task_id)
    def ledger(self, task_id): return te.Ledger(self.workflow, task_id).load()
    def calls(self):
        return [json.loads(line) for line in self.provider_log.read_text().splitlines()] if self.provider_log.exists() else []

    def wait(self, predicate, description):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if predicate(): return
            time.sleep(.1)
        logs = {p.name: p.read_text()[-5000:] for p in (self.workflow / "executions").glob("*.log")}
        self.fail(f"Timed out: {description}; provider calls={self.calls()}; logs={logs}")

    def approval(self, task_id, request, *, checkpoint=False):
        payload = {
            "request_id": request["id"], "action": request["action"], "gate_id": request["gate_id"],
            "binding": request["binding_token"], "decision": "approve"}
        if request["action"] == "task_execute": payload["local_checkpoint"] = checkpoint
        return self.call("POST", f"/api/tasks/{task_id}/approval/decide", payload)

    def prepare(self, grant):
        self.initial_checkpoint_grant = grant
        for number, title in ((2, "Build calculator"), (3, "Add calculator history")):
            criteria = ["Calculator renders at desktop and narrow widths; tests pass."]
            if number == 3: criteria.append("History retains completed calculations.")
            ticket = todo_ticket(number, granted=False, title=title, scope={"summary": title}, release_required=False,
                                 acceptance_criteria=criteria)
            (self.workflow / "tickets" / f"{number}.json").write_text(json.dumps(ticket))
        status, start = self.call("POST", "/api/tasks/2/start", {
            "expected_revision": 1, "request_id": "issue49-process-start-2"})
        self.assertEqual(status, 200, start)
        self.assertIn("approval_request", start, start)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.approval(2, start["approval_request"], checkpoint=grant)[0], 200)
        self.wait(lambda: any(r["task"] == 2 and r["provider"] == "claude" for r in self.calls()),
                  "actual predecessor writer to start")
        status, queued = self.call("POST", "/api/queue/add", {"task_id": 3, "expected_revision": 1})
        self.assertEqual(status, 200, queued)
        offer = next(r for r in self.ticket(3).get("approval_requests", []) if r["action"] == "task_execute")
        self.assertEqual(self.approval(3, offer, checkpoint=True)[0], 200)
        self.assertFalse([r for r in self.calls() if r["task"] == 3])
        (self.workflow / "release-predecessor").touch()

    def pending_commit(self):
        return next((r for r in self.ticket(2).get("approval_requests", [])
                     if r["action"] == "commit" and r["state"] == "pending"), None)

    def click_commit(self, *, retry=False, failed=False):
        self.call("POST", "/api/tour", {"status": "skipped"})
        self.call("POST", "/api/setup", {"dismissed": True})
        selector = '#inspect .checkpoint-retry' if retry else '#inspect .approval[data-action="commit"] [data-decision="approve"]'
        expected = ("Boolean(document.querySelector('#inspect #decision-2 > .is-error')?.textContent)" if failed else
                    "document.querySelector('#inspect .checkpoint-state')?.textContent === 'Verified / Checkpointed'")
        shots = self.workflow / "evidence/companion"; shots.mkdir(parents=True, exist_ok=True)
        steps = [{"viewport": {"width": 1280, "height": 900}}, {"goto": "#inspect/2"},
                 {"waitFor": f"document.querySelector({json.dumps(selector)})?.disabled === false"},
                 {"screenshot": str(shots / ("retry-desktop.png" if retry else "pending-desktop.png"))},
                 {"click": selector}, {"waitFor": expected},
                 {"viewport": {"width": 390, "height": 844}},
                 {"eval": "if(document.documentElement.scrollWidth>390) throw Error('narrow overflow')"},
                 {"screenshot": str(shots / ("held-narrow.png" if failed else "checkpointed-narrow.png"))}]
        result = run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=steps)
        self.assertEqual(result["errors"], [])
        self.browser_actions.append("retry_checkpoint" if retry else "approve_commit")

    def assert_completed(self):
        self.wait(lambda: all(len((self.ledger(n).get("branch") or {}).get("checkpoints", [])) == 1 for n in (2, 3)),
                  "both real workflows to checkpoint without another Start")
        self.wait(lambda: all("execution queue:" in (self.workflow / "executions" / f"{n}.{n}-w1.log").read_text()
                              for n in (2, 3)), "both real supervisors to settle")
        for job in self.jobs: job.wait(timeout=30)
        predecessor, successor = self.ledger(2), self.ledger(3)
        self.assertIsNone(predecessor.get("active"))
        self.assertEqual(predecessor["history"][-1]["outcome"], "completed")
        held = predecessor["branch"]["checkpoints"][0]["sha"]
        self.assertEqual(successor["branch"]["base_sha"], held)
        self.assertIn({"task_id": 2, "sha": held}, successor["branch"]["carried"])
        successor_row = successor.get("active") or successor["history"][-1]
        self.assertLessEqual(predecessor["history"][-1]["ended_at"], successor_row["claimed_at"])
        commits_before_replay = self.git("rev-list", "--all", "--count")
        execution = next(r for r in self.ticket(2)["approval_requests"] if r["action"] == "task_execute")
        self.assertEqual(self.approval(2, execution, checkpoint=self.initial_checkpoint_grant)[0], 200)
        checkpoint = next(r for r in self.ticket(2)["approval_requests"] if r["action"] == "commit")
        self.assertEqual(self.approval(2, checkpoint)[0], 200)
        self.assertEqual(self.git("rev-list", "--all", "--count"), commits_before_replay)
        self.assertEqual(sorted((r["task"], r["provider"]) for r in self.calls()),
                         [(2, "claude"), (2, "codex"), (3, "claude"), (3, "codex")])
        for task_id in (2, 3):
            ticket, ledger = self.ticket(task_id), self.ledger(task_id)
            self.assertEqual(ticket["status"], "DONE")
            approvals = [r for r in ticket["approval_requests"] if r["action"] == "task_execute"]
            self.assertEqual(len(approvals), 1); self.assertEqual(approvals[0]["state"], "approved")
            rows = [*(ledger.get("history") or []), *([ledger["active"]] if ledger.get("active") else [])]
            self.assertEqual({r["workflow_id"] for r in rows}, {f"{task_id}-w1"})
            workflow = rows[-1]
            self.assertEqual(workflow["settings"]["worker_readiness"], 1)
            attempts = [a for a in workflow["attempts"] if a["role"] != "validator"]
            self.assertEqual([a["role"] for a in attempts], ["writer", "reviewer"])
            self.assertTrue(all(a.get("worker_readiness_result") for a in attempts), attempts)
            recorded_runtime = te.worker_runtime_path(self.workflow, task_id, f"{task_id}-w1").read_text().strip()
            self.assertEqual(recorded_runtime, str(self.runtime))
            proof = json.loads((self.workflow / "executions" / str(task_id) / f"{task_id}-w1.served.json").read_text())
            self.assertEqual(proof["state"], "verified")
            self.assertEqual({r["path"] for r in proof["files"]},
                             set(ASSETS) if task_id == 2 else {"static/calculator.js"})
            for row in proof["files"]:
                self.assertEqual(row["served"], "/" + row["path"])
                self.assertTrue(row["served_sha256"], row)
                self.assertEqual(row["served_sha256"], row["reviewed_sha256"])
                self.assertEqual(row["runtime_sha256"], row["reviewed_sha256"])
            self.assertTrue(all(proof["browser"][width]["ok"] for width in ("desktop", "narrow")))
            self.assertTrue(all(v["state"] == "passed" for v in ledger["validation_evidence"].values()))
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("remote"), "")
        self.assertEqual(task_queue.QueueStore(self.workflow).load().get("checkpoint_authorizations", []), [])

    def test_initial_consent_checkpoints_and_hands_off_in_real_processes(self):
        self.prepare(True)
        self.assert_completed()

    def test_companion_commit_click_hands_off_in_real_processes(self):
        self.prepare(False)
        self.wait(self.pending_commit, "immediate Companion commit decision")
        self.assertEqual(task_queue.QueueStore(self.workflow).load()["entries"][0]["task_id"], 3)
        self.assertFalse([r for r in self.calls() if r["task"] == 3])
        self.click_commit()
        self.assert_completed()

    def test_companion_retry_recovers_a_refused_commit_without_another_model_run(self):
        self.prepare(False)
        self.wait(self.pending_commit, "immediate Companion commit decision")
        hook = self.repo / ".git/hooks/pre-commit"; hook.write_text("#!/bin/sh\nexit 1\n"); hook.chmod(0o755)
        self.click_commit(failed=True)
        self.assertTrue((self.ledger(2).get("branch") or {}).get("finalization_error"))
        self.assertFalse([r for r in self.calls() if r["task"] == 3])
        hook.unlink()
        self.click_commit(retry=True)
        self.assert_completed()

    def owned_processes(self):
        """Inspect only this generated fixture's paths; never signal a PID discovered here."""
        try:
            found = subprocess.run(["ps", "-axww", "-o", "pid=,command="],
                                   capture_output=True, text=True, timeout=10)
            if found.returncode: return None
        except (OSError, subprocess.TimeoutExpired):
            return None
        owned = []
        for line in found.stdout.splitlines():
            try:
                pid, command = line.strip().split(None, 1)
                args = shlex.split(command)
            except ValueError:
                if str(self.tmp) in line: return None
                continue
            candidates = [arg.split("=", 1)[-1] for arg in args]
            if any(arg == str(self.tmp) or arg.startswith(str(self.tmp) + os.sep) for arg in candidates):
                owned.append(int(pid))
        return owned

    def stop_owned_workers(self):
        with contextlib.suppress(Exception):
            board = te.store.Board(self.workflow, self.repo, runs_dir=self.runs)
            preferences = project_settings.load(board)
            if preferences["projects"].get(str(self.repo), {}).get("mode") == "managed":
                project_settings.update(board, str(self.repo), mode="managed", paused=True,
                                        expected_revision=preferences["revision"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.owned_processes() == [] and all(te._worker_gone(self.workflow, n) for n in (2, 3)):
                return True
            time.sleep(.1)
        for process in self.jobs:
            if process.poll() is None:
                with contextlib.suppress(OSError): os.killpg(process.pid, signal.SIGTERM)
                with contextlib.suppress(subprocess.TimeoutExpired): process.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.owned_processes() == [] and all(te._worker_gone(self.workflow, n) for n in (2, 3)):
                return True
            time.sleep(.1)
        return False

    def finish_fixture(self):
        try:
            if self.evidence_directory and self.httpd and all(
                    (self.workflow / "tickets" / f"{n}.json").is_file() for n in (2, 3)):
                self.save_evidence(self.evidence_directory)
        finally:
            safe = self.stop_owned_workers()
            for instance in reversed(self.servers):
                instance.shutdown(); instance.server_close()
            if safe:
                shutil.rmtree(self.tmp)
            else:
                self.fail(f"Fixture and scripted provider CLIs retained at {self.tmp}: worker ownership did not settle")

    def save_evidence(self, directory):
        directory.mkdir(parents=True)
        shutil.copytree(self.workflow, directory / "workflow")
        shutil.copytree(self.runs, directory / "runs")
        self.git("bundle", "create", str(directory / "repository.bundle"), "--all")
        (directory / "timeline.json").write_text(json.dumps({"kind": "issue49-process-lifecycle/v1",
            "real_provider_model_invocations": 0, "mcp_permission_prompts": None,
            "provider_stand_in_invocations": self.calls(), "in_process_worker_calls": 0,
            "fixture_http_actions": self.client_actions, "fixture_native_actions": self.browser_actions,
            "real_human_interventions": None, "real_provider_budget_verification": "not exercised",
            "queue": task_queue.QueueStore(self.workflow).load(),
            "tasks": {str(n): {"ticket": self.ticket(n), "ledger": self.ledger(n)} for n in (2, 3)}}, indent=2))

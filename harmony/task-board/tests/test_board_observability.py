#!/usr/bin/env python3
"""Board checks: the completed-card run line and the board basics.

Everything runs against temporary workflow and run-record directories on an
ephemeral loopback port; no live ticket or run record is read.

    python3 -B -m unittest discover -s task-board/tests -p 'test_*.py'
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "task-board"))
sys.path.insert(0, str(ROOT / "direct-workflow"))

import direct_run_recorder as rec  # noqa: E402
import run_observability  # noqa: E402
import server  # noqa: E402


def ticket(task_id: int, status: str) -> dict:
    return {"schema_version": 2, "id": task_id, "title": f"Fixture {task_id}", "status": status,
            "scope": {"summary": "fixture"}, "acceptance_criteria": ["fixture"],
            "authorization": {"granted": False}, "blocker": None}


def run_record(task: str, run_id: str, output: int, *, wall: int | None = 60000) -> dict:
    usage = {"input_tokens": 10, "cache_creation_input_tokens": 100,
             "cache_read_input_tokens": 1000, "output_tokens": output}
    result = {"type": "result", "subtype": "success", "is_error": False, "session_id": run_id,
              "duration_ms": None, "usage": usage}
    return rec.build_record(
        task_id=task, run_id=run_id, role="writer", model_requested="claude-opus-5-5",
        events=[result], exit_code=0, wall_duration_ms=wall, started_at="2026-10-01T00:00:00Z",
        ended_at=None, argv=None, stream_path=None, api_key_env_present=False,
    )


class FakeQuota:
    """Stands in for the quota source, so no test starts codex or reads a login."""

    def __init__(self) -> None:
        self.calls = 0

    def payload(self) -> dict:
        self.calls += 1
        return {"providers": {"codex": {"available": False, "note": "fixture"},
                              "claude": {"available": False, "note": "fixture"}}}


class BoardFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="task-board-obs-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.workflow = self.repo / ".workflow"
        (self.workflow / "tickets").mkdir(parents=True)
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        for task_id, status in ((1, "DONE"), (2, "IMPLEMENTING"), (3, "DONE"), (4, "DONE")):
            (self.workflow / "tickets" / f"{task_id}.json").write_text(json.dumps(ticket(task_id, status)))
        records = [run_record("1", "1-writer", 500), run_record("1", "1-correction", 1500, wall=30000),
                   run_record("2", "2-writer", 7), run_record("4", "4-writer", 9, wall=None)]
        for record in records:
            (self.runs / f"{record['run_id']}.json").write_text(json.dumps(record))

        self.quota = FakeQuota()
        self.httpd = server.build_server(self.repo, self.workflow, port=0, session="test", actor="test",
                                         runs_dir=self.runs, quota=self.quota)
        self.port = self.httpd.server_address[1]
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def register_companion(self):
        from harmony import codex_bridge
        self.enterContext(mock.patch.object(codex_bridge, "registry_dir", return_value=self.tmp / "discovery" / "companions"))
        return self.enterContext(codex_bridge.advertise(self.httpd, {
            "root": self.repo, "workflow_dir": self.workflow, "config": None,
        }))

    def request(self, method: str, path: str, body: dict | None = None, *, credential="operator"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}", "Connection": "close"}
        if credential:
            headers["Authorization"] = "Bearer " + getattr(self.httpd, f"{credential}_token")
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data

    def cards(self) -> dict:
        status, data = self.request("GET", "/api/board")
        self.assertEqual(status, 200)
        return {card["id"]: card for card in json.loads(data)["cards"]}


class DirectClaudeTracking(BoardFixture):
    def test_sensor_owns_interactive_usage_even_after_heartbeat_loss_and_task_switch(self):
        from harmony import claude_sensor, project_settings

        board = self.register_companion()
        project_settings.update(self.httpd.board, str(self.repo), mode="track", paused=False,
                                expected_revision=project_settings.load(self.httpd.board)["revision"])
        sensor = mock.Mock()
        self.httpd.claude_sensor = sensor
        sensor.sample.return_value = {"state": "fresh", "value": {"event": "heartbeat"}}
        sensor.turn_usage.return_value = [11, 22, 33, 44]
        session = "10000000-0000-0000-0000-000000000001"
        first = self.runs / f"claude-interactive-{session}.json"

        def track(name, observed, **data):
            status, body = self.request("POST", "/api/claude-tracking", {
                "instance": board["instance"], "session": session, "cwd": str(self.repo),
                "event": name, "observed": observed, **data}, credential="agent")
            self.assertEqual(status, 200, body)

        track("UserPromptSubmit", 100, select_task=2, usage=[100] * 4)
        track("Stop", 200, usage=[500] * 4)
        sensor.turn_usage.assert_called_once_with(session, 100, 200)
        tokens = json.loads(first.read_bytes())["tokens"]
        self.assertEqual(tokens["source"], claude_sensor.SOURCE)
        self.assertEqual([tokens[f] for f in rec.USAGE_FIELDS], [11, 22, 33, 44])
        sensor.sample.return_value = {"state": "absent", "value": None}
        sensor.turn_usage.return_value = None
        track("UserPromptSubmit", 300, select_task=4, usage=[500] * 4)
        track("Stop", 400, usage=[800] * 4)
        second = self.runs / f"claude-interactive-{session}-task-4.json"
        self.assertNotIn("tokens", json.loads(second.read_bytes()))
        self.assertEqual(json.loads(first.read_bytes())["tokens"], tokens)

    def test_user_hook_tracks_work_from_another_project(self):
        from harmony import claude_tracking, codex_bridge, task_queue

        settings_path = self.tmp / "claude-home" / "settings.json"
        settings_path.parent.mkdir()
        existing_hook = {"hooks": [{"type": "command", "command": "echo retained"}]}
        settings_path.write_text(json.dumps({"hooks": {"Stop": [existing_hook]}, "permissions": {"allow": []}}))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(settings_path.parent)}):
            claude_tracking.install()
            self.assertTrue(claude_tracking.is_installed())
        settings = json.loads(settings_path.read_text())
        self.assertEqual(settings["hooks"]["Stop"][0], existing_hook)
        self.assertEqual(settings["permissions"], {"allow": []})
        before = settings_path.read_bytes()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(settings_path.parent)}):
            claude_tracking.install()
        self.assertEqual(settings_path.read_bytes(), before)

        transcript = self.tmp / "session.jsonl"
        session = "12345678-1234-1234-1234-123456789abc"
        project = {"root": self.repo.resolve(), "workflow_dir": self.workflow.resolve(), "config": None}
        env = {key: value for key, value in os.environ.items() if key not in ("HARMONY_TASK_ID", "HARMONY_RECORDING_RUN")}
        env["TMPDIR"] = str(self.tmp)
        env["CLAUDE_CONFIG_DIR"] = str(settings_path.parent)
        work_project = self.tmp / "another-project"
        cwd = work_project / "src"
        cwd.mkdir(parents=True)
        (work_project / ".git").mkdir()

        def emit(event, prompt="private prompt", **extra_env):
            hook = settings["hooks"][event][-1]["hooks"][0]["command"]
            payload = {"hook_event_name": event, "session_id": session, "cwd": str(cwd),
                       "transcript_path": str(transcript), "prompt": prompt}
            reply = subprocess.run(hook, shell=True, input=json.dumps(payload), text=True,
                                   env={**env, **extra_env}, check=True, timeout=10, capture_output=True)
            return json.loads(reply.stdout) if reply.stdout else {}

        def message(message_id, input_tokens, output_tokens):
            return {"type": "assistant", "message": {"id": message_id, "usage": {
                "input_tokens": input_tokens, "cache_creation_input_tokens": 2,
                "cache_read_input_tokens": 10, "output_tokens": output_tokens},
                "content": "private response"}}

        with mock.patch.object(codex_bridge, "registry_dir",
                               return_value=self.tmp / f"harmony-{os.getuid()}" / "companions"):
            self.assertIn("Harmony not connected", emit("SessionStart")["systemMessage"])
            with codex_bridge.advertise(self.httpd, project):
                self.assertIn("Harmony is Off", emit("SessionStart")["systemMessage"])
                emit("UserPromptSubmit")
                self.assertEqual(len(self.cards()), 4)
                from harmony import project_settings
                project_settings.update(self.httpd.board, str(work_project.resolve()), mode="track", paused=False,
                                        expected_revision=project_settings.load(self.httpd.board)["revision"])
                revision = task_queue.QueueStore(self.workflow).load()["revision"]
                task_queue.set_provider_enabled(self.httpd.board, provider="codex", enabled=False,
                                                expected_revision=revision)
                self.assertEqual(emit("SessionStart"), {"systemMessage": "Harmony connected"})
                self.assertEqual(emit("SessionStart", HARMONY_RECORDING_RUN="1"), {})
                emit("UserPromptSubmit", HARMONY_RECORDING_RUN="1")
                self.assertEqual(len(self.cards()), 4)
                transcript.write_text(json.dumps(message("previous", 40, 80)) + "\n")
                reply = emit("UserPromptSubmit")
                self.assertIn("Session tracking does not create task cards", reply["systemMessage"])
                self.assertEqual(len(self.cards()), 4)
                emit("UserPromptSubmit", "Harmony new task: First real problem")
                task_id = max(self.cards())
                self.assertEqual(self.cards()[task_id]["board"]["stage"], "In Progress")
                with transcript.open("a") as out:
                    for entry in (message("new", 3, 5), message("new", 3, 6)):
                        out.write(json.dumps(entry) + "\n")
                emit("Stop")
                emit("UserPromptSubmit")
                emit("Stop")
                reply = emit("UserPromptSubmit", "Harmony task #2: Work on the second task")
                self.assertIn("task #2", reply["systemMessage"])
                with transcript.open("a") as out:
                    out.write(json.dumps(message("task2", 11, 13)) + "\n")
                emit("Stop")
                reply = emit("UserPromptSubmit", "Harmony new task: A new problem\nDo the work.")
                new_task = max(self.cards())
                self.assertIn(f"task #{new_task}", reply["systemMessage"])
                self.assertEqual(self.cards()[new_task]["title"], "A new problem")
                with transcript.open("a") as out:
                    out.write(json.dumps(message("new-task", 31, 32)) + "\n")
                emit("Stop")
                reply = emit("UserPromptSubmit", f"Harmony task #{task_id}: Continue the first task")
                self.assertIn(f"task #{task_id}", reply["systemMessage"])
                with transcript.open("a") as out:
                    out.write(json.dumps(message("first-again", 2, 4)) + "\n")
                emit("Stop")
                emit("SessionEnd")
                revision = self.cards()[task_id]['board']['revision']
                status, _ = self.request('POST', f'/api/tasks/{task_id}/cancel', {
                    'expected_revision': revision, 'request_id': 'cancel-tracked-session'})
                self.assertEqual(status, 200)
                saved = (self.runs / f'claude-interactive-{session}.json').read_bytes()
                self.assertIn('cancelled task stays cancelled', emit('UserPromptSubmit')['systemMessage'])
                emit('Stop')
                self.assertEqual((self.runs / f'claude-interactive-{session}.json').read_bytes(), saved)

        self.assertEqual(len(self.cards()), 6)
        self.assertEqual(self.cards()[task_id]['status'], 'CANCELLED')
        status, data = self.request("GET", f"/api/observability/{task_id}")
        self.assertEqual(status, 200)
        summary = json.loads(data)["task"]["summary"]
        self.assertEqual(summary["run_count"], 1)
        self.assertEqual(summary["runs"][0]["tokens"],
                         {"uncached_input": 5, "cache_creation_input": 4, "cached_input": 20, "output": 10})
        for other_task, expected_input in ((2, 11), (new_task, 31)):
            status, data = self.request("GET", f"/api/observability/{other_task}")
            self.assertEqual(status, 200)
            runs = json.loads(data)["task"]["summary"]["runs"]
            direct = next(row for row in runs if row["role"] == "direct")
            self.assertEqual(direct["tokens"]["uncached_input"], expected_input)
        record = self.runs / f"claude-interactive-{session}.json"
        record_text = record.read_text()
        self.assertNotIn("private prompt", record_text)
        self.assertNotIn("private response", record_text)
        self.assertEqual(json.loads(record_text)["origin_project"], str(work_project.resolve()))
        self.assertIn(str(work_project.resolve()), self.cards()[task_id]["details"])
        self.assertFalse((work_project / ".claude").exists())


class CompletedCardLine(BoardFixture):
    def test_inspect_endpoint_is_read_only_and_missing_evidence_is_explicit(self):
        before = {p: p.read_bytes() for directory in (self.workflow, self.runs)
                  for p in directory.rglob("*") if p.is_file()}
        status, data = self.request("GET", "/api/inspect/1")
        self.assertEqual(status, 200)
        report = json.loads(data)["report"]
        self.assertEqual(len(report["runs"]), 2)
        self.assertFalse(report["checks"])
        self.assertTrue(any("test" in gap for gap in report["gaps"]))
        self.assertEqual(before, {p: p.read_bytes() for directory in (self.workflow, self.runs)
                                  for p in directory.rglob("*") if p.is_file()})
        self.assertEqual(self.request("GET", "/api/inspect/../1")[0], 400)

    def test_tour_preferences_persist_separately_and_cannot_modify_setup_or_tasks(self):
        from harmony import onboarding
        original = {"dismissed": True, "workflow": {"state": "verified", "task_id": "66", "evidence": ["unchanged"]}}
        onboarding.save_state(self.workflow, original)
        before = {p: p.read_bytes() for directory in (self.workflow / "tickets", self.runs)
                  for p in directory.rglob("*") if p.is_file()}
        self.assertEqual(json.loads(self.request("GET", "/api/tour")[1])["status"], "not_started")
        self.assertEqual(self.request("POST", "/api/tour", {"status": "skipped"})[0], 200)
        self.assertEqual(json.loads(self.request("GET", "/api/tour")[1])["status"], "skipped")
        self.assertEqual(self.request("POST", "/api/tour", {"status": "completed"})[0], 200)
        self.request("POST", "/api/tour", {"status": "skipped"})
        self.assertEqual(json.loads(self.request("GET", "/api/tour")[1])["status"], "completed")
        # A fresh server object has no preference cache: this survives process restart.
        restarted = object.__new__(server.BoardServer)
        restarted.board = type("Board", (), {"workflow": self.workflow})()
        self.assertEqual(restarted.tour_state()["status"], "completed")
        state = onboarding.read_state(self.workflow)
        self.assertEqual({k:v for k,v in state.items() if k != "tour"}, original)
        self.assertEqual(before, {p:p.read_bytes() for directory in (self.workflow / "tickets", self.runs)
                                  for p in directory.rglob("*") if p.is_file()})
        for payload in ({"status": "verified"}, {"status": "completed", "workflow": {"state": "verified"}}, {"task_id": 66}):
            self.assertEqual(self.request("POST", "/api/tour", payload)[0], 400)

    def test_retired_tour_screenshots_and_traversal_are_not_served(self):
        for name in ("observability", "tasks", "inspect"):
            for suffix in ("", "-narrow"):
                self.assertEqual(self.request("GET", f"/tour-{name}{suffix}.png")[0], 404)
        self.assertEqual(self.request("GET", "/tour-../onboarding.json")[0], 404)

    def test_original_tour_workflow_asset_is_unchanged_and_explicit(self):
        import hashlib
        status, data = self.request("GET", "/tour-workflow.png")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         "f57640199165f8b32cea7f742c95ad0dab01eb34923c1d242619d0fbb01f081b")
        self.assertEqual(self.request("GET", "/docs/images/workflow.png")[0], 404)

    def test_setup_state_is_separate_from_tickets_and_reports_readiness(self):
        before = sorted(path.name for path in (self.workflow / "tickets").glob("*.json"))
        status, data = self.request("GET", "/api/setup")
        self.assertEqual(status, 200)
        setup = json.loads(data)
        self.assertFalse(setup["dismissed"])
        self.assertEqual({"codex", "claude", "codex_connection", "harmony_setup_skill"},
                         {item["id"] for item in setup["checks"]})
        status, data = self.request("POST", "/api/setup", {"dismissed": True})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["dismissed"])
        self.assertEqual(before, sorted(path.name for path in (self.workflow / "tickets").glob("*.json")))
        self.assertEqual(json.loads((self.workflow / "onboarding.json").read_text()), {"dismissed": True})

    def test_setup_state_rejects_unexpected_fields(self):
        self.assertEqual(self.request("POST", "/api/setup", {"dismissed": True, "task_id": 9})[0], 400)

    def test_setup_dismissal_merges_and_failed_save_is_reported_without_changes(self):
        from harmony import onboarding
        original = {"dismissed": False, "tour": {"version": 1, "status": "skipped"},
                    "workflow": {"state": "in_progress", "task_id": "1"}, "other": [1]}
        onboarding.save_state(self.workflow, original)
        self.assertEqual(self.request("POST", "/api/setup", {"dismissed": True})[0], 200)
        self.assertEqual(onboarding.read_state(self.workflow), {**original, "dismissed": True})
        # A fresh read (as after a page refresh or restart) still reports the dismissal.
        self.assertTrue(json.loads(self.request("GET", "/api/setup")[1])["dismissed"])
        before = (self.workflow / "onboarding.json").read_bytes()
        with mock.patch.object(onboarding, "save_state", side_effect=PermissionError(13, "Permission denied")):
            status, data = self.request("POST", "/api/setup", {"dismissed": True})
        self.assertEqual(status, 500)
        self.assertIn("could not save setup state", json.loads(data)["error"])
        self.assertEqual(before, (self.workflow / "onboarding.json").read_bytes())


class CompanionAuthentication(BoardFixture):
    def test_companion_requires_credentials_and_reserves_operator_routes(self):
        self.assertEqual(self.request("GET", "/", credential=None)[0], 200)
        for path in ("/api/board", "/api/runtime", "/api/harmony-connection", "/api/inspect/1/logs.zip"):
            self.assertEqual(self.request("GET", path, credential=None)[0], 401)
        self.assertEqual(self.request("GET", "/api/board", credential="agent")[0], 200)
        for path in ("/api/tasks/1/approval/decide", "/api/tasks/1/budget/authorize",
                     "/api/tasks/1/completion-policy", "/api/queue/decide", "/api/codex-tool-consent"):
            self.assertEqual(self.request("POST", path, {"unused": True}, credential="agent")[0], 403)
        for path in ("/api/inspect/1/logs.zip", "/api/inspect/1/logs.zip?include_evidence=1"):
            self.assertEqual(self.request("GET", path, credential="agent")[0], 403)


class SetupHelpPage(BoardFixture):
    def headers(self, method: str, path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, headers={"Host": f"127.0.0.1:{self.port}", "Connection": "close"})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def test_setup_help_link_serves_canonical_guide_with_working_anchors(self):
        import re
        response, data = self.headers("GET", "/help/troubleshooting?from=setup")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
        self.assertIn("script-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        page = data.decode()
        self.assertNotIn("<script", page)
        ids = set(re.findall(r' id="([^"]+)"', page))
        # The Setup link's fragment, and every in-document link, resolve on this page.
        index = (Path(server.__file__).parent / "static" / "index.html").read_text()
        fragment = re.search(r'id="setup-help" href="/help/troubleshooting#([^"]+)"', index).group(1)
        self.assertIn(fragment, ids)
        self.assertTrue({"the-terminal-says-nlh-command-not-found", "claude-cannot-edit-a-file"} <= ids)
        for target in re.findall(r'href="#([^"]+)"', page):
            self.assertIn(target, ids)
        # Q&A content comes from the canonical document, not a copy.
        source = (Path(server.__file__).parents[2] / "docs" / "troubleshooting.md").read_text()
        for heading in re.findall(r"(?m)^## (.+)$", source):
            self.assertIn(html.escape(heading, quote=False), page)
        self.assertIn("&#x27;Edit(//private/tmp/demo/arithmetic.py)&#x27;", page)
        # External links leave safely; other repository documents are named, not served.
        for anchor in re.findall(r"<a [^>]*>", page):
            href = re.search(r'href="([^"]+)"', anchor).group(1)
            self.assertTrue(href == "/" or href.startswith(("#", "https://")), href)
            if href.startswith("https://"):
                self.assertIn('rel="noopener noreferrer"', anchor)
        self.assertIn("<code>docs/faq.md</code> in the Harmony folder", page)
        self.assertIn("<code>README.md</code> in the Harmony folder", page)
        head, body = self.headers("HEAD", "/help/troubleshooting")
        self.assertEqual((head.status, body), (200, b""))

    def test_help_route_is_not_a_file_route(self):
        for path in ("/help/troubleshooting.md", "/help/../onboarding.json", "/help/%2e%2e/onboarding.json",
                     "/docs/troubleshooting.md", "/help/faq", "/help/troubleshooting/"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_missing_guide_is_a_controlled_error(self):
        with mock.patch.object(server, "HELP_SOURCES", (self.tmp / "absent.md",)):
            status, data = self.request("GET", "/help/troubleshooting")
        self.assertEqual(status, 404)
        self.assertIn("docs/troubleshooting.md", json.loads(data)["error"])

    def test_renderer_escapes_markup_and_drops_unsafe_links(self):
        page = server.render_help("# T <b>\n\n<script>alert(1)</script> [x](javascript:alert(1)) "
                                  "[y](https://e.test/?a=1&b=\"2) `<i>`\n\n| a | <img> |\n| --- | --- |\n| 1 | 2 |\n")
        self.assertNotIn("<script>", page)
        self.assertNotIn("<b>", page)
        self.assertNotIn("<img>", page)
        self.assertNotIn('href="javascript', page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("<code>&lt;i&gt;</code>", page)
        self.assertIn('href="https://e.test/?a=1&amp;b=&quot;2"', page)

    def test_done_task_gets_the_shared_summary_line(self):
        card = self.cards()[1]["observability"]
        expected = run_observability.card_metrics(run_observability.summarize_task_dir(self.runs, "1"))
        self.assertEqual(card, expected)
        self.assertEqual(card["line"], "4.2k tok · 1m 30s")

    def test_only_tasks_with_records_get_a_line(self):
        cards = self.cards()
        # An active task with an attributed completed run gets the same shared line.
        self.assertEqual(cards[2]["observability"]["line"], "1.1k tok · 1m 00s")
        self.assertEqual(cards[2]["observability"]["running"], 0)
        self.assertIsNone(cards[3]["observability"])  # DONE without records

    def test_unsafe_duration_is_left_out(self):
        line = self.cards()[4]["observability"]["line"]
        self.assertEqual(line, "1.1k tok")
        self.assertIsNone(self.cards()[4]["observability"]["duration_ms"])

    def test_the_server_does_no_calculation_of_its_own(self):
        original = run_observability.card_metrics
        run_observability.card_metrics = lambda summary, live=None: {"line": f"shared:{summary['run_count']}"}
        try:
            self.assertEqual(self.cards()[1]["observability"], {"line": "shared:2"})
        finally:
            run_observability.card_metrics = original

    def test_page_has_the_metrics_slot(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'class="run-metrics" hidden', page)


def add_running_review(fixture: BoardFixture) -> None:
    """Task 2: a graph with a running review phase and a live Codex reviewer run."""
    graph = {"kind": "task-graph/v1", "task_id": "2", "nodes": [
        {"id": "implement", "type": "implement", "role": "writer", "state": "completed",
         "run_ids": ["2-writer"], "started_at": "2026-10-01T00:00:00Z"},
        {"id": "review-1", "type": "review", "role": "reviewer", "state": "running", "run_ids": ["2-review"]}]}
    (fixture.workflow / "graphs").mkdir()
    (fixture.workflow / "graphs" / "2.json").write_text(json.dumps(graph))
    telemetry = rec.Telemetry("codex")
    telemetry.feed({"type": "item.started", "item": {"type": "command_execution"}}, datetime.now(timezone.utc).isoformat())
    (fixture.runs / "2-review.json").write_text(json.dumps({
        "schema": rec.SCHEMA, "run_id": "2-review", "task_id": "2", "role": "reviewer", "provider": "codex",
        "status": "running", "started_at": "2026-10-01T00:04:00Z",
        "model": {"requested": {"value": "gpt-5.5", "source": "recorder.argv"}},
        "recorder": {"pid": os.getpid(), "host": rec.socket.gethostname()},
        "telemetry": telemetry.snapshot()}))


class CompanionObservability(BoardFixture):
    """The Observability tab's data: the shared library's per-task view, read-only."""

    def setUp(self) -> None:
        super().setUp()
        add_running_review(self)

    def observability(self) -> dict:
        status, data = self.request("GET", "/api/observability")
        self.assertEqual(status, 200)
        return json.loads(data)

    def test_partial_subagent_usage_is_visible_on_card_and_aggregate(self):
        record = run_record("1", "partial-claude", 500)
        result = {"type": "result", "usage": dict.fromkeys(rec.USAGE_FIELDS.values(), 500)}
        record["tokens"] = rec.claude_tokens([{"type": "tool_progress", "parent_tool_use_id": "child"}, result], result)
        (self.runs / "partial-claude.json").write_text(json.dumps(record))
        view = next(row for row in self.observability()["tasks"] if row["task_id"] == "1")
        summary = view["summary"]
        self.assertIsNone(summary["tokens"]["output"])
        self.assertEqual(summary["tokens"]["partial_subagent_runs"], 1)
        groups = summary["attribution"]["by_provider_model"]
        self.assertEqual(groups[0]["partial_subagent_runs"], 1)
        self.assertIsNone(groups[0]["total"])
        self.assertIn("1 run missing subagent usage", run_observability.card_metrics(summary)["line"])
        self.assertIn("1 run missing subagent usage", run_observability.render_summary(summary))
        status, data = self.request("GET", "/api/inspect/1")
        self.assertEqual(status, 200)
        report = json.loads(data)["report"]
        self.assertIsNone(report["accounting"]["task_processed_tokens"])
        self.assertEqual(report["accounting"]["partial_subagent_runs"], 1)
        partial_cycle = next(c for c in report["cycles"] if c["metrics"]["partial_subagent_runs"])
        self.assertIsNone(partial_cycle["metrics"]["processed_tokens"])

    def test_startup_upgrades_retained_usage_once_and_preserves_reported_counters(self):
        record = run_record("1", "retained-claude", 500)
        session = record["session_id"]["value"]
        path = self.runs / "retained-claude.json"
        stream = path.with_suffix(".stream.jsonl")
        record["stream_path"] = str(stream)
        original = {field: record["tokens"][field] for field in rec.USAGE_FIELDS}
        path.write_text(json.dumps(record))
        path.chmod(0o600)
        result = {"type": "result", "session_id": session,
                  "usage": dict(zip(rec.USAGE_FIELDS.values(), original.values()))}
        child = {"type": "tool_progress", "parent_tool_use_id": "child", "session_id": session}
        stream.write_text("".join(json.dumps(row) + "\n" for row in (child, result)))
        from harmony import claude_sensor
        with mock.patch.object(claude_sensor, "install", return_value={"state": "old", "reason": "old CLI"}) as setup:
            self.httpd.prepare_observability()
            setup.assert_called_with(automatic=True)
            first = path.read_bytes()
            tokens = json.loads(first)["tokens"]
            self.assertEqual(tokens["previous_reported"], original)
            self.assertEqual(tokens["breakdown"]["subagent_coverage"], "partial")
            self.assertIsNone(tokens["output"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.httpd.prepare_observability()
            self.assertEqual(path.read_bytes(), first)

    def test_claude_sensor_joins_exact_active_session_and_reports_down(self):
        from harmony import claude_sensor
        session = "10000000-0000-0000-0000-000000000001"
        root = self.tmp / "sensor"
        root.mkdir(mode=0o700)
        journal = root / f"{session}.jsonl"
        journal.write_text(json.dumps({"version": 1, "session_id": session, "event": "heartbeat",
            "running": True, "measured_at": 995_000, "usage": {"context": {"tokens": 123}}, "agents": []}) + "\n")
        journal.chmod(0o600)
        now = [1000]
        self.httpd.claude_sensor = claude_sensor.Collector(root, clock=lambda: now[0])
        path = self.runs / "2-review.json"
        run = json.loads(path.read_text())
        run.update(provider="claude")
        run["session_id"] = {"value": session}
        path.write_text(json.dumps(run))
        view = self.observability()["tasks"][0]
        self.assertEqual(view["live"][0]["claude_sensor"]["value"]["usage"]["context"]["tokens"], 123)
        now[0] = 1005
        self.assertEqual(self.observability()["sensor_health"]["down"], 1)
        run["session_id"] = {"value": "10000000-0000-0000-0000-000000000002"}
        path.write_text(json.dumps(run))
        view = self.observability()["tasks"][0]
        self.assertEqual(view["live"][0]["claude_sensor"]["state"], "absent")

    def test_running_task_comes_first_with_live_phase_and_unknown_tokens(self):
        payload = self.observability()
        self.assertTrue(payload["available"])
        first = payload["tasks"][0]
        self.assertEqual((first["task_id"], first["title"], first["status"]), ("2", "Fixture 2", "IMPLEMENTING"))
        live = first["live"][0]
        self.assertEqual((live["state"], live["role_label"], live["provider"]), ("running", "Reviewer", "codex"))
        # The pid is alive but is this test runner, not the task's recorder: never shown as active.
        self.assertFalse(live["active"]["confirmed"])
        self.assertEqual(live["telemetry"]["phase"], "running a command")
        self.assertIsNone(live["telemetry"]["last_measured_at"])
        self.assertIsNone(live["telemetry"]["context"]["tokens"])
        phases = {p["id"]: p for p in first["phases"]}
        self.assertEqual(phases["implement"]["runs"][0]["status"], "recorded")
        # A live pid without the recorder proof never claims a running phase run.
        self.assertEqual(phases["review-1"]["runs"][0]["status"], "running (unconfirmed)")
        proof = {"confirmed": True, "basis": "fixture proof"}
        with unittest.mock.patch.object(run_observability, "confirm_active", lambda *a, **k: proof):
            first = self.observability()["tasks"][0]
        phases = {p["id"]: p for p in first["phases"]}
        self.assertEqual(phases["review-1"]["runs"][0]["status"], "running")
        self.assertEqual({t["task_id"] for t in payload["tasks"]}, {"1", "2", "4"})

    def test_alive_recorder_goes_quiet_and_new_stream_event_restores_activity(self):
        path = self.runs / "2-review.json"
        raw = json.loads(path.read_text())
        recorded = raw["telemetry"]["last_event_at"]
        raw["telemetry"]["last_event_at"] = (datetime.now(timezone.utc) - timedelta(seconds=31)).isoformat()
        path.write_text(json.dumps(raw))
        proof = {"confirmed": True, "basis": "fixture"}
        with unittest.mock.patch.object(run_observability, "confirm_active", return_value=proof):
            view = self.observability()["tasks"][0]
            self.assertEqual(view["live"][0]["activity"]["state"], "stale")
            self.assertEqual(view["live"][0]["activity"]["max_age"], 30)
            phases = {phase["id"]: phase for phase in view["phases"]}
            self.assertEqual(phases["review-1"]["runs"][0]["status"], "quiet")
            self.assertNotIn("▶", self.cards()[2]["observability"]["line"])
            raw["telemetry"]["last_event_at"] = recorded
            path.write_text(json.dumps(raw))
            self.assertEqual(self.observability()["tasks"][0]["live"][0]["activity"]["state"], "fresh")

    def test_aggregate_run_transcript_and_graph_failures_are_not_absence(self):
        (self.runs / "bad.json").write_text("broken")
        graph = self.workflow / "graphs" / "2.json"
        graph.write_text("broken")
        run = self.runs / "2-review.json"
        raw = json.loads(run.read_text())
        run.write_text(json.dumps({**raw, "unreadable_transcript": 2}))
        self.assertEqual(self.observability()["read_health"], {"run records": 1, "graphs": 1, "transcripts": 2})
        graph.unlink()
        self.assertEqual(self.observability()["read_health"], {"run records": 1, "transcripts": 2})

    def test_resumed_codex_usage_is_served_unknown_with_scope_unverified_apart(self):
        usage = {"input_tokens": 100, "cached_input_tokens": 20, "cache_write_input_tokens": 0, "output_tokens": 7}
        record = rec.build_record(
            task_id="4", run_id="4-resumed", role="reviewer", model_requested="gpt-5.5", provider="codex",
            events=[{"type": "turn.completed", "usage": usage}], exit_code=0, wall_duration_ms=1000,
            started_at="2026-10-01T00:00:00Z", ended_at=None, argv=["codex", "exec", "--json", "-m", "m", "resume", "old"],
            stream_path=None, api_key_env_present=False)
        (self.runs / "4-resumed.json").write_text(json.dumps(record))
        view = next(t for t in self.observability()["tasks"] if t["task_id"] == "4")
        cum = view["telemetry"]["4-resumed"]["cumulative"]
        self.assertEqual((cum["processed_input"], cum["output"], cum["provisional"]), (None, None, None))
        self.assertEqual((cum["scope_unverified"]["processed_input"], cum["scope_unverified"]["output"]), (100, 7))
        self.assertIn("resumed thread", cum["basis"])
        script = self.request("GET", "/app.js")[1].decode()
        self.assertIn('"Reported, scope unverified"', script)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_sparkline_x_is_elapsed_time_not_sample_index(self):
        script = self.request("GET", "/app.js")[1].decode()
        start = script.index("function sparkTimes(")
        source = script[start:script.index("\n}\n", start) + 3]
        series = [{"t": "2026-10-01T00:00:00Z", "v": 1}, {"t": "2026-10-01T00:00:01Z", "v": 2},
                  {"t": "2026-10-01T00:00:10Z", "v": 3}, {"t": None, "v": 4}, {"t": "not a time", "v": 5},
                  {"t": "2026-10-01T00:00:02Z", "v": None}]
        probe = source + (f"\nconst a = sparkTimes({json.dumps(series)}, 'v');"
                          "\nconst same = sparkTimes([{t: '2026-10-01T00:00:00Z', v: 1}, {t: '2026-10-01T00:00:00Z', v: 2}], 'v');"
                          "\nconsole.log(JSON.stringify({pos: a.points.map((p) => p.pos), span: a.span,"
                          " untimed: a.untimed, same, one: sparkTimes([a.points[0]], 'v')}));")
        out = json.loads(subprocess.run(["node", "-e", probe], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out["pos"], [0, 0.1, 1])  # irregular gaps keep their proportions
        self.assertEqual((out["span"], out["untimed"]), (10000, 2))
        self.assertIsNone(out["same"])  # no elapsed time, no time axis
        self.assertIsNone(out["one"])

    def test_payload_is_the_shared_calculation(self):
        view = next(t for t in self.observability()["tasks"] if t["task_id"] == "1")
        expected = run_observability.summarize_task_dir(self.runs, "1")
        self.assertEqual(view["summary"]["tokens"], expected["tokens"])
        self.assertEqual(view["summary"]["attribution"]["by_role"], expected["attribution"]["by_role"])

    def test_active_card_shows_the_running_role_without_provisional_tokens(self):
        # Pid alive (this test runner) but not proven the task's recorder: no running role on the card.
        card = self.cards()[2]["observability"]
        self.assertEqual(card["line"], "1.1k tok · 1m 00s")
        self.assertEqual(card["running"], 0)
        proof = {"confirmed": True, "basis": "fixture proof"}
        with unittest.mock.patch.object(run_observability, "confirm_active", lambda *a, **k: proof):
            card = self.cards()[2]["observability"]
        self.assertTrue(card["line"].startswith("1.1k tok · 1m 00s · ▶ Reviewer"), card["line"])
        self.assertEqual(card["total_tokens"], 1117)  # the completed writer run only
        self.assertEqual(card["running"], 1)
        done = self.cards()[1]["observability"]
        self.assertNotIn("running", done)

    def test_quota_endpoint_is_read_only_and_guarded(self):
        status, data = self.request("GET", "/api/quota")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["providers"]["codex"], {"available": False, "note": "fixture"})
        for method in ("POST", "PATCH"):
            self.assertEqual(self.request(method, "/api/quota", {"x": 1})[0], 404)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/quota", headers={"Host": "evil.example", "Connection": "close"})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 403)
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/quota", headers={"Host": f"127.0.0.1:{self.port}", "Origin": "https://evil.example",
                                                    "Connection": "close"})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 403)
        conn.close()
        self.assertEqual(self.quota.calls, 1)  # refused requests never reach the source

    def test_default_quota_source_paths_and_opt_out(self):
        with unittest.mock.patch.dict(os.environ, {"HARMONY_CODEX_QUOTA": "0", "HARMONY_CLAUDE_QUOTA_FILE": "",
                                                   "HARMONY_CLAUDE_CLI_QUOTA": "1"}):
            source = server.default_quota(self.workflow)
        self.assertIsNone(source.codex)
        self.assertEqual(source.claude_file, self.workflow / "telemetry" / "claude-quota.json")
        self.assertEqual(source.payload()["providers"]["codex"]["note"], "Codex reading is turned off")
        # The Claude /usage reader is installation-wide: Companions for different repositories share one
        # owner-only lock and cache under the temp dir. Built but never started here (no claude, nothing created).
        other = self.tmp / "other-repo" / ".workflow"
        with unittest.mock.patch.dict(os.environ, {"HARMONY_CODEX_QUOTA": "0", "HARMONY_CLAUDE_CLI_QUOTA": "1"}):
            elsewhere = server.default_quota(other)
        root = Path(tempfile.gettempdir()).absolute() / f"harmony-{os.geteuid()}"
        for cli in (source.claude_cli, elsewhere.claude_cli):
            self.assertEqual(cli.root, root)
            self.assertEqual(cli.cache.parent.parent, root / ".workflow" / "telemetry")
        self.assertEqual((source.claude_cli.cache, source.claude_cli.lock_path),
                         (elsewhere.claude_cli.cache, elsewhere.claude_cli.lock_path))
        self.assertNotEqual(source.claude_cli.cwd, elsewhere.claude_cli.cwd)  # each still runs in its own project
        self.assertFalse((self.workflow / "telemetry" / "claude-cli-quota.json").exists())
        self.assertEqual((source.claude_cli.reads, source.claude_worker.thread), (0, None))
        with unittest.mock.patch.dict(os.environ, {"HARMONY_CODEX_QUOTA": "0", "HARMONY_CLAUDE_CLI_QUOTA": "0"}):
            self.assertIsNone(server.default_quota(self.workflow).claude_cli)

    def test_observability_is_read_only(self):
        for method in ("POST", "PATCH"):
            status, _ = self.request(method, "/api/observability", {"x": 1})
            self.assertEqual(status, 404)

    def test_one_page_observability_default_then_tasks_with_two_tabs(self):
        page = self.request("GET", "/")[1].decode()
        self.assertLess(page.index('id="tab-observability"'), page.index('id="tab-kanban"'))
        self.assertIn('id="tab-observability" aria-controls="panel-observability" aria-selected="true"', page)
        self.assertIn('aria-selected="false" tabindex="-1">Tasks</button>', page)
        self.assertEqual(page.count('role="tab"'), 2)
        self.assertIn('id="panel-kanban" class="panel" role="tabpanel" aria-labelledby="tab-kanban" hidden', page)
        tasks = page[page.index('id="panel-kanban"'):page.index("<template")]
        self.assertIn('id="lanes"', tasks)
        self.assertNotIn("data-ns", page)
        script = self.request("GET", "/app.js")[1].decode()
        self.assertIn('const tab = location.hash === "#kanban" ? "kanban" : "observability";', script)
        self.assertIn('api("/api/observability")', script)

class QuotaLifecycle(unittest.TestCase):
    """Background collection belongs to the server: started explicitly, stopped on close."""

    def test_collected_at_start_before_any_request_and_stopped_on_close(self):
        import quota_telemetry as qt  # noqa: PLC0415
        tmp = Path(tempfile.mkdtemp(prefix="task-board-quota-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        workflow = tmp / ".workflow"
        (workflow / "tickets").mkdir(parents=True)
        spawned = []

        class Transport:  # a fake app-server: the real codex is never started
            def __init__(self):
                self.pending, self.closed = [], False

            def send(self, message):
                if message.get("id") == 0:
                    self.pending.append(b'{"id": 0, "result": {}}')
                if message.get("id") == 1:
                    self.pending.append(json.dumps({"id": 1, "result": {"rateLimits": {
                        "limitId": "codex", "primary": {"usedPercent": 25, "windowDurationMins": 10080}}}}).encode())

            def receive(self, timeout):
                if self.pending:
                    return self.pending.pop(0)
                raise __import__("queue").Empty

            def close(self):
                self.closed = True

        def spawn(command):
            spawned.append(Transport())
            return spawned[-1]

        codex = qt.CodexQuota(spawn=spawn, timeout=2)
        worker = qt.QuotaWorker(codex, interval=0.05)
        httpd = server.build_server(tmp, workflow, port=0, session="t", actor="t",
                                    quota=qt.QuotaSource(None, codex, worker=worker))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        httpd.start_quota()
        end = __import__("time").monotonic() + 5
        while codex.reads < 2:  # read at start and again periodically, with no request at all
            self.assertLess(__import__("time").monotonic(), end)
            __import__("time").sleep(0.01)
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request("GET", "/api/quota", headers={"Host": f"127.0.0.1:{httpd.server_address[1]}",
                                                    "Authorization": "Bearer " + httpd.operator_token,
                                                    "Connection": "close"})
        body = json.loads(conn.getresponse().read())
        conn.close()
        self.assertEqual((body["providers"]["codex"]["state"], body["providers"]["codex"]["remaining_percent"]),
                         ("fresh", 75.0))
        httpd.shutdown()
        httpd.server_close()
        self.assertFalse(worker.thread.is_alive())
        self.assertTrue(all(t.closed for t in spawned))


class BoardBasics(BoardFixture):
    def test_assigning_an_unassigned_card_updates_project_without_invalidating_approval_binding(self):
        path = "/api/tasks/3/project"
        before = self.httpd.board.read_ticket(3)
        card = json.loads(self.request("GET", "/api/board/3")[1])["card"]
        project = str(self.repo.resolve())
        self.assertIsNone(card["project_path"])
        self.assertIn(project, card["project_options"])
        revision = card["board"]["revision"]
        binding = server.store.current_binding(before, revision, None)
        status, _ = self.request("PATCH", path, {"expected_revision": revision, "project_path": project})
        self.assertEqual(status, 200)
        after = self.httpd.board.read_ticket(3)
        self.assertTrue(server.store.binding_holds(binding, after, revision + 1, None, action="commit"))
        self.assertEqual(self.cards()[3]["project_path"], project)
        status, _ = self.request("PATCH", path, {"expected_revision": revision, "project_path": None})
        self.assertEqual(status, 409)
        status, _ = self.request("PATCH", path, {"expected_revision": revision + 1, "project_path": None})
        self.assertEqual(status, 200)
        self.assertIsNone(self.cards()[3]["project_path"])

    def test_edit_moves_a_card_and_refuses_protected_fields(self):
        status, data = self.request("PATCH", "/api/tasks/2", {"stage": "Blocked", "expected_revision": 0})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["card"]["board"]["stage"], "Blocked")
        stored = json.loads((self.workflow / "tickets" / "2.json").read_text())
        self.assertEqual(stored["status"], "IMPLEMENTING")
        # Status is a lifecycle field now; gates and grants stay protected.
        status, _ = self.request("PATCH", "/api/tasks/2", {"authorization": {"granted": True}, "expected_revision": 1})
        self.assertEqual(status, 403)
        status, _ = self.request("PATCH", "/api/tasks/2", {"status": "SHIPPED", "expected_revision": 1})
        self.assertEqual(status, 400)
        status, _ = self.request("PATCH", "/api/tasks/2", {"stage": "Next", "expected_revision": 0})
        self.assertEqual(status, 409)

    def test_add_task_without_the_intake_allocator_creates_a_canonical_ticket(self):
        status, data = self.request("POST", "/api/tasks", {"title": "A new card"})
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(data)["created_by"], "canonical")
        scoped = json.loads(self.request("GET", "/api/board/5")[1])
        self.assertEqual(scoped["card"]["project_path"], str(self.repo.resolve()))
        self.assertEqual(sorted(p.name for p in (self.workflow / "tickets").glob("*.json")),
                         ["1.json", "2.json", "3.json", "4.json", "5.json"])

    def test_create_mode_follows_the_intake_file(self):
        board = json.loads(self.request("GET", "/api/board")[1])
        self.assertEqual((board["intake_available"], board["create_mode"]), (False, "canonical"))
        intake = self.repo / "agent-orchestrator" / "intake.py"
        intake.parent.mkdir(parents=True)
        intake.write_text("# stand-in; existence is the only capability checked\n")
        board = json.loads(self.request("GET", "/api/board")[1])
        self.assertEqual((board["intake_available"], board["create_mode"]), (True, "intake"))

    def test_page_enables_add_task_once_the_board_loads(self):
        # The board delegates new work to connected agents; intake remains inert.
        page = self.request("GET", "/")[1]
        self.assertNotIn(b'id="new-card"', page)
        self.assertIn(b"Tell Codex or Claude", page)
        status, raw = self.request("POST", "/api/tasks", {"title": "Stated intake", "details": "Scope"})
        self.assertEqual(status, 201, raw)
        created = json.loads(raw)
        self.assertEqual(created["card"]["status"], "BACKLOG")
        self.assertFalse(created["card"]["authorization_granted"])

    def test_foreign_host_is_refused(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/board", headers={"Host": "evil.example"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()


class BlockerShapes(BoardFixture):
    """A historical ticket whose blocker is plain text must not take the board down."""

    def setUp(self) -> None:
        super().setUp()
        shapes = {5: "Waiting for human approval of the release gate",
                  6: {"reason": "needs sign-off", "required_resolution": "Human signs off the plan"},
                  7: ["unsupported", "shape"]}
        for task_id, blocker in shapes.items():
            doc = {**ticket(task_id, "BLOCKED"), "blocker": blocker}
            (self.workflow / "tickets" / f"{task_id}.json").write_text(json.dumps(doc))

    def test_text_blocker_is_the_gate_and_both_endpoints_serve(self):
        cards = self.cards()
        self.assertEqual(cards[5]["board"]["gate"], "Waiting for human approval of the release gate")
        self.assertIsNone(cards[5]["blocker_reason"])
        self.assertEqual(cards[6]["board"]["gate"], "Human signs off the plan")
        self.assertEqual(cards[6]["blocker_reason"], "needs sign-off")
        self.assertEqual(cards[7]["board"]["gate"], "unknown")
        self.assertIsNone(cards[7]["blocker_reason"])
        status, _ = self.request("GET", "/api/observability")
        self.assertEqual(status, 200)

    def test_editing_a_text_blocker_card_keeps_the_canonical_ticket(self):
        before = json.loads((self.workflow / "tickets" / "5.json").read_text())
        status, data = self.request("PATCH", "/api/tasks/5", {"next_action": "Ask the owner", "expected_revision": 0})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["card"]["board"]["next_action"], "Ask the owner")
        after = json.loads((self.workflow / "tickets" / "5.json").read_text())
        # Only the board and the appended audit entry change; the canonical record does not.
        self.assertEqual({k: v for k, v in after.items() if k not in ("board", "history")}, before)
        self.assertEqual([(e["action"], e["board_fields"]) for e in after["history"]], [("edit", ["next_action"])])
        self.assertEqual(self.cards()[5]["board"]["gate"], before["blocker"])


if __name__ == "__main__":
    unittest.main()


class SharedBoardHistory(BoardFixture):
    def test_shared_reads_preserve_metrics_and_each_poll_sees_changed_records(self):
        import functools
        reads=[]
        @functools.cache
        def reader(path):
            reads.append(path)
            return json.loads(path.read_text())
        board=server.store.Board(self.workflow,self.repo)
        cards=[board.card(task_id) for task_id in (1,2,3,4)]
        expected=[server.completed_card_metrics(card,self.runs) for card in cards]
        shared=[server.completed_card_metrics(card,self.runs,record_reader=reader) for card in cards]
        self.assertEqual(shared,expected)
        self.assertEqual(len(reads),len(set(reads)))
        changed=self.runs/'1-writer.json'
        row=json.loads(changed.read_text())
        # A new request has a new reader; no stale cache masks a missing record.
        changed.unlink()
        fresh=server.completed_card_metrics(cards[0],self.runs,record_reader=lambda path:json.loads(path.read_text()))
        self.assertNotEqual(fresh,expected[0])
        changed.write_text(json.dumps(row))


class TaskCardElapsed(unittest.TestCase):
    start = '2026-11-09T12:00:00+00:00'
    stop = '2026-11-09T12:30:00+00:00'

    def test_terminal_time_includes_waits_and_wins_over_stale_workflow(self):
        card = {'id': 5, 'status': 'DONE', 'closure': {'at': self.stop}}
        ledger = {'active': {'state': 'stopped', 'started_at': self.start,
                             'interruption': {'at': '2026-11-09T12:15:00+00:00'}}}
        metrics = {'runs': [{'started_at': self.start, 'duration_ms': 600000}]}
        self.assertEqual(server.card_elapsed(card, ledger, metrics, []),
                         {'state': 'frozen', 'started_at': self.start, 'ended_at': self.stop})

    def test_retry_and_reopen_keep_original_start(self):
        ledger = {'history': [{'started_at': self.start}], 'active': {'started_at': self.stop}}
        card = {'id': 5, 'status': 'READY', 'history': [{'action': 'reopen', 'at': self.stop}]}
        self.assertEqual(server.card_elapsed(card, ledger, {}, []),
                         {'state': 'running', 'started_at': self.start, 'ended_at': None})

    def test_operator_stop_freezes_and_resume_restarts_the_clock(self):
        active = {'state': 'stopped', 'started_at': self.start,
                  'interruption': {'at': self.stop, 'reason': 'Orchestration stopped by the operator'}}
        card = {'id': 5, 'status': 'READY'}
        self.assertEqual(server.card_elapsed(card, {'active': active}, {}, [])['ended_at'], self.stop)
        active['state'] = 'dispatch_pending'
        self.assertEqual(server.card_elapsed(card, {'active': active}, {}, [])['state'], 'running')

    def test_queue_and_prelaunch_do_not_start_clock_and_legacy_gaps_are_explicit(self):
        card = {'id': 5, 'status': 'BACKLOG'}
        ledger = {'active': {'claimed_at': self.start}}
        summary = {'runs': [{'status': 'launch_failed', 'started_at': self.stop}]}
        self.assertIsNone(server.card_elapsed(card, ledger, summary, []))
        ledger = {'history': [{'attempts': [{'invoked_at': self.start}]}]}
        self.assertEqual(server.card_elapsed(card, ledger, {}, []), {'state': 'unavailable'})

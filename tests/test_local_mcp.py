"""Codex's stdio tools use Companion without writing in the terminal project."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from unittest import mock

from harmony import cli, codex_bridge, local_mcp


class LocalToolsTests(unittest.TestCase):
    def test_mcp_tool_effect_annotations_are_conservative(self):
        tools = {tool["name"]: tool for tool in local_mcp.tool_definitions()}
        read_only = {
            "list_boards", "list_tasks", "get_task_readiness",
            "get_queue_notices", "get_task_checkpoint",
        }
        self.assertTrue(read_only.issubset(tools))
        for name, tool in tools.items():
            hints = tool["annotations"]
            self.assertEqual(hints["readOnlyHint"], name in read_only, name)
            self.assertEqual(hints["destructiveHint"], name not in read_only, name)
            self.assertEqual(hints["idempotentHint"], name in read_only, name)
            self.assertFalse(hints["openWorldHint"], name)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.object(codex_bridge, "registry_dir", return_value=self.root / f"harmony-{os.getuid()}" / "companions")
        patch.start()
        self.addCleanup(patch.stop)

    def companion(self, name="board"):
        root = self.root / name
        root.mkdir()
        project = cli.resolve_project(root, None)
        server = cli._load_board_server().build_server(root, project["workflow_dir"], port=0, session="test", actor="test")
        self.server = server
        registration = codex_bridge.advertise(server, project)
        record = registration.__enter__()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def stop():
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            registration.__exit__(None, None, None)
        self.addCleanup(stop)
        return record

    def status(self, record):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{record['port']}/api/mcp-status", timeout=2) as response:
            return json.load(response)

    def wait_status(self, record, state):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.status(record)
            if status["state"] == state:
                return status
            time.sleep(0.02)
        self.fail(f"MCP never became {state}: {status}")

    def test_connection_requires_mcp_initialization_and_disconnects_on_stdio_eof(self):
        record = self.companion()
        # Hook discovery and ordinary API traffic cannot claim an MCP connection.
        local_mcp.call_tool("list_tasks", {})
        self.assertEqual(self.status(record), {"state": "unverified", "clients": 0})
        process = subprocess.Popen([sys.executable, "-m", "harmony.local_mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "TMPDIR": str(self.root)})
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        process.stdin.write(json.dumps({"id": 1, "method": "initialize", "params": {}}) + "\n")
        process.stdin.flush()
        self.assertEqual(json.loads(process.stdout.readline())["id"], 1)
        self.assertEqual(self.status(record)["state"], "unverified")
        process.stdin.write(json.dumps({"method": "notifications/initialized"}) + "\n")
        process.stdin.flush()
        self.assertEqual(self.wait_status(record, "connected")["clients"], 1)
        process.stdin.close()
        self.assertEqual(process.wait(timeout=5), 0)
        self.wait_status(record, "disconnected")
        self.assertEqual(self.server.board.ticket_ids(), [])

    def test_idle_heartbeat_expiry_reconnect_and_multiple_clients(self):
        record = self.companion()
        heartbeat = local_mcp.ConnectionHeartbeat()
        heartbeat.interval = 0.05
        self.addCleanup(heartbeat.close)
        heartbeat.start()
        self.wait_status(record, "connected")
        first_seen = self.server._mcp_sessions[heartbeat.session]
        deadline = time.monotonic() + 3
        while self.server._mcp_sessions[heartbeat.session] == first_seen and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertGreater(self.server._mcp_sessions[heartbeat.session], first_seen)
        heartbeat.close()
        self.wait_status(record, "disconnected")
        # A killed adapter cannot send EOF: its last lease still expires.
        self.server.mcp_heartbeat("a" * 32, True)
        now = time.monotonic()
        with mock.patch.object(time, "monotonic", return_value=now + 16):
            self.assertEqual(self.status(record)["state"], "disconnected")
        self.server.mcp_heartbeat("a" * 32, True)
        self.server.mcp_heartbeat("b" * 32, True)
        self.assertEqual(self.status(record), {"state": "connected", "clients": 2})
        self.server.mcp_heartbeat("a" * 32, False)
        self.assertEqual(self.status(record)["clients"], 1)
        self.server.mcp_heartbeat("b" * 32, False)
        self.assertEqual(self.status(record)["state"], "disconnected")

    def test_heartbeat_requires_correct_instance_and_valid_fields(self):
        record = self.companion()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for data, code in [({"instance": "old", "session": "a" * 32, "connected": True}, 409),
                           ({"instance": record["instance"], "session": "bad", "connected": True}, 400),
                           ({"instance": record["instance"], "session": "a" * 32, "connected": "yes"}, 400)]:
            request = urllib.request.Request(f"http://127.0.0.1:{record['port']}/api/mcp-status",
                data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as error:
                opener.open(request)
            self.assertEqual(error.exception.code, code)
        self.assertEqual(self.status(record)["state"], "unverified")

    def test_heartbeat_does_not_guess_among_multiple_boards(self):
        first, second = self.companion("first"), self.companion("second")
        heartbeat = local_mcp.ConnectionHeartbeat()
        heartbeat.interval = 0.05
        self.addCleanup(heartbeat.close)
        heartbeat.start()
        self.assertEqual(self.status(first)["state"], "unverified")
        self.assertEqual(self.status(second)["state"], "unverified")
        local_mcp.call_tool("list_tasks", {"board_instance": second["instance"]}, connection=heartbeat)
        self.assertEqual(self.wait_status(second, "connected")["clients"], 1)
        self.assertEqual(self.status(first)["state"], "unverified")

    def test_tools_create_continue_and_list_one_card_through_companion(self):
        record = self.companion()
        first = local_mcp.call_tool("start_task", {"title": "Fix parser", "details": "Support escaped quotes",
                                                   "external_id": "problem-1"})
        self.assertTrue(first["created"])
        again = local_mcp.call_tool("start_task", {"title": "Different turn", "external_id": "problem-1"})
        self.assertFalse(again["created"])
        continued = local_mcp.call_tool("start_task", {"task_id": first["task_id"], "board_instance": record["instance"]})
        self.assertFalse(continued["created"])
        tasks = local_mcp.call_tool("list_tasks", {})["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["title"], "Fix parser")
        self.assertEqual(tasks[0]["details"], "Support escaped quotes")

    def test_queue_notices_are_an_explicit_read_and_grant_nothing(self):
        record = self.companion()
        result = local_mcp.call_tool("get_queue_notices", {"board_instance": record["instance"]})
        self.assertEqual(result["notices"], [])
        self.assertIn("does not send a desktop push", result["delivery"])
        self.assertEqual(local_mcp.call_tool("get_queue_notices", {"acknowledge": True})["notices"], [])
        with self.assertRaises(ValueError):
            local_mcp.call_tool("get_queue_notices", {"acknowledge": "yes"})
        definition = next(t for t in local_mcp.tool_definitions() if t["name"] == "get_queue_notices")
        self.assertIn("not a desktop push", definition["description"])

    def test_full_board_read_has_a_bounded_longer_deadline_without_retrying(self):
        self.companion()
        boards = local_mcp.active_companions()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        seen = []

        def open_retained_board(request, *, timeout):
            if request.full_url.endswith("/api/board"):
                seen.append(timeout)
                # Deterministically model a retained board taking eight seconds.
                if timeout <= 8:
                    raise TimeoutError()
            elif request.full_url.endswith("/api/queue/notices"):
                self.assertEqual(timeout, 5)
            return opener.open(request, timeout=timeout)

        with mock.patch.object(local_mcp, "active_companions", return_value=boards), \
                mock.patch.object(urllib.request, "build_opener") as factory:
            factory.return_value.open.side_effect = open_retained_board
            self.assertEqual(local_mcp.call_tool("list_tasks", {})["tasks"], [])
            local_mcp.call_tool("get_queue_notices", {})
        self.assertEqual(seen, [30])
        # A board exceeding that bound still refuses once; it is not retried.
        with mock.patch.object(local_mcp, "active_companions", return_value=boards), \
                mock.patch.object(urllib.request, "build_opener") as factory:
            factory.return_value.open.side_effect = TimeoutError()
            with self.assertRaisesRegex(local_mcp.CompanionRefused, "timed out after 30 seconds"):
                local_mcp.call_tool("list_tasks", {})
            self.assertEqual(factory.return_value.open.call_count, 1)
        self.assertEqual(self.server.board.ticket_ids(), [])

    def test_intake_definition_readiness_and_proposal_through_companion(self):
        self.companion()
        self.server.readiness_probe = lambda project_root, settings: []  # simulated probe; nothing is probed
        names = [tool["name"] for tool in local_mcp.tool_definitions()]
        self.assertIn("get_task_readiness", names)
        self.assertIn("propose_task_definition", names)
        self.assertNotIn("save_task_definition", names)  # saving is a human review step, not an agent tool
        created = local_mcp.call_tool("start_task", {
            "title": "Export report", "scope": {"summary": "Export CSV", "out_of_scope": ["PDF export"]},
            "acceptance_criteria": ["CSV downloads", "tests pass"]})
        self.assertTrue(created["definition"]["complete"])
        listed = local_mcp.call_tool("list_tasks", {})["tasks"][0]["definition"]
        self.assertEqual(listed["acceptance_criteria"], ["CSV downloads", "tests pass"])
        legacy = local_mcp.call_tool("start_task", {"title": "Legacy brief", "details": "Make it faster"})
        self.assertEqual(legacy["definition"]["missing"], ["acceptance_criteria"])
        self.assertIn("propose_task_definition", legacy["definition"]["next_step"])
        readiness = local_mcp.call_tool("get_task_readiness", {"task_id": legacy["task_id"]})
        self.assertFalse(readiness["ready"])
        self.assertFalse(readiness["grants_execution"])
        proposal = local_mcp.call_tool("propose_task_definition", {
            "task_id": legacy["task_id"], "expected_revision": legacy["revision"],
            "acceptance_criteria": ["p95 latency under 200 ms"], "rationale": "stated by the user"})
        self.assertEqual(proposal["proposal"]["state"], "unreviewed")
        ticket = json.loads((self.root / "board/.workflow/tickets" / f"{legacy['task_id']}.json").read_text())
        self.assertFalse(ticket.get("acceptance_criteria"))
        self.assertFalse(ticket["authorization"]["granted"])
        self.assertEqual(ticket["definition_proposals"][0]["proposed_by"], "codex-intake")
        for arguments in ({"title": "Bad", "acceptance_criteria": ["ok"]},
                          {"task_id": created["task_id"], "acceptance_criteria": ["a changed criterion"]}):
            result = local_mcp.dispatch({"id": 1, "method": "tools/call",
                                         "params": {"name": "start_task", "arguments": arguments}})
            self.assertTrue(result["result"]["isError"])
        self.assertEqual(len(local_mcp.call_tool("list_tasks", {})["tasks"]), 2)

    def test_stdio_protocol_from_read_only_unrelated_directory(self):
        self.companion()
        origin = self.root / "unrelated"
        origin.mkdir()
        origin.chmod(0o555)
        self.addCleanup(origin.chmod, 0o700)
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "start_task", "arguments": {"title": "Work from another repository", "external_id": "s:t"}}},
        ]
        result = subprocess.run([sys.executable, "-m", "harmony.local_mcp"], cwd=origin,
                                input="\n".join(map(json.dumps, messages)) + "\n", text=True, capture_output=True,
                                env={**os.environ, "TMPDIR": str(self.root)}, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("start_task", [t["name"] for t in replies[1]["result"]["tools"]])
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertEqual(list(origin.iterdir()), [])
        self.assertEqual(len(local_mcp.call_tool("list_tasks", {})["tasks"]), 1)

    def test_progress_block_resume_and_complete_same_card(self):
        self.companion()
        card = local_mcp.call_tool("start_task", {"title": "Fix lifecycle"})
        task_id = card["task_id"]
        self.assertEqual(card["stage"], "Next")
        for stage in ("In Progress", "Blocked", "In Progress"):
            card = local_mcp.call_tool("update_task", {"task_id": task_id,
                "expected_revision": card["revision"], "stage": stage,
                "next_action": "Need user input" if stage == "Blocked" else "Finish implementation"})
            self.assertEqual(card["stage"], stage)
        card = local_mcp.call_tool("complete_task", {"task_id": task_id,
            "expected_revision": card["revision"], "summary": "Implemented and checked requested behavior"})
        self.assertEqual((card["status"], card["stage"]), ("DONE", "Done"))
        self.assertFalse(card["completion"]["verified"])
        self.assertEqual(card["completion"]["label"], "Completed by Codex")
        self.assertEqual(card["completion"]["reasons"], [])
        self.assertEqual(card["completion"]["detail"], "Implemented and checked requested behavior")
        self.assertEqual(len(local_mcp.call_tool("list_tasks", {})["tasks"]), 1)
        ticket = json.loads((self.root / "board/.workflow/tickets" / f"{task_id}.json").read_text())
        self.assertFalse(ticket["authorization"]["granted"])
        self.assertEqual(ticket["lifecycle"]["closure"]["kind"], "codex")
        self.assertEqual(ticket["history"][-1]["action"], "codex_complete")
        self.assertEqual(ticket["lifecycle"]["closure"]["note"], "Implemented and checked requested behavior")

    def test_legacy_codex_closure_label_corrected_without_rewriting_history(self):
        self.companion()
        card = local_mcp.call_tool("start_task", {"title": "Previously completed by Codex"})
        path = self.root / "board/.workflow/tickets" / f"{card['task_id']}.json"
        ticket = json.loads(path.read_text())
        ticket["status"] = "DONE"
        ticket["board"]["stage"] = "Done"
        ticket["lifecycle"]["closure"] = {"kind": "manual", "by": "codex-lifecycle",
            "label": "Manual closure: administrative only", "note": "Verified clean working tree"}
        path.write_text(json.dumps(ticket))
        before = path.read_bytes()
        completion = local_mcp.call_tool("list_tasks", {})["tasks"][0]["completion"]
        self.assertEqual(completion["label"], "Completed by Codex")
        self.assertEqual(completion["detail"], "Verified clean working tree")
        self.assertEqual(completion["reasons"], [])
        self.assertEqual(path.read_bytes(), before)

    def test_stale_or_invalid_updates_cannot_complete_or_overwrite(self):
        self.companion()
        card = local_mcp.call_tool("start_task", {"title": "Preserve concurrent edits"})
        base = {"task_id": card["task_id"], "expected_revision": card["revision"]}
        updated = local_mcp.call_tool("update_task", {**base, "stage": "Blocked", "next_action": "Wait for input"})
        for name, arguments in [("update_task", {**base, "stage": "In Progress"}),
                                ("complete_task", {**base, "summary": "Stale completion"}),
                                ("update_task", {**base, "stage": "Done"}),
                                ("complete_task", {"task_id": card["task_id"]})]:
            result = local_mcp.dispatch({"id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}})
            self.assertTrue(result["result"]["isError"])
        stored = local_mcp.call_tool("list_tasks", {})["tasks"][0]
        self.assertEqual(stored["revision"], updated["revision"])
        self.assertEqual(stored["stage"], "Blocked")

    def test_declared_blockers_gates_and_graphs_refuse_completion_without_mutation(self):
        self.companion()
        for patch in ({"blocker": "Need credentials"}, {"testing_required": True},
                      {"graph": "required"}, {"approval_requests": [{"action": "task_close", "gate_id": "close", "state": "pending"}]}):
            with self.subTest(patch=patch):
                card = local_mcp.call_tool("start_task", {"title": "Respect declared gates"})
                path = self.root / "board/.workflow/tickets" / f"{card['task_id']}.json"
                ticket = json.loads(path.read_text())
                ticket.update(patch)
                path.write_text(json.dumps(ticket))
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    local_mcp.call_tool("complete_task", {"task_id": card["task_id"],
                        "expected_revision": card["revision"], "summary": "Cannot bypass the gate"})
                self.assertEqual(path.read_bytes(), before)

    def test_multiple_boards_require_selection(self):
        first, second = self.companion("first"), self.companion("second")
        with self.assertRaises(ValueError):
            local_mcp.call_tool("start_task", {"title": "Do not guess"})
        local_mcp.call_tool("start_task", {"title": "Selected board", "board_instance": second["instance"]})
        self.assertEqual(local_mcp.call_tool("list_tasks", {"board_instance": first["instance"]})["tasks"], [])

    def test_off_unknown_tools_and_invalid_fields_do_not_create_cards(self):
        self.assertEqual(local_mcp.call_tool("list_boards", {}), {"boards": []})
        result = local_mcp.dispatch({"id": 1, "method": "tools/call", "params": {
            "name": "start_task", "arguments": {"title": "No running board"}}})
        self.assertTrue(result["result"]["isError"])
        self.companion()
        for name, args in [("delete_everything", {}), ("start_task", {"title": "Bad input", "authorization": True}),
                           ("start_task", {"title": "Bad id", "task_id": "../../other"})]:
            result = local_mcp.dispatch({"id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}})
            self.assertTrue(result["result"]["isError"])
        self.assertEqual(local_mcp.call_tool("list_tasks", {})["tasks"], [])

    def test_custom_allocator_is_not_bypassed(self):
        self.companion()
        intake = self.root / "board" / "agent-orchestrator" / "intake.py"
        intake.parent.mkdir()
        intake.write_text("raise RuntimeError('must not be called')")
        result = local_mcp.dispatch({"id": 1, "method": "tools/call", "params": {
            "name": "start_task", "arguments": {"title": "Use existing intake"}}})
        self.assertTrue(result["result"]["isError"])
        self.assertEqual(local_mcp.call_tool("list_tasks", {})["tasks"], [])

    def test_completion_errors_preserve_actual_http_error_and_gate(self):
        self.companion()
        card = local_mcp.call_tool("start_task", {"title": "Diagnose actual completion refusal"})
        arguments = {"task_id": card["task_id"], "expected_revision": card["revision"], "summary": "Work checked"}
        message = {"id": 1, "method": "tools/call", "params": {"name": "complete_task", "arguments": arguments}}
        handler = self.server.RequestHandlerClass
        with mock.patch.object(handler, "_lifecycle_action", lambda server, *args: server._error(404, "not found")):
            result = local_mcp.dispatch(message)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("HTTP 404: not found", result["content"][0]["text"])
        path = self.root / "board/.workflow/tickets" / f"{card['task_id']}.json"
        ticket = json.loads(path.read_text())
        ticket["blocker"] = "Waiting for credentials"
        path.write_text(json.dumps(ticket))
        result = local_mcp.dispatch(message)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("HTTP 409", result["content"][0]["text"])
        self.assertIn("ticket has a blocker", result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()

"""Checkpoints are part of the default task workflow: created minimal, never clobbered,
revision-checked, and delivered compactly to the selected task only (CLI and MCP alike)."""
import contextlib
import io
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
from unittest import mock

from harmony import cli, codex_bridge, local_mcp

REPO = Path(__file__).resolve().parents[1]
WORKFLOW_PKG = REPO / "harmony" / "direct-workflow"
store = cli._store()
tc = store.task_graph.tc
MARKER = "decision-MARKER-7f3a"

# One contending process: waits for the go file, then ensures, updates at revision 1, or reads.
WORKER = r"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import task_checkpoint as tc
root, task, mode, go = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
cstore = tc.Store(root, None, None)
while not os.path.exists(go):
    time.sleep(0.001)
try:
    if mode == "ensure":
        print(json.dumps({"wrote": tc.ensure(cstore, task)}))
    elif mode == "update":
        cp = tc.update(cstore, task, {"next_action": f"writer {os.getpid()}"}, no_ticket=False, reset=False,
                       expected_revision=1)
        print(json.dumps({"revision": cp["revision"]}))
    elif mode == "writes":
        revision = tc.checkpoint_revision(cstore.load_checkpoint(task))
        for i in range(25):
            revision = tc.update(cstore, task, {"next_action": f"step {i}", "decisions": ["d" * 400] * 10},
                                 no_ticket=False, reset=False, expected_revision=revision)["revision"]
        print(json.dumps({"revision": revision}))
    else:
        for _ in range(300):
            assert cstore.load_checkpoint(task)["kind"] == tc.KIND
        print(json.dumps({"reads": 300}))
except tc.StaleRevision as exc:
    print(json.dumps({"stale": exc.actual}))
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir()
        self.wf = self.root / ".workflow"
        self.board = store.Board(self.wf)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("HARMONY_TASK_ID", "CODEX_THREAD_ID"):
            os.environ.pop(name, None)

    def cstore(self):
        return tc.Store(self.root, self.wf, None)

    def cp_path(self, task_id):
        return self.wf / "checkpoints" / f"{task_id}.json"

    def create(self, title="Checkpointed problem"):
        return self.board.create(store.clean_new_task({"title": title}), actor="t", now="2026-10-28T00:00:00Z")["id"]

    def start(self, task_id=None, title=None):
        return self.board.start_work({"title": title, "details": ""}, source="terminal", external_id=None,
                                     task_id=task_id, actor="t", now="2026-10-28T00:00:00Z")

    def legacy(self, task_id=5, **extra):
        (self.wf / "tickets").mkdir(parents=True, exist_ok=True)
        ticket = {"id": task_id, "title": "Legacy task", "status": "READY", "scope": {"summary": "old work"}, **extra}
        (self.wf / "tickets" / f"{task_id}.json").write_text(json.dumps(ticket))
        return task_id

    def nlh(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            code = cli.main(["--project", str(self.root), "task", *args])
        return code, out.getvalue(), err.getvalue()

    def fresh_nlh(self, *args):
        """A separate process that knows only the project and the task id."""
        done = subprocess.run([sys.executable, "-B", "-m", "harmony.cli", "--project", str(self.root), "task", *args],
                              cwd=REPO, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PYTHONPATH": str(REPO)})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)


class CreationAndStartTests(Base):
    def test_creation_writes_minimal_unknown_checkpoint(self):
        task_id = self.create()
        cp = json.loads(self.cp_path(task_id).read_text())
        self.assertEqual((cp["kind"], cp["task_id"], cp["revision"]), (tc.KIND, str(task_id), 1))
        self.assertEqual(cp["handoff"], {name: None for name in tc.HANDOFF_FIELDS})
        self.assertTrue(cp["ticket"]["authoritative"])
        self.assertIs(cp["ticket"]["authorization_granted"], False)  # copied from the ticket, never granted here
        self.assertFalse((self.wf / "graphs").exists())  # no automatic graph
        card, created = self.start(title="Another problem")
        self.assertTrue(created)
        self.assertEqual(json.loads(self.cp_path(card["id"]).read_text())["revision"], 1)
        self.assertEqual(self.board.ticket_ids(), [task_id, card["id"]])

    def test_legacy_start_ensures_once_then_preserves_bytes_and_mtime(self):
        task_id = self.legacy()
        ticket_before = (self.wf / "tickets" / "5.json").read_bytes()
        self.start(task_id)
        path = self.cp_path(task_id)
        first = path.read_bytes()
        self.assertEqual(json.loads(first)["handoff"]["decisions"], None)
        self.assertEqual((self.wf / "tickets" / "5.json").read_bytes(), ticket_before)  # identity/history untouched
        self.board.update_checkpoint(task_id, {"decisions": [MARKER], "evidence_refs": ["evidence/e.json"]},
                                     expected_revision=1)
        kept, stat = path.read_bytes(), path.stat()
        time.sleep(0.02)
        for _ in range(3):
            self.start(task_id)
        self.assertEqual(path.read_bytes(), kept)
        self.assertEqual(path.stat().st_mtime_ns, stat.st_mtime_ns)

    def test_revisionless_and_malformed_existing_checkpoints_are_never_rewritten(self):
        task_id = self.legacy()
        path = self.cp_path(task_id)
        path.parent.mkdir(parents=True)
        legacy = {"kind": tc.KIND, "task_id": "5", "updated_at": "2026-01-01T00:00:00+00:00",
                  "ticket": {"authoritative": True}, "handoff": {"decisions": [MARKER]}}
        path.write_text(json.dumps(legacy))
        before = path.read_bytes()
        self.start(task_id)
        self.start(task_id)
        self.assertEqual(path.read_bytes(), before)
        context = self.board.checkpoint_context(task_id)
        self.assertEqual(context["checkpoint"]["revision"], 0)
        self.assertEqual(context["handoff"]["decisions"], [MARKER])
        self.assertIsNone(context["handoff"].get("plan"))  # unknown stays unknown
        with self.assertRaises(store.StoreError) as stale:
            self.board.update_checkpoint(task_id, {"phase": "x"}, expected_revision=1)
        self.assertEqual((stale.exception.code, stale.exception.stored_revision), (409, 0))
        self.assertEqual(path.read_bytes(), before)
        for bad in (b"{not json", json.dumps(dict(legacy, revision=True)).encode(),
                    json.dumps(dict(legacy, revision=0)).encode(), json.dumps(dict(legacy, revision="2")).encode()):
            with self.subTest(bad=bad[:40]):
                path.write_bytes(bad)
                self.start(task_id)  # the start succeeds and leaves the file alone
                for reset in (False, True):
                    with self.assertRaises(store.StoreError):
                        self.board.update_checkpoint(task_id, {"phase": "x"}, expected_revision=0, reset=reset)
                with self.assertRaises(store.StoreError) as unreadable:
                    self.board.checkpoint_context(task_id)
                self.assertEqual(unreadable.exception.code, 409)
                self.assertEqual(path.read_bytes(), bad)
                code, out, _ = self.nlh("start", "--task-id", "5", "--json")
                self.assertEqual(code, 0)
                self.assertIn("context_error", json.loads(out))
                self.assertEqual(path.read_bytes(), bad)

    def test_failure_after_ticket_creation_keeps_the_ticket_and_names_it(self):
        with mock.patch.object(tc, "ensure", side_effect=OSError("disk full")):
            with self.assertRaises(store.StoreError) as failed:
                self.start(title="Interrupted problem")
        self.assertIn("Task #1 exists and is kept", failed.exception.message)
        self.assertIn("do not create another task", failed.exception.message)
        self.assertEqual(self.board.ticket_ids(), [1])
        self.assertFalse(self.cp_path(1).exists())
        with mock.patch.object(tc.os, "link", side_effect=OSError("io error")), self.assertRaises(store.StoreError):
            self.start(1)
        self.assertEqual(sorted(p.name for p in (self.wf / "checkpoints").iterdir()), [".1.lock"])  # no temp
        card, created = self.start(1)  # the retry repairs it under the same id
        self.assertEqual((card["id"], created, self.board.ticket_ids()), (1, False, [1]))
        self.assertEqual(json.loads(self.cp_path(1).read_text())["revision"], 1)

    def test_custom_allocator_identity_is_kept_and_checkpoint_added(self):
        server_module = cli._load_board_server()
        intake = self.root / "agent-orchestrator" / "intake.py"
        intake.parent.mkdir()
        intake.write_text("raise SystemExit('the allocator is faked in this test')")

        def allocate(repo, workflow, request_text, session):
            (workflow / "tickets").mkdir(parents=True, exist_ok=True)
            (workflow / "tickets" / "41.json").write_text(json.dumps(
                {"id": 41, "title": "UNASSESSED " + request_text, "status": "BLOCKED", "scope": {"summary": "x"}}))
            return {"task": {"id": 41, "status": "BLOCKED", "request": None}, "reason": "unassessed"}

        server = server_module.build_server(self.root, self.wf, port=0, session="t", actor="t")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(5), server.server_close()))
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/tasks",
                                         data=json.dumps({"title": "Allocator work"}).encode(), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": "Bearer " + server.operator_token})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with mock.patch.object(server_module, "allocate_task", allocate), opener.open(request, timeout=10) as reply:
            body = json.load(reply)
        self.assertEqual((body["allocated_id"], body["created_by"]), (41, "intake"))
        self.assertEqual(self.board.ticket_ids(), [41])
        cp = json.loads(self.cp_path(41).read_text())
        self.assertEqual((cp["revision"], cp["ticket"]["status"]), (1, "BLOCKED"))


class RevisionAndConcurrencyTests(Base):
    def run_workers(self, task_id, modes):
        go = Path(self.tmp.name) / "go"
        procs = [subprocess.Popen([sys.executable, "-B", "-c", WORKER, str(WORKFLOW_PKG), str(self.root),
                                   str(task_id), mode, str(go)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) for mode in modes]
        go.write_text("go")
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            results.append(json.loads(out))
        return results

    def test_expected_revision_and_task_id_are_validated(self):
        task_id = self.create()
        before = self.cp_path(task_id).read_bytes()
        for bad in (True, False, -1, "1", 1.0, None):
            with self.subTest(revision=bad), self.assertRaises(store.StoreError):
                self.board.update_checkpoint(task_id, {"phase": "x"}, expected_revision=bad)
        with self.assertRaises(store.StoreError):
            self.board.update_checkpoint(task_id, {"phase": "x"}, expected_revision=1, reset="yes")
        with self.assertRaises(store.StoreError):
            self.board.update_checkpoint(task_id, ["not", "an", "object"], expected_revision=1)
        self.assertEqual(self.cp_path(task_id).read_bytes(), before)
        for bad_id in ("../x", "", ".hidden", "a/b", "x" * 129, 7):
            with self.subTest(task_id=bad_id), self.assertRaises(tc.Refused):
                tc.ensure(self.cstore(), bad_id)
            with self.assertRaises(tc.Refused):
                tc.update(self.cstore(), bad_id, {}, no_ticket=True, reset=False, expected_revision=0)
        for bad_id in ("../1", "1; rm", "0"):
            with self.assertRaises(store.StoreError):
                self.board.checkpoint_context(bad_id)

    def test_concurrent_ensure_creates_exactly_once(self):
        task_id = self.legacy(9)
        results = self.run_workers(task_id, ["ensure"] * 6)
        self.assertEqual(sorted(r["wrote"] for r in results), [False] * 5 + [True])
        self.assertEqual(json.loads(self.cp_path(task_id).read_text())["revision"], 1)

    def test_same_revision_writers_one_wins_rest_are_stale(self):
        task_id = self.create()
        results = self.run_workers(task_id, ["update"] * 6)
        self.assertEqual(sum(1 for r in results if r.get("revision") == 2), 1)
        self.assertEqual(sorted(r.get("stale") for r in results if "stale" in r), [2] * 5)
        self.assertEqual(json.loads(self.cp_path(task_id).read_text())["revision"], 2)

    def test_readers_never_see_a_partial_checkpoint(self):
        task_id = self.create()
        results = self.run_workers(task_id, ["writes", "read", "read", "read"])
        self.assertEqual(results[0], {"revision": 26})
        self.assertEqual([r["reads"] for r in results[1:]], [300] * 3)

    def test_evidence_guard_and_authority_survive_revisions(self):
        task_id = self.create()
        ticket = self.wf / "tickets" / f"{task_id}.json"
        ticket_before = ticket.read_bytes()
        board_revision = self.board.card(task_id)["board"]["revision"]
        self.board.update_checkpoint(task_id, {"evidence_refs": ["evidence/only.json"]}, expected_revision=1)
        with self.assertRaises(store.StoreError) as dropped:
            self.board.update_checkpoint(task_id, {"evidence_refs": []}, expected_revision=2, reset=True)
        self.assertIn("evidence/only.json", dropped.exception.message)
        for owned in ({"status": "DONE"}, {"authorization": {"granted": True}}, {"blocker": None}):
            with self.assertRaises(store.StoreError):
                self.board.update_checkpoint(task_id, owned, expected_revision=2)
        self.assertEqual(ticket.read_bytes(), ticket_before)
        self.assertFalse((self.wf / "graphs").exists())
        self.assertEqual(self.board.card(task_id)["board"]["revision"], board_revision)


class ContextTests(Base):
    def test_read_does_not_initialize_and_lists_carry_no_body(self):
        task_id = self.legacy()
        context = self.board.checkpoint_context(task_id)
        self.assertIsNone(context["checkpoint"])
        self.assertFalse((self.wf / "checkpoints").exists())
        code, out, _ = self.nlh("checkpoint", "get", "--task-id", "5", "--json")
        self.assertEqual((code, json.loads(out)["handoff"]), (0, None))
        self.assertFalse((self.wf / "checkpoints").exists())
        self.start(task_id)
        self.board.update_checkpoint(task_id, {"decisions": [MARKER]}, expected_revision=1)
        code, out, _ = self.nlh("list", "--all", "--json")
        self.assertNotIn(MARKER, out)
        self.assertNotIn("context_version", out)
        self.assertNotIn(MARKER, json.dumps(self.board.cards()))
        hook = codex_bridge.prompt_context({"hook_event_name": "UserPromptSubmit", "session_id": "s", "turn_id": "t",
                                            "cwd": str(self.root)},
                                           [{"instance": "i", "project": str(self.root), "port": 1}])
        self.assertNotIn(MARKER, json.dumps(hook))
        self.assertNotIn("context_version", json.dumps(hook))

    def test_context_version_tracks_meaningful_authority_not_timestamps(self):
        task_id = self.create()
        version = self.board.checkpoint_context(task_id)["context_version"]
        self.assertEqual(self.board.checkpoint_context(task_id)["context_version"], version)
        ticket_path = self.wf / "tickets" / f"{task_id}.json"
        ticket = json.loads(ticket_path.read_text())
        ticket_path.write_text(json.dumps(dict(ticket, updated_at="2027-01-01T00:00:00Z")))
        self.assertEqual(self.board.checkpoint_context(task_id)["context_version"], version)
        card = self.board.update(task_id, {"notes": "board-only note"},
                                 expected_revision=self.board.card(task_id)["board"]["revision"], actor="t", now="x")
        self.assertEqual(self.board.checkpoint_context(task_id)["context_version"], version)
        seen = {version}

        def changed(label):
            new = self.board.checkpoint_context(task_id)["context_version"]
            self.assertNotIn(new, seen, label)
            seen.add(new)

        card = self.board.update(task_id, {"gate": "Owner sign-off"}, expected_revision=card["board"]["revision"],
                                 actor="t", now="x")
        changed("board gate")
        card = self.board.update(task_id, {"next_action": "Run the review"}, expected_revision=card["board"]["revision"],
                                 actor="t", now="x")
        changed("board next action")
        ticket = json.loads(ticket_path.read_text())
        ticket_path.write_text(json.dumps(dict(ticket, blocker={"reason": "Waiting for credentials"})))
        changed("ticket blocker")
        ticket_path.write_text(json.dumps(dict(ticket, status="IMPLEMENTING")))
        changed("ticket status")
        store.task_graph.GraphStore(self.cstore(), None).create(str(task_id), correction_ceiling=1)  # explicit
        changed("graph created")
        self.board.update_checkpoint(task_id, {"next_action": "n"}, expected_revision=1)
        changed("handoff")

    def test_cli_known_version_suppresses_across_processes_and_force_retrieves(self):
        code, out, err = self.nlh("start", "--title", "Carry context", "--json")
        self.assertEqual(code, 0, err)
        started = json.loads(out)
        version = started["context"]["context_version"]
        task = str(started["task_id"])
        handoff = Path(self.tmp.name) / "handoff.json"
        handoff.write_text(json.dumps({"decisions": [MARKER], "next_action": "Implement step 2",
                                       "relevant_files": ["harmony/cli.py"]}))
        code, out, err = self.nlh("checkpoint", "update", "--task-id", task, "--expected-revision", "1",
                                  "--from", str(handoff), "--json")
        self.assertEqual(code, 0, err)
        new_version = json.loads(out)["context_version"]
        self.assertNotEqual(new_version, version)
        code, _, err = self.nlh("checkpoint", "update", "--task-id", task, "--expected-revision", "1",
                                "--phase", "blind")
        self.assertEqual(code, 2)
        self.assertIn("re-read it, reassess", err)
        # A fresh process with only the task id retrieves the maintained handoff, then suppresses the repeat.
        fresh = self.fresh_nlh("checkpoint", "get", "--task-id", task, "--json")
        self.assertEqual((fresh["handoff"]["decisions"], fresh["context_version"]), ([MARKER], new_version))
        unchanged = self.fresh_nlh("start", "--task-id", task, "--known-context-version", new_version, "--json")
        self.assertEqual(unchanged["context"], {"kind": tc.CONTEXT_KIND, "task_id": task,
                                                "context_version": new_version, "unchanged": True})
        forced = self.fresh_nlh("checkpoint", "get", "--task-id", task, "--known-context-version", new_version,
                                "--force", "--json")
        self.assertEqual(forced["handoff"]["decisions"], [MARKER])
        stale = self.fresh_nlh("checkpoint", "get", "--task-id", task, "--known-context-version", version, "--json")
        self.assertEqual(stale["handoff"]["next_action"], "Implement step 2")
        code, _, _ = self.nlh("checkpoint", "get", "--task-id", task, "--known-context-version", "bogus")
        self.assertEqual(code, 2)

    def test_checkpoint_paths_spawn_no_processes(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("no model or helper process")), \
                mock.patch("subprocess.run", side_effect=AssertionError("no model or helper process")):
            task_id = self.create()
            self.start(task_id)
            self.board.update_checkpoint(task_id, {"phase": "plan"}, expected_revision=1)
            self.board.deliver_checkpoint(task_id, force=True)


class McpTests(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(codex_bridge, "registry_dir",
                                  return_value=Path(self.tmp.name) / f"harmony-{os.getuid()}" / "companions")
        patch.start()
        self.addCleanup(patch.stop)
        project = cli.resolve_project(self.root, None)
        server = cli._load_board_server().build_server(self.root, project["workflow_dir"], port=0, session="t",
                                                       actor="t")
        registration = codex_bridge.advertise(server, project)
        self.record = registration.__enter__()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            registration.__exit__(None, None, None)
        self.addCleanup(stop)

    def session(self):
        connection = local_mcp.ConnectionHeartbeat()
        connection._send = lambda board, connected: None
        return connection

    def test_per_session_dedup_new_session_and_force(self):
        first = self.session()
        started = local_mcp.call_tool("start_task", {"title": "MCP continuity"}, connection=first)
        task_id, context = started["task_id"], started["context"]
        self.assertEqual((context["checkpoint"]["revision"], context["handoff"]["next_action"]), (1, None))
        again = local_mcp.call_tool("start_task", {"task_id": task_id}, connection=first)
        self.assertTrue(again["context"]["unchanged"])
        self.assertTrue(local_mcp.call_tool("get_task_checkpoint", {"task_id": task_id}, connection=first)["unchanged"])
        forced = local_mcp.call_tool("get_task_checkpoint", {"task_id": task_id, "force": True}, connection=first)
        self.assertNotIn("unchanged", forced)
        fresh = local_mcp.call_tool("start_task", {"task_id": task_id}, connection=self.session())
        self.assertNotIn("unchanged", fresh["context"])  # no global suppression
        update = local_mcp.call_tool("update_task_checkpoint", {"task_id": task_id, "expected_revision": 1,
                                                                "handoff": {"decisions": [MARKER]}}, connection=first)
        self.assertEqual(update["revision"], 2)
        self.assertNotIn(MARKER, json.dumps(update))
        after = local_mcp.call_tool("start_task", {"task_id": task_id}, connection=first)
        self.assertEqual(after["context"]["handoff"]["decisions"], [MARKER])
        moved = local_mcp.call_tool("update_task", {"task_id": task_id, "expected_revision": after["revision"],
                                                    "stage": "Blocked", "next_action": "Owner decides"},
                                    connection=first)
        self.assertNotIn("context", moved)
        self.assertNotIn(MARKER, json.dumps(moved))
        blocked = local_mcp.call_tool("start_task", {"task_id": task_id}, connection=first)
        self.assertEqual(blocked["context"]["authority"]["next_action"], "Owner decides")
        explicit = local_mcp.call_tool("get_task_checkpoint", {"task_id": task_id, "known_context_version":
                                                               blocked["context"]["context_version"]})
        self.assertTrue(explicit["unchanged"])
        listed = local_mcp.call_tool("list_tasks", {}, connection=first)
        self.assertNotIn(MARKER, json.dumps(listed))
        self.assertNotIn("context_version", json.dumps(listed))

    def test_repeated_identity_start_is_suppressed_after_resolution(self):
        first = self.session()
        arguments = {"title": "Thread work", "external_id": "thread-74"}
        started = local_mcp.call_tool("start_task", arguments, connection=first)
        task_id, version = started["task_id"], started["context"]["context_version"]
        self.assertTrue(started["created"])
        self.assertIn("handoff", started["context"])
        envelope = {"kind": tc.CONTEXT_KIND, "task_id": str(task_id), "context_version": version, "unchanged": True}
        # Same identity, no task_id: the same canonical task resolves and the body is not re-injected.
        again = local_mcp.call_tool("start_task", arguments, connection=first)
        self.assertEqual((again["task_id"], again["created"], again["context"]), (task_id, False, envelope))
        self.assertEqual(len(store.Board(self.wf).ticket_ids()), 1)
        # An explicit known version wins over the session cache, in both directions.
        other = "sha256:" + "0" * 16
        explicit = local_mcp.call_tool("start_task", {**arguments, "known_context_version": other}, connection=first)
        self.assertEqual(explicit["context"]["context_version"], version)
        self.assertIn("handoff", explicit["context"])
        held = local_mcp.call_tool("start_task", {**arguments, "known_context_version": version},
                                   connection=self.session())
        self.assertEqual(held["context"], envelope)
        # A fresh session receives the full context once; force always does.
        fresh = local_mcp.call_tool("start_task", arguments, connection=self.session())
        self.assertIn("handoff", fresh["context"])
        forced = local_mcp.call_tool("get_task_checkpoint", {"task_id": task_id, "force": True}, connection=first)
        self.assertIn("handoff", forced)
        # A changed handoff is delivered in full on the next identity start, then suppressed again.
        local_mcp.call_tool("update_task_checkpoint", {"task_id": task_id, "expected_revision": 1,
                                                       "handoff": {"decisions": [MARKER]}}, connection=first)
        changed = local_mcp.call_tool("start_task", arguments, connection=first)
        self.assertEqual(changed["context"]["handoff"]["decisions"], [MARKER])
        self.assertTrue(local_mcp.call_tool("start_task", arguments, connection=first)["context"]["unchanged"])

    def test_stale_and_invalid_updates_refused_without_writing(self):
        task_id = local_mcp.call_tool("start_task", {"title": "MCP stale writer"})["task_id"]
        path = self.cp_path(task_id)
        before = path.read_bytes()
        message = {"id": 1, "method": "tools/call", "params": {"name": "update_task_checkpoint", "arguments": {
            "task_id": task_id, "expected_revision": 0, "handoff": {"phase": "blind"}}}}
        result = local_mcp.dispatch(message)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("HTTP 409", result["content"][0]["text"])
        self.assertIn("reassess", result["content"][0]["text"])
        for arguments in ({"task_id": task_id, "expected_revision": True, "handoff": {}},
                          {"task_id": task_id, "expected_revision": 1, "handoff": {"status": "DONE"}},
                          {"task_id": task_id, "expected_revision": 1, "handoff": {}, "extra": 1},
                          {"task_id": "1", "expected_revision": 1, "handoff": {}}):
            message["params"]["arguments"] = arguments
            self.assertTrue(local_mcp.dispatch(message)["result"]["isError"])
        message["params"] = {"name": "get_task_checkpoint", "arguments": {"task_id": task_id, "force": "yes"}}
        self.assertTrue(local_mcp.dispatch(message)["result"]["isError"])
        self.assertEqual(path.read_bytes(), before)

    def test_fresh_mcp_process_retrieves_and_matches_cli(self):
        task_id = local_mcp.call_tool("start_task", {"title": "Parity task"})["task_id"]
        local_mcp.call_tool("update_task_checkpoint", {"task_id": task_id, "expected_revision": 1, "handoff": {
            "decisions": [MARKER], "evidence_refs": ["evidence/missing.json"], "next_action": "Review"}})
        process = subprocess.Popen([sys.executable, "-B", "-m", "harmony.local_mcp"], cwd=REPO,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, "TMPDIR": self.tmp.name, "PYTHONPATH": str(REPO)})
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        for message in ({"id": 1, "method": "initialize", "params": {}},
                        {"id": 2, "method": "tools/call", "params": {"name": "get_task_checkpoint",
                                                                     "arguments": {"task_id": task_id}}}):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            reply = json.loads(process.stdout.readline())
        process.stdin.close()
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertFalse(reply["result"]["isError"], reply)
        via_mcp = json.loads(reply["result"]["content"][0]["text"])
        self.assertEqual(via_mcp.pop("board_instance"), self.record["instance"])
        via_cli = self.fresh_nlh("checkpoint", "get", "--task-id", str(task_id), "--json")
        self.assertEqual(via_mcp, via_cli)
        self.assertEqual(via_cli["handoff"]["decisions"], [MARKER])
        self.assertEqual(via_cli["evidence"][-1], {"ref": "evidence/missing.json", "status": "missing"})


class ConfiguredWorkflowRootTests(Base):
    """Evidence resolves from the configured project root, not the workflow directory's parent."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(codex_bridge, "registry_dir",
                                  return_value=Path(self.tmp.name) / f"harmony-{os.getuid()}" / "companions")
        patch.start()
        self.addCleanup(patch.stop)

    def companion(self, project):
        server = cli._load_board_server().build_server(project["root"], project["workflow_dir"], port=0,
                                                       session="t", actor="t")
        registration = codex_bridge.advertise(server, project)
        registration.__enter__()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            registration.__exit__(None, None, None)
        return stop

    def test_cli_companion_mcp_and_direct_inspect_agree(self):
        external = Path(self.tmp.name) / "elsewhere" / "workflow"
        expected = [{"ref": "evidence/proof.json", "status": "present"},
                    {"ref": "evidence/absent.json", "status": "missing"}]
        for name, configured in (("nested", "state/workflow"), ("external", str(external))):
            with self.subTest(workflow_dir=name):
                self.root = Path(self.tmp.name) / f"project-{name}"
                (self.root / "evidence").mkdir(parents=True)
                (self.root / "evidence" / "proof.json").write_text("{}")
                (self.root / cli.CONFIG_NAME).write_text(json.dumps({"workflow_dir": configured}))
                project = cli.resolve_project(self.root, None)
                self.assertNotEqual(project["workflow_dir"].parent, project["root"])
                code, out, err = self.nlh("start", "--title", f"Rooted evidence {name}", "--json")
                self.assertEqual(code, 0, err)
                task = str(json.loads(out)["task_id"])
                handoff = Path(self.tmp.name) / f"handoff-{name}.json"
                handoff.write_text(json.dumps({"evidence_refs": [e["ref"] for e in expected]}))
                code, out, err = self.nlh("checkpoint", "update", "--task-id", task, "--expected-revision", "1",
                                          "--from", str(handoff), "--json")
                self.assertEqual(code, 0, err)
                code, out, err = self.nlh("checkpoint", "get", "--task-id", task, "--json")
                self.assertEqual(code, 0, err)
                via_cli = json.loads(out)
                self.assertEqual(via_cli["evidence"], expected)
                direct = tc.compact_context(tc.Store(project["root"], project["workflow_dir"], None), task)
                self.assertEqual(direct["evidence"], expected)
                stop = self.companion(project)
                try:
                    connection = local_mcp.ConnectionHeartbeat()
                    connection._send = lambda board, connected: None
                    via_mcp = local_mcp.call_tool("get_task_checkpoint", {"task_id": int(task)}, connection=connection)
                    started = local_mcp.call_tool("start_task", {"task_id": int(task)}, connection=self.session())
                finally:
                    stop()
                via_mcp.pop("board_instance")
                self.assertEqual(via_mcp, via_cli)
                self.assertEqual(started["context"]["evidence"], expected)
        # The legacy constructor default (workflow parent) is unchanged for existing callers.
        self.assertEqual(store.Board(self.wf).project_root, self.wf.parent)

    def session(self):
        connection = local_mcp.ConnectionHeartbeat()
        connection._send = lambda board, connected: None
        return connection


if __name__ == "__main__":
    unittest.main()

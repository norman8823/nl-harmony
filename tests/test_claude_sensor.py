import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from harmony import claude_sensor


SESSION = "10000000-0000-0000-0000-000000000001"
OTHER = "10000000-0000-0000-0000-000000000002"


class ClaudeSensor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1000
        self.sensor = claude_sensor.Collector(self.root, clock=lambda: self.now)

    def row(self, time, *, running=False, event="heartbeat", session=SESSION, usage=None, turn=None):
        return {"version": 1, "session_id": session, "event": event, "running": running,
                "measured_at": time * 1000, "usage": usage or {}, "agents": [], "turn": turn}

    def write(self, *rows, session=SESSION, mode=0o600):
        path = self.root / (session + ".jsonl")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        path.chmod(mode)

    def test_misses_two_running_or_idle_intervals_and_ignores_clean_exit(self):
        self.write(self.row(991, running=True))
        self.assertEqual(self.sensor.sample(SESSION)["state"], "fresh")
        self.now += 1
        self.assertEqual(self.sensor.sample(SESSION)["state"], "stale")
        self.assertEqual(self.sensor.health()["down"], 1)
        self.write(self.row(900))
        self.assertEqual(self.sensor.sample(SESSION)["max_age"], 120)
        self.now = 1020
        self.assertEqual(self.sensor.health()["down"], 1)
        self.write(self.row(900, event="end"))
        self.assertEqual(self.sensor.health()["down"], 0)

    def test_matches_filename_and_bounds_reads(self):
        self.assertEqual(self.sensor.sample(OTHER)["state"], "absent")
        self.write(self.row(999, session=OTHER))
        self.assertEqual(self.sensor.sample(SESSION)["state"], "unreadable")
        self.write(self.row(999), mode=0o644)
        self.assertEqual(self.sensor.sample(SESSION)["state"], "unreadable")
        self.write(self.row(999))
        sample = self.sensor.sample(SESSION)
        self.assertEqual((sample["state"], sample["measured_at"], sample["source"]), ("fresh", 999, claude_sensor.SOURCE))

    def test_turn_window_counts_main_and_subagent_once_and_ignores_prior_turn(self):
        main = {"id": "main", "usage": dict(zip(claude_sensor.COUNTERS, (10, 20, 30, 40)))}
        child = {"id": "child", "agentId": "agent", "usage": dict(zip(claude_sensor.COUNTERS, (1, 2, 3, 4)))}
        self.write(self.row(990, event="turn", turn={**main, "id": "prior"}),
                   self.row(996, event="turn", turn=child), self.row(996, event="turn", turn=child),
                   self.row(998, event="turn", turn=main))
        self.assertEqual(self.sensor.turn_usage(SESSION, 995_000_000_000, 999_000_000_000), [11, 22, 33, 44])
        self.assertIsNone(self.sensor.turn_usage(SESSION, 995_000_000_000, 997_000_000_000))
        self.assertEqual(self.sensor.sample(SESSION, since=995)["value"]["turn_usage"]["subagents"], [1, 2, 3, 4])

    def test_weekly_bucket_uses_iso_reset_and_retains_first_measurement(self):
        usage = {"rateLimits": [{"kind": "five_hour", "percentUsed": 41},
                                {"kind": "seven_day", "percentUsed": 33, "resetsAt": "1970-01-01T00:30:00Z"}]}
        self.write({**self.row(990, usage=usage), "rate_limits_measured_at": 980_000}, self.row(999, usage=usage))
        self.assertEqual(self.sensor.weekly(), (980, 33, 1800))

    def test_upgrade_install_is_idempotent_and_honors_uninstall(self):
        plugin = None
        with mock.patch.object(Path, "home", return_value=self.root), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / ".claude")}), \
                mock.patch.object(claude_sensor, "cli_version", return_value=(2, 1, 337)):
            def command(_, *args):
                nonlocal plugin
                if args == ("list",):
                    return [plugin] if plugin else []
                if args[0] == "install":
                    plugin = {"id": claude_sensor.PLUGIN, "scope": "user", "enabled": True}
                elif args[0] == "uninstall":
                    plugin = None
                self.assertIn("user", args)
                return {}

            with mock.patch.object(claude_sensor, "_plugin_command", side_effect=command) as cli:
                self.assertEqual(claude_sensor.install("claude", automatic=True)["state"], "installed")
                self.assertEqual(claude_sensor.install("claude", automatic=True)["state"], "installed")
                self.assertEqual(sum(c.args[1] == "install" for c in cli.call_args_list), 1)
                self.assertEqual(claude_sensor.uninstall("claude")["state"], "removed")
                cli.reset_mock()
                self.assertEqual(claude_sensor.install("claude", automatic=True)["state"], "removed")
                cli.assert_not_called()
                self.assertEqual(claude_sensor.install("claude")["state"], "installed")

    def test_skipped_install_reasons_are_saved_for_doctor(self):
        home = self.root / ".claude"
        home.mkdir()
        with mock.patch.object(Path, "home", return_value=self.root), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}), \
                mock.patch.object(claude_sensor, "cli_version", return_value=(2, 1, 334)) as version, \
                mock.patch.object(claude_sensor, "_plugin_command") as command:
            self.assertEqual(claude_sensor.install("claude", automatic=True)["state"], "old")
            self.assertIn("2.1.335", claude_sensor.doctor("claude")["setup"]["reason"])
            command.assert_not_called()
            version.return_value = (2, 1, 337)
            (home / "settings.json").write_text('{"disableAllHooks": true}')
            self.assertEqual(claude_sensor.install("claude", automatic=True)["state"], "disabled")
            command.assert_not_called()
            (home / "settings.json").write_text("{}")
            command.side_effect = subprocess.TimeoutExpired("claude", 8)
            self.assertEqual(claude_sensor.install("claude", automatic=True)["state"], "timeout")
            self.assertIn("timed out", claude_sensor.doctor("claude")["setup"]["reason"])

    def test_open_session_without_heartbeat_clears_after_new_heartbeat_or_exit(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        path = sessions / "42.json"
        path.write_text(json.dumps({"pid": 42, "sessionId": SESSION,
                                    "kind": "interactive", "startedAt": 970_000}))
        with mock.patch.object(claude_sensor, "_claude_home", return_value=self.root), \
                mock.patch.object(claude_sensor.os, "kill") as process:
            self.assertEqual(self.sensor.sessions_without_heartbeat(), 1)
            self.write(self.row(999))
            self.assertEqual(self.sensor.sessions_without_heartbeat(), 0)
            process.side_effect = ProcessLookupError
            (self.root / (SESSION + ".jsonl")).unlink()
            self.assertEqual(self.sensor.sessions_without_heartbeat(), 0)

    @unittest.skipUnless(shutil.which("node"), "the JavaScript sensor harness needs Node")
    def test_long_journal_rotates_turns_and_keeps_one_heartbeat(self):
        # Drive the actual module over three hours of five-second callbacks and
        # enough completed turns to cross the durable segment limit repeatedly.
        script = """
          const assert = require("node:assert/strict");
          const fs = require("node:fs");
          const {dirname, resolve} = require("node:path");
          (async () => {
            const [module, root, session] = process.argv.slice(1);
            const {register} = await import("data:text/javascript;base64," + fs.readFileSync(module).toString("base64"));
            const handlers = {}, files = new Map();
            register((name, handler) => { handlers[name] = handler; });
            let now = 1000000, tick;
            const usage = {input_tokens: 12, cache_creation_input_tokens: 20, cache_read_input_tokens: 30, output_tokens: 4};
            const roster = [{id: "agent", status: "running", type: "general-purpose", tokenCount: 12, tokenSamples: []}];
            const directory = resolve(root, ".harmony/telemetry/claude");
            const journal = resolve(directory, session + ".jsonl");
            const api = {
              env: {get: () => root},
              session: {id: () => session, usage: () => ({context: {tokens: 12, window: 100, percent: 12}, rateLimits: []})},
              agent: {list: () => roster},
              clock: {now: async () => now, every(_, callback) { tick = callback; return {cancel() {}}; }},
              fs: {
                async stat(path) {
                  if (path === directory) return {kind: "dir", isLink: false, realPath: directory};
                  if (!files.has(path)) throw Error("ENOENT");
                  return {kind: "file", isLink: false, size: files.get(path).length};
                },
                async read(path) { return files.get(path); },
                async write(path, content) { files.set(path, content); },
                async rename(from, to) { files.set(to, files.get(from)); files.delete(from); },
                async remove(path) { files.delete(path); },
              },
            };
            const fire = (name, event = {}) => handlers[name](api, event, e => e);
            await fire("session.start");
            let turn = 0;
            await fire("turn.start", {turnId: String(turn)});
            for (let i = 1; i <= 2170; i++) {
              now += 5000;
              await tick();
              const current = files.get(journal).trimEnd().split("\\n").map(JSON.parse);
              assert.equal(current.at(-1).measured_at, now);
              assert.equal(current.filter(row => row.event === "heartbeat").length, 1);
              if (i % 2 === 0) {
                await fire("turn.complete", {turnId: String(turn), usage});
                await fire("turn.start", {turnId: String(++turn)});
              }
            }
            const save = (folder) => {
              fs.mkdirSync(folder, {recursive: true, mode: 0o700});
              for (const [path, content] of files)
                fs.writeFileSync(resolve(folder, path.split("/").at(-1)), content, {mode: 0o600});
            };
            save(resolve(root, "still-running"));
            await fire("turn.complete", {turnId: String(turn), usage});
            await fire("session.end");
            assert.ok(files.size > 1);
            save(directory);
            process.stdout.write(String(now / 1000));
          })().catch(error => { console.error(error); process.exitCode = 1; });
        """
        module = claude_sensor.MARKETPLACE / "sensor/hooks/register.js"
        result = subprocess.run(["node", "-e", script, str(module), str(self.root), SESSION],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.now = int(result.stdout)
        live = claude_sensor.Collector(self.root / "still-running", clock=lambda: self.now)
        self.assertTrue(live.sample(SESSION)["value"]["running"])
        self.assertEqual(live.health(), {"fresh": 1, "down": 0, "unreadable": 0})
        sensor = claude_sensor.Collector(self.root / ".harmony/telemetry/claude", clock=lambda: self.now)
        rows, error = sensor._session(SESSION)
        self.assertIsNone(error)
        self.assertEqual(sensor.sessions(), [SESSION])
        self.assertEqual([r["event"] for r in rows].count("heartbeat"), 1)
        self.assertEqual([r["event"] for r in rows].count("start"), 1)
        self.assertEqual([r["event"] for r in rows].count("end"), 1)
        self.assertEqual({r["turn"]["id"] for r in rows if r["event"] == "turn"}, {str(n) for n in range(1086)})
        self.assertEqual(sensor.health(), {"fresh": 1, "down": 0, "unreadable": 0})

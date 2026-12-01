"""Narrow persistent consent and preservation of independent Codex security boundaries."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import queue
import re
import threading
import tomllib
import unittest
from unittest import mock

from harmony import codex_bridge, codex_tool_trust as trust, local_mcp


class ToolConsent(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        codex_bridge.install(self.root)
        self.path = self.root / "config.toml"
        self.path.write_text('approval_policy = "on-request"\n' + self.path.read_text()
                             + '\n[mcp_servers.harmony_local.tools.complete_task]\napproval_mode = "prompt"\n')
        self.probe = mock.patch.object(trust, "validate_client", return_value={"strict_parser": "passed"})
        self.probe.start(); self.addCleanup(self.probe.stop)

    def update(self, allow):
        return trust.update(root=self.root, allow=allow, expected_revision=trust.view(self.root)["revision"])

    def test_two_tool_opt_in_reopen_reinstall_revoke_preserves_other_policies(self):
        original = tomllib.loads(self.path.read_text())
        self.assertFalse(trust.view(self.root)["allowed"])
        self.assertTrue(self.update(True)["allowed"])
        first = self.path.read_text()
        codex_bridge.install(self.root)
        self.assertEqual(self.path.read_text(), first)
        self.assertTrue(trust.view(self.root)["allowed"])  # a new read, no in-memory consent cache
        saved = tomllib.loads(first)
        self.assertEqual(saved["approval_policy"], "on-request")
        self.assertEqual(saved["mcp_servers"]["harmony_local"]["tools"]["complete_task"], {"approval_mode": "prompt"})
        self.assertEqual(trust._without_modes(original), trust._without_modes(saved))
        self.assertFalse(self.update(False)["allowed"])
        revoked = tomllib.loads(self.path.read_text())["mcp_servers"]["harmony_local"]["tools"]
        self.assertTrue(all(revoked[tool]["approval_mode"] == "prompt" for tool in trust.TOOLS))
        definitions = {t["name"]: t for t in local_mcp.tool_definitions()}
        for tool in trust.TOOLS:
            self.assertFalse(definitions[tool]["annotations"]["readOnlyHint"])

    def test_stale_revision_and_unsupported_client_write_nothing(self):
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            trust.update(root=self.root, allow=True, expected_revision="stale")
        with mock.patch.object(trust, "validate_client", side_effect=ValueError("unsupported")), self.assertRaises(ValueError):
            self.update(True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_inline_layout_refused_without_overwriting_unrelated_config(self):
        self.path.write_text('[mcp_servers.harmony_local]\ncommand="python3"\nargs=["-m","harmony.local_mcp"]\n'
                             'tools = { start_task = { approval_mode = "prompt" } }\n')
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.update(True)
        self.assertEqual(before, self.path.read_bytes())

    def test_redirected_adapter_identity_cannot_receive_persistent_write_consent(self):
        for suffix in ('\ncwd = "/tmp"\n', '\nenv = { PYTHONPATH = "/tmp" }\n', ''):
            raw = self.path.read_text()
            if suffix:
                changed = raw.replace('[mcp_servers.harmony_local]\n', '[mcp_servers.harmony_local]\n' + suffix)
            else:
                changed = re.sub(r'(?m)^command = .*$', 'command = "/tmp/other-python"', raw)
            self.path.write_text(changed)
            with self.assertRaises(ValueError):
                self.update(True)
            self.assertEqual(self.path.read_text(), changed)
            self.path.write_text(raw)

    def test_revocation_still_works_when_adapter_or_client_is_unavailable(self):
        self.update(True)
        raw = self.path.read_text().replace('[mcp_servers.harmony_local]\n',
                                            '[mcp_servers.harmony_local]\ncwd = "/tmp/redirected"\n')
        self.path.write_text(raw)
        with mock.patch.object(trust, "validate_client", side_effect=ValueError("Codex unavailable")):
            result = self.update(False)
        self.assertFalse(result["allowed"])
        self.assertEqual(tomllib.loads(self.path.read_text())["mcp_servers"]["harmony_local"]["cwd"], "/tmp/redirected")


@unittest.skipUnless(shutil.which("codex"), "installed Codex required")
class InstalledClient(unittest.TestCase):
    def test_actual_codex_strict_parser_accepts_narrow_tool_settings(self):
        result = trust.validate_client()
        self.assertEqual(result["strict_parser"], "passed")
        self.assertEqual(result["live_prompt_test"], "pending")

    def test_actual_client_loads_scoped_consent_across_two_restarts_and_revocation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            codex_bridge.install(root)
            with mock.patch.object(trust, "validate_client", return_value={"strict_parser": "passed"}):
                trust.update(root=root, allow=True, expected_revision=trust.view(root)["revision"])
            def read_loaded():
                messages = queue.Queue()
                child = subprocess.Popen(["codex", "app-server", "--strict-config"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    cwd=folder, env={**os.environ, "CODEX_HOME": folder})
                def reader():
                    for line in child.stdout:
                        messages.put(json.loads(line))
                threading.Thread(target=reader, daemon=True).start()
                def send(value):
                    child.stdin.write(json.dumps(value) + "\n"); child.stdin.flush()
                def response(identifier):
                    for _ in range(100):
                        value = messages.get(timeout=20)
                        if value.get("id") == identifier:
                            self.assertNotIn("error", value)
                            return value["result"]
                    self.fail("No configuration response")
                try:
                    send({"id": 1, "method": "initialize", "params": {"clientInfo": {
                        "name": "harmony_consent_verification", "version": "1"}}})
                    response(1)
                    send({"method": "initialized"})
                    send({"id": 2, "method": "config/read", "params": {"cwd": folder, "includeLayers": False}})
                    result = response(2)
                    return result["config"]["mcp_servers"]["harmony_local"]["tools"]
                finally:
                    child.terminate(); child.wait(timeout=10)
                    child.stdin.close(); child.stdout.close()
            for _ in range(2):
                loaded = read_loaded()
                for tool in trust.TOOLS:
                    self.assertEqual(loaded[tool]["approval_mode"], "approve")
            with mock.patch.object(trust, "validate_client", return_value={"strict_parser": "passed"}):
                trust.update(root=root, allow=False, expected_revision=trust.view(root)["revision"])
            loaded = read_loaded()
            self.assertTrue(all(loaded[tool]["approval_mode"] == "prompt" for tool in trust.TOOLS))

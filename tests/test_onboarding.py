"""Diagnostics across real Python environments, with no agent/model calls."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import venv

from harmony import cli, codex_bridge, onboarding


ROOT = Path(__file__).resolve().parents[1]
LEGACY = ROOT / "tests/fixtures/harmony-setup-v1.md"


class InstalledEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "codex"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("codex", "claude"):
            executable = self.bin / name
            executable.write_text("#!/bin/sh\nexit 1\n")
            executable.chmod(0o755)
        self.environment = self.root / "installed Harmony"
        venv.EnvBuilder(with_pip=False, symlinks=True).create(self.environment)
        self.python = self.environment / "bin/python"
        site = next((self.environment / "lib").glob("python*/site-packages"))
        shutil.copytree(ROOT / "harmony", site / "harmony", ignore=shutil.ignore_patterns("__pycache__", "tests"))
        self.metadata = site / "harmony_nlh-0.1.0.dist-info"
        self.metadata.mkdir()
        (self.metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: harmony-nlh\nVersion: 0.1.0\n")
        (self.metadata / "RECORD").write_text("".join(f"harmony/{name},,\n" for name in
                                                       ("__init__.py", "codex_bridge.py", "local_mcp.py")))
        with mock.patch.object(sys, "executable", str(self.python)):
            self.config = codex_bridge.install(self.home)

    def test_source_and_installed_doctors_agree_without_changing_configuration(self):
        onboarding.install_skill(self.home)
        before = self.config.read_bytes()
        results = []
        for executable, python_path in ((sys.executable, str(ROOT)), (str(self.python), "")):
            env = {**os.environ, "CODEX_HOME": str(self.home), "PYTHONPATH": python_path, "PATH": str(self.bin)}
            result = subprocess.run([executable, "-m", "harmony.cli", "doctor", "--json"],
                                    cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            results.append([(check["id"], check["ok"]) for check in report["checks"]])
            self.assertEqual(report["readiness_scope"], "local_setup")
            self.assertFalse(report["execution"]["verified"])
            self.assertTrue(all(status["state"] == "not_checked" for status in report["authentication"].values()))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse((self.root / ".workflow").exists())

    def test_python_aliases_within_one_venv_are_recognized(self):
        original = self.config.read_text()
        self.config.write_text(original.replace('command = ' + json.dumps(str(self.python)),
                                                'command = ' + json.dumps(str(self.environment / "bin/python3"))))
        self.assertTrue(codex_bridge.is_installed(self.home))

    def test_venvs_sharing_a_base_executable_remain_distinct(self):
        second = self.root / "unrelated"
        venv.EnvBuilder(with_pip=False, symlinks=True).create(second)
        self.assertEqual(self.python.resolve(), (second / "bin/python").resolve())
        self.config.write_text(self.config.read_text().replace(
            'command = ' + json.dumps(str(self.python)), 'command = ' + json.dumps(str(second / "bin/python"))))
        self.assertFalse(codex_bridge.is_installed(self.home))

    def test_a_foreign_venv_requires_the_harmony_distribution_and_both_adapters(self):
        self.assertTrue(codex_bridge.is_installed(self.home))
        adapter = self.metadata.parent / "harmony/local_mcp.py"
        contents = adapter.read_bytes()
        adapter.unlink()
        self.assertFalse(codex_bridge.is_installed(self.home))
        adapter.write_bytes(contents)
        shutil.rmtree(self.metadata)
        self.assertFalse(codex_bridge.is_installed(self.home))

    def test_a_stale_distribution_for_a_different_python_version_is_rejected(self):
        configuration = self.environment / "pyvenv.cfg"
        configuration.write_text(configuration.read_text().replace(
            f"version = {sys.version_info.major}.{sys.version_info.minor}", "version = 3.0"))
        self.assertFalse(codex_bridge.is_installed(self.home))

    def test_unsafe_disabled_and_unrelated_configurations_are_rejected(self):
        original = self.config.read_text()
        import shlex
        hook = shlex.join([str(self.python), "-m", "harmony.codex_bridge"])
        variants = [
            original.replace(json.dumps(hook), json.dumps(hook + "; echo injected")),
            original.replace(json.dumps(hook), json.dumps("env " + hook)),
            original.replace("harmony.codex_bridge", "unrelated.codex_bridge"),
            original.replace('args = ["-m", "harmony.local_mcp"]', 'args = ["-c", "print(1)"]'),
            original.replace("enabled = true", "enabled = false"),
            original + "\n[features]\nhooks = false\n",
            original + '\n[features]\nhooks = "disabled"\n',
            original + '\n[mcp_servers.harmony_local.env]\nPYTHONPATH = "/unrelated"\n',
            original.replace(str(self.python), "python"),
            original + f'\n[hooks.state.{json.dumps(str(self.config) + ":user_prompt_submit:0:0")}]\nenabled = false\n',
        ]
        for candidate in variants:
            with self.subTest(candidate=variants.index(candidate)):
                self.config.write_text(candidate)
                self.assertFalse(codex_bridge.is_installed(self.home))

    def test_configured_interpreters_are_never_executed_to_identify_installations(self):
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("must not execute configuration")):
            self.assertTrue(codex_bridge.is_installed(self.home))


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        onboarding.install_skill(self.home)
        for patch in (mock.patch.object(onboarding.shutil, "which", side_effect=lambda name: "/bin/" + name),
                      mock.patch.object(codex_bridge, "is_installed", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def status(argv, **kwargs):
        if "claude" in argv[0]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
                "email": "private-account", "accessToken": "secret-token"}), "")
        return subprocess.CompletedProcess(argv, 0, "", "Logged in using ChatGPT\n")

    def test_claude_max_is_authenticated_and_does_not_prove_execution(self):
        with mock.patch.object(subprocess, "run", side_effect=self.status) as run:
            report = onboarding.readiness_report(self.home, check_auth=True)
        self.assertTrue(report["ready"])
        self.assertEqual(report["authentication"]["claude"]["state"], "authenticated")
        self.assertEqual(report["authentication"]["claude"]["subscription"], "max")
        self.assertFalse(report["execution"]["verified"])
        serialized = json.dumps(report)
        self.assertNotIn("secret-token", serialized)
        self.assertNotIn("private-account", serialized)
        self.assertEqual([call.args[0][1:] for call in run.call_args_list],
                         [["login", "status"], ["auth", "status", "--json"]])
        self.assertTrue(all(not call.kwargs.get("shell") for call in run.call_args_list))

    def test_default_doctor_and_companion_do_not_probe_authentication(self):
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("probe must be opt-in")):
            report = onboarding.readiness_report(self.home)
        self.assertEqual(report["authentication"]["claude"]["state"], "not_checked")

    def test_sandbox_no_login_is_unknown_and_normal_terminal_result_takes_precedence(self):
        status = subprocess.CompletedProcess([], 1, '{"loggedIn":false,"authMethod":"none"}', "")
        with mock.patch.dict(os.environ, {"CODEX_SANDBOX": "seatbelt"}), mock.patch.object(subprocess, "run", return_value=status):
            report = onboarding.readiness_report(self.home, check_auth=True)
        self.assertEqual(report["authentication"]["claude"]["state"], "unknown")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(subprocess, "run", side_effect=self.status):
            report = onboarding.readiness_report(self.home, check_auth=True)
        self.assertEqual(report["authentication"]["claude"]["state"], "authenticated")

    def test_authentication_errors_remain_unknown_without_leaking_cli_output(self):
        for failure in (subprocess.TimeoutExpired("status", 5), OSError("unavailable")):
            with mock.patch.object(subprocess, "run", side_effect=failure):
                report = onboarding.readiness_report(self.home, check_auth=True)
            self.assertTrue(all(item["state"] == "unknown" for item in report["authentication"].values()))
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "private garbage", "secret")):
            report = onboarding.readiness_report(self.home, check_auth=True)
        self.assertNotIn("private garbage", json.dumps(report))
        self.assertNotIn("secret", json.dumps(report))

    def test_doctor_check_auth_flag_outputs_the_separate_scopes(self):
        output = io.StringIO()
        with mock.patch.object(subprocess, "run", side_effect=self.status), contextlib.redirect_stdout(output):
            code = cli.main(["doctor", "--json", "--check-auth", "--codex-home", str(self.home)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["authentication"]["claude"]["state"], "authenticated")


class SkillUpgradeTests(unittest.TestCase):
    def test_recent_stock_skill_upgrades_with_its_own_backup_and_retains_custom_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            destination = onboarding.skill_destination(home)
            destination.parent.mkdir(parents=True)
            original = (ROOT / "tests/fixtures/harmony-setup-v2.md").read_bytes()
            destination.write_bytes(original)
            onboarding.install_skill(home)
            self.assertEqual(destination.read_bytes(), onboarding.SKILL_SOURCE.read_bytes())
            self.assertEqual(next(destination.parent.glob("SKILL.md.harmony-backup-*")).read_bytes(), original)
            customized = original + b"\nUser-specific workflow instructions\n"
            destination.write_bytes(customized)
            with self.assertRaisesRegex(ValueError, "preserved"):
                onboarding.install_skill(home)
            self.assertEqual(destination.read_bytes(), customized)

    def test_previous_stock_skill_remains_installed_and_upgrades_with_a_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            destination = onboarding.skill_destination(home)
            destination.parent.mkdir(parents=True)
            original = LEGACY.read_bytes()
            destination.write_bytes(original)
            report = onboarding.readiness_report(home)
            check = next(item for item in report["checks"] if item["id"] == "harmony_setup_skill")
            self.assertTrue(check["ok"])
            self.assertTrue(check["update_available"])
            onboarding.install_skill(home)
            self.assertEqual(destination.read_bytes(), onboarding.SKILL_SOURCE.read_bytes())
            backup = next(destination.parent.glob("SKILL.md.harmony-backup-*"))
            self.assertEqual(backup.read_bytes(), original)
            onboarding.install_skill(home)
            self.assertEqual(len(list(destination.parent.glob("SKILL.md.harmony-backup-*"))), 1)


@unittest.skipUnless(importlib.util.find_spec("setuptools"), "setuptools not available")
class SetupHelpPackagingTests(unittest.TestCase):
    """Companion's Setup help link must work from an installed package, not only a checkout."""

    def test_wheel_and_sdist_carry_the_canonical_troubleshooting_guide(self):
        import tarfile
        import zipfile
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "src"
            source.mkdir()
            for name in ("pyproject.toml", "setup.py", "README.md", "LICENSE"):
                shutil.copy2(ROOT / name, source / name)
            shutil.copytree(ROOT / "harmony", source / "harmony", ignore=shutil.ignore_patterns("__pycache__"))
            (source / "docs").mkdir()
            shutil.copy2(ROOT / "docs/troubleshooting.md", source / "docs/troubleshooting.md")
            out = Path(temporary) / "out"
            run = dict(cwd=source, capture_output=True, text=True, timeout=300)
            built = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
                                    "--no-index", ".", "--wheel-dir", str(out)], **run)
            self.assertEqual(built.returncode, 0, built.stderr[-2000:])
            canonical = (ROOT / "docs/troubleshooting.md").read_bytes()
            with zipfile.ZipFile(next(out.glob("*.whl"))) as wheel:
                self.assertEqual(wheel.read("harmony/docs/troubleshooting.md"), canonical)
                # The installed server looks beside its own package for the guide.
                self.assertIn("harmony/task-board/server.py", wheel.namelist())
            built = subprocess.run([sys.executable, "setup.py", "-q", "sdist", "--dist-dir", str(out)], **run)
            self.assertEqual(built.returncode, 0, built.stderr[-2000:])
            unpacked = Path(temporary) / "unpacked"
            with tarfile.open(next(out.glob("*.tar.gz"))) as sdist:
                members = [m for m in sdist.getmembers() if m.name.endswith("/docs/troubleshooting.md")]
                self.assertEqual(len(members), 1, "sdist must carry the canonical troubleshooting guide")
                self.assertEqual(sdist.extractfile(members[0]).read(), canonical)
                for member in sdist.getmembers():
                    target = (unpacked / member.name).resolve()
                    self.assertTrue(target.is_relative_to(unpacked.resolve()), member.name)
                    self.assertTrue(member.isfile() or member.isdir(), member.name)
                if hasattr(tarfile, "data_filter"):
                    sdist.extractall(unpacked, filter="data")
                else:
                    sdist.extractall(unpacked)
            # A user installing from the sdist builds the wheel from its extracted tree.
            from_sdist = Path(temporary) / "from-sdist"
            (tree,) = unpacked.iterdir()
            built = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
                                    "--no-index", str(tree), "--wheel-dir", str(from_sdist)],
                                   cwd=temporary, capture_output=True, text=True, timeout=300)
            self.assertEqual(built.returncode, 0, built.stderr[-2000:])
            with zipfile.ZipFile(next(from_sdist.glob("*.whl"))) as wheel:
                self.assertEqual(wheel.read("harmony/docs/troubleshooting.md"), canonical)


if __name__ == "__main__":
    unittest.main()

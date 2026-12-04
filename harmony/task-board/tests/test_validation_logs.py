"""Real managed checks in fresh Git repositories without Harmony ignore rules."""
import os
import subprocess
import types
from unittest import mock

from harmony import task_evidence
import test_workflow_smoothing as smoothing


class ValidationLogs(smoothing.ContentFingerprint):
    def setUp(self):
        super().setUp()
        self.git("config", "core.excludesFile", "/dev/null")
        self.board = types.SimpleNamespace(project_root=self.root, workflow=self.root / ".workflow")
        (self.root / "tests").mkdir()
        self.settings = {"validation": {"test_suites": [
            {"directory": "tests", "pattern": "test_local.py"}]}}

    def collect(self, mutation=None, known=None):
        suite = self.root / "tests/test_local.py"
        suite.write_text("import unittest\nfrom pathlib import Path\n"
                         "class Local(unittest.TestCase):\n def test_pass(self):\n  " +
                         (f"Path({mutation!r}).write_text('changed')" if mutation else "pass") + "\n")
        plan = task_evidence.derive({}, self.settings, self.root)
        # Bytecode is an unrelated generated project file, not a Harmony log.
        with mock.patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1"}):
            result = task_evidence.collect(self.board, 5, "5-w1", plan, self.settings,
                                           known or {}, lock_fd=None, now="test")
        record = result["results"]["tests/test_local.py"]
        self.assertEqual(record["exit_code"], 0)
        log = self.root / record["log"]
        self.assertTrue(log.is_file())
        self.assertIn("OK", log.read_text())
        return result, record

    def test_passing_check_keeps_real_unignored_log_and_current_evidence(self):
        result, record = self.collect()
        self.assertEqual(record["state"], "passed", record["why"])
        self.assertEqual(record["fingerprint"], self.fingerprint())
        self.assertIn(record["log"].encode(), subprocess.check_output(
            ["git", "-C", str(self.root), "ls-files", "--others", "--exclude-standard"]))
        again, _ = self.collect(known=result["results"])
        self.assertEqual(again["reused"], ["tests/test_local.py"])

    def test_project_changes_during_passing_checks_reject_evidence(self):
        for path in ("app.css", "untracked.py", "tests/other.py",
                     ".workflow/managed-checks/check.py", "project.log",
                     ".workflow/executions/5/project.log"):
            with self.subTest(path=path):
                target = self.root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("original")
                _, record = self.collect(mutation=path)
                self.assertEqual(record["state"], "missing")
                self.assertEqual(record["why"], "the checkout changed while validation ran")

    def test_tracked_files_named_like_generated_logs_still_count(self):
        path = self.root / ".workflow/executions/5/5-w1-validate-local-0123abcd.log"
        path.parent.mkdir(parents=True)
        path.write_text("original")
        self.git("add", str(path))
        before = self.fingerprint()
        path.write_text("changed")
        self.assertNotEqual(self.fingerprint(), before)
        self.git("commit", "-q", "-m", "tracked log")
        before = self.fingerprint()
        path.write_text("changed again")
        self.assertNotEqual(self.fingerprint(), before)

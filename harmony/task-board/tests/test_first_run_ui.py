"""Drive the served Companion DOM against disposable HTTP state, stopping at the execution offer."""

import json
import unittest
from unittest import mock

import test_companion_ui as ui
from test_task_kickoff import KickoffFixture, todo_ticket
from harmony import project_settings


@unittest.skipUnless(ui.JSDOM, "node with jsdom required (set HARMONY_JSDOM_PATH)")
class FirstRunPage(KickoffFixture):
    page = ui.CompanionPage.page

    def setUp(self):
        super().setUp()
        # These journeys resume a prepared task after the initial tour.
        self.assertEqual(self.call("POST", "/api/tour", {"status": "skipped"})[0], 200)

    def test_recover_configure_and_request_exact_offer_from_inspect(self):
        self.recovery_flow(paused=False)

    def test_same_flow_preserves_repository_pause_and_binds_the_offer_to_one_task(self):
        self.recovery_flow(paused=True)

    def recovery_flow(self, paused):
        self.httpd._execution_config = None
        (self.repo / ".git").mkdir(exist_ok=True)
        config = {"name": "Arithmetic", "execution": {"version": 1, "correction_ceiling": 2}}
        profile = self.repo / "harmony.json"
        profile.write_text(json.dumps(config))
        other = self.tmp / "another-repo"
        (other / ".git").mkdir(parents=True)
        project_settings.discover(self.httpd.board, other, "codex", "2026-11-18T12:00:00Z")
        if paused:
            status, result = self.call("POST", "/api/projects", {
                "path": str(self.repo), "mode": "managed", "paused": True,
                "expected_revision": project_settings.load(self.httpd.board)["revision"]})
            self.assertEqual(status, 200, result)
        controls = project_settings.preference(self.httpd.board, self.repo)
        # A human has accepted this definition before repository setup finishes.
        self.write(todo_ticket(granted=False, acceptance_criteria=None, board={
            "stage": "Blocked", "revision": 1, "project_assignment": str(self.repo)}))
        criteria = ["Addition returns the sum", "Existing arithmetic tests pass"]
        status, result = self.call("POST", "/api/tasks/5/definition/save", {
            "expected_revision": 1, "scope": {"summary": "Support addition", "out_of_scope": ["Division"]},
            "acceptance_criteria": criteria})
        self.assertEqual(status, 200, result)
        before = self.ticket(5)
        self.assertTrue(before["definition_provenance"]["reviewed"])
        command = "python3 -B -m unittest discover"
        preparation = {"project_path": str(self.repo), "expected_revision": before["board"]["revision"] + 1,
                       "validation_checks": [{"argv": command.split(), "cwd": "."}]}
        agent_headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.httpd.agent_token}
        agent_prepare = ("fetch('/api/tasks/5/definition/prepare', {method:'POST', "
                         "headers:" + json.dumps(agent_headers) + ", body:" + json.dumps(json.dumps(preparation))
                         + "}).then(async r => {if (!r.ok) throw Error(await r.text())})")
        link = '#lanes .lane[data-stage="Blocked"] .card[data-id="5"] .inspect'
        steps = [
            {"waitFor": f"!!document.querySelector('{link}')"}, {"click": link},
            {"waitFor": "!!document.querySelector('.prep-action-reopen_pre_run')"},
            {"click": ".preparation-details > summary"},
            {"snapshot": "blocked"}, {"click": ".prep-action-reopen_pre_run"},
            {"waitFor": "document.querySelector('.approval-result')?.textContent.includes('Returned to To Do')"},
            {"snapshot": "unblocked"}, {"eval": agent_prepare}, {"eval": "window.__app.loadInspect()"},
            {"waitFor": "!!document.querySelector('.prep-action-request_execution')"},
            {"snapshot": "configured"},
            {"click": ".prep-action-request_execution"},
            {"waitFor": "document.querySelector('.execution-confirmation[open]')?.textContent.includes('Addition returns the sum')"},
            {"eval": "if(document.querySelector('.execution-confirmation .primary')) throw Error('Prepare offered standalone approval')"},
            {"snapshot": "offered"},
        ]
        # Simulate only the external provider prerequisites. Every task and project operation reaches the server.
        with mock.patch.object(self.httpd, "setup_state", return_value=ui.setup_body(dismissed=True)):
            shots = self.page("#kanban", {}, steps, fake_timers=True, fixture_port=self.port)

        self.assertEqual(shots["blocked"]["requests"], [])
        self.assertNotIn("Inspect execution terms", shots["unblocked"]["visibleReport"])
        self.assertIn("Inspect execution terms", shots["configured"]["visibleReport"])
        writes = shots["offered"]["requests"]
        self.assertEqual([(r["method"], r["path"]) for r in writes], [
            ("POST", "/api/tasks/5/reopen-pre-run"), ("POST", "/api/tasks/5/definition/prepare"),
            ("POST", "/api/tasks/5/managed-review/preview")])
        self.assertEqual(writes[0]["body"], {"expected_revision": before["board"]["revision"]})
        self.assertEqual(writes[1]["body"], preparation)
        after = self.ticket(5)
        for field in ("scope", "acceptance_criteria", "definition_provenance", "authorization"):
            self.assertEqual(after[field], before[field], field)
        self.assertEqual(after["board"]["stage"], "Next")
        approvals = self.call("GET", "/api/board/5")[1]["card"]["approvals"]
        self.assertEqual(approvals, [])
        status, shown = self.call("POST", "/api/tasks/5/managed-review/preview", writes[-1]["body"])
        self.assertEqual(status, 200, shown)
        offer = shown["offer"]
        if paused:
            self.assertTrue(offer["activation_terms"])
            self.assertEqual(offer["scoped_execution"]["task_id"], 5)
            self.assertEqual(offer["scoped_execution"]["repository"], str(self.repo))
            self.assertEqual(offer["scoped_execution"]["repository_stop_generation"], controls["stop_generation"])
        current = project_settings.preference(self.httpd.board, self.repo)
        self.assertEqual(current["paused"], paused)
        self.assertEqual(current.get("stop_generation"), controls.get("stop_generation"))
        self.assertEqual(offer["acceptance_criteria"], criteria)
        self.assertIn(command, offer["validation"]["commands"][0])
        saved = json.loads(profile.read_bytes())
        self.assertEqual(saved["name"], config["name"])
        self.assertEqual(saved["execution"]["correction_ceiling"], 2)
        self.assertEqual(saved["execution"]["validation"]["test_suites"][0]["project_check"]["argv"], command.split())
        self.assertFalse((other / "harmony.json").exists())
        self.assertIsNone(self.ledger()["active"])
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertEqual((self.launches, self.dispatched), ([], []))

    def test_stale_recovery_refreshes_inspect_and_waits_for_another_click(self):
        self.write(todo_ticket(granted=False, board={"stage": "Blocked", "revision": 1}))
        selector = ".prep-action-reopen_pre_run"
        # Another editor saves a change after the first tab loads its recovery control.
        edit = """fetch('/api/tasks/5', {method: 'PATCH', headers: {'Content-Type': 'application/json',
          'Authorization': 'Bearer ' + localStorage.getItem('harmony-companion-access')},
          body: JSON.stringify({expected_revision: 1, next_action: 'Check the updated task'})})"""
        with mock.patch.object(self.httpd, "setup_state", return_value=ui.setup_body(dismissed=True)):
            shots = self.page("#inspect/5/prepare", {}, [
                {"waitFor": f"!!document.querySelector('{selector}')"}, {"eval": edit},
                {"click": selector}, {"waitFor": "!!document.querySelector('.preparation [role=alert]')"},
                {"snapshot": "stale"}, {"waitFor": f"!!document.querySelector('{selector}:enabled')"}, {"click": selector},
                {"waitFor": "document.querySelector('.preparation [role=status]')?.textContent.includes('Returned to To Do')"},
                {"snapshot": "retried"},
            ], fake_timers=True, fixture_port=self.port)
        self.assertIn("Could not return task to To Do", shots["stale"]["visibleReport"])
        self.assertEqual(len(shots["stale"]["requests"]), 2)
        self.assertEqual([r["body"]["expected_revision"] for r in shots["retried"]["requests"]], [1, 1, 2])
        self.assertEqual(self.ticket(5)["board"]["next_action"], "Check the updated task")
        self.assertEqual((self.launches, self.dispatched), ([], []))

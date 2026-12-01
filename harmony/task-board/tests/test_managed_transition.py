"""Real ledger/graph/approval/worker transitions; providers and validation boundaries isolated."""
import copy
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from test_task_kickoff import WorkerFixture, default_reply, te, task_graph, task_queue, codex_events, claude_events, verdict, ok_probe
from harmony import task_transition as transitions, task_chat, task_evidence, task_outcome, orchestration_stop


class OrphanExecutionEvidence(WorkerFixture):
    def test_missing_ticket_cannot_authorize_and_does_not_erase_execution_evidence(self):
        path = self.workflow / "executions" / "999.json"
        path.parent.mkdir(exist_ok=True)
        original = b'{"historical_evidence":"retained without canonical ticket"}\n'
        path.write_bytes(original)
        dispatch = mock.Mock(side_effect=AssertionError("orphan evidence cannot launch"))
        result = transitions.advance_approved(self.board_obj(), self.httpd.execution_config(),
            actor="test", now=te._now(), dispatch=dispatch)
        self.assertIsNone(result)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(dispatch.called)


class ManagedTransition(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.drive(default_reply("fail"), ceiling=2)
        self.old_history = copy.deepcopy(self.ledger()["history"])
        self.old_graph = (self.workflow / "graphs/5.json").read_bytes()
        self.configure({"execution": {"version": 1, "budget": {"max_minutes": 20}, "unattended": {"validation_retries": 2, "recovery_retries": 2}}})
        patcher = mock.patch.object(task_evidence, "FINGERPRINT", lambda root: "verified-checkout")
        patcher.start(); self.addCleanup(patcher.stop)

    def prepare(self, **extra):
        return transitions.prepare(self.board_obj(), self.httpd.execution_config(), 5,
            expected_revision=self.ticket(5)["board"]["revision"], actor="test", now=te._now(), **extra)

    def approve(self, offer):
        request = offer["approval_request"]
        self.board_obj().decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
            binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="chat")
        return request

    def activate(self, request, **extra):
        return te.after_decision(self.board_obj(), self.httpd.execution_config(), 5,
            approval_request_id=request["id"], decision="approve", actor="human", now=te._now(), probe=ok_probe, **extra)

    def test_exhausted_unbudgeted_implementation_and_new_defaults_prepare_from_blocked(self):
        offered = self.prepare()
        self.assertFalse(offered["dispatch"])
        self.assertEqual(offered["settings"]["budget_terms"]["additional_allowance"], {"max_minutes": 20})
        self.assertEqual(offered["settings"]["correction_ceiling"], 3)
        self.assertIn("adopted_implementation", offered["settings"])
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        self.assertEqual(self.old_history, self.ledger()["history"])
        self.assertNotIn("budget", self.old_history[0]["settings"])

    def test_repeat_and_concurrent_interfaces_reuse_one_offer(self):
        def prepare(_): return self.prepare()["approval_request"]["id"]
        with ThreadPoolExecutor(max_workers=3) as pool:
            ids = list(pool.map(prepare, range(3)))
        self.assertEqual(len(set(ids)), 1)
        board = self.board_obj()
        chat = task_chat.offer(board, self.httpd.execution_config(), 5, actor="test", now=te._now(), probe=ok_probe)
        companion = task_outcome.prepare(board, self.httpd.execution_config(), 5,
            expected_revision=self.ticket(5)["board"]["revision"], actor="test", now=te._now())
        self.assertEqual(chat["terms"]["approval_request_id"], ids[0])
        self.assertEqual(companion["approval_request"]["id"], ids[0])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)

    def test_approval_adopts_implementation_without_old_ceiling_conflict(self):
        request = self.approve(self.prepare())
        result = self.activate(request)
        self.assertTrue(result["dispatch"], result)
        self.assertEqual(self.graph()["config"]["correction_ceiling"], 3)
        self.assertEqual(task_graph.node(self.graph(), "implement")["state"], "completed")
        self.assertEqual(self.old_history, self.ledger()["history"])
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        self.assertEqual(self.ledger()["active"]["budget_grant"]["allowance"], {"max_minutes": 20})
        self.assertEqual(self.ledger()["active"]["attempts"], [])
        repeated = self.activate(request)
        self.assertTrue(repeated["replayed"])
        self.assertEqual(self.ledger()["sequence"], 2)

    def test_busy_checkout_becomes_free_without_reapproval(self):
        request = self.approve(self.prepare())
        blocked = self.activate(request, admit=lambda: "checkout busy")
        self.assertEqual(blocked["outcome"], "not_admitted")
        self.assertEqual(transitions.plan(self.board_obj(), self.httpd.execution_config(), 5)["state"], "approved_waiting")
        self.assertTrue(self.activate(request)["dispatch"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)

    def test_each_activation_write_is_reconciled_after_interruption(self):
        # One real activation, interrupted once after every durable boundary in succession.
        request = self.approve(self.prepare())
        boundaries = ["approved", "archived", "graph_installed", "ticket_installed"]
        original = te.Ledger.write
        for boundary in boundaries:
            def interrupted(store, ledger):
                original(store, ledger)
                intent = ledger.get("pending_intent") or {}
                if (intent.get("activation") or {}).get("state") == boundary:
                    raise OSError("interruption after " + boundary)
            with mock.patch.object(te.Ledger, "write", interrupted):
                with self.assertRaises(te.ExecutionError): self.activate(request)
            self.assertIsNone(self.ledger()["active"])
        result = self.activate(request)
        self.assertTrue(result["dispatch"])
        self.assertEqual(self.ledger()["sequence"], 2)
        self.assertEqual(len(self.ledger()["budget_grants"]), 1)
        self.assertEqual(self.old_history, self.ledger()["history"])

    def test_unknown_old_time_does_not_become_new_grant_usage(self):
        request = self.approve(self.prepare()); self.activate(request)
        ledger = self.ledger(); active = ledger["active"]
        # Historical missing measurements remain on their original records.
        with mock.patch.object(te, "_read_record", return_value=None):
            used = te._account_budget(ledger, active, self.runs)
        self.assertEqual(used["runs_without_time"], 0)
        self.assertEqual(len(ledger["history"][0]["attempts"]), len(self.old_history[0]["attempts"]))
        active["attempts"] = [{"run_id": "new-unmeasured", "provider": "codex", "state": "recorded"}]
        with mock.patch.object(te, "_read_record", return_value=None):
            self.assertEqual(te._account_budget(ledger, active, self.runs)["runs_without_time"], 1)

    def test_checkout_evidence_change_revalidates_without_reapproval(self):
        offered = self.prepare(); request = self.approve(offered)
        evidence = next(iter(offered["settings"]["continuation"]["evidence"]))
        (self.repo / evidence).write_text("updated historical evidence; not consent")
        self.assertTrue(self.activate(request)["dispatch"])

    def test_user_completion_choice_survives_successor_without_new_authority(self):
        t=self.ticket(5)
        t['completion_policy']={'source':'user','human_acceptance_required':False,'note':'Complete automatically.'}
        self.write(t)
        request=self.approve(self.prepare())
        self.assertFalse(request['execution_offer']['completion_policy']['human_acceptance_required'])
        self.assertTrue(self.activate(request)['dispatch'])
        self.assertFalse(te.store.human_acceptance_required(self.ticket(5)))
        self.assertEqual(self.ledger()['active']['authorization']['approval_request_id'],request['id'])
        self.assertEqual(self.old_history,self.ledger()['history'])
        self.assertEqual(len(self.ticket(5)['approval_requests']),1)

    def test_scope_change_stops_before_activation(self):
        request = self.approve(self.prepare())
        ticket = self.ticket(5); ticket["scope"]["summary"] = "Different work"; self.write(ticket)
        with self.assertRaises(te.ExecutionError): self.activate(request)
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_held_worker_ownership_never_launches_twice(self):
        request = self.approve(self.prepare())
        held = te._worker_lock(self.workflow, 5)
        try:
            result = self.activate(request)
            self.assertEqual(result["outcome"], "not_admitted")
            self.assertIn("ownership", result["message"])
        finally: held.close()
        self.assertTrue(self.activate(request)["dispatch"])

    def test_stopped_queue_scoped_offer_and_subsequent_stop_revokes(self):
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            queue = qstore.load(); queue["operator_pause"] = {"by": "human", "at": te._now()}
            queue["orchestration_stop"] = {"by": "human", "at": te._now()}; qstore.write(queue)
        offered = self.prepare(run_only=True)
        self.assertIn("only this approved operation", offered["settings"]["activation_terms"])
        request = self.approve(offered); outcome = self.activate(request)
        self.assertTrue(outcome["dispatch"])
        self.assertTrue(qstore.load()["operator_pause"])
        self.assertTrue(transitions.scoped_allowed(self.board_obj(), 5, self.ledger()["active"]["settings"]))
        with mock.patch.object(task_queue.project_settings, "repository_controls", return_value=False):
            task_queue.stop_orchestration(self.board_obj(), expected_revision=qstore.load()["revision"], actor="human", now=te._now())
        self.assertFalse(transitions.scoped_allowed(self.board_obj(), 5, self.ledger()["active"]["settings"]))
        self.assertIsNone(te.begin_dispatch(self.board_obj(), 5, outcome["workflow_id"]))

    def test_validation_failure_is_not_an_independent_review(self):
        ledger = self.ledger(); attempt = ledger["history"][-1]["attempts"][-1]
        ref = self.workflow / "executions/5" / (attempt["run_id"] + ".review.json")
        doc = json.loads(ref.read_text()); doc["source"] = "validation"; ref.write_text(json.dumps(doc))
        offered = self.prepare()
        self.assertIn("not independent reviews", offered["settings"]["continuation"]["scope"])
        self.assertIn("adopted_implementation", offered["settings"])


    def validation_boundary(self, outputs=None):
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests/test_widget.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_widget(self): pass\n")
        self.executed_checks = []
        outputs = list(outputs or [])
        def run(spec):
            self.executed_checks.append(spec)
            output = outputs.pop(0) if outputs else "test_widget (m.T) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
            return {"exit_code": 1 if "FAILED" in output else 0, "output": output, "error": None}
        patches = [mock.patch.object(task_evidence, "RUN_SUITE", run),
                   mock.patch.object(task_evidence, "RUNTIME", lambda *a, **k: "test-runtime"),
                   mock.patch.object(te, "RECOVERY_BACKOFF_S", 0)]
        for patch in patches: patch.start(); self.addCleanup(patch.stop)

    def test_genuine_review_correction_rereview_uses_same_consent(self):
        self.validation_boundary()
        request = self.approve(self.prepare()); result = self.activate(request)
        self.fake_dispatch(self.board_obj(), 5, result["workflow_id"])
        reviews = iter(["fail", "pass"])
        def reply(n, spec):
            return (codex_events(verdict(next(reviews))), 0) if spec["role"] == "reviewer" else (claude_events(), 0)
        invoke, calls = self.genuine(reply)
        outcome = self.work(invoke, workflow_id=result["workflow_id"])
        self.assertEqual(outcome, "awaiting_gate", self.ledger())
        self.assertEqual([c["role"] for c in calls], ["reviewer", "correction", "reviewer"])
        self.assertEqual(len(self.executed_checks), 1)  # unchanged result reuses actual collected pass
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)
        self.assertEqual(len(self.ledger()["active"]["attempts"]), 3)

    def test_two_callers_dispatch_exactly_one_owned_worker(self):
        request = self.approve(self.prepare())
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.activate(request), range(2)))
        for outcome in results:
            self.fake_dispatch(self.board_obj(), 5, outcome["workflow_id"])
        self.assertEqual(sum(wf == "5-w2" for _, wf, _ in self.launches), 1)
        self.assertEqual(self.ledger()["sequence"], 2)

    def test_claim_commit_interrupted_after_write_keeps_same_workflow_and_grant(self):
        request = self.approve(self.prepare()); original = te.Ledger.write
        def interrupted(store, ledger):
            original(store, ledger)
            if (ledger.get("active") or {}).get("transition_id"):
                raise OSError("lost response after durable claim")
        with mock.patch.object(te.Ledger, "write", interrupted):
            with self.assertRaises(te.ExecutionError): self.activate(request)
        result = self.activate(request)
        self.assertEqual(result["workflow_id"], "5-w2")
        self.assertTrue(result["replayed"])
        self.assertEqual(len(self.ledger()["budget_grants"]), 1)

    def test_scoped_pending_operation_advances_without_unpausing_queue(self):
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            q = qstore.load(); q["operator_pause"] = {"at": te._now(), "by": "human"}; qstore.write(q)
        request = self.approve(self.prepare(run_only=True))
        self.assertEqual(self.activate(request, admit=lambda: "busy")["outcome"], "not_admitted")
        result = task_queue.advance(self.board_obj(), self.httpd.execution_config(), actor="test", now=te._now(),
                                    probe=ok_probe, dispatch=self.fake_dispatch, live=[])
        self.assertEqual(result["dispatched"], [(5, "5-w2")])
        self.assertIsNotNone(qstore.load()["operator_pause"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)

    def test_recorder_stop_monitor_honors_scope_then_stops_owned_process(self):
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            q = qstore.load(); q["operator_pause"] = {"at": te._now(), "by": "human"}; q["orchestration_stop"] = {"at": te._now(), "by": "human"}; qstore.write(q)
        offered = self.prepare(run_only=True)
        permission = offered["settings"]["scoped_execution"]
        with mock.patch.dict(os.environ, {orchestration_stop.ENV: str(qstore.path), "HARMONY_SCOPED_EXECUTION": json.dumps(permission)}):
            self.assertFalse(orchestration_stop.requested(qstore.path))
            with qstore.locked():
                q = qstore.load(); q["stop_generation"] = q.get("stop_generation", 0) + 1; qstore.write(q)
            self.assertTrue(orchestration_stop.requested(qstore.path))

    def test_unreadable_graph_is_precise_and_preserved(self):
        path = self.workflow / "graphs/5.json"; path.write_text("not JSON")
        with self.assertRaisesRegex(te.ExecutionError, "graph"):
            self.prepare()
        self.assertEqual(path.read_text(), "not JSON")

    def test_local_tool_schema_and_http_offer_share_budget_and_scope_terms(self):
        from harmony import local_mcp
        schema = next(t for t in local_mcp.tool_definitions() if t["name"] == "offer_task_execution")
        self.assertIn("additional_budget", schema["inputSchema"]["properties"])
        self.assertIn("run_only", schema["inputSchema"]["properties"])
        status, response = self.call("POST", "/api/tasks/5/chat/offer", {"additional_budget": {"max_minutes": 20}, "run_only": True})
        self.assertEqual(status, 200, response)
        self.assertEqual(response["offer"]["budget_terms"]["additional_allowance"], {"max_minutes": 20})
        self.assertIn("scoped_execution", response["offer"])
        self.assertFalse(response["launched"])


    def test_dispatch_interrupted_before_worker_ownership_recovers_same_operation(self):
        request = self.approve(self.prepare()); outcome = self.activate(request)
        got = te.begin_dispatch(self.board_obj(), 5, outcome["workflow_id"])
        self.assertIsNotNone(got); got[1].close()  # dispatcher died before subprocess ownership
        te.reconcile(self.board_obj(), 5, self.runs, now=te._now())
        self.assertEqual(transitions.plan(self.board_obj(), self.httpd.execution_config(), 5)["state"], "resume")
        advanced = task_queue.advance(self.board_obj(), self.httpd.execution_config(), actor="test", now=te._now(),
                                     live=[], probe=ok_probe, dispatch=self.fake_dispatch)
        self.assertEqual(advanced["dispatched"], [(5, "5-w2")])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)
        self.assertEqual(len(self.ledger()["budget_grants"]), 1)
        self.assertEqual(self.ledger()["active"]["recovery"]["recovery_retries"], 1)

    def test_status_distinguishes_approved_waiting_and_recovering(self):
        request = self.approve(self.prepare())
        view = te.execution_view(self.workflow, self.runs, 5)
        self.assertEqual(view["state"], "approved_waiting")
        original = te.Ledger.write
        def interrupted(store, ledger):
            original(store, ledger)
            if ((ledger.get("pending_intent") or {}).get("activation") or {}).get("state") == "approved":
                raise OSError("interrupted")
        with mock.patch.object(te.Ledger, "write", interrupted):
            with self.assertRaises(te.ExecutionError): self.activate(request)
        self.assertEqual(te.execution_view(self.workflow, self.runs, 5)["state"], "recovering")

    def test_worker_actionable_decision_is_structured_and_never_a_pass(self):
        from harmony import task_recovery
        diagnosis = {"class": task_recovery.DECISION, "reason": "Approved check requires unavailable access", "decision_needed": "Provide access or revise scope", "evidence": ["validation.log"]}
        self.assertEqual(task_recovery.worker_diagnosis("HARMONY_BLOCKER " + json.dumps(diagnosis)), diagnosis)
        self.assertIsNone(task_recovery.worker_diagnosis("Everything passed"))
        self.assertIsNone(task_recovery.worker_diagnosis("HARMONY_BLOCKER {}"))


    def test_additional_grant_preserves_known_unspent_allowance(self):
        store = te.Ledger(self.workflow, 5)
        with store.locked():
            ledger = store.load(); ledger["history"][-1]["settings"]["budget"] = {"max_minutes": 10}; store.write(ledger)
        before = copy.deepcopy(self.ledger()["history"])
        measured = {"duration_ms": {"wall": {"value": 60000}}, "cost": {"estimated_list_cost_usd": {"value": 0}}}
        # Six historical provider runs, one minute each: four remain, plus twenty additional.
        original = te._read_record
        def record(directory, run_id):
            return {**(original(directory, run_id) or {}), **measured} if run_id in {a["run_id"] for a in before[-1]["attempts"] if a.get("provider") != "local"} else original(directory, run_id)
        with mock.patch.object(te, "_read_record", record): offered = self.prepare()
        terms = offered["settings"]["budget_terms"]
        self.assertEqual(terms["additional_allowance"], {"max_minutes": 20})
        self.assertEqual(terms["carried_allowance"], {"max_minutes": 4})
        self.assertEqual(terms["total_grant_limit"], {"max_minutes": 24})
        self.assertEqual(self.ledger()["history"], before)

    def test_changed_model_prepares_new_material_offer_once(self):
        first = self.prepare()["approval_request"]
        self.configure({"execution": {"version": 1, "budget": {"max_minutes": 20},
            "roles": {"reviewer": {"model": "different-review-model"}}}})
        second = self.prepare()["approval_request"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.prepare()["approval_request"]["id"], second["id"])

    def test_ui_offer_approved_via_chat_launches_once(self):
        status, offer = self.call("POST", "/api/tasks/5/continuation/prepare", {"expected_revision": self.ticket(5)["board"]["revision"]})
        self.assertEqual(status, 200, offer)
        request = offer["approval_request"]
        payload = {"request_id": "chat-explicit-decision", "approval_request_id": request["id"], "decision": "approve",
                   "binding_token": request["binding_token"], "execution_sha": request["execution_offer"]["execution_sha"]}
        status, reply = self.call("POST", "/api/tasks/5/chat/decide", payload)
        self.assertEqual(status, 200, reply); self.assertTrue(reply["launched"], reply)
        launches = len(self.launches)
        self.call("POST", "/api/tasks/5/chat/decide", payload)
        self.assertEqual(len(self.launches), launches)

    def test_confirmed_failed_worker_spawn_recovers_without_new_approval(self):
        request = self.approve(self.prepare()); result = self.activate(request)
        begun = te.begin_dispatch(self.board_obj(), 5, result["workflow_id"])
        te.dispatch_failed(self.board_obj(), 5, result["workflow_id"], "Popen failed before child creation")
        begun[1].close()
        result = transitions.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
            actor="test", now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result["dispatch"], result)
        self.assertEqual(result["workflow_id"], "5-w2")
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)
        self.assertEqual(len(self.ledger()["active"]["dispatch_failures"]), 1)


    def test_single_provider_still_uses_independent_review_role_and_same_budget_terms(self):
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            q = qstore.load(); q["disabled_providers"] = ["claude"]; qstore.write(q)
        offered = self.prepare()
        self.assertEqual({v["provider"] for v in offered["settings"]["roles"].values()}, {"codex"})
        self.assertEqual(offered["settings"]["budget_terms"]["additional_allowance"], {"max_minutes": 20})
        self.assertIn("read-only", offered["settings"]["permissions"]["reviewer"])

    def test_spend_only_extension_cannot_silently_unbound_codex(self):
        with self.assertRaisesRegex(te.ExecutionError, "spend-only"):
            self.prepare(additional_budget={"max_usd": 1})
        self.assertIsNone(self.ledger()["pending_intent"])


    def test_cli_continue_and_companion_prepare_reuse_identical_operation(self):
        import io
        import contextlib
        from harmony import cli
        project = {"root": self.repo, "workflow_dir": self.workflow, "runs_dir": self.runs}
        output = io.StringIO()
        config = self.httpd.execution_config()
        with mock.patch.object(cli, "resolve_project", return_value=project), mock.patch.object(te, "load_config", return_value=config), contextlib.redirect_stdout(output):
            result = cli.main(["task", "continue", "--task-id", "5", "--additional-minutes", "20", "--json"])
        self.assertEqual(result, 0, output.getvalue())
        command = json.loads(output.getvalue())
        offered = self.prepare()
        self.assertEqual(command["approval_request"]["id"], offered["approval_request"]["id"])
        self.assertFalse(command["dispatch"])


    def test_budgeted_graph_rollover_interruption_recovers_without_reapproval(self):
        from test_task_kickoff import Died
        self.configure({"execution": {"version": 1, "correction_ceiling": 1, "budget": {"max_minutes": 20},
            "unattended": {"validation_retries": 2, "recovery_retries": 2}}})
        self.validation_boundary()
        tree = ["before-correction"]
        fingerprint = mock.patch.object(task_evidence, "FINGERPRINT", lambda root: tree[0])
        fingerprint.start(); self.addCleanup(fingerprint.stop)
        request = self.approve(self.prepare()); result = self.activate(request)
        self.fake_dispatch(self.board_obj(), 5, result["workflow_id"])
        reviews, corrections = [0], [0]
        def reply(n, spec):
            if spec["role"] == "correction":
                corrections[0] += 1; tree[0] = "correction-" + str(corrections[0])
                return claude_events(), 0
            reviews[0] += 1
            verdict_ = "pass" if reviews[0] == 3 else "fail"
            return codex_events(te.VERDICT_MARK + " " + json.dumps({"verdict": verdict_, "summary": "finding-" + str(reviews[0])})), 0
        invoke, calls = self.genuine(reply)
        original = type(self.graph_store()).write
        interrupted = [False]
        def write(store, graph):
            original(store, graph)
            if not interrupted[0] and (self.ledger()["active"] or {}).get("pending_graph_transition"):
                interrupted[0] = True; raise Died()
        with mock.patch.object(type(self.graph_store()), "write", write):
            with self.assertRaises(Died): self.work(invoke, workflow_id=result["workflow_id"])
        self.worker_exits()
        te.reconcile(self.board_obj(), 5, self.runs, now=te._now())
        self.assertNotIn("pending_graph_transition", self.ledger()["active"])
        resumed = transitions.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
            actor="test", now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(resumed["dispatch"], resumed)
        self.fake_dispatch(self.board_obj(), 5, resumed["workflow_id"])
        self.assertEqual(self.work(invoke, workflow_id=resumed["workflow_id"]), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["reviewer", "correction", "reviewer", "correction", "reviewer"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)
        self.assertEqual(len(self.ledger()["budget_grants"]), 1)
        self.assertEqual(self.ledger()["sequence"], 2)



    def test_task_specific_zero_corrections_survives_new_budget_defaults(self):
        ticket = self.ticket(5); ticket["execution_settings"] = {"correction_ceiling": 0}; self.write(ticket)
        offered = self.prepare()
        self.assertEqual(offered["settings"]["correction_ceiling"], 0)
        self.assertEqual(offered["settings"]["budget_terms"]["additional_allowance"], {"max_minutes": 20})

    def test_provenance_labels_do_not_replace_same_semantic_offer(self):
        first = self.prepare()["approval_request"]
        original = te.effective_settings
        def settings(*args, **kwargs):
            result, problems = original(*args, **kwargs)
            result["sources"]["budget"] = "same effective value from another source"
            return result, problems
        with mock.patch.object(te, "effective_settings", settings):
            self.assertEqual(self.prepare()["approval_request"]["id"], first["id"])


    def stopped_before_worker(self):
        request = self.approve(self.prepare()); result = self.activate(request)
        dispatched = te.begin_dispatch(self.board_obj(), 5, result["workflow_id"]); dispatched[1].close()
        te.reconcile(self.board_obj(), 5, self.runs, now=te._now())
        return request

    def test_chat_resumes_same_approved_operation_from_current_lane(self):
        request = self.stopped_before_worker()
        offer = task_chat.offer(self.board_obj(), self.httpd.execution_config(), 5, actor="test", now=te._now(), probe=ok_probe)
        self.assertEqual(offer["state"], "authorized_resume")
        self.assertEqual(offer["terms"]["approval_request_id"], request["id"])
        result = task_chat.decide(self.board_obj(), self.httpd.execution_config(), 5, request_id=offer["request_id"],
            decision="approve", **{k:v for k,v in offer["terms"].items() if k != "gate_id"}, actor="test", now=te._now(), probe=ok_probe)
        self.assertTrue(result["launched"], result)
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)
        self.assertEqual(result["kickoff"]["workflow_id"], "5-w2")

    def test_busy_checkout_does_not_spend_recovery_or_clear_same_resume(self):
        self.stopped_before_worker()
        before = self.ledger()["active"].get("recovery")
        with mock.patch.object(task_queue, "slot_problem", return_value="another owned workflow"):
            result = transitions.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
                actor="test", now=te._now(), probe=ok_probe, launch=True)
        self.assertEqual(result["outcome"], "waiting")
        self.assertIn("interruption", self.ledger()["active"])
        self.assertEqual(self.ledger()["active"].get("recovery"), before)
        result = transitions.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
            actor="test", now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(result["dispatch"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)

    def test_cli_style_retry_of_undispatched_claim_keeps_same_workflow(self):
        request = self.approve(self.prepare()); initial = self.activate(request)
        retry = transitions.continue_task(self.board_obj(), self.httpd.execution_config(), 5,
            actor="test", now=te._now(), probe=ok_probe, launch=True)
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["workflow_id"], initial["workflow_id"])
        self.assertEqual(self.ledger()["sequence"], 2)


    def test_actual_start_from_blocked_prepares_shared_offer_without_lane_repair(self):
        before = len(self.launches)
        status, result = self.start(request_id="start-existing-blocked")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["outcome"], "awaiting_approval")
        self.assertFalse(result["dispatch"])
        same = self.prepare()
        self.assertEqual(result["approval_request"]["id"], same["approval_request"]["id"])
        self.assertEqual(len(self.launches), before)
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_actual_start_can_prepare_while_dispatch_is_stopped(self):
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            q = qstore.load(); q["operator_pause"] = {"at": te._now(), "by": "human"}
            q["orchestration_stop"] = {"at": te._now(), "by": "human"}; qstore.write(q)
        status, result = self.start(request_id="start-paused-blocked")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["outcome"], "awaiting_approval")
        self.assertIn("scoped_execution", result["settings"])
        self.assertIsNotNone(qstore.load()["operator_pause"])

    def test_automatic_queue_admission_does_not_create_unapproved_new_offer(self):
        result = te.kickoff(self.board_obj(), self.httpd.execution_config(), 5,
            request_id="queue-unapproved-next", expected_revision=self.ticket(5)["board"]["revision"],
            actor="queue", now=te._now(), probe=ok_probe, request_approval=False)
        self.assertEqual(result["outcome"], "not_authorized")
        self.assertIsNone(self.ledger()["pending_intent"])


    def test_malformed_start_cannot_create_a_continuation_offer(self):
        with self.assertRaises(te.ExecutionError):
            te.kickoff(self.board_obj(), self.httpd.execution_config(), 5,
                request_id="bad", expected_revision=self.ticket(5)["board"]["revision"],
                actor="test", now=te._now(), probe=ok_probe)
        self.assertIsNone(self.ledger()["pending_intent"])
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())


    def test_interrupted_ticket_commit_is_recovering_through_all_preparation_surfaces(self):
        request = self.approve(self.prepare())
        original = te.Ledger.write
        def interrupted(store, ledger):
            original(store, ledger)
            if ((ledger.get("pending_intent") or {}).get("activation") or {}).get("state") == "ticket_installed":
                raise OSError("lost after ticket write")
        with mock.patch.object(te.Ledger, "write", interrupted):
            with self.assertRaises(te.ExecutionError): self.activate(request)
        chat = task_chat.offer(self.board_obj(), self.httpd.execution_config(), 5, actor="test", now=te._now(), probe=ok_probe)
        self.assertEqual(chat["state"], "recovering")
        companion = task_outcome.prepare(self.board_obj(), self.httpd.execution_config(), 5,
            expected_revision=self.ticket(5)["board"]["revision"], actor="test", now=te._now())
        self.assertEqual(companion["approval_request"]["id"], request["id"])
        cli = transitions.continue_task(self.board_obj(), self.httpd.execution_config(), 5, actor="test", now=te._now(), launch=False)
        self.assertEqual(cli["outcome"], "recovering")
        self.assertTrue(self.activate(request)["dispatch"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)


    def test_concurrent_cli_float_and_chat_integer_budget_reuse_one_operation(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda value: self.prepare(additional_budget={"max_minutes": value})["approval_request"]["id"], [20, 20.0]))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.ticket(5)["approval_requests"]), 1)


if __name__ == "__main__": unittest.main()

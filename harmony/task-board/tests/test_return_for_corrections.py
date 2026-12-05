"""Returning a passed, unaccepted workflow for corrections; providers are simulated."""
import copy
import json
import subprocess
import unittest
from unittest import mock

from test_task_kickoff import WorkerFixture, default_reply, recorder_alive, running_record, store, te, todo_ticket
from harmony import task_branches, task_queue
from test_companion_ui import CHROME, run_browser


class Passed(WorkerFixture):
    def setUp(self):
        super().setUp()
        # Pin the zero-correction contract exercised by the returned workflow.
        state, self.first_calls = self.drive(ceiling=0)
        self.assertEqual(state, "awaiting_gate")
        self.board()  # the poll prepares the final review
        self.old_graph = (self.workflow / "graphs/5.json").read_bytes()
        self.old_ledger = copy.deepcopy(self.ledger())
        self.old_authorization = copy.deepcopy(self.ticket(5)["authorization"])
        (self.repo / "findings.txt").write_text("the reviewed result still needs this correction")
        modules = self.repo / "node_modules"
        (modules / "jsdom").mkdir(parents=True)
        (modules / "jsdom/package.json").write_text("{}")
        self.payload = dict(request_id="return-000000001", expected_revision=self.ticket(5)["board"]["revision"],
                            remaining_scope="Correct the reported finding and validate", evidence=["findings.txt"],
                            validation=dict(jsdom_path=str(modules), test_suites=[dict(directory="tests", pattern="test_widget.py")]))

    def offer(self, **changes):
        return self.call("POST", "/api/tasks/5/return-for-corrections", {**self.payload, **changes})

    def ask(self):
        status, reply = self.offer()
        self.assertEqual(status, 200, reply)
        return reply["approval_request"]

    def decide(self, request, decision="approve", **extra):
        return self.call("POST", "/api/tasks/5/approval/decide", dict(
            request_id=request["id"], action=request["action"], gate_id=request["gate_id"],
            binding=request["binding_token"], decision=decision, **extra))

    def completion(self, state="pending"):
        return [r for r in self.ticket(5)["approval_requests"]
                if r["action"] == "workflow_complete" and r["state"] == state]

    def assert_nothing_changed(self):
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        ledger = self.ledger()
        self.assertEqual(ledger["active"], self.old_ledger["active"])
        self.assertEqual(ledger["history"], [])
        self.assertEqual(ledger["sequence"], 1)
        self.assertEqual(len(self.launches), 1)
        self.assertFalse((self.workflow / "executions/5/5-w1.graph.json").exists())

    def assert_returned_once(self):
        """One old claim superseded with its PASS intact, one new claim, one launch and the archive byte for byte."""
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
        passed = json.loads(self.old_graph)
        self.assertEqual([n["outcome"] for n in passed["nodes"] if n["id"] == "review-1"], ["pass"])
        ledger = self.ledger()
        self.assertEqual([(r["workflow_id"], r["outcome"]) for r in ledger["history"]], [("5-w1", "superseded")])
        self.assertEqual(ledger["history"][0]["attempts"], self.old_ledger["active"]["attempts"])
        self.assertEqual(ledger["active"]["workflow_id"], "5-w2")
        self.assertEqual(ledger["sequence"], 2)
        self.assertIsNone(ledger["pending_intent"])
        self.assertEqual([launch[:2] for launch in self.launches], [(5, "5-w1"), (5, "5-w2")])
        self.assertEqual(ledger["consumed"].count(ledger["active"]["authorization"]["approval_request_id"]), 1)
        graph = self.graph()
        self.assertEqual((graph["config"]["correction_ceiling"], [n["type"] for n in graph["nodes"]]),
                         (0, ["implement", "review", "release"]))
        self.assertEqual(self.completion(), [])


class Requesting(Passed):
    def test_a_request_starts_nothing_and_leaves_the_claim_graph_and_final_review(self):
        pending = self.completion()
        self.assertEqual(len(pending), 1)
        status, reply = self.offer()
        self.assertEqual(status, 200, reply)
        self.assertFalse(reply["dispatch"])
        self.assertEqual(reply["outcome"], "awaiting_approval")
        offered = reply["settings"]["continuation"]
        self.assertEqual((offered["kind"], offered["previous_workflow"], offered["expected_revision"]),
                         ("return_for_corrections", "5-w1", self.payload["expected_revision"]))
        self.assertEqual(offered["graph_sha"], te._digest(json.loads(self.old_graph)))
        self.assertEqual(offered["passed_review"]["node"], "review-1")
        self.assertEqual(reply["settings"]["correction_ceiling"], 0)
        self.assert_nothing_changed()
        self.assertEqual(self.ticket(5)["authorization"], self.old_authorization)
        self.assertEqual(self.ticket(5).get("execution_continuation"), None)
        # The human keeps both choices, each current and undecided.
        self.assertEqual([r["id"] for r in self.completion()], [pending[0]["id"]])
        states = {a["id"]: a["effective_state"] for a in self.board()[5]["approvals"]}
        self.assertEqual({states[pending[0]["id"]], states[reply["approval_request"]["id"]]}, {"pending"})

    def test_the_same_request_is_idempotent_and_a_changed_one_refused(self):
        first = self.offer()[1]
        requests = len(self.ticket(5)["approval_requests"])
        replay = self.offer()[1]
        self.assertTrue(replay["replayed"])
        self.assertFalse(replay["dispatch"])
        self.assertEqual(replay["approval_request"]["id"], first["approval_request"]["id"])
        self.assertEqual(len(self.ticket(5)["approval_requests"]), requests)
        self.assertEqual(self.offer(remaining_scope="different")[0], 409)
        (self.repo / "findings.txt").write_text("changed")
        self.assertEqual(self.offer()[0], 409)  # the same id cannot name other evidence
        self.assert_nothing_changed()

    def test_a_new_offer_replaces_an_undecided_one(self):
        first = self.ask()
        second = self.offer(request_id="return-000000002", remaining_scope="Narrower",
                            expected_revision=self.ticket(5)["board"]["revision"])[1]["approval_request"]
        states = {r["id"]: r["state"] for r in self.ticket(5)["approval_requests"]}
        self.assertEqual((states[first["id"]], states[second["id"]]), ("superseded", "pending"))
        self.assertEqual(self.decide(first)[0], 409)
        self.assert_nothing_changed()

    def test_refusals_write_nothing(self):
        before = self.ticket(5)
        self.assertEqual(self.offer(expected_revision=0)[0], 409)
        self.assertEqual(self.offer(evidence=["missing.txt"])[0], 400)
        self.assertEqual(self.offer(evidence=["../outside.txt"])[0], 400)
        self.assertEqual(self.offer(remaining_scope=" ")[0], 400)
        profile = copy.deepcopy(self.payload["validation"])
        profile["test_suites"][0]["directory"] = "tests;touch pwned"
        self.assertEqual(self.offer(validation=profile)[0], 400)
        self.assertEqual(self.call("POST", "/api/tasks/5/return-for-corrections", {"request_id": "return-000000001"})[0], 400)
        self.assertEqual(self.call("POST", "/api/tasks/5/return-for-corrections",
                                   {**self.payload, "grant": True})[0], 400)
        self.assertEqual(self.ticket(5), before)
        self.assert_nothing_changed()

    def test_unrelated_blocker_refused(self):
        doc = self.ticket(5)
        doc["blocker"] = {"reason": "Need credentials"}
        self.write(doc)
        status, reply = self.offer(expected_revision=doc["board"]["revision"])
        self.assertEqual(status, 409)
        self.assertIn("unrelated", reply["error"])
        self.assert_nothing_changed()

    def test_completed_and_cancelled_tasks_refused(self):
        for status in ("DONE", "CANCELLED"):
            doc = self.ticket(5)
            self.write({**doc, "status": status})
            self.assertEqual(self.offer()[0], 409, status)
            self.write(doc)
        self.assert_nothing_changed()

    def test_a_live_or_uncertain_run_or_held_worker_lock_refuses(self):
        lock = te._worker_lock(self.workflow, 5)
        try:
            self.assertEqual(self.offer()[0], 409)
        finally:
            lock.close()
        running_record(self.runs, 5, "5-writer-manual")
        with recorder_alive(5, "5-writer-manual"):
            self.assertEqual(self.offer()[0], 409)
        running_record(self.runs, 5, "5-writer-elsewhere", host="another-host")
        self.assertEqual(self.offer()[0], 409)
        self.assert_nothing_changed()


class SavedFeedback(Passed):
    """A decided final review is distinct from the undecided alternative above."""
    feedback = "Reject unsupported input. Preserve existing tests. Add both boundary regressions and verify the documented behavior."

    def setUp(self):
        super().setUp()
        self.final = self.completion()[0]
        self.assertEqual(self.decide(self.final, "request_changes", note=self.feedback)[0], 200)
        self.saved = copy.deepcopy(self.ticket(5))
        self.board()  # reload keeps the decided request and starts nothing

    def prepare(self, **extra):
        return self.call("POST", "/api/tasks/5/return-for-corrections", {
            "request_id": "saved-feedback-return", "expected_revision": self.saved["board"]["revision"],
            "remaining_scope": self.feedback, **extra})

    def test_saved_feedback_uses_existing_checks_and_evidence_without_dispatch(self):
        status, result = self.prepare()
        self.assertEqual(status, 200, result)
        terms = result["approval_request"]["execution_offer"]["continuation"]
        self.assertEqual(terms["scope"], self.feedback)
        self.assertEqual(terms["validation"], self.httpd.execution_config()["validation"])
        self.assertEqual(set(terms["evidence"]), set(self.final["evidence"]))
        self.assertEqual(self.prepare()[1]["approval_request"]["id"], result["approval_request"]["id"])
        self.assertEqual(self.completion("changes_requested")[0]["decision"],
                         self.saved["approval_requests"][-1]["decision"])
        self.assert_nothing_changed()

    def test_edited_scope_reaches_new_writer_and_review_and_needs_fresh_acceptance(self):
        scope = self.feedback + " Limit edits to the affected module."
        request = self.prepare(remaining_scope=scope)[1]["approval_request"]
        self.assertEqual(self.decide(request)[0], 200)
        self.assertEqual(self.decide(request)[0], 200)
        self.assert_returned_once()
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertTrue(all(scope in c["prompt"] for c in calls))
        self.assertEqual(self.completion("changes_requested")[0]["decision"],
                         self.saved["approval_requests"][-1]["decision"])
        self.board()
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.decide(self.completion()[0])[0], 200)
        self.assertEqual(self.ticket(5)["status"], "DONE")

    def test_failed_validation_never_reaches_review_or_acceptance(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "tests").mkdir(exist_ok=True)
        self.configure({"execution": {"version": 1, "correction_ceiling": 0, "budget": {"max_minutes": 20}}})
        request = self.prepare()[1]["approval_request"]
        self.decide(request)
        invoke, calls = self.genuine()
        # The same approved suite now fails after the correction; no profile waiver.
        (self.repo / "tests/test_widget.py").write_text("import unittest\nclass Check(unittest.TestCase):\n def test_failure(self): self.fail('regression')\n")
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "review_failed")
        self.assertNotIn("reviewer", [c["role"] for c in calls])
        self.board()
        self.assertEqual(self.completion(), [])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")

    def test_failed_review_leaves_saved_decision_and_task_unaccepted(self):
        self.decide(self.prepare()[1]["approval_request"])
        invoke, _ = self.genuine(default_reply("fail"))
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "review_failed")
        self.board()
        self.assertEqual(self.completion(), [])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.completion("changes_requested")[0]["decision"],
                         self.saved["approval_requests"][-1]["decision"])

    def test_displayed_settings_and_task_revision_must_still_match(self):
        card = self.call("GET", "/api/board/5")[1]["card"]
        terms = card["correction"]
        self.assertEqual(self.prepare(expected_settings_sha="stale")[0], 409)
        self.assert_nothing_changed()
        request = self.prepare(expected_settings_sha=terms["settings_sha"])[1]["approval_request"]
        self.assertEqual(self.decide(request, expected_revision=self.saved["board"]["revision"])[0], 409)
        self.assertEqual(len(self.launches), 1)
        revision = self.ticket(5)["board"]["revision"]
        self.assertEqual(self.decide(request, expected_revision=revision)[0], 200)
        self.assertEqual(self.decide(request, expected_revision=revision)[0], 200)
        self.assert_returned_once()

    def test_inspect_poll_prepares_corrected_final_review_but_not_manual_gate(self):
        request = self.prepare()[1]["approval_request"]
        self.decide(request)
        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        card = self.call("GET", "/api/board/5")[1]["card"]
        self.assertTrue(card["correction_result"])
        self.assertEqual(card["final_review"]["state"], "pending")
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        revision = self.ticket(5)["board"]["revision"]
        self.call("GET", "/api/board/5")
        self.assertEqual(self.ticket(5)["board"]["revision"], revision)

    def test_paused_dispatch_does_not_claim_it_is_queued(self):
        request = self.prepare()[1]["approval_request"]
        from harmony import project_settings
        board = self.board_obj()
        project_settings.update(board, str(self.repo), mode="managed", paused=True,
                                expected_revision=project_settings.load(board)["revision"])
        stopped = project_settings.preference(board, self.repo)
        status, result = self.decide(request)
        self.assertEqual(status, 200, result)
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertNotIn("queued", result["kickoff"]["message"].lower())
        self.assertIn("not started", result["kickoff"]["message"])
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(task_queue.contains(self.board_obj(), 5))
        self.assertEqual(project_settings.preference(board, self.repo), stopped)

    @unittest.skipUnless(CHROME, "headless Chrome unavailable")
    def test_inspect_send_uses_full_edited_scope_and_opening_starts_nothing(self):
        for path, body in (("/api/tour", {"status": "skipped"}), ("/api/setup", {"dismissed": True})):
            self.call("POST", path, body)
        edited = self.feedback + " Preserve compatibility. " * 30 + "TAIL: verify both boundaries."
        run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=[
            {"viewport": {"width": 1440, "height": 1000}},
            {"goto": "#inspect/5"}, {"waitFor": "document.querySelector('.send-correction')"},
            {"eval": "if(document.querySelector('.correction-input').value !== " + json.dumps(self.feedback)
                     + ") throw Error('saved feedback was shortened')"},
            {"eval": "const a=document.querySelector('.correction-input'); a.value=" + json.dumps(edited)
                     + "; a.dispatchEvent(new Event('input',{bubbles:true}))"},
            {"click": ".send-correction"},
            {"waitFor": "!document.querySelector('.send-correction')"},
            {"waitFor": "document.body.innerText.includes('Correction authorized')"},
        ])
        request = next(r for r in self.ticket(5)["approval_requests"]
                       if r["action"] == "task_execute" and r["state"] == "approved")
        self.assertEqual(request["execution_offer"]["continuation"]["scope"], edited.strip())
        self.assert_returned_once()


class AlternativeBindings(Passed):
    """Pending choices preserve current authority and bind the complete proposed alternative."""

    def test_preparing_and_displaying_alternatives_preserves_both_choices(self):
        accepted = self.completion()[0]
        before = copy.deepcopy(self.ticket(5))
        request = self.ask()
        for _ in range(3):
            card = self.board()[5]
            self.assertEqual({a['id']: a['effective_state'] for a in card['approvals']
                              if a['id'] in (accepted['id'], request['id'])},
                             {accepted['id']: 'pending', request['id']: 'pending'})
            self.assertEqual(self.offer()[1]['approval_request']['id'], request['id'])
        after = self.ticket(5)
        self.assertEqual({k:v for k,v in before.items() if k not in store._UNBOUND},
                         {k:v for k,v in after.items() if k not in store._UNBOUND})
        self.assertEqual(request['binding']['execution_offer_sha'], store._digest(request['execution_offer']))
        self.assert_nothing_changed()

    def test_acceptance_first_rejects_corrections_but_replays_acceptance_without_writes(self):
        accepted = self.completion()[0]
        request = self.ask()
        self.assertEqual(self.decide(accepted)[0], 200)
        self.assertEqual(self.ticket(5)['status'], 'DONE')
        before = self.ticket(5), self.ledger(), (self.workflow / 'graphs/5.json').read_bytes()
        self.assertEqual(self.decide(request)[0], 409)
        replay = self.decide(accepted)
        self.assertEqual((replay[0], replay[1].get('already_recorded'), replay[1].get('performed')), (200, True, []))
        self.assertEqual((self.ticket(5), self.ledger(), (self.workflow / 'graphs/5.json').read_bytes()), before)
        self.assertEqual(len(self.launches), 1)

    def test_changed_proposed_terms_are_stale_without_invalidating_acceptance(self):
        accepted = self.completion()[0]
        request = self.ask()
        original = self.ticket(5)
        changes = [
            ('scope', lambda o: o['continuation'].update(scope='Different correction')),
            ('evidence', lambda o: o['continuation']['evidence'].update({'findings.txt': 'changed'})),
            ('validation', lambda o: o['continuation']['validation'].update(jsdom_path='/different/modules')),
            ('ceiling', lambda o: o.update(correction_ceiling=2)),
            ('role', lambda o: o['roles']['writer'].update(model='different-model')),
            ('budget', lambda o: o.update(budget={'max_minutes': 999})),
            ('execution_sha', lambda o: o.update(execution_sha='other')),
        ]
        for label, change in changes:
            with self.subTest(term=label):
                doc = copy.deepcopy(original)
                offered = next(r for r in doc['approval_requests'] if r['id'] == request['id'])
                change(offered['execution_offer'])
                self.write(doc)
                snapshot = self.ticket(5), self.ledger()
                self.assertEqual(self.decide(request)[0], 409)
                self.assertEqual((self.ticket(5), self.ledger()), snapshot)
                self.assertFalse(store.binding_holds(request['binding'], doc, doc['board']['revision'],
                                                     self.graph(), action='task_execute'))
                self.assertTrue(store.binding_holds(accepted['binding'], doc, doc['board']['revision'],
                                                    self.graph(), action='workflow_complete'))
                self.assertEqual(len(self.launches), 1)
        self.write(original)

    def test_supplemental_binding_cannot_downgrade_by_losing_its_hash(self):
        request = self.ask()
        original = self.ticket(5)
        for tamper in (False, True):
            with self.subTest(after_approval=False, tamper=tamper):
                doc = copy.deepcopy(original)
                offered = next(r for r in doc['approval_requests'] if r['id'] == request['id'])
                offered['binding'].pop('execution_offer_sha')
                if tamper: offered['execution_offer']['roles']['writer']['model'] = 'tampered'
                self.write(doc)
                before = self.ticket(5), self.ledger()
                self.assertEqual(self.decide(request)[0], 409)
                self.assertFalse(store.binding_holds(offered['binding'], doc, doc['board']['revision'],
                                                     self.graph(), action='task_execute'))
                self.assertEqual((self.ticket(5), self.ledger()), before)
        self.write(original)
        self.board_obj().decide(5, request_id=request['id'], action='task_execute', gate=request['gate_id'],
                                binding=request['binding_token'], decision='approve', actor='human', now=te._now(), via='cli')
        approved = self.ticket(5)
        for tamper in (False, True):
            with self.subTest(after_approval=True, tamper=tamper):
                doc = copy.deepcopy(approved)
                offered = next(r for r in doc['approval_requests'] if r['id'] == request['id'])
                offered['binding'].pop('execution_offer_sha')
                if tamper: offered['execution_offer']['roles']['writer']['model'] = 'tampered'
                self.write(doc)
                self.assertIsNone(store._approved_request(doc, request['id']))
                self.offer()
                self.assertEqual(self.ledger()['active']['workflow_id'], '5-w1')
                self.assertEqual(len(self.launches), 1)
        self.write(approved)

    def test_missing_offer_or_duplicate_bound_request_fails_closed(self):
        request = self.ask()
        original = self.ticket(5)
        for label in ('missing_offer', 'missing_request', 'duplicate_request'):
            with self.subTest(label=label):
                doc = copy.deepcopy(original)
                offered = next(r for r in doc['approval_requests'] if r['id'] == request['id'])
                if label == 'missing_offer': offered.pop('execution_offer')
                elif label == 'missing_request': doc['approval_requests'].remove(offered)
                else: doc['approval_requests'].append({**offered, 'id': 'duplicate'})
                self.assertFalse(store.binding_holds(request['binding'], doc, doc['board']['revision'],
                                                     self.graph(), action='task_execute'))
        self.assert_nothing_changed()

    def test_canonical_or_graph_changes_stale_both_alternatives(self):
        accepted = self.completion()[0]
        request = self.ask()
        original = self.ticket(5)
        changed = copy.deepcopy(original)
        changed['scope']['summary'] = 'Changed underlying scope'
        self.write(changed)
        for choice in (accepted, request): self.assertEqual(self.decide(choice)[0], 409)
        self.write(original)
        self.graph_store().transition('5', 'link', 'implement', evidence=['ev/extra.md'])
        before = self.ticket(5), self.ledger()
        for choice in (accepted, request): self.assertEqual(self.decide(choice)[0], 409)
        self.assertEqual((self.ticket(5), self.ledger()), before)
        self.assertEqual(len(self.launches), 1)

    def test_approved_offer_integrity_is_rechecked_before_activation_and_provider_start(self):
        request = self.ask()
        self.board_obj().decide(5, request_id=request['id'], action='task_execute', gate=request['gate_id'],
                                binding=request['binding_token'], decision='approve', actor='human', now=te._now(), via='cli')
        original = self.ticket(5)
        changed = copy.deepcopy(original)
        next(r for r in changed['approval_requests'] if r['id'] == request['id'])['execution_offer']['roles']['writer']['model'] = 'tampered'
        self.write(changed)
        self.assertIsNone(store._approved_request(changed, request['id']))
        self.offer()
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.ledger()['active']['workflow_id'], '5-w1')
        self.write(original)
        self.httpd.execution_dispatch = lambda *a: None
        self.assertEqual(self.offer()[1]['workflow_id'], '5-w2')
        self.assertEqual(self.ledger()['active']['state'], 'dispatch_pending')
        changed = self.ticket(5)
        next(r for r in changed['approval_requests'] if r['id'] == request['id'])['execution_offer']['roles']['writer']['model'] = 'tampered'
        self.write(changed)
        self.assertTrue(te._consent_problems(changed, self.ledger()['active']))
        # Token dispatch owns a worker; provider preflight enforces its consent.
        self.fake_dispatch(self.board_obj(), 5, '5-w2')
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id='5-w2'), 'stopped')
        self.assertEqual(calls, [])
        self.assertEqual(self.graph()['nodes'][0]['state'], 'pending')


class WrongWorkflow(WorkerFixture):
    def payload(self, revision):
        (self.repo / "findings.txt").write_text("x")
        modules = self.repo / "node_modules"
        (modules / "jsdom").mkdir(parents=True, exist_ok=True)
        (modules / "jsdom/package.json").write_text("{}")
        return dict(request_id="return-000000001", expected_revision=revision, remaining_scope="Fix", evidence=["findings.txt"],
                    validation=dict(jsdom_path=str(modules), test_suites=[dict(directory="tests", pattern="test_widget.py")]))

    def offer(self):
        return self.call("POST", "/api/tasks/5/return-for-corrections", self.payload(self.ticket(5)["board"]["revision"]))

    def test_a_failed_review_is_not_returned_as_if_it_had_passed(self):
        self.drive(default_reply("fail"), ceiling=0)
        graph = (self.workflow / "graphs/5.json").read_bytes()
        status, reply = self.offer()
        self.assertEqual(status, 409, reply)
        self.assertEqual(graph, (self.workflow / "graphs/5.json").read_bytes())

    def test_no_workflow_and_a_running_one_are_refused(self):
        self.write(todo_ticket())
        self.assertEqual(self.offer()[0], 409)
        self.start()
        self.assertEqual(self.offer()[0], 409)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")


class Approving(Passed):
    def test_only_approval_supersedes_and_the_new_workflow_needs_its_own_final_review(self):
        pending = self.completion()[0]
        request = self.ask()
        status, result = self.decide(request)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["kickoff"]["outcome"], "dispatched", result)
        self.assertEqual(result["kickoff"]["workflow_id"], "5-w2")
        self.assert_returned_once()
        doc = self.ticket(5)
        stale = next(r for r in doc["approval_requests"] if r["id"] == pending["id"])
        self.assertEqual((stale["state"], stale["decision"]["by_request"]), ("superseded", request["id"]))
        self.assertEqual(doc["authorization"]["granted"], True)
        self.assertNotIn("workflow_complete", doc.get("approvals") or {})
        self.assertEqual(self.ledger()["history"][0]["returned_for_corrections"]["passed_review"]["node"], "review-1")
        self.assertEqual(self.decide(pending)[0], 409)  # the obsolete offer cannot accept anything now
        # A repeat of its own decision is the store's idempotent replay: recorded once, nothing performed again.
        replayed = self.decide(request)
        self.assertEqual(replayed[0], 200, replayed[1])
        self.assertEqual((replayed[1].get("already_recorded"), replayed[1].get("performed")), (True, []), replayed[1])
        self.assertTrue(replayed[1]["kickoff"]["replayed"])
        self.assertFalse(replayed[1]["kickoff"]["dispatch"])
        self.assertEqual(len(self.launches), 2)
        self.assertEqual([wf for _, wf, _ in self.launches].count("5-w2"), 1)
        # Corrections, validation and an independent review, under exactly what the human approved.
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        self.assertEqual([c["role"] for c in calls], ["writer", "reviewer"])
        self.assertIn(self.payload["remaining_scope"], calls[0]["prompt"])
        self.assertIn("findings.txt", calls[0]["prompt"])
        self.assertIn("HARMONY_JSDOM_PATH", calls[1]["environment"])
        # The new PASS is not an acceptance: only a new human decision completes the task.
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.board()
        offers = self.completion()
        self.assertEqual(len(offers), 1)
        self.assertNotEqual(offers[0]["id"], pending["id"])
        self.assertNotEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.decide(offers[0])[0], 200)
        self.board()
        self.assertEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())

    def test_a_failed_correction_review_stops_with_no_further_corrections(self):
        self.decide(self.ask())
        invoke, calls = self.genuine(default_reply("fail"))
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "review_failed")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.ticket(5)["blocker"]["workflow_id"], "5-w2")

    def test_a_second_pass_can_be_returned_again(self):
        self.decide(self.ask())
        invoke, _ = self.genuine()
        self.assertEqual(self.work(invoke, workflow_id="5-w2"), "awaiting_gate")
        again = dict(request_id="return-000000002", expected_revision=self.ticket(5)["board"]["revision"])
        request = self.offer(**again)[1]["approval_request"]
        self.assertEqual(self.decide(request)[1]["kickoff"]["workflow_id"], "5-w3")
        self.assertEqual([r["outcome"] for r in self.ledger()["history"]], ["superseded", "superseded"])
        self.assertTrue((self.workflow / "executions/5/5-w2.graph.json").exists())
        self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())

    def test_unattended_retries_are_not_refilled(self):
        ledger = self.ledger()
        ledger["active"]["recovery"] = {"validation_retries": 1, "recovery_retries": 2, "events": []}
        te.Ledger(self.workflow, 5).write(ledger)
        self.decide(self.ask())
        self.assertEqual(self.ledger()["active"]["recovery"],
                         {"validation_retries": 1, "recovery_retries": 2, "events": []})

    def test_defer_and_request_changes_keep_everything(self):
        for decision, extra, request_id in (("defer", {}, "return-000000001"),
                                            ("request_changes", {"note": "Narrow it"}, "return-000000002")):
            revision = self.ticket(5)["board"]["revision"]
            request = self.offer(request_id=request_id, expected_revision=revision)[1]["approval_request"]
            status, result = self.decide(request, decision, **extra)
            self.assertEqual(status, 200, result)
            self.assertFalse(result["kickoff"]["dispatch"])
            self.assertIsNone(self.ledger()["pending_intent"])
            self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
            self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
            self.assertEqual(self.ledger()["history"], [])
            self.assertEqual(len(self.launches), 1)
            self.assertFalse((self.workflow / "executions/5/5-w1.graph.json").exists())
            self.assertEqual(self.ticket(5)["authorization"]["granted"], True)
        # The final review can still be accepted, with no stored text left over from the offer.
        card = self.board()[5]
        self.assertEqual(card["final_review"]["state"], "pending")
        offer = self.completion()[-1]
        self.assertEqual(self.decide(offer)[0], 200)
        self.board()
        self.assertEqual(self.ticket(5)["status"], "DONE")

    def test_accepting_the_result_makes_the_return_offer_undecidable(self):
        request = self.ask()
        accepted = self.completion()[-1]
        self.assertEqual(self.decide(accepted)[0], 200)
        self.board()
        self.assertEqual(self.ticket(5)["status"], "DONE")
        self.assertEqual(self.decide(request)[0], 409)
        self.assertEqual(len(self.launches), 1)
        self.assertFalse((self.workflow / "executions/5/5-w1.graph.json").exists())
        self.assertEqual(self.offer(request_id="return-000000002", expected_revision=self.ticket(5)["board"]["revision"])[0], 409)

    def test_changed_evidence_settings_or_definition_after_the_offer_cannot_start(self):
        request = self.ask()
        (self.repo / "findings.txt").write_text("changed")
        result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertIn("evidence changed", result["kickoff"]["message"])
        self.assert_nothing_changed()

    def test_changed_model_cannot_start(self):
        request = self.ask()
        self.configure({"execution": {"version": 1, "correction_ceiling": 2, "roles": {"writer": {"model": "other-model"}}}})
        result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assert_nothing_changed()

    def test_changed_graph_after_the_offer_cannot_be_approved(self):
        request = self.ask()
        graph = json.loads(self.old_graph)
        graph["updated_at"] = "2030-01-01T00:00:00+00:00"
        (self.workflow / "graphs/5.json").write_text(json.dumps(graph))
        self.assertEqual(self.decide(request)[0], 409)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
        self.assertEqual(len(self.launches), 1)

    def test_live_run_and_worker_lock_at_approval_refuse_and_a_repeat_then_finishes_once(self):
        request = self.ask()
        lock = te._worker_lock(self.workflow, 5)
        try:
            result = self.decide(request)[1]
        finally:
            lock.close()
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assert_nothing_changed()
        running_record(self.runs, 5, "5-writer-manual")
        with recorder_alive(5, "5-writer-manual"):
            self.assertEqual(self.offer()[0], 409)
        self.assert_nothing_changed()
        (self.runs / "5-writer-manual.json").unlink()
        status, reply = self.offer()
        self.assertEqual((status, reply["workflow_id"]), (200, "5-w2"), reply)
        self.assert_returned_once()


class Admission(Passed):
    """The checkout takes one writer: a return obeys the same rule a queued start does."""

    def other_task_running(self):
        self.write(todo_ticket(6))
        self.assertEqual(self.start(6, request_id="start-task6-0001")[1]["outcome"], "dispatched")
        self.other_lock = self.locks.pop()  # a claimed workflow with proven worker ownership holds the slot

    def test_another_tasks_claim_holds_it_and_a_repeat_starts_it_once_free(self):
        request = self.ask()
        self.other_task_running()
        launches = len(self.launches)
        result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertIn("Task #6", "; ".join(result["kickoff"]["problems"]))
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
        self.assertEqual(self.old_graph, (self.workflow / "graphs/5.json").read_bytes())
        waiting = self.offer()[1]
        self.assertFalse(waiting['dispatch'])
        self.assertIn('waiting in the execution queue', '; '.join(waiting['problems']))
        self.assertEqual(len(self.launches), launches)
        self.other_lock.close()
        other = self.ledger(6)
        te._finish(other, "failed", "fixture end", te._now())
        te.Ledger(self.workflow, 6).write(other)
        # This approved return is now queued; explicit advancement hands over
        # the checkout under its retained consent before a request replay.
        advanced = task_queue.advance(self.board_obj(), self.httpd.execution_config(), live=[], actor='test',
                                      now=te._now(), dispatch=self.fake_dispatch, probe=te.PROBE, runs_dir=self.runs, deliver=False)
        self.assertEqual(advanced['dispatched'], [(5, '5-w2')])
        self.assertEqual(self.offer()[1]["workflow_id"], "5-w2")
        self.assertEqual(len(self.launches), launches + 1)
        self.assertEqual(self.offer()[1]["replayed"], True)
        self.assertEqual(len(self.launches), launches + 1)

    def test_another_tasks_live_run_holds_it(self):
        request = self.ask()
        running_record(self.runs, 6, "6-writer-manual")
        with recorder_alive(6, "6-writer-manual"):
            result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertIn("6-writer-manual", "; ".join(result["kickoff"]["problems"]))
        self.assertEqual(len(self.launches), 1)

    def test_the_checkouts_branch_rule_holds_it(self):
        request = self.ask()
        with mock.patch.object(task_branches, "start_problem", lambda *a: "the checkout is mid-rebase"), \
             mock.patch.object(task_branches, "queue_gate", lambda *a, **kw: {"problem": "the checkout is mid-rebase", "owner": None}):
            result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertIn("mid-rebase", "; ".join(result["kickoff"]["problems"]))
        self.assertEqual(len(self.launches), 1)

    def test_the_queue_still_judging_the_workflow_holds_it(self):
        request = self.ask()
        qstore = task_queue.QueueStore(self.workflow)
        with qstore.locked():
            doc = qstore.load()
            doc["current"] = {"task_id": 5, "workflow_id": "5-w1", "state": "dispatched"}
            qstore.write(doc)
        result = self.decide(request)[1]
        self.assertFalse(result["kickoff"]["dispatch"])
        self.assertIn("handed over", "; ".join(result["kickoff"]["problems"]))
        with qstore.locked():
            doc = qstore.load()
            doc["current"] = None
            doc["entries"] = [{"task_id": 5}]
            qstore.write(doc)
        held = self.offer()[1]
        self.assertFalse(held['dispatch'])
        self.assertIn("waiting in the execution queue", "; ".join(held['problems']))
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
        with qstore.locked():
            doc = qstore.load()
            doc["entries"] = []
            qstore.write(doc)
        self.assertEqual(self.offer()[1]["workflow_id"], "5-w2")

    def test_while_returned_the_queue_does_not_start_another_task(self):
        self.decide(self.ask())
        self.write(todo_ticket(6))
        task_queue.enqueue(self.board_obj(), self.httpd.execution_config(), 6,
                           expected_revision=self.ticket(6)["board"]["revision"], actor="human", now=te._now())
        launches = len(self.launches)
        self.call("POST", "/api/queue/advance", {"expected_revision": task_queue.QueueStore(self.workflow).load()["revision"]})
        self.assertEqual(len(self.launches), launches)
        self.assertEqual(self.ledger(6).get("active"), None)


class Interrupted(Passed):
    """Approval, restart and every activation step: a retry finishes what is left and repeats nothing."""

    def approved_by_another_path(self):
        request = self.ask()
        self.board_obj().decide(5, request_id=request["id"], action="task_execute", gate=request["gate_id"],
                                binding=request["binding_token"], decision="approve", actor="human", now=te._now(), via="cli")
        return request

    def test_a_cli_decision_only_grants_and_a_repeat_after_restart_activates_once(self):
        self.approved_by_another_path()
        self.assert_nothing_changed()
        status, reply = self.offer()  # a new server would see exactly these records
        self.assertEqual((status, reply["workflow_id"]), (200, "5-w2"), reply)
        self.assert_returned_once()
        self.assertTrue(self.offer()[1]["replayed"])
        self.assert_returned_once()

    def test_a_claim_lost_before_its_dispatch_is_resumed_by_its_own_retry_only(self):
        request = self.ask()
        self.httpd.execution_dispatch = lambda *a: None  # the server died before dispatching
        self.assertEqual(self.decide(request)[1]["kickoff"]["workflow_id"], "5-w2")
        self.assertEqual(self.ledger()["active"]["state"], "dispatch_pending")
        self.assertEqual(len(self.launches), 1)
        self.httpd.execution_dispatch = self.fake_dispatch
        self.board()
        self.assertEqual(len(self.launches), 1)  # a poll starts nothing
        reply = self.offer()[1]
        self.assertTrue(reply["dispatch"])
        self.assert_returned_once()
        self.assertFalse(self.offer()[1]["dispatch"])
        self.assert_returned_once()

    def test_each_interrupted_step_is_finished_by_the_retry(self):
        board_module = te.store
        real_replace, real_write, real_graph = board_module._replace_atomically, te.Ledger.write, te.task_graph.GraphStore.write
        cases = {
            "journal": ("ledger", 1),
            "graph": ("graph", 1),
            "ticket": ("ticket", 1),
            "claim": ("ledger", 2),
        }
        for label, (where, nth) in cases.items():
            with self.subTest(label):
                self.reset_to_passed()
                self.approved_by_another_path()
                seen = {"n": 0}

                def fail(original):
                    def wrapped(*args, **kwargs):
                        seen["n"] += 1
                        if seen["n"] == nth:
                            raise OSError(f"simulated {label} interruption")
                        return original(*args, **kwargs)
                    return wrapped
                target = {"ledger": (te.Ledger, "write", real_write),
                          "graph": (te.task_graph.GraphStore, "write", real_graph),
                          "ticket": (board_module, "_replace_atomically", real_replace)}[where]
                launches = len(self.launches)
                with mock.patch.object(target[0], target[1], fail(target[2])):
                    self.assertEqual(self.offer()[0], 409, label)
                self.assertEqual(len(self.launches), launches)
                self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
                status, reply = self.offer()
                self.assertEqual((status, reply.get("workflow_id")), (200, "5-w2"), (label, reply))
                self.assertEqual(len(self.launches), launches + 1)
                ledger = self.ledger()
                self.assertEqual([r["outcome"] for r in ledger["history"]], ["superseded"])
                self.assertEqual(ledger["sequence"], 2)
                self.assertEqual(self.old_graph, (self.workflow / "executions/5/5-w1.graph.json").read_bytes())
                entries = [e for e in self.ticket(5)["history"]
                           if e.get("action") == "kickoff" and e.get("outcome") == "return_for_corrections"]
                self.assertEqual(len(entries), 1)
                self.assertEqual(self.completion(), [])
                self.assertFalse(self.offer()[1]["dispatch"])

    def reset_to_passed(self):
        """The records exactly as they were at the PASS, for one more independent interruption."""
        self.worker_exits()
        doc = self.saved_ticket
        self.write(copy.deepcopy(doc))
        (self.workflow / "graphs/5.json").write_bytes(self.old_graph)
        archive = self.workflow / "executions/5/5-w1.graph.json"
        archive.unlink(missing_ok=True)
        te.Ledger(self.workflow, 5).write(copy.deepcopy(self.old_ledger))

    def setUp(self):
        super().setUp()
        self.saved_ticket = copy.deepcopy(self.ticket(5))

    def test_a_cancelled_task_cannot_finish_an_interrupted_activation(self):
        self.approved_by_another_path()
        with mock.patch.object(te.task_graph.GraphStore, "write", side_effect=OSError("simulated")):
            self.assertEqual(self.offer()[0], 409)
        doc = self.ticket(5)
        self.write({**doc, "status": "CANCELLED"})
        self.assertEqual(self.offer()[0], 409)
        self.assertEqual(self.ledger()["active"]["workflow_id"], "5-w1")
        self.assertEqual(len(self.launches), 1)

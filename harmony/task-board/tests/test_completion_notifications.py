"""#105: real store/queue handlers and real Chrome interactions; providers simulated."""
import copy
import json
import unittest
from pathlib import Path
from unittest import mock

from test_task_lifecycle import LifecycleFixture, graph_ticket, store
from test_task_kickoff import todo_ticket, te, task_queue
from test_companion_ui import CHROME, run_browser, phase_card, phase_board, execution, server
from test_unattended_queue import Simulated


class CompletedAppUrl(unittest.TestCase):
    """Completion UI must not mistake task descriptions or unrelated links for a local product."""

    def test_only_current_completed_workflow_with_verified_loopback_delivery_has_link(self):
        card = {"id": 2, "status": "DONE", "completion": {"verified": True},
                "closure": {"cycle": {"graph_created_at": "cycle-2"}}}
        completed = {"workflow_id": "2-w1", "outcome": "completed", "graph_created_at": "cycle-2",
                     "settings": {"delivery": {"url": "http://127.0.0.1:8767", "page": "/"}}}
        ledger = {"history": [completed]}
        proof = {"state": "verified", "url": "http://127.0.0.1:8767"}
        with mock.patch.object(server.task_evidence, "served_proof", return_value=(proof, "verified")) as read:
            self.assertEqual(server.completed_app_url(None, card, ledger), "http://127.0.0.1:8767/")
            read.assert_called_once()
            self.assertIsNone(server.completed_app_url(None, {**card, "status": "REVIEW"}, ledger))
            self.assertIsNone(server.completed_app_url(None, {**card, "completion": {"verified": False}}, ledger))
            self.assertIsNone(server.completed_app_url(None, {**card,
                "closure": {"cycle": {"graph_created_at": "another-cycle"}}}, ledger))
            self.assertIsNone(server.completed_app_url(None, card, {"history": []}))

        with mock.patch.object(server.task_evidence, "served_proof", return_value=(None, "not served")):
            self.assertIsNone(server.completed_app_url(None, card, ledger))
        with mock.patch.object(server.task_evidence, "served_proof", return_value=(proof, "verified")):
            foreign = {**completed, "settings": {"delivery": {"url": "http://example.com:8767", "page": "/"}}}
            self.assertIsNone(server.completed_app_url(None, card, {"history": [foreign]}))
            mismatched = {**completed, "settings": {"delivery": {"url": "http://localhost:8767", "page": "/"}}}
            self.assertIsNone(server.completed_app_url(None, card, {"history": [mismatched]}))
            escape = {**completed, "settings": {"delivery": {"url": "http://127.0.0.1:8767", "page": "//example.com/"}}}
            self.assertIsNone(server.completed_app_url(None, card, {"history": [escape]}))


class CompletionPolicy(LifecycleFixture):
    def ready(self, **extra):
        self.write(graph_ticket(20, authorization={'granted': True}, **extra))
        self.run_graph(20, finish_release=False)

    def test_default_completion_restart_and_reopen_preserve_history_without_fabricated_approval(self):
        self.ready()
        b = store.Board(self.workflow, self.repo)
        self.assertTrue(b._complete_verified_local(20))  # crash boundary: graph written, ticket still open
        self.assertNotEqual(self.ticket(20)['status'], 'DONE')
        restarted = store.Board(self.workflow, self.repo)
        self.assertTrue(restarted.sync_completion(20))
        c = restarted.card(20)
        self.assertTrue(c['completion']['verified'])
        self.assertNotIn('release_granted', self.ticket(20)['authorization'])
        self.assertFalse(self.ticket(20).get('approval_requests'))
        self.assertFalse(restarted.sync_completion(20))
        revision = c['board']['revision']
        status, result = self.call('POST', '/api/tasks/20/reopen', {'expected_revision': revision})
        self.assertEqual(status, 200, result)
        self.assertIsNone(restarted.card(20)['completion'])
        self.assertFalse(restarted.sync_completion(20))
        self.assertEqual(len([h for h in self.ticket(20)['history'] if h['action'] == 'auto_close']), 1)

    def test_explicit_and_legacy_acceptance_remain_human(self):
        self.ready(release_required=True)
        b = store.Board(self.workflow, self.repo)
        for change in ({'release_required': True}, {'release_required': False, 'authorization': {'granted': True, 'release_granted': False}},
                       {'release_required': False, 'scope': {'summary': 'Final human acceptance required before closeout'}},
                       {'release_required': False, 'scope': {'summary': 'Human acceptance required before closeout'}},
                       {'release_required': False, 'scope': {'summary': 'Build widget', 'in_scope': ['Final human acceptance required before closeout']}},
                       {'release_required': False, 'approval_requests': [{'action': 'workflow_complete', 'state': 'deferred'}]}):
            with self.subTest(change=change):
                ticket = graph_ticket(20, authorization={'granted': True})
                ticket.update(change)
                self.write(ticket)
                self.assertTrue(store.human_acceptance_required(ticket))
                self.assertFalse(b.sync_completion(20))
                self.assertNotEqual(self.ticket(20)['status'], 'DONE')

    def test_explicit_acceptance_uses_existing_human_decision_handler(self):
        self.ready(release_required=True)
        card = self.board()[20]
        request = next(a for a in card['approvals'] if a['action'] == 'workflow_complete' and a['effective_state'] == 'pending')
        status, result = self.call('POST', '/api/tasks/20/approval/decide', {
            'request_id': request['id'], 'action': 'workflow_complete', 'gate_id': request['gate_id'],
            'binding': request['binding_token'], 'decision': 'approve'})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['card']['status'], 'DONE')
        self.assertTrue(self.ticket(20)['authorization']['release_granted'])

    def test_unmet_gates_failed_review_and_uncertain_worker_never_complete(self):
        self.ready()
        b = store.Board(self.workflow, self.repo)
        for change in ({'blocker': 'Need credentials'}, {'authorization': {'granted': False}},
                       {'gates': {'tests': 'failed'}}, {'required_approvals': ['security']},
                       {'testing_required': True}):
            with self.subTest(change=change):
                t = graph_ticket(20, authorization={'granted': True}); t.update(change); self.write(t)
                self.assertFalse(b.sync_completion(20))
        self.write(graph_ticket(20, authorization={'granted': True}))
        with mock.patch.object(te, '_worker_gone', return_value=False):
            self.assertFalse(b.sync_completion(20))
        self.write(graph_ticket(21, authorization={'granted': True}))
        self.run_graph(21, review='fail')
        self.assertFalse(b.sync_completion(21))


class CompletionQueue(Simulated):
    def setUp(self):
        super().setUp()
        from test_stop_orchestration import legacy_controls
        legacy_controls(self.board_obj())  # these cases explicitly cover legacy queue pause

    def test_corrupt_or_missing_recorder_proof_blocks_completion(self):
        self.write(todo_ticket(5, release_required=False)); self.add(5)
        self.assertEqual(self.run_to_end(5), 'awaiting_gate')
        reviewer = next(a for a in self.ledger()['active']['attempts'] if a['role'] == 'reviewer')
        record = self.runs / (reviewer['run_id'] + '.json')
        saved = record.read_bytes()
        record.write_text('{invalid')
        self.assertFalse(self.board_obj().sync_completion(5))
        record.unlink()
        self.assertFalse(self.board_obj().sync_completion(5))
        record.write_bytes(saved)
        self.assertTrue(self.board_obj().sync_completion(5))

    def test_crash_after_local_gate_rechecks_freshness_before_ticket_close(self):
        self.write(todo_ticket(5, release_required=False)); self.add(5)
        self.assertEqual(self.run_to_end(5), 'awaiting_gate')
        self.assertTrue(self.board_obj()._complete_verified_local(5))
        self.tree = 'changed-after-local-gate'
        self.assertFalse(self.board_obj().sync_completion(5))
        self.assertNotEqual(self.ticket(5)['status'], 'DONE')
        self.tree = 'tree-1'
        self.assertTrue(self.board_obj().sync_completion(5))

    def test_worker_exit_settles_manual_start_even_with_queue_paused(self):
        from harmony import task_execution_runner as runner
        self.write(todo_ticket(5, release_required=False))
        self.start(5)
        self.assertEqual(self.run_to_end(5), 'awaiting_gate')
        qs = task_queue.QueueStore(self.workflow); q = qs.load()
        task_queue.set_operator_pause(self.board_obj(), paused=True, expected_revision=q['revision'], actor='human', now=te._now())
        with mock.patch.object(te, 'load_config', return_value=self.httpd.execution_config()), \
             mock.patch.object(te, 'spawn_worker', side_effect=AssertionError('No worker may launch while paused')):
            runner.advance_queue(self.board_obj(), self.runs, exited=(5, '5-w1'))
        self.assertEqual(self.ticket(5)['status'], 'DONE')
        self.assertTrue(qs.load()['operator_pause'])

    def test_default_completion_and_pause_guard_successor_without_acknowledgement(self):
        self.write(todo_ticket(5, release_required=False))
        self.write(todo_ticket(6, release_required=False))
        self.add(5); self.add(6)
        self.assertEqual(self.run_to_end(5), 'awaiting_gate')
        qstore = task_queue.QueueStore(self.workflow); q = qstore.load()
        task_queue.set_operator_pause(self.board_obj(), paused=True, expected_revision=q['revision'], actor='human', now=te._now())
        self.assertEqual(self.chain()['dispatched'], [])
        self.assertEqual(self.board()[5]['status'], 'DONE')
        self.assertEqual(self.launched(6), [])
        q = qstore.load()
        task_queue.set_operator_pause(self.board_obj(), paused=False, expected_revision=q['revision'], actor='human', now=te._now())
        self.assertEqual(self.chain()['dispatched'], [(6, '6-w1')])
        self.chain()
        self.assertEqual(self.launched(6), ['6-w1'])

    def test_failed_validation_cannot_auto_complete(self):
        self.write(todo_ticket(5, release_required=False))
        self.add(5)
        self.assertEqual(self.run_to_end(5), 'awaiting_gate')
        with te.Ledger(self.workflow, 5).locked():
            ls = te.Ledger(self.workflow, 5); l = ls.load()
            for r in l['validation_evidence'].values(): r['state'] = 'failed'
            ls.write(l)
        self.assertNotEqual(self.board()[5]['status'], 'DONE')
        self.assertFalse(any(a['action'] == 'workflow_complete' for a in self.board()[5]['approvals']))

    def test_missing_stale_validation_and_uncertain_execution_remain_open(self):
        self.write(todo_ticket(5, release_required=False))
        self.add(5)
        self.assertEqual(self.run_to_end(5), 'awaiting_gate')
        ls = te.Ledger(self.workflow, 5)
        original = copy.deepcopy(ls.load())
        with ls.locked():
            missing = copy.deepcopy(original); missing['validation_evidence'] = {}; ls.write(missing)
        self.assertNotEqual(self.board()[5]['status'], 'DONE')
        with ls.locked(): ls.write(original)
        self.tree = 'changed-after-review'
        self.assertNotEqual(self.board()[5]['status'], 'DONE')
        self.tree = 'tree-1'
        with ls.locked():
            uncertain = copy.deepcopy(original); uncertain['active']['state'] = 'recovery_required'; ls.write(uncertain)
        self.assertNotEqual(self.board()[5]['status'], 'DONE')


@unittest.skipUnless(CHROME, 'actual Chrome is required for completion interaction proof')
class CompletionBrowser(unittest.TestCase):
    def test_verified_local_app_link_in_popup_recent_results_and_inspect(self):
        static = Path(__file__).parents[1] / "static"
        files = {"/" + p.name: p.read_text() for p in static.iterdir()
                 if p.suffix in (".html", ".js", ".css", ".json")}
        completed = execution("stopped", "105-w1")
        completed.update(state="completed", label="Completed", active=False)
        app = phase_card(105, "Done", status="DONE", run=completed)
        app.update(title="Calculator", details="Build a calculator",
            closure={"at": "2026-11-06T13:00:00Z", "cycle": {"graph_created_at": "app"}},
            completion={"verified": True, "label": "Verified complete", "kind": "automatic"},
            app_url="http://127.0.0.1:8767/")
        no_app = phase_card(104, "Done", status="DONE", run=completed)
        no_app.update(title="Internal refactor", details="Change code without a served app",
            closure={"at": "2026-11-06T12:00:00Z", "cycle": {"graph_created_at": "no-app"}},
            completion={"verified": True, "label": "Verified complete", "kind": "automatic"},
            app_url="http://example.com/not-an-app")  # never open arbitrary links from card payloads
        responses = {"/api/board": phase_board([app, no_app]),
                     "/api/quota": {"body": {"ok": True, "providers": {}}},
                     "/api/observability": {"body": {"ok": True, "available": True, "tasks": []}}}
        responses["/api/board"]["body"]["workflow_dir"] = "fixture-app-links"
        steps = [{"viewport": {"width": 390, "height": 844}}, {"goto": ""},
                 {"click": "#tab-kanban"}, {"waitFor": "cards.length === 2"},
                 {"eval": "Date.now=()=>Date.parse('2026-11-06T14:00:00Z'); "
                          "renderCompletionResults({cards:cards,workflow_dir:'fixture-app-links'});"},
                 {"waitFor": "!document.getElementById('completion-popup').hidden"},
                 {"eval": """(() => {
                     const link = document.getElementById('completion-popup-app');
                     if(link.hidden || link.href !== 'http://127.0.0.1:8767/' ||
                        link.target !== '_blank' || !link.textContent.includes('127.0.0.1:8767'))
                       throw Error('verified app URL missing from popup');
                     const one = document.querySelector('#recent-completions-list [data-task="105"]');
                     const other = document.querySelector('#recent-completions-list [data-task="104"]');
                     if(!one.querySelector('.completed-app-link') || other.querySelector('.completed-app-link'))
                       throw Error('recent results show an unverified or missing app');
                     const app = cards.find(c => c.id === 105);
                     const otherCard = cards.find(c => c.id === 104);
                     const good = reportSummary({completion:app.completion,runs:[]},null,app,null);
                     if(!good.querySelector('.completed-app-link')) throw Error('app missing in Inspect summary');
                     const bad = reportSummary({completion:otherCard.completion,runs:[]},null,otherCard,null);
                     if(bad.querySelector('.completed-app-link')) throw Error('Inspect linked an external app');
                     if(document.documentElement.scrollWidth>390) throw Error('app link caused mobile overflow');
                 })()"""},
                 {"click": "#completion-popup-dismiss"},
                 {"waitFor": "!document.getElementById('completion-popup').hidden || "
                             "document.getElementById('completion-popup-text').textContent.includes('#104')"},
                 {"eval": "if(!document.getElementById('completion-popup-app').hidden) "
                          "throw Error('old app link leaked into non-app completion')"}]
        result = run_browser(self, static=files, responses=responses, steps=steps)
        self.assertEqual(result["errors"], [])

    def test_desktop_narrow_dismiss_restart_expiry_and_recomplete(self):
        static = Path(__file__).parents[1] / 'static'
        files = {'/' + p.name: p.read_text() for p in static.iterdir() if p.suffix in ('.html', '.js', '.css', '.json')}
        completed = execution('stopped', '105-w1')
        completed.update(state='completed', label='Completed', active=False)
        card = phase_card(105, 'Done', status='DONE', run=completed)
        card.update(title='Completion fixture', details='Show verified results',
            closure={'at': '2026-11-06T12:00:00Z', 'cycle': {'graph_created_at': 'first'}},
            completion={'verified': True, 'label': 'Verified complete', 'kind': 'automatic'})
        responses = {'/api/board': phase_board([card]), '/api/quota': {'body': {'ok': True, 'providers': {}}},
            '/api/observability': {'body': {'ok': True, 'available': True, 'tasks': []}},
            }
        responses['/api/board']['body']['workflow_dir'] = 'fixture'
        evidence = Path(__file__).resolve().parents[3] / '.workflow/evidence/task-105/browser'
        # The test clock is explicitly controlled; the browser still performs native clicks and reload.
        steps = [{'viewport': {'width': 1280, 'height': 800}}, {'goto': ''},
            {'click': '#tab-kanban'}, {'waitFor': 'cards.length === 1'},
            {'eval': "Date.now = () => Date.parse('2026-11-06T13:00:00Z'); renderCompletionResults({cards: cards, workflow_dir: 'fixture'});"},
            {'waitFor': "!document.getElementById('completion-popup').hidden"},
            {'eval': "if(document.querySelectorAll('[data-id=\"105\"] .flags .tag').length !== 1) throw Error('duplicate completion badge');"},
            {'screenshot': str(evidence / 'notification-desktop.png')},
            {'click': '#completion-popup-dismiss'},
            {'eval': "if(!document.getElementById('completion-popup').hidden) throw Error('dismiss failed'); window.savedSeen = localStorage.getItem('harmony.completions.v1:fixture');"},
            {'viewport': {'width': 390, 'height': 844}},
            {'eval': "renderCompletionResults(); if(!document.getElementById('completion-popup').hidden) throw Error('duplicate event'); if(document.documentElement.scrollWidth>390) throw Error('narrow overflow');"},
            {'eval': "location.reload()"},
            {'waitFor': "document.readyState === 'complete' && typeof renderCompletionResults === 'function' && cards.length === 1"},
            {'eval': "Date.now=()=>Date.parse('2026-11-06T13:00:00Z'); renderCompletionResults({cards: cards, workflow_dir:'fixture'}); if(!document.getElementById('completion-popup').hidden) throw Error('restart repeated notification');"},
            {'eval': "cards[0].status='BACKLOG'; cards[0].board.stage='Next'; cards[0].completion=null; render(); renderCompletionResults(); if(!document.getElementById('recent-completions').hidden) throw Error('reopened result retained'); if(document.querySelector('[data-id=\"105\"] .flags').textContent.includes('completed')) throw Error('stale badge');"},
            {'eval': "cards[0].status='DONE'; cards[0].board.stage='Done'; cards[0].completion={verified:true,label:'Verified complete',kind:'automatic'}; cards[0].closure={at:'2026-11-06T13:00:00Z',cycle:{graph_created_at:'second'}}; renderCompletionResults();"},
            {'waitFor': "!document.getElementById('completion-popup').hidden"},
            {'screenshot': str(evidence / 'notification-recompleted-narrow.png')},
            {'click': '#completion-popup-dismiss'},
            {'eval': "Date.now=()=>Date.parse('2026-11-07T13:00:00Z'); renderCompletionResults(); if(!document.getElementById('recent-completions').hidden) throw Error('24 hour expiry failed'); if(cards[0].status!=='DONE') throw Error('expiry changed outcome');"}]
        result = run_browser(self, static=files, responses=responses, steps=steps)
        self.assertEqual(result['errors'], [])


@unittest.skipUnless(CHROME, 'actual Chrome is required for connected completion proof')
class CompletionApplication(LifecycleFixture):
    def test_desktop_narrow_default_and_explicit_acceptance_through_real_handlers(self):
        for path, body in (('/api/tour', {'status': 'skipped'}), ('/api/setup', {'dismissed': True})):
            self.assertEqual(self.call('POST', path, body)[0], 200)
        self.write(graph_ticket(20, authorization={'granted': True}))
        self.run_graph(20, finish_release=False)
        self.write(graph_ticket(21, authorization={'granted': True}, release_required=True))
        self.run_graph(21, finish_release=False)
        evidence = Path(__file__).resolve().parents[3] / '.workflow/evidence/task-105/browser'
        steps = [{'viewport': {'width': 1280, 'height': 800}}, {'goto': ''},
            {'waitFor': "document.querySelector('#recent-completions-list [data-task=\"20\"]')"},
            {'click': '#completion-popup-dismiss'}, {'click': '#tab-kanban'},
            {'waitFor': "document.querySelector('.card[data-id=\"21\"] .inspect')"},
            {'eval': "if(cards.find(c=>c.id===20).status!=='DONE' || cards.find(c=>c.id===21).status==='DONE') throw Error('completion policy mismatch');"},
            {'click': '.card[data-id="21"] .inspect'},
            {'waitFor': "document.querySelector('#inspect .approval[data-action=\"workflow_complete\"][data-state=\"pending\"] [data-decision=\"approve\"]')"},
            {'screenshot': str(evidence / 'explicit-acceptance-desktop.png')},
            {'click': '#inspect .approval[data-action="workflow_complete"][data-state="pending"] [data-decision="approve"]'},
            {'waitFor': "document.querySelector('#inspect-body').textContent.includes('Verified complete')"},
            {'viewport': {'width': 390, 'height': 844}},
            {'eval': "loadObservability()"},
            {'waitFor': "document.querySelector('#recent-completions-list [data-task=\"21\"]')"},
            {'waitFor': "!document.getElementById('completion-popup').hidden"},
            {'screenshot': str(evidence / 'completed-narrow.png')},
            {'click': '#completion-popup-dismiss'},
            {'eval': "if(document.documentElement.scrollWidth>390) throw Error('narrow overflow');"}]
        out = run_browser(self, origin=f'http://127.0.0.1:{self.port}', steps=steps)
        self.assertEqual(out['errors'], [])
        self.assertEqual(self.ticket(20)['status'], 'DONE')
        self.assertFalse(self.ticket(20).get('approval_requests'))
        self.assertEqual(self.ticket(21)['status'], 'DONE')
        self.assertEqual(self.ticket(21)['approvals']['workflow_complete']['decision'], 'approved')

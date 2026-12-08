"""Replay the #212 correction-stop conditions with synthetic task data and simulated providers."""
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipUnless

from test_chat_execution import ChatFixture
from test_companion_ui import CHROME, run_browser
from test_task_kickoff import claude_events, codex_events, todo_ticket, verdict
from harmony import task_execution as te, task_queue


class KanbanProviderTime(ChatFixture):
    @skipUnless(CHROME, 'requires Chrome and Node')
    def test_212_continue_retains_work_and_supplies_90_minutes_to_correction(self):
        case = json.loads((Path(__file__).parent / 'fixtures/212-provider-time.json').read_text())
        self.configure({'execution': {'version': 1, 'budget': {'max_minutes': 35},
                                     'correction_ceiling': 3,
                                     'unattended': {'validation_retries': 2, 'recovery_retries': 2}}})
        self.write(todo_ticket(212, granted=False, title=case['title'], scope={'summary': case['scope']}))
        (self.repo / 'tests').mkdir(exist_ok=True)
        (self.repo / 'tests/test_widget.py').write_text('import unittest\nclass Check(unittest.TestCase):\n def test_ok(self): pass\n')
        offer = self.offer(212)
        self.assertTrue((offer.get("terms") or {}).get("execution_sha"), offer)
        self.decide(offer)
        partial = self.repo / 'partial-edit.txt'

        def stopped_reply(n, spec):
            if spec['role'] == 'reviewer':
                return codex_events(verdict('fail')), 0
            if spec['role'] == 'correction':
                partial.write_text(case['partial_edit'])
                return claude_events('HARMONY_BLOCKER ' + json.dumps(case['diagnosis'])), 0
            return claude_events(), 0

        def worker(invoke):
            lock = self.locks[-1]
            try:
                return te.run_worker(self.board_obj(), 212, '212-w1', self.launches[-1][2],
                                     runs_dir=self.runs, invoke=invoke, config=self.httpd.execution_config, lock=lock)
            finally:
                lock.close()

        self.assertEqual(worker(self.genuine(stopped_reply)[0]), 'stopped')
        board = self.board_obj()
        te.sync_workflow_placement(board, 212, [], te._now())
        queue = task_queue.QueueStore(self.workflow)
        with queue.locked():
            doc = queue.load()
            doc['serial_run'] = 'running'
            task_queue._park(board, doc, 212, 'failed', case['diagnosis']['reason'], te._now(),
                             workflow_id='212-w1', queued=True)
            queue.write(doc)
        prior = self.ledger(212)['active']
        # Apply the fixture's accounted durations without sleeping or calling providers.
        for attempt in prior['attempts']:
            record_path = self.runs / (attempt['run_id'] + '.json')
            record = json.loads(record_path.read_text())
            record['duration_ms']['wall']['value'] = case['wall_ms'][attempt['role']]
            record_path.write_text(json.dumps(record))
        used = sum(case['wall_ms'][a['role']] for a in prior['attempts']) / 60000
        self.assertGreater(used, 0)
        card = self.call('GET', '/api/board/212')[1]['card']
        time_offer = card['outcome']['offer']['provider_time_offer']
        self.assertEqual(time_offer['total_minutes'], 90)
        click = {'expected_revision': queue.load()['revision'], 'task_id': 212,
                 'decision': 'continue', 'provider_time_offer': time_offer}
        approvals = self.execute_requests(212)
        self.assertEqual(self.call("POST", "/api/setup", {"dismissed": True})[0], 200)
        origin = f'http://127.0.0.1:{self.port}'
        button = """[...document.querySelectorAll('.lane [data-id="212"] button')]
                    .find(b => b.textContent === 'Continue with 90 minutes total')"""
        run_browser(self, origin=origin, steps=[
            {'goto': '/#kanban'}, {'waitFor': button},
            {'eval': f"({button}).setAttribute('data-test-continue','')"},
            {'click': '[data-test-continue]'},
            {'waitFor': f"!({button}) && !!document.querySelector('.lane [data-id=\"212\"]')"},
            {'goto': '/#kanban'}, {'waitFor': "document.querySelector('.lane [data-id=\"212\"]')"},
        ])
        self.assertEqual(len(self.launches), 2)
        # Replay the exact click after reload, while the admitted worker still owns the lock.
        status, result = self.call('POST', '/api/queue/decide', click)
        self.assertIn(status, (200, 409), result)
        self.assertFalse((result.get('recovery') or {}).get('dispatch'))
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(len(self.ledger(212)['budget_grants']), 1)
        resumed = self.ledger(212)['active']
        self.assertEqual(te.effective_budget(resumed), {'max_minutes': 90})
        self.assertEqual(resumed['attempts'], prior['attempts'])
        self.assertEqual(self.execute_requests(212), approvals)

        def resumed_reply(n, spec):
            self.assertEqual(partial.read_text(), case['partial_edit'])
            if n == 1:
                self.assertEqual(spec['role'], 'reviewer')
                return codex_events(verdict('fail')), 0
            if n == 2:
                self.assertEqual(spec['role'], 'correction')
                # Capture the actual stdin at the recorder subprocess boundary.
                with mock.patch.object(te.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as process:
                    te.recorder_invoke(spec)
                prompt = process.call_args.kwargs['input']
                line = next(line for line in prompt.splitlines() if line.startswith('Provider budget allowance:'))
                fields = re.match(r'Provider budget allowance: (\{[^}]+\}); recorded usage: (\{[^}]+\}); '
                                  r'remaining at handoff: (\{[^}]+\})', line)
                self.assertIsNotNone(fields, line)
                allowance, usage, remaining = map(json.loads, fields.groups())
                self.assertEqual(allowance, {'max_minutes': 90})
                self.assertAlmostEqual(usage['minutes'], round(used, 2), delta=0.01)
                self.assertAlmostEqual(remaining['max_minutes'], 90 - usage['minutes'])
                return claude_events(), 0
            return codex_events(verdict('pass')), 0

        invoke, calls = self.genuine(resumed_reply)
        self.assertEqual(worker(invoke), 'awaiting_gate')
        self.assertEqual([c['role'] for c in calls], ['reviewer', 'correction', 'reviewer'])
        self.assertEqual(self.execute_requests(212), approvals)

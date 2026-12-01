"""Real managed graph/recorder with simulated providers; never launches a model."""
import contextlib
import copy
import json

from test_task_kickoff import (WorkerFixture, te, todo_ticket, claude_events, codex_events,
                               verdict, run_recorder)
from harmony import task_queue


class SingleProvider(WorkerFixture):
    def select(self, *enabled):
        board = self.board_obj()
        for provider in ('claude', 'codex'):
            task_queue.set_provider_enabled(board, provider=provider, enabled=provider in enabled,
                                            expected_revision=task_queue.QueueStore(self.workflow).load()['revision'])

    def cycle(self, providers):
        self.select(*providers)
        self.claim()
        claimed = copy.deepcopy(self.ledger()['active'])
        self.assertEqual(claimed['settings']['provider_selection'], list(providers))
        calls = []
        reviews = 0
        def invoke(spec):
            nonlocal reviews
            calls.append(spec)
            text = 'Implemented.'
            if spec['role'] == 'reviewer':
                reviews += 1
                text = verdict('fail' if reviews == 1 else 'pass')
            events = codex_events(text) if spec['argv'][0] == 'codex' else claude_events(text)
            events[-1]['usage'].update({'cache_write_input_tokens': 0} if spec['argv'][0] == 'codex'
                                      else {'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0})
            with contextlib.chdir(spec['project_root']):
                return run_recorder(spec, events)
        self.assertEqual(self.work(invoke), 'awaiting_gate')
        self.assertEqual([s['role'] for s in calls], ['writer', 'reviewer', 'correction', 'reviewer'])
        expected = [providers[0]] * 4 if len(providers) == 1 else ['claude', 'codex', 'claude', 'codex']
        self.assertEqual([s['argv'][0] for s in calls], expected)
        for spec, provider in zip(calls, expected):
            record = json.loads((self.runs / (spec['run_id'] + '.json')).read_text())
            self.assertEqual((record['provider'], record['role']), (provider, spec['role']))
            self.assertEqual(te.run_observability.inspect_run(record)['derived']['processed_input_tokens']['value'], 3)
        self.assertEqual(len({s['run_id'] for s in calls}), 4)
        self.assertNotEqual(next(n for n in self.graph()['nodes'] if n['type'] == 'release')['state'], 'completed')
        for attempt in self.ledger()['active']['attempts']:
            self.assertEqual(attempt['state'], 'recorded')
        return claimed, calls

    def test_claude_only_implements_reviews_corrects_and_waits_at_release(self):
        self.cycle(('claude',))

    def test_codex_only_implements_reviews_corrects_and_waits_at_release(self):
        _, calls = self.cycle(('codex',))
        for spec in (calls[0], calls[2]):
            cap = te.invocation_capabilities(spec['role'], self.ledger()['active']['settings'])
            self.assertTrue(cap['edits'])
            argv = spec['argv'] + ['--dangerously-bypass-approvals-and-sandbox']
            with self.assertRaises(te.recorder.RefusedError):
                te.recorder.check_invocation(argv, spec['role'], {}, self.repo)

    def test_both_providers_keep_the_mixed_workflow(self):
        self.cycle(('claude', 'codex'))

    def test_zero_selected_blocks_start(self):
        self.select()
        self.write(todo_ticket())
        result = self.start()[1]
        self.assertEqual(result['outcome'], 'missing_config')
        self.assertIn('at least one provider', result['message'])
        self.assertEqual(self.launches, [])

    def test_selection_changes_do_not_reassign_an_existing_claim(self):
        self.claim()
        active = self.ledger()['active']
        self.select('codex')
        board = self.board_obj()
        settings, problems = te.effective_settings(
            te.task_projects.context(board, self.httpd.execution_config(), 5)[1], self.ticket(5), claim=active)
        self.assertFalse(problems)
        self.assertEqual(settings, active['settings'])
        self.assertEqual(te.execution_digest(self.ticket(5), settings), active['execution_sha'])

    def test_provider_selection_changes_an_unconsumed_offer(self):
        self.write(todo_ticket(granted=False))
        self.select('codex')
        first = self.start()[1]
        self.assertEqual(first['outcome'], 'awaiting_approval')
        self.select('claude')
        config = te.task_projects.context(self.board_obj(), self.httpd.execution_config(), 5)[1]
        settings, problems = te.effective_settings(config, self.ticket(5))
        self.assertFalse(problems)
        self.assertNotEqual(te.execution_digest(self.ticket(5), settings),
                            first['approval_request']['execution_offer']['execution_sha'])

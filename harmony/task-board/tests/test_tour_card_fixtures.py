"""Static tour records are judged by the real read-only store/accounting rules."""
import copy
import json
import unittest
from pathlib import Path
import tour_card_fixtures as fixtures


class TourFixtures(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((Path(__file__).parents[1] / 'static/tour-card-fixtures.json').read_text())

    def test_all_cards_are_derived_from_valid_records(self):
        for f in self.data['frames'] + self.data['extras']:
            ticket, graph, card = f['ticket'], f['graph'], f['card']
            with self.subTest(id=card['id'], stage=card['board']['stage']):
                if graph:
                    fixtures.task_graph.validate(graph, str(ticket['id']))
                    ids = {r['run_id'] for r in f['run_records']}
                    for n in graph['nodes']:
                        if n['state'] == 'completed':
                            self.assertTrue(set(n['run_ids']) <= ids)
                            self.assertTrue(set(n['evidence_refs']) <= set(f['evidence']))
                for defect in ticket["board"]["linked_defects"]:
                    self.assertEqual(defect, fixtures.store._clean_defect(defect))
                check = fixtures.store.completion_check(ticket, graph)
                self.assertEqual(card['completion'], fixtures.store.completion_view(ticket, check))
                self.assertEqual(card['meta'], fixtures.store.card_meta(ticket, card['board'], graph, f['approvals'], None))
                summary = fixtures.obs.summarize_task(f['run_records'], str(card['id']))
                self.assertEqual(card['observability'], fixtures.obs.card_metrics(summary, f['live'] if card['status'] != 'DONE' else None))
                for request in ticket['approval_requests']:
                    self.assertNotEqual(request['action'], 'task_close')  # retired: never shown as a current action
                    self.assertEqual(fixtures.store.approval_problems(request['action'], request['gate_id'], ticket, graph, None), [])
                    self.assertTrue(fixtures.store.binding_holds(request['binding'], ticket, ticket['board']['revision'], graph))

    def test_legacy_record_frames_are_exactly_what_the_builder_derives(self):
        # The original store-derived lifecycle cases remain regression fixtures.
        # The tour's separate report_example is explicitly illustrative data.
        records = {k: v for k, v in self.data.items() if k != 'report_example'}
        self.assertEqual(records, json.loads(json.dumps(fixtures.build())))

    def test_bundled_example_keeps_completed_history_and_all_roles(self):
        example = self.data['report_example']
        self.assertTrue(self.data['sample_only'])
        self.assertEqual(example['adaptation'], 'Example adapted from a completed run')
        self.assertEqual(example['card']['completion']['kind'], 'codex')
        self.assertFalse(example['card']['completion']['verified'])  # direct completion is not graph verification
        card, view, report = (example[k] for k in ('card', 'view', 'report'))
        self.assertEqual({card['id'], view['task_id'], report['task_id']}, {9101})
        self.assertEqual([r['role'] for r in report['runs']], ['planner', 'writer', 'reviewer', 'correction', 'reviewer'])
        ids = {r['run_id'] for r in report['runs']}
        self.assertEqual(ids, {r['run_id'] for r in view['summary']['runs']})
        self.assertTrue(all(r.startswith('example-') for r in ids))
        self.assertEqual([r['verdict'] for r in report['reviews']], ['fail', 'pass'])
        total = sum(g['total'] for g in view['summary']['attribution']['by_provider_model_role'])
        self.assertEqual(total, report['accounting']['task_processed_tokens'])
        self.assertEqual(total, sum(m['processed_tokens'] for m in report['accounting']['runs'].values()))
        self.assertEqual(view['summary']['duration_ms']['value'], report['accounting']['model_duration_ms'])
        self.assertIsNone(report['accounting']['wall_ms'])  # missing source measurement stays unknown
        self.assertEqual([f['card']['board']['stage'] for f in example['stage_previews']], ['Next', 'In Progress', 'Blocked', 'Done'])
        text = json.dumps(example)
        for private in ('/opt/harmony-fixture/', '/private/', '/tmp/', 'norman', 'Harmony-dev', 'task66', 'session_id', 'github.com/'):
            self.assertNotIn(private, text)
        self.assertIn('measurements', report['basis'])

    def test_the_sample_approval_is_a_supported_pending_commit(self):
        sample = next(f for f in self.data['extras'] if f['card']['id'] == 9105)
        self.assertEqual([(r['action'], r['state']) for r in sample['ticket']['approval_requests']], [('commit', 'pending')])
        self.assertEqual((sample['card']['meta']['approval'], sample['card']['meta']['approval_action']), ('pending', 'commit'))
        self.assertTrue(sample['card']['meta']['blocker']['shown'])
        self.assertIn('commit', sample['card']['meta']['blocker']['value'])
        # The retired manual closure keeps its record only as a historical closure (9108), never as a request.
        historical = next(f for f in self.data['extras'] if f['card']['id'] == 9108)
        self.assertEqual(historical['ticket']['lifecycle']['closure']['kind'], 'manual')
        self.assertFalse(any(r['action'] == 'task_close' for f in self.data['frames'] + self.data['extras']
                             for r in f['ticket']['approval_requests']))

    def test_completion_variants_and_false_positive_prevention(self):
        done = [f['card']['completion'] for f in self.data['extras'] if f['card']['status'] == 'DONE']
        self.assertEqual([(d['kind'], d['verified']) for d in done], [('automatic', True), ('codex', False), ('manual', False)])
        f = copy.deepcopy(self.data['frames'][-1])
        f['ticket']['gates']['tests']['status'] = 'failed'
        self.assertFalse(fixtures.store.completion_view(f['ticket'], fixtures.store.completion_check(f['ticket'], f['graph']))['verified'])

    def test_progression_changes_the_underlying_state(self):
        frames = self.data['frames']
        self.assertEqual([f['ticket']['status'] for f in frames], ['READY', 'IMPLEMENTING', 'BLOCKED', 'DONE'])
        self.assertTrue(frames[0]['ticket']['authorization']['granted'])
        for f in [frames[0], self.data['extras'][0]]:
            self.assertEqual(f['ticket']['status'], 'READY')
            self.assertFalse(f['ticket']['board'].get('intake_notice'))
            self.assertEqual(f['ticket']['board']['gate'], 'unknown')
        self.assertTrue(frames[1]['live'][0]['active']['confirmed'])
        self.assertIn('F-01', frames[2]['ticket']['blocker']['reason'])
        self.assertIn('ISO 8601', frames[2]['ticket']['blocker']['required_resolution'])
        self.assertIsNone(frames[3]['ticket']['blocker'])
        self.assertTrue(frames[3]['card']['completion']['verified'])
        self.assertEqual(len({f['ticket']['id'] for f in frames}), 1)

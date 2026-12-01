"""Global refresh reads each record once, while retaining fresh shared accounting."""
import json
from pathlib import Path
from unittest import mock
from test_board_observability import BoardFixture, run_record, add_running_review, server, run_observability


class GlobalRefresh(BoardFixture):
    def test_global_projection_reads_once_and_matches_individual_task_views(self):
        for task in range(10, 60):
            record = run_record(str(task), f'{task}-writer', task)
            (self.runs / f'{task}-writer.json').write_text(json.dumps(record))
        add_running_review(self)
        (self.runs / 'broken.json').write_text('{unfinished')
        (self.runs / 'wrong.json').write_text('[]')
        (self.runs / '2-reserved.json').write_text(json.dumps({
            'schema': run_observability.recorder.SCHEMA, 'status': 'reserved', 'run_id': '2-reserved'}))
        cards = self.httpd.board.cards()
        reads = []
        original = Path.read_text
        def read(path, *args, **kwargs):
            if path.parent == self.runs: reads.append(path.name)
            return original(path, *args, **kwargs)
        with mock.patch.object(run_observability, '_alive', return_value=False):
            with mock.patch.object(Path, 'read_text', read):
                result = server.observability_payload(self.workflow, self.runs, cards)
            expected = {task: server._task_view(self.workflow, self.runs, task,
                next((c for c in cards if str(c['id']) == task), None))
                for task in run_observability.task_ids_with_records(self.runs)}
        self.assertEqual({t['task_id']: t for t in result['tasks']}, expected)
        self.assertEqual(len(reads), len(set(reads)))
        self.assertEqual(set(reads), {p.name for p in run_observability.iter_record_paths(self.runs)})

    def test_board_record_directory_scans_do_not_grow_with_card_count(self):
        def poll():
            with mock.patch.object(run_observability, 'iter_record_paths',
                                   wraps=run_observability.iter_record_paths) as scans:
                status, payload = self.request('GET', '/api/board')
                self.assertEqual(status, 200)
                return scans.call_count, {card['id']: card for card in json.loads(payload)['cards']}

        scans, before = poll()
        template = json.loads((self.workflow / 'tickets/1.json').read_text())
        for number in range(20, 40):
            (self.workflow / f'tickets/{number}.json').write_text(json.dumps({**template, 'id': number}))
        file = self.runs / '37-writer.json'
        file.write_text(json.dumps(run_record('37', '37-writer', 1234)))
        expanded_scans, expanded = poll()
        self.assertEqual(scans, expanded_scans)
        self.assertEqual(expanded[1]['observability'], before[1]['observability'])
        self.assertEqual(expanded[37]['observability'],
                         server.completed_card_metrics(expanded[37], self.runs))
        file.unlink()
        _, after = poll()
        self.assertNotEqual(after[37]['observability'], expanded[37]['observability'])

    def test_next_refresh_sees_replaced_added_and_removed_records(self):
        cards = self.httpd.board.cards()
        first = server.observability_payload(self.workflow, self.runs, cards)
        (self.runs / '1-writer.json').write_text(json.dumps(run_record('1', '1-writer', 9999)))
        (self.runs / '4-writer.json').unlink()
        (self.runs / '90-writer.json').write_text(json.dumps(run_record('90', '90-writer', 123)))
        after = server.observability_payload(self.workflow, self.runs, cards)
        by_id = {t['task_id']: t for t in after['tasks']}
        self.assertNotIn('4', by_id)
        self.assertIn('90', by_id)
        self.assertNotEqual(next(t for t in first['tasks'] if t['task_id'] == '1'), by_id['1'])
        self.assertEqual(by_id['1'], server._task_view(self.workflow, self.runs, '1', cards[0]))

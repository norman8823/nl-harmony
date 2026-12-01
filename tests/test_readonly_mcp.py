"""Local MCP protocol/security tests; disposable evidence, no workers or model calls."""
import copy
import hashlib
import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from harmony import readonly_mcp as ro


class ReadOnlyMCP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / 'project'; self.project.mkdir()
        self.board = self.root / 'board'; self.board.mkdir()
        self.workflow = self.board / '.workflow'; (self.workflow / 'executions').mkdir(parents=True)
        self.runs = self.board / '.direct-runs'; self.runs.mkdir()
        self.run = '7-w1-write'
        self.row = {'workflow_id': '7-w1', 'state': 'completed', 'execution_sha': 'recorded-execution',
                    'settings': {'project_root': str(self.project)}, 'attempts': [
                        {'task_id': 7, 'run_id': self.run, 'provider': 'claude', 'role': 'writer',
                         'node': 'implement', 'state': 'returned', 'context': {'checkout': 'before-sha'},
                         'checkout_after': 'after-sha'}]}
        self.save_ledger()
        record = ro.usage.recorder.build_record(task_id='7', run_id=self.run, role='writer', model_requested='fixture',
            events=[{'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': 'fixture',
                     'usage': {'input_tokens': 10, 'cache_creation_input_tokens': 2, 'cache_read_input_tokens': 3, 'output_tokens': 4}}],
            exit_code=0, wall_duration_ms=1000, started_at='2026-01-01T00:00:00Z', ended_at='2026-01-01T00:00:01Z',
            argv=None, stream_path=None, api_key_env_present=False)
        self.record = record; self.record_path = self.runs / (self.run + '.json'); self.save_record()
        self.stream = self.runs / (self.run + '.stream.jsonl')
        self.stream.write_text(''.join(self.event(f'line-{i}') for i in range(85)))
        (self.workflow / 'executions/7.7-w1.runtime').write_text('/not-read/runtime/abcdef1234567890/harmony\n')
        for name in ('execution-queue/queue.json', 'tickets/7.json', 'graphs/7.json', 'settings.json'):
            p = self.workflow / name; p.parent.mkdir(exist_ok=True); p.write_text('{"sentinel":true}')
        self.evidence = ro.Evidence(self.project, self.board); self.addCleanup(self.evidence.close)
        self.server = ro.Server(self.evidence, 0, token='fixture-token-' + 'x' * 32)
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port
        self.args = {'task_id': 7, 'workflow_id': '7-w1', 'run_id': self.run}

    def event(self, text):
        return json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}}) + '\n'

    def save_ledger(self):
        (self.workflow / 'executions/7.json').write_text(json.dumps({'task_id': 7, 'active': self.row, 'history': []}))

    def save_record(self):
        self.record_path.write_text(json.dumps(self.record))

    def request(self, body=None, *, method='POST', headers=None, path='/mcp', raw=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        h = {'Authorization': 'Bearer ' + self.server.token, 'Content-Type': 'application/json',
             'Accept': 'application/json, text/event-stream', 'MCP-Protocol-Version': '2025-11-25'}
        h.update(headers or {})
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        conn.request(method, path, data, h)
        response = conn.getresponse(); payload = response.read(); status = response.status; hs = dict(response.getheaders()); conn.close()
        self.assertLessEqual(len(payload), ro.MAX_RESPONSE)
        return status, json.loads(payload) if payload else None, hs

    def rpc(self, method, params=None):
        return self.request({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})[1]

    def call(self, tool, args=None):
        return self.rpc('tools/call', {'name': tool, 'arguments': args if args is not None else self.args})

    def data(self, tool, args=None):
        result = self.call(tool, args)['result']; self.assertFalse(result['isError'], result)
        return result['structuredContent']

    def fingerprint(self):
        return {str(p.relative_to(self.board)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in self.board.rglob('*') if p.is_file()}

    def test_allowlist_discovery_invocation_and_no_operational_changes_or_shell(self):
        from harmony import local_mcp
        before = self.fingerprint()
        with mock.patch('subprocess.run', side_effect=AssertionError('shell')), \
             mock.patch('subprocess.Popen', side_effect=AssertionError('worker')), \
             mock.patch('os.system', side_effect=AssertionError('shell')):
            discovered = self.rpc('tools/list')['result']['tools']
            self.assertEqual([t['name'] for t in discovered], list(ro.TOOLS))
            self.assertTrue(all(t['annotations']['readOnlyHint'] for t in discovered))
            for tool in local_mcp.tool_definitions():
                self.assertEqual(self.call(tool['name'], {})['error']['code'], -32602)
            for tool in ('execute', 'shell', 'queue/reconcile', '../start_task', 'tools/call'):
                self.assertIn('error', self.call(tool, {}))
            for method in ('resources/read', 'prompts/get', 'sampling/createMessage', 'tasks/cancel', 'start_task'):
                self.assertEqual(self.rpc(method)['error']['code'], -32601)
            for name in ro.TOOLS:
                self.data(name, {} if name == 'list_managed_runs' else self.args)
        self.assertEqual(before, self.fingerprint())

    def test_initialize_notification_and_transport_security(self):
        result = self.rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {}, 'clientInfo': {'name': 'fixture', 'version': '1'}})['result']
        self.assertEqual(result['protocolVersion'], '2025-11-25')
        self.assertEqual(set(result['capabilities']), {'tools'})
        self.assertEqual(self.request({'jsonrpc': '2.0', 'method': 'notifications/initialized'})[:2], (202, None))
        for header, expected in [({'Authorization': ''}, 401), ({'Origin': 'https://evil.example'}, 403),
                                 ({'Host': 'evil.example'}, 403), ({'Accept': '*/*'}, 406),
                                 ({'MCP-Protocol-Version': 'future'}, 400), ({'Content-Type': 'text/plain'}, 415)]:
            self.assertEqual(self.request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, headers=header)[0], expected)
        self.assertEqual(self.request(method='GET')[0], 405)
        self.assertEqual(self.request(method='DELETE')[0], 405)
        self.assertEqual(self.request({}, path='/api/queue')[0], 404)
        self.assertEqual(self.request({}, path='/mcp?token=secret')[0], 404)
        self.assertEqual(self.request(raw=b'[')[0], 400)
        self.assertEqual(self.request(raw=b'{}' * ro.MAX_REQUEST)[0], 413)
        self.assertEqual(self.request(raw=b'{"jsonrpc":"2.0","method":"tools/list","id":1,"id":2}')[0], 400)
        self.assertEqual(self.request([{'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}])[0], 400)
        self.assertEqual(self.request({'jsonrpc': '2.0', 'method': 'tools/call', 'params': {'name': 'inspect_run', 'arguments': self.args}})[0], 400)
        conn = http.client.HTTPConnection('127.0.0.1', self.port)
        conn.putrequest('POST', '/mcp'); conn.putheader('Authorization', 'Bearer ' + self.server.token)
        conn.putheader('Content-Length', '0'); conn.putheader('Content-Length', '1'); conn.endheaders()
        self.assertEqual(conn.getresponse().status, 400); conn.close()

    def test_schema_types_scope_and_ownership_fail_closed(self):
        for args in ({**self.args, 'project': str(self.project)}, {**self.args, 'task_id': True},
                     {**self.args, 'task_id': 0}, {**self.args, 'run_id': '../secret'},
                     {**self.args, 'workflow_id': '7-w2'}, {**self.args, 'run_id': 'missing'},
                     {**self.args, 'limit': 51}):
            self.assertTrue(self.call('read_run_events', args)['result']['isError'])
        for root in (None, str(self.root / 'another-project')):
            self.row['settings']['project_root'] = root; self.save_ledger()
            self.assertTrue(self.call('inspect_run')['result']['isError'])
            self.assertEqual(self.data('list_managed_runs', {})['runs'], [])
        self.row['settings']['project_root'] = str(self.project); self.save_ledger()
        self.record['task_id'] = '8'; self.save_record()
        self.assertTrue(self.call('get_usage')['result']['isError'])
        self.record['task_id'] = '7'; self.record['origin_project'] = str(self.root / 'other'); self.save_record()
        self.assertTrue(self.call('inspect_run')['result']['isError'])

    def test_provider_accounting_and_recorded_provenance(self):
        detail = self.data('inspect_run'); prov = detail['provenance']
        self.assertEqual(prov['runtime_id'], 'abcdef1234567890')
        self.assertEqual(prov['source_before'], 'before-sha'); self.assertEqual(prov['source_after'], 'after-sha')
        found = self.data('get_usage')
        expected = ro.usage.inspect_run(self.record)
        self.assertEqual(found['tokens'], expected['raw']['tokens'])
        self.assertEqual(found['duration_ms'], expected['derived']['duration_ms'])
        self.assertIsNone(found['actual_provider_charge_usd']['value'])
        self.record['status'] = 'running'; self.save_record()
        self.assertFalse(self.data('get_usage')['available'])

    def test_signed_event_paging_and_append_stability(self):
        first = self.data('read_run_events', {**self.args, 'limit': 10})
        cursor = first['next_cursor']; rows = first['events'][:]
        with self.stream.open('a') as out: out.write(self.event('new-after-snapshot'))
        while cursor:
            page = self.data('read_run_events', {**self.args, 'limit': 10, 'cursor': cursor})
            rows += page['events']; cursor = page['next_cursor']
        self.assertEqual([e['text'] for e in rows], [f'line-{i}' for i in range(85)])
        self.assertEqual(len({e['offset'] for e in rows}), 85)
        for cursor in ('forged', first['next_cursor'][:-4] + 'AAAA'):
            self.assertTrue(self.call('read_run_events', {**self.args, 'cursor': cursor})['result']['isError'])
        self.assertTrue(self.call('list_managed_runs', {'cursor': first['next_cursor']})['result']['isError'])
        other = ro.Evidence(self.project, self.board)
        with self.assertRaises(ro.Refused): other.resume(first['next_cursor'], 'read_run_events')
        other.close()
        self.stream.write_text('replaced\n')
        self.assertTrue(self.call('read_run_events', {**self.args, 'cursor': first['next_cursor']})['result']['isError'])

    def test_catalog_pagination_and_filter_binding(self):
        for i in range(4):
            rid = f'7-w1-review-{i}'
            a = copy.deepcopy(self.row['attempts'][0]); a['run_id'] = rid; self.row['attempts'].append(a)
            r = copy.deepcopy(self.record); r['run_id'] = rid
            (self.runs / (rid + '.json')).write_text(json.dumps(r))
        self.save_ledger()
        page = self.data('list_managed_runs', {'limit': 2}); runs = page['runs'][:]
        cursor = page['next_cursor']
        self.assertTrue(self.call('list_managed_runs', {'task_id': 7, 'cursor': cursor})['result']['isError'])
        while cursor:
            page = self.data('list_managed_runs', {'limit': 2, 'cursor': cursor}); runs += page['runs']; cursor = page['next_cursor']
        self.assertEqual(len(runs), 5); self.assertEqual(len({r['run_id'] for r in runs}), 5)

    def test_redaction_before_paging_private_channels_and_oversize(self):
        secrets = ['sk-proj-' + 'a' * 35, 'super-secret-value', 'PEM-BODY-SECRET', 'basicSecret', 'cookieSecret']
        text = f'OPENAI_API_KEY="{secrets[0]}"\npassword: "{secrets[1]}"\n-----BEGIN {"PRIVATE"} KEY-----\n{secrets[2]}\n-----END PRIVATE KEY-----\nAuthorization: Basic {secrets[3]}'
        self.stream.write_text(self.event(text) + json.dumps({'type': 'assistant', 'message': {'channel': 'analysis', 'content': [{'type': 'text', 'text': 'PRIVATE-REASONING'}]}}) + '\n')
        self.record['model']['access_token'] = 'access-token-secret'; self.record['model']['cookie'] = secrets[4]; self.save_record()
        outputs = json.dumps(self.data('read_run_events')) + json.dumps(self.data('inspect_run'))
        for secret in [*secrets, 'access-token-secret', 'PRIVATE-REASONING']: self.assertNotIn(secret, outputs)
        self.assertIn('REDACTED', outputs)
        self.stream.write_text(self.event('z' * (ro.MAX_EVENT * 5)) + self.event('after oversized event'))
        pages, cursor = [], None
        for _ in range(10):
            page = self.data('read_run_events', {**self.args, **({'cursor': cursor} if cursor else {})})
            pages.append(page); cursor = page['next_cursor']
            if not cursor: break
        self.assertIsNone(cursor)
        self.assertTrue(any(p['omitted_records'] for p in pages))
        self.assertEqual([e['text'] for p in pages for e in p['events']], ['after oversized event'])

    def test_symlink_and_untrusted_link_paths_never_read(self):
        outside = self.root / 'outside'; outside.write_text(self.event('DO-NOT-READ'))
        self.record['stream_path'] = str(outside); self.save_record()
        self.assertNotIn('DO-NOT-READ', json.dumps(self.data('read_run_events')))
        self.stream.unlink(); self.stream.symlink_to(outside)
        self.assertTrue(self.call('read_run_events')['result']['isError'])
        self.stream.unlink()
        renamed = self.board / 'moved-runs'; self.runs.rename(renamed); self.runs.symlink_to(renamed, target_is_directory=True)
        self.assertTrue(self.call('inspect_run')['result']['isError'])

    def test_incomplete_tail_finishes_snapshot_and_partial_secrets_are_redacted(self):
        self.record['status'] = 'running'; self.save_record()
        self.stream.write_text(self.event('complete') + '{"type":"assistant"')
        page = self.data('read_run_events')
        self.assertTrue(page['incomplete_tail']); self.assertIsNone(page['next_cursor'])
        self.assertEqual([e['text'] for e in page['events']], ['complete'])
        for value in ('password="never-closed-secret', "token='multiline-secret\nstill-secret", '-----BEGIN ' + 'PRIVATE KEY-----\npartial-key-secret', 'Cookie: cookie-secret', 'DATABASE_URL=postgresql://app:database-password@localhost/db', 'redis://:redis-password@localhost/0', 'https://user%3Aencoded-secret@host/path'):
            self.assertNotIn('secret', ro.scrub(value))
            self.assertNotIn('database-password', ro.scrub(value))
            self.assertNotIn('redis-password', ro.scrub(value))
        self.stream.write_text(json.dumps({'type': 'password="'+'secret-value'*100, 'message': {}})+'\n')
        self.assertNotIn('secret-value', json.dumps(self.data('read_run_events')))

    def test_redaction_long_tokens_has_bounded_cost(self):
        import time
        started = time.monotonic()
        for value in ('a' * ro.MAX_EVENT, 'a_' * (ro.MAX_EVENT // 2)):
            self.assertIn('[TRUNCATED]', ro.scrub(value))
        for prefix in ('MY_', 'x', 'a' * 10000 + '_'):
            for suffix in ('password="long-value-secret', 'TOKEN=unquoted-secret'):
                self.assertNotIn('secret', ro.scrub(prefix + suffix))
        # A generous guard against quadratic regex rescanning, not a microbenchmark.
        self.assertLess(time.monotonic() - started, 3.0)

    def test_discovery_schema_artifact_and_metadata_scan_budget(self):
        self.assertEqual(json.loads(Path('docs/readonly-mcp-tools.json').read_text()), ro.schemas())
        with mock.patch.object(ro, 'MAX_METADATA_SCAN', 10):
            result = self.call('list_managed_runs', {})['result']
            self.assertTrue(result['isError'])
            self.assertIn('scan limit', result['content'][0]['text'])


if __name__ == '__main__':
    unittest.main()

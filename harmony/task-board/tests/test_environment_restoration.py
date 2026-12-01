"""Exact preauthorized disposable fixture recovery; no paid provider or database."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from concurrent.futures import ThreadPoolExecutor

from harmony import environment_restoration as er, worker_readiness as wr
from harmony import task_execution as te, task_transition, task_queue, project_settings
from test_chat_execution import ChatFixture
from test_task_kickoff import todo_ticket, ok_probe


def local_probe(board, role, settings, spec):
    result = subprocess.run([sys.executable, '-B', wr.__file__], cwd=board.project_root,
        env={**os.environ, wr.ENV: json.dumps(spec), 'HARMONY_READINESS_IMPORTS': '1'},
        capture_output=True, text=True, timeout=15)
    return json.loads(next(line[len(wr.MARK):] for line in result.stdout.splitlines() if line.startswith(wr.MARK)))


class FixtureFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); (self.root/'.harmony-fixtures').mkdir()
        (self.root/'.harmony-fixtures/seed').write_bytes(b'fixture-v1')
        self.contract = {'kind':'disposable_file_fixture', 'source':'.harmony-fixtures/seed',
                         'target':'.harmony-fixtures/active', 'sha256':hashlib.sha256(b'fixture-v1').hexdigest()}

    def test_missing_fixture_restored_idempotently_without_overwriting_data(self):
        self.assertFalse(er.ready(self.root, self.contract))
        er.restore(self.root, self.contract); er.restore(self.root, self.contract)
        self.assertTrue(er.ready(self.root, self.contract))
        (self.root/self.contract['target']).write_bytes(b'other-data')
        with self.assertRaises(ValueError): er.restore(self.root, self.contract)
        self.assertEqual((self.root/self.contract['target']).read_bytes(), b'other-data')

    def test_paths_symlinks_size_and_changed_seed_fail_closed(self):
        for target in ('../outside', '/tmp/outside', '.harmony-fixtures/../app.py', 'app.py'):
            with self.assertRaises(ValueError): er.shape({**self.contract, 'target':target})
        outside = self.root/'outside'; outside.write_bytes(b'keep')
        (self.root/self.contract['target']).symlink_to(outside)
        with self.assertRaises(OSError): er.restore(self.root, self.contract)
        self.assertEqual(outside.read_bytes(), b'keep')
        (self.root/self.contract['target']).unlink()
        (self.root/'.harmony-fixtures/link').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError): er.restore(self.root, {**self.contract,'target':'.harmony-fixtures/link/outside'})
        (self.root/self.contract['source']).write_bytes(b'x'*(er.LIMIT+1))
        with self.assertRaises(ValueError): er.restore(self.root, self.contract)
        (self.root/self.contract['source']).write_bytes(b'changed')
        with self.assertRaises(ValueError): er.restore(self.root, self.contract)


class ApprovedRecovery(ChatFixture):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(te, 'WORKER_READINESS_VERSION', 1); patch.start(); self.addCleanup(patch.stop)
        patch = mock.patch.object(te, 'WORKER_PROBE', side_effect=local_probe); patch.start(); self.addCleanup(patch.stop)
        fixture = self.repo/'.harmony-fixtures'; fixture.mkdir()
        (fixture/'seed').write_bytes(b'fixture-v1')
        self.contract = {'kind':'disposable_file_fixture', 'source':'.harmony-fixtures/seed',
                         'target':'.harmony-fixtures/active', 'sha256':hashlib.sha256(b'fixture-v1').hexdigest()}
        (self.repo/'tests').mkdir(exist_ok=True)
        (self.repo/'tests/test_widget.py').write_text('import unittest\nclass Check(unittest.TestCase):\n def test_offline(self): pass\n')
        self.configure({'execution':{'version':1, 'validation':{'test_suites':[{'directory':'tests','pattern':'test_widget.py',
            'freshness':{'files':[self.contract['target']]}}], 'restoration':self.contract},
            'budget':{'max_minutes':20}, 'unattended':{'validation_retries':2,'recovery_retries':2}}},validation=False)
        self.write(todo_ticket(granted=False))
        qs = task_queue.QueueStore(self.workflow)
        with qs.locked():
            queue = qs.load(); queue['operator_pause'] = {'by':'human','at':te._now()}; qs.write(queue)
        self.original_offer = self.offer()
        self.assertEqual(self.original_offer['offer']['validation']['restoration'], self.contract)
        self.decide(self.original_offer)
        invoke, calls = self.genuine()
        self.assertEqual(self.work(invoke),'stopped')
        self.assertEqual(calls, [])
        te.sync_workflow_placement(self.board_obj(),5,[],te._now())
        self.before = copy.deepcopy(self.ledger())

    def resume(self, **kw):
        return task_transition.continue_task(self.board_obj(),self.httpd.execution_config(),5,
            actor='automatic-test',now=te._now(),probe=ok_probe,launch=True,automatic=True,**kw)

    def test_one_approval_resolution_and_workflow_history_preserved(self):
        approvals=copy.deepcopy(self.ticket(5)['approval_requests']); graph=self.graph()
        result=self.resume(); self.assertTrue(result['dispatch'], result)
        after=self.ledger(); a=after['active']; before=self.before['active']
        for key in ('workflow_id','settings','authorization','execution_sha','attempts'):
            self.assertEqual(a[key],before[key])
        self.assertEqual(after['sequence'],self.before['sequence']); self.assertEqual(self.graph(),graph)
        self.assertEqual(a['recovery']['usage'],before['recovery']['usage'])
        self.assertEqual(a['recovery']['recovery_retries'],before['recovery']['recovery_retries'])
        self.assertEqual(self.ticket(5)['approval_requests'],approvals)
        event=a['recovery']['events'][-1]
        self.assertEqual(event['kind'],'environment_resolution')
        self.assertEqual(event['execution_sha'],before['execution_sha'])
        self.assertEqual(event['approval_request_id'],before['authorization']['approval_request_id'])
        self.assertEqual(event['stop_sha'],te.recovery_stop_sha(before))
        self.assertTrue(er.ready(self.repo,self.contract))
        self.assertTrue(self.fake_dispatch(self.board_obj(),5,result['workflow_id']))
        repeated = self.resume()
        if repeated.get('dispatch'):
            self.assertFalse(self.fake_dispatch(self.board_obj(),5,result['workflow_id']))
        self.assertEqual(len(self.launches),2)

    def test_concurrent_recovery_restores_once_and_dispatches_one_token(self):
        with mock.patch.object(er,'restore',wraps=er.restore) as restore:
            with ThreadPoolExecutor(max_workers=3) as pool:
                results=list(pool.map(lambda _:self.resume(),range(3)))
            self.assertEqual(restore.call_count,1)
        for result in results:
            if result.get('dispatch'): self.fake_dispatch(self.board_obj(),5,result['workflow_id'])
        self.assertEqual(len(self.launches),2)
        self.assertEqual(sum(e['kind']=='environment_resolution' for e in self.ledger()['active']['recovery']['events']),1)

    def test_stop_revocation_ownership_and_exhausted_budget_prevent_file_write(self):
        with mock.patch.object(er,'restore',side_effect=AssertionError('must not write')):
            with mock.patch.object(te,'runner_lives',return_value=True): self.assertFalse(self.resume()['dispatch'])
            with mock.patch.object(te,'_account_budget',return_value={'minutes':20,'usd':0,'runs_without_time':0,'runs_without_cost':0}):
                self.assertIn('budget',self.resume()['message'].lower())
            live=[{'task_id':'5','run_id':'unknown','role':'writer','state':'uncertain','active':{'state':'uncertain','confirmed':False,'basis':'recorder process not checkable'}}]
            self.assertFalse(self.resume(live=live)['dispatch'])
            q=task_queue.QueueStore(self.workflow)
            with mock.patch.object(project_settings,'repository_controls',return_value=False):
                task_queue.stop_orchestration(self.board_obj(),expected_revision=q.load()['revision'],actor='human',now=te._now())
            self.assertFalse(self.resume()['dispatch'])
        self.assertFalse((self.repo/self.contract['target']).exists())

    def test_new_database_access_and_file_scope_are_not_restoration(self):
        ls=te.Ledger(self.workflow,5)
        for check in ('dependency-contract:disposable_fixture','required-path:0'):
            with ls.locked():
                data=copy.deepcopy(self.before)
                data['active']['environment_readiness']['checks'].append({'id':check,'state':'problem'})
                ls.write(data)
            with mock.patch.object(er,'restore',side_effect=AssertionError('no expanded access')):
                self.assertFalse(self.resume()['dispatch'])
        self.assertFalse((self.repo/self.contract['target']).exists())

    def test_changed_contract_requires_new_authority(self):
        config=copy.deepcopy(self.httpd.execution_config());config['validation']['restoration']['target']='.harmony-fixtures/other'
        self.httpd._execution_config=config
        with mock.patch.object(er,'restore',side_effect=AssertionError('no changed scope')):
            self.assertFalse(self.resume()['dispatch'])

    def test_crash_after_restore_recovers_from_durable_attempt_without_another_write(self):
        original=er.restore
        def crash(*args):
            original(*args)
            raise RuntimeError('coordinator crashed')
        with mock.patch.object(er,'restore',side_effect=crash):
            with self.assertRaisesRegex(RuntimeError,'coordinator crashed'): self.resume()
        self.assertEqual(self.ledger()['active']['environment_restoration']['state'],'claimed')
        with mock.patch.object(er,'restore',side_effect=AssertionError('no repeat')):
            self.assertTrue(self.resume()['dispatch'])

    def test_failed_or_interrupted_missing_fixture_is_not_retried(self):
        with mock.patch.object(er,'restore',side_effect=OSError('failed')):
            self.assertFalse(self.resume()['dispatch'])
        with mock.patch.object(er,'restore',side_effect=AssertionError('no repeat')):
            self.assertFalse(self.resume()['dispatch'])

    def test_stop_during_probe_prevents_resolution_commit(self):
        def stop(*args):
            result=local_probe(*args)
            q=task_queue.QueueStore(self.workflow)
            with mock.patch.object(project_settings,'repository_controls',return_value=False):
                task_queue.stop_orchestration(self.board_obj(),expected_revision=q.load()['revision'],actor='human',now=te._now())
            return result
        with mock.patch.object(te,'WORKER_PROBE',side_effect=stop): self.assertFalse(self.resume()['dispatch'])
        self.assertEqual(self.ledger()['active']['state'],'stopped')
        self.assertFalse(any(e['kind']=='environment_resolution' for e in self.ledger()['active']['recovery']['events']))

    def test_probe_replacing_fixture_with_symlink_or_oversized_file_cannot_resolve(self):
        target = self.repo/self.contract['target']
        outside = self.repo/'outside.txt'; outside.write_bytes(b'fixture-v1')
        for replacement in ('symlink', 'oversized'):
            with self.subTest(replacement=replacement):
                if target.exists() or target.is_symlink(): target.unlink()
                ls=te.Ledger(self.workflow,5)
                with ls.locked(): ls.write(copy.deepcopy(self.before))
                def replace(*args):
                    result=local_probe(*args)
                    target.unlink()
                    if replacement == 'symlink': target.symlink_to(outside)
                    else: target.write_bytes(b'x'*(er.LIMIT+1))
                    return result
                with mock.patch.object(te,'WORKER_PROBE',side_effect=replace):
                    self.assertFalse(self.resume()['dispatch'])
                self.assertEqual(self.ledger()['active']['state'],'stopped')

    def test_revoked_approval_and_foreign_owner_do_not_restore(self):
        ls=te.Ledger(self.workflow,5)
        with ls.locked():
            data = ls.load()
            # Stopped claims can have no owner. Seed the foreign-owner case explicitly.
            data['active']['owner'] = {**(data['active'].get('owner') or {}), 'host': 'other-host'}
            ls.write(data)
        with mock.patch.object(er,'restore',side_effect=AssertionError('foreign ownership')):
            self.assertFalse(self.resume()['dispatch'])
        with ls.locked(): ls.write(copy.deepcopy(self.before))
        ticket=self.ticket(5)
        ticket['authorization']['granted']=False
        ticket['approvals'].pop('task_execute',None)
        self.write(ticket)
        with mock.patch.object(er,'restore',side_effect=AssertionError('revoked authority')):
            self.assertFalse(self.resume()['dispatch'])

"""Deterministic composed acceptance: real Git, recorder, fake CLI and offline tests.

Provider binaries, provider capability checks and worker/supervisor dispatch
are controlled by the existing fixtures; worker execution is in-process.
No production ledger or paid provider is touched. Readiness and validation
execute real subprocesses; checkout and freshness identities are not mocked.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from unittest import mock

from test_task_kickoff import QueueFixture, todo_ticket, te, task_queue, ok_probe, claude_events, codex_events
from test_environment_restoration import local_probe
from harmony import task_evidence, worker_readiness as wr, environment_restoration as er, task_transition, project_settings


class ComposedAcceptance(QueueFixture):
    def setUp(self):
        super().setUp()
        self.git('init', '-q')
        (self.repo/'.gitignore').write_text('.workflow/\n.harmony-fixtures/\n__pycache__/\n')
        (self.repo/'.harmony-fixtures').mkdir()
        seed=b'fixture-v1'
        for name in ('seed','active'): (self.repo/'.harmony-fixtures'/name).write_bytes(seed)
        self.contract={'kind':'disposable_file_fixture','source':'.harmony-fixtures/seed',
                       'target':'.harmony-fixtures/active','sha256':hashlib.sha256(seed).hexdigest()}
        (self.repo/'widget.py').write_text('def label(): return "pending"\n')
        (self.repo/'tests').mkdir()
        (self.repo/'tests/test_offline.py').write_text('import unittest\nclass Offline(unittest.TestCase):\n def test_math(self): self.assertEqual(2+2,4)\n')
        (self.repo/'tests/test_fixture.py').write_text('import os,unittest\nfrom pathlib import Path\nimport widget\nclass Fixture(unittest.TestCase):\n def test_fixture(self):\n  self.assertEqual(Path(".harmony-fixtures/active").read_bytes(),b"fixture-v1")\n  self.assertIn(os.environ["PGSSLMODE"],("disable","require"))\n  self.assertIsInstance(widget.label(),str)\n')
        self.git('add','.'); self.git('-c','user.name=Acceptance','-c','user.email=acceptance@example.invalid','commit','-qm','fixture baseline')
        self.patch(te,'WORKER_READINESS_VERSION',1)
        self.patch(te,'subprocess',subprocess)  # invoker launches only the private fake CLIs below
        self.patch(te,'WORKER_PROBE',self.probe)
        self.patch(te,'RECOVERY_BACKOFF_S',0)
        env=mock.patch.dict(os.environ,{'PGSSLMODE':'disable','PYTHONDONTWRITEBYTECODE':'1'})
        env.start();self.addCleanup(env.stop)
        self.fail_fixture=True
        self.calls=[];self.executions=[]
        self.real_suite=task_evidence.RUN_SUITE
        self.patch(task_evidence,'RUN_SUITE',self.run_real_suite)
        self.configure({'execution':{'version':1,'correction_ceiling':1,
            'budget':{'max_minutes':20,'max_usd':1},'unattended':{'validation_retries':2,'recovery_retries':2},
            'validation':{'test_suites':[
                {'directory':'tests','pattern':'test_offline.py'},
                {'directory':'tests','pattern':'test_fixture.py','freshness':{'environment':['PGSSLMODE'],
                 'files':['.harmony-fixtures/active']}}], 'restoration':self.contract}}},validation=False)
        self.fake_binaries()
        self.write(todo_ticket(granted=False,release_required=False,title='Correct widget spelling',
            scope={'summary':'Return the exact widget label'},acceptance_criteria=['label returns widget','offline checks pass']))
        status,queued=self.add(5);self.assertEqual(status,200,queued)
        request=self.ticket(5)['approval_requests'][-1]
        status,approved=self.decide_approval(5,request)
        self.assertEqual(status,200,approved)
        # Queue admission after approval is idempotent and does not mint approval.
        self.chain()
        self.assertEqual(len(self.launches),1)
        self.approval=self.ledger()['active']['authorization']['approval_request_id']
        self.initial_settings=copy.deepcopy(self.ledger()['active']['settings'])
        self.board_obj().update_checkpoint(5,{'invariants':['Keep fixture scope fixed'],
            'failed_approaches':['Changing permissions is outside scope'],
            'verified':['Initial offline harness available'], 'code_revision':'checkout baseline'},expected_revision=0)

    def patch(self,obj,key,value):
        patch=mock.patch.object(obj,key,value);patch.start();self.addCleanup(patch.stop)

    def git(self,*args):
        return subprocess.run(['git','-C',str(self.repo),*args],check=True,capture_output=True,text=True).stdout

    def run_real_suite(self,spec):
        result=self.real_suite(spec)
        self.executions.append({'command':spec['command'],'state':result['exit_code'],'environment':os.environ['PGSSLMODE']})
        return result

    def probe(self,board,role,settings,spec):
        if role=='reviewer' and self.fail_fixture:
            self.fail_fixture=False
            (self.repo/self.contract['target']).unlink()  # actual routine fixture failure
            os.environ['PGSSLMODE']='require'
        return local_probe(board,role,settings,spec)

    def fake_binaries(self):
        self.bin=self.tmp/'fake-bin';self.bin.mkdir()
        self.seen=self.tmp/'stdin';self.seen.mkdir()
        script='#!'+sys.executable+'\n'+textwrap.dedent('''
            import json,os,sys,subprocess
            from pathlib import Path
            role=os.environ['ACCEPTANCE_ROLE']
            prompt=sys.stdin.read()
            Path(os.environ['ACCEPTANCE_STDIN']).write_text(prompt)
            # Run the actual readiness helper; attach its actual receipt before edits.
            probe=subprocess.run([sys.executable,'-B',os.environ['ACCEPTANCE_PROBE']],capture_output=True,text=True)
            receipt=probe.stdout.strip()
            assert probe.returncode==0,receipt
            command=os.environ['ACCEPTANCE_COMMAND']
            if role=='reviewer':
                events=[{'type':'item.completed','item':{'type':'command_execution','command':command,
                    'status':'completed','exit_code':0,'aggregated_output':receipt}}]
                import widget
                good=widget.label()=='widget'
                finding={'kind':'code','criterion':'AC1','summary':'widget.label returns widgte; return widget',
                         'closure':'widget.label() equals widget'}
                result={'verdict':'pass' if good else 'fail','summary':'Spelling verified' if good else finding['summary'],
                        'findings':[] if good else [finding]}
                base=json.loads(os.environ['ACCEPTANCE_CODEX'])
                base[1]['item']['text']=os.environ['ACCEPTANCE_VERDICT']+' '+json.dumps(result)
                events+=base
            else:
                events=[{'type':'assistant','message':{'content':[{'type':'tool_use','id':'probe','name':'Bash','input':{'command':command}}]}},
                    {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'probe','content':receipt,'is_error':False}]}}]
                Path('widget.py').write_text('def label(): return '+repr('widgte' if role=='writer' else 'widget')+'\\n')
                base=json.loads(os.environ['ACCEPTANCE_CLAUDE'])
                base[-1]['total_cost_usd']=float(os.environ['ACCEPTANCE_COST'])
                base[-1]['usage'].update(cache_creation_input_tokens=0,cache_read_input_tokens=0)
                base[-1]['modelUsage']={'claude-opus-5-5':{'inputTokens':3,'outputTokens':2,
                    'cacheCreationInputTokens':0,'cacheReadInputTokens':0,'costUSD':base[-1]['total_cost_usd']}}
                events+=base
            for event in events: print(json.dumps(event),flush=True)
        ''')
        for name in ('claude','codex'):
            path=self.bin/name;path.write_text(script);path.chmod(0o700)

    def invoke(self,spec):
        self.calls.append(copy.deepcopy(spec))
        env={**spec.get('environment',{}),'PATH':str(self.bin)+os.pathsep+os.environ['PATH'],
             'ACCEPTANCE_ROLE':spec['role'],'ACCEPTANCE_STDIN':str(self.seen/(spec['run_id']+'.txt')),
             'ACCEPTANCE_PROBE':wr.__file__,'ACCEPTANCE_COMMAND':te.worker_readiness_command(),
             'ACCEPTANCE_CLAUDE':json.dumps(claude_events()),'ACCEPTANCE_CODEX':json.dumps(codex_events('')),
             'ACCEPTANCE_VERDICT':te.VERDICT_MARK,'ACCEPTANCE_COST':str(getattr(self,'cost',0.02)),'PYTHONDONTWRITEBYTECODE':'1'}
        return te.recorder_invoke({**spec,'environment':env})

    def until_hold(self):
        self.assertEqual(self.work(self.invoke),'stopped')
        row=self.ledger()['active']
        self.assertEqual([c['role'] for c in self.calls],['writer'])
        self.assertFalse((self.repo/self.contract['target']).exists())
        self.assertTrue(any(c['id']==er.CHECK and c['state']=='problem' for c in row['environment_readiness']['checks']))
        self.assertFalse(any(n['type']=='correct' and n['state']=='completed' for n in self.graph()['nodes']))
        return copy.deepcopy(self.ledger())

    def test_restart_restoration_review_correction_and_verified_completion(self):
        before=self.until_hold()
        known=copy.deepcopy(before['validation_evidence'])
        self.assertTrue(known)
        # New board/ledger objects on chain model coordinator restart from disk.
        restarted=self.restart_recovery()
        self.assertTrue(restarted['dispatch'],restarted)
        resumed=self.chain()
        self.assertEqual(resumed['dispatched'],[(5,'5-w1')],resumed)
        after=self.ledger()
        self.assertEqual(after['active']['settings'],self.initial_settings)
        self.assertEqual(after['active']['attempts'],before['active']['attempts'])
        self.assertEqual(after['active']['recovery']['usage'],before['active']['recovery']['usage'])
        self.assertEqual(after['validation_evidence'],known)
        self.assertEqual(after['sequence'],1)
        self.assertEqual(self.chain()['dispatched'],[])  # live token cannot duplicate
        self.assertEqual(self.work(self.invoke),'awaiting_gate')
        self.assertEqual([c['role'] for c in self.calls],['writer','reviewer','correction','reviewer'])
        final=self.ledger();active=final['active']
        self.assertEqual(active['authorization']['approval_request_id'],self.approval)
        self.assertEqual(active['settings'],self.initial_settings)
        self.assertEqual(len([r for r in self.ticket(5)['approval_requests'] if r['action']=='task_execute']),1)
        self.assertEqual(sum(n['type']=='correct' and n['state']=='completed' for n in self.graph()['nodes']),1)
        self.assertEqual(sum(e['kind']=='environment_resolution' for e in active['recovery']['events']),1)
        self.assertEqual(active['recovery']['recovery_retries'],0)
        fixture_key='tests/test_fixture.py'
        self.assertNotEqual(known[fixture_key]['freshness']['identity'],
                            final['validation_evidence'][fixture_key]['freshness']['identity'])
        resumed_validation=final['validation_runs'][len(before['validation_runs'])]
        self.assertIn(fixture_key,resumed_validation['executed'])
        self.assertNotIn(fixture_key,resumed_validation['reused'])
        self.assertIn('tests/test_offline.py',resumed_validation['reused'])
        self.assertTrue(any('test_fixture.py' in r['command'] and r['environment']=='require' for r in self.executions))
        self.assertTrue(any(any('test_offline.py' in key for key in run.get('reused',[])) for run in final['validation_runs']),final['validation_runs'])
        for attempt in active['attempts']:
            if attempt['provider']=='local': continue
            record=json.loads((self.runs/(attempt['run_id']+'.json')).read_text())
            self.assertEqual(te.check_record(record,attempt,self.runs,0)[0],'success')
            self.assertTrue((self.seen/(attempt['run_id']+'.txt')).is_file())
        reviewer=(self.seen/(self.calls[1]['run_id']+'.txt')).read_text()
        self.assertIn('Keep fixture scope fixed',reviewer)
        self.assertIn('reported verification (unverified)',reviewer)
        self.assertTrue(self.board_obj().sync_completion(5))
        self.assertEqual(self.ticket(5)['status'],'DONE')
        self.assertTrue(self.board_obj().card(5)['completion']['verified'])
        self.assertEqual(task_queue._judge(self.board_obj(),{'task_id':5,'workflow_id':'5-w1'},[])[0],'succeeded')
        settled=self.chain();self.assertEqual(settled['dispatched'],[])
        queue=task_queue.QueueStore(self.workflow).load()
        self.assertIsNone(queue['current'])
        self.assertTrue(any(h['task_id']==5 and h['outcome']=='done_reconciled' for h in queue['history']))

    def restart_recovery(self):
        """A fresh Python coordinator reads only durable board/config/ledger state."""
        config=self.tmp/'restart-config.json'; config.write_text(json.dumps(self.httpd.execution_config()))
        output=self.tmp/'restart-result.json'
        code="""
import json,sys
from pathlib import Path
from harmony import task_execution as te, task_transition
from test_environment_restoration import local_probe
from test_task_kickoff import ok_probe
board=te.store.Board(Path(sys.argv[1]),Path(sys.argv[2]),runs_dir=Path(sys.argv[3]))
te.WORKER_PROBE=local_probe
result=task_transition.continue_task(board,json.loads(Path(sys.argv[4]).read_text()),5,
    actor='restarted-coordinator',now=te._now(),probe=ok_probe,launch=True,automatic=True)
Path(sys.argv[5]).write_text(json.dumps(result))
"""
        source=Path(__file__).resolve().parents[3]
        env={**os.environ,'PYTHONPATH':os.pathsep.join(map(str,[source,source/'harmony/task-board',Path(__file__).parent]))}
        result=subprocess.run([sys.executable,'-B','-c',code,str(self.workflow),str(self.repo),str(self.runs),str(config),str(output)],
            cwd=self.repo,env=env,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(output.read_text())

    def test_restart_does_not_bypass_explicit_repository_stop(self):
        before=self.until_hold()
        board=self.board_obj(); preferences=project_settings.load(board)
        project_settings.update(board,str(self.repo.resolve()),mode='managed',paused=True,
                                expected_revision=preferences['revision'])
        result=self.restart_recovery()
        self.assertFalse(result['dispatch'],result)
        self.assertIn('paused',result['message'].lower())
        self.assertFalse((self.repo/self.contract['target']).exists())
        self.assertEqual(self.ledger()['active']['attempts'],before['active']['attempts'])
        self.assertEqual(self.ledger()['validation_evidence'],before['validation_evidence'])
        self.assertEqual(len(self.launches),1)

    def test_new_file_scope_is_held_after_restart_without_new_approval(self):
        before=self.until_hold()
        ticket=self.ticket(5); ticket['scope']['summary']='Also modify outside-repository settings';self.write(ticket)
        result=self.restart_recovery()
        self.assertFalse(result['dispatch'],result)
        self.assertTrue(any(word in result['message'].lower() for word in ('approval','scope','changed')),result)
        self.assertFalse((self.repo/self.contract['target']).exists())
        self.assertEqual(self.ledger()['active']['attempts'],before['active']['attempts'])
        self.assertEqual(len(self.ticket(5)['approval_requests']),1)

    def test_real_recorder_usage_exhausts_budget_without_reset_on_restart(self):
        self.cost=2
        state=self.work(self.invoke)
        self.assertEqual(state,'stopped')
        self.assertIn('budget',self.ledger()['active']['reason'].lower())
        self.assertEqual(self.ledger()['active']['recovery']['usage']['usd'],2)
        before=copy.deepcopy(self.ledger())
        self.assertEqual([c['role'] for c in self.calls],['writer'])
        result=self.restart_recovery()
        self.assertFalse(result['dispatch'],result)
        self.assertIn('budget',result['message'].lower())
        self.assertEqual(self.ledger()['sequence'],before['sequence'])
        self.assertEqual(len(self.launches),1)

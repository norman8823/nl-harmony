"""Stop orchestration through real handlers; isolated stores/workers, no model calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest import mock

import test_task_kickoff as f
from test_task_lifecycle import LifecycleFixture
from harmony import local_mcp, orchestration_stop, task_queue, task_evidence, project_settings

te, store = f.te, f.store


def legacy_controls(board):
    """Retain regression coverage for stores and workers created before repo controls."""
    with task_queue.QueueStore(board.workflow).locked():
        settings = project_settings.load(board)
        settings.pop('controls', None)
        project_settings._save(board, settings)


class Admission(f.QueueFixture):
    def setUp(self):
        super().setUp()
        legacy_controls(self.board_obj())
    def stop(self):
        code, result=self.act('stop')
        self.assertEqual(code,200,result)
        return result

    def test_stop_before_manual_and_queue_dispatch_preserves_pending_identity(self):
        self.write(f.todo_ticket());self.write(f.todo_ticket(6))
        self.start();self.worker_exits()
        ledger=self.ledger();ledger['active'].update(state='dispatch_pending',dispatch=None,owner=None)
        te.Ledger(self.workflow,5).write(ledger)
        before=self.ledger()['active']['request_id']
        self.stop()
        self.assertIsNone(te.begin_dispatch(self.board_obj(),5,'5-w1'))
        self.assertEqual(self.ledger()['active']['request_id'],before)
        self.assertFalse(self.chain()['dispatched'])
        self.assertEqual(self.act('pause',paused=False)[0],409)
        self.assertEqual(self.queue()['orchestration']['state'],'stopped')
        self.assertEqual(self.act('resume_stop')[0],200)
        got=te.begin_dispatch(self.board_obj(),5,'5-w1');self.assertIsNotNone(got)
        self.addCleanup(got[1].close)
        self.assertIsNone(te.begin_dispatch(self.board_obj(),5,'5-w1'))

    def test_stop_after_launch_admission_stays_stopping_until_lock_released(self):
        self.write(f.todo_ticket());self.start()
        self.stop()
        self.assertEqual(self.queue()['orchestration']['state'],'stopping')
        self.assertEqual(self.act('resume_stop')[0],409)
        self.worker_exits()
        self.assertEqual(self.queue()['orchestration']['state'],'stopped')

    def test_stop_blocks_next_review_and_preserves_completed_writer_and_explicit_resume(self):
        self.claim();invoke,calls=self.genuine()
        def stop_after_result(spec):
            code=invoke(spec);self.stop();return code
        self.assertEqual(self.work(stop_after_result),'stopped')
        self.assertEqual([c['role'] for c in calls],['writer'])
        self.assertNotEqual(self.ticket(5)['status'],'DONE')
        self.assertEqual(self.graph()['nodes'][0]['state'],'completed')
        self.assertFalse(self.chain()['dispatched'])
        self.assertEqual(self.act('resume_stop')[0],200)
        self.to_todo()
        body=self.start(request_id='explicit-resume-116')[1]
        self.assertTrue(body.get('resumed'),body)
        invoke,more=self.genuine();state=self.work(invoke);self.assertEqual(state,'awaiting_gate',json.dumps(self.ledger(),default=str))
        self.assertEqual([c['role'] for c in more],['reviewer'])

    def test_stop_between_phase_admission_and_recorder_start_settles_and_resumes(self):
        self.claim();calls=[]
        def stop_before_recorder(spec):
            calls.append(spec)
            self.stop()
            with mock.patch.dict(os.environ, {'HARMONY_ORCHESTRATION_QUEUE':str(self.workflow/'execution-queue/queue.json')}):
                return f.run_recorder(spec,[],0)
        self.assertEqual(self.work(stop_before_recorder),'stopped')
        self.assertEqual(self.ledger()['active']['attempts'][-1]['state'],'not_launched')
        self.assertEqual(self.graph()['nodes'][0]['state'],'failed')
        self.assertIsNone(te.attempts_problem(self.ledger()['active']['attempts'],5))
        self.assertEqual(self.ledger()['active']['attempts'][-1]['recorder_exit_code'],127)
        self.assertEqual(self.act('resume_stop')[0],200)
        self.to_todo()
        body=self.start(request_id='explicit-before-provider-resume')[1]
        self.assertTrue(body.get('resumed'),body)
        invoke,more=self.genuine();state=self.work(invoke);self.assertEqual(state,'awaiting_gate',json.dumps(self.ledger(),default=str))
        self.assertEqual([c['role'] for c in more],['writer','reviewer'])

    def test_delivery_lock_and_malformed_evidence_prevent_false_stopped(self):
        self.stop()
        with te.delivery_lock(self.workflow,owner='isolated-delivery') as held:
            self.assertTrue(held)
            self.assertEqual(self.queue()['orchestration']['state'],'stopping')
            self.assertEqual(self.act('resume_stop')[0],409)
        ledger=te.Ledger(self.workflow,5);doc=ledger.load();doc['history']=[None];ledger.write(doc)
        self.assertEqual(self.queue()['orchestration']['state'],'stopping')
        self.assertEqual(self.act('resume_stop')[0],409)

    def test_repeat_stop_restart_and_resume_never_start_work(self):
        self.write(f.todo_ticket(6));self.add(6)
        # Preserve a pending entry without a live fixture worker.
        self.worker_exits();before=list(self.launches)
        self.stop();snap=task_queue.QueueStore(self.workflow).load()
        self.assertTrue(all(type(row['task_id']) is int for row in self.queue()['results']['tasks']))
        self.stop()
        repeated = task_queue.QueueStore(self.workflow).load()
        # Every later Stop revokes scoped grants from the previous generation.
        self.assertEqual(repeated['stop_generation'], snap['stop_generation'] + 1)
        self.assertEqual(repeated['revision'], snap['revision'] + 1)
        self.assertEqual({k:v for k,v in repeated.items() if k not in ('revision', 'stop_generation')},
                         {k:v for k,v in snap.items() if k not in ('revision', 'stop_generation')})
        self.assertTrue(task_queue.QueueStore(self.workflow).load()['orchestration_stop'])
        self.assertEqual(self.launches,before)
        self.assertEqual(self.act('resume_stop')[0],200)
        self.assertEqual(self.launches,before)
        self.assertFalse(task_queue.QueueStore(self.workflow).load().get('orchestration_stop'))

    def test_operator_pause_offers_resume_only_after_managed_worker_exits(self):
        self.write(f.todo_ticket())
        self.start()
        self.assertEqual(self.act('pause', paused=True)[0], 200)
        paused = self.queue()['orchestration']
        self.assertEqual(paused['state'], 'paused')
        self.assertTrue(paused['can_stop'])
        self.assertFalse(paused['can_resume'])
        self.assertEqual(self.act('resume_stop')[0], 409)
        self.worker_exits()
        self.assertTrue(self.queue()['orchestration']['can_resume'])
        before = list(self.launches)
        self.assertEqual(self.act('resume_stop')[0], 200)
        self.assertEqual(self.queue()['orchestration']['state'], 'idle')
        self.assertEqual(self.launches, before)

class OwnedWorkers(LifecycleFixture):
    def setUp(self):
        super().setUp()
        legacy_controls(store.Board(self.workflow, self.repo, runs_dir=self.runs))
        self.httpd.harmony_connection={'instance':'isolated116','port':self.port,'project':str(self.repo),
            'workflow_dir':str(self.workflow),'pid':os.getpid(),'config':None,'python':sys.executable}
    def board_obj(self):return store.Board(self.workflow,self.repo,runs_dir=self.runs)
    def stop(self):
        q=task_queue.QueueStore(self.workflow).load()
        return task_queue.stop_orchestration(self.board_obj(),expected_revision=q['revision'],actor='test',now=te._now())
    def until(self,fn):
        end=time.monotonic()+10
        while not fn():
            if time.monotonic()>end:self.fail('controlled worker timed out')
            time.sleep(.03)
    def worker(self,slow=False):
        tests=self.repo/'controlled_tests';tests.mkdir(exist_ok=True)
        ready=self.repo/'ready';release=self.repo/'release';interrupted=self.repo/'interrupted'
        (tests/'test_worker.py').write_text(f'''import unittest,time,signal
from pathlib import Path
ready=Path({str(ready)!r});release=Path({str(release)!r});interrupted=Path({str(interrupted)!r})
def term(*args):
 interrupted.write_text('SIGTERM')
 if not {slow!r}: raise SystemExit(143)
signal.signal(signal.SIGTERM,term)
class Worker(unittest.TestCase):
 def test_controlled(self):
  ready.write_text('ready')
  while not release.exists():time.sleep(.02)
''')
        lock=te._worker_lock(self.workflow,5)
        ledger=te.Ledger(self.workflow,5);ledger.write(ledger.load())
        result=self.repo/'worker-result.json'
        script='''import json,sys
from harmony import task_evidence
spec=json.loads(sys.argv[1]);result=task_evidence.run_suite(spec)
open(sys.argv[2],'w').write(json.dumps(result))
'''
        spec={'command':f'{sys.executable} -B -m unittest discover -s {tests} -p test_worker.py','project_root':str(self.repo),'lock_fd':lock.fileno(),'stop_queue':str(self.workflow/'execution-queue/queue.json')}
        child=subprocess.Popen([sys.executable,'-B','-c',script,json.dumps(spec),str(result)],pass_fds=(lock.fileno(),),env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[3])},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        lock.close()
        def cleanup():
            release.touch()
            try:child.wait(timeout=8)
            except subprocess.TimeoutExpired:child.terminate();child.wait(timeout=3)
        self.addCleanup(cleanup)
        self.until(ready.exists)
        return child,release,interrupted,result

    def test_graceful_owned_worker_stops_while_companion_and_independent_process_survive(self):
        sentinel=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])
        self.addCleanup(lambda:(sentinel.terminate(),sentinel.wait()))
        child,release,interrupted,result=self.worker()
        self.stop();child.wait(timeout=10)
        self.assertTrue(interrupted.exists())
        self.assertIn('stopped',json.loads(result.read_text())['error'])
        self.assertEqual(task_queue.orchestration_status(self.board_obj())['state'],'stopped')
        self.assertIsNone(sentinel.poll())
        self.assertEqual(self.call('GET','/api/harmony-connection')[0],200)
        self.assertEqual(self.call('GET','/api/observability')[0],200)

    def test_non_exiting_worker_stays_stopping_and_resume_is_refused_until_confirmed(self):
        child,release,interrupted,result=self.worker(slow=True)
        self.stop();self.until(interrupted.exists)
        self.assertIsNone(child.poll())
        self.assertEqual(task_queue.orchestration_status(self.board_obj())['state'],'stopping')
        q=task_queue.QueueStore(self.workflow).load()
        with self.assertRaises(store.StoreError):task_queue.resume_orchestration(self.board_obj(),expected_revision=q['revision'],actor='test',now=te._now())
        release.touch();child.wait(timeout=10)
        self.assertEqual(task_queue.orchestration_status(self.board_obj())['state'],'stopped')

    def test_direct_mcp_updates_and_checkpoints_work_while_stopped_without_fake_runs(self):
        self.stop()
        record={'instance':self.httpd.harmony_connection['instance'],'port':self.port,'project':str(self.repo)} if hasattr(self.httpd,'harmony_connection') else None
        # Native adapter uses this real isolated Companion; discovery itself is not under test.
        connection=self.call('GET','/api/harmony-connection')[1]
        with mock.patch.object(local_mcp,'active_companions',return_value=[connection]):
            card=local_mcp.call_tool('start_task',{'board_instance':connection['instance'],'title':'Direct116 fixture'})
            updated=local_mcp.call_tool('update_task',{'board_instance':connection['instance'],'task_id':card['task_id'],'expected_revision':card['revision'],'stage':'In Progress','next_action':'Direct session remains available'})
            cp=local_mcp.call_tool('get_task_checkpoint',{'board_instance':connection['instance'],'task_id':card['task_id'],'force':True})
        self.assertEqual(updated['stage'],'In Progress');self.assertIn('checkpoint',cp)
        self.assertEqual(self.call('GET',f"/api/board/{card['task_id']}")[1]['card']['board']['next_action'],'Direct session remains available')
        self.assertIsNone(self.call('GET',f"/api/observability/{card['task_id']}")[1]['task'])

class StopBrowser(OwnedWorkers):
    def test_global_stop_button_is_removed_from_the_served_settings(self):
        status, html = self.request('GET', '/')
        self.assertEqual(status, 200)
        text = html.decode()
        self.assertNotIn('id="orchestration-control"', text)
        self.assertIn('id="settings-projects"', text)
        self.assertIn('id="project-discovery"', text)

class ManagedDelivery(OwnedWorkers):
    def test_activation_subprocess_is_interrupted_but_direct_activation_is_not_globally_disabled(self):
        ready=self.repo/'activate-ready';release=self.repo/'activate-release'
        code=f"import pathlib,time;pathlib.Path({str(ready)!r}).touch();time.sleep(30)"
        result={}
        def activation():
            with te.delivery_lock(self.workflow,owner='fixture-delivery') as held:
                task_evidence._delivery_token='fixture-delivery'
                task_evidence._delivery_workflow=self.workflow
                try:result.update(task_evidence.activate([sys.executable,'-c',code],self.repo))
                finally:task_evidence._delivery_token=task_evidence._delivery_workflow=None
        thread=threading.Thread(target=activation);thread.start()
        self.until(ready.exists);self.stop();thread.join(timeout=10)
        self.assertFalse(thread.is_alive());self.assertIn('Orchestration stopped',result['output'])
        self.assertEqual(task_queue.orchestration_status(self.board_obj())['state'],'stopped')
        # Direct local commands are not managed delivery and remain available.
        direct=task_evidence.activate([sys.executable,'-c',"print('direct remains available')"],self.repo)
        self.assertEqual(direct['exit_code'],0)


    def test_corrupt_present_stop_marker_is_fail_closed(self):
        q=task_queue.QueueStore(self.workflow);doc=q.load();doc['orchestration_stop']={};q.write(doc)
        self.assertTrue(orchestration_stop.requested(q.path))
        with self.assertRaises(store.StoreError):q.load()

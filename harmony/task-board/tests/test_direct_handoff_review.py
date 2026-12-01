"""Direct work reaches existing final human Review without authorizing a managed run."""
import hashlib
import json
from pathlib import Path
import unittest
from test_task_lifecycle import LifecycleFixture
from test_task_kickoff import todo_ticket,te,store
from test_approval_bridge import ApprovalFixture

class DirectHandoff(ApprovalFixture):
    def handoff(self):
        self.write(todo_ticket(80,granted=False))
        root=self.repo/'evidence';root.mkdir(exist_ok=True)
        implementation=root/'implementation.md';implementation.write_text('Direct implementation and verification complete')
        source=self.repo/'sample.py';source.write_text('verified source\n')
        review=root/'independent-review.json'
        review.write_text(json.dumps({'source':'independent-review','verdict':'pass','definition_sha':store.definition_sha(self.ticket(80)),
            'files':[{'path':str(source),'sha256':hashlib.sha256(source.read_bytes()).hexdigest(),'mode':source.stat().st_mode & 0o777}]}))
        gs=self.graphs();gs.create('80',correction_ceiling=0,investigators=0,max_concurrency=1)
        gs.transition('80','start','implement');gs.transition('80','complete','implement',evidence=[str(implementation)])
        gs.transition('80','start','review-1');gs.transition('80','complete','review-1',outcome='pass',evidence=[str(review)])
        g=gs.load('80');g.update(source='direct-codex',review_evidence_sha256=hashlib.sha256(review.read_bytes()).hexdigest(),revision=g['revision']+1);gs.write(g)
        return source,review

    def test_human_review_closes_direct_result_without_execution_grant_or_provider_records(self):
        self.handoff();request=self.ask(80)
        card=self.board()[80]
        self.assertEqual(card['meta']['approval'],'pending')
        self.assertEqual(card['status'],'READY')
        self.assertFalse(self.ticket(80)['authorization']['granted'])
        self.assertEqual(te.authorization(self.ticket(80),self.ticket(80)['board']['revision'],'unoffered',te.Ledger(self.workflow,80).load())[0],'unauthorized')
        status,result=self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request))
        self.assertEqual(status,200,result)
        self.assertEqual(self.ticket(80)['status'],'DONE')
        self.assertFalse(self.ticket(80)['authorization']['granted'])
        self.assertEqual(te.authorization(self.ticket(80),self.ticket(80)['board']['revision'],'unoffered',te.Ledger(self.workflow,80).load())[0],'unauthorized')
        self.assertTrue(all(not n['run_ids'] for n in self.graphs().load('80')['nodes']))

    def test_managed_or_mixed_run_graphs_do_not_waive_execution_consent(self):
        self.handoff();gs=self.graphs();g=gs.load('80');g['nodes'][0]['run_ids']=['provider-run'];gs.write(g)
        with self.assertRaises(store.StoreError):store.Board(self.workflow,self.repo).request_approval(80,action='workflow_complete',summary='Review mixed graph',actor='test',now=te._now(),via='test')
        g['nodes'][0]['run_ids']=[];g.pop('source');gs.write(g)
        with self.assertRaises(store.StoreError):store.Board(self.workflow,self.repo).request_approval(80,action='workflow_complete',summary='Review managed graph',actor='test',now=te._now(),via='test')

    def test_reopened_automatic_direct_completion_can_request_real_human_acceptance(self):
        source,review=self.handoff()
        ticket=self.ticket(80);ticket.pop('release_required');self.write(ticket)
        record=json.loads(review.read_text());record['definition_sha']=store.definition_sha(ticket);review.write_text(json.dumps(record))
        gs=self.graphs();graph=gs.load('80');graph['review_evidence_sha256']=hashlib.sha256(review.read_bytes()).hexdigest();gs.write(graph)
        self.board()
        self.assertEqual(self.ticket(80)['status'],'DONE')
        self.assertEqual(self.call('POST','/api/tasks/80/reopen',{'expected_revision':self.ticket(80)['board']['revision']})[0],200)
        request=self.ask(80)
        self.assertEqual(self.ticket(80)['approval_requests'][-1]['state'],'pending')
        self.assertNotEqual(self.ticket(80)['status'],'DONE')
        source.write_text('unreviewed change')
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request))[0],409)
        source.write_text('verified source\n')
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request))[0],200)
        self.assertEqual(self.ticket(80)['status'],'DONE')
        self.assertFalse(self.ticket(80)['authorization']['granted'])

    def test_stale_source_missing_or_changed_review_cannot_be_accepted(self):
        source,review=self.handoff();request=self.ask(80)
        source.write_text('unreviewed change')
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request))[0],409)
        source.write_text('verified source\n');review.unlink()
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request))[0],409)
        self.assertNotEqual(self.ticket(80)['status'],'DONE')

    def test_failed_review_cannot_prepare_human_acceptance(self):
        self.handoff();gs=self.graphs();g=gs.load('80');g['nodes'][1]['outcome']='fail';gs.write(g)
        with self.assertRaises(store.StoreError):store.Board(self.workflow,self.repo).request_approval(80,action='workflow_complete',summary='Review failed work',actor='test',now=te._now(),via='test')

    def test_new_execution_offer_does_not_require_previous_direct_review_to_stay_current(self):
        source,review=self.handoff();ticket=self.ticket(80);ticket['scope']['summary']='New changed scope'
        problems=store.approval_problems('task_execute','task_execute',ticket,self.graphs().load('80'),None)
        self.assertFalse(any('direct review' in p for p in problems),problems)
        self.assertEqual(te.authorization(ticket,ticket['board']['revision'],'unoffered',te.Ledger(self.workflow,80).load())[0],'unauthorized')

    def test_existing_review_control_shows_bound_diff_and_completion_only_terms(self):
        from test_companion_ui import run_browser,CHROME
        import subprocess,os
        if not CHROME:self.skipTest('Chrome unavailable; review-control browser proof did not run')
        source,review=self.handoff()
        def git(*args):return subprocess.check_output(['git','-c','core.hooksPath=/dev/null','-c','commit.gpgsign=false','-c','user.name=Fixture','-c','user.email=fixture@localhost',*args],cwd=self.repo,text=True).strip()
        git('init','-q');git('add','sample.py');git('commit','-qm','isolated review fixture')
        artifact={'kind':'local-commit-review/v1','task_id':80,'base_commit':git('rev-parse','HEAD'),'branch':git('branch','--show-current'),
            'summary':'Direct result ready for human acceptance; no Git operation.','message':'Accept direct result only',
            'files':[{'path':'sample.py','sha256':hashlib.sha256(source.read_bytes()).hexdigest(),'mode':source.stat().st_mode & 0o777}],
            'diff':'diff --git a/sample.py b/sample.py\n+verified source\n','verification':['Isolated passing review fixture'],'limitations':['No model telemetry is invented']}
        raw=json.dumps(artifact,indent=2).encode();digest=hashlib.sha256(raw).hexdigest();folder=self.workflow/'evidence/task-80/commit-review';folder.mkdir(parents=True);(folder/(digest+'.json')).write_bytes(raw)
        request=self.ask(80,'workflow_complete','--content-ref','local-commit-review:'+digest)
        from harmony import project_settings
        board=store.Board(self.workflow,self.repo)
        project_settings.update(board,str(self.repo.resolve()),mode='managed',paused=True,
                                expected_revision=project_settings.load(board)['revision'])
        self.call('POST','/api/setup',{'dismissed':True});self.call('POST','/api/tour',{'status':'skipped'})
        evidence=Path(os.environ.get('HARMONY_BROWSER_EVIDENCE',self.tmp/'browser'));evidence.mkdir(parents=True,exist_ok=True)
        result=run_browser(self,origin=f'http://127.0.0.1:{self.port}',readOnly=True,steps=[
            {'viewport':{'width':1280,'height':900}},{'goto':'#kanban'},
            {'waitFor':"!!document.querySelector('#lanes [data-id=\"80\"] .review-approval:not([hidden])')"},
            {'click':'#lanes [data-id="80"] .review-approval'},
            {'waitFor':"document.querySelector('#inspect .local-commit-review')?.textContent.includes('verified source')",'timeout':15000},
            {'eval':"const text=document.querySelector('#inspect .local-commit-review').textContent;if(!text.includes('This approval performs no Git operation')||text.includes('One local commit')) throw Error('wrong approval scope'); if(!document.querySelector('#inspect [data-decision=approve]:not(:disabled)')) throw Error('acceptance unavailable');"},
            {'screenshot':str(evidence/'direct-review-control.png')}])
        self.assertEqual(result['errors'],[]);self.assertEqual(result['refused'],[])
        (evidence/'direct-review-control-proof.json').write_text(json.dumps(result,indent=2))
        self.assertEqual(self.ticket(80)['approval_requests'][-1]['state'],'pending')
        self.assertFalse(self.ticket(80)['authorization']['granted'])

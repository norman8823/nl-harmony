"""Existing recorder projection and Observability console; fixtures only."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from harmony import execution_log as log
from test_board_observability import BoardFixture
import test_companion_ui as ui
from test_companion_ui import payloads, view, card, done, group, T, jsdom_available


class Projection(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.w=self.root/'workflow';self.r=self.root/'runs'
        (self.w/'executions/5').mkdir(parents=True);self.r.mkdir()
        self.row={'workflow_id':'5-w1','state':'active','started_at':'2026-01-01T00:00:00Z','attempts':[
            {'run_id':'5-w1-write','provider':'claude','at':'2026-01-01T00:00:01Z'},
            {'run_id':'5-w1-review','provider':'codex','at':'2026-01-01T00:01:00Z'}]}
        self.save()
        for a in self.row['attempts']:
            (self.r/(a['run_id']+'.json')).write_text(json.dumps({'run_id':a['run_id'],'task_id':'5'}))

    def save(self): (self.w/'executions/5.json').write_text(json.dumps({'active':self.row}))
    def read(self,cursor=None):return log.payload(self.w,self.r,5,cursor)
    def test_incremental_partial_lines_provider_transition_and_completed_retention(self):
        path=self.r/'5-w1-write.stream.jsonl'
        event={'type':'assistant','message':{'content':[{'type':'text','text':'First output'}]}}
        path.write_text(json.dumps(event)+'\n'+json.dumps(event)[:10])
        self.assertEqual([l['text'] for l in self.read()['lines']],['First output'])
        path.write_text(json.dumps(event)+'\n'+json.dumps({'type':'error','message':'Permission needed'})+'\n')
        (self.r/'5-w1-review.stream.jsonl').write_text(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Reviewed'}})+'\n')
        result=self.read();self.assertEqual([l['source'] for l in result['lines']],['Claude','Claude','Codex'])
        self.assertIn('Permission needed',result['lines'][1]['text'])
        self.row.update(state='completed',updated_at='2026-01-01T00:02:00Z');self.save()
        self.assertEqual(self.read()['elapsed_seconds'],120);self.assertFalse(self.read()['running'])
        self.assertEqual(len(self.read()['lines']),3)

    def test_task_workflow_ownership_private_content_and_missing_output(self):
        path=self.r/'5-w1-write.stream.jsonl'
        path.write_text(json.dumps({'type':'assistant','message':{'content':[{'type':'thinking','thinking':'private'}]}})+'\nmalformed-secret\n')
        self.assertEqual(self.read()['lines'],[])
        self.assertEqual(self.read()['read_health'], {'logs': 2})  # one malformed line and one missing recorded stream
        (self.r/'5-w1-review.json').write_text(json.dumps({'task_id':'6','run_id':'5-w1-review'}))
        (self.r/'5-w1-review.stream.jsonl').write_text(json.dumps({'type':'error','message':'OTHER TASK'})+'\n')
        self.assertEqual(self.read()['lines'],[])
        self.row={'workflow_id':'5-w2','state':'active','attempts':[]};self.save()
        self.assertEqual(self.read()['lines'],[])
        self.assertIsNone(log.payload(self.w,self.r,6)['workflow_id'])

    def test_validation_output_is_bounded_and_symlink_escape_is_refused(self):
        path=self.w/'executions/5/5-w1-validate-abc.log';path.write_text('line\n'*100000)
        result=self.read();self.assertTrue(result['truncated']);self.assertEqual(len(result['lines']),log.MAX_LINES)
        self.assertTrue(all(x['source']=='Coordinator' for x in result['lines']))
        path.unlink();outside=self.root/'secret';outside.write_text('secret\n');path.symlink_to(outside)
        self.assertEqual(self.read()['lines'],[])

    def test_early_eof_during_a_log_read_counts_once(self):
        path = self.r / 'truncated.stream.jsonl'
        path.write_text('line\n')
        info = path.stat()
        health = {}
        with mock.patch.object(log.os, 'fstat', return_value=info):
            path.write_text('')
            self.assertEqual(list(log.retained_lines(path, info.st_size, info.st_dev, info.st_ino, True, health=health)), [])
        self.assertEqual(health, {'logs': 1})

    def test_nested_private_channels_corrupt_metadata_and_unbounded_files_are_unavailable(self):
        path=self.r/'5-w1-write.stream.jsonl'
        events=[{'type':'item.completed','item':{'type':'agent_message','channel':'analysis','text':'private'}},
                {'type':'assistant','message':{'channel':'analysis','content':[{'type':'text','text':'private'}]}}]
        path.write_text(''.join(json.dumps(e)+'\n' for e in events))
        with path.open('a') as out: out.write('['*1500+'0'+']'*1500+'\n')
        self.assertEqual(self.read()['lines'],[])
        self.row.update(state=[],attempts=[None]);self.save()
        self.assertEqual(self.read()['lines'],[])
        ledger=self.w/'executions/5.json';ledger.write_text(' '* (1024*1024+1))
        self.assertIsNone(self.read()['workflow_id'])
        ledger.unlink();ledger.symlink_to(self.root/'outside')
        self.assertIsNone(self.read()['workflow_id'])

    def test_command_log_remains_available_after_completed_provider_result(self):
        stream=self.r/'5-w1-review.stream.jsonl'
        event={'type':'item.started','item':{'id':'cmd1','type':'command_execution','command':'test'}}
        stream.write_text(json.dumps(event)+'\n')
        (self.w/'executions/5/5-w1-review.commands.log').write_text('partial output\n')
        self.assertIn('partial output',' '.join(l['text'] for l in self.read()['lines']))
        event['type']='item.completed';event['item'].update(aggregated_output='partial output',exit_code=0)
        with stream.open('a') as out:out.write(json.dumps(event)+'\n')
        self.row['state']='completed';self.save()
        self.assertTrue(any(l['capture']=='commands' and l['text']=='partial output' for l in self.read()['lines']))

    def test_history_pages_are_complete_stable_under_appends_and_bounded(self):
        first=self.r/'5-w1-write.stream.jsonl'
        event=lambda text: json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':text}]}})+'\n'
        first.write_text(event('\n'.join('first-'+str(n) for n in range(710))))
        second=self.r/'5-w1-review.stream.jsonl'
        second.write_text(event('\n'.join('second-'+str(n) for n in range(710))))
        latest=self.read();self.assertEqual(latest['lines'][-1]['text'],'second-709')
        with first.open('a') as out: out.write(event('appended earlier source'))
        self.row['state']='completed';self.save()
        pages=[latest]
        while pages[0]['older']: pages.insert(0,self.read(pages[0]['older']))
        lines=[line for page in pages for line in page['lines']]
        self.assertEqual([x['text'] for x in lines],['first-'+str(n) for n in range(710)]+['second-'+str(n) for n in range(710)])
        self.assertEqual(len({x['id'] for x in lines}),1420)
        self.assertTrue(all(len(page['lines'])<=300 for page in pages))
        forward=self.read(pages[0]['newer'])
        self.assertEqual(forward['lines'][0]['text'],lines[len(pages[0]['lines'])]['text'])
        first.write_text('short\n')
        self.assertTrue(self.read(latest['older'])['reset'])
        self.assertTrue(self.read('invalid cursor')['reset'])

    def test_real_codex_command_link_completed_detail_and_unavailable_notice(self):
        from harmony import command_tee
        link=self.w/'executions/5/5-w1-review.commands.log'
        target=Path(command_tee._codex_log(str(link)))
        self.addCleanup(lambda: target.parent.rmdir())
        self.addCleanup(lambda: target.unlink(missing_ok=True))
        target.write_text('retained command detail\n'+'x'*6500+'\n')
        self.row['state']='completed';self.save()
        rows=self.read()['lines']
        self.assertEqual(rows[0]['text'],'retained command detail')
        self.assertEqual(''.join(r['text'] for r in rows[1:]),'x'*6500)
        self.assertTrue(all(len(r['text'])<=2000 for r in rows))
        target.unlink()
        self.assertIn('no longer available',self.read()['notice'])

    def test_completed_unterminated_output_is_retained(self):
        path=self.w/'executions/5/5-w1-suite.log';path.write_text('first\nlast without newline')
        self.assertEqual([r['text'] for r in self.read()['lines']],['first'])
        self.row['state']='completed';self.save()
        self.assertEqual([r['text'] for r in self.read()['lines']],['first','last without newline'])



@unittest.skipUnless(jsdom_available(),'jsdom required')
class ConsolePage(BoardFixture):
    page=ui.CompanionPage.page
    def responses(self):
        return payloads([view('5',runs=[done('5-run','claude','writer',T(1,0))],groups=[group('claude','test-model','writer',(10,2,3,4))]),view('6')],[card(5,'In Progress'),card(6,'In Progress')])
    def response(self,task='5',running=True,wid='5-w1',text='writing'):
        return {'body':{'task_id':task,'workflow_id':wid,'running':running,'status':'Running' if running else 'Completed',
                        'elapsed_seconds':None if running else 92,'lines':[{'source':'Claude','text':text}] if text else []}}
    def test_manual_collapse_completion_new_run_and_task_switch(self):
        responses=self.responses();responses['/api/execution-log/5']=self.response();responses['/api/execution-log/6']=self.response('6',wid='6-w1',text='other task')
        shots=self.page('#observability',responses,[{'snapshot':'running'},{'click':'.execution-log summary'},
            {'respond':'/api/execution-log/5','with':self.response(text='more output')},{'eval':'__app.loadObservability()'}, {'snapshot':'manual'},
            {'respond':'/api/execution-log/5','with':self.response(running=False)},{'eval':'__app.loadObservability()'},{'snapshot':'done'},
            {'click':'.execution-log summary'},{'eval':'__app.loadObservability()'},{'snapshot':'expanded'},
            {'select':'#task-select','value':'6'},{'wait':100},{'snapshot':'other'},
            {'select':'#task-select','value':'5'},{'respond':'/api/execution-log/5','with':self.response(wid='5-w2',text='new run')},
            {'eval':'__app.loadObservability()'},{'snapshot':'new'}])
        self.assertTrue(shots['running']['executionLog']['open'])
        self.assertTrue(shots['running']['executionLog']['beforeUsage'])
        self.assertEqual(shots['running']['order'][-2:],['execution-log','usage'])
        self.assertEqual(shots['running']['usage'],shots['done']['usage'])
        self.assertFalse(shots['manual']['executionLog']['open'])
        self.assertFalse(shots['done']['executionLog']['open'])
        self.assertTrue(shots['expanded']['executionLog']['open'])
        self.assertEqual(shots['other']['executionLog']['text'],'[Claude] other task')
        self.assertTrue(shots['new']['executionLog']['open'])
        self.assertEqual(shots['new']['requests'],[])

    def test_default_completion_missing_output_and_late_task_response(self):
        responses=self.responses();responses['/api/execution-log/5']=self.response(text='')
        responses['/api/execution-log/6']=self.response('6',wid='6-w1',text='six')
        shots=self.page('#observability',responses,[{'snapshot':'waiting'},
            {'respond':'/api/execution-log/5','with':self.response(running=False,text='')},{'eval':'__app.loadObservability()'}, {'snapshot':'done'},
            {'respond':'/api/execution-log/5','with':{**self.response(text='stale five'),'delay':200}},
            {'eval':'void __app.loadObservability()'},{'select':'#task-select','value':'6'}, {'wait':300},{'snapshot':'six'}])
        self.assertEqual(shots['waiting']['executionLog']['text'],'Waiting for worker output…')
        self.assertFalse(shots['done']['executionLog']['open'])
        self.assertEqual(shots['done']['executionLog']['text'],'Live activity data unavailable')
        self.assertEqual(shots['six']['executionLog']['text'],'[Claude] six')

    def test_managed_start_selection_manual_override_and_next_workflow(self):
        responses=self.responses()
        responses['/api/execution-log/5']=self.response()
        responses['/api/execution-log/6']=self.response('6',wid='6-w1')
        def board(wid):
            cards=[card(5,'In Progress'),card(6,'In Progress')]
            cards[1]['execution']={'active':True,'state':'running','workflow_id':wid}
            return {'body':{'cards':cards}}
        shots=self.page('#observability',responses,[{'snapshot':'initial'},
            {'respond':'/api/board','with':board('6-w1')},{'eval':'__app.loadObservability()'},{'snapshot':'started'},
            {'select':'#task-select','value':'5'},{'eval':'__app.loadObservability()'},{'snapshot':'manual'},
            {'respond':'/api/board','with':board('6-w2')},{'eval':'__app.loadObservability()'},{'snapshot':'next'}])
        self.assertEqual(shots['initial']['picker']['value'],'5')
        self.assertEqual(shots['started']['picker']['value'],'6')
        self.assertEqual(shots['manual']['picker']['value'],'5')
        self.assertEqual(shots['next']['picker']['value'],'5')

    def test_terminal_scrolling_incremental_history_and_bounded_dom(self):
        responses=self.responses()
        def page(start,end,older=None,newer=None):
            body=self.response()['body']
            body.update(lines=[{'id':str(i),'source':'Claude','text':'line '+str(i)} for i in range(start,end)],older=older,newer=newer)
            return {'body':body}
        responses['/api/execution-log/5']=page(900,1200,'old1')
        responses['/api/execution-log/5?cursor=old1']=page(600,900,'old2','new1')
        responses['/api/execution-log/5?cursor=old2']=page(300,600,'old3','new2')
        responses['/api/execution-log/5?cursor=old3']=page(0,300,None,'new3')
        responses['/api/execution-log/5?cursor=new1']=page(900,1200,'old1')
        responses['/api/execution-log/5?cursor=new2']=page(600,900,'old2','new1')
        responses['/api/execution-log/5?cursor=new3']=page(300,600,'old3','new2')
        geometry="""window.pre=document.querySelector('.execution-log-output');
          Object.defineProperty(pre,'scrollHeight',{get:()=>pre.children.length*20});
          Object.defineProperty(pre,'clientHeight',{get:()=>240});
          let position=0; Object.defineProperty(pre,'scrollTop',{get:()=>position,set:v=>position=Math.max(0,Math.min(v,pre.scrollHeight-240))});
          window.HTMLElement.prototype.getBoundingClientRect=function(){
            const i=this.parentNode===pre ? Number(this.dataset.row)-Number(pre.firstElementChild.dataset.row) : -1;
            return {top:i<0?0:i*20-pre.scrollTop,bottom:i<0?240:(i+1)*20-pre.scrollTop};};
          window.scrollLog=(p)=>{pre.scrollTop=p;pre.dispatchEvent(new Event('scroll'));};
          __app.refreshExecutionLog();"""
        shots=self.page('#observability',responses,[{'eval':geometry},{'snapshot':'latest'},
            {'eval':'scrollLog(1000)'},{'respond':'/api/execution-log/5','with':page(920,1220,'old1')},
            {'eval':'__app.loadObservability()'},{'snapshot':'reading'},
            {'eval':'scrollLog(999999)'},{'wait':80},{'snapshot':'resumed'},
            {'respond':'/api/execution-log/5','with':page(900,1200,'old1')},{'eval':'__app.refreshExecutionLog()'},
            {'respond':'/api/execution-log/5','with':{**page(900,1200,'old1'),'delay':150}},
            {'eval':'void __app.refreshExecutionLog(); scrollLog(0)'},{'wait':220},{'snapshot':'prepend'},
            {'eval':'scrollLog(0)'},{'wait':80},{'eval':'scrollLog(0)'},{'wait':80},{'snapshot':'beginning'},
            {'eval':'scrollLog(999999)'},{'wait':80},{'snapshot':'forward'}])
        self.assertEqual(shots['latest']['executionLog']['scrollTop'],5760)
        self.assertEqual(shots['reading']['executionLog']['scrollTop'],1000)
        self.assertNotIn('line 1219',shots['reading']['executionLog']['text'])
        self.assertEqual(shots['resumed']['executionLog']['scrollTop'],5760)
        self.assertIn('line 1219',shots['resumed']['executionLog']['text'])
        self.assertEqual(shots['prepend']['executionLog']['scrollTop'],6000)
        self.assertTrue(shots['beginning']['executionLog']['text'].startswith('[Claude] line 0'))
        self.assertEqual(shots['beginning']['executionLog']['rows'],900)
        self.assertLessEqual(shots['forward']['executionLog']['rows'],900)
        self.assertIn('line 1199',shots['forward']['executionLog']['text'])
        self.assertNotIn('Earlier captured output omitted',shots['beginning']['executionLog']['text'])

    def test_new_managed_workflow_follows_saved_previous_selection(self):
        responses=self.responses()
        responses['/api/execution-log/5']=self.response()
        responses['/api/execution-log/6']=self.response('6',wid='6-w1')
        def board(task,wid,state='running'):
            cards=[card(5,'In Progress'),card(6,'In Progress')]
            cards[task-5]['execution']={'active':True,'state':state,'workflow_id':wid}
            return {'body':{'cards':cards}}
        responses['/api/board']=board(6,'6-w1','pending')
        shots=self.page('#observability',responses,[{'snapshot':'started'},
            {'respond':'/api/board','with':board(6,'6-w1')},{'eval':'__app.loadObservability()'},{'snapshot':'running'},
            {'respond':'/api/board','with':board(5,'5-w2')},{'eval':'__app.loadObservability()'},{'snapshot':'next'}],
            storage={'harmony.observability.task':'5'})
        self.assertEqual(shots['started']['picker']['value'],'6')
        self.assertEqual(shots['running']['picker']['value'],'6')
        self.assertEqual(shots['next']['picker']['value'],'5')

    def test_completed_task_switch_initially_positions_latest(self):
        responses=self.responses()
        responses['/api/execution-log/5']=self.response()
        responses['/api/execution-log/6']=self.response('6',False,'6-w1','completed output')
        geometry="""Object.defineProperty(window.HTMLElement.prototype,'scrollHeight',{get:()=>1000});
          Object.defineProperty(window.HTMLElement.prototype,'clientHeight',{get:()=>240});"""
        shots=self.page('#observability',responses,[{'eval':geometry},{'select':'#task-select','value':'6'},
            {'snapshot':'collapsed'},{'click':'.execution-log summary'},{'snapshot':'expanded'}])
        self.assertFalse(shots['collapsed']['executionLog']['open'])
        self.assertTrue(shots['expanded']['executionLog']['open'])
        self.assertEqual(shots['expanded']['executionLog']['scrollTop'],1000)
        self.assertIn('completed output',shots['expanded']['executionLog']['text'])

    def test_completed_managed_history_remains_selectable_during_direct_work(self):
        responses=self.responses()
        completed=card(7,'Done',status='DONE')
        completed['execution']={'active':False,'state':'completed','workflow_id':'7-w1'}
        responses['/api/board']['body']['cards'].append(completed)
        responses['/api/execution-log/7']=self.response('7',False,'7-w1','retained completed output')
        shots=self.page('#observability',responses,[{'snapshot':'active'},
            {'select':'#task-select','value':'7'},{'snapshot':'history'},{'eval':'__app.loadObservability()'},
            {'snapshot':'refresh'}])
        self.assertEqual(shots['active']['picker']['value'],'5')
        self.assertIn(['7','#7'],shots['active']['picker']['options'])
        self.assertEqual(shots['history']['picker']['value'],'7')
        self.assertEqual(shots['refresh']['picker']['value'],'7')
        self.assertIn('retained completed output',shots['history']['executionLog']['text'])
        self.assertFalse(shots['history']['executionLog']['open'])

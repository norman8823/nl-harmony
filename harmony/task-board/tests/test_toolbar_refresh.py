"""Compact existing controls and honest read-only refresh recovery; no real queue actions."""
import json
import os
from pathlib import Path
import subprocess
import unittest
from test_companion_ui import (JSDOM,NODE_PATH,HARNESS,CHROME,run_browser,payloads,card,view)

STATIC=Path(__file__).parents[1]/'static'
STOP='Stops the automated multi-agent workflow and pauses the queue.'
RESUME='Resumes the automated multi-agent workflow and allows queued tasks to start.'

def queue(state='idle',revision=1):
    return {'revision':revision,'entries':[],'current':None,'orchestration':{
        'state':state,'can_stop':state=='idle','can_resume':state in ('stopped','paused'),'reasons':[]}}

def projects(paused=False, revision=1):
    return {'revision': revision, 'projects': [{'path': '/opt/fixture/repo', 'name': 'repo',
            'mode': 'managed', 'paused': paused, 'chosen': True, 'execution_configured': True}], 'removed': []}

def responses():
    r=payloads([view('7'),view('8')],[card(7,'In Progress'),card(8,'In Progress')])
    r.update({'/api/queue':{'body':{'ok':True,'queue':queue()}},
        '/api/setup':{'body':{'ready':True,'dismissed':True,'checks':[]}},
        '/api/tour':{'body':{'status':'completed'}},
        '/api/mcp-status':{'body':{'state':'connected','clients':1}}})
    return r

@unittest.skipUnless(JSDOM,'jsdom unavailable')
class ToolbarRefresh(unittest.TestCase):
    def page(self,steps,r=None):
        r=responses() if r is None else r
        r['/tour-card-fixtures.json']={'body':json.loads((STATIC/'tour-card-fixtures.json').read_text())}
        x={'html':(STATIC/'index.html').read_text(),'script':(STATIC/'app.js').read_text(),
            'hash':'#kanban','responses':r,'fakeTimers':True,'steps':[{**step,'eval':'(async()=>{'+step['eval']+'})()'} if 'eval' in step else step for step in steps]}
        p=subprocess.run(['node',str(HARNESS)],input=json.dumps(x),capture_output=True,text=True,
            env={**os.environ,'NODE_PATH':NODE_PATH},timeout=45)
        self.assertEqual(p.returncode,0,p.stderr);out=json.loads(p.stdout);self.assertEqual(out['errors'],[])
        return out

    def test_same_header_control_tracks_controller_transitions(self):
        r = responses()
        r['/api/projects'] = {'body': projects()}
        for c in r['/api/board']['body']['cards']: c['project_path'] = '/opt/fixture/repo'
        out = self.page([
            {'eval': "window.control=document.getElementById('setup-open');if(!control.closest('header')||document.getElementById('orchestration-control'))throw Error('Current header controls');"},
            {'click': '#tab-observability'},
            {'click': '#setup-open'},
            {'respond': '/api/projects:POST', 'with': {'body': projects(True, 2)}},
            {'click': '.settings-project-controls button'},
            {'eval': "if(document.querySelector('.settings-project-controls button').textContent!=='Resume'||control!==document.getElementById('setup-open'))throw Error('Pause state or header changed');"},
            {'respond': '/api/projects:POST', 'with': {'body': projects(False, 3)}},
            {'click': '.settings-project-controls button'},
            {'eval': "if(document.querySelector('.settings-project-controls button').textContent!=='Pause')throw Error('Resume state');"},
            {'snapshot': 'last'}], r)
        writes = out['snapshots']['last']['requests']
        self.assertEqual([r['path'] for r in writes], ['/api/projects', '/api/projects'])
        self.assertEqual([r['body']['paused'] for r in writes], [True, False])

    def test_failed_refresh_automatically_recovers_without_resetting_focus_or_input(self):
        self.page([
            {'eval':"document.getElementById('show-archived').focus();window.cardBefore=document.querySelector('[data-id=\"7\"]');"},
            {'respond':'/api/board','with':{'status':503,'body':{'error':'fixture unavailable'}}},
            {'eval':"await __app.refreshLive();const notice=document.getElementById('updates-status');if(notice.hidden||notice.parentElement.id!=='tasks-feedback')throw Error('Failure missing from toolbar');if(document.activeElement.id!=='show-archived'||cardBefore!==document.querySelector('[data-id=\"7\"]'))throw Error('Reader reset');"},
            {'respond':'/api/board','with':responses()['/api/board']},
            {'eval':"await __app.refreshLive();if(!document.getElementById('updates-status').hidden)throw Error('Polling did not recover automatically');"},
            {'click':'#updates-retry'},{'wait':60},
            {'eval':"if(!document.getElementById('updates-status').hidden)throw Error('Recovery not cleared');"},
            {'respond':'/api/board','with':{'body':{**responses()['/api/board']['body'],'cards':[card(7,'Done','DONE')]}}},
            {'eval':"await __app.refreshLive();if(document.querySelector('[data-id=\"7\"]').dataset.stage!=='Done')throw Error('Polling not restored');"}])

    def test_first_load_and_repeated_polls_preserve_cards_counts_and_reader(self):
        r=responses()
        board=r['/api/board']['body']
        archived=card(9,'Done','DONE')
        archived['board']['archived']=True
        board['cards'].append(archived)
        r['/api/board']['delay']=160
        changed={**board,'cards':[card(6,'In Progress'), *board['cards']]}
        out=self.page([
            {'eval':"if(document.getElementById('board-loading').hidden)throw Error('Initial loading absent');"},
            {'wait':180},
            {'eval':"""const loading=document.getElementById('board-loading');
                if(!loading.hidden||!document.getElementById('status').hidden||
                    !document.getElementById('board-refreshed').dateTime)throw Error('Healthy feedback or timestamp');
                if(document.querySelector('.lane[data-stage="In Progress"] .count').textContent!=='2'||
                    document.getElementById('show-archived').textContent!=='Archived (1)')throw Error('Missing counts');
                window.before=document.querySelector('#lanes .card[data-id="8"]');
                before.querySelector('[data-inspect="8"]').focus();
                window.mutations=new MutationObserver(()=>{window.feedbackChanged=true;});
                mutations.observe(document.getElementById('tasks-feedback'),{attributes:true,childList:true,subtree:true});"""},
            {'respond':'/api/board','with':{'body':board}},
            {'eval':"""for(let i=0;i<3;i++)await __app.refreshLive();
                if(window.feedbackChanged||!before.isConnected||document.activeElement.dataset.inspect!=='8')
                    throw Error('Unchanged polling disturbed the board');"""},
            {'respond':'/api/board','with':{'body':changed,'delay':160}},
            {'eval':"""const pending=__app.refreshLive();
                if(!before.isConnected||!document.getElementById('board-loading').hidden)throw Error('Cards replaced during fetch');
                await pending;
                if(document.activeElement.dataset.inspect!=='8'||!document.querySelector('#lanes .card[data-id="6"]'))
                    throw Error('Changed poll lost card focus or data');"""},
            {'click':'#show-archived'},
            {'eval':"""await __app.refreshLive();
                if(!document.querySelector('.archive-view .card[data-id="9"]'))throw Error('Archived selection lost');"""},
            {'snapshot':'last'}],r)
        self.assertGreaterEqual(out['snapshots']['last']['fetches']['/api/board'],6)

    def test_changed_poll_preserves_queue_disclosure_and_active_draft(self):
        r=responses()
        board=r['/api/board']['body']
        q=queue()
        entry={'task_id':7,'title':'Fixture','position':1,'reason':'Fixture','approval':{
            'id':'fixture','action':'task_execute','delivery':{'url':'http://localhost:8766'}}}
        q['entries']=[entry]
        board['queue']=q
        changed={**board,'cards':[card(6,'Next'), *board['cards']]}
        self.page([
            {'eval':"document.querySelector('.exec-queue-delivery-terms').open=true;"},
            {'click':'.exec-queue-approval [data-decision="request_changes"]'},
            {'type':'#feedback-fixture','text':'Keep this draft'},
            {'respond':'/api/board','with':{'body':changed}},
            {'eval':"""window.draft=document.getElementById('feedback-fixture');
                draft.setSelectionRange(1,5);
                await __app.refreshLive();
                if(document.activeElement!==draft||draft.value!=='Keep this draft'||draft.selectionEnd!==5)
                    throw Error('Draft changed during polling');
                draft.blur();
                await __app.refreshLive();
                if(document.getElementById('feedback-fixture').value!=='Keep this draft'||
                    !document.querySelector('.exec-queue-delivery-terms').open||
                    !document.querySelector('#lanes .card[data-id="6"]'))throw Error('Updated board lost disclosure or draft');"""}],r)

    def test_hidden_tab_and_tour_suspend_without_reporting_failure(self):
        self.page([
            {'respond':'/api/board','with':{'fail':True}},
            {'eval':"Object.defineProperty(document,'hidden',{configurable:true,value:true});await __app.refreshLive();if(!document.getElementById('updates-status').hidden)throw Error('Hidden tab false failure');Object.defineProperty(document,'hidden',{configurable:true,value:false});"},
            {'eval':"document.getElementById('product-tour').open=true;await __app.refreshLive();if(!document.getElementById('updates-status').hidden)throw Error('Tour false failure');document.getElementById('product-tour').open=false;await __app.refreshLive();if(document.getElementById('updates-status').hidden)throw Error('Real failure absent');"}])

    def test_observability_failure_preserves_selection_and_loaded_content(self):
        r = responses()
        r['/api/execution-log/8'] = {'body': {'task_id': '8', 'workflow_id': '8-w1', 'running': True,
            'status': 'Running', 'elapsed_seconds': None,
            'lines': [{'source': 'Claude', 'text': 'Retained fixture output'}]}}
        self.page([
            {'click':'#tab-observability'},{'select':'#task-select','value':'8'},
            {'eval':"await __app.refreshExecutionLog();window.beforeTask=document.getElementById('task-select').value;window.beforeConsole=document.querySelector('.execution-log');window.beforeInspect=document.querySelector('#overview a[href=\"#inspect/8\"]').getAttribute('href');if(!beforeConsole.textContent.includes('Retained fixture output'))throw Error('Fixture output not loaded');"},
            {'respond':'/api/board','with':{'fail':True}},{'respond':'/api/observability','with':{'fail':True}},
            {'eval':"await __app.refreshLive();const text=document.getElementById('overview').textContent;if(beforeTask!=='8'||document.getElementById('task-select').value!==beforeTask||!text.includes('Task #8')||!text.includes('Execution status unknown'))throw Error('Selection reset or stale running status');if(document.querySelector('.execution-log')!==beforeConsole||!beforeConsole.textContent.includes('Retained fixture output')||document.querySelector('#overview a[href=\"#inspect/8\"]').getAttribute('href')!==beforeInspect)throw Error('Retained output or task link lost');"},
            {'respond':'/api/board','with':responses()['/api/board']},{'respond':'/api/observability','with':responses()['/api/observability']},
            {'click':'#updates-retry'},{'wait':60},
            {'eval':"if(!document.getElementById('updates-status').hidden||document.getElementById('task-select').value!=='8')throw Error('Recovery reset selection');"}], r)

@unittest.skipUnless(CHROME,'headless browser unavailable')
class ToolbarRendered(unittest.TestCase):
    def test_header_placement_tooltips_and_independent_board_recovery(self):
        files={'/'+p.name:p.read_text() for p in STATIC.iterdir() if p.suffix in ('.html','.js','.css','.json')}
        evidence=Path(os.environ.get('HARMONY_BROWSER_EVIDENCE','.workflow/evidence/task-118/browser'))
        evidence.mkdir(parents=True,exist_ok=True)
        for width in (1280,390):
            r=responses()
            r['/api/projects'] = {'body': projects()}
            for c in r['/api/board']['body']['cards']: c['project_path'] = '/opt/fixture/repo'
            out=run_browser(self,static=files,responses=r,steps=[
                {'viewport':{'width':width,'height':900}}, {'goto':'#observability'},
                {'waitFor': "!!document.getElementById('setup-open')"},
                {'eval': """window.control=document.getElementById('setup-open');
                    window.checkPlacement=()=>{
                        const button=control.getBoundingClientRect();
                        const tour=document.getElementById('tour-open').getBoundingClientRect();
                        if(!control.closest('header')||button.right>tour.left||Math.abs(button.top-tour.top)>1||
                           document.documentElement.scrollWidth>innerWidth||document.getElementById('orchestration-control'))
                            throw Error('Header placement/overflow/retired control');
                    };checkPlacement();window.controlPosition=control.getBoundingClientRect().toJSON();
                    control.focus();if(document.activeElement!==control||control.textContent!=='Settings')throw Error('Accessible Settings');"""},
                {'click':'#tab-kanban'}, {'waitFor': "!!document.querySelector('#lanes .card')"}, {'eval': 'checkPlacement();'},
                {'click':'#setup-open'},
                {'waitFor': "!!document.querySelector('.settings-project-controls button')"},
                {'eval': "if(document.querySelector('.settings-project-controls button').getAttribute('aria-label')!=='Pause repo managed workflows')throw Error('Accessible pause');"},
                {'respond':'/api/projects:POST','with':{'body':projects(True,2)}},
                {'click':'.settings-project-controls button'},
                {'waitFor': "document.querySelector('.settings-project-controls button')?.textContent==='Resume'"},
                {'eval': "if(document.querySelector('.settings-project-controls button').getAttribute('aria-label')!=='Resume repo managed workflows')throw Error('Accessible resume');"},
                {'screenshot':str((evidence/f'{width}-settings-paused.png').resolve())},
                {'respond':'/api/projects:POST','with':{'body':projects(False,3)}},
                {'click':'.settings-project-controls button'},
                {'waitFor': "document.querySelector('.settings-project-controls button')?.textContent==='Pause'"},
                {'click':'#setup-dismiss'}, {'click':'#tab-kanban'},
                {'eval': "checkPlacement();if(control!==document.getElementById('setup-open')||control.getBoundingClientRect().x!==controlPosition.x)throw Error('Header moved');"},
                {'respond':'/api/board','with':{'status':503,'body':{'error':'fixture unavailable'}}},
                {'eval':'refreshLive()'}, {'waitFor': "!document.getElementById('updates-status').hidden"},
                {'eval': "checkPlacement();if(document.getElementById('updates-status').parentElement.id!=='tasks-feedback'||!document.querySelector('#lanes .card'))throw Error('Board feedback/data lost');"},
                {'respond':'/api/board','with':r['/api/board']}, {'click':'#updates-retry'},
                {'waitFor': "document.getElementById('updates-status').hidden"},
                {'eval': "if(getComputedStyle(document.getElementById('tasks-feedback')).display!=='none')throw Error('Recovery spacing');"},
                *([
                    {'eval': "window.scrollTo(0,120);window.scrollBefore=scrollY;if(scrollBefore<50)throw Error('Narrow fixture did not scroll');"},
                    {'respond':'/api/board','with':{'body':{**r['/api/board']['body'], 'cards':[*r['/api/board']['body']['cards'],{**card(9,'In Progress'),'project_path':'/opt/fixture/repo'}]}}},
                    {'eval': "(async()=>{await refreshLive();if(scrollY!==scrollBefore||!document.querySelector('#lanes .card[data-id=\"9\"]'))throw Error('Poll moved reader');})()"},
                ] if width==390 else [])])
            self.assertEqual(out['errors'],[])
            self.assertEqual(out['refused'],[])

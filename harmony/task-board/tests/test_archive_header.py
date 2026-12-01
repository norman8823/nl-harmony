"""Presentation-only archive entry; real browser, canned API, no production mutations."""
import copy
import json
from pathlib import Path
import unittest
from test_companion_ui import CHROME,run_browser,payloads,card,view

@unittest.skipUnless(CHROME,'headless browser unavailable')
class ArchiveHeader(unittest.TestCase):
    def test_header_counts_individual_archive_restore_and_responsive_fit(self):
        static=Path(__file__).parents[1]/'static';files={'/'+p.name:p.read_text() for p in static.iterdir() if p.suffix in ('.html','.js','.css','.json')}
        a=card(1,'Done','DONE');b=card(2,'Done','DONE');archived=card(4,'Done','DONE');archived['board']['archived']=True
        after=copy.deepcopy(a);after['board'].update(archived=True,revision=1)
        restored=copy.deepcopy(a);restored['board'].update(archived=False,revision=2)
        r=payloads([view('7')],[a,b,card(7,'In Progress'),archived])
        r.update({'/api/queue':{'body':{'queue':{'revision':1,'orchestration':{'state':'paused','can_stop':True,'can_resume':False}}}},
            '/api/setup':{'body':{'ready':True,'dismissed':True,'checks':[]}},'/api/tour':{'body':{'status':'completed'}},
            '/api/mcp-status':{'body':{'state':'connected','clients':1}},
            '/api/tasks/1/archive:POST':{'body':{'card':after}},'/api/tasks/1/restore:POST':{'body':{'card':restored}}})
        evidence=Path('.workflow/evidence/task-120/browser').resolve();evidence.mkdir(parents=True,exist_ok=True)
        for width in (1280,390):
            result=run_browser(self,static=files,responses=r,steps=[{'viewport':{'width':width,'height':900}},
                {'goto':'#observability'},{'click':'#tab-kanban'},
                {'waitFor':"!!document.querySelector('.lane[data-stage=\"Done\"] .lane-head #show-archived')"},
                {'eval':"(()=>{const head=document.querySelector('.lane[data-stage=\"Done\"] .lane-head');if(head.querySelector('.count').textContent!=='2'||head.querySelector('button').textContent!=='Archived (1)')throw Error('counts conflated');if(document.querySelectorAll('#show-archived').length!==1||document.querySelector('#tasks-actions #show-archived')||document.getElementById('archive-done'))throw Error('duplicate/bulk entry');const b=head.querySelector('button').getBoundingClientRect(),h=head.getBoundingClientRect();if(b.right>h.right||b.bottom>h.bottom||document.documentElement.scrollWidth>innerWidth)throw Error('header overflow');})()"},
                {'screenshot':str(evidence/f'{width}-done-header.png')},
                {'click':'#lanes [data-id="1"] .archive'},
                {'waitFor':"document.getElementById('show-archived').textContent==='Archived (2)'"},
                {'eval':"if(document.querySelector('.lane[data-stage=\"Done\"] .count').textContent!=='1')throw Error('Done count stale');"},
                {'click':'#show-archived'},{'waitFor':"!!document.querySelector('.lane[data-stage=\"Archived\"] [data-id=\"1\"]')"},
                {'click':'#lanes [data-id="1"] .archive'},
                {'waitFor':"!document.querySelector('#lanes [data-id=\"1\"]')"},
                {'click':'#show-archived'},{'waitFor':"document.getElementById('show-archived').textContent==='Archived (1)'"},
                {'eval':"if(document.querySelector('.lane[data-stage=\"Done\"] .count').textContent!=='2'||!document.querySelector('#lanes [data-id=\"1\"] .archive:not([hidden])'))throw Error('restore/card Archive lost');"}])
            self.assertEqual(result['errors'],[]);self.assertEqual(result['refused'],[])
            (evidence/f'{width}-proof.json').write_text(json.dumps(result,indent=2)+'\n')

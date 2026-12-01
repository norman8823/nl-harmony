"""Recovery through the existing interval, without reload or approval actions."""
import copy
import unittest
import test_toolbar_refresh as toolbar
from test_companion_ui import card

class KanbanLiveRefresh(unittest.TestCase):
    page = toolbar.ToolbarRefresh.page
    def test_interval_recovers_from_restart_and_applies_blocked_then_done(self):
        r=toolbar.responses(); blocked=card(7,'Blocked','IMPLEMENTING')
        blocked['board']['next_action']='Restore validation environment'
        blocked.setdefault('meta', {})['next_action']={'value':'Restore validation environment','source':'board'}
        done=card(7,'Done','DONE')
        changed=lambda c:{'body':{**r['/api/board']['body'],'cards':[c,card(8,'In Progress')]}}
        self.page([
            {'respond':'/api/board','with':{'fail':True}},
            {'eval':'await __tick(3000);'},
            {'respond':'/api/board','with':changed(blocked)},
            {'eval':'''await __tick(3000);const c=document.querySelector('.card[data-id="7"]');
                if(c.dataset.stage!=='Blocked'||!c.textContent.includes('Restore validation environment'))throw Error('Stale blocker');
                if(!document.getElementById('updates-status').hidden)throw Error('Restart did not recover');'''},
            {'respond':'/api/board','with':changed(done)},
            {'eval':'''await __tick(3000);if(document.querySelector('.card[data-id="7"]').closest('.lane').dataset.stage!=='Done')throw Error('Stale completion');'''}],r)

    def test_foreground_recovers_after_hidden_backend_transition(self):
        r=toolbar.responses(); changed=copy.deepcopy(r['/api/board']);changed['body']['cards']=[card(7,'Done','DONE')]
        self.page([
            {'eval':"Object.defineProperty(document,'hidden',{configurable:true,value:true});"},
            {'respond':'/api/board','with':changed},
            {'eval':'''await __tick(3000);if(document.querySelector('.card[data-id="7"]').dataset.stage==='Done')throw Error('Hidden polled');
                Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));'''},
            {'wait':100},
            {'eval':'''if(document.querySelector('.card[data-id="7"]').dataset.stage!=='Done')throw Error('Foreground stale');'''}],r)

    def test_failed_unrelated_endpoint_does_not_freeze_board_or_editor(self):
        r=toolbar.responses();changed=copy.deepcopy(r['/api/board']);changed['body']['cards']=[card(7,'Done','DONE')]
        self.page([
            {'respond':'/api/queue','with':{'status':503,'body':{'error':'restarting'}}},
            {'eval':'await __tick(3000);document.getElementById("editor").open=true;'},
            {'respond':'/api/board','with':changed},
            {'eval':'''await __tick(3000);if(document.querySelector('.card[data-id="7"]').dataset.stage!=='Done')throw Error('Unrelated failure latched board');
                if(!document.getElementById('editor').open)throw Error('Editor closed');'''}],r)

    def test_inspect_unchanged_cache_is_invalidated_by_outage(self):
        r=toolbar.responses()
        r['/api/inspect/7']={'body':{'report':{'task_id':7,'runs':[],'gaps':[]}}}
        r['/api/tasks/7/readiness']={'body':{'readiness':{'ready':False,'requirements':[],'checks':[]}}}
        original=copy.deepcopy(r['/api/observability'])
        self.page([
            {'click':'[data-inspect="7"]'}, {'wait':100},
            {'eval':'''await __app.loadInspect({poll:true});window.reportBefore=document.getElementById('inspect-body').innerHTML;'''},
            {'respond':'/api/observability','with':{'fail':True}},
            {'eval':'''await __tick(3000);if(!document.getElementById('inspect-meta').textContent.includes('Could not refresh'))throw Error('Outage absent');'''},
            {'respond':'/api/observability','with':original},
            {'eval':'''await __tick(3000);if(!document.getElementById('inspect-meta').textContent.startsWith('Page refreshed'))throw Error('Unchanged shortcut hid recovery');
                if(!document.getElementById('updates-status').hidden)throw Error('Recovered dependency still failed');'''}],r)

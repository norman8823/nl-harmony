"""Content-bound existing commit approvals; isolated Git/store/browser only, no user consent."""
import hashlib
import json
import subprocess
from pathlib import Path
from unittest import mock
import unittest

from test_task_lifecycle import LifecycleFixture, graph_ticket
from test_companion_ui import CHROME, run_browser
from harmony import local_mcp, task_branches


class LocalCommitReview(LifecycleFixture):
    def setUp(self):
        super().setUp()
        self.git('init', '-q')
        (self.repo / 'demo.txt').write_text('before\n')
        self.git('add', 'demo.txt')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'fixture base')
        (self.repo / 'demo.txt').write_text('after\n')
        self.write(graph_ticket(5, release_required=True, authorization={'granted': True}, board={'stage': 'Blocked', 'revision': 1}))
        self.run_graph(5, finish_release=False)
        self.request('POST','/api/setup',{'dismissed':True})
        self.request('POST','/api/tour',{'status':'skipped'})
        self.artifact = dict(kind='local-commit-review/v1', task_id=5,
            base_commit=self.git('rev-parse', 'HEAD'), branch=self.git('rev-parse', '--abbrev-ref', 'HEAD'),
            summary='Review the isolated text change', message='Apply reviewed fixture change',
            files=[dict(path='demo.txt', sha256=hashlib.sha256(b'after\n').hexdigest(), mode=0o644)],
            diff=self.git('diff', '--', 'demo.txt'), verification=['Controlled verification passed'],
            limitations=['Simulated provider; no model called'])
        raw=(json.dumps(self.artifact,sort_keys=True,indent=2)+'\n').encode()
        digest=hashlib.sha256(raw).hexdigest()
        self.artifact_path=self.workflow/'evidence/task-5/commit-review'/(digest+'.json')
        self.artifact_path.parent.mkdir(parents=True)
        self.artifact_path.write_bytes(raw)
        status, result=self.call('POST','/api/tasks/5/approval/request',dict(
            action='commit',summary='One scoped local fixture commit only',content_ref='local-commit-review:'+digest))
        self.assertIn(status,(200,201),result)
        self.request_row=result['request']

    def git(self,*args):
        return subprocess.check_output(['git','-C',str(self.repo),*args],text=True).strip()

    def decide(self,decision):
        r=self.request_row
        return self.call('POST','/api/tasks/5/approval/decide',dict(request_id=r['id'],action='commit',
            gate_id=r['gate_id'],binding=r['binding_token'],decision=decision))

    def test_review_endpoint_reads_exact_diff_and_rejects_unknown_identity(self):
        status,data=self.call('GET','/api/tasks/5/approval/'+self.request_row['id']+'/review')
        self.assertEqual(status,200,data); self.assertTrue(data['current'])
        self.assertIn('+after',data['review']['diff'])
        self.assertEqual(data['review']['files'][0]['path'],'demo.txt')
        self.assertIn('does not wake an idle Codex',data['handoff'])
        self.assertEqual(self.call('GET','/api/tasks/5/approval/other/review')[0],404)

    def test_changed_content_blocks_approval_and_tampered_artifact_fails_closed(self):
        (self.repo/'demo.txt').write_text('new unreviewed content\n')
        status,result=self.decide('approve')
        self.assertEqual(status,409,result)
        self.assertNotIn('commit_granted',self.ticket(5)['authorization'])
        self.artifact_path.write_text('{}')
        self.assertEqual(self.call('GET','/api/tasks/5/approval/'+self.request_row['id']+'/review')[0],409)

    def test_isolated_approval_records_only_commit_and_mcp_reads_it_without_execution(self):
        before=self.git('rev-parse','HEAD')
        status,result=self.decide('approve');self.assertEqual(status,200,result)
        self.assertTrue(self.ticket(5)['authorization']['commit_granted'])
        for grant in ('merge_granted','publish_granted','release_granted'):
            self.assertNotIn(grant,self.ticket(5)['authorization'])
        self.assertEqual(self.git('rev-parse','HEAD'),before)
        self.assertIsNone(self.ticket(5).get('execution'))
        with mock.patch.object(local_mcp,'active_companions',return_value=[dict(instance='fixture',
                port=self.port,project=str(self.repo))]):
            linked=local_mcp.call_tool('start_task',dict(task_id=5,board_instance='fixture'))
            listing=local_mcp.call_tool('list_tasks',dict(board_instance='fixture'))
            visible=next(t for t in listing['tasks'] if t['task_id']==5)
            approved=next(a for a in visible['approvals'] if a['id']==self.request_row['id'])
            self.assertEqual(approved['binding_token'],self.request_row['binding_token'])
            self.assertEqual(approved['effective_state'],'approved')
        request=next(r for r in linked['context']['authority']['approvals'] if r['id']==self.request_row['id'])
        self.assertEqual(request['effective_state'],'approved')
        self.assertEqual(task_branches.local_commit_review(self.httpd.board,5,self.request_row)['current'],True)

    def test_new_pending_review_takes_priority_over_older_approved_commit(self):
        self.assertEqual(self.decide('approve')[0],200)
        status,result=self.call('POST','/api/tasks/5/approval/request',dict(action='commit',
            summary='Review revised candidate',content_ref=self.request_row['content_ref']))
        self.assertIn(status,(200,201),result)
        status,data=self.call('GET','/api/board/5')
        self.assertEqual(status,200)
        self.assertIn('Approval pending',data['card']['meta']['gate']['value'])
        self.assertNotIn('Execution pending',data['card']['meta']['gate']['value'])

    @unittest.skipUnless(CHROME,'actual Chrome required')
    def test_browser_review_button_and_isolated_decision_desktop_narrow(self):
        for width in (1280,390):
            # Defer in the isolated fixture proves the real handler without granting consent.
            if width==390:
                status,result=self.call('POST','/api/tasks/5/approval/request',dict(action='commit',
                    summary='One scoped local fixture commit only',content_ref=self.request_row['content_ref']))
                self.assertIn(status,(200,201),result);self.request_row=result['request']
            result=run_browser(self,origin=f'http://127.0.0.1:{self.port}',steps=[
                {'viewport':{'width':width,'height':844}},{'goto':'#kanban'},
                {'waitFor':"document.querySelector('#lanes [data-id=\"5\"] .review-approval:not([hidden])')"},
                {'eval':"const b=document.querySelector('#lanes [data-id=\"5\"] .review-approval');if(b.textContent!=='Review changes') throw Error('wrong button');b.click();"},
                {'waitFor':"document.querySelector('.local-commit-review pre') && !document.querySelector('[data-action=commit] [data-decision=approve]').disabled"},
                {'eval':"if(document.querySelector('[data-action=commit] [data-decision=approve]').textContent!=='Approve local commit') throw Error('wrong approval scope');if(!document.querySelector('.local-commit-review').textContent.includes('Controlled verification passed')) throw Error('missing current proof');document.querySelector('.local-commit-review details').open=true;"},
                {'eval':"if(!document.querySelector('.local-commit-review pre').textContent.includes('+after')) throw Error('diff missing');"},
                {'click':'[data-action=commit] [data-decision=defer]'},
                {'waitFor':"document.querySelector('.approval-result')?.textContent.includes('Deferred')"},
                {'eval':"if(document.documentElement.scrollWidth>innerWidth) throw Error('overflow');"},
            ])
            self.assertEqual(result['errors'],[])
            self.assertEqual(next(r for r in self.ticket(5)['approval_requests'] if r['id']==self.request_row['id'])['state'],'deferred')
            self.assertNotIn('commit_granted',self.ticket(5)['authorization'])

"""Fresh bound acceptance of an unchanged completed scope after explicit reopen."""
import copy
from test_approval_bridge import ApprovalFixture

class ReopenedAcceptance(ApprovalFixture):
    def reopened(self):
        self.gated(80)
        old=self.ask(80)
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(old))[0],200)
        self.assertEqual(self.call('POST','/api/tasks/80/reopen',{'expected_revision':self.board()[80]['board']['revision']})[0],200)
        return old

    def test_fresh_acceptance_closes_preserving_graph_old_approval_and_reopen(self):
        old=self.reopened();before=self.files(80);history=copy.deepcopy(self.ticket(80)['history'])
        request=self.ask(80)
        self.assertNotEqual(request['id'],old['id'])
        self.assertEqual(self.ticket(80)['status'],'READY')
        status,result=self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request,note='User accepts completed same-scope regression.'))
        self.assertEqual(status,200,result)
        doc=self.ticket(80)
        self.assertEqual(doc['status'],'DONE')
        self.assertEqual(self.files(80)[1],before[1])
        self.assertEqual(doc['history'][:len(history)],history)
        self.assertEqual(doc['approval_requests'][0],old | {'state':'approved','decision':doc['approval_requests'][0]['decision']})
        self.assertTrue(any(e.get('reaccepted_reopen') for e in doc['history']))
        done=self.files(80)
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request,note='User accepts completed same-scope regression.'))[0],200)
        self.assertEqual(done,self.files(80))

    def test_old_decision_replay_does_not_reclose(self):
        old=self.reopened();before=self.files(80)
        self.assertEqual(self.call('POST','/api/tasks/80/approval/decide',self.decide_body(old))[0],200)
        self.assertEqual(self.files(80),before)
        self.assertNotEqual(self.ticket(80)['status'],'DONE')

    def test_changed_scope_cannot_borrow_completed_review(self):
        self.reopened();doc=self.ticket(80);doc['scope']['summary']='New material work';self.write(doc)
        before=self.files(80)
        code,_,err=self.nlh('approval','request','80','--action','workflow_complete','--summary','New acceptance','--json')
        self.assertNotEqual(code,0);self.assertIn('not waiting for approval',err)
        self.assertEqual(self.files(80),before)

    def test_changed_review_or_stale_binding_cannot_be_approved(self):
        self.reopened();request=self.ask(80)
        graph=self.workflow/'graphs/80.json'
        import json
        data=json.loads(graph.read_text());data['revision']+=1;graph.write_text(json.dumps(data))
        before=self.files(80)
        status,result=self.call('POST','/api/tasks/80/approval/decide',self.decide_body(request))
        self.assertEqual(status,409,result);self.assertEqual(self.files(80),before)

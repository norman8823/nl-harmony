"""Approval/completion provenance and #137 recovery regression; no real providers."""
import copy
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from test_unattended_queue import Simulated, PASS, te, todo_ticket, codex_events, default_reply, verdict
from test_task_lifecycle import LifecycleFixture, graph_ticket, store
from harmony import task_recovery, task_evidence


WRAP = '\nERROR: test_full_native_pytest (test_full_backend.IsolatedBackend.test_full_native_pytest)\nRuntimeError: isolated validation failed; /tmp/04.log\n\nRan 1 test in 0.1s\nFAILED (errors=1)\n'
BACKEND = '''________________ test_checksum __________________
    if shutil.which("sha256sum") is None:
>       pytest.fail("sha256sum not found on PATH — manifest cannot be proven")
E       Failed: sha256sum not found on PATH — manifest cannot be proven
=========================== short test summary info ============================
FAILED tests/test_checksum.py::test_checksum - Failed: sha256sum not found on PATH
1 failed, 596 passed, 346 skipped
''' + WRAP
FRONTEND = "sandbox-exec: execvp() of '/opt/homebrew/bin/npm' failed: No such file or directory\n" + WRAP
CACHE = "Error: EPERM: operation not permitted, mkdir '/private/tmp/run/node_modules/.vite-temp'\n" + WRAP


class PolicySource(unittest.TestCase):
    def test_generated_boilerplate_does_not_add_a_human_gate(self):
        for text in ['No final human acceptance required.', 'Continue automatically without human approval.',
                     'Independent review, corrections and your final review still apply.']:
            ticket={'scope':{'summary':text},'approval_requests':[{'action':'task_execute','state':'approved',
                    'execution_offer':{'continuation':{'scope':text}}}]}
            self.assertFalse(store.human_acceptance_required(ticket),text)

    def test_only_generated_pending_requests_do_not_invent_user_acceptance(self):
        t={'approval_requests':[{'action':'workflow_complete','state':'pending','requested_by':'final-review-sync'}]}
        self.assertFalse(store.human_acceptance_required(t))
        t['approval_requests'][0]['state']='deferred'
        self.assertTrue(store.human_acceptance_required(t))
        self.assertTrue(store.human_acceptance_required({'completion_policy':{'human_acceptance_required':False}}))

    def test_explicit_user_gate_in_approved_continuation_is_preserved(self):
        ticket={'approval_requests':[{'action':'task_execute','state':'approved','execution_offer':{
            'continuation':{'scope':'Final human-acceptance remains required.'}}}]}
        self.assertTrue(store.human_acceptance_required(ticket))
        ticket['completion_policy']={'source':'user','human_acceptance_required':False}
        self.assertFalse(store.human_acceptance_required(ticket))
        ticket['completion_policy']['human_acceptance_required']=True
        self.assertTrue(store.human_acceptance_required(ticket))

    def test_completion_choice_does_not_waive_security_or_git_gates(self):
        t={'completion_policy':{'source':'user','human_acceptance_required':False},
           'required_approvals':['workflow_complete','security','commit']}
        problems=store._gate_problems(t)
        self.assertFalse(any('workflow_complete' in p for p in problems))
        self.assertTrue(any('security' in p for p in problems))
        self.assertTrue(any('commit' in p for p in problems))

    def test_remaining_obligations_do_not_add_default_acceptance(self):
        from harmony import task_outcome
        t=todo_ticket(5,release_required=False)
        args=({'outstanding':[]},{'state':'passed'},None,t)
        self.assertIn('automatically',' '.join(task_outcome._remaining(*args)))
        t['completion_policy']={'source':'user','human_acceptance_required':True}
        self.assertIn('explicitly requested',' '.join(task_outcome._remaining(*args)))
        self.assertNotIn('still needs your final review',task_outcome.NOT_CHANGED)

    def test_offer_and_worker_instructions_state_default_automatic_completion(self):
        ticket=todo_ticket(5,release_required=False)
        settings=te.effective_settings(te.parse_config({'execution':{'version':1}}),ticket)[0]
        offer=te.execution_offer(ticket,settings,'digest')
        self.assertEqual(offer['completion_policy'],{'human_acceptance_required':False,'source':'default'})
        prompt=te.build_prompt('writer',ticket,None,settings)
        self.assertIn('automatically unless',prompt)
        self.assertNotIn('your final review still apply',json.dumps(offer))


class PolicyEndpoint(LifecycleFixture):
    def test_user_removal_is_a_separate_revision_checked_event(self):
        self.write(graph_ticket(20,authorization={'granted':True},release_required=True,required_approvals=['workflow_complete']))
        self.run_graph(20,finish_release=False)
        original=copy.deepcopy(self.ticket(20))
        revision=self.board()[20]['board']['revision']
        payload={'expected_revision':revision,'human_acceptance_required':False,
                 'note':'User removes final human acceptance; automatic completion requested.'}
        status,result=self.call('POST','/api/tasks/20/completion-policy',payload)
        self.assertEqual(status,200,result)
        self.assertFalse(result['launched'])
        ticket=self.ticket(20)
        self.assertEqual(ticket['release_required'],original['release_required'])
        self.assertEqual(ticket['scope'],original['scope'])
        self.assertEqual(ticket['status'],'DONE')
        self.assertTrue(result['card']['completion']['verified'])
        self.assertEqual(len([h for h in ticket['history'] if h['action']=='completion_policy']),1)
        status,replay=self.call('POST','/api/tasks/20/completion-policy',payload)
        self.assertEqual(status,200,replay)
        self.assertTrue(replay['replayed'])


class ApprovedWorkflow(Simulated):
    def run_suite(self,spec):
        self.suite_runs.append(spec)
        output=self.suite_outputs.pop(0) if self.suite_outputs else PASS
        return {'exit_code':int('FAILED' in output),'output':output,'error':None}

    def approved(self):
        self.write(todo_ticket(5,granted=False,release_required=False))
        status,offered=self.call('POST','/api/tasks/5/chat/offer',{})
        self.assertEqual(status,200,offered)
        terms=offered['terms']
        status,result=self.call('POST','/api/tasks/5/chat/decide',{
            'request_id':offered['request_id'],'decision':'approve','expected_revision':offered['revision'],
            'approval_request_id':terms['approval_request_id'],'binding_token':terms['binding_token'],
            'execution_sha':terms['execution_sha']})
        self.assertEqual(status,200,result)
        self.assertEqual(result['state'],'started')
        return terms['approval_request_id']

    def test_approve_once_correction_and_independent_rereview_complete(self):
        authority=self.approved()
        reviews=[]
        def reply(i,spec):
            if spec['role']=='reviewer':
                reviews.append(spec)
                return codex_events(verdict('fail' if len(reviews)==1 else 'pass')),0
            return default_reply()(i,spec)
        invoke,calls=self.genuine(reply)
        self.assertEqual(self.work(invoke),'awaiting_gate')
        self.assertEqual([s['role'] for s in calls],['writer','reviewer','correction','reviewer'])
        row=self.ledger()['active']
        self.assertEqual(row['authorization']['approval_request_id'],authority)
        self.assertTrue(self.board_obj().sync_completion(5))
        self.assertEqual(self.ticket(5)['status'],'DONE')
        self.assertEqual(len([r for r in self.ticket(5)['approval_requests'] if r['action']=='task_execute']),1)

    def test_explicit_choice_waits_after_passing_review(self):
        self.write(todo_ticket(5,release_required=False,completion_policy={
            'source':'user','human_acceptance_required':True,'note':'Require final acceptance.'}))
        self.start(5)
        invoke,calls=self.genuine()
        self.assertEqual(self.work(invoke),'awaiting_gate')
        self.assertFalse(self.board_obj().sync_completion(5))
        self.assertNotEqual(self.ticket(5)['status'],'DONE')
        self.assertEqual([s['role'] for s in calls],['writer','reviewer'])

    def test_environment_137_retries_use_no_code_correction_round(self):
        self.suite_outputs=[BACKEND,PASS]
        authority=self.approved()
        invoke,calls=self.genuine()
        self.assertEqual(self.work(invoke),'awaiting_gate')
        row=self.ledger()['active']
        self.assertEqual([s['role'] for s in calls],['writer','reviewer'])
        self.assertEqual(row['recovery']['validation_retries'],1)
        self.assertEqual(row['authorization']['approval_request_id'],authority)
        self.assertEqual(len(self.suite_runs),2)
        self.assertTrue(self.board_obj().sync_completion(5))

    def test_environment_137_exhaustion_stops_without_code_or_review(self):
        self.suite_outputs=[FRONTEND]*3
        self.approved()
        invoke,calls=self.genuine()
        self.assertEqual(self.work(invoke),'stopped')
        self.assertEqual([s['role'] for s in calls],['writer'])
        self.assertEqual(self.ledger()['active']['recovery']['validation_retries'],2)
        self.assertFalse(self.board_obj().sync_completion(5))

    def test_137_completed_evidence_reconciles_without_provider_or_graph_changes(self):
        self.write(todo_ticket(5,release_required=False));self.start(5)
        invoke,calls=self.genuine();self.assertEqual(self.work(invoke),'awaiting_gate')
        ticket=self.ticket(5)
        ticket['approval_requests']=[{'id':'legacy-offer','action':'task_execute','state':'approved',
            'execution_offer':{'continuation':{'scope':'Final human acceptance remains required.'}}}]
        self.write(ticket)
        # Reproduce the historical gate-detection bug, without a model run.
        with mock.patch.object(store,'human_acceptance_required',return_value=False):
            self.assertTrue(self.board_obj().sync_completion(5))
        paths=[self.workflow/'executions/5.json',self.workflow/'graphs/5.json']
        saved=[p.read_bytes() for p in paths]
        original=copy.deepcopy(self.ticket(5)['approval_requests'])
        revision=self.ticket(5)['board']['revision']
        def reconcile(_):
            return self.board_obj().set_completion_policy(5,human_acceptance_required=False,
                expected_revision=revision,note='User explicitly removes final acceptance for this completed result.',
                actor='human',now=te._now(),via='test')
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(reconcile,range(2)))
        self.assertTrue(all(r['card']['completion']['verified'] for r in results))
        self.assertEqual(len(calls),2)
        self.assertEqual([p.read_bytes() for p in paths],saved)
        self.assertEqual(self.ticket(5)['approval_requests'],original)
        self.assertEqual(len([h for h in self.ticket(5)['history'] if h['action']=='completion_policy']),1)
        self.tree='changed-after-review'
        with self.assertRaisesRegex(store.StoreError,'validation'):
            reconcile(0)


class EnvironmentClassification(unittest.TestCase):
    def test_wrapped_native_environment_failures_and_mixed_defects(self):
        for text in (BACKEND,FRONTEND,CACHE):
            self.assertEqual(task_recovery.suite_failure_class(text),task_recovery.RUNTIME,text)
        mixed=BACKEND.replace('1 failed, 596 passed','FAILED tests/test_math.py::test_wrong - AssertionError: wrong\n2 failed, 595 passed')
        self.assertEqual(task_recovery.suite_failure_class(mixed),task_recovery.CODE_DEFECT)
        self.assertEqual(task_recovery.suite_failure_class(WRAP),task_recovery.CODE_DEFECT)
        self.assertEqual(task_recovery.suite_failure_class(FRONTEND.replace('npm','application.py')),task_recovery.CODE_DEFECT)

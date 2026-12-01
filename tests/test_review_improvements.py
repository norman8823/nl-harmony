"""Deterministic review-contract and task-owned Git evidence fixtures; no providers."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from harmony import task_execution as te, task_branches as branches, task_evidence as evidence
from harmony import phase_context, verification_integrity as vi


class Advisories(unittest.TestCase):
    def verdict(self, **kw):
        return te.parse_verdict(te.VERDICT_MARK + ' ' + json.dumps({'verdict':'pass','summary':'Reviewed',**kw}))

    def test_legacy_and_pass_advice(self):
        self.assertEqual(self.verdict(), {'verdict':'pass','summary':'Reviewed'})
        self.assertEqual(self.verdict(verdict='fail')['verdict'],'fail')
        parsed=self.verdict(advisories=[{'summary':'Optional rename'}],findings=[])
        self.assertEqual(te.review_routing(parsed,validation=True),('pass',[]))
        self.assertEqual(parsed['advisories'],[{'summary':'Optional rename'}])

    def test_mixed_blocking_correction_excludes_advice(self):
        parsed=self.verdict(verdict='fail',findings=[{'kind':'code','criterion':'AC1','summary':'Reachable crash'}],advisories=[{'summary':'UNRELATED_RENAME'}])
        self.assertEqual(te.review_routing(parsed,validation=True)[0],'fail')
        loaded=te.review_from_evidence(json.loads(json.dumps(parsed)),'review.json')
        self.assertEqual(loaded['advisories'],parsed['advisories'])
        prompt=te.build_prompt('correction',{'id':1,'title':'fixture','acceptance_criteria':['No crash']},loaded,{})
        self.assertIn('Reachable crash',prompt);self.assertNotIn('UNRELATED_RENAME',prompt)
        with tempfile.TemporaryDirectory() as directory:
            board=SimpleNamespace(workflow=Path(directory))
            p=board.workflow/'executions/1';p.mkdir(parents=True)
            path=p/'r.review.json';path.write_text(json.dumps(parsed))
            first=te._review_identity(board,1,'r')
            parsed['advisories']=[{'summary':'Different optional advice'}];path.write_text(json.dumps(parsed))
            self.assertEqual(first,te._review_identity(board,1,'r'))

    def test_fail_only_advice_never_promoted(self):
        for findings in (None,[]):
            kw={} if findings is None else {'findings':findings}
            result=self.verdict(verdict='fail',advisories=[{'summary':'Optional'}],**kw)
            self.assertEqual(te.review_routing(result,validation=True)[0],'fail')

    def test_malformed_advice_and_blocking_findings_conservative(self):
        for bad in ({},['x'],[{'summary':''}],[{'summary':'a','kind':'code'}],None):
            self.assertIsNone(self.verdict(advisories=bad))
            result=self.verdict(verdict='fail',advisories=bad,findings=[{'kind':'code','criterion':'AC1','summary':'crash'}])
            self.assertEqual(result['verdict'],'fail');self.assertEqual(result['findings'][0]['kind'],'code')
        self.assertIsNone(self.verdict(advisories=[],findings=[{'kind':'code','criterion':'AC1','summary':'crash'}]))
        self.assertIsNone(self.verdict(advisories=[],findings='malformed'))

    def test_malformed_advice_cannot_route_missing_evidence_fail_to_pass(self):
        result=self.verdict(verdict='fail',advisories=[{'kind':'code','summary':'security bug'}],
            findings=[{'kind':'missing_evidence','criterion':'AC1','summary':'Need screenshot'}])
        self.assertEqual(te.review_routing(result,validation=True)[0],'fail')
        loaded=te.review_from_evidence(json.loads(json.dumps(result)), 'review.json')
        self.assertEqual(te.review_routing(loaded,validation=True)[0],'fail')

    def test_persisted_advice_reaches_existing_report_path(self):
        from harmony import execution_report
        with tempfile.TemporaryDirectory() as directory:
            workflow=Path(directory)/'.workflow';proof_dir=workflow/'executions/1';proof_dir.mkdir(parents=True)
            proof={'run_id':'r','verdict':'pass','summary':'Reviewed','findings':[],
                   'advisories':[{'summary':'Optional naming'}]}
            (proof_dir/'r.review.json').write_text(json.dumps(proof))
            run={'run_id':'r','role':'reviewer','outcome':{},'metrics':{}}
            execution_report.workflow_projection(workflow,None,'1',{},[run],{})
            self.assertEqual(run['review_evidence']['advisories'],proof['advisories'])
            self.assertEqual(te.review_from_evidence(json.loads((proof_dir/'r.review.json').read_text()),'proof')['advisories'],proof['advisories'])

    def test_prompt_grounding_and_legacy_compatibility(self):
        prompt=te.build_prompt('reviewer',{'id':1,'title':'fixture'},None,{})
        self.assertIn('advisories',prompt);self.assertIn('relevant caller, guard, tests and base revision',prompt)
        self.assertIn('Zero findings is valid',prompt);self.assertIn('Change nothing',prompt)
        self.assertNotIn('advisories',te.build_prompt('reviewer',{'id':1},None,{},legacy=True))


class Integrity(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.board=SimpleNamespace(project_root=self.root,board_root=self.root,workflow=self.root/'.workflow')
        self.git('init','-q');self.git('config','user.email','fixture@example.invalid');self.git('config','user.name','Fixture')
        (self.root/'.gitignore').write_text('.workflow/\n')
        self.write('test_sample.py','import unittest\nclass Tests(unittest.TestCase):\n    def test_old(self):\n        pass\n    def test_keep(self):\n        pass\n')
        self.git('add','.');self.git('commit','-qm','base')
        self.rec={'base_sha':self.git('rev-parse','HEAD').strip(),'name':self.git('branch','--show-current').strip(),'changes':{'owned':{},'mixed':{}},'checkpoints':[]}
        patch=mock.patch.object(branches,'record',side_effect=lambda *_:copy.deepcopy(self.rec));patch.start();self.addCleanup(patch.stop)

    def git(self,*args):
        return subprocess.run(['git','-C',str(self.root),*args],check=True,capture_output=True,text=True).stdout

    def write(self,path,text):
        p=self.root/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text)

    def own(self,path):
        self.rec['changes']['owned'][path]=branches._path_entry(self.root,path)

    def report(self):return vi.inspect(self.board,1)

    def rules(self,r):return [o['rule'] for o in r['observations']]

    def test_deleted_file(self):
        (self.root/'test_sample.py').unlink();self.own('test_sample.py')
        result=self.report();self.assertEqual(result['state'],'observed');self.assertIn('test-file-removed',self.rules(result))
        self.assertTrue(result['observations'][0]['diff']);self.assertEqual(result['base'],self.rec['base_sha'])

    def test_deleted_method_and_legitimate_rename(self):
        self.write('test_sample.py','def test_replacement():\n    pass\n');self.own('test_sample.py')
        r=self.report();self.assertEqual(r['state'],'observed');self.assertEqual(self.rules(r).count('test-definition-removed'),2)
        self.assertNotIn('verdict',r)

    def test_new_markers_but_not_strings_or_documentation(self):
        self.write('test_sample.py','import unittest\n@unittest.skip("platform")\ndef test_new():\n    pass\nx = "# noqa and @unittest.skip"\n# example: # noqa\nx = 1 # noqa: F841\n')
        self.own('test_sample.py');r=self.report()
        self.assertEqual(self.rules(r).count('test-marker'),1);self.assertEqual(self.rules(r).count('suppression'),1)
        self.write('guide.md','# noqa\n@unittest.skip("example")');self.own('guide.md')
        self.assertFalse(any(o['file']=='guide.md' for o in self.report()['observations']))

    def test_unchanged_suppression_not_repeated(self):
        before='x=1 # noqa\n'
        self.assertEqual(vi.observations('module.py',before,before+'y=2\n'),[])
        self.assertEqual(vi.observations('x.js','const a = "// eslint-disable";\n','const a = "// eslint-disable";\nconst x = `test.skip( example`'),[])
        self.assertEqual([r[0] for r in vi.observations('x.js','', '// eslint-disable-next-line x\ntest.skip("reason", () => {});')],['suppression','test-marker'])

    def test_missing_base_and_mixed_ownership_unknown(self):
        self.rec['base_sha']=None;self.assertEqual(self.report()['state'],'unknown')
        self.rec['base_sha']=self.git('rev-parse','HEAD').strip();self.rec['changes']['mixed']={'test_sample.py':'carried edits'}
        self.assertEqual(self.report()['state'],'unknown');self.assertEqual(self.report()['observations'],[])

    def test_carried_unrelated_work_excluded_and_changed_checkout_not_reused(self):
        self.write('unrelated.py','x=1 # noqa\n')
        clean=self.report();self.assertEqual(clean['observations'],[])
        self.write('test_sample.py','import unittest\n@unittest.expectedFailure\ndef test_new(): pass\n');self.own('test_sample.py')
        changed=self.report();self.assertNotEqual(clean['current'],changed['current']);self.assertIn('test-marker',self.rules(changed))
        self.assertFalse(any(o['file']=='unrelated.py' for o in changed['observations']))
        self.write('test_sample.py','def test_changed(): pass\n')
        self.assertEqual(self.report()['state'],'unknown')

    def test_configuration_and_unknown_source(self):
        self.write('pyproject.toml','[tool.pytest.ini_options]\naddopts="-x"\n');self.own('pyproject.toml')
        self.assertIn('validation-config-changed',self.rules(self.report()))
        old='[tool.pytest.ini_options]\naddopts=\"-x\"\n'
        new=old.replace('-x','-q')
        rule,line,_=vi.observations('pyproject.toml',old,new)[0]
        self.assertEqual(line,2);self.assertIn('+addopts',vi.supporting_diff(old,new,rule,line))
        self.write('test_sample.py','def invalid(');self.own('test_sample.py')
        self.assertEqual(self.report()['state'],'unknown')

    def test_bounds_overflow_retained_and_stale_during_scan(self):
        self.write('test_sample.py','\n'.join(f'def test_{i}(): pass # noqa' for i in range(40)));self.own('test_sample.py')
        with mock.patch.object(vi,'MAX_NOTE',1200): note=vi.reviewer_note(self.board,1)
        self.assertIn('additional observations',note)
        reports=list((self.board.workflow/'executions/1').glob('verification-integrity-*.json'))
        self.assertEqual(len(reports),1);self.assertGreater(len(json.loads(reports[0].read_text())['observations']),40)
        with mock.patch.object(evidence,'FINGERPRINT',side_effect=['before','after']):
            self.assertEqual(self.report()['state'],'unknown')
        with mock.patch.object(vi,'MAX_SOURCE',8):self.assertEqual(self.report()['state'],'unknown')

    def test_invalid_base_and_malformed_ownership_are_unknown(self):
        self.rec['base_sha']='a'*40
        self.assertEqual(self.report()['state'],'unknown')
        self.rec['base_sha']=self.git('rev-parse','HEAD').strip()
        self.rec['checkpoints']=[None]
        self.assertEqual(self.report()['state'],'unknown')
        with mock.patch.object(branches,'record',side_effect=branches.BranchError('bad ledger')):
            self.assertEqual(self.report()['state'],'unknown')

    def test_checkpoint_owned_path_cannot_absorb_unrecorded_changes(self):
        self.rec['checkpoints']=[{'paths':['test_sample.py']}]
        (self.root/'test_sample.py').unlink()
        result=self.report()
        self.assertEqual(result['state'],'unknown');self.assertEqual(result['observations'],[])

    def test_supporting_diff_matches_late_observation(self):
        before='x=1\n'+'\n'.join(f'x{i}=0' for i in range(80))+'\ndef test_late(): pass\n'
        after=before.replace('x=1','x=2').replace('def test_late(): pass','')
        found=vi.observations('test_late.py',before,after)[0]
        self.assertIn('-def test_late()',vi.supporting_diff(before,after,*found[:2]))
        self.write('test_sample.py','x'*100)
        self.own('test_sample.py')
        with mock.patch.object(vi,'MAX_SOURCE',10), mock.patch.object(branches,'_path_entry',side_effect=AssertionError('unbounded read')):
            self.assertEqual(self.report()['state'],'unknown')

    def test_checkpoint_clean_unrecorded_commit_is_not_owned(self):
        self.rec['checkpoints']=[{'paths':['test_sample.py'],'sha':self.rec['base_sha']}]
        (self.root/'test_sample.py').unlink();self.git('add','-u');self.git('commit','-qm','unrelated deletion')
        result=self.report();self.assertEqual(result['state'],'unknown');self.assertEqual(result['observations'],[])

    def test_unicode_context_bound_and_repetitive_source(self):
        report={'state':'unknown','base':'a'*40,'current':'b'*64,'unknowns':['界'*250],
                'observations':[{'rule':'suppression','file':'file.py','line':n,'detail':'界'*200} for n in range(40)]}
        with mock.patch.object(vi,'inspect',return_value=report): note=vi.reviewer_note(self.board,1)
        self.assertLessEqual(len(note.encode()),vi.MAX_NOTE)
        self.assertIn('additional observations',note);self.assertIn('Full report:',note)
        import time
        before='def test_old(): pass\n'+'pass\n'*3000
        after=before.replace('def test_old(): pass','def test_new(): pass')
        start=time.monotonic()
        for i in range(100): vi.supporting_diff(before,after,'test-definition-removed',1,[])
        self.assertLess(time.monotonic()-start,3)

    def test_reviewer_context_integration_once_and_correction_routing_unchanged(self):
        ticket={'id':1,'title':'fixture','acceptance_criteria':['Works']};graph={'nodes':[]}
        with mock.patch.object(vi,'reviewer_note',return_value='INTEGRITY_ONLY_ONCE\n') as report, \
             mock.patch.object(phase_context,'checkpoint_view',return_value=(None,'missing')):
            prompt,_=te._phase_prompt(self.board,1,'reviewer',ticket,graph,{}, {'contract':te.CLAIM_CONTRACT},{},'', 'codex')
        report.assert_called_once();self.assertEqual(prompt.count('INTEGRITY_ONLY_ONCE'),1)
        self.assertIn('Verification',vi.reviewer_note(self.board,1))
        self.assertEqual(te.review_routing({'verdict':'fail','summary':'bug','findings':[{'kind':'code','criterion':'AC1','summary':'bug'}]},validation=True)[0],'fail')


if __name__=='__main__':unittest.main()

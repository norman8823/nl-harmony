"""Task174: declared dependencies bind individual validation evidence, without providers."""
import copy
import json
import os
from pathlib import Path
from unittest import mock
import unittest

from harmony import validation_freshness as vf, task_evidence as ev, task_execution as te
from test_task_continuation import RuntimeEvidence, PROFILE


class Freshness(RuntimeEvidence):
    # Reuse isolated collector fixture; inherited runtime tests remain useful too.
    def profile(self, freshness):
        self.settings = {"validation": copy.deepcopy(PROFILE)}
        self.settings['validation']['test_suites'][0]['freshness'] = freshness
        self.plan = ev.derive({'acceptance_criteria': ['the widget works']}, self.settings, self.root)

    def test_pgsslmode_invalidation_and_no_secret_value_in_evidence(self):
        self.profile({'environment': ['PGSSLMODE', 'SECRET_TEST_TOKEN']})
        with mock.patch.dict(os.environ, {'PGSSLMODE': 'require', 'SECRET_TEST_TOKEN': 'never-log-this-token'}):
            first = self.collect()
            self.assertEqual(len(self.collect(first['results'])['reused']), 1)
            with mock.patch.dict(os.environ, {'PGSSLMODE': 'disable'}):
                second = self.collect(first['results'])
                self.assertEqual(len(second['metrics']['executed']), 1)
                self.assertFalse(second['reused'])
                self.assertFalse(ev.current_records(self.plan, first['results'], 'tree', self.runtime,
                                                   project_root=self.root, settings=self.settings))
                self.assertNotIn('already ran', ev.prompt_note('reviewer', self.plan, first['results'], self.root, self.settings))
            self.assertNotIn('never-log-this-token', json.dumps(first))

    def test_each_declared_file_and_independent_suite(self):
        self.profile({'files': ['dependencies.lock', 'fixture.json']})
        for name in ('dependencies.lock', 'fixture.json'):
            (self.root/name).write_text('one')
        (self.root/'tests/test_offline.py').write_text('def test_offline(self): pass\n')
        self.settings['validation']['test_suites'].append({'directory':'tests','pattern':'test_offline.py'})
        self.plan = ev.derive({'acceptance_criteria': ['widget works']}, self.settings, self.root)
        previous = self.collect()['results']
        for name in ('dependencies.lock', 'fixture.json'):
            (self.root/name).write_text('two')
            result = self.collect(previous)
            self.assertEqual(result['metrics']['executed'], ['tests/test_widget.py'])
            self.assertEqual(result['reused'], ['tests/test_offline.py'])
            previous = result['results']

    def test_missing_and_changing_input_cannot_establish_pass(self):
        self.profile({'files':['fixture.json']})
        self.assertTrue(self.collect()['missing'])
        (self.root/'fixture.json').write_text('one')
        self.during_run = lambda: (self.root/'fixture.json').write_text('two')
        self.assertTrue(self.collect()['missing'])

    def test_mutable_external_reruns_and_is_never_called_equivalent(self):
        self.profile({'external': {'mode':'mutable'}})
        first = self.collect()
        self.assertFalse(self.collect(first['results'])['reused'])
        note = ev.prompt_note('reviewer', self.plan, first['results'], self.root, self.settings)
        self.assertIn('not proven unchanged',note)
        self.assertIn('external policy: mutable',note)

    def test_snapshot_and_historical_manifests_allow_only_bound_reuse(self):
        for mode in ('snapshot','historical'):
            self.profile({'external': {'mode':mode,'identity_file':'snapshot.json'}})
            (self.root/'snapshot.json').write_text('snapshot-one')
            first = self.collect()
            self.assertTrue(self.collect(first['results'])['reused'])
            (self.root/'snapshot.json').write_text('snapshot-two')
            self.assertFalse(self.collect(first['results'])['reused'])
            (self.root/'snapshot.json').write_text('')
            self.assertTrue(self.collect()['missing'])

    def test_changed_checkout_cannot_bypass_changed_freshness(self):
        self.profile({'environment':['TEST_FRESHNESS']})
        with mock.patch.dict(os.environ, {'TEST_FRESHNESS':'one'}):first=self.collect()
        with mock.patch.dict(os.environ, {'TEST_FRESHNESS':'two'}), mock.patch.object(ev,'FINGERPRINT',return_value='tree2'):
            result=self.collect(first['results'])
        self.assertFalse(result['reused'])
        self.assertTrue(result['metrics']['executed'])

    def test_legacy_result_without_declared_identity_is_not_reused(self):
        first=self.collect()
        self.profile({'environment':['PGSSLMODE']})
        self.assertFalse(self.collect(first['results'])['reused'])

    def test_missing_consumer_context_fails_closed(self):
        self.profile({'files':['fixture.json']});(self.root/'fixture.json').write_text('one')
        first=self.collect()
        self.assertFalse(ev.current_records(self.plan,first['results'],'tree',self.runtime))
        self.assertTrue(ev.current_records(self.plan,first['results'],'tree',self.runtime,
                                          project_root=self.root,settings=self.settings))


class Declaration(unittest.TestCase):
    def test_reject_invalid_declarations(self):
        for value in ({'environment':['PGSSLMODE=secret']},{'files':['../outside']},{'files':['/tmp/foo']},
                      {'external':{'mode':'snapshot'}},{'external':{'mode':'mutable','identity_file':'x'}},
                      {'environment':['A','A']},{'files':['a']*33},{'commands':['echo secret']}):
            with self.subTest(value=value), self.assertRaises(te.ExecutionError):
                te.validation_shape({'test_suites':[{'directory':'tests','pattern':'test_widget.py','freshness':value}]})

    def test_declarations_are_preserved_and_change_bound_settings(self):
        first={'test_suites':[{'directory':'tests','pattern':'test_widget.py','freshness':{'environment':['PGSSLMODE']}}]}
        second=copy.deepcopy(first);second['test_suites'][0]['freshness']['environment'].append('PGSSLROOTCERT')
        self.assertEqual(te.validation_shape(first),first)
        self.assertNotEqual(te._digest(te.validation_shape(first)),te._digest(te.validation_shape(second)))

    def test_known_database_suite_defaults_to_mutable(self):
        import tempfile
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);(root/'tests').mkdir()
            (root/'tests/test_db.py').write_text('import sqlalchemy\n')
            plan=ev.derive({'acceptance_criteria':['database test passes']},{'validation':{'test_suites':[{'directory':'tests','pattern':'test_db.py'}]}},root)
            self.assertEqual(plan['checks'][0]['freshness']['external']['mode'],'mutable')

    def test_external_symlink_is_not_read(self):
        import tempfile
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);(root/'inner').mkdir();(root/'outside').write_text('secret')
            (root/'inner/link').symlink_to(root/'outside')
            self.assertIsNone(vf.observe(root/'inner',{'files':['link']},{})['identity'])

class Consumers(RuntimeEvidence):
    def declare(self):
        self.settings={'validation':copy.deepcopy(PROFILE)}
        self.settings['validation']['test_suites'][0]['freshness']={'files':['fixture.json']}
        (self.root/'fixture.json').write_text('one')
        self.plan=ev.derive({'acceptance_criteria':['widget works']},self.settings,self.root)

    def test_old_persisted_plan_cannot_reuse_undeclared_database_identity(self):
        first=self.collect()
        (self.root/'tests/test_widget.py').write_text('import psycopg\n# DATABASE_URL\nconn=psycopg.connect("postgresql")\n')
        self.assertFalse(self.collect(first['results'])['reused'])
        record=next(iter(self.collect()['results'].values()))
        self.assertEqual(record['freshness']['external'],'mutable')

    def test_account_and_outcome_recheck_file_identity(self):
        from harmony import task_outcome
        self.declare();first=self.collect()
        row={'settings':self.settings,'evidence_plan':self.plan}
        ledger={'validation_evidence':first['results']}
        check=lambda:task_outcome._validation(row,ledger,lambda:'tree',lambda:self.runtime,project_root=self.root)
        self.assertEqual(check()['passed'],1)
        (self.root/'fixture.json').write_text('two')
        self.assertEqual(check()['passed'],0)
        self.assertEqual(check()['checks'][0]['state'],'stale')

    def test_live_reuse_and_served_proof_recheck_identity(self):
        self.declare()
        check={**self.plan['checks'][0],'id':'tests/test_widget.py::Live','required':True,'live':True}
        active={'workflow_id':'5-w1','settings':{**self.settings,'unattended':{'recovery_retries':2}},'evidence_plan':{**self.plan,'live_checks':[check]}}
        self.board.for_task=lambda _:self.board
        def collect():
            return ev.collect_live(self.board,5,active,url='http://localhost:1',directory=self.root/'shots',
                                   fingerprint='tree',runtime_version='v1',now='t')
        first=collect();self.assertEqual(first[0]['state'],'passed')
        self.assertTrue(collect()[0]['reused'])
        path=ev._served_path(self.board,5,'5-w1');path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps({'kind':ev.SERVED_KIND,'workflow_id':'5-w1','fingerprint':'tree',
                                    'state':'verified','attempts':1,'live_checks':first}))
        with mock.patch.object(ev,'reviewed_fingerprint',return_value='tree'):
            self.assertIsNotNone(ev.served_proof(self.board,5,active)[0])
            self.assertEqual(ev._attempts_left(self.board,5,active),0)
            (self.root/'fixture.json').write_text('two')
            self.assertIsNone(ev.served_proof(self.board,5,active)[0])
            self.assertEqual(ev._attempts_left(self.board,5,active),2)
            self.assertFalse(ev.delivery_exhausted(self.board,5,active))
            active['settings']['unattended']['recovery_retries']=0
            self.assertTrue(ev.delivery_exhausted(self.board,5,active))
        self.assertFalse(collect()[0].get('reused'))

    def test_later_live_check_invalidates_an_earlier_reused_observation(self):
        self.declare()
        one={**self.plan['checks'][0],'id':'tests/test_widget.py::First','required':True,'live':True}
        two={**one,'id':'tests/test_widget.py::Second'}
        active={'workflow_id':'5-w1','settings':self.settings,'evidence_plan':{**self.plan,'live_checks':[one]}}
        collect=lambda:ev.collect_live(self.board,5,active,url='http://localhost:1',directory=self.root/'shots',
                                      fingerprint='tree',runtime_version='v1',now='t')
        collect()
        active['evidence_plan']['live_checks'].append(two)
        self.during_run=lambda:(self.root/'fixture.json').write_text('two')
        rows=collect()
        self.assertEqual([r['state'] for r in rows],['missing','missing'])
        self.assertFalse(rows[0]['reused'])

    def test_real_offline_subprocess_validates_declared_environment(self):
        self.declare()
        (self.root/'tests/test_widget.py').write_text('import unittest,os\nclass T(unittest.TestCase):\n def test_widget(self): self.assertEqual(os.environ["FRESH_TEST_VALUE"],"pass")\n')
        self.settings['validation']['test_suites'][0]['freshness']={'environment':['FRESH_TEST_VALUE']}
        self.plan=ev.derive({'acceptance_criteria':['widget works']},self.settings,self.root)
        with mock.patch.object(ev,'RUN_SUITE',ev.run_suite),mock.patch.dict(os.environ,{'FRESH_TEST_VALUE':'pass'}):
            first=self.collect();self.assertFalse(first['failed']);self.assertFalse(first['missing'])
            with mock.patch.dict(os.environ,{'FRESH_TEST_VALUE':'fail'}):
                second=self.collect(first['results'])
                self.assertTrue(second['failed']);self.assertFalse(second['reused'])

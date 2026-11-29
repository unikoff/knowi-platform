import copy
import json
import subprocess
import sys
import unittest

from tooling.ci.job_observations import compare_jobs, fingerprint, route
from tooling.ci.selected_test_results import InvalidEvidence


def fixture():
    coordinates = dict(candidate_sha='a'*40, workflow_sha='b'*40, run_id='123', run_attempt='1', scope='release-checks-dependencies')
    expected = dict(coordinates, schema_version='1', source='synthetic Runner-only PR fixture; baseline workflow 89121415', jobs=[
        {'id':'plan','conclusion':'success'}, {'id':'runner-checks','conclusion':'success'},
        {'id':'core-checks','conclusion':'skipped'}, {'id':'web-checks','conclusion':'skipped'},
        {'id':'core-image-pr','conclusion':'skipped'}, {'id':'analytics-checks','conclusion':'skipped'},
        {'id':'analytics-rehearsal','conclusion':'skipped'}])
    actual = dict(coordinates, schema_version='1', source='simulated complete job listing', collection_complete=True,
                  jobs=[
                      {'id':'plan','status':'completed','conclusion':'success'},
                      {'id':'runner-checks','status':'completed','conclusion':'success'},
                      {'id':'core-checks','status':'completed','conclusion':'skipped'},
                      {'id':'web-checks','status':'completed','conclusion':'skipped'},
                      {'id':'core-image-pr','status':'completed','conclusion':'skipped'},
                      {'id':'analytics-checks','status':'completed','conclusion':'skipped'},
                      {'id':'analytics-rehearsal','status':'completed','conclusion':'skipped'}])
    return coordinates, expected, actual


class JobEvidenceTests(unittest.TestCase):
    def setUp(self): self.context,self.expected,self.actual = fixture()
    def result(self): return compare_jobs(self.context,self.expected,self.actual)
    def test_expected_jobs_and_mandatory_skips(self):
        result=self.result()
        self.assertEqual(result['status'],'success')
        self.assertEqual(len(result['expected_jobs']),7)
    def test_selected_job_skipped(self):
        self.actual['jobs'][1]['conclusion']='skipped'
        self.assertEqual(self.result()['mandatory_skip'],['runner-checks'])
        self.assertEqual(self.result()['status'],'failure')
    def test_required_skip_actually_executes(self):
        self.actual['jobs'][2]['conclusion']='success'
        result=self.result()
        self.assertEqual(result['mismatch'],['core-checks'])
        self.assertEqual(result['status'],'failure')
    def test_extra_success_and_missing_job(self):
        self.actual['jobs'].append({'id':'post-deploy','status':'completed','conclusion':'success'})
        self.actual['jobs']=[j for j in self.actual['jobs'] if j['id']!='web-checks']
        result=self.result()
        self.assertEqual(result['missing'],['web-checks'])
        self.assertEqual(result['unexpected_success'],['post-deploy'])
    def test_cancelled_failed_and_ongoing_fail_closed(self):
        for conclusion in ('cancelled','failure','timed_out'):
            with self.subTest(conclusion=conclusion):
                self.actual['jobs'][1].update(status='completed', conclusion=conclusion)
                self.assertEqual(self.result()['status'],'failure')
        self.actual['jobs'][1].update(status='in_progress',conclusion=None)
        self.assertEqual(self.result()['not_completed'],['runner-checks'])
    def test_stale_duplicate_invalid_and_incomplete_artifacts(self):
        for target,key,value in [(2,'run_attempt','2'),(2,'candidate_sha','c'*40),
                                 (1,'workflow_sha','d'*40),(2,'scope','other'),
                                 (2,'collection_complete',False),(1,'jobs',[]),(2,'jobs',[])]:
            with self.subTest(target=target,key=key):
                args=copy.deepcopy((self.context,self.expected,self.actual)); args[target][key]=value
                with self.assertRaises(InvalidEvidence): compare_jobs(*args)
        self.actual['jobs'].append(copy.deepcopy(self.actual['jobs'][0]))
        with self.assertRaises(InvalidEvidence): self.result()
    def test_wrong_or_unknown_conclusion_cannot_be_silent(self):
        self.actual['jobs'][1]['conclusion']='unknown'
        with self.assertRaises(InvalidEvidence): self.result()


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.obs=dict(candidate_sha='a'*40, subject_type='test', subject_id='a/test_file.py::TestClass::test_case[x]', observation_code='mandatory_skip')
    def test_stable_across_metadata_and_input_order(self):
        first=fingerprint(self.obs)
        later=dict(reversed(list(self.obs.items())),run_id='456',attempt=9,details='new logs')
        self.assertEqual(fingerprint(later), first)
        self.assertTrue(first.startswith('ci-observation-v1:'))
    def test_identity_changes_do_not_collide(self):
        baseline=fingerprint(self.obs)
        for key,value in [('candidate_sha','b'*40),('subject_type','job'),('subject_id','other'),('observation_code','failure')]:
            item=dict(self.obs, **{key:value})
            self.assertNotEqual(fingerprint(item),baseline)
    def test_route_existing_issue_and_no_match(self):
        prior={'fingerprint':fingerprint(self.obs),'issue_url':'https://platformpy.atlassian.net/browse/CORP-615'}
        self.assertEqual(route(self.obs,[prior])['existing_issue_url'],prior['issue_url'])
        self.assertIsNone(route(self.obs,[])['existing_issue_url'])
        with self.assertRaises(InvalidEvidence): route(self.obs,[prior,prior])
    def test_invalid_observation_and_url_fail(self):
        with self.assertRaises(InvalidEvidence): fingerprint(dict(self.obs,subject_type='project'))
        with self.assertRaises(InvalidEvidence): route(self.obs,[{'fingerprint':'x','issue_url':'javascript:alert(1)'}])


if __name__ == '__main__': unittest.main()

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tooling.ci.selected_test_results import compare, InvalidEvidence, InfrastructureError

A = 'services/runner-pool/tests/test_contracts.py::test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted'
B = 'services/runner-pool/tests/test_contracts.py::test_contracts.ContractTests.test_readiness_requires_warm_and_healthy_pool'
C = 'services/runner-pool/tests/test_contracts.py::test_contracts.ContractTests.test_recovery_rejects_unexpected_names_before_deletion'


def data():
    shared = dict(candidate_sha='a'*40, base_sha='b'*40, rules_version='1', service='runner', group_id='runner.test')
    def run(profile):
        return dict(run_id='123' if profile == 'selected' else '124', run_attempt='1', profile=profile,
                    workflow_sha='c'*40, profile_version='v1', environment='ubuntu-postgres', environment_version='1', tool_versions='python=3.12.10')
    context = dict(shared, selected=run('selected'), wide=run('wide'), owner='runner', selection_reason='fixture', reproduction='python -m unittest')
    expected = dict(shared, schema_version='1', source='reviewed fixture', ids=[{'id': A, 'required': True}, {'id': B, 'required': True}])
    planned = dict(shared, **run('selected'), schema_version='1', ids=[A, B])
    def report(profile, ids):
        return dict(shared, **run(profile), schema_version='1', artifact_url='https://ci.example/'+profile,
                    environment_ready=True, duration_seconds=1.0, results=[dict(id=x, outcome='passed', attempt=1) for x in ids])
    return [context, expected, planned, report('selected', [A, B]), report('wide', [A, B, C])]


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.args = data()
    def result(self):
        return compare(*self.args)
    def test_valid_and_optional_skip(self):
        self.assertEqual(self.result()['status'], 'success')
        self.args[1]['ids'][1]['required'] = False
        self.args[3]['results'][1].update(outcome='skipped', reason='optional capability unavailable')
        result = self.result()
        self.assertEqual(result['status'], 'success')
        self.assertEqual(result['allowed_skip'], [B])
    def test_mandatory_skip_is_missing_execution_and_fails(self):
        self.args[3]['results'][1].update(outcome='skipped', reason='requires database')
        result = self.result()
        self.assertEqual(result['missing_execution'], [B])
        self.assertEqual(result['unexpected_skip'], [B])
        self.assertEqual(result['status'], 'failure')
    def test_extra_execution_and_missing_planned(self):
        self.args[3]['results'].append(dict(id=C, outcome='passed', attempt=1))
        self.assertEqual(self.result()['unexpected'], [C])
        self.args[2]['ids'].remove(B)
        self.args[3]['results'] = self.args[3]['results'][:1]
        self.args[4]['results'][1]['outcome'] = 'failed'
        self.args[4]['results'].append(dict(id=B, outcome='failed', attempt=2))
        self.assertIn('selection', self.result()['categories'])
        self.assertEqual(self.result()['missing_plan'], [B])
    def test_reproducible_common_failure_is_service(self):
        for report in self.args[3:]:
            report['results'][0]['outcome'] = 'failed'
            report['results'].append(dict(id=A, outcome='failed', attempt=2))
        self.assertEqual(self.result()['categories'], ['service'])
    def test_unconfirmed_or_varying_failure_needs_diagnosis(self):
        self.args[3]['results'][0]['outcome'] = 'failed'
        self.assertEqual(self.result()['categories'], ['diagnosis_required'])
        self.args[3]['results'].append(dict(id=A, outcome='passed', attempt=2))
        self.assertEqual(self.result()['inconsistent'], [A])
    def test_invalid_and_stale_artifacts_fail_closed(self):
        for index, key, value in [(2,'ids',[]),(3,'results',[]),(3,'candidate_sha','c'*40),
                                   (3,'run_attempt','2'),(4,'environment_version','other'),
                                   (3,'artifact_url',''),(2,'run_attempt','2'),(3,'workflow_sha','d'*40),(4,'duration_seconds',-1),(4,'tool_versions','python=3.13')]:
            with self.subTest(index=index,key=key):
                args=copy.deepcopy(self.args); args[index][key]=value
                with self.assertRaises(InvalidEvidence): compare(*args)
        self.args[3]['results'].append(copy.deepcopy(self.args[3]['results'][0]))
        with self.assertRaises(InvalidEvidence): self.result()
    def test_wide_failure_cannot_be_silently_ignored(self):
        self.args[4]['results'][0]['outcome'] = 'failed'
        result = self.result()
        self.assertEqual(result['wide_failures'], [A])
        self.assertIn('diagnosis_required', result['categories'])
        self.assertEqual(result['status'], 'failure')
    def test_infrastructure_precedes_test_classification(self):
        self.args[3]['environment_ready']=False
        with self.assertRaises(InfrastructureError): self.result()
    def test_wide_required_skip_even_with_later_pass_is_rejected(self):
        self.args[4]['results'].append(dict(id=A, outcome='skipped', reason='missing dependency', attempt=2))
        result = self.result()
        self.assertEqual(result['wide_unexpected_skip'], [A])
        self.assertEqual(result['status'], 'failure')
    def test_wide_missing_required_does_not_pass(self):
        self.args[4]['results'] = [self.args[4]['results'][0]]
        self.assertEqual(self.result()['missing_wide'], [B])
        self.assertEqual(self.result()['status'], 'failure')
    def test_cli_missing_input_yields_machine_readable_failure(self):
        cmd=[sys.executable, str(Path(__file__).with_name('selected_test_results.py'))]
        for key in ('context','expected','planned','selected','wide'):
            cmd.extend(['--'+key,'nonexistent.json'])
        p=subprocess.run(cmd, text=True, capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout)['categories'], ['invalid_evidence'])


if __name__ == '__main__':
    unittest.main()

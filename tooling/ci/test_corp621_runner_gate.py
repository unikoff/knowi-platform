import copy
import unittest
from unittest.mock import patch, call
import json
import os
import sys
from types import SimpleNamespace

from tooling.ci.corp621_runner_gate import EXPECTED_MANIFEST, expected_mode, strict_object, validate, experimental_profile, main

SHA, BASE, WORKFLOW, HEAD = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 40
OTHER = 'services/runner-pool/tests/test_contracts.py::test_contracts.ContractTests.test_other'


class RunnerGateTests(unittest.TestCase):
    def setUp(self):
        group = {'service': 'runner', 'group_id': 'runner.manifest', 'required': True,
                 'environment': 'legacy.runner', 'selector': {'type': 'ids', 'values': [EXPECTED_MANIFEST]},
                 'reasons': [{'path': 'services/runner-pool/pool_manager.py', 'reason': 'manifest'}],
                 'expansion': {'scope': 'manifest', 'reason': 'manifest-only change'}}
        self.plan = dict(schema_version='1', rules_version='1', event='pr', mode='selected',
                         runner_checks=True, groups=[group], candidate_sha=SHA, base_sha=BASE)
        self.config = {'runner.manifest': 'selected', 'core': 'wide', 'web': 'wide', 'analytics': 'wide'}
        self.trusted = dict(candidate=SHA, base=BASE, workflow=WORKFLOW, head=HEAD,
                            run_id='123', attempt='1', runner_result='success')
        self.context = dict(candidate_sha=SHA, base_sha=BASE, rules_version='1', service='runner',
                            group_id='runner.manifest', run_id='123', run_attempt='1', profile='selected',
                            profile_version='corp621-v1', environment='legacy.runner', environment_version='ubuntu',
                            schema_version='1', workflow_sha=WORKFLOW, tool_versions='python=3.12.10')
        self.planned = dict(self.context, ids=[EXPECTED_MANIFEST])
        self.report = dict(self.context, artifact_url='/temp/artifact', environment_ready=True,
                           duration_seconds=0.3, runtime={'origin': 'github_actions'},
                           results=[dict(id=EXPECTED_MANIFEST, outcome='passed', attempt=1)])

    def check(self):
        return validate(self.plan, self.config, self.context, self.planned, self.report, 'raw output', self.trusted)

    def test_selected_success(self):
        self.assertEqual(self.check(), 'selected')

    def test_unselected_skipped(self):
        self.plan.update(runner_checks=False, groups=[])
        self.trusted['runner_result'] = 'skipped'
        self.assertEqual(validate(self.plan, self.config, None, None, None, None, self.trusted), 'not_selected')
        with self.assertRaises(ValueError):
            validate(self.plan, self.config, self.context, None, None, None, self.trusted)

    def test_wide_compared_to_independent_dynamic_discovery(self):
        group = self.plan['groups'][0]
        group.update(group_id='runner.broad', selector={'type': 'discovery', 'values': ['legacy.runner.release']},
                     expansion={'scope': 'service', 'reason': 'full service'})
        for obj in (self.context, self.planned, self.report):
            obj.update(group_id='runner.broad', profile='wide')
        self.planned['ids'] = [EXPECTED_MANIFEST, OTHER]
        self.report['results'].append(dict(id=OTHER, outcome='passed', attempt=1))
        self.assertEqual(validate(self.plan, self.config, self.context, self.planned, self.report,
                                  'raw', self.trusted, [EXPECTED_MANIFEST, OTHER]), 'wide')
        with self.assertRaises(ValueError):
            validate(self.plan, self.config, self.context, self.planned, self.report, 'raw', self.trusted, [EXPECTED_MANIFEST])

    def test_failure_cases(self):
        changes = ('missing-report', 'no-log', 'stale-base', 'base-null', 'stale-candidate', 'stale-attempt',
                   'stale-workflow', 'other-profile', 'foreign-plan', 'missing-id', 'unexpected-id', 'duplicate-id',
                   'mandatory-skip', 'test-failure', 'subtest-skip', 'not-actions', 'runner-cancelled',
                   'wrong-plan-reason', 'duplicate-group', 'invalid-config', 'empty-env', 'missing-duration')
        for change in changes:
            with self.subTest(change=change):
                plan, config, context, planned, report, trusted = copy.deepcopy((self.plan, self.config, self.context, self.planned, self.report, self.trusted))
                log = 'raw output'
                if change == 'missing-report': report = None
                if change == 'no-log': log = ''
                if change == 'stale-base': report['base_sha'] = SHA
                if change == 'base-null': plan['base_sha'] = None
                if change == 'stale-candidate': planned['candidate_sha'] = BASE
                if change == 'stale-attempt': report['run_attempt'] = '2'
                if change == 'stale-workflow': report['workflow_sha'] = SHA
                if change == 'other-profile': report['profile'] = 'wide'
                if change == 'foreign-plan': plan['candidate_sha'] = BASE
                if change == 'missing-id': report['results'] = []
                if change == 'unexpected-id': report['results'].append(dict(id=OTHER, outcome='passed', attempt=1))
                if change == 'duplicate-id': report['results'].append(copy.deepcopy(report['results'][0]))
                if change == 'mandatory-skip': report['results'][0]['outcome'] = 'skipped'
                if change == 'test-failure': report['results'][0]['outcome'] = 'failed'
                if change == 'subtest-skip': report['results'][0]['subtests'] = [{'id': 'subtest', 'outcome': 'skipped'}]
                if change == 'not-actions': report['runtime']['origin'] = 'local'
                if change == 'runner-cancelled': trusted['runner_result'] = 'cancelled'
                if change == 'wrong-plan-reason': plan['groups'][0]['reasons'][0]['path'] = 'other.py'
                if change == 'duplicate-group': plan['groups'].append(copy.deepcopy(plan['groups'][0]))
                if change == 'invalid-config': config['core'] = 'selected'
                if change == 'empty-env': context['environment_version'] = ''
                if change == 'missing-duration': del report['duration_seconds']
                with self.assertRaises(ValueError):
                    validate(plan, config, context, planned, report, log, trusted)

    def test_duplicate_json_key_rejected(self):
        with self.assertRaises(ValueError):
            strict_object([('id', 'one'), ('id', 'two')])


class ExperimentalProfileTests(unittest.TestCase):
    def setUp(self):
        self.env = dict(GITHUB_EVENT_NAME='pull_request', GITHUB_REPOSITORY='org/repo',
                        PR_HEAD_REPOSITORY='org/repo', PR_BASE_REF='codex/cicd-sprint18-e-base',
                        PR_HEAD_REF='codex/cicd-sprint18-e-core')

    def test_exact_branch_mapping_and_untrusted_contexts(self):
        for branch, profile in (('core', 'core-notifications'), ('web', 'web-operation-row'),
                                ('analytics', 'analytics-telemetry'), ('analytics-negative', 'analytics-telemetry')):
            with self.subTest(branch=branch):
                self.env['PR_HEAD_REF'] = 'codex/cicd-sprint18-e-' + branch
                self.assertEqual(experimental_profile(self.env), profile)
        for key, value in (('GITHUB_EVENT_NAME', 'push'), ('GITHUB_REPOSITORY', ''),
                           ('PR_HEAD_REPOSITORY', 'fork/repo'),
                           ('PR_BASE_REF', 'codex/cicd-sprint18-e-base-extra'),
                           ('PR_HEAD_REF', 'codex/cicd-sprint18-e-core-extra'),
                           ('PR_HEAD_REF', 'codex/cicd-sprint18-e-analytics-negative-extra'),
                           ('PR_HEAD_REF', 'CODEX/cicd-sprint18-e-core')):
            with self.subTest(key=key, value=value):
                self.assertIsNone(experimental_profile(dict(self.env, **{key: value})))

    def test_gate_recomputes_with_same_profile_and_rejects_bad_fallback(self):
        plan = {'runner_checks': True}
        env = dict(self.env, GITHUB_SHA=SHA, PR_BASE=BASE, PR_HEAD=HEAD,
                   GITHUB_WORKFLOW_SHA=WORKFLOW, GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1',
                   RUNNER_RESULT='success', PLAN=json.dumps(plan))
        replies = [SimpleNamespace(stdout=SHA, returncode=0), SimpleNamespace(returncode=0),
                   SimpleNamespace(returncode=0), SimpleNamespace(stdout=json.dumps(plan), returncode=0)]
        with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', ['gate', '--evidence', 'unused']), \
             patch('tooling.ci.corp621_runner_gate.subprocess.run', side_effect=replies) as run:
            self.assertEqual(main(), 0)
            self.assertEqual(run.call_args.args[0][-2:], ['--experimental-profile', 'core-notifications'])
        env['RUNNER_RESULT'] = 'skipped'
        with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', ['gate', '--evidence', 'unused']), \
             patch('tooling.ci.corp621_runner_gate.subprocess.run', side_effect=replies):
            self.assertEqual(main(), 1)
        env['RUNNER_RESULT'] = 'success'
        replies[-1] = SimpleNamespace(stdout=json.dumps({'runner_checks': False}), returncode=0)
        with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', ['gate', '--evidence', 'unused']), \
             patch('tooling.ci.corp621_runner_gate.subprocess.run', side_effect=replies):
            self.assertEqual(main(), 1)


if __name__ == '__main__':
    unittest.main()

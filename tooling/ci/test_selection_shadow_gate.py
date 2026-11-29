"""Fixture-only regression checks; no GitHub or service execution is implied."""
import copy
import unittest

from tooling.ci.selection_shadow_gate import evaluate, InvalidEvidence

SHA, BASE = 'a' * 40, 'b' * 40
RULE = ('runner', 'runner.test', 'discovery', 'fixture.runner')
ID = 'services/runner-pool/tests/test_contracts.py::test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted'


class ShadowGateTests(unittest.TestCase):
    def setUp(self):
        self.plan = {'schema_version': '1', 'rules_version': '1', 'candidate_sha': SHA, 'base_sha': BASE,
                     'event': 'pr', 'mode': 'selected', 'empty_reason': None, 'groups': [
                         {'service': 'runner', 'group_id': 'runner.test', 'required': True,
                          'selector': {'type': 'discovery', 'values': ['fixture.runner']},
                          'environment': 'ubuntu', 'reasons': [{'path': 'runner/file.py', 'reason': 'fixture'}],
                          'expansion': {'scope': 'fixture', 'reason': 'fixture'}}]}
        shared = dict(candidate_sha=SHA, base_sha=BASE, rules_version='1', service='runner', group_id='runner.test')
        def run(profile, run_id):
            return dict(run_id=run_id, run_attempt='1', profile=profile, workflow_sha='c' * 40,
                        profile_version='v1', environment='ubuntu', environment_version='1',
                        tool_versions='python=3.12.10')
        selected, wide = run('selected', '123'), run('wide', '124')
        context = dict(**shared, selected=selected, wide=wide, owner='runner', selection_reason='fixture', reproduction='fixture')
        expected = dict(**shared, schema_version='1', source='independent fixture', ids=[dict(id=ID, required=True)])
        planned = dict(**shared, **selected, schema_version='1', ids=[ID])
        def report(run_data):
            return dict(**shared, **run_data, schema_version='1', artifact_url='fixture://raw',
                        environment_ready=True, duration_seconds=1.0,
                        results=[dict(id=ID, outcome='passed', attempt=1)])
        self.bundles = [dict(context=context, expected=expected, planned=planned,
                             selected=report(selected), wide=report(wide))]

    def check(self):
        return evaluate(self.plan, self.bundles, SHA, allowed_selectors={RULE})

    def test_expected_fixture_passes(self):
        self.assertEqual(self.check()[0]['status'], 'success')

    def test_missing_invalid_and_stale_inputs_fail(self):
        for change in ('missing', 'stale', 'invalid-plan', 'skip', 'empty-report', 'extra-group', 'unknown-rule', 'wide-failed'):
            with self.subTest(change=change):
                plan, bundles = copy.deepcopy(self.plan), copy.deepcopy(self.bundles)
                if change == 'missing': bundles.clear()
                if change == 'stale': bundles[0]['selected']['candidate_sha'] = BASE
                if change == 'invalid-plan': plan['schema_version'] = '2'
                if change == 'skip': bundles[0]['selected']['results'][0].update(outcome='skipped', reason='fixture')
                if change == 'empty-report': bundles[0]['selected']['results'] = []
                if change == 'extra-group': bundles.append(copy.deepcopy(bundles[0]))
                if change == 'unknown-rule': plan['groups'][0]['selector']['values'] = ['unknown']
                if change == 'wide-failed': bundles[0]['wide']['results'][0]['outcome'] = 'failed'
                with self.assertRaises(InvalidEvidence):
                    evaluate(plan, bundles, SHA, allowed_selectors={RULE})

    def test_docs_only_requires_independent_paths(self):
        self.plan.update(groups=[], empty_reason='no application checks for changed paths')
        self.assertEqual(evaluate(self.plan, [], SHA, changed_paths=['docs/readme.md']), [])
        for paths in ([], ['services/unknown.py'], ['docs/multicourse/a.md'], ['docs/../secret.md']):
            with self.subTest(paths=paths), self.assertRaises(InvalidEvidence):
                evaluate(self.plan, [], SHA, changed_paths=paths)

    def test_exact_id_selector_must_match_planned_ids(self):
        self.plan['groups'][0]['selector'] = {'type': 'ids', 'values': [ID]}
        allowed = {('runner', 'runner.test', 'ids', ID)}
        self.assertEqual(evaluate(self.plan, self.bundles, SHA, allowed_selectors=allowed)[0]['status'], 'success')
        self.bundles[0]['planned']['ids'] = ['different-id']
        with self.assertRaises(InvalidEvidence):
            evaluate(self.plan, self.bundles, SHA, allowed_selectors=allowed)


if __name__ == '__main__':
    unittest.main()

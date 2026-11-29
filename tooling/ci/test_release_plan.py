import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
import shutil
import stat
import uuid
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('release_plan', Path(__file__).with_name('release_plan.py'))
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)


class ReleasePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(__file__).resolve().parent / ('.release-plan-test-' + uuid.uuid4().hex)
        self.tmp.mkdir()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.write('initial.txt', 'initial')
        self.commit('initial')
        self.source = self.sha()
        self.digests = {field: 'sha256:' + str(i) * 64 for i, field in enumerate(rp.DIGEST_FIELDS.values(), 1)}
        self.write(rp.RELEASE, json.dumps(dict(source_sha=self.source, **self.digests)))
        self.git('add', '.')
        self.git('-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
                 'commit', '-qm', 'chore(preview): update image digests [skip ci]')
        self.published = self.sha()

    def tearDown(self):
        os.chdir(self.old_cwd)
        def writable_retry(function, path, _error):
            os.chmod(path, stat.S_IWRITE)
            for attempt in range(20):
                try:
                    function(path)
                    return
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
        shutil.rmtree(self.tmp, onexc=writable_retry)

    def git(self, *args):
        return subprocess.check_output(['git', *args], stderr=subprocess.PIPE).decode().strip()

    def write(self, path, text):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-qm', message)

    def sha(self):
        return self.git('rev-parse', 'HEAD')

    def test_frontend_lesson_rebuilds_core_migrations_and_frontend_only(self):
        self.write('courses/backend/frontend/course/Lesson.tsx', 'lesson')
        self.commit('lesson')
        result = rp.plan('push', self.sha(), self.published)
        self.assertEqual(result['build'], ['core', 'core-migrations', 'frontend'])
        self.assertFalse(result['analytics_checks'])
        self.assertFalse(result['core_rehearsal'])
        self.assertEqual(set(result['reuse']), {'runner-pool', 'analytics'})
        self.assertEqual(result['image_sources']['analytics'], self.source)

    def test_failed_push_changes_are_included_even_when_event_before_is_later(self):
        self.write('services/analytics/pymentor_analytics/app.py', 'a')
        self.commit('failed release')
        failed = self.sha()
        self.write('apps/web/src/index.ts', 'b')
        self.commit('new release')
        result = rp.plan('push', self.sha(), failed)
        self.assertEqual(result['build'], ['frontend', 'analytics'])
        self.assertTrue(result['analytics_checks'])
        self.assertTrue(result['analytics_rehearsal'])
        self.assertEqual(result['base_sha'], self.source)
        planned_paths = {reason['path'] for group in result['groups'] for reason in group['reasons']}
        self.assertIn('services/analytics/pymentor_analytics/app.py', planned_paths)
        self.assertIn('apps/web/src/index.ts', planned_paths)

    def test_shared_course_backend_exercises_analytics_contracts(self):
        self.write('courses/shared/backend/catalog.py', 'shared')
        self.commit('shared')
        result = rp.plan('push', self.sha(), self.published)
        self.assertEqual(result['build'], ['core', 'core-migrations', 'frontend'])
        self.assertTrue(result['analytics_checks'])
        self.assertFalse(result['core_rehearsal'])

    def test_database_change_gates_rehearsals_without_rebuilding_unrelated_images(self):
        self.write('services/core-api/migrations/versions/new.py', 'new schema')
        self.commit('migration')
        result = rp.plan('push', self.sha(), self.published)
        self.assertEqual(result['build'], ['core-migrations'])
        self.assertTrue(result['core_rehearsal'])
        self.assertTrue(result['analytics_rehearsal'])

    def test_web_analytics_client_keeps_contract_checks(self):
        self.write('apps/web/src/features/analytics-tracker/client.ts', 'client')
        self.commit('browser analytics')
        result = rp.plan('push', self.sha(), self.published)
        self.assertEqual(result['build'], ['frontend'])
        self.assertTrue(result['analytics_checks'])
        self.assertFalse(result['core_rehearsal'])

    def test_web_styles_only_reuse_other_images_and_skip_analytics(self):
        self.write('apps/web/src/lesson.css', 'body { color: inherit }')
        self.commit('styles')
        result = rp.plan('push', self.sha(), self.published)
        self.assertEqual(result['build'], ['frontend'])
        self.assertFalse(result['analytics_checks'])
        self.assertFalse(result['core_rehearsal'])
        self.assertFalse(result['core_checks'])
        self.assertTrue(result['web_checks'])

    def test_service_ownership_and_contract_boundaries(self):
        scenarios = {
            'apps/web/src/example.css': ('web',),
            'apps/web/src/shared/ui/VisualHeading.tsx': ('web',),
            'apps/web/src/features/example.ts': ('core', 'web', 'analytics'),
            'apps/web/src/shared/api/client.ts': ('core', 'web', 'analytics'),
            'apps/web/src/shared/api/contracts/account.ts': ('core', 'web'),
            'apps/web/src/features/learning/api.ts': ('core', 'web', 'runner'),
            'services/analytics/pymentor_analytics/app/telemetry.py': ('analytics',),
            'services/analytics/pymentor_analytics/contracts/producer_v1.py': ('core', 'web', 'analytics'),
            'services/analytics/migrations/versions/new.py': ('analytics',),
            'services/core-api/pymentor_core/modules/notifications/policy.py': ('core',),
            'services/core-api/pymentor_core/modules/analytics_delivery/contracts.py': ('core', 'web', 'analytics'),
            'services/core-api/migrations/versions/new.py': ('core', 'analytics'),
            'services/core-api/tests/test_api.py': ('core',),
            'services/runner-pool/pool_manager.py': ('runner',),
            'services/runner-pool/pool_service.py': ('core', 'web', 'runner'),
            'services/runner-pool/tests/test_runner.py': ('runner',),
            'courses/backend/frontend/course/Lesson.tsx': ('core', 'web'),
            'courses/shared/backend/catalog.py': ('core', 'web', 'analytics'),
            'docs/example.md': (),
            'unknown/file.txt': rp.SERVICE_CHECKS,
        }
        for path, expected in scenarios.items():
            with self.subTest(path=path):
                self.assertEqual(rp.classify(path).checks, expected)

    def test_web_and_analytics_changes_run_only_their_suites(self):
        self.write('apps/web/src/shared/ui/VisualHeading.tsx', 'web')
        self.commit('web')
        web = self.sha()
        self.write('services/analytics/pymentor_analytics/app/telemetry.py', 'analytics')
        self.commit('analytics')
        for result, expected, builds in (
            (rp.plan('pr', web, base_ref=self.published), {'web'}, ['frontend']),
            (rp.plan('pr', self.sha(), base_ref=web), {'analytics'}, ['analytics']),
            (rp.plan('push', self.sha(), self.published), {'web', 'analytics'}, ['frontend', 'analytics']),
        ):
            with self.subTest(builds=builds):
                selected = {service for service in rp.SERVICE_CHECKS if result[f'{service}_checks']}
                self.assertEqual(selected, expected)
                self.assertEqual(set(result['check_reasons']), expected)
                self.assertEqual(result['build'], builds)
                self.assertFalse(result['core_rehearsal'])
                self.assertFalse(result['analytics_rehearsal'])

    def test_moving_a_contract_preserves_old_and_new_ownership(self):
        contract = Path('services/analytics/pymentor_analytics/contracts/example.py')
        self.write(contract, 'shared contract')
        self.commit('shared contract')
        base = self.sha()
        target = Path('apps/web/src/shared/ui/example.py')
        target.parent.mkdir(parents=True)
        contract.rename(target)
        self.commit('move contract')
        result = rp.plan('pr', self.sha(), base_ref=base)
        self.assertTrue(result['core_checks'])
        self.assertTrue(result['web_checks'])
        self.assertTrue(result['analytics_checks'])
        self.assertFalse(result['runner_checks'])
        self.assertTrue(result['analytics_rehearsal'])

    def test_runner_tests_are_isolated_without_rebuilding(self):
        self.write('services/runner-pool/tests/test_contracts.py', 'runner')
        self.commit('runner tests')
        result = rp.plan('push', self.sha(), self.published)
        self.assertTrue(result['runner_checks'])
        self.assertFalse(result['core_checks'])
        self.assertFalse(result['web_checks'])
        self.assertFalse(result['analytics_checks'])
        self.assertFalse(result['deploy'])

    def test_manual_or_incomplete_manifest_falls_back(self):
        self.write(rp.RELEASE, json.dumps(dict(source_sha=self.source, **self.digests)))
        self.write(rp.RELEASE, Path(rp.RELEASE).read_text() + '\n')
        self.commit('manual')
        self.assertEqual(rp.plan('push', self.sha(), self.sha())['build'], list(rp.IMAGES))
        self.assertEqual(rp.plan('push', self.sha(), 'missing')['build'], list(rp.IMAGES))
        del self.digests['analytics_digest']
        self.write(rp.RELEASE, json.dumps(dict(source_sha=self.sha(), **self.digests)))
        self.commit('incomplete')
        self.assertEqual(rp.plan('push', self.sha(), self.sha())['build'], list(rp.IMAGES))

    def test_pr_never_reuses_and_docs_do_not_deploy(self):
        self.write('docs/example.md', 'words')
        self.commit('docs')
        result = rp.plan('pr', self.sha(), base_ref=self.published)
        self.assertEqual(result['build'], [])
        self.assertEqual(result['reuse'], {})
        self.assertFalse(result['deploy'])
        self.assertFalse(result['core_checks'])
        self.assertFalse(result['web_checks'])
        self.assertTrue(all(sha == self.sha() for sha in result['image_sources'].values()))
        pushed = rp.plan('push', self.sha(), self.published)
        self.assertFalse(pushed['deploy'])
        self.assertEqual(set(pushed['reuse']), set(rp.IMAGES))

    def test_gitops_change_after_publication_deploys_even_if_before_event(self):
        self.write('infra/gitops/preview/applications.json', '{}')
        self.commit('manual manifest change')
        previous = self.sha()
        self.write('docs/example.md', 'words')
        self.commit('docs')
        result = rp.plan('push', self.sha(), previous)
        self.assertTrue(result['deploy'])
        self.assertEqual(result['build'], list(rp.IMAGES))

    def test_removing_generated_release_file_cannot_be_treated_as_no_change(self):
        Path(rp.RELEASE).unlink()
        self.commit('remove release record')
        result = rp.plan('push', self.sha(), self.published)
        self.assertTrue(result['deploy'])
        self.assertEqual(result['build'], list(rp.IMAGES))

    def test_unknown_and_full_override_are_conservative(self):
        self.write('unmapped.txt', 'unknown')
        self.commit('unknown')
        for result in (rp.plan('push', self.sha(), self.published),
                       rp.plan('push', self.sha(), self.published, force=True)):
            self.assertEqual(result['build'], list(rp.IMAGES))
            self.assertTrue(result['analytics_checks'])
            self.assertTrue(result['core_rehearsal'])
            self.assertTrue(result['core_checks'])
            self.assertTrue(result['web_checks'])
            self.assertTrue(result['runner_checks'])


    def test_manifest_scope_requires_only_manifest_body_change(self):
        path = 'services/runner-pool/pool_manager.py'
        self.write(path, "import os\ndef manifest(x):\n    return {'spec': {'backoffLimit': 0}}\ndef other():\n    return 1\n")
        self.commit('runner baseline')
        base = self.sha()
        self.write(path, "import os\ndef manifest(x):\n    return {'spec': {'backoffLimit': 1}}\ndef other():\n    return 1\n")
        self.commit('manifest body')
        self.assertTrue(rp.only_manifest_body_changed(base, self.sha()))
        manifest = self.sha()
        self.write(path, "import os\ndef manifest(x):\n    return {'spec': {'backoffLimit': False}}\ndef other():\n    return 1\n")
        self.commit('manifest type change')
        self.assertFalse(rp.only_manifest_body_changed(base, self.sha()))
        self.write(path, "import os\ndef manifest(x):\n    return {'spec': {'backoffLimit': 1}}\ndef other():\n    return 2\n")
        self.commit('other body')
        self.assertFalse(rp.only_manifest_body_changed(manifest, self.sha()))
        self.write(path, "import sys\ndef manifest(x):\n    return {'spec': {'backoffLimit': 2}}\ndef other():\n    return 2\n")
        self.commit('import and body')
        self.assertFalse(rp.only_manifest_body_changed(manifest, self.sha()))
        self.assertFalse(rp.only_manifest_body_changed(self.source, self.sha()))
        self.write(path, "import os\ndef manifest(x):\n    return {'spec': {'backoffLimit': dangerous()}}\ndef other():\n    return 1\n")
        self.commit('executable expression in manifest')
        self.assertFalse(rp.only_manifest_body_changed(base, self.sha()))
        self.write(path, 'def manifest(:\n')
        self.commit('bad syntax')
        self.assertFalse(rp.only_manifest_body_changed(manifest, self.sha()))


    def test_group_plan_unions_exact_runner_and_analytics_and_finds_new_tests(self):
        path = 'services/runner-pool/pool_manager.py'
        self.write(path, "def manifest(x):\n    return {'spec': {'backoffLimit': 0}}\n")
        self.commit('baseline manager')
        base = self.sha()
        self.write(path, "def manifest(x):\n    return {'spec': {'backoffLimit': 1}}\n")
        self.commit('manifest literal')
        runner = rp.plan('pr', self.sha(), base_ref=base)
        self.assertEqual(runner['schema_version'], '1')
        self.assertEqual(runner['mode'], 'selected')
        self.assertEqual(runner['base_sha'], base)
        self.assertEqual([(g['service'], g['group_id'], g['selector']) for g in runner['groups']],
                         [('runner', 'runner.manifest', {'type': 'ids', 'values': [rp.RUNNER_MANIFEST_ID]})])
        self.write('services/analytics/pymentor_analytics/app/telemetry.py', 'telemetry')
        self.commit('instrumentation')
        combined = rp.plan('pr', self.sha(), base_ref=base)
        self.assertEqual([(g['service'], g['group_id']) for g in combined['groups']],
                         [('analytics', 'analytics.broad'), ('runner', 'runner.manifest')])
        self.write('services/runner-pool/tests/test_new.py', 'new test')
        self.commit('new test')
        expanded = rp.plan('pr', self.sha(), base_ref=base)
        runner_group = next(g for g in expanded['groups'] if g['service'] == 'runner')
        self.assertEqual(runner_group['group_id'], 'runner.broad')
        self.assertEqual(runner_group['selector'], {'type': 'discovery', 'values': ['legacy.runner.release']})
        self.assertEqual({r['path'] for r in runner_group['reasons']}, {path, 'services/runner-pool/tests/test_new.py'})

    def test_group_plan_docs_unknown_and_missing_base(self):
        self.write('docs/example.md', 'docs')
        self.commit('docs')
        docs = rp.plan('pr', self.sha(), base_ref=self.published)
        self.assertEqual(docs['groups'], [])
        self.assertTrue(docs['empty_reason'])
        self.assertEqual(docs['mode'], 'selected')
        missing = rp.plan('pr', self.sha(), base_ref='missing')
        self.assertEqual(missing['mode'], 'full')
        self.assertIsNone(missing['base_sha'])
        self.assertTrue(missing['base_unavailable_reason'])
        self.assertEqual({g['service'] for g in missing['groups']}, set(rp.SERVICE_CHECKS))
        self.assertEqual({g['group_id'] for g in missing['groups'] if 'rehearsal' in g['group_id']},
                         {'core.rehearsal', 'analytics.rehearsal'})
        self.write('other/unknown.py', 'unknown')
        self.commit('unknown')
        unknown = rp.plan('pr', self.sha(), base_ref=self.published)
        self.assertEqual(unknown['mode'], 'full')
        self.assertEqual(unknown['base_sha'], self.published)
        self.assertTrue(all(any(r['path'] == 'other/unknown.py' for r in g['reasons']) for g in unknown['groups']))

    def test_group_plan_move_records_both_paths(self):
        old = Path('services/analytics/pymentor_analytics/contracts/example.py')
        self.write(old, 'shared contract')
        self.commit('contract')
        base = self.sha()
        new = Path('apps/web/src/shared/ui/example.py')
        new.parent.mkdir(parents=True)
        old.rename(new)
        self.commit('move')
        result = rp.plan('pr', self.sha(), base_ref=base)
        web = next(g for g in result['groups'] if g['group_id'] == 'web.broad')
        self.assertEqual({r['path'] for r in web['reasons']}, {old.as_posix(), new.as_posix()})
        self.assertEqual(len({(g['service'], g['group_id']) for g in result['groups']}), len(result['groups']))


    def test_cross_service_contract_groups_are_required(self):
        cases = (
            ('apps/web/src/shared/api/contracts/account.ts', 'core.account-web-contract'),
            ('services/analytics/pymentor_analytics/contracts/v2.py', 'analytics.browser-chain-contract'),
            ('services/runner-pool/pool_service.py', 'runner.core-web-contract'),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                base = self.sha()
                self.write(path, 'changed')
                self.commit(expected)
                result = rp.plan('pr', self.sha(), base_ref=base)
                group = next(g for g in result['groups'] if g['group_id'] == expected)
                self.assertTrue(group['required'])
                self.assertEqual(group['reasons'], [{'path': path, 'reason': 'cross-service contract changed'}])
                self.assertEqual(group['expansion']['scope'], 'cross-service')


    def test_invalid_candidate_fails_and_git_diff_error_goes_full(self):
        with self.assertRaisesRegex(ValueError, 'candidate commit cannot be resolved'):
            rp.plan('pr', 'missing-candidate', base_ref=self.published)
        original_git = rp.git
        def failing_diff(*args):
            if args[0] == 'diff':
                raise subprocess.CalledProcessError(1, args)
            return original_git(*args)
        with mock.patch.object(rp, 'git', side_effect=failing_diff):
            result = rp.plan('pr', self.published, base_ref=self.source)
        self.assertEqual(result['mode'], 'full')
        self.assertIsNone(result['base_sha'])
        self.assertIn('conservative fallback', result['base_unavailable_reason'])
        with mock.patch.object(rp, 'ancestor', return_value=False):
            result = rp.plan('pr', self.published, base_ref=self.source)
        self.assertEqual(result['mode'], 'full')
        self.assertIn('not an ancestor', result['base_unavailable_reason'])


    def test_experimental_profiles_are_exact_pr_only_and_opt_in(self):
        expected = {
            'core-notifications': ('core.notifications.http', 'core.notifications.http', 'core-http-pg16-redis7'),
            'web-operation-row': ('web.admin.operation-row', 'web-operation-row-v1', 'web-node24.18'),
            'analytics-telemetry': ('analytics.observability', 'analytics-observability-v1', 'analytics-ci-python31216'),
        }
        for profile, (group_id, rule, environment) in expected.items():
            with self.subTest(profile=profile):
                rule_def = rp.EXPERIMENTAL_PROFILES[profile]
                path = rule_def['path']
                original = '\n'.join(dict.fromkeys(old for old, _ in rule_def['replacements'])) + '\n'
                self.write(path, original)
                self.commit('baseline ' + profile)
                base = self.sha()
                for old, new in rule_def['replacements']:
                    changed = original.replace(old, new, 1)
                    self.write(path, changed)
                    self.commit('experimental ' + profile)
                    selected = rp.plan('pr', self.sha(), base_ref=base, experimental_profile=profile)
                    groups = [g for g in selected['groups'] if g['group_id'] == group_id]
                    self.assertEqual(len(groups), 1)
                    self.assertEqual(groups[0]['selector'], {'type': 'discovery', 'values': [rule]})
                    self.assertEqual(groups[0]['environment'], environment)
                    self.assertEqual(groups[0]['reasons'][0]['path'], path)
                    self.assertEqual({g['service'] for g in selected['groups']}, {rule_def['service']})
                    for service in rp.SERVICE_CHECKS:
                        self.assertEqual(selected[f'{service}_checks'], service == rule_def['service'])
                    self.assertEqual(selected['rules_version'], f'1-experimental.{profile}')
                    ordinary = rp.plan('pr', self.sha(), base_ref=base)
                    self.assertNotIn(group_id, {g['group_id'] for g in ordinary['groups']})
                    self.assertEqual(ordinary['rules_version'], '1')
                self.write(path, original.replace(rule_def['replacements'][0][0], rule_def['replacements'][0][1], 1) + 'extra unrelated change')
                self.commit('additional change')
                expanded = rp.plan('pr', self.sha(), base_ref=base, experimental_profile=profile)
                self.assertNotIn(group_id, {g['group_id'] for g in expanded['groups']})
                self.assertIn(rule_def['service'] + '.broad', {g['group_id'] for g in expanded['groups']})
                self.assertIn('guard failed', next(g for g in expanded['groups'] if g['group_id'] == rule_def['service'] + '.broad')['expansion']['reason'])
        with self.assertRaisesRegex(ValueError, 'PR-only'):
            rp.plan('push', self.sha(), self.published, experimental_profile='core-notifications')
        with self.assertRaisesRegex(ValueError, 'unknown experimental'):
            rp.plan('pr', self.sha(), base_ref=self.published, experimental_profile='unknown')

    def test_experimental_guard_rejects_other_paths_and_duplicate_match(self):
        definition = rp.EXPERIMENTAL_PROFILES['core-notifications']
        path = definition['path']
        original = 'base = retry_after\n'
        self.write(path, original)
        self.commit('baseline')
        base = self.sha()
        self.write(path, 'base = int(retry_after)\n')
        self.write('docs/unrelated.md', 'extra')
        self.commit('mixed')
        result = rp.plan('pr', self.sha(), base_ref=base, experimental_profile='core-notifications')
        self.assertIn('core.broad', {g['group_id'] for g in result['groups']})
        self.assertNotIn('core.notifications.http', {g['group_id'] for g in result['groups']})
        self.write(path, original * 2)
        self.commit('duplicate base')
        base = self.sha()
        self.write(path, original.replace('base = retry_after', 'base = int(retry_after)', 1) + original)
        self.commit('duplicate match')
        result = rp.plan('pr', self.sha(), base_ref=base, experimental_profile='core-notifications')
        self.assertIn('core.broad', {g['group_id'] for g in result['groups']})
        self.assertNotIn('core.notifications.http', {g['group_id'] for g in result['groups']})


if __name__ == '__main__':
    unittest.main()

"""Compute a conservative, read-only release plan from Git history."""
import argparse
import ast
import copy
import json
import re
import subprocess
from typing import NamedTuple

IMAGES = ('core', 'core-migrations', 'frontend', 'runner-pool', 'analytics')
DIGEST_FIELDS = dict(zip(IMAGES, ('core_digest', 'migration_digest', 'frontend_digest', 'runner_digest', 'analytics_digest')))
RELEASE = 'infra/gitops/preview/release.json'
PUBLISHED_FILES = {'infra/gitops/preview/release.json', 'infra/gitops/preview/applications.json',
                   'infra/gitops/preview/kustomization.yaml', 'infra/gitops/preview/runner.json'}
SHA = re.compile(r'[0-9a-f]{40}\Z')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
SERVICE_CHECKS = ('core', 'web', 'analytics', 'runner')
CORE_IMAGES = ('core', 'core-migrations')
CORE_WEB = ('core', 'web')
CORE_WEB_ANALYTICS = (*CORE_WEB, 'analytics')
CORE_WEB_RUNNER = (*CORE_WEB, 'runner')
SCHEMA_VERSION = '1'
RULES_VERSION = '1'
RUNNER_MANIFEST_ID = ('services/runner-pool/tests/test_contracts.py::'
                      'test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted')

WEB_PRESENTATION = ('.css', '.svg', '.png', '.webp', '.jpg', '.woff', '.woff2', '.md')


class Scope(NamedTuple):
    reason: str
    checks: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    core_rehearsal: bool = False
    analytics_rehearsal: bool = False
    deploy: bool = False


def git(*args):
    return subprocess.check_output(['git', *args], stderr=subprocess.PIPE)


def revision(ref):
    value = git('rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode('ascii').strip()
    if not SHA.fullmatch(value):
        raise ValueError('invalid commit SHA')
    return value


def ancestor(older, newer):
    return subprocess.run(['git', 'merge-base', '--is-ancestor', older, newer],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def full(head, why, event, base_sha=None):
    result = dict(build=list(IMAGES), reuse={}, image_sources={name: head for name in IMAGES},
                core_checks=True, web_checks=True, analytics_checks=True,
                runner_checks=True, core_rehearsal=True, analytics_rehearsal=True,
                deploy=True, reasons=[why], check_reasons=dict.fromkeys(SERVICE_CHECKS, why))
    return with_groups(result, event, head, base_sha, why, [], force_full=True)


def baseline(ref, head):
    ref = revision(ref)
    if not ancestor(ref, head):
        raise ValueError('baseline ref is not an ancestor of head')
    document = json.loads(git('show', f'{ref}:{RELEASE}').decode('utf-8'))
    if not isinstance(document, dict):
        raise ValueError('release metadata is not an object')
    source = document.get('source_sha')
    if not isinstance(source, str) or not SHA.fullmatch(source) or not ancestor(source, ref):
        raise ValueError('release source is invalid or not an ancestor of baseline')
    last = git('log', '-1', '--format=%H', ref, '--', RELEASE).decode('ascii').strip()
    fields = git('show', '-s', '--format=%P%n%ae%n%s', last).decode('utf-8').splitlines()
    if fields != [source, '41898282+github-actions[bot]@users.noreply.github.com',
                  'chore(preview): update image digests [skip ci]']:
        raise ValueError('release metadata is not from the expected publication commit')
    digests = {}
    for name, field in DIGEST_FIELDS.items():
        value = document.get(field)
        if not isinstance(value, str) or not DIGEST.fullmatch(value):
            raise ValueError(f'missing or invalid {field}')
        digests[name] = value
    sources = document.get('image_sources')
    if sources is None:
        sources = {name: source for name in IMAGES}
    if not isinstance(sources, dict) or set(sources) != set(IMAGES):
        raise ValueError('incomplete image_sources')
    for value in sources.values():
        if not isinstance(value, str) or not SHA.fullmatch(value) or not ancestor(value, source):
            raise ValueError('invalid image source or source is not an ancestor')
    return source, digests, sources, last


def web_scope(path):
    images = ('frontend',)
    if path.endswith(WEB_PRESENTATION) or path.startswith(('src/shared/ui/', 'src/shared/brand/')) or path in {
        'src/app/StartupScreen.tsx', 'src/app/NotFoundPage.tsx',
    }:
        return Scope('Web presentation', ('web',), images)
    if path == 'src/features/learning/api.ts':
        return Scope('Web client of Core and Runner', CORE_WEB_RUNNER, images)
    if path.startswith('src/shared/api/contracts/') or path in {
        'src/features/auth/api.ts', 'src/features/admin/api.ts', 'src/features/admin/scopedApi.ts',
    }:
        return Scope('Web client of Core', CORE_WEB, images)
    return Scope('Web integration or unclassified Web runtime', CORE_WEB_ANALYTICS, images)


def core_scope(path):
    if path.startswith('tests/') or path.endswith('.md'):
        return Scope('Core tests or documentation', ('core',))
    if path.startswith(('migrations/', 'alembic', 'requirements-migration.txt', 'tools/analytics_transfer/')):
        return Scope('Core migration or Analytics transfer', ('core', 'analytics'), ('core-migrations',),
                     core_rehearsal=True, analytics_rehearsal=True)
    relative = path.removeprefix('pymentor_core/')
    database = path.startswith(('requirements', 'Dockerfile')) or relative.startswith((
        'adapters/postgres/', 'adapters/sql/', 'app/schema_policy.py', 'app/database',
    ))
    if database:
        return Scope('Core database or runtime dependency', CORE_WEB_ANALYTICS, CORE_IMAGES,
                     core_rehearsal=True, analytics_rehearsal=True)
    if path.startswith('contracts/') or 'analytics' in relative:
        return Scope('Core and Analytics integration', CORE_WEB_ANALYTICS, CORE_IMAGES)
    if relative.startswith(('adapters/legacy_runner/', 'modules/practice/')):
        return Scope('Core execution integration', CORE_WEB_RUNNER, CORE_IMAGES)
    if relative == 'modules/learning/api/service.py':
        return Scope('Core learning service and remote Runner client', SERVICE_CHECKS, CORE_IMAGES)
    if relative.startswith('adapters/telegram/') or relative in {
        'modules/notifications/policy.py', 'modules/notifications/review_policy.py',
    }:
        return Scope('Private Core notification implementation', ('core',), CORE_IMAGES)
    if relative.startswith(('modules/identity/api/', 'modules/learning/api/', 'app/', 'shared/')):
        return Scope('Core runtime shared with Web and Analytics', CORE_WEB_ANALYTICS, CORE_IMAGES)
    return Scope('Core runtime consumed by Web', CORE_WEB, CORE_IMAGES)


def analytics_scope(path):
    if path.endswith('.md'):
        return Scope('Analytics documentation', ('analytics',))
    if path.startswith(('tests/', 'tools/', 'bench/')):
        return Scope('Analytics tests, tooling or benchmark', ('analytics',), analytics_rehearsal=True)
    images = ('analytics',)
    if path.startswith(('migrations/', 'alembic', 'requirements', 'Dockerfile')):
        return Scope('Analytics database or runtime dependency', ('analytics',), images, analytics_rehearsal=True)
    relative = path.removeprefix('pymentor_analytics/')
    if path.startswith('contracts/') or '/api/' in relative or relative.startswith((
        'contracts/', 'adapters/auth/', 'adapters/core_privacy/', 'adapters/privacy_authority/',
        'modules/analytics/core_transfer/', 'app/core_transfer_runtime.py', 'app/factory.py', 'app/config.py',
    )):
        return Scope('Analytics contract consumed by Core or Web', CORE_WEB_ANALYTICS, images,
                     analytics_rehearsal=True)
    if relative == 'app/telemetry.py':
        return Scope('Private Analytics instrumentation', ('analytics',), images)
    return Scope('Analytics runtime', ('analytics',), images, analytics_rehearsal=True)


def classify(path):
    """Select suites and images from repository ownership and contract boundaries."""
    if path.startswith('apps/web/'):
        return web_scope(path.removeprefix('apps/web/'))
    if path.startswith('courses/') and '/frontend/' in path:
        return Scope('Course frontend copied by Core and Web', CORE_WEB, (*CORE_IMAGES, 'frontend'))
    if path.startswith('courses/'):
        content_only = '/backend/plans/' in path and path.endswith('.md')
        checks = CORE_WEB if content_only else CORE_WEB_ANALYTICS
        return Scope('Shared course content and runtime', checks, (*CORE_IMAGES, 'frontend'))
    if path.startswith('services/runner-pool/'):
        runner_path = path.removeprefix('services/runner-pool/')
        if runner_path.startswith('tests/') or runner_path.endswith('.md'):
            return Scope('Runner tests or documentation', ('runner',))
        if runner_path == 'pool_manager.py':
            return Scope('Private Runner pool manager', ('runner',), ('runner-pool',))
        return Scope('Runner execution boundary', CORE_WEB_RUNNER, ('runner-pool',))
    if path.startswith('services/core-api/'):
        return core_scope(path.removeprefix('services/core-api/'))
    if path.startswith('services/analytics/'):
        return analytics_scope(path.removeprefix('services/analytics/'))
    if path.startswith(('infra/gitops/analytics/', 'infra/analytics-local/', 'infra/helm/analytics/')):
        return Scope('Analytics deployment configuration', ('analytics',), analytics_rehearsal=True, deploy=True)
    if path.startswith('docs/') and path.endswith('.md') and not path.startswith('docs/multicourse/'):
        return Scope('Project documentation')
    return Scope('Shared infrastructure or unknown ownership', SERVICE_CHECKS, IMAGES,
                 core_rehearsal=True, analytics_rehearsal=True)



def only_manifest_body_changed(source, head):
    """Accept only literal changes to manifest fields asserted by the test.

    Unknown keys, structure, executable expressions, signatures, imports,
    other code and failures all force the wide Runner profile.
    """
    path = 'services/runner-pool/pool_manager.py'
    asserted = {
        ('spec', 'backoffLimit'),
        ('spec', 'template', 'spec', 'runtimeClassName'),
        ('spec', 'template', 'spec', 'automountServiceAccountToken'),
        ('spec', 'template', 'spec', 'restartPolicy'),
    }
    try:
        old = ast.parse(git('show', f'{source}:{path}').decode('utf-8'))
        new = ast.parse(git('show', f'{head}:{path}').decode('utf-8'))
        def normalize(tree):
            tree = copy.deepcopy(tree)
            definitions = [n for n in tree.body
                           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == 'manifest']
            if (len(definitions) != 1 or not isinstance(definitions[0], ast.FunctionDef)
                    or len(definitions[0].body) != 1):
                raise ValueError('manifest is missing or not a single return')
            result = definitions[0].body[0]
            if not isinstance(result, ast.Return) or not isinstance(result.value, ast.Dict):
                raise ValueError('manifest is not a declarative dictionary')
            def visit_dict(node, prefix=()):
                seen = set()
                for index, (key, value) in enumerate(zip(node.keys, node.values)):
                    if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in seen:
                        raise ValueError('dynamic or duplicate manifest key')
                    seen.add(key.value)
                    current = (*prefix, key.value)
                    if current in asserted:
                        if not isinstance(value, ast.Constant):
                            raise ValueError('asserted value is not literal')
                        node.values[index] = ast.Constant(value='__asserted_literal__:' + type(value.value).__name__)
                    elif isinstance(value, ast.Dict):
                        visit_dict(value, current)
            visit_dict(result.value)
            return ast.dump(tree, include_attributes=False)
        return (ast.dump(old, include_attributes=False) != ast.dump(new, include_attributes=False)
                and normalize(old) == normalize(new))
    except (ValueError, SyntaxError, UnicodeError, subprocess.SubprocessError, OSError):
        return False


def with_groups(result, event, head, source, fallback_reason, paths, force_full=False):
    """Project a service plan into a conservative v1 group plan.

    Discovery identifiers refer to the existing release jobs and must be
    resolved to canonical IDs by their executor before a run is accepted.
    """
    reasons_by_service = {service: [] for service in SERVICE_CHECKS}
    rehearsal_reasons = {'core': [], 'analytics': []}
    unknown = False
    for path in paths:
        scope = classify(path)
        if scope.reason == 'Shared infrastructure or unknown ownership':
            unknown = True
        for service in scope.checks:
            reasons_by_service[service].append({'path': path, 'reason': scope.reason})
        for service in ('core', 'analytics'):
            if getattr(scope, f'{service}_rehearsal'):
                rehearsal_reasons[service].append({'path': path, 'reason': scope.reason})
    is_full = force_full or unknown
    if force_full:
        reasons_by_service = {service: [{'path': None, 'reason': fallback_reason}]
                              for service in SERVICE_CHECKS}
        rehearsal_reasons = {service: [{'path': None, 'reason': fallback_reason}]
                             for service in ('core', 'analytics')}
    groups = []
    for service in SERVICE_CHECKS:
        if not result[f'{service}_checks']:
            continue
        reasons = reasons_by_service[service]
        manifest_only = (service == 'runner' and source is not None and reasons
                         and all(item['path'] == 'services/runner-pool/pool_manager.py' for item in reasons)
                         and only_manifest_body_changed(source, head))
        if manifest_only:
            group_id, selector, expansion = ('runner.manifest',
                {'type': 'ids', 'values': [RUNNER_MANIFEST_ID]},
                {'scope': 'manifest', 'reason': 'only manifest body changed'})
        else:
            group_id, selector, expansion = (f'{service}.broad',
                {'type': 'discovery', 'values': [f'legacy.{service}.release']},
                {'scope': 'service', 'reason': 'conservative service profile'})
        groups.append(dict(service=service, group_id=group_id, reasons=reasons,
                           selector=selector, environment=f'legacy.{service}',
                           required=True, expansion=expansion))
    cross_rules = (
        ('core', 'core.account-web-contract', 'core-web-node24',
         ('apps/web/src/shared/api/contracts/account.ts', 'apps/web/src/features/account/api.ts',
          'apps/web/src/features/account/useRecordActivityVisit.ts', 'apps/web/src/shared/api/client.ts',
          'services/core-api/pymentor_core/modules/identity/api/router.py',
          'services/core-api/pymentor_core/modules/identity/api/schemas.py',
          'tooling/ci/contracts/test_corp611_activity_contract.py',
          'tooling/ci/contracts/corp611-activity-consumer.mjs'),
         {'type': 'ids', 'values': ['tooling/ci/contracts/test_corp611_activity_contract.py::test_core_http_response_is_consumed_by_old_web_and_missing_date_fails']}),
        ('analytics', 'analytics.browser-chain-contract', 'analytics-core-web-node24',
         ('services/analytics/pymentor_analytics/contracts/v2.py',
          'services/core-api/pymentor_core/app/analytics_browser_gateway.py',
          'apps/web/src/features/analytics-tracker/tracker.ts',
          'services/analytics/pymentor_analytics/modules/collector/api/router.py',
          'tooling/ci/contracts/test_browser_chain.py'),
         {'type': 'discovery', 'values': ['contracts.browser-chain']}),
        ('runner', 'runner.core-web-contract', 'runner-core-web-node24',
         ('services/runner-pool/pool_service.py', 'services/runner-pool/pool_supervisor.py',
          'tooling/ci/test_runner_core_web_contract.py', 'tooling/ci/runner_core_web_render.mjs'),
         {'type': 'discovery', 'values': ['contracts.runner-core-web']}),
    )
    for service, group_id, environment, triggers, selector in cross_rules:
        matched = [path for path in paths if path in triggers or
                   (group_id == 'analytics.browser-chain-contract' and path.endswith('/browser-batch.json'))]
        if not matched and not is_full:
            continue
        reason = 'cross-service contract changed' if matched else (fallback_reason or 'unknown ownership')
        if not matched and unknown:
            matched = [path for path in paths if classify(path).reason == 'Shared infrastructure or unknown ownership']
        groups.append(dict(service=service, group_id=group_id,
            reasons=[{'path': path, 'reason': reason} for path in matched] or [{'path': None, 'reason': reason}],
            selector=selector, environment=environment, required=True,
            expansion={'scope': 'cross-service', 'reason': 'contract and consumers'}))
    for service in ('core', 'analytics'):
        if result[f'{service}_rehearsal']:
            reasons = rehearsal_reasons[service] or [{'path': None, 'reason': fallback_reason or 'required rehearsal'}]
            groups.append(dict(service=service, group_id=f'{service}.rehearsal', reasons=reasons,
                selector={'type': 'discovery', 'values': [f'legacy.{service}.rehearsal']},
                environment=f'legacy.{service}.rehearsal', required=True,
                expansion={'scope': 'rehearsal', 'reason': 'required rehearsal'}))
    result.update(schema_version=SCHEMA_VERSION, rules_version=RULES_VERSION,
                  candidate_sha=head, base_sha=source,
                  base_unavailable_reason=fallback_reason if source is None else None,
                  event=event, mode='full' if is_full else 'selected', groups=groups,
                  empty_reason='no application checks for changed paths' if not groups else None)
    return result


# Explicit rehearsal cases; these are NOT production ownership rules. Requiring
# a complete byte-for-byte match after exactly one replacement makes unreviewed
# source changes, imports, additional files and unknown edits fall back to wide.
EXPERIMENTAL_PROFILES = {
    'core-notifications': {
        'path': 'services/core-api/pymentor_core/modules/notifications/policy.py',
        'service': 'core', 'group': 'core.notifications.http',
        'rule': 'core.notifications.http', 'environment': 'core-http-pg16-redis7',
        'replacements': (
            ('base = retry_after', 'base = int(retry_after)'),
            ('base = retry_after', 'base = BACKOFF_SECONDS[0]'),
        ),
    },
    'web-operation-row': {
        'path': 'apps/web/src/features/admin/OperationRow.tsx',
        'service': 'web', 'group': 'web.admin.operation-row',
        'rule': 'web-operation-row-v1', 'environment': 'web-node24.18',
        'replacements': (
            ('"Причина недоступна"', '"Причина не указана"'),
            ('"Причина недоступна"', '"Причина повреждена"'),
        ),
    },
    'analytics-telemetry': {
        'path': 'services/analytics/pymentor_analytics/app/telemetry.py',
        'service': 'analytics', 'group': 'analytics.observability',
        'rule': 'analytics-observability-v1', 'environment': 'analytics-ci-python31216',
        'replacements': (
            ('counts[item["status"]] += 1', 'counts[item["status"]] = counts[item["status"]] + 1'),
            ('self.events[key] += counts[key]', 'self.events[key] += counts[key] * 2'),
        ),
    },
}


def experimental_plan(result, profile, source, head, paths):
    if profile is None:
        return result
    definition = EXPERIMENTAL_PROFILES[profile]
    result['rules_version'] = f'{RULES_VERSION}-experimental.{profile}'
    eligible = result['mode'] == 'selected' and paths == [definition['path']]
    if eligible:
        try:
            before = git('show', f'{source}:{definition["path"]}')
            after = git('show', f'{head}:{definition["path"]}')
            eligible = any(before.count(old.encode('utf-8')) == 1 and
                           before.replace(old.encode('utf-8'), new.encode('utf-8'), 1) == after
                           for old, new in definition['replacements'])
        except (subprocess.SubprocessError, OSError):
            eligible = False
    service = definition['service']
    broad = next((group for group in result['groups']
                  if group['service'] == service and group['group_id'] == f'{service}.broad'), None)
    if eligible and broad:
        if profile == 'web-operation-row':
            # This exact display-copy replacement has no changed shared API or
            # other paths; the approved consumers are Web only. Keep image
            # decisions untouched and retain all normal gates without the flag.
            result['groups'] = [group for group in result['groups']
                                if group['service'] not in ('core', 'analytics')]
            for other in ('core', 'analytics'):
                result[f'{other}_checks'] = False
                result['check_reasons'].pop(other, None)
            for reason in broad['reasons']:
                reason['reason'] = 'isolated OperationRow display copy'
            result['check_reasons']['web'] = f'{definition["path"]}: isolated OperationRow display copy'
            result['reasons'] = [
                f'{definition["path"]}: isolated OperationRow display copy' if line.startswith(definition['path'] + ':') else line
                for line in result['reasons']
            ]
        broad.update(group_id=definition['group'],
                     selector={'type': 'discovery', 'values': [definition['rule']]},
                     environment=definition['environment'],
                     expansion={'scope': 'experimental', 'reason': 'exact reviewed PR diff'})
    else:
        if broad:
            broad['expansion'] = {'scope': 'service', 'reason': 'experimental diff guard failed; broad profile'}
        result['reasons'].append(f'experimental profile {profile}: guard failed; broad profile')
    return result


def plan(mode, head_ref, baseline_ref=None, base_ref=None, force=False, experimental_profile=None):
    if experimental_profile is not None:
        if experimental_profile not in EXPERIMENTAL_PROFILES:
            raise ValueError('unknown experimental profile')
        if mode != 'pr':
            raise ValueError('experimental profiles are PR-only')
    try:
        head = revision(head_ref)
        if force:
            return full(head, 'full override', mode)
        if mode == 'push':
            if not baseline_ref:
                raise ValueError('missing baseline ref')
            source, digests, sources, published = baseline(baseline_ref, head)
        elif mode == 'pr':
            if not base_ref:
                raise ValueError('missing PR base ref')
            source = revision(base_ref)
            if not ancestor(source, head):
                raise ValueError('PR base is not an ancestor of head')
            digests, sources = {}, {}
        else:
            raise ValueError('unknown mode')
        paths_raw = git('diff', '--no-renames', '--name-only', '-z', source, head, '--')
        paths = [part.decode('utf-8', errors='strict') for part in paths_raw.split(b'\0') if part]
        if mode == 'push':
            changed_since_publication = {
                part.decode('utf-8', errors='strict') for part in
                git('diff', '--no-renames', '--name-only', '-z', published, head, '--').split(b'\0') if part
            }
            # Compare generated manifests against the bot commit, even if the
            # candidate overwrote a file back to the pre-publication version.
            paths = sorted((set(paths) - PUBLISHED_FILES) | (changed_since_publication & PUBLISHED_FILES))
        builds, checks = set(), set()
        core_rehearsal = analytics_rehearsal = deploy = False
        reasons = [f'{len(paths)} changed paths from {source} to {head}']
        selection = {}
        for path in paths:
            scope = classify(path)
            builds.update(scope.images)
            checks.update(scope.checks)
            core_rehearsal |= scope.core_rehearsal
            analytics_rehearsal |= scope.analytics_rehearsal
            deploy |= scope.deploy
            for service in scope.checks:
                selection.setdefault(service, f'{path}: {scope.reason}')
            if len(reasons) <= 30:
                reasons.append(f'{path}: {scope.reason}')
        reuse = {name: digests[name] for name in IMAGES if name not in builds} if mode == 'push' else {}
        image_sources = {name: (sources[name] if name in reuse else head) for name in IMAGES}
        result = dict(build=[name for name in IMAGES if name in builds], reuse=reuse,
                    image_sources=image_sources,
                    **{f'{service}_checks': service in checks for service in SERVICE_CHECKS},
                    core_rehearsal=core_rehearsal, analytics_rehearsal=analytics_rehearsal,
                    deploy=deploy or bool(builds),
                    reasons=reasons, check_reasons=selection)
        result = with_groups(result, mode, head, source, None, paths)
        return experimental_plan(result, experimental_profile, source, head, paths)
    except (ValueError, KeyError, TypeError, UnicodeError, json.JSONDecodeError, subprocess.SubprocessError, OSError) as exc:
        if 'head' not in locals():
            raise ValueError('candidate commit cannot be resolved') from exc
        return full(head, f'conservative fallback: {exc}', mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('push', 'pr'), required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--baseline-ref')
    parser.add_argument('--base-ref')
    parser.add_argument('--full', action='store_true')
    parser.add_argument('--experimental-profile', choices=tuple(EXPERIMENTAL_PROFILES))
    args = parser.parse_args()
    print(json.dumps(plan(args.mode, args.head, args.baseline_ref, args.base_ref, args.full, args.experimental_profile)))


if __name__ == '__main__':
    main()

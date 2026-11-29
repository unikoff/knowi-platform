"""Validate isolated PR Runner evidence before the existing release checks pass."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True
EXPECTED_MANIFEST = ('services/runner-pool/tests/test_contracts.py::'
                     'test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted')
SHA = re.compile(r'[0-9a-f]{40}\Z')
FIELDS = ('candidate_sha', 'base_sha', 'rules_version', 'service', 'group_id', 'run_id',
          'run_attempt', 'profile', 'profile_version', 'environment', 'environment_version',
          'schema_version', 'workflow_sha', 'tool_versions')


EXPERIMENTAL_BASE = 'codex/cicd-sprint18-e-base'
EXPERIMENTAL_HEADS = {
    'codex/cicd-sprint18-e-core': 'core-notifications',
    'codex/cicd-sprint18-e-web': 'web-operation-row',
    'codex/cicd-sprint18-e-analytics': 'analytics-telemetry',
    'codex/cicd-sprint18-e-analytics-negative': 'analytics-telemetry',
}

RETRY_PROFILES = {
    'codex/cicd-sprint18-e-core-retry': 'core-notifications',
    'codex/cicd-sprint18-e-web-negative': 'web-operation-row',
    'codex/cicd-sprint18-e-analytics-retry': 'analytics-telemetry',
    'codex/cicd-sprint18-e-analytics-negative-retry': 'analytics-telemetry',
}


def experimental_profile(env):
    """Opt in only for explicitly reviewed same-repository PR branch pairs."""
    repository = env.get('GITHUB_REPOSITORY', '')
    if (env.get('GITHUB_EVENT_NAME') != 'pull_request' or not repository
            or env.get('PR_HEAD_REPOSITORY') != repository):
        return None
    profiles = {
        EXPERIMENTAL_BASE: EXPERIMENTAL_HEADS,
        'codex/cicd-sprint18-e-retry-base': RETRY_PROFILES,
        'codex/cicd-sprint18-e-finish-base': {
            'codex/cicd-sprint18-e-core-final': 'core-notifications',
            'codex/cicd-sprint18-e-web-retry': 'web-operation-row',
        },
    }
    return profiles.get(env.get('PR_BASE_REF'), {}).get(env.get('PR_HEAD_REF'))


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: ' + key)
        result[key] = value
    return result


def read_json(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError('missing or unsafe evidence: ' + path.name)
    return json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=strict_object)


def discover_wide(root):
    """Independently collect current unittest IDs, without using executor reports."""
    root = root.resolve()
    test_dir = root / 'services' / 'runner-pool' / 'tests'
    loader = unittest.TestLoader()
    suite = loader.discover(str(test_dir), pattern='test*.py')
    if loader.errors:
        raise ValueError('independent Runner discovery failed: ' + '\n'.join(loader.errors))
    ids = []
    def walk(item):
        if isinstance(item, unittest.TestSuite):
            for child in item:
                walk(child)
            return
        module = sys.modules.get(item.__class__.__module__)
        filename = getattr(module, '__file__', None)
        if not filename:
            raise ValueError('discovered test has no source file')
        source = Path(filename).resolve()
        if not source.is_relative_to(test_dir.resolve()):
            raise ValueError('discovered Runner test outside test directory')
        ids.append(source.relative_to(root).as_posix() + '::' + item.id())
    walk(suite)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('independent Runner discovery empty or duplicate')
    return sorted(ids)


def expected_mode(plan, config):
    if not isinstance(plan, dict) or plan.get('schema_version') != '1' or plan.get('event') != 'pr':
        raise ValueError('invalid plan schema or event')
    if plan.get('mode') not in ('selected', 'full') or type(plan.get('runner_checks')) is not bool:
        raise ValueError('invalid plan mode or runner flag')
    if (not isinstance(config, dict) or set(config) != {'runner.manifest', 'core', 'web', 'analytics'}
            or config['runner.manifest'] not in ('selected', 'wide')
            or any(config[name] != 'wide' for name in ('core', 'web', 'analytics'))):
        raise ValueError('invalid profile configuration')
    groups = plan.get('groups')
    if not isinstance(groups, list):
        raise ValueError('plan groups missing')
    seen, primary = set(), []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get('service'), str) or not isinstance(group.get('group_id'), str):
            raise ValueError('invalid group')
        pair = (group['service'], group['group_id'])
        if pair in seen:
            raise ValueError('duplicate group')
        seen.add(pair)
        if group['group_id'] in ('runner.manifest', 'runner.broad'):
            if group['service'] != 'runner':
                raise ValueError('Runner group belongs to another service')
            primary.append(group)
    if not plan['runner_checks']:
        if primary:
            raise ValueError('unselected Runner has primary group')
        return None
    if len(primary) != 1:
        raise ValueError('missing or ambiguous Runner primary group')
    group = primary[0]
    if group.get('required') is not True or group.get('environment') != 'legacy.runner':
        raise ValueError('invalid Runner group requirement/environment')
    reasons, expansion = group.get('reasons'), group.get('expansion')
    if (not isinstance(reasons, list) or not reasons or any(not isinstance(row, dict)
            or not isinstance(row.get('reason'), str) or not row['reason'].strip() for row in reasons)
            or not isinstance(expansion, dict) or not isinstance(expansion.get('reason'), str)
            or not expansion['reason'].strip()):
        raise ValueError('invalid Runner reasons or expansion')
    if group['group_id'] == 'runner.manifest':
        if (plan['mode'] != 'selected' or group.get('selector') != {'type': 'ids', 'values': [EXPECTED_MANIFEST]}
                or expansion.get('scope') != 'manifest' or any(
                    row.get('path') != 'services/runner-pool/pool_manager.py' for row in reasons)):
            raise ValueError('invalid manifest group')
        return 'selected' if config['runner.manifest'] == 'selected' else 'wide'
    if (group.get('selector') != {'type': 'discovery', 'values': ['legacy.runner.release']}
            or expansion.get('scope') != 'service'):
        raise ValueError('invalid wide Runner group')
    return 'wide'


def validate(plan, config, context, planned, report, raw_log, trusted, wide_ids=None):
    mode = expected_mode(plan, config)
    if not SHA.fullmatch(trusted['candidate']) or not SHA.fullmatch(trusted['base']) or not SHA.fullmatch(trusted['workflow']):
        raise ValueError('invalid trusted candidate/base/workflow SHA')
    if not SHA.fullmatch(trusted['head']) or not trusted['run_id'].isdigit() or not trusted['attempt'].isdigit() or int(trusted['attempt']) < 1:
        raise ValueError('invalid trusted head or run coordinates')
    if plan.get('candidate_sha') != trusted['candidate'] or plan.get('base_sha') != trusted['base']:
        raise ValueError('stale or unavailable plan candidate/base')
    if not isinstance(plan.get('rules_version'), str) or not plan['rules_version']:
        raise ValueError('missing rules version')
    if mode is None:
        if trusted['runner_result'] != 'skipped' or any(x is not None for x in (context, planned, report, raw_log)):
            raise ValueError('unselected Runner must be skipped with no evidence')
        return 'not_selected'
    if trusted['runner_result'] != 'success':
        raise ValueError('Runner job did not succeed')
    if not isinstance(raw_log, str) or not raw_log.strip():
        raise ValueError('missing raw Runner log')
    if not all(isinstance(x, dict) for x in (context, planned, report)):
        raise ValueError('missing normalized Runner evidence')
    required = dict(candidate_sha=trusted['candidate'], base_sha=trusted['base'], rules_version=plan['rules_version'],
                    service='runner', group_id='runner.manifest' if mode == 'selected' else 'runner.broad',
                    run_id=trusted['run_id'], run_attempt=trusted['attempt'], workflow_sha=trusted['workflow'],
                    profile=mode, profile_version='corp621-v1', environment='legacy.runner', schema_version='1')
    for key in FIELDS:
        value = context.get(key)
        if not isinstance(value, str) or not value.strip() or planned.get(key) != value or report.get(key) != value:
            raise ValueError('missing or mismatched coordinate: ' + key)
        if key in required and value != required[key]:
            raise ValueError('foreign coordinate: ' + key)
    if not re.fullmatch(r'python=3\.12\.\d+(?:[a-zA-Z0-9.+-]*)?', context['tool_versions']):
        raise ValueError('invalid Runner tool versions')
    duration = report.get('duration_seconds')
    if (report.get('environment_ready') is not True or not isinstance(report.get('artifact_url'), str)
            or not report['artifact_url'].strip() or type(duration) not in (int, float)
            or not math.isfinite(duration) or duration < 0):
        raise ValueError('invalid report environment or metadata')
    if not isinstance(report.get('runtime'), dict) or report['runtime'].get('origin') != 'github_actions':
        raise ValueError('report is not from GitHub Actions')
    ids = planned.get('ids')
    if not isinstance(ids, list) or not ids or any(not isinstance(x, str) or not x for x in ids) or len(ids) != len(set(ids)):
        raise ValueError('invalid planned IDs')
    expected = [EXPECTED_MANIFEST] if mode == 'selected' else wide_ids
    if (not isinstance(expected, list) or not expected or len(expected) != len(set(expected))
            or set(ids) != set(expected)):
        raise ValueError('planned IDs differ from independent expected IDs')
    rows = report.get('results')
    if not isinstance(rows, list) or not rows:
        raise ValueError('missing test results')
    observed = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or type(row.get('attempt')) is not int or row['attempt'] != 1 or row.get('outcome') != 'passed'):
            raise ValueError('invalid, skipped, or failed test result')
        subtests = row.get('subtests', [])
        if not isinstance(subtests, list) or any(not isinstance(sub, dict) or sub.get('outcome') != 'passed' for sub in subtests):
            raise ValueError('invalid, skipped, or failed subtest')
        observed.append(row['id'])
    if len(observed) != len(set(observed)) or set(observed) != set(ids):
        raise ValueError('duplicate, missing, or unexpected observed ID')
    return mode


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--evidence', type=Path)
    parser.add_argument('--print-profile', action='store_true')
    args = parser.parse_args()
    if args.print_profile:
        print(experimental_profile(os.environ) or '')
        return 0
    if args.evidence is None:
        parser.error('--evidence is required unless --print-profile is used')
    try:
        env = os.environ
        if (env.get('GITHUB_EVENT_NAME') != 'pull_request' or not env.get('PR_BASE_REF', '').startswith('codex/cicd-sprint18-')
                or env.get('PR_HEAD_REPOSITORY') != env.get('GITHUB_REPOSITORY')):
            raise ValueError('outside trusted isolated PR scope')
        trusted = dict(candidate=env['GITHUB_SHA'], base=env['PR_BASE'], head=env['PR_HEAD'],
                       workflow=env['GITHUB_WORKFLOW_SHA'], run_id=env['GITHUB_RUN_ID'],
                       attempt=env['GITHUB_RUN_ATTEMPT'], runner_result=env['RUNNER_RESULT'])
        plan = json.loads(env['PLAN'], object_pairs_hook=strict_object)
        if subprocess.run(['git', 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip() != trusted['candidate']:
            raise ValueError('checks checkout differs from candidate')
        for ancestor in (trusted['base'], trusted['head']):
            if not SHA.fullmatch(ancestor) or subprocess.run(['git', 'merge-base', '--is-ancestor', ancestor, trusted['candidate']]).returncode:
                raise ValueError('candidate is not derived from PR base/head')
        command = [sys.executable, '-B', 'tooling/ci/release_plan.py', '--mode', 'pr', '--head', trusted['candidate'], '--base-ref', trusted['base']]
        profile = experimental_profile(env)
        if profile:
            command.extend(['--experimental-profile', profile])
        actual = json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout, object_pairs_hook=strict_object)
        if actual != plan:
            raise ValueError('plan differs from independent recomputation')
        if profile:
            # These profiles use the pre-existing wide Runner job on fallback.
            # release_evidence.py checks every selected job before this gate.
            expected = 'success' if plan.get('runner_checks') is True else 'skipped'
            if type(plan.get('runner_checks')) is not bool or trusted['runner_result'] != expected:
                raise ValueError('experimental fallback Runner result mismatch')
            print('CORP-621 experimental plan recomputation accepted:', profile)
            return 0
        config = read_json(Path('tooling/ci/corp621-profiles.json'))
        mode = expected_mode(plan, config)
        if mode is None:
            result = validate(plan, config, None, None, None, None, trusted)
        else:
            if read_json(args.evidence / 'plan.json') != plan:
                raise ValueError('artifact plan differs from current plan')
            context, planned, report = [read_json(args.evidence / name) for name in ('context.json', 'planned.json', 'report.json')]
            log_path = args.evidence / 'runner.log'
            if not log_path.is_file() or log_path.is_symlink():
                raise ValueError('missing raw Runner log')
            if mode == 'selected' and read_json(args.evidence / 'ids.json') != [EXPECTED_MANIFEST]:
                raise ValueError('selected IDs differ from independent fixture')
            wide_ids = discover_wide(Path.cwd()) if mode == 'wide' else None
            result = validate(plan, config, context, planned, report, log_path.read_text(encoding='utf-8'), trusted, wide_ids)
        print('CORP-621 Runner evidence accepted:', result)
        return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print('CORP-621 Runner evidence rejected:', exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

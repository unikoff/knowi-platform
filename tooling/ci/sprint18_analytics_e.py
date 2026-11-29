"""Analytics-only, fail-closed live E evidence collector (not a release gate)."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

from tooling.ci.analytics_ci_profile import EXPECTED, check_registry, validate

E = Path('evidence')
REG = json.loads(Path('tooling/ci/analytics_ci_profiles.json').read_text(encoding='utf-8'))
ACK = 'services/analytics/tests/observability/test_metrics.py::test_ack_counters_are_bounded_and_do_not_retain_identity_or_bad_labels'
RESTORE = 'services/analytics/tests/activity_day_projection/test_a014_full_restore_pg.py::test_a014_full_archive_restore_changes_history_revision'
PATH = 'services/analytics/pymentor_analytics/app/telemetry.py'
# Independently reviewed expansion for discovery selector analytics-observability-v1.
# Registry contains expected IDs; this list intentionally contains selectors only.
SELECTORS = [
    'services/analytics/tests/observability/test_metrics.py',
    'services/analytics/tests/http/test_intake.py::test_closed_legacy_ingress_preserves_credential_denials_and_bypasses_storage',
]

def dump(name, value):
    (E / name).write_text(json.dumps(value, indent=2, sort_keys=True) + '\n', encoding='utf-8')

def require(condition, message):
    if not condition:
        raise ValueError(message)

def command(*args):
    return subprocess.check_output(args).decode('utf-8')

def bind():
    event = json.loads((E / 'event.json').read_text(encoding='utf-8'))
    require(event.get('action') in ('opened', 'synchronize', 'reopened'), 'unsupported event')
    pr = event['pull_request']
    require(pr['state'] == 'open', 'PR is not open')
    repo = os.environ['GITHUB_REPOSITORY']
    sha = os.environ['EXPECTED_SHA']
    require(pr['base']['repo']['full_name'] == repo and pr['head']['repo']['full_name'] == repo, 'PR must be same repository')
    heads = {'codex/cicd-sprint18-e-analytics-retry': 'healthy', 'codex/cicd-sprint18-e-analytics-negative-retry': 'negative'}
    require(pr['base']['ref'] == 'codex/cicd-sprint18-e-retry-base' and pr['head']['ref'] in heads, 'unexpected PR branches')
    require(pr['head']['sha'] == sha, 'head revision mismatch')
    base = pr['base']['sha']
    paths = command('git', 'diff', '--name-only', '--no-renames', base, sha).splitlines()
    require(paths == [PATH], 'PR must change exactly telemetry.py')
    before = subprocess.check_output(['git', 'show', base + ':' + PATH])
    after = subprocess.check_output(['git', 'show', sha + ':' + PATH])
    replacements = {
        'healthy': (b'counts[item["status"]] += 1', b'counts[item["status"]] = counts[item["status"]] + 1'),
        'negative': (b'self.events[key] += counts[key]', b'self.events[key] += counts[key] * 2'),
    }
    matched = [name for name, (old, new) in replacements.items() if before.count(old) == 1 and before.replace(old, new, 1) == after]
    require(len(matched) == 1, 'candidate is not the exact reviewed diff')
    scenario = matched[0]
    require(scenario == heads[pr['head']['ref']], 'PR branch and diff scenario mismatch')
    dump('coordinates.json', {'base_sha': base, 'candidate_sha': sha, 'scenario': scenario,
         'workflow_sha': os.environ['GITHUB_WORKFLOW_SHA'], 'run_id': os.environ['GITHUB_RUN_ID'],
         'run_attempt': os.environ['GITHUB_RUN_ATTEMPT'], 'repository': repo, 'pr': pr['number'],
         'run_url': f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"})

def plan():
    p = json.loads((E / 'plan.json').read_text(encoding='utf-8'))
    coords = json.loads((E / 'coordinates.json').read_text(encoding='utf-8'))
    require(p.get('candidate_sha') == coords['candidate_sha'] and p.get('base_sha') == coords['base_sha'], 'planner SHA mismatch')
    require(p.get('mode') == 'selected' and p.get('event') == 'pr' and p.get('rules_version') == '1-experimental.analytics-telemetry', 'planner mode/version mismatch')
    groups = p.get('groups')
    require(isinstance(groups, list) and len(groups) == 1, 'unexpected planned groups')
    g = groups[0]
    require(g.get('service') == 'analytics' and g.get('group_id') == 'analytics.observability' and g.get('required') is True, 'unexpected planned group')
    require(g.get('selector') == {'type': 'discovery', 'values': ['analytics-observability-v1']} and g.get('environment') == 'analytics-ci-python31216', 'unexpected selector or environment')
    item = check_registry(REG, 'telemetry')
    dump('independent-expected.json', {'source': 'reviewed analytics_ci_profiles.json; anchored in analytics_ci_profile.py', 'ids': item['ids']})
    dump('discovery-selector.json', {'selector': g['selector'], 'pytest_selectors': SELECTORS})

def run(name, args, env=None):
    start = time.monotonic()
    with (E / (name + '.log')).open('w', encoding='utf-8') as log:
        result = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '-rs', '-p', 'no:cacheprovider', '--junitxml=' + str(E / (name + '.xml')), *args], stdout=log, stderr=subprocess.STDOUT, env=env, check=False)
    dump(name + '-execution.json', {'exit_code': result.returncode, 'duration_seconds': time.monotonic() - start, 'sha': command('git', 'rev-parse', 'HEAD').strip(), 'arguments': args})

def run_tests():
    # Derive the actual planned node IDs from pytest collection, never the expected registry.
    start = time.monotonic()
    result = subprocess.run([sys.executable, '-B', '-m', 'pytest', '--collect-only', '-q', '-p', 'no:cacheprovider', *SELECTORS], capture_output=True, text=True, check=False)
    (E / 'collection.stdout').write_text(result.stdout, encoding='utf-8')
    (E / 'collection.stderr').write_text(result.stderr, encoding='utf-8')
    dump('collection-execution.json', {'exit_code': result.returncode, 'duration_seconds': time.monotonic() - start,
         'sha': command('git', 'rev-parse', 'HEAD').strip(), 'arguments': SELECTORS})
    require(result.returncode == 0, 'pytest collection failed')
    ids = []
    for line in result.stdout.splitlines():
        if line.startswith('tests/') and '::' in line:
            ids.append('services/analytics/' + line.strip())
        elif line.startswith('services/analytics/tests/') and '::' in line:
            ids.append(line.strip())
    require(ids and len(ids) == len(set(ids)), 'pytest collection empty or duplicate')
    dump('planned-ids.json', {'selector': 'analytics-observability-v1', 'ids': ids, 'source': 'pytest --collect-only', 'sha': command('git', 'rev-parse', 'HEAD').strip()})
    expected = set(EXPECTED['telemetry'])
    require(set(ids) == expected, 'collected IDs differ from independent expected registry')
    run('broad', ['services/analytics/tests'])
    run('selected', SELECTORS)

def run_pg():
    require(platform.system() == 'Linux' and platform.python_version() == '3.12.16', 'wrong runtime')
    container = os.environ['ANALYTICS_SYNTHETIC_PG_CONTAINER_ID']
    require(len(container) == 64 and all(c in '0123456789abcdef' for c in container), 'invalid container ID')
    health = json.loads((E / 'pg-health.json').read_text(encoding='utf-8'))
    identity = (E / 'pg-identity.txt').read_text(encoding='utf-8').strip()
    version = (E / 'pg-version.txt').read_text(encoding='utf-8').strip()
    require(health['Status'] == 'healthy' and identity == 'postgres:16 true a014-rollback-qa' and version.startswith('postgres (PostgreSQL) 16.'), 'actual PG identity/version/health invalid')
    flags = REG['profiles']['synthetic_pg']['required_opt_ins']
    require(all(os.environ.get(k) == v for k, v in flags.items()), 'missing enabled opt-in')
    ready = {'schema_version': '1', 'profile': 'synthetic_pg', 'scope': 'actions', 'environment_ready': True,
             'python_version': platform.python_version(), 'platform': 'linux', 'opt_ins': flags,
             'postgres': {'major_version': '16', 'healthy': True, 'disposable': True, 'isolated': True,
                          'fixture_id': 'knowi-analytics-01a1df75', 'container_id': container}}
    dump('pg-readiness.json', ready)
    run('pg', sorted(EXPECTED['synthetic_pg']))
    disabled = os.environ.copy()
    disabled['ANALYTICS_RUN_FULL_RESTORE_SYNTHETIC'] = '0'
    run('restore-disabled', [RESTORE], env=disabled)
    # The original validator must reject the actual process with a disabled opt-in.
    result = subprocess.run([sys.executable, '-B', '-m', 'tooling.ci.analytics_ci_profile', '--registry', 'tooling/ci/analytics_ci_profiles.json', '--profile', 'synthetic_pg', '--readiness', str(E / 'pg-readiness.json'), '--junit', str(E / 'restore-disabled.xml')], env=disabled, capture_output=True, text=True, check=False)
    dump('restore-disabled-gate.json', {'exit_code': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr})

def cases(name):
    root = ET.parse(E / (name + '.xml')).getroot()
    return list(root.iter('testcase'))

def evaluate():
    coords = json.loads((E / 'coordinates.json').read_text(encoding='utf-8'))
    plan()
    mapping = REG['profiles']['telemetry']['junit_mapping']
    expected = set(EXPECTED['telemetry'])
    selected, broad = cases('selected'), cases('broad')
    def row(case):
        key = case.get('classname', '') + '::' + case.get('name', '')
        outcome = next((tag for tag in ('failure', 'error', 'skipped') if case.find(tag) is not None), 'passed')
        return key, outcome
    def project(records):
        found = {}
        for case in records:
            key, outcome = row(case)
            if key in mapping:
                ident = mapping[key]
                require(ident not in found, 'duplicate mandatory JUnit ID: ' + ident)
                found[ident] = outcome
        return found
    narrow, wide = project(selected), project(broad)
    planned = json.loads((E / 'planned-ids.json').read_text(encoding='utf-8'))
    collected = json.loads((E / 'collection-execution.json').read_text(encoding='utf-8'))
    planned_ids = planned.get('ids', [])
    require(planned.get('selector') == 'analytics-observability-v1' and planned.get('source') == 'pytest --collect-only' and planned.get('sha') == coords['candidate_sha'], 'invalid planned evidence')
    require(collected['exit_code'] == 0 and collected['sha'] == coords['candidate_sha'] and collected['arguments'] == SELECTORS, 'invalid collection evidence')
    require(len(planned_ids) == len(set(planned_ids)) and set(planned_ids) == expected, 'planned IDs differ from independent expected')
    require(set(narrow) == set(planned_ids) and set(wide) == expected and len(selected) == len(planned_ids), 'actual IDs differ from planned or expected')
    for name in ('broad', 'selected', 'pg', 'restore-disabled'):
        execution = json.loads((E / (name + '-execution.json')).read_text(encoding='utf-8'))
        require(execution['sha'] == coords['candidate_sha'], 'test SHA mismatch')
    scenario = coords['scenario']
    want = {ident: ('failure' if scenario == 'negative' and ident == ACK else 'passed') for ident in expected}
    require(narrow == want and wide == want, 'expected exact telemetry outcomes not observed')
    broad_bad = [(row(c)) for c in broad if row(c)[1] in ('failure', 'error')]
    expected_bad = [(next(key for key, ident in mapping.items() if ident == ACK), 'failure')] if scenario == 'negative' else []
    require(broad_bad == expected_bad, 'unexpected broad failures')
    for name in ('broad', 'selected'):
        result = json.loads((E / (name + '-execution.json')).read_text(encoding='utf-8'))
        require(result['exit_code'] == (1 if scenario == 'negative' else 0), 'unexpected pytest exit ' + name)
    ready = json.loads((E / 'pg-readiness.json').read_text(encoding='utf-8'))
    pg_result = validate(REG, 'synthetic_pg', ready, ET.parse(E / 'pg.xml').getroot())
    dump('pg-verdict.json', pg_result)
    require(pg_result['status'] == 'success' and json.loads((E / 'pg-execution.json').read_text())['exit_code'] == 0, 'required PG profile not green')
    disabled = cases('restore-disabled')
    require(len(disabled) == 1 and row(disabled[0])[1] == 'skipped', 'restore opt-in negative did not skip')
    gate = json.loads((E / 'restore-disabled-gate.json').read_text(encoding='utf-8'))
    require(gate['exit_code'] != 0 and 'required opt-in is not enabled' in gate['stdout'], 'disabled opt-in gate did not reject')
    disabled_report = validate(REG, 'synthetic_pg', ready, ET.parse(E / 'restore-disabled.xml').getroot())
    require(disabled_report['status'] == 'failure' and RESTORE in disabled_report['not_passed'], 'mandatory skip gate did not reject')
    dump('restore-disabled-skip-verdict.json', disabled_report)
    dump('verdict.json', {'status': 'success', 'scenario': scenario, 'selected': narrow, 'wide_mandatory': wide, 'broad_failures': broad_bad, 'pg': pg_result['status'], 'required_skip_rejected': True})

if __name__ == '__main__':
    try:
        {'bind': bind, 'plan': plan, 'run-tests': run_tests, 'run-pg': run_pg, 'evaluate': evaluate}[sys.argv[1]]()
    except Exception as exc:
        E.mkdir(exist_ok=True)
        dump('error-' + (sys.argv[1] if len(sys.argv) > 1 else 'unknown') + '.json', {'error': str(exc), 'type': type(exc).__name__})
        print(f'Analytics E rejected: {type(exc).__name__}: {exc}', file=sys.stderr)
        sys.exit(1)

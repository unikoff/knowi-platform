"""Compare actual Core E artifacts; no production promotion or release decision."""
import json
import os
from pathlib import Path
import sys

GOLDEN = Path('tooling/ci/core_notification_golden.json')
RETRY = 'services/core-api/tests/regression/test_notification_worker.py::NotificationOutboxTests::test_telegram_retry_after_is_used_for_rate_limit'
GROUPS = ('unit', 'runtime', 'http-1', 'http-2')


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def find(directory, name):
    found = list(directory.rglob(name))
    if len(found) != 1:
        raise ValueError(f'{directory}: expected one {name}, got {len(found)}')
    return load(found[0])


def outcomes(rows):
    if not isinstance(rows, list):
        raise ValueError('missing actual test results')
    ids = [row['id'] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate actual test ID')
    return {row['id']: row['outcome'] for row in rows}


def main(root):
    golden = load(GOLDEN)['ids']
    expected = set(golden)
    if len(expected) != 23 or len(golden) != len(expected) or RETRY not in expected:
        raise ValueError('invalid independently reviewed golden IDs')
    required = {f'core-e-{mode}-{profile}' for mode in ('positive', 'negative') for profile in ('selected', *GROUPS)}
    if {p.name for p in root.iterdir() if p.is_dir()} != required:
        raise ValueError('missing or unexpected evidence artifacts')
    for mode in ('positive', 'negative'):
        directory = root / f'core-e-{mode}-selected'
        coords = find(directory, 'coordinates.json')
        plan = find(directory, 'planner.json')
        planned = find(directory, 'planned.json')
        report = find(directory, 'selected.json')
        if (coords['mode'] != mode or coords['github_sha'] != os.environ['CORE_E_HEAD_SHA']
                or plan['candidate_sha'] != coords['candidate_sha'] or report['candidate_sha'] != coords['candidate_sha']
                or report['run_id'] != os.environ['GITHUB_RUN_ID'] or report['run_attempt'] != os.environ['GITHUB_RUN_ATTEMPT']
                or report['workflow_sha'] != os.environ['GITHUB_WORKFLOW_SHA']):
            raise ValueError(f'{mode}: candidate SHA mismatch')
        ids = planned['ids']
        if len(ids) != len(expected) or set(ids) != expected:
            raise ValueError(f'{mode}: planned IDs differ from golden')
        actual = outcomes(report['results'])
        if set(actual) != expected or not report['environment_ready']:
            raise ValueError(f'{mode}: selected execution differs from golden')
        if mode == 'positive' and (report.get('error') or set(actual.values()) != {'passed'}):
            raise ValueError('positive selected execution did not pass')
        if mode == 'negative' and (report.get('error') != 'ValueError: execution does not match successful plan' or actual.get(RETRY) != 'failed' or any(v != 'passed' for k,v in actual.items() if k != RETRY)):
            raise ValueError('negative selected execution did not detect only retry-after')
        wide = {}
        for group in GROUPS:
            groupdir = root / f'core-e-{mode}-{group}'
            other = find(groupdir, 'coordinates.json')
            result = find(groupdir, 'wide.json')
            if (other['candidate_sha'] != coords['candidate_sha'] or other['github_sha'] != coords['github_sha']
                    or result['candidate_sha'] != coords['candidate_sha'] or result['group'] != group
                    or result['run_id'] != os.environ['GITHUB_RUN_ID'] or result['run_attempt'] != os.environ['GITHUB_RUN_ATTEMPT']
                    or result['workflow_sha'] != os.environ['GITHUB_WORKFLOW_SHA']):
                raise ValueError(f'{mode}/{group}: candidate or group mismatch')
            if mode == 'positive' and result.get('error'):
                raise ValueError(f'{mode}/{group}: {result["error"]}')
            values = outcomes(result['results'])
            if mode == 'negative' and result.get('error'):
                if (not result['error'].startswith('CalledProcessError: ') or result.get('junit_error')
                        or values.get(RETRY) != 'failed'
                        or any(value not in ('passed', 'notrun') for ident, value in values.items() if ident != RETRY)):
                    raise ValueError(f'{mode}/{group}: unrelated wide error or skip')
            if set(wide) & set(values):
                raise ValueError('wide groups have duplicate IDs')
            wide.update(values)
        if mode == 'positive' and not expected <= set(wide):
            raise ValueError(f'{mode}: wide did not execute every golden ID')
        if mode == 'positive' and any(wide[x] != 'passed' for x in expected):
            raise ValueError('wide positive has failed, skipped or missing golden cases')
        if mode == 'negative' and wide[RETRY] != 'failed':
            raise ValueError('wide negative did not detect retry-after')
        print(mode, coords['candidate_sha'], 'selected', len(actual), 'wide', len(wide), 'retry-after', wide[RETRY])
    print('Core E comparison accepted; inspect job conclusions and retained raw JUnit for details.')


if __name__ == '__main__':
    main(Path(sys.argv[1]))

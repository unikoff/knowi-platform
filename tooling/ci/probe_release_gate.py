"""Simulate existing job gates; this is not selected-test or release evidence."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


FLAGS = ('core_checks', 'core_rehearsal', 'web_checks', 'runner_checks',
         'analytics_checks', 'analytics_rehearsal')
RESULTS = {'core_checks': 'CORE_RESULT', 'web_checks': 'WEB_RESULT',
           'runner_checks': 'RUNNER_RESULT', 'analytics_checks': 'ANALYTICS_RESULT',
           'analytics_rehearsal': 'ANALYTICS_REHEARSAL_RESULT'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--lane', choices=('a', 'b'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    selected = ('core_checks', 'runner_checks') if args.lane == 'a' else ('web_checks', 'analytics_checks')
    plan = {flag: flag in selected for flag in FLAGS}
    results = {name: ('success' if flag in selected else 'skipped') for flag, name in RESULTS.items()}
    cases = [('two-selected-success', plan, results, True)]
    selected_var, unselected_var = RESULTS[selected[0]], next(RESULTS[x] for x in RESULTS if x not in selected)
    for name, var, value in (
        ('mandatory-skip', selected_var, 'skipped'), ('mandatory-failure', selected_var, 'failure'),
        ('mandatory-cancelled', selected_var, 'cancelled'), ('missing-result', selected_var, ''),
        ('unexpected-success', unselected_var, 'success'),
    ):
        cases.append((name, plan, {**results, var: value}, False))
    cases.append(('invalid-plan', {**plan, selected[0]: 'true'}, results, False))
    records = []
    try:
        for name, case_plan, case_results, expected in cases:
            env = dict(os.environ, PLAN=json.dumps(case_plan), **case_results)
            process = subprocess.run([sys.executable, '-B', 'tooling/ci/release_evidence.py', 'check-gates'],
                                     env=env, text=True, capture_output=True, check=False)
            records.append({'case': name, 'plan': case_plan, 'job_results': case_results,
                            'expected_success': expected, 'exit_code': process.returncode,
                            'stdout': process.stdout, 'stderr': process.stderr})
        return int(any((record['exit_code'] == 0) != record['expected_success'] for record in records))
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({'kind': 'simulated-job-gates-only', 'lane': args.lane,
            'candidate_sha': os.environ.get('GITHUB_SHA'), 'run_id': os.environ.get('GITHUB_RUN_ID'),
            'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'), 'cases': records}, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    sys.exit(main())

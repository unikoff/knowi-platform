"""Route the Runner job using an independently recomputed release plan.

Integration must invoke this from the mandatory Runner job after the planner;
report upload must use always(), and checks must require the Runner job success.
Other service jobs are deliberately outside this router's ownership.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

EXPECTED = ('services/runner-pool/tests/test_contracts.py::'
            'test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted')
SHA = re.compile(r'[0-9a-f]{40}\Z')


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: ' + key)
        result[key] = value
    return result


def route(plan, config):
    if set(config) != {'runner.manifest', 'core', 'web', 'analytics'}:
        raise ValueError('invalid profile config keys')
    if config['runner.manifest'] not in ('selected', 'wide') or any(
            config[name] != 'wide' for name in ('core', 'web', 'analytics')):
        raise ValueError('unsupported profile config')
    if plan.get('runner_checks') is not True:
        raise ValueError('Runner job must be selected by plan')
    groups = [g for g in plan['groups'] if g.get('service') == 'runner'
              and g.get('group_id') in ('runner.manifest', 'runner.broad')]
    if len(groups) != 1:
        raise ValueError('Runner primary group is missing or ambiguous')
    group = groups[0]
    selected = (config['runner.manifest'] == 'selected' and plan['mode'] == 'selected'
                and group.get('group_id') == 'runner.manifest'
                and group.get('required') is True and group.get('environment') == 'legacy.runner'
                and group.get('selector') == {'type': 'ids', 'values': [EXPECTED]})
    return 'selected' if selected else 'wide'


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--plan', type=Path, required=True)
    p.add_argument('--config', type=Path, default=Path('tooling/ci/corp621-profiles.json'))
    p.add_argument('--event', choices=('pr', 'push'), required=True)
    p.add_argument('--base-ref', required=True, help='PR base SHA or push before SHA')
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    try:
        supplied = json.loads(args.plan.read_text(encoding='utf-8-sig'), object_pairs_hook=strict_object)
        config = json.loads(args.config.read_text(encoding='utf-8-sig'), object_pairs_hook=strict_object)
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
        if not SHA.fullmatch(head) or not SHA.fullmatch(args.base_ref):
            raise ValueError('head and base-ref must be full lowercase SHA')
        if os.environ.get('GITHUB_ACTIONS') == 'true' and head != os.environ.get('GITHUB_SHA'):
            raise ValueError('checkout differs from GITHUB_SHA')
        command = [sys.executable, '-B', 'tooling/ci/release_plan.py', '--mode', args.event,
                   '--head', head, '--base-ref' if args.event == 'pr' else '--baseline-ref', args.base_ref]
        actual = json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout,
                            object_pairs_hook=strict_object)
        if supplied != actual:
            raise ValueError('supplied plan differs from independently recalculated plan')
        mode = route(actual, config)
        base = actual.get('base_sha')
        if not isinstance(base, str) or not SHA.fullmatch(base):
            # Preserve broad execution without inventing a source SHA; still fail
            # the evidence gate because its baseline cannot be established.
            subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover',
                            '-s', 'services/runner-pool/tests', '-v'], check=False)
            raise ValueError('broad job ran but auditable baseline is missing')
        context = dict(candidate_sha=head, base_sha=base, rules_version=actual['rules_version'],
            service='runner', group_id='runner.manifest' if mode == 'selected' else 'runner.broad',
            run_id=os.environ.get('GITHUB_RUN_ID', 'local'), run_attempt=os.environ.get('GITHUB_RUN_ATTEMPT', '1'),
            profile=mode, profile_version='corp621-v1', environment='legacy.runner',
            environment_version=platform.platform(), schema_version='1',
            workflow_sha=os.environ.get('GITHUB_WORKFLOW_SHA', head), tool_versions='python=' + platform.python_version())
        (out / 'context.json').write_text(json.dumps(context, indent=2), encoding='utf-8')
        cmd = [sys.executable, '-B', 'tooling/ci/run_runner_selection.py', '--repo-root', '.',
               '--context', str(out / 'context.json'), '--planned', str(out / 'planned.json'),
               '--report', str(out / 'report.json'), '--artifact-url', str(out)]
        if mode == 'selected':
            (out / 'ids.json').write_text(json.dumps([EXPECTED]), encoding='utf-8')
            cmd += ['--ids', str(out / 'ids.json')]
        result = subprocess.run(cmd, check=False)
        if result.returncode:
            raise ValueError('Runner executor failed')
        planned = json.loads((out / 'planned.json').read_text(encoding='utf-8'))
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        ids = planned['ids']
        executed = [row['id'] for row in report['results']]
        if (report['environment_ready'] is not True or len(ids) != len(set(ids)) or
                sorted(ids) != sorted(executed) or any(row['outcome'] != 'passed' for row in report['results']) or
                (mode == 'selected' and ids != [EXPECTED])):
            raise ValueError('mandatory test evidence incomplete or failed')
        print(json.dumps({'mode': mode, 'planned': ids, 'executed': executed}))
        return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        print(f'CORP-621 Runner route failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

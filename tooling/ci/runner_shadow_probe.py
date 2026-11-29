"""PR-only Runner manifest shadow. This diagnostic never gates publication."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

sys.dont_write_bytecode = True
SHA = re.compile(r'[0-9a-f]{40}\Z')
# Independent CORP-617 reviewed fixture, also exercised by test_run_runner_selection.py.
EXPECTED = ('services/runner-pool/tests/test_contracts.py::'
            'test_contracts.ContractTests.test_manifest_is_one_shot_and_restricted')


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: ' + key)
        result[key] = value
    return result


def validate_schema(value, schema):
    """Validate the deliberately small keyword set used by the checked-in v1 schema."""
    allowed = {'$schema', '$id', 'title', 'type', 'const', 'enum', 'pattern', 'minLength',
               'minItems', 'maxItems', 'uniqueItems', 'properties', 'required',
               'additionalProperties', 'items', 'anyOf', 'allOf', 'if', 'then'}
    if not isinstance(schema, dict) or set(schema) - allowed:
        raise ValueError('unsupported plan schema keyword')
    def matches(item, kind):
        return {'object': lambda: isinstance(item, dict), 'array': lambda: isinstance(item, list),
                'string': lambda: isinstance(item, str), 'null': lambda: item is None,
                'boolean': lambda: type(item) is bool}.get(kind, lambda: False)()
    kinds = schema.get('type')
    if kinds is not None and not any(matches(value, kind) for kind in (kinds if isinstance(kinds, list) else [kinds])):
        raise ValueError('plan schema type mismatch')
    if 'const' in schema and (type(value) is not type(schema['const']) or value != schema['const']):
        raise ValueError('plan schema const mismatch')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError('plan schema enum mismatch')
    if isinstance(value, str) and (len(value) < schema.get('minLength', 0)
                                   or ('pattern' in schema and not re.search(schema['pattern'], value))):
        raise ValueError('plan schema string mismatch')
    if isinstance(value, list):
        if len(value) < schema.get('minItems', 0) or len(value) > schema.get('maxItems', len(value)):
            raise ValueError('plan schema array size mismatch')
        if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            raise ValueError('plan schema array has duplicates')
        if 'items' in schema:
            for item in value:
                validate_schema(item, schema['items'])
    if isinstance(value, dict):
        if set(schema.get('required', [])) - set(value):
            raise ValueError('plan schema required field missing')
        props = schema.get('properties', {})
        for key, item in value.items():
            child = props.get(key, schema.get('additionalProperties', True))
            if child is False:
                raise ValueError('plan schema unexpected field: ' + key)
            if isinstance(child, dict):
                validate_schema(item, child)
    for item in schema.get('allOf', []):
        validate_schema(value, item)
    if 'anyOf' in schema:
        matched = False
        for item in schema['anyOf']:
            try:
                validate_schema(value, item)
                matched = True
                break
            except ValueError:
                pass
        if not matched:
            raise ValueError('plan schema anyOf mismatch')
    if 'if' in schema:
        try:
            validate_schema(value, schema['if'])
        except ValueError:
            pass
        else:
            if 'then' in schema:
                validate_schema(value, schema['then'])


def qualify(plan, candidate, pr_base):
    schema = json.loads(Path('tooling/ci/release-plan-v1.schema.json').read_text(encoding='utf-8'), object_pairs_hook=unique)
    validate_schema(plan, schema)
    if not isinstance(plan, dict) or plan.get('schema_version') != '1':
        raise ValueError('invalid plan schema')
    if not SHA.fullmatch(candidate) or not SHA.fullmatch(pr_base):
        raise ValueError('invalid trusted candidate/base SHA')
    if plan.get('candidate_sha') != candidate or plan.get('base_sha') != pr_base:
        raise ValueError('plan candidate/base differs from PR')
    if plan.get('event') != 'pr' or plan.get('mode') not in ('selected', 'full'):
        raise ValueError('invalid PR event/mode')
    if not isinstance(plan.get('rules_version'), str) or not plan['rules_version'].strip():
        raise ValueError('missing rules_version')
    if type(plan.get('runner_checks')) is not bool or not isinstance(plan.get('groups'), list):
        raise ValueError('invalid runner flag or groups')
    if plan.get('base_unavailable_reason') is not None:
        raise ValueError('unexpected unavailable base reason')
    if ((not plan['groups'] and (not isinstance(plan.get('empty_reason'), str) or not plan['empty_reason'].strip()))
            or (plan['groups'] and plan.get('empty_reason') is not None)):
        raise ValueError('invalid empty-plan reason')
    seen, target = set(), None
    for group in plan['groups']:
        if not isinstance(group, dict):
            raise ValueError('invalid group')
        service, ident = group.get('service'), group.get('group_id')
        if service not in ('core', 'web', 'runner', 'analytics') or not isinstance(ident, str) or not ident:
            raise ValueError('invalid group identity')
        selector = group.get('selector')
        if (type(group.get('required')) is not bool or not isinstance(group.get('environment'), str)
                or not group['environment'].strip() or not isinstance(selector, dict)
                or selector.get('type') not in ('ids', 'discovery')
                or not isinstance(selector.get('values'), list) or not selector['values']
                or any(not isinstance(value, str) or not value for value in selector['values'])
                or len(set(selector['values'])) != len(selector['values'])
                or not isinstance(group.get('reasons'), list) or not group['reasons']
                or not isinstance(group.get('expansion'), dict)):
            raise ValueError('invalid group fields')
        key = (service, ident)
        if key in seen:
            raise ValueError('duplicate group identity')
        seen.add(key)
        if ident == 'runner.manifest':
            if service != 'runner':
                raise ValueError('runner.manifest assigned to wrong service')
            target = group
    primary = {ident for service, ident in seen if service == 'runner' and ident in ('runner.manifest', 'runner.broad')}
    if plan['runner_checks'] != bool(primary) or len(primary) > 1:
        raise ValueError('runner flag and primary groups disagree')
    if target is None:
        return None
    if (plan['mode'] != 'selected' or plan['runner_checks'] is not True
            or ('runner', 'runner.broad') in seen or target.get('required') is not True
            or target.get('environment') != 'legacy.runner'
            or target.get('selector') != {'type': 'ids', 'values': [EXPECTED]}):
        raise ValueError('runner.manifest group is invalid')
    reasons, expansion = target.get('reasons'), target.get('expansion')
    if (not isinstance(reasons, list) or not reasons or any(not isinstance(x, dict)
            or x.get('path') != 'services/runner-pool/pool_manager.py'
            or not isinstance(x.get('reason'), str) or not x['reason'].strip() for x in reasons)
            or not isinstance(expansion, dict) or expansion.get('scope') != 'manifest'
            or not isinstance(expansion.get('reason'), str) or not expansion['reason'].strip()):
        raise ValueError('invalid manifest qualification evidence')
    return target


def write(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    status = {'status': 'failure', 'scope': 'runner.manifest', 'diagnostic_only': True}
    try:
        candidate, pr_base = os.environ['GITHUB_SHA'], os.environ['PR_BASE']
        head = os.environ['PR_HEAD']
        if os.environ.get('GITHUB_EVENT_NAME') != 'pull_request' or not SHA.fullmatch(head):
            raise ValueError('PR head or event invalid')
        if os.environ.get('PLAN_RESULT') != 'success':
            raise ValueError('release plan job did not succeed')
        plan = json.loads(os.environ['PLAN_JSON'], object_pairs_hook=unique)
        write(out / 'plan.json', plan)
        group = qualify(plan, candidate, pr_base)
        status.update(candidate_sha=candidate, pr_base=pr_base, pr_head=head,
                      run_id=os.environ['GITHUB_RUN_ID'], run_attempt=os.environ['GITHUB_RUN_ATTEMPT'],
                      workflow_sha=os.environ['GITHUB_WORKFLOW_SHA'])
        if group is None:
            status.update(status='not_applicable', reason='runner.manifest is absent from valid PR plan')
            return 0
        root = Path.cwd()
        head_sha = subprocess.run(['git', 'rev-parse', 'HEAD'], text=True, check=True,
                                  capture_output=True).stdout.strip()
        if head_sha != candidate:
            raise ValueError('checkout differs from candidate')
        common = dict(candidate_sha=candidate, base_sha=pr_base, rules_version=plan['rules_version'],
                      service='runner', group_id='runner.manifest')
        run = dict(run_id=os.environ['GITHUB_RUN_ID'], run_attempt=os.environ['GITHUB_RUN_ATTEMPT'],
                   workflow_sha=os.environ['GITHUB_WORKFLOW_SHA'], profile_version='runner-shadow-v1',
                   environment=group['environment'], environment_version='ubuntu-latest-python-3.12',
                   tool_versions='python=' + platform.python_version())
        selected = dict(**run, profile='selected')
        wide = dict(**run, profile='wide')
        context = dict(**common, selected=selected, wide=wide, owner='runner',
                       selection_reason='runner.manifest only', reproduction='python tooling/ci/runner_shadow_probe.py')
        expected = dict(**common, schema_version='1', source='CORP-617 reviewed manifest fixture',
                        ids=[dict(id=EXPECTED, required=True)])
        write(out / 'context.json', context)
        write(out / 'expected.json', expected)
        write(out / 'selector-ids.json', group['selector']['values'])
        run_url = os.environ['GITHUB_SERVER_URL'] + '/' + os.environ['GITHUB_REPOSITORY'] + '/actions/runs/' + run['run_id']
        exit_codes = {}
        for profile, coordinates in (('selected', selected), ('wide', wide)):
            write(out / (profile + '-context.json'), dict(**common, **coordinates, schema_version='1'))
            command = [sys.executable, '-B', 'tooling/ci/run_runner_selection.py', '--repo-root', str(root),
                       '--context', str(out / (profile + '-context.json')),
                       '--planned', str(out / (profile + '-planned.json')),
                       '--report', str(out / (profile + '-report.json')), '--artifact-url', run_url]
            if profile == 'selected':
                command += ['--ids', str(out / 'selector-ids.json')]
            proc = subprocess.run(command, text=True, capture_output=True, check=False)
            (out / (profile + '.log')).write_text(proc.stdout + proc.stderr, encoding='utf-8')
            exit_codes[profile] = proc.returncode
        command = [sys.executable, '-B', 'tooling/ci/selected_test_results.py']
        for flag, filename in (('context', 'context.json'), ('expected', 'expected.json'),
                               ('planned', 'selected-planned.json'), ('selected', 'selected-report.json'),
                               ('wide', 'wide-report.json')):
            command += ['--' + flag, str(out / filename)]
        proc = subprocess.run(command, text=True, capture_output=True, check=False)
        (out / 'comparison.json').write_text(proc.stdout, encoding='utf-8')
        (out / 'comparison.stderr.log').write_text(proc.stderr, encoding='utf-8')
        status.update(executor_exit_codes=exit_codes, comparator_exit_code=proc.returncode)
        if proc.returncode or any(exit_codes.values()):
            raise ValueError('Runner execution or evidence comparison failed')
        status.update(status='success', reason='selected and wide Runner evidence compared')
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        status['error'] = f'{type(exc).__name__}: {exc}'
        print(status['error'], file=sys.stderr)
        return 1
    finally:
        write(out / 'status.json', status)


if __name__ == '__main__':
    raise SystemExit(main())

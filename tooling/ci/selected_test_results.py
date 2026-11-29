"""Fail-closed comparison of independent expectations and test-run evidence.

All input files are JSON. See test_selected_test_results for the v1 envelope.
The expected file must come from an independent, reviewed source, not the planner.
The caller supplies trusted run coordinates as the context file.
"""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import sys

SHA = re.compile(r'^[0-9a-f]{40}$')
SHARED = ('candidate_sha', 'base_sha', 'rules_version', 'service', 'group_id')
RUN = ('run_id', 'run_attempt', 'workflow_sha', 'profile', 'profile_version', 'environment', 'environment_version', 'tool_versions')
OUTCOMES = {'passed', 'failed', 'error', 'skipped', 'notrun'}


class InvalidEvidence(ValueError):
    pass


class InfrastructureError(InvalidEvidence):
    pass


def _object(value, label):
    if not isinstance(value, dict):
        raise InvalidEvidence(f'{label}: expected object')
    return value


def _nonempty(value, label):
    if not isinstance(value, str) or not value.strip():
        raise InvalidEvidence(f'{label}: expected nonempty string')
    return value


def _coordinates(obj, keys, label):
    for key in keys:
        _nonempty(obj.get(key), f'{label}.{key}')
    for key in ('candidate_sha', 'base_sha', 'workflow_sha'):
        if key in keys and not SHA.fullmatch(obj[key]):
            raise InvalidEvidence(f'{label}.{key}: expected full lowercase SHA')
    if 'run_attempt' in keys and (not obj['run_attempt'].isdigit() or int(obj['run_attempt']) < 1):
        raise InvalidEvidence(f'{label}.run_attempt: expected positive decimal string')
    if 'run_id' in keys and (not obj['run_id'].isdigit() or int(obj['run_id']) < 1):
        raise InvalidEvidence(f'{label}.run_id: expected positive decimal string')


def _ids(items, label, entries=False):
    if not isinstance(items, list) or not items:
        raise InvalidEvidence(f'{label}: missing or empty list')
    result = {}
    for item in items:
        if entries:
            _object(item, label)
            ident = _nonempty(item.get('id'), f'{label}.id')
            if type(item.get('required')) is not bool:
                raise InvalidEvidence(f'{label}: required must be boolean')
            result_value = item
        else:
            ident = _nonempty(item, label)
            result_value = True
        if ident in result:
            raise InvalidEvidence(f'{label}: duplicate ID {ident}')
        result[ident] = result_value
    return result


def _records(report, context, profile):
    label = f'{profile} report'
    _object(report, label)
    _coordinates(report, SHARED + RUN, label)
    if report.get('schema_version') != '1':
        raise InvalidEvidence(f'{label}: unsupported schema_version')
    trusted = _object(context.get(profile), f'context.{profile}')
    _coordinates(trusted, RUN, f'context.{profile}')
    for key in SHARED:
        if report[key] != context[key]:
            raise InvalidEvidence(f'{label}: {key} mismatch')
    if trusted['profile'] != profile:
        raise InvalidEvidence(f'{label}: wrong profile')
    for key in RUN:
        if report[key] != trusted[key]:
            raise InvalidEvidence(f'{label}: {key} mismatch')
    _nonempty(report.get('artifact_url'), f'{label}.artifact_url')
    duration = report.get('duration_seconds')
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
        raise InvalidEvidence(f'{label}: invalid duration_seconds')
    if report.get('environment_ready') is not True:
        raise InfrastructureError(f'{label}: environment not ready')
    rows = report.get('results')
    if not isinstance(rows, list) or not rows:
        raise InvalidEvidence(f'{label}: missing or empty result list')
    result = defaultdict(list)
    seen = set()
    for row in rows:
        _object(row, label)
        ident = _nonempty(row.get('id'), f'{label}.id')
        attempt = row.get('attempt')
        if type(attempt) is not int or attempt < 1:
            raise InvalidEvidence(f'{label}: invalid attempt for {ident}')
        if (ident, attempt) in seen:
            raise InvalidEvidence(f'{label}: duplicate ID and attempt {ident}#{attempt}')
        seen.add((ident, attempt))
        if row.get('outcome') not in OUTCOMES:
            raise InvalidEvidence(f'{label}: invalid outcome for {ident}')
        if row['outcome'] == 'skipped':
            _nonempty(row.get('reason'), f'{label}: skip reason for {ident}')
        result[ident].append(row)
    return dict(result)


def compare(context, expected, planned, selected, wide):
    """Return machine-readable verdict; malformed or stale evidence raises InvalidEvidence."""
    _object(context, 'context')
    _coordinates(context, SHARED, 'context')
    _object(expected, 'expected')
    _object(planned, 'planned')
    for label, source in [('expected', expected), ('planned', planned)]:
        if source.get('schema_version') != '1':
            raise InvalidEvidence(f'{label}: unsupported schema_version')
        _coordinates(source, SHARED, label)
        for key in SHARED:
            if source[key] != context[key]:
                raise InvalidEvidence(f'{label}: {key} mismatch')
    for profile in ('selected', 'wide'):
        _coordinates(_object(context.get(profile), f'context.{profile}'), RUN, f'context.{profile}')
    _coordinates(planned, RUN, 'planned')
    for key in RUN:
        if planned[key] != context['selected'][key]:
            raise InvalidEvidence(f'planned: {key} mismatch')
    for key in ('owner', 'selection_reason', 'reproduction'):
        _nonempty(context.get(key), f'context.{key}')
    _nonempty(expected.get('source'), 'expected.source')
    expected_ids = _ids(expected.get('ids'), 'expected.ids', entries=True)
    planned_ids = _ids(planned.get('ids'), 'planned.ids')
    selected_rows = _records(selected, context, 'selected')
    wide_rows = _records(wide, context, 'wide')
    for key in ('workflow_sha', 'environment', 'environment_version', 'tool_versions'):
        if selected[key] != wide[key]:
            raise InvalidEvidence(f'selected and wide {key} differ')
    missing_wide = sorted(ident for ident, item in expected_ids.items() if item['required'] and not any(r['outcome'] in ('passed', 'failed', 'error') for r in wide_rows.get(ident, [])))
    wide_unexpected_skip = sorted(ident for ident, item in expected_ids.items() if item['required'] and any(r['outcome'] == 'skipped' for r in wide_rows.get(ident, [])))
    missing_plan = sorted(expected_ids.keys() - planned_ids.keys())
    extra_plan = sorted(planned_ids.keys() - expected_ids.keys())
    unexpected = sorted(selected_rows.keys() - planned_ids.keys())
    missing_execution = []
    unexpected_skip = []
    allowed_skip = []
    failures = []
    repeats = []
    inconsistent = []
    for ident in sorted(planned_ids):
        rows = selected_rows.get(ident, [])
        executed = [r for r in rows if r['outcome'] in ('passed', 'failed', 'error')]
        skips = [r for r in rows if r['outcome'] == 'skipped']
        required = expected_ids.get(ident, {}).get('required', True)
        if skips:
            (unexpected_skip if required else allowed_skip).append(ident)
        if not executed and (required or not skips):
            missing_execution.append(ident)
        if any(r['outcome'] in ('failed', 'error') for r in executed):
            failures.append(ident)
        if len(rows) > 1:
            repeats.append(ident)
            if len({r['outcome'] for r in rows}) > 1:
                inconsistent.append(ident)
    categories = []
    if missing_plan or extra_plan or unexpected or missing_execution or unexpected_skip or missing_wide or wide_unexpected_skip:
        categories.append('selection')
    if inconsistent:
        categories.append('diagnosis_required')
    for ident in failures:
        if ident in inconsistent:
            continue
        wide_outcomes = {r['outcome'] for r in wide_rows.get(ident, [])}
        if len(wide_rows.get(ident, [])) >= 2 and wide_outcomes and wide_outcomes <= {'failed', 'error'} and len(selected_rows[ident]) >= 2:
            categories.append('service')
        else:
            categories.append('diagnosis_required')
    wide_failures = []
    wide_inconsistent = []
    for ident, rows in sorted(wide_rows.items()):
        outcomes = {r['outcome'] for r in rows}
        if len(outcomes) > 1:
            wide_inconsistent.append(ident)
            categories.append('diagnosis_required')
        if not outcomes.intersection({'failed', 'error'}):
            continue
        wide_failures.append(ident)
        if ident not in planned_ids and len(rows) >= 2 and outcomes <= {'failed', 'error'}:
            categories.append('selection')
        elif ident not in failures:
            categories.append('diagnosis_required')
    categories = sorted(set(categories))
    return {'schema_version': '1', 'status': 'failure' if categories else 'success',
            'categories': categories, 'missing_plan': missing_plan, 'extra_plan': extra_plan,
            'missing_execution': missing_execution, 'missing_wide': missing_wide,
            'wide_unexpected_skip': wide_unexpected_skip, 'unexpected': unexpected,
            'unexpected_skip': unexpected_skip, 'allowed_skip': allowed_skip,
            'failures': failures, 'wide_failures': wide_failures, 'wide_inconsistent': wide_inconsistent,
            'repeats': repeats, 'inconsistent': inconsistent,
            'coordinates': {key: context[key] for key in SHARED},
            'expected_ids': expected['ids'], 'planned_ids': planned['ids'],
            'selected_observed': selected_rows, 'wide_observed': wide_rows,
            'owner': context['owner'], 'selection_reason': context['selection_reason'],
            'reproduction': context['reproduction'], 'expected_source': expected['source'],
            'selected_run': {key: selected[key] for key in RUN},
            'wide_run': {key: wide[key] for key in RUN},
            'durations_seconds': {'selected': selected['duration_seconds'], 'wide': wide['duration_seconds']},
            'artifacts': {'selected': selected['artifact_url'], 'wide': wide['artifact_url']}}


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InvalidEvidence(f'duplicate JSON field: {key}')
        obj[key] = value
    return obj


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('context', 'expected', 'planned', 'selected', 'wide'):
        parser.add_argument('--' + arg, required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.expected.resolve() == args.planned.resolve():
            raise InvalidEvidence('expected and planned must be independent files')
        inputs = [json.loads(getattr(args, name).read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
                  for name in ('context', 'expected', 'planned', 'selected', 'wide')]
        result = compare(*inputs)
    except InfrastructureError as exc:
        result = {'schema_version': '1', 'status': 'failure', 'categories': ['infrastructure'],
                  'error': str(exc)}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result = {'schema_version': '1', 'status': 'failure', 'categories': ['invalid_evidence'],
                  'error': str(exc)}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result['status'] == 'success' else 1


if __name__ == '__main__':
    sys.exit(main())

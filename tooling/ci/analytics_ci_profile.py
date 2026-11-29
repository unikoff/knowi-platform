"""Validate one Analytics JUnit profile; this does not establish CI provenance.

Uses CORP-615's explicit JUnit normalizer and produces its ``results`` rows.
The readiness document is an attestation from the caller, not a Docker probe.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

from tooling.ci.normalize_junit_results import normalize
from tooling.ci.selected_test_results import InvalidEvidence, _unique_object

PREFIX = 'services/analytics/'
METRICS = 'tests/observability/test_metrics.py::'
TELEMETRY_NAMES = (
    'test_ack_counters_are_bounded_and_do_not_retain_identity_or_bad_labels',
    'test_streamed_or_oversized_ack_never_grows_process_state',
    'test_private_processor_metrics_work_while_privacy_is_closed',
    'test_diagnostic_failure_or_arbitrary_labels_do_not_leak_in_response',
    'test_pool_metrics_are_bounded_and_unsupported_values_are_unknown',
    'test_pool_snapshot_handles_unallocated_overflow_and_unsupported_pool',
    'test_waiting_locks_are_optional_and_validated',
    'test_lock_query_filters_waiting_sessions_to_current_database',
)
TELEMETRY = frozenset(PREFIX + METRICS + name for name in TELEMETRY_NAMES) | {
    PREFIX + 'tests/http/test_intake.py::test_closed_legacy_ingress_preserves_credential_denials_and_bypasses_storage'
}
SYNTHETIC_PG = frozenset(PREFIX + ident for ident in (
    'tests/privacy_authority/test_production_chain_synthetic.py::test_protected_dual_delivery_and_purge',
    'tests/privacy_authority/test_protected_query_http_pg.py::test_scoped_fixture_grant_is_signed_and_single_subject',
    'tests/privacy_authority/test_protected_query_http_pg.py::test_protected_query_scoped_http_on_postgres',
    'tests/activity_day_projection/test_a014_full_restore_pg.py::test_a014_full_archive_restore_changes_history_revision',
))
FLAGS = frozenset((
    'ANALYTICS_RUN_SYNTHETIC_PRIVACY_INTEGRATION',
    'ANALYTICS_RUN_ACTIVITY_DAY_PROJECTION_SYNTHETIC',
    'ANALYTICS_RUN_FULL_RESTORE_SYNTHETIC',
))
EXPECTED = {'telemetry': TELEMETRY, 'synthetic_pg': SYNTHETIC_PG}
PRIVACY = 'ANALYTICS_RUN_SYNTHETIC_PRIVACY_INTEGRATION'
DAY = 'ANALYTICS_RUN_ACTIVITY_DAY_PROJECTION_SYNTHETIC'
RESTORE = 'ANALYTICS_RUN_FULL_RESTORE_SYNTHETIC'


def per_test_requirements(ident):
    if ident in TELEMETRY or ident.endswith('::test_scoped_fixture_grant_is_signed_and_single_subject'):
        return {'requires_postgres': False, 'opt_ins': []}
    if ident.endswith('::test_a014_full_archive_restore_changes_history_revision'):
        return {'requires_postgres': True, 'opt_ins': sorted([DAY, RESTORE])}
    return {'requires_postgres': True, 'opt_ins': [PRIVACY]}


def check_registry(registry, profile):
    if not isinstance(registry, dict) or registry.get('schema_version') != '1':
        raise InvalidEvidence('invalid Analytics registry schema')
    if not isinstance(registry.get('baseline_sha'), str) or not re.fullmatch(r'[0-9a-f]{40}', registry['baseline_sha']):
        raise InvalidEvidence('missing baseline SHA')
    profiles = registry.get('profiles')
    if not isinstance(profiles, dict) or set(profiles) != set(EXPECTED):
        raise InvalidEvidence('missing or unexpected Analytics profile')
    if profile not in EXPECTED:
        raise InvalidEvidence('unknown Analytics profile')
    item = profiles[profile]
    if not isinstance(item, dict) or not isinstance(item.get('ids'), list):
        raise InvalidEvidence('missing required profile IDs')
    entries = item['ids']
    if any(not isinstance(row, dict) or row.get('required') is not True or not isinstance(row.get('id'), str) for row in entries):
        raise InvalidEvidence('all profile IDs must be mandatory')
    ids = [row['id'] for row in entries]
    if len(ids) != len(set(ids)) or set(ids) != EXPECTED[profile]:
        raise InvalidEvidence('profile IDs differ from reviewed inventory')
    if any({key: row.get(key) for key in ('requires_postgres', 'opt_ins')} != per_test_requirements(row['id']) for row in entries):
        raise InvalidEvidence('per-test fixture requirements differ from inventory')
    mapping = item.get('junit_mapping')
    if not isinstance(mapping, dict) or any(not isinstance(key, str) or not key or not isinstance(value, str) for key, value in mapping.items()):
        raise InvalidEvidence('invalid JUnit mapping')
    expected_mapping = {}
    for ident in ids:
        path, name = ident[len(PREFIX):].split('::')
        expected_mapping[path[:-3].replace('/', '.') + '::' + name] = ident
    if mapping != expected_mapping:
        raise InvalidEvidence('JUnit mapping differs from required IDs')
    flags = item.get('required_opt_ins')
    if not isinstance(flags, dict) or flags != {name: '1' for name in (FLAGS if profile == 'synthetic_pg' else ())}:
        raise InvalidEvidence('incorrect required opt-ins')
    return item


def check_readiness(ready, profile, item):
    if not isinstance(ready, dict) or ready.get('schema_version') != '1' or ready.get('profile') != profile:
        raise InvalidEvidence('missing or wrong readiness profile')
    if ready.get('scope') not in ('local', 'fixture', 'actions') or ready.get('environment_ready') is not True:
        raise InvalidEvidence('environment not ready or scope unspecified')
    if not isinstance(ready.get('python_version'), str) or not ready['python_version']:
        raise InvalidEvidence('Python version missing')
    if not isinstance(ready.get('platform'), str) or not ready['platform']:
        raise InvalidEvidence('platform missing')
    if profile == 'synthetic_pg' or ready['scope'] == 'actions':
        if ready['platform'] != 'linux' or ready['python_version'] != '3.12.16':
            raise InvalidEvidence('Linux and Python 3.12.16 required')
    opts = ready.get('opt_ins')
    if not isinstance(opts, dict) or opts != item['required_opt_ins']:
        raise InvalidEvidence('required opt-in missing or disabled')
    if ready['scope'] != 'fixture' and any(os.environ.get(name) != value for name, value in item['required_opt_ins'].items()):
        raise InvalidEvidence('required opt-in is not enabled in the current process')
    if profile == 'synthetic_pg':
        pg = ready.get('postgres')
        if not isinstance(pg, dict) or pg.get('major_version') != '16' or pg.get('healthy') is not True:
            raise InvalidEvidence('PostgreSQL 16 readiness missing')
        if pg.get('disposable') is not True or pg.get('isolated') is not True:
            raise InvalidEvidence('disposable isolated PostgreSQL required')
        if not isinstance(pg.get('fixture_id'), str) or not pg['fixture_id'].strip():
            raise InvalidEvidence('missing fixture identity')
        if not isinstance(pg.get('container_id'), str) or not re.fullmatch(r'[0-9a-f]{64}', pg['container_id']):
            raise InvalidEvidence('missing full PostgreSQL container ID')


def validate(registry, profile, ready, xml_root):
    item = check_registry(registry, profile)
    check_readiness(ready, profile, item)
    rows = normalize(xml_root, item['junit_mapping'])
    actual = {row['id'] for row in rows}
    missing = sorted(EXPECTED[profile] - actual)
    extra = sorted(actual - EXPECTED[profile])
    not_passed = sorted(row['id'] for row in rows if row['outcome'] != 'passed')
    return {'schema_version': '1', 'profile': profile, 'scope': ready['scope'],
            'status': 'failure' if missing or extra or not_passed else 'success',
            'readiness_source': 'caller_attestation', 'results': rows,
            'missing': missing, 'unexpected': extra, 'not_passed': not_passed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', required=True, type=Path)
    parser.add_argument('--profile', required=True, choices=tuple(EXPECTED))
    parser.add_argument('--readiness', required=True, type=Path)
    parser.add_argument('--junit', required=True, type=Path)
    parser.add_argument('--allow-fixture', action='store_true', help='exercise synthetic fixtures only; not CI evidence')
    args = parser.parse_args()
    try:
        registry = json.loads(args.registry.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
        ready = json.loads(args.readiness.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
        report = validate(registry, args.profile, ready, ET.parse(args.junit).getroot())
        if report['scope'] == 'fixture' and not args.allow_fixture:
            raise InvalidEvidence('fixture scope requires explicit --allow-fixture; never CI evidence')
    except (OSError, ValueError, ET.ParseError) as exc:
        report = {'schema_version': '1', 'profile': args.profile, 'status': 'failure', 'error': str(exc)}
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report['status'] == 'success' else 1


if __name__ == '__main__':
    sys.exit(main())

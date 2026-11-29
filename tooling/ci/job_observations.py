"""Fail-closed job graph comparison and stable routing fingerprints.

The expected graph and the trusted run context must come from independent,
reviewed sources. The observed graph must be complete for the explicitly named
scope. This module neither fetches GitHub nor sends or creates any messages.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from urllib.parse import urlparse

from tooling.ci.selected_test_results import InvalidEvidence, _coordinates, _nonempty, _object, _unique_object

COORDINATES = ('candidate_sha', 'workflow_sha', 'run_id', 'run_attempt')
CONCLUSIONS = {'success', 'failure', 'cancelled', 'skipped', 'timed_out', 'action_required',
               'neutral', 'stale', 'startup_failure'}


def compare_jobs(context, expected, observed):
    """Compare exact job identities and expected conclusions for a complete scope."""
    for label, obj in [('context', context), ('expected', expected), ('observed', observed)]:
        _object(obj, label)
        _coordinates(obj, COORDINATES, label)
        _nonempty(obj.get('scope'), f'{label}.scope')
    for label, obj in [('expected', expected), ('observed', observed)]:
        if obj.get('schema_version') != '1':
            raise InvalidEvidence(f'{label}: unsupported schema_version')
        for key in (*COORDINATES, 'scope'):
            if obj[key] != context[key]:
                raise InvalidEvidence(f'{label}: {key} mismatch')
    _nonempty(expected.get('source'), 'expected.source')
    _nonempty(observed.get('source'), 'observed.source')
    if observed.get('collection_complete') is not True:
        raise InvalidEvidence('observed: job collection incomplete')
    expected_rows, observed_rows = expected.get('jobs'), observed.get('jobs')
    if not isinstance(expected_rows, list) or not expected_rows:
        raise InvalidEvidence('expected.jobs: missing or empty')
    if not isinstance(observed_rows, list) or not observed_rows:
        raise InvalidEvidence('observed.jobs: missing or empty')
    def index(rows, label):
        result = {}
        for item in rows:
            _object(item, label)
            ident = _nonempty(item.get('id'), f'{label}.id')
            if ident in result:
                raise InvalidEvidence(f'{label}: duplicate job {ident}')
            if label == 'expected.jobs':
                if item.get('conclusion') not in ('success', 'skipped'):
                    raise InvalidEvidence(f'{label}: invalid expected conclusion for {ident}')
            else:
                if item.get('status') not in ('queued', 'in_progress', 'completed', 'waiting', 'pending', 'requested'):
                    raise InvalidEvidence(f'{label}: invalid status for {ident}')
                if item['status'] == 'completed':
                    if item.get('conclusion') not in CONCLUSIONS:
                        raise InvalidEvidence(f'{label}: invalid conclusion for {ident}')
                elif item.get('conclusion') is not None:
                    raise InvalidEvidence(f'{label}: unfinished job has conclusion {ident}')
            result[ident] = item
        return result
    wanted = index(expected_rows, 'expected.jobs')
    actual = index(observed_rows, 'observed.jobs')
    missing = sorted(wanted.keys() - actual.keys())
    unexpected = sorted(actual.keys() - wanted.keys())
    unexpected_success = sorted(i for i in unexpected if actual[i].get('conclusion') == 'success')
    not_completed = sorted(i for i in actual.keys() & wanted.keys() if actual[i]['status'] != 'completed')
    mandatory_skip = sorted(i for i in actual.keys() & wanted.keys()
                            if wanted[i]['conclusion'] == 'success' and actual[i].get('conclusion') == 'skipped')
    mismatch = sorted(i for i in actual.keys() & wanted.keys()
                      if actual[i]['status'] == 'completed' and wanted[i]['conclusion'] != actual[i]['conclusion'])
    return {'schema_version': '1', 'status': 'failure' if missing or unexpected or not_completed or mismatch else 'success',
            'coordinates': {k: context[k] for k in COORDINATES}, 'scope': context['scope'],
            'expected_source': expected['source'], 'observed_source': observed['source'],
            'expected_jobs': expected_rows, 'observed_jobs': observed_rows,
            'missing': missing, 'unexpected': unexpected, 'unexpected_success': unexpected_success,
            'not_completed': not_completed, 'mandatory_skip': mandatory_skip, 'mismatch': mismatch}


def fingerprint(observation):
    """Stable SHA/test-or-job/observation key; no run ID, clock or message text."""
    _object(observation, 'observation')
    _coordinates(observation, ('candidate_sha',), 'observation')
    if observation.get('subject_type') not in ('test', 'job'):
        raise InvalidEvidence('observation.subject_type: expected test or job')
    for key in ('subject_id', 'observation_code'):
        _nonempty(observation.get(key), f'observation.{key}')
    identity = {k: observation[k] for k in ('candidate_sha', 'subject_type', 'subject_id', 'observation_code')}
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return 'ci-observation-v1:' + hashlib.sha256(payload).hexdigest()


def route(observation, existing):
    """Return a reference to an existing issue only; no network or mutation."""
    if not isinstance(existing, list):
        raise InvalidEvidence('existing: expected list')
    key = fingerprint(observation)
    seen = set()
    match = None
    for item in existing:
        _object(item, 'existing')
        prior = _nonempty(item.get('fingerprint'), 'existing.fingerprint')
        url = _nonempty(item.get('issue_url'), 'existing.issue_url')
        if prior in seen:
            raise InvalidEvidence(f'existing: duplicate fingerprint {prior}')
        seen.add(prior)
        parsed = urlparse(url)
        if parsed.scheme != 'https' or not parsed.netloc or parsed.username or parsed.password:
            raise InvalidEvidence('existing.issue_url: expected HTTPS issue URL')
        if prior == key:
            match = url
    return {'fingerprint': key, 'existing_issue_url': match}


def read(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    jobs = sub.add_parser('compare-jobs')
    for name in ('context', 'expected', 'observed'):
        jobs.add_argument('--' + name, type=Path, required=True)
    identity = sub.add_parser('route')
    identity.add_argument('--observation', type=Path, required=True)
    identity.add_argument('--existing', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'compare-jobs':
            if args.expected.resolve() == args.observed.resolve():
                raise InvalidEvidence('expected and observed must be independent files')
            result = compare_jobs(read(args.context), read(args.expected), read(args.observed))
            ok = result['status'] == 'success'
        else:
            result = route(read(args.observation), read(args.existing))
            ok = True
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result = {'schema_version': '1', 'status': 'failure', 'error': str(exc)}
        ok = False
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())

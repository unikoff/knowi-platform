"""Convert JUnit cases to comparison records with explicit, reviewed ID mapping.

The mapping is a JSON object keyed by exact ``classname::name`` from JUnit.
Values are repo-relative canonical IDs. Unknown cases and duplicate mappings
fail closed; no path is guessed from a framework classname.
"""
import argparse
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

if __package__:
    from tooling.ci.selected_test_results import InvalidEvidence, _unique_object
else:
    from selected_test_results import InvalidEvidence, _unique_object


def normalize(root, mapping):
    if root.tag not in ('testsuite', 'testsuites'):
        raise InvalidEvidence('not a JUnit testsuite')
    if not isinstance(mapping, dict) or not mapping:
        raise InvalidEvidence('empty JUnit ID mapping')
    for suite in root.iter('testsuite'):
        direct = suite.findall('testcase')
        if list(suite.findall('testsuite')):
            continue
        counts = {'tests': len(direct), 'failures': sum(c.find('failure') is not None for c in direct),
                  'errors': sum(c.find('error') is not None for c in direct),
                  'skipped': sum(c.find('skipped') is not None for c in direct)}
        for field, actual in counts.items():
            declared = suite.get(field)
            if declared is not None and (not declared.isdigit() or int(declared) != actual):
                raise InvalidEvidence(f'JUnit suite {field} disagrees with cases')
    cases = list(root.iter('testcase'))
    if not cases:
        raise InvalidEvidence('JUnit has no test cases')
    rows = []
    seen = set()
    for case in cases:
        classname, name = case.get('classname'), case.get('name')
        if not classname or not name:
            raise InvalidEvidence('JUnit testcase lacks classname or name')
        key = classname + '::' + name
        ident = mapping.get(key)
        if not isinstance(ident, str) or not ident.strip():
            raise InvalidEvidence(f'JUnit testcase has no mapped ID: {key}')
        if ident in seen:
            raise InvalidEvidence(f'duplicate JUnit ID: {ident}')
        seen.add(ident)
        status, result = case.get('status'), case.get('result')
        if status not in (None, 'run', 'notrun') or result not in (None, 'completed', 'suppressed'):
            raise InvalidEvidence(f'unsupported JUnit execution status: {key}')
        special = [child for child in case if child.tag in ('failure', 'error', 'skipped')]
        if len(special) > 1:
            raise InvalidEvidence(f'conflicting JUnit outcomes: {key}')
        outcome = {'failure': 'failed', 'error': 'error', 'skipped': 'skipped'}.get(
            special[0].tag if special else '', 'passed')
        if status == 'notrun' or result == 'suppressed':
            if special and outcome != 'skipped':
                raise InvalidEvidence(f'conflicting JUnit execution status: {key}')
            if not special:
                outcome = 'notrun'
        row = {'id': ident, 'outcome': outcome, 'attempt': 1}
        if outcome == 'skipped':
            reason = special[0].get('message') or (special[0].text or '').strip()
            if not reason:
                raise InvalidEvidence(f'JUnit skip lacks reason: {key}')
            row['reason'] = reason
        rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--junit', required=True, type=Path)
    parser.add_argument('--mapping', required=True, type=Path)
    args = parser.parse_args()
    try:
        mapping = json.loads(args.mapping.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
        records = normalize(ET.parse(args.junit).getroot(), mapping)
        print(json.dumps({'results': records}, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, ET.ParseError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

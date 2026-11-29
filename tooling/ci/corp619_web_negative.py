"""Verify that both Web profiles catch exactly the committed negative fixture."""
import json
import sys
from pathlib import Path

EXPECTED = sorted([
    'apps/web/src/features/admin/OperationRow.test.mjs :: audit renders the actual R4/R5 action labels, scope title and human-entered reason',
    'apps/web/src/features/admin/OperationRow.test.mjs :: unknown and anonymized audit records do not expose internal identifiers or redacted reason',
    'apps/web/src/features/admin/OperationRow.fallback.test.mjs :: missing reason uses reviewed fallback text',
])

FAILED_ID = 'apps/web/src/features/admin/OperationRow.fallback.test.mjs :: missing reason uses reviewed fallback text'


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def verify(report, expected):
    assert report['node'] == 'v24.18.0'
    assert report['tests']['completed'] and report['tests']['exit_code'] == 1
    assert all(item['completed'] and item['exit_code'] == 0 for item in report['scripts'])
    assert not report['duplicates']
    assert report['missing_expected'] == [] and report['unexpected_expected'] == []
    assert sorted(report['actual_ids']) == sorted(expected)
    assert len(report['results']) == len(expected)
    assert [(item['id'], item['outcome']) for item in report['results'] if item['outcome'] != 'passed'] == [(FAILED_ID, 'failed')]


def main():
    selected, wide, planned, baseline = map(load, sys.argv[1:])
    assert sorted(planned['ids']) == EXPECTED
    assert selected['planned_ids'] == EXPECTED
    assert selected['missing'] == [] and selected['unexpected'] == []
    assert set(EXPECTED).issubset(baseline)
    verify(selected, EXPECTED)
    verify(wide, baseline)
    print(f'PASS negative control: selected={len(EXPECTED)}, wide={len(baseline)}, exactly one expected failure each, no skipped IDs')


if __name__ == '__main__':
    main()

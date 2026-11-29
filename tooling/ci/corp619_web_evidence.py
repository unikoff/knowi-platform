import json
import sys
from pathlib import Path

# This reviewed list is independent of selector expansion and both executions.
EXPECTED = sorted([
    'apps/web/src/features/admin/OperationRow.test.mjs :: audit renders the actual R4/R5 action labels, scope title and human-entered reason',
    'apps/web/src/features/admin/OperationRow.test.mjs :: unknown and anonymized audit records do not expose internal identifiers or redacted reason',
    'apps/web/src/features/admin/OperationRow.fallback.test.mjs :: missing reason uses reviewed fallback text',
])

def load(name):
    return json.loads(Path(name).read_text(encoding='utf-8'))

def assert_report(report, expected=None):
    assert report['node'] == 'v24.18.0', report['node']
    assert report['tests']['completed'] and report['tests']['exit_code'] == 0, report['tests'].get('error')
    assert all(x['completed'] and x['exit_code'] == 0 for x in report['scripts'])
    assert report['actual_ids'] and not report['duplicates']
    assert all(x['outcome'] == 'passed' for x in report['results'])
    if expected is not None:
        assert sorted(report['actual_ids']) == sorted(expected), 'actual IDs differ from independently supplied IDs'

mode, *args = sys.argv[1:]
if mode == 'prepare':
    out = Path(args[0]); out.mkdir(parents=True, exist_ok=True)
    for name, obj in [('selected-selector.json', {'type':'discovery','values':['web-operation-row-v1']}), ('wide-selector.json', {'type':'discovery','values':['legacy.web.release']}), ('selected-golden.json', EXPECTED)]:
        (out/name).write_text(json.dumps(obj, ensure_ascii=False, indent=2)+'\n',encoding='utf-8')
elif mode == 'plan':
    plan, base, head = load(args[0]), args[1], args[2]
    assert plan['base_sha'] == base and plan['candidate_sha'] == head
    assert plan['event'] == 'pr' and plan['mode'] == 'selected'
    assert plan['rules_version'] == '1-experimental.web-operation-row'
    assert [g['group_id'] for g in plan['groups']] == ['web.admin.operation-row'], plan['groups']
    g = plan['groups'][0]
    assert g['service'] == 'web' and g['required'] is True and g['environment'] == 'web-node24.18'
    assert g['selector'] == {'type':'discovery','values':['web-operation-row-v1']}
    assert all(plan[name] is (name == 'web_checks') for name in ('web_checks','core_checks','runner_checks','analytics_checks'))
elif mode == 'golden':
    baseline, output = load(args[0]), Path(args[1])
    assert_report(baseline)
    assert set(EXPECTED).issubset(baseline['actual_ids'])
    output.write_text(json.dumps(sorted(baseline['actual_ids']), ensure_ascii=False, indent=2)+'\n',encoding='utf-8')
elif mode == 'compare':
    selected, wide, planned, wide_golden = map(load,args)
    assert_report(selected, EXPECTED)
    assert sorted(planned['ids']) == EXPECTED
    assert selected['planned_ids'] == EXPECTED
    assert_report(wide, wide_golden)
    assert set(EXPECTED).issubset(wide['actual_ids'])
    print(f"PASS selected={len(EXPECTED)} wide={len(wide_golden)}; all IDs and outcomes match")
else:
    raise SystemExit('unknown mode')

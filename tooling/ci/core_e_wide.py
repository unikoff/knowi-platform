"""Run unchanged wide preview group and retain raw JUnit + pytest phase events."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
import traceback
from tooling.ci import preview_checks
from tooling.ci.core_notification_selection import records, check_junit


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--group', choices=('unit','runtime','http-1','http-2'), required=True)
    p.add_argument('--output', required=True, type=Path)
    a=p.parse_args(); a.output.mkdir(parents=True,exist_ok=False)
    events=a.output/'events'; events.mkdir(); junit=a.output/'junit'; junit.mkdir()
    os.environ['CORE_E_EVENTS']=str(events.resolve())
    if os.environ.get('PYTEST_ADDOPTS'):
        raise ValueError('pre-existing pytest addopts unsupported')
    os.environ['PYTEST_ADDOPTS']='-p tooling.ci.core_e_capture'
    original=preview_checks.pytest_checked
    def retain(files,env,report,prefix='services/core-api/tests/'):
        return original(files,env,junit/Path(report).name,prefix=prefix)
    preview_checks.pytest_checked=retain
    start=time.monotonic(); error=None
    try:
        preview_checks.main(a.group)
    except BaseException as exc:
        error=f'{type(exc).__name__}: {exc}'
        traceback.print_exc()
    all_events=[]; event_files=sorted(events.glob('*.jsonl')); subtests_by_junit={}
    for path in event_files:
        rows=[json.loads(x) for x in path.read_text(encoding='utf8').splitlines()]
        endings=[x for x in rows if x.get('kind')=='end']
        if len(endings)!=1 or not endings[0].get('junit') or endings[0]['junit'] in subtests_by_junit:
            error=error or 'incomplete or duplicate pytest event stream'
        else:
            subtests=[x for x in rows if x.get('kind')=='subtest']
            parents={x['id'] for x in rows if x.get('kind')=='collected'}
            subtest_ids=[x.get('id') for x in subtests]
            if (len(subtest_ids)!=len(set(subtest_ids)) or any(not x.get('id') or x.get('parent') not in parents for x in subtests)):
                error=error or 'invalid or duplicate subtest identity'
            if any(x.get('outcome')!='passed' or x.get('xfail') for x in subtests):
                error=error or 'subtest failed, skipped, or xfailed'
            subtests_by_junit[endings[0]['junit']]=len(subtests)
        all_events.extend(rows)
    collected=[x['id'] for x in all_events if x.get('kind')=='collected']
    if not collected or len(collected)!=len(set(collected)):
        error=error or 'empty or duplicate wide collection'
    try:
        actual=records(all_events,collected)
    except ValueError as exc:
        error=error or str(exc); actual=[]
    # Compare raw JUnit cases with the independently captured phase IDs.
    junit_error=None
    try:
        import xml.etree.ElementTree as ET
        merged=ET.Element('testsuites')
        junit_files=list(junit.glob('*.xml'))
        if {path.name for path in junit_files} != set(subtests_by_junit):
            raise ValueError('raw JUnit and pytest sessions differ')
        for path in junit_files:
            tree=ET.parse(path).getroot()
            suites=list(tree.iter('testsuite'))
            if len(suites)!=1:
                raise ValueError('expected exactly one JUnit suite per pytest session')
            suite=suites[0]; cases=suite.findall('testcase')
            if int(suite.get('tests', '-1')) != len(cases)+subtests_by_junit[path.name]:
                raise ValueError('raw JUnit count disagrees with cases and subtests')
            # Normalize only the in-memory comparison copy; raw JUnit stays untouched.
            suite.set('tests', str(len(cases)))
            merged.append(tree)
        executed=[x['id'] for x in actual if x['outcome']!='notrun']
        if not executed: raise ValueError('no executed wide JUnit cases')
        merged_path=a.output/'merged-junit.xml'
        ET.ElementTree(merged).write(merged_path,encoding='utf8',xml_declaration=True)
        check_junit(merged_path,executed,actual)
    except Exception as exc:
        junit_error=str(exc)
        error=error or junit_error
    output={'group':a.group,'candidate_sha':os.environ['CANDIDATE_SHA'],
            'github_sha':os.environ['CORE_E_HEAD_SHA'],'workflow_sha':os.environ['GITHUB_WORKFLOW_SHA'],
            'run_id':os.environ['GITHUB_RUN_ID'],'run_attempt':os.environ['GITHUB_RUN_ATTEMPT'],
            'duration_seconds':round(time.monotonic()-start,6),'results':actual,'error':error,'junit_error':junit_error}
    (a.output/'wide.json').write_text(json.dumps(output,indent=2)+'\n',encoding='utf8')
    return int(error is not None)
if __name__=='__main__': sys.exit(main())

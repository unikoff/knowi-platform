"""Prepare CORP-618 PR evidence; negative mutation stays in this job checkout."""
import argparse
import json
from importlib.metadata import version
import os
from pathlib import Path
import platform
import subprocess
import sys

POLICY='services/core-api/pymentor_core/modules/notifications/policy.py'
OLD='base = retry_after'; POS='base = int(retry_after)'; NEG='base = BACKOFF_SECONDS[0]'
RULE='core.notifications.http'; ENV='core-http-pg16-redis7'

def git(*args, env=None):
    return subprocess.run(['git',*args],check=True,capture_output=True,text=True,env=env).stdout.strip()

def main():
    p=argparse.ArgumentParser();p.add_argument('--mode',choices=('positive','negative'),required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    a.output.mkdir(parents=True,exist_ok=True)
    head=os.environ['CORE_E_HEAD_SHA'];base=os.environ['CORE_E_BASE_SHA']
    if git('rev-parse','HEAD')!=head or git('status','--porcelain','--untracked-files=all'):
        raise ValueError('expected clean Actions checkout at GITHUB_SHA')
    if git('diff','--name-only',base,head)!=POLICY:
        raise ValueError('PR must only change the single approved policy file')
    before=git('show',base+':'+POLICY);after=git('show',head+':'+POLICY)
    if before.count(OLD)!=1 or after!=before.replace(OLD,POS):
        raise ValueError('positive diff is not the approved fixture')
    if a.mode=='negative':
        path=Path(POLICY);data=path.read_text(encoding='utf8')
        if data.count(POS)!=1: raise ValueError('cannot create exact mutant')
        path.write_text(data.replace(POS,NEG),encoding='utf8')
        env=dict(os.environ,GIT_AUTHOR_NAME='CI fixture',GIT_AUTHOR_EMAIL='ci-fixture@example.invalid',
                 GIT_COMMITTER_NAME='CI fixture',GIT_COMMITTER_EMAIL='ci-fixture@example.invalid',
                 GIT_AUTHOR_DATE='2026-01-01T00:00:00Z',GIT_COMMITTER_DATE='2026-01-01T00:00:00Z')
        git('add','--',POLICY);git('commit','--no-gpg-sign','-m','CI fixture: controlled retry mutant',env=env)
    candidate=git('rev-parse','HEAD')
    if git('status','--porcelain','--untracked-files=all'): raise ValueError('candidate is not clean')
    cmd=[sys.executable,'-B','tooling/ci/release_plan.py','--mode','pr','--head',candidate,'--base-ref',base,'--experimental-profile','core-notifications']
    plan=json.loads(subprocess.run(cmd,check=True,capture_output=True,text=True).stdout)
    groups=plan.get('groups');expected={'type':'discovery','values':[RULE]}
    if not isinstance(groups,list) or len(groups)!=1:
        raise ValueError('planner scheduled other groups or no group')
    group=groups[0]
    if (group.get('service'),group.get('group_id'),group.get('selector'),group.get('environment'),group.get('required')) != ('core',RULE,expected,ENV,True):
        raise ValueError('planner did not select exactly notification rule')
    if plan.get('candidate_sha')!=candidate or plan.get('base_sha')!=base:
        raise ValueError('planner SHA mismatch')
    (a.output/'planner.json').write_text(json.dumps(plan,indent=2)+'\n',encoding='utf8')
    (a.output/'selector.json').write_text(json.dumps(group['selector'])+'\n',encoding='utf8')
    context={'schema_version':'1','candidate_sha':candidate,'base_sha':base,'rules_version':plan['rules_version'],
             'service':'core','group_id':RULE,'run_id':os.environ['GITHUB_RUN_ID'],'run_attempt':os.environ['GITHUB_RUN_ATTEMPT'],
             'profile':'selected','workflow_sha':os.environ['GITHUB_WORKFLOW_SHA'],'profile_version':'core-notifications-v1',
             'environment':ENV,'environment_version':'pg16-redis7-v1','tool_versions':'python='+platform.python_version()+' pytest='+version('pytest')}
    (a.output/'context.json').write_text(json.dumps(context,indent=2)+'\n',encoding='utf8')
    (a.output/'coordinates.json').write_text(json.dumps({'github_sha':head,'candidate_sha':candidate,'base_sha':base,'mode':a.mode})+'\n',encoding='utf8')
    print('candidate',candidate,'mode',a.mode)
if __name__=='__main__': main()

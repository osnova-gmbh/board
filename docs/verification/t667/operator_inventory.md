# Read-only operator inventory helper

Executable source retained as documentation; save the code block as `operator_inventory.py` to run it. The reproducer uses the recorded isolated fixture layout and requires the pinned candidate checkout.

```python
"""Read-only Board-side inventory. No application imports, auth extraction, dispatch or model calls.

The operator exports /api/update and /api/policy from their existing authenticated
Board page into a JSON object {"update": ..., "policy": ...}, then runs this on
the actual Board host. Use an owner-only output directory; review before sharing.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

ap=argparse.ArgumentParser(description=__doc__)
ap.add_argument('--repo',required=True,type=Path)
ap.add_argument('--data',required=True,type=Path)
ap.add_argument('--readback',required=True,type=Path)
ap.add_argument('--settings',type=Path)
ap.add_argument('--thread',default='T667')
ap.add_argument('--context',choices=('production-operator','isolated-local'),default='production-operator')
ap.add_argument('--out',required=True,type=Path)
a=ap.parse_args()
# Same hardening flags as the inspected candidate's config.GIT_SAFE, copied here
# to avoid importing application modules or triggering data migrations.
git_safe=['-c','core.fsmonitor=false','-c','core.hooksPath=NUL' if os.name=='nt' else 'core.hooksPath=/dev/null',
          '-c','diff.external=','-c','core.pager=cat','-c','submodule.recurse=false','-c','status.submoduleSummary=false',
          '-c','gpg.program=false','-c','core.sshCommand=false','-c','credential.helper=','--no-pager']
def git(*args):
    p=subprocess.run(['git',*git_safe,*args],cwd=a.repo,capture_output=True,text=True,timeout=20)
    if p.returncode:raise RuntimeError('Read-only git command failed: '+args[0])
    return p.stdout.strip()
readback=json.loads(a.readback.read_text())
update=readback.get('update') or {}
policy=readback.get('policy') or {}
prefix=str(update.get('running') or '')
running=git('rev-parse','--verify',prefix+'^{commit}') if re.fullmatch(r'[0-9a-f]{7,40}',prefix) else None
folder=git('rev-parse','HEAD')
settings_path=a.settings or a.repo/'board-settings.json'
settings=json.loads(settings_path.read_text()) if settings_path.is_file() else {}
thread=None
if (a.data/'board.db').is_file():
    with sqlite3.connect((a.data/'board.db').resolve().as_uri()+'?mode=ro',uri=True) as db:
        row=db.execute('SELECT body_json FROM threads WHERE id=?',(a.thread,)).fetchone()
        thread=json.loads(row[0]) if row else None
    backend='sqlite'
else:
    snapshot=json.loads((a.data/'state.json').read_text())
    thread=snapshot.get('threads',{}).get(a.thread)
    backend='json'
fields=('id','cwd','created','engine','cloud','cloudProvider','cloudToolEvents','run','status','complete','decisionRevision')
queue=settings.get('merge_queue','direct')
if isinstance(queue,dict):
    queue_summary={'default':queue.get('default','direct'),'repo':(queue.get('repos') or {}).get('osnova-gmbh/board'),
                   'trunk_direct':queue.get('trunk_direct',settings.get('trunk_direct'))}
else:queue_summary=queue
if isinstance(queue_summary,dict) and isinstance(queue_summary.get('trunk_direct'),dict):
    direct=queue_summary['trunk_direct']
    queue_summary['trunk_direct']={'default':direct.get('default',False),'repo':(direct.get('repos') or {}).get('osnova-gmbh/board')}
rules=[{'repo':r.get('repo'),'allow':r.get('allow')} for r in policy.get('repo_rules',[])
       if isinstance(r,dict) and str(r.get('repo','')).lower()=='osnova-gmbh/board']
result={'context':a.context,'captured_at':datetime.datetime.now(datetime.UTC).isoformat(),
        'repo':str(a.repo),'data':str(a.data),'running_prefix_from_live_api':prefix,'running_full_sha':running,
        'checkout_full_sha':folder,'dirty_paths':git('status','--porcelain').splitlines(),
        'candidate':'5ba20146f38a75bef2ad784c692b7bce148aec25','storage_backend':backend,
        'thread':{k:thread.get(k) for k in fields} if thread else None,
        'effective_policy_api_signature':policy.get('signature'),'target_repo_rules':rules,
        'settings_file':str(settings_path),'queue_setting_from_disk':queue_summary,
        'auto_accept_complete':settings.get('auto_accept_complete',False),
        'auto_accept_complete_after_minutes':settings.get('auto_accept_complete_after_minutes',0),
        'still_required':['actual Board service BOARD_MERGE_QUEUE and BOARD_TRUNK_DIRECT overrides',
                          'authenticated gh login identity and PR-comment write permission',
                          'eligible open PR and exact head owned by the selected cloud thread',
                          'approved rollback anchor and owner-only pretrial backup',
                          'local negative acceptance failures resolved before production execution'],
        'production_action_performed':False}
a.out.write_text(json.dumps(result,indent=2))
print(json.dumps(result,indent=2))

```

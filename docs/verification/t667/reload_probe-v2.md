# Fresh-process readback

Executable source retained as documentation; save the code block as `reload_probe-v2.py` to run it. The reproducer uses the recorded isolated fixture layout and requires the pinned candidate checkout.

```python
import http.cookiejar
import json
import os
from pathlib import Path
import socket
import sys
import threading
import urllib.request

BASE=Path(os.environ.get('T667_AUDIT_DIR','/tmp/t667-local-evidence-xffgfmhv'))
OUT=BASE/'attempt-2'
with socket.socket() as sock:
    sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
for key in list(os.environ):
    if key.startswith('BOARD_'):os.environ.pop(key)
os.environ.update(BOARD_DATA=str(OUT/'data'),BOARD_PORT=str(port),BOARD_SETTINGS=str(OUT/'data/settings.json'),
                  BOARD_AUTHORITY=str(OUT/'data/authority.md'),BOARD_SELF_UPDATE='0',BOARD_POLICY='strict')
sys.path.insert(0,os.environ.get('T667_SOURCE_ROOT',str(BASE/'source')))
from board import app,ownbranches,selfupdate,store,web
selfupdate.mark_start()
server=app.Server(('127.0.0.1',port),web.H)
worker=threading.Thread(target=server.serve_forever);worker.start()
client=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
url=f'http://127.0.0.1:{port}'
try:
    with client.open(url+'/',timeout=20) as r:assert r.status==200
    with client.open(url+'/api/state',timeout=20) as r:
        state=json.load(r);assert r.status==200
    expected=json.loads((OUT/'results.json').read_text())
    result={}
    for tid,old in expected['completion'].items():
        now=state['threads'][tid]
        result[tid]={'complete':now.get('complete',False),'status':now.get('status'),'kind':(now.get('lastDecision') or {}).get('kind')}
        assert result[tid]['kind']==old['observed_decision']
        result[tid]['previous_status']=old['status']
        result[tid]['status_changed_on_reload']=result[tid]['status']!=old['status']
        assert result[tid]['complete']==old['complete']
    (OUT/'restart-http-state.json').write_text(json.dumps(state,indent=2))
    (OUT/'restart-outcomes.json').write_text(json.dumps(result,indent=2))
    for number,payload in json.loads((OUT/'git-derived-inputs.json').read_text()).items():
        payload['thread']['cloudToolEvents']=False
        accepted=ownbranches.verify_cloud(payload['tid'],payload['thread'],'local/trial',int(number),payload['pr'],'local-operator')
        result['branch-'+number]={'cloudToolEvents':False,'accepted':accepted,'ref_before_thread':payload['git_ref_evidence']['before_thread']}
    (OUT/'explicit-tool-events-false.json').write_text(json.dumps(result,indent=2))
    print('FRESH PROCESS: decision kinds and completion flags survived HTTP readback; status transitions retained explicitly')
    print('RELOAD OUTCOMES:',json.dumps({k:v for k,v in result.items() if not k.startswith('branch-')}))
    print('NATIVE CLOUD FLAG FALSE:',json.dumps({k:v for k,v in result.items() if k.startswith('branch-')}))
finally:
    server.shutdown();worker.join(timeout=10);server.server_close()

```

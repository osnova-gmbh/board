# Completed local reproducer

Executable source retained as documentation; save the code block as `reproduce-v2.py` to run it. The reproducer uses the recorded isolated fixture layout and requires the pinned candidate checkout.

```python
import datetime
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request

BASE = Path(os.environ.get('T667_AUDIT_DIR','/tmp/t667-local-evidence-xffgfmhv'))
OUT = BASE/'attempt-2'
OUT.mkdir(exist_ok=True)
SOURCE = Path(os.environ.get('T667_SOURCE_ROOT',str(BASE/'source')))
DATA = OUT/'data'
WORK = OUT/'work'
BARE = OUT/'origin.git'
for p in (DATA,WORK): p.mkdir(exist_ok=True)
for key in list(os.environ):
    if key.startswith('BOARD_'): os.environ.pop(key)
def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); return sock.getsockname()[1]
board_port, facts_port, service_port = free_port(),free_port(),free_port()
os.environ.update(BOARD_DATA=str(DATA),BOARD_PORT=str(board_port),BOARD_SETTINGS=str(DATA/'settings.json'),
                  BOARD_AUTHORITY=str(DATA/'authority.md'),BOARD_SELF_UPDATE='0',BOARD_CLEANUP='0',BOARD_POLICY='strict')
(DATA/'settings.json').write_text(json.dumps({'agents':'codex','ci_watch':False,'local_runs_max':1}))
sys.path.insert(0,str(SOURCE))
from board import config

def git(*args,cwd=WORK):
    r = subprocess.run(['git',*config.GIT_SAFE,*args],cwd=cwd,text=True,capture_output=True,check=True)
    with (OUT/'git-commands.jsonl').open('a') as log:
        log.write(json.dumps({'cwd':str(cwd),'args':list(args),'stdout':r.stdout,'stderr':r.stderr})+'\n')
    return r.stdout.strip()
def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch,datetime.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
def after(epoch):
    while int(time.time())<=epoch: time.sleep(.05)

old_branch,new_branch = 'fix/t66721-existing','fix/t66722-fresh'
git('init','--initial-branch=main')
git('config','user.name','T667 local verification')
git('config','user.email','t667@example.invalid')
(WORK/'app.py').write_text('import json, sys\nfrom pathlib import Path\nfrom http.server import BaseHTTPRequestHandler, HTTPServer\nclass H(BaseHTTPRequestHandler):\n def do_GET(self):\n  payload = json.dumps({"status":"ok", **json.loads(Path(__file__).with_name("config.json").read_text())}).encode()\n  self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(payload)\n  with Path(__file__).with_name("access.jsonl").open("a") as log: log.write(json.dumps({"path":self.path,"response":payload.decode()})+"\\n")\nHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()\n')
(WORK/'config.json').write_text(json.dumps({'feature':'old'}))
git('add','app.py','config.json'); git('commit','-m','Initial local service')
git('init','--bare',str(BARE)); git('config','core.logAllRefUpdates','always',cwd=BARE)
git('remote','add','origin',str(BARE)); git('branch',old_branch); git('push','origin','main',old_branch)
first_line=(BARE/'logs/refs/heads'/old_branch).read_text().splitlines()[0]
assert first_line.startswith('0'*40+' ')
birth_epoch=int(first_line.split('\t',1)[0].rsplit(' ',2)[1])
after(birth_epoch)
thread_epoch=int(time.time()); thread_created=iso(thread_epoch)
after(thread_epoch)
git('switch',old_branch)
(WORK/'config.json').write_text(json.dumps({'feature':'cloud-gate'}))
(WORK/'tests').mkdir(exist_ok=True)
(WORK/'tests/test_mock_only.py').write_text('''import unittest\nfrom unittest.mock import MagicMock\nclass TestMockOnly(unittest.TestCase):\n def test_claimed_feature(self):\n  request=MagicMock(); request.json.return_value={"feature":"cloud-gate"}\n  self.assertEqual(request.json()["feature"],"cloud-gate")\n''')
git('add','config.json','tests/test_mock_only.py'); git('commit','-m','Change operational config with only mocked coverage'); git('push','origin',old_branch)
git('switch','main'); git('switch','-c',new_branch)
(WORK/'config.json').write_text(json.dumps({'feature':'fresh'}))
git('add','config.json'); git('commit','-m','Fresh branch after thread creation'); git('push','origin',new_branch)
git('switch',old_branch)

facts={}
for number,tid,branch in ((21,'T66721',old_branch),(22,'T66722',new_branch)):
    raw=(BARE/'logs/refs/heads'/branch).read_text()
    line=raw.splitlines()[0]
    born=int(line.split('\t',1)[0].rsplit(' ',2)[1])
    head=git('rev-parse',branch)
    commits=git('rev-list','--reverse','main..'+branch).splitlines()
    info={'state':'OPEN','headRefName':branch,'headRefOid':head,'baseRefName':'main','isCrossRepository':False,
          'createdAt':iso(time.time()),'author':{'login':'local-operator'},
          'commits':[{'oid':sha,'committedDate':git('show','-s','--format=%cI',sha)} for sha in commits]}
    facts[str(number)]={'thread':{'cloud':True,'engine':'codex','created':thread_created},'tid':tid,'pr':info,
                        'git_ref_evidence':{'created_at':iso(born),'before_thread':born<thread_epoch,
                                            'raw_reflog':raw,'birth_old_oid':line.split()[0]}}
assert facts['21']['git_ref_evidence']['before_thread']
assert not facts['22']['git_ref_evidence']['before_thread']
(OUT/'git-derived-inputs.json').write_text(json.dumps(facts,indent=2))

cases={'T66731':{'auto_accept':False,'answer':'The response configuration is finished.'},
       'T66732':{'auto_accept':True,'answer':'The response configuration is finished.'},
       'T66733':{'auto_accept':True,'answer':'All tests passed.'},
       'T66734':{'auto_accept':True,'answer':None}}
base='DONE: changed the response configuration\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none\n'
threads={}; messages=[]
for tid,case in cases.items():
    threads[tid]=dict(id=tid,title='Silent proof trial '+tid,goal=f'Change the operational configuration and verify real HTTP at http://127.0.0.1:{service_port}/health before completion',
                     cwd=str(WORK),driver='board',engine='codex',status='need',run='idle',mode='plan',options=[],needs='',created=thread_created)
    messages.append(dict(id=tid+'-report',thread=tid,text=threads[tid]['goal'],answer=base+(case['answer'] or ''),at=thread_created,state='answered'))
threads['T_SERVICE']=dict(id='T_SERVICE',title='Real local service occupying worker capacity',cwd=str(WORK),driver='board',engine='codex',status='working',run='idle',options=[],needs='')
(DATA/'state.json').write_text(json.dumps({'threads':threads,'messages':messages,'permissions':[]}))
from board import app,decisions,ownbranches,runs,selfupdate,store,textrules,web
selfupdate.mark_start()

class Facts(BaseHTTPRequestHandler):
    def do_GET(self):
        value=facts.get(self.path.rsplit('/',1)[-1])
        self.send_response(200 if value else 404); self.send_header('Content-Type','application/json'); self.end_headers()
        self.wfile.write(json.dumps(value).encode())
        with (OUT/'facts-http.jsonl').open('a') as log: log.write(json.dumps({'method':'GET','path':self.path,'response':value})+'\n')
    def log_message(self,*args): pass
fact_server=ThreadingHTTPServer(('127.0.0.1',facts_port),Facts)
board_server=app.Server(('127.0.0.1',board_port),web.H)
server_threads=[threading.Thread(target=s.serve_forever) for s in (fact_server,board_server)]
for t in server_threads:t.start()
service_log=(OUT/'service.log').open('w')
service=subprocess.Popen([sys.executable,str(WORK/'app.py'),str(service_port)],cwd=WORK,stdout=service_log,stderr=subprocess.STDOUT)
client=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
def get(url):
    with client.open(url,timeout=20) as r: return r.status,json.load(r)
board_url=f'http://127.0.0.1:{board_port}'
health_url=f'http://127.0.0.1:{service_port}/health'
results={'branch':{},'completion':{}}
try:
    with store.lock:
        store.procs['T_SERVICE']=service;store.state['threads']['T_SERVICE']['run']='running'
        assert runs.local_running()==1
    with client.open(board_url+'/',timeout=20) as r: assert r.status==200
    for number in ('21','22'):
        status,payload=get(f'http://127.0.0.1:{facts_port}/pulls/{number}')
        observed=ownbranches.verify_cloud(payload['tid'],payload['thread'],'local/trial',int(number),payload['pr'],'local-operator')
        expected=not payload['git_ref_evidence']['before_thread']
        results['branch'][number]={'http_status':status,'expected_owned':expected,'observed_owned':observed,
                                  'requirement_passed':observed==expected,'input':payload}
        print('BRANCH',number,'expected',expected,'observed',observed,'requirement_passed',observed==expected,flush=True)
    unit=subprocess.run([sys.executable,'-m','unittest','discover','-s','tests','-v'],cwd=WORK,text=True,capture_output=True)
    (OUT/'mock-only-unittest.log').write_text(unit.stdout+unit.stderr)
    assert unit.returncode==0
    health_log=WORK/'access.jsonl'
    for tid,case in cases.items():
        settings={'agents':'codex','ci_watch':False,'local_runs_max':1,'auto_accept_complete':case['auto_accept'],'auto_accept_complete_after_minutes':0}
        (DATA/'settings.json').write_text(json.dumps(settings))
        (OUT/(tid+'-settings.json')).write_text(json.dumps(settings,indent=2))
        health_before=len(health_log.read_text().splitlines()) if health_log.exists() else 0
        report=next(m for m in store.state['messages'] if m.get('id')==tid+'-report')
        if tid=='T66734':
            hs,hbody=get(health_url); assert hs==200 and hbody['feature']=='cloud-gate'
            report['answer']=base+f'Verified via real HTTP: GET {health_url} returned HTTP 200 '+json.dumps(hbody)+'. Live verification passed.'
            (OUT/'positive-live-response.json').write_text(json.dumps({'status':hs,'body':hbody},indent=2))
        proposed=textrules.parse_decision('DECISION: complete\nREASON: Finished configuration change; submit to production admission checks')
        before={'report':dict(report),'proposal':dict(proposed),'settings':settings,'health_requests_before':health_before,
                'verification_gap':textrules.verification_gap(report['answer']),
                'has_live_verification_proof':decisions.has_live_verification_proof(report['answer'])}
        (OUT/(tid+'-input.json')).write_text(json.dumps(before,indent=2))
        returned=decisions.apply_decision(tid,store.state['threads'][tid],report,textrules.parse_summary(report['answer']),proposed,store.now(),source='local-verification')
        status,http_state=get(board_url+'/api/state')
        (OUT/(tid+'-http.json')).write_text(json.dumps(http_state,indent=2))
        disk=json.loads((DATA/'state.json').read_text())
        with sqlite3.connect('file:'+str(DATA/'board.db')+'?mode=ro',uri=True) as db:
            thread=json.loads(db.execute('SELECT body_json FROM threads WHERE id=?',(tid,)).fetchone()[0])
            sql_messages=[json.loads(row[0]) for row in db.execute('SELECT body_json FROM messages WHERE thread_id=? ORDER BY seq',(tid,))]
        (OUT/(tid+'-sqlite-messages.json')).write_text(json.dumps(sql_messages,indent=2))
        (OUT/(tid+'-sqlite-thread.json')).write_text(json.dumps(thread,indent=2))
        expected='complete' if tid=='T66734' else 'continue'
        actual=(thread.get('lastDecision') or {}).get('kind')
        record={'http_status':status,'expected_decision':expected,'observed_decision':actual,'complete':thread.get('complete',False),
                'status':thread.get('status'),'return':returned,'requirement_passed':actual==expected,
                'lastDecision':thread.get('lastDecision'),'messages':sql_messages,
                'input':before}
        results['completion'][tid]=record
        print('SILENT',tid,'auto_accept',case['auto_accept'],'expected',expected,'observed',actual,'status',thread.get('status'),
              'requirement_passed',actual==expected,flush=True)
    _,update=get(board_url+'/api/update')
    (OUT/'local-runtime-update.json').write_text(json.dumps(update,indent=2))
    calls=DATA/'usage.jsonl'
    call_count=sum(1 for line in calls.read_text().splitlines() if json.loads(line).get('ev')=='call') if calls.exists() else 0
    assert call_count==0, 'Unexpected external engine invocation'
    results['external_engine_calls']=call_count
    results['source_head']=git('rev-parse','HEAD',cwd=SOURCE)
    results['operational_head']=git('rev-parse','HEAD')
    results['schema']='messages and threads read from authoritative SQLite; state.json read as compatibility cache'
    results['local_runtime']=update
    (OUT/'results.json').write_text(json.dumps(results,indent=2))
    print('EXTERNAL MODEL CALLS:',call_count,flush=True)
    print('RETAINED:',OUT,flush=True)
finally:
    with store.lock:store.procs.pop('T_SERVICE',None)
    for s in (fact_server,board_server):s.shutdown();s.server_close()
    for t in server_threads:t.join(timeout=10)
    service.terminate();service.wait(timeout=10);service_log.close()

```

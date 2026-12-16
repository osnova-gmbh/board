# T765 live verification — Decision 43gmms22

Tested report head: `3f9b0112ada92e6d51c6fd87f1ea7eac8ea19ebf`.
Commands ran in the existing research worktree, on real configured repositories,
real files, local HTTP listeners, and an isolated Board subprocess. No mocks or
stand-in model replies were used. This verification does not close every original
T683 obligation.

## Commands and observed outputs

`python .scratch/t765-live/verify.py` performed fresh HTTPS Git fetches from both
configured origins. It resolved the pushed public report branch and private
feature branch to the expected exact commits, compared all 190 private committed
blobs with disk and the public receipt's byte counts/SHA-256 values, and passed.
A real same-size byte mutation of an owned copy of the replay results failed the
hash check; restoration passed and the copy was removed. Source files were not
modified.

A stdlib HTTP server served only the public `docs/research` directory. Actual GETs
returned 200 and exact Git-blob bytes for the two report editions, artifact index,
safe receipt and all 15 proof PNGs (19 files). `/report.md` returned 404. This tests
the scoped delivery directory; it is not a full traversal/privacy penetration test.

Actual output:

```text
remote Git receipt: PASS, private_files=190
 disk mutation control: PASS, same_size_corruption=rejected, restoration=accepted
public evidence HTTP delivery: PASS, fetched_files=19, private_report_http=404
verification failure: FAIL, Board startup timeout
```

The first harness's readiness predicate incorrectly treated any HTTP error as
not-ready. The Board log showed a real listener had started. That failed first
attempt is retained, not counted as a startup pass. The follow-up
`python .scratch/t765-live/probe.py` separated TCP readiness from API authorization
and repeated only the same isolated read after restarting the owned server:

```text
attempt 1: HTTP 401 {"error":"no board cookie: reload the board page"}
attempt 2: HTTP 401 {"error":"no board cookie: reload the board page"}
owned server processes terminated; no cookie requested, no alternate endpoint, no model exchange
```

The actual Board command was `python -I server.py`, with a task-owned
`.scratch/t765-live/board-data`, `BOARD_SELF_UPDATE=0`, `BOARD_CLEANUP=0`,
`BOARD_NO_BROWSER=1`, isolated settings/authority/strict-policy paths and an
OS-allocated loopback port (55121 for the follow-up). No production endpoint or
shared Board instance was used. Both follow-up launches bound the listener and
returned the same real authorization response. This establishes startup/restart
and protected HTTP behavior, **not** authorized state continuity, queue delivery,
steering, model generation or a successful browser trial. No cookie acquisition or
authentication workaround was attempted. The initial script never reached its
Playwright branch. No screenshots/videos were created by this trial.

A read-only SQLite connection to the task-owned `board.db` executed
`PRAGMA integrity_check` and returned `ok`. No credential table/value was read and
no database content was published. This is database integrity evidence, not an
application behavior or queue-recovery proof.

## Remaining blockers

- Authorized Board browser/API behavior is blocked here by the actual HTTP 401.
  Playwright is importable, but no browser test passed and no visual verdict is
  claimed. The protected route was not reached through another mechanism.
- `command -v claude` and `command -v agy` returned no executable. A Codex binary
  exists, but its presence is not an engine trial, proof of sign-in, or Board
  routing evidence. T708 retains native replay ownership; no new native exchange
  or quota retry was made. Current Antigravity quota recovery is unverified.
- Historical full WebMs remain unavailable; the truncated cloudSteps prefix
  cannot establish full command effects or a credentials audit. No Windows-path
  discovery or raw credential inspection was attempted.
- PR #792 was open with `REVIEW_REQUIRED`; the prior head's CI passed with Windows
  and UI jobs skipped. Those skipped jobs are not equivalent to executed passes.
  The updated report head must receive its own checks/review before landing.
- No production code, prompt, sign-in, tool installation, model account, billing,
  or rollout change was made. The safe Git/disk/HTTP delivery path passed; the
  original end-to-end multi-engine audit remains incomplete as listed above.

## Exact verification scripts

These are the scripts actually executed, retained as report text rather than
production tooling. The first script's failed readiness check is deliberately
preserved. All paths refer to task-owned or configured checkouts.


### verify.py

```python
import hashlib,json,os,pathlib,socket,subprocess,sys,time,urllib.request,threading,http.server
root=pathlib.Path.cwd(); private=root.parents[2]/'board-protocol-evidence'
# Locate configured sibling checkout without credential inspection.
private=pathlib.Path('/workspace/osnova-gmbh/board-protocol-evidence')
out=root/'.scratch/t765-live'; data=out/'board-data';data.mkdir(exist_ok=True)
def git(repo,*args):return subprocess.check_output(['git',*args],cwd=repo,stderr=subprocess.STDOUT)
def digest(b):return hashlib.sha256(b).hexdigest()
receipt=json.loads((root/'docs/research/t765-private-evidence-receipt.json').read_text())
report={'revision':git(root,'rev-parse','HEAD').decode().strip(),'checks':[]}
def record(name,**kwargs):report['checks'].append({'name':name,**kwargs});print(name,json.dumps(kwargs),flush=True)
try:
 git(root,'fetch','origin','research/protocol-audit-evidence-handover')
 git(private,'fetch','origin','evidence/windows-protocol-20261216')
 assert git(root,'rev-parse','FETCH_HEAD').decode().strip()==report['revision']
 assert git(private,'rev-parse','FETCH_HEAD').decode().strip()==receipt['source_commit']
 for e in receipt['files']:
  name=e['path'];p=pathlib.PurePosixPath(name);assert not p.is_absolute() and '..' not in p.parts
  b=git(private,'show',receipt['source_commit']+':'+name)
  assert b==(private/name).read_bytes() and len(b)==e['bytes'] and digest(b)==e['sha256']
 record('remote Git receipt',status='PASS',private_files=190,public_head=report['revision'])
 # Exercise a real on-disk corruption and recovery, without changing source evidence.
 e=next(x for x in receipt['files'] if x['path']=='rerun-gpkzmxil/results.json')
 fixture=out/'hash-negative-control.json';original=git(private,'show',receipt['source_commit']+':'+e['path']);fixture.write_bytes(original)
 assert digest(fixture.read_bytes())==e['sha256'];b=bytearray(original);b[len(b)//2]^=1;fixture.write_bytes(b)
 assert len(fixture.read_bytes())==e['bytes'] and digest(fixture.read_bytes())!=e['sha256']
 fixture.write_bytes(original);assert digest(fixture.read_bytes())==e['sha256'];fixture.unlink()
 record('disk mutation control',status='PASS',same_size_corruption='rejected',restoration='accepted',owned_copy_removed=True)
 # Serve only the public research directory and fetch report + proof bytes over real HTTP.
 handler=lambda *a,**kw:http.server.SimpleHTTPRequestHandler(*a,directory=str(root/'docs/research'),**kw)
 srv=http.server.ThreadingHTTPServer(('127.0.0.1',0),handler);thread=threading.Thread(target=srv.serve_forever);thread.start()
 try:
  for name in ['t683-orch-chat-queue-intake-steer-audit.md','t683-orch-chat-queue-intake-steer-audit.original.md','t683-artifacts/artifact_index.json','t765-private-evidence-receipt.json']+[str(p.relative_to(root/'docs/research')) for p in (root/'docs/research/t683-artifacts/png').glob('*.png')]:
   with urllib.request.urlopen(f'http://127.0.0.1:{srv.server_port}/{name}') as res:assert res.status==200 and res.read()==git(root,'show','HEAD:docs/research/'+name)
  try:urllib.request.urlopen(f'http://127.0.0.1:{srv.server_port}/report.md')
  except urllib.error.HTTPError as ex:assert ex.code==404
  else:raise AssertionError('private report exposed')
  record('public evidence HTTP delivery',status='PASS',fetched_files=19,private_report_http=404)
 finally:srv.shutdown();thread.join();srv.server_close()
 # Real Board runtime, isolated state, no model request or signed-in exchange.
 (data/'settings.json').write_text(json.dumps({'ci_watch':False}));(data/'policy.json').write_text(json.dumps({'preset':'strict'}))
 with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
 env={k:v for k,v in os.environ.items() if not k.startswith('BOARD_')}
 env.update(BOARD_PORT=str(port),BOARD_DATA=str(data),BOARD_SETTINGS=str(data/'settings.json'),BOARD_AUTHORITY=str(data/'authority.md'),BOARD_POLICY=str(data/'policy.json'),BOARD_SELF_UPDATE='0',BOARD_CLEANUP='0',BOARD_NO_BROWSER='1',BOARD_PAGE_FROM_DISK='1')
 def start():
  log=(out/'server.log').open('ab');proc=subprocess.Popen([sys.executable,'-I','server.py'],cwd=root,env=env,stdout=log,stderr=log);log.close()
  for _ in range(150):
   if proc.poll() is not None:raise RuntimeError('Board exited; see local server.log')
   try:
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/state',timeout=1) as res:return proc,json.loads(res.read())
   except OSError:time.sleep(.1)
  proc.terminate();proc.wait(timeout=5);raise RuntimeError('Board startup timeout')
 proc=None
 try:
  proc,state=start();assert 'threads' in state
  with urllib.request.urlopen(f'http://127.0.0.1:{port}/') as res:assert res.status==200 and len(res.read())>100
  record('real Board HTTP startup',status='PASS',threads=len(state['threads']),port=port)
  try:
   from playwright.sync_api import sync_playwright
   with sync_playwright() as pw:
    browser=pw.chromium.launch(headless=True)
    for w,h in [(1440,900),(390,844)]:
     context=browser.new_context(viewport={'width':w,'height':h},record_video_dir=str(out/'video'));page=context.new_page();page.goto(f'http://127.0.0.1:{port}/',wait_until='networkidle');page.screenshot(path=str(out/f'board-{w}.png'),full_page=True);assert page.locator('body').inner_text().strip();context.close()
    browser.close()
   record('desktop/mobile browser smoke',status='PASS',viewports=['1440x900','390x844'],limit='navigation/render only; no model, queue delivery or steering trial')
  except Exception as ex:record('desktop/mobile browser smoke',status='BLOCKED',error=str(ex).splitlines()[0])
  before=set(state['threads']);proc.terminate();proc.wait(timeout=5);proc=None
  proc,state2=start();assert set(state2['threads'])==before
  record('real Board restart',status='PASS',thread_id_set_preserved=True,limit='empty isolated instance; no running turns or queue recovery tested')
 finally:
  if proc is not None and proc.poll() is None:proc.terminate();proc.wait(timeout=5)
except Exception as ex:
 record('verification failure',status='FAIL',error=str(ex));raise
finally:(out/'results.json').write_text(json.dumps(report,indent=2)+'\n')
```

### probe.py

```python
import json,os,pathlib,socket,subprocess,sys,time,urllib.request,urllib.error,sqlite3
r=pathlib.Path.cwd();o=r/'.scratch/t765-live';d=o/'board-data';out=[]
with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
env={k:v for k,v in os.environ.items() if not k.startswith('BOARD_')};env.update(BOARD_PORT=str(port),BOARD_DATA=str(d),BOARD_SETTINGS=str(d/'settings.json'),BOARD_AUTHORITY=str(d/'authority.md'),BOARD_POLICY=str(d/'policy.json'),BOARD_SELF_UPDATE='0',BOARD_CLEANUP='0',BOARD_NO_BROWSER='1',BOARD_PAGE_FROM_DISK='1')
for attempt in [1,2]:
 with (o/'probe-server.log').open('ab') as log:
  p=subprocess.Popen([sys.executable,'-I','server.py'],cwd=r,env=env,stdout=log,stderr=log)
  try:
   for _ in range(150):
    if p.poll() is not None:raise RuntimeError('server exited')
    try:
     with socket.create_connection(('127.0.0.1',port),timeout=.2):break
    except OSError:time.sleep(.1)
   else:raise RuntimeError('listener timeout')
   try:
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/state') as response:row={'http_status':response.status,'body':response.read().decode()}
   except urllib.error.HTTPError as ex:row={'http_status':ex.code,'body':ex.read().decode()}
   row.update(attempt=attempt,port=port);out.append(row);print(json.dumps(row),flush=True)
  finally:p.terminate();p.wait(timeout=5)
(o/'probe-results.json').write_text(json.dumps(out,indent=2)+'\n')
print('owned server processes terminated; no cookie requested, no alternate endpoint, no model exchange')
```

## CI skip and required-check confirmation — message 2kxyc4jv

For head `2512f3a4cd7728c1e2d7eae20ebf69de732ca9bb`, workflow run
`49787997231` completed with conclusion `success`. Check-run records show eight
successful checks: lint, three pydantic compatibility versions, three Ubuntu
shards, and the aggregate `tests (ubuntu-latest)`. Two jobs were skipped:

- `.github/workflows/checks.yml` job `tests-windows` runs only when the event is
  not `pull_request`, or the PR head starts with `trunk-merge/`. This ordinary
  research PR matches neither condition. Windows was intentionally filtered
  out for regular PRs, independently of whether it changes code or documents.
- `ui-gate` runs for non-PR events, Trunk PRs, or when the lint path step emits
  `ui=true`. That step matches `static/`, `tests/browser/`, or
  `board/web.py`, `board/pagefiles.py`, `board/payload.py`. This PR changes only
  `docs/research/`, so it emits no UI flag and the job is skipped.

These are job conditions, not execution failures, quota failures, cancellation
or proof that Windows/browser tests passed. Main, merge-group, manual-dispatch
and Trunk PR events use the broader conditions; none was triggered here to
manufacture extra proof or alter how the PR lands.

Commands used for confirmation:

```sh
gh pr view 792 --json headRefOid,state,statusCheckRollup,reviewDecision
gh api repos/osnova-gmbh/board/actions/runs/49787997231
gh api repos/osnova-gmbh/board/rules/branches/main
gh pr checks 792 --required
```

The rules endpoint reports deletion/non-fast-forward protection and the PR
review rule (one approval and code-owner review); it reports no ruleset required
status-check rule. `gh pr checks 792 --required` prints:

```text
no required checks reported on the 'research/protocol-audit-evidence-handover' branch
```

The separate legacy branch-protection endpoint previously returned HTTP 403, so
its hidden configuration cannot be asserted from that endpoint. The checked-in
Trunk configuration `.trunk/trunk.yaml` separately lists `lint`, `ui-gate`,
`tests (ubuntu-latest)` and `tests (windows-latest)` as required statuses. Of those
four, lint and Ubuntu actually passed; UI and Windows are skipped on this PR.
Therefore the precise conclusion is **all executed checks passed; no required
GitHub checks were reported by the CLI; not all Trunk-listed checks executed**.
A green workflow is not evidence that the skipped suites ran. The PR still
reports `REVIEW_REQUIRED`, and no merge or protection bypass was performed.

## FinishedMessageConflict diagnosis — Decision 46yr5vad

The failure is inherited, not introduced by this documentation branch. The failed
head `53f7f87e596e95a9c0c310eeff0617ea94d9dd49` and its reported PR base
`251d333aff0ffef9c2e08f444e318b311bf2dbea` contain the identical
`tests/test_decide_and_ask.py` blob `0c7ce4af07dd554aeb00796da4805d24744b8c66`.
`git diff --name-only 251d333a...53f7f87e -- board tests .github` is empty: no
branch-authored application, test or workflow change caused the discrepancy.

The original setup reset only memory:

```python
store.state.clear()
store.state.update({"threads": {}, "messages": [], "permissions": []})
```

The test calls `self.setUp()` within each subtest and `answered()` reuses `m0`
with timestamps from `time.gmtime(time.time() - ago_s)`. Its previous finished
`m0` remained in the real SQLite snapshot. Crossing a wall-clock second makes
the newly reused record differ in `answeredAt`, `at` and `startedAt`. The real
store correctly rejects that mutation:

```python
if rid in old and message_finished(previous := json.loads(old[rid][1])):
    if canonical(message_content(previous)) != canonical(message_content(item)):
        ...
        raise FinishedMessageConflict(...)
```

Source references: [original setup and timestamp construction](https://github.com/osnova-gmbh/board/blob/251d333aff0ffef9c2e08f444e318b311bf2dbea/tests/test_decide_and_ask.py#L25),
[subtest loop](https://github.com/osnova-gmbh/board/blob/251d333aff0ffef9c2e08f444e318b311bf2dbea/tests/test_decide_and_ask.py#L230),
and [finished-message guard](https://github.com/osnova-gmbh/board/blob/251d333aff0ffef9c2e08f444e318b311bf2dbea/board/db.py#L237).
The test deliberately uses a fake decision engine; the conflict reproduction
exercises the real setup, decision function, disk persistence and SQLite guard.
It is not a new native/model or live Board routing trial.

### Paired reproduction against old base and current main

The exact test is
`NotDoneIsParked.test_a_note_that_still_names_something_open_takes_complete_back`.
An initial bare unittest invocation produced three different `needs` assertion
failures because it lacked pytest's policy/settings isolation. That was not the
CI failure. Repeating with `BOARD_POLICY=strict` and absent task-owned settings
and authority paths matched `tests/conftest.py`'s isolation and passed naturally.
This setup correction does not change application policy or sign-ins.

The retained comparison script below ran the same unmodified method on the
branch, the old reported base, and the newly merged upstream fix. Source exports
were created with `git archive` under this worktree's ignored `.scratch` directory;
no clone or source-branch modification was needed. To reproduce the scheduling
condition deterministically, the second run waited 1.05 real seconds before each
original setup call. Time, storage, decisions and the immutability guard were not
mocked. Each subprocess used a new task-owned temporary `BOARD_DATA`.

| Source revision | Natural exact test | Same test with real clock waits |
|---|---|---|
| Documentation head `53f7f87e` | Exit 0 | Exit 1; exactly two FinishedMessageConflict subtest errors, matching CI fields |
| Reported PR base `251d333a` | Exit 0 | Exit 1; same two errors and fields |
| Current upstream main `4d8c7a5f` | Exit 0 | Exit 0; all three subtests passed |

Both failed clock-wait runs reported:

```text
FinishedMessageConflict: Finished message m0 cannot be changed: answeredAt, at, startedAt
Ran 1 test
FAILED (errors=2)
```

### Upstream owner/fix and integration

[T685 / PR #789](https://github.com/osnova-gmbh/board/pull/789) already fixed this
exact isolation bug, merged as `4d8c7a5f28feba4b29ec0a479e8cc3ede0fef73e` at
2026-12-16 12:00:23Z. Its description explicitly identifies manual `self.setUp()`
inside subTest loops and `m0` across one-second ticks. The corrected setup states:

```python
with store.lock:
    store._save_generation += 1
    store._dirty.clear()
    store.state.clear()
    store.state.update({"threads": {}, "messages": [], "permissions": []})
if config.STATE_FILE.with_name("board.db").exists():
    with store._disk:
        store.board_store().write_state({"threads": {}, "messages": [], "permissions": []})
```

[Exact upstream diff](https://github.com/osnova-gmbh/board/commit/4d8c7a5f28feba4b29ec0a479e8cc3ede0fef73e)
clears SQLite consistently with memory and fences pending saves; it preserves the
production finished-message guard. Main's check-run records for that commit show
success for lint, compatibility, Ubuntu shards/aggregate, **Windows and UI**.
Those are upstream main results, distinct from PR #792's skipped-job results.

`git merge --no-edit origin/main` brought that existing fix and intervening main
changes into the research branch without conflict. No new test/application fix,
production prompt change or workflow-condition edit was authored here. The code
changes in the merge belong to their upstream commits; the task-authored changes
remain reports/evidence only relative to the updated base. The resulting branch's
natural exact test passed in 0.093 seconds; the clock-wait test passed in 4.365
seconds. The full decision-module result and the resulting head's CI checks are
reported in the final delivery receipt. Review and original audit access limits
remain separate obligations; no historical protocol verdict was upgraded.

Reproduction commands (with `BOARD_SETTINGS` and `BOARD_AUTHORITY` set to absent
paths under `.scratch/t765-diagnosis`, and `BOARD_POLICY=strict`):

```sh
python -I tests/test_decide_and_ask.py NotDoneIsParked.test_a_note_that_still_names_something_open_takes_complete_back
python .scratch/t765-diagnosis/compare.py
python -I .scratch/t765-diagnosis/compare.py "$PWD" timed
python -I tests/test_decide_and_ask.py
```

Exact comparison script (report text only):

```python
import io,json,os,pathlib,runpy,subprocess,sys,tarfile,time,unittest,contextlib
root=pathlib.Path.cwd();out=root/'.scratch/t765-diagnosis';runs=[]
refs={'branch':'53f7f87e596e95a9c0c310eeff0617ea94d9dd49','reported-base':'251d333aff0ffef9c2e08f444e318b311bf2dbea','upstream-fixed':'4d8c7a5f28feba4b29ec0a479e8cc3ede0fef73e'}
if len(sys.argv)>1:
 folder=pathlib.Path(sys.argv[1]);timed=sys.argv[2]=='timed';os.chdir(folder)
 os.environ['BOARD_POLICY']='strict';os.environ['BOARD_SETTINGS']=str(out/'absent-settings.json');os.environ['BOARD_AUTHORITY']=str(out/'absent-authority.md')
 sys.path.insert(0,str(folder));mod=runpy.run_path(str(folder/'tests/test_decide_and_ask.py'));cls=mod['NotDoneIsParked']
 if timed:
  original=cls.setUp
  def wall_clock_setup(self):
   time.sleep(1.05)
   original(self)
  cls.setUp=wall_clock_setup
 suite=unittest.TestSuite([cls('test_a_note_that_still_names_something_open_takes_complete_back')]);result=unittest.TextTestRunner(verbosity=2).run(suite);sys.exit(not result.wasSuccessful())
for label,ref in refs.items():
 folder=root if label=='branch' else out/label
 if label!='branch':
  folder.mkdir(exist_ok=True)
  blob=subprocess.check_output(['git','archive',ref],cwd=root)
  with tarfile.open(fileobj=io.BytesIO(blob)) as archive:archive.extractall(folder,filter='data')
 for mode in ['natural','timed']:
  cmd=[sys.executable,'-I',str(pathlib.Path(__file__).resolve()),str(folder),mode]
  result=subprocess.run(cmd,cwd=root,capture_output=True,text=True);log=out/f'{label}-{mode}.log';log.write_text(result.stdout+result.stderr)
  row={'source':label,'revision':ref,'mode':mode,'exit':result.returncode,'FinishedMessageConflict': 'FinishedMessageConflict' in log.read_text(),'log':str(log.relative_to(root))};runs.append(row);print(json.dumps(row),flush=True)
(out/'comparison.json').write_text(json.dumps(runs,indent=2)+'\n')
```

"""An abruptly killed test owner leaves no live HTTP server or registered caller."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_real_fixture_children_exit_when_their_owner_is_killed(tmp_path):
    # The observer is a separate process so Linux adoption/reaping cannot affect
    # pytest or another test's children. Windows waits on real process handles.
    observer = r'''
import ctypes,json,os,pathlib,signal,subprocess,sys,time
root,work=sys.argv[1:]
sys.path.insert(0,str(pathlib.Path(root)/'tests'))
linux=sys.platform.startswith('linux')
if linux:
    assert ctypes.CDLL(None,use_errno=True).prctl(36,1,0,0,0)==0
parent_code="""
import json,pathlib,sys,time
sys.path.insert(0,str(pathlib.Path(sys.argv[1])/'tests'))
from http_board import HTTPBoard
fixture=HTTPBoard()
fixture.setUp()
caller=fixture.caller('T5')
extra=fixture.process("import subprocess,sys; leaf=subprocess.Popen([sys.executable,'-I','-c','import time;time.sleep(120)'],start_new_session=True); print(leaf.pid,flush=True);sys.stdin.read()")
leaf=int(fixture.line(extra))
pathlib.Path(sys.argv[2]).write_text(json.dumps({'pids':[fixture.proc.pid,caller.pid,extra.pid,leaf],'data':str(fixture.data)}))
time.sleep(120)
"""
ready=pathlib.Path(work)/'ready.json'
parent=subprocess.Popen([sys.executable,'-B','-I','-c',parent_code,root,str(ready)])
pids=[]; handles=[]; api=None
try:
    deadline=time.monotonic()+20
    while not ready.exists() and time.monotonic()<deadline:
        assert parent.poll() is None,'fixture owner exited during setup'
        time.sleep(.02)
    receipt=json.loads(ready.read_text()); pids=receipt['pids']
    if sys.platform=='win32':
        from browser_fixture import _WindowsBrowserJob
        probe=_WindowsBrowserJob(); api=probe.api
        for pid in pids:
            handle=api.OpenProcess(0x100000,False,pid)
            assert handle
            handles.append(handle)
    parent.kill(); parent.wait(timeout=5)
    if linux:
        remaining=set(pids); deadline=time.monotonic()+10
        while remaining and time.monotonic()<deadline:
            for pid in list(remaining):
                try:
                    reaped,_=os.waitpid(pid,os.WNOHANG)
                except ChildProcessError:
                    reaped=pid if not pathlib.Path('/proc',str(pid)).exists() else 0
                if reaped:remaining.remove(pid)
            time.sleep(.02)
        assert not remaining, f'fixture processes survived owner death: {remaining}'
    elif api is not None:
        for handle in handles:
            assert api.WaitForSingleObject(handle,10000)==0,'fixture process survived owner death'
    else:
        raise RuntimeError('this lifetime contract targets Linux and Windows')
finally:
    if parent.poll() is None:parent.kill(); parent.wait(timeout=5)
    if linux:
        for pid in pids:
            try:os.killpg(pid,signal.SIGKILL)
            except ProcessLookupError:pass
        while True:
            try:os.waitpid(-1,0)
            except ChildProcessError:break
    if api is not None:
        for handle in handles:api.CloseHandle(handle)
        probe.close()
    if ready.exists():
        import shutil
        data=json.loads(ready.read_text())['data']
        deadline=time.monotonic()+10
        while True:
            try:
                shutil.rmtree(data)
                break
            except PermissionError as exc:
                # The process handles already signalled. Wait for Windows to
                # finish releasing inherited log handles, with a firm deadline.
                if getattr(exc,'winerror',None) not in (32,33) or time.monotonic()>=deadline:
                    raise
                time.sleep(.05)
print('owner death reaped the complete actual fixture tree')
'''
    result = subprocess.run([sys.executable, '-B', '-I', '-c', observer, str(ROOT), str(tmp_path)],
                            env=os.environ.copy(), capture_output=True, text=True, encoding='utf-8', timeout=55)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'reaped the complete actual fixture tree' in result.stdout

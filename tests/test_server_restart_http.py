"""Whole Board restart handoff through production HTTP and actual server processes."""
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import time
import uuid

from fixtures.continuity.stand_in import FAKE, make_python_cli
from http_board import HTTPBoard, ROOT

SUPERVISOR = r'''
import os,pathlib,signal,subprocess,sys,time
if sys.platform.startswith('linux'):
    import ctypes
    if ctypes.CDLL(None,use_errno=True).prctl(36,1,0,0,0):
        raise OSError(ctypes.get_errno(),'PR_SET_CHILD_SUBREAPER')
control=pathlib.Path(sys.argv[2])
root=subprocess.Popen([sys.executable,'-B','-I',str(pathlib.Path(sys.argv[1])/'server.py')],
                      cwd=sys.argv[1],stdin=subprocess.DEVNULL,stdout=sys.stderr,stderr=sys.stderr)
print(root.pid,flush=True)
try:
    while not (control/'stop').exists():
        status = root.poll()
        if status is not None:
            (control/"root-exit").write_text(str(status), encoding="utf-8")
        time.sleep(.02)
finally:
    if sys.platform.startswith('linux'):
        def children():
            result=[]
            for entry in pathlib.Path('/proc').iterdir():
                if not entry.name.isdigit(): continue
                try:
                    fields=(entry/'stat').read_text().rsplit(')',1)[1].split()
                    if int(fields[1])==os.getpid(): result.append(int(entry.name))
                except (OSError,ValueError,IndexError): pass
            return result
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            pids=children()
            if not pids: break
            for pid in pids:
                try: os.kill(pid,signal.SIGKILL)
                except ProcessLookupError: pass
            while True:
                try: pid,_=os.waitpid(-1,os.WNOHANG)
                except ChildProcessError: break
                if not pid: break
            time.sleep(.02)
        assert not children(),'whole-Board fixture descendants leaked'
    elif sys.platform == 'win32':
        # As on Linux, the whole tree ends before the data folder goes: a run, a hook or a fresh server started by a
        # restart outlives a terminated root and keeps board.db open (WinError 32 when the folder is removed).
        import ctypes,json as _json
        query=("$all=@(Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId); $want=@(%d); "
               "do { $n=$want.Count; $want=@($want + ($all | Where-Object { $want -contains $_.ParentProcessId } | "
               "ForEach-Object { $_.ProcessId }) | Select-Object -Unique) } while ($want.Count -gt $n); "
               "ConvertTo-Json @($want)" % root.pid)
        try:
            out=subprocess.run(['powershell','-NoProfile','-NonInteractive','-Command',query],capture_output=True,text=True,
                               timeout=120).stdout
            tree=[int(p) for p in _json.loads(out or '[]') if int(p)!=os.getpid()]
        except (OSError,ValueError,subprocess.SubprocessError):
            tree=[root.pid]
        k32=ctypes.WinDLL('kernel32')
        k32.OpenProcess.restype=ctypes.c_void_p
        handles=[h for h in (k32.OpenProcess(0x00100001,False,pid) for pid in tree) if h]   # SYNCHRONIZE|TERMINATE
        for h in handles:
            k32.TerminateProcess(ctypes.c_void_p(h),1)
        for h in handles:
            k32.WaitForSingleObject(ctypes.c_void_p(h),15000)   # TerminateProcess returns before the process is gone
            k32.CloseHandle(ctypes.c_void_p(h))
        if root.poll() is None:
            root.wait(timeout=10)
    elif root.poll() is None:
        root.terminate()
        root.wait(timeout=10)
'''


class FullBoard(HTTPBoard):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='board-restart-http-')))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('BOARD_')}
        from provider_environment import isolate_provider_discovery
        isolate_provider_discovery(self.env, self.data)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        self.provider_env = self.data / 'provider-env.jsonl'
        provider = self.data / 'provider.py'
        provider.write_text(f'''import json,os,runpy,sys
if '--output-format' in sys.argv:
    with open({str(self.provider_env)!r},'a',encoding='utf-8') as stream:
        stream.write(json.dumps({{'has_session': 'BOARD_SESSION' in os.environ,
                                 'has_session_file': 'BOARD_SESSION_FILE' in os.environ}})+'\\n')
runpy.run_path({str(FAKE)!r},run_name='__main__')
''', encoding='utf-8')
        cli = make_python_cli(self.data / 'bin', provider, name='claude')
        control = self.data / 'provider.json'
        control.write_text(json.dumps({'dir': str(self.data / 'provider')}), encoding='utf-8')
        self.bearer = uuid.uuid4().hex
        self.env.update(BOARD_DATA=str(self.data), BOARD_SETTINGS=str(self.data / 'settings.json'),
                        BOARD_AUTHORITY=str(self.data / 'authority.md'), BOARD_PORT=str(self.port),
                        BOARD_POLICY='strict', BOARD_PAGE_FROM_DISK='1', BOARD_NO_BROWSER='1', BOARD_SELF_UPDATE='0', BOARD_CLEANUP='0',
                        BOARD_CLAUDE=cli, FAKE_CLAUDE_CTL=str(control), BOARD_MOBILE_BEARER_TOKEN=self.bearer,
                        **getattr(self, 'extra_env', {}))
        (self.data / 'settings.json').write_text(json.dumps({'ci_watch': False, 'agents': 'claude'}), encoding='utf-8')
        seed = {
            'threads': {tid: {'id': tid, 'title': tid, 'driver': 'board', 'cwd': str(self.data),
                             'status': 'need', 'run': 'idle', 'hold': {'by': 'user', 'why': 'test hold'}}
                        for tid in ('ORCH', 'T5')}, 'messages': [], 'permissions': []}
        self.prepare_seed(seed)
        (self.data / 'state.json').write_text(json.dumps(seed), encoding='utf-8')
        self.control = self.data / 'fixture-control'
        self.control.mkdir()
        self.log = self.enterContext((self.data / 'server.log').open('w+', encoding='utf-8'))
        self.proc = self.process(SUPERVISOR, str(ROOT), str(self.control), control=self.control)
        self.initial_pid = int(self.line(self.proc))
        self.cookie = ''
        headers, _ = self.until(lambda: self.request('/login', expected=303, auth=False))
        self.cookie = headers['Set-Cookie'].split(';', 1)[0]

    def until(self, read, predicate=lambda value: True):
        deadline = time.monotonic() + 40
        last = None
        while time.monotonic() < deadline:
            try:
                last = read()
                if predicate(last):
                    return last
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(.05)
        self.log.flush()
        self.log.seek(0)
        exit_file = self.control / 'root-exit'
        status = exit_file.read_text(encoding='utf-8') if exit_file.exists() else 'still running'
        self.fail(f'whole Board did not recover: {last!r}; root PID {self.initial_pid}: {status}\n{self.log.read()}')

    def server_pid(self):
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as conn:
            client_port = conn.getsockname()[1]
            for _ in range(5):
                pid = self.evaluate('from board import peers; '
                                    'print(json.dumps(peers.owner(int(sys.argv[2]), int(sys.argv[3]))))',
                                    self.port, client_port)
                if isinstance(pid, int) and pid > 0:
                    return pid
                time.sleep(.05)
        return None



class ServerRestart(FullBoard):
    def test_real_restart_preserves_cookie_and_canonical_state_and_releases_old_port_lock(self):
        before_pid = self.until(self.server_pid, lambda pid: isinstance(pid, int))
        self.request('/api/threads/rename', {'thread': 'T5', 'title': 'durable before restart'})
        # the server saves on a background writer thread: the answer comes before the commit
        before = self.until(self.snapshot, lambda state: state['threads']['T5']['title'] == 'durable before restart')['threads']['T5']
        self.request('/api/restart', {})
        self.until(self.server_pid, lambda pid: isinstance(pid, int) and pid != before_pid)
        _, raw = self.until(lambda: self.request('/api/state'))
        self.assertEqual(json.loads(raw)['threads']['T5']['title'], 'durable before restart')
        self.assertEqual(self.snapshot()['threads']['T5']['title'], before['title'])
        # The old cookie remains valid, and the replacement can perform and persist writes.
        self.request('/api/threads/rename', {'thread': 'T5', 'title': 'durable after restart'})
        self.until(self.snapshot, lambda state: state['threads']['T5']['title'] == 'durable after restart')
        self.assertFalse(list((self.data / 'runtime').glob('session-*')), 'session handoff was not consumed')
        # The old process frees the port and the data-folder lock, then exits: the new server can answer while the
        # old one is still being torn down (Windows ends a process asynchronously), so wait for its end, bounded.
        handed_over = time.monotonic()
        alive = lambda: self.evaluate('from board import peers; '
                                      'print(json.dumps(peers.started(int(sys.argv[2])) is not None))', before_pid)
        deadline = handed_over + 30
        while alive() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(alive(), f'old server {before_pid} still running {time.monotonic() - handed_over:.1f} s '
                                  'after the new one took writes')

        self.request('/api/threads/release', {'thread': 'T5'})
        self.addCleanup(self.request, '/api/threads/hold', {'thread': 'T5', 'why': 'test cleanup', 'stop': True})
        self.request('/api/send', {'thread': 'T5', 'text': 'Actual post-restart work FAKE-SLOW 120',
                                   'via': 'typed', 'request_id': 'post-restart-work'}, bearer=True)
        records = self.until(lambda: [json.loads(line) for line in self.provider_env.read_text(encoding='utf-8').splitlines()]
                             if self.provider_env.exists() else [], bool)
        self.assertTrue(all(record == {'has_session': False, 'has_session_file': False} for record in records), records)
        self.until(self.snapshot, lambda state: bool(state['threads']['T5'].get('pid')))

    def test_real_restart_goes_through_while_another_process_holds_the_server_log(self):
        # 18 Dec, Staging: board-server.log was held open without sharing; every restart raised PermissionError and
        # the old code kept running. The new board starts, writing a log of its own, and the old one exits.
        before_pid = self.until(self.server_pid, lambda pid: isinstance(pid, int))
        logs = self.data / 'logs'
        logs.mkdir(exist_ok=True)
        held = logs / 'board-server.log'
        held.write_text('', encoding='utf-8')
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel32.CreateFileW.restype = wintypes.HANDLE
            kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            handle = kernel32.CreateFileW(str(held), 0x40000000, 0, None, 3, 0x80, None)   # GENERIC_WRITE, no sharing
            self.assertNotEqual(handle, wintypes.HANDLE(-1).value, ctypes.get_last_error())
            self.addCleanup(kernel32.CloseHandle, handle)
            with self.assertRaises(PermissionError):
                held.open('a', encoding='utf-8')
        else:
            held.chmod(0)
            self.addCleanup(held.chmod, 0o644)
            if os.access(held, os.W_OK):
                self.skipTest('this user can write any file: the log cannot be made unwritable')
        self.request('/api/restart', {})
        after_pid = self.until(self.server_pid, lambda pid: isinstance(pid, int) and pid != before_pid)
        self.assertNotEqual(after_pid, before_pid)
        self.assertFalse(self.evaluate('from board import peers; '
                                      'print(json.dumps(peers.started(int(sys.argv[2])) is not None))', before_pid))
        self.assertTrue(list(logs.glob('board-server-*.log')), 'the restart wrote no log of its own')
        self.request('/api/threads/rename', {'thread': 'T5', 'title': 'written after a restart past a held log'})
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'written after a restart past a held log')

"""Disposable production HTTP handler, store and caller processes, without handler doubles."""
import http.client
import json
import os
import queue
import shutil
import signal
from pathlib import Path
import subprocess
import sys
import contextlib
import tempfile
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
SERVER = r'''
import importlib, json, os, pathlib, sys, threading, time, traceback
sys.path.insert(0, sys.argv[1])
security = None
if os.environ.get("BOARD_HTTP_DISABLE_DEBUG") == "1":
    sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "tests"))
    from process_security import disable_debug_privilege
    security = disable_debug_privilege()
protocol = sys.stdout
sys.stdout = sys.stderr
diagnostics = threading.Event()
def dump_threads():
    while not diagnostics.wait(30):
        print("fixture server thread snapshot after 30 seconds", file=sys.stderr, flush=True)
        for ident, frame in sys._current_frames().items():
            print("Thread", ident, file=sys.stderr, flush=True)
            traceback.print_stack(frame, file=sys.stderr)
watchdog = threading.Thread(target=dump_threads, daemon=True)
watchdog.start()
from board import app, config, quiet, runs, store, web
store.state.clear()
control = pathlib.Path(sys.argv[2])
store.state.update(json.loads((control / "seed.json").read_text(encoding="utf-8")))
store.flush()
with app.Server(("127.0.0.1", 0), web.H) as server:
    port = server.server_port
    config.PORT = port
    os.environ["BOARD_PORT"] = str(port)
    server.RequestHandlerClass = importlib.reload(web).H
    worker = threading.Thread(target=server.serve_forever, args=(0.02,))
    worker.start()
    print(json.dumps({"port": port, "pid": os.getpid()}), file=protocol, flush=True)
    try:
        while not (control / "stop").exists():
            for path in sorted(control.glob("command-*.json")):
                try:
                    command = json.loads(path.read_text(encoding="utf-8"))
                except (PermissionError, FileNotFoundError, json.JSONDecodeError):
                    continue
                if command["op"] == "register":
                    with store.lock:
                        from board import peers
                        thread = store.state["threads"][command["thread"]]
                        identity = dict(pid=command["pid"], pidStarted=peers.started(command["pid"]))
                        if command.get("intake"):
                            thread.setdefault("intakeLane", {})["cur"] = dict(identity, run=command["intake"], msgs=[])
                        else:
                            thread.update(identity, run="running")
                            if command.get("run") is not None:
                                thread["runId"] = command["run"]
                elif command["op"] == "decide":
                    from board import decisions, textrules
                    msg = next(msg for msg in store.state["messages"] if msg["id"] == command["message"])
                    result = decisions.decide_next(command["thread"], msg, textrules.parse_summary(msg["answer"]))
                    path.unlink()
                    print(json.dumps({"ok": True, "decision": result}), file=protocol, flush=True)
                    continue
                elif command["op"] == "reconcile":
                    from board import decisions, settle
                    result = settle.sweep() if command.get("settle") else decisions.undecided_answers()
                    path.unlink()
                    print(json.dumps({"ok": True, "picked": result}), file=protocol, flush=True)
                    continue
                elif command["op"] == "inspect_process":
                    from board import peers
                    path.unlink()
                    print(json.dumps({"ok": True, "marked": peers.marked(command["pid"]), "security": security}), file=protocol, flush=True)
                    continue
                elif command["op"] == "notes":
                    from board import orch
                    path.unlink()
                    print(json.dumps({"ok": True, "notes": orch.notes()}), file=protocol, flush=True)
                    continue
                elif command["op"] != "flush":
                    raise ValueError(command)
                store.flush()
                path.unlink()
                print(json.dumps({"ok": True}), file=protocol, flush=True)
            time.sleep(0.01)
    finally:
        quiet.RESTARTING.set()
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
        # A review hand-back can already be inside unlocked CLI discovery/spawn.
        # RESTARTING refuses new starts; wait for admitted starts to publish their
        # real process handles before taking the cleanup snapshot.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with store.lock:
                starting = dict(runs._starting)
            if not starting:
                break
            time.sleep(.02)
        assert not starting, f"fixture starts failed to settle: {starting}"
        from board import intake
        intake_proc = intake._proc.get("p")
        intake.stop("test fixture shutdown")
        if intake_proc is not None:
            intake_proc.wait(timeout=5)
        for proc in list(store.procs.values()):
            runs.kill_tree(proc)
            proc.wait(timeout=5)
        store.flush()
        diagnostics.set()
        watchdog.join(timeout=5)
        assert not watchdog.is_alive(), "fixture diagnostic thread leaked"
        if sys.platform.startswith("linux"):
            reap_fixture_children()
'''
CALLER = r'''
import http.client, json, subprocess, sys
print("ready", flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request.pop("descendant", False):
        child = subprocess.run([sys.executable, "-I", "-c", sys.argv[1]], input=json.dumps(request) + "\n",
                               capture_output=True, text=True, encoding="utf-8", timeout=65, check=True)
        print(child.stdout.strip().splitlines()[-1], flush=True)
        continue
    client = http.client.HTTPConnection("127.0.0.1", request["port"], timeout=60)
    try:
        client.request(request.get("method", "POST"), request["path"], None if request.get("method") == "GET" else json.dumps(request["body"]), request["headers"])
        response = client.getresponse()
        raw = response.read()
        result = raw.decode("utf-8") if request.get("method") == "GET" else json.loads(raw)
        if request.get("include_headers"):
            result = {"body": result, "headers": dict(response.headers)}
        print(json.dumps([response.status, result]), flush=True)
    finally:
        client.close()
'''


@contextlib.contextmanager
def scratch_dir(prefix, *, wait_s=20.0):
    """A temp directory that survives Windows releasing a just-written file late.

    A server process that has exited (or been killed with its job) can still appear to hold board.db for a moment:
    the handle is released asynchronously and scanners may read the fresh file. Removal is retried for a bounded time
    instead of failing a test that already passed; a handle that is still held afterwards leaves the directory behind
    rather than turning into a teardown error."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield path
    finally:
        deadline = time.monotonic() + wait_s
        while path.exists():
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    shutil.rmtree(path, ignore_errors=True)
                    break
                time.sleep(0.1)


class HTTPBoard(unittest.TestCase):
    def setUp(self):
        self.data = self.enterContext(scratch_dir("board-http-"))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.bearer = uuid.uuid4().hex
        self.env.update(BOARD_DATA=str(self.data), BOARD_SETTINGS=str(self.data / "settings.json"),
                        BOARD_AUTHORITY=str(self.data / "authority.md"), BOARD_POLICY="strict", BOARD_PORT="0",
                        BOARD_MOBILE_BEARER_TOKEN=self.bearer)
        from provider_environment import isolate_provider_discovery
        isolate_provider_discovery(self.env, self.data)
        self.prepare_environment(self.env)
        self.log = self.enterContext((self.data / "server.log").open("w+", encoding="utf-8"))
        seed = {"threads": {tid: {"id": tid, "title": title, "goal": "g", "status": "need", "run": "idle",
                                "driver": "board", "cwd": str(self.data), "hold": {"by": "user", "why": "test hold"}}
                            for tid, title in (("ORCH", "orchestrator"), ("T5", "the work"), ("T6", "other work"))},
                "messages": [], "permissions": []}
        self.prepare_seed(seed)
        self.control = self.data / "fixture-control"
        self.control.mkdir()
        (self.control / "seed.json").write_text(json.dumps(seed), encoding="utf-8")
        self.proc = self.process(SERVER, str(ROOT), str(self.control), control=self.control)
        server = json.loads(self.line(self.proc))
        self.port = server["port"]
        self.server_pid = server["pid"]
        self.env["BOARD_PORT"] = str(self.port)
        self.origin = f"http://127.0.0.1:{self.port}"
        headers, _ = self.request("/login", expected=303, auth=False)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    def prepare_environment(self, env):
        """Configure only external executables before the production modules load."""

    def prepare_seed(self, seed):
        """Subclasses provide initial persisted scenario state before the server starts."""

    def process(self, code, *args, control=None, cleanup=None):
        # Contain the whole fixture tree before it can create children. In particular,
        # killing a timed-out Windows server must also release provider executables.
        from browser_fixture import _WindowsBrowserJob
        job = _WindowsBrowserJob() if os.name == "nt" else None
        proc = None
        if sys.platform.startswith("linux"):
            # A killed pytest owner cannot run addCleanup. Request a real kernel
            # parent-death signal; raising exits through the server's finally block.
            code = ("import atexit,ctypes,os,signal,sys\n"
                    f"sys.path.insert(0, {str(ROOT / 'tests')!r})\n"
                    "from process_security import reap_fixture_children\n"
                    "if ctypes.CDLL(None,use_errno=True).prctl(36,1,0,0,0): raise OSError(ctypes.get_errno())\n"
                    "atexit.register(reap_fixture_children)\n"
                    "def _owner_gone(*args):\n"
                    "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "    reap_fixture_children()\n"
                    "    raise SystemExit(0)\n"
                    "signal.signal(signal.SIGTERM, _owner_gone)\n"
                    "if ctypes.CDLL(None,use_errno=True).prctl(1,signal.SIGTERM,0,0,0): raise OSError(ctypes.get_errno())\n"
                    f"if os.getppid() != {os.getpid()}: raise SystemExit(0)\n" + code)
        try:
            proc = subprocess.Popen([sys.executable, "-B", "-I", "-u", "-c", code, *args], env=self.env,
                                    stdin=subprocess.DEVNULL if control else subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True, encoding="utf-8",
                                    creationflags=(0x08000000 | 0x4) if job else 0, start_new_session=job is None)
            if job:
                job.start(proc)
        except BaseException:
            if proc is not None:
                proc.kill()
                proc.wait(timeout=5)
                if proc.stdin:
                    proc.stdin.close()
                proc.stdout.close()
            if job:
                job.close()
            raise

        lines = queue.Queue()
        proc._http_lines = lines

        def read():
            for line in proc.stdout:
                lines.put(line)
            lines.put("")

        reader = threading.Thread(target=read)
        reader.start()

        def close():
            timed_out = False
            try:
                try:
                    if control:
                        (control / "stop").touch()
                    elif proc.stdin:
                        proc.stdin.close()
                except OSError:
                    # A failed caller can already have closed its pipe. Its nonzero
                    # return code below remains a test failure; still reap the tree.
                    pass
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    proc.kill()
                    proc.wait(timeout=5)
            finally:
                if job:
                    handles = []
                    try:
                        handles = job.process_handles()
                        job.check(job.api.TerminateJobObject(job.handle, 1))
                        deadline = time.monotonic() + 15
                        for handle in handles:
                            result = job.api.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000)))
                            self.assertEqual(result, 0, "fixture descendant failed to exit")
                    finally:
                        for handle in handles:
                            job.api.CloseHandle(handle)
                        job.close()
                else:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                reader.join(timeout=5)
                proc.stdout.close()
                self.assertFalse(reader.is_alive(), "process output reader leaked")
            self.log.flush()
            self.log.seek(0)
            output = self.log.read()
            self.assertFalse(timed_out, "fixture process failed to stop: " + output)
            self.assertEqual(proc.returncode, 0, output)
        (self.addCleanup if cleanup is None else cleanup)(close)
        return proc

    def line(self, proc):
        try:
            line = proc._http_lines.get(timeout=75)
        except queue.Empty:
            self.fail("timed out waiting for fixture process output")
        self.assertTrue(line, "fixture process exited before responding")
        return line

    def command(self, **body):
        path = self.control / f"command-{uuid.uuid4().hex}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(body), encoding="utf-8")
        temporary.replace(path)
        result = json.loads(self.line(self.proc))
        if body["op"] in ("notes", "decide", "inspect_process", "reconcile"):
            self.assertTrue(result["ok"])
        else:
            self.assertEqual(result, {"ok": True})
        return result

    def caller(self, tid=None, *, intake=None, run=None):
        proc = self.process(CALLER, CALLER)
        self.assertEqual(self.line(proc).strip(), "ready")
        if tid:
            self.command(op="register", thread=tid, pid=proc.pid, intake=intake, run=run)
        return proc

    def post_as(self, proc, path, body, *, cookie=False, expected=200, descendant=False, method="POST", include_headers=False, extra_headers=None):
        headers = {"Origin": self.origin, "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = self.cookie
        headers.update(extra_headers or {})
        proc.stdin.write(json.dumps({"port": self.port, "path": path, "body": body, "headers": headers, "descendant": descendant, "method": method, "include_headers": include_headers}) + "\n")
        proc.stdin.flush()
        code, result = json.loads(self.line(proc))
        self.assertEqual(code, expected, result)
        return result

    def request(self, path, body=None, *, expected=200, auth=True, origin=None, bearer=False):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {"Origin": origin or self.origin, "Content-Type": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"
        elif auth:
            headers["Cookie"] = self.cookie
            if path in ("/api/send", "/api/threads/new", "/api/edit"):
                # A Python API client is not a browser. Use explicitly configured
                # native credentials, never spoof browser process/Fetch metadata.
                headers["Authorization"] = "Bearer " + self.env["BOARD_MOBILE_BEARER_TOKEN"]
                if isinstance(body, dict):
                    body = {"via": "typed", **body}
        try:
            client.request("GET" if body is None else "POST", path, body if isinstance(body, bytes) else None if body is None else json.dumps(body), headers)
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, expected, raw)
            return response.headers, raw
        finally:
            client.close()

    def snapshot(self):
        # Read the authoritative database in a fresh process, never the compatibility cache.
        return self.evaluate('from board.db import SqliteBoardStore; from pathlib import Path; '
                             'print(json.dumps(SqliteBoardStore(Path(sys.argv[2])).read_state()))', str(self.data / "board.db"))

    def evaluate(self, code, *args, timeout=30):
        """Run real offline production functions in a fresh interpreter on the same store."""
        code = 'import json,sys; sys.path.insert(0,sys.argv[1]); ' + code
        for attempt in range(4):
            result = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT), *map(str, args)],
                                    env=self.env, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
            if result.returncode == 0:
                return json.loads(result.stdout)
            # the database is being written by the board at this moment (Windows: a locked file is refused, not waited for)
            if attempt < 3 and any(w in result.stderr.lower() for w in ("locked", "busy", "permissionerror", "being used")):
                time.sleep(0.5 * (attempt + 1))
                continue
            break
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout,
                                            "\n".join(("", result.stderr[-1500:])))

    def git(self, cwd, *args):
        return self.evaluate('import subprocess; from board import config; '
                             'print(json.dumps(subprocess.check_output(["git", *config.GIT_SAFE, '
                             '"-c", "user.name=test", "-c", "user.email=test@example.invalid", '
                             '"-C", sys.argv[2], *sys.argv[3:]], text=True).strip()))', cwd, *args)

    def decisions(self):
        return [json.loads(line) for path in self.data.glob("decisions*.jsonl") for line in path.read_text(encoding="utf-8").splitlines()]

"""Disposable production HTTP handler, store and caller processes, without handler doubles."""
import http.client
import json
import os
import queue
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SERVER = r'''
import importlib, json, os, sys, threading
from http.server import ThreadingHTTPServer
sys.path.insert(0, sys.argv[1])
from board import config, quiet, runs, store, web
store.state.clear()
store.state.update(json.loads(sys.stdin.readline()))
store.flush()
with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
    port = server.server_port
    config.PORT = port
    os.environ["BOARD_PORT"] = str(port)
    server.RequestHandlerClass = importlib.reload(web).H
    worker = threading.Thread(target=server.serve_forever, args=(0.02,))
    worker.start()
    print(json.dumps({"port": port}), flush=True)
    try:
        for line in sys.stdin:
            command = json.loads(line)
            if command["op"] == "register":
                with store.lock:
                    store.state["threads"][command["thread"]].update(pid=command["pid"], run="running")
            elif command["op"] != "flush":
                raise ValueError(command)
            store.flush()
            print(json.dumps({"ok": True}), flush=True)
    finally:
        server.shutdown()
        worker.join(timeout=5)
        quiet.RESTARTING.set()
        for proc in list(store.procs.values()):
            runs.kill_tree(proc)
            proc.wait(timeout=5)
        store.flush()
'''
CALLER = r'''
import http.client, json, sys
print("ready", flush=True)
for line in sys.stdin:
    request = json.loads(line)
    client = http.client.HTTPConnection("127.0.0.1", request["port"], timeout=10)
    try:
        client.request("POST", request["path"], json.dumps(request["body"]), request["headers"])
        response = client.getresponse()
        print(json.dumps([response.status, json.loads(response.read())]), flush=True)
    finally:
        client.close()
'''


class HTTPBoard(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-http-")))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_DATA=str(self.data), BOARD_SETTINGS=str(self.data / "settings.json"),
                        BOARD_AUTHORITY=str(self.data / "authority.md"), BOARD_POLICY="strict", BOARD_PORT="0")
        self.prepare_environment(self.env)
        self.log = self.enterContext((self.data / "server.log").open("w+", encoding="utf-8"))
        self.proc = self.process(SERVER, str(ROOT))
        seed = {"threads": {tid: {"id": tid, "title": title, "goal": "g", "status": "need", "run": "idle",
                                "driver": "board", "cwd": str(self.data), "hold": {"by": "user", "why": "test hold"}}
                            for tid, title in (("ORCH", "orchestrator"), ("T5", "the work"), ("T6", "other work"))},
                "messages": [], "permissions": []}
        self.prepare_seed(seed)
        self.proc.stdin.write(json.dumps(seed) + "\n")
        self.proc.stdin.flush()
        self.port = json.loads(self.line(self.proc))["port"]
        self.env["BOARD_PORT"] = str(self.port)
        self.origin = f"http://127.0.0.1:{self.port}"
        headers, _ = self.request("/login", expected=303, auth=False)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    def prepare_environment(self, env):
        """Configure only external executables before the production modules load."""

    def prepare_seed(self, seed):
        """Subclasses provide initial persisted scenario state before the server starts."""

    def process(self, code, *args):
        proc = subprocess.Popen([sys.executable, "-B", "-I", "-u", "-c", code, *args], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True, encoding="utf-8")

        lines = queue.Queue()
        proc._http_lines = lines

        def read():
            for line in proc.stdout:
                lines.put(line)
            lines.put("")

        reader = threading.Thread(target=read)
        reader.start()

        def close():
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                self.fail("HTTP fixture process failed to stop")
            finally:
                reader.join(timeout=5)
                proc.stdout.close()
                self.assertFalse(reader.is_alive(), "process output reader leaked")
            self.log.flush()
            self.log.seek(0)
            self.assertEqual(proc.returncode, 0, self.log.read())
        self.addCleanup(close)
        return proc

    def line(self, proc):
        try:
            line = proc._http_lines.get(timeout=15)
        except queue.Empty:
            self.fail("timed out waiting for fixture process output")
        self.assertTrue(line, "fixture process exited before responding")
        return line

    def command(self, **body):
        self.proc.stdin.write(json.dumps(body) + "\n")
        self.proc.stdin.flush()
        self.assertEqual(json.loads(self.line(self.proc)), {"ok": True})

    def caller(self, tid=None):
        proc = self.process(CALLER)
        self.assertEqual(self.line(proc).strip(), "ready")
        if tid:
            self.command(op="register", thread=tid, pid=proc.pid)
        return proc

    def post_as(self, proc, path, body, *, cookie=False, expected=200):
        headers = {"Origin": self.origin, "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = self.cookie
        proc.stdin.write(json.dumps({"port": self.port, "path": path, "body": body, "headers": headers}) + "\n")
        proc.stdin.flush()
        code, result = json.loads(self.line(proc))
        self.assertEqual(code, expected, result)
        return result

    def request(self, path, body=None, *, expected=200, auth=True, origin=None):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Origin": origin or self.origin, "Content-Type": "application/json"}
        if auth:
            headers["Cookie"] = self.cookie
        try:
            client.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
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

    def evaluate(self, code, *args):
        """Run real offline production functions in a fresh interpreter on the same store."""
        code = 'import json,sys; sys.path.insert(0,sys.argv[1]); ' + code
        result = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT), *map(str, args)],
                                env=self.env, capture_output=True, text=True, encoding="utf-8", timeout=15, check=True)
        return json.loads(result.stdout)

    def git(self, cwd, *args):
        return self.evaluate('import subprocess; from board import config; '
                             'print(json.dumps(subprocess.check_output(["git", *config.GIT_SAFE, '
                             '"-c", "user.name=test", "-c", "user.email=test@example.invalid", '
                             '"-C", sys.argv[2], *sys.argv[3:]], text=True).strip()))', cwd, *args)

    def decisions(self):
        return [json.loads(line) for path in self.data.glob("decisions*.jsonl") for line in path.read_text(encoding="utf-8").splitlines()]

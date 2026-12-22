"""POST to the board over real HTTP, in this process: a ThreadingHTTPServer serving the board's own handler on a
loopback port, the session cookie from /login and a same-origin header. Replaces the hand-built FakeRequest objects,
which skipped the socket, header parsing, JSON decoding, the Origin/session/agent checks and the response encoding.

    import real_post
    post = real_post.poster(web)                                  # after `from board import web`
    code, obj = post("/api/send", {...})                          # the signed-in page: (status, decoded JSON)
    code, obj = post("/api/threads/new", {...}, agent="ORCH")     # a program run by thread ORCH, without the cookie

Who is calling is decided by the board from the operating system, as in production. An agent call is made by a real
child process that the board has registered as that thread's run (store.procs), so peers.agent_of finds its thread
through the socket owner and its process tree. The one stand-in: this test process counts as the user's browser for the
three routes that demand a browser peer (peers.browser_peer), because a test process is not a Chromium.
"""
import atexit
import importlib
import json
import os
import subprocess
import sys
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import brief_fill  # noqa: E402

_CLIENT = r"""
import json, sys
from http.client import HTTPConnection
for line in sys.stdin:
    job = json.loads(line)
    conn = HTTPConnection("127.0.0.1", job["port"], timeout=30)
    try:
        conn.request(job["method"], job["path"], job["data"].encode() if job["data"] is not None else None, job["headers"])
        with conn.getresponse() as r:
            print(json.dumps({"status": r.status, "body": r.read().decode("utf-8", "replace"), "headers": dict(r.headers)}), flush=True)
    except Exception as e:
        print(json.dumps({"status": -1, "body": repr(e), "headers": {}}), flush=True)
    finally:
        conn.close()
"""


def poster(web, *, cookie=True, origin=True):
    from board import config, peers, store
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
    port = server.server_port
    # The handler computes its Host/Origin allow-lists and cookie name at import, before the OS picks the port.
    config.PORT = web.config.PORT = port
    server.RequestHandlerClass = importlib.reload(web).H
    mine = os.getpid()
    patcher = mock.patch.object(peers, "browser_peer", lambda c, s: peers.owner(c, s) == mine)
    patcher.start()
    worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    worker.start()
    clients: dict[str, subprocess.Popen] = {}
    session = {"cookie": ""}

    def stop():
        patcher.stop()
        try:
            server.shutdown()
            server.server_close()
        except OSError:
            pass
        for proc in clients.values():
            proc.kill()
    atexit.register(stop)

    def via_child(agent, method, path, data, fields):
        proc = clients.get(agent)
        if proc is None or proc.poll() is not None:
            proc = clients[agent] = subprocess.Popen([sys.executable, "-I", "-c", _CLIENT], stdin=subprocess.PIPE,
                                                     stdout=subprocess.PIPE, text=True)
        before = store.procs.get(agent)
        store.procs[agent] = proc                # the board's own record of that thread's run process
        try:
            proc.stdin.write(json.dumps({"port": port, "method": method, "path": path, "data": data, "headers": fields}) + "\n")
            proc.stdin.flush()
            out = json.loads(proc.stdout.readline())
        finally:
            if before is None:
                store.procs.pop(agent, None)
            else:
                store.procs[agent] = before
        return out["status"], out["body"], out["headers"]

    def request(path, body=None, *, cookie=None, origin=origin, agent="", headers=None, raw=None):
        fields = dict(headers or {})
        if cookie is None:
            cookie = not agent                    # an agent call comes without the page's cookie unless the test says so
        if cookie and session["cookie"]:
            fields["Cookie"] = session["cookie"]
            if not agent:
                fields.setdefault("Sec-Fetch-Site", "same-origin")  # what a page's own fetch sends
        data = None
        if body is not None or raw is not None:
            if origin:
                fields.setdefault("Origin", origin if isinstance(origin, str) else f"http://127.0.0.1:{port}")
            fields["Content-Type"] = "application/json"
            data = raw if raw is not None else json.dumps(body)
        method = "GET" if data is None else "POST"
        if agent:
            status, text, hdrs = via_child(agent, method, path, data, fields)
        else:
            client = HTTPConnection("127.0.0.1", port, timeout=30)
            try:
                client.request(method, path, data.encode() if data is not None else None, fields)
                with client.getresponse() as response:
                    status, text, hdrs = response.status, response.read().decode("utf-8", "replace"), dict(response.headers)
            finally:
                client.close()
        try:
            obj = json.loads(text) if text else None
        except ValueError:
            obj = text
        return status, obj, hdrs

    session["cookie"] = (request("/login")[2].get("Set-Cookie") or "").split(";", 1)[0]

    def post(path, body, brief=True, **kw):
        # an agent's (or any non-page) /api/threads/new body is a brief: what the test leaves out is filled in
        # (tests/brief_fill.py); brief=False sends it as it is, for a test about the brief itself
        page = kw.get("cookie", not kw.get("agent")) and not kw.get("agent")
        if brief and not page:
            body = brief_fill.fill_if_new(path, body)
        code, obj, _ = request(path, body, **kw)
        return code, obj

    post.request, post.port, post.stop = request, port, stop
    return post

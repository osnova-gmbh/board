"""Native authentication through real HTTP, with isolated state and real crypto/peer lookup."""
import concurrent.futures
import hashlib
import hmac
import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
from email.message import Message
from http.server import ThreadingHTTPServer

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-mobile-test-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, mobile_auth as auth, peers, policy, runs, store, web
assert config.DATA == TMP
SECRET = "non-secret-mobile-test-key"
TOKEN = "non-secret-opaque-test-token"


def sign(method="GET", target="/api/state", body=b"", *, ts=None, nonce=None, device="primary", key=SECRET):
    ts = str(int(time.time()) if ts is None else ts)
    nonce = nonce or os.urandom(16).hex()
    canonical = "\n".join((method, target, ts, nonce, hashlib.sha512(body).hexdigest())).encode()
    mac = hmac.new(key.encode(), canonical, hashlib.sha512).hexdigest()
    return f"v1.{device}.{ts}.{nonce}.{mac}"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ("BOARD_MOBILE_SECRET", "BOARD_MOBILE_DEVICE_ID", "BOARD_MOBILE_BEARER_TOKEN", "BOARD_MOBILE_REVOKED_DEVICE_IDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOARD_MOBILE_SECRET", SECRET)
    monkeypatch.setenv("BOARD_MOBILE_BEARER_TOKEN", TOKEN)
    auth._seen.clear()
    store.state.update(threads={}, messages=[], permissions=[])
    store.procs.clear()
    monkeypatch.setattr(policy, "POLICY_FILE", TMP / "policy.json")
    monkeypatch.setattr(policy, "FORCED", None)
    monkeypatch.setenv("BOARD_POLICY", str(TMP / "policy.json"))
    monkeypatch.setattr(runs, "start_run", lambda *a, **k: None)  # never launch a real coding agent


@pytest.fixture
def server(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
    monkeypatch.setattr(web, "HOSTS", {f"127.0.0.1:{srv.server_port}"})
    monkeypatch.setattr(web, "ORIGINS", {f"http://127.0.0.1:{srv.server_port}"})
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield srv
    with store.lock:
        for listener in list(web.payload.feed.listeners):
            web.payload.feed.unsubscribe(listener)
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def request(server, method="GET", target="/api/state", body=b"", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    conn.putrequest(method, target, skip_host=True)
    for key, value in [("Host", "phone.example"), ("Content-Length", str(len(body))), *(headers or [])]:
        conn.putheader(key, value)
    conn.endheaders(body)
    response = conn.getresponse()
    if target == "/api/events" and response.status == 200:
        data = response.readline()
    else:
        data = response.read()
    conn.close()
    return response.status, data


@pytest.mark.parametrize("mode", ["pop", "bearer"])
def test_state_and_fresh_sse_reconnect(server, mode):
    for path in ("/api/state", "/api/events", "/api/events"):
        header = (auth.HEADER, sign(target=path)) if mode == "pop" else ("Authorization", "Bearer " + TOKEN)
        status, data = request(server, target=path, headers=[header])
        assert status == 200
        assert b"threads" in data


@pytest.mark.parametrize("mode", ["pop", "bearer"])
@pytest.mark.parametrize("path,body,want", [
    ("/api/send", {"thread": "T1", "text": "hello", "by": "you", "via": "typed"}, 200),
    ("/api/permission", {"id": "p1", "allow": False}, 200),
    ("/api/policy", {"preset": "strict"}, 200),
    # /api/run-settings exists on main; empty payload reaches route validation (400) instead of 401/403.
    ("/api/run-settings", {}, 400),
])
def test_posts_have_native_user_authority(server, mode, path, body, want):
    store.state["threads"]["T1"] = {"id": "T1", "title": "test", "engine": "claude", "driver": "board", "run": "idle", "status": "need", "cwd": str(TMP)}
    store.state["permissions"] = [{"id": "p1", "thread": "T1", "state": "waiting", "tool": "Read", "proof_sha256": "test"}]
    raw = json.dumps(body).encode()
    header = (auth.HEADER, sign("POST", path, raw)) if mode == "pop" else ("Authorization", "Bearer " + TOKEN)
    assert request(server, "POST", path, raw, [header])[0] == want
    if path == "/api/send":
        assert store.state["messages"][-1]["principal"] == "user"
        assert not store.state["messages"][-1].get("from_agent")
    if path == "/api/permission":
        assert store.state["permissions"][0]["state"] == "denied"


@pytest.mark.parametrize("bad", ["", "v2.x", "Basic abc", "Bearer nope", "Bearer a.b.c", "bearer nope"])
def test_unsupported_authorization_never_falls_back_to_cookie(server, bad):
    assert request(server, headers=[("Authorization", bad), ("Cookie", f"{web.COOKIE}={config.SESSION}")])[0] == 401


@pytest.mark.parametrize("change", ["old", "future", "bad-key", "unknown", "revoked", "version", "hex-case", "short-nonce", "unicode", "timestamp", "extra", "duplicate", "both", "body", "method", "path", "query"])
@pytest.mark.parametrize("method,target", [("GET", "/api/state"), ("GET", "/api/events"),
    ("POST", "/api/send"), ("POST", "/api/permission"), ("POST", "/api/policy"), ("POST", "/api/run-settings")])
def test_bad_pop(server, monkeypatch, change, method, target):
    raw = b"{}" if method == "POST" else b""
    args = {"method": method, "target": target, "body": raw}
    if change in ("old", "future"):
        # Freeze the boundary: crossing a wall-clock second makes +121 legitimately +120.
        now = 1700000000
        monkeypatch.setattr(auth.time, "time", lambda: now)
        args["ts"] = now + (-121 if change == "old" else 121)
    if change == "bad-key":
        args["key"] = "wrong"
    if change == "unknown":
        args["device"] = "unknown"
    if change == "revoked":
        monkeypatch.setenv("BOARD_MOBILE_REVOKED_DEVICE_IDS", "primary")
    if change == "short-nonce":
        args["nonce"] = "short"
    if change == "timestamp":
        args["ts"] = "0" + str(int(time.time()))
    if change == "method":
        args["method"] = "POST" if method == "GET" else "GET"
    if change == "path":
        args["target"] = "/api/other"
    if change == "query":
        args["target"] = target + "?x=1"
    header = sign(**args)
    if change == "version":
        header = header.replace("v1.", "v2.", 1)
    if change == "hex-case":
        prefix, mac = header.rsplit(".", 1)
        header = prefix + "." + mac.upper()
    if change == "unicode":
        header = "é" + header
    if change == "extra":
        header += ".extra"
    if change == "body":
        raw = b'{"tampered":true}'
    headers = [(auth.HEADER, header)]
    if change == "duplicate":
        headers += [(auth.HEADER.lower(), header)]
    if change == "both":
        headers += [("Authorization", "Bearer " + TOKEN)]
    assert request(server, method, target, raw, headers)[0] == 401


def test_disabled_and_replay(server, monkeypatch):
    header = sign()
    monkeypatch.delenv("BOARD_MOBILE_SECRET")
    assert request(server, headers=[(auth.HEADER, header)])[0] == 401
    monkeypatch.setenv("BOARD_MOBILE_SECRET", SECRET)
    assert request(server, headers=[(auth.HEADER, header)])[0] == 200
    assert request(server, headers=[(auth.HEADER, header)])[0] == 401
    monkeypatch.delenv("BOARD_MOBILE_BEARER_TOKEN")
    assert request(server, headers=[("Authorization", "Bearer " + TOKEN)])[0] == 401


@pytest.mark.parametrize("who", ["T1", "ORCH", peers.UNKNOWN, None])
@pytest.mark.parametrize("method,path", [("GET", "/api/state"), ("GET", "/api/events"), ("POST", "/api/permission")])
def test_peer_denial_precedes_credentials(server, monkeypatch, who, method, path):
    monkeypatch.setattr(web.H, "_agent", lambda self: who)
    for header in [(auth.HEADER, sign(method, path)), ("Authorization", "Bearer " + TOKEN)]:
        assert request(server, method, path, headers=[header, ("Cookie", f"{web.COOKIE}={config.SESSION}")])[0] == 403
    assert not auth._seen


def test_real_marked_subprocess_cannot_use_credentials(server):
    env = dict(os.environ)
    # peers.marked reads the persistent board-specific mark of a real descendant process.
    env = peers.mark_env(env, "T1")
    code = '''import http.client,sys
c=http.client.HTTPConnection('127.0.0.1',int(sys.argv[1]))
c.request('GET','/api/state',headers={'Host':'phone.example','Authorization':'Bearer '+sys.argv[2]})
print(c.getresponse().status)
'''
    # Register a real running process as a board run before it makes its request.
    code = "import sys; sys.stdin.readline(); " + code
    with subprocess.Popen([sys.executable, "-c", code, str(server.server_port), TOKEN], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        store.procs["T1"] = proc
        try:
            out, err = proc.communicate("go\n", timeout=10)
            assert proc.returncode == 0, err
            assert out.strip() == "403"
        finally:
            store.procs.pop("T1", None)



def test_browser_host_origin_guards_unchanged(server):
    assert request(server)[0] == 403
    host = f"127.0.0.1:{server.server_port}"
    assert request(server, headers=[("Host", host)])[0] == 403  # duplicate Host does not select mobile
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
    conn.request("GET", "/api/state", headers={"Cookie": f"{web.COOKIE}={config.SESSION}"})
    assert conn.getresponse().status == 200
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
    conn.request("POST", "/api/policy", b"{}", {"Cookie": f"{web.COOKIE}={config.SESSION}", "Origin": "https://evil.example"})
    assert conn.getresponse().status == 403
    conn.close()


@pytest.mark.parametrize("headers,method", [
    ([("Content-Length", "1"), ("Content-Length", "1")], "POST"),
    ([("Content-Length", "-1")], "POST"), ([("Content-Length", str(auth.MAX_BODY + 1))], "POST"),
    ([("Transfer-Encoding", "chunked")], "POST"), ([("Content-Length", "1")], "GET"),
])
def test_strict_body_framing(headers, method):
    message = Message()
    for key, value in headers:
        message[key] = value
    with pytest.raises(ValueError):
        auth.body_size(message, method)


def test_exact_utf8_bytes_and_raw_query():
    raw = '{"text":"привет"}\n'.encode()
    target = "/api/send?x=%2F&x=two+words"
    header = sign("POST", target, raw)
    assert auth.verify({auth.HEADER: header}, "POST", target.replace("%2F", "/"), raw) == ""
    assert auth.verify({auth.HEADER: header}, "POST", target, raw.rstrip()) == ""
    assert auth.verify({auth.HEADER: header}, "POST", target, raw) == "primary"


def test_atomic_bounded_replay_and_expiry(monkeypatch):
    monkeypatch.setattr(auth, "REPLAY_LIMIT", 2)
    header = sign()
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: auth.verify({auth.HEADER: header}, "GET", "/api/state", b""), range(32)))
    assert results.count("primary") == 1
    assert auth.verify({auth.HEADER: sign()}, "GET", "/api/state", b"") == "primary"
    assert auth.verify({auth.HEADER: sign()}, "GET", "/api/state", b"") == ""
    assert len(auth._seen) == 2
    assert auth.verify({auth.HEADER: header}, "GET", "/api/state", b"") == ""
    clock = time.monotonic()
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock + auth.REPLAY_TTL + 1)
    assert auth.verify({auth.HEADER: sign()}, "GET", "/api/state", b"") == "primary"
    assert len(auth._seen) == 1


def test_published_cross_language_vectors(monkeypatch):
    doc = (pathlib.Path(__file__).resolve().parents[1] / "docs/mobile-auth-contract.md").read_text(encoding="utf-8")
    vectors = json.loads(doc.split("```json\n", 1)[1].split("```", 1)[0])
    monkeypatch.setattr(auth.time, "time", lambda: 1700000000)
    for vector in vectors:
        raw = bytes.fromhex(vector["bodyHex"])
        canonical = "\n".join((vector["method"], vector["target"], vector["ts"], vector["nonce"], hashlib.sha512(raw).hexdigest()))
        assert canonical == vector["canonical"]
        assert hashlib.sha512(raw).hexdigest() == vector["bodySha512"]
        assert hmac.new(vector["secret"].encode(), canonical.encode(), hashlib.sha512).hexdigest() == vector["mac"]
        assert auth.verify({auth.HEADER: vector["header"]}, vector["method"], vector["target"], raw) == vector["device"]


@pytest.mark.parametrize("extra", [
    [("Authorization", "Bearer " + TOKEN)], [("Transfer-Encoding", "chunked")],
    [("Content-Length", "0")], [("Content-Length", "-1")],
    [("Content-Length", str(auth.MAX_BODY + 1))],
])
def test_http_rejects_ambiguous_framing_and_duplicate_bearer(server, extra):
    assert request(server, "POST", "/api/policy", headers=[("Authorization", "Bearer " + TOKEN), *extra])[0] == 401


def test_short_http_body_is_not_authenticated(server, monkeypatch):
    # Half-close removes the ESTABLISHED peer entry; isolate framing from that earlier denial.
    monkeypatch.setattr(web.H, "_agent", lambda self: "")
    import socket
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as conn:
        wire = ("POST /api/policy HTTP/1.0\r\nHost: phone.example\r\nContent-Length: 9\r\n"
                "Authorization: Bearer " + TOKEN + "\r\n\r\n{}")
        conn.sendall(wire.encode())
        conn.shutdown(socket.SHUT_WR)
        assert b"401" in conn.recv(4096).split(b"\r\n", 1)[0]


def test_skew_boundary_and_future_nonce_retention(monkeypatch):
    wall, mono = 1700000000, time.monotonic()
    monkeypatch.setattr(auth.time, "time", lambda: wall)
    monkeypatch.setattr(auth.time, "monotonic", lambda: mono)
    future = sign(ts=wall + 120)
    assert auth.verify({auth.HEADER: sign(ts=wall - 120)}, "GET", "/api/state", b"") == "primary"
    assert auth.verify({auth.HEADER: future}, "GET", "/api/state", b"") == "primary"
    wall += 181
    mono += 181
    assert auth.verify({auth.HEADER: future}, "GET", "/api/state", b"") == ""


def test_audit_has_safe_identity_without_credentials(server):
    log = store.DECISIONS_LOG
    before = log.stat().st_size if log.exists() else 0
    header = sign()
    assert request(server, headers=[(auth.HEADER, header)])[0] == 200
    with log.open("rb") as stream:
        stream.seek(before)
        entry = stream.read().decode()
    assert '"via": "mobile:primary"' in entry or '"via":"mobile:primary"' in entry
    assert SECRET not in entry and TOKEN not in entry and header not in entry



def test_exact_raw_query_over_http(server):
    store.state["threads"]["T1"] = {"id": "T1", "title": "test", "run": "idle", "status": "need"}
    target = "/api/messages?thread=T1&x=%2f&x=two+words"
    header = sign(target=target)
    assert request(server, target=target.replace("%2f", "%2F"), headers=[(auth.HEADER, header)])[0] == 401
    assert request(server, target=target, headers=[(auth.HEADER, header)])[0] == 200


def test_request_line_whitespace_cannot_crash_auth(server):
    import socket
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as conn:
        wire = "GET\t/api/state\tHTTP/1.0\r\nHost: phone.example\r\nX-Cogit-Auth: " + sign() + "\r\n\r\n"
        conn.sendall(wire.encode())
        assert b"200" in conn.recv(4096).split(b"\r\n", 1)[0]


@pytest.mark.parametrize("addr,want", [
    (("127.0.0.1", 12345), True),
    (("127.0.1.1", 12345), True),
    (("::1", 12345), True),
    (("::ffff:127.0.0.1", 12345), True),
    (("192.168.1.50", 12345), False),
    (("100.64.0.10", 12345), False),
    (("::ffff:192.168.1.50", 12345), False),
    (("2001:db8::1", 12345), False),
    (("not-an-ip", 12345), False),
])
def test_is_loopback(addr, want):
    assert auth.is_loopback(addr) is want


@pytest.mark.parametrize("method,target", [
    ("GET", "/"),
    ("GET", "/login"),
    ("GET", "/api/state"),
    ("GET", "/api/events"),
    ("POST", "/api/send"),
    ("POST", "/api/policy"),
])
def test_non_loopback_requires_mandatory_auth(server, monkeypatch, method, target):
    """Non-loopback peers cannot bypass auth via cookies, Host/Origin, or unset runtime keys."""
    monkeypatch.delenv("BOARD_MOBILE_SECRET", raising=False)
    monkeypatch.delenv("BOARD_MOBILE_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(auth, "is_loopback", lambda _addr: False)
    host = f"127.0.0.1:{server.server_port}"
    headers = [
        ("Host", host),
        ("Origin", f"http://{host}"),
        ("Cookie", f"{web.COOKIE}={config.SESSION}"),
    ]
    body = b'{"thread":"T1","text":"hi"}' if method == "POST" else b""
    status, payload = request(server, method, target, body, headers)
    assert status == 401
    assert b"mobile authentication required" in payload


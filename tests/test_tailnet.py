"""The owner's devices through Tailscale Serve (board/tailnet.py), over real HTTP against a real board handler.

Who owns the client's socket is read from /proc, so these run on Linux. The proxy is played by a real process of
another user (root, through `sudo -n`, as on GitHub's Linux runners); where that is not possible the positive half
is skipped, and the half that matters most still runs: a process of the board's own user (what an agent run is)
can't pass for the proxy, whatever headers it sends."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-tailnet-test-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, policy, runs, store, tailnet, web
assert config.DATA == TMP

LINUX = sys.platform.startswith("linux")
HOST = "board-1.tail0000.ts.net"
OWNER = "owner@example.com"
DEVICE = "100.101.102.103"
pytestmark = pytest.mark.skipif(not LINUX, reason="the proxy's socket owner is read from /proc (Linux)")


def _as_root_ok() -> bool:
    if not LINUX or os.geteuid() == 0 or not shutil.which("sudo"):
        return False
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


AS_ROOT = _as_root_ok()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ("BOARD_MOBILE_SECRET", "BOARD_MOBILE_BEARER_TOKEN", "BOARD_TAILNET_PROXY_UID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOARD_TAILNET_HOST", HOST)
    monkeypatch.setenv("BOARD_TAILNET_USERS", f"someone-else@example.com, {OWNER.upper()}")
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


def served(login=OWNER, device=DEVICE, host=HOST, **more):
    """The headers Tailscale Serve puts on a request from the owner's device."""
    h = {"Host": host, "Tailscale-User-Login": login, "X-Forwarded-For": device, "X-Forwarded-Proto": "https"}
    h.update(more)
    return {k: v for k, v in h.items() if v is not None}


CLIENT = r'''
import http.client, json, sys
port, asks = int(sys.argv[1]), json.loads(sys.argv[2])
out = []
for method, path, headers, body in asks:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    data = body.encode()
    for k, v in [*headers.items(), ("Content-Length", str(len(data)))]:
        c.putheader(k, v)
    c.endheaders(data)
    r = c.getresponse()
    r.read()
    out.append([r.status, r.getheader("Set-Cookie") or ""])
    c.close()
print(json.dumps(out))
'''


def ask(server, asks, *, as_root=False):
    """Each (method, path, headers, body) from a real client process: the board's own user, or root (the proxy)."""
    cmd = [sys.executable, "-I", "-c", CLIENT, str(server.server_port), json.dumps(asks)]
    if as_root:
        cmd = ["sudo", "-n", *cmd]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_agent_of_board_user_cannot_pass_for_tailscale_serve(server):
    """An agent run of the board's own user sends exactly what Serve would: refused for the page, reads and writes."""
    cookie = f"{web.COOKIE}={config.SESSION}"
    got = ask(server, [
        ["GET", "/", served(), ""],
        ["GET", "/api/state", served(Cookie=cookie), ""],
        ["POST", "/api/policy", served(Cookie=cookie, Origin=f"https://{HOST}"), "{}"],
    ])
    assert [g[0] for g in got] == [403, 403, 403]
    assert all("board_session" not in g[1] for g in got)


@pytest.mark.skipif(not AS_ROOT, reason="needs a second user for the proxy (passwordless sudo)")
def test_owner_device_through_serve_gets_page_and_secure_cookie(server):
    first = ask(server, [["GET", "/", served(), ""]], as_root=True)[0]
    assert first[0] == 303
    assert f"{web.COOKIE}={config.SESSION}" in first[1] and "Secure" in first[1] and "HttpOnly" in first[1]
    cookie = f"{web.COOKIE}={config.SESSION}"
    got = ask(server, [
        ["GET", "/api/state", served(Cookie=cookie), ""],
        ["POST", "/api/policy", served(Cookie=cookie, Origin=f"https://{HOST}"), json.dumps({"rules": []})],
    ], as_root=True)
    assert got[0][0] == 200
    assert got[1][0] != 403, got


@pytest.mark.skipif(not AS_ROOT, reason="needs a second user for the proxy (passwordless sudo)")
@pytest.mark.parametrize("headers", [
    served(login="stranger@example.com"),               # a tailnet user who is not the owner
    served(login=None),                                  # a tagged device or a Funnel request: Serve names no user
    served(device="127.0.0.1"),                          # the server itself
    served(device="203.0.113.7"),                        # not a tailnet address
    served(device=None),                                 # no device named
    served(device=f"{DEVICE}, 100.64.0.1"),              # a forwarded chain, not one device
    served(host="evil.example"),                         # another name: a DNS-rebinding page
    served(host=f"127.0.0.1:{12345}"),
], ids=["stranger", "no-user", "self", "outside", "no-device", "chain", "other-host", "loopback-host"])
def test_proxy_requests_that_are_not_the_owner_device_stay_refused(server, headers):
    got = ask(server, [["GET", "/", headers, ""], ["GET", "/api/state", {**headers, "Cookie": f"{web.COOKIE}={config.SESSION}"}, ""]],
              as_root=True)
    assert [g[0] for g in got] == [403, 403]
    assert "board_session" not in got[0][1]


@pytest.mark.skipif(not AS_ROOT, reason="needs a second user for the proxy (passwordless sudo)")
def test_off_unless_both_host_and_users_are_set(server, monkeypatch):
    monkeypatch.delenv("BOARD_TAILNET_USERS")
    assert not tailnet.enabled()
    assert ask(server, [["GET", "/", served(), ""]], as_root=True)[0][0] == 403


def test_local_addresses_are_recognised():
    assert tailnet.is_local("127.0.0.1")
    assert not tailnet.is_local("203.0.113.7")
    assert tailnet.is_local("not an address")       # what can't be read counts as this machine's: refused

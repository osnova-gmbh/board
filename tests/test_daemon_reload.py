"""Zero-downtime board-server reload: systemd socket activation (board/daemons/reload.py), the inherited-socket Server
in board/app.py, and the blue-green proxy for Windows (board/daemons/win_proxy.py).

Real sockets, real HTTP servers and, for the sd_listen_fds protocol, a real child process that receives the listening
socket as fd 3. Nothing is mocked.
"""
from collections.abc import Callable, Iterator
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest

from board import app
from board.daemons import reload as daemon_reload
from board.daemons.win_proxy import BlueGreenProxy, control_server

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="systemd socket activation is Linux-only")


# -- helpers -----------------------------------------------------------------------------------------------------------

def backend_handler(name: str, slow_s: float = 0.0,
                    slow_started: threading.Event | None = None) -> type[BaseHTTPRequestHandler]:
    """/api/health answers the backend's name; /slow answers after slow_s with a 64 KiB body (setting slow_started
    when it begins); /stream sends chunks."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/slow":
                if slow_started is not None:
                    slow_started.set()
                time.sleep(slow_s)
                body = (name.encode() + b":") + b"x" * 65536
            elif self.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i in range(5):
                    chunk = f"data: {name}-{i}\n\n".encode()
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                    time.sleep(0.05)
                self.wfile.write(b"0\r\n\r\n")
                return
            elif self.path == "/api/health":
                body = name.encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


@contextlib.contextmanager
def backend(name: str, slow_s: float = 0.0, slow_started: threading.Event | None = None) -> Iterator[int]:
    srv = app.Server(("127.0.0.1", 0), backend_handler(name, slow_s, slow_started))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def get(port: int, path: str = "/api/health", timeout: float = 10.0) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


class Hammer:
    """Background client: a fresh connection per GET until stopped; records every status or error."""

    def __init__(self, port: int, path: str = "/api/health") -> None:
        self.port, self.path = port, path
        self.results: list[tuple[int, bytes]] = []
        self.errors: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.results.append(get(self.port, self.path))
            except (OSError, http.client.HTTPException) as exc:
                self.errors.append(f"{type(exc).__name__}: {exc}")

    def __enter__(self) -> "Hammer":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=15)


def until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


# -- sd_listen_fds protocol --------------------------------------------------------------------------------------------

@posix_only
def test_listen_fd_for_this_process_is_fd_three() -> None:
    env = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}
    assert daemon_reload.systemd_listen_fd(env) == daemon_reload.SD_LISTEN_FDS_START == 3
    assert daemon_reload.systemd_listen_fd({"LISTEN_PID": "4242", "LISTEN_FDS": "2"}, pid=4242) == 3


def test_listen_fd_meant_for_another_process_or_empty_is_ignored() -> None:
    assert daemon_reload.systemd_listen_fd({"LISTEN_PID": str(os.getpid() + 1), "LISTEN_FDS": "1"}) is None
    assert daemon_reload.systemd_listen_fd({"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "0"}) is None
    assert daemon_reload.systemd_listen_fd({"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "x"}) is None
    assert daemon_reload.systemd_listen_fd({}) is None


def test_listen_env_is_stripped_from_the_process_so_children_never_inherit_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "1")
    monkeypatch.setenv("LISTEN_FDNAMES", "board")
    found = daemon_reload.systemd_listen_fd()
    assert found == (None if sys.platform == "win32" else 3)
    assert not {"LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"} & set(os.environ)
    child = subprocess.run([sys.executable, "-I", "-c", "import os; print(sorted(k for k in os.environ if k.startswith('LISTEN_')))"],
                           capture_output=True, text=True, timeout=30, check=True)
    assert child.stdout.strip() == "[]"


def test_explicit_env_mapping_is_never_modified() -> None:
    env = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}
    daemon_reload.systemd_listen_fd(env)
    assert env == {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}


def test_reload_grace_seconds_defaults_and_clamps() -> None:
    assert daemon_reload.reload_grace_seconds({}) == 5.0
    assert daemon_reload.reload_grace_seconds({"BOARD_RELOAD_DRAIN_S": "2.5"}) == 2.5
    assert daemon_reload.reload_grace_seconds({"BOARD_RELOAD_DRAIN_S": "-3"}) == 0.0
    assert daemon_reload.reload_grace_seconds({"BOARD_RELOAD_DRAIN_S": "soon"}) == 5.0


def test_drain_tracker_waits_for_in_flight_and_returns_at_once_when_idle() -> None:
    tracker = daemon_reload.RequestDrainTracker()
    started = time.monotonic()
    assert tracker.wait_drained(5.0) is True
    assert time.monotonic() - started < 0.5
    tracker.enter()
    tracker.enter()
    tracker.begin_drain()
    assert tracker.draining and tracker.in_flight() == 2
    assert tracker.wait_drained(0.1) is False
    threading.Timer(0.2, tracker.exit).start()
    threading.Timer(0.3, tracker.exit).start()
    assert tracker.wait_drained(5.0) is True
    assert tracker.in_flight() == 0


CHILD = r"""
import http.client, json, os, sys, threading
sys.path.insert(0, sys.argv[1])
from http.server import BaseHTTPRequestHandler
from board.daemons import reload as daemon_reload
from board.app import Server
fd = daemon_reload.systemd_listen_fd()
sock = daemon_reload.adopt_listen_socket(fd)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        body = json.dumps({"pid": os.getpid()}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

srv = Server(("127.0.0.1", 1), H, inherited_socket=sock)
print(json.dumps({"fd": fd, "inheritable": os.get_inheritable(fd), "port": srv.server_address[1],
                  "env": sorted(k for k in os.environ if k.startswith("LISTEN_"))}), flush=True)
srv.serve_forever()
"""


@posix_only
def test_socket_activated_child_serves_the_socket_systemd_passed_as_fd_three(tmp_path: Path) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    env = {**os.environ, "BOARD_DATA": str(tmp_path / "data"), "BOARD_DOTENV": "0", "LISTEN_FDS": "1",
           "LISTEN_FDNAMES": "board"}
    # The socket goes on fd 3 and sh sets LISTEN_PID to its own pid, which exec keeps: what systemd does.
    cmd = ["sh", "-c", 'LISTEN_PID=$$ exec "$0" -I "$1" "$2"', sys.executable, str(script), str(ROOT)]
    fd = listener.fileno()
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True, pass_fds=(3,),
                            preexec_fn=lambda: os.dup2(fd, 3))
    try:
        assert proc.stdout is not None
        info = json.loads(proc.stdout.readline())
        assert info == {"fd": 3, "inheritable": False, "port": port, "env": []}
        status, body = get(port, "/")
        assert status == 200 and json.loads(body)["pid"] == proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        listener.close()


# -- inherited socket handoff ------------------------------------------------------------------------------------------

@posix_only
def test_inherited_socket_handoff_refuses_no_connection_and_drains_the_old_server() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]

    old_slow = threading.Event()

    def serve(name: str, slow_s: float) -> tuple[app.Server, threading.Thread]:
        sock = daemon_reload.adopt_listen_socket(os.dup(listener.fileno()))
        handler = backend_handler(name, slow_s, old_slow if name == "old" else None)
        srv = app.Server(("127.0.0.1", port), handler, inherited_socket=sock)
        assert srv._inherited_socket and srv.server_address[1] == port
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t

    old, old_thread = serve("old", 1.0)
    slow: dict[str, object] = {}
    try:
        with Hammer(port) as hammer:
            until(lambda: len(hammer.results) >= 20)
            slow_thread = threading.Thread(target=lambda: slow.update(r=get(port, "/slow")), daemon=True)
            # the slow request must land on the old server: it is the only one accepting yet
            slow_thread.start()
            assert old_slow.wait(10)
            new, _new_thread = serve("new", 0.0)
            old.shutdown()                      # stop accepting; the kernel queue keeps feeding the new server
            started = time.monotonic()
            assert old.drain_in_flight(5.0) is True
            assert time.monotonic() - started < 3.0
            old.server_close()
            slow_thread.join(timeout=10)
            before = len(hammer.results)
            until(lambda: len(hammer.results) >= before + 20)
        assert hammer.errors == []
        assert all(status == 200 for status, _ in hammer.results)
        assert {body for _, body in hammer.results[-10:]} == {b"new"}
        status, body = slow["r"]  # type: ignore[misc]
        assert status == 200 and body == b"old:" + b"x" * 65536
        new.shutdown()
        new.server_close()
    finally:
        listener.close()
        old_thread.join(timeout=5)


# -- default single-process mode is unchanged --------------------------------------------------------------------------

def test_default_claim_binds_the_port_itself_and_release_never_waits(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES", "BOARD_SPLIT_DAEMONS"):
        monkeypatch.delenv(key, raising=False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    srv, lock = app.claim(port, tmp_path, 1)
    try:
        assert srv._inherited_socket is False
        assert srv.server_address == ("127.0.0.1", port)
        assert srv.allow_reuse_address is (sys.platform != "win32")
        assert not app._drains_on_release(srv)
        other = tmp_path / "other"
        other.mkdir()
        with pytest.raises(SystemExit):        # a second board on the same port still stops at once
            app.claim(port, other, 1)
    finally:
        srv.server_close()
        lock.close()

    srv = app.Server(("127.0.0.1", 0), backend_handler("single", slow_s=3.0))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    slow = threading.Thread(target=lambda: get(srv.server_address[1], "/slow"), daemon=True)
    slow.start()
    until(lambda: srv._drain.in_flight() == 1)
    srv.shutdown()
    started = time.monotonic()
    app._close_and_drain(srv)                  # single-process mode: closes at once, as before
    assert time.monotonic() - started < 0.5


def test_split_mode_release_waits_for_in_flight_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARD_SPLIT_DAEMONS", "1")
    monkeypatch.setenv("BOARD_RELOAD_DRAIN_S", "5")
    srv = app.Server(("127.0.0.1", 0), backend_handler("split", slow_s=0.6))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    result: dict[str, tuple[int, bytes]] = {}
    slow = threading.Thread(target=lambda: result.update(r=get(srv.server_address[1], "/slow")), daemon=True)
    started = time.monotonic()
    slow.start()
    until(lambda: srv._drain.in_flight() == 1)
    srv.shutdown()
    app._close_and_drain(srv)
    assert srv._drain.in_flight() == 0         # returned only once the slow answer was written
    assert 0.6 <= time.monotonic() - started < 4.0
    slow.join(timeout=5)
    assert result["r"][0] == 200
    idle = app.Server(("127.0.0.1", 0), backend_handler("idle"))
    started = time.monotonic()
    app._close_and_drain(idle)                 # idle: never delays shutdown
    assert time.monotonic() - started < 0.2


# -- blue-green proxy --------------------------------------------------------------------------------------------------

def test_blue_green_swap_keeps_every_request_and_drains_the_old_backend() -> None:
    a_slow = threading.Event()
    with backend("A", slow_s=1.5, slow_started=a_slow) as port_a, backend("B") as port_b:
        proxy = BlueGreenProxy(0, port_a).start()
        try:
            assert get(proxy.port) == (200, b"A")
            slow: dict[str, tuple[int, bytes]] = {}
            with Hammer(proxy.port) as hammer:
                until(lambda: len(hammer.results) >= 20)
                slow_thread = threading.Thread(target=lambda: slow.update(r=get(proxy.port, "/slow")), daemon=True)
                slow_thread.start()
                assert a_slow.wait(10)
                result = proxy.swap_backend(port_b, drain_timeout_s=10.0)
                assert result.ok and result.drained
                assert (result.old_port, result.new_port) == (port_a, port_b)
                assert proxy.connections(port_a) == 0
                assert slow["r"] == (200, b"A:" + b"x" * 65536)
                before = len(hammer.results)
                until(lambda: len(hammer.results) >= before + 20)
            assert hammer.errors == []
            assert all(status == 200 for status, _ in hammer.results)
            assert {body for _, body in hammer.results[-10:]} == {b"B"}
            assert get(proxy.port) == (200, b"B")

            # keep-alive and chunked SSE pass through unchanged
            conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
            for _ in range(3):
                conn.request("GET", "/api/health")
                resp = conn.getresponse()
                assert (resp.status, resp.read()) == (200, b"B")
            conn.request("GET", "/stream")
            resp = conn.getresponse()
            assert resp.status == 200 and resp.read().count(b"data: B-") == 5
            conn.close()

            # a dead port fails closed: B stays active and keeps answering
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                dead = probe.getsockname()[1]
            failed = proxy.swap_backend(dead, health_timeout_s=0.5)
            assert not failed.ok and failed.error
            assert proxy.backend_port == port_b
            assert get(proxy.port) == (200, b"B")
        finally:
            proxy.stop()


def test_blue_green_control_endpoint_swaps_and_refuses_unhealthy_backends() -> None:
    with backend("A") as port_a, backend("B") as port_b:
        proxy = BlueGreenProxy(0, port_a).start()
        control = control_server(proxy, 0)
        threading.Thread(target=control.serve_forever, daemon=True).start()
        cport = control.server_address[1]

        def call(method: str, path: str, body: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
            conn = http.client.HTTPConnection("127.0.0.1", cport, timeout=20)
            try:
                raw = json.dumps(body).encode() if body is not None else None
                conn.request(method, path, body=raw, headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        try:
            status, health = call("GET", "/health")
            assert status == 200 and health["backend_port"] == port_a and health["port"] == proxy.port
            status, swapped = call("POST", "/swap", {"port": port_b, "health_path": "/api/health"})
            assert status == 200 and swapped["ok"] and swapped["new_port"] == port_b
            assert get(proxy.port) == (200, b"B")
            status, refused = call("POST", "/swap", {"port": port_a, "health_path": "/missing",
                                                     "health_timeout_s": 0.3})
            assert status == 409 and refused["ok"] is False
            assert proxy.backend_port == port_b
            assert call("POST", "/swap", {"nope": 1})[0] == 400
        finally:
            control.shutdown()
            control.server_close()
            proxy.stop()


def test_blue_green_proxy_cli_forwards_to_its_backend() -> None:
    with backend("cli") as bport:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        proc = subprocess.Popen([sys.executable, "-I", "-m", "board.daemons.win_proxy", "--port", str(port),
                                 "--backend-port", str(bport)], cwd=str(ROOT), stdout=subprocess.PIPE, text=True)
        try:
            assert proc.stdout is not None
            assert f"127.0.0.1:{port} -> 127.0.0.1:{bport}" in proc.stdout.readline()
            assert get(port) == (200, b"cli")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


# -- systemd unit templates --------------------------------------------------------------------------------------------

def unit(name: str) -> dict[str, list[str]]:
    lines = (ROOT / "deploy" / "linux" / "daemons" / name).read_text(encoding="utf-8").splitlines()
    found: dict[str, list[str]] = {}
    for line in lines:
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            found.setdefault(key, []).append(value)
    return found


def test_board_server_socket_unit() -> None:
    u = unit("board-server.socket")
    assert u["ListenStream"] == ["127.0.0.1:7820"]
    assert u["Backlog"] == ["128"] and u["Accept"] == ["no"]
    assert u["Service"] == ["board-server.service"] and u["WantedBy"] == ["sockets.target"]


def test_board_server_service_unit() -> None:
    u = unit("board-server.service")
    assert u["Requires"] == ["board-server.socket"]
    assert u["After"] == ["board-server.socket network-online.target tailscaled.service"]
    assert u["User"] == ["board"] and u["Group"] == ["board"]
    assert u["WorkingDirectory"] == ["@BOARD_HOME@/board"]
    assert u["EnvironmentFile"] == ["-/etc/board/board.env"]
    assert set(u["Environment"]) == {"BOARD_DATA=@BOARD_HOME@/board-data", "BOARD_PORT=7820",
                                     "BOARD_NO_BROWSER=1", "BOARD_SPLIT_DAEMONS=1"}
    assert u["ExecStart"] == ["@BOARD_HOME@/board/.venv/bin/python -I server.py"]
    assert u["KillMode"] == ["process"] and u["Restart"] == ["always"]
    assert u["RestartSec"] == ["1"] and u["TimeoutStopSec"] == ["30"] and u["NotifyAccess"] == ["main"]

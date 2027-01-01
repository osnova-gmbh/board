"""Blue-green local proxy for a zero-downtime board-server reload where systemd socket activation is missing (Windows).

The proxy holds the board's canonical loopback port and forwards raw TCP to the active backend board-server on
another loopback port. It reads no HTTP, so keep-alive, chunked bodies and server-sent events pass unchanged. A
reload starts the new server on a free port and calls swap_backend: the proxy waits for the new backend's health
check, sends new connections there, and waits (bounded) for the connections still open on the old backend. A
new backend that never turns healthy leaves the old one active.

    python -I -m board.daemons.win_proxy --port 7820 --backend-port 7830 [--control-port 7829]

The optional control endpoint (loopback only) answers GET /health and POST /swap {"port": N, "health_path": "..."}.
Pure stdlib; runs on Linux too, which is where its tests run besides Windows.
"""
import argparse
from dataclasses import asdict, dataclass
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import selectors
import socket
import sys
import threading
import time

HOST = "127.0.0.1"
CHUNK = 65536


@dataclass(frozen=True)
class SwapResult:
    ok: bool
    old_port: int
    new_port: int
    drained: bool
    error: str = ""


def probe_health(port: int, path: str = "/api/health", timeout_s: float = 10.0) -> bool:
    """True once GET http://127.0.0.1:<port><path> answers 200 within timeout_s."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        conn = http.client.HTTPConnection(HOST, port, timeout=min(2.0, max(0.2, timeout_s)))
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            resp = conn.getresponse()
            resp.read()
            if resp.status == 200:
                return True
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _listener(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((HOST, port))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(False)
    sock.settimeout(0.5)     # accept wakes up to notice stop()
    return sock


class BlueGreenProxy:
    """Forwards 127.0.0.1:<port> to 127.0.0.1:<active backend>. port=0 picks a free port (see .port)."""

    def __init__(self, port: int, backend_port: int) -> None:
        self._sock = _listener(port)
        self.port: int = self._sock.getsockname()[1]
        self._lock = threading.Condition()
        self._active = backend_port
        self._open: dict[int, int] = {}
        self._swap_lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def backend_port(self) -> int:
        with self._lock:
            return self._active

    def connections(self, backend_port: int | None = None) -> int:
        with self._lock:
            if backend_port is None:
                return sum(self._open.values())
            return self._open.get(backend_port, 0)

    def start(self) -> "BlueGreenProxy":
        self._thread = threading.Thread(target=self.serve_forever, daemon=True, name=f"bg-proxy-{self.port}")
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        while not self._stopped.is_set():
            try:
                client, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._stopped.is_set():
                    return
                time.sleep(0.01)
                continue
            with self._lock:
                backend = self._active
                self._open[backend] = self._open.get(backend, 0) + 1
            threading.Thread(target=self._serve_client, args=(client, backend), daemon=True,
                             name=f"bg-proxy-conn-{backend}").start()

    def stop(self) -> None:
        self._stopped.set()
        try:
            self._sock.close()
        except OSError:
            pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    def _release(self, backend: int) -> None:
        with self._lock:
            left = self._open.get(backend, 0) - 1
            if left > 0:
                self._open[backend] = left
            else:
                self._open.pop(backend, None)
            self._lock.notify_all()

    def _serve_client(self, client: socket.socket, backend: int) -> None:
        upstream: socket.socket | None = None
        try:
            try:
                upstream = socket.create_connection((HOST, backend), timeout=10)
            except OSError:
                return
            upstream.settimeout(None)
            client.settimeout(None)
            for s in (client, upstream):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            _pump(client, upstream)
        finally:
            for end in (client, upstream):
                if end is not None:
                    try:
                        end.close()
                    except OSError:
                        pass
            self._release(backend)

    def swap_backend(self, new_port: int, *, health_path: str = "/api/health", health_timeout_s: float = 10.0,
                     drain_timeout_s: float = 10.0) -> SwapResult:
        """Send new connections to new_port once it answers health_path with 200, then wait up to drain_timeout_s
        for the old backend's open connections. An unhealthy new_port changes nothing (ok=False)."""
        with self._swap_lock:
            old = self.backend_port
            if new_port == old:
                return SwapResult(ok=True, old_port=old, new_port=new_port, drained=True)
            if not probe_health(new_port, health_path, health_timeout_s):
                return SwapResult(ok=False, old_port=old, new_port=new_port, drained=False,
                                  error=f"backend {new_port} did not answer {health_path} with 200")
            with self._lock:
                self._active = new_port
                drained = self._lock.wait_for(lambda: self._open.get(old, 0) == 0,
                                              timeout=max(0.0, drain_timeout_s))
            return SwapResult(ok=True, old_port=old, new_port=new_port, drained=bool(drained))


def _pump(a: socket.socket, b: socket.socket) -> None:
    """Copy bytes both ways until both directions have ended. A half-close is passed on as shutdown(SHUT_WR)."""
    peer = {a: b, b: a}
    sel = selectors.DefaultSelector()
    try:
        sel.register(a, selectors.EVENT_READ)
        sel.register(b, selectors.EVENT_READ)
        open_sides = 2
        while open_sides:
            for key, _ev in sel.select(timeout=1.0):
                src: socket.socket = key.fileobj  # type: ignore[assignment]
                dst = peer[src]
                try:
                    data = src.recv(CHUNK)
                except OSError:
                    return
                if data:
                    try:
                        dst.sendall(data)
                    except OSError:
                        return
                    continue
                sel.unregister(src)
                open_sides -= 1
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
    finally:
        sel.close()


def control_server(proxy: BlueGreenProxy, port: int) -> ThreadingHTTPServer:
    """Loopback control endpoint: GET /health, POST /swap {"port": N, "health_path": "/api/health"}."""

    class Control(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _send(self, code: int, body: dict[str, object]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path != "/health":
                self._send(404, {"error": "not found"})
                return
            self._send(200, {"ok": True, "port": proxy.port, "backend_port": proxy.backend_port,
                             "connections": proxy.connections()})

        def do_POST(self) -> None:
            if self.path != "/swap":
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                new_port = int(body["port"])
                health_path = str(body.get("health_path") or "/api/health")
                if not 0 < new_port < 65536 or not health_path.startswith("/"):
                    raise ValueError("bad port or health_path")
            except (ValueError, KeyError, TypeError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            result = proxy.swap_backend(new_port, health_path=health_path,
                                        health_timeout_s=float(body.get("health_timeout_s", 10.0)),
                                        drain_timeout_s=float(body.get("drain_timeout_s", 10.0)))
            self._send(200 if result.ok else 409, asdict(result))

    class ControlServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = sys.platform != "win32"

        def server_bind(self) -> None:
            if sys.platform == "win32":
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    return ControlServer((HOST, port), Control)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="board.daemons.win_proxy", description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=7820)
    parser.add_argument("--backend-port", type=int, required=True)
    parser.add_argument("--control-port", type=int, default=0, help="0: no control endpoint")
    args = parser.parse_args(argv)
    proxy = BlueGreenProxy(args.port, args.backend_port).start()
    control: ThreadingHTTPServer | None = None
    if args.control_port:
        control = control_server(proxy, args.control_port)
        threading.Thread(target=control.serve_forever, daemon=True, name="bg-proxy-control").start()
    print(f"board proxy: {HOST}:{proxy.port} -> {HOST}:{proxy.backend_port}"
          + (f", control {HOST}:{args.control_port}" if control else ""), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        if control is not None:
            control.shutdown()
            control.server_close()
        proxy.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

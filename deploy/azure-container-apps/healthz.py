"""Health endpoint for the Container Apps probes: GET /healthz answers 200 only while the board answers /api/health.

In tailscale mode the board listens on 127.0.0.1 only, so the platform's probes cannot call it; this runs in a second
container of the same replica (same network) and asks the board on its behalf. Standard library only; one thread per request.
Environment: HEALTH_PORT (default 8081), BOARD_HEALTH_URL (default http://127.0.0.1:7820/api/health).
"""
import http.client
import os
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TARGET = urllib.parse.urlsplit(os.environ.get("BOARD_HEALTH_URL", "http://127.0.0.1:7820/api/health"))
# The board accepts a local caller only with its own loopback name and port as Host, so it follows BOARD_HEALTH_URL.
HOST = TARGET.netloc or "127.0.0.1:7820"


def board_is_up() -> bool:
    conn = http.client.HTTPConnection(TARGET.hostname or "127.0.0.1", TARGET.port or 80, timeout=3)
    try:
        conn.request("GET", TARGET.path or "/", headers={"Host": HOST})
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] != "/healthz":
            code, body = 404, b"not found"
        elif board_is_up():
            code, body = 200, b"ok"
        else:
            code, body = 503, b"board unavailable"
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("HEALTH_PORT", "8081"))), Handler).serve_forever()  # noqa: S104 (probes come from the platform)

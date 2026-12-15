"""Run generated UI fixtures over loopback, including on hosts without file URL support."""
import contextlib
import pathlib
import queue
import secrets
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CSS = pathlib.Path(__file__).resolve().parents[1] / "static" / "board.css"
# Each fixture writes its measurement into the top document's title when ready.
REPORT = """<script>
const reportTimer = setInterval(() => {
  if (!/^(?:[RF]?\\{|W[0-9]|ERR |E[A-Z])/.test(document.title)) return;
  clearInterval(reportTimer);
  const request = new XMLHttpRequest();
  request.open("POST", "result");
  request.send(document.documentElement.outerHTML);
}, 25);
</script>"""


@contextlib.contextmanager
def serve(page, *, report=False):
    prefix = "/" + secrets.token_hex(16) + "/"
    result = queue.Queue()
    pages = {page.name: page.read_text(encoding="utf-8")}
    if page.name.startswith("frame-"):
        child = page.with_name("page.html")
        pages[page.name] = pages[page.name].replace(child.as_uri(), child.name)
        pages[child.name] = child.read_text(encoding="utf-8")
    if report:
        pages[page.name] += REPORT

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.removeprefix(prefix)
            if not self.path.startswith(prefix) or name not in (*pages, "board.css"):
                return self.send_error(404)
            css = name == "board.css"
            body = CSS.read_bytes() if css else pages[name].replace(CSS.as_uri(), "board.css").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/css" if css else "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != prefix + "result":
                return self.send_error(404)
            result.put(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{prefix}{page.name}", result
        finally:
            server.shutdown()


def render(page, args):
    with serve(page, report=True) as (url, result):
        with subprocess.Popen([*args, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as browser:
            try:
                html = result.get(timeout=30)
                return subprocess.CompletedProcess(args, 0, html, "")
            finally:
                browser.terminate()

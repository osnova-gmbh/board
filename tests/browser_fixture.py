"""Run generated UI fixtures over loopback, including on hosts without file URL support."""
import contextlib
import base64
import hashlib
import json
import os
import pathlib
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection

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
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{prefix}{page.name}", result
        finally:
            server.shutdown()


class _WindowsBrowserJob:
    """Contain only this launch, before Chrome can start any profile-owning children."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "QueryInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "IsProcessInJob": ([wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p], wintypes.BOOL),
            "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
            "CreateFileW": ([wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE], wintypes.HANDLE),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.api, name)
            fn.argtypes, fn.restype = args, result

        class Basic(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD),
                        ("minimum", ctypes.c_size_t), ("maximum", ctypes.c_size_t),
                        ("processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

        self.handle = self.api.CreateJobObjectW(None, None)
        self.check(self.handle)
        try:
            limits = Extended()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no child breakaway.
            self.check(self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        except BaseException:
            self.close()
            raise

    def check(self, result):
        if not result:
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        return result

    def start(self, browser):
        self.check(self.api.AssignProcessToJobObject(self.handle, int(browser._handle)))
        # Popen closes the primary thread handle, so resume through the retained process handle.
        resume = self.ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes, resume.restype = [self.ctypes.c_void_p], self.ctypes.c_long
        status = resume(int(browser._handle))
        if status:
            raise OSError(f"NtResumeProcess failed: {status:#x}")

    def process_handles(self):
        """Retain waitable handles, checking job membership against PID reuse."""
        from ctypes import wintypes

        ctypes = self.ctypes
        # Chromium uses a small tree; refuse an unexpectedly large fixture rather than truncate it.
        class Pids(ctypes.Structure):
            _fields_ = (("assigned", wintypes.DWORD), ("count", wintypes.DWORD), ("pids", ctypes.c_size_t * 1024))

        pids = Pids()
        self.check(self.api.QueryInformationJobObject(self.handle, 3, ctypes.byref(pids), ctypes.sizeof(pids), None))
        handles = []
        try:
            for pid in pids.pids[:pids.count]:
                handle = self.api.OpenProcess(0x100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
                if not handle and ctypes.get_last_error() == 87:  # exited before OpenProcess
                    continue
                self.check(handle)
                handles.append(handle)
                inside = wintypes.BOOL()
                self.check(self.api.IsProcessInJob(handle, self.handle, ctypes.byref(inside)))
                if not inside.value:
                    self.api.CloseHandle(handles.pop())
            return handles
        except BaseException:
            for handle in handles:
                self.api.CloseHandle(handle)
            raise

    def stop(self, profile, *, browser, timeout=45.0):
        handles = self.process_handles()
        shutdown_errors = []
        try:
            if handles and browser.poll() is None:
                grace_deadline = time.monotonic() + timeout
                try:
                    _request_browser_close(profile)
                except Exception as error:
                    shutdown_errors.append(error)
                try:
                    browser.wait(timeout=max(0, grace_deadline - time.monotonic()))
                except Exception as error:
                    shutdown_errors.append(error)
            deadline = time.monotonic() + timeout
            self.check(self.api.TerminateJobObject(self.handle, 1))
            for handle in handles:
                result = self.api.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000)))
                if result == 0xFFFFFFFF:
                    self.check(False)
                if result != 0:
                    raise TimeoutError(f"fixture browser process did not exit within {timeout}s: {profile}")
            # Job accounting alone is not a file-handle completion barrier. A child born
            # between the snapshot and termination must also finish releasing profile I/O.
            while True:
                accounting = (self.ctypes.c_byte * 48)()
                self.check(self.api.QueryInformationJobObject(self.handle, 1, accounting, 48, None))
                empty = int.from_bytes(bytes(accounting[40:44]), "little") == 0
                if empty and self.profile_released(profile, deadline=deadline):
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"fixture browser still owns processes or profile files: {profile}")
                time.sleep(0.025)
        except Exception as cleanup:
            if shutdown_errors:
                cleanup.add_note("Normal shutdown attempt: " + "; ".join(f"{type(e).__name__}: {e}" for e in shutdown_errors))
            raise
        finally:
            for handle in handles:
                self.api.CloseHandle(handle)

    def profile_released(self, profile, *, deadline=None):
        for path in profile.rglob("*"):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"fixture profile release check exceeded its deadline: {profile}")
            if not path.is_file():
                continue
            handle = self.api.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
            if handle == self.ctypes.c_void_p(-1).value:
                error = self.ctypes.get_last_error()
                if error in (32, 33):  # sharing/lock violation: drain outstanding profile I/O within the deadline.
                    return False
                if error == 2:  # a terminating child removed a transient file
                    continue
                raise self.ctypes.WinError(error)
            self.check(self.api.CloseHandle(handle))
        return True

    def close(self):
        self.check(self.api.CloseHandle(self.handle))


def _request_browser_close(profile):
    """Use only this new profile's loopback endpoint to let Chromium flush and close its databases."""
    port, target = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
    port = int(port)
    if not 0 < port < 65536 or not target.startswith("/devtools/browser/"):
        raise ValueError("invalid fixture browser endpoint")
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii"),
                                          usedforsecurity=False).digest()).decode("ascii")
    deadline = time.monotonic() + 5
    with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        connection.request("GET", target, headers={"Upgrade": "websocket", "Connection": "Upgrade",
                           "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"})
        response = connection.getresponse()
        if response.status != 101 or response.getheader("Sec-WebSocket-Accept") != accept:
            raise OSError("fixture browser rejected shutdown handshake")
        sock = connection.sock
        if sock is None:
            raise OSError("fixture browser shutdown socket closed")
        message = b'{"id":1,"method":"Browser.close"}'
        mask = secrets.token_bytes(4)
        sock.sendall(bytes((0x81, 0x80 | len(message))) + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(message)))

        def receive(length):
            data = b""
            while len(data) < length:
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                part = sock.recv(length - len(data))
                if not part or time.monotonic() >= deadline:
                    raise OSError("fixture browser did not acknowledge shutdown")
                data += part
            return data

        # A single bounded, unmasked text reply: no subscriptions or general-purpose CDP transport.
        opcode, length = receive(2)
        if opcode != 0x81 or length > 125:
            raise OSError("unexpected fixture browser shutdown frame")
        reply = json.loads(receive(length))
        if not isinstance(reply, dict) or reply.get("id") != 1 or "result" not in reply:
            raise OSError("fixture browser rejected shutdown command")


@contextlib.contextmanager
def _browser(launch_args, profile):
    job = _WindowsBrowserJob() if os.name == "nt" else None
    browser = None
    try:
        if job:
            launch_args = [*launch_args, "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0"]
        if pathlib.Path(str(launch_args[0])).name.lower() == "msedge.exe":
            # Edge 159 starts the real browser again outside a Windows compatibility layer and exits 0 at once: the
            # fixture would follow a launcher that already ended while the browser escapes its job. Edge's own flag for
            # that second start keeps it in this one process.
            launch_args = [*launch_args, "--edge-skip-compat-layer-relaunch"]
        browser = subprocess.Popen(launch_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=job is None, creationflags=0x4 if job else 0)  # CREATE_SUSPENDED: assign before children exist.
        if job:
            job.start(browser)
        yield browser
    finally:
        primary = sys.exception()
        failures = []
        try:
            if job and browser:
                job.stop(profile, browser=browser)
        except Exception as cleanup:
            failures.append(cleanup)
        finally:
            if job:
                try:
                    job.close()
                except Exception as cleanup:
                    failures.append(cleanup)
        try:
            if browser and job is None:
                # The renderer may exit while its children still write to the profile.
                try:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(browser.pid, signal.SIGTERM)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        browser.wait(timeout=5)
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(browser.pid, signal.SIGKILL)
                    browser.wait(timeout=5)
            elif browser and browser.poll() is None:
                browser.terminate()
                try:
                    browser.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    browser.kill()
                    browser.wait(timeout=5)
        except Exception as cleanup:
            failures.append(cleanup)
        finally:
            if job and browser and browser.returncode is not None:
                try:
                    browser._handle.Close()  # a retained failure traceback must not retain the launch handle
                except Exception as cleanup:
                    failures.append(cleanup)
        if failures:
            if primary:
                failures.insert(0, primary)
            raise BaseExceptionGroup("fixture browser cleanup failed", failures) from None


def _profile(page, launch_args):
    if os.name != "nt":
        return None
    profiles = [arg.split("=", 1)[1] for arg in launch_args if arg.startswith("--user-data-dir=")]
    if len(profiles) != 1:
        raise ValueError("fixture browser requires one explicit temporary --user-data-dir")
    profile = pathlib.Path(profiles[0]).resolve()
    if not profile.is_relative_to(page.parent.resolve()) or profile == page.parent.resolve():
        raise ValueError("fixture browser profile must be inside the fixture directory")
    return profile


def _render_once(page, launch_args, timeout=45.0):
    profile = _profile(page, launch_args)
    with serve(page, report=True) as (url, result):
        with _browser([*launch_args, url], profile) as browser:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                try:
                    html = result.get(timeout=min(0.5, remaining))
                    return subprocess.CompletedProcess(launch_args, 0, html, "")
                except queue.Empty:
                    if browser.poll() is not None:
                        try:
                            html = result.get_nowait()
                            return subprocess.CompletedProcess(launch_args, 0, html, "")
                        except queue.Empty:
                            raise


def render(page, args, *, timeout=45.0):
    launch_args = list(args)
    profile = _profile(page, launch_args)
    if profile is not None and profile.exists():
        raise ValueError("fixture browser requires a new temporary profile")
    if os.name != "nt" and "--disable-dev-shm-usage" not in launch_args:
        launch_args.insert(1, "--disable-dev-shm-usage")
    for attempt in range(2):
        try:
            return _render_once(page, launch_args, timeout=timeout)
        except queue.Empty:
            if attempt == 1:
                raise
    raise queue.Empty

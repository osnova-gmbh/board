"""The container image's startup contract: the real server process with the environment the Dockerfile sets (bind host,
data folder, settings and authority inside the volume), its /healthz probe, and SIGTERM. The Dockerfile and compose file
are checked for the same settings, so the two cannot drift."""
import os
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from contextlib import closing
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
POSIX = sys.platform != "win32"


OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open      # never through a proxy: these are local sockets


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dockerfile_env() -> dict[str, str]:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    block = re.search(r"^ENV (.*?)^USER ", text, re.S | re.M).group(1)
    return dict(re.findall(r"(\w+)=(\S+)", block.replace("\\\n", " ")))


class ContainerFiles(unittest.TestCase):
    def test_image_runs_as_a_non_root_user_with_the_data_volume_and_health_probe(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^USER board$")
        self.assertRegex(text, r"(?m)^VOLUME /data$")
        self.assertRegex(text, r"(?m)^FROM python:3\.12-slim AS build$")
        self.assertIn("/healthz", text)
        self.assertRegex(text, r'ENTRYPOINT \["tini", "--", "python", "-I", "server.py"\]')   # exec form: SIGTERM reaches the board

    def test_image_probe_accepts_only_a_direct_200(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        command = json.loads(text.split("HEALTHCHECK ", 1)[1].split("CMD ", 1)[1].splitlines()[0])
        paths = []

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(status if self.path == "/healthz" else 200)
                self.send_header("Location", "/other")
                self.end_headers()

        with HTTPServer(("127.0.0.1", 0), Probe) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                env = dict(os.environ, BOARD_PORT=str(server.server_port))
                for status in (200, 204, 302, 503):
                    result = subprocess.run([sys.executable, *command[1:]], env=env, timeout=8)
                    self.assertEqual(result.returncode, int(status != 200))
                self.assertEqual(paths, ["/healthz"] * 4)
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def test_image_environment_points_every_writable_path_into_the_volume(self):
        env = dockerfile_env()
        self.assertEqual(env["BOARD_DATA_DIR"], "/data")
        self.assertNotIn("BOARD_DATA", env)            # one variable: settings and authority follow it, whatever the mount
        self.assertEqual(env["BOARD_BIND_HOST"], "0.0.0.0")  # noqa: S104
        self.assertNotIn("BOARD_SETTINGS", env)
        self.assertNotIn("BOARD_AUTHORITY", env)
        self.assertEqual(env["BOARD_NO_BROWSER"], "1")
        self.assertEqual(env["BOARD_SELF_UPDATE"], "0")

    def test_compose_keeps_the_data_volume_and_refuses_to_start_without_credentials(self):
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("board-data:/data", text)
        self.assertIn("BOARD_MOBILE_BEARER_TOKEN: ${BOARD_MOBILE_BEARER_TOKEN:?", text)
        self.assertIn("127.0.0.1:7820", text)          # published on loopback unless the owner widens it
        self.assertIn("no-new-privileges", text)
        service = yaml.safe_load(text)["services"]["board"]
        self.assertNotIn("init", service)
        self.assertEqual(service["stop_grace_period"], "30s")
        self.assertEqual(service["environment"]["BOARD_STOP_DRAIN_S"], "25")
        image = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("docker run --stop-timeout 30", image)
        command = json.loads(image.split("HEALTHCHECK ", 1)[1].split("CMD ", 1)[1].splitlines()[0])
        self.assertEqual(service["healthcheck"]["test"], ["CMD", *command])

    def test_dockerignore_keeps_secrets_state_and_git_out_of_the_build_context(self):
        lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
        for entry in (".git", ".env", "data/", "board-settings.json", "authority.md"):
            self.assertIn(entry, lines)


@unittest.skipUnless(POSIX, "the container is linux; SIGTERM has no Windows equivalent")
class ContainerStartup(unittest.TestCase):
    def start(self, data=None, *, entry=None, **extra):
        if data is None:
            data = Path(tempfile.mkdtemp(prefix="board-container-"))
            self.addCleanup(lambda: __import__("shutil").rmtree(data, ignore_errors=True))
        port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_PORT=str(port), BOARD_NO_BROWSER="1",
                   BOARD_SELF_UPDATE="0", BOARD_DOTENV="0", BOARD_CLEANUP="0", BOARD_BIND_HOST="0.0.0.0",  # noqa: S104
                   BOARD_MOBILE_BEARER_TOKEN="t" * 32)
        env["BOARD_DATA_DIR"] = str(data)
        env.update(extra)
        proc = subprocess.Popen([sys.executable, "-I", *(entry or ["server.py"])], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                with OPEN(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                    return proc, port, data, (r.status, r.read())
            except (urllib.error.URLError, OSError):
                if proc.poll() is not None:
                    self.fail("the board exited at start:\n" + (proc.stdout.read() or ""))
                time.sleep(0.3)
        proc.kill()
        self.fail("the board never answered /healthz:\n" + (proc.stdout.read() or ""))

    def test_board_binds_the_configured_host_answers_healthz_and_keeps_its_files_in_the_data_folder(self):
        proc, port, data, reply = self.start()
        self.assertEqual(reply[0], 200)
        self.assertEqual(reply[1], b'{"ok":true}')
        with socket.socket() as s:                     # listening on all interfaces, not only loopback
            self.assertEqual(s.connect_ex(("0.0.0.0", port)), 0)  # noqa: S104
        self.assertTrue((data / "board-settings.json").is_file())
        self.assertTrue((data / "authority.md").is_file())
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), 0)     # the normal exit, not -15: the exit-time save ran

    def threads(self, data):
        with closing(sqlite3.connect(data / "board.db")) as db:
            return sorted(r[0] for r in db.execute("SELECT id FROM threads"))

    def test_sigterm_skips_a_live_event_stream(self):
        proc, port, _, _ = self.start()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/events", headers={"Authorization": "Bearer " + "t" * 32})
        with OPEN(request, timeout=10) as stream:
            self.assertEqual(stream.status, 200)
            self.assertEqual(stream.headers.get_content_type(), "text/event-stream")
            self.assertTrue(stream.readline().startswith(b"data:"))
            proc.terminate()
            # Keep the subscriber connected through exit. A counted stream would wait 25 seconds.
            self.assertEqual(proc.wait(timeout=10), 0)

    def test_sigterm_skips_an_idle_connection(self):
        proc, port, _, _ = self.start()
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            # A later request proves the listener has accepted the idle socket.
            with OPEN(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                self.assertEqual(response.status, 200)
            proc.terminate()
            self.assertEqual(proc.wait(timeout=5), 0)

    def test_sigterm_bounds_a_stalled_request_and_flushes_state(self):
        # Seed an unscheduled change only after main unwinds, so only the exit flush can persist it.
        entry = """
import sys
sys.path.insert(0, ".")
from board import app, store
try:
    app.main()
finally:
    with store.lock:
        next(iter(store.state["threads"].values()))["title"] = "exit flush marker"
"""
        proc, port, data, _ = self.start(entry=["-c", entry], BOARD_STOP_DRAIN_S="1")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as stuck:
            stuck.sendall(b"POST /webhooks/trunk HTTP/1.0\r\nContent-Length: 2\r\n\r\n{")
            with OPEN(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                self.assertEqual(response.status, 200)
            started = time.monotonic()
            proc.terminate()
            self.assertEqual(proc.wait(timeout=4), 0)
            self.assertGreaterEqual(time.monotonic() - started, 0.9)
        with closing(sqlite3.connect(data / "board.db")) as db:
            titles = [json.loads(row[0]).get("title") for row in db.execute("SELECT body_json FROM threads")]
        self.assertIn("exit flush marker", titles)

    def test_sigterm_refuses_a_late_request_on_an_already_connected_socket(self):
        proc, port, _, _ = self.start()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as active, \
                socket.create_connection(("127.0.0.1", port), timeout=5) as late:
            active.sendall(b"POST /webhooks/trunk HTTP/1.0\r\nContent-Length: 2\r\n\r\n{")
            with OPEN(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                self.assertEqual(response.status, 200)
            proc.terminate()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        time.sleep(0.02)
                except (ConnectionRefusedError, ConnectionResetError):
                    break
            else:
                self.fail("listener stayed open")
            late.sendall(b"GET /healthz HTTP/1.0\r\n\r\n")
            with late.makefile("rb") as stream:
                self.assertIn(b" 503 ", stream.readline())
                self.assertIn(b"Connection: close\r\n", stream.read())
            active.sendall(b"}")
            self.assertIn(b" 401 ", active.recv(1024))
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_sigterm_finishes_an_accepted_request_before_exit(self):
        proc, port, _, _ = self.start()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"POST /webhooks/trunk HTTP/1.0\r\nContent-Length: 2\r\n\r\n{")
            # A second response confirms the accept loop has dispatched the first connection.
            with OPEN(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                self.assertEqual(response.status, 200)
            proc.terminate()
            time.sleep(0.3)
            self.assertIsNone(proc.poll())
            client.sendall(b"}")
            with client.makefile("rb") as stream:
                self.assertIn(b" 401 ", stream.readline())
                self.assertIn(b'"ok":false', stream.read())
        self.assertEqual(proc.wait(timeout=10), 0)

    def test_a_custom_mount_holds_everything_and_the_saved_state_survives_a_sigterm_restart(self):
        mount = Path(tempfile.mkdtemp(prefix="board-mount-")) / "volume"      # not /data: only BOARD_DATA_DIR says where
        mount.mkdir()
        self.addCleanup(lambda: __import__("shutil").rmtree(mount.parent, ignore_errors=True))
        proc, _port, _data, _ = self.start(mount)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), 0)
        first = self.threads(mount)
        self.assertTrue(first)                                  # the orchestrator's row was written to the mount
        self.assertTrue((mount / "board-settings.json").is_file())
        authority = mount / "authority.md"
        self.assertTrue(authority.is_file())
        authority.write_text(authority.read_text(encoding="utf-8") + "\nkept across restarts\n", encoding="utf-8")
        proc, _port, _data, _ = self.start(mount)               # same volume, new process
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), 0)
        self.assertEqual(self.threads(mount), first)            # the same rows, none made again
        self.assertIn("kept across restarts", authority.read_text(encoding="utf-8"))

    def test_healthz_needs_no_credentials_and_the_rest_of_the_api_still_does_for_outside_peers(self):
        _proc, port, _data, _ = self.start()
        outside = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:      # the address a packet to the outside leaves from
            try:
                probe.connect(("192.0.2.1", 9))
                outside = probe.getsockname()[0]
            except OSError:
                pass
        if outside and outside.startswith("127."):
            outside = None
        if outside is None:
            self.skipTest("no non-loopback address on this host")
        with OPEN(f"http://{outside}:{port}/healthz", timeout=5) as r:
            self.assertEqual(r.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as refused:
            OPEN(f"http://{outside}:{port}/api/state", timeout=5)
        self.assertEqual(refused.exception.code, 401)
        ask = urllib.request.Request(f"http://{outside}:{port}/api/health", headers={"Authorization": "Bearer " + "t" * 32})
        with OPEN(ask, timeout=10) as r:
            self.assertEqual(r.status, 200)

    def test_default_bind_host_stays_on_loopback(self):
        done = subprocess.run([sys.executable, "-I", "-c", "from board import config; print(config.BIND_HOST)"], cwd=ROOT,
                              env={k: v for k, v in os.environ.items() if k != "BOARD_BIND_HOST"} | {"BOARD_DATA": tempfile.gettempdir() + "/board-bind-default", "BOARD_DOTENV": "0"},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), "127.0.0.1", done.stderr)


if __name__ == "__main__":
    unittest.main()

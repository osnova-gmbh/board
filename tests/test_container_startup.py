"""The container image's startup contract: the real server process with the environment the Dockerfile sets (bind host,
data folder, settings and authority inside the volume), its /healthz probe, and SIGTERM. The Dockerfile and compose file
are checked for the same settings, so the two cannot drift."""
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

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

    def test_image_environment_points_every_writable_path_into_the_volume(self):
        env = dockerfile_env()
        self.assertEqual(env["BOARD_DATA"], "/data")
        self.assertEqual(env["BOARD_BIND_HOST"], "0.0.0.0")  # noqa: S104
        self.assertTrue(env["BOARD_SETTINGS"].startswith("/data/"))
        self.assertTrue(env["BOARD_AUTHORITY"].startswith("/data/"))
        self.assertEqual(env["BOARD_NO_BROWSER"], "1")
        self.assertEqual(env["BOARD_SELF_UPDATE"], "0")

    def test_compose_keeps_the_data_volume_and_refuses_to_start_without_credentials(self):
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("board-data:/data", text)
        self.assertIn("BOARD_MOBILE_BEARER_TOKEN: ${BOARD_MOBILE_BEARER_TOKEN:?", text)
        self.assertIn("127.0.0.1:7820", text)          # published on loopback unless the owner widens it
        self.assertIn("no-new-privileges", text)

    def test_dockerignore_keeps_secrets_state_and_git_out_of_the_build_context(self):
        lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
        for entry in (".git", ".env", "data/", "board-settings.json", "authority.md"):
            self.assertIn(entry, lines)


@unittest.skipUnless(POSIX, "the container is linux; SIGTERM has no Windows equivalent")
class ContainerStartup(unittest.TestCase):
    def start(self, **extra):
        data = Path(tempfile.mkdtemp(prefix="board-container-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(data, ignore_errors=True))
        port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "board-settings.json"),
                   BOARD_AUTHORITY=str(data / "authority.md"), BOARD_PORT=str(port), BOARD_NO_BROWSER="1",
                   BOARD_SELF_UPDATE="0", BOARD_DOTENV="0", BOARD_CLEANUP="0", BOARD_BIND_HOST="0.0.0.0",  # noqa: S104
                   BOARD_MOBILE_BEARER_TOKEN="t" * 32, **extra)
        proc = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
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
        self.assertTrue((data / "board.db").is_file() or (data / "state.json").is_file() or any(data.iterdir()))
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), 0)     # the normal exit, not -15: the exit-time save ran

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

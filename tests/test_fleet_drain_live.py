"""The drain end to end against a real board process: the fleet tool's own drain script runs (through the ssh stand-in of
test_fleet.py, real bash) in a home whose board-data folder is the data folder of a separately started production board.
That board answers over real HTTP, keeps its state in a real board.db, and has a thread whose run is a real child
process. While that process lives, drain reports the thread and waits; once it has exited, drain settles; the board
refuses new threads while the marker is there and takes them again after undrain. No provider is installed, so no agent
can start, and no server at any provider is touched."""
import http.client
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from http_board import HTTPBoard
from test_fleet import LOG_SHIM, SSH_STAND_IN, SUDO_SHIM

from board import fleet, fleet_lifecycle as lc

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the stand-in machine runs the remote bash scripts")


class DrainLive(HTTPBoard):
    def prepare_seed(self, seed):
        self.child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        self.addCleanup(self.stop_child)
        seed["threads"]["T7"] = {"id": "T7", "title": "long run", "goal": "g", "status": "working", "run": "running",
                                 "pid": self.child.pid, "driver": "board", "cwd": str(self.data)}

    def stop_child(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()

    def setUp(self):
        super().setUp()
        tmp = self.data / "machine"
        home = tmp / "home"
        (home / "board/.venv/bin").mkdir(parents=True)
        os.symlink(sys.executable, home / "board/.venv/bin/python")
        os.symlink(ROOT / "scripts", home / "board/scripts")
        os.symlink(self.data, home / "board-data")
        shims = tmp / "shims"
        shims.mkdir()
        for name, body in (("sudo", SUDO_SHIM), ("systemctl", LOG_SHIM), ("uv", LOG_SHIM)):
            (shims / name).write_text(body)
            (shims / name).chmod(0o755)
        ssh = tmp / "ssh"
        ssh.write_text(SSH_STAND_IN)
        ssh.chmod(0o755)
        patch = mock.patch.dict(os.environ, {"BOARD_FLEET_SSH": str(ssh), "SHIMS": str(shims), "FAKE_HOME": str(home),
                                             "SSH_LOG": str(tmp / "ssh.log")})
        patch.start()
        self.addCleanup(patch.stop)
        self.life = lc.Lifecycle(fleet.Registry(tmp / "fleet/board.db"))
        self.life.reg.put("live-1", state="provisioned", address="192.0.2.9")
        self.marker = self.data / "drain"

    def new_thread_answer(self):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {"Origin": self.origin, "Content-Type": "application/json", "Cookie": self.cookie,
                   "Authorization": "Bearer " + self.env["BOARD_MOBILE_BEARER_TOKEN"]}
        body = {"via": "typed", "title": "fix it", "goal": "it works", "cwd": str(self.data), "first_message": "Fix it."}
        try:
            client.request("POST", "/api/threads/new", json.dumps(body), headers)
            response = client.getresponse()
            return response.status, response.read().decode("utf-8", "replace")
        finally:
            client.close()

    def test_drain_waits_for_the_running_thread_and_the_board_refuses_new_ones(self):
        self.assertTrue((self.data / "board.db").is_file())
        first = lc.drain(self.life, "live-1")
        self.assertEqual(first, {"name": "live-1", "settled": False, "running": ["T7"]})
        self.assertTrue(self.marker.is_file())
        status, text = self.new_thread_answer()
        self.assertEqual(status, 409, text)
        self.assertIn("draining", text)
        with self.assertRaises(fleet.FleetError):                               # snapshot refuses while it runs
            lc.snapshot(self.life, "live-1")
        self.child.kill()
        self.child.wait()                                                       # the run ends
        second = lc.drain(self.life, "live-1")
        self.assertEqual(second, {"name": "live-1", "settled": True, "running": []})
        status, text = self.new_thread_answer()
        self.assertEqual(status, 409, text)                                    # drained: still no new thread
        lc.undrain(self.life, "live-1")
        self.assertFalse(self.marker.exists())
        status, text = self.new_thread_answer()
        self.assertNotIn("draining", text)                                      # taken (or refused for another reason)
        lines = [json.loads(x) for x in (self.life.data_dir / lc.DECISIONS_FILE).read_text().splitlines()]
        self.assertEqual([(d["decision"], d["outcome"]) for d in lines],
                         [("fleet-drain", "done"), ("fleet-drain", "waiting"), ("fleet-snapshot", "refused"),
                          ("fleet-drain", "done"), ("fleet-drain", "done"), ("fleet-undrain", "done")])


if __name__ == "__main__":
    unittest.main()

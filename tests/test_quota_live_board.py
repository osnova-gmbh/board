"""Yellow/Red on a live scratch board: a real server.py, a real fixture-agent run whose stream carries Claude's
rate_limit_event (utilization 0.97), and a second engine whose program exists on PATH. The run's line is read into the
account's usage (GET /api/quota: red), the thread hands over at its turn boundary to the next engine of the owner's
order (decision red-handover, the hand-over note), and a new thread asked for on the Red engine starts on the next one.
Run:  python -I tests/test_quota_live_board.py
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from http.client import HTTPConnection

HERE = pathlib.Path(__file__).resolve().parent.parent
ENGINE = "fixture-agent"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LiveYellowRed(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="quota-live-"))
        self.data = self.tmp / "data"
        self.work = self.tmp / "work"
        self.data.mkdir()
        self.work.mkdir()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        claude = bin_dir / ("claude.exe" if os.name == "nt" else "claude")
        if os.name == "nt":
            claude.write_bytes(pathlib.Path(sys.executable).read_bytes())   # a real program; never run here
        else:
            claude.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            claude.chmod(0o755)
        corpus = self.tmp / "corpus.json"
        corpus.write_text(json.dumps([{"turns": [{
            "response": "Did the first part.\n\nGOAL REACHED: no",
            "events": [{"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.97,
                "resetsAt": int(time.time() + 3 * 3600)}}]}]}]), encoding="utf-8")
        settings = self.data / "board-settings.json"
        settings.write_text(json.dumps({
            "agents": ENGINE, "default_where": "local", "self_update": {"mode": "off"}, "review_gate": False,
            "fixture_agent": {"enabled": True, "decider_mode": "stub", "decision": "ask-user"},
            "continuity": {"enabled": True, "order": {"work": [ENGINE, "claude"]}}}), encoding="utf-8")
        auth = self.data / "authority.md"
        auth.write_text((HERE / "authority.example.md").read_text(encoding="utf-8"), encoding="utf-8")
        self.port = _free_port()
        env = dict(os.environ)
        env.update({"BOARD_DATA": str(self.data), "BOARD_PORT": str(self.port), "BOARD_SETTINGS": str(settings),
                    "BOARD_AUTHORITY": str(auth), "BOARD_POLICY": "strict", "BOARD_SELF_UPDATE": "0",
                    "BOARD_CANARY": "0", "BOARD_NO_BROWSER": "1", "BOARD_FIXTURE_AGENT": "1",
                    "BOARD_FIXTURE_DECIDER_MODE": "stub", "BOARD_FIXTURE_CORPUS": str(corpus),
                    "BOARD_CLAUDE": str(claude)})
        for k in ("BOARD_SESSION", "BOARD_SESSION_FILE"):
            env.pop(k, None)
        self.log = open(self.tmp / "server.log", "w", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop)
        self.cookie = ""
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not self.cookie:
            try:
                c = HTTPConnection("127.0.0.1", self.port, timeout=2)
                c.request("GET", "/login", headers={"Host": f"127.0.0.1:{self.port}"})
                r = c.getresponse()
                r.read()
                if r.getheader("Set-Cookie"):
                    self.cookie = str(r.getheader("Set-Cookie")).split(";", 1)[0]
                c.close()
            except OSError:
                time.sleep(0.2)
        self.assertTrue(self.cookie, "the scratch board did not start")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()

    def req(self, path, body=None):
        headers = {"Host": f"127.0.0.1:{self.port}", "Cookie": self.cookie}
        raw = None
        if body is not None:
            headers.update({"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"})
            raw = json.dumps(body).encode()
        c = HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("GET" if body is None else "POST", path, raw, headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data else {})

    def decisions(self, kind):
        f = self.data / "decisions.jsonl"
        if not f.exists():
            return []
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if f'"{kind}"' in x]

    def test_a_red_run_hands_over_at_its_turn_boundary_and_new_work_goes_to_the_next_engine(self):
        code, made = self.req("/api/threads/new", {"size": "small", "cloud": False, "title": "red live", "goal": "two parts", "cwd": str(self.work),
                                                    "engine": ENGINE, "where": "local",
                                                    "first_message": "Do the first part."})
        self.assertEqual(code, 200, made)
        tid = str(made["thread"])
        deadline = time.monotonic() + 40
        moved = []
        while time.monotonic() < deadline and not moved:
            moved = [d for d in self.decisions("red-handover") if d.get("thread") == tid]
            time.sleep(0.3)
        self.assertTrue(moved, (self.tmp / "server.log").read_text(encoding="utf-8")[-2000:])
        self.assertEqual((moved[0]["from"], moved[0]["to"]), (ENGINE, "claude"))
        self.assertGreaterEqual(moved[0]["used"], 95)
        _, msgs = self.req(f"/api/messages?thread={tid}")
        self.assertEqual(msgs["messages"][0]["state"], "answered")      # the turn ended; it was not cut off
        _, q = self.req("/api/quota")
        reading = q["accounts"][ENGINE]
        self.assertEqual(reading["level"], "red")
        self.assertEqual(round(reading["windows"]["five_hour"]["used"]), 97)
        self.assertEqual(reading["nextExpectedReset"], reading["windows"]["five_hour"]["resets"])
        self.assertEqual(reading["resetSource"], "live")
        self.assertAlmostEqual(reading["hoursToReset"], 3, places=1)
        self.assertAlmostEqual(reading["unusedPct"], 3)
        self.assertFalse(reading["burnSoon"])
        _, st = self.req("/api/state")
        t = st["threads"][tid]
        self.assertEqual(t["failovers"][0]["kind"], "red")
        # a new thread asked for on the Red engine starts on the next engine of the order
        code, made2 = self.req("/api/threads/new", {"size": "small", "cloud": False, "title": "yellow route", "goal": "g", "cwd": str(self.work),
                                                     "engine": ENGINE, "where": "local", "first_message": "hi"})
        self.assertEqual(code, 200, made2)
        _, st = self.req("/api/state")
        self.assertEqual(st["threads"][str(made2["thread"])]["engine"], "claude")


if __name__ == "__main__":
    unittest.main()

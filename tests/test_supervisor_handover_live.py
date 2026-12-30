"""Supervisor handover on a live scratch board: the three routes, the board.db lock that survives a restart, the opt-in
watch, and the invalid-reading rule of the library.
Run:  python -I tests/test_supervisor_handover_live.py"""
import json
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from typing import ClassVar
from http.client import HTTPConnection

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board import db, supervisor_handover as sh

ORDER = {"enabled": False, "order": {"supervisor": ["claude", "codex"]}}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class InvalidReadings(unittest.TestCase):
    SETTINGS: ClassVar[dict] = {"continuity": {"order": {"supervisor": ["claude", "codex"]}}}

    def target(self, entry):
        return sh.evaluate_handover("claude", 1.0, self.SETTINGS, {"codex": entry}, {}, 1.0)

    def test_non_finite_or_bool_remaining_pct_in_a_dict_is_never_a_healthy_target(self):
        for bad in (float("inf"), float("-inf"), float("nan"), True, False):
            for key in ("remaining_pct", "quota"):
                d = self.target({"available": True, key: bad})
                self.assertFalse(d.trigger, (key, bad))
                self.assertIn("codex unavailable", d.reason)
            if not isinstance(bad, bool):
                self.assertFalse(self.target(bad).trigger, bad)   # a bare number agrees with the dict (a bare bool is the availability flag)

    def test_a_finite_dict_reading_and_an_unknown_one_stay_healthy(self):
        self.assertTrue(self.target({"available": True, "remaining_pct": 80.0}).trigger)
        self.assertTrue(self.target({"available": True}).trigger)
        self.assertFalse(self.target({"available": True, "remaining_pct": 5.0}).trigger)


class StoreState(unittest.TestCase):
    def test_the_lock_round_trips_through_board_db_and_reads_the_legacy_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = db.SqliteBoardStore(pathlib.Path(tmp) / "board.db")
            self.assertEqual(sh.read_lock_state(tmp, repo), {})
            legacy = {"next_allowed_at": "2099-01-01T00:00:00Z", "from_engine": "claude"}
            sh.write_lock_state(tmp, legacy)                                  # the JSON file, as before
            self.assertEqual(sh.read_lock_state(tmp, repo), legacy)           # read fallback
            state = {"last_triggered_at": "2026-12-30T12:00:00Z", "next_allowed_at": "2026-12-30T18:00:00Z",
                     "from_engine": "claude", "to_engine": "codex", "reason": "r", "brief": "# b", "remaining_pct": 4.5}
            sh.write_lock_state(tmp, state, repo)
            again = db.SqliteBoardStore(pathlib.Path(tmp) / "board.db")        # a reopened database
            self.assertEqual(sh.read_lock_state(tmp, again), state)
            again.put_handover_state({})
            self.assertEqual(again.handover_state(), {})


class LiveRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="handover-live-"))
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.settings = self.data / "board-settings.json"
        self.write_settings({})
        auth = self.data / "authority.md"
        auth.write_text((HERE / "authority.example.md").read_text(encoding="utf-8"), encoding="utf-8")
        self.auth = auth
        self.proc = None
        self.start()
        self.addCleanup(self.stop)

    def write_settings(self, own):
        self.settings.write_text(json.dumps({
            "agents": "claude", "default_where": "local", "self_update": {"mode": "off"}, "review_gate": False,
            "continuity": {"enabled": True, "order": {"supervisor": ["claude", "codex"], "work": ["claude"]}},
            "supervisor_handover": own}), encoding="utf-8")

    def start(self):
        self.port = _free_port()
        env = dict(os.environ)
        env.update({"BOARD_DATA": str(self.data), "BOARD_PORT": str(self.port), "BOARD_SETTINGS": str(self.settings),
                    "BOARD_AUTHORITY": str(self.auth), "BOARD_POLICY": "strict", "BOARD_SELF_UPDATE": "0",
                    "BOARD_CANARY": "0", "BOARD_NO_BROWSER": "1"})
        for k in ("BOARD_SESSION", "BOARD_SESSION_FILE"):
            env.pop(k, None)
        self.log = open(self.tmp / "server.log", "a", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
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
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()

    def restart(self):
        self.stop()
        self.start()

    def req(self, path, body=None, cookie=True, origin=True):
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if cookie:
            headers["Cookie"] = self.cookie
        raw = None
        if body is not None:
            if origin:
                headers["Origin"] = f"http://127.0.0.1:{self.port}"
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode()
        c = HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("GET" if body is None else "POST", path, raw, headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data else {})

    def quotas(self, pct):
        return {"engine": "claude", "quotas": {"claude": pct, "codex": 80.0}}

    def test_routes_need_the_board_page(self):
        self.assertEqual(self.req("/api/supervisor/handover", cookie=False)[0], 401)
        for route in ("check", "trigger"):
            path = f"/api/supervisor/handover/{route}"
            self.assertEqual(self.req(path, self.quotas(1.0), cookie=False)[0], 403)
            self.assertEqual(self.req(path, self.quotas(1.0), origin=False)[0], 403)
        self.assertFalse((self.data / "supervisor-handover-state.json").exists())

    def test_get_previews_without_a_500_even_with_no_quota_reading(self):
        code, got = self.req("/api/supervisor/handover")
        self.assertEqual(code, 200, got)
        self.assertEqual(got["settings"]["threshold_pct"], 5.0)
        self.assertEqual(got["settings"]["order"], ["claude", "codex"])
        self.assertFalse(got["settings"]["enabled"])
        self.assertEqual(got["lock"], {})
        self.assertFalse(got["decision"]["trigger"])
        self.assertIn("no quota reading", got["decision"]["reason"])

    def test_threshold_is_inclusive_and_check_writes_nothing(self):
        code, at = self.req("/api/supervisor/handover/check", self.quotas(5.0))
        self.assertEqual(code, 200, at)
        self.assertTrue(at["triggered"])
        self.assertEqual((at["decision"]["from_engine"], at["decision"]["to_engine"]), ("claude", "codex"))
        _, above = self.req("/api/supervisor/handover/check", self.quotas(5.01))
        self.assertFalse(above["triggered"])
        self.assertIn("above", above["decision"]["reason"])
        _, state = self.req("/api/supervisor/handover")
        self.assertEqual(state["lock"], {})                      # a check never locks
        _, again = self.req("/api/supervisor/handover/check", self.quotas(5.0))
        self.assertTrue(again["triggered"])

    def test_non_finite_override_is_not_a_healthy_target(self):
        body = {"engine": "claude", "quotas": {"claude": 1.0, "codex": {"available": True, "remaining_pct": None}},
                "settings": {"continuity": {"supervisor_handover_pct": 5}}}
        body["quotas"]["codex"] = {"available": True, "remaining_pct": "inf"}
        self.assertTrue(self.req("/api/supervisor/handover/check", body)[1]["triggered"])   # a string is no number: unknown
        self.assertFalse(self.req("/api/supervisor/handover/check", {**body, "quotas": {"claude": 1.0, "codex": 2.0}})[1]["triggered"])

    def test_a_trigger_above_the_threshold_does_nothing(self):
        code, got = self.req("/api/supervisor/handover/trigger", self.quotas(5.01))
        self.assertEqual(code, 200, got)
        self.assertFalse(got["triggered"])
        self.assertFalse(got["locked"])
        self.assertEqual(self.req("/api/supervisor/handover")[1]["lock"], {})

    def test_trigger_locks_in_board_db_renders_the_brief_and_blocks_a_duplicate_across_a_restart(self):
        code, got = self.req("/api/supervisor/handover/trigger", self.quotas(5.0))
        self.assertEqual(code, 200, got)
        self.assertTrue(got["ok"] and got["triggered"] and not got["locked"])
        self.assertIn("# Supervisor handover", got["brief"])
        self.assertIn("Target supervisor engine: codex", got["brief"])
        self.assertEqual((got["lock"]["from_engine"], got["lock"]["to_engine"]), ("claude", "codex"))
        self.assertTrue(got["lock"]["next_allowed_at"] > got["lock"]["last_triggered_at"])
        self.assertEqual(got["lock"]["brief"], got["brief"])
        con = sqlite3.connect(self.data / "board.db")
        row = con.execute("SELECT from_engine, to_engine, next_allowed_at FROM supervisor_handover").fetchone()
        con.close()
        self.assertEqual(row[:2], ("claude", "codex"))
        self.assertFalse((self.data / "supervisor-handover-state.json").exists())
        code, dup = self.req("/api/supervisor/handover/trigger", self.quotas(1.0))
        self.assertEqual(code, 409, dup)
        self.assertTrue(dup["locked"] and not dup["triggered"])
        self.assertEqual(dup["lock"]["next_allowed_at"], row[2])
        self.restart()
        code, dup = self.req("/api/supervisor/handover/trigger", self.quotas(1.0))
        self.assertEqual(code, 409, dup)                         # the lock survived the restart
        _, state = self.req("/api/supervisor/handover")
        self.assertEqual(state["lock"]["next_allowed_at"], row[2])
        _, check = self.req("/api/supervisor/handover/check", self.quotas(1.0))
        self.assertTrue(check["locked"])

    def test_the_watch_stays_off_until_enabled(self):
        time.sleep(1.5)
        self.assertEqual(self.req("/api/supervisor/handover")[1]["lock"], {})
        self.assertFalse((self.data / "supervisor-handover-state.json").exists())


if __name__ == "__main__":
    unittest.main()

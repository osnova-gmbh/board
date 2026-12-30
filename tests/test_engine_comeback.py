"""Engines come back by themselves (board/comeback.py): an engine marked out is probed once after the board starts and
then every 30-60 minutes with one tiny read-only call on its real driver; the mark goes when the call works, never
when it fails, and never over an outage recorded while the call ran. The calls here are the fixture-agent engine's
real one-shot (stub mode); the live check starts a real server.py on a scratch board whose engine is out until the
day after tomorrow and watches it come back with nobody touching it.
Run:  python -I tests/test_engine_comeback.py
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.client import HTTPConnection

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-comeback-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import comeback, config, continuity, quota, store
assert config.DATA == TMP, "tests must never touch the real data folder"

ENGINE = "fixture-agent"


def stamp(ahead_s: float = 0.0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead_s))


def decisions() -> list[dict]:
    path = config.DATA / "decisions.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class Probe(unittest.TestCase):
    def setUp(self):
        self.env = {k: os.environ.get(k) for k in ("BOARD_FIXTURE_AGENT", "BOARD_FIXTURE_DECIDER_MODE",
                                                   "BOARD_FIXTURE_DECIDER_DELAY_MS")}
        os.environ.pop("BOARD_FIXTURE_AGENT", None)              # the engine "can't run": its account is still out
        os.environ["BOARD_FIXTURE_DECIDER_MODE"] = "stub"
        comeback._booted.clear()
        with store.lock:
            store.state.setdefault("accounts", {}).clear()
            store.state["quota"] = {}
            continuity.mark_out({"engine": ENGINE, "kind": "limit", "until": stamp(3 * 86400), "when": "22 Dec"})
        self.started = comeback.STARTED
        comeback.STARTED = time.time() + 1          # the board started after the engine went out

    def tearDown(self):
        comeback.STARTED = self.started
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def mark(self) -> dict:
        return (store.state.get("accounts") or {}).get(ENGINE) or {}

    def test_an_engine_that_works_again_is_back_before_the_reset_its_notice_named(self):
        # once at startup: the probe runs on the first round although the engine went out a moment ago
        self.assertEqual(comeback.tick(), [])
        self.assertTrue(continuity.is_out(ENGINE))
        self.assertEqual(self.mark().get("probes"), 1)
        self.assertIn("disabled", self.mark().get("probe", ""))
        # within the interval nothing is called again
        self.assertEqual(comeback.tick(time.time() + 60), [])
        self.assertEqual(self.mark().get("probes"), 1)
        # the account works again; the next probe is due after the interval and clears the mark
        os.environ["BOARD_FIXTURE_AGENT"] = "1"
        self.assertEqual(comeback.tick(time.time() + 20 * 60), [])        # not due yet: 20 min < 30
        self.assertEqual(comeback.tick(time.time() + 46 * 60), [ENGINE])
        self.assertFalse(continuity.is_out(ENGINE))
        self.assertNotIn(ENGINE, store.state.get("accounts") or {})
        [entry] = [d for d in decisions() if d.get("decision") == "engine-back" and d.get("by") == "probe"][-1:]
        self.assertEqual(entry["engine"], ENGINE)
        self.assertIn("a probe call worked", entry["reason"])

    def test_comeback_retires_old_red_but_keeps_concurrent_samples(self):
        sample = {"window": "weekly", "used": 99, "resets": time.time() + 3600}
        with store.lock:
            quota.record(ENGINE, [sample, dict(sample, window="short")])
        self.assertFalse(comeback.probe(ENGINE))
        self.assertEqual(quota.level(ENGINE), "red")
        os.environ["BOARD_FIXTURE_AGENT"] = "1"
        ask = comeback.ASK
        self.addCleanup(setattr, comeback, "ASK", ask)

        def refresh(engine):
            reply = ask(engine)
            with store.lock:
                quota.record(engine, [dict(sample, used=22)])
            return reply

        comeback.ASK = refresh
        self.assertTrue(comeback.probe(ENGINE))
        self.assertEqual(quota.rank(ENGINE), 0)
        self.assertEqual(quota.windows(ENGINE)["weekly"]["used"], 22)

    def test_an_outage_recorded_while_the_probe_ran_is_kept(self):
        os.environ["BOARD_FIXTURE_AGENT"] = "1"
        os.environ["BOARD_FIXTURE_DECIDER_DELAY_MS"] = "600"             # the call takes a moment
        result: list[list[str]] = []
        worker = threading.Thread(target=lambda: result.append(comeback.tick()))
        worker.start()
        time.sleep(0.2)
        with store.lock:                                                 # a run finds the account out meanwhile
            continuity.mark_out({"engine": ENGINE, "kind": "limit", "until": stamp(5 * 3600)}, "T9")
        worker.join(10)
        self.assertEqual(result, [[]])
        self.assertTrue(continuity.is_out(ENGINE))

    def test_two_rounds_at_once_call_the_engine_once(self):
        os.environ["BOARD_FIXTURE_AGENT"] = "1"
        os.environ["BOARD_FIXTURE_DECIDER_DELAY_MS"] = "500"
        results: list[list[str]] = []
        workers = [threading.Thread(target=lambda: results.append(comeback.tick())) for _ in range(2)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(10)
        self.assertEqual(sorted(map(len, results)), [0, 1])
        self.assertFalse(continuity.is_out(ENGINE))

    def test_a_mark_found_while_the_board_runs_waits_for_the_interval(self):
        os.environ["BOARD_FIXTURE_AGENT"] = "1"
        comeback.STARTED = time.time() - 3600                            # the board ran already when it went out
        self.assertEqual(comeback.tick(), [])
        self.assertFalse(self.mark().get("probes"))
        self.assertEqual(comeback.tick(time.time() + 46 * 60), [ENGINE])

    def test_the_interval_is_held_within_thirty_to_sixty_minutes_and_zero_turns_it_off(self):
        old = config.setting
        try:
            for raw, want in ((5, 30.0), (45, 45.0), (240, 60.0), (0, 0.0), ("x", 45.0)):
                config.setting = lambda k, d=None, _r=raw: {"probe_minutes": _r} if k == "continuity" else old(k, d)
                self.assertEqual(comeback.minutes(), want)
            config.setting = lambda k, d=None: {"probe_minutes": 0} if k == "continuity" else old(k, d)
            self.assertEqual(comeback.tick(), [])
            self.assertFalse(self.mark().get("probes"))
        finally:
            config.setting = old


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.parametrize("source", ["live_window", "limit_notice", "schedule"])
def test_comeback_is_due_after_five_minutes_near_a_reset_and_forty_five_elsewhere(tmp_path, monkeypatch, source):
    reset = datetime.fromisoformat("2026-12-26T08:00:00Z").timestamp()
    path = tmp_path / "settings.json"
    settings = {"probe_minutes": 45}
    engine = "codex"   # a calendar names a subscription account
    if source == "schedule":
        settings["reset_schedule"] = {"accounts": {engine: [{"weekday": "sat", "time": "08:00"}]}}
    path.write_text(json.dumps({"continuity": settings}), encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.setattr(comeback, "STARTED", reset - 7200)
    quota_rows = {engine: {"weekly": {"resets": continuity._stamp(reset)}}} if source == "live_window" else {}
    monkeypatch.setitem(store.state, "quota", quota_rows)
    mark = {"at": continuity._stamp(reset - 3600), "probedAt": continuity._stamp(reset - 600)}
    if source == "limit_notice":
        mark.update(kind="limit", when="08:00", until=continuity._stamp(reset))
    assert not comeback.due(engine, mark, reset - 301)
    assert comeback.due(engine, mark, reset - 300)
    mark["probedAt"] = continuity._stamp(reset + 90 * 60)
    assert not comeback.due(engine, mark, reset + 134 * 60)
    assert comeback.due(engine, mark, reset + 135 * 60)


class LiveBoard(unittest.TestCase):
    """A scratch board started with its engine marked out until the day after tomorrow: the engine is back by itself."""

    def test_a_scratch_board_sees_an_engine_come_back_by_itself(self):
        with tempfile.TemporaryDirectory(prefix="comeback-live-", ignore_cleanup_errors=True) as tmp:
            data = pathlib.Path(tmp) / "data"
            data.mkdir()
            until = stamp(2 * 86400)
            (data / "state.json").write_text(json.dumps({
                "threads": {}, "messages": [],
                "accounts": {ENGINE: {"kind": "limit", "until": until, "at": stamp(), "when": "", "gen": 1}}}),
                encoding="utf-8")
            settings = data / "board-settings.json"
            settings.write_text(json.dumps({"agents": ENGINE, "self_update": {"mode": "off"}, "review_gate": False,
                                            "fixture_agent": {"enabled": True, "decider_mode": "stub"}}), encoding="utf-8")
            auth = data / "authority.md"
            auth.write_text((HERE / "authority.example.md").read_text(encoding="utf-8"), encoding="utf-8")
            port = _free_port()
            env = dict(os.environ)
            env.update({"BOARD_DATA": str(data), "BOARD_PORT": str(port), "BOARD_SETTINGS": str(settings),
                        "BOARD_AUTHORITY": str(auth), "BOARD_POLICY": "strict", "BOARD_SELF_UPDATE": "0",
                        "BOARD_CANARY": "0", "BOARD_NO_BROWSER": "1", "BOARD_FIXTURE_AGENT": "1",
                        "BOARD_FIXTURE_DECIDER_MODE": "stub"})
            for k in ("BOARD_SESSION", "BOARD_SESSION_FILE", "BOARD_FIXTURE_DECIDER_DELAY_MS"):
                env.pop(k, None)
            log = open(pathlib.Path(tmp) / "server.log", "w", encoding="utf-8")
            proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=env,
                                    stdout=log, stderr=subprocess.STDOUT)
            try:
                cookie = ""
                deadline = time.monotonic() + 40
                while time.monotonic() < deadline and not cookie:
                    try:
                        c = HTTPConnection("127.0.0.1", port, timeout=2)
                        c.request("GET", "/login", headers={"Host": f"127.0.0.1:{port}"})
                        r = c.getresponse()
                        r.read()
                        if r.getheader("Set-Cookie"):
                            cookie = str(r.getheader("Set-Cookie")).split(";", 1)[0]
                        c.close()
                    except OSError:
                        time.sleep(0.2)
                self.assertTrue(cookie, "the scratch board did not start")

                def get(path: str) -> dict:
                    c = HTTPConnection("127.0.0.1", port, timeout=10)
                    c.request("GET", path, headers={"Host": f"127.0.0.1:{port}", "Cookie": cookie})
                    r = c.getresponse()
                    body = json.loads(r.read() or b"{}")
                    c.close()
                    return body

                seen_out = get("/api/quota")["accounts"].get(ENGINE, {}).get("level")
                deadline = time.monotonic() + 45
                level = seen_out
                while time.monotonic() < deadline:
                    level = get("/api/quota")["accounts"].get(ENGINE, {}).get("level")
                    if level != "out":
                        break
                    time.sleep(0.3)
                self.assertNotEqual(level, "out", "the engine stayed out")
                self.assertNotIn(ENGINE, get("/api/state").get("accounts") or {})
            finally:
                proc.terminate()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                log.close()
            back = [json.loads(x) for x in (data / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
                    if '"engine-back"' in x]
            self.assertTrue(back and back[-1]["by"] == "probe", back)


if __name__ == "__main__":
    unittest.main()

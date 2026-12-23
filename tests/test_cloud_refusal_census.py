"""At a busy refusal ("Too many tasks at once") the board logs what held the account's cloud tasks: its own runs, its
sessions no run watches (a Stop that did not end the cloud turn), other boards' sessions, routines, its reviews and its
unconfirmed stops (cloud_runner.py "census", board/cloudcensus.py). 22 Dec 2026: refusals came at about 18 board
threads, so the board's own count did not explain them.

Real processes: cloud_runner.py against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py: its "account"
holds the other triggers, each with a working or idle session), read by the board's own runs.read_run on an isolated
BOARD_DATA; the census is read back from the decisions log. Run: python -I -m pytest tests/test_cloud_refusal_census.py -q
"""
import datetime
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-refusal-census-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloud, config, quota, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

FAST = {"BOARD_CLOUD_SEND_RETRY_S": "0.2", "BOARD_CLOUD_START_POLL_S": "0.5", "BOARD_CLOUD_READY_POLL_S": "0.5",
        "BOARD_CLOUD_BUSY_WAIT_S": "3", "BOARD_CLOUD_WAIT_REPORT_S": "1", "BOARD_CLOUD_QUEUE_POLL_S": "0.3"}


def stamp(hours):
    return (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def stops(calls):
    """The board's stop orders the stand-in CLI took (the run's own prompt goes into its session the same way)."""
    rows = [json.loads(x) for x in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
    return [r for r in rows if r["kind"] == "cloud-send" and r["text"].startswith("BOARD STOP: this thread was stopped.")]


class RefusalCensus(unittest.TestCase):
    def test_a_refusal_logs_what_holds_the_account_s_cloud_tasks(self):
        d = pathlib.Path(tempfile.mkdtemp(prefix="board-", dir=TMP))
        claude = stand_in.make_claude(d / "bin")
        account = [
            {"id": "trig_six", "name": "board T6: six", "run_once_at": stamp(-1), "working": True},       # its run goes
            {"id": "trig_seven", "name": "board T7: seven", "run_once_at": stamp(-2), "working": True},   # stopped, still on
            {"id": "trig_eight", "name": "board T8: eight", "run_once_at": stamp(-3), "working": False},  # idle
            {"id": "trig_far", "name": "board T40: elsewhere", "run_once_at": stamp(-1), "working": True},  # another board
            {"id": "trig_daily", "name": "daily digest", "cron_expression": "0 7 * * *", "working": True},  # a routine
            {"id": "trig_soon", "name": "board T9: later", "run_once_at": stamp(2)},                      # not fired yet
            {"id": "trig_old", "name": "board T3: old", "run_once_at": stamp(-72), "working": True},       # long ago
        ]
        ctl = d / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(d / "fake"), "busy_creates": 2, "account": account}), encoding="utf-8")
        config.DATA.mkdir(parents=True, exist_ok=True)
        self.addCleanup(cloud.launch_file().unlink, True)
        saved = (runs.STALL_QUIET, runs.WATCH_EVERY, runs.GIVE_UP)
        self.addCleanup(lambda: (setattr(runs, "STALL_QUIET", saved[0]), setattr(runs, "WATCH_EVERY", saved[1]),
                                 setattr(runs, "GIVE_UP", saved[2])))
        runs.STALL_QUIET, runs.WATCH_EVERY, runs.GIVE_UP = 60, 0.2, 10
        store.state["threads"], store.state["messages"] = {}, []
        # the board's quota telemetry read the Claude account's five-hour window at 62 % (board/quota.py)
        self.addCleanup(store.state.pop, "quota", None)
        quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.62, "resetsAt": stamp(3)}})
        for tid, title in (("T5", "report"), ("T6", "six"), ("T7", "seven"), ("T8", "eight")):
            store.state["threads"][tid] = {"id": tid, "title": title, "engine": "claude", "cloud": True, "cwd": str(TMP),
                                           "status": "working" if tid in ("T5", "T6") else "idle"}
        # T7 was stopped and then marked done while its session went on; T8 is done and its session idle
        store.state["threads"]["T7"].update(status="done", cloudSid="session_seven")
        store.state["threads"]["T8"].update(status="done", cloudSid="session_eight")
        store.state["threads"]["T6"]["cloudSid"] = "session_six"
        t = store.state["threads"]["T5"]
        msg = {"id": "m1", "thread": "T5", "text": "write the report", "state": "running", "at": store.now(),
               "mergeAsked": True}
        store.state["messages"] += [
            msg,
            {"id": "m2", "thread": "T6", "text": "review it", "state": "running", "review": True, "at": store.now()},
            {"id": "m3", "thread": "T7", "text": "go", "state": "stopped", "remoteCancelConfirmed": False,
             "at": store.now(), "answeredAt": store.now()},
        ]
        cfg = {**cloud.run_config("T5", t, "write the report"), "claude": str(claude), "session": "", "poll": 1,
               "skills_check": None, "overflow": False}
        (d / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        log = d / "T5.jsonl"
        out = open(log, "w", encoding="utf-8")
        self.addCleanup(out.close)
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(d / "run.json")], stdout=out,
                             stderr=subprocess.DEVNULL, env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), **FAST))
        threading.Thread(target=p.wait, daemon=True).start()
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.addCleanup(store.procs.clear)
        store.procs.update({"T5": p, "T6": object()})       # the board's runs going: this one and T6's
        self.addCleanup(setattr, config, "CLAUDE", config.CLAUDE)
        config.CLAUDE = str(claude)                       # the board's own stop goes through the stand-in CLI too
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), \
                mock.patch.dict(os.environ, {"FAKE_CLAUDE_CTL": str(ctl)}):
            runs.read_run("T5", msg, p.pid, log)
            # the census found T7's session working with its thread done and no run going: the board stopped it,
            # in that session only (T6's runs, T8's is idle, T40's belongs to another board)
            calls = d / "fake" / "calls.jsonl"
            deadline = time.monotonic() + 30
            sent = []
            while time.monotonic() < deadline and not sent:
                sent = stops(calls)
                time.sleep(0.1)
            time.sleep(1)
            sent = stops(calls)
        self.assertEqual([c["session"] for c in sent], ["session_seven"])
        outlived = [x for x in store.recent_decisions("T7", 20) if x.get("decision") == "cloud-session-outlived"]
        self.assertEqual([x["session"] for x in outlived], ["session_seven"])
        self.assertEqual(msg["state"], "answered", msg.get("live"))     # the census never held or ended the run
        events = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.startswith("{")]
        # two refusals within CENSUS_GAP: one census for the board
        self.assertEqual(len([e for e in events if e["type"] == "board.refusal"]), 1)
        logged = [d["census"] for d in store.recent_decisions("T5", 20) if d.get("decision") == "cloud-refusal-census"]
        self.assertEqual(len(logged), 1, store.recent_decisions("T5", 20))
        c = logged[0]
        self.assertEqual(c["where"], "launch")
        self.assertEqual(c["working"], {"thisBoardRunning": 1, "thisBoardNoRun": 1, "otherBoards": 1, "scheduled": 1,
                                        "other": 0})
        self.assertEqual(c["workingTotal"], 4)
        self.assertEqual(c["sessions"], {"working": 4, "idle": 1})       # T8's idle session holds nothing
        self.assertEqual(c["triggers"], 8)                               # the 7 of the account and the refused launch
        self.assertEqual((c["pending"], c["fired"], c["scheduledTriggers"]), (1, 5, 1))
        self.assertEqual((c["boardRuns"], c["boardReviews"], c["stopsUnconfirmed"]), (2, 1, 1))
        self.assertEqual(c["queue"], {"waiting": 0, "out": 0})           # the first refusal: nothing queued yet
        self.assertNotIn("error", c)
        self.assertEqual(c["quota"]["level"], "green")                    # a refusal, not the usage limit
        self.assertEqual([round(w["used"]) for w in c["quota"]["windows"].values()], [62])

    def test_a_census_the_account_cannot_answer_is_logged_as_such_and_the_run_goes_on(self):
        d = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        claude = stand_in.make_claude(d / "bin")
        ctl = d / "ctl.json"
        # "list" fails: the census says so, and the launch is held and goes again as before
        ctl.write_text(json.dumps({"dir": str(d / "fake"), "busy_creates": 1}), encoding="utf-8")
        (d / "fake").mkdir(parents=True)
        (d / "fake" / "triggers.jsonl").write_text("not json\n", encoding="utf-8")
        cfg = {"claude": str(claude), "name": "board T5: work", "repos": ["https://github.com/o/r"], "model": "m",
               "env_id": "e", "text": "go", "poll": 1, "launch_file": str(d / "cloud-launches.json"), "queue_key": "T5"}
        (d / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(d / "run.json")], capture_output=True,
                           text=True, encoding="utf-8", timeout=120, env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), **FAST))
        events = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
        census = [e["census"] for e in events if e["type"] == "board.refusal"]
        self.assertEqual(len(census), 1)
        self.assertIn("error", census[0])
        self.assertFalse(events[-1]["is_error"], events[-1])


if __name__ == "__main__":
    unittest.main()

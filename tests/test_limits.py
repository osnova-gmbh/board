"""The account's usage limit (board/limits.py): a run or a decision that ends at it is nobody's question. The thread
waits for the reset and the board goes on by itself. No engine and no agent is ever run here.
Run:  python -I tests\\test_limits.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-limits-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, events, grants, limits, policy, runs, store, summaries, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
# these tests are about the wait for the reset: continuity stays off whatever the folder's board-settings.json says
# (on the live board it is on, and a run at the limit would move to the next engine instead; tests/test_continuity.py)
_setting = config.setting
config.setting = lambda name, default=None: {} if name == "continuity" else _setting(name, default)

DOT = chr(0xB7)                      # the middle dot the CLI puts between the two halves of its notice
NOTICE = f"You've hit your 5-hour limit {DOT} resets 4:30am (Europe/Berlin)"
ANSWER = ("Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: nothing\n"
          "GOAL REACHED: no\nCHECKPOINT: none\nOPTION: wire it | Wire it into the CLI")
GOOD = ("DECISION: continue\nREASON: local work inside the goal\n"
        "MESSAGE: Wire the parser into cli.py, then run pytest tests/test_cli.py and report.")
LATER = "2099-01-01T00:00:00Z"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def local(hour, minute=0, day=5):
    return time.mktime((2026, 12, day, hour, minute, 0, 0, 0, -1))


def as_local(z):
    """A board time stamp as (day, hour, minute) on this PC's clock."""
    lt = time.localtime(time.mktime(time.strptime(z, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone)
    return lt.tm_mday, lt.tm_hour, lt.tm_min


class Notices(unittest.TestCase):
    def test_a_limit_notice_names_when_it_resets(self):
        for text, when in [
            (NOTICE, "4:30am (Europe/Berlin)"),
            ("You've hit your usage limit. Upgrade to Pro or try again at Dec 10th, 2026 10:40 AM.", "Dec 10th, 2026 10:40 AM"),
            ("Claude usage limit reached. Your limit will reset at 3pm (Europe/Berlin).", "3pm (Europe/Berlin)"),
            ("5-hour limit reached - resets 11pm", "11pm"),
            ("You have reached your limit.", "unknown time"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(limits.notice(text), when)

    def test_a_report_that_talks_about_limits_is_no_notice(self):
        for text in ["", None, "Done. I raised the limit to 20.", ANSWER,
                     "The rate limit of the API was hit twice, so I added a retry with backoff and the tests pass now. " * 4,
                     "Added a test for the upload limit."]:
            with self.subTest(text=text):
                self.assertEqual(limits.notice(text), "")


class WhenToTryAgain(unittest.TestCase):
    def test_the_reset_time_is_a_time_of_day_on_this_pc(self):
        for when, now, want in [
            ("4:30am (Europe/Berlin)", local(2, 59), (5, 4, 31)),        # later today, plus the margin
            ("2am", local(23, 0), (6, 2, 1)),                             # tomorrow, when that is near
            ("16:30", local(12, 0), (5, 16, 31)),
            ("11pm", local(22, 0), (5, 23, 1)),
            ("Dec 10th, 2026 10:40 AM", local(12, 0), (10, 10, 41)),      # the day is named
        ]:
            with self.subTest(when=when):
                self.assertEqual(as_local(limits.until(when, now)), want)

    def test_a_time_that_has_only_just_passed_means_now(self):
        self.assertEqual(as_local(limits.until("4:30am", local(4, 31))), (5, 4, 32))

    def test_no_usable_time_means_a_later_try(self):
        for when, now in [("unknown time", local(12, 0)), ("", local(12, 0)), ("13pm", local(12, 0)),
                          ("9am", local(10, 0)),                          # passed hours ago, and tomorrow is far
                          ("Dec 1st, 2026 10:40 AM", local(12, 0))]:      # a day that is over
            with self.subTest(when=when):
                self.assertEqual(as_local(limits.until(when, now)), (5, time.localtime(now).tm_hour, 30))


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off"}
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        decisions._again.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.engine_calls = [], []
        self._start, self._tail, self._engine, self._who = runs.start_run, runs.tail, decider.ENGINE, agents.agents_engine
        runs.start_run = lambda tid, msg: self.started.append(msg)
        summaries.summarize = lambda msg: None
        self.reply = ("", {"usage_limit": "4:30am (Europe/Berlin)", "error": "usage limit"})
        decider.ENGINE = self.fake_engine
        agents.agents_engine = lambda: "claude"
        config.SLEEP = lambda s: None
        for tid in ("T1", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "make the parser work", "cwd": str(TMP),
                                           "driver": "board", "status": "working", "run": "running", "options": [],
                                           "needs": "", "runId": "r1"}
        self.t = store.state["threads"]["T1"]

    def tearDown(self):
        policy.FORCED = None
        runs.start_run, runs.tail, decider.ENGINE, agents.agents_engine = self._start, self._tail, self._engine, self._who

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return self.reply

    def message(self, text="Wire the parser into cli.py.", **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": text, "at": stamp(60), "state": "running",
             "startedAt": stamp(60), **kw}
        store.state["messages"].append(m)
        return m

    def run_ends(self, msg, result, tid="T1"):
        """The agent's run ends with this text as its result."""
        runs.tail = lambda path, pid: iter([json.dumps({"type": "result", "result": result, "is_error": True,
                                                        "total_cost_usd": 0.0035})])
        store.procs[tid] = object()
        runs.read_run(tid, msg, 0, TMP / "none.jsonl")

    def kinds(self, tid="T1"):
        return [d["decision"] for d in store.recent_decisions(tid, n=999)]

    def wait(self):
        end = time.time() + 10
        while decisions._again and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(decisions._again)


class ARunAtTheLimit(Base):
    def test_it_is_nobodys_question_and_the_thread_waits_for_the_reset(self):
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((msg["state"], msg["limit"], msg["answer"]), ("failed", "4:30am (Europe/Berlin)", NOTICE))
        self.assertEqual(self.engine_calls, [], "the notice is no answer: the engine is not asked about it")
        self.assertEqual((self.t["status"], self.t["needs"], self.t.get("complete")), ("need", "", False))
        self.assertEqual(self.t["parked"]["on"], "outside")
        self.assertIn("usage limit", self.t["parked"]["why"])
        self.assertIn("4:30am", self.t["parked"]["why"])
        self.assertIn("Nothing for you to do", self.t["parked"]["why"])
        self.assertEqual((self.t["limit"]["what"], self.t["limit"]["msg"]), ("run", msg["id"]))
        self.assertEqual(self.kinds(), ["limit-wait"])
        self.assertEqual(events.events_box()["pending"], [], "the orchestrator is not told: nothing is asked")
        self.assertFalse(any(o.get("rec") for o in self.t["options"]), "no button is recommended")

    def test_the_same_message_starts_again_once_the_reset_time_has_come(self):
        msg = self.message(by_orch=True, orch_kind="continue")
        grants.orchestrator_sent(self.t, msg["id"], ["merge-pr"])
        self.run_ends(msg, NOTICE)
        self.assertEqual(limits.resume_due(stamp()), [], "not before the reset")
        self.assertEqual(self.started, [])
        self.assertEqual(limits.resume_due(LATER), ["T1"])
        self.assertEqual(self.started, [msg])
        self.assertEqual(msg["state"], "queued")
        self.assertFalse({"limit", "answer", "answeredAt", "cost"} & set(msg))
        self.assertNotIn("limit", self.t)
        self.assertEqual(self.kinds(), ["limit-wait", "limit-over"])
        # the go-ahead the message carried is still the message's: the new run gets it
        grants.run_started(self.t, msg, "r2")
        self.assertEqual(grants.current(self.t, "r2").get("merge-pr"), "orchestrator")
        self.assertEqual(limits.resume_due(LATER), [], "once")

    def test_a_second_run_at_the_limit_waits_again(self):
        msg = self.message()
        self.run_ends(msg, NOTICE)
        limits.resume_due(LATER)
        msg["state"] = "running"
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["limit"]["msg"], msg["id"])
        self.assertEqual(self.t["parked"]["on"], "outside")
        self.assertEqual(self.kinds(), ["limit-wait", "limit-over", "limit-wait"])

    def test_what_is_queued_behind_it_waits_its_turn(self):
        msg = self.message()
        nxt = self.message("Then update the README.", state="queued")
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.started, [], "it would end at the limit too")
        self.assertEqual(limits.resume_due(LATER), ["T1"])
        self.assertEqual(self.started, [msg], "the message that hit the limit goes first")
        self.assertEqual(nxt["state"], "queued")

    def test_when_the_user_goes_on_themselves_the_wait_is_off(self):
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.message("Never mind, do the README first.", state="answered", answer=ANSWER)
        self.assertEqual(limits.resume_due(LATER), [])
        self.assertEqual(self.started, [])
        self.assertNotIn("limit", self.t)
        self.assertEqual(msg["state"], "failed", "the old run stays as it ended")

    def test_a_run_in_progress_is_not_restarted(self):
        msg = self.message()
        self.run_ends(msg, NOTICE)
        store.procs["T1"] = object()
        self.assertEqual(limits.resume_due(LATER), [])
        self.assertEqual(self.started, [])

    def test_an_ordinary_answer_is_decided_as_ever(self):
        msg = self.message()
        self.reply = (GOOD, {"secs": 0.1})
        self.run_ends(msg, ANSWER)
        end = time.time() + 10
        while not self.started and time.time() < end:
            time.sleep(0.02)
        self.assertEqual(msg["state"], "answered")
        self.assertNotIn("limit", self.t)
        self.assertEqual(len(self.engine_calls), 1)
        self.assertEqual(self.started[0]["text"][:30], "Orchestrator: Wire the parser ")

    def test_a_codex_run_that_fails_at_its_limit_waits_the_same_way(self):
        # the reset Codex names is three days from today, so the test holds whatever the date is
        day = time.localtime(time.time() + 3 * 86400)
        reset = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 10, 40, 0, 0, 0, -1))
        when = f"{'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[day.tm_mon - 1]} {day.tm_mday}th, {day.tm_year} 10:40 AM"
        log = TMP / "codex-run.jsonl"
        log.write_text(json.dumps({"type": "error", "message": "You've hit your usage limit. Upgrade to Pro or try again "
                                                               f"at {when}."}) + chr(10), encoding="utf-8")
        msg = self.message()
        self.t["log"] = str(log)
        runs.tail = lambda path, pid: iter([])       # the run ended without an answer
        store.procs["T1"] = object()
        runs.read_run("T1", msg, 0, log)
        self.assertEqual((msg["state"], msg["limit"]), ("failed", when))
        self.assertEqual((self.t["needs"], self.t["parked"]["on"]), ("", "outside"))
        self.assertIn(when, self.t["parked"]["why"])
        self.assertEqual(self.t["limit"]["until"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset + limits.MARGIN_SECS)))
        self.assertEqual(limits.resume_due(LATER), ["T1"])
        self.assertEqual(self.started, [msg])

    def test_the_orchestrators_own_thread_and_reviews_are_left_as_they_were(self):
        msg = {"id": "o1", "thread": "ORCH", "text": "events", "at": stamp(60), "state": "running"}
        store.state["messages"].append(msg)
        self.run_ends(msg, NOTICE, tid="ORCH")
        self.assertEqual(msg["state"], "failed")
        self.assertNotIn("limit", store.state["threads"]["ORCH"])
        self.assertNotIn("parked", store.state["threads"]["ORCH"])


class ADecisionAtTheLimit(Base):
    def answered(self):
        self.t["run"] = "idle"
        return self.message(state="answered", answer=ANSWER, answeredAt=stamp(0), cost=0.1)

    def decide(self, msg):
        self.t["deciding"] = True
        return decisions.decide_next("T1", msg, textrules.parse_summary(msg["answer"]))

    def test_the_thread_waits_for_the_reset_instead_of_asking(self):
        msg = self.answered()
        self.assertEqual(self.decide(msg), "limit-wait")
        self.assertEqual(len(self.engine_calls), 1, "asking again can't help before the reset")
        self.assertEqual((self.t["status"], self.t["needs"]), ("need", ""))
        self.assertEqual(self.t["parked"]["on"], "outside")
        self.assertIn("usage limit", self.t["parked"]["why"])
        self.assertEqual((self.t["limit"]["what"], self.t["limit"]["msg"]), ("decision", msg["id"]))
        self.assertNotIn("engine-failed", self.kinds())
        self.assertIn("limit-wait", self.kinds())
        self.assertEqual(events.events_box()["pending"], [])

    def test_it_is_decided_again_once_the_reset_time_has_come(self):
        msg = self.answered()
        self.decide(msg)
        self.assertEqual(limits.resume_due(stamp()), [])
        self.reply = (GOOD, {"secs": 0.1})
        self.assertEqual(limits.resume_due(LATER), ["T1"])
        self.wait()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0]["text"][:30], "Orchestrator: Wire the parser ")
        self.assertNotIn("limit", self.t)
        self.assertEqual(msg["state"], "answered")

    def test_still_at_the_limit_it_waits_again(self):
        msg = self.answered()
        self.decide(msg)
        self.assertEqual(limits.resume_due(LATER), ["T1"])
        self.wait()
        self.assertEqual(self.started, [])
        self.assertEqual(self.t["limit"]["what"], "decision")
        self.assertEqual(self.t["parked"]["on"], "outside")
        self.assertEqual(len(self.engine_calls), 2)

    def test_a_thread_that_is_busy_when_its_time_comes_is_looked_at_again_soon(self):
        msg = self.answered()
        self.decide(msg)
        self.t["deciding"] = True                    # e.g. a decision asked for by the user is under way
        self.assertEqual(limits.resume_due(LATER), [])
        self.assertEqual(self.t["limit"]["msg"], msg["id"], "the wait is kept")
        self.assertGreater(self.t["limit"]["until"], stamp())
        self.assertEqual(len(self.engine_calls), 1)

    def test_the_cli_notice_is_read_as_the_limit_not_as_a_crash(self):
        class Gone:
            returncode = 1
            stdout = json.dumps({"type": "result", "is_error": True, "result": NOTICE, "total_cost_usd": 0})
            stderr = ""
        import subprocess
        real, config.CLAUDE = subprocess.run, sys.executable
        subprocess.run = lambda *a, **k: Gone()
        try:
            text, info = decider.run_engine_claude("prompt", str(TMP))
        finally:
            subprocess.run = real
        self.assertEqual(text, "")
        self.assertEqual((info["error"], info["usage_limit"]), ("usage limit", "4:30am (Europe/Berlin)"))
        self.assertEqual(decider.engine_failure(text, info), "usage limit")


if __name__ == "__main__":
    unittest.main()

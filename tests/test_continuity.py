"""Continuity (board/continuity.py): each engine's account notices are read as such, from real samples, and a run
that ends at one moves to the next engine of the user's order for its kind of thread: work threads, the
orchestrator, reviews, probes, cloud threads; the decision engine follows its own order; a moved thread can go back
after the reset; the row and the stats show the moves. No engine and no agent is ever run here.
Run:  python -I tests\\test_continuity.py
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-continuity-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, cloud, cloudturns, config, continuity, decider, decisions, events, limits, ownbranches, probes, reviews, runs, stats,
                   store, summaries, threads, usage)
from board import status as status_mod
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

FIXTURES = HERE / "tests" / "fixtures" / "continuity"
CHECKS = FIXTURES / "checks"
REAL_START = runs.start_run          # (the tests below stub it; ReadOnly starts runs up to their spawn)
REAL_OWNBRANCHES_OF = ownbranches.of
DOT = chr(0xB7)
NOTICE = f"You've hit your 5-hour limit {DOT} resets 4:30am (Europe/Berlin)"
GOOD = "DECISION: continue\nREASON: local work inside the goal\nMESSAGE: Wire the parser into cli.py and report."
AUTH_TIMEOUT = "Error: authentication required. Run 'agy' to log in, then retry. error: authentication failed or timed out"


def fixtures():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIXTURES.glob("*.json"))}


def stamp(ahead_s=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead_s))


class Detection(unittest.TestCase):
    def test_every_engine_has_a_fixture_for_running_out(self):
        have = {(f["engine"], f["kind"]) for f in fixtures().values()}
        for engine, kind in (("claude", "limit"), ("cloud", "limit"), ("codex", "limit"), ("pi", "quota"),
                             ("antigravity", "limit"), ("codex", "model"), ("pi", "model")):
            self.assertIn((engine, kind), have)

    def test_each_fixture_is_read_as_its_kind(self):
        for name, f in fixtures().items():
            with self.subTest(name):
                self.assertEqual(continuity.classify(f["engine"], f["text"]).get("kind", ""), f["kind"])

    def test_a_notice_is_one_engines_own(self):
        self.assertEqual(continuity.classify("claude", fixtures()["pi-quota"]["text"]), {})

    def test_antigravity_auth_timeout_is_no_account_notice(self):
        for engine in ("antigravity", "cloud:antigravity", "antigravity-cloud"):
            for notice in (AUTH_TIMEOUT, "Refresh timed out.\nAuthentication required. Please sign in."):
                with self.subTest(engine=engine, notice=notice):
                    self.assertEqual(continuity.classify(engine, notice), {})
            self.assertEqual(continuity.classify(engine, "Authentication required. Please sign in.")["kind"], "auth")

    def test_the_reset_is_kept(self):
        self.assertEqual(continuity.classify("codex", fixtures()["codex-limit"]["text"])["when"], "Dec 10th, 2026 10:40 AM")
        self.assertTrue(continuity.classify("pi", fixtures()["pi-limit"]["text"])["until"] > store.now())
        self.assertEqual(continuity.classify("claude", NOTICE)["when"], "4:30am (Europe/Berlin)")

    def test_a_long_report_is_never_a_notice(self):
        self.assertEqual(continuity.classify("claude", NOTICE + " and more" * 100), {})

    def test_codex_errors_are_read_from_its_log_with_the_api_error_inside(self):
        # the shape of Codex's own lines on 11 Dec: an error event whose message is the API's JSON error
        inner = json.dumps({"type": "error", "status": 400, "error": {"type": "invalid_request_error", "message":
                            fixtures()["codex-model"]["text"], "code": "model_not_found"}})
        log = TMP / "codex-model.jsonl"
        log.write_text("\n".join([json.dumps({"type": "turn.started"}), json.dumps({"type": "error", "message": inner}),
                                  json.dumps({"type": "turn.failed", "error": {"message": inner}})]) + "\n", encoding="utf-8")
        self.assertEqual(continuity.from_log("codex", str(log))["kind"], "model")
        self.assertEqual(continuity.from_log("codex", str(TMP / "missing.jsonl")), {})


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.flush(cache=False)
        store.procs.clear()
        shutil.rmtree(TMP / "transcripts", ignore_errors=True)
        # the model pre-check reads fixtures, never this PC's Codex model list or Pi's sign-ins
        for name, value in (("CODEX_MODELS", CHECKS / "codex-models-cache.json"), ("PI_AUTH", CHECKS / "pi-auth-names.json")):
            self.addCleanup(setattr, continuity, name, getattr(continuity, name))
            setattr(continuity, name, value)
        continuity._checked.clear()
        self.addCleanup(continuity._checked.clear)
        self.t = self.thread("T1")
        self.started = []
        self.handbacks = []
        self.own = frozenset()
        self.cfg = {"enabled": True, "order": {"work": ["claude", "codex", "pi"], "orch": ["claude", "codex"],
                                               "review": ["claude", "codex"], "probe": ["claude", "codex"],
                                               "decider": ["claude", "codex"]},
                    "wait_minutes": 0, "return": "stay"}
        self.decided = []
        # a finished run's answer goes to the decision engine in a thread of its own: recorded here, never run. The
        # real engine called the agent CLIs and, done before a test's checks, could start a run of its own
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg))),
                                (decisions, "decide_next", lambda tid, msg, summ: self.decided.append((tid, msg["id"]))),
                                (summaries, "summarize", lambda msg: None),     # its summary is a model run too: skipped
                                (agents, "engine_missing", lambda e: ""),
                                (ownbranches, "of", lambda tid: self.own),
                                (probes, "probe_handback", lambda *a: self.handbacks.append(a) or (None, None)),
                                (config, "setting", lambda name, default=None: self.cfg if name == "continuity" else default)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)

    def thread(self, tid, **kw):
        t = {"title": "fix the parser", "goal": "parser tests pass", "cwd": str(TMP), "engine": "claude", "ccid": "",
             "status": "working", "run": "running", "options": [], **kw}
        store.state["threads"][tid] = t
        return t

    def message(self, tid="T1", text="Fix the parser.", **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": tid, "text": text, "at": store.now(),
             "state": "running", "startedAt": store.now(), **kw}
        store.state["messages"].append(m)
        return m

    def run_ends(self, msg, result, tid="T1", is_error=True):
        runs.tail = lambda path, pid: iter([json.dumps({"type": "result", "result": result, "is_error": is_error})])
        store.procs[tid] = object()
        runs.read_run(tid, msg, 0, TMP / f"{tid}-run1.jsonl")

    def decisions(self, tid="T1"):
        return [d["decision"] for d in store.recent_decisions(tid, n=200)]


class RepairAndAccountRecovery(unittest.TestCase):
    """Real selection, moves and persistence; cloud readiness is supplied as the caller's snapshot."""

    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        settings_file = TMP / "recovery-settings.json"
        settings_file.write_text(json.dumps({"continuity": {
            "enabled": True, "wait_minutes": 0,
            "order": {"work": ["antigravity", "codex", "claude", "pi"]}
        }}), encoding="utf-8")
        self.addCleanup(setattr, config, "SETTINGS_FILE", config.SETTINGS_FILE)
        config.SETTINGS_FILE = settings_file
        self.t = {"title": "repair parser", "engine": "claude", "cloud": True, "cloudProvider": "claude",
                  "cloudSid": "old-session", "status": "working", "run": "idle", "adoptedPr": {"number": 7},
                  "branch": "fix/parser"}
        self.msg = {"id": "repair-message", "thread": "repair", "text": "Repair the parser", "state": "failed"}
        store.state["threads"]["repair"] = self.t
        store.state["messages"].append(self.msg)
        self.reset = stamp(3 * 86400)
        continuity.mark_out({"engine": "antigravity", "kind": "limit", "until": self.reset})
        self.sig = {"engine": "claude", "kind": "limit", "until": self.reset}

    def test_cloud_repair_moves_with_handover_and_requeues_its_message(self):
        self.assertTrue(continuity.failover("repair", self.t, self.msg, self.sig,
                                            available_cloud={"claude", "codex", "antigravity"}))
        self.assertEqual((self.t["engine"], self.t["cloudProvider"], self.t["cloud"]), ("codex", "codex", True))
        self.assertNotIn("cloudSid", self.t)
        self.assertEqual(self.t["adoptedPr"], {"number": 7})
        self.assertIn("claude ended at its usage limit", self.t["handoverNote"])
        self.assertIn("git fetch origin fix/parser", self.t["handoverNote"])
        self.assertEqual((self.msg["state"], self.msg["failoverFrom"]), ("queued", "claude"))

    def test_cloud_repair_waits_when_only_paid_or_local_engines_are_in(self):
        for ready in ({"claude"}, {"claude", "codex", "antigravity"}):
            with self.subTest(ready=ready):
                if "codex" in ready:
                    continuity.mark_out({"engine": "codex", "kind": "limit", "until": self.reset})
                self.assertFalse(continuity.failover("repair", self.t, self.msg, self.sig, available_cloud=ready))
                self.assertEqual((self.t["engine"], self.t["cloudProvider"], self.t["cloud"]), ("claude", "claude", True))
                self.assertEqual(continuity.rehome_one("repair", self.t, available_cloud=ready), {})
                self.assertEqual(self.msg["state"], "failed")

    def test_idle_cloud_repair_rehomes_its_waiting_message(self):
        continuity.mark_out(self.sig)
        self.msg["state"] = "queued"
        moved = continuity.rehome_one("repair", self.t, available_cloud={"codex", "claude"})
        self.assertTrue(moved["start"])
        self.assertIs(moved["msg"], self.msg)
        self.assertEqual((self.t["engine"], self.t["cloudProvider"], self.t["cloud"]), ("codex", "codex", True))
        self.assertIn("claude ended at its usage limit", self.t["handoverNote"])
        self.assertEqual(self.msg["state"], "queued")

    def test_local_repair_keeps_its_engine(self):
        self.t.pop("cloud")
        self.assertFalse(continuity.failover("repair", self.t, self.msg, self.sig, available_cloud={"codex"}))
        continuity.mark_out(self.sig)
        self.assertEqual(continuity.rehome_one("repair", self.t, available_cloud={"codex"}), {})
        self.assertEqual(self.t["engine"], "claude")

    def choices(self):
        return (continuity.next_engine(self.t, "claude", cloud_only=True, available_cloud={"codex"}),
                continuity.rehome_target(self.t, "claude", before=self.reset, cloud_only=True,
                                         available_cloud={"codex"}))

    def test_cleared_account_retires_old_exclusions_across_saved_state_reload(self):
        record = {"from": "cloud:codex", "to": "claude", "until": self.reset, "at": stamp(-60)}
        self.t["failovers"] = [record]
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": self.reset})
        self.assertEqual(self.choices(), ("", ("", "")))
        self.assertFalse(continuity.clear("codex", started_gen=0))
        self.assertNotIn("clearedAt", record)
        self.assertEqual(self.choices(), ("", ("", "")))
        self.assertTrue(continuity.clear("cloud:codex"))
        self.assertNotIn("codex", store.state["accounts"])
        self.assertEqual(record["until"], self.reset)
        self.assertEqual(self.choices(), ("codex", ("codex", "")))
        store.flush(cache=False)
        store.state.clear()
        store.state.update(store.load())
        self.t = store.state["threads"]["repair"]
        self.assertEqual(self.choices(), ("codex", ("codex", "")))
        # A later outage and a later departure remain excluded, even after an earlier recovery.
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": self.reset})
        self.t["failovers"].append({"from": "codex", "until": self.reset, "at": store.now()})
        self.assertEqual(self.choices(), ("", ("", "")))

    def test_clear_without_an_account_entry_preserves_thread_exclusions(self):
        self.t["failovers"] = [{"from": "codex", "until": self.reset, "at": stamp(-60)}]
        self.assertFalse(continuity.clear("codex"))
        self.assertEqual(self.choices(), ("", ("", "")))


class WorkThreads(Base):
    maxDiff = None                      # a run started by mistake is shown whole

    def test_a_claude_limit_moves_the_thread_to_codex_and_starts_the_same_message(self):
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((self.t["engine"], self.t["model"]), ("codex", ""))
        self.assertEqual(self.started, [("T1", msg)])
        self.assertEqual(msg["failoverFrom"], "claude")
        self.assertNotIn("limit", self.t)
        self.assertEqual(continuity.row_note(self.t), "moved from claude to codex: usage limit")
        self.assertEqual(continuity.count(store.state), {"claude>codex": 1})
        self.assertIn("failover", self.decisions())
        self.assertTrue(continuity.is_out("claude"))         # out for every thread now, until its reset
        self.assertTrue(continuity.is_out("cloud"))          # (a cloud session spends the same account)

    def test_the_orchestrator_hears_once_per_engine_going_out(self):
        sent = []
        self.addCleanup(setattr, events, "record_event", events.record_event)
        events.record_event = lambda tid, kind, line, level=None, **kw: sent.append((tid, kind, line)) or True
        for tid in ("T1", "T2"):
            t = self.thread(tid) if tid != "T1" else self.t
            msg = self.message(tid)
            self.run_ends(msg, NOTICE, tid=tid)
            self.assertEqual(t["engine"], "codex")
        self.assertEqual(len([s for s in sent if "claude is out" in s[2]]), 1, sent)

    def test_the_next_run_reads_why_and_the_history_once(self):
        first = self.message(text="Make the parser accept empty lines.")
        first.update(state="answered", answer="Parser accepts empty lines now.\nDONE: parser fixed")
        continuity.record_turn("T1", first, "claude", "r0")
        msg = self.message(text="Now wire it into the CLI.")
        self.run_ends(msg, NOTICE)
        text = runs.opening("T1", msg)
        self.assertIn("claude ended at its usage limit", text)
        self.assertIn("Make the parser accept empty lines.", text)        # the user's messages
        self.assertIn("Parser accepts empty lines now.", text)            # the transcript's turns
        self.assertIn("Now wire it into the CLI.", text)
        self.assertNotIn("usage limit", runs.opening("T1", msg))          # once
        turns = continuity.transcript("T1")
        self.assertEqual([r["engine"] for r in turns], ["claude", "claude"])
        self.assertEqual(turns[-1].get("account"), "limit")

    def test_an_ordinary_answer_that_mentions_a_login_is_an_answer(self):
        # review finding, 12 Dec: a short answer naming /login was marked failed and run again, even with continuity off
        text = json.loads((CHECKS / "answer-mentions-login.json").read_text(encoding="utf-8"))["text"]
        self.assertEqual(continuity.classify("claude", text)["kind"], "auth")     # the words alone look like one
        for on in (False, True):
            with self.subTest(continuity=on):
                self.cfg["enabled"] = on
                self.t.update(engine="claude", run="running")
                msg = self.message()
                self.run_ends(msg, text, is_error=False)
                self.assertEqual(msg["state"], "answered")
                self.assertNotIn("account", msg)
                self.assertNotIn("limit", msg)
                self.assertEqual((self.t["engine"], self.started), ("claude", []))
                self.assertIn(("T1", msg["id"]), self.decided)             # decided as an answer, like any other
                self.assertFalse(continuity.is_out("claude"))
        # the same words from a Pi run that ended on its model's error are the sign-in failing (off: it stays marked)
        self.cfg["enabled"] = False
        self.t.update(engine="pi", run="running")
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: Provided authentication token is expired.", is_error=False)
        self.assertEqual(msg.get("account"), "auth")

    def test_a_reset_within_the_wait_is_waited_for(self):
        self.cfg["wait_minutes"] = 24 * 60
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((self.t["engine"], self.started), ("claude", []))
        self.assertIn("limit", self.t)

    def test_turned_off_it_waits_as_before(self):
        self.cfg["enabled"] = False
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((self.t["engine"], self.started), ("claude", []))
        self.assertIn("limit", self.t)
        self.assertNotIn("accounts", store.state)

    def test_when_every_other_engine_is_out_it_waits(self):
        self.t["engine"] = "pi"
        for e in ("claude", "codex"):
            continuity.mark_out({"engine": e, "kind": "limit", "until": stamp(3600)})
        msg = self.message()
        self.run_ends(msg, fixtures()["pi-limit"]["text"])
        self.assertEqual((self.t["engine"], self.started), ("pi", []))
        self.assertIn("limit", self.t)

    def test_an_engine_another_thread_found_out_is_skipped(self):
        continuity.mark_out({"engine": "codex", "kind": "quota", "until": ""})
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "pi")

    def test_a_notice_without_a_reset_keeps_the_reset_already_known(self):
        """The end-to-end check: a run's notice named the reset (in 3 minutes), then the decision engine met the same
        limit and said no time. The mark stayed 30 minutes from then on, so the thread came back late."""
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(180)})
        known = store.state["accounts"]["claude"]["until"]
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": ""})
        self.assertEqual(store.state["accounts"]["claude"]["until"], known)
        continuity.clear("claude")
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": ""})     # nothing known: the usual guess
        self.assertGreater(store.state["accounts"]["claude"]["until"], stamp(1000))

    def test_a_working_run_brings_its_engine_back_in(self):
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(3600)})
        msg = self.message()
        self.run_ends(msg, "Fixed it.\nDONE: fixed\nLEFT: nothing")
        self.assertFalse(continuity.is_out("claude"))

    def test_a_spent_pi_quota_moves_on_too(self):
        self.cfg["order"]["work"] = ["pi", "codex"]
        self.t["engine"] = "pi"
        msg = self.message()
        self.run_ends(msg, fixtures()["pi-quota"]["text"])
        self.assertEqual(self.t["engine"], "codex")
        self.assertEqual(continuity.row_note(self.t), "moved from pi to codex: quota spent")

    def test_a_refused_model_moves_on_too(self):
        self.cfg["order"]["work"] = ["pi", "claude"]
        self.t["engine"] = "pi"
        msg = self.message()
        self.run_ends(msg, fixtures()["pi-model"]["text"])
        self.assertEqual(continuity.row_note(self.t), "moved from pi to claude: model refused")

    def test_a_paid_engine_over_its_cost_cap_is_skipped(self):
        self.cfg["order"]["work"] = ["claude", "pi", "codex"]
        self.cfg["cost_caps_usd"] = {"pi": {"per_thread": 5, "per_day": 20}}
        ledger = {"r1": {"thread": "T1", "engine": "pi", "cost": 5.2, "at": time.time() - 60}}
        self.addCleanup(setattr, usage, "load", usage.load)
        usage.load = lambda path=None: (ledger, True)
        self.assertIn("per thread", continuity.over_cap("pi", "T1"))
        self.assertEqual(continuity.over_cap("pi", "T2"), "")
        ledger["r2"] = {"thread": "T9", "engine": "pi", "cost": 15.0, "at": time.time() - 60}
        self.assertIn("per day", continuity.over_cap("pi", "T2"))
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "codex")

    def test_the_work_in_progress_is_committed_on_the_threads_own_branch(self):
        repo = pathlib.Path(tempfile.mkdtemp(prefix="wip-", dir=TMP))
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout
        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "test")
        git("commit", "-q", "--allow-empty", "-m", "start")
        git("checkout", "-q", "-b", "fix/parser")
        (repo / "parser.py").write_text("x = 1\n", encoding="utf-8")
        self.t["cwd"] = str(repo)
        self.own = frozenset({"fix/parser"})
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertIn("wip: fix the parser (cut off: usage limit)", git("log", "-1", "--format=%s"))
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertIn("committed on the thread's branch", runs.opening("T1", msg))
        # on main (or any branch that isn't the thread's own) nothing is committed
        git("checkout", "-q", "main")
        (repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        self.t.update(engine="claude", run="running")
        self.cfg["order"]["work"] = ["claude", "pi"]
        msg2 = self.message()
        self.run_ends(msg2, NOTICE)
        self.assertIn("other.py", git("status", "--porcelain"))


class BoardRuns(Base):
    def test_the_orchestrator_moves_by_its_own_order(self):
        orch = self.thread("ORCH")
        msg = self.message("ORCH", "What is open?")
        self.run_ends(msg, NOTICE, tid="ORCH")
        self.assertEqual(orch["engine"], "codex")
        self.assertEqual(self.started, [("ORCH", msg)])

    def test_without_an_order_of_its_own_the_orchestrator_fails_as_before(self):
        del self.cfg["order"]["orch"]
        orch = self.thread("ORCH")
        msg = self.message("ORCH", "What is open?")
        self.run_ends(msg, NOTICE, tid="ORCH")
        self.assertEqual((orch["engine"], msg["state"]), ("claude", "failed"))

    def test_a_review_moves_and_is_not_closed(self):
        rv = self.thread("T2", kind="review", reviewOf="T1", reviewKind="quality")
        msg = self.message("T2", "Independent quality review of T1", review="quality")
        self.run_ends(msg, NOTICE, tid="T2")
        self.assertEqual(rv["engine"], "codex")
        self.assertFalse(rv.get("reviewDone"))
        self.assertNotEqual(rv.get("status"), "done")
        self.assertEqual(self.started, [("T2", msg)])

    def test_a_probe_moves_and_hands_nothing_back(self):
        pr = self.thread("T3", kind="probe")
        msg = self.message("T3", "Find where the parser is called.")
        self.run_ends(msg, NOTICE, tid="T3")
        self.assertEqual(pr["engine"], "codex")
        self.assertEqual(self.handbacks, [])

    def test_the_last_engine_of_the_decider_order_is_asked_last_whichever_ran_out(self):
        # the user, 13 Dec: Pi answers decisions after Codex and Claude
        self.cfg["order"]["decider"] = ["claude", "codex", "pi"]
        self.assertEqual(continuity.decider_chain("claude"), ["codex", "pi"])
        self.assertEqual(continuity.decider_chain("codex"), ["claude", "pi"])
        self.assertEqual(continuity.decider_chain("pi"), ["claude", "codex"])
        self.cfg["order"]["decider"] = ["codex", "claude", "pi"]
        self.assertEqual(continuity.decider_chain("claude"), ["codex", "pi"])

    def test_the_decision_engine_follows_its_order(self):
        self.addCleanup(setattr, agents, "agents_engine", agents.agents_engine)
        agents.agents_engine = lambda: "claude"
        self.addCleanup(setattr, decider, "ENGINE", decider.ENGINE)
        decider.ENGINE = lambda prompt, cwd: ("", {"usage_limit": "4:30am", "error": "usage limit"})
        asked = []
        self.addCleanup(setattr, decider, "FALLBACKS", decider.FALLBACKS)
        decider.FALLBACKS = {"codex": lambda prompt, cwd: (asked.append("codex") or GOOD, {})}
        msg = self.message()
        dec, _, why, _ = decider.ask_engine("T1", msg, "decide", str(TMP), store.now())
        self.assertEqual((why, dec.get("decision"), asked), ("", "continue", ["codex"]))
        self.assertTrue(continuity.is_out("claude"))
        self.assertIn("engine-fallback", self.decisions())
        # off: Claude at its limit has nothing after it, as before
        self.cfg["enabled"] = False
        asked.clear()
        _, _, why, _ = decider.ask_engine("T1", msg, "decide", str(TMP), store.now())
        self.assertEqual((why, asked), ("usage limit", []))
        self.assertEqual(continuity.decider_chain("codex"), ["claude"])


class Cloud(Base):
    def test_a_legacy_cloud_thread_at_the_limit_stays_in_cloud_from_its_pushed_branch(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.t.update(cloud=True, cloudSid="session_1", cloudUrl="https://claude.ai/code/session_1")
        self.own = frozenset({"main", "feat/parser"})
        msg = self.message()
        self.run_ends(msg, fixtures()["cloud-limit"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("codex", "codex"))
        self.assertNotIn("cloudSid", self.t)
        self.assertNotIn("cloudUrl", self.t)
        self.assertEqual(self.t["movedFrom"]["from"], "claude")
        self.assertEqual(self.t["movedFrom"]["to"], "codex")
        self.assertTrue(self.t["movedFrom"]["cloud"])
        self.assertEqual(self.t["movedFrom"]["branch"], "feat/parser")
        self.assertTrue(continuity.is_out("claude"))
        text = runs.opening("T1", msg)
        self.assertIn("git fetch origin feat/parser", text)
        self.assertEqual(self.started, [("T1", msg)])
        # Legacy cloud session (including a cloud probe) must never fall back to local PC or paid Pi when no cloud target exists
        for idx, extra in enumerate(({}, {"kind": "probe", "mode": "plan"})):
            with self.subTest(extra=extra):
                self._stub_cloud_providers(codex="codex cloud unavailable", antigravity="agy cloud unavailable", claude="")
                store.state.pop("accounts", None)
                self.started.clear()
                self.cfg["order"]["work"] = ["claude", "codex", "pi"]
                self.cfg["order"]["probe"] = ["claude", "codex", "pi"]
                tid = f"TL{idx}"
                t_legacy = self.thread(tid, engine="claude", cloud=True, cloudSid="legacy_sid",
                                       cloudUrl="https://claude.ai/code/legacy_sid", **extra)
                msg_legacy = self.message(tid)
                self.run_ends(msg_legacy, fixtures()["cloud-limit"]["text"], tid=tid)
                self.assertTrue(t_legacy["cloud"])
                self.assertEqual(t_legacy["engine"], "claude")
                self.assertEqual(t_legacy["cloudSid"], "legacy_sid")
                self.assertNotIn("cloudProvider", t_legacy)
                self.assertEqual(self.started, [])

    def test_every_cloud_message_says_to_push_at_every_report(self) -> None:
        cfg = cloud.run_config("T1", self.t, "Fix the parser.")
        self.assertIn(cloud.PUSH_RULE, cfg["text"])

    def test_every_cloud_message_says_no_attribution_lines(self) -> None:
        cfg = cloud.run_config("T1", self.t, "Fix the parser.")
        self.assertIn(cloud.ATTRIBUTION_RULE, cfg["text"])

    def _stub_cloud_providers(self, **missing: str) -> None:
        from board.engines import antigravity_cloud, codex_cloud
        for mod, key in ((codex_cloud, "codex"), (antigravity_cloud, "antigravity")):
            reason = missing.get(key, "")
            self.addCleanup(setattr, mod, "missing", mod.missing)
            mod.missing = lambda _m=reason: _m
        if "claude" in missing:
            reason = missing["claude"]
            prev = agents.engine_missing
            self.addCleanup(setattr, agents, "engine_missing", prev)
            agents.engine_missing = lambda e, _m=reason, _p=prev: _m if e == "claude" else _p(e)

    def test_codex_cloud_limit_fails_over_to_antigravity_cloud_with_clean_isolation(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["codex", "antigravity", "claude", "pi"]
        self.t.update(
            engine="codex", model="gpt-6.1-sol", cloud=True, cloudProvider="codex",
            cloudSid="codex-session-1", cloudPick="gpt-6.1-sol", cloudModel="gpt-6.1-sol",
            cloudEnv="env-codex-1", cloudSessionEnv="env-codex-1", cloudUrl="https://chatgpt.com/codex/s1",
        )
        self.own = frozenset({"main", "feat/t713-codex"})
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit-credits"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("antigravity", "antigravity"))
        self.assertEqual(self.t["model"], config.agy_model({"size": self.t.get("size")}))
        for stale in ("cloudSid", "cloudPick", "cloudModel", "cloudEnv", "cloudSessionEnv", "cloudUrl"):
            self.assertNotIn(stale, self.t)
        self.assertTrue(continuity.is_out("codex"))
        self.assertFalse(continuity.is_out("claude"))
        self.assertEqual(self.t["movedFrom"]["from"], "codex")
        self.assertEqual(self.t["movedFrom"]["to"], "antigravity")
        self.assertEqual(self.t["movedFrom"]["branch"], "feat/t713-codex")
        self.assertTrue(self.t["movedFrom"]["cloud"])
        self.assertIn("failover", self.decisions())
        text = runs.opening("T1", msg)
        self.assertIn("git fetch origin feat/t713-codex", text)
        self.assertIn("unpushed edits", text)
        self.assertIn("PR state", text)
        self.assertEqual(self.started, [("T1", msg)])
        # Persisted state on isolated BOARD_DATA reflects the cloud-to-cloud move
        persisted = store.load()["threads"]["T1"]
        self.assertTrue(persisted["cloud"])
        self.assertEqual((persisted["engine"], persisted["cloudProvider"]), ("antigravity", "antigravity"))
        self.assertNotIn("cloudSid", persisted)
        # return_due must never corrupt a cloud-to-cloud failover back to local state
        self.cfg["return"] = "return"
        self.t["movedFrom"]["until"] = stamp(-60)
        store.state["accounts"]["codex"]["until"] = stamp(-60)
        self.t["run"] = "idle"
        self.assertEqual(continuity.return_due(), [])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("antigravity", "antigravity"))

    def test_codex_cloud_credit_exhaustion_classifies_and_fails_over(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="")
        self.cfg["order"]["work"] = ["codex", "antigravity", "pi"]
        self.assertEqual(continuity.classify("codex", "the run ended with an error: out of cloud credits")["kind"], "quota")
        self.assertEqual(continuity.classify("cloud:codex", fixtures()["codex-limit-credits"]["text"])["kind"], "limit")
        self.assertEqual(continuity.classify("cloud:antigravity", fixtures()["antigravity-quota"]["text"])["kind"], "quota")
        self.assertEqual(continuity.account("cloud:codex"), "codex")
        self.assertEqual(continuity.account("cloud:antigravity"), "antigravity")
        self.t.update(engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-s2", cloudPick="gpt-6.1-sol")
        self.own = frozenset({"feat/codex-credits"})
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: out of cloud credits")
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("antigravity", "antigravity"))
        self.assertNotIn("cloudSid", self.t)
        self.assertTrue(continuity.is_out("codex"))
        self.assertFalse(continuity.is_out("claude"))
        self.assertEqual(self.started, [("T1", msg)])

    def test_antigravity_cloud_limit_fails_over_to_codex_and_claude_cloud(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["antigravity", "codex", "claude", "pi"]
        self.t.update(
            engine="antigravity", model="gemini-4-neon-high", cloud=True, cloudProvider="antigravity",
            cloudSid="agy-sid-1", cloudPick="gemini-4-neon-high", cloudModel="gemini-4-neon-high",
            cloudEnv="agy-proj-1", cloudSessionEnv="agy-proj-1",
        )
        self.own = frozenset({"feat/t713-agy"})
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["antigravity-limit"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("codex", "codex"))
        self.assertEqual(self.t["model"], config.codex_model({"size": self.t.get("size")}))
        for stale in ("cloudSid", "cloudPick", "cloudModel", "cloudEnv", "cloudSessionEnv"):
            self.assertNotIn(stale, self.t)
        self.assertTrue(continuity.is_out("antigravity"))
        self.assertFalse(continuity.is_out("claude"))
        self.assertIn("git fetch origin feat/t713-agy", runs.opening("T1", msg))
        self.assertEqual(self.started, [("T1", msg)])
        # Now Codex also hits its limit on that same message -> chains cleanly to Claude Cloud
        msg["state"] = "running"
        self.t.update(run="running", cloudSid="codex-sid-2", cloudPick="gpt-6.1-sol")
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("claude", "claude"))
        self.assertTrue(self.t["model"].startswith("claude-"))
        self.assertNotIn("cloudSid", self.t)
        self.assertTrue(continuity.is_out("codex"))
        self.assertEqual(msg["failoverFrom"], "codex")
        self.assertEqual(self.started[-1], ("T1", msg))

    def test_cloud_thread_never_fails_over_to_pi_or_local_pc(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        for provider, text in (
            ("codex", "the run ended with an error: " + fixtures()["codex-limit"]["text"]),
            ("antigravity", "the run ended with an error: " + fixtures()["antigravity-limit"]["text"]),
            ("claude", fixtures()["cloud-limit"]["text"]),
        ):
            for order in ([provider, "pi"], [provider]):
                with self.subTest(provider=provider, order=order):
                    store.state.pop("accounts", None)
                    self.started.clear()
                    self.cfg["order"]["work"] = list(order)
                    t = self.thread("T9", engine=provider, cloud=True, cloudProvider=provider,
                                    cloudSid=f"{provider}-sid", cloudPick="pinned-model")
                    msg = self.message("T9")
                    self.run_ends(msg, text, tid="T9")
                    self.assertTrue(t["cloud"])
                    self.assertEqual((t["engine"], t["cloudProvider"]), (provider, provider))
                    self.assertEqual(t["cloudSid"], f"{provider}-sid")
                    self.assertEqual(self.started, [])
                    self.assertIn("limit", t)
                    self.assertTrue(continuity.is_out(provider))

    def test_unavailable_cloud_destination_is_skipped_and_falls_back_or_waits(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="agy CLI too old", claude="")
        self.cfg["order"]["work"] = ["codex", "antigravity", "claude", "pi"]
        self.t.update(engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-s1")
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("claude", "claude"))
        # If every other cloud provider is unavailable, never drop to pi or local PC
        self._stub_cloud_providers(codex="", antigravity="agy CLI too old", claude="claude missing")
        store.state.pop("accounts", None)
        self.started.clear()
        t2 = self.thread("T2", engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-s2")
        msg2 = self.message("T2")
        self.run_ends(msg2, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid="T2")
        self.assertTrue(t2["cloud"])
        self.assertEqual((t2["engine"], t2["cloudProvider"], t2["cloudSid"]), ("codex", "codex", "codex-s2"))
        self.assertEqual(self.started, [])
        self.assertIn("limit", t2)

    def test_read_only_cloud_thread_respects_read_only_provider_eligibility(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["codex", "antigravity", "claude"]
        self.addCleanup(setattr, continuity, "READ_ONLY_ENGINES", continuity.READ_ONLY_ENGINES)
        continuity.READ_ONLY_ENGINES = ("codex", "claude")
        self.t.update(engine="codex", cloud=True, cloudProvider="codex", cloudSid="ro-sid", mode="plan")
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("claude", "claude"))
        # When no other read-only cloud provider exists, return False and wait
        continuity.READ_ONLY_ENGINES = ("codex",)
        store.state.pop("accounts", None)
        self.started.clear()
        t2 = self.thread("T2", engine="codex", cloud=True, cloudProvider="codex", cloudSid="ro-sid-2", mode="plan")
        msg2 = self.message("T2")
        self.run_ends(msg2, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid="T2")
        self.assertEqual((t2["engine"], t2["cloudProvider"], self.started), ("codex", "codex", []))

    def test_cloud_provider_missing_from_the_order_waits_instead_of_failing_over(self) -> None:
        # documented in docs/continuity.md: the user's order decides; an engine left out of it is waited for
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["antigravity", "claude"]
        self.t.update(engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-sid")
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"], self.t["cloudSid"]), ("codex", "codex", "codex-sid"))
        self.assertEqual(self.started, [])
        self.assertIn("limit", self.t)

    def test_cloud_failover_uses_verified_pr_head_ref_when_ownbranches_is_empty(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="")
        self.cfg["order"]["work"] = ["codex", "antigravity"]
        self.own = frozenset()
        self.t.update(
            engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-pr-sid",
            prs=[{"headRefName": "main", "verified": True},
                 {"headRefName": "feat/unverified", "verified": False},
                 {"headRefName": "feat/t713-verified-pr", "verified": True}],
        )
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"])
        self.assertEqual(self.t["movedFrom"]["branch"], "feat/t713-verified-pr")
        text = runs.opening("T1", msg)
        self.assertIn("git fetch origin feat/t713-verified-pr", text)
        self.assertIn("unpushed edits", text)
        # When no branch was pushed anywhere, handoverNote still warns about unpushed VM edits
        store.state.pop("accounts", None)
        t2 = self.thread("T2", engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-nob-sid",
                         pr={"headRefName": "main", "verified": True})
        msg2 = self.message("T2")
        self.run_ends(msg2, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid="T2")
        self.assertNotIn("branch", t2["movedFrom"])
        text2 = runs.opening("T2", msg2)
        self.assertIn("unpushed edits", text2)
        self.assertIn("PR state", text2)

    def test_cloud_failover_selects_latest_pushed_branch_not_alphabetical(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="")
        self.cfg["order"]["work"] = ["codex", "antigravity"]
        self.addCleanup(setattr, ownbranches, "of", ownbranches.of)
        ownbranches.of = REAL_OWNBRANCHES_OF
        tid1 = "TB1"
        ownbranches.record_pushed(tid1, "git push -u origin feat/zeta-old")
        ownbranches.record_pushed(tid1, "git push -u origin feat/alpha-new")
        t1 = self.thread(tid1, engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-rec-1")
        msg1 = self.message(tid1)
        self.run_ends(msg1, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid=tid1)
        self.assertEqual(t1["movedFrom"]["branch"], "feat/alpha-new")
        self.assertIn("git fetch origin feat/alpha-new", runs.opening(tid1, msg1))
        # Re-pushing an older branch promotes it to newest
        store.state.pop("accounts", None)
        tid2 = "TB2"
        ownbranches.record_pushed(tid2, "git push -u origin feat/zeta-old")
        ownbranches.record_pushed(tid2, "git push -u origin feat/alpha-new")
        ownbranches.record_pushed(tid2, "git push -u origin feat/zeta-old")
        t2 = self.thread(tid2, engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-rec-2")
        msg2 = self.message(tid2)
        self.run_ends(msg2, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid=tid2)
        self.assertEqual(t2["movedFrom"]["branch"], "feat/zeta-old")
        self.assertIn("git fetch origin feat/zeta-old", runs.opening(tid2, msg2))

    def test_cloud_failover_tracks_successful_pushes_separately_from_branch_creation_and_failed_pushes(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["codex", "antigravity", "claude"]
        self.addCleanup(setattr, ownbranches, "of", ownbranches.of)
        ownbranches.of = REAL_OWNBRANCHES_OF

        def run_events(tid: str, msg: dict, raw_events: list[dict]) -> None:
            lines = [json.dumps(e) for e in raw_events]
            runs.tail = lambda path, pid, _lines=lines: iter(_lines)
            store.procs[tid] = object()
            runs.read_run(tid, msg, 0, TMP / f"{tid}-run1.jsonl")

        limit_err = "the run ended with an error: " + fixtures()["codex-limit"]["text"]

        # 1. Successful push followed by local-only branch creation (`checkout -b`): handover must pick pushed branch
        tid1 = "TP1"
        t1 = self.thread(tid1, engine="codex", cloud=True, cloudProvider="codex", cloudSid="sid-tp1")
        msg1 = self.message(tid1)
        run_events(tid1, msg1, [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": "git push -u origin feat/pushed-work"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u1", "is_error": False}]}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "u2", "name": "Bash", "input": {"command": "git checkout -b feat/local-scratch"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u2", "is_error": False}]}},
            {"type": "result", "result": limit_err, "is_error": True},
        ])
        self.assertEqual(ownbranches.of(tid1), frozenset({"feat/pushed-work", "feat/local-scratch"}))
        self.assertEqual(ownbranches.pushed_of(tid1), frozenset({"feat/pushed-work"}))
        self.assertEqual(t1["movedFrom"]["branch"], "feat/pushed-work")
        note1 = runs.opening(tid1, msg1)
        self.assertIn("git fetch origin feat/pushed-work", note1)
        self.assertNotIn("feat/local-scratch", note1)

        # 2. Failed push (exit_code=1 / status=failed) & interrupted push (no completion) in Codex shape must not overwrite pushed branch
        store.state.pop("accounts", None)
        tid2 = "TP2"
        t2 = self.thread(tid2, engine="codex", cloud=True, cloudProvider="codex", cloudSid="sid-tp2")
        msg2 = self.message(tid2)
        run_events(tid2, msg2, [
            {"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "git push -u origin feat/codex-pushed"}},
            {"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "git push -u origin feat/codex-pushed", "exit_code": 0, "status": "completed"}},
            {"type": "item.started", "item": {"id": "c2", "type": "command_execution", "command": "git push -u origin feat/codex-rejected"}},
            {"type": "item.completed", "item": {"id": "c2", "type": "command_execution", "command": "git push -u origin feat/codex-rejected", "exit_code": 1, "status": "failed"}},
            {"type": "item.started", "item": {"id": "c3", "type": "command_execution", "command": "git push -u origin feat/codex-interrupted"}},
            {"type": "result", "result": limit_err, "is_error": True},
        ])
        self.assertEqual(ownbranches.pushed_newest(tid2), ["feat/codex-pushed"])
        self.assertEqual(t2["movedFrom"]["branch"], "feat/codex-pushed")

        # 3. Failed push (is_error=True) in Claude/ACP shape must not overwrite earlier successful push
        store.state.pop("accounts", None)
        tid3 = "TP3"
        t3 = self.thread(tid3, engine="codex", cloud=True, cloudProvider="codex", cloudSid="sid-tp3")
        msg3 = self.message(tid3)
        run_events(tid3, msg3, [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "p1", "name": "Bash", "input": {"command": "git push -u origin feat/claude-pushed"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p1", "is_error": False}]}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "p2", "name": "Bash", "input": {"command": "git push -u origin feat/claude-rejected"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p2", "is_error": True}]}},
            {"type": "result", "result": limit_err, "is_error": True},
        ])
        self.assertEqual(ownbranches.pushed_newest(tid3), ["feat/claude-pushed"])
        self.assertEqual(t3["movedFrom"]["branch"], "feat/claude-pushed")

        # 4. Local branch creation ONLY (never pushed) must never claim branch was pushed; falls back to verified PR or empty
        store.state.pop("accounts", None)
        tid4 = "TP4"
        t4 = self.thread(tid4, engine="codex", cloud=True, cloudProvider="codex", cloudSid="sid-tp4")
        msg4 = self.message(tid4)
        run_events(tid4, msg4, [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "git switch -c feat/never-pushed"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "is_error": False}]}},
            {"type": "result", "result": limit_err, "is_error": True},
        ])
        self.assertEqual(ownbranches.of(tid4), frozenset({"feat/never-pushed"}))
        self.assertEqual(ownbranches.pushed_of(tid4), frozenset())
        self.assertNotIn("branch", t4["movedFrom"])
        self.assertNotIn("feat/never-pushed", runs.opening(tid4, msg4))

        store.state.pop("accounts", None)
        tid5 = "TP5"
        t5 = self.thread(tid5, engine="codex", cloud=True, cloudProvider="codex", cloudSid="sid-tp5",
                         prs=[{"headRefName": "feat/verified-pr", "verified": True}])
        msg5 = self.message(tid5)
        run_events(tid5, msg5, [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "git checkout -b feat/local-only"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b2", "is_error": False}]}},
            {"type": "result", "result": limit_err, "is_error": True},
        ])
        self.assertEqual(t5["movedFrom"]["branch"], "feat/verified-pr")

        # 5. Log backfill (_from_logs) reconstructs branches vs confirmed pushed branches separately
        tid6 = "TP6"
        config.LOGS.mkdir(parents=True, exist_ok=True)
        log6 = config.LOGS / f"{tid6}-r1.jsonl"
        log6.write_text("\n".join(json.dumps(e) for e in [
            {"type": "item.started", "item": {"id": "l1", "type": "command_execution", "command": "git push -u origin feat/log-pushed"}},
            {"type": "item.completed", "item": {"id": "l1", "type": "command_execution", "command": "git push -u origin feat/log-pushed", "exit_code": 0, "status": "completed"}},
            {"type": "item.started", "item": {"id": "l2", "type": "command_execution", "command": "git checkout -b feat/log-local"}},
            {"type": "item.completed", "item": {"id": "l2", "type": "command_execution", "command": "git checkout -b feat/log-local", "exit_code": 0, "status": "completed"}},
            {"type": "item.started", "item": {"id": "l3", "type": "command_execution", "command": "git push origin feat/log-failed"}},
            {"type": "item.completed", "item": {"id": "l3", "type": "command_execution", "command": "git push origin feat/log-failed", "exit_code": 1, "status": "failed"}},
        ]) + "\n", encoding="utf-8")
        self.assertEqual(ownbranches.of(tid6), frozenset({"feat/log-pushed", "feat/log-local", "feat/log-failed"}))
        self.assertEqual(ownbranches.pushed_newest(tid6), ["feat/log-pushed"])

    def test_push_delivery_requires_origin_non_dry_run_and_known_success(self) -> None:
        self.addCleanup(setattr, ownbranches, "of", ownbranches.of)
        ownbranches.of = REAL_OWNBRANCHES_OF
        tid = "T858delivery"
        tracker = ownbranches.PushTracker(tid)
        cases = [
            ("git push origin feat/delivered", {"exit_code": 0}, True),
            ("git push --dry-run origin feat/dry", {"exit_code": 0}, False),
            ("git push -un origin feat/dry-short", {"exit_code": 0}, False),
            ("git push backup feat/elsewhere", {"exit_code": 0}, False),
            ("git push --repo=backup origin feat/override", {"exit_code": 0}, False),
            ("git push origin feat/unknown", {}, False),
            ("git push origin feat/null", {"exit_code": None}, False),
            ("git push origin feat/failed", {"exit_code": 1}, False),
            ("git push origin feat/running", {"exit_code": 0, "status": "in_progress"}, False),
            ("git push origin feat/masked || true", {"exit_code": 0}, False),
        ]
        raw = []
        for i, (command, completion, delivered) in enumerate(cases):
            with self.subTest(command=command):
                event = {"type": "item.completed", "item": {
                    "id": str(i), "type": "command_execution", "command": command, **completion}}
                raw.append(event)
                self.assertEqual(bool(tracker.see(event)), delivered)
                self.assertEqual(ownbranches.pushed_newest(tid), ["feat/delivered"])
        # Unknown Claude/ACP result status must also fail closed.
        start = {"type": "assistant", "message": {"content": [{"type": "tool_use",
                 "id": "unknown", "name": "Bash", "input": {"command": "git push origin feat/unknown-claude"}}]}}
        end = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "unknown"}]}}
        self.assertEqual(tracker.see(start), [])
        self.assertEqual(tracker.see(end), [])
        config.LOGS.mkdir(parents=True, exist_ok=True)
        (config.LOGS / "T858backfill-r1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in [*raw, start, end]) + "\n", encoding="utf-8")
        self.assertEqual(ownbranches.pushed_newest("T858backfill"), ["feat/delivered"])
        self.assertEqual(continuity._cloud_branch(tid, {}), "feat/delivered")

    def test_cloud_review_fallback_stays_in_cloud_and_never_uses_pi_or_local(self) -> None:
        self.cfg["enabled"] = False                 # exercise reviews.engine_fallback directly through runs.read_run
        self._stub_cloud_providers(codex="", antigravity="", claude="claude missing")
        parent = self.thread("TP", engine="claude", cloud=True, cloudProvider="claude")
        rt = self.thread("TR1", kind="review", reviewOf="TP", reviewKind="quality", engine="codex",
                         cloud=True, cloudProvider="codex", cloudSid="rev-codex-1", cloudPick="gpt-6.1-sol")
        msg = self.message("TR1", review="quality")
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid="TR1")
        self.assertTrue(rt["cloud"])
        self.assertEqual((rt["engine"], rt["cloudProvider"]), ("antigravity", "antigravity"))
        self.assertNotIn("cloudSid", rt)
        self.assertNotIn("cloudPick", rt)
        self.assertEqual(self.started, [("TR1", msg)])
        # Subsequent place_review must preserve cloud placement rather than demoting to local PC
        reviews.place_review("TR1")
        self.assertTrue(rt["cloud"])
        self.assertEqual((rt["cloudProvider"], rt["mode"]), ("antigravity", "plan"))
        # When no other subscription cloud provider is available, never fall back to local engines or paid Pi
        self._stub_cloud_providers(codex="", antigravity="agy missing", claude="claude missing")
        store.state.pop("accounts", None)
        self.started.clear()
        rt2 = self.thread("TR2", kind="review", reviewOf="TP", reviewKind="quality", engine="codex",
                          cloud=True, cloudProvider="codex", cloudSid="rev-codex-2", cloudPick="gpt-6.1-sol")
        msg2 = self.message("TR2", review="quality")
        self.run_ends(msg2, "the run ended with an error: " + fixtures()["codex-limit"]["text"], tid="TR2")
        self.assertTrue(rt2["cloud"])
        self.assertEqual((rt2["engine"], rt2["cloudProvider"], rt2["cloudSid"]), ("codex", "codex", "rev-codex-2"))
        self.assertEqual(self.started, [])
        _ = parent

    def test_cloud_availability_probes_run_outside_store_lock(self) -> None:
        import threading
        from board.engines import antigravity_cloud, codex_cloud
        probe_lock_free: list[tuple[str, bool]] = []

        def check_unlocked(name: str) -> str:
            result: list[bool] = []

            def worker() -> None:
                got = store.lock.acquire(blocking=False)
                if got:
                    store.lock.release()
                result.append(got)

            th = threading.Thread(target=worker)
            th.start()
            th.join(timeout=5)
            probe_lock_free.append((name, bool(result and result[0])))
            return ""

        self.addCleanup(setattr, codex_cloud, "missing", codex_cloud.missing)
        self.addCleanup(setattr, antigravity_cloud, "missing", antigravity_cloud.missing)
        codex_cloud.missing = lambda: check_unlocked("codex")
        antigravity_cloud.missing = lambda: check_unlocked("antigravity")
        self.cfg["order"]["work"] = ["codex", "antigravity", "claude"]
        self.t.update(engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-lock-sid")
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: " + fixtures()["codex-limit"]["text"])
        self.assertTrue(self.t["cloud"])
        self.assertEqual((self.t["engine"], self.t["cloudProvider"]), ("antigravity", "antigravity"))
        self.assertTrue(probe_lock_free)
        self.assertTrue(all(free for _, free in probe_lock_free), f"store.lock was held during probe: {probe_lock_free}")
        # A clean successful cloud answer must not spawn provider availability probes at all
        probe_lock_free.clear()
        t_clean = self.thread("TC", engine="codex", cloud=True, cloudProvider="codex", cloudSid="codex-clean-sid")
        msg_clean = self.message("TC")
        self.run_ends(msg_clean, "All checks passed.\nDONE: finished\nLEFT: nothing", tid="TC", is_error=False)
        self.assertEqual(msg_clean["state"], "answered")
        self.assertEqual(t_clean["cloudSid"], "codex-clean-sid")
        self.assertEqual(probe_lock_free, [])

    def test_short_healthy_report_mentioning_individual_quota_keeps_session(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["antigravity", "codex", "claude"]
        short_report = "Fixed Individual quota reached handling.\nDONE: added regression\nLEFT: nothing"
        self.assertLess(len(short_report), limits.MAX_NOTICE)
        self.assertEqual(limits.notice(short_report), "")
        for idx, provider in enumerate(("antigravity", "claude", "codex")):
            with self.subTest(provider=provider):
                store.state.pop("accounts", None)
                self.started.clear()
                tid = f"TS{idx}"
                t_ok = self.thread(tid, engine=provider, cloud=True, cloudProvider=provider, cloudSid=f"{provider}-healthy")
                msg_ok = self.message(tid)
                self.run_ends(msg_ok, short_report, tid=tid, is_error=False)
                self.assertEqual(msg_ok["state"], "answered")
                self.assertTrue(t_ok["cloud"])
                self.assertEqual((t_ok["engine"], t_ok["cloudProvider"], t_ok["cloudSid"]),
                                 (provider, provider, f"{provider}-healthy"))
                self.assertFalse(continuity.is_out(provider))
                self.assertEqual(self.started, [])

    def test_antigravity_individual_quota_standalone_and_trailing_with_is_error_false(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["antigravity", "codex", "claude", "pi"]
        self.own = frozenset({"feat/t713-agy-quota"})
        # Both standalone and trailing (> MAX_TEXT) real ACP banners closed with is_error=False must fail over cleanly
        for idx, fixture_name in enumerate(("antigravity-limit-individual", "antigravity-limit-individual-trailing")):
            with self.subTest(fixture=fixture_name):
                store.state.pop("accounts", None)
                self.started.clear()
                sample = fixtures()[fixture_name]["text"]
                if fixture_name.endswith("-trailing"):
                    self.assertGreater(len(sample), continuity.MAX_TEXT)
                tid = f"T8_{idx}"
                t = self.thread(tid, engine="antigravity", cloud=True, cloudProvider="antigravity",
                                cloudSid="agy-real-sid", cloudPick="gemini-4-neon")
                msg = self.message(tid)
                self.run_ends(msg, sample, tid=tid, is_error=False)
                self.assertTrue(t["cloud"])
                self.assertEqual((t["engine"], t["cloudProvider"]), ("codex", "codex"))
                self.assertNotIn("cloudSid", t)
                self.assertTrue(continuity.is_out("antigravity"))
                self.assertFalse(continuity.is_out("claude"))
                self.assertEqual(self.started, [(tid, msg)])
        for text in ("Individual quota reached", "partial output\nIndividual quota reached."):
            self.assertEqual(continuity.classify_trailing("antigravity", text)["kind"], "limit")
        # An ordinary long Antigravity report mentioning the phrase in prose (not trailing) must stay an answer
        store.state.pop("accounts", None)
        self.started.clear()
        t_ok = self.thread("T10", engine="antigravity", cloud=True, cloudProvider="antigravity", cloudSid="agy-ok-sid")
        prose = ("Investigated the Antigravity ACP banner 'Individual quota reached. Please upgrade your subscription "
                 "to increase your limits.' across all 7 cloud runs and added a regression test. " + "details " * 90 +
                 "\nDONE: added regression test\nLEFT: nothing")
        self.assertGreater(len(prose), continuity.MAX_TEXT)
        msg_ok = self.message("T10")
        self.run_ends(msg_ok, prose, tid="T10", is_error=False)
        self.assertEqual(msg_ok["state"], "answered")
        self.assertEqual((t_ok["engine"], t_ok["cloudProvider"]), ("antigravity", "antigravity"))
        self.assertFalse(continuity.is_out("antigravity"))
        self.assertEqual(self.started, [])

    def test_antigravity_inline_individual_quota_after_long_partial_output_with_is_error_false(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["antigravity", "codex", "claude", "pi"]
        self.own = frozenset({"feat/agy-inline-quota"})
        prefix = "Working through the long verification report. " * 120
        self.assertGreater(len(prefix), 5000)
        inline_samples = (
            prefix.rstrip() + "\u26a0 Individual quota reached. Please upgrade your subscription to increase your limits.",
            prefix + "\u26a0 Individual quota reached.",
            prefix + "Individual quota reached. Please upgrade your subscription to increase your limits.",
        )
        for idx, sample in enumerate(inline_samples):
            with self.subTest(case=idx):
                store.state.pop("accounts", None)
                self.started.clear()
                tid = f"TI{idx}"
                t = self.thread(tid, engine="antigravity", cloud=True, cloudProvider="antigravity",
                                cloudSid=f"agy-inline-{idx}", cloudPick="gemini-4-neon")
                msg = self.message(tid)
                self.run_ends(msg, sample, tid=tid, is_error=False)
                self.assertTrue(t["cloud"])
                self.assertEqual((t["engine"], t["cloudProvider"]), ("codex", "codex"))
                self.assertNotIn("cloudSid", t)
                self.assertTrue(continuity.is_out("antigravity"))
                self.assertEqual(self.started, [(tid, msg)])
        # Quoted banners and unflagged prose at the end of a long report must still stay healthy answers
        safe_samples = (
            prefix + 'Quoted banner: "\u26a0 Individual quota reached. Please upgrade your subscription to increase your limits."',
            prefix + "Still documenting why users see Individual quota reached",
        )
        for idx, prose in enumerate(safe_samples):
            with self.subTest(safe_case=idx):
                store.state.pop("accounts", None)
                self.started.clear()
                tid = f"TIS{idx}"
                t_ok = self.thread(tid, engine="antigravity", cloud=True, cloudProvider="antigravity",
                                   cloudSid=f"agy-safe-{idx}")
                msg_ok = self.message(tid)
                self.run_ends(msg_ok, prose, tid=tid, is_error=False)
                self.assertEqual(msg_ok["state"], "answered")
                self.assertEqual((t_ok["engine"], t_ok["cloudProvider"]), ("antigravity", "antigravity"))
                self.assertFalse(continuity.is_out("antigravity"))
                self.assertEqual(self.started, [])

    def test_older_successful_run_does_not_clear_newer_account_cooldown(self) -> None:
        self._stub_cloud_providers(codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["antigravity", "codex", "claude"]
        store.state.pop("accounts", None)

        # 1. Run starts before an outage; while it is in flight, another thread marks Antigravity out.
        t_old = self.thread("TOLD", engine="antigravity", cloud=True, cloudProvider="antigravity", cloudSid="sid-old")
        msg_old = self.message("TOLD")

        def interleaved_tail(_path, _pid, *_a, **_kw):
            with store.lock:
                continuity.mark_out({"engine": "antigravity", "kind": "limit", "until": stamp(3600)}, "TOTHER")
            yield json.dumps({"type": "result", "result": "Completed earlier work cleanly.", "is_error": False})

        runs.tail = interleaved_tail
        store.procs["TOLD"] = object()
        runs.read_run("TOLD", msg_old, 0, TMP / "TOLD-r1.jsonl")
        self.assertEqual(msg_old["state"], "answered")
        self.assertEqual(t_old["engine"], "antigravity")
        self.assertTrue(continuity.is_out("antigravity"))

        # 2. A re-attached run after restart whose startedAt predates the outage also must not clear it.
        t_res = self.thread("TRES", engine="antigravity", cloud=True, cloudProvider="antigravity", cloudSid="sid-res")
        msg_res = self.message("TRES")
        msg_res["startedAt"] = stamp(-120)
        runs.tail = lambda _p, _pid, *_a, **_kw: iter([
            json.dumps({"type": "result", "result": "Finished resumed work.", "is_error": False})
        ])
        store.procs["TRES"] = object()
        runs.read_run("TRES", msg_res, 0, TMP / "TRES-r1.jsonl", resume=True)
        self.assertEqual(msg_res["state"], "answered")
        self.assertEqual(t_res["engine"], "antigravity")
        self.assertTrue(continuity.is_out("antigravity"))

        # 3. A fresh run started AFTER the outage succeeds and clears the cooldown.
        t_new = self.thread("TNEW", engine="antigravity", cloud=True, cloudProvider="antigravity", cloudSid="sid-new")
        msg_new = self.message("TNEW")
        self.run_ends(msg_new, "Fresh run succeeded after quota reset.", tid="TNEW", is_error=False)
        self.assertEqual(msg_new["state"], "answered")
        self.assertEqual(t_new["engine"], "antigravity")
        self.assertFalse(continuity.is_out("antigravity"))


class BackAgain(Base):
    def moved(self, tid="T1", until_s=-60):
        msg = self.message(tid)
        self.run_ends(msg, NOTICE, tid=tid)
        t = store.state["threads"][tid]
        t["movedFrom"]["until"] = stamp(until_s)
        store.state["accounts"]["claude"]["until"] = stamp(until_s)
        msg.update(state="answered", answer="Wired it in.\nDONE: wired")
        t["run"] = "idle"
        return t

    def test_stay_keeps_a_moved_thread_where_it_is(self):
        t = self.moved()
        self.assertEqual(continuity.return_due(), [])
        self.assertEqual(t["engine"], "codex")

    def test_return_moves_it_back_after_the_reset_and_resumes_its_conversation(self):
        self.cfg["return"] = "return"
        self.t["ccid"] = "conv-1"
        t = self.moved()
        self.assertEqual(continuity.return_due(), ["T1"])
        self.assertEqual((t["engine"], t["ccid"]), ("claude", "conv-1"))
        self.assertNotIn("movedFrom", t)
        self.assertIn("Wired it in.", continuity.take_note(t))
        self.assertIn("failback", self.decisions())

    def test_not_before_the_reset(self):
        self.cfg["return"] = "return"
        t = self.moved(until_s=3600)
        self.assertEqual(continuity.return_due(), [])
        self.assertEqual(t["engine"], "codex")

    def test_the_orchestrator_always_goes_back(self):
        self.thread("ORCH")
        t = self.moved("ORCH")
        self.assertEqual(continuity.return_due(), ["ORCH"])
        self.assertEqual(t["engine"], "claude")


class Visibility(unittest.TestCase):
    def test_the_stats_count_moves(self):
        now = time.time()
        data = {"runs": [], "events": [], "prs": [], "reviews": [], "sizes": {},
                "failovers": [{"at": now - 3600, "thread": "T1", "move": "claude>codex", "kind": "limit"},
                              {"at": now - 7200, "thread": "T2", "move": "claude>codex", "kind": "limit"},
                              {"at": now - 9 * 86400, "thread": "T3", "move": "pi>codex", "kind": "quota"}]}
        w = stats.window(data, now - 7 * 86400, now, {})
        self.assertEqual((w["failovers"], w["failoversBy"]), (2, {"claude>codex": 2}))

    def test_the_stats_read_moves_from_the_decision_log(self):
        d = stats.gather({"threads": {}, "messages": [], "permissions": []}, runs={},
                         decisions=[{"decision": "failover", "thread": "T1", "from": "claude", "to": "codex",
                                     "kind": "limit", "at": store.now()}])
        self.assertEqual([f["move"] for f in d["failovers"]], ["claude>codex"])

    def test_the_page_shows_the_move_on_the_row(self):
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn("moved from ${esc(m.from)} to ${esc(m.to)}: ${esc(m.why||\"\")}", js)
        self.assertIn('statCard(m,"failovers"', js)


class CodexDefaults(unittest.TestCase):
    def test_codex_runs_on_a_model_the_account_takes(self):
        old = config.setting
        self.addCleanup(setattr, config, "setting", old)
        config.setting = lambda name, default=None: "" if name == "codex_model" else default
        self.addCleanup(setattr, config, "codex_catalog", config.codex_catalog)
        config.codex_catalog = list             # (this PC's own cache may lack the mapped model)
        self.assertEqual(config.codex_model(), "gpt-6.1-sol")
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["codex_model"], "gpt-6-luna")
        self.assertFalse(example["continuity"]["enabled"])
        self.assertEqual(example["continuity"]["wait_minutes"], 45)
        self.assertEqual(example["continuity"]["return"], "stay")
        self.assertEqual(example["continuity"]["cost_caps_usd"]["pi"], {"per_thread": 5, "per_day": 20})

    @unittest.skipUnless(sys.platform == "win32", "Windows access lists")
    def test_a_folder_codex_writes_in_names_this_user(self):
        folder = tempfile.mkdtemp(prefix="acl-", dir=TMP)          # Python's own: OWNER RIGHTS only
        self.assertTrue(agents.owner_access(folder))
        acl = subprocess.run(["icacls", folder], capture_output=True, text=True).stdout
        self.assertTrue(agents.user_sid() in acl or os.environ.get("USERNAME", "~").lower() in acl.lower(), acl)




class Checked(Base):
    """The model pre-check reads fixtures in place of this PC's Codex model list and Pi's sign-ins."""
    def setUp(self):
        super().setUp()
        self.codex_model = "gpt-6-luna"
        self.addCleanup(setattr, config, "codex_model", config.codex_model)
        config.codex_model = lambda t=None: self.codex_model
        self.addCleanup(setattr, config, "codex_model_last", config.codex_model_last)
        config.codex_model_last = lambda: self.codex_model      # no other model to fall back to


class PiDecider(Checked):
    def test_pis_print_output_is_read_as_a_decision(self):
        text, info = decider.pi_reply((CHECKS / "pi-decider.jsonl").read_text(encoding="utf-8"))
        self.assertTrue(text.startswith("DECISION: continue"))
        self.assertAlmostEqual(info["cost_usd"], 0.0002616)
        self.assertEqual(decider.engine_failure(text, info), "")

    def test_a_spent_quota_is_read_as_its_limit(self):
        text, info = decider.pi_reply((CHECKS / "pi-decider-quota.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((text, info.get("error")), ("", "usage limit"))
        self.assertEqual(decider.engine_failure(text, info), "usage limit")

    def test_pi_answers_when_codex_and_claude_are_out(self):
        self.cfg["order"]["decider"] = ["codex", "claude", "pi"]
        self.addCleanup(setattr, agents, "agents_engine", agents.agents_engine)
        agents.agents_engine = lambda: "codex"
        self.addCleanup(setattr, decider, "ENGINE", decider.ENGINE)
        decider.ENGINE = lambda prompt, cwd: ("", {"usage_limit": "4:30am", "error": "usage limit"})
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(3600)})
        out = (CHECKS / "pi-decider.jsonl").read_text(encoding="utf-8")
        asked = []
        self.addCleanup(setattr, decider, "FALLBACKS", decider.FALLBACKS)
        decider.FALLBACKS = dict(decider.FALLBACKS, pi=lambda prompt, cwd: asked.append("pi") or decider.pi_reply(out))
        dec, _, why, _ = decider.ask_engine("T1", self.message(), "decide", str(TMP), store.now())
        self.assertEqual((why, dec.get("decision"), asked), ("", "continue", ["pi"]))
        self.assertIn("pi", decider.FALLBACKS)

    def test_pi_is_skipped_when_it_isnt_signed_in_to_its_provider(self):
        self.cfg["order"]["decider"] = ["codex", "pi"]
        self.addCleanup(setattr, config, "pi_model", config.pi_model)
        config.pi_model = lambda t=None: "deepseek/deepseek-v4.1-flash"     # a provider with no sign-in here
        self.assertEqual(continuity.decider_chain("codex"), [])
        config.pi_model = lambda t=None: "openrouter/deepseek/deepseek-v4.1-flash"
        continuity._checked.clear()
        self.assertEqual(continuity.decider_chain("codex"), ["pi"])


class ModelPreCheck(Checked):
    def test_a_codex_model_missing_from_the_accounts_list_is_unavailable(self):
        self.assertEqual(continuity.model_unavailable("codex", "gpt-6-luna"), "")
        self.assertIn("no gpt-6-astra", continuity.model_unavailable("codex", "gpt-6-astra"))
        self.assertEqual(continuity.model_unavailable("claude"), "")

    def test_a_thread_is_not_moved_to_an_engine_whose_model_is_unavailable(self):
        self.codex_model = "gpt-6-astra"                 # refused, 11 Dec
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "pi")         # codex skipped, the next in line takes it

    def test_a_missing_mapped_model_falls_back_to_the_last_resort_not_past_codex(self):
        self.codex_model = "gpt-6-astra"                 # the size's model, not on the account
        config.codex_model_last = lambda: "gpt-6-luna"
        self.assertEqual(continuity.model_for("codex", self.t), "gpt-6-luna")
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "codex")

    def test_with_no_engine_left_it_waits_for_the_reset(self):
        self.codex_model = "gpt-6-astra"
        self.cfg["order"]["work"] = ["claude", "codex"]
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((self.t["engine"], self.started), ("claude", []))
        self.assertIn("limit", self.t)


class ReadOnly(Checked):
    """Security review, 12 Dec: a probe or a plan-mode thread moved to Codex lost its read-only mode
    (--approve-for-me, workspace-write). It keeps it now, on every engine it can move to."""
    def spawned(self, tid, msg):
        """The arguments start_run would start the agent with (it stops at the spawn)."""
        got = []

        def spawn(args, cwd, log_path, env, prompt=None):
            self.assertEqual(args[-1], "-")
            self.assertIn(msg["text"], prompt)
            got.append(args)
            raise OSError("not started in tests")
        self.addCleanup(setattr, runs, "spawn", runs.spawn)
        runs.spawn = spawn
        self.addCleanup(setattr, agents, "find_codex", agents.find_codex)
        agents.find_codex = lambda: "codex"
        REAL_START(tid, msg)
        return got[0]

    def test_a_probe_moved_to_codex_runs_in_its_read_only_sandbox(self):
        probe = self.thread("T3", kind="probe", spawned_by="T1")
        msg = self.message("T3", "Find where the parser is called.")
        self.run_ends(msg, NOTICE, tid="T3")
        self.assertEqual(probe["engine"], "codex")
        args = self.spawned("T3", msg)
        self.assertIn("read-only", args[args.index("-s") + 1])
        self.assertIn("sandbox_mode=read-only", args)
        self.assertNotIn("sandbox_mode=workspace-write", args)

    def test_a_plan_mode_thread_on_codex_stays_read_only_also_when_it_resumes_or_steers(self):
        old = config.codex_dirs
        self.addCleanup(setattr, config, "codex_dirs", old)
        config.codex_dirs = lambda t=None: [str(TMP)]
        self.t.update(engine="codex", mode="plan", steering=True, run="idle", codex_sid="0199aaaa-bbbb-cccc-dddd-eeeeffff0000")
        msg = self.message(text="Plan the parser change.")
        args = self.spawned("T1", msg)
        self.assertEqual(args[:4], ["codex", "exec", "resume", self.t["codex_sid"]])   # plain exec, not the runner
        self.assertIn("sandbox_mode=read-only", args)
        self.assertNotIn("sandbox_mode=workspace-write", args)
        self.assertNotIn("--add-dir", args)
        # an ordinary thread is as before
        fresh = agents.codex_exec_args({"cwd": str(TMP), "mode": "auto"}, "gpt-6-luna", "go")
        self.assertIn("sandbox_mode=workspace-write", fresh)
        self.assertIn("approval_policy=never", fresh)
        self.assertNotIn("sandbox_mode=read-only", fresh)

    def test_a_read_only_thread_never_moves_to_an_engine_not_known_to_keep_it(self):
        self.addCleanup(setattr, continuity, "READ_ONLY_ENGINES", continuity.READ_ONLY_ENGINES)
        continuity.READ_ONLY_ENGINES = ("claude",)
        self.t["mode"] = "plan"
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((self.t["engine"], self.started), ("claude", []))      # it waits for the reset instead


class ReviewEngine(Checked):
    def test_a_review_runs_on_another_engine_than_the_reviewed_one(self):
        self.assertEqual(continuity.review_engine("claude", "claude"), "codex")
        self.assertEqual(continuity.review_engine("codex", "codex"), "claude")
        self.assertEqual(continuity.review_engine("cloud", "claude"), "codex")       # a cloud thread is Claude's work
        self.assertEqual(continuity.review_engine("codex", "claude"), "claude")      # already another engine

    def test_an_engine_that_is_out_or_refused_is_not_picked(self):
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(3600)})
        self.assertEqual(continuity.review_engine("claude", "claude"), "pi")
        self.addCleanup(setattr, agents, "engine_missing", agents.engine_missing)
        agents.engine_missing = lambda e: "not here" if e == "pi" else ""
        self.assertEqual(continuity.review_engine("claude", "claude"), "claude")    # no other: the same, as before

    def test_the_review_thread_is_made_on_the_other_engine(self):
        made = {}
        self.addCleanup(setattr, threads, "new_thread", threads.new_thread)
        threads.new_thread = lambda *a, **kw: made.update(kw) or "T9"
        self.addCleanup(setattr, agents, "agents_engine", agents.agents_engine)
        agents.agents_engine = lambda: "claude"
        self.t.update(run="idle", engine="claude")
        reviews.spawn_review("T1", self.message(review="quality"), "quality")
        self.assertIn(made["engine"], ("codex", "antigravity"))


class AgentsPrecedenceAndDeciderFallback(unittest.TestCase):
    def test_explicit_agents_setting_leads_work_continuity_order(self):
        orig_file = config.SETTINGS_FILE
        settings_path = TMP / "board-settings-precedence.json"
        settings_path.write_text(json.dumps({
            "agents": "antigravity",
            "continuity": {"enabled": True, "order": {"work": ["claude", "codex", "antigravity", "pi"]}},
        }), encoding="utf-8")
        self.addCleanup(setattr, config, "SETTINGS_FILE", orig_file)
        config.SETTINGS_FILE = settings_path
        self.assertEqual(continuity.order("work")[0], "antigravity")
        self.assertEqual(continuity.order("work"), ["antigravity", "claude", "codex", "pi"])

    def test_decider_fallbacks_include_antigravity(self):
        self.assertIn("antigravity", decider.FALLBACKS)


class ReHome(Base):
    """18 Dec 2026, replayed: Antigravity out until 23 Dec, Codex until 22 Dec, Claude until 19 Dec 10:01:30Z. A Codex
    thread that ran out while Claude was out too waited for Codex's own reset; when Claude came back nothing moved it.
    (Relative times: the same days apart from now.)"""

    def setUp(self):
        super().setUp()
        self.cfg["order"]["work"] = ["codex", "claude", "antigravity"]
        self.sent = []
        self.addCleanup(setattr, events, "record_event", events.record_event)
        events.record_event = lambda tid, kind, line, level=None, **kw: self.sent.append((tid, kind, line)) or True
        self.slot = []
        self.addCleanup(setattr, runs, "waits_for_slot", runs.waits_for_slot)
        runs.waits_for_slot = lambda tid, msg: self.slot.append((tid, msg["id"], store.state["threads"][tid]["engine"])) or True
        with store.lock:
            continuity.mark_out({"engine": "antigravity", "kind": "limit", "until": stamp(4.5 * 86400), "when": ""})
            continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(2 * 3600), "when": "11am"})

    def codex_ran_out(self, tid="T1013"):
        t = self.thread(tid, engine="codex")
        msg = self.message(tid, text="Land the PR.")
        reset = time.strftime("%b %d, %Y %I:%M %p", time.localtime(time.time() + 3.5 * 86400))
        self.run_ends(msg, f"You've hit your usage limit. Upgrade to Pro or try again at {reset}.", tid=tid)
        return t, msg

    def test_a_thread_that_waited_for_its_own_reset_moves_when_another_engine_is_back_sooner(self):
        t, _ = self.codex_ran_out()
        # what the board did on 18 Dec: every engine out, so the thread waits for Codex's reset, days away
        self.assertEqual(t["engine"], "codex")
        self.assertEqual(t["limit"]["engine"], "codex")
        self.assertGreater(t["limit"]["until"], stamp(3 * 86400))
        self.assertEqual(self.started, [])
        claude_back = store.state["accounts"]["claude"]["until"]
        self.assertEqual(continuity.rehome_due(), ["T1013"])
        self.assertEqual(t["engine"], "claude")
        # the wait is now Claude's reset plus the margin, no longer Codex's
        self.assertEqual(t["limit"]["until"], limits._stamp(continuity._secs(claude_back) + limits.MARGIN_SECS))
        self.assertEqual(t["limit"]["engine"], "claude")
        self.assertEqual(self.started, [])                    # Claude is not back yet: nothing starts
        at = time.strftime("%H:%M", time.localtime(continuity._secs(claude_back)))
        self.assertRegex(t["now"], rf"^next run on claude at {at} \(codex out until \d{{1,2}} \w{{3}}\)$")
        self.assertEqual(continuity.row_note(t), t["now"])
        self.assertIn("codex ended at its usage limit", t["handoverNote"])
        self.assertIn("rehome", self.decisions("T1013"))
        queued = next(m for m in store.state["messages"] if m["thread"] == "T1013" and m["state"] == "queued")
        self.assertEqual((queued["text"], queued["failoverFrom"]), ("Land the PR.", "codex"))
        self.assertTrue(any("moved to claude" in line for _, _, line in self.sent), self.sent)
        # again: it is on claude now, nothing moves twice
        self.assertEqual(continuity.rehome_due(), [])
        # Claude is back: the limit wait is over and the same message starts there
        self.assertEqual(limits.resume_due(now=limits._stamp(continuity._secs(claude_back) + limits.MARGIN_SECS + 1)),
                         ["T1013"])
        self.assertEqual([(tid, m["id"]) for tid, m in self.started], [("T1013", queued["id"])])

    def test_claude_back_moves_every_waiting_thread_and_the_orchestrator_hears_it_once(self):
        moved = []
        for tid in ("T1013", "T1075", "T1009"):
            moved.append(self.codex_ran_out(tid)[0])
        with store.lock:
            store.state["accounts"]["claude"]["until"] = stamp(-30)   # 19 Dec 10:01:30Z has passed
        self.assertEqual(sorted(continuity.rehome_due()), ["T1009", "T1013", "T1075"])
        self.assertEqual([t["engine"] for t in moved], ["claude"] * 3)
        self.assertTrue(all("limit" not in t for t in moved))
        self.assertEqual(sorted(tid for tid, _ in self.started), ["T1009", "T1013", "T1075"])
        back = [line for _, _, line in self.sent if "claude is back: 3 threads moved to it" in line]
        self.assertEqual(len(back), 1, self.sent)
        self.assertTrue(all(t["now"].startswith("next run on claude at ") for t in moved))

    def test_held_local_repair_and_done_threads_stay_where_they_are(self):
        from board import stops
        held, _ = self.codex_ran_out("THELD")
        held["held"] = True
        stops.normalize_thread(held)
        adopted, _ = self.codex_ran_out("TPR")
        adopted["adoptedPr"] = {"number": 7}
        done, _ = self.codex_ran_out("TDONE")
        done["status"] = "done"
        with store.lock:
            store.state["accounts"]["claude"]["until"] = stamp(-30)
        self.assertEqual(continuity.rehome_due(), [])
        self.assertEqual([held["engine"], adopted["engine"], done["engine"]], ["codex"] * 3)
        # continuity off: nothing moves at all
        self.cfg["enabled"] = False
        self.codex_ran_out("TOFF")
        self.assertEqual(continuity.rehome_due(), [])

    def test_age_cutoff_only_rehomes_recent_pending_work(self):
        now = store.now()
        now_secs = continuity._secs(now)
        old = continuity._stamp(now_secs - 24 * 3600 - 1)
        edge = continuity._stamp(now_secs - 24 * 3600)
        with store.lock:
            continuity.clear("claude")
            for tid, fields in (
                ("old-failure", {"state": "failed", "at": old, "answeredAt": old, "account": "limit"}),
                ("old-queue", {"state": "queued", "at": old}),
                ("unknown-age", {"state": "failed", "at": "", "limit": "unknown time"}),
                ("recent-failure", {"state": "failed", "at": old, "answeredAt": edge, "account": "limit"}),
                ("recent-queue", {"state": "queued", "at": edge}),
                ("stopped", {"state": "stopped", "at": now, "account": "limit"}),
            ):
                self.thread(tid, engine="antigravity", run="idle")
                self.message(tid, principal="user", **fields)
            untouched = {tid: dict(store.state["threads"][tid])
                         for tid in ("old-failure", "old-queue", "unknown-age", "stopped")}
            original_messages = {m["thread"]: dict(m) for m in store.state["messages"] if m["thread"] in untouched}

        self.assertEqual(continuity.rehome_due(now), ["recent-failure", "recent-queue"])
        self.assertEqual([tid for tid, _ in self.started], ["recent-failure", "recent-queue"])
        self.assertEqual({tid: store.state["threads"][tid] for tid in untouched}, untouched)
        self.assertEqual({m["thread"]: m for m in store.state["messages"] if m["thread"] in untouched}, original_messages)

    def test_configured_age_cutoff_and_zero_disable(self):
        now = store.now()
        self.cfg["rehome_max_age_hours"] = 2
        with store.lock:
            continuity.clear("claude")
            t = self.thread("older-work", engine="antigravity", run="idle")
            msg = self.message("older-work", state="failed", limit="unknown time", at=stamp(-3 * 3600))
            t["limit"] = {"msg": msg["id"], "what": "run", "until": stamp(4 * 86400)}
        self.assertEqual(continuity.rehome_due(now), [])
        self.assertEqual(self.started, [])
        self.cfg["rehome_max_age_hours"] = 0
        self.assertEqual(continuity.rehome_due(now), ["older-work"])
        self.assertEqual(self.started, [("older-work", msg)])

    def test_a_reset_within_the_wait_is_waited_for_not_rehomed(self):
        self.cfg["wait_minutes"] = 45
        t = self.thread("TSOON", engine="codex", run="idle")
        msg = self.message("TSOON", state="failed", limit="in 10m")
        with store.lock:
            continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(600), "when": "in 10m"})
            store.state["accounts"]["claude"]["until"] = stamp(-30)
            limits.hold("TSOON", t, msg, "run", "in 10m")
        self.assertEqual(continuity.rehome_due(), [])
        self.assertEqual(t["engine"], "codex")

    def test_a_cloud_thread_never_moves_onto_pi(self):
        self.cfg["order"]["work"] = ["claude", "pi"]
        t = self.thread("T988", engine="claude", cloud=True, cloudProvider="claude", run="idle")
        self.message("T988", state="queued")
        self.assertEqual(continuity.rehome_due(), [])
        self.assertEqual((t["engine"], t["cloudProvider"]), ("claude", "claude"))

    def test_no_run_starts_on_an_engine_known_out(self):
        # 18 Dec 12:48: T988/T953/T961 switched to Claude started Claude runs at once, which failed on the weekly limit
        self.cfg["enabled"] = False
        t = self.thread("T953", engine="claude", run="idle")
        msg = self.message("T953", state="queued")
        REAL_START("T953", msg)
        self.assertEqual(self.slot, [])                         # it never got as far as a start
        self.assertEqual(msg["state"], "queued")
        claude_back = store.state["accounts"]["claude"]["until"]
        self.assertEqual(t["limit"], {**t["limit"], "msg": msg["id"], "what": "run", "engine": "claude", "prestart": True,
                                      "until": limits._stamp(continuity._secs(claude_back) + limits.MARGIN_SECS)})
        self.assertIn("start-held", self.decisions("T953"))
        self.assertTrue(t["now"].startswith("waits for claude: out until "))
        # the wait holds with the message queued (stranded() skips it), and runs it once Claude is back
        with store.lock:
            self.assertEqual(limits.due(), [])
            self.assertEqual(runs.stranded(), [])
        self.assertEqual(limits.resume_due(now=limits._stamp(continuity._secs(claude_back) + limits.MARGIN_SECS + 1)),
                         ["T953"])
        self.assertEqual([(tid, m["id"]) for tid, m in self.started], [("T953", msg["id"])])

    def test_the_start_guard_rehomes_when_another_engine_is_in(self):
        t = self.thread("T961", engine="claude", run="idle")
        msg = self.message("T961", state="queued", at=stamp(-2 * 86400))
        REAL_START("T961", msg)
        self.assertEqual(t["engine"], "codex")                  # (Codex is in: the next of the order after claude)
        self.assertNotIn("limit", t)
        self.assertEqual(self.slot, [("T961", msg["id"], "codex")])   # the start went on, on codex
        self.assertTrue(t["now"].startswith("next run on codex at "))

    def test_with_every_engine_out_the_start_guard_spawns_nothing(self):
        # 18 Dec, continuity on: antigravity, codex and claude all out. A queued message on codex moves to claude (back
        # soonest) and waits for ITS reset; one already on claude waits for claude's reset. No run starts either way
        spawned = []
        self.addCleanup(setattr, runs, "spawn", runs.spawn)
        runs.spawn = lambda *a, **kw: spawned.append(a) or (_ for _ in ()).throw(AssertionError("spawned"))
        with store.lock:
            continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(3.5 * 86400), "when": ""})
        claude_back = store.state["accounts"]["claude"]["until"]
        want = limits._stamp(continuity._secs(claude_back) + limits.MARGIN_SECS)
        on_codex = self.thread("T1075", engine="codex", run="idle")
        m1 = self.message("T1075", state="queued")
        REAL_START("T1075", m1)
        self.assertEqual(on_codex["engine"], "claude")
        self.assertEqual((on_codex["limit"]["until"], on_codex["limit"]["engine"], on_codex["limit"]["msg"]),
                         (want, "claude", m1["id"]))
        self.assertTrue(on_codex["now"].startswith("next run on claude at "))
        on_claude = self.thread("T988", engine="claude", run="idle")
        m2 = self.message("T988", state="queued")
        REAL_START("T988", m2)
        self.assertEqual(on_claude["engine"], "claude")                # nothing is back sooner than claude itself
        self.assertEqual((on_claude["limit"]["until"], on_claude["limit"]["engine"]), (want, "claude"))
        self.assertEqual((m1["state"], m2["state"]), ("queued", "queued"))
        self.assertEqual((spawned, self.slot, self.started), ([], [], []))
        self.assertEqual(continuity.rehome_due(), [])                  # and the loop starts nothing either

    def test_changing_the_engine_drops_the_old_engines_wait(self):
        t, msg = self.codex_ran_out()
        t["run"] = "idle"
        with store.lock:
            store.state["accounts"]["claude"]["until"] = stamp(-30)
            self.assertEqual(threads.change_engine("T1013", "claude", ""), "")
        self.assertNotIn("limit", t)                        # (T1013 kept 'until 2026-12-22' after its move to Claude)
        self.assertEqual(msg["state"], "queued")
        self.assertIn("limit-dropped", self.decisions("T1013"))

    def test_changing_to_an_engine_that_is_out_waits_for_ITS_reset(self):
        t, msg = self.codex_ran_out()
        t["run"] = "idle"
        t["limit"].pop("engine")                              # a wait from before the field: it is the old engine's
        claude_back = store.state["accounts"]["claude"]["until"]
        with store.lock:
            self.assertEqual(threads.change_engine("T1013", "claude", ""), "")
        self.assertEqual(t["limit"]["until"], limits._stamp(continuity._secs(claude_back) + limits.MARGIN_SECS))
        self.assertEqual((t["limit"]["engine"], t["limit"]["msg"]), ("claude", msg["id"]))

    def test_a_board_rest_survives_an_engine_change(self):
        t = self.thread("TREST", engine="codex", run="idle")
        msg = self.message("TREST", state="failed")
        t["limit"] = {"until": stamp(600), "msg": msg["id"], "what": "retry", "rest": "retry", "at": store.now()}
        with store.lock:
            threads.change_engine("TREST", "claude", "")
        self.assertEqual(t["limit"]["rest"], "retry")

    def test_a_notice_with_no_usable_time_never_shortens_a_known_reset(self):
        # scratch board, 19 Dec: codex out until 22 Dec; the decision engine on codex ended at 'usage limit' with
        # 'Dec 22' (a date, no time), read as 30 minutes, and mark_out cut codex's reset down to that
        codex_back = stamp(3 * 86400)
        with store.lock:
            continuity.mark_out({"engine": "codex", "kind": "limit", "until": codex_back, "when": "Dec 22"})
        want = limits._stamp(continuity._secs(codex_back) + limits.MARGIN_SECS)
        for when in ("Dec 22", "soon", "the 22nd"):
            with self.subTest(when=when):
                self.assertGreaterEqual(limits.until(when, engine="codex"), want)
        with store.lock:
            continuity.mark_out({"engine": "codex", "kind": "limit", "when": "Dec 22",
                                 "until": limits.until("Dec 22", engine="codex")}, "T1")
        self.assertGreaterEqual(store.state["accounts"]["codex"]["until"], codex_back)
        self.assertEqual(limits.until("Dec 22", engine="claude"),          # claude's own reset, 2h out, is used for claude
                         limits._stamp(continuity._secs(store.state["accounts"]["claude"]["until"]) + limits.MARGIN_SECS))

    def test_a_passed_time_of_day_uses_the_accounts_known_reset(self):
        lt = time.localtime()
        now = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 13, 48, 0, 0, 0, -1))
        back = now + 20 * 3600 + 90 * 60                      # the next morning, as the account's notice said
        with store.lock:
            store.state["accounts"]["claude"]["until"] = limits._stamp(back)
        when = "11am (Europe/Berlin)"
        self.assertEqual(limits.until(when, now), limits._stamp(now + limits.RETRY_SECS))     # as before, with no engine
        self.assertEqual(limits.until(when, now, engine="claude"), limits._stamp(back + limits.MARGIN_SECS))
        self.assertEqual(limits.until(when, now, engine="cloud:claude"), limits._stamp(back + limits.MARGIN_SECS))
        self.assertEqual(limits.until(when, now, engine="codex"), limits._stamp(now + limits.RETRY_SECS))  # codex is in


LOST = "the run ended with an error: Session not found: ab3ac6ad-3f3e-4504-a645-7e849facb273"


class FallbackBudget(Checked):
    """19 Dec: every decision first went through the engine out for ~4 days; runs whose session was gone rested and
    resumed it again and again; a failing chain went on by itself. Each is now one pass, then one question."""

    def setUp(self):
        super().setUp()
        store.DECISIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
        self.mark = store.DECISIONS_LOG.stat().st_size if store.DECISIONS_LOG.exists() else 0

    def decisions(self, tid="T1"):
        """Only what this test logged (the file is shared by the whole module)."""
        with open(store.DECISIONS_LOG, "rb") as f:
            f.seek(self.mark)
            rows = [json.loads(x) for x in f.read().decode("utf-8").splitlines() if x.strip()]
        return [r["decision"] for r in rows if r.get("thread") == tid]

    def test_a_decider_engine_marked_out_is_not_called_and_logs_no_retry(self):
        self.cfg["order"]["decider"] = ["codex", "claude"]
        self.addCleanup(setattr, agents, "agents_engine", agents.agents_engine)
        agents.agents_engine = lambda: "codex"
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(4 * 86400)})
        calls = []
        self.addCleanup(setattr, decider, "run_engine_codex", decider.run_engine_codex)
        decider.run_engine_codex = lambda prompt, cwd: calls.append("codex") or ("", {"error": "should not run"})
        self.addCleanup(setattr, decider, "ENGINE", decider.ENGINE)
        decider.ENGINE = decider.run_engine
        counter = TMP / "claude-calls.txt"
        counter.unlink(missing_ok=True)

        def claude_process(prompt, cwd):         # a real engine process: it counts its own starts on disk
            out = subprocess.run([sys.executable, "-I", "-c",
                                  "import sys,pathlib; p=pathlib.Path(sys.argv[1]); p.write_text(p.read_text()+'x' "
                                  "if p.exists() else 'x'); print(sys.argv[2])", str(counter), GOOD],
                                 capture_output=True, text=True, timeout=60)
            return out.stdout.strip(), {"secs": 0.1}
        self.addCleanup(setattr, decider, "ENGINE_FALLBACK", decider.ENGINE_FALLBACK)
        decider.ENGINE_FALLBACK = claude_process
        for _ in range(3):
            dec, _info, why, _ = decider.ask_engine("T1", self.message(), "decide", str(TMP), store.now())
            self.assertEqual((why, dec.get("decision")), ("", "continue"))
        self.assertEqual(calls, [])
        self.assertEqual(counter.read_text(), "xxx")
        kinds = self.decisions()
        self.assertNotIn("engine-retry", kinds)
        self.assertEqual(kinds.count("engine-fallback"), 3)

    def test_a_step_check_on_an_engine_marked_out_logs_no_retry(self):
        from board import steps
        self.cfg["order"]["decider"] = ["codex", "claude"]
        self.addCleanup(setattr, agents, "agents_engine", agents.agents_engine)
        agents.agents_engine = lambda: "codex"
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(4 * 86400)})
        self.addCleanup(setattr, decider, "ENGINE", decider.ENGINE)
        decider.ENGINE = decider.run_engine
        self.addCleanup(setattr, decider, "ENGINE_FALLBACK", decider.ENGINE_FALLBACK)
        decider.ENGINE_FALLBACK = lambda prompt, cwd: ("STEP: allow\nCLASS: local-work\nREASON: a local check", {"secs": 0.1})
        self.message()
        req = {"id": "stepreq00001", "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "ls"},
               "state": "deciding", "policy": {"classes": ["local-work"]}}
        store.state["permissions"].append(req)
        self.addCleanup(lambda: store.state["permissions"].remove(req) if req in store.state["permissions"] else None)
        steps._decide(req["id"])
        kinds = self.decisions()
        self.assertNotIn("engine-retry", kinds, "the engine known to be out was never called: nothing was retried")
        self.assertIn("engine-fallback", kinds)

    def test_a_limit_with_no_reset_is_out_for_wait_minutes(self):
        self.cfg["wait_minutes"] = 45
        until = continuity.unknown_until()
        self.assertGreater(store.ts(until) - time.time(), 44 * 60)
        self.assertLess(store.ts(until) - time.time(), 46 * 60)

    def test_a_lost_session_moves_the_thread_to_the_next_engine_and_keeps_the_account_in(self):
        self.cfg["order"]["work"] = ["claude", "codex"]
        msg = self.message()
        self.run_ends(msg, LOST)
        self.assertEqual(self.t["engine"], "codex")
        self.assertFalse(continuity.is_out("claude"))      # the conversation was gone, not the account
        self.assertEqual([m["id"] for _, m in self.started], [msg["id"]])
        self.assertNotIn("rest", self.decisions())
        self.assertIn("failover", self.decisions())

    def test_a_chain_exhausted_by_a_refused_model_hands_off_once_across_restart(self):
        self.cfg["order"]["work"] = ["claude", "codex"]
        first = self.message()
        self.run_ends(first, LOST)
        self.assertEqual(self.t["engine"], "codex")
        first.update(state="failed", answer=LOST)        # its restart on codex ran (the start is stubbed here)
        self.started.clear()
        self.t["run"] = "running"
        second = self.message(text="Fix the parser, again.")
        self.run_ends(second, fixtures()["codex-model"]["text"])
        self.assertEqual(self.t["engine"], "codex")         # no second pass along the order
        self.assertEqual((self.t["status"], self.t["run"]), ("need", "idle"))
        self.assertEqual(self.t["retry"]["exhausted"], "failover")
        self.assertTrue(self.t["handoff"])
        self.assertFalse(self.t["needs"])
        self.assertEqual(self.decisions().count("handoff"), 1)
        self.assertFalse(self.t.get("autoContinue") or self.t.get("limit") or self.t.get("rest"))
        self.assertEqual(self.started, [])                  # nothing starts it again by itself
        kinds = self.decisions()
        self.assertEqual(kinds.count("failover-exhausted"), 1)
        self.assertNotIn("rest", kinds)
        self.assertNotIn("outage-wait", kinds)
        store.flush(cache=False)
        code = (f"import json,sys; sys.path.insert(0, {str(HERE)!r})\n"
                "from board import limits, runs, store\n"
                "runs.sweep_queue()\n"
                "limits.resume_due()\n"
                "t = store.state['threads']['T1']\n"
                "print(json.dumps([t['needs'], bool(t.get('handoff')), sorted(store.procs), runs.stranded()]))")
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120,
                             env=dict(os.environ, BOARD_DATA=str(TMP)), cwd=str(HERE))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]), ["", True, [], []])

    def test_the_decision_prompt_survives_threads_added_while_it_is_built(self):
        import threading
        for i in range(400):
            self.thread(f"T{100 + i}", status="need")
        stop = threading.Event()

        def churn():
            n = 1000
            while not stop.is_set():
                with store.lock:
                    store.state["threads"][f"T{n}"] = {"title": "x", "status": "need"}
                    store.state["threads"].pop(f"T{n - 50}", None)
                n += 1
        worker = threading.Thread(target=churn, daemon=True)
        worker.start()
        try:
            msg = self.message(state="answered", answer="DONE: x")
            for _ in range(200):
                decisions.engine_prompt("T1", self.t, msg, {}, store.state["messages"], [])
        finally:
            stop.set()
            worker.join(5)


CAPACITY = ("the run ended with an error: Antigravity Remote Agents reached its running-environment limit; "
            "stop an unused cloud environment and retry.")


class OtherEndings(Checked):
    """19 Dec: 181 needs-you threads, none switched engine: Antigravity's cap on running environments was not read as
    an account notice, and a handoff the orchestrator gave up on went straight to the user."""

    def setUp(self):
        super().setUp()
        store.DECISIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
        self.mark = store.DECISIONS_LOG.stat().st_size if store.DECISIONS_LOG.exists() else 0

    decisions = FallbackBudget.decisions

    def test_antigravitys_environment_cap_moves_the_thread_and_leaves_the_account_in(self):
        # the cap belongs to the cloud VM lane (board/agy_vm_limit.py), not the account: local Antigravity runs and the
        # account's token quota stay usable (30 Dec: a VM limit had put the whole account out, local runs too)
        self.cfg["order"]["work"] = ["antigravity", "claude"]
        self.t["engine"] = "antigravity"
        msg = self.message()
        self.run_ends(msg, CAPACITY)
        self.assertEqual(self.t["engine"], "claude")
        self.assertEqual([m["id"] for _, m in self.started], [msg["id"]])
        self.assertFalse(continuity.is_out("antigravity"))
        self.assertNotIn(continuity.account("antigravity"), store.state.get("accounts") or {})
        self.assertNotIn("rest", self.decisions())

    def round_msg(self):
        """The orchestrator's round that listed the handoff, answered without acting on it."""
        return self.message(tid="ORCH", text="round", state="answered", answer="Checked.")["id"]

    def gave_up(self, misses=2, **kw):
        from board import rounds
        msg = self.message(state="failed", answer="the run broke off")
        self.t.update(run="idle", status="working", handoff={"item": "the run broke off 4 times in a row",
                      "why": "the board's automatic retries are used up", "msg": msg["id"], "at": store.now(),
                      "fromAgent": False}, **kw)
        with store.lock:
            rounds.box()["seen"]["T1"] = {"misses": misses, "handoff": dict(self.t["handoff"]), "msg": self.round_msg()}
            changed = rounds.reconcile_handoffs(time.time(), available_cloud=frozenset())
        return msg, changed

    def test_a_handoff_the_orchestrator_gave_up_on_moves_to_the_next_engine(self):
        self.cfg["order"]["work"] = ["claude", "codex"]
        msg, changed = self.gave_up()
        self.assertTrue(changed)
        self.assertEqual(self.t["engine"], "codex")
        self.assertNotIn("handoff", self.t)
        self.assertNotEqual(self.t["status"], "need")
        self.assertEqual((msg["state"], msg.get("now")), ("queued", True))   # the sweep starts it on codex
        self.assertIn("claude", self.t.get("handoverNote", ""))
        self.assertFalse(continuity.is_out("claude"))      # the thread's trouble, not the account's
        self.assertEqual(self.decisions().count("handoff-failover"), 1)

    def test_with_no_engine_left_the_given_up_handoff_still_asks_the_user(self):
        self.cfg["order"]["work"] = ["claude"]
        msg, _ = self.gave_up()
        self.assertEqual((self.t["engine"], self.t["status"]), ("claude", "need"))
        self.assertIn("unresolved after three review rounds", self.t["needs"])
        self.assertEqual(msg["state"], "failed")

    def test_with_continuity_off_the_given_up_handoff_asks_the_user_as_before(self):
        self.cfg["enabled"] = False
        self.cfg["order"]["work"] = ["claude", "codex"]
        self.gave_up()
        self.assertEqual((self.t["engine"], self.t["status"]), ("claude", "need"))

    def test_a_cloud_thread_without_a_provider_probe_is_not_moved(self):
        from board import rounds
        self.cfg["order"]["work"] = ["antigravity", "claude"]
        msg = self.message(state="failed")
        self.t.update(run="idle", cloud=True, cloudProvider="antigravity", engine="antigravity",
                      handoff={"item": "x", "why": "y", "msg": msg["id"], "at": store.now(), "fromAgent": False})
        with store.lock:
            rounds.box()["seen"]["T1"] = {"misses": 2, "handoff": dict(self.t["handoff"]), "msg": self.round_msg()}
            rounds.reconcile_handoffs(time.time())
        self.assertEqual(self.t["status"], "need")



class OutageResume(Checked):
    """19 Dec: ~170 threads whose chain ran out on usage limits and lost sessions stayed in needs-you after the accounts
    came back. A chain spent on an outage waits for an engine of the order to be in again, then the same message starts
    again once, by itself; a few times, then it asks."""

    def setUp(self):
        super().setUp()
        store.DECISIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
        self.mark = store.DECISIONS_LOG.stat().st_size if store.DECISIONS_LOG.exists() else 0
        self.cfg["order"]["work"] = ["claude", "codex"]
        store.state["accounts"] = {}

    decisions = FallbackBudget.decisions

    def after_floor(self, extra=5):
        return stamp(continuity.RESUME_FLOOR_SECS + extra)

    def both_signed_out(self):
        """Claude's sign-in fails, the thread moves to Codex, whose sign-in fails too: both out for hours."""
        msg = self.message()
        self.run_ends(msg, fixtures()["claude-auth"]["text"])
        self.assertEqual(self.t["engine"], "codex")
        self.assertEqual([m["id"] for _, m in self.started], [msg["id"]])
        self.started.clear()
        msg["state"], self.t["run"] = "running", "running"         # its restart on codex runs (the start is stubbed)
        self.run_ends(msg, fixtures()["codex-auth"]["text"])
        return msg

    def assert_waits(self, msg):
        self.assertFalse(self.t.get("chainExhausted"))
        self.assertNotIn("Retry it", self.t.get("needs") or "")
        self.assertEqual(self.t["run"], "idle")
        self.assertTrue(status_mod.is_outside_limit(self.t))       # the same wait a usage limit is
        self.assertEqual((self.t.get("parked") or {}).get("on"), "outside")
        self.assertFalse(status_mod.asks_user("T1", self.t))
        self.assertEqual(self.t["limit"]["msg"], msg["id"])
        self.assertEqual(msg["state"], "failed")
        self.assertEqual(self.started, [])                          # nothing restarted yet
        self.assertIn("outage-wait", self.decisions())
        self.assertNotIn("failover-exhausted", self.decisions())

    def test_a_chain_spent_on_an_outage_waits_instead_of_asking(self):
        msg = self.both_signed_out()
        self.assert_waits(msg)
        self.assertEqual(limits.resume_due(self.after_floor()), [])   # both still out
        self.assertEqual(self.started, [])

    def test_the_same_message_starts_again_once_when_an_engine_is_marked_in(self):
        msg = self.both_signed_out()
        self.assert_waits(msg)
        with store.lock:
            continuity.clear("codex")                             # a run elsewhere worked on codex again
        self.assertEqual(limits.resume_due(self.after_floor()), ["T1"])
        self.assertEqual(limits.resume_due(self.after_floor()), [])
        self.assertEqual([(tid, m["id"]) for tid, m in self.started], [("T1", msg["id"])])
        self.assertEqual(msg["state"], "queued")
        self.assertNotIn("limit", self.t)
        self.assertEqual(len(self.t["outageResumes"]), 1)
        self.assertEqual(self.decisions().count("outage-resume"), 1)

    def test_the_same_message_starts_again_once_when_the_reset_passes(self):
        msg = self.both_signed_out()
        self.assert_waits(msg)
        later = stamp(continuity.OUT_SECS["auth"] + 120)
        self.assertEqual(limits.resume_due(later), ["T1"])
        self.assertEqual(limits.resume_due(later), [])
        self.assertEqual([m["id"] for _, m in self.started], [msg["id"]])

    def test_the_wait_and_the_restart_survive_a_board_restart(self):
        msg = self.both_signed_out()
        self.assert_waits(msg)
        store.flush(cache=False)
        code = (f"import json,sys; sys.path.insert(0, {str(HERE)!r})\n"
                "from board import continuity, limits, runs, store\n"
                "started = []\n"
                "runs.start_run = lambda tid, m: started.append([tid, m['text'], m['state']])\n"   # no engine runs here
                "runs.sweep_queue()\n"
                "after = sys.argv[1]\n"
                "first = limits.resume_due(after)\n"
                "with store.lock:\n"
                "    continuity.clear('codex')\n"
                "second = limits.resume_due(after)\n"
                "third = limits.resume_due(after)\n"
                "t = store.state['threads']['T1']\n"
                "print(json.dumps([first, second, third, started, len(t.get('outageResumes') or []), 'limit' in t]))")
        out = subprocess.run([sys.executable, "-I", "-c", code, self.after_floor()], capture_output=True, text=True,
                             timeout=120, env=dict(os.environ, BOARD_DATA=str(TMP)), cwd=str(HERE))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]),
                         [[], ["T1"], [], [["T1", msg["text"], "queued"]], 1, False])

    def test_a_lost_session_waits_then_starts_fresh_on_the_same_message(self):
        first = self.message()
        self.run_ends(first, LOST)
        self.assertEqual(self.t["engine"], "codex")
        self.started.clear()
        self.t.update(run="running", codex_sid="gone-thread-id")
        first["state"] = "running"
        self.run_ends(first, LOST)
        self.assert_waits(first)
        self.assertNotIn("codex_sid", self.t)                     # the conversation is gone: a fresh one, with a hand-over
        self.assertIn("session lost", self.t.get("handoverNote", ""))
        self.assertEqual(limits.resume_due(stamp(10)), [])          # not at once: a short pause first
        self.assertEqual(limits.resume_due(self.after_floor()), ["T1"])
        self.assertEqual([m["id"] for _, m in self.started], [first["id"]])

    def test_after_the_restarts_are_used_up_the_next_outage_hands_off(self):
        msg = self.both_signed_out()
        for _ in range(continuity.RESUMES_MAX):
            self.assert_waits(msg)
            with store.lock:
                continuity.clear("codex")
            self.assertEqual(limits.resume_due(self.after_floor()), ["T1"])
            self.assertEqual(len(self.started), 1)
            self.started.clear()
            msg["state"], self.t["run"] = "running", "running"
            self.run_ends(msg, fixtures()["codex-auth"]["text"])
        self.assertEqual(self.t["retry"]["exhausted"], "outage")
        self.assertTrue(self.t["handoff"])
        self.assertFalse(self.t["needs"])
        self.assertEqual(self.decisions().count("handoff"), 1)
        self.assertNotIn("limit", self.t)
        self.assertEqual(limits.resume_due(stamp(continuity.OUT_SECS["auth"] + 120)), [])
        self.assertEqual(self.started, [])
        self.assertEqual(self.decisions().count("outage-resume"), continuity.RESUMES_MAX)
        self.assertEqual(self.decisions().count("failover-exhausted"), 1)



class ParkedOnStart(Checked):
    """board/parked.py in this process, for what the board-start check (tests/test_parked_recovery.py) cannot run without
    a real cloud engine: a Codex cloud thread left at "Cloud request unresolved"."""

    def setUp(self):
        super().setUp()
        Cloud._stub_cloud_providers(self, codex="", antigravity="", claude="")
        self.cfg["order"]["work"] = ["codex", "claude"]
        store.state["accounts"] = {}
        self.t.update(run="idle", status="need", engine="codex", cloud=True, cloudProvider="codex",
                      needs=cloudturns.WAIT)
        self.msg = self.message(state="failed", answer="the run ended")

    def test_with_its_guard_retired_the_cloud_thread_moves_to_the_next_cloud_engine_once(self):
        from board import parked
        self.assertEqual(parked.recover(start=False), ["T1"])
        self.assertEqual((self.t["cloudProvider"], self.t["engine"]), ("claude", "claude"))
        self.assertEqual((self.msg["state"], self.msg.get("now")), ("queued", True))
        self.assertEqual(self.t["parkedRecovered"]["ending"], "cloud")
        self.assertEqual(parked.recover(start=False), [])                 # a second pass changes nothing

    def test_with_its_guard_still_held_it_is_left_alone(self):
        from board import parked
        cloudturns.guard("T1").mkdir(parents=True)                          # a legacy guard folder: active, fail closed
        self.addCleanup(shutil.rmtree, cloudturns.guard("T1"), ignore_errors=True)
        self.assertEqual(parked.recover(start=False), [])
        self.assertEqual((self.t["engine"], self.t["needs"], self.msg["state"]), ("codex", cloudturns.WAIT, "failed"))
        self.assertTrue(cloudturns.has_guard("T1"))                         # never retired here
        self.assertNotIn("parkedRecovered", self.t)

    def test_a_legacy_exhausted_model_question_is_handed_off_once(self):
        from board import parked
        self.t.update(cloud=False, needs="Every engine in your work order failed. Retry it, or move it to done?",
                      chainExhausted={"at": store.now(), "msg": self.msg["id"],
                                      "why": "every engine in your work order failed within 6 h, the last with model "
                                             "refused on codex"})
        self.t.pop("cloudProvider")
        self.msg["account"] = "model"
        self.assertEqual(parked.recover(start=False), ["T1"])
        self.assertEqual(parked.recover(start=False), [])
        self.assertEqual(self.t["retry"]["exhausted"], "failover")
        self.assertFalse(self.t["needs"])
        pending = store.state["orchEvents"]["pending"]
        self.assertEqual(sum(e["decision"] == "handoff" and e["thread"] == "T1" for e in pending), 1)


if __name__ == "__main__":
    unittest.main()


UNKNOWN = "Error: the backend refused the request (code 7, internal)."      # an ending no signature knows


class FailingWithAnUnknownEnding(Base):
    """Two failed runs in a row on one engine, whatever their ending says, hand the thread to the next engine of its
    order (18-19 Dec: the orchestrator failed 95 runs in a row on an exhausted engine whose wording the board did not
    know, and no orchestrator ran for 29 h)."""

    def two_failures(self, tid, t):
        first = self.message(tid, "What is open?")
        self.run_ends(first, UNKNOWN, tid=tid)
        self.assertEqual(t["engine"], "claude", "one failure is not enough to call an engine out")
        self.assertEqual(self.started, [])
        second = self.message(tid, "What is open now?")
        self.run_ends(second, UNKNOWN, tid=tid)
        return second

    def test_the_orchestrator_moves_on_its_second_failure_in_a_row(self):
        orch = self.thread("ORCH")
        msg = self.two_failures("ORCH", orch)
        self.assertEqual(orch["engine"], "codex")
        self.assertEqual(self.started, [("ORCH", msg)])
        self.assertTrue(continuity.is_out("claude"), "the next thread does not try it first either")
        kinds = [d["decision"] for d in store.recent_decisions("ORCH", n=50)]
        self.assertIn("engine-failing", kinds)
        self.assertIn("failover", kinds)
        self.assertIn("moved from claude to codex", continuity.row_note(orch))

    def test_a_work_thread_moves_on_its_second_failure_in_a_row(self):
        msg = self.two_failures("T1", self.t)
        self.assertEqual(self.t["engine"], "codex")
        self.assertEqual(self.started, [("T1", msg)])

    def test_two_unknown_endings_of_one_thread_leave_the_account_in_for_the_others(self):
        other = self.thread("T2")
        self.two_failures("T1", self.t)
        self.assertEqual(self.t["engine"], "codex")                    # this thread goes on by its order
        self.assertFalse(continuity.is_out("claude"))                  # no other thread is moved or held for it
        self.assertEqual(other["engine"], "claude")
        self.assertNotIn("claude", store.state.get("accounts") or {})

    def test_a_real_usage_limit_still_marks_the_account_out_for_every_thread(self):
        other = self.thread("T2")
        self.run_ends(self.message("T1", "Go on."), NOTICE, tid="T1")
        self.assertTrue(continuity.is_out("claude"))
        self.assertEqual(other["engine"], "claude")

    def test_auth_refresh_timeout_leaves_the_account_available_until_a_sign_out(self):
        self.cfg["order"]["work"] = ["antigravity", "codex"]
        self.t["engine"] = "antigravity"
        self.run_ends(self.message(), AUTH_TIMEOUT)
        self.assertFalse(continuity.is_out("antigravity"))
        self.assertEqual(self.t["engine"], "antigravity")
        self.assertEqual(self.started, [])

        self.run_ends(self.message(), fixtures()["antigravity-auth"]["text"])
        self.assertTrue(continuity.is_out("antigravity"))
        self.assertEqual(store.state["accounts"]["antigravity"]["kind"], "auth")

    def test_an_answered_run_in_between_starts_the_count_again(self):
        first = self.message()
        self.run_ends(first, UNKNOWN)
        ok = self.message(text="And now?")
        self.run_ends(ok, "Parser fixed.\nDONE: parser fixed\nLEFT: nothing", is_error=False)
        third = self.message(text="Next?")
        self.run_ends(third, UNKNOWN)
        self.assertEqual(self.t["engine"], "claude")
        self.assertEqual(self.t["failStreak"]["n"], 1)


class OrchestratorOnAnEngineKnownOut(Base):
    """The orchestrator whose engine is already known to be out moves by its own order before its run starts: no
    failed start on that engine first."""

    def test_it_moves_before_the_start(self):
        orch = self.thread("ORCH", run="idle")
        with store.lock:
            continuity.mark_out({"engine": "claude", "kind": "limit", "when": "resets in 3h",
                                 "until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * 3600))})
        msg = self.message("ORCH", "What is open?", state="queued")
        held, first = runs.engine_known_out("ORCH", msg)
        self.assertEqual((held, first), (False, msg))
        self.assertEqual(orch["engine"], "codex")
        self.assertEqual(msg["failoverFrom"], "claude")
        self.assertIn("failover", self.decisions("ORCH"))

    def test_a_success_after_an_old_codex_outage_unblocks_the_next_orchestrator_start(self):
        old = {"from": "codex", "to": "claude", "at": stamp(-2 * 86400), "until": stamp(2 * 86400)}
        orch = self.thread("ORCH", run="idle", failovers=[old])
        with store.lock:
            continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(3 * 3600)})
            self.assertTrue(continuity.clear("cloud:codex", started_at=stamp(-60)))
        msg = self.message("ORCH", "What is open?", state="queued")
        self.assertEqual(runs.engine_known_out("ORCH", msg), (False, msg))
        self.assertEqual(orch["engine"], "codex")
        self.assertTrue(continuity.is_out("claude"))

    def test_an_engine_that_is_in_starts_as_it_is(self):
        orch = self.thread("ORCH", run="idle")
        msg = self.message("ORCH", "What is open?", state="queued")
        self.assertEqual(runs.engine_known_out("ORCH", msg), (False, None))
        self.assertEqual(orch["engine"], "claude")


class PiIsAlwaysLast(Base):
    """The user pays extra for Pi: no chain ever picks it while another engine of the order is in (20 Dec: with the
    order antigravity, codex, claude, pi a failed Claude went round to Pi before antigravity and codex)."""

    def setUp(self):
        super().setUp()
        self.cfg["order"] = {k: ["antigravity", "codex", "claude", "pi"] for k in ("work", "decider", "review", "probe")}
        self.cfg["order"]["orch"] = ["antigravity", "codex", "claude"]

    def out(self, engine):
        with store.lock:
            continuity.mark_out({"engine": engine, "kind": "limit", "when": "resets in 3h",
                                 "until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * 3600))})

    def test_no_chain_picks_pi_while_another_engine_is_in(self):
        engines_ = ["antigravity", "codex", "claude"]
        for failed in engines_:
            for others_out in ([], *[[e] for e in engines_ if e != failed]):
                store.state["accounts"] = {}
                for e in others_out:
                    self.out(e)
                t = self.thread("T1", engine=failed)
                ins = [e for e in engines_ if e != failed and e not in others_out]
                picked = continuity.next_engine(t, failed, "work", "T1")
                self.assertNotEqual(picked, "pi", (failed, others_out))
                self.assertIn(picked, ins, (failed, others_out))
                chain = continuity.decider_chain(failed)
                self.assertEqual(chain[-1], "pi", chain)
                self.assertEqual(continuity.order("work")[-1], "pi")

    def test_pi_is_used_only_when_every_other_engine_is_out(self):
        for e in ("antigravity", "codex"):
            self.out(e)
        t = self.thread("T1", engine="claude")
        self.assertEqual(continuity.next_engine(t, "claude", "work", "T1"), "pi")

    def test_an_order_that_names_pi_first_still_asks_it_last(self):
        self.cfg["order"]["work"] = ["pi", "claude", "codex"]
        self.assertEqual(continuity.order("work"), ["claude", "codex", "pi"])

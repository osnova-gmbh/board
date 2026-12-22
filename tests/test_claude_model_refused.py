"""A Claude model the account refuses is that model's problem, not the account's: the thread goes on with the same message
on the model before it in its family, every other thread stays where it is, and the owner hears it once. The runs here
are the board's real ones, local and cloud, against a stand-in Claude CLI that refuses a model (no model is called).
Also here: which model a run without a named one takes, and that a named one survives a turn on another engine."""
import itertools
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

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-model-refused-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, cloud, cloudoverflow, comeback, config, continuity, decisions, events, limits, reviews, runs, store, threads
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

FIXTURES = HERE / "tests" / "fixtures" / "continuity"
sys.path.insert(0, str(FIXTURES))
import stand_in

OPUS, OPUS_BEFORE = "claude-opus-5-6", "claude-opus-5-5"
SONNET, SONNET_BEFORE = "claude-sonnet-5-6", "claude-sonnet-5-5"
REFUSED = json.loads((FIXTURES / "claude-model.json").read_text(encoding="utf-8"))["text"]
UNNAMED = json.loads((FIXTURES / "claude-model-400.json").read_text(encoding="utf-8"))["text"]
LIMIT = json.loads((FIXTURES / "claude-limit.json").read_text(encoding="utf-8"))["text"]
FAST = {"BOARD_CLOUD_SEND_RETRY_S": "0.2", "BOARD_CLOUD_START_POLL_S": "0.2", "BOARD_CLOUD_READY_POLL_S": "0.2",
        "BOARD_CLOUD_LAUNCH_GAP": "0"}
IDS = itertools.count()              # one board store for the whole file: a finished message's id is never used again
WORK = TMP / "work"
WORK.mkdir()
subprocess.run(["git", "init", "-q", str(WORK)], check=True)
subprocess.run(["git", "-C", str(WORK), "remote", "add", "origin", "https://github.com/osnova-gmbh/board.git"], check=True)


def stamp(ahead=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead))


class Board(unittest.TestCase):
    """The board's own state, settings file and run reader; its Claude CLI is the stand-in."""

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="case-", dir=TMP))
        self.ctl = self.dir / "ctl.json"
        self.settings()
        store.procs.clear()
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        config._refused.clear()
        claude = stand_in.make_python_cli(TMP / "bin", FIXTURES / "fake_refusing_claude.py", name="claude")
        # the other engine of the order is a program that ends at once: no thread that moves ever reaches a real account
        codex = stand_in.make_python_cli(TMP / "bin", FIXTURES / "no_engine.py", name="codex")
        self.decided = []
        plan = cloud.run_config
        for p in (mock.patch.object(agents, "find_codex", lambda: codex),
                  mock.patch.object(config, "SETTINGS_FILE", self.dir / "settings.json"),
                  mock.patch.object(config, "CLAUDE", claude),
                  mock.patch.dict(os.environ, {"FAKE_CLAUDE_CTL": str(self.ctl), "BOARD_CODEX_CLOUD": codex, **FAST}),
                  # the board's own plan of a cloud run, but its session is looked at every second
                  mock.patch.object(cloud, "run_config", lambda *a: dict(plan(*a), poll=1)),
                  # what follows an answer (its summary, the decision) is another model's work
                  mock.patch.object(runs.summaries, "summarize_then_settle"),
                  mock.patch.object(runs.summaries, "summarize"),
                  mock.patch.object(decisions, "decide_next", lambda tid, msg, summ: self.decided.append(tid)),
                  mock.patch.object(reviews, "deliver_review", lambda *a: self.decided.append(a[0]))):
            p.start()
            self.addCleanup(p.stop)
        self.refuse({})

    def settings(self, **more):
        order = more.pop("order", ["claude", "codex"])
        (self.dir / "settings.json").write_text(json.dumps({
            "continuity": {"enabled": True, "wait_minutes": 0, "order": {"work": order, "review": order, "orch": order}},
            "cloud_helper": False, **more}), encoding="utf-8")

    def refuse(self, models, **more):
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), "refuse_models": models} | more), encoding="utf-8")

    def thread(self, tid, **kw):
        t = {"id": tid, "title": "fix the parser", "goal": "parser tests pass", "engine": "claude", "model": "", "ccid": "",
             "effort": "high", "run": "idle", "status": "working", "cwd": str(WORK), "options": [], **kw}
        store.state["threads"][tid] = t
        return t

    def message(self, tid, text="Fix the parser.", **kw):
        m = {"id": f"m{next(IDS)}", "thread": tid, "text": text, "at": store.now(), "state": "queued",
             "principal": "user", **kw}
        store.state["messages"].append(m)
        return m

    def run_until_settled(self, tid, msg, secs=90):
        """The message's run, and every run it leads to, as the board starts and reads them."""
        runs.start_run(tid, msg)
        end = time.monotonic() + secs
        while time.monotonic() < end:
            with store.lock:
                if tid not in store.procs and msg.get("state") not in ("queued", "running") \
                        and store.state["threads"][tid].get("run") != "running":
                    return
            time.sleep(0.05)
        log = pathlib.Path(store.state["threads"][tid].get("log") or "")
        self.fail(f"{tid} still {msg.get('state')} after {secs} s: {log.read_text(encoding='utf-8')[-3000:] if log.is_file() else ''}")

    def models_asked(self, kind="run", folder="fake"):
        calls = self.dir / folder / "calls.jsonl"
        rows = [json.loads(x) for x in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
        return [r.get("model") for r in rows if r["kind"] == kind]


class LocalRun(Board):
    def owner_lines(self):
        """The lines about the refused model that reach the orchestrator's row."""
        limits.flush_rest_events()
        with store.lock:
            return sum(OPUS in e["line"] for e in events.events_box()["pending"])

    def test_the_same_message_goes_on_on_the_model_before_it_and_the_account_stays_in(self):
        self.refuse({OPUS: REFUSED})
        other = self.thread("T2", model="opus")
        waiting = self.message("T2")
        t = self.thread("T1", model=OPUS)
        msg = self.message("T1")
        self.run_until_settled("T1", msg)
        self.assertEqual(self.models_asked(), [OPUS, OPUS_BEFORE])
        self.assertEqual((msg["state"], t["engine"], t["model"]), ("answered", "claude", OPUS))
        self.assertFalse(continuity.is_out("claude"))
        # the other thread is not touched: same engine, no hand-over, and its message runs on its own model
        self.assertEqual(continuity.rehome_due(), [])
        self.assertEqual((other["engine"], waiting["state"]), ("claude", "queued"))
        self.assertNotIn("handoverNote", other)
        self.run_until_settled("T2", waiting)
        self.assertEqual((self.models_asked()[2:], waiting["state"]), ([OPUS_BEFORE], "answered"))

    def test_sonnet_goes_on_on_the_sonnet_before_it(self):
        self.refuse({SONNET: UNNAMED})
        msg = self.message("T1")
        self.thread("T1", model=SONNET)
        self.run_until_settled("T1", msg)
        self.assertEqual((self.models_asked(), msg["state"]), ([SONNET, SONNET_BEFORE], "answered"))

    def test_later_runs_do_not_ask_for_the_refused_model_until_the_time_is_over(self):
        self.refuse({OPUS: REFUSED})
        self.thread("T1", model=OPUS)
        self.run_until_settled("T1", self.message("T1"))
        self.thread("T2", model=OPUS)
        self.run_until_settled("T2", self.message("T2"))
        self.assertEqual(self.models_asked(), [OPUS, OPUS_BEFORE, OPUS_BEFORE])
        config._refused[OPUS] = time.time() - 1
        self.refuse({})
        self.run_until_settled("T2", self.message("T2", "Go on."))
        self.assertEqual(self.models_asked()[3:], [OPUS])

    def test_two_threads_refused_at_the_same_time_both_go_on(self):
        self.refuse({OPUS: UNNAMED})
        first, second = self.thread("T1", model=OPUS), self.thread("T2", model=OPUS)
        one, two = self.message("T1"), self.message("T2")
        started = reading_waits(self)
        runs.start_run("T1", one)
        runs.start_run("T2", two)
        started.set()
        end = time.monotonic() + 90
        while time.monotonic() < end and not (one["state"] == two["state"] == "answered"):
            time.sleep(0.05)
        self.assertEqual((one["state"], two["state"]), ("answered", "answered"))
        self.assertEqual(sorted(self.models_asked()), [OPUS_BEFORE, OPUS_BEFORE, OPUS, OPUS])
        self.assertEqual((first["engine"], second["engine"]), ("claude", "claude"))
        self.assertEqual(self.owner_lines(), 1)

    def test_the_owner_is_told_once(self):
        self.refuse({OPUS: REFUSED})
        for tid in ("T1", "T2"):
            self.thread(tid, model=OPUS)
            self.run_until_settled(tid, self.message(tid))
        self.assertEqual(self.owner_lines(), 1)

    def test_a_model_with_none_before_it_moves_only_its_own_thread(self):
        """No other Claude model takes over: the thread follows the user's order, and the account still stays in."""
        self.settings(order=["claude"])
        self.refuse({OPUS_BEFORE: REFUSED.replace(OPUS, OPUS_BEFORE)})
        t = self.thread("T1", model="opus")
        msg = self.message("T1")
        self.run_until_settled("T1", msg)
        self.assertEqual((self.models_asked(), msg["state"], msg["account"]), ([OPUS_BEFORE], "failed", "model"))
        self.assertEqual(t["engine"], "claude")
        self.assertFalse(continuity.is_out("claude"))

    def test_the_usage_limit_still_marks_the_account_out(self):
        self.settings(order=["claude"])
        self.refuse({OPUS: LIMIT})
        self.thread("T1", model=OPUS)
        msg = self.message("T1")
        self.run_until_settled("T1", msg)
        self.assertEqual(self.models_asked(), [OPUS])
        self.assertTrue(continuity.is_out("claude"))
        self.assertEqual(store.state["accounts"]["claude"]["kind"], "limit")

    def test_a_declined_task_an_overload_and_a_policy_message_refuse_no_model(self):
        for name in ("none-declined-task", "none-overloaded", "none-usage-policy"):
            with self.subTest(name):
                text = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["text"]
                self.refuse({OPUS: text})
                self.thread(name, model=OPUS)
                msg = self.message(name)
                before = len(self.models_asked())
                self.run_until_settled(name, msg)
                self.assertEqual(self.models_asked()[before:], [OPUS])
                self.assertFalse(continuity.is_out("claude"))
                self.assertEqual(agents.claude_model("T9", {"model": OPUS}), OPUS)

    def test_continuity_turned_off_changes_nothing_about_it(self):
        self.settings(continuity={"enabled": False})
        self.refuse({OPUS: REFUSED})
        self.thread("T1", model=OPUS)
        msg = self.message("T1")
        self.run_until_settled("T1", msg)
        self.assertEqual((self.models_asked(), msg["state"]), ([OPUS, OPUS_BEFORE], "answered"))

    def test_a_review_starts_again_on_the_model_before_it(self):
        for where, kind in (("local", "run"), ("cloud", "cloud-create")):
            with self.subTest(where):
                config._refused.clear()
                self.settings(default_where=where)
                self.refuse({OPUS: REFUSED}, dir=str(self.dir / where))
                self.thread("T1")
                self.message("T1", state="answered", answer="Fixed.\nDONE: parser")
                review = self.thread("T2", kind="review", reviewOf="T1", reviewKind="quality", reviewLevel="deep", model=OPUS)
                msg = self.message("T2", "Independent quality review", review="quality")
                self.run_until_settled("T2", msg)
                self.assertEqual(self.models_asked(kind, where), [OPUS, OPUS_BEFORE])
                self.assertEqual((review["engine"], msg["state"]), ("claude", "answered"))
                self.assertFalse(continuity.is_out("claude"))

    def test_a_one_shot_call_is_made_again_on_the_model_before_it(self):
        from board import engines
        self.refuse({SONNET: REFUSED.replace(OPUS, SONNET)})
        reply, info = engines.get("claude").ask("Say something.", str(self.dir), model=SONNET)
        self.assertEqual(self.models_asked("json")[:1], [SONNET])
        self.assertTrue(reply)
        self.assertNotIn("error", info)
        self.assertFalse(continuity.is_out("claude"))


def reading_waits(case):
    """No run is read before the returned event is set: neither thread knows of the other's refusal when it asks."""
    gate = threading.Event()
    real = runs.read_run

    def read(*a, **kw):
        gate.wait(30)
        return real(*a, **kw)
    p = mock.patch.object(runs, "read_run", read)
    p.start()
    case.addCleanup(p.stop)
    return gate


class CloudRun(Board):
    def cloud(self, tid, **kw):
        return self.thread(tid, cloud=True, cloudProvider="claude", **kw)

    def assert_goes_on(self, t, msg):
        self.assertEqual(self.models_asked("cloud-create"), [OPUS, OPUS_BEFORE])
        self.assertEqual((msg["state"], t["cloudProvider"], t["cloudModel"]), ("answered", "claude", OPUS_BEFORE))
        self.assertFalse(continuity.is_out("claude"))

    def test_a_session_the_cloud_refuses_to_make_is_made_on_the_model_before_it(self):
        self.refuse({OPUS: UNNAMED})
        t = self.cloud("T1", model=OPUS, cloudPick=OPUS)
        msg = self.message("T1")
        self.run_until_settled("T1", msg)
        self.assert_goes_on(t, msg)

    def test_a_session_whose_turn_ends_on_the_refusal_is_replaced(self):
        self.refuse({OPUS: REFUSED}, refuse_in_turn=True)
        t = self.cloud("T1", cloudPick=OPUS)
        msg = self.message("T1")
        self.run_until_settled("T1", msg)
        self.assert_goes_on(t, msg)
        # the thread's next message goes into that session: nothing starts over once 5.6 may be tried again
        config._refused.clear()
        self.assertEqual(cloud.session(t), t["cloudSid"])

    def test_a_running_session_of_another_thread_is_kept_and_a_new_one_takes_the_model_before(self):
        self.refuse({OPUS: UNNAMED})
        going = self.cloud("T2", cloudPick=OPUS, cloudSid="session_live", cloudModel=OPUS, cloudEffort="high")
        self.cloud("T1", cloudPick=OPUS)
        self.run_until_settled("T1", self.message("T1"))
        self.assertEqual(cloud.session(going), "session_live")
        new = self.cloud("T3", cloudPick=OPUS)
        msg = self.message("T3")
        self.run_until_settled("T3", msg)
        self.assertEqual((self.models_asked("cloud-create")[2:], msg["state"]), ([OPUS_BEFORE], "answered"))
        config._refused.clear()
        self.assertEqual(cloud.session(new), new["cloudSid"])


class ModelSetting(Board):
    """board-settings.json "models": what runs without a model of their own take."""
    UNSIZED = (("ORCH", {}), ("T1", {"kind": "review"}), ("T2", {"kind": "probe"}), ("T3", {}))

    def test_the_orchestrator_reviews_probes_and_unsized_threads_follow_it(self):
        for tid, t in self.UNSIZED:
            with self.subTest(tid):
                self.settings()
                self.assertEqual(agents.claude_model(tid, t), OPUS_BEFORE)
                self.assertEqual(cloud.model(dict(t, cloud=True, cloudProvider="claude")), OPUS_BEFORE)
                self.settings(models={"large": OPUS})
                self.assertEqual(agents.claude_model(tid, t), OPUS)
                self.assertEqual(cloud.model(dict(t, cloud=True, cloudProvider="claude")), OPUS)

    def test_a_review_thread_without_a_model_starts_on_it(self):
        self.settings(models={"large": OPUS})
        self.thread("T1")
        self.message("T1", state="answered", answer="Fixed.")
        self.thread("T2", kind="review", reviewOf="T1", reviewKind="quality", model="")
        with mock.patch.object(runs, "launch") as launch:
            reviews.start_review("T2", self.message("T2", review="quality"), "quality")
        self.assertEqual(runs.launch_facts(launch.call_args.args[2])["model"], OPUS)

    def test_opus_plans_sonnet_executes_is_no_model_for_them(self):
        self.settings(models={"large": "opusplan"})
        for tid, t in self.UNSIZED:
            self.assertEqual(agents.claude_model(tid, t), OPUS_BEFORE, tid)

    def test_codex_still_takes_its_large_model_for_them(self):
        self.settings(models={"large": "sonnet"})
        for tid, t in self.UNSIZED:
            self.assertEqual(config.codex_pick(dict(t, id=tid, engine="codex"))[0], config.CODEX_MODEL_LARGE, tid)


class NamedModel(Board):
    """A model somebody named for a Claude thread is there again when the thread comes back to Claude."""

    def back_on_claude(self, t):
        with store.lock:
            store.state["accounts"].clear()
            t["failovers"], t["run"] = [], "idle"
            msg = next(m for m in store.state["messages"] if m["thread"] == t["id"])
            msg["state"] = "failed"
            self.assertTrue(continuity.failover(t["id"], t, msg, {"engine": "codex", "kind": "limit", "until": stamp(7200)},
                                                available_cloud={"claude", "codex"}))

    def leave(self, t, move=None):
        msg = self.message(t["id"], state="failed")
        sig = {"engine": "claude", "kind": "limit", "until": stamp(7200)}
        with store.lock, mock.patch.object(agents, "engine_missing", return_value=""):
            self.assertTrue(continuity.failover(t["id"], t, msg, sig, available_cloud={"claude", "codex"}))
        self.assertNotIn("claude", t["model"])

    def test_it_survives_a_failover_and_the_way_back(self):
        for where in ({}, {"cloud": True, "cloudProvider": "claude", "cloudPick": SONNET}):
            for size in ("", "large"):
                with self.subTest(where=where, size=size), mock.patch.object(agents, "engine_missing", return_value=""):
                    store.state["messages"].clear()
                    store.state["accounts"] = {}
                    t = self.thread("T1", model=SONNET, size=size, **where)
                    self.leave(t)
                    self.back_on_claude(t)
                    self.assertEqual((t["engine"], t["model"]), ("claude", SONNET))

    def test_a_thread_without_one_takes_the_default_again(self):
        with mock.patch.object(agents, "engine_missing", return_value=""):
            t = self.thread("T1", size="large")
            self.leave(t)
            self.back_on_claude(t)
        self.assertEqual((t["engine"], agents.claude_model("T1", t)), ("claude", OPUS_BEFORE))

    def test_a_model_picked_for_the_cloud_session_alone_survives_too(self):
        t = self.thread("T1", size="small")
        self.assertEqual(cloud.set_cloud("T1", True, pick=OPUS), "")
        self.leave(t)
        with mock.patch.object(agents, "engine_missing", return_value=""):
            self.back_on_claude(t)
        self.assertEqual(cloud.model(t), OPUS)

    def test_it_survives_the_overflow_and_an_engine_change_by_hand(self):
        t = self.thread("T1", model=SONNET, cloud=True, cloudProvider="claude", cloudPick=SONNET)
        with store.lock:
            cloudoverflow._move("T1", t, "codex", "full", None, requeue=False)
            self.assertEqual(t["engine"], "codex")
            cloudoverflow._move("T1", t, "claude", "Codex is out", None, requeue=False)
        self.assertEqual(cloud.model(t), SONNET)
        local = self.thread("T2", model=SONNET)
        self.assertEqual(threads.change_engine("T2", "codex", ""), "")
        self.assertEqual(threads.change_engine("T2", "claude", ""), "")
        self.assertEqual(agents.claude_model("T2", local), SONNET)
        self.assertEqual(threads.change_engine("T2", "codex", ""), "")
        self.assertEqual(threads.change_engine("T2", "claude", "opus"), "")       # a new choice wins
        self.assertEqual(agents.claude_model("T2", local), OPUS_BEFORE)


class EnginesLeftOut(Board):
    """An engine the user took out of continuity's order gets no work by any other way."""

    def full_cloud(self):
        for i in range(25):
            self.thread(f"R{i}", cloud=True, cloudProvider="claude", run="running")
        return self.thread("T1", cloud=True, cloudProvider="claude", cloudPick=OPUS_BEFORE)

    def test_a_full_claude_cloud_overflows_only_to_an_engine_of_the_order(self):
        with mock.patch.object(cloud, "available", return_value=True):
            for order, moved in ((["claude"], False), (["claude", "codex"], True)):
                with self.subTest(order=order):
                    self.settings(order=order)
                    store.state["threads"].clear()
                    t = self.full_cloud()
                    self.assertEqual(cloudoverflow.allowed("T1", t), moved)
                    self.assertEqual(cloudoverflow.before_start("T1", self.message("T1")), moved)
                    self.assertEqual(cloud.provider(t), "codex" if moved else "claude")

    def test_a_busy_refusal_stays_on_claude(self):
        self.settings(order=["claude"])
        t = self.thread("T1", cloud=True, cloudProvider="claude", cloudPick=OPUS_BEFORE)
        with store.lock:
            self.assertFalse(cloudoverflow.after_run("T1", t, self.message("T1", state="failed"), "too many tasks at once", True,
                                                     available_cloud={"claude", "codex"}))
        self.assertEqual(cloud.provider(t), "claude")

    def test_a_moved_thread_does_not_go_back_to_one(self):
        for order, back in ((["claude"], []), (["claude", "codex"], ["T1"])):
            with self.subTest(order=order):
                self.settings(continuity={"enabled": True, "return": "return", "order": {"work": order}})
                t = self.thread("T1", movedFrom={"from": "codex", "to": "claude", "until": stamp(-60), "at": stamp(-3600)})
                self.assertEqual(continuity.return_due(), back)
                self.assertEqual(t["engine"], "codex" if back else "claude")

    def test_no_probe_call_goes_to_one(self):
        self.settings(order=["claude"])
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(86400)})
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(86400)})
        asked = []
        with mock.patch.object(comeback, "STARTED", time.time() + 1), mock.patch.object(comeback, "_booted", set()), \
                mock.patch.object(comeback, "ASK", lambda eng: (asked.append(eng) or "", {"error": "still out"})):
            comeback.tick()
        self.assertEqual(asked, ["claude"])


class StaleMarkAtStart(Board):
    """A mark the board finds when it starts may be out of date: threads wait for the probe before they move."""

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(agents, "engine_missing", return_value=""), mock.patch.object(comeback, "_booted", set()),
                  mock.patch.object(runs, "start_run", lambda tid, msg: self.started.append(tid))):
            p.start()
            self.addCleanup(p.stop)
        self.started = []
        self.t = self.thread("T1")
        self.msg = self.message("T1")
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": stamp(86400)})
        self.addCleanup(comeback._awaited.clear)

    def probe_says(self, reply, info):
        with mock.patch.object(comeback, "ASK", lambda eng: (reply, info)), \
                mock.patch.object(comeback, "STARTED", time.time() + 1):
            comeback.tick()

    def test_nothing_moves_before_the_probe_answers_and_nothing_at_all_when_claude_is_in(self):
        comeback.begin()
        self.assertEqual(continuity.rehome_due(), [])
        self.assertEqual(runs.engine_known_out("T1", self.msg), (True, None))       # its message waits
        self.assertEqual((self.t["engine"], self.msg["state"]), ("claude", "queued"))
        self.probe_says("OK", {})
        self.assertEqual(continuity.rehome_due(), [])
        self.assertEqual(limits.resume_due(), ["T1"])                               # at once, not at the old reset
        self.assertEqual((self.t["engine"], self.started), ("claude", ["T1"]))

    def test_the_orchestrator_hears_once_that_claude_is_back(self):
        comeback.begin()
        self.probe_says("OK", {})
        self.probe_says("OK", {})
        lines = [e["line"] for e in events.events_box()["pending"] if "claude is back" in e["line"]]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("restEvents", store.state)

    def test_it_moves_once_the_probe_finds_claude_still_out(self):
        comeback.begin()
        self.assertEqual(continuity.rehome_due(), [])
        self.probe_says("", {"usage_limit": "unknown time"})
        self.assertEqual(continuity.rehome_due(), ["T1"])
        self.assertEqual(self.t["engine"], "codex")

    def test_a_waiting_cloud_thread_stays_on_claude_until_the_probe_answers(self):
        self.t.update(cloud=True, cloudProvider="claude")
        ready = frozenset({"claude", "codex"})
        with mock.patch.object(cloud, "available_providers", return_value=ready):
            comeback.begin()
            self.assertEqual(continuity.rehome_due(), [])
            self.assertEqual(runs.engine_known_out("T1", self.msg), (True, None))
            self.assertEqual((cloud.provider(self.t), self.msg["state"]), ("claude", "queued"))
            self.assertEqual(self.started, [])
            comeback._awaited.clear()                    # the probe found it still out: it moves by its order
            self.assertEqual(continuity.rehome_due(), ["T1"])
        self.assertEqual(cloud.provider(self.t), "codex")

    def test_the_orchestrator_starts_where_it_is_instead_of_moving_on_the_old_mark(self):
        self.thread("ORCH")
        msg = self.message("ORCH")
        comeback.begin()
        self.assertEqual(runs.engine_known_out("ORCH", msg), (False, None))
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "claude")
        comeback._awaited.clear()                    # the probe found it still out: it moves by its order, as ever
        self.assertEqual(runs.engine_known_out("ORCH", msg), (False, msg))
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "codex")

    def test_a_probe_that_never_answers_holds_nothing_for_long(self):
        comeback.begin()
        with mock.patch.object(comeback.time, "time", return_value=time.time() + comeback.AWAIT_SECS + 1):
            self.assertFalse(comeback.awaited("claude"))
        self.assertTrue(comeback.awaited("claude"))

    def test_with_the_probe_turned_off_nothing_waits_for_it(self):
        self.settings(continuity={"enabled": True, "wait_minutes": 0, "probe_minutes": 0, "order": {"work": ["claude", "codex"]}})
        comeback.begin()
        self.assertEqual(continuity.rehome_due(), ["T1"])


if __name__ == "__main__":
    unittest.main()

"""A thread that waits to start (conditional dispatch, board/startwhen.py): made with "start_when" it keeps its first
message and runs nothing; the board starts it exactly once when every condition holds (another thread done or its
goal reached, a pull request merged, a time passed, the user's message in a named thread); the orchestrator changes,
starts or discards it; the user's row buttons start or discard it; a thread on hold is not started.
Run:  python -I tests\\test_start_when.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-startwhen-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, events, holds, orch, runs, startwhen, store, summaries, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class FakeRequest(web.H):
    def _browser(self):
        return True

    def __init__(self, path, body, cookie=True, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _agent_refused(self, who, what):
        pass

    def _json(self, code, obj):
        self.out = (code, obj)


def call(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def orch_call(path, body):
    return call(path, body, cookie=False, agent="ORCH")


class Base(unittest.TestCase):
    def setUp(self):
        # These tests disable snapshots. Give each fresh in-memory board its own durable inbox too.
        data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        self.addCleanup(setattr, config, "STATE_FILE", config.STATE_FILE)
        config.STATE_FILE = data / "state.json"
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.real_save_and_push = store.save_and_push
        self.started, self.gh, self.checks, self.runs = [], {}, {}, {}
        self.gh_calls = []

        def fake_gh(pr):
            self.gh_calls.append(pr)
            v = self.gh.get(pr, False)
            v = {True: "MERGED", False: "OPEN"}.get(v, v) if isinstance(v, bool) else v
            return None if v is None else {"state": v, "checks": self.checks.get(pr, "pending")}
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg["text"]))),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None),
                                (startwhen, "pr_info", fake_gh),
                                (startwhen, "run_info", lambda run: self.runs.get(run)),
                                (startwhen, "PR_BACKGROUND", False)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        for tid in ("T02", "T03", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "g", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [], "needs": ""}

    def new(self, start_when, first="do the next phase", by_orch=True):
        body = {"title": "phase 2", "goal": "phase 2 done", "cwd": str(TMP), "first_message": first,
                "start_when": start_when}
        code, out = orch_call("/api/threads/new", body) if by_orch else call("/api/threads/new", body)
        self.assertEqual(code, 200, out)
        return out["thread"], out

    def kinds(self, tid):
        return [d["decision"] for d in store.recent_decisions(tid, n=999)]

    def runs_of(self, tid):
        return [x for x in self.started if x[0] == tid]


class Create(Base):
    def test_create_with_condition_stays_unstarted(self):
        tid, out = self.new([{"pr": "acme/app#411"}])
        t = store.state["threads"][tid]
        self.assertEqual(self.started, [])
        self.assertEqual(out["waiting"], "PR acme/app#411 is merged")
        self.assertEqual(t["title"], "phase 2")
        self.assertEqual(t["goal"], "phase 2 done")
        self.assertEqual(t["status"], "need")
        self.assertEqual([o["label"] for o in t["options"]], [startwhen.START_LABEL, startwhen.DISCARD_LABEL])
        msgs = [m for m in store.state["messages"] if m["thread"] == tid]
        self.assertEqual([(m["text"], m["state"]) for m in msgs], [("do the next phase", "pending")])
        self.assertIn("start-when-set", self.kinds(tid))
        self.assertIn("waits to start until PR acme/app#411 is merged", orch.thread_now(tid))
        # nothing else starts it: not the queue sweep, not the decision engine, not a message
        runs.sweep_queue()
        self.assertNotIn(tid, [x[0] for x in decisions.waiting_threads()])
        self.assertEqual(orch_call("/api/send", {"thread": tid, "text": "go on"})[0], 409)
        self.assertEqual(call("/api/send", {"thread": tid, "text": "go on"})[0], 409)
        self.assertEqual(self.started, [])

    def test_a_queued_message_does_not_start_a_waiting_thread(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        t = store.state["threads"][tid]
        msg = next(m for m in store.state["messages"] if m["thread"] == tid)
        # The first message starts as "pending", so the sweep never saw this case: a turn already queued when the
        # thread waits. The sweep must leave it too, until every condition holds. Its own age must not exempt it, so
        # it is old enough for the sweep to pick a queued message up.
        msg["state"] = "queued"
        msg["at"] = stamp(3600)
        t["updated"] = stamp(3600)
        runs.sweep_queue()
        self.assertEqual(self.started, [])
        self.assertEqual(msg["state"], "queued")
        self.assertNotIn("limit", t)
        self.assertEqual(t["status"], "need")

    def test_bad_conditions_are_refused(self):
        for bad in ([], [{}], [{"pr": "nope"}], [{"thread": "T99"}], [{"at": "tomorrow"}],
                    [{"thread": "T02", "is": "maybe"}], [{"pr": "a/b#1", "at": "2026-01-01"}],
                    [{"user_message": "T77"}], "T02"):
            code, out = orch_call("/api/threads/new", {"cwd": str(TMP), "first_message": "x", "start_when": bad})
            if bad == []:                  # an empty list is no condition: the thread starts at once
                self.assertEqual(code, 200)
                continue
            self.assertEqual(code, 400, (bad, out))
        self.assertEqual(len(self.started), 1)

    def test_no_condition_starts_at_once(self):
        code, out = orch_call("/api/threads/new", {"cwd": str(TMP), "first_message": "now"})
        self.assertEqual(code, 200)
        self.assertEqual(self.started, [(out["thread"], "now")])


class Fires(Base):
    def assert_fires_once(self, tid, first="do the next phase"):
        self.assertEqual(self.runs_of(tid), [(tid, first)])
        t = store.state["threads"][tid]
        self.assertNotIn("startWhen", t)
        self.assertEqual(self.kinds(tid).count("start-when-met"), 1)
        msg = next(m for m in store.state["messages"] if m["thread"] == tid)
        self.assertEqual(msg["state"], "queued")       # start_run is faked: the real one takes it from here
        self.assertIn("the board started it", msg["startedBecause"])
        for _ in range(3):
            startwhen.due(time.time() + 10_000)
        self.assertEqual(self.runs_of(tid), [(tid, first)])

    def test_thread_done(self):
        tid, _ = self.new([{"thread": "T02"}])
        startwhen.due()
        store.state["threads"]["T02"]["claimsDone"] = True     # a claim is not done
        startwhen.due()
        store.state["threads"]["T02"].update(status="done", complete=True)   # the board's check, not the user's accept
        startwhen.due()
        self.assertEqual(self.started, [])
        store.state["threads"]["T02"]["complete"] = False                    # the user's "accept as done"
        startwhen.due()
        self.assert_fires_once(tid)

    def test_two_threads_done_all_must_hold(self):
        tid, out = self.new([{"thread": "T02"}, {"thread": "T03"}])
        self.assertEqual(out["waiting"], "T02 is done and T03 is done")
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(self.started, [])
        self.assertEqual(store.state["threads"][tid]["startWhen"]["text"], "T03 is done and T02 is done ✓")
        store.state["threads"]["T03"]["status"] = "done"
        startwhen.due()
        self.assert_fires_once(tid)

    def test_goal_reached(self):
        tid, _ = self.new([{"thread": "T02", "is": "goal_reached"}])
        startwhen.due()
        self.assertEqual(self.started, [])
        store.state["threads"]["T02"]["claimsDone"] = True
        startwhen.due()
        self.assert_fires_once(tid)

    def test_pr_merged_checked_every_few_minutes(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        now = time.time()
        startwhen.due(now)
        startwhen.due(now + 30)                         # too soon: gh is not asked again
        self.assertEqual(self.gh_calls, ["acme/app#411"])
        self.gh["acme/app#411"] = True
        startwhen.due(now + 60)
        self.assertEqual(self.started, [])
        startwhen.due(now + startwhen.PR_EVERY + 1)
        self.assertEqual(self.gh_calls, ["acme/app#411"] * 2)
        self.assert_fires_once(tid)

    def test_gh_unknown_is_not_merged(self):
        self.gh["acme/app#5"] = None
        tid, _ = self.new([{"pr": "acme/app#5"}])
        startwhen.due()
        self.assertEqual(self.started, [])
        self.assertIn("startWhen", store.state["threads"][tid])

    def test_date_passed(self):
        soon = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 120))   # local, no zone
        tid, out = self.new([{"at": soon}])
        self.assertTrue(out["waiting"].startswith("it is "))
        startwhen.due()
        self.assertEqual(self.started, [])
        startwhen.due(time.time() + 121)
        self.assert_fires_once(tid)

    def test_at_with_zone(self):
        self.assertEqual(startwhen.parse_at("2026-12-12T09:00:00Z"), "2026-12-12T09:00:00Z")
        self.assertEqual(startwhen.parse_at("2026-12-12T10:00+01:00"), "2026-12-12T09:00:00Z")

    def test_user_message(self):
        tid, _ = self.new([{"user_message": "ORCH", "contains": "phase 2 ok"}])
        store.state["messages"].append({"id": "o1", "thread": "ORCH", "text": "phase 2 ok", "at": stamp(-1),
                                        "state": "answered", "by_orch": True})   # not the user's
        store.state["messages"].append({"principal": "user", "id": "u0", "thread": "ORCH", "text": "something else", "at": stamp(-1),
                                        "state": "answered"})
        startwhen.due()
        self.assertEqual(self.started, [])
        store.state["messages"].append({"principal": "user", "id": "u1", "thread": "ORCH", "text": "Yes, Phase 2 OK, go", "at": stamp(-2),
                                        "state": "answered"})
        startwhen.due()
        self.assert_fires_once(tid)

    def test_user_message_before_condition_does_not_count(self):
        store.state["messages"].append({"principal": "user", "id": "u1", "thread": "T03", "text": "earlier", "at": stamp(600),
                                        "state": "answered"})
        self.new([{"user_message": "T03"}])
        startwhen.due()
        self.assertEqual(self.started, [])


class Blocked(Base):
    """A condition that can no longer happen: the thread is blocked, the user and the orchestrator hear it once, and
    its start / discard buttons stay."""
    def blocked_events(self, tid):
        return [e for e in events.events_box()["pending"] if e["thread"] == tid and e["decision"] == "blocked"]

    def assert_blocked(self, tid, why):
        t = store.state["threads"][tid]
        self.assertEqual(t["startWhen"]["blocked"], why)
        self.assertTrue(t["needs"].startswith(f"blocked: {why}"))
        self.assertEqual([o["label"] for o in t["options"]], [startwhen.START_LABEL, startwhen.DISCARD_LABEL])
        self.assertEqual(self.kinds(tid).count("start-when-blocked"), 1)
        self.assertEqual(len(self.blocked_events(tid)), 1)
        self.assertIn(why, self.blocked_events(tid)[0]["line"])
        self.assertIn("can't start", events.EVENT_WORDS["blocked"])
        self.assertEqual(self.started, [])
        for _ in range(3):                               # told once, not every round
            startwhen.due(time.time() + 10_000)
        self.assertEqual(self.kinds(tid).count("start-when-blocked"), 1)
        self.assertEqual(len(self.blocked_events(tid)), 1)
        self.assertEqual(self.started, [])

    def test_pr_closed_without_merge(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        startwhen.due()
        self.assert_blocked(tid, "PR acme/app#411 was closed without a merge")

    def test_pr_reopened_waits_again(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        now = time.time()
        startwhen.due(now)
        self.gh["acme/app#411"] = "OPEN"
        startwhen.due(now + startwhen.PR_EVERY + 1)
        self.assertIn("blocked", store.state["threads"][tid]["startWhen"], "a closed one is asked less often")
        startwhen.due(now + startwhen.FINISHED_EVERY + 1)
        t = store.state["threads"][tid]
        self.assertNotIn("blocked", t["startWhen"])
        self.assertEqual(t["needs"], "")
        self.gh["acme/app#411"] = "MERGED"
        startwhen.due(now + startwhen.FINISHED_EVERY + startwhen.PR_EVERY + 2)
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_named_thread_discarded(self):
        other, _ = self.new([{"pr": "acme/app#1"}])
        tid, _ = self.new([{"thread": other}])
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": other, "action": "discard"})[0], 200)
        startwhen.due()
        self.assert_blocked(tid, f"{other} was discarded")

    def test_named_thread_deleted(self):
        tid, _ = self.new([{"thread": "T02", "is": "goal_reached"}])
        del store.state["threads"]["T02"]
        startwhen.due()
        self.assert_blocked(tid, "T02 no longer exists")

    def test_named_question_withdrawn(self):
        """A user_message condition waits for the user's answer in a thread; when that thread is discarded or gone,
        the question is withdrawn and the answer can't come."""
        asker, _ = self.new([{"pr": "acme/app#2"}])
        tid, _ = self.new([{"user_message": asker, "contains": "go"}])
        call("/api/send", {"thread": asker, "text": startwhen.DISCARD_TEXT})
        startwhen.due()
        self.assert_blocked(tid, f"{asker} was discarded")
        tid2, _ = self.new([{"user_message": "T03"}])
        del store.state["threads"]["T03"]
        startwhen.due()
        self.assert_blocked(tid2, "T03 no longer exists")

    def test_a_met_condition_never_blocks(self):
        tid, _ = self.new([{"thread": "T02"}, {"pr": "acme/app#3"}])
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        store.state["threads"]["T02"]["discarded"] = True
        startwhen.due()
        self.assertNotIn("blocked", store.state["threads"][tid]["startWhen"])

    def test_a_date_never_blocks(self):
        tid, _ = self.new([{"at": "2030-01-01T00:00"}])
        startwhen.due()
        self.assertNotIn("blocked", store.state["threads"][tid]["startWhen"])

    def test_blocked_thread_can_still_start_or_be_discarded(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        startwhen.due()
        self.assertEqual(call("/api/send", {"thread": tid, "text": startwhen.START_TEXT})[0], 200)
        self.assertEqual(self.runs_of(tid), [(tid, "do the next phase")])
        self.assertEqual(store.state["threads"][tid]["needs"], "")
        tid2, _ = self.new([{"pr": "acme/app#411"}])
        startwhen.due(time.time() + 10_000)
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": tid2, "action": "discard"})[0], 200)
        self.assertEqual(store.state["threads"][tid2]["status"], "done")

    def test_orchestrator_view_and_prompt(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        startwhen.due()
        self.assertIn("blocked: PR acme/app#411 was closed without a merge", orch.thread_now(tid))
        self.assertIn('"blocked: <why>"', ORCH_PROMPT)
        self.assertIn("can't start", ORCH_PROMPT)

    def test_the_event_reaches_the_orchestrator(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        startwhen.due()
        sent = []
        self.addCleanup(setattr, orch.threads, "enqueue", orch.threads.enqueue)
        orch.threads.enqueue = lambda t, text, **kw: sent.append((t, text))
        text = orch.flush_events(time.time() + 100_000)
        self.assertIn(f"{tid} can't start", text)
        self.assertEqual(sent[0][0], "ORCH")


class ReviewFindings(Base):
    """Paths around a waiting thread that must not start it early, twice, or past the user's hold."""
    def test_a_notify_never_starts_a_waiting_thread(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertIsNone(threads.enqueue(tid, "Orchestrator (from T03): heads-up", by_orch=True, orch_kind="notify"))
        self.assertEqual(self.started, [])
        self.assertFalse([m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "queued"])
        self.assertIn("kept-from-waiting-thread", self.kinds(tid))

    def test_no_second_run_while_one_is_going(self):
        tid, _ = self.new([{"thread": "T02"}])
        store.procs[tid] = object()
        code, out = call("/api/send", {"thread": tid, "text": startwhen.START_TEXT})
        self.assertEqual(code, 409)
        self.assertIn("a run is going", out["error"])
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": tid, "action": "start"})[0], 409)
        self.assertFalse(startwhen.start(tid, "x", "user"))
        self.assertEqual(self.started, [])

    def test_orchestrator_start_respects_a_hold(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(call("/api/threads/hold", {"thread": tid, "why": "not yet"})[0], 200)
        code, out = orch_call("/api/threads/start-when", {"thread": tid, "action": "start"})
        self.assertEqual(code, 409)
        self.assertIn("on hold", out["error"])
        self.assertEqual(self.started, [])
        # the user's own start lifts the hold and runs it
        self.assertEqual(call("/api/send", {"thread": tid, "text": startwhen.START_TEXT})[0], 200)
        self.assertEqual(len(self.runs_of(tid)), 1)
        self.assertIsNone(holds.hold_of(store.state["threads"][tid]))

    def test_the_orchestrator_cannot_discard_or_change_under_the_users_hold(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(call("/api/threads/hold", {"thread": tid, "why": "mine"})[0], 200)
        for body in ({"action": "discard"}, {"action": "cancel"},
                     {"action": "change", "start_when": [{"thread": "T03"}]}):
            code, out = orch_call("/api/threads/start-when", {"thread": tid, **body})
            self.assertEqual(code, 409, body)
            self.assertIn("only the user", out["error"])
        t = store.state["threads"][tid]
        self.assertEqual(t["startWhen"]["conds"], [{"thread": "T02", "is": "done"}])
        self.assertNotEqual(t["status"], "done")
        self.assertFalse(startwhen.discard(tid, "orchestrator"))
        # an orchestrator hold doesn't stop the orchestrator; the user's own discard works under their hold
        self.assertEqual(call("/api/send", {"thread": tid, "text": startwhen.DISCARD_TEXT})[0], 200)
        self.assertEqual(store.state["threads"][tid]["status"], "done")
        other, _ = self.new([{"thread": "T02"}])
        orch_call("/api/threads/hold", {"thread": other, "why": "paused"})
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": other, "action": "discard"})[0], 200)

    def test_a_held_waiting_thread_keeps_its_buttons_and_can_be_released(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(orch_call("/api/threads/hold", {"thread": tid, "why": "paused"})[0], 200)
        startwhen.due()
        self.assertEqual([o["label"] for o in store.state["threads"][tid]["options"]],
                         [holds.RELEASE_LABEL, startwhen.START_LABEL, startwhen.DISCARD_LABEL])
        self.assertEqual(call("/api/send", {"thread": tid, "text": holds.RELEASE_TEXT}),
                         (200, {"ok": True, "released": True}))
        t = store.state["threads"][tid]
        self.assertIsNone(holds.hold_of(t))
        self.assertIn("startWhen", t)
        self.assertEqual(self.started, [])

    def test_an_agent_cannot_release_the_users_hold_by_the_button(self):
        tid, _ = self.new([{"thread": "T02"}])
        call("/api/threads/hold", {"thread": tid, "why": "mine"})
        self.assertEqual(orch_call("/api/send", {"thread": tid, "text": holds.RELEASE_TEXT})[0], 403)
        self.assertIsNotNone(holds.hold_of(store.state["threads"][tid]))

    def test_a_work_agent_cannot_release_an_orchestrator_hold_on_a_waiting_thread(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(orch_call("/api/threads/hold", {"thread": tid, "why": "paused"})[0], 200)
        code, _ = call("/api/send", {"thread": tid, "text": holds.RELEASE_TEXT}, cookie=False, agent="T03")
        self.assertEqual(code, 403)
        self.assertIsNotNone(holds.hold_of(store.state["threads"][tid]))
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(self.started, [])
        # the orchestrator may lift its own hold this way, and the log says it was the orchestrator
        self.assertEqual(orch_call("/api/send", {"thread": tid, "text": holds.RELEASE_TEXT})[0], 200)
        self.assertIsNone(holds.hold_of(store.state["threads"][tid]))
        lifted = [d for d in store.recent_decisions(tid, n=99) if d["decision"].startswith("hold-")]
        self.assertEqual(lifted[-1]["source"], "orchestrator")

    def test_a_sender_the_board_cant_name_cannot_release_a_hold_on_a_waiting_thread(self):
        # None: the system can't tell who sent it; "": a process no agent run started. Neither is the orchestrator
        self.addCleanup(setattr, FakeRequest, "_agent_refused", FakeRequest._agent_refused)
        FakeRequest._agent_refused = web.H._agent_refused      # the board's own refusal log, not this file's stub
        for who in (None, ""):
            with self.subTest(who=who):
                tid, _ = self.new([{"thread": "T02"}])
                self.assertEqual(orch_call("/api/threads/hold", {"thread": tid, "why": "paused"})[0], 200)
                code, _ = call("/api/send", {"thread": tid, "text": holds.RELEASE_TEXT}, cookie=False, agent=who)
                self.assertEqual(code, 403)
                t = store.state["threads"][tid]
                self.assertIsNotNone(holds.hold_of(t), "the hold stays")
                self.assertIn("startWhen", t)
                refused = [d for d in store.recent_decisions("BOARD", n=999) if d["decision"] == "agent-refused"]
                self.assertTrue(refused, "the refusal is in the decision log")
                self.assertIn("tried to release a hold at /api/send", refused[-1]["message"])
                self.assertEqual(refused[-1]["source"], "board")
        self.assertEqual(self.started, [])

    def test_the_orchestrators_run_and_the_users_page_still_release_a_hold(self):
        for name, send in (("orchestrator", orch_call), ("user", call)):
            with self.subTest(by=name):
                tid, _ = self.new([{"thread": "T02"}])
                self.assertEqual(orch_call("/api/threads/hold", {"thread": tid, "why": "paused"})[0], 200)
                self.assertEqual(send("/api/send", {"thread": tid, "text": holds.RELEASE_TEXT}),
                                 (200, {"ok": True, "released": True}))
                t = store.state["threads"][tid]
                self.assertIsNone(holds.hold_of(t))
                self.assertIn("startWhen", t, "it still waits to start")
        self.assertEqual(self.started, [])

    def test_waiting_in_a_circle_is_refused(self):
        a, _ = self.new([{"thread": "T02"}])
        b, _ = self.new([{"thread": a}])
        code, out = orch_call("/api/threads/start-when", {"thread": a, "action": "change",
                                                         "start_when": [{"user_message": b}]})
        self.assertEqual(code, 400)
        self.assertIn(f"{a} -> {b} -> {a}", out["error"])
        self.assertEqual(store.state["threads"][a]["startWhen"]["conds"], [{"thread": "T02", "is": "done"}])
        c, _ = self.new([{"thread": b}])                  # a longer chain: a waits on c, c on b, b on a
        code, out = orch_call("/api/threads/start-when", {"thread": a, "action": "change",
                                                         "start_when": [{"thread": c}]})
        self.assertEqual(code, 400)
        self.assertIn(f"{a} -> {c} -> {b} -> {a}", out["error"])
        # a wait on a check closes a circle too
        code, _ = orch_call("/api/threads/wait", {"thread": "T03", "until": [{"thread": a}]})
        self.assertEqual(code, 200)
        code, _ = orch_call("/api/threads/start-when", {"thread": a, "action": "change",
                                                       "start_when": [{"thread": "T03", "is": "answered"}]})
        self.assertEqual(code, 400)
        # no circle: fine
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": a, "action": "change",
                                                              "start_when": [{"thread": "T02"}]})[0], 200)

    def test_a_user_message_into_a_thread_that_only_waits_on_a_check_is_no_circle(self):
        """Writing to a thread that waits on a check is allowed (and ends its wait): the user can meet it any time."""
        a, _ = self.new([{"thread": "T02"}])
        self.assertEqual(orch_call("/api/threads/wait", {"thread": "T03", "until": [{"thread": a}]})[0], 200)
        code, out = orch_call("/api/threads/start-when", {"thread": a, "action": "change",
                                                         "start_when": [{"user_message": "T03"}]})
        self.assertEqual(code, 200, out)

    def test_a_condition_true_already_or_met_by_its_own_answer_is_no_link(self):
        # T03 waits for T05's next answer; T05's own wait on T03 is fine: T05's answer ends T03's wait
        store.state["threads"]["T05"] = {"id": "T05", "status": "need", "driver": "board", "run": "idle"}
        self.assertEqual(orch_call("/api/threads/wait", {"thread": "T03", "until": [{"thread": "T05",
                                                                                     "is": "answered"}]})[0], 200)
        with store.lock:
            _, why = startwhen.check([{"thread": "T03"}], "T05", "WAIT ON", key="waitFor")
        self.assertEqual(why, "")
        # a condition that already holds (T02 is done) is no link either
        store.state["threads"]["T02"]["status"] = "done"
        b, _ = self.new([{"thread": "T02"}])               # T02 done already: b's condition holds
        with store.lock:
            _, why = startwhen.check([{"thread": b}], "T02", "until", key="waitFor")
        self.assertEqual(why, "")

    def test_the_engine_logs_a_wait_on_it_refused(self):
        a, _ = self.new([{"thread": "T03"}])
        d = {"decision": "park", "wait_on": f"{a} done"}
        with store.lock:
            self.assertEqual(decisions.wait_conds("T03", d), [])
        self.assertIn("wait-on-refused", self.kinds("T03"))

    def test_changing_a_blocked_condition_drops_its_cant_start_event(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        startwhen.due()
        self.assertTrue([e for e in events.events_box()["pending"] if e["thread"] == tid])
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": tid, "action": "change",
                                                              "start_when": [{"at": "2030-01-01T00:00"}]})[0], 200)
        self.assertFalse([e for e in events.events_box()["pending"] if e["thread"] == tid])
        startwhen.due()
        self.assertFalse([e for e in events.events_box()["pending"] if e["thread"] == tid])

    def test_an_unblocked_thread_drops_its_cant_start_event(self):
        tid, _ = self.new([{"pr": "acme/app#411"}])
        self.gh["acme/app#411"] = "CLOSED"
        now = time.time()
        startwhen.due(now)
        self.assertTrue([e for e in events.events_box()["pending"] if e["thread"] == tid and e["decision"] == "blocked"])
        self.gh["acme/app#411"] = "OPEN"
        startwhen.due(now + startwhen.PR_EVERY + 1)
        self.assertIn("blocked", store.state["threads"][tid]["startWhen"], "a closed one is asked less often")
        startwhen.due(now + startwhen.FINISHED_EVERY + 1)
        self.assertNotIn("blocked", store.state["threads"][tid]["startWhen"])
        self.assertFalse([e for e in events.events_box()["pending"] if e["thread"] == tid and e["decision"] == "blocked"])

    def test_clean_history_is_refused_on_a_waiting_thread(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(call("/api/clear", {"thread": tid})[0], 409)
        self.assertIsNotNone(startwhen.first_message(tid))

    def test_start_without_its_message_does_not_hang_in_working(self):
        tid, _ = self.new([{"thread": "T02"}])
        startwhen.first_message(tid)["state"] = "deleted"
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        t = store.state["threads"][tid]
        self.assertEqual(t["status"], "need")
        self.assertIn("first message is gone", t["needs"])
        self.assertEqual(self.started, [])

    def test_dates_out_of_range_are_a_400(self):
        for bad in ("1900-01-01", "3500-01-01", "9999-12-31T23:59"):
            code, _ = orch_call("/api/threads/new", {"cwd": str(TMP), "first_message": "x", "start_when": [{"at": bad}]})
            self.assertIn(code, (200, 400), bad)        # never an exception
        self.assertEqual(self.started, [])

    def test_held_discard_counts_as_discarded(self):
        store.state["threads"]["T03"].update(held=True, options=[dict(o) for o in threads.HELD_OPTIONS])
        store.state["messages"].append({"id": "h1", "thread": "T03", "text": "x", "at": stamp(), "state": "held"})
        tid, _ = self.new([{"thread": "T03"}])
        self.assertEqual(call("/api/send", {"thread": "T03", "text": web.HELD_DISCARD})[0], 200)
        startwhen.due()
        self.assertEqual(self.started, [])
        self.assertEqual(store.state["threads"][tid]["startWhen"]["blocked"], "T03 was discarded")

    def test_a_closed_review_counts_as_done(self):
        store.state["threads"]["T03"].update(kind="review", status="done", complete=True)
        tid, _ = self.new([{"thread": "T03"}])
        startwhen.due()
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_a_change_between_check_and_start_is_honoured(self):
        tid, _ = self.new([{"thread": "T02"}])
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(len(self.runs_of(tid)), 1)
        tid2, _ = self.new([{"thread": "T02"}])
        startwhen.due()                                    # met at once
        self.assertEqual(len(self.runs_of(tid2)), 1)
        tid3, _ = self.new([{"thread": "T02"}])
        store.state["threads"][tid3]["startWhen"]["conds"] = [{"thread": "T03", "is": "done"}]  # changed meanwhile
        self.assertFalse(startwhen.start(tid3, "x", "rule"))
        self.assertIn("startWhen", store.state["threads"][tid3])

    def test_start_or_discard_drops_its_blocked_event(self):
        tid, _ = self.new([{"pr": "acme/app#9"}])
        self.gh["acme/app#9"] = "CLOSED"
        startwhen.due()
        self.assertTrue([e for e in events.events_box()["pending"] if e["thread"] == tid])
        call("/api/send", {"thread": tid, "text": startwhen.START_TEXT})
        self.assertFalse([e for e in events.events_box()["pending"] if e["thread"] == tid])

    def test_who_made_it_is_logged(self):
        code, out = call("/api/threads/new", {"cwd": str(TMP), "first_message": "x", "start_when": [{"thread": "T02"}]},
                         cookie=False, agent="T03")
        self.assertEqual(code, 200)
        self.assertEqual([d["source"] for d in store.recent_decisions(out["thread"], n=9)
                          if d["decision"] == "start-when-set"], ["agent T03"])

    def test_gh_runs_off_the_loop(self):
        startwhen.PR_BACKGROUND = True
        gate = __import__("threading").Event()
        seen = []

        def slow(pr):
            gate.wait(5)
            seen.append(pr)
            return {"state": "MERGED", "checks": "green"}
        startwhen.pr_info = slow
        tid, _ = self.new([{"pr": "acme/app#7"}])
        t0 = time.time()
        startwhen.due()
        self.assertLess(time.time() - t0, 1)              # the loop didn't wait for gh
        gate.set()
        for _ in range(50):
            if not startwhen._pr_busy.locked():
                break
            time.sleep(0.05)
        startwhen.due()
        self.assertEqual(seen, ["acme/app#7"])
        self.assertEqual(len(self.runs_of(tid)), 1)


class Control(Base):
    def test_orchestrator_changes_condition(self):
        tid, _ = self.new([{"thread": "T02"}])
        code, out = orch_call("/api/threads/start-when", {"thread": tid, "action": "change",
                                                         "start_when": [{"thread": "T03"}]})
        self.assertEqual((code, out["waiting"]), (200, "T03 is done"))
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(self.started, [])
        store.state["threads"]["T03"]["status"] = "done"
        startwhen.due()
        self.assertEqual(len(self.runs_of(tid)), 1)
        self.assertIn("start-when-changed", self.kinds(tid))

    def test_cancel(self):
        tid, _ = self.new([{"thread": "T02"}])
        code, out = orch_call("/api/threads/start-when", {"thread": tid, "action": "cancel"})
        self.assertEqual((code, out.get("discarded")), (200, True))
        t = store.state["threads"][tid]
        self.assertEqual(t["status"], "done")
        self.assertNotIn("startWhen", t)
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(self.started, [])
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": tid, "action": "start"})[0], 409)
        # a discarded thread never counts as done for another one's condition
        other, _ = self.new([{"thread": tid}])
        startwhen.due()
        self.assertEqual(self.started, [])
        self.assertIn("startWhen", store.state["threads"][other])

    def test_orchestrator_starts_now(self):
        tid, _ = self.new([{"pr": "acme/app#1"}])
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": tid, "action": "start"}),
                         (200, {"ok": True, "started": True}))
        self.assertEqual(self.runs_of(tid), [(tid, "do the next phase")])
        self.assertEqual(orch_call("/api/threads/start-when", {"thread": tid, "action": "start"})[0], 409)
        self.gh["acme/app#1"] = True
        startwhen.due(time.time() + 10_000)
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_user_start_now_button(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(call("/api/send", {"thread": tid, "text": startwhen.START_TEXT}),
                         (200, {"ok": True, "started": True}))
        self.assertEqual(self.runs_of(tid), [(tid, "do the next phase")])
        msg = next(m for m in store.state["messages"] if m["thread"] == tid)
        self.assertEqual(msg["startedBecause"], "you started it from its row")
        self.assertEqual(store.state["threads"][tid]["options"], [])

    def test_user_discard_button(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(call("/api/send", {"thread": tid, "text": startwhen.DISCARD_TEXT})[0], 200)
        self.assertEqual(store.state["threads"][tid]["status"], "done")
        self.assertEqual(self.started, [])

    def test_moving_a_waiting_thread_to_done_discards_it(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(call("/api/status", {"thread": tid, "status": "done"})[0], 200)
        t = store.state["threads"][tid]
        self.assertTrue(t["discarded"])
        self.assertNotIn("startWhen", t)
        self.assertEqual(t["status"], "done")

    def test_agents_cannot_press_the_buttons_or_change_it(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertTrue(web.needs_user("/api/send", {"thread": tid, "text": startwhen.START_TEXT}))
        code, _ = call("/api/threads/start-when", {"thread": tid, "action": "start"}, cookie=False, agent="T03")
        self.assertEqual(code, 403)
        self.assertEqual(self.started, [])

    def test_held_thread_is_not_started(self):
        tid, _ = self.new([{"thread": "T02"}])
        self.assertEqual(orch_call("/api/threads/hold", {"thread": tid, "why": "paused by the user"})[0], 200)
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(self.started, [])
        self.assertIn("startWhen", store.state["threads"][tid])
        self.assertEqual(orch_call("/api/threads/release", {"thread": tid})[0], 200)
        store.state["threads"][tid]["options"] = []
        startwhen.due()                                 # released: it starts; its buttons came back first
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_prompt_tells_the_orchestrator(self):
        for part in ('"start_when"', "/api/threads/start-when", '"action": "change"', '"action": "discard"',
                     '{"pr": "owner/repo#12"}', '{"user_message": "T05"}', '"is": "goal_reached"',
                     '"is": "closed"', '"otherwise": "discard"'):
            self.assertIn(part, ORCH_PROMPT)


class Unmet(Base):
    """A condition that held and then stopped holding before the thread started is no longer met: a thread accepted as
    done and reopened, a thread that reported its goal reached and was sent back to work, a PR whose checks went red.
    What can't be undone (a merged PR, a time passed) stays met."""
    def test_reopened_thread_unmeets(self):
        tid, _ = self.new([{"thread": "T02"}, {"thread": "T03"}])
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        conds = store.state["threads"][tid]["startWhen"]["conds"]
        self.assertTrue(conds[0].get("met"))
        self.assertIn("T02 is done ✓", store.state["threads"][tid]["startWhen"]["text"])
        store.state["threads"]["T02"]["status"] = "need"        # the user reopened it
        startwhen.due()
        self.assertFalse(conds[0].get("met"))
        self.assertNotIn("✓", store.state["threads"][tid]["startWhen"]["text"])
        self.assertIn("start-when-unmet", self.kinds(tid))
        store.state["threads"]["T03"]["status"] = "done"
        startwhen.due()
        self.assertEqual(self.runs_of(tid), [])                  # T02 is not done any more: nothing starts
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due()
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_goal_reached_then_back_to_work(self):
        tid, _ = self.new([{"thread": "T02", "is": "goal_reached"}, {"at": stamp(-3600)}])
        store.state["threads"]["T02"].update({"claimsDone": True, "complete": True})
        startwhen.due()
        conds = store.state["threads"][tid]["startWhen"]["conds"]
        self.assertTrue(conds[0].get("met"))
        store.state["messages"].append({"id": "q1", "thread": "T02", "text": "that was wrong, redo it",
                                        "state": "queued", "at": stamp()})
        startwhen.due()
        self.assertFalse(conds[0].get("met"))                    # sent back to work: not reached until it says so
        store.state["messages"][-1]["state"] = "answered"
        startwhen.due()
        self.assertTrue(conds[0].get("met"))

    def test_green_then_red_pr(self):
        tid, _ = self.new([{"pr": "acme/app#7", "is": "green"}, {"thread": "T02"}])
        self.checks["acme/app#7"] = "green"
        startwhen.due(time.time())
        conds = store.state["threads"][tid]["startWhen"]["conds"]
        self.assertTrue(conds[0].get("met"))
        self.checks["acme/app#7"] = "failed"
        startwhen.due(time.time() + startwhen.PR_EVERY + 1)      # a met green check is asked again
        self.assertFalse(conds[0].get("met"))
        store.state["threads"]["T02"]["status"] = "done"
        startwhen.due(time.time() + startwhen.PR_EVERY + 2)
        self.assertEqual(self.runs_of(tid), [])
        self.checks["acme/app#7"] = "green"
        startwhen.due(time.time() + 2 * startwhen.PR_EVERY + 3)
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_merged_and_time_stay_met(self):
        tid, _ = self.new([{"pr": "acme/app#8"}, {"at": stamp(60)}, {"thread": "T02"}])
        self.gh["acme/app#8"] = True
        startwhen.due(time.time())
        conds = store.state["threads"][tid]["startWhen"]["conds"]
        self.assertTrue(conds[0].get("met") and conds[1].get("met"))
        self.gh["acme/app#8"] = None                             # gh can't tell any more: a merge stays a merge
        startwhen.due(time.time() + startwhen.FINISHED_EVERY + 1)
        self.assertTrue(conds[0].get("met") and conds[1].get("met"))
class ChainInput(Base):
    """A step of a chain starts with the result of the step before it: the board puts it in front of its first
    message (msg["startFacts"], read by runs.opening), so the agent doesn't have to find it."""
    def report(self, tid, answer, done):
        store.state["messages"].append({"id": "a" + tid, "thread": tid, "text": "go", "state": "answered",
                                        "answer": answer, "at": stamp(), "answeredAt": stamp()})
        store.state["threads"][tid].update({"done": done, "complete": True, "claimsDone": True})

    def test_next_step_gets_the_previous_result(self):
        tid, _ = self.new([{"thread": "T02", "is": "goal_reached"}, {"thread": "T03", "is": "goal_reached"}])
        self.report("T02", "Counted the rows.\n\nDONE: VALUE=41\nGOAL REACHED: yes", "VALUE=41")
        startwhen.due()
        self.assertEqual(self.runs_of(tid), [])          # T03 not yet: nothing starts
        self.report("T03", "x" * 5000, "VALUE=7")
        startwhen.due()
        self.assertEqual(len(self.runs_of(tid)), 1)
        msg = next(m for m in store.state["messages"] if m["thread"] == tid)
        first = runs.opening(tid, msg)
        self.assertIn("T02 (demo T02), its result: VALUE=41", first)
        self.assertIn("Counted the rows.", first)
        self.assertIn("T03 (demo T03), its result: VALUE=7", first)
        self.assertIn("… (cut)", first)                  # a long report is cut
        self.assertLess(len(first), 2 * startwhen.REPORT_MAX + 2000)
        self.assertIn("do the next phase", first)        # its own task stays, after the facts
        self.assertLess(first.index("VALUE=41"), first.index("do the next phase"))
        self.assertEqual(msg["text"], "do the next phase")   # the stored message itself is unchanged

    def test_no_thread_condition_no_facts(self):
        tid, _ = self.new([{"at": "2020-01-01T00:00"}])
        startwhen.due()
        msg = next(m for m in store.state["messages"] if m["thread"] == tid)
        self.assertNotIn("startFacts", msg)
        self.assertNotIn("Board: this thread was made to start", runs.opening(tid, msg))


class Branches(Base):
    """Branching: B starts if A's PR is merged, C if it is closed without a merge (or its checks fail). With
    "otherwise": "discard" the branch not taken is discarded by the board, and nobody is asked. A thread waiting on a
    blocked thread is blocked too, and only the first row of a dead chain asks."""
    def branch(self, pr, otherwise="discard"):
        b = self.new([{"pr": pr}], first="B: go on")[0]
        code, out = orch_call("/api/threads/new", {"cwd": str(TMP), "first_message": "C: repair",
                                                   "start_when": [{"pr": pr, "is": "closed"}], "otherwise": otherwise})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["waiting"], f"PR {pr} is closed without a merge")
        code, out2 = orch_call("/api/threads/start-when", {"thread": b, "action": "change",
                                                            "start_when": [{"pr": pr}], "otherwise": otherwise})
        self.assertEqual(code, 200, out2)
        return b, out["thread"]

    def test_merged_starts_b_and_discards_c(self):
        b, c = self.branch("acme/app#20")
        self.gh["acme/app#20"] = True
        startwhen.due(time.time())
        startwhen.due(time.time() + 1)
        self.assertEqual(len(self.runs_of(b)), 1)
        self.assertEqual(self.runs_of(c), [])
        self.assertTrue(store.state["threads"][c].get("discarded"))
        self.assertNotIn(c, [e["thread"] for e in events.events_box()["pending"]])     # nobody was asked
        self.assertIn("start-when-discarded", self.kinds(c))

    def test_closed_starts_c_and_discards_b(self):
        b, c = self.branch("acme/app#21")
        self.gh["acme/app#21"] = "CLOSED"
        startwhen.due(time.time())
        startwhen.due(time.time() + 1)
        self.assertEqual(len(self.runs_of(c)), 1)
        self.assertTrue(store.state["threads"][b].get("discarded"))
        self.assertEqual(self.runs_of(b), [])

    def test_without_otherwise_the_branch_not_taken_asks(self):
        _b, c = self.branch("acme/app#22", otherwise="ask")
        self.gh["acme/app#22"] = True
        startwhen.due(time.time())
        startwhen.due(time.time() + 1)
        self.assertEqual(store.state["threads"][c]["startWhen"]["blocked"], "PR acme/app#22 was merged")
        self.assertFalse(store.state["threads"][c].get("discarded"))

    def test_failed_checks(self):
        tid, out = self.new([{"pr": "acme/app#23", "is": "failed"}])
        self.assertEqual(out["waiting"], "PR acme/app#23's checks fail")
        self.checks["acme/app#23"] = "failed"
        startwhen.due(time.time())
        self.assertEqual(len(self.runs_of(tid)), 1)

    def test_bad_otherwise_refused(self):
        code, _ = orch_call("/api/threads/new", {"cwd": str(TMP), "first_message": "x",
                                                   "start_when": [{"pr": "a/b#1"}], "otherwise": "maybe"})
        self.assertEqual(code, 400)

    def test_dead_chain_blocks_every_row_asks_once(self):
        x = self.new([{"at": "2030-01-01T00:00"}], first="X")[0]
        y = self.new([{"thread": x}], first="Y")[0]
        z = self.new([{"thread": y}], first="Z")[0]
        self.assertEqual(call("/api/threads/start-when", {"thread": x, "action": "discard"})[0], 200)
        for _ in range(3):
            startwhen.due()
        self.assertEqual(store.state["threads"][y]["startWhen"]["blocked"], f"{x} was discarded")
        self.assertEqual(store.state["threads"][z]["startWhen"]["blocked"], f"{y} can't start: {x} was discarded")
        told = [e["thread"] for e in events.events_box()["pending"] if e["decision"] == "blocked"]
        self.assertEqual(told, [y])                     # the first row of the dead chain asks, the rest only say so
        self.assertEqual(call("/api/threads/start-when", {"thread": y, "action": "start"})[0], 200)
        startwhen.due()
        self.assertNotIn("blocked", store.state["threads"][z]["startWhen"])   # Y runs: Z waits for it again


class TypedConditions(Base):
    def test_legacy_falsey_is_defaults_survive_all_three_apis(self):
        for selector, ref, expected in (("thread", "T02", {"thread": "T02", "is": "done"}),
                                         ("pr", "a/b#1", {"pr": "a/b#1"})):
            for empty in (None, "", False, 0, 0.0, [], {}):
                with self.subTest(selector=selector, is_value=empty):
                    condition = {selector: ref, "is": empty}
                    tid, _ = self.new(condition)
                    self.assertEqual(store.state["threads"][tid]["startWhen"]["conds"], [expected])
                    code, out = orch_call("/api/threads/start-when", {
                        "thread": tid, "action": "change", "start_when": condition})
                    self.assertEqual(code, 200, out)
                    self.assertEqual(store.state["threads"][tid]["startWhen"]["conds"], [expected])
                    code, out = orch_call("/api/threads/wait", {"thread": "T03", "until": condition})
                    self.assertEqual(code, 200, out)
                    self.assertEqual(store.state["threads"]["T03"]["waitFor"]["conds"], [expected])
        for selector, ref in (("thread", "T02"), ("pr", "a/b#1")):
            for invalid in (True, 1, 1.0, ["done"], {"state": "done"}):
                with self.subTest(selector=selector, invalid=invalid):
                    self.assertTrue(startwhen.check({selector: ref, "is": invalid})[1])

    def test_explicit_timezones_and_roundtrip(self):
        from board.startwhen_models import TimeCondition, condition_dict, parse_condition
        for wall, zone, expected in (
            ("2026-01-12T09:00", "Europe/Berlin", "2026-01-12T08:00:00Z"),
            ("2026-07-12T09:00", "Europe/Berlin", "2026-07-12T07:00:00Z"),
            ("2026-07-12T09:00", "America/New_York", "2026-07-12T13:00:00Z"),
            ("2026-07-12T09:00+01:00", "Europe/Berlin", "2026-07-12T08:00:00Z"),
            ("2026-07-12T09:00Z", "UTC", "2026-07-12T09:00:00Z"),
            ("2026-10-25T02:30", "Europe/Berlin", "2026-10-25T00:30:00Z"),
            ("2026-10-25T02:30+01:00", "Europe/Berlin", "2026-10-25T01:30:00Z"),
        ):
            with self.subTest(wall=wall, zone=zone):
                c = TimeCondition(at=wall, tz=zone)
                self.assertEqual(c.at, expected)
                self.assertEqual(condition_dict(parse_condition(json.loads(c.model_dump_json()))), c.model_dump())
                self.assertIn(zone, startwhen.words(c.model_dump()))

    def test_board_default_and_bad_zones(self):
        settings = TMP / "timezone-settings.json"
        settings.write_text(json.dumps({"timezone": "Europe/Berlin"}), encoding="utf-8")
        old = config.SETTINGS_FILE
        self.addCleanup(setattr, config, "SETTINGS_FILE", old)
        config.SETTINGS_FILE = settings
        out, err = startwhen.check({"at": "2026-07-12T09:00"})
        self.assertEqual(err, "")
        self.assertEqual(out, [{"at": "2026-07-12T07:00:00Z", "tz": "Europe/Berlin"}])
        for bad in ({"at": "2026-07-12T09:00", "tz": "Mars/Olympus"},
                    {"at": "2026-03-29T02:30", "tz": "Europe/Berlin"},
                    {"at": 123}, {"user_message": 123}, {"thread": "T02", "pr": "a/b#1"},
                    {"thread": "T02", "outcome": {"any_of": []}},
                    {"thread": "T02", "outcome": {"typo": "A"}}):
            self.assertTrue(startwhen.check(bad)[1], bad)

    def test_composable_branches_discard_only_after_terminal_result(self):
        from board.startwhen_models import parse_outcome
        report = 'OUTCOME: {"kind":"build","label":"A","pr":"a/b#1","verdict":"pass","artifacts":["report.txt"],"data":{"count":2}}'
        self.assertEqual(parse_outcome(report).data, {"count": 2})
        self.assertEqual(parse_outcome('OUTCOME: kind=build label="branch A" verdict=pass').label, "branch A")
        self.assertIsNone(parse_outcome('OUTCOME: {broken'))
        self.assertIsNone(parse_outcome('OUTCOME: typo=A'))
        self.assertIsNone(parse_outcome('OUTCOME: {}'))
        predicate = {"all_of": [{"kind": "build"}, {"any_of": [{"label": "A"}, {"label": "C"}]},
                                  {"not": {"verdict": "fail"}}, {"data": {"count": 2}}]}
        a, _ = self.new({"thread": "T02", "outcome": predicate})
        b, _ = self.new({"thread": "T02", "outcome": "B"})
        for tid in (a, b):
            self.assertEqual(orch_call("/api/threads/start-when", {
                "thread": tid, "action": "change", "start_when": store.state["threads"][tid]["startWhen"]["conds"],
                "otherwise": "discard"})[0], 200)
        startwhen.due()
        self.assertFalse(self.started)
        self.assertNotIn("discarded", store.state["threads"][b])
        store.state["messages"].append({"thread": "T02", "answer": report, "state": "answered"})
        store.state["threads"]["T02"].update(status="done", complete=False)
        self.assertEqual(startwhen.due(), [a])
        self.assertTrue(store.state["threads"][b]["discarded"])
        self.assertFalse(self.runs_of(b))

    def test_wait_api_uses_typed_predicates_and_timezones(self):
        code, out = orch_call("/api/threads/wait", {"thread": "T03", "until": [
            {"thread": "T02", "is": "answered", "outcome": {"verdict": "pass"}},
            {"at": "2020-07-12T09:00", "tz": "Europe/Berlin"}], "then": "inspect the result"})
        self.assertEqual(code, 200, out)
        conds = store.state["threads"]["T03"]["waitFor"]["conds"]
        self.assertEqual(conds[1], {"at": "2020-07-12T07:00:00Z", "tz": "Europe/Berlin"})
        self.assertFalse(startwhen._met_now(conds[0], "", time.time()))
        store.state["messages"].append({"thread": "T02", "state": "answered", "answer": "OUTCOME: verdict=pass"})
        self.assertTrue(startwhen._met_now(conds[0], "", time.time()))
        self.assertEqual(orch_call("/api/threads/wait", {"thread": "T03", "until": {
            "at": "2026-07-12", "tz": "Invalid/Zone"}})[0], 400)

    def test_legacy_state_roundtrip_and_wire_shapes(self):
        legacy = [{"thread": "T02", "is": "done"}, {"pr": "a/b#1"}, {"run": "a/b/123"},
                  {"at": "2020-01-01T00:00:00Z"}, {"user_message": "ORCH"}]
        for c in legacy:
            out, err = startwhen.check(c)
            self.assertEqual(err, "")
            self.assertEqual(out, [{**c, "tz": "Z"}] if "at" in c else [c])
        tid, _ = self.new({"at": "2020-01-01T00:00:00Z"})
        store.state["threads"][tid]["startWhen"]["conds"][0].pop("tz")
        # The old state format has no discriminator or timezone. Reload it from disk unchanged.
        path = TMP / "legacy-state.json"
        path.write_text(json.dumps(store.state), encoding="utf-8")
        store.state.clear()
        store.state.update(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(startwhen.due(), [tid])


class OutcomeReadiness(Base):
    def test_outcome_text_survives_real_persistence_and_drives_branches(self):
        # Only the external launch boundary is recorded by Base. Parsing, API validation,
        # scheduling, save_and_push, state.json writes and restart loading are real.
        folder = tempfile.TemporaryDirectory(prefix="outcome-persistence-", dir=TMP)
        self.addCleanup(folder.cleanup)
        self.addCleanup(setattr, config, "STATE_FILE", config.STATE_FILE)
        config.STATE_FILE = pathlib.Path(folder.name) / "state.json"
        store.save_and_push = self.real_save_and_push
        initial = json.dumps(store.state)
        for report in ('OUTCOME: {"kind":"build","label":"A","verdict":"pass","data":{"count":2}}',
                       'OUTCOME: kind=build label=A verdict=pass data=\'{"count":2}\''):
            with self.subTest(report=report):
                store.state.clear()
                store.state.update(json.loads(initial))
                self.started.clear()
                a, _ = self.new({"thread": "T02", "outcome": {
                    "all_of": [{"kind": "build"}, {"label": "A"}, {"data": {"count": 2}}]}})
                b, _ = self.new({"thread": "T02", "outcome": "B"})
                for tid in (a, b):
                    code, response = orch_call("/api/threads/start-when", {
                        "thread": tid, "action": "change", "otherwise": "discard",
                        "start_when": store.state["threads"][tid]["startWhen"]["conds"]})
                    self.assertEqual(code, 200, response)
                self.assertEqual(startwhen.due(), [])
                # Persist raw report text, not a pre-parsed OutcomeResult or branch decision.
                store.state["messages"].append({"thread": "T02", "answer": report, "state": "answered"})
                store.state["threads"]["T02"].update(status="done", complete=False)
                store.save_and_push()
                disk = store.load()
                self.assertEqual(disk["messages"][-1]["answer"], report)
                store.state.clear()
                store.state.update(disk)
                self.assertEqual(startwhen.last_report("T02"), report)
                # due() itself parses the reloaded text and evaluates typed predicates.
                self.assertEqual(startwhen.due(), [a])
                self.assertEqual([tid for tid, _ in self.started], [a])
                self.assertIn(report, next(m for m in store.state["messages"] if m["thread"] == a)["startFacts"])
                disk = store.load()
                self.assertNotIn("startWhen", disk["threads"][a])
                self.assertTrue(disk["threads"][b]["discarded"])
                self.assertEqual(disk["threads"][b]["status"], "done")
                self.assertEqual(next(m for m in disk["messages"] if m["thread"] == b)["state"], "deleted")
                store.state.clear()
                store.state.update(store.load())
                self.assertEqual(startwhen.due(), [])
                self.assertEqual([tid for tid, _ in self.started], [a])
                self.assertTrue(store.state["threads"][b]["discarded"])

    def test_self_closing_review_and_probe_outcomes_start_discard_or_block(self):
        for kind in ("review", "probe"):
            with self.subTest(kind=kind):
                store.state["threads"]["T02"].update(kind=kind, status="done", complete=True)
                store.state["messages"].append({"thread": "T02", "state": "answered", "answer": "OUTCOME: A"})
                accepted, _ = self.new({"thread": "T02", "outcome": "A"})
                discarded, _ = self.new({"thread": "T02", "outcome": "B"})
                blocked, _ = self.new({"thread": "T02", "outcome": "C"})
                code, out = orch_call("/api/threads/start-when", {
                    "thread": discarded, "action": "change", "start_when": {"thread": "T02", "outcome": "B"},
                    "otherwise": "discard"})
                self.assertEqual(code, 200, out)
                self.assertEqual(startwhen.due(), [accepted])
                self.assertTrue(store.state["threads"][discarded]["discarded"])
                self.assertFalse(self.runs_of(discarded))
                self.assertIn("different outcome", store.state["threads"][blocked]["startWhen"]["blocked"])
                self.assertFalse(self.runs_of(blocked))
                # Settle the ask branch before the next kind is exercised.
                self.assertTrue(startwhen.discard(blocked, "user"))

    def test_ordinary_work_still_requires_acceptance_before_discard(self):
        store.state["threads"]["T02"].update(kind="work", status="done", complete=True)
        store.state["messages"].append({"thread": "T02", "state": "answered", "answer": "OUTCOME: A"})
        tid, _ = self.new({"thread": "T02", "outcome": "B"})
        code, out = orch_call("/api/threads/start-when", {
            "thread": tid, "action": "change", "start_when": {"thread": "T02", "outcome": "B"},
            "otherwise": "discard"})
        self.assertEqual(code, 200, out)
        self.assertEqual(startwhen.due(), [])
        self.assertIn("startWhen", store.state["threads"][tid])
        self.assertNotIn("discarded", store.state["threads"][tid])
        store.state["threads"]["T02"]["complete"] = False
        self.assertEqual(startwhen.due(), [])
        self.assertTrue(store.state["threads"][tid]["discarded"])

    def test_row_and_wait_text_show_the_outcome_predicate_and_changes(self):
        tid, out = self.new({"thread": "T02", "outcome": "A"})
        self.assertEqual(out["waiting"], 'T02 is done with outcome {"label": "A"}')
        code, out = orch_call("/api/threads/start-when", {
            "thread": tid, "action": "change", "start_when": {"thread": "T02", "outcome": "B"}})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["waiting"], 'T02 is done with outcome {"label": "B"}')
        self.assertEqual(store.state["threads"][tid]["startWhen"]["text"], out["waiting"])
        code, out = orch_call("/api/threads/wait", {"thread": "T03", "until": {
            "thread": "T02", "outcome": {"all_of": [{"label": "A"}, {"not": {"verdict": "fail"}}]}}})
        self.assertEqual(code, 200, out)
        self.assertIn('"all_of"', out["waiting"])
        self.assertIn('"label": "A"', out["waiting"])
        self.assertIn('"not": {"verdict": "fail"}', out["waiting"])

    def test_every_legacy_selector_reaches_its_strict_typed_condition(self):
        for wire in ({"thread": "T02"}, {"pr": "a/b#1"}, {"run": "a/b/123"},
                     {"at": "2026-07-12T09:00Z"}, {"user_message": "ORCH"}):
            with self.subTest(condition=wire):
                tid, _ = self.new(wire)
                self.assertIn("startWhen", store.state["threads"][tid])
        for invalid in ({"thread": "T02", "pr": "a/b#1"}, {"pr": 123}, {"run": 123},
                        {"thread": "T02", "is": "invalid"}):
            self.assertTrue(startwhen.check(invalid)[1])


class TimeCompatibility(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory(prefix="time-compat-", dir=TMP)
        self.addCleanup(folder.cleanup)
        root = pathlib.Path(folder.name)
        for name, path in (("SETTINGS_FILE", root / "settings.json"), ("STATE_FILE", root / "state.json")):
            self.addCleanup(setattr, config, name, getattr(config, name))
            setattr(config, name, path)
        config.SETTINGS_FILE.write_text(json.dumps({"timezone": "Europe/Berlin"}), encoding="utf-8")

    def persisted(self):
        snapshot = json.loads(json.dumps(store.state))
        config.STATE_FILE.write_text(json.dumps(snapshot), encoding="utf-8")
        loaded = store.load()
        self.assertEqual(loaded, snapshot)
        store.state.clear()
        store.state.update(loaded)

    def set_through_apis(self, condition):
        tid, created = self.new(condition)
        code, changed = orch_call("/api/threads/start-when", {
            "thread": tid, "action": "change", "start_when": condition})
        self.assertEqual(code, 200, changed)
        code, waited = orch_call("/api/threads/wait", {"thread": "T03", "until": condition, "then": "inspect"})
        self.assertEqual(code, 200, waited)
        return tid, (created, changed, waited)

    def test_numeric_date_api_validation_persistence_and_utc_scheduling(self):
        from board.startwhen_models import condition_dict, parse_condition
        tid, _ = self.set_through_apis({"at": 20260101})
        expected = {"at": "2025-12-31T23:00:00Z", "tz": "Europe/Berlin"}
        self.assertEqual(startwhen.parse_at(20260101), expected["at"])
        self.persisted()
        for t, key in ((tid, "startWhen"), ("T03", "waitFor")):
            stored = store.state["threads"][t][key]["conds"][0]
            self.assertEqual(stored, expected)
            self.assertEqual(condition_dict(parse_condition(json.loads(json.dumps(stored)))), expected)
        boundary = store.ts(expected["at"])
        self.assertEqual(startwhen.due(boundary - 1), [])
        self.assertEqual(startwhen.due(boundary), [tid])

    def test_numeric_date_host_fallback_matches_legacy_string(self):
        config.SETTINGS_FILE.write_text(json.dumps({"timezone": ""}), encoding="utf-8")
        tid, _ = self.set_through_apis({"at": 20260712})
        self.persisted()
        conds, error = startwhen.check({"at": "20260712"})
        self.assertEqual(error, "")
        self.assertEqual(store.state["threads"][tid]["startWhen"]["conds"], conds)
        self.assertEqual(startwhen.parse_at(20260712), startwhen.parse_at("20260712"))

    def test_invalid_numeric_dates_remain_400s(self):
        for bad in (0, 123, -20260101, 20260230, 20260101.0, True, None, [], {}):
            with self.subTest(at=bad):
                condition = {"at": bad}
                code, _ = orch_call("/api/threads/new", {
                    "cwd": str(TMP), "first_message": "x", "start_when": condition})
                self.assertEqual(code, 400)
                code, _ = orch_call("/api/threads/wait", {"thread": "T03", "until": condition})
                self.assertEqual(code, 400)
                tid, _ = self.new({"at": "2030-01-01T00:00Z"})
                code, _ = orch_call("/api/threads/start-when", {
                    "thread": tid, "action": "change", "start_when": condition})
                self.assertEqual(code, 400)

    def test_zero_offsets_survive_apis_disk_and_berlin_display(self):
        from board import waits
        from board.startwhen_models import condition_dict, parse_condition
        for condition, display in (({"at": "2026-07-12T09:00Z"}, "Z"),
                                   ({"at": "2026-07-12T09:00+00:00"}, "+00:00"),
                                   ({"at": "2026-07-12T09:00", "tz": "Z"}, "Z"),
                                   ({"at": "2026-07-12T09:00", "tz": "+00:00"}, "+00:00")):
            with self.subTest(condition=condition):
                tid, responses = self.set_through_apis(condition)
                expected = {"at": "2026-07-12T09:00:00Z", "tz": display}
                for response in responses:
                    self.assertIn(f"09:00 ({display})", response["waiting"])
                self.persisted()
                for t, key in ((tid, "startWhen"), ("T03", "waitFor")):
                    stored = store.state["threads"][t][key]["conds"][0]
                    self.assertEqual(stored, expected)
                    self.assertEqual(condition_dict(parse_condition(json.loads(json.dumps(stored)))), expected)
                    self.assertIn(f"09:00 ({display})", startwhen.words(stored))
                    self.assertIn(f"09:00 ({display})", waits._fact(stored))
                boundary = store.ts(expected["at"])
                self.assertEqual(startwhen.due(boundary - 1), [])
                self.assertEqual(startwhen.due(boundary), [tid])
        default, error = startwhen.check({"at": "2026-07-12T09:00"})
        self.assertEqual(error, "")
        self.assertEqual(default, [{"at": "2026-07-12T07:00:00Z", "tz": "Europe/Berlin"}])


if __name__ == "__main__":
    unittest.main()

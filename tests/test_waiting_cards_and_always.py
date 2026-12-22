"""A thread that waits on a permission card needs you, whatever its run flag says; and "always" on a card is
remembered: the same kind of step is not asked again in that thread (or in every thread, when chosen), also in its
next run and after a restart. Allow once and no work as before. No engine and no command is ever run.
Run:  python -I tests\\test_waiting_cards_and_always.py
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-waiting-cards-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
import threading

from board import agents, config, decider, decisions, grants, orch, permissions, policy, runs, store, summaries, web
policy.SECOND_LOOK = False   # what a card does once shown; the second look before it: test_second_look.py
runs.start_run = lambda tid, msg: None   # no agent is ever started here
assert config.DATA == TMP, "tests must never touch the real data folder"

HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"]}
PROD = "az containerapp update -n invoice-processor -g rg --image registry.example/app:2"
PROD2 = "az containerapp update -n invoice-processor -g rg --image registry.example/app:3 --revision-suffix b"
NODE = shutil.which("node")
decider.ENGINE_FALLBACK = None
config.SLEEP = lambda s: None
summaries.summarize = lambda msg: None
ASK = ("Built it.\nDONE: built\nLEFT: deploy\nNEEDS YOU: may it deploy?\nGOAL REACHED: no\nCHECKPOINT: release\n"
       "OPTION: deploy it | Deploy it to production")
ASK_REPLY = "DECISION: ask-user\nREASON: deploying is the user's call\nASK: May it deploy to production?"


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def _opts(path, body):
    return locals()          # the old FakeRequest signature, kept so every call site reads the same


def post(path, body, *_a, **_kw):
    o = _opts(path, body, *_a, **_kw)
    cookie = o.get("cookie", o.get("signed", o.get("user", o.get("token", True))))
    agent = o.get("agent", "")
    body = body
    return _post(path, body, cookie=bool(cookie), agent=agent)


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = dict(HANDS_OFF)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True   # routing tests: the request-file gate has its own (test_agent_boundaries)
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        for tid in ("T1", "T2"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "cwd": str(TMP), "driver": "board",
                                           "status": "working", "run": "running", "options": [], "needs": "",
                                           "runId": "r1", "allowed": []}
        self.t = store.state["threads"]["T1"]
        self.n = 0

    def tearDown(self):
        policy.FORCED = None

    def ask(self, command, tid="T1", run="r1", tool="Bash"):
        self.n += 1
        rid = f"{self.n:012x}"
        req = {"id": rid, "thread": tid, "run": run, "tool": tool, "at": stamp(),
               "input": {"command": command} if command is not None else {"file_path": str(TMP / "x.txt")},
               "proof_sha256": "x" * 64}
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps(req), encoding="utf-8")
        return permissions.take(f), rid

    def perm(self, rid):
        return next(p for p in store.state["permissions"] if p["id"] == rid)


class AlwaysIsRemembered(Base):
    def test_allow_once_stands_for_this_threads_goal_for_a_kind_of_step(self):
        what, rid = self.ask("npm publish")
        self.assertEqual(what, "card")
        self.assertEqual(post("/api/permission", {"id": rid, "allow": True})[0], 200)
        self.assertEqual(self.ask("npm publish --tag next")[0], "allow", "the rest of the step in the same run")
        self.t["runId"] = "r2"
        self.assertEqual(self.ask("npm publish", run="r2")[0], "allow", "a further step of that kind: no new card")
        self.assertEqual(self.ask("npm publish --tag next", tid="T2")[0], "card", "another thread still asks")

    def test_allow_once_for_production_stands_for_that_kind_on_this_thread(self):
        # the owner's order (recorded decisions carry over): their own yes to a production step on a card stands for
        # that kind of step on that thread and that resource until the thread closes; another thread still asks
        what, rid = self.ask(PROD)
        self.assertEqual(what, "card")
        self.assertEqual(post("/api/permission", {"id": rid, "allow": True})[0], 200)
        self.assertEqual(self.ask(PROD2)[0], "allow", "the rest of the step in the same run")
        self.t["runId"] = "r2"
        self.assertEqual(self.ask(PROD, run="r2")[0], "allow", "the owner's recorded yes to that kind")
        self.assertEqual(self.ask(PROD, tid="T2")[0], "card", "another thread still asks")

    def test_always_on_a_card_holds_for_this_kind_of_step_in_later_runs(self):
        what, rid = self.ask("npm publish")
        self.assertEqual(what, "card")
        self.assertEqual(self.perm(rid)["policy"]["always"], policy.BY_ID["publish"].title)
        post("/api/permission", {"id": rid, "allow": True, "always": True})
        self.t["runId"] = "r2"
        self.assertEqual(self.ask("npm publish --tag next", run="r2")[0], "allow", "a different command of the same kind, next run")
        self.assertEqual(self.ask("npm publish --tag next", tid="T2")[0], "card", "chosen for this thread only: another thread still asks")
        self.assertNotIn("Bash", self.t["allowed"], "never more than the card named: not every command")

    def test_always_survives_a_restart(self):
        _, rid = self.ask("npm publish")
        post("/api/permission", {"id": rid, "allow": True, "always": True})
        saved = json.loads(json.dumps(store.state))           # what state.json holds
        store.state.clear()
        store.state.update(saved)
        self.t = store.state["threads"]["T1"]
        self.t["runId"] = "r9"
        self.assertEqual(self.ask("npm publish", run="r9")[0], "allow")

    def test_production_never_granted_in_every_thread(self):
        _, rid = self.ask(PROD)
        post("/api/permission", {"id": rid, "allow": True, "always": True, "scope": "all"})
        self.assertEqual(self.ask(PROD2, tid="T2", run="r5")[0], "card")
        store.state["threads"]["T3"] = {"id": "T3", "cwd": str(TMP), "runId": "q1", "run": "running", "status": "working"}
        self.assertEqual(self.ask(PROD, tid="T3", run="q1")[0], "card", "also a thread made later")
        self.assertNotIn("production", grants.everywhere()["classes"])

    def test_a_no_on_a_card_takes_always_back(self):
        _, rid = self.ask(PROD)
        post("/api/permission", {"id": rid, "allow": True, "always": True})
        grants.card_refused(self.t, ["production"], "something else", "r1")
        self.assertEqual(self.ask(PROD2)[0], "deny", "their later no wins")

    def test_a_no_in_one_thread_wins_over_every_thread(self):
        _, rid = self.ask(PROD)
        post("/api/permission", {"id": rid, "allow": True, "always": True, "scope": "all"})
        _, rid2 = self.ask(PROD, tid="T2")
        self.assertEqual(self.perm(rid2)["state"], "waiting")
        grants.card_refused(store.state["threads"]["T2"], ["production"], "x", "r1")
        self.assertEqual(self.ask(PROD2, tid="T2")[0], "deny")
        self.assertEqual(self.ask(PROD2, tid="T1")[0], "allow")

    def test_revoke_in_the_thread(self):
        _, rid = self.ask(PROD)
        post("/api/permission", {"id": rid, "allow": True, "always": True})
        post("/api/revoke", {"thread": "T1", "class": "production"})
        self.t["runId"] = "r2"
        self.assertEqual(self.ask(PROD, run="r2")[0], "card")

    def test_deny_works_as_before(self):
        _, rid = self.ask(PROD)
        post("/api/permission", {"id": rid, "allow": False})
        self.assertEqual(self.perm(rid)["state"], "denied")
        self.assertEqual(self.ask(PROD2)[0], "deny")

    def test_a_card_for_a_key_file_has_no_always(self):
        what, rid = self.ask("cat ~/.ssh/id_ed25519")
        self.assertEqual(what, "card")
        self.assertNotIn("always", self.perm(rid)["policy"])
        post("/api/permission", {"id": rid, "allow": True, "always": True})
        self.assertEqual(self.ask("cat ~/.ssh/id_ed25519")[0], "allow", "their yes covers the rest of this run")
        self.assertEqual(self.ask("cat ~/.ssh/id_ed25519", run="r2")[0], "card", "always never covers a key file")

    def test_a_card_without_a_kind_allows_its_tool_as_before_and_in_every_thread(self):
        policy.FORCED = {"preset": "strict"}          # (hands-off gives a step without a kind to the orchestrator)
        what, rid = self.ask(None, tool="mcp__demo__do")
        self.assertEqual(what, "card")
        post("/api/permission", {"id": rid, "allow": True, "always": True, "scope": "all"})
        self.assertIn("mcp__demo__do", self.t["allowed"])
        self.assertEqual(self.ask(None, tid="T2", tool="mcp__demo__do")[0], "allow")
        args = agents.claude_args("T2", store.state["threads"]["T2"], "go", "r1", resume=False)
        self.assertIn("mcp__demo__do", args[args.index("--allowedTools") + 1])

    def test_a_forged_every_thread_entry_is_ignored(self):
        store.state["alwaysAllowed"] = {"classes": {"no-such-class": {}}, "tools": ["Bash,Write", 5]}
        self.assertEqual(grants.everywhere(), {"classes": {}, "tools": []})


class WaitingCardIsOnYou(Base):
    def test_a_card_moves_the_row_to_needs_you_and_back_when_answered(self):
        _, rid = self.ask(PROD)
        self.assertEqual(self.t["status"], "need")
        post("/api/permission", {"id": rid, "allow": True})
        self.assertEqual(self.t["status"], "working")

    def test_a_second_card_keeps_it_on_you(self):
        _, a = self.ask(PROD)
        _, b = self.ask("cat ~/.ssh/id_ed25519")
        post("/api/permission", {"id": a, "allow": True})
        self.assertEqual(self.t["status"], "need", "another card still waits")
        post("/api/permission", {"id": b, "allow": False})
        self.assertEqual(self.t["status"], "working")

    def test_the_orchestrators_note_says_it_waits_for_the_user(self):
        store.state["messages"].append({"id": "m1", "thread": "T1", "text": "deploy it", "state": "running"})
        self.assertIn("working now", orch.thread_now("T1"))
        self.ask(PROD)
        line = orch.thread_now("T1")
        self.assertIn("waits for the user", line)
        self.assertNotIn("asks the user nothing", line)


class DecisionsLeaveNoFalseWorking(Base):
    """Deciding a waiting thread again (redecide_waiting), or a decision that ends without moving the thread, never
    leaves the row on "working" while it waits for the user."""
    def setUp(self):
        super().setUp()
        policy.FORCED = {"preset": "strict"}         # the question stays the user's: it is asked, not decided
        decisions._engine_busy.clear()
        decisions._again.clear()
        self.engine = lambda prompt, cwd: (ASK_REPLY, {"secs": 0.1, "cost_usd": 0.0})
        decider.ENGINE = lambda prompt, cwd: self.engine(prompt, cwd)
        for tid in ("T1", "T2"):
            t = store.state["threads"][tid]
            t.update(status="need", run="idle", needs="May it deploy to production?", asked="May it deploy to production?")
            store.state["messages"].append({"id": "m" + tid, "thread": tid, "text": "go", "state": "answered", "answer": ASK,
                                            "at": stamp(), "startedAt": stamp(), "answeredAt": stamp()})

    def wait_idle(self, secs=10.0):
        end = time.time() + secs
        while time.time() < end and (decisions._again or decisions._engine_busy):
            time.sleep(0.05)

    def test_threads_waiting_their_turn_stay_on_needs_you(self):
        gate, inside = threading.Event(), threading.Event()

        def slow(prompt, cwd):
            inside.set()
            gate.wait(10)
            return ASK_REPLY, {"secs": 0.1, "cost_usd": 0.0}
        self.engine = slow
        self.assertEqual(sorted(decisions.redecide_waiting("test")), ["T1", "T2"])
        self.assertTrue(inside.wait(10))
        first = next(tid for tid in ("T1", "T2") if store.state["threads"][tid].get("deciding"))
        other = "T2" if first == "T1" else "T1"
        self.assertEqual(store.state["threads"][other]["status"], "need", "its turn has not come: it still waits for you")
        self.assertFalse(store.state["threads"][other].get("deciding"))
        self.assertEqual(decisions.redecide_waiting("again"), [], "a thread already picked is not picked twice")
        gate.set()
        self.wait_idle()
        for tid in ("T1", "T2"):
            self.assertEqual(store.state["threads"][tid]["status"], "need",
                             (tid, store.state["threads"][tid], list(store.recent_decisions(tid, n=5))))
            self.assertFalse(store.state["threads"][tid].get("deciding"))

    def test_a_broken_engine_leaves_it_on_needs_you(self):
        def boom(prompt, cwd):
            raise RuntimeError("engine down")
        self.engine = boom
        decisions.redecide_waiting("test", only=["T1"])
        self.wait_idle()
        self.assertEqual(self.t["status"], "need")
        self.assertFalse(self.t.get("deciding"))

    def test_a_decision_that_moves_nothing_puts_it_back_on_needs_you(self):
        # the run ended and the engine is deciding ("working", "the orchestrator is deciding this…"); the decision
        # ends without moving the thread (superseded, or anything else): the row is back on "needs you"
        self.t.update(status="working", deciding=True, needs=decisions.DECIDING_NOTE)
        real = decisions.apply_decision
        decisions.apply_decision = lambda *a, **k: None
        try:
            decisions.decide_next("T1", store.state["messages"][-2], {})
        finally:
            decisions.apply_decision = real
        self.assertEqual(self.t["status"], "need")
        self.assertEqual(self.t["needs"], "May it deploy to production?", "what it asked before, not the deciding note")

    def test_a_decision_skipped_because_another_is_going_waits_for_that_one(self):
        self.t.update(status="working", deciding=True, needs=decisions.DECIDING_NOTE)
        decisions._engine_busy.add("T1")
        decisions.decide_next("T1", store.state["messages"][-2], {})
        self.assertEqual(self.t["status"], "working", "the decision still going settles it")
        decisions._engine_busy.discard("T1")
        self.t["deciding"] = True
        store.procs["T1"] = object()                 # skipped because a run started: that run is the work
        decisions.decide_next("T1", store.state["messages"][-2], {})
        self.assertEqual(self.t["status"], "working")
        store.procs.clear()
        self.t["deciding"] = True
        decisions._engine_busy.add("T2")             # skipped for another reason, nothing going: back to you
        real = decisions.apply_decision
        decisions.apply_decision = lambda *a, **k: None
        try:
            decisions.decide_next("T1", store.state["messages"][-2], {})
        finally:
            decisions.apply_decision = real
        self.assertEqual(self.t["status"], "need")

    def test_a_real_run_after_a_continue_stays_working(self):
        self.t.update(status="working", run="running")
        self.assertFalse(decisions.settle_idle("T1", self.t))
        self.t.update(run="idle")
        store.state["messages"].append({"id": "q1", "thread": "T1", "text": "next", "state": "queued", "at": stamp()})
        self.assertFalse(decisions.settle_idle("T1", self.t), "a queued message starts next")


@unittest.skipUnless(NODE, "node is not installed")
class PageShowsNeedsYou(unittest.TestCase):
    """The page's own tab rule, run in node: a waiting card puts a running thread in "needs you"."""
    def tab(self, thread, perms):
        page = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        def grab(head):
            m = re.search(r"^  " + re.escape(head) + r".*?(?=^  (?:const|function|//)|^\s*$)", page, re.S | re.M)
            assert m, head
            return m.group(0)
        js = "\n".join(["let S={threads:{},messages:[],permissions:" + json.dumps(perms) + "};",
                        "const isOrch=t=>t.id==='ORCH';", grab("const snoozed="), grab("const onHold="), grab("const sumWait="),
                        grab("const summarizing="), grab("function waitingPerms("), grab("const busy="),
                        grab("const tabOf="), f"console.log(JSON.stringify(tabOf({json.dumps(thread)})));"])
        r = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_running_with_a_waiting_card_is_needs_you(self):
        for status in ("working", "need"):
            t = {"id": "T05", "status": status, "run": "running"}
            self.assertEqual(self.tab(t, [{"thread": "T05", "state": "waiting"}]), "need")

    def test_user_hold_surfaces_waiting_card_unless_snoozed(self):
        t = {"id": "T05", "status": "need", "run": "idle", "hold": {"by": "user", "stop": True}}
        self.assertEqual(self.tab(t, [{"thread": "T05", "state": "waiting"}]), "need")
        snoozed = {**t, "snoozeUntil": "2099-01-01T00:00:00Z"}
        self.assertEqual(self.tab(snoozed, [{"thread": "T05", "state": "waiting"}]), "waiting")

    def test_running_without_a_card_is_working(self):
        t = {"id": "T05", "status": "need", "run": "running"}
        self.assertEqual(self.tab(t, [{"thread": "T05", "state": "allowed"}, {"thread": "T05", "state": "deciding"}]),
                         "working")


if __name__ == "__main__":
    unittest.main()

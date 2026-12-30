"""A permission card nobody answers does not hang. The agent's program gives up on a question that gets no answer
for 30 minutes; the step is then not run, and its card used to stay on the page with nobody listening. Now the
bridge stops waiting first (25 minutes) and says so: the board closes the card, the agent is told that the step was
not run and still needs its yes, and the thread goes on. The same step gets no second card in that run, a card
never outlives its run, one open card does not hold back the run's other requests, and the orchestrator is told
that a card without an answer is no fault of a tool. No engine and no command is ever run.
Run:  python -I tests\\test_unanswered_cards.py
"""
import importlib.util
import json
import os
import pathlib
import queue
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-unanswered-cards-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from http.server import ThreadingHTTPServer

from board import (agents, config, decider, decisions, grants, permissions, policy, prompts, runs, steps, store, summaries,
                   textrules, web)
policy.SECOND_LOOK = False   # what a card does once shown; the second look before it: test_second_look.py
runs.start_run = lambda tid, msg: None   # no agent is ever started here
assert config.DATA == TMP, "tests must never touch the real data folder"

HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"]}
PROD = "az containerapp update -n invoice-processor -g rg --image registry.example/app:2"
PROD2 = "az containerapp update -n invoice-processor -g rg --image registry.example/app:3 --revision-suffix b"
MERGE = "gh pr merge 12 --merge"
KEY = "cat ~/.ssh/id_ed25519"
ANSWER = "Built it.\nDONE: built\nLEFT: the deploy\nNEEDS YOU: may it deploy?\nGOAL REACHED: no\nCHECKPOINT: release"
PROOF = "the-bridge-s-secret"
decider.ENGINE_FALLBACK = None
config.SLEEP = lambda s: None
summaries.summarize = lambda msg: None


def stamp(ago=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


class FakeGet(web.H):
    def __init__(self, path):
        self.path = path
        self.headers = {"Host": f"127.0.0.1:{config.PORT}"}
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def get(path):
    r = FakeGet(path)
    r.do_GET()
    return r.out


class FakePost(web.H):
    def __init__(self, path, body):
        import io
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body):
    r = FakePost(path, body)
    r.do_POST()
    return r.out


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
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        for tid in ("T1", "T2"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "cwd": str(TMP), "driver": "board",
                                           "status": "working", "run": "running", "options": [], "needs": "",
                                           "runId": "r1", "allowed": [], "goal": "ship the demo"}
        self.t = store.state["threads"]["T1"]
        self.n = 0

    def tearDown(self):
        policy.FORCED = None

    def ask(self, command, tid="T1", run="r1", tool="Bash"):
        import hashlib
        self.n += 1
        rid = f"{self.n:012x}"
        req = {"id": rid, "thread": tid, "run": run, "tool": tool, "at": stamp(), "input": {"command": command},
               "proof_sha256": hashlib.sha256(PROOF.encode()).hexdigest()}
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps(req), encoding="utf-8")
        return permissions.take(f), rid

    def perm(self, rid):
        return next(p for p in store.state["permissions"] if p["id"] == rid)

    def gave_up(self, rid, why="time", waited=1500, proof=PROOF):
        return get(f"/api/perm/answer?id={rid}&proof={proof}&give_up={why}&waited={waited}")

    def logged(self, tid="T1"):
        return [d["decision"] for d in store.recent_decisions(tid, n=99)]


class TheBoardClosesTheCard(Base):
    def test_nobody_answered_in_time(self):
        what, rid = self.ask(PROD)
        self.assertEqual((what, self.t["status"]), ("card", "need"))
        self.assertEqual(get(f"/api/perm/answer?id={rid}&proof={PROOF}"), (200, {"answered": False}))
        code, ans = self.gave_up(rid)
        self.assertEqual((code, ans["answered"], ans["allow"]), (200, True, False))
        for part in ("within 25 minutes", "the step was not run", "not a no and not a broken tool", "still needs the user's yes",
                     "don't reach the same result another way", "NEEDS YOU"):
            self.assertIn(part, ans["message"])
        p = self.perm(rid)
        self.assertEqual((p["state"], p["by"], p["auto"]), ("unanswered", "no answer", True))
        self.assertFalse((config.PENDING / f"{rid}.json").exists(), "no card comes back for it")
        self.assertEqual(self.t["status"], "working", "the run goes on")
        self.assertEqual(permissions.waiting_cards("T1"), [])
        d = store.recent_decisions("T1", n=9)[-1]
        self.assertEqual((d["decision"], d["classes"], d["inputs"]), ("card-unanswered", ["production"], {"run": "r1", "request": rid}))
        self.assertIn(PROD[:40], d["message"])
        # whoever asks again for this request hears the same
        self.assertEqual(get(f"/api/perm/answer?id={rid}&proof={PROOF}")[1]["message"], ans["message"])
        self.assertEqual(self.logged().count("card-unanswered"), 1, "said once")

    def test_only_the_bridge_that_asked_can_close_it(self):
        _, rid = self.ask(PROD)
        self.assertEqual(self.gave_up(rid, proof="guessed")[0], 403)
        self.assertEqual(get(f"/api/perm/answer?id=nope&proof={PROOF}&give_up=time")[0], 403)
        self.assertEqual(self.perm(rid)["state"], "waiting")
        self.assertEqual(self.gave_up(rid, why="anything-else")[1], {"answered": False}, "an unknown reason closes nothing")
        self.assertEqual(self.perm(rid)["state"], "waiting")

    def test_an_answer_at_the_last_moment_is_kept(self):
        _, rid = self.ask(PROD)
        self.assertEqual(post("/api/permission", {"id": rid, "allow": True})[0], 200)
        code, ans = self.gave_up(rid)
        self.assertEqual((code, ans["allow"]), (200, True))
        self.assertEqual(self.perm(rid)["state"], "allowed")
        self.assertNotIn("card-unanswered", self.logged())
        _, rid = self.ask(KEY)
        post("/api/permission", {"id": rid, "allow": False, "message": "not this one"})
        ans = self.gave_up(rid)[1]
        self.assertIn("The user said no to this step on its card", ans["message"])

    def test_a_question_the_run_took_back_is_no_card(self):
        _, rid = self.ask(PROD)
        code, ans = self.gave_up(rid, why="withdrawn", waited=40)
        self.assertEqual((code, ans["allow"]), (200, False))
        self.assertIn("within 1 minute,", self.gave_up(self.ask(PROD, tid="T2")[1], waited=20)[1]["message"])
        self.assertEqual(self.perm(rid)["state"], "expired")
        self.assertEqual(self.logged()[-1], "card-withdrawn")
        self.assertEqual(self.t["status"], "working")
        self.assertEqual(self.ask(PROD)[0], "card", "it was never left without an answer: asked again as usual")

    def test_another_card_of_the_thread_keeps_it_with_the_user(self):
        _, first = self.ask(PROD)
        _, second = self.ask(KEY)
        self.gave_up(first)
        self.assertEqual(self.t["status"], "need", "the second card still waits for the user")
        self.assertEqual([p["id"] for p in permissions.waiting_cards("T1")], [second])

    def test_a_step_of_the_orchestrators_that_never_got_its_answer(self):
        saved, steps.decide_async = steps.decide_async, lambda rid: None
        self.addCleanup(setattr, steps, "decide_async", saved)
        what, rid = self.ask(MERGE)
        self.assertEqual((what, self.perm(rid)["state"]), ("orchestrator", "deciding"))
        ans = self.gave_up(rid)[1]
        self.assertIn("needs the orchestrator's go-ahead first", ans["message"])
        self.assertEqual(self.perm(rid)["state"], "unanswered")


class NotAskedTwiceInOneRun(Base):
    def unanswered(self, command=PROD):
        _, rid = self.ask(command)
        self.gave_up(rid)
        return rid

    def test_the_same_step_and_its_kind_get_no_second_card_in_that_run(self):
        self.unanswered()
        for command in (PROD, PROD2):
            with self.subTest(command=command):
                what, rid = self.ask(command)
                self.assertEqual(what, "deny")
                p = self.perm(rid)
                self.assertEqual((p["state"], p["by"]), ("denied", "no answer"))
                for part in ("got no answer", "still needs the user's yes", "not asked again in this run", "NEEDS YOU"):
                    self.assertIn(part, p["message"])
        self.assertEqual(self.t["status"], "working", "no card, so the thread does not turn to the user")
        self.assertEqual(self.ask(KEY)[0], "card", "another kind of step is asked as usual")
        self.assertEqual(self.ask(PROD, tid="T2")[0], "card", "and so is another thread")

    def test_the_next_run_asks_again(self):
        self.unanswered()
        self.t["runId"] = "r2"
        self.assertEqual(self.ask(PROD, run="r2")[0], "card")

    def test_the_users_message_lifts_it(self):
        self.unanswered()
        store.state["messages"].append({"principal": "user", "id": "m1", "thread": "T1", "text": "I am back, what is open?", "at": stamp(-5),
                                        "state": "steered"})
        self.assertEqual(self.ask(PROD)[0], "card", "they are back: the card may wait for them again")

    def test_their_yes_in_words_lets_the_step_through(self):
        self.unanswered()
        grants.user_spoke(self.t, "Yes: deploy the new image to the invoice processor in production now.")
        self.assertEqual(self.ask(PROD)[0], "allow")

    def test_a_card_without_a_kind_is_matched_by_its_step(self):
        policy.FORCED = {"preset": "strict"}
        what, rid = self.ask("some-unknown-tool --do it")
        self.assertEqual(what, "card")
        self.gave_up(rid)
        self.assertEqual(self.ask("some-unknown-tool   --do it")[0], "deny")
        self.assertEqual(self.ask("some-other-tool --do it")[0], "card")


class ACardNeverOutlivesItsRun(Base):
    def test_the_end_of_the_run_closes_what_it_left_open(self):
        _, mine = self.ask(PROD)
        _, other = self.ask(PROD, tid="T2")
        permissions.run_ended("T1")
        self.assertEqual(self.perm(mine)["state"], "expired")
        self.assertFalse((config.PENDING / f"{mine}.json").exists())
        self.assertEqual(self.perm(other)["state"], "waiting", "another thread's card is not touched")
        ans = get(f"/api/perm/answer?id={mine}&proof={PROOF}")[1]
        self.assertEqual((ans["answered"], ans["allow"]), (True, False))
        self.assertEqual(post("/api/permission", {"id": mine, "allow": True})[0], 409, "nothing left to click")


class WhatTheOrchestratorIsTold(Base):
    def answered(self):
        m = {"id": "m0", "thread": "T1", "text": "go", "at": stamp(600), "state": "answered", "answer": ANSWER,
             "startedAt": stamp(600), "answeredAt": stamp(0), "cost": 0.1}
        store.state["messages"].append(m)
        return m

    def prompt(self, msg):
        return decisions.engine_prompt("T1", self.t, msg, textrules.parse_summary(msg["answer"]), list(store.state["messages"]), [])

    def test_the_engine_and_the_step_engine_are_told(self):
        msg = self.answered()
        self.assertNotIn("A CARD NOBODY ANSWERED", self.prompt(msg))
        _, rid = self.ask(PROD)
        self.gave_up(rid)
        text = " ".join(self.prompt(msg).split())
        for part in ("A CARD NOBODY ANSWERED", PROD, "production: " + policy.BY_ID["production"].title,
                     "not a no, and not a fault of a tool or of the board", "never send the agent to the same result",
                     "ask the user once", "the user decides"):
            self.assertIn(part, text)
        step = " ".join(steps.step_prompt("T1", self.t, {"tool": "Bash", "run": "r1", "input": {"command": MERGE}},
                                          ["merge-pr"], []).split())
        self.assertIn("A CARD NOBODY ANSWERED", step)
        self.assertIn("gets deny", step)
        self.t["runId"] = "r2"                           # the next run: that card is history, its report says what is open
        self.assertNotIn("A CARD NOBODY ANSWERED", self.prompt(msg))

    def test_the_rules_say_it(self):
        engine = " ".join(" ".join(prompts.ENGINE_PATHS).split())
        self.assertIn("neither is a permission card that got no answer in time", engine)
        self.assertIn("the user was not there to say yes", engine)
        self.assertIn("A permission card that got no answer in time is not such a fault either", prompts.ASKING)
        self.assertIn("A permission card that got no answer in time is not such a fault either", prompts.rules())


class TheBridge(Base):
    """perm_mcp.py against the board's own handler on a spare port."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        web.HOSTS.add(f"127.0.0.1:{cls.port}")
        web.ORIGINS.add(f"http://127.0.0.1:{cls.port}")    # the bridge asks with a POST, as the board's own origin

    @classmethod
    def tearDownClass(cls):
        web.HOSTS.discard(f"127.0.0.1:{cls.port}")
        web.ORIGINS.discard(f"http://127.0.0.1:{cls.port}")
        cls.srv.shutdown()
        cls.srv.server_close()

    def bridge(self):
        # the bridge runs inside this test's process: this process stands for T1's running agent (board/peers.py)
        store.state["threads"]["T1"]["pid"] = os.getpid()
        os.environ.update(BOARD_DIR=str(TMP), BOARD_THREAD="T1", BOARD_RUN="r1", BOARD_PORT=str(self.port))
        spec = importlib.util.spec_from_file_location("perm_mcp_unanswered", HERE / "board" / "gates" / "perm_mcp.py")
        pm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pm)
        return pm

    def take_until(self, done, secs=15.0):
        """The board's watcher, by hand: every request file is taken until done() holds."""
        end = time.time() + secs
        while time.time() < end:
            for f in config.PENDING.glob("*.json"):
                permissions.take(f)
            if done():
                return True
            time.sleep(0.02)
        return False

    def test_the_pcs_sleep_is_not_waited(self):
        """Nobody answers a card while the PC sleeps: a step of the wait that came back far too late is left out."""
        pm = self.bridge()
        t = [0.0]
        clock = pm.AwakeClock(0.5, now=lambda: t[0])
        for _ in range(10):
            t[0] += 0.5
            clock.waited()
        t[0] += 39 * 60                                    # the laptop was closed
        self.assertLess(clock.waited(), 120)
        t[0] += 30                                         # a slow step is not sleep
        self.assertGreater(clock.waited(), 30)

    def test_the_wait_is_25_minutes_and_can_be_set(self):
        pm = self.bridge()
        self.assertEqual(pm.CARD_WAIT, 1500)
        self.assertLess(pm.CARD_WAIT, 1800, "under the 30 minutes after which the agent's program gives up by itself")
        os.environ["BOARD_CARD_WAIT"] = "90"
        self.addCleanup(os.environ.pop, "BOARD_CARD_WAIT", None)
        self.assertEqual(self.bridge().CARD_WAIT, 90)
        os.environ["BOARD_CARD_WAIT"] = "soon"
        self.assertEqual(self.bridge().CARD_WAIT, 1500)

    def test_the_bridges_clock_is_the_only_one_on_a_card(self):
        """The agent's program gives up by itself on a call that says nothing for 30 minutes, and the agent then only
        hears that the tool hung. The run's settings put that limit a week out for the bridge, so a card ends when
        the bridge says so, with the board's words. The wait set for the board reaches the bridge; 0 waits until the
        card is answered."""
        def settings():
            return json.loads(agents.mcp_config("T1", "r1"))["mcpServers"]["board"]
        os.environ.pop("BOARD_CARD_WAIT", None)
        self.addCleanup(os.environ.pop, "BOARD_CARD_WAIT", None)
        self.assertGreaterEqual(settings()["timeout"], 7 * 24 * 3600 * 1000)
        self.assertNotIn("BOARD_CARD_WAIT", settings()["env"], "not set for the board: the bridge's own 25 minutes")
        os.environ["BOARD_CARD_WAIT"] = "0"
        self.assertEqual(settings()["env"]["BOARD_CARD_WAIT"], "0")
        self.assertEqual(self.bridge().CARD_WAIT, 0)
        self.assertEqual(settings()["env"]["BOARD_THREAD"], "T1")

    def test_it_stops_waiting_in_time_and_hands_on_the_boards_words(self):
        pm = self.bridge()
        out = {}
        th = threading.Thread(target=lambda: out.update(r=pm.ask({"tool_name": "Bash", "input": {"command": PROD}},
                                                                 wait=0.05, limit=0.6)), daemon=True)
        th.start()
        self.assertTrue(self.take_until(lambda: "r" in out))
        self.assertEqual(out["r"]["behavior"], "deny")
        self.assertIn("Nobody answered this step's card within", out["r"]["message"])
        self.assertIn("still needs the user's yes", out["r"]["message"])
        self.assertEqual([p["state"] for p in store.state["permissions"]], ["unanswered"])
        self.assertEqual(list(config.PENDING.glob("*.json")), [])

    def test_an_answer_in_time_is_handed_on_as_before(self):
        pm = self.bridge()
        out = {}
        th = threading.Thread(target=lambda: out.update(r=pm.ask({"tool_name": "Bash", "input": {"command": PROD}},
                                                                 wait=0.05, limit=30)), daemon=True)
        th.start()
        self.assertTrue(self.take_until(lambda: bool(permissions.waiting_cards("T1"))))
        post("/api/permission", {"id": permissions.waiting_cards("T1")[0]["id"], "allow": True})
        th.join(10)
        self.assertEqual(out["r"], {"behavior": "allow", "updatedInput": {"command": PROD}})

    def test_a_board_that_cannot_be_reached_gets_no_card_later(self):
        pm = self.bridge()
        pm.PORT = 1                                      # nothing listens there
        r = pm.ask({"tool_name": "Bash", "input": {"command": PROD}}, wait=0.01, limit=0.05, patience=0.2)
        self.assertEqual(r["behavior"], "deny")
        self.assertIn("the step was not run", r["message"])
        self.assertEqual(list(config.PENDING.glob("*.json")), [], "the request file is gone: no card for a question nobody waits for")

    def run_main(self, pm):
        """The bridge's main loop on lines the test hands it one by one; what it sends back is collected."""
        lines, sent = queue.Queue(), []
        pm.send = sent.append

        def feed():
            while True:
                line = lines.get()
                if line is None:
                    return
                yield json.dumps(line)

        th = threading.Thread(target=pm.main, args=(feed(),), daemon=True)
        th.start()
        return lines, sent, th

    def test_one_open_card_does_not_hold_back_the_next_request(self):
        pm = self.bridge()
        lines, sent, th = self.run_main(pm)
        lines.put({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": PROD}}}})
        self.assertTrue(self.take_until(lambda: bool(permissions.waiting_cards("T1"))))
        lines.put({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "approve", "arguments": {"tool_name": "TodoWrite", "input": {}}}})
        self.assertTrue(self.take_until(lambda: any(m.get("id") == 2 for m in sent)), "the second request got its answer")
        second = json.loads(next(m for m in sent if m.get("id") == 2)["result"]["content"][0]["text"])
        self.assertEqual(second["behavior"], "allow")
        self.assertFalse(any(m.get("id") == 1 for m in sent), "the card still waits")
        # the agent's program takes the first question back: its card is closed, and nothing is sent for it
        card = permissions.waiting_cards("T1")[0]["id"]
        lines.put({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1, "reason": "timeout"}})
        self.assertTrue(self.take_until(lambda: self.perm(card)["state"] == "expired"))
        lines.put(None)
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertFalse(any(m.get("id") == 1 for m in sent))

    def test_a_closed_pipe_closes_what_still_waits(self):
        pm = self.bridge()
        lines, sent, th = self.run_main(pm)
        lines.put({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}})
        lines.put({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                   "params": {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": PROD}}}})
        self.assertTrue(self.take_until(lambda: bool(permissions.waiting_cards("T1"))))
        card = permissions.waiting_cards("T1")[0]["id"]
        lines.put(None)                                  # the run is over
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual(self.perm(card)["state"], "expired")
        self.assertEqual([m.get("id") for m in sent], [7])


class HeldCardsBase(Base):
    """A run whose cards nobody answers, then the board's decision when the run is over."""
    REPORT = "Built it.\nDONE: built\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no"

    def setUp(self) -> None:
        super().setUp()
        store.state["orchEvents"] = {"pending": [], "sent": []}
        self.addCleanup(setattr, decider, "ENGINE", decider.ENGINE)
        self.engine_calls: list[str] = []
        decider.ENGINE = lambda prompt, cwd: (self.engine_calls.append(prompt) or "DECISION: park\nREASON: x", {"secs": 0.1})

    def time_out(self, command: str) -> str:
        _, rid = self.ask(command)
        self.assertEqual(self.gave_up(rid)[0], 200)
        return rid

    def end_run_and_decide(self, *, by_orch: bool = False) -> str:
        self.t.update(run="idle", status="need", deciding=True)
        m = {"id": f"m{len(store.state['messages'])}", "by_orch": by_orch, "thread": "T1", "text": "go", "at": stamp(600), "state": "answered", "answer": self.REPORT,
             "startedAt": stamp(600), "answeredAt": stamp(0), "cost": 0.1}
        store.state["messages"].append(m)
        return decisions.decide_next("T1", m, textrules.parse_summary(m["answer"]))


class ACardNobodyAnsweredIsNeverDroppedQuietly(HeldCardsBase):
    """19 Dec: steps of a thread went unanswered for 25 minutes each; the owner never saw a prompt and the thread never
    ran them. The step is held: the orchestrator hears of it at once, and when the run is over the user gets it in
    "needs you" with the exact command and the rule that matched; one no kind of which stays the user's alone the
    orchestrator may approve in its own name."""

    def test_combined_question_shows_every_command_and_keeps_owner_restrictions(self) -> None:
        long_command = PROD + " --revision-suffix " + "x" * 430 + "-end"
        self.time_out(long_command)
        self.time_out("gh release create v1.0 --notes done")
        self.assertIn("production", self.t["pendingAsk"]["userAlone"])
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertIn(long_command, self.t["needs"])
        self.assertIn("gh release create v1.0 --notes done", self.t["needs"])
        self.assertIn("publish", self.t["askedClasses"])

    def test_the_held_step_keeps_the_command_and_the_rule(self) -> None:
        self.time_out(KEY)
        held = self.t["pendingAsk"]
        self.assertEqual(held["command"], KEY)
        self.assertIn(KEY, held["q"])
        self.assertIn("change-credentials", held["classes"])
        self.assertEqual(held["userAlone"], ["change-credentials"])
        self.assertTrue(held["rule"])
        d = store.recent_decisions("T1", n=9)[-1]
        self.assertEqual(d["decision"], "card-unanswered")
        self.assertEqual(d["held"]["userAlone"], ["change-credentials"])

    def test_the_orchestrator_hears_of_it_at_once(self) -> None:
        self.time_out(KEY)
        [ev] = store.state["orchEvents"]["pending"]
        self.assertEqual((ev["thread"], ev["decision"]), ("T1", "ask-user"))
        self.assertIn("held for the user", ev["line"])
        self.assertIn("cat ~/.ssh", ev["line"])

    def test_when_the_run_ends_the_user_gets_it_in_needs_you(self) -> None:
        self.time_out(KEY)
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertEqual(self.engine_calls, [], "the board asks it itself")
        self.assertEqual(self.t["status"], "need")
        self.assertIn(KEY, self.t["needs"])
        self.assertIn("got no answer on its card", self.t["needs"])
        self.assertIn("change-credentials", self.t["askedClasses"])
        self.assertEqual(self.t["options"][0]["label"], "yes, go ahead")
        self.assertNotIn("pendingAsk", self.t)
        self.assertNotIn("heldAsk", self.t)

    def test_a_kind_that_is_not_the_users_alone_the_orchestrator_may_approve(self) -> None:
        step = "gh release create v1.0 --notes done"       # publishing: the user's under the policy, not theirs alone
        self.time_out(step)
        self.assertEqual(self.t["pendingAsk"]["userAlone"], [])
        self.assertIn("held for an approval", store.state["orchEvents"]["pending"][0]["line"])
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        asked = list(self.t["askedClasses"])
        self.assertIn("publish", asked)
        with store.lock:
            self.assertEqual(grants.approve_held(self.t, "Yes, go ahead.", "ORCH"), (asked, []))
        self.assertEqual(grants.approved_by(self.t, "publish"), "ORCH")
        self.assertEqual(grants.current(self.t).get("publish"), "user")
        self.assertNotIn("publish", (self.t.get("goAheads") or {}).get("user", {}))

    def test_a_step_that_is_the_users_alone_the_orchestrator_may_not(self) -> None:
        self.time_out(KEY)
        self.end_run_and_decide()
        with store.lock:
            self.assertEqual(grants.approve_held(self.t, "Yes, go ahead.", "ORCH")[0], [])
        self.assertIn("change-credentials", self.t["askedClasses"])

    def test_unanswered_question_preserves_late_commands_and_owner_only_classes(self):
        command = "echo " + "x" * 450 + " && read-prod"
        first = permissions.hold_unanswered(self.t, {"input": {"command": command}}, ["production-read"], "25m")
        self.assertIn(command, decisions.held_question(first, self.t)["ask_user"])
        other = command.replace("read-prod", "git push")
        held = permissions.hold_unanswered(self.t, {"input": {"command": other}}, ["push-feature"], "25m")
        self.assertEqual(held["userAlone"], ["production-read"])
        question = decisions.held_question(held, self.t)
        for step in (command, other):
            self.assertIn(step, question["ask_user"])
        self.t.update(askedClasses=question["asked"], askedStep=question["held_step"])
        self.assertEqual(grants.approve_held(self.t, "Yes", "ORCH"), ([], ["production-read"]))
        self.assertNotIn("push-feature", grants.current(self.t))


RELEASE = "gh release create v1.0 --notes done"       # publishing: the user's under the policy, not theirs alone


class EachCardStandsOnItsOwn(HeldCardsBase):
    """T1506 review: every unanswered card keeps its own command and the rule that matched it, through messages that
    come in between; and an approver's yes binds to the held step it answers, never to another step of its kind."""

    def two_cards(self) -> list[dict[str, Any]]:
        self.time_out(KEY)
        self.time_out(RELEASE)
        return list(self.t["pendingAsk"]["cards"])

    def user_writes(self, text: str, ago: int = 300) -> None:
        store.state["messages"].append({"id": f"u{len(store.state['messages'])}", "thread": "T1", "text": text,
                                        "at": stamp(ago), "state": "answered", "principal": "user"})

    def test_a_second_card_never_overwrites_the_first(self) -> None:
        first, second = self.two_cards()
        self.assertEqual((first["command"], second["command"]), (KEY, RELEASE))
        self.assertIn("change-credentials", first["classes"])
        self.assertIn("publish", second["classes"])
        self.assertNotIn("publish", first["classes"])
        self.assertTrue(first["rule"] and second["rule"])
        self.assertNotEqual(first["rule"], second["rule"], "each card keeps the rule that matched it")
        self.assertEqual((first["userAlone"], second["userAlone"]), (["change-credentials"], []))

    def test_the_question_names_each_command_with_its_rule(self) -> None:
        first, second = self.two_cards()
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        needs = self.t["needs"]
        self.assertIn(f"`{KEY}` (rule: {first['rule'][:60]}", needs)
        self.assertIn(f"`{RELEASE}` (rule: {second['rule'][:60]}", needs)
        self.assertEqual(set(self.t["askedClasses"]), {*first["classes"], *second["classes"]})
        self.assertEqual([c["command"] for c in self.t["askedStep"]["cards"]], [KEY, RELEASE])

    def test_a_message_in_between_does_not_drop_the_cards(self) -> None:
        self.two_cards()
        self.user_writes("How is it going?", ago=0)             # after the cards were held
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertIn(KEY, self.t["needs"])
        self.assertIn(RELEASE, self.t["needs"])

    def test_a_no_to_one_card_keeps_the_other(self) -> None:
        self.two_cards()
        with store.lock:
            grants.card_refused(self.t, ["publish"], RELEASE, "r1")
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertIn(KEY, self.t["needs"])
        self.assertNotIn(RELEASE, self.t["needs"])
        self.assertNotIn("publish", self.t["askedClasses"])

    def test_a_card_the_user_has_since_approved_is_not_asked_again(self) -> None:
        self.time_out(RELEASE)
        with store.lock:
            self.t["goAheads"] = {"user": {"publish": {"at": store.now(), "why": "their yes"}}}
        self.assertNotEqual(self.end_run_and_decide(), "ask-user")
        self.assertNotIn(RELEASE, self.t.get("needs") or "")

    def test_a_review_turn_keeps_the_held_cards_for_the_next_decision(self) -> None:
        self.two_cards()
        store.state["messages"].append({"id": "previous", "thread": "T1", "state": "answered",
                                        "answer": "DONE: built\nLEFT: run the checks\nGOAL REACHED: no",
                                        "text": "check", "at": stamp(900), "answeredAt": stamp(800)})
        self.assertEqual(self.end_run_and_decide(by_orch=True), "review")
        self.assertEqual([c["command"] for c in self.t["pendingAsk"]["cards"]], [KEY, RELEASE])

    def test_a_status_question_after_the_card_is_displayed_preserves_both_steps(self) -> None:
        cards = self.two_cards()
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        grants.user_spoke(self.t, "How is it going?")
        self.t.update(options=[], needs="")
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertEqual(self.t["askedStep"]["cards"], cards)
        for card in cards:
            self.assertIn(card["command"], self.t["needs"])
            self.assertIn(card["rule"], self.t["needs"])

    def test_only_the_complete_question_can_be_approved(self) -> None:
        _, first = self.ask(RELEASE)
        _, second = self.ask("gh release create v2.0 --notes done")
        for rid in (first, second):
            self.assertEqual(self.gave_up(rid)[0], 200)
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertEqual(len(self.t["askedStep"]["cards"]), 2)
        for text in ("Yes, go ahead (11:00): run `" + RELEASE + "`", "Yes, go ahead (11:00): run",
                     "Yes, publish another release and push another branch"):
            self.assertEqual(grants.approve_held(self.t, text, "ORCH"), ([], []))
        self.assertNotIn("approved", self.t.get("goAheads", {}))
        self.assertEqual(grants.approve_held(self.t, self.t["options"][0]["text"], "ORCH"), (["publish"], []))

    def test_cloud_audit_checks_the_actual_command_against_the_approval(self) -> None:
        from board import engines

        self.time_out(RELEASE)
        self.end_run_and_decide()
        grants.approve_held(self.t, "Yes", "ORCH")
        check = engines.get(engines.CLOUD).check_step
        self.assertIsNone(check("T1", self.t, {}, RELEASE))
        self.assertIsNotNone(check("T1", self.t, {}, "gh release create v2.0 --notes other"))

    def test_long_commands_and_quoted_whitespace_are_distinct(self) -> None:
        prefix = 'gh release create v1.0 --notes "' + "x" * 440
        first, second = prefix + 'a  b"', prefix + 'a b"'
        self.time_out(first)
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertIn(first, self.t["needs"])
        self.assertEqual(grants.approve_held(self.t, "Yes", "ORCH"), (["publish"], []))
        self.assertEqual(grants.current(self.t, command=first).get("publish"), "user")
        for other in (first[:400], second, first.replace("a  b", "a\nb")):
            self.assertNotIn("publish", grants.current(self.t, command=other))

    def test_mixed_prose_does_not_widen_a_card_of_the_same_kind(self) -> None:
        self.time_out(RELEASE)
        self.t["pendingAsk"] = permissions.with_cards({"q": "Publish the change", "classes": ["publish"],
                                                        "at": stamp()}, self.t["pendingAsk"])
        self.assertEqual(self.end_run_and_decide(), "ask-user")
        self.assertEqual(grants.approve_held(self.t, "Yes", "ORCH"), (["publish"], []))
        self.assertNotIn("publish", grants.current(self.t, command=RELEASE + " extra"))

    def test_an_approval_quoting_another_step_approves_nothing(self) -> None:
        self.time_out(RELEASE)
        self.end_run_and_decide()
        asked = list(self.t["askedClasses"])
        with store.lock:
            stale = "Yes, go ahead (09:00): run `gh release create v0.9 --notes old`"
            self.assertEqual(grants.approve_held(self.t, stale, "ORCH"), ([], []))
        self.assertEqual(self.t["askedClasses"], asked, "the question stays asked")
        self.assertNotIn("approved", self.t.get("goAheads") or {})

    def test_an_approval_lets_through_the_held_command_only(self) -> None:
        self.time_out(RELEASE)
        self.end_run_and_decide()
        button = self.t["options"][0]["text"]
        with store.lock:
            self.assertEqual(grants.approve_held(self.t, button, "supervisor:desktop")[0], ["publish"])
        self.assertEqual(self.t["goAheads"]["approved"]["publish"]["commands"], [RELEASE])
        self.assertEqual(grants.current(self.t, command=RELEASE).get("publish"), "user")
        self.assertIsNone(grants.current(self.t, command="gh release create v2.0 --notes other").get("publish"))
        held_run = policy.command_verdict(RELEASE, str(TMP), grants.current(self.t, command=RELEASE), set())
        other = "gh release create v2.0 --notes other"
        other_run = policy.command_verdict(other, str(TMP), grants.current(self.t, command=other), set())
        self.assertEqual(held_run.action, "allow")
        self.assertEqual(other_run.action, "user")


if __name__ == "__main__":
    unittest.main()

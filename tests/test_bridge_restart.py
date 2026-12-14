"""A board restart is never an answer to a permission question (T465 part c, docs/plans/restarts-never-hurt.md).
Agent runs outlive the board: a question asked while it restarts, or one the board before the restart took and lost,
is asked again until the user can answer it. The bridge (perm_mcp.py) and the command hook (policy_hook.py) are
driven against a stand-in board on a spare port that goes down, says 503, forgets the question, says askAgain and
refuses once; the board's own routes are checked for those answers. No engine and no command is ever run.
Run:  python -I tests\\test_bridge_restart.py
"""
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-bridge-restart-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, permissions, policy, quiet, runs, steps, store, web

runs.start_run = lambda tid, msg: None   # no agent is ever started here
steps.decide_async = lambda rid: None    # nor the orchestrator's look at a step
policy.SECOND_LOOK = False               # a card is shown at once (the second look before it: test_second_look.py)
assert config.DATA == TMP, "tests must never touch the real data folder"
PROD = "az containerapp update -n invoice-processor -g rg --image registry.example/app:2"
PROOF = "the-bridge-s-secret"


def load(name, path, **env):
    """The program as a module, its settings read from env at import. The variables don't outlive the import: a
    BOARD_PORT left behind gives every board module imported later in this test process another port."""
    before = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return mod


class Script:
    """What the stand-in board says, one step after another: a list of replies per route ("down" closes the
    connection without a word); the last one stays."""

    def __init__(self, ask=(), answer=(), peek=()):
        self.lists = {"/api/perm/ask": list(ask), "/api/perm/answer": list(answer), "/api/perm/peek": list(peek)}
        self.seen = []
        self.lock = threading.Lock()

    def next(self, path):
        with self.lock:
            steps = self.lists[path]
            return steps.pop(0) if len(steps) > 1 else steps[0]


class FakeBoard(BaseHTTPRequestHandler):
    script: Script

    def reply(self, path, body=None):
        self.server.script.seen.append((path, body))
        step = self.server.script.next(path)
        if step == "down":
            self.close_connection = True
            self.connection.close()
            return
        if step == "partial":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"{")
            self.close_connection = True
            self.connection.close()
            return
        code, obj = step
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        self.reply(url.path, {k: v[0] for k, v in parse_qs(url.query).items()})

    def do_POST(self):
        self.reply(self.path, json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))

    def log_message(self, *a):
        pass


class Stand(unittest.TestCase):
    def board(self, script):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeBoard)
        srv.script = script
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]


OK = (200, {"ok": True})
WAIT = (200, {"answered": False})
YES = (200, {"answered": True, "allow": True})
GONE = (404, {"error": "unknown request", "unknown": True})
AGAIN = (200, {"answered": False, "askAgain": True})
BUSY = (503, {"restarting": True})
NOT_RUN = (403, {"error": "this question doesn't come from that thread's running agent"})
NO_ANSWER_WORDS = (200, {"answered": True, "allow": False, "message": "nobody answered"})


class TheBridgeWaitsOutARestart(Stand):
    def test_execution_folder_survives_the_bridge_and_its_restart_retry(self):
        s = Script(ask=["down", OK], answer=[YES])
        pm = self.bridge(s)
        cwd = str(TMP / "isolated-worktree")
        result = pm.ask({"tool_name": "Bash", "input": {"command": PROD}, "cwd": cwd}, wait=0.01, limit=30)
        self.assertEqual(result["behavior"], "allow")
        sent = self.asks(s)
        self.assertEqual([p["cwd"] for p in sent], [cwd, cwd])
        self.assertEqual(sent[0]["proof_sha256"], sent[1]["proof_sha256"])

    def test_truncated_ask_and_answer_responses_keep_the_same_question(self):
        s = Script(ask=["partial", OK], answer=["partial", YES])
        result = self.ask(self.bridge(s))
        self.assertEqual(result["behavior"], "allow")
        sent = self.asks(s)
        self.assertEqual(len(sent), 2)
        self.assertEqual((sent[0]["id"], sent[0]["proof_sha256"]), (sent[1]["id"], sent[1]["proof_sha256"]))

    def bridge(self, script):
        port = self.board(script)
        return load("perm_mcp_restart", HERE / "perm_mcp.py", BOARD_DIR=str(TMP), BOARD_THREAD="T1", BOARD_RUN="r1",
                    BOARD_PORT=str(port))

    def ask(self, pm, **kw):
        kw = {"wait": 0.01, "limit": 30, **kw}
        return pm.ask({"tool_name": "Bash", "input": {"command": PROD}}, **kw)

    def asks(self, script):
        return [b for p, b in script.seen if p == "/api/perm/ask"]

    def test_down_then_503_then_taken(self):
        s = Script(ask=["down", "down", BUSY, BUSY, OK], answer=[WAIT, YES])
        r = self.ask(self.bridge(s))
        self.assertEqual(r["behavior"], "allow")
        self.assertEqual(len(self.asks(s)), 5)

    def test_a_question_the_board_lost_is_sent_again_with_its_id_and_secret(self):
        s = Script(ask=[OK], answer=[WAIT, "down", BUSY, GONE, WAIT, YES])
        r = self.ask(self.bridge(s))
        self.assertEqual(r["behavior"], "allow")
        sent = self.asks(s)
        self.assertEqual(len(sent), 2)
        self.assertEqual((sent[0]["id"], sent[0]["proof_sha256"]), (sent[1]["id"], sent[1]["proof_sha256"]))
        proofs = {b["proof"] for p, b in s.seen if p == "/api/perm/answer"}
        self.assertEqual(len(proofs), 1)
        self.assertEqual(hashlib.sha256(proofs.pop().encode()).hexdigest(), sent[0]["proof_sha256"])

    def test_a_question_dropped_at_start_is_asked_again_not_refused(self):
        s = Script(ask=[OK], answer=[AGAIN, WAIT, YES])
        r = self.ask(self.bridge(s))
        self.assertEqual(r["behavior"], "allow")
        self.assertEqual(len(self.asks(s)), 2)

    def test_a_refusal_right_after_a_restart_is_asked_again(self):
        s = Script(ask=[NOT_RUN, NOT_RUN, OK], answer=[YES])
        self.assertEqual(self.ask(self.bridge(s))["behavior"], "allow")

    def test_a_refusal_that_stays_is_a_refusal(self):
        pm = self.bridge(Script(ask=[NOT_RUN]))
        r = self.ask(pm, grace=0.1)
        self.assertEqual(r, {"behavior": "deny", "message": pm.REFUSED})
        self.assertEqual(pm.REFUSE_GRACE, 90)

    def test_a_bad_request_is_refused_at_once(self):
        s = Script(ask=[(400, {"error": "not a permission question"})])
        pm = self.bridge(s)
        self.assertEqual(self.ask(pm)["message"], pm.REFUSED)
        self.assertEqual(len(self.asks(s)), 1)

    def test_the_whole_restart_in_one_go(self):
        s = Script(ask=["down", BUSY, NOT_RUN, OK, BUSY, OK],
                   answer=[WAIT, "down", BUSY, GONE, AGAIN, WAIT, YES])
        self.assertEqual(self.ask(self.bridge(s))["behavior"], "allow")

    def test_time_the_board_was_away_is_no_time_of_the_cards_wait(self):
        """The card's wait is 0.3 s here; the board is away far longer than that, then the user says yes."""
        s = Script(ask=[OK], answer=[WAIT] + ["down"] * 60 + [BUSY] * 20 + [YES])
        r = self.ask(self.bridge(s), wait=0.01, limit=0.3)
        self.assertEqual(r["behavior"], "allow")

    def test_a_board_away_for_good_leaves_the_step_unanswered(self):
        pm = self.bridge(Script(ask=[OK], answer=["down"]))
        r = self.ask(pm, down=0.2)
        self.assertEqual(r, {"behavior": "deny", "message": pm.NO_ANSWER})
        self.assertEqual(pm.DOWN_WAIT, 600)

    def test_giving_up_waits_a_restart_for_the_boards_last_word(self):
        """Past the card's wait the bridge tells the board; a board that restarts just then is waited for longer than
        the ordinary patience, and its own words are handed on."""
        class RestartWhenClosed(Script):
            def next(self, path):
                # Start the restart when the bridge closes the card, independent of HTTP latency and timer resolution.
                if path == "/api/perm/answer" and not self.seen[-1][1].get("give_up"):
                    return WAIT
                return super().next(path)

        s = RestartWhenClosed(ask=[OK], answer=[BUSY] * 30 + [NO_ANSWER_WORDS])
        pm = self.bridge(s)
        t0 = time.monotonic()
        r = self.ask(pm, limit=0.02, patience=0.05, restart_patience=10)
        self.assertEqual(r, {"behavior": "deny", "message": "nobody answered"})
        self.assertGreaterEqual(sum(bool(body.get("give_up")) for path, body in s.seen if path == "/api/perm/answer"), 31)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(pm.RESTART_PATIENCE, 60)


class TheHookWaitsOutARestart(Stand):
    def test_truncated_response_waits_for_the_boards_answer(self):
        s = Script(peek=["partial", (200, {"allow": True, "why": "a go-ahead"})])
        self.assertEqual(self.look(s), "a go-ahead")
        self.assertEqual(len(s.seen), 2)

    def setUp(self):
        self.hook = load("policy_hook_restart", HERE / "policy_hook.py")
        self.addCleanup(os.environ.pop, "BOARD_PEEK_RESTART_WAIT", None)

    def look(self, script):
        port = self.board(script)
        os.environ.update(BOARD_THREAD="T1", BOARD_RUN="r1", BOARD_PORT=str(port))
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("BOARD_THREAD", "BOARD_RUN", "BOARD_PORT")])
        return self.hook.board_approves({"tool_name": "Bash"}, PROD)

    def test_down_and_503_are_waited_for(self):
        s = Script(peek=["down", BUSY, BUSY, (200, {"allow": True, "why": "a go-ahead"})])
        self.assertEqual(self.look(s), "a go-ahead")
        self.assertEqual(len(s.seen), 4)

    def test_a_refusal_after_a_restart_is_asked_again_briefly(self):
        s = Script(peek=[BUSY, NOT_RUN, (200, {"allow": True, "why": "a go-ahead"})])
        self.assertEqual(self.look(s), "a go-ahead")

    def test_a_board_that_answers_costs_no_time(self):
        for step in [(200, {"allow": False}), NOT_RUN, (200, {"allow": True})]:
            s = Script(peek=[step])
            t0 = time.monotonic()
            self.look(s)
            self.assertLess(time.monotonic() - t0, 0.4)
            self.assertEqual(len(s.seen), 1)

    def test_a_board_away_for_good_is_given_up_on(self):
        os.environ["BOARD_PEEK_RESTART_WAIT"] = "1"
        s = Script(peek=[BUSY])
        t0 = time.monotonic()
        self.assertEqual(self.look(s), "")
        self.assertLess(time.monotonic() - t0, 3)
        # the restart wait fits in the hook's own deadline: past that it answers ask, and the bridge waits instead
        self.assertLess(self.hook.PEEK_RESTART_WAIT + self.hook.PEEK_WAIT, self.hook.DEADLINE)


class FakeGet(web.H):
    def __init__(self, path):
        self.path = path
        self.headers = {"Host": f"127.0.0.1:{config.PORT}"}
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


class FakePost(FakeGet):
    def __init__(self, path, body):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        self.out = None
        self.client_address = ("127.0.0.1", 0)

    def _agent(self):
        return "T1"                                  # the asking process is T1's running agent

    def _agent_refused(self, *a):
        pass


def get(path):
    r = FakeGet(path)
    r.do_GET()
    return r.out


def post(path, body):
    r = FakePost(path, body)
    r.do_POST()
    return r.out


class TheBoardSaysAskAgain(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off", "production_names": ["invoice processor"]}
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        store.state.update({"threads": {"T1": {"id": "T1", "title": "demo", "cwd": str(TMP), "driver": "board",
                                               "status": "working", "run": "running", "options": [], "needs": "",
                                               "runId": "r1", "allowed": [], "goal": "ship"}},
                            "messages": [], "permissions": []})
        quiet.RESTARTING.clear()
        self.addCleanup(quiet.RESTARTING.clear)

    def question(self, rid="0123456789ab"):
        return {"id": rid, "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": PROD},
                "proof_sha256": hashlib.sha256(PROOF.encode()).hexdigest()}

    def test_a_restarting_board_says_so(self):
        quiet.RESTARTING.set()
        self.assertEqual(post("/api/perm/ask", self.question()), (503, {"restarting": True}))
        self.assertEqual(post("/api/perm/peek", self.question()), (503, {"restarting": True}))
        self.assertEqual(store.state["permissions"], [])

    def test_an_unknown_question_is_404_and_a_wrong_secret_403(self):
        self.assertEqual(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}")[0], 404)
        self.assertTrue(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}")[1]["unknown"])
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        self.assertEqual(get("/api/perm/answer?id=0123456789ab&proof=wrong")[0], 403)
        self.assertEqual(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}"), (200, {"answered": False}))

    def test_a_question_sent_again_is_one_card(self):
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        self.assertEqual(len(store.state["permissions"]), 1)
        other = dict(self.question(), proof_sha256=hashlib.sha256(b"another").hexdigest())
        self.assertEqual(post("/api/perm/ask", other)[0], 400, "the same id under another secret is not taken")

    def test_execution_context_is_kept_but_never_turns_a_production_card_into_an_allow(self):
        q = dict(self.question(), cwd=str(TMP / "isolated-worktree"))
        self.assertEqual(post("/api/perm/ask", q), (200, {"ok": True}))
        self.assertEqual(store.state["permissions"][0]["cwd"], q["cwd"])
        self.assertEqual(store.state["permissions"][0]["state"], "waiting")
        self.assertEqual(post("/api/perm/ask", q), (200, {"ok": True}))
        for changed in [dict(q, cwd=str(TMP / "other")), dict(q, input={"command": "another command"})]:
            self.assertEqual(post("/api/perm/ask", changed)[0], 400)
        self.assertEqual(len(store.state["permissions"]), 1)

    def test_invalid_execution_metadata_is_ignored(self):
        for n, cwd in enumerate([{}, "", "bad\x00folder", "//host/share"]):
            q = dict(self.question(rid=f"{n + 1:012x}"), cwd=cwd)
            self.assertEqual(post("/api/perm/ask", q)[0], 200)
            self.assertNotIn("cwd", store.state["permissions"][-1])

    def test_a_question_dropped_at_start_is_asked_again_and_taken_anew(self):
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        store.state["permissions"][0]["state"] = "expired"          # what store.py does at start to a lost run's question
        self.assertEqual(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}"), (200, {"answered": False, "askAgain": True}))
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        self.assertEqual([p["state"] for p in store.state["permissions"]], ["waiting"])
        self.assertEqual(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}"), (200, {"answered": False}))

    def test_a_question_whose_run_ended_is_still_over(self):
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        with store.lock:
            permissions.run_ended("T1")
        ans = get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}")[1]
        self.assertEqual((ans["answered"], ans["allow"]), (True, False))

    def test_giving_up_while_restarting_waits_for_the_next_board(self):
        self.assertEqual(post("/api/perm/ask", self.question()), (200, {"ok": True}))
        quiet.RESTARTING.set()
        self.assertEqual(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}&give_up=time&waited=1500")[0], 503)
        self.assertEqual(store.state["permissions"][0]["state"], "waiting")
        self.assertEqual(get(f"/api/perm/answer?id=0123456789ab&proof={PROOF}")[1], {"answered": False})


if __name__ == "__main__":
    unittest.main()

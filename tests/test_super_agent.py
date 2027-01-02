"""Super (board/super_agent.py): the SUPER row runs like ORCH, hears no per-thread events, and checks in as a daemon.
Real store, real board.db, real HTTP through the board's own handler."""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-super-agent-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "fixtures"))
from continuity.stand_in import make_python_cli

# a stand-in Claude CLI: it keeps what it was started with (argv, system prompt, message) and answers one turn
FAKE = TMP / "fake_claude.py"
FAKE.write_text(
    "import json, pathlib, sys, time\n"
    "args = sys.argv[1:]\n"
    "prompt = ''\n"
    "if '--append-system-prompt-file' in args:\n"
    "    prompt = pathlib.Path(args[args.index('--append-system-prompt-file') + 1]).read_text(encoding='utf-8')\n"
    "message = json.loads(sys.stdin.readline())\n"
    "text = message['message']['content'][0]['text']\n"
    "log = pathlib.Path(__file__).with_suffix('.calls')\n"
    "log.open('a', encoding='utf-8').write(json.dumps({'argv': args, 'prompt': prompt, 'text': text}) + '\\n')\n"
    "print(json.dumps({'type': 'user', 'isReplay': True, 'uuid': message['uuid'], 'message': message['message']}), flush=True)\n"
    "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-super'}), flush=True)\n"
    "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'Nothing needs you.',"
    " 'session_id': 'sess-super', 'user_message_uuids': [message['uuid']]}), flush=True)\n",
    encoding="utf-8")
_CLAUDE_BEFORE = os.environ.get("BOARD_CLAUDE")
os.environ["BOARD_CLAUDE"] = make_python_cli(TMP / "bin", FAKE, name="claude")
CALLS = FAKE.with_suffix(".calls")
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, events, multi_orch, orch, prompts, store, super_agent, threads, web

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)
SUPER = config.SUPER_ID


def _super_msgs():
    return [m for m in store.state["messages"] if m.get("thread") == SUPER]


class SuperBase(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["messages"], store.state["threads"], store.state["permissions"] = [], {}, []
            store.state["orchestrators"] = {}
            store.state["orchEvents"] = {"pending": [], "sent": []}
            store.state["superAgent"] = {}
            store.procs.clear()
        threads.ensure_orch()
        super_agent.ensure_super()
        multi_orch.ensure_base()
        with store.lock:
            store.state["threads"]["T03"] = {
                "id": "T03", "title": "Prod deploy waiting", "status": "need", "run": "idle", "driver": "board",
                "needs": "Approve production deploy?", "options": [], "cwd": str(TMP)}

    def tearDown(self):
        with store.lock:
            store.procs.clear()

    def hold_super_busy(self):
        """Super mid-turn: what is sent now queues behind the running turn (as in production)."""
        with store.lock:
            store.procs[SUPER] = object()


class SuperIsOrchsTwin(SuperBase):
    def test_super_row_is_built_like_orchs(self):
        with store.lock:
            o, s = dict(store.state["threads"]["ORCH"]), dict(store.state["threads"][SUPER])
        for key in ("engine", "driver", "cwd", "where", "steering", "mode", "cloud", "orchListed"):
            self.assertEqual(o.get(key), s.get(key), key)
        self.assertEqual(s["title"], "Super")
        self.assertFalse(super_agent.ensure_super(), "made once")

    def test_super_gets_its_own_task_and_orchs_whole_toolkit(self):
        with store.lock:
            s = dict(store.state["threads"][SUPER])
        text = prompts.prompt_for(SUPER, s)
        orch_text = prompts.prompt_for("ORCH", store.state["threads"]["ORCH"])
        self.assertTrue(text.startswith("You are SUPER"), text[:80])
        self.assertIn("TOOLKIT", text)
        self.assertIn(orch_text, text, "the same tools, API and authority as ORCH, word for word")
        self.assertIn(f"http://127.0.0.1:{config.PORT}/api/threads", text)
        self.assertNotIn("{port}", text)

    def test_super_shares_orchs_run_rules(self):
        from board import agents, local_worktree, reviewgate, runs
        with store.lock:
            s = store.state["threads"][SUPER]
            self.assertFalse(runs.counts_locally(SUPER, s), "no local work slot, like ORCH")
            self.assertEqual(agents.default_effort(SUPER, s), agents.default_effort("ORCH", s))
            self.assertEqual(reviewgate.gate(SUPER, s), {}, "never reviewed")
        self.assertTrue(local_worktree.prepare(SUPER, dict(s), {"id": "m"}), "no worktree for Super")


class SuperHearsNoThreadEvents(SuperBase):
    def test_thread_events_reach_orch_never_super(self):
        for n in range(30):
            self.assertTrue(events.record_event("T03", "ask-user", f"asks {n}", "info"))
        self.assertFalse(events.record_event(SUPER, "complete", "super finished"), "Super's turns feed nobody")
        pending = store.state["orchEvents"]["pending"]
        self.assertEqual({e["thread"] for e in pending}, {"T03"})
        with store.lock:
            for e in pending:
                e["at"] = 0                       # all due now
        sent = orch.flush_events(now_s=time.time() + 3600)
        self.assertTrue(sent)
        self.assertEqual(_super_msgs(), [], "ORCH's event stream never lands in Super's chat")
        self.assertTrue(any(m["thread"] == "ORCH" and m.get("orch_kind") == "events" for m in store.state["messages"]))
        self.assertNotIn(SUPER, orch.board_view(), "ORCH's board view leaves Super's row out")


class SuperDaemon(SuperBase):
    def test_check_in_waits_for_the_interval_and_never_interrupts_a_turn(self):
        t0 = 1_000_000.0
        self.assertEqual(super_agent.tick(now_s=t0)["reason"], "not due", "the first check-in comes one interval later")
        self.assertEqual(super_agent.tick(now_s=t0 + 5)["reason"], "not due")
        self.hold_super_busy()
        due = t0 + super_agent.heartbeat_s() + 1
        self.assertEqual(super_agent.tick(now_s=due), {"sent": False, "reason": "busy"})
        self.assertEqual(super_agent.tick(now_s=due, force=True), {"sent": False, "reason": "busy"},
                         "not even a forced tick interrupts Super")
        self.assertEqual(_super_msgs(), [])

    def test_escalations_batch_into_one_check_in_and_an_unchanged_board_sends_nothing(self):
        t0 = 2_000_000.0
        super_agent.tick(now_s=t0)
        self.assertTrue(super_agent.record_escalation("T03", "Prod deploy", "approve the production deploy", "blocked", "fp1"))
        self.assertFalse(super_agent.record_escalation("T03", "Prod deploy", "approve the production deploy", "blocked", "fp1"))
        self.assertTrue(super_agent.ingest_orchestrator_message("ORCH", "deploy blocked", severity="critical")["escalated"])
        self.assertFalse(super_agent.ingest_orchestrator_message("ORCH", "batch 2 of 4 green")["escalated"])
        self.assertEqual(super_agent.get_feed()["pending"], 2)
        with store.lock:
            store.state["threads"][SUPER]["engine"] = "claude"        # the stand-in CLI above, through runs.start_run
        due = t0 + super_agent.heartbeat_s() + 1
        res = super_agent.tick(now_s=due)
        self.assertTrue(res["sent"], res)
        self.assertEqual(res["escalations"], 2)
        (msg,) = _super_msgs()
        self.assertEqual(msg["orch_kind"], super_agent.CHECKIN_KIND)
        self.assertIn("Daemon check-in", msg["text"])
        self.assertIn("approve the production deploy", msg["text"])
        self.assertIn("deploy blocked", msg["text"])
        self.assertNotIn("batch 2 of 4 green", msg["text"], "routine reports never reach Super")
        self.assertEqual(super_agent.get_feed()["pending"], 0)
        deadline = time.time() + 30
        while time.time() < deadline and super_agent._busy_locked():
            time.sleep(0.05)
        self.assertEqual(msg["state"], "answered", msg)
        self.assertEqual(msg["answer"].strip(), "Nothing needs you.")
        import json
        call = json.loads(CALLS.read_text(encoding="utf-8").splitlines()[-1])
        argv = " ".join(call["argv"])
        self.assertIn('"BOARD_THREAD": "SUPER"', argv, "the same runner, MCP server and hooks as ORCH, for SUPER")
        self.assertIn("--permission-prompt-tool mcp__board__approve", argv)
        self.assertIn("You are SUPER, the owner's own chat", call["prompt"])
        self.assertIn("Daemon check-in", call["text"])
        again = super_agent.tick(now_s=due + super_agent.heartbeat_s() + 1)
        self.assertEqual(again["reason"], "unchanged")
        self.assertEqual(len(_super_msgs()), 1)

    def test_heartbeat_setting_is_bounded(self):
        self.assertGreaterEqual(super_agent.heartbeat_s(), super_agent.MIN_HEARTBEAT_S)


class SuperChatOverHttp(SuperBase):
    def test_the_owner_writes_to_super_like_any_thread_and_reads_the_chat(self):
        self.hold_super_busy()
        code, out = _post("/api/super/chat", {"text": "how is the fleet?"})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["ok"])
        code, out2 = _post("/api/send", {"thread": SUPER, "text": "and the quotas?", "via": "typed"})
        self.assertEqual(code, 200, out2)
        msgs = _super_msgs()
        self.assertEqual([m["text"] for m in msgs], ["how is the fleet?", "and the quotas?"])
        self.assertEqual({m["state"] for m in msgs}, {"queued"}, "queued behind the running turn, in order")
        self.assertEqual(msgs[1]["principal"], "user")
        with store.lock:
            msgs[0].update(state="answered", answer="3 working, none stuck.", answeredAt=store.now())
        code, chat, _ = _post.request("/api/super/chat?limit=60")
        self.assertEqual(code, 200)
        self.assertEqual([(t["role"], t["text"]) for t in chat["messages"]],
                         [("user", "how is the fleet?"), ("super", "3 working, none stuck."), ("user", "and the quotas?")])
        self.assertTrue(chat["busy"])
        self.assertEqual(chat["thread"], SUPER)

    def test_words_that_close_a_thread_do_not_close_super(self):
        self.hold_super_busy()
        code, _ = _post("/api/send", {"thread": SUPER, "text": "close this", "via": "typed"})
        self.assertEqual(code, 200)
        self.assertNotEqual(store.state["threads"][SUPER]["status"], "done")

    def test_removed_routes_and_agent_guards(self):
        for gone in ("/api/super/mode", "/api/super/chat/fork", "/api/super/orchestrators/spawn",
                     "/api/supervisor/handover/check"):
            code, _ = _post(gone, {})
            self.assertEqual(code, 404, gone)
        code, _ = _post("/api/super/tick", {}, agent="T03", cookie=False)
        self.assertEqual(code, 403)
        code, _ = _post("/api/super/inbox", {"message": "let me talk to Super"}, agent="T03", cookie=False)
        self.assertEqual(code, 403)
        code, out = _post("/api/super/inbox", {"message": "batch green", "kind": "progress"}, agent="ORCH", cookie=False)
        self.assertEqual(code, 200, out)
        self.assertFalse(out["escalated"])
        with self.assertRaises(PermissionError):
            super_agent.ingest_orchestrator_message("T03", "direct")

    def test_escalations_persist_in_board_db(self):
        self.assertTrue(super_agent.record_escalation("T03", "Prod deploy", "approve it", "blocked", "fp-db"))
        store.save_and_push()
        reloaded = store.board_store().read_state()
        self.assertEqual([i["kind"] for i in reloaded["superAgent"]["feed"]], ["escalation"])


def tearDownModule():
    """The stand-in CLI is this module's only: later test files in the same process find the environment as it was."""
    if _CLAUDE_BEFORE is None:
        os.environ.pop("BOARD_CLAUDE", None)
    else:
        os.environ["BOARD_CLAUDE"] = _CLAUDE_BEFORE


if __name__ == "__main__":
    unittest.main()

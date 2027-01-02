"""Conversation history and the links from a thread to the orchestrator conversation that made it: durable turns (base
ORCH, scoped orchestrators, threads), origin capture on /api/threads/new, the one-line prompt note, and the read-only
GET /api/context/conversation route over real HTTP (page, signed relay, agents), with the relay CLI."""
import copy
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-conv-links-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, conv_links, multi_orch, prompts, relay, runs, store, web
from board.db import SqliteBoardStore

assert config.DATA == TMP / "data", "tests must never touch the real data folder"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)
SECRET = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1"
BODY_TEXT = "PLAN: rewrite the billing service, then the invoices page"


def get(path, **kw):
    return _post.request(path, **kw)[:2]


class ConversationLinks(unittest.TestCase):
    def setUp(self):
        self.started = []
        for mod, name, fn in ((store, "save_and_push", lambda *a, **k: None),
                              (runs, "start_run", lambda tid, msg: self.started.append(tid))):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fn)
        with store.lock:
            store.state.clear()
            store.state.update({"threads": {}, "messages": [], "permissions": [], "orchestrators": {}})
            store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "goal": "g", "status": "working",
                                              "run": "running", "cwd": str(TMP), "driver": "board", "ccid": "orch-session-1",
                                              "oldCcids": ["orch-session-0"], "uuid": "3f2b8c1e-5d4a-4b7e-9a6c-1d2e3f405162"}
            store.state["messages"] += [
                {"id": "orchmsg00", "thread": "ORCH", "at": "2026-12-01T10:00:00Z", "state": "answered", "principal": "user",
                 "text": "earlier question", "answer": f"an answer with {SECRET} inside", "answeredAt": "2026-12-01T10:01:00Z"},
                {"id": "orchmsg01", "thread": "ORCH", "at": "2026-12-01T11:00:00Z", "state": "running", "principal": "user",
                 "text": BODY_TEXT, "live": "SCRATCH-BUFFER"}]
        multi_orch.ensure_base()

    def new(self, title="child", **kw):
        code, out = _post("/api/threads/new", {"title": title, "cwd": str(TMP), "first_message": f"do {title}",
                                               **kw.pop("body", {})}, **kw)
        self.assertEqual(200, code, out)
        return out

    # persistence ---------------------------------------------------------------------------------------------
    def test_every_conversation_persists_in_board_db_and_survives_a_reload(self):
        spawned = multi_orch.spawn_scoped(["ORCH-free"], require_existing=False, summary="scoped batch")
        oid = spawned["orch_id"]
        conv_links.record_orch_turn(oid, "scoped question", "scoped answer")
        with store.lock:
            store.state["threads"]["T01"] = {"id": "T01", "title": "work", "status": "working", "run": "idle"}
            store.state["messages"].append({"id": "t01msg", "thread": "T01", "at": "2026-12-02T10:00:00Z",
                                            "state": "answered", "text": "thread question", "answer": "thread answer"})
            snapshot = copy.deepcopy(store.state)
        db = SqliteBoardStore(TMP / "reload" / "board.db")
        db.write_state(snapshot)
        again = SqliteBoardStore(db.path).read_state()
        by_thread = {}
        for m in again["messages"]:
            by_thread.setdefault(m["thread"], []).append(m["id"])
        self.assertIn("orchmsg01", by_thread["ORCH"])
        self.assertIn("t01msg", by_thread["T01"])
        self.assertTrue(any(m["text"] == "scoped question" and m["answer"] == "scoped answer"
                            for m in again["messages"] if m["thread"] == oid))
        rows = sqlite3.connect(db.path).execute(      # rows are keyed by a uuid; the message's own id is in its body
            "select count(*) from messages where json_extract(body_json, '$.id') in ('orchmsg01', 't01msg')").fetchone()
        self.assertEqual(2, rows[0])
        scoped = sqlite3.connect(db.path).execute(
            "select count(*) from messages where json_extract(body_json, '$.thread') = ?", (oid,)).fetchone()[0]
        self.assertEqual(2, scoped)                  # the spawn note and the turn above

    def test_unknown_orchestrator_has_no_turns(self):
        with self.assertRaises(ValueError):
            conv_links.record_orch_turn("orch_missing", "x")

    # origin capture ------------------------------------------------------------------------------------------
    def test_a_thread_the_orchestrator_makes_records_its_conversation_and_turn(self):
        out = self.new(cookie=False, agent="ORCH")
        self.assertEqual("orch-session-1", out["parent_orch_conversation_id"])
        self.assertEqual("orchmsg01", out["parent_orch_turn_id"])
        t = store.state["threads"][out["thread"]]
        self.assertEqual(("orch-session-1", "orchmsg01"), (t["parent_orch_conversation_id"], t["parent_orch_turn_id"]))

    def test_orchestrator_without_a_session_falls_back_to_uuid_then_its_name(self):
        store.state["threads"]["ORCH"].pop("ccid")
        self.assertEqual("3f2b8c1e-5d4a-4b7e-9a6c-1d2e3f405162",
                         conv_links.capture_parent_origin("ORCH", {})["parent_orch_conversation_id"])
        store.state["threads"]["ORCH"].pop("uuid")
        self.assertEqual("ORCH", conv_links.capture_parent_origin("ORCH", {})["parent_orch_conversation_id"])

    def test_explicit_ids_win_and_are_validated_and_the_page_gets_none_by_itself(self):
        out = self.new(body={"parent_orch_conversation_id": "orch_abc123", "parent_orch_turn_id": "turnX"})
        self.assertEqual("orch_abc123", out["parent_orch_conversation_id"])
        self.assertEqual({}, conv_links.capture_parent_origin("T05", {}))
        self.assertEqual({}, conv_links.capture_parent_origin("", {}))
        for bad in ("has space", "x" * 129, "semi;colon", 5):
            with self.assertRaises(ValueError):
                conv_links.capture_parent_origin("ORCH", {"parent_orch_conversation_id": bad})
        with self.assertRaises(ValueError):
            conv_links.capture_parent_origin("ORCH", {"parent_orch_turn_id": "t1"})
        code, out = _post("/api/threads/new", {"title": "x", "cwd": str(TMP), "first_message": "do x",
                                               "parent_orch_conversation_id": "bad id"})
        self.assertEqual(400, code, out)

    # prompt --------------------------------------------------------------------------------------------------
    def test_prompt_has_one_pointer_line_and_never_the_conversation(self):
        out = self.new(cookie=False, agent="ORCH")
        tid = out["thread"]
        t = store.state["threads"][tid]
        note = conv_links.prompt_note(tid, t)
        self.assertEqual(1, len(note.splitlines()))
        for part in ("parent_orch_conversation_id=orch-session-1", "parent_orch_turn_id=orchmsg01", "not preloaded",
                     f"http://127.0.0.1:{config.PORT}/api/context/conversation/orch-session-1?turn=orchmsg01",
                     "python -I scripts/relay.py context-conversation orch-session-1 --turn orchmsg01"):
            self.assertIn(part, note)
        full = prompts.prompt_for(tid, t)
        self.assertIn(note, full)
        bare = prompts.prompt_for(tid, {k: v for k, v in t.items() if k not in conv_links.ORIGIN_FIELDS})
        self.assertEqual(bare + "\n\n" + note, full)          # the note is all the link adds
        for text in ("earlier question", "an answer with"):
            self.assertNotIn(text, full)
        self.assertEqual("", conv_links.prompt_note("ORCH", t))
        self.assertEqual("", conv_links.prompt_note("T09", {"id": "T09"}))

    # fetch ---------------------------------------------------------------------------------------------------
    def add_many(self, n=30):
        with store.lock:
            for i in range(n):
                store.state["messages"].append({"id": f"bulk{i:02d}", "thread": "ORCH", "at": f"2026-12-03T10:{i:02d}:00Z",
                                                "state": "answered", "principal": "user", "text": f"q{i}", "answer": f"a{i}"})

    def test_fetch_by_every_kind_of_id_scrubbed_and_without_live_buffers(self):
        for ident in ("ORCH", "orch-session-1", "orch-session-0", "3f2b8c1e-5d4a-4b7e-9a6c-1d2e3f405162"):
            code, got = get(f"/api/context/conversation/{ident}")
            self.assertEqual(200, code, (ident, got))
            self.assertEqual("ORCH", got["thread_id"])
            self.assertEqual({"orchmsg00", "orchmsg01"}, {m["id"] for m in got["messages"]})
            raw = json.dumps(got)
            self.assertNotIn(SECRET, raw)
            self.assertIn("<secret>", raw)
            self.assertNotIn("SCRATCH-BUFFER", raw)
            self.assertEqual(set(got["messages"][0]), {"id", "at", "answeredAt", "principal", "state", "text", "summary", "answer"})
            self.assertEqual({"conversation_id", "thread_id", "turn_id", "total", "returned", "truncated", "messages", "next"}, set(got))

    def test_fetch_a_scoped_orchestrator_and_unknown_ids(self):
        oid = multi_orch.spawn_scoped(["X1"], require_existing=False, summary="batch one")["orch_id"]
        conv_links.record_orch_turn(oid, "scoped question", "scoped answer")
        code, got = get(f"/api/context/conversation/{oid}")
        self.assertEqual(200, code, got)
        self.assertIn("scoped answer", [m["answer"] for m in got["messages"]])
        self.assertEqual(404, get("/api/context/conversation/nothing-here")[0])
        self.assertEqual(400, get("/api/context/conversation/ORCH?limit=abc")[0])
        self.assertEqual(400, get("/api/context/conversation/ORCH?before=garbage")[0])
        self.assertEqual(404, get("/api/context/conversation/ORCH?turn=nope")[0])

    def test_pagination_limit_before_and_turn_window(self):
        self.add_many(30)
        code, first = get("/api/context/conversation/ORCH?limit=10")
        self.assertEqual((200, 10, True, 32), (code, first["returned"], first["truncated"], first["total"]))
        self.assertEqual("bulk29", first["messages"][0]["id"])
        seen = [m["id"] for m in first["messages"]]
        page = first
        while page["next"]:
            code, page = get("/api/context/conversation/ORCH?limit=10&before=" + page["next"])
            self.assertEqual(200, code)
            seen += [m["id"] for m in page["messages"]]
        self.assertEqual(32, len(seen))
        self.assertEqual(32, len(set(seen)))
        self.assertEqual(1, get("/api/context/conversation/ORCH?limit=0")[1]["returned"])
        code, win = get("/api/context/conversation?id=ORCH&turn=bulk10&limit=6")
        self.assertEqual(200, code, win)
        ids = [m["id"] for m in win["messages"]]
        self.assertIn("bulk10", ids)
        self.assertEqual(6, len(ids))
        self.assertEqual("bulk10", win["turn_id"])

    # who may read --------------------------------------------------------------------------------------------
    def test_agents_read_and_other_routes_stay_closed_to_them(self):
        store.state["threads"]["T05"] = {"id": "T05", "title": "w", "status": "working", "run": "running",
                                         "parent_orch_conversation_id": "orch-session-1"}
        code, got = _post.request("/api/context/conversation/ORCH", agent="T05")[:2]
        self.assertEqual(200, code, got)
        self.assertEqual("ORCH", got["thread_id"])
        self.assertEqual(403, _post.request("/api/state", agent="T05", cookie=True)[0])
        self.assertEqual(401, _post.request("/api/context/conversation/ORCH", cookie=False)[0])

    def test_an_agent_never_reads_another_threads_conversation(self):
        store.state["threads"]["T05"] = {"id": "T05", "title": "w", "status": "working", "run": "running",
                                         "parent_orch_conversation_id": "orch-session-1"}
        store.state["threads"]["T09"] = {"id": "T09", "title": "private", "status": "working", "run": "running",
                                         "ccid": "t09-session"}
        store.state["threads"]["T11"] = {"id": "T11", "title": "unlinked", "status": "working", "run": "running"}
        store.state["messages"].append({"id": "t09msg", "thread": "T09", "at": "2026-12-02T10:00:00Z",
                                        "state": "answered", "principal": "user", "text": "user private plan"})
        for ident in ("T09", "t09-session"):
            for cookie in (False, True):
                with self.subTest(ident=ident, cookie=cookie):
                    code, got = _post.request(f"/api/context/conversation/{ident}", agent="T05", cookie=cookie)[:2]
                    self.assertEqual(403, code, got)
                    self.assertNotIn("private plan", json.dumps(got))
        self.assertEqual(403, _post.request("/api/context/conversation/ORCH", agent="T11")[0],
                         "a thread no orchestrator conversation made reads none")
        self.assertEqual(200, _post.request("/api/context/conversation/T05", agent="T05")[0], "its own thread")
        self.assertEqual(200, _post.request("/api/context/conversation/T09", agent="ORCH")[0], "ORCH reads what it routes")
        code, got = get("/api/context/conversation/T09")                    # the page
        self.assertEqual(200, code, got)
        self.assertIn("user private plan", json.dumps(got))

    def test_signed_relay_reads_and_a_bad_signature_is_refused(self):
        path = "/api/context/conversation/ORCH?limit=5"
        good = relay.sign(relay.driver_key("test-via"), "test-via", "GET", path, b"")
        code, got = _post.request(path, cookie=False, headers={relay.HEADER: good})[:2]
        self.assertEqual(200, code, got)
        self.assertEqual(code, 200)
        other = relay.sign(relay.driver_key("test-via"), "test-via", "GET", "/api/context/conversation/T1", b"")
        self.assertEqual(403, _post.request(path, cookie=False, headers={relay.HEADER: other})[0])

    def test_relay_cli_reads_a_conversation(self):
        relay.key()
        cmd = [sys.executable, "-I", str(HERE / "scripts" / "relay.py"), "--via", "test-cli", "--port", str(_post.port),
               "--data", str(config.DATA), "context-conversation", "ORCH", "--turn", "orchmsg01", "--limit", "5"]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, done.returncode, done.stderr)
        got = json.loads(done.stdout)
        self.assertEqual("orchmsg01", got["turn_id"])
        self.assertIn("orchmsg01", [m["id"] for m in got["messages"]])
        bad = subprocess.run([*cmd[:-5], "bad id"], capture_output=True, text=True, timeout=60)
        self.assertEqual(2, bad.returncode)


if __name__ == "__main__":
    unittest.main()

"""Renaming a thread: the route (the user's page and the orchestrator may, other agents may not) and the row's
right-click menu that calls it.
Run:  python -I tests\\test_thread_rename.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-rename-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import test_index_ui as ui
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, peers, policy, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=True, origin=None, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": origin or f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who             # whose run asks: "" no agent, "ORCH", a thread id, None when the system can't say

    def _json(self, code, obj):
        self.out = (code, obj)


def call(body, **kw):
    r = FakeRequest("/api/threads/rename", body, **kw)
    r.do_POST()
    return r.out


class Rename(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        for tid, title in (("ORCH", "orchestrator"), ("T94", "amp task 1: send"), ("T95", "amp task 2: read")):
            store.state["threads"][tid] = {"id": tid, "title": title, "goal": "g", "status": "working", "run": "idle"}
        self.pushed = 0
        saved = store.save_and_push
        self.addCleanup(setattr, store, "save_and_push", saved)
        store.save_and_push = lambda *a, **k: setattr(self, "pushed", self.pushed + 1)

    def title(self, tid="T94"):
        return store.state["threads"][tid]["title"]

    def test_the_user_renames_and_only_the_title_changes(self):
        before = dict(store.state["threads"]["T94"])
        self.assertEqual(call({"thread": "T94", "title": "  messaging   task 1:\n send "}), (200, {"ok": True}))
        after = store.state["threads"]["T94"]
        self.assertEqual(after["title"], "messaging task 1: send")
        self.assertEqual({k: v for k, v in after.items() if k != "title"}, {k: v for k, v in before.items() if k != "title"})
        self.assertEqual(self.pushed, 1)

    def test_the_orchestrator_may_rename(self):
        self.assertEqual(call({"thread": "T95", "title": "messaging task 2: read"}, cookie=False, agent="ORCH"),
                         (200, {"ok": True}))
        self.assertEqual(self.title("T95"), "messaging task 2: read")

    def test_a_caller_the_board_cant_name_may_not_rename(self):
        # one guard for every route of the user and the orchestrator: a process no agent run started ("") and one the
        # system can't look up (None) are not the orchestrator (finding H7 of the architecture review)
        for who in ("", None):
            with self.subTest(who=who):
                code, out = call({"thread": "T94", "title": f"x {who}"}, cookie=False, agent=who)
                self.assertEqual(code, 403)
                self.assertIn("orchestrator", out["error"])
                self.assertEqual(self.title(), "amp task 1: send")

    def test_other_agents_may_not(self):
        for who in ("T95", "T94", peers.UNKNOWN):
            with self.subTest(who=who):
                code, out = call({"thread": "T94", "title": "mine now"}, cookie=False, agent=who)
                self.assertEqual(code, 403)
                self.assertIn("orchestrator", out["error"])
                self.assertEqual(self.title(), "amp task 1: send")
        # an agent holding the page's cookie counts as an agent all the same
        self.assertEqual(call({"thread": "T94", "title": "mine now"}, agent="T95")[0], 403)
        self.assertEqual(self.pushed, 0)

    def test_unknown_thread(self):
        for tid in ("T999", "", "ORCH"):
            with self.subTest(tid=tid):
                self.assertEqual(call({"thread": tid, "title": "x"}), (400, {"error": "unknown thread"}))
        self.assertEqual(self.title("ORCH"), "orchestrator")

    def test_empty_or_too_long_title(self):
        for title in ("", "   \n\t ", None):
            with self.subTest(title=title):
                self.assertEqual(call({"thread": "T94", "title": title})[0], 400)
        self.assertEqual(call({"thread": "T94", "title": "x" * (web.TITLE_MAX + 1)})[0], 400)
        self.assertEqual(self.title(), "amp task 1: send")
        self.assertEqual(call({"thread": "T94", "title": "x" * web.TITLE_MAX})[0], 200)

    def test_another_origin_is_refused_before_anything(self):
        code, _ = call({"thread": "T94", "title": "x"}, origin="http://evil.example")
        self.assertEqual(code, 403)
        self.assertEqual(self.title(), "amp task 1: send")

    def test_the_route_is_open_to_agents_and_their_curl_passes_the_policy(self):
        self.assertIn("/api/threads/rename", web.AGENT_PATHS)
        self.assertFalse(web.needs_user("/api/threads/rename", {}))
        cmd = (f'curl -s -X POST http://127.0.0.1:{config.PORT}/api/threads/rename -H "Origin: http://127.0.0.1:'
               f'{config.PORT}" -H "Content-Type: application/json" -d "{{\\"thread\\":\\"T94\\",\\"title\\":\\"x\\"}}"')
        old = os.environ.get("BOARD_PORT")
        self.addCleanup(lambda: os.environ.pop("BOARD_PORT") if old is None else os.environ.update(BOARD_PORT=old))
        os.environ["BOARD_PORT"] = str(config.PORT)
        self.assertEqual(policy.board_own(cmd), [])
        self.assertTrue(policy.board_own(cmd.replace("threads/rename", "threads/renamex")))


class Menu(unittest.TestCase):
    def test_a_thread_row_right_click_offers_rename(self):
        html, request, suppressed = ui.page_run("""
          const e={preventDefault:noop,clientX:5,clientY:10};
          S.threads.ORCH={id:"ORCH"}; rowMenu(e,"ORCH"); const suppressed=!ctx;
          let request; globalThis.prompt=()=>"  New   title ";
          post=async(path,body)=>{request=[path,body]};
          rowMenu(e,t.id); const html=ctx.innerHTML;
          await ctx.querySelector("[data-rename]").onclick();
          console.log(JSON.stringify([html,request,suppressed]));
        """)
        self.assertTrue(suppressed)
        self.assertIn(">rename<", html)
        self.assertEqual(request, ["/api/threads/rename", {"thread": "T1", "title": "New title"}])

    def test_the_orchestrator_is_told_how_to_rename(self):
        self.assertIn("/api/threads/rename", ORCH_PROMPT)
        self.assertIn("use only the POST calls shown here", ORCH_PROMPT)


if __name__ == "__main__":
    unittest.main()

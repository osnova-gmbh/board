"""Which agent runs a thread, chosen per thread: POST /api/threads/new with "engine" (claude | codex | pi) and its
model, the board's default when none is given, refusals for unknown or missing engines, the user's "run on …" for an
idle thread, and the page's new-thread form. No agent is ever started.
Run:  python -I tests\\test_engine_per_thread.py
"""
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import ClassVar, Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-per-thread-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, runs, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(HERE / "tests"))
from test_index_ui import NODE, PAGE, func, const, HTML       # the page's real code, run in node


class FakeRequest(web.H):
    def __init__(self, path, body, user=True):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if user:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, user=True):
    r = FakeRequest(path, body, user)
    r.do_POST()
    return r.out


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []
        self.missing = {}                      # engine -> why it isn't on this PC
        self.default = "claude"
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(msg)),
                                (agents, "engine_missing", lambda e: self.missing.get(e, "")),
                                (agents, "threads_engine", lambda: self.default),
                                (config, "setting", lambda name, default=None: {"codex_model": "gpt-x"}.get(name, default))):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)

    def body(self, **kw):
        return {"title": "fix the parser", "goal": "parser tests pass", "cwd": str(TMP), "first_message": "Fix it.", **kw}

    def thread(self, out):
        self.assertEqual(out[0], 200, out)
        return store.state["threads"][out[1]["thread"]]


class NewThreadEngine(Base):
    def test_no_engine_is_the_boards_default(self):
        for default, model in (("claude", ""), ("codex", "gpt-x"), ("pi", "")):
            self.default = default
            t = self.thread(post("/api/threads/new", self.body(), user=False))
            self.assertEqual((t["engine"], t["model"]), (default, model))

    def test_each_valid_engine_is_taken(self):
        for engine in agents.ENGINES:
            t = self.thread(post("/api/threads/new", self.body(engine=engine)))
            self.assertEqual(t["engine"], engine)
        self.assertEqual(len(self.started), 3, "every new thread starts at once")

    def test_the_orchestrator_may_choose_too(self):
        t = self.thread(post("/api/threads/new", self.body(engine="pi", pi_model="openrouter/x/y-1"), user=False))
        self.assertEqual((t["engine"], t["model"]), ("pi", "openrouter/x/y-1"))
        self.assertEqual(config.pi_model(t), "openrouter/x/y-1")

    def test_a_model_for_codex_and_pi(self):
        t = self.thread(post("/api/threads/new", self.body(engine="codex", model="gpt-5.5")))
        self.assertEqual((t["engine"], t["model"]), ("codex", "gpt-5.5"))
        t = self.thread(post("/api/threads/new", self.body(engine="PI ", model="openrouter/deepseek/v4")))
        self.assertEqual((t["engine"], t["model"]), ("pi", "openrouter/deepseek/v4"))

    def test_invalid_engine_is_refused_clearly(self):
        for bad in ("gpt", "claude-code", 3, ["pi"]):
            code, out = post("/api/threads/new", self.body(engine=bad))
            self.assertEqual(code, 400, bad)
            self.assertIn("engine must be one of claude, codex, pi", out["error"])
        self.assertEqual(store.state["threads"], {})
        self.assertEqual(self.started, [])

    def test_bad_models_are_refused(self):
        for kw in ({"engine": "claude", "model": "opus"}, {"engine": "codex", "pi_model": "a/b"},
                   {"engine": "pi", "model": "a b; rm -rf"}, {"engine": "pi", "model": "x" * 200}):
            code, out = post("/api/threads/new", self.body(**kw))
            self.assertEqual(code, 400, kw)
            self.assertTrue(out["error"], kw)
        self.assertEqual(store.state["threads"], {})

    def test_an_engine_not_on_this_pc_is_refused(self):
        self.missing["pi"] = "pi was not found on this PC"
        code, out = post("/api/threads/new", self.body(engine="pi"))
        self.assertEqual(code, 400)
        self.assertEqual(out["error"], "the pi engine isn't available on this PC: pi was not found on this PC")
        self.assertEqual(store.state["threads"], {})
        self.thread(post("/api/threads/new", self.body(engine="claude")))       # the others still work

    def test_the_default_is_taken_as_before_but_choosing_it_is_checked(self):
        # no engine: as before the board made threads (a missing program is reported when the run starts)
        self.default, self.missing["codex"] = "codex", "codex was not found on this PC"
        self.assertEqual(self.thread(post("/api/threads/new", self.body()))["engine"], "codex")
        code, out = post("/api/threads/new", self.body(engine="codex"))
        self.assertEqual(code, 400)
        self.assertIn("codex engine isn't available", out["error"])

    def test_probes_keep_their_own_engine(self):
        tid = threads.new_thread("probe: x", "q", str(TMP), "look", kind="probe", **config.PROBE_ENGINE)
        self.assertEqual(store.state["threads"][tid]["engine"], "claude")


class EngineAvailability(unittest.TestCase):
    def test_missing_programs_are_named(self):
        saved = (config.pi_command, config.CLAUDE)
        self.addCleanup(lambda: (setattr(config, "pi_command", saved[0]), setattr(config, "CLAUDE", saved[1])))
        config.pi_command = list
        self.assertIn("pi was not found", agents.engine_missing("pi"))
        config.pi_command = lambda: [sys.executable, str(TMP / "nope" / "cli.js")]
        self.assertIn("pi was not found", agents.engine_missing("pi"))
        config.pi_command = lambda: [sys.executable, __file__]
        self.assertEqual(agents.engine_missing("pi"), "")
        config.CLAUDE = str(TMP / "no-claude.exe")
        self.assertIn("claude was not found", agents.engine_missing("claude"))
        config.CLAUDE = sys.executable
        self.assertEqual(agents.engine_missing("claude"), "")

    def test_engines_listing_for_the_page(self):
        r = FakeRequest("/api/engines", {})
        saved = (agents.engine_missing, agents.threads_engine)
        self.addCleanup(lambda: (setattr(agents, "engine_missing", saved[0]), setattr(agents, "threads_engine", saved[1])))
        agents.engine_missing, agents.threads_engine = (lambda e: "gone" if e == "codex" else ""), (lambda: "claude")
        r.do_GET()
        self.assertEqual(r.out, (200, {"default": "claude", "engines": [
            {"name": "claude", "missing": ""}, {"name": "codex", "missing": "gone"}, {"name": "pi", "missing": ""}]}))


class ChangeEngine(Base):
    def setUp(self):
        super().setUp()
        store.state["threads"]["T1"] = {"id": "T1", "title": "t", "cwd": str(TMP), "run": "idle", "engine": "claude",
                                        "model": "", "ccid": "c-1", "pi_sid": "old-pi"}

    def test_an_idle_thread_moves_and_starts_fresh_on_the_new_engine(self):
        code, out = post("/api/threads/engine", {"thread": "T1", "engine": "pi", "model": "openrouter/a/b"})
        self.assertEqual((code, out), (200, {"ok": True, "engine": "pi", "model": "openrouter/a/b"}))
        t = store.state["threads"]["T1"]
        self.assertEqual((t["engine"], t["model"]), ("pi", "openrouter/a/b"))
        self.assertNotIn("pi_sid", t, "an older Pi conversation is never resumed")
        self.assertEqual(t["ccid"], "c-1", "the earlier history stays for the handover")

    def test_back_to_claude_gets_a_handover(self):
        t = store.state["threads"]["T1"]
        t.update(engine="pi", ccid="c-1")
        self.assertEqual(post("/api/threads/engine", {"thread": "T1", "engine": "claude"})[0], 200)
        self.assertNotIn("ccid", t)
        self.assertIn("Another agent worked on it", agents.claude_handover("T1", t))

    def test_a_running_thread_is_refused(self):
        store.state["threads"]["T1"]["run"] = "running"
        code, out = post("/api/threads/engine", {"thread": "T1", "engine": "codex"})
        self.assertEqual(code, 409)
        self.assertIn("it's working", out["error"])
        self.assertEqual(store.state["threads"]["T1"]["engine"], "claude")

    def test_refusals(self):
        self.missing["codex"] = "codex was not found on this PC"
        self.assertEqual(post("/api/threads/engine", {"thread": "T1", "engine": "codex"})[0], 400)
        self.assertEqual(post("/api/threads/engine", {"thread": "T1", "engine": "gpt"})[0], 400)
        self.assertEqual(post("/api/threads/engine", {"thread": "T1"})[0], 400)
        self.assertEqual(post("/api/threads/engine", {"thread": "T9", "engine": "pi"})[0], 409)
        self.assertEqual(store.state["threads"]["T1"]["engine"], "claude")

    def test_only_the_user_changes_it(self):
        self.assertTrue(web.needs_user("/api/threads/engine", {}))


def node(body):
    r = subprocess.run([NODE, "-"], input="const esc=" + const("esc").split("=", 1)[1] + "\n" + body,
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class NewThreadForm(unittest.TestCase):
    INFO: ClassVar[dict[str, Any]] = {"default": "codex", "engines": [{"name": "claude", "missing": ""}, {"name": "codex", "missing": ""},
                                            {"name": "pi", "missing": "pi was not found"}]}

    def test_the_form_is_on_the_page(self):
        for part in ('id="new-thread"', 'id="nt-form"', 'name="title"', 'name="goal"', 'name="cwd"',
                     'name="first_message"', '<select name="engine" id="nt-engine">', 'name="model"'):
            self.assertIn(part, HTML)
        self.assertIn('post("/api/threads/new",newThreadBody(', PAGE)

    def test_the_default_comes_first_and_selected_and_missing_ones_are_off(self):
        html = node(const("engineOptions") + f"console.log(JSON.stringify(engineOptions({json.dumps(self.INFO)})));")
        opts = html.split("</option>")[:-1]
        self.assertIn('value="codex" selected', opts[0])
        self.assertIn("codex (default)", opts[0])
        pi = next(o for o in opts if 'value="pi"' in o)
        self.assertIn("disabled", pi)
        self.assertIn("not on this PC", pi)
        self.assertNotIn("disabled", next(o for o in opts if 'value="claude"' in o))

    def test_the_body_it_sends(self):
        def body(fields):
            return node(func("newThreadBody") + f"console.log(JSON.stringify(newThreadBody({json.dumps(fields)})));")
        f = {"title": "  fix   it ", "goal": "tests pass", "cwd": " C:/work/app ", "first_message": " Do it. "}
        self.assertEqual(body({**f, "engine": "pi", "model": " openrouter/a/b "}),
                         {"title": "fix it", "goal": "tests pass", "cwd": "C:/work/app", "first_message": "Do it.",
                          "engine": "pi", "model": "openrouter/a/b"})
        self.assertNotIn("model", body({**f, "engine": "claude", "model": "opus"}), "claude takes no model")
        self.assertNotIn("model", body({**f, "engine": "codex", "model": ""}))

    def test_each_row_shows_its_engine(self):
        tag = const("engineTag")
        self.assertIn("${engineTag(t)}</div>", PAGE)
        self.assertIn(">pi</span>", node(tag + "console.log(JSON.stringify(engineTag({engine:'pi',model:'a/b'})));"))
        self.assertEqual(node(tag + "console.log(JSON.stringify(engineTag({})));"), "")


if __name__ == "__main__":
    unittest.main()

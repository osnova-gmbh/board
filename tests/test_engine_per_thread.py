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

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-per-thread-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, engines, runs, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(HERE / "tests"))
from test_index_ui import NODE, PAGE, func, const, HTML       # the page's real code, run in node


class FakeRequest(web.H):
    def _browser(self):
        return True

    def _agent(self):
        return ""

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
        self.catalog: list[str] = []           # the models Codex offers the account ([]: no cache, nothing refused)
        self.default = "claude"
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(msg)),
                                (agents, "engine_missing", lambda e: self.missing.get(e, "")),
                                (agents, "threads_engine", lambda: self.default),
                                (config, "setting", lambda name, default=None: {"codex_model": "gpt-x"}.get(name, default)),
                                (config, "codex_catalog", lambda: list(self.catalog))):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)

    def body(self, **kw):
        return {"title": "fix the parser", "goal": "parser tests pass", "cwd": str(TMP), "first_message": "Fix it.", **kw}

    def thread(self, out):
        self.assertEqual(out[0], 200, out)
        return store.state["threads"][out[1]["thread"]]


class NewThreadEngine(Base):
    def test_no_engine_is_the_boards_default(self):
        for default, model in (("claude", ""), ("codex", ""), ("pi", "")):
            self.default = default
            t = self.thread(post("/api/threads/new", self.body(), user=False))
            self.assertEqual((t["engine"], t["model"]), (default, model))

    def test_each_valid_engine_is_taken(self):
        for engine in agents.ENGINES:
            t = self.thread(post("/api/threads/new", self.body(engine=engine)))
            self.assertEqual(t["engine"], engine)
        self.assertEqual(len(self.started), len(agents.ENGINES), "every new thread starts at once")

    def test_the_orchestrator_may_choose_too(self):
        t = self.thread(post("/api/threads/new", self.body(engine="pi", pi_model="openrouter/x/y-1"), user=False))
        self.assertEqual((t["engine"], t["model"]), ("pi", "openrouter/x/y-1"))
        self.assertEqual(config.pi_model(t), "openrouter/x/y-1")

    def test_a_model_for_codex_and_pi(self):
        t = self.thread(post("/api/threads/new", self.body(engine="codex", model="gpt-5.5")))
        self.assertEqual((t["engine"], t["model"]), ("codex", "gpt-5.5"))
        t = self.thread(post("/api/threads/new", self.body(engine="PI ", model="openrouter/deepseek/v4")))
        self.assertEqual((t["engine"], t["model"]), ("pi", "openrouter/deepseek/v4"))

    def test_a_codex_model_the_account_lacks_is_refused(self):
        # 12 Dec: gpt-6-astra, Codex's own default here, ended every run at once ("not supported when using Codex
        # with a ChatGPT account"); only the models in Codex's own list for the account work
        self.catalog = ["gpt-reserve", "gpt-6-luna", "gpt-5.6-terra", "gpt-5.6-luna"]
        code, out = post("/api/threads/new", self.body(engine="codex", model="gpt-6-astra"))
        self.assertEqual(code, 400)
        self.assertIn("doesn't offer gpt-6-astra", out["error"])
        self.assertIn("gpt-6-luna", out["error"])
        t = self.thread(post("/api/threads/new", self.body(engine="codex", model="gpt-5.6-terra")))
        self.assertEqual((t["engine"], t["model"]), ("codex", "gpt-5.6-terra"))
        t = self.thread(post("/api/threads/new", self.body(engine="pi", model="gpt-6-astra")))   # only Codex's list
        self.assertEqual(t["model"], "gpt-6-astra")

    def test_a_claude_model_overrides_the_default_by_size(self):
        # the orchestrator may pick a Claude thread's model; aliases are spelled out, opusplan kept as it is
        t = self.thread(post("/api/threads/new", self.body(engine="claude", model="Opus", size="small"), user=False))
        self.assertEqual((t["engine"], t["model"]), ("claude", "claude-opus-5-5"))
        self.assertEqual(agents.claude_model("T1", t), "claude-opus-5-5")
        t = self.thread(post("/api/threads/new", self.body(model="opusplan", size="small"), user=False))
        self.assertEqual(t["model"], "opusplan")
        # the refusal names every name it takes
        code, out = post("/api/threads/new", self.body(engine="claude", model="gpt-6-luna"))
        self.assertEqual(code, 400)
        for name in ("opus", "sonnet", "haiku", "fable", "opusplan"):
            self.assertIn(name, out["error"])
        t = self.thread(post("/api/threads/new", self.body(engine="claude", model="haiku")))
        self.assertEqual(t["model"], "claude-haiku-5-5")

    def test_invalid_engine_is_refused_clearly(self):
        for bad in ("gpt", "claude-code", 3, ["pi"]):
            code, out = post("/api/threads/new", self.body(engine=bad))
            self.assertEqual(code, 400, bad)
            self.assertIn("engine must be one of claude, codex, pi", out["error"])
        self.assertEqual(store.state["threads"], {})
        self.assertEqual(self.started, [])

    def test_bad_models_are_refused(self):
        for kw in ({"engine": "claude", "model": "gpt-6-luna"}, {"engine": "codex", "pi_model": "a/b"},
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
    def test_codex_models_come_from_its_own_cache(self):
        home = TMP / "codex-home"
        (home / ".codex").mkdir(parents=True, exist_ok=True)
        saved = pathlib.Path.home
        self.addCleanup(setattr, pathlib.Path, "home", saved)
        pathlib.Path.home = classmethod(lambda cls: home)   # type: ignore[method-assign,assignment]
        self.assertEqual(config.codex_catalog(), [])                       # no cache: nothing is refused
        (home / ".codex" / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6-luna", "visibility": "list"}, {"slug": "gpt-reserve", "visibility": "hide"},
            {"slug": "codex-auto-review", "visibility": "hide"}, {"display_name": "no slug"}]}), encoding="utf-8")
        self.assertEqual(config.codex_catalog(), ["gpt-6-luna", "gpt-reserve"])   # its reviewer is no work model
        (home / ".codex" / "models_cache.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(config.codex_catalog(), [])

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
        catalog: list[str] = []
        self.addCleanup(setattr, config, "codex_catalog", config.codex_catalog)
        config.codex_catalog = lambda: list(catalog)
        r.do_GET()
        self.assertEqual(r.out, (200, {"default": "claude", "engines": [
            {"name": "claude", "missing": ""}, {"name": "codex", "missing": "gone"}, {"name": "pi", "missing": ""},
            {"name": "antigravity", "missing": ""}]}))
        catalog[:] = ["gpt-6-luna", "gpt-5.6-luna"]
        r = FakeRequest("/api/engines", {})
        r.do_GET()
        self.assertEqual(r.out[1]["engines"][1], {"name": "codex", "missing": "gone", "models": ["gpt-6-luna", "gpt-5.6-luna"]})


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
        self.assertIn("Another agent worked on it", engines.get("claude").handover(t, "T1"))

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

    def test_user_and_orch_may_switch_but_work_threads_and_unnamed_callers_get_403(self):
        self.assertIn("/api/threads/engine", web.AGENT_PATHS)
        # Verified ORCH caller (unauthenticated by cookie, identified by OS peer as ORCH) succeeds.
        r = FakeRequest("/api/threads/engine", {"thread": "T1", "engine": "pi"}, user=False)
        r._agent = lambda: "ORCH"
        r.do_POST()
        self.assertEqual(r.out[0], 200)
        self.assertEqual(store.state["threads"]["T1"]["engine"], "pi")
        # Arbitrary work thread caller is refused with 403.
        r_work = FakeRequest("/api/threads/engine", {"thread": "T1", "engine": "claude"}, user=False)
        r_work._agent = lambda: "T1"
        r_work.do_POST()
        self.assertEqual(r_work.out[0], 403)
        self.assertEqual(store.state["threads"]["T1"]["engine"], "pi")
        # Unnamed caller is refused with 403.
        r_anon = FakeRequest("/api/threads/engine", {"thread": "T1", "engine": "claude"}, user=False)
        r_anon._agent = lambda: ""
        r_anon.do_POST()
        self.assertEqual(r_anon.out[0], 403)
        self.assertEqual(store.state["threads"]["T1"]["engine"], "pi")


def node(body):
    r = subprocess.run([NODE, "-"], input="const esc=" + const("esc").split("=", 1)[1] + "\n" + body,
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class NewThreadDefaults(Base):
    """Only the first message is needed: the title, the goal, the agent and (for the user) the folder have defaults."""

    def test_title_and_goal_come_from_the_message(self):
        msg = "Make the export button   faster on big boards\n\nIt takes ten seconds with 300 threads; look at the query."
        t = self.thread(post("/api/threads/new", {"cwd": str(TMP), "first_message": msg}))
        self.assertEqual(t["title"], "Make the export button faster on big boards")
        self.assertTrue(t["goal"].startswith("Make the export button faster on big boards It takes ten seconds"))
        self.assertEqual(t["engine"], "claude", "the board's default agent")
        self.assertEqual(self.started[-1]["text"], msg)

    def test_a_long_first_line_is_cut_at_a_word(self):
        title = threads.title_from("word " * 30)
        self.assertLessEqual(len(title), 61)
        self.assertTrue(title.endswith("word…"), title)
        self.assertEqual(threads.title_from("\n\n  short one  \nmore"), "short one")

    def test_given_title_and_goal_are_kept(self):
        t = self.thread(post("/api/threads/new", self.body()))
        self.assertEqual((t["title"], t["goal"]), ("fix the parser", "parser tests pass"))

    def test_a_message_is_still_needed(self):
        code, out = post("/api/threads/new", {"cwd": str(TMP), "first_message": "  "})
        self.assertEqual(code, 400)
        self.assertIn("first_message", out["error"])

    def test_no_folder_is_the_most_recent_one_for_the_user(self):
        a, b = TMP / "a", TMP / "b"
        a.mkdir(exist_ok=True); b.mkdir(exist_ok=True)
        store.state["threads"].update({
            "T01": {"id": "T01", "cwd": str(a), "updated": "2026-12-01T10:00:00Z"},
            "T02": {"id": "T02", "cwd": str(b), "updated": "2026-12-03T10:00:00Z"}})
        t = self.thread(post("/api/threads/new", {"first_message": "Do it."}))
        self.assertEqual(t["cwd"], str(b))

    def test_an_agent_still_names_its_folder(self):
        code, out = post("/api/threads/new", {"first_message": "Do it."}, user=False)
        self.assertEqual(code, 400)
        self.assertIn("cwd", out["error"])


class RecentFolders(Base):
    def test_most_recent_first_once_each_only_existing(self):
        a, b, gone = TMP / "ra", TMP / "rb", TMP / "gone"
        a.mkdir(exist_ok=True); b.mkdir(exist_ok=True)
        store.state["threads"].update({
            "ORCH": {"id": "ORCH", "cwd": str(HERE), "updated": "2026-12-09T00:00:00Z"},
            "T01": {"id": "T01", "cwd": str(a), "updated": "2026-12-01T00:00:00Z"},
            "T02": {"id": "T02", "cwd": str(b), "updated": "2026-12-05T00:00:00Z"},
            "T03": {"id": "T03", "cwd": str(a).upper() if os.name == "nt" else str(a), "updated": "2026-12-04T00:00:00Z"},
            "T04": {"id": "T04", "cwd": str(gone), "updated": "2026-12-08T00:00:00Z"},
            "T05": {"id": "T05", "cwd": r"\\server\share", "updated": "2026-12-07T00:00:00Z"},
            "T06": {"id": "T06", "updated": "2026-12-06T00:00:00Z"}})
        got = threads.recent_folders()
        self.assertEqual([threads._folder_key(x) for x in got], [threads._folder_key(str(b)), threads._folder_key(str(a))])
        r = FakeRequest("/api/folders", {})
        r.do_GET()
        self.assertEqual(r.out, (200, {"folders": got, "default": got[0]}))

    def test_no_threads_yet_is_the_setting_or_the_folder_above_the_board(self):
        self.assertEqual(threads.recent_folders(), [])
        self.assertEqual(threads.default_folder(), str(config.HERE.parent))
        config.setting = lambda name, default=None: {"default_folder": str(TMP)}.get(name, default)
        self.assertEqual(threads.default_folder(), str(TMP))

    def test_worktree_folders_are_left_out(self):
        own, wt, cwt = TMP / "own", TMP / ".worktrees" / "feat-x", TMP / ".claude" / "worktrees" / "y"
        for d in (own, wt, cwt):
            d.mkdir(parents=True, exist_ok=True)
        store.state["threads"].update({
            "T01": {"id": "T01", "cwd": str(own), "updated": "2026-12-01T00:00:00Z"},
            "T02": {"id": "T02", "cwd": str(wt), "updated": "2026-12-05T00:00:00Z"},
            "T03": {"id": "T03", "cwd": str(cwt), "updated": "2026-12-06T00:00:00Z"}})
        self.assertEqual(threads.recent_folders(), [str(own)])
        self.assertEqual(threads.default_folder(), str(own), "another thread's worktree is never the default")
        self.assertTrue(threads.is_worktree_folder(r"C:\cogit\cogit-core\.worktrees\agent-messaging-a2a"))
        self.assertFalse(threads.is_worktree_folder(r"C:\cogit\cogit-core"))


@unittest.skipUnless(NODE, "node is not installed")
class NewThreadForm(unittest.TestCase):
    def test_the_form_is_just_the_message_and_a_folder(self):
        for part in ('id="new-thread"', 'id="nt-form"', 'name="first_message"', 'name="cwd"', 'list="nt-folders"',
                     '<datalist id="nt-folders">'):
            self.assertIn(part, HTML)
        form = HTML[HTML.index('id="nt-form"'):HTML.index("</form>")]
        for gone in ('name="title"', 'name="goal"', 'name="engine"', 'name="model"'):
            self.assertNotIn(gone, form)
        self.assertIn('post("/api/threads/new",body,', PAGE)
        self.assertIn('fetch("/api/folders"', PAGE)

    def form_script(self):
        """The page's form block, run in node with a stand-in page: post() waits until the test lets it answer."""
        start = PAGE.index('  { const dlg=$("nt")')
        block = PAGE[start:PAGE.index("  // a thread's row", start)]
        stub = """
const el=()=>({value:"",focus(){},close(){},showModal(){},requestSubmit(){},textContent:"",className:"",disabled:false});
const E={nt:el(),"nt-form":el(),"nt-foot":el(),"nt-msg":el(),"nt-cwd":el(),"nt-folders":el(),"nt-go":el(),"new-thread":el(),"nt-x":el()};
E["nt-form"].reset=()=>{};
const $=id=>E[id]; const SLOW_WAIT=1; let sel=null; const render=()=>{};
const store={}; const localStorage={getItem:k=>store[k]??null,setItem:(k,v)=>{store[k]=v;}};
class FormData{} Object.fromEntries=()=>({first_message:"Do it.",cwd:"C:/work"});
const posts=[]; let answer; const post=(u,b)=>{ posts.push(b); return new Promise(r=>{ answer=()=>r({thread:"T09"}); }); };
"""
        return stub + const("NT_FOLDER") + const("lastFolder") + const("startFolder") + func("newThreadBody") + block

    def test_a_second_enter_while_starting_starts_nothing(self):
        out = node(self.form_script() + """
const ev={preventDefault(){}}; const f=E["nt-form"];
f.onsubmit(ev); f.onsubmit(ev); f.onsubmit(ev);
const during=posts.length; answer();
setTimeout(()=>{ f.onsubmit(ev); console.log(JSON.stringify({during,after:posts.length,kept:store["board.newThreadFolder"]})); },0);
""")
        self.assertEqual(out, {"during": 1, "after": 2, "kept": "C:/work"},
                         "one start while one is on its way; the next one after it answered; the folder is kept")

    def test_the_form_starts_in_your_last_folder_while_it_is_listed(self):
        def start(info, last):
            return node(const("startFolder") + f"console.log(JSON.stringify(startFolder({json.dumps(info)},{json.dumps(last)})));")
        info = {"folders": ["C:/a", "C:/b"], "default": "C:/a"}
        self.assertEqual(start(info, "C:/b"), "C:/b")
        self.assertEqual(start(info, "C:/gone"), "C:/a", "a folder no longer listed: the board's default")
        self.assertEqual(start(info, ""), "C:/a")

    def test_the_body_it_sends(self):
        def body(fields):
            return node(func("newThreadBody") + f"console.log(JSON.stringify(newThreadBody({json.dumps(fields)})));")
        self.assertEqual(body({"cwd": " C:/work/app ", "first_message": " Do it. "}),
                         {"via": "typed", "cwd": "C:/work/app", "first_message": "Do it."})
        self.assertEqual(body({"cwd": "  ", "first_message": "Do it."}), {"via": "typed", "first_message": "Do it."},
                         "no folder: the board picks the most recent one")

    def test_the_folder_list(self):
        html = node(const("folderOptions") + "console.log(JSON.stringify(folderOptions({folders:['C:/a','C:/b<x>']})));")
        self.assertEqual(html, '<option value="C:/a"></option><option value="C:/b&lt;x&gt;"></option>')

    def test_each_row_shows_its_engine(self):
        tag = const("engineTag")
        self.assertIn("${engineTag(t)}</div>", PAGE)
        self.assertIn(">pi</span>", node(tag + "console.log(JSON.stringify(engineTag({engine:'pi',model:'a/b'})));"))
        self.assertEqual(node(tag + "console.log(JSON.stringify(engineTag({})));"), "")


if __name__ == "__main__":
    unittest.main()

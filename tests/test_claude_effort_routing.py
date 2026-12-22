"""A Claude thread's model follows its triage size (board-settings "models".<size>, else agents.CLAUDE_ROUTES: small and
medium Sonnet, large and hierarchical Opus; Haiku only when a brief names it) and its reasoning effort follows that
model (board-settings "effort".<opus|sonnet|haiku>, else agents.CLAUDE_MODEL_EFFORT: Opus medium, Sonnet high, Haiku
high). A brief may name its own effort, ultracode and speed. Locally they reach the command line and the --settings
JSON; in the cloud the session context. 22 Dec: every one of 481 new threads ran at "high", because new_thread wrote it
on each of them.

The brief is a typed object (board/brief.py): title, first_message, engine, size and cloud are required, an unknown or
wrong-typed field is refused with an error naming it, and an engine without ultracode or fast mode runs the thread
without it and says so in the decision log.

No agent runs: the command line is built as the board builds it, the thread is made through the live HTTP route (as an
agent's call, on the stand-in Claude), and the cloud session's request is the runner's own (cloud_runner.start),
stopped where it would go out.
Run:  uv run pytest -q tests/test_claude_effort_routing.py
"""
import http.client
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-effort-routing-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, brief, cloud, config, runsettings, store, threads, usage
from board.engines import claude as claude_engine
assert config.DATA == TMP, "tests must never touch the real data folder"

OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"
ENGINE = claude_engine.ENGINE
# the owner's defaults: model by size, effort by model
DEFAULTS = {"small": (SONNET, "high"), "medium": (SONNET, "high"), "large": (OPUS, "medium"),
            "hierarchical": (OPUS, "medium")}


def settings(**kw):
    return mock.patch.object(config, "setting", lambda name, default=None: kw.get(name, default))


def flag(argv, name):
    return argv[argv.index(name) + 1]


def thread(tid="T7", **kw):
    return {"id": tid, "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP),
            "options": [], **kw}


def argv_of(t, version=(2, 1, 400)):
    """The command line of the thread's next local run, on a CLI of this version."""
    with mock.patch.object(ENGINE, "version", return_value=version):
        return agents.claude_args(t["id"], t, "go", "r1", resume=False)


def good_brief(**kw):
    return {"title": "fix the label", "first_message": "fix the label", "engine": "claude", "size": "small",
            "cloud": False, "cwd": str(TMP), **kw}


class ModelAndEffort(unittest.TestCase):
    def test_each_size_picks_its_model_and_the_model_its_effort(self):
        with settings():
            for size, (model, effort) in DEFAULTS.items():
                argv = argv_of(thread(size=size))
                self.assertEqual((flag(argv, "--model"), flag(argv, "--effort")), (model, effort), size)
                s = json.loads(flag(argv, "--settings"))
                self.assertNotIn("ultracode", s, size)               # never on by size
                self.assertFalse(s["fastMode"], size)                # nor fast mode
                self.assertNotIn("Workflow", flag(argv, "--allowedTools").split(","), size)

    def test_haiku_is_never_forced_and_runs_at_high_when_named(self):
        with settings():
            for size in DEFAULTS:
                self.assertNotEqual(agents.claude_model("T1", thread(size=size)), HAIKU, size)
            argv = argv_of(thread(size="small", model="haiku"))
            self.assertEqual((flag(argv, "--model"), flag(argv, "--effort")), (HAIKU, "high"))
            # a thread made while "tiny" was a size runs as small
            self.assertEqual(agents.claude_model("T1", thread(size="tiny")), SONNET)

    def test_the_settings_choose_the_effort_per_model(self):
        with settings(effort={"opus": "xhigh", "sonnet": "medium", "haiku": "low"}, models={"small": "opus"}):
            self.assertEqual(agents.thread_effort("T1", thread(size="small")), "xhigh")          # small on Opus here
            self.assertEqual(agents.thread_effort("T1", thread(size="medium")), "medium")
            self.assertEqual(agents.thread_effort("T1", thread(size="medium", model="haiku")), "low")
            self.assertEqual(agents.thread_effort("T1", thread(size="large", model="opusplan")), "xhigh")

    def test_no_new_thread_carries_high_of_its_own(self):
        store.state["threads"], store.state["messages"] = {}, []
        with mock.patch.object(threads.runs, "start_run"), mock.patch.object(store, "save_and_push"), settings():
            tid = threads.new_thread("big", "a big one", str(TMP), "do it", engine="claude", size="large",
                                     cloud_launch=True)
            t = store.state["threads"][tid]
            self.assertEqual(t["effort"], "")
            self.assertEqual((agents.claude_model(tid, t), agents.thread_effort(tid, t)), (OPUS, "medium"))

    def test_the_orchestrator_reviews_and_probes_keep_their_own(self):
        with settings(effort={"orch": "max", "work": "low", "opus": "medium"}):
            self.assertEqual(agents.thread_effort("ORCH", thread("ORCH")), "max")
            self.assertEqual(agents.thread_effort("T3", thread(kind="probe", size="small")), "low")
            self.assertEqual(agents.thread_effort("T4", thread(kind="review", effort="xhigh")), "xhigh")

    def test_the_settings_sheet_has_the_rows(self):
        keys = {s["key"]: s for s in runsettings.catalog()}
        self.assertNotIn("models.tiny", keys)
        for family, effort in {"opus": "medium", "sonnet": "high", "haiku": "high"}.items():
            self.assertEqual(keys[f"effort.{family}"]["default"], effort, family)
            self.assertEqual(keys[f"effort.{family}"]["options"], list(agents.CLAUDE_EFFORTS))


class BriefsOwn(unittest.TestCase):
    def test_a_brief_s_effort_wins_over_the_model_s(self):
        with settings(effort={"sonnet": "high"}):
            argv = argv_of(thread(size="small", effort="low"))
        self.assertEqual((flag(argv, "--model"), flag(argv, "--effort")), (SONNET, "low"))

    def test_ultracode_reaches_the_command_line_settings_and_tools(self):
        with settings():
            t = thread(size="small", ultracode=True)
            argv = argv_of(t)
            self.assertEqual(flag(argv, "--effort"), "ultracode")
            self.assertTrue(json.loads(flag(argv, "--settings"))["ultracode"])
            self.assertIn("Workflow", flag(argv, "--allowedTools").split(","))
            self.assertEqual((t["runModel"], t["runEffort"]), (SONNET, "ultracode"))      # what its row shows
            self.assertEqual(usage.facts_of(argv)["effort"], "ultracode")                 # and its ledger row
            # an older CLI takes no --effort ultracode: xhigh, with ultracode in its settings
            old = argv_of(thread(size="small", ultracode=True), version=(2, 1, 100))
            self.assertEqual(flag(old, "--effort"), "xhigh")
            self.assertTrue(json.loads(flag(old, "--settings"))["ultracode"])
            self.assertTrue(agents.thread_ultracode(thread(effort="ultracode")))
            self.assertEqual(agents.thread_effort("T1", thread(size="small", effort="low", ultracode=True)), "xhigh")
            self.assertEqual(agents.claude_effort("ultracode"), "xhigh")      # never silently "high"

    def test_speed_fast_turns_on_fast_mode(self):
        with settings():
            self.assertTrue(json.loads(flag(argv_of(thread(size="small", speed="fast")), "--settings"))["fastMode"])


class TypedBrief(unittest.TestCase):
    def test_a_good_brief_passes(self):
        self.assertEqual(brief.check(good_brief()), "")
        self.assertEqual(brief.check(good_brief(model="haiku", effort="max", ultracode=False, speed="fast",
                                                goal="g", research=True, repos=["o/r"],
                                                start_when=[{"thread": "T1"}])), "")

    def test_each_required_field_is_named_when_missing(self):
        for field in brief.REQUIRED:
            body = good_brief()
            del body[field]
            why = brief.check(body)
            self.assertTrue(why.startswith(f"{field} is required"), why)
        self.assertIn("size is required", brief.check({k: v for k, v in good_brief().items() if k != "size"}))

    def test_unknown_and_wrong_typed_fields_are_named(self):
        self.assertIn("unknown field colour", brief.check(good_brief(colour="red")))
        self.assertEqual(brief.check(good_brief(cloud="yes")), "cloud must be true or false (true or false)")
        self.assertIn("size is small, medium, large, hierarchical", brief.check(good_brief(size="tiny")))
        self.assertIn("effort is", brief.check(good_brief(effort="turbo")))
        self.assertIn("speed is normal, fast", brief.check(good_brief(speed="ludicrous")))
        self.assertIn("repos must be a list", brief.check(good_brief(repos="o/r")))
        self.assertIn("ultracode must be true or false", brief.check(good_brief(ultracode=1)))
        self.assertIn("title must be a string", brief.check(good_brief(title=True)))

    def test_each_engine_s_features(self):
        self.assertEqual(brief.ignored("claude", {"ultracode": True, "speed": "fast"}), [])
        self.assertEqual(brief.ignored("claude", {"ultracode": True, "speed": "fast"}, cloud=True), ["speed"])
        for engine in ("codex", "antigravity", "pi"):
            self.assertEqual(brief.ignored(engine, {"effort": "ultracode", "speed": "fast"}), ["ultracode", "speed"])
            self.assertIn("effort", brief.ENGINE_FEATURES[engine])


class Route(unittest.TestCase):
    """/api/threads/new, live, as an agent's call: the typed brief is checked, its fields land on the thread."""

    @classmethod
    def setUpClass(cls):
        from board import app, web
        cls.web = web
        cls.srv = app.Server(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_port
        cls.host = f"127.0.0.1:{cls.port}"
        web.HOSTS.add(cls.host)
        web.ORIGINS.add("http://" + cls.host)
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.web.HOSTS.discard(cls.host)
        cls.web.ORIGINS.discard("http://" + cls.host)

    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
        import stand_in                               # the stand-in CLIs: no real one, no paid call
        bin_dir = pathlib.Path(tempfile.mkdtemp(prefix="bin-", dir=TMP))
        fake = stand_in.make_claude(bin_dir)
        self.decisions = []
        for p in (mock.patch.object(config, "CLAUDE", fake),
                  mock.patch.object(self.web.agents, "engine_missing", return_value=""),
                  mock.patch.object(self.web.threads.runs, "start_run"), mock.patch.object(store, "save_and_push"),
                  mock.patch.object(store, "log_decision", side_effect=self.decisions.append),
                  mock.patch.object(self.web.H, "_page_or_supervisor", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def post(self, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request("POST", "/api/threads/new", body=json.dumps(body).encode(),
                         headers={"Content-Type": "application/json", "Origin": "http://" + self.host})
            r = conn.getresponse()
            return r.status, json.loads(r.read() or b"{}")
        finally:
            conn.close()

    def test_the_brief_s_fields_reach_the_thread(self):
        code, out = self.post(good_brief(size="large", effort="max", ultracode=True, speed="fast"))
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual((t["size"], t["effort"], t["ultracode"], t["speed"]), ("large", "max", True, "fast"))
        code, out = self.post(good_brief(effort="ultracode"))
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual((t["effort"], t["ultracode"]), ("", True))
        self.assertEqual([d for d in self.decisions if d.get("decision") == "brief-field-ignored"], [])

    def test_a_brief_without_a_size_or_with_unknown_fields_is_refused(self):
        body = good_brief()
        del body["size"]
        code, out = self.post(body)
        self.assertEqual(code, 400)
        self.assertIn("size is required", out["error"])
        self.assertEqual(self.post(good_brief(colour="red"))[0], 400)
        self.assertEqual(self.post(good_brief(cloud="no"))[0], 400)
        self.assertEqual(store.state["threads"], {})                                  # nothing was made

    def test_cloud_true_for_work_the_cloud_can_t_do_is_refused_with_the_reason(self):
        code, out = self.post(good_brief(cloud=True))           # TMP has no GitHub remote
        self.assertEqual(code, 400)
        self.assertIn("cloud is true, but", out["error"])
        self.assertIn("local_why", out["error"])

    def test_an_engine_without_ultracode_or_fast_mode_runs_without_them_and_says_so(self):
        code, out = self.post(good_brief(engine="codex", ultracode=True, speed="fast"))
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertNotIn("ultracode", t)
        self.assertNotIn("speed", t)
        said = [d for d in self.decisions if d.get("decision") == "brief-field-ignored"]
        self.assertEqual(sorted(d["message"].split()[0] for d in said), ["speed", "ultracode"])
        self.assertTrue(all(d["thread"] == out["thread"] for d in said))


def load_runner():
    spec = importlib.util.spec_from_file_location("cloud_runner_under_test", HERE / "cloud_runner.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Cloud(unittest.TestCase):
    class Sent(Exception):
        pass

    def session_context(self, cfg):
        """The session context cloud_runner.start sends for this run config (stopped at the create call)."""
        runner = load_runner()
        sent = {}

        def create(_cfg, body):
            sent.update(body)
            raise self.Sent()
        with mock.patch.object(runner, "create", create), mock.patch.object(runner, "emit"), \
                mock.patch.object(runner, "say"):
            with self.assertRaises(self.Sent):
                runner.start({"name": "board T7", "repos": ["https://github.com/o/r"], "claude": "claude",
                              "env_id": "env_x", **cfg})
        return sent["job_config"]["ccr"]["session_context"]

    def cfg(self, t, **kw):
        store.state["threads"] = {t["id"]: t}
        with settings(**kw), mock.patch.object(cloud, "repos", return_value=["https://github.com/o/r"]):
            return cloud.run_config(t["id"], t, "go")

    def test_the_model_s_effort_reaches_the_session(self):
        cfg = self.cfg(thread(size="large", cloud=True))
        self.assertEqual(cfg["effort"], "medium")                          # Opus
        self.assertNotIn("ultracode", cfg)
        ctx = self.session_context({"model": cfg["model"], "effort": cfg["effort"]})
        self.assertEqual(ctx["effort"], "medium")
        self.assertNotIn("ultracode", ctx)
        self.assertNotIn("Workflow", ctx["allowed_tools"])
        self.assertEqual(self.cfg(thread(size="small", cloud=True))["effort"], "high")      # Sonnet

    def test_a_brief_s_effort_reaches_the_session(self):
        cfg = self.cfg(thread(size="small", effort="max", cloud=True))
        self.assertEqual(self.session_context({"model": cfg["model"], "effort": cfg["effort"]})["effort"], "max")

    def test_ultracode_in_the_cloud_runs_at_xhigh_and_names_it_only_where_the_setting_says(self):
        cfg = self.cfg(thread(size="small", ultracode=True, cloud=True))
        self.assertEqual((cfg["effort"], cfg["ultracode"], cfg["ultracode_context"]), ("xhigh", True, False))
        ctx = self.session_context({k: cfg[k] for k in ("model", "effort", "ultracode", "ultracode_context")})
        self.assertEqual(ctx["effort"], "xhigh")
        self.assertIn("Workflow", ctx["allowed_tools"])
        self.assertNotIn("ultracode", ctx)                   # not documented for cloud sessions: xhigh only
        cfg = self.cfg(thread(size="small", ultracode=True, cloud=True), cloud_ultracode=True)
        ctx = self.session_context({k: cfg[k] for k in ("model", "effort", "ultracode", "ultracode_context")})
        self.assertTrue(ctx["ultracode"])

    def test_a_session_made_at_another_effort_is_not_reused(self):
        with settings():
            t = thread(size="small", cloud=True, cloudSid="session_1", cloudEffort="high",
                       cloudModel=cloud.model(thread(size="small", cloud=True)))
            self.assertEqual(cloud.session(t), "session_1")
            t["effort"] = "low"
            self.assertEqual(cloud.session(t), "")


if __name__ == "__main__":
    unittest.main()

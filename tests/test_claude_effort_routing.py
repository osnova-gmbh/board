"""A Claude thread's model and reasoning effort follow its triage size (board-settings "models".<size>, "effort".<size>,
else agents.CLAUDE_ROUTES and CLAUDE_EFFORT_ROUTES), and a brief may name its own effort and ultracode
(/api/threads/new "effort", "ultracode"). Locally they reach the command line and the --settings JSON; in the cloud the
session context. 22 Dec: every one of 481 new threads ran at "high", because new_thread wrote it on each of them.

No agent runs: the command line is built as the board builds it, the thread is made through the live HTTP route, and
the cloud session's request is the runner's own (cloud_runner.start), stopped where it would go out.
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
from board import agents, cloud, config, runsettings, store, threads, usage
from board.engines import claude as claude_engine
assert config.DATA == TMP, "tests must never touch the real data folder"

OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"
ENGINE = claude_engine.ENGINE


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


DEFAULTS = {"tiny": (HAIKU, "low"), "small": (SONNET, "medium"), "medium": (SONNET, "high"),
            "large": (OPUS, "high"), "hierarchical": (OPUS, "xhigh")}


class BySize(unittest.TestCase):

    def test_each_size_picks_its_model_and_effort(self):
        with settings():
            for size, (model, effort) in DEFAULTS.items():
                argv = argv_of(thread(size=size))
                self.assertEqual((flag(argv, "--model"), flag(argv, "--effort")), (model, effort), size)
                s = json.loads(flag(argv, "--settings"))
                self.assertNotIn("ultracode", s, size)               # never on by size
                self.assertNotIn("Workflow", flag(argv, "--allowedTools").split(","), size)

    def test_the_settings_choose_model_and_effort_per_size(self):
        with settings(models={"tiny": "sonnet", "large": "claude-fable-5-2"}, effort={"tiny": "medium", "large": "max"}):
            self.assertEqual((agents.claude_model("T1", thread(size="tiny")), agents.thread_effort("T1", thread(size="tiny"))),
                             (SONNET, "medium"))
            argv = argv_of(thread(size="large"))
            self.assertEqual((flag(argv, "--model"), flag(argv, "--effort")), ("claude-fable-5-2", "max"))
            # a size the setting leaves out keeps its default
            self.assertEqual(agents.thread_effort("T1", thread(size="hierarchical")), "xhigh")

    def test_no_new_thread_carries_high_of_its_own(self):
        store.state["threads"], store.state["messages"] = {}, []
        with mock.patch.object(threads.runs, "start_run"), mock.patch.object(store, "save_and_push"), settings():
            tid = threads.new_thread("chore", "fix a label", str(TMP), "fix the label", engine="claude", size="tiny",
                                     cloud_launch=True)
            t = store.state["threads"][tid]
            self.assertEqual(t["effort"], "")
            self.assertEqual(agents.thread_effort(tid, t), "low")
            self.assertEqual(agents.claude_model(tid, t), HAIKU)

    def test_the_orchestrator_reviews_and_unsized_threads_take_the_board_default(self):
        with settings(effort={"orch": "max", "work": "medium", "tiny": "low"}):
            self.assertEqual(agents.thread_effort("ORCH", thread("ORCH", size="tiny")), "max")
            self.assertEqual(agents.thread_effort("T2", thread(sizeEstimate="small")), "medium")
            self.assertEqual(agents.thread_effort("T3", thread(kind="probe", size="tiny")), "medium")
        with settings():
            self.assertEqual(agents.thread_effort("T2", thread()), "high")      # the "work" setting's default

    def test_the_settings_sheet_has_the_rows(self):
        keys = {s["key"]: s for s in runsettings.catalog()}
        self.assertEqual(keys["models.tiny"]["default"], HAIKU)
        for size, (_, effort) in DEFAULTS.items():
            self.assertEqual(keys[f"effort.{size}"]["default"], effort, size)
            self.assertEqual(keys[f"effort.{size}"]["options"], list(agents.CLAUDE_EFFORTS))


class BriefsOwn(unittest.TestCase):
    def test_a_brief_s_effort_wins_over_its_size(self):
        with settings(effort={"tiny": "low"}):
            argv = argv_of(thread(size="tiny", effort="max"))
        self.assertEqual((flag(argv, "--model"), flag(argv, "--effort")), (HAIKU, "max"))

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
            # "effort": "ultracode" is the same ask; a lower effort gives way to ultracode's xhigh
            self.assertTrue(agents.thread_ultracode(thread(effort="ultracode")))
            self.assertEqual(agents.thread_effort("T1", thread(size="tiny", effort="low", ultracode=True)), "xhigh")
            self.assertEqual(agents.claude_effort("ultracode"), "xhigh")      # never silently "high"


class Route(unittest.TestCase):
    """/api/threads/new, live: the brief's size, effort and ultracode land on the thread."""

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
        import stand_in                               # the stand-in Claude CLI: no real one, no paid call
        fake = stand_in.make_claude(pathlib.Path(tempfile.mkdtemp(prefix="bin-", dir=TMP)))
        for p in (mock.patch.object(config, "CLAUDE", fake),
                  mock.patch.object(self.web.threads.runs, "start_run"), mock.patch.object(store, "save_and_push"),
                  mock.patch.object(self.web.cloud, "place", return_value=(False, "a test")),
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
        code, out = self.post({"first_message": "fix the label", "cwd": str(TMP), "size": "tiny", "engine": "claude"})
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual((t["size"], t["effort"], t.get("ultracode")), ("tiny", "", None))
        code, out = self.post({"first_message": "a big one", "cwd": str(TMP), "size": "large", "engine": "claude",
                               "effort": "max", "ultracode": True})
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual((t["effort"], t["ultracode"]), ("max", True))
        code, out = self.post({"first_message": "x", "cwd": str(TMP), "size": "small", "engine": "claude",
                               "effort": "ultracode"})
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual((t["effort"], t["ultracode"]), ("", True))

    def test_unknown_values_are_refused(self):
        self.assertEqual(self.post({"first_message": "x", "cwd": str(TMP), "effort": "turbo"})[0], 400)
        self.assertEqual(self.post({"first_message": "x", "cwd": str(TMP), "ultracode": "yes"})[0], 400)


def load_runner():
    spec = importlib.util.spec_from_file_location("cloud_runner_under_test", HERE / "board" / "runners" / "cloud_runner.py")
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

    def test_the_size_s_effort_reaches_the_session(self):
        cfg = self.cfg(thread(size="tiny", cloud=True))
        self.assertEqual(cfg["effort"], "low")
        self.assertNotIn("ultracode", cfg)
        ctx = self.session_context({"model": cfg["model"], "effort": cfg["effort"]})
        self.assertEqual(ctx["effort"], "low")
        self.assertNotIn("ultracode", ctx)
        self.assertNotIn("Workflow", ctx["allowed_tools"])

    def test_a_brief_s_effort_reaches_the_session(self):
        cfg = self.cfg(thread(size="tiny", effort="max", cloud=True))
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
            t = thread(size="tiny", cloud=True, cloudSid="session_1", cloudEffort="low", cloudModel=cloud.model(thread(size="tiny", cloud=True)))
            self.assertEqual(cloud.session(t), "session_1")
            t["effort"] = "high"
            self.assertEqual(cloud.session(t), "")


if __name__ == "__main__":
    unittest.main()

"""Cloud overflow: when Claude's cloud is full ("Too many tasks at once", or the board already counts about 25 Claude
cloud runs going), a new or restarted cloud thread starts on Codex cloud with the whole hand-over; a thread whose
repository Codex cloud can't reach falls back to Claude cloud. The real runners run as processes against stand-in
CLIs (tests/fixtures/continuity/fake_claude.py and tests/fixtures/cloud_overflow/fake_codex_exec.py), and their real
output goes through the board's run reader. No model and no cloud are called."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-overflow-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloud, cloudoverflow, config, continuity, runs, store
from board.engines import codex_cloud
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

REPO = "https://github.com/osnova-gmbh/board"
FAST = {"BOARD_CLOUD_SEND_RETRY_S": "0.2", "BOARD_CLOUD_START_POLL_S": "0.5", "BOARD_CLOUD_READY_POLL_S": "0.5",
        "BOARD_CLOUD_BUSY_WAIT_S": "30", "BOARD_CLOUD_WAIT_REPORT_S": "1"}
CODEX_EXEC = stand_in.make_python_cli(TMP / "bin", HERE / "tests" / "fixtures" / "cloud_overflow" / "fake_codex_exec.py",
                                      name="codex-exec")
WORK = TMP / "work"
WORK.mkdir()
subprocess.run(["git", "init", "-q", str(WORK)], check=True)
subprocess.run(["git", "-C", str(WORK), "remote", "add", "origin", REPO + ".git"], check=True)
TASK = "Make launches overflow to Codex cloud when Claude's cloud is full."


def thread(tid, **kw):
    t = {"id": tid, "title": "cloud overflow", "engine": "claude", "run": "idle", "status": "working", "cwd": str(WORK),
         "cloud": True, "cloudProvider": "claude", "cloudPick": "claude-opus-5-5"}
    t.update(kw)
    store.state["threads"][tid] = t
    return t


def message(tid, mid, text=TASK, state="queued"):
    m = {"id": mid, "thread": tid, "text": text, "state": state, "at": store.now(), "principal": "user"}
    store.state["messages"].append(m)
    return m


class Overflow(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        store.state.pop("cloudOverflow", None)
        store.state.pop("accounts", None)
        store.procs.clear()
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.env = mock.patch.dict(os.environ, {"BOARD_CODEX_CLOUD": CODEX_EXEC})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.planned: list[list[str]] = []
        # the stand-in claude: Claude cloud counts as available on this PC (CI has no claude program)
        claude = stand_in.make_claude(TMP / "bin")
        for p in (mock.patch.object(config, "CLAUDE", claude), mock.patch.object(runs, "spawn", self.spawn), mock.patch.object(store, "save_and_push"),
                  mock.patch.object(runs.summaries, "summarize_then_settle"), mock.patch.object(runs.decisions, "decide_next")):
            p.start()
            self.addCleanup(p.stop)

    def spawn(self, args, cwd, log, env, prompt=None):
        self.planned.append(list(args))
        raise OSError("started by the test itself")       # the test runs the planned runner as a real process

    def plan_cfg(self, i=-1):
        args = self.planned[i]
        return args[-2], json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))

    def run_planned(self, mode="ok"):
        """The board's planned runner, as a real process, against the stand-in Codex client."""
        runner, cfg = self.plan_cfg()
        self.assertTrue(runner.endswith("codex_cloud_runner.py"), runner)
        t = store.state["threads"][cfg["thread"]]
        t["runId"] = cfg["run"]                  # as the board notes a run it started (the test's spawn refused it,
        t.pop("limit", None)                     # so its retry rest is not the real start's either)
        ctl = self.dir / "codex-ctl.json"
        ctl.write_text(json.dumps({"mode": mode, "stdin": str(self.dir / "stdin.txt"), "args": str(self.dir / "args.json")}),
                       encoding="utf-8")
        p = subprocess.run(self.planned[-1], capture_output=True, text=True, encoding="utf-8", timeout=120,
                           env=dict(os.environ, FAKE_CODEX_CTL=str(ctl)))
        return [x for x in p.stdout.splitlines() if x.startswith("{")]

    def read(self, tid, msg, lines):
        """The board reads a finished run's real output (runs.read_run), as it does for a run it started."""
        t = store.state["threads"][tid]
        t["run"], msg["state"] = "running", "running"
        with mock.patch.object(runs, "tail", return_value=iter(lines)):
            runs.read_run(tid, msg, 0, self.dir / f"{tid}.jsonl")
        return t

    def busy_claude_run(self):
        """cloud_runner.py with run.json's "overflow", against a Claude cloud that refuses the new sandbox as busy."""
        claude = stand_in.make_claude(self.dir / "bin")
        ctl = self.dir / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), "busy_creates": 5}), encoding="utf-8")
        cfg = {"claude": claude, "name": "n", "repos": [REPO], "model": "m", "env_id": "e", "text": "the task",
               "poll": 1, "launch_file": str(self.dir / "cloud-launches.json"), "overflow": True}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(self.dir / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=120,
                           env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), **FAST))
        return [x for x in p.stdout.splitlines() if x.startswith("{")]

    def test_a_busy_claude_cloud_sends_the_launch_to_codex_cloud_with_the_whole_handover(self):
        lines = self.busy_claude_run()
        events = [json.loads(x) for x in lines]
        # the runner gave up at the first refusal instead of waiting (BUSY_WAIT 30 s would show as board.waiting)
        self.assertEqual((self.dir / "fake" / "creates.txt").read_text(), "1")
        # (its task's start, before the refusal shows, is said too: that is no wait for the busy cloud)
        self.assertFalse(any(e.get("type") == "board.waiting" and e.get("why") != "task start" for e in events))
        self.assertFalse(any(e.get("type") == "board.cloud" for e in events), "no Claude session ever ran")
        self.assertTrue(events[-1]["is_error"])
        self.assertIn("too many tasks at once", events[-1]["result"])

        t = thread("T21", goal="overflow launches to Codex cloud", done="the runner part")
        msg = message("T21", "m1")
        self.read("T21", msg, lines)
        # moved to Codex cloud, the same message started again there
        self.assertEqual((t["engine"], t["cloudProvider"], t["cloud"]), ("codex", "codex", True))
        self.assertEqual(t["overflows"][-1]["from"], "claude")
        self.assertEqual(t["retry"]["counts"]["failover"], 1)
        self.assertEqual(msg.get("overflowFrom"), "claude")
        runner, cfg = self.plan_cfg()
        self.assertTrue(runner.endswith("codex_cloud_runner.py"))
        self.assertEqual(cfg["environment"], "", "Codex picks the environment from the repository's GitHub remote")
        self.assertEqual(cfg["session"], "")

        codex_lines = self.run_planned("ok")
        sent = (self.dir / "stdin.txt").read_text(encoding="utf-8")
        args = json.loads((self.dir / "args.json").read_text(encoding="utf-8"))
        self.assertNotIn("--env", args)
        self.assertIn("--cloud", args)
        # the whole hand-over: why it moved and where it stands, the cloud's first-run handover, the task itself
        self.assertIn("you continue the same thread on codex", sent)
        self.assertIn("GOAL: overflow launches to Codex cloud", sent)
        self.assertIn("done so far: the runner part", sent)
        self.assertIn("You continue board thread T21.", sent)
        self.assertIn("(no answer yet)", sent, "the refusal is no report of the work")
        self.assertIn(TASK, sent)
        self.assertIn(REPO, sent)

        self.read("T21", msg, codex_lines)
        self.assertEqual(msg["state"], "answered", msg.get("answer"))
        self.assertIn("picked it up on codex", msg["answer"])
        self.assertEqual((t["cloudProvider"], t["cloudSid"]), ("codex", "019f0000-0000-7000-8000-00000000c0de"))

    def test_with_about_25_claude_cloud_runs_going_a_new_cloud_thread_starts_on_codex(self):
        for i in range(25):
            thread(f"R{i}", run="running")
        thread("T22")
        thread("T23", cloudSid="session_live", cloudModel="claude-opus-5-5")   # its session goes on: never moved
        runs.start_run("T22", message("T22", "m1"))
        runner, cfg = self.plan_cfg()
        self.assertTrue(runner.endswith("codex_cloud_runner.py"), runner)
        self.assertIn("Claude's cloud is full (25 tasks running)", cfg["text"])
        # a thread that never ran gets no handover: its first message is the whole task, sent once (22 Dec)
        self.assertNotIn("You continue board thread T22.", cfg["text"])
        self.assertEqual(store.state["threads"]["T22"]["engine"], "codex")

        runs.start_run("T23", message("T23", "m2", "go on"))
        runner, cfg = self.plan_cfg()
        self.assertEqual(pathlib.Path(runner).name, "cloud_runner.py")
        self.assertEqual(cfg["session"], "session_live")
        self.assertEqual(store.state["threads"]["T23"]["cloudProvider"], "claude")

    def test_below_the_count_it_stays_on_claude_and_the_runner_may_overflow(self):
        for i in range(10):
            thread(f"R{i}", run="running")
        thread("T24")
        runs.start_run("T24", message("T24", "m1"))
        runner, cfg = self.plan_cfg()
        self.assertEqual(pathlib.Path(runner).name, "cloud_runner.py")
        self.assertTrue(cfg["overflow"])
        self.assertEqual(store.state["threads"]["T24"]["cloudProvider"], "claude")

    def test_codex_cloud_that_cannot_reach_the_repository_makes_the_thread_fall_back_to_claude(self):
        for i in range(25):
            thread(f"R{i}", run="running")
        t = thread("T25")
        msg = message("T25", "m1")
        runs.start_run("T25", msg)
        self.assertEqual(t["cloudProvider"], "codex")
        codex_lines = self.run_planned("noenv")
        self.assertIn("Codex Connector", "".join(codex_lines))

        store.state["threads"]["R0"]["run"] = "idle"           # room on Claude again for the fall-back's own start
        self.read("T25", msg, codex_lines)
        self.assertEqual((t["engine"], t["cloudProvider"]), ("claude", "claude"))
        self.assertEqual(t["overflows"][-1]["to"], "claude")
        self.assertTrue(cloudoverflow.held(t), "no ping-pong: it waits on Claude's cloud as before")
        with store.lock:
            self.assertTrue(cloudoverflow.repo_blocked(REPO))
        runner, cfg = self.plan_cfg()
        self.assertEqual(pathlib.Path(runner).name, "cloud_runner.py")
        self.assertFalse(cfg["overflow"], "back on Claude a busy refusal waits again instead of moving")
        self.assertIn("you continue the same thread on claude", cfg["text"])
        self.assertIn("You continue board thread T25", cfg["text"])
        self.assertIn(TASK, cfg["text"])

        # another thread of the same repository is no longer sent to Codex cloud while it can't be reached there
        store.state["threads"]["R0"]["run"] = "running"
        thread("T26")
        runs.start_run("T26", message("T26", "m2"))
        runner, _ = self.plan_cfg()
        self.assertEqual(pathlib.Path(runner).name, "cloud_runner.py")
        self.assertEqual(store.state["threads"]["T26"]["cloudProvider"], "claude")

    def test_busy_refusals_with_no_other_cloud_are_no_engine_failures(self):
        """Without Codex cloud the refused run waits for its retry; refusals in a row never count as Claude failing
        (continuity's two-failures rule would mark the whole Claude account out, local threads too)."""
        lines = self.busy_claude_run()
        t = thread("T29")
        with mock.patch.dict(os.environ, {"BOARD_CODEX_CLOUD": str(TMP / "no-such-codex")}):
            for n in range(3):
                msg = message("T29", f"m{n}")
                self.read("T29", msg, lines)
                self.assertEqual((msg["state"], msg.get("account")), ("failed", "busy"))
                self.assertEqual((t["engine"], t["cloudProvider"]), ("claude", "claude"))
                self.assertNotIn("failStreak", t)
                self.assertFalse(runs.continuity.is_out("claude"))
                self.assertFalse(runs.continuity.is_out("cloud"))
                store.state["messages"].remove(msg)
                t.pop("limit", None)
        self.assertNotIn("overflows", t)

    def test_only_the_two_subscription_clouds_take_overflow(self):
        self.assertEqual(set(cloudoverflow.OTHER), {"claude", "codex"})
        self.assertEqual(set(cloudoverflow.OTHER.values()), {"claude", "codex"})
        t = thread("T30", engine="pi", cloudProvider="pi")
        self.assertFalse(cloudoverflow.eligible("T30", t))

    def test_a_claude_cloud_thread_that_answers_is_never_moved(self):
        t = thread("T27", cloudSid="session_ok", cloudModel="claude-opus-5-5")
        msg = message("T27", "m1")
        self.read("T27", msg, [json.dumps({"type": "result", "is_error": False, "result": "done: too many tasks at once was the old bug"})])
        self.assertEqual((t["engine"], t["cloudProvider"], msg["state"]), ("claude", "claude", "answered"))
        self.assertNotIn("overflows", t)

    def test_turned_off_in_the_settings_nothing_moves(self):
        config.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        old = config.SETTINGS_FILE.read_text(encoding="utf-8") if config.SETTINGS_FILE.exists() else None
        config.SETTINGS_FILE.write_text(json.dumps({"cloud_overflow": False}), encoding="utf-8")
        try:
            for i in range(30):
                thread(f"R{i}", run="running")
            thread("T28")
            runs.start_run("T28", message("T28", "m1"))
            runner, cfg = self.plan_cfg()
            self.assertEqual(pathlib.Path(runner).name, "cloud_runner.py")
            self.assertFalse(cfg["overflow"])
        finally:
            if old is None:
                config.SETTINGS_FILE.unlink()
            else:
                config.SETTINGS_FILE.write_text(old, encoding="utf-8")


class LocalFirst(unittest.TestCase):
    """Claude cloud full: the local Claude CLI on this host comes before Codex (claude:cloud -> claude:local -> codex)."""
    setUp = Overflow.setUp
    spawn = Overflow.spawn
    plan_cfg = Overflow.plan_cfg
    read = Overflow.read
    busy_claude_run = Overflow.busy_claude_run

    def healthy(self, **over):
        """A local Claude that is signed in, with room on the host; `over` patches single conditions."""
        env = mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", **over.pop("env", {})})
        env.start()
        self.addCleanup(env.stop)
        for name, val in (("memory_short", False), ("local_cap", 4)):
            p = mock.patch.object(runs, name, return_value=over.get(name, val))
            p.start()
            self.addCleanup(p.stop)

    def fill(self, n=25):
        for i in range(n):
            thread(f"R{i}", run="running")

    def start(self, tid="T40"):
        thread(tid)
        runs.start_run(tid, message(tid, "m-" + tid))
        return store.state["threads"][tid], self.plan_cfg()

    def test_a_full_claude_cloud_starts_the_thread_on_local_claude_before_codex(self):
        self.healthy()
        self.fill()
        t, (runner, _) = self.start()
        self.assertFalse(runner.endswith("codex_cloud_runner.py"), runner)
        self.assertNotEqual(pathlib.Path(runner).name, "cloud_runner.py")
        self.assertEqual((t["engine"], bool(t.get("cloud"))), ("claude", False))
        self.assertEqual(t["overflows"][-1]["to"], "claude:local")
        self.assertNotIn("cloudProvider", t)

    def test_only_when_local_claude_is_not_ready_it_spills_to_codex(self):
        cases = {"not signed in": lambda: self.healthy_without_login(),
                 "host memory short": lambda: self.healthy(memory_short=True),
                 "local slots taken": lambda: (self.healthy(local_cap=2), store.procs.update(L1=mock.Mock())),
                 }
        for name, arrange in cases.items():
            with self.subTest(name):
                setUp = self.setUp
                setUp()
                arrange()
                self.fill()
                t, (runner, _) = self.start("T41")
                self.assertTrue(runner.endswith("codex_cloud_runner.py"), runner)
                self.assertEqual(t["overflows"][-1]["to"], "codex")

    def healthy_without_login(self):
        self.healthy()
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            os.environ.pop(k, None)
        home = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(TMP / "no-claude-login")})
        home.start()
        self.addCleanup(home.stop)

    def test_with_neither_local_claude_nor_codex_the_thread_waits_on_claude_cloud(self):
        self.healthy(memory_short=True)
        self.fill()
        thread("T42")
        with mock.patch.dict(os.environ, {"BOARD_CODEX_CLOUD": str(TMP / "no-such-codex")}):
            self.assertFalse(cloudoverflow.before_start("T42", message("T42", "m42")))
        t = store.state["threads"]["T42"]
        self.assertEqual((t["cloudProvider"], t["cloud"], t["engine"]), ("claude", True, "claude"))
        self.assertNotIn("overflows", t)

    def test_below_the_cap_nothing_moves_even_with_a_healthy_local_claude(self):
        self.healthy()
        self.fill(10)
        _, (runner, cfg) = self.start("T43")
        self.assertEqual(pathlib.Path(runner).name, "cloud_runner.py")
        self.assertTrue(cfg["overflow"])

    def test_a_busy_refusal_goes_to_local_claude_first_and_the_same_message_is_queued(self):
        self.healthy()
        lines = self.busy_claude_run()
        t = thread("T44", goal="busy", done="part one")
        msg = message("T44", "m44")
        self.read("T44", msg, lines)
        self.assertEqual((t["engine"], bool(t.get("cloud"))), ("claude", False))
        self.assertEqual(t["overflows"][-1]["to"], "claude:local")
        self.assertEqual(msg.get("overflowFrom"), "claude")
        self.assertFalse(self.plan_cfg()[0].endswith(("codex_cloud_runner.py", "cloud_runner.py")))
        self.assertEqual(t["done"], "part one")

    def test_a_busy_refusal_goes_to_codex_when_local_claude_is_not_ready(self):
        self.healthy(memory_short=True)
        lines = self.busy_claude_run()
        t = thread("T45")
        self.read("T45", message("T45", "m45"), lines)
        self.assertEqual((t["engine"], t["cloud"]), ("codex", True))
        self.assertEqual(t["overflows"][-1]["to"], "codex")

    def test_the_run_json_flag_is_on_when_local_claude_is_ready_even_without_codex(self):
        self.healthy()
        t = thread("T46")
        with mock.patch.dict(os.environ, {"BOARD_CODEX_CLOUD": str(TMP / "no-such-codex")}):
            self.assertTrue(cloudoverflow.allowed("T46", t))
            self.healthy(memory_short=True)
            self.assertFalse(cloudoverflow.allowed("T46", t), "neither local Claude nor Codex: the runner waits as before")

    def test_the_priority_is_configurable(self):
        self.assertEqual(cloudoverflow.order(), ["claude:cloud", "claude:local", "codex"])
        cfgs = {"default": ({}, ["claude:cloud", "claude:local", "codex"]),
                "junk and repeats dropped": ({"order": ["codex", "nope", "codex", "claude:cloud"]}, ["claude:cloud", "codex"]),
                "not a list": ({"order": "codex"}, ["claude:cloud", "claude:local", "codex"])}
        for name, (raw, want) in cfgs.items():
            with self.subTest(name), mock.patch.object(config, "setting", side_effect=lambda k, d=None, raw=raw: raw if k == "cloud_overflow" else d):
                self.assertEqual(cloudoverflow.order(), want)

    def test_a_claude_account_that_is_out_is_no_local_fallback(self):
        self.healthy()
        self.assertTrue(cloudoverflow.local_ready())
        with store.lock:
            store.state.setdefault("accounts", {})[continuity.account("claude")] = {"until": "2999-01-01T00:00:00Z"}
        try:
            self.assertFalse(cloudoverflow.local_ready())
        finally:
            store.state["accounts"].clear()

    def test_codex_first_order_and_local_left_out_of_it_are_followed(self):
        t = {"id": "T47"}
        for raw, want in ((["claude:cloud", "codex", "claude:local"], "codex"), (["claude:cloud", "codex"], "codex"),
                          (["claude:cloud", "claude:local"], "claude:local"), (["claude:cloud"], "")):
            with self.subTest(raw), mock.patch.object(config, "setting", side_effect=lambda k, d=None, raw=raw: {"order": raw} if k == "cloud_overflow" else d):
                self.assertEqual(cloudoverflow.next_step(t, True, True), want)
        with mock.patch.object(config, "setting", side_effect=lambda k, d=None: {"order": ["claude:cloud", "codex"]} if k == "cloud_overflow" else d):
            self.assertEqual(cloudoverflow.next_step(t, True, False), "codex")
            self.assertEqual(cloudoverflow.next_step(t, False, True), "", "local is not in this order: the thread waits")
        self.assertEqual(cloudoverflow.next_step(t, False, False), "")
        self.assertEqual(cloudoverflow.next_step(t, True, False, blocked=True), "")

    def test_local_readiness_never_holds_the_lock_while_it_reads_the_host(self):
        self.healthy()
        seen = []

        def short():
            seen.append(store.lock._is_owned())         # an RLock: is this thread holding it now
            return False
        with mock.patch.object(runs, "memory_short", short):
            self.assertTrue(cloudoverflow.local_ready())
        self.assertEqual(seen, [False])


class CodexReady(unittest.TestCase):
    def test_the_stand_in_client_counts_as_codex_cloud(self):
        with mock.patch.dict(os.environ, {"BOARD_CODEX_CLOUD": CODEX_EXEC}):
            self.assertEqual(codex_cloud.missing(), "")
            self.assertTrue(cloud.available("codex"))


if __name__ == "__main__":
    unittest.main()

"""Cloud threads with their own environment and skills: the environment id a thread names, the skills check before
its task goes in, and session creations spaced out under the cloud's rate limit. No model and no cloud are called.
Run:  python -I tests\\test_cloud_skills.py
"""
import datetime
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-skills-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import cloud, config, continuity, runs, store, web
import cloud_runner
assert config.DATA == TMP, "tests must never touch the real data folder"

PLUGIN = HERE / "tests" / "fixtures" / "core-plugin"       # the head of core's review-work SKILL.md, as published
REVIEW_WORK_FIRST = "You are a quality gate between claims and reality."
ENV = "env_01CoreSkillsPreinstalled"


def thread(tid="T5", **kw):
    t = {"id": tid, "title": "move the store", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP)}
    t.update(kw)
    store.state.setdefault("threads", {})[tid] = t
    return t


class FakeRequest(web.H):
    def _browser(self):
        return True

    def __init__(self, path, body, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if not agent:                                   # the user's page; an agent comes without the cookie
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, agent=""):
    r = FakeRequest(path, body, agent)
    r.do_POST()
    return r.out


class TheEnvironment(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        store.save_and_push = lambda *a, **k: None

    def test_the_default_environment_until_a_thread_names_another(self):
        t = thread(cloud=True)
        self.assertEqual(cloud.env_id(t), cloud.ENV_ID)
        self.assertEqual(cloud.set_cloud("T5", True, env=ENV), "")
        self.assertEqual(cloud.env_id(t), ENV)
        with mock.patch.object(cloud, "repos", return_value=["https://github.com/o/r"]):
            self.assertEqual(cloud.run_config("T5", t, "go")["env_id"], ENV)
        self.assertEqual(cloud.set_cloud("T5", True, env=""), "")      # back to the default
        self.assertNotIn("cloudEnv", t)

    def test_a_badly_shaped_id_or_skill_is_refused(self):
        t = thread()
        for env in ("env_", "prod", "env_01abc; rm -rf", "env_" + "a" * 70, 5):
            self.assertIn("environment id", cloud.set_cloud("T5", True, env=env), env)
        self.assertIn("skill plugins", cloud.set_cloud("T5", True, skill_list=["evil"]))
        self.assertIn("skill plugins", cloud.set_cloud("T5", True, skill_list="core"))  # type: ignore[arg-type]
        self.assertNotIn("cloud", t)

    def test_a_new_environment_or_model_gets_a_new_session(self):
        t = thread(cloud=True, cloudSid="session_1", cloudModel=cloud.MODEL)
        self.assertEqual(cloud.session(t), "session_1")                 # made before environments were noted
        t["cloudEnv"] = ENV
        self.assertEqual(cloud.session(t), "")
        t["cloudSessionEnv"] = ENV
        self.assertEqual(cloud.session(t), "session_1")

    def test_the_session_keeps_the_environment_it_was_made_in(self):
        thread(cloud=True, cloudEnv=ENV, run="running")
        msg = {"id": "m1", "thread": "T5", "text": "go", "state": "running", "at": store.now()}
        store.state["messages"] = [msg]
        lines = [{"type": "board.cloud", "session": "session_2", "url": "u", "trigger": "trig", "model": "m", "env": ENV},
                 {"type": "result", "is_error": False, "result": "done", "total_cost_usd": 0.0}]
        log_file = TMP / "T5-env.jsonl"
        log_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, 0, log_file)
        self.assertEqual(store.state["threads"]["T5"]["cloudSessionEnv"], ENV)

    def test_back_on_this_pc_forgets_environment_and_skills(self):
        t = thread(cloud=True, cloudEnv=ENV, cloudSkills=["core"], cloudSessionEnv=ENV, cloudSid="s")
        self.assertEqual(cloud.set_cloud("T5", False), "")
        for k in ("cloudEnv", "cloudSkills", "cloudSessionEnv", "cloudSid"):
            self.assertNotIn(k, t)
        self.assertIn("cloudEnv", cloud.KEYS)
        self.assertIs(continuity.cloud, cloud)                         # the failover forgets the same keys

    def test_the_orchestrator_sets_them_through_the_cloud_api(self):
        t = thread()
        code, out = post("/api/threads/cloud", {"thread": "T5", "cloud": True, "env": ENV, "skills": ["core"]})
        self.assertEqual(code, 200, out)
        self.assertEqual((t["cloudEnv"], t["cloudSkills"]), (ENV, ["core"]))
        code, out = post("/api/threads/cloud", {"thread": "T5", "cloud": True, "env": "nope"})
        self.assertEqual(code, 400)
        self.assertIn("environment id", out["error"])
        self.assertEqual(post("/api/threads/cloud", {"thread": "T5", "cloud": True, "skills": ["x"]})[0], 400)

    def test_and_through_the_new_thread_api(self):
        # CI has no claude program: the engine counts as available
        with mock.patch.object(runs, "start_run"), mock.patch.object(web.agents, "pick_engine", return_value=("claude", "", "")):
            code, out = post("/api/threads/new", {"cwd": str(TMP), "first_message": "build it", "engine": "claude",
                                                  "cloud": True, "cloud_env": ENV, "skills": ["core"]})
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual((t["cloud"], t["cloudEnv"], t["cloudSkills"]), (True, ENV, ["core"]))
        with mock.patch.object(web.agents, "pick_engine", return_value=("claude", "", "")):
            code, out = post("/api/threads/new", {"cwd": str(TMP), "first_message": "x", "engine": "claude",
                                                  "cloud": True, "cloud_env": "env_bad!"})
        self.assertEqual(code, 400)


    def test_only_the_orchestrator_picks_environment_or_skills_for_a_new_cloud_thread(self):
        ask = {"cwd": str(TMP), "first_message": "build it", "engine": "claude", "cloud": True, "cloud_env": ENV}
        with mock.patch.object(runs, "start_run"), mock.patch.object(web.agents, "pick_engine", return_value=("claude", "", "")):
            code, out = post("/api/threads/new", ask, agent="T7")
            self.assertEqual(code, 403, out)
            code, out = post("/api/threads/new", {**ask, "cloud_env": None, "skills": ["core"]}, agent="T7")
            self.assertEqual(code, 403, out)
            self.assertEqual(len(store.state["threads"]), 0)
            code, out = post("/api/threads/new", ask, agent="ORCH")
            self.assertEqual(code, 200, out)
            self.assertEqual(store.state["threads"][out["thread"]]["cloudEnv"], ENV)

    def test_no_agent_but_the_orchestrator_changes_a_threads_cloud_settings(self):
        t = thread()
        code, _ = post("/api/threads/cloud", {"thread": "T5", "cloud": True, "env": ENV, "skills": ["core"]}, agent="T5")
        self.assertEqual(code, 403)
        self.assertNotIn("cloudEnv", t)
        code, out = post("/api/threads/cloud", {"thread": "T5", "cloud": True, "env": ENV}, agent="ORCH")
        self.assertEqual(code, 200, out)
        self.assertEqual(t["cloudEnv"], ENV)


class TheExpectedSentence(unittest.TestCase):
    def test_the_first_sentence_of_review_work_from_the_plugin_source(self):
        with mock.patch.dict(os.environ, {"BOARD_CORE_PLUGIN": str(PLUGIN)}):
            self.assertEqual(cloud.skill_check({"cloudSkills": ["core"]}),
                             {"skill": "core:review-work", "expect": REVIEW_WORK_FIRST, "also": []})
        self.assertIsNone(cloud.skill_check({}))

    def test_headings_and_front_matter_are_skipped(self):
        self.assertEqual(cloud.first_sentence("---\r\nname: x\r\n---\r\n\r\n# Title\r\n\r\nOne line\r\nwrapped. Two."),
                         "One line wrapped.")

    def test_the_newest_installed_version_when_no_source_is_named(self):
        home = TMP / "home"
        for v in ("5.3.0", "5.10.0", "5.4.0"):
            d = home / ".claude" / "plugins" / "cache" / "core-skillplane" / "core" / v / "skills"
            d.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"BOARD_CORE_PLUGIN": ""}), mock.patch.object(pathlib.Path, "home", return_value=home):
            self.assertEqual([p.name for p in cloud.plugin_dirs()], ["5.10.0", "5.4.0", "5.3.0"])
        with mock.patch.dict(os.environ, {"BOARD_CORE_PLUGIN": str(PLUGIN)}), mock.patch.object(pathlib.Path, "home", return_value=home):
            self.assertEqual(cloud.plugin_dirs(), [PLUGIN])          # a pinned source stands alone

    def test_every_installed_versions_sentence_is_accepted(self):
        """The environment's plugin may be another version than this PC's newest: each local version's sentence passes,
        the newest is the one named."""
        home = TMP / "home-versions"
        for v, first in (("6.0.0", REVIEW_WORK_FIRST), ("7.0.1", "You check claims against evidence."),
                         ("6.1.0", REVIEW_WORK_FIRST)):
            d = home / ".claude" / "plugins" / "cache" / "core-skillplane" / "core" / v / "skills" / "review-work"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---{chr(10)}name: review-work{chr(10)}---{chr(10)}{chr(10)}{first} More.{chr(10)}",
                                        encoding="utf-8")
        with mock.patch.dict(os.environ, {"BOARD_CORE_PLUGIN": ""}), mock.patch.object(pathlib.Path, "home", return_value=home):
            check = cloud.skill_check({"cloudSkills": ["core"]})
        self.assertEqual(check, {"skill": "core:review-work", "expect": "You check claims against evidence.",
                                 "also": [REVIEW_WORK_FIRST]})
        turn = cloud_runner.log_lines(log(("tool_use Skill", "{}"), ("assistant", REVIEW_WORK_FIRST),
                                          ("result", "success — " + REVIEW_WORK_FIRST)))
        self.assertEqual(cloud_runner.skills_loaded(check, turn), "")
        self.assertIn("did not hold", cloud_runner.skills_loaded({**check, "also": []}, turn))

    def test_the_fixture_is_the_sentence_the_board_reads(self):
        """REVIEW_WORK_FIRST is what the board takes from the plugin source, not a copy that could drift from it."""
        sentence = cloud.first_sentence((PLUGIN / "skills" / "review-work" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(sentence, REVIEW_WORK_FIRST)

    def test_no_plugin_here_leaves_nothing_to_expect(self):
        with mock.patch.dict(os.environ, {"BOARD_CORE_PLUGIN": str(TMP / "missing")}):
            self.assertEqual(cloud.skill_check({"cloudSkills": ["core"]})["expect"], "")  # type: ignore[index]


def log(*turn):
    """A get_run_log answer whose session's first turn is `turn` (kind, text) pairs, ended by a result."""
    lines = [f"[2026-12-11T16:22:{10 + i:02d}.000000Z] {k}: {x}" for i, (k, x) in enumerate(turn)]
    return ('HTTP 200\n{"session_id":"cse_1","next_cursor":null}\n\n'
            "[2026-12-11T16:22:01.000000Z] user: Call the Skill tool once\n" + "\n".join(lines) + "\n")


TASK_LOG = """
[2026-12-11T16:26:01.000000Z] user: carry on
[2026-12-11T16:26:04.000000Z] assistant: Pushed feat/x.
[2026-12-11T16:26:05.000000Z] result: success is_error=false turns=3 duration=3s — Pushed feat/x.
"""


class TheRunner(unittest.TestCase):
    def run_main(self, cfg, answers):
        out, sent, slept = [], [], []
        path = TMP / "run.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")

        class Done(Exception):
            pass

        def fake_finish(text, error=False):
            out.append({"type": "result", "result": text, "is_error": error})
            raise Done()
        with mock.patch.object(cloud_runner, "remote", lambda claude, inp, timeout=240: answers[inp["action"]](inp)), \
                mock.patch.object(cloud_runner, "send", lambda c, sid, text: sent.append((sid, text))), \
                mock.patch.object(cloud_runner, "emit", out.append), mock.patch.object(cloud_runner, "finish", fake_finish), \
                mock.patch.object(cloud_runner.time, "sleep", slept.append), mock.patch.object(sys, "argv", ["x", str(path)]):
            with mock.patch.object(cloud_runner.datetime, "datetime", wraps=cloud_runner.datetime.datetime) as dt:
                dt.now.return_value = cloud_runner.datetime.datetime(2026, 12, 11, 16, 25, 0, tzinfo=cloud_runner.datetime.timezone.utc)
                try:
                    cloud_runner.main()
                except Done:
                    pass
        return out, sent, slept

    def cfg(self, **kw):
        c = {"claude": "claude", "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": ENV,
             "text": "carry on", "session": "", "poll": 1,
             "skills_check": {"skill": "core:review-work", "expect": REVIEW_WORK_FIRST}}
        c.update(kw)
        return c

    def answers(self, first_turn, made=None):
        reads = []

        def get_log(i):
            reads.append(1)
            return first_turn if len(reads) == 1 else first_turn + TASK_LOG

        def create(inp):
            if made is not None:
                made.append(json.loads(json.dumps(inp["body"])))
            return 'HTTP 200\n{"trigger":{"id":"trig_9"}}\n'
        return {"create": create, "get_run_log": get_log,
                "list_runs": lambda i: 'HTTP 200\n{"data":[{"id":"cse_1","url":"https://claude.ai/code/session_1"}]}'}

    def test_one_skill_call_and_the_sentence_pass_and_the_task_goes_in(self):
        made: list = []
        turn = log(("tool_use Skill", '{"skill":"core:review-work"}'), ("assistant", REVIEW_WORK_FIRST),
                   ("result", "success is_error=false turns=2 duration=2s — " + REVIEW_WORK_FIRST))
        out, sent, _ = self.run_main(self.cfg(), self.answers(turn, made))
        ccr = made[0]["job_config"]["ccr"]
        self.assertEqual(ccr["environment_id"], ENV)
        self.assertEqual(ccr["events"][0]["data"]["message"]["content"],
                         "Call the Skill tool once with skill core:review-work, use no other tool, then reply with the "
                         "first sentence of its body.")
        self.assertIn("Skill", ccr["session_context"]["allowed_tools"])
        self.assertEqual([(sid, t.split(cloud_runner.USAGE_STEP[:20])[0]) for sid, t in sent], [("session_1", "carry on")])
        board_cloud = next(e for e in out if e.get("type") == "board.cloud")
        self.assertEqual(board_cloud["env"], ENV)
        self.assertFalse(out[-1]["is_error"])

    def failed(self, turn):
        out, sent, _ = self.run_main(self.cfg(), self.answers(turn))
        self.assertEqual(sent, [], "the task must not be sent")
        self.assertEqual((out[-1]["result"], out[-1]["is_error"]), ("core skills did not load", True))
        self.assertFalse(any(e.get("type") == "board.cloud" for e in out))   # never kept as the thread's session
        return json.dumps(out)

    def test_an_unknown_skill_fails_before_the_task(self):
        said = self.failed(log(("tool_use Skill", '{"skill":"core:review-work"}'),
                               ("assistant", "Unknown skill: core:review-work"), ("result", "success — Unknown skill")))
        self.assertIn("did not hold", said)

    def test_reading_the_file_by_hand_fails_even_with_the_sentence(self):
        said = self.failed(log(("tool_use Skill", "{}"), ("tool_use Read", '{"file_path":"SKILL.md"}'),
                               ("assistant", REVIEW_WORK_FIRST), ("result", "success — " + REVIEW_WORK_FIRST)))
        self.assertIn("Skill, Read", said)

    def test_no_tool_call_fails(self):
        self.failed(log(("assistant", REVIEW_WORK_FIRST), ("result", "success — " + REVIEW_WORK_FIRST)))

    def test_another_tool_fails(self):
        self.failed(log(("tool_use Bash", '{"command":"cat SKILL.md"}'), ("assistant", REVIEW_WORK_FIRST),
                        ("result", "success — " + REVIEW_WORK_FIRST)))

    def test_no_expected_sentence_fails_before_any_session_is_made(self):
        answers = {"create": lambda i: self.fail("no session without a sentence to check")}
        out, sent, _ = self.run_main(self.cfg(skills_check={"skill": "core:review-work", "expect": ""}), answers)
        self.assertEqual((out[-1]["result"], out[-1]["is_error"], sent), ("core skills did not load", True, []))

    def test_a_thread_without_skills_keeps_the_ready_opener(self):
        made: list = []
        ready = log(("assistant", "ready."), ("result", "success — ready."))
        _out, sent, _ = self.run_main(self.cfg(skills_check=None), self.answers(ready, made))
        ccr = made[0]["job_config"]["ccr"]
        self.assertIn("reply with exactly: ready", ccr["events"][0]["data"]["message"]["content"])
        self.assertNotIn("Skill", ccr["session_context"]["allowed_tools"])
        self.assertEqual([(sid, t.split(cloud_runner.USAGE_STEP[:20])[0]) for sid, t in sent], [("session_1", "carry on")])


class TheLaunches(unittest.TestCase):
    def setUp(self):
        self.file = str(TMP / f"launches-{self._testMethodName}.json")
        self.clock = [1000.0]
        self.slept: list[float] = []

        def sleep(s):
            self.slept.append(s)
            self.clock[0] += s
        self.printed: list[dict] = []
        for name, fn in (("clock", lambda: self.clock[0]), ("nap", sleep), ("emit", self.printed.append)):
            p = mock.patch.object(cloud_runner, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def test_two_launches_are_spaced_by_the_gap(self):
        cloud_runner.launch_slot(self.file)
        self.assertEqual(self.slept, [])
        cloud_runner.launch_slot(self.file)
        self.assertEqual(self.slept, [cloud_runner.LAUNCH_GAP])
        self.assertFalse(os.path.exists(self.file + ".lock"))

    def test_a_429_waits_the_seconds_it_names_then_tries_again(self):
        calls = []

        def remote(claude, inp, timeout=240):
            calls.append(self.clock[0])
            if len(calls) == 1:
                return 'HTTP 429\n{"error":{"message":"Trigger creation rate limit reached. Try again in 42s"}}'
            return 'HTTP 200\n{"trigger":{"id":"trig_2"}}'
        body: dict = {"run_once_at": "x"}
        with mock.patch.object(cloud_runner, "remote", remote), mock.patch.object(cloud_runner, "emit"):
            made = cloud_runner.create({"claude": "c", "launch_file": self.file}, body)
        self.assertEqual(made["trigger"]["id"], "trig_2")
        self.assertGreaterEqual(calls[1] - calls[0], 43)
        self.assertNotEqual(body["run_once_at"], "x")             # still ahead when the create finally goes in
        # every other run of the board waits for it too
        before = self.clock[0]
        cloud_runner.rate_limited(self.file, 100)
        cloud_runner.launch_slot(self.file)
        self.assertGreaterEqual(self.clock[0] - before, 100)

    def test_run_once_at_is_ahead_when_a_long_slot_wait_ends(self):
        wall = lambda: datetime.datetime.fromtimestamp(self.clock[0], datetime.UTC)
        sent = []

        def remote(claude, inp, timeout=240):
            sent.append((inp["body"]["run_once_at"], wall()))
            return 'HTTP 200\n{"trigger":{"id":"t"}}'
        body = {"run_once_at": cloud_runner.run_at()}
        cloud_runner.rate_limited(self.file, 200)                 # the slot makes this launch wait 200 s
        with mock.patch.object(cloud_runner, "remote", remote), mock.patch.object(cloud_runner, "now_utc", wall), \
                mock.patch.object(cloud_runner, "emit"):
            cloud_runner.create({"claude": "c", "launch_file": self.file}, body)
        self.assertGreaterEqual(sum(self.slept), 200)
        at = datetime.datetime.strptime(sent[0][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
        self.assertGreater(at, sent[0][1])                        # not the 90 s ahead of before the wait
        self.assertGreaterEqual((at - sent[0][1]).total_seconds(), cloud_runner.RUN_AHEAD - 1)

    def test_run_once_at_is_ahead_after_every_try_of_a_refused_create(self):
        wall = lambda: datetime.datetime.fromtimestamp(self.clock[0], datetime.UTC)
        sent = []
        answers = iter(["HTTP 429\nTrigger creation rate limit reached. Try again in 300s",
                        'HTTP 200\n{"trigger":{"id":"t"}}'])

        def remote(claude, inp, timeout=240):
            sent.append((inp["body"]["run_once_at"], wall()))
            return next(answers)
        with mock.patch.object(cloud_runner, "remote", remote), mock.patch.object(cloud_runner, "now_utc", wall), \
                mock.patch.object(cloud_runner, "emit"):
            cloud_runner.create({"claude": "c", "launch_file": self.file}, {})
        self.assertEqual(len(sent), 2)
        for sent_at, now in sent:
            at = datetime.datetime.strptime(sent_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
            self.assertGreaterEqual((at - now).total_seconds(), cloud_runner.RUN_AHEAD - 1)

    def test_waiting_for_a_slot_prints_a_sign_of_life_every_beat(self):
        out = []
        cloud_runner.rate_limited(self.file, 400)                 # a wait far longer than any quiet limit's beat
        with mock.patch.object(cloud_runner, "emit", out.append):
            cloud_runner.launch_slot(self.file)
        self.assertGreaterEqual(sum(self.slept), 400)
        self.assertLessEqual(max(self.slept), cloud_runner.WAIT_BEAT)       # never one long silent sleep
        self.assertEqual(len(out), len(self.slept))                         # a line after every nap
        self.assertTrue(all(ev["type"] == "board.alive" for ev in out))

    def test_no_wait_no_line(self):
        out = []
        with mock.patch.object(cloud_runner, "emit", out.append):
            cloud_runner.launch_slot(self.file)
        self.assertEqual((self.slept, out), ([], []))

    def test_a_slot_wait_is_never_silence_to_the_boards_watchdog(self):
        """The watchdog closes a run after STALL_QUIET without log growth: the longest wait the runner can make (the
        longest 429 wait) must give a line at least that often."""
        self.assertLess(cloud_runner.WAIT_BEAT * 2, runs.STALL_QUIET)

    def test_a_dead_run_never_holds_its_place(self):
        a, b, c = "a", "b", "c"
        cloud_runner.launch_slot(self.file)                       # the previous launch: the gap starts now
        waits = {t: cloud_runner.launch_turn(self.file, t) for t in (a, b, c)}
        self.assertEqual(waits[a], cloud_runner.LAUNCH_GAP)
        self.assertEqual(waits[c], 3 * cloud_runner.LAUNCH_GAP)
        self.clock[0] += cloud_runner.WAIT_BEAT                   # a is closed by the board and polls no more
        cloud_runner.launch_turn(self.file, b)
        cloud_runner.launch_turn(self.file, c)
        self.clock[0] += cloud_runner.QUEUE_STALE
        cloud_runner.launch_turn(self.file, c)                    # c renews, a does not
        self.assertEqual(cloud_runner.launch_turn(self.file, b), 0)       # b goes first, a's place was dropped
        self.assertEqual(cloud_runner.launch_turn(self.file, c), cloud_runner.LAUNCH_GAP)

    def test_the_old_reservations_never_block_the_queue(self):
        with open(self.file, "w", encoding="utf-8") as f:
            json.dump({"next": self.clock[0] + 56 * 60}, f)       # what the board's file held at 17:07
        cloud_runner.launch_slot(self.file)
        self.assertEqual(self.slept, [])
        self.assertNotIn("next", json.load(open(self.file, encoding="utf-8")))

    def test_a_full_queue_fails_at_once_and_says_so(self):
        cloud_runner.launch_slot(self.file)                       # the gap after a launch makes the others wait
        for i in range(cloud_runner.QUEUE_MAX):
            cloud_runner.launch_turn(self.file, f"run{i}")
        with self.assertRaisesRegex(cloud_runner.LaunchQueueFull, "launch queue full"):
            cloud_runner.launch_turn(self.file, "late")
        self.assertEqual(len(json.load(open(self.file, encoding="utf-8"))["queue"]), cloud_runner.QUEUE_MAX)
        # the whole queue drains inside the board's silence limit
        self.assertLess(cloud_runner.QUEUE_MAX * cloud_runner.LAUNCH_GAP, runs.STALL_QUIET)

    def test_sixty_queued_launches_with_closed_runs_drain(self):
        """60 cloud threads start at once. The board closes a run after 15 quiet minutes and starts it again: here a
        closed run stops polling, and the restart is a new run 5 minutes later. The queue never grows past QUEUE_MAX,
        no place is held by a dead run, and every thread gets its session."""
        gap = cloud_runner.LAUNCH_GAP
        cloud_runner.launch_slot(self.file)                       # the file is in use already
        todo = {f"T{i}": 0.0 for i in range(60)}                 # thread -> when its (next) run starts
        live: dict[str, str] = {}                                 # token -> its thread
        poll: dict[str, float] = {}                              # token -> its next poll
        created: list[str] = []
        refused = closed = starts = 0
        crash = {f"T{i}" for i in range(0, 60, 4)}               # these runs are killed right after queueing, once
        longest = 0
        for _ in range(60 * 60):                                 # one tick = 10 s
            self.clock[0] += 10
            now = self.clock[0]
            for thread, at in sorted(todo.items()):
                if at <= now:
                    starts += 1
                    del todo[thread]
                    token = f"{thread}#{starts}"
                    try:
                        wait = cloud_runner.launch_turn(self.file, token)
                    except cloud_runner.LaunchQueueFull:
                        refused += 1
                        todo[thread] = now + 300                 # the board starts it again later
                        continue
                    if thread in crash:                          # killed while it waits: it never polls again
                        crash.discard(thread)
                        todo[thread] = now + 300
                        closed += 1
                        continue
                    if wait <= 0:
                        created.append(thread)
                    else:
                        live[token] = thread
                        poll[token] = now + min(cloud_runner.WAIT_BEAT, wait)
            for token in list(live):
                thread = live[token]
                if poll[token] > now:
                    continue
                wait = cloud_runner.launch_turn(self.file, token)    # a waiting run polls, and prints a sign of life
                if wait <= 0:
                    created.append(thread)
                    del live[token]
                else:
                    poll[token] = now + min(cloud_runner.WAIT_BEAT, max(wait, 1.0))
            longest = max(longest, len(json.load(open(self.file, encoding="utf-8"))["queue"]))
            if len(created) == 60:
                break
        self.assertEqual(sorted(created, key=lambda t: int(t[1:])), [f"T{i}" for i in range(60)])
        self.assertLessEqual(longest, cloud_runner.QUEUE_MAX)
        self.assertGreater(refused, 0)                            # the queue really was full
        self.assertEqual(closed, 15)
        self.assertEqual(json.load(open(self.file, encoding="utf-8"))["queue"], [])
        # the work was done inside the time 60 launches take, plus the dead runs' places that went stale
        self.assertLess(self.clock[0] - 1000.0, 60 * gap + 20 * 300)

    def test_a_named_wait_is_capped(self):
        answers = iter(["HTTP 429\nTrigger creation rate limit reached. Try again in 999999s",
                        'HTTP 200\n{"trigger":{"id":"t"}}'])
        with mock.patch.object(cloud_runner, "remote", lambda *a, **k: next(answers)), \
                mock.patch.object(cloud_runner, "emit"):
            cloud_runner.create({"claude": "c", "launch_file": self.file}, {})
        self.assertLessEqual(max(self.slept), cloud_runner.MAX_WAIT)

    def test_a_429_without_seconds_backs_off_and_gives_up_at_last(self):
        with mock.patch.object(cloud_runner, "remote", lambda *a, **k: "HTTP 429\nToo many"), \
                mock.patch.object(cloud_runner, "emit"):
            with self.assertRaises(RuntimeError) as e:
                cloud_runner.create({"claude": "c", "launch_file": self.file}, {})
        self.assertIn("rate limit", str(e.exception))
        self.assertIn(30, self.slept)

    def test_other_errors_are_not_retried(self):
        with mock.patch.object(cloud_runner, "remote", lambda *a, **k: "HTTP 400\nbad body"):
            with self.assertRaises(RuntimeError):
                cloud_runner.create({"claude": "c", "launch_file": self.file}, {})

    def test_a_stale_lock_never_blocks(self):
        open(self.file + ".lock", "w").close()
        os.utime(self.file + ".lock", (0, 0))
        cloud_runner.launch_slot(self.file)
        self.assertFalse(os.path.exists(self.file + ".lock"))

    def test_the_board_gives_every_run_the_same_launch_file(self):
        t = thread(cloud=True)
        with mock.patch.object(cloud, "repos", return_value=["https://github.com/o/r"]):
            self.assertEqual(cloud.run_config("T5", t, "go")["launch_file"], str(TMP / "cloud-launches.json"))


if __name__ == "__main__":
    unittest.main()

"""The user's yes is remembered: a firm yes of any length covers what was asked, a command the user allowed is not
asked again, a yes for this PC's setup or keys holds for the thread, and the engines every thread shares are
restarted by one thread at a time. Fake inputs only: no engine and no command is ever run.
Run:  python -I tests\\test_remembered_yes.py
"""
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-remembered-yes-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, grants, permissions, policy, steps, store
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

# harmless marker commands, put into kinds by the test policy's own patterns: nothing real is ever named or run
SETUP = "marker-setup-step"
KEYS = "marker-keys-step"
DEPLOY = "marker-deploy-step"
PUBLISH = "marker-publish-step"
MERGE = "marker-merge-step"
RESTART = "marker-engine-restart"
ORCH_RESTART = "marker-engine-stop"
POLICY = {"preset": "balanced",
          "classes": {"machine-setup": "user", "change-credentials": "user", "production": "user", "publish": "user",
                      "merge-pr": "user", "provision": "orchestrator"},
          "commands": {"machine-setup": ["marker-setup-step", "marker-engine-restart"],
                       "change-credentials": ["marker-keys-step"], "production": ["marker-deploy-step"],
                       "publish": ["marker-publish-step"], "merge-pr": ["marker-merge-step"],
                       "provision": ["marker-engine-stop"]}}
ENGINE_STEP = (re.compile(r"(?i)\bmarker-engine-(restart|stop)\b"), "restarted the test engine")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = json.loads(json.dumps(POLICY))
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        steps._count.clear()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True   # routing tests: the request-file gate has its own (test_agent_boundaries)
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        self.replies: list[str] = []
        self.engine_calls: list[str] = []
        decider.ENGINE = self.fake_engine
        permissions.ENGINE_STEPS.append(ENGINE_STEP)       # the seam: a marker stands in for a real engine restart
        for tid in ("T1", "T2", "T3"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "set up the test server",
                                           "cwd": str(TMP), "driver": "board", "status": "working", "run": "running",
                                           "options": [], "needs": "", "runId": "r1"}
        self.t = store.state["threads"]["T1"]

    def tearDown(self):
        policy.FORCED = None
        permissions.ENGINE_STEPS.remove(ENGINE_STEP)

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return (self.replies.pop(0) if self.replies else ""), {"secs": 0.1}

    def force(self, **limits):
        policy.FORCED = dict(json.loads(json.dumps(POLICY)), limits=limits)

    def request(self, command, tid="T1", run="r1"):
        rid = f"{len(store.state['permissions']) + len(list(config.PENDING.glob('*'))) + 1:012x}"
        req = {"id": rid, "thread": tid, "run": run, "tool": "Bash", "at": stamp(),
               "input": {"command": command}, "proof_sha256": "x" * 64}
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps(req), encoding="utf-8")
        return f

    def take(self, command, tid="T1", run="r1"):
        what = permissions.take(self.request(command, tid, run))
        return what, store.state["permissions"][-1]

    def answer(self, req, allow):
        """What the page's answer to a card does (web.py, /api/permission), without the web server."""
        t = store.state["threads"][req["thread"]]
        req["state"] = "allowed" if allow else "denied"
        if allow:
            if (req.get("policy") or {}).get("classes"):
                grants.card_allowed(t, req["policy"]["classes"], str(req.get("run") or ""))
            permissions.engine_step_ran(req)
        else:
            grants.card_refused(t, list((req.get("policy") or {}).get("classes") or []), permissions.step_text(req),
                                str(req.get("run") or ""), "", str(req.get("tool") or ""))


class FirmYes(Base):
    def test_a_long_firm_yes_covers_what_was_asked(self):
        # 5 Dec: a long answer starting with "Yes:" gave nothing, and the step it said yes to got a card
        self.t["askedClasses"] = ["machine-setup"]
        text = ("Yes: restart the engine once now. Afterwards check that every container came back and that the "
                "health page answers, then confirm in one line what you saw and what is still open.")
        self.assertEqual(grants.user_spoke(self.t, text), ["machine-setup"])
        self.assertEqual(grants.current(self.t).get("machine-setup"), "user")

    def test_a_short_yes_still_counts_and_a_question_back_still_does_not(self):
        self.t["askedClasses"] = ["publish"]
        self.assertEqual(grants.user_spoke(self.t, "ok"), ["publish"])
        grants.closed(self.t)
        self.t["askedClasses"] = ["publish"]
        self.assertEqual(grants.user_spoke(self.t, "ok, but what does it cost?"), [])

    def test_waiting_for_the_steps_result_does_not_put_it_off(self):
        self.t["askedClasses"] = ["publish"]
        text = "Yes: publish the package once now and wait until the registry shows it, then report the version."
        self.assertEqual(grants.user_spoke(self.t, text), ["publish"])

    def test_a_yes_or_a_button_that_puts_the_step_off_is_no_yes_to_what_was_asked(self):
        # the asked kind is not named by these words: holding back the named kinds alone would let it through
        button = "Later: restart the engine tonight, after the batch"
        self.t["options"] = [{"label": "later", "text": button, "rec": False}]
        self.t["askedClasses"] = ["production"]
        self.assertEqual(grants.user_spoke(self.t, button), [])
        self.t["askedClasses"] = ["production"]
        self.assertEqual(grants.user_spoke(self.t, "Yes, but later."), [])
        self.assertNotIn("production", grants.current(self.t))
        self.t["askedClasses"] = ["production"]
        self.assertEqual(grants.user_spoke(self.t, "Yes: restart it once now. Afterwards check that it answers, and wait "
                                                   "until every container is up."), ["production"])

    def test_a_firm_yes_does_not_cover_what_it_rules_out_or_puts_off(self):
        self.t["askedClasses"] = ["machine-setup", "publish"]
        got = grants.user_spoke(self.t, "Yes, go on with the server setup. Do not publish the package before Monday.")
        self.assertIn("machine-setup", got)
        self.assertNotIn("publish", got)
        self.assertNotIn("publish", grants.current(self.t))
        # a put-off anywhere makes it no plain yes: only what its words ask for counts, never the put-off step
        grants.closed(self.t)
        self.t["askedClasses"] = ["machine-setup", "publish"]
        got = grants.user_spoke(self.t, "Yes: set up the server first; publishing the package stays for later.")
        self.assertNotIn("publish", got)
        self.assertNotIn("publish", grants.current(self.t))

    def test_the_threads_own_button_word_for_word_covers_what_was_asked(self):
        button = ("Restart the engine once now, then check that every container came back and report in one line "
                  "what you saw and what is still open.")
        self.t["options"] = [{"label": "restart once", "text": button, "rec": True},
                             {"label": "not now", "text": "Not now: leave the restart for later.", "rec": False}]
        self.t["askedClasses"] = ["machine-setup"]
        self.assertEqual(grants.user_spoke(self.t, "  " + button.replace(" then", "\n then")), ["machine-setup"])
        grants.closed(self.t)
        self.t["askedClasses"] = ["machine-setup"]
        self.assertEqual(grants.user_spoke(self.t, "Not now: leave the restart for later."), [], "a refusal button")
        grants.closed(self.t)
        self.t["askedClasses"] = ["machine-setup"]
        self.assertEqual(grants.user_spoke(self.t, button + " And tidy up."), [], "not the button's text")


class OneAtATime(Base):
    """R4: the engines every thread shares are stopped, started or restarted by one thread at a time."""

    def test_the_built_in_list_knows_the_engine_steps_and_nothing_else(self):
        # patterns only: nothing here is ever run
        for command, what in [
            ("docker desktop restart", "restarted Docker Desktop"),
            ("docker desktop stop", "stopped Docker Desktop"),
            ("docker desktop start", "started Docker Desktop"),
            ("wsl --shutdown", "shut down WSL"),
            ("wsl.exe --terminate Ubuntu", "stopped a WSL distribution"),
            ("Restart-Service com.docker.service", "restarted the Docker or WSL service"),
            ("Stop-Service -Name WSLService -Force", "stopped the Docker or WSL service"),
            ("net stop LxssManager", "stopped the Docker or WSL service"),
            ("sc.exe stop com.docker.service", "stopped the Docker or WSL service"),
            ("Stop-Process -Name 'Docker Desktop' -Force", "stopped Docker Desktop"),
            ('taskkill /IM "Docker Desktop.exe" /F', "stopped Docker Desktop"),
            ("taskkill /F /IM com.docker.backend.exe", "stopped Docker Desktop"),
            ("Start-Process 'X:\\Apps\\Docker\\Docker Desktop.exe'", "started Docker Desktop"),
            ("shutdown /r /t 0", "shut down or restarted this PC"),
            ("cd x; shutdown -h now", "shut down or restarted this PC"),
            ("Restart-Computer -Force", "restarted this PC"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(permissions.engine_step(command), what)
        for command in ("docker info", "docker ps -a", "wsl -l -v", "wsl -d box -- ls -t /", "grep shutdown app.log",
                        "Get-Service com.docker.service", "docker compose restart web", "net start"):
            with self.subTest(command=command):
                self.assertEqual(permissions.engine_step(command), "")

    def test_another_threads_restart_right_after_one_is_refused_at_once(self):
        # 5 Dec: six restarts by five threads in half an hour, each allowed on its own, took the engine down
        what, req = self.take(RESTART)
        self.assertEqual(what, "card")
        self.answer(req, True)
        self.assertEqual(store.state["engineStep"]["thread"], "T1")
        what, req = self.take(RESTART, tid="T2")
        self.assertEqual((what, req["state"], req["by"]), ("deny", "denied", "one at a time"))
        self.assertRegex(req["message"], r"^T1 restarted the test engine at \d\d:\d\d\. Wait for it: check with "
                                         r"`docker info` until it answers\. Don't start, stop or restart it yourself\.$")
        self.assertEqual(store.state["threads"]["T2"]["status"], "working", "no card")
        self.assertEqual(self.engine_calls, [], "no orchestrator either")
        self.assertEqual(self.take(ORCH_RESTART, tid="T3")[0], "deny", "a step of the orchestrator's waits too")
        self.assertEqual(self.engine_calls, [])
        self.assertEqual(self.take(RESTART)[0], "allow", "the same thread goes on with its own retries, on its card's yes")

    def test_ten_minutes_later_the_next_thread_may_ask(self):
        _what, req = self.take(RESTART)
        self.answer(req, True)
        store.state["engineStep"]["at"] = stamp(11 * 60)
        self.assertEqual(self.take(RESTART, tid="T2")[0], "card")

    def test_a_restart_the_orchestrator_allowed_counts_too(self):
        what, req = self.take(ORCH_RESTART)
        self.assertEqual(what, "orchestrator")
        self.replies = ["STEP: allow\nREASON: the task needs the engine restarted once"]
        steps.decide(req["id"])
        self.assertEqual(req["state"], "allowed")
        self.assertEqual(store.state["engineStep"]["thread"], "T1")
        self.assertEqual(self.take(RESTART, tid="T2")[0], "deny")

    def test_a_refused_restart_is_not_one(self):
        _what, req = self.take(RESTART)
        self.answer(req, False)
        self.assertNotIn("engineStep", store.state)
        self.assertEqual(self.take(RESTART, tid="T2")[0], "card")

if __name__ == "__main__":
    unittest.main()

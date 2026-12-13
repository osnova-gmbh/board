"""A step that runs a script file and has its go-ahead is never sent back with "run it by itself".

13 Dec: a thread's step ran a script (`cd <folder> && bash run_temp_worker.sh <name> start`). The policy read the script
and found a read of production; the orchestrator's go-ahead covered it. The script is a real script (a case, a mapfile,
a docker run), not plain steps, so the command is not clean(). The board answered "run that step as a command by
itself", which the agent already had done and which could never pass: the agent and the orchestrator went round five
times. Now such a step is looked at by the orchestrator (or becomes the user's card); the "by itself" answer stays for
commands that really have other commands chained on.
Run:  python -I tests\\test_script_step_go_ahead.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-scriptstep-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, grants, permissions, policy
assert config.DATA == TMP, "tests must never touch the real data folder"

SCRIPT = r"""#!/usr/bin/env bash
# Start (or stop) a temporary worker. Usage: run_temp_worker.sh NAME start|stop
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")"
NAME=$1
case "$2" in
start)
  docker rm -f "$NAME" >/dev/null 2>&1
  mapfile -t A < <(tr -d '\r' < "$NAME.args")
  docker run -d --name "$NAME" --restart no --cpus 1 --memory 1g --network container:invoice-managed-agentdb-api-1 \
    --env-file "$NAME.env" "${A[@]}" | cut -c1-12 ;;
stop)
  docker stop -t 45 "$NAME" >/dev/null && docker rm "$NAME" >/dev/null && echo "stopped $NAME" ;;
esac
"""
# the user's own pattern reads a docker run into the invoice stack as production-read
PATTERN = {"preset": "hands-off", "production_names": ["invoice processor"],
           "commands": {"production-read": [r"^docker(\.exe)?\s+(container\s+)?(exec|cp|run)\b.*\binvoice-managed\b"]}}


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = dict(PATTERN)
        self.addCleanup(setattr, policy, "FORCED", None)
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="live8-", dir=TMP))
        (self.dir / "run_temp_worker.sh").write_text(SCRIPT, encoding="utf-8")
        self.command = f"cd {self.dir.as_posix()} && bash run_temp_worker.sh t07-replay12-worker start"

    def thread(self, by="orchestrator"):
        """The thread with a go-ahead for the step the script holds, in run r1 (the orchestrator's, or the user's)."""
        t = {"id": "T1", "cwd": str(self.dir), "history": [], "allowed": [], "goAheads": {}}
        if by == "orchestrator":
            grants.orchestrator_sent(t, "m1", ["production-read"])
            grants.run_started(t, {"id": "m1"}, "r1")
        elif by == "user":
            t["goAheads"] = {"user": {"production-read": {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}}}
        return t

    def route(self, t, command=None):
        return permissions.route(t, {"id": "a" * 12, "thread": "T1", "run": "r1", "tool": "Bash",
                                     "input": {"command": command or self.command}})


class AScriptStepWithItsGoAhead(Base):
    def test_the_script_reads_as_production_and_the_go_ahead_covers_it(self):
        t = self.thread()
        v = policy.command_verdict(self.command, str(self.dir), grants.current(t, "r1"))
        self.assertEqual((v.action, v.classes), ("pass", ["production-read"]), v)
        self.assertFalse(v.clean, "a script with a case, a mapfile and a docker run is more than plain steps")

    def test_it_is_not_told_to_run_by_itself_when_it_already_is_by_itself(self):
        what, more = self.route(self.thread())
        self.assertNotEqual(what, "deny", more)
        self.assertNotIn("by itself", str(more))
        self.assertIn(what, ("orchestrator", "card"), (what, more))        # somebody looks at what the script does
        self.assertEqual(more.get("classes") or more["policy"]["classes"], ["production-read"], more)

    def test_with_the_users_yes_the_script_is_looked_at_too(self):
        what, more = self.route(self.thread(by="user"))
        self.assertIn(what, ("orchestrator", "card"), (what, more))
        self.assertNotIn("by itself", str(more))

    def test_the_second_look_is_told_the_step_runs_a_script(self):
        from board import steps
        t = self.thread()
        what, more = self.route(t)
        self.assertEqual(what, "orchestrator", more)
        req = {"id": "a" * 12, "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": self.command},
               "policy": {"classes": more["classes"], "why": more["why"], "script": more["script"]}}
        prompt = steps.step_prompt("T1", t, req, more["classes"], [])
        self.assertIn("ALREADY HAS ITS GO-AHEAD", prompt)
        self.assertIn("Never send the agent back to run it by itself", prompt)
        self.assertIn("run_temp_worker.sh", prompt)

    def test_without_an_answer_from_the_second_look_it_is_the_users_card_not_a_new_denial(self):
        from board import steps
        req = {"id": "a" * 12, "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": self.command},
               "state": "deciding", "policy": {"classes": ["production-read"], "why": "x", "script": "it runs a script file"}}
        self.assertEqual(steps._fallback(req, self.thread(), "the decision engine failed"), "card")
        self.assertEqual(req["state"], "waiting")

    def test_commands_that_really_have_others_chained_on_still_get_the_by_itself_answer(self):
        t = self.thread()
        for command in (self.command + " && docker ps && echo done", self.command + "; docker ps -a; docker images",
                        self.command + " && python -m pytest -q"):
            with self.subTest(command=command):
                what, more = self.route(t, command)
                self.assertEqual(what, "deny", (what, more))
                self.assertIn("by itself", more["message"])

    def test_without_its_go_ahead_the_step_is_not_let_through(self):
        what, more = self.route(self.thread(by=""))
        self.assertNotEqual(what, "allow", more)
        self.assertNotIn("by itself", str(more))


if __name__ == "__main__":
    unittest.main()

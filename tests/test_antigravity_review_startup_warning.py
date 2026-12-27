"""An Antigravity review that agy greets with a startup warning on stderr still ends with its VERDICT block, and stays
read-only. 26-27 Dec: agy wrote "warning: --mode plan has no effect while slash command expansion is disabled." for
every review (the board passed both flags), the runner then replaced the review's answer with that warning, and the
board counted an empty review (three of them stopped the thread on the review limit).

The real launch (Antigravity.plan_run, the arguments of a review), the real runner (steer_runner.py, started by
runs.spawn) and the real output handling (runs.read_run) run against a fake agy that prints the warning and then a
normal answer."""
import json
import os
import pathlib
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-agy-review-warning-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, reviews, runs, store, summaries
from board.engines import antigravity
from board.engines.base import RunContext

assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

WARNING = "warning: --mode plan has no effect while slash command expansion is disabled."
ANSWER = "Read the diff and ran nothing that writes.\n\nVERDICT: approve"
SID = "b1e2c3d4-0000-4000-8000-000000000001"

# agy as the runner sees it: the startup warning on stderr first, then its stream-json conversation on stdout. It
# notes the arguments and the messages it got, so the test can check what the board asked of it.
FAKE_AGY = """
import json, os, sys
note = os.environ["FAKE_AGY_NOTE"]
sys.stderr.write(@WARNING@ + "\\n")
sys.stderr.flush()
def out(o):
    print(json.dumps(o), flush=True)
out({"event": "init", "conversation_id": @SID@, "init": {"model": "gemini-4-neon", "cwd": ".", "tools": []}})
got = []
for line in sys.stdin:
    got.append(json.loads(line)["message"]["content"])
    with open(note, "w", encoding="utf-8") as f:
        json.dump({"argv": sys.argv[1:], "messages": got}, f)
    out({"event": "step_update", "step_update": {"conversation_id": @SID@, "step_index": 1, "state": "DONE",
         "step_type": "agent_response", "text_delta": @ANSWER@}})
    out({"event": "result", "result": {"conversation_id": @SID@, "status": "SUCCESS", "response": @ANSWER@,
         "usage": {"input_tokens": 10, "output_tokens": 5}}})
""".replace("@WARNING@", repr(WARNING)).replace("@SID@", repr(SID)).replace("@ANSWER@", repr(ANSWER))


@unittest.skipIf(os.name == "nt", "the fake agy is a script started by its shebang line")
class AgyReviewWithAStartupWarning(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        config.LOGS.mkdir(parents=True, exist_ok=True)
        self.saved = (runs.start_run, summaries.summarize, decider.ENGINE)
        runs.start_run = lambda tid, msg: None
        summaries.summarize = lambda msg: None
        decider.ENGINE = lambda prompt, cwd: ("", {})
        self.work = pathlib.Path(tempfile.mkdtemp(dir=TMP, prefix="work-"))
        self.agy = self.work / "agy"
        self.agy.write_text(f"#!{sys.executable} -I\n" + FAKE_AGY, encoding="utf-8")
        self.agy.chmod(self.agy.stat().st_mode | stat.S_IXUSR)
        self.note = self.work / "agy-note.json"

    def tearDown(self):
        runs.start_run, summaries.summarize, decider.ENGINE = self.saved
        store.procs.clear()

    def review(self, text="Review thread T1's latest work."):
        """Launch an independent review the way the board does (plan_run on the review thread) and read its run."""
        rt = {"id": "R1", "kind": "review", "reviewOf": "T1", "title": "review", "cwd": str(self.work),
              "engine": "antigravity", "effort": "high", "mode": "plan", "driver": "board", "status": "working",
              "run": "running", "options": []}
        store.state["threads"]["R1"] = rt
        msg = {"id": "m1", "thread": "R1", "text": text, "review": "quality", "at": store.now(), "state": "running"}
        store.state["messages"].append(msg)
        with mock.patch.object(config, "agy_command", return_value=str(self.agy)):
            plan = antigravity.ENGINE.plan_run(RunContext("R1", rt, msg, "run1", text, rules="(the board's rules)"))
        log = config.LOGS / "R1-run1.jsonl"
        env = {**os.environ, **plan.env, "FAKE_AGY_NOTE": str(self.note)}
        p = runs.spawn(plan.args, str(self.work), log, env)
        store.procs["R1"] = p
        p.wait(timeout=60)
        runs.read_run("R1", msg, p.pid, log)
        for _ in range(100):
            if msg.get("state") != "running":
                break
            time.sleep(0.1)
        return msg, json.loads(self.note.read_text(encoding="utf-8")), log

    def test_the_review_still_ends_with_its_verdict_block(self):
        msg, _, log = self.review()
        self.assertNotIn("the run ended with an error", log.read_text(encoding="utf-8"))
        answer = msg.get("answer") or ""
        self.assertFalse(answer.startswith("the run ended with an error"), answer)  # agy's warning is no error
        self.assertNotIn(WARNING, answer)
        self.assertEqual(answer.strip(), ANSWER)
        self.assertEqual(reviews.verdict_block(answer).get("verdict"), "approve")
        self.assertEqual(reviews.review_summary(answer)["verdict"], "approve")

    def test_the_review_runs_in_plan_mode_and_writes_nothing(self):
        _, seen, _ = self.review()
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        self.assertNotIn("--disable-slash-commands", argv)        # beside it agy ignores --mode plan
        deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
        for rule in ("write_file(*)", "write(*)", "edit(*)"):
            self.assertIn(rule, deny)
        self.assertEqual(argv[-1], "-p=")

    def test_a_message_starting_with_a_slash_stays_text(self):
        # with slash commands on (plan mode), a message that starts with /name would be an agy command
        rdir = self.work / "slash"
        (rdir / "steer").mkdir(parents=True)
        gate = rdir / "agy-gate" / ".agents"
        gate.mkdir(parents=True)
        (gate / "hooks.json").write_text('{"board": {}}', encoding="utf-8")
        cfg = {"engine": "antigravity", "argv": [str(self.agy), "--mode", "plan", "--add-dir", str(gate.parent), "-p="],
               "cwd": str(rdir), "text": "/mode default", "steer_dir": str(rdir / "steer"),
               "stop_file": str(rdir / "stop")}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        import subprocess
        subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "steer_runner.py"), str(rdir / "run.json")],
                       env={**os.environ, "FAKE_AGY_NOTE": str(self.note)}, capture_output=True, timeout=60, check=False)
        got = json.loads(self.note.read_text(encoding="utf-8"))["messages"]
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0].lstrip().startswith("/"), got[0])
        self.assertIn("/mode default", got[0])


if __name__ == "__main__":
    unittest.main()

"""The decision engine reads no files itself, so the board reads the script a step runs and shows it (22 Dec: a step
ran `sh /c/ai/_experiments/cleanroom-live/invoice-processor/scratch/steps/02_start_core.sh`, a readable 1 KB file in
the thread's own folder; the orchestrator answered that it couldn't read 02_start_core.sh and the step became the
user's card as only-you). No engine and no command is ever run.
Run:  python -I tests\\test_step_script_text.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-step-script-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, permissions, policy, steps, store
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

HANDS_OFF = {"preset": "hands-off"}
START_CORE = """#!/bin/sh
# Start database twin, object store and API for the clean-room run
set -e
docker network create --label board.thread=T1996 --subnet 172.30.7.0/28 t1996-net || true
docker run -d --name t1996-db --label board.thread=T1996 --network t1996-net --cpus 1 --memory 1g postgres:16
docker run -d --name t1996-minio --label board.thread=T1996 --network t1996-net --cpus 1 --memory 1g minio/minio server /data
docker run -d --name t1996-api --label board.thread=T1996 --network t1996-net --cpus 1 --memory 1g -p 18080:8080 t1996-api
"""


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = dict(HANDS_OFF)
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        steps._count.clear()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="invoice-processor-", dir=TMP))
        (self.dir / "scratch" / "steps").mkdir(parents=True)
        self.script = self.dir / "scratch" / "steps" / "02_start_core.sh"
        self.script.write_text(START_CORE, encoding="utf-8")
        self.reply, self.calls = "", []
        decider.ENGINE = lambda prompt, cwd: (self.calls.append(prompt) or self.reply, {"secs": 0.1})
        store.state["threads"]["T1"] = {"id": "T1", "title": "invoice processor clean-room run",
                                        "goal": "run the clean-room test stack", "cwd": str(self.dir),
                                        "driver": "board", "status": "working", "run": "running", "options": [],
                                        "needs": "", "runId": "r1"}
        self.t = store.state["threads"]["T1"]

    def req(self, command, cwd=None):
        return {"id": "a" * 12, "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": command},
                "cwd": str(cwd or self.dir), "policy": {"classes": ["flagged-step"]}}

    def take(self, command, rid=None):
        rid = rid or f"{len(store.state['permissions']) + 1:012x}"
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps({"id": rid, "thread": "T1", "run": "r1", "tool": "Bash", "at": stamp(), "cwd": str(self.dir),
                                 "input": {"command": command}, "proof_sha256": "x" * 64}), encoding="utf-8")
        return permissions.take(f), rid

    def perm(self, rid):
        return next(p for p in store.state["permissions"] if p["id"] == rid)


class TheEngineIsShownTheScript(Base):
    def test_an_absolute_path_in_the_threads_folder(self):
        lines = "\n".join(steps.script_lines(self.req(f"sh {self.script.as_posix()}"), self.t, "MTEST"))
        self.assertIn("02_start_core.sh", lines)
        self.assertIn("docker run -d --name t1996-minio", lines)
        self.assertIn("<<UNTRUSTED MTEST>>", lines, "the script is outside text: fenced as data")

    def test_a_relative_path_is_read_in_the_folder_the_command_runs_in(self):
        for command, cwd in (("sh scratch/steps/02_start_core.sh", self.dir),
                             ("sh steps/02_start_core.sh", self.dir / "scratch"),
                             (f"cd {self.dir.as_posix()}/scratch && sh steps/02_start_core.sh", TMP)):
            with self.subTest(command=command):
                lines = "\n".join(steps.script_lines(self.req(command, cwd), self.t, "MTEST"))
                self.assertIn("Start database twin, object store and API", lines)

    def test_git_bashs_drive_path_is_the_windows_path(self):
        self.assertEqual(policy._local_path("/c/ai/_experiments/x/02_start_core.sh", nt=True),
                         "c:/ai/_experiments/x/02_start_core.sh")
        self.assertEqual(policy._local_path("/c/ai/x.sh", nt=False), "/c/ai/x.sh", "on Linux /c is a folder of its own")

    def test_no_script_found_says_so_and_asks_for_a_decision_on_the_command(self):
        lines = "\n".join(steps.script_lines(self.req("sh scratch/steps/09_missing.sh"), self.t, "MTEST"))
        self.assertIn("found no script file", lines)
        self.assertIn("Decide on the command as written", lines)

    def test_the_orchestrators_prompt_holds_the_script(self):
        what, rid = self.take(f"sh {self.script.as_posix()}")
        self.assertEqual(what, "orchestrator")
        self.reply = "STEP: allow\nREASON: it starts the thread's own labelled test containers"
        steps.decide(rid)
        self.assertIn("docker run -d --name t1996-api", self.calls[0])
        self.assertEqual(self.perm(rid)["state"], "allowed")


class OnlyYouIsNeverTheEnginesAnswer(Base):
    def test_only_you_for_a_script_becomes_a_no_the_agent_works_around_not_a_card(self):
        what, rid = self.take(f"sh {self.script.as_posix()}")
        self.assertEqual(what, "orchestrator")
        self.reply = "STEP: user\nREASON: couldn't read 02_start_core.sh\nCLASS: only-you"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual(p["state"], "denied")
        self.assertEqual(p.get("by"), "orchestrator")
        self.assertNotEqual(self.t.get("status"), "need", "nothing is put to the user")

    def test_a_real_class_of_the_users_still_becomes_their_card(self):
        what, rid = self.take(f"sh {self.script.as_posix()}")
        self.assertEqual(what, "orchestrator")
        self.reply = "STEP: user\nREASON: it writes over the live database's settings\nCLASS: production"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual(p["state"], "waiting")
        self.assertEqual(p["policy"]["classes"], ["production"])


if __name__ == "__main__":
    unittest.main()

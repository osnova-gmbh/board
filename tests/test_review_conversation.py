"""A review run's conversation is saved, so its id becomes the review thread's conversation (a later question to the
reviewer continues it). A thread whose stored conversation is gone starts a fresh one instead of failing at once."""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-conv-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, decider, runs, store, summaries

assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

ANSWER = "Looked.\nVERDICT: ok\nMUST FIX: nothing\nDONE: reviewed\nLEFT: nothing\nNEEDS YOU: nothing"


class ReviewConversation(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        runs.start_run = lambda tid, msg: None
        summaries.summarize = lambda msg: None
        decider.ENGINE = lambda prompt, cwd: ("", {})
        store.state["threads"]["R1"] = {"id": "R1", "kind": "review", "reviewOf": "T1", "title": "review", "cwd": str(TMP),
                                        "driver": "board", "status": "working", "run": "running", "options": [], "ccid": ""}

    def finish(self, tid, msg, session):
        store.state["messages"].append(msg)
        log = TMP / f"run-{msg['id']}.jsonl"
        log.write_text(json.dumps({"type": "result", "result": ANSWER, "session_id": session}) + "\n", encoding="utf-8")
        store.procs[tid] = object()
        runs.read_run(tid, msg, 999_999, log)
        for _ in range(50):
            if msg.get("state") != "running":
                break
            time.sleep(0.1)

    def test_review_run_stores_its_conversation(self):
        msg = {"id": "r1", "thread": "R1", "text": "review", "review": "quality", "at": store.now(), "state": "running"}
        self.finish("R1", msg, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(store.state["threads"]["R1"].get("ccid"), "11111111-2222-3333-4444-555555555555")

    def test_ordinary_run_stores_its_conversation(self):
        msg = {"id": "r2", "thread": "R1", "text": "go on", "at": store.now(), "state": "running"}
        self.finish("R1", msg, "66666666-2222-3333-4444-555555555555")
        self.assertEqual(store.state["threads"]["R1"].get("ccid"), "66666666-2222-3333-4444-555555555555")

    def test_missing_conversation_starts_fresh(self):
        t = store.state["threads"]["R1"]
        t["ccid"] = "deadbeef-0000-0000-0000-000000000000"       # no such conversation file on this machine
        args = agents.claude_args("R1", t, "go", "x1")
        self.assertNotIn("--resume", args)
        self.assertEqual(t["ccid"], "")
        self.assertIn("deadbeef-0000-0000-0000-000000000000", t["oldCcids"])

    def test_existing_conversation_is_resumed(self):
        t = store.state["threads"]["R1"]
        t["ccid"] = "abcabcab-0000-0000-0000-000000000000"
        real = agents.claude_transcript
        agents.claude_transcript = lambda ccid: "/somewhere/abc.jsonl" if ccid else ""
        try:
            args = agents.claude_args("R1", t, "go", "x2")
        finally:
            agents.claude_transcript = real
        self.assertEqual(args[args.index("--resume") + 1], "abcabcab-0000-0000-0000-000000000000")


if __name__ == "__main__":
    unittest.main()

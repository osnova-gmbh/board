"""The state the page receives on every change stays small: a finished run's live text goes once its summary had time
to land, and the state is serialized once, compact (11 Dec: 9.7 MB per change made every click wait). Run:
python -I tests\\test_state_size.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-state-size-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, store
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


class LiveText(unittest.TestCase):
    def test_only_running_and_fresh_answers_keep_it(self):
        store.state["threads"] = {}
        store.state["messages"] = [
            {"id": "a", "thread": "T1", "state": "running", "at": stamp(3600), "live": "x"},
            {"id": "b", "thread": "T1", "state": "answered", "answeredAt": stamp(60), "live": "x"},
            {"id": "c", "thread": "T1", "state": "answered", "answeredAt": stamp(3600), "live": "x"},
            {"id": "d", "thread": "T1", "state": "failed", "at": stamp(3600), "live": "x"}]
        q = mock.Mock()
        store.listeners.append(q)
        try:
            store.save_and_push()
        finally:
            store.listeners.remove(q)
        self.assertEqual([m["id"] for m in store.state["messages"] if "live" in m], ["a", "b"])
        # the page gets what it shows (board/payload.py): the running message's live text, and the fresh answer's
        # (its summary is still being written); disk gets the state without any live text (a restart rebuilds it: a
        # re-attached run reads its log again), compact
        sent = {m["id"]: m for m in json.loads(q.put.call_args.args[0])["messages"]["set"]}
        self.assertEqual(sent["a"]["live"], "x")
        from board import payload
        self.assertEqual(payload._msg(store.state["messages"][1]).get("live"), "x")   # b, should the page get it
        no_live = dict(store.state, messages=[{k: v for k, v in m.items() if k != "live"} for m in store.state["messages"]])
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), json.dumps(no_live))


if __name__ == "__main__":
    unittest.main()

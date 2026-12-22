"""A board with the drain marker in its data folder takes no new threads (docs/fleet.md): POST /api/threads/new over real
HTTP is refused while the marker exists and works again once it is removed; a thread that already exists goes on. No agent
is ever started."""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-drain-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, runs, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(HERE / "tests"))
import real_post

_post = real_post.poster(web)


class DrainMarker(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(msg)),
                                (agents, "engine_missing", lambda e: ""),
                                (agents, "threads_engine", lambda: "claude")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.marker = TMP / threads.DRAIN_FILE
        self.addCleanup(self.marker.unlink, missing_ok=True)

    def new(self):
        return _post("/api/threads/new", {"title": "fix the parser", "goal": "parser tests pass", "cwd": str(TMP),
                                           "first_message": "Fix it."}, cookie=True)

    def test_the_fleet_tool_writes_the_file_this_board_reads(self):
        from board import fleet_lifecycle
        self.assertEqual(fleet_lifecycle.DRAIN_MARKER, f"board-data/{threads.DRAIN_FILE}")

    def test_a_drained_board_refuses_new_threads_and_takes_them_again_after(self):
        code, made = self.new()
        self.assertEqual(code, 200, made)
        before = set(store.state["threads"])
        self.marker.write_text("2026-12-22T10:00:00Z\n")
        self.assertTrue(threads.draining())
        code, refused = self.new()
        self.assertGreaterEqual(code, 400, refused)
        self.assertIn("draining", json.dumps(refused))
        self.assertEqual(set(store.state["threads"]), before)                    # nothing was made
        with self.assertRaises(threads.Draining):
            threads.new_thread("probe: x", "q", str(TMP), "look", kind="probe")
        self.assertIn(made["thread"], store.state["threads"])                   # the thread that exists is still there
        self.marker.unlink()
        code, again = self.new()
        self.assertEqual(code, 200, again)
        self.assertNotIn(again["thread"], before)


if __name__ == "__main__":
    unittest.main()

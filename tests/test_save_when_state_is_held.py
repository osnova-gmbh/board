"""A program that holds state.json open never costs the board its state (13 Dec: an agent's grep held state.json for
50 minutes; every save failed to replace it and everything since lived only in the board's memory). A save that can't
replace state.json leaves state.pending.json, which load() prefers while it is newer; the board keeps trying, says so
after SAVE_WARN_S (the page's header, the orchestrator's notes, the decisions log, naming the holder), and clears it
all once a save goes through. Run:  python -I tests\\test_save_when_state_is_held.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-save-held-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, orch, selfupdate, store
assert config.DATA == TMP, "tests must never touch the real data folder"

REAL_REPLACE = pathlib.Path.replace


def held_replace(self, target):
    if pathlib.Path(target) == config.STATE_FILE:
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")
    return REAL_REPLACE(self, target)


class Held(unittest.TestCase):
    def setUp(self):
        store.save_trouble.clear()
        if store._retry[0] is not None:
            store._retry[0].cancel()
            store._retry[0] = None
        for f in (config.STATE_FILE, store.pending_file(), config.STATE_FILE.with_suffix(".tmp")):
            f.unlink(missing_ok=True)
        store.state["threads"], store.state["messages"] = {"T1": {"id": "T1", "title": "old"}}, []
        self.logged = []
        for patch in (mock.patch.object(store, "log_decision", side_effect=self.logged.append),
                      mock.patch.object(store, "SAVE_RETRY_S", 3600.0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(store.save_trouble.clear)
        store.save_and_push()                     # state.json as it was before the reader came

    def tearDown(self):
        if store._retry[0] is not None:
            store._retry[0].cancel()
            store._retry[0] = None

    def test_a_held_state_json_keeps_every_save_beside_it_and_a_restart_loads_it(self):
        store.state["threads"]["T1"]["title"] = "new"
        with mock.patch.object(pathlib.Path, "replace", held_replace):
            store.save_and_push()
        self.assertEqual(json.loads(config.STATE_FILE.read_text(encoding="utf-8"))["threads"]["T1"]["title"], "old")
        self.assertEqual(json.loads(store.pending_file().read_text(encoding="utf-8"))["threads"]["T1"]["title"], "new")
        os.utime(config.STATE_FILE, (time.time() - 60, time.time() - 60))
        self.assertEqual(store.load()["threads"]["T1"]["title"], "new")        # what a restart now would load
        self.assertTrue(store.save_trouble)
        self.assertEqual(store.save_problem(), "")                            # not said before SAVE_WARN_S

    def test_a_cut_off_copy_is_passed_over(self):
        store.pending_file().write_text('{"threads": {"T1": ', encoding="utf-8")
        self.assertEqual(store.load()["threads"]["T1"]["title"], "old")

    def test_after_a_while_the_page_and_the_orchestrator_are_told_and_it_clears_when_saving_works(self):
        store.state["threads"]["T1"]["title"] = "changed"     # a save that writes (one that changes nothing doesn't)
        with mock.patch.object(pathlib.Path, "replace", held_replace), \
                mock.patch.object(store, "holders", return_value="grep.exe (pid 44576)"):
            store.save_and_push()
            store.save_trouble["since_s"] -= store.SAVE_WARN_S + 1
            store.save_and_push()
        problem = store.save_problem()
        self.assertIn("grep.exe (pid 44576)", problem)
        self.assertIn("not saved since", problem)
        self.assertEqual(selfupdate.view()["saveProblem"], problem)
        with mock.patch.object(orch, "board_view", return_value=""), mock.patch.object(orch, "answered_note", return_value=""), \
                mock.patch.object(orch.intake, "note", return_value=""):
            self.assertIn(problem, orch.notes())
        self.assertEqual([d["decision"] for d in self.logged], ["state-not-saved"])
        self.assertIsNotNone(store._retry[0])                                 # it keeps trying by itself
        store.save_and_push()                                                 # the reader is gone
        self.assertEqual(store.save_problem(), "")
        self.assertFalse(store.pending_file().exists())
        self.assertEqual(self.logged[-1]["decision"], "state-saved-again")

    def test_a_failing_save_tries_once_without_sleeping_under_the_lock(self):
        store.state["threads"]["T1"]["title"] = "changed"     # a save that writes (one that changes nothing doesn't)
        with mock.patch.object(pathlib.Path, "replace", held_replace), mock.patch.object(store.time, "sleep") as nap:
            store.save_and_push()                 # the first failure: brief retries, as before
            self.assertEqual(nap.call_count, 5)
            store.save_and_push()                 # already failing: one try
            self.assertEqual(nap.call_count, 5)

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing")
    def test_a_real_reader_without_share_delete(self):
        import ctypes
        import msvcrt
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.HANDLE]
        h = k.CreateFileW(str(config.STATE_FILE), 0x80000000, 3, None, 3, 0x80, None)     # like grep: no share-delete
        fd = msvcrt.open_osfhandle(h, os.O_RDONLY)
        try:
            store.state["threads"]["T1"]["title"] = "while held"
            with mock.patch.object(store.time, "sleep"):
                store.save_and_push()
            self.assertEqual(json.loads(store.pending_file().read_text(encoding="utf-8"))["threads"]["T1"]["title"],
                             "while held")
            self.assertIn("python", store.holders(config.STATE_FILE).lower())
        finally:
            os.close(fd)
        store.save_and_push()
        self.assertEqual(json.loads(config.STATE_FILE.read_text(encoding="utf-8"))["threads"]["T1"]["title"], "while held")
        self.assertFalse(store.pending_file().exists())


if __name__ == "__main__":
    unittest.main()

"""Once board.db owns persistence, a held state.json never blocks saves or creates state.pending.json.

Legacy JSON recovery still prefers a newer valid sibling before board.db exists and passes over a cut-off copy.
Run:  python -I tests\\test_save_when_state_is_held.py
"""
import json
import os
import pathlib
import sys
import tempfile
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
        for f in (config.STATE_FILE, store.pending_file(), config.STATE_FILE.with_suffix(".tmp"),
                  config.STATE_FILE.with_name("board.db"), config.STATE_FILE.with_name("board.db-wal"),
                  config.STATE_FILE.with_name("board.db-shm")):
            f.unlink(missing_ok=True)
        store._committed, store._database = {}, None
        store.state["threads"], store.state["messages"] = {"T1": {"id": "T1", "title": "old"}}, []
        self.logged = []
        patch = mock.patch.object(store, "log_decision", side_effect=self.logged.append)
        patch.start()
        self.addCleanup(patch.stop)
        store.save_and_push()

    def test_a_held_state_json_is_never_written_and_sqlite_saves_succeed(self):
        legacy = json.dumps({"threads": {"T1": {"id": "T1", "title": "legacy"}}, "messages": []})
        config.STATE_FILE.write_text(legacy, encoding="utf-8")
        store.state["threads"]["T1"]["title"] = "new"
        with mock.patch.object(pathlib.Path, "replace", held_replace):
            store.save_and_push()
            store.flush()
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), legacy)
        self.assertFalse(store.pending_file().exists())
        self.assertEqual(store.load()["threads"]["T1"]["title"], "new")
        self.assertEqual(store.save_problem(), "")
        self.assertEqual(selfupdate.view()["saveProblem"], "")
        with mock.patch.object(orch, "board_view", return_value=""), mock.patch.object(orch, "answered_note", return_value=""), \
                mock.patch.object(orch.intake, "note", return_value=""):
            self.assertNotIn("state.json not saved", orch.notes())
        self.assertEqual(self.logged, [])

    def test_legacy_cut_off_copy_is_passed_over_before_board_db_exists(self):
        for name in ("board.db", "board.db-wal", "board.db-shm"):
            config.STATE_FILE.with_name(name).unlink(missing_ok=True)
        config.STATE_FILE.write_text(json.dumps({"threads": {"T1": {"id": "T1", "title": "old"}}, "messages": []}),
                                     encoding="utf-8")
        store.pending_file().write_text('{"threads": {"T1": ', encoding="utf-8")
        self.assertEqual(store.load()["threads"]["T1"]["title"], "old")

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing")
    def test_a_real_reader_without_share_delete_does_not_block_saves(self):
        import ctypes
        import msvcrt
        from ctypes import wintypes
        legacy = json.dumps({"threads": {"T1": {"id": "T1", "title": "legacy"}}, "messages": []})
        config.STATE_FILE.write_text(legacy, encoding="utf-8")
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.HANDLE]
        h = k.CreateFileW(str(config.STATE_FILE), 0x80000000, 3, None, 3, 0x80, None)     # like grep: no share-delete
        fd = msvcrt.open_osfhandle(h, os.O_RDONLY)
        try:
            store.state["threads"]["T1"]["title"] = "while held"
            store.save_and_push()
            self.assertFalse(store.pending_file().exists())
            self.assertEqual(store.load()["threads"]["T1"]["title"], "while held")
        finally:
            os.close(fd)
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), legacy)


if __name__ == "__main__":
    unittest.main()

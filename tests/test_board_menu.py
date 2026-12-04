"""Settings menu: restart the board only when it's safe, stop every running agent at once.
Run:  python -I tests\\test_board_menu.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-menu-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store, textrules, web
assert config.DATA == TMP, "tests must never touch the real data folder"
PAGE = "".join((HERE / f).read_text(encoding="utf-8") for f in ("index.html", "static/board.js"))   # the page and its script


class RestartBlockers(unittest.TestCase):
    def setUp(self):
        self._state = store.state

    def tearDown(self):
        store.state = self._state

    def test_safe_when_nothing_decides_and_every_run_has_a_pid(self):
        store.state = {"threads": {"T1": {"run": "running", "pid": 42}, "T2": {"run": "idle"}}, "messages": []}
        self.assertEqual(runs.restart_blockers(), [])

    def test_deciding_or_pidless_run_blocks(self):
        store.state = {"threads": {"T1": {"deciding": True}, "T2": {"run": "running"}}, "messages": []}
        why = " ".join(runs.restart_blockers())
        self.assertIn("deciding T1", why)
        self.assertIn("T2 run without a process id", why)


class StopRun(unittest.TestCase):
    def test_stop_marks_the_running_message_and_kills_the_process(self):
        killed = []
        saved, runs.kill_tree = runs.kill_tree, lambda p: killed.append(p.pid)
        old_state, old_procs = store.state, dict(store.procs)
        try:
            store.state = {"threads": {"T1": {"run": "running"}}, "messages": [{"thread": "T1", "state": "running"}]}
            store.procs["T1"] = type("P", (), {"pid": 7})()
            runs.stop_run("T1")
            self.assertEqual(store.state["messages"][0]["state"], "stopped")
            self.assertEqual(killed, [7])
        finally:
            runs.kill_tree, store.state = saved, old_state
            store.procs.clear(); store.procs.update(old_procs)


class MenuIsProtected(unittest.TestCase):
    def test_both_actions_need_the_signed_in_page(self):
        self.assertTrue(web.needs_user("/api/stop-all", {}))
        self.assertTrue(web.needs_user("/api/restart", {}))

    def test_page_has_the_menu(self):
        self.assertIn('data-menu="restart"', PAGE)
        self.assertIn('data-menu="stop-all"', PAGE)


class NotDoneYet(unittest.TestCase):
    """T70, T65 (4 Dec): failing tests, a pending restart or uncommitted work are not done."""

    def test_left_line_with_failures_or_restart_blocks(self):
        for left in ("Board restart; another session's index UI tests still failing", "One failing test in the UI suite",
                     "the change is uncommitted"):
            self.assertTrue(textrules.UNPROVEN.search(textrules.blocking_part(left)), left)

    def test_prose_with_pending_restart_or_failures_is_open(self):
        self.assertTrue(textrules.open_in_prose("Done. The board restart is still pending."))
        self.assertTrue(textrules.open_in_prose("17 new tests: 245 pass, 2 fail."))
        self.assertEqual(textrules.open_in_prose("All checks pass. Nothing is pending."), "")

    def test_bare_deferred_doesnt_waive_but_user_deferred_does(self):
        self.assertFalse(textrules.WAIVES_OPEN.search("publishing is deferred"))
        self.assertTrue(textrules.WAIVES_OPEN.search("publishing was deferred by the user at 13:47"))
        self.assertTrue(textrules.WAIVES_OPEN.search("the only item left is an optional paid run"))

    def test_page_offers_no_accept_on_a_closed_thread(self):
        self.assertIn('const doneQ = (t.complete && !isOrch(t) && t.status!=="done") ?', PAGE)


class QueueNotSteered(unittest.TestCase):
    """Messages typed during a Claude run wait in the queue; Codex steering left on a moved thread is ignored."""

    def test_claude_thread_with_stale_codex_steering_doesnt_steer(self):
        old = dict(store.procs)
        try:
            store.procs["T1"] = object()
            t = {"engine": "claude", "runner": True, "steerDir": "x"}
            self.assertFalse(runs.can_steer("T1", t))
            self.assertTrue(runs.can_steer("T1", dict(t, engine="codex")))
        finally:
            store.procs.clear(); store.procs.update(old)


class OrchQuestionsKeepTheirButtons(unittest.TestCase):
    """4 Dec: ten threads waited, but only the orchestrator's latest answer had buttons; each answer keeps its own."""

    def setUp(self):
        self._state = store.state

    def tearDown(self):
        store.state = self._state

    def test_resting_orchestrator_saves_its_buttons_on_the_latest_answer(self):
        opts = [{"label": "T07: yes", "text": "Send T07: yes"}]
        old = {"id": "a", "thread": "ORCH", "answer": "x", "summary": "x", "options": [{"label": "T05: go", "text": "Send T05: go"}]}
        new = {"id": "b", "thread": "ORCH", "answer": "y", "summary": "y"}
        store.state = {"threads": {"ORCH": {"options": opts, "run": "idle"}}, "messages": [old, new]}
        store.keep_orch_buttons()
        self.assertEqual(new["options"], opts)
        self.assertEqual(old["options"][0]["label"], "T05: go")

    def test_running_or_deciding_orchestrator_saves_nothing(self):
        for t in ({"run": "running"}, {"deciding": True}):
            m = {"id": "b", "thread": "ORCH", "answer": "y", "summary": "y"}
            store.state = {"threads": {"ORCH": dict(t, options=[{"label": "a", "text": "a"}])}, "messages": [m]}
            store.keep_orch_buttons()
            self.assertNotIn("options", m)

    def test_page_shows_earlier_sets_and_a_dock(self):
        self.assertIn('id="dock"', PAGE)
        self.assertIn("function orchSettled", PAGE)
        self.assertIn("data-dismiss", PAGE)

    def test_dock_points_to_questions_and_copies_no_buttons(self):
        dock = PAGE[PAGE.index("function updateDock"):PAGE.index("let dockRaf")]
        self.assertIn("open question", dock)
        self.assertIn("data-dock-go", dock)
        self.assertNotIn("innerHTML}", dock)          # the old dock copied each answer's buttons (q.innerHTML)
        self.assertNotIn('class="quick', dock)


class QuietWindowsAndStaticFiles(unittest.TestCase):
    def test_board_and_agents_start_with_a_hidden_console(self):
        src = (HERE / "board" / "runs.py").read_text(encoding="utf-8")
        self.assertNotIn("0x00000008", src)          # DETACHED_PROCESS: no console, so every child flashed a window
        self.assertIn("config.NO_WINDOW", src)

    def test_only_the_two_page_files_are_served(self):
        self.assertEqual(set(web.STATIC), {"/static/board.js", "/static/board.css"})
        for _, (name, _ctype) in web.STATIC.items():
            self.assertTrue((HERE / "static" / name).is_file())


if __name__ == "__main__":
    unittest.main()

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
sys.path.insert(0, str(HERE / "tests"))
import test_index_ui as ui
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store, textrules, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
PAGE = "".join((HERE / f).read_text(encoding="utf-8") for f in ("static/index.html", "static/board.js"))   # the page and its script


class OrchestratorRow(unittest.TestCase):
    """A fresh board makes the orchestrator's row at start, so the first task has somewhere to go; an existing one stays."""
    def setUp(self):
        self._state = store.state

    def tearDown(self):
        store.state = self._state

    def test_fresh_board_gets_an_orchestrator_row(self):
        store.state = {"threads": {}, "messages": [], "permissions": []}
        self.assertTrue(threads.ensure_orch())
        o = store.state["threads"]["ORCH"]
        self.assertEqual((o["id"], o["driver"], o["run"], o["cwd"]), ("ORCH", "board", "idle", str(config.HERE)))
        self.assertIn(o["engine"], ("claude", "codex"))

    def test_an_existing_orchestrator_row_is_left_alone(self):
        store.state = {"threads": {"ORCH": {"id": "ORCH", "cwd": "elsewhere", "ccid": "abc"}}, "messages": []}
        self.assertFalse(threads.ensure_orch())
        self.assertEqual(store.state["threads"]["ORCH"], {"id": "ORCH", "cwd": "elsewhere", "ccid": "abc"})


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

    def test_who_decides_changes_only_from_the_page(self):
        # the policy, and "decide again" under it, are the user's: never a request an agent can make
        self.assertTrue(web.needs_user("/api/policy", {}))
        self.assertTrue(web.needs_user("/api/redecide", {}))
        self.assertTrue(web.needs_user("/api/redecide", {"threads": ["T12"]}))

    def test_page_has_the_menu(self):
        self.assertIn('data-menu="restart"', PAGE)
        self.assertIn('data-menu="stop-all"', PAGE)

    def test_who_decides_comes_first_in_the_menu(self):
        self.assertIn('<button role="menuitem" data-menu="who" aria-haspopup="dialog">who decides</button>', PAGE)
        self.assertLess(PAGE.index('data-menu="who"'), PAGE.index('data-menu="restart"'))
        self.assertTrue(ui.page_run("""
          let opened=false; whoOpen=async()=>{opened=true};
          await clickMenu("who"); console.log(JSON.stringify(opened));
        """))
        self.assertIn('<dialog class="who marked" id="who"', PAGE)


class NotDoneYet(unittest.TestCase):
    """T70, T65 (4 Dec): failing tests, a pending restart or uncommitted work are not done."""

    def answer(self, left):
        return f"Done.\nDONE: built\nLEFT: {left}\nNEEDS YOU: nothing\nGOAL REACHED: yes"

    def test_left_line_with_failures_or_restart_blocks(self):
        for left in ("Board restart; another session's index UI tests still failing", "One failing test in the UI suite",
                     "the change is uncommitted"):
            self.assertEqual(textrules.not_finished(self.answer(left)), "left: " + left)

    def test_prose_with_a_pending_restart_is_open(self):
        self.assertTrue(textrules.open_in_prose("Done. The board restart is still pending."))
        self.assertEqual(textrules.open_in_prose("All checks pass. Nothing is pending."), "")

    def test_a_test_count_in_the_text_is_not_judged_by_its_wording(self):
        # T70, 5 Dec: "356 passed, 1 skipped, 0 failed." kept a finished thread from being done. A count is left to
        # the agent's closing lines and to the note written from the answer, which has to name what still fails
        fin = self.answer("nothing")
        for text in ("**Tests here:** 356 passed, 1 skipped, 0 failed.", "The 2 failing tests now pass.",
                     "It worked after 3 failed fetches.", "17 new tests: 245 pass, 2 fail."):
            self.assertEqual(textrules.not_finished(text + "\n" + fin), "", text)
        note = "The new tests ran.\nStill failing: 2 of the 17 new tests."
        self.assertEqual(textrules.not_finished("17 new tests: 245 pass, 2 fail.\n" + fin, note),
                         "Still failing: 2 of the 17 new tests.")

    def test_optional_or_deferred_items_are_not_done_and_not_a_question(self):
        # no wording waives the check any more: an item the user put off, or an optional one, keeps the thread open
        # (it is parked), and it is never asked again
        for left in ("publishing is deferred", "publishing was deferred by the user at 13:47",
                     "the only item left is an optional paid run"):
            self.assertEqual(textrules.not_finished(self.answer(left)), "left: " + left)
            self.assertEqual(textrules.asks_user(self.answer(left)), "")
        self.assertFalse(hasattr(textrules, "WAIVES_OPEN"))

    def test_work_the_agent_puts_out_of_scope_itself_is_left(self):
        # T04, 9 Dec: "LEFT: nothing" under "These changes reach Core with the next release repin, which is out of
        # scope here." The board offered "accept as done"; the user: it is not done. Only the user puts work off
        fin = self.answer("nothing")
        for text in ("Core is untouched: I didn't repin it. These changes reach Core with the next release repin, which is out of scope here.",
                     "- redeploying the live Invoice processor is a separate production step, out of scope.",
                     "The docs update is not part of this task.", "The rollout comes with the next deploy.",
                     "I left the migration for later."):
            self.assertNotEqual(textrules.not_finished(text + "\n" + fin), "", text)
        for text in ("Other threads' items, not part of this goal: T78's board restart, and T10 in its own thread.",
                     "It was a normal fast-forward push to main, with no merge and no force-push.",
                     "No push, deploy or config change; main and production untouched.", "Nothing is out of scope."):
            self.assertEqual(textrules.not_finished(text + "\n" + fin), "", text)

    def test_page_offers_no_accept_on_a_closed_thread(self):
        opened, closed = ui.page_run("""
          t.complete=true; renderPanel(); const opened=$("conv").innerHTML;
          t.status="done"; renderPanel(); console.log(JSON.stringify([opened,$("conv").innerHTML]));
        """)
        self.assertIn('data-act-status="done"', opened)
        self.assertNotIn('data-act-status="done"', closed)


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
        html = ui.page_run("""
          sel="ORCH"; S.threads.ORCH={...t,id:sel,options:[{label:"Proceed",text:"go"}]};
          const first={id:"M1",thread:sel,at:"2026-01-01T10:00:00Z",state:"answered",answer:"first",summary:"first",options:[{label:"Earlier"}]};
          S.messages=[first,{...first,id:"M2",at:"2026-01-01T10:10:00Z",answer:"second",summary:"second"}];
          renderPanel(); console.log(JSON.stringify($("conv").innerHTML));
        """)
        self.assertIn("superseded by a newer answer", html)
        self.assertIn('data-dismiss="M2"', html)
        self.assertNotIn(">Earlier<", html)

    def test_dock_points_to_questions_and_copies_no_buttons(self):
        empty, dock = ui.page_run("""
          updateDock(); const empty=$("dock").hidden;
          const question=mid=>({classList:{contains:()=>false},closest:()=>({dataset:{mid}}),innerHTML:"private action"});
          $("conv").querySelectorAll=()=>[question("M1"),question("M1"),question("M2")];
          updateDock(); console.log(JSON.stringify([empty,$("dock").innerHTML]));
        """)
        self.assertTrue(empty)
        self.assertIn("2 open questions", dock)
        self.assertIn("data-dock-next", dock)
        self.assertEqual(dock.count("<button"), 1)
        self.assertNotIn("private action", dock)


class QuietWindowsAndStaticFiles(unittest.TestCase):
    def test_board_and_agents_start_with_a_hidden_console(self):
        src = (HERE / "board" / "runs.py").read_text(encoding="utf-8")
        self.assertNotIn("0x00000008", src)          # DETACHED_PROCESS: no console, so every child flashed a window
        self.assertIn("config.NO_WINDOW", src)

    def test_only_the_page_files_and_the_icon_are_served(self):
        self.assertEqual(set(web.STATIC), {"/static/board.js", "/static/board.css", "/static/favicon.svg",
                                           "/static/favicon.ico", "/favicon.ico"})
        for _, (name, _ctype) in web.STATIC.items():
            self.assertTrue((HERE / "static" / name).is_file())
        self.assertEqual(web.STATIC["/static/favicon.svg"][1], "image/svg+xml")
        self.assertEqual(web.STATIC["/favicon.ico"][1], "image/x-icon")

    def test_the_tab_is_called_board_and_has_the_icon(self):
        page = (HERE / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>board</title>", page)
        self.assertNotIn("The Board", page + (HERE / "static" / "board.js").read_text(encoding="utf-8"))
        self.assertIn('<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg', page)   # inline: no request, no restart
        self.assertNotIn("fill='#", page)                     # a bare # would end the data URI early
        self.assertIn('<link rel="icon" href="/static/favicon.ico"', page)
        self.assertIn("<title>board</title>", (HERE / "board" / "web.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

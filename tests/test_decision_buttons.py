"""Shown text that names a user decision always has a matching button, or drops it when the action is impossible
(T58 and T31, 4 Dec). Run:  python -I tests\\test_decision_buttons.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-buttons-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import buttons, config, decisions, prompts, store, summaries, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def actions(text):
    return [a for a, _ in buttons.decision_actions(text)]


class Detect(unittest.TestCase):
    def test_questions_are_found_facts_are_not(self):
        self.assertEqual(actions("Your call: whether to push it now."), ["push"])
        self.assertEqual(actions("Your call: check environment rules next, or merge to staging"), ["merge"])
        self.assertEqual(actions("Should I commit and push these changes?"), ["push"])
        self.assertEqual(actions("Merge #400 into staging?"), ["merge"])
        self.assertEqual(buttons.decision_actions("Nothing was pushed. It is saved on this computer only."), [])
        self.assertEqual(buttons.decision_actions("Your call: keep it local; I won't push."), [])
        self.assertEqual(actions("Decide whether or not to push it."), ["push"])

    def test_nouns_are_not_actions(self):
        for s in ("Should I fix the merge conflict?", "Was the push rejected by the hook?",
                  "Do you want push notifications enabled?", "Do you want the release notes updated?",
                  "Shall I rerun the release build?", "Please confirm the deploy target is staging."):
            self.assertEqual(buttons.decision_actions(s), [], s)

    def test_a_review_before_the_merge_does_not_carry_the_merge(self):
        t31 = [{"label": "Check environment rules", "text": "Check the environment rules next."},
               {"label": "Final review before merge", "text": "Run a final review before the merge to staging."}]
        self.assertFalse(buttons.button_carries(t31, "merge"))
        self.assertTrue(buttons.button_carries([*t31, {"label": "Merge to staging", "text": "Merge #400 into staging now."}], "merge"))
        self.assertFalse(buttons.button_carries([{"label": "Keep local", "text": "Keep it local, don't push."}], "push"))
        self.assertFalse(buttons.button_carries([{"label": "Check push permissions", "text": "Check the push permissions."}], "push"))

    def test_only_the_impossible_choice_is_dropped(self):
        self.assertEqual(buttons._drop_sentences("Your call: check environment rules next, or merge to staging", {"merge"}),
                         "Your call: check environment rules next.")
        self.assertEqual(buttons._drop_sentences("Your call: whether to push now or wait until CI passes?", {"push"}),
                         "Your call: wait until CI passes?")
        self.assertEqual(buttons._drop_sentences("Done. Your call: whether to push it now.", {"push"}), "Done.")


class Matching(unittest.TestCase):
    def setUp(self):
        self._state, self._save, self._can, self._log = store.state, store.save_and_push, buttons.release_possible, store.log_decision
        store.save_and_push = lambda *a, **k: None
        store.log_decision = lambda e: None
        store.state = {"threads": {}, "messages": []}

    def tearDown(self):
        store.state, store.save_and_push, buttons.release_possible, store.log_decision = self._state, self._save, self._can, self._log

    def thread(self, needs, summary, options):
        store.state["threads"]["T1"] = {"status": "need", "run": "idle", "cwd": "", "needs": needs, "options": options}
        store.state["messages"].append({"id": "a1", "thread": "T1", "answer": "x", "summary": summary, "subtitle": "Done."})
        return store.state["threads"]["T1"]

    def test_t58_push_is_offered_when_possible_and_own_buttons_stay(self):
        buttons.release_possible = lambda cwd, a, s="": (True, "1 local commit(s) not on the remote yet")
        own = [{"label": "close t58", "text": "Close T58.", "rec": True}, {"label": "close t51 too", "text": "Close T51."},
               {"label": "check quality", "text": "Quality review."}, {"label": "move to done", "text": "Move to done."}]
        t = self.thread("nothing", "Committed.\nYour call: whether to push it now.", own)
        self.assertTrue(buttons.match_decision_buttons("T1"))
        self.assertEqual([o["label"] for o in t["options"]], ["close t58", "close t51 too", "check quality", "move to done", "Push"])
        self.assertIn("whether to push it now", t["options"][-1]["text"])
        self.assertFalse(buttons.match_decision_buttons("T1"), "a second pass adds nothing")

    def test_t58_without_remote_drops_the_question(self):
        buttons.release_possible = lambda cwd, a, s="": (False, "the repository has no git remote")
        t = self.thread("nothing", "Committed locally.\nYour call: whether to push it now. Nothing else is open.",
                        [{"label": "close t58", "text": "Close T58.", "rec": True}])
        buttons.match_decision_buttons("T1")
        self.assertEqual(store.state["messages"][0]["summary"], "Committed locally.\nNothing else is open.")
        self.assertEqual([o["label"] for o in t["options"]], ["close t58"])

    def test_needs_line_is_never_left_empty(self):
        buttons.release_possible = lambda cwd, a, s="": (False, "the repository has no git remote")
        t = self.thread("Push to origin?", "Committed locally.", [])
        buttons.match_decision_buttons("T1")
        self.assertIn("no push possible here (the repository has no git remote)", t["needs"])
        self.assertTrue(t["options"], "a waiting thread always has buttons")

    def test_unknown_keeps_the_text_without_a_button(self):
        # the thread's folder isn't the repository (the orchestrator, a parent folder, a subfolder repo): the board can't tell
        buttons.release_possible = lambda cwd, a, s="": (None, "the thread's folder is not a git repository")
        t = self.thread("Your call: whether to push it now.", "Your call: whether to push it now.", [])
        self.assertFalse(buttons.match_decision_buttons("T1"))
        self.assertEqual(t["needs"], "Your call: whether to push it now.")
        self.assertEqual(store.state["messages"][0]["summary"], "Your call: whether to push it now.")
        self.assertEqual(t["options"], [])

    def test_t31_merge_gets_its_button_and_needs_line_counts(self):
        buttons.release_possible = lambda cwd, a, s="": (True, "the repository has a remote or another branch")
        t = self.thread("Your call: check environment rules next, or merge to staging?", "Fixes pushed; checks green.",
                        [{"label": "Check environment rules", "text": "Check the environment rules.", "rec": True},
                         {"label": "Final review before merge", "text": "Final review before the merge."}])
        buttons.match_decision_buttons("T1")
        self.assertEqual(t["options"][-1]["label"], "Merge")
        self.assertIn("merge to staging", t["options"][-1]["text"])
        self.assertEqual(len(t["options"]), 3)

    def test_running_or_deciding_threads_are_left_alone(self):
        buttons.release_possible = lambda cwd, a, s="": (True, "")
        t = self.thread("Your call: whether to push it now.", "", [])
        t["run"] = "running"
        self.assertFalse(buttons.match_decision_buttons("T1"))
        t["run"], t["deciding"] = "idle", True
        self.assertFalse(buttons.match_decision_buttons("T1"))
        self.assertEqual(t["options"], [])

    def test_thread_that_moved_on_during_the_git_check_is_left_alone(self):
        for change in ("done", "newer answer"):
            store.state = {"threads": {}, "messages": []}
            t = self.thread("Your call: whether to push it now.", "", [])

            def slow_check(cwd, a, s="", change=change, t=t):
                if change == "done":
                    t["status"] = "done"                     # the user clicked "move to done" meanwhile
                else:
                    store.state["messages"].append({"id": "a2", "thread": "T1", "answer": "new", "summary": "Newer."})
                return True, "1 local commit(s) not on the remote yet"
            buttons.release_possible = slow_check
            self.assertFalse(buttons.match_decision_buttons("T1"), change)
            self.assertEqual(t["options"], [], change)


class RealRepo(unittest.TestCase):
    """release_possible on throwaway repositories: no remote, ahead of an upstream, level with it, no upstream."""

    def setUp(self):
        buttons._RELEASE_CACHE.clear()
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-buttons-git-"))
        self.repo = self.root / "work"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.commit("a")

    def commit(self, name):
        (self.repo / f"{name}.txt").write_text(name)
        git(self.repo, "add", f"{name}.txt")
        git(self.repo, "commit", "-q", "-m", name)
        buttons._RELEASE_CACHE.clear()

    def remote(self):
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
        git(self.repo, "remote", "add", "origin", str(bare))

    def test_no_remote_no_push(self):
        self.assertEqual(buttons.release_possible(str(self.repo), "push"), (False, "the repository has no git remote"))
        self.assertEqual(buttons.release_possible(str(self.repo), "merge")[0], False)
        self.assertIn("push possible: no", buttons.release_facts(str(self.repo)))

    def test_upstream_level_ahead_and_commit_and_push(self):
        self.remote()
        git(self.repo, "push", "-q", "-u", "origin", "main")
        buttons._RELEASE_CACHE.clear()
        self.assertEqual(buttons.release_possible(str(self.repo), "push")[0], False, "level with its upstream")
        self.assertTrue(buttons.release_possible(str(self.repo), "push", "Should I commit and push it?")[0],
                        "uncommitted work: commit and push is possible")
        self.commit("b")
        ok, why = buttons.release_possible(str(self.repo), "push")
        self.assertTrue(ok)
        self.assertIn("1 local commit", why)
        self.assertTrue(buttons.release_possible(str(self.repo), "merge")[0])

    def test_branch_without_upstream_can_push(self):
        self.remote()
        git(self.repo, "checkout", "-q", "-b", "feature")
        buttons._RELEASE_CACHE.clear()
        self.assertTrue(buttons.release_possible(str(self.repo), "push")[0])

    def test_not_a_repo_or_detached_is_unknown(self):
        self.assertIsNone(buttons.release_possible(str(self.root), "push")[0])
        self.assertIn("push possible: can't tell", buttons.release_facts(str(self.root)))
        self.assertTrue(buttons.release_possible(str(self.root), "deploy")[0])
        self.remote()
        git(self.repo, "checkout", "-q", "--detach")
        buttons._RELEASE_CACHE.clear()
        self.assertIsNone(buttons.release_possible(str(self.repo), "push")[0])


class Startup(unittest.TestCase):
    def test_startup_matching_runs_in_the_background(self):
        seen = []
        saved = buttons.match_decision_buttons, store.state
        store.state = {"threads": {"T1": {}, "T2": {}}, "messages": []}
        buttons.match_decision_buttons = lambda tid: seen.append(tid)
        try:
            summaries.recheck_complete_at_start(wait=True)
        finally:
            buttons.match_decision_buttons, store.state = saved
        self.assertEqual(sorted(seen), ["T1", "T2"])


class Labels(unittest.TestCase):
    """Button labels are short whole phrases, never cut off mid-word with an ellipsis (4 Dec)."""

    def test_long_labels_keep_a_whole_short_phrase(self):
        cases = {"(1) When the thread's folder is not a git repo, or the check can't run, keep the text":
                     "(1) When the thread's folder",
                 "Merge #400 and #753 into staging after the final check passes": "Merge #400 and #753",
                 "Re-review the fix": "Re-review the fix",
                 "Your call: whether to push": "Your call: whether to push"}
        for raw, want in cases.items():
            got = textrules.button_label(raw)
            self.assertEqual(got, want)
            self.assertNotIn("…", got)

    def test_agent_engine_and_held_step_labels_are_short(self):
        opts = textrules.parse_summary("OPTION: Run the independent quality review of the whole board change now, then report | go")
        self.assertLessEqual(len(opts["options"][0]["label"]), textrules.LABEL_MAX)
        one = textrules.parse_summary("OPTION: I will run the independent quality review of the whole board change, then report")
        self.assertNotIn("…", one["options"][0]["label"])
        self.assertLessEqual(len(one["options"][0]["label"]), textrules.LABEL_MAX)
        d = textrules.parse_decision("DECISION: ask-user\nOPTION: Merge PR #400 into staging once the checks are green | Merge it.")
        self.assertLessEqual(len(d["options"][0]["label"]), textrules.LABEL_MAX)
        q = decisions.held_question({"q": "(1) When the thread's folder is not a git repo, keep the text and leave out the button"}, {})
        self.assertEqual([o["label"] for o in q["options"]], ["yes, go ahead", "not now"])
        self.assertIn("leave out the button", q["options"][0]["text"])

    def test_every_button_shows_its_full_message_as_a_tooltip(self):
        page = "".join((HERE / f).read_text(encoding="utf-8") for f in ("static/index.html", "static/board.js"))
        self.assertIn('data-act-opt="${i}" data-thread="${esc(t.id)}" title="${esc(o.text||o.label)}"', page)
        self.assertIn('data-i="${i}" title="${esc(o.text||o.label)}"', page)

    def test_thread_rules_ask_for_short_labels(self):
        self.assertIn("A button label is 2-4 plain words, at most 30 characters", prompts.RULES)


class Rules(unittest.TestCase):
    def test_thread_rules_say_run_read_only_checks(self):
        self.assertIn("Never offer a read-only check as a button", prompts.RULES)
        self.assertIn("then ask only what's left", prompts.RULES)

    def test_summary_rule_allows_a_possible_push(self):
        self.assertIn("only when\n  the board's facts below say a push is possible", prompts.SUMMARY_PROMPT)


if __name__ == "__main__":
    unittest.main()

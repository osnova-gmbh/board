"""The plain part of the failover (board/engines/handover.py): the order engines are tried in, which one takes a thread
over or re-homes it, and the note and row text. Pure functions, so these run without BOARD_DATA or the store; the
board's own wiring of them is tested in tests/test_continuity.py.
Run:  python -I tests/test_engines_handover.py
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from board import continuity
from board.engines import handover
from board.engines.limits import account

ORDER = ["claude", "pi", "codex", "antigravity"]


class TheRotation(unittest.TestCase):
    def test_paid_engines_go_last_and_the_rest_keep_their_order(self):
        self.assertEqual(handover.paid_last(["pi", "codex", "claude"]), ["codex", "claude", "pi"])

    def test_after_the_failed_one_then_round_to_the_start_with_pi_last(self):
        self.assertEqual(handover.rotation(ORDER, "codex"), ["antigravity", "claude", "pi"])
        self.assertEqual(handover.rotation(ORDER, "claude"), ["codex", "antigravity", "pi"])

    def test_an_engine_outside_the_order_has_no_rotation(self):
        self.assertEqual(handover.rotation(ORDER, "fixture-agent"), [])

    def test_continuity_reexports_the_same_helpers(self):
        self.assertIs(continuity.paid_last, handover.paid_last)
        self.assertEqual(continuity.PAID_LAST, handover.PAID_LAST)


class OpenFailovers(unittest.TestCase):
    NOW = "2026-12-29T12:00:00Z"
    FAILOVERS = (
        {"from": "claude", "until": "2026-12-29T13:00:00Z"},
        {"from": "claude", "until": "2026-12-29T15:00:00Z"},
        {"from": "codex", "until": "2026-12-29T11:00:00Z"},                          # over
        {"from": "pi", "until": "2026-12-29T18:00:00Z", "clearedAt": "x"},            # cleared
    )

    def test_only_open_ones_count_with_their_latest_end(self):
        self.assertEqual(handover.gone_until(self.FAILOVERS, self.NOW, account), {"claude": "2026-12-29T15:00:00Z"})
        self.assertEqual(handover.out_accounts(self.FAILOVERS, self.NOW, account), {"claude"})


class PickNext(unittest.TestCase):
    def test_the_first_usable_engine_of_the_rotation(self):
        self.assertEqual(handover.pick_next(ORDER, "claude", lambda e: e != "codex"), "antigravity")

    def test_nothing_usable_leaves_the_thread_where_it_is(self):
        self.assertEqual(handover.pick_next(ORDER, "claude", lambda e: False), "")
        self.assertEqual(handover.pick_next(ORDER, "unknown", lambda e: True), "")

    def test_a_kept_engine_is_the_last_resort_and_only_when_allowed(self):
        asked = []

        def spare_ok():
            asked.append(1)
            return True
        usable = {"codex", "pi"}.__contains__
        self.assertEqual(handover.pick_next(ORDER, "claude", usable, kept="codex".__eq__, spare_ok=spare_ok), "pi")
        self.assertEqual(asked, [], "spare_ok is asked only when no other engine is left")
        self.assertEqual(handover.pick_next(ORDER, "claude", "codex".__eq__, kept="codex".__eq__, spare_ok=spare_ok),
                         "codex")
        self.assertEqual(handover.pick_next(ORDER, "claude", "codex".__eq__, kept="codex".__eq__), "")


class PickRehome(unittest.TestCase):
    BEFORE = "2026-12-30T00:00:00Z"

    def test_an_engine_that_is_in_now_wins(self):
        back = {"codex": "2026-12-29T14:00:00Z", "antigravity": ""}.get
        self.assertEqual(handover.pick_rehome(ORDER, "claude", lambda e: True, lambda e: back(e, ""),
                                              before=self.BEFORE, account=account), ("antigravity", ""))

    def test_else_the_one_back_soonest_before_the_deadline(self):
        back = {"codex": "2026-12-29T16:00:00Z", "antigravity": "2026-12-29T14:00:00Z",
                "pi": "2026-12-31T00:00:00Z"}
        self.assertEqual(handover.pick_rehome(ORDER, "claude", lambda e: True, back.__getitem__,
                                              before=self.BEFORE, account=account),
                         ("antigravity", "2026-12-29T14:00:00Z"))
        self.assertEqual(handover.pick_rehome(ORDER, "claude", lambda e: True, back.__getitem__,
                                              before="2026-12-29T10:00:00Z", account=account), ("", ""))

    def test_the_failed_account_is_never_a_target(self):
        same = {"claude": "acct", "codex": "acct"}
        self.assertEqual(handover.pick_rehome(["claude", "codex"], "claude", lambda e: True, lambda e: "",
                                              before=self.BEFORE, account=lambda e: same.get(e, e)), ("", ""))

    def test_a_kept_engine_in_now_beats_waiting_when_allowed(self):
        back = {"codex": "", "antigravity": "2026-12-29T14:00:00Z", "pi": "2026-12-29T15:00:00Z"}
        args = (ORDER, "claude", lambda e: True, back.__getitem__)
        self.assertEqual(handover.pick_rehome(*args, before=self.BEFORE, account=account, kept="codex".__eq__,
                                              spare_ok=lambda: True), ("codex", ""))
        self.assertEqual(handover.pick_rehome(*args, before=self.BEFORE, account=account, kept="codex".__eq__),
                         ("antigravity", "2026-12-29T14:00:00Z"))


class DeciderAndReview(unittest.TestCase):
    def test_decider_order_drops_the_failed_and_unusable_and_puts_pi_last(self):
        self.assertEqual(handover.decider_order(["pi", "codex", "claude", "antigravity"], "codex",
                                                lambda e: e != "antigravity"), ["claude", "pi"])

    def test_decider_default_is_claude_after_codex_only(self):
        self.assertEqual(handover.decider_default("codex"), ["claude"])
        self.assertEqual(handover.decider_default("claude"), [])

    def test_review_candidates_follow_the_order_then_the_fallback_once_each(self):
        self.assertEqual(handover.review_candidates(["pi", "codex"]), ["codex", "claude", "pi"])
        self.assertEqual(handover.review_candidates([]), ["claude", "codex", "pi"])


class TheNote(unittest.TestCase):
    def test_history_keeps_the_newest_twelve_user_messages_and_the_turns(self):
        mine = [{"at": f"2026-12-29T10:{i:02d}:00Z", "text": f"ask  {i}\nmore"} for i in range(15)]
        turns = [{"engine": "codex", "at": "2026-12-29T11:00:00Z", "who": "user", "message": "do it",
                  "answer": "done\nit"}]
        text = handover.history_text(mine, turns, "/data/t.jsonl")
        self.assertNotIn("ask 2 more", text)
        self.assertIn("- 2026-12-29T10:03: ask 3 more", text)
        self.assertIn("THE LAST 1 TURNS (the board's transcript, /data/t.jsonl):", text)
        self.assertIn("- [codex, 2026-12-29T11:00] user: do it\n  answer: done it", text)
        self.assertEqual(handover.history_text([], []), "")

    def test_note_names_the_move_the_goal_the_wip_and_the_branch(self):
        note = handover.note_text(old="claude", new="codex", why="usage limit", clock="11:01", goal="fix it",
                                  cwd="/w", done="half", left="tests", history="H", wip="abc123", branch="b1")
        lines = note.split("\n")
        self.assertEqual(lines[0], "(board: claude ended at its usage limit at 11:01; you continue the same thread on "
                                   "codex. Don't redo or undo what is done: check the files and the history first.)")
        self.assertEqual(lines[1:4], ["GOAL: fix it", "WHERE: /w · done so far: half · left: tests", "H"])
        self.assertIn("committed on the thread's branch as abc123", note)
        self.assertIn("git fetch origin b1", note)
        self.assertIn("in a worktree of its own", note)

    def test_a_move_to_the_cloud_says_what_cannot_be_read(self):
        with_branch = handover.note_text(old="codex", new="claude", why="quota", clock="09:00", branch="b2",
                                         to_cloud=True)
        self.assertIn("ran in a codex cloud session; its pushed work is on branch b2", with_branch)
        without = handover.note_text(old="codex", new="claude", why="quota", clock="09:00", to_cloud=True)
        self.assertIn("with no recorded pushed branch yet", without)

    def test_row_note(self):
        self.assertEqual(handover.row_note({"from": "claude", "to": "codex", "why": "usage limit"}),
                         "moved from claude to codex: usage limit")
        self.assertEqual(handover.row_note({"note": "next run on claude at 11:01"}), "next run on claude at 11:01")
        self.assertEqual(handover.row_note({}), "")

    def test_when_text(self):
        now = "2026-12-29T10:00:00Z"
        self.assertEqual(handover.when_text("", now), "its reset")
        self.assertRegex(handover.when_text("2026-12-29T12:00:00Z", now), r"^\d\d:\d\d$")
        self.assertRegex(handover.when_text("2027-01-05T12:00:00Z", now), r"^[1-9]\d? Jan$")


if __name__ == "__main__":
    unittest.main()

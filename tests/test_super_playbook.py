"""Super's playbook rules (board/super_playbook.py, prompts/super-prompt.md): crisp replies, delegation, the sketch-first
gate, receipts and conflict-free waves."""
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from board import super_playbook as sp


class TestSuperPlaybook(unittest.TestCase):
    def test_prompt_ships_every_core_rule(self):
        names = sp.rule_names()
        for want in ("crisp", "delegate", "control-rounds", "waves", "receipts", "sketch-first", "cleanup",
                     "queue-order", "forks", "identity", "proof", "recover", "heartbeat", "delta", "delegated-memory",
                     "count-every-ask", "use-capacity", "small-tasks", "no-invented-names"):
            self.assertIn(want, names)
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(r["text"] for r in sp.rules()))
        text = (HERE / "prompts" / "super-prompt.md").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"[A-Za-z]:\\\\Users")

    def test_crisp_caps_at_a_sentence_end(self):
        long = " ".join(["Three threads are working on the release."] * 30)
        out = sp.crisp(long)
        self.assertLessEqual(len(out), sp.MAX_REPLY_CHARS)
        self.assertTrue(out.endswith("."))
        self.assertEqual(sp.crisp("  short\n\n reply  "), "short reply")
        word = sp.crisp("x" * 1000, limit=50)
        self.assertLessEqual(len(word), 50)
        self.assertTrue(word.endswith("…"))

    def test_heavy_work_and_ui_changes_are_recognised(self):
        for heavy in ("implement the retry queue", "research flaky CI", "fix the login bug", "write tests for waits"):
            self.assertTrue(sp.is_heavy(heavy), heavy)
        for light in ("status", "how are we", "go active", "rules"):
            self.assertFalse(sp.is_heavy(light), light)
        self.assertTrue(sp.is_ui_change("restyle the settings page header"))
        self.assertTrue(sp.is_ui_change("make the button bigger on mobile view"))
        self.assertFalse(sp.is_ui_change("fix the merge queue"))
        self.assertTrue(sp.sketch_chosen("go with option 2 for the header"))
        self.assertFalse(sp.sketch_chosen("restyle the header"))

    def test_receipts_carry_clickable_links(self):
        self.assertEqual(sp.link("T12"), "/#T12")
        self.assertEqual(sp.link("<b>x</b>"), "/#bxb")
        self.assertEqual(sp.receipt("delegated", ["ORCH"]), "Receipt: delegated → /#ORCH.")
        self.assertEqual(sp.receipt("nothing"), "Receipt: nothing.")

    def test_waves_never_share_a_file(self):
        tasks = sp.parse_wave_spec("T1 board/a.py board/b.py; T2 board/c.py; T3 board/A.py; T4; T5 board\\b.py static/x.js;"
                                   " T6 static/y.js")
        self.assertEqual([t["id"] for t in tasks], ["T1", "T2", "T3", "T4", "T5", "T6"])
        waves = sp.plan_waves(tasks)
        self.assertEqual(waves, [["T1", "T2", "T6"], ["T3", "T5"], ["T4"]])
        self.assertEqual(sp.wave_conflicts(tasks, waves), [])
        self.assertEqual(sp.wave_conflicts(tasks, [["T1", "T3"]]), [("T1", "T3", "board/a.py")])
        narrow = sp.plan_waves(tasks, max_width=2)
        self.assertTrue(all(len(w) <= 2 for w in narrow))
        self.assertEqual(sp.wave_conflicts(tasks, narrow), [])
        self.assertEqual(sorted(i for w in narrow for i in w), sorted(t["id"] for t in tasks))
        self.assertIn("wave 1: T1, T2, T6", sp.format_waves(waves))
        with self.assertRaises(ValueError):
            sp.plan_waves([{"id": "A", "files": ["x"]}, {"id": "A", "files": ["y"]}])
        with self.assertRaises(ValueError):
            sp.plan_waves(tasks, max_width=0)


if __name__ == "__main__":
    unittest.main()

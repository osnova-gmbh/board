"""Regression tests for proposal buttons (3-6 options, primary first), the 5-variation prompt benchmark,
and left-hand keyboard shortcut helpers (A, S, D, Y/Z, X, C).

Run:  python -I -m pytest tests/test_proposal_buttons.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-prop-buttons-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

import proposal_button_eval as pbe
from test_index_ui import NODE, const, func, run

from board import buttons, config, decisions, prompts, status, store, summaries, textrules

assert config.DATA == TMP, "tests must never touch the real data folder"


class BenchmarkAndDocs(unittest.TestCase):
    def test_five_variations_and_five_scenarios_pick_v5_winner(self):
        report = pbe.evaluate_all()
        self.assertEqual(set(report["variations"].keys()), {"V1", "V2", "V3", "V4", "V5"})
        expected_scenarios = {
            "goal_reached",
            "review_must_fix",
            "ambiguous_question",
            "ci_merge_blocker",
            "restart_recovery",
        }
        for vid, v in report["variations"].items():
            self.assertEqual(set(v["scenarios"].keys()), expected_scenarios, vid)
        self.assertEqual(report["winner"], "V5")
        self.assertGreater(report["variations"]["V5"]["avg_total"], report["variations"]["V1"]["avg_total"])
        self.assertGreater(report["variations"]["V5"]["avg_total"], report["variations"]["V2"]["avg_total"])
        self.assertGreater(report["variations"]["V5"]["avg_total"], report["variations"]["V3"]["avg_total"])
        self.assertGreater(report["variations"]["V5"]["avg_total"], report["variations"]["V4"]["avg_total"])

    def test_evaluation_doc_exists_and_records_all_five_variations(self):
        doc = (ROOT / "docs" / "engines.md").read_text(encoding="utf-8")
        for token in ("V1", "V2", "V3", "V4", "V5", "goal_reached", "review_must_fix", "ambiguous_question",
                      "ci_merge_blocker", "restart_recovery", "Y/Z", "Winner"):
            self.assertIn(token, doc)

    def test_production_prompts_adopt_v5_three_to_six_primary_first_contract(self):
        self.assertIn("Prefer 3 concise, concrete OPTION lines by default", prompts.RULES)
        self.assertIn("up to 6", prompts.RULES)
        self.assertIn("primary recommended action first", prompts.RULES)
        self.assertIn("prefer 3 concise, concrete next steps", prompts.SUMMARY_PROMPT)
        self.assertIn("0 to 6 total", prompts.SUMMARY_PROMPT)
        self.assertIn("primary recommended action first", prompts.SUMMARY_PROMPT)
        dec_prompt = decisions.engine_prompt(
            "T1",
            {"id": "T1", "title": "test", "goal": "g", "cwd": str(TMP)},
            {"id": "m1", "thread": "T1", "answer": "DONE: x\nLEFT: y\nNEEDS YOU: choose\nGOAL REACHED: no"},
            {"done": "x", "left": "y", "needs": "choose", "goal_reached": "no", "options": []},
            [],
            [],
        )
        self.assertIn("up to 6", dec_prompt)
        self.assertIn("primary recommended action first", dec_prompt)


class ThreeToSixOptionPipeline(unittest.TestCase):
    def setUp(self):
        self._state = store.state
        self._save = store.save_and_push
        self._log = store.log_decision
        store.save_and_push = lambda *a, **k: None
        store.log_decision = lambda e: None
        store.state = {"threads": {}, "messages": [], "permissions": [], "batches": {}}

    def tearDown(self):
        store.state = self._state
        store.save_and_push = self._save
        store.log_decision = self._log

    def test_parse_summary_deduplicates_labels_and_marks_first_recommended(self):
        ans = "\n".join([
            "DONE: analyzed choices",
            "LEFT: pick path",
            "NEEDS YOU: Pick a path",
            "GOAL REACHED: no",
            "OPTION: Keep SQLite WAL | Stay on SQLite WAL mode.",
            "OPTION: keep sqlite wal | Duplicate label should be dropped.",
            "OPTION: Migrate to Postgres | Migrate the store to Postgres.",
            "OPTION: Run shadow benchmark | Run a dual-write shadow benchmark.",
            "OPTION: Defer until sprint 2 | Defer until next sprint.",
            "OPTION: I'll provision DB | Wait while I provision Postgres.",
            "OPTION: Write design memo | Draft the architecture note.",
        ])
        opts = textrules.parse_summary(ans)["options"]
        self.assertEqual(len(opts), 6)
        self.assertTrue(opts[0]["rec"])
        self.assertTrue(all(not o["rec"] for o in opts[1:]))
        self.assertEqual(opts[0]["label"], "Keep SQLite WAL")

    def test_generated_buttons_allows_up_to_six_and_keeps_safety_filters(self):
        raw = [
            {"label": f"Step {i} action", "text": f"Perform concrete step {i} and report."}
            for i in range(1, 9)
        ]
        raw.insert(2, {"label": "Delete old files", "text": "Delete the old worktree folders."})
        raw.insert(4, {"label": "Accept as done", "text": "Close the thread."})
        got = buttons.generated_buttons(raw)
        self.assertEqual(len(got), 6)
        self.assertEqual([o["label"] for o in got], [f"Step {i} action" for i in range(1, 7)])
        self.assertTrue(all(o["gen"] and o["rec"] is False for o in got))

    def test_order_primary_first_promotes_recommended_to_index_zero(self):
        opts = [
            {"label": "Second choice", "text": "Do second.", "rec": False},
            {"label": "Primary choice", "text": "Do primary.", "rec": True},
            {"label": "Third choice", "text": "Do third.", "rec": True},
        ]
        ordered = buttons.order_primary_first(opts)
        self.assertEqual([o["label"] for o in ordered], ["Primary choice", "Second choice", "Third choice"])
        self.assertEqual([o["rec"] for o in ordered], [True, False, False])

    def test_clean_options_deduplicates_labels_and_keeps_six(self):
        raw = [
            {"label": "Fix must-fix items", "text": "Fix the 2 must-fix items."},
            {"label": "fix must-fix items", "text": "Duplicate label."},
            {"label": "Fix must + should-fix", "text": "Fix all review findings."},
            {"label": "Defer should-fix", "text": "Fix only must-fix and defer should-fix."},
            {"label": "Explain finding 1", "text": "Explain why lock order matters."},
            {"label": "Pause PR #412", "text": "Hold PR #412 for now."},
            {"label": "Split follow-up PR", "text": "Move should-fix to a follow-up PR."},
        ]
        cleaned, notes = decisions.clean_options(raw)
        self.assertEqual(len(cleaned), 6)
        self.assertTrue(any("duplicate" in n for n in notes))

    def test_apply_decision_keeps_up_to_six_options_on_ask_user(self):
        tid = "T916"
        msg = {"id": "m1", "thread": tid, "state": "answered", "answer": "DONE: x\nLEFT: pick\nNEEDS YOU: Choose\nGOAL REACHED: no"}
        store.state["threads"][tid] = {
            "id": tid, "title": "Storage choice", "status": "working", "run": "idle",
            "cwd": str(TMP), "options": [], "asked": "Choose storage backend",
        }
        store.state["messages"].append(msg)
        six_opts = [{"label": f"Choice {i} path", "text": f"Take choice {i} and run tests."} for i in range(1, 8)]
        d = {
            "decision": "ask-user",
            "reason": "product storage choice belongs to the user",
            "classes": "only-you",
            "ask_user": "Which storage backend should we use?",
            "options": six_opts,
            "importance": "medium",
            "notify": [],
        }
        kind = decisions.apply_decision(
            tid, store.state["threads"][tid], msg,
            {"done": "x", "left": "pick", "needs": "Choose", "goal_reached": "no", "options": []},
            d, store.now(), source="engine", info={},
        )
        self.assertEqual(kind, "ask-user")
        saved = store.state["threads"][tid]["options"]
        self.assertEqual(len(saved), 6)
        self.assertEqual(saved[0]["label"], "Choice 1 path")
        self.assertTrue(saved[0]["rec"])

    def test_fallback_options_and_settle_unfinished_keep_up_to_six(self):
        six = [{"label": f"Step {i} now", "text": f"Run step {i}."} for i in range(1, 7)]
        fb = status.fallback_options({"options": six})
        self.assertEqual(len(fb), 6)
        self.assertTrue(fb[0]["rec"])

        tid = "T917"
        ans = "DONE: x\nLEFT: choose\nNEEDS YOU: Which option?\nGOAL REACHED: no\n" + "\n".join(
            f"OPTION: Path {i} plan | Execute path {i} and verify." for i in range(1, 7)
        )
        msg = {"id": "m2", "thread": tid, "state": "answered", "answer": ans}
        store.state["threads"][tid] = {"id": tid, "title": "t", "status": "working", "run": "idle", "options": []}
        store.state["messages"].append(msg)
        summaries.settle_unfinished(tid, store.state["threads"][tid], msg, "open", "Which option?", "test")
        self.assertEqual(len(store.state["threads"][tid]["options"]), 6)


@unittest.skipUnless(NODE, "node is not installed")
class LeftHandShortcutHelpers(unittest.TestCase):
    HELP = "\n".join([
        "const fetched={}, olderAutoTried=new Set(); let view='screens',scrPin=null,sel=null;",
        func("threadMsgs"), const("stripSummary"), func("mdb"), "const SCR_KEEP=30;",
        const("OPT_KEYS"), const("optKeyIndex"), const("isTypingTarget"),
        const("scrLastMsg"), const("scrLast"), const("scrBody"), const("FIXED_NEED"), const("DESTRUCTIVE"),
        const("scrSnoozedAway"), const("scrHidden"), const("scrNeeds"), const("scrLine"),
        "const sameAsk=()=>false, optTargets=()=>[];", func("dupOpts"),
        const("ACTIVE_ST"), const("sinceAnswer"), const("optSent"), const("optKey"), const("optOnWay"), const("optMark"), const("APP_ROUTES"), func("parseAppLink"), func("optLink"),
        func("scrOf"), func("scrButtons"),
    ])

    def test_key_mapping_supports_y_and_z_and_excludes_q_w_e(self):
        got = run(self.HELP + """
console.log(JSON.stringify({
  keys: OPT_KEYS,
  mapped: ['a','A','s','S','d','D','y','Y','z','Z','x','X','c','C'].map(optKeyIndex),
  unbound: ['q','Q','w','W','e','E','r','1',' '].map(optKeyIndex),
}));""")
        self.assertEqual(got["keys"], ["A", "S", "D", "Y/Z", "X", "C"])
        self.assertEqual(got["mapped"], [0, 0, 1, 1, 2, 2, 3, 3, 3, 3, 4, 4, 5, 5])
        self.assertEqual(got["unbound"], [-1] * 9)

    def test_typing_target_guard_blocks_all_editable_controls(self):
        got = run(self.HELP + """
const mk=(tag,ce=false)=>({
  isContentEditable: ce,
  closest(sel){ return sel.split(',').some(p=>p.trim()===tag) ? this : null; }
});
console.log(JSON.stringify({
  textarea: isTypingTarget(mk('textarea')),
  input: isTypingTarget(mk('input')),
  select: isTypingTarget(mk('select')),
  ceAttr: isTypingTarget(mk('[contenteditable]')),
  ceProp: isTypingTarget(mk('div', true)),
  dialog: isTypingTarget(mk('dialog')),
  menu: isTypingTarget(mk('[role="menu"]')),
  button: isTypingTarget(mk('button')),
  row: isTypingTarget(mk('tr')),
  nil: isTypingTarget(null),
}));""")
        for k in ("textarea", "input", "select", "ceAttr", "ceProp", "dialog", "menu"):
            self.assertTrue(got[k], k)
        for k in ("button", "row", "nil"):
            self.assertFalse(got[k], k)

    def test_screens_renders_up_to_six_buttons_with_accept_first_and_key_hints(self):
        opts = [{"label": f"Opt {i}", "text": f"Do opt {i}", "rec": i == 1} for i in range(1, 8)]
        got = run(self.HELP + f"""
S.threads = {{
  T1: {{id:'T1', title:'Six choices', status:'need', driver:'board', complete:false, options:{json.dumps(opts)}}},
  T2: {{id:'T2', title:'Goal reached', status:'need', driver:'board', complete:true, options:{json.dumps(opts)}}},
}};
const s1={{...scrOf(S.threads.T1), state:'open'}}, s2={{...scrOf(S.threads.T2), state:'open'}};
console.log(JSON.stringify({{
  t1Acts: s1.acts.map(a=>[a.label, a.primary]),
  t1Html: scrButtons(s1),
  t2Acts: s2.acts.map(a=>[a.label, a.primary]),
  t2Html: scrButtons(s2),
}}));""")
        self.assertEqual(len(got["t1Acts"]), 6)
        self.assertEqual(got["t1Acts"][0], ["Opt 1", True])
        self.assertEqual(got["t1Acts"][5], ["Opt 6", False])
        for idx, hint in enumerate(("A", "S", "D", "Y/Z", "X", "C")):
            self.assertIn(f'data-kbd-idx="{idx}" data-kbd="{hint}"', got["t1Html"])
            self.assertIn(f'<kbd class="kbd-hint" aria-hidden="true">{hint}</kbd>', got["t1Html"])

        self.assertEqual(len(got["t2Acts"]), 6)
        self.assertEqual(got["t2Acts"][0], ["accept", True])
        self.assertEqual(got["t2Acts"][1], ["Opt 1", False])
        self.assertEqual(got["t2Acts"][5], ["Opt 5", False])
        self.assertIn('data-kbd-idx="0" data-kbd="A"><kbd class="kbd-hint" aria-hidden="true">A</kbd>accept', got["t2Html"])
        self.assertIn('data-kbd-idx="1" data-kbd="S"><kbd class="kbd-hint" aria-hidden="true">S</kbd>Opt 1', got["t2Html"])
        self.assertIn('data-kbd-idx="3" data-kbd="Y/Z"><kbd class="kbd-hint" aria-hidden="true">Y/Z</kbd>Opt 3', got["t2Html"])
        self.assertIn('data-kbd-idx="5" data-kbd="C"><kbd class="kbd-hint" aria-hidden="true">C</kbd>Opt 5', got["t2Html"])


if __name__ == "__main__":
    unittest.main()

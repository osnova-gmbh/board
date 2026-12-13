"""The page's own functions for a research thread's result (static/board.js): the one-line summary of what became of
its recommended actions, and the result block with the digest and each action's thread or "your choice".
Run:  python -I tests\\test_followups_page.py
"""
import json
import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, const

HELPERS = "\n".join([
    const("esc"),
    "let S={threads:{T06:{id:'T06',status:'working'},T07:{id:'T07',status:'need',startWhen:{text:'T06 is done'}}}};",
    const("followState"), const("followSum"), const("followOf"), const("followLine"), const("followBlock"),
])

F = {"found": "Four layers fit.", "recommends": "Fix the hook first.", "costs": "Eight changes.", "actions": [
    {"id": "1", "title": "hook error asks", "after": [], "where": "starts", "why": "", "thread": "T06"},
    {"id": "2", "title": "never-touch paths", "after": ["1"], "where": "starts", "why": "", "thread": "T07"},
    {"id": "3", "title": "prompt guard <b>", "after": ["2"], "where": "user", "why": "an optional extra"},
    {"id": "4", "title": "more", "after": [], "where": "starts", "why": ""}]}


def run(expr):
    out = subprocess.run([NODE, "-e", HELPERS + f"\nconsole.log(JSON.stringify({expr}));"], capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@unittest.skipUnless(NODE, "needs node")
class ResultOnThePage(unittest.TestCase):
    def test_the_summary_line(self):
        t = json.dumps({"followups": F})
        self.assertEqual(run(f"followSum({t})"), "4 follow-ups: 2 started, 1 wait for your choice, 1 not made yet")
        self.assertEqual(run("followSum({followups:{missing:true}})"), "finished without its list of recommended actions")
        self.assertEqual(run("followSum({followups:{actions:[]}})"), "nothing to follow up")
        self.assertEqual(run("followSum({})"), "")

    def test_the_block_shows_the_digest_and_each_action(self):
        html = run(f"followBlock({json.dumps({'followups': F})})")
        for want in ("found</b> Four layers fit.", "recommends</b> Fix the hook first.", "costs</b> Eight changes.",
                     "hook error asks", "T06 · working", "T07 · waits to start", "your choice: an optional extra",
                     "(after 2)", "to be made into a thread", 'data-goto="T06"'):
            self.assertIn(want, html)
        self.assertIn("prompt guard &lt;b&gt;", html)           # text is escaped

    def test_a_follow_up_names_its_source_and_action(self):
        line = run("(()=>{ S.threads.T12={followups:" + json.dumps(F) + "}; return followLine({followUpOf:{thread:'T12',action:'3'}}); })()")
        self.assertIn("follow-up of T12 · prompt guard &lt;b&gt;", line)
        self.assertEqual(run("followLine({})"), "")

    def test_no_block_without_a_result(self):
        self.assertEqual(run("followBlock({})"), "")
        self.assertIn("no list of recommended actions", run("followBlock({followups:{missing:true}})"))


if __name__ == "__main__":
    unittest.main()

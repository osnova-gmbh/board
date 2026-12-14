"""T514: a thread whose agent reported GOAL REACHED: yes but that the board has not judged complete (T116, T224: only
"check quality" showed) still offers "accept as done" on its row, with "check quality" beside it.
Run:  python -I tests/test_accept_on_claimed_done.py"""
import json
import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, const, func

QUALITY = {"label": "check quality", "text": "q", "review": "quality", "rec": False}


def row(t, running=False):
    body = ("const S={messages:[]}; const esc=s=>String(s); const isOrch=t=>!!t&&t.id==='ORCH';\n"
            "const isRunning=t=>" + str(running).lower() + "; const parked=t=>!!t.parked;\n" + const("claimsOnly") + "\n"
            f"console.log(JSON.stringify(claimsOnly({json.dumps(t)})));")
    r = subprocess.run([NODE, "-"], input=body, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


class AcceptOnClaim(unittest.TestCase):
    def test_t116_like_claims_done_not_complete(self):
        t = {"id": "T116", "status": "need", "complete": False, "claimsDone": True, "options": [QUALITY]}
        self.assertTrue(row(t))

    def test_t224_like_old_thread_without_size(self):
        self.assertTrue(row({"id": "T224", "status": "need", "claimsDone": True, "options": [QUALITY]}))

    def test_not_for_unclaimed_complete_done_orch_or_running(self):
        self.assertFalse(row({"id": "T1", "status": "need", "claimsDone": False}))
        self.assertFalse(row({"id": "T1", "status": "need", "complete": True, "claimsDone": True}))
        self.assertFalse(row({"id": "T1", "status": "done", "claimsDone": True}))
        self.assertFalse(row({"id": "ORCH", "status": "need", "claimsDone": True}))
        self.assertFalse(row({"id": "T1", "status": "need", "claimsDone": True}, running=True))
        self.assertFalse(row({"id": "T1", "status": "need", "claimsDone": True, "parked": {"on": "you"}}))

    def test_row_and_detail_use_it(self):
        js = (pathlib.Path(__file__).resolve().parent.parent / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn("const optBtns = claimBtn + ", js)
        self.assertIn("doneQ+doneQc+", js)


if __name__ == "__main__":
    unittest.main()

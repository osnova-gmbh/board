"""First-sight notes: the first time a control the board added is on the page, one line says what it is and why; each
shows once (the page remembers which). Run in node on the page's own code.
Run:  python -m pytest tests/test_first_sight_notes.py -q -p no:cacheprovider
"""
import json
import pathlib
import re
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_index_ui as ui

CODE = "\n".join(["const $=id=>({panelview:{}}[id.replace('-','')]||null);", ui.const("NEWS"), ui.const("newsDue")])


def due(seen, messages=(), panel=False):
    pv = "const $=id=>id==='panel-view'&&%s?{}:null;" % ("true" if panel else "false")
    body = (pv + f"S.messages={json.dumps(list(messages))};"
            + ui.const("NEWS") + ui.const("newsDue")
            + f"const n=newsDue({json.dumps(list(seen))}); console.log(JSON.stringify(n?n.id:null));")
    return ui.run(body)


@unittest.skipUnless(ui.NODE, "node is not installed")
class Notes(unittest.TestCase):
    def test_nothing_is_new_when_the_control_is_not_there(self):
        self.assertIsNone(due([]))

    def test_the_queue_note_comes_with_the_first_waiting_message(self):
        self.assertEqual(due([], [{"principal": "user", "state": "queued", "thread": "T1", "text": "x"}]), "queue")

    def test_an_agents_or_orchestrators_message_in_the_queue_is_no_user_queue(self):
        self.assertIsNone(due([], [{"state": "queued", "thread": "T1", "from_agent": True}, {"state": "queued", "by_orch": True}]))

    def test_the_screens_note(self):
        self.assertEqual(due([], panel=True), "screens")

    def test_each_shows_once(self):
        self.assertIsNone(due(["queue", "screens"], [{"state": "queued", "thread": "T1"}], panel=True))
        self.assertEqual(due(["queue"], [{"state": "queued", "thread": "T1"}], panel=True), "screens")


class Wiring(unittest.TestCase):
    JS = ui.PAGE

    def test_each_note_says_what_is_new_in_one_sentence(self):
        texts = re.findall(r'text:"(New: [^"]+)"', self.JS)
        self.assertGreaterEqual(len(texts), 2)
        for t in texts:
            self.assertEqual(t.count(". "), 0, t)          # one sentence, one line

    def test_a_shown_note_is_remembered_and_never_over_a_click(self):
        self.assertIn('localStorage.setItem(NEWS_KEY,JSON.stringify(seen.concat(n.id)))', self.JS)
        self.assertIn("if(note&&Date.now()<note.until) return;", self.JS)
        self.assertIn("setInterval(()=>{ if(connected) showNews(); },3000);", self.JS)


if __name__ == "__main__":
    unittest.main()

"""Every message shows its time in its 'who' line, not only in a hover tooltip a phone never shows (14 Dec).

hh:mm, with the day before it when it is not today. The chat's lines and the screens' cards use the same helper.
Run:  python -I tests\\test_visible_times.py
"""
import json
import re
import subprocess
import sys
import pathlib
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, const

WHO = re.findall(r'<span class="who">((?:(?!</span>).)*)</span>', PAGE)


class VisibleTimes(unittest.TestCase):
    def test_every_message_line_carries_its_time(self):
        lines = [w for w in WHO if "${" in w and re.search(r"answerBy|board|you|senderOf|agent", w)]
        self.assertGreaterEqual(len(lines), 12, lines)
        for w in lines:
            if "who-" in w or "changed" in w:
                continue
            self.assertRegex(w, r"whenTag\(|when\(", w)

    def test_screens_card_and_waiting_message_show_the_time(self):
        self.assertIn('class="scr-n scr-at"', PAGE)
        self.assertIn("scr-mine-who\">you${whenTag(m.at)}", PAGE)

    @unittest.skipUnless(NODE, "needs node")
    def test_short_time_and_day(self):
        code = ("const esc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;');\n" + const("hm") + "\n"
                + re.search(r"^  const when=.*?(?=^  const nothing)", PAGE, re.S | re.M).group(0) + "\n"
                + "const now=new Date(), y=new Date(now-86400000*3); y.setHours(9,5,0,0); const t=new Date(); t.setHours(14,32,0,0);\n"
                + "console.log(JSON.stringify([when(t.toISOString()),when(y.toISOString()),when(''),when('nope'),whenTag(t.toISOString()),whenTag(null)]));")
        out = json.loads(subprocess.run([NODE, "-e", code], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out[0], "14:32")
        self.assertRegex(out[1], r"^\d{1,2} [A-Z][a-z]{2} 09:05$")
        self.assertEqual(out[2:4], ["", ""])
        self.assertEqual(out[4], ' <span class="when"> · 14:32</span>')
        self.assertEqual(out[5], "")


if __name__ == "__main__":
    unittest.main()

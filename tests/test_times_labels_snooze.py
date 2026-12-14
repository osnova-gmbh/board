"""14 Dec correction: screens mode is the chat in another design: same messages, same labels; times 24-hour, on hover only.

1. every hh:mm is 24-hour whatever the browser's locale (no '02:58 am'); a message's time is in its title only: no visible
   copy in its 'who' line or its status line, for every sender
2. an agent's message is labelled 'agent'
3. a snoozed thread has no screen until its snooze ends
Run:  python -I tests\\test_times_labels_snooze.py
"""
import json
import os
import re
import subprocess
import sys
import pathlib
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, const, func

WHO = re.findall(r'<span class="who">((?:(?!</span>).)*)</span>', PAGE)


class TimesOnHoverOnly(unittest.TestCase):
    def test_no_who_line_carries_a_time(self):
        self.assertGreaterEqual(len(WHO), 12)
        for w in WHO:
            self.assertNotIn("hm(", w, w)
            self.assertNotIn("hmd(", w, w)
            self.assertNotIn("when", w, w)

    def test_no_message_status_line_carries_a_time(self):
        st = re.search(r"const st = m\.state===.*?: m\.state;", PAGE, re.S).group(0)
        self.assertNotIn("hm(", st)
        self.assertNotIn("since", st)

    def test_screens_cards_and_waiting_lines_show_no_message_time(self):
        self.assertNotIn("scr-at", PAGE)
        self.assertNotIn("whenTag", PAGE)
        self.assertNotIn("earlier in this thread (${hi.items.length})</summary>${hi.items.map(x=>`<div class=\"message${x.role===\"user\"?\" user\":\"\"}\"><span class=\"who\">${x.role===\"user\"?\"you\":\"agent\"} · ${esc(hmd", PAGE)

    def test_every_message_has_its_time_as_a_tooltip(self):
        self.assertGreaterEqual(len(re.findall(r'class="message[^"]*"[^>]*title="\$\{esc\(hm\(', PAGE)), 6)


@unittest.skipUnless(NODE, "needs node")
class TwentyFourHour(unittest.TestCase):
    def run_js(self, tz, locale):
        code = ("const esc=s=>String(s);\n" + const("hm") + "\n" + func("untilText") + "\n" + func("hmd") + "\n"
                + "const mk=(h,m)=>{const d=new Date(); d.setHours(h,m,0,0); return d.toISOString()};\n"
                + "const far=new Date(Date.now()+3*86400000); far.setHours(14,58,0,0);\n"
                + "console.log(JSON.stringify([hm(mk(14,58)),hm(mk(0,5)),hm(mk(2,58)),untilText(mk(23,59)),untilText(far.toISOString()),hmd(mk(15,7))]));")
        env = {**os.environ, "TZ": tz, "LC_ALL": locale, "LANG": locale}
        return json.loads(subprocess.run([NODE, "-e", code], capture_output=True, text=True, check=True, env=env).stdout)

    def test_never_am_pm_whatever_the_locale(self):
        for tz, loc in (("America/New_York", "en_US.UTF-8"), ("Europe/Berlin", "de_DE.UTF-8"), ("Asia/Kolkata", "en_IN.UTF-8")):
            got = self.run_js(tz, loc)
            self.assertEqual(got[:3], ["14:58", "00:05", "02:58"], (tz, got))
            for t in got:
                self.assertNotRegex(t.lower(), r"\b[ap]\.?m\b", (tz, got))
            self.assertRegex(got[3], r"^\d\d:\d\d$")
            self.assertRegex(got[4], r"14:58$")
            self.assertRegex(got[5], r"15:07$")


class AgentLabel(unittest.TestCase):
    def test_just_agent(self):
        self.assertNotIn("an agent (not you)", PAGE)
        self.assertIn('?"orchestrator order"+(m.ref?" "+esc(m.ref):""):"agent")', PAGE)


class SnoozedHasNoScreen(unittest.TestCase):
    def test_scr_needs_leaves_snoozed_out(self):
        self.assertNotIn("scrSnoozedWait", PAGE)
        self.assertIn('tabOf(t)==="need"&&!snoozed(t)', PAGE)


if __name__ == "__main__":
    unittest.main()

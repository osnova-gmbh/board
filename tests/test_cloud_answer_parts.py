"""A cloud answer read again in parts (cloud_runner.fetch_full) through the log as the real one shows it.

The real get_run_log shows a message up to about 2,000 characters but a tool output only up to about 400 (every
tool_result line of a live session in Dec 2026 ended "… [+1102 chars]" after 398 characters). The parts the runner asked
for were 1,400 characters of base64, so each came back cut, "part 1 came back unreadable", and release assessments
with seven WORKER_REPORT blocks (9 kB) never arrived whole. Here the real FETCH_SCRIPT runs on a transcript holding such
an answer (same layout: shared context, seven WORKER_REPORT_START/END blocks each with a RECEIPT_JSON, closing lines,
over 7,000 characters; its words are made up, the real one is a customer's), each part's output is cut the way the real
log cuts a tool output, and the runner must put the whole answer back. Run: python -I tests\\test_cloud_answer_parts.py
"""
import base64
import hashlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import cloud_runner as cr

TOOL_CUT = 400
SKILLS = ["verify-authentication-policy", "verify-authorization-policy", "verify-network-policy",
          "review-defense-in-depth", "design-control-challenge", "replay-control-fixture", "retire-assurance-stage"]


def worker_answer():
    """An answer of the shape the release assessments return: over 7,000 characters, seven reports with receipts."""
    out = ["Decision abc12345: the reports for all 7 skills follow. Nothing was re-run and nothing was pushed.", "",
           "Shared context: repo `example/skill-package` at `0123456789ab`, worker `wave-1`, release `december-2026`.", ""]
    for i, skill in enumerate(SKILLS):
        out += [f"<!-- WORKER_REPORT_START {skill} -->",
                f"- Source layer only: {20 + i} files, no issuer, session-lifetime or renewal config (ü, é).",
                f"- Docs delegate identity to the backend (`references/commands.md:{130 + i}`).",
                f"- `runtime` and `cli` are inaccessible (clone auth failure, gh 403), so the check {i} is blocked.",
                "```json",
                json.dumps({"RECEIPT_JSON": {"task_key": f"december-2026:dec-d3:skill-package:0123456789ab:run/{skill}",
                                             "worker": "wave-1", "status": "blocked", "states": {"signed_in": "not_tested"},
                                             "metrics": {"files": 20 + i, "fixtures": 0}, "evidence": [
                                                 f"plugins/core/skills/{skill}/SKILL.md:{40 + i}", "references/commands.md:136"],
                                             "reason": "clone failed with 403; refs " + " ".join(
                                                 hashlib.sha256(f"{skill}{j}".encode()).hexdigest()[:20] for j in range(12))}}),
                "```", f"<!-- WORKER_REPORT_END {skill} -->", ""]
    out += ["MERGE REQUEST: example/skill-package#7 " + "ab" * 20, "DONE: all 7 reports are delivered, three checks blocked.",
            "LEFT: nothing.", "NEEDS YOU: nothing.", "GOAL REACHED: no."]
    return "\n".join(out)


def logged(text, kind):
    """One event as get_run_log shows it: on one line, a tool output cut after about 400 characters."""
    flat = " ".join(text.split())
    cut = TOOL_CUT if kind.startswith("tool_") else 2000
    return flat if len(flat) <= cut else flat[:cut - 2] + f"… [+{len(flat) - cut + 2} chars]"


class AnswerParts(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="board-parts-"))
        d = self.home / ".claude" / "projects" / "-home-user"
        d.mkdir(parents=True)
        self.answer = worker_answer()
        (d / "s.jsonl").write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-19T19:09:54Z", "message": {
            "role": "assistant", "content": [{"type": "text", "text": self.answer}]}}) + "\n", encoding="utf-8")
        self.shown = logged(self.answer, "assistant")

    def run_part(self, command, k):
        first, _, rest = command.partition("\n")
        script = rest.rsplit("\nEOF", 1)[0]
        args = shlex.split(first.split("<<", 1)[0])[2:]
        args[1] = str(k)
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        p = subprocess.run([sys.executable, "-I", "-", *args], input=script, capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=60)
        return (p.stdout + p.stderr).strip()

    def fetch(self, tamper=None):
        """cloud_runner.fetch_full against a session that runs the command once per part and whose log cuts as the real one."""
        sent, lines = [], []

        def send(cfg, sid, text):
            sent.append(text)
            command = text[text.index("python3 - "):]
            first = self.run_part(command, 0)
            n = int(re.search(r" 0/(\d+) ", first).group(1))
            for k in range(n):
                out = first if k == 0 else self.run_part(command, k)
                shown = logged(out, "tool_result")
                lines.append((f"2999-01-01T00:00:{min(k, 59):02d}.000", "tool_result", tamper(k, shown) if tamper else shown))
            lines.append(("2999-01-01T00:01:00.000", "result", "success"))

        with mock.patch.object(cr, "send", send), mock.patch.object(cr, "read_since", lambda *a: list(lines)), \
                mock.patch.object(cr.time, "sleep", lambda s: None), mock.patch.object(cr, "emit", lambda ev: None):
            result = cr.fetch_full({"poll": 1}, "session_x", self.shown)
        return result, lines

    def test_a_multi_part_answer_comes_through_whole(self):
        self.assertGreater(len(self.answer), 7000)
        self.assertTrue(cr.CUT.search(self.shown))                      # the log really cut the answer itself
        (text, why), lines = self.fetch()
        self.assertEqual(why, "")
        self.assertEqual(text, self.answer)                             # every character, line breaks and the closing lines
        self.assertEqual(text.count("WORKER_REPORT_START"), 7)
        self.assertEqual(text.count("RECEIPT_JSON"), 7)
        self.assertGreater(len(lines) - 1, 5)                           # in several parts
        for _, _, line in lines[:-1]:
            self.assertNotRegex(line, r"… \[\+\d+ chars\]")             # no part was cut by the log
            self.assertLess(len(line), TOOL_CUT)

    def test_a_long_old_style_part_is_refused_not_taken_for_the_answer(self):
        # what the live log showed of the old 1,400-character parts (T1240, Dec 2026): header, 298 base64 characters,
        # then the marker; the payload here is made up, its shape is the real one
        payload = base64.b64encode(os.urandom(300))[:298].decode()
        real_shape = ("BOARD_PART 47e9742906814ef9 0/3 " + hashlib.sha256(b"x").hexdigest() + " 2285 " + payload
                      + "… [+1102 chars]")
        (text, why), _ = self.fetch(tamper=lambda k, shown: real_shape.replace("0/3", f"{k}/3") if k == 0 else shown)
        self.assertIsNone(text)
        self.assertTrue(why, why)

    def test_a_part_cut_short_by_the_log_is_never_taken_for_the_answer(self):
        def cut(k, shown):
            return shown[:200] + "… [+120 chars]" if k == 0 else shown
        (text, why), _ = self.fetch(tamper=cut)
        self.assertIsNone(text)
        self.assertIn("cut part 1", why)


if __name__ == "__main__":
    unittest.main()

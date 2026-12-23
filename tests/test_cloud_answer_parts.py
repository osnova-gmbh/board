"""A real long cloud answer, read in parts, comes back byte for byte (cloud_runner.fetch_full).

tests/fixtures/cloud_answer/release_assessment_answer.md is a release assessment answer of the kind that went wrong on
19 Dec 2026: seven WORKER_REPORT blocks, each with its RECEIPT_JSON, and the closing lines, 8,902 bytes with line
breaks and non-ASCII text. It is the answer of a real cloud session (session_016igt9UYZSaUdfNtvXQgE2L, 9,000 bytes
before its names, repository, commit and worker id were replaced), made anonymous; its length and layout are the real one's.

The test runs the real FETCH_SCRIPT on a transcript holding that answer, once per part as the session does, cuts each
part's output the way get_run_log does (LOG_CUTS), and has the runner put the parts together. Run:
python -I tests\\test_cloud_answer_parts.py
"""
import base64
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
from board.runners import cloud_runner as cr

FIXTURE = HERE / "tests" / "fixtures" / "cloud_answer" / "release_assessment_answer.md"


def logged(text, kind):
    """One event as get_run_log shows it: on one line, cut after LOG_CUTS[kind] characters with "â€¦ [+N chars]"."""
    flat = " ".join(text.split())
    cut = cr.LOG_CUTS[kind]
    return flat if len(flat) <= cut else flat[:cut] + f"â€¦ [+{len(flat) - cut} chars]"


class RealAnswerInParts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.answer = FIXTURE.read_bytes()
        cls.text = cls.answer.decode("utf-8")
        cls.home = pathlib.Path(tempfile.mkdtemp(prefix="board-parts-"))
        d = cls.home / ".claude" / "projects" / "-home-user"
        d.mkdir(parents=True)
        entry = {"type": "assistant", "timestamp": "2026-12-19T19:09:54Z",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": cls.text}]}}
        (d / "session.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")

    def run_part(self, command, k):
        """What one Bash call of the BOARD_PART command prints, with k for its 0: the script runs in the home."""
        first, _, rest = command.partition("\n")
        script = rest.rsplit("\nEOF", 1)[0]
        args = shlex.split(first.split("<<", 1)[0])[2:]
        args[1] = str(k)
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        p = subprocess.run([sys.executable, "-I", "-", *args], input=script, capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=60)
        return (p.stdout + p.stderr).strip()

    def read_in_parts(self):
        """cloud_runner.fetch_full on a session that runs the command once per part, behind a log that cuts as the real one."""
        shown = logged(self.text, "assistant")
        self.assertRegex(shown, r"â€¦ \[\+\d+ chars\]$")                  # the log did cut the answer itself
        lines = []

        def send(cfg, sid, text):
            command = text[text.index("python3 - "):]
            first = self.run_part(command, 0)
            total = int(re.search(r" 0/(\d+) ", first).group(1))
            for k in range(total):
                out = first if k == 0 else self.run_part(command, k)
                lines.append((f"2999-01-01T00:00:{min(k, 59):02d}.000", "tool_result", logged(out, "tool_result")))
            lines.append(("2999-01-01T00:01:00.000", "result", "success"))
            return "2000-01-01T00:00:00.000"

        with mock.patch.object(cr, "send", send), mock.patch.object(cr, "read_since", lambda *a: list(lines)), \
                mock.patch.object(cr.time, "sleep", lambda s: None), mock.patch.object(cr, "emit", lambda ev: None), \
                mock.patch.object(cr, "say", lambda s: None):
            text, why = cr.fetch_full({"poll": 1}, "session_016igt9UYZSaUdfNtvXQgE2L", shown)
        return text, why, lines[:-1]

    def test_the_answer_is_rebuilt_byte_for_byte_from_its_parts(self):
        self.assertGreater(len(self.answer), 8000)
        self.assertIn(b"\n", self.answer)
        self.assertEqual(self.text.count("WORKER_REPORT_START"), 7)
        text, why, parts = self.read_in_parts()
        self.assertEqual(why, "")
        self.assertEqual(text.encode("utf-8"), self.answer)             # every byte, line breaks and closing lines too
        self.assertGreater(len(parts), 5)                               # in several parts, none left out
        for _, _, line in parts:
            self.assertNotRegex(line, r"â€¦ \[\+\d+ chars\]")             # the log cut no part
            self.assertLess(len(line), cr.LOG_CUTS["tool_result"])

    def test_a_part_and_the_number_of_calls_stay_within_what_the_log_shows(self):
        # 240 compressed bytes are 320 base64 characters; with "BOARD_PART nonce k/n sha length " the line is under
        # LOG_CUTS["tool_result"] (400). 250 parts of 240 bytes: answers of up to 60 kB compressed.
        self.assertEqual(len(base64.b64encode(bytes(cr.PART_BYTES))), 320)
        self.assertEqual(cr.MAX_PARTS, 250)
        header = f"BOARD_PART {'0' * 16} {cr.MAX_PARTS - 1}/{cr.MAX_PARTS} {'0' * 16} {cr.MAX_PARTS * cr.PART_BYTES} "
        self.assertLess(len(header) + 320, cr.LOG_CUTS["tool_result"])


if __name__ == "__main__":
    unittest.main()

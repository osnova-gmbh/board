"""Recognising an account notice (board/engines/limits.py): it reads every real notice sample the way the board's
continuity module does, takes what the host knows of an account's reset as an argument, and imports nothing of the board
outside board/engines/. Run:  python -I tests\\test_engine_limits.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-engine-limits-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import continuity, limits
from board.engines import limits as recognise

FIXTURES = HERE / "tests" / "fixtures" / "continuity"


def fixtures():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIXTURES.glob("*.json"))}


class Recognition(unittest.TestCase):
    def test_every_notice_sample_reads_the_same_in_the_board_and_in_the_engines(self):
        for name, f in fixtures().items():
            with self.subTest(name):
                old, new = continuity.classify(f["engine"], f["text"]), recognise.classify(f["engine"], f["text"])
                self.assertEqual(new.get("kind", ""), f["kind"])
                self.assertEqual({k: v for k, v in old.items() if k != "until"}, {k: v for k, v in new.items() if k != "until"})
                self.assertAlmostEqual(recognise.secs(old.get("until", "")), recognise.secs(new.get("until", "")), delta=5)

    def test_the_trailing_banners_and_the_log_read_the_same(self):
        for name, f in fixtures().items():
            with self.subTest(name):
                self.assertEqual(continuity.classify_trailing(f["engine"], f["text"]).get("kind"),
                                 recognise.classify_trailing(f["engine"], f["text"]).get("kind"))
        log = pathlib.Path(os.environ["BOARD_DATA"]) / "codex.jsonl"
        log.write_text(json.dumps({"type": "error", "message": fixtures()["codex-limit"]["text"]}) + "\n", encoding="utf-8")
        self.assertEqual(recognise.from_log("codex", str(log)).get("kind"), "limit")
        self.assertEqual(continuity.from_log("codex", str(log)).get("kind"), "limit")
        self.assertEqual(recognise.log_errors(str(log)), continuity.log_errors(str(log)))

    def test_the_board_names_for_the_moved_code_are_the_engines_own(self):
        self.assertIs(continuity.SIGNATURES, recognise.SIGNATURES)
        self.assertIs(continuity.TRAILING_SIGNATURES, recognise.TRAILING_SIGNATURES)
        self.assertIs(continuity.ACCOUNT, recognise.ACCOUNT)
        self.assertIs(limits.notice, recognise.notice)
        self.assertEqual((limits.RETRY_SECS, limits.MARGIN_SECS), (recognise.RETRY_SECS, recognise.MARGIN_SECS))
        self.assertEqual(continuity.session_lost("no conversation found with session id abc"), {"kind": "session", "when": "", "until": ""})
        self.assertEqual(recognise.session_lost("all fine"), {})

    def test_a_known_reset_is_what_the_host_hands_in(self):
        now = 1_800_000_000.0
        back = recognise.stamp(now + 3 * 86400)
        no_time = "Dec 22"                               # a date with no time of day: no usable reset in the notice
        self.assertEqual(recognise.until(no_time, now), recognise.stamp(now + recognise.RETRY_SECS))
        self.assertEqual(recognise.until(no_time, now, "codex"), recognise.stamp(now + recognise.RETRY_SECS))
        self.assertEqual(recognise.until(no_time, now, "codex", known_reset=lambda e: back if e == "codex" else ""),
                         recognise.stamp(now + 3 * 86400 + recognise.MARGIN_SECS))
        self.assertEqual(recognise.until(no_time, now, "claude", known_reset=lambda e: back if e == "codex" else ""),
                         recognise.stamp(now + recognise.RETRY_SECS))
        sig = recognise.classify("codex", fixtures()["codex-limit"]["text"], known_reset=lambda e: back)
        self.assertEqual(sig["kind"], "limit")

    def test_the_recognition_imports_nothing_of_the_board_outside_the_engines(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import board.engines.limits; "
                "print(sorted(m for m in sys.modules if m.startswith('board') and not m.startswith('board.engines') and m != 'board'))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE)], capture_output=True, text=True, timeout=60, check=True)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr)


if __name__ == "__main__":
    unittest.main()

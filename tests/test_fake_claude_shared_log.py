"""The stand-in Claude Code's record file (tests/fixtures/continuity/fake_claude.py) when many calls write at once.

Real processes appending big lines to one file: every line must arrive whole, none lost or torn (on Windows a plain
append is a seek and a write, so two processes at once lost lines and the tests reading them failed now and then).
Run: python -I -m pytest tests/test_fake_claude_shared_log.py -q
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "continuity"

WRITER = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import fake_claude\n"
    "who, count, path = sys.argv[2], int(sys.argv[3]), sys.argv[4]\n"
    "for i in range(count):\n"
    "    fake_claude.append_line(path, json.dumps({'who': who, 'i': i, 'text': (who + str(i)) * 6000}))\n"
)


class SharedLog(unittest.TestCase):
    def test_lines_from_many_processes_all_arrive_whole(self):
        with tempfile.TemporaryDirectory(prefix="shared-log-") as d:
            log = pathlib.Path(d) / "calls.jsonl"
            writers = [subprocess.Popen([sys.executable, "-I", "-c", WRITER, str(FIXTURE), f"w{n}", "25", str(log)])
                       for n in range(8)]
            for p in writers:
                self.assertEqual(p.wait(timeout=120), 0)
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 8 * 25)
            self.assertEqual(sorted((r["who"], r["i"]) for r in rows), sorted((f"w{n}", i) for n in range(8) for i in range(25)))
            self.assertTrue(all(r["text"] == (r["who"] + str(r["i"])) * 6000 for r in rows))
            self.assertFalse(log.with_name("calls.jsonl.lock").exists())


if __name__ == "__main__":
    unittest.main()

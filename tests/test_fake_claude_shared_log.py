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

    def test_updating_a_working_session_never_frees_its_slot(self):
        probe = """
import sys, threading, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, sys.argv[1])
import fake_claude

control = {"dir": sys.argv[2], "max_working": 1}
sid = "session_working"
now = time.time()
session = {"events": [[now, "user", "task"], [now, "assistant", "working" * 100000]]}
fake_claude.save_session(control, sid, session)
start = threading.Barrier(2)

def update():
    start.wait()
    for update_number in range(80):
        session["update"] = update_number
        fake_claude.save_session(control, sid, session)

with ThreadPoolExecutor(max_workers=1) as pool:
    writes = pool.submit(update)
    start.wait()
    counts = []
    while not writes.done():
        with fake_claude.cloud_lock(control):
            counts.append(fake_claude.working(control, now))
        time.sleep(0.001)
    writes.result()
assert counts and all(count == 1 for count in counts), counts
"""
        with tempfile.TemporaryDirectory(prefix="shared-session-") as d:
            run = subprocess.run([sys.executable, "-I", "-c", probe, str(FIXTURE), d],
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()

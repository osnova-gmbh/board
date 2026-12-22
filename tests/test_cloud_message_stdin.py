"""The board's message to a Claude cloud session goes to the CLI on stdin, in one send, never on the command line
(Windows holds about 32,767 characters there, and a command line shows in process listings). The runner
(cloud_runner.py, a real process) runs against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py), which
reads its prompt from stdin as `claude -p --cloud <session>` does and records what it received. Run:
python -I tests\\test_cloud_message_stdin.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-stdin-"))
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
from board.runners import cloud_runner
import stand_in

ANSWER = "FAKE-LONG 300"            # a short answer: the log shows it whole, so the run needs no reads of its rest


def brief(n):
    """A brief of more than n characters in lines, with the facts the work needs at its end."""
    rows = [f"Step {i}: check module {i} and write down what you find, line by line." for i in range(n // 70)]
    return "\n".join(rows) + f"\nEvidence branch: evidence/wave-3b. Push the reports there. {ANSWER}"


class TheMessageGoesInOnStdin(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.claude = stand_in.make_claude(self.dir / "bin")

    def run_runner(self, text):
        """The runner on a known session with `text`: its stdout lines."""
        ctl = self.dir / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(self.dir / "fake")}), encoding="utf-8")
        cfg = {"claude": self.claude, "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": text, "session": "session_abc", "poll": 1}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(self.dir / "run.json")],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), BOARD_CLOUD_SEND_RETRY_S="0.2"))
        out, err = p.communicate(timeout=240)
        events = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
        self.assertTrue(events and events[-1]["type"] == "result", out[-2000:] + err[-2000:])
        self.assertFalse(events[-1]["is_error"], events[-1]["result"][:500])
        self.said = [c.get("text") or "" for e in events if e["type"] == "assistant" for c in e["message"]["content"]]
        return events

    def inbox(self):
        """Every message that went into the simulated session, whole, in order."""
        f = self.dir / "fake" / "inbox-session_abc.jsonl"
        return [json.loads(x)["text"] for x in f.read_text(encoding="utf-8").splitlines()]

    def sends(self):
        """What the stand-in CLI recorded for each send: whether any text was on its command line, how much arrived."""
        rows = [json.loads(x) for x in (self.dir / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        return [r for r in rows if r["kind"] == "cloud-send"]

    def test_a_brief_far_longer_than_a_command_line_arrives_whole_in_one_send(self):
        text = brief(200000)
        self.assertGreater(len(text), 200000)
        self.run_runner(text)
        (task,) = self.inbox()                                     # one message, once
        self.assertTrue(task.startswith(text), "every character, in order")   # the usage step follows it
        self.assertIn("Evidence branch: evidence/wave-3b", task)
        self.assertIn("board bookkeeping", task)
        (send,) = self.sends()
        self.assertFalse(send["in_argv"], "the text is never on the command line")
        self.assertLess(send["argv_chars"], 200, "the command line holds no text")
        self.assertGreaterEqual(send["chars"], len(text))
        self.assertFalse(any("parts" in s for s in self.said), self.said)

    def test_a_short_brief_still_goes_in_and_no_file_is_left_behind(self):
        temp = pathlib.Path(tempfile.gettempdir())
        before = set(temp.iterdir())
        self.run_runner(f"short task {ANSWER}")
        (task,) = self.inbox()
        self.assertIn("short task", task)
        self.assertFalse(self.sends()[0]["in_argv"])
        left = {p for p in set(temp.iterdir()) - before if "board" in p.name.lower() and p != TMP}
        self.assertEqual(left, set(), "no temp file of the send is left")
        self.assertEqual([p.name for p in self.dir.iterdir() if p.suffix in (".txt", ".tmp", ".md")], [])

    def test_a_brief_keeps_its_line_breaks_and_characters_through_the_pipe(self):
        text = f"line one\r\nline two\n\n  indented ünï ✓ 日本語 😀\n{ANSWER}"
        self.run_runner(text)
        self.assertTrue(self.inbox()[0].startswith(text), self.inbox()[0][:200])

    def test_the_send_hands_the_text_to_the_cli_as_bytes_on_stdin_whatever_the_platform(self):
        """The call itself, as Windows would see it: no text in the argument list (its 32,767-character limit never
        applies), the text as UTF-8 bytes on stdin (no CRLF rewrite of its line breaks), no file written."""
        text = "alpha\nbeta\r\n" + "x" * 150000 + " ünï ✓"
        seen = {}
        temp = pathlib.Path(tempfile.gettempdir())
        before = set(temp.iterdir())

        def fake_run(args, **kw):
            seen["args"], seen["kw"] = list(args), kw
            return subprocess.CompletedProcess(args, 0, b'{"ok": true}\n', b"")
        with mock.patch.object(subprocess, "run", fake_run):
            cloud_runner.send({"claude": "claude"}, "session_abc", text)
        self.assertEqual(seen["args"], ["claude", "-p", "--cloud", "session_abc", "--output-format", "json"])
        self.assertLess(len(subprocess.list2cmdline(seen["args"])), 200)
        self.assertEqual(seen["kw"]["input"], text.encode("utf-8"))
        self.assertNotIn("text", seen["kw"], "bytes, so no platform rewrites its line breaks")
        self.assertEqual(set(temp.iterdir()) - before, set(), "no file is written for the send")


if __name__ == "__main__":
    unittest.main()

"""A Claude cloud answer longer than get_run_log shows: the runner (cloud_runner.py, a real process) reads the rest from
the session, against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py), whose log cuts every event
with "… [+N chars]" where the real one does (assistant text after 2,000 characters, a user message after 1,000, a tool
output after 400) and puts it on one line. The whole answer, its line breaks and its MERGE REQUEST line come through;
when the rest can't be read, the answer keeps its marker, says so, and the board keeps it on the message as
incomplete, never as a whole answer. The other way, the board's message reaches the session whole: a message longer
than a command line goes in as one message, a send that fails on the way is tried again without going in twice, a thread
handed to the cloud gets its whole original task, and a message that arrived cut is said on the result. Run:
python -I tests\\test_cloud_full_answers.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-full-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloudmerge, config, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import cloud_runner
import fake_claude
import stand_in

LENGTH = 8600
SHA = "0123456789abcdef" * 2 + "01234567"


class LongCloudAnswers(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.fetch_wait = "900"
        self.claude = stand_in.make_claude(self.dir / "bin")
        self.ctl = self.dir / "ctl.json"
        store.state["threads"], store.state["messages"] = {}, []

    def run_runner(self, fetch=None, text=f"write the report FAKE-LONG {LENGTH}", cut=True, **control):
        """The runner on a known session with a message (by default one whose answer is LENGTH characters long): its
        stdout lines. `control` goes to the stand-in's control file."""
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), **({"fetch": fetch} if fetch else {}),
                                        **control}), encoding="utf-8")
        cfg = {"claude": str(self.claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": text, "session": "session_abc", "poll": 1}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(self.dir / "run.json")],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             env=dict(os.environ, FAKE_CLAUDE_CTL=str(self.ctl), BOARD_CLOUD_SEND_RETRY_S="0.2", BOARD_CLOUD_FETCH_S=self.fetch_wait))
        out, err = p.communicate(timeout=180)
        self.log = self.dir / "T5-r1.jsonl"
        self.log.write_text(out, encoding="utf-8")
        self.pid = p.pid                                       # ended: the board reads its log to the end and closes it
        events = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
        self.assertTrue(events and events[-1]["type"] == "result", out[-2000:] + err[-2000:])
        self.said = [c.get("text") or "" for e in events if e["type"] == "assistant" for c in e["message"]["content"]]
        if cut:                          # the log the runner read did cut the answer: the live line shows the marker
            self.assertTrue(any(fake_claude.CUT_MARK.search(s) for s in self.said), self.said[-3:])
        return events

    def inbox(self):
        """Every message that went into the simulated session, whole, in order."""
        f = self.dir / "fake" / "inbox-session_abc.jsonl"
        return [json.loads(x)["text"] for x in f.read_text(encoding="utf-8").splitlines()] if f.is_file() else []

    def board_reads(self):
        """The board reads the runner's log for a cloud thread's message, as it does a real run's."""
        store.state["threads"]["T5"] = {"id": "T5", "title": "report", "engine": "claude", "run": "running",
                                        "status": "working", "cwd": str(TMP), "cloud": True}
        # the merge step itself (gh, GitHub) is not this test's: it would start as soon as the answer holds a request
        msg = {"id": "m1", "thread": "T5", "text": "write the report", "state": "running", "at": store.now(),
               "mergeAsked": True}
        store.state["messages"].append(msg)
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, self.pid, self.log)
        return msg

    def test_a_long_answer_comes_through_whole_with_its_merge_request(self):
        events = self.run_runner()
        expected = fake_claude.long_answer(LENGTH)
        self.assertGreater(len(expected), 8000)
        end = events[-1]
        self.assertFalse(end["is_error"])
        self.assertNotIn("board_incomplete", end)
        self.assertEqual(end["result"], expected)                       # every character, its line breaks too
        self.assertEqual(cloudmerge.parse(end["result"]), [("osnova-gmbh/board", 42, SHA)])
        msg = self.board_reads()
        self.assertEqual(msg["state"], "answered")
        self.assertNotIn("incomplete", msg)
        self.assertEqual(cloudmerge.parse(msg["answer"]), [("osnova-gmbh/board", 42, SHA)])

    def test_answers_of_every_length_come_through_whole(self):
        # 2,300 characters: the shortest cut answer (19 Dec: 281 characters over, and still "part 1 came back
        # unreadable"); 11,000 characters that hardly compress: many parts, numbered past 10 (19 Dec: "part 11 came back
        # unreadable"); each part's line has to fit the 400 characters the log keeps of a tool output
        for text, expected in (("write it FAKE-LONG 2300", fake_claude.long_answer(2300)),
                               ("write it FAKE-NOISY 11000", fake_claude.noisy_answer(11000))):
            with self.subTest(length=len(expected)):
                self.setUp()
                end = self.run_runner(text=text)[-1]
                self.assertNotIn("board_incomplete", end, end.get("board_incomplete"))
                self.assertEqual(end["result"], expected)
                log = json.loads((self.dir / "fake" / "cloud-session_abc.json").read_text(encoding="utf-8"))["events"]
                outputs = [t for _, kind, t in log if kind == "tool_result" and "BOARD_PART" in t]
                self.assertGreater(len(outputs), 1)
                self.assertTrue(all(len(" ".join(t.split())) <= fake_claude.LOG_CUTS["tool_result"] for t in outputs),
                                max(len(t) for t in outputs))
                if len(expected) > 10000:
                    self.assertGreater(len(outputs), 10)

    def test_parts_the_session_left_out_are_asked_for_again(self):
        end = self.run_runner("drop-once")[-1]
        self.assertNotIn("board_incomplete", end, end.get("board_incomplete"))
        self.assertEqual(end["result"], fake_claude.long_answer(LENGTH))
        self.assertTrue(any("asking the session for them again" in s for s in self.said), self.said)
        asks = [t for t in self.inbox() if "BOARD_PART" in t]
        self.assertEqual(len(asks), 2)
        self.assertIn("these k values:", asks[1])

    def test_parts_printed_together_in_one_call_are_read_where_whole_and_the_rest_said(self):
        # a session that prints every part in one Bash call: the log keeps the start of that one output, so one part
        # per ask comes through; a short answer is still read whole over the asks again, a long one is said cut
        end = self.run_runner("loop")[-1]
        self.assertNotIn("board_incomplete", end, end.get("board_incomplete"))
        self.assertEqual(end["result"], fake_claude.long_answer(LENGTH))
        self.setUp()
        end = self.run_runner("loop", text="write it FAKE-NOISY 11000")[-1]
        self.assertIn("cut in the cloud log", end["board_incomplete"]["why"])
        self.assertIn("could not read the rest of this answer", end["result"])
        self.assertNotIn(fake_claude.MERGE_LINE, end["result"])

    def test_an_answer_whose_rest_cannot_be_read_is_marked_incomplete(self):
        for fetch, why in (("ignore", "without printing the parts"), ("garble", "checksum"), ("drop", "of its")):
            with self.subTest(fetch=fetch):
                self.setUp()
                events = self.run_runner(fetch)
                end = events[-1]
                self.assertIn(why, end["board_incomplete"]["why"])
                self.assertEqual(end["board_incomplete"]["missing"], len(" ".join(
                    fake_claude.long_answer(LENGTH).split())) - fake_claude.LOG_CUT)
                self.assertRegex(end["result"], r"… \[\+\d+ chars\]")     # the cut stays visible
                self.assertIn("could not read the rest of this answer", end["result"])
                self.assertNotIn(fake_claude.MERGE_LINE, end["result"])
                msg = self.board_reads()
                self.assertEqual(msg["incomplete"]["why"], end["board_incomplete"]["why"])
                self.assertIn("could not read the rest of this answer", msg["answer"])
                self.assertEqual(cloudmerge.parse(msg["answer"]), [])


    def test_an_ask_the_session_never_ran_is_sent_again(self):
        # 19 Dec, T793: the ask met the sandbox error "Too many tasks at once" and the session never ran it; the runner
        # waited 15 minutes for a part and gave up. A lost ask and a refused ask are both sent again
        for fetch in ("lost-once", "env-once"):
            with self.subTest(fetch=fetch):
                self.setUp()
                self.fetch_wait = "4"
                end = self.run_runner(fetch)[-1]
                self.assertNotIn("board_incomplete", end, end.get("board_incomplete"))
                self.assertEqual(end["result"], fake_claude.long_answer(LENGTH))     # whole, and its merge line
                self.assertEqual(len([t for t in self.inbox() if "BOARD_PART" in t and "these k values" not in t]), 2)
                self.assertTrue(any("asking the session again" in s for s in self.said), self.said)

    def test_an_ask_that_is_never_answered_is_sent_again_only_so_often(self):
        self.setUp()
        self.fetch_wait = "2"
        end = self.run_runner("lost-always")[-1]
        self.assertIn("printed no part of it", end["board_incomplete"]["why"])
        self.assertEqual(len([t for t in self.inbox() if "BOARD_PART" in t]), cloud_runner.FETCH_ROUNDS + 1)



class TheMessageGoesInWhole(LongCloudAnswers):
    """The board's message to a cloud session arrives whole, or the thread says it didn't."""
    test_a_long_answer_comes_through_whole_with_its_merge_request = None
    test_answers_of_every_length_come_through_whole = None
    test_parts_the_session_left_out_are_asked_for_again = None
    test_parts_printed_together_in_one_call_are_read_where_whole_and_the_rest_said = None
    test_an_answer_whose_rest_cannot_be_read_is_marked_incomplete = None

    def brief(self, n):
        """A brief of about n characters in lines, with the facts the work needs at its end."""
        rows = [f"Step {i}: check module {i} and write down what you find, line by line." for i in range(n // 70)]
        return "\n".join(rows) + "\nEvidence branch: evidence/wave-3b. Push the reports there. FAKE-LONG 2300"

    def calls(self):
        """What the stand-in CLI recorded for each send: whether any text was on its command line, how much arrived."""
        rows = [json.loads(x) for x in (self.dir / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        return [r for r in rows if r["kind"] == "cloud-send"]

    def test_a_brief_far_longer_than_a_command_line_arrives_whole_in_one_send(self):
        text = self.brief(200000)
        self.assertGreater(len(text), 200000)
        end = self.run_runner(text=text)[-1]
        self.assertFalse(end["is_error"], end["result"][:500])
        self.assertNotIn("board_incomplete", end, end.get("board_incomplete"))
        self.assertEqual(end["result"], fake_claude.long_answer(2300))
        tasks = [t for t in self.inbox() if "BOARD_PART" not in t]           # not the runner's reads of the answer
        self.assertEqual(len(tasks), 1, "one message, once")
        self.assertTrue(tasks[0].startswith(text), "every character, in order")   # the usage step follows it
        self.assertIn("Evidence branch: evidence/wave-3b", tasks[0])
        self.assertIn("board bookkeeping", tasks[0])
        self.assertNotIn("BOARD_PART", tasks[0].split(text, 1)[0])                 # nothing in front of it
        sends = [c for c in self.calls() if c["chars"] >= len(text)]
        self.assertEqual(len(sends), 1)
        self.assertTrue(all(not c["in_argv"] for c in self.calls()), "no text is ever on the command line")
        self.assertLess(max(c["argv_chars"] for c in self.calls()), 200, "the command line holds no text")
        self.assertFalse(any("parts" in s for s in self.said), self.said)

    def test_a_short_brief_still_goes_in_and_no_file_is_left_behind(self):
        before = set(pathlib.Path(tempfile.gettempdir()).iterdir())
        end = self.run_runner(text="short task FAKE-LONG 2300")[-1]
        self.assertFalse(end["is_error"], end["result"][:500])
        self.assertTrue(all(not c["in_argv"] for c in self.calls()))
        tasks = [t for t in self.inbox() if "BOARD_PART" not in t]
        self.assertEqual(len(tasks), 1)
        self.assertIn("short task", tasks[0])
        left = {p for p in set(pathlib.Path(tempfile.gettempdir()).iterdir()) - before if "board" in p.name.lower()}
        self.assertEqual(left, set(), "no temp file of the send is left")
        self.assertEqual([p.name for p in self.dir.iterdir() if p.suffix in (".txt", ".tmp", ".md")], [])

    def test_a_brief_keeps_its_line_breaks_and_characters_through_the_pipe(self):
        text = "line one\r\nline two\n\n  indented ünï ✓ 日本語 😀\nFAKE-LONG 2300"
        end = self.run_runner(text=text)[-1]
        self.assertFalse(end["is_error"], end["result"][:500])
        self.assertTrue(self.inbox()[0].startswith(text), self.inbox()[0][:200])

    def test_a_send_that_fails_on_the_way_is_tried_again_once_only(self):
        for arrives in (False, True):
            with self.subTest(arrives=arrives):
                self.setUp()
                end = self.run_runner(text="short task FAKE-LONG 2300", send_fail=1, send_fail_arrives=arrives)[-1]
                self.assertFalse(end["is_error"], end["result"][:500])
                self.assertEqual(end["result"], fake_claude.long_answer(2300))
                tasks = [t for t in self.inbox() if "BOARD_PART" not in t]
                self.assertEqual(len(tasks), 1, "the message went in exactly once")

    def test_a_brief_that_arrived_cut_is_said_on_the_result(self):
        text = self.brief(5000)
        end = self.run_runner(text=text, cut=False, arrive_cut=2000)[-1]
        brief = end["board_incomplete"]["brief"]
        self.assertEqual(brief["got"], len(" ".join(text[:2000].split())))
        self.assertGreater(brief["sent"], 5000)
        self.assertIn("message reached the cloud session cut", end["board_incomplete"]["why"])
        self.assertIn(f"got only {brief['got']} of the {brief['sent']} characters", end["result"])
        self.assertTrue(any("cut on its way in" in s for s in self.said))
        msg = self.board_reads()
        self.assertEqual(msg["incomplete"]["brief"], brief)

    def test_a_thread_handed_to_the_cloud_gets_its_whole_original_task(self):
        from board import cloud
        task = self.brief(20000)
        self.assertGreater(task.index("Evidence branch"), 3000)
        store.state["threads"]["T7"] = {"id": "T7", "title": "wave 3b", "engine": "claude", "cwd": ""}
        store.state["messages"].append({"id": "m7", "thread": "T7", "text": task, "state": "answered",
                                        "answer": "x" * 5000 + " where it stands"})
        text = cloud.handover("T7", store.state["threads"]["T7"])
        self.assertIn(task, text)                                        # whole, its line breaks too
        self.assertIn("where it stands", text)
        self.assertIn("its first 2016 characters are left out here", text)


if __name__ == "__main__":
    unittest.main()

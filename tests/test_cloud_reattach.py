"""After a restart the board looks at a cloud thread's session before it sends anything: a session that still works,
or finished while the board was down, is watched again with no message; one that stands still gets the continue. The
reply to the session's opener ("ready.") is never taken for the task's answer."""
import datetime
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-reattach-"))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import fake_claude
import stand_in

SID = "session_reattach"
OPENER = ("This cloud session is a thread of the user's board. The task arrives as the next message: wait for it. "
          "Until then reply with exactly: ready.")
TASK = "You continue board thread T1: fix the parser."          # how a new session's task starts (board/cloud.py handover)
CONTINUE = "The board was down while you were working. Continue where you stopped."


def opened(at, said="ready."):
    """A new session's first turn: the opener and its reply."""
    return [[at, "user", OPENER], [at + 4, "assistant", said], [at + 5, "result", f"success is_error=false — {said}"]]


def turn(at, said, text=TASK):
    """A turn that only answers."""
    return [[at, "user", text], [at + 4, "assistant", said],
            [at + 5, "result", f"success is_error=false — {said}"]]


def iso(at):
    return datetime.datetime.fromtimestamp(at, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Reattach(unittest.TestCase):
    def run_runner(self, events, cut_started, poll=1, control=None, env=None, **more):
        run = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        ctl = run / "ctl.json"
        c = {"dir": str(run / "fake"), **(control or {})}
        ctl.write_text(json.dumps(c), encoding="utf-8")
        (run / "fake").mkdir(parents=True)
        fake_claude.save_session(c, SID, {"events": events})
        cfg = {"claude": str(claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": CONTINUE, "session": SID, "poll": poll, "attach_since": iso(cut_started), **more}
        (run / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(run / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=180,
                           env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), BOARD_CLOUD_SEND_RETRY_S="0.2", **(env or {})))
        inbox = run / "fake" / f"inbox-{SID}.jsonl"
        sent = inbox.read_text(encoding="utf-8").splitlines() if inbox.exists() else []
        events_out = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
        return sent, events_out, p

    def test_a_session_that_finished_while_the_board_was_down_is_read_not_sent_to(self):
        now = time.time()
        sent, out, p = self.run_runner([[now - 300, "user", "do the task"], [now - 200, "assistant", "Working on it."],
                                        [now - 101, "assistant", "DONE: the task is finished"],
                                        [now - 100, "result", "success is_error=false — DONE: the task is finished"]],
                                       cut_started=now - 310)
        self.assertEqual(sent, [], "nothing goes into a session that already answered")
        self.assertEqual(out[-1]["type"], "result", p.stdout[-1500:] + p.stderr[-1500:])
        self.assertIn("the task is finished", out[-1]["result"])

    def test_a_session_still_working_is_watched_and_its_answer_arrives_without_a_message(self):
        now = time.time()
        sent, out, p = self.run_runner([[now - 120, "user", "do the task"], [now - 30, "assistant", "Still going."],
                                        [now + 3, "assistant", "DONE: finished after the restart"],
                                        [now + 4, "result", "success is_error=false — DONE: finished after the restart"]],
                                       cut_started=now - 130)
        self.assertEqual(sent, [])
        self.assertIn("finished after the restart", out[-1]["result"], p.stdout[-1500:])

    def test_a_session_standing_still_gets_the_continue(self):
        now = time.time()
        sent, _out, p = self.run_runner([[now - 7200, "user", "do the task"], [now - 7100, "assistant", "Hmm."]],
                                       cut_started=now - 7210)
        self.assertEqual(len(sent), 1, p.stdout[-1500:] + p.stderr[-1500:])
        self.assertIn("Continue where you stopped", json.loads(sent[0])["text"])

    def test_the_openers_reply_is_not_the_answer_of_a_task_still_at_work(self):
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 120), [now - 100, "user", TASK], [now - 30, "assistant", "Still going."],
                                        [now + 3, "assistant", "DONE: the parser is fixed"],
                                        [now + 4, "result", "success is_error=false — DONE: the parser is fixed"]],
                                       cut_started=now - 300)
        self.assertEqual(sent, [], "the session works on its task: nothing goes in")
        self.assertEqual((out[-1]["type"], out[-1]["is_error"]), ("result", False), p.stdout[-1500:] + p.stderr[-1500:])
        self.assertEqual(out[-1]["result"], "DONE: the parser is fixed")
        self.assertNotIn("ready.", p.stdout)

    def test_a_task_finished_while_the_board_was_down_is_read_past_the_openers_reply(self):
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 4000), *turn(now - 3900, "DONE: the parser is fixed")],
                                       cut_started=now - 4100)
        self.assertEqual(sent, [])
        self.assertEqual(out[-1]["result"], "DONE: the parser is fixed", p.stdout[-1500:])

    def test_a_task_that_just_went_in_is_waited_for(self):
        """The board stopped right after the send: the session has shown nothing of its own on the task yet."""
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 40), [now - 5, "user", TASK], [now + 3, "assistant", "DONE: fixed"],
                                        [now + 4, "result", "success is_error=false — DONE: fixed"]], cut_started=now - 200)
        self.assertEqual(sent, [], "the task is in the session already")
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def test_a_session_that_never_got_its_task_gets_it_whole(self):
        """The board stopped between the opener's reply and the task: "continue" alone would name no task."""
        now = time.time()
        sent, out, p = self.run_runner(opened(now - 60), cut_started=now - 200, handover=TASK + "\n\n")
        self.assertEqual(len(sent), 1, p.stdout[-1500:] + p.stderr[-1500:])
        self.assertTrue(json.loads(sent[0])["text"].startswith(TASK + "\n\n" + CONTINUE), sent[0][:300])
        self.assertIn("Done in the cloud session", out[-1]["result"])

    def test_a_task_answered_only_with_ready_goes_in_once_more(self):
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 100), *turn(now - 80, "ready.")], cut_started=now - 200,
                                       handover=TASK + "\n\n")
        self.assertEqual(len(sent), 1, p.stdout[-1500:] + p.stderr[-1500:])
        self.assertTrue(json.loads(sent[0])["text"].startswith(TASK), sent[0][:300])
        self.assertFalse(out[-1]["is_error"])
        self.assertIn("Done in the cloud session", out[-1]["result"])

    def test_a_task_answered_twice_only_with_ready_fails_and_is_not_sent_a_third_time(self):
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 100), *turn(now - 80, "ready."), *turn(now - 60, "ready")],
                                       cut_started=now - 200, handover=TASK + "\n\n")
        self.assertEqual(sent, [])
        self.assertTrue(out[-1]["is_error"], p.stdout[-1500:])
        self.assertIn("answered the task only with", out[-1]["result"])

    USAGE = 'BOARD_USAGE {"turn":{"claude-sonnet-5-5":[4,1287,2946,107946]},"all":{"claude-sonnet-5-5":[14,2736,19388,290625]}}'

    def test_a_task_answered_only_with_the_usage_line_is_asked_for_its_answer_not_sent_again(self):
        """The session repeated the board's usage line as its whole reply; the report never came."""
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 100), *turn(now - 80, self.USAGE)], cut_started=now - 200,
                                       handover=TASK + "\n\n")
        self.assertEqual(len(sent), 1, p.stdout[-1500:] + p.stderr[-1500:])
        text = json.loads(sent[0])["text"]
        self.assertIn("only the board's bookkeeping line", text)
        self.assertNotIn(TASK, text, "the work is done: only the answer is asked for")
        self.assertNotEqual(out[-1]["result"], self.USAGE)

    def test_a_task_answered_twice_only_with_the_usage_line_fails(self):
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 100), *turn(now - 80, self.USAGE), *turn(now - 60, self.USAGE)],
                                       cut_started=now - 200, handover=TASK + "\n\n")
        self.assertEqual(sent, [])
        self.assertTrue(out[-1]["is_error"], p.stdout[-1500:])
        self.assertIn("only with the board's usage line", out[-1]["result"])

    def test_a_task_that_went_in_during_the_openers_turn_is_waited_for(self):
        """The opener's reply came late: its "ready." follows the task in the log, and the task's turn comes after."""
        now = time.time()
        sent, out, p = self.run_runner([[now - 100, "user", OPENER], [now - 90, "user", TASK], [now - 60, "assistant", "ready."],
                                        [now - 59, "result", "success is_error=false — ready."],
                                        [now + 2, "assistant", "DONE: fixed"],
                                        [now + 3, "result", "success is_error=false — DONE: fixed"]], cut_started=now - 200)
        self.assertEqual(sent, [], "that task is in the session: it never goes in twice")
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def test_the_skill_checks_reply_is_not_the_answer(self):
        now = time.time()
        opener = ("Call the Skill tool once with skill core:review-work, use no other tool, then reply with the first "
                  "sentence of its body.")
        sent, out, p = self.run_runner([[now - 120, "user", opener], [now - 118, "tool_use Skill", '{"skill":"core:review-work"}'],
                                        [now - 117, "tool_result", "Launching skill"], [now - 116, "user", "Base directory for this skill"],
                                        [now - 115, "assistant", "Validate the work."],
                                        [now - 114, "result", "success is_error=false — Validate the work."],
                                        *turn(now - 100, "DONE: fixed")], cut_started=now - 200)
        self.assertEqual(sent, [])
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def test_a_refused_task_that_went_in_again_is_watched(self):
        """Refused as busy, sent again, then the board stopped: the old refusal sends nothing a third time."""
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 150), [now - 140, "user", TASK],
                                        [now - 139, "env[error]", "Too many tasks at once. Try again in a few minutes."],
                                        [now - 60, "user", TASK], [now - 20, "assistant", "Still going."],
                                        [now + 2, "assistant", "DONE: fixed"],
                                        [now + 3, "result", "success is_error=false — DONE: fixed"]], cut_started=now - 200)
        self.assertEqual(sent, [])
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def test_a_task_refused_before_it_began_goes_in_whole(self):
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 60), [now - 50, "user", TASK],
                                        [now - 49, "env[error]", "Too many tasks at once. Try again in a few minutes."]],
                                       cut_started=now - 200, handover=TASK + "\n\n")
        self.assertEqual(len(sent), 1, p.stdout[-1500:])
        self.assertTrue(json.loads(sent[0])["text"].startswith(TASK), sent[0][:300])
        self.assertIn("Done in the cloud session", out[-1]["result"])

    def test_the_answer_is_read_when_the_message_is_older_than_the_run_that_was_cut(self):
        """Two restarts in a row: the second cut-off run only watched, its session's message went in before it."""
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 500), [now - 480, "user", TASK], [now - 100, "assistant", "DONE: fixed"],
                                        [now - 99, "result", "success is_error=false — DONE: fixed"]], cut_started=now - 200)
        self.assertEqual(sent, [])
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def test_the_answer_that_came_between_two_restarts_is_read_from_the_tasks_own_start(self):
        """Two restarts in a row: the board looks from where the task began, so an answer that came while the second
        run was not looking yet is found and nothing is sent."""
        now = time.time()
        sent, out, p = self.run_runner([*opened(now - 1000), [now - 900, "user", TASK], [now - 800, "assistant", "Working."],
                                        [now - 500, "user", CONTINUE], [now - 300, "assistant", "DONE: fixed"],
                                        [now - 299, "result", "success is_error=false — DONE: fixed"]], cut_started=now - 910)
        self.assertEqual(sent, [])
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:] + p.stderr[-1500:])

    def test_the_answer_to_the_message_before_is_not_the_tasks(self):
        """The PC's clock is behind the cloud's: the turn before looks as if it ended after the cut-off run began."""
        now = time.time()
        sent, out, p = self.run_runner([[now - 900, "user", "an earlier message"], [now - 198, "assistant", "An earlier answer."],
                                        [now - 197, "result", "success is_error=false — An earlier answer."],
                                        *turn(now - 190, "DONE: fixed")], cut_started=now - 200)
        self.assertEqual(sent, [])
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def unreadable(self, failures, log, status=503, **run):
        """The session's log answers HTTP `status` `failures` times after the restart, then `log`."""
        reads = []

        class Log(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                reads.append(self.path)
                down = len(reads) <= failures
                self.send_response(status if down else 200)
                self.end_headers()
                self.wfile.write(b"Service unavailable" if down else log(time.time()).encode())

            def log_message(self, *a):
                pass
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Log) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                now = time.time()
                return (*self.run_runner(**{"events": [], "cut_started": now - 200, "poll": 0.2,
                                            "control": {"log_port": server.server_port}, **run}), reads)
            finally:
                server.shutdown()
                thread.join()

    def test_an_unreadable_log_is_read_again_before_anything_is_sent(self):
        began = time.time()

        def log(at):
            lines = [[began - 100, "user", TASK], [began - 20, "assistant", "Still going."],
                     [began - 10, "assistant", "DONE: fixed"], [began - 9, "result", "success is_error=false — DONE: fixed"]]
            return "\n".join(f"[{iso(t)}] {kind}: {text}" for t, kind, text in lines)
        sent, out, p, reads = self.unreadable(2, log)
        self.assertEqual(sent, [], "the session may still be working")
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])
        self.assertEqual([e["said"] for e in out if e["type"] == "board.unread"], ["HTTP 503", "HTTP 503"])
        self.assertGreaterEqual(len(reads), 3)

    def test_a_log_that_answers_http_500_is_never_empty_or_alive(self):
        began = time.time()

        def log(at):
            lines = [[began - 100, "user", TASK], [began - 10, "assistant", "DONE: fixed"],
                     [began - 9, "result", "success is_error=false — DONE: fixed"]]
            return "\n".join(f"[{iso(t)}] {kind}: {text}" for t, kind, text in lines)
        sent, out, p, _reads = self.unreadable(3, log, status=500)
        self.assertEqual(sent, [])
        self.assertEqual([e["said"] for e in out if e["type"] == "board.unread"], ["HTTP 500"] * 3)
        first_alive = next((i for i, e in enumerate(out) if e["type"] == "board.alive"), len(out))
        last_unread = max(i for i, e in enumerate(out) if e["type"] == "board.unread")
        self.assertGreater(first_alive, last_unread, "no sign of life while the log could not be read")
        self.assertEqual(out[-1]["result"], "DONE: fixed", p.stdout[-1500:])

    def test_a_new_session_whose_log_answers_http_500_is_not_taken_for_one_that_opened(self):
        """Nothing is known of a session whose log can't be read: the task is not sent into it."""
        sent, out, p, _reads = self.unreadable(10 ** 6, lambda at: "", status=500, session="",
                                              env={"BOARD_CLOUD_READY_POLL_S": "0.05", "BOARD_CLOUD_START_POLL_S": "0.05"})
        self.assertEqual(sent, [])
        self.assertTrue(out[-1]["is_error"], p.stdout[-1500:] + p.stderr[-1500:])
        self.assertIn("could not be read", out[-1]["result"])
        self.assertNotIn("board.alive", [e["type"] for e in out])

    def test_a_log_that_stays_unreadable_gets_the_continue_in_the_end(self):
        def log(at):
            return "\n".join(f"[{iso(t)}] {kind}: {text}" for t, kind, text in turn(at + 1, "DONE: went on", CONTINUE))
        sent, out, p, _reads = self.unreadable(5, log)
        self.assertEqual(len(sent), 1, p.stdout[-1500:] + p.stderr[-1500:])
        said = [e["type"] if e["type"] == "board.unread" else e["message"]["content"][0]["text"]
                for e in out if e["type"] in ("board.unread", "assistant")]
        self.assertGreater(said.index("· couldn't read the cloud session after the restart; sending the continue"), 1)
        self.assertIn("DONE: went on", out[-1]["result"])


if __name__ == "__main__":
    unittest.main()

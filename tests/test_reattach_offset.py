"""A run re-attached after a restart goes on reading its log where the board before stopped, not from byte 0 (13 Dec:
each restart re-read whole logs, one save per old line, and the page went stale). The reader keeps its place
(t["logOffset"], t["logOffsetRun"]) and what it gathered (state["logCarry"]) whenever it saves anyway; the next board
starts there, and the run's answer, cost and token counts still come out right. A run with no place saved (an older
board's) reads the old part once, quietly: no save, no reminder, no ledger line per old line.
No agent is started. Run:  python -I tests\\test_reattach_offset.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-reattach-offset-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"

DEAD = 2 ** 22 + 11                  # no such process: tail reads what is there and ends


class BoardDied(Exception):
    """The board process stops in the middle of reading (a restart)."""


def said(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def tool(i):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"u{i}", "name": "Bash",
                                                          "input": {"command": f"echo {i}"}}]}}


def codex_said(text):
    return {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": text}}


def codex_cmd(i):
    return {"type": "item.started", "item": {"id": f"c{i}", "type": "command_execution", "command": f"ls {i}"}}


def write(log, lines, mode="w"):
    with open(log, mode, encoding="utf-8") as f:
        f.write("".join(json.dumps(x) + "\n" for x in lines))


class Reattach(unittest.TestCase):
    def setUp(self):
        store.state.update(threads={}, messages=[], permissions=[])
        store.state.pop("logCarry", None)
        self.saves = self.soon = 0
        self.disk = None                     # what the last save wrote: the next board loads it
        self.ends = []

        def save():
            self.saves += 1
            self.disk = json.dumps(store.state)

        def soon(*_args):
            self.soon += 1
            self.disk = json.dumps(store.state)

        for patch in (mock.patch.object(store, "save_and_push", side_effect=save),
                      mock.patch.object(store, "save_soon", side_effect=soon),
                      mock.patch.object(store, "log_decision"),
                      mock.patch.object(runs.summaries, "summarize_then_settle"),
                      mock.patch.object(runs.decisions, "decide_next"),
                      mock.patch.object(runs.buttons, "match_decision_buttons"),
                      mock.patch.object(runs.reviewgate, "still_passed", return_value=set()),
                      mock.patch.object(runs, "free_slots"),
                      mock.patch.object(runs.usage, "record_end",
                                        side_effect=lambda rid, m, tokens=None: self.ends.append((rid, tokens.fields()))),
                      mock.patch.object(runs.usage, "seen"),
                      mock.patch.object(runs.usage, "record_call")):
            patch.start()
            self.addCleanup(patch.stop)

    def run_thread(self, tid, rid):
        store.state["threads"][tid] = {"id": tid, "title": "t", "cwd": str(TMP), "status": "working", "run": "running",
                                       "driver": "board", "runId": rid, "pid": DEAD, "log": str(config.LOGS / f"{tid}-{rid}.jsonl"),
                                       "options": []}
        m = {"id": "m-" + tid, "thread": tid, "text": "go", "state": "running", "at": store.now(), "startedAt": store.now()}
        store.state["messages"].append(m)
        return m, config.LOGS / f"{tid}-{rid}.jsonl"

    def first_board(self, tid, m, log, stop_after):
        """The board before the restart: reads the log until it has taken in stop_after lines, then dies."""
        real = runs.tail

        def dying(path, pid, start=0):
            for n, line in enumerate(real(path, pid, start), 1):
                yield line
                if n == stop_after:
                    raise BoardDied
        with mock.patch.object(runs, "tail", side_effect=dying), self.assertRaises(BoardDied):
            runs._read_run(tid, m, DEAD, log, runs.RunActivity(), runs.steer.ReplyWatch())

    def restart(self):
        """The new board loads what the last save wrote."""
        got = json.loads(self.disk)
        store.state.clear()
        store.state.update(got)
        return got

    def test_a_restart_reads_only_the_new_lines_and_the_answer_and_counts_stay_right(self):
        m, log = self.run_thread("T1", "abcd1234")
        old = [{"type": "system", "subtype": "init", "model": "claude-x"}]
        for i in range(400):
            old += [said(f"step {i}"), tool(i)]
        write(log, old)
        self.first_board("T1", m, log, len(old))
        t = store.state["threads"]["T1"]
        self.assertEqual(t["logOffsetRun"], "abcd1234")
        self.assertEqual(t["logOffset"], log.stat().st_size, "the place is the end of the last line taken in")
        self.assertEqual(store.state["logCarry"]["T1"]["offset"], t["logOffset"])
        self.assertLessEqual(len(store.state["logCarry"]["T1"]["live"]), runs.CARRY_LIVE + 1, "the carry stays small")

        self.restart()
        m = next(x for x in store.state["messages"] if x["id"] == "m-T1")
        new = [said("step 400"), said("DONE: all of it\nLEFT: nothing\nNEEDS YOU: nothing"),
               {"type": "result", "is_error": False, "result": "DONE: all of it\nLEFT: nothing\nNEEDS YOU: nothing",
                "total_cost_usd": 2.5, "session_id": "s1",
                "modelUsage": {"claude-x": {"inputTokens": 10, "outputTokens": 5}}}]
        write(log, new, "a")
        self.saves = self.soon = 0
        seen = []
        with mock.patch.object(runs.classifier, "see", side_effect=lambda ev, r: seen.append(ev.get("type"))):
            runs._read_run("T1", m, DEAD, log, runs.RunActivity(), runs.steer.ReplyWatch(), True)
        self.assertEqual(len(seen), len(new), "only the lines after the saved place are read")
        self.assertLessEqual(self.saves + self.soon, len(new) + 2, "no save for an old line")
        self.assertEqual(m["state"], "answered")
        self.assertIn("all of it", m["answer"])
        self.assertEqual(m["cost"], 2.5)
        # the result's modelUsage is this run's own share (cum False), per model, not a session running total
        self.assertEqual(self.ends[-1], ("abcd1234", {"tokens": 15, "cum": False, "use": {
            "claude-x": {"in": 10, "cw": 0, "cr": 0, "out": 5, "usd": None}}}))
        self.assertIn("step 399", m["live"], "the live text goes on from what the old lines said")
        self.assertNotIn("logOffset", store.state["threads"]["T1"], "the run ended: its place goes")
        self.assertNotIn("T1", store.state.get("logCarry") or {})

    def test_what_the_old_lines_said_survives_the_restart(self):
        # Codex: its last agent message is the answer, and every turn counts its own tokens
        m, log = self.run_thread("T2", "beef0001")
        old = [{"type": "thread.started", "thread_id": "sess-1"}, codex_said("the answer\nDONE: x\nLEFT: y"),
               {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}}]
        old += [codex_cmd(i) for i in range(50)]
        write(log, old)
        self.first_board("T2", m, log, len(old))
        self.restart()
        m = next(x for x in store.state["messages"] if x["id"] == "m-T2")
        write(log, [codex_cmd(99), {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3}}], "a")
        runs._read_run("T2", m, DEAD, log, runs.RunActivity(), runs.steer.ReplyWatch(), True)
        self.assertEqual(m["state"], "answered")
        self.assertTrue(m["answer"].startswith("the answer"), m["answer"])
        run, facts = self.ends[-1]
        self.assertEqual((run, facts.get("tokens"), facts.get("cum")), ("beef0001", 67 + 13, False))

    def test_a_place_of_another_run_or_one_that_does_not_fit_is_not_used(self):
        _m, log = self.run_thread("T3", "cafe0001")
        write(log, [said("a"), said("b")])
        t = store.state["threads"]["T3"]
        t.update(logOffset=5, logOffsetRun="cafe0001")
        store.state["logCarry"] = {"T3": {"run": "cafe0001", "offset": 5}}
        self.assertEqual(runs.resume_point("T3", "cafe0001", log), (0, None), "not at a line's end")
        t["logOffsetRun"] = "other"
        self.assertEqual(runs.resume_point("T3", "cafe0001", log), (0, None), "another run's place")

    def test_helper_call_survives_restart_and_matches_only_one_usage(self):
        msg, log = self.run_thread("T9", "abcd9999")
        runs.usage.record_call.return_value = "helper-9"
        report = {"type": "board.usage", "kind": "cloud-helper", "modelUsage": {"opus": {"inputTokens": 1, "outputTokens": 2}}}
        write(log, [{"type":"board.call", "kind":"cloud-helper", "facts":{"engine":"claude"}}, said("working")])
        self.first_board("T9", msg, log, 2)
        state = self.restart()
        write(log, [dict(report, kind="other"), report, report], "a")
        runs._read_run("T9", state["messages"][0], DEAD, log, runs.RunActivity(), runs.steer.ReplyWatch(), True)
        uses = [json.loads(s) for s in runs.usage.LEDGER.read_text().splitlines()]
        self.assertEqual([u["callId"] for u in uses if u.get("thread") == "T9" and u["ev"] == "call-use"], ["", "helper-9", ""])

    def test_a_run_with_no_place_saved_reads_its_old_part_quietly(self):
        # the first restart after this change: the state has no place, so the old part is read once, with no save,
        # reminder or ledger line for each old line
        m, log = self.run_thread("T4", "dead0001")
        lines = [{"type": "system", "subtype": "init", "model": "claude-x"}]
        for i in range(300):
            lines += [said(f"step {i}"), tool(i)]
        lines.append({"type": "board.call", "kind": "x", "facts": {"engine": "claude"}})
        write(log, lines)
        runs._read_run("T4", m, DEAD, log, runs.RunActivity(), runs.steer.ReplyWatch(), True)
        self.assertLessEqual(self.saves, 2)
        self.assertLessEqual(self.soon, 2)
        runs.usage.record_call.assert_not_called()
        runs.usage.seen.assert_not_called()
        self.assertEqual(m["state"], "failed", "no answer in the log: it broke off, as before")

    def test_twenty_big_logs_resume_at_once(self):
        # 20 runs with 5 MB logs each, re-attached at once as app.py does: each reader starts at its saved place
        line = json.dumps(tool(1)) + "\n"
        n = 5 * 1024 * 1024 // len(line)
        tids = [f"B{i}" for i in range(20)]
        for tid in tids:
            rid = f"{tid.lower()}00aa"
            m, log = self.run_thread(tid, rid)
            with open(log, "w", encoding="utf-8") as f:
                f.write(line * n)
            size = log.stat().st_size
            store.state["threads"][tid].update(logOffset=size, logOffsetRun=rid)
            store.state.setdefault("logCarry", {})[tid] = runs._carry(
                rid, size, "earlier answer", ["· running"], None, False, True, "", "", runs.classifier.Seen(),
                runs.usage.TokenCount(), runs.RunActivity(), runs.steer.ReplyWatch())
            write(log, [said("resumed")], "a")
        lock, read, saves = threading.Lock(), [], [0]

        def count(*a):
            with lock:
                saves[0] += 1

        def see(ev, r):
            with lock:
                read.append(ev.get("type"))
        t0 = time.monotonic()
        with mock.patch.object(store, "save_and_push", side_effect=count), mock.patch.object(store, "save_soon", side_effect=count), \
                mock.patch.object(runs.classifier, "see", side_effect=see):
            readers = [threading.Thread(target=runs._read_run, args=(
                tid, next(x for x in store.state["messages"] if x["thread"] == tid), DEAD,
                config.LOGS / f"{tid}-{tid.lower()}00aa.jsonl", runs.RunActivity(), runs.steer.ReplyWatch(), True))
                for tid in tids]
            for r in readers:
                r.start()
            for r in readers:
                r.join(30)
        took = time.monotonic() - t0
        self.assertLess(took, 10, f"{took:.1f} s")
        self.assertEqual(len(read), 20, "one new line per run, no old one")
        self.assertLessEqual(saves[0], 40, "a save or two per run, none per old line")
        for tid in tids:
            m = next(x for x in store.state["messages"] if x["thread"] == tid)
            self.assertEqual(m["state"], "answered")
            self.assertEqual(m["answer"], "earlier answer")



class WhatTheClassifierSawSurvives(unittest.TestCase):
    def test_refusals_and_the_calls_they_name_go_through_the_carry(self):
        seen = runs.classifier.Seen()
        seen.uses["tu1"] = ("Bash", {"command": "git push"})
        seen.uses["tu2"] = ("Write", {"content": "x" * 10_000})          # a whole file: kept by its keys only
        seen.refused["tu1"] = "pushes to main"
        carry = json.loads(json.dumps(runs._carry("cafe0001", 10, None, [], None, False, True, "", "", seen,
                                                  runs.usage.TokenCount(), runs.RunActivity(), runs.steer.ReplyWatch())))
        back = runs._seen_of(carry)
        self.assertEqual(back.refused, {"tu1": "pushes to main"})
        self.assertEqual(back.uses["tu1"], ("Bash", {"command": "git push"}))
        self.assertEqual(back.uses["tu2"], ("Write", {"content": "…"}))


if __name__ == "__main__":
    unittest.main()

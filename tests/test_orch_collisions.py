"""The orchestrator's drivers must not collide: its messages (the user, threads, the intake lane), the engine's events,
the review round and the CI watch.
- Two runs of one thread never start at the same time: a run that ends and starts the next message, and a message just
  sent, meet at the same moment (3 and 5 Dec: two logs of the orchestrator started in the same second on one session).
- The same thing is not told to the orchestrator twice by two drivers: an event, a round and the CI watch keep one
  ledger (board/told.py); 12-13 Dec: 78 pairs of an event and a round about one thread within half an hour.
- What the board wrote itself (an event, a round) never runs before a person's message that waits in the queue.
- Events are not lost with the run that carried them: a failed, stopped or usage-limited run puts them back.
No real agent runs. Run:  python -I tests\\test_orch_collisions.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-collisions-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import ciwatch, config, events, intake, orch, rounds, runs, store, threads, told
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


RealThread = threading.Thread        # (the tests patch threading.Thread inside runs, which is the same module)


class P:
    pid = 999_996


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done", "cwd": str(TMP)}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        runs._starting.clear()
        self.sent, self.n = [], 0
        self.addCleanup(setattr, threads, "enqueue", threads.enqueue)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        self.addCleanup(setattr, rounds, "PR_CHECK", rounds.PR_CHECK)
        threads.enqueue = self.fake_enqueue
        store.save_and_push = lambda: None
        rounds.PR_CHECK = lambda pr: ""
        self.reply = {"state": "answered", "answer": "Done, one line per item."}

    def fake_enqueue(self, tid, text, **kw):
        self.n += 1
        m = {"id": f"m{self.n}", "thread": tid, "text": text, "at": stamp(), **kw, **self.reply}
        store.state["messages"].append(m)
        self.sent.append(m)
        return m

    def thread(self, tid, **kw):
        t = {"id": tid, "title": f"work {tid}", "status": "need", "updated": stamp(), "done": "did a thing", "left": "x",
             "needs": "", **kw}
        store.state["threads"][tid] = t
        return t


class OneRunAtATime(Base):
    def setUp(self):
        super().setUp()
        self.thread("T01", status="need", cwd=str(TMP), run="idle")
        self.spawned = []
        self.gate = threading.Event()

    def message(self, text):
        m = {"id": f"q{len(store.state['messages'])}", "thread": "T01", "text": text, "at": stamp(), "state": "queued"}
        store.state["messages"].append(m)
        return m

    def slow_spawn(self, args, *a, **k):
        self.spawned.append(args)
        self.gate.wait(2)                       # the process takes a moment to start: the window the race used
        return P()

    def test_two_starts_at_the_same_moment_make_one_run(self):
        a, b = self.message("first"), self.message("second")
        with mock.patch.object(runs, "spawn", side_effect=self.slow_spawn), mock.patch.object(runs.threading, "Thread"), \
                mock.patch.object(runs.usage, "record_start"):
            t1 = RealThread(target=runs.start_run, args=("T01", a))
            t1.start()
            while not self.spawned:                  # the first is inside spawn, not yet in store.procs
                time.sleep(0.01)
            runs.start_run("T01", b)                 # the second arrives now: it must not start a second run
            self.gate.set()
            t1.join(5)
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual((a["state"], b["state"]), ("running", "queued"), "the second waits in the queue for the run's end")
        self.assertIn("T01", store.procs)

    def test_the_claim_ends_with_the_start_even_when_it_fails(self):
        a = self.message("first")
        with mock.patch.object(runs, "spawn", side_effect=OSError("no such program")), mock.patch.object(runs, "fail_start"):
            runs.start_run("T01", a)
        self.assertNotIn("T01", runs._starting)
        b = self.message("again")
        self.gate.set()
        with mock.patch.object(runs, "spawn", side_effect=self.slow_spawn), mock.patch.object(runs.threading, "Thread"), \
                mock.patch.object(runs.usage, "record_start"):
            runs.start_run("T01", b)
        self.assertEqual(b["state"], "running")

    def test_a_running_thread_takes_no_second_run(self):
        store.procs["T01"] = P()
        a = self.message("go")
        with mock.patch.object(runs, "spawn", side_effect=self.slow_spawn):
            runs.start_run("T01", a)
        self.assertEqual((self.spawned, a["state"]), ([], "queued"))


class QueueOrder(Base):
    def queued(self, *specs):
        out = []
        for i, (kind, extra) in enumerate(specs):
            m = {"id": f"{kind}{i}", "thread": "ORCH", "text": kind, "at": stamp(100 - i), "state": "queued", **extra}
            store.state["messages"].append(m)
            out.append(m)
        return out

    def test_the_users_words_go_before_what_the_board_wrote(self):
        ev, rnd, user = self.queued(("events", {"event": True, "by_orch": True, "orch_kind": "events"}),
                                    ("round", {"event": True, "auto": True, "by_orch": True, "orch_kind": "review-round"}),
                                    ("user", {}))
        self.assertIs(intake.first_to_run("ORCH", [ev, rnd, user]), user)

    def test_compaction_completion_selects_the_person_before_the_round(self):
        rnd, user = self.queued(("round", {"by_orch": True, "orch_kind": "review-round"}), ("user", {}))
        self.assertIs(runs._next_queued("ORCH"), user)
        self.assertEqual(rnd["state"], "queued")

    def test_queue_recovery_selects_the_person_before_the_event(self):
        ev, user = self.queued(("events", {"event": True, "by_orch": True}), ("user", {}))
        store.state["threads"]["ORCH"]["updated"] = stamp(1000)
        self.assertEqual(runs.stranded(time.time() + runs.SWEEP_AFTER + 1), [("ORCH", user)])
        self.assertEqual(ev["state"], "queued")

    def test_a_thread_note_goes_before_a_round_too_and_the_oldest_of_the_users_goes_first(self):
        rnd, note, user = self.queued(("round", {"event": True, "by_orch": True, "orch_kind": "review-round"}),
                                      ("note", {"from_thread": "T5"}), ("user", {}))
        self.assertIs(intake.first_to_run("ORCH", [rnd, note, user]), note)

    def test_a_person_never_jumps_ahead_of_another_person_or_a_compaction(self):
        first, comp, second = self.queued(("first", {}), ("compact", {"compact": True}), ("second", {}))
        self.assertIs(intake.first_to_run("ORCH", [first, comp, second]), first)
        self.assertIs(intake.first_to_run("ORCH", [comp, second]), comp)

    def test_a_message_marked_now_still_goes_first(self):
        user, relay = self.queued(("user", {}), ("relay", {"by_orch": True, "orch_kind": "intake-relay", "now": True}))
        self.assertIs(intake.first_to_run("ORCH", [user, relay]), relay)

    def test_board_made_messages_keep_their_order_and_other_threads_are_untouched(self):
        a, b = self.queued(("events", {"event": True, "by_orch": True, "orch_kind": "events"}),
                           ("round", {"event": True, "by_orch": True, "orch_kind": "review-round"}))
        self.assertIs(intake.first_to_run("ORCH", [a, b]), a)
        w1 = {"id": "w1", "thread": "T01", "state": "queued", "event": True, "by_orch": True, "at": stamp()}
        w2 = {"id": "w2", "thread": "T01", "state": "queued", "at": stamp()}
        self.assertIs(intake.first_to_run("T01", [w1, w2]), w1)
        self.assertIsNone(intake.first_to_run("ORCH", []))


class ToldOnce(Base):
    def setUp(self):
        super().setUp()
        self.t0 = time.time()

    def test_an_event_then_a_round_about_the_same_thread_tell_the_orchestrator_once(self):
        self.thread("T01", needs="pick the product name")
        events.record_event("T01", "ask-user", "pick the product name", "now", now_s=self.t0)
        self.assertIn("T01 asks you", orch.flush_events(self.t0 + 1))
        self.assertIsNone(rounds.run_round(force=True), "the round has nothing the event did not say")
        self.assertEqual([m["orch_kind"] for m in self.sent], ["events"])
        self.assertIn("told already by the events", store.state["orchRounds"]["last"]["result"])

    def test_a_round_then_an_event_about_the_same_thread_tell_the_orchestrator_once(self):
        self.thread("T01", needs="pick the product name")
        self.assertIn("T01", rounds.run_round(force=True))
        events.record_event("T01", "ask-user", "pick the product name", "now", now_s=self.t0)
        self.assertIsNone(orch.flush_events(self.t0 + 1))
        self.assertEqual(events.events_box()["pending"], [], "dropped, not kept for later")
        self.assertEqual([m["orch_kind"] for m in self.sent], ["review-round"])

    def test_a_thread_that_moved_on_is_told_again(self):
        t = self.thread("T01", needs="pick the product name")
        self.assertIn("T01", rounds.run_round(force=True))
        t["needs"] = "pick the logo too"                      # it asks something else now
        events.record_event("T01", "ask-user", "pick the logo too", "now", now_s=self.t0)
        self.assertIn("T01 asks you", orch.flush_events(self.t0 + 1))

    def test_a_message_that_got_no_usable_answer_covers_nothing(self):
        self.thread("T01", needs="pick the product name")
        self.reply = {"state": "failed", "answer": "You've hit your weekly limit"}
        self.assertIn("T01", rounds.run_round(force=True))
        events.record_event("T01", "ask-user", "pick the product name", "now", now_s=self.t0)
        self.assertIn("T01 asks you", orch.flush_events(self.t0 + 1))

    def test_what_was_told_long_ago_is_told_again(self):
        self.thread("T01", needs="pick the product name")
        self.assertIn("T01", rounds.run_round(force=True))
        store.state["orchTold"]["T01"]["at"] = self.t0 - told.TTL - 5
        events.record_event("T01", "ask-user", "pick the product name", "now", now_s=self.t0)
        self.assertIn("T01 asks you", orch.flush_events(self.t0 + 1))

    def test_one_driver_does_not_cover_itself(self):
        self.thread("T01", needs="pick the product name")
        events.record_event("T01", "ask-user", "pick the product name", "now", now_s=self.t0)
        orch.flush_events(self.t0 + 1)
        store.state["messages"][-1]["state"] = "answered"
        events.record_event("T01", "ask-user", "pick the product name, again", "now", now_s=self.t0 + 100)
        self.assertIn("T01 asks you", orch.flush_events(self.t0 + 101), "a second event is the engine's own business")

    def test_a_batch_report_is_never_dropped(self):
        self.thread("T01", needs="x")
        self.assertIn("T01", rounds.run_round(force=True))
        events.record_event("T01", "batch", "all 3 finished", "now", now_s=self.t0, detail="report", batch="b1")
        self.assertIn("batch finished", orch.flush_events(self.t0 + 1))

    def test_the_drop_is_logged(self):
        self.thread("T01", needs="pick the product name")
        rounds.run_round(force=True)
        events.record_event("T01", "ask-user", "pick the product name", "now", now_s=self.t0)
        logged = []
        with mock.patch.object(store, "log_decision", side_effect=logged.append):
            orch.flush_events(self.t0 + 1)
        self.assertEqual([(d["decision"], d["thread"], d["kind"]) for d in logged], [("told-already", "T01", "ask-user")])


class ToldCI(Base):
    def setUp(self):
        super().setUp()
        self.item = {"key": "acme/app main", "line": "acme/app main is red: tests", "sig": "checks|tests", "owner": "T5",
                     "send": True}
        self.addCleanup(setattr, ciwatch, "look", ciwatch.look)
        ciwatch.look = lambda now: ({"acme/app"}, set(), [dict(self.item)])
        self.addCleanup(setattr, ciwatch.ghcalls, "low", ciwatch.ghcalls.low)
        ciwatch.ghcalls.low = lambda kind: None

    def test_the_ci_watch_then_the_round_list_a_red_item_once(self):
        self.assertIn("acme/app main is red", ciwatch.run_watch(force=True))
        self.assertIsNone(rounds.run_round(force=True), "the same red item, unchanged: the watch told ORCH already")
        self.assertEqual([m["orch_kind"] for m in self.sent], ["ci-watch"])

    def test_a_red_item_that_changed_is_listed_again(self):
        ciwatch.run_watch(force=True)
        self.item["sig"] = "checks|tests|lint"
        store.state["ciWatch"]["open"]["acme/app main"]["sig"] = "checks|tests|lint"
        self.assertIn("acme/app main", rounds.run_round(force=True))

    def test_the_round_then_the_ci_watch_send_a_red_item_once(self):
        ciwatch.run_watch(force=True)
        store.state["messages"].clear()
        self.sent.clear()
        store.state["orchRounds"] = {}
        store.state["ciWatch"]["sent"].clear()           # the watch forgot (as after a fresh red)
        store.state["orchTold"].clear()
        self.assertIn("acme/app main", rounds.run_round(force=True))
        self.sent.clear()
        self.assertIsNone(ciwatch.run_watch(force=True), "the round listed it a moment ago")
        self.assertEqual(self.sent, [])


class EventsSurviveTheirRun(Base):
    def setUp(self):
        super().setUp()
        self.t0 = time.time()
        self.thread("T01")

    def send(self):
        events.record_event("T01", "ask-user", "merge it?", "now", now_s=self.t0)
        text = orch.flush_events(self.t0 + 1)
        self.assertIn("T01 asks you", text)
        return self.sent[-1]

    def test_a_run_that_failed_puts_its_events_back_for_later(self):
        m = self.send()
        m["state"], m["answer"] = "failed", "You've hit your weekly limit"
        with store.lock:
            self.assertEqual(orch.events_back(m), 1)
        pending = events.events_box()["pending"]
        self.assertEqual([(e["thread"], e["line"]) for e in pending], [("T01", "merge it?")])
        self.assertIsNone(orch.flush_events(self.t0 + 2), "not at once: the limit would fail it again")
        self.assertIn("T01 asks you", orch.flush_events(self.t0 + orch.EVENTS_RETRY_S + 5))

    def test_a_stopped_run_puts_its_events_back(self):
        m = self.send()
        m["state"], m["answer"] = "stopped", "stopped by you."
        with store.lock:
            self.assertEqual(orch.events_back(m), 1)

    def test_a_usable_answer_keeps_them_gone(self):
        m = self.send()
        with store.lock:
            self.assertEqual(orch.events_back(m), 0)
        self.assertEqual(events.events_box()["pending"], [])
        self.assertNotIn("events", m)

    def test_an_answer_that_is_only_a_limit_notice_puts_them_back(self):
        m = self.send()
        m["answer"] = "You've hit your weekly limit · resets 11am (Europe/Berlin)"
        with store.lock:
            self.assertEqual(orch.events_back(m), 1)

    def test_they_are_put_back_once_and_never_twice(self):
        m = self.send()
        m["state"] = "failed"
        with store.lock:
            self.assertEqual(orch.events_back(m), 1)
            self.assertEqual(orch.events_back(m), 0)
        self.assertEqual(len(events.events_box()["pending"]), 1)

    def test_an_event_that_came_again_meanwhile_is_not_doubled(self):
        m = self.send()
        events.record_event("T01", "ask-user", "merge it?", "now", now_s=self.t0 + 5)
        m["state"] = "failed"
        with store.lock:
            self.assertEqual(orch.events_back(m), 0)
        self.assertEqual(len(events.events_box()["pending"]), 1)


if __name__ == "__main__":
    unittest.main()

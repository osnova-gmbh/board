"""effective_state (board/effective.py): the one value that says where a thread stands, read from the fields of every
stop (docs/thread-stops.md). Every stop the board or the orchestrator owns has a clock; at the clock the owner is the user."""
import calendar
import time
import unittest
from unittest import mock

from board import effective, payload
from board.effective import Facts, effective_state

NOW = calendar.timegm(time.strptime("2026-12-13T12:00:00Z", "%Y-%m-%dT%H:%M:%SZ"))


def at(hours_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - hours_ago * 3600))


def later(hours: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + hours * 3600))


def thread(**kw):
    return {"id": "T1", "status": "need", "needs": "", "updated": at(1), **kw}


# name: (thread fields, facts, (state, blocker, kind, owner))
CASES = {
    "done": (thread(status="done"), Facts(), ("done", "", "done", "")),
    "a run is going": (thread(status="working", run="running"), Facts(running=True), ("working", "", "activity", "board")),
    "a card waits": (thread(status="working"), Facts(card=True), ("needs", "needs", "card", "user")),
    "brake rest": (thread(status="need", limit={"until": later(0.3), "at": at(0.2), "rest": "brake", "why": "x"}), Facts(),
                   ("working", "rest", "brake", "board")),
    "stuck rest": (thread(limit={"until": later(1), "at": at(0), "rest": "stuck", "why": "same DONE twice"}), Facts(),
                   ("working", "rest", "stuck", "board")),
    "usage limit": (thread(limit={"until": later(5), "at": at(1), "what": "run", "when": "4:30am"}), Facts(),
                    ("working", "rest", "usage-limit", "board")),
    "engine failed rest": (thread(limit={"until": later(0.2), "at": at(0), "rest": "engine", "why": "no answer"}), Facts(),
                           ("working", "rest", "engine failed", "board")),
    "orchestrator hold": (thread(hold={"why": "kept for the judge", "by": "orchestrator", "at": at(2), "stop": False}), Facts(),
                          ("working", "hold", "orchestrator", "orchestrator")),
    "user hold": (thread(hold={"why": "stop", "by": "user", "at": at(2), "stop": True}), Facts(), ("needs", "hold", "user", "user")),
    "snooze": (thread(snoozeUntil=later(30)), Facts(), ("working", "hold", "snooze", "user")),
    "waits to start": (thread(startWhen={"conds": [{"thread": "T2", "is": "done"}], "by": "orchestrator", "set": at(2), "text": "T2 is done"}),
                       Facts(), ("working", "wait", "start-when", "board")),
    "blocked start": (thread(startWhen={"conds": [{"pr": "o/r#1"}], "by": "orchestrator", "set": at(2), "text": "x", "blocked": "PR closed"}),
                      Facts(), ("needs", "wait", "blocked", "user")),
    "wait": (thread(waitFor={"conds": [{"pr": "o/r#1"}], "by": "engine", "set": at(2), "text": "PR o/r#1 merged"}), Facts(),
             ("working", "wait", "wait", "board")),
    "wait for a time": (thread(waitFor={"conds": [{"at": later(5)}], "by": "user", "set": at(2), "text": "at 17:00"}), Facts(),
                        ("working", "wait", "wait", "board")),
    "review": (thread(status="working", waitingReview="T9"), Facts(review_going=True), ("working", "wait", "review", "board")),
    "hand-over": (thread(handoff={"item": "start the stack", "at": at(1), "why": "no docker"}), Facts(),
                  ("working", "needs", "handoff", "orchestrator")),
    "parked outside": (thread(parked={"note": "waits for something outside", "at": at(3), "on": "outside"}), Facts(),
                       ("working", "wait", "outside", "orchestrator")),
    "parked on the user": (thread(parked={"note": "a go-ahead", "at": at(3), "on": "you"}), Facts(), ("needs", "needs", "park-you", "user")),
    "parked on a report": (thread(parked={"note": "left open", "at": at(3), "on": "report"}), Facts(),
                           ("needs", "needs", "park-report", "user")),
    "accept as done": (thread(complete=True, needs="the goal looks reached: accept as done"), Facts(), ("needs", "needs", "accept", "user")),
    "a question": (thread(needs="Deploy the fix?"), Facts(), ("needs", "needs", "question", "user")),
    "nothing asked": (thread(), Facts(), ("needs", "needs", "idle", "user")),
    "working, nothing going": (thread(status="working", updated=at(0.1)), Facts(), ("working", "", "idle-working", "board")),
}


class Mapping(unittest.TestCase):
    def test_every_stop_maps_to_one_state_blocker_kind_and_owner(self):
        for name, (t, facts, want) in CASES.items():
            e = effective_state("T1", t, NOW, facts)
            self.assertEqual((e.state, e.blocker, e.kind, e.owner), want, name)

    def test_the_view_writes_nothing(self):
        for name, (t, facts, _want) in CASES.items():
            before = repr(sorted(t.items()))
            effective_state("T1", t, NOW, facts)
            self.assertEqual(repr(sorted(t.items())), before, name)


class Clocks(unittest.TestCase):
    def test_a_stop_somebody_else_owns_always_has_a_clock(self):
        # "working" has an end: only activity, or a stop that is the user's own (snooze), may have no board clock
        for name, (t, facts, _want) in CASES.items():
            e = effective_state("T1", t, NOW, facts)
            if e.state == "working" and e.kind != "activity":
                self.assertTrue(e.until, name)

    def test_when_the_clock_runs_out_the_owner_is_the_user(self):
        year = NOW + 365 * 86400
        for name, (t, facts, _want) in CASES.items():
            e = effective_state("T1", t, year, facts)
            if e.state == "done" or e.kind == "activity" or (e.owner == "user" and e.state == "needs"):
                continue
            if t.get("snoozeUntil"):
                continue                      # a snooze that ran out is cleared by the store
            self.assertEqual((e.state, e.owner), ("needs", "user"), name)
            self.assertTrue(e.kind.startswith("expired:"), (name, e.kind))

    def test_the_chain_of_orchestrator_holds_reaches_the_user_after_a_day(self):
        t = thread(hold={"why": "kept for the judge", "by": "orchestrator", "at": at(30), "stop": False})
        e = effective_state("T1", t, NOW)
        self.assertEqual((e.state, e.owner, e.kind), ("needs", "user", "expired:orchestrator"))
        t = thread(hold={"why": "kept for the judge", "by": "orchestrator", "at": at(23), "stop": False})
        self.assertEqual(effective_state("T1", t, NOW).state, "working")

    def test_a_usage_limit_is_never_longer_than_a_week(self):
        t = thread(limit={"until": later(24 * 30), "at": at(1), "what": "run"})
        e = effective_state("T1", t, NOW)
        self.assertLess(effective.ts(e.until), NOW + 7 * 86400 + 3600)

    def test_a_wait_on_times_ends_at_the_latest_time(self):
        t = thread(waitFor={"conds": [{"at": later(5)}, {"at": later(9)}], "by": "user", "set": at(2), "text": "x"})
        self.assertEqual(effective_state("T1", t, NOW).until, later(9))

    def test_the_users_own_hold_stays_theirs_and_shows_its_review_date(self):
        t = thread(hold={"why": "stop", "by": "user", "at": at(24 * 4), "stop": True})
        e = effective_state("T1", t, NOW)
        self.assertEqual((e.state, e.owner, e.kind), ("needs", "user", "expired:user"))


SW = {"conds": [{"thread": "T2", "is": "done"}], "by": "orchestrator", "set": at(5), "text": "T2 is done"}
WF = {"conds": [{"pr": "o/r#1"}], "by": "engine", "set": at(5), "text": "PR o/r#1 merged"}


class HoldOverStartCondition(unittest.TestCase):
    """A hold can sit on a start condition ("plan only: nothing starts until the user says go"). The hold wins: the start
    condition is ignored until the hold clears, and shown next to it."""

    def test_the_hold_decides_and_the_start_condition_is_shown_next_to_it(self):
        t = thread(hold={"why": "plan only", "by": "orchestrator", "at": at(2), "stop": False}, startWhen=SW)
        e = effective_state("T1", t, NOW)
        self.assertEqual((e.state, e.blocker, e.kind, e.owner), ("working", "hold", "orchestrator", "orchestrator"))
        self.assertEqual(e.also, "waits to start: T2 is done")
        self.assertEqual(e.why, "plan only")

    def test_the_users_hold_over_a_start_condition_stays_the_users(self):
        t = thread(hold={"why": "wait for my go", "by": "user", "at": at(2), "stop": True}, startWhen=SW)
        e = effective_state("T1", t, NOW)
        self.assertEqual((e.state, e.blocker, e.owner), ("needs", "hold", "user"))
        self.assertIn("waits to start", e.also)

    def test_a_hold_over_a_wait_shows_it_too(self):
        t = thread(hold={"why": "plan only", "by": "orchestrator", "at": at(2), "stop": False}, waitFor=WF)
        self.assertEqual(effective_state("T1", t, NOW).also, "waits for: PR o/r#1 merged")

    def test_the_start_condition_counts_again_when_the_hold_clears(self):
        held = thread(hold={"why": "plan only", "by": "orchestrator", "at": at(2), "stop": False}, startWhen=SW)
        free = {k: v for k, v in held.items() if k != "hold"}
        e = effective_state("T1", free, NOW)
        self.assertEqual((e.blocker, e.kind, e.also), ("wait", "start-when", ""))

    def test_a_hold_whose_clock_ran_out_is_the_users_whatever_waits_under_it(self):
        t = thread(hold={"why": "plan only", "by": "orchestrator", "at": at(30), "stop": False}, startWhen=SW)
        e = effective_state("T1", t, NOW)
        self.assertEqual((e.state, e.owner, e.kind), ("needs", "user", "expired:orchestrator"))
        self.assertEqual(e.also, "waits to start: T2 is done")

    def test_without_a_hold_nothing_is_shown_next_to_anything(self):
        for name, (t, facts, _want) in CASES.items():
            if not t.get("hold"):
                self.assertEqual(effective_state("T1", t, NOW, facts).also, "", name)

    def test_the_page_gets_it(self):
        state = {"threads": {"T1": thread(hold={"why": "x", "by": "orchestrator", "at": at(1), "stop": False}, startWhen=SW)},
                 "messages": [], "permissions": []}
        self.assertEqual(payload.page_state(state)["threads"]["T1"]["effective"]["also"], "waits to start: T2 is done")


class InThePage(unittest.TestCase):
    def test_the_payload_carries_it_per_thread(self):
        state = {"threads": {"T1": thread(hold={"why": "x", "by": "orchestrator", "at": at(1), "stop": False}),
                             "T2": thread(status="done")},
                 "messages": [], "permissions": []}
        # The fixture's hold is relative to NOW; use that clock at the payload boundary too.
        with mock.patch.object(payload.time, "time", return_value=NOW):
            out = payload.page_state(state)["threads"]
        self.assertEqual((out["T1"]["effective"]["blocker"], out["T1"]["effective"]["owner"]), ("hold", "orchestrator"))
        self.assertEqual(out["T2"]["effective"]["state"], "done")
        self.assertNotIn("effective", state["threads"]["T1"], "the stored thread is not changed")


if __name__ == "__main__":
    unittest.main()

"""Real spending/brake computations and on-disk decision records, without orchestration stubs."""
import importlib
import json
import time
from collections.abc import Iterable
from typing import Any

from test_real_http_lifecycle import BoardCase


ANSWER = "Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none\nOPTION: wire it | Wire it into the CLI"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class StateCase(BoardCase):
    def setUp(self):
        super().setUp()
        # Import actual modules against this case's temporary BOARD_DATA. BoardCase
        # restores the previous module registry after each test; no functions are replaced.
        for name in ('config', 'store', 'brakes', 'decisions', 'textrules'):
            setattr(self, 'engine_decisions' if name == 'decisions' else name, importlib.import_module('board.' + name))
        self.store.state.clear()
        self.store.state.update(threads={tid: {'id': tid, 'title': 'demo ' + tid, 'goal': 'make the parser work',
                                         'cwd': str(self.data), 'driver': 'board', 'status': 'need',
                                         'run': 'idle', 'options': [], 'needs': ''}
                                    for tid in ('T1', 'T2', 'ORCH')}, messages=[], permissions=[])

    def answered(self, tid='T1', answer=ANSWER, ago=0, **kw):
        msg = {'id': f'm{len(self.store.state["messages"])}', 'thread': tid, 'text': 'go', 'at': stamp(ago + 60),
               'state': 'answered', 'answer': answer, 'startedAt': stamp(ago + 60),
               'answeredAt': stamp(ago), 'cost': kw.pop('cost', 0.1), **kw}
        self.store.state['messages'].append(msg)
        return msg

    def log(self, tid='T1', ago=0, **entry):
        with self.store.DECISIONS_LOG.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'thread': tid, 'at': stamp(ago), **entry}) + '\n')

    def decisions(self, tid='T1'):
        return self.store.recent_decisions(tid, n=999)


class Brakes(StateCase):
    # budget tests follow SPEND_CAP_PER_HOUR, whatever it is set to (it was raised from $5 to $40)
    def test_budget(self):
        cap = self.config.SPEND_CAP_PER_HOUR
        self.answered(cost=cap * 0.6, ago=600)
        self.answered(cost=cap * 0.5, ago=60)
        hit = self.brakes.brakes("T1", self.store.state["messages"], [], time.time())
        self.assertEqual(hit[0], "rest")
        self.assertIn(f"${cap * 1.1:.2f}", hit[1])
        self.assertIn(f"${cap:.2f} cap", hit[1])

    def test_engine_costs_count_toward_the_cap(self):
        cap = self.config.SPEND_CAP_PER_HOUR
        self.answered(cost=cap * 0.5, ago=600)                        # the thread's own run: half the cap
        for i in range(3):                                            # engine calls: another 0.6 of the cap
            self.log(decision="continue", cost_usd=cap * 0.2, ago=300 + i)
        self.log(decision="continue", cost_usd=cap * 5, ago=4000)     # older than an hour: not counted
        self.log(decision="continue", cost_usd=cap * 5, cost_dup=True, ago=100)   # a repeat of a fallback's cost
        hit = self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time())
        self.assertEqual(hit[0], "rest")
        self.assertIn(f"${cap * 1.1:.2f}", hit[1])
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], [], time.time()), "without the engine's costs it was under")

    def test_engine_costs_of_another_thread_dont_count(self):
        self.log(tid="T2", decision="continue", cost_usd=self.config.SPEND_CAP_PER_HOUR * 2, ago=60)
        self.assertEqual(self.brakes.engine_spend("T1", self.store.recent_decisions("T2", n=9) + self.decisions(), time.time()), 0)

    def test_budget_at_cap_is_not_over(self):
        self.answered(cost=self.config.SPEND_CAP_PER_HOUR, ago=60)
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], [], time.time()))

    def test_budget_only_last_hour(self):
        self.answered(cost=self.config.SPEND_CAP_PER_HOUR * 2, ago=4000)
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], [], time.time()))

    def test_spend_counts_increase_of_running_total(self):
        # a resumed session reports its running total: 4.87, 5.63, 6.54 is 6.54 spent, not 17.04
        for i, c in enumerate((4.87, 5.63, 6.54)):
            self.store.state["messages"].append({"id": f"c{i}", "thread": "T1", "text": "x", "at": stamp(300 - i),
                                        "answeredAt": stamp(300 - i), "state": "answered", "cost": c})
        self.assertAlmostEqual(self.brakes.spend_last_hour("T1", self.store.state["messages"], time.time()), 6.54, places=2)
        # a fresh session starts again from a low total and counts in full
        self.store.state["messages"].append({"id": "c9", "thread": "T1", "text": "x", "at": stamp(5), "answeredAt": stamp(5),
                                    "state": "answered", "cost": 0.5})
        self.assertAlmostEqual(self.brakes.spend_last_hour("T1", self.store.state["messages"], time.time()), 7.04, places=2)

    def test_a_total_a_little_lower_is_the_same_session(self):
        # 5 Dec: two runs of one session overlapped, and the second reported a little less than the first: 175.15,
        # 176.11, 175.94. The whole 175.94 was booked as that hour's spend, and a thread that had spent $8 was paused
        # for $184 over a $40 cap, with its goal reached and nothing left
        cap = self.config.SPEND_CAP_PER_HOUR
        self.answered(cost=cap * 4.00, ago=5000)                      # the session's total an hour and more ago
        self.answered(cost=cap * 4.03, ago=900)
        self.answered(cost=cap * 4.05, ago=120)
        self.answered(cost=cap * 4.046, ago=60)                       # a little under the answer before it
        self.assertAlmostEqual(self.brakes.spend_last_hour("T1", self.store.state["messages"], time.time()), cap * 0.05, places=2)
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], [], time.time()))
        self.answered(cost=cap * 4.10, ago=5)                         # and it goes on from the lower total
        self.assertAlmostEqual(self.brakes.spend_last_hour("T1", self.store.state["messages"], time.time()), cap * 0.104, places=2)

    def test_a_much_lower_total_is_a_fresh_session_and_counts_in_full(self):
        cap = self.config.SPEND_CAP_PER_HOUR
        self.answered(cost=cap * 4.0, ago=5000)
        self.answered(cost=cap * 0.7, ago=600)                        # a new session's first answer
        self.answered(cost=cap * 1.2, ago=60)
        hit = self.brakes.brakes("T1", self.store.state["messages"], [], time.time())
        self.assertEqual(hit[0], "rest")
        self.assertIn(f"${cap * 1.2:.2f}", hit[1])

    def test_answers_count_in_the_order_they_came(self):
        # a message sent while the thread works can be answered before an earlier one. In the order they were sent
        # the totals read 3.0, 3.5, 3.1: a drop, and 3.1 times the cap booked as spent
        cap = self.config.SPEND_CAP_PER_HOUR
        self.answered(cost=cap * 3.0, ago=5000)
        first = self.answered(cost=cap * 3.5, ago=60)                 # sent first, answered last
        second = self.answered(cost=cap * 3.1, ago=300)               # sent second, answered first
        self.assertLess(self.store.state["messages"].index(first), self.store.state["messages"].index(second))
        self.assertAlmostEqual(self.brakes.spend_last_hour("T1", self.store.state["messages"], time.time()), cap * 0.5, places=2)
        self.assertEqual([round(own / cap, 2) for m, own in self.brakes.own_spend("T1", self.store.state["messages"])], [3.0, 0.1, 0.4])
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], [], time.time()))

    def test_the_engine_is_told_what_the_run_itself_cost(self):
        # "This run: cost $176.11" for a run that cost $0.96: the session's running total is not the run's cost
        self.answered(cost=175.15, ago=5000)
        run = self.answered(cost=176.11, ago=60)
        self.assertAlmostEqual(self.brakes.run_cost("T1", self.store.state["messages"], run), 0.96, places=2)
        text = self.engine_decisions.engine_prompt("T1", self.store.state["threads"]["T1"], run, self.textrules.parse_summary(ANSWER),
                                       self.store.state["messages"], [])
        self.assertIn("This run: cost $0.96,", text)
        self.assertNotIn("$176.11", text)
        free = self.answered(cost=None, ago=5)                        # a run that reports no cost (Codex)
        self.assertIsNone(self.brakes.run_cost("T1", self.store.state["messages"], free))
        self.assertIn("This run: cost unknown,", self.engine_decisions.engine_prompt("T1", self.store.state["threads"]["T1"], free,
                                                                         self.textrules.parse_summary(ANSWER), self.store.state["messages"], []))

    def test_decisions_per_hour(self):
        for i in range(self.config.DECISIONS_PER_HOUR):
            self.log(decision="review", ago=100 + i)
        hit = self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time())
        self.assertEqual(hit[0], "rest")
        self.assertIn("12 engine decisions", hit[1])
        # it may go on once the oldest decision has left the hour (it was logged 100 + 11 s ago)
        free = self.brakes.free_at(hit[1], self.decisions(), time.time())
        self.assertAlmostEqual(free - time.time(), 3600 - 111 + 30, delta=5)

    def test_old_decisions_dont_count(self):
        for i in range(20):
            self.log(decision="review", ago=4000 + i)
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time()))

    def test_continue_streak_and_user_reset(self):
        self.store.state["messages"].append({"principal": "user", "id": "u", "thread": "T1", "text": "hi", "at": stamp(3000), "state": "answered"})
        for i in range(self.config.CONTINUE_LIMIT):
            self.log(decision="continue", ago=2000 - i)
        hit = self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time())
        self.assertEqual(hit[0], "rest")
        self.assertIn("5 automatic continues", hit[1])
        self.assertAlmostEqual(self.brakes.free_at(hit[1], self.decisions(), time.time()) - time.time(), self.config.STREAK_REST_SECS, delta=5)
        since = self.brakes.user_spoke_at("T1", self.store.state["messages"])
        for sender in ("supervisor:codex", "agent:claude", "thread:T832", "orchestrator", "decision-engine", "unknown", "board", None):
            note = {"id": str(sender), "thread": "T1", "text": "yes", "at": stamp(15), "state": "answered"}
            if sender:
                note["principal"] = sender
            self.store.state["messages"].append(note)
            self.assertEqual(self.brakes.user_spoke_at("T1", self.store.state["messages"]), since)
            self.assertEqual(len(self.brakes.streak_decisions("T1", self.store.state["messages"], self.decisions())), self.config.CONTINUE_LIMIT)
        self.store.state["messages"].append({"principal": "user", "id": "u2", "thread": "T1", "text": "go on", "at": stamp(10), "state": "answered"})
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time()))

    def test_fix_rounds_have_no_cap(self):
        # the owner removed the fix-round brake (3 Dec): any number of fix rounds in a short time goes on
        self.store.state["messages"].append({"id": "u", "thread": "T1", "text": "hi", "at": stamp(2000), "state": "answered"})
        for i in range(4):
            self.log(decision="continue", fix=True, ago=600 - i * 60)
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time()))




class DecisionsPerHourLimits(StateCase):
    """The per-hour brake counts exactly what the policy says, at its edges too."""

    def setUp(self) -> None:
        super().setUp()
        self.policy = importlib.import_module('board.policy')
        self._forced = self.policy.FORCED
        self.addCleanup(setattr, self.policy, 'FORCED', self._forced)

    def limit(self, n: float) -> None:
        # the streak brake is set out of reach: these tests are about the per-hour brake alone
        self.policy.FORCED = {"preset": "strict", "limits": {"decisions_per_hour": n, "continues_without_you": 10 ** 6}}
        self.assertEqual(self.policy.limit("decisions_per_hour"), n)

    def hit(self) -> tuple[str, str] | None:
        return self.brakes.brakes("T1", self.store.state["messages"], self.decisions(), time.time())

    def test_one_under_the_limit_goes_on_and_the_limit_itself_rests(self) -> None:
        self.limit(12)
        for i in range(11):
            self.log(decision="continue", ago=100 + i)
        self.assertIsNone(self.hit())
        self.log(decision="review", ago=50)
        self.assertEqual(self.hit(), ("rest", "brake: 12 engine decisions in the last hour (limit 12)"))

    def test_only_engine_decisions_count_not_the_boards_rests_or_brakes(self) -> None:
        self.limit(12)
        for i in range(11):
            self.log(decision="continue", ago=100 + i)
        for i in range(30):                          # the board's own entries, however many, never fill the hour
            self.log(decision="rest", rest="brake", ago=200 + i)
            self.log(decision="continue", brake=True, ago=300 + i)
            self.log(decision="super-action", ago=400 + i)
        self.log(decision="approve", ago=4000)       # a legacy kind counts, but only inside the hour
        self.assertEqual(len(self.brakes.hour_decisions(self.decisions(), time.time())), 11)
        self.assertIsNone(self.hit())
        self.log(decision="escalate", ago=20)        # a legacy engine kind inside the hour counts
        self.assertEqual(self.hit()[0], "rest")

    def test_another_threads_decisions_never_fill_this_threads_hour(self) -> None:
        self.limit(12)
        for i in range(40):
            self.log(tid="T2", decision="continue", ago=100 + i)
        self.assertIsNone(self.hit())

    def test_a_limit_of_zero_rests_without_waking_every_minute(self) -> None:
        # zero engine decisions an hour: the thread rests; it is looked at again like the spend cap, not re-decided
        # (and rested again) every 60 seconds with nothing in the hour that could ever leave it
        self.limit(0)
        hit = self.hit()
        self.assertEqual(hit[0], "rest")
        self.assertIn("limit 0", hit[1])
        wait = self.brakes.free_at(hit[1], self.decisions(), time.time()) - time.time()
        self.assertAlmostEqual(wait, self.config.BUDGET_REST_SECS, delta=5)

    def test_a_fractional_limit_under_one_behaves_like_zero_in_both_places(self) -> None:
        self.limit(0.5)
        hit = self.hit()
        self.assertEqual(hit[0], "rest")
        wait = self.brakes.free_at(hit[1], self.decisions(), time.time()) - time.time()
        self.assertAlmostEqual(wait, self.config.BUDGET_REST_SECS, delta=5)

    def write(self, entries: Iterable[dict[str, Any]]) -> None:
        with self.store.DECISIONS_LOG.open('a', encoding='utf-8') as stream:
            for e in entries:
                stream.write(json.dumps({'thread': 'T1', **e}) + '\n')

    def test_the_boards_own_entries_never_push_counted_decisions_out_of_the_hour(self) -> None:
        # the index keeps only store.INDEX_KEEP entries: 400 decisions and one rest after them leave 399 decisions in
        # it, but the hour holds 400, and the brake counts the hour
        keep = self.store.INDEX_KEEP
        self.limit(keep)
        self.write({'at': stamp(2000 - i), 'decision': 'continue'} for i in range(keep))
        self.write([{'at': stamp(10), 'decision': 'rest', 'rest': 'brake'}])
        decs = self.store.recent_decisions("T1", n=400)
        self.assertEqual(len(decs), keep)
        self.assertEqual(sum(1 for d in decs if d['decision'] == 'continue'), keep - 1)
        hit = self.brakes.brakes("T1", self.store.state["messages"], decs, time.time())
        self.assertEqual(hit, ("rest", f"brake: {keep} engine decisions in the last hour (limit {keep})"))
        free = self.brakes.free_at(hit[1], decs, time.time()) - time.time()
        self.assertAlmostEqual(free, 3600 - 2000 + 30, delta=5)     # when the oldest of the 400 leaves the hour

    def test_a_limit_above_what_the_board_keeps_in_memory_counts_exactly(self) -> None:
        keep = self.store.INDEX_KEEP
        self.limit(keep + 50)
        self.write({'at': stamp(3000 - i), 'decision': 'review'} for i in range(keep + 49))
        self.write({'at': stamp(4000 + i), 'decision': 'review'} for i in range(100))     # older than the hour
        self.assertIsNone(self.hit())
        self.assertEqual(len(self.brakes.hour_decisions(self.decisions(), time.time())), keep + 49)
        self.write([{'at': stamp(5), 'decision': 'review'}])
        self.assertEqual(self.hit(), ("rest", f"brake: {keep + 50} engine decisions in the last hour (limit {keep + 50})"))

    def test_a_full_index_out_of_stamp_order_still_counts_the_whole_hour(self) -> None:
        # a backdated entry is appended after newer ones: the index is in append order, so its first entry is not the
        # oldest; the hour is judged on the oldest stamp, the count and the wake time are exact
        keep = self.store.INDEX_KEEP
        self.limit(keep)
        self.write([{'at': stamp(3500), 'decision': 'continue'}])                   # cut off from the index below
        self.write([{'at': stamp(4000), 'decision': 'rest', 'rest': 'brake'}])      # appended later, stamped earlier
        self.write({'at': stamp(100 + i), 'decision': 'continue'} for i in range(keep - 1))
        decs = self.store.recent_decisions("T1", n=400)
        self.assertEqual(len(decs), keep)
        self.assertEqual(decs[0]['at'], stamp(4000))                               # the first is out of the hour
        self.assertEqual(sum(1 for d in decs if d['decision'] == 'continue'), keep - 1)
        now = time.time()
        self.assertEqual(len(self.brakes.hour_decisions(decs, now)), keep)
        hit = self.brakes.brakes("T1", self.store.state["messages"], decs, now)
        self.assertEqual(hit, ("rest", f"brake: {keep} engine decisions in the last hour (limit {keep})"))
        self.assertAlmostEqual(self.brakes.free_at(hit[1], decs, now) - now, 3600 - 3500 + 30, delta=5)

    def test_a_full_index_reaching_back_past_the_hour_is_not_read_again(self) -> None:
        keep = self.store.INDEX_KEEP
        self.limit(12)
        self.write({'at': stamp(5000 - i), 'decision': 'review'} for i in range(keep))
        decs = self.store.recent_decisions("T1", n=400)
        self.assertEqual(len(self.brakes.hour_decisions(decs, time.time())), 0)
        self.assertIsNone(self.brakes.brakes("T1", self.store.state["messages"], decs, time.time()))

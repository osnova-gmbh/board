"""The stats' precomputed facts and the page's numbers (board/statscache.py, board/statsview.py): the ledger and the
decision log are read once and then only what was appended, a request reads none of them, the daily numbers add up
to the period's, the filters keep what matches, and the period's numbers are the ones board/periods.py gives.
No agent runs. Run:  python -I tests\\test_stats_cache.py
"""
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-stats-cache-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, periods, statscache, stats, statsview, store, usage, web
assert config.DATA == TMP, "tests must never touch the real data folder"

DAY = 86400
NOW = time.mktime((2026, 12, 20, 12, 0, 0, 0, 0, -1))
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
LEDGER, DECISIONS = usage.LEDGER, TMP / "decisions.jsonl"


def stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def run_lines(rid: str, tid: str, at: float, kind: str = "work", model: str = OPUS, engine: str = "claude", spend: float | None = None,
              turns: int | None = None, where: str = "local", repo: str = "o/board") -> list[str]:
    start = {"ev": "start", "run": rid, "thread": tid, "at": at, "engine": engine, "model": model, "effort": "high",
             "where": where, "cwd": "/x", "repo": repo, "kind": kind}
    end = {"ev": "end", "run": rid, "end": at + 600, "outcome": "answered"}
    if spend is not None:
        end.update(spend=spend, spendBy={model: spend}, tokens=1000, cum=False)
    if turns is not None:
        end["agentTurns"] = turns
    return [json.dumps(start), json.dumps(end)]


def write(path: pathlib.Path, lines: list[str], mode: str = "w") -> None:
    with open(path, mode, encoding="utf-8") as f:
        f.write("".join(x + "\n" for x in lines))


def fixture() -> tuple[list[str], list[str]]:
    d1, d2 = NOW - 2 * DAY, NOW - DAY
    runs: list[tuple[str, str, float, dict[str, Any]]] = [("a", "T1", d1, {"spend": 4.0, "turns": 30}), ("b", "T1", d2, {"spend": 2.0, "turns": 10}),
            ("c", "T2", d1, {"model": SONNET, "spend": 1.0, "turns": 12}),
            ("d", "T3", d2, {"engine": "codex", "model": "gpt-x", "spend": None}),
            ("r1", "T8", d1 + 600, {"kind": "review", "model": SONNET, "spend": 0.5}),
            ("r2", "T9", d1 + 900, {"kind": "review", "model": SONNET, "spend": 0.25}),
            ("o", "ORCH", d1, {"kind": "orchestrator", "spend": 3.0}),
            ("z", "T0", NOW - 40 * DAY, {"spend": 100.0})]
    lines = [x for rid, tid, at, kw in runs for x in run_lines(rid, tid, at, **kw)]
    lines.append(json.dumps({"ev": "backfill", "at": 1, "runs": 0}))
    decisions = [
        {"thread": "T1", "decision": "review-result", "from": "T8", "verdict": "concerns", "must_fix": "a; b", "passed": False,
         "must_count": 2, "should_count": 0, "failed": False, "at": stamp(d1 + 1200)},
        {"thread": "T1", "decision": "review-fixed", "from": "T8", "at": stamp(d2 + 600)},
        {"thread": "T2", "decision": "review-result", "from": "T9", "verdict": "ok", "must_fix": "nothing", "passed": True,
         "must_count": 0, "should_count": 0, "failed": False, "at": stamp(d1 + 1500)},
        {"thread": "T2", "decision": "complete", "at": stamp(d1 + 2000)},
        {"thread": "T1", "decision": "complete", "at": stamp(d2 + 2000)},
        {"thread": "T1", "decision": "complete", "at": stamp(d2 + 3000)},       # judged twice: one thread, finished once
        {"thread": "T1", "decision": "ask-user", "at": stamp(d1 + 100), "inputs": {"run": "a"}},
        {"thread": "T1", "decision": "ask-user", "at": stamp(d2 + 100), "inputs": {"run": "b"}},
        {"thread": "T1", "decision": "continue", "cost_usd": 0.5, "at": stamp(d1 + 50)},
        {"thread": "ORCH", "decision": "continue", "cost_usd": 0.25, "at": stamp(d1 + 60)},
        {"thread": "T1", "decision": "continue", "cost_usd": 0.5, "cost_dup": True, "at": stamp(d1 + 70)},
    ]
    return lines, [json.dumps(d) for d in decisions]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        import shutil
        for extra in ("archive", "baselines"):
            shutil.rmtree(TMP / extra, ignore_errors=True)
        for old in TMP.glob("decisions-*.jsonl"):
            old.unlink()
        statscache.reset()
        lines, decisions = fixture()
        write(LEDGER, lines)
        write(DECISIONS, decisions)
        with store.lock:
            store.state["threads"], store.state["messages"], store.state["permissions"] = {}, [], []
        self.facts = statscache.build()

    def now_facts(self) -> dict[str, Any]:
        facts = statscache.current()
        assert facts is not None
        return facts

    def over(self, **q: str | list[str]) -> dict[str, Any]:
        base = {"period": ["custom"], "from": [time.strftime("%Y-%m-%d", time.localtime(NOW - 4 * DAY))],
                "to": [time.strftime("%Y-%m-%d", time.localtime(NOW))]}
        base.update({k: v if isinstance(v, list) else [v] for k, v in q.items()})
        return statsview.overview(base, now=NOW + 3600, facts=statscache.current())


class Cache(Base):
    def test_the_ledger_is_read_once_and_then_only_what_is_new(self) -> None:
        self.assertEqual(len(self.facts["runs"]), 8)
        first_offset = statscache._inputs.ledger.offset
        write(LEDGER, run_lines("n", "T5", NOW - 3600, spend=1.5), "a")
        again = statscache.build()
        self.assertEqual(len(again["runs"]), 9)
        self.assertGreater(statscache._inputs.ledger.offset, first_offset)
        self.assertEqual(again["runs"]["n"]["spend"], 1.5)
        self.assertGreater(again["version"], self.facts["version"])

    def test_nothing_new_gives_the_same_facts_without_a_rebuild(self) -> None:
        self.assertIs(statscache.build(), self.facts)
        self.assertFalse(statscache.stale())

    def test_a_line_still_being_written_waits_for_its_end(self) -> None:
        with open(LEDGER, "a", encoding="utf-8") as f:
            f.write('{"ev": "start", "run": "half", "thread": "T6", "at": 5')
        self.assertNotIn("half", statscache.build(force=True)["runs"])
        with open(LEDGER, "a", encoding="utf-8") as f:
            f.write('000, "kind": "work", "engine": "claude"}\n')
        self.assertIn("half", statscache.build()["runs"])

    def test_a_ledger_that_got_shorter_is_read_again(self) -> None:
        lines, _ = fixture()
        write(LEDGER, lines[:4])
        self.assertEqual(sorted(statscache.build()["runs"]), ["a", "b"])

    def test_the_decision_log_keeps_the_lines_the_stats_use_with_their_times(self) -> None:
        kinds = {d["decision"] for d in self.facts["decisions"]}
        self.assertEqual(kinds, {"review-result", "review-fixed", "complete", "ask-user", "continue"})
        self.assertTrue(all(isinstance(d["_at"], int) and d["_at"] > 0 for d in self.facts["decisions"]))

    def test_a_request_reads_no_file(self) -> None:
        import builtins
        import pathlib as pl
        (TMP / "baselines").mkdir(exist_ok=True)
        (TMP / "baselines" / "b.json").write_text(json.dumps({"name": "b", "metrics": {"total": {"spendPerDay": 5.0}}}), encoding="utf-8")
        statscache.build()                                 # a recorded baseline reaches the facts with the other inputs

        def no(*a: Any, **k: Any) -> None:
            raise AssertionError("a request read a file")
        with mock.patch.object(builtins, "open", no), mock.patch.object(usage, "load", no), mock.patch.object(pl.Path, "read_text", no),                 mock.patch.object(pl.Path, "read_bytes", no), mock.patch.object(periods, "load", no):
            out = self.over(baseline="b")
            self.assertEqual(statsview.handle("/api/stats/baselines", {})[0], 200)
        self.assertFalse(out["building"])
        self.assertEqual(out["totals"]["threads"], 3)
        self.assertEqual(out["baseline"]["name"], "b")
        self.assertEqual([b["id"] for b in out["baselines"]], ["b"])

    def test_a_decision_log_rotated_at_the_turn_of_the_month_loses_nothing(self) -> None:
        before = self.over()["totals"]
        self.assertGreater(before["finished"], 0)
        DECISIONS.rename(TMP / "decisions-2026-12.jsonl")             # store.rotate_log: the month's file is renamed...
        write(DECISIONS, [json.dumps({"thread": "T7", "decision": "complete", "at": stamp(NOW - 3600)})])   # ...a new one starts
        self.assertTrue(statscache.stale())
        statscache.build()
        after = self.over()["totals"]
        self.assertEqual(after["finished"], before["finished"] + 1)              # the earlier month's lines are still counted
        self.assertEqual((after["reviews"], after["decisions"]), (before["reviews"], before["decisions"]))   # T7 ran in no period
        self.assertEqual(len(self.now_facts()["decisions"]), len(fixture()[1]) + 1)       # none twice, none lost
        DECISIONS.unlink()                                                         # a month file on its own is read too
        statscache.build()
        self.assertEqual(self.over()["totals"]["finished"], before["finished"])

    def test_the_cache_counts_what_the_direct_readers_count_across_the_rotation(self) -> None:
        DECISIONS.rename(TMP / "decisions-2026-12.jsonl")
        write(DECISIONS, [json.dumps({"thread": "T7", "decision": "complete", "at": stamp(NOW - 3600)})])
        statscache.build()
        cached = [d["at"] + d["decision"] for d in self.now_facts()["decisions"]]
        direct = [d["at"] + d["decision"] for d in periods._decisions()]
        self.assertTrue(direct)
        for line in set(direct):                                        # every line the period numbers read, once
            self.assertEqual(cached.count(line), direct.count(line), line)
        self.assertEqual(sorted(set(cached) - set(direct)), sorted(x for x in cached if "ask-user" in x))     # the rest: the metrics' own

    def test_gathers_on_several_threads_at_once_neither_fail_nor_mix_up_their_answers(self) -> None:
        # the stats cache gathers on its own thread while a request's periods.gather may do the same: what is memoised
        # per message is read, written and pruned under one lock (13 workers once died on "dictionary changed size")
        def state(w: int) -> dict[str, Any]:
            msgs = [{"id": f"w{w}-m{i}", "thread": "ORCH" if i % 3 == 0 else f"T{w}", "state": "answered", "at": stamp(NOW),
                     "answeredAt": stamp(NOW + i), "answer": f"Needs: a thing\nSee https://github.com/o/r/pull/{i} merged",
                     "review": "quality" if i % 5 == 0 else None} for i in range(150)]
            return {"threads": {}, "messages": msgs, "permissions": []}
        states = [state(w) for w in range(6)]
        want = [json.dumps(stats.gather(st, {}, []), sort_keys=True, default=str) for st in states]
        errors, got = [], {}

        def work(w: int) -> None:
            try:
                for _ in range(25):
                    out = stats.gather(states[w], {}, [])
                got[w] = json.dumps(out, sort_keys=True, default=str)
            except Exception as e:                       # the test reports whatever a worker died of
                errors.append(repr(e))
        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)                      # threads switch as often as they can
        try:
            workers = [threading.Thread(target=work, args=(w,)) for w in range(6)]
            for th in workers:
                th.start()
            for th in workers:
                th.join()
        finally:
            sys.setswitchinterval(old)
        self.assertEqual(errors, [])
        self.assertEqual([got[w] for w in range(6)], want)

    def test_what_was_memoised_for_a_message_that_is_gone_is_dropped(self) -> None:
        stats.clear_memos()
        st = {"threads": {}, "messages": [{"id": "m1", "thread": "ORCH", "state": "answered", "at": stamp(NOW), "answeredAt": stamp(NOW),
                                           "answer": "Needs: x"}], "permissions": []}
        stats.gather(st, {}, [])
        self.assertTrue(any(k[1] == "m1" for k in stats._memo))
        stats.gather(dict(st, messages=[]), {}, [])
        self.assertFalse(any(k[1] == "m1" for k in stats._memo))

    def test_a_cleared_threads_messages_in_the_archive_still_count(self) -> None:
        (TMP / "archive").mkdir(exist_ok=True)
        gone = {"id": "old1", "thread": "T1", "state": "failed", "at": stamp(NOW - DAY), "answeredAt": stamp(NOW - DAY + 5)}
        (TMP / "archive" / "T1-20261219.json").write_text(json.dumps({"messages": [gone]}), encoding="utf-8")
        stats.clear_memos()
        self.assertTrue(statscache.stale())              # a new archive file is an input
        facts = statscache.build()
        direct = stats.gather(runs=facts["runs"], decisions=facts["decisions"])
        self.assertIn("failed", [e["why"] for e in direct["events"]])             # the direct reader sees it...
        self.assertEqual(sorted((e["why"], e["thread"]) for e in facts["stats"]["events"]), sorted((e["why"], e["thread"]) for e in direct["events"]))
        self.assertGreater(self.over()["totals"]["decisionsBy"].get("failed", 0), 0)    # ...and so does the page

    def test_a_permission_cards_answer_changes_the_facts(self) -> None:
        card = {"at": stamp(NOW - DAY), "auto": True, "by": "policy", "thread": "T1"}
        with store.lock:
            store.state["permissions"] = [card]
        statscache.build()
        self.assertEqual(self.over()["totals"]["decisionsBy"].get("card", 0), 0)
        with store.lock:
            store.state["permissions"] = [dict(card, auto=False)]           # the user answered it: same count of cards
        self.assertTrue(statscache.stale())
        statscache.build()
        self.assertEqual(self.over()["totals"]["decisionsBy"].get("card", 0), 1)

    def test_before_the_first_build_the_request_gets_progress(self) -> None:
        statscache.reset()
        with mock.patch.object(statscache, "ensure", lambda wait=0.0: None):
            out = statsview.overview({"period": ["7d"]}, now=NOW)
        self.assertTrue(out["building"])
        self.assertEqual(out["steps"], len(statscache.PHASES))

    def test_how_a_decision_was_answered_reaches_the_facts(self) -> None:
        at = stamp(NOW - DAY)
        with store.lock:
            store.state["messages"] = [{"id": "m1", "thread": "T1", "at": at, "via": "typed"}, {"id": "m2", "thread": "T1", "at": at, "via": "click"},
                                       {"id": "m3", "thread": "T1", "at": at}]
        facts = statscache.build()
        self.assertEqual([a["via"] for a in facts["stats"]["answers"]], ["typed", "click"])
        w = statscache.stats.window(facts["stats"], NOW - 7 * DAY, NOW, {})
        self.assertEqual((w["answersClicked"], w["answersTyped"], w["typedShare"]), (1, 1, 0.5))

    def test_the_cached_facts_are_what_the_files_say(self) -> None:
        direct, _ = usage.load()
        self.assertEqual({r: v["spend"] for r, v in direct.items() if "spend" in v},
                         {r: v["spend"] for r, v in self.facts["runs"].items() if "spend" in v})


class Numbers(Base):
    def test_the_period_matches_the_period_numbers(self) -> None:
        out = self.over()
        lo, hi = out["query"]["from"], out["query"]["to"]
        want = periods.period(lo, hi, periods.gather(self.facts["runs"], self.facts["decisions"], self.facts["stats"]["events"]))["total"]
        got = out["totals"]
        for k in ("threads", "finished", "decisions", "decisionsPerThread", "spend", "workSpend", "spendPerFinished", "reviews",
                  "reviewsPassed", "reviewCost", "reviewsNothingShare", "reviewsSignificantShare", "spendPerThread", "runsPerThread",
                  "turnsPerThread"):
            self.assertEqual(got[k], want[k], k)

    def test_clicked_and_typed_answers_are_counted_with_the_typed_share(self) -> None:
        d1, d2 = NOW - 2 * DAY, NOW - DAY
        msgs = [{"id": f"u{i}", "thread": t, "text": "x", "at": stamp(at), "state": "answered", "via": via}
                for i, (t, at, via) in enumerate([("T1", d1 + 10, "click"), ("T1", d1 + 20, "click"), ("T2", d1 + 30, "typed"),
                                                  ("T1", d2 + 10, "typed"), ("T1", d2 + 20, "typed")])]
        msgs.append({"id": "old", "thread": "T1", "text": "x", "at": stamp(d1 + 40), "state": "answered"})   # no mark: not counted
        with store.lock:
            store.state["messages"] = msgs
        statscache.build(force=True)
        out = self.over()
        t = out["totals"]
        self.assertEqual((t["answersClicked"], t["answersTyped"], t["typedShare"]), (2, 3, 0.6))
        # every bucket carries them too, and the buckets add up to the total
        self.assertEqual(sum(x["answersClicked"] for x in out["series"]), 2)
        self.assertEqual(sum(x["answersTyped"] for x in out["series"]), 3)
        self.assertEqual(self.over(f=["x"]).get("totals", t)["answersTyped"], 3)

    def test_no_marked_answers_no_share(self) -> None:
        t = self.over()["totals"]
        self.assertEqual((t["answersClicked"], t["answersTyped"], t["typedShare"]), (0, 0, None))

    def test_dollars_are_the_sum_of_the_runs_own_spend_and_the_engines_calls(self) -> None:
        t = self.over()["totals"]
        self.assertEqual(t["spendByKind"], {"work": 7.0, "review": 0.75, "orchestrator": 3.0, "probe": 0.0, "engine": 0.75})
        self.assertEqual(t["spend"], 11.5)              # not the 100 a run 40 days ago spent; the repeated call counted once
        self.assertEqual(t["workSpend"], 7.5)           # the work runs, and the engine's call on a work thread
        self.assertEqual(t["noCost"], 1)                # the Codex run logged no cost

    def test_a_thread_finishes_once_and_the_days_add_up(self) -> None:
        out = self.over()
        self.assertEqual(out["totals"]["finished"], 2)
        self.assertEqual(sum(s["finished"] for s in out["series"]), 2)
        self.assertEqual(sum(s["spend"] for s in out["series"]), out["totals"]["spend"])
        self.assertEqual(len(out["series"]), 5)
        self.assertTrue(all(s["tip"] and s["label"] for s in out["series"]))

    def test_the_bars_add_up_to_the_card_whichever_day_a_decision_fell_on(self) -> None:
        # T2 only worked on the first day, but the user was asked about it on the second: the decision counts on the
        # second, not on a day T2 worked and not twice
        write(DECISIONS, [json.dumps({"thread": "T2", "decision": "ask-user", "at": stamp(NOW - DAY + 500), "inputs": {"run": "zz"}})], "a")
        statscache.build()
        out = self.over()
        t, bars = out["totals"], out["series"]
        self.assertEqual(sum(s["decisions"] for s in bars), t["decisions"])
        for why, n in t["decisionsBy"].items():
            self.assertEqual(sum((s["decisionsBy"] or {}).get(why, 0) for s in bars), n, why)
        self.assertEqual(sum(s["finished"] for s in bars), t["finished"])
        self.assertEqual(round(sum(s["spend"] for s in bars), 2), t["spend"])
        self.assertEqual(sum(s["reviews"] for s in bars), t["reviews"])
        for k in ("caught", "mustFixNoFix", "nothing", "other"):
            self.assertEqual(sum(s["reviewClasses"][k] for s in bars), t["reviewClasses"][k], k)
        day2 = next(s for s in bars if s["label"] == time.strftime("%d %b", time.localtime(NOW - DAY)))
        self.assertGreaterEqual(day2["decisionsBy"].get("engine", 0), 2)        # T1's ask and T2's, both on that day
        self.assertEqual(t["decisions"], 6)

    def test_a_review_follows_its_own_runs_under_every_filter(self) -> None:
        # both reviews were done by Sonnet reviewers (a review thread of its own each) on work that was built on Opus and Sonnet
        def card_and_chart(**flt: str) -> tuple[int, float, float, float]:
            out = self.over(**flt)
            chart = round(sum(s["spendByKind"]["review"] for s in out["series"]), 2)
            return out["totals"]["reviews"], out["totals"]["reviewCost"], out["totals"]["spendByKind"]["review"], chart
        self.assertEqual(card_and_chart(), (2, 0.75, 0.75, 0.75))
        self.assertEqual(card_and_chart(model=SONNET), (2, 0.75, 0.75, 0.75))     # the reviewers' model, not the reviewed thread's
        self.assertEqual(card_and_chart(model=OPUS), (0, 0.0, 0.0, 0.0))          # no Opus reviewer: no review, no review cost
        self.assertEqual(card_and_chart(kind="review"), (2, 0.75, 0.75, 0.75))
        self.assertEqual(card_and_chart(kind="work"), (0, 0.0, 0.0, 0.0))         # work runs only: the reviews are no work
        self.assertEqual(card_and_chart(engine="codex"), (0, 0.0, 0.0, 0.0))
        self.assertEqual(card_and_chart(repo="nowhere/else"), (0, 0.0, 0.0, 0.0))

    def test_a_review_thread_with_several_results_costs_once(self) -> None:
        write(DECISIONS, [json.dumps({"thread": "T1", "decision": "review-result", "from": "T8", "verdict": "ok", "must_fix": "nothing",
                                      "passed": True, "must_count": 0, "should_count": 0, "failed": False, "at": stamp(NOW - 3600)})], "a")
        statscache.build()
        out = self.over()
        t = out["totals"]
        self.assertEqual(t["reviews"], 3)                                   # T8 answered twice
        self.assertEqual(t["reviewCost"], 0.75)                             # its run (0.5) and T9's (0.25), each once
        self.assertEqual(t["reviewCost"], t["spendByKind"]["review"])
        self.assertEqual(t["reviewCostPerCatch"], 0.75)
        want = periods.period(out["query"]["from"], out["query"]["to"],
                              periods.gather(self.now_facts()["runs"], self.now_facts()["decisions"],
                                             self.now_facts()["stats"]["events"]))["total"]
        self.assertEqual(want["reviewCost"], 0.75)                          # the agents' period numbers count it once too

    def test_probe_spend_is_in_the_bars_as_well_as_the_total(self) -> None:
        write(LEDGER, run_lines("pr", "T_probe", NOW - DAY, kind="probe", spend=2.0), "a")
        statscache.build()
        out = self.over()
        t = out["totals"]
        self.assertEqual(t["spendByKind"]["probe"], 2.0)
        self.assertEqual(t["spend"], 13.5)                                  # 11.5 and the probe
        self.assertEqual(t["workSpend"], 7.5)                               # a probe is no cost of finishing a thread
        for s in out["series"]:                                             # every day: the kinds add up to the day's total
            self.assertEqual(round(sum(s["spendByKind"].values()), 2), s["spend"], s["label"])
        self.assertEqual(round(sum(s["spendByKind"]["probe"] for s in out["series"]), 2), 2.0)
        self.assertEqual(self.over(kind="probe")["totals"]["spend"], 2.0)

    def test_decisions_and_reviews_by_what_they_found(self) -> None:
        t = self.over()["totals"]
        self.assertEqual(t["decisions"], 5)                 # two asks and three "accept as done" (the engine judged T1 twice)
        self.assertEqual(t["decisionsBy"], {"engine": 2, "done": 3})
        self.assertEqual(t["decisionsPerThread"], 1.67)
        self.assertEqual(t["reviewClasses"], {"caught": 1, "mustFixNoFix": 0, "nothing": 1, "other": 0})
        self.assertEqual(t["reviewCostPerCatch"], 0.75)           # both reviews cost 0.75, one caught a defect

    def test_filters_keep_the_runs_and_threads_that_match(self) -> None:
        everything = self.over()["totals"]
        sonnet = self.over(model=SONNET)["totals"]
        self.assertEqual(sonnet["threads"], 1)
        self.assertEqual(sonnet["finished"], 1)             # T2 finished
        self.assertEqual(sonnet["spendByKind"]["work"], 1.0)
        self.assertLess(sonnet["spend"], everything["spend"])
        codex = self.over(engine="codex")["totals"]
        self.assertEqual((codex["threads"], codex["runs"], codex["spend"]), (1, 1, 0.0))
        reviews = self.over(kind="review")["totals"]
        self.assertEqual(reviews["threads"], 0)
        self.assertEqual(reviews["spendByKind"]["review"], 0.75)
        self.assertEqual(self.over(where="cloud")["totals"]["runs"], 0)
        self.assertEqual(self.over(repo="o/board")["totals"]["runs"], everything["runs"])

    def test_options_list_what_a_filter_can_take_with_run_counts(self) -> None:
        opts = self.over(engine="codex")["options"]
        self.assertEqual({o["value"]: o["runs"] for o in opts["engine"]}, {"claude": 6, "codex": 1})      # not narrowed by itself
        self.assertEqual({o["value"] for o in opts["kind"]}, {"work", "review", "orchestrator"})

    def test_the_breakdown_is_per_dimension_of_the_runs_kept(self) -> None:
        rows = self.over(by="model")["breakdown"]
        by = {r["value"]: r for r in rows}
        self.assertEqual(by[OPUS]["spend"], 9.0)
        self.assertEqual(by[OPUS]["workThreads"], 1)
        self.assertEqual(by[SONNET]["runs"], 3)
        self.assertEqual(rows[0]["value"], OPUS)             # the most money first

    def test_threads_moved_to_another_engine_are_counted_in_the_period(self) -> None:
        write(DECISIONS, [json.dumps({"thread": "T1", "decision": "failover", "from": "codex", "to": "claude", "kind": "limit",
                                       "at": stamp(NOW - DAY)})], "a")
        statscache.build()
        t = self.over()["totals"]
        self.assertEqual((t["failovers"], t["failoversBy"]), (1, {"codex>claude": 1}))
        self.assertEqual(self.over(engine="claude")["totals"]["failovers"], 1)
        self.assertEqual(self.over(engine="codex")["totals"]["failovers"], 0)            # T1's runs are Claude's
        self.assertEqual(self.over(kind="review")["totals"]["failovers"], 0)

    def test_the_previous_period_is_there_when_there_was_one(self) -> None:
        self.assertIsNotNone(self.over()["previous"])
        self.assertIsNone(statsview.overview({"period": ["custom"], "from": ["2020-01-01"], "to": ["2020-01-02"]}, now=NOW, facts=statscache.current())["previous"])

    def test_buckets_by_hour_day_and_week(self) -> None:
        lo, hi = NOW - 3 * 3600, NOW + 1
        self.assertEqual(len(statsview.buckets(lo, hi, "hour")), 4)
        self.assertEqual(statsview.buckets(NOW - 6 * DAY, NOW, "day")[-1]["label"], time.strftime("%d %b", time.localtime(NOW)))
        weeks = statsview.buckets(NOW - 100 * DAY, NOW, "week")
        self.assertEqual(time.localtime(weeks[0]["lo"]).tm_wday, 0)          # a week starts on Monday
        self.assertTrue(statsview.query({"period": ["custom"], "from": ["2026-01-01"], "to": ["2026-12-01"]}, NOW)["bucket"] == "week")

    def test_a_bad_period_is_refused(self) -> None:
        for q in ({"period": ["custom"], "from": ["2026-12-08"], "to": ["2026-12-01"]}, {"period": ["custom"], "from": ["x"], "to": ["y"]},
                  {"period": ["custom"]}, {"period": ["custom"], "from": ["2000-01-01"], "to": ["2026-12-01"]}):
            with self.assertRaises(ValueError, msg=q):
                statsview.query(q, NOW)
        self.assertEqual(statsview.handle("/api/stats/overview", {"period": ["custom"]})[0], 400)
        self.assertEqual(statsview.query({"period": ["nonsense"]}, NOW)["period"], "7d")


class Baselines(Base):
    def setUp(self) -> None:
        super().setUp()
        d = TMP / "baselines"
        d.mkdir(exist_ok=True)
        (d / "by-hand.json").write_text(json.dumps({
            "name": "by hand <b>", "recorded": "2026-12-13", "window": {"overnight": ["2026-12-12T18:00Z", "2026-12-13T05:30Z"]},
            "spend_usd": {"overnight": {"total": 100}}, "reviews_overnight": {"total": 10, "cost_usd": 5, "outcome": {"no_findings": 8}}}),
            encoding="utf-8")
        self.assertTrue(statscache.stale())              # a new baseline file is an input
        statscache.build()

    def test_a_baseline_by_hand_gives_the_numbers_it_has_and_says_so(self) -> None:
        out = self.over(baseline="by-hand")
        b = out["baseline"]
        self.assertTrue(b["byHand"])
        self.assertIn("by hand", b["note"])
        self.assertEqual({r["metric"] for r in b["rows"]}, {"spendPerDay", "reviewCostPerDay", "reviewsNothingShare"})
        spend = next(r for r in b["rows"] if r["metric"] == "spendPerDay")
        self.assertEqual(spend["verdict"], "better")                      # 11.5 over 5 days is far below 100 over 0.48 days
        self.assertFalse(b["filtered"])
        self.assertTrue(self.over(baseline="by-hand", engine="claude")["baseline"]["filtered"])

    def test_a_baseline_that_is_not_there_is_said_not_failed(self) -> None:
        out = self.over(baseline="nope")
        self.assertIsNone(out["baseline"])
        self.assertEqual(out["baselineMissing"], "nope")

    def test_a_recorded_baseline_has_the_period_numbers_to_compare(self) -> None:
        lo, hi = NOW - 4 * DAY, NOW
        got = periods.record("mine", lo, hi, data=periods.gather(self.facts["runs"], self.facts["decisions"], self.facts["stats"]["events"]))
        statscache.build()
        out = self.over(baseline=got["id"])
        rows = {r["metric"]: r for r in out["baseline"]["rows"]}
        self.assertIn("finishedPerDay", rows)
        self.assertIn("spendPerFinished", rows)
        self.assertFalse(out["baseline"]["byHand"])

    def test_the_real_baseline_name_is_escaped_by_the_page_not_here(self) -> None:
        self.assertEqual(self.over(baseline="by-hand")["baseline"]["name"], "by hand <b>")


class Http(Base):
    """GET /api/stats/overview through the board's own HTTP handler: the page's session is needed, the answer is JSON."""
    srv: ThreadingHTTPServer
    port: int

    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path: str, cookie: bool = True) -> tuple[int, dict[str, Any]]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            h["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        c.request("GET", path, headers=h)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, json.loads(body or b"{}")

    def test_the_route_needs_the_page_session(self) -> None:
        self.assertEqual(self.get("/api/stats/overview", cookie=False)[0], 401)

    def test_the_route_answers_the_overview_from_the_cache(self) -> None:
        code, body = self.get("/api/stats/overview?period=7d&engine=claude&kind=work&baseline=nope")
        self.assertEqual(code, 200, body)
        self.assertFalse(body["building"])
        self.assertEqual(body["query"]["filters"], {"engine": ["claude"], "kind": ["work"]})
        self.assertEqual(body["baselineMissing"], "nope")
        self.assertEqual(len(body["series"]), len(statsview.buckets(body["query"]["from"], body["query"]["to"], body["query"]["bucket"])))
        self.assertIn("totals", body)

    def test_the_overview_carries_the_cleanup_total(self) -> None:
        from board import cleanup
        saved = cleanup.LOG
        cleanup.LOG = TMP / "cleanup-total.jsonl"
        try:
            cleanup.LOG.write_text(json.dumps({"at": "2026-12-14T01:00:00Z", "folders": 7, "bytes": 2048, "boards": 1}) + "\n",
                                   encoding="utf-8")
            code, body = self.get("/api/stats/overview?period=7d")
        finally:
            cleanup.LOG = saved
        self.assertEqual(code, 200, body)
        self.assertEqual({k: body["cleanup"][k] for k in ("rounds", "folders", "boards", "freed")},
                         {"rounds": 1, "folders": 7, "boards": 1, "freed": "2.0 KB"})

    def test_a_bad_period_is_a_400_with_its_reason(self) -> None:
        code, body = self.get("/api/stats/overview?period=custom&from=2026-12-08&to=2026-12-01")
        self.assertEqual(code, 400)
        self.assertIn("ends before it starts", body["error"])


class Route(Base):
    def test_the_route_answers_from_the_cache(self) -> None:
        code, body = statsview.handle("/api/stats/overview", {"period": ["7d"], "engine": ["claude"]})
        self.assertEqual(code, 200)
        self.assertFalse(body["building"])
        self.assertEqual(body["query"]["filters"], {"engine": ["claude"]})
        self.assertEqual(statsview.handle("/api/stats/nothing", {})[0], 404)

    def test_no_text_a_run_said_reaches_the_page(self) -> None:
        text = json.dumps(self.over())
        for word in ("answer", "prompt", "cwd", "/x"):
            self.assertNotIn(f'"{word}"', text)


if __name__ == "__main__":
    unittest.main()

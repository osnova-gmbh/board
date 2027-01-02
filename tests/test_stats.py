"""The stats page's metrics (board/stats.py), the tokens a run used (board/usage.py) and the triage size on a thread.
No agent runs. Run:  python -I tests\\test_stats.py
"""
import http.client
import threading
from http.server import ThreadingHTTPServer
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-stats-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, payload, stats, store, threads, usage, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

DAY = 86400
NOW = time.mktime((2026, 12, 11, 12, 0, 0, 0, 0, -1))


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def run(rid, tid, at, kind="work", engine="claude", tokens=None, cum=False, dur=600, **kw):
    r = {"run": rid, "thread": tid, "at": at, "end": at + dur, "kind": kind, "engine": engine, "model": "m",
         "effort": "default", "repo": "o/board", "where": "local"}
    if tokens is not None:
        r.update(tokens=tokens, cum=cum)
    r.update(kw)
    return r


class StatsCache(unittest.TestCase):
    def test_published_change_invalidates_cached_stats(self):
        state = {"threads": {"T1": {"id": "T1"}}, "messages": [], "permissions": []}
        with (mock.patch.object(store, "state", state), mock.patch.object(payload, "feed", payload.Feed()),
              mock.patch.object(web, "_STATS_CACHE", {}), mock.patch.object(stats, "report", wraps=stats.report) as report,
              ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server):
            worker = threading.Thread(target=server.serve_forever, args=(0.01,))
            worker.start()

            def get():
                conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                try:
                    conn.request("GET", "/api/stats", headers={"Host": f"127.0.0.1:{config.PORT}",
                                                              "Cookie": f"{web.COOKIE}={config.SESSION}"})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    return json.loads(response.read())["metrics"]["now"]["decisions"]
                finally:
                    conn.close()

            try:
                payload.feed.subscribe(store.state)
                seq = payload.feed.seq
                before = get()
                self.assertEqual(get(), before)
                self.assertEqual(report.call_count, 1)
                with store.lock:
                    state["permissions"].append({"id": "P1", "thread": "T1", "at": stamp(time.time()-60), "state": "waiting"})
                    payload.feed.publish(store.state)
                self.assertGreater(payload.feed.seq, seq)
                self.assertEqual(get(), before + 1)
                self.assertEqual(report.call_count, 2)
            finally:
                server.shutdown()
                worker.join()


class Tokens(unittest.TestCase):
    def test_claude_running_total_and_codex_turns(self):
        tc = usage.TokenCount()
        tc.see({"type": "result", "modelUsage": {"a": {"inputTokens": 10, "cacheCreationInputTokens": 100,
                                                       "cacheReadInputTokens": 99999, "outputTokens": 5}}})
        self.assertEqual(tc.fields(), {"tokens": 115, "cum": True})
        cx = usage.TokenCount()
        cx.see({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50}})
        cx.see({"type": "turn.completed", "usage": {"input_tokens": 300, "cached_input_tokens": 0, "output_tokens": 0}})
        self.assertEqual(cx.fields(), {"tokens": 550, "cum": False, "use": {"": {"in": 500, "cw": 0, "out": 50, "cr": 800, "usd": None}}})
        self.assertEqual(usage.TokenCount().fields(), {})

    def test_a_runs_own_share_of_claudes_running_total(self):
        rs = {"a": run("a", "T1", NOW - 3000, tokens=100, cum=True), "b": run("b", "T1", NOW - 2000, tokens=160, cum=True),
              "c": run("c", "T1", NOW - 1000, tokens=40, cum=True),       # a new conversation (clean history)
              "d": run("d", "T2", NOW - 500, engine="codex", tokens=70)}
        own = {r["run"]: r["own"] for r in stats.gather({"threads": {}, "messages": []}, rs, [])["runs"]}
        self.assertEqual(own, {"a": 100, "b": 60, "c": 40, "d": 70})

    def test_backfill_and_a_later_fill_take_tokens_from_the_logs(self):
        logs = TMP / "logs-tokens"
        logs.mkdir()
        (logs / "T1-aaaa1111.jsonl").write_text(json.dumps({"type": "system", "subtype": "init", "model": "x"}) + "\n" + json.dumps(
            {"type": "result", "modelUsage": {"x": {"inputTokens": 1, "outputTokens": 2}}}) + "\n", encoding="utf-8")
        rows = usage.backfill({"threads": {}, "messages": []}, logs=logs, archive=TMP / "none")
        self.assertEqual((rows[0]["tokens"], rows[0]["cum"]), (3, True))
        usage.LEDGER = TMP / "usage-fill.jsonl"
        usage.LEDGER.write_text(json.dumps(dict(rows[0], tokens=None, cum=None)) + "\n" + json.dumps({"ev": "backfill"}) + "\n",
                                encoding="utf-8")
        usage._tokens_filled = False
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
            usage.ensure_backfill()
        self.assertEqual(usage.load()[0]["aaaa1111"]["tokens"], 3)
        self.assertEqual(usage.LEDGER.read_text(encoding="utf-8").count("tokens-filled"), 1)


class Spend(unittest.TestCase):
    """What a run cost at API list prices: the sum of model_usage_since_last_result, else the LAST cumulative
    modelUsage (its running total; adding those up counted the same work again and again)."""

    def test_the_since_last_result_shares_are_added_up(self):
        tc = usage.TokenCount()
        tc.see({"type": "result", "modelUsage": {"claude-opus-5-5": {"costUSD": 1.0}},
                "model_usage_since_last_result": {"claude-opus-5-5": {"costUSD": 1.0}}})
        tc.see({"type": "result", "num_turns": 4, "modelUsage": {"claude-opus-5-5": {"costUSD": 9.0}, "claude-haiku": {"costUSD": 0.5}},
                "model_usage_since_last_result": {"claude-opus-5-5": {"costUSD": 0.25}, "claude-haiku": {"costUSD": 0.5}}})
        self.assertEqual(tc.fields()["spend"], 1.75)
        self.assertEqual(tc.fields()["spendBy"], {"claude-opus-5-5": 1.25, "claude-haiku": 0.5})
        self.assertEqual(tc.fields()["agentTurns"], 4)

    def test_without_it_only_the_last_running_total_counts(self):
        tc = usage.TokenCount()
        for c in (1.0, 3.0, 4.5):
            tc.see({"type": "result", "modelUsage": {"claude-opus-5-5": {"costUSD": c}}})
        self.assertEqual(tc.fields()["spend"], 4.5)

    def test_list_prices_when_a_line_has_no_cost(self):
        u = {"inputTokens": 1_000_000, "outputTokens": 1_000_000, "cacheReadInputTokens": 1_000_000,
             "cacheCreationInputTokens": 1_000_000, "cacheCreationEphemeral1hInputTokens": 1_000_000}
        self.assertAlmostEqual(usage.usage_usd("claude-opus-5-5", u), 4 + 20 + 0.2 + 8)
        self.assertAlmostEqual(usage.usage_usd("claude-sonnet-5-5", dict(u, cacheCreationEphemeral1hInputTokens=0)),
                               2 + 10 + 0.1 + 2.5)
        self.assertIsNone(usage.usage_usd("gpt-x", u))

    def test_older_runs_get_their_spend_once(self):
        logs = TMP / "logs-spend"
        logs.mkdir()
        (logs / "T1-bbbb2222.jsonl").write_text(json.dumps(
            {"type": "result", "modelUsage": {"x": {"costUSD": 2.0}}, "model_usage_since_last_result": {"x": {"costUSD": 0.5}}})
            + "\n", encoding="utf-8")
        usage.LEDGER = TMP / "usage-spend.jsonl"
        lines = [dict(run("bbbb2222", "T1", NOW), ev="start"), {"ev": "backfill"}, {"ev": "tokens-filled"}]
        usage.LEDGER.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
        usage._tokens_filled, usage._spend_filled = False, False
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
            usage.ensure_backfill()
        self.assertEqual(usage.load()[0]["bbbb2222"]["spend"], 0.5)
        self.assertEqual(usage.LEDGER.read_text(encoding="utf-8").count("spend-filled"), 1)


class Metrics(unittest.TestCase):
    def data(self):
        runs = {
            # this week: T1 (two runs), T2 (one run, codex), a review thread and the orchestrator
            "a": run("a", "T1", NOW - 1 * DAY, tokens=1000, cum=True),
            "b": run("b", "T1", NOW - 1 * DAY + 3600, tokens=1500, cum=True),
            "c": run("c", "T2", NOW - 2 * DAY, engine="codex", tokens=300),
            "r": run("r", "T9", NOW - 2 * DAY, kind="review"),
            "o": run("o", "ORCH", NOW - 2 * DAY, kind="orchestrator"),
            # the week before: one thread only
            "z": run("z", "T0", NOW - 10 * DAY),
        }
        state = {
            "threads": {"T1": {"size": "large"}, "T2": {}, "T9": {"kind": "review"}, "T0": {"size": "small"}},
            "messages": [
                {"id": "1", "thread": "T2", "text": "fix a typo", "state": "answered", "answeredAt": stamp(NOW - 2 * DAY),
                 "answer": "opened https://github.com/o/board/pull/7\nDONE: x"},
                {"id": "2", "thread": "T2", "text": "merge", "state": "answered", "answeredAt": stamp(NOW - DAY),
                 "answer": "merged https://github.com/o/board/pull/7"},
                {"id": "3", "thread": "T9", "text": "review", "review": "quality", "state": "answered",
                 "answeredAt": stamp(NOW - 2 * DAY), "answer": "VERDICT: concerns\nMUST FIX: the token leak\nDONE: x"},
                {"id": "4", "thread": "T9", "text": "review", "review": "security", "state": "answered",
                 "answeredAt": stamp(NOW - 2 * DAY), "answer": "VERDICT: ok\nMUST FIX: nothing\nDONE: x"},
                {"id": "5", "thread": "ORCH", "text": "hi", "state": "answered", "answeredAt": stamp(NOW - DAY),
                 "answer": "DONE: x\nLEFT: y\nNEEDS YOU: approve the deploy"},
                {"id": "6", "thread": "ORCH", "text": "hi", "state": "answered", "answeredAt": stamp(NOW - DAY),
                 "answer": "DONE: x\nLEFT: nothing\nNEEDS YOU: nothing"},
                {"id": "7", "thread": "T1", "text": "go", "state": "failed", "answeredAt": stamp(NOW - DAY)},
                {"id": "8", "thread": "T1", "text": "go", "state": "failed", "limit": "soon", "answeredAt": stamp(NOW - DAY)},
            ],
            "permissions": [{"thread": "T1", "at": stamp(NOW - DAY), "auto": False, "state": "allowed"},
                            {"thread": "T1", "at": stamp(NOW - DAY), "auto": True, "by": "policy"},
                            {"thread": "T2", "at": stamp(NOW - DAY), "auto": True, "by": "no answer"}],
        }
        decisions = [{"thread": "T1", "decision": "ask-user", "at": stamp(NOW - DAY)},
                     {"thread": "T1", "decision": "continue", "at": stamp(NOW - DAY)},
                     {"thread": "T2", "decision": "complete", "at": stamp(NOW - DAY)},
                     {"thread": "T0", "decision": "ask-user", "at": stamp(NOW - 9 * DAY)}]
        return stats.gather(state, runs, decisions)

    def test_the_week_now(self):
        n = stats.report("week", data=self.data(), now=NOW)["now"]
        self.assertEqual((n["threads"], n["threadsPerDay"]), (2, 0.29))
        self.assertEqual(n["turnsPerThread"], 1.5)
        self.assertEqual(n["tokensPerThread"], 900)              # (1000 + 500 + 300) / 2
        self.assertEqual(n["complexity"], 2.0)                   # large 3, "fix a typo" estimated small 1
        self.assertEqual(n["complexityEstimated"], 1)
        # the ask and both owner-visible cards count; completions, parks, failures and the
        # orchestrator's handling are automated and not counted
        self.assertEqual(n["decisionsBy"], {"owner": 1, "escalation": 2})
        self.assertEqual(n["automatedBy"], {"done": 1, "engine": 0, "orchestrator": 1, "failed": 1, "card": 0})
        self.assertEqual((n["decisions"], n["escalationsToOwner"], n["automatedEvents"]), (3, 3, 3))
        self.assertEqual(n["decisionsPerThread"], 1.5)
        self.assertEqual(n["decisionsPerWorkHour"], round(3 / (5 * 600 / 3600), 2))
        self.assertEqual((n["prsOpened"], n["prsMerged"]), (1, 1))
        self.assertEqual((n["reviews"], n["reviewsBy"], n["reviewsMustFix"]), (2, {"quality": 1, "security": 1}, 1))

    def test_trend_and_series(self):
        rep = stats.report("week", data=self.data(), now=NOW)
        self.assertEqual((rep["before"]["threads"], rep["before"]["decisions"]), (1, 1))
        self.assertEqual(len(rep["series"]["labels"]), 7)
        self.assertEqual(rep["series"]["threadsPerDay"][-1], rep["now"]["threadsPerDay"])
        self.assertEqual(len(stats.report("day", data=self.data(), now=NOW)["series"]["threadsPerDay"]), 24)

    def test_filters_follow_the_runs(self):
        n = stats.report("week", {"engine": ["codex"]}, data=self.data(), now=NOW)["now"]
        self.assertEqual(n["threads"], 1)                         # T2 only
        self.assertEqual(n["decisionsBy"], {"owner": 0, "escalation": 1})
        self.assertEqual((n["prsOpened"], n["reviews"]), (1, 0))

    def test_size_estimates(self):
        self.assertEqual(stats.estimate_size("rename the button"), "small")
        self.assertEqual(stats.estimate_size("x" * 1500), "medium")
        self.assertEqual(stats.estimate_size("read CONTEXT.md, then do only Task 3 of TASKS.md"), "large")

    def test_no_text_reaches_the_page(self):
        self.assertNotIn("token leak", json.dumps(stats.report("week", data=self.data(), now=NOW)))


class WhatReachedTheUser(unittest.TestCase):
    """13 Dec, checked against the live data: reviews were counted twice, parks on CI or other threads and repeats
    counted as the user's decisions, orchestrator questions its row dropped at once counted as asked, and pull requests
    named only as "PR #12" or said "not merged" were missed or counted as merged."""

    def n(self, msgs=(), decisions=(), runs=None, threads=None):
        runs = runs or {"a": run("a", "T1", NOW - DAY, repo="o/board"), "b": run("b", "T2", NOW - DAY, repo="o/board")}
        state = {"threads": threads or {"T1": {}, "T2": {}}, "messages": list(msgs), "permissions": []}
        return stats.report("week", data=stats.gather(state, runs, list(decisions)), now=NOW)["now"]

    def test_a_review_counts_once(self):
        at = stamp(NOW - DAY)
        ans = "VERDICT: concerns\nMUST FIX: the leak\nDONE: x"
        n = self.n([{"id": "1", "thread": "T1", "text": "Independent security review (02:05)", "review": "security",
                     "reviewThread": "T9", "state": "answered", "answeredAt": at, "answer": "T9 (security review) reported:\n" + ans},
                    {"id": "2", "thread": "T9", "text": "Independent security review of T1", "review": "security",
                     "state": "answered", "answeredAt": at, "answer": ans},
                    # an older review that ran in the reviewed thread itself, with no review thread of its own
                    {"id": "3", "thread": "T2", "text": "Independent quality review", "review": "quality",
                     "state": "answered", "answeredAt": at, "answer": "MUST FIX: nothing"}])
        self.assertEqual((n["reviews"], n["reviewsBy"], n["reviewsMustFix"]), (2, {"security": 1, "quality": 1}, 1))

    def test_a_park_on_something_outside_the_user_needs_nobody(self):
        at = stamp(NOW - DAY)
        n = self.n(decisions=[{"thread": "T1", "decision": "park", "park_on": "outside", "at": at},
                              {"thread": "T1", "decision": "park", "park_on": "report", "at": at},
                              {"thread": "T2", "decision": "park", "park_on": "you", "at": at},
                              {"thread": "T2", "decision": "park", "at": stamp(NOW - DAY + 60)}])     # older: no ground kept
        self.assertEqual(n["automatedBy"]["engine"], 2)
        self.assertEqual(n["decisions"], 0)

    def test_the_same_decision_on_the_same_run_is_told_once(self):
        d = lambda run_id, k="ask-user", s=0: {"thread": "T1", "decision": k, "at": stamp(NOW - DAY + s),
                                               "inputs": {"run": run_id}}
        n = self.n(decisions=[d("m1"), d("m1", s=60), d("m2", s=120), d("m2", "complete", s=180), d("m2", "complete", s=240)])
        self.assertEqual((n["decisionsBy"]["escalation"], n["automatedBy"]["done"]), (2, 1))

    def test_an_orchestrator_question_its_row_dropped_as_a_repeat_never_reached_the_user(self):
        at = NOW - DAY
        ask = {"thread": "ORCH", "text": "x", "state": "answered", "answer": "DONE: x\nNEEDS YOU: accept T1"}
        n = self.n([dict(ask, id="1", answeredAt=stamp(at)), dict(ask, id="2", answeredAt=stamp(at + 3600))],
                   [{"thread": "ORCH", "decision": "not-repeated", "threads": ["T1"], "at": stamp(at)}],
                   runs={"a": run("a", "T1", at), "o": run("o", "ORCH", at, kind="orchestrator")})
        self.assertEqual(n["automatedBy"]["orchestrator"], 1)
        self.assertEqual(n["decisions"], 0)

    def test_pull_requests_named_by_number_and_not_merged(self):
        self.assertEqual(sorted(stats.pr_mentions(
            "Opened PR #12 and https://github.com/x/y/pull/3. PR #62 is already merged. PR #59 is closed.\n"
            "The draft pull request #13 is open, and I haven't merged it. #14 alone is no pull request.\n"
            "PR #15 is not merged. Pull request #16: `merged: false`. All experiment PRs (PR #17) are drafts, none was merged.",
            "o/board")),
            [("o/board#12", False), ("o/board#13", False), ("o/board#15", False), ("o/board#16", False),
             ("o/board#17", False), ("o/board#59", False), ("o/board#62", True), ("x/y#3", False)])
        self.assertEqual(stats.pr_mentions("PR #12 merged", ""), [])        # no repository known: not guessed
        at = stamp(NOW - DAY)
        n = self.n([{"id": "1", "thread": "T1", "text": "x", "state": "answered", "answeredAt": at,
                     "answer": "PR #40 is merged (merge commit abc). PR #41 is open, not merged yet."}])
        self.assertEqual((n["prsOpened"], n["prsMerged"]), (2, 1))


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import brief_fill


class TriageSize(unittest.TestCase):
    class Req(web.H):
        def __init__(self, body):
            raw = json.dumps(body).encode()
            self.path, self.rfile = "/api/threads/new", io.BytesIO(raw)
            self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                            "Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
            self.out = None

        def _json(self, code, obj):
            self.out = (code, obj)

    def setUp(self):
        store.state.clear()
        store.state.update(threads={}, messages=[], permissions=[])

    def test_the_orchestrators_size_is_kept_on_the_thread(self):
        with mock.patch.object(threads.runs, "start_run"), mock.patch.object(store, "save_and_push"):
            r = self.Req(brief_fill.fill({"first_message": "do it", "cwd": str(TMP), "size": "Medium"}))
            r.do_POST()
            self.assertEqual(r.out[0], 200)
            self.assertEqual(store.state["threads"][r.out[1]["thread"]]["size"], "medium")
            bad = self.Req(brief_fill.fill({"first_message": "do it", "cwd": str(TMP), "size": "huge"}))
            bad.do_POST()
            self.assertEqual(bad.out[0], 400)
            # a brief always gives its size: one without is refused, naming the field, and nothing is made
            none = self.Req({k: v for k, v in brief_fill.fill({"first_message": "do it", "cwd": str(TMP)}).items()
                             if k != "size"})
            none.do_POST()
            self.assertEqual(none.out[0], 400)
            self.assertIn("size is required", none.out[1]["error"])
            self.assertEqual(len(store.state["threads"]), 1)

    def test_every_new_work_thread_has_a_size_recorded_or_estimated(self):
        # 13 Dec: 102 of the 135 work threads of the week had no size at all; the stats guessed it on every read
        with mock.patch.object(threads.runs, "start_run"), mock.patch.object(store, "save_and_push"):
            sized = self.Req(brief_fill.fill({"first_message": "do it", "cwd": str(TMP), "size": "large"}))
            sized.do_POST()
            t = store.state["threads"][sized.out[1]["thread"]]
            self.assertEqual((t["size"], "sizeEstimate" in t), ("large", False))
            self.assertNotIn("sizeEstimate", sized.out[1])
            # a thread made without a triage size (the page's form, other routes) gets an estimate; the review gate
            # still sees no size
            tid = threads.new_thread("p", "q", str(TMP), "## Task 1\nbuild the parser")
            t = store.state["threads"][tid]
            self.assertEqual((t.get("size"), t["sizeEstimate"]), (None, "large"))
            # any other route: a thread made from selected text; reviews and probes are no work threads
            tid = threads.new_thread("x", "y", str(TMP), "rename the button")
            self.assertEqual(store.state["threads"][tid]["sizeEstimate"], "small")
            rv = threads.new_thread("r", "y", str(TMP), "review it", kind="review")
            self.assertNotIn("sizeEstimate", store.state["threads"][rv])

    def test_the_stats_count_a_recorded_estimate_as_estimated(self):
        state = {"threads": {"T1": {"sizeEstimate": "large"}, "T2": {"size": "small"}},
                 "messages": [{"id": "1", "thread": "T1", "text": "short", "state": "queued"}], "permissions": []}
        runs = {"a": run("a", "T1", NOW - DAY), "b": run("b", "T2", NOW - DAY)}
        n = stats.report("week", data=stats.gather(state, runs, []), now=NOW)["now"]
        self.assertEqual((n["complexity"], n["complexityEstimated"]), (2.0, 1))     # large 3 (estimated), small 1

    def test_the_prompt_asks_for_it(self):
        text = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        self.assertIn('"size": "<small, medium, large or hierarchical', text)


if __name__ == "__main__":
    unittest.main()


class DecisionsReachingTheOwner(unittest.TestCase):
    """"Decisions reaching you" is the owner's own burden: what they did plus what still waits for them. Hundreds of
    autonomous completions and engine parks with nobody at the keyboard are zero."""

    def n(self, msgs=(), decisions=(), perms=()):
        runs = {"a": run("a", "T1", NOW - DAY, repo="o/board")}
        state = {"threads": {"T1": {}}, "messages": list(msgs), "permissions": list(perms)}
        return stats.report("week", data=stats.gather(state, runs, list(decisions)), now=NOW)["now"]

    def test_autonomous_completions_and_parks_with_no_owner_action_are_zero(self):
        decisions = [{"thread": f"T{i}", "decision": "complete", "at": stamp(NOW - DAY + i)} for i in range(100)]
        decisions += [{"thread": f"P{i}", "decision": "park", "park_on": "you", "at": stamp(NOW - DAY + i)} for i in range(20)]
        decisions += [{"thread": f"Q{i}", "decision": "pause", "at": stamp(NOW - DAY + i)} for i in range(5)]
        n = self.n(decisions=decisions)
        self.assertEqual((n["decisions"], n["observedOwnerActions"], n["escalationsToOwner"]), (0, 0, 0))
        self.assertEqual((n["automatedEvents"], n["automatedBy"]["done"], n["automatedBy"]["engine"]), (125, 100, 25))
        self.assertEqual(n["decisionsPerDay"], 0.0)

    def test_real_asks_and_owner_clicks_count_once(self):
        at = NOW - DAY
        msgs = [{"id": "1", "thread": "T1", "text": "ok", "principal": "user", "via": "button", "at": stamp(at + 600)},
                {"id": "2", "thread": "T1", "text": "do it", "principal": "user", "via": "typed", "at": stamp(at + 900)},
                {"id": "3", "thread": "ORCH", "text": "hi", "principal": "user", "via": "typed", "at": stamp(at + 900)}]
        asks = [{"thread": "T1", "decision": "ask-user", "at": stamp(at), "inputs": {"run": "r1"}},     # answered by the click
                {"thread": "T1", "decision": "ask-user", "at": stamp(at + 2000), "inputs": {"run": "r2"}}]   # still waiting
        n = self.n(msgs, [*asks, {"thread": "T1", "decision": "complete", "at": stamp(at + 3000)}])
        self.assertEqual(n["ownerActions"], 2)                  # the click and the typed answer; not the orchestrator chat
        self.assertEqual((n["escalationsToOwner"], n["openEscalations"]), (2, 1))
        self.assertEqual(n["decisions"], 3)                     # 2 actions + 1 open escalation; the answered ask is not twice
        self.assertEqual(n["automatedEvents"], 1)

    def test_permission_cards(self):
        at = NOW - DAY
        perms = [{"thread": "T1", "at": stamp(at), "auto": False, "state": "allowed", "decidedAt": stamp(at + 30)},
                 {"thread": "T1", "at": stamp(at), "auto": False, "state": "waiting"},
                 {"thread": "T1", "at": stamp(at), "auto": True, "by": "policy"}]
        n = self.n(perms=perms)
        self.assertEqual((n["ownerActions"], n["openEscalations"], n["escalationsToOwner"], n["decisions"]), (1, 1, 2, 2))

    def test_every_item_super_puts_in_front_of_the_owner_counts(self):
        """A question the supervisor raised is a decision that reached the owner, even one they should never have
        seen: board-level escalations count, a routine orchestrator report Super only counted does not."""
        at = NOW - DAY
        decisions = [{"thread": "T1", "decision": "super-escalation", "source": "super", "at": stamp(at)},
                     {"thread": "BOARD", "decision": "super-inbox", "source": "O1", "escalated": True, "at": stamp(at + 60)},
                     {"thread": "BOARD", "decision": "super-inbox", "source": "O1", "escalated": False, "at": stamp(at + 90)},
                     {"thread": "BOARD", "decision": "super-chat", "source": "user", "at": stamp(at + 120)}]
        n = self.n(decisions=decisions)
        self.assertEqual((n["escalationsToOwner"], n["openEscalations"], n["decisions"]), (2, 2, 2))
        self.assertGreater(n["decisionsPerHour"], 0)
        msgs = [{"id": "1", "thread": "T1", "text": "allow", "principal": "user", "via": "button", "at": stamp(at + 600)}]
        n = self.n(msgs, decisions)
        self.assertEqual((n["ownerActions"], n["openEscalations"], n["decisions"]), (1, 1, 2))    # answered once, not twice


class FormulaAudit(unittest.TestCase):
    """Regressions found by the formula audit (docs/stats-formula-audit.md)."""

    def n(self, decisions=(), runs=None, state=None):
        runs = runs or {"a": run("a", "T1", NOW - DAY), "b": run("b", "T2", NOW - DAY)}
        state = state or {"threads": {"T1": {}, "T2": {}}, "messages": [], "permissions": []}
        return stats.report("week", data=stats.gather(state, runs, list(decisions)), now=NOW)["now"]

    def test_super_questions_contribute_to_total_burden(self):
        runs = {"a": run("a", "T1", NOW - DAY), "o": run("o", "ORCH", NOW - DAY, kind="orchestrator")}
        n = self.n([{"thread": "T1", "decision": "ask-user", "at": stamp(NOW - DAY)},
                    {"thread": "ORCH", "decision": "ask-user", "at": stamp(NOW - DAY)}], runs=runs)
        self.assertEqual((n["decisions"], n["decisionsPerThread"], n["decisionsPerActiveThread"]), (2, 2.0, 2.0))

        self.assertEqual(n["decisionsBySource"]["super"],
                         {"count": 1, "perHour": 0.006, "perDay": 0.14, "perThread": 1.0})
        self.assertEqual(n["decisionsBySource"]["thread"]["count"], 1)

    def test_a_merged_thread_is_not_scored_again_by_its_completion(self):
        state = {"threads": {"T1": {"size": "large"}}, "messages": [], "permissions": []}
        data = stats.gather(state, {"a": run("a", "T1", NOW - DAY)},
                            [{"thread": "T1", "decision": "complete", "at": stamp(NOW - DAY)},
                             {"thread": "T1", "decision": "cloud-merge", "repo": "o/r", "pr": 1, "at": stamp(NOW - 3 * 3600)}])
        self.assertEqual(stats.report("week", data=data, now=NOW)["now"]["swarmPoints"], 3)
        earlier = [{"thread": "T1", "decision": "complete", "at": stamp(NOW - 2 * DAY)},
                   {"thread": "T1", "decision": "cloud-merge", "repo": "o/r", "pr": 1, "at": stamp(NOW - 3 * 3600)}]
        data = stats.gather(state, {"a": run("a", "T1", NOW - DAY)}, earlier)
        self.assertEqual(stats.window(data, NOW - 3 * DAY, NOW - DAY, {})["swarmPoints"], 0)     # the completion alone, merged later

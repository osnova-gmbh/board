"""Token counts and spend (board/usage.py TokenCount, board/tokenstats.py, the runners' board.usage lines): a run's own
share by model, never a running total; Claude, Codex, Pi and cloud runs; the short helper calls; the stats page's table
for the last day and week. Logs are written by the test, no agent runs. Run:  python -I tests\\test_token_counts.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-token-counts-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, continuity, pricing, runs, store, tokenstats, usage
assert config.DATA == TMP, "tests must never touch the real data folder"

OPUS = "claude-opus-5-5"
NOW = 1_800_000_000.0


def mu(i, cw, o, cr, usd=None, model=OPUS):
    """One model's usage block, as Claude prints it."""
    return {model: {"inputTokens": i, "cacheCreationInputTokens": cw, "outputTokens": o, "cacheReadInputTokens": cr,
                    **({"costUSD": usd} if usd is not None else {})}}


def result(total, since=None, turns=1):
    ev = {"type": "result", "num_turns": turns, "modelUsage": total}
    if since is not None:
        ev["model_usage_since_last_result"] = since
    return ev


def count(*events, fresh=False):
    tc = usage.TokenCount(fresh=fresh)
    for e in events:
        tc.see(e)
    return tc.fields()


class ClaudeShare(unittest.TestCase):
    def test_a_run_adds_up_its_own_shares_by_category(self):
        got = count(result(mu(9, 900, 90, 9000, 5.0), mu(2, 100, 20, 1000, 0.5)),
                    result(mu(12, 1000, 130, 9500, 5.4), mu(3, 100, 40, 500, 0.4)))
        self.assertEqual(got["use"], {OPUS: {"in": 5, "cw": 200, "out": 60, "cr": 1500, "usd": 0.9}})
        self.assertEqual((got["tokens"], got["cum"], got["spend"]), (265, False, 0.9))

    def test_overlapping_processes_do_not_change_the_runs_own_share(self):
        """Two processes resumed one session at the same moment: each starts from the same saved total and the later
        one's total is lower than the earlier one's. The step between the totals is negative; the own share is not."""
        a = count(result(mu(10, 1000, 100, 5000, 21.39), mu(1, 500, 50, 100, 5.9)))
        b = count(result(mu(10, 1000, 100, 5000, 17.72), mu(1, 300, 30, 100, 2.2)))
        self.assertEqual((a["tokens"], b["tokens"]), (551, 331))
        self.assertAlmostEqual(a["spend"] + b["spend"], 8.1)

    def test_a_log_without_own_shares_keeps_the_running_total_and_says_so(self):
        got = count(result(mu(10, 1000, 100, 5000, 2.0)))
        self.assertEqual((got["tokens"], got["cum"]), (1110, True))
        self.assertNotIn("use", got)
        mixed = count(result(mu(10, 1000, 100, 5000, 2.0)), result(mu(12, 1100, 150, 6000, 2.5), mu(2, 100, 50, 1000, 0.5)))
        self.assertTrue(mixed["cum"] and "use" not in mixed)        # one result without a share: none is guessed

    def test_two_models_stay_apart(self):
        since = {**mu(1, 10, 5, 100, 0.2), **mu(2, 20, 7, 50, 0.1, model="claude-haiku-5-5")}
        got = count(result(since, since))
        self.assertEqual(set(got["use"]), {OPUS, "claude-haiku-5-5"})
        self.assertEqual(got["use"]["claude-haiku-5-5"]["out"], 7)

    def test_a_single_call_with_its_own_session_counts_its_model_usage(self):
        got = count(result(mu(4, 868, 722, 929447, 0.2)), fresh=True)
        self.assertEqual(got["use"][OPUS], {"in": 4, "cw": 868, "out": 722, "cr": 929447, "usd": 0.2})


class OtherEngines(unittest.TestCase):
    def test_codex_exec_turn_line(self):
        got = count({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50}})
        self.assertEqual(got["use"][""], {"in": 200, "cw": 0, "out": 50, "cr": 800, "usd": None})
        self.assertEqual((got["tokens"], got["cum"]), (250, False))
        self.assertNotIn("spend", got)                       # no price: empty, not zero

    def test_runner_lines_for_codex_and_pi(self):
        got = count({"type": "board.usage", "engine": "pi", "model": "openrouter/deepseek/x", "in": 100, "cw": 0, "out": 10, "cr": 900, "usd": 0.01},
                    {"type": "board.usage", "engine": "pi", "model": "openrouter/deepseek/x", "in": 50, "cw": 0, "out": 5, "cr": 950, "usd": 0.02})
        self.assertEqual(got["use"]["openrouter/deepseek/x"], {"in": 150, "cw": 0, "out": 15, "cr": 1850, "usd": 0.03})
        self.assertEqual(got["spend"], 0.03)

    def test_pi_print_mode_message(self):
        got = count({"type": "message_end", "message": {"role": "assistant", "provider": "openrouter", "model": "d/x",
                     "usage": {"input": 7, "output": 3, "cacheRead": 90, "cacheWrite": 1, "cost": {"total": 0.004}}}}, fresh=True)
        self.assertEqual(got["use"]["openrouter/d/x"], {"in": 7, "cw": 1, "out": 3, "cr": 90, "usd": 0.004})

    def test_a_cloud_run_counts_its_result_once(self):
        turn = {"type": "turn.completed", "source": "board-usage",
                "usage": {"input_tokens": 100 + 20 + 500, "cached_input_tokens": 500, "output_tokens": 30}}
        res = {"type": "result", "total_cost_usd": 0.31,
               "board_usage": {"turn": {"claude-sonnet-5-5": [100, 30, 20, 500]}, "model_cost_usd": 0.3,
                               "cost_by_model": {"claude-sonnet-5-5": 0.3}, "relay_cost_usd": 0.01}}
        got = count(turn, res)
        self.assertEqual(got["use"], {"claude-sonnet-5-5": {"in": 100, "cw": 20, "out": 30, "cr": 500, "usd": 0.3}})
        self.assertEqual((got["tokens"], got["spend"]), (150, 0.3))

    def test_a_cloud_model_with_no_price_has_tokens_and_no_dollars(self):
        """cloud_runner prices only the models it knows: an unknown one is listed in "unpriced" (and has no cost_by_model
        entry), so its tokens count and its spend stays empty, never $0 - also for a log from before cost_by_model."""
        turn = {"claude-sonnet-5-5": [100, 30, 20, 500], "claude-future-9": [7, 8, 9, 10]}
        for by in ({"claude-sonnet-5-5": 0.3}, {"claude-sonnet-5-5": 0.3, "claude-future-9": 0.0}):
            res = {"type": "result", "board_usage": {"turn": turn, "model_cost_usd": 0.3, "cost_by_model": by,
                                                     "unpriced": ["claude-future-9"]}}
            got = count(res)
            self.assertEqual(got["use"]["claude-future-9"], {"in": 7, "cw": 9, "out": 8, "cr": 10, "usd": None})
            self.assertEqual(got["use"]["claude-sonnet-5-5"]["usd"], 0.3)
            self.assertEqual(got["spend"], 0.3)
        only = {"type": "result", "board_usage": {"turn": {"claude-future-9": [7, 8, 9, 10]}, "model_cost_usd": 0.0,
                                                  "unpriced": ["claude-future-9"]}}
        self.assertIsNone(count(only)["use"]["claude-future-9"]["usd"])
        self.assertNotIn("spend", count(only))
        # and in the table: not $0, a "+" (unpriced)
        row = tokenstats._empty()
        tokenstats._add(row, count(only)["use"]["claude-future-9"], "claude", "claude-future-9")
        self.assertEqual((row["spend"], row["unpriced"]), (None, True))

    def test_a_runner_helper_line_is_no_part_of_the_run(self):
        self.assertEqual(count({"type": "board.usage", "kind": "cloud-helper", "modelUsage": mu(1, 1, 1, 1)}), {})


class Ledger(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        usage._tokens_filled = usage._spend_filled = usage._use_filled = False

    def test_synthetic_session_snapshots_book_only_growth_across_days(self):
        """Synthetic edge: made-up totals (28.74M) and made-up run times. The same behavior on the captured 16 and 19
        December streams, with independently worked-out run and day totals, is in tests/test_usage_real_streams.py."""
        for engine, model, header in (
            ("antigravity", "gemini-3-pro", {"type": "board.session", "engine": "antigravity", "id": "agy"}),
            ("codex", "gpt-5", {"type": "board.cloud", "provider": "codex", "session": "cx"}),
        ):
            for index, n in enumerate((28_740_000, 28_740_000, 28_740_020)):
                rid = f"{engine}-{index}"
                usage._append([{"ev": "start", "run": rid, "at": NOW + index, "thread": "ORCH", "engine": engine}])
                tc = usage.TokenCount()
                tc.see(header)
                for total in (n - 1, n):
                    tc.see({"type": "turn.completed", "model": model,
                            "usage": {"input_tokens": total, "cached_input_tokens": 10, "output_tokens": 10}})
                usage.record_end(rid, {"state": "error" if index == 1 else "answered"}, tc)
            ledger = usage.load()[0]
            rows = [ledger[f"{engine}-{i}"] for i in range(3)]
            self.assertEqual([r["tokens"] for r in rows], [28_740_000, 0, 20])
            self.assertEqual(rows[1].get("spend"), 0 if engine == "antigravity" else None)
            for i, row in enumerate(rows):
                row["end"] = NOW + i * 86400
            window = tokenstats.window({str(i): r for i, r in enumerate(rows)}, [], [], NOW + 86400, NOW + 3 * 86400)
            self.assertEqual(window["rows"][0]["new"], 20)

    def test_repair_existing_ledger_replays_session_logs_once(self):
        logs = TMP / "logs-session"
        logs.mkdir(exist_ok=True)
        for engine, header, totals in (
            ("antigravity", {"type": "board.session", "engine": "antigravity", "id": "agy"}, [28_740_000] * 58),
            ("codex", {"type": "thread.started", "thread_id": "cx"}, [440_000_000, 456_000_000]),
        ):
            for i, n in enumerate(totals):
                rid = f"{engine}{i}"
                usage._append([{"ev": "start", "run": rid, "at": NOW + i, "thread": "ORCH", "engine": engine},
                               {"ev": "end", "run": rid, "end": NOW + i + 1, "tokens": n, "cum": False,
                                "use": {"": {"in": n, "cw": 0, "cr": 0, "out": 0}}}])
                turn = {"type": "turn.completed", "usage": {"input_tokens": n}}
                (logs / f"ORCH-{rid}.jsonl").write_text(json.dumps(header) + "\n" + json.dumps(turn), encoding="utf-8")
        usage._append([{"ev": marker} for marker in ("backfill", "tokens-filled", "use-filled", "spend-filled", "usage-reconcile-v2")])
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
            size = usage.LEDGER.stat().st_size
            usage._repair_sessions()
        self.assertEqual(usage.LEDGER.stat().st_size, size)
        ledger = usage.load()[0]
        self.assertEqual(sum(r["tokens"] for r in ledger.values() if r["engine"] == "antigravity"), 28_740_000)
        self.assertEqual(ledger["codex1"]["tokens"], 16_000_000)

    def test_synthetic_token_count_survives_an_empty_completion(self):
        """Synthetic edge: this token_count event is made up. No retained Codex Cloud stream carries one: a real, finished
        Codex Cloud stream ends in a turn.completed whose usage is all zeros, and books no figures
        (tests/test_usage_real_streams.py, CodexCloud). The guard is kept for a stream that does send a count."""
        log = TMP / "cloud-stream.jsonl"
        events = [{"type": "board.cloud", "provider": "codex", "session": "cx", "model": "gpt-6.1-sol"},
                  {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 456_000_000,
                   "cached_input_tokens": 440_000_000, "output_tokens": 50}}},
                  {"type": "turn.completed", "usage": {}}]
        log.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        got = usage.log_tokens(log)
        self.assertEqual(got["tokens"], 16_000_050)
        self.assertEqual(got["use"]["gpt-6.1-sol"]["cr"], 440_000_000)

    def test_orchestrator_daily_spend_ignores_running_cost(self):
        rows = {str(i): {"engine": "claude", "thread": "ORCH", "at": NOW - i * 86400,
                         "cost": 1181, "spend": 0.25} for i in range(2)}
        self.assertEqual(continuity.spent("claude", "ORCH", rows, NOW), (0.5, 0.25))

    def test_the_end_line_carries_the_use_and_the_run_merges_it(self):
        tc = usage.TokenCount()
        tc.see(result(mu(1, 2, 3, 4, 0.5), mu(1, 2, 3, 4, 0.5)))
        usage.record_end("r1", {"state": "answered", "cost": 7.0}, tc)
        r = usage.load()[0]["r1"]
        self.assertEqual((r["tokens"], r["cum"], r["use"][OPUS]["cr"], r["spend"], r["cost"]), (6, False, 4, 0.5, 7.0))

    def test_old_runs_get_their_use_once_from_their_logs(self):
        logs = TMP / "logs-use"
        logs.mkdir(exist_ok=True)
        (logs / "T1-aaaa1111.jsonl").write_text(
            json.dumps(result(mu(9, 900, 90, 9000, 5.0), mu(2, 100, 20, 1000, 0.5))) + "\n", encoding="utf-8")
        (logs / "T1-bbbb2222.jsonl").write_text(json.dumps(result(mu(9, 900, 90, 9000, 5.0))) + "\n", encoding="utf-8")
        rows = [{"ev": "start", "run": "aaaa1111", "thread": "T1", "at": NOW, "end": NOW + 5, "engine": "claude", "tokens": 4000, "cum": True},
                {"ev": "start", "run": "bbbb2222", "thread": "T1", "at": NOW, "end": NOW + 5, "engine": "claude", "tokens": 999, "cum": True},
                {"ev": "backfill"}, {"ev": "tokens-filled"}, {"ev": "spend-filled"}]
        usage.LEDGER.write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
            usage.ensure_backfill()
        got = usage.load()[0]
        self.assertEqual((got["aaaa1111"]["tokens"], got["aaaa1111"]["cum"]), (2 + 100 + 20 + 0, False))
        self.assertEqual(got["aaaa1111"]["use"][OPUS]["cr"], 1000)
        self.assertEqual((got["bbbb2222"]["tokens"], got["bbbb2222"]["cum"]), (999, True))     # no own share in its log: left as it was
        self.assertEqual(usage.LEDGER.read_text(encoding="utf-8").count("use-filled"), 1)

    def test_a_helper_call_leaves_a_use_line_that_is_no_run_and_no_call(self):
        facts = {"engine": "claude", "model": "claude-haiku-5-5", "effort": "low"}
        usage.record_call("summary", facts, "", "T9")
        tc = usage.TokenCount(fresh=True)
        tc.see(result(mu(5, 10, 20, 30, 0.01, model="claude-haiku-5-5")))
        usage.record_call_use("summary", facts, tc, "T9")
        usage.record_call_use("summary", facts, usage.TokenCount(fresh=True), "T9")          # nothing reported: no line
        self.assertEqual(usage.load()[0], {})
        self.assertEqual(len(usage.calls()), 1)
        uses = tokenstats._ledger()[2]
        self.assertEqual(len(uses), 1)
        self.assertEqual(uses[0]["use"]["claude-haiku-5-5"]["out"], 20)
        self.assertEqual((uses[0]["kind"], uses[0]["thread"]), ("summary", "T9"))

    def test_summary_usage_keeps_the_call_kind_and_thread_across_drivers(self):
        from board import agents, engines
        replies = {
            "claude": result(mu(7, 1, 3, 90, 0.01)),
            "codex": {"type": "turn.completed", "usage": {"input_tokens": 97, "cached_input_tokens": 90, "output_tokens": 3}},
            "pi": {"type": "message_end", "message": {"role": "assistant", "provider": "openrouter", "model": "d/x",
                   "usage": {"input": 7, "output": 3, "cacheRead": 90, "cacheWrite": 1, "cost": {"total": 0.004}}}},
        }
        with mock.patch.object(config, "refused_exe", return_value=""), mock.patch.object(config, "pi_command", return_value=["pi"]), \
                mock.patch.object(agents, "find_codex", return_value="codex"), mock.patch.object(subprocess, "run") as process:
            for driver, reply in replies.items():
                process.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply), "")
                engines.get(driver).ask("summarize", str(TMP), summary_thread="T9")
        for rows in (usage.calls(), tokenstats._ledger()[2]):
            self.assertEqual([(r["engine"], r["kind"], r["thread"]) for r in rows],
                             [(driver, "summary", "T9") for driver in replies])


def run(rid, end, engine="claude", where="local", model=OPUS, use=None):
    r = {"run": rid, "thread": "T1", "at": end - 60, "end": end, "engine": engine, "where": where, "model": model}
    if use is not None:
        r["use"] = use
    return r


class Table(unittest.TestCase):
    def test_last_day_and_last_week_by_engine_and_model(self):
        day = 86400
        runs = {r["run"]: r for r in [
            run("a", NOW - 3600, use={OPUS: {"in": 10, "cw": 100, "out": 20, "cr": 1000, "usd": 1.5}}),
            run("b", NOW - 2 * day, use={OPUS: {"in": 1, "cw": 2, "out": 3, "cr": 4, "usd": 0.5},
                                          "claude-haiku-5-5": {"in": 5, "cw": 0, "out": 5, "cr": 5, "usd": 0.1}}),
            run("c", NOW - 3600, engine="codex", model="gpt-x", use={"": {"in": 7, "cw": 0, "out": 8, "cr": 90, "usd": None}}),
            run("d", NOW - 3600, where="cloud", model="claude-sonnet-5-5",
                use={"claude-sonnet-5-5": {"in": 1, "cw": 1, "out": 1, "cr": 1, "usd": 0.25}}),
            run("e", NOW - 3600),                                             # a log with no figures
            run("f", NOW - 9 * day, use={OPUS: {"in": 1000, "cw": 1000, "out": 1000, "cr": 1000, "usd": 99.0}}),   # too old
        ]}
        calls = [{"ev": "call", "kind": "decider", "at": NOW - 100}, {"ev": "call", "kind": "decider", "at": NOW - 200}]
        uses = [{"ev": "call-use", "kind": "decider", "engine": "claude", "model": "claude-sonnet-5-5", "at": NOW - 100,
                 "use": {"claude-sonnet-5-5": {"in": 3, "cw": 4, "out": 5, "cr": 6, "usd": 0.02}}}]
        with mock.patch.object(tokenstats, "_ledger", return_value=(runs, calls, uses)), \
                mock.patch.object(usage, "ensure_backfill"):
            rep = tokenstats.report(NOW)
        d1, d7 = rep["windows"]
        self.assertEqual((d1["key"], d7["key"]), ("1d", "7d"))
        by1 = {(r["engine"], r["model"]): r for r in d1["rows"]}
        self.assertEqual(set(by1), {("claude", OPUS), ("codex", "gpt-x"), ("claude cloud", "claude-sonnet-5-5")})
        a = by1[("claude", OPUS)]
        self.assertEqual((a["new"], a["cacheWrite"], a["output"], a["cacheRead"], a["spend"], a["runs"]), (10, 100, 20, 1000, 1.5, 1))
        self.assertIsNone(by1[("codex", "gpt-x")]["spend"])                    # unpriced: empty, not zero
        self.assertTrue(by1[("codex", "gpt-x")]["unpriced"])
        self.assertEqual(d1["runsWithoutFigures"], 1)
        self.assertEqual((d1["helperCalls"], d1["helperCallsWithFigures"]), (2, 1))
        self.assertEqual(d1["helpers"][0]["kind"], "decider")
        by7 = {(r["engine"], r["model"]): r for r in d7["rows"]}
        self.assertEqual(by7[("claude", OPUS)]["new"], 11)
        self.assertIn(("claude", "claude-haiku-5-5"), by7)
        self.assertLess(by7[("claude", OPUS)]["cacheRead"], 2000)                 # the 9-day-old run is out
        self.assertEqual(d7["totals"]["knownUSD"], round(1.5 + 0.5 + 0.1 + 0.25 + 0.02, 6))
        self.assertEqual(d7["totals"]["cacheRead"], 1000 + 4 + 5 + 90 + 1 + 6)
        self.assertTrue(d7["totals"]["unpriced"])

    def test_the_route_answers_counts_only(self):
        from board import web
        usage.LEDGER = TMP / "usage-the-route.jsonl"
        usage.LEDGER.write_text("", encoding="utf-8")

        class Req(web.H):
            def __init__(self, signed_in=True):
                self.path = "/api/stats/tokens"
                self.headers = {"Host": f"127.0.0.1:{config.PORT}", **({"Cookie": f"{web.COOKIE}={config.SESSION}"} if signed_in else {})}
                self.out = None

            def _json(self, code, obj):
                self.out = (code, obj)
        tc = usage.TokenCount()
        tc.see(result(mu(1, 2, 3, 4, 0.5), mu(1, 2, 3, 4, 0.5)))
        usage.record_start("T1", "rt1", {"engine": "claude", "cwd": ""}, engine="claude", model=OPUS)
        usage.record_end("rt1", {"state": "answered"}, tc)
        r = Req()
        r.do_GET()
        code, out = r.out
        self.assertEqual(code, 200)
        d1, d7 = out["windows"]
        self.assertEqual((d1["key"], d7["key"]), ("1d", "7d"))
        row = d1["rows"][0]
        self.assertEqual((row["engine"], row["model"], row["new"], row["cacheWrite"], row["output"], row["cacheRead"], row["spend"]),
                         ("claude", OPUS, 1, 2, 3, 4, 0.5))
        self.assertNotIn("prompt", json.dumps(out))                       # counts only, never what a run said
        with mock.patch.object(tokenstats, "report", side_effect=OSError("C:/secret/path")):
            r = Req()
            r.do_GET()
        self.assertEqual(r.out, (500, {"error": "couldn't count the tokens: OSError"}))
        r = Req(signed_in=False)
        r.do_GET()
        self.assertEqual(r.out[0], 401)

    def test_the_cloud_runner_prices_only_the_models_it_knows(self):
        from board.runners import cloud_runner
        with mock.patch.object(cloud_runner, "usage_seen", {"turn": {"claude-sonnet-5-5": [100, 30, 20, 500],
                                                                      "claude-future-9": [7, 8, 9, 10]}, "all": {}}):
            _, extra = cloud_runner.usage_events()
        bu = extra["board_usage"]
        self.assertEqual(bu["unpriced"], ["claude-future-9"])
        self.assertEqual(set(bu["cost_by_model"]), {"claude-sonnet-5-5"})


class ARealRun(unittest.TestCase):
    def test_the_end_of_a_run_writes_its_own_share_and_the_helpers_use_apart(self):
        usage.LEDGER = TMP / "usage-a-real-run.jsonl"
        store.state["threads"], store.state["messages"] = {}, []
        t = {"id": "T7", "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP), "options": []}
        store.state["threads"]["T7"] = t
        msg = {"id": "m7", "thread": "T7", "text": "go", "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)

        class P:
            pid = 999_999
        with mock.patch.object(runs, "spawn", return_value=P()), mock.patch.object(runs.threading, "Thread"),                 mock.patch.object(store, "save_and_push"):
            runs.start_run("T7", msg)
        rid = t["runId"]
        lines = [{"type": "system", "subtype": "init", "model": OPUS, "cwd": str(TMP)},
                 {"type": "board.usage", "kind": "cloud-helper", "modelUsage": mu(3, 4, 5, 6, 0.01, model="claude-haiku-5-5")},
                 {"type": "result", "is_error": False, "result": "all done", "total_cost_usd": 41.0,
                  "modelUsage": mu(10, 1000, 100, 5000, 40.0), "model_usage_since_last_result": mu(1, 20, 30, 400, 0.6)}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)),                 mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"),                 mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run("T7", msg, 0, config.LOGS / f"T7-{rid}.jsonl")
        r = usage.load()[0][rid]
        self.assertEqual((r["tokens"], r["cum"], r["use"][OPUS], r["cost"]),
                         (51, False, {"in": 1, "cw": 20, "out": 30, "cr": 400, "usd": 0.6}, 41.0))
        helper = [u for u in tokenstats._ledger()[2] if u["kind"] == "cloud-helper"]
        self.assertEqual(len(helper), 1)
        self.assertEqual((helper[0]["thread"], helper[0]["engine"], helper[0]["use"]["claude-haiku-5-5"]["out"]),
                         ("T7", "claude", 5))


class TheDecisionEngine(unittest.TestCase):
    def test_a_call_on_each_engine_leaves_a_use_line(self):
        from board import engines
        usage.LEDGER = TMP / "usage-the-decision-engine.jsonl"
        out = json.dumps({"type": "result", "is_error": False, "result": "DECISION: continue", "total_cost_usd": 0.02,
                          "modelUsage": mu(4, 50, 60, 700, 0.02, model="claude-sonnet-5-5")})
        pi_out = "\n".join(json.dumps(e) for e in [
            {"type": "message_end", "message": {"role": "assistant", "provider": "openrouter", "model": "d/x", "stopReason": "stop",
             "content": [{"type": "text", "text": "DECISION: continue"}],
             "usage": {"input": 7, "output": 3, "cacheRead": 90, "cacheWrite": 0, "cost": {"total": 0.004}}}}])
        codex_out = "\n".join(json.dumps(e) for e in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "DECISION: continue"}},
            {"type": "turn.completed", "usage": {"input_tokens": 300, "cached_input_tokens": 200, "output_tokens": 9}}])
        for name, stdout in (("claude", out), ("pi", pi_out), ("codex", codex_out)):
            done = subprocess.CompletedProcess([], 0, stdout, "")
            mod = __import__(f"board.engines.{name}", fromlist=["x"])
            with mock.patch.object(mod.subprocess, "run", return_value=done), mock.patch.object(mod.config, "pi_command", lambda: ["pi"]),                     mock.patch.object(mod.config, "refused_exe", lambda a: ""):
                text, _ = engines.get(name).ask("what now?", str(TMP), model="m")
            self.assertEqual(text, "DECISION: continue", name)
        uses = [u for u in tokenstats._ledger()[2] if u["kind"] == "decider"]
        self.assertEqual(len(uses), 3)
        self.assertEqual(sorted(u["tokens"] for u in uses), [10, 109, 114])


FAKE_SERVER = r'''
import json, sys
def send(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def bd(i, c, o): return {"inputTokens": i, "cachedInputTokens": c, "cacheWriteInputTokens": 0, "outputTokens": o, "reasoningOutputTokens": 0, "totalTokens": i + o}
for line in sys.stdin:
    m = json.loads(line)
    meth, rid = m.get("method"), m.get("id")
    if meth == "initialize":
        send({"id": rid, "result": {}})
    elif meth == "thread/resume":
        send({"id": rid, "result": {"thread": {"id": "t1"}}})
    elif meth == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "u1"}}})
        send({"method": "turn/started", "params": {"turn": {"id": "u1"}}})
        # the thread had 5000 tokens in earlier turns: the first update's total includes them, its "last" is the call's own
        send({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": bd(1000, 600, 40), "total": bd(6000, 4000, 140)}}})
        send({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": bd(1500, 1000, 60), "total": bd(7500, 5000, 200)}}})
        send({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": bd(1500, 1000, 60), "total": bd(7500, 5000, 200)}}})
        send({"method": "turn/completed", "params": {"turn": {"id": "u1", "status": "completed"}}})
'''


class TheCodexRunner(unittest.TestCase):
    def test_it_writes_what_each_model_call_added_and_nothing_twice(self):
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (folder / "app-server").write_text(FAKE_SERVER, encoding="utf-8")
        cfg = {"codex": sys.executable, "cwd": str(folder), "sid": "t1", "model": "gpt-x", "effort": "high", "tier": "ultrafast",
               "dirs": [], "text": "go", "steer_dir": str(folder / "steer"), "stop_file": str(folder / "stop")}
        (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        done = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "codex_runner.py"), str(folder / "run.json")],
                              capture_output=True, text=True, timeout=60, cwd=str(folder))
        lines = [json.loads(x) for x in done.stdout.splitlines() if x.startswith("{")]
        used = [x for x in lines if x.get("type") == "board.usage"]
        self.assertEqual([(u["in"], u["cr"], u["out"]) for u in used], [(400, 600, 40), (500, 1000, 60)], done.stdout[-600:])
        tc = usage.TokenCount()
        for x in lines:
            tc.see(x)
        self.assertEqual(tc.fields()["use"]["gpt-x"], {"in": 900, "cw": 0, "out": 100, "cr": 1600, "usd": None,
                                                     "priceSource": "unpriced", "priceVersion": pricing.CODEX_PRICE_VERSION})


if __name__ == "__main__":
    unittest.main()

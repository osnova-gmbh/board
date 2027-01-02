"""Behavioral tests for verified 4-engine token accounting, helper correlation, review attribution,
live PR/CI/merge measurement emitters, Decisions/day, Power of the Swarm, and hybrid Cost/Clean PR.

Exercises real subprocesses (codex_runner.py), real disk ledgers on isolated BOARD_DATA, and live HTTP
requests to /api/stats and /api/stats/tokens.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from unittest import mock

DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-stats-kpi-"))
os.environ["BOARD_DATA"] = str(DATA)
HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
for _name in list(sys.modules):
    if _name == "board" or _name.startswith("board."):
        del sys.modules[_name]

from board import config, engines, measurements as m, periods, pricing, quality, scorecard, statscache, store, tokenstats, usage, web

assert config.DATA == DATA, "tests must isolate BOARD_DATA"

NOW = 1_800_000_000.0
DAY = 86400.0


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


SUBAGENT_FAKE_SERVER = r'''
import json, sys

def send(o):
    sys.stdout.write(json.dumps(o) + "\n")
    sys.stdout.flush()

def bd(i, c, o):
    return {
        "inputTokens": i,
        "cachedInputTokens": c,
        "cacheWriteInputTokens": 0,
        "outputTokens": o,
        "reasoningOutputTokens": 0,
        "totalTokens": i + o,
    }

for line in sys.stdin:
    msg = json.loads(line)
    meth, rid = msg.get("method"), msg.get("id")
    if meth == "initialize":
        send({"id": rid, "result": {}})
    elif meth == "thread/resume":
        send({"id": rid, "result": {"thread": {"id": "t_parent"}}})
        # Replayed notification from the prior turn BEFORE turn/started: must seed baseline, never emit!
        send({"method": "thread/tokenUsage/updated", "params": {
            "threadId": "t_parent",
            "tokenUsage": {"last": bd(1_000_000, 800_000, 50_000), "total": bd(80_000_000, 60_000_000, 1_000_000)},
        }})
    elif meth == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "u1"}}})
        send({"method": "turn/started", "params": {"turn": {"id": "u1"}}})
        # Interleave 5 parent steps (+1M total input = 200k new + 800k cached, +10k output each)
        # with 5 child subagent steps (+1M total input = 200k new + 800k cached, +10k output each).
        p_in, p_cr, p_out = 80_000_000, 60_000_000, 1_000_000
        c_in, c_cr, c_out = 0, 0, 0
        for _ in range(5):
            p_in += 1_000_000; p_cr += 800_000; p_out += 10_000
            send({"method": "thread/tokenUsage/updated", "params": {
                "threadId": "t_parent",
                "tokenUsage": {"last": bd(1_000_000, 800_000, 10_000), "total": bd(p_in, p_cr, p_out)},
            }})
            c_in += 1_000_000; c_cr += 800_000; c_out += 10_000
            send({"method": "thread/tokenUsage/updated", "params": {
                "threadId": "t_child",
                "tokenUsage": {"last": bd(1_000_000, 800_000, 10_000), "total": bd(c_in, c_cr, c_out)},
            }})
        send({"method": "turn/completed", "params": {"turn": {"id": "u1", "status": "completed"}}})
'''


def test_codex_runner_partitions_subagent_threads_and_skips_replayed_resume_frame(tmp_path):
    """Real subprocess test: interleaved parent/child subagents must emit exact deltas (no 45x oscillation),
    and a replayed usage update before turn/started must seed the baseline without double-counting."""
    (tmp_path / "app-server").write_text(SUBAGENT_FAKE_SERVER, encoding="utf-8")
    cfg = {
        "codex": sys.executable, "cwd": str(tmp_path), "sid": "t_parent", "model": "gpt-6.1-sol",
        "effort": "high", "tier": "ultrafast", "dirs": [], "text": "go",
        "steer_dir": str(tmp_path / "steer"), "stop_file": str(tmp_path / "stop"),
    }
    (tmp_path / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "codex_runner.py"), str(tmp_path / "run.json")],
                          capture_output=True, text=True, timeout=60, cwd=str(tmp_path), check=True)
    lines = [json.loads(x) for x in proc.stdout.splitlines() if x.startswith("{")]
    tc = usage.TokenCount()
    for ev in lines:
        tc.see(ev)
    got = tc.fields()["use"]["gpt-6.1-sol"]
    # 10 total model calls (5 parent + 5 child): each adds 200k new input, 800k cached, 10k output.
    assert got == {"in": 2_000_000, "cw": 0, "out": 100_000, "cr": 8_000_000, "usd": 66.6,
                   "priceSource": "list price", "priceVersion": pricing.CODEX_PRICE_VERSION, "priceModel": "gpt-6.1-sol"}
    assert tc.fields()["tokens"] == 2_100_000


def test_codex_cumulative_session_differencing_prevents_quadratic_blowup():
    """40 resumed turns of codex exec --cloud must total 10M primary & 100M cached, not 205M / 2.05B."""
    runs: dict[str, dict] = {}
    for k in range(1, 41):
        tc = usage.TokenCount(resumed_codex=(k > 1), session_id="csess-1")
        tc.see({
            "type": "turn.completed",
            "session": "csess-1",
            "cumulative": k > 1,
            "usage": {
                "input_tokens": k * 2_700_000,
                "cached_input_tokens": k * 2_500_000,
                "output_tokens": k * 50_000,
            },
        })
        fields = tc.fields()
        assert fields["cum"] is (k > 1)
        runs[f"r{k:02d}"] = {
            "run": f"r{k:02d}", "thread": "T10", "kind": "work", "engine": "codex", "where": "cloud",
            "model": "gpt-6.1-sol", "at": NOW - 5000 + k * 60, "end": NOW - 4980 + k * 60, **fields,
        }
    win = tokenstats.window(runs, [], [], NOW - DAY, NOW)
    assert len(win["rows"]) == 1
    row = win["rows"][0]
    assert row["new"] == 8_000_000
    assert row["output"] == 2_000_000
    assert row["tokens"] == 10_000_000
    assert row["cacheRead"] == 100_000_000
    summary_rows = {r["engine"]: r for r in usage._build_summary(runs, [])["engines"]}
    assert summary_rows["codex"]["tokens"] == 10_000_000
    # the per-kind token parts are the runs' own shares too, not the sum of 40 running session totals
    assert summary_rows["codex"]["cached_input_tokens"] == 100_000_000
    assert summary_rows["codex"]["output_tokens"] == 2_000_000


def test_antigravity_cloud_and_claude_result_usage_and_reconcile_v2(tmp_path):
    """Verify Antigravity Cloud board.usage + thoughtTokens (no double count), historical Antigravity Cloud
    result.usage backfill, Claude result.usage fallback without model_usage_since_last_result, and haiku/fable pricing."""
    # 1. Antigravity Cloud live run with board.usage + result.usage must NOT double count
    tc_ag = usage.TokenCount()
    tc_ag.see({"type": "board.cloud", "provider": "antigravity", "session": "ag-1", "model": "gemini-3-pro"})
    tc_ag.see({"type": "board.usage", "model": "gemini-3-pro", "scope": "delta", "in": 500, "cw": 0, "out": 300, "cr": 4000, "usd": None})
    tc_ag.see({"type": "result", "is_error": False, "result": "ok",
               "usage": {"input_tokens": 4500, "output_tokens": 200, "cache_read_input_tokens": 4000, "thought_tokens": 100}})
    # tokens with no dollars are priced as the API-equivalent estimate (board/pricing.py)
    assert tc_ag.fields()["use"]["gemini-3-pro"] == {"in": 500, "cw": 0, "out": 300, "cr": 4000,
                                                     "usd": pricing.estimate("gemini-3-pro", 500, 0, 300, 4000)}

    # 2. Historical Antigravity Cloud log (ONLY result.usage, no board.usage)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "T20-agold.jsonl").write_text(
        json.dumps({"type": "board.cloud", "provider": "antigravity", "session": "ag-old", "model": "gemini-3-pro"}) + "\n"
        + json.dumps({"type": "result", "is_error": False, "result": "done",
                      "usage": {"input_tokens": 10_000, "output_tokens": 800, "cache_read_input_tokens": 7_000}}) + "\n",
        encoding="utf-8",
    )

    # 3. Claude run lacking @internal model_usage_since_last_result but carrying per-run result.usage on haiku
    (logs / "T21-clold.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "model": "claude-haiku-5-5"}) + "\n"
        + json.dumps({
            "type": "result", "is_error": False, "result": "done",
            "modelUsage": {"claude-haiku-5-5": {"inputTokens": 999999, "outputTokens": 999999, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}},
            "usage": {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        }) + "\n",
        encoding="utf-8",
    )

    ledger = tmp_path / "usage-reconcile.jsonl"
    ledger.write_text(
        json.dumps({"ev": "start", "run": "agold", "thread": "T20", "at": NOW - 300, "end": NOW - 200, "engine": "antigravity", "where": "cloud", "model": "gemini-3-pro"}) + "\n"
        + json.dumps({"ev": "start", "run": "clold", "thread": "T21", "at": NOW - 250, "end": NOW - 150, "engine": "claude", "where": "local", "model": "claude-haiku-5-5", "tokens": 999999, "cum": True}) + "\n"
        + json.dumps({"ev": "backfill"}) + "\n"
        + json.dumps({"ev": "tokens-filled"}) + "\n"
        + json.dumps({"ev": "spend-filled"}) + "\n"
        + json.dumps({"ev": "use-filled"}) + "\n",
        encoding="utf-8",
    )
    prev_ledger = usage.LEDGER
    try:
        usage.LEDGER = ledger
        usage._tokens_filled = usage._spend_filled = usage._use_filled = False
        usage._reconcile_v2_ledger = ""
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
            usage.ensure_backfill()  # idempotent
        runs_loaded, _ = usage.load(ledger)
        # Antigravity's input_tokens already leave out the cache reads: nothing is subtracted
        assert runs_loaded["agold"]["use"]["gemini-3-pro"] == {"in": 10_000, "cw": 0, "out": 800, "cr": 7000,
                                                               "usd": pricing.estimate("gemini-3-pro", 10_000, 0, 800, 7000)}
        assert runs_loaded["clold"]["use"]["claude-haiku-5-5"]["in"] == 1_000_000
        assert runs_loaded["clold"]["use"]["claude-haiku-5-5"]["usd"] == 0.6  # haiku: $0.10 in + $0.50 out
        assert ledger.read_text(encoding="utf-8").count('"usage-reconcile-v2"') == 1
    finally:
        usage.LEDGER = prev_ledger


def test_antigravity_helper_call_use_and_failed_call_end(tmp_path):
    """Antigravity.ask() records call-use on success and call-end on failure so helpers aren't unmatched."""
    ledger = tmp_path / "usage-ag-helper.jsonl"
    prev_ledger = usage.LEDGER
    try:
        usage.LEDGER = ledger
        ag_ok = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": "DECISION: continue", "model": "gemini-3-pro",
                       "usage": {"input_tokens": 5000, "output_tokens": 120, "thinking_tokens": 80, "cache_read_tokens": 4000}},
        })
        ag_err = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "You've hit your usage limit"}})
        responses_path = tmp_path / "agy-responses.json"
        responses_path.write_text(json.dumps([[0, ag_ok], [1, ag_err]]), encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        body = (
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "sys.stdin.readline()\n"
            f"p = pathlib.Path({str(responses_path)!r})\n"
            "items = json.loads(p.read_text(encoding='utf-8'))\n"
            "rc, out = items.pop(0)\n"
            "p.write_text(json.dumps(items), encoding='utf-8')\n"
            "print(out, flush=True)\n"
            "sys.exit(rc)\n"
        )
        if os.name == "nt":
            script = bin_dir / "agy_stub.py"
            script.write_text(body, encoding="utf-8")
            fake_agy = bin_dir / "agy.cmd"
            fake_agy.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            fake_agy = bin_dir / "agy"
            fake_agy.write_text(body, encoding="utf-8")
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)
        ag_mod = __import__("board.engines.antigravity", fromlist=["x"])
        with mock.patch.object(ag_mod.config, "agy_command", return_value=str(fake_agy)), \
             mock.patch.object(ag_mod.config, "refused_exe", return_value=""):
            txt, info = engines.get("antigravity").ask("decide", str(tmp_path))
            assert txt == "DECISION: continue" and info == {}
            txt2, info2 = engines.get("antigravity").ask("decide", str(tmp_path))
            assert txt2 == "" and info2.get("error")
        runs_l, calls_l, uses_l = tokenstats._ledger()
        win = tokenstats.window(runs_l, calls_l, uses_l, 0, time.time() + 60)
        assert win["helperCalls"] == 2
        assert win["helperCallsWithFigures"] == 1
        assert win["failedHelpers"] == 1
        assert win["helpersWithoutFigures"] == 0
        assert win["coreHelpers"][0]["engine"] == "antigravity"
        assert win["coreHelpers"][0]["tokens"] == 1200  # 1000 new in + 200 out+thinking
    finally:
        usage.LEDGER = prev_ledger


def test_review_attribution_and_periods_deduplication():
    """Multi-round verdicts on one review thread must not collapse in scorecard or double-count spend in periods."""
    decisions = [
        {"thread": "T1", "from": "T9", "decision": "review-result", "must_count": 2, "should_count": 0, "passed": False,
         "headSha": "aaa", "at": _iso(NOW - 300), "_at": NOW - 300},
        {"thread": "T1", "from": "T9", "decision": "review-result", "must_count": 0, "should_count": 0, "passed": True,
         "headSha": "bbb", "at": _iso(NOW - 100), "_at": NOW - 100},
    ]
    run_list = [
        {"run": "w1", "thread": "T1", "kind": "work", "at": NOW - 600, "end": NOW - 500, "model": "opus", "effort": "high", "spend": 4.0},
        {"run": "rv1", "thread": "T9", "kind": "review", "at": NOW - 350, "end": NOW - 310, "model": "sonnet", "effort": "medium", "spend": 1.5},
        {"run": "rv2", "thread": "T9", "kind": "review", "at": NOW - 150, "end": NOW - 110, "model": "sonnet", "effort": "medium", "spend": 1.0},
        # Future review run AFTER hi must NOT rewrite historical period reviewer group!
        {"run": "rv3", "thread": "T9", "kind": "review", "at": NOW + 500, "end": NOW + 550, "model": "haiku", "effort": "low", "spend": 0.1},
    ]
    p = periods.period(NOW - 1000, NOW, data={"runs": run_list, "decisions": decisions, "events": []})
    assert len(p["reviewers"]) == 1
    assert p["reviewers"][0]["model"] == "sonnet"
    assert p["reviewers"][0]["reviews"] == 2
    assert p["reviewers"][0]["cost"] == 2.5  # NOT 5.0!

    facts = {"at": NOW, "runList": run_list, "runs": {}, "quality": [], "gens": {}, "decisions": decisions,
             "stats": {"events": [], "answers": [], "sizes": {}}, "baselines": {}}
    rev = scorecard.reviews(facts, NOW - 1000, NOW, {"T1"}, {})
    assert rev["reviewMustFixCatchRate"]["numerator"] == 1
    assert rev["reviewMustFixCatchRate"]["denominator"] == 2

    revised = {**decisions[0], "_at": NOW - 250, "passed": True, "must_count": 0}
    decisions.extend([revised, dict(revised)])
    p = periods.period(NOW - 1000, NOW, data={"runs": run_list, "decisions": decisions, "events": []})
    rev = scorecard.reviews(facts, NOW - 1000, NOW, {"T1"}, {})["reviewMustFixCatchRate"]
    assert (p["total"]["reviewsMustFix"], p["total"]["reviews"], p["total"]["reviewConflicts"]) == (0, 2, 1)
    assert (rev["numerator"], rev["denominator"], rev["conflicts"]) == (0, 2, 1)


def test_live_emitters_owner_kpis_and_http_stats_endpoint():
    """End-to-end live HTTP test of /api/stats and /api/stats/tokens covering:
    - All 4 engines (Codex, Claude, Antigravity, Pi)
    - Decisions per thread (all sources) AND Decisions per day (total incl. ORCH/stale)
    - Power of the Swarm (weighted merged PRs + non-PR completed threads, zero double-count)
    - Live firstPassGreenRate (first failure stays 0 even after green rerun)
    - Live costPerCleanMergedPR (mature 7d cohort + hybrid subscription coverage + 24h shifted mature cohort)
    """
    now = time.time()
    usage.LEDGER = DATA / "usage-live.jsonl"
    quality.LEDGER = DATA / "quality-live.jsonl"
    m._first_pass_seen.clear()
    m._first_pass_ledger = ""
    store.state["threads"] = {
        "T1": {"size": "large", "kind": "work", "status": "done", "created": _iso(now - 3 * DAY)},
        "T2": {"size": "medium", "kind": "work", "status": "done", "created": _iso(now - 3 * DAY)},
        "T3": {"size": "small", "kind": "work", "status": "working", "created": _iso(now - 1000)},
    }
    store.state["messages"] = []
    store.state["permissions"] = []

    ledger_rows = [
        {"ev": "start", "run": "r_cl", "thread": "T1", "at": now - 2.5 * DAY, "end": now - 2.4 * DAY, "engine": "claude",
         "where": "local", "model": "claude-opus-5-5", "kind": "work", "tokens": 1000, "cum": False, "spend": 4.0,
         "use": {"claude-opus-5-5": {"in": 800, "cw": 0, "out": 200, "cr": 5000, "usd": 4.0}}},
        {"ev": "start", "run": "r_cx", "thread": "T2", "at": now - 2.2 * DAY, "end": now - 2.1 * DAY, "engine": "codex",
         "where": "cloud", "model": "gpt-6.1-sol", "kind": "work", "tokens": 2000, "cum": False,
         "use": {"gpt-6.1-sol": {"in": 1500, "cw": 0, "out": 500, "cr": 10000, "usd": None}}},
        {"ev": "start", "run": "r_ag", "thread": "T3", "at": now - 900, "end": now - 600, "engine": "antigravity",
         "where": "cloud", "model": "gemini-3-pro", "kind": "work", "tokens": 1500, "cum": False,
         "use": {"gemini-3-pro": {"in": 1000, "cw": 0, "out": 500, "cr": 8000, "usd": None}}},
        {"ev": "start", "run": "r_pi", "thread": "T3", "at": now - 500, "end": now - 300, "engine": "pi",
         "where": "local", "model": "openrouter/deepseek/r1", "kind": "work", "tokens": 500, "cum": False, "spend": 0.05,
         "use": {"openrouter/deepseek/r1": {"in": 400, "cw": 0, "out": 100, "cr": 1000, "usd": 0.05}}},
        {"ev": "call", "kind": "cloud-helper", "engine": "claude", "model": "claude-haiku-5-5", "at": now - 400, "callId": "ch1"},
        {"ev": "call-use", "kind": "cloud-helper", "engine": "claude", "model": "claude-haiku-5-5", "at": now - 399, "callId": "ch1",
         "tokens": 200, "spend": 0.002, "use": {"claude-haiku-5-5": {"in": 150, "cw": 0, "out": 50, "cr": 500, "usd": 0.002}}},
        {"ev": "backfill"}, {"ev": "tokens-filled"}, {"ev": "spend-filled"}, {"ev": "use-filled"}, {"ev": "usage-reconcile-v2"},
    ]
    usage.LEDGER.write_text("".join(json.dumps(r) + "\n" for r in ledger_rows), encoding="utf-8")

    # Live emitters: PR #10 (T1, large=3) passes first-pass green and merges 2 days ago (mature) with $4 API spend
    m.emit_pr_observation("osnova-gmbh/board", 10, thread="T1", info={
        "createdAt": _iso(now - 2.3 * DAY), "headRefOid": "sha10",
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    })
    m.emit_merge_and_allocations("osnova-gmbh/board", 10, thread="T1", commit="m10", merged_at=now - 2 * DAY)
    # A refresh can cover the hotfix horizon within the same clock tick as the original observation.
    m._pending.join()
    rows = (json.loads(line) for line in quality.LEDGER.read_text(encoding="utf-8").splitlines())
    merge = next(row for row in rows if row["metric"] == "merge" and row.get("pr") == 10)
    m.append(quality.LEDGER, {**merge, "hotfixThrough": now - 0.5 * DAY})
    # PR #11 (T3, small=1) fails first pass, then passes on rerun -> firstPassGreenRate must stay 0 for #11!
    m.emit_pr_observation("osnova-gmbh/board", 11, thread="T3", info={
        "createdAt": _iso(now - 800), "headRefOid": "sha11",
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"}],
    })
    m.emit_pr_observation("osnova-gmbh/board", 11, thread="T3", info={
        "createdAt": _iso(now - 800), "headRefOid": "sha11b",
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    })
    m._pending.join()

    # Decisions: T1 ask-user + complete, T2 complete (non-PR completed thread, medium=2), ORCH ask-user
    dec_path = DATA / "decisions.jsonl"
    dec_path.write_text(
        "".join(json.dumps(d) + "\n" for d in [
            {"thread": "T1", "decision": "ask-user", "at": _iso(now - 2.1 * DAY)},
            {"thread": "T1", "decision": "complete", "at": _iso(now - 2.0 * DAY)},
            {"thread": "T2", "decision": "complete", "at": _iso(now - 1.5 * DAY)},
            {"thread": "ORCH", "decision": "ask-user", "at": _iso(now - 1.0 * DAY)},
        ]),
        encoding="utf-8",
    )

    # Exercise the actual permission bridge and Super's decision log before the HTTP snapshot.
    from board import permissions, super_agent

    store.state["threads"]["T3"].update(runId="live", run="running")
    card = {"id": "abcdef123456", "thread": "T3", "run": "live", "tool": "Bash",
            "input": {"command": "cat ~/.ssh/id_rsa"}, "proof_sha256": "0" * 64, "at": store.now()}
    assert permissions.take_request(card) == "card"
    assert permissions.take_request(card) == "again"
    assert super_agent.record_escalation("T1", "Question", "Choose a release", "blocked", "release")
    assert not super_agent.record_escalation("T1", "Question", "Choose a release", "blocked", "release")
    assert super_agent.ingest_orchestrator_message("ORCH", "Owner decision needed", severity="critical")["escalated"]
    assert not super_agent.ingest_orchestrator_message("ORCH", "Routine update", severity="info")["escalated"]

    statscache.build(force=True)

    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as srv:
        worker = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
            headers = {"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
            conn.request("GET", "/api/stats?period=week&scorecard=1", headers=headers)
            resp = conn.getresponse()
            assert resp.status == 200
            body = json.load(resp)

            metrics = body["scorecard"]["current"]["metrics"]
            # Two asks, one permission card and two distinct Super escalations.
            assert abs(metrics["decisionsPerThread"]["value"] - 5 / 3) < 1e-9
            assert metrics["decisionsPerThread"]["decisionsScope"] == {"work": 3, "orch": 1, "stale": 1}
            assert round(metrics["decisionsPerDay"]["value"], 2) == round(5 / 7, 2)
            assert metrics["decisionsPerDay"]["numerator"] == 5
            assert (metrics["decisionsPerDay"]["ownerActions"], metrics["decisionsPerDay"]["openEscalations"]) == (0, 5)
            assert metrics["decisionsPerDay"]["automatedEvents"] == 2
            sources = metrics["decisionsPerDay"]["decisionsBySource"]
            assert sources == metrics["decisionsPerThread"]["decisionsBySource"]
            assert sources["thread"] == sources["permission"] == {
                "count": 1, "perHour": 0.006, "perDay": 0.14, "perThread": 0.33}
            assert sources["super"] == {"count": 3, "perHour": 0.018, "perDay": 0.43, "perThread": 1.0}
            assert sum(row["count"] for row in sources.values()) == 5

            # Power of the Swarm: PR #10 (T1 large=3) + T2 non-PR completion (medium=2) = 5 pts (T1 NOT double counted!)
            pow_m = metrics["powerOfSwarm"]
            assert pow_m["swarmPoints"] == 5
            assert pow_m["value"] == round(5 / 7, 2)
            assert pow_m["components"]["mergedPRs"] == 1
            assert pow_m["components"]["completedThreadsWithoutPR"] == 1
            assert pow_m["prSource"] == "canonical"

            # First-pass green rate: PR #10 passed (1), PR #11 failed first pass (0) -> 0.5
            assert metrics["firstPassGreenRate"]["numerator"] == 1
            assert metrics["firstPassGreenRate"]["denominator"] == 2
            assert metrics["firstPassGreenRate"]["value"] == 0.5

            # Cost per clean merged PR: PR #10 is mature + covered + API priced at $4.00
            cpm = metrics["costPerCleanMergedPR"]
            # the whole metric: a None value says why (a missing allocation, no clean merge, no mature merge)
            assert cpm["value"] == 4.0, cpm
            assert cpm["knownUSD"] == 4.0
            assert cpm["cleanMerges"] == 1

            # All 4 engines rendered in 7d token table + poll helpers separated
            tok7 = body["scorecard"]["tokens"][1]
            engines_seen = {r["engine"] for r in tok7["rows"]}
            assert engines_seen == {"claude", "codex cloud", "antigravity cloud", "pi"}
            assert len(tok7["pollHelpers"]) == 1
            assert tok7["totals"]["knownUSD"] == round(4.0 + 0.05 + 0.002, 6)
        finally:
            conn.close()
            srv.shutdown()
            worker.join()

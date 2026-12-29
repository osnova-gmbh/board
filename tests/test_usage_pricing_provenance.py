"""Usage and pricing provenance: unreported stays unreported, unknown models are never given invented rates, hostile or
truncated logs never crash or go negative, and cumulative snapshots are differenced once.
Pure modules only (board/engines/usage.py, board/engines/pricing.py, board/usage.py re-exports); no network, no clock."""
import json
import math
import os
import pathlib
import sys
import tempfile

import pytest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-usage-provenance-test-")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from board import usage as board_usage
from board.engines import pricing, usage
from board.engines.caps import ANTIGRAVITY, CLAUDE, CODEX, PI

AT = 1_700_000_000.0


def run_log(path: pathlib.Path, lines: list, **kw):
    """Write lines (dicts as JSON, strings verbatim) and read the log back through log_tokens."""
    path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return usage.log_tokens(path, at=AT, **kw)


def count(events: list, **kw) -> dict:
    tc = usage.TokenCount(at=AT, **kw)
    for ev in events:
        tc.see(ev)
    return tc.fields()


# 1. Codex cloud vs local: unreported stays unreported -------------------------------------------------------------

CLOUD = {"type": "board.cloud", "provider": "codex", "session": "cloud-1", "model": "gpt-5"}


def test_codex_cloud_without_counters_is_unreported_not_zero(tmp_path):
    for lines in ([CLOUD], [CLOUD, {"type": "turn.completed", "usage": {}}], [CLOUD, {"type": "result", "subtype": "success"}]):
        got = run_log(tmp_path / "c.jsonl", lines)
        assert got == {"usageStatus": "unreported", "usageReason": "no token counters"}
        assert "tokens" not in got and "spend" not in got and "use" not in got


def test_codex_cloud_zero_placeholder_is_named_as_placeholder(tmp_path):
    zero = {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}}
    got = run_log(tmp_path / "c.jsonl", [CLOUD, zero])
    assert got == {"usageStatus": "unreported", "usageReason": "cloud zero placeholder"}


def test_codex_cloud_with_real_counters_is_reported(tmp_path):
    ev = {"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 30}}
    got = run_log(tmp_path / "c.jsonl", [CLOUD, ev])
    assert got["usageStatus"] == "reported"
    assert got["use"]["gpt-5"]["in"] == 1000 and got["use"]["gpt-5"]["cr"] == 200 and got["use"]["gpt-5"]["out"] == 30


def test_codex_local_without_counters_is_explicitly_unreported(tmp_path):
    empty = {"type": "turn.completed", "usage": {}}
    for lines, kw in (([empty], {"resumed_codex": True}), ([{"type": "board.run", "engine": CODEX, "model": "gpt-5"}, empty], {})):
        got = run_log(tmp_path / "l.jsonl", lines, **kw)
        assert got == {"usageStatus": "unreported", "usageReason": "no token counters"}
    # a log that never identifies itself as Codex stays silent, and an unreported row is skipped by the ledger
    assert run_log(tmp_path / "n.jsonl", [{"type": "turn.completed", "usage": {}}]) == {}
    assert usage.codex_unreported({"usageStatus": "unreported", "engine": CODEX})
    assert usage.resolve_own_runs({"r": {"engine": CODEX, "usageStatus": "unreported", "at": 1.0}})["r"] == (None, None)


@pytest.mark.parametrize("bad", [-5, -0.5, "-5", float("nan"), float("inf"), True, None, "abc", "1.5", [], {}])
def test_reported_rejects_what_count_cannot_read(bad):
    assert pricing.reported(bad) is False
    assert pricing.count(bad) == 0


def test_negative_only_counters_are_not_a_reported_zero_row():
    for usage_block in ({"input_tokens": -5, "output_tokens": -4}, {"inputTokens": "-1", "outputTokens": -1.5}):
        ev = {"type": "turn.completed", "usage": usage_block}
        assert count([ev], engine=CODEX) == {"usageStatus": "unreported", "usageReason": "no token counters"}
        assert count([ev], engine=CODEX, where="cloud")["usageStatus"] == "unreported"
    zero = {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}}
    got = count([zero], engine=CODEX)
    assert got["usageStatus"] == "reported" and got["tokens"] == 0          # a genuine zero stays reported
    assert count([{"type": "turn.completed", "usage": {"input_tokens": "0", "output_tokens": "0"}}], engine=CODEX)["usageStatus"] == "reported"


def test_unreported_rows_are_excluded_from_every_price_and_difference():
    cloud = {"engine": CODEX, "where": "cloud", "tokens": 0, "use": {}}
    explicit = {"engine": CODEX, "usageStatus": "unreported", "tokens": 99, "use": {"m": {"in": 99, "usd": 1.0}}}
    assert usage.codex_unreported(cloud) and usage.codex_unreported(explicit)
    assert usage.price_parts(cloud, None) == {} and usage.price_parts(explicit, explicit["use"]) == {}
    runs = {"a": dict(cloud, at=1.0), "b": dict(explicit, at=2.0),
            "c": {"engine": CODEX, "session": "s", "at": 3.0, "tokens": 10, "cum": False,
                  "use": {"gpt-5": {"in": 10, "cw": 0, "out": 0, "cr": 0, "usd": None}}}}
    own = usage.resolve_own_runs(runs)
    assert own["a"] == (None, None) and own["b"] == (None, None)
    assert own["c"][0] == 10.0


def test_reported_codex_with_unknown_model_has_no_dollars_not_zero_dollars(tmp_path):
    ev = {"type": "board.usage", "engine": CODEX, "model": "gpt-9-nova", "in": 100, "out": 10, "singleCall": True}
    got = run_log(tmp_path / "l.jsonl", [ev])
    row = got["use"]["gpt-9-nova"]
    assert row["usd"] is None and row["priceSource"] == "unpriced"
    assert "spend" not in got and "spendBy" not in got
    assert pricing.known_price({}) is None
    assert board_usage.price_parts({"engine": CODEX, "use": got["use"]}, got["use"]) == {}


# 2. Unknown / future model names -----------------------------------------------------------------------------------

@pytest.mark.parametrize("model", ["", None, "unknown", "claude-9", "gpt-9-nova", "totally/new-model", "o9", 0])
def test_unknown_models_have_no_invented_rate(model):
    assert pricing.estimate(model, 1000, 10, 1000, 1000) is None
    assert pricing.estimate_for(PI, model, 1000, 0, 1000, 0) == (None, "")
    assert pricing.estimate_for("", model, 1000, 0, 1000, 0) == (None, "")
    assert pricing.estimate_for("nonsense-engine", model, 1000, 0, 1000, 0) == (None, "")
    assert pricing.estimate_for(None, model, 1, 1, 1, 1) == (None, "")  # type: ignore[arg-type]


@pytest.mark.parametrize("model", ["", "claude-future-9", None, 7, "gpt-5"])
def test_claude_usage_usd_without_a_known_family_is_none(model):
    assert pricing.usage_usd(model, {"inputTokens": 1000, "outputTokens": 1000}) is None  # type: ignore[arg-type]


def test_codex_future_models_and_tiers_are_unpriced_never_zero():
    for model in ("gpt-7", "gpt-6.4-astra", "", "gpt-6.2-sol-mini"):
        usd, src = pricing.codex_price(model, "priority", AT, (1000, 0, 100, 0), single_call=True)
        assert usd is None or src in (pricing.FALLBACK_SOURCE, "list price")
        if model == "":
            assert src == pricing.FALLBACK_SOURCE
        else:
            assert (usd, src) == (None, "unpriced")
    for tier in ("bogus", "", "ULTRAFAST"):
        assert pricing.codex_price("gpt-6.2-sol", tier, AT, (1000, 0, 100, 0), single_call=True) == (None, "unpriced")
    # a tier the model has no multiplier for
    assert pricing.codex_price("gpt-6.1-terra", "ultrafast", AT, (1000, 0, 100, 0), single_call=True) == (None, "unpriced")


def test_fallback_is_labelled_and_never_counted_as_known_price():
    usd, src = pricing.estimate_for(ANTIGRAVITY, "mystery-model", 1_000_000, 0, 0, 0)
    assert src == pricing.FALLBACK_SOURCE and usd == 1.25
    assert pricing.known_price({src: usd}) is None
    assert pricing.known_price({src: usd, "list price": 2.0}) == 2.0
    assert pricing.price_source(CODEX, "gpt-6.2-sol", {"usd": None}) == "unpriced"
    assert pricing.price_source(CODEX, "gpt-6.2-sol", {"usd": 0.0, "priceSource": "list price"}) == "list price"


def test_ultrafast_promo_boundary_is_exact():
    base = (1000, 0, 0, 0)
    before, _ = pricing.codex_price("gpt-6.2-sol", "ultrafast", pricing.ULTRAFAST_PROMO_END - 1, base, single_call=True)
    after, _ = pricing.codex_price("gpt-6.2-sol", "ultrafast", pricing.ULTRAFAST_PROMO_END, base, single_call=True)
    assert after == pytest.approx(2 * before)
    # no timestamp at all: the promo cannot be claimed
    assert pricing.codex_price("gpt-6.2-sol", "ultrafast", 0, base, single_call=True)[1] == "unpriced"


def test_long_context_threshold_is_exclusive_of_272k():
    at_limit = pricing.codex_price("gpt-6.2-sol", "normal", AT, (272_000, 0, 1000, 0), single_call=True)[0]
    over = pricing.codex_price("gpt-6.2-sol", "normal", AT, (272_001, 0, 1000, 0), single_call=True)[0]
    assert at_limit == pytest.approx((272_000 * 2.0 + 1000 * 10.0) / 1e6)
    assert over == pytest.approx((272_001 * 4.0 + 1000 * 15.0) / 1e6)


# 2b. Hostile numbers: no crash, no negative, no fabricated dollars -------------------------------------------------

BAD = [True, False, None, "abc", "", "-5", -5, -0.5, float("nan"), float("inf"), float("-inf"), [], {}, [1], "1e9x"]


@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_count_never_raises_or_goes_negative(bad):
    n = pricing.count(bad)
    assert isinstance(n, int) and n == 0


def test_count_accepts_honest_values():
    assert [pricing.count(v) for v in (7, 7.9, "7", " 7 ", 0)] == [7, 7, 7, 7, 0]
    assert pricing.reported(0) and pricing.reported("12") and not pricing.reported(None) and not pricing.reported(True)
    assert not pricing.reported(float("nan")) and not pricing.reported("x")


@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_estimates_survive_hostile_counters(bad):
    for usd in (pricing.estimate("gpt-5", bad, bad, bad, bad), pricing.estimate_for(ANTIGRAVITY, "gemini-4-x", bad, bad, bad, bad)[0],
                pricing.codex_price("gpt-6.2-sol", "normal", AT, (bad, bad, bad, bad), single_call=True)[0]):
        assert usd is None or (usd >= 0 and math.isfinite(usd))
    got = pricing.usage_usd("claude-opus-5", {"inputTokens": bad, "outputTokens": bad, "cacheReadInputTokens": bad,
                                              "cacheCreationInputTokens": bad, "cacheCreationEphemeral1hInputTokens": bad})
    assert got is not None and got >= 0 and math.isfinite(got)


def test_claude_cost_usd_must_be_a_real_nonnegative_price():
    tokens = {"inputTokens": 1_000_000}
    expected = pricing.CLAUDE_PRICES["opus"]["in"]
    for bad in (-1.0, float("nan"), float("inf"), True, "3"):
        assert pricing.usage_usd("claude-opus-5", {"costUSD": bad, **tokens}) == pytest.approx(expected)
    assert pricing.usage_usd("claude-opus-5", {"costUSD": 0, **tokens}) == 0.0           # an honest zero stays zero
    assert pricing.usage_usd("claude-opus-5", {"costUSD": 1.5}) == 1.5
    assert pricing.usage_usd("brand-new", {"costUSD": -1, **tokens}) is None


def test_one_hour_cache_write_share_cannot_exceed_all_writes():
    over = pricing.usage_usd("claude-opus-5", {"cacheCreationInputTokens": 10, "cacheCreationEphemeral1hInputTokens": 1000})
    capped = pricing.usage_usd("claude-opus-5", {"cacheCreationInputTokens": 10, "cacheCreationEphemeral1hInputTokens": 10})
    assert over == capped and over is not None and over >= 0


def test_usd_by_model_ignores_junk_entries():
    mu = {"claude-opus-5": {"inputTokens": 1_000_000}, "bad": "x", "claude-future": {"inputTokens": 5}, "sonnet": [1]}
    assert pricing.usd_by_model(mu) == {"claude-opus-5": pytest.approx(4.0)}
    assert pricing.usd_by_model(None) == {} and pricing.usd_by_model([1]) == {}


# 3. Malformed, truncated and mixed JSONL ---------------------------------------------------------------------------

HOSTILE_EVENTS = [
    {"type": "board.usage", "engine": CODEX, "model": "gpt-5", "in": "abc", "out": 1},
    {"type": "board.usage", "engine": CODEX, "model": "gpt-5", "in": -5, "out": -7, "cr": -3, "cw": -1, "re": -2},
    {"type": "board.usage", "model": "gpt-5", "in": float("nan"), "out": None, "usd": float("nan")},
    {"type": "board.usage", "model": "gpt-5", "in": 5, "usd": -3.0},
    {"type": "turn.completed", "usage": {"input_tokens": "x", "output_tokens": [1]}},
    {"type": "turn.completed", "usage": {"input_tokens": -10, "output_tokens": -4}},
    {"type": "turn.completed", "turn": {"usage": {"inputTokens": 5, "cachedInputTokens": 50}}},
    {"type": "result", "usage": {"input_tokens": 5, "output_tokens": float("nan")}, "model": "claude-opus-5"},
    {"type": "result", "usage": {"input_tokens": -5, "output_tokens": 3}, "model": "claude-opus-5"},
    {"type": "result", "modelUsage": {"claude-opus-5": {"inputTokens": "x", "outputTokens": -1}}, "usage": {"input_tokens": "x"}},
    {"type": "result", "modelUsage": {"claude-opus-5": {"inputTokens": 3}}, "model_usage_since_last_result": {"m": {"inputTokens": -3, "costUSD": -1}}},
    {"type": "result", "board_usage": {"turn": {"claude-opus-5": ["a", None, -1, float("nan")], "m": [1], "x": "y"}, "cost_by_model": {"claude-opus-5": -2},
                                       "unpriced": ["m"]}},
    {"type": "message_end", "message": {"role": "assistant", "provider": "p", "model": "m", "usage": {"input": "x", "cost": {"total": float("nan")}}}},
    {"type": "message_end", "message": {"role": "assistant", "usage": {"input": -1, "output": 2, "cost": {"total": -4}}}},
    {"type": "token_count", "info": {"total_token_usage": {"input_tokens": True, "output_tokens": "9"}}},
]


@pytest.mark.parametrize("kw", [{}, {"engine": CODEX}, {"engine": ANTIGRAVITY}, {"resumed_codex": True}, {"fresh": True}, {"engine": CODEX, "where": "cloud"}],
                         ids=lambda k: ",".join(f"{a}={b}" for a, b in k.items()) or "default")
def test_hostile_events_never_crash_or_go_negative(kw):
    for ev in HOSTILE_EVENTS:
        got = count([ev], **kw)
        _assert_clean(got)
    _assert_clean(count(HOSTILE_EVENTS, **kw))


def _assert_clean(got: dict) -> None:
    assert isinstance(got, dict)
    if "tokens" in got:
        assert got["tokens"] >= 0
    for key in ("spend", "processedTokens"):
        if key in got and got[key] is not None:
            assert got[key] >= 0 and math.isfinite(got[key])
    for row in (got.get("use") or {}).values():
        for k in ("in", "cw", "out", "cr", "re"):
            assert row.get(k, 0) >= 0
        assert row["usd"] is None or (row["usd"] >= 0 and math.isfinite(row["usd"]))
    for v in (got.get("spendBy") or {}).values():
        assert v >= 0 and math.isfinite(v)


def test_junk_only_counters_are_not_a_reported_zero_row():
    junk = {"type": "turn.completed", "usage": {"input_tokens": "x", "output_tokens": None}}
    assert count([junk], engine=CODEX) == {"usageStatus": "unreported", "usageReason": "no token counters"}
    assert count([junk], engine=CODEX, where="cloud") == {"usageStatus": "unreported", "usageReason": "cloud zero placeholder"}
    honest_zero = {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}}
    assert count([honest_zero], engine=CODEX)["usageStatus"] == "reported"      # a local run that reported 0 says so


def test_log_tokens_skips_truncated_garbled_and_foreign_lines(tmp_path):
    good = {"type": "board.usage", "engine": CODEX, "model": "gpt-5", "in": 100, "out": 10, "cr": 50, "singleCall": True, "usageEventId": "e1"}
    lines = [
        '{"type": "board.usage", "engine": "codex", "in": 99999, "out"',          # truncated mid-object
        "not json but mentions board.usage and modelUsage",
        "[1, 2, 3] \"usage\"", "42 \"usage\"", "null \"board.usage\"", '"usage"',
        "\x00\x00 turn.completed",
        good,
        '{"type": "board.usage", "engine": "codex", "in": 7',                       # final line cut by a crash
    ]
    got = run_log(tmp_path / "t.jsonl", lines)
    assert got["use"]["gpt-5"]["in"] == 100 and got["use"]["gpt-5"]["out"] == 10 and got["tokens"] == 110
    # no service tier was declared, so even a known model is unpriced rather than guessed at the normal tier
    assert got["use"]["gpt-5"]["usd"] is None and got["use"]["gpt-5"]["priceSource"] == "unpriced"
    tiered = run_log(tmp_path / "u.jsonl", [{"type": "board.run", "engine": CODEX, "model": "gpt-5", "serviceTier": "normal"}, good])
    assert tiered["use"]["gpt-5"]["priceSource"] == "list price" and tiered["use"]["gpt-5"]["usd"] > 0


def test_log_tokens_tolerates_binary_and_missing_files(tmp_path):
    p = tmp_path / "b.jsonl"
    p.write_bytes(b"\xff\xfe\x00 turn.completed \xc3\x28\n" + json.dumps({"type": "board.usage", "model": "gpt-5", "in": 3, "usd": None}).encode())
    assert usage.log_tokens(p, at=AT)["tokens"] == 3
    assert usage.log_tokens(tmp_path / "missing.jsonl") == {}
    assert usage.log_tokens(tmp_path, at=AT) == {}                    # a directory is no log
    (tmp_path / "empty.jsonl").write_text("")
    assert usage.log_tokens(tmp_path / "empty.jsonl") == {}


def test_duplicate_usage_event_ids_count_once():
    ev = {"type": "board.usage", "engine": CODEX, "model": "gpt-5", "in": 100, "out": 10, "usageEventId": "u1", "singleCall": True}
    other = dict(ev, usageEventId="u2")
    assert count([ev, ev, ev])["tokens"] == 110
    assert count([ev, other, ev, other])["tokens"] == 220
    assert count([dict(ev, usageEventId=None), dict(ev, usageEventId=None)])["tokens"] == 220     # no id: no dedupe claim


def test_mixed_engine_log_attributes_by_declared_engine(tmp_path):
    lines = [
        {"type": "board.run", "engine": CODEX, "model": "gpt-5", "serviceTier": "normal"},
        {"type": "system", "subtype": "init", "model": "claude-opus-5"},
        {"type": "board.usage", "model": "gpt-5", "in": 1000, "out": 100, "cr": 500, "singleCall": True},
        {"type": "result", "modelUsage": {"claude-opus-5": {"inputTokens": 10, "outputTokens": 5, "costUSD": 0.5}}, "num_turns": 2},
    ]
    codex = run_log(tmp_path / "x.jsonl", lines[:1] + lines[2:3])
    assert codex["usageStatus"] == "reported" and codex["use"]["gpt-5"]["in"] == 1000
    assert codex["use"]["gpt-5"]["usd"] == pytest.approx((1000 * 1.25 + 100 * 10 + 500 * 0.125) / 1e6, abs=1e-6)
    # a Claude result inside a Codex log carries a running total: it is reported as such, never mixed into the Codex rows
    got = run_log(tmp_path / "m.jsonl", lines)
    assert "usageStatus" not in got and got["cum"] is True and got["tokens"] == 15 and got["spend"] == 0.5
    _assert_clean(got)
    claude = run_log(tmp_path / "c.jsonl", lines[1:2] + lines[3:])
    assert claude["tokens"] == 15 and claude["spend"] == 0.5 and "usageStatus" not in claude and claude["agentTurns"] == 2


def test_head_facts_survives_garbage_and_picks_the_declared_engine(tmp_path):
    p = tmp_path / "h.jsonl"
    p.write_text("\n".join(["{trunc", "[]", "7", json.dumps({"type": "board.run", "engine": CODEX, "model": "gpt-5", "serviceTier": "priority"})]))
    assert usage.head_facts(p) == {"engine": CODEX, "model": "gpt-5", "serviceTier": "priority"}
    assert usage.head_facts(tmp_path / "nope.jsonl") == {}


def test_inspect_codex_log_ignores_malformed_numbers(tmp_path):
    p = tmp_path / "i.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "board.usage", "in": "x", "out": None},
        {"type": "board.usage", "in": -10, "cw": -1, "out": 5},
        {"type": "turn.completed", "usage": {}},
    ]))
    assert usage.inspect_codex_log(p) == (True, True, False, "t1")


# 3b. Cumulative vs per-turn delta accounting -----------------------------------------------------------------------

def row(i, o, cr=0, usd=None, model="gpt-5"):
    return {"in": i, "cw": 0, "out": o, "cr": cr, "usd": usd, "model": model}


def cum_run(at, use, session="s1", **kw):
    return {"engine": CODEX, "session": session, "at": at, "cum": True, "tokens": sum(u["in"] + u["out"] for u in use.values()), "use": use, **kw}


def test_cumulative_snapshots_are_differenced_exactly_once():
    runs = {"r1": cum_run(1, {"gpt-5": row(100, 10)}), "r2": cum_run(2, {"gpt-5": row(250, 40)}), "r3": cum_run(3, {"gpt-5": row(250, 40)})}
    own = usage.resolve_own_runs(runs)
    assert [own[r][0] for r in ("r1", "r2", "r3")] == [110.0, 180.0, 0.0]
    assert sum(own[r][0] for r in runs) == 290.0 == usage.primary_tokens(runs["r3"]["use"])


def test_session_reset_or_compaction_restarts_the_baseline_without_negatives():
    runs = {"r1": cum_run(1, {"gpt-5": row(1000, 100)}), "r2": cum_run(2, {"gpt-5": row(50, 5)}), "r3": cum_run(3, {"gpt-5": row(80, 10)})}
    own = usage.resolve_own_runs(runs)
    assert own["r2"][0] == 55.0 and own["r3"][0] == 35.0
    for tok, use in own.values():
        assert tok >= 0 and all(u[k] >= 0 for u in use.values() for k in ("in", "cw", "out", "cr"))


def test_a_small_dip_below_the_baseline_never_yields_negative_counters():
    # 3% lower primary total than before is inside the 5% tolerance: still differenced, clamped at zero per field
    runs = {"r1": cum_run(1, {"gpt-5": row(1000, 0, cr=500)}), "r2": cum_run(2, {"gpt-5": row(980, 0, cr=100)})}
    own = usage.resolve_own_runs(runs)
    assert own["r2"][1]["gpt-5"] == {"in": 0, "cw": 0, "out": 0, "cr": 0, "usd": None}
    assert own["r2"][0] == 0.0


def test_runs_sort_by_start_time_and_streams_stay_separate():
    runs = {"late": cum_run(5, {"gpt-5": row(300, 0)}), "early": cum_run(1, {"gpt-5": row(100, 0)}),
            "other": cum_run(2, {"gpt-5": row(900, 0)}, session="s2"),
            "claude": {"engine": CLAUDE, "session": "s1", "at": 3, "cum": True, "tokens": 77, "use": {"opus": row(77, 0, model="opus")}}}
    own = usage.resolve_own_runs(runs)
    assert (own["early"][0], own["late"][0], own["other"][0], own["claude"][0]) == (100.0, 200.0, 900.0, 77.0)


def test_first_turn_seeds_baseline_so_a_resumed_snapshot_is_not_double_counted():
    first = {"engine": CODEX, "session": "s1", "at": 1, "cum": False, "tokens": 110, "use": {"gpt-5": row(100, 10)}}
    second = cum_run(2, {"gpt-5": row(180, 30)})
    own = usage.resolve_own_runs({"a": first, "b": second})
    assert own["a"][0] == 110.0 and own["b"][0] == 100.0      # (180 + 30) - (100 + 10)


def test_reviews_never_enter_or_move_a_session_baseline():
    review = {"engine": CODEX, "session": "s1", "at": 1.5, "cum": True, "kind": "review", "tokens": 5000, "use": {"gpt-5": row(5000, 0)}}
    runs = {"a": cum_run(1, {"gpt-5": row(100, 0)}), "rev": review, "b": cum_run(2, {"gpt-5": row(160, 0)})}
    own = usage.resolve_own_runs(runs)
    assert own["a"][0] == 100.0 and own["b"][0] == 60.0 and own["rev"][0] == 5000.0


def test_token_only_cumulative_rows_difference_and_reset():
    runs = {"a": {"engine": CODEX, "session": "s", "at": 1, "cum": True, "tokens": 100},
            "b": {"engine": CODEX, "session": "s", "at": 2, "cum": True, "tokens": 160},
            "c": {"engine": CODEX, "session": "s", "at": 3, "cum": True, "tokens": 20},
            "d": {"engine": CODEX, "session": "s", "at": 4, "cum": True, "tokens": None}}
    own = usage.resolve_own_runs(runs)
    assert [own[k][0] for k in "abcd"] == [100.0, 60.0, 20.0, None]


def test_difference_use_clamps_and_does_not_invent_dollars():
    raw = {"gpt-5": {"in": 50, "cw": 0, "out": 5, "cr": 0, "usd": 0.5}}
    prev = {"gpt-5": {"in": 80, "cw": 0, "out": 1, "cr": 0, "usd": 0.9}}
    got = usage.difference_use(raw, prev, CODEX)["gpt-5"]
    assert got["in"] == 0 and got["out"] == 4 and got["usd"] == 0.0
    # junk in a persisted ledger row neither crashes nor goes negative
    junk = usage.difference_use({"m": {"in": "x", "out": None, "cr": -4, "usd": "no"}, "skip": "str"}, {"m": {"in": [], "out": "z"}}, CODEX)
    assert junk == {"m": {"in": 0, "cw": 0, "out": 0, "cr": 0, "usd": None}}
    # an unnamed first snapshot names its model later: the single model pair is still differenced
    named = usage.difference_use({"gpt-5": {"in": 30, "out": 0}}, {"": {"in": 10, "out": 0}}, CODEX)["gpt-5"]
    assert named["in"] == 20


def test_session_delta_books_only_this_runs_share_and_keeps_raw_counters():
    prior = {"sessionUse": {"gpt-5": row(100, 10, usd=0.1)}, "use": {}}
    raw = {"engine": CODEX, "use": {"gpt-5": row(150, 30, usd=0.3)}}
    d = usage.session_delta(raw, prior)
    assert d["tokens"] == 70 and d["cum"] is False and d["sessionUse"] == raw["use"]
    assert d["spend"] == pytest.approx(0.2) and d["processedTokens"] == 70
    reset = usage.session_delta({"engine": CODEX, "use": {"gpt-5": row(5, 1, usd=0.01)}}, prior)
    assert reset["tokens"] == 6
    fresh = usage.session_delta(raw, None)
    assert fresh["tokens"] == 180
    unpriced = usage.session_delta({"engine": CODEX, "use": {"gpt-5": row(5, 1)}}, None)
    assert unpriced["spend"] is None and unpriced["spendBy"] == {}


def test_turn_snapshots_in_one_log_replace_rather_than_stack():
    snaps = [{"type": "turn.completed", "session": "s", "usage": {"input_tokens": n, "output_tokens": n // 10}} for n in (100, 300, 600)]
    got = count(snaps, engine=CODEX, model="gpt-5")
    assert got["cum"] is True and got["tokens"] == 600 + 60 and got["session"] == "s"
    assert got["use"]["gpt-5"]["in"] == 600


def test_runner_deltas_win_over_a_redundant_stream_snapshot():
    snap = {"type": "turn.completed", "session": "s", "usage": {"input_tokens": 900, "output_tokens": 90}}
    d1 = {"type": "board.usage", "engine": CODEX, "model": "gpt-5", "in": 400, "out": 40, "singleCall": True, "usageEventId": "a"}
    d2 = dict(d1, usageEventId="b")
    got = count([snap, d1, d2, snap], engine=CODEX, model="gpt-5")
    assert got["cum"] is False and got["tokens"] == 880            # two deltas, the snapshots add nothing


def test_cumulative_runner_line_replaces_earlier_totals():
    lines = [{"type": "board.usage", "engine": CODEX, "model": "gpt-5", "scope": "session", "session": "s", "in": n, "out": 1} for n in (10, 40, 90)]
    got = count(lines, engine=CODEX)
    assert got["cum"] is True and got["use"]["gpt-5"]["in"] == 90 and got["use"]["gpt-5"]["out"] == 1
    assert got["session"] == "s"


def test_board_usage_module_reexports_the_same_functions():
    for name in ("TokenCount", "codex_unreported", "price_parts", "log_tokens", "resolve_own_runs"):
        assert getattr(board_usage, name) is getattr(usage, name), name
    assert board_usage._session_delta is usage.session_delta and board_usage._difference is usage.difference_use

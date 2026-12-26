"""Cost per clean merged PR on real ledgers: the 24-hour revert/hotfix check against a real `gh` executable on PATH,
engine-default prices for Codex and Antigravity runs whose model has no price, Antigravity's running session totals
counted once, and first-pass green seen on an open pull request.

Each test runs on its own BOARD_DATA; GitHub is a real `gh` script that answers from fixture files.
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import tempfile
import time

DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-cost-horizon-"))
os.environ["BOARD_DATA"] = str(DATA)
HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in list(sys.modules):
    if _name == "board" or _name.startswith("board."):
        del sys.modules[_name]

from board import config, ghcalls, hotfixsweep, measurements as m, pricing, quality, usage
from board.runners import steer_runner
from test_structural_watchdog import _init_git_repo, _make_gh_fixture, _run_isolated

assert config.DATA == DATA, "tests must isolate BOARD_DATA"
DAY = 86400.0
REPO = "osnova-gmbh/board"
OTHER = "osnova-gmbh/other"


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


GH = """
import json, os, pathlib, sys, time
args = sys.argv[1:]
if args[:2] == ["api", "rate_limit"]:
    r = {"remaining": 4500, "limit": 5000, "reset": int(time.time()) + 3600}
    print(json.dumps({"resources": {"core": r, "graphql": r}}))
    raise SystemExit(0)
if args[:2] == ["pr", "list"]:
    repo = args[args.index("-R") + 1]
    d = pathlib.Path(os.environ["GH_FIXTURES"])
    with (d / "calls.log").open("a", encoding="utf-8") as f:
        f.write(" ".join(args) + "\\n")
    answer = d / (repo.replace("/", "__") + ".json")
    if not answer.exists():
        sys.stderr.write("GraphQL: Could not resolve to a Repository\\n")
        raise SystemExit(1)
    search = args[args.index("--search") + 1]
    first, _, last = search.removeprefix("merged:").partition("..")
    # GitHub search's merged:A..B is inclusive UTC days
    items = [p for p in json.loads(answer.read_text(encoding="utf-8")) if first <= p["mergedAt"][:10] <= last]
    print(json.dumps(items))
    raise SystemExit(0)
raise SystemExit(1)
"""


def _ledger_rows() -> list[dict]:
    rows = [json.loads(x) for x in quality.LEDGER.read_text(encoding="utf-8").splitlines() if x.strip()]
    return m.unique(rows)


def test_hotfix_sweep_checks_24h_and_gives_cost_per_clean_pr_a_value(tmp_path, monkeypatch):
    now = time.time()
    fixtures = tmp_path / "gh"
    fixtures.mkdir()
    _make_gh_fixture(tmp_path / "bin", GH)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("GH_FIXTURES", str(fixtures))
    ghcalls.reset()
    monkeypatch.setattr(usage, "LEDGER", DATA / "usage-horizon.jsonl")
    monkeypatch.setattr(quality, "LEDGER", DATA / "quality-horizon.jsonl")

    t10, t20, t30, t40 = now - 2 * DAY, now - 2 * DAY + 100, now - 0.5 * DAY, now - 1.5 * DAY
    codex_use = {"in": 60_000, "cw": 0, "out": 8_000, "cr": 400_000, "usd": None}
    runs = [
        {"ev": "start", "run": "r10", "thread": "T10", "at": t10 - 3600, "end": t10 - 600, "engine": "claude",
         "where": "local", "model": "claude-opus-5-5", "kind": "work", "tokens": 1000, "cum": False, "spend": 2.0,
         "use": {"claude-opus-5-5": {"in": 800, "cw": 0, "out": 200, "cr": 5000, "usd": 2.0}}},
        # a resumed Codex run whose model key is empty: no price of its own
        {"ev": "start", "run": "r20", "thread": "T20", "at": t20 - 3600, "end": t20 - 600, "engine": "codex",
         "where": "local", "model": "", "kind": "work", "tokens": 68_000, "cum": False, "use": {"": dict(codex_use)}},
        {"ev": "start", "run": "r40", "thread": "T40", "at": t40 - 3600, "end": t40 - 600, "engine": "claude",
         "where": "local", "model": "claude-sonnet-5-5", "kind": "work", "tokens": 500, "cum": False, "spend": 1.0,
         "use": {"claude-sonnet-5-5": {"in": 400, "cw": 0, "out": 100, "cr": 900, "usd": 1.0}}},
        {"ev": "backfill"}, {"ev": "tokens-filled"}, {"ev": "spend-filled"}, {"ev": "use-filled"}, {"ev": "usage-reconcile-v2"},
    ]
    usage.LEDGER.write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    m.emit_merge_and_allocations(REPO, 10, thread="T10", commit="a" * 40, merged_at=t10)
    m.emit_merge_and_allocations(REPO, 20, thread="T20", commit="b" * 40, merged_at=t20)
    m.emit_merge_and_allocations(REPO, 30, thread="T30", commit="c" * 40, merged_at=t30)
    m.emit_merge_and_allocations(OTHER, 40, thread="T40", commit="d" * 40, merged_at=t40)
    m._pending.join()

    # An unpriced run stays unpriced when its cost is allocated to delivery.
    alloc = next(r for r in _ledger_rows() if r["metric"] == "allocation" and r["callId"] == "run:r20")
    assert alloc.get("usd") is None and alloc["basis"] == "subscription_unpriced", alloc
    assert alloc["priceSource"] == "unpriced", alloc

    (fixtures / "osnova-gmbh__board.json").write_text(json.dumps([
        {"number": 12, "title": 'Revert "Stats: cost per clean PR"', "body": "Reverts osnova-gmbh/board#10",
         "headRefName": "revert-10-stats", "mergedAt": _iso(t10 + 3 * 3600)},
        {"number": 13, "title": "Docs follow-up", "body": "Explains #20", "headRefName": "docs/x", "mergedAt": _iso(t20 + 3600)},
        {"number": 14, "title": "Revert late", "body": "Reverts osnova-gmbh/board#20", "headRefName": "revert-20",
         "mergedAt": _iso(t20 + 30 * 3600)},
        {"number": 20, "title": "Revert #20 itself", "body": "#20", "headRefName": "x", "mergedAt": _iso(t20)},
    ]), encoding="utf-8")

    report = hotfixsweep.sweep(now)
    m._pending.join()
    # #10, #20 and #40 are due; #30 is under 24 hours old; the other repository did not answer
    assert report == {"due": 3, "checked": 2, "hotfixes": 1, "unanswered": 1}, report
    rows = _ledger_rows()
    merges = {(r["repo"], r["pr"]): r for r in rows if r["metric"] == "merge"}
    assert merges[(REPO, 10)]["hotfixThrough"] == t10 + DAY
    assert merges[(REPO, 20)]["hotfixThrough"] == t20 + DAY
    assert merges[(REPO, 10)]["thread"] == "T10" and merges[(REPO, 10)]["allocationComplete"] is True
    assert "hotfixThrough" not in merges[(REPO, 30)] and "hotfixThrough" not in merges[(OTHER, 40)]
    hot = [r for r in rows if r["metric"] == "hotfix"]
    assert [(r["pr"], r["byPr"], r["kind"], r["confirmed"]) for r in hot] == [(10, 12, "revert", True)], hot
    d = m.delivery(rows, now - 7 * DAY, now, now)
    rate = d["revertOrHotfix24hRate"]
    assert (rate["numerator"], rate["denominator"]) == (1, 2), rate
    cost = d["costPerCleanMergedPR"]
    assert (cost["cleanMerges"], cost["unpricedAllocations"], cost["coverage"]["missing"]) == (1, 1, 2)

    # GitHub answers for the other repository on the next sweep: every mature merge is checked and priced
    (fixtures / "osnova-gmbh__other.json").write_text("[]", encoding="utf-8")
    assert hotfixsweep.sweep(now) == {"due": 1, "checked": 1, "hotfixes": 0, "unanswered": 0}
    m._pending.join()
    rows = _ledger_rows()
    cost = m.delivery(rows, now - 7 * DAY, now, now)["costPerCleanMergedPR"]
    assert cost["cleanMerges"] == 2 and cost["coverage"]["missing"] == 1, cost
    assert cost["value"] == 1.5 and cost["knownCleanWorkCostPerCleanMerge"] == 0.5, cost
    # a third sweep has nothing left to ask GitHub
    calls = (fixtures / "calls.log").read_text(encoding="utf-8").splitlines()
    assert hotfixsweep.sweep(now) == {"due": 0, "checked": 0, "hotfixes": 0, "unanswered": 0}
    assert (fixtures / "calls.log").read_text(encoding="utf-8").splitlines() == calls
    assert all("--state merged" in c and "..*" not in c for c in calls), calls


def test_hotfix_sweep_reads_a_backlog_in_bounded_windows(tmp_path, monkeypatch):
    """A backlog of due merges over many days is read in small search windows, not one search since the oldest."""
    now = time.time()
    fixtures = tmp_path / "gh"
    fixtures.mkdir()
    _make_gh_fixture(tmp_path / "bin", GH)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("GH_FIXTURES", str(fixtures))
    ghcalls.reset()
    monkeypatch.setattr(quality, "LEDGER", tmp_path / "quality-backlog.jsonl")
    ats = {100 + d: now - d * DAY for d in range(2, 12)}       # one merge a day, from 2 to 11 days ago
    for pr, at in ats.items():
        m.emit_merge_and_allocations(REPO, pr, thread=f"T{pr}", commit=f"{pr:040d}", merged_at=at)
    m._pending.join()
    (fixtures / "osnova-gmbh__board.json").write_text(json.dumps([
        {"number": 200, "title": "Revert six days ago", "body": "Reverts osnova-gmbh/board#106", "headRefName": "revert-106",
         "mergedAt": _iso(ats[106] + 3600)},
        {"number": 201, "title": "Hotfix nine", "body": "Fixes #109", "headRefName": "hotfix/109", "mergedAt": _iso(ats[109] + 7200)},
    ]), encoding="utf-8")

    report = hotfixsweep.sweep(now)
    m._pending.join()
    assert report == {"due": 10, "checked": 10, "hotfixes": 2, "unanswered": 0}, report
    calls = (fixtures / "calls.log").read_text(encoding="utf-8").splitlines()
    spans = []
    for c in calls:
        first, _, last = c.split("--search merged:")[1].split()[0].partition("..")
        spans.append((time.mktime(time.strptime(last, "%Y-%m-%d")) - time.mktime(time.strptime(first, "%Y-%m-%d"))) / DAY)
    assert len(calls) == 5 and all(s <= 3 for s in spans), (calls, spans)
    hot = sorted((r["pr"], r["byPr"], r["kind"]) for r in _ledger_rows() if r["metric"] == "hotfix")
    assert hot == [(106, 200, "revert"), (109, 201, "hotfix")], hot


def test_resumed_codex_run_without_a_model_gets_the_default_price():
    tc = usage.TokenCount(resumed_codex=True)
    tc.see({"type": "turn.completed", "usage": {"input_tokens": 100_000, "cached_input_tokens": 40_000, "output_tokens": 5_000}})
    got = tc.fields()
    want = pricing.estimate("gpt-5", 60_000, 0, 5_000, 40_000)
    assert got["use"][""]["usd"] == want and got["spend"] == want, got
    assert got["use"][""]["priceSource"] == pricing.FALLBACK_SOURCE
    assert usage.known_price(usage.price_parts({"engine": "codex"}, got["use"])) is None
    # a Claude run is never priced as Codex
    assert usage.TokenCount().engine() == ""
    assert pricing.estimate_for("claude", "", 1, 0, 1, 0) == (None, "")
    assert pricing.estimate_for("codex", "gpt-5-mini", 1_000_000, 0, 0, 0) == (0.25, "list price")


class _Proc:
    def __init__(self):
        self.stdin = io.StringIO()


def test_steered_antigravity_turns_report_running_totals_counted_once():
    """agy's result.usage is the conversation's running total: three steered turns must cost the last total, not the sum."""
    a = steer_runner.AgyAdapter(_Proc())
    a.sent = 3
    out, sys.stdout = sys.stdout, io.StringIO()
    try:
        a.on_line(json.dumps({"event": "init", "init": {"conversation_id": "conv-1", "model": "gemini-3-pro"}}))
        for total in (10_000, 25_000, 45_000):
            a.on_line(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": f"done {total}", "usage": {
                "input_tokens": total, "cache_read_tokens": total * 2, "output_tokens": total // 10, "thinking_tokens": 100}}}))
        lines = [json.loads(x) for x in sys.stdout.getvalue().splitlines()]
    finally:
        sys.stdout = out
    turns = [x for x in lines if x.get("type") == "turn.completed"]
    assert len(turns) == 3 and all(t["cumulative"] is True and t["session"] == "conv-1" for t in turns), turns
    # read as the board reads a log, also without the board.session line (a log read from an offset after a restart)
    for with_session in (True, False):
        tc = usage.TokenCount()
        for ev in lines:
            if with_session or ev.get("type") != "board.session":
                tc.see(ev)
        got = tc.fields()
        assert got["cum"] is True and got["session"] == "conv-1", got
        (use,) = got["use"].values()
        assert (use["in"], use["cr"], use["out"]) == (45_000, 90_000, 4_600), use


def test_watchdog_records_first_pass_on_an_open_pull_request(tmp_path):
    """The first complete check run of an open pull request is its first-pass verdict, red included."""
    data, bin_dir, repo_dir = tmp_path / "data", tmp_path / "bin", tmp_path / "repo"
    _init_git_repo(repo_dir, "https://github.com/osnova-gmbh/watchdog-demo.git")
    _make_gh_fixture(bin_dir, """
        import json, sys, time
        args = sys.argv[1:]
        if args[:2] == ["api", "rate_limit"]:
            r = {"remaining": 4500, "limit": 5000, "reset": int(time.time()) + 3600}
            print(json.dumps({"resources": {"core": r, "graphql": r}}))
            raise SystemExit(0)
        if args[:3] == ["pr", "view", "43"]:
            print(json.dumps({"number": 43, "state": "OPEN", "headRefOid": "4" * 40, "headRefName": "feat/t3",
                              "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
                              "mergeable": "MERGEABLE", "mergeStateStatus": "UNSTABLE", "createdAt": "2026-12-16T09:00:00Z",
                              "url": "https://github.com/osnova-gmbh/watchdog-demo/pull/43", "comments": [],
                              "statusCheckRollup": [{"name": "tests", "status": "COMPLETED", "conclusion": "FAILURE"},
                                                    {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}]}))
            raise SystemExit(0)
        raise SystemExit(1)
    """)
    _run_isolated(data, """
        import json, os, time
        from board import measurements, quality, store, watchdog
        now = time.time()
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        store.state.clear()
        store.state.update(threads={
            "ORCH": {"id": "ORCH", "title": "orch", "status": "done", "run": "idle", "driver": "board"},
            "T3": {"id": "T3", "episodeId": "ep-t3-open-pr", "title": "open pr", "cwd": os.environ["WD_REPO_DIR"], "driver": "board", "status": "need",
                   "run": "idle", "updated": old, "done": "Opened https://github.com/osnova-gmbh/watchdog-demo/pull/43"},
        }, messages=[{"id": "m3", "thread": "T3", "state": "answered", "at": old, "answeredAt": old,
                      "answer": "Opened https://github.com/osnova-gmbh/watchdog-demo/pull/43"}], permissions=[])
        store.flush()
        watchdog.check_pr_recovery(now_s=now)
        measurements._pending.join()
        rows = [json.loads(x) for x in quality.LEDGER.read_text(encoding="utf-8").splitlines() if x.strip()]
        fp = [r for r in rows if r["metric"] == "firstPassGreenRate"]
        assert [(r["eventId"], r["numerator"], r["denominator"]) for r in fp] == [("osnova-gmbh/watchdog-demo#43", 0, 1)], fp
        assert [r["eventId"] for r in rows if r["metric"] == "pr"] == ["osnova-gmbh/watchdog-demo#43"], rows
        assert {r.get("episodeId") for r in rows if r["metric"] in ("pr", "green", "firstPassGreenRate")} == {"ep-t3-open-pr"}, rows
    """, extra_env={"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""), "WD_REPO_DIR": str(repo_dir)},
        settings={})

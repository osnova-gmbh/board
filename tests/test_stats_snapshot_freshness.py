"""The stats snapshot on real files in an isolated data folder: a snapshot whose inputs did not change stays fresh however
old it is, a change wakes the builder and a request sees the rebuild; the indexed readers (by metric, by pull request,
by ETA cohort) give the same numbers as a full scan; the cycle-time report and the compaction summary are kept until
the files they read change; the decisions-per-thread trend follows the KPI's own definition."""

import http.client
import json
import os
import pathlib
import random
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-stats-fresh-"))
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import compaction, config, cycle, measurements as m, scorecard, statscache, store, tokenstats, usage, web
from board.db import SqliteBoardStore

assert config.DATA == DATA


def row(metric, identity, at, **kwargs):
    return m.event(metric, identity, at, "fixture", **kwargs)


def get_stats(path="/api/stats?period=week&scorecard=1"):
    class Handler(web.H):
        protocol_version = "HTTP/1.1"

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address, timeout=20)
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"})
            response = conn.getresponse()
            assert response.status == 200
            return json.load(response)
        finally:
            conn.close()
            server.shutdown()
            worker.join()


# ---- the snapshot's freshness ----------------------------------------------------------------------------------------

def test_an_unchanged_snapshot_is_fresh_however_old_and_a_change_is_picked_up_on_the_first_look():
    now = time.time()
    usage.LEDGER.write_text(json.dumps(dict(ev="start", run="r1", at=now - 600, thread="T1", kind="work", repo="o/r")) + "\n")
    store.log_decision(dict(thread="T1", decision="ask-user"))
    usage.ensure_backfill()                    # the builder's one-time fill of the ledger, done before the snapshot
    first = statscache.build(force=True)
    # an hour passes and nothing it is built from changes: the same snapshot, not a rebuild, and not stale
    first["at"] -= 3600
    assert statscache.build() is first
    assert statscache.stale() is False
    answer = get_stats()
    assert answer["stale"] is False and answer["refreshing"] is False
    assert answer["progress"]["rebuilding"] is False
    # an input changes: the request wakes the builder and gets the rebuild within its short wait
    store.log_decision(dict(thread="T1", decision="ask-user"))
    assert statscache.stale() is True
    fresh = statscache.ensure(wait=2.0)
    deadline = time.time() + 10
    while (fresh is None or fresh is first) and time.time() < deadline:      # a slow machine: the next look has it
        time.sleep(0.05)
        fresh = statscache.ensure(wait=2.0)
    assert fresh is not first and fresh["version"] > first["version"]
    assert sum(1 for e in fresh["stats"]["events"] if e["thread"] == "T1") == 2
    assert statscache.stale() is False
    assert "archive" not in fresh                       # no copy of the cleared messages is held any more


def test_a_permission_between_builds_answers_from_the_last_build_without_gathering_on_the_request(monkeypatch):
    statscache.build(force=True)
    from board import payload, stats
    calls = []
    original = stats.gather
    monkeypatch.setattr(stats, "gather", lambda *a, **k: calls.append(1) or original(*a, **k))
    payload.feed.stats_version += 1                     # what a new permission card does
    facts = statscache.current()
    assert facts is not None and facts["inSig"][0] != payload.feed.stats_version
    started = time.perf_counter()
    out = web._stats_payload("week", "engine", {d: [] for d in usage.DIMS}, facts)
    assert time.perf_counter() - started < 1.0
    assert "metrics" in out and calls == []


def test_the_engine_call_lines_are_kept_with_only_the_fields_the_stats_read():
    now = time.time()
    with usage.LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(ev="call", at=now - 5, callId="k1", kind="decide", engine="claude", model="m",
                                prompt="x" * 5000, cwd="/somewhere", cost=0.1)) + "\n")
    statscache.build(force=True)
    kept = [c for c in statscache._inputs.calls if c.get("callId") == "k1"]
    assert kept and set(kept[0]) <= set(statscache.CALL_KEYS)
    assert kept[0]["cost"] == 0.1 and "prompt" not in kept[0] and "cwd" not in kept[0]


def test_measurements_are_reduced_per_file_as_read_and_match_a_full_dedup(tmp_path):
    ledger = tmp_path / "quality.jsonl"
    rotated = tmp_path / "quality-2026-01.jsonl"
    live_dir = tmp_path / "stats-live"
    live_dir.mkdir()
    now = 40 * m.DAY
    live = m.live_files(ledger, now)
    rng = random.Random(7)  # noqa: S311 - a reproducible fixture, not a secret

    def rows(n, prefix):
        out = []
        for i in range(n):
            metric = rng.choice(["green", "merge", "pr", "mutationKillRate"])
            r = row(metric, f"{prefix}{rng.randrange(40)}", rng.uniform(0, now), repo="o/r", pr=i % 9)
            r["observedAt"] = float(rng.randrange(5))          # ties on purpose: the later line wins
            out.append(r)
        return out

    def write(path, batch):
        with path.open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in batch)

    raw: dict[pathlib.Path, list] = {rotated: [], ledger: [], live[-1]: []}
    inputs = statscache.Inputs()
    for round_ in range(3):
        for path, prefix in ((rotated, "a"), (ledger, "a"), (live[-1], "s")):
            batch = rows(60, prefix)
            raw[path].extend(batch)
            write(path, batch)
        expected = m.unique(raw[rotated] + raw[ledger] + raw[live[-1]])
        got = inputs.quality(ledger, live)
        assert got == expected, round_
        assert inputs.quality(ledger, live) is got          # nothing new: the same list, not a new merge
    # an expired live day is let go
    expired = live_dir / f"{int(live[0].stem) - 1}.jsonl"
    write(expired, rows(5, "x"))
    assert inputs.quality(ledger, live) == m.unique(raw[rotated] + raw[ledger] + raw[live[-1]])
    assert expired not in inputs.unique_files[live_dir]


# ---- indexed readers give the full scan's numbers --------------------------------------------------------------------

def cost_rows(n_merges=120, seed=3):
    rng = random.Random(seed)  # noqa: S311 - a reproducible fixture, not a secret
    rows = []
    for pr in range(1, n_merges + 1):
        tags = dict(repo="o/r", pr=pr)
        at = 10 * m.DAY + pr * 600
        rows.append(row("merge", f"o/r#{pr}", at, allocationComplete=pr % 7 != 0, hotfixThrough=at + 2 * m.DAY,
                        defectThrough=at + 8 * m.DAY, thread=f"T{pr}", **tags))
        for k in range(rng.randrange(0, 5)):
            usd = rng.choice([1.5, 0.25, None])
            rows.append(row("allocation", f"o/r#{pr}:{k}", at - 30 * (k + 1), weight=1.0, callId=f"c{pr}-{k}", usd=usd,
                            basis="api" if usd is not None else "subscription_unpriced", priceSource="ledger", **tags))
        if pr % 11 == 0:
            rows.append(row("hotfix", f"fix{pr}", at + 3600, confirmed=True, **tags))
        if pr % 13 == 0:
            rows.append(row("defect", f"bug{pr}", at + 3600, confirmed=True, **tags))
    rows.append(row("allocation", "dup", 10 * m.DAY + 600 - 5, weight=1.0, callId="c1-0", usd=9, basis="api",
                    priceSource="ledger", repo="o/r", pr=1))
    rows.append(row("ciRedMinutes", "red", 10 * m.DAY, end=10 * m.DAY + 900))
    rows.extend(row("coldLoadMs", f"cl{i}", 10 * m.DAY + i, value=i) for i in range(30))
    return sorted(rows, key=lambda r: r["at"])


def scan_known_usd(rows, lo, hi, now):
    """The cost cohort's known USD by the definition, scanning every row for every merge (the reference)."""
    merges = {(r["repo"], r["pr"]): r for r in rows if r["metric"] == "merge" and lo <= r["at"] < hi}
    costs = [r for r in rows if r["metric"] == "allocation"]
    weights: dict = {}
    for r in costs:
        weights[r["callId"]] = weights.get(r["callId"], 0) + r["weight"]
    total = 0.0
    for k, merge in merges.items():
        if merge["at"] + m.DAY > now:
            continue
        seen = set()
        for r in costs:
            if (r.get("repo"), r.get("pr")) != k or r["at"] > merge["at"] or r.get("basis") == "subscription_unpriced":
                continue
            if r["callId"] in seen or not m.number(r.get("usd")) or abs(weights[r["callId"]] - 1) > 1e-9:
                continue
            seen.add(r["callId"])
            total += r["usd"] * r["weight"]
    return round(total, 6)


def test_audit_and_delivery_read_the_same_numbers_from_the_index():
    rows = cost_rows()
    index = m.group_by_metric(rows)
    lo, hi = 10 * m.DAY, 12 * m.DAY
    for now in (hi, hi + m.DAY, hi + 9 * m.DAY):
        scanned = m.delivery(rows, lo, hi, now)
        indexed = m.delivery(rows, lo, hi, now, by_metric=index)
        assert scanned == indexed
        assert indexed["costPerCleanMergedPR"]["knownUSD"] == scan_known_usd(rows, lo, hi, now)
    assert m.delivery(rows, lo, hi, hi + m.DAY)["costPerCleanMergedPR"]["knownUSD"] > 0
    assert m.audit(rows, lo, hi) == m.audit(rows, lo, hi, by_metric=index)
    assert m.audit(rows, lo, hi)["coldLoadMs"]["samples"] == 30
    # a day view of merges too young to be mature still shows the shifted cohort, from the index as well
    day = m.delivery(rows, hi - m.DAY, hi, hi + 60, by_metric=index)
    assert day == m.delivery(rows, hi - m.DAY, hi, hi + 60)


def test_the_cost_cohort_reads_each_merge_s_allocations_without_scanning_them_all():
    rows = []
    for pr in range(3000):
        at = 10 * m.DAY + pr
        rows.append(row("merge", str(pr), at, repo="o/r", pr=pr, allocationComplete=True, hotfixThrough=at + m.DAY))
        rows.extend(row("allocation", f"{pr}:{k}", at - 1, repo="o/r", pr=pr, weight=1.0, callId=f"{pr}:{k}", usd=0.5,
                        basis="api", priceSource="ledger") for k in range(8))
    index = m.group_by_metric(rows)
    started = time.perf_counter()
    cost = m.delivery(rows, 0, 20 * m.DAY, 20 * m.DAY, by_metric=index)["costPerCleanMergedPR"]
    assert time.perf_counter() - started < 2.0          # 3,000 merges x 24,000 allocations: seconds when nested
    assert cost["knownUSD"] == 3000 * 8 * 0.5 and cost["cleanMerges"] == 3000


def test_clocks_and_quota_read_the_index_the_same_as_the_rows():
    rows = cost_rows()
    rows += [row("quota", f"q{i}", 10 * m.DAY + i * 3600, start=10 * m.DAY, reset=17 * m.DAY, provider="Claude", pool="a",
                 used=i / 20) for i in range(10)]
    index = m.group_by_metric(rows)
    history = [dict(thread=f"T{i}", created=10 * m.DAY + i, launch=10 * m.DAY + i + 60, pr=10 * m.DAY + i + 600,
                    merge=10 * m.DAY + i + 900, states=[(10 * m.DAY + i, "running")], work=[], reopened=False) for i in range(20)]
    lo, hi = 10 * m.DAY, 12 * m.DAY
    assert cycle.clocks(history, rows, lo, hi) == cycle.clocks(history, rows, lo, hi, by_metric=index)
    assert cycle.quota(rows, lo, hi) == cycle.quota(rows, lo, hi, by_metric=index)
    assert cycle.quota(rows, lo, hi)["Claude"][0]["samples"] == 10


def test_eta_estimates_over_the_cohort_index_equal_a_scan_of_every_history():
    rng = random.Random(11)  # noqa: S311 - a reproducible fixture, not a secret
    now = 100 * m.DAY
    history = []
    for i in range(400):
        start = now - rng.uniform(0, 80 * m.DAY)
        e = dict(thread=f"T{i}", created=start, launch=start + rng.uniform(0, 600), reopened=rng.random() < 0.2,
                 dimensions=[rng.choice(["small", "medium"]), rng.choice(["claude", "codex"]), rng.choice(["local", "cloud"]),
                             rng.choice(["o/a", "o/b"])],
                 states=[(start, "running")], progress=[], work=[], prs={})
        if rng.random() < 0.8:
            e["pr"] = start + rng.uniform(300, 4 * 3600)
        if rng.random() < 0.6:
            e["done"] = e.get("pr", start) + rng.uniform(60, 3600)
        if rng.random() < 0.05:
            e["mixed"] = True
        history.append(e)
    index = cycle.cohorts(history)
    for target in history[:120]:
        for end in ("pr", "done"):
            for at in (now, target["created"] + 300):
                assert cycle.estimate(target, history, end, at) == cycle.estimate(target, history, end, at, index)
    assert cycle.backtest(history, now)            # held-out predictions exist with this much history


def test_token_windows_with_prepared_calls_equal_the_plain_reading():
    use = {"m": {"in": 2, "cw": 3, "out": 4, "cr": 100, "usd": 0.5}}
    runs = {str(t): dict(end=t, at=t - 1, use=use, engine="claude") for t in (9, 10, 20, 35)}
    calls = [dict(ev="call", at=5, callId="dup"), dict(ev="call", at=12, callId="dup"), dict(ev="call", at=13, callId="x"),
             dict(ev="call-end", at=14, callId="x"), dict(ev="call", at=15), dict(ev="call", at=16, callId="absent")]
    uses = [dict(ev="call-use", at=4, callId="dup", use=use), dict(ev="call-use", at=15.5, use=use, kind="", engine="")]
    prepared = tokenstats.prepare_calls(calls, uses)
    resolved = usage.resolve_own_runs(runs)
    for lo, hi in ((0, 10), (10, 20), (0, 40), (11, 17)):
        plain = tokenstats.window(runs, calls, uses, lo, hi)
        assert tokenstats.window(runs, calls, uses, lo, hi, resolved=resolved, prepared=prepared) == plain
        assert tokenstats.window(runs, calls, uses, lo, hi, {"engine": ["claude"]}, prepared=prepared) == \
            tokenstats.window(runs, calls, uses, lo, hi, {"engine": ["claude"]})


# ---- the cycle-time report and the compaction summary are kept until their files change -----------------------------

def cycle_folder(folder: pathlib.Path, base: float) -> None:
    threads = {f"T{n}": {"id": f"T{n}", "uuid": f"00000000-0000-4000-8000-{n:012d}", "kind": "work", "status": "done",
                         "requestedAt": base, "receivedAt": base + 60, "firstStartedAt": base + 120, "closedAt": base + 900,
                         "outcome": "closed", "decisionPoints": {"p1": {"source": "owner", "at": base + 200}}}
               for n in (5, 6)}
    SqliteBoardStore(folder / "board.db").write_state({"threads": threads, "messages": [], "permissions": []})
    lines = [dict(ev="start", run="a", thread="T5", serviceTier="priority", size="small", sizeSource="triage", kind="work",
                  at=base + 120),
             dict(ev="end", run="a", end=base + 420, tokens=200_000, outcome="answered"),
             dict(ev="start", run="b", thread="T6", kind="work", at=base + 300)]
    (folder / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines) + "not json\n", encoding="utf-8")
    (folder / "decisions.jsonl").write_text(json.dumps(dict(thread="T5", decision="ask-user", at=base + 250)) + "\n",
                                            encoding="utf-8")


def test_cycle_times_answer_from_memory_until_a_file_they_read_changes(tmp_path):
    base = 1_767_225_600
    cycle_folder(tmp_path, base)
    m.clear_cycle_cache()
    first = m.cycle_times(tmp_path)
    assert first["episodes"] == 2 and first["coverage"]["invalidLines"] == 1
    started = time.perf_counter()
    again = m.cycle_times(tmp_path, {})
    assert time.perf_counter() - started < 0.01 and again is first
    assert m.cycle_times(tmp_path, {"kind": ["work"]}) is not first       # another question is its own report
    # the run ledger grows: a new report
    with (tmp_path / "usage.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(ev="end", run="b", end=base + 800, tokens=50_000, outcome="answered")) + "\n")
    grown = m.cycle_times(tmp_path)
    assert grown is not first and grown["groups"] != first["groups"]
    # the database changes: a new report
    time.sleep(0.01)
    SqliteBoardStore(tmp_path / "board.db").write_state({"threads": {}, "messages": [], "permissions": []})
    emptied = m.cycle_times(tmp_path)
    assert emptied is not grown and emptied["episodes"] == 0
    # a decision log line: a new report
    cycle_folder(tmp_path, base)
    before = m.cycle_times(tmp_path)
    with (tmp_path / "decisions.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(thread="T6", decision="ask-user", at=base + 260)) + "\n")
    assert m.cycle_times(tmp_path) is not before
    assert len(m._cycle_cache) <= m._CYCLE_CACHE_MAX


def test_the_board_s_own_ledger_gives_the_same_cycle_report_as_an_offline_copy(tmp_path, monkeypatch):
    base = 1_767_225_600
    live, offline = tmp_path / "live", tmp_path / "offline"
    for folder in (live, offline):
        folder.mkdir()
        cycle_folder(folder, base)
    monkeypatch.setattr(usage, "LEDGER", live / "usage.jsonl")
    m.clear_cycle_cache()
    assert m.cycle_times(live) == m.cycle_times(offline)
    assert m.cycle_times(live, {"tierSource": ["served"]}) == m.cycle_times(offline, {"tierSource": ["served"]})


def test_compaction_events_and_summary_follow_the_ledger_incrementally(tmp_path):
    ledger = tmp_path / "usage.jsonl"

    def compaction_line(i):
        return json.dumps({"ev": "compaction", "thread": f"T{i % 3}", "ok": i % 4 != 0, "trigger": "auto",
                           "experimentArm": "e:a" if i % 2 else "", "overhead": {"in": 10 * i, "out": i}}) + "\n"

    def scan():
        out = []
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if '"ev": "compaction"' in line:
                out.append(json.loads(line))
        return out

    ledger.write_text("".join(compaction_line(i) for i in range(5))
                      + json.dumps({"ev": "start", "run": "r", "thread": "T1", "at": 1.0, "tokens": 500}) + "\n", encoding="utf-8")
    assert usage.compaction_events(ledger) == scan()
    first = usage.compaction_summary(ledger)
    assert first == compaction.summarize_events(scan(), usage.load(ledger)[0].values())
    entry = usage._ledger_cache[str(ledger)]
    assert entry.compaction_summary is not None
    first["totals"] = "changed by a caller"
    assert usage.compaction_summary(ledger) != first                    # the kept summary is not the caller's copy
    with ledger.open("a", encoding="utf-8") as f:
        f.writelines(compaction_line(i) for i in range(5, 9))
    assert usage.compaction_events(ledger) == scan() and len(scan()) == 9
    assert usage.compaction_summary(ledger) == compaction.summarize_events(scan(), usage.load(ledger)[0].values())
    with ledger.open("a", encoding="utf-8") as f:                       # a line still being written
        f.write(compaction_line(9).rstrip("\n"))
    assert len(usage.compaction_events(ledger)) == 10
    assert usage.compaction_summary(ledger)["totals"]["compactions"] == 10


# ---- the decisions-per-thread trend -----------------------------------------------------------------------------------

def trend_facts(now, before=3, after=1):
    runs, events = [], []
    for day in range(14):
        at = now - (14 - day) * m.DAY + 3600
        for k in range(2):
            runs.append(dict(at=at + k, thread=f"D{day}-{k}", kind="work", model="opus" if k == 0 else "sonnet"))
            # the earlier week: 3 decisions a thread; the last week: 1
            for _ in range(before if day < 7 else after):
                events.append(dict(at=at + 60, thread=f"D{day}-{k}", why="engine"))
        events.append(dict(at=at + 90, thread="ORCH", why="orchestrator"))
    runs.sort(key=lambda r: r["at"])
    return dict(at=now, runList=runs, runs={}, quality=[], gens={}, decisions=[], baselines={},
                stats=dict(events=events, answers=[]))


def test_trend_labels_before_epoch():
    assert scorecard._trend_label(-86400.0, 86400) == "Dec 31"
    assert scorecard._trend_label(-60, 7200) == "23:59"
    facts = trend_facts(5 * 86400)
    scorecard.prepare(facts, {}, [], [])
    trend = scorecard.decisions_trend(facts, 7)
    assert trend["points"][0]["label"] == "Dec 23"


def test_the_week_trend_has_fourteen_daily_points_and_shows_the_fall():
    now = 30 * m.DAY + 13 * 3600
    facts = trend_facts(now)
    scorecard.prepare(facts, {}, [], [])
    card = scorecard.report(facts, 7, {}, "")
    trend = card["decisionsTrend"]
    assert trend["unit"] == "/thread" and trend["periodDays"] == 7 and trend["bucketCount"] == 14
    assert len(trend["points"]) == 14 and trend["points"][-1]["to"] == now
    assert all(p["to"] - p["from"] == m.DAY for p in trend["points"])
    assert [p["decisionsPerThread"] for p in trend["points"]] == [3.5] * 7 + [1.5] * 7
    assert trend["points"][0]["threads"] == 2 and trend["points"][0]["decisions"] == 7
    assert trend["points"][0]["totalDecisions"] == 7                   # the orchestrator's decision counts in the total
    # the same definition as the KPI: the current point of the summary is the KPI's value
    assert trend["current"] == card["current"]["metrics"]["decisionsPerThread"]["value"] == 1.5
    assert trend["previous"] == card["reference"]["metrics"]["decisionsPerThread"]["value"] == 3.5
    assert trend["delta"] == -2.0 and trend["deltaPct"] == -57.1 and trend["direction"] == "down"
    assert scorecard.report(facts, 7, {}, "")["decisionsTrend"] is facts["trend"][7]      # precomputed
    filtered = scorecard.report(facts, 7, {"model": ["opus"]}, "")["decisionsTrend"]
    assert all(p["threads"] == 1 for p in filtered["points"])
    assert filtered["points"][0]["totalDecisions"] == 3 and filtered["filters"] == {"model": ["opus"]}


def test_the_day_trend_has_twelve_two_hour_points_and_names_a_rise_or_no_change():
    now = 30 * m.DAY + 13 * 3600
    facts = trend_facts(now)
    for e in facts["stats"]["events"]:                        # the last day gets busier than the day before
        if e["at"] > now - m.DAY:
            facts["stats"]["events"] = facts["stats"]["events"] + [dict(e)] * 2
            break
    scorecard.prepare(facts, {}, [], [])
    trend = scorecard.report(facts, 1, {}, "")["decisionsTrend"]
    assert trend["bucketCount"] == 12 and trend["bucketSeconds"] == 7200 and trend["periodDays"] == 1
    assert all(p["to"] - p["from"] == 7200 for p in trend["points"])
    assert sum(p["threads"] > 0 for p in trend["points"]) == 1
    assert trend["direction"] == "up" and trend["delta"] > 0
    flat = trend_facts(now, before=2, after=2)
    scorecard.prepare(flat, {}, [], [])
    assert scorecard.report(flat, 7, {}, "")["decisionsTrend"]["direction"] == "flat"
    empty = dict(at=now, runList=[], runs={}, quality=[], gens={}, decisions=[], baselines={}, stats=dict(events=[], answers=[]))
    scorecard.prepare(empty, {}, [], [])
    nothing = scorecard.report(empty, 7, {}, "")["decisionsTrend"]
    assert nothing["direction"] is None and nothing["current"] is None and len(nothing["points"]) == 14


def test_windows_read_from_the_snapshot_memo_equal_a_fresh_reading():
    now = 30 * m.DAY + 13 * 3600
    facts = trend_facts(now)
    rng = random.Random(5)  # noqa: S311 - a reproducible fixture, not a secret
    kinds = ("complete", "review-thread", "review-fixed", "review-findings", "review-result", "cloud-merge", "step")
    facts["decisions"] = [dict(decision=rng.choice(kinds), thread=f"D{rng.randrange(14)}-0", _at=now - rng.uniform(0, 14 * m.DAY),
                               repo="o/r", pr=rng.randrange(20), must_count=rng.randrange(2), reopens=True, child="R1",
                               source=rng.choice(["engine", "orchestrator", "supervisor:x"]), verdict="deny", **{"from": "R1"})
                          for _ in range(400)]
    facts["splitLines"] = [dict(d) for d in facts["decisions"]]
    facts["quality"] = cost_rows()
    scorecard.prepare(facts, {}, [], [])
    plain = dict(facts)
    plain.pop("_memo", None)
    plain.pop("qualityByMetric", None)
    for lo, hi in ((now - m.DAY, now), (now - 7 * m.DAY, now), (now - 14 * m.DAY, now - 7 * m.DAY)):
        cached = scorecard.window(facts, lo, hi)
        fresh = scorecard.window(dict(plain), lo, hi)
        assert cached == fresh
    assert facts["_memo"]                      # the windows did read from the memo


def test_each_run_s_own_share_is_worked_again_only_for_the_streams_that_changed():
    rng = random.Random(9)  # noqa: S311 - a reproducible fixture, not a secret
    inputs = statscache.Inputs()

    def line(i):
        tid = f"T{rng.randrange(6)}"
        use = {"opus": {"in": rng.randrange(1, 900), "cw": 1, "out": rng.randrange(1, 90), "cr": 5}}
        kind = rng.choice([{"cum": True}, {}, {"suspect": True}, {"session": f"s{rng.randrange(3)}"}])
        return [dict(ev="start", run=f"r{i}", thread=tid, engine=rng.choice(["claude", "codex"]), at=1000.0 + i, **kind),
                dict(ev="end", run=f"r{i}", end=1010.0 + i, use=use, tokens=rng.randrange(1, 9000))]

    lines = []
    for round_ in range(5):
        for i in range(len(lines), len(lines) + 40):
            lines.extend(line(i))
        rng.shuffle(lines[-30:])                       # a run's end may come before another run's start
        usage.LEDGER.write_text("".join(json.dumps(r) + "\n" for r in lines))
        inputs.update()
        timed = {rid: r for rid, r in inputs.runs.items() if isinstance(r.get("at"), (int, float))}
        assert inputs.own_runs() == usage.resolve_own_runs(timed), round_
    started = time.perf_counter()
    assert inputs.own_runs() == usage.resolve_own_runs({rid: r for rid, r in inputs.runs.items() if "at" in r})
    assert time.perf_counter() - started < 1.0 and not inputs.own_dirty


def test_a_new_snapshot_keeps_the_last_one_s_work_only_for_lists_it_still_holds():
    now = 30 * m.DAY + 13 * 3600
    old = trend_facts(now)
    old["splitLines"] = [dict(source="engine", decision="step", thread="D13-0", _at=now - 100)]
    scorecard.prepare(old, {}, [], [])
    first = scorecard.window(old, now - m.DAY, now)["metrics"]["deciderSplit"]["counts"]["engine"]
    same = dict(old, _memo=None, splitLines=old["splitLines"])
    same.pop("_memo")
    scorecard.carry_memo(old, same)
    assert any(key[0] == "splitTotals" for key in same["_memo"])
    grown = dict(old, splitLines=[*old["splitLines"], dict(source="engine", decision="step", thread="D13-0", _at=now - 50)])
    grown.pop("_memo")
    scorecard.carry_memo(old, grown)
    assert not any(key[0] == "splitTotals" for key in grown["_memo"])          # another list: nothing carried for it
    assert scorecard.window(grown, now - m.DAY, now)["metrics"]["deciderSplit"]["counts"]["engine"] == first + 1
    old["splitLines"].append(dict(source="engine", decision="step", thread="D13-0", _at=now - 10))   # appended in place
    assert scorecard.window(old, now - m.DAY, now)["metrics"]["deciderSplit"]["counts"]["engine"] == first + 1
    filtered = scorecard.window(old, now - m.DAY, now, {"model": ["opus"]})["metrics"]["deciderSplit"]["counts"]["engine"]
    assert filtered == first + 1                                                # D13-0 runs on opus: kept by the filter

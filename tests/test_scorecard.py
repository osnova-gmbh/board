"""Replay actual ledgers, canonical events and public Stats HTTP requests on isolated data."""

import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-scorecard-"))
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, cycle, measurements as m, quality, scorecard, statscache, statsimport, store, tokenstats, usage, web

assert config.DATA == DATA


def row(metric, identity, at, **kwargs):
    return m.event(metric, identity, at, "fixture", **kwargs)


def test_weighted_reports_retry_and_red_time():
    a = row("mutationKillRate", "a", 10, numerator=7, denominator=10)
    b = row("mutationKillRate", "b", 11, numerator=0, denominator=1)
    events = m.unique(
        [
            a,
            b,
            a,
            row("mutationKillRate", "c", 100, numerator=100, denominator=100),
            row("ciRedMinutes", "x", 1, end=60),
            row("ciRedMinutes", "y", 40, end=120),
            *[row("coldLoadMs", str(i), 11, value=i) for i in range(1, 21)],
        ]
    )
    result = m.audit(events, 10, 100)
    assert result["mutationKillRate"]["value"] == 7 / 11
    assert result["coldLoadMs"]["value"] == 10
    assert result["coldLoadMs"]["p95"] == 19
    assert result["ciRedMinutes"]["value"] == 1.5
    assert result["firstPassGreenRate"]["value"] is None
    attempts = [
        dict(at=10, headSha="first", attempt=1, checks={"lint": "success", "ui": "failure"}),
        dict(at=20, headSha="first", attempt=2, checks={"lint": "success", "ui": "success"}),
    ]
    data = list(statsimport.checks(dict(repo="o/r", pr=1, firstHead="first", required=["lint", "ui"]), attempts))
    assert m.audit(data, 0, 100)["firstPassGreenRate"]["value"] == 0
    assert data[-1]["metric"] == "green" and data[-1]["at"] == 20


def test_maturity_and_lower_bound():
    rows = []
    for pr in (1, 2):
        tags = dict(repo="o/r", pr=pr)
        rows.extend(
            [
                row("merge", str(pr), 100, allocationComplete=True, hotfixThrough=100 + m.DAY, **tags),
                row("allocation", str(pr), 50, weight=1, callId=str(pr), usd=3, basis="api", priceSource="ledger", **tags),
            ]
        )
    rows.append(row("hotfix", "fix", 100, confirmed=True, repo="o/r", pr=2))

    def cost(seconds):
        return m.delivery(rows, 100, 200, 100 + seconds)["costPerCleanMergedPR"]

    assert cost(m.DAY - 60)["value"] is None
    assert cost(m.DAY)["value"] == 6
    rows[1]["usd"] = None
    # one run without a price: the figure is a lower bound over what is known, never blank
    lower = cost(m.DAY)
    assert lower["value"] == 3 and lower["status"] == "partial" and lower["knownUSD"] == 3 and lower["coverage"]["missing"] == 1
    assert m.delivery(rows, 100, 200, 100 + m.DAY)["escapedDefectRate"]["pending"] == 2


def test_clocks_disjoint_and_same_pr():
    tags = dict(thread="T1", repo="o/r")
    events = [
        row("created", "a", 60, **tags),
        row("pr", "b", 1260, pr=1, **tags),
        row("pr", "c", 1500, pr=2, **tags),
        row("merge", "d", 2000, pr=2, **tags),
        row("merge", "e", 3060, pr=1, **tags),
        row("thread-accepted-done", "f", 3660, **tags),
    ]
    for i, reason in (
        (0, "idle"),
        (5, "running"),
        (20, "review"),
        (28, "CI"),
        (38, "upstream"),
        (41, "paused"),
        (46, "human"),
        (50, "human"),
    ):
        events.append(row("state", str(i), 60 + i * 60, reasons=[reason, "running"] if i else [reason], ready=i == 50, **tags))
    history = cycle.episodes(m.unique(events), [dict(kind="work", at=360, **tags)], {})
    data = cycle.clocks(history, events, 1, 4000)
    assert [
        data["metrics"][k]["value"] / 60000
        for k in ("dispatchWaitMs", "creationToFirstPRMs", "prToMergeMs", "creationToAcceptedDoneMs", "acceptanceLagMs")
    ] == [5, 20, 30, 60, 10]
    assert sum(data["seconds"].values()) == 3600
    assert data["seconds"]["running"] == 900 and data["seconds"]["human"] == 840


def test_conditional_eta_and_gates():
    now = 10 * m.DAY

    def episode(start):
        return dict(
            created=start, launch=start, dimensions=["medium", "claude", "cloud", "o/r"], states=[(start, "running")], reopened=False
        )

    target = episode(now - 300)
    history = [dict(episode(30), pr=30 + p * 60, done=30 + d * 60) for p, d in [(15, 60)] * 20 + [(25, 100)] * 16 + [(40, 140)] * 4]

    def estimate(end):
        return cycle.estimate(target, history, end, now)

    assert (estimate("pr")["p50"], estimate("pr")["p90"]) == (600, 1200)
    assert (estimate("done")["p50"], estimate("done")["p90"]) == (3300, 5700)
    target["dimensions"][-1] = "other"
    assert estimate("pr")["tier"] == "pooled repositories"
    for e in history[-10:]:
        del e["done"]
    assert estimate("done")["p90"] is None
    del history[20:]
    assert estimate("pr")["p50"] is None
    target["states"].append((now, "human"))
    assert estimate("done")["status"] == "awaiting prerequisite"
    target["pr"] = now
    assert estimate("pr")["status"] == "reached"


def test_token_edges_missing_and_duplicate_helper():
    use = {"m": {"in": 2, "cw": 3, "out": 4, "cr": 100, "usd": None}}
    runs = {str(t): dict(end=t, use=use) for t in (9, 10, 20)}
    helper = dict(at=11, callId="c", use=use)
    window = tokenstats.window(runs, [dict(at=11, callId="absent")], [helper, helper], 10, 20)
    assert window["totals"]["tokens"] == 18 and window["totals"]["cacheRead"] == 200
    assert window["helpersWithoutFigures"] == 1 and window["totals"]["spend"] is None


def test_tail_replacement_partial_and_rotation(tmp_path):
    p = tmp_path / "log"
    p.write_bytes(b"1\n2")
    tail = statscache.Tail(lambda: p)
    assert tail.read()[0] == ["1"]
    with p.open("ab") as out:
        out.write(b"\n")
    assert tail.read()[0] == ["2"]
    other = tmp_path / "other"
    other.write_bytes(b"3\n4\n")
    other.replace(p)
    assert tail.read() == (["3", "4"], True)


def test_both_http_routes_from_disk():
    now = time.time()
    usage.LEDGER.write_text(json.dumps(dict(ev="start", run="r", at=now - 300, thread="T1", kind="work", gen="abc", repo="o/r")) + "\n")
    quality.record(mutationKillRate=0.5)
    record = row("mutationKillRate", "suite", now - 100, numerator=3, denominator=4)
    m.append(quality.LEDGER, record)
    m.append(DATA / "quality-2026-01.jsonl", record)
    store.log_decision(dict(thread="T1", decision="review-result", must_count=1, **{"from": "T2"}))
    store.log_decision(dict(thread="T3", decision="review-result", must_count=1, **{"from": "T4"}))
    statscache.build(force=True)
    class PersistentHandler(web.H):
        protocol_version = "HTTP/1.1"

    before = len(live_rows(DATA))
    with ThreadingHTTPServer(("127.0.0.1", 0), PersistentHandler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address, timeout=10)
            for path in ("/api/stats", "/api/stats/quality"):
                conn.request(
                    "GET",
                    path + "?period=day&scorecard=1",
                    headers={"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"},
                )
                response = conn.getresponse()
                assert response.status == 200
                result = json.load(response)
                if path.endswith("quality"):
                    assert result["mutationKillRate"] == 0.5
                data = result["scorecard"]["current"]
                assert data["to"] - data["from"] == m.DAY
                assert data["metrics"]["mutationKillRate"]["value"] == 0.75
                assert data["metrics"]["mutationKillRate"]["denominator"] == 4
                assert data["metrics"]["reworkShare"]["value"] == 1
                assert data["generations"] == [dict(gen="abc", runs=1, details=None)]
            m._pending.join()
            assert len(live_rows(DATA)) == before + 1
        finally:
            conn.close()
            server.shutdown()
            worker.join()


def test_quota_resets_and_fixture_exclusions():
    data = [row("quota", str(i), i*m.DAY, start=m.DAY, reset=8*m.DAY, provider="Claude", pool="a", used=u)
            for i, u in [(1, 0), (2, .125)]]
    result = cycle.quota(data, m.DAY, 3*m.DAY)
    assert result["Claude"][0]["burn"] == 12.5
    assert result["Claude"][0]["target"] == 100/7
    assert result["Codex"] == [] and result["Gemini"] == []
    assert cycle.quota(data, 8*m.DAY, 9*m.DAY)["Claude"] == []
    report = statsimport.suite(dict(metric="realVsMockTestRatio", at=12, repo="o/r", headSha="abc",
                                    suite="unit", version="v1", outcomes=["real", "mockOnly", "unknown"]))
    value = m.audit([report], 10, 15)["realVsMockTestRatio"]
    assert value["value"] == .5 and value["excluded"] == {"unknown": 1}


def test_backtest_uses_preceding_histories():
    history = [dict(created=i*m.DAY, launch=i*m.DAY, dimensions=["small","pi","local","o/r"],
                    states=[(i*m.DAY,"running")], reopened=False, done=i*m.DAY+600) for i in range(1,33)]
    result = cycle.backtest(history, 33*m.DAY)
    assert {r["quantile"] for r in result} == {"p50","p90"}
    assert all(r["n"] == 2 and r["maeSeconds"] == 0 and r["coverage"] == 1 for r in result)


def live_rows(folder):
    return [json.loads(line) for path in (folder / "stats-live").glob("*.jsonl") for line in path.read_text().splitlines()]


def test_live_events_refresh_without_invalidating_or_growing_quality(tmp_path, monkeypatch):
    m._pending.join()
    ledger = tmp_path / "quality.jsonl"
    monkeypatch.setattr(quality, "LEDGER", ledger)
    now = time.time()
    oldest = m.live_files(ledger, now)[0]
    oldest.parent.mkdir()
    expired = oldest.with_name(f"{int(oldest.stem) - 1}.jsonl")
    expired.write_text("{}\n")
    oldest.write_text("")
    snapshot = statscache.build(force=True)
    for n in range(10):
        m.emit("ssePayloadKB", value=n, fixture="live")
    m._pending.join()
    assert not expired.exists() and oldest.exists()
    assert not ledger.exists() and len(live_rows(tmp_path)) == 10
    assert statscache.build() is snapshot
    refreshed = statscache.build(force=True)["cards"][1]["current"]["metrics"]["ssePayloadKB"]
    assert refreshed["samples"] == 10 and refreshed["value"] == 4.5
    quality.record(coldLoadMs=123)
    assert statscache.build()["legacy"]["coldLoadMs"] == 123


def test_generation_change_only_blocks_saved_baseline_and_filters_are_windowed():
    now = 20 * m.DAY
    runs = [
        dict(at=now-m.DAY-1, thread="old", kind="work", gen="before"),
        dict(at=now-20, thread="active", kind="work", gen="after", model=""),
        dict(at=now-10, thread="active", kind="work", gen="other", model="x"),
        dict(at=now, thread="future", kind="work", gen="future"),
    ]
    rows = [row("coldLoadMs", tid, now-1, thread=tid, value=n) for n,tid in enumerate(("old","active","future"))]
    facts = dict(at=now, runList=runs, runs={}, quality=rows, gens={}, decisions=[], stats=dict(events=[], answers=[]), baselines={})
    scorecard.prepare(facts, {}, [], [])
    pair = scorecard.report(facts, 1, {}, "")
    assert pair["comparable"] and pair["reference"]["generations"][0]["gen"] == "before"
    facts["baselines"]["old"] = dict(scorecard=pair["reference"])
    assert scorecard.report(facts, 1, {}, "old")["reference"] is None
    facts["baselines"]["same"] = dict(scorecard=pair["current"])
    assert scorecard.report(facts, 1, {}, "same")["comparable"]
    filtered = scorecard.report(facts, 1, {"model": ["(unknown)"]}, "")["current"]
    assert filtered["metrics"]["coldLoadMs"]["samples"] == 1
    assert filtered["metrics"]["coldLoadMs"]["value"] == 1
    assert filtered["generations"] == [dict(gen="after", runs=1, details=None)]


def test_red_gap_uses_same_half_open_overlap_as_duration():
    rows = [row("ciRedMinutes", str(start), start, end=end, gap=True) for start,end in [(1,10),(20,21),(5,5)]]
    rows.append(row("ciRedMinutes", "current", 12, lastObserved=18))
    result = m.audit(rows, 10, 20)["ciRedMinutes"]
    assert result["samples"] == 1 and result["status"] == "measured" and result["value"] == .1
    assert m.audit(rows, 9, 20)["ciRedMinutes"]["coverage"]["missing"] == 1


def test_eta_counts_cohort_endpoints_and_landmark_survivors_separately():
    def case(start=1, **fields):
        return dict(created=start, launch=start, dimensions=["small","pi","local","o/r"],
                    states=[(start,"running")], reopened=False, **fields)

    def estimate(history):
        return cycle.estimate(case(900), history, "pr", 1000)

    early = [case(pr=90) for _ in range(20)]
    survivors = [case(pr=201) for _ in range(10)]
    result = estimate(early + survivors + [case(closed=50), case(closed=300)])
    assert result["competing"] == 1 and result["atRisk"] == 10 and result["p50"] == 100
    future = estimate(early + survivors + [case(pr=1500), case(closed=1100)])
    assert future["competing"] == 0 and future["censored"] == 2
    assert estimate(early[:-1]+survivors)["p50"] is None
    assert estimate(early+early[:1]+survivors[:-1])["p50"] is None
    assert estimate(early[:10]+survivors[:-1]+[case() for _ in range(11)])["p50"] is None


def test_import_ignores_blank_lines_but_keeps_both_records(tmp_path):
    lines = [json.dumps(dict(metric="coldLoadMs", eventId=str(n), at=12, source="fixture", value=n)) for n in (1,2)]
    subprocess.run([sys.executable, "-m", "board.statsimport"], input="\n"+lines[0]+"\n  \n"+lines[1]+"\n\n",
                   text=True, env=dict(os.environ, BOARD_DATA=str(tmp_path)), check=True)
    assert [json.loads(line)["value"] for line in (tmp_path/"quality.jsonl").read_text().splitlines()] == [1,2]


def test_newer_green_cannot_hide_first_head_failure():
    attempts = [
        dict(at=11, headSha="first", attempt=1, checks={"lint": "failure"}),
        dict(at=10, headSha="next", attempt=1, checks={"lint": "success"}),
        dict(at=12, headSha="first", attempt=2, checks={"lint": "success"}),
    ]
    rows = list(statsimport.checks(dict(repo="o/r", pr=1, firstHead="first", required=["lint"]), attempts))
    assert [(r["metric"], r["at"]) for r in rows] == [("green", 10), ("firstPassGreenRate", 11)]
    assert m.audit(rows, 10, 12)["firstPassGreenRate"]["value"] == 0


def test_quota_compares_selected_periods_across_resets_and_baselines():
    day = m.DAY
    rows = [row("quota", str(t), t*day, start=start*day, reset=(start+7)*day, provider="Claude", pool="a", used=u)
            for t, start, u in [(6,0,.7), (6.5,0,.75), (7,7,0), (7.5,7,.1), (8,7,.4), (8.5,7,.5), (9,7,.9)]]
    facts = dict(at=8*day, runList=[], runs={}, quality=rows, gens={}, decisions=[], stats=dict(events=[], answers=[]), baselines={})
    scorecard.prepare(facts, {}, [], [])
    day_view = scorecard.report(facts, 1, {}, "")
    assert round(day_view["quota"]["Claude"][0]["burn"]) == 20
    assert round(day_view["reference"]["quota"]["Claude"][0]["burn"]) == 10
    assert len(scorecard.report(facts, 7, {}, "")["quota"]["Claude"]) == 2
    facts["baselines"]["saved"] = {"scorecard": scorecard.window(facts, 8*day, 9*day)}
    saved = scorecard.report(facts, 1, {}, "saved")
    assert round(saved["reference"]["quota"]["Claude"][0]["burn"]) == 20
    assert saved["reference"]["quota"]["Claude"][0]["samples"] == 2
    assert not saved["quota"]["Gemini"]


def test_cost_per_clean_merge_requires_observed_hotfix_coverage():
    rows = [
        row("merge", "o/r#1", 100, repo="o/r", pr=1, thread="T1", allocationComplete=True),
        row("allocation", "a", 90, repo="o/r", pr=1, weight=1, callId="run:a", usd=2.5, basis="api", priceSource="usage-ledger"),
        row("allocation", "b", 95, repo="o/r", pr=1, weight=1, callId="run:b", usd=None, basis="subscription_unpriced", priceSource=""),
        row("merge", "o/r#2", 100, repo="o/r", pr=2, thread="T2", allocationComplete=True, hotfixThrough=None),
        row("allocation", "c", 90, repo="o/r", pr=2, weight=1, callId="run:c", usd=4, basis="api", priceSource="usage-ledger"),
    ]
    cost = m.delivery(rows, 100, 200, 100 + m.DAY)["costPerCleanMergedPR"]
    assert cost["cleanMerges"] == 0 and cost["value"] is None and cost["knownUSD"] == 6.5
    assert cost["unpricedAllocations"] == 1
    rows[0]["hotfixThrough"] = 100 + m.DAY
    measured = m.delivery(rows, 100, 200, 100 + m.DAY)["costPerCleanMergedPR"]
    assert measured["cleanMerges"] == 1 and measured["value"] == 6.5 and measured["status"] == "partial"
    assert m.delivery(rows, 100, 200, 100 + m.DAY - 1)["costPerCleanMergedPR"]["value"] is None


def _split_facts(now):
    iso = lambda at: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
    lines = [dict(thread="T1", decision="step", source="engine", verdict="allow", at=iso(now - 50), _at=now - 50),
             dict(thread="T1", decision="continue", source="engine", at=iso(now - 40), _at=now - 40),
             dict(thread="T1", decision="step", source="engine", verdict="deny", at=iso(now - 30), _at=now - 30),
             dict(thread="T2", decision="hold", source="supervisor:desk", at=iso(now - 20), _at=now - 20),
             dict(thread="T2", decision="relayed", source="supervisor:desk", at=iso(now - 20), _at=now - 20),
             dict(thread="T1", decision="continue", source="orchestrator", at=iso(now - 18), _at=now - 18),
             dict(thread="T2", decision="cloud-branch-attribution-refused", source="rule", at=iso(now - 10), _at=now - 10),
             dict(thread="T1", decision="continue", source="engine", at=iso(now - 9 * m.DAY), _at=now - 9 * m.DAY)]
    runs = [dict(run="r1", thread="T1", kind="work", at=now - 100, end=now - 90),
            dict(run="r2", thread="T2", kind="work", at=now - 80, end=now - 70),
            dict(run="o1", thread="ORCH", kind="orchestrator", at=now - 60, end=now - 55),
            dict(run="o2", thread="ORCH", kind="orchestrator", at=now - 59, end=now - 54)]
    stats = {"events": [{"at": now - 5, "thread": "T1", "why": "engine"}], "answers": [], "sizes": {},
             "ownerActions": [{"at": now - 440, "thread": "T1"}],
             "supervisorMessages": [{"at": now - 15, "thread": "T2"}, {"at": now - 14, "thread": "T2"}],
             "cards": [{"at": now - 600, "thread": "T1", "end": now - 300, "waiting": False},
                       {"at": now - 500, "thread": "T1", "end": now - 440, "waiting": False},
                       {"at": now - 100, "thread": "T2", "end": None, "waiting": True},
                       {"at": now - 90, "thread": "T2", "end": None, "waiting": False}]}
    return {"at": now, "runList": runs, "runTimes": [r["at"] for r in runs], "runs": {}, "quality": [], "history": [], "gens": {}, "decisions": [], "splitLines": lines,
            "stats": stats, "baselines": {}}


def test_decider_split_and_the_other_measures():
    now = 1_800_000_000.0
    facts = _split_facts(now)
    metrics = scorecard.window(facts, now - m.DAY, now)["metrics"]
    split = metrics["deciderSplit"]
    # engine: 3 in the window (the 9-day-old one is out); supervisor: the hold and 2 messages (the relayed call is the same act)
    assert split["counts"] == {"engine": 3, "orchestrator": 1, "supervisor": 3, "owner": 1}
    assert split["shares"]["engine"] == 37.5 and split["shares"]["owner"] == 12.5
    assert split["targets"]["orchestrator"] == [10.0, 15.0] and split["targets"]["engine"] == [80.0, 80.0]
    assert metrics["refusalsPerStart"]["refusals"] == 2 and metrics["refusalsPerStart"]["starts"] == 4     # every run start, the orchestrator's too
    assert metrics["refusalsPerStart"]["value"] == 0.5
    wait = metrics["cardWaitMinutes"]
    assert wait["value"] == 1 and wait["p90"] == 5 and wait["pending"] == 1 and wait["coverage"]["missing"] == 1
    assert metrics["threadsPerDay"]["value"] == metrics["decisionsPerThread"]["denominator"]
    empty = scorecard.window({**facts, "splitLines": [], "stats": {**facts["stats"], "supervisorMessages": [], "cards": []}, "runList": []},
                             now - m.DAY, now)["metrics"]
    assert empty["deciderSplit"]["counts"]["engine"] == 0 and empty["cardWaitMinutes"]["value"] is None


def test_decision_log_on_disk_feeds_the_decider_split_and_refusals():
    iso = lambda at: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
    now = time.time()
    entries = [dict(thread="TX1", decision="step", check="gh", verdict="deny", source="engine", at=iso(now - 30)),
               dict(thread="TX1", decision="continue", source="engine", at=iso(now - 20)),
               dict(thread="TX1", decision="hold", source="supervisor:desk", at=iso(now - 10)),
               dict(thread="TX1", decision="queue-start-refused", source="rule", at=iso(now - 5)),
               dict(thread="TX1", decision="complete", source="rule", at=iso(now - 4))]
    with open(DATA / "decisions.jsonl", "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))
    facts = statscache.build(force=True)
    mine = [d for d in facts["splitLines"] if d.get("thread") == "TX1"]
    assert {d["decision"] for d in mine} == {"step", "continue", "hold", "queue-start-refused"}   # only what the split reads
    metrics = scorecard.window(facts, now - 3600, now + 1)["metrics"]
    assert metrics["deciderSplit"]["counts"]["engine"] >= 2 and metrics["deciderSplit"]["counts"]["supervisor"] >= 1
    assert metrics["refusalsPerStart"]["refusals"] >= 2


def test_a_measurement_recorded_in_the_same_clock_tick_is_in_the_summary_until_now(tmp_path, monkeypatch):
    # a coarse clock (Windows ticks every ~16 ms) gives a row and the summary read right after it the same time
    monkeypatch.setattr(quality, "LEDGER", tmp_path / "quality.jsonl")
    monkeypatch.setattr(quality.time, "time", lambda: 1_800_000_000.0)
    quality.record(coldLoadMs=123)
    assert quality.summary()["coldLoadMs"] == 123
    assert "coldLoadMs" not in quality.summary(lo=0, hi=1_800_000_000.0)      # an explicit window still ends before its end


def test_decisions_reaching_you_excludes_automated_completions_and_parks():
    now = 1_800_000_000.0
    facts = _split_facts(now)
    auto = [{"at": now - 10 - i, "thread": "T1" if i % 2 else "T2", "why": "done" if i < 100 else "engine"} for i in range(120)]
    facts["stats"] = {**facts["stats"], "events": [], "automatedEvents": auto, "escalations": [], "ownerActions": []}
    zero = scorecard.window(facts, now - m.DAY, now)["metrics"]
    for key in ("decisionsPerDay", "decisionsPerThread"):
        assert zero[key]["numerator"] == 0 and zero[key]["value"] == 0
        assert zero[key]["automatedEvents"] == 120 and zero[key]["ownerActions"] == 0 and zero[key]["openEscalations"] == 0
    assert zero["decisionsPerDay"]["automatedBy"]["done"] == 100
    facts["stats"] = {**facts["stats"],
                      "events": [{"at": now - 50, "thread": "T1", "why": "owner"}, {"at": now - 40, "thread": "T1", "why": "escalation"}],
                      "escalations": [{"at": now - 40, "thread": "T1", "kind": "ask", "answered": False},
                                      {"at": now - 70, "thread": "T1", "kind": "ask", "answered": True}]}
    real = scorecard.window(facts, now - m.DAY, now)["metrics"]["decisionsPerDay"]
    assert (real["numerator"], real["ownerActions"], real["openEscalations"], real["escalationsToOwner"]) == (2, 1, 1, 2)


# ---- formula audit regressions (docs/stats-formula-audit.md) -------------------------------------------------------

def _swarm_facts(now, merge_at, complete_at, sizes=None):
    iso = lambda at: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
    lines = [dict(thread="T1", decision="complete", source="rule", at=iso(complete_at), _at=complete_at)]
    rows = [row("merge", "o/r#1", merge_at, repo="o/r", pr=1, thread="T1")]
    runs = [dict(run="r1", thread="T1", kind="work", at=now - 100, end=now - 90)]
    stats = {"events": [], "answers": [], "sizes": sizes or {"T1": ("large", False)}, "ownerActions": []}
    return {"at": now, "runList": runs, "runTimes": [r["at"] for r in runs], "runs": {}, "quality": rows, "history": [],
            "gens": {}, "decisions": lines, "splitLines": [], "stats": stats, "baselines": {}}


def test_a_thread_is_scored_once_even_when_its_merge_and_completion_fall_in_different_windows():
    now = 1_800_000_000.0
    # completed one day before the window's start, merged inside it: the merge scores 3 points, the completion none
    facts = _swarm_facts(now, merge_at=now - 100, complete_at=now - 2 * m.DAY)
    day = scorecard.window(facts, now - m.DAY, now)["metrics"]["powerOfSwarm"]
    assert day["swarmPoints"] == 3 and day["components"]["completedThreadsWithoutPR"] == 0
    # completed inside the window, merged a day later (after the window): the completion is not scored on its own
    facts = _swarm_facts(now, merge_at=now + m.DAY, complete_at=now - 100)
    day = scorecard.window(facts, now - m.DAY, now)["metrics"]["powerOfSwarm"]
    assert day["swarmPoints"] == 0 and day["components"]["completedThreadsWithoutPR"] == 0
    # a completion with no pull request anywhere still scores its size
    facts = _swarm_facts(now, merge_at=now - 100, complete_at=now - 100)
    facts["quality"] = []
    day = scorecard.window(facts, now - m.DAY, now)["metrics"]["powerOfSwarm"]
    assert day["swarmPoints"] == 3 and day["components"]["completedThreadsWithoutPR"] == 1


def test_sizes_that_went_through_json_still_weigh_the_pull_request():
    now = 1_800_000_000.0
    facts = _swarm_facts(now, merge_at=now - 100, complete_at=now - 100, sizes={"T1": ["hierarchical", False]})
    assert scorecard.window(facts, now - m.DAY, now)["metrics"]["powerOfSwarm"]["swarmPoints"] == 4


def test_card_wait_counts_each_card_once_and_never_goes_negative():
    now = 1_800_000_000.0
    facts = _split_facts(now)
    facts["stats"]["cards"] = [
        {"at": now - 600, "thread": "T1", "end": now - 300, "waiting": True},      # has an end: waited 5 minutes, not pending too
        {"at": now - 500, "thread": "T1", "end": now - 600, "waiting": False},     # ended before it began (clock skew): missing
        {"at": now - 100, "thread": "T2", "end": None, "waiting": True},           # still waiting
    ]
    wait = scorecard.window(facts, now - m.DAY, now)["metrics"]["cardWaitMinutes"]
    assert (wait["value"], wait["pending"], wait["cards"]) == (5, 1, 3)
    assert wait["coverage"]["missing"] == 1


def test_token_shares_below_zero_count_as_nothing():
    run = dict(run="a", thread="T1", engine="claude", model="m", at=5, end=15, kind="work",
               use={"m": {"in": -50, "cw": 10, "out": 20, "cr": -5, "usd": -1.0}})
    window = tokenstats.window({"a": run}, [], [], 0, 100)
    total = window["totals"]
    assert (total["new"], total["cacheWrite"], total["output"], total["cacheRead"]) == (0, 10, 20, 0)
    assert total["knownUSD"] in (0, 0.0, None) or total["knownUSD"] >= 0

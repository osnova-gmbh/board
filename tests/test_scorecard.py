"""Replay actual ledgers, canonical events and public Stats HTTP requests on isolated data."""

import http.client
import json
import os
import pathlib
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
from board import config, cycle, measurements as m, quality, statscache, statsimport, store, tokenstats, usage, web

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
    assert cost(m.DAY)["value"] is None and cost(m.DAY)["knownUSD"] == 3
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
    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            for path in ("/api/stats", "/api/stats/quality"):
                conn = http.client.HTTPConnection(*server.server_address, timeout=10)
                conn.request(
                    "GET",
                    path + "?period=day&scorecard=1",
                    headers={"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"},
                )
                response = conn.getresponse()
                assert response.status == 200
                result = json.load(response)
                conn.close()
                if path.endswith("quality"):
                    assert result["mutationKillRate"] == 0.5
                data = result["scorecard"]["current"]
                assert data["to"] - data["from"] == m.DAY
                assert data["metrics"]["mutationKillRate"]["value"] == 0.75
                assert data["metrics"]["mutationKillRate"]["denominator"] == 4
                assert data["metrics"]["reworkShare"]["value"] == 1
                assert data["generations"] == [dict(gen="abc", runs=1, details=None)]
        finally:
            server.shutdown()
            worker.join()


def test_quota_resets_and_fixture_exclusions():
    data = [row("quota", str(i), i*m.DAY, start=m.DAY, reset=8*m.DAY, provider="Claude", pool="a", used=u)
            for i, u in [(1, 0), (2, .125)]]
    result = cycle.quota(data, 3*m.DAY)
    assert result["Claude"][0]["burn"] == 12.5
    assert result["Claude"][0]["target"] == 100/7
    assert result["Codex"] == [] and result["Gemini"] == []
    assert cycle.quota(data, 8*m.DAY)["Claude"] == []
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

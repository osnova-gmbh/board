"""Two independent Board packages, settings and stores sharing one GitHub."""
import importlib
import importlib.util
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from claim_github import GitHub

REPO = "example/widget"
SHA = "a" * 40


@pytest.fixture
def pair(tmp_path, monkeypatch):
    github = GitHub()
    boards = []
    for name in ("alpha", "beta"):
        data = tmp_path / name
        data.mkdir()
        settings = data / "settings.json"
        settings.write_text(json.dumps({"board_name": name, "default_where": "local", "target_branch": "staging"}))
        monkeypatch.setenv("BOARD_SETTINGS", str(settings))
        monkeypatch.setenv("BOARD_DATA", str(data))
        package = f"board_{name}"
        spec = importlib.util.spec_from_file_location(package, Path(__file__).parents[1] / "board/__init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
        watch = importlib.import_module(package + ".ciwatch")
        importlib.import_module(package + ".quiet").RESTARTING.set()
        watch.claims.api = github
        watch.ghcalls.RUNNER = lambda *_: (0, "{}", "")
        watch.store.state.update(threads={"ORCH": {"id": "ORCH", "run": "idle", "status": "need"},
                                          "T01": {"id": "T01", "cwd": str(data), "status": "working"}},
                                 messages=[], permissions=[])
        watch.REPO_OF = lambda _: REPO
        watch.BRANCHES = lambda _: frozenset()
        watch.FAILURE = lambda *_: (["tests"], "failed")
        watch.MAIN_RUNS = lambda _: [{"id": "77", "sha": SHA, "status": "completed", "conclusion": "FAILURE", "workflow": "checks"}]
        watch.OPEN_PRS = lambda _: []
        boards.append(watch)
    yield github, boards
    for key in list(sys.modules):
        if key.split(".")[0] in ("board_alpha", "board_beta"):
            del sys.modules[key]


def dispatch(watch, kind):
    cwd = str(watch.config.DATA)
    if kind == "main":
        watch.run_watch(force=True)
    elif kind == "nightly":
        watch.dispatch_nightly_signal({"repo": REPO, "key": REPO + "::nightly::fuzz", "category": "fuzz",
                                       "runId": "77", "sig": "77|tests", "sha": SHA, "jobs": ["tests"]}, cwd)
    else:
        watch.pr_sweep.repair(REPO, cwd, {"number": 7, "headRefOid": SHA, "updatedAt": "2025-01-01T00:00:00Z"}, "failed CI", REPO + "#7", "")


def repairs(watch):
    return [t for tid, t in watch.store.state["threads"].items() if tid not in ("T01", "ORCH")]


@pytest.mark.parametrize("kind", ["pr", "main", "nightly"])
def test_simultaneous_repairs(pair, kind):
    github, boards = pair
    github.race = threading.Barrier(2)
    github.bootstrap = threading.Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda watch: dispatch(watch, kind), boards))
    github.race = github.bootstrap = None
    if kind != "pr":
        trackers = github.rows[f"repos/{REPO}/issues"]
        assert len(trackers) == 2
        assert len(github.rows[f"repos/{REPO}/issues/{trackers[0]['number']}/comments"]) == 2
    assert github.serial >= 2
    assert sum(len(repairs(w)) for w in boards) == 1
    winner, other = sorted(boards, key=lambda w: -len(repairs(w)))
    thread, = repairs(winner)
    assert thread["title"].startswith("[" + winner.config.setting("board_name") + "]")
    assert thread["repairClaims"]
    dispatch(other, kind)
    assert not repairs(other)
    thread["status"] = "done"
    winner.claims.maintain()
    assert not thread["repairClaims"]
    dispatch(other, kind)
    assert len(repairs(other)) == 1


def test_read_only_and_expiry(pair):
    github, (first, second) = pair
    github.read_only = True
    dispatch(first, "pr")
    assert not repairs(first)
    github.read_only = False
    dispatch(first, "pr")
    row = next(iter(github.rows.values()))[0]
    assert "Board alpha until" in row["body"]
    token, receipt = next(iter(repairs(first)[0]["repairClaims"].items()))
    receipt["until"] = int(time.time()) + 60
    first.claims.maintain()
    assert repairs(first)[0]["repairClaims"][token]["until"] > time.time() + 1800
    row["body"] = row["body"].split(" until ")[0] + " until 2000-01-01T00:00:00Z"
    dispatch(second, "pr")
    assert len(repairs(second)) == 1


def test_main_stays_claimed_when_different_workflows_fail_on_successive_commits(pair):
    github, (first, second) = pair
    older = first.MAIN_RUNS(REPO)[0]
    newer = dict(older, workflow="integration", id="78", sha="b" * 40)
    dispatch(first, "main")
    second.MAIN_RUNS = lambda _: [newer, older]
    dispatch(second, "main")
    assert len(repairs(first)) == 1
    assert not repairs(second)
    assert not second.store.state["messages"]
    assert all("/statuses" not in path for path in github.rows)
    repairs(first)[0]["status"] = "done"
    first.claims.maintain()
    dispatch(second, "main")
    assert len(repairs(second)) == 1
    assert newer["sha"] in second.store.state["messages"][0]["text"]


def test_sweep_reclaims_new_red_head_after_finished_adoption(pair):
    github, boards = pair
    first, second = boards
    for watch in boards:
        watch.policy.FORCED = {"preset": "balanced", "own_orgs": ["example"]}
        watch.ghcalls.rest = lambda *_: {"default_branch": "main"}
        watch.policy.repo_identity = lambda _: REPO

    def sweep(watch, head):
        now = time.time()
        watched = watch.watched(now)[REPO]
        raw = {"number": 7, "headRefOid": head, "headRefName": "feat/fix", "baseRefName": "staging",
               "updatedAt": "2025-01-01T00:00:00Z",
               "statusCheckRollup": [{"name": "tests", "conclusion": "FAILURE"}]}
        pr = {"number": 7, "raw": raw, "head": head, "branch": "feat/fix", "draft": False, "fork": False}
        watch.pr_sweep.sweep(REPO, watched, [pr], now)

    sweep(first, SHA)
    sweep(second, SHA)
    old, = repairs(first)
    assert not repairs(second)
    old["status"] = "done"
    for message in first.store.state["messages"]:
        message["state"] = "done"
    first.claims.maintain()
    assert github.rows[f"repos/{REPO}/issues/7/comments"][0]["body"].endswith("released")
    head = "b" * 40
    sweep(first, head)
    sweep(second, head)
    active, = [t for t in repairs(first) if t["status"] != "done"]
    assert active["adoptedHead"] == head and active["id"] != old["id"]
    assert active["repairClaims"] and not repairs(second)


def test_refused_orch_event_does_not_consume_signal_or_keep_claim(pair):
    github, (first, second) = pair
    first.BRANCHES = lambda tid: frozenset(["feat/example"]) if tid == "T01" else frozenset()
    run = first.MAIN_RUNS(REPO)[0]
    first.MAIN_RUNS = lambda _: [dict(run, title="Merge pull request #7 from example/feat/example")]
    first.store.state["threads"]["ORCH"]["localWorktreePending"] = True
    assert first.run_watch(force=True) is None
    assert not first.store.state["messages"]
    assert not first.store.state["threads"]["T01"].get("repairClaims")
    assert not first.box()["sent"] and not first.box()["open"]
    row, = [r for key, rows in github.rows.items() if key.endswith("/comments") for r in rows]
    assert row["body"].endswith("released")
    dispatch(second, "main")
    assert len(repairs(second)) == 1


def test_watchdog_and_ci_watch_share_the_nightly_claim(pair):
    _, boards = pair
    for watch in boards:
        watch.MAIN_RUNS = lambda _: [{"id": "77", "sha": SHA, "status": "completed", "event": "schedule",
                                      "conclusion": "FAILURE", "workflow": "nightly fuzz"}]
        watch.FAILED_TESTS = lambda *_: []
    first, second = boards
    watchdog = importlib.import_module(first.__package__ + ".watchdog")
    assert watchdog.check_nightly_ci(force=True)["created"] == 1
    second.run_watch(force=True)
    assert len(repairs(first)) == 1 and not repairs(second)
    assert repairs(first)[0]["repairClaims"]


def test_old_lease_success_cannot_turn_pending_checks_green(pair):
    _, (watch, _) = pair
    startwhen = importlib.import_module(watch.__package__ + ".startwhen")
    reviewgate = importlib.import_module(watch.__package__ + ".plugins.core.orchestration.reviewgate")
    checks = [{"__typename": "StatusContext", "context": "board-repair/main/" + "a" * 32, "state": "SUCCESS"}]
    data = {"state": "OPEN", "headRefOid": SHA, "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE",
            "baseRefName": "staging", "statusCheckRollup": checks}
    watch.policy._gh_json = lambda *_: {"behind_by": 0}

    def state():
        return watch.policy.pr_check("7", REPO, str(watch.config.DATA), SHA, pr_data=data)[0]

    assert state() == "pending"
    assert startwhen.checks_of(checks) == "pending"
    assert reviewgate.ci_of(checks) == "unknown"
    checks.append({"name": "tests", "conclusion": "SUCCESS"})
    assert state() == "green"
    checks[1]["conclusion"] = "FAILURE"
    assert state() == "red"

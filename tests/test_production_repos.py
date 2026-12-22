"""The board's automatic paths never start work in the user's production repositories (policy.json, production_names).
Replays of 22 Dec: a red nightly on main of a production repository started a repair thread and filed the repair-lease
tracker issue there; red and stale pull requests in an ai_org repository (owner or name) started repair threads that
closed pull requests there. Each automatic path runs against a stand-in GitHub that records every write; the same paths
still act in a repository that is not production."""
import importlib
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

from claim_github import GitHub

SHA = "a" * 40
PROD_NAMES = ["invoice processor", "cogit-saas-migrate", "ai_org"]
NIGHTLY_REPO = "osnova-gmbh/cogit-saas-migrate"
OWNER_AI_ORG = "ai_org/tools"
NAME_AI_ORG = "osnova-gmbh/ai_org"
PLAIN = "osnova-gmbh/widget"


@pytest.fixture
def board(tmp_path, monkeypatch):
    """One isolated board package with a stand-in GitHub for every read and write."""
    github = GitHub()
    data = tmp_path / "data"
    data.mkdir()
    settings = data / "settings.json"
    settings.write_text(json.dumps({"board_name": "prod", "default_where": "local", "target_branch": "staging"}))
    monkeypatch.setenv("BOARD_SETTINGS", str(settings))
    monkeypatch.setenv("BOARD_DATA", str(data))
    package = "board_production"
    spec = importlib.util.spec_from_file_location(package, Path(__file__).parents[1] / "board/__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[package] = module
    spec.loader.exec_module(module)
    watch = importlib.import_module(package + ".ciwatch")
    importlib.import_module(package + ".quiet").RESTARTING.set()
    watch.policy.FORCED = {"preset": "hands-off", "production_names": PROD_NAMES,
                           "own_orgs": ["osnova-gmbh", "ai_org"]}
    watch.claims.api = github
    watch.ghcalls.RUNNER = lambda *_: (0, "{}", "")
    watch.ghcalls.rest = lambda *_: {"default_branch": "main"}
    watch.store.state.update(threads={"ORCH": {"id": "ORCH", "run": "idle", "status": "need"},
                                      "T01": {"id": "T01", "cwd": str(data), "status": "working"}},
                             messages=[], permissions=[])
    watch.BRANCHES = lambda _: frozenset()
    watch.FAILURE = lambda *_: (["tests"], "failed")
    watch.FAILED_TESTS = lambda *_: []
    watch.OPEN_PRS = lambda _: []
    watch.production._told.clear()
    yield github, watch
    for key in list(sys.modules):
        if key.split(".")[0] == package:
            del sys.modules[key]


def at(watch, repo):
    """The board's work thread T01 works in repo, so the watch looks at it."""
    watch.REPO_OF = lambda _: repo
    watch.policy.repo_identity = lambda _: repo


def nightly_red(watch, repo, hm="08:29"):
    day = time.strftime("%Y-%m-%d")
    watch.MAIN_RUNS = lambda r: [] if r != repo else [{"id": "77", "sha": SHA, "status": "completed", "event": "schedule",
                                  "conclusion": "FAILURE", "workflow": "nightly fuzz", "branch": "main",
                                  "createdAt": f"{day}T{hm}:00Z"}]


def new_threads(watch):
    return [t for tid, t in watch.store.state["threads"].items() if tid not in ("T01", "ORCH")]


def writes(github):
    """Every issue, comment, label, close or merge the board wrote to the stand-in GitHub."""
    return {path: rows for path, rows in github.rows.items() if rows}


def skips(watch):
    path = watch.store.DECISIONS_LOG
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [x for x in lines if x.get("decision") == "production-skip"]


def sweep_prs(watch, repo, reason):
    """A sweep over one pull request of repo: red CI, or green but untouched for two days (stale)."""
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 2 * 86400))
    checks = [{"name": "tests", "conclusion": "FAILURE" if reason == "red" else "", "status": "IN_PROGRESS"}]
    raw = {"number": 7, "headRefOid": SHA, "headRefName": "feat/fix", "baseRefName": "main", "updatedAt": old,
           "createdAt": old, "mergeable": "MERGEABLE", "statusCheckRollup": checks}
    pr = {"number": 7, "raw": raw, "head": SHA, "branch": "feat/fix", "draft": False, "fork": False}
    w = watch.watched(now).get(repo) or {"threads": [], "prs": {}, "branches": {}, "cwd": "", "sweep": True}
    watch.pr_sweep.sweep(repo, w, [pr], now)
    watch.pr_sweep.repair(repo, str(watch.config.DATA), raw, "failed CI" if reason == "red" else "stale",
                          f"{repo}#7", "")


def test_red_nightly_in_a_production_repository_starts_nothing_and_files_no_issue(board):
    github, watch = board
    at(watch, NIGHTLY_REPO)
    nightly_red(watch, watch.REPO_OF(''))
    watchdog = importlib.import_module(watch.__package__ + ".watchdog")
    assert watchdog.check_nightly_ci(force=True)["created"] == 0
    watch.run_watch(force=True)
    res = watch.dispatch_nightly_signal({"repo": NIGHTLY_REPO, "key": NIGHTLY_REPO + "::nightly::fuzz",
                                         "category": "fuzz", "runId": "77", "sig": "77|tests", "sha": SHA,
                                         "jobs": ["tests"]}, str(watch.config.DATA))
    assert res["action"] == "skipped" and res["reason"] == "production"
    with watch.claims.claim(NIGHTLY_REPO, "main", "", SHA) as lease:
        assert lease is None
    assert not new_threads(watch)
    assert not writes(github)                                    # no "Board repair leases" issue, no lease comment
    assert not [m for m in watch.store.state["messages"] if m["thread"] == "ORCH"]
    told = skips(watch)
    assert [x["repo"] for x in told] == [NIGHTLY_REPO]           # once per repository per day, as a decision line
    assert not watch.store.state.get("permissions")              # never a card for the user


def test_red_nightly_in_another_repository_still_starts_a_repair(board):
    github, watch = board
    at(watch, PLAIN)
    nightly_red(watch, watch.REPO_OF(''))
    watchdog = importlib.import_module(watch.__package__ + ".watchdog")
    assert watchdog.check_nightly_ci(force=True)["created"] == 1
    thread, = new_threads(watch)
    assert thread["repairClaims"]
    trackers = github.rows[f"repos/{PLAIN}/issues"]
    assert trackers[0]["title"] == "Board repair leases"
    assert not skips(watch)


def test_red_main_in_a_production_repository_starts_no_repair(board):
    github, watch = board
    at(watch, NIGHTLY_REPO)
    red = [{"id": "78", "sha": SHA, "status": "completed", "conclusion": "FAILURE", "workflow": "checks"}]
    watch.MAIN_RUNS = lambda r: red if r == watch.REPO_OF("") else []
    watch.run_watch(force=True)
    assert not new_threads(watch) and not writes(github)
    assert not watch.store.state["messages"]
    at(watch, PLAIN)
    watch.run_watch(force=True)
    thread, = new_threads(watch)
    assert thread.get("mainRepair") == PLAIN


@pytest.mark.parametrize("repo", [OWNER_AI_ORG, NAME_AI_ORG])
@pytest.mark.parametrize("reason", ["red", "stale"])
def test_red_or_stale_pull_requests_in_an_ai_org_repository_are_left_alone(board, repo, reason):
    github, watch = board
    at(watch, repo)
    watch.MAIN_RUNS = lambda _: []
    sweep_prs(watch, repo, reason)
    assert not new_threads(watch)                                # no repair thread that could close pull requests
    assert not writes(github)                                    # no lease comment on the pull request
    assert not watch.store.state["messages"]
    assert not watch.pr_sweep.own(repo) and not watch.pr_sweep.cloud_folder(repo)
    assert [x["repo"] for x in skips(watch)] == [repo]


@pytest.mark.parametrize("reason", ["red", "stale"])
def test_red_or_stale_pull_requests_in_another_repository_are_still_repaired(board, reason):
    github, watch = board
    at(watch, PLAIN)
    watch.MAIN_RUNS = lambda _: []
    watch.pr_sweep._repair_engine = lambda exclude=None: ("codex", "codex")
    sweep_prs(watch, PLAIN, reason)
    thread, = new_threads(watch)
    assert thread["adoptedPr"] == f"{PLAIN}#7" and thread["repairClaims"]
    assert github.rows[f"repos/{PLAIN}/issues/7/comments"]
    assert not skips(watch)


def test_pr_recovery_leaves_a_production_repository_alone(board):
    github, watch = board
    pr_recovery = importlib.import_module(watch.__package__ + ".pr_recovery")
    calls = []
    watch.ghcalls.json_call = lambda *a, **k: calls.append(a) or None
    watch.store.state["threads"]["T01"].update(run="idle")
    pr_recovery.reconcile({"repo": NAME_AI_ORG, "pr": 7, "tid": "T01"}, time.time())
    assert not calls and not watch.store.state["messages"] and not writes(github)
    pr_recovery.reconcile({"repo": PLAIN, "pr": 7, "tid": "T01"}, time.time())
    assert calls                                                 # another repository: it reads the pull request


def test_production_matching_reuses_the_policy_names(board):
    _, watch = board
    prod = watch.policy.is_production_repo
    assert prod("osnova-gmbh/cogit-saas-migrate") and prod("OSNOVA-GMBH/Cogit-SaaS-Migrate")
    assert prod("ai_org/tools") and prod("osnova-gmbh/ai_org") and prod("acme/invoice-processor")
    assert not prod("osnova-gmbh/board") and not prod(PLAIN) and not prod("")
    assert not prod("ai_org/tools", {"production_names": []})

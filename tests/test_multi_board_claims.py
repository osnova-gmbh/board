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
        watch.pr_sweep.repair(REPO, cwd, {"number": 7, "headRefOid": SHA}, "failed CI", REPO + "#7", "")


def repairs(watch):
    return [t for tid, t in watch.store.state["threads"].items() if tid not in ("T01", "ORCH")]


@pytest.mark.parametrize("kind", ["pr", "main", "nightly"])
def test_simultaneous_repairs(pair, kind):
    github, boards = pair
    github.race = threading.Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda watch: dispatch(watch, kind), boards))
    github.race = None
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

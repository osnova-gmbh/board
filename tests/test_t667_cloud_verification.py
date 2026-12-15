"""Durable cloud ownership and completion checks through real disk/function behavior."""
import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def board(tmp_path, monkeypatch):
    from board import cloudmerge
    # Other legacy suites reload board; use the modules currently attached to cloudmerge.
    ownbranches, store = cloudmerge.ownbranches, cloudmerge.store
    config = ownbranches.config
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "LOGS", tmp_path)
    monkeypatch.setattr(store, "DECISIONS_LOG", tmp_path / "decisions.jsonl")
    return ownbranches, store, importlib.import_module("board.textrules"), tmp_path


def facts():
    return {"headRefName": "fix/t667-cloud", "headRefOid": "a" * 40, "isCrossRepository": False,
            "createdAt": "2026-02-02T00:00:00Z", "author": {"login": "owner"},
            "commits": [{"committedDate": "2026-02-02T00:00:00Z", "oid": "a" * 40}]}


def test_attribution_persists_and_logs_without_tool_events(board):
    own, _store, _, data = board
    thread = {"cloud": True, "engine": "codex", "created": "2026-02-01T00:00:00Z"}
    assert own.of("T667") == frozenset()
    assert own.verify_cloud("T667", thread, "org/repo", 12, facts(), "owner")
    assert own.of("T667") == {"fix/t667-cloud"}
    saved = json.loads((data / "own-branches/T667.json").read_text())
    assert saved["attributions"][0]["basis"] == "thread-slug"
    assert "cloud-branch-attributed" in (data / "decisions.jsonl").read_text()
    own.record("T667", "git switch -c fix/another")
    assert json.loads((data / "own-branches/T667.json").read_text())["attributions"] == saved["attributions"]


@pytest.mark.parametrize("change", [
    {"isCrossRepository": True}, {"isCrossRepository": None}, {"headRefName": "release2026"},
    {"headRefName": "main"}, {"createdAt": "2026-01-01T00:00:00Z"},
    {"commits": [{"committedDate": "2026-01-01T00:00:00Z"}]}, {"commits": []},
    {"headRefName": "someone-else", "author": {"login": "stranger"}},
])
def test_unsafe_cloud_attribution_refused(board, change):
    own, _, _, _ = board
    thread = {"cloud": True, "engine": "antigravity", "created": "2026-02-01T00:00:00Z"}
    assert not own.verify_cloud("T667", thread, "org/repo", 12, {**facts(), **change}, "owner")
    assert not own.of("T667")


def test_other_thread_claim_and_authenticated_author(board):
    own, _, _, data = board
    folder = data / "own-branches"
    folder.mkdir()
    (folder / "T1.json").write_text(json.dumps(["fix/t667-cloud"]))
    thread = {"cloud": True, "engine": "codex", "created": "2026-02-01T00:00:00Z"}
    assert not own.verify_cloud("T667", thread, "org/repo", 12, facts(), "owner")
    assert own.claimed_elsewhere("T667", "fix/t667-cloud")
    assert own.verify_cloud("T667", thread, "org/repo", 12, {**facts(), "headRefName": "feature/new"}, "owner")


@pytest.mark.parametrize("admission", [
    "Neither merging nor a live queue trial was required, so the ownership refusal requires no further work here",
    "Live verification was skipped.", "The end-to-end trial is outside scope.",
    "The real runtime check was deferred.", "Tests only use FakeRequest and stubbed handlers.",
])
def test_goal_reached_cannot_hide_missing_verification(board, admission):
    _, _, rules, _ = board
    answer = "GOAL REACHED: yes\nLEFT: nothing\nNEEDS YOU: nothing\n" + admission
    assert rules.verification_gap(answer)
    assert rules.not_finished(answer)


def test_live_success_not_reopened(board):
    _, _, rules, _ = board
    assert not rules.verification_gap("Live queue trial passed. Real SQLite tests passed; all checks executed.")

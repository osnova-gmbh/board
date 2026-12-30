"""A reserve-only quota round wakes parked work in the same round; the note survives a window rollover."""
import json
import os
import pathlib
import sys
import tempfile
from types import SimpleNamespace

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="quota-reserve-wake-"))
os.environ["BOARD_DATA"] = str(TMP)
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, quota, store

assert config.DATA == TMP
NOW = 1_800_000_000.0


@pytest.fixture
def board(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.setattr(store, "state", {**store.state, "threads": {}, "messages": [], "quota": {}, "accounts": {}})
    monkeypatch.setattr(quota, "_health", {})
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(store, "now", lambda: continuity._stamp(clock.now))
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    monkeypatch.setattr(agents, "engine_missing", lambda engine: True)
    woken = []
    monkeypatch.setattr(quota, "wake_parked_work", lambda now=None: woken.append(now) or [])

    def settings(**overrides):
        path.write_text(json.dumps({"continuity": {"enabled": True, "quota_probes": True, **overrides}}), encoding="utf-8")

    return clock, settings, woken


def test_a_reserve_only_round_wakes_parked_work(board):
    clock, settings, woken = board
    settings(supervisor_reserve_pct=70, supervisor_engine="claude")
    assert not quota.pool_cycling(continuity.settings()) and quota.reserve_pct(continuity.settings())
    quota.tick(clock.now)
    assert woken == [clock.now]


def test_a_round_with_neither_pool_cycling_nor_a_reserve_wakes_nothing(board):
    clock, settings, woken = board
    settings()
    quota.tick(clock.now)
    assert woken == []


def test_pool_cycling_still_wakes_parked_work(board):
    clock, settings, woken = board
    settings(pool_cycling=True)
    quota.tick(clock.now)
    assert woken == [clock.now]


def test_note_names_the_kept_supervisor_and_survives_a_window_that_rolled_over(board, monkeypatch):
    clock, settings, _ = board
    settings(supervisor_reserve_pct=70, supervisor_engine="claude")
    quota.record("claude", [{"window": "five_hour", "used": 80, "resets": clock.now + 3600, "status": ""}], "stream")
    assert "claude is kept for supervision (at 80%, reserve 70%)" in quota.note()
    # between the two lock acquisitions of one view the window rolled over: reserved was read, the usage is gone
    monkeypatch.setattr(quota, "used_pct", lambda *a, **k: None)
    text = quota.note()
    assert "kept for supervision" not in text

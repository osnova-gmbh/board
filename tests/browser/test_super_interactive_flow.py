"""A simulated human chats with Super in a real browser on a real board (scripts/super_interactive_soak.py), at
1440x900 and 390x844: slow key-by-key typing, short follow-ups, a rapid burst queued while Super is still answering
with a steering note in the middle, then forks. Checked from the board's own record and the page:
- every message gets exactly one reply, in the order sent, and the conversation goes on normally after the burst;
- a fork keeps its own messages: nothing leaks into the main channel (API and page) or a sibling fork;
- the composer keeps saying "write to Super" while messages are in flight, on the phone too;
- reply and fork latencies are measured (p50/p95) and stay within generous bounds;
- each viewport leaves a .webm video and burst screenshots for a vision critique; 0 console/page errors, 0px overflow.
Output goes to BOARD_SUPER_SOAK_OUT (a folder) when set, else to the e2e output folder. Two rounds per viewport take the chat past the 60 turns the page shows.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from test_ui_e2e import OUT, server

_spec = importlib.util.spec_from_file_location("super_interactive_soak", ROOT / "scripts" / "super_interactive_soak.py")
assert _spec and _spec.loader
soak = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(soak)


def _seed(data: Path) -> None:
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)
    SqliteBoardStore(data / "board.db").write_state({
        "threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board", "engine": "claude",
                             "run": "idle", "status": "need", "cwd": str(work)}},
        "messages": [],
        "permissions": [],
    })


def test_simulated_human_chats_with_super_queue_steer_fork_and_video(tmp_path):
    out = Path(os.environ.get("BOARD_SUPER_SOAK_OUT") or OUT / "super-soak")
    _seed(tmp_path)
    with server(tmp_path) as (url, _):
        report = soak.run_soak(url, out, rounds=2, burst=4, forks=3, type_delay_ms=15, burst_shots=2)

    assert json.loads((out / "report.json").read_text(encoding="utf-8"))["ok"] == report["ok"]
    assert [v["viewport"] for v in report["viewports"]] == ["desktop-1440x900", "mobile-390x844"]
    for v in report["viewports"]:
        assert v["errors"] == [], v["errors"]
        assert v["overflow_px"] == 0, v
        # the composer keeps naming Super while messages are in flight (a board update used to put ORCH's name back)
        held = v["composer_placeholders"]
        assert len(held) >= 2 * (len(soak.SLOW_MESSAGES) + 5 + 2), held
        assert set(held) == {soak.SUPER_PLACEHOLDER}, held
        conv = v["conversation"]
        assert conv["ok"], conv["problems"]
        assert conv["turns"] >= 2 * 2 * (len(soak.SLOW_MESSAGES) + 4 + 1 + 1), conv   # 2 rounds: past the page's window
        assert [b["sent"] for b in v["bursts"]] == [5, 5]
        forks = v["forks"]
        assert forks["ok"], forks["problems"]
        assert forks["forks"] == 3
        lat = v["reply_latency"]
        assert lat["n"] == 2 * (len(soak.SLOW_MESSAGES) + 1)
        assert 0 < lat["p50_ms"] <= lat["p95_ms"] < 15000, lat
        assert 0 < forks["latency"]["p50_ms"] <= forks["latency"]["p95_ms"] < 5000, forks
        video = out / v["video"]
        assert video.suffix == ".webm" and video.is_file() and video.stat().st_size > 1000, v["video"]
        assert not Path(v["video"]).is_absolute() and all(not Path(s).is_absolute() for s in v["screenshots"])
        shots = [out / s for s in v["screenshots"]]
        assert len(shots) >= 10 and all(s.is_file() and s.stat().st_size > 0 for s in shots)
        names = " ".join(s.name for s in shots)
        for phase in ("open", "typing", "reply-b0", "queued", "drained-b1", "final"):
            assert phase in names, (phase, names)
    assert report["ok"]
    assert set(report["vision_inputs"]) >= {v["video"] for v in report["viewports"]}


def test_percentiles_are_nearest_rank():
    assert soak.percentile([], 50) == 0.0
    assert soak.percentile([5.0], 95) == 5.0
    values = [float(x) for x in range(1, 101)]
    assert soak.percentile(values, 50) == 50.0
    assert soak.percentile(values, 95) == 95.0
    assert soak.latency_stats([3.0, 1.0, 2.0]) == {"n": 3, "p50_ms": 2.0, "p95_ms": 3.0, "max_ms": 3.0}


def test_conversation_check_flags_reordering_and_orphan_replies():
    def turn(i, role, text, reply_to=None, seq=None):
        meta = {"seq": seq if seq is not None else i // 2}
        if reply_to:
            meta["reply_to"] = reply_to
        return {"id": f"t{i}", "role": role, "text": text, "meta": meta}

    good = {"messages": [turn(0, "user", "a"), turn(1, "super", "ok", "t0"),
                         turn(2, "user", "b"), turn(3, "super", "ok", "t2")]}
    assert soak.check_conversation(good, ["a", "b"])["ok"]
    assert not soak.check_conversation(good, ["b", "a"])["ok"]
    orphan = {"messages": [turn(0, "user", "a"), turn(1, "super", "ok", "t9")]}
    assert "does not answer" in " ".join(soak.check_conversation(orphan, ["a"])["problems"])
    broken = {"messages": [turn(0, "user", "a"), turn(1, "user", "b")]}
    assert not soak.check_conversation(broken, ["a", "b"])["ok"]


def test_conversation_check_flags_unmatched_final_turns():
    def turn(i, role, text, reply_to=None):
        meta = {"seq": i // 2, **({"reply_to": reply_to} if reply_to else {})}
        return {"id": f"t{i}", "role": role, "text": text, "meta": meta}

    unanswered = {"messages": [turn(0, "user", "a")]}
    res = soak.check_conversation(unanswered, ["a"])
    assert not res["ok"] and "unanswered" in " ".join(res["problems"]), res
    last_unanswered = {"messages": [turn(0, "user", "a"), turn(1, "super", "ok", "t0"), turn(2, "user", "b")]}
    assert not soak.check_conversation(last_unanswered, ["a", "b"])["ok"]
    trailing_orphan = {"messages": [turn(0, "user", "a"), turn(1, "super", "ok", "t0"), turn(2, "super", "extra", "t0")]}
    res = soak.check_conversation(trailing_orphan, ["a"])
    assert not res["ok"] and "orphan" in " ".join(res["problems"]), res
    assert soak.check_conversation({"messages": [turn(0, "user", "a"), turn(1, "super", "ok", "t0")]}, ["a"])["ok"]

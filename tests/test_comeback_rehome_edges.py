"""Edge cases of the re-home scan (continuity.rehome_due, rehome_max_age_hours), of the comeback probe's cadence
around a reset (comeback.due) and of the supervisor reserve with every build engine Red at once (quota.reserved,
hold_for_reset, wake_parked_work), on a scratch board with a simulated clock.

Covered: a thread whose pending message is just inside or just past the maximum age; missing, corrupt and future
timestamps; threads that are closed, held, running, deciding or waiting on a rest of the board's own, which are never
moved; per-thread `failovers` / `movedFrom` records that are malformed or stale; early and late reset-window
transitions of the comeback probe; and the 24/7 case where every build subscription reaches Red together while the
supervisor keeps its reserve: the supervisor and the reset probes keep running, build threads park without anybody
being asked, and the first reset wakes them.

The usage readings come from stand-in `codex app-server` and `agy usage --json` programs and Claude's rate_limit_event
lines; the clock is a variable.
Run:  python -I -m pytest tests/test_comeback_rehome_edges.py
"""
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="comeback-edges-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import (agents, cloud, comeback, config, continuity, events, limits, quota, runs, store, threads)

assert config.DATA == TMP, "tests must never touch the real data folder"
FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "continuity" / "stand_in.py"


def at(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


MONDAY = at("2026-12-28T09:00:00Z")
CODEX_RESET = at("2026-12-31T08:00:00Z")          # Thursday
AGY_RESET = at("2027-01-02T08:00:00Z")            # Saturday
CLAUDE_RESET = at("2027-01-03T10:00:00Z")         # Sunday, the supervisor's own week
HOUR = 3600
CALENDAR = {"timezone": "UTC", "accounts": {"codex": [{"weekday": "thu", "time": "08:00"}],
                                            "antigravity": [{"weekday": "sat", "time": "08:00"}]}}
CYCLING = {"enabled": True, "yellow": 75, "red": 90, "supervisor_reserve_pct": 70, "pool_cycling": True,
           "probe_claude": False, "reset_schedule": CALENDAR,
           "order": {"work": ["codex", "claude", "antigravity"], "orch": ["claude"],
                     "review": ["codex", "claude", "antigravity"]}}


ROTATION_ONLY = {"enabled": True, "yellow": 75, "red": 90, "probe_claude": False, "reset_schedule": CALENDAR,
                 "order": {"work": ["antigravity", "claude", "codex"], "orch": ["claude"],
                           "review": ["antigravity", "claude", "codex"]}}


CODEX = """import json, pathlib, sys
assert sys.argv[1:] == ['app-server']
with pathlib.Path({log!r}).open('a') as f:
    f.write('probe\\n')
reading = json.loads(pathlib.Path({state!r}).read_text())
for line in sys.stdin:
    req = json.loads(line)
    if req.get('id') == 0:
        print(json.dumps({{'id': 0, 'result': {{}}}}), flush=True)
    elif req.get('id') == 2:
        print(json.dumps({{'id': 2, 'result': {{'rateLimits': {{'primary': {{
            'usedPercent': reading['used'], 'windowDurationMins': 10080, 'resetsAt': reading['resets']}}}}}}}}), flush=True)
        break
"""

AGY = """import json, pathlib, sys
assert sys.argv[1:] == ['usage', '--json']
with pathlib.Path({log!r}).open('a') as f:
    f.write('probe\\n')
reading = json.loads(pathlib.Path({state!r}).read_text())
print(json.dumps({{'limits': [{{'name': 'weekly', 'remaining_fraction': 1 - reading['used'] / 100}}]}}))
"""


def make_cli(tmp: pathlib.Path, name: str, body: str) -> str:
    script = tmp / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    return runpy.run_path(str(FIXTURE))["make_python_cli"](tmp / "bin", script, name=name)


class Board(SimpleNamespace):
    """The scratch board of one test: its clock, its settings file, the stand-in programs and what started."""

    def settings(self, **continuity_settings):
        self.path.write_text(json.dumps({"continuity": continuity_settings}), encoding="utf-8")

    def codex(self, used, resets):
        (self.tmp / "codex.json").write_text(json.dumps({"used": used, "resets": int(resets)}), encoding="utf-8")

    def agy(self, used):
        (self.tmp / "agy.json").write_text(json.dumps({"used": used}), encoding="utf-8")

    def probes(self, name):
        log = self.tmp / f"{name}.log"
        return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0

    def supervisor_run_reports(self, utilization, resets=CLAUDE_RESET):
        """A line of the supervisor's own run (the orchestrator on Claude): its rate_limit_event."""
        quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "seven_day", "utilization": utilization, "resetsAt": int(resets)}})

    def round(self):
        """One round of the board's events loop, in the order app.py registers these watches."""
        limits.resume_due()
        quota.tick()
        comeback.tick(self.clock.now)
        return quota.wake_parked_work()

    def new_work(self, title, engine, cwd=None):
        return threads.new_thread(title, "build it", str(cwd or self.work), f"Build {title}.", engine=engine)


@pytest.fixture
def board(tmp_path, monkeypatch):
    path = tmp_path / "board-settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    (config.DATA / "decisions.jsonl").unlink(missing_ok=True)      # (this module's own scratch data folder)
    monkeypatch.setattr(store, "state", {**store.state, "threads": {}, "messages": [], "quota": {}, "accounts": {},
                                         "orchEvents": {"pending": [], "sent": []}})
    monkeypatch.setattr(store, "procs", {})
    monkeypatch.setattr(quota, "_health", {})
    monkeypatch.setattr(quota, "_local_seen", None)
    monkeypatch.setattr(comeback, "_booted", set())
    clock = SimpleNamespace(now=MONDAY)
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(store, "now", lambda: continuity._stamp(clock.now))
    monkeypatch.setattr(continuity, "CODEX_MODELS", tmp_path / "no-models-cache.json")
    b = Board(tmp=tmp_path, path=path, clock=clock, work=tmp_path / "work", launched=[])
    b.work.mkdir()
    for name, body in (("codex", CODEX), ("agy", AGY)):
        exe = make_cli(tmp_path, name, body.format(log=str(tmp_path / f"{name}.log"), state=str(tmp_path / f"{name}.json")))
        if name == "codex":
            monkeypatch.setattr(agents, "find_codex", lambda exe=exe: exe)
        else:
            monkeypatch.setenv("BOARD_AGY", exe)
    monkeypatch.setattr(config, "CLAUDE", make_cli(tmp_path, "claude", "raise SystemExit(1)\n"))
    b.real_start = runs.start_run

    def start(tid, msg):
        """A run's start from its cloud message pick (runs.cloud_next) and its first guard on; the agent's turn is taken
        as done at once."""
        with store.lock:
            t = store.state["threads"][tid]
            if t.get("cloud") and msg.get("state") == "queued" and not msg.get("review"):
                msg = runs.cloud_next(tid, t, [m for m in store.state["messages"]
                                               if m["thread"] == tid and m["state"] == "queued"]) or msg
        if quota.hold_for_reset(tid, msg):
            return
        with store.lock:
            t = store.state["threads"][tid]
            b.launched.append((tid, continuity.engine_of(t)))
            msg.update(state="answered", answer="Built the next part.\n\nGOAL REACHED: no", answeredAt=store.now())
            t["run"] = "idle"

    b.start = start
    monkeypatch.setattr(runs, "start_run", start)
    b.settings(**ROTATION_ONLY)
    b.codex(40, CODEX_RESET)
    b.agy(30)
    return b



def repo(tmp: pathlib.Path) -> pathlib.Path:
    d = tmp / "repo"
    d.mkdir()
    g = ["git", *config.GIT_SAFE, "-C", str(d)]
    subprocess.run([*g, "init", "-q", "-b", "work"], check=True)
    subprocess.run([*g, "config", "user.name", "t"], check=True)
    subprocess.run([*g, "config", "user.email", "t@t"], check=True)
    subprocess.run([*g, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    (d / "half.txt").write_text("half done\n", encoding="utf-8")
    return d


def decisions(kind):
    path = config.DATA / "decisions.jsonl"
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [r for r in rows if r.get("decision") == kind]


def orch_lines():
    return [e["line"] for e in events.events_box()["pending"]]


def thread(tid):
    return store.state["threads"][tid]


def first_message(tid):
    return next(m for m in store.state["messages"] if m["thread"] == tid)


# ---- the re-home scan: maximum age ---------------------------------------------------------------------------------

CLOUD = frozenset({"claude", "codex"})


def stranded(tid, *, state="queued", age_s=3600.0, now=MONDAY, engine="antigravity", **extra):
    """An idle cloud thread on `engine` whose pending message is `age_s` old."""
    made = continuity._stamp(now - age_s)
    with store.lock:
        store.state["threads"][tid] = {"id": tid, "title": tid, "goal": "g", "engine": engine, "cloud": True,
                                       "cloudProvider": engine, "status": "working", "run": "idle", **extra}
        store.state["messages"].append({"id": f"m-{tid}", "thread": tid, "text": "go on", "at": made, "state": state,
                                        **({"answeredAt": made, "account": {"kind": "limit"}} if state == "failed" else {})})


def out(engine="antigravity", days=5):
    with store.lock:
        continuity.mark_out({"engine": engine, "kind": "limit", "until": continuity._stamp(MONDAY + days * 86400)})


@pytest.fixture
def cloud_ready(monkeypatch):
    monkeypatch.setattr(cloud, "available_providers", lambda: CLOUD)


def moved_ids(now=MONDAY):
    return continuity.rehome_due(continuity._stamp(now))


@pytest.mark.parametrize("state", ["queued", "failed"])
def test_a_pending_message_just_inside_the_maximum_age_moves_and_one_second_past_it_stays(board, cloud_ready, state):
    out()
    limit = 24 * HOUR                                                    # the default rehome_max_age_hours
    stranded("INSIDE", state=state, age_s=limit - 1)
    stranded("EDGE", state=state, age_s=limit)                           # exactly at the cutoff: not older than it
    stranded("PAST", state=state, age_s=limit + 1)
    assert moved_ids() == ["INSIDE", "EDGE"]
    assert [thread(t)["engine"] for t in ("INSIDE", "EDGE", "PAST")] == ["claude", "claude", "antigravity"]
    assert "failovers" not in thread("PAST") and "movedFrom" not in thread("PAST")
    assert first_message("PAST")["state"] == state and "failoverFrom" not in first_message("PAST")
    assert moved_ids() == []                                             # moved threads are not moved twice


def test_the_maximum_age_follows_the_setting_to_the_second_and_zero_means_no_cutoff(board, cloud_ready):
    out()
    board.settings(**{**ROTATION_ONLY, "rehome_max_age_hours": 0.5})
    stranded("A", age_s=1799)
    stranded("B", age_s=1801)
    assert moved_ids() == ["A"]
    board.settings(**{**ROTATION_ONLY, "rehome_max_age_hours": "2"})   # a numeric string counts
    assert moved_ids() == ["B"]
    stranded("C", age_s=3 * HOUR)
    assert moved_ids() == []
    board.settings(**{**ROTATION_ONLY, "rehome_max_age_hours": 0})
    assert moved_ids() == ["C"]


@pytest.mark.parametrize("bad", ["", "garbage", None, 12345, ["2026"], {"a": 1}, "2026-13-45T99:00:00Z"])
def test_a_missing_or_corrupt_message_timestamp_is_never_resurrected_while_the_cutoff_is_on(board, cloud_ready, bad):
    out()
    for state in ("queued", "failed"):
        stranded("T", state=state)
        with store.lock:
            first_message("T")["at"] = bad
            first_message("T").pop("answeredAt", None) if state == "failed" else None
        assert moved_ids() == [], state
        assert thread("T")["engine"] == "antigravity" and "failovers" not in thread("T")
        store.state["threads"].pop("T")
        store.state["messages"].clear()
    # a failed message without its own answer time falls back to its creation time
    stranded("F", state="failed", age_s=HOUR)
    with store.lock:
        first_message("F").pop("answeredAt")
    assert moved_ids() == ["F"]
    stranded("G", state="failed", age_s=HOUR)
    with store.lock:
        first_message("G")["answeredAt"] = "garbage"
        first_message("G")["at"] = continuity._stamp(MONDAY - 40 * HOUR)
    assert moved_ids() == []                                             # (its creation time says it is stale)


def test_with_the_cutoff_off_a_message_without_a_readable_time_still_moves_and_a_future_one_is_inside_the_age(board,
                                                                                                         cloud_ready):
    out()
    board.settings(**{**ROTATION_ONLY, "rehome_max_age_hours": 0})
    stranded("NOTIME")
    with store.lock:
        first_message("NOTIME")["at"] = "garbage"
    assert moved_ids() == ["NOTIME"]
    board.settings(**ROTATION_ONLY)
    stranded("FUTURE", age_s=-6 * HOUR)                                  # a clock that ran ahead when it was written
    assert moved_ids() == ["FUTURE"]


@pytest.mark.parametrize("closed", [
    {"status": "done"}, {"held": True}, {"hold": {"why": "waiting for the owner"}}, {"run": "running"},
    {"deciding": True}, {"kind": "review"}, {"kind": "probe"}, {"adoptedPr": 7, "cloud": False},
    {"limit": {"what": "decide", "until": "2027-01-01T00:00:00Z", "msg": "m-T"}},
    {"limit": {"what": "run", "rest": "quota-reset", "until": "2027-01-01T00:00:00Z", "msg": "m-T"}},
    {"limit": {"what": "run", "outage": True, "until": "2027-01-01T00:00:00Z", "msg": "m-T"}},
], ids=lambda c: next(iter(c)) + (":" + str(c["limit"]["what"]) if "limit" in c else ""))
@pytest.mark.parametrize("cutoff", [24, 0])
def test_a_closed_held_or_busy_thread_is_never_resurrected_with_or_without_the_cutoff(board, cloud_ready, closed,
                                                                                   cutoff):
    out()
    board.settings(**{**ROTATION_ONLY, "rehome_max_age_hours": cutoff})
    stranded("T", age_s=HOUR, **closed)
    assert moved_ids() == []
    t = thread("T")
    assert t["engine"] == "antigravity" and "failovers" not in t and "handoverNote" not in t
    assert first_message("T")["state"] == "queued" and "failoverFrom" not in first_message("T")
    assert decisions("rehome") == []


def test_a_thread_running_here_a_deleted_or_answered_message_and_the_orchestrator_are_left_alone(board, cloud_ready,
                                                                                               monkeypatch):
    out()
    stranded("PROC", age_s=HOUR)
    monkeypatch.setitem(store.procs, "PROC", object())
    stranded("ANSWERED", state="answered", age_s=HOUR)
    stranded("DELETED", state="deleted", age_s=HOUR)
    stranded("ORCH", age_s=HOUR, engine="antigravity")
    stranded("NOMSG", age_s=HOUR)
    with store.lock:
        store.state["messages"][:] = [m for m in store.state["messages"] if m["thread"] != "NOMSG"]
    assert moved_ids() == []
    assert {t: thread(t)["engine"] for t in ("PROC", "ANSWERED", "DELETED", "ORCH", "NOMSG")} == dict.fromkeys(
        ("PROC", "ANSWERED", "DELETED", "ORCH", "NOMSG"), "antigravity")


def test_an_engine_that_is_in_or_back_by_its_own_reset_moves_nothing(board, cloud_ready):
    stranded("IN", age_s=HOUR)
    assert moved_ids() == []                                             # nothing is out
    out(days=0)                                                          # a mark whose reset is this very second
    with store.lock:
        store.state["accounts"]["antigravity"]["until"] = continuity._stamp(MONDAY)
    assert moved_ids() == []
    out(days=1)
    assert moved_ids() == ["IN"]


def test_a_thread_waiting_on_the_comeback_probe_of_this_start_is_not_moved_until_it_answered(board, cloud_ready,
                                                                                         monkeypatch):
    out()
    stranded("T", age_s=HOUR)
    monkeypatch.setitem(comeback._awaited, "antigravity", time.time() + 60)
    assert moved_ids() == []
    monkeypatch.setitem(comeback._awaited, "antigravity", time.time() - 1)
    assert moved_ids() == ["T"]


# ---- malformed and stale failover records -------------------------------------------------------------------------

BAD_RECORDS = [None, "antigravity>claude", 5, 1.5, ["a"], True]


@pytest.mark.parametrize("bad", BAD_RECORDS, ids=repr)
def test_a_failover_list_with_a_non_object_entry_stops_no_scan_and_the_good_entries_still_count(board, cloud_ready, bad):
    out()
    good = {"from": "antigravity", "to": "claude", "why": "usage limit", "kind": "limit",
            "at": continuity._stamp(MONDAY - HOUR), "until": continuity._stamp(MONDAY + 86400)}
    stranded("T", age_s=HOUR, failovers=[bad, dict(good), bad], movedFrom=bad)
    assert continuity.chain_spent(thread("T"), "work") is False          # one record, two engines left to try
    assert continuity.count(store.state) == {"antigravity>claude": 1}
    assert continuity.row_note(thread("T")) == ""
    assert continuity.return_due(continuity._stamp(MONDAY)) == []
    assert moved_ids() == ["T"]                                          # the scan goes on and the thread moves
    assert thread("T")["engine"] == "claude"
    assert thread("T")["failovers"][-1]["kind"] == "rehome" and thread("T")["failovers"][:3] == [bad, good, bad]
    assert continuity.row_note(thread("T")).startswith("next run on claude")
    with store.lock:
        continuity.reset_chain(thread("T"))
        continuity.clear("antigravity", confirmed=True)
    assert "movedFrom" not in thread("T")


@pytest.mark.parametrize("junk", ["abc", 7, {"from": "antigravity"}, None, True], ids=repr)
def test_a_failovers_field_that_is_not_a_list_is_replaced_and_never_stops_the_scan(board, cloud_ready, junk):
    out()
    stranded("T", age_s=HOUR, failovers=junk)
    stranded("U", age_s=HOUR)
    assert continuity.count(store.state) == {}
    assert moved_ids() == ["T", "U"]
    assert isinstance(thread("T")["failovers"], list) and [f["kind"] for f in thread("T")["failovers"]] == ["rehome"]
    assert thread("T")["movedFrom"]["to"] == "claude"


@pytest.mark.parametrize("bad", [*BAD_RECORDS, {}, {"from": "antigravity"}, {"to": "claude"}, {"from": "", "to": ""}],
                         ids=repr)
def test_a_movedFrom_record_that_is_malformed_never_sends_a_thread_back_or_crashes_the_return_scan(board, bad):
    board.settings(**{**ROTATION_ONLY, "return": "return"})
    stranded("T", age_s=HOUR, engine="claude", movedFrom=bad)
    stranded("OK", age_s=HOUR, engine="claude",
             movedFrom={"from": "antigravity", "to": "claude", "kind": "limit", "at": continuity._stamp(MONDAY - HOUR),
                        "until": continuity._stamp(MONDAY - 60), "why": "usage limit"})
    with store.lock:
        for tid in ("T", "OK"):
            thread(tid)["cloud"] = False                                 # (a thread on this PC)
    assert continuity.return_due(continuity._stamp(MONDAY)) == ["OK"]
    assert thread("T")["engine"] == "claude" and thread("T")["movedFrom"] == bad
    assert thread("OK")["engine"] == "antigravity" and "movedFrom" not in thread("OK")
    assert thread("OK")["failovers"][-1]["kind"] == "return"
    assert isinstance(continuity.row_note(thread("T")), str)


def test_a_stale_failover_record_does_not_hold_an_engine_out_and_a_cleared_one_never_counts(board, cloud_ready):
    out("antigravity")
    now = continuity._stamp(MONDAY)
    stale = {"from": "claude", "to": "antigravity", "kind": "limit", "at": continuity._stamp(MONDAY - 3 * 86400),
             "until": continuity._stamp(MONDAY - 86400)}                 # claude was out until yesterday
    cleared = {**stale, "until": continuity._stamp(MONDAY + 86400), "clearedAt": continuity._stamp(MONDAY - HOUR)}
    garbage = {"from": 7, "to": [], "until": None, "at": {}, "clearedAt": 0}
    stranded("T", age_s=HOUR, failovers=[stale, cleared, garbage])
    assert continuity.chain_spent(thread("T"), "work") is False
    assert continuity.rehome_target(thread("T"), "antigravity", "work", "T", before=continuity._stamp(MONDAY + 5 * 86400),
                                    available_cloud=CLOUD, cloud_only=True, now=now) == ("claude", "")
    assert continuity.next_engine(thread("T"), "antigravity", "work", "T", cloud_only=True,
                                  available_cloud=CLOUD) == "claude"
    # the same record still open and unexpired keeps claude out for this thread only
    open_ = {**stale, "until": continuity._stamp(MONDAY + 86400)}
    stranded("U", age_s=HOUR, failovers=[open_])
    assert continuity.rehome_target(thread("U"), "antigravity", "work", "U", before=continuity._stamp(MONDAY + 5 * 86400),
                                    available_cloud=CLOUD, cloud_only=True, now=now)[0] == "codex"
    assert continuity.next_engine(thread("U"), "antigravity", "work", "U", cloud_only=True, available_cloud=CLOUD) == "codex"


def test_chain_spent_counts_only_open_recent_records(board):
    now = continuity._stamp(MONDAY)
    def rec(at, **kw):
        return {"from": "claude", "to": "codex", "at": continuity._stamp(at), **kw}
    # three engines in the work order: two records spend the chain
    fresh = rec(time.time() - HOUR)
    assert continuity.chain_spent({"failovers": [fresh]}, "work") is False
    assert continuity.chain_spent({"failovers": [fresh, fresh]}, "work") is True
    assert continuity.chain_spent({"failovers": [fresh, rec(time.time() - 7 * HOUR)]}, "work") is False
    assert continuity.chain_spent({"failovers": [fresh, {**fresh, "clearedAt": now}]}, "work") is False
    assert continuity.chain_spent({"failovers": [fresh, None, "x", {"at": None}]}, "work") is False
    assert continuity.chain_spent({"failovers": "fresh"}, "work") is False


# ---- early and late reset-window transitions of the comeback probe ------------------------------------------------

def mark_for(engine, *, went, probed=None):
    mark = {"kind": "limit", "until": continuity._stamp(CODEX_RESET + 30 * 60), "when": "",
            "at": continuity._stamp(went)}
    if probed is not None:
        mark["probedAt"] = continuity._stamp(probed)
    return mark


def test_the_probe_cadence_turns_fast_exactly_fifteen_minutes_before_a_reset_and_slow_again_ninety_minutes_after(
        board, monkeypatch):
    monkeypatch.setattr(comeback, "STARTED", MONDAY)
    comeback._booted.add("codex")
    slow = comeback.minutes()
    assert (slow, continuity.settings().get("reset_probe_minutes")) == (45, None)

    def due(now, last_ago_min):
        mark = mark_for("codex", went=now - 6 * HOUR, probed=now - last_ago_min * 60)
        return comeback.due("codex", mark, now)

    for offset_min, early, late in ((-16, 44, 46), (-15, 4, 6), (0, 4, 6), (90, 4, 6), (91, 4, 6)):
        now = CODEX_RESET + offset_min * 60
        near = -15 <= offset_min <= 90
        assert due(now, early) is False, offset_min
        assert due(now, 30) is (near), offset_min                       # 30 min since the last probe: only near a reset
        assert due(now, late if near else 46) is True, offset_min
    # a probe that has not happened yet on a mark that is hours old is due on the board's own clock
    assert comeback.due("codex", mark_for("codex", went=CODEX_RESET - 3 * HOUR), CODEX_RESET - 3 * HOUR + 44 * 60) is False
    assert comeback.due("codex", mark_for("codex", went=CODEX_RESET - 3 * HOUR), CODEX_RESET - 3 * HOUR + 46 * 60) is True


def test_a_reset_the_notice_named_counts_as_a_window_and_a_corrupt_mark_is_probed_at_once_then_by_its_own_clock(board,
                                                                                                            monkeypatch):
    monkeypatch.setattr(comeback, "STARTED", MONDAY)
    comeback._booted.add("codex")
    named = MONDAY + 10 * HOUR
    mark = {"kind": "limit", "when": "10:00", "until": continuity._stamp(named), "at": continuity._stamp(MONDAY - HOUR),
            "probedAt": continuity._stamp(MONDAY + 9 * HOUR + 50 * 60)}
    assert comeback.due("codex", mark, MONDAY + 9 * HOUR + 56 * 60) is True      # 6 min after its last probe, 4 min before reset
    assert comeback.due("codex", mark, MONDAY + 9 * HOUR + 54 * 60) is False     # inside the window, not yet 5 minutes
    assert comeback.due("codex", {**mark, "when": ""}, MONDAY + 9 * HOUR + 56 * 60) is False   # no notice: the slow cadence
    for bad in ("", "garbage", None, 5):
        # an unreadable `at`/`probedAt` falls back to the other, then to "never probed": due, never an exception
        assert comeback.due("codex", {**mark, "probedAt": bad, "at": bad}, MONDAY) is True
        went = MONDAY - HOUR                                              # the mark's own `at` is then the clock
        assert comeback.due("codex", {**mark, "probedAt": bad}, went + 30 * 60) is False
        assert comeback.due("codex", {**mark, "probedAt": bad}, went + 46 * 60) is True
    # a mark from before this start is probed at once, once; afterwards by the interval
    monkeypatch.setattr(comeback, "STARTED", MONDAY + HOUR)
    comeback._booted.clear()
    assert comeback.due("codex", {**mark, "probedAt": continuity._stamp(MONDAY + HOUR)}, MONDAY + HOUR + 1) is True
    comeback._booted.add("codex")
    assert comeback.due("codex", {**mark, "probedAt": continuity._stamp(MONDAY + HOUR)}, MONDAY + HOUR + 1) is False


def test_the_probe_can_be_turned_off_and_its_interval_is_held_within_thirty_and_sixty_minutes(board, monkeypatch):
    monkeypatch.setattr(comeback, "STARTED", MONDAY)
    comeback._booted.add("codex")
    mark = mark_for("codex", went=MONDAY - 5 * HOUR, probed=MONDAY - 5 * HOUR)
    for setting, expect in ((0, 0), (5, 30), (45, 45), (500, 60), ("junk", 45), (-1, 0)):
        board.settings(**{**ROTATION_ONLY, "probe_minutes": setting})
        assert comeback.minutes() == expect, setting
    board.settings(**{**ROTATION_ONLY, "probe_minutes": 0})
    assert comeback.due("codex", mark, MONDAY) is False
    comeback.begin()
    assert comeback.awaited("codex") is False
    board.settings(**{**ROTATION_ONLY, "probe_minutes": 500})
    assert comeback.due("codex", mark_for("codex", went=MONDAY, probed=MONDAY - 59 * 60), MONDAY) is False
    assert comeback.due("codex", mark_for("codex", went=MONDAY, probed=MONDAY - 61 * 60), MONDAY) is True


def test_a_reset_that_comes_early_clears_the_mark_and_a_late_one_leaves_it_for_the_next_probe(board, monkeypatch):
    """The probe is the only thing that ends an outage before its reset: the early reset wakes the thread that the
    re-home scan would otherwise move away, a probe that fails leaves the mark and the failover records alone."""
    monkeypatch.setattr(comeback, "STARTED", MONDAY)
    monkeypatch.setattr(comeback, "ASK", lambda eng: (answers[0], {} if answers[0] else {"usage_limit": "limit"}))
    answers = [""]
    monkeypatch.setattr(agents, "engine_missing", lambda eng: "")
    with store.lock:
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": continuity._stamp(CODEX_RESET), "when": "Thu"})
        store.state["accounts"]["codex"]["at"] = continuity._stamp(MONDAY - HOUR)
    stranded("T", age_s=HOUR, engine="codex", failovers=[{"from": "codex", "to": "claude", "at": continuity._stamp(MONDAY - HOUR),
                                                          "until": continuity._stamp(CODEX_RESET)}, "junk", None])
    monkeypatch.setattr(comeback, "wanted", lambda eng: True)
    monkeypatch.setattr(comeback.engines, "CAPS", {**comeback.engines.CAPS, "codex": object()})
    assert comeback.tick(MONDAY) == [] and "codex" in store.state["accounts"]          # the call did not work: it stays out
    assert store.state["accounts"]["codex"]["probe"] and store.state["accounts"]["codex"]["probes"] == 1
    assert "clearedAt" not in thread("T")["failovers"][0]
    answers[0] = "OK"
    clock = MONDAY + 50 * 60
    assert comeback.tick(clock) == ["codex"]                                           # reset early: the next probe sees it
    assert "codex" not in store.state["accounts"]
    assert thread("T")["failovers"][0].get("clearedAt") and thread("T")["failovers"][1:] == ["junk", None]
    assert comeback.tick(clock + 3 * HOUR) == []                                        # nothing is out any more


# ---- 24/7: every build engine Red at once, the supervisor keeps going ------------------------------------------------

def test_with_every_engine_red_the_supervisor_and_the_reset_probes_run_build_threads_park_and_wake_on_the_reset(
        board, monkeypatch):
    clock = board.clock
    board.settings(**CYCLING)
    store.state["threads"]["ORCH"] = {"id": "ORCH", "engine": "claude", "status": "working", "run": "idle"}
    board.supervisor_run_reports(0.20)
    board.round()
    assert quota.view()["buildPool"] == {"codex": "green", "claude": "green", "antigravity": "green"}

    # Wednesday 09:00: Codex and Antigravity read 90 % and 100 %, the supervisor itself 93 %: all of them Red at once
    clock.now = MONDAY + 48 * HOUR
    board.codex(90, CODEX_RESET)                                         # exactly the Red threshold
    board.agy(100)
    board.supervisor_run_reports(0.93)
    board.round()
    view = quota.view()
    assert {k: view["accounts"][k]["level"] for k in ("codex", "claude", "antigravity")} == dict.fromkeys(
        ("codex", "claude", "antigravity"), "red")
    assert view["poolExhausted"] is True and view["supervisor"]["reserved"] is True
    assert quota.reserved("claude") and quota.used_pct("claude") == pytest.approx(93)

    monkeypatch.setattr(runs, "start_run", board.real_start)             # the board's real start path
    builds = [board.new_work("billing", "codex"), board.new_work("search", "antigravity"),
              board.new_work("docs", "claude")]
    monkeypatch.setattr(runs, "start_run", board.start)
    assert board.launched == []                                          # nothing started on a Red engine
    for tid in builds:
        t = thread(tid)
        assert t["parked"]["on"] == "quota-reset" and t["limit"]["rest"] == "quota-reset"
        assert t["parked"]["until"] == continuity._stamp(CODEX_RESET) and t["parked"]["engine"] == "codex"
        assert first_message(tid)["state"] == "queued" and t["run"] == "idle" and t["needs"] == ""
        assert tid not in store.procs and "failovers" not in t and "handoverNote" not in t
    assert store.state["accounts"] == {}                                 # parking marks no account out
    assert len(decisions("quota-reset-park")) == 3

    # the supervisor is never parked or kept off its own engine, and no parked thread is moved by the re-home scan
    assert not quota.hold_for_reset("ORCH", {"id": "o1", "thread": "ORCH", "state": "queued", "principal": "board"})
    assert quota.route("claude", "orch") == "claude" and "parked" not in thread("ORCH")
    assert moved_ids(clock.now) == []
    assert all(thread(t)["engine"] != "" and "movedFrom" not in thread(t) for t in builds)

    # six hours apart the rounds change nothing, an hour before the reset the probes run at their normal pace
    for hours in (54, 60, 66, 70):
        clock.now = MONDAY + hours * HOUR
        assert board.round() == []
    assert board.launched == [] and quota.view()["parkedWorkCount"] == 3

    # Thursday 07:45-08:10: the reset window of Codex: a probe every five minutes while the others stay parked
    woke, counts = None, []
    for minutes in range(-15, 11, 5):
        clock.now = CODEX_RESET + minutes * 60
        if minutes >= 0:
            board.codex(2, CODEX_RESET + 7 * 86400)
        before = board.probes("codex")
        board.supervisor_run_reports(0.93)                               # the supervisor keeps reporting and stays Red
        board.round()
        counts.append(board.probes("codex") - before)
        if woke is None and not thread(builds[0]).get("parked"):
            woke = minutes
    assert counts[:4] == [1, 1, 1, 1] and woke == 0
    assert [e for _, e in board.launched] == ["codex", "codex", "codex"]  # the reserved, Red supervisor took none
    assert sorted(t for t, _ in board.launched) == sorted(builds)
    assert thread(builds[2])["engine"] == "codex"
    assert all(not thread(t).get("parked") and not thread(t).get("limit") for t in builds)
    assert quota.view()["parkedWorkCount"] == 0 and quota.reserved("claude")
    assert quota.route("claude", "orch") == "claude"
    assert [line for line in orch_lines() if "woke" in line] == [
        f"codex reset (Green): woke 3 parked work threads, nothing for the user to do; on codex: {', '.join(builds)}"]
    # a second reset round wakes nothing again, and new work after the reset goes to the engine that came back
    assert board.round() == [] and len(board.launched) == 3
    w = board.new_work("export", "claude")
    assert board.launched[-1] == (w, "codex")

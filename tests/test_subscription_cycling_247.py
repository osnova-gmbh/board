"""24/7 subscription cycling (board/quota.py): one low-burn subscription supervises while build work cycles through the
others. The supervisor engine is kept for supervision once its usage reaches the reserve, Yellow and Red at custom
thresholds move new work and running threads along the work order, work parks (waiting for a reset, nobody asked)
while every build subscription is Red or out, and the first reset wakes it within minutes.

The usage readings come from real programs: stand-in `codex app-server` and `agy usage --json` executables answer the
board's own probes from a file the test rewrites as the simulated days pass, and the supervisor's readings arrive as
the rate_limit_event lines of its runs. A thread's folder is a real git repository; the clock is simulated.
Run:  python -I -m pytest tests/test_subscription_cycling_247.py
"""
import itertools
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

TMP = pathlib.Path(tempfile.mkdtemp(prefix="cycling-247-"))
os.environ["BOARD_DATA"] = str(TMP)
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import (agents, cloudoverflow, comeback, config, continuity, events, holds, limits, ownbranches, quota, reviews,
                   runs, runsettings, status, store, threads)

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
    b.settings(**CYCLING)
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


def tab(tid):
    return status.board_tab(thread(tid), store.state["messages"], store.state["permissions"])


def test_a_week_of_supervised_build_cycling_parks_on_exhaustion_and_wakes_on_each_reset(board, monkeypatch):
    clock = board.clock
    store.state["threads"]["ORCH"] = {"id": "ORCH", "engine": "claude", "status": "working", "run": "idle"}

    # Monday 09:00: every subscription is Green; the supervisor (Claude, the orchestrator's engine) is far below its reserve
    board.supervisor_run_reports(0.20)
    board.round()
    assert board.probes("codex") == 1 and board.probes("agy") == 1
    view = quota.view()
    assert (view["yellow"], view["red"]) == (75, 90)
    assert view["supervisor"] == {"engine": "claude", "reservePct": 70, "usedPct": pytest.approx(20), "reserved": False,
                                  "allowWorkFallback": False}
    assert view["buildPool"] == {"codex": "green", "claude": "green", "antigravity": "green"}
    assert (view["poolExhausted"], view["parkedWorkCount"], view["nextBuildReset"]) == (False, 0, None)
    w1 = board.new_work("api", "codex")
    red_repo = repo(board.tmp)
    r1 = board.new_work("schema", "codex", red_repo)
    ownbranches.record(r1, "git checkout -b work")
    assert board.launched == [(w1, "codex"), (r1, "codex")]

    # Monday 15:00: Codex at 76 % is Yellow at the custom threshold (Green under the default 80 %): new work goes to Claude
    clock.now = MONDAY + 6 * HOUR
    board.codex(76, CODEX_RESET)
    board.round()
    assert quota.view()["accounts"]["codex"]["level"] == "yellow"
    w2 = board.new_work("ui", "codex")
    assert board.launched[-1] == (w2, "claude")

    # Tuesday 09:00: Codex at 91 % is Red: the thread on it hands over to Claude at its turn boundary, its work committed
    clock.now = MONDAY + 24 * HOUR
    board.codex(91, CODEX_RESET)
    board.round()
    assert quota.view()["accounts"]["codex"]["level"] == "red"
    (red_repo / "half.txt").write_text("latest edit\n", encoding="utf-8")
    with store.lock:
        assert quota.red_handover(r1, thread(r1), first_message(r1)["id"]) == "claude"
    assert thread(r1)["engine"] == "claude" and thread(r1)["failovers"][-1]["kind"] == "red"
    assert thread(r1)["failovers"][-1].get("wip"), "the work in progress was not committed before the hand-over"
    assert [d["to"] for d in decisions("red-handover") if d["thread"] == r1] == ["claude"]

    # Tuesday 15:00: the supervisor reaches its 70 % reserve: Antigravity fills; orchestration keeps the supervisor
    clock.now = MONDAY + 30 * HOUR
    board.supervisor_run_reports(0.72)
    board.round()
    view = quota.view()
    assert view["supervisor"]["reserved"] and view["supervisor"]["usedPct"] == pytest.approx(72)
    assert view["accounts"]["claude"]["level"] == "green"           # below Yellow: only the reserve keeps work off it
    assert quota.route("codex") == "antigravity"
    assert quota.route("claude", "orch") == "claude"
    assert quota.prefer(["claude", "antigravity"]) == ["antigravity"]
    w3 = board.new_work("docs", "codex")
    assert board.launched[-1] == (w3, "antigravity")
    # a work thread already on the supervisor leaves it at its next turn boundary, its work committed first
    (red_repo / "half.txt").write_text("one more edit\n", encoding="utf-8")
    with store.lock:
        assert quota.red_handover(r1, thread(r1), first_message(r1)["id"]) == "antigravity"
    moved = thread(r1)["failovers"][-1]
    assert (moved["from"], moved["to"], moved["kind"]) == ("claude", "antigravity", "reserve") and moved.get("wip")
    assert decisions("red-handover")[-1]["why"] == "usage reserve for supervision"
    assert "claude ended at its usage reserve for supervision" in thread(r1)["handoverNote"]

    # Wednesday 09:00: Antigravity at 91 % is Red too: every build engine is spent and new work parks, nobody is paged
    clock.now = MONDAY + 48 * HOUR
    board.agy(91)
    board.round()
    view = quota.view()
    assert view["buildPool"] == {"codex": "red", "claude": "reserved for the supervisor", "antigravity": "red"}
    assert view["poolExhausted"] is True
    assert view["nextBuildReset"] == {"engine": "codex", "at": continuity._stamp(CODEX_RESET), "source": "live",
                                      "hoursToReset": 23.0}
    monkeypatch.setattr(runs, "start_run", board.real_start)        # the board's real start path parks them
    p1 = board.new_work("billing", "codex")
    p2 = board.new_work("search", "antigravity")
    monkeypatch.setattr(runs, "start_run", board.start)
    for tid in (p1, p2):
        t = thread(tid)
        assert t["parked"]["on"] == "quota-reset"
        assert t["parked"]["engine"] == "codex" and t["parked"]["until"] == continuity._stamp(CODEX_RESET)
        assert t["limit"]["rest"] == "quota-reset" and t["limit"]["msg"] == first_message(tid)["id"]
        assert first_message(tid)["state"] == "queued"
        assert t["needs"] == "" and tab(tid) == "waiting"
        assert tid not in store.procs and t["run"] == "idle"
    assert thread(p2)["engine"] == "antigravity"
    with store.lock:
        assert not [tid for tid, _ in runs.stranded(clock.now + 3600) if tid in (p1, p2)]
    assert len(decisions("quota-reset-park")) == 2
    assert [line for line in orch_lines() if "all build engines Red or out" in line] == [orch_lines()[-1]]
    assert orch_lines()[-1].endswith("then starts by itself; supervision goes on, nothing for the user")  # not cut
    view = quota.view()
    assert view["parkedWorkCount"] == 2
    assert "2 work threads parked until a build subscription resets (next: codex" in quota.note()
    # the supervisor stays alive: the orchestrator is never parked and its routing is not restricted
    assert not quota.hold_for_reset("ORCH", {"id": "o1", "thread": "ORCH", "state": "queued", "principal": "board"})
    assert quota.route("claude", "orch") == "claude"

    # Wednesday to Thursday morning: rounds every six hours; old readings still hold (no reset since), nothing wakes
    for hours in (54, 60, 66):
        clock.now = MONDAY + hours * HOUR
        assert quota.wake_parked_work() == []                # before the round's probes: six-hour-old readings
        assert board.round() == []
    assert all(thread(t)["parked"]["on"] == "quota-reset" for t in (p1, p2))
    assert len(board.launched) == 4

    # Thursday 07:30-08:10: Codex's reset window: probes every five minutes; the one after the reset reads Green
    woken_at, near = None, []
    for minutes in range(-30, 11, 5):
        clock.now = CODEX_RESET + minutes * 60
        if clock.now >= CODEX_RESET:
            board.codex(3, CODEX_RESET + 7 * 86400)
        before = board.probes("codex")
        board.round()
        near.append((minutes, board.probes("codex") - before))
        if woken_at is None and not thread(p1).get("parked"):
            woken_at = minutes
    assert near[3:7] == [(-15, 1), (-10, 1), (-5, 1), (0, 1)]       # every five minutes from 15 minutes before
    assert woken_at == 0
    assert board.launched[4:] == [(p1, "codex"), (p2, "codex")]
    assert thread(p2)["engine"] == "codex" and "handoverNote" not in thread(p2)   # it had never run: nothing to hand over
    assert not thread(p1).get("limit") and not thread(p2).get("limit")
    assert quota.view()["accounts"]["codex"]["windows"]["10080m"]["source"] == "probe"
    assert [line for line in orch_lines() if "woke" in line] == [
        f"codex reset (Green): woke 2 parked work threads, nothing for the user to do; on codex: {p1}, {p2}"]
    assert [(d["thread"], d["from"], d["to"]) for d in decisions("quota-reset-wake")] == [
        (p1, "codex", "codex"), (p2, "antigravity", "codex")]
    assert quota.view()["parkedWorkCount"] == 0

    # Thursday afternoon: building resumes on the reset subscription
    clock.now = CODEX_RESET + 6 * HOUR
    board.round()
    w4 = board.new_work("export", "codex")
    assert board.launched[-1] == (w4, "codex")
    assert quota.view()["supervisor"]["reserved"]


def test_cycling_parks_again_and_the_calendar_reset_of_another_subscription_wakes_it(board):
    """The Saturday half of the week: Codex filled up again after its Thursday reset, the supervisor is still kept, and
    only the reset calendar knows when Antigravity resets (its usage command names no reset)."""
    clock = board.clock
    clock.now = CODEX_RESET + 28 * HOUR                     # Friday 12:00
    board.supervisor_run_reports(0.72)
    board.codex(92, CODEX_RESET + 7 * 86400)
    board.agy(91)
    board.round()
    p3 = board.new_work("reports", "codex")
    assert thread(p3)["parked"]["on"] == "quota-reset"
    nxt = quota.view()["nextBuildReset"]
    assert (nxt["engine"], nxt["at"], nxt["source"]) == ("antigravity", continuity._stamp(AGY_RESET), "schedule")
    for hours in (6, 12):                                   # Friday evening and night: Antigravity's reading ages
        clock.now = CODEX_RESET + (28 + hours) * HOUR
        assert quota.wake_parked_work() == []
        assert board.round() == []
    near = []
    for minutes in range(-20, 11, 5):
        clock.now = AGY_RESET + minutes * 60
        if clock.now >= AGY_RESET:
            board.agy(4)
        before = board.probes("agy")
        board.round()
        near.append((minutes, board.probes("agy") - before))
    assert near[1:5] == [(-15, 1), (-10, 1), (-5, 1), (0, 1)]
    assert board.launched == [(p3, "antigravity")]
    assert thread(p3)["engine"] == "antigravity" and not thread(p3).get("parked")
    assert f"antigravity reset (Green): woke 1 parked work thread, nothing for the user to do; on antigravity: {p3}" in orch_lines()
    assert quota.view()["supervisor"]["reserved"]           # supervision stays protected until its own reset on Sunday
    assert quota.route("claude", "orch") == "claude"
    w = board.new_work("next", "codex")
    assert board.launched[-1] == (w, "antigravity")


def test_the_reserve_gives_way_before_its_reset_and_as_a_last_resort_only_when_allowed(board):
    clock = board.clock
    board.codex(91, CODEX_RESET)
    board.agy(30)
    board.round()
    store.state["accounts"]["antigravity"] = {"kind": "limit", "until": continuity._stamp(clock.now + 2 * 86400)}
    board.supervisor_run_reports(0.72)
    assert quota.reserved("claude")
    # a short window about to reset mostly unused: the weekly window still holds the account (no burnSoon, which needs
    # every window to reset soon) and the reserve
    quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.10, "resetsAt": int(clock.now + HOUR)}})
    assert not quota.view()["accounts"]["claude"]["burnSoon"]
    assert quota.reserved("claude")
    assert quota.route("codex") == "codex"                  # Red, but the reserved supervisor is worse without fallback
    assert quota.route("claude", "orch") == "claude"        # (orchestration never looks at the reserve)
    later = continuity._stamp(clock.now + 3 * 86400)
    with store.lock:
        t = {"id": "T9", "engine": "codex", "status": "working", "cwd": str(board.work)}
        assert quota._successor("T9", t, "codex", cloud_only=False, available_cloud=None) == ""
        # the failover and rehome paths (an engine out) keep build work off the supervisor the same way
        assert continuity.next_engine(t, "codex", "work", "T9") == ""
        assert continuity.rehome_target(t, "codex", "work", "T9", before=later)[0] == "antigravity"
    board.settings(**CYCLING, supervisor_allow_work_fallback=True)
    assert quota.route("codex") == "claude"
    assert quota.build_pool() == {"codex": 2, "claude": 1.5, "antigravity": 3}
    assert not quota.exhausted(quota.build_pool())
    with store.lock:
        assert quota._successor("T9", t, "codex", cloud_only=False, available_cloud=None) == "claude"
        assert continuity.next_engine(t, "codex", "work", "T9") == "claude"
        assert continuity.rehome_target(t, "codex", "work", "T9", before=later) == ("claude", "")
    # without the fallback, work waits for an engine that is out rather than going onto the supervisor
    board.settings(**CYCLING)
    with store.lock:
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": continuity._stamp(clock.now + 86400),
                             "when": "tomorrow"})
    assert quota.route("codex") == "codex" and quota.route("antigravity") == "antigravity"
    assert quota.build_pool()["claude"] == 3.5 and quota.view()["buildPool"]["claude"] == "reserved for the supervisor"
    with store.lock:
        store.state["accounts"].pop("codex")
    # its spare allowance is about to reset unused (burnSoon): the reserve gives way
    board.settings(**CYCLING)
    clock.now = CLAUDE_RESET - 3 * HOUR
    board.codex(91, CLAUDE_RESET + 86400)
    board.round()
    board.supervisor_run_reports(0.72)
    assert quota.view()["accounts"]["claude"]["burnSoon"]
    assert not quota.reserved("claude")
    assert quota.route("codex") == "claude"
    clock.now += 40 * 60                                    # no fresh reading since: a stale one only bounds the usage
    assert quota.reserved("claude")                         # from below, so it shows no allowance to spend
    assert quota.route("codex") != "claude"


def test_the_reserve_closes_the_side_doors_and_a_review_on_the_supervisor_finishes_where_it_is(board):
    """While the reserve holds, a work thread moved off the supervisor does not go back after a reset, cloud overflow
    never sends a thread onto it, and only work threads leave it at a turn boundary: a review is read-only and short,
    so it finishes where it is. With the reserve off, the same thread goes back."""
    board.codex(40, CODEX_RESET)
    board.round()
    board.settings(**CYCLING, **{"return": "return"})
    board.supervisor_run_reports(0.72)
    assert quota.reserved("claude")
    past = continuity._stamp(board.clock.now - 60)
    with store.lock:
        store.state["threads"]["W1"] = {"id": "W1", "engine": "codex", "status": "working", "cwd": str(board.work),
                                       "movedFrom": {"from": "claude", "to": "codex", "kind": "reserve",
                                                     "until": past, "at": past}}
    assert continuity.return_due() == [] and thread("W1")["engine"] == "codex"
    on_codex_cloud = {"id": "C1", "engine": "codex", "cloud": True, "cloudProvider": "codex", "status": "working"}
    on_claude_cloud = {"id": "C2", "engine": "claude", "cloud": True, "cloudProvider": "claude", "status": "working"}
    with store.lock:
        assert not cloudoverflow.eligible("C1", on_codex_cloud)        # its other cloud is the reserved supervisor
        assert cloudoverflow.eligible("C2", on_claude_cloud)           # (the other way round is open)
    work = {"id": "W2", "engine": "claude", "status": "working"}
    review = {"id": "R2", "kind": "review", "engine": "claude", "status": "working"}
    assert quota.leave_why("W2", work, "claude") == quota.RESERVE_WHY
    assert quota.leave_why("R2", review, "claude") == ""
    board.settings(**{**CYCLING, "supervisor_reserve_pct": 0}, **{"return": "return"})
    assert continuity.return_due() == ["W1"] and thread("W1")["engine"] == "claude"
    with store.lock:
        assert cloudoverflow.eligible("C1", on_codex_cloud)


def test_a_short_window_about_to_reset_never_lifts_the_reserve_while_the_weekly_window_resets_later(board):
    """Work on the supervisor's short window spends its weekly window too: the reserve gives way only on the
    account-wide burnSoon, when every window resets soon with a quarter of the most used one left."""
    board.round()
    now = board.clock.now

    def reading(window, used, resets):
        quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": window, "utilization": used, "resetsAt": int(resets)}})

    reading("five_hour", 0.72, now + HOUR)                  # at the 70 % reserve, 28 % left, resetting within the hour
    reading("seven_day", 0.60, now + 6 * 86400)             # below the reserve, resetting in six days
    assert not quota.view()["accounts"]["claude"]["burnSoon"]
    assert quota.reserved("claude")
    assert quota.build_rank("claude") == 3.5 and quota.prefer(["claude", "antigravity"]) == ["antigravity"]
    reading("seven_day", 0.60, now + 2 * HOUR)              # both windows reset soon: the spare allowance would expire
    assert quota.view()["accounts"]["claude"]["burnSoon"]
    assert not quota.reserved("claude")
    reading("five_hour", 0.80, now + HOUR)                  # (less than a quarter left: nothing worth spending)
    assert not quota.view()["accounts"]["claude"]["burnSoon"] and quota.reserved("claude")


def test_a_hand_over_skips_an_engine_whose_stale_red_reading_still_holds(board):
    """With pool cycling a stale Red reading keeps an engine out of the build pool until its reset. A Red hand-over
    judges the successor the same way: it goes to the Green engine, not to the one whose last reading was Red."""
    board.settings(**{**CYCLING, "supervisor_reserve_pct": 0})
    board.supervisor_run_reports(0.93)                      # Claude Red, read by the orchestrator's run ...
    board.clock.now += 40 * 60                              # ... 40 minutes ago (stale), its reset days away
    board.codex(91, CODEX_RESET)
    board.agy(30)
    board.round()
    assert quota.build_pool() == {"codex": 2, "claude": 2, "antigravity": 0}
    assert quota.level("claude", hold=True) == "red"        # (held until its reset, for routing too)
    assert quota.level("claude") == "yellow"                # (a Red handover needs a fresh reading)
    assert quota.route("codex") == "antigravity"
    red_repo = repo(board.tmp)
    store.state["threads"]["T7"] = {"id": "T7", "title": "schema", "engine": "codex", "status": "working",
                                    "run": "idle", "cwd": str(red_repo)}
    store.state["messages"].append({"id": "t7-done", "thread": "T7", "state": "answered", "principal": "board",
                                    "text": "Build the schema.", "answer": "Built half.", "at": store.now()})
    ownbranches.record("T7", "git checkout -b work")
    with store.lock:
        assert quota.red_handover("T7", thread("T7"), "t7-done") == "antigravity"
    assert thread("T7")["engine"] == "antigravity" and thread("T7")["failovers"][-1]["wip"]
    assert [d["to"] for d in decisions("red-handover") if d["thread"] == "T7"] == ["antigravity"]


def test_a_review_never_goes_to_the_supervisor_kept_for_supervision_unless_the_fallback_allows_it(board, monkeypatch):
    """The only reviewer left is the supervisor past its reserve: without supervisor_allow_work_fallback no review
    starts on it (the request is answered, nothing is created); with the fallback it takes the review as a last
    resort, and a reviewer that is not reserved takes it first."""
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "review": ["claude"]}})
    board.supervisor_run_reports(0.72)
    board.round()
    work = repo(board.tmp)
    store.state["threads"]["T1"] = {"id": "T1", "title": "api", "engine": "codex", "status": "working", "run": "idle",
                                    "cwd": str(work), "decisionRevision": 0}
    made = []

    def new_thread(*a, **kw):
        on_created = kw.pop("on_created", None)
        rtid = f"R{len(made) + 1}"
        made.append(kw)
        store.state["threads"][rtid] = {"id": rtid, "kind": "review", "reviewOf": "T1", "cwd": str(work), **kw}
        if on_created:
            on_created(rtid)
        return rtid

    monkeypatch.setattr(threads, "new_thread", new_thread)

    def ask(n):
        msg = {"id": f"rq{n}", "thread": "T1", "text": "Independent quality review", "state": "queued",
               "review": "quality", "at": store.now()}
        store.state["messages"].append(msg)
        return msg, reviews.spawn_review("T1", msg, "quality")

    assert quota.prefer(["claude"]) == [] and reviews.review_candidates("codex") == []
    assert reviews.reviewer_engine(thread("T1")) == ""
    msg, child = ask(1)
    assert child == "" and made == [] and msg["state"] == "answered"
    assert msg["answer"].startswith("No quality review started: no reviewer can take it now")
    assert decisions("review-not-started")[-1]["thread"] == "T1"
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "review": ["claude", "codex"]}})
    assert reviews.reviewer_engine(thread("T1")) == "codex"             # another reviewer is ready: it takes it
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "review": ["claude"]},
                      "supervisor_allow_work_fallback": True})
    assert quota.prefer(["claude"]) == ["claude"]
    msg, child = ask(2)
    assert child == "R1" and made[-1]["engine"] == "claude"


def test_an_outage_cleared_by_the_comeback_probe_wakes_parked_work(board, monkeypatch):
    """The fixture-agent engine's real one-shot answers comeback's probe; parked work goes on on it at once."""
    monkeypatch.setenv("BOARD_FIXTURE_AGENT", "1")
    monkeypatch.setenv("BOARD_FIXTURE_DECIDER_MODE", "stub")
    engine = "fixture-agent"
    board.settings(enabled=True, pool_cycling=True, quota_probes=False, order={"work": [engine]})
    with store.lock:
        continuity.mark_out({"engine": engine, "kind": "limit", "until": continuity._stamp(board.clock.now + 3 * 86400),
                             "when": "in 3 days"})
    monkeypatch.setattr(comeback, "STARTED", board.clock.now + 1)
    tid = board.new_work("probe me", engine)
    assert thread(tid)["parked"]["on"] == "quota-reset"
    assert quota.view()["nextBuildReset"]["source"] == "out"
    assert comeback.tick(board.clock.now + 60) == [engine]
    assert board.launched == [(tid, engine)]
    assert not thread(tid).get("parked")
    assert any(line.startswith(f"{engine} reset (Green): woke 1 parked work thread") for line in orch_lines())


def test_only_board_work_parks_and_turning_cycling_off_releases_it(board):
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.95)
    board.round()
    assert quota.exhausted(quota.build_pool())
    store.state["threads"]["RV"] = {"id": "RV", "kind": "review", "engine": "codex", "status": "working"}
    msg = {"id": "rv1", "thread": "RV", "state": "queued", "principal": "board"}
    assert not quota.hold_for_reset("RV", msg)              # reviews have their own fallbacks
    assert "parked" not in store.state["threads"]["RV"]
    store.state["threads"]["P1"] = {"id": "P1", "engine": "pi", "status": "working"}
    assert not quota.hold_for_reset("P1", {"id": "p1", "thread": "P1", "state": "queued", "principal": "board"})
    assert "parked" not in store.state["threads"]["P1"]     # an engine outside the work order is not the pool's
    tid = board.new_work("wait", "codex")
    assert thread(tid)["parked"]["on"] == "quota-reset"
    # the user writes to it: their message starts the thread, whatever the pool says (threads.enqueue starts it)
    user = {"id": "u1", "thread": tid, "state": "queued", "principal": "user", "text": "go"}
    store.state["messages"].append(user)
    assert not quota.hold_for_reset(tid, user)
    assert not thread(tid).get("parked") and not thread(tid).get("limit")
    assert "quotaPass" not in first_message(tid)            # the board's parked message gets no pass past the pool
    user["state"] = "answered"
    assert quota.hold_for_reset(tid, first_message(tid))   # after the user's turn it waits for a reset again
    # the user starts it past its park (Run all, send now or the play key lift it): it runs once
    with store.lock:
        quota.lift_park(tid, thread(tid), first_message(tid), "Run all")
    assert not thread(tid).get("parked") and not thread(tid).get("limit")
    assert not quota.hold_for_reset(tid, first_message(tid))
    assert quota.hold_for_reset(tid, first_message(tid))   # a later start by the board parks it again
    assert decisions("quota-reset-park-lifted")[-1]["reason"].startswith("the user's Run all starts the message")
    # the play key on a thread that is not parked: its continue starts past the spent pool as well (a user's click)
    with store.lock:
        quota._unpark(thread(tid))
    go = {"id": "k1", "thread": tid, "state": "queued", "principal": "board", "auto": True, "text": "continue",
          "at": store.now()}
    store.state["messages"].append(go)
    with store.lock:
        quota.lift_park(tid, thread(tid), go, "play key")
    assert not quota.hold_for_reset(tid, go)
    go["state"] = "answered"
    assert quota.hold_for_reset(tid, first_message(tid))   # the board's own message waits for a reset again
    # its rest's mark taken off (another message of the thread went on): it still counts as parked for its wake
    with store.lock:
        thread(tid).pop("limit")
        assert quota.waiting_for_reset(tid, thread(tid))
        assert tid not in status.surface_stagnant_at_start()   # the stuck-thread check asks the user nothing
    assert thread(tid)["status"] == "working" and not thread(tid).get("options")
    assert quota.view()["parkedWorkCount"] == 1
    # pool cycling turned off while it waits: the next round starts it where it is
    board.settings(**{**CYCLING, "pool_cycling": False})
    assert quota.wake_parked_work() == [tid]
    assert board.launched[-1] == (tid, "codex")
    assert any(line.startswith("pool cycling is off: 1 parked work thread") for line in orch_lines())


def test_a_parked_thread_keeps_one_park_its_messages_their_order_and_only_the_user_or_the_wake_pass_it(board):
    """A board message that comes while the thread is parked stays queued behind the parked one: one park, one line
    for the orchestrator. Something else clearing the park (any run start on the thread does) gives no pass past the
    spent pool; the user's Run all, send now or play key and an option they click do, once. The wake starts the
    oldest parked message first, and every later one checks the pool again when its turn comes."""
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.95)
    board.round()
    tid = board.new_work("two", "codex")
    first = first_message(tid)
    assert thread(tid)["parked"]["msg"] == first["id"]
    later = {"id": "b1", "thread": tid, "state": "queued", "principal": "board", "text": "Findings of the review: ...",
             "at": store.now()}
    store.state["messages"].append(later)
    assert quota.hold_for_reset(tid, later)
    assert thread(tid)["parked"]["msg"] == first["id"] and later["state"] == "queued"
    assert len([d for d in decisions("quota-reset-park") if d["thread"] == tid]) == 1
    assert len([line for line in orch_lines() if line.startswith("all build engines Red or out")]) == 1
    with store.lock:                                        # a review turn on the thread cleared its park and rest
        thread(tid).pop("parked")
        thread(tid).pop("limit")
    assert quota.hold_for_reset(tid, first)                # no pass: the queue's next message parks again ...
    assert quota.hold_for_reset(tid, later)                # ... and the later one stays behind it
    assert thread(tid)["parked"]["msg"] == first["id"]
    with store.lock:                                        # the user's Run all lifts it for the message it starts
        quota.lift_park(tid, thread(tid), first, "Run all")
    assert not quota.hold_for_reset(tid, first)
    first["state"] = "answered"
    assert quota.hold_for_reset(tid, later)                # the next one checks the pool again: still spent
    assert thread(tid)["parked"]["msg"] == "b1"
    click = {"id": "c1", "thread": tid, "state": "queued", "principal": "board", "via": "button", "text": "Fix these"}
    store.state["messages"].append(click)
    with store.lock:
        assert not quota.waiting_for_reset(tid, thread(tid))  # the user's click is queued: nothing waits for a reset
    assert not quota.hold_for_reset(tid, click)
    assert not thread(tid).get("parked")
    click["state"] = "answered"
    assert quota.hold_for_reset(tid, later)                # after the user's turn the board's message waits again
    newest = {"id": "b2", "thread": tid, "state": "queued", "principal": "board", "text": "continue", "at": store.now()}
    store.state["messages"].append(newest)
    assert quota.hold_for_reset(tid, newest) and thread(tid)["parked"]["msg"] == "b1"
    board.clock.now = CODEX_RESET + 60                      # Codex resets: the oldest parked message starts first
    board.codex(3, CODEX_RESET + 7 * 86400)
    board.round()
    assert board.launched == [(tid, "codex")]
    assert later["state"] == "answered" and newest["state"] == "queued" and "quotaPass" not in newest
    assert thread(tid)["now"] == "woken: codex can take build work again"


def test_a_parked_thread_none_of_whose_engines_can_run_here_waits_for_its_rest_then_starts_where_it_is(board,
                                                                                                          monkeypatch):
    """A parked thread's pool can come back empty (every program of the work order missing, or every engine over its
    cost cap). The wake leaves it to its rest's timer and still wakes the others; once that timer's mark is gone, the
    pool rule no longer applies to it (as at a first start): it starts where it is, without a reset line."""
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.95)
    board.round()
    stuck = board.new_work("stuck", "codex")
    other = board.new_work("other", "codex")
    with store.lock:
        thread(stuck)["noProgramHere"] = True
    real_ready = quota.local_ready
    monkeypatch.setattr(quota, "local_ready", lambda snap=None, kind="work": frozenset() if (snap or {}).get(
        "noProgramHere") else real_ready(snap, kind))
    board.clock.now = CODEX_RESET + 60
    board.codex(3, CODEX_RESET + 7 * 86400)
    board.round()
    assert board.launched == [(other, "codex")]
    assert thread(stuck)["parked"]["on"] == "quota-reset" and first_message(stuck)["state"] == "queued"
    with store.lock:                                        # its rest's mark came off (another message went on)
        thread(stuck).pop("limit")
    assert quota.wake_parked_work() == [stuck]
    assert board.launched[-1] == (stuck, "codex") and thread(stuck)["now"] == quota.NO_POOL
    assert [line for line in orch_lines() if "woke" in line] == [
        f"codex reset (Green): woke 1 parked work thread, nothing for the user to do; on codex: {other}"]


def test_parked_cloud_work_goes_to_the_provider_that_reset_its_session_pushing_its_work_first(board, monkeypatch):
    """Cloud work parked on the supervisor's provider (kept for supervision) while Codex was Red. Codex resets: the
    thread that never started gets a fresh session on Codex at once; the one with a session first pushes its work in
    one turn on its old provider, and its parked message starts on Codex once origin holds that commit. Neither
    spends the supervisor's reserve on its build turn."""
    monkeypatch.setattr(quota.cloud, "available_providers", lambda: frozenset({"claude", "codex"}))
    monkeypatch.setattr(quota.cloud, "available", lambda e: e in ("claude", "codex"))
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.72)
    board.round()
    work = repo(board.tmp)
    asked = {}
    for tid, extra in (("C1", {}), ("C2", {"cloudSid": "session-2", "branch": "feature/c2"})):
        store.state["threads"][tid] = {"id": tid, "title": tid, "engine": "claude", "cloud": True,
                                       "cloudProvider": "claude", "status": "working", "run": "idle",
                                       "cwd": str(work), **extra}
        asked[tid] = {"id": f"{tid.lower()}-go", "thread": tid, "state": "queued", "principal": "board",
                      "text": "Build the next part.", "at": store.now()}
        store.state["messages"].append(asked[tid])
    store.state["messages"].insert(0, {"id": "c2-done", "thread": "C2", "state": "answered", "principal": "board",
                                       "text": "Build the first part.", "answer": "Built it.", "at": store.now()})
    ownbranches.record("C2", "git checkout -b feature/c2")
    for tid in ("C1", "C2"):
        board.start(tid, asked[tid])
        assert thread(tid)["parked"]["on"] == "quota-reset" and asked[tid]["state"] == "queued"
    assert board.launched == []
    board.clock.now = CODEX_RESET + 60                       # Codex resets: its probe reads Green
    board.codex(3, CODEX_RESET + 7 * 86400)
    board.round()
    # the fresh one runs on Codex; the one with a session runs only its push turn on Claude
    assert board.launched == [("C1", "codex"), ("C2", "claude")]
    assert thread("C1")["cloudProvider"] == "codex" and "handoverNote" not in thread("C1")
    pending = thread("C2")["redHandover"]
    assert (pending["from"], pending["to"], pending["why"], pending["pool"]) == (
        "claude", "codex", quota.RESERVE_WHY, True)
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    assert push["redHandover"] and "git push origin HEAD:feature/c2" in push["text"]
    assert asked["C2"]["state"] == "queued" and "quotaPass" not in asked["C2"]
    assert [line for line in orch_lines() if "woke" in line] == [
        "codex reset (Green): woke 2 parked work threads, nothing for the user to do; on codex: C1, C2"]
    # the push turn ended and origin holds its commit: the thread leaves the session; its parked message runs on Codex
    proof = {"sha": "a" * 40, "subject": quota.WIP_SUBJECT.format(new="codex"), "token": pending["token"],
             "note": "done: the first part; next: the second", "branch": pending["branch"]}
    with store.lock:
        assert quota.red_handover("C2", thread("C2"), push["id"], available_cloud=frozenset({"claude", "codex"}),
                                  wip_proof=proof) == "codex"
    assert thread("C2")["cloudProvider"] == "codex" and thread("C2")["movedFrom"]["kind"] == "reserve"
    assert "feature/c2 is at aaaaaaaaaaaa" in thread("C2")["handoverNote"]
    board.start("C2", asked["C2"])
    assert board.launched[-1] == ("C2", "codex") and asked["C2"]["state"] == "answered"
    # a session on a provider that takes build work again goes on there; a local thread moves to the greenest engine,
    # unless somebody moved it meanwhile
    settings, now = continuity.settings(), board.clock.now
    pool = {"codex": 0, "claude": 3.5, "antigravity": 2}
    with store.lock:
        on_yellow = {"cloud": True, "cloudProvider": "codex", "engine": "codex", "cloudSid": "s",
                     "parked": {"on": "quota-reset", "onEngine": "codex"}}
        assert quota._wake_target(on_yellow, {"codex": 1, "claude": 0}, now, settings) == "codex"
        local = {"engine": "antigravity", "parked": {"on": "quota-reset", "onEngine": "antigravity"}}
        assert quota._wake_target(local, pool, now, settings) == "codex"
        moved = {"engine": "antigravity", "parked": {"on": "quota-reset", "onEngine": "claude"}}
        assert quota._wake_target(moved, pool, now, settings) == "antigravity"


def _parked_cloud_session(board, monkeypatch, red=False):
    """A cloud thread on the reserved Claude (`red`: on a Claude that is Red, with no reserve), in a real clone of a bare
    origin, parked while Codex is Red; Codex has just reset (no wake ran yet). Returns (git, work, asked)."""
    monkeypatch.setattr(quota.cloud, "available_providers", lambda: frozenset({"claude", "codex"}))
    monkeypatch.setattr(quota.cloud, "available", lambda e: e in ("claude", "codex"))
    if red:
        board.settings(**{**CYCLING, "supervisor_reserve_pct": 0})
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.93 if red else 0.72)
    board.round()

    def git(*args, cwd=None):
        return subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, check=True, capture_output=True,
                              text=True).stdout.strip()

    origin, work = board.tmp / "origin.git", board.tmp / "c3"
    git("init", "-q", "--bare", str(origin))
    git("clone", "-q", str(origin), str(work))
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        git("config", key, value, cwd=work)
    git("checkout", "-q", "-b", "feature/c3", cwd=work)
    git("commit", "-q", "--allow-empty", "-m", "the first part", cwd=work)
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)
    store.state["threads"]["C3"] = {"id": "C3", "title": "C3", "engine": "claude", "cloud": True, "cloudProvider": "claude",
                                    "cloudSid": "session-3", "branch": "feature/c3", "status": "working", "run": "idle",
                                    "cwd": str(work)}
    store.state["messages"].append({"id": "c3-done", "thread": "C3", "state": "answered", "principal": "board",
                                    "text": "Build the first part.", "answer": "Built it.", "at": store.now()})
    asked = {"id": "c3-go", "thread": "C3", "state": "queued", "principal": "board", "text": "Build the next part.",
             "at": store.now()}
    store.state["messages"].append(asked)
    ownbranches.record("C3", "git checkout -b feature/c3")
    board.start("C3", asked)
    assert thread("C3")["parked"]["on"] == "quota-reset"
    board.clock.now = CODEX_RESET + 60                       # Codex resets
    board.codex(3, CODEX_RESET + 7 * 86400)
    return git, work, asked


def _woken_session_with_its_push_on_the_way(board, monkeypatch, red=False):
    """A parked cloud thread on the reserved Claude (`red`: on a Red Claude, no reserve), woken by Codex's reset onto
    Codex: its session's push turn ran and committed the hand-over on a real clone of a bare origin, but the commit is
    not on origin when the turn ends. Returns (git, work, asked, sha)."""
    git, work, asked = _parked_cloud_session(board, monkeypatch, red)
    board.round()
    assert board.launched == [("C3", "claude")]              # only the session's push turn, on its own provider
    pending = thread("C3")["redHandover"]
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    # the session commits its work with the hand-over note and says so, but the commit is not on origin yet
    git("commit", "-q", "--allow-empty", "-m", quota.WIP_SUBJECT.format(new="codex"),
        "-m", "done: the first part; next: the second", "-m", f"Board-Handover: {pending['token']}", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work)
    push["answer"] = f"Committed the hand-over.\nWIP-SHA: {sha}\n"
    proof = quota.verify_wip("C3", thread("C3"), push["answer"])
    assert proof["error"] == "origin does not point to this turn's hand-over revision"
    board.clock.now += 40 * 60                               # (the push turn waited for a slot: the wait starts now)
    with store.lock:                                         # the push turn ends (finish_turn's hand-over step)
        assert quota.red_handover("C3", thread("C3"), push["id"], available_cloud=frozenset({"claude", "codex"}),
                                  wip_proof=proof) == ""
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"], t["redHandover"]["awaiting"], t["parked"]["on"]) == (
        "claude", "session-3", True, "quota-reset")
    return git, work, asked, sha


def test_a_woken_cloud_session_waits_for_its_push_on_a_real_origin_then_moves_once(board, monkeypatch):
    """A real bare origin and the board's own push check (verify_wip: git fetch, ls-remote and log against origin).
    The session's push turn ends before its commit is on origin: the thread stays put on its session, its parked
    message waits and no second push turn is asked for. Once the commit reaches origin, the next round moves the thread
    to Codex once and its parked message runs there exactly once."""
    git, work, asked, sha = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    board.start("C3", asked)                                 # the queue's next start: it waits for origin
    board.round()                                            # the next round looks at origin again: still not there
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    assert thread("C3")["cloudProvider"] == "claude" and thread("C3")["redHandover"]["awaiting"]
    assert len([m for m in store.state["messages"] if m["thread"] == "C3" and m.get("redHandover")]) == 1
    assert len(decisions("red-handover-waiting")) == 1 and not decisions("red-handover")
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the push reaches origin
    board.round()
    assert board.launched == [("C3", "claude"), ("C3", "codex")] and asked["state"] == "answered"
    t = thread("C3")
    assert t["cloudProvider"] == "codex" and "cloudSid" not in t and not t.get("parked") and "redHandover" not in t
    assert t["movedFrom"]["wip"] == sha and t["movedFrom"]["kind"] == "reserve"
    assert f"feature/c3 is at {sha[:12]}" in t["handoverNote"] and "next: the second" in t["handoverNote"]
    board.round()                                            # nothing moves or runs again
    assert board.launched == [("C3", "claude"), ("C3", "codex")]
    assert [d["to"] for d in decisions("red-handover")] == ["codex"]
    assert len(decisions("red-handover-push")) == 1 and len(decisions("quota-reset-wake")) == 1
    assert len([line for line in orch_lines() if "woke" in line]) == 1


def _push_turn_ends(git, work, *, on_origin):
    """The session's pending hand-over push turn commits the hand-over; with on_origin the commit reaches origin. The
    turn ends (finish_turn's hand-over step). Returns the commit."""
    pending = thread("C3")["redHandover"]
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    git("commit", "-q", "--allow-empty", "-m", quota.WIP_SUBJECT.format(new="codex"),
        "-m", "done: the first part; next: the second", "-m", f"Board-Handover: {pending['token']}", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work)
    if on_origin:
        git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)
    push["answer"] = f"Committed the hand-over.\nWIP-SHA: {sha}\n"
    proof = quota.verify_wip("C3", thread("C3"), push["answer"])
    with store.lock:
        quota.red_handover("C3", thread("C3"), push["id"], available_cloud=frozenset({"claude", "codex"}),
                           wip_proof=proof)
    return sha


def test_a_woken_cloud_session_whose_push_never_reaches_origin_keeps_its_park_and_pushes_again_later(board, monkeypatch):
    """The hand-over commit never reaches origin: every round checks origin again until POOL_PUSH_WAIT is over, then
    the board stops waiting. Claude is still kept for supervision, so the parked build message does not run there: the
    thread keeps its session (nothing it did is left behind) and its park, and whatever starts the message meanwhile
    leaves it parked. POOL_PUSH_WAIT later the session is asked for one more push (ORCH hears of no second reset);
    that one reaches origin, so the thread moves to Codex once and its parked message runs there exactly once."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    started = board.clock.now
    board.clock.now = started + quota.POOL_PUSH_WAIT - 60
    board.round()                                            # still inside the wait: it keeps waiting
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    assert thread("C3")["redHandover"]["awaiting"] and thread("C3")["parked"]["on"] == "quota-reset"
    board.clock.now = started + quota.POOL_PUSH_WAIT + 60
    board.round()                                            # the wait is over: no build turn on the kept Claude
    gave_up = board.clock.now
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and "quotaPass" not in asked
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and "redHandover" not in t
    assert t["parked"]["on"] == "quota-reset" and t["parked"]["pushTries"] == 1
    assert t["parked"]["pushRetry"] == continuity._stamp(gave_up + quota.POOL_PUSH_WAIT)
    unverified = decisions("red-handover-unverified")
    assert len(unverified) == 1 and unverified[0]["parked"] and unverified[0]["tries"] == 1
    board.start("C3", asked)                                 # whatever starts it meanwhile: it stays parked
    board.clock.now = gave_up + quota.POOL_PUSH_WAIT - 60
    board.round()
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and thread("C3")["parked"]
    assert len(decisions("red-handover-push")) == 1
    events.events_box()["pending"].clear()                   # (ORCH read its lines: an identical one would merge)
    board.clock.now = gave_up + quota.POOL_PUSH_WAIT + 1
    board.round()                                            # the next try: one more push turn on the session
    assert board.launched == [("C3", "claude"), ("C3", "claude")] and asked["state"] == "queued"
    assert thread("C3")["redHandover"]["pool"] and [d["tries"] for d in decisions("red-handover-retry")] == [1]
    assert not [line for line in orch_lines() if "woke" in line] and len(decisions("quota-reset-wake")) == 1
    sha = _push_turn_ends(git, work, on_origin=True)         # this push reaches origin
    board.start("C3", asked)                                 # the queue's next start: it runs on Codex
    assert board.launched[-1] == ("C3", "codex") and asked["state"] == "answered"
    t = thread("C3")
    assert t["cloudProvider"] == "codex" and t["movedFrom"]["wip"] == sha and not t.get("parked")
    board.round()                                            # nothing moves or runs again
    assert board.launched == [("C3", "claude"), ("C3", "claude"), ("C3", "codex")]
    assert [d["to"] for d in decisions("red-handover")] == ["codex"]


def test_a_session_whose_pushes_keep_failing_gets_no_more_after_its_tries_and_waits_for_its_provider(board, monkeypatch):
    """Every push of the session misses origin: it is asked again POOL_PUSH_WAIT after the first failed one, then twice
    that, and after POOL_PUSH_TRIES pushes no more; ORCH hears that once. The parked build message never runs on the
    kept Claude, whatever starts it. Once Claude takes build work again (its week resets), the parked message runs on
    its session, once."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    delays = []
    for n in range(1, quota.POOL_PUSH_TRIES + 1):
        board.clock.now += quota.POOL_PUSH_WAIT + 60
        board.round()                                        # its wait is over: the park stays
        park = thread("C3")["parked"]
        assert park["pushTries"] == n and asked["state"] == "queued" and "redHandover" not in thread("C3")
        if n == quota.POOL_PUSH_TRIES:
            break
        delays.append(continuity._secs(park["pushRetry"]) - board.clock.now)
        board.clock.now = continuity._secs(park["pushRetry"])
        board.round()                                        # the next push turn
        _push_turn_ends(git, work, on_origin=False)
    assert delays == [quota.POOL_PUSH_WAIT, 2 * quota.POOL_PUSH_WAIT]
    assert board.launched == [("C3", "claude")] * quota.POOL_PUSH_TRIES
    park = thread("C3")["parked"]
    assert park["pushStopped"] and "pushRetry" not in park
    stopped = [line for line in orch_lines() if "did not go through" in line]
    assert len(stopped) == 1 and f"in {quota.POOL_PUSH_TRIES} pushes" in stopped[0]
    assert "to take build work again" in thread("C3")["parked"]["note"]       # (what ORCH reads it waits for)
    board.clock.now += 6 * HOUR
    board.round()
    board.start("C3", asked)
    assert board.launched == [("C3", "claude")] * quota.POOL_PUSH_TRIES and asked["state"] == "queued"
    assert len(decisions("red-handover-push")) == quota.POOL_PUSH_TRIES       # (each push turn, the first included)
    assert len(decisions("red-handover-retry")) == quota.POOL_PUSH_TRIES - 1
    board.clock.now = CLAUDE_RESET + 120                     # Claude's week resets: it takes build work again
    board.supervisor_run_reports(0.05, CLAUDE_RESET + 7 * 86400)
    board.round()
    assert board.launched[-1] == ("C3", "claude") and len(board.launched) == quota.POOL_PUSH_TRIES + 1
    t = thread("C3")
    assert asked["state"] == "answered" and (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3")
    assert not t.get("parked") and not decisions("red-handover")
    board.round()
    assert len(board.launched) == quota.POOL_PUSH_TRIES + 1


def test_with_the_reserves_fallback_a_failed_hand_over_runs_on_the_session_only_once_no_other_provider_can(board,
                                                                                                         monkeypatch):
    """supervisor_allow_work_fallback is the owner's explicit exception: the kept supervisor takes build work as a last
    resort, only while no other engine can. Turned on while the push was on its way, the wait's end keeps the parked
    message off the session while Codex can still take it (and whatever starts it); once Codex is Red too, the next
    round runs it on the session, once."""
    _, _, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    board.settings(**CYCLING, supervisor_allow_work_fallback=True)
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()
    t = thread("C3")
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and "quotaPass" not in asked
    assert t["parked"]["on"] == "quota-reset" and t["parked"]["pushTries"] == 1 and "redHandover" not in t
    board.start("C3", asked)                                 # whatever starts it: no turn on the kept Claude
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    board.codex(93, CODEX_RESET + 7 * 86400)                 # Codex is Red: no other provider can take it
    board.clock.now += HOUR                                  # (the next probe of Codex reads it)
    board.round()
    assert board.launched == [("C3", "claude"), ("C3", "claude")] and asked["state"] == "answered"
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and not t.get("parked")
    assert len(decisions("red-handover-unverified")) == 1 and not decisions("red-handover")
    board.round()
    assert len(board.launched) == 2


def _providers(monkeypatch, *names):
    ready = frozenset(names)
    monkeypatch.setattr(quota.cloud, "available_providers", lambda: ready)
    monkeypatch.setattr(quota.cloud, "available", lambda e: e in ready)


def test_a_park_kept_after_a_failed_push_survives_rounds_with_providers_missing(board, monkeypatch):
    """The park kept after a failed push holds through rounds where provider checks fail: with no provider at all (an
    empty pool) the parked message does not start on the kept Claude, and with only Claude missing the thread does not
    move to Codex without its session's unpushed work. Once both answer again, the next push comes at its time."""
    _, _, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()                                            # gave up: the park stays
    retry = continuity._secs(thread("C3")["parked"]["pushRetry"])
    _providers(monkeypatch)                                  # no provider answers its check
    board.round()
    board.start("C3", asked)
    _providers(monkeypatch, "codex")                         # only Claude's check fails
    board.round()
    board.start("C3", asked)
    t = thread("C3")
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and t["parked"]["pushTries"] == 1
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and "to run its session again" in t["now"]
    for names in (("claude",), ("claude", "codex")):        # Claude answers again (Codex not yet; then both)
        _providers(monkeypatch, *names)
        board.round()                                        # what it waits for comes back
        t = thread("C3")
        assert "next hand-over push" in t["now"] and "next hand-over push" in t["parked"]["note"]
        assert t["parked"]["until"] == t["parked"]["pushRetry"] and "out or unavailable" not in t["parked"]["why"]
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    board.clock.now = retry + 1
    board.round()
    assert board.launched == [("C3", "claude"), ("C3", "claude")] and thread("C3")["redHandover"]["pool"]


def test_a_re_park_keeps_the_count_of_failed_pushes(board, monkeypatch):
    """A failed push is counted on the park (its tries and the next try's time). Codex can't be reached and the
    parked message is started meanwhile (a restart's queue, say): the pool is spent, so it is parked again, the count
    kept. Once Codex is back the session is not asked again before the next try's time."""
    _, _, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()                                            # gave up: one failed push counted
    retry = thread("C3")["parked"]["pushRetry"]
    _providers(monkeypatch, "claude")                        # Codex unreachable: every build provider is spent
    board.start("C3", asked)
    park = thread("C3")["parked"]
    assert asked["state"] == "queued" and park["on"] == "quota-reset" and (park["pushTries"], park["pushRetry"]) == (
        1, retry)
    assert len(decisions("quota-reset-park")) == 1             # (the same message parked again: nothing new logged)
    _providers(monkeypatch, "claude", "codex")
    board.round()                                            # Codex is back before the next try's time: no push yet
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    board.clock.now = continuity._secs(retry) + 1
    board.round()
    assert board.launched == [("C3", "claude")] * 2 and [d["tries"] for d in decisions("red-handover-retry")] == [1]


def test_a_hand_over_cancelled_at_its_end_counts_as_a_try(board, monkeypatch):
    """The push reaches origin, but when its end is checked Codex can't take the thread (unreachable): the hand-over is
    cancelled and the park stays, with a try counted, so the session is not asked again at once."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the push reaches origin
    _providers(monkeypatch, "claude")                        # ...and Codex can't be reached when it is checked
    board.round()
    t = thread("C3")
    cancelled = decisions("red-handover-cancelled")
    assert len(cancelled) == 1 and "it waits for" in cancelled[0]["reason"] and "redHandover" not in t
    assert t["parked"]["pushTries"] == 1 and asked["state"] == "queued" and t["cloudProvider"] == "claude"
    _providers(monkeypatch, "claude", "codex")
    board.round()
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    board.clock.now = continuity._secs(thread("C3")["parked"]["pushRetry"]) + 1
    board.round()
    assert board.launched == [("C3", "claude")] * 2


def test_a_parked_thread_that_does_not_leave_its_session_gets_no_push_turn(board, monkeypatch):
    """A thread with an adopted pull request never hands over (_cloud_switch would cancel it every time): the wake
    asks its session for no push turn at all, and its parked build message stays off the kept Claude until Claude
    takes build work again; then it runs on its session, once."""
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    thread("C3")["adoptedPr"] = {"number": 7, "repo": "o/r"}
    for _ in range(3):
        board.round()
        board.start("C3", asked)
    assert board.launched == [] and asked["state"] == "queued" and not decisions("red-handover-push")
    assert "does not leave its session" in thread("C3")["now"] and thread("C3")["parked"]["on"] == "quota-reset"
    board.clock.now = CLAUDE_RESET + 120                     # Claude's week resets: it takes build work again
    board.supervisor_run_reports(0.05, CLAUDE_RESET + 7 * 86400)
    board.round()
    assert board.launched == [("C3", "claude")] and asked["state"] == "answered" and not thread("C3").get("parked")


def test_a_push_turn_that_ends_without_its_hand_over_step_is_checked_and_counted(board, monkeypatch):
    """The session's push turn breaks off (failed), so its end never reaches the hand-over step. The board notices it
    and, PUSH_STUCK_SECS later, checks it like an awaited push: it proves nothing, so a try is counted and the park
    stays, instead of the parked message waiting behind a hand-over that never ends."""
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    board.round()                                            # the wake: the session's push turn
    pending = thread("C3")["redHandover"]
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    push.update(state="failed", answer="")                   # it broke off
    board.round()                                            # seen ended once: not yet
    assert thread("C3")["redHandover"].get("stuckSince") and asked["state"] == "queued"
    board.clock.now += quota.PUSH_STUCK_SECS + 1
    board.round()                                            # counted as ended: checked, it proves nothing
    t = thread("C3")
    assert "redHandover" not in t and t["parked"]["pushTries"] == 1 and asked["state"] == "queued"
    assert board.launched == [("C3", "claude")] and decisions("red-handover-unverified")[0]["parked"]


def _refusing_pushes(monkeypatch):
    """The policy refuses `git push` (only that) while switch["on"]."""
    from board import policy
    real, switch = policy.command_verdict, {"on": True}

    def verdict(cmd, *args, **kwargs):
        if switch["on"] and str(cmd).startswith("git push"):
            return SimpleNamespace(action="deny")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(policy, "command_verdict", verdict)
    return switch


def test_a_refused_hand_over_push_keeps_the_park_until_a_push_is_allowed(board, monkeypatch):
    """The policy refuses the session's hand-over push, so no push turn is queued: the parked build message gets no pass
    onto the kept Claude. It stays parked (said once), also when its rest's timer or anything else starts it; every
    round asks the policy again, and once a push is allowed the session pushes first, its message still parked."""
    switch = _refusing_pushes(monkeypatch)
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    board.round()                                            # Codex is back: the wake would hand the thread over
    assert board.launched == [] and asked["state"] == "queued" and "quotaPass" not in asked
    t = thread("C3")
    assert t["parked"]["on"] == "quota-reset" and t["parked"]["pushRefused"] and "redHandover" not in t
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3")
    board.clock.now = CODEX_RESET + 120                      # past the rest's end: its timer starts the message
    board.round()
    board.start("C3", asked)
    assert board.launched == [] and asked["state"] == "queued" and thread("C3")["parked"]
    assert len(decisions("red-handover-refused")) == 1 and not decisions("quota-reset-wake")
    assert not decisions("red-handover-push")
    refused = [line for line in orch_lines() if "policy refuses" in line]
    assert len(refused) == 1 and "claude session's hand-over push" in refused[0]   # (ORCH hears it)
    switch["on"] = False                                     # a push is allowed again
    board.round()
    assert board.launched == [("C3", "claude")] and thread("C3")["redHandover"]["pool"]
    assert asked["state"] == "queued" and "pushRefused" not in thread("C3")["parked"]


def test_a_refused_hand_over_push_with_the_reserves_fallback_runs_on_the_session_once_no_other_provider_can(
        board, monkeypatch):
    """With supervisor_allow_work_fallback (the owner's explicit exception) a refused push keeps the parked message off
    the session while Codex can take it; once Codex is Red too, it runs on the session, once."""
    _refusing_pushes(monkeypatch)
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    board.settings(**CYCLING, supervisor_allow_work_fallback=True)
    board.round()
    assert board.launched == [] and asked["state"] == "queued" and thread("C3")["parked"]["pushRefused"]
    assert len(decisions("red-handover-refused")) == 1
    board.codex(93, CODEX_RESET + 7 * 86400)                 # Codex is Red: no other provider can take it
    board.clock.now += HOUR                                  # (the next probe of Codex reads it)
    board.round()
    assert board.launched == [("C3", "claude")] and asked["state"] == "answered"
    assert not thread("C3").get("parked")


@pytest.mark.parametrize("kept_for", ["refused push", "adopted pull request"])
def test_a_park_kept_for_its_session_survives_rounds_with_providers_missing_once_its_rest_is_over(board, monkeypatch,
                                                                                                 kept_for):
    """A park the wake kept for the session (the policy refuses its push, or the thread never leaves its session) has
    no board rest once its rest's timer ran. Rounds where provider checks fail must not undo it: with no provider at
    all its parked message does not start on the kept Claude, and with only Claude missing the thread does not move
    to Codex without its session. Once both answer again, the park says again what it waits for."""
    switch = _refusing_pushes(monkeypatch)
    switch["on"] = kept_for == "refused push"
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    if kept_for == "adopted pull request":
        thread("C3")["adoptedPr"] = {"number": 7, "repo": "o/r"}
    board.round()                                            # Codex is back: the park is kept for the session
    said = thread("C3")["now"]
    assert board.launched == [] and ("pushRefused" if switch["on"] else "noHandover") in thread("C3")["parked"]
    board.clock.now = CODEX_RESET + 120                      # past the rest's end: its timer starts the message
    board.round()
    board.start("C3", asked)
    assert "limit" not in thread("C3") and asked["state"] == "queued"
    for names in ((), ("codex",)):                           # no provider answers; then only Claude's check fails
        _providers(monkeypatch, *names)
        board.round()
        board.start("C3", asked)
        t = thread("C3")
        assert board.launched == [] and asked["state"] == "queued" and t["parked"]["on"] == "quota-reset"
        assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3")
    assert "to run its session again" in thread("C3")["now"]
    _providers(monkeypatch, "claude", "codex")
    board.round()
    assert thread("C3")["now"] == said and "noteBefore" not in thread("C3")["parked"]
    assert board.launched == [] and asked["state"] == "queued" and not decisions("red-handover")


@pytest.mark.parametrize("provider", ["red", "reserved"])
def test_a_kept_park_whose_provider_leaves_the_work_order_waits_for_it_and_orch_hears_it_once(board, monkeypatch,
                                                                                              provider):
    """The owner takes Claude off the work order while a park is kept for its session on a Red Claude: moving would
    leave the session's unpushed work behind, and Claude takes no build work, so the parked message stays parked,
    whatever starts it, and ORCH hears it once (a person may decide). On the supervisor past its reserve the reserve
    decides, in the work order or not: the session is asked for its next push on the usual schedule, and nobody is
    told Claude left the order. Once Claude takes build work again (its week resets), the pool rule no longer holds a
    thread on an engine outside the order: the parked message runs on its session, once."""
    red = provider == "red"
    _, _, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch, red=red)
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()                                            # gave up: the park stays
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "work": ["codex", "antigravity"]},
                      **({"supervisor_reserve_pct": 0} if red else {})})
    for _ in range(3):
        board.round()
        board.start("C3", asked)
    t = thread("C3")
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and t["parked"]["on"] == "quota-reset"
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3")
    if red:
        assert "no longer in the work order" in t["now"]
        assert len([line for line in orch_lines() if "left the work order" in line]) == 1
    else:
        assert "next hand-over push" in t["now"] and "(2 of 3), then codex" in t["now"]
        assert not [line for line in orch_lines() if "left the work order" in line]
        board.clock.now = continuity._secs(t["parked"]["pushRetry"]) + 60     # its next push is due: asked once
        board.round()
        board.round()
        assert board.launched == [("C3", "claude")] * 2 and asked["state"] == "queued"
        assert thread("C3")["redHandover"]["to"] == "codex" and len(decisions("red-handover-retry")) == 1
        return
    board.clock.now = CLAUDE_RESET + 120                     # Claude's week resets: it takes build work again
    board.supervisor_run_reports(0.05, CLAUDE_RESET + 7 * 86400)
    board.round()
    t = thread("C3")
    assert board.launched == [("C3", "claude")] * 2 and asked["state"] == "answered" and not t.get("parked")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and not decisions("red-handover")
    assert "no longer in the work order" in decisions("quota-reset-wake")[-1]["reason"]


def test_a_hold_during_the_hand_over_keeps_the_park_and_the_holds_state_and_counts_no_try(board, monkeypatch):
    """The user puts the thread on hold while its push is on its way. The push reaches origin, but the hold cancels the
    hand-over: the park stays with no try counted, and the hold's state on the row is left alone. The queue sweep
    leaves the parked message to the wake (each start would stay queued, and three such stays fail a message). Once
    the hold ends, a round where no provider answers does not release the message onto the kept Claude, and the
    session is asked for its push again (ORCH hears of no second reset)."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    with store.lock:
        holds.put("C3", thread("C3"), "wait a moment", "user")
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the push reaches origin
    board.round()
    t = thread("C3")
    assert "redHandover" not in t and t["parked"]["on"] == "quota-reset" and "pushTries" not in t["parked"]
    assert (t["status"], t["cloudProvider"], asked["state"]) == ("need", "claude", "queued")
    assert "once the hold ends" in decisions("red-handover-cancelled")[0]["reason"]
    with store.lock:
        assert quota.sweep_leaves("C3", t) and runs._sweep_waits("C3")
        assert "C3" not in [x for x, _ in runs.stranded(board.clock.now + 60)]       # (the sweep, a minute later)
        with monkeypatch.context() as m:                     # (it would take it without that check)
            m.setattr(quota, "sweep_leaves", lambda x, y: quota.waiting_for_reset(x, y) and not quota.push_queued(x, y))
            assert "C3" in [x for x, _ in runs.stranded(board.clock.now + 60)]
    with store.lock:
        holds.lift(thread("C3"), "user")
    _providers(monkeypatch)                                  # no provider answers its check
    board.round()
    board.start("C3", asked)
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and thread("C3")["parked"]
    _providers(monkeypatch, "claude", "codex")
    board.round()
    assert board.launched == [("C3", "claude")] * 2 and thread("C3")["redHandover"]["pool"]
    assert asked["state"] == "queued" and len(decisions("quota-reset-wake")) == 1
    assert [d["tries"] for d in decisions("red-handover-retry")] == [0]


def test_a_push_that_fails_while_the_thread_is_held_counts_and_leaves_the_holds_state_alone(board, monkeypatch):
    """The thread is put on hold while its push is on its way, and the push never reaches origin: the board stops
    waiting and counts the try as usual, but the hold's state on the row (its question and Release option) stays."""
    _, _, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    with store.lock:
        holds.put("C3", thread("C3"), "wait a moment", "user")
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()
    t = thread("C3")
    assert t["parked"]["pushTries"] == 1 and "redHandover" not in t and asked["state"] == "queued"
    assert (t["status"], t["hold"]["why"]) == ("need", "wait a moment")
    assert [o["label"] for o in t["options"]] == [holds.RELEASE_LABEL]


@pytest.mark.parametrize("turn_ends", ["answered", "failed"])
def test_the_users_message_during_the_hand_over_makes_its_push_stale(board, monkeypatch, turn_ends):
    """The user writes while the session's push is on its way off a Red provider (no reserve): their message runs on
    the session at once, and the parked build message stays held, however that turn ends. The pending push misses what
    that turn does, so it moves nothing even once it reaches origin (the user's turn would be left behind in the
    session): the session is asked for a new push, with no try counted and no second reset for ORCH, and that one
    moves the thread."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch, red=True)
    mine = {"id": "c3-user", "thread": "C3", "state": "queued", "principal": "user", "text": "Also add a test.",
            "at": store.now()}
    store.state["messages"].append(mine)
    board.start("C3", mine)
    mine["state"] = turn_ends
    assert board.launched == [("C3", "claude")] * 2 and thread("C3")["redHandover"]["stale"]
    assert len(decisions("red-handover-stale")) == 1
    board.start("C3", asked)                                 # the queue's next start: still held
    assert asked["state"] == "queued" and len(board.launched) == 2
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the stale push reaches origin
    board.round()                                            # it moves nothing: a new push turn instead
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and not decisions("red-handover")
    assert "misses its work" in decisions("red-handover-cancelled")[-1]["reason"]
    assert board.launched == [("C3", "claude")] * 3 and t["redHandover"]["pool"] and not t["redHandover"].get("stale")
    assert "pushTries" not in t["parked"] and asked["state"] == "queued" and len(decisions("quota-reset-wake")) == 1
    sha = _push_turn_ends(git, work, on_origin=True)         # the new push reaches origin
    board.start("C3", asked)
    assert board.launched[-1] == ("C3", "codex") and asked["state"] == "answered"
    assert thread("C3")["movedFrom"]["wip"] == sha


def test_the_users_send_now_on_the_parked_message_during_the_hand_over_runs_it_on_the_session_and_moves_nothing(
        board, monkeypatch):
    """The user starts the parked message itself (send now) while the session's push off a Red provider (no reserve) is
    on its way: it runs on the session, as the user asked, and the pending push, which misses that turn, no longer
    moves the thread."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch, red=True)
    with store.lock:
        quota.lift_park("C3", thread("C3"), asked)
    board.start("C3", asked)
    assert board.launched == [("C3", "claude")] * 2 and asked["state"] == "answered"
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the stale push reaches origin
    board.round()
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and not decisions("red-handover")
    assert "redHandover" not in t and not t.get("parked") and len(board.launched) == 2


@pytest.mark.parametrize("how", ["message", "send now"])
def test_the_users_turn_during_a_hand_over_off_the_reserved_supervisor_waits_and_runs_where_it_moves(board, monkeypatch,
                                                                                                     how):
    """The session's push off the supervisor kept for supervision is on its way when the user writes, or starts the
    parked message with send now: no turn runs on the kept Claude. Their turn waits, the push stays good, and once it
    reaches origin the thread moves to Codex once, where both run: the user's own message first (the queue's order for
    a cloud session, runs.cloud_next), then the parked one."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    mine = asked
    if how == "message":
        mine = {"id": "c3-user", "thread": "C3", "state": "queued", "principal": "user", "text": "Also add a test.",
                "at": store.now()}
        store.state["messages"].append(mine)
    else:
        with store.lock:
            quota.lift_park("C3", thread("C3"), asked)
        assert decisions("quota-reset-park-kept")[-1]["reason"].startswith("the user's send now starts no build turn")
        assert thread("C3")["parked"]["on"] == "quota-reset"
    board.start("C3", mine)
    t = thread("C3")
    assert board.launched == [("C3", "claude")] and mine["state"] == "queued"      # (only the push turn ran there)
    assert not t["redHandover"].get("stale") and not decisions("red-handover-stale")
    with store.lock:
        assert quota.waiting_for_reset("C3", t)              # (the user's queued words don't start it on the supervisor)
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the push reaches origin
    board.round()
    assert board.launched == [("C3", "claude"), ("C3", "codex")] and mine["state"] == "answered"
    assert thread("C3")["cloudProvider"] == "codex" and [d["to"] for d in decisions("red-handover")] == ["codex"]
    if how == "message":
        assert asked["state"] == "queued"
        board.start("C3", asked)                             # the queue's next start: the parked message, on Codex
    assert board.launched[-1] == ("C3", "codex") and asked["state"] == "answered"
    assert len(board.launched) == (3 if how == "message" else 2)


def test_a_park_taken_off_while_the_push_is_on_its_way_comes_back_when_the_push_fails(board, monkeypatch):
    """Something takes the park off while the session's push is on its way (the board's timer ends a rest of the push
    turn's own; the user's send now on that turn). When the push then never reaches origin, the parked build message
    is parked again instead of running on the kept Claude."""
    _, _, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    thread("C3").pop("parked")                               # (limits.resume_due takes it off with a rest it ends)
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()
    t = thread("C3")
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and "quotaPass" not in asked
    assert (t["parked"]["on"], t["parked"]["msg"], t["parked"]["pushTries"]) == ("quota-reset", asked["id"], 1)
    board.start("C3", asked)
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"


def test_a_park_taken_off_before_a_cancelled_hand_over_comes_back_with_a_try_counted(board, monkeypatch):
    """The park was taken off while the push was on its way, and when the push reaches origin the thread can no longer
    hand over (it adopted a pull request meanwhile): the hand-over is cancelled, and the parked build message is
    parked again with a try counted, instead of running on the kept Claude."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    thread("C3").pop("parked")
    thread("C3")["adoptedPr"] = {"number": 7, "repo": "o/r"}
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)     # the push reaches origin
    board.round()
    t = thread("C3")
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued" and "redHandover" not in t
    assert (t["parked"]["msg"], t["parked"]["pushTries"]) == (asked["id"], 1)
    board.start("C3", asked)
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"


@pytest.mark.parametrize("ended", ["stopped", "deleted"])
def test_a_push_turn_the_user_stopped_is_not_sent_again_and_its_message_stays_parked(board, monkeypatch, ended):
    """The user stops the session's push turn (or deletes it): the hand-over ends, the board asks for no other push
    (a run the user stopped is theirs), the stop's question stays on the row, also through rounds without Claude's
    check, and the parked build message stays off the kept Claude until Claude takes build work again."""
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    board.round()                                            # the wake: the session's push turn
    t = thread("C3")
    push = next(m for m in store.state["messages"] if m["id"] == t["redHandover"]["msg"])
    push.update(state=ended, **({"stoppedBy": "user"} if ended == "stopped" else {"deletedAt": store.now()}))
    t.update(status="need", needs="the run was stopped")
    board.round()
    t = thread("C3")
    assert "redHandover" not in t and t["parked"]["pushStopped"] and asked["state"] == "queued"
    assert (t["status"], t["needs"]) == ("need", "the run was stopped") and f"was {ended}" in t["parked"]["note"]
    for names in (("codex",), ("claude", "codex")):         # a round without Claude's check, then with it again
        _providers(monkeypatch, *names)
        board.round()
        assert (thread("C3")["status"], thread("C3")["needs"]) == ("need", "the run was stopped")
    board.clock.now += 4 * quota.POOL_PUSH_WAIT
    board.round()
    board.start("C3", asked)
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    assert len(decisions("red-handover-push")) == 1 and not decisions("red-handover-unverified")


def test_a_push_turn_the_board_cut_off_counts_as_a_failed_push_and_is_asked_again(board, monkeypatch):
    """A restart cuts the session's push turn off (stopped by the board, not by a person): PUSH_STUCK_SECS later it
    counts as a push that did not go through, and the session is asked again at the next try's time."""
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    board.round()                                            # the wake: the session's push turn
    t = thread("C3")
    push = next(m for m in store.state["messages"] if m["id"] == t["redHandover"]["msg"])
    push.update(state="stopped", answer=store.CUT_OFF_ANSWER)
    t["cutOff"] = push["id"]
    board.round()
    board.clock.now += quota.PUSH_STUCK_SECS + 1
    board.round()
    t = thread("C3")
    assert "redHandover" not in t and t["parked"]["pushTries"] == 1 and not t["parked"].get("pushStopped")
    assert asked["state"] == "queued" and decisions("red-handover-unverified")[0]["parked"]
    board.clock.now = continuity._secs(t["parked"]["pushRetry"]) + 1
    board.round()
    assert board.launched == [("C3", "claude")] * 2 and thread("C3")["redHandover"]["pool"]


def test_a_stop_on_hold_that_deletes_the_parked_message_leaves_no_park_behind(board, monkeypatch):
    """A stop on hold deletes the queued push turn and the parked message with it: the hand-over ends and no park is
    left without its message (it would hold the thread's later board messages behind nothing)."""
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    monkeypatch.setattr(runs, "start_run", lambda tid, msg: None)   # (the push turn is queued, not started yet)
    board.round()
    monkeypatch.setattr(runs, "start_run", board.start)
    push = next(m for m in store.state["messages"] if m["id"] == thread("C3")["redHandover"]["msg"])
    with store.lock:
        holds.put("C3", thread("C3"), "stop everything", "user", stop=True)
    assert push["state"] == "deleted" and asked["state"] == "deleted"
    board.round()
    t = thread("C3")
    assert "redHandover" not in t and not t.get("parked") and decisions("red-handover-cancelled")[-1]["parked"] is False


def test_an_answered_push_turn_whose_end_skipped_the_hand_over_step_is_checked(board, monkeypatch):
    """The session's push turn was answered, but its end did not run the hand-over step (an unsaved transcript, say).
    PUSH_STUCK_SECS later the board checks it like an awaited push: origin holds the commit, so the thread moves to
    Codex once and its parked message runs there."""
    git, work, asked = _parked_cloud_session(board, monkeypatch)
    board.round()                                            # the push turn ran (and was answered)
    pending = thread("C3")["redHandover"]
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    assert push["state"] == "answered" and not pending.get("awaiting")
    git("commit", "-q", "--allow-empty", "-m", quota.WIP_SUBJECT.format(new="codex"),
        "-m", "done: the first part; next: the second", "-m", f"Board-Handover: {pending['token']}", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work)
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)
    push["answer"] = f"Committed the hand-over.\nWIP-SHA: {sha}\n"
    board.round()                                            # seen once: marked
    assert thread("C3")["redHandover"].get("stuckSince") and asked["state"] == "queued"
    board.clock.now += quota.PUSH_STUCK_SECS + 1
    board.round()                                            # checked: origin holds it
    t = thread("C3")
    assert t["cloudProvider"] == "codex" and t["movedFrom"]["wip"] == sha and asked["state"] == "answered"
    assert board.launched == [("C3", "claude"), ("C3", "codex")] and not t.get("parked")


def test_a_wake_by_another_watch_during_the_rests_start_keeps_the_parked_message_and_the_sweep_pushes(board, monkeypatch):
    """Two watches meet: the rest's timer starts the parked message, and while that start reads the pool (outside the
    lock) the round's wake hands the thread over: the push turn is queued, and its own start is skipped because a
    start of the thread is going. The parked message must stay queued instead of running on the session it leaves,
    and the queue sweep then starts the push turn, first in line."""
    _, _, asked = _parked_cloud_session(board, monkeypatch)
    raced: list[object] = []

    def providers():
        if not raced:                                        # the other watch's wake, inside this start's pool read
            raced.append("wake")
            monkeypatch.setattr(runs, "start_run", lambda tid, msg: raced.append(msg["id"]))   # (busy: skipped)
            quota.wake_parked_work()
            monkeypatch.setattr(runs, "start_run", board.start)
        return frozenset({"claude", "codex"})

    monkeypatch.setattr(quota.cloud, "available_providers", providers)
    board.clock.now = CODEX_RESET + 120                      # past the rest's end (the reset and its margin)
    limits.resume_due()                                      # the rest's timer starts the parked message
    pending = thread("C3")["redHandover"]
    assert raced == ["wake", pending["msg"]] and decisions("limit-over")
    assert board.launched == [] and asked["state"] == "queued"
    assert thread("C3")["cloudProvider"] == "claude" and thread("C3")["parked"]["on"] == "quota-reset"
    with store.lock:
        due = runs.stranded(board.clock.now + 60)            # the queue sweep, a minute later
    assert [(tid, m["id"]) for tid, m in due] == [("C3", pending["msg"])]
    board.start(*due[0])
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"   # the push turn, not the message


def test_the_rests_own_timer_wakes_every_parked_thread_with_one_line_when_no_wake_came(board):
    """Antigravity reset (its own run said so) and no wake ran before the first parked thread's rest timer: that
    timer runs the wake itself, for every parked thread at once, and the orchestrator hears one reset line."""
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.95)
    board.round()
    tid = board.new_work("late", "codex")
    other = board.new_work("later", "antigravity")
    store.state["messages"].insert(0, {"id": "done-1", "thread": tid, "state": "answered", "principal": "board",
                                       "text": "Build the first half.", "answer": "Built it.", "at": store.now()})
    until = thread(tid)["limit"]["until"]
    assert thread(other)["limit"]["until"] == until
    with store.lock:
        quota.record("antigravity", [{"window": "weekly", "used": 10, "resets": 0}], "stream")
        store.state["threads"][tid]["limit"]["until"] = store.now()
    assert until > store.now()
    limits.resume_due()                                     # only the first thread's timer ran out
    assert sorted(board.launched) == sorted([(tid, "antigravity"), (other, "antigravity")])
    assert all(first_message(x)["state"] == "answered" for x in (tid, other))
    assert thread(tid)["engine"] == "antigravity" and not thread(tid).get("parked") and not thread(other).get("parked")
    assert [(d["thread"], d["from"], d["to"]) for d in decisions("quota-reset-wake")] == [
        (tid, "codex", "antigravity"), (other, "antigravity", "antigravity")]
    assert ("codex ended at its usage limit (every build subscription was near its limit)"
            in thread(tid)["handoverNote"])                  # (it worked before: the next engine gets a hand-over)
    woke = [line for line in orch_lines() if "woke" in line]
    assert woke == [f"antigravity reset (Green): woke 2 parked work threads, nothing for the user to do; on "
                    f"antigravity: {tid}, {other}"]
    assert quota.wake_parked_work() == [] and [line for line in orch_lines() if "woke" in line] == woke


def test_the_queue_sweep_leaves_a_parked_thread_to_its_wake_when_its_rest_mark_comes_off(board, monkeypatch):
    """Another message of a parked thread went on (a review turn answered), so the board's rest timer takes the rest's
    mark off. The real queue sweep must not start the parked message again every round (each start would park it
    again, and the timer would clear it again); the thread stays parked, and the wake still starts it."""
    clock = board.clock
    clock.now = time.time() - 10 * 60                     # the sweep reads the real clock: the park is ten minutes old
    codex_reset = clock.now + 3 * 86400                   # (resets relative to that clock, whatever day the test runs)
    board.codex(91, codex_reset)
    board.agy(95)
    board.supervisor_run_reports(0.95, clock.now + 6 * 86400)
    board.round()
    monkeypatch.setattr(runs, "start_run", board.real_start)
    tid = board.new_work("side", "codex")
    parked = dict(thread(tid)["parked"])
    assert parked["on"] == "quota-reset" and thread(tid)["limit"]["rest"] == "quota-reset"
    with store.lock:
        store.state["messages"].append({"id": "rv-side", "thread": tid, "state": "answered", "principal": "board",
                                        "review": True, "text": "review turn", "at": store.now()})
    limits.resume_due()
    assert "limit" not in thread(tid), "the rest's mark should come off once a later message went on"
    with store.lock:
        assert quota.waiting_for_reset(tid, thread(tid))
        assert tid not in [x for x, _ in runs.stranded()]
        assert runs._sweep_waits(tid)
    for _ in range(3):                                    # three rounds of the board's loop
        runs.sweep_queue()
        limits.resume_due()
    assert thread(tid)["parked"] == parked and "limit" not in thread(tid)
    assert first_message(tid)["state"] == "queued" and not first_message(tid).get("sweepTries")
    assert len([d for d in decisions("quota-reset-park") if d["thread"] == tid]) == 1
    # the wake still finds it: Codex resets and the parked message starts there
    monkeypatch.setattr(runs, "start_run", board.start)
    clock.now = codex_reset + 60
    board.codex(3, codex_reset + 7 * 86400)
    board.round()                                         # (the round's probe reads the reset and wakes it)
    assert board.launched == [(tid, "codex")] and not thread(tid).get("parked")
    assert [d["thread"] for d in decisions("quota-reset-wake")] == [tid]


def test_cycling_settings_are_validated_strictly_and_hand_edited_values_fail_safe(board):
    for key, bad in (("continuity.supervisor_reserve_pct", 101), ("continuity.supervisor_reserve_pct", -1),
                     ("continuity.supervisor_reserve_pct", True), ("continuity.supervisor_reserve_pct", 70.5),
                     ("continuity.supervisor_engine", "gpt"), ("continuity.supervisor_engine", None),
                     ("continuity.pool_cycling", "yes"), ("continuity.supervisor_allow_work_fallback", 1)):
        assert runsettings.save(key, bad), (key, bad)
    for key, good in (("continuity.supervisor_reserve_pct", 75), ("continuity.supervisor_engine", "codex"),
                      ("continuity.supervisor_allow_work_fallback", True), ("continuity.pool_cycling", True)):
        assert runsettings.save(key, good) == "", (key, good)
    saved = json.loads(board.path.read_text(encoding="utf-8"))["continuity"]
    assert {k: saved[k] for k in ("supervisor_reserve_pct", "supervisor_engine", "supervisor_allow_work_fallback",
                                  "pool_cycling")} == {"supervisor_reserve_pct": 75, "supervisor_engine": "codex",
                                                       "supervisor_allow_work_fallback": True, "pool_cycling": True}
    assert (quota.reserve_pct(), quota.supervisor()) == (75, "codex")
    for raw in ("70", True, 0, 150, None, float("nan")):
        board.settings(**{**CYCLING, "supervisor_reserve_pct": raw})
        assert quota.reserve_pct() == (70 if raw == "70" else 0) and (quota.supervisor() == "") == (raw != "70")
    board.settings(**{**CYCLING, "supervisor_engine": "nonsense"})
    assert quota.supervisor() == ""                         # a name that is no engine guards nothing (no guessing)
    board.settings(**{**CYCLING, "supervisor_engine": ""})
    assert quota.supervisor() == "claude"                   # empty: the orchestrator's engine
    board.settings(**{**CYCLING, "order": {"work": ["codex", "claude", "antigravity"]}})
    assert quota.supervisor() == agents.own_engine("orch") != ""   # no orchestrator order: the engine it runs on
    board.settings(**{**CYCLING, "pool_cycling": "true"})
    assert not quota.pool_cycling()


# ---- the reserve before every build turn ------------------------------------------------------------------------------


def _turn(tid, n, principal="board"):
    msg = {"id": f"{tid}-{n}", "thread": tid, "state": "queued", "principal": principal, "text": f"Go on ({n}).",
           "at": store.now()}
    store.state["messages"].append(msg)
    return msg


@pytest.mark.parametrize("cycling", [True, False], ids=["cycling", "no-cycling"])
@pytest.mark.parametrize("sender", ["board", "user"])
def test_a_turn_that_resumes_an_idle_thread_on_the_reserved_supervisor_starts_on_another_engine(board, cycling, sender):
    """A work thread started on Claude before Claude reached its reserve. Its next turn, the board's or the user's own,
    with pool cycling on or off, starts on the next engine of the work order that may take it, never on the kept
    Claude: its conversation there gets a hand-over note and the move is recorded as a reserve move (the return rule
    brings it back only once the reserve no longer holds)."""
    board.settings(**{**CYCLING, "pool_cycling": cycling})
    board.round()
    w = board.new_work("ui", "claude")                      # Claude below its reserve: the thread starts there
    assert board.launched == [(w, "claude")]
    board.supervisor_run_reports(0.72)
    nxt = _turn(w, 1, sender)
    board.start(w, nxt)
    assert board.launched == [(w, "claude"), (w, "codex")] and nxt["state"] == "answered"
    t = thread(w)
    assert (t["movedFrom"]["from"], t["movedFrom"]["to"], t["movedFrom"]["kind"]) == ("claude", "codex", "reserve")
    assert "claude ended at its usage reserve for supervision" in t["handoverNote"]
    assert [(d["thread"], d["from"], d["to"]) for d in decisions("reserve-move")] == [(w, "claude", "codex")]
    assert not t.get("parked") and not [line for line in orch_lines() if "kept for supervision" in line]


def test_with_cycling_off_a_turn_no_other_engine_can_take_waits_off_the_reserved_supervisor(board, monkeypatch):
    """Pool cycling off: Codex is out and Antigravity's program is missing here, so no engine but the kept Claude could
    run the thread's next turn. Without the fallback none starts there, whoever asks (the board, the user's own
    message, their send now, the wake): the thread waits, parked, and ORCH hears it once. Once Codex is back, the next
    wake starts it on Codex."""
    board.settings(**{**CYCLING, "pool_cycling": False})
    board.round()
    w = board.new_work("api", "claude")
    board.supervisor_run_reports(0.72)
    with store.lock:
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": continuity._stamp(board.clock.now + 86400),
                             "when": "tomorrow"})
    monkeypatch.setattr(quota, "local_ready", lambda snap=None, kind="work": frozenset({"codex", "claude"}))
    nxt = _turn(w, 1)
    board.start(w, nxt)
    t = thread(w)
    assert board.launched == [(w, "claude")] and nxt["state"] == "queued"
    assert t["parked"]["reserve"] and t["parked"]["msg"] == nxt["id"] and t["limit"]["rest"] == "quota-reset"
    assert t["parked"]["why"].startswith("claude is kept for supervision (its usage reached the reserve)")
    assert t["parked"]["engine"] == "codex" and t["needs"] == "" and t["run"] == "idle"
    said = [line for line in orch_lines() if line.startswith("claude kept for supervision, no other engine free")]
    assert len(said) == 1 and "until codex resets" in said[0] and len(said[0]) <= 160
    mine = _turn(w, 2, "user")
    board.start(w, mine)                                    # the user's own message: no turn on the kept Claude
    with store.lock:
        quota.lift_park(w, thread(w), nxt)                   # their send now: none either
        assert quota.waiting_for_reset(w, thread(w)) and thread(w)["parked"]["msg"] == nxt["id"]
    board.start(w, nxt)
    assert quota.wake_parked_work() == []                    # (pool cycling is off: the reserve still holds it)
    assert board.launched == [(w, "claude")] and nxt["state"] == "queued" and mine["state"] == "queued"
    assert len([d for d in decisions("quota-reset-park") if d["thread"] == w]) == 1
    assert decisions("quota-reset-park-kept")[-1]["thread"] == w
    with store.lock:
        store.state["accounts"].pop("codex")                 # Codex is back
    assert quota.wake_parked_work() == [w]
    assert board.launched[-1] == (w, "codex") and nxt["state"] == "answered" and not thread(w).get("parked")
    assert f"codex reset (Green): woke 1 parked work thread, nothing for the user to do; on codex: {w}" in orch_lines()
    board.start(w, mine)                                    # the queue's next start: the user's turn, on Codex
    assert board.launched[-1] == (w, "codex") and mine["state"] == "answered"


def test_a_supervisor_picked_outside_the_work_order_takes_no_build_turn_past_its_reserve(board):
    """The work order leaves Claude out, but somebody put a thread on it. Past the reserve a new thread asked for Claude
    starts on the work order instead, and that thread's next turn (the user's own) starts on Codex; while every engine
    of the order is Red, such a thread waits, parked, rather than running on the kept Claude."""
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "work": ["codex", "antigravity"]}})
    board.round()
    board.supervisor_run_reports(0.72)
    assert quota.route("claude") == "codex" and quota.route("claude", "orch") == "claude"
    n = board.new_work("new", "claude")
    assert board.launched == [(n, "codex")]
    for tid in ("T5", "T6"):
        store.state["threads"][tid] = {"id": tid, "title": "picked", "engine": "claude", "status": "working",
                                       "run": "idle", "cwd": str(board.work)}
    go = _turn("T5", 1, "user")
    board.start("T5", go)
    assert board.launched[-1] == ("T5", "codex") and go["state"] == "answered"
    assert thread("T5")["movedFrom"]["kind"] == "reserve"
    board.codex(91, CODEX_RESET)                            # every engine of the order Red
    board.agy(95)
    board.clock.now += HOUR
    board.round()
    go = _turn("T6", 1)
    board.start("T6", go)
    t = thread("T6")
    assert ("T6", "claude") not in board.launched and go["state"] == "queued" and t["parked"]["reserve"]
    assert "claude reserved for the supervisor" in t["parked"]["why"] and t["engine"] == "claude"


def test_only_burnsoon_or_the_fallback_with_no_other_engine_lets_a_build_turn_start_on_the_reserved_supervisor(board):
    """Past the reserve a build turn starts on the kept Claude only while its spare allowance is about to reset unused
    (burnSoon) or with supervisor_allow_work_fallback while no other engine can take it: with the fallback and Codex
    Green it goes to Codex; with every other engine Red it runs on Claude; without the fallback it waits."""
    board.round()
    w = board.new_work("ui", "claude")
    board.supervisor_run_reports(0.72)
    board.settings(**CYCLING, supervisor_allow_work_fallback=True)
    board.start(w, _turn(w, 1))
    assert board.launched[-1] == (w, "codex")               # (another engine can take it: the fallback does not apply)
    with store.lock:
        thread(w).update(engine="claude", model="")          # (somebody puts it back on Claude)
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.clock.now += HOUR
    board.round()                                            # no other engine can take build work now
    m = _turn(w, 2)
    board.start(w, m)
    assert board.launched[-1] == (w, "claude") and m["state"] == "answered"     # the fallback: the last resort
    board.settings(**CYCLING)                                # without it, it waits
    m = _turn(w, 3)
    board.start(w, m)
    assert len(board.launched) == 3 and m["state"] == "queued" and thread(w)["parked"]["on"] == "quota-reset"
    board.clock.now = CLAUDE_RESET - 3 * HOUR                # Claude's week resets in 3 hours with 28 % unused
    board.codex(91, CLAUDE_RESET + 86400)                    # (Codex filled up again after its Thursday reset)
    quota.tick()                                             # fresh readings before the rest's timer: all still Red
    board.round()
    assert len(board.launched) == 3 and m["state"] == "queued"
    board.supervisor_run_reports(0.72)
    assert quota.view()["accounts"]["claude"]["burnSoon"] and not quota.reserved("claude")
    assert quota.wake_parked_work() == [w]                   # burnSoon: the reserve gives way
    assert board.launched[-1] == (w, "claude") and m["state"] == "answered"


def test_orchestration_and_the_decider_keep_running_on_the_reserved_supervisor(board):
    """The reserve keeps build work off the supervisor, never supervision: with Codex Green right behind Claude in both
    orders, the orchestrator and the decider stay on the kept Claude, the orchestrator's turns start there, whoever
    sent them, and an orchestrator failover may land there."""
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "orch": ["claude", "codex"],
                                           "decider": ["claude", "codex"]}})
    board.round()
    board.supervisor_run_reports(0.72)
    assert quota.reserved("claude") and quota.route("claude") == "antigravity"
    assert quota.route("claude", "orch") == "claude" and quota.route("claude", "decider") == "claude"
    store.state["threads"]["ORCH"] = {"id": "ORCH", "engine": "claude", "status": "working", "run": "idle",
                                      "cwd": str(board.work)}
    for who in ("user", "board"):
        om = _turn("ORCH", who, who)
        board.start("ORCH", om)
        assert board.launched[-1] == ("ORCH", "claude") and om["state"] == "answered"
    assert "parked" not in thread("ORCH") and not decisions("reserve-move")
    assert quota.leave_why("ORCH", thread("ORCH"), "claude") == ""
    with store.lock:
        assert continuity.next_engine(thread("ORCH"), "codex", "orch", "ORCH") == "claude"
    assert agents.own_engine("orch") == "claude" and agents.own_engine("decider") == "claude"
    assert continuity.decider_chain("codex") == ["claude"]


def test_new_cloud_and_review_threads_start_no_turn_on_the_reserved_supervisor(board, monkeypatch):
    """Past the reserve a new cloud thread asked for Claude starts on Codex's cloud, and one placed on Claude past the
    routing (a cloud environment chosen for Claude) moves before its first turn. A new review thread asked for Claude
    goes to the next reviewer, and a review thread already on Claude starts on a reviewer that is not the reviewed
    engine."""
    _providers(monkeypatch, "claude", "codex")
    board.round()
    board.supervisor_run_reports(0.72)
    c = threads.new_thread("cloud ui", "build it", str(board.work), "Build it.", engine="claude", cloud=True)
    assert board.launched == [(c, "codex")] and thread(c)["cloudProvider"] == "codex"
    store.state["threads"]["C9"] = {"id": "C9", "title": "env", "engine": "claude", "cloud": True,
                                    "cloudProvider": "claude", "cloudEnv": "env-1", "status": "working", "run": "idle",
                                    "cwd": str(board.work)}
    board.start("C9", _turn("C9", 1))
    assert board.launched[-1] == ("C9", "codex") and thread("C9")["cloudProvider"] == "codex"
    assert thread("C9")["movedFrom"]["kind"] == "reserve"
    store.state["threads"]["T1"] = {"id": "T1", "title": "api", "engine": "codex", "status": "working", "run": "idle",
                                    "cwd": str(board.work)}
    r = threads.new_thread("review", "review it", str(board.work), "Review it.", engine="claude", kind="review",
                           reviewOf="T1")
    assert board.launched[-1] == (r, "antigravity")
    store.state["threads"]["R7"] = {"id": "R7", "kind": "review", "reviewOf": "T1", "engine": "claude",
                                    "status": "working", "run": "idle", "cwd": str(board.work)}
    rm = {**_turn("R7", 1), "review": "quality"}
    store.state["messages"][-1] = rm
    board.start("R7", rm)
    assert board.launched[-1] == ("R7", "antigravity") and rm["state"] == "answered"      # (not Codex: it wrote T1)
    assert not [e for tid, e in board.launched if e == "claude"]


def test_the_wake_leaves_a_closed_or_running_parked_thread_alone(board):
    """Codex resets while three threads are parked: one was closed meanwhile and one is running a turn. The wake starts
    only the third; the running one goes on at a later wake once its run is over, the closed one never."""
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.95)
    board.round()
    closed, running, idle = (board.new_work(name, "codex") for name in ("closed", "running", "idle"))
    assert all(thread(x)["parked"]["on"] == "quota-reset" for x in (closed, running, idle))
    with store.lock:
        thread(closed)["status"] = "done"
        thread(running)["run"] = "running"
    board.clock.now = CODEX_RESET + 60
    board.codex(3, CODEX_RESET + 7 * 86400)
    board.round()
    assert board.launched == [(idle, "codex")]
    assert first_message(closed)["state"] == "queued" and first_message(running)["state"] == "queued"
    with store.lock:
        thread(running)["run"] = "idle"
        store.procs[running] = SimpleNamespace()             # (its process is still there)
    assert quota.wake_parked_work() == []
    with store.lock:
        store.procs.pop(running)
    assert quota.wake_parked_work() == [running]
    assert board.launched == [(idle, "codex"), (running, "codex")]
    assert quota.wake_parked_work() == [] and first_message(closed)["state"] == "queued"


@pytest.mark.parametrize("prefer", [True, False], ids=["prefer-expiring", "work-order"])
def test_the_wake_puts_parked_work_on_the_green_subscription_about_to_reset_unused_first(board, prefer):
    """With prefer_expiring_quota a woken thread goes to the Green subscription whose spare allowance resets soonest
    (burnSoon), ahead of the work order; without it, to the first Green engine of the work order."""
    board.settings(**{**CYCLING, "supervisor_reserve_pct": 0, "prefer_expiring_quota": prefer})
    board.clock.now = CLAUDE_RESET - 5 * HOUR
    board.codex(91, CLAUDE_RESET + 3 * 86400)
    board.agy(95)
    board.round()
    with store.lock:
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": continuity._stamp(CLAUDE_RESET - 3 * HOUR),
                             "when": "soon"})
    p = board.new_work("burn", "codex")
    assert thread(p)["parked"]["on"] == "quota-reset"
    board.clock.now = CLAUDE_RESET - 3 * HOUR + 30
    board.codex(10, CLAUDE_RESET + 3 * 86400)               # Codex Green, its window days from a reset
    with store.lock:
        store.state["accounts"].pop("claude")                # Claude's outage is over, with 40 % of its week left
    board.supervisor_run_reports(0.60, CLAUDE_RESET)         # (resetting in 3 hours: burnSoon)
    board.round()
    assert quota.view()["accounts"]["claude"]["burnSoon"] and not quota.view()["accounts"]["codex"]["burnSoon"]
    assert board.launched == [(p, "claude" if prefer else "codex")]


def test_a_rest_timer_that_runs_out_while_the_pool_is_still_spent_parks_again_without_a_word(board):
    """No reset is known (no calendar entry, and the usage command names none): the park tries again every
    RECHECK_SECS. When that timer runs out while every engine is still Red, the thread parks again silently: no
    second park decision, no line for ORCH, the same park with a new timer."""
    board.settings(**{**CYCLING, "reset_schedule": {"timezone": "UTC", "accounts": {}},
                      "order": {**CYCLING["order"], "work": ["antigravity"]}})
    board.agy(95)
    board.round()
    tid = board.new_work("wait", "antigravity")
    t = thread(tid)
    assert t["parked"]["on"] == "quota-reset" and t["parked"]["until"] == "" and "engine" not in t["parked"]
    first_until, since = t["limit"]["until"], t["parked"]["at"]
    lines, parks = list(orch_lines()), len(decisions("quota-reset-park"))
    board.clock.now = continuity._secs(first_until) + 60
    board.round()                                            # its rest's timer starts the message: still spent
    t = thread(tid)
    assert board.launched == [] and first_message(tid)["state"] == "queued"
    assert t["parked"]["at"] == since and t["limit"]["rest"] == "quota-reset"
    assert continuity._secs(t["limit"]["until"]) > continuity._secs(first_until)
    assert len(decisions("quota-reset-park")) == parks and orch_lines() == lines


def _idle_session_on_the_kept_supervisor(board, monkeypatch, **settings):
    """Cloud thread C3 with a live session on Claude, in a real clone of a bare origin, idle after a turn it ran before
    Claude reached its reserve; now Claude is past it (72 %, reserve 70 %). Returns (git, work)."""
    board.settings(**{**CYCLING, **settings})
    _providers(monkeypatch, "claude", "codex")
    board.supervisor_run_reports(0.72)
    board.round()

    def git(*args, cwd=None):
        return subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, check=True, capture_output=True,
                              text=True).stdout.strip()

    origin, work = board.tmp / "origin.git", board.tmp / "c3"
    git("init", "-q", "--bare", str(origin))
    git("clone", "-q", str(origin), str(work))
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        git("config", key, value, cwd=work)
    git("checkout", "-q", "-b", "feature/c3", cwd=work)
    git("commit", "-q", "--allow-empty", "-m", "the first part", cwd=work)
    git("push", "-q", "origin", "HEAD:feature/c3", cwd=work)
    store.state["threads"]["C3"] = {"id": "C3", "title": "C3", "engine": "claude", "cloud": True, "cloudProvider": "claude",
                                    "cloudSid": "session-3", "branch": "feature/c3", "status": "working", "run": "idle",
                                    "cwd": str(work)}
    store.state["messages"].append({"id": "c3-done", "thread": "C3", "state": "answered", "principal": "board",
                                    "text": "Build the first part.", "answer": "Built it.", "at": store.now()})
    ownbranches.record("C3", "git checkout -b feature/c3")
    return git, work


@pytest.mark.parametrize("sender", ["user", "board"])
def test_a_turn_that_resumes_an_idle_cloud_session_on_the_reserved_supervisor_pushes_first_then_runs_elsewhere(
        board, monkeypatch, sender):
    """The user's own message (or the board's) resumes an idle cloud thread whose session is on the kept Claude while
    Codex is Green: the session's hand-over push turn goes first, ahead of the user's message in the queue, and no
    build turn runs on Claude; the message waits, parked off Claude, saying where it goes. Once origin holds the push,
    the thread moves to Codex and the message runs there."""
    git, work = _idle_session_on_the_kept_supervisor(board, monkeypatch)
    go = _turn("C3", 1, sender)
    board.start("C3", go)
    t = thread("C3")
    pending = t["redHandover"]
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    assert board.launched == [("C3", "claude")] and push["state"] == "answered" and go["state"] == "queued"
    assert (pending["from"], pending["to"], pending["why"]) == ("claude", "codex", quota.RESERVE_WHY)
    assert t["parked"]["reserve"] and t["parked"]["msg"] == go["id"] and t["parked"]["pushAsked"]
    assert "its session pushes its work first, then this turn starts on codex" in t["parked"]["why"]
    assert not [line for line in orch_lines() if "kept for supervision" in line]
    board.start("C3", go)                                    # the queue's next start: it waits for the hand-over
    assert len(board.launched) == 1 and go["state"] == "queued"
    _push_turn_ends(git, work, on_origin=True)
    t = thread("C3")
    assert t["cloudProvider"] == "codex" and t["movedFrom"]["kind"] == "reserve" and not t.get("parked")
    board.start("C3", go)
    assert board.launched == [("C3", "claude"), ("C3", "codex")] and go["state"] == "answered"


def test_with_cycling_off_a_session_handed_over_to_a_red_provider_off_the_reserve_moves(board, monkeypatch):
    """Pool cycling off: route() puts new work on a Red engine, so the reserve moves a turn there too. A cloud session
    on the kept Claude pushes its work for the Red Codex, and once origin holds it the hand-over holds by the same
    rule: the thread moves to Codex (no cancelled hand-over, no push turn wasted on Claude)."""
    git, work = _idle_session_on_the_kept_supervisor(board, monkeypatch, pool_cycling=False)
    board.codex(91, CODEX_RESET)
    board.clock.now += HOUR
    board.round()
    go = _turn("C3", 1)
    board.start("C3", go)
    assert board.launched == [("C3", "claude")] and thread("C3")["redHandover"]["to"] == "codex"
    _push_turn_ends(git, work, on_origin=True)
    t = thread("C3")
    assert t["cloudProvider"] == "codex" and not decisions("red-handover-cancelled")
    board.start("C3", go)
    assert board.launched[-1] == ("C3", "codex") and go["state"] == "answered"


@pytest.mark.parametrize("fallback", [False, True], ids=["no-fallback", "fallback"])
def test_a_failed_push_off_a_supervisor_outside_the_work_order_is_asked_again_on_schedule_only(board, monkeypatch,
                                                                                                fallback):
    """Claude is outside the work order but somebody put a cloud thread on it; past the reserve its turn needs the
    session's push first, and that push never reaches origin. The park stays (nobody is told Claude left the order: it
    was never in it), and the next push comes on the usual schedule, not every round; with the fallback too, no build
    turn runs on Claude while Codex can take it, not even by the user's send now."""
    git, work = _idle_session_on_the_kept_supervisor(
        board, monkeypatch, order={**CYCLING["order"], "work": ["codex", "antigravity"]},
        **({"supervisor_allow_work_fallback": True} if fallback else {}))
    go = _turn("C3", 1)
    board.start("C3", go)
    assert board.launched == [("C3", "claude")]
    _push_turn_ends(git, work, on_origin=False)
    board.clock.now += quota.POOL_PUSH_WAIT + 60
    board.round()                                            # gave up waiting: the park stays, a later push is due
    park = thread("C3")["parked"]
    assert park["pushTries"] == 1 and park["reserve"] and go["state"] == "queued"
    for _ in range(3):
        board.clock.now += 5 * 60
        board.round()
        board.start("C3", go)
    with store.lock:
        quota.lift_park("C3", thread("C3"), go)             # the user's send now
    board.start("C3", go)
    assert board.launched == [("C3", "claude")] and go["state"] == "queued"
    assert thread("C3")["parked"]["pushTries"] == 1 and len(decisions("red-handover-push")) == 1
    assert not [line for line in orch_lines() if "left the work order" in line]
    board.clock.now = continuity._secs(thread("C3")["parked"]["pushRetry"]) + 60
    board.round()
    assert board.launched == [("C3", "claude")] * 2 and len(decisions("red-handover-retry")) == 1


def test_with_the_fallback_a_push_turn_the_user_stopped_is_not_asked_again(board, monkeypatch):
    """With supervisor_allow_work_fallback the kept Claude ranks below Red, yet while Codex can take the turn its
    build work stays off Claude: when the user stops the session's push turn, the hand-over ends, the park stays and no
    other push turn is asked for."""
    _idle_session_on_the_kept_supervisor(board, monkeypatch, supervisor_allow_work_fallback=True)
    go = _turn("C3", 1)
    board.start("C3", go)
    t = thread("C3")
    push = next(m for m in store.state["messages"] if m["id"] == t["redHandover"]["msg"])
    push.update(state="stopped", stoppedBy="user")
    board.round()
    t = thread("C3")
    assert "redHandover" not in t and t["parked"]["pushStopped"] and go["state"] == "queued"
    for _ in range(3):
        board.clock.now += quota.POOL_PUSH_WAIT
        board.round()
        board.start("C3", go)
    assert board.launched == [("C3", "claude")] and len(decisions("red-handover-push")) == 1


def test_turning_cycling_off_sends_one_line_and_claims_no_reset_for_a_move_onto_a_red_engine(board):
    """Every other engine is Red: a thread on the kept Claude waits for the reserve, one on Codex for the pool. The
    owner turns pool cycling off: the Codex thread starts where it is, and the reserve moves the other one onto the
    still Red Codex (pool cycling off takes Red). ORCH gets one line for both, and it names no reset."""
    board.codex(91, CODEX_RESET)
    board.agy(95)
    board.supervisor_run_reports(0.72)
    board.round()
    store.state["threads"]["T1"] = {"id": "T1", "title": "kept", "engine": "claude", "status": "working", "run": "idle",
                                    "cwd": str(board.work)}
    board.start("T1", _turn("T1", 1))
    board.clock.now += 60
    t2 = board.new_work("pool", "codex")
    assert thread("T1")["parked"]["reserve"] and thread(t2)["parked"]["on"] == "quota-reset"
    before = list(orch_lines())
    board.settings(**{**CYCLING, "pool_cycling": False})
    board.round()
    assert sorted(board.launched) == sorted([("T1", "codex"), (t2, "codex")])
    new = [line for line in orch_lines() if line not in before]
    assert new == [f"pool cycling is off: 2 parked work threads start again, nothing for the user to do (T1 on codex, "
                   f"{t2})"]


def test_a_users_message_the_reserve_held_starts_once_burnsoon_lifts_the_reserve(board):
    """The thread on the kept Claude waits for the reserve (every other engine Red) and the user writes to it: the
    reserve holds their message too. When Claude's spare allowance is about to reset unused (burnSoon) the reserve gives
    way: the next wake starts the thread on Claude, not its rest's timer days later."""
    board.settings(**{**CYCLING, "reset_schedule": {"timezone": "UTC", "accounts": {}}})   # (Claude's reset comes first)
    board.codex(91, CODEX_RESET + 7 * 86400)
    board.agy(95)
    board.supervisor_run_reports(0.72)
    board.round()
    store.state["threads"]["T1"] = {"id": "T1", "title": "kept", "engine": "claude", "status": "working", "run": "idle",
                                    "cwd": str(board.work)}
    parked = _turn("T1", 1)
    board.start("T1", parked)
    mine = _turn("T1", 2, "user")
    board.start("T1", mine)
    assert board.launched == [] and parked["state"] == mine["state"] == "queued" and thread("T1")["parked"]["reserve"]
    board.clock.now = CLAUDE_RESET - 3 * HOUR                # Claude's week resets in 3 hours with 28 % unused
    board.supervisor_run_reports(0.72)
    assert quota.view()["accounts"]["claude"]["burnSoon"] and not quota.reserved("claude")
    assert continuity._secs(thread("T1")["limit"]["until"]) > board.clock.now      # (its timer is not due yet)
    assert quota.wake_parked_work() == ["T1"]
    assert board.launched == [("T1", "claude")] and parked["state"] == "answered" and not thread("T1").get("parked")
    board.start("T1", mine)
    assert board.launched[-1] == ("T1", "claude") and mine["state"] == "answered"


def test_a_message_after_its_parked_message_was_deleted_starts_where_the_reserve_sends_it(board, monkeypatch):
    """Pool cycling off: the thread on the kept Claude waits for the reserve while no other engine can run here. The
    user deletes the parked message; Codex is back, and the user writes again: the stale park ends and their message
    starts on Codex at once, not left to a wake that no longer sees the thread."""
    board.settings(**{**CYCLING, "pool_cycling": False})
    board.round()
    w = board.new_work("api", "claude")
    board.supervisor_run_reports(0.72)
    with store.lock:
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": continuity._stamp(board.clock.now + 86400),
                             "when": "tomorrow"})
    monkeypatch.setattr(quota, "local_ready", lambda snap=None, kind="work": frozenset({"codex", "claude"}))
    gone = _turn(w, 1)
    board.start(w, gone)
    assert thread(w)["parked"]["msg"] == gone["id"]
    gone.update(state="deleted", deletedAt=store.now())      # (/api/delete: the park stays behind)
    with store.lock:
        store.state["accounts"].pop("codex")                 # Codex is back
    mine = _turn(w, 2, "user")
    board.start(w, mine)
    assert board.launched == [(w, "claude"), (w, "codex")] and mine["state"] == "answered"
    assert not thread(w).get("parked") and thread(w)["movedFrom"]["kind"] == "reserve"


def test_a_review_moved_off_the_reserve_follows_the_review_order(board):
    """The review order differs from the work order: a review thread on the kept Claude (reviewing a thread on Claude,
    so the reviewed account rules out nothing else) starts on the first reviewer of the review order that may take it,
    not on the first engine of the work order."""
    board.settings(**{**CYCLING, "order": {**CYCLING["order"], "review": ["antigravity", "claude"]}})
    board.round()
    board.supervisor_run_reports(0.72)
    store.state["threads"]["T1"] = {"id": "T1", "title": "api", "engine": "claude", "status": "working", "run": "idle",
                                    "cwd": str(board.work)}
    store.state["threads"]["R8"] = {"id": "R8", "kind": "review", "reviewOf": "T1", "engine": "claude",
                                    "status": "working", "run": "idle", "cwd": str(board.work)}
    rm = {**_turn("R8", 1), "review": "quality"}
    store.state["messages"][-1] = rm
    board.start("R8", rm)
    assert board.launched == [("R8", "antigravity")] and rm["state"] == "answered"


def _free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LiveBoard:
    """A real server.py on a scratch board whose only build engine is the fixture agent; its runs report 93 % used."""

    def __init__(self, tmp: pathlib.Path, **settings):
        self.tmp, self.data, self.work = tmp, tmp / "data", tmp / "work"
        self.data.mkdir()
        self.work.mkdir()
        claude = make_cli(tmp, "claude", "raise SystemExit(1)\n")      # a real program the supervisor names; never run
        self.corpus = corpus = tmp / "corpus.json"
        self.reports(0.93, time.time() + 3 * HOUR)
        self.settings = self.data / "board-settings.json"
        self.settings.write_text(json.dumps({
            "agents": "fixture-agent", "default_where": "local", "self_update": {"mode": "off"}, "review_gate": False,
            "fixture_agent": {"enabled": True, "decider_mode": "stub", "decision": "ask-user"},
            "continuity": {"enabled": True, "order": {"work": ["fixture-agent"]}, "yellow": 75, "red": 90,
                           "pool_cycling": True, "supervisor_reserve_pct": 70, "supervisor_engine": "claude",
                           "quota_probes": False}, **settings}), encoding="utf-8")
        auth = self.data / "authority.md"
        auth.write_text((pathlib.Path(__file__).resolve().parent.parent / "authority.example.md").read_text(encoding="utf-8"),
                        encoding="utf-8")
        self.port = _free_port()
        self.env = {k: v for k, v in os.environ.items() if k not in ("BOARD_SESSION", "BOARD_SESSION_FILE")}
        self.env.update({"BOARD_DATA": str(self.data), "BOARD_PORT": str(self.port),
                         "BOARD_SETTINGS": str(self.settings), "BOARD_AUTHORITY": str(auth), "BOARD_POLICY": "strict",
                         "BOARD_SELF_UPDATE": "0", "BOARD_CANARY": "0", "BOARD_NO_BROWSER": "1",
                         "BOARD_FIXTURE_AGENT": "1", "BOARD_FIXTURE_DECIDER_MODE": "stub",
                         "BOARD_FIXTURE_CORPUS": str(corpus), "BOARD_CLAUDE": claude})
        self.log = open(tmp / "server.log", "w", encoding="utf-8")
        self.start()

    def reports(self, utilization, resets, *, response="Did the next part.\n\nGOAL REACHED: no"):
        """What the subscription's next runs read in their stream: the usage of its five-hour window."""
        self.corpus.write_text(json.dumps([{"turns": [{
            "response": response,
            "events": [{"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed_warning" if utilization >= 0.75 else "allowed", "rateLimitType": "five_hour",
                "utilization": utilization, "resetsAt": int(resets)}}]}]}]), encoding="utf-8")

    def orch_lines(self):
        """The lines the orchestrator was told or is about to be told, as the board's SQLite store holds them."""
        import sqlite3
        con = sqlite3.connect(f"file:{self.data / 'board.db'}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value_json FROM kv WHERE key = 'state:orchEvents'").fetchone()
        finally:
            con.close()
        box = json.loads(row[0]) if row else {}
        return [str(e.get("line") or "") for key in ("pending", "sent") for e in box.get(key) or []
                if isinstance(e, dict)]

    def start(self):
        here = pathlib.Path(__file__).resolve().parent.parent
        self.proc = subprocess.Popen([sys.executable, "-I", str(here / "server.py")], cwd=str(here), env=self.env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        self.cookie = ""
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not self.cookie:
            try:
                _, headers, _ = self._call("GET", "/login")
                self.cookie = str(headers.get("Set-Cookie") or "").split(";", 1)[0]
            except OSError:
                time.sleep(0.2)
        if not self.cookie:
            self.halt()                                   # (a setup failure skips the fixture's teardown)
        assert self.cookie, self.tail()

    def _call(self, method, path, body=None):
        from http.client import HTTPConnection
        headers = {"Host": f"127.0.0.1:{self.port}", "Cookie": self.cookie}
        raw = None
        if body is not None:
            headers.update({"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"})
            raw = json.dumps(body).encode()
        c = HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            c.request(method, path, raw, headers)
            r = c.getresponse()
            data = r.read()
            return r.status, dict(r.getheaders()), data
        finally:
            c.close()

    def get(self, path):
        code, _, data = self._call("GET", path)
        return code, json.loads(data) if data else {}

    def post(self, path, body):
        code, _, data = self._call("POST", path, body)
        return code, json.loads(data) if data else {}

    def new_thread(self, title):
        code, made = self.post("/api/threads/new", {"size": "small", "cloud": False, "title": title, "goal": "g",
                                                    "cwd": str(self.work), "engine": "fixture-agent", "where": "local",
                                                    "first_message": f"Build {title}."})
        assert code == 200, made
        return str(made["thread"])

    def until(self, check, seconds=45):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            got = check()
            if got:
                return got
            time.sleep(0.3)
        raise AssertionError(self.tail())

    def messages(self, tid):
        return self.get(f"/api/messages?thread={tid}")[1]["messages"]

    def decisions(self, kind):
        f = self.data / "decisions.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []
        return [r for r in rows if r.get("decision") == kind]

    def tail(self):
        self.log.flush()
        return (self.tmp / "server.log").read_text(encoding="utf-8", errors="replace")[-3000:]

    def stored_thread(self, tid):
        """The thread as the board's SQLite store holds it (read-only, beside the running board)."""
        import sqlite3
        con = sqlite3.connect(f"file:{self.data / 'board.db'}?mode=ro", uri=True)
        try:
            key, raw = con.execute("SELECT id, body_json FROM threads WHERE json_extract(body_json, '$.id') = ?",
                                   (tid,)).fetchone()
            states = [s for (s,) in con.execute("SELECT state FROM messages WHERE thread_id = ? ORDER BY seq", (key,))]
        finally:
            con.close()
        return json.loads(raw), states

    def halt(self):
        self.proc.terminate()
        try:
            self.proc.wait(15)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def stop(self):
        self.halt()
        self.log.close()


@pytest.fixture
def live(tmp_path):
    b = LiveBoard(tmp_path)
    yield b
    b.stop()


def test_a_live_board_parks_new_work_on_a_spent_pool_reports_it_and_releases_it(live):
    first = live.new_thread("first part")
    live.until(lambda: live.get("/api/quota")[1]["accounts"].get("fixture-agent", {}).get("level") == "red")
    live.until(lambda: [m for m in live.messages(first) if m["state"] == "answered"])
    parked = live.new_thread("waits for a reset")
    t = live.get("/api/state")[1]["threads"][parked]
    assert t["parked"]["on"] == "quota-reset" and t["limit"]["rest"] == "quota-reset", t
    assert [m["state"] for m in live.messages(parked)] == ["queued"]
    code, q = live.get("/api/quota")
    assert code == 200
    reading = q["accounts"]["fixture-agent"]
    assert (q["yellow"], q["red"], q["poolCycling"], q["poolExhausted"], q["parkedWorkCount"]) == (75, 90, True, True, 1)
    assert q["buildPool"] == {"fixture-agent": "red"}
    assert q["nextBuildReset"]["engine"] == "fixture-agent" and q["nextBuildReset"]["source"] == "live"
    assert q["nextBuildReset"]["at"] == reading["windows"]["five_hour"]["resets"]
    assert q["supervisor"]["engine"] == "claude" and q["supervisor"]["reservePct"] == 70
    updated = t["updated"]
    time.sleep(12)                                    # a round of the board's loop: nothing starts or re-parks it
    t = live.get("/api/state")[1]["threads"][parked]
    assert t["parked"]["on"] == "quota-reset" and not t.get("needs") and t["updated"] == updated
    assert [m["state"] for m in live.messages(parked)] == ["queued"]
    assert [d["thread"] for d in live.decisions("quota-reset-park")].count(parked) == 1
    stored, states = live.stored_thread(parked)       # the park is in the board's SQLite store
    assert (stored["parked"]["on"], stored["limit"]["rest"], states) == ("quota-reset", "quota-reset", ["queued"])
    # the board restarts while the work is parked: it stays parked, and nothing starts it
    live.halt()
    live.start()
    time.sleep(12)
    t = live.get("/api/state")[1]["threads"][parked]
    assert t["parked"]["on"] == "quota-reset" and [m["state"] for m in live.messages(parked)] == ["queued"]
    assert [d["thread"] for d in live.decisions("quota-reset-park")].count(parked) == 1
    code, why = live.post("/api/settings", {"key": "continuity.supervisor_reserve_pct", "value": 150})
    assert code == 400 and "from 0 to 100" in why["error"]
    # Red moved to 95 %: the engine at 93 % is Yellow, so the pool can take work again and the parked thread runs
    code, _ = live.post("/api/settings", {"key": "continuity.red", "value": 95})
    assert code == 200
    live.until(lambda: [m for m in live.messages(parked) if m["state"] == "answered"])
    assert parked in [d["thread"] for d in live.decisions("quota-reset-wake")]
    assert live.get("/api/quota")[1]["poolExhausted"] is False
    # back at 90 %: new work parks again, and turning pool cycling off releases it where it is
    code, _ = live.post("/api/settings", {"key": "continuity.red", "value": 90})
    assert code == 200
    forced = live.new_thread("sent now")
    assert live.get("/api/state")[1]["threads"][forced]["parked"]["on"] == "quota-reset"
    code, sent = live.post("/api/send-now", {"id": live.messages(forced)[0]["id"]})   # the user's "send now"
    assert code == 200 and sent.get("ok"), sent
    live.until(lambda: [m for m in live.messages(forced) if m["state"] == "answered"])
    assert forced in [d["thread"] for d in live.decisions("quota-reset-park-lifted")]
    released = live.new_thread("run all")                  # the user's Run all on the waiting tab starts it
    assert live.get("/api/state")[1]["threads"][released]["parked"]["on"] == "quota-reset"
    code, ran = live.post("/api/waiting/run-all", {"confirm": True, "threads": [released]})
    assert code == 200, ran
    live.until(lambda: [m for m in live.messages(released) if m["state"] == "answered"])
    assert any(d["thread"] == released and "Run all" in d["reason"] for d in live.decisions("quota-reset-park-lifted"))
    played = live.new_thread("play key")                   # the user's play key: its continue runs, and the parked
    assert live.get("/api/state")[1]["threads"][played]["parked"]["on"] == "quota-reset"   # message parks again
    code, went = live.post("/api/continue", {"thread": played})
    assert code == 200, went
    live.until(lambda: [m for m in live.messages(played) if m["state"] == "answered" and m["text"] == "continue"])
    live.until(lambda: (live.get("/api/state")[1]["threads"][played].get("parked") or {}).get("on") == "quota-reset")
    assert [m["state"] for m in live.messages(played) if m["text"] != "continue"] == ["queued"]
    assert any(d["thread"] == played and "play key" in d["reason"] for d in live.decisions("quota-reset-park-lifted"))
    again = live.new_thread("waits once more")
    assert live.get("/api/state")[1]["threads"][again]["parked"]["on"] == "quota-reset"
    code, _ = live.post("/api/settings", {"key": "continuity.pool_cycling", "value": False})
    assert code == 200
    live.until(lambda: [m for m in live.messages(again) if m["state"] == "answered"])
    assert again in [d["thread"] for d in live.decisions("quota-reset-wake")]
    live.until(lambda: all(m["state"] == "answered" for m in live.messages(played)))   # (released with it)
    assert live.get("/api/quota")[1]["parkedWorkCount"] == 0


def test_a_live_reset_reading_wakes_every_parked_thread_through_one_run_slot_with_one_line(tmp_path):
    """A real board with one local run slot: the subscription's runs read 93 % (Red at 90 %), so three new work
    threads park. Then it resets: the run the user starts on the first thread (its play key, which never parks) reads
    5 % in its stream. Thresholds stay as
    they are and the board's own start path runs everything: the next round wakes all three, they start one at a time
    through the one slot, the queue drains, and the orchestrator hears one Green reset line."""
    live = LiveBoard(tmp_path, local_runs_max=1,
                     fixture_agent={"enabled": True, "decider_mode": "stub", "decision": "complete"})
    finished = ("Verified live: the fixture process emitted its rate-limit reading.\n"
                "DONE: Sent the quota reading.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
    try:
        # An unfinished report can queue an automatic follow-up on the first
        # thread and park it too. Each part here is a complete unit of work.
        live.reports(0.93, time.time() + 3 * HOUR, response=finished)
        first = live.new_thread("first part")
        live.until(lambda: live.get("/api/quota")[1]["accounts"].get("fixture-agent", {}).get("level") == "red")
        def first_finished():
            state = live.get("/api/state")[1]["threads"][first]
            return state.get("complete") or state.get("status") == "done"

        live.until(first_finished)
        assert [(m["text"], m["state"]) for m in live.messages(first)] == [("Build first part.", "answered")]
        parked = [live.new_thread(f"part {n}") for n in (1, 2, 3)]
        state = live.get("/api/state")[1]["threads"]
        assert all(state[tid]["parked"]["on"] == "quota-reset" for tid in parked), [state[t] for t in parked]
        assert all([m["state"] for m in live.messages(tid)] == ["queued"] for tid in parked)
        q = live.get("/api/quota")[1]
        assert (q["poolExhausted"], q["parkedWorkCount"], q["red"]) == (True, 3, 90)
        live.reports(0.05, time.time() + 5 * HOUR, response=finished)
        code, went = live.post("/api/continue", {"thread": first})    # the user's play key on the first thread
        assert code == 200, went
        live.until(lambda: live.get("/api/quota")[1]["accounts"]["fixture-agent"]["level"] == "green")
        live.until(lambda: all([m["state"] for m in live.messages(tid)] == ["answered"] for tid in parked), seconds=120)
        live.until(lambda: [m["state"] for m in live.messages(first)] == ["answered", "answered"])
        q = live.get("/api/quota")[1]
        assert (q["poolExhausted"], q["parkedWorkCount"], q["red"]) == (False, 0, 90)

        def all_released():
            state = live.get("/api/state")[1]["threads"]
            return all(state[tid]["engine"] == "fixture-agent" and not state[tid].get("parked") for tid in parked)

        live.until(all_released)
        assert sorted(d["thread"] for d in live.decisions("quota-reset-wake")) == sorted(parked)
        everyone = [first, *parked]

        def drained():
            """Every message of these threads answered (the board's own follow-ups included) and none running."""
            got = {tid: live.messages(tid) for tid in everyone}
            running = [tid for tid, t in live.get("/api/state")[1]["threads"].items() if tid in everyone
                       and t.get("run") == "running"]
            return got if not running and all(m["state"] == "answered" for ms in got.values() for m in ms) else None

        live.until(drained, seconds=120)
        time.sleep(8)                                      # (still drained a round later: nothing left queued)
        runs_of = live.until(drained)
        # each parked message ran once, after the reset, and every run of these threads answered exactly one message
        assert [m["text"] for m in runs_of[first]] == ["Build first part.", "continue"]
        assert all(runs_of[tid][0]["text"] == f"Build part {n}." for n, tid in enumerate(parked, 1))
        launches = {tid: len(list((live.data / "logs").glob(f"{tid}-*.jsonl"))) for tid in everyone}
        assert launches == {tid: len(runs_of[tid]) for tid in everyone}, (launches, runs_of)
        assert all(runs_of[tid][0]["startedAt"] >= runs_of[first][1]["startedAt"] for tid in parked)
        # one run slot: the woken threads waited for it, and no two runs of these threads overlapped
        assert len({d["thread"] for d in live.decisions("slot-wait")} & set(parked)) >= 2
        spans = sorted((m["startedAt"], m["answeredAt"]) for ms in runs_of.values() for m in ms)
        assert all(a[1] <= b[0] for a, b in itertools.pairwise(spans)), spans
        woke = [line for line in live.orch_lines() if "woke" in line]
        assert len(woke) == 1 and woke[0].startswith(
            "fixture-agent reset (Green): woke 3 parked work threads, nothing for the user to do; on fixture-agent: "), woke
        assert all(tid in woke[0] for tid in parked)
    finally:
        live.stop()


def _utc(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _ran_on(live: LiveBoard, tid: str) -> list:
    """The engine of every turn the board launched for the thread, from its run folders."""
    engines = []
    for rj in (live.data / "runs").glob(f"{tid}-*/run.json"):
        try:
            engines.append(json.loads(rj.read_text(encoding="utf-8")).get("engine"))
        except ValueError:
            pass
    return engines


def _reserve_board(tmp_path, order):
    """A real board whose supervisor is claude (a program that fails if it is ever run) with a 70 % reserve and pool
    cycling off; the fixture agent's runs read 10 %. An explicit refused Antigravity program keeps any installed CLI
    out of this board's pool, including discovery outside PATH. A thread's first turn runs on the fixture agent; then,
    with the board stopped, its store gets claude at 78 % of its week (the week resets in 3 days: no burnSoon) and the
    board restarts."""
    live = LiveBoard(tmp_path, continuity={
        "enabled": True, "order": {"work": order}, "yellow": 75, "red": 90, "pool_cycling": False,
        "supervisor_reserve_pct": 70, "supervisor_engine": "claude", "quota_probes": False})
    live.reports(0.10, time.time() + 3 * HOUR)
    live.halt()
    unavailable = tmp_path / "unavailable.cmd"
    unavailable.write_text("@exit /b 99\n", encoding="utf-8")
    live.env["BOARD_AGY"] = str(unavailable)          # .cmd is refused before launch, with no installation fallback
    live.start()
    tid = live.new_thread("first part")
    live.until(lambda: [m for m in live.messages(tid) if m["state"] == "answered"], seconds=90)

    def settled():
        t = live.get("/api/state")[1]["threads"][tid]
        if t.get("run") == "running" or t.get("deciding"):     # the board's own decision about the thread is a turn to come
            return False
        return all(m["state"] not in ("queued", "running", "steering") for m in live.messages(tid))

    def quiet():                                     # idle and undecided on consecutive looks: no turn is between steps
        if not settled():
            return None
        time.sleep(1.5)
        return settled() and settled()

    deadline = time.monotonic() + 120               # the board's own check-in turn, when it comes, runs first
    while time.monotonic() < deadline and not [m for m in live.messages(tid) if m.get("principal") == "decision-engine"
                                               and m["state"] == "answered"]:
        time.sleep(0.5)
    live.until(quiet, seconds=120)
    time.sleep(5)
    live.until(quiet, seconds=120)
    live.halt()
    from board.db import SqliteBoardStore
    db = SqliteBoardStore(live.data / "board.db")
    st = db.read_state()
    now = time.time()
    st.setdefault("quota", {})["claude"] = {"seven_day": {
        "window": "seven_day", "used": 78.0, "resets": _utc(now + 3 * 86400), "status": "", "at": _utc(now),
        "source": "live-check", "basis": "subscription_allowance"}}
    db.write_state(st)
    live.start()
    q = live.get("/api/quota")[1]
    sup = q["supervisor"]
    assert (sup["engine"], sup["reserved"], round(sup["usedPct"])) == ("claude", True, 78), sup
    assert not (q["accounts"].get("claude") or {}).get("burnSoon"), q["accounts"].get("claude")
    def picked():                                   # the user's "run on claude", once the thread is idle again
        if not quiet():
            return None
        code, went = live.post("/api/threads/engine", {"thread": tid, "engine": "claude"})
        return code == 200 and went

    live.until(picked, seconds=120)
    assert _ran_on(live, tid) and "claude" not in _ran_on(live, tid), _ran_on(live, tid)
    return live, tid


@pytest.mark.parametrize("order", [["claude", "fixture-agent"], ["fixture-agent"]],
                         ids=["claude-in-the-work-order", "claude-picked-by-hand-outside-it"])
def test_a_live_board_moves_a_turn_off_the_reserved_supervisor_before_it_starts(tmp_path, order):
    """A real board: the thread is idle on claude, which is past its reserve. A new message resumes it: the turn moves
    to the fixture agent before it starts and runs there, recorded as a reserve move; claude runs nothing. A new thread
    asked for on claude starts on the fixture agent."""
    live, tid = _reserve_board(tmp_path, order)
    try:
        assert live.get("/api/state")[1]["threads"][tid]["engine"] == "claude"
        code, sent = live.post("/api/send", {"thread": tid, "text": "Now the second part."})
        assert code == 200 and sent.get("ok"), sent
        mine = live.until(lambda: [m for m in live.messages(tid) if "second part" in m.get("text", "")
                                   and m["state"] in ("answered", "failed")], seconds=90)
        assert mine[0]["state"] == "answered", mine
        t = live.get("/api/state")[1]["threads"][tid]
        assert t["engine"] == "fixture-agent" and (t.get("movedFrom") or {}).get("kind") == "reserve", t.get("movedFrom")
        moves = [(d.get("from"), d.get("to")) for d in live.decisions("reserve-move") if d.get("thread") == tid]
        assert moves == [("claude", "fixture-agent")], moves
        assert "claude" not in _ran_on(live, tid), _ran_on(live, tid)
        code, made = live.post("/api/threads/new", {"size": "small", "cloud": False, "title": "on claude", "goal": "g",
                                                    "cwd": str(live.work), "engine": "claude", "where": "local",
                                                    "first_message": "Build the third part."})
        assert code == 200, made
        other = str(made["thread"])
        assert live.get("/api/state")[1]["threads"][other]["engine"] == "fixture-agent"
        live.until(lambda: [m for m in live.messages(other) if m["state"] == "answered"], seconds=90)
        assert _ran_on(live, other) and "claude" not in _ran_on(live, other), _ran_on(live, other)
    finally:
        live.stop()


@pytest.mark.parametrize("release", ["fallback", "alternative"])
def test_a_live_board_holds_a_turn_on_the_reserved_supervisor_when_no_other_engine_can_run_it(tmp_path, release):
    """A real board: the thread is idle on claude, past its reserve, and the only other engine of the work order
    (antigravity) cannot run here. A new message does not start: the thread waits as a reserve park, nobody is asked,
    the orchestrator gets one line, and nothing moves. With the fallback switched on, the turn goes to claude as the
    last resort. Making another engine eligible releases the queued turn there exactly once, with the fallback off."""
    live, tid = _reserve_board(tmp_path, ["claude", "antigravity"])
    try:
        before = _ran_on(live, tid)
        code, sent = live.post("/api/send", {"thread": tid, "text": "Now the second part."})
        assert code == 200 and sent.get("ok"), sent
        time.sleep(25)                                  # several rounds of the board's loop
        q = live.get("/api/quota")[1]
        assert q["buildPool"] == {"claude": "reserved for the supervisor"}, q["buildPool"]
        assert q["supervisor"]["allowWorkFallback"] is False
        t = live.get("/api/state")[1]["threads"][tid]
        mine = [m for m in live.messages(tid) if "second part" in m.get("text", "")]
        assert [m["state"] for m in mine] == ["queued"], [(m.get("principal"), m["state"]) for m in live.messages(tid)]
        park = t.get("parked") or {}
        assert (park.get("on"), park.get("reserve"), (t.get("limit") or {}).get("rest")) == (
            "quota-reset", True, "quota-reset"), park
        assert "kept for supervision" not in str(t.get("needs") or "")
        assert "claude" not in _ran_on(live, tid), _ran_on(live, tid)
        assert _ran_on(live, tid) == before
        assert not [d for d in live.decisions("reserve-move") if d.get("thread") == tid]
        lines = live.until(lambda: [x for x in live.orch_lines() if "kept for supervision, no other engine free" in x])
        assert len(lines) == 1, lines
        if release == "fallback":
            code, _ = live.post("/api/settings", {"key": "continuity.supervisor_allow_work_fallback", "value": True})
            assert code == 200
            live.until(lambda: "claude" in _ran_on(live, tid), seconds=60)
        else:
            # The synthetic engine is configured only in the test settings file, outside the user's settings choices.
            settings = json.loads(live.settings.read_text(encoding="utf-8"))
            settings["continuity"]["order"]["work"].append("fixture-agent")
            ready = live.tmp / "ready-settings.json"
            ready.write_text(json.dumps(settings), encoding="utf-8")
            ready.replace(live.settings)
            answered = live.until(lambda: next((m for m in live.messages(tid)
                                               if m["id"] == mine[0]["id"] and m["state"] == "answered"), None), seconds=60)
            time.sleep(8)                              # more loop rounds must not dispatch the parked turn again
            t = live.get("/api/state")[1]["threads"][tid]
            assert t["engine"] == "fixture-agent" and not t.get("parked"), t
            assert live.get("/api/quota")[1]["supervisor"]["allowWorkFallback"] is False
            assert "claude" not in _ran_on(live, tid), _ran_on(live, tid)
            launches = [json.loads(p.read_text(encoding="utf-8")) for p in (live.data / "runs").glob(f"{tid}-*/run.json")]
            marker = f"(message {answered['ref']}:"
            turns = [r for r in launches if marker in str(r.get("text") or "")]
            assert len(turns) == 1 and turns[0]["engine"] == "fixture-agent", launches
            wakes = [d for d in live.decisions("quota-reset-wake") if d.get("thread") == tid]
            assert len(wakes) == 1, wakes
    finally:
        live.stop()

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
from board import (agents, cloudoverflow, comeback, config, continuity, events, limits, ownbranches, quota, reviews, runs,
                   runsettings, status, store, threads)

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
        """The rest of a run's start after its first guard: the agent's turn is taken as done at once."""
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
    assert quota.level("claude", hold=True) == "yellow"     # (on its own the stale Claude reading says only Yellow)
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
    monkeypatch.setattr(quota, "local_ready",
                        lambda snap=None: frozenset() if (snap or {}).get("noProgramHere") else real_ready(snap))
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


def _parked_cloud_session(board, monkeypatch):
    """A cloud thread on the reserved Claude, in a real clone of a bare origin, parked while Codex is Red; Codex has
    just reset (no wake ran yet). Returns (git, work, asked)."""
    monkeypatch.setattr(quota.cloud, "available_providers", lambda: frozenset({"claude", "codex"}))
    monkeypatch.setattr(quota.cloud, "available", lambda e: e in ("claude", "codex"))
    board.codex(91, CODEX_RESET)
    board.agy(95)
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
    asked = {"id": "c3-go", "thread": "C3", "state": "queued", "principal": "board", "text": "Build the next part.",
             "at": store.now()}
    store.state["messages"].append(asked)
    ownbranches.record("C3", "git checkout -b feature/c3")
    board.start("C3", asked)
    assert thread("C3")["parked"]["on"] == "quota-reset"
    board.clock.now = CODEX_RESET + 60                       # Codex resets
    board.codex(3, CODEX_RESET + 7 * 86400)
    return git, work, asked


def _woken_session_with_its_push_on_the_way(board, monkeypatch):
    """A parked cloud thread on the reserved Claude, woken by Codex's reset onto Codex: its session's push turn ran and
    committed the hand-over on a real clone of a bare origin, but the commit is not on origin when the turn ends.
    Returns (git, work, asked, sha)."""
    git, work, asked = _parked_cloud_session(board, monkeypatch)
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


def test_a_woken_cloud_session_whose_push_never_reaches_origin_stays_on_it_after_the_wait(board, monkeypatch):
    """The hand-over commit never reaches origin: every round checks origin again until POOL_PUSH_WAIT is over, then
    the board stops waiting. The thread stays on its session (nothing it did is left behind), its parked message runs
    there once, and the wait asks no second push turn. That turn's end is an ordinary turn boundary on the reserved
    Claude: the reserve's own rule asks for one more push turn, checked at its end without a wait (nothing is parked
    behind it); when that push is not on origin either, the thread stays and nothing runs again."""
    git, work, asked, _ = _woken_session_with_its_push_on_the_way(board, monkeypatch)
    started = board.clock.now
    board.clock.now = started + quota.POOL_PUSH_WAIT - 60
    board.round()                                            # still inside the wait: it keeps waiting
    assert board.launched == [("C3", "claude")] and asked["state"] == "queued"
    assert thread("C3")["redHandover"]["awaiting"] and thread("C3")["parked"]["on"] == "quota-reset"
    board.clock.now = started + quota.POOL_PUSH_WAIT + 60
    board.round()
    assert board.launched == [("C3", "claude"), ("C3", "claude")] and asked["state"] == "answered"
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3")
    assert not t.get("parked") and "redHandover" not in t and "movedFrom" not in t
    assert len(decisions("red-handover-unverified")) == 1 and not decisions("red-handover")
    assert len([m for m in store.state["messages"] if m["thread"] == "C3" and m.get("redHandover")]) == 1
    board.round()                                            # nothing runs again
    assert board.launched == [("C3", "claude"), ("C3", "claude")]
    with store.lock:                                         # the parked message's turn ends (finish_turn's last step)
        assert quota.red_handover("C3", thread("C3"), asked["id"], available_cloud=frozenset({"claude", "codex"})) == ""
    pending = thread("C3")["redHandover"]
    assert (pending["from"], pending["to"], pending["why"], pending.get("pool")) == (
        "claude", "codex", quota.RESERVE_WHY, None)
    push = next(m for m in store.state["messages"] if m["id"] == pending["msg"])
    board.start("C3", push)                                  # the queue starts it, first in line
    assert board.launched[-1] == ("C3", "claude")
    git("commit", "-q", "--allow-empty", "-m", quota.WIP_SUBJECT.format(new="codex"),
        "-m", "done: the second part", "-m", f"Board-Handover: {pending['token']}", cwd=work)
    push["answer"] = f"Committed the hand-over.\nWIP-SHA: {git('rev-parse', 'HEAD', cwd=work)}\n"
    proof = quota.verify_wip("C3", thread("C3"), push["answer"])
    assert proof["error"] == "origin does not point to this turn's hand-over revision"
    with store.lock:                                         # it ends: checked at once, no wait
        assert quota.red_handover("C3", thread("C3"), push["id"], available_cloud=frozenset({"claude", "codex"}),
                                  wip_proof=proof) == ""
    t = thread("C3")
    assert (t["cloudProvider"], t["cloudSid"]) == ("claude", "session-3") and "redHandover" not in t
    assert len(decisions("red-handover-unverified")) == 2 and not decisions("red-handover")
    assert len(decisions("red-handover-waiting")) == 1 and len(decisions("red-handover-push")) == 2
    board.round()                                            # nothing runs again
    assert board.launched == [("C3", "claude")] * 3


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

    def reports(self, utilization, resets):
        """What the subscription's next runs read in their stream: the usage of its five-hour window."""
        self.corpus.write_text(json.dumps([{"turns": [{
            "response": "Did the next part.\n\nGOAL REACHED: no",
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
    live = LiveBoard(tmp_path, local_runs_max=1)
    try:
        first = live.new_thread("first part")
        live.until(lambda: live.get("/api/quota")[1]["accounts"].get("fixture-agent", {}).get("level") == "red")
        live.until(lambda: [m for m in live.messages(first) if m["state"] == "answered"])
        parked = [live.new_thread(f"part {n}") for n in (1, 2, 3)]
        state = live.get("/api/state")[1]["threads"]
        assert all(state[tid]["parked"]["on"] == "quota-reset" for tid in parked), [state[t] for t in parked]
        assert all([m["state"] for m in live.messages(tid)] == ["queued"] for tid in parked)
        q = live.get("/api/quota")[1]
        assert (q["poolExhausted"], q["parkedWorkCount"], q["red"]) == (True, 3, 90)
        live.reports(0.05, time.time() + 5 * HOUR)         # the subscription reset: its next reading is Green
        code, went = live.post("/api/continue", {"thread": first})    # the user's play key on the first thread
        assert code == 200, went
        live.until(lambda: live.get("/api/quota")[1]["accounts"]["fixture-agent"]["level"] == "green")
        live.until(lambda: all(m["state"] == "answered" for tid in parked for m in live.messages(tid)), seconds=120)
        live.until(lambda: all(m["state"] == "answered" for m in live.messages(first)))
        q = live.get("/api/quota")[1]
        assert (q["poolExhausted"], q["parkedWorkCount"], q["red"]) == (False, 0, 90)
        state = live.get("/api/state")[1]["threads"]
        assert all(state[tid]["engine"] == "fixture-agent" and not state[tid].get("parked") for tid in parked)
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

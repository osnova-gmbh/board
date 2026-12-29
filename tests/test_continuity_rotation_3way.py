"""The full three-subscription rotation (antigravity -> claude -> codex) on a scratch board with a simulated clock.

Antigravity burns down first (Yellow sends new work to Claude, Red hands a running thread over at its turn boundary),
Claude fills next, Codex takes over, and once every build subscription is Red the queued work parks on "quota-reset".
Antigravity's scheduled reset window then triggers the five-minute fast probe and the parked work wakes back onto it.
Also: Antigravity's transient sign-in refresh timeout is no account outage (no six-hour `auth` mark, no rehome), and
continuity.rehome_due() never resurrects work older than `rehome_max_age_hours`.

The usage readings come from stand-in `codex app-server` and `agy usage --json` programs (no live API calls) and
Claude's rate_limit_event lines; a thread's folder is a real git repository; the clock is a variable.
Run:  python -I -m pytest tests/test_continuity_rotation_3way.py
"""
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
from datetime import datetime
from types import SimpleNamespace

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="rotation-3way-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import (agents, cloud, comeback, config, continuity, events, limits, ownbranches, quota, runs, store,
                   threads)

assert config.DATA == TMP, "tests must never touch the real data folder"
FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "continuity" / "stand_in.py"
AUTH_TIMEOUT = "Error: authentication required. Run 'agy' to log in, then retry. error: authentication failed or timed out"


def at(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


MONDAY = at("2026-12-28T09:00:00Z")
AGY_RESET = at("2027-01-02T08:00:00Z")            # Saturday: only the calendar knows it (agy usage names no reset)
CODEX_RESET = at("2027-01-03T08:00:00Z")
CLAUDE_RESET = at("2027-01-04T10:00:00Z")
HOUR = 3600
ORDER = ["antigravity", "claude", "codex"]
ROTATION = {"enabled": True, "yellow": 75, "red": 90, "pool_cycling": True, "probe_claude": False,
            "reset_schedule": {"timezone": "UTC", "accounts": {"antigravity": [{"weekday": "sat", "time": "08:00"}]}},
            "order": {"work": ORDER, "orch": ["claude"], "review": ORDER}}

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

    def codex(self, used, resets=CODEX_RESET):
        (self.tmp / "codex.json").write_text(json.dumps({"used": used, "resets": int(resets)}), encoding="utf-8")

    def agy(self, used):
        (self.tmp / "agy.json").write_text(json.dumps({"used": used}), encoding="utf-8")

    def claude(self, utilization, resets=CLAUDE_RESET):
        """A line of a Claude run's stream: its rate_limit_event (utilization 0..1)."""
        quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "seven_day", "utilization": utilization, "resetsAt": int(resets)}})

    def probes(self, name):
        log = self.tmp / f"{name}.log"
        return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0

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
    (config.DATA / "decisions.jsonl").unlink(missing_ok=True)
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
        """A run's start from its first guard on; the agent's turn is taken as done at once."""
        if quota.hold_for_reset(tid, msg):
            return
        with store.lock:
            t = store.state["threads"][tid]
            b.launched.append((tid, continuity.engine_of(t)))
            msg.update(state="answered", answer="Built the next part.\n\nGOAL REACHED: no", answeredAt=store.now())
            t["run"] = "idle"

    b.start = start
    monkeypatch.setattr(runs, "start_run", start)
    b.settings(**ROTATION)
    b.agy(10)
    b.codex(10)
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


def test_the_rotation_follows_the_order_antigravity_claude_codex_parks_when_spent_and_wakes_on_antigravity(board, monkeypatch):
    clock = board.clock
    store.state["threads"]["ORCH"] = {"id": "ORCH", "engine": "claude", "status": "working", "run": "idle"}
    assert continuity.order("work") == ORDER

    # every subscription Green: work starts on the head of the order
    board.claude(0.10)
    board.round()
    assert quota.view()["buildPool"] == {"antigravity": "green", "claude": "green", "codex": "green"}
    work_dir = repo(board.tmp)
    r1 = board.new_work("schema", "antigravity", work_dir)
    ownbranches.record(r1, "git checkout -b work")
    assert board.launched == [(r1, "antigravity")]

    # 74 % is still Green; 75 % is Yellow: new work shifts to Claude while the thread already running stays put
    clock.now = MONDAY + 3 * HOUR
    board.agy(74)
    board.round()
    assert quota.view()["accounts"]["antigravity"]["level"] == "green"
    assert quota.route("antigravity") == "antigravity"
    clock.now += HOUR
    board.agy(75)
    board.round()
    assert quota.view()["accounts"]["antigravity"]["level"] == "yellow"
    w2 = board.new_work("ui", "antigravity")
    assert board.launched[-1] == (w2, "claude")
    with store.lock:
        assert quota.red_handover(r1, thread(r1), first_message(r1)["id"]) == ""       # Yellow moves no running thread
    assert thread(r1)["engine"] == "antigravity"

    # 90 % is Red: the thread hands over to Claude at its turn boundary with its work committed
    clock.now = MONDAY + 24 * HOUR
    board.agy(90)
    board.claude(0.30)
    board.round()
    assert quota.view()["accounts"]["antigravity"]["level"] == "red"
    (work_dir / "half.txt").write_text("latest edit\n", encoding="utf-8")
    with store.lock:
        assert quota.red_handover(r1, thread(r1), first_message(r1)["id"]) == "claude"
    moved = thread(r1)["failovers"][-1]
    assert (moved["from"], moved["to"], moved["kind"]) == ("antigravity", "claude", "red") and moved.get("wip")
    assert "antigravity ended at" in thread(r1)["handoverNote"]
    assert board.new_work("docs", "antigravity") and board.launched[-1][1] == "claude"

    # Claude fills: the next turn boundary hands the thread to Codex (Antigravity is Red too, so it is skipped)
    clock.now = MONDAY + 48 * HOUR
    board.claude(0.92)
    board.round()
    assert quota.view()["accounts"]["claude"]["level"] == "red"
    (work_dir / "half.txt").write_text("more edits\n", encoding="utf-8")
    with store.lock:
        assert quota.red_handover(r1, thread(r1), first_message(r1)["id"]) == "codex"
    moved = thread(r1)["failovers"][-1]
    assert (moved["from"], moved["to"]) == ("claude", "codex") and moved.get("wip")
    assert [(d["from"], d["to"]) for d in decisions("red-handover") if d["thread"] == r1] == [
        ("antigravity", "claude"), ("claude", "codex")]
    assert board.new_work("api", "antigravity") and board.launched[-1][1] == "codex"

    # Codex fills too: every build subscription is Red, new work parks (nobody is asked) with the soonest reset
    clock.now = MONDAY + 72 * HOUR
    board.codex(93)
    board.round()
    view = quota.view()
    assert view["buildPool"] == {"antigravity": "red", "claude": "red", "codex": "red"}
    assert view["poolExhausted"] is True
    monkeypatch.setattr(runs, "start_run", board.real_start)          # the board's real start path parks them
    p1 = board.new_work("billing", "antigravity")
    p2 = board.new_work("search", "codex")
    monkeypatch.setattr(runs, "start_run", board.start)
    launched = len(board.launched)
    for tid in (p1, p2):
        t = thread(tid)
        assert t["parked"]["on"] == quota.QUOTA_RESET == "quota-reset"
        assert (t["parked"]["engine"], t["parked"]["source"]) == ("antigravity", "schedule")
        assert t["parked"]["until"] == continuity._stamp(AGY_RESET)
        assert t["limit"]["rest"] == "quota-reset" and first_message(tid)["state"] == "queued"
        assert t["run"] == "idle" and t["needs"] == "" and tid not in store.procs
    assert len(decisions("quota-reset-park")) == 2
    assert quota.view()["parkedWorkCount"] == 2

    # Thursday to Friday night: nothing resets, nothing wakes
    for hours in (80, 96, 110):
        clock.now = MONDAY + hours * HOUR
        assert board.round() == []
    assert len(board.launched) == launched and all(thread(t)["parked"]["on"] == "quota-reset" for t in (p1, p2))

    # Saturday 07:40-08:10: the reset window of Antigravity's schedule: a probe every five minutes, none a minute
    # apart; the first one after the reset reads Green and wakes the parked work onto Antigravity (head of the order)
    woken_at, near = None, []
    for minutes in range(-20, 11, 5):
        clock.now = AGY_RESET + minutes * 60
        if clock.now >= AGY_RESET:
            board.agy(4)
        before = board.probes("agy")
        board.round()
        near.append((minutes, board.probes("agy") - before))
        if woken_at is None and not thread(p1).get("parked"):
            woken_at = minutes
    assert near[1:5] == [(-15, 1), (-10, 1), (-5, 1), (0, 1)]
    assert woken_at == 0
    assert board.launched[launched:] == [(p1, "antigravity"), (p2, "antigravity")]
    assert thread(p2)["engine"] == "antigravity" and not thread(p1).get("limit") and not thread(p2).get("limit")
    assert [(d["thread"], d["to"]) for d in decisions("quota-reset-wake")] == [(p1, "antigravity"), (p2, "antigravity")]
    assert any("antigravity reset (Green): woke 2 parked work threads" in line for line in orch_lines())
    assert quota.view()["parkedWorkCount"] == 0


def test_a_signin_refresh_timeout_of_antigravity_is_no_outage_no_auth_mark_and_no_rehome(board, monkeypatch):
    monkeypatch.setattr(cloud, "available_providers", lambda: frozenset({"claude", "codex", "antigravity"}))
    for engine in ("antigravity", "cloud:antigravity", "antigravity-cloud"):
        assert continuity.classify(engine, AUTH_TIMEOUT) == {}
        assert continuity.classify(engine, "Refresh timed out.\nAuthentication required. Please sign in.") == {}
    # a real sign-in loss is told apart: it is the account's, and it holds the account out for six hours
    real = continuity.classify("antigravity", "Authentication required. Please sign in.")
    assert real["kind"] == "auth" and continuity.OUT_SECS["auth"] == 6 * HOUR

    tid = threads.new_thread("repair", "fix", str(board.work), "Repair it.", engine="antigravity")
    now = continuity._stamp(MONDAY)
    with store.lock:
        t = thread(tid)
        t.update(cloud=True, cloudProvider="antigravity", status="working", run="idle")
        msg = first_message(tid)
        msg.update(state="failed", answer="the run ended with an error: " + AUTH_TIMEOUT, answeredAt=now, at=now,
                   account={"kind": "limit"})
        sig = continuity.classify("antigravity", msg["answer"])
        if sig:
            continuity.mark_out(sig, tid)
    assert not continuity.is_out("antigravity", now) and "antigravity" not in store.state["accounts"]
    assert continuity.rehome_due(now) == []
    assert thread(tid)["engine"] == "antigravity" and "failovers" not in thread(tid) and "handoverNote" not in thread(tid)
    assert decisions("rehome") == []

    # the contrast: the real sign-in loss marks the account out and the idle thread does move on
    with store.lock:
        continuity.mark_out({**real, "until": continuity._stamp(MONDAY + 6 * HOUR)}, tid)
    assert continuity.is_out("antigravity", now)
    assert continuity.rehome_due(now) == [tid]
    assert thread(tid)["engine"] == "claude"


def stranded_cloud_thread(board, tid, *, state, age_hours, now=MONDAY):
    """An idle cloud thread on antigravity whose pending message is `age_hours` old."""
    made = continuity._stamp(now - age_hours * HOUR)
    with store.lock:
        store.state["threads"][tid] = {"id": tid, "title": tid, "goal": "g", "engine": "antigravity", "cloud": True,
                                       "cloudProvider": "antigravity", "status": "working", "run": "idle"}
        store.state["messages"].append({"id": f"m-{tid}", "thread": tid, "text": "go on", "at": made, "state": state,
                                        **({"answeredAt": made, "account": {"kind": "limit"}} if state == "failed" else {})})


@pytest.mark.parametrize("state", ["queued", "failed"])
def test_rehome_due_leaves_ancient_dormant_threads_alone_and_moves_recent_ones(board, monkeypatch, state):
    monkeypatch.setattr(cloud, "available_providers", lambda: frozenset({"claude", "codex"}))
    now = continuity._stamp(MONDAY)
    with store.lock:
        continuity.mark_out({"engine": "antigravity", "kind": "limit", "until": continuity._stamp(MONDAY + 5 * 86400)})
    stranded_cloud_thread(board, "OLD", state=state, age_hours=30 * 24)
    stranded_cloud_thread(board, "DAY", state=state, age_hours=23)
    stranded_cloud_thread(board, "STALE", state=state, age_hours=25)
    assert continuity.rehome_due(now) == ["DAY"]                     # the default is 24 hours
    assert thread("DAY")["engine"] == "claude"
    assert [thread(t)["engine"] for t in ("OLD", "STALE")] == ["antigravity", "antigravity"]
    assert first_message("OLD")["state"] == state and "failoverFrom" not in first_message("OLD")
    assert continuity.rehome_due(now) == []                          # and nothing moves twice


def test_rehome_max_age_hours_is_the_users_setting_and_a_bad_value_falls_back_to_the_default(board, monkeypatch):
    monkeypatch.setattr(cloud, "available_providers", lambda: frozenset({"claude", "codex"}))
    now = continuity._stamp(MONDAY)
    with store.lock:
        continuity.mark_out({"engine": "antigravity", "kind": "limit", "until": continuity._stamp(MONDAY + 5 * 86400)})
    for bad in ("soon", -3, "inf", 1e999, None):
        board.settings(**{**ROTATION, "rehome_max_age_hours": bad})
        stranded_cloud_thread(board, "OLD", state="queued", age_hours=100)
        assert continuity.rehome_due(now) == [], bad                  # back to 24 hours: 100 hours is too old
        assert thread("OLD")["engine"] == "antigravity"
    board.settings(**{**ROTATION, "rehome_max_age_hours": 48})
    stranded_cloud_thread(board, "OLD", state="queued", age_hours=100)
    assert continuity.rehome_due(now) == []
    stranded_cloud_thread(board, "MID", state="queued", age_hours=40)
    assert continuity.rehome_due(now) == ["MID"]
    board.settings(**{**ROTATION, "rehome_max_age_hours": 200})
    assert continuity.rehome_due(now) == ["OLD"]
    board.settings(**{**ROTATION, "rehome_max_age_hours": 0})          # 0: no cutoff at all
    stranded_cloud_thread(board, "ANCIENT", state="queued", age_hours=900)
    assert continuity.rehome_due(now) == ["ANCIENT"]

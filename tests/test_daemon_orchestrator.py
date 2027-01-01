"""board-orchestrator: one fenced leader runs the orchestrator sweeps outside board-server, a standby takes over.

Real SQLite throughout and, in the end-to-end cases, real `python -I -m board.daemons.orchestrator` processes.
board-server's side (orch.events_loop) is exercised with recording sweeps so no engine or network is touched.
"""
from collections.abc import Callable
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any, TypeVar

import pytest

from board.daemons import leases, orchestrator as split_orch
from board.daemons.detached import read_process_start_ns
from board.daemons.orchestrator import COMPONENT_ID, STATUS_KEY, BoardOrchestrator
from board.daemons.outbox import claim_commands, ack_command, enqueue_command, get_command
from board.db import SqliteBoardStore

ROOT = Path(__file__).resolve().parents[1]
T = TypeVar("T")


class Clock:
    def __init__(self, now: int = 1_000) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


def until(read: Callable[[], T], predicate: Callable[[T], bool] = bool, timeout: float = 30.0, what: str = "") -> T:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = read()
            if predicate(last):
                return last
        except (OSError, sqlite3.OperationalError):
            pass
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what or read}: last {last!r}")


@pytest.fixture
def db(tmp_path: Path) -> SqliteBoardStore:
    return SqliteBoardStore(tmp_path / "board.db")


def orchestrator(db: SqliteBoardStore, clock: Clock, pid: int, **kw: Any) -> BoardOrchestrator:
    return BoardOrchestrator(db, f"i{pid}", lease_ttl_ms=1_000, pid=pid, start_ns=pid * 10, clock=clock, **kw)


# -- leader lease ------------------------------------------------------------------------------------------------------

def test_single_leader_is_fenced_and_standby_takes_over_after_expiry(db):
    clock = Clock()
    ran: list[str] = []
    leader = orchestrator(db, clock, 101, watches=[lambda: ran.append("leader")])
    standby = orchestrator(db, clock, 202, watches=[lambda: ran.append("standby")])
    assert leader.try_acquire_leader()
    assert not standby.try_acquire_leader()
    assert not standby.step_once() and ran == []
    assert leader.step_once() and ran == ["leader"]
    first_epoch = leader.epoch
    clock.now += 999
    assert not standby.try_acquire_leader()                  # still live: never stolen
    clock.now += 1_000                                       # leader killed: it renews no more, the lease runs out
    assert standby.try_acquire_leader()
    assert standby.epoch > first_epoch
    assert not leader.step_once()                            # the old leader learns it lost and runs nothing
    assert not leader.is_leader and ran == ["leader"]
    assert standby.step_once() and ran == ["leader", "standby"]
    status = db.get_fed_kv(STATUS_KEY)
    assert status["instance_id"] == "i202" and status["epoch"] == standby.epoch and status["watches"]


def test_drain_releases_lease_so_standby_promotes_without_ttl(db):
    clock = Clock()
    leader, standby = orchestrator(db, clock, 101), orchestrator(db, clock, 202)
    assert leader.try_acquire_leader() and leader.step_once()
    epoch = leader.epoch
    leader.drain()
    assert leases.get_component_lease(db, COMPONENT_ID) is None
    assert standby.try_acquire_leader()                      # same instant: no TTL wait
    assert standby.epoch > epoch


def test_slow_watch_past_lease_stops_remaining_watches(db):
    clock = Clock()
    ran: list[str] = []

    def slow() -> None:
        ran.append("slow")
        clock.now += 5_000

    leader = orchestrator(db, clock, 101, watches=[slow, lambda: ran.append("after")])
    assert leader.try_acquire_leader() and leader.step_once()
    assert ran == ["slow"]


# -- commands ----------------------------------------------------------------------------------------------------------

def test_outbox_commands_run_watch_flush_and_recheck(db):
    clock = Clock()
    ran: list[str] = []

    def batches_watch() -> None:
        ran.append("batches")

    leader = orchestrator(db, clock, 101, watches=[batches_watch],
                          actions={"flush_events": lambda: ran.append("flush"), "recheck_orch": lambda: ran.append("recheck")})
    ids = [enqueue_command(db, kind, "orchestrator", payload, now_ms=clock.now)[0] for kind, payload in
           [("run_watch", {"watch": "batches_watch"}), ("flush_events", {}), ("recheck_orch", {})]]
    other, _ = enqueue_command(db, "run_watch", "watchdog", {"watch": "batches_watch"}, now_ms=clock.now)
    assert leader.try_acquire_leader() and leader.step_once()
    assert ran == ["batches", "flush", "recheck", "batches"]
    assert [get_command(db, i).status for i in ids] == ["done"] * 3   # type: ignore[union-attr]
    assert get_command(db, other).status == "pending"                  # type: ignore[union-attr]


def test_unknown_command_is_nacked_retried_then_dead_lettered(db):
    clock = Clock()
    leader = orchestrator(db, clock, 101, retry_delay_ms=10)
    cmd_id, _ = enqueue_command(db, "reboot_host", "orchestrator", {}, max_attempts=2, now_ms=clock.now)
    bad_watch, _ = enqueue_command(db, "run_watch", "orchestrator", {"watch": "nope"}, max_attempts=1, now_ms=clock.now)
    assert leader.try_acquire_leader() and leader.step_once()
    first = get_command(db, cmd_id)
    assert first is not None and first.status == "pending" and "unknown command kind" in first.last_error
    assert get_command(db, bad_watch).status == "dead_letter"          # type: ignore[union-attr]
    clock.now += 20
    assert leader.step_once()
    assert get_command(db, cmd_id).status == "dead_letter"             # type: ignore[union-attr]


def test_stale_claim_epoch_cannot_ack(db):
    clock = Clock()
    cmd_id, _ = enqueue_command(db, "flush_events", "orchestrator", {}, now_ms=clock.now)
    stale, = claim_commands(db, "orchestrator", "orchestrator:old:1", lease_ms=100, now_ms=clock.now)
    clock.now += 200                                          # the old leader's claim ran out
    ran: list[str] = []
    leader = orchestrator(db, clock, 202, actions={"flush_events": lambda: ran.append("flush")})
    assert leader.try_acquire_leader() and leader.step_once()
    assert ran == ["flush"]
    fresh = get_command(db, cmd_id)
    assert fresh is not None and fresh.status == "done" and fresh.claim_epoch > stale.claim_epoch
    assert not ack_command(db, cmd_id, "orchestrator:old:1", stale.claim_epoch, now_ms=clock.now)


# -- telemetry ---------------------------------------------------------------------------------------------------------

def test_sqlite_failure_is_telemetry_degraded_not_a_crash(db, monkeypatch):
    clock = Clock()
    ran: list[str] = []
    leader = orchestrator(db, clock, 101, watches=[lambda: ran.append("w")])
    assert leader.try_acquire_leader()

    def broken(*_a: Any, **_k: Any) -> Any:
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(leases, "renew_component_lease", broken)
        assert leader.tick() == "telemetry_degraded"
        assert leader.is_leader and ran == []                 # no false loss of leadership, nothing killed
    marked = leases.get_component_lease(db, COMPONENT_ID)
    assert marked is not None and marked.status == "telemetry_degraded" and "disk I/O" in marked.telemetry_error
    assert leader.tick() == "leader" and ran == ["w"]
    assert leases.get_component_lease(db, COMPONENT_ID).status == "healthy"   # type: ignore[union-attr]


def test_failing_watch_does_not_stop_siblings(db):
    clock = Clock()
    ran: list[str] = []

    def broken_watch() -> None:
        raise RuntimeError("boom")

    leader = orchestrator(db, clock, 101, watches=[broken_watch, lambda: ran.append("next")])
    assert leader.try_acquire_leader() and leader.tick() == "leader"
    assert ran == ["next"]
    assert db.get_fed_kv(STATUS_KEY)["watches"]["broken_watch"].startswith("error: RuntimeError")


# -- board-server gating -----------------------------------------------------------------------------------------------

def test_gates_are_off_unless_split_daemons_is_one(db, monkeypatch):
    own = leases.acquire_component_lease(db, COMPONENT_ID, "orchestrator", os.getpid(),
                                         read_process_start_ns(os.getpid()) or 0, 60_000)
    assert own.ok
    for value in (None, "0", "yes"):
        if value is None:
            monkeypatch.delenv("BOARD_SPLIT_DAEMONS", raising=False)
        else:
            monkeypatch.setenv("BOARD_SPLIT_DAEMONS", value)
        monkeypatch.setenv("BOARD_ORCHESTRATOR_DAEMON", "1")
        assert split_orch.orchestrator_daemon_enabled() is False
        assert split_orch.has_live_orchestrator_lease(db) is False
        assert split_orch.should_skip_inprocess_orch(db) is False
        assert split_orch.should_skip_inprocess_orch() is False


def test_split_gates_read_daemon_flag_and_live_lease(db, monkeypatch):
    monkeypatch.setenv("BOARD_SPLIT_DAEMONS", "1")
    monkeypatch.delenv("BOARD_ORCHESTRATOR_DAEMON", raising=False)
    assert not split_orch.should_skip_inprocess_orch(db)
    assert not split_orch.has_live_orchestrator_lease(object())
    with subprocess.Popen([sys.executable, "-I", "-c", "pass"]) as gone:
        start = read_process_start_ns(gone.pid) or 1
        gone.wait(timeout=30)
    assert leases.acquire_component_lease(db, COMPONENT_ID, "orchestrator", gone.pid, start, 60_000).ok
    assert not split_orch.has_live_orchestrator_lease(db)              # the owner is verifiably dead
    lease = leases.get_component_lease(db, COMPONENT_ID)
    assert lease is not None
    leases.release_component_lease(db, COMPONENT_ID, lease.pid, lease.proc_start_ns, lease.epoch)
    assert leases.acquire_component_lease(db, COMPONENT_ID, "orchestrator", os.getpid(),
                                          read_process_start_ns(os.getpid()) or 0, 60_000).ok
    assert split_orch.has_live_orchestrator_lease(db)
    assert split_orch.should_skip_inprocess_orch(db)
    assert not split_orch.has_live_orchestrator_lease(db, now_ms=leases.clock_ms(None) + 120_000)
    monkeypatch.setenv("BOARD_ORCHESTRATOR_DAEMON", "1")
    assert split_orch.orchestrator_daemon_enabled() and split_orch.should_skip_inprocess_orch()


class _Stop(Exception):
    pass


def _one_round(monkeypatch: pytest.MonkeyPatch, watches: list[Any]) -> tuple[list[str], list[str]]:
    from board import orch, store
    calls: list[str] = []
    dispatched: list[str] = []
    for mod, name in [(orch, "orch_recheck"), (orch.batches, "watch"), (orch.followups, "watch"),
                      (orch.intake, "tick"), (orch, "flush_events")]:
        monkeypatch.setattr(mod, name, lambda label=f"{mod.__name__}.{name}": calls.append(label))
    monkeypatch.setattr(orch, "WATCHES", watches)
    monkeypatch.setattr(orch, "dispatch_watches",
                        lambda ws=None: dispatched.extend(getattr(w, "__name__", "") for w in (orch.WATCHES if ws is None else ws)))

    def stop(_s: float) -> None:
        raise _Stop

    monkeypatch.setattr(orch.time, "sleep", stop)
    monkeypatch.setattr(store, "board_store", lambda: (_ for _ in ()).throw(AssertionError("database read")))
    with pytest.raises(_Stop):
        orch.events_loop()
    return calls, dispatched


def sync_watchdog_runs() -> bool:
    return False


def rounds_tick() -> None:
    pass


def test_events_loop_default_mode_is_untouched(monkeypatch):
    for value in (None, "0"):
        if value is None:
            monkeypatch.delenv("BOARD_SPLIT_DAEMONS", raising=False)
        else:
            monkeypatch.setenv("BOARD_SPLIT_DAEMONS", value)
        monkeypatch.setenv("BOARD_ORCHESTRATOR_DAEMON", "1")       # ignored without BOARD_SPLIT_DAEMONS=1
        calls, dispatched = _one_round(monkeypatch, [rounds_tick, sync_watchdog_runs])
        assert calls == ["board.orch.orch_recheck", "board.batches.watch", "board.followups.watch",
                         "board.intake.tick", "board.orch.flush_events"]
        assert dispatched == ["rounds_tick", "sync_watchdog_runs"]   # and board_store was never read


def test_events_loop_split_mode_skips_duplicates_keeps_watchdog_sync(monkeypatch, db):
    from board import store
    monkeypatch.setenv("BOARD_SPLIT_DAEMONS", "1")
    monkeypatch.setenv("BOARD_ORCHESTRATOR_DAEMON", "1")
    calls, dispatched = _one_round(monkeypatch, [rounds_tick, sync_watchdog_runs])
    assert calls == [] and dispatched == ["sync_watchdog_runs"]
    monkeypatch.delenv("BOARD_ORCHESTRATOR_DAEMON")             # only a live lease says the daemon leads now
    monkeypatch.setattr(store, "board_store", lambda: db)
    from board import orch
    assert not orch._external_orchestrator_round()
    assert leases.acquire_component_lease(db, COMPONENT_ID, "orchestrator", os.getpid(),
                                          read_process_start_ns(os.getpid()) or 0, 60_000).ok
    monkeypatch.setattr(orch, "WATCHES", [rounds_tick, sync_watchdog_runs])
    seen: list[list[str]] = []
    monkeypatch.setattr(orch, "dispatch_watches", lambda ws=None: seen.append([w.__name__ for w in ws or []]))
    assert orch._external_orchestrator_round() and seen == [["sync_watchdog_runs"]]


# -- real processes ----------------------------------------------------------------------------------------------------

def _spawn(data: Path, log: str, *extra: str) -> subprocess.Popen[bytes]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_") and k != "NOTIFY_SOCKET"}
    env.update(BOARD_DATA=str(data), BOARD_SPLIT_DAEMONS="1", BOARD_ORCHESTRATOR_DAEMON="1")
    out = (data / log).open("ab")
    try:
        return subprocess.Popen([sys.executable, "-I", "-m", "board.daemons.orchestrator", "--data-dir", str(data),
                                 "--interval", "0.1", "--lease-ttl-ms", "1500", "--watch", "gc:collect", *extra],
                                cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if sys.platform == "win32" else 0)
    finally:
        out.close()


def _graceful_stop(proc: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)   # type: ignore[attr-defined,unused-ignore]
    else:
        proc.send_signal(signal.SIGTERM)


def _stop_all(procs: list[subprocess.Popen[bytes]]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)


def _status(db: SqliteBoardStore) -> dict[str, Any]:
    got = db.get_fed_kv(STATUS_KEY, {})
    return got if isinstance(got, dict) else {}


def test_real_leader_killed_standby_promotes_and_runs_watches(tmp_path, db):
    procs: list[subprocess.Popen[bytes]] = []
    try:
        leader = _spawn(tmp_path, "leader.log", "--instance-id", "a")
        procs.append(leader)
        first = until(lambda: leases.get_component_lease(db, COMPONENT_ID), lambda x: x is not None and x.pid == leader.pid,
                      what="leader lease")
        until(lambda: _status(db), lambda s: s.get("pid") == leader.pid and s.get("watches") == {"collect": "ok"},
              what="leader ticks")
        second = _spawn(tmp_path, "intruder.log", "--instance-id", "b")      # no --standby: cannot steal, exits 1
        procs.append(second)
        assert second.wait(timeout=30) == 1
        standby = _spawn(tmp_path, "standby.log", "--instance-id", "c", "--standby")
        procs.append(standby)
        time.sleep(0.5)
        assert standby.poll() is None
        held = leases.get_component_lease(db, COMPONENT_ID)
        assert held is not None and held.pid == leader.pid
        leader.kill()                                                      # SIGKILL: no release, the TTL must run out
        leader.wait(timeout=30)
        promoted = until(lambda: leases.get_component_lease(db, COMPONENT_ID),
                         lambda x: x is not None and x.pid == standby.pid, timeout=30, what="standby promotion")
        assert promoted.epoch > first.epoch
        status = until(lambda: _status(db), lambda s: s.get("pid") == standby.pid and s.get("ticks", 0) >= 2,
                       what="standby ticks")
        assert status["instance_id"] == "c" and status["watches"] == {"collect": "ok"}
        assert "leader epoch" in (tmp_path / "standby.log").read_text(encoding="utf-8", errors="replace")
    finally:
        _stop_all(procs)


def test_real_graceful_stop_hands_over_without_ttl(tmp_path, db):
    procs: list[subprocess.Popen[bytes]] = []
    try:
        env_ttl = "60000"                                                  # far longer than the wait below
        leader = _spawn(tmp_path, "leader.log", "--lease-ttl-ms", env_ttl)
        procs.append(leader)
        first = until(lambda: leases.get_component_lease(db, COMPONENT_ID), lambda x: x is not None and x.pid == leader.pid,
                      what="leader lease")
        standby = _spawn(tmp_path, "standby.log", "--standby", "--lease-ttl-ms", env_ttl)
        procs.append(standby)
        time.sleep(0.5)
        t0 = time.monotonic()
        _graceful_stop(leader)
        assert leader.wait(timeout=30) == 0
        promoted = until(lambda: leases.get_component_lease(db, COMPONENT_ID),
                         lambda x: x is not None and x.pid == standby.pid, timeout=20, what="standby promotion")
        assert time.monotonic() - t0 < 20 and promoted.epoch > first.epoch
        _graceful_stop(standby)
        assert standby.wait(timeout=30) == 0
        assert leases.get_component_lease(db, COMPONENT_ID) is None
    finally:
        _stop_all(procs)


def test_cli_rejects_bad_interval_and_ttl(tmp_path):
    for bad in (["--interval", "0"], ["--interval", "nan"], ["--lease-ttl-ms", "0"], ["--watch", "nocolon"]):
        got = subprocess.run([sys.executable, "-I", "-m", "board.daemons.orchestrator", "--data-dir", str(tmp_path), *bad],
                             cwd=ROOT, capture_output=True, timeout=60)
        assert got.returncode == 2, bad


def test_module_import_does_not_load_the_store():
    code = ("import sys, board.daemons.orchestrator as o; "
            "print(json.dumps(['board.store' in sys.modules, 'board.orch' in sys.modules]))")
    got = subprocess.run([sys.executable, "-I", "-c", "import json; " + code], cwd=ROOT, capture_output=True,
                         text=True, timeout=60, check=True)
    assert json.loads(got.stdout) == [False, False]


def test_orchestrator_unit_template():
    unit = (ROOT / "deploy/linux/daemons/board-orchestrator.service").read_text(encoding="utf-8").splitlines()
    for line in ("Type=notify", "PartOf=board.target", "User=board", "Group=board",
                 "WorkingDirectory=@BOARD_HOME@/board", "EnvironmentFile=-/etc/board/board.env",
                 "Environment=BOARD_DATA=@BOARD_HOME@/board-data", "Environment=BOARD_SPLIT_DAEMONS=1",
                 "Environment=BOARD_ORCHESTRATOR_DAEMON=1",
                 "ExecStart=@BOARD_HOME@/board/.venv/bin/python -I -m board.daemons.orchestrator --standby",
                 "WatchdogSec=60", "Restart=always", "RestartSec=3", "MemoryMax=512M", "KillMode=mixed"):
        assert line in unit, line

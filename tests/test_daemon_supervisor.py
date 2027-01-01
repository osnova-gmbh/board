from dataclasses import replace
import json
import sqlite3
import subprocess
import sys

import pytest

from board import peers
from board.daemons import leases, outbox
from board.daemons.supervisor import (
    SUPERVISOR_ACTIONS, ProcessProbe, Supervisor, SupervisorExecutor, assess_component_health, probe_process,
)
from board.db import SqliteBoardStore


def test_live_child_survives_reader_failure(tmp_path, monkeypatch):
    db = SqliteBoardStore(tmp_path / "board.db")
    with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        try:
            start = peers.started(child.pid)
            if start is None:
                pytest.skip("process start unavailable")
            assert probe_process(child.pid, start).alive is True
            assert probe_process(child.pid, start + 1).alive is False
            leases.acquire_component_lease(db, "worker", "server", child.pid, start, 10, now_ms=0)
            supervisor = Supervisor(db, "active")
            assert supervisor.tick(now_ms=0)[0].health == "healthy"

            def broken_reader(store):
                raise sqlite3.OperationalError("disk I/O error")

            with monkeypatch.context() as patch:
                patch.setattr(leases, "list_component_leases", broken_reader)
                incident = supervisor.tick(now_ms=1)[0]
                assert incident.health == "telemetry_degraded"
                assert not incident.should_restart and not incident.should_kill
                marked = leases.get_component_lease(db, "worker")
                assert marked is not None
                assert marked.status == "telemetry_degraded" and marked.lease_until == 10
                assert not supervisor.tick(now_ms=300_001)[0].should_escalate
                assert not outbox.list_commands(db)
                assert supervisor.tick(now_ms=300_002)[0].should_escalate
            for now in range(300_003, 300_010):
                result = supervisor.tick(now_ms=now)[0]
                assert result.root_cause_fingerprint == incident.root_cause_fingerprint
                assert not result.should_restart and not result.should_kill
            command, = outbox.list_commands(db)
            assert json.loads(command.payload_json)["action"] == "escalate_to_owner"
            assert child.poll() is None
        finally:
            assert child.stdin is not None
            child.stdin.close()
            child.wait(timeout=10)


def test_unknown_probe_stale_heartbeat_and_fingerprint(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    lease = leases.acquire_component_lease(db, "a", "server", 1, 2, 10, now_ms=0).lease
    assert lease is not None
    unknown = ProcessProbe(None, None, "permission denied")
    assert assess_component_health(lease, unknown, now_ms=9).health == "healthy"
    stale = assess_component_health(lease, unknown, now_ms=10)
    assert stale.health == "telemetry_degraded" and not stale.should_kill and not stale.should_restart
    a = assess_component_health(lease, unknown, False, "SQLITE_BUSY 0x1234", 1)
    b = assess_component_health(replace(lease, pid=3), unknown, False, "SQLITE_BUSY 0xabcd", 2)
    assert a.root_cause_fingerprint == b.root_cause_fingerprint


def test_executor_modes(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    lease = leases.acquire_component_lease(db, "a", "server", 1, 2, 10, now_ms=0).lease
    assert lease is not None
    dead = assess_component_health(lease, ProcessProbe(False, None), now_ms=1)
    observe = SupervisorExecutor(db)
    active = SupervisorExecutor(db, "active")
    for action in SUPERVISOR_ACTIONS - {"escalate_to_owner"}:
        with pytest.raises(PermissionError):
            observe.execute(action, dead, lease)
        assert active.execute(action, dead, lease)[1]
        assert not active.execute(action, dead, lease)[1]
    with pytest.raises(ValueError):
        active.execute("unknown", dead, lease)


def test_distinct_crashes_and_backoff(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    supervisor = Supervisor(db, "active", probe=lambda *_: ProcessProbe(False, None))
    for n in range(8):
        now = n * 2000
        leases.acquire_component_lease(db, "worker", "server", n + 1, 1, 100, now_ms=now)
        result = supervisor.tick(now_ms=now)[0]
        if n == 0:
            for t in range(10):
                assert not supervisor.tick(now_ms=t)[0].should_restart
            assert supervisor.tick(now_ms=1000)[0].should_restart
    assert result.health == "crash_loop" and result.should_escalate and not result.should_restart
    supervisor.tick(now_ms=15_000)
    assert [json.loads(c.payload_json)["action"] for c in outbox.list_commands(db)] == ["restart_component", "escalate_to_owner"]

"""board-supervisor observes by default. Active mode queues fenced intents only."""
import argparse
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
import sys
import threading
from typing import Literal, get_args

from board import peers
from board.db import SqliteBoardStore
from . import leases
from .detached import read_process_start_ns
from .leases import ComponentLease, clock_ms
from .outbox import enqueue_command

Action = Literal["restart_component", "rollback_release", "quarantine_watchdog_shard",
                 "reopen_telemetry_reader", "nudge_thread", "escalate_to_owner"]
SUPERVISOR_ACTIONS = frozenset(get_args(Action))
DB_ERRORS = SqliteBoardStore.telemetry_errors


@dataclass(frozen=True)
class ProcessProbe:
    alive: bool | None
    cpu_ticks: int | None
    unreadable_reason: str = ""


def probe_process(pid: int, proc_start_ns: int) -> ProcessProbe:
    if pid <= 0:
        return ProcessProbe(None, None, "invalid pid")
    try:
        if sys.platform.startswith("linux"):
            fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")", 1)[1].split()
            start = int(fields[19])
            if not proc_start_ns:
                return ProcessProbe(None, None, "missing start time")
            # clock ticks (peers.started) or nanoseconds (detached.read_process_start_ns, board-watchdog's leases)
            same = proc_start_ns in (start, start * 1_000_000_000 // os.sysconf("SC_CLK_TCK"))
            return ProcessProbe(same, int(fields[11]) + int(fields[12]))
        start = peers.started(pid)
        if start is not None and proc_start_ns:
            return ProcessProbe(proc_start_ns in (start, read_process_start_ns(pid)), None)
        if sys.platform == "win32":
            from board.store import _alive
            return ProcessProbe(_alive(pid), None, "start time unavailable")
    except FileNotFoundError:
        if Path("/proc/self/stat").is_file():
            return ProcessProbe(False, None, "pid gone")
    except (OSError, ValueError, IndexError, OverflowError) as exc:
        return ProcessProbe(None, None, type(exc).__name__)
    return ProcessProbe(None, None, "process identity unavailable")


@dataclass(frozen=True)
class ComponentAssessment:
    component_id: str
    role: str
    health: str
    root_cause_fingerprint: str
    should_kill: bool
    should_restart: bool
    should_escalate: bool
    reason: str


def _assessment(lease: ComponentLease, health: str, category: str, escalate: bool = False) -> ComponentAssessment:
    key = json.dumps([lease.component_id, lease.role, health, category], separators=(",", ":"))
    return ComponentAssessment(lease.component_id, lease.role, health, hashlib.sha256(key.encode()).hexdigest(),
                               False, health == "process_dead", escalate, category)


def _category(error: str) -> str:
    error = error.lower()
    if "busy" in error or "locked" in error:
        return "sqlite_busy"
    if "ioerr" in error or "i/o" in error:
        return "sqlite_ioerr"
    return "read_error" if error and error != "stale_heartbeat" else "stale_heartbeat"


def assess_component_health(lease: ComponentLease, probe: ProcessProbe, telemetry_ok: bool = True,
                            telemetry_error: str = "", now_ms: int | None = None, *,
                            telemetry_degraded_escalate_s: float = 300, degraded_since_ms: int | None = None) -> ComponentAssessment:
    now = clock_ms(now_ms)
    if probe.alive is False:
        return _assessment(lease, "process_dead", "process_identity_lost")
    if not telemetry_ok or lease.lease_until <= now or lease.status == "telemetry_degraded":
        since = degraded_since_ms
        if since is None:
            since = lease.lease_until if lease.lease_until <= now else lease.updated_at if lease.status == "telemetry_degraded" else now
        return _assessment(lease, "telemetry_degraded", _category(telemetry_error or lease.telemetry_error),
                           now - since > telemetry_degraded_escalate_s * 1000)
    return _assessment(lease, "healthy", "ok")


def validate_supervisor_action(action: str, mode: str = "observe") -> None:
    if action not in SUPERVISOR_ACTIONS or mode not in {"observe", "active"}:
        raise ValueError("invalid supervisor action or mode")
    if mode == "observe" and action != "escalate_to_owner":
        raise PermissionError("observe mode permits incident reporting only")


class SupervisorExecutor:
    def __init__(self, store: SqliteBoardStore, mode: str = "observe"):
        validate_supervisor_action("escalate_to_owner", mode)
        self.store = store
        self.mode = mode

    def execute(self, action: str, assessment: ComponentAssessment, lease: ComponentLease, *,
                now_ms: int | None = None) -> tuple[int, bool]:
        validate_supervisor_action(action, self.mode)
        if action == "restart_component" and not assessment.should_restart:
            raise PermissionError("restart requires confirmed process death")
        fingerprint = assessment.root_cause_fingerprint
        payload = dict(action=action, component_id=lease.component_id, expected_epoch=lease.epoch,
                       fingerprint=fingerprint, reason=assessment.reason)
        return enqueue_command(self.store, "supervisor_escalate", "supervisor", payload,
                               dedupe_key=f"{action}:{fingerprint}:{lease.epoch}", now_ms=now_ms)


class CrashLoopBreaker:
    def __init__(self) -> None:
        self.crashes: deque[int] = deque()
        self.identity: tuple[int, int] | None = None
        self.retry_at = 0

    def assess(self, lease: ComponentLease, result: ComponentAssessment, now: int) -> ComponentAssessment:
        while self.crashes and self.crashes[0] <= now - 60_000:
            self.crashes.popleft()
        identity = (lease.pid, lease.proc_start_ns)
        if identity != self.identity:
            self.identity = identity
            self.crashes.append(now)
            self.retry_at = now + min(15, 2 ** min(4, len(self.crashes) - 1)) * 1000
        if len(self.crashes) >= 8:
            return _assessment(lease, "crash_loop", "repeated_crashes", True)
        return replace(result, should_restart=now >= self.retry_at)


class Supervisor:
    def __init__(self, store: SqliteBoardStore, mode: str = "observe", *,
                 probe: Callable[[int, int], ProcessProbe] = probe_process, telemetry_degraded_escalate_s: float = 300):
        self.executor = SupervisorExecutor(store, mode)
        self.probe = probe
        self.threshold = telemetry_degraded_escalate_s
        self.breakers: dict[str, CrashLoopBreaker] = {}
        self.degraded: dict[str, tuple[int, int]] = {}
        self.emitted: dict[str, tuple[str, int]] = {}
        self.cached: list[ComponentLease] = []

    def tick(self, *, now_ms: int | None = None) -> list[ComponentAssessment]:
        now = clock_ms(now_ms)
        error = ""
        try:
            self.cached = leases.list_component_leases(self.executor.store)
        except DB_ERRORS as exc:
            error = str(exc) or "read_error"
            if not self.cached:
                raise
        results = []
        for lease in self.cached:
            key = lease.component_id
            if key == "supervisor":
                continue
            probe = self.probe(lease.pid, lease.proc_start_ns)
            epoch, since = self.degraded.get(key, (lease.epoch, min(now, lease.lease_until)))
            if epoch != lease.epoch:
                since = min(now, lease.lease_until)
            result = assess_component_health(lease, probe, not error, error, now,
                                             telemetry_degraded_escalate_s=self.threshold, degraded_since_ms=since)
            if result.health == "telemetry_degraded":
                self.degraded[key] = (lease.epoch, since)
                if lease.status != "telemetry_degraded":
                    try:
                        leases.mark_telemetry_degraded(self.executor.store, key, result.reason, now_ms=now, expected_epoch=lease.epoch)
                    except DB_ERRORS:
                        pass  # The reader can recover before the writer.
            else:
                self.degraded.pop(key, None)
            if result.health == "process_dead":
                result = self.breakers.setdefault(key, CrashLoopBreaker()).assess(lease, result, now)
            results.append(result)
            incident = (result.root_cause_fingerprint, lease.epoch)
            if self.emitted.get(key) == incident:
                continue
            if result.should_escalate:
                action = "escalate_to_owner"
            elif result.should_restart and self.executor.mode == "active" and not error:
                action = "restart_component"
            else:
                continue
            self.executor.execute(action, result, lease, now_ms=now)
            self.emitted[key] = incident
        return results


def sd_notify(message: str) -> None:
    address = os.getenv("NOTIFY_SOCKET")
    if address and hasattr(socket, "AF_UNIX"):
        if address.startswith("@"):
            address = "\0" + address[1:]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                sock.sendto(message.encode(), address)
        except OSError as exc:
            print(f"sd_notify: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(prog="board-supervisor")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--mode", choices=("observe", "active"), default=os.getenv("BOARD_SUPERVISOR_MODE", "observe"))
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("BOARD_DATA", ".")))
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("interval must be positive and finite")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    store = SqliteBoardStore(args.data_dir / "board.db")
    supervisor = Supervisor(store, args.mode)
    pid = os.getpid()
    start = peers.started(pid) or 0
    ttl = max(15_000, int(args.interval * 3000))
    acquired = leases.acquire_component_lease(store, "supervisor", "supervisor", pid, start, ttl)
    owner = acquired.lease
    if not acquired.ok or owner is None:
        return 1
    try:
        sd_notify("READY=1")
        while not stop.is_set():
            try:
                renewed = leases.renew_component_lease(store, "supervisor", pid, start, owner.epoch, ttl)
                if not renewed.ok or renewed.lease is None:
                    return 1
                owner = renewed.lease
                supervisor.tick()
                sd_notify("WATCHDOG=1")
            except DB_ERRORS as exc:
                print(f"telemetry_degraded: {exc}", file=sys.stderr)
                if args.once:
                    return 1
            if args.once or stop.wait(args.interval):
                break
    finally:
        leases.release_component_lease(store, "supervisor", pid, start, owner.epoch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""board-orchestrator: the orchestrator sweeps outside board-server, one leader at a time.

python -I -m board.daemons.orchestrator [--standby]

Opt-in only: board-server hands its orchestrator sweeps over only when BOARD_SPLIT_DAEMONS=1, and then only while
BOARD_ORCHESTRATOR_DAEMON=1 is set or a live "orchestrator" component lease exists. With BOARD_SPLIT_DAEMONS unset or 0
board-server runs orch.events_loop exactly as before and never reads this module's lease.

One leader holds the "orchestrator" component lease (fenced, monotonic epochs). A --standby instance polls until the
leader releases the lease (SIGTERM, SIGINT, SIGBREAK) or the lease expires (the leader was killed), then takes it with a
higher epoch. Losing the lease stops every sweep and command at once; nothing is killed.

The sweeps (watches) are resolved lazily, at the first leader tick, from "module:function" specs. The module itself
never imports board.store, so a standby instance does none of board-server's start-up work.

The helpers at the bottom (orchestrator_daemon_enabled, has_live_orchestrator_lease, should_skip_inprocess_orch) are
what board-server reads when BOARD_SPLIT_DAEMONS=1.
"""
import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import importlib
import json
import math
import os
from pathlib import Path
import signal
import sys
import threading
from typing import Any

from board.db import SqliteBoardStore
from . import leases
from .detached import read_process_start_ns
from .leases import LeaseConflictKind, clock_ms
from .outbox import Command, ack_command, claim_commands, nack_command
from .supervisor import probe_process, sd_notify

COMPONENT_ID = "orchestrator"
ROLE = "orchestrator"
STATUS_KEY = "@fed:orchestrator:status"      # @fed: keys survive board-server's full snapshot writes
COMMAND_LEASE_MS = 30_000
# The sweeps board-server's events_loop runs before its WATCHES, in the same order.
DEFAULT_WATCH_SPECS: tuple[str, ...] = (
    "board.orch:orch_recheck",
    "board.batches:watch",
    "board.followups:watch",
    "board.intake:tick",
    "board.orch:flush_events",
)
DEFAULT_ACTION_SPECS: dict[str, str] = {
    "flush_events": "board.orch:flush_events",
    "recheck_orch": "board.orch:orch_recheck",
}
# WATCHES board-server keeps running while board-orchestrator owns the sweeps: they feed board-server's own page.
SERVER_WATCH_NAMES = frozenset({"sync_watchdog_runs"})


class CommandError(Exception):
    """A command that cannot be carried out now; nacked for a bounded retry."""


def resolve_spec(spec: str) -> Callable[[], Any]:
    module, sep, attr = spec.partition(":")
    if not sep or not module or not attr:
        raise ValueError(f"watch spec must be module:function, got {spec!r}")
    target: Any = importlib.import_module(module)
    for part in attr.split("."):
        target = getattr(target, part)
    if not callable(target):
        raise ValueError(f"{spec} is not callable")
    return target


def watch_name(watch: Callable[[], Any]) -> str:
    return str(getattr(watch, "__name__", None) or type(watch).__name__)


def _lazy(spec: str) -> Callable[[], Any]:
    resolved: list[Callable[[], Any]] = []

    def call() -> Any:
        if not resolved:
            resolved.append(resolve_spec(spec))
        return resolved[0]()

    call.__name__ = spec.rpartition(":")[2].replace(".", "_")
    call.__qualname__ = spec
    return call


def lazy_watches(specs: Sequence[str]) -> list[Callable[[], Any]]:
    """Callables that import their module on first call: a standby never imports board.store."""
    for spec in specs:
        module, sep, attr = spec.partition(":")
        if not sep or not module or not attr:
            raise ValueError(f"watch spec must be module:function, got {spec!r}")
    return [_lazy(spec) for spec in specs]


@dataclass
class BoardOrchestrator:
    store: SqliteBoardStore
    instance_id: str = ""
    lease_ttl_ms: int = 30_000
    retry_delay_ms: int = 1_000
    watches: list[Callable[[], Any]] = field(default_factory=list)
    actions: dict[str, Callable[[], Any]] = field(default_factory=dict)
    pid: int = field(default_factory=os.getpid)
    start_ns: int = 0
    epoch: int = 0
    lease_until: int = 0
    ticks: int = 0
    last_error: str = ""
    clock: Callable[[], int] = field(default=lambda: clock_ms(None))

    def __post_init__(self) -> None:
        self.start_ns = self.start_ns or read_process_start_ns(self.pid) or 0
        self.instance_id = self.instance_id or str(self.pid)

    @property
    def worker_id(self) -> str:
        return f"{COMPONENT_ID}:{self.instance_id}:{self.pid}"

    @property
    def is_leader(self) -> bool:
        return self.epoch > 0

    # -- leader lease ---------------------------------------------------------------------------------------------
    def try_acquire_leader(self) -> bool:
        got = leases.acquire_component_lease(self.store, COMPONENT_ID, ROLE, self.pid, self.start_ns,
                                             self.lease_ttl_ms, now_ms=self.clock())
        if not got.ok or got.lease is None:
            return False
        self.epoch, self.lease_until = got.lease.epoch, got.lease.lease_until
        return True

    def _renew(self) -> bool:
        got = leases.renew_component_lease(self.store, COMPONENT_ID, self.pid, self.start_ns, self.epoch,
                                           self.lease_ttl_ms, status="healthy", now_ms=self.clock())
        if not got.ok and got.conflict is LeaseConflictKind.LEASE_EXPIRED:
            got = leases.acquire_component_lease(self.store, COMPONENT_ID, ROLE, self.pid, self.start_ns,
                                                 self.lease_ttl_ms, now_ms=self.clock())
        if not got.ok or got.lease is None:
            self.epoch = self.lease_until = 0
            return False
        self.epoch, self.lease_until = got.lease.epoch, got.lease.lease_until
        return True

    def _still_leader(self) -> bool:
        return self.is_leader and self.clock() < self.lease_until

    # -- one cycle ------------------------------------------------------------------------------------------------
    def step_once(self) -> bool:
        """Renew, take commands, run the watches. False when this instance is not (or no longer) the leader."""
        if not self.is_leader or not self._renew():
            return False                  # someone else leads: run nothing, kill nothing
        self.consume_commands()
        results: dict[str, str] = {}
        for watch in list(self.watches):
            if not self._still_leader():  # a slow watch ran past the lease: a standby may lead now
                break
            results[watch_name(watch)] = self._run(watch)
        self.ticks += 1
        self.store.put_fed_kv(STATUS_KEY, {
            "instance_id": self.instance_id, "pid": self.pid, "epoch": self.epoch, "ticks": self.ticks,
            "updated_at": self.clock(), "watches": results, "last_error": self.last_error,
        })
        return True

    def tick(self) -> str:
        """step_once for the daemon loop: a database error is telemetry trouble, never a crash or a kill."""
        try:
            return "leader" if self.step_once() else "lost"
        except SqliteBoardStore.telemetry_errors as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:500]
            print(f"board-orchestrator: telemetry_degraded: {exc}", file=sys.stderr, flush=True)
            if self.is_leader:
                try:
                    leases.mark_telemetry_degraded(self.store, COMPONENT_ID, self.last_error,
                                                   now_ms=self.clock(), expected_epoch=self.epoch)
                except SqliteBoardStore.telemetry_errors:
                    pass                  # the reader can recover before the writer
            return "telemetry_degraded"

    @staticmethod
    def _run(watch: Callable[[], Any]) -> str:
        try:
            watch()
        except SqliteBoardStore.telemetry_errors:
            raise
        except Exception as exc:          # one failing sweep never stops its siblings
            print(f"board-orchestrator: {watch_name(watch)}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return f"error: {type(exc).__name__}: {exc}"[:300]
        return "ok"

    # -- commands -------------------------------------------------------------------------------------------------
    def consume_commands(self) -> None:
        for cmd in claim_commands(self.store, ROLE, self.worker_id, lease_ms=COMMAND_LEASE_MS, now_ms=self.clock()):
            if not self._still_leader():
                return                    # claimed rows go back to the outbox when their claim lease runs out
            try:
                payload = json.loads(cmd.payload_json or "{}")
                if not isinstance(payload, dict):
                    raise CommandError("payload must be an object")
                self.handle_command(cmd, payload)
            except Exception as exc:      # every failure goes back to the outbox with its reason
                nack_command(self.store, cmd.id, self.worker_id, cmd.claim_epoch, f"{type(exc).__name__}: {exc}"[:500],
                             retry_delay_ms=self.retry_delay_ms, now_ms=self.clock())
            else:
                ack_command(self.store, cmd.id, self.worker_id, cmd.claim_epoch, now_ms=self.clock())

    def handle_command(self, cmd: Command, payload: dict[str, Any]) -> None:
        if cmd.kind == "run_watch":
            name = str(payload.get("watch") or "")
            watch = next((w for w in self.watches if watch_name(w) == name), None)
            if watch is None:
                raise CommandError(f"no watch named {name!r}")
            watch()
        elif cmd.kind in ("flush_events", "recheck_orch"):
            action = self.actions.get(cmd.kind)
            if action is None:
                raise CommandError(f"no action for {cmd.kind}")
            action()
        else:
            raise CommandError(f"unknown command kind {cmd.kind!r}")

    # -- shutdown -------------------------------------------------------------------------------------------------
    def drain(self) -> None:
        """Release the leader lease now, so a standby leads at its next poll instead of after the TTL."""
        if self.epoch:
            leases.release_component_lease(self.store, COMPONENT_ID, self.pid, self.start_ns, self.epoch)
            self.epoch = self.lease_until = 0


def _default_data_dir() -> Path:
    env = os.environ.get("BOARD_DATA")
    if env:
        return Path(env)
    from board import config
    return Path(config.DATA)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="board-orchestrator")
    parser.add_argument("--instance-id", default="", help="a label for the logs; the lease key stays 'orchestrator'")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--lease-ttl-ms", type=int, default=30_000)
    parser.add_argument("--standby", action="store_true", help="wait for the leader to go instead of exiting")
    parser.add_argument("--watch", action="append", default=None, metavar="MODULE:FUNCTION",
                        help="a sweep to run every tick (repeatable); default: the orchestrator sweeps of board.orch")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("interval must be positive and finite")
    if args.lease_ttl_ms <= 0:
        parser.error("lease TTL must be positive")
    try:
        watches = lazy_watches(args.watch if args.watch is not None else DEFAULT_WATCH_SPECS)
    except ValueError as exc:
        parser.error(str(exc))
    data_dir = args.data_dir or _default_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, lambda *_: stop.set())
    daemon = BoardOrchestrator(SqliteBoardStore(data_dir / "board.db"), args.instance_id, args.lease_ttl_ms,
                               watches=watches, actions={k: _lazy(v) for k, v in DEFAULT_ACTION_SPECS.items()})
    label = f"board-orchestrator[{daemon.instance_id}]"
    if not daemon.try_acquire_leader():
        if not args.standby:
            print(f"{label}: the orchestrator lease is held by another live process", file=sys.stderr, flush=True)
            return 1
        print(f"{label}: standby (pid {daemon.pid})", flush=True)
    else:
        print(f"{label}: leader epoch {daemon.epoch} (pid {daemon.pid})", flush=True)
    sd_notify("READY=1")
    code = 0
    try:
        while not stop.is_set():
            if not daemon.is_leader:
                try:
                    if daemon.try_acquire_leader():
                        print(f"{label}: leader epoch {daemon.epoch} (pid {daemon.pid})", flush=True)
                except SqliteBoardStore.telemetry_errors as exc:
                    print(f"{label}: telemetry_degraded: {exc}", file=sys.stderr, flush=True)
            if daemon.is_leader and daemon.tick() == "lost":
                print(f"{label}: lost the orchestrator lease to another process", file=sys.stderr, flush=True)
                if not args.standby:
                    code = 1
                    break
            sd_notify("WATCHDOG=1")
            if args.once or stop.wait(args.interval):
                break
    finally:
        try:
            daemon.drain()
        except SqliteBoardStore.telemetry_errors as exc:
            print(f"{label}: could not release the lease: {exc}", file=sys.stderr, flush=True)
    return code


# -- board-server view (BOARD_SPLIT_DAEMONS=1) ----------------------------------------------------------------------

def _split() -> bool:
    return os.environ.get("BOARD_SPLIT_DAEMONS") == "1"


def orchestrator_daemon_enabled() -> bool:
    return _split() and os.environ.get("BOARD_ORCHESTRATOR_DAEMON") == "1"


def has_live_orchestrator_lease(repo: Any, *, now_ms: int | None = None) -> bool:
    if not _split() or not isinstance(repo, SqliteBoardStore):
        return False
    try:
        lease = leases.get_component_lease(repo, COMPONENT_ID)
    except SqliteBoardStore.telemetry_errors:
        return False
    if lease is None or lease.lease_until <= clock_ms(now_ms):
        return False
    return probe_process(lease.pid, lease.proc_start_ns).alive is not False


def should_skip_inprocess_orch(repo: Any = None) -> bool:
    if not _split():
        return False
    return orchestrator_daemon_enabled() or (repo is not None and has_live_orchestrator_lease(repo))


def server_watches(watches: Sequence[Any]) -> list[Any]:
    """The WATCHES board-server keeps while board-orchestrator owns the sweeps."""
    return [w for w in watches if getattr(w, "__name__", "") in SERVER_WATCH_NAMES]


if __name__ == "__main__":
    raise SystemExit(main())

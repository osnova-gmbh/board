"""board-watchdog@N: the one Board OS daemon; owns detached agent runs outside board-server.

python -I -m board.daemons.watchdog --shard N

The daemon launches agents detached from itself, tails their file-backed logs into fenced run_leases rows and finishes
a run only once its process has verifiably exited. Stopping it (SIGTERM, SIGINT, CTRL_BREAK) releases its leases and
leaves every agent running, so another shard takes the runs over; only an explicit cancel_run command stops an agent.
An unreadable process (inspect_process alive=None) is telemetry trouble, never a dead run.

The helpers at the bottom (split_daemons_enabled, active_watchdog_thread_ids, sync_run_leases_into_state) are what
board-server reads when BOARD_SPLIT_DAEMONS=1. They take the store and state as arguments and never import
board.store, so the daemon stays free of board-server's start-up work. When those rows change, board-server wakes the
AI Supervisor (board/supervisor.py wake) so it looks at the finished or taken-over run on its next round.
"""
import argparse
from collections.abc import Callable
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import signal
import socket
import sys
import threading
import time
from typing import Any
import uuid

from board.db import SqliteBoardStore, message_finished
from . import leases
from .detached import inspect_process, read_process_start_ns, spawn_detached, tail_log_chunk, terminate_detached
from .leases import LeaseConflictKind, RunLease, clock_ms
from .outbox import Command, ack_command, claim_commands, nack_command

ROLE = "watchdog"
KV_PREFIX = "@fed:watchdog:run:"        # @fed: keys survive board-server's first full snapshot write
TERMINAL = ("completed", "failed", "cancelled")
COMMAND_LEASE_MS = 30_000
MAX_TAIL_BYTES = 1 << 20                 # per run per cycle: a burst is read over a few cycles, never all at once
LAST_LINE_CHARS = 2000


def sd_notify(message: str) -> None:
    """systemd's notify protocol (READY=1, WATCHDOG=1) when NOTIFY_SOCKET is set; a no-op elsewhere."""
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


def run_kv_key(run_id: str) -> str:
    return KV_PREFIX + run_id


def read_run_snapshot(store: SqliteBoardStore, run_id: str) -> dict[str, Any]:
    got = store.get_fed_kv(run_kv_key(run_id), {})
    return got if isinstance(got, dict) else {}


def _final_line(path: Path, end: int) -> str:
    """The last non-empty record before end, for the completion summary."""
    try:
        with path.open("rb") as stream:
            start = max(0, end - 65536)
            stream.seek(start)
            data = stream.read(end - start)
    except OSError:
        return ""
    for raw in reversed(data.splitlines()):
        text = raw.decode("utf-8", errors="replace").strip()
        if text:
            return text[:LAST_LINE_CHARS]
    return ""


def final_state_of(last_line: str) -> str:
    """failed only when the last structured event says so; any other exit is a completed run."""
    try:
        event = json.loads(last_line)
    except ValueError:
        return "completed"
    if isinstance(event, dict) and (event.get("type") == "error" or event.get("status") == "failed"):
        return "failed"
    return "completed"


def drain_to_eof(path: Path, offset: int, seq: int) -> tuple[int, int, str]:
    """After the process exited: every remaining record, including a final one without a newline."""
    last = ""
    while True:
        lines, new_offset = tail_log_chunk(path, offset, max_bytes=MAX_TAIL_BYTES)
        if lines:
            seq += len(lines)
            last = next((x for x in reversed(lines) if x.strip()), last)
        if new_offset == offset:
            break
        offset = new_offset
    try:
        size = path.stat().st_size
    except OSError:
        size = offset
    if size > offset:                    # the writer is gone: an unterminated tail is a whole record now
        with path.open("rb") as stream:
            stream.seek(offset)
            rest = stream.read(size - offset).removesuffix(b"\r")
        if rest.strip():
            seq += 1
            last = rest.decode("utf-8", errors="replace")
        offset = size
    return offset, seq, last.strip()[:LAST_LINE_CHARS]


def _atomic_write(target: Path, content: str) -> None:
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


class CommandError(Exception):
    """A command that cannot be carried out now; nacked for a bounded retry."""


@dataclass
class BoardWatchdog:
    store: SqliteBoardStore
    shard: str = "1"
    lease_ttl_ms: int = 15_000
    retry_delay_ms: int = 1_000
    component_id: str = ""
    pid: int = field(default_factory=os.getpid)
    start_ns: int = 0
    epoch: int = 0
    owned: dict[str, int] = field(default_factory=dict)      # run_id -> the watchdog_epoch this shard holds
    draining: bool = False
    clock: Callable[[], int] = field(default=lambda: clock_ms(None))

    def __post_init__(self) -> None:
        self.component_id = self.component_id or f"watchdog-{self.shard}"
        self.start_ns = self.start_ns or read_process_start_ns(self.pid) or 0

    # -- own component lease ------------------------------------------------------------------------------------
    def start(self) -> bool:
        got = leases.acquire_component_lease(self.store, self.component_id, ROLE, self.pid, self.start_ns,
                                             self.lease_ttl_ms, now_ms=self.clock())
        if not got.ok or got.lease is None:
            return False
        self.epoch = got.lease.epoch
        sd_notify("READY=1")
        return True

    def _renew_component(self) -> bool:
        got = leases.renew_component_lease(self.store, self.component_id, self.pid, self.start_ns, self.epoch,
                                           self.lease_ttl_ms, status="healthy", now_ms=self.clock())
        if not got.ok and got.conflict is LeaseConflictKind.LEASE_EXPIRED:
            got = leases.acquire_component_lease(self.store, self.component_id, ROLE, self.pid, self.start_ns,
                                                 self.lease_ttl_ms, now_ms=self.clock())
        if not got.ok or got.lease is None:
            return False
        self.epoch = got.lease.epoch
        return True

    # -- one cycle ------------------------------------------------------------------------------------------------
    def step_once(self) -> bool:
        """Renew, take commands, claim orphans, tail owned runs. False when this shard lost its own lease."""
        if not self._renew_component():
            self.owned.clear()           # someone else is watchdog-N now: stop writing, kill nothing
            return False
        if not self.draining:
            self.consume_commands()
            self.claim_orphans()
        for run_id in list(self.owned):
            self.tail_run(run_id)
        sd_notify("WATCHDOG=1")
        return True

    def consume_commands(self) -> None:
        for cmd in claim_commands(self.store, ROLE, self.component_id, lease_ms=COMMAND_LEASE_MS, now_ms=self.clock()):
            handler = getattr(self, f"_cmd_{cmd.kind}", None)
            try:
                if handler is None:
                    raise CommandError(f"unknown command kind {cmd.kind!r}")
                payload = json.loads(cmd.payload_json)
                if not isinstance(payload, dict):
                    raise CommandError("payload must be an object")
                handler(cmd, payload)
            except Exception as exc:  # every failure goes back to the outbox with its reason
                nack_command(self.store, cmd.id, self.component_id, cmd.claim_epoch,
                             f"{type(exc).__name__}: {exc}"[:500], retry_delay_ms=self.retry_delay_ms,
                             now_ms=self.clock())
            else:
                ack_command(self.store, cmd.id, self.component_id, cmd.claim_epoch, now_ms=self.clock())

    def claim_orphans(self) -> None:
        for lease in leases.list_orphaned_run_leases(self.store, now_ms=self.clock()):
            if lease.run_id not in self.owned:
                self._claim(lease.run_id)

    def _claim(self, run_id: str) -> RunLease | None:
        got = leases.claim_run_lease(self.store, run_id, self.component_id, self.lease_ttl_ms, now_ms=self.clock())
        if not got.ok or got.lease is None:
            return None
        self.owned[run_id] = got.lease.watchdog_epoch
        return got.lease

    # -- commands -------------------------------------------------------------------------------------------------
    def _cmd_dispatch_run(self, cmd: Command, payload: dict[str, Any]) -> None:
        run_id = str(payload.get("run_id") or cmd.run_id or "")
        thread_id = str(payload.get("thread_id") or cmd.thread_id or "")
        args = payload.get("args")
        if not run_id or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise CommandError("dispatch_run needs run_id and args (a list of strings)")
        existing = leases.get_run_lease(self.store, run_id)
        if existing is not None and existing.agent_pid:
            # a redelivered command (crash between launch and ack): never a second agent for one run
            if existing.state == "running" and run_id not in self.owned:
                self._claim(run_id)
            return
        log_path = str(payload.get("log_path") or "")
        cwd = str(payload.get("cwd") or "")
        if not log_path or not cwd:
            raise CommandError("dispatch_run needs cwd and log_path")
        env = payload.get("env")
        child_env = {**os.environ, **{str(k): str(v) for k, v in env.items()}} if isinstance(env, dict) else None
        prompt = payload.get("prompt")
        info = spawn_detached(args, cwd=cwd, log_path=log_path, env=child_env,
                              prompt=prompt if isinstance(prompt, str) else None,
                              scope_name=str(payload.get("scope_name") or f"board-agent-{run_id}"),
                              prefer_systemd_scope=bool(payload.get("prefer_systemd_scope", True)))
        leases.upsert_run_lease(self.store, run_id, thread_id, str(payload.get("mode") or "local"), info.log_path,
                                agent_pid=info.pid, agent_start_ns=info.start_ns,
                                control_endpoint=str(payload.get("control_endpoint") or ""),
                                remote_session_id=str(payload.get("remote_session_id") or ""),
                                state="running", now_ms=self.clock())
        self._claim(run_id)
        self._snapshot(run_id, thread_id, "running", 0, 0, "", detached_mode=info.detached_mode,
                       scope_unit=info.scope_unit, agent_pid=info.pid)

    def _cmd_attach_run(self, cmd: Command, payload: dict[str, Any]) -> None:
        run_id = str(payload.get("run_id") or cmd.run_id or "")
        if run_id in self.owned:
            return
        lease = leases.get_run_lease(self.store, run_id)
        if lease is None or lease.state != "running":
            return                       # nothing to attach to: the run already ended
        if self._claim(run_id) is None:
            raise CommandError(f"run {run_id} is held by {lease.watchdog_id}")

    def _cmd_cancel_run(self, cmd: Command, payload: dict[str, Any]) -> None:
        run_id = str(payload.get("run_id") or cmd.run_id or "")
        lease = leases.get_run_lease(self.store, run_id)
        if lease is None or lease.state != "running":
            return
        if run_id not in self.owned and self._claim(run_id) is None:
            raise CommandError(f"run {run_id} is held by {lease.watchdog_id}")
        grace = payload.get("grace_s", 3.0)
        if lease.agent_pid:
            terminate_detached(lease.agent_pid, expected_start_ns=lease.agent_start_ns,
                               grace_s=float(grace) if isinstance(grace, (int, float)) else 3.0)
        self._finish(run_id, "cancelled")

    def _cmd_steer_run(self, cmd: Command, payload: dict[str, Any]) -> None:
        run_id = str(payload.get("run_id") or cmd.run_id or "")
        message = payload.get("message")
        if not isinstance(message, str) or not message:
            raise CommandError("steer_run needs a message")
        target = str(payload.get("steer_dir") or "")
        if not target:
            lease = leases.get_run_lease(self.store, run_id)
            endpoint = lease.control_endpoint if lease else ""
            target = endpoint if endpoint and Path(endpoint).is_dir() else ""
        if not target or not Path(target).is_dir():
            raise CommandError(f"run {run_id} has no steer directory")
        mid = str(payload.get("message_id") or uuid.uuid4().hex)
        if not mid.replace("-", "").replace("_", "").isalnum():
            raise CommandError("message_id must be alphanumeric")
        _atomic_write(Path(target) / f"{mid}.json", json.dumps({"id": mid, "text": message}))

    # -- tailing --------------------------------------------------------------------------------------------------
    def tail_run(self, run_id: str) -> None:
        epoch = self.owned.get(run_id)
        lease = leases.get_run_lease(self.store, run_id)
        if (epoch is None or lease is None or lease.state != "running" or lease.watchdog_id != self.component_id
                or lease.watchdog_epoch != epoch):
            self.owned.pop(run_id, None)   # taken over or finished elsewhere: drop without writing or killing
            return
        path = Path(lease.log_path)
        lines, offset = tail_log_chunk(path, lease.log_offset, max_bytes=MAX_TAIL_BYTES)
        seq = lease.last_event_seq + len(lines)
        liveness = inspect_process(lease.agent_pid, lease.agent_start_ns) if lease.agent_pid else None
        if liveness is not None and liveness.alive is False:
            self._complete(lease, offset, seq)
            return
        got = leases.renew_run_lease(self.store, run_id, self.component_id, epoch, self.lease_ttl_ms,
                                     log_offset=offset, last_event_seq=seq, now_ms=self.clock())
        if got.ok and got.lease is not None:
            self.owned[run_id] = got.lease.watchdog_epoch
            if lines:
                last = next((x for x in reversed(lines) if x.strip()), "")
                self._snapshot(run_id, lease.thread_id, "running", seq, offset, last.strip()[:LAST_LINE_CHARS])
            return
        self.owned.pop(run_id, None)
        if got.conflict is LeaseConflictKind.LEASE_EXPIRED:
            self._claim(run_id)              # paused past the TTL and nobody took it: claim again, re-read next cycle

    def _complete(self, lease: RunLease, offset: int, seq: int) -> None:
        offset, seq, last = drain_to_eof(Path(lease.log_path), offset, seq)
        if not last:
            last = _final_line(Path(lease.log_path), offset)
        epoch = self.owned[lease.run_id]
        got = leases.renew_run_lease(self.store, lease.run_id, self.component_id, epoch, self.lease_ttl_ms,
                                     log_offset=offset, last_event_seq=seq, now_ms=self.clock())
        if not got.ok or got.lease is None:
            self.owned.pop(lease.run_id, None)
            return
        self.owned[lease.run_id] = got.lease.watchdog_epoch
        self._finish(lease.run_id, final_state_of(last), last=last)

    def _finish(self, run_id: str, state: str, *, last: str | None = None) -> None:
        epoch = self.owned.get(run_id)
        if epoch is None:
            return
        got = leases.finish_run_lease(self.store, run_id, self.component_id, epoch, state, now_ms=self.clock())
        self.owned.pop(run_id, None)
        if got.ok and got.lease is not None:
            done = got.lease
            if last is None:
                last = _final_line(Path(done.log_path), done.log_offset)
            self._snapshot(run_id, done.thread_id, state, done.last_event_seq, done.log_offset, last)

    def _snapshot(self, run_id: str, thread_id: str, state: str, seq: int, offset: int, last: str,
                  **extra: Any) -> None:
        prior = read_run_snapshot(self.store, run_id)
        prior.update(extra)
        prior.update(run_id=run_id, thread_id=thread_id, state=state, last_event_seq=seq, log_offset=offset,
                     watchdog_id=self.component_id, updated_at=self.clock())
        if last:
            prior["last_line"] = last
        self.store.put_fed_kv(run_kv_key(run_id), prior)

    # -- shutdown -------------------------------------------------------------------------------------------------
    def drain(self) -> None:
        """Stop taking work and hand every run back with its offsets; the agents keep running."""
        self.draining = True
        for run_id, epoch in list(self.owned.items()):
            leases.release_run_lease(self.store, run_id, self.component_id, epoch, now_ms=self.clock())
            self.owned.pop(run_id, None)
        if self.epoch:
            leases.release_component_lease(self.store, self.component_id, self.pid, self.start_ns, self.epoch)
            self.epoch = 0


def _default_data_dir() -> Path:
    env = os.environ.get("BOARD_DATA")
    if env:
        return Path(env)
    from board.core import config
    return Path(config.DATA)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="board-watchdog")
    parser.add_argument("--shard", type=str, default="1")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--interval", type=float, default=0.25)
    parser.add_argument("--lease-ttl-ms", type=int, default=15_000)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("interval must be positive and finite")
    if args.lease_ttl_ms <= 0:
        parser.error("lease TTL must be positive")
    if not str(args.shard).replace("-", "").replace("_", "").isalnum():
        parser.error("shard must be alphanumeric")
    data_dir = args.data_dir or _default_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, lambda *_: stop.set())
    daemon = BoardWatchdog(SqliteBoardStore(data_dir / "board.db"), str(args.shard), args.lease_ttl_ms)
    if not daemon.start():
        print(f"board-watchdog: {daemon.component_id} is held by another live process", file=sys.stderr, flush=True)
        return 1
    print(f"board-watchdog: {daemon.component_id} ready (pid {daemon.pid})", flush=True)
    code = 0
    try:
        while not stop.is_set():
            try:
                if not daemon.step_once():
                    print(f"board-watchdog: lost {daemon.component_id} to another process", file=sys.stderr, flush=True)
                    code = 1
                    break
            except SqliteBoardStore.telemetry_errors as exc:
                print(f"board-watchdog: telemetry_degraded: {exc}", file=sys.stderr, flush=True)
            if args.once or stop.wait(args.interval):
                break
    finally:
        daemon.drain()
    return code


# -- board-server view (BOARD_SPLIT_DAEMONS=1) ----------------------------------------------------------------------

def split_daemons_enabled() -> bool:
    return os.environ.get("BOARD_SPLIT_DAEMONS") == "1"


def _now_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


@dataclass(frozen=True)
class RunLeaseView:
    """Per thread, the newest run row and whether its process is verifiably dead."""
    latest: dict[str, RunLease]
    dead: frozenset[str]                 # run ids whose agent process verifiably exited
    snapshots: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class RunLeaseSync:
    managed: frozenset[str]              # threads board-watchdog owns or just finished: never cut off
    active: frozenset[str]               # of those, the ones still running
    changed: bool

    def managed_running(self, state: dict[str, Any]) -> set[str]:
        threads = state.get("threads") or {}
        return {tid for tid in self.managed if (threads.get(tid) or {}).get("run") == "running"}


def read_run_lease_view(repo: Any) -> RunLeaseView | None:
    """Database and process reads, done before taking store.lock."""
    if not isinstance(repo, SqliteBoardStore):
        return None
    latest: dict[str, RunLease] = {}
    for lease in leases.list_run_leases(repo):
        if lease.thread_id and lease.thread_id not in latest:
            latest[lease.thread_id] = lease
    dead = frozenset(lease.run_id for lease in latest.values() if lease.state == "running" and lease.agent_pid
                     and inspect_process(lease.agent_pid, lease.agent_start_ns).alive is False)
    snapshots: dict[str, dict[str, Any]] = {}
    for lease in latest.values():
        if lease.state not in TERMINAL:
            continue
        snap = read_run_snapshot(repo, lease.run_id)
        if snap.get("state") != lease.state or snap.get("last_event_seq") != lease.last_event_seq:
            # the row is committed before its summary: read the summary line from the log itself
            snap = {**snap, "last_line": _final_line(Path(lease.log_path), lease.log_offset)}
        snapshots[lease.run_id] = snap
    return RunLeaseView(latest, dead, snapshots)


def active_watchdog_thread_ids(repo: Any) -> set[str]:
    view = read_run_lease_view(repo)
    if view is None:
        return set()
    return {tid for tid, lease in view.latest.items() if lease.state == "running" and lease.run_id not in view.dead}


def _tagged_message(messages: list[Any], tid: str, run_id: str) -> dict[str, Any] | None:
    return next((m for m in reversed(messages) if isinstance(m, dict) and m.get("thread") == tid
                 and m.get("watchdogRun") == run_id), None)


def _latest_message(messages: list[Any], tid: str) -> dict[str, Any] | None:
    return next((m for m in reversed(messages) if isinstance(m, dict) and m.get("thread") == tid
                 and m.get("state") != "deleted"), None)


def _summary(lease: RunLease, snap: dict[str, Any]) -> str:
    last = str(snap.get("last_line") or "").strip()
    head = f"board-watchdog run {lease.run_id} {lease.state} after {lease.last_event_seq} events."
    return f"{head}\n{last}" if last else head


def apply_run_lease_view(view: RunLeaseView | None, state: dict[str, Any], cut_off_answer: str = "") -> RunLeaseSync:
    """Make state's threads and messages say what board-watchdog's rows say. Call with store.lock held."""
    if view is None:
        return RunLeaseSync(frozenset(), frozenset(), False)
    raw_threads, raw_messages = state.get("threads"), state.get("messages")
    threads: dict[str, Any] = raw_threads if isinstance(raw_threads, dict) else {}
    messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
    managed: set[str] = set()
    active: set[str] = set()
    changed = False

    def put(target: dict[str, Any], **values: Any) -> None:
        nonlocal changed
        for key, value in values.items():
            if target.get(key) != value:
                target[key] = value
                changed = True

    def drop(target: dict[str, Any], *keys: str) -> None:
        nonlocal changed
        for key in keys:
            if key in target:
                target.pop(key)
                changed = True

    def append(tid: str, lease: RunLease, **values: Any) -> None:
        nonlocal changed
        messages.append({"id": f"wd-{lease.run_id}", "thread": tid, "from": "board",
                         "text": f"board-watchdog run {lease.run_id}", "at": _now_stamp(),
                         "watchdogRun": lease.run_id, **values})
        changed = True

    for tid, lease in view.latest.items():
        t = threads.get(tid)
        if not isinstance(t, dict):
            continue
        tagged = _tagged_message(messages, tid, lease.run_id)
        latest = None if tagged is not None else _latest_message(messages, tid)
        # a persisted finished message is immutable (board.db.FinishedMessageConflict): never touch one
        m: dict[str, Any] | None = tagged
        if m is None and latest is not None and not message_finished(latest) \
                and latest.get("state") in ("running", "intake", "queued", "stopped"):
            m = latest
        if m is not None and message_finished(m):
            m = None
        run_msg_id = f"wd-{lease.run_id}"
        known = tagged is not None or any(isinstance(x, dict) and x.get("id") == run_msg_id for x in messages)

        if lease.state == "running":
            managed.add(tid)
            if lease.run_id not in view.dead:
                active.add(tid)
            # pidStarted stays unset: board-server's checks compare it in their own clock, agentStartNs is ours
            put(t, run="running", status="working", pid=lease.agent_pid, agentStartNs=lease.agent_start_ns,
                log=lease.log_path, runId=lease.run_id, watchdogId=lease.watchdog_id)
            drop(t, "pidStarted", "cutOff")
            if m is not None:
                if cut_off_answer and m.get("answer") == cut_off_answer:
                    drop(m, "answer", "answeredAt")
                put(m, state="running", watchdogRun=lease.run_id)
            elif not known and messages is raw_messages:
                append(tid, lease, state="running")
            continue
        if lease.state not in TERMINAL:
            continue
        mine = t.get("runId") == lease.run_id or tagged is not None
        if not mine:
            continue
        managed.add(tid)
        if t.get("run") == "running":
            put(t, run="idle")
            if t.get("status") == "working":
                put(t, status="need")
            drop(t, "pid", "agentStartNs", "watchdogId")
        drop(t, "cutOff")
        final = {"completed": "answered", "failed": "failed", "cancelled": "stopped"}[lease.state]
        summary = _summary(lease, view.snapshots.get(lease.run_id, {}))
        if m is not None:
            put(m, state=final, answer=summary, answeredAt=m.get("answeredAt") or _now_stamp(),
                watchdogRun=lease.run_id, lastEventSeq=lease.last_event_seq)
            drop(m, "live")
        elif not known and t.get("runId") == lease.run_id and messages is raw_messages:
            append(tid, lease, state=final, answer=summary, answeredAt=_now_stamp(), lastEventSeq=lease.last_event_seq)
    return RunLeaseSync(frozenset(managed), frozenset(active), changed)


def sync_run_leases_into_state(repo: Any, state: dict[str, Any], cut_off_answer: str = "") -> RunLeaseSync:
    if not split_daemons_enabled():
        return RunLeaseSync(frozenset(), frozenset(), False)
    return apply_run_lease_view(read_run_lease_view(repo), state, cut_off_answer)


if __name__ == "__main__":
    raise SystemExit(main())

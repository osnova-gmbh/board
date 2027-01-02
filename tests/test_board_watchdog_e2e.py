"""board-watchdog owns detached agent runs across board-server and board-watchdog crashes.

Real processes throughout: server.py, python -I -m board.daemons.watchdog and a detached agent script that pauses
after its fifth JSONL line until a resume file appears. Nothing is mocked. board-watchdog is the one Board OS daemon:
when its run rows change, board-server wakes the AI Supervisor (board/plugins/core/orchestration/supervisor.py).
"""
from collections.abc import Callable, Iterator
import contextlib
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any, TypeVar

import pytest

from board.daemons import leases
from board.daemons.detached import inspect_process
from board.daemons.leases import RunLease
from board.daemons.outbox import enqueue_command
from board.daemons.watchdog import read_run_snapshot, split_daemons_enabled, sync_run_leases_into_state
from board.db import FinishedMessageConflict, SqliteBoardStore, message_finished

ROOT = Path(__file__).resolve().parents[1]
CUT_OFF_ANSWER = "the run ended while the board was down."     # board.store.CUT_OFF_ANSWER, without importing the store
LINES = 20
PAUSE_AFTER = 5
T = TypeVar("T")

AGENT = "\n".join([
    "import json, pathlib, sys, time",
    "resume = pathlib.Path(sys.argv[1])",
    f"for seq in range(1, {LINES} + 1):",
    "    print(json.dumps({'seq': seq, 'type': 'progress'}), flush=True)",
    f"    if seq == {PAUSE_AFTER}:",
    "        while not resume.exists():",
    "            time.sleep(0.02)",
    "",
])


def until(read: Callable[[], T], predicate: Callable[[T], bool] = bool, timeout: float = 30.0, what: str = "") -> T:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = read()
            if predicate(last):
                return last
        except (OSError, http.client.HTTPException, sqlite3.OperationalError):
            pass
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what or read}: last {last!r}")


def held(value: T | None) -> T:
    assert value is not None
    return value


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def group_flags() -> int:
    return getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if sys.platform == "win32" else 0


class Stand:
    """One isolated BOARD_DATA with the processes started on it; everything is stopped at the end."""

    def __init__(self, data: Path):
        self.data = data
        self.db = SqliteBoardStore(data / "board.db")
        self.procs: list[subprocess.Popen[bytes]] = []
        self.agents: list[tuple[int, int]] = []
        self.resume = data / "resume"
        self.agent_script = data / "agent.py"
        self.agent_script.write_text(AGENT, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_") and k != "NOTIFY_SOCKET"}
        self.env["BOARD_DATA"] = str(data)

    def _start(self, args: list[str], log: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
        out = (self.data / log).open("ab")
        try:
            proc = subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                    creationflags=group_flags())
        finally:
            out.close()
        self.procs.append(proc)
        return proc

    def watchdog(self, shard: str, ttl_ms: int) -> subprocess.Popen[bytes]:
        return self._start([sys.executable, "-I", "-m", "board.daemons.watchdog", "--shard", shard,
                            "--interval", "0.1", "--lease-ttl-ms", str(ttl_ms), "--data-dir", str(self.data)],
                           f"watchdog-{shard}.log", self.env)

    def dispatch(self, run_id: str = "run-1", thread_id: str = "T1") -> None:
        payload = {"run_id": run_id, "thread_id": thread_id, "cwd": str(self.data),
                   "args": [sys.executable, "-I", "-u", str(self.agent_script), str(self.resume)],
                   "log_path": str(self.data / "runs" / f"{run_id}.jsonl"), "prefer_systemd_scope": False}
        enqueue_command(self.db, "dispatch_run", "watchdog", payload, thread_id=thread_id, run_id=run_id,
                        dedupe_key=f"dispatch:{run_id}")

    def lease(self, run_id: str = "run-1") -> RunLease | None:
        return leases.get_run_lease(self.db, run_id)

    def wait_paused(self, run_id: str = "run-1", owner: str = "watchdog-1") -> RunLease:
        lease = until(lambda: self.lease(run_id), lambda got: bool(
            got and got.state == "running" and got.last_event_seq == PAUSE_AFTER and got.watchdog_id == owner
            and got.agent_pid and inspect_process(got.agent_pid, got.agent_start_ns).alive is True),
            what="the agent paused after its fifth line under " + owner)
        assert lease is not None and lease.agent_pid is not None
        self.agents.append((lease.agent_pid, lease.agent_start_ns or 0))
        return lease

    def wait_completed(self, run_id: str = "run-1") -> RunLease:
        return held(until(lambda: self.lease(run_id), lambda got: bool(got and got.state != "running"),
                          what="the run to finish"))

    def assert_exact_lines(self, lease: RunLease) -> None:
        lines = Path(lease.log_path).read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["seq"] for line in lines] == list(range(1, LINES + 1))
        assert lease.last_event_seq == LINES and lease.log_offset == Path(lease.log_path).stat().st_size

    def stop_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=15)
        self.resume.touch()                    # a paused agent left over finishes on its own
        for pid, start in self.agents:
            deadline = time.monotonic() + 10
            while inspect_process(pid, start).alive is True and time.monotonic() < deadline:
                time.sleep(0.05)
            if inspect_process(pid, start).alive is True:
                from board.daemons.detached import terminate_detached
                terminate_detached(pid, start, grace_s=1)


@pytest.fixture
def stand(tmp_path: Path) -> Iterator[Stand]:
    s = Stand(tmp_path)
    try:
        yield s
    finally:
        s.stop_all()


def alive(lease: RunLease) -> bool | None:
    return inspect_process(held(lease.agent_pid), lease.agent_start_ns).alive


def graceful_stop(proc: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)   # type: ignore[attr-defined,unused-ignore]
    else:
        proc.send_signal(signal.SIGTERM)


class BoardServer:
    def __init__(self, stand: Stand, port: int):
        self.stand = stand
        self.port = port
        self.cookie = ""
        env = dict(stand.env)
        from provider_environment import isolate_provider_discovery
        isolate_provider_discovery(env, stand.data)
        env.update(BOARD_SETTINGS=str(stand.data / "settings.json"), BOARD_AUTHORITY=str(stand.data / "authority.md"),
                   BOARD_PORT=str(port), BOARD_POLICY="strict", BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0",
                   BOARD_CLEANUP="0", BOARD_HOUSEKEEPING="0", BOARD_SPLIT_DAEMONS="1")
        self.env = env

    def start(self) -> subprocess.Popen[bytes]:
        proc = self.stand._start([sys.executable, "-B", "-I", str(ROOT / "server.py")], "server.log", self.env)
        self.proc = proc
        self.cookie = ""

        def login() -> str:
            if proc.poll() is not None:
                raise AssertionError("board-server exited:\n" + (self.stand.data / "server.log").read_text(errors="replace"))
            status, headers, _ = self.request("/login")
            assert status == 303, status
            return headers["Set-Cookie"].split(";", 1)[0]
        self.cookie = until(login, timeout=60, what="board-server to answer /login")
        return proc

    def request(self, path: str) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers={"Cookie": self.cookie} if self.cookie else {})
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def state(self) -> dict[str, Any]:
        status, _, body = self.request("/api/state")
        assert status == 200, status
        return dict(json.loads(body))


def _thread(page: dict[str, Any], tid: str) -> dict[str, Any]:
    threads = page["threads"]
    if isinstance(threads, dict):
        return dict(threads[tid])
    return dict(next(t for t in threads if t.get("id") == tid))


def _messages(page: dict[str, Any], tid: str) -> list[dict[str, Any]]:
    found = [m for m in page.get("messages") or [] if isinstance(m, dict) and m.get("thread") == tid]
    t = _thread(page, tid)
    found += [m for m in t.get("messages") or [] if isinstance(m, dict)]
    return found


def seed_board(stand: Stand) -> None:
    (stand.data / "settings.json").write_text(json.dumps({"ci_watch": False, "agents": "claude"}), encoding="utf-8")
    hold = {"by": "user", "why": "split-daemon test"}
    seed = {"threads": {"ORCH": {"id": "ORCH", "title": "ORCH", "driver": "board", "cwd": str(stand.data),
                                 "status": "need", "run": "idle", "hold": hold},
                        "T1": {"id": "T1", "title": "detached run", "driver": "board", "cwd": str(stand.data),
                               "status": "working", "run": "running", "hold": hold}},
            "messages": [{"id": "M1", "thread": "T1", "from": "user", "text": "run the detached agent",
                          "state": "running", "at": "2026-12-31T19:00:00"}],
            "permissions": []}
    (stand.data / "state.json").write_text(json.dumps(seed), encoding="utf-8")


def test_board_server_hard_restart_never_kills_or_cuts_off_running_agent(stand: Stand) -> None:
    seed_board(stand)
    watchdog = stand.watchdog("1", 3000)
    stand.dispatch()
    paused = stand.wait_paused()
    server = BoardServer(stand, free_port())
    first = server.start()
    page = until(server.state, lambda p: _thread(p, "T1").get("run") == "running", what="T1 running on server #1")
    assert not _thread(page, "T1").get("cutOff")

    first.kill()                                   # SIGKILL / TerminateProcess mid-run
    first.wait(timeout=15)
    assert alive(paused) is True, "the detached agent died with board-server"
    assert watchdog.poll() is None
    component = held(leases.get_component_lease(stand.db, "watchdog-1"))
    assert component.lease_until > time.time_ns() // 1_000_000

    server.start()
    assert held(stand.lease()).state == "running" and alive(paused) is True
    page = server.state()
    t1 = _thread(page, "T1")
    assert t1.get("run") == "running" and not t1.get("cutOff"), t1
    assert all(m.get("answer") != CUT_OFF_ANSWER for m in _messages(page, "T1"))

    stand.resume.touch()
    done = stand.wait_completed()
    assert done.state == "completed"
    stand.assert_exact_lines(done)
    snap = until(lambda: read_run_snapshot(stand.db, "run-1"), lambda got: got.get("state") == "completed",
                 what="the completion summary")
    assert snap["last_event_seq"] == LINES and json.loads(snap["last_line"])["seq"] == LINES
    page = until(server.state, lambda p: _thread(p, "T1").get("run") == "idle", what="T1 idle on server #2")
    t1 = _thread(page, "T1")
    assert not t1.get("cutOff"), t1
    msgs = _messages(page, "T1")
    assert all(m.get("answer") != CUT_OFF_ANSWER for m in msgs)
    m1 = next(m for m in msgs if m.get("id") == "M1")
    assert m1["state"] == "answered" and f"after {LINES} events" in m1["answer"], m1
    assert watchdog.poll() is None


def test_board_watchdog_sigkill_takeover_without_killing_agent_or_duplicating_lines(stand: Stand) -> None:
    first = stand.watchdog("1", 1200)
    stand.dispatch()
    paused = stand.wait_paused()
    epoch_before = paused.watchdog_epoch
    assert epoch_before >= 1

    first.kill()
    first.wait(timeout=15)
    assert alive(paused) is True, "the detached agent died with board-watchdog@1"

    stand.watchdog("2", 1200)
    taken = held(until(stand.lease, lambda got: bool(got and got.watchdog_id == "watchdog-2"),
                       what="board-watchdog@2 to claim the expired run"))
    assert taken.watchdog_epoch > epoch_before and taken.state == "running"
    assert taken.last_event_seq == PAUSE_AFTER and alive(taken) is True

    stand.resume.touch()
    done = stand.wait_completed()
    assert done.state == "completed"
    stand.assert_exact_lines(done)


def test_board_watchdog_graceful_drain_releases_lease_without_killing_agent(stand: Stand) -> None:
    first = stand.watchdog("1", 60_000)            # a long TTL: only the voluntary release lets @2 in quickly
    stand.dispatch()
    paused = stand.wait_paused()

    graceful_stop(first)
    assert first.wait(timeout=15) == 0
    released = held(stand.lease())
    assert (released.state, released.watchdog_lease_ms, released.watchdog_id) == ("running", 0, "")
    assert released.last_event_seq == PAUSE_AFTER and released.log_offset == paused.log_offset
    assert alive(paused) is True, "draining board-watchdog@1 killed the agent"
    assert leases.get_component_lease(stand.db, "watchdog-1") is None

    stand.watchdog("2", 60_000)
    held(until(stand.lease, lambda got: bool(got and got.watchdog_id == "watchdog-2"), timeout=10,
               what="board-watchdog@2 to take the released run"))
    stand.resume.touch()
    done = stand.wait_completed()
    assert done.state == "completed"
    stand.assert_exact_lines(done)


WAKE_CHECK = """
import json, pathlib, sys, time
from board import app, store
from board.plugins.core.orchestration import supervisor
from board.daemons import leases
assert store.state["threads"]["T1"]["run"] == "running"      # at start the board saw board-watchdog's live run
pathlib.Path(sys.argv[1]).touch()                             # the agent goes on and finishes under board-watchdog
def run_state():
    got = leases.get_run_lease(store.board_store(), "run-1")
    return got.state if got else "running"
deadline = time.monotonic() + 30
while run_state() == "running":
    assert time.monotonic() < deadline, "the run never finished"
    time.sleep(0.05)
supervisor.periodic_tick()                                    # the Supervisor just looked: the next round would wait
idle = supervisor.periodic_tick()
changed = app.sync_watchdog_runs()                            # board-watchdog's finished run reaches the board
woken = supervisor.periodic_tick()
print(json.dumps({"idle": idle, "changed": changed, "woken": woken is not None,
                  "run": store.state["threads"]["T1"]["run"]}))
"""


def test_board_watchdog_finished_run_wakes_the_supervisor(stand: Stand) -> None:
    seed_board(stand)
    stand.watchdog("1", 3000)
    stand.dispatch()
    stand.wait_paused()
    env = dict(stand.env)
    from provider_environment import isolate_provider_discovery
    isolate_provider_discovery(env, stand.data)
    env.update(BOARD_SETTINGS=str(stand.data / "settings.json"), BOARD_AUTHORITY=str(stand.data / "authority.md"),
               BOARD_POLICY="strict", BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_HOUSEKEEPING="0", BOARD_SPLIT_DAEMONS="1")
    out = subprocess.run([sys.executable, "-B", "-I", "-c", WAKE_CHECK, str(stand.resume)], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-3000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {"idle": None, "changed": True, "woken": True, "run": "idle"}, got
    stand.assert_exact_lines(stand.wait_completed())


def test_single_process_default_mode_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOARD_SPLIT_DAEMONS", raising=False)
    monkeypatch.setenv("BOARD_DATA", str(tmp_path))
    assert split_daemons_enabled() is False
    monkeypatch.setenv("BOARD_SPLIT_DAEMONS", "0")
    assert split_daemons_enabled() is False

    db = SqliteBoardStore(tmp_path / "board.db")
    leases.upsert_run_lease(db, "run-x", "T1", "local", str(tmp_path / "x.log"), agent_pid=os.getpid(),
                            agent_start_ns=1)
    state: dict[str, Any] = {"threads": {"T1": {"run": "running", "status": "working", "cwd": str(tmp_path),
                                                "driver": "board", "pid": 0x7FFFFFF0, "pidStarted": 1}},
                             "messages": [{"id": "M1", "thread": "T1", "state": "running"}]}
    before = json.loads(json.dumps(state))
    sync = sync_run_leases_into_state(db, state, CUT_OFF_ANSWER)
    assert not sync.managed and not sync.changed and state == before

    from board import app
    app.reconcile_startup_state(state, set())     # the dead run is cut off exactly as before the split daemons
    t1, m1 = state["threads"]["T1"], state["messages"][0]
    assert (t1["run"], t1["status"], t1["cutOff"]) == ("idle", "need", "M1")
    assert (m1["state"], m1["answer"]) == ("stopped", CUT_OFF_ANSWER)


def test_board_watchdog_cancel_steer_and_failed_final_event(tmp_path: Path) -> None:
    from board.daemons.outbox import get_command
    from board.daemons.watchdog import BoardWatchdog
    stand = Stand(tmp_path)
    daemon = BoardWatchdog(stand.db, "7", lease_ttl_ms=5000, retry_delay_ms=60_000)
    assert daemon.start()
    try:
        stand.dispatch("run-c", "TC")
        lease = until(lambda: (daemon.step_once(), stand.lease("run-c"))[1],
                      lambda got: bool(got and got.last_event_seq == PAUSE_AFTER), what="run-c paused")
        steer = tmp_path / "steer"
        steer.mkdir()
        ok, _ = enqueue_command(stand.db, "steer_run", "watchdog",
                                {"run_id": "run-c", "message": "look here", "message_id": "m-1", "steer_dir": str(steer)})
        missing, _ = enqueue_command(stand.db, "steer_run", "watchdog", {"run_id": "run-c", "message": "nowhere"})
        daemon.step_once()
        assert json.loads((steer / "m-1.json").read_text(encoding="utf-8")) == {"id": "m-1", "text": "look here"}
        assert held(get_command(stand.db, ok)).status == "done"
        refused = held(get_command(stand.db, missing))
        assert refused.status == "pending" and "no steer directory" in refused.last_error

        cancel, _ = enqueue_command(stand.db, "cancel_run", "watchdog", {"run_id": "run-c", "grace_s": 1})
        daemon.step_once()
        assert held(get_command(stand.db, cancel)).status == "done"
        assert held(stand.lease("run-c")).state == "cancelled" and alive(held(lease)) is False

        failing = tmp_path / "fail.py"
        failing.write_text('import sys\nprint(\'{"seq": 1}\')\nsys.stdout.write(\'{"type": "error"}\')\n',
                           encoding="utf-8")
        enqueue_command(stand.db, "dispatch_run", "watchdog",
                        {"run_id": "run-f", "thread_id": "TF", "cwd": str(tmp_path), "prefer_systemd_scope": False,
                         "args": [sys.executable, "-I", str(failing)], "log_path": str(tmp_path / "fail.jsonl")})
        failed = held(until(lambda: (daemon.step_once(), stand.lease("run-f"))[1],
                            lambda got: bool(got and got.state != "running"), what="run-f to end"))
        assert (failed.state, failed.last_event_seq) == ("failed", 2)    # the unterminated last record counts
        assert failed.log_offset == (tmp_path / "fail.jsonl").stat().st_size
    finally:
        daemon.drain()
        stand.stop_all()


def test_board_watchdog_sync_never_mutates_persisted_finished_message(stand: Stand) -> None:
    seed_board(stand)
    m1 = {"id": "M1", "thread": "T1", "from": "user", "text": "run the detached agent", "state": "stopped",
          "at": "2026-12-31T19:00:00", "answeredAt": "2026-12-31T19:00:01", "answer": CUT_OFF_ANSWER}
    seed = json.loads((stand.data / "state.json").read_text(encoding="utf-8"))
    seed["messages"] = [m1]
    seed["threads"]["T1"].update(run="idle", status="need", cutOff="M1")
    stand.db.write_state(seed)
    (stand.data / "state.json").unlink()
    assert message_finished(m1)

    stand.watchdog("1", 3000)
    stand.dispatch()
    paused = stand.wait_paused()
    server = BoardServer(stand, free_port())
    first = server.start()
    page = until(server.state, lambda p: _thread(p, "T1").get("run") == "running", what="T1 running on server #1")
    assert not _thread(page, "T1").get("cutOff")

    def persisted() -> dict[str, dict[str, Any]]:
        state = held(stand.db.read_state())
        return {m["id"]: m for m in state["messages"] if isinstance(m, dict)}

    def assert_unchanged(got: dict[str, Any]) -> None:       # board.db adds bookkeeping keys such as principal
        assert {k: got.get(k) for k in m1} == m1

    def no_conflict() -> None:
        assert "FinishedMessageConflict" not in (stand.data / "server.log").read_text(errors="replace")

    until(persisted, lambda got: got.get("wd-run-1", {}).get("state") == "running", what="wd-run-1 running")
    assert_unchanged(persisted()["M1"])
    no_conflict()

    first.kill()
    first.wait(timeout=15)
    assert alive(paused) is True
    server.start()
    page = server.state()
    t1 = _thread(page, "T1")
    assert t1.get("run") == "running" and not t1.get("cutOff"), t1
    no_conflict()

    stand.resume.touch()
    done = stand.wait_completed()
    assert done.state == "completed"
    stand.assert_exact_lines(done)
    page = until(server.state, lambda p: _thread(p, "T1").get("run") == "idle", what="T1 idle")
    assert "cutOff" not in _thread(page, "T1")
    final = until(persisted, lambda got: got.get("wd-run-1", {}).get("state") == "answered", what="wd-run-1 answered")
    assert f"after {LINES} events" in final["wd-run-1"]["answer"]
    assert_unchanged(final["M1"])
    no_conflict()


def test_board_watchdog_dispatch_after_answered_message_writes_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARD_DATA", str(tmp_path))
    monkeypatch.setenv("BOARD_SPLIT_DAEMONS", "1")
    db = SqliteBoardStore(tmp_path / "board.db")
    done = {"id": "M0", "thread": "T1", "from": "user", "text": "earlier", "state": "answered",
            "at": "2026-12-31T18:00:00", "answeredAt": "2026-12-31T18:00:05", "answer": "done"}
    state: dict[str, Any] = {"threads": {"T1": {"id": "T1", "run": "idle", "status": "need", "cwd": str(tmp_path),
                                                "driver": "board"}},
                             "messages": [dict(done)], "permissions": []}
    db.write_state(state)
    leases.upsert_run_lease(db, "run-9", "T1", "local", str(tmp_path / "x.log"), agent_pid=os.getpid(), agent_start_ns=1)
    previous = json.loads(json.dumps(state))
    sync = sync_run_leases_into_state(db, state, CUT_OFF_ANSWER)
    assert sync.changed and state["threads"]["T1"]["run"] == "running"
    assert state["messages"][0] == done
    assert [m["id"] for m in state["messages"]] == ["M0", "wd-run-9"] and state["messages"][1]["state"] == "running"
    try:
        db.write_state(state)
        db.write_changes(state, previous, "test")
    except FinishedMessageConflict as exc:                # pragma: no cover - the regression itself
        pytest.fail(str(exc))

"""Exercise detached launches across an actual launcher death."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from board.daemons.detached import inspect_process, spawn_detached, tail_log_chunk, terminate_detached

ROOT = Path(__file__).resolve().parents[1]
PROCESS = pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="requires OS start time")


def wait_for_lines(path, offset, count):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        lines, end = tail_log_chunk(path, offset)
        if len(lines) >= count:
            return lines, end
        time.sleep(0.025)
    pytest.fail(f"Missing records at {offset}: {path.read_bytes() if path.exists() else None}")


@PROCESS
def test_survive_launcher_kill_and_resume(tmp_path):
    log = tmp_path / "nested" / "agent.jsonl"
    # Pause mid-stream until the test has killed the helper and checked identity.
    agent = """
import json, os, sys, time
from pathlib import Path
assert 'NOTIFY_SOCKET' not in os.environ
assert sys.stdin.buffer.read().decode() == 'prompt π'
for i in range(1, 21):
    print(json.dumps({'heartbeat': i}), flush=True)
    if i == 5:
        deadline = time.monotonic() + 30
        while not Path('resume').exists():
            if time.monotonic() > deadline:
                sys.exit(1)
            time.sleep(.025)
"""
    helper = """
import sys, time
from board.daemons.detached import spawn_detached
info = spawn_detached([sys.executable, '-c', sys.argv[1]], cwd=sys.argv[2], log_path=sys.argv[3],
                      prompt='prompt π', prefer_systemd_scope=False)
print(info.pid, info.start_ns, flush=True)
time.sleep(60)
"""
    env = dict(os.environ, BOARD_DATA=str(tmp_path / "data"), NOTIFY_SOCKET="unused")
    with subprocess.Popen(
        [sys.executable, "-c", helper, agent, str(tmp_path), str(log)], cwd=ROOT, env=env, stdout=subprocess.PIPE,
    ) as parent:
        pid = None
        try:
            assert parent.stdout is not None
            pid, start = map(int, parent.stdout.readline().split())
            first, saved = wait_for_lines(log, 0, 5)
            parent.kill()
            parent.wait(timeout=5)
            state = inspect_process(pid, start)
            assert state.alive is True
            if sys.platform == "linux":
                assert state.cpu_ticks is not None
            (tmp_path / "resume").touch()
            rest, end = wait_for_lines(log, saved, 15)
            assert [json.loads(line)["heartbeat"] for line in first + rest] == list(range(1, 21))
            assert end == log.stat().st_size
            assert tail_log_chunk(log, end) == ([], end)
        finally:
            if parent.poll() is None:
                parent.kill()
            if pid is not None and inspect_process(pid, start).alive is True:
                terminate_detached(pid, start)


@PROCESS
def test_identity_and_explicit_cancel(tmp_path):
    info = spawn_detached(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path, log_path=tmp_path / "log", prefer_systemd_scope=False,
    )
    pid, start = info.pid, info.start_ns
    try:
        assert inspect_process(pid, start + 1).alive is False
        assert terminate_detached(pid, start + 1) is False
        assert inspect_process(pid, start).alive is True
        assert terminate_detached(pid, start)
        deadline = time.monotonic() + 5
        while inspect_process(pid, start).alive is not False and time.monotonic() < deadline:
            time.sleep(0.025)
        assert inspect_process(pid, start).alive is False
    finally:
        if inspect_process(pid, start).alive is True:
            terminate_detached(pid, start)


@pytest.mark.parametrize("name", ["agent.CmD", "agent.bat"])
def test_batch_refused(tmp_path, name):
    with pytest.raises(ValueError):
        spawn_detached([name], cwd=tmp_path, log_path=tmp_path / "log")


def test_partial_record_and_byte_budget(tmp_path):
    path = tmp_path / "log"
    prefix = "π\r\n".encode()
    path.write_bytes(prefix + b"par")
    assert tail_log_chunk(path, 0, max_bytes=1) == ([], 0)
    assert tail_log_chunk(path, 0) == (["π"], len(prefix))
    assert tail_log_chunk(path, len(prefix)) == ([], len(prefix))
    with path.open("ab") as stream:
        stream.write(b"tial\n")
    assert tail_log_chunk(path, len(prefix)) == (["partial"], path.stat().st_size)


def test_daemon_templates():
    units = ROOT / "deploy/linux/daemons"
    assert sorted(p.name for p in units.iterdir()) == ["board-watchdog@.service", "board.target"]   # one OS daemon
    target, watchdog = [(units / name).read_text(encoding="utf-8") for name in ("board.target", "board-watchdog@.service")]
    assert "board-supervisor" not in target
    assert all(f"board-watchdog@{n}.service" in target for n in (1, 2))
    assert "KillMode=process" in watchdog.splitlines()
    assert "board.daemons.watchdog --shard %i" in watchdog
    assert "board-" + "watcher" not in target + watchdog
    assert not (ROOT / "board" / "daemons" / "supervisor.py").exists()

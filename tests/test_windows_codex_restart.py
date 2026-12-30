"""Zero-mock tests for Windows restart handoff, environment isolation, and Codex sandbox diagnostics."""
import http.client
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

STRIPPED_ENV_KEYS = (
    "CODEX_WINDOWS_REGISTERED_CORE",
    "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY",
    "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
    "CODEX_WORK_DESKTOP",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "BOARD_SESSION",
    "BOARD_SESSION_FILE",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _restart_port() -> int:
    """A free port outside the system's dynamic range (Windows 49152-65535, Linux 32768-60999), from which every other
    test's bind(0) port comes. A restarted board binds its port again some seconds after the old one let it go; in that
    gap another worker's bind(0) got the same port, and its board answered this test's state requests (22 Dec: under
    the full suite on Windows, "Surviving run did not finish" with no m1 in the state, three times out of four)."""
    import random
    for port in random.sample(range(20000, 32000), 200):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port between 20000 and 32000")


def _find_linux_board_pids(data: pathlib.Path) -> list[int]:
    if not sys.platform.startswith("linux"):
        return []
    needle = f"BOARD_DATA={data}".encode()
    me = os.getpid()
    found: list[int] = []
    for entry in pathlib.Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            raw = (entry / "environ").read_bytes()
        except OSError:
            continue
        if needle in raw.split(b"\x00"):
            found.append(pid)
    return found


def _read_linux_environ(pid: int) -> dict[str, str]:
    raw = pathlib.Path(f"/proc/{pid}/environ").read_bytes()
    env: dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return env


def _windows_listener_pids(port: int) -> list[str]:
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue).OwningProcess"],
            capture_output=True, text=True, timeout=30,   # a loaded runner starts PowerShell slowly
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({line.strip() for line in res.stdout.splitlines() if line.strip().isdigit() and int(line) > 0})


def _cleanup_board_server(port: int, data: pathlib.Path) -> None:
    if os.name == "nt":
        # Kill every listener's process tree, then look again until the port is free: a replacement board started by
        # a restart can come up after the first pass, and a leaked one keeps the temp folder locked.
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            pids = _windows_listener_pids(port)
            if not pids:
                return
            for pid in pids:
                try:
                    subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True, timeout=15)
                except (OSError, subprocess.SubprocessError):
                    pass
            time.sleep(0.25)
        return
    pids = _find_linux_board_pids(data)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 5.0
    while pids and time.time() < deadline:
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except OSError:
                pass
        pids = alive
        if pids:
            time.sleep(0.1)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _wait_port_open(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return
        except OSError:
            time.sleep(0.2)
    pytest.fail(f"Board did not listen on 127.0.0.1:{port} within {timeout}s")


def test_clean_env_and_agent_env_strip_codex_desktop_sandbox_markers(tmp_path: pathlib.Path) -> None:
    codex_home = str(tmp_path / "codex-home")
    script = f"""
import json, os, sys
sys.path.insert(0, {str(ROOT)!r})
from board import config, runs
from board.runners import codex_runner

startup_env = dict(os.environ)
dirty = {{
    "PATH": os.environ.get("PATH", ""),
    "CODEX_HOME": {codex_home!r},
    "CODEX_API_KEY": "keep-key",
    "CODEX_WINDOWS_REGISTERED_CORE": "1",
    "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY": "OpenAI.Codex_2p2nqsd0c76g0",
    "CODEX_SANDBOX": "seatbelt",
    "CODEX_SANDBOX_NETWORK_DISABLED": "1",
    "CODEX_THREAD_ID": "t-123",
    "CODEX_SESSION_ID": "s-123",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "codex_desktop",
    "CODEX_WORK_DESKTOP": "1",
    "CLAUDE_CODE_CHILD_SESSION": "1",
    "CLAUDECODE": "1",
    "CLAUDE_CODE_ENTRYPOINT": "cli",
    "BOARD_SESSION": "secret-session",
    "BOARD_SESSION_FILE": "/tmp/sess",
}}
cleaned = config.clean_env(dirty, strip_session=True)
os.environ.update(dirty)
agent = runs.agent_env(EXTRA_FLAG="yes")
runner = codex_runner._clean_env(dirty)
print(json.dumps({{"startup": startup_env, "cleaned": cleaned, "agent": agent, "runner": runner}}))
"""
    env = dict(
        os.environ,
        BOARD_DATA=str(tmp_path / "data"),
        CODEX_HOME=codex_home,
        CODEX_API_KEY="keep-key",
        CODEX_WINDOWS_REGISTERED_CORE="1",
        CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY="OpenAI.Codex_2p2nqsd0c76g0",
        CODEX_SANDBOX="seatbelt",
        CODEX_WORK_DESKTOP="1",
    )
    proc = subprocess.run([sys.executable, "-I", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout)

    # Importing board.config strips inherited CODEX_* desktop/sandbox markers at Board startup.
    for key in (
        "CODEX_WINDOWS_REGISTERED_CORE",
        "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY",
        "CODEX_SANDBOX",
        "CODEX_WORK_DESKTOP",
    ):
        assert key not in out["startup"], key
    assert out["startup"].get("CODEX_API_KEY") == "keep-key"
    assert out["startup"].get("CODEX_HOME") == codex_home

    for label in ("cleaned", "agent", "runner"):
        got = out[label]
        for stripped in STRIPPED_ENV_KEYS:
            assert stripped not in got, (label, stripped)
        assert got.get("CODEX_API_KEY") == "keep-key"
        assert got.get("CODEX_HOME") == codex_home
    assert out["agent"]["EXTRA_FLAG"] == "yes"


def test_codex_runner_strips_registered_core_and_preserves_sandbox_failure_item(tmp_path: pathlib.Path) -> None:
    folder = tmp_path / "codex-run"
    folder.mkdir()
    seen_env_log = folder / "seen_envs.jsonl"
    alive = folder / "alive"
    alive.write_text("ok", encoding="utf-8")

    # Stand-in app-server executed directly by codex_runner.py (`<sys.executable> app-server ...`).
    (folder / "app-server").write_text(f"""
import json, os, pathlib, sys
with pathlib.Path({str(seen_env_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": sys.argv[1:],
        "registered_core": os.environ.get("CODEX_WINDOWS_REGISTERED_CORE"),
        "pkg_family": os.environ.get("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY"),
        "codex_sandbox": os.environ.get("CODEX_SANDBOX"),
        "board_session": os.environ.get("BOARD_SESSION"),
        "codex_api_key": os.environ.get("CODEX_API_KEY"),
    }}) + "\\n")
for raw in sys.stdin:
    msg = json.loads(raw)
    rid, m = msg.get("id"), msg.get("method")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{}}}}), flush=True)
    elif m == "hooks/list":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"data": [{{"hooks": [{{
            "source": "sessionFlags", "eventName": "preToolUse",
            "key": "k0", "currentHash": "sha256:abc",
        }}]}}]}}}}), flush=True)
        break
    elif m == "thread/start":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"thread": {{"id": "sid-1"}}}}}}), flush=True)
    elif m == "turn/start":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"turn": {{"id": "turn-1"}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"turn": {{"id": "turn-1"}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{
            "item": {{
                "type": "commandExecution",
                "id": "cmd-1",
                "command": "pwsh -Command echo hi",
                "status": "failed",
                "exitCode": -1,
                "aggregatedOutput": "Failed to create unified exec process: app runtime provisioning service is unavailable; refusing helper fallback",
            }}
        }}}}), flush=True)
        break
""", encoding="utf-8")

    cfg = {
        "codex": sys.executable,
        "cwd": str(folder),
        "sid": "",
        "model": "",
        "effort": "high",
        "tier": "ultrafast",
        "dirs": [],
        "text": "run command",
        "steer_dir": str(folder / "steer"),
        "stop_file": str(folder / "stop"),
        "gate": ["-c", "features.hooks=true", "-c", 'hooks.PreToolUse=[{hooks=[{type="command",command="x"}]}]'],
        "alive": str(alive),
        "alive_wait": 2,
    }
    cfg_path = folder / "run.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    env = dict(
        os.environ,
        CODEX_API_KEY="keep-key",
        CODEX_WINDOWS_REGISTERED_CORE="1",
        CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY="OpenAI.Codex_2p2nqsd0c76g0",
        CODEX_SANDBOX="seatbelt",
        BOARD_SESSION="secret-session",
    )
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "board" / "runners" / "codex_runner.py"), str(cfg_path)],
        cwd=folder, env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr

    # Both the hook-trust probe app-server and the main app-server must receive a cleaned env.
    seen_records = [json.loads(line) for line in seen_env_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(seen_records) == 2, seen_records
    for rec in seen_records:
        assert rec["registered_core"] is None, rec
        assert rec["pkg_family"] is None, rec
        assert rec["codex_sandbox"] is None, rec
        assert rec["board_session"] is None, rec
        assert rec["codex_api_key"] == "keep-key", rec

    events = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    cmd_idx = next(
        (i for i, ev in enumerate(events)
         if ev.get("type") == "item.completed" and (ev.get("item") or {}).get("type") == "command_execution"),
        None,
    )
    turn_idx = next((i for i, ev in enumerate(events) if ev.get("type") == "turn.completed"), None)
    assert cmd_idx is not None and turn_idx is not None and cmd_idx < turn_idx, events
    assert events[turn_idx].get("status") == "failed", events[turn_idx]

    # Feed the real runner log into board.runs.read_run and verify SANDBOX_HELP classification.
    log_path = folder / "T1-r1.jsonl"
    log_path.write_text(done.stdout, encoding="utf-8")
    verify_script = f"""
import os, pathlib, sys
sys.path.insert(0, {str(ROOT)!r})
os.environ["BOARD_DATA"] = {str(tmp_path / "board-data")!r}
from board import runs, store

t = {{"id": "T1", "engine": "codex", "cwd": {str(folder)!r}, "run": "running", "driver": "board",
      "autoContinue": {{"due": "2026-12-16T00:00:00Z", "msg": "m1", "n": 1}}}}
msg = {{"id": "m1", "thread": "T1", "state": "running", "text": "run command"}}
store.state.update(threads={{"T1": t}}, messages=[msg], permissions=[])
runs.read_run("T1", msg, 999999, pathlib.Path({str(log_path)!r}))
assert msg["state"] == "failed", msg
assert msg["answer"] == runs.SANDBOX_HELP, msg
assert "autoContinue" not in t, t
assert runs.sandbox_failure({{"type": "turn.failed", "error": "registered Core launch requires an installed app"}})
"""
    verify = subprocess.run([sys.executable, "-I", "-c", verify_script], cwd=ROOT, capture_output=True, text=True)
    assert verify.returncode == 0, verify.stdout + verify.stderr


def test_steer_runner_strips_registered_core_env(tmp_path: pathlib.Path) -> None:
    folder = tmp_path / "steer-run"
    folder.mkdir()
    seen_env = folder / "seen_env.json"
    fake_claude = folder / "fake_claude.py"
    fake_claude.write_text(f"""
import json, os, pathlib, sys
pathlib.Path({str(seen_env)!r}).write_text(json.dumps({{
    "registered_core": os.environ.get("CODEX_WINDOWS_REGISTERED_CORE"),
    "pkg_family": os.environ.get("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY"),
    "codex_sandbox": os.environ.get("CODEX_SANDBOX"),
    "board_session": os.environ.get("BOARD_SESSION"),
    "board_session_file": os.environ.get("BOARD_SESSION_FILE"),
    "codex_api_key": os.environ.get("CODEX_API_KEY"),
}}), encoding="utf-8")
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("type") == "user":
        print(json.dumps({{
            "type": "result",
            "is_error": False,
            "user_message_uuids": [msg["uuid"]],
            "result": "ok",
        }}), flush=True)
        break
""", encoding="utf-8")

    cfg = {
        "engine": "claude",
        "argv": [sys.executable, "-I", str(fake_claude)],
        "cwd": str(folder),
        "text": "hello",
        "steer_dir": str(folder / "steer"),
        "stop_file": str(folder / "stop"),
    }
    cfg_path = folder / "steer.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    env = dict(
        os.environ,
        CODEX_API_KEY="keep-key",
        CODEX_WINDOWS_REGISTERED_CORE="1",
        CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY="OpenAI.Codex_2p2nqsd0c76g0",
        CODEX_SANDBOX="seatbelt",
        BOARD_SESSION="secret-session",
        BOARD_SESSION_FILE="/tmp/sess",
    )
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "board" / "runners" / "steer_runner.py"), str(cfg_path)],
        cwd=folder, env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    rec = json.loads(seen_env.read_text(encoding="utf-8"))
    assert rec["registered_core"] is None, rec
    assert rec["pkg_family"] is None, rec
    assert rec["codex_sandbox"] is None, rec
    assert rec["board_session"] is None, rec
    assert rec["board_session_file"] is None, rec
    assert rec["codex_api_key"] == "keep-key", rec


def test_restart_proceeds_when_quiet_wait_times_out(tmp_path: pathlib.Path) -> None:
    data = tmp_path / "data"
    settings = tmp_path / "board-settings.json"
    data.mkdir()
    settings.write_text(json.dumps({"default_where": "local", "orch_where": "local"}), encoding="utf-8")
    port = _free_port()

    script = f"""
import sys, threading
sys.path.insert(0, {str(ROOT)!r})
from board import app, config, quiet, runs, store

srv, lock = app.claim(config.PORT, config.DATA, 1)
app._active_claim[:] = [(srv, lock)]
store.start_writer()

entered = threading.Event()
release = threading.Event()
def slow_start():
    with quiet.doing("start", "T_SLOW"):
        entered.set()
        release.wait(10)

threading.Thread(target=slow_start, daemon=True).start()
assert entered.wait(5)
assert quiet.blockers() == ["a run is starting in T_SLOW"], quiet.blockers()
# Must log the timeout warning and proceed with real replacement instead of aborting.
runs.restart_board(wait_s=0.3)
raise AssertionError("restart_board should have exited after launching replacement")
"""
    env = dict(
        os.environ,
        BOARD_DATA=str(data),
        BOARD_PORT=str(port),
        BOARD_NO_BROWSER="1",
        BOARD_SELF_UPDATE="0",
        BOARD_SESSION="timeout-sess",
        BOARD_SETTINGS=str(settings),
        CODEX_WINDOWS_REGISTERED_CORE="1",
    )
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", script], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        out, _ = proc.communicate(timeout=20)
        assert proc.returncode == 0, out
        assert "Restarting after wait timeout (a run is starting in T_SLOW)" in out, out
        _wait_port_open(port, timeout=20.0)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/state", headers={"Cookie": f"board_session_{port}=timeout-sess"})
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        assert resp.status == 200, body
        assert "threads" in body
    finally:
        if proc.poll() is None:
            proc.kill()
        _cleanup_board_server(port, data)


def test_real_server_restart_preserves_live_run_and_cleans_codex_env(tmp_path: pathlib.Path) -> None:
    data = tmp_path / "data"
    work = tmp_path / "work"
    settings = tmp_path / "board-settings.json"
    data.mkdir()
    work.mkdir()
    settings.write_text(json.dumps({"default_where": "local", "orch_where": "local"}), encoding="utf-8")
    port = _restart_port()             # the restarted board binds it again: see _restart_port

    # Create a real detached process that stays live across the restart, then finishes once released.
    marker = tmp_path / "survivor_done.json"
    release = tmp_path / "survivor_release.flag"
    (data / "logs").mkdir(parents=True, exist_ok=True)
    log_file = data / "logs" / "T01-abcd1234.jsonl"
    with log_file.open("w", encoding="utf-8") as log_out:
        survivor = subprocess.Popen(
            [sys.executable, "-I", "-c",
             f"import json, pathlib, time; "
             f"gate = pathlib.Path({str(release)!r}); "
             f"end = time.time() + 60; "
             f"exec('while time.time() < end and not gate.exists(): time.sleep(0.1)'); "
             f"print(json.dumps({{'type': 'result', 'is_error': False, 'result': 'DONE: survived\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes'}}), flush=True); "
             f"pathlib.Path({str(marker)!r}).write_text('done', encoding='utf-8')"],
            stdout=log_out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    started_at_script = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from board import peers; print(peers.started({survivor.pid}))"
    pid_started = int(subprocess.check_output([sys.executable, "-I", "-c", started_at_script], text=True).strip())

    (data / "state.json").write_text(json.dumps({
        "threads": {
            "T01": {
                "id": "T01", "title": "live survivor", "goal": "survive restart", "driver": "board",
                "status": "working", "run": "running", "runId": "abcd1234", "pid": survivor.pid,
                "pidStarted": pid_started, "log": str(data / "logs" / "T01-abcd1234.jsonl"),
                "cwd": str(work), "engine": "claude",
            },
            "T02": {
                "id": "T02", "title": "deciding thread", "goal": "redecide", "driver": "board",
                "status": "working", "run": "idle", "deciding": True, "cwd": str(work), "engine": "codex",
            },
        },
        "messages": [
            {"id": "m1", "thread": "T01", "text": "work", "at": "2026-12-16T12:00:00Z", "state": "running",
             "startedAt": "2026-12-16T12:00:00Z", "providerAt": ""},
            {"id": "m2", "thread": "T02", "text": "done", "at": "2026-12-16T12:00:00Z", "state": "answered",
             "answer": "Done.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"},
        ],
        "permissions": [],
    }), encoding="utf-8")

    env = dict(
        os.environ,
        BOARD_DATA=str(data),
        BOARD_PORT=str(port),
        BOARD_NO_BROWSER="1",
        BOARD_SELF_UPDATE="0",
        BOARD_SESSION="restart-sess",
        BOARD_WATCH_EVERY_S="0.2",
        BOARD_STALL_QUIET_S="30",
        BOARD_SETTINGS=str(settings),
        CODEX_WINDOWS_REGISTERED_CORE="1",
        CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY="OpenAI.Codex_2p2nqsd0c76g0",
    )
    boot_log = data / "boot.log"
    with boot_log.open("ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-I", "server.py"], cwd=ROOT, env=env,
            stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )

    try:
        _wait_port_open(port, timeout=20.0)

        # POST /api/restart must succeed with 200 even while T02 is deciding and T01 is running.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/api/restart", "{}", {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "Cookie": f"board_session_{port}=restart-sess",
        })
        r = conn.getresponse()
        body = json.loads(r.read().decode("utf-8"))
        conn.close()
        assert r.status == 200, body
        assert body == {"ok": True}

        # Original process must exit cleanly and replacement must come up on the same port.
        assert proc.wait(timeout=20) == 0
        _wait_port_open(port, timeout=20.0)
        # Give the replacement's watchdog a tick. The old start time is not a last-output time.
        time.sleep(0.6)
        assert survivor.poll() is None, "the watchdog stopped an attached run with no saved last-output time"
        # Allow the re-attached survivor to emit its final result now that the restarted server is up.
        release.write_text("go", encoding="utf-8")

        if sys.platform.startswith("linux"):
            new_pids = _find_linux_board_pids(data)
            assert new_pids, "restarted server process not found in /proc"
            restarted_env = _read_linux_environ(new_pids[0])
            assert "CODEX_WINDOWS_REGISTERED_CORE" not in restarted_env
            assert "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY" not in restarted_env
            assert "BOARD_SESSION" not in restarted_env

        # Verify surviving T01 re-attached and finished cleanly after restart.
        deadline = time.time() + 120   # a loaded machine (the full suite on six workers) took longer than 45 s
        finished = False
        m1 = None
        foreign = False
        while time.time() < deadline:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                c.request("GET", "/api/state", headers={"Cookie": f"board_session_{port}=restart-sess"})
                resp = c.getresponse()
                st = json.loads(resp.read().decode("utf-8"))
                c.close()
            except (OSError, http.client.HTTPException, ValueError):
                time.sleep(0.5)
                continue
            m1 = next((m for m in st.get("messages") or [] if m.get("id") == "m1"), None)
            foreign = "T01" not in (st.get("threads") or {})      # another board on this port: noted for the failure
            if m1 is None:
                time.sleep(0.5)
                continue
            if m1["state"] == "answered":
                finished = True
                assert "survived" in m1["answer"]
                break
            time.sleep(0.5)
        if not finished:                 # what the board last showed and logged: the cause, not only the symptom
            said = boot_log.read_text(encoding="utf-8", errors="replace")[-3000:] if boot_log.exists() else ""
            run_log = log_file.read_text(encoding="utf-8", errors="replace")[-1000:] if log_file.exists() else ""
            fresh = data / "logs" / "board-server.log"          # the restarted board's own output (runs.server_log)
            said += "\nrestarted board log: " + (fresh.read_text(encoding="utf-8", errors="replace")[-3000:]
                                                  if fresh.exists() else "(none)")
            assert finished, (f"Surviving run did not finish after restart. m1: {m1}\nanother board answered: {foreign}"
                              f"\nsurvivor done: {marker.exists()}"
                              f"\nrun log: {run_log}\nboard log: {said}")
    finally:
        for child in (proc, survivor):
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=10)       # reaped, so no handle or child process outlives the test
            except subprocess.TimeoutExpired:
                pass
        _cleanup_board_server(port, data)

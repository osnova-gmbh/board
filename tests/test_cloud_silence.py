"""Real helper, runner, log reader and watchdog against the continuity stand-in's session log.

The stand-in reveals scheduled events only when their wall-clock time arrives. Seed an existing
session and reattach to it, so launch pacing and account probes cannot mask the silence measured here.
Each board is a separate process with its own BOARD_DATA and environment-controlled watchdog times.
"""
import datetime
import os
import json
import subprocess
import sys
import time

import pytest

from test_cloud_helper import HERE, Stage, wait_for

IDLE = 30
# runs.tail polls for exit every ten 0.2 s sleeps and confirms it a second later.
# Allow scheduling slack after the final result, still well below the 12 s tool gap.
QUIET = 5
PERIOD = 14
POLL = 0.25

# Run the production reader (which starts the production watchdog), without replacing any functions.
# The thread is already closed by its owner: finishing its current run must not dispatch another task.
BOARD = """
import json, pathlib, subprocess, sys, threading, time
from board import config, runs, store
folder = pathlib.Path(sys.argv[1])
assert config.DATA == folder / 'data'
log = folder / 'watched.jsonl'
t = {'id': 'session', 'title': 'session', 'engine': 'claude', 'cloud': True,
     'status': 'done', 'run': 'running', 'cwd': str(folder)}
msg = {'id': 'request', 'thread': 'session', 'text': 'watch the session',
       'state': 'running', 'at': store.now(), 'mergeAsked': True}
store.state.update(threads={'session': t}, messages=[msg], permissions=[])
with log.open('wb') as out:
    p = subprocess.Popen([sys.executable, '-I', str(pathlib.Path.cwd() / 'board' / 'runners' / 'cloud_runner.py'),
                          str(folder / 'watched.json')], stdout=out, stderr=subprocess.STDOUT)
store.procs['session'] = p
reaper = threading.Thread(target=p.wait)
reaper.start()

# Observe the watchdog decision separately from taskkill, process reaping and
# reader shutdown. Windows may defer log mtime updates until the handle closes.
timing = {}
done = threading.Event()
ready = folder / 'provider-seen'

def observe():
    size = 0
    while not done.is_set():
        current = log.stat().st_size
        if current != size:
            size = current
            timing["last_output"] = time.time()
        with store.lock:
            provider_seen = bool(msg.get('providerAt'))
            if msg.get("stalled"):
                timing["stalled_at"] = time.time()
                return
        if provider_seen and "provider_seen" not in timing:
            timing["provider_seen"] = time.time()
            ready.touch()
        done.wait(0.05)

observer = threading.Thread(target=observe, daemon=True)
observer.start()
try:
    # Imports and the first provider RPC can take longer than the silence budget on CI.
    # Start measuring an attached, readable session once the runner has its first provider event.
    deadline = time.monotonic() + 120
    while b'session began' not in log.read_bytes():
        if p.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError('runner did not read the initial provider event')
        time.sleep(0.05)
    runs.read_run('session', msg, p.pid, log)
    ended = time.time()
    if msg.get("stalled"):
        observer.join(2)
    reaper.join(5)
    print(json.dumps({'message': msg, 'thread': t, 'ended': ended, 'returncode': p.poll(),
                      **timing}), flush=True)
finally:
    done.set()
    if p.poll() is None:
        runs.kill_tree(p)
    p.wait(timeout=10)
"""


def replace_file(path, text):
    """Swap a file the board reads in one step: a read sees the old content or the new, never half. Windows refuses
    the swap while a reader has the file open for a moment."""
    temporary = path.with_name(path.name + ".next")
    temporary.write_text(text, encoding="utf-8")
    end = time.monotonic() + 10
    while True:
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


def iso(at):
    return datetime.datetime.fromtimestamp(at, datetime.UTC).isoformat(timespec="milliseconds")


@pytest.mark.parametrize("scenario", ["silent", "progress", "tool"])
def test_only_provider_events_reset_cloud_silence(tmp_path, scenario):
    stage = Stage(tmp_path)
    try:
        stage.helper()
        began = time.time()
        fake = tmp_path / "fake"
        fake.mkdir(exist_ok=True)
        session_file = fake / "cloud-session_watch.json"
        session_file.write_text(json.dumps({"events": [[began, "assistant", "session began"]]}), encoding="utf-8")
        (tmp_path / "watched.json").write_text(json.dumps({
            "claude": stage.claude, "helper_file": stage.file, "session": "session_watch",
            "attach_since": iso(began - 1), "text": "watch the session", "poll": POLL,
        }), encoding="utf-8")
        env = stage.env(BOARD_DATA=str(stage.data), BOARD_CLAUDE=stage.claude, BOARD_CANARY="0",
                        BOARD_SETTINGS=str(tmp_path / "settings.json"), BOARD_AUTHORITY=str(tmp_path / "authority.md"),
                        BOARD_CLOUD_IDLE_S=str(IDLE), BOARD_STALL_QUIET_S=str(QUIET),
                        BOARD_STALL_TOOL_S=str(PERIOD + QUIET), BOARD_WATCH_EVERY_S="0.1",
                        BOARD_CLOUD_PROBE_QUIET_S="300")
        p = subprocess.Popen([sys.executable, "-c", BOARD, str(tmp_path)], cwd=HERE, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        stage.started.append(p)
        wait_for(lambda: (tmp_path / "provider-seen").exists(), 120, "the watchdog sees initial provider output")
        started = time.time()
        session_events = [[began, "assistant", "session began"]]
        if scenario == "progress":
            session_events += [[started + n, "assistant", f"progress {n}"] for n in range(2, PERIOD, 2)]
        elif scenario == "tool":
            session_events += [[started + 1, "tool_use Bash", json.dumps({"command": "long operation"})],
                               [started + PERIOD - 1, "tool_result", "operation finished"]]
        if scenario == "silent":
            session_events.append([started + PERIOD, "result", "success is_error=false — too late"])
        else:
            session_events += [[started + PERIOD, "assistant", "session finished"],
                               [started + PERIOD + 0.1, "result", "success is_error=false — session finished"]]
        replace_file(session_file, json.dumps({"events": session_events}))
        stdout, stderr = p.communicate(timeout=45)
        assert p.returncode == 0, stdout + stderr
        observed = json.loads(stdout.strip().splitlines()[-1])
        msg = observed["message"]
        log = (tmp_path / "watched.jsonl").read_text(encoding="utf-8")
        events = [json.loads(line) for line in log.splitlines() if line.startswith("{")]
        reads = [r for r in stage.records("mcp-call") if r["action"] == "get_run_log"]
        assert len(reads) >= 3, stage.records()
        assert stage.records("cloud-helper") == []  # every read used the shared helper, without model-call log lines
        assert not [r for r in stage.records() if r["kind"] == "cloud-send"]  # watched, never resent
        assert any(e["type"] == "board.alive" for e in events), log
        assert observed["returncode"] is not None, observed
        if scenario == "silent":
            stalled = observed["stalled_at"]
            # Empty polls still write heartbeats right up to the watchdog decision.
            assert QUIET - 0.3 <= stalled - observed["provider_seen"] < PERIOD < IDLE, observed
            assert stalled - observed["last_output"] < QUIET / 2, observed
            assert sum(e["type"] == "board.alive" for e in events) >= 3, log
            assert msg["state"] == "failed" and msg["stalled"] == 1, msg
            assert "no output for 1 min: the board closed this run so the queue goes on" in msg["live"], msg
            assert msg["answer"].startswith(
                "no output for 1 min: the board closed this run so the queue could go on. "
                "continue it, or ask where it stood."), msg
            assert not any(e["type"] == "result" for e in events), log
        else:
            assert observed["ended"] - started >= PERIOD, observed
            assert "stalled" not in msg and msg["state"] == "answered", msg
            assert msg["answer"] == "session finished", msg
            assert events[-1]["type"] == "result" and not events[-1]["is_error"], log
            assert observed["returncode"] == 0, observed
            if scenario == "progress":
                assert all(f"progress {n}" in log for n in range(2, PERIOD, 2)), log
            else:
                uses = [block for e in events if e["type"] == "assistant"
                        for block in e["message"]["content"] if block["type"] == "tool_use"]
                results = [block for e in events if e["type"] == "user"
                           for block in e["message"]["content"] if block["type"] == "tool_result"]
                assert len(uses) == len(results) == 1, log
                assert uses[0]["input"]["command"] == "long operation", log
                assert results[0]["tool_use_id"] == uses[0]["id"], log
    finally:
        stage.close()

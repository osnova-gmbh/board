"""Native Windows ownership and file-lock regressions for SecondBoard's final teardown."""
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import unittest
from http.client import HTTPConnection
from unittest import mock

import pytest

import test_restart_keeps_timers as restart
from restart_runner_cleanup import RestartJob

sys.path.insert(0, str(restart.HERE / "tests" / "fixtures" / "continuity"))
import stand_in

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only: native process jobs and log file sharing")

# A freshly started second Board can take longer than a few seconds to answer its first send on a
# loaded Windows runner; the request is real, so wait for it instead of failing on a short socket timeout.
SEND_TIMEOUT_S = 90


@contextlib.contextmanager
def second_board():
    case = restart.SecondBoard()
    case.setUp()
    result = unittest.TestResult()
    # Run registered unittest cleanups even when the caller fails or is interrupted,
    # and propagate their diagnostics instead of losing errors in a dummy TestCase.
    try:
        yield case
    finally:
        case._outcome = unittest.case._Outcome(result)
        try:
            assert case.doCleanups(), result.errors
        finally:
            case._outcome = None
        assert not case.data.exists()


def send(case, text):
    with contextlib.closing(HTTPConnection("127.0.0.1", case.port, timeout=SEND_TIMEOUT_S)) as client:
        client.request("POST", "/api/send", json.dumps({"thread": "C1", "text": text}),
                       {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{case.port}",
                        "Cookie": f"board_session_{case.port}=x"})
        with client.getresponse() as response:
            body = response.read()
            assert response.status == 200, body
            assert json.loads(body)["ok"], body


def start_runner(case):
    """The actual server spawns steer_runner.py and a local stand-in, never a real account."""
    state = {"threads": {"C1": restart.thread("C1", cwd=str(case.data), engine="claude")},
             "messages": [], "permissions": []}
    (case.data / "state.json").write_text(json.dumps(state), encoding="utf-8")
    ctl = case.data / "fake.json"
    ctl.write_text(json.dumps({"dir": str(case.data / "fake")}), encoding="utf-8")
    env = {"BOARD_CLAUDE": stand_in.make_claude(case.data / "bin"), "FAKE_CLAUDE_CTL": str(ctl)}
    case.start(**env)
    send(case, "FAKE-SLOW 300")

    def running():
        t = case.state()["threads"]["C1"]
        # The board can first answer a message of its own (a short verification run), so C1 can have several run logs
        # in any name order; the runner under test is the one that is still ticking.
        if t.get("pid") and any("tick 1" in log.read_text(encoding="utf-8", errors="replace")
                                for log in (case.data / "logs").glob("C1-*.jsonl")):
            return t
        return None

    thread = case.wait_for(running, 120, "the real test runner's first output")
    cfg = pathlib.Path(thread["steerDir"]).parent / "run.json"
    assert cfg.resolve().is_relative_to(case.data_root)
    assert json.loads(cfg.read_text(encoding="utf-8"))["argv"][0] == env["BOARD_CLAUDE"]
    job = case.job
    api = job.api
    api.GetProcessId.argtypes, api.GetProcessId.restype = [job.ctypes.c_void_p], job.ctypes.c_ulong
    assert not job.profile_released(case.data / "logs"), "observe a real Windows log sharing violation before teardown"
    handles = job.process_handles()
    try:
        handle = next(h for h in handles if api.GetProcessId(h) == thread["pid"])
        handles.remove(handle)
    finally:
        for other in handles:
            api.CloseHandle(other)
    return handle, cfg


@pytest.mark.parametrize("ending", [None, AssertionError, RuntimeError, subprocess.TimeoutExpired, KeyboardInterrupt],
                         ids=["completion", "assertion", "exception", "timeout", "interruption"])
def test_real_runner_and_locked_log_are_drained_on_every_exit(ending):
    job = None
    handle = None
    try:
        with contextlib.ExitStack() as stack:
            if ending is not None:
                stack.enter_context(pytest.raises(ending))
            case = stack.enter_context(second_board())
            handle, cfg = start_runner(case)
            job = case.job
            print(f"owned runner={job.api.GetProcessId(handle)} cfg={cfg} root={case.data_root}")
            if ending is subprocess.TimeoutExpired:
                assert job.api.WaitForSingleObject(handle, 1) == 258  # the real runner exceeds this wait
                raise ending("scenario", 0)
            if ending:
                raise ending("scenario failed after the runner opened its log")
        assert job.api.WaitForSingleObject(handle, 0) == 0
        assert not case.data.exists()
    finally:
        if handle:
            job.api.CloseHandle(handle)


def test_repeated_abrupt_crashes_do_not_drain_until_final_cleanup():
    with second_board() as case:
        case.start()
        job = case.job
        # A detached real runner is owned by this fixture's job, but independent
        # of the server's own nested jobs. This deterministically retains the log
        # after a server crash instead of depending on the reported spawn race.
        cfg = case.data / "detached.json"
        cfg.write_text(json.dumps({"engine": "claude", "argv": [sys.executable, "-I", "-c",
                                     "import time; print('held log', flush=True); time.sleep(300)"],
                                   "text": "synthetic", "cwd": str(case.data),
                                   "steer_dir": str(case.data / "detached-steer"),
                                   "stop_file": str(case.data / "detached-stop")}), encoding="utf-8")
        log = case.data / "detached.jsonl"
        with log.open("wb") as out:
            runner = subprocess.Popen([sys.executable, "-I", str(restart.HERE / "steer_runner.py"), str(cfg)],
                                      stdout=out, stderr=out, stdin=subprocess.DEVNULL, creationflags=0x08000004,
                                      env=dict(os.environ, BOARD_DATA=str(case.data_root)))
        handle = int(runner._handle)  # process identity retained across every crash, never reopened by PID
        try:
            job.start(runner)
            case.wait_for(lambda: "held log" in log.read_text(encoding="utf-8"), 15, "detached runner's actual log")
            with mock.patch.object(job, "drain", wraps=job.drain) as drain:
                case.stop()
                drain.assert_not_called()
                for _ in range(2):
                    case.start()
                    case.stop()
                drain.assert_not_called()
                assert job.api.WaitForSingleObject(handle, 0) == 258
                assert not job.profile_released(case.data_root), "the survivor still holds its log after server crashes"
        finally:
            try:
                case.cleanup()
                case._cleanups.clear()
                assert job.api.WaitForSingleObject(handle, 0) == 0
            finally:
                if runner.poll() is None:
                    runner.kill()
                runner.wait(10)
                runner._handle.Close()
    assert not case.data.exists()


def test_empty_and_already_exited_jobs_and_unrelated_board_are_safe():
    with second_board() as neighbor, second_board() as case:
        neighbor_handle, _ = start_runner(neighbor)
        neighbor_job = neighbor.job
        try:
            case.job.drain()  # no child, and no global process scan
            case.cleanup()
            case._cleanups.clear()
            assert neighbor.proc.poll() is None
            assert neighbor_job.api.WaitForSingleObject(neighbor_handle, 0) == 258  # WAIT_TIMEOUT: still running
            send(neighbor, "an unrelated board still accepts messages")
        finally:
            neighbor_job.api.CloseHandle(neighbor_handle)
    with second_board() as exited:
        exited.start()
        exited.stop()
        exited.cleanup()  # already-exited root and nested console processes
        exited._cleanups.clear()


def test_reused_pid_snapshot_cannot_adopt_an_unrelated_process():
    # A real unrelated process stands in for a reused PID in a stale job snapshot.
    # The shared helper must reject it by kernel job membership, before any wait/kill.
    with second_board() as neighbor:
        neighbor.start()
        job = RestartJob()
        real_query = job.api.QueryInformationJobObject

        def stale_snapshot(handle, kind, output, size, returned):
            if kind == 3:
                output._obj.assigned = output._obj.count = 1
                output._obj.pids[0] = neighbor.proc.pid
                return 1
            return real_query(handle, kind, output, size, returned)

        try:
            with mock.patch.object(job.api, "QueryInformationJobObject", side_effect=stale_snapshot):
                assert job.process_handles() == []
                job.drain()
            assert neighbor.proc.poll() is None
        finally:
            job.close()


def test_missing_agent_runner_without_children_can_already_have_exited():
    with second_board() as case:
        cfg = case.data / "no-child.json"
        cfg.write_text(json.dumps({"engine": "claude", "argv": [str(case.data / "missing.exe")],
                                   "text": "synthetic", "steer_dir": str(case.data / "steer"),
                                   "stop_file": str(case.data / "stop")}), encoding="utf-8")
        with (case.data / "no-child.jsonl").open("wb") as out:
            runner = subprocess.Popen([sys.executable, "-I", str(restart.HERE / "steer_runner.py"), str(cfg)],
                                      stdout=out, stderr=out, stdin=subprocess.DEVNULL, creationflags=0x08000004,
                                      env=dict(os.environ, BOARD_DATA=str(case.data_root)))
        try:
            case.job.start(runner)
            assert runner.wait(15) != 0
            case.job.drain()
            assert case.job.profile_released(case.data_root)
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(10)
            runner._handle.Close()

"""The board's one helper for the cloud runs' RemoteTrigger calls (cloud_helper.py, board/cloudhelper.py): real
processes throughout. The stand-in Claude Code (tests/fixtures/continuity) answers `claude mcp serve` and the old
`claude -p` way against the same simulated cloud, and writes down every start of itself."""
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
from board.runners import cloud_helper
import stand_in

NOTICE = "You've hit your weekly limit · resets 11am (Europe/Berlin)"


def wait_for(check, secs, what):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError(f"not within {secs} s: {what}")


class Stage:
    """One stand-in Claude Code with its control file and records, and whatever was started against it."""

    def __init__(self, folder: pathlib.Path):
        self.dir = folder
        self.claude = stand_in.make_claude(folder / "bin")
        self.ctl = folder / "ctl.json"
        self.data = folder / "data"
        self.data.mkdir()
        self.file = str(self.data / "cloud-helper.json")
        self.started: list[subprocess.Popen] = []
        self.runs = 0
        self.control()

    def control(self, **flags):
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), **flags}), encoding="utf-8")

    def env(self, **extra):
        return dict(os.environ, FAKE_CLAUDE_CTL=str(self.ctl), BOARD_CLOUD_SEND_RETRY_S="0.2",
                    BOARD_CLOUD_START_POLL_S="0.3", BOARD_CLOUD_READY_POLL_S="0.3", **extra)

    def no_helper(self):
        """The file of a helper that is gone: a port nothing listens on."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        pathlib.Path(self.file).write_text(json.dumps({"port": port, "key": "k", "pid": 0, "claude": self.claude}), encoding="utf-8")

    def records(self, kind=None):
        try:
            lines = (self.dir / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return [r for r in map(json.loads, lines) if kind is None or r["kind"] == kind]

    def helper(self, **env):
        from board.cloudhelper import helper_python
        p = subprocess.Popen([helper_python(), "-I", str(HERE / "board" / "runners" / "cloud_helper.py"), self.file, self.claude],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env(**env))
        self.started.append(p)
        # Restart tests must terminate the listener itself, even under a Windows venv.
        info = wait_for(lambda: cloud_helper.ping(self.file), 30, "the helper listens")
        published = json.loads(pathlib.Path(self.file).read_text(encoding="utf-8"))
        assert p.poll() is None and info["pid"] == published["pid"] == p.pid > 0
        assert published["claude"] == self.claude
        return p

    def run(self, text="say ready", env=None, **cfg):
        """A cloud run as the board starts it; its lines go to a file, as the board's do."""
        self.runs += 1
        run_json, log = self.dir / f"run{self.runs}.json", self.dir / f"run{self.runs}.jsonl"
        run_json.write_text(json.dumps({"claude": self.claude, "name": "n", "repos": ["https://github.com/o/r"], "model": "m",
                                        "env_id": "e", "text": text, "poll": 1, "helper_file": self.file, **cfg}),
                            encoding="utf-8")
        with open(log, "wb") as out:
            p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(run_json)], stdout=out,
                                 stderr=subprocess.STDOUT, env=self.env(**(env or {})))
        self.started.append(p)
        p.log = log  # type: ignore[attr-defined]
        return p

    def close(self):
        for p in self.started:
            if p.stdin:
                try:
                    p.stdin.close()         # a helper ends by itself once its input closes
                except OSError:
                    pass
        for p in self.started:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=10)


def events(p, secs=120):
    """The run's lines once it ended."""
    p.wait(timeout=secs)
    return [json.loads(x) for x in p.log.read_text(encoding="utf-8").splitlines() if x.startswith("{")]


def said(p):
    return p.log.read_text(encoding="utf-8", errors="replace")


@pytest.fixture
def stage(tmp_path):
    s = Stage(tmp_path)
    yield s
    s.close()


def test_two_cloud_runs_share_one_server_and_start_no_claude_for_their_calls(stage):
    stage.helper()
    both = [stage.run(), stage.run()]
    for p in both:
        seen = events(p)
        assert seen[-1]["type"] == "result" and not seen[-1]["is_error"], said(p)[-1500:]
        assert next(e for e in seen if e["type"] == "board.cloud")["session"].startswith("session_")
        assert not [e for e in seen if e.get("kind") == "cloud-helper"]     # no model call is booked for a look
    calls = stage.records("mcp-call")
    assert {c["action"] for c in calls} == {"create", "list_runs", "get_run_log"}
    assert sum(c["action"] == "create" for c in calls) == 2
    assert len(stage.records("mcp-serve")) == 1 and len({c["pid"] for c in calls}) == 1   # one server for both runs
    assert stage.records("cloud-helper") == []                              # no `claude -p` for any of the calls
    # the one model call left: the account is asked before a new session is made, once for both runs
    assert len(stage.records("json")) == 1
    assert {r["kind"] for r in stage.records()} == {"mcp-serve", "mcp-call", "cloud-send", "json"}
    facts = cloud_helper.ping(stage.file)
    assert facts["calls"] == len(calls) and facts["starts"] == 1 and facts["server"]


def test_without_a_helper_a_run_makes_its_calls_the_old_way(stage):
    stage.no_helper()
    seen = events(stage.run(env={"BOARD_CLOUD_HELPER_WAIT_S": "1"}))
    assert seen[-1]["type"] == "result" and not seen[-1]["is_error"]
    assert {r["action"] for r in stage.records("cloud-helper")} == {"create", "list_runs", "get_run_log"}
    assert stage.records("mcp-call") == []


def test_a_run_started_a_moment_before_its_helper_waits_for_it(stage):
    # Allow for interpreter startup on a loaded runner. The helper is still
    # started after the run, which must make every call through it.
    p = stage.run(env={"BOARD_CLOUD_HELPER_WAIT_S": "30"})
    time.sleep(2)
    stage.helper()
    seen = events(p)
    assert seen[-1]["type"] == "result" and not seen[-1]["is_error"], said(p)[-1500:]
    assert stage.records("cloud-helper") == []               # not one call the old way
    assert stage.records("mcp-call")[0]["action"] == "create"


def test_a_helper_for_another_claude_code_makes_no_call_for_this_run(stage):
    stage.helper()
    other = stand_in.make_claude(stage.dir / "other")        # the run was given its own Claude Code
    seen = events(stage.run(claude=other))
    assert seen[-1]["type"] == "result" and not seen[-1]["is_error"]
    assert stage.records("cloud-helper") and stage.records("mcp-call") == []
    assert stage.records("mcp-serve") == []                  # the helper's Claude Code was never even started


def test_a_claude_code_without_the_tool_keeps_no_server_and_runs_go_the_old_way(stage):
    stage.control(mcp_no_tool=True)
    stage.helper()
    seen = events(stage.run())
    assert seen[-1]["type"] == "result" and not seen[-1]["is_error"]
    assert stage.records("cloud-helper") and stage.records("mcp-call") == []
    assert len(stage.records("mcp-serve")) == 1              # asked once what it offers, not again for every call
    wait_for(lambda: stage.records("mcp-exit"), 10, "the server that offers no RemoteTrigger ended")
    facts = cloud_helper.ping(stage.file)
    assert facts["tool"] is False and facts["server"] == 0


def test_a_server_that_died_is_replaced_at_the_next_call(stage):
    stage.helper()
    ask = {"action": "list_runs", "trigger_id": "trig_abc"}
    first = cloud_helper.call(stage.file, ask, 30, stage.claude)
    assert first.startswith("HTTP 200\n") and json.loads(first.split("\n", 1)[1])["data"][0]["id"] == "run_abc"
    os.kill(stage.records("mcp-serve")[0]["pid"], signal.SIGTERM)
    wait_for(lambda: cloud_helper.ping(stage.file)["server"] == 0, 20, "the helper saw its server end")
    assert cloud_helper.call(stage.file, ask, 30, stage.claude) == first
    assert len(stage.records("mcp-serve")) == 2
    assert cloud_helper.ping(stage.file)["starts"] == 2


def test_only_the_key_gets_a_call_made_and_only_the_three_calls_of_a_run(stage):
    stage.helper()
    forged = stage.dir / "forged.json"
    forged.write_text(json.dumps({**json.loads(pathlib.Path(stage.file).read_text(encoding="utf-8")), "key": "0" * 64}),
                      encoding="utf-8")
    with pytest.raises(cloud_helper.Unavailable, match="key"):
        cloud_helper.call(str(forged), {"action": "list_runs", "trigger_id": "trig_abc"}, 10)
    for action in ("run", "update", "list", "get", "create_webhook_trigger"):
        with pytest.raises(cloud_helper.Unavailable, match="only create, list_runs, get_run_log"):
            cloud_helper.call(stage.file, {"action": action, "trigger_id": "trig_abc"}, 10)
    # an update goes through only to switch a trigger off: never to change its prompt, schedule or anything else
    for body in ({"enabled": True}, {"enabled": False, "name": "x"}, {"job_config": {}}, {}):
        with pytest.raises(cloud_helper.Unavailable, match="switching a trigger off"):
            cloud_helper.call(stage.file, {"action": "update", "trigger_id": "trig_abc", "body": body}, 10)
    assert stage.records() == []                             # nothing reached a Claude Code
    off = cloud_helper.call(stage.file, {"action": "update", "trigger_id": "trig_abc", "body": {"enabled": False}}, 30)
    assert off.startswith("HTTP 200"), off


def test_a_new_session_whose_answer_was_lost_is_not_made_a_second_time(stage):
    stage.control(mcp_hang="create")
    stage.helper(BOARD_CLOUD_HELPER_CALL_S="2")
    p = stage.run()
    seen = events(p)
    assert seen[-1]["type"] == "result" and seen[-1]["is_error"], said(p)[-1500:]
    assert "may exist all the same" in seen[-1]["result"]
    assert [r["kind"] for r in stage.records() if r.get("action") == "create"] == ["mcp-call"]
    stage.control()                                          # the server that kept the call is gone; the next call gets a new one
    assert cloud_helper.call(stage.file, {"action": "list_runs", "trigger_id": "trig_abc"}, 30).startswith("HTTP 200")
    assert len(stage.records("mcp-serve")) == 2


def test_a_call_under_way_is_still_answered_when_the_board_goes(stage):
    release = stage.dir / "release-create"
    stage.control(mcp_wait_file=str(release))
    helper = stage.helper()
    got: list[str] = []
    errors: list[BaseException] = []

    def run_create():
        try:
            got.append(cloud_helper.call(stage.file, {"action": "create", "body": {"name": "n"}}, 60, stage.claude))
        except BaseException as exc:
            errors.append(exc)

    caller = threading.Thread(target=run_create)
    caller.start()
    wait_for(lambda: stage.records("mcp-call"), 20, "the create is with the server")
    helper.stdin.close()                                     # the board is gone
    wait_for(lambda: (cloud_helper.ping(stage.file) or {}).get("closing"), 20, "the helper stopped taking new calls")
    with pytest.raises(cloud_helper.Unavailable):            # nothing new is taken, so a run makes it the old way
        cloud_helper.call(stage.file, {"action": "list_runs", "trigger_id": "trig_abc"}, 10, stage.claude)
    release.write_text("go", encoding="utf-8")
    caller.join(30)
    assert not caller.is_alive(), "in-flight create call did not finish"
    assert not errors, errors
    assert len(got) == 1 and json.loads(got[0].split("\n", 1)[1])["trigger"]["id"].startswith("trig_")
    assert helper.wait(timeout=20) == 0
    assert [r["action"] for r in stage.records("mcp-call")] == ["create"]   # made once, answered once


def test_a_draining_helper_waits_for_the_caller_to_read_its_answer_before_exiting(stage):
    release = stage.dir / "release-drain"
    stage.control(mcp_wait_file=str(release))
    helper = stage.helper()
    info = json.loads(pathlib.Path(stage.file).read_text(encoding="utf-8"))
    with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=5) as sock:
        cloud_helper.write_frame(sock, {"key": info["key"], "op": "call",
                                        "input": {"action": "create", "body": {"name": "n"}}})
        wait_for(lambda: stage.records("mcp-call"), 20, "the create reached mcp-serve")
        helper.stdin.close()
        wait_for(lambda: (cloud_helper.ping(stage.file) or {}).get("closing"), 20, "the helper entered drain")
        release.write_text("go", encoding="utf-8")
        wait_for(lambda: (stage.dir / "fake" / "triggers.txt").exists(), 20, "mcp-serve finished creating the trigger")
        # Pause briefly before reading so a helper that exits immediately after write_frame would reset the socket.
        time.sleep(0.3)
        assert helper.poll() is None, "helper exited before the caller read its answer and closed the socket"
        sock.settimeout(20)
        answer = cloud_helper.read_frame(sock)
    assert answer.get("ok") and json.loads(answer["body"].split("\n", 1)[1])["trigger"]["id"].startswith("trig_")
    assert helper.wait(timeout=20) == 0


def test_a_read_the_helper_lost_is_made_the_old_way_and_the_run_goes_on(stage):
    stage.control(mcp_hang="get_run_log")
    stage.helper(BOARD_CLOUD_HELPER_CALL_S="1")
    p = stage.run()
    seen = events(p, 240)
    assert seen[-1]["type"] == "result" and not seen[-1]["is_error"], said(p)[-1500:]
    assert {r["action"] for r in stage.records("cloud-helper")} == {"get_run_log"}
    assert {r["action"] for r in stage.records("mcp-call")} == {"create", "list_runs", "get_run_log"}


def test_the_account_is_asked_once_for_all_runs(stage):
    stage.helper()
    got: list[str] = []
    askers = [threading.Thread(target=lambda: got.append(cloud_helper.account(stage.file))) for _ in range(6)]
    for t in askers:
        t.start()
    for t in askers:
        t.join(60)
    got.append(cloud_helper.account(stage.file))
    assert got == ["the agent finished its step."] * 7       # what the small model call answered: no limit notice
    assert len(stage.records("json")) == 1


def test_no_session_is_made_while_the_account_is_out(stage):
    stage.control(limit_from=time.time() - 5, limit_until=time.time() + 3600, notice=NOTICE)
    stage.helper()
    p = stage.run(end_on_limit=True)
    seen = events(p)
    assert seen[-1]["type"] == "result" and seen[-1]["is_error"], said(p)[-1500:]
    assert NOTICE in seen[-1]["result"]
    assert [r for r in stage.records() if r.get("action") == "create"] == []
    assert [r["kind"] for r in stage.records()] == ["json"]  # one small model call told it


def test_a_session_gone_quiet_at_the_usage_limit_ends_its_run_with_the_notice(stage):
    stage.helper(BOARD_CLOUD_PROBE_EVERY_S="1")
    p = stage.run(text="FAKE-SLOW 300 keep going", end_on_limit=True, env={"BOARD_CLOUD_PROBE_QUIET_S": "3"})
    wait_for(lambda: "tick 2" in said(p), 90, "the session works")
    assert len(stage.records("json")) == 1                   # asked before its session was made, not while it shows new lines
    out_at = time.time()
    stage.control(limit_from=out_at, limit_until=out_at + 3600, notice=NOTICE)
    seen = events(p, 60)
    assert time.time() - out_at < 45
    unread = [e for e in seen if e["type"] == "board.unread"]
    assert unread and unread[-1]["said"] == NOTICE           # what the board's silence clock waits on
    assert seen[-1]["type"] == "result" and seen[-1]["is_error"] and seen[-1]["result"] == NOTICE
    assert stage.records("cloud-helper") == []


BOARD = """
import json, os, pathlib, sys
from board import cloudhelper, config
print(json.dumps({"file": cloudhelper.ensure(), "board_pid": os.getpid()}), flush=True)
for line in sys.stdin:
    if line.strip() != "again":
        config.DATA = pathlib.Path(line.strip())       # as a check does that gives each of its boards its own folder
    print(json.dumps({"file": cloudhelper.ensure(), "pid": cloudhelper.pid()}), flush=True)
"""


def board(stage, settings=None):
    """A process that keeps the helper as the board does: the board's own module, its own data folder and settings."""
    settings_file = stage.dir / "settings.json"
    settings_file.write_text(json.dumps(settings or {}), encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-c", BOARD], cwd=str(HERE), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         env=stage.env(BOARD_DATA=str(stage.data), BOARD_CLAUDE=stage.claude, BOARD_SETTINGS=str(settings_file)))
    stage.started.append(p)
    ready = json.loads(p.stdout.readline())
    p.board_pid = ready["board_pid"]
    return p, ready["file"]


def test_the_board_keeps_one_helper_starts_it_again_and_it_ends_with_the_board(stage):
    p, file = board(stage)
    assert file == stage.file
    first = wait_for(lambda: cloud_helper.ping(file), 30, "the board's helper listens")
    ask = {"action": "list_runs", "trigger_id": "trig_abc"}
    assert cloud_helper.call(file, ask, 30, stage.claude).startswith("HTTP 200")   # for the board's own Claude Code
    p.stdin.write("again\n")
    p.stdin.flush()
    keeper = json.loads(p.stdout.readline())
    assert keeper["file"] == file and keeper["pid"] == first["pid"] > 0
    assert cloud_helper.ping(file)["pid"] == first["pid"]
    p.stdin.write("again\n")
    p.stdin.flush()
    assert json.loads(p.stdout.readline()) == keeper   # both launcher and listener remain the same
    os.kill(first["pid"], signal.SIGTERM)                                         # the helper dies
    wait_for(lambda: (h := cloud_helper.ping(file)) and h["pid"] != first["pid"], 30, "a new helper")
    port = json.loads(pathlib.Path(file).read_text(encoding="utf-8"))["port"]
    wait_for(lambda: len(stage.records("mcp-exit")) == 1, 20, "the dead helper's server ended by itself")
    assert cloud_helper.call(file, ask, 30, stage.claude).startswith("HTTP 200")
    assert len(stage.records("mcp-serve")) == 2
    # Terminate the Board itself, not just its Windows venv launcher.
    os.kill(p.board_pid, signal.SIGTERM)
    p.wait(timeout=20)
    wait_for(lambda: cloud_helper.ping(file) is None, 30, "the helper ended with its board")
    wait_for(lambda: len(stage.records("mcp-exit")) == 2, 20, "and its server with it")
    wait_for(lambda: not os.path.exists(file), 10, "and it took its file along")
    with socket.socket() as s:
        s.settimeout(3)
        assert s.connect_ex(("127.0.0.1", port)) != 0                              # nobody listens there any more


AFTER_RESTART = """
import json, sys
from board import cloudhelper, store
store.state.clear()
store.state.update(threads=json.loads(sys.argv[1]), messages=[], permissions=[])
cloudhelper.tick()
print(json.dumps({"keeper": cloudhelper._keeper is not None}), flush=True)
sys.stdin.read()
"""


def restarted(stage, threads):
    """A board that just started and finds these threads, at its first round of watches."""
    settings = stage.dir / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-c", AFTER_RESTART, json.dumps(threads)], cwd=str(HERE), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True,
                         env=stage.env(BOARD_DATA=str(stage.data), BOARD_CLAUDE=stage.claude, BOARD_SETTINGS=str(settings)))
    stage.started.append(p)
    return json.loads(p.stdout.readline())["keeper"]


def test_a_restarted_board_brings_the_helper_back_for_claude_cloud_runs_still_going(stage):
    going = {"T01": {"id": "T01", "engine": "claude", "cloud": True, "run": "running"}}
    assert restarted(stage, going) is True
    wait_for(lambda: cloud_helper.ping(stage.file), 30, "the helper is up before any new run starts")


def test_a_restarted_board_starts_no_helper_when_no_claude_cloud_run_is_going(stage):
    others = {"T01": {"id": "T01", "engine": "claude", "cloud": True, "run": "idle"},              # its run is over
              "T02": {"id": "T02", "engine": "claude", "run": "running"},                         # a run on this PC
              "T03": {"id": "T03", "engine": "codex", "cloud": True, "cloudProvider": "codex", "run": "running"}}
    assert restarted(stage, others) is False
    time.sleep(1.5)
    assert not os.path.exists(stage.file)


def test_the_helper_follows_the_boards_data_folder(stage):
    p, first = board(stage)
    wait_for(lambda: cloud_helper.ping(first), 30, "the helper listens")
    other = stage.dir / "data2"
    other.mkdir()
    p.stdin.write(str(other) + "\n")
    p.stdin.flush()
    second = json.loads(p.stdout.readline())["file"]
    assert second == str(other / "cloud-helper.json")
    wait_for(lambda: cloud_helper.ping(second), 30, "a helper answers at the new folder's file")
    wait_for(lambda: cloud_helper.ping(first) is None and not os.path.exists(first), 30, "the first one is gone")


def test_the_setting_turns_the_helper_off(stage):
    p, file = board(stage, {"cloud_helper": False})
    assert file == ""
    p.stdin.write("again\n")
    p.stdin.flush()
    assert json.loads(p.stdout.readline()) == {"file": "", "pid": 0}
    assert not os.path.exists(stage.file)


CLOUD_THREAD = """
import json, os, sys, time
from board import cloudhelper, runs, store, threads
store.state.clear()
store.state.update(threads={"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done", "run": "idle", "driver": "board"}},
                   messages=[], permissions=[])
store.flush()
tid = threads.new_thread("a cloud thread", "say ready", os.environ["WORK_REPO"], "say ready", engine="claude",
                         cloud=True, cloudProvider="claude")
end = time.monotonic() + 120
while time.monotonic() < end and not store.state["threads"][tid].get("cloudSid"):
    time.sleep(0.2)                     # the board read the run's own line: its session is there
session, helper = store.state["threads"][tid].get("cloudSid"), cloudhelper.pid()
for t in list(store.procs):
    runs.stop_run(t)                    # the stand-in session is not waited for: stopped, as the user's Stop would
end = time.monotonic() + 20
while time.monotonic() < end and store.procs:
    time.sleep(0.1)
print(json.dumps({"session": session, "helper": helper, "file": str(cloudhelper.file())}), flush=True)
"""


def test_a_cloud_thread_of_the_board_starts_its_session_through_the_helper(stage):
    """The board's own path: a new cloud thread, its run's settings from the board, the helper the board keeps."""
    repo = stage.dir / "work"
    repo.mkdir()
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "remote", "add", "origin", "https://github.com/o/r.git"]):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True, timeout=30)
    settings = stage.dir / "settings.json"
    settings.write_text(json.dumps({"agents": "claude"}), encoding="utf-8")
    env = {k: v for k, v in stage.env().items() if not k.startswith("BOARD_") or k.startswith("BOARD_CLOUD_")}
    env.update(BOARD_DATA=str(stage.data), BOARD_SETTINGS=str(settings), BOARD_AUTHORITY=str(stage.dir / "authority.md"),
               BOARD_CLAUDE=stage.claude, BOARD_NO_BROWSER="1", BOARD_CANARY="0", BOARD_CLOUD_LAUNCH_GAP="0", WORK_REPO=str(repo))
    p = subprocess.run([sys.executable, "-c", CLOUD_THREAD], cwd=str(HERE), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    assert p.returncode == 0, p.stdout[-1500:] + p.stderr[-3000:]
    told = json.loads(p.stdout.strip().splitlines()[-1])
    assert told["session"].startswith("session_") and told["helper"] and told["file"] == stage.file
    calls = stage.records("mcp-call")
    assert {"create", "list_runs", "get_run_log"} <= {c["action"] for c in calls}    # the session was made and found ready
    assert stage.records("cloud-helper") == [] and len(stage.records("mcp-serve")) == 1
    # the board is gone: its helper and the helper's server went with it
    wait_for(lambda: stage.records("mcp-exit"), 30, "the server ended with the board")
    wait_for(lambda: cloud_helper.ping(stage.file) is None, 30, "the helper ended with the board")

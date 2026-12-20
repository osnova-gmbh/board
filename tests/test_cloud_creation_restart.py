"""Plan from durable Board state and restart real runners before their first session."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

HERE = Path(__file__).resolve().parents[1]


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("{")]


class CloudRun:
    def __init__(self, path):
        self.path = path
        sys.path.insert(0, str(HERE / "tests/fixtures/continuity"))
        import stand_in
        self.claude = stand_in.make_claude(path / "bin")
        self.control = path / "control.json"
        self.settings = path / "settings.json"
        self.settings.write_text(json.dumps({"cloud_helper": False, "cloud_overflow": False}), encoding="utf-8")
        self.env = dict(os.environ, BOARD_DATA=str(path / "data"), BOARD_SETTINGS=str(self.settings),
                        BOARD_AUTHORITY=str(path / "authority.json"), BOARD_POLICY=str(path / "policy.json"),
                        BOARD_CLAUDE=self.claude, BOARD_CANARY="0", BOARD_SELF_UPDATE="0",
                        FAKE_CLAUDE_CTL=str(self.control), BOARD_CLOUD_START_POLL_S=".1",
                        BOARD_CLOUD_READY_POLL_S=".1", BOARD_CLOUD_BUSY_WAIT_S="30",
                        BOARD_CLOUD_WAIT_REPORT_S=".1", BOARD_CLOUD_LAUNCH_GAP=".01")
        self.index = 0

    def provider(self, **control):
        self.control.write_text(json.dumps({"dir": str(self.path / "remote"), **control}), encoding="utf-8")

    def board(self, action, payload):
        p = subprocess.run([sys.executable, "-I", __file__, action, json.dumps(payload)], cwd=HERE,
                           env=self.env, capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, p.stdout + p.stderr
        return json.loads(p.stdout.splitlines()[-1])

    def plan(self, resume=True):
        self.index += 1
        return self.board("plan", {"resume": resume, "run": str(self.index)})

    def interrupt(self, cfg):
        log = self.path / f"interrupted-{self.index}.jsonl"
        with log.open("w", encoding="utf-8") as out:
            p = subprocess.Popen([sys.executable, "-I", str(HERE / "cloud_runner.py"), cfg],
                                 cwd=HERE, env=self.env, stdout=out, stderr=subprocess.STDOUT)
        try:
            until = time.monotonic() + 40
            while time.monotonic() < until:
                observed = events(log)
                retry = next((e for e in observed if e.get("type") == "board.retry"), None)
                if retry:
                    assert not any(e.get("type") == "board.cloud" for e in observed)
                    assert not list((self.path / "remote").glob("sent*"))
                    # Persist the emitted retry with the same durable record as runs.read_run.
                    self.board("save", retry)
                    return retry
                assert p.poll() is None, log.read_text()
                time.sleep(.05)
            pytest.fail(log.read_text())
        finally:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)

    def finish(self, cfg):
        p = subprocess.run([sys.executable, "-I", str(HERE / "cloud_runner.py"), cfg], cwd=HERE,
                           env=self.env, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stdout + p.stderr
        return [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]

    def calls(self):
        path = self.path / "remote/calls.jsonl"
        return events(path) if path.exists() else []

    def creates(self):
        path = self.path / "remote/creates.txt"
        return int(path.read_text()) if path.exists() else 0


@pytest.mark.parametrize("kind,control,spent", [("session-refused", "busy_creates", 10), ("rate-limit", "rate_limit_creates", 4)])
def test_first_session_retry_budget_survives_runner_restart(tmp_path, kind, control, spent):
    run = CloudRun(tmp_path)
    run.provider(**{control: 100})
    run.board("save", {"failure": kind, "attempt": spent})
    cfg = run.plan()
    planned = json.loads(Path(cfg).read_text())
    assert planned["attach_since"] and not planned["session"]
    assert run.interrupt(cfg)["attempt"] == spent + 1
    assert run.creates() == 1
    # A new planner interpreter reloads SQLite, then starts a new runner process.
    if kind == "rate-limit":
        assert run.interrupt(run.plan())["attempt"] == 6
    else:
        result = run.finish(run.plan())
        assert result[-1]["is_error"]
        assert not any(e.get("type") == "board.cloud" for e in result)
    assert run.creates() == 2
    assert not [c for c in run.calls() if c["kind"] == "cloud-send"]
    # A further restart with an already exhausted budget must make no API submission.
    cap = 12 if kind == "session-refused" else 6
    run.board("save", {"failure": kind, "attempt": cap})
    assert run.finish(run.plan())[-1]["is_error"]
    assert run.creates() == 2


def test_fresh_work_resets_stale_retries_and_resume_does_not_send_twice(tmp_path):
    run = CloudRun(tmp_path)
    run.provider()
    run.board("save", {"failure": "session-refused", "attempt": 12})
    cfg = run.plan(resume=False)
    assert "attach_since" not in json.loads(Path(cfg).read_text())
    result = run.finish(cfg)
    assert not result[-1].get("is_error"), result
    session = next(e for e in result if e.get("type") == "board.cloud")
    run.board("session", session)
    sent = [c for c in run.calls() if c["kind"] == "cloud-send"]
    assert len(sent) == 1
    assert run.creates() == 1
    attached = run.finish(run.plan())
    assert not attached[-1].get("is_error"), attached
    assert len([c for c in run.calls() if c["kind"] == "cloud-send"]) == 1
    assert run.creates() == 1
    assert any("nothing was sent" in str(e) for e in attached)


def test_mixed_creation_failures_resume_only_matching_budget(tmp_path):
    run = CloudRun(tmp_path)
    run.provider(rate_limit_creates=1, busy_creates=2)
    # Session-refused state must survive the nested create's rate-limit lookup.
    run.board("save", {"failure": "session-refused", "attempt": 8})
    cfg = run.plan()
    assert run.interrupt(cfg)["failure"] == "rate-limit"
    result = run.finish(run.plan())
    retries = [e for e in result if e.get("type") == "board.retry"]
    assert [(e["failure"], e["attempt"]) for e in retries] == [("session-refused", 1)]
    assert not result[-1].get("is_error"), result
    assert run.creates() == 3
    assert len([c for c in run.calls() if c["kind"] == "cloud-send"]) == 1


def board_process():
    sys.path.insert(0, str(HERE))
    from board import cloud, config, retries, store
    from board.engines.base import RunContext
    from board.engines.cloud import Cloud

    action, payload = sys.argv[1], json.loads(sys.argv[2])
    assert config.DATA == Path(os.environ["BOARD_DATA"])
    t = store.state.setdefault("threads", {}).setdefault("T1", {
        "id": "T1", "title": "isolated creation", "engine": "claude", "cloud": True,
        "cloudProvider": "claude", "cloudRepos": ["https://github.com/o/r"], "cwd": "",
        "status": "working", "run": "idle",
    })
    if action == "save":
        with store.lock:
            r = retries.record(t, "relay", payload["failure"], payload["attempt"])
            r["relay"] = {"failure": payload["failure"], "attempt": payload["attempt"]}
        store.flush()
        print(json.dumps(t["retry"]))
    elif action == "session":
        t.update(cloudSid=payload["session"], cloudModel=cloud.model(t), cloudSessionEnv=cloud.env_id(t))
        store.flush()
        print(json.dumps(t))
    else:
        msg = {"attachSince": "2020-01-01T00:00:00Z"} if payload["resume"] else {}
        plan = Cloud().plan_run(RunContext("T1", t, msg, payload["run"], "say ready"))
        path = Path(plan.args[-1])
        cfg = json.loads(path.read_text())
        cfg["poll"] = .1
        path.write_text(json.dumps(cfg))
        print(json.dumps(str(path)))


if __name__ == "__main__":
    board_process()

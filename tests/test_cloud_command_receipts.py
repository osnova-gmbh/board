"""Native Codex cloud relays report the shell commands their remote agent runs, so a real push is the proof of a branch.

A stand-in `codex` program (a real process) runs real Git in its own "cloud workspace" checkout and pushes to a
disposable bare origin, printing the `codex exec --json` lines Codex prints: each command wrapped as
`/bin/bash -lc '...'` and carrying the remote workspace's cwd. The real codex_cloud_runner.py relays it; its output
becomes the thread's run log exactly as the board saves it; the board's unmodified ownership and landing code read
that log. GitHub is a loopback HTTP server, so the `/trunk merge` request is an observed request, not a stub's return.
"""
import datetime
import http.server
import json
import os
import shlex
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
from fixtures.continuity.stand_in import make_python_cli

from clean_pr_github import pr_text_answer

REPO = "org/repo"
SHA = "c" * 40


@pytest.fixture
def world(tmp_path, monkeypatch):
    # Store opens SQLite on import. Select a disposable database before importing Board.
    data = tmp_path / "data"
    monkeypatch.setenv("BOARD_DATA", str(data))
    for name in list(sys.modules):
        if name == "board" or name.startswith("board."):
            monkeypatch.delitem(sys.modules, name)
    from board import cloudmerge
    own, store = cloudmerge.ownbranches, cloudmerge.store
    config, policy = own.config, cloudmerge.policy
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(config, "LOGS", logs)
    monkeypatch.setattr(store, "DECISIONS_LOG", data / "decisions.jsonl")
    bare = tmp_path / "origin.git"
    gitconfig = tmp_path / "gitconfig"
    # Network-free transport for the production origin URL; repository-local config stays untouched.
    gitconfig.write_text(f'[url "{bare.as_posix()}"]\n\tinsteadOf = https://github.com/{REPO}.git\n')
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "Cloud", "GIT_AUTHOR_EMAIL": "cloud@example.test",
           "GIT_COMMITTER_NAME": "Cloud", "GIT_COMMITTER_EMAIL": "cloud@example.test"}
    for key, value in env.items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)

    def git(*args, cwd=None):
        return subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)

    git("init", "--bare", str(bare))
    seed = tmp_path / "seed"
    git("init", "-b", "staging", str(seed))
    git("commit", "--allow-empty", "-m", "base", cwd=seed)
    git("push", str(bare), "staging", cwd=seed)
    local = tmp_path / "pc-folder"                       # the thread's folder on the PC
    git("clone", f"https://github.com/{REPO}.git", str(local))
    return {"own": own, "store": store, "policy": policy, "cloudmerge": cloudmerge, "data": data, "logs": logs,
            "tmp": tmp_path, "env": env, "local": local, "bare": bare, "git": git}


def cloud_codex(world, name: str, commands: list[list[str]]) -> list[dict]:
    """Run the real relay over a stand-in Codex that executes `commands` with real Git in a remote workspace."""
    tmp = world["tmp"]
    workspace = tmp / f"workspace-{name}" / "org" / "repo"   # the remote agent's checkout, never the PC folder
    world["git"]("clone", f"https://github.com/{REPO}.git", str(workspace))
    script = tmp / f"codex-{name}.py"
    script.write_text(f"""import json, shlex, subprocess, sys
sys.stdin.read()
def say(event):
    print(json.dumps(event), flush=True)
say({{"type": "thread.started", "thread_id": "019f0000-0000-7000-8000-0000000000aa"}})
say({{"type": "turn.started"}})
for n, argv in enumerate({commands!r}):
    if argv[:2] == ["git", "push"]:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd={str(workspace)!r}, text=True).strip()
        argv[-1] = sha + ":refs/heads/" + argv[-1]
    shown = "/bin/bash -lc " + shlex.quote(shlex.join(argv))
    item = {{"id": f"item_{{n}}", "type": "command_execution", "command": shown, "cwd": {str(workspace)!r}}}
    say({{"type": "item.started", "item": {{**item, "status": "in_progress"}}}})
    done = subprocess.run(argv, cwd={str(workspace)!r}, capture_output=True, text=True)
    say({{"type": "item.completed", "item": {{**item, "aggregated_output": done.stdout + done.stderr,
         "exit_code": done.returncode, "status": "completed" if done.returncode == 0 else "failed"}}}})
say({{"type": "item.completed", "item": {{"id": "answer", "type": "agent_message", "text": "pushed"}}}})
say({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}})
""", encoding="utf-8")
    folder = tmp / f"run-{name}"
    folder.mkdir()
    cfg = {"codex": make_python_cli(folder / "bin", script, name="codex"), "cwd": str(world["local"]),
           "model": "gpt-6.1-sol", "text": "task", "stop_file": str(folder / "stop")}
    (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    out = subprocess.run([sys.executable, "-I", str(HERE / "codex_cloud_runner.py"), str(folder / "run.json")],
                         capture_output=True, text=True, env=world["env"], timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]


def save_run(world, tid: str, run: str, events: list[dict], provider="codex") -> None:
    """The board's own bookkeeping for a run: its log file and its launch row (thread, run, repository, folder)."""
    (world["logs"] / f"{tid}-{run}.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    with (world["data"] / "usage.jsonl").open("a", encoding="utf-8") as rows:
        at = datetime.datetime.fromisoformat("2026-12-19T00:00:00Z").timestamp()
        rows.write(json.dumps({"ev": "start", "thread": tid, "run": run, "repo": REPO, "cwd": str(world["local"]),
                               "where": "cloud", "engine": provider, "at": at - 5}) + "\n")
        rows.write(json.dumps({"ev": "end", "run": run, "end": at + 5, "outcome": "answered"}) + "\n")


def push(branch: str) -> list[list[str]]:
    return [["git", "switch", "-c", branch], ["git", "commit", "--allow-empty", "-m", "work"],
            ["git", "push", "-u", "origin", branch]]


@pytest.fixture
def github(world, monkeypatch):
    """A loopback GitHub answering the gh calls landing makes; every request it receives is kept."""
    policy, cloudmerge = world["policy"], world["cloudmerge"]
    policy_file = world["data"] / "policy.json"
    policy_file.write_text(json.dumps({"repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
    monkeypatch.setattr(policy, "POLICY_FILE", policy_file)
    monkeypatch.setattr(policy, "FORCED", None)
    monkeypatch.setattr(policy, "_cache", {})
    monkeypatch.delenv("BOARD_POLICY", raising=False)
    monkeypatch.setenv("BOARD_MERGE_QUEUE", "trunk")
    monkeypatch.setattr(policy, "PR_STATE", None)
    monkeypatch.setattr(policy, "PR_GREEN", None)
    state = {"pr": {}, "received": []}

    class GitHub(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["received"].append(args)
            info = state["pr"]
            if args[:2] == ["pr", "comment"]:
                info["comments"].append({"body": args[-1], "createdAt": "2026-12-19T00:00:00Z"})
                result = {}
            elif args[0] == "pr":
                result = info
            elif args[1] == "user":
                result = {"login": "owner"}
            elif f"repos/{REPO}/activity" in args:
                result = [state["activity"]]
            elif "/compare/" in args[1]:
                result = {"behind_by": 0}
            elif "/branches/" in args[1]:
                result = {"protected": False}
            elif pr_text_answer(args) is not None:
                result = pr_text_answer(args)
            elif "/commits?" in args[1]:
                result = [{"sha": info["headRefOid"], "author": {"login": "owner"}, "commit": {"message": "cloud work"}}]
            else:
                result = {"default_branch": "staging", "visibility": "public"}
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def transport(args, cwd):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}", data=json.dumps(args).encode(), method="POST")
        with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310 -- fixed loopback test server
            return json.load(response)

    monkeypatch.setattr(cloudmerge, "VIEW", transport)
    monkeypatch.setattr(policy, "_gh_json", transport)
    monkeypatch.setattr(cloudmerge, "RUN", lambda args, cwd: (0, json.dumps(transport(args, cwd))))
    yield state
    server.shutdown()
    worker.join(timeout=5)


def open_pr(github, branch: str, head=SHA) -> None:
    github["pr"].clear()
    github["activity"] = {"activity_type": "branch_creation", "actor": {"login": "owner"},
                          "ref": "refs/heads/" + branch, "after": head, "timestamp": "2026-12-19T00:00:00Z"}
    github["pr"].update({"state": "OPEN", "headRefName": branch, "headRefOid": head, "isCrossRepository": False,
                         "baseRefName": "staging", "createdAt": "2026-12-19T00:00:00Z", "author": {"login": "owner"},
                         "commits": [{"oid": head, "committedDate": "2026-12-19T00:00:00Z"}], "comments": [],
                         "statusCheckRollup": [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}]})


def cloud_thread(world, monkeypatch, tid: str) -> None:
    monkeypatch.setitem(world["store"].state["threads"], tid, {
        "cloud": True, "engine": "codex", "cloudProvider": "codex", "cwd": str(world["local"]),
        "created": "2026-12-01T00:00:00Z"})


def trunk_comments(github) -> list[list[str]]:
    return [a for a in github["received"] if a[:2] == ["pr", "comment"]]


def test_relay_reports_each_remote_command_bound_to_the_thread_folder(world):
    events = cloud_codex(world, "shape", push("feat/cloud-shape"))
    cloud = next(e for e in events if e["type"] == "board.cloud")
    # The flag stays what live provider streams showed: they may omit steps. Steps that do arrive are recorded.
    assert cloud["tool_events"] is False
    pushes = [e["item"] for e in events if e.get("item", {}).get("type") == "command_execution"
              and "push" in e["item"]["command"]]
    head = world["git"]("rev-parse", "feat/cloud-shape", cwd=world["bare"]).stdout.strip()
    assert [p["command"] for p in pushes] == [f"git push -u origin {head}:refs/heads/feat/cloud-shape"] * 2
    for record in pushes:
        assert "cwd" not in record
        assert Path(record["remote_cwd"]) == world["tmp"] / "workspace-shape" / REPO
        assert Path(record["remote_cwd"]).as_posix().endswith("org/repo")
    assert all(p["shell_command"].startswith("/bin/bash -lc ") for p in pushes)
    assert pushes[-1]["exit_code"] == 0
    # The push really reached the origin.
    assert "feat/cloud-shape" in world["git"]("branch", "--list", "feat/cloud-shape", cwd=world["bare"]).stdout


def test_recorded_cloud_push_grants_ownership_and_enters_trunk(world, github, monkeypatch):
    own, cm = world["own"], world["cloudmerge"]
    save_run(world, "TCODEX", "r1", cloud_codex(world, "own", push("feat/cloud-own")))
    cloud_thread(world, monkeypatch, "TCODEX")
    head = world["git"]("rev-parse", "feat/cloud-own", cwd=world["bare"]).stdout.strip()
    open_pr(github, "feat/cloud-own", head)
    cm.store.state["threads"]["TCODEX"]["reviewOk"] = {"quality": {"verdict": "approve",
        "src": [{"kind": "pr", "repo": REPO, "pr": 42, "head": head}]}}
    result = cm.request("TCODEX", REPO, 42, head)
    assert result["ok"] and result["queued"], result
    assert [c[-1] for c in trunk_comments(github)] == ["/trunk merge"]
    assert "Trunk Merge Queue" in cm.reply_text(REPO, 42, head, result, branch="staging")
    record = json.loads((world["data"] / "own-branches" / "TCODEX.json").read_text(encoding="utf-8"))
    assert "feat/cloud-own" in record["pushed"]
    assert record["attributions"][-1]["basis"] == "successful-origin-push"
    assert record["attributions"][-1]["command"] == f"git push -u origin {head}:refs/heads/feat/cloud-own"
    decisions = [json.loads(x) for x in (world["data"] / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {"cloud-branch-attributed", "cloud-merge-queued"} <= {d["decision"] for d in decisions}
    assert own.saved_push_evidence("TCODEX", REPO, "feat/cloud-own")["log"] == "TCODEX-r1.jsonl"


def test_pr_data_alone_never_grants_a_cloud_branch(world, github, monkeypatch):
    cm = world["cloudmerge"]
    # The branch exists on the origin, the PR is green, authored by the authenticated user and named after the thread,
    # but this thread's runs never pushed it.
    world["git"]("push", str(world["bare"]), "origin/staging:refs/heads/fix/tdata-named", cwd=world["local"])
    save_run(world, "TDATA", "r1", cloud_codex(world, "data", [["git", "status"]]))
    cloud_thread(world, monkeypatch, "TDATA")
    open_pr(github, "fix/tdata-named")
    result = cm.request("TDATA", REPO, 43, SHA)
    assert not result["ok"] and "saved successful origin-push evidence" in result["reason"]
    assert trunk_comments(github) == []
    assert not (world["data"] / "own-branches" / "TDATA.json").exists() or \
        "fix/tdata-named" not in json.loads((world["data"] / "own-branches" / "TDATA.json").read_text())["branches"]


def test_push_by_another_thread_is_refused(world, github, monkeypatch):
    cm, own = world["cloudmerge"], world["own"]
    save_run(world, "TOTHER", "r1", cloud_codex(world, "other", push("feat/cloud-other")))
    save_run(world, "TASKER", "r1", cloud_codex(world, "asker", [["git", "status"]]))
    cloud_thread(world, monkeypatch, "TOTHER")
    cloud_thread(world, monkeypatch, "TASKER")
    head = world["git"]("rev-parse", "feat/cloud-other", cwd=world["bare"]).stdout.strip()
    open_pr(github, "feat/cloud-other", head)
    refused = cm.request("TASKER", REPO, 44, head)
    assert not refused["ok"] and "saved successful origin-push evidence" in refused["reason"]
    assert trunk_comments(github) == []
    # The thread that pushed it owns it; once recorded, the other thread can't take it either.
    assert cm._native_owner("TOTHER", world["store"].state["threads"]["TOTHER"], REPO, 44, github["pr"], "staging")
    assert own.claimed_elsewhere("TASKER", "feat/cloud-other")
    again = cm.request("TASKER", REPO, 44, head)
    assert not again["ok"] and "not this thread's own" in again["reason"]
    assert trunk_comments(github) == []


def test_failed_remote_push_is_not_proof(world, github, monkeypatch):
    cm = world["cloudmerge"]
    # The origin refuses the push (a pre-receive hook), so Git exits non-zero in the cloud workspace.
    hook = world["bare"] / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
    hook.chmod(0o755)
    events = cloud_codex(world, "fail", push("feat/cloud-fail"))
    assert [e["item"]["exit_code"] for e in events if e["type"] == "item.completed"
            and "push" in e["item"].get("command", "")] != [0]
    save_run(world, "TFAIL", "r1", events)
    cloud_thread(world, monkeypatch, "TFAIL")
    open_pr(github, "feat/cloud-fail")
    refused = cm.request("TFAIL", REPO, 45, SHA)
    assert not refused["ok"] and "saved successful origin-push evidence" in refused["reason"]
    assert trunk_comments(github) == []


def test_compound_shell_line_is_not_proof(world, github, monkeypatch):
    cm = world["cloudmerge"]
    compound = ["bash", "-c", "git switch -c feat/cloud-compound && git push -u origin feat/cloud-compound"]
    save_run(world, "TCOMP", "r1", cloud_codex(world, "compound", [compound]))
    cloud_thread(world, monkeypatch, "TCOMP")
    open_pr(github, "feat/cloud-compound")
    refused = cm.request("TCOMP", REPO, 46, SHA)
    assert not refused["ok"] and "saved successful origin-push evidence" in refused["reason"]
    assert trunk_comments(github) == []


def test_a_single_quoted_command_round_trips_exactly(world):
    """The unwrapped command is what bash ran: quoting inside the wrapper survives."""
    sys.path.insert(0, str(HERE))
    import codex_cloud_runner as relay
    assert relay.inner_command("/bin/bash -lc 'git push -u origin feat/a'") == "git push -u origin feat/a"
    assert relay.inner_command(["bash", "-lc", "git push origin feat/b"]) == "git push origin feat/b"
    wrapped = "/bin/bash -lc " + shlex.quote("git commit -m 'it'\"'\"'s'")
    assert relay.inner_command(wrapped) == "git commit -m 'it'\"'\"'s'"
    # Not a plain wrapper: left exactly as reported.
    assert relay.inner_command("/bin/bash -lc 'a' extra") == "/bin/bash -lc 'a' extra"
    assert relay.inner_command("zsh -x -c 'git push'") == "zsh -x -c 'git push'"

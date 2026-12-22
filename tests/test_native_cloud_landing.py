"""A native cloud thread (Codex or Antigravity) lands its own pull request on a real saved push receipt, and only then.

Each provider's real relay (codex_cloud_runner.py, antigravity_cloud_runner.py) drives a stand-in provider program, a
real process that runs real Git in its own remote workspace and pushes to a disposable bare origin. The relay's output
is saved as the board saves a run log, with the board's launch row. The board's unmodified landing request then reads
that log; GitHub is a loopback HTTP server, so the `/trunk merge` comment is an observed request.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
from fixtures.continuity.stand_in import make_python_cli
import test_cloud_command_receipts as receipts
from test_cloud_command_receipts import REPO, cloud_codex, open_pr, save_run, trunk_comments

world, github = receipts.world, receipts.github      # the shared real-Git world and loopback GitHub fixtures

SID = "0d6c3a8e-6a8e-4c9e-9a51-2f8c5e1d7b10"


def antigravity(world, name: str, commands: list[list[str]], *, completions: dict[int, dict] | None = None) -> list[dict]:
    """Run the real Antigravity relay over a stand-in `agy acp` that runs `commands` with real Git remotely."""
    tmp = world["tmp"]
    workspace = tmp / f"agy-workspace-{name}" / "org" / "repo"
    world["git"]("clone", f"https://github.com/{REPO}.git", str(workspace))
    script = tmp / f"agy-{name}.py"
    script.write_text(f"""import json, shlex, subprocess, sys
assert sys.argv[1:3] == ["acp", "--stdio"], sys.argv
def send(value):
    print(json.dumps({{"jsonrpc": "2.0", **value}}), flush=True)
def update(body):
    send({{"method": "session/update", "params": {{"sessionId": {SID!r}, "update": body}}}})
for line in sys.stdin:
    r = json.loads(line)
    method = r.get("method")
    if method == "session/prompt":
        for n, argv in enumerate({commands!r}):
            call = f"call-{{n}}"
            update({{"sessionUpdate": "tool_call", "toolCallId": call, "status": "in_progress",
                     "rawInput": {{"CommandLine": shlex.join(argv), "Cwd": {str(workspace)!r}}}}})
            done = subprocess.run(argv, cwd={str(workspace)!r}, capture_output=True, text=True)
            end = {{"sessionUpdate": "tool_call_update", "toolCallId": call,
                    "status": "completed" if done.returncode == 0 else "failed",
                    "rawOutput": {{"exitCode": done.returncode, "output": done.stdout + done.stderr}}}}
            end.update({(completions or {})!r}.get(n, {{}}))
            update(end)
        update({{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "pushed"}}}})
        send({{"id": r["id"], "result": {{"stopReason": "end_turn"}}}})
    elif method == "session/load":
        send({{"id": r["id"], "result": {{"configOptions": []}}}})
    else:
        send({{"id": r["id"], "result": {{}}}})
""", encoding="utf-8")
    folder = tmp / f"agy-run-{name}"
    folder.mkdir()
    cfg = {"agy": make_python_cli(folder / "bin", script, name="agy"), "cwd": str(world["local"]), "session": SID,
           "model": "", "text": "task", "stop_file": str(folder / "stop")}
    (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    out = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "antigravity_cloud_runner.py"), str(folder / "run.json")],
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, env=world["env"], timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]


RELAYS = {"codex": cloud_codex, "antigravity": antigravity}


def thread(world, monkeypatch, tid: str, provider: str) -> None:
    monkeypatch.setitem(world["store"].state["threads"], tid, {
        "cloud": True, "engine": provider, "cloudProvider": provider, "cwd": str(world["local"]),
        "created": "2026-12-01T00:00:00Z"})


def approve(world, tid: str, pr_number: int, head: str) -> None:
    world["store"].state["threads"][tid]["reviewOk"] = {"quality": {"verdict": "approve",
        "src": [{"kind": "pr", "repo": REPO, "pr": pr_number, "head": head}]}}


def origin_head(world, branch: str) -> str:
    return world["git"]("rev-parse", "refs/heads/" + branch, cwd=world["bare"]).stdout.strip()


def work(branch: str) -> list[list[str]]:
    return [["git", "switch", "-c", branch], ["git", "commit", "--allow-empty", "-m", "work"],
            ["git", "push", "-u", "origin", branch]]


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
def test_native_thread_lands_its_own_pull_request_on_a_saved_push_receipt(world, github, monkeypatch, provider):
    tid, branch = f"T{provider.upper()}LAND", f"feat/{provider}-lands"
    save_run(world, tid, "r1", RELAYS[provider](world, provider, work(branch)), provider)
    thread(world, monkeypatch, tid, provider)
    head = origin_head(world, branch)
    open_pr(github, branch, head)       # GitHub's own record: the signed-in account pushed this head during the run
    approve(world, tid, 51, head)
    result = world["cloudmerge"].request(tid, REPO, 51, head)
    assert result["ok"] and result["queued"], result
    assert [c[-1] for c in trunk_comments(github)] == ["/trunk merge"]
    record = json.loads((world["data"] / "own-branches" / f"{tid}.json").read_text(encoding="utf-8"))
    assert record["attributions"][-1]["basis"] == "successful-origin-push"
    assert record["attributions"][-1]["head"] == head


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
def test_a_declared_push_without_a_receipt_cannot_land(world, github, monkeypatch, provider):
    """The branch is on the origin and the answer says it pushed, but no command of this thread's runs pushed it."""
    tid, branch = f"T{provider.upper()}DECL", f"feat/{provider}-declared"
    world["git"]("push", str(world["bare"]), "origin/staging:refs/heads/" + branch, cwd=world["local"])
    save_run(world, tid, "r1", RELAYS[provider](world, provider + "-decl", [["git", "status"]]), provider)
    thread(world, monkeypatch, tid, provider)
    head = origin_head(world, branch)
    open_pr(github, branch, head)       # even GitHub's record of a push by the same account does not make it this thread's
    approve(world, tid, 52, head)
    refused = world["cloudmerge"].request(tid, REPO, 52, head)
    assert not refused["ok"] and "saved successful origin-push evidence" in refused["reason"], refused
    assert trunk_comments(github) == []


def silent_codex(world, name: str, branch: str) -> list[dict]:
    """A native Codex stream as live Codex Cloud sends it: commentary and the answer, no command steps. The stand-in
    really pushes `branch` (one it chose itself) and declares the head in its answer."""
    tmp = world["tmp"]
    workspace = tmp / f"silent-{name}" / "org" / "repo"
    world["git"]("clone", f"https://github.com/{REPO}.git", str(workspace))
    script = tmp / f"silent-{name}.py"
    script.write_text(f"""import json, subprocess, sys
sys.stdin.read()
def git(*args):
    return subprocess.check_output(["git", *args], cwd={str(workspace)!r}, text=True).strip()
def say(event):
    print(json.dumps(event), flush=True)
say({{"type": "thread.started", "thread_id": "019f0000-0000-7000-8000-0000000000bb"}})
say({{"type": "turn.started"}})
git("switch", "-c", {branch!r})
git("commit", "--allow-empty", "-m", "work")
head = git("rev-parse", "HEAD")
git("push", "origin", head + ":refs/heads/" + {branch!r})
say({{"type": "item.completed", "item": {{"id": "answer", "type": "agent_message",
     "text": "Pushed {branch} at " + head + ". MERGE REQUEST: {REPO}#53 " + head}}}})
say({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}})
""", encoding="utf-8")
    folder = tmp / f"silent-run-{name}"
    folder.mkdir()
    cfg = {"codex": make_python_cli(folder / "bin", script, name="codex"), "cwd": str(world["local"]),
           "model": "gpt-6.1-sol", "text": "task", "stop_file": str(folder / "stop")}
    (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    out = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "codex_cloud_runner.py"), str(folder / "run.json")],
                         capture_output=True, text=True, env=world["env"], timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]


def test_a_self_chosen_branch_declared_in_the_answer_cannot_land(world, github, monkeypatch):
    """No command receipt and no branch the board assigned before launch: the answer's claim and GitHub's record of a
    push by the same account are a declaration, not this thread's receipt."""
    tid, branch = "TSILENT", "feat/self-chosen"
    events = silent_codex(world, "self", branch)
    assert not [e for e in events if e.get("item", {}).get("type") == "command_execution"]
    save_run(world, tid, "r1", events, "codex")
    thread(world, monkeypatch, tid, "codex")
    head = origin_head(world, branch)
    assert head in json.dumps(events)
    open_pr(github, branch, head)
    approve(world, tid, 53, head)
    refused = world["cloudmerge"].request(tid, REPO, 53, head)
    assert not refused["ok"] and "saved successful origin-push evidence" in refused["reason"], refused
    assert trunk_comments(github) == []
    assert branch not in world["own"].of(tid)

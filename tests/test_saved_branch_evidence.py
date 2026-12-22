"""Real Git creation/push receipts recover native ownership; declarations cannot."""
import os
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("BOARD_DATA", str(tmp_path / "data"))
    from board import cloudmerge
    own, store = cloudmerge.ownbranches, cloudmerge.store
    config = own.config
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)   # importing board above may already have made it (under BOARD_DATA)
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(config, "LOGS", logs)
    monkeypatch.setattr(store, "DECISIONS_LOG", data / "decisions.jsonl")
    repo = tmp_path / "checkout"
    bare = tmp_path / "origin.git"
    repo.mkdir()
    env = dict(os.environ)
    # Real Git uses a network-free transport mapping for this disposable mirror.
    # The origin name/URL and all shell commands are the production shapes.
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f'[url "{bare.as_posix()}"]\n\tinsteadOf = https://github.com/evidence/repo.git\n')
    env.update(GIT_CONFIG_GLOBAL=str(global_config), GIT_CONFIG_NOSYSTEM="1")

    def git(*args, cwd=repo, check=True):
        return subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, env=env,
                              capture_output=True, text=True, check=check)

    git("init", "--bare", str(bare))
    git("init", "-b", "main")
    git("config", "user.name", "Evidence test")
    git("config", "user.email", "evidence@example.test")
    git("remote", "add", "origin", "https://github.com/evidence/repo.git")
    (repo / "file").write_text("base\n")
    git("add", "file")
    git("commit", "-m", "base")
    head = git("rev-parse", "HEAD").stdout.strip()
    branch = "feature/without-thread-or-author-name"
    events = []

    def execute(*args, provider="codex"):
        if args[-3:] == ("push", "origin", branch):
            args = (*args[:-1], f"{head}:refs/heads/{branch}")
        iid = f"cmd{len(events)}"
        command = shlex.join(["git", *config.GIT_SAFE, *args])
        if provider == "claude":
            events.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": iid, "name": "Bash", "input": {"command": command}}]}})
        else:
            events.append({"type": "item.started", "item": {
                "id": iid, "type": "command_execution", "command": command, "cwd": str(repo)}})
        result = git(*args, check=False)
        if provider == "claude":
            events.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": iid,
                "is_error": result.returncode != 0, "content": result.stdout + result.stderr}]}})
        else:
            events.append({"type": "item.completed", "item": {"id": iid, "type": "command_execution",
                "command": command, "cwd": str(repo), "exit_code": result.returncode,
                "status": "completed" if result.returncode == 0 else "failed",
                "aggregated_output": result.stdout + result.stderr}})
        return result

    def save(tid="TEVIDENCE", run="run1", rows=None, stream=None):
        launch = {"ev": "start", "thread": tid, "run": run, "repo": "evidence/repo", "cwd": str(repo),
                  "at": 1767225600, "engine": "codex", "where": "cloud"}
        ledger = rows if rows is not None else [launch]
        (data / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in [
            *ledger, {"ev": "end", "run": run, "end": 1767225700}]))
        (logs / f"{tid}-{run}.jsonl").write_text("\n".join(json.dumps(e) for e in (stream if stream is not None else events)))
        return launch

    thread = {"cloud": True, "engine": "codex", "cwd": str(repo), "created": "2025-12-31T12:00:00Z"}
    info = {"headRefName": branch, "isCrossRepository": False, "headRefOid": head, "baseRefName": "main",
            "createdAt": "2026-01-01T00:01:00Z", "author": {"login": "owner"},
            "commits": [{"oid": head, "committedDate": "2026-01-01T00:00:02Z"}]}
    return own, data, logs, repo, bare, git, execute, events, save, thread, info


def verify(e, info=None, tid="TEVIDENCE"):
    own, *_, thread, original = e
    activity = {"timestamp": "2026-01-01T00:00:03Z", "ref": "refs/heads/" + original["headRefName"],
                "after": original["headRefOid"], "actor": {"login": "owner"}, "activity_type": "push"}
    return own.verify_cloud(tid, thread, "evidence/repo", 1, original if info is None else info, "owner",
                            activity=activity, target="main")


@pytest.mark.parametrize("provider", ["codex", "claude", "pi", "antigravity"])
def test_successful_real_creation_and_origin_push_recover_stale_record(evidence, provider):
    own, data, _, repo, bare, git, execute, events, save, _, info = evidence
    assert own.of("TEVIDENCE") == set()  # existing empty cache is the historical failure
    assert execute("switch", "-c", info["headRefName"], provider=provider).returncode == 0
    assert execute("push", "origin", info["headRefName"], provider=provider).returncode == 0
    head = git("rev-parse", "HEAD").stdout.strip()
    assert git("--git-dir", str(bare), "rev-parse", info["headRefName"]).stdout.strip() == head
    info["headRefOid"] = head
    save()
    assert verify(evidence)
    assert own.of("TEVIDENCE") == {info["headRefName"]}
    assert own.pushed_of("TEVIDENCE") == {info["headRefName"]}
    record = (data / "own-branches/TEVIDENCE.json")
    before = record.read_bytes()
    assert verify(evidence)
    assert record.read_bytes() == before  # replay is idempotent
    saved = json.loads(before)
    assert saved["attributions"][0]["basis"] == "successful-origin-push"
    assert saved["attributions"][0]["run"] == "run1"
    assert not own.saved_push_evidence("TOTHER", "evidence/repo", info["headRefName"])
    assert not own.saved_push_evidence("TEVIDENCE", "other/repo", info["headRefName"])
    assert len(events) == 4
    assert repo.is_dir()


@pytest.mark.parametrize("variant", ["no-start", "no-end", "failed", "mismatch", "repeated-start", "other-run",
    "other-thread", "other-repo", "backfilled", "guessed", "no-launch", "nested", "fork-pushurl", "fork-fetchurl", "wrong-cwd", "ambiguous-shell", "cross-turn", "cross-session"])
def test_incomplete_forged_and_cross_context_evidence_refuses(evidence, variant):
    own, data, logs, _, _, git, execute, events, save, _, info = evidence
    assert execute("switch", "-c", info["headRefName"]).returncode == 0
    assert execute("push", "origin", info["headRefName"]).returncode == 0
    stream = events[-2:]
    row = save()
    if variant == "no-start":
        stream = stream[1:]
    elif variant == "no-end":
        stream = stream[:1]
    elif variant == "failed":
        stream[-1]["item"]["exit_code"] = 1
    elif variant == "mismatch":
        stream[-1]["item"]["command"] = "git push origin someone-else"
    elif variant == "repeated-start":
        stream = [stream[0], *stream]
    elif variant == "other-run":
        (logs / "TEVIDENCE-run2.jsonl").write_text(json.dumps(stream[0]))
        stream = stream[1:]
    elif variant == "other-thread":
        row["thread"] = "TOTHER"
    elif variant == "other-repo":
        row["repo"] = "other/repo"
    elif variant == "backfilled":
        row["backfilled"] = True
    elif variant == "guessed":
        row["guessed"] = ["cwd"]
    elif variant == "no-launch":
        row = {}
    elif variant == "nested":
        stream = [{"type": "result", "result": json.dumps(stream)}]
    elif variant == "fork-pushurl":
        git("config", "remote.origin.pushurl", "https://github.com/fork/repo.git")
    elif variant == "fork-fetchurl":
        git("config", "--add", "remote.origin.url", "https://github.com/fork/repo.git")
    elif variant == "cross-turn":
        stream = [stream[0], {"type": "turn.completed"}, {"type": "turn.started"}, stream[1]]
    elif variant == "cross-session":
        stream = [stream[0], {"type": "board.cloud", "session": "other-session"}, stream[1]]
    elif variant == "ambiguous-shell":
        for event in stream:
            event["item"]["command"] += " 2>/dev/null"
    elif variant == "wrong-cwd":
        stream[0]["item"]["cwd"] = str(data)
        stream[1]["item"]["cwd"] = str(data)
    save(rows=[row], stream=stream)
    assert not verify(evidence)
    assert not own.has_record("TEVIDENCE")


def test_failed_real_push_and_creation_only_do_not_grant(evidence):
    own, _, _, _, _, _, execute, _, save, _, info = evidence
    assert execute("switch", "-c", info["headRefName"]).returncode == 0
    assert execute("push", "origin", "missing-source").returncode != 0
    save()
    assert not verify(evidence)
    assert not own.has_record("TEVIDENCE")


@pytest.mark.parametrize("branch", ["main", "master", "staging", "release/1", "prod", "production"])
def test_protected_branch_refuses_even_with_successful_git_push(evidence, branch):
    _, _, _, _, _, _, execute, _, save, _, info = evidence
    if branch != "main":
        assert execute("switch", "-c", branch).returncode == 0
    assert execute("push", "origin", branch).returncode == 0
    save()
    assert not verify(evidence, {**info, "headRefName": branch})


def test_existing_other_thread_claim_and_fork_refuse(evidence):
    own, data, _, _, _, _, execute, _, save, _, info = evidence
    execute("switch", "-c", info["headRefName"])
    execute("push", "origin", info["headRefName"])
    save()
    assert not verify(evidence, {**info, "isCrossRepository": True})
    folder = data / "own-branches"
    folder.mkdir()
    (folder / "TOTHER.json").write_text(json.dumps([info["headRefName"]]))
    assert not verify(evidence)
    assert not own.has_record("TEVIDENCE")


@pytest.mark.parametrize("mode", ["dry-run", "another-remote"])
def test_successful_dry_run_or_non_origin_push_does_not_grant(evidence, mode):
    _, _, _, _, bare, git, execute, _, save, _, info = evidence
    execute("switch", "-c", info["headRefName"])
    if mode == "dry-run":
        assert execute("push", "--dry-run", "origin", info["headRefName"]).returncode == 0
    else:
        git("remote", "add", "fork", str(bare))
        assert execute("push", "fork", info["headRefName"]).returncode == 0
    save()
    assert not verify(evidence)


def test_explicit_git_worktree_context_uses_the_same_repository(evidence):
    own, _, _, repo, _, git, execute, _, save, _, info = evidence
    worktree = repo.parent / "feature-worktree"
    git("worktree", "add", "-b", info["headRefName"], str(worktree))
    assert execute("-C", str(worktree), "push", "origin", info["headRefName"]).returncode == 0
    save()
    assert verify(evidence)
    assert own.pushed_of("TEVIDENCE") == {info["headRefName"]}


@pytest.mark.parametrize("conflict", ["repo", "cwd", "same-context"])
def test_launch_context_conflicts_fail_closed_but_duplicate_timestamps_do_not(evidence, conflict):
    _, data, _, _, _, _, execute, _, save, _, info = evidence
    execute("switch", "-c", info["headRefName"])
    execute("push", "origin", info["headRefName"])
    row = save()
    second = {**row, "at": 1234}
    if conflict == "repo":
        second["repo"] = "other/repo"
    elif conflict == "cwd":
        second["cwd"] = str(data)
    save(rows=[row, second])
    assert verify(evidence) is (conflict == "same-context")


def test_legacy_metadata_attribution_without_saved_receipt_is_not_evidence(evidence):
    _, data, _, _, _, _, _, _, save, _, info = evidence
    save(stream=[])
    folder = data / "own-branches"
    folder.mkdir()
    record = folder / "TEVIDENCE.json"
    old = {"branches": [info["headRefName"]], "pushed": [info["headRefName"]],
           "attributions": [{"basis": "authenticated-author", "branch": info["headRefName"]}]}
    record.write_text(json.dumps(old))
    before = record.read_bytes()
    assert not verify(evidence)
    assert record.read_bytes() == before


def test_corrupt_launch_encoding_fails_closed(evidence):
    own, data, _, _, _, _, execute, _, save, _, info = evidence
    execute("switch", "-c", info["headRefName"])
    execute("push", "origin", info["headRefName"])
    save()
    (data / "usage.jsonl").write_bytes(b"\xff\xfe")
    assert not verify(evidence)
    assert not own.has_record("TEVIDENCE")

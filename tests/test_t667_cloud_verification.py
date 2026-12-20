"""Durable cloud ownership and completion checks through real disk/function behavior."""
import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def board(tmp_path, monkeypatch):
    from board import cloudmerge
    # Other legacy suites reload board; use the modules currently attached to cloudmerge.
    ownbranches, store = cloudmerge.ownbranches, cloudmerge.store
    config = ownbranches.config
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "LOGS", tmp_path)
    monkeypatch.setattr(store, "DECISIONS_LOG", tmp_path / "decisions.jsonl")
    return ownbranches, store, importlib.import_module("board.textrules"), tmp_path


def facts():
    return {"headRefName": "fix/t667-cloud", "headRefOid": "a" * 40, "isCrossRepository": False,
            "createdAt": "2026-02-02T00:00:00Z", "author": {"login": "owner"},
            "commits": [{"committedDate": "2026-02-02T00:00:00Z", "oid": "a" * 40}]}


def test_pr_metadata_without_tool_events_never_grants_ownership(board):
    own, _store, _, data = board
    thread = {"cloud": True, "engine": "codex", "created": "2026-02-01T00:00:00Z"}
    assert own.of("T667") == frozenset()
    assert not own.verify_cloud("T667", thread, "org/repo", 12, facts(), "owner")
    assert own.of("T667") == frozenset()
    assert not (data / "decisions.jsonl").exists()


@pytest.mark.parametrize("change", [
    {"isCrossRepository": True}, {"isCrossRepository": None}, {"headRefName": "release2026"},
    {"headRefName": "main"}, {"createdAt": "2026-01-01T00:00:00Z"},
    {"commits": [{"committedDate": "2026-01-01T00:00:00Z"}]}, {"commits": []},
    {"headRefName": "someone-else", "author": {"login": "stranger"}},
])
def test_unsafe_cloud_attribution_refused(board, change):
    own, _, _, _ = board
    thread = {"cloud": True, "engine": "antigravity", "created": "2026-02-01T00:00:00Z"}
    assert not own.verify_cloud("T667", thread, "org/repo", 12, {**facts(), **change}, "owner")
    assert not own.of("T667")


def test_other_thread_claim_and_authenticated_author(board):
    own, _, _, data = board
    folder = data / "own-branches"
    folder.mkdir()
    (folder / "T1.json").write_text(json.dumps(["fix/t667-cloud"]))
    thread = {"cloud": True, "engine": "codex", "created": "2026-02-01T00:00:00Z"}
    assert not own.verify_cloud("T667", thread, "org/repo", 12, facts(), "owner")
    assert own.claimed_elsewhere("T667", "fix/t667-cloud")
    assert not own.verify_cloud("T667", thread, "org/repo", 12, {**facts(), "headRefName": "feature/new"}, "owner")


@pytest.mark.parametrize("admission", [
    "Neither merging nor a live queue trial was required, so the ownership refusal requires no further work here",
    "Live verification was skipped.", "The end-to-end trial is outside scope.", "Live tests were deferred.",
    "The real runtime check was deferred.", "Tests only use FakeRequest and stubbed handlers.",
    "The new tests are pure mocks.", "Coverage is solely source-text regex assertions.",
])
def test_goal_reached_cannot_hide_missing_verification(board, admission):
    _, _, rules, _ = board
    answer = "GOAL REACHED: yes\nLEFT: nothing\nNEEDS YOU: nothing\n" + admission
    assert rules.verification_gap(answer)
    assert rules.not_finished(answer)


def test_live_success_not_reopened(board):
    _, _, rules, _ = board
    for answer in (
        "Live queue trial passed. Real SQLite tests passed; all checks executed.",
        "The gate rejects pure mocks. Live HTTP behavior passed.",
        "Tests do not use only mocks: real git and HTTP checks passed.",
        "Live verification was not skipped.",
        "I never skipped the live queue trial.",
        "I never tested exclusively with mocks. Live HTTP passed.",
        "I tested with mocks and a real SQLite database.",
        "No live tests were deferred.",
        "Separately, the decision engine now refuses to mark a thread complete if it skipped a live trial or only has mock tests.",
        "The orchestrator rejects GOAL REACHED when a live queue trial was skipped.",
    ):
        assert not rules.verification_gap(answer), answer


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
def test_owned_cloud_pr_reaches_trunk_over_http(board, monkeypatch, provider):
    """Use a real git checkout and HTTP transport, retaining ownership/CI/queue logic."""
    import http.server
    import subprocess
    import threading
    import urllib.request
    from board import cloudmerge

    own, store, _, data = board
    policy = cloudmerge.policy
    repo = data / "repo"
    repo.mkdir()
    subprocess.run(["git", *own.config.GIT_SAFE, "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", *own.config.GIT_SAFE, "-C", str(repo), "remote", "add", "origin", "https://github.com/org/repo.git"],
                   check=True, capture_output=True)
    # Record real successful Git commands, using a local bare transport mirror.
    import os
    import shlex
    bare = data / "origin.git"
    global_config = data / "gitconfig"
    global_config.write_text(f'[url "{bare.as_posix()}"]\n\tinsteadOf = https://github.com/org/repo.git\n')
    environment = {**os.environ, "GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1"}
    events = []

    def git(*args):
        command = ["git", *own.config.GIT_SAFE, *args]
        iid = str(len(events))
        item = {"type": "command_execution", "id": iid, "command": shlex.join(command)}
        if provider == "codex":
            events.append({"type": "item.started", "item": item})
        else:
            events.append({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "name": "Bash", "id": iid, "input": {"command": item["command"]}}]}})
        result = subprocess.run(command, cwd=repo, env=environment, capture_output=True, text=True, check=True)
        if provider == "codex":
            events.append({"type": "item.completed", "item": {
                **item, "exit_code": result.returncode, "status": "completed"}})
        else:
            events.append({"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": iid, "is_error": result.returncode != 0}]}})
        return result.stdout.strip()

    git("init", "--bare", str(bare))
    git("config", "user.name", "Evidence test")
    git("config", "user.email", "evidence@example.test")
    git("commit", "--allow-empty", "-m", "base")
    git("switch", "-c", "fix/t667-cloud")
    git("push", "origin", "fix/t667-cloud")
    head = git("rev-parse", "HEAD")
    assert git("--git-dir", str(bare), "rev-parse", "refs/heads/fix/t667-cloud") == head
    (data / "usage.jsonl").write_text(json.dumps({"ev": "start", "thread": "T667", "run": "proof",
        "cwd": str(repo), "repo": "org/repo"}))
    policy_file = data / "policy.json"
    policy_file.write_text(json.dumps({"repo_rules": [{"repo": "org/repo", "allow": ["admin-merge"]}]}))
    monkeypatch.setattr(policy, "POLICY_FILE", policy_file)
    monkeypatch.setattr(policy, "FORCED", None)
    monkeypatch.setattr(policy, "_cache", {})
    monkeypatch.delenv("BOARD_POLICY", raising=False)
    monkeypatch.setenv("BOARD_MERGE_QUEUE", "trunk")
    monkeypatch.setattr(policy, "PR_STATE", None)
    monkeypatch.setattr(policy, "PR_GREEN", None)
    info = {**facts(), "headRefOid": head, "commits": [{**facts()["commits"][0], "oid": head}],
            "state": "OPEN", "baseRefName": "develop", "comments": [],
            "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}]}
    received = []

    class GitHub(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(args)
            if args[:2] == ["pr", "comment"]:
                info["comments"].append({"body": args[-1], "createdAt": "2026-02-03T00:00:00Z"})
                result = {}
            elif args[0] == "pr":
                result = info
            elif args[1] == "user":
                result = {"login": "owner"}
            elif "/compare/" in args[1]:
                result = {"behind_by": 0}
            else:
                result = {"default_branch": "develop"}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()

    def transport(args, cwd):
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}", data=json.dumps(args).encode(), method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 -- fixed loopback HTTP test server
            return json.load(response)

    monkeypatch.setattr(cloudmerge, "VIEW", transport)
    monkeypatch.setattr(policy, "_gh_json", transport)
    monkeypatch.setattr(cloudmerge, "RUN", lambda args, cwd: (0, json.dumps(transport(args, cwd))))
    thread = {"cloud": True, "engine": provider, "cloudToolEvents": False,
               "created": "2026-02-01T00:00:00Z", "cwd": str(repo)}
    monkeypatch.setitem(store.state["threads"], "T667", thread)
    try:
        moved = cloudmerge.request("T667", "org/repo", 12, "b" * 40)
        assert not moved["ok"] and "moved" in moved["reason"]
        assert not own.has_record("T667")
        store.state["threads"]["T667"]["reviewOk"] = {"quality": {"verdict": "approve",
            "src": [{"kind": "pr", "repo": "org/repo", "pr": 12, "head": head}]}}
        # A matching author, fresh PR, thread slug and launch row still lack a successful push receipt.
        missing = cloudmerge.request("T667", "org/repo", 12, head)
        assert not missing["ok"] and "no matching saved successful origin-push" in missing["reason"]
        assert not info["comments"] and not own.of("T667")
        (data / "T667-proof.jsonl").write_text("\n".join(json.dumps(e) for e in events))
        assert own.saved_push_evidence("T667", "org/repo", "fix/t667-cloud")["basis"] == "successful-origin-push"
        result = cloudmerge.request("T667", "org/repo", 12, head)
        assert result["ok"] and result["queued"]
        assert info["comments"][0]["body"] == "/trunk merge"
        assert "Trunk Merge Queue" in cloudmerge.reply_text("org/repo", 12, head, result)
        assert cloudmerge.request("T667", "org/repo", 12, head)["already"]
        info["createdAt"] = "2026-01-01T00:00:00Z"
        assert cloudmerge.request("T667", "org/repo", 12, head)["ok"]
        info["createdAt"] = facts()["createdAt"]
        assert len([a for a in received if a[:2] == ["pr", "comment"]]) == 1
        (data / "own-branches/T667.json").unlink()
        cloudmerge._attribute_references("T667", [("org/repo", 12)])
        assert own.of("T667") == {"fix/t667-cloud"}
        assert len([a for a in received if a[:2] == ["pr", "comment"]]) == 1
        for unsafe in ("main", "master", "staging", "production", "prod", "release2026"):
            info["headRefName"] = unsafe
            assert not cloudmerge.request("T667", "org/repo", 12, head)["ok"]
        info["headRefName"] = "fix/t667-cloud"
        (data / "own-branches/T667.json").unlink()
        info["createdAt"] = "2026-01-01T00:00:00Z"
        assert cloudmerge.request("T667", "org/repo", 12, head)["ok"]
        info["createdAt"] = facts()["createdAt"]
        (data / "own-branches/T9.json").write_text(json.dumps(["fix/t667-cloud"]))
        assert not cloudmerge.request("T667", "org/repo", 12, head)["ok"]
        (data / "own-branches/T9.json").unlink()
        info["baseRefName"] = "staging"
        assert not cloudmerge.request("T667", "org/repo", 12, head)["ok"]
        info["baseRefName"] = "develop"
        info["isCrossRepository"] = True
        assert not cloudmerge.request("T667", "org/repo", 12, head)["ok"]
    finally:
        server.shutdown()
        worker.join()
        server.server_close()

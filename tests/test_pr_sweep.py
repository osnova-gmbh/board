"""Run Board in an isolated process. Only the gh executable connects to a fixture server."""
import json
import os
import pathlib
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO = "osnova-gmbh/board"
OTHER = "osnova-gmbh/other"
GH = '''import json, os, pathlib, sys, urllib.request
args = sys.argv[1:]
cfg = pathlib.Path(".git/config")
if cfg.is_file() and "osnova-gmbh/other.git" in cfg.read_text(encoding="utf-8"):

    args.append("fixture-other")
with urllib.request.urlopen(os.environ["FIXTURES"], json.dumps(args).encode(), timeout=5) as response:
    if "-i" in args:
        print("HTTP/2.0 200 OK\\nETag: test\\n")
    print(response.read().decode())
'''


def pull(n, **fields):
    return {"number": n, "state": "OPEN", "headRefOid": str(n)*40, "headRefName": f"feature/{n}", "baseRefName": "main",
            "isDraft": False, "isCrossRepository": False, "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE",
            "updatedAt": "2025-01-01T00:00:00Z", "url": f"https://github.com/{REPO}/pull/{n}", "comments": [],
            "files": [{"path": "README.md", "additions": 1, "deletions": 0}], "additions": 1, "deletions": 0,
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "tests", "conclusion": "SUCCESS"}], **fields}


def test_standing_sweep(tmp_path):
    calls = []
    pulls = [pull(1, statusCheckRollup=[{"__typename": "CheckRun", "name": "lint", "conclusion": "FAILURE",
                                        "detailsUrl": f"https://github.com/{REPO}/actions/runs/99/job/7"}]),
             pull(2, mergeStateStatus="DIRTY"), pull(3, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"), pull(4, isDraft=True), pull(5, headRefName="exp/test"),
             pull(6, isCrossRepository=True), pull(7, statusCheckRollup=[]), pull(8, reviewDecision="CHANGES_REQUESTED"),
             pull(9, statusCheckRollup=[{"name": "trunk-merge", "conclusion": "FAILURE"}])]

    class GitHub(BaseHTTPRequestHandler):
        def do_POST(self):
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(args)
            data = {}
            other = OTHER in args or "fixture-other" in args
            direct = pull(3, url=f"https://github.com/{OTHER}/pull/3", mergeCommit={"oid": "c" * 40})
            if args[:2] == ["pr", "list"]:
                data = [direct] if other else pulls if REPO in args else []
            elif args[:2] == ["pr", "view"]:
                data = direct if other else pulls[int(args[2])-1]
            elif args[:2] == ["pr", "diff"]:
                data = "diff --git a/README.md b/README.md\n+++ b/README.md\n@@ -1 +1 @@\n+docs"
            elif args[:2] == ["pr", "comment"]:
                data = f"https://github.com/{REPO}/pull/3#issuecomment-42"
            elif args[0] == "run":
                data = "FAILED tests/test_lint.py" if "--log-failed" in args else {"jobs": [{"name": "lint", "conclusion": "failure"}]}
            elif f"repos/{OTHER}/branches/main" in args:
                data = {"protected": False}
            elif f"repos/{REPO}" in args or f"repos/{OTHER}" in args:
                data = {"default_branch": "main"}
            elif "/compare/" in str(args):
                data = {"behind_by": 0}
            elif "/files?" in str(args):
                data = [{"filename": "board/conflict.py"}]
            elif "/actions/runs?" in str(args):
                data = {"workflow_runs": []}
            self.send_response(200)
            self.end_headers()
            self.wfile.write((data if isinstance(data, str) else json.dumps(data)).encode())

    server = HTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        gh = tmp_path / "gh"
        gh.write_text("#!/usr/bin/env python\n" + GH)
        gh.chmod(0o755)
        (tmp_path / "gh.cmd").write_text(f'@"{sys.executable}" "{gh}" %*\n')
        policy = tmp_path / "policy.json"
        policy.write_text(json.dumps({"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
        env = dict(os.environ, BOARD_POLICY=str(policy), BOARD_DATA=str(tmp_path / "data"), BOARD_SETTINGS=str(tmp_path / "settings"),
                   EXCLUDED_CLIENT_REPOS="osnova-gmbh/client", FIXTURES=f"http://127.0.0.1:{server.server_port}",
                   PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
        subprocess.run([sys.executable, "-I", __file__], env=env, cwd=tmp_path, check=True, timeout=90)
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
    assert {a[a.index("-R")+1] for a in calls if a[:2] == ["pr", "list"]} == {
        REPO, OTHER, "osnova-gmbh/recent", "osnova-gmbh/active", "osnova-gmbh/recent-cloud"}
    for forbidden in ("client", "opera", "expired", "expired-cloud", "unused"):
        assert not any(f"osnova-gmbh/{forbidden}" in str(a) for a in calls)
    assert not any(a[0] == "api" and "orgs/" in str(a) for a in calls)
    assert [a for a in calls if a[:2] == ["pr", "comment"]] == [["pr", "comment", "3", "-R", REPO, "--body", "/trunk merge --direct"]]
    assert [a for a in calls if a[:2] == ["pr", "merge"]] == [
        ["pr", "merge", "3", "-R", OTHER, "--merge", "--match-head-commit", "3"*40, "fixture-other"]]


if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from board import ciwatch, config, quiet, store
    quiet.RESTARTING.set()  # Real admission, with external agent launches paused during restart.
    orch = {"id": "ORCH", "run": "idle"}
    store.state.update(threads={"ORCH": orch}, messages=[])
    for name in ("active", "client", "opera", "recent", "expired", "unused"):
        folder = pathlib.Path.cwd() / name
        folder.mkdir(parents=True)
        subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=folder, check=True)
        subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/osnova-gmbh/{name}.git"],
                       cwd=folder, check=True)
        if name == "unused":
            orch["cwd"] = str(folder)
            continue
        t = {"cwd": str(folder), "status": "working"}
        if name == "active":
            t["cloudRepos"] = [f"https://github.com/{OTHER}.git", "osnova-gmbh/client", "osnova-gmbh/opera"]
        if name in ("recent", "expired"):
            t.update(status="done", updated=store.now() if name == "recent" else "2020-01-01T00:00:00Z",
                     cloudRepos=[f"osnova-gmbh/{name}-cloud"])
        store.state["threads"][name] = t
    assert set(ciwatch.watched(store.ts(store.now()) + 8*86400)) == {REPO, OTHER, "osnova-gmbh/active"}
    config.SETTINGS_FILE.write_text('{"ci_watch":false}')
    ciwatch.run_watch(force=True)
    config.SETTINGS_FILE.write_text(json.dumps({"default_folder": orch["cwd"]}))
    orch["hold"] = {"by": "user"}
    ciwatch.run_watch(force=True)
    assert not store.state["messages"]
    del orch["hold"]
    ciwatch.run_watch(force=True)
    ciwatch.run_watch(force=True)
    messages = store.state["messages"]
    assert len(messages) == 4, messages
    assert "lint" in messages[0]["text"] and "FAILED tests/test_lint.py" in messages[0]["text"]
    assert "rebase" in messages[1]["text"] and "board/conflict.py" in messages[1]["text"]
    assert "stale" in messages[2]["text"] and "Trunk ejection" in messages[3]["text"]
    for msg in messages:
        t = store.state["threads"][msg["thread"]]
        assert t["cloud"] and t["cloudProvider"] == t["engine"] == "codex"
        assert "MERGE REQUEST:" in msg["text"]
    assert all("inactive" in item["line"] for item in ciwatch.open_items())
    # Stale local "queued" record without live Trunk check stops hiding ejection after pr_unqueued_minutes.
    stale_pr = pull(10, updatedAt="2025-01-01T00:00:00Z", statusCheckRollup=[
        {"__typename": "CheckRun", "name": "tests", "conclusion": "FAILURE", "startedAt": "2025-01-01T00:00:00Z"},
        {"__typename": "CheckRun", "name": "tests", "conclusion": "SUCCESS", "startedAt": "2025-01-01T00:05:00Z"},
    ])
    from board import pr_sweep
    reason, _ = pr_sweep.classify(stale_pr, store.ts("2025-01-01T00:20:00Z"), {"head": "10"*40, "state": "queued"})
    assert reason == "green and unqueued", reason

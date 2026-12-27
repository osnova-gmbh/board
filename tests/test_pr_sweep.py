"""Run Board in an isolated process. Only the gh executable connects to a fixture server."""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO = "osnova-gmbh/board"
OTHER = "osnova-gmbh/other"
# Keep the CLI fixture small: each invocation is a real process, so importing a full
# HTTP client fifty times dominates the sweep. The loopback server closes each HTTP/1.0
# response; read through EOF to preserve the complete body, including multiline diffs.
# The native _socket module avoids the high-level socket import tree.
# NUL separates argv entries losslessly (OS arguments cannot contain NUL), avoiding
# a JSON import in every client process. Server responses remain the real CLI text.
GH = r'''import _socket, os, sys
args = sys.argv[1:]
try:
    with open(".git/config", encoding="utf-8") as config:
        if "osnova-gmbh/other.git" in config.read():
            args.append("fixture-other")
except OSError:          # no .git/config: not a checkout, or a git worktree whose .git is a file
    pass
host, port = os.environ["FIXTURES"].removeprefix("http://").split(":")
body = "\0".join(args).encode("utf-8")
conn = _socket.socket()
try:
    conn.settimeout(5)
    conn.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1)
    conn.connect((host, int(port)))
    conn.sendall(b"POST / HTTP/1.0\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    chunks = []
    while chunk := conn.recv(65536):
        chunks.append(chunk)
finally:
    conn.close()
header, body = b"".join(chunks).split(b"\r\n\r\n", 1)
if header.split()[1] != b"200":
    raise RuntimeError(header.decode())
if "-i" in args:
    print("HTTP/2.0 200 OK\nETag: test\n")
print(body.decode())
'''


def _install_fake_gh(tmp_path):
    """Install a real CLI process without a shell or virtual-environment redirector on Windows."""
    # The fixture only uses the standard library; skip site initialization for every CLI call.
    script = tmp_path / "gh_cli.py"
    script.write_text(GH, encoding="utf-8")
    if os.name == "nt":
        import io
        import zipfile

        from distlib.scripts import ScriptMaker

        # This CLI only needs stdlib: launching the base interpreter skips the
        # Windows venv redirector. A native console launcher also avoids cmd.exe.
        interpreter = getattr(sys, "_base_executable", None) or sys.executable
        launcher = ScriptMaker(None, str(tmp_path))._get_launcher("t")
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as archive:
            archive.writestr("__main__.py", GH)
        (tmp_path / "gh.exe").write_bytes(launcher + f'#!"{interpreter}" -S\n'.encode() + body.getvalue())
    else:
        gh = tmp_path / "gh"
        gh.write_text("#!/usr/bin/env -S python -S\n" + GH, encoding="utf-8")
        gh.chmod(0o755)


def _scenario_process_options():
    if os.name != "nt":
        return {}
    # Share one hidden console across real Git children instead of allocating
    # a console for every program started by a console-less scenario process.
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": startup, "creationflags": subprocess.CREATE_NEW_CONSOLE}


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
        # Flush headers and body together; tiny loopback replies must not wait
        # for delayed ACKs between separate TCP writes on Windows.
        wbufsize = 65536
        disable_nagle_algorithm = True

        def do_POST(self):
            args = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8").split("\0")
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
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        _install_fake_gh(tmp_path)
        policy = tmp_path / "policy.json"
        policy.write_text(json.dumps({"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
        env = dict(os.environ, BOARD_POLICY=str(policy), BOARD_DATA=str(tmp_path / "data"), BOARD_SETTINGS=str(tmp_path / "settings"),
                   EXCLUDED_CLIENT_REPOS="osnova-gmbh/client", FIXTURES=f"http://127.0.0.1:{server.server_port}",
                   PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
        subprocess.run([sys.executable, "-I", __file__], env=env, cwd=tmp_path, check=True, timeout=90, **_scenario_process_options())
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
    decisions = [
        json.loads(line)
        for line in (tmp_path / "data" / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    requests = [d for d in decisions if d.get("decision") == "pr-merge-deferred" and d.get("pr") == 8]
    assert len(requests) == 1 and requests[0]["head"] == "8" * 40, requests
    assert "requested changes" in requests[0]["reason"]
    land_entries = [d for d in decisions if d.get("decision") in ("cloud-merge", "cloud-merge-queued")]
    assert land_entries and all(d.get("thread") == "BOARD" for d in land_entries), land_entries


def test_sweep_owned_idle_parked_checks_and_modes(tmp_path):
    calls = []
    protected_other = "osnova-gmbh/protected-other"
    pulls_by_repo = {
        REPO: [
            pull(11, headRefName="feat/idle-need", headRefOid="a" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(12, headRefName="feat/asking-user", headRefOid="b" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(13, headRefName="feat/done-thread", headRefOid="c" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(14, headRefName="feat/parked-outside", headRefOid="d" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(15, headRefName="feat/parked-user", headRefOid="e" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(16, headRefName="feat/parked-conflict", headRefOid="f" * 40, mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
            pull(17, headRefName="feat/checks-required-green", headRefOid="1" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(18, headRefName="feat/checks-required-skipped", headRefOid="2" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED",
                 statusCheckRollup=[{"__typename": "CheckRun", "name": "tests", "conclusion": "SKIPPED"}]),
            pull(91, headRefName="feat/claimed-skip", headRefOid="4" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
            pull(92, headRefName="feat/unclaimed-ok", headRefOid="5" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
        ],
        protected_other: [
            pull(21, url=f"https://github.com/{protected_other}/pull/21", headRefName="feat/direct-admin",
                 headRefOid="3" * 40, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED",
                 mergeCommit={"oid": "9" * 40}),
        ],
    }

    class GitHub(BaseHTTPRequestHandler):
        # Flush headers and body together; tiny loopback replies must not wait
        # for delayed ACKs between separate TCP writes on Windows.
        wbufsize = 65536
        disable_nagle_algorithm = True

        def do_POST(self):
            args = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8").split("\0")
            calls.append(args)
            repo = args[args.index("-R") + 1] if "-R" in args else (protected_other if "fixture-other" in args else REPO)
            data = {}
            if args[:2] == ["pr", "list"]:
                data = [p for p in pulls_by_repo.get(repo, []) if p["number"] < 90]
            elif args[:2] == ["pr", "view"]:
                num = int(args[2])
                data = next(p for p in pulls_by_repo[repo] if p["number"] == num)
            elif args[:2] == ["pr", "diff"]:
                data = "diff --git a/README.md b/README.md\n+++ b/README.md\n@@ -1 +1 @@\n+docs"
            elif args[:2] == ["pr", "comment"]:
                data = f"https://github.com/{repo}/pull/{args[2]}#issuecomment-77"
            elif args[:2] == ["pr", "merge"]:
                data = "merged"
            elif f"repos/{protected_other}/branches/main" in args:
                data = {"protected": True}
            elif f"repos/{REPO}/branches/main" in args:
                data = {"protected": True}
            elif f"repos/{REPO}" in args or f"repos/{protected_other}" in args:
                data = {"default_branch": "main"}
            elif "/compare/" in str(args):
                data = {"behind_by": 0}
            elif "/commits/main/check-runs" in str(args):
                data = {"total_count": 1, "check_runs": [{"name": "lint", "head_sha": "8" * 40, "conclusion": "success"}]}
            elif "/actions/runs?" in str(args):
                data = {"workflow_runs": []}
            self.send_response(200)
            self.end_headers()
            self.wfile.write((data if isinstance(data, str) else json.dumps(data)).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        _install_fake_gh(tmp_path)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(json.dumps({
            "own_orgs": ["osnova-gmbh"],
            "repo_rules": [
                {"repo": REPO, "allow": ["admin-merge"]},
                {"repo": protected_other, "allow": ["admin-merge"]},
            ],
        }))
        env = dict(
            os.environ,
            BOARD_POLICY=str(policy_file),
            BOARD_DATA=str(tmp_path / "data"),
            BOARD_SETTINGS=str(tmp_path / "settings"),
            FIXTURES=f"http://127.0.0.1:{server.server_port}",
            PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
            SWEEP_SCENARIO="owned_and_modes",
        )
        subprocess.run([sys.executable, "-I", __file__], env=env, cwd=tmp_path, check=True, timeout=90, **_scenario_process_options())
    finally:
        server.shutdown()
        worker.join()
        server.server_close()

    comments = [(a[2], a[4], a[-1]) for a in calls if a[:2] == ["pr", "comment"]]
    # Explicit merge_queue config for REPO ("trunk") posts `/trunk merge` (not `--direct`).
    # Queued PRs: #11 (idle need), #14 (parked outside), #17 (checks_required resolved by live green CI),
    # and #92 (unclaimed PR queued after #91 was skipped by claimed_elsewhere without consuming budget=1).
    # Skipped PRs: #12 (asks_user), #13 (done), #15 (parked on user), #16 (parked conflict), #18 (skipped-only checks), #91 (claimed elsewhere).
    assert sorted(comments) == [
        ("11", REPO, "/trunk merge"),
        ("14", REPO, "/trunk merge"),
        ("17", REPO, "/trunk merge"),
        ("92", REPO, "/trunk merge"),
    ], comments
    merges = [a for a in calls if a[:2] == ["pr", "merge"]]
    assert merges == [
        ["pr", "merge", "21", "-R", protected_other, "--admin", "--merge", "--match-head-commit", "3" * 40]
    ], merges


def test_pr_sweep_honors_configured_engine_escalates_drafts_and_redispatches_cloud_blocked(tmp_path):
    """PR recovery uses configured antigravity cloud, escalates stale/conflicting drafts,
    and re-dispatches non-draft PRs whose owner is stuck on an unresolved cloud guard."""
    pulls = [
        pull(51, headRefName="feat/cloud-blocked-conflict", headRefOid="a" * 40,
             mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
        pull(52, headRefName="feat/stale-draft", headRefOid="b" * 40,
             isDraft=True, mergeable="CONFLICTING", mergeStateStatus="DIRTY", updatedAt="2020-01-01T00:00:00Z"),
    ]

    class GitHub(BaseHTTPRequestHandler):
        # Flush headers and body together; tiny loopback replies must not wait
        # for delayed ACKs between separate TCP writes on Windows.
        wbufsize = 65536
        disable_nagle_algorithm = True

        def do_POST(self):
            args = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8").split("\0")
            data = {}
            if args[:2] == ["pr", "list"]:
                data = pulls
            elif args[:2] == ["pr", "view"]:
                num = int(args[2])
                data = next(p for p in pulls if p["number"] == num)
            elif f"repos/{REPO}" in args:
                data = {"default_branch": "main"}
            elif "/files?" in str(args):
                data = [{"filename": "board/pr_sweep.py"}]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        _install_fake_gh(tmp_path)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(json.dumps({"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
        env = dict(
            os.environ,
            BOARD_POLICY=str(policy_file),
            BOARD_DATA=str(tmp_path / "data"),
            BOARD_SETTINGS=str(tmp_path / "settings"),
            FIXTURES=f"http://127.0.0.1:{server.server_port}",
            PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
            SWEEP_SCENARIO="cloud_blocked_and_drafts",
            # The repair thread is a cloud thread that never starts agy, but its engine is chosen only if agy is on the PC
            # (a developer PC has it, a cloud sandbox doesn't): point the board at an existing program so both agree.
            BOARD_AGY=sys.executable,
        )
        subprocess.run([sys.executable, "-I", __file__], env=env, cwd=tmp_path, check=True, timeout=90, **_scenario_process_options())
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def _run_cloud_blocked_and_drafts_scenario():
    from board import agents, ciwatch, cloudturns, config, ownbranches, pr_sweep, quiet, store
    quiet.RESTARTING.set()
    board_dir = pathlib.Path.cwd() / "board-repo"
    board_dir.mkdir(parents=True)
    subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=board_dir, check=True)
    subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{REPO}.git"],
                   cwd=board_dir, check=True)
    config.SETTINGS_FILE.write_text(json.dumps({
        "ci_watch": True,
        "agents": "antigravity",
        "continuity": {"enabled": True, "order": {"work": ["antigravity", "codex", "claude"]}},
    }))
    # the scenario's engines are installed whatever this machine has (a cloud VM has no Antigravity CLI): the stub
    # stays for the whole scenario, so the repair thread is placed by settings, not by this PC's programs
    from board.engines import antigravity_cloud
    agents.engine_missing = lambda e: "" if e in ("antigravity", "claude") else "missing"
    antigravity_cloud.missing = lambda: ""
    assert pr_sweep._repair_engine() == ("antigravity", "antigravity")
    assert pr_sweep._repair_engine(exclude={"antigravity"})[0] == "claude"

    store.state.update(
        threads={
            "ORCH": {"id": "ORCH", "run": "idle"},
            "T_CODEX_STUCK": {
                "id": "T_CODEX_STUCK", "cwd": str(board_dir), "status": "need", "run": "idle",
                "cloud": True, "cloudProvider": "codex", "engine": "codex", "needs": cloudturns.WAIT,
            },
            "T_DRAFT_STUCK": {
                "id": "T_DRAFT_STUCK", "cwd": str(board_dir), "status": "need", "run": "idle",
                "cloud": True, "cloudProvider": "codex", "engine": "codex", "needs": cloudturns.WAIT,
            },
        },
        messages=[
            {"id": "m_q", "thread": "T_CODEX_STUCK", "state": "queued", "text": "retry", "at": store.now()},
        ],
    )
    ownbranches.record("T_CODEX_STUCK", "git checkout -b feat/cloud-blocked-conflict")
    ownbranches.record("T_DRAFT_STUCK", "git checkout -b feat/stale-draft")

    ciwatch.run_watch(force=True)
    # Conflicting non-draft PR owned by cloud-blocked codex thread spawns an antigravity repair thread.
    adopted = [t for t in store.state["threads"].values() if t.get("adoptedPr") == f"{REPO}#51"]
    assert len(adopted) == 1, adopted
    assert adopted[0]["cloud"] and adopted[0]["cloudProvider"] == adopted[0]["engine"] == "antigravity", adopted[0]
    assert not any(m["thread"] == "T_CODEX_STUCK" and m.get("repairPr") == 51 for m in store.state["messages"])

    # Both the cloud-blocked conflict AND the stale/conflicting draft emit deduplicated pr-recovery events.
    pending = (store.state.get("orchEvents") or {}).get("pending", [])
    ev_kinds = [(e.get("thread"), e.get("decision"), e.get("line")) for e in pending]
    assert any(th == "T_CODEX_STUCK" and k == "pr-recovery" and "#51" in det for th, k, det in ev_kinds), ev_kinds
    assert any(th == "T_DRAFT_STUCK" and k == "pr-recovery" and "#52" in det and "stale draft" in det
               for th, k, det in ev_kinds), ev_kinds
    before = len(pending)
    ciwatch.run_watch(force=True)
    assert len((store.state.get("orchEvents") or {}).get("pending", [])) == before, "duplicate pr-recovery event emitted"


def _run_owned_and_modes_scenario():
    from board import ciwatch, config, ownbranches, pr_recovery, pr_sweep, quiet, reviewgate, store
    quiet.RESTARTING.set()
    protected_other = "osnova-gmbh/protected-other"
    board_dir = pathlib.Path.cwd() / "board-repo"
    other_dir = pathlib.Path.cwd() / "protected-other"
    for folder, repo in ((board_dir, REPO), (other_dir, protected_other)):
        folder.mkdir(parents=True)
        subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=folder, check=True)
        subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{repo}.git"],
                       cwd=folder, check=True)
    # Explicit merge_queue mode "trunk" for REPO overrides BOARD_REPO's default "trunk-direct".
    config.SETTINGS_FILE.write_text(json.dumps({
        "ci_watch": True,
        "merge_queue": {"default": "direct", "repos": {REPO: "trunk"}},
    }))
    now_iso = store.now()
    store.state.update(
        threads={
            "ORCH": {"id": "ORCH", "run": "idle"},
            "T_IDLE": {"id": "T_IDLE", "cwd": str(board_dir), "status": "need", "run": "idle"},
            "T_ASK": {
                "id": "T_ASK", "cwd": str(board_dir), "status": "need", "run": "idle",
                "needs": "Should I ship this?",
                "lastDecision": {"kind": "ask-user", "at": now_iso, "run": "m_ask"},
            },
            "T_DONE": {"id": "T_DONE", "cwd": str(board_dir), "status": "done", "run": "idle", "updated": now_iso},
            "T_PARK_OUT": {
                "id": "T_PARK_OUT", "cwd": str(board_dir), "status": "need", "run": "idle",
                "parked": {"on": "outside", "why": "waiting for Trunk Merge Queue"},
            },
            "T_PARK_USER": {
                "id": "T_PARK_USER", "cwd": str(board_dir), "status": "need", "run": "idle",
                "parked": {"on": "user", "why": "waiting on user confirmation"},
            },
            "T_PARK_CONFLICT": {
                "id": "T_PARK_CONFLICT", "cwd": str(board_dir), "status": "need", "run": "idle",
                "adoptedPr": f"{REPO}#16", "cloud": True, "cloudProvider": "codex",
                "parked": {"on": "outside", "why": "waiting for Trunk Merge Queue"},
            },
            "T_CHECKS_OK": {"id": "T_CHECKS_OK", "cwd": str(board_dir), "status": "need", "run": "idle"},
            "T_CHECKS_SKIP": {"id": "T_CHECKS_SKIP", "cwd": str(board_dir), "status": "need", "run": "idle"},
            "T_DIRECT": {"id": "T_DIRECT", "cwd": str(other_dir), "status": "need", "run": "idle"},
        },
        messages=[
            {"id": "m_ask", "thread": "T_ASK", "state": "answered", "answeredAt": now_iso, "answer": "Question"},
            {"id": "m_ok", "thread": "T_CHECKS_OK", "state": "answered", "answeredAt": now_iso,
             "answer": "Pushed docs update. Checks are still running."},
            {"id": "m_skip", "thread": "T_CHECKS_SKIP", "state": "answered", "answeredAt": now_iso,
             "answer": "Pushed docs update. Checks are still running."},
        ],
    )
    for tid, branch in (
        ("T_IDLE", "feat/idle-need"),
        ("T_ASK", "feat/asking-user"),
        ("T_DONE", "feat/done-thread"),
        ("T_PARK_OUT", "feat/parked-outside"),
        ("T_PARK_USER", "feat/parked-user"),
        ("T_PARK_CONFLICT", "feat/parked-conflict"),
        ("T_CHECKS_OK", "feat/checks-required-green"),
        ("T_CHECKS_SKIP", "feat/checks-required-skipped"),
        ("T_DIRECT", "feat/direct-admin"),
    ):
        ownbranches.record(tid, f"git checkout -b {branch}")
    # Claim feat/claimed-skip under an unreferenced thread so claimed_elsewhere skips PR #91.
    ownbranches.record("T_OTHER_CLAIM", "git checkout -b feat/claimed-skip")

    # Confirm real reviewgate.gate() returns checks_required (no reviews due) before sweep runs.
    assert "checks_required" in reviewgate.gate("T_CHECKS_OK", store.state["threads"]["T_CHECKS_OK"])
    assert "checks_required" in reviewgate.gate("T_CHECKS_SKIP", store.state["threads"]["T_CHECKS_SKIP"])

    # Limit sweep to PRs 11..18 and 21 first via real ciwatch.run_watch (91/92 tested below with budget=1).
    orig_batch = pr_recovery.BATCH
    ciwatch.run_watch(force=True)

    steps = pr_sweep.next_steps()
    for number, owner, reason in ((12, "T_ASK", "user's answer"), (13, "T_DONE", "closed"),
                                  (15, "T_PARK_USER", "parked"), (18, "T_CHECKS_SKIP", "stale")):
        step = steps[f"{REPO}#{number}"]
        assert step["owner"] == owner and reason in step["next"], step
    assert steps[f"{protected_other}#21"]["next"] == "merged directly"
    assert "queued to merge" in steps[f"{REPO}#11"]["next"]
    # A green pull request whose owning thread is closed is stuck: the orchestrator hears of it once and the
    # deferred merge is logged, instead of a silent wait.
    closed_owner = steps[f"{REPO}#13"]
    assert closed_owner["stuck"] and closed_owner.get("deferred"), closed_owner
    alerts = [e for e in (store.state.get("orchEvents") or {}).get("pending", []) if f"{REPO}#13 " in e["line"]]
    assert [(e["thread"], e["decision"]) for e in alerts] == [("T_DONE", "pr-recovery")], alerts
    waits = [d for d in _decisions() if d.get("decision") == "pr-merge-deferred" and d.get("pr") == 13]
    assert len(waits) == 1 and waits[0]["thread"] == "T_DONE" and "closed" in waits[0]["reason"], waits

    # Verify parked conflicting thread was NOT auto-enqueued (allow_parked=False for repairs).
    assert not any(m["thread"] == "T_PARK_CONFLICT" for m in store.state["messages"]), store.state["messages"]

    # Now verify sweep budget=1 is NOT consumed when PR #91 is skipped via claimed_elsewhere, so PR #92 still queues.
    store.state["ciWatch"]["landed"].pop(f"{REPO}#92", None)
    pr_recovery.BATCH = 1
    try:
        prs = [
            {
                "number": 91, "branch": "feat/claimed-skip", "head": "4" * 40,
                "fork": False, "draft": False,
                "raw": pull(91, headRefName="feat/claimed-skip", headRefOid="4" * 40),
            },
            {
                "number": 92, "branch": "feat/unclaimed-ok", "head": "5" * 40,
                "fork": False, "draft": False,
                "raw": pull(92, headRefName="feat/unclaimed-ok", headRefOid="5" * 40),
            },
        ]
        w = {"cwd": str(board_dir), "branches": {}, "prs": {}, "sweep": True}
        pr_sweep.sweep(REPO, w, prs, store.ts("2025-01-02T00:00:00Z"))
    finally:
        pr_recovery.BATCH = orig_batch
    assert store.state["ciWatch"]["landed"].get(f"{REPO}#92") == "5" * 40


def _decisions():
    from board import store
    log = pathlib.Path(store.DECISIONS_LOG)
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()] if log.exists() else []


def _foreign_pull(updated):
    return pull(31, headRefName="feat/foreign-board", headRefOid="6" * 40, updatedAt=updated, additions=12, deletions=3,
                files=[{"path": "static/board.js", "additions": 12, "deletions": 3}])


def test_sweep_leaves_foreign_pull_requests_alone_and_reports_each_wait_once(tmp_path):
    """A green pull request no thread here owns, changed an hour ago and needing review, is left alone without an alert
    (a board elsewhere may own it). A wait that flips between two reasons on one head is told once and logged once per
    reason, in the sweep and in the watchdog's own call; a new head is told again. Every other way out names its
    reason too: an unreadable pull request, a conflict handed to its owner or not admitted, a repaired head waiting
    for its review, each wait of a green pull request, and a pull request listed without details."""
    updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    foreign = _foreign_pull(updated)

    def live(number):
        p = pull(number, headRefName=f"feat/wait-{number}", headRefOid=str(number % 10) * 40)
        variant_file = tmp_path / f"variant-{number}.txt"
        variant = variant_file.read_text(encoding="utf-8") if variant_file.exists() else ""
        if variant == "gone":
            return {}                                     # GitHub gave nothing back for it
        if variant.startswith("review"):
            p.update(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED")
        elif variant == "unknown":
            p.update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        elif variant == "conflict":
            p.update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        if variant.endswith("-new"):
            p["headRefOid"] = "9" * 40
        return p

    class GitHub(BaseHTTPRequestHandler):
        wbufsize = 65536
        disable_nagle_algorithm = True

        def do_POST(self):
            args = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8").split("\0")
            data = {}
            if args[:2] == ["pr", "view"]:
                data = foreign if args[2] == "31" else live(int(args[2]))
            elif args[:2] == ["pr", "diff"]:
                data = "diff --git a/static/board.js b/static/board.js\n+++ b/static/board.js\n@@ -1 +1 @@\n+const shown = true;"
            elif f"repos/{REPO}/branches/main" in args:
                data = {"protected": True}
            elif f"repos/{REPO}" in args:
                data = {"default_branch": "main"}
            self.send_response(200)
            self.end_headers()
            self.wfile.write((data if isinstance(data, str) else json.dumps(data)).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        _install_fake_gh(tmp_path)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(json.dumps({"own_orgs": ["osnova-gmbh"]}))
        env = dict(os.environ, BOARD_POLICY=str(policy_file), BOARD_DATA=str(tmp_path / "data"),
                   BOARD_SETTINGS=str(tmp_path / "settings"), FIXTURES=f"http://127.0.0.1:{server.server_port}",
                   PATH=str(tmp_path) + os.pathsep + os.environ["PATH"], SWEEP_SCENARIO="waits_once",
                   SWEEP_FOREIGN_UPDATED=updated)
        subprocess.run([sys.executable, "-I", __file__], env=env, cwd=tmp_path, check=True, timeout=120,
                       **_scenario_process_options())
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def _run_waits_once_scenario():
    from board import ciwatch, config, events, pr_recovery, pr_sweep, quiet, store
    quiet.RESTARTING.set()
    board_dir = pathlib.Path.cwd() / "board-repo"
    board_dir.mkdir(parents=True)
    subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=board_dir, check=True)
    subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{REPO}.git"],
                   cwd=board_dir, check=True)
    # Direct landing without an admin-merge rule: a required review or the missing rule is the user's (a stuck step).
    config.SETTINGS_FILE.write_text(json.dumps({"ci_watch": True, "target_branches": {REPO: "main"},
                                                "merge_queue": {"default": "direct", "repos": {REPO: "direct"}}}))
    store.state.update(threads={"ORCH": {"id": "ORCH", "run": "idle"},
                                **{tid: {"id": tid, "cwd": str(board_dir), "status": "need", "run": "idle"}
                                   for tid in ("T_FLAP", "T_WATCH", "T_RULE", "T_FIX", "T_BUSY", "T_ADOPT")}}, messages=[])
    store.state["threads"]["T_BUSY"]["run"] = "running"            # its run goes on: a repair waits for its end
    store.state["threads"]["T_ADOPT"]["adoptedPr"] = f"{REPO}#38"   # it repaired #38: that head needs its review
    pr_recovery.BATCH = 5                                 # every pull request of a look is acted on
    w = {"cwd": str(board_dir), "branches": {"feat/wait-32": "T_FLAP", "feat/wait-34": "T_RULE"}, "prs": {}, "sweep": True}
    told = []

    def look(variant, head="2" * 40, foreign_updated=""):
        (pathlib.Path.cwd() / "variant-32.txt").write_text(variant, encoding="utf-8")
        raws = [_foreign_pull(foreign_updated or os.environ["SWEEP_FOREIGN_UPDATED"]),
                pull(32, headRefName="feat/wait-32", headRefOid=head),
                pull(34, headRefName="feat/wait-34", headRefOid="4" * 40)]
        prs = [{"number": p["number"], "branch": p["headRefName"], "head": p["headRefOid"], "fork": False,
                "draft": False, "url": p["url"], "raw": p} for p in raws]
        pr_sweep.sweep(REPO, w, prs, time.time())
        pending = events.events_box()["pending"]
        told.extend(e["line"] for e in pending)          # what the orchestrator was told; it takes them as they come
        pending.clear()
        return pr_sweep.next_steps()

    def alerts(number):
        return [line for line in told if line.startswith(f"{REPO}#{number} ")]

    def waits(number):
        return [d["reason"] for d in _decisions() if d.get("decision") == "pr-merge-deferred" and d.get("pr") == number]

    steps = look("review")
    foreign = steps[f"{REPO}#31"]
    assert not foreign["stuck"] and not foreign["owner"], foreign
    assert "left alone" in foreign["next"] and "another board" in foreign["next"], foreign
    assert f"{REPO}#31" not in {item["key"] for item in ciwatch.open_items()}, ciwatch.open_items()
    assert steps[f"{REPO}#34"]["stuck"] and "admin-merge rule" in steps[f"{REPO}#34"]["next"], steps[f"{REPO}#34"]
    review, unknown = "review approval is required before direct merge", "mergeability is not confirmed"
    for variant in ("unknown", "review", "unknown", "review"):
        step = look(variant)[f"{REPO}#32"]
        assert (review if variant == "review" else unknown) in step["next"], step
        assert step["stuck"] == (variant == "review"), step
    # Hours later the same head is still left alone for the same reason, now with a newer hour count: that is no new
    # decision (checked below: one deferral and one skipped repair for #31).
    later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 3600))
    assert "changed 3 h ago" in look("review", foreign_updated=later)[f"{REPO}#31"]["next"]
    assert not alerts(31), told
    assert len(alerts(32)) == 1 and review in alerts(32)[0], told
    assert len(alerts(34)) == 1, told
    assert len(waits(31)) == 1 and "another board" in waits(31)[0], waits(31)
    assert len(waits(32)) == 2 and any(review in r for r in waits(32)) and any(unknown in r for r in waits(32)), waits(32)
    held = [d for d in _decisions() if d.get("decision") == "pr-repair-skipped" and f"{REPO}#31" in d.get("reason", "")]
    assert len(held) == 1, held
    # A new head is a new state of the pull request: told and logged again.
    step = look("review-new", head="9" * 40)[f"{REPO}#32"]
    assert step["stuck"] and step["head"] == "9" * 40, step
    assert len(alerts(32)) == 2 and len(waits(32)) == 3, (told, waits(32))
    # The watchdog's own call has no sweep ledger: its deferred merges are logged once per head and reason too.
    pr33 = pull(33, headRefName="feat/wait-33", headRefOid="3" * 40)
    for variant in ("review", "unknown", "review", "unknown"):
        (pathlib.Path.cwd() / "variant-33.txt").write_text(variant, encoding="utf-8")
        assert pr_sweep.queue(REPO, str(board_dir), pr33, "T_WATCH") is False
    assert len(waits(33)) == 2 and any(review in r for r in waits(33)) and any(unknown in r for r in waits(33)), waits(33)
    # GitHub gives nothing back for the pull request: the watchdog logs that it retries.
    (pathlib.Path.cwd() / "variant-33.txt").write_text("gone", encoding="utf-8")
    assert pr_sweep.queue(REPO, str(board_dir), pr33, "T_WATCH") is False
    assert len(waits(33)) == 3 and "could not read the current pull request, the sweep will retry" in waits(33), waits(33)

    def logged(number):
        return [(d["thread"], d["reason"]) for d in _decisions()
                if d.get("decision") == "pr-merge-deferred" and d.get("pr") == number]

    # A conflict found at landing goes to its idle owner as a repair; a busy owner's repair is not admitted, which is
    # logged as a retry (not stuck), and nothing is queued for it.
    for number, tid in ((39, "T_FIX"), (37, "T_BUSY")):
        (pathlib.Path.cwd() / f"variant-{number}.txt").write_text("conflict", encoding="utf-8")
        p = pull(number, headRefName=f"feat/wait-{number}", headRefOid=str(number % 10) * 40)
        assert pr_sweep.queue(REPO, str(board_dir), p, tid) is False
    assert logged(39) == [("T_FIX", "merge conflict: T_FIX owns the repair")], logged(39)
    repairs = [m for m in store.state["messages"] if m["thread"] == "T_FIX"]
    assert len(repairs) == 1 and repairs[0]["text"].startswith(f"Repair https://github.com/{REPO}/pull/39 (merge conflict)"), repairs
    assert logged(37) == [("T_BUSY", "merge conflict: no repair was admitted, the sweep will retry")], logged(37)
    assert not any(m["thread"] == "T_BUSY" for m in store.state["messages"]), store.state["messages"]
    # In the sweep's own ledger the same wait is a retry, not a stuck item for the orchestrator.
    ledger: dict = {}
    assert pr_sweep.queue(REPO, str(board_dir), pull(37, headRefName="feat/wait-37", headRefOid="7" * 40), "T_BUSY", steps=ledger) is False
    assert ledger == {f"{REPO}#37": {"owner": "T_BUSY", "next": "merge conflict: no repair was admitted, the sweep will retry",
                                     "stuck": False, "deferred": True}}, ledger
    # A head its thread repaired waits for an independent review: the review is queued once and the wait is logged.
    pr38 = pull(38, headRefName="feat/wait-38", headRefOid="8" * 40)
    for _ in range(2):
        assert pr_sweep.queue(REPO, str(board_dir), pr38, "T_ADOPT") is False
    assert logged(38) == [("T_ADOPT", "waiting for independent quality approval on this head")], logged(38)
    reviews = [m for m in store.state["messages"] if m.get("review") == "quality" and m.get("recoveryPr") == 38]
    assert [(m["thread"], m["recoveryHead"]) for m in reviews] == [("T_ADOPT", "8" * 40)], reviews

    # Each wait of a green pull request has its own reason.
    now = time.time()
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    head35 = "7" * 40
    for fields, tracked, wait in (
            ({}, {}, "green, waiting for the configured delay after the latest update or check"),
            ({"mergeable": None}, {}, "green but merge eligibility is unconfirmed, the sweep will retry"),
            ({"statusCheckRollup": []}, {}, "waiting for its checks, the sweep acts again if they stall"),
            ({"autoMergeRequest": {"enabledAt": fresh}}, {}, "automatic merge is already enabled"),
            ({}, {"head": head35, "state": "queued"}, "already in the merge queue, the sweep watches for ejection")):
        reason, _age, why = pr_sweep._classification(pull(35, headRefOid=head35, updatedAt=fresh, **fields), now, tracked)
        assert (reason, why) == ("", wait), (fields, tracked, reason, why)

    # A pull request listed without its details keeps its owner and a retry step.
    w["branches"]["feat/wait-36"] = "T_FLAP"
    pr_sweep.sweep(REPO, w, [{"number": 36, "branch": "feat/wait-36", "head": "6" * 40, "fork": False, "draft": False,
                              "url": f"https://github.com/{REPO}/pull/36", "raw": None}], time.time())
    step = pr_sweep.next_steps()[f"{REPO}#36"]
    assert step["owner"] == "T_FLAP" and not step["stuck"], step
    assert step["next"] == "missing pull request details, the sweep will retry", step


if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from tests.claim_github import install
    install()
    if os.environ.get("SWEEP_SCENARIO") == "owned_and_modes":
        _run_owned_and_modes_scenario()
        sys.exit(0)
    if os.environ.get("SWEEP_SCENARIO") == "waits_once":
        _run_waits_once_scenario()
        sys.exit(0)
    if os.environ.get("SWEEP_SCENARIO") == "cloud_blocked_and_drafts":
        _run_cloud_blocked_and_drafts_scenario()
        sys.exit(0)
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
    config.SETTINGS_FILE.write_text(json.dumps({"default_folder": orch["cwd"], "target_branches": {REPO: "main"}}))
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

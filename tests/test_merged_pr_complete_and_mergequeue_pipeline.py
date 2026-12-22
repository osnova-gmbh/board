"""Real behavioral end-to-end tests for merged-PR completion/Accept and watchdog/Trunk merge queue reconciliation.

Exercises isolated Board processes, real SQLite stores, real Git repositories, real HTTP endpoints
(/api/state, /api/status, /api/accept-done, /webhooks/trunk), and real executable `gh` CLI shims
backed by a local HTTP fixture server (zero mocks).
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import re
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "osnova-gmbh/board"


def _init_git_repo(repo_dir: pathlib.Path, remote_url: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_dir, check=True, timeout=15)
    subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=repo_dir, check=True, timeout=15)


def _make_gh_http_shim(bin_dir: pathlib.Path) -> pathlib.Path:
    """Create a real executable `gh` CLI shim that posts argv to the local FIXTURES HTTP server."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    helper = bin_dir / "gh_http_fixture.py"
    helper.write_text(
        textwrap.dedent(
            """\
            import json, os, sys, urllib.request

            args = sys.argv[1:]
            req = urllib.request.Request(
                os.environ["FIXTURES"],
                data=json.dumps(args).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if "-i" in args:
                    print("HTTP/2.0 200 OK\\nETag: fixture\\n")
                print(resp.read().decode("utf-8"))
            """
        ),
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = bin_dir / "gh.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" -I "{helper}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = bin_dir / "gh"
    wrapper.write_text(
        f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(helper)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def _run_isolated(
    data: pathlib.Path,
    code: str,
    *,
    extra_env: dict[str, str] | None = None,
    settings: dict[str, object] | None = None,
    policy_data: dict[str, object] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    data.mkdir(parents=True, exist_ok=True)
    cfg = data / "board-settings.json"
    cfg.write_text(json.dumps(settings or {}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(
        BOARD_DATA=str(data),
        BOARD_SETTINGS=str(cfg),
        BOARD_CANARY="0",
        BOARD_NO_BROWSER="1",
    )
    if policy_data is not None:
        pol_path = data / "policy.json"
        pol_path.write_text(json.dumps(policy_data), encoding="utf-8")
        env["BOARD_POLICY"] = str(pol_path)
    if extra_env:
        env.update(extra_env)
    script = f"import sys; sys.path.insert(0, {str(ROOT)!r})\n" + textwrap.dedent(code)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    assert proc.returncode == 0, f"isolated run failed ({proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc


def test_merged_pr_binds_pr_sets_complete_clears_stale_continue_and_enables_accept_all(tmp_path: pathlib.Path) -> None:
    """Merged PRs (via Trunk webhook or GitHub reconciliation) and lastDecision.kind=='complete' threads bind t['pr'],
    set complete=True, strip stale Continue options, respect LEFT and manual reopen guards, and close via /api/accept-done."""
    repo_dir = tmp_path / "board-repo"
    bin_dir = tmp_path / "bin"
    _init_git_repo(repo_dir, f"https://github.com/{REPO}.git")
    _make_gh_http_shim(bin_dir)

    gh_pulls = {
        902: {
            "number": 902,
            "state": "MERGED",
            "headRefName": "feat/gh-merged",
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "isCrossRepository": False,
            "isDraft": False,
            "mergeable": "UNKNOWN",
            "mergeStateStatus": "UNKNOWN",
            "updatedAt": "2026-12-16T10:00:00Z",
            "createdAt": "2026-12-16T09:00:00Z",
            "mergedAt": "2026-12-16T10:05:00Z",
            "mergeCommit": {"oid": "b" * 40},
            "url": f"https://github.com/{REPO}/pull/902",
            "comments": [],
            "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}],
        },
        903: {
            "number": 903,
            "state": "MERGED",
            "headRefName": "feat/still-has-left",
            "headRefOid": "c" * 40,
            "baseRefName": "main",
            "isCrossRepository": False,
            "isDraft": False,
            "mergeable": "UNKNOWN",
            "mergeStateStatus": "UNKNOWN",
            "updatedAt": "2026-12-16T10:00:00Z",
            "createdAt": "2026-12-16T09:00:00Z",
            "mergedAt": "2026-12-16T10:06:00Z",
            "mergeCommit": {"oid": "d" * 40},
            "url": f"https://github.com/{REPO}/pull/903",
            "comments": [],
            "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}],
        },
    }

    class FixtureGitHub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data: object = {}
            if args[:2] == ["api", "rate_limit"]:
                data = {"resources": {"core": {"remaining": 4900, "limit": 5000, "reset": 9999999999},
                                      "graphql": {"remaining": 4900, "limit": 5000, "reset": 9999999999}}}
            elif args[:2] == ["pr", "view"]:
                data = gh_pulls.get(int(args[2]), {})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode("utf-8"))

        def log_message(self, *_args: object) -> None:
            pass

    gh_server = HTTPServer(("127.0.0.1", 0), FixtureGitHub)
    gh_thread = threading.Thread(target=gh_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    gh_thread.start()
    try:
        _run_isolated(
            tmp_path / "data",
            """
            import json, os, threading, time, urllib.request
            from board import app, ownbranches, store, trunk_webhooks, watchdog, web

            repo = "osnova-gmbh/board"
            repo_dir = os.environ["TEST_REPO_DIR"]
            secret = "whsec_dGVzdHNlY3JldGtleWZvcnRydW5rd2ViaG9vazAxMjM="
            old_iso = "2026-12-16T09:00:00Z"
            now_s = time.time()

            stale_opts = [
                {"label": "continue", "text": "Continue where you stopped", "rec": True},
                {"label": "retry", "text": "Retry blocked step", "rec": False},
                {"label": "run smoke check", "text": "Run optional smoke check", "rec": False},
            ]

            store.state.clear()
            store.state.update(
                threads={
                    "ORCH": {"id": "ORCH", "title": "orch", "status": "done", "run": "idle", "driver": "board"},
                    "T_TRUNK": {
                        "id": "T_TRUNK", "title": "merged via trunk webhook", "cwd": repo_dir, "driver": "board",
                        "status": "need", "run": "idle", "complete": False, "updated": old_iso,
                        "left": "Wait for PR #901 to merge",
                        "options": list(stale_opts),
                        "trunkQueue": {"repo": repo, "pr": 901, "ref": f"{repo}#901", "branch": "feat/trunk-merged",
                                       "head": "1" * 40, "state": "queued", "updatedAt": old_iso},
                        "parked": {"on": "outside", "why": trunk_webhooks.TRUNK_PARK_WHY, "note": "Queued in Trunk"},
                    },
                    "T_GH": {
                        "id": "T_GH", "title": "merged on github without pr field", "cwd": repo_dir, "driver": "board",
                        "status": "need", "run": "idle", "complete": False, "updated": old_iso,
                        "done": f"Opened https://github.com/{repo}/pull/902",
                        "left": "nothing",
                        "options": list(stale_opts),
                    },
                    "T_LASTDEC": {
                        "id": "T_LASTDEC", "title": "lastDecision complete with complete=False", "cwd": repo_dir,
                        "driver": "board", "status": "need", "run": "idle", "complete": False, "updated": old_iso,
                        "left": "nothing",
                        "options": list(stale_opts),
                        "lastDecision": {"kind": "complete", "words": "complete", "short": "done",
                                         "reason": "goal reached", "at": old_iso, "run": "m-ld"},
                    },
                    "T_REAL_LEFT": {
                        "id": "T_REAL_LEFT", "title": "merged intermediate pr with real left work", "cwd": repo_dir,
                        "driver": "board", "status": "need", "run": "idle", "complete": False, "updated": old_iso,
                        "done": f"Opened https://github.com/{repo}/pull/903",
                        "left": "Implement phase 2 migration and update deployment docs",
                        "options": [{"label": "continue", "text": "Finish phase 2", "rec": True}],
                    },
                    "T_REOPENED": {
                        "id": "T_REOPENED", "title": "reopened by user", "cwd": repo_dir, "driver": "board",
                        "status": "done", "run": "idle", "complete": False, "updated": old_iso,
                        "left": "nothing",
                        "lastDecision": {"kind": "complete", "words": "complete", "short": "done",
                                         "reason": "goal reached", "at": old_iso, "run": "m-re"},
                    },
                },
                messages=[
                    {"id": "m-gh", "thread": "T_GH", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                     "answer": f"Opened https://github.com/{repo}/pull/902\\nDONE: fixed\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"},
                    {"id": "m-ld", "thread": "T_LASTDEC", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                     "answer": "All tests pass (10 passed).\\nDONE: fixed\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"},
                    {"id": "m-left", "thread": "T_REAL_LEFT", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                     "answer": f"Opened https://github.com/{repo}/pull/903\\nDONE: phase 1\\nLEFT: Implement phase 2 migration\\nNEEDS YOU: nothing\\nGOAL REACHED: no"},
                    {"id": "m-re", "thread": "T_REOPENED", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                     "answer": "Done.\\nDONE: fixed\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"},
                ],
                permissions=[],
                trunkWebhooks={
                    "deliveries": {},
                    "prEvents": {},
                    "tracked": {
                        f"{repo}#901": {"repo": repo, "pr": 901, "thread": "T_TRUNK", "head": "1" * 40,
                                        "state": "queued", "updatedAt": old_iso},
                    },
                },
            )
            store.flush()
            ownbranches.record("T_TRUNK", "git switch -c feat/trunk-merged")
            ownbranches.record("T_GH", "git switch -c feat/gh-merged")
            ownbranches.record("T_REAL_LEFT", "git switch -c feat/still-has-left")

            import importlib
            from board import config
            srv = app.Server(("127.0.0.1", 0), web.H)
            port = srv.server_address[1]
            config.PORT = port
            srv.RequestHandlerClass = importlib.reload(web).H
            origin = f"http://127.0.0.1:{port}"
            t_srv = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t_srv.start()

            from http.client import HTTPConnection
            con = HTTPConnection("127.0.0.1", port, timeout=10)
            con.request("GET", "/login")
            login_resp = con.getresponse()
            login_resp.read()
            cookie = (login_resp.getheader("Set-Cookie") or "").split(";", 1)[0]
            con.close()
            assert cookie, f"expected session cookie from /login (status={login_resp.status})"

            def post_json(path, payload, headers=None):
                raw = json.dumps(payload).encode("utf-8")
                hdrs = {"Content-Type": "application/json", "Origin": origin, "Cookie": cookie, **(headers or {})}
                req = urllib.request.Request(f"{origin}{path}", data=raw, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            def get_json(path):
                req = urllib.request.Request(f"{origin}{path}", headers={"Cookie": cookie})
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            try:
                # 1) User explicitly reopens T_REOPENED (done -> need) via real HTTP /api/status.
                code, res = post_json("/api/status", {"thread": "T_REOPENED", "status": "need", "by": "you"})
                assert code == 200 and res.get("ok"), (code, res)

                # 2) Signed Trunk webhook reports PR #901 merged -> binds t['pr'], sets complete=True, strips Continue.
                wh_body = json.dumps({
                    "type": "pull_request.merged",
                    "data": {"repository": repo, "pull_request": {
                        "number": 901, "head_sha": "1" * 40, "head_branch": "feat/trunk-merged",
                        "merge_commit_sha": "9" * 40,
                    }},
                }).encode("utf-8")
                svix = trunk_webhooks.sign_svix(wh_body, secret, svix_id="svix-merge-901", svix_timestamp=int(now_s))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/webhooks/trunk",
                    data=wh_body,
                    headers={"Content-Type": "application/json", **svix},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    assert r.status == 200

                # 3) Watchdog PR recovery + stalled thread reconciliation heal T_GH, T_LASTDEC, and respect guards.
                pr_rep = watchdog.check_pr_recovery(now_s=now_s)
                st_rep = watchdog.check_stalled_threads(now_s=now_s)
                assert pr_rep["reconciled"] + pr_rep["prReconciled"] >= 1, pr_rep
                assert st_rep["completeReconciled"] >= 1, st_rep

                # 4) Verify live /api/state reflects bound t['pr'], complete=True, and clean options (no Continue/Retry).
                code, page = get_json("/api/state")
                assert code == 200
                threads = page["threads"]

                for tid, expected_pr in (("T_TRUNK", 901), ("T_GH", 902)):
                    t = threads[tid]
                    assert t["complete"] is True, (tid, t)
                    assert t["status"] == "need", (tid, t)
                    assert t["pr"]["number"] == expected_pr and t["pr"]["state"] == "MERGED", (tid, t.get("pr"))
                    labels = [o["label"].lower() for o in t.get("options") or []]
                    assert "continue" not in labels and "retry" not in labels, (tid, labels)
                    assert "run smoke check" in labels, (tid, labels)

                t_ld = threads["T_LASTDEC"]
                assert t_ld["complete"] is True and t_ld["status"] == "need", t_ld
                assert [o["label"].lower() for o in t_ld.get("options") or []] == ["run smoke check"], t_ld.get("options")

                # Negative guards: T_REAL_LEFT keeps complete=False (but still binds merged PR); T_REOPENED stays False.
                assert threads["T_REAL_LEFT"]["pr"]["state"] == "MERGED", threads["T_REAL_LEFT"]
                assert threads["T_REAL_LEFT"]["complete"] is False, threads["T_REAL_LEFT"]
                assert threads["T_REOPENED"]["complete"] is False, threads["T_REOPENED"]

                # 5) One-click bulk Accept (3) via POST /api/accept-done closes all 3 complete threads cleanly.
                selected = {tid: threads[tid]["updated"] for tid in ("T_TRUNK", "T_GH", "T_LASTDEC", "T_REAL_LEFT", "T_REOPENED")}
                code, acc = post_json("/api/accept-done", {"threads": selected})
                assert code == 200 and acc["ok"] is True, (code, acc)
                assert set(acc["closed"]) == {"T_TRUNK", "T_GH", "T_LASTDEC"}, acc
                for tid in ("T_TRUNK", "T_GH", "T_LASTDEC"):
                    assert store.state["threads"][tid]["status"] == "done"
                assert store.state["threads"]["T_REAL_LEFT"]["status"] == "need"
                assert store.state["threads"]["T_REOPENED"]["status"] == "need"
            finally:
                srv.shutdown()
                t_srv.join(timeout=5)
                srv.server_close()
            """,
            extra_env={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FIXTURES": f"http://127.0.0.1:{gh_server.server_port}",
                "TEST_REPO_DIR": str(repo_dir),
            },
            settings={
                "ci_watch": True,
                "trunk_webhook_secret": "whsec_dGVzdHNlY3JldGtleWZvcnRydW5rd2ViaG9vazAxMjM=",
                "auto_accept_complete": False,
                "auto_accept_complete_after_minutes": 0,
            },
            policy_data={"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]},
        )
    finally:
        gh_server.shutdown()
        gh_thread.join(timeout=5)
        gh_server.server_close()


def test_auto_accept_complete_closes_merged_verified_pr_and_never_bounces_unverified_merged_pr(tmp_path: pathlib.Path) -> None:
    """With auto_accept_complete=True (delay=0), a merged PR with live test proof closes immediately to done,
    while a merged PR without test proof gets orange Accept without being bounced into a continue loop."""
    repo_dir = tmp_path / "board-repo"
    bin_dir = tmp_path / "bin"
    _init_git_repo(repo_dir, f"https://github.com/{REPO}.git")
    _make_gh_http_shim(bin_dir)

    pulls = {
        777: {
            "number": 777,
            "state": "MERGED",
            "headRefName": "feat/auto-verified",
            "headRefOid": "e" * 40,
            "baseRefName": "main",
            "isCrossRepository": False,
            "isDraft": False,
            "mergeable": "UNKNOWN",
            "mergeStateStatus": "UNKNOWN",
            "mergedAt": "2026-12-16T11:00:00Z",
            "mergeCommit": {"oid": "f" * 40},
            "url": f"https://github.com/{REPO}/pull/777",
            "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}],
        },
        778: {
            "number": 778,
            "state": "MERGED",
            "headRefName": "feat/auto-docs-only",
            "headRefOid": "7" * 40,
            "baseRefName": "main",
            "isCrossRepository": False,
            "isDraft": False,
            "mergeable": "UNKNOWN",
            "mergeStateStatus": "UNKNOWN",
            "mergedAt": "2026-12-16T11:00:00Z",
            "mergeCommit": {"oid": "8" * 40},
            "url": f"https://github.com/{REPO}/pull/778",
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
        },
    }

    class FixtureGitHub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data: object = {}
            if args[:2] == ["pr", "view"]:
                data = pulls.get(int(args[2]), {})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode("utf-8"))

        def log_message(self, *_args: object) -> None:
            pass

    gh_server = HTTPServer(("127.0.0.1", 0), FixtureGitHub)
    gh_thread = threading.Thread(target=gh_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    gh_thread.start()
    try:
        _run_isolated(
            tmp_path / "data",
            """
            import os, time
            from board import decisions, ownbranches, pr_recovery, quiet, store

            quiet.RESTARTING.set()
            repo = "osnova-gmbh/board"
            repo_dir = os.environ["TEST_REPO_DIR"]
            old_iso = "2026-12-16T10:30:00Z"

            store.state.clear()
            store.state.update(
                threads={
                    "ORCH": {"id": "ORCH", "status": "done", "run": "idle", "driver": "board"},
                    "T_AUTO": {
                        "id": "T_AUTO", "title": "verified merged PR", "cwd": repo_dir, "driver": "board",
                        "status": "need", "run": "idle", "complete": False, "updated": old_iso,
                        "left": "Wait for PR #777 to merge",
                        "options": [{"label": "continue", "text": "Continue", "rec": True}],
                    },
                    "T_DOCS": {
                        "id": "T_DOCS", "title": "merged docs PR without pytest output", "cwd": repo_dir,
                        "driver": "board", "status": "need", "run": "idle", "complete": False, "updated": old_iso,
                        "left": "nothing",
                        "options": [{"label": "continue", "text": "Continue", "rec": True}],
                    },
                },
                messages=[
                    {"id": "m-auto", "thread": "T_AUTO", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                     "answer": (f"Opened https://github.com/{repo}/pull/777. Ran pytest: 42 passed in 3.2s.\\n"
                                "DONE: fixed bug and opened PR #777\\nLEFT: Wait for PR #777 to merge\\n"
                                "NEEDS YOU: nothing\\nGOAL REACHED: yes")},
                    {"id": "m-docs", "thread": "T_DOCS", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                     "answer": (f"Updated README in https://github.com/{repo}/pull/778.\\n"
                                "DONE: updated README\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes")},
                ],
                permissions=[],
            )
            store.flush()
            ownbranches.record("T_AUTO", "git switch -c feat/auto-verified")
            ownbranches.record("T_DOCS", "git switch -c feat/auto-docs-only")
            pr_recovery.track(repo, 777, "T_AUTO", "feat/auto-verified", "main")
            pr_recovery.track(repo, 778, "T_DOCS", "feat/auto-docs-only", "main")

            now = time.time()
            for row in pr_recovery.due(now):
                pr_recovery.reconcile(row, now)

            t_auto = store.state["threads"]["T_AUTO"]
            assert t_auto["pr"]["state"] == "MERGED" and t_auto["pr"]["verified"] is True, t_auto
            assert t_auto["status"] == "done" and t_auto.get("autoAccepted"), t_auto

            t_docs = store.state["threads"]["T_DOCS"]
            assert t_docs["pr"]["state"] == "MERGED" and t_docs["pr"]["verified"] is True, t_docs
            assert t_docs["status"] == "need" and t_docs["complete"] is True, t_docs
            assert not any(o["label"].lower() == "continue" for o in t_docs.get("options") or []), t_docs

            # Periodic auto_accept_due MUST NOT bounce the already-merged PR thread back to continue.
            before_msgs = len(store.state["messages"])
            assert decisions.auto_accept_due(now_s=now + 3600) == []
            assert len(store.state["messages"]) == before_msgs
            assert store.state["threads"]["T_DOCS"]["complete"] is True
            """,
            extra_env={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FIXTURES": f"http://127.0.0.1:{gh_server.server_port}",
                "TEST_REPO_DIR": str(repo_dir),
            },
            settings={
                "ci_watch": True,
                "auto_accept_complete": True,
                "auto_accept_complete_after_minutes": 0,
            },
            policy_data={"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]},
        )
    finally:
        gh_server.shutdown()
        gh_thread.join(timeout=5)
        gh_server.server_close()


def test_watchdog_and_sweep_enqueue_green_pr_requeue_stale_receipt_and_wake_conflict_and_behind_repairs(
    tmp_path: pathlib.Path,
) -> None:
    """End-to-end verification of the autonomous PR/Trunk merge pipeline:
    1. Green PR with lazy `mergeable: UNKNOWN` on `pr list` resolves on `pr view` and posts `/trunk merge`.
    2. Stale unacknowledged Trunk receipt (>30 min with no active Trunk check/ack) re-enqueues instead of sitting forever.
    3. Conflicted PR wakes repair on owning thread even when parked on Trunk wait.
    4. Green PR behind main with overlapping files wakes owning thread to rebase instead of silently dropping it.
    5. Watchdog directly enqueues a bound green unqueued PR.
    """
    repo_dir = tmp_path / "board-repo"
    bin_dir = tmp_path / "bin"
    _init_git_repo(repo_dir, f"https://github.com/{REPO}.git")
    _make_gh_http_shim(bin_dir)

    calls: list[list[str]] = []
    comment_seq = {"n": 0}
    comments_by_pr: dict[int, list[dict[str, object]]] = {501: [], 504: []}

    def make_pr(num: int, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "number": num,
            "state": "OPEN",
            "headRefOid": str(num % 10) * 40,
            "headRefName": f"feat/pr-{num}",
            "baseRefName": "main",
            "isDraft": False,
            "isCrossRepository": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "REVIEW_REQUIRED",
            "autoMergeRequest": None,
            "updatedAt": "2025-01-01T00:00:00Z",
            "createdAt": "2025-01-01T00:00:00Z",
            "url": f"https://github.com/{REPO}/pull/{num}",
            "comments": comments_by_pr.get(num, []),
            "files": [{"path": "README.md", "additions": 1, "deletions": 0}],
            "additions": 1,
            "deletions": 0,
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "tests", "conclusion": "SUCCESS",
                                   "completedAt": "2025-01-01T00:01:00Z"}],
        }
        base.update(overrides)
        return base

    head_501 = "1" * 40
    head_502 = "2" * 40
    head_503 = "3" * 40
    head_504 = "4" * 40

    class FixtureGitHub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(args)
            data: object = {}
            if args[:2] == ["api", "rate_limit"]:
                data = {"resources": {"core": {"remaining": 4900, "limit": 5000, "reset": 9999999999},
                                      "graphql": {"remaining": 4900, "limit": 5000, "reset": 9999999999}}}
            elif args[:2] == ["pr", "list"]:
                # PR #501 has lazy UNKNOWN mergeable in pr list; PR #503 is green+MERGEABLE but behind main with overlap.
                data = [
                    make_pr(501, headRefOid=head_501, mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"),
                    make_pr(503, headRefOid=head_503, mergeable="MERGEABLE", mergeStateStatus="BEHIND"),
                ]
            elif args[:2] == ["pr", "view"]:
                num = int(args[2])
                if num == 501:
                    data = make_pr(501, headRefOid=head_501, mergeable="MERGEABLE", mergeStateStatus="BLOCKED",
                                   comments=comments_by_pr[501])
                elif num == 502:
                    data = make_pr(502, headRefOid=head_502, mergeable="CONFLICTING", mergeStateStatus="DIRTY")
                elif num == 503:
                    data = make_pr(503, headRefOid=head_503, mergeable="MERGEABLE", mergeStateStatus="BEHIND")
                elif num == 504:
                    data = make_pr(504, headRefOid=head_504, mergeable="MERGEABLE", mergeStateStatus="BLOCKED",
                                   comments=comments_by_pr[504])
            elif args[:2] == ["pr", "diff"]:
                data = "diff --git a/README.md b/README.md\n+++ b/README.md\n@@ -1 +1 @@\n+ok"
            elif args[:2] == ["pr", "comment"]:
                num = int(args[2])
                body = args[args.index("--body") + 1]
                comment_seq["n"] += 1
                cid = f"IC_{comment_seq['n']}"
                url = f"https://github.com/{REPO}/pull/{num}#issuecomment-{comment_seq['n']}"
                comments_by_pr.setdefault(num, []).append({"id": cid, "url": url, "body": body})
                data = url
            elif f"repos/{REPO}/branches/main" in args:
                data = {"protected": True}
            elif re.fullmatch(r"repos/[\w.-]+/[\w.-]+/pulls/\d+", str(args[1]) if len(args) > 1 else ""):
                data = {"title": "work", "body": "", "user": {"login": "owner"}}
            elif "/commits?" in str(args):
                num = int(str(args).split("/pulls/")[1].split("/")[0])
                data = [{"sha": make_pr(num)["headRefOid"], "author": {"login": "owner"}, "commit": {"message": "work"}}]
            elif f"repos/{REPO}" in args:
                data = {"default_branch": "main", "visibility": "public"}
            elif f"/compare/main...{head_503}" in str(args):
                data = {
                    "behind_by": 1,
                    "merge_base_commit": {"sha": "0" * 40},
                    "files": [{"filename": "board/web.py"}],
                }
            elif f"/compare/{'0' * 40}...main" in str(args):
                data = {"files": [{"filename": "board/web.py"}]}
            elif "/compare/" in str(args):
                data = {"behind_by": 0}
            elif "/commits/main/check-runs" in str(args):
                data = {"total_count": 1, "check_runs": [{"name": "lint", "head_sha": "9" * 40, "conclusion": "success"}]}
            elif "/actions/runs?" in str(args):
                data = {"workflow_runs": []}
            elif "/files?" in str(args):
                data = [{"filename": "board/web.py"}]
            self.send_response(200)
            self.end_headers()
            self.wfile.write((data if isinstance(data, str) else json.dumps(data)).encode("utf-8"))

        def log_message(self, *_args: object) -> None:
            pass

    gh_server = HTTPServer(("127.0.0.1", 0), FixtureGitHub)
    gh_thread = threading.Thread(target=gh_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    gh_thread.start()
    try:
        _run_isolated(
            tmp_path / "data",
            """
            import json, os, time
            from tests.claim_github import install
            install()
            from board import ciwatch, mergequeue, ownbranches, pr_recovery, quiet, status, store, trunk_webhooks, watchdog

            quiet.RESTARTING.set()
            repo = "osnova-gmbh/board"
            repo_dir = os.environ["TEST_REPO_DIR"]
            old_iso = "2025-01-01T00:00:00Z"

            store.state.clear()
            store.state.update(
                threads={
                    "ORCH": {"id": "ORCH", "status": "done", "run": "idle", "driver": "board"},
                    "T_GREEN": {
                        "id": "T_GREEN", "title": "green unknown mergeable", "cwd": repo_dir, "driver": "board",
                        "status": "need", "run": "idle", "updated": old_iso,
                    },
                    "T_CONF": {
                        "id": "T_CONF", "title": "parked conflicted PR", "cwd": repo_dir, "driver": "board",
                        "cloud": True, "cloudProvider": "codex", "engine": "codex",
                        "status": "need", "run": "idle", "updated": old_iso,
                        "parked": {"on": "outside", "why": trunk_webhooks.TRUNK_PARK_WHY, "note": "Queued in Trunk"},
                    },
                    "T_BEHIND": {
                        "id": "T_BEHIND", "title": "green PR behind main with overlap", "cwd": repo_dir, "driver": "board",
                        "cloud": True, "cloudProvider": "codex", "engine": "codex",
                        "status": "need", "run": "idle", "updated": old_iso,
                    },
                    "T_WD_GREEN": {
                        "id": "T_WD_GREEN", "title": "watchdog green unqueued PR", "cwd": repo_dir, "driver": "board",
                        "status": "need", "run": "idle", "updated": old_iso,
                    },
                },
                messages=[],
                permissions=[],
            )
            status.bind_pr(store.state["threads"]["T_WD_GREEN"], repo, 504, branch="feat/pr-504",
                           head="4" * 40, state="OPEN", verified=True)
            store.flush()

            ownbranches.record("T_GREEN", "git switch -c feat/pr-501")
            ownbranches.record("T_CONF", "git switch -c feat/pr-502")
            ownbranches.record("T_BEHIND", "git switch -c feat/pr-503")
            ownbranches.record("T_WD_GREEN", "git switch -c feat/pr-504")
            pr_recovery.track(repo, 502, "T_CONF", "feat/pr-502", "main")

            t0 = store.ts("2025-01-01T01:00:00Z")
            # 1) First ciwatch sweep:
            #    - PR #501 (mergeable=UNKNOWN on pr list -> MERGEABLE on pr view) binds t['pr'] and posts `/trunk merge`.
            #    - PR #503 (green, behind main with overlapping board/web.py) wakes T_BEHIND to rebase!
            ciwatch.run_watch(now_s=t0, force=True)
            assert store.state["threads"]["T_GREEN"]["pr"]["number"] == 501, store.state["threads"]["T_GREEN"]
            behind_msgs = [m for m in store.state["messages"] if m["thread"] == "T_BEHIND"]
            assert len(behind_msgs) == 1 and "behind base with overlapping changes" in behind_msgs[0]["text"], behind_msgs

            # 2) Simulate silent Trunk drop: age the local receipt >30m and advance sweep clock by 45m -> must re-enqueue #501!
            receipt_file = mergequeue._receipts_file()
            saved = json.loads(receipt_file.read_text(encoding="utf-8"))
            saved[f"{repo}#501"]["queuedAt"] = "2025-01-01T00:10:00Z"
            receipt_file.write_text(json.dumps(saved), encoding="utf-8")
            ciwatch._pr_next.clear()
            ciwatch.run_watch(now_s=t0 + 2700, force=True)

            # 3) Watchdog check_pr_recovery:
            #    - Wakes T_CONF (even though parked on Trunk wait!) for conflicting PR #502.
            #    - Auto-enqueues T_WD_GREEN's bound green unqueued PR #504!
            wd_res = watchdog.check_pr_recovery(now_s=t0 + 3000)
            assert wd_res["reconciled"] >= 1, wd_res
            assert wd_res["prQueued"] >= 1, wd_res
            conf_msgs = [m for m in store.state["messages"] if m["thread"] == "T_CONF" and m.get("repairPr") == 502]
            assert len(conf_msgs) == 1 and ("2" * 40) in conf_msgs[0]["text"], conf_msgs
            """,
            extra_env={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FIXTURES": f"http://127.0.0.1:{gh_server.server_port}",
                "TEST_REPO_DIR": str(repo_dir),
            },
            settings={
                "ci_watch": True,
                "merge_queue": {"default": "direct", "repos": {REPO: "trunk"}},
            },
            policy_data={"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]},
        )
    finally:
        gh_server.shutdown()
        gh_thread.join(timeout=5)
        gh_server.server_close()

    trunk_comments = [(a[2], a[4], a[-1]) for a in calls if a[:2] == ["pr", "comment"]]
    # PR #501 queued initially + re-queued after stale receipt expired; PR #504 queued by watchdog.
    assert trunk_comments.count(("501", REPO, "/trunk merge")) == 2, trunk_comments
    assert trunk_comments.count(("504", REPO, "/trunk merge")) == 1, trunk_comments

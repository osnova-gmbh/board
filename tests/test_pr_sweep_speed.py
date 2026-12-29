"""Deterministic unit tests proving PR sweep call-count reduction and identical decisions across rounds."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-pr-sweep-speed-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "settings.json")
POLICY_FILE = TMP / "policy.json"
POLICY_FILE.write_text(json.dumps({"own_orgs": ["osnova-gmbh"]}), encoding="utf-8")
os.environ["BOARD_POLICY"] = str(POLICY_FILE)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, ghcalls, pr_recovery, pr_sweep, quiet, store

assert config.DATA == TMP / "data", "tests must never touch the real data folder"

REPO = "osnova-gmbh/board"
BASE_NOW = 1_800_000_000.0
OLD_ISO = "2025-01-01T00:00:00Z"


def _make_git_repo(folder: pathlib.Path, repo: str = REPO) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / ".git").exists():
        subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=folder, check=True)
        subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{repo}.git"],
                       cwd=folder, check=True)
    return str(folder)


def _raw_pr(number: int, head: str, branch: str, **fields) -> dict:
    return {
        "number": number,
        "state": "OPEN",
        "headRefOid": head,
        "headRefName": branch,
        "baseRefName": "main",
        "isDraft": False,
        "isCrossRepository": False,
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "updatedAt": OLD_ISO,
        "url": f"https://github.com/{REPO}/pull/{number}",
        "comments": [],
        "files": [{"path": "README.md", "additions": 2, "deletions": 0}],
        "additions": 2,
        "deletions": 0,
        "statusCheckRollup": [{"__typename": "CheckRun", "name": "tests", "conclusion": "SUCCESS"}],
        **fields,
    }


def _listed_pr(raw: dict) -> dict:
    return {
        "number": raw["number"],
        "branch": raw["headRefName"],
        "head": raw["headRefOid"],
        "fork": bool(raw.get("isCrossRepository")),
        "draft": bool(raw.get("isDraft")),
        "url": raw["url"],
        "raw": raw,
    }


class SweepSpeedupTests(unittest.TestCase):
    def setUp(self):
        quiet.RESTARTING.set()
        self.now = BASE_NOW
        self.board_dir = _make_git_repo(TMP / "board-repo")
        config.SETTINGS_FILE.write_text(json.dumps({
            "ci_watch": True,
            "agents": "codex",
            "target_branches": {REPO: "main"},
            "merge_queue": {"default": "direct", "repos": {REPO: "direct"}},
        }), encoding="utf-8")
        self.saved = (ghcalls.RUNNER, ghcalls.CLOCK, pr_recovery.BATCH)
        self.addCleanup(self._restore)
        pr_recovery.BATCH = 10
        store.state.clear()
        store.state.update(threads={"ORCH": {"id": "ORCH", "run": "idle"}}, messages=[], permissions=[])
        ghcalls.CLOCK = lambda: self.now
        ghcalls.reset()

    def _restore(self):
        ghcalls.RUNNER, ghcalls.CLOCK, pr_recovery.BATCH = self.saved
        ghcalls.reset()

    def test_repeated_sweep_rounds_cut_github_calls_with_identical_decisions(self):
        import time as _time
        fresh_iso = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(self.now - 3600))
        calls: list[list[str]] = []
        pr32_head = "2" * 40
        pr_views = {
            31: _raw_pr(31, "1" * 40, "feat/foreign-green", updatedAt=fresh_iso,
                        files=[{"path": "static/board.js", "additions": 12, "deletions": 2}],
                        additions=12, deletions=2),
            32: _raw_pr(32, pr32_head, "feat/owned-green-a"),
            33: _raw_pr(33, "3" * 40, "feat/foreign-conflict", updatedAt=fresh_iso,
                        mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
            34: _raw_pr(34, "4" * 40, "feat/stale-merged",
                        mergeable="CONFLICTING", mergeStateStatus="DIRTY", state="MERGED"),
            35: _raw_pr(35, "5" * 40, "feat/owned-green-b"),
        }

        def runner(args, cwd, timeout):
            calls.append(list(args))
            if args[:2] == ["api", "rate_limit"]:
                return 0, json.dumps({"resources": {
                    "core": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                    "graphql": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                }}), ""
            if args[:2] == ["api", "-i"]:
                path = args[2]
                if path == f"repos/{REPO}":
                    if "-H" in args and 'If-None-Match: "repo-etag"' in args:
                        return 1, "HTTP/2.0 304 Not Modified\r\n\r\n", ""
                    return 0, 'HTTP/2.0 200 OK\r\nETag: "repo-etag"\r\n\r\n' + json.dumps({"default_branch": "main"}), ""
            if args[:2] == ["api", f"repos/{REPO}/branches/main"]:
                return 0, json.dumps({"protected": True}), ""
            if args[:1] == ["api"] and "/compare/" in args[1]:
                return 0, json.dumps({"behind_by": 0}), ""
            if args[:1] == ["api"] and "/commits/main/check-runs" in args[1]:
                return 0, json.dumps({"total_count": 1, "check_runs": [
                    {"name": "tests", "head_sha": "8" * 40, "conclusion": "success"},
                ]}), ""
            if args[:2] == ["pr", "view"]:
                num = int(args[2])
                return 0, json.dumps(pr_views[num]), ""
            if args[:2] == ["pr", "diff"]:
                return 0, "diff --git a/static/board.js b/static/board.js\n+++ b/static/board.js\n@@ -1 +1 @@\n+const ok = 1;\n", ""
            return 0, "{}", ""

        ghcalls.RUNNER = runner
        ghcalls.reset()
        store.state["threads"].update({
            "T_OWN_A": {"id": "T_OWN_A", "cwd": self.board_dir, "status": "need", "run": "idle"},
            "T_OWN_B": {"id": "T_OWN_B", "cwd": self.board_dir, "status": "need", "run": "idle"},
        })
        w = {"cwd": self.board_dir, "branches": {"feat/owned-green-a": "T_OWN_A", "feat/owned-green-b": "T_OWN_B"},
             "prs": {}, "sweep": True}

        def build_prs(head32: str):
            raws = [
                _raw_pr(31, "1" * 40, "feat/foreign-green", updatedAt=fresh_iso),
                _raw_pr(32, head32, "feat/owned-green-a"),
                _raw_pr(33, "3" * 40, "feat/foreign-conflict", updatedAt=fresh_iso,
                        mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
                _raw_pr(34, "4" * 40, "feat/stale-merged",
                        mergeable="CONFLICTING", mergeStateStatus="DIRTY", state="OPEN"),
                _raw_pr(35, "5" * 40, "feat/owned-green-b"),
            ]
            return [_listed_pr(r) for r in raws]

        def snapshot_steps():
            return {
                k: (v["owner"], v["next"], v["stuck"], bool(v.get("deferred")))
                for k, v in pr_sweep.next_steps().items()
            }

        # Round 1
        calls.clear()
        pr_sweep.sweep(REPO, w, build_prs(pr32_head), self.now)
        r1_calls = list(calls)
        r1_steps = snapshot_steps()

        # Verify Round 1 shared branch protection across PR #32 and PR #35 (1 call, not 2),
        # never queried state for recent foreign conflict PR #33, and queried #34 only once.
        self.assertEqual(sum(1 for c in r1_calls if c[:2] == ["api", f"repos/{REPO}/branches/main"]), 1, r1_calls)
        self.assertEqual(sum(1 for c in r1_calls if c[:3] == ["pr", "view", "33"]), 0, r1_calls)
        self.assertEqual(sum(1 for c in r1_calls if c[:3] == ["pr", "view", "34"]), 1, r1_calls)
        self.assertIn("another board", r1_steps[f"{REPO}#31"][1])
        self.assertIn("another board", r1_steps[f"{REPO}#33"][1])
        self.assertIn("already merged", r1_steps[f"{REPO}#34"][1])
        self.assertIn("admin-merge rule", r1_steps[f"{REPO}#32"][1])
        self.assertIn("admin-merge rule", r1_steps[f"{REPO}#35"][1])

        # Round 2 (10s later, nothing changed): massive call reduction, identical decisions
        self.now += 10
        calls.clear()
        pr_sweep.sweep(REPO, w, build_prs(pr32_head), self.now)
        r2_calls = list(calls)
        r2_steps = snapshot_steps()

        self.assertEqual(r2_steps, r1_steps)
        self.assertLess(len(r2_calls), len(r1_calls), (r1_calls, r2_calls))
        # Repo meta TTL hit, pinned pr_diff hits for #31/#32/#35, final merged hit for #34, zero calls for #33
        self.assertEqual(sum(1 for c in r2_calls if c[:3] == ["api", "-i", f"repos/{REPO}"]), 0, r2_calls)
        self.assertEqual(sum(1 for c in r2_calls if c[:2] == ["pr", "diff"]), 0, r2_calls)
        self.assertEqual(sum(1 for c in r2_calls if c[:3] == ["pr", "view", "31"]), 0, r2_calls)
        self.assertEqual(sum(1 for c in r2_calls if c[:3] == ["pr", "view", "33"]), 0, r2_calls)
        self.assertEqual(sum(1 for c in r2_calls if c[:3] == ["pr", "view", "34"]), 0, r2_calls)
        self.assertEqual(sum(1 for c in r2_calls if c[:2] == ["api", f"repos/{REPO}/branches/main"]), 1, r2_calls)

        # Round 3: push a new head SHA on PR #32 and advance past REPO_META_TTL
        new_head = "9" * 40
        pr_views[32] = _raw_pr(32, new_head, "feat/owned-green-a")
        self.now += pr_sweep.REPO_META_TTL + 5
        calls.clear()
        pr_sweep.sweep(REPO, w, build_prs(new_head), self.now)
        r3_calls = list(calls)

        # Repo meta revalidated via ETag 304; PR #32 re-fetched pr diff for its new head, PR #35 stayed pinned
        self.assertEqual(sum(1 for c in r3_calls if c[:3] == ["api", "-i", f"repos/{REPO}"] and "-H" in c), 1, r3_calls)
        self.assertEqual(ghcalls.stats()["lastHour"]["ciwatch"].get("rest-304"), 1)
        self.assertEqual(sum(1 for c in r3_calls if c[:3] == ["pr", "diff", "32"]), 1, r3_calls)
        self.assertEqual(sum(1 for c in r3_calls if c[:3] == ["pr", "diff", "35"]), 0, r3_calls)

    def test_refresh_bindings_deduplicates_shared_pr_and_caches_merged(self):
        calls: list[list[str]] = []

        def runner(args, cwd, timeout):
            calls.append(list(args))
            if args[:2] == ["api", "rate_limit"]:
                return 0, json.dumps({"resources": {
                    "core": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                    "graphql": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                }}), ""
            if args[:2] == ["pr", "view"]:
                num = int(args[2])
                return 0, json.dumps({
                    "state": "MERGED",
                    "headRefOid": "a" * 40,
                    "headRefName": f"feat/{num}",
                    "mergeCommit": {"oid": "c" * 40},
                    "mergedAt": "2026-12-20T00:00:00Z",
                    "url": f"https://github.com/{REPO}/pull/{num}",
                }), ""
            return 0, "{}", ""

        ghcalls.RUNNER = runner
        ghcalls.reset()
        store.state["threads"].update({
            "T_A": {"id": "T_A", "status": "need", "pr": {"repo": REPO, "number": 956, "state": "OPEN"}},
            "T_B": {"id": "T_B", "status": "need", "pr": {"repo": REPO, "number": 956, "state": "OPEN"}},
            "T_C": {"id": "T_C", "status": "need", "pr": {"repo": REPO, "number": 956, "state": "OPEN"}},
            "T_D": {"id": "T_D", "status": "need", "pr": {"repo": REPO, "number": 957, "state": "OPEN"}},
        })
        updated = pr_sweep.refresh_bindings(REPO, set())
        self.assertEqual(updated, 4)
        self.assertEqual(sum(1 for c in calls if c[:3] == ["pr", "view", "956"]), 1, calls)
        self.assertEqual(sum(1 for c in calls if c[:3] == ["pr", "view", "957"]), 1, calls)
        for tid in ("T_A", "T_B", "T_C", "T_D"):
            self.assertEqual(store.state["threads"][tid]["pr"]["state"], "MERGED")

    def test_repair_skips_claims_and_evidence_when_ineligible_or_unavailable(self):
        calls: list[list[str]] = []

        def runner(args, cwd, timeout):
            calls.append(list(args))
            if args[:2] == ["api", "rate_limit"]:
                return 0, json.dumps({"resources": {
                    "core": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                    "graphql": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                }}), ""
            if args[:2] == ["api", "-i"] and "/files?" in args[2]:
                return 0, 'HTTP/2.0 200 OK\r\nETag: "f1"\r\n\r\n' + json.dumps([{"filename": "board/pr_sweep.py"}]), ""
            return 1, "", "unavailable"

        ghcalls.RUNNER = runner
        ghcalls.reset()
        store.state["threads"]["T_BUSY"] = {"id": "T_BUSY", "cwd": self.board_dir, "status": "need", "run": "running"}

        # 1. Busy owned thread: neither claims nor evidence hits GitHub.
        calls.clear()
        p41 = _raw_pr(41, "1" * 40, "feat/busy-conflict", mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.assertEqual(pr_sweep.repair(REPO, self.board_dir, p41, "merge conflict", f"{REPO}#41", "T_BUSY"), "")
        self.assertEqual(calls, [])

        # 2. No configured engine left: neither claims nor evidence hits GitHub.
        calls.clear()
        p42 = _raw_pr(42, "2" * 40, "feat/no-engine", mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.assertEqual(
            pr_sweep.repair(REPO, self.board_dir, p42, "merge conflict", f"{REPO}#42", "",
                            exclude_engines={"codex"}, state_verified=True),
            "",
        )
        self.assertEqual(calls, [])

        # 3. Claim unavailable: checks claims, but does NOT fetch conflict/files evidence.
        calls.clear()
        p43 = _raw_pr(43, "3" * 40, "feat/claim-denied", mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.assertEqual(
            pr_sweep.repair(REPO, self.board_dir, p43, "merge conflict", f"{REPO}#43", "", state_verified=True),
            "",
        )
        self.assertTrue(any("/issues/43/comments" in " ".join(c) for c in calls), calls)
        self.assertFalse(any("/pulls/43" in " ".join(c) for c in calls), calls)

        # 4. Cloud-only folder without local commit skips pulls/{n} and reads files directly.
        calls.clear()
        summary = pr_sweep.conflicts(REPO, self.board_dir, p43)
        self.assertEqual(summary, "Changed files to check for conflicts: board/pr_sweep.py")
        self.assertEqual([c for c in calls if c[:2] == ["api", "-i"]], [
            ["api", "-i", f"repos/{REPO}/pulls/43/files?per_page=100"],
        ])

    def test_evidence_reuses_trunk_comments_when_already_present(self):
        calls: list[list[str]] = []
        ghcalls.RUNNER = lambda args, cwd, timeout: (calls.append(list(args)), (0, "{}", ""))[1]
        ghcalls.reset()
        pr_info = _raw_pr(
            61, "6" * 40, "feat/trunk-eject",
            comments=[{
                "author": {"login": "trunk-io[bot]"},
                "body": "Removed from merge queue due to failed checks.\nhttps://app.trunk.io/org/repo/merge/61",
            }],
            statusCheckRollup=[{"__typename": "CheckRun", "name": "trunk-merge", "conclusion": "FAILURE"}],
        )
        block = pr_sweep.evidence(REPO, self.board_dir, pr_info, "Trunk ejection")
        self.assertEqual(calls, [])
        self.assertIn("https://app.trunk.io/org/repo/merge/61", block)

    def test_memo_no_memo_clear_memo_and_rest_ttl_contracts(self):
        calls: list[list[str]] = []
        seq = {"n": 0}

        def runner(args, cwd, timeout):
            calls.append(list(args))
            seq["n"] += 1
            if args[:2] == ["api", "rate_limit"]:
                return 0, json.dumps({"resources": {
                    "core": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                    "graphql": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                }}), ""
            if args[:2] == ["api", "-i"]:
                if "-H" in args and 'If-None-Match: "e1"' in args:
                    return 1, "HTTP/2.0 304 Not Modified\r\n\r\n", ""
                return 0, 'HTTP/2.0 200 OK\r\nETag: "e1"\r\n\r\n' + json.dumps({"default_branch": "main"}), ""
            return 0, json.dumps({"seq": seq["n"]}), ""

        ghcalls.RUNNER = runner
        ghcalls.reset()
        with ghcalls.memo():
            first = ghcalls.json_call("merge-check", ["api", f"repos/{REPO}/branches/main"])
            second = ghcalls.json_call("merge-check", ["api", f"repos/{REPO}/branches/main"])
            self.assertEqual(first, second)
            # repair-claims is never memoized
            c1 = ghcalls.json_call("repair-claims", ["api", f"repos/{REPO}/issues/1/comments?page=1"])
            c2 = ghcalls.json_call("repair-claims", ["api", f"repos/{REPO}/issues/1/comments?page=1"])
            self.assertNotEqual(c1, c2)
            # no_memo bypasses round cache for live merge polls
            with ghcalls.no_memo():
                live = ghcalls.json_call("merge-check", ["api", f"repos/{REPO}/branches/main"])
                self.assertNotEqual(live, first)
            # clear_memo drops cached reads after a direct merge
            ghcalls.clear_memo()
            after_clear = ghcalls.json_call("merge-check", ["api", f"repos/{REPO}/branches/main"])
            self.assertNotEqual(after_clear, first)

        # REST TTL skips subprocess while fresh, then revalidates via ETag 304
        calls.clear()
        self.assertEqual(ghcalls.rest("ciwatch", f"repos/{REPO}", ttl=300), {"default_branch": "main"})
        self.assertEqual(ghcalls.rest("ciwatch", f"repos/{REPO}", ttl=300), {"default_branch": "main"})
        self.assertEqual(len([c for c in calls if c[:2] == ["api", "-i"]]), 1)
        self.now += 301
        self.assertEqual(ghcalls.rest("ciwatch", f"repos/{REPO}", ttl=300), {"default_branch": "main"})
        rest_calls = [c for c in calls if c[:2] == ["api", "-i"]]
        self.assertEqual(len(rest_calls), 2)
        self.assertIn('If-None-Match: "e1"', rest_calls[-1])

        # REST responses without an ETag validator are never cached across rounds
        no_etag_calls = []

        def no_etag_runner(args, cwd, timeout):
            no_etag_calls.append(list(args))
            if args[:2] == ["api", "rate_limit"]:
                return 0, json.dumps({"resources": {
                    "core": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                    "graphql": {"remaining": 4500, "limit": 5000, "reset": self.now + 3600},
                }}), ""
            return 0, "HTTP/2.0 200 OK\r\ncontent-type: application/json\r\n\r\n" + json.dumps({"n": len(no_etag_calls)}), ""

        ghcalls.RUNNER = no_etag_runner
        ghcalls.reset()
        first_no_etag = ghcalls.rest("ciwatch", f"repos/{REPO}", ttl=300)
        second_no_etag = ghcalls.rest("ciwatch", f"repos/{REPO}", ttl=300)
        self.assertNotEqual(first_no_etag, second_no_etag)


if __name__ == "__main__":
    unittest.main()

"""Real behavioral tests for bounded storage telemetry, dry-run inventory, and safe cleanup.

Exercises real temporary Git repositories (with bare origin and origin/main), merged vs dirty/unmerged/active/locked
worktrees, owned board-* temp dirs, uat-artifacts/scratch runs, discovered tool caches (uv, pnpm, .pytest_cache,
ruff, mypy), disk-pressure watch triggers, and live HTTP endpoints.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-storage-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import cleanup, config, events, runsettings, selfupdate, storage, store, web

BOARD_PKG = sys.modules["board"]
assert config.DATA == TMP, "tests must never touch the real data folder"

HOUR = 3600
DAY = 86400


def _git(cwd: pathlib.Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_TERMINAL_PROMPT="0",
        GCM_INTERACTIVE="never",
        GIT_AUTHOR_NAME="Board Test",
        GIT_AUTHOR_EMAIL="board-test@example.com",
        GIT_COMMITTER_NAME="Board Test",
        GIT_COMMITTER_EMAIL="board-test@example.com",
    )
    proc = subprocess.run(
        ["git", *config.GIT_SAFE, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _age_tree(root: pathlib.Path, age_s: float) -> None:
    when = time.time() - age_s
    all_paths: list[pathlib.Path] = []
    if root.is_dir() and not root.is_symlink():
        for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
            for name in filenames + dirnames:
                all_paths.append(pathlib.Path(dirpath) / name)
    all_paths.append(root)
    for p in all_paths:
        try:
            if not p.is_symlink():
                os.utime(p, (when, when))
        except OSError:
            pass


def _make_git_repo_with_origin(base: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a bare origin repo and a cloned working repo with origin/main."""
    origin = base / "origin.git"
    repo = base / "repo"
    origin.mkdir(parents=True)
    _git(origin, "init", "--bare", "-b", "main")
    _git(base, "clone", str(origin), str(repo))
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "push", "-u", "origin", "main")
    return origin, repo


class WorktreeSafetyAndDryRun(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="storage-wt-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.saved_threads = json.loads(json.dumps(store.state.get("threads") or {}))
        self.saved_log = cleanup.LOG
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        store.state["threads"] = {}
        store.procs.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        store.state["threads"] = self.saved_threads
        cleanup.LOG = self.saved_log
        store.procs.clear()

    def test_worktree_invariants_dry_run_accuracy_and_zero_unmerged_deletion(self) -> None:
        _, repo = _make_git_repo_with_origin(self.work)
        wt_root = repo / ".worktrees"
        wt_root.mkdir()

        # 1. Merged & clean & aged -> eligible and pruned
        wt_merged = wt_root / "wt-merged-aged"
        _git(repo, "worktree", "add", "-b", "feat/merged", str(wt_merged), "origin/main")
        (wt_merged / "merged.txt").write_text("merged payload\n" * 40, encoding="utf-8")
        _git(wt_merged, "add", "merged.txt")
        _git(wt_merged, "commit", "-m", "merged work")
        _git(repo, "merge", "--ff-only", "feat/merged")
        _git(repo, "push", "origin", "main")
        _age_tree(wt_merged, 48 * HOUR)

        # 2. Merged & clean & fresh -> skipped under normal pressure, pruned under critical pressure
        wt_fresh = wt_root / "wt-merged-fresh"
        _git(repo, "worktree", "add", "-b", "feat/fresh", str(wt_fresh), "origin/main")
        _age_tree(wt_fresh, 3 * HOUR)

        # 3. Unmerged commits -> NEVER pruned even when very old and under critical pressure
        wt_unmerged = wt_root / "wt-unmerged"
        _git(repo, "worktree", "add", "-b", "feat/unmerged", str(wt_unmerged), "origin/main")
        (wt_unmerged / "wip.txt").write_text("unmerged commit\n", encoding="utf-8")
        _git(wt_unmerged, "add", "wip.txt")
        _git(wt_unmerged, "commit", "-m", "unmerged feature")
        _age_tree(wt_unmerged, 14 * DAY)

        # 4. Dirty tracked change -> NEVER pruned
        wt_dirty_mod = wt_root / "wt-dirty-mod"
        _git(repo, "worktree", "add", "-b", "feat/dirty-mod", str(wt_dirty_mod), "origin/main")
        (wt_dirty_mod / "README.md").write_text("edited locally\n", encoding="utf-8")
        _age_tree(wt_dirty_mod, 14 * DAY)

        # 5. Dirty untracked file -> NEVER pruned
        wt_dirty_untracked = wt_root / "wt-dirty-untracked"
        _git(repo, "worktree", "add", "-b", "feat/dirty-untracked", str(wt_dirty_untracked), "origin/main")
        (wt_dirty_untracked / "notes.tmp").write_text("untracked\n", encoding="utf-8")
        _age_tree(wt_dirty_untracked, 14 * DAY)

        # 6. Active thread checkout -> NEVER pruned
        wt_active = wt_root / "wt-active"
        _git(repo, "worktree", "add", "-b", "feat/active", str(wt_active), "origin/main")
        _age_tree(wt_active, 14 * DAY)
        store.state["threads"] = {
            "T_ACTIVE": {"status": "working", "cwd": str(wt_active)},
            "T_DONE": {"status": "done", "cwd": str(wt_merged)},
        }

        # 7. Locked worktree -> NEVER pruned
        wt_locked = wt_root / "wt-locked"
        _git(repo, "worktree", "add", "-b", "feat/locked", str(wt_locked), "origin/main")
        _git(repo, "worktree", "lock", str(wt_locked))
        self.addCleanup(subprocess.run, ["git", *config.GIT_SAFE, "-C", str(repo), "worktree", "unlock", str(wt_locked)], check=False)
        _age_tree(wt_locked, 14 * DAY)

        # Dry-run inventory under normal pressure
        dry = storage.prune(
            dry_run=True,
            repo_roots=[repo],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            categories=("worktrees",),
            pressure_override="ok",
        )
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["removed"], [])
        self.assertEqual(dry["freedBytes"], 0)

        by_name = {i["name"]: i for i in dry["categories"]["worktrees"]["items"]}
        self.assertEqual(set(by_name), {
            "wt-merged-aged", "wt-merged-fresh", "wt-unmerged",
            "wt-dirty-mod", "wt-dirty-untracked", "wt-active", "wt-locked",
        })
        self.assertTrue(by_name["wt-merged-aged"]["eligible"])
        self.assertTrue(by_name["wt-merged-aged"]["merged"])
        self.assertFalse(by_name["wt-merged-aged"]["dirty"])
        self.assertEqual(by_name["wt-merged-fresh"]["reason"], "below min age")
        self.assertFalse(by_name["wt-unmerged"]["eligible"])
        self.assertFalse(by_name["wt-unmerged"]["merged"])
        self.assertEqual(by_name["wt-unmerged"]["reason"], "unmerged into origin/main")
        self.assertEqual(by_name["wt-dirty-mod"]["reason"], "dirty worktree")
        self.assertEqual(by_name["wt-dirty-untracked"]["reason"], "dirty worktree")
        self.assertEqual(by_name["wt-active"]["reason"], "active thread")
        self.assertEqual(by_name["wt-locked"]["reason"], "locked worktree")
        self.assertEqual(dry["summary"]["wouldRemoveCount"], 1)
        self.assertEqual(dry["summary"]["wouldFreeBytes"], by_name["wt-merged-aged"]["bytes"])

        # Dry-run never deletes anything
        self.assertTrue(wt_merged.exists())

        # Real prune under normal pressure removes ONLY wt-merged-aged and matches dry-run bytes exactly
        real = storage.prune(
            dry_run=False,
            repo_roots=[repo],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            categories=("worktrees",),
            pressure_override="ok",
        )
        self.assertFalse(real["dryRun"])
        self.assertEqual([r["name"] for r in real["removed"]], ["wt-merged-aged"])
        self.assertEqual(real["freedBytes"], dry["summary"]["wouldFreeBytes"])
        self.assertFalse(wt_merged.exists())

        # All protected/fresh worktrees and main checkout still exist untouched
        for survivor in (repo, wt_fresh, wt_unmerged, wt_dirty_mod, wt_dirty_untracked, wt_active, wt_locked):
            self.assertTrue(survivor.exists(), f"must preserve {survivor}")

        # Under critical disk pressure (pressure_min_age_hours=2h), wt-merged-fresh (aged 3h) becomes eligible,
        # while unmerged, dirty, active, and locked worktrees STILL survive!
        crit = storage.prune(
            dry_run=False,
            repo_roots=[repo],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            categories=("worktrees",),
            pressure_override="critical",
        )
        self.assertEqual([r["name"] for r in crit["removed"]], ["wt-merged-fresh"])
        self.assertFalse(wt_fresh.exists())
        for survivor in (repo, wt_unmerged, wt_dirty_mod, wt_dirty_untracked, wt_active, wt_locked):
            self.assertTrue(survivor.exists(), f"critical pressure must never delete {survivor}")

    def test_repo_without_origin_main_fails_closed(self) -> None:
        local_only = self.work / "local-only"
        local_only.mkdir()
        _git(local_only, "init", "-b", "main")
        (local_only / "a.txt").write_text("hi\n", encoding="utf-8")
        _git(local_only, "add", "a.txt")
        _git(local_only, "commit", "-m", "init")
        wt = local_only / ".worktrees" / "orphan"
        _git(local_only, "worktree", "add", "-b", "feat/x", str(wt), "HEAD")
        _age_tree(wt, 10 * DAY)

        rep = storage.prune(
            dry_run=False,
            repo_roots=[local_only],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            categories=("worktrees",),
            pressure_override="critical",
        )
        item = rep["categories"]["worktrees"]["items"][0]
        self.assertFalse(item["eligible"])
        self.assertEqual(item["reason"], "missing origin/main ref")
        self.assertEqual(rep["removed"], [])
        self.assertTrue(wt.exists())

    def test_recheck_before_delete_blocks_worktree_dirtied_after_scan(self) -> None:
        _, repo = _make_git_repo_with_origin(self.work)
        wt = repo / ".worktrees" / "wt-race"
        _git(repo, "worktree", "add", "-b", "feat/race", str(wt), "origin/main")
        _age_tree(wt, 48 * HOUR)

        dry = storage.inventory(
            repo_roots=[repo],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            categories=("worktrees",),
        )
        item = dry["categories"]["worktrees"]["items"][0]
        self.assertTrue(item["eligible"])

        # Simulate concurrent write right before removal
        (wt / "unsaved.txt").write_text("just written\n", encoding="utf-8")
        freed, err = storage._remove_worktree_item(item)
        self.assertEqual(freed, 0)
        self.assertEqual(err, "dirty worktree")
        self.assertTrue(wt.exists())


class TempArtifactsCachesAndBounds(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="storage-cache-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.saved_threads = json.loads(json.dumps(store.state.get("threads") or {}))
        self.saved_log = cleanup.LOG
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        store.state["threads"] = {}
        store.procs.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        store.state["threads"] = self.saved_threads
        cleanup.LOG = self.saved_log
        store.procs.clear()

    def test_temp_dirs_artifacts_scratch_and_discovered_tool_caches(self) -> None:
        _, repo = _make_git_repo_with_origin(self.work)
        temp_dir = self.work / "tmp"
        temp_dir.mkdir()

        # Owned aged temp dir vs fresh vs non-owned vs active thread temp dir
        t_old = temp_dir / "board-testrun-old12345"
        t_old.mkdir()
        (t_old / "data.bin").write_bytes(b"a" * 4096)
        _age_tree(t_old, 48 * HOUR)

        t_fresh = temp_dir / "board-testrun-new12345"
        t_fresh.mkdir()
        (t_fresh / "data.bin").write_bytes(b"b" * 1024)
        _age_tree(t_fresh, 2 * HOUR)

        t_other = temp_dir / "board-personal-notes"
        t_other.mkdir()
        (t_other / "keep.txt").write_text("not board mkdtemp", encoding="utf-8")
        _age_tree(t_other, 30 * DAY)

        t_active = temp_dir / "board-testrun-act12345"
        t_active.mkdir()
        (t_active / "live.txt").write_text("in use", encoding="utf-8")
        _age_tree(t_active, 30 * DAY)
        store.state["threads"] = {"T1": {"status": "working", "cwd": str(t_active)}}

        # uat-artifacts + BOARD_DATA/scratch
        uat = repo / "uat-artifacts"
        uat_old = uat / "run-2026-old"
        uat_old.mkdir(parents=True)
        (uat_old / "shot.png").write_bytes(b"p" * 2048)
        _age_tree(uat_old, 96 * HOUR)

        uat_fresh = uat / "run-2026-fresh"
        uat_fresh.mkdir(parents=True)
        (uat_fresh / "shot.png").write_bytes(b"q" * 512)
        _age_tree(uat_fresh, 1 * HOUR)

        data_scratch = TMP / "scratch"
        scratch_old = data_scratch / "scratch-old"
        scratch_old.mkdir(parents=True, exist_ok=True)
        (scratch_old / "trace.log").write_bytes(b"s" * 1500)
        _age_tree(scratch_old, 96 * HOUR)
        self.addCleanup(shutil.rmtree, data_scratch, True)

        # Repo-local tool caches (.pytest_cache, .ruff_cache, .mypy_cache)
        for cache_name in (".pytest_cache", ".ruff_cache", ".mypy_cache"):
            cdir = repo / cache_name
            cdir.mkdir()
            (cdir / "cache.dat").write_bytes(b"c" * 1000)
            _age_tree(cdir, 10 * DAY)

        # Shared tool caches discovered via env/configured paths (uv, pnpm)
        uv_cache = self.work / "caches" / "uv"
        (uv_cache / "archive-old").mkdir(parents=True)
        (uv_cache / "archive-old" / "wheel.whl").write_bytes(b"u" * 3000)
        _age_tree(uv_cache / "archive-old", 10 * DAY)
        (uv_cache / "archive-fresh").mkdir(parents=True)
        (uv_cache / "archive-fresh" / "wheel.whl").write_bytes(b"u" * 500)
        _age_tree(uv_cache / "archive-fresh", 2 * HOUR)

        pnpm_cache = self.work / "caches" / "pnpm"
        (pnpm_cache / "dlx-old").mkdir(parents=True)
        (pnpm_cache / "dlx-old" / "pkg.tgz").write_bytes(b"n" * 2500)
        _age_tree(pnpm_cache / "dlx-old", 10 * DAY)

        # Dry-run across all categories
        dry = storage.inventory(
            temp_root=temp_dir,
            repo_roots=[repo],
            scratch_dirs=[uat, data_scratch],
            cache_paths={"uv": [uv_cache], "pnpm": [pnpm_cache]},
            include_global_caches=False,
            pressure_override="ok",
        )
        self.assertEqual(dry["categories"]["temp_dirs"]["eligibleCount"], 1)
        self.assertEqual(dry["categories"]["artifacts"]["eligibleCount"], 2)
        self.assertEqual(dry["categories"]["tool_caches"]["eligibleCount"], 5)
        self.assertEqual(dry["summary"]["wouldRemoveCount"], 8)
        expected_bytes = 4096 + 2048 + 1500 + 3000 + 3000 + 2500
        self.assertEqual(dry["summary"]["wouldFreeBytes"], expected_bytes)

        # While a local run is active, shared tool caches are deferred
        store.procs["T1"] = object()
        try:
            busy_inv = storage.inventory(
                temp_root=temp_dir,
                repo_roots=[repo],
                scratch_dirs=[uat, data_scratch],
                cache_paths={"uv": [uv_cache], "pnpm": [pnpm_cache]},
                include_global_caches=False,
                categories=("tool_caches",),
                pressure_override="ok",
            )
            shared_items = [i for i in busy_inv["categories"]["tool_caches"]["items"] if i["scope"] == "shared"]
            self.assertTrue(shared_items)
            self.assertTrue(all(not i["eligible"] and i["reason"] == "local run active" for i in shared_items))
        finally:
            store.procs.clear()

        # Execute real bounded prune
        real = storage.prune(
            dry_run=False,
            temp_root=temp_dir,
            repo_roots=[repo],
            scratch_dirs=[uat, data_scratch],
            cache_paths={"uv": [uv_cache], "pnpm": [pnpm_cache]},
            include_global_caches=False,
            pressure_override="ok",
        )
        self.assertEqual(len(real["removed"]), 8)
        self.assertEqual(real["freedBytes"], expected_bytes)
        self.assertFalse(t_old.exists())
        self.assertTrue(t_fresh.exists() and t_other.exists() and t_active.exists())
        self.assertFalse(uat_old.exists())
        self.assertTrue(uat_fresh.exists() and uat.exists())
        self.assertFalse(scratch_old.exists())
        self.assertTrue(data_scratch.exists())
        self.assertFalse((repo / ".pytest_cache").exists())
        self.assertFalse((repo / ".ruff_cache").exists())
        self.assertFalse((repo / ".mypy_cache").exists())
        self.assertFalse((uv_cache / "archive-old").exists())
        self.assertTrue((uv_cache / "archive-fresh").exists())
        self.assertFalse((pnpm_cache / "dlx-old").exists())

    def test_bounded_caps_limit_deletions_per_run(self) -> None:
        scratch = self.work / "scratch"
        scratch.mkdir()
        for i in range(5):
            d = scratch / f"run-{i}"
            d.mkdir()
            (d / "blob.bin").write_bytes(b"z" * 2000)
            _age_tree(d, (100 + i * 10) * HOUR)

        dry = storage.inventory(
            repo_roots=[],
            scratch_dirs=[scratch],
            cache_paths={},
            include_global_caches=False,
            categories=("artifacts",),
            policy_override={"max_items_per_run": 2, "max_bytes_per_run": 100000},
        )
        self.assertTrue(dry["summary"]["capped"])
        self.assertEqual(dry["summary"]["wouldRemoveCount"], 2)
        self.assertEqual(dry["summary"]["wouldFreeBytes"], 4000)

        real = storage.prune(
            dry_run=False,
            repo_roots=[],
            scratch_dirs=[scratch],
            cache_paths={},
            include_global_caches=False,
            categories=("artifacts",),
            policy_override={"max_items_per_run": 2, "max_bytes_per_run": 100000},
        )
        self.assertEqual(len(real["removed"]), 2)
        # Oldest two (run-4 and run-3) removed first
        self.assertEqual([r["name"] for r in real["removed"]], ["run-4", "run-3"])
        self.assertEqual(len(list(scratch.iterdir())), 3)

    def test_env_cache_discovery_has_no_hardcoded_user_paths(self) -> None:
        custom_uv = self.work / "env-uv-cache"
        custom_ruff = self.work / "env-ruff-cache"
        custom_uv.mkdir()
        custom_ruff.mkdir()
        saved = {k: os.environ.get(k) for k in ("UV_CACHE_DIR", "RUFF_CACHE_DIR")}
        os.environ["UV_CACHE_DIR"] = str(custom_uv)
        os.environ["RUFF_CACHE_DIR"] = str(custom_ruff)
        try:
            targets = storage.discover_cache_targets([], include_global=True)
            by_tool: dict[str, list[pathlib.Path]] = {}
            for t in targets:
                by_tool.setdefault(t["tool"], []).append(t["path"])
            self.assertIn(custom_uv.resolve(), by_tool.get("uv", []))
            self.assertIn(custom_ruff.resolve(), by_tool.get("ruff", []))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class DiskPressureAndLiveHttp(unittest.TestCase):
    def setUp(self) -> None:
        # Pytest collects later test files that clear/re-import sys.modules["board.*"];
        # bind our own module instances while lazy sibling imports run inside this test.
        self._saved_mods = {
            name: sys.modules.get(name)
            for name in ("board", "board.cleanup", "board.config", "board.events", "board.storage", "board.store")
        }
        sys.modules.update({
            "board": BOARD_PKG,
            "board.cleanup": cleanup,
            "board.config": config,
            "board.events": events,
            "board.storage": storage,
            "board.store": store,
        })
        self._saved_env = {k: os.environ.pop(k, None) for k in ("BOARD_CLEANUP", "BOARD_STORAGE_CLEANUP")}
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="storage-http-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.saved_threads = json.loads(json.dumps(store.state.get("threads") or {}))
        self.saved_events = json.loads(json.dumps(store.state.get("orchEvents") or {"pending": [], "sent": []}))
        self.saved_settings = config.SETTINGS_FILE
        self.saved_log = cleanup.LOG
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        config.SETTINGS_FILE = self.work / "board-settings.json"
        store.state["threads"] = {}
        store.state["orchEvents"] = {"pending": [], "sent": []}
        with storage._watch_lock:
            storage._watch_state.update(lastCheck=0.0, lastCleanup=0.0, lastEvent=0.0, lastEventLevel="ok", lastPressure=None)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        store.state["threads"] = self.saved_threads
        store.state["orchEvents"] = self.saved_events
        config.SETTINGS_FILE = self.saved_settings
        cleanup.LOG = self.saved_log
        for name, mod in self._saved_mods.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_low_disk_pressure_watch_triggers_cleanup_and_throttled_orch_event(self) -> None:
        # Use real shutil.disk_usage; set thresholds above current free space to trigger real critical pressure.
        du = shutil.disk_usage(self.work)
        free_gb = du.free / float(1024 ** 3)
        scratch = self.work / "pressure-scratch"
        old_run = scratch / "old-run"
        old_run.mkdir(parents=True)
        (old_run / "artifact.bin").write_bytes(b"x" * 4096)
        _age_tree(old_run, 4 * HOUR)  # only eligible under critical pressure (pressure_min_age_hours=2)

        config.SETTINGS_FILE.write_text(json.dumps({
            "storage": {
                "enabled": True,
                "warn_free_gb": round(free_gb + 20.0, 2),
                "critical_free_gb": round(free_gb + 10.0, 2),
                "artifacts_min_age_hours": 72,
                "pressure_min_age_hours": 2,
                "pressure_cleanup_cooldown_s": 900,
                "pressure_event_cooldown_s": 1800,
                "scratch_dirs": [str(scratch)],
                "repo_roots": [],
            }
        }), encoding="utf-8")

        empty_tmp = self.work / "empty-tmp"
        empty_tmp.mkdir(exist_ok=True)
        orig_temp_root = cleanup.temp_root
        cleanup.temp_root = lambda: empty_tmp
        self.addCleanup(setattr, cleanup, "temp_root", orig_temp_root)

        now = time.time()
        first = storage.pressure_watch_tick(now=now, force=True, paths=[self.work])
        self.assertEqual(first["level"], "critical")
        self.assertTrue(first["cleaned"])
        self.assertFalse(old_run.exists())
        self.assertTrue(first["notified"])
        pending = store.state["orchEvents"]["pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["decision"], "disk-pressure")
        self.assertEqual(pending[0]["level"], "now")
        self.assertIn("disk-pressure", events.EVENT_WORDS)

        # Immediate second tick within cooldown does not duplicate cleanup or ORCH event
        second = storage.pressure_watch_tick(now=now + 60, force=True, paths=[self.work])
        self.assertFalse(second["cleaned"])
        self.assertFalse(second["notified"])
        self.assertEqual(len(store.state["orchEvents"]["pending"]), 1)

    def test_live_http_storage_inventory_cleanup_health_and_run_settings(self) -> None:
        _, repo = _make_git_repo_with_origin(self.work)
        agy_history = self.work / "cli-history"
        agy_history.mkdir()
        uat_old = repo / "uat-artifacts" / "old-browser-run"
        uat_old.mkdir(parents=True)
        (uat_old / "shot.png").write_bytes(b"k" * 2048)
        _age_tree(uat_old, 96 * HOUR)

        config.SETTINGS_FILE.write_text(json.dumps({
            "storage": {
                "enabled": True,
                "repo_roots": [str(repo)],
                "scratch_dirs": [str(repo / "uat-artifacts")],
                "artifacts_min_age_hours": 72,
                "agy_cli_dir": str(agy_history),
            }
        }), encoding="utf-8")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        port = srv.server_port
        saved_hosts, saved_origins = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{port}"}
        web.ORIGINS = {f"http://127.0.0.1:{port}"}
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def _stop_srv() -> None:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)
            web.HOSTS, web.ORIGINS = saved_hosts, saved_origins

        self.addCleanup(_stop_srv)

        def req(method: str, path: str, body: dict[str, Any] | None = None, authed: bool = True) -> tuple[int, dict[str, Any]]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Host": f"127.0.0.1:{port}"}
            if authed:
                headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
                headers["Origin"] = f"http://127.0.0.1:{port}"
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            try:
                conn.request(method, path, body=raw, headers=headers)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                return resp.status, data
            finally:
                conn.close()

        # 1. /api/health exposes non-sensitive disk-pressure telemetry without auth
        st, health = req("GET", "/api/health", authed=False)
        self.assertEqual(st, 200)
        self.assertIn(health["storage"]["level"], ("ok", "warn", "critical"))
        self.assertGreaterEqual(health["storage"]["freeGb"], 0.0)
        self.assertEqual(selfupdate.health_info()["storage"]["level"], health["storage"]["level"])

        # 2. /api/storage requires session auth and returns dry-run breakdown
        st_unauth, _ = req("GET", "/api/storage?categories=artifacts", authed=False)
        self.assertEqual(st_unauth, 401)
        st_bad, _ = req("GET", "/api/storage?categories=nonexistent", authed=True)
        self.assertEqual(st_bad, 400)

        st_inv, inv = req("GET", "/api/storage?categories=artifacts", authed=True)
        self.assertEqual(st_inv, 200)
        self.assertTrue(inv["dryRun"])
        self.assertEqual(inv["categories"]["artifacts"]["eligibleCount"], 1)
        self.assertEqual(inv["summary"]["wouldFreeBytes"], 2048)
        self.assertTrue(uat_old.exists())

        # 3. POST /api/storage/cleanup is user-only; defaults to dry_run=True; executes on dry_run=False
        self.assertTrue(web.needs_user("/api/storage/cleanup", {"dry_run": False}))
        st_unauth_post, _ = req("POST", "/api/storage/cleanup", {"dry_run": False}, authed=False)
        self.assertEqual(st_unauth_post, 403)

        st_dry_post, dry_post = req("POST", "/api/storage/cleanup", {"categories": ["artifacts"]}, authed=True)
        self.assertEqual(st_dry_post, 200)
        self.assertTrue(dry_post["dryRun"])
        self.assertTrue(uat_old.exists())

        st_exec, exec_res = req("POST", "/api/storage/cleanup", {"dry_run": False, "categories": ["artifacts"]}, authed=True)
        self.assertEqual(st_exec, 200)
        self.assertFalse(exec_res["dryRun"])
        self.assertEqual(exec_res["freedBytes"], 2048)
        self.assertFalse(uat_old.exists())

        # 4. Limits & Safety settings validate and persist storage thresholds
        st_set, desc = req("POST", "/api/run-settings", {"key": "storage.warn_free_gb", "value": 25}, authed=True)
        self.assertEqual(st_set, 200)
        limits_items = {
            i["key"]: i["value"]
            for g in desc["groups"] if g["name"] == "Limits & Safety"
            for i in g["items"]
        }
        self.assertEqual(limits_items["storage.warn_free_gb"], 25)
        st_bad_crit, err_body = req("POST", "/api/run-settings", {"key": "storage.critical_free_gb", "value": 30}, authed=True)
        self.assertEqual(st_bad_crit, 400)
        self.assertIn("less than or equal", err_body["error"])
        self.assertEqual(runsettings.save("storage.critical_free_gb", 8), "")

        # 5. Percentage ceiling and opt-in agy_cli_history settings validate and persist
        st_ceil, desc_ceil = req("POST", "/api/run-settings", {"key": "storage.warn_pct_max_free_gb", "value": 40}, authed=True)
        self.assertEqual(st_ceil, 200)
        limits_ceil = {
            i["key"]: i["value"]
            for g in desc_ceil["groups"] if g["name"] == "Limits & Safety"
            for i in g["items"]
        }
        self.assertEqual(limits_ceil["storage.warn_pct_max_free_gb"], 40)
        st_bad_ceil, err_ceil = req("POST", "/api/run-settings", {"key": "storage.critical_pct_max_free_gb", "value": 45}, authed=True)
        self.assertEqual(st_bad_ceil, 400)
        self.assertIn("less than or equal", err_ceil["error"])
        self.assertEqual(runsettings.save("storage.critical_pct_max_free_gb", 20), "")
        self.assertEqual(runsettings.save("storage.agy_cli_cleanup", True), "")
        self.assertEqual(runsettings.save("storage.agy_cli_min_age_days", 21), "")
        st_agy_get, agy_inv = req("GET", "/api/storage?categories=agy_cli_history", authed=True)
        self.assertEqual(st_agy_get, 200)
        self.assertIn("agy_cli_history", agy_inv["categories"])
        self.assertTrue(agy_inv["policy"]["agyCliCleanup"])
        self.assertEqual(agy_inv["policy"]["agyCliMinAgeDays"], 21.0)
        self.assertEqual(agy_inv["policy"]["warnPctMaxFreeGb"], 40.0)
        self.assertEqual(agy_inv["policy"]["criticalPctMaxFreeGb"], 20.0)


class LargeDrivePressureMath(unittest.TestCase):
    """Prove large drives (e.g. 2 TB SSD) avoid percentage false alarms while small VPS disks still warn/critical."""

    GIB = 1024 ** 3

    def test_large_drive_vs_small_vps_pressure_levels(self) -> None:
        pol = storage.storage_policy({})
        self.assertEqual(pol["warn_free_gb"], 15.0)
        self.assertEqual(pol["critical_free_gb"], 5.0)
        self.assertEqual(pol["warn_free_pct"], 15.0)
        self.assertEqual(pol["critical_free_pct"], 5.0)
        self.assertEqual(pol["warn_pct_max_free_gb"], 50.0)
        self.assertEqual(pol["critical_pct_max_free_gb"], 25.0)

        two_tb = 2048 * self.GIB
        small_vps = 150 * self.GIB
        tiny_disk = 40 * self.GIB

        # 2 TB drive: 300 GB (~14.6%) and 100 GB (~4.9%) are healthy (above percentage ceilings)
        self.assertEqual(storage._pressure_level(300 * self.GIB, two_tb, pol), "ok")
        self.assertEqual(storage._pressure_level(100 * self.GIB, two_tb, pol), "ok")
        self.assertEqual(storage._pressure_level(51 * self.GIB, two_tb, pol), "ok")
        # 2 TB drive: 40 GB (~1.95%) is below warn ceiling (50 GB) but above critical ceiling (25 GB) -> warn
        self.assertEqual(storage._pressure_level(40 * self.GIB, two_tb, pol), "warn")
        # 2 TB drive: 20 GB (~0.98%) is <= critical pct (5%) AND <= critical ceiling (25 GB) -> critical
        self.assertEqual(storage._pressure_level(20 * self.GIB, two_tb, pol), "critical")
        self.assertEqual(storage._pressure_level(4 * self.GIB, two_tb, pol), "critical")

        # Small 150 GB VPS: 30 GB (20%) ok, 18 GB (12%) warn, 6 GB (4%) critical, 4 GB critical
        self.assertEqual(storage._pressure_level(30 * self.GIB, small_vps, pol), "ok")
        self.assertEqual(storage._pressure_level(18 * self.GIB, small_vps, pol), "warn")
        self.assertEqual(storage._pressure_level(6 * self.GIB, small_vps, pol), "critical")
        self.assertEqual(storage._pressure_level(4 * self.GIB, small_vps, pol), "critical")

        # Small 40 GB disk: absolute GB thresholds still trigger warn <= 15 GB and critical <= 5 GB
        self.assertEqual(storage._pressure_level(20 * self.GIB, tiny_disk, pol), "ok")
        self.assertEqual(storage._pressure_level(14 * self.GIB, tiny_disk, pol), "warn")
        self.assertEqual(storage._pressure_level(4 * self.GIB, tiny_disk, pol), "critical")

    def test_explicit_policy_overrides_and_legacy_dict_compatibility(self) -> None:
        two_tb = 2048 * self.GIB

        # Setting ceilings to 0 restores uncapped percentage behavior
        uncapped = storage.storage_policy({"warn_pct_max_free_gb": 0, "critical_pct_max_free_gb": 0})
        self.assertEqual(storage._pressure_level(300 * self.GIB, two_tb, uncapped), "warn")
        self.assertEqual(storage._pressure_level(100 * self.GIB, two_tb, uncapped), "critical")

        # Legacy policy dicts that omit the new ceiling keys still work without KeyError
        legacy = {
            "warn_free_gb": 15.0,
            "critical_free_gb": 5.0,
            "warn_free_pct": 15.0,
            "critical_free_pct": 5.0,
        }
        self.assertEqual(storage._pressure_level(300 * self.GIB, two_tb, legacy), "ok")
        self.assertEqual(storage._pressure_level(40 * self.GIB, two_tb, legacy), "warn")
        snap = storage.disk_pressure([TMP], policy=legacy)
        self.assertEqual(snap["thresholds"]["warnPctMaxFreeGb"], storage.DEFAULT_WARN_PCT_MAX_FREE_GB)
        self.assertEqual(snap["thresholds"]["criticalPctMaxFreeGb"], storage.DEFAULT_CRITICAL_PCT_MAX_FREE_GB)

        # Clamping in storage_policy ensures critical_pct_max_free_gb <= warn_pct_max_free_gb
        clamped = storage.storage_policy({"warn_pct_max_free_gb": 30, "critical_pct_max_free_gb": 60})
        self.assertEqual(clamped["warn_pct_max_free_gb"], 30.0)
        self.assertEqual(clamped["critical_pct_max_free_gb"], 30.0)

        # Explicit absolute GB overrides still fire even above percentage ceiling
        abs_override = storage.storage_policy({"warn_free_gb": 200, "critical_free_gb": 100})
        self.assertEqual(storage._pressure_level(150 * self.GIB, two_tb, abs_override), "warn")
        self.assertEqual(storage._pressure_level(90 * self.GIB, two_tb, abs_override), "critical")


class AgyCliHistoryCleanup(unittest.TestCase):
    """Real filesystem tests for opt-in ~/.gemini/antigravity-cli telemetry and safe aged pruning."""

    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="storage-agy-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.saved_threads = json.loads(json.dumps(store.state.get("threads") or {}))
        self.saved_log = cleanup.LOG
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        store.state["threads"] = {}
        store.procs.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        store.state["threads"] = self.saved_threads
        cleanup.LOG = self.saved_log
        store.procs.clear()

    def test_opt_in_telemetry_and_safe_aged_pruning_protects_active_threads_creds_and_symlinks(self) -> None:
        agy_root = self.work / ".gemini" / "antigravity-cli"
        conv_dir = agy_root / "conversations"
        brain_dir = agy_root / "brain"
        cache_dir = agy_root / "cache"
        conv_dir.mkdir(parents=True)
        brain_dir.mkdir(parents=True)
        cache_dir.mkdir(parents=True)

        # Top-level OAuth/credential/onboarding files outside conversations/ and brain/ (never scanned or deleted)
        top_oauth = agy_root / "oauth_creds.json"
        top_accounts = agy_root / "google_accounts.json"
        top_onboarding = cache_dir / "onboarding.json"
        for f in (top_oauth, top_accounts, top_onboarding):
            f.write_text('{"secret": true}\n', encoding="utf-8")
            _age_tree(f, 60 * DAY)

        # External symlink targets (must never be followed or deleted)
        ext_file = self.work / "external-keep.txt"
        ext_file.write_text("keep me\n", encoding="utf-8")
        _age_tree(ext_file, 60 * DAY)
        ext_dir = self.work / "external-dir-keep"
        ext_dir.mkdir()
        (ext_dir / "precious.txt").write_text("keep dir\n", encoding="utf-8")
        _age_tree(ext_dir, 60 * DAY)

        # 1. Aged unreferenced conversation + brain -> eligible ONLY when opted in
        old_conv = conv_dir / "a1111111-2222-3333-4444-555555555555.pb"
        old_conv.write_bytes(b"c" * 4096)
        _age_tree(old_conv, 20 * DAY)

        old_brain = brain_dir / "a1111111-2222-3333-4444-555555555555"
        (old_brain / ".system_generated" / "logs").mkdir(parents=True)
        (old_brain / ".system_generated" / "logs" / "transcript.jsonl").write_bytes(b"b" * 3072)
        _age_tree(old_brain, 20 * DAY)

        # 2. Aged session referenced ONLY by a done thread -> eligible when opted in
        done_sid = "d0000000-1111-2222-3333-444444444444"
        done_conv = conv_dir / f"{done_sid}.pb"
        done_conv.write_bytes(b"d" * 2048)
        _age_tree(done_conv, 25 * DAY)
        done_brain = brain_dir / done_sid
        done_brain.mkdir()
        (done_brain / "notes.md").write_bytes(b"n" * 1024)
        _age_tree(done_brain, 25 * DAY)

        # 3. Aged sessions referenced by non-done threads (working, waiting via cloudSid, paused) -> NEVER pruned
        work_sid = "w1111111-aaaa-bbbb-cccc-dddddddddddd"
        wait_sid = "w2222222-aaaa-bbbb-cccc-dddddddddddd"
        paused_sid = "p3333333-aaaa-bbbb-cccc-dddddddddddd"
        protected_sessions: list[pathlib.Path] = []
        for sid in (work_sid, wait_sid, paused_sid):
            cf = conv_dir / f"{sid}.pb"
            cf.write_bytes(b"a" * 1500)
            _age_tree(cf, 30 * DAY)
            bd = brain_dir / sid
            bd.mkdir()
            (bd / "plan.md").write_bytes(b"p" * 1500)
            _age_tree(bd, 30 * DAY)
            protected_sessions.extend([cf, bd])

        store.state["threads"] = {
            "T_DONE": {"status": "done", "run": "idle", "agy_sid": done_sid},
            "T_WORK": {"status": "working", "run": "running", "agy_sid": work_sid},
            "T_WAIT": {"status": "waiting", "run": "idle", "cloudSid": f"v1/default/dev/{wait_sid}"},
            "T_PAUSED": {"status": "paused", "run": "idle", "agy_sid": paused_sid},
        }

        # 4. Fresh session (< 14 days) -> NEVER pruned even under critical disk pressure
        fresh_conv = conv_dir / "f9999999-1111-2222-3333-444444444444.pb"
        fresh_conv.write_bytes(b"f" * 1000)
        _age_tree(fresh_conv, 3 * DAY)
        fresh_brain = brain_dir / "f9999999-1111-2222-3333-444444444444"
        fresh_brain.mkdir()
        (fresh_brain / "state.json").write_bytes(b"f" * 1000)
        _age_tree(fresh_brain, 3 * DAY)

        # 5. OAuth/credential/secret/dotfile files inside conversations/ and brain/ -> NEVER pruned
        inner_oauth = conv_dir / "oauth_creds.json"
        inner_token = conv_dir / "refresh_token.json"
        inner_env = conv_dir / ".env"
        for f in (inner_oauth, inner_token, inner_env):
            f.write_text('{"token": "keep"}\n', encoding="utf-8")
            _age_tree(f, 60 * DAY)
        brain_with_cred = brain_dir / "c7777777-1111-2222-3333-444444444444"
        brain_with_cred.mkdir()
        (brain_with_cred / "oauth_creds.json").write_text('{"nested": true}\n', encoding="utf-8")
        _age_tree(brain_with_cred, 60 * DAY)

        # 6. Symlinks inside conversations/ and brain/ -> NEVER followed or pruned
        link_conv = conv_dir / "symlink-conv.pb"
        link_brain = brain_dir / "symlink-brain"
        can_symlink = True
        try:
            os.symlink(ext_file, link_conv)
            os.symlink(ext_dir, link_brain, target_is_directory=True)
        except OSError:
            can_symlink = False

        # Phase A: Default policy (agy_cli_cleanup=False) gives read-only telemetry and deletes NOTHING
        default_inv = storage.inventory(
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=agy_root,
            categories=("agy_cli_history",),
            pressure_override="critical",
        )
        agy_cat = default_inv["categories"]["agy_cli_history"]
        self.assertFalse(agy_cat["optInEnabled"])
        self.assertGreater(agy_cat["totalBytes"], 0)
        self.assertEqual(agy_cat["eligibleCount"], 0)
        by_key = {(i["section"], i["name"]): i for i in agy_cat["items"]}
        self.assertEqual(by_key[("conversations", old_conv.name)]["reason"], "opt-in disabled")
        self.assertEqual(by_key[("brain", old_brain.name)]["reason"], "opt-in disabled")
        self.assertEqual(by_key[("conversations", f"{work_sid}.pb")]["reason"], "active thread")
        self.assertEqual(by_key[("brain", wait_sid)]["reason"], "active thread")
        self.assertEqual(by_key[("conversations", f"{paused_sid}.pb")]["reason"], "active thread")
        self.assertEqual(by_key[("conversations", inner_oauth.name)]["reason"], "credential or auth file")
        self.assertEqual(by_key[("conversations", inner_token.name)]["reason"], "credential or auth file")
        self.assertEqual(by_key[("conversations", inner_env.name)]["reason"], "hidden or dotfile")
        self.assertEqual(by_key[("brain", brain_with_cred.name)]["reason"], "credential or auth file")
        self.assertEqual(by_key[("conversations", fresh_conv.name)]["reason"], "below min age")
        if can_symlink:
            self.assertEqual(by_key[("conversations", link_conv.name)]["reason"], "symlink or junction")
            self.assertEqual(by_key[("brain", link_brain.name)]["reason"], "symlink or junction")

        # Prune without opt-in removes nothing
        default_prune = storage.prune(
            dry_run=False,
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=agy_root,
            categories=("agy_cli_history",),
            pressure_override="critical",
        )
        self.assertEqual(default_prune["removed"], [])
        self.assertEqual(default_prune["freedBytes"], 0)
        self.assertTrue(old_conv.exists() and old_brain.exists())

        # Phase B: Opt-in (agy_cli_cleanup=True) prunes ONLY aged safe items, even under critical pressure
        opt_in_dry = storage.inventory(
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=agy_root,
            categories=("agy_cli_history",),
            pressure_override="critical",
            policy_override={"agy_cli_cleanup": True},
        )
        self.assertTrue(opt_in_dry["categories"]["agy_cli_history"]["optInEnabled"])
        expected_eligible = {old_conv.name, old_brain.name, done_conv.name, done_brain.name}
        actual_eligible = {
            i["name"] for i in opt_in_dry["categories"]["agy_cli_history"]["items"] if i["eligible"]
        }
        self.assertEqual(actual_eligible, expected_eligible)
        expected_bytes = 4096 + 3072 + 2048 + 1024
        self.assertEqual(opt_in_dry["summary"]["wouldFreeBytes"], expected_bytes)

        opt_in_prune = storage.prune(
            dry_run=False,
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=agy_root,
            categories=("agy_cli_history",),
            pressure_override="critical",
            policy_override={"agy_cli_cleanup": True},
        )
        self.assertEqual({r["name"] for r in opt_in_prune["removed"]}, expected_eligible)
        self.assertEqual(opt_in_prune["freedBytes"], expected_bytes)

        # Pruned items are gone
        for gone in (old_conv, old_brain, done_conv, done_brain):
            self.assertFalse(gone.exists(), f"expected {gone} to be pruned")

        # Every protected item survived untouched
        survivors = [
            top_oauth, top_accounts, top_onboarding,
            ext_file, ext_dir, ext_dir / "precious.txt",
            fresh_conv, fresh_brain,
            inner_oauth, inner_token, inner_env, brain_with_cred,
            *protected_sessions,
        ]
        if can_symlink:
            survivors.extend([link_conv, link_brain])
        for keep in survivors:
            self.assertTrue(keep.exists() or keep.is_symlink(), f"must preserve {keep}")

    def test_agy_cli_nested_credentials_preserved_at_every_depth(self) -> None:
        agy_root = self.work / ".gemini" / "antigravity-cli"
        brain_dir = agy_root / "brain"
        cache_dir = agy_root / "cache"
        brain_dir.mkdir(parents=True)
        cache_dir.mkdir(parents=True)
        cases = {
            "refresh_token.json": brain_dir / "a1111111-1111-2222-3333-444444444444" / "sub" / "deep",
            "id_ed25519": brain_dir / "b2222222-1111-2222-3333-444444444444" / "ssh",
            "oauth_creds.json": cache_dir / "session-old" / "x" / "y" / "z",
            "id_rsa": cache_dir / "session-rsa" / "keys",
            "client.pem": cache_dir / "session-pem" / "tls",
        }
        keep: list[pathlib.Path] = []
        tops: list[pathlib.Path] = []
        for fname, folder in cases.items():
            folder.mkdir(parents=True)
            f = folder / fname
            f.write_text("secret-material\n", encoding="utf-8")
            keep.append(f)
            top = folder
            while top.parent not in (brain_dir, cache_dir):
                top = top.parent
            tops.append(top)
            (top / "junk.bin").write_bytes(b"j" * 256)
        for top in tops:
            _age_tree(top, 60 * DAY)

        pol = storage.storage_policy({"agy_cli_cleanup": True})
        inv = storage.inventory(
            repo_roots=[], scratch_dirs=[], cache_paths={}, include_global_caches=False,
            agy_cli_dir=agy_root, categories=("agy_cli_history",),
            pressure_override="critical", policy_override=pol,
        )
        for item in inv["categories"]["agy_cli_history"]["items"]:
            if pathlib.Path(item["path"]).resolve() in {t.resolve() for t in tops}:
                self.assertFalse(item["eligible"], item)
                self.assertEqual(item["reason"], "credential or auth file")
        res = storage.prune(
            dry_run=False, repo_roots=[], scratch_dirs=[], cache_paths={},
            include_global_caches=False, agy_cli_dir=agy_root,
            categories=("agy_cli_history",), pressure_override="critical", policy_override=pol,
        )
        self.assertEqual(res["removed"], [])
        for f in keep:
            self.assertTrue(f.exists(), f"must preserve {f}")
        for top in tops:
            self.assertTrue((top / "junk.bin").exists())

    def test_agy_cli_empty_ssh_keys_and_dotenv_variants_preserved_at_every_depth(self) -> None:
        agy_root = self.work / ".gemini" / "antigravity-cli"
        cache_dir = agy_root / "brain"
        cache_dir.mkdir(parents=True)
        names = [
            "id_ecdsa", "id_dsa", "id_ecdsa_sk", "id_ed25519_sk",
            ".env.local", ".env.production", ".env.staging", ".env.test",
        ]
        keep: list[pathlib.Path] = []
        tops: list[pathlib.Path] = []
        for i, fname in enumerate(names):
            top = cache_dir / f"session-empty-{i}"
            folder = top / "a" / "b"
            folder.mkdir(parents=True)
            f = folder / fname
            f.write_bytes(b"")
            keep.append(f)
            tops.append(top)
            (top / "junk.bin").write_bytes(b"j" * 256)
        for top in tops:
            _age_tree(top, 60 * DAY)

        pol = storage.storage_policy({"agy_cli_cleanup": True})
        inv = storage.inventory(
            repo_roots=[], scratch_dirs=[], cache_paths={}, include_global_caches=False,
            agy_cli_dir=agy_root, categories=("agy_cli_history",),
            pressure_override="critical", policy_override=pol,
        )
        seen = 0
        for item in inv["categories"]["agy_cli_history"]["items"]:
            if pathlib.Path(item["path"]).resolve() in {t.resolve() for t in tops}:   # the board names the long form of a short Windows path
                seen += 1
                self.assertFalse(item["eligible"], item)
                self.assertEqual(item["reason"], "credential or auth file")
        self.assertEqual(seen, len(tops))
        res = storage.prune(
            dry_run=False, repo_roots=[], scratch_dirs=[], cache_paths={},
            include_global_caches=False, agy_cli_dir=agy_root,
            categories=("agy_cli_history",), pressure_override="critical", policy_override=pol,
        )
        self.assertEqual(res["removed"], [])
        for f in keep:
            self.assertTrue(f.exists(), f"must preserve {f}")
        for top in tops:
            self.assertTrue(top.is_dir() and (top / "junk.bin").exists())

    def test_agy_cli_recheck_blocks_newly_active_thread_and_opt_out(self) -> None:
        agy_root = self.work / ".gemini" / "antigravity-cli"
        conv_dir = agy_root / "conversations"
        conv_dir.mkdir(parents=True)
        race_sid = "r8888888-1111-2222-3333-444444444444"
        race_file = conv_dir / f"{race_sid}.pb"
        race_file.write_bytes(b"r" * 512)
        _age_tree(race_file, 20 * DAY)

        pol = storage.storage_policy({"agy_cli_cleanup": True})
        inv = storage.inventory(
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=agy_root,
            categories=("agy_cli_history",),
            policy_override=pol,
        )
        item = inv["categories"]["agy_cli_history"]["items"][0]
        self.assertTrue(item["eligible"])

        # Opt-out policy refuses removal even if called directly with an eligible item
        freed_off, err_off = storage._remove_agy_cli_item(item, storage.storage_policy({"agy_cli_cleanup": False}))
        self.assertEqual(freed_off, 0)
        self.assertEqual(err_off, "opt-in disabled")
        self.assertTrue(race_file.exists())

        # Thread becomes active referencing this session right before removal
        store.state["threads"]["T_RACE"] = {"status": "working", "agy_sid": race_sid}
        freed, err = storage._remove_agy_cli_item(item, pol)
        self.assertEqual(freed, 0)
        self.assertEqual(err, "active thread")
        self.assertTrue(race_file.exists())

    def test_agy_cli_bounded_scan_entry_cap_fails_closed_on_truncation(self) -> None:
        agy_root = self.work / ".gemini" / "antigravity-cli"
        conv_dir = agy_root / "conversations"
        brain_dir = agy_root / "brain"
        conv_dir.mkdir(parents=True)
        brain_dir.mkdir(parents=True)

        # 1. Conversations exceeding scan_entry_cap stops strictly at cap and flags truncated
        for idx in range(130):
            f = conv_dir / f"sess-{idx:04d}.pb"
            f.write_bytes(b"x" * 16)
            _age_tree(f, 30 * DAY)

        capped_inv = storage.inventory(
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=agy_root,
            categories=("agy_cli_history",),
            policy_override={"agy_cli_cleanup": True, "scan_entry_cap": 100},
        )
        cat = capped_inv["categories"]["agy_cli_history"]
        self.assertTrue(cat["truncated"])
        self.assertLessEqual(cat["totalCount"], 100)

        # 2. A brain directory whose own subtree exceeds scan_entry_cap fails closed and is NOT deleted
        huge_root = self.work / "huge-agy"
        huge_brain = huge_root / "brain" / "h9999999-1111-2222-3333-444444444444"
        huge_brain.mkdir(parents=True)
        for idx in range(130):
            (huge_brain / f"chunk-{idx:04d}.log").write_bytes(b"y" * 16)
        _age_tree(huge_brain, 30 * DAY)

        huge_prune = storage.prune(
            dry_run=False,
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=huge_root,
            categories=("agy_cli_history",),
            policy_override={"agy_cli_cleanup": True, "scan_entry_cap": 100},
        )
        huge_cat = huge_prune["categories"]["agy_cli_history"]
        self.assertTrue(huge_cat["truncated"])
        self.assertEqual(huge_cat["items"][0]["reason"], "scan truncated")
        self.assertFalse(huge_cat["items"][0]["eligible"])
        self.assertEqual(huge_prune["removed"], [])
        self.assertTrue(huge_brain.exists())

    def test_agy_cli_symlinked_root_or_section_is_ignored(self) -> None:
        real_target = self.work / "real-target"
        (real_target / "conversations").mkdir(parents=True)
        f = real_target / "conversations" / "old-item.pb"
        f.write_bytes(b"z" * 128)
        _age_tree(f, 30 * DAY)

        sym_root = self.work / "sym-agy-root"
        try:
            os.symlink(real_target, sym_root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")

        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=sym_root))
        rep = storage.prune(
            dry_run=False,
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=sym_root,
            categories=("agy_cli_history",),
            policy_override={"agy_cli_cleanup": True},
        )
        self.assertEqual(rep["removed"], [])
        self.assertEqual(rep["categories"]["agy_cli_history"]["totalCount"], 0)
        self.assertTrue(f.exists())

        # Symlinked conversations/ section inside a real agy root is also ignored
        real_root = self.work / "real-agy-with-sym-section"
        real_root.mkdir()
        os.symlink(real_target / "conversations", real_root / "conversations", target_is_directory=True)
        rep_sec = storage.prune(
            dry_run=False,
            repo_roots=[],
            scratch_dirs=[],
            cache_paths={},
            include_global_caches=False,
            agy_cli_dir=real_root,
            categories=("agy_cli_history",),
            policy_override={"agy_cli_cleanup": True},
        )
        self.assertEqual(rep_sec["removed"], [])
        self.assertEqual(rep_sec["categories"]["agy_cli_history"]["totalCount"], 0)
        self.assertTrue(f.exists())


if __name__ == "__main__":
    unittest.main()

"""Deterministically partition non-browser test files across CI shards in LPT order."""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = frozenset({"browser", "fixtures", "__pycache__"})

# Measured slow test files (seconds) so heavy files start first and split across shards.
WEIGHTS: dict[str, int] = {
    "tests/test_followups_http.py": 65,
    "tests/test_policy_hook.py": 56,
    "tests/test_restart_keeps_timers.py": 55,
    "tests/test_status_and_routing.py": 45,
    "tests/test_decision_engine.py": 35,
    "tests/test_reattach_offset.py": 18,
    "tests/test_selfupdate_canary_wave4a.py": 11,
    "tests/test_idle_working_rows.py": 10,
    "tests/test_screen_card_fits.py": 10,
    "tests/test_review_gate.py": 8,
    "tests/test_continuity_runner_process.py": 8,
    "tests/test_queue_delivery.py": 6,
    "tests/test_live_saves_coalesce.py": 5,
    "tests/test_signals_telemetry_review_wave5b.py": 5,
    "tests/test_codex_gate.py": 5,
    "tests/test_review_conversation.py": 5,
}

# Seconds per slow file on a hosted Windows runner (full-suite run 52593059847), so the nightly
# splits the files that dominate its run across shards instead of leaving that to chance.
WINDOWS_FULL_WEIGHTS: dict[str, int] = {
    "tests/test_decision_failure_http.py": 262,
    "tests/test_cloud_launch_queue.py": 207,
    "tests/test_board_update_script.py": 180,
    "tests/test_cloud_full_answers.py": 172,
    "tests/test_thread_control.py": 128,
    "tests/test_continuity.py": 120,
    "tests/test_cloud_merge_repeated_refusals.py": 116,
    "tests/test_cloud_merge_repeated_requests.py": 112,
    "tests/test_send_capacity_http.py": 106,
    "tests/test_cloud_launch_wait.py": 88,
    "tests/test_decision_retry_http.py": 82,
    "tests/test_subscription_cycling_247.py": 80,
    "tests/test_live_request_path_at_scale.py": 74,
    "tests/test_cloud_archived_session.py": 72,
    "tests/test_orch_holds_and_steering.py": 65,
}

# Windows-critical smoke suite for the blocking `tests (windows-latest)` check on Trunk/main.
# Ordered heaviest-first so xdist workers start process-heavy files at t=0 (~1m on windows-latest).
# Full 3,300+ test Windows coverage runs in `.github/workflows/nightly-windows.yml`.
WINDOWS_SMOKE_FILES: tuple[str, ...] = (
    "tests/test_cloud_merge_repeated_refusals.py",
    "tests/test_cloud_merge_repeated_requests.py",
    "tests/test_retry_restart.py",
    "tests/test_cloud_message_stdin.py",
    "tests/test_cloud_overflow.py",
    "tests/test_review_empty_verdict.py",
    "tests/test_continuity.py",
    "tests/test_structural_watchdog.py",
    "tests/test_queue_sweep_retries.py",
    "tests/test_cloud_threads.py",
    "tests/test_cloud_merge.py",
    "tests/test_cloud_silence.py",
    "tests/test_cloud_start_refused.py",
    "tests/test_fewer_questions.py",
    "tests/test_hook_allows_go_aheads.py",
    "tests/test_layers.py",
    "tests/test_pr_recovery.py",
    "tests/test_queue_delivery.py",
    "tests/test_t905_auto_resume_cloud_recovery.py",
    "tests/test_windows_staging_verify.py",
    "tests/test_codex_gate.py",
    "tests/test_continuity_runner_process.py",
    "tests/test_pi_engine.py",
    "tests/test_antigravity_engine.py",
    "tests/test_engine_gate.py",
    "tests/test_self_cleanup.py",
    "tests/test_processes_skills_wave3b.py",
    "tests/test_save_when_state_is_held.py",
    "tests/test_board_db.py",
    "tests/test_browser_fixture_cleanup.py",
    "tests/test_durability_wave3a.py",
    "tests/test_cloud_transport_encoding.py",
    "tests/test_hook_runtime_imports.py",
    "tests/test_rights_shell_wrappers.py",
    "tests/test_local_worktree.py",
    "tests/test_feature_branch_and_cleanup.py",
    "tests/test_real_http_lifecycle.py",
    "tests/test_real_state_persistence.py",
    "tests/test_decisions_presets_and_env.py",
    "tests/test_cloud_reviews_t625.py",
    "tests/test_trunk_mergequeue_wave6b.py",
    "tests/test_windows_codex_restart.py",
)


def discover_test_files(root: Path = ROOT) -> list[str]:
    tests_dir = root / "tests"
    found: list[str] = []
    for path in tests_dir.rglob("*.py"):
        rel = path.relative_to(tests_dir)
        if any(part in SKIP_DIRS for part in rel.parts[:-1]):
            continue
        name = path.name
        if name.startswith("test_") or name.endswith("_test.py"):
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


def select_shard(files: list[str], shard: int, total: int, weights: dict[str, int] | None = None) -> list[str]:
    weights = WEIGHTS if weights is None else weights
    if total < 1 or not (1 <= shard <= total):
        raise ValueError(f"invalid shard {shard}/{total}")
    ordered = sorted(files, key=lambda p: (-weights.get(p, 1), p))
    loads = [0] * total
    buckets: list[list[str]] = [[] for _ in range(total)]
    for path in ordered:
        weight = weights.get(path, 1)
        idx = min(range(total), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[idx].append(path)
        loads[idx] += weight
    return buckets[shard - 1]


def select_windows_smoke(root: Path = ROOT) -> list[str]:
    available = set(discover_test_files(root))
    missing = [path for path in WINDOWS_SMOKE_FILES if path not in available]
    if missing:
        raise ValueError(f"missing Windows smoke test files: {', '.join(missing)}")
    return list(WINDOWS_SMOKE_FILES)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int)
    parser.add_argument("--total", type=int)
    parser.add_argument("--windows-smoke", action="store_true", help="Select the Windows-critical smoke suite.")
    parser.add_argument("--windows-full", action="store_true", help="Balance shards by measured Windows file times.")
    parser.add_argument("--run", action="store_true", help="Invoke pytest on the selected files.")
    args, extra = parser.parse_known_args(argv)
    if args.windows_smoke:
        if args.shard is not None or args.total is not None:
            parser.error("--windows-smoke cannot be combined with --shard/--total")
        files = select_windows_smoke()
    else:
        if args.shard is None or args.total is None:
            parser.error("--shard and --total are required unless --windows-smoke is set")
        files = select_shard(
            discover_test_files(), args.shard, args.total, WINDOWS_FULL_WEIGHTS if args.windows_full else None
        )
    if args.run:
        if extra and extra[0] == "--":
            extra = extra[1:]
        if args.windows_smoke:
            # Preserve per-test outcomes in CI, including skip reasons, even with -q.
            extra.append("-rap")
        return subprocess.run([sys.executable, "-m", "pytest", *files, *extra], cwd=ROOT).returncode
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    for path in files:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

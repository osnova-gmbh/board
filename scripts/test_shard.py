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
    "tests/test_restart_keeps_timers.py": 55,
    "tests/test_followups_http.py": 42,
    "tests/test_status_and_routing.py": 38,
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


def select_shard(files: list[str], shard: int, total: int) -> list[str]:
    if total < 1 or not (1 <= shard <= total):
        raise ValueError(f"invalid shard {shard}/{total}")
    ordered = sorted(files, key=lambda p: (-WEIGHTS.get(p, 1), p))
    loads = [0] * total
    buckets: list[list[str]] = [[] for _ in range(total)]
    for path in ordered:
        weight = WEIGHTS.get(path, 1)
        idx = min(range(total), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[idx].append(path)
        loads[idx] += weight
    return buckets[shard - 1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--total", type=int, required=True)
    parser.add_argument("--run", action="store_true", help="Invoke pytest on the selected shard files.")
    args, extra = parser.parse_known_args(argv)
    files = select_shard(discover_test_files(), args.shard, args.total)
    if args.run:
        if extra and extra[0] == "--":
            extra = extra[1:]
        return subprocess.run([sys.executable, "-m", "pytest", *files, *extra], cwd=ROOT).returncode
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    for path in files:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

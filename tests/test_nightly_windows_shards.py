"""The Windows nightly splits the suite over three runners so no runner outgrows its time limit."""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("nightly_shard_mod", ROOT / "scripts/test_shard.py")
assert spec and spec.loader
shard_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shard_mod)


def _listed(shard: int) -> list[str]:
    out = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts/test_shard.py"), "--shard", str(shard), "--total", "3", "--windows-full"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    return out.split()


def test_every_test_file_runs_in_exactly_one_nightly_shard() -> None:
    shards = [_listed(i) for i in (1, 2, 3)]
    flat = [f for shard in shards for f in shard]
    assert sorted(flat) == shard_mod.discover_test_files()
    assert len(flat) == len(set(flat))


def test_the_slowest_windows_files_are_spread_and_loads_are_balanced() -> None:
    shards = [_listed(i) for i in (1, 2, 3)]
    weights = shard_mod.WINDOWS_FULL_WEIGHTS
    for name in weights:
        assert (ROOT / name).is_file(), f"weighted file is gone: {name}"
    loads = [sum(weights.get(f, 1) for f in shard) for shard in shards]
    assert max(loads) <= min(loads) * 1.1, loads
    top3 = sorted(weights, key=lambda f: -weights[f])[:3]
    assert len({next(i for i, s in enumerate(shards) if f in s) for f in top3}) == 3


def test_the_nightly_job_runs_each_shard_with_its_own_result_file() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/nightly-windows.yml").read_text(encoding="utf-8"))
    job = doc["jobs"]["tests"]
    assert job["name"] == "tests (windows-latest)"
    assert job["strategy"]["matrix"]["shard"] == [1, 2, 3]
    assert job["strategy"]["fail-fast"] is False
    run = next(s["run"] for s in job["steps"] if s.get("name") == "tests")
    assert "scripts/test_shard.py --shard ${{ matrix.shard }} --total 3 --windows-full --run" in run
    assert "windows-results-${{ matrix.shard }}.xml" in run
    upload = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert "${{ matrix.shard }}" in upload["with"]["name"]

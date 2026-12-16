# Benign pre-PR false-positive probe

This evidence closes T952's reproducibility gap: the earlier report linked files in an unavailable provider VM. The measurements here are new executions, not a reconstruction of its claimed 29 scenarios. No production gate logic or temporary probe edits are included in this PR.

## Revision and method

The measured repository is `768541c5c2942f581ba702aeaddd33663a4a7fc6`, the configured `origin/main` on 2026-12-16. Its `scripts/pre_pr_check.py` blob is `82cd0d6c29f03ad9d19966644aec2582d2158bd2`, identical to that file at the earlier report's `6c4f1cf1f38a`. The test corpus has changed, so these counts supersede the old numbers for this revision.

[probe.py](probe.py) creates a disposable clone, pins its `origin/main` to the measured revision, preserves the configured GitHub origin URL, applies exactly one benign edit at a time, invokes the real discovery function, runs the actual `--base origin/main --list` CLI, and runs the actual gate. The default CLI cap is 60 unit-test files; the JSON also preserves the full uncapped selection and every selection reason. Browser counts are file counts, not test-case counts. Browser selection does not prove execution: the gate stops at its first failing stage.

Each normal gate run ignores the pass cache, as the CLI does by default. Cache scenarios additionally invoke `--cached`, using only a real pass cache written by the successful baseline; no passing result is fabricated. `pass_cache_present` and `pass_cache_written` are distinct. A dirty scenario may leave the baseline's cache present without writing it.

Runs are serial within the probe, with warm tool caches carried between scenarios. This is a single-sample latency probe, not a statistical benchmark. Checkpoint gates also ran in the same machine while the study ran, so small differences should not be attributed to an edit. Wall-clock values include process startup and all gates reached. A timeout is a measured lower bound on completion cost, never a successful run. Exit codes and complete logs are retained, including setup failures and retries. The harness continues after a target failure; a successful harness exit means evidence collection completed, not that every measured gate passed.

## Reproduction

Use a disposable output directory inside the workspace. Install the packages in [raw/packages.txt](raw/packages.txt), and put that Python environment and `ruff` on PATH. The gate uses `uvx --with pydantic mypy==2.5.0` when `uvx` is available. Node and Git must also be installed.

```sh
python -m playwright install chromium
PYTEST_XDIST_AUTO_NUM_WORKERS=2 python docs/evidence/pre-pr-false-positives/probe.py \
  --repo . --out .scratch/benign-probe --timeout 600
```

This machine blocked the Playwright download at `cdn.playwright.dev` (HTTP 403). The installed `/usr/bin/chromium` (156.0.8078.79) was used instead, with `BOARD_CHROMIUM=/usr/bin/chromium`. To satisfy the gate's browser-presence check, its expected Chromium executable was a symlink to that real system binary:

```python
from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    executable = Path(p.chromium.executable_path)
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.symlink_to('/usr/bin/chromium')  # only when no downloaded executable exists
```

To measure the selected browser batch independently of earlier unit/static failures:

```sh
BOARD_CHROMIUM=/usr/bin/chromium PYTEST_XDIST_AUTO_NUM_WORKERS=2 \
python docs/evidence/pre-pr-false-positives/probe.py --repo . \
  --out .scratch/benign-browser-component --scenarios static_comment \
  --browser-component-only --timeout 600
```

To retry individual scenarios, use a fresh `--out` and `--scenarios docs_skill web_comment`. The `SCENARIOS` dictionary gives the exact appended/new bytes. Cache-path cases use harmless placeholder artifacts; they test path/status handling, not coverage or bytecode parsing. Tracked edits are also preserved as unified diffs; new/ignored artifacts have their exact content in the edit manifest. All applied edits remain in disposable clones, which are reset and cleaned at the end. Ignored tool caches are intentionally retained. The final tracked/untracked status is recorded separately.

## Evidence matrix

Measurements in progress; the completed matrix and cost ranking are added before this PR is marked ready.

# Benign pre-PR false-positive probe

This evidence closes T952's reproducibility gap: the earlier report linked files in an unavailable provider VM. The measurements here are new executions, not a reconstruction of its claimed 29 scenarios. The study contains 15 benign variants and one unchanged control. No production gate logic or temporary probe edits are included in this PR.

## Revision and method

The measured repository is `768541c5c2942f581ba702aeaddd33663a4a7fc6`, the configured `origin/main` at study setup on 2026-12-16. Main advanced while the study ran; the baseline stays pinned so the test corpus and gate logic do not drift. Its `scripts/pre_pr_check.py` blob is `82cd0d6c29f03ad9d19966644aec2582d2158bd2`, identical to that file at the earlier report's `6c4f1cf1f38a`. The test corpus has changed, so these counts supersede the old numbers for this revision.

[probe.py](probe.py) creates a disposable clone, pins its `origin/main` to the measured revision, preserves the configured GitHub origin URL, applies exactly one benign edit at a time, invokes the real discovery function, runs the actual `--base origin/main --list` CLI, and runs the actual gate. The default CLI cap is 60 unit-test files; the JSON also preserves the full uncapped selection and every selection reason. Browser counts are file counts, not test-case counts. Browser selection does not prove execution: the gate stops at its first failing stage.

Each normal gate run ignores the pass cache, as the CLI does by default. Cache scenarios additionally invoke `--cached`, using only real pass caches written by completed successful gates; no passing result is fabricated. The initial control uses the successful baseline. The manifest recheck uses the cache written after its normal run removed the artifact, then restores that artifact before `--cached`. `pass_cache_present` and `pass_cache_written` are distinct. A dirty scenario may leave the baseline's cache present without writing it.

Runs are serial within the probe, with warm tool caches carried between scenarios. This is a single-sample latency probe, not a statistical benchmark. Checkpoint gates also ran in the same machine while the study ran, so small differences should not be attributed to an edit. Wall-clock values include process startup and all gates reached. A timeout is a measured lower bound on completion cost, never a successful run. Exit codes and complete logs are retained, including setup failures and retries. The harness continues after a target failure; a successful harness exit means evidence collection completed, not that every measured gate passed.

## Reproduction

Use a disposable output directory inside the workspace. Install the packages in [raw/packages.txt](raw/packages.txt), and put that Python environment and `ruff` on PATH. The gate uses `uvx --with pydantic mypy==2.5.0` when `uvx` is available. Node and Git must also be installed.

```sh
python -m playwright install chromium
PYTEST_XDIST_AUTO_NUM_WORKERS=2 python docs/evidence/pre-pr-false-positives/probe.py \
  --repo . --out .scratch/benign-probe --timeout 900
```

This machine blocked the Playwright download at `cdn.playwright.dev` (HTTP 403). The installed `/usr/bin/chromium` (156.0.8078.79) was used instead, with `BOARD_CHROMIUM=/usr/bin/chromium`. To satisfy the gate's browser-presence check, its expected Chromium executable was a symlink to that real system binary:

```python
from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    executable = Path(p.chromium.executable_path)
    if not executable.exists():
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.symlink_to('/usr/bin/chromium')
```

For the system-browser fallback, also set `export BOARD_CHROMIUM=/usr/bin/chromium` before the normal reproduction command. The archived first pass used 180-second limits, corrected trials used 600 seconds, and the full-cost completion pass uses 900 seconds.

To measure the selected browser batch independently of earlier unit/static failures:

```sh
BOARD_CHROMIUM=/usr/bin/chromium PYTEST_XDIST_AUTO_NUM_WORKERS=2 \
python docs/evidence/pre-pr-false-positives/probe.py --repo . \
  --out .scratch/benign-browser-component --scenarios static_comment \
  --browser-component-only --timeout 900
```

To retry individual scenarios, use a fresh `--out` and `--scenarios docs_skill web_comment`. The `SCENARIOS` dictionary gives the exact appended/new bytes. Cache-path cases use harmless placeholder artifacts; they test path/status handling, not coverage or bytecode parsing. Tracked edits are also preserved as unified diffs; new/ignored artifacts have their exact content in the edit manifest. All applied edits remain in disposable clones, which are reset and cleaned at the end. Ignored tool caches are intentionally retained. The final tracked/untracked status is recorded separately.

## Evidence matrix

The full selections, reasons, signals and status transitions are in [raw/matrix.json](raw/matrix.json). Exact edits, new-file content and before/after SHA-256 values are in [raw/edits.json](raw/edits.json). Each timing links to its full CLI output. All list commands exited 0. “Batch started” means the nine-file browser command was launched; a timeout does not prove every browser file finished. UI here means the local gate, not a measured GitHub Actions run. No junk changes were pushed to trigger CI.

<!-- matrix:start -->
| Scenario | Benign edit | Unit files all / selected | Browser files; batch started | List s / rc | Gate s / rc | Cached s / rc |
|---|---|---:|---|---:|---:|---:|
| `baseline` | No edit (control) | 0 / 0 | 0; no | [0.215 / 0](raw/initial/baseline.list.log) | [15.748 / 0](raw/initial/baseline.gate.log) | [0.114 / 0](raw/initial/baseline.cached.log) |
| `docs_unique` | New `docs/probe-latency.md`: `# Latency notes` | 0 / 0 | 0; no | [0.215 / 0](raw/initial/docs_unique.list.log) | [13.799 / 0](raw/initial/docs_unique.gate.log) | — |
| `docs_collision` | New `docs/cloud.py.md`: `# Latency notes` (negative control) | 0 / 0 | 0; no | [0.164 / 0](raw/initial/docs_collision.list.log) | [13.152 / 0](raw/initial/docs_collision.gate.log) | — |
| `docs_skill` | New `docs/probe/SKILL.md`: `# Local documentation` | 6 / 6 | 0; no | [0.317 / 0](raw/recheck/docs_skill.list.log) | [32.870 / 0](raw/recheck/docs_skill.gate.log) | — |
| `script_helper` | New standalone `scripts/probe_latency_helper.py` docstring | 0 / 0 | 0; no | [1.323 / 0](raw/initial/script_helper.list.log) | [15.496 / 0](raw/initial/script_helper.gate.log) | — |
| `web_comment` | Append one comment to `board/web.py` | 63 / 60 | 9; yes | [1.436 / 0](raw/recheck/web_comment.list.log) | [573.137 / 1](raw/recheck/web_comment.gate.log) | — |
| `route_comment` | Add one comment in the `/api/health` branch of `board/web.py` | 72 / 60 | 9; yes | [1.117 / 0](raw/long-ui/route_comment.list.log) | [658.669 / 1](raw/long-ui/route_comment.gate.log) | — |
| `payload_docstring` | Change Feed docstring: “The live updates” → “The current live updates” | 15 / 15 | 9; yes | [1.318 / 0](raw/long-ui/payload_docstring.list.log) | [538.054 / 1](raw/long-ui/payload_docstring.gate.log) | — |
| `private_helper` | `payload._dumps`: assign unchanged JSON expression to local `encoded`, then return it | 15 / 15 | 9; yes | [1.757 / 0](raw/long-ui/private_helper.list.log) | [548.521 / 1](raw/long-ui/private_helper.gate.log) | — |
| `static_comment` | Append one comment to `static/board.js` | 23 / 23 | 9; yes | [0.164 / 0](raw/final-ui/static_comment.list.log) | [519.849 / 1](raw/final-ui/static_comment.gate.log) | — |
| `store_comment` | Append one comment to `board/store.py` | 122 / 60 | 0; no | [1.622 / 0](raw/initial/store_comment.list.log) | [168.036 / 0](raw/initial/store_comment.gate.log) | — |
| `cache_ignored` | New ignored `.mypy_cache/probe.json`: `{}` | 0 / 0 | 0; no | [0.114 / 0](raw/initial/cache_ignored.list.log) | [15.239 / 0](raw/initial/cache_ignored.gate.log) | [0.114 / 0](raw/initial/cache_ignored.cached.log) |
| `cache_coverage` | New `.coverage` placeholder | 0 / 0 | 0; no | [0.215 / 0](raw/initial/cache_coverage.list.log) | [15.696 / 0](raw/initial/cache_coverage.gate.log) | [16.100 / 0](raw/initial/cache_coverage.cached.log) |
| `cache_manifest` | New `test-results/manifest.json`: `{}` | 3 / 3 | 0; no | [0.215 / 0](raw/recheck/cache_manifest.list.log) | [26.641 / 0](raw/recheck/cache_manifest.gate.log) | [23.958 / 0](raw/recheck/cache_manifest.cached.log) |
| `cache_report` | New `playwright-report/index.html` comment | 0 / 0 | 0; no | [0.114 / 0](raw/initial/cache_report.list.log) | [14.035 / 0](raw/initial/cache_report.gate.log) | [15.732 / 0](raw/initial/cache_report.cached.log) |
| `cache_pyc` | New `probe.pyc` placeholder | 0 / 0 | 0; no | [0.474 / 0](raw/initial/cache_pyc.list.log) | [15.234 / 0](raw/initial/cache_pyc.gate.log) | [15.206 / 0](raw/initial/cache_pyc.cached.log) |
<!-- matrix:end -->
## Trial interpretation and verification

The initial `docs_skill` run failed during collection because PyYAML was missing. The initial `web_comment` run failed because the disposable clone's local origin URL prevented a repository-identity-dependent test from recognizing GitHub. Both setup issues were corrected and only the affected cases were retried. The corrected web unit batch passed all 1,745 tests. Its browser batch completed with 11 failures and 56 passes; that failed gate still incurred the full measured latency. These browser assertions are retained as evidence, not reported as passing validation.

The initial manifest trial had a second confound: pytest-playwright removed `test-results/`, so the following cached command saw a clean tree. The corrected trial restores the exact artifact immediately before `--cached`, records a dirty tree, and demonstrates a real cache rejection (23.958 seconds). Its normal gate can still write a cache after the plugin removes the artifact. The original clean-tree hit remains in `raw/initial/` for auditability.

A tool/environment reconnect interrupted the last collector while its browser child continued. [The interruption record](raw/long-ui/interruption.json) preserves the unknown full runtime and exit code as null, alongside its partial log. That orphaned trial was stopped and its clone reset. Only the unrecorded JavaScript case was rerun in `raw/final-ui/`, with collector output persisted independently of the terminal.

The existing gate regression suite passed: [7 tests in 10.33 seconds](raw/gate-regression.log). The enabled `.githooks/pre-push` runs the real repository gate before every evidence push. All four disposable-clone final-status records are empty. [Integrity verification](raw/integrity.json) confirms exact counts, linked logs, input hashes, five completed UI batches, and an evidence-only branch. The canonical matrix has **16 completed gates: 11 pass and five return 1 after browser assertions fail**. It contains no timeout bounds; the earlier limits and interrupted trial remain archived.

## Fresh live verification

A new live verification run is recorded in [raw/fresh-verification/README.md](raw/fresh-verification/README.md), with exact commands, outputs, UTC timestamps, exit codes, production HTTP responses and directly inspected desktop/phone captures. The force-run pre-PR gate passed; the gate regression suite passed 7 tests; the focused production-server browser suite passed 2 tests; the separate production HTTP/render smoke returned HTTP 200 for `/` and `/api/state`, zero page errors and clean server exit. The original matrix and its measured failures remain unchanged.

## Prioritized verified triggers

1. **Non-functional UI edits trigger the full browser batch.** The appended `board/web.py` comment discovers 63 unit files (60 selected) and all nine browser files, costing **573.137 seconds** through a completed failed browser gate. A Feed docstring edit, a semantics-preserving private `_dumps` refactor, and a JavaScript comment also select all nine browser files, alongside 15, 15, and 23 unit files respectively. [UI selection](../../../scripts/pre_pr_check.py#L547) examines paths, so benign contents do not narrow it. Their completed gates cost **538.054**, **548.521**, and **519.849 seconds**, respectively. The table records each outcome and links its raw log.

2. **A store comment fans out through module/text matching.** A trailing `board/store.py` comment discovers **122 unit files**, runs the default **60**, and passes after **168.036 seconds**, including 152.19 seconds in pytest. [Import and text matching](../../../scripts/pre_pr_check.py#L592) selects dependants without checking whether the edit changes executable behavior. Comment filtering in diff signals does not suppress module-level selection.

3. **Enclosing-route context leaks across sibling branches.** A comment in `/api/health` extracts **18 routes**, including **17 sibling routes**, yielding **72** discovered files rather than **63** when only the health route is retained. Nine files depend exclusively on those sibling-route reasons; seven enter the capped batch and displace other files. [Route analysis](raw/route-analysis.json) contains the exact lists and the explicitly labeled counterfactual calculation. The upward indentation scan in [`_enclosing_context`](../../../scripts/pre_pr_check.py#L369) treats sibling branches as context. The cap remains 60, so this study does not attribute an independent added wall time to the nine extra discoveries. The completed route-comment gate costs **658.669 seconds**, including its module and UI selections. The same context walker also extracts unrelated `thread_view` from the Feed docstring/private-helper edits and five public symbols from the store comment. [Symbol analysis](raw/symbol-analysis.json) isolates four store discoveries caused solely by these symbols; they fall outside the default cap. The docstring/private-helper symbol adds zero files beyond module/path matching. No separate runtime is attributed to these symbol-only discoveries.

4. **Basename collisions select unrelated tests for documentation and artifacts.** A new `docs/probe/SKILL.md` selects six files solely through `file SKILL.md` and takes **32.870 seconds**. A new `test-results/manifest.json` selects three files solely through `file manifest.json`, taking **26.641 seconds** normally and **23.958 seconds** with `--cached`. The filename boundary regex avoids partial suffix matches (`docs/cloud.py.md` selects zero), but exact bare basenames remain context-free.

5. **Unrecognized tool artifacts defeat real pass-cache hits.** `.coverage`, `playwright-report/index.html`, and stray `probe.pyc` keep the working tree dirty, prevent cache writes, and take **16.100**, **15.732**, and **15.206 seconds** under `--cached`, compared with the genuine **0.114-second** ignored-cache control. [Cache-path recognition](../../../scripts/pre_pr_check.py#L192) and `.gitignore` cover the four established cache directories but omit these artifact paths. The manifest case combines this cache miss with basename fan-out.

6. **Zero-test edits still pay the unconditional static floor.** Unique Markdown docs, suffixed Markdown docs, and the isolated script helper select zero unit/browser files yet take **13.799**, **13.152**, and **15.496 seconds**. [`run_static_checks`](../../../scripts/pre_pr_check.py#L721) still runs ruff, both pinned mypy platforms, JavaScript syntax, encoding, test quality, and strict telemetry. These totals establish the observed policy overhead; component-level mypy thrash and CI runtimes were not benchmarked here.

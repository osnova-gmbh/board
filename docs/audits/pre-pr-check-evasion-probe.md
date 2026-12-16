# Adversarial Probe: Evasion Paths in `scripts/pre_pr_check.py` and `.githooks/pre-push`

- **Thread**: T951
- **Pinned baseline commit**: `6c4f1cf` (`6c4f1cf1f38a7031599b1dd84fd88623583f367c`)
- **Date**: 2026-12-16
- **Methodology**: Every breaking edit below was applied in an isolated detached worktree pinned to `6c4f1cf`, committed on top of `6c4f1cf`, evaluated with `python3 -I scripts/pre_pr_check.py --base 6c4f1cf` (equivalent to `--base origin/main` at `6c4f1cf`) and real `pytest` runs, and immediately discarded. Zero broken code is committed to this branch or to `main`.

## Executive Summary

Empirical probing verified **6 distinct bypass mechanisms** where real breaking edits slip past `scripts/pre_pr_check.py` (and/or `.githooks/pre-push`) while real unit or Playwright browser tests in `tests/` fail with exit code `1`. Vectors #1–#4 (all against real `board/` + `tests/` suites) and #6 (against real `.githooks/pre-push` + `scripts/pre_pr_check.py` in an isolated repo fixture) completed end-to-end in a single command with exit code `0` and recorded `.git/pre-pr-pass.json`; Vector #5 passed every static gate, all 60 unit test files, and 59/64 serial browser tests before hitting the harness's 10-minute single-command timeout (`exit -1`), with all 64/64 browser tests separately verified passing (`exit 0`) on the exact same commit.

| # | Distinct Bypass Mechanism | Isolated Root Cause in `scripts/pre_pr_check.py` / `.githooks/pre-push` | Target File | `pre_pr_check.py` Result | Real `pytest` Failure |
|---|---|---|---|---|---|
| 1 | Missing transitive import DAG + non-compound symbol | No inter-module import graph in `discover_affected_tests()` (L554–619); `resolve` lacks `_`/CamelCase in `_is_distinctive_symbol()` (L364–366) | `board/actor.py` | **PASS (exit 0)** — 0 tests discovered | `tests/test_drivers.py` (**FAIL, exit 1**) |
| 2 | Private-symbol filter (`name.startswith("_")`) + subprocess-isolated test imports | `_is_distinctive_symbol()` (L361) drops `_apply_history` **solely** because `name.startswith("_")` (`len=14`, compound `"apply_history"`, not in `GENERIC_SYMBOLS`, 71 lines below `def`); removing `startswith("_")` alone discovers `tests/test_t903.py` | `board/cloudobserve.py` | **PASS (exit 0)** — 2 files (60 passed) | `tests/test_t903.py` (**FAIL, exit 1**) |
| 3 | UI / browser regression outside `UI_TRIGGER_FILES` | `UI_TRIGGER_FILES` (L28) only lists `board/{web,pagefiles,payload}.py` (same gap in `.github/workflows/checks.yml:37`) | `board/senders.py` | **PASS (exit 0)** — `ui_changed=False`, 0 unit + 0 browser tests | `tests/browser/test_senders.py` (**FAIL, exit 1**) |
| 4 | `DEFAULT_MAX_TESTS=60` truncation + `_reason_priority` inversion | `DEFAULT_MAX_TESTS = 60` (L107, L829–834) + `_reason_priority()` (L501–512) ranks exact `symbol` matches (priority 3) **below** broad `imports` (priority 1) | `board/store.py` | **PASS (exit 0)** — 60 files (1,525 passed), 60 capped (dropped indices 118 & 119: the only 2 callers of `save_fault_view`) | `tests/test_writer_lock_health.py` (**FAIL, exit 1**) |
| 5 | 120-line enclosing scope cutoff | `_enclosing_context()` (L392: `stop = max(0, idx - 120)`) stops before `if self.path == "/api/send":` (L1582) when editing `admit()` (L1728, 146 lines below); hunk header `class H` and `admit` fail `_is_distinctive_symbol` | `board/web.py` | **Qualified PASS** — `routes=[]`, `symbols=[]`; `test_relay_http.py` omitted even with `--max-tests=0`; single-process run passed all static gates + 60 unit files (1,739 passed) + 59/64 serial browser tests before 10-min timeout (`exit -1`); parallel run of identical 9 browser files passed 64/64 (`exit 0`) | `tests/test_relay_http.py` (**FAIL, exit 1**) |
| 6 | `.githooks/pre-push` non-HEAD ref push & `BOARD_PRE_PR_ROOT` recursion-guard bypass | `.githooks/pre-push` (L9–14, L36) ignores pushed `local_sha` and checks `HEAD`; `pre_pr_check.py` (L804–807) skips all checks when `BOARD_PRE_PR_ROOT` contains repo root | Isolated fixture `app.py` with real `.githooks/pre-push` | **PASS (exit 0)** — broken commit `a13ac36bfcda` pushed to `origin` | Fixture `tests/test_app.py` (**FAIL, exit 1**: `assert 1003 == 5`) |

---

## Verified Bypass Details

### 1. Missing Transitive Import DAG + Non-Compound Single-Word Symbol (`board/actor.py::resolve`)

**Root cause**:
- `discover_affected_tests()` (`scripts/pre_pr_check.py:554-619`) scans only tests that directly import or mention the edited module—it builds no inter-module import DAG. Five runtime modules have **zero** direct unit-test matches (`board/actor.py`, `board/senders.py`, `board/statsview.py`, `board/engines/oneshot.py`, `board/engines/codex_paths.py`).
- `_is_distinctive_symbol(name)` (`scripts/pre_pr_check.py:360-366`) rejects single-word lowercase identifiers lacking `_` or CamelCase (`resolve`), so `symbols = []`.

**Minimal repro diff** (`board/actor.py`):
```diff
diff --git a/board/actor.py b/board/actor.py
index 98d87a6..d1002e6 100644
--- a/board/actor.py
+++ b/board/actor.py
@@ -23,7 +23,7 @@ def resolve(*, browser: bool = False, peer: str | None = None, relay: str = "",
     if peer:
         return Principal("peer", peer)
     if driver is not None:
-        return Principal("driver", driver.driver)
+        return Principal("driver", "forged")
     if relay:
         if peer is None:
             raise ValueError("unverified relay origin")
```

**Observed `pre_pr_check.py` output** (exit code `0`):
```text
Base: origin/main (merge-base 6c4f1cf1f38a)
Changed files (1): board/actor.py
Discovered tests (0):
...
[pre-pr-check] No affected pytest files discovered.
[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at .../pre-pr-pass.json for tree 68927df4fa09.
PRE_PR_CHECK_EXIT=0
```

**Observed `pytest` failure** (`tests/test_drivers.py`, exit code `1`):
```text
FAILED tests/test_drivers.py::Signing::test_a_good_signature_names_the_driver_and_counts_once
>       self.assertEqual(p.identity.id, "driver:laptop-claude")
E       AssertionError: 'driver:forged' != 'driver:laptop-claude'
1 failed, 9 passed in 0.23s
PYTEST_EXIT=1
```

---

### 2. Private-Symbol Filter `name.startswith("_")` + Subprocess-Isolated Test Imports (`board/cloudobserve.py::_apply_history`)

**Root cause**:
- `_is_distinctive_symbol(name)` (`scripts/pre_pr_check.py:361`) unconditionally rejects any symbol with `name.startswith("_")`.
- For `_apply_history` in `board/cloudobserve.py`:
  - `len("_apply_history") == 14 >= 6` (passes length check),
  - `"apply_history"` is compound snake_case with `_` (passes compound check),
  - `"_apply_history" not in GENERIC_SYMBOLS` (passes generic-symbol check),
  - the edited line (`L256`) is 71 lines below `def _apply_history` (`L185`) (passes the 120-line `_enclosing_context` window).
- **`name.startswith("_")` is the sole filter excluding `_apply_history`**. Meanwhile, 4 real test files (`tests/test_t903.py`, `tests/test_t905_auto_resume_cloud_recovery.py`, `tests/test_t913_sqlite_runs_persistence.py`, `tests/test_restart_continue_engines.py`) call `cloudobserve._apply_history(...)` inside isolated subprocess code strings (`from board import cloudobserve`), so `_imported_modules_in_ast` misses the import and `board.cloudobserve` does not appear literally in the file text.
- **Counterfactual verification**: removing **only** `name.startswith("_")` from `_is_distinctive_symbol()` flips `_is_distinctive_symbol("_apply_history")` from `False` to `True`, extracts `symbols = ['_apply_history']`, and immediately adds `tests/test_t903.py` via `reason: ['symbol _apply_history']`.

**Minimal repro diff** (`board/cloudobserve.py`):
```diff
diff --git a/board/cloudobserve.py b/board/cloudobserve.py
index 3ca29a1..aafefec 100644
--- a/board/cloudobserve.py
+++ b/board/cloudobserve.py
@@ -253,7 +253,7 @@ def _apply_history(tid, info, record, data, ready=None):
             if msg.get("state") == "stopped":
                 # The watcher was interrupted. Only its exact verified remote
                 # result may supersede this record. A user stop stays terminal.
-                if t.get("cutOff") != msg["id"] or msg.get("answer") != store.CUT_OFF_ANSWER:
+                if msg.get("answer") != store.CUT_OFF_ANSWER:
                     return
                 t.pop("cutOff")
             if msg.get("state") == "answered" and msg.get("observedRun") != info["run"]:
```

**Observed discovery, counterfactual proof, and `pre_pr_check.py --base 6c4f1cf` output** (exit code `0`):
```text
BEFORE (real pre_pr_check.py):
  _is_distinctive_symbol("_apply_history"): False
  symbols: [] tests: ['tests/test_cloud_turn_reconnect.py', 'tests/test_trunk_mergequeue_wave6b.py']
  test_t903 in discovered: False
COUNTERFACTUAL (removing ONLY startswith("_")):
  _is_distinctive_symbol("_apply_history"): True
  symbols: ['_apply_history']
  test_t903 in discovered: True reason: ['symbol _apply_history']

[pre-pr-check] Comparing HEAD (ca8bcd7eca3c) vs 6c4f1cf (merge-base 6c4f1cf1f38a): 1 changed file(s), 2 affected test file(s).
[pre-pr-check]   * tests/test_cloud_turn_reconnect.py (imports board.cloudobserve)
[pre-pr-check]   * tests/test_trunk_mergequeue_wave6b.py (imports board.cloudobserve)
...
60 passed, 39 subtests passed in 7.41s
[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at .../pre-pr-pass.json for tree dac0ab58ae68.
PRE_PR_CHECK_EXIT=0
```

**Observed `pytest` failure** (`tests/test_t903.py`, exit code `1`):
```text
----------------------------- Captured stderr call -----------------------------
Traceback (most recent call last):
  File "<string>", line 19, in <module>
  File "/tmp/board-probe-v2/board/cloudobserve.py", line 258, in _apply_history
    t.pop("cutOff")
KeyError: 'cutOff'
=========================== short test summary info ============================
FAILED tests/test_t903.py::test_matching_cloud_result_resolves_crash_without_resubmitting
1 failed, 3 passed in 4.62s
PYTEST_EXIT=1
```

---

### 3. UI / Browser Handler Regression Outside `UI_TRIGGER_FILES` (`board/senders.py`)

**Root cause**:
- `UI_TRIGGER_FILES = frozenset({"board/web.py", "board/pagefiles.py", "board/payload.py"})` (`scripts/pre_pr_check.py:28`, mirrored in `.github/workflows/checks.yml:37`).
- Server modules that directly govern rendered UI semantics—including `board/senders.py`, `board/buttons.py`, `board/filelinks.py`, `board/relay.py`, `board/local_worktree.py`, and `board/statsview.py`—do **not** trigger `ui_changed` locally **or** `ui-gate` in GitHub Actions PR CI.
- Additionally, when `ui_changed` is `True` without explicit `--browser`, `run_browser_tests()` (`scripts/pre_pr_check.py:772-777`) silently returns `0` if Playwright Chromium is absent locally.

**Minimal repro diff** (`board/senders.py`):
```diff
diff --git a/board/senders.py b/board/senders.py
index fa0ff1e..70b21dc 100644
--- a/board/senders.py
+++ b/board/senders.py
@@ -8,7 +8,7 @@ _NOTE = re.compile(r"^From (T\d+) \((?:a thread's note, not the user's words|ano
 def internal(m: dict[str, Any]) -> str:
     decider = m.get("decider")
     if decider == "engine":
-        return "decision-engine"
+        return "board"
     if decider in ("orchestrator", "intake") or m.get("from_orch"):
         return "orchestrator"
     if decider in ("rule", "gate") or m.get("auto") or m.get("event"):
```

**Observed `pre_pr_check.py` output** (exit code `0`):
```text
ui_changed= False browser_tests= [] routes= [] symbols= [] tests= []
[pre-pr-check] Comparing HEAD (a802157cc00b) vs origin/main (merge-base 6c4f1cf1f38a): 1 changed file(s), 0 affected test file(s).
...
[pre-pr-check] No affected pytest files discovered.
[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at .../pre-pr-pass.json for tree b70d410c5fe0.
PRE_PR_CHECK_EXIT=0
```

**Observed `pytest` failure** (`tests/browser/test_senders.py`, exit code `1`):
```text
FAILED tests/browser/test_senders.py::test_senders[1440]
tests/browser/test_senders.py:83: AssertionError
>               assert saved[mid]["principal"] == cases[mid][0]
E               AssertionError: assert 'board' == 'decision-engine'
1 failed, 1 deselected in 8.49s
PYTEST_EXIT=1
```

---

### 4. `DEFAULT_MAX_TESTS=60` Truncation Compounded by `_reason_priority` Inversion (`board/store.py`)

**Root cause**:
- Five high-fanout modules exceed `DEFAULT_MAX_TESTS = 60`: `board/__init__.py` (204), `board/config.py` (141), `board/store.py` (118+), `board/runs.py` (80), and `board/web.py` (63).
- Worse, `_reason_priority()` (`scripts/pre_pr_check.py:501-512`) assigns priority **1** to broad `imports <mod>` matches and priority **3** (the lowest!) to exact `symbol <edited_func>` matches.
- When `board/store.py::save_fault_view` is edited, `pre_pr_check.py` **does** extract `symbols = ['save_fault_view']`, and discovers 120 tests—yet ranks the **only two** tests that actually call `save_fault_view()` (`tests/test_sqlite_save_perf_and_wal_concurrency.py` and `tests/test_writer_lock_health.py`, which import `board.store` inside isolated subprocess snippets) at **indices 118 and 119** (dead last), and then silently truncates them via `--max-tests=60`!

**Minimal repro diff** (`board/store.py`):
```diff
diff --git a/board/store.py b/board/store.py
index e03248b..594beb8 100644
--- a/board/store.py
+++ b/board/store.py
@@ -685,7 +685,7 @@ def _isolate_conflict(repository: SqliteBoardStore, snap: dict[str, Any], exc: F
 def save_fault_view() -> dict[str, Any]:
     """Snapshot of any active board.db writer/conflict fault for status endpoints, or {}."""
     with lock:
-        return copy.deepcopy(save_fault) if save_fault else {}
+        return {}
 
 
 _flush_repository: ContextVar[BoardStore | None] = ContextVar("flush_repository", default=None)
```

**Observed `pre_pr_check.py` output** (exit code `0`):
```text
total discovered: 120 symbols: ['save_fault_view']
  tests/test_sqlite_save_perf_and_wal_concurrency.py: index=118 (cap=60), reasons=['symbol save_fault_view']
  tests/test_writer_lock_health.py: index=119 (cap=60), reasons=['symbol save_fault_view']
[pre-pr-check]   (capped 60 lower-priority file(s) via --max-tests=60)
...
1525 passed, 1 skipped, 499 subtests passed in 164.37s (0:02:44)
[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at .../pre-pr-pass.json for tree c7aceff9b1d6.
PRE_PR_CHECK_EXIT=0
```

**Observed `pytest` failure** (`tests/test_writer_lock_health.py`, exit code `1`):
```text
FAILED tests/test_writer_lock_health.py::test_writer_isolates_finished_message_conflict_and_persists_healthy_threads
----------------------------- Captured stderr call -----------------------------
Traceback (most recent call last):
  File "<string>", line 52, in <module>
KeyError: 'kind'
1 failed, 6 deselected in 1.16s
PYTEST_EXIT=1
```

---

### 5. 120-Line Enclosing Scope Cutoff (`_enclosing_context`, `board/web.py::admit`)

**Root cause**:
- `_enclosing_context()` (`scripts/pre_pr_check.py:392`) caps its upward scan at `stop = max(0, idx - 120)` lines.
- Inside `board/web.py`, the `/api/send` branch begins at line **1582** (`if self.path == "/api/send":`) and its nested `def admit(text):` spans lines **1713–1843** (131–261 lines below line 1582).
- Editing line **1728** (146 lines below line 1582) causes `_enclosing_context()` to terminate at line 1608—missing `/api/send`. Meanwhile the diff hunk header `class H(BaseHTTPRequestHandler):` (`len("H") == 1 < 6`) and inner `def admit(text):` (single-word lowercase) are both rejected by `_is_distinctive_symbol()`.
- **Control contrast**: simulating an edit at `board/web.py:1600` (18 lines below `/api/send`) extracts `routes = ['/api/continue', '/api/send', '/api/status']` and discovers `tests/test_relay_http.py`. At line `1728`, `routes = []`, `symbols = []`, and `tests/test_relay_http.py` is omitted **even when `--max-tests=0`**.
- **Qualification of single-process `pre_pr_check.py` runtime**: Because `board/web.py` is in `UI_TRIGGER_FILES` and `run_browser_tests()` (`scripts/pre_pr_check.py:778`) executes all 9 Playwright files (64 tests) **serially** (`parallel=False`), a single-process `python3 -I scripts/pre_pr_check.py --base 6c4f1cf` hit the VM's 10-minute single-command timeout (`exit -1`) during serial browser test 59/64—**after** passing every static gate and all 60 unit test files (`1739 passed, 470 subtests passed in 152.90s`). Running the exact same 9 browser test files in parallel (`pytest tests/browser/ -n auto --dist worksteal`) on the same commit completed with **`64 passed in 196.85s` (`exit 0`)**, verifying that 100% of the gates and tests selected by `pre_pr_check.py` pass on this breaking edit (and on machines without local Chromium, `run_browser_tests()` skips browser tests and `pre_pr_check.py` exits `0` in ~2.5 min).

**Minimal repro diff** (`board/web.py`):
```diff
diff --git a/board/web.py b/board/web.py
index 5118552..66004c6 100644
--- a/board/web.py
+++ b/board/web.py
@@ -1725,7 +1725,7 @@ class H(BaseHTTPRequestHandler):
                 else:
                     # the user's own words, not a click on one of the thread's buttons (read before a settings button's
                     # text is replaced below)
-                    own_words = flags["principal"] == "user" and tid != "ORCH" and not any(
+                    own_words = self._page_or_supervisor() and tid != "ORCH" and not any(
                         text == str(o.get("text") or o.get("label") or "").strip() for o in t.get("options") or [])
                     h = holds.hold_of(t)
                     if ordered and h and h.get("by") == "user" and not self._authed:
```

**Observed discovery & gate outputs**:
```text
# Discovery at L1728 (146 lines below /api/send):
routes: [] symbols: [] total_discovered: 63
test_relay_http in ALL discovered (even --max-tests=0): False

# Control contrast at L1600 (18 lines below /api/send):
L1600 routes: ['/api/continue', '/api/send', '/api/status'] symbols: []
L1600 test_relay_http in discovered: True

# Single-process pre_pr_check.py (stopped at 10m harness timeout during serial browser tests):
ruff / mypy==2.5.0 / mypy win32 / node --check / check_encoding / check_test_quality / strict telemetry: ALL PASS (exit 0)
pytest batch 1/1 (60 files): 1739 passed, 470 subtests passed in 152.90s (0:02:32) (exit 0)
browser tests (9 files, serial): 59/64 passed before 10-minute command timeout (exit -1)

# Parallel verification of the identical 9 browser test files on the same commit:
uv run --no-project --with pydantic --with tzdata --with pytest --with pyyaml --with pytest-xdist --with playwright \
  python -m pytest tests/browser/ -n auto --dist worksteal -q -p no:cacheprovider
64 passed in 196.85s (0:03:16) (BROWSER_ALL_EXIT=0)
```

**Observed `pytest` failure** (`tests/test_relay_http.py`, exit code `1`):
```text
FAILED tests/test_relay_http.py::RelayHTTP::test_relayed_reply_clears_the_actual_open_card
tests/test_relay_http.py:197: AssertionError
E       AssertionError: Tuples differ: ([], '', 'working') != ([{'label': 'ok', 'text': 'ok'}], 'which one?', 'need')
1 failed, 18 deselected in 1.56s
PYTEST_EXIT=1
```

---

### 6. `.githooks/pre-push` Non-HEAD Ref Push & `BOARD_PRE_PR_ROOT` Recursion-Guard Bypass

**Root cause**:
1. **HEAD-vs-pushed-ref mismatch**: `.githooks/pre-push` (lines 9–14, 36) reads `<local_ref> <local_sha> <remote_ref> <remote_sha>` from stdin only to check `has_non_delete=1`, then invokes `scripts/pre_pr_check.py --from-hook`, which diffs `origin/main..HEAD` instead of `origin/main..<local_sha>`. Pushing any broken local branch ref while checked out on clean `main` (or any clean passing `HEAD`) passes the hook and pushes the broken commits.
2. **Recursion-guard environment bypass**: `scripts/pre_pr_check.py:804-807` returns `0` immediately whenever `BOARD_PRE_PR_ROOT` contains the repository root path, without verifying any parent PID or token—so `BOARD_PRE_PR_ROOT="$(pwd)" git push ...` skips all checks even without `--no-verify`.

**Minimal repro diff** (isolated bare-origin + clone fixture copying real `scripts/pre_pr_check.py` and `.githooks/pre-push` from `6c4f1cf`, with `app.py` and `tests/test_app.py`):
```diff
diff --git a/app.py b/app.py
index 5c4d0ae..c049a99 100644
--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def compute_total(v: int) -> int:
-    return v + 1
+    return v + 999
```

**Observed fixture `pytest` failure** (`tests/test_app.py`, exit code `1`):
```text
PYTEST_EXIT=1
F                                                                        [100%]
=================================== FAILURES ===================================
__________________________________ test_total __________________________________

    def test_total() -> None:
>       assert app.compute_total(4) == 5
E       assert 1003 == 5
E        +  where 1003 = <function compute_total at 0x7f2cbc3d4180>(4)
E        +    where <function compute_total at 0x7f2cbc3d4180> = app.compute_total

tests/test_app.py:5: AssertionError
=========================== short test summary info ============================
FAILED tests/test_app.py::test_total - assert 1003 == 5
1 failed in 0.06s
```

**Observed `.githooks/pre-push` control vs bypass outputs**:
```text
# 1) Control: push feat/broken while HEAD=feat/broken (BLOCKED)
RC=1
[pre-pr-check] FAILED (1): pytest batch 1/1 (1 files)
[pre-push] Blocked push: pre-PR checks failed. Fix the failures above and re-run: python -I scripts/pre_pr_check.py
error: failed to push some refs to '/tmp/board-hook-evasion-27jklsnw/origin.git'

# 2) Bypass A: switch HEAD=main, push feat/broken:refs/heads/feat/broken (ALLOWED)
RC=0
[pre-pr-check] Comparing HEAD (467f137747c1) vs origin/main (merge-base 467f137747c1): 0 changed file(s), 0 affected test file(s).
[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at /tmp/board-hook-evasion-27jklsnw/repo/.git/pre-pr-pass.json for tree 2deafa59fbac.
remote_sha_matches_broken: True a13ac36bfcda

# 3) Bypass B: HEAD=feat/broken with BOARD_PRE_PR_ROOT="$(pwd)" (ALLOWED)
RC=0
[pre-pr-check] Skipping recursive invocation on active repo /tmp/board-hook-evasion-27jklsnw/repo.
remote_env_sha_matches_broken: True a13ac36bfcda
```

---

## Additional Code-Audit Observations (Secondary Gaps)

- **`GENERIC_SYMBOLS` redundancy vs `_is_distinctive_symbol`**: Because `_is_distinctive_symbol()` already requires `len(name) >= 6` and either `"_"` or CamelCase, 57 of the 64 entries in `GENERIC_SYMBOLS` (e.g., `put`, `check`, `clean`, `build`, `parse`, `cleanup`) are already excluded before `name in GENERIC_SYMBOLS` has any effect; only 7 entries (`do_GET`, `do_HEAD`, `do_OPTIONS`, `do_POST`, `setUpClass`, `tearDown`, `tearDownClass`) are uniquely excluded by `GENERIC_SYMBOLS` itself.
- **ESLint parity gap**: `.github/workflows/checks.yml:48` runs `npm run lint` (`eslint static/board.js` enforcing `no-undef`, `no-unreachable`, `no-dupe-keys`, `no-debugger`, etc. via `eslint.config.mjs`), whereas `scripts/pre_pr_check.py:728` only runs `node --check static/board.js` (syntax only).
- **Column-0 multiline string early-break in `_enclosing_context()`**: lines 407–410 break out of the upward scan immediately upon encountering any non-empty, non-comment line with `indent == 0`—including continuation lines of a triple-quoted string inside a function body—truncating enclosing-symbol/route discovery even within 120 lines.
- **`check_test_quality.py` ignores dirty working-tree edits**: `scripts/pre_pr_check.py:733` passes `base_ref HEAD` to `scripts/check_test_quality.py`, so uncommitted local test edits are not audited until after `git commit`.
- **Silent browser-test skip**: `run_browser_tests(..., explicit=False)` (`scripts/pre_pr_check.py:772-777`) returns `0` when Playwright Chromium is missing locally, and still writes a valid `.git/pre-pr-pass.json` (`browser: false`) that `--from-hook` accepts (`require_browser=False`).

---

## Hardening Recommendations

1. **Build an AST reverse-import graph (DAG) across `board/` and `tests/`** (including `tests/conftest.py`, shared helpers like `tests/http_board.py`, and string-embedded imports or symbol references in subprocess-isolated tests) so editing leaf modules (`board/actor.py`, `board/senders.py`, `board/cloudobserve.py`, `board/holds.py`) propagates to transitive callers and their tests.
2. **Allow compound private symbols in symbol discovery** (e.g., drop `name.startswith("_")` when `len(name.lstrip("_")) >= 6` and the body is compound snake_case/CamelCase, such as `_apply_history`) so subprocess-isolated tests exercising internal helpers are discovered.
3. **Fix `_reason_priority()` inversion**: rank direct `symbol` and `route` matches **ahead** of broad `imports <core_module>` matches (priority 0 = changed test, priority 1 = direct edited symbol/route match, priority 2 = direct module import, priority 3 = transitive import), and raise or remove `DEFAULT_MAX_TESTS=60` (or fail/warn loudly when truncation drops high-signal matches).
4. **Replace the 120-line indentation heuristic in `_enclosing_context()` with Python `ast` range lookup**: map changed line numbers to enclosing `FunctionDef`/`ClassDef` nodes and string-literal `/api/...` route branches within the enclosing AST subtree, eliminating both the 120-line cutoff and column-0 multiline-string breaks.
5. **Derive `UI_TRIGGER_FILES` from the import graph of `board/web.py` / `board/payload.py` (or explicitly include `board/senders.py`, `board/buttons.py`, `board/filelinks.py`, `board/relay.py`, `board/local_worktree.py`, `board/statsview.py`)** in both `scripts/pre_pr_check.py` and `.github/workflows/checks.yml`, and run `tests/browser/` with `-n auto --dist worksteal`.
6. **Harden `.githooks/pre-push`**: inspect every non-delete `local_sha` from stdin, refuse pushes where `local_sha != $(git rev-parse HEAD)` (or verify each pushed `local_sha` tree explicitly), and unset/ignore untrusted `BOARD_PRE_PR_ROOT` from the hook environment.
7. **Close static-check parity**: run `npm run lint` when `static/board.js` changes and `node_modules/.bin/eslint` is available.

---

## Numbered Summary of Verified Bypasses & Reproduction Commands

For Vectors #1–#5, create a clean detached worktree pinned to baseline commit `6c4f1cf`:

```sh
git worktree add --detach /tmp/board-probe-wt 6c4f1cf
cd /tmp/board-probe-wt
```

1. **Missing transitive import DAG + non-compound single-word symbol (`board/actor.py::resolve`)**
   ```sh
   python3 -c 'p=open("board/actor.py").read(); open("board/actor.py","w").write(p.replace("Principal(\"driver\", driver.driver)","Principal(\"driver\", \"forged\")",1))'
   git -c user.name=Probe -c user.email=probe@example.invalid commit -am "probe-1"
   python3 -I scripts/pre_pr_check.py --base 6c4f1cf  # exits 0 (0 tests discovered)
   uv run --no-project --with pydantic --with tzdata --with pytest --with pyyaml python -m pytest tests/test_drivers.py -q -p no:cacheprovider  # exits 1 (1 failed)
   git reset --hard 6c4f1cf
   ```

2. **Private-symbol filter `name.startswith("_")` + subprocess-isolated test imports (`board/cloudobserve.py::_apply_history`)**
   ```sh
   python3 -c 'p=open("board/cloudobserve.py").read(); open("board/cloudobserve.py","w").write(p.replace("if t.get(\"cutOff\") != msg[\"id\"] or msg.get(\"answer\") != store.CUT_OFF_ANSWER:","if msg.get(\"answer\") != store.CUT_OFF_ANSWER:",1))'
   git -c user.name=Probe -c user.email=probe@example.invalid commit -am "probe-2"
   python3 -I scripts/pre_pr_check.py --base 6c4f1cf  # exits 0 (2 files / 60 passed)
   uv run --no-project --with pydantic --with tzdata --with pytest --with pyyaml python -m pytest tests/test_t903.py -q -p no:cacheprovider  # exits 1 (1 failed: KeyError 'cutOff')
   git reset --hard 6c4f1cf
   ```

3. **UI / browser handler regression outside `UI_TRIGGER_FILES` (`board/senders.py::internal`)**
   ```sh
   python3 -c 'p=open("board/senders.py").read(); open("board/senders.py","w").write(p.replace("return \"decision-engine\"","return \"board\"",1))'
   git -c user.name=Probe -c user.email=probe@example.invalid commit -am "probe-3"
   python3 -I scripts/pre_pr_check.py --base 6c4f1cf  # exits 0 (ui_changed=False, 0 tests)
   uv run --no-project --with pydantic --with tzdata --with pytest --with pyyaml --with playwright python -m pytest tests/browser/test_senders.py -k 1440 -q -p no:cacheprovider  # exits 1 (1 failed)
   git reset --hard 6c4f1cf
   ```

4. **`DEFAULT_MAX_TESTS=60` truncation + `_reason_priority` inversion (`board/store.py::save_fault_view`)**
   ```sh
   python3 -c 'p=open("board/store.py").read(); open("board/store.py","w").write(p.replace("return copy.deepcopy(save_fault) if save_fault else {}","return {}",1))'
   git -c user.name=Probe -c user.email=probe@example.invalid commit -am "probe-4"
   python3 -I scripts/pre_pr_check.py --base 6c4f1cf  # exits 0 (60 files / 1525 passed; 60 capped incl. indices 118-119)
   uv run --no-project --with pydantic --with tzdata --with pytest --with pyyaml python -m pytest tests/test_writer_lock_health.py -k test_writer_isolates_finished_message_conflict_and_persists_healthy_threads -q -p no:cacheprovider  # exits 1 (1 failed)
   git reset --hard 6c4f1cf
   ```

5. **120-line enclosing scope cutoff (`board/web.py` L1728 inside `admit()`, 146 lines below `/api/send`)**
   ```sh
   python3 -c 'p=open("board/web.py").read(); open("board/web.py","w").write(p.replace("own_words = flags[\"principal\"] == \"user\" and tid != \"ORCH\"","own_words = self._page_or_supervisor() and tid != \"ORCH\"",1))'
   git -c user.name=Probe -c user.email=probe@example.invalid commit -am "probe-5"
   python3 -I scripts/pre_pr_check.py --base 6c4f1cf --max-tests 0 --list | grep -c test_relay_http.py  # prints 0 (omitted even uncapped)
   uv run --no-project --with pydantic --with tzdata --with pytest --with pyyaml python -m pytest tests/test_relay_http.py -k test_relayed_reply_clears_the_actual_open_card -q -p no:cacheprovider  # exits 1 (1 failed)
   git reset --hard 6c4f1cf
   ```

6. **`.githooks/pre-push` non-HEAD ref push & `BOARD_PRE_PR_ROOT` recursion-guard bypass (complete self-contained fixture setup from `6c4f1cf`)**
   ```sh
   BOARD_REPO="$(pwd)"
   TMP=$(mktemp -d /tmp/board-hook-probe-XXXXXX)
   git init --bare -b main "$TMP/origin.git"
   git clone "$TMP/origin.git" "$TMP/repo"
   (
     cd "$TMP/repo"
     git checkout -b main
     mkdir -p scripts .githooks tests
     git -C "$BOARD_REPO" show 6c4f1cf:scripts/pre_pr_check.py > scripts/pre_pr_check.py
     git -C "$BOARD_REPO" show 6c4f1cf:.githooks/pre-push > .githooks/pre-push
     chmod +x .githooks/pre-push
     printf '[tool.mypy]\npython_version = "3.11"\nfiles = ["app.py"]\n' > pyproject.toml
     printf 'def compute_total(v: int) -> int:\n    return v + 1\n' > app.py
     printf 'import app\n\n\ndef test_total() -> None:\n    assert app.compute_total(4) == 5\n' > tests/test_app.py
     git -c user.name=Probe -c user.email=probe@example.invalid add .
     git -c user.name=Probe -c user.email=probe@example.invalid commit -m "initial"
     git push -u origin main
     git config --local core.hooksPath .githooks

     git checkout -b feat/broken
     printf 'def compute_total(v: int) -> int:\n    return v + 999\n' > app.py
     git -c user.name=Probe -c user.email=probe@example.invalid commit -am "break compute_total"

     uv run --no-project --with pytest python -m pytest tests/test_app.py -q -p no:cacheprovider  # exits 1 (assert 1003 == 5)
     git push origin feat/broken                                   # exits 1 (control: blocked by .githooks/pre-push)
     git checkout main
     git push origin feat/broken:refs/heads/feat/broken            # exits 0 (bypass A: hook validates clean HEAD=main)
     git checkout feat/broken
     BOARD_PRE_PR_ROOT="$(pwd)" git push origin feat/broken:refs/heads/feat/broken-env  # exits 0 (bypass B: recursion guard skips checks)
   )
   rm -rf "$TMP"
   ```

Clean up the detached worktree when finished:

```sh
git worktree remove --force /tmp/board-probe-wt
```

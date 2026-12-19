# T980 — Integration Test Realism, Flakiness, and Coverage Gap Audit

## Audit Scope & Environment

- **Revision audited:** `2f4a97ede50997d859b768c829fdd6d7a59aac8a` (`origin/main`)
- **Audit branch:** `audit/t980-integration-test-audit`
- **Environment:** Linux (Ubuntu 24.04 x86_64), Python 3.12.16, pytest 9.2.0, Playwright + Chromium (`/usr/bin/google-chrome`), Git, Node 24
- **Inventory scanned:** All **229** `test_*.py` files under `tests/` (`220` top-level + `9` under `tests/browser/`), plus `tests/conftest.py`, `tests/http_board.py`, `tests/run_tmp.py`, `scripts/test_shard.py`, and `.github/workflows/*.yml`.
- **Observed execution evidence:**
  - 15 core integration test suites run directly (`323 passed, 73 subtests passed in 205.35s`)
  - 4 targeted isolation/leak reproduction harnesses (`run_tmp.py` temp-dir leaks, collection-order split, `os.environ` leaks, thread leaks)
  - Teardown latency micro-benchmark on `tests/test_mobile_auth.py` (`3 passed in 2.38s`: `0.50s` teardown vs `0.03s` call per test)
  - Sample Playwright browser run (`tests/browser/test_rename.py`, `tests/browser/test_answer_controls.py` with `BOARD_CHROMIUM=/usr/bin/google-chrome`: `3 passed in 15.66s`)
- **Platform limitation (unverified, not clean):** Windows-only tests and Win32 API paths (`test_windows_codex_restart.py`, `test_windows_browser_profile_lifecycle.py`, Windows ACLs in `test_continuity.py:1065`, Windows Job Object assertions in `test_restart_jobs.py:46-76`, and `scripts/restart-when-idle.ps1`) could not be executed on this Linux VM and remain **unverified on Windows**.

---

## Executive Summary & Clean-Area Accounting

Recent waves (`T673`, `T904`, `T905`, `T908`, `T913`, structural watchdog, and SQLite runs) substantially improved test authenticity. The following suites are **clean / high-realism references** that exercise real subprocesses, real loopback HTTP, real SQLite WAL, or real Git repos with minimal or zero mocking:

- **HTTP auth / OS peer identity / CSRF core:** `tests/test_security_http.py`, `tests/test_real_http_lifecycle.py`, `tests/test_caller_check.py`, `tests/test_unnamed_callers.py`, `tests/test_relay_http.py`, `tests/test_send_capacity_http.py` (all backed by `tests/http_board.py` spawning isolated `app.Server` + caller subprocesses).
- **SQLite WAL persistence & lock-release:** `tests/test_board_db.py`, `tests/test_sqlite_runs_persistence.py`, `tests/test_sqlite_save_perf_and_wal_concurrency.py`, `tests/test_real_state_persistence.py`, `tests/test_writer_lock_health.py`.
- **PR sweep & Git hook policy:** `tests/test_pr_sweep.py` (isolated process + real `gh` executable shim over loopback HTTP), `tests/test_git_config_hooks_policy.py`.
- **Whole-board restart & forced-restart reconciliation:** `tests/test_server_restart_http.py`, `tests/test_restart_continue_engines.py`, `tests/test_t905_auto_resume_cloud_recovery.py`, `tests/test_restart_jobs.py`.
- **Structural watchdog, storage cleanup & Windows staging verification core:** `tests/test_structural_watchdog.py`, `tests/test_storage_cleanup.py`, `tests/test_windows_staging_verify.py`, `tests/test_t908_orch_autosteer_and_closing_format.py`.

However, across the broader 229-file suite, **three systemic problem classes remain**:

1. **Fake boundaries in legacy and mid-tier integration suites:** **26 test files** bypass TCP/HTTP framing, `Host`/`Origin` CSRF checks, session cookies, and OS peer checks via `FakeRequest` or `object.__new__(web.H)`. Critical merge-queue, webhook, self-update, cloud-reconnect, and ORCH-intake integration suites still stub `runs.start_run`, `runs.spawn`, `store.save_and_push`, `cloudobserve.read`, `ghcalls`, and `policy` at 15–67 patch sites per file.
2. **Suite-wide isolation, timing, and teardown hazards:** `tests/run_tmp.py` is imported only by `tests/test_self_cleanup.py:17`, leaking temp directories for ~145 alphabetically earlier files and for 2 of 3 CI shards; `tests/conftest.py` leaves `os.environ["BOARD_DATA"]` and other env vars dirty across files; `tests/test_mobile_auth.py` burns ~80s in `serve_forever()` default `0.5s` shutdown polls (unranked in CI sharding); `tests/test_restart_keeps_timers.py` has a wall-clock sleep bug (`stamp(+14)` recomputed at line 288) plus a bare `time.sleep(25)`; **12 files** use `_free_port()` TOCTOU races; and `PyYAML` is an undeclared hard test dependency in `tests/test_trunk_mergequeue_wave6b.py:13`.
3. **High-value multi-module coverage gaps:** Simultaneous live `main` vs `staging` dual-environment isolation (and `promote(restart=True)` / `update_staging(restart=True)`), live `server.py` + `watchdog`/`cleanup` daemon interplay, end-to-end HTTP -> `steer_runner.py` -> SQLite/SSE ORCH steering and ORCH failover handover, 13 HTTP routes with zero real-socket coverage, live webhook -> background reconcile -> `startwhen` runner launch, live self-update -> restart handoff, and multi-process SQLite WAL contention.

---

## 1. Boundary Authenticity Audit (Faked vs Real Components)

Static scan across all 229 `test_*.py` files shows **131 files** directly mutate module globals (`store.*`, `runs.*`, `config.*`, `selfupdate.*`, etc.), **73 files** use `unittest.mock`, **29 files** define `Fake*`/`Stub*`/`Dummy*` classes, and **26 files** invoke `web.H` directly via `FakeRequest`/`object.__new__(web.H)` without a real socket.

### 1.1 HTTP Routes, Auth, and CSRF

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_security_http.py`, `tests/test_real_http_lifecycle.py`, `tests/test_relay_http.py`, `tests/test_caller_check.py`, `tests/test_unnamed_callers.py` | Real `app.Server` subprocess (`http_board.py`), real cookies, `Host`/`Origin` CSRF, real `/proc` OS peer identity (`peers.owner`), real SQLite | Provider CLIs replaced by stub executables | **High authenticity (clean).** |
| `tests/test_mobile_auth.py` | Real `ThreadingHTTPServer`, real HMAC-SHA512 PoP & Bearer auth, real SSE reconnect | `runs.start_run` stubbed to `None` (`:50`); `test_peer_denial_precedes_credentials` patches `web.H._agent` (`:180`) instead of spawning a registered peer process | **Medium-high.** Auth crypto and HTTP parsing are real, but peer-precedence is unit-stubbed rather than OS-peer verified. |
| `tests/test_security.py`, `tests/test_security_wave2a.py`, `tests/test_security_wave2b.py` | Mix of real `ThreadingHTTPServer` (`test_security.py`) and pure unit/mock tests | `test_security.py` stubs `runs.start_run`, `store.save_and_push`, `subprocess.run`, `agents.engine_missing`; `wave2a` mocks `sys.platform`, `ctypes.WinDLL`, `Path.read_text`, `os.readlink`, `subprocess.Popen`, `runs.tail` (20 patches); `wave2b` mocks `policy.command_verdict`, `policy.classify_command`, `decider.ENGINE` | **Mixed.** `wave2a`/`wave2b` verify logic branches, not real OS/socket/subprocess integration. |
| `tests/test_settings_sheet.py` | Real `settings.json` on disk | 27 `monkeypatch.setattr` calls replacing `store.state`, `store.procs`, `store.save_and_push`, `reviews.review_ready`, `runs._reserved`, `config.DATA` | **Low integration realism** — tests state assembly in-memory rather than live HTTP settings reload. |
| **26 `FakeRequest` / `object.__new__(web.H)` suites** (`test_batches.py`, `test_close_in_words.py`, `test_cloud_default.py`, `test_cloud_skills.py`, `test_cloud_threads.py`, `test_engine_per_thread.py`, `test_fewer_questions.py`, `test_followups.py`, `test_hold.py`, `test_orch_discard.py`, `test_orch_intake.py`, `test_order_ids.py`, `test_policy_flow.py`, `test_queue_delivery.py`, `test_queued_compact.py`, `test_repo_rules.py`, `test_review_limit.py`, `test_review_rounds.py`, `test_start_when.py`, `test_status_and_routing.py`, `test_steering.py`, `test_waiting_cards_and_always.py`, `test_waits.py`, plus `test_bridge_restart.py` `FakeGet`/`FakePost` and `test_cloud_turn_reconnect.py:94-115`) | Python route-handler body inside `web.H.do_GET`/`do_POST` | **Bypasses real TCP socket, `BaseHTTPRequestHandler` header/chunk parsing, `HOSTS`/`ORIGINS` mismatch handling, `Set-Cookie` / `Cookie` round-trip, `peers.owner` socket lookup, and `ThreadingHTTPServer` concurrency.** Most override `_agent()`, `_json()`, and `_refuse()` on the subclass. | **Fake HTTP boundary.** Route auth regressions (e.g. missing `Origin` or agent-refusal bypass) can slip past these tests. |

### 1.2 SQLite WAL Persistence & Concurrency

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_board_db.py`, `tests/test_sqlite_runs_persistence.py`, `tests/test_sqlite_save_perf_and_wal_concurrency.py`, `tests/test_real_state_persistence.py`, `tests/test_writer_lock_health.py` | Real SQLite WAL `board.db`, real `SqliteBoardStore`, real `store._writer` background thread, real incremental fast-path & lock-release checks | `test_board_db.py` injects a single `os.fsync` fault; `test_writer_lock_health.py` speeds up `WRITER_BACKOFF_*` | **High authenticity (clean).** Only gap is multi-process WAL contention (see Section 3.5). |
| `tests/test_durability_wave3a.py` | Real `ThreadingHTTPServer` in one section | 52 patches/monkeypatches (`store.state`, `store.log_decision`, `payload.feed`, `threading.Timer`, `continuity.*`, `store._after_place`) | **Mostly mocked unit/component tests**, not durable disk-crash integration. |
| `tests/test_live_saves_coalesce.py` | Real JSONL log file parsing in `runs._read_run` | Mocks `store.save_and_push`, `store.save_soon`, `runs.pid_alive`, `runs.reviewgate.still_passed` (6 patches); **never writes to SQLite** | **Fakes persistence boundary.** Proves coalescing call counts in memory, not WAL write coalescing under live load. |

### 1.3 Git Worktrees, Merge Queue, and PR Sweep

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_pr_sweep.py` | Isolated child Board process, real `git` repos, real `gh` executable shim talking to a loopback HTTP fixture server, real `decisions.jsonl` | GitHub API responses come from local HTTP fixture | **Gold-standard realism (clean).** |
| `tests/test_local_worktree.py` | Real `git init`/`worktree` repos on disk | 11 patches: stubs `runs.start_run`, `store.save_and_push`, `cleanup.test_boards`, `wt.git` (in lock/wait cases) | **Medium.** Git worktree mechanics are real, but `runs.start_run` -> worktree handoff & cleanup integration are stubbed. |
| `tests/test_trunk_mergequeue_wave6b.py` | Real `git` repo + real loopback HTTP in `test_cloud_trunk_direct_end_to_end_over_http` (`:707`) | **39 patches** across the main `Queue` suite: stubs `policy.repo_identity`, `policy.gh_target_is_identity`, `policy._gh_json`, `policy._merge_main_ci`, `policy.load`, `ownbranches.of`, `cloudmerge.RUN`, `cloudmerge.VIEW`, `store.log_decision` | **Heavily stubbed.** Only 1 of 19 tests exercises real HTTP/Git; core merge-queue decision matrix mocks the entire `gh`/`policy`/`cloudmerge` boundary. |
| `tests/test_ci_watch.py` | Real `git` repo in subset of tests | **28 direct attribute patches** replacing `ghcalls.RUNNER`, `ciwatch.MAIN_RUNS`, `ciwatch.OPEN_PRS`, `ciwatch.FAILURE`, `ciwatch.BRANCHES`, `ciwatch.REPO_OF`, `ciwatch._json`, `store.save_and_push`, `store.log_decision` | **Fakes GitHub, Git branch ownership, and persistence boundaries.** |
| `tests/test_cloud_merge.py`, `tests/test_merge_guards_wave4b.py`, `tests/test_merge_question_lock.py`, `tests/test_pr_recovery.py` | Real `git` repos in `test_cloud_merge.py` & `test_merge_question_lock.py` | Stub `ghcalls.RUNNER`/`json_call`, `cloudmerge.RUN`, `ciwatch.main_ci_state`, `policy._gh_json`, `runs.start_run`, `store.save_and_push`, `permissions.look_ahead` | **Medium-low.** Good policy logic coverage, weak real-subprocess/HTTP boundary proof. |

### 1.4 Cloud Runners, Reconnect, and Tombstones

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_remote_delivery.py` | 4 real sequential interpreter subprocesses sharing SQLite `board.db`, real `ThreadingHTTPServer`, real `cloudturns.claim` child subprocess | `delivery.resolve` fed synthetic history dict; `runs.stop_run` stubbed in historical phase | **High realism** for durable inbox/outbox/tombstone survival across restarts. |
| `tests/test_cloud_turn_reconnect.py` | Real SQLite `board.db` guards, receipts, tombstones, real `cloudturns.claim` subprocess, real `codex_cloud_runner.run()` | **33 mocks:** `abandon_request()` (`:93-115`) uses `object.__new__(web.H)` + mocks `store.save_and_push` and `runs.spawn`; `cloudobserve.read` is mocked instead of running `--board-observe` shim; `codex_cloud_runner.arguments` & `emit` are patched; `cloudobserve.summaries.summarize_then_settle` is mocked in `setUp` | **Mixed.** Strong SQLite guard/tombstone state machine tests, but **HTTP abandonment and external observe transport are faked**. |
| `tests/test_cloud_threads.py`, `tests/test_cloud_default.py`, `tests/test_cloud_skills.py` | Cloud routing & prompt assembly logic | **`test_cloud_threads.py` has 67 patches + `FakeRequest`:** mocks `cloud._git`, `cloud.ownbranches.of`, `runs.spawn`, `runs.tail`, `store.save_and_push`. `test_cloud_skills.py` (33 patches) and `test_cloud_default.py` (12 patches) likewise use `FakeRequest` | **Heavily mocked.** Does not prove real HTTP + real Git + real cloud runner process dispatch. |
| `tests/test_codex_cloud.py`, `tests/test_antigravity_cloud.py`, `tests/test_antigravity_engine.py` | Runner payload formatting, failover classification | `test_codex_cloud.py` (21 patches) & `test_antigravity_cloud.py` (27 patches + `FakeTerminal`) mock `missing()`, `cloud._git`, `cloud.handover`, `relay.Terminal`, `relay.time.sleep`, `store.log_decision`. All provider CLIs (`claude`, `codex`, `agy`, `pi`) across CI are Python shims or mocked — no real provider CLI wire protocol integration exists in automated tests. | **Component/unit level**, not live runner-to-Board integration. |

### 1.5 Webhooks (`board/trunk_webhooks.py`)

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_trunk_webhooks.py` | Real `app.Server` on loopback, real `http.client` POST to `/webhooks/trunk`, real Svix HMAC-SHA256 verification & secret rotation, real `startwhen` condition objects | **13 patches in `setUp` and tests:** disables real background threads (`startwhen.PR_BACKGROUND=False`, `trunk_webhooks.RECONCILE_BACKGROUND=False`), stubs `runs.start_run`, `trunk_webhooks.REPO_OF`, `BRANCHES`, `VIEW`, `cloudmerge.VIEW`/`RUN`, `policy.load`/`rules_for` | **Medium.** Auth/signature and webhook-to-state parsing are real over HTTP, but **background reconciliation, `gh` calls, merge-queue calls, and runner launch are all mocked**. |

### 1.6 Self-Update (`board/selfupdate.py`)

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_self_update.py` | Real bare `origin.git` + cloned `live` repo, real `git fetch` & fast-forward | **30 patches:** mocks `selfupdate.canary_check` -> `(True, "")`, `main_checks`, `main_green`, `runs.restart_board` -> list append, `store.state` in-memory | **Medium.** Exercises git update state machine, but fakes both the canary gate and the restart trigger. |
| `tests/test_selfupdate_canary_wave4a.py` | Real detached `git worktree` canary boot of `server.py` (`test_real_board`, 10.34s), real supervisor auto-rollback (`test_failure_after_restart_restores_lkg`) | **28 patches** in other methods (`pagefiles._git`, `adopt.root_of`, `store._alive`, `events.record_event`, `su._probe`) | **High realism** for canary/rollback primitives; still does not connect `/api/update-now` -> canary -> restart -> live HTTP recovery. |

### 1.7 Restart Handoff

| Suite | Real Components Exercised | Faked / Bypassed Boundaries | Risk / Authenticity Verdict |
|---|---|---|---|
| `tests/test_server_restart_http.py`, `tests/test_restart_continue_engines.py`, `tests/test_t905_auto_resume_cloud_recovery.py`, `tests/test_restart_jobs.py` | Real `server.py` subprocesses, real `/api/restart` handoff, real session-file consumption, real PID transition & SQLite durability | Stub provider CLI binary (`fake_claude`) | **High authenticity (clean on Linux; Windows Job Object paths unverified here).** |
| `tests/test_restart_keeps_timers.py` | One real multi-restart `server.py` subprocess test (`:261-330`) | **15 mocks** in the unit classes (`runs._enqueue`, `runs.start_run`, `runs.tail`, `store.save_and_push`, `summaries`, `decisions`, `buttons`) | **Mixed**, and the real-process test has a severe timing bug (see F-06). |
| `tests/test_bridge_restart.py` | Real `policy_hook.py` & `perm_mcp.py` HTTP retries against a local `ThreadingHTTPServer` | Uses `FakeBoard` HTTP responder (not real `web.H`), plus `FakeGet`/`FakePost` (`object.__new__(web.H)` style) and stubs `runs.start_run` | **Fakes the Board side of the restart contract.** Never tests real `perm_mcp`/`policy_hook` against a real restarting `server.py`. |
| `tests/test_continue_after_restart.py`, `tests/test_reattach_offset.py`, `tests/test_startup_reconcile.py` | In-memory state reconciliation logic | `test_continue_after_restart.py` stubs `runs.start_run` and `decisions.redecide_waiting`; `test_reattach_offset.py` has **17 mocks** (`save_and_push`, `save_soon`, `tail`, `free_slots`, `usage.*`, `summaries`, `decisions`, `buttons`, `classifier`); `test_startup_reconcile.py` is 21 lines of pure in-memory dict mutation without SQLite or HTTP | **Unit-level only**, despite testing restart-recovery behaviors. |

---

## 2. Order-Dependent, Timing-Sensitive, and Flaky Tests

### F-01 [High] Collection-order temp-directory leak & mid-collection `TMPDIR` mutation (`tests/run_tmp.py`)

- **Location:** `tests/run_tmp.py:11-16`, `tests/test_self_cleanup.py:17`, `tests/conftest.py:12`, and **104 test files** allocating module-level `TMP = tempfile.mkdtemp(...)` with no cleanup (`atexit`/`addModuleCleanup`/`shutil.rmtree`).
- **Root cause:** `tests/run_tmp.py` redirects `tempfile.tempdir` and `os.environ["TMPDIR"/"TEMP"/"TMP"]` into a single auto-cleaned `RUN_TMP` directory, **but `tests/conftest.py` never imports `run_tmp`**. Only `tests/test_self_cleanup.py:17` imports it. Consequently:
  1. During collection, every test file alphabetically before `test_self_cleanup.py` (~145 files) creates its module-level `TMP` in the outer `/tmp` (or `%TEMP%`) and leaks it permanently, along with `tests/conftest.py:12`'s `_NONE` directory.
  2. Halfway through collection, importing `test_self_cleanup.py` mutates `tempfile.tempdir` and `TMPDIR`/`TEMP`/`TMP` globally, creating a collection-order split between pre-`test_self_cleanup` and post-`test_self_cleanup` tests.
  3. Under CI's 3-way sharding (`scripts/test_shard.py --shard 1/2/3 --total 3`), **2 of the 3 shards never collect `test_self_cleanup.py` at all**, leaking every module-level temp dir and SQLite WAL file in those shards.
- **Observed reproduction:**
  ```sh
  # Without test_self_cleanup.py (simulating targeted runs or 2/3 CI shards):
  TMPDIR=$(mktemp -d) pytest -q tests/test_board_own_routes.py tests/test_hold.py
  # Observed leftovers in TMPDIR (3 dirs leaked after exit 0):
  # ['board-hold-test-klf189f4', 'board-own-routes-xs4seuga', 'board-test-settings-gj0ijv4x']

  # With test_self_cleanup.py in the middle:
  TMPDIR=$(mktemp -d) pytest -q tests/test_board_own_routes.py tests/test_self_cleanup.py tests/test_unnamed_callers.py
  # Observed leftovers in TMPDIR (2 dirs still leaked; only test_unnamed_callers was cleaned):
  # ['board-own-routes-dv6u1iz2', 'board-test-settings-moi1e8k4']
  ```

### F-02 [High] Incomplete `os.environ`, `sys.modules`, and SQLite snapshot isolation in `tests/conftest.py`

- **Location:** `tests/conftest.py:70-121` and **156 test files** mutating `os.environ[...]` at import time or mid-test.
- **Root causes:**
  1. `_restore_gate_environment()` (`tests/conftest.py:74`) restores only 7 keys (`BOARD_HOME`, `BOARD_DATA`, `BOARD_DIR`, `BOARD_THREAD`, `BOARD_RUN`, `BOARD_PORT`, `BOARD_CARD_WAIT`) **relative to the already-polluted state after module collection**. Any test file that sets `os.environ["BOARD_DATA"] = str(TMP)` at module top level leaves `BOARD_DATA` permanently pointing at the last-imported file's temp folder!
  2. Other keys mutated directly via `os.environ[...] = ...` (`BOARD_POLICY`, `BOARD_SELF_UPDATE`, `BOARD_MERGE_QUEUE`, `BOARD_SESSION`, `BOARD_NO_BROWSER`, `BOARD_CLEANUP`, `BOARD_MOBILE_BEARER_TOKEN`, `GH_REPO`, `PATH`, `HTTP_PROXY`, `HTTPS_PROXY`, `GIT_CONFIG_NOSYSTEM`) are not guarded by `conftest.py` at all — any test failure before manual `tearDown` leaks them to subsequent tests in the same xdist worker.
  3. `_own_board` (`tests/conftest.py:89-98`) swaps `sys.modules["board.*"]` per module, while `_own_snapshot` (`tests/conftest.py:100-121`) only clears `board.db` if the test module happens to expose a module-level global literally named `store`. Background daemon threads left running from module A that perform call-time imports (`from . import runs`) will bind to module B's `board.*` instances.
- **Observed reproduction:**
  ```sh
  python3 -c 'import os, pytest; b=dict(os.environ); pytest.main(["-q","tests/test_security.py","tests/test_security_wave2a.py","tests/test_repo_rules.py","tests/test_decision_bench.py","tests/test_cloud_merge.py"]); print({k:(b.get(k),os.environ.get(k)) for k in set(b)|set(os.environ) if b.get(k)!=os.environ.get(k)})'
  # Observed after exit 0 (123 passed):
  # {'BOARD_AUTHORITY': (None, '/tmp/board-test-settings-.../authority.md'),
  #  'BOARD_SETTINGS': (None, '/tmp/board-test-settings-.../board-settings.json'),
  #  'BOARD_DATA': (None, '/tmp/board-repo-rules-.../data'),
  #  'BOARD_POLICY': (None, 'strict')}
  ```

### F-03 [High] Undeclared hard test dependency (`PyYAML`)

- **Location:** `tests/test_trunk_mergequeue_wave6b.py:13` (`import yaml`) vs `pyproject.toml:6` (`dependencies = ["pydantic>=2.0,<3", ...]`).
- **Impact:** Running `pytest` in any clean environment installed from `pyproject.toml` fails collection immediately with `ModuleNotFoundError: No module named 'yaml'`. CI only passes because `.github/workflows/checks.yml:107` and `nightly-windows.yml:22` manually inject `--with pyyaml`.
- **Observed reproduction:**
  ```sh
  PYTHONPATH=/opt/pipx/venvs/pytest/lib/python3.12/site-packages python3 -m pytest -q tests/test_trunk_mergequeue_wave6b.py
  # Observed exit 2: tests/test_trunk_mergequeue_wave6b.py:13: ModuleNotFoundError: No module named 'yaml'
  ```

### F-04 [High] Ephemeral port TOCTOU races (`_free_port()`) across 12 integration suites

- **Location:**
  - `tests/test_dual_environment_workflow.py:58-61`
  - `tests/test_server_restart_http.py:61-63`
  - `tests/test_restart_continue_engines.py:34-37`
  - `tests/test_restart_keeps_timers.py:156-159`
  - `tests/test_windows_codex_restart.py:33-36`
  - `tests/test_followups_http.py:57`
  - `tests/test_stagnant_waiting_surface.py:269`
  - `tests/test_verification_scope_packet_http.py:107`
  - `tests/test_decisions_presets_and_env.py:17-20`
  - `tests/test_board_skills_marketplace.py:588`
  - `tests/browser/test_ui_e2e.py:86`
  - `tests/browser/test_concurrency_steering_ui.py:222`
- **Mechanism:** Each helper binds a temporary socket to `("127.0.0.1", 0)`, reads `sock.getsockname()[1]`, **closes the socket**, and then passes that port to a child `server.py` process via `BOARD_PORT`. Under `pytest-xdist -n auto --dist worksteal` (used in CI `ui-gate` and `tests-ubuntu-shard`), another concurrent worker or OS ephemeral client connection can claim the port between `close()` and child `bind()`, causing sporadic `EADDRINUSE` / `WinError 10048` startup failures. By contrast, `tests/http_board.py:41-48` binds `("127.0.0.1", 0)` directly inside the server process and prints the assigned port on stdout — zero TOCTOU window.

### F-05 [Medium-High] `serve_forever()` default `0.5s` poll interval causes ~80s teardown drag and CI shard skew

- **Location:** `tests/test_mobile_auth.py:58` (function-scoped `server` fixture across 166 parametrized tests), plus 25+ other `serve_forever` call sites without `args=(0.01,)` (including `test_bridge_restart.py:105`, `test_policy_hook.py:619`, `test_durability_wave3a.py:135`, `test_trunk_webhooks.py:56`, `test_dual_environment_workflow.py:107`, `test_writer_lock_health.py:92,275,522`, `test_pr_sweep.py:73,168`).
- **Root cause:** Python's `socketserver.BaseServer.serve_forever(poll_interval=0.5)` wakes `select()` only every 500ms to notice `shutdown()`. Because `test_mobile_auth.py` creates a fresh server per test function, **every test pays ~0.50s teardown for ~0.03s of actual work** (~80s total!). Furthermore, `tests/test_mobile_auth.py` is absent from `scripts/test_shard.py:WEIGHTS` and `tests/conftest.py:_SLOW_FILE_RANK` (weight defaults to `1`), causing severe tail latency in CI shards.
- **Observed reproduction:**
  ```sh
  PYTHONPATH=/opt/pipx/venvs/pytest/lib/python3.12/site-packages:/usr/lib/python3/dist-packages \
    python3 -m pytest -q --durations=10 -k "test_disabled_and_replay or test_state_and_fresh_sse_reconnect" tests/test_mobile_auth.py
  # Observed:
  # 0.50s teardown tests/test_mobile_auth.py::test_disabled_and_replay
  # 0.49s teardown tests/test_mobile_auth.py::test_state_and_fresh_sse_reconnect[bearer]
  # 0.49s teardown tests/test_mobile_auth.py::test_state_and_fresh_sse_reconnect[pop]
  # 0.03s call     tests/test_mobile_auth.py::test_state_and_fresh_sse_reconnect[pop]
  ```

### F-06 [Medium-High] Wall-clock sleep bug & bare `time.sleep(...)` race conditions

- **28 bare or ≥0.5s `time.sleep()` calls** exist across `tests/`. Highest-risk timing hazards:
  1. **`tests/test_restart_keeps_timers.py:266,288,317` (confirmed bug + flake risk):**
     - Line 266 sets `T1`'s `autoContinue.due = stamp(+14)`. If `self.start()` + `wait_for(...)` (line 278, timeout 40s) takes >14s on a loaded CI runner, `T1` fires during the first start and line 281 (`assertIn("autoContinue", ...)`) fails spuriously.
     - Line 288 executes `time.sleep(max(0, store.ts(stamp(+14)) - time.time()) + 1)` — **calling `stamp(+14)` a second time instead of storing the original `due` timestamp**, so it unconditionally sleeps 15s even after the deadline already passed, followed by a bare `time.sleep(25)` at line 317 (40s of pure wall-clock sleeping in one test!).
  2. **`tests/test_steering.py:290`:** `time.sleep(0.8)  # the agent is in its tool call now` writes the steer file after a blind 800ms sleep without waiting for a readiness file/event from `fake_claude.py`/`fake_pi.py`; under CPU contention, the steer can arrive before `init` or after the turn finishes.
  3. **`tests/test_live_saves_coalesce.py:39,42`:** `time.sleep(0.3)` and `time.sleep(0.6)` assert exact call counts (`1`, then `2`) against `SAVE_SOON_S = 0.2`; thread scheduling jitter >400ms turns `assertEqual(save.call_count, 2)` into a flake.
  4. **Additional bare sleeps waiting on timers/threads without event synchronization:** `tests/test_policy_flow.py:593,596` (`1.1s` × 2), `tests/test_review_gate.py:460,625,637` (`1.1s`, `0.3s`, `0.2s`), `tests/test_review_rechecks.py:243,245` (`1.1s` × 2), `tests/test_decision_engine.py:401,415,561,644,794` (`0.3s–0.5s`), `tests/test_decide_and_ask.py:132,149` (`0.4s`, `0.3s`), `tests/test_security.py:146,149,392` (`0.2s`, `0.2s`, `0.1s`), `tests/test_status_and_routing.py:273` (`0.3s`).

### F-07 [Medium] Unjoined threads and unclosed `HTTPServer` sockets

- **10 files** spawn `threading.Thread(...)` with zero `.join()` calls in the file (`tests/browser/test_file_reader.py`, `tests/test_agent_boundaries.py`, `tests/test_bridge_restart.py`, `tests/test_codex_local_work.py`, `tests/test_decide_and_ask.py`, `tests/test_message_via.py`, `tests/test_page_payload.py`, `tests/test_remote_delivery.py`, `tests/test_trunk_webhooks.py`, `tests/test_windows_codex_restart.py`). While `srv.shutdown()` blocks until `serve_forever()` returns when called, in-flight request handler threads (`ThreadingHTTPServer` spawns a thread per request) are **not** waited on unless `join()` / `server_close()` is enforced.
- **5 files** call `srv.shutdown()` without `srv.server_close()` (`tests/test_decision_engine.py`, `tests/test_message_via.py`, `tests/test_page_payload.py`, `tests/test_queued_message_and_card.py`, `tests/test_stats.py`), leaking bound listening sockets until garbage collection (especially painful on Windows with socket/file-handle limits).

### F-08 [Medium] Silent skips unguarded in CI (`BOARD_STRICT_SKIPS` unset)

- `tests/conftest.py:202` implements `BOARD_STRICT_SKIPS=1` to fail unexpected non-platform skips, **but neither `.github/workflows/checks.yml` nor `.github/workflows/nightly-windows.yml` sets `BOARD_STRICT_SKIPS=1`**.
- **29 test files** contain skip guards; notably 7 browser/DevTools tests (`test_click_during_update.py:93`, `test_idle_working_rows.py:120,129`, `test_open_questions.py:179`, `test_orch_lands_at_bottom.py:56`, `test_screen_card_fits.py:60`, `test_screens_end.py:61`, `test_truncated_titles.py:43`) silently self-skip if headless Chromium fails to return a DevTools port, masking broken browser harness regressions as green CI.

---

## 3. Critical Multi-Module Flows Lacking Integration Coverage

### 3.1 `staging` vs `main` Dual-Environment Workflows

`tests/test_dual_environment_workflow.py` validates `init_staging`, `update_staging`, `promote(..., restart=False)`, dotenv parsing, and starting a single isolated server. **Missing multi-module integration coverage:**

1. **Simultaneous live Main + live Staging on two ports:** No test runs two real `server.py` instances concurrently (Main with `self_update.mode="manual"`, Staging with `self_update.mode="auto"` + `BOARD_PAGE_FROM_DISK=1`) and verifies:
   - Port-scoped session cookie isolation (`board_session_<portA>` vs `board_session_<portB>` do not sign each other out or authenticate across ports);
   - Separate SQLite WAL databases with concurrent writes and zero cross-contamination;
   - `cleanup.sweep()` on one board never terminates or removes the live sibling board's process or temp/data dirs.
2. **`promote(..., restart=True)` and `update_staging(..., restart=True)` live handoff:** Every `promote()` call in `tests/test_dual_environment_workflow.py:323,339,345,358-380` passes `restart=False`. The live promote -> idle-aware restart path (`scripts/board_env.py` + `scripts/restart-when-idle.ps1` / live server swap + `/api/health` SHA transition) is completely untested.
3. **End-to-end cloud thread -> `WINDOWS VERIFY REQUEST` -> staging detached worktree -> `WINDOWS VERIFY RECEIPT` -> merge-gate unblock:** `tests/test_windows_staging_verify.py` verifies worktree execution and `/api/threads/win-verify` over HTTP, but stubs `runs.start_run`, `ghcalls.RUNNER`, `cloudmerge.RUN`, and `decisions.decide_next`. No test exercises the full multi-module flow from a cloud run answer emitting `WINDOWS VERIFY REQUEST` through real HTTP/SQLite/worktree execution, receipt delivery back into the thread, and unblocking `cloudmerge.request()` under `require_pass_for_merge=true`.

### 3.2 `watchdog` / `cleanup` / `storage` Interplay

`tests/test_structural_watchdog.py` (zero-mock) and `tests/test_storage_cleanup.py` cover their own invariants well in isolated runs. **Missing multi-module integration coverage:**

1. **Live `server.py` daemon integration for `watchdog.startup()` and `cleanup.loop()`:** `test_self_cleanup.py:593-605` mocks `app.threading.Thread` when testing `app.start_cleanup()`, and `test_structural_watchdog.py` runs `watchdog.run_once()`/`tick()` directly rather than booting a real `server.py` with `watchdog.startup()` + `cleanup.loop()` active under concurrent HTTP traffic and `store._writer` flushes.
2. **Disk-pressure -> watch event -> `/api/storage/cleanup` end-to-end under live server:** No test drives `storage.disk_pressure()` crossing warn/critical thresholds inside a running `server.py` -> emitting an ORCH watch event -> triggering `POST /api/storage/cleanup` while active worktrees/runs are executing, verifying zero deletion of live worktrees, active `cloudturns` guards, or `waitingWinVerify` worktrees.
3. **Watchdog <-> self-update / restart race:** No integration test verifies `watchdog.tick()` cleanly yields and releases locks/subprocesses when `quiet.RESTARTING` is set mid-sweep (preventing zombie `gh` or `--board-observe` children during server restart).

### 3.3 `ORCH` Steering, Parallel Intake, and Continuity Handover

1. **End-to-end real HTTP -> `steer_runner.py` -> streamed `board.steered` -> SQLite & SSE:** `test_t908_orch_autosteer_and_closing_format.py` verifies `POST /api/send` writes `<steerDir>/<id>.json` and launches real parallel intake, while `test_steering.py` exercises `steer_runner.py` in isolation with `time.sleep(0.8)` and fakes `web.H` (`FakeRequest`) for HTTP steering. **No single test connects real `POST /api/send` or `POST /api/steering` -> live `steer_runner.py` child -> streamed `board.steered` JSONL event -> `runs._read_run` -> committed `board.db` state + SSE push.**
2. **ORCH quota/limit failover & handover (`board/continuity.py` + `board/orch.py` + `board/runs.py`):** `tests/test_continuity.py` stubs 15 module attributes and never starts HTTP or ORCH intake. There is **no integration test** where a running ORCH hits a quota/limit error mid-turn while worker completions or user messages arrive, transitions cleanly to a fallback engine (e.g. Claude -> Codex or Antigravity) with handover context intact, preserves queued messages without double-dispatch, and persists cleanly across SQLite.
3. **ORCH discard / hold / engine-switch racing with active parallel intake (`board/intake.py`):** `tests/test_orch_intake.py` mocks `web.H` (`FakeRequest`), `runs.spawn`, `runs.start_run`, `steer.can_steer`, `steer.steer_into`, `intake.read`, and `intake.offer` (27 patches). No real-HTTP + real-subprocess test covers user `/api/stop`, `/api/threads/engine`, or `/api/threads/hold` arriving while an `intakeLane` child process is running.

### 3.4 Untested / Fake-Only HTTP Routes (13 of 74 Routes)

Cross-referencing all 74 routes in `board/web.py` against all 229 test files:

- **Zero HTTP handler tests (5 routes):**
  - `POST /api/decision-preset`
  - `POST /api/threads/from-text`
  - `POST /api/driver`
  - `POST /api/redecide` (only `web.needs_user` unit check in `test_board_menu.py:86` + JS string check in `test_index_ui.py`)
  - `POST /api/never-touch-test` (only `web.needs_user` unit check in `test_board_menu.py:95`)
- **Only tested via `FakeRequest` / `object.__new__(web.H)` — zero real-socket HTTP tests (8 routes):**
  - `POST /api/compact` (`test_queued_compact.py` only; `test_security_http.py` only sends malformed 400 types for `send`/`stop`/`steering`/`revoke`)
  - `POST /api/drop` (`test_queue_delivery.py`)
  - `POST /api/edit` (`test_queued_compact.py`)
  - `GET /api/folders` (`test_engine_per_thread.py`)
  - `POST /api/orch-rounds` (`test_review_rounds.py`)
  - `GET /api/github` (`test_gh_calls.py`)
  - `GET /api/stats/baselines` (`test_periods.py`)
  - `GET /api/stats/tokens` (`test_token_counts.py`)
- Additionally, `POST /api/steering` has only malformed-payload 400 validation in `test_security_http.py:17` and `FakeRequest` tests in `test_concurrency_steering_and_trust.py` — **no real-HTTP valid steering flow**.

### 3.5 Other High-Impact Cross-Module Gaps

1. **Webhook -> background reconciler -> `startwhen` wake -> real runner launch:** `tests/test_trunk_webhooks.py` disables `PR_BACKGROUND` and `RECONCILE_BACKGROUND` and stubs `runs.start_run`, `cloudmerge`, and `policy`. No test exercises a real Svix webhook POST (`pull_request.merged` / `pull_request.removed`) firing background reconciliation, unlocking a `startwhen`-deferred thread in SQLite, and spawning a real stub runner.
2. **Live self-update -> real canary -> real `/api/restart` -> post-restart `/api/health`:** `test_self_update.py` mocks `canary_check` and `runs.restart_board`, while `test_selfupdate_canary_wave4a.py` tests canary and supervisor rollback in isolation. No integration test exercises a live `server.py` executing `/api/update-now` (or auto-update tick) -> detached worktree canary -> git fast-forward -> process handoff -> new SHA reported at `/api/health` with cookie & `board.db` preserved.
3. **Real HTTP `/api/threads/cloud-request/abandon` + `--board-observe` shim + crash-restart tombstone replay:** `test_cloud_turn_reconnect.py` fakes `web.H` (`object.__new__(Request)`) and mocks `store.save_and_push` and `cloudobserve.read`.
4. **Multi-process SQLite WAL contention:** `test_sqlite_save_perf_and_wal_concurrency.py` stresses multi-threaded concurrency inside one Python process, but not multi-process contention (live `server.py` HTTP/SSE writes + concurrent child `codex_cloud_runner.py` / `cloudturns.claim` writes + WAL checkpoint truncation + busy-timeout recovery).
5. **Real `perm_mcp.py` / `policy_hook.py` against a real restarting `server.py`:** `test_bridge_restart.py` tests retry behavior against `FakeBoard` rather than a live `server.py` going through `503 restarting` -> new PID -> answering `/api/perm/peek` and `/api/perm/ask`.

---

## 4. Prioritized Remediation Tasks

### P0 — Eliminate Suite-Wide Flakiness, Leaks, and Broken Dependencies

1. **Import `tests/run_tmp.py` at the top of `tests/conftest.py` (before `_NONE = mkdtemp(...)`) and clean up `_NONE`:**
   - Fixes F-01 immediately for all 104 module-level `mkdtemp` files, targeted `pytest <file>` invocations, and all 3 CI shards.
   - Acceptance: `TMPDIR=$(mktemp -d) pytest -q tests/test_board_own_routes.py tests/test_hold.py` leaves `0` directories in `TMPDIR`.
2. **Declare `pyyaml` in `pyproject.toml` (e.g., `[project.optional-dependencies] dev/test`) or replace `yaml.safe_load` in `tests/test_trunk_mergequeue_wave6b.py`:**
   - Fixes F-03 so `pytest` works out of the box from `pyproject.toml` without ad-hoc CI `--with pyyaml` flags.
3. **Harden `tests/conftest.py` environment restoration:**
   - Snapshot full `os.environ` at session start (after `run_tmp` setup) and restore *all* `BOARD_*`, `GH_REPO`, `HTTP_PROXY`, `HTTPS_PROXY`, `GIT_CONFIG_NOSYSTEM`, and `PATH` mutations per test/module instead of only 7 keys (F-02).
4. **Fix `tests/test_mobile_auth.py` teardown bottleneck & `serve_forever(poll_interval=0.01)` across test servers:**
   - Pass `args=(0.01,)` (or switch `server` fixture in `test_mobile_auth.py` to module-scoped with per-test state reset), cutting `test_mobile_auth.py` from ~80s to ~5s, and audit the remaining ~25 `serve_forever` sites + 5 missing `server_close()` calls (F-05, F-07). Also update `scripts/test_shard.py:WEIGHTS` if any slow file remains unranked.
5. **Fix `tests/test_restart_keeps_timers.py:266,288,317` timing bug & replace blind sleeps in `tests/test_steering.py:290` / `tests/test_live_saves_coalesce.py:39,42`:**
   - Store the initial `due = stamp(+14)` variable instead of calling `stamp(+14)` twice; replace `time.sleep(25)` with a shorter configurable poll interval via env/setting; make `fake_claude.py`/`fake_pi.py` write a readiness marker before `test_steering.py` drops `s1.json` (F-06).

### P1 — Remove Port TOCTOU Races & Enforce Strict Skips in CI

6. **Eliminate `_free_port()` TOCTOU races in the 12 affected files (F-04):**
   - Support `BOARD_PORT=0` + writing the bound listening port to a readiness file (or stdout protocol as in `tests/http_board.py:41-48`) in `server.py` / `scripts/board_env.py` tests so child servers bind ephemeral ports directly without a close-then-rebind race.
7. **Enable `BOARD_STRICT_SKIPS=1` in `.github/workflows/checks.yml` and `nightly-windows.yml` (F-08):**
   - Prevents headless Chromium / Node / symlink environment regressions from silently skipping integration tests and reporting green CI.

### P2 — Close Highest-Risk Multi-Module Integration Coverage Gaps

8. **Add dual-environment live integration test (`Main` + `Staging` simultaneously):**
   - Boot two real `server.py` processes on isolated ports and `BOARD_DATA` dirs; verify port-scoped cookie isolation, concurrent SQLite WAL isolation, `cleanup.sweep()` sibling safety, and real `board_env.update_staging(..., restart=True)` / `promote(..., restart=True)` handoff (Section 3.1).
9. **Add end-to-end ORCH live steering, intake-race, and continuity failover integration tests:**
   - One real-HTTP (`app.Server`) + real `steer_runner.py` + real SQLite/SSE test covering `POST /api/send` / `POST /api/steering` -> `board.steered` -> committed state; one real failover test covering ORCH quota hit -> fallback engine handover with queued messages preserved; one test exercising `/api/stop` and `/api/threads/engine` mid-intake (Section 3.3).
10. **Add live `server.py` + `watchdog.startup()` + `cleanup.loop()` + `/api/storage/cleanup` integration test:**
    - Verify periodic watchdog & storage pressure watches under live HTTP traffic, clean shutdown on `quiet.RESTARTING`, and zero deletion of active worktrees / `observingCloud` guards / `waitingWinVerify` worktrees (Section 3.2).
11. **Add real-HTTP integration tests for the 13 uncovered/fake-only routes and live cloud-abandon / webhook / self-update flows:**
    - Cover `/api/decision-preset`, `/api/threads/from-text`, `/api/driver`, `/api/redecide`, `/api/never-touch-test`, `/api/compact`, `/api/drop`, `/api/edit`, `/api/folders`, `/api/orch-rounds`, `/api/github`, `/api/stats/baselines`, `/api/stats/tokens`, and `/api/threads/cloud-request/abandon` over `HTTPBoard` / real `app.Server` (Sections 3.4, 3.5).
    - Add one real `server.py` + `perm_mcp.py`/`policy_hook.py` live restart-bridge test, one real `/api/update-now` -> canary -> restart -> `/api/health` test, and one real Svix webhook -> background reconciler -> `startwhen` -> stub runner launch test (Section 3.5).

### P3 — Deepen Boundary Realism & Multi-Process Durability

12. **Replace `FakeRequest` / `object.__new__(web.H)` harnesses incrementally across the remaining 26 suites** (starting with `test_cloud_threads.py`, `test_orch_intake.py`, `test_steering.py`, `test_queue_delivery.py`, `test_policy_flow.py`, `test_status_and_routing.py`) using a shared fast `HTTPBoard` / loopback server fixture with `poll_interval=0.01`.
13. **Add multi-process SQLite WAL contention integration test:**
    - Drive concurrent HTTP writes in `server.py` alongside parallel child processes executing `cloudturns.claim`/`receipt` and WAL checkpoints, asserting zero `database is locked` errors and zero lost committed rows.
14. **Verify Windows-only restart, Job Object, ACL, and `restart-when-idle.ps1` flows on Windows staging:**
    - Execute `tests/test_restart_jobs.py`, `tests/test_windows_codex_restart.py`, `tests/test_windows_browser_profile_lifecycle.py`, `tests/test_windows_staging_verify.py`, and `tests/test_dual_environment_workflow.py` on Windows to clear the Linux-VM verification gap noted in Scope.

## Addendum — Status Re-check at `1cd2cc8` (2026-12-19)

The report above was merged in #939 (`851dddd`). Main has since gained 19 commits. Each finding was re-checked by static inspection against `origin/main` @ `1cd2cc8`:

| Finding / task | Status at `1cd2cc8` | Evidence |
|---|---|---|
| F-01 / P0-1 `run_tmp` not imported by `conftest.py` | **Open** | `tests/conftest.py:12` still calls `tempfile.mkdtemp` at import with no `run_tmp` import; `run_tmp` is referenced only by `tests/test_self_cleanup.py`, `tests/test_settings.py`. |
| F-02 / P0-3 partial env restoration | **Open** | `_restore_gate_environment` (`tests/conftest.py:71-83`) still snapshots a fixed key list. |
| F-03 / P0-2 undeclared PyYAML | **Open** | `tests/test_trunk_mergequeue_wave6b.py:13` `import yaml`; no `yaml` in `pyproject.toml`. |
| F-05 / P0-4 `test_mobile_auth.py` teardown | **Open** | `tests/test_mobile_auth.py:58` still `serve_forever` with the default 0.5 s poll. |
| F-06 / P0-5 timer/sleep races | **Open** | `tests/test_restart_keeps_timers.py` still calls `stamp(+14)` twice and `time.sleep(25)`; `tests/test_steering.py:290` (`0.8 s`) and `tests/test_live_saves_coalesce.py:39,42` unchanged. |
| F-04 / P1-6 `_free_port()` TOCTOU | **Open, changed set** (12 → 7 files) | Now: `test_board_skills_marketplace`, `test_decisions_presets_and_env`, `test_dual_environment_workflow`, `test_fixture_agent` (new, #961), `test_restart_continue_engines`, `test_waiting_tab_controls_http`, `test_windows_codex_restart`. |
| F-08 / P1-7 `BOARD_STRICT_SKIPS` in CI | **Open** | No workflow under `.github/workflows/` sets it. |
| P2-8 live Main + Staging | **Partly addressed** | #985 added `tests/test_staging_branch_workflow.py` (staging-branch flow, real git) and extended `test_dual_environment_workflow.py`; still no test booting two live `server.py` processes or exercising `promote/update_staging(restart=True)`. |
| P2-9 ORCH steering / handover | **Partly addressed** | #953 added `tests/test_orch_holds_and_steering.py` incl. a real `steer_runner.py` subprocess stop-file test (`:460-476`); no real-HTTP `POST /api/send` → `steer_runner` → SQLite/SSE end-to-end, no quota-failover handover test. |
| P2-10 watchdog + cleanup under live server | **Open** | `test_storage_cleanup.py` gained unit cases (#985) only. |
| P2-11 uncovered routes / webhook / self-update | **Open** | No new real-socket coverage for the 13 routes, Svix → `startwhen`, or `/api/update-now` → restart. |
| P3-12 `FakeRequest` harness replacement | **Open** | — |
| P3-13 multi-process SQLite WAL contention | **Partly addressed** | #961 `tests/test_fixture_agent.py:242+` boots real `server.py` + HTTP + SSE + SQLite WAL with chaos; it does not yet run parallel child-process `cloudturns.claim`/`receipt` writers asserting zero `database is locked`. (It also introduces a new `_free_port()` use — see F-04.) |
| P3-14 Windows-only verification | **Open** | Needs a Windows staging run. |

**Net:** all P0 and P1 items remain open and are the cheapest, highest-value fixes; P2/P3 have partial progress from #953, #961, #985.

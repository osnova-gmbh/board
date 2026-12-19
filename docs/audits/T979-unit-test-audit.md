# T979 · Board unit tests and nightly invariant coverage

## Re-check on staging, 2026-12-19

Checked `staging` at `877b569` (568 commits after #955) with Linux, CPython 3.13.18, pytest 9.1.1, Node 22.23.5, strict policy and a temporary `BOARD_DATA`. Ran the same commands as the original audit:

- Fuzz, `BOARD_FUZZ_ITERS=1000 BOARD_FUZZ_SEED=979`: **7 passed in 4.06s**, exit 0.
- `scripts/mutation_gate.py --min-kill 85`: **20/20 killed (100.00%)**, exit 0, JSON report written. **P0 below is resolved** by #984 (merged into main 2026-12-19 10:15 UTC). That change re-anchors M04, M10 and M11, points M06 at `test_send_clears_sending_after_error_so_next_send_works`, and adds `validate_mutations` (unique site plus selector collection) with `tests/test_mutation_gate.py`.
- `check_test_quality.py`: exit 0. The diff against main counted 562 tests, 0 pure source searches, 36 FakeRequest and 142 real HTTP/subprocess/browser, with 2,543 production lines and 603 added assertions. `--audit` counted 3,824 tests, 19 source searches, 338 FakeRequest and 805 real HTTP/subprocess/browser.
- Nightly runs (REST): the scheduled runs on 2026-12-17, 18 and 19 at 03:06 UTC failed. The 19 Dec mutation log shows the same `Unmodified HEAD failed ... test_send_button_and_box_never_depend_on_a_running_thread` error, on `2b8d5e87`, before #984 landed. The manual run `50495404212` at 13:52 UTC on `5a66ef50` passed all three jobs. In the 19 Dec scheduled run, the strict-mode **Gemini video review** step also failed. Tonight's 03:00 scheduled run on main will be the first scheduled run to include #984.
- **Still open:** the inventory is still 20 sentinels, with none for merge queue, cleanup or SQLite WAL/transactions. `test_paths_and_commands` still asserts only types and non-None. `test_startup_order`, `test_a_broken_ledger_never_stops_a_run`, `test_a_thread_the_orchestrator_makes_runs_at_once` and the `test_index_ui.py:416` fragment check have not been rewritten. P1 and P2 below therefore still stand. A 100% score covers only the domains that have sentinels.

**The mutation gate is blocked before scoring.** The 1,000-iteration fuzz suite passed, but randomized checks give little assurance about durable state or authorization decisions. Repair the three sentinels first. A lower threshold would leave the baseline failure intact.

## Cloud evidence

Audited `osnova-gmbh/board` main at `2b34674ad70ae57dfeac14f7d0edc19c26998f17` on branch `audit/t979-test-quality`. Linux, CPython 3.11.18, pytest 9.2.0, Node 24.22.3, strict policy, temporary Board data. Since the earlier audit at `2f4a97e`, the test diff covers the nightly walkthrough, CI watchdog and structural watchdog. The mutation script is unchanged.

```sh
export BOARD_DATA="$(mktemp -d)" BOARD_POLICY=strict
BOARD_FUZZ_ITERS=1000 BOARD_FUZZ_SEED=979 python -m pytest -q tests/test_fuzz_invariants.py
python -I scripts/mutation_gate.py --min-kill 85 --out /tmp/mutation-report.json
python -I scripts/check_test_quality.py
python -I scripts/check_test_quality.py --audit
```

- Fuzz exited 0 with **7 passed in 5.44s**, 1,000 iterations per test. See the domain table below.
- Mutation exited 1 with `Unmodified HEAD failed`, missing the M06 node below. No aggregate score or JSON was produced. The nightly upload runs even on failure but cannot recover a missing file.
- Quality exited 0 in both modes. The default diff against main had zero changed tests. Audit counted **3,672** top-level test definitions, **19** pure source searches, **337** using FakeRequest and **750** with HTTP, subprocess or browser indicators. Categories overlap.
- Supplemental Chromium checks in `tests/browser/test_ui_e2e.py` passed for `test_board` and both widths of `test_settings_four_tabs_persist` using isolated loopback servers. The settings rerun used system FFmpeg after Playwright's download returned 403. Inspected `01_desktop_1440_main.png` and `07_mobile_390_main.png` from the temporary UAT output. Desktop showed a sidebar, mobile a bottom composer and narrower rows. This sample exercises rendering and settings persistence. External provider and hosted CI behavior remain unverified by these tests.

## Mutation evidence

Diagnostic only — extract `git archive HEAD` to a temporary directory, import `scripts.mutation_gate`, and call `check(source, sorted({m.test for m in MUTATIONS if not m.name.startswith("M06")}))`. That baseline passed. Running `evaluate(source, m)` for **each original entry**, including M06, in separate copies gave **17/20 killed (85% of inventory), 0 survived, 3 errors**. All 17 executable mutants were killed. The gate rejects any error even at 85%. Its JUnit filter excludes skips and setup errors, though a failing test alone cannot establish the reason for the failure.

| Sentinels in scripts/mutation_gate.py:30–59 | Result | What changed |
|---|---|---|
| M01, M02, M03, M05 | Killed | Stale needs/completion, cost trend, closed panel |
| M04 | Error | `static/board.js:126` now uses `if(pt)` with a parent-title fallback. No `if(p&&p.title)` site |
| M06 | Error | `tests/test_send_never_hangs.py::PageNeverStuck::test_send_button_and_box_never_depend_on_a_running_thread` is absent. The send reset still exists at `static/board.js:1693` |
| M09, M11 | Killed | Internal fields, eager done history |
| M10 | Error | `board/payload.py:188` assigns `done_last`, no longer `done_last[tid]` |
| M12, M13, M14, M15, M16 | Killed | Unknown event, origin, cookie, outside reads, stats version |
| M17, M18, M19, M20, M21, M23 | Killed | Approval, open prose, closed question, prompt stdin, intake recovery, nested fences |

In disposable copies only, disabling the current parent-title return and replacing `nt["updated"] = done_last` with `pass` each yielded KILLED using the original selectors. See `tests/test_index_ui.py:268` and `tests/test_page_payload.py:91`. These probes are excluded from the inventory result.

## Test authenticity

Recursive AST scan of all 270 Python files under `tests/` found 3,712 functions named `test_*` in 231 test modules, including nested suites. Counts are definitions before parametrization. The scan flagged 16 functions with at least five direct calls to patch, patch.object, monkeypatch.setattr, Mock or MagicMock, and 64 without a direct assert statement, assert-prefixed call or pytest raises/warns/fail. These are review candidates. For example, `tests/test_screen_snap.py:86` delegates to geometry assertions. No constant assert statements or identical left/right expressions in first == or is comparisons were found. Semantic tautologies can still escape this scan. This was a suite-wide scan with targeted execution and manual review.

| Evidence under tests/ | Confidence boundary and recommended check |
|---|---|
| `test_durability_wave3a.py:158 test_startup_order` | Ten patches. The save stub appends a label and the thread stub raises StopIteration. Verifies ordering and lock release. Restart on a real temporary store and read the saved answer before worker dispatch. |
| `test_trunk_mergequeue_wave6b.py:707 test_cloud_trunk_direct_end_to_end_over_http` | Real Git, settings and loopback HTTP. Green main CI and branch ownership are supplied. Add stale-head and revocation responses between check and enqueue, assert no merge call. |
| `test_policy_flow.py:829 test_a_thread_the_orchestrator_makes_runs_at_once` | FakeRequest forces _browser true and _agent empty even when agent_post removes the cookie. Routing assertions cannot prove identity. Replay with a real socket and distinct browser, agent and unauthenticated headers. |
| `test_usage.py:130 test_a_broken_ledger_never_stops_a_run` | Checks only that calls return. A no-op implementation passes. Prove a write actually fails, then restore a writable path and verify a subsequent run is recorded. |
| `test_index_ui.py:416 test_a_parked_row_recommends_nothing_and_never_offers_accept` and `:424 test_buttons_under_an_unsummarized_answer_are_not_sticky` | JS/CSS fragments can remain in dead code. Assert the visible actions and scroll-relative button position in Chromium. |
| `test_fuzz_invariants.py:40 test_feed` and `test_page_payload.py:91 test_done_threads_lazy_load_messages_and_strip_internal_fields` | Both use the production THREAD_INTERNAL list to decide which keys must be absent. Removing a sensitive key from the list can weaken both checks together. Seed explicit forbidden keys independently. M09 tests bypass of the entire filter. |

The checker follows some local helpers but recognizes literal searches against only PAGE, HTML, CSS and SRC. Its diff gate needs at least 15 changed production lines in board/ or static/, at least one recognized added assertion and all of them classified as source searches. Zero assertions or one unrelated assertion bypass that condition. The audit mode reports counts only.

## Nightly coverage and follow-up work

`.github/workflows/nightly-fuzz-mutation.yml` schedules 03:00 UTC and manual runs. Separate Ubuntu jobs run the fuzz file with the run ID as seed, the fixed mutation list with an 85% threshold, and browser UAT with video review. The mutation job uses the fuzz defaults (80 iterations, seed 1729) when it selects fuzz tests. Ordinary test coverage elsewhere does not imply these jobs exercise the same failures.

| Domain | Nightly evidence | Missing property and suggested starting point |
|---|---|---|
| SQLite/store | `test_corrupt_state_shapes` checks malformed in-memory objects. M21 changes intake recovery. | No direct WAL or transaction mutant. Interrupt a writer, reopen and check atomic state and guard isolation using `test_sqlite_save_perf_and_wal_concurrency.py:126,200`. |
| Policy/permissions | `test_http` uses real loopback status checks for bad headers, traversal and malformed requests. M13–15 and M17 cover specific checks. `test_fences` checks idempotence and marker exclusion, M23 nested stripping. | `test_paths_and_commands:123` accepts arbitrary booleans and non-None verdicts and ignores both never-rule results. Generate labeled allow/deny cases for traversal, secrets, redirects and chained commands. |
| Cloud turns | `test_flush_unknown_events` checks event delivery with a substituted sink. M12 and M20 target events and prompts. | No turn identity or replay mutant. Reorder duplicate and stale completions across restart, require one matching terminal answer. Start at `test_cloud_turn_reconnect.py:117,141,166`. |
| Merge queue | No direct fuzz case or sentinel. | Mutate SHA binding and failed-queue handling. Require deduplication per head and no fallback admin merge in `test_trunk_mergequeue_wave6b.py:453,484,625`. |
| Payload | `test_feed` checks permissions, history, counts and timestamps. M09/M11 work, M10 is broken. | Delta checks at line 70 only compare sequence. Apply deltas to an independent client model and compare with a fresh snapshot after drops and reconnects. |
| Cleanup | No deletion-safety fuzz case or sentinel. | Dirty a worktree after planning, remove the final recheck in a mutant, require files to survive. Use disposable repos as in `test_storage_cleanup.py:107,234,260`. |

1. **P0 — Restore scoring.** Update M04 and M10 as probed. Add a send failure followed by a successful second send for M06. The hung-upload test at `test_send_never_hangs.py:64` only exercises uploadFiles. Validate every selector and unique site before the baseline, emit diagnostics on early exit, require 20 runnable entries, zero errors and at least 85% killed.
2. **P1 — Protect irreversible actions.** Implement the six table checks above, starting with deletion, authorization, durable writes and merge identity. Add one required sentinel per domain so an aggregate score cannot mask a lost safety check. Replay fixed regression seeds alongside the rotating seed.
3. **P2 — Improve signal.** Migrate the named handler and UI cases first. Give `test_text:113` labeled open/closed examples alongside type and length checks. Extend the checker to nested suites and report missing assertions after helper resolution. Keep explicit exceptions for genuine crash-only probes.

These are proposed implementation tasks. This audit changes documentation only.

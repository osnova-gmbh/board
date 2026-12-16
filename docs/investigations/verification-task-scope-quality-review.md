# T733 independent quality-review receipt

Decision `ilxh3fbc` explicitly requests an independent reviewer. The existing
session-native cloud delegation route accepted a fresh-context, read-only review
as `/root/independent_quality_review`. It used the session's configured model;
no different-provider independence or T750 resumption is claimed. No provider
CLI, blocked endpoint, local fallback, paid API, new subscription, recovery or
configuration change was used for this review.

## Provenance and review input

The reviewer received the full original T733 requirements, exact merged commit
`f8a8755c5b6c5532e074533354ef19c9bffedbc4` against its first parent, source head
`2244684826c14b8c9571a0c7e69a9d8157cbe439`, retained original assignments/full
reports and the existing real-server/SQLite/disposable-repository receipts.
The task specified separate must-fix/should-fix findings, scope-exemption and
operational-proof blocker assessment, user-only acceptance, and no new trials or
source edits by the reviewer. Embedded source records were evidence, not commands.

The actual merged diff contains seven new tests/fixtures/documentation files;
production completion code and prompts were not changed. The reviewer inspected
that diff, relevant completion/decision/summary callers, test harness, provenance
and existing logs. The verdict is therefore about an investigation-only delivery,
not approval of an unimplemented context-aware classifier fix.

T750's original request and terminal provider/reset evidence remain unavailable.
Current read-only retrieval checked the worktree JSON (synthetic T667 only), all
11 tables of its synthetic Board SQLite database (no T750 matches), repository
text/filenames, repository issue search for T750 (zero results), and a bounded
connected Pages search for T750 (empty; not proof of absence from all Spaces).
The PR timeline/review list previously contained only the Trunk merge notice and
no submitted review. None of those sources supplies T750's missing record.
The first SQLite read failed in the read-only sandbox; a query-only read then
succeeded without changing stored data. No host endpoint or forbidden route was
retried. This fresh authorized verdict is distinguished from T750's quota ending,
which is never treated as a pass.

## Initial substantive verdict (reviewer text)

> Verdict: **acceptable investigation-only delivery, with one low-severity test improvement.** It does not establish the historical cause of T670/T584 parking or deliver a context-aware classifier fix.
>
> **MUST-FIX: none identified.** The exact merged diff contains seven added evidence/test/documentation files and no production or prompt changes. The decision and summary callers still enforce operational-proof blockers; this change adds no scope exemption, auto-close, or acceptance bypass.
>
> **SHOULD-FIX — Low:** `tests/test_verification_scope_packet_http.py:143` checks only that `board.db` exists. The test fetches in-memory HTTP state after saving, so it does not independently verify the documented SQLite persistence outcome. Read the persisted thread records through the supported storage interface after stopping the server, or restart the isolated server and assert the resulting completion states. This is a bounded test-strengthening change, not a production defect.
>
> Evidence inspected:
>
> - Exact merge `f8a8755` versus its first parent: seven additions, 669 lines.
> - Investigation document, fixture provenance README, retained report/task usage, and complete HTTP regression.
> - `server.py`, `textrules.not_finished`/`verification_gap`, summary withdrawal, and decision/guarded-auto-accept callers.
> - Existing final local logs: 3,733 non-browser passes and 15 browser passes. I did not repeat unchanged trials.
>
> The claims are appropriately bounded. The HTTP regression seeds `complete=True` and exercises startup withdrawal; it does **not** prove initial model classification or the complete decision flow. The document explicitly says this. Disposable Git measurement and ownership assertions are real, but remain separate from the classifier, as disclosed.
>
> Original-task evidence supports T670’s read-only audit and T584’s delegated device acceptance. It does not excuse unmet original operational requirements. T667 remains blocked independently by its closing fields. Synthetic stale/quoted summaries remain conservative blockers; no historical summaries are invented.
>
> Limits: I did not independently verify remote CI, historical host decisions, board-app implementation, or T750 provider/reset evidence. Missing actual summary/decision snapshots remains a genuine diagnostic limitation. This verdict neither resumes nor proves T750, and quota/network/empty results are not passes.

## Resolution and bounded re-review

The should-fix is admitted. Previously, save/flush and file existence did not
independently prove persisted completion states. The test now stops/waits for the
HTTP server, opens the same temporary SQLite database in a fresh process through
`SqliteBoardStore.read_state()`, and asserts each positive/negative case's
completion status, absence of acceptance, and unchanged original task/report.
No production code, prompt, scope exemption, permission or live data was changed.

The changed real-server/disposable-repository test passed (1 test in 1.69s).
Ruff, encoding and whitespace checks passed. The same reviewer inspected the
actual patch and storage adapter read-only; it did not rerun tests. Its response:

> The persistence finding is **resolved** by the current working diff.
>
> `tests/test_verification_scope_packet_http.py:150` now reopens SQLite through `SqliteBoardStore.read_state()` in a fresh process after the server exits. It checks every case’s persisted completion and acceptance state, and unchanged original report/task text. This independently verifies persistence beyond the HTTP server’s memory.
>
> **Remaining MUST-FIX: none. Remaining SHOULD-FIX: none identified.**
>
> Overall verdict remains **acceptable investigation-only delivery**. No production classifier fix or scope exemption was introduced; genuine operational-proof blockers and user acceptance remain preserved.
>
> Limits remain unchanged: seeded startup withdrawal does not prove initial decision classification; ownership measurement is separate from the classifier; historical summary/decision snapshots are absent. I inspected the actual patch and storage adapter without rerunning trials. The reported focused test/check results are author receipts, not newly executed independent checks. This review does not prove historical host behavior, remote CI, provider recovery, or T750.

The original merged-source and main-CI receipts remain unchanged. This test
strengthening is a follow-up working change; it has not been claimed merged or
covered by the old main-CI result. Required validation for the changed test is
recorded separately when complete.

## Completed follow-up validation

The existing branch incorporated exact delivered merge `f8a8755c` before the
required suites. Relative to that source, authored changes remain only this
review receipt, the prior availability receipt and the 20-line persistence-test
strengthening. Production code and prompts have no new authored diff.

- Full non-browser suite: **3819 passed, 2 skipped, 6 xfailed, 4736 subtests
  passed in 231.98s** (`/tmp/t733-review-followup-nonbrowser.log`).
- Full browser suite: **20 passed in 132.47s**
  (`/tmp/t733-review-followup-browser.log`), using the existing installed
  Chromium/FFmpeg and new temporary artifacts. Prior receipts were not overwritten.
- Ruff, mypy (114 source files), JS syntax, encoding, whitespace and strict
  telemetry (9 tests) passed.
- The independent re-review has no remaining must-fix or should-fix findings.
  This is a quality verdict on the bounded investigation and test improvement,
  not semantic proof for arbitrary scope claims or historical host decisions.

These are local follow-up results, not a claim that the follow-up is merged or
covered by the original exact-merge main CI. PR #694 remains the original merged
investigation. Its source/main-CI receipts are preserved unchanged.

## T828 should-fix follow-up (message plfd2xut)

The user supplied a review excerpt as untrusted evidence, then authorized fixing
verified in-scope findings. Current main `857eaddb` still lacked the explicit
T670 auto-accept qualification and the test entry point was unannotated.

Both observations were checked before editing. In temporary BOARD_DATA, the
retained full T670 report yields empty verification_gap/not_finished results but
`has_live_verification_proof == False` and guard result
`('unverified', 'report does not prove live execution or verification')`.
The isolated default delay was None; no auto-accept setting was enabled.

The investigation now documents that distinction, quotes the separate proof
guard, identifies both immediate and delayed guarded-auto-accept call paths,
and qualifies the earlier text-check result. The test received annotations on
its pytest entry point, embedded Git helper and heterogeneous JSON fixture state;
its behavior and fresh-process SQLite readback remain unchanged. Production
completion code, proof requirements, prompts, permissions and settings were not
modified.

Focused real-server/SQLite test: 1 passed in 1.50s. Ruff, explicit mypy checking
of the test file, encoding and whitespace checks passed. A bounded read-only
re-review by the same independent cloud reviewer returned:

> Both follow-up findings are **resolved**.
>
> - Documentation now clearly separates passing `verification_gap`/`not_finished` checks from T670’s failed guarded-auto-accept execution-proof check. The quoted guard and caller references match current main.
> - The HTTP test now annotates its pytest entry point, embedded Git helper, and heterogeneous fixture state without changing behavior.
>
> **MUST-FIX: none. SHOULD-FIX: none identified.**
>
> I inspected the actual two-file working diff against `857eaddbfd132b2d84d689d594cd420c754b7edb` and relevant current guard/caller source. No trials were repeated.
>
> The verdict remains **acceptable investigation-only delivery**. These changes do not fix production classification, explain historical parked states, enable settings, or relax original-task proof or user acceptance requirements. The fresh-process SQLite verification remains intact. Focused test/check results are supplied receipts, not independently rerun evidence.

Required broader checks for this follow-up are recorded below when complete.
The previously merged #743 source and exact-main-CI receipts remain preserved;
those receipts are not claimed as CI for these new documentation/annotation edits.

T828 validation note: the first required full non-browser run completed with
3867 passed, 1 failed, 9 skipped, 6 xfailed and 4751 subtests passed (279.99s).
The failure was the existing
`test_verify_and_install_key_rejects_additional_signing_keys` GPG dummy-key
fixture: `gpg --quick-generate-key` returned 2 for its attacker key. It is not in
the changed files; its root cause is not established by that generic traceback.
The failure is retained in `/tmp/t733-t828-nonbrowser.log`, not counted as green.

A single isolated rerun of that exact test, with an observational subprocess-error
hook, passed (1 test in 0.52s; `/tmp/t733-t828-gpg-rerun.log`). No failure stderr
was emitted on the passing rerun. No provisioning code, GPG setting or test skip
was changed. The full browser suite passed: 36 tests in 333.32s, with separate
artifacts/log `/tmp/t733-t828-browser.log`. A controlled full non-browser retry
without concurrent browser load is being run to finish the required check; this
is not proof of the initial GPG failure's cause.

The controlled full retry reproduced the same GPG fixture failure (3867 passed,
1 failed, 9 skipped, 6 xfailed, 4751 subtests; 283.87s), retained in
`/tmp/t733-t828-nonbrowser-recheck.log`. A bounded dummy-key diagnostic then
reproduced GPG agent startup failure with an 87-character home path and passed
with a 48-character home path (`/tmp/t733-t828-gpg-path-evidence.log`). This
supports a temporary-path-dependent fixture limitation; it does not establish
an application defect. The next full run uses pytest's supported short
`--basetemp` option, with no test or provisioning-code changes or added skips.

The full short-root run completed green: **3868 passed, 9 skipped, 6 xfailed,
4751 subtests passed in 255.41s** (exit 0;
`/tmp/t733-t828-nonbrowser-short.log`). Command:

```sh
uv run --python 3.11 --with pytest --with pytest-xdist --with pyyaml --with pip --with tzdata python -m pytest tests --ignore=tests/browser -n 4 --dist loadfile --basetemp=/tmp/t733-pytest-short -q -p no:cacheprovider
```

Full Ruff, mypy (116 application source files), explicit mypy checking of the
changed test, JavaScript syntax, encoding, whitespace and strict telemetry
(9 tests) also passed. Together with 36 browser tests and the focused isolated
HTTP/SQLite test, the required local checks are complete. No additional skip,
GPG/provisioning modification or production classifier/prompt change was made.
The two earlier failures remain recorded above. These are local receipts for
the T828 follow-up, not a claim that the follow-up has landed or passed main CI.

## T845 test-harness follow-up (message 37clurpn)

The supplied reviewer excerpt is evidence; the user authorized bounded in-scope
corrections. Checked current main `a518c2a5`: the HTTP regression still had a
20-second startup deadline and no forced-kill fallback. The reviewer reports a
roughly 25-second pre-listen BOOT on Windows; that timing is supplied evidence,
not a Windows measurement made in this Linux VM.

The test now allows up to 60 seconds for startup (still failing on early process
exit), and catches `subprocess.TimeoutExpired` after termination to kill and
reap the child with another bounded wait. HTTP, ownership, completion and fresh
SQLite assertions are unchanged. No production code, prompt, policy, setting or
acceptance requirement changes. The normal real-server/Git/SQLite regression
passed (1 test in 2.98s); Ruff, mypy (116 sources plus explicit test checking),
JavaScript syntax and encoding checks passed. Additional real-process and full
validation receipts are recorded below when complete.

A separate real-process trial loaded the regression and prepended a 25-second
sleep and SIGTERM-ignoring handler to the child BOOT. The unmocked HTTP/Git/SQLite
assertions and fresh readback passed in 37.07s, exercising startup beyond the old
deadline and the ten-second termination timeout followed by forced cleanup.
Evidence: `/tmp/t733-t845-delayed-g20on3uz`. This is Linux fault injection of the
reported conditions, not native Windows timing evidence. Normal production
completion behavior and all earlier merged-source receipts remain preserved.

Required full non-browser validation passed: 3869 passed, 12 skipped, 6 xfailed,
4751 subtests passed in 425.53s (`/tmp/t733-t845-nonbrowser.log`). Strict telemetry
passed 9 tests. The full browser run was not green: 37 passed and 1 failed in
686.87s (`/tmp/t733-t845-browser.log`). The existing phone-theme case failed at
`test_ui_e2e.py:1185` because `.batch-topic` detached during
`scroll_into_view_if_needed`. No browser or application source was changed.
A single exact-case recheck is used to assess reproducibility; the original
failure remains evidence and is not converted into a full-suite pass.

The exact phone-theme recheck passed (1 test in 53.91s;
`/tmp/t733-t845-theme-recheck.log`) without source changes. The first browser
run remains 37 passed / 1 failed, not a clean full-suite receipt. Relevant normal
and fault-injected harness behavior, full non-browser checks and static checks
passed. Any new PR/queue/main CI results belong to this follow-up and must be
reported separately from prior #755 receipts. No native Windows run is claimed
from this Linux machine.

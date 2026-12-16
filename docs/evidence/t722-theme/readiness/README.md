# Theme Stats sampling readiness (order o6e52fa7)

## Initiating evidence and ownership

Root's retained latest-attempt log reports `test_theme_surfaces_and_persistence[390-844]` failed at `theme_contrast: assert samples, selector` for `.sc-grid>details,.sc-grid strong,.sc-grid small,.sc summary,.sc p,.sc label` at 2026-12-16T06:14:44Z. Run49731587212 attempt2, ui-gate153202865577, revision81b9140ec93c528803be884d94d0e33413fbfa8d: 1 failed,35 passed. This is absent rendered samples, not a measured low contrast ratio. Attempt1's separate snooze failure is not attributed to this cause; T830 owns it. API metadata confirms attempt2 failed. Newer main6477b826d04528bdfb5e667456468e9f56d82d8b's run49732882654 succeeded; that does not diagnose the earlier failure.

The exact failed test file and initial investigation-base6477b826 test file are byte-identical (SHA256 ccf7892c5403b3805ca6fe2993cd627c4bb89d9e50d39611f566bdf4b0c6b0cf). GitHub lists retained board-uat artifacts16967984114 and16967863299. Direct artifact retrieval was denied by the storage host; the GitHub connector produced a file reference, but materializing it also failed with `Tunnel connection failed: 403 Forbidden`. Signed URLs and credentials are omitted. The failed-run screenshots/video were therefore **not inspected locally**; the exact incident's transient DOM/network state cannot be reconstructed from them here. The initiating log observation is retained, not reclassified as a palette failure or explained away by later green results.

Only theme-owned functions/tests in tests/browser/test_ui_e2e.py change. No browser_fixture/page_replay, snooze function/path, application CSS/JS, colors, prompts, provider settings, CLI settings or network policies change.

## Proven source boundary and real-browser experiment

Settings `whoOpen` awaits `settingsOpen`, which fetches /api/run-settings (catalogue), /api/usage and policy before showing the dialog. Theme tab clicks therefore wait on an actual visible dialog. Stats differs: `dashShow(true)` unhides #dash and starts `dashLoad`; `dashLoad` intentionally retains existing #dash-body content while /api/stats is pending, then replaces it from the response. A cold `building` response causes application polling. A count of four cards is neither current-response completion nor visibility.

The new controlled HTTP regression uses a real isolated server and real Stats payload. It first loads four cards, closes Stats and demonstrates that the old count-only predicate still passes while the cards are hidden. The original theme_contrast must reject those empty rendered samples. On reopening, Playwright fetches the real refresh response but withholds delivery while asserting aria-busy=true and the old four cards still attached. After delivery the new readiness helper must return with all four cards visible and the old scorecard detached. No payload is fabricated and no sleep or retry-until-green is used.

`theme_open_stats` now waits for this navigation's successful real /api/stats scorecard response, response completion, visible dashboard, cleared aria-busy and all four visible cards. It then permits the existing screenshot and contrast measurement. `assert samples`, the complete selector, all 4.5:1 text and7:1 Accept thresholds, and every prior surface/persistence flow remain intact. This fixes the **proven stale-count readiness defect**. The unavailable incident artifacts prevent claiming it proves the sole cause of the historical failure; no missing application rendering was observed in the isolated trials.

## Trials

Baseline diagnostic-only parallel desktop/phone run:2 passed in31.94s. Controlled real-refresh four theme/viewport cases plus both full theme flows:6 passed in41.45s (before the explicit hidden-sample rejection assertion was added). Final fixed-count parallel trials and full repository/browser checks are recorded below when completed; no failed trial is silently skipped.

## Separate independent review limitation

The independent provider review remains blocked before model execution by enforced egress: `403 Forbidden: Domain forbidden` from the ordinary Codex Responses endpoint. Its exact sanitized receipt remains at task-branch commit43984b00d86d3a2644dd20704a3e1e15e1e09de7, docs/evidence/t722-theme/independent-review-dispatch.md. This runtime-test investigation does not change or bypass that limitation and does not claim an independent verdict.

Original theme PR691 merged at0dfc29b16734087eb15c60476cc86dad36042d19; exact original main run49703350804 passed all jobs including ui-gate and Windows. Those receipts remain historical and are not replaced by this follow-up.

The initiating ui-gate log was also retrieved through the GitHub connector, independently confirming `assert []`, the selector, timestamp and1 failed/35 passed summary; [exact excerpt](initiating-log-excerpt.txt). The ZIP bytes remain unavailable locally; retrieving the log does not imply screenshots were inspected.

The finalized controlled regression explicitly verifies empty hidden samples still raise. Fixed parallel round1:6 passed in85.86s under concurrent suite load. A diagnostic plugin replacing only theme_open_stats with its old count-only implementation made the new dark-phone regression fail: `observed == []` instead of the withheld-refresh observation. Thus the former helper returned before the current refresh was even observed. That deliberate negative-control failure is expected, not a passing application result or a silently skipped test. The source checkout was not changed by the plugin.


Fixed-count round2 stopped as prescribed:4 controlled refresh cases passed; both full flows failed earlier at #fv visibility (line1261), before Stats. Each reader waits for a real /api/file response using a30-second application request timeout, while the theme test previously started its5-second visibility deadline immediately after clicking. The owned theme flow now explicitly observes that response, asserts HTTP success and completion before checking the real dialog. No file-reader application code, shared fixture or replay helper changes. The first cycle is not relabeled green and round3 did not run after the failure. New verification follows this additional owned test-boundary correction.


The full browser run already started on6f5b303b (before the reader response barrier) finished with37 passed/3 failed: the same two #fv expectations and a separate test_board initial navigation timeout (`Page.goto`6000ms at line452). The latter is outside theme ownership; its navigation/fixture path is owned by T803 and remains untouched. At the time, the four-worker browser suite, four-worker regressions and four-worker planned theme trials overlapped on a cgroup capped at4 CPUs (`cpu.max=400000 100000`); this documents load context, not proof of the timeout's sole cause. Final full-suite validation will use the normal isolated suite schedule after these concurrent batches complete. No threshold or navigation timeout is increased.


After the reader barrier, the next fixed-count batch stopped in round1:5 passed/1 failed. The remaining failure was mobile batch scrolling before the reader/Stats sections: `Locator.scroll_into_view_if_needed: Element is not attached to the DOM`. Table SSE updates can replace the handle while Playwright waits for stability. The owned flow now resolves and scrolls the current batch heading atomically in one browser task, retaining a connected-heading assertion and the screenshot/contrast checks. This is a separate observed test interaction race; it is not claimed as the exact historical Stats failure. No shared rendering or lifecycle function changes.

The full non-browser run completed3868 passed/4751 subtests,9 platform/optional skips and6 existing policy xfails, with1 unrelated failure in test_verify_and_install_key_rejects_additional_signing_keys: the real temporary-home GPG attacker-key generation exited2. No runner-script or GPG configuration was changed. That result is retained pending an isolated diagnostic check and CI.


Final corrected fixed-count rounds: **6 passed in41.26s**, **6 passed in40.02s**, **6 passed in69.18s**:18 cases in three four-worker rounds, each containing both complete dual-theme flows and all four controlled refresh combinations. No round failed or was retried in that batch. [Measurements, errors, hashes and trial summaries](verification.json), [contact sheet](visual-review.png) and four untouched Stats screenshots are retained here. The original source colors and behavior remain unchanged; all prior surfaces and both themes are still exercised. The final type check passes116 files. The unrelated GPG test passed once under isolated load (0.26s); its earlier failure is not erased.

During checkpointing, configured CLI GitHub authentication expired (`GH_TOKEN` invalid; REST401; Git push could not read username). The existing GitHub connector for the PR author's account173820519 was available and fast-forwarded only t722-theme-readiness with an expected-head lease, force=false. Remote commitb613aee1ac5801d81146e3c31d64249b70e4b55a has the identical treec8f8b1ac420811cc0470a93ecdd794a4398e39d6 as local313ced151628b82c8ec9fe9dfa15422a8879f521. No credential, provider or network settings changed. Further checkpoints use that configured connector; no main push or force push.


Managed Git access subsequently recovered without changing any settings. The connector checkpoint was reconciled by an ordinary merge (no force push), all evidence including the large contact sheet was pushed, and maina518c2a5 was merged cleanly as5745fab1. Upstream T830 snooze persistence and T803 lifecycle changes were retained unchanged. The application assets did not change in that main interval. The pre-integration final full browser suite passed40/40 in215.46s; integrated-source CI run49746542888 passed all PR jobs including ui-gate (Windows is skipped by normal PR policy). Integrated local browser verification follows below.

The isolated full regression rerun again had3868 passed/4751 subtests and the same one GPG failure (12 platform skips,6 policy xfails). This was diagnosed against its **existing temporary test home**: gpg-agent exited2 with `socket name '/tmp/pytest-of-agent/pytest-39/popen-gw0/test_verify_and_install_key_re0/gnupg_attacker/S.gpg-agent.browser' is too long` (107 bytes). The identical untouched test with xdist and short `--basetemp=/tmp/t722-gpg-short` passed (0.88s). This establishes a test-environment Unix socket path limit rather than a runner/application defect. No GPG configuration or unowned test code changed; the final full local regression check uses a shorter isolated temporary root, retaining this initiating error.


## Final integrated validation

On source6f02bb3b008290206ee9bd85a956219e1a41315b (application/test source identical to integrated5745fab1; later changes are evidence only):

- Ruff, mypy (116 files), JavaScript syntax, encoding and strict-policy telemetry (9 tests) passed.
- Full browser suite with two workers: **42 passed** in195.57s, including both complete dual-theme flows, four controlled current-response cases, upstream normal/contended snooze persistence, and unchanged shared lifecycle paths.
- Full strict-policy regressions with four workers and short temporary root: **3869 passed,4751 subtests passed** in240.79s. The12 skips are existing Windows-only process/profile/file-sharing/access-list cases;6 KnownGaps policy xfails remain explicit. No failure was skipped. The prior long-path GPG failure remains above and was resolved by test-root length only.
- Three fixed four-worker rounds on the final owned theme code passed **18/18** cases; the earlier failed batches and expected old-readiness negative control remain recorded.
- Integrated CI run49747434293 on6f02bb3b passed all PR checks including ui-gate. Final evidence-only head CI is awaited before the merge request. Windows is normally skipped in PR CI and runs in queue/main.

[Final local summaries](final-checks.txt) retain the exact totals and skip/xfail reasons. Current-main integration retains T830/T803 changes unchanged. No production code, CSS colors, prompts, provider configuration, network policy or live Board state changed. The historical Stats incident's missing DOM/network detail remains a stated limit; controlled real HTTP proves the fixed readiness gap, not an invented low-ratio or application-palette defect.

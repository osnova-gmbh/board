# Windows baseline comparison for complete approval input

## Scope and result

No regression caused by the approval-input correction was reproduced. This is a
**documentation/evidence change only**: no application code, generated decision
prompt, permission rule, receipt matcher or test assertion changed during this
triage. The underlying PR changes both application code and generated approval
prompts as described in [the boundary diagnosis](readable-review-boundary.md).

The original complete Windows run had 3832 passes, 10 failures and 10 setup
errors. All 20 affected cases were then run on both PR 721's exact queried base,
`91032655ddfe62443f433927eaecee20fc926b2b`, and implementation head,
`3d7d34599ad4e707eea7b355d763ceac8ebbfedb`. The original branch point is
`3ce7851884277ed4ce7ea4115a2e7b4589d8e750`; none of the compared failing tests or
their browser fixtures changed between that point and the queried base.

The [structured evidence](readable-review-windows-triage.json) retains all 80
case outcomes, exact pytest node selections/switches, revisions, elapsed times
and hashes of 16 byte-identical test/UI fixture files. It contains synthetic
outcomes, no host paths, private captured requests or original identifying data.
Keep these two evidence documents for independent review. Raw temporary test
data and inert source exports are local scratch material, not PR contents.

## Reproduction controls

- Python 3.11.14 on Windows; the same task-local Python/dependencies and installed
  Chrome were used for both revisions. No global installation or PC change.
- `git archive` source exports, not clones or additional worktrees, occupied
  equal-length `base` and `head` paths under the assigned worktree. No export
  contained live Board data. Tests were unmodified.
- Every invocation had separate `BOARD_DATA`, `BOARD_SETTINGS`, `BOARD_AUTHORITY`,
  `TEMP` and `TMP`, with `BOARD_POLICY=strict`. The tests' own fresh-state
  assertions and real loopback/browser behavior remained enabled.
- First pair: base then head, serial. Second pair: head then base, using the
  repository CI switches `-n 4 --dist loadfile --no-loadscope-reorder`.
  Every command also used `-I -m pytest`, `-q --tb=short -p no:cacheprovider`
  and JUnit output. The JSON lists the 12 node selections expanding to 20 cases.
- No model call, original reviewer task, opaque-input decoder, refused launch,
  alternate review route, live Board restart or host state mutation occurred.

| Source / mode | Passed | Failed | Setup errors | Skipped |
| --- | ---: | ---: | ---: | ---: |
| Base / serial | 17 | 3 | 0 | 0 |
| Head / serial | 18 | 2 | 0 | 0 |
| Head / four workers | 17 | 3 | 0 | 0 |
| Base / four workers | 16 | 4 | 0 | 0 |

## Each original failure and setup group

P means passed; L means `WinError 32` during browser-profile removal; S means
`WinError 1314` at symlink creation; C means the command-length assertion.

| Original case(s) | Base serial | Head serial | Head four | Base four | Assessment / existing owner |
| --- | --- | --- | --- | --- | --- |
| `RowLine.test_no_review_line_when_the_review_is_closed` | P | P | P | P | Original `_queue.Empty` not reproduced; browser fixture boundary, T803 |
| `RowLine.test_the_page_shows_in_review_by` | L | P | P | P | Base profile lock reproduced; original `_queue.Empty` cause remains unproven, T803 |
| `CardFits.test_desktop_width`, `test_phone_width` | P / P | P / P | P / P | L / L | Both base profile-lock failures reproduced, T803 |
| `ButtonRowInABrowser.test_not_now_keeps_its_width` | P | P | L | P | Intermittent head profile lock; same fixture and baseline lock category, T803 |
| `Routes.test_swap_after_discovery` | S | S | S | S | Deterministic pre-existing privilege requirement, T798; independent review T804 |
| `CountInAChat.test_count_and_order`, `OrchLandsAtBottom.test_landing`, `ScreensEndClamp.test_past_the_last_card_stays_in_screens` | P / P / P | P / P / P | P / P / P | P / P / P | Original exact profile-lock failures not reproduced in these cases, T803 |
| Five `EachScreenLiesExactlyInPlace` setup-error cases | 5 P | 5 P | 5 P | 5 P | Original shared setup cleanup failure not reproduced, T803 |
| Five `CutTextShowsInFullOnHover` setup-error cases | 5 P | 5 P | 5 P | 5 P | Original shared setup cleanup failure not reproduced, T803 |
| `Rules.test_the_orchestrators_command_line_fits_windows` | C | C | C | C | Both sources measure 14001 against 12000; pre-existing path sensitivity, T799; review T805 |

The baseline evidence establishes pre-existing symlink and command-budget
failures, and intermittent profile-lock failures on unchanged fixture code. It
does **not** establish a baseline reproduction of every original individual lock
failure, either original `_queue.Empty`, or either original class-setup failure.
No clean full Windows backend run is claimed, and a passing isolated case does
not erase its earlier failure. No failure was skipped, suppressed or given a
looser threshold.

## Source trace and ownership limits

`tests/browser_fixture.py:69` starts the real browser and discards stdout/stderr.
At lines 82–85, an exited parent with an empty result queue raises `_queue.Empty`.
Its cleanup at lines 87–94 terminates and waits for that parent process:
`if browser.poll() is None: browser.terminate()`. It does not wait for the full
profile-owning child tree. The base and head contain identical bytes here.
Observed `WinError 32` occurs later when the caller's `TemporaryDirectory`
removes the profile: `tests/page_replay.py:100` / `:121`,
`tests/test_screen_snap.py:65`, `tests/test_truncated_titles.py:48`, and the other
browser tests' equivalent context managers. This identifies the shared browser
lifecycle boundary; it does not prove why the original parent exited without a
result. T803 already owns Windows test browser-profile cleanup in
`tests/browser_fixture.py`; its worktree was inspected read-only. No duplicate
implementation or overlapping fix was made here.

`tests/test_file_links.py:224` calls `path.symlink_to(SECRET_OUT)` without a
restricted-Windows alternative; both sources fail before the subsequent 404
security assertion. T798's separate file-swap test work owns this portability
case. This triage does not remove or weaken the protected-file checks.

`tests/test_settings.py:114` asserts
`self.assertLess(sum(len(a) + 3 for a in args), 12000)`. Both equal-length
source/data layouts produce exactly 14001. The original worktree run produced
12244: the absolute test/source paths differ, so that number is not comparable
as a source regression. The test constructs arguments through
`board/agents.py:555` and `board/engines/claude.py:173`; it does not launch a
model. T799 owns fixture-path stabilization, with T805 reviewing it. No shell
limit, production policy or command check changed here.

T619's approval-receipt matching remains separate and unchanged. T764's refused
review, commit, upload and separate Git-hook permission card remain unresolved.
The required independent quality/security rechecks and PR landing are still
open. Board has not been restarted; this triage adds evidence and cannot change
the running process or restore upstream opaque reviewer plaintext.

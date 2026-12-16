# Skip and historical-failure reconciliation — decision llwjdqjm

Target4339f6d91260e1d5fd89b79c25765c06ec3bffb2 remains current at dispatch. Prior final CONCERNS is a completed quality review with limitations, not a pending implementation finding.

## Nine skipped cases — identities and reasons

Important correction to shorthand “exact-head CI”: workflow49736708126 belongs to PR head4339f6d but checks out **5f0041281f673b89c3a73bfaa9be53de7b86f89c**, the actual PR test merge (parents6477b826 and4339f6d). Job153215432847.log:101,119 records checkout/merge. Main adds tests and changes shard weights; therefore9 CI skips are not nine skipped tests in the standalone4339f6d tree. Admission/prompt/gate sources and shared boundary fixtures compared here have zero diff between head and merge. Local real49 repository tests and independent6 ran the exact head; full CI is integration-tree coverage, not a claim that main's additional code is in the PR head.

Original quiet CI logs record counts, not node/reason reports. To avoid inventing those reasons, identify_skips.py exports immutable CI merge with git archive into an isolated temporary folder and executes the three Windows-only selections with `pytest -v -rs -p no:cacheprovider`. Actual outcome in skips.txt: **9 skipped,1.38s**, all for platform reasons below. This corroborates the exact9 deterministic guards; it does not purport to recover missing original verbose logs. The original totals1/7/1 match the merge-tree shard placements (see shard-audit.txt).

| Test node (under tests/) | Recorded/reproduced reason and source |
| --- | --- |
| test_continuity.py::CodexDefaults::test_a_folder_codex_writes_in_names_this_user | merge source:942 `@unittest.skipUnless(sys.platform == "win32", "Windows access lists")` |
| test_save_when_state_is_held.py::Held::test_a_real_reader_without_share_delete | :98 `@unittest.skipUnless(sys.platform == "win32", "Windows file sharing")` |
| test_windows_browser_profile_lifecycle.py::test_repeated_success_releases_profile_and_processes[missing-browser] | merge source:13 `pytest.mark.skipif(os.name != "nt", reason="Windows only: native process jobs and profile file sharing")` |
| same module::test_timeout_cleans_each_retry_before_profile_removal[missing-browser] | same Windows-only guard |
| same module::test_exception_releases_profile_and_preserves_diagnostics[missing-browser-exception] | same Windows-only guard |
| same module::test_exception_releases_profile_and_preserves_diagnostics[missing-browser-exception-and-cleanup-error] | same Windows-only guard |
| same module::test_another_browser_and_its_profile_are_untouched[missing-browser] | same Windows-only guard |
| same module::test_launch_failure_and_profile_ownership_checks[missing-browser] | same Windows-only guard |
| same module::test_shutdown_transport_error_still_waits_for_real_exit[missing-browser] | same Windows-only guard |

`missing-browser` is the Linux parameter ID because only Windows executable paths are offered. The actual skip reason is os.name!=nt, not a hidden failed browser installation or missing approval model. First two cases are Windows ACL/reader sharing; seven are T803's separate native browser process/profile fixture work introduced on main. They do not contain or skip the generic approval JSON, metadata fence, admission-size or resumed-record tests. T803 ownership preserved; no lifecycle implementation duplicated. T798/T799 remain symlink/command-budget owners, not owners of these9skip guards by assumption.

## Historical failures, recorded facts versus cause

- At782357e, `tests/test_guard_reads_prohibitions.py::Speed::test_a_long_instruction_reads_fast:321`:30000-character check1.4172628849999s versus1s threshold. This is the recorded failure reason; no demonstrated underlying concurrency cause. Unchanged threshold subsequently passed isolated and full integration runs. No changed gate/prompt assertion remains untested because of it.
- At782357e, `tests/browser/test_ui_e2e.py::test_board:458`: Page.screenshot6000ms timeout in exception handler. Initiating exception was lost; never infer that it was solely a screenshot issue. Instrumented later runs observe before :457 and passed; current integration browser36pass includes this scenario. Cause unknown is a historical diagnostic limit, not a current reproduced product defect.
- Native run49728065054 at3d7d345, `tests/test_self_cleanup.py::TestBoards::test_a_server_whose_launcher_has_ended_is_still_stopped_and_its_folder_kept_while_it_runs:329`: `self.assertFalse(ddata.exists())` failed after real PID stop. Isolated native case and later full native49730486030 at1ed93835 passed; current exact-head approval worker cleanup tests join processes before temp removal. Original cleanup cause not proven; no assignment to T798/T799/T803 without evidence. ORCH coordinates existing cleanup ownership if readiness requires investigation, T793 validation.
- Author original Windows20cases are separately reconciled in docs/readable-review-windows-triage.md:56-72: deterministic symlink WinError1314 and command-length14001>=12000 recur base/head; intermittent profile WinError32 recurs on unchanged fixtures with different affected cases; original two queue.Empty and ten setup errors not reproduced. Those results do not retrospectively explain every original failure. T798 symlink, T799 command budget, T803 browser fixture remain existing owners.

None of these is now an independent remaining MUST FIX/SHOULD FIX against4339f6d. Keep failed runs failed; passing reruns are corroboration of current behavior, not cause/remediation proof. Historical failures and nine platform skips leave OS-specific ACL/sharing/browser-tree coverage limitations, not an unexecuted required approval-input or prompt assertion.

## Affected behavior and native gap check

Already retained exact-head real trials:9boundary+5metadata+35receipt pass;6additional independent cases pass. Quotes: board/permissions.py:362 `if req.get("inputIncomplete")`; :369 escaped JSON >16000 refuses. board/web.py:1151-1152 returns413 before intake. Separate prompt source board/steps.py:34 `fence.json_lines("Tool name", req.get("tool"), marker)` and:37 generic JSON; both builders use it. Tests verify both renderings, no injection outside fences,200/201 names,16000/16001escaped input, SQLite/SSE non-persistence, resumed denial and legacy file bridge. This is real HTTP/process/disk behavior, not mock-only or an unrun source claim.

To close relevant native approval-path uncertainty, a temporary review-only harness windows-focused.yml checks out immutable4339f6d and executes those9boundary,35receipt,5metadata tests on windows-latest. The orchestration commit37cbffbd differs from the tested code; log verification requires T800_TESTED_SOURCE exact4339f6d. Workflow restored immediately in3f7916fc; implementation/tests unchanged. Native outcome/metadata retained alongside this report once completed. This does not retry/fix T803's unrelated seven lifecycle tests or establish full native browser coverage.

Original opaque upstream input is not restored; controlled engine output proves enforcement not live-model judgment. External models are prohibited, so that scope limitation is not pending work. Existing documented /api/send failure remains: `URLError <urlopen error [Errno 111] Connection refused>` at127.0.0.1:7820 before session/POST (../delivery.txt); no alternate route or delivery retry.

## Completed native result and verdict

**Native workflow49741269655/job153230321855 SUCCESS**. Actual logged `T800_TESTED_SOURCE=4339f6d91260e1d5fd89b79c25765c06ec3bffb2`: **9boundary tests passed11.544s;35gate/receipt tests passed57.142s;5metadata/admission/persistence/prompt tests passed2.851s**. Full native job log and final metadata retained. No failures/skips in these49tests. Fresh runner tests use real gate subprocesses/HTTP/tempSQLite; engine-only fixtures do not establish live-model judgment. Orchestration SHA37cbffbd is not misrepresented as implementation SHA.

**Final CONCERNS at4339f6d; no remaining actionable MUST FIX/SHOULD FIX.** Nine CI platform skips do not leave required changed approval-input/decision-prompt behavior unverified: exact-head Linux trials and now exact-head native49tests exercise it. Remaining limits are absence of a full native Windows backend/browser run at4339f6d and lack of causal diagnosis for historical failures, not an incomplete required behavior check or pending prohibited model test. Separate skipped Windows ACL/reader/browser lifecycle functions are not newly added approval logic. Preserve T798/T799/T803 ownership; ORCH/landing owner can assess those independent concerns, not a new task for T800.

The original head is superseded; current review completion remains valid at the confirmed target. No new delivery attempt: existing ../delivery.txt exact connection-refused failure remains retained and reported to ORCH, satisfying fallback with no alternate route. No implementation/live-state changes, merge or publication. Review-only native workflow override restored; final diff against target workflow empty.

DONE: Nine skips identified and reasons reproduced; historical limitations reconciled; exact-head native affected-path verification passed.
LEFT: nothing
NEEDS YOU: nothing
GOAL REACHED: yes

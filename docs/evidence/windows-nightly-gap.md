# Windows nightly gap: T14 checkpoint

Main run [50573651567](https://github.com/osnova-gmbh/board/actions/runs/50573651567)
at cd27a76c failed 16 tests. All are covered on main 28555e6b and staging:

- Receipt path, outside-home path, and restart-log selection: commit 9009bcb7,
  merged in PR #1181. The restart fixture selects the current run's log, and
  preserves real process/locked-log assertions.
- Thirteen cloud-helper cases: #1181's listener identity checks plus 1be378d7,
  merged in PR #1208, which launches the actual Windows listener directly.
- PR #1174 is still open, CONFLICTING/DIRTY at ccb1881c. Its three changed
  files already have equivalent or stronger repairs; its Windows PR job was
  skipped. Do not repair, close, merge or otherwise alter this Board Main PR.

#1208's exact head 0176e480 passed full Windows run 50592659195:
4,601 passed, 30 skipped, 6 xfailed, 5,403 subtests passed.

A fresh current-main full Windows run was requested and watched in the foreground:
[50616383736](https://github.com/osnova-gmbh/board/actions/runs/50616383736),
head 28555e6bd8d0f69985bf79edf41c85cb43f633a7. It failed with 4,613 passes,
30 skips, 6 xfails and 5,403 passing subtests. None of the original 16 recurred.
Two remaining failures:

1. `test_privacy_v6_containment.py::test_symlink_file_and_directory_escapes_are_rejected_and_the_canary_is_untouched`:
   ordinary-file setup raises MANIFEST_ESCAPE. The fixture did not canonicalize
   TEMP before comparing resolved targets with the root. A real directory alias
   reproduces the mismatch on Linux; canonicalization accepts the ordinary file.
   This branch resolves the temporary fixture base, preserving escape rejection
   and untouched-canary assertions. Native Windows confirmation is pending.
2. `test_done_check_refused_twice.py::RefusedTwice::test_new_commit_between_reports_allows_the_engine_to_continue`:
   cleanup finds a live read_run thread. No reader stack was in the failure.
   This branch adds live stack diagnostics without changing cleanup timeouts or
   weakening the leak assertion. Root cause and native verification remain pending.

The later historical staging stats failure in 50589491533 did not recur on the
fresh main run; all six stats KPI tests also passed locally.

Ownership: checked open PRs and changed paths before edits. #912 does not modify
real_decisions.py or these two failing test files. The privacy probe came from
merged #1177. No open repair of these two files was found. No other branch, PR,
held thread, production code, privacy payload or authentication manifest changed.

Initial local checks on unchanged main: six static gates, native/win32 mypy;
31 relevant behavioral tests plus 28 subtests passed, nine Windows-only skips.
The task worktree is under the configured cloud workspace because this machine
cannot create the old provider's /home/board path.

This is an unfinished Windows handoff, not merge readiness or passing-main proof.
Do not open a PR until the Windows receipt has been inspected and remaining
reader leakage is resolved or attributed with evidence.

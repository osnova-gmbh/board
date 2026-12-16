# T804 independent review — INCOMPLETE (Windows evidence)

Reviewed exact head `2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47` of osnova-gmbh/board PR 722 in dedicated worktree `.worktrees/windows-file-swap-review-20261216`, branch `review/windows-file-swap-20261216`. GitHub `gh pr view 722 --json headRefOid,state,mergedAt,body,files,comments` confirmed OPEN, unmerged, same head; only tests/test_file_links.py (+38/-7). No production or prompt edits in PR. No implementation changes by this review. Read server.py, real routing and complete file-access implementation.

## Independent findings (no go-ahead)

**SHOULD FIX — Windows execution evidence:** “The successful full-dispatch Windows smoke job does not select tests/test_file_links.py. Its green result cannot establish that Routes.test_swap_after_discovery executed. Retain accessible exact-head ordinary-token test output, privilege evidence, and negative-control output before relying on the Windows repair claim.” Owner: T798. This is an evidence concern, not an observed implementation defect. A targeted Windows invocation would improve future coverage; do not create a duplicate fix task.

**MUST FIX before landing — outstanding validation gate:** “The PR body still says the broad local Windows retry is running and its result will be recorded before landing. Its completion and result are unverified here; do not treat it as completed.” Owner: T798 for completion/result, ORCH for enforcing the existing gate. No landing authorization.

Delivery unavailable: documented dispatch-from-board discovery found no BOARD_URL or BOARD_REMOTE_CONFIG, neither ~/.config/board/remote.json nor ~/.board/remote.json, and no data/runtime/port. GET http://127.0.0.1:7820/api/update failed `URLError: [Errno 111] Connection refused`. Thus /api/send delivery to T798 and notification to ORCH cannot be made from this cloud session. Findings retained here for relay; no alternate messaging route attempted. This report notifies the user of the exact reason.

## Source review

- tests/test_file_links.py:22-33 resolves both independently owned temporary roots, assigns temporary BOARD_DATA, asserts configuration uses it. Routes starts ThreadingHTTPServer on an ephemeral localhost port; requests use http.client (lines 171-199). Upstream runner is a call-recording fake, not the HTTP/disk access path. Test uses real web.H, filelinks, disk resolution and open.
- Lines 222-234 create unique disposable workspace/target subdirectories under distinct resolved roots; assert direct-parent ownership, outside-root target, discovery HTTP 200 and found membership, then read safe content. No weakened denial assertion.
- Lines 235-246 remove the safe file. Windows removes its now-empty parent and creates a real `cmd /c mklink /J` to the disposable outside directory; POSIX creates a file symlink. Both require `path.resolve(strict=True) == target`. No skip on repaired case or swallowed privilege error.
- Lines 247-258 require HTTP 404 and `CALLS == []`, remove only the lexical fixture alias after checking its parent, using rmdir on Windows / unlink on POSIX, then assert outside content intact. No recursive link removal. TemporaryDirectory cleanup subsequently deletes only owned disposable trees; Windows standard-library junction cleanup was not independently exercised here; normal-path cleanup explicitly removes the junction before either TemporaryDirectory exits. No observed cleanup defect within the isolated test's ownership model.
- board/web.py:613 and :2041 route actual reads/discovery to filelinks.read/check. board/filelinks.py:121 resolves allowed cwd; :230 resolves candidate before containment/data/secret checks. Denied resolved escape returns empty fallback path, so find suppresses GitHub fallback (:286). read re-runs find and uses O_NOFOLLOW where available, plus stat/fstat identity verification (:348-356). Swap is between discovery and read, not a simultaneous resolve/open race test.

## Own runtime trials (Linux, Python 3.11)

`python -I tests/test_file_links.py -v` at exact head: **12 tests passed**, 0 skipped, 0.609s. Includes real POSIX swap; verifies 404, no recorded upstream calls and target preservation.

Negative control: `git archive HEAD` extracted into a TemporaryDirectory, change only that disposable board/filelinks.py by inserting before the containment check:

```python
if not _inside(real, root):
    root = real.parent  # negative control: trust an escaped resolved target
```

Then `python -I <disposable>/tests/test_file_links.py Routes.test_swap_after_discovery -v`: **exit 1**, one test failed at line 248 with `AssertionError: 200 != 404`, 0.508s. This weakens resolved-root authorization while preserving real resolution, stat/open identity checks, HTTP and disk behavior. It is not the Windows author's cand.absolute mutation and is not claimed to be. Disposable tree automatically removed; reviewed source unchanged. Initial incomplete disposable-copy attempt failed import of missing skills.py before running tests; corrected using complete git archive, result above.

## Inspected external evidence and limits

`gh run view 49717238078 --json headSha,conclusion`: success, requested exact head.
`gh run view 49717569334 --json headSha,status,conclusion,jobs`: completed/success, exact head; Windows job 153152954108 Windows smoke tests step successful. PR CI skips Windows for ordinary PRs by .github/workflows/checks.yml:118-126. Full-dispatch Windows command is:

```
uv run --python 3.11 --with pydantic --with tzdata --with pytest --with pytest-xdist --with pip --with pyyaml python scripts/test_shard.py --windows-smoke --run -- -n auto --dist loadfile --no-loadscope-reorder -q -p no:cacheprovider
```

scripts/test_shard.py:35-55 WINDOWS_SMOKE_FILES excludes test_file_links.py. This command is inspected workflow source, not a retrieved command transcript. `gh run view 49717569334 --job 153152954108 --log` failed fetching the signed results-receiver.actions.githubusercontent.com log URL with Forbidden. Actual hosted output unavailable; no claim to have inspected it.

PR body reports original WinError 1314, ordinary-token repaired case pass without SeCreateSymbolicLinkPrivilege, 13 passed/one existing skip including junction policy cases, and real-server `cand.absolute()` mutation HTTP 200 != 404. These are author statements inspected through GitHub, not retained raw Windows logs, not own trials. No raw unprivileged Windows evidence found in this checkout; PC evidence is inaccessible. Broad retry remains unverified. No Windows runtime available here. Settings/browser lifecycle work excluded as requested; no full unrelated suite run.

## Recommended existing owners

T798: supply retained ordinary-token evidence and finish/report broad retry; address Windows execution evidence. ORCH: receive these findings through the existing Board when available and keep landing gated. T804 review: POSIX and source behavior pass; overall **INCOMPLETE**, no go-ahead until required Windows evidence can be inspected. No merge, PR publication or duplicate fix tasks.

Final remote recheck after report push: PR 722 remains OPEN/unmerged at the requested exact head; no stale-head evidence identified. Review worktree clean.

## Decision c2skk5j6 follow-up — evidence and delivery discovery

At 2026-12-16T04:34:29Z, repeated the documented dispatch-from-board helper directly from its SKILL.md, without creating a local Board or changing configuration. BOARD_URL, BOARD_REMOTE_CONFIG, BOARD_PORT and BOARD_DATA were all unset. Both `/home/agent/.config/board/remote.json` and `/home/agent/.board/remote.json` absent; repository runtime/port and data/runtime/port absent. The prescribed fallback was http://127.0.0.1:7820. GET `/` (cookie-jar opener), `/api/update`, `/api/engines` and `/api/state` each failed exactly `URLError <urlopen error [Errno 111] Connection refused>`. No session cookie acquired. No POST /api/send attempted against an unavailable service; delivery and receipt to T798 and notification to ORCH remain impossible. No alternative messaging route used. Cloud status reports no configured portals, runtime variables or secrets; no remote Board endpoint supplied there either. Initial shell call briefly returned selected environment unavailable after readiness; subsequent shell access worked.

New GitHub inspection: PR 722 remains OPEN/unmerged at requested exact head. Its body has changed and **supersedes the previous still-running statement**. It now reports the broad Windows retry completed: 3,841 passed, 11 skipped, 6 xfailed, 4,742 subtests passed, with two failures: browser profile cleanup WinError 32 (`test_idle_working_rows.py::RowLine::test_no_review_line_when_the_review_is_closed`) and settings command budget 12,208 > 12,000 (`test_settings.py::Rules::test_the_orchestrators_command_line_fits_windows`). It reports a targeted Chrome/file-links retry: 12 passed, one pre-existing skip. These are inspected author statements, **not inspected raw logs or own Windows trials**. The report's original MUST FIX wording about the retry still running is historical and withdrawn as a current status claim. Remaining MUST FIX evidence gate is raw completion/result provenance and inspection, not a demand to rerun an allegedly unfinished job. T803 and T799 retain their respective existing ownership.

Full current PR metadata/body retained in `T804-pr722-evidence-followup.json`. Pending labelled findings and all limitations, quoted as independent findings with no go-ahead, retained as exact /api/send payload in `T804-T798-pending-send.json`. This payload is prepared, **not sent**; no receipt asserted.

`gh api repos/osnova-gmbh/board/actions/runs/49717569334/artifacts` lists only unexpired `board-uat` (16962383874), no named ordinary-token Windows proof artifact. Scoped repository filename search found no T798/unprivileged/Windows retry evidence file; this does not establish that PC evidence is absent. Retrying `gh run view 49717569334 --job 153152954108 --log` again failed fetching signed results-receiver.actions.githubusercontent.com URL with `Forbidden`. Signed query omitted here because ephemeral; host, job, command and exact terminal failure retained. No raw hosted transcript inspected.

Still depends on T798: make retained ordinary-token privilege listing, repaired case execution, original 1314 reproduction, mutation 200 != 404 output, broad retry and targeted retry commands/output/exit status accessible with exact-head provenance. Still depends on a working configured Board connection: send retained payload to T798, verify persisted message/receipt, and notify ORCH of limitations. User notification here is not an ORCH API receipt. Review verdict remains INCOMPLETE for Windows evidence and delivery. Prior own Linux results remain distinct; no fresh test execution this follow-up. No implementation, live data, settings or permissions modified; no PR publication or merge.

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

## Order k7pcjdbv — updated exact-head verdict: CONCERNS

This section supersedes prior Windows source-availability findings. PR remains OPEN/unmerged at `2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47`. Inspected the actual expanded PR-body details, not merely its summary. The sanitized details and hash manifest accompany this report. Source body SHA-256 at first inspection: `d9b6ec8a637b2bb50936b2084c0273623457d0ab968f77ff4ce4bd414c505fe4`. No identifying profile components copied into review artifacts or output. Fifteen profile-path components were replaced by `[PROFILE]` in the retained section; manifest preserves original body, original section, sanitized section and transport hashes. Hashing provides snapshot identity, not independent attestation of the underlying Windows execution. T798 retains responsibility for original local files and their provenance.

### Resolved evidence gaps

- Exact-head focused proof: transcript prints full requested head, `git diff --exit-code <head>` exits 0 before/after, status output empty after proof. Driver snapshots test/production bytes, restores both in finally, asserts byte equality, and re-runs the restored case. This is adequate retained exact-head evidence for the focused repaired test, while remaining author-supplied execution evidence.
- Ordinary-token behavior: `whoami /priv` succeeds with a listing containing no SeCreateSymbolicLinkPrivilege. The original-main case fails at `path.symlink_to(SECRET_OUT)` with WinError 1314 (exit 1). The repaired case is explicitly collected as one item and PASSED (exit 0, 1.39s), so this is not a skip. The baseline trace matches the original parent test inspected from Git. The driver's `.scratch` baseline input is not separately hashed, so its full byte identity remains an author-supplied provenance claim; it does not undermine the exact-head repaired-case proof.
- Meaningful Windows negative control: driver replaces exactly one `real = cand.resolve()` with `real = cand.absolute()` in real filelinks.py. Actual HTTP assertion at test line 248 fails `200 != 404` (exit 1, 1.18s); restored case PASSED (exit 0, 1.26s). This closes the missing raw pass/mutation/restored transcript gap. Real junction target equality, 404, CALLS empty and preservation assertions are exercised through the exact-head test source already reviewed. No direct Windows trial performed by T804.
- Broad retry completion: retained JUnit suite attributes show `errors=0`, `failures=2`, `skipped=17`, `tests=8602`, duration 335.965s and a timestamp. Full two failure records show browser cleanup WinError 32 and settings command size 12208 > 12000. The broad retry demonstrably has a completed result record; the prior still-running limitation is resolved. It is not a wholly green broad run. Aggregate pytest summary and JUnit counts use different subtest/xfail accounting and should not be equated without the original report.
- Hosted Windows smoke still excludes this file, but focused retained ordinary-token evidence supplies the required execution fact. Green hosted CI alone remains insufficient; retrieving inaccessible hosted job logs adds no necessary focused-proof fact. No log or Board discovery retries made for this order.

### Current independent findings (no go-ahead)

**MUST FIX — public evidence privacy (T798, existing queued order):** “The inspected expanded public PR body contains 15 literal user-profile path occurrences with non-placeholder components. Replace the identifying public excerpts with disclosed sanitized copies while retaining originals/provenance privately. The availability of raw identifying text is not approval to publish or recopy it.” This concern is observed and unresolved in the inspected snapshot. No duplicate remediation order requested. Sanitized artifacts here do not themselves repair the public PR body.

**SHOULD FIX — remaining broad-run provenance (T798, existing evidence order):** “The retained JUnit attributes and full failures establish a completed broad result, but the excerpt does not bind that broad run to a Git head/clean state, give its exact command or process exit code, or include raw output of the claimed combined Chrome/file-links retry. Add a sanitized provenance record for those claims; retain the two failures as separately owned work.” This narrows the previous evidence demand rather than treating the focused ordinary-token proof as absent. The focused driver applies only to its explicit single-case sequence, not automatically to the earlier broad suite or combined targeted retry. No demand to duplicate T799/T803 fixes.

No focused test implementation MUST FIX found. Reviewed source plus own POSIX trials support the swap repair; overall CONCERNS remains because public privacy needs correction and the broad/combined-retry provenance is incomplete. Previous MUST FIX status about an unfinished retry is superseded, not carried forward. The lack of independent Windows execution here is disclosed, not misrepresented as missing retained focused proof. Own Linux 12-pass suite and disposable real-server root-authorization negative control remain the prior T804 trials, distinct from all Windows transcripts inspected now. No additional runtime trials in this order.

### Delivery and existing owners

ORCH reports prior findings relayed through documented Board API message `6ed20eed6e`, order `jb32vqnm`, still pending. This is an inspected orchestrator report of relay/queue state, not T804's direct API receipt or T798 acknowledgement. No second T798 order sent. ORCH handles delivery of this updated normal Board answer/batch note and acknowledgement tracking; no Board endpoint/config/cookie discovery repeated. T798 owns sanitization and remaining evidence provenance via its existing queued order. T799 owns settings command budget; T803 owns browser-profile lifecycle repair. No merge, live reload, credential/network changes, implementation edits or duplicate reviewers/tasks.

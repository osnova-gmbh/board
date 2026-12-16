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

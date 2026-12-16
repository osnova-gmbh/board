Sanitized excerpt: profile prefixes replaced with <USER_PROFILE>; original bytes/hashes retained privately. Recorded measurements remain those of the original capture.

# Decision fjyeqd5q: evidence and delivery follow-up

Result: **INCOMPLETE**, exact reviewed implementation head `8648b55e9f0f6d21e169110f0edd00c2127112dd`. No new implementation defect or MUST FIX established. SHOULD FIX E1 remains open: native execution proof is not accessible through the configured cloud workspace/repository or the exact-head Actions run. Implementation and live Board settings remain untouched. This follow-up adds review records only.

## What was actually inspected

Fresh `gh pr view 724 --json body,headRefOid,state,mergedAt` confirms OPEN/unmerged and the specified head; its complete result is retained in `pr.json`. The PR body is an inspected **author report**, not a raw native execution transcript. Its native claims are:

| Required proof | Inspected source quote | Remaining proof gap |
| --- | --- | --- |
| Shared run_tmp nesting | "including a rerun with the shared `run_tmp` wrapper loaded" and "Corrected short fixture under shared suite temp root ... 11,843 ... 12,307" | No native command transcript, actual temp path, wrapper import record or revision provenance available |
| Long fixture under shared root | "Corrected long fixture under shared suite temp root ... 15,748 ... 16,214" | No raw measurement output tied to exact head |
| Child argv round-trip | Both shared-root rows say "Pass; real Windows argv round-trip" | No native child stdout/argv equality assertion output or native test transcript available |
| UTF-16 and terminating NUL | "Windows 3.11 measurements (serialized column includes terminating NUL)" | Native numeric outputs and serialized command cannot be recomputed from retained raw argv, because none is accessible |
| Negative inline control | "Intentional inline-prompt mutation under shared temp root ... 83,915 ... Rejected by forbidden inline-prompt assertion" | No native mutation command or expected-failure traceback available |

The exact-head source `tests/test_settings.py:135-144` supports the intended accounting and child behavior:

```
serialized = subprocess.list2cmdline(args)
self.assertLessEqual(len(serialized.encode("utf-16-le")) // 2 + 1, 32767)
if sys.platform == "win32":
    ... subprocess.run([sys.executable, "-I", "-c", ... , *args],
                       capture_output=True, text=True, timeout=30, check=True)
    self.assertEqual(json.loads(result.stdout), args)
```

This is source evidence of what the test would do on Windows, not proof it executed there. The unchanged rejection quote at line 129 is `self.assertNotIn("--append-system-prompt", args)`.

## Search and CI commands/results

- `rg --files -uuu /workspace /tmp ...` with evidence filename filtering, then targeted `rg --files -uuu <USER_PROFILE> /workspace -g 'remote.json' -g '*windows*budget*' -g '*native*' -g '*measure*' -g '*T799*' -g '*t799*' ...`: no task-native measurement file found. Hits were this review's own files, unrelated `board/measurements.py`, and unrelated built-in presentation references. This search does not establish that logs never existed on the user's inaccessible PC.
- `rg -n -uuu '83915|83,915|12307|12,307|15,301|windows-command-budget|T799' docs review .github`: no native measurement transcript found beyond the review's already recorded PR-body summary.
- `gh api 'repos/osnova-gmbh/board/actions/runs?head_sha=8648b55e9f0f6d21e169110f0edd00c2127112dd&per_page=100'`: one run, 49718553100, `checks`, pull_request event, success. `runs.json` retains the result.
- `gh api repos/osnova-gmbh/board/actions/runs/49718553100/artifacts`: `{"total_count":0,"artifacts":[]}`. Retained verbatim in `artifacts.json`.
- Issue comments, PR inline comments and PR reviews were inspected via `gh api .../issues/724/comments`, `.../pulls/724/comments`, `.../pulls/724/reviews`: only the existing Trunk bot issue comment, no reviews or inline evidence.
- `gh api .../actions/runs/49718553100/jobs`: Windows conclusion `skipped`, `steps: []`; snapshot in `jobs.json`.
- `gh pr checks 724 --watch` completed in the foreground: successful Linux/lint/compatibility checks, Windows and UI gate skipped; result in `checks.txt`. No pending run was left in the background. `.github/workflows/checks.yml` Windows condition excludes ordinary PRs, and its `--windows-smoke` command selects a list in `scripts/test_shard.py` that omits `tests/test_settings.py`.

No new native or Linux fixture trials were run in this follow-up. Earlier own trials are retained separately in `../trial-standalone.txt` and `../trial-shared.txt`: Linux/POSIX child argv equality, real prompt/runtime integrity, six hooks, serialization calculations and inline rejection. Their passing results cannot substitute for the missing native proof. Earlier settings result remains 14 passed, 2 subtests passed; the author's 214/132/36 counts remain author-reported.

## Documented endpoint discovery and delivery retry

Used the already-read dispatch-from-board skill's documented order: "Check the `BOARD_URL` environment variable"; otherwise remote JSON config, then BOARD_PORT/runtime port, then default `7820`. BOARD_URL, BOARD_REMOTE_CONFIG, BOARD_PORT and BOARD_DATA are unset. Both `<USER_PROFILE>/.config/board/remote.json` and `<USER_PROFILE>/.board/remote.json` are absent. `runtime/port` and `data/runtime/port` are absent in both the parent checkout and dedicated worktree. No configured remote endpoint was found; documented fallback is `http://127.0.0.1:7820`.

Stdlib `urllib.request` with a CookieJar attempted GET `/`, `/api/update`, `/api/engines`; each returned `URLError <urlopen error [Errno 111] Connection refused>`. No session cookie was obtained. Explicit POST `/api/send` attempts still followed, with Origin, JSON content type and full labelled/quoted finding to T799; then an unavailable-delivery notification to ORCH. **Both POST attempts returned the same connection-refused error, with no HTTP response and no delivery acknowledgement.** Payloads, discovery results, UTC timestamp and exact errors are retained in `delivery.txt`. No alternate route, service startup, credential change or settings change was used.

## Outstanding independent finding and existing owners

**SHOULD FIX E1 — T799:** "Retain inspectable native Windows output for exact head 8648b55e9f0f6d21e169110f0edd00c2127112dd, including explicit execution of tests/test_settings.py with shared run_tmp nesting, complete child argv equality, UTF-16 accounting including terminating NUL, and negative inline-prompt rejection. PR-body summaries are accessible, but no raw native outputs were found in configured repository/workspace or exact-head Actions artifacts. Windows CI skipped; smoke omits test_settings.py."

No go-ahead. T799 should make existing native records accessible, or provide an explicit native rerun with revision provenance. ORCH should provide the existing intended Board endpoint through configured access so delivery can succeed; this report itself notifies ORCH that both attempts failed. T798 and T803 retain their unrelated symlink and browser-profile work; no replacement tasks or implementation edits are proposed.

# Fresh T669 real-server verification — decision pkph3w7n

Application: merged PR #617 at `a628a3b644009502b1e85f96748e29347f22a6f7`. Evidence-only checkpoint: application/prompt files unchanged. No shared Board restart, native provider launch or merge was performed.

## Commands

```sh
git -c diff.external= fetch origin a628a3b644009502b1e85f96748e29347f22a6f7
git -c diff.external= -c core.hooksPath=/dev/null worktree add --detach /tmp/t669-pkph3w7n-src a628a3b644009502b1e85f96748e29347f22a6f7
BOARD_CHROMIUM=/usr/bin/chromium python /tmp/t669-pkph3w7n/verify.py
```

Replay script: verify.py.txt. Use fresh output/data directories. The script calls repository browser functions with the actual server fixture; only capture instrumentation is added. Every capture checks the Settings DOM, including hidden panels, for both rejected phrases. No source grep, mocked HTTP, or mocked persistence establishes absence.

## Observed results

Exit 0. Four trials PASS: desktop settings save/reload/new-server persistence 17.93s; mobile 16.88s; per-thread and per-day cap HTTP/SQLite/restart trials 7.48s and 7.10s. Both rejected sections absent at all 14 DOM checkpoints (28 assertions). Both browser page-error arrays empty. Actual server logs pass traceback checks.

The settings trials navigate all four tabs, edit both reviewer-route columns, use the .env preset/live matcher, save actual caps/settings/policy, exercise invalid repository feedback and focused geometry, compare /api/usage to /api/stats.usage, reload, and start fresh server processes to verify persistence. Cap trials seed an actual ledger and observe persisted failed messages, idle/no-PID threads, no run directory and restart continuity. Exact database readbacks are in report.json.

## Visual review and artifacts

All 14 full-resolution screenshots were opened and inspected. Repository controls remain within the 390px sheet; error feedback is visible in the fixed footer; typography and all four tabs are readable. Both full interaction recordings were reviewed as 1fps contact sheets across their complete durations: mobile 10.8s and desktop 11.6s. Screenshots cover rapid tab transitions between sampled frames. No observed visual regression in these captured flows.

Fresh PNGs, two WEBMs and video contact sheets remain at `/tmp/t669-pkph3w7n/`; report.json retains their SHA-256 hashes. Binary artifacts are not added to the repository because uat-artifacts is ignored. The manifest records localhost URLs, revision, temporary data paths, videos and restart results. command-output.log contains actual output.

Remaining blockers for this trial: none. This is a fresh local acceptance trial, not an external provider-service trial or a new production queue operation. No new implementation PR is required for this evidence checkpoint; PR #617 and its successful main CI remain the implementation landing.

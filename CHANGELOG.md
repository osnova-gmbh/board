# Changelog

All notable changes to the board, at a summary level. The last stable tag is `stable-20261215`; everything below
is on `staging` since then.

## Unreleased

### Fixed

- A long first message (or follow-up) to a Claude cloud thread now reaches the session whole, in one send: the
  text goes in on the CLI's standard input instead of the command line, so the old limit of about 30,000 characters
  (and the split into parts) is gone on Windows and Linux. Codex and Antigravity cloud threads never used the command
  line for it.
- A board that is told which branch to run (self-update on, or a branch set by name) no longer starts from a folder
  that holds another branch: it starts nothing and names the mismatch. `/api/health` now shows the running build,
  the folder's head and GitHub's head (`github`), plus `branchMismatch` when the folder is on the wrong branch.
  `BOARD_ALLOW_OTHER_BRANCH=1` skips the check for a work branch run on purpose.
- The real-gateway interop workflow no longer reports success when it could not run: without the cogit-core read
  token a token job says so (warning and step summary) and the interop job shows as skipped.
- Work done by the zero-cost fixture agent no longer starts an automatic review on a real, paid reviewer engine;
  the board records the review as not needed for that work.
- The README documents the real install and start steps (`uv sync`, then `uv run python -I server.py`) and the
  declared dependencies, instead of a standard-library-only start.
- A run the board started just before it was killed is adopted at the next start (Linux) instead of running on
  unknown beside a second one; runs whose thread is gone, done or already running are stopped.
- Deleting a thread deletes its messages, their view rows and its permission cards instead of keeping the bodies.
- The page's session has a server-side lifetime (7 days, `BOARD_SESSION_LIFETIME_S`) and `POST /logout` ends it;
  the cookie's lifetime follows the session's instead of 365 days.
- `update-board.sh` rolls back to the previous commit and restarts it when the updated board does not come up
  healthy, not only when the syntax checks fail.

### Added

- Settings is a Canvas App: the gear on the bridge opens it in the workspace (no pop-up, no dropdown) with the tabs
  general, engines, federation, plugins and appearance. The dark-mode switch moved into the appearance tab and the
  moon/sun button is gone from the top toolbar; morning report, restart and update sit in the general tab.

- This changelog.
- The number of pytest workers for local checks follows the machine's RAM (one per 4 GB, between 1 and 6) unless
  `test_workers` or `BOARD_TEST_WORKERS` is set, and no further local run starts while free memory is under
  `local_free_mb_min` (default 2048 MB; 0 turns the floor off).
- A subscription reset calendar (`reset_schedule`) with weekly and rolling windows, a 24/7 supervisor reserve
  (`supervisor_reserve_pct`) that keeps work and reviews off the supervisor engine, build-pool cycling
  (`pool_cycling`) that parks work while every build engine is out, and 5-minute probing near a reset
  (`reset_probe_minutes`) that wakes an engine as soon as it answers.
- Codex usage, pricing and stats are grounded in recorded evidence: each price names its source, and a model with no
  known price is unpriced instead of $0.
- Cycle times: `GET /api/stats/cycle-times` (also `/api/stats/cycles`) and `scripts/cycle_time_report.py`, with
  `--by-engine` for engine x service tier x complexity.
- `board/engines/` holds the pure text, limit, pricing and usage helpers (`text.py`, `limits.py`, `pricing.py`,
  `usage.py`); the board's own modules re-export them under their old names.
- `board/engines/` also holds `quota.py` (usage windows and their arithmetic), `host.py` (the standalone `Host`,
  `SessionSpec` and one-shot `ask`), `handover.py` (failover order and hand-over text) and `cloudreceipts.py` (the
  cloud-request guard's names and wording), and `base.py` has `RunHost` and `plan_session`: the in-Board extraction
  for `agent-engines` (Phase A) is complete. `tests/test_engines_standalone_imports.py` proves the pure modules and
  runners import with no board runtime; `tests/test_engines_public_scrub.py` fails on personal paths, credentials,
  e-mail addresses or owner names in `board/engines/*.py`. `docs/engines.md` ends with the Phase B extraction and
  scrub checklist.
- Read-only operational reports: `scripts/health_report.py` (disk, host memory, `.gemini` footprint, last
  housekeeping run) and `scripts/quota_report.py` (per subscription level, usage and next reset), next to
  `scripts/cycle_time_report.py`.
- Storage pressure thresholds in percent now fire only when free space is also under a GB cap
  (`warn_pct_max_free_gb`, `critical_pct_max_free_gb`), so a large drive is not reported low at 15 % free; deleting
  aged antigravity cli history is opt-in (`storage.agy_cli_cleanup`). `board/housekeeping.py` lists the board's
  housekeeping jobs, their schedule and last result (`GET /api/housekeeping`, `scripts/housekeeping.py`).
- `deploy/vps/` is provider-neutral: its scripts and docs name no provider, and the provider's calls sit in one
  adapter file.

## Since stable-20261215

### Orchestration and decisions

- Cheaper decision calls (short system prompt, read-only tools, caching) and a decision-engine mode with presets
  and a guarded auto-accept for verified, finished threads.
- Routine "needs you" endings are settled by the decision engine or the orchestrator; repeated done-check refusals
  go to the orchestrator instead of another send.
- Held steps can be approved by the orchestrator or a signed supervisor and are bound to the exact step asked for;
  no permission card is dropped quietly.
- Deferred threads can wait on typed conditions with explicit time zones and composable outcomes.

### Reviews

- Independent reviews need an actionable verdict and, for merges, an approval of the current head.
- A review that ends without a verdict counts as a failed attempt with bounded retries and one event; late
  findings reach a thread that went on working; verdicts are recovered from explanatory cloud answers.

### Engines, cloud and continuity

- Engines that ran out come back by themselves; Yellow/Red quota levels steer work away before a subscription
  runs out, and two failed runs in a row hand a thread to the next engine.
- Cloud runs share one helper process for their reads, start one by one, overflow to another cloud provider when
  one is full, and keep a single native cloud turn after an uncertain submission.
- Usage accounting counts each token once across all engines.
- A zero-cost replay fixture agent for benchmarks and chaos tests.

### Restarts, storage and updates

- Gentle restarts: live runs and cloud sessions are re-attached and cut-off threads are relaunched at a steady
  pace; closed threads stay closed.
- SQLite storage with durable writes, bounded live streams and fixes for several save and restore faults.
- Self-update targets the staging branch by default, survives restarts and rolls back automatically.

### Federation

- Board federation over the Go messaging gateway: per-peer outbox scheduling, paged thread history and strict
  paging parameters, with live multi-process and multi-board trials.

### Security

- Opt-in mobile authentication (proof-of-possession and bearer) with peer guards, hardened fences, HTTP fuzz
  fixes, Windows job containment and removal of tracked home-folder paths.

### Interface

- A flat newest-first list with optional batch grouping, full paginated thread history, local times per message,
  read-only file citations, a statistics redesign and several narrow-screen fixes.

### Tests and CI

- Real-behaviour suites (live HTTP, SSE, disk, processes, 550-thread browser runs), nightly fuzz and mutation
  jobs, a fast Windows smoke job, sharded Linux CI and many timing-dependent tests fixed at their causes.

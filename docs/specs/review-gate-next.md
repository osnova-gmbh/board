# Review each change once

For T569, T566 and T524 the regression to prevent is an automatic repeat after an `ok` verdict on unchanged code. Deduplicating delivery of a review answer alone cannot prevent a second dispatch.

## Carry forward from the archive

- **#297 (`063ccff`)** — `reviews.deliver_review` tracked answer IDs with a text hash fallback and protected prior stop or must-fix findings. Count automatic starts against the parent’s cap. Treat gate files and literal secrets as risk signals.
- **#433 (`68d24c3`)** — `reviewgate.worked_worktree` used recent tool logs, weighting edits over commands. A security review had measured `queue-card` instead of `ci-watch`. Prefer explicit run-to-worktree provenance and use this heuristic only as fallback.
- **#425 (`68feed7`)** — held security on red checks. Require positive green evidence for the reviewed revision. Pending or unknown checks wait too.

## Dispatch and delivery contract

1. Measure the latest actual work against its merge base, including staged, unstaged and untracked content. Exclude sibling worktrees. Fall back to the verified PR diff. If identity is ambiguous, pause for resolution. Record repository, stable work identity, base and a digest of sorted changed paths, modes and contents including deletions.
2. Key a durable review record by that snapshot and kind (quality or security). Exclude answer IDs, timestamps, CI transitions and title edits. All automatic entry points atomically claim the same record before launching. Join a running review or reuse its pass across duplicate threads. Reconcile interrupted claims with the run registry before retry.
3. Skip quality for documentation or tests alone and for green, risk-free changes of at most three code files and 150 changed lines. Run required quality first, then security on the whole risky diff once quality passes or is waived and checks are green.
4. Record each result once against the dispatched snapshot. A late pass cannot clear newer work. Preserve independent passes by kind. Block on unresolved findings. After a fix, recheck those findings and the delta, expanding to full review for changes outside scope or over 150 lines. An unchanged failure stays blocked.
5. Cap automatic reviews at three per parent, then ask ORCH. Quota failover continues the same logical attempt per #324. Log each start, reuse, hold and reason. Explicit human reruns require a recorded request and remain distinguishable.

**Titles.** Use “Quality review · board · Fix queue delivery (T569)” as a format example. Derive kind, repository, parent title and ID at creation. Fall back to the worktree name and ID when metadata is missing.

**Regression test.** Replay all three incident patterns with concurrent gate calls, duplicate answers, a restart and CI refresh. Expect one start and one delivered verdict per required kind. Change one file and verify a new assessment. Switch worktrees and prove the old pass cannot authorize the new diff.

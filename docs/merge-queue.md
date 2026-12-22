# Merge queues

Board defaults to direct, head-pinned merges. For a verified unprotected default branch, Board uses ordinary
`--merge --match-head-commit` with no admin grant. On a protected branch it requires the repository's
`admin-merge` rule for direct bypass. Unknown protection blocks direct merges. Trunk direct still requires
authorization. Queue failures never trigger a bypass.

## Attribution lines in public repositories

Before Board merges or enqueues a pull request into a public repository, it reads the pull request's commits
(`GET /repos/{owner}/{repo}/pulls/{n}/commits`). A commit message with a `Co-Authored-By:` or `Claude-Session:`
trailer, or a "Generated with/by Claude Code" footer, refuses the merge: history is never rewritten, so the thread
rebuilds the same change as clean commits on a new branch from the target branch, opens a new pull request and closes
the old one, without a force-push. A squash merge (Trunk's queue, GitHub's auto-merge) makes the pull request's title
and description the commit message, so Board also refuses while either carries such a line; the thread removes it from
the description and asks again. A squash also adds a `Co-authored-by:` trailer for every commit whose author is not the
pull request's author, so on a squash route Board refuses such commits too; the thread rebuilds them, authored as the
account that opens the pull request. A direct merge keeps the commits and their authors as they are. The same check covers an agent's own `gh pr merge --admin`.
Private and internal repositories are not checked. When the repository's visibility, the commit list or the
description cannot be read, or the list does not end at the requested head, nothing merges and Board looks again by
itself. Each refused head is logged once as `cloud-merge-attribution-refused`, with `where` naming the commits, the
description or the co-authors.

## Connect Trunk

1. Sign in at [Trunk](https://app.trunk.io/) with GitHub, select **osnova-gmbh**, and authorize the GitHub App for the repositories you want to queue. Public and private repositories use the same setup. The free tier covers up to five active human committers, excluding bots.
2. Trunk's default draft-PR mode tests queued commits by opening temporary `trunk-merge/pr-*` draft pull requests, which trigger `on.pull_request`. `checks.yml` runs required CI checks on `pull_request` and `push` for both `staging` and `main` (never `on.push` for `trunk-merge/**`) so feature/fix PRs into `staging` get post-merge push verification for `board-staging` auto-updates, while `main` stays gated for explicit `staging -> main` promotion PRs through Trunk. Path filters in `lint` run on all `pull_request` events (including `trunk-merge/*`) so `ui-gate` runs only when UI paths change and `tests (windows-latest)` smoke runs only when Windows-critical files change (or on `push`, `merge_group`, or `workflow_dispatch`), while `.trunk/trunk.yaml` keeps `lint`, `ui-gate`, `tests (ubuntu-latest)`, and `tests (windows-latest)` as required statuses.
3. Enable Merge Queue for the repository's default branch in Trunk. Select its required checks and verify they run once on a queue branch. Board also runs CI on GitHub's `merge_group` event. Only non-Trunk PR runs cancel earlier runs in progress.

## Select how Board lands cloud requests

Add this setting to `board-settings.json` to opt in one repository (and optionally configure its integration/target branch):

```json
{
  "merge_queue": {
    "default": "direct",
    "repos": {"osnova-gmbh/board": "trunk-direct"},
    "target_branches": {"osnova-gmbh/board": "staging"}
  }
}
```

For `osnova-gmbh/board`, when `origin/staging` exists (or when `target_branches` / `target_branch` is configured in `board-settings.json`, or `BOARD_TARGET_BRANCH` is set), feature and fix PRs default to targeting `staging` and land directly into unprotected `staging` without hitting `main`'s Trunk/admin bottlenecks. Explicit `staging -> main` promotion PRs stay gated through Trunk on `main`.

When a repository keeps strict branch protection (`required_approving_review_count: 1`) with Trunk Sudo installed as an `exempt` bypass actor, use `trunk-direct` (or `trunk_direct`) so admin-authorized Board merges post `/trunk merge --direct` instead of `/trunk merge`. Trunk enqueues the verified green PR straight into its speculative CI queue without weakening branch protection.

All of these forms enable `/trunk merge --direct` for Trunk-queued repositories:

- Per-repo or global mode `"trunk-direct"` under `merge_queue` (or `BOARD_MERGE_QUEUE=trunk-direct`):
  ```json
  {"merge_queue": {"default": "direct", "repos": {"osnova-gmbh/board": "trunk-direct"}}}
  ```
- Boolean `"trunk_direct": true` under `merge_queue` (applies to every repo whose mode resolves to Trunk):
  ```json
  {"merge_queue": {"default": "direct", "repos": {"osnova-gmbh/board": "trunk"}, "trunk_direct": true}}
  ```
- Per-repo map under `merge_queue.trunk_direct`:
  ```json
  {
    "merge_queue": {
      "default": "trunk",
      "trunk_direct": {"default": false, "repos": {"osnova-gmbh/board": true}}
    }
  }
  ```
- Environment override `BOARD_TRUNK_DIRECT` (`1`/`true`/`yes`/`on` to enable, `0`/`false`/`no`/`off` to disable `/trunk merge --direct` for Trunk runs).

Use `"merge_queue": "trunk"` (or `"trunk-direct"`) globally once all repositories are ready. `github` requests GitHub auto-merge with squash. `auto` chooses Trunk when the PR has a `trunk-merge` check or status, or the top-level `trunk` setting is enabled (and upgrades to `trunk-direct` when `trunk_direct` is enabled for that repository). Otherwise it uses `direct`. `BOARD_MERGE_QUEUE` overrides the mode selection. Board records verifiable head-SHA receipts under `BOARD_DATA` (`trunk-queue-receipts.json`) bound to the exact submitted comment ID/URL and checks active `trunk-merge` status so `already_queued_trunk()` recognizes both `/trunk merge` and `/trunk merge --direct` for the same head SHA without relying on commit/comment timestamps or unauthenticated comment SHA markers. Failed queue requests never fall back to `gh pr merge --admin`.

Only the board submits a pull request to Trunk's queue (as above, after its own checks). An agent never does: an
agent's `/trunk merge` or `/trunk merge --direct` comment, through `gh pr comment` or the REST comments API, is the same
merge step as `gh pr merge --admin`, and the board refuses it. An agent lands its pull request through the board's merge
path: a cloud thread ends its reply with a `MERGE REQUEST` line; a thread on the PC runs the pinned `gh pr merge <n>
--admin --merge --match-head-commit <sha>` where the repository's admin-merge rule allows it. After a refused or held
merge step there is no other route: no queue comment, auto-merge or API merge. The step waits for its go-ahead, and the
decision engine never names another merge route as the way on.

## Recover a red main

Bring current main into the fix or revert and wait for its own CI to go green. With `behind_by == 0`, Board accepts the recovery even if a failing Windows job on main was filtered out of PR checks. A branch behind red main must update first.

## Native cloud ownership

For Codex and Antigravity, Board checks the latest GitHub activity on the exact
branch. The signed-in account must own the PR and have pushed its head to this
repository during the thread's native run. The PR and all returned commits must
postdate thread creation. Both attribution and landing require the configured
integration branch, or the default branch when no integration branch is configured.

Together with that GitHub update, Board needs either a saved successful
standalone `git push` of the branch from the same run, or, when command events
are absent, the branch assigned before launch matched to the native session that
completed and reported the head. A missing
or failed command completion cannot stand in for a successful push. Board records evidence in
`data/own-branches/<thread>.json` and `decisions.jsonl`. A PR link, author,
date or branch name alone cannot establish ownership.

When another thread already claims the branch, Board reports the conflict
even if push evidence is missing. Leave both ownership records intact and
use a fresh assigned feature branch from the requesting thread.

Attribution alone does not queue a PR. A head-pinned merge request still needs
repository authorization and green CI. Trunk receives `/trunk merge` (or
`/trunk merge --direct` when `trunk_direct` is enabled) through the existing
queue route and failures never fall back to a direct merge.

Operational completion also requires behavioral verification. Reports admitting
skipped live/queue/integration/runtime trials or mock-only testing are continued
for real verification, including when a late summary reveals the missing trial.

## Trunk webhooks and offline reconciliation

Board supports a hybrid event-driven + reconciler loop (`board/trunk_webhooks.py`) for both local and cloud threads:

- **Webhook fast path (`POST /webhooks/trunk`)**: Verifies Svix HMAC-SHA256 signatures (`svix-id`, `svix-timestamp`, `svix-signature`, 300 s replay tolerance, constant-time compare) using `BOARD_TRUNK_WEBHOOK_SECRET` (or `trunk_webhook_secret` in `board-settings.json`). Fails closed with `401` when the secret is missing or the signature is invalid/stale.
- **Idempotent deduplication**: Tracks `svix-id` deliveries and per-PR/head/action keys in `state.json` (`trunkWebhooks`) so duplicate or out-of-order deliveries never double-wake a thread or regress a merged PR.
- **Event actions**:
  - `pull_request.queued`: Records queued status on the owning thread so it sits cleanly in `waiting` (not `needs you`).
  - `pull_request.removed` / `pull_request.failed`: Extracts failure details and any temporary testing PR link/number, fences untrusted text with `board/fence.py`, and wakes the owning thread automatically (or escalates to `ORCH` if the thread is already done or over `trunk_max_thread_turns`).
  - `pull_request.merged`: Marks the PR merged on the owning thread and immediately triggers `startwhen` / `waits` checks so dependent deferred threads unlock without waiting for a poll cycle.
- **Offline safety net**: On Board startup and every `trunk_reconcile_minutes` (default `15`, configurable via `board-settings.json` or `BOARD_TRUNK_RECONCILE_MINUTES`, `0` to disable), Board queries canonical PR/check/comment status via `gh pr view` ONLY when tracked open queued PRs exist, self-healing any webhooks missed while offline.
- **An unticked box is not a queue**: Trunk's first comment on every pull request reads "After your PR is submitted
  to the merge queue, this comment will be automatically updated". While its submit box is unticked the pull request
  is not queued, whatever the text says. The sweep then submits it (`/trunk merge`) like any green, unqueued pull
  request. A pull request already recorded as queued leaves the tracked list: a cloud thread's goes through the
  board's own landing gate, and otherwise, or when the gate refuses, the thread asks the user once, with the reason.



## Automatic PR repair

Board discovers open same-repository PRs by matching saved branch claims against paginated GitHub results.
Verified merge requests and cloud reply links also register PRs. Preserve `BOARD_DATA/pr-recovery.sqlite3`
across restarts. It stores the owner, branch, base, due time, retry budget, Trunk ejection and review state.

For faster detection, configure a random `github_webhook_secret` in the private settings file and supply the
same secret for a JSON GitHub webhook at `POST /webhooks/github`. Subscribe to pull requests, pushes, check
runs, check suites and workflow runs. Keep the existing Trunk endpoint and its separate Svix secret.
Signed notifications advance the next poll. Board trusts only the subsequent GitHub read for PR state.

A single worker claims up to 16 due PRs every 30 seconds, with a ten-minute rescan interval and GitHub
rate-limit protection. Discovery reads up to 256 claim files per slice and one page of 100 PRs per repository
step. A large backlog can take several cycles. Conflicts, failed checks and matching Trunk ejections schedule
up to three repair turns per PR across head changes, with 10, 20 and 40 minute cooldowns. Normal Board holds
and user decisions still apply. The owner must report semantic conflicts with a standalone
`PR RECOVERY: judgement` line. That signal or an exhausted budget raises an ORCH event. A green repaired
head requests a separate quality review. Cloud landing requires a pass for that exact repository, PR and SHA.

Set `cloud_runs_max` in board-settings.json to a map such as
`{"codex": 4, "antigravity": 2, "claude": 4}`. Positive integers cap simultaneous Board launches for each
subscription provider, including reservations in progress. Omitted providers have no cap. Account cooldowns
and subscription failover continue to use Board's continuity settings.

## Standing PR recovery

With `ci_watch` enabled, Board checks osnova-gmbh/board and the folder and cloud repositories of open or recently finished work threads, subject to policy `own_orgs` and client exclusions. A finished thread counts for seven days after its last update (configure `pr_recent_days`). A default folder alone does not select a repository. For a cloud-only repository, Board creates an empty Git repository under `BOARD_DATA/pr-remotes` with that origin so review and landing checks use the right repository. No code is fetched there. An ORCH hold pauses the sweep. Individual holds keep the PR visible without starting work. The watch rotates repositories and processes up to 16 actionable PRs per repository per turn.

Set `pr_unqueued_minutes` (default 10) and `pr_stale_hours` (default 24) in board-settings.json. Configure client exclusions with `excluded_client_repos` (a list of names or owner/name values) or the comma-separated environment variable `EXCLUDED_CLIENT_REPOS`. Opera is always excluded.

The sweep skips drafts, exp/ and Trunk test branches, forks, protected source names and non-default targets. It reuses one Codex Cloud thread for an unowned repair. Conflict reports list exact paths when both commits are available locally and GitHub's changed paths as candidates otherwise. Green PRs pass through review and base checks. The sweep uses Trunk direct for osnova-gmbh/board with its admin-merge rule, and head-pinned direct landing elsewhere. A rejected queue operation stays visible in the review round.

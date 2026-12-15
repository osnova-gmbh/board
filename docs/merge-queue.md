# Merge queues

Board defaults to direct, head-pinned admin merges for authorized cloud requests. Leave that default in place until the queue is connected.

## Connect Trunk

1. Sign in at [Trunk](https://app.trunk.io/) with GitHub, select **osnova-gmbh**, and authorize the GitHub App for the repositories you want to queue. Public and private repositories use the same setup. The free tier covers up to five active human committers, excluding bots.
2. In each repository, add this line alongside `- main` under the CI workflow's `on.push.branches` list (expand inline lists first).

   ```yaml
   - 'trunk-merge/**'
   ```

3. Enable Merge Queue for the repository's default branch in Trunk. Select its required checks and verify they run on a queue branch. Board also runs CI on GitHub's `merge_group` event. Only PR runs cancel earlier runs in progress.

## Select how Board lands cloud requests

Add this setting to `board-settings.json` to opt in one repository.

```json
{
  "merge_queue": {
    "default": "direct",
    "repos": {"osnova-gmbh/board": "trunk"}
  }
}
```

Use `"merge_queue": "trunk"` globally once all repositories are ready. `github` requests GitHub auto-merge with squash. `auto` chooses Trunk when the PR has a `trunk-merge` check or status, or the top-level `trunk` setting is enabled. Otherwise it uses `direct`. `BOARD_MERGE_QUEUE` overrides the selection. Failed queue requests never retry as admin merges.

On your own green branch you can also run `gh pr comment 12 --body "/trunk merge"` with your PR number. Watch the PR until it merges, then verify the push run on main.

## Recover a red main

Bring current main into the fix or revert and wait for its own CI to go green. With `behind_by == 0`, Board accepts the recovery even if a failing Windows job on main was filtered out of PR checks. A branch behind red main must update first.

## Native cloud ownership

Codex and Antigravity cloud runs do not emit terminal tool events. For an explicit
PR link in their reply or a `MERGE REQUEST`, Board can instead record GitHub
attribution in `data/own-branches/<thread>.json` and `decisions.jsonl`. It checks
same-repository origin, the default target, an unprotected head, no conflicting
thread claim, and the authenticated GitHub author or a thread ID branch slug.
Both PR creation and every returned PR commit must postdate thread creation.
GitHub does not expose branch creation time; missing timestamps or old commits
fail closed rather than guessing ownership. Existing command-derived JSON lists
remain readable; new attribution records preserve command-derived branches.

Attribution alone does not queue a PR. A head-pinned merge request still needs
repository authorization and green CI. Trunk receives `/trunk merge` through the
existing queue route and failures never fall back to a direct merge.

Operational completion also requires behavioral verification. Reports admitting
skipped live/queue/integration/runtime trials or mock-only testing are continued
for real verification, including when a late summary reveals the missing trial.

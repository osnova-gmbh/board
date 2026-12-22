# One repair across Boards

GitHub is the rendezvous point already shared by the watchers. As in the
[remote Board](remote-boards.md) and [peer connection](peer-connections.md)
designs, no peer gets authority to dispatch work here. No inbound listener,
pairing, shared credential or changes to remote Board authority are needed.

## Identity and rollout

Set `board_name` in [board-settings.json](../../board-settings.example.json)
or the Runs settings group. Use a short public name unique to the installation.
[config.board_name](../../board/config.py) and the [settings catalog](../../board/runsettings.py)
use the hostname when unset. This exposes the hostname to repository readers.
The thread title and GitHub comment use the same name at admission. Existing
leases keep that name until release. This setting does not change driver or
federation addresses.

Upgrade all writers before enabling extra sweeps. Drain any earlier status-based
workers first. Issues must be enabled for main and nightly recovery. The GitHub
identity needs read and comment access and permission to create the tracking
issue if absent. A failed read or write defers work for a later poll.

## Resources and election

[claims.py](../../board/claims.py) uses a marked comment per attempt. A label
cannot carry an expiry and a shared editable comment lets contenders overwrite
each other. Commit statuses are tied to one SHA and can look like passing CI.
No lease writes a status. [policy.latest_checks](../../board/policy.py),
[reviewgate.ci_of](../../board/reviewgate.py) and [startwhen.checks_of](../../board/startwhen.py)
exclude old successful `board-repair/` contexts from CI evidence.

* PRs use their own conversation across all heads and repair reasons.
* The main watcher uses one scope per repository and branch, currently
  `main`. The failed SHA is evidence for the worker. Successive commits and
  overlapping workflow lists share the lease.
* Nightly scopes include the run ID and failure category. Scheduled failures
  go through nightly only. Main and nightly share a repository tracking issue.
  Each process discovers it via the paginated issues API including closed
  issues, ignoring PRs. If absent, create a marked issue and list again.
  Concurrent creation can leave extra issues. Always use the lowest marked
  issue number and cache it. Keep the marker and issue intact.

Read all comment pages uncached, publish a random candidate with Board name
and UTC expiry if free, then re-read. Only the lowest live GitHub comment ID
wins, and the winner must see its own token. Later writers cannot displace
it. Update only that attempt's comment. Release losers and failed admissions.
A retry can reuse a live lease only with a matching local thread receipt.
The [application timer](../../board/app.py) checks every 30 seconds, renewing
at half the one-hour lifetime and releasing on completion. A crash costs at
most one lease. GitHub I/O stays outside the state lock.

This is cooperative exclusion assuming synchronized clocks and read-after-write
visibility. GitHub lists offer no transactional snapshot. Stale replicas,
malicious participants, editing the tracker or a stopped worker resuming after
expiry can defeat exclusion. A lease does not fence an already running agent.

## Enforcement and prompts

* [ciwatch.run_watch](../../board/ciwatch.py) opens an unowned main repair
  directly and binds its lease before launch. The ORCH notice reports that
  existing thread. For owner notifications, only the actual
  [threads.enqueue](../../board/threads.py) admission callback binds the
  lease and records the sent signature. Rejection releases the unused
  candidate. A directly created repair keeps its own lease even if the
  informational notice fails.
* [pr_sweep.repair_hold](../../board/pr_sweep.py) keeps a Board from starting a repair thread for a PR
  that no thread of its own has unless it is open and untouched for `pr_stale_hours`: a thread on
  another Board may own it. The skip is logged once per head.
* [pr_sweep.repair](../../board/pr_sweep.py) checks the PR lease before
  creation or wake-up. A finished adoption no longer owns later red heads.
  [pr_recovery.reconcile](../../board/pr_recovery.py) binds on admission
  alongside retry accounting.
* [watchdog.check_pr_recovery and check_nightly_ci](../../board/watchdog.py)
  already delegate to reconciliation and to `check_nightly_signals`, respectively.
  The latter and CI watch both reach `dispatch_nightly_signal`. No separate
  watchdog election is needed.
* The generated main task and notice changed in `ciwatch.py`. The static
  [orchestrator prompt](../../prompts/orchestrator-prompt.md) is unchanged.
  Python enforces ownership before dispatch. No model interprets claims.

[Two-Board tests](../../tests/test_multi_board_claims.py) exercise simultaneous
creation, successive main commits, finished adoption, admission rejection,
expiry, release, denied writes, CI filtering and nightly watchdog contention.
[Watchdog tests](../../tests/test_structural_watchdog.py) also verify that a
PR recovery attempt persists a claim while GitHub calls leave the lock free.

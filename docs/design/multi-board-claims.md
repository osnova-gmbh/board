# One repair across Boards

GitHub is the rendezvous point already shared by the watchers. No inbound
listener, pairing, shared credential or changes to remote Board authority are
needed. Set `board_name` in settings to a short public name unique to this
installation. It defaults to the hostname, which will therefore be visible
to repository readers. Roll out to all writers before enabling extra sweeps.

## Resources

* Use a marked issue comment on the PR across all heads and repair reasons.
  A label cannot carry a deadline and a shared editable comment lets racing
  writers overwrite each other. Each attempt owns its own comment.
* Use commit statuses for failed main and nightly workflows. Ordinary GitHub
  users can post these without installing a Checks app or provisioning a
  tracking issue. Scope main to the failed commit and nightly to run and job
  category on that commit. Route scheduled failures through nightly only.
  Each attempt has a distinct context. Use success for the coordination
  operation, never pending or failure. Keep these contexts out of required
  checks. They add history and can trigger status subscribers.

## Admission and lifecycle

After local policy and deduplication, read all pages without a cache. If free,
publish a candidate with a random identity, Board name and UTC expiry. Read
again and require our candidate to be visible and first by GitHub creation ID
among live candidates. For append-only statuses retain the initial ID for
ordering and the newest record for expiry. Later contenders cannot displace
an admitted worker. Retire losers and failed admissions. Never update another
attempt, even one with the same hostname. Read errors, missing identity,
rate limits and denied writes defer automatic work. Leave it retryable.

Bind the receipt to the thread in durable Board state at admission. Use the
existing thread row text for the holder. A periodic worker renews before
expiry while open and releases on completion. Do GitHub I/O outside the state
lock. A crashed writer costs at most one lease. Never revive an expired lease.
PR recovery and watchdog delegate through the same admission paths as sweep
and CI watch. For unowned main failures create the fix directly so the claim
has a concrete lifetime and ORCH cannot dispatch a second fix.

This is cooperative exclusion assuming synchronized clocks and read-after-write
visibility. GitHub lists offer no transactional snapshot. Stale replicas,
malicious repository participants, a stopped worker resuming after expiry or
manual edits can defeat exclusion. A lease does not fence an already running
agent. Ignore unrelated comments and never execute claim text.

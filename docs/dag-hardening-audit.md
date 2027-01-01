# DAG hardening audit

Board's DAG engine is `board/dag_dispatch.py`, with `board/startwhen.py` as its wave gate. This audit checks it
against how the earlier DAG/factory broke in `osnova-gmbh/osnova-attractor` and `osnova-gmbh/osnova-skillplane`.
There, the GitHub Actions sprint-DAG scheduler lives under
`plugins/osnova-core/skills/setup-factory/assets/`, shortened to `F/` below.

Each failure mode below cites its evidence (a commit, or a file at the current default branch), gives the invariant
a DAG engine must hold against it, and says how Board holds it. It then names the test in
`tests/test_dag_hardening.py` that covers it, or explains why the mode does not apply to Board's engine.

## How Board's engine works, in short

- `validate_and_plan` is pure. It validates the spec, sorts the nodes into Kahn levels, and splits any level wider
  than `max_wave_width` into sub-waves. Each node waits on its dependencies, plus the previous chunk if it is a
  continuation chunk.
- `dispatch_dag` turns every node into a thread. A later wave waits on the earlier ones through `start_when`.
  `startwhen.due` runs on every round of the board's loop and starts a wave once its conditions hold.
- The record in `store.state["dags"]` is the one source of truth. `dag_status` derives its view from that record
  and the threads.

## Guards added by this change

| Guard | Where |
| --- | --- |
| **All-or-nothing dispatch.** Every local node is created held (`dagHold`, refused by `startwhen.refusal`). The DAG is committed in one step after every node and its batch exist. A failure before the commit discards every node made so far, and the record says `rolled_back`. | `dispatch_dag`, `BoardDispatchBackend.commit` / `rollback`, `startwhen.refusal` |
| **Orchestrators after the commit.** Orchestrators are spawned only after the commit, on a best-effort basis: if a spawn fails, that is a warning and never leaves half a DAG behind. | `dispatch_dag` |
| **Idempotent replay.** The same spec under the same `dag_id`, or the same spec from the same actor with no `dag_id` within `IDEMPOTENCY_WINDOW_S`, returns the first answer (`replayed: true`) and creates nothing. A different spec under a `dag_id` already in use gets 409. So does a dispatch that is still in flight. | `_reserve`, `fingerprint` |
| **Bounded re-send of a rolled-back id.** A rolled-back `dag_id` can be sent again at most `MAX_DISPATCHES_PER_ID` times. Each re-send must wait `REDISPATCH_BACKOFF_S * 2^(n-1)`; sending sooner gets 429 with `retry_after`. | `_reserve` |
| **Bounded node retries.** A transient error (`OSError`, `TransientDispatchError`, or a 429/5xx `DagError`) is retried up to `NODE_ATTEMPTS` times. The delay grows exponentially up to a cap, with a deterministic per-node jitter. A permanent error is never retried. | `_with_retries`, `backoff_delay` |
| **Idempotent node retries.** Before a local retry, the engine looks for the thread the failed try may have made (`find_local_thread`). A remote placement uses a deterministic thread id, which makes the outbox `request_id` repeat, so the outbox de-duplicates it. | `find_local_thread`, `remote_thread_id`, `federation.place_on_node(thread_id=...)` |
| **Restart reconciliation.** `reconcile()` runs on every loop round (`orch.WATCHES`). A pending dispatch that belongs to another process (`BOOT`), or is older than `PENDING_LEASE_S`, is rolled back. A held node whose dispatch record is gone is discarded. Reconciliation is idempotent. | `reconcile`, `reconcile_watch`, `board/app.py` |
| **Explicit partial-failure policy.** `on_failure: "block"` is the default: the dependents of a failed node show `failed`, and independent branches keep going (`degraded`). With `"cancel"`, the first failure discards every node of the DAG that is still waiting, exactly once. | `validate_and_plan`, `reconcile`, `dag_status` |
| **Honest status.** A discarded, gone or permanently blocked node counts as `failed`, never as `finished`. A DAG has an `outcome`: `dispatching`, `running`, `degraded`, `failed`, `succeeded`, `cancelled` or `rolled_back`. It is `complete` only when every node succeeded. | `dag_status` |
| **Start bursts.** One round of `startwhen.due`, and a DAG's commit, start at most `startwhen.START_BURST` waiting threads. The rest start in the following rounds. | `startwhen.due`, `startwhen.start_burst` |
| **Pruning.** When more than `MAX_DAGS_KEPT` records exist, finished records are dropped first. A pending dispatch is never dropped. | `_prune` |
| **Model routing by normalized id.** Routing looks nodes up by their normalized id. A raw id with spaces used to raise `StopIteration`, which surfaced as HTTP 500. | `validate_and_plan` |
| **Repository passthrough for experiments.** `build_dag_payload` passes each task's `repo`/`repos` to its node, falling back to the arm's. A task's `cwd` takes precedence. Previously a cloud experiment node had no repository and was refused. | `board/experiments/adapters.py` |

## Failure modes and how Board holds each one

**1. Terminal failures never released active work, and the DAG stalled.**
A factory run that failed before opening a PR stayed `dispatched` and kept its concurrency slot. The real producer
emitted terminal report v2, but the scheduler only accepted v1, and a mocked validator hid the mismatch.

- Evidence: skillplane `90f4fb4` "chore: preserve assessment follow-up and factory hardening" (assessment F01).
- Invariant: every active node has a reachable terminal transition.
- Board: a node is a thread, and its end state is the thread's own state; no separate report protocol exists. A
  node whose dependency failed shows `failed`, not a silent `waiting`, and the DAG outcome becomes `degraded`,
  `failed` or `cancelled`.
- Tests: `FailurePolicy.test_a_discarded_node_counts_as_failed_and_its_dependents_show_failed_not_waiting` and
  `test_a_dag_whose_nodes_all_succeed_is_succeeded_and_marked_finished`. These run against the real startwhen and
  thread modules, with no mocked validator.

**2. The concurrency cap was restated as a constant instead of read from config.**
- Evidence: skillplane `90f4fb4` (F08).
- Invariant: a single cap, read from its configuration, enforced at every start.
- Board: the engine never restates a concurrency cap. Local runs are capped by `local_runs_max` in the run layer.
  The DAG layer adds `START_BURST`, a per-round start cap that covers the loop and the commit alike, and it
  checks `multi_orch.MAX_ACTIVE_SCOPED` before dispatching.
- Test: `StartBursts.test_a_wide_wave_starts_at_most_start_burst_per_round_and_each_thread_once`.

**3. Duplicate dispatch and non-idempotent retries.**
Serialized worker retries could create a second issue or run for the same task.

- Evidence: skillplane `24f5585` "fix(setup-factory): harden autonomous scheduler loop", and
  `F/.factory-scripts/sprint-dag/factory-adapter.test.mjs`.
- Invariant: a stable idempotency key, with side effects looked up before any retry.
- Board: the spec fingerprint and `dag_id` give replay. The reservation happens under `store.lock`. Node retries
  look for the thread made by the failed try, and remote ids are deterministic.
- Tests: `IdempotentDispatch.*` (including 8 concurrent dispatchers of one DAG producing one set of threads) and
  `BoundedRetries.test_a_retry_after_a_lost_reply_reuses_the_thread_instead_of_making_a_second`.

**4. Closed attempts poisoned idempotency, so a failed attempt could never be retried.**
- Evidence: skillplane `197fb53` "fix(setup-factory): retry closed factory attempts".
- Invariant: only live or successful attempts count as dedup evidence, and a failed attempt gets a bounded retry.
- Board: a rolled-back record does not block a re-send (no replay, no permanent 409). It allows
  `MAX_DISPATCHES_PER_ID` attempts, spaced by backoff. Only a record that succeeded is replayed.
- Test: `BoundedRetries.test_a_rolled_back_dag_id_is_resent_only_after_backoff_and_a_bounded_number_of_times`.

**5. Concurrent state writers lost updates.**
- Evidence: skillplane `24f5585` (state compare-and-swap, a single `sprint-scheduler` concurrency group) and
  `00994d8`.
- Invariant: a single writer, or compare-and-swap.
- Board: every DAG record and thread change happens under `store.lock`, in one process. `startwhen.start` pops
  `startWhen` under the lock, so it succeeds at most once however many callers race.
- Tests: `StartBursts.test_concurrent_completions_start_the_join_exactly_once` (8 concurrent `due()` rounds start
  the join once) and `IdempotentDispatch.test_concurrent_dispatches_of_one_dag_make_exactly_one_set_of_threads`.

**6. One failed state write wedged all progress.**
- Evidence: the skillplane `monitor-factory` skill ("close stale failed state PRs"), and assessment §4.4.
- Invariant: a failed commit is rolled back automatically.
- Board: a failed dispatch rolls back in the same call. A dispatch cut off mid-way is rolled back by
  `reconcile()`. A rolled-back `dag_id` can be sent again after its backoff.
- Tests: `AllOrNothingDispatch.*` and `RestartReconciliation.*`.

**7. Head-SHA mutation invalidated attested work.**
- Evidence: skillplane `CLAUDE.md`, and the `required_status_checks.strict` preflight added in `90f4fb4`.
- Board: not in the DAG engine. Board merges through its merge pipeline (`docs/merge-queue.md`), and nodes are
  threads, not attested PR heads. Nothing to change here.

**8. An unbounded evidence query crashed dispatch.**
- Evidence: skillplane `3af2bdb` "fix(setup-factory): bound PR evidence query".
- Invariant: reconciliation work is bounded.
- Board: `reconcile()` only reads in-memory state, and its work is bounded by `MAX_DAGS_KEPT` × `MAX_DAG_NODES`.
  The gh queries in `startwhen` are already paginated, spaced by `PR_EVERY`, and run off the loop. A spec is capped
  at 50 nodes, with at most 10 waits per node.

**9. A fresh run id on restart orphaned all prior state.**
- Evidence: attractor `docs/proposals/049-interrupted-run-recovery-and-runid-continuity.md`, and `c6121f4`
  "fix(foundation): resume the existing factory run when the plan node re-executes".
- Invariant: reconcile existing state before creating any new identity.
- Board: a restart never re-dispatches. `reconcile()` resolves whatever the old process left, and a re-send uses the
  same `dag_id`, which is either replayed or counted as a bounded retry.
- Test: `RestartReconciliation.test_a_dispatch_cut_off_by_a_restart_is_rolled_back_and_its_id_freed_for_a_resend`.

**10. A crash between a side effect and the terminal status lost work.**
- Evidence: attractor proposal 049 §4.3.
- Invariant: side effects complete before the terminal status, or are reconciled from a durable intent.
- Board: progress is written to the pending record node by node, and every node thread carries a `dag` marker and
  a `dagHold`. Nothing runs before the commit, so a crash at any point leaves only held threads, and `reconcile()`
  discards them.
- Tests: `RestartReconciliation.*`.

**11. Id collisions under parallel start.**
- Evidence: attractor `foundation/.foundation-logs/observe-2026-07-10.md` Obs #9.
- Board: generated ids come from `uuid4`, and thread numbers are allocated under the lock. The id of a remote node
  is a hash of the DAG and node ids, so retries reuse it by design.
- Test: `BoundedRetries.test_remote_placement_ids_are_stable_per_node`.

**12. Stale-item cleanup cancelled the work of live runs ("not me" was taken to mean "dead").**
- Evidence: attractor observe-2026-07-10 Obs #10.
- Invariant: reclaim work only with proof that its owner is dead.
- Board: `reconcile()` leaves alone a pending dispatch of this process whose lease is fresh. It rolls back only a
  dispatch whose `BOOT` differs (the process is gone) or whose lease expired.
- Test: `RestartReconciliation.test_a_live_dispatch_of_this_process_is_left_alone`.

**13. Zombie rows stayed `running` forever.**
A stub did the startup reconciliation, and expired jobs were never resolved.

- Evidence: attractor `2fa3dc0` "fix(foundation,factory): close the self-healing loop", and proposal 119 §2.1.
- Invariant: every non-terminal record has a lease, and a periodic sweep resolves it.
- Board: pending records carry `lease_s` and `boot`. `reconcile_watch` runs on every round, and a record whose
  local nodes have all ended is marked `finished`.
- Tests: `RestartReconciliation.test_a_dispatch_pending_past_its_lease_in_this_process_is_rolled_back` and
  `test_reconcile_is_idempotent`.

**14. Orphaned child processes and duplicate workers.**
- Evidence: attractor `docs/proposals/093-factory-foundation-recovery-and-run-completion.md` §2.3.
- Board: at the DAG level, a failed dispatch leaves no orphaned threads (rollback), and a held node whose dispatch
  is gone is discarded. Process-tree ownership belongs to the run layer (`runs`, the stray and zombie sweeps), not
  to the DAG engine.
- Tests: `AllOrNothingDispatch.test_a_failure_midway_rolls_back_every_node_already_made` and
  `RestartReconciliation.test_a_held_node_whose_dispatch_record_is_gone_is_discarded`.

**15. Recovery created replacements instead of resuming.**
`failOrRedispatch` double-spawned.

- Evidence: attractor proposal 093 §2.2, and `a8d45e3`.
- Invariant: a retry keeps the same identity and increments an attempt count, exactly once.
- Board: a node retry reuses the thread made by the failed try, and a DAG re-send keeps its `dag_id` with
  `attempts` incremented. Nothing re-dispatches automatically.
- Tests: `BoundedRetries.*`.

**16. Retry storms from stacked retry budgets.**
The attractor run recorded 49 attempts for 22 tasks.

- Evidence: attractor proposal 119 §2.1/§2.3, and `fe3be31`.
- Invariant: one retry authority and one budget, with failures classified.
- Board: a single retry loop (`_with_retries`) with a fixed `NODE_ATTEMPTS` budget, and only transient errors are
  retried. DAG re-sends have their own budget (`MAX_DISPATCHES_PER_ID`).
- Tests: `BoundedRetries.test_a_persistent_transient_error_stops_after_node_attempts_and_rolls_back` and
  `test_a_permanent_error_is_not_retried`.

**17. Rate limits and thundering herds.**
Overload errors were not classified, retries used short linear delays, and every process probed an exhausted route
at once after a restart.

- Evidence: attractor `docs/proposals/112-role-scoped-llm-route-pools-and-failover.md`, proposal 093 §2.1, and
  `a8d45e3`.
- Invariant: treat 429 and overload as transient, back off exponentially with jitter, and cap bursts.
- Board: 429/5xx and `OSError` count as transient. `backoff_delay` is exponential with a cap and a per-node jitter,
  and the re-send backoff returns `retry_after`. `START_BURST` spreads a finished wide wave over several rounds.
- Tests: `BoundedRetries.test_backoff_jitter_is_reproducible_capped_and_spreads_nodes` and `StartBursts.*`.

**18. A crash between the intent and the dispatch wedged the task.**
Inferred from the code: no incident was recorded.

- Evidence: `F/.factory-scripts/sprint-dag/factory-adapter.mjs` `dispatch()`.
- Invariant: a write-ahead intent has a lease.
- Board: the pending record is that intent. It has a lease, and `reconcile()` resolves it.
- Tests: `RestartReconciliation.*`.

**19. A partial group failure redid successful siblings.**
- Evidence: attractor `docs/proposals/DONE-054-partial-group-commit-and-failed-task-requeue.md`.
- Invariant: status is tracked per node, and completed nodes are never re-dispatched.
- Board: each node has its own thread and its own state. Under `block`, a failed node stops only its dependents.
  Replay never creates new threads.
- Test: `FailurePolicy.test_block_policy_keeps_independent_branches_waiting`.

**20. A failed dependency blocked its dependents permanently, with no cancellation or quarantine.**
- Evidence: `F/.factory-scripts/sprint-dag/scheduler.mjs` `computeSchedule`.
- Invariant: an explicit partial-failure policy.
- Board: the new `on_failure` field. With `"block"`, dependents show `failed`, the chain's block is raised once (a
  startwhen event), and the DAG is `degraded`. With `"cancel"`, every waiting node is discarded once and the DAG is
  `cancelled`.
- Tests: `FailurePolicy.*`.

**21. Silent success on a missing run.**
A run that could not be found was treated as passing.

- Evidence: attractor `cb8e43b` "fix(foundation): stop the verdict gate going blind on unresolvable runs".
- Invariant: fail closed, and a DAG with zero completed work is never `complete`.
- Board: a node whose thread is gone is `gone`, which counts as failed. Before this change, a discarded node
  counted as `finished`, so a DAG whose nodes had all been discarded reported `complete: true`. `complete` now
  means that every node succeeded.
- Test: `FailurePolicy.test_a_discarded_node_counts_as_failed_and_its_dependents_show_failed_not_waiting`.

**22. A missing graph edge made a legal exit invalid.**
The state machine had no transition for fail combined with max continuations.

- Evidence: attractor `0cd9190`.
- Invariant: the state machine is total.
- Board: every node state (waiting, working, goal_reached, done, blocked, failed, discarded, gone) maps to exactly
  one bucket, and every DAG state has an outcome. A spec with a cycle, an unknown dependency, a duplicate id, or
  too many waits is refused up front with a 400 that names the nodes involved.
- Tests: `WavePlanningProperties.*`, which include 300 random DAGs and 200 random cycles.

**23. A diamond join dropped a sibling's output.**
`-X theirs` was used for parallel merges.

- Evidence: attractor `3e1a319` "fix(factory): preserve parallel submodule outputs", and
  `docs/proposals/DONE-048-proposal-completeness-and-parallel-hardening.md`.
- Board: a join node waits on each of its parents exactly once, even if a parent is listed twice. When it starts,
  `startwhen.start_facts` gives it the result of every parent. Merging is the merge pipeline's job.
- Test: `WavePlanningProperties.test_a_diamond_join_waits_on_each_parent_once_even_when_named_twice`.

**24. Workers bypassed isolation and gates.**
- Evidence: attractor `25be87e` "fix(factory): enforce deferred checkout isolation".
- Board: the preflight refuses a network path, the running Board checkout, and Board's data folder as a node `cwd`,
  all before any thread is made. This is existing behaviour (`Guards` in `tests/test_dag_dispatch.py`), unchanged.

**25. Telemetry loss was taken for death, and events were lost.**
- Evidence: attractor observe-2026-07-05, and proposal 120 §3.2.
- Board: liveness is decided from the board's own thread state (held in memory and saved), not from a separate
  event poller. The reconciler decides from `BOOT` and the lease, never from a missing heartbeat.

**26. Several sources of truth, and state drift.**
- Evidence: attractor proposal 119 §2.2/§2.5.
- Invariant: one authoritative store.
- Board: `store.state` holds both the DAG record and the threads. `dag_status` is derived from them and never
  stored. Each node's `dag` marker lets `reconcile()` rebuild the links even without its record.

**27. Evidence expired before recovery.**
- Evidence: skillplane assessment §4.6.
- Board: records are kept by count (`MAX_DAGS_KEPT`), not by age. The records dropped first are finished ones, and
  a pending dispatch is never dropped.
- Test: `RestartReconciliation.test_pruning_keeps_pending_dispatches_and_drops_finished_records_first`.

## Limits that remain

Two limits listed here earlier are now closed:

- **Orphaned remote nodes are taken back.** When a rollback happens after a remote node was placed, the node is
  retired at once: `BoardDispatchBackend.retire_remote` sends a `thread.delete` through the federation outbox
  (`federation.retire_placed`). If the peer does not acknowledge it (unreachable, refused, or an error), the entry
  stays under `orphaned_remote` in the DAG record. `reconcile()` then retries it on every loop round once its
  backoff has passed (`ORPHAN_BACKOFF_S`, doubling up to `ORPHAN_BACKOFF_MAX_S`), with no attempt limit, until the
  peer acknowledges it (`removed`). A record that still has such an entry is never pruned first, and `dag_status`
  shows the entries. Tests: `OrphanedRemoteRollback.*` and
  `RealFederationRetire.test_the_board_backend_retires_through_a_real_outbox_until_the_peer_acks`.
- **The `threads/new` fallback is all or nothing.** This is `HttpDagAdapter._dispatch_by_waves`, used for boards
  without `/api/dag/dispatch`.
  - Every node is created waiting. Edges become `goal_reached` waits. A wave with no edges into it waits for the
    previous wave to answer, instead of the adapter blocking until those runs end. The first wave waits on a time
    `FALLBACK_HOLD_S` ahead.
  - Once every node exists, the first wave is started through `/api/threads/start-when`.
  - If a node fails part-way, every thread made so far is discarded through the same route, and the error names any
    thread that could not be discarded.
  - Tests: `FallbackAllOrNothing.*`, which run against the board's real HTTP handler.

What remains:

- A remote peer can refuse `thread.delete`, for example when the master's key does not have the peer's owner role.
  Such an entry is retried with capped backoff indefinitely, and it stays visible under `orphaned_remote` until
  someone removes that thread on the peer.
- The fallback's stagger waits on at most `FALLBACK_MAX_CONDS` (10) threads of the previous wave. This is the limit
  on start conditions per thread, so a wider previous wave staggers on its first ten threads only. If the commit
  cannot start a first-wave thread, the error says so, and that thread starts by itself when its hold time passes.
- `START_BURST` caps starts per round, not per hour. Rate limits per provider remain the job of the quota and route
  layers.

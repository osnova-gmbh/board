# The orchestrator's drivers: do they collide?

Checked on the real history of 1-13 Dec 2026 (the state file, `data/logs`, `data/decisions.jsonl`, the archived
orchestrator conversations, `orchEvents`, `orchRounds`). Times are UTC.

## The drivers

| Driver | Sends | Waits for |
|---|---|---|
| The user, a thread's note, an agent's message | the message itself | the main run; after 12 s of a busy main run, the intake lane (a fork of the main conversation) |
| The review round (`rounds.py`) | one message listing what needs attention | every 15 min; skipped while the orchestrator runs or has a message waiting |
| The engine's events (`events.py`, `orch.flush_events`) | one message with every due event | the event's level delay; never while the orchestrator runs or has a message waiting |
| The CI watch (`ciwatch.py`) | one message with the red items | every 15 min; skipped while the orchestrator is busy |
| (until 12 Dec 02:35) a scheduled check-in loop outside the board | one message every 30 min | nothing |

Each one checks "is the orchestrator busy?" for itself, and until now each kept a memory of what it had sent that the
others could not read.

## What collided, with evidence

| # | Question | Found | Now |
|---|---|---|---|
| 1 | Two runs at once | **Yes, twice, in the main lane.** 3 Dec 16:32:42 and 5 Dec 20:02:16: two orchestrator logs started in the same second on one session (message `a719360807`, queued 20:02:04, and `85c5d0b5bd`, sent 20:02:16, both running until 20:02:25 and 20:02:27). The cause is a gap in `runs.start_run`: the run that ends starts the next queued message after it has let go of the thread, and a message sent at that moment sees an idle thread. Main plus intake at the same time (three intake runs since the lane came back on 13 Dec 17:21) is by design. | `start_run` claims the thread (main's own guard: one starting run per thread, a skipped start is logged `start-skipped`); the second message stays queued and runs when the first run ends. |
| 2 | The same item handled twice | **Yes: 78 pairs.** An event and a round named the same thread within 30 min (12-13 Dec). Example: T169 went to ORCH four times on 12 Dec: round `bbeb500030` at `2026-12-12T12:27:00Z`, event `b6f51864da` at `2026-12-12T12:51:51Z`, round `0b3343a87c` at `2026-12-12T13:12:07Z`, event `8a83627804` at `2026-12-12T13:14:34Z`. All four records name T169 in `text`; their `id`, `at`, `thread` and `orch_kind` fields are in `data/archive/ORCH-20261212-211731.json`, under `messages`. These four records illustrate the finding, rather than enumerating all 78 pairs. Each costs a run. The events, the round and the CI watch had separate memories. Separately, until 13 Dec 16:48 a round listed all ~41 unchanged threads again every hour (rounds at :49 of 10:49, 11:49 ... 16:51): the "re-lists open ones hourly" rule of 12 Dec, removed by `c7efef9`; the rounds since 17:06 list 2-3. | One ledger of what the orchestrator was told (`told.py`): a driver leaves out a thread another driver told it about, unchanged since, within 2 h, when that message got a usable answer. Logged as `told-already`. |
| 3 | A round message superseding a user's answer | **No case in the data.** In the 19 times a board-made run followed a user's or a thread's run, the orchestrator's open question stayed on its row each time. In the code a round, event or CI message is only made while the orchestrator is idle with nothing queued, and the user's message goes to the intake lane. One gap was left: when a board-made message and a person's message were both queued, the oldest ran first. | The user's words and the threads' notes run before what the board wrote itself (`intake.first_to_run`). |
| 4 | Events lost while busy | **Not while busy** (they wait, merge and go out after the run). **Lost with a failed run**: `flush_events` emptied the list before sending and nothing put it back when the run failed, was stopped or ended at the usage limit. Rounds had this since 12 Dec; events did not. The data has no failed events message (the five failed messages of 12 Dec 00:05-01:35 were four check-ins and one round, all "weekly limit"), so this is a code finding, not an observed loss. | An events message that gets no usable answer puts its events back, to go out again after 15 min. |
| 5 | The intake fork and the main run giving opposite orders | **Not observed.** The fork lane ran three times (13 Dec 17:21, 17:50, 17:52); the threads they made (none, six, then one) were all different. One order was held back rather than contradicted: at 17:55:20 the intake lane's go-ahead for a live run was refused because the decision engine had an open decision on that thread (`order-held`). The engine reached the same answer 2 min later, so nothing was lost, but a held order is not kept: the sender is told and must send again. | Unchanged (see "still open"). |
| 6 | The engine and the orchestrator giving opposite orders to a thread | **Yes, 65 pairs within 10 min** (12-13 Dec). This counts messages from different drivers close in time, not 65 proven contradictions. One pair with real harm is on T406 (academy-site): engine message `c7ba435520` at `2026-12-13T14:59:02Z` told it to merge its pull request ("under the policy the merge decision is mine") although the user had said "open a PR; don't change ... anything in production"; correction `46b1f4dcdb` followed at `2026-12-13T15:00:28Z`, after the merge went live. Both messages began "Orchestrator:" (the engine's too). Their `id`, `at`, `thread` and `text` fields are in `data/state.json`, under `messages`; the first has `orch_kind: continue`. These two records evidence the contradiction, rather than enumerating all 65 proximity pairs. | Names and ids (orders and decisions) and one decider at a time came with `ed1ce61`; the engine's go-ahead needs a declared step and the user's limits are read before it decides (separate work). Not repeated in this change. |

## What was changed

- `told.py`, used by `orch.flush_events`, `rounds.run_round` and `ciwatch.run_watch`.
- `orch.events_back`, called when the orchestrator's run ends (`intake.settle_merged`).
- `intake.first_to_run`, which chooses the orchestrator's next queued message in the intake lane and in `runs.py`
  after a run ends, after compaction, and during queue recovery.
- Tests: `tests/test_orch_collisions.py`.

## Still open

- A held order (an order of the orchestrator that meets an open decision of the engine on the same thread) is refused,
  not kept. The orchestrator is told and decides again; that works only if its run is still there to do it.
- The engine can still decide against what the user said in the thread; that is the attribution and go-ahead work, not
  the drivers.

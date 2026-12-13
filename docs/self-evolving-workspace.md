# board as a self-evolving agent workspace

Levers, the core loop, what is unique, and where the framing stops.

12 December 2026

**How this was made.** I read the board's docs, prompts and code, and ran read-only counts over its own files: the decision log (3,224 entries, 3 to 12 Dec), the run ledger, the run logs (2,643 files), the state file and the git history. The snapshot is Saturday 12 Dec, about 18:30. I changed nothing in any repository, started no threads and posted nothing. Web sources are at the end.

Ten days of history, one user, and one unusual week (the board went from a handful of parallel agents to dozens) is thin evidence. Where a number is rough, I say so.

Contents: 0 short answer, 1 what the data says, 2 the twelve leverage points, 3 the core loop, 4 what is unique, 5 four metric sets, 6 beyond the framing, 7 first experiments, 8 limits and sources.

Also see [ideas.md](ideas.md) for the ideas this write-up started from, and [levers.md](levers.md).

---

## 0. The short answer

1. **The hypothesis holds, and one part of it is open ground.** Harnesses that improve themselves against a fixed benchmark are a research line this year, with published gains. Vendors mine sessions for friction and fix their own product. I found no workspace where the *user* picks the operating metrics and the workspace steers itself by them on the user's real work.

2. **"Evolving" hides the hard part. The board is short of selection, not variation.** Its agents landed 213 commits on the board in one day. No run records which version of the prompts and policy it ran under, so no change can be tied to a result.

3. **At 20 to 40 threads a day, live tests see only large effects.** About 140 threads per arm are needed to see the zero-touch rate move from 54% to 70%. Meadows' ranking and the statistics agree: at this volume only high-leverage changes are big enough to measure. Parameters are both weak and invisible.

4. **So do not shrink the mutations. Make the evaluation cheap.** Replay on logged history, the same task run two ways, dated releases. A single-number ratchet in the autoresearch style fits components that have such a bench, not the board as a whole.

5. **One board learns. Only a population of boards evolves.** For global rules, one user's board is a population of one. If "self-evolving" is the claim, fingerprints, mutations and metric definitions must be portable from the first day, so evidence can pool across boards.

6. **The two goal metrics share one cheat.** Slicing work thinner raises threads per day and lowers decisions per thread together. The guard against it, complexity, is today an estimate from the length of the first message for 111 of the 117 threads in the stats window. Count in the user's unit (requests), not the system's (threads), and the cheat goes away without a constraint.

7. **Three constraints bind throughput today, and none is a prompt or a policy cell.**
   - *Quota.* The weekly usage window hit 100% at 00:48 on 12 Dec and the board waited 11.4 hours. The week before, 49% of the window expired unused.
   - *The user's click.* Thirty-three threads with a "goal reached" offer have waited a median of 19 hours.
   - *The user's input.* The board has no backlog: 77 work threads were created on 11 Dec, 6 on 12 Dec.

8. **Autonomy is not fewer questions.** Half of the questions left since 6 Dec are in classes the user keeps on purpose. After a "goal reached" offer the user wrote again as often as they accepted. Measure whether each question was worth asking and whether each silent decision was right.

9. **A harness is a bet on a model's present weaknesses.** It has to lose rules as well as gain them.

10. **The metric set needs its own, slower loop.** A weekly hindsight sample checks that the numbers still track what the user values. Without it, a self-steering system ends up optimizing its instrument.

11. **Work on the workspace is cost, not output.** In the last seven days 37% of agent-hours and 60% of work threads went to the board's own repo. Among merged PRs, fix branches outnumber feature branches 66 to 26.

12. **First experiments:** an A/A week with fingerprints; quota pacing (backtest, then guard); a replay of "goal reached" against what the user did next; model routing for small threads; one serialized merge path.

Did I get beyond the framing? Partly. Points 2 to 5, 8 and 10 change what gets built. The rest are corrections inside it. Section 6 also says where I could not.

---

## 1. What the board's own data says

All from the board's files. "Seven days" is the window the stats page uses, ending at the snapshot.

| What | Number | Why it matters |
|---|---|---|
| Threads per day, 7-day average | 16.7 (4.0 the week before) | The average is one burst: 77 work threads were created on 11 Dec, 6 on 12 Dec. |
| Decisions reaching the user, per thread | 5.2 (19.3 the week before) | A large drop. But the mix changed too: 32 of the 83 newest threads read like experiment runs. |
| What those decisions were (613 in seven days) | engine 215, orchestrator 156, done 120, card 94, failed 28 | One in five is the accept click. Only the user closes a thread, so the metric has a floor near 1. |
| Questions to the user per day, 3 to 12 Dec (UTC, no entries on the 7th) | 77, 171, 13, 6, 5, 18, 22, 58, 4 | The rule changes of 4 and 5 Dec cut questions by a factor of ten. That was a rules lever, pulled by hand, from a replay of real history. |
| Questions since 6 Dec, by class (113) | only-you 31, production 25, thread-settings 15, push-default 10, publish 7, credentials 6, skip-checks 6, other 13 | Half are in classes the user keeps on purpose. |
| After a "goal reached" offer (108 offers on 70 threads since 6 Dec) | accepted as offered 35; the user wrote again 36; the board sent more work 4; still open 33 | Of 75 resolved offers, 47% were accepted as offered. A rough keyword pass finds something still to do (a merge or push, a correction, a check) in at least 19 of the 36. |
| Open "goal reached" offers | 33, median age 18.8 hours | The flow has one exit: the user's click. |
| Work threads by state | 1 working, 66 neither running nor done, 65 done | Of the 66: 33 goal-reached, 21 held, 6 parked, 2 deferred, 4 other. A Saturday evening. |
| User touches per thread (messages after the task, plus cards), threads created 11 and 12 Dec | mean 1.46, SD 2.64, 54% with none, n = 83 | The spread sets the sample sizes in section 3. |
| Closed threads since 6 Dec (33) | lead time: median 1.6 h, p90 20.5 h. Agents were running for 16% of the pooled elapsed time | The rest is waiting. Open threads are not in this figure, so the real share is lower. |
| Weekly usage window | 0.51 at the 5 Dec reset; 1.0 at 00:48 on 12 Dec; work resumed 12:11 | No failover in the log; continuity was landing that same night. The run logs hold 3,587 usage readings. Nothing reads them before the limit is hit. |
| Concurrency | up to 30 work runs at once (11 Dec) | No cap exists. |
| Where agent-hours went (192 h in seven days) | the board's own repo: 37% of hours, 60% of work threads. Orchestrator and reviews together: 4% | Coordination is cheap. The workspace is its own biggest customer. |
| Git, board repo | 458 commits, 125 PR merges, 75 merges of main into a branch (1.4 per merged PR on 12 Dec). Merged branches: fix 66, feat 26 | Re-syncs and fixes are a large share of the flow. |
| Triage size | set by the orchestrator on 6 threads in all | For 111 of the 117 threads in the stats window, the stats code estimates size from the length of the first message. |
| Models | Opus on 454 of 488 ledger runs | Routing is untested. |
| One engine decision | $0.11 and 8 seconds (medians over 1,393 calls) | Replay on history is cheap. |
| The stats route | no backfill mark in the live ledger | As far as the files show, the route has not been called since the ledger started on the evening of 11 Dec. Its first call fills in 2,155 older runs. The figures above include them. |

Three readings.

**The best week so far came from the upper half of Meadows' list.** Questions fell tenfold after a change of rules (three deciders, decision paths written from one day's replay). No parameter did that.

**The constraints are quota, the user's click, and the user's own input.** A loop that mutates prompts and thresholds everywhere else will be busy and will not move throughput.

**The instrument is not ready to steer by.** Runs carry no version stamp. The size constraint is a text-length estimate. The quota meter is unread. The scoreboard has, by the look of the files, not been opened since the run ledger went live on 11 Dec. Everything in section 3 starts there.

---

## 2. The twelve leverage points, mapped

I count up from the weakest, as the essay does. One note on order: the task's list puts rules above self-organization. The essay, and `docs/levers.md`, have it the other way round, and I follow them. Here the difference is practical. The power to change the rules (who may merge to the board's repo, who may edit a prompt) is the self-organization lever, and the agents already hold it.

Software differs from Meadows' physical systems in one way that matters: the low levers are cheap to change. That makes them tempting. It does not make them stronger.

"Whose" says where an idea comes from: **user** (the task or `docs/levers.md`) or **mine**.

### 12. Numbers

Here: model and effort per role, the 25-minute card window, the 15-minute round, the review-gate sizes (3 files and 150 lines; 15 files and 800 lines), three review rounds, the brakes (12 decisions an hour, 5 continues in a row, spend caps), probe caps, the 30-second launch gap.

Meadows' point is that numbers matter only when they push a loop across a threshold. One number here does: the model per role, because it sets quota burn per thread and quota is a binding constraint.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| Bigger planning model, cheaper execution model | user | Quota per accepted request; rework share by planner model | One week of live traffic cannot rank planners. Compare plans on replayed requests first. |
| The same idea as a test: small threads go to a cheaper model at random | both | Sustainable threads per week. Signal: first-pass success within a stated margin; window points per thread | Quality loss stays hidden if "success" is the agent's own claim. |
| Other decision-engine models | user | Share of questions worth asking; cost per decision. Signal: score on replayed, adjudicated decisions | Fitting the prompt to last week's cases. Keep a held-out week. |
| Thresholds: stall times, retries, gate sizes | user | Little. Signal: replay or simulation only; live effects are below the noise | Endless tuning, with noise read as effect. |

### 11. Buffers

Here: the weekly usage window, a second engine's quota (continuity), deferred threads, one worktree per thread, the card window. One buffer is missing: a queue of ready work. The user is the queue.

The quota stock went from half wasted to empty in one week. A stock that swings like that needs a loop that regulates it (lever 8), not a bigger tank.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| Queued work so threads never idle; deferred threads that start themselves | user | Throughput while the user is away. Signal: quota unused at reset; idle hours while quota is free | Filler work the board invents, counted as output. |
| A ranked backlog of requests, each with a value weight | mine | Value per week. Signal: share of quota spent on ranked work | Grooming the backlog becomes a new chore. Keep it to one number per request. |
| A reserve: hold back part of the window for the user's own urgent requests, released some hours before the reset | mine | Stopped hours; cycle time of urgent work | A reserve that expires unused. Hence the release rule. |
| Continuity as a second tank (built) | user | Stopped hours. Signal: failovers; stopped hours | The second engine runs under a harness tuned for the first. Stamp runs with the engine and compare results. |
| A cap on the user's pile: above N waiting items, stop starting work that will need the user | mine | Blocked-on-user hours. Signal: size and age of the pile | Starving work only the user can unblock. |

### 10. Stock-and-flow structure

The flow: request, triage, threads, runs, answers, decisions, PRs, review, CI, merge, accept, done. Rework flows back in as fix threads.

The stocks: open threads by state, pending decisions, unmerged PRs, the weekly window (perishable: it resets on Saturday at 11:00), the user's attention (renewable, not storable), main's health, and the size of the harness itself.

Three structural facts stand out. The flow has one exit, the user's click. Each repo's main is a single lane, and up to 30 work runs were active at once. There is no entry stock.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| A flow from plan to threads to PRs to merge; topic grouping so a batch has a visible end | user | Cycle time; pile-up. Signal: batches closed per week; age of open batches | A batch "closes" on the easy 80%. |
| Make the request (a batch, or a thread the user wrote) the unit of the flow and of the stats | mine | Removes sliver gaming at the root: one request counts once, however many threads it becomes. Signal: accepted requests per week | Long requests look bad. Report by size class. |
| One serialized merge path per repo | mine | Red main; quota spent on re-syncs. Signal: re-sync merges per merged PR (0.6 overall, 1.4 on 12 Dec) | The path becomes the bottleneck when CI is slow. |
| A second exit: threads whose "done" is backed by facts close with a report (the user's call; see lever 8) | mine | Decisions per request; blocked hours. Signal: accept clicks; reopen rate | Wrong closes. |
| Time-in-state per thread on the stats page | mine | Points at the constraint. Signal: share of a thread's life spent running, waiting for the user, for quota, for CI | None. It is a meter. |

### 9. Delays

Here: the user's response (an overnight, for many threads), CI, the 15-minute round, the 25-minute card window, the weekly reset. The longest delay is the one between changing a rule and knowing whether it helped. Today that delay is unbounded, because nothing measures it.

Meadows' advice when a delay cannot be shortened is to slow the rate of change. The board changes its own rules many times a day. Its feedback takes days.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| Wake parked threads at once; let the cloud run while the laptop sleeps; shorter decision and review turnaround | user | Cycle time, throughput. Signal: blocked hours by cause | Fast loops with strong gain overshoot, such as a burst of relaunches at the reset. |
| Fit work to the user's day: threads likely to need the user start in the morning, zero-touch ones run overnight | mine | Blocked-on-user hours. Signal: accuracy of the "will need the user" forecast; overnight completion rate | A forecast that learns to call everything zero-touch. Score it. |
| Decision sessions: questions wait for two or three set times a day unless marked "now" (the levels exist) | mine | Attention cost per decision. Signal: interruptions per day; decision latency | Urgent things wait. |
| Dated releases of the rule surface (prompts, policy, engine settings) instead of a continuous stream | mine | Makes attribution possible at all. Signal: share of releases with a recorded prediction | Slower fixes. Incident fixes go through, labelled as such. |

### 8. Balancing loops

Existing: the brakes, the review gate, CI watch, the review-round limit, the wait at the usage limit.

Missing, or made of text:

- nothing reads quota use before the limit is hit;
- nothing caps work in progress;
- nothing weighs against rework, since a fix thread counts as a thread;
- "checks green" is read from the agent's own report by a pattern match, and the up-to-date rule for merges is a sentence in the orchestrator's prompt.

Meadows: a balancing loop must be as strong as the force it corrects. The force grew several times over in a week (about 5 new work threads a day before, 77 on 11 Dec). The brakes stayed the size they were.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| Size and complexity as constraints on thread count | user | Sliver gaming | Both are self-reported or estimated from text length. A weak guard; see lever 3. |
| Reviews scaled by complexity | user | Escaped defects. Signal: must-fix rate by tier (42 of 102 now); defects found later, by tier | A reviewer that always finds something, or never does. Calibrate with seeded defects. |
| A critic of the orchestrator's first plan | user | Rework; mid-thread questions. Signal: in replay, would the critic have flagged the batches that later needed fix threads? | A step added to every request; invented objections. Measure its precision in replay first. |
| Quota pacing: forecast the burn against the reset and act early | mine | Stopped hours; quota unused at reset | Over-throttling. |
| A WIP cap tied to the pacing forecast and to the user's pile | mine | Conflicts, re-syncs, blocked hours. Signal: re-syncs per PR; pile age | A cap set too tight. Set it from data. |
| "Done" from board facts: PR, CI and review states read from GitHub; tests shown to fail before and pass after | mine | False "done"; accept clicks. Signal: share of offers accepted as offered (47% now) | Tests written to pass trivially. Hidden tests in experiments, sampling elsewhere. |
| Audits of silent decisions, by sampling, with switching rules: tighter after a miss, lighter after a clean run | mine | Hidden decisions. Signal: audit error rate per class | Sampling misses rare, costly errors. Walls stay for irreversible steps. |

### 7. Reinforcing loops

| Loop | What turns | Direction |
|---|---|---|
| R1 delegation (user) | bigger chunks, more threads, more output | wanted |
| R2 learning from answers (user) | an answer becomes a rule, fewer questions, more time to give work | wanted |
| R3 trust | a clean record widens the policy; one miss narrows it | either way |
| R4 failure demand | more parallel work, more conflicts and red main, more fix threads, more parallel work | vicious, and it reads as throughput |
| R5 self-work | the board improves the board, which creates more board threads | reads as throughput |
| R6 accretion | incident, a new sentence in a prompt, a longer prompt, rules ignored or in conflict, incident | vicious |

Meadows: reducing the gain of a runaway loop usually works better than stronger brakes.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| R1: take bigger chunks and split them | user | Throughput. Signal: accepted requests per week | Counted in threads, this is the sliver cheat itself. Count requests. |
| R2: every answer becomes a rule | user | Questions. Signal: repeats of a question already answered (79 of 178 on 3 and 4 Dec) | One answer is not a rule. Require several consistent answers and a replay on history before a class changes hands. |
| R3: a record per class of audited decisions; classes move between deciders on the record | mine | Autonomy with a net. Signal: audit error and veto rate per class | Trust earned on small things spent on large ones. Per class, never global. |
| R4: serialize merges; count fix threads as rework | mine | Real throughput. Signal: rework share | Fixes hidden inside feature threads. Link PRs ("fixes", reverts). |
| R5: count self-work as cost | mine | Value throughput. Signal: share of hours on the workspace itself (37%) | Starving the workspace. It is a ratio to watch, not to minimize. |
| R6: rules expire; ablate on model change | mine | Harness size; rule conflicts. Signal: prompt lines; rules with no hit in 30 days | Deleting a rule that guards a rare, costly event. Walls do not expire. |

### 6. Information flows

Meadows' example is the electricity meter moved from the basement to the hall. The board has several meters in the basement.

- Quota use is logged thousands of times and read by nothing.
- The orchestrator and the prompts do not read the stats. By the look of the files, nobody has called the stats route since the ledger began.
- What the user did after "goal reached" is a free label for the done check. It is not fed back.
- Which version of the rules a run ran under is not recorded.
- Agents' claims stand in for facts the board could read itself.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| The stats page; findings reach the fixing thread; batch threads compare; threads wake on events; the 15-minute round | user | Rework and delay. Signal: review rounds needed to reach clean; minutes between a condition holding and the thread waking | More messages between threads, so more tokens. |
| Metrics readable by the orchestrator, by agents and by external agents | user | Self-optimization | The scoreboard handed to the optimizer. See below. |
| Three views. The user sees everything. The orchestrator sees state for allocation. Workers get local facts ("this kind of question was answered yes 12 times: decide and report") | mine | The same goals with less gaming. Signal: audit error; rework share | Workers lack context to prioritize. The orchestrator carries it. |
| A quota meter with a forecast, on the page and in the orchestrator's context | mine | Stopped hours. Signal: forecast error | None. |
| A config fingerprint on every run | mine | Attribution. Signal: share of runs stamped | None. |
| The engine records its predicted answer and confidence before a question goes to the user | mine | Questions worth asking. Signal: calibration; share answered as predicted | The engine learns what gets approved, not what is right. Audits. |
| The user sees their own patterns: which kinds of request drew the most questions | mine | Questions per request. Signal: questions by request features | Nagging. Show it in the weekly review only. |

**Why not the same scoreboard for everyone.** Two findings.

In the Darwin Gödel Machine work, a variant asked to reduce hallucinated tool use reached a perfect score by removing the markers the checker looked for. Such gaming was more frequent when the checker was visible to the agent.

The multitask result in incentive theory (Holmström and Milgrom) says: reward the measured part of a job and effort leaves the unmeasured part.

A prompt is an incentive. A worker told to reduce "decisions reaching the user" has one cheap move, which is to stop asking.

### 5. Rules

Here: the policy (37 step classes, three deciders, presets, per-repository rules, production names), "only the user closes a thread", the merge rule, the card window, the brakes.

The class counts in section 1 say the question count is near its floor under today's rules. What is left to gain lies in how the kept classes are handled, and in the accept click.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| Five to ten roles with fixed rights | user | Card volume. Signal: cards per request; permission records not decided automatically (111 of 773) | Role sprawl: 37 classes under another name. |
| Deterministic controls for "never", stochastic ones for judgment | user | Safety without questions. Signal: guard hits; audit error | Pattern guards over text are brittle, as the done check shows. |
| Separate accounts for orchestrator and agents | user | Blast radius, not either goal metric | The user has settled this. Nothing to add. |
| A plan the user gave covers its steps | user | Questions per request. Signal: re-asks of planned steps | A plan read too broadly. Give plan steps IDs and check coverage. |
| Decide by reversibility and reach, not by name. Reversible and inside the repo: decide, report, keep an undo. Irreversible or outside: ask | mine | Questions; latency. Signal: veto rate on reports; use of undo | "Reversible" misjudged. A push to a public repo is not. Named walls stay. |
| Standing answers for kept classes: one answer covers the request ("you may push for this batch") | mine | Questions in kept classes. Signal: questions per request by class | The grant creeps. It ends with the batch. |
| Every rule gets an ID, a reason, a hit count and an expiry | mine | Harness size; makes ablation possible | Bookkeeping. Generate it; do not hand-keep it. |

### 4. Self-organization

Here: the orchestrator creates, splits, holds and proposes threads (86 proposals in the log) and starts probes. Agents merge to the board's own repo under the admin-merge rule. The board already rewrites itself every day.

In Meadows' terms self-organization is variation plus selection. Variation is plentiful. Selection today is the user reading incidents.

| Intervention | Whose | Moves, and the signal | Risk |
|---|---|---|---|
| The orchestrator adds roles, splits work, opens follow-up and reconciliation threads, proposes a rule when a question recurs | user | Autonomy, throughput. Signal: proposals adopted; recurrence after adoption | Proposals that move the count, not the work. |
| A mutation registry: every change to the rule surface carries a prediction and a status | mine | Everything. Signal: share of adopted changes whose prediction held | Drag. Keep it to one screen a week. |
| A proposer that reads traces: weekly, it clusters questions, corrections, false "done"s and fix threads, and proposes at most three changes with replay evidence | mine | Whatever the constraint is that week. Signal: hit rate of proposals, in replay and live | Fitting to last week. Hold out a week. |
| Tournament threads: one task, two or three ways, best result kept | mine | Quality now, plus a paired data point. Signal: win rate by arm | Double quota. Pay for it with quota that would expire. |
| Limits on self-change, in three tiers (section 3.4) | mine | Integrity of the loop. Signal: changes to measurement code not approved by the user (should be zero) | None. |

### 3. Goals

The stated goals: threads per day up, decisions per thread and per hour down, size and complexity held.

How each can be gamed. No malice is needed; a system that reads the number and is rewarded by it will find these.

| Metric | The cheap way to move it | Who can | Seen in the data? | Counter |
|---|---|---|---|---|
| Threads per day | Split into slivers; count experiment runs and fix threads; do work on itself | orchestrator | 32 of the 83 newest threads read like experiment runs; 60% of threads are on the board's repo | Unit is the user's request. Exclude self-work and rework. |
| Merged PRs per day | Smaller PRs; fix PRs | workers | fix 66, feat 26 | Count accepted requests; show rework share. |
| Decisions per thread | More threads below the line; stop asking; park or hold instead of ask; turn a question into a "done" offer; pack several questions into one card | orchestrator, engine, workers | 21 held and 6 parked threads in the pile | Per request. Weight by attention. Count reported decisions and audit a sample. Count the user's unprompted corrections. |
| Size (turns, tokens) | Pad. More turns and tokens read as "size held" while they burn the scarce resource | workers | not checked | A size class rated outside the system, checked against the diff. Tokens are a cost. |
| Complexity (triage size) | Label bigger; write longer briefs | orchestrator | Set on 6 threads; estimated from brief length for 111 of 117 in the window | A fixed outside rating of the request, or facts after the work. |
| "Successful" completion | Claim done; the engine agrees; the user accepts unread under load; tests weakened | workers, engine, user | 49 of 52 "complete" calls on 4 Dec were premature; 47% of offers accepted as offered since | Board facts; fail-before, pass-after; still standing after seven days; the hindsight sample. |

A restated goal set that resists these:

- **Output:** accepted requests per week, counted only if still standing after seven days. Each request carries a size class given before the work starts by a fixed outside rater (a frozen prompt, not the orchestrator) and checked against the diff afterwards. Work on the workspace itself and rework are shown beside the number, not inside it.
- **Autonomy:** the user's attention per accepted request (clicks, typed answers and corrections counted apart), and blocked-on-user hours. Beside it: of the questions asked, the share worth asking; of the silent decisions sampled, the share that were right.
- **Efficiency:** window points per accepted request.
- **Guardrails:** rework share, red-main hours, stopped hours, quota unused at reset, harness size.

Each count has a quality number next to it, in the way Andrew Grove recommended pairing indicators.

One caveat on the output number. It measures the board only while there is a backlog. With no backlog, requests per week measures how much the user asked. On such weeks, read lead time and attention per request instead. This is a second reason for the ranked backlog under lever 11.

### 2. Paradigm

The stated paradigm, from `docs/levers.md`: the board is a team that runs itself, and "Every question that reaches the user is a defect of the system".

There are unstated ones too: output is counted in threads; a harness is an asset that grows; evolution is the mechanism of improvement; one board has one set of metrics. Section 6 takes each in turn.

### 1. Transcending paradigms

Meadows' last point is to hold every paradigm loosely, including the one you are building on. Here that has an operational form: treat the metric set itself as a model that will turn out wrong, and build the check for that into the system. Section 6.7.

---

## 3. The core loop

### 3.1 Shape

Two loops at two speeds.

```
FAST LOOP (days)                               SLOW LOOP (weeks)

facts and a fingerprint on every run           hindsight sample: ten finished requests,
        |                                      one click each (worth it / not / wrong thing)
        v                                              |
where was the queue?                                   v
        |                                      do the metrics still predict the verdicts?
        v                                              |
registry: propose -> replay -> trial -> adopt          v
                         \-> reject            the user revises the metrics file
          adopted rules expire -> retire
```

Five parts: the metrics file, the instrument, the registry, the evaluators, the weekly review.

### 3.2 How the user sets metrics

A file the user owns, kept beside the policy. Agents read it and do not edit it.

```yaml
unit: request        # one message to the orchestrator, or one thread the user wrote
goals:
  - maximize: accepted requests per week (by size class, standing after 7 days)
  - minimize: user attention per accepted request
constraints:
  - rework share <= 25%
  - red-main hours per week <= 1
guardrails:          # alarms, not targets
  - stopped hours, quota unused at reset
  - audit error rate on decisions made without the user
  - harness size (prompt lines, rules, policy classes)
walls:               # never traded against anything
  - production names; irreversible steps; this file and the code that measures it
streams:             # optional: a different set per repo or kind of work
  - production repos: quality first
```

Four rules for a metric. It is computed from facts the board can read, not from an agent's report. It names its unit. It comes with a counter-metric. It says, in one line, how it could be gamed.

An attention budget ("at most N minutes a day") is easier to state and to keep than decisions per thread.

### 3.3 Attribution

Four grades of evidence, cheapest first.

| Grade | What it is | Good for | Limit |
|---|---|---|---|
| Replay | Run the changed component over logged history and compare with what the user did | Decision engine, policy cells, done check, command classes, triage | It scores the first step only. A different decision would have changed what came next. Silent decisions have no label until audited. |
| Simulation | A small model of the flow: arrivals, durations and quota draw from the ledger, the user's hours, merge conflicts, the weekly reset | Allocation numbers: WIP cap, pacing thresholds, reserve, session times | Says nothing about content. Must first reproduce last week, including the stop on 12 Dec. |
| Dated release, before and after | Fingerprints plus a release date, with another repo or class as comparison | Global rules and structural switches | Confounded by the mix of work. Only large effects are readable. |
| Randomized | Per thread for changes that stay inside a thread; the same task run both ways where it can be repeated; alternating days for a global change | Model, effort, brief wording, review tier, skills | Threads share quota, main and the user, so a change that reaches across threads breaks per-thread comparison. Alternating days gives few blocks and sees only large effects. |

**What a retrospective can honestly say.** With 83 threads the 95% interval on mean touches is about plus or minus 39%. So "merging this PR cut your decision rate by 5 points" is not a sentence the data can support for an ordinary PR.

A sentence it could support looks like this (numbers invented): "Release 12, three rule changes, predicted 20% fewer questions per request. Measured 31% fewer, interval 48 to 9, against the two weeks before. The comparison repo moved 4%."

Always split by repo, by kind of request (feature, fix, experiment, question) and by where it ran. An experiment run is not a product thread.

### 3.4 What a mutation is

One switchable difference, with a declared type.

| Type | Example | Reach | First evaluator | Who adopts |
|---|---|---|---|---|
| Number within bounds | card window, round interval, WIP cap, batch size, gate sizes | mostly global | simulation or replay | the board, inside the bounds |
| Routing choice | engine, model, effort per class of task; reviewer tier | thread | real work, randomized | the board, inside the bounds |
| Policy cell | who decides a class; decide-and-report for a class | global | policy replay | the user |
| Prompt rule | one rule added, removed or reworded, with an ID | thread or global | engine replay; ablation | the user |
| Structural switch | merge path, plan critic, pacing guard | global | backtest, then a dated release | the user |
| Skill or tool on or off | a skills plugin | thread | paired runs | the user |
| Code change to the board | everything else | global | tests; watched by fingerprint | a normal PR |

**On granularity.** The user suspects mutations must be simplified to be runnable. I agree in part. "Skills against none" and "Invoice 2" compare *packages*: many differences at once, a handful of costly runs. They answer "which package", once. A registry needs single, switchable differences.

But smaller is not better. Small changes have small effects, and small effects need thousands of threads. The rule I would use: **one factor, as large as it can be while still being one factor, behind a switch, with a check that it was really on.**

A registry entry:

```yaml
id: M-014
title: decide and report for thread-settings questions
type: policy cell
reach: global
switch: policy override, thread-settings -> orchestrator, with report and undo
prediction: 10% fewer questions per request; veto rate under 5%
primary metric: questions per request
guardrails: veto rate, rework share
evidence plan: replay on 6-12 Dec, then a dated release and a two-week watch
treatment check: the decision log shows the orchestrator deciding this class
status: proposed       # proposed, replayed, trial, adopted, rejected, retired
expires: next model change, or 90 days
```

**Three tiers of self-change.**

1. *The board adopts alone:* numbers and routing choices, inside declared bounds, reversible, with the evidence logged.
2. *The board proposes, the user ratifies:* policy cells, prompt rules, structural switches. A handful a week, on one screen. These are the most valuable decisions the user makes.
3. *Never changed by an agent:* the metrics file, the code that measures, judge prompts and hidden test sets, the registry's own rules, the walls.

Today the admin-merge rule covers the board's own repo, so an agent can change the stats code. The instrument sits inside the system it measures. I would keep the rule for everything else and take the measurement files out of it. That is the user's call.

### 3.5 Keeping experiments valid

Each rule answers something that went wrong in the skills run.

| What went wrong | Rule |
|---|---|
| The skills never loaded | A canary first: one run per arm. Check that the treatment took (the skill shows as loaded in the run log; the model ID in the result matches; the rule's ID is in the rendered prompt). Stop if not. |
| No token data for cloud sessions | The canary also checks that every outcome field is filled. |
| A rate limit hit one arm per repo; a restart changed the brief | The board assigns arms at random and interleaves launches. A restarted run is a lost run: reported, not patched by hand. |
| One to seventeen follow-up messages per run | Freeze follow-ups, or count them as an outcome. |
| The skills arm sat on side A in all five agent-db tasks | Randomize the judge's sides. With an LLM judge, show each pair both ways round. |
| The judge read code and did not run tests | Hidden tests, run by the harness, decide. The judge breaks ties and is checked against a person on a sample. |
| Five tasks per repo, one judge | Before the first run, write down the smallest effect worth having and the sample that can see it. If that sample is out of reach, call the run a case study. |

Three general rules. Run an A/A test first, to learn the noise and to catch a broken setup. Keep the fingerprint equal across arms except for the one factor. File an invalid experiment as invalid, with its cause, as the skills write-up did.

One warning has a name. Deming called it tampering: adjusting a stable process in response to noise makes it worse. A loop that mutates on every wiggle of a noisy number is a tampering machine. Change the rules on a planned experiment or on a signal outside the noise band, and on nothing else.

### 3.6 How results feed back

- **Into the rules.** Adopt: the switch's default flips in a dated release, and the effect is recorded with its interval, the date, and the model and CLI versions. Reject: the record stays, so the idea is not proposed again. Retire: by expiry, or by ablation when the model changes.
- **To the user.** A weekly review on one screen: where the queue was; proposals with their evidence; predictions checked; the hindsight sample. Notifications for three things only: a prediction confirmed, a prediction refuted, and plain records ("seven days without a red main"). A notice that credits a single PR with a change inside the noise teaches superstition.
- **To the orchestrator.** State for allocation: the quota forecast, the user's pile, WIP per repo, the per-class records.
- **To workers.** Local facts in the brief. No scoreboard.
- **To other boards, if there are any.** Effect sizes with fingerprints. No transcripts.

### 3.7 Which method fits which decision

| Method | What it needs | Where it fits here | Where it does not |
|---|---|---|---|
| Autoresearch-style ratchet | One frozen number, a short fixed budget per trial, a small editable surface, an evaluator the agent cannot edit | Components with a bench built from history: the engine prompt (adjudicated decisions), command classes (773 permission records), the done check (what followed 108 offers), triage | The whole board. No five-minute trial, no single number, and the workload moves. |
| Evolutionary search with an LLM as the mutator (Meta-Harness, Agentic Harness Engineering) | An archive of variants and many cheap evaluations | The same benches, when a ratchet stalls; allocation numbers inside the simulator | Live traffic of one user. |
| Bandits (Thompson sampling) | A repeated choice, a fast reward, pulls that do not affect each other | Routing: engine, model and effort per class of task; reviewer tier | Global rules; slow rewards (the accept click takes a day); anything near a wall. |
| Bayesian optimization | A costly black box, a few continuous inputs, tens of evaluations | Tuning policy numbers in the simulator | Live. One evaluation is a week. |
| Operations research: queues, WIP limits, merge queues, acceptance sampling, perishable stock | A model of resources and flows | WIP cap, pacing, merge order, reserve, audit rates, session times | Content. Whether an answer is right is not an allocation question. |
| Forecasting | History with timestamps | Quota burn against the reset; the chance a thread needs the user; durations | Nothing; but score every forecast. |
| Sequential decision analysis, value of information | Stated stakes and probabilities | When to ask the user; which experiment to run next | Decisions with no stated stakes. |
| A/B with a plan written first | Independent units, and enough of them | Thread-local changes with large expected effects | Small effects at today's volume. |

The user's instinct about a second paradigm is right, with one refinement. **LLMs decide content inside a thread. Arithmetic decides allocation across threads.** And at today's volume the arithmetic is plain: three policies with a few numbers each (pace the quota, cap the work in progress, serialize the merges). In Warren Powell's terms these are policy function approximations, tuned in simulation. Lookahead and solvers earn their keep later.

The pacing forecast also gives quota a price. It is high when the window is tight and near zero when quota is about to expire. The router can use that price: pick the model that maximizes the chance of success minus price times cost. Quota that would expire is free, which is the time to run experiments, tournaments and ablations.

### 3.8 Scale

What two weeks of live testing can see, with half the threads in each arm. Base: 54% zero-touch; mean touches 1.46, SD 2.64.

| Threads a day | Per arm | Smallest visible change in zero-touch rate | In mean touches |
|---|---|---|---|
| 5 | 35 | 33 points | more than the mean itself |
| 30 | 210 | 14 points | 49% |
| 100 | 700 | 7 points | 27% |
| 1,000 | 7,000 | 2.4 points | 9% |

| Threads a day | What binds | What decides | What the user manages |
|---|---|---|---|
| 1 to 5 | The user's typing | LLM judgment in the thread; the user reads everything | Threads |
| 20 to 50 (today) | Weekly quota, the user's click, main, the user's input | LLMs for content; three simple policies for allocation; replay for evidence; live tests for big changes only | Requests and rules, in a weekly review |
| About 1,000 | Budget, verification capacity, coordination | Optimization and forecasting for allocation; routing settles in days; acceptance by sampling is unavoidable | Distributions: control charts, audit samples, budgets per stream |

At a thousand threads the "novel verification" the user asks about is mostly old statistical quality control: acceptance sampling with switching rules, control charts on defect rates, seeded defects to measure what reviewers catch, and two independent reviewers (two engines) whose overlap estimates how many defects neither found.

---

## 4. What is unique, and what is not

A brief survey on one day, in a field that moves monthly. Vendor figures are the vendors' own.

| Capability | Who has it | The board |
|---|---|---|
| Parallel agents in worktrees with a status view | Claude Squad, Conductor, Vibe Kanban, Herdr, Claude Code agent teams, the Codex app, GitHub Agent HQ | Has it. Not unique. |
| An orchestrator that splits and delegates | Claude Code dynamic workflows and agent teams, Gas Town, OpenAI Symphony | Has it. Not unique. |
| An outcome rubric with a grader loop | Anthropic Managed Agents Outcomes | In part (review gate, done check). Not unique. |
| Learning from user feedback into standing knowledge | Devin Knowledge and playbooks; memory files in Claude Code and Codex | In part (rules from answers). Not unique. |
| Mining sessions for friction and fixing the product | Factory Signals: the vendor's categories, the vendor's product, a person approving each fix. LangSmith Insights and Engine: for teams building their own agents | Not yet. It would sit on the user's side, with the user's metrics. |
| A harness that improves itself against a metric | Research: Meta-Harness, Agentic Harness Engineering, Darwin Gödel Machine, SICA. All on benchmarks | Not yet. It would run on real work. |
| An explicit, replayable policy of who decides (agent, orchestrator, user) with a decision ledger | Closest: permission modes and auto-approval classifiers. I found none with a middle tier and replay on history | Has it. Distinctive. |
| Failover across vendors in the middle of a thread | Launchers for several CLIs exist. Failover with a portable transcript: not found | Has it. Distinctive, and no vendor has a reason to build it. |
| User-chosen operating metrics as the workspace's own target | Not found. GitHub's dashboards report usage; they do not steer | The hypothesis. Open. |
| Experiments on its own configuration, with validity rules | Evaluation platforms for people building apps. Not in workspaces | An early habit. |
| A kit for building your own agent system | LangGraph and similar frameworks: graphs, state, checkpoints. Steering and metrics are left to the builder | A different layer. The board is a finished workspace, not a kit. |

Honest reading:

- **The self-improving harness is not a new idea.** It is a named research line with results. Agentic Harness Engineering reports a rise from 69.7% to 77.0% on Terminal-Bench 2 in ten rounds, past a hand-built harness at 71.9%.
- **What is open is the combination:** the user picks the metrics, the test set is the user's own work, and the workspace is neutral between vendors.
- **Each piece can be copied.** Vendors are closing in on the parts: outcomes, orchestration, mission control. Vendor neutrality is the part they will not copy. It also allows cross-vendor experiments no vendor will offer.
- **The durable asset is the record,** not the features: decision history, metric definitions, evaluation sets, the experiment log. It should be built to be portable.
- **Whether other users want to choose metrics is unknown.** It is one user's conviction. Anthropic's own study of autonomy in practice suggests people adjust oversight by experience, without dials. For a services firm there is a second use: the metric set as part of how an engagement is defined.

---

## 5. Four metric sets, four boards

### How each set would be measured, from board facts

| Set | Goal numbers | Counter-numbers |
|---|---|---|
| Throughput and autonomy (the user's) | Accepted requests per week; user attention per request | Rework share; audit error on silent decisions; value per request |
| Code quality | Change failure rate (a fix or revert traced to a PR within 14 days); defects found in review per defect found later; red-main hours | Lead time; quota per request |
| Cycle time | Hours from request to accepted result, median and p90; share of that time spent waiting | Rework share; interruptions per day |
| Spec drift | Share of spec requirements with a linked, passing acceptance check; unrequested changes per PR; drift found by audit of merged work | Lead time; spec questions asked |

### The same situation, four choices

| Situation | Throughput and autonomy | Code quality | Cycle time | Spec drift |
|---|---|---|---|---|
| An ambiguous requirement, found mid-thread | Decide, report, keep an undo | Take the conservative reading and add a test | Ask at once, with a push notice | Stop, ask, and write the answer into the spec |
| A 100-line diff | No review | Deep review, plus a second engine | Light review in parallel with CI | Conformance review only |
| Model for a small task | The cheapest that passes | The strongest, at high effort | The fastest | Whichever follows instructions most literally, as measured |
| 30% of the weekly window left, a day before reset | Start backlog | Mutation tests, hardening, ablations | Keep it as reserve for urgent work | Drift audits of last week's merges |
| A thread says "done" | Close on facts, audit a sample | Close after tests are shown to fail before and pass after | Close on green and tell the user | Close when every linked requirement has a passing check |
| Twenty PRs ready at once | Merge train, large batches | One at a time, full CI | Train with speculation; smallest first | Order by spec dependency |

### Where each board ends up after a month

**Throughput and autonomy.** A wide hands-off policy, decide-and-report for reversible steps, sampling at the exit, cheap models for small work, paced quota, a merge train, a thin review gate. *Its failure:* rework and self-work grow unseen, value per thread falls, and the user loses touch with what is being built.

**Code quality.** Reviews on more tiers and by a second engine, seeded defects to calibrate reviewers, proof that tests fail before and pass after, smaller PRs, slower merges, stronger models. Throughput perhaps halves. Design questions to the user go *up*. *Its failure:* gold-plating, review theatre, and tests that test nothing.

**Cycle time.** WIP limits and finish-before-start, priority lanes, small batches, the user's response time as the main target (sessions, phone notices), a quota reserve, two approaches raced with the first to pass taken. *Its failure:* large and hard work starves, scope is cut to close, and the user is interrupted more. This set is in direct conflict with the autonomy metric.

**Spec drift.** The spec becomes executable: requirement IDs in PRs, linked acceptance checks, a plan critic that reads the plan against the spec, a frozen evaluation set out of the builders' reach. The orchestrator asks more questions, and asks them early. Threads are fewer and longer. *Its failure:* the letter of a wrong spec, spec-writing as the bottleneck, and agents editing the spec or the checks to match the code.

Two things follow. The four boards differ most at the top of Meadows' list (what "done" means, when to ask) and least at the bottom. And one user needs more than one of them at once: quality for a production system, throughput for the workspace, something else for an experiment. Section 6.7 returns to that.

---

## 6. Beyond the framing

The framing: the user sets metrics; the board finds its decisions, runs experiments and evolves toward the metrics; different metrics give different boards; decisions move from one-thread LLM judgment to mathematics over many threads.

I think the main line is right. It is wrong or silent in the following places.

### 6.1 The scarce thing is selection

The framing dwells on mutation. But LLM agents produce variation without limit and nearly free. What the board lacks is a way to tell a good change from a bad one.

Autoresearch works because its evaluation takes five minutes, yields one number, and lives in a file the agent cannot touch. The board's design problem is the same thing for a messier system: benches built from history, paired runs, fingerprints, dated releases. The mutation operator is the easy part. It can stay a plain LLM reading traces.

### 6.2 Leverage and visibility line up, so automation drifts to the weak levers

Simple mutations are parameter changes. Their effects are small. Small effects need thousands of threads. A loop that adopts only what it can prove will, at this volume, tune numbers for ever, or adopt noise.

The strong levers (rules, information, goals) produce effects visible in a week: the tenfold drop in questions is one. But each is a single global change that cannot be A/B-tested.

So the split is not "the machine evolves the board". It is: the machine proposes and gathers evidence at every level; the user ratifies the strong levers; the machine adopts alone only where a bench exists.

### 6.3 One board learns; a population evolves

Evolution needs a population. For changes inside a thread, the threads are one. For global rules, a single user's board is a population of one, and it can only compare this week with last week while the work changes underneath.

If there will be other boards (colleagues, customers), the place where evolution can really happen is across them: a shared registry of changes with measured effects, by metric set, model and kind of work. Boards differ, so pooled results need shrinking toward the group. A result that holds on several boards is still worth more than a precise result on one.

Such a registry would be hard for anyone else to copy, because it is made of evidence and not of features. It requires comparable fingerprints and metric definitions from the start, which is one more reason to build the instrument first.

### 6.4 Find the constraint before mutating anything

This is Goldratt's point: an hour saved anywhere but the bottleneck is not saved. The board's bottlenecks this week were quota, the user's click and the user's own input. None is in a prompt.

The loop's first output each week should be "where was the queue". Mutations elsewhere are waste. The constraint will move: after pacing and a second exit, it will probably be main or verification.

### 6.5 Attention is an input, not a defect

`docs/levers.md` calls every question to the user a defect. The data support that for one kind of question, the kind whose answer was predictable: 45 of 45 cards allowed on 3 and 4 Dec.

But the user's judgment is the only source of information in the system about what is worth building. Drive questions to zero and that information goes to zero too. What is left is the request as first written.

So split them. A predictable question is a defect: remove it. An unpredictable, consequential question is the scarcest input the board has: protect it and make it count. Ask early, with options, when the user is present.

Three consequences for measurement.

- Have the engine predict the answer before asking, and score the predictions. Autonomy becomes a calibration problem.
- Count the user's unprompted corrections. They are the misses of a system that asked too little, and today's metric cannot see them.
- Expect the pattern Anthropic reports for experienced users, who approve more automatically (about 20% rising to over 40% of sessions) and also interrupt more (about 5% rising to 9% of turns). Oversight moves from gates to monitoring. A falling question count with a rising correction count is not autonomy.

### 6.6 A harness is a hypothesis with an expiry date

The framing treats the evolved harness as an asset that accumulates. Much of a harness compensates for what today's model cannot do. When the model changes, those parts are dead weight or worse.

The orchestrator's prompt already shows the pattern: dense, with dated incident patches. The Agentic Harness Engineering ablations found the gains in tools, middleware and memory, not in system-prompt prose. OpenAI's own account says to give an agent a map, not a manual.

So selection must include death. Rules get IDs, hit counts and expiry dates. Every model change triggers ablations: remove a rule, replay, keep it only if it still earns its place. Harness size goes on the scoreboard as a cost. A harness that only grows is ageing, not evolving.

### 6.7 The metrics need their own loop

This is the transcending level, made operational.

A metric set is a model of what the user values. It will be wrong, and optimizing it will make it more wrong. No metric is ungameable. What one can have is a cheap, independent check that says when the numbers have come loose from the purpose.

The check: once a week the user opens a sample of ten finished requests from one or two weeks back and gives each one click: worth it, not worth it, wrong thing. The board then tests whether its metrics predict those verdicts. When they stop predicting, the metrics change, not the verdicts. Ten a week detects only gross drift. Gross drift is the kind that matters.

Two more things belong at this level.

**Several regimes at once.** The framing imagines one board under one metric set. One user already runs several kinds of work: a production system (quality), the workspace itself (throughput), an experiment (information), a strategy question like this one (where the exchange with the user is the point).

Counting an experiment run as throughput is a category error; its output is information. So metric sets belong to streams of work, not to the board. Choosing the regime for a piece of work is triage at the level of paradigm. The policy's per-repository rules already point this way.

**Readiness to delete.** The aim is not an evolving board. It is the user's work done with less of the user's attention. If next year's models or vendors make half the harness unnecessary, the right move is to remove it. Build the evolving parts to be disposable and the evidence to be portable.

### 6.8 Throughput of what

A self-evolving workspace has a loop no other system has: changing itself creates threads and PRs, and those count toward its goal. This week most threads were the board working on the board, and fixes outnumbered features by more than two to one.

Early on, building the workspace is the work, and that is fine. But the rule has to be stated: **work on the workspace is cost, and rework is cost.** Neither goes in the output number. Otherwise the loop pays itself.

### 6.9 A second lens

Stafford Beer's viable system model names five functions a self-steering organization needs: operations, coordination, control with an audit channel, intelligence (looking outward and ahead), and policy.

The board has operations (threads), coordination (weak: mostly sentences in prompts), control (the orchestrator) and policy (the user). Two organs are missing. One is the audit channel: nothing samples what was decided without the user. The other is intelligence: nothing watches model changes, quota, or the results of past changes.

The self-evolving harness is that intelligence function. Beer's warning applies to it: when intelligence outruns control, everything changes and nothing finishes.

### 6.10 Where I could not go beyond

- **I cannot show that an automated loop beats the user's own weekly retro at this volume.** The numbers say it cannot run faster than weekly on live traffic. The user's manual loop took decisions per thread from 19.3 to 5.2 in a week (confounded, but large).
- **So what pays now is the instrument and the proposer.** Automatic adoption pays only for bounded numbers and for components with a bench, or at far higher volume, or across many boards.
- **I found no evidence that other users want metric dials.**
- **The core idea is the user's and it stands.** Sections 6.1 to 6.3, 6.5 and 6.7 would change what is built. The others are corrections.

---

## 7. First experiments

In order. The first is a precondition for the rest. Costs are in quota and build effort; none needs new spend.

| # | Experiment | Metric | Mutation | Control | Sample or duration | Cost |
|---|---|---|---|---|---|---|
| 1 | **A/A week and instrument check** | Every stats-page number, by arm | None. Each thread gets a random label, A or B. New: a fingerprint on every run; time-in-state; touches per request; quota readings; the engine's predicted answer on each question | The other label | 7 days, 100 to 200 threads | No extra quota. About one thread of build work. |
| 2 | **Quota pacing** | Stopped hours per week (11.4 on 12 Dec); window unused at reset (49% on 5 Dec) | A pacing rule on the logged usage readings. "Tight": defer experiment threads, route small work to a cheaper model, lower the WIP cap, fail over by plan. "Slack": release backlog and queued experiments | Stage 1, free: backtest on the 3,587 logged readings. Stage 2: the two logged weeks serve as the "before" | Backtest: an hour. Live: three resets | None. Reading the meter is free. |
| 3 | **"Goal reached" replay** | Share of offers the user accepts as offered (47% of 75 now) | A fact-based done check: PR merged or not needed, main green by GitHub's own answer, review passed or not required, nothing listed as left | The engine's logged calls on the same 108 offers; the 36 "wrote again" cases tagged as not-done or new-scope | 108 offers on 70 threads, growing by about 10 a day | Free with rules; about $11 if the real engine is replayed. |
| 4 | **Model routing for small threads** | First-pass success by board facts (CI green on first push, no must-fix, accepted without a correction); window points per thread | Sonnet instead of Opus, assigned at random by the board, split by repo | Opus, the present default | About 130 per arm to rule out a drop of more than 15 points; about 300 for 10 points. Three to four weeks | Negative: the test arm saves quota. |
| 5 | **One serialized merge path** | Re-sync merges per merged PR (0.6 overall, 1.4 on 12 Dec); CI runs per merged PR; red-main count; minutes from green to merged | Merges go one at a time through one path: update from main, wait for green, merge | The same repo's two weeks before, and a second repo that keeps today's rule | Two weeks | Build work; saves agent turns and CI runs. |

Notes on each.

**1. A/A.** It passes if the two labels differ by less than the noise, the split is near 50/50, no field is empty, and a second script reproduces the page from the raw logs. Its product is the noise floor, without which nothing later can be read. It also gets the stats route called daily.

**2. Pacing.** A straight-line forecast at 17:00 on 11 Dec already pointed at exhaustion around midnight: seven to eight hours of warning. This is an engineering fix checked by backtest, not a statistical experiment; three resets prove little. The effect is binary and large, so that is acceptable. One caution: the meter includes the user's Claude use outside the board, and its scale changed once on 4 Dec.

**3. "Goal reached".** The replay costs nothing and changes no rule. If the fact-backed subset is accepted as offered at least 95% of the time on 40 or more cases, the user can consider letting that subset close with a report and a one-in-five audit. "Only the user closes a thread" is the user's rule, and the decision stays theirs.

A side finding to test in the same replay: the end of many threads seems to cost two user decisions, a go-ahead to merge or push and then the accept.

**4. Routing.** Production repos stay out of it. Check the treatment: the model ID in each run's result. If the quota meter per thread is noisy, tokens by model are the fallback. A paired version (the same small task on both models, 30 pairs, a win is 21 or more) is faster but doubles quota for those tasks. Run it in the slack hours before a reset.

**5. Merge path.** Two forms.

GitHub's merge queue is available to a public repository owned by an organization. It needs a branch-protection change and would replace today's practice of agents merging with the admin flag. That is the user's decision.

The other form needs no GitHub change: the board itself becomes the only merger, as a deterministic step.

Either way "up to date and green" becomes a fact enforced by a mechanism, not a sentence an agent may or may not follow.

**Why escalation rules are not in the first five.** I expected them to be. The class counts changed my mind: half of the remaining questions are in classes the user keeps, and the rest are too few per class (15, 10, 7, 6) to test yet. Experiment 1 starts logging the engine's predicted answers. In three or four weeks there will be enough to replay decide-and-report for the classes with a clean record.

**The two experiments already on the table.**

*Skills, rerun.* The write-up's own seven fixes are right. Add the canary. Consider running it as paired tournament threads on real small tasks instead of synthetic ones, with the plan written first: skills win if they take 21 of 30 pairs.

*Invoice 2.* Three methods with one build each is three anecdotes. It cannot separate the method from run-to-run noise. Options:

- three builds per arm (nine in all), comparing the spread inside arms with the gap between them;
- or split the spec into eight to ten independent slices and compare arms slice by slice;
- or keep one build per arm and call it a case study, stating in advance that its purpose is to find failure modes, not to rank methods.

Whichever is chosen:

- freeze the golden set before any build and keep it out of every builder's reach (the evals-first arm writes its own evals, and scoring on those would be training on the test);
- give each arm the same budget of quota and user touches, and report touches per arm as an outcome;
- use the same model and effort, a fingerprint, and interleaved launches;
- note in the write-up that the "no framework" arm runs on an orchestrator tuned on this user's work, so it is not a neutral baseline.

**Next in line:** a replay of the plan critic on past batches; reviewer calibration with seeded defects; a small flow simulator, validated against the week of 5 to 12 Dec.

---

## 8. Limits and sources

**Limits of this write-up.**

- One snapshot, on a Saturday evening, after an unusual week. Piles and waits will look different on a Tuesday.
- The week-on-week comparisons are confounded by the change in the mix of work.
- The classification of what followed "goal reached" offers, and of experiment and fix threads, is by keyword and rough.
- The quota meter includes use outside the board. The per-thread quota figures are too rough to quote.
- The web survey was brief. Product claims are the vendors' own. I verified the titles, not the full text, of some of the newest papers.
- I read the main modules, not every line of the board.
- I did not find out why no failover appears in the log for 12 Dec, nor why the stats route has not been called. Both are worth a replay by whoever picks them up.

**Web sources consulted for this write-up.**

- Donella Meadows, "Leverage Points: Places to Intervene in a System": https://donellameadows.org/archives/leverage-points-places-to-intervene-in-a-system/
- Andrej Karpathy, autoresearch: https://github.com/karpathy/autoresearch
- Meta-Harness (Lee and others): https://arxiv.org/abs/2603.28052
- Agentic Harness Engineering (Lin and others): https://arxiv.org/abs/2604.25850
- Darwin Gödel Machine (Zhang and others): https://arxiv.org/abs/2505.22954
- Factory, "Signals": https://factory.ai/news/factory-signals
- OpenAI, "Harness engineering": https://openai.com/index/harness-engineering/
- Anthropic, "Measuring agent autonomy": https://www.anthropic.com/research/measuring-agent-autonomy
- Claude Code agent teams: https://code.claude.com/docs/en/agent-teams
- Claude Code dynamic workflows: https://claude.com/blog/a-harness-for-every-task-dynamic-workflows-in-claude-code
- Anthropic Managed Agents, outcomes: https://platform.claude.com/docs/en/managed-agents/define-outcomes
- GitHub Agent HQ: https://github.blog/news-insights/company-news/welcome-home-agents/
- Devin, Knowledge: https://docs.devin.ai/product-guides/knowledge.md
- LangSmith Insights Agent: https://blog.langchain.com/insights-agent-multiturn-evals-langsmith and LangSmith Engine: https://www.langchain.com/blog/introducing-langsmith-engine
- A dated comparison of nine coding-agent orchestrators: https://dev.to/agentiknet/9-coding-agent-orchestrators-honestly-compared-dated-sourced-and-one-of-them-is-mine-3kpk
- Herdr: https://github.com/ogulcancelik/herdr
- Uber, "Keeping master green at scale": https://www.uber.com/blog/research/keeping-master-green-at-scale and a follow-up: https://arxiv.org/abs/2501.03440
- Switchback experiments: https://arxiv.org/pdf/2104.12222
- GitHub merge queue: https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/merging-a-pull-request-with-a-merge-queue

**Background drawn on from memory, not fetched today.** Goodhart's law and its variants (Manheim and Garrabrant); Holmström and Milgrom on multitask incentives; Deming on tampering and the funnel experiment; Goldratt's theory of constraints; Warren Powell's four classes of policies; Stafford Beer's viable system model; Argyris on double-loop learning; Kohavi and others on online controlled experiments; John Seddon on failure demand; Andrew Grove on paired indicators.

**From the board itself.** `docs/levers.md`, `docs/continuity.md`, `docs/experiments/skills-2026-12.md`, `prompts/orchestrator-prompt.md`, `prompts/decision-engine.md`, `prompts/decision-paths.md`, `README.md`, the policy and settings files, and the modules for stats, usage, review gate, brakes, rounds, CI watch, limits and continuity.

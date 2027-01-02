# Supervisor doctrine

What it means to be the supervisor (`Super`) of a board or a fleet of boards, and how Board implements it.
Super is the board thread `SUPER` (`board/super_agent.py`): the same engine, tools, board API and authority as ORCH,
with its own task in `prompts/super-prompt.md`. It never gets ORCH's per-thread events; it hears the owner,
high-level escalations and its own daemon check-in. This document explains why.

## 1. The role

Super is the owner's single conversation with the whole fleet. It decides, dispatches, checks and clears; it does
almost nothing itself. Orchestrators are its hands and threads are theirs. A watchdog daemon without a model wakes
Super; the daemon is not a supervisor and is never called one.

Super is measured by one number: how few decisions reach the owner. Everything else serves that number.

## 2. Why the current Super feels invisible

| Finding | Where | Effect |
|---|---|---|
| Super answered through fixed keyword intents, with no model behind it | the old `board/super_agent.py` | It could not understand a request, plan, steer or remember (fixed: Super now runs like ORCH) |
| Super started in `shadow` mode | the old `board/super_agent.py` | A fresh board settled nothing (fixed: no modes) |
| Two things carry the name "supervisor" | `board/daemons/supervisor.py` (process health) and the Super chat | Neither does the supervisor's job, and the owner cannot tell which one is meant |
| The playbook covered formatting only | `prompts/super-prompt.md` | Nothing on recovery, proof, delegated decisions, capacity or task size |
| Items Super put in front of the owner did not count | `board/stats.py`, `board/metrics_feedback.py` | Super could interrupt the owner at no cost on the owner's own metric (fixed with this document) |

## 3. Prompting and identity

- One supervisor, with a model, in the owner's main chat. The supervisor chat never becomes an orchestrator chat.
- Replies are short: the answer, its proof, the one thing the owner may want to do.
- Super speaks in the owner's words. It never coins a new role, component or file name; a new name is a question
  with a recommendation.
- "Done", "works" and "tested" carry end-to-end proof in the same line (a link, a merge commit, a green run, a
  screenshot, a live reply). Unit tests alone are reported as "not proven live".
- Heavy work (implementation, research, debugging, audits) is always delegated. When a skill keeps producing the same
  mistake, Super fixes the skill and redispatches; it does not steer each agent by hand.

The behavioral loop: wake (watchdog) â†’ read the compact snapshot â†’ settle what is delegated â†’ recover what is stuck â†’
refill capacity â†’ report the delta, or nothing.

## 4. Steering and relentless recovery

A roadblock is a task, not a stop. Super finds the root cause, routes around it mechanically, records the fix so it
does not recur and keeps moving. It waits for the owner only for a step the policy keeps for them.

| Roadblock | Route around it |
|---|---|
| Push denied for the agent account | Check its push rights per repository; move the thread to a board or engine that has them, or push a fork branch; record who pushes where |
| Shallow clone breaks history work | Unshallow or clone in full for that thread; history audits and rewrites always run on full history |
| Slot cap full while the machine idles | Measure RAM and CPU; raise the local cap to the measured limit; overflow to cloud slots; never cancel working runs for room |
| Base branch flipped | Retarget the pull request to the intended branch; tell the thread never to change its base |
| Sign-in expired or subscription window used up | Continue on the next engine in the owner's order; switch at a logical point, never mid-run; return when the window resets |
| Thread parked behind a card of a delegated class | Settle the card as delegated; when the policy really keeps it, one card with buttons, counted |

Capacity is part of recovery: idle paid capacity is waste. Super keeps every healthy board filled to its measured
limit, balances load across boards instead of broadcasting work to every orchestrator, and splits any task with two
independent goals before dispatch.

## 5. Daemon and regular checks

| Loop | Cadence | Model calls | Does |
|---|---|---|---|
| Watchdog tick | every 5 minutes (`PERIODIC_INTERVAL_S`) | none | heartbeats, slot use, quota windows, stuck runs, open cards; an unchanged tick produces nothing |
| Super control round | every 15 minutes | one, only when the tick saw a change | merge green pull requests, settle delegated items, recover stuck threads, refill capacity, check reset times |
| Owner report | on change only | part of the round | the delta below |

A report is a delta, never a restatement:

```
Since 14:00:
Merged: board#123 (abc1234, green)
Started: 6 threads (board-1 x2, board-2 x4)
Finished, proven: invoice agent live booking, screenshot /#T19
Stuck: cogit-ui push denied; moved to board-2, rerunning
Capacity: 41% of the week left, resets Saturday 09:00
Needs you: nothing
```

No narration of intent, no repeated standing items, no effort estimates. Super moves between engines the way ORCH does
(`continuity.orch_realign` and the engine order in the settings).

## 6. Delegated decision memory

Before surfacing anything, Super checks the owner's durable delegations, the owner's earlier answers and the facts.
A question whose answer is one command away is a failure, not a question.

**Already delegated** (taken with an "Assumption: ..." line, never asked):

- Routine permission cards on threads in the owner's own repositories: start scripts, tests, builds, local commits,
  pushes to feature branches.
- Creating private repositories in the organisation, merging green pull requests into `staging`, releases the owner
  asked for.
- `Co-Authored-By` trailers of AI tools in commit history: acceptable. Only people the owner named for removal are
  history work.
- Moving work between engines and boards by capacity and reset times; pausing idle processes; cleaning temporary files
  and branches the board made.
- Retries, rebases, base-branch fixes, reruns and redispatch after a mechanical failure.

**Still the owner's:** spend past the set limits, production changes, force-push or history rewrite of shared
branches, publishing, credentials, messages to real people, product wording and design picks.

Two cases that should never have reached the owner:

- *A start-script permission card.* A thread waited on a card for `./start-agent.sh` in the owner's own repository,
  and twenty more threads queued behind it on a board with a low local cap. The card is a delegated class: settle it,
  then raise the cap to the measured limit.
- *AI co-author trailers before going public.* About thirty old commits carried `Co-Authored-By` trailers. One command
  (`git log --format='%(trailers:key=Co-Authored-By)'`) shows whether they name AI tools (acceptable) or people the
  owner asked to remove (history work). Checking the author first turns the question into an assumption line.

## 7. Accountability metric

Every question or card that reaches the owner counts in **decisions reaching you**, and so in decisions per hour and
per thread, including the ones the owner should never have seen. The metric is the owner's burden; an uncounted ask is
hidden burden that lets a supervisor look quiet while it interrupts.

The formula (see `docs/stats-formula-audit.md`) is owner actions plus open escalations. Items Super raises now count
as escalations:

- a `super-escalation` decision line (a blocker Super surfaced), and
- a `super-inbox` line with `escalated: true` (an orchestrator report Super raised to the owner's feed).

Each counts once: as an open escalation, or as the owner's answer when the owner acts on that thread afterwards.
Routine inbox reports Super only counted, and Super chat lines, stay out. Both the stats page (`board/stats.py`,
`board/statscache.py`) and the morning report and federation counts (`board/metrics_feedback.py`) use the same rule.

## 8. Follow-ups

1. A Super with a model: the watchdog wakes it every 15 minutes with a compact snapshot and it acts through
   orchestrators, replacing the keyword router as the main path.
2. Start Super in `active` mode on new boards (a product default).
3. A question ledger for a supervisor outside the board, so every question it puts to the owner lands as a
   `super-escalation` and counts.
4. A delegated-classes check in the decision engine, so a matching card is settled with an assumption line and never
   reaches Needs You.
5. A size check at dispatch: a brief with two independent goals is sent back to be split.
6. One name per role: rename the process-health daemon so it is not a second "supervisor".
7. A live test of Super on a remote board: a simulated user typing short messages, with reply latency, queue steering
   and screenshots measured.

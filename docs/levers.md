# Stats and the levers that move them

The board's stats page measures one goal and its limits. This file keeps the levers that could move those numbers,
ordered by Donella Meadows' leverage points (*Thinking in Systems*, "Leverage Points: Places to Intervene in a
System"): the lower in the list, the weaker the lever. Nothing here is decided; it is the list to pick from.

## What is measured

| Metric | Direction | Role |
|---|---|---|
| Threads per day (7-day moving average) | up | output: the goal |
| Decisions that reach the user, per thread and per hour | down | autonomy: the second goal |
| Thread size (turns, tokens) and complexity (the orchestrator's triage size) | hold | constraints: threads must not shrink into slivers to raise the count |
| Pull requests, reviews (and how many found must-fix items) | watch | quality signals |

## Levers, strongest first

1. **Paradigm**: the board as a team that runs itself, with the user as the one who sets goals and limits, not a
   console the user operates thread by thread. Every question that reaches the user is a defect of the system, not
   a normal step.
2. **Goals of the system**: make "threads per day at steady complexity" and "user decisions per thread" the board's
   own stated goals, shown on the stats page, read by the orchestrator, and used by it when it plans.
3. **Self-organization**: the orchestrator may change the system's own structure:
   - add roles;
   - split work;
   - open follow-up and reconciliation threads;
   - propose rule changes when a kind of question keeps coming back.
4. **Rules**:
   - **Permissions:** permission settings redone around roles. Five to ten roles the orchestrator assigns, each with
     a fixed set of rights, instead of per-thread grants.
   - **Controls:** deterministic controls (command guards, repository rules) for what must never happen, and
     stochastic ones (decision engine, reviews) for judgment calls.
   - **Accounts:** separate accounts for the orchestrator and for agents, so rights are granular and the two are
     clearly apart.
   - **Plans:** a plan the user gave covers its steps. No step of it is asked again.
5. **Information flows**: who learns what, and when.
   - The stats page itself.
   - Review findings reach the thread that fixes them.
   - Batch threads compare their work and report to the orchestrator.
   - A thread waiting on another is woken when that happens.
   - A 15-minute orchestrator round over every thread that needs attention.
6. **Reinforcing loops**:
   - **Delegation:** larger chunks of work, split into more threads, raise the thread count.
   - **Learning from answers:** every question the user answers becomes a rule, so it isn't asked again.
7. **Balancing loops**:
   - complexity and size as constraints on the thread count;
   - reviews scaled by complexity;
   - a critic of the orchestrator's first plan before dispatch.
8. **Delays**:
   - wake parked threads at once when their condition holds;
   - the cloud keeps running while the laptop sleeps;
   - shorter decision and review turnaround.
9. **Stock-and-flow structure**:
   - a flow of work from plan to threads to PRs to merge;
   - topic grouping, so a batch has a visible end.
10. **Buffers**:
    - queued work so threads never sit idle;
    - deferred threads (start_when) that start themselves.
11. **Parameters**:
    - **Model per role:** a larger model with more effort for planning and orchestration (a Fable-class model, or
      another provider's planning model) and cheaper ones for execution and simple reviews.
    - **Decision engine:** decision models other than the default.
    - **Thresholds:** stall times, retry counts, review gates.

Parameters are the weakest lever: tune them last, after the rules, the information flows and the goals.

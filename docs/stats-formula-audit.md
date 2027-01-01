# Stats and scorecard formula audit

Scope: `board/stats.py`, `board/scorecard.py`, `board/tokenstats.py`, `board/metrics_feedback.py`,
`board/morning_report.py`, plus the parts of `board/measurements.py` and `board/usage.py` they call. The ledger
differencing in `resolve_own_runs` lives in the `agent_engines` package and was read, not changed.
This is a read of the code with deterministic regression tests for every fix; it is not a proof that nothing else is
wrong. Rows marked "reviewed" had no defect found; rows marked "note" are limits left as they are.

Window rule everywhere: events and runs belong to `[lo, hi)` (`lo <= t < hi`). Checked in every formula below.

## Bugs found and fixed

| # | Where | Bug | Fix | Regression test |
|---|---|---|---|---|
| 1 | `stats.gather` / `stats.window` / `scorecard.window` | "Decisions reaching you" summed every completion (`done`), engine park/pause, failed run, auto card and orchestrator message. Hundreds with zero owner actions. | The KPI is `ownerActions + openEscalations`. Completions, parks/pauses, failed runs, orchestrator handling and auto-settled cards are `automatedEvents` (with `automatedBy`), never added. An `ask-user` the owner answered afterwards is not counted twice. | `test_stats.py::DecisionsReachingTheOwner`, `test_scorecard.py::test_decisions_reaching_you_excludes_automated_completions_and_parks` |
| 2 | `metrics_feedback._owner_facing` / `span_counts` / `_per_thread` | The morning report and the fleet KPI copied the old rule (complete + park + pause + ask + every card). | New `_owner_burden`: owner actions (log lines from the owner, cards they decided) + open asks and cards. Completions/parks/pauses counted as `automated_events`. New counts `owner_actions`, `open_escalations`, `automated_events` federate by summing. | `test_metrics_feedback.py::OwnerBurden` and updated release/federation fixtures |
| 3 | `stats.window` | `decisionsPerThread` divided all decisions (orchestrator and stale threads too) by work threads, while the scorecard divides work-thread decisions. Two numbers for one name. | Work-thread decisions over work threads, as the scorecard. | `test_stats.py::FormulaAudit::test_decisions_per_thread_...` |
| 4 | `scorecard._power_of_swarm`, `stats.window` | A thread whose PR merged in another window (before or after its completion) scored twice: once for the merge, once as a "completed without a PR". | A thread with a canonical merge at any time is never a no-PR completion. | `test_scorecard.py::test_a_thread_is_scored_once...`, `test_stats.py::FormulaAudit::test_a_merged_thread...` |
| 5 | `scorecard._power_of_swarm` | Sizes read as `tuple` only; once the facts went through JSON (lists) every thread silently weighed 1. | Accept tuple or list. | `test_scorecard.py::test_sizes_that_went_through_json...` |
| 6 | `scorecard._card_wait` | A card that waited and also had an end stamp was counted in the waits and as pending; `missing` could go negative. | A card is counted once: waited, pending, or missing. | `test_scorecard.py::test_card_wait_counts_each_card_once...` |
| 7 | `tokenstats._add` | A negative share (baseline moved between cumulative logs) or negative `usd` subtracted from totals. | Negative shares count as nothing. | `test_scorecard.py::test_token_shares_below_zero...` |

## Formulas checked

| Metric | Formula as now implemented | Result |
|---|---|---|
| Decisions reaching you (`decisions`, `decisionsPerDay`, `decisionsPerThread`) | (owner clicks + typed answers on work threads + decided permission cards) + (unanswered `ask-user` + unanswered cards); per thread over active work threads, per day over window days | fixed (1-3) |
| `escalationsToOwner` / `openEscalations` | surfaced asks and cards / those still unanswered | new, exposed |
| `automatedEvents` | done, engine park/pause, failed run, orchestrator, auto card | new, labelled automated |
| deciderSplit | shares of engine / orchestrator / supervisor / owner decisions in the log; owner = observed owner actions. This is a "who decides" split, not the owner-burden count, so engine decisions legitimately appear in it | reviewed |
| Power of the Swarm | size-weighted merged PRs + size-weighted completed work threads with no PR, per day; heuristic PRs only when no canonical merge exists in the window | fixed (4, 5); note: each merged PR of a thread scores the thread's size (documented as per-PR weight) |
| threadsPerDay | distinct work threads with a run in the window / days | reviewed |
| turnsPerThread | work runs / work threads | reviewed |
| tokensPerThread | own tokens (new + cache write + output, cache reads excluded) over threads that have figures | reviewed |
| Total tokens / spend (`tokenstats.window`) | per-run own share by end time in `[lo, hi)`; suspect and figure-less runs are counted apart and make the total spend unknown, never guessed | fixed (7); cache reads kept separate from writes |
| Cost per clean merged PR | known USD of the mature, hotfix-covered clean cohort over its clean merges; `None` while immature or unpriced (`measurements.delivery`) | reviewed; note: its cohort keys on `(repo, pr)` case-sensitively while the swarm lower-cases the repo |
| First-pass green | PRs whose first observed check set passed over PRs observed (`measurements.audit`) | reviewed, not changed |
| Review must-fix catch rate | reviews with `must_count > 0` over reviews with a result; failed reviews excluded, one result per review/head (`review_results`) | reviewed |
| reworkShare | rework threads that are active work threads / active work threads | reviewed |
| review turnaround / execution | only when start <= end; missing counted | reviewed |
| cardWaitMinutes | `end - at` in minutes for cards with a valid end; negative spans dropped | fixed (6) |
| refusalsPerStart | refused entries / run starts in the window | reviewed |
| agentHours | `max(0, min(end or start, hi) - start)` per run started in the window | reviewed; note: an unclosed run counts 0 hours |
| Morning report KPIs | sums of counts across boards, then ratios (never averages of ratios) | fixed (2); ratios reviewed |
| SQL `WHERE` | the only queries in these modules are keyed selects in `metrics_feedback` (permissions joined to threads, threads by id list) with no time or scope condition of their own; windowing happens on the rows afterwards | reviewed |
| Filters (`engine`, `model`, `repo`, ...) | a thread counts when one of its runs in the window matches; its decisions, PRs and reviews follow | reviewed |

## Not changed, and why

- `agent_engines.usage.resolve_own_runs` (external package): differencing resets the baseline when tokens drop 5%; negative values are now clamped at the consumer.
- `measurements.py` cost and first-pass cohorts were read for the questions above but not restructured.

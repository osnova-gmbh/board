# Board tabs and handoff recovery

The tabs partition all threads except ORCH, which remains pinned in every tab and is excluded from counts. The HTTP page payload exposes the same classification as `thread.tab`; the browser recalculates it as time passes.

- Working: a run, decision, summary, intake/steering activity, or a runnable queued message. A stored `status: working` alone is insufficient.
- Waiting: an idle start condition, waitFor, handoff, parked thread, active snooze, usage-limit retry, open review/probe wait, hold (including user holds), or legacy `held` proposal. Legacy held proposals were never started; new threads no longer use that flag (`board/threads.py`). Pending and held messages are not runnable queued work.
- Needs you: remaining open threads, blocked start conditions, and unsnoozed permission requests. A permission request takes precedence over a running process because that process cannot continue without the answer.
- Done: closed idle threads, even when old wait flags remain. Actual activity still takes precedence, matching the existing behavior for reopened runs.

All parked idle threads belong to waiting, including those whose old closing text mentions user action. Blocked start conditions without a hold remain in needs you. A quiet “resume held” action appears inside the waiting table only while user-held board threads exist. Orchestrator holds stay with their owner; legacy proposals retain their own start action. It uses each row’s existing user resume action; scheduled starts keep their conditions, and legacy proposals use their start action. No new toolbar, banner or tab-specific styling is needed.

A handoff still unresolved after its reporting ORCH round ends is listed again with “still unresolved”. After three completed attempts (including failed or timed-out runs), the board clears handoff/parked, explains the failure in needs, and records an ask-user decision. That decision prevents automatic rounds from taking it away from the user. An active run, explicit wait, hold, snooze or close ends that round's responsibility. Missing/deleted ORCH messages clear stale suppression without counting as an ignored attempt. Retry state persists in orchRounds.seen; old string entries and missing messages are migrated by resurfacing. Ordinary unchanged non-handoff items retain their existing deduplication.

The screens deck evaluates a snoozed thread without its snooze to determine whether it is a user question. Idle handoff, dependency, scheduled-start and parked waits remain outside that deck. Handoff reconciliation saves changed recovery state before attention lookups, so a newly busy ORCH cannot prevent an escalation from being published or persisted.

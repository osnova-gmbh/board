"""Which engine takes a thread over, in what order, and what the next engine reads: the plain part of the failover.
Pure: no board state, no lock, no settings, no board imports above the engines. board/continuity.py reads the user's
order, the accounts, the cost caps and the thread, and hands what it read to these functions as lists, sets and small
callables (and re-exports the old names).

The implementation lives in agent_engines.handover (the agent-engines package, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.handover and get the very same objects."""
from agent_engines.handover import (
    CLAUDE as CLAUDE,
    CODEX as CODEX,
    PAID_LAST as PAID_LAST,
    PI as PI,
    REVIEW_FALLBACK as REVIEW_FALLBACK,
    decider_default as decider_default,
    decider_order as decider_order,
    gone_until as gone_until,
    history_text as history_text,
    local_clock as local_clock,
    note_text as note_text,
    out_accounts as out_accounts,
    paid_last as paid_last,
    pick_next as pick_next,
    pick_rehome as pick_rehome,
    review_candidates as review_candidates,
    rotation as rotation,
    row_note as row_note,
    secs as secs,
    when_text as when_text,
    _never as _never,
    _no as _no,
    _one_line as _one_line,
)

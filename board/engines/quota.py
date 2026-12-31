"""Usage windows an agent CLI reports, and the plain arithmetic on them. Pure: no board state, no lock, no settings, no
board imports above the engines (board/quota.py keeps the readings in store.state["quota"], decides what to do about
them and re-exports these under its old names).

The implementation lives in agent_engines.quota (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.quota and get the very same objects."""
from agent_engines.quota import (
    CLAUDE as CLAUDE,
    CODEX as CODEX,
    HOLD_SECS as HOLD_SECS,
    LEVELS as LEVELS,
    MARGIN_SECS as MARGIN_SECS,
    agy_samples as agy_samples,
    burn_rate as burn_rate,
    claude_samples as claude_samples,
    codex_windows as codex_windows,
    epoch as epoch,
    level_of as level_of,
    live as live,
    num as num,
    samples as samples,
    secs as secs,
    spare as spare,
    window_rank as window_rank,
)

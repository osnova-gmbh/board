"""One event shape for the lines of a run's log (docs/engines.md, section 5).

The implementation lives in agent_engines.events (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.events and get the very same objects."""
from agent_engines.events import (
    CLAUDE as CLAUDE,
    CODEX as CODEX,
    CODEX_TOOLS as CODEX_TOOLS,
    Event as Event,
    SHELL_TOOLS as SHELL_TOOLS,
    describe_tool as describe_tool,
    read as read,
    shape as shape,
)

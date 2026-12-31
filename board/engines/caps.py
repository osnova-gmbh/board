"""What each agent CLI can do, in one table. Nothing outside board/engines/ keeps a list of engines of its own: it asks
this table (caps_of("pi").paid, not `engine in ("pi", "antigravity")`). Pure data: it imports nothing from the board, so
every module may import it.

The implementation lives in agent_engines.caps (the agent-engines package, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.caps and get the very same objects."""
from agent_engines.caps import (
    AGY as AGY,
    ANTIGRAVITY as ANTIGRAVITY,
    CAPS as CAPS,
    CLAUDE as CLAUDE,
    CLOUD as CLOUD,
    CODEX as CODEX,
    Capabilities as Capabilities,
    FIXTURE as FIXTURE,
    PI as PI,
    caps_of as caps_of,
    engine_of as engine_of,
    names as names,
    sid_fields as sid_fields,
)

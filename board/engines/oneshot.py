"""Pieces of the read-only one-shot calls (Engine.ask) that more than one reader needs. Pure: no board imports at module
level, so the decision engine can read them without importing a driver.

The implementation lives in agent_engines.oneshot (the agent-engines package, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.oneshot and get the very same objects."""
from agent_engines.oneshot import (
    ENGINE_READ_TOOLS as ENGINE_READ_TOOLS,
    PI_READ_TOOLS as PI_READ_TOOLS,
    reply as reply,
    thinking as thinking,
)

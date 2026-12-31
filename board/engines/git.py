"""The git options every engine call uses (docs/engines.md). Pure: no board imports; config.GIT_SAFE is this list.

The implementation lives in agent_engines.git (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.git and get the very same objects."""
from agent_engines.git import (
    GIT_SAFE as GIT_SAFE,
)

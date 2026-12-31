"""Pure text helpers the engine code shares: a short line, a tool call in plain words, Codex's "try again at" time.
No board imports. board/textrules.py re-exports these under their old names.

The implementation lives in agent_engines.text (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.text and get the very same objects."""
from agent_engines.text import (
    describe_tool as describe_tool,
    short as short,
    usage_limit_at as usage_limit_at,
    wording as wording,
)

__all__ = ["describe_tool", "short", "usage_limit_at"]

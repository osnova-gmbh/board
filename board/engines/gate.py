"""The board's check of every tool call, on the board's side: how each engine starts it and what it answers when the
copy of the check was changed after the run began. Pure data and string building, no board imports, so agents.py and
every driver can use it.

The implementation lives in agent_engines.gate (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.gate and get the very same objects."""
from agent_engines.gate import (
    AGY as AGY,
    CHANGED as CHANGED,
    CHECKED as CHECKED,
    CLAUDE as CLAUDE,
    CODEX as CODEX,
    DENY as DENY,
    PI as PI,
    launcher as launcher,
)

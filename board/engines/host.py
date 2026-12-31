"""The standalone side of the engine contract (docs/engines.md, section 5): what a driver needs from whoever runs it, and
the one-shot ask() that drives a read-only call through it. Pure: it imports nothing from the board, so a driver written
against Host and SessionSpec runs in any program, a test or another tool, without board.store or board.config.

The implementation lives in agent_engines.host (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.host and get the very same objects."""
from agent_engines.host import (
    AskResult as AskResult,
    Capabilities as Capabilities,
    Completed as Completed,
    Host as Host,
    Invocation as Invocation,
    LocalHost as LocalHost,
    OneShotDriver as OneShotDriver,
    PARENT_SESSION_ENV as PARENT_SESSION_ENV,
    SessionSpec as SessionSpec,
    ask as ask,
    run_process as run_process,
)

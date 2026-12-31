"""What each engine says when its account stops a run: (kind, wording) per engine. Pure data, no board imports, so
continuity and the drivers can both read it without a circular import. kind is one of limit, quota, auth, model,
capacity (the account's cap on environments running at once); the
order is the order they are tried in. A cloud session is Claude (continuity adds it).

The implementation lives in agent_engines.wording (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.wording and get the very same objects."""
from agent_engines.wording import (
    AGY_VM_CONCURRENT as AGY_VM_CONCURRENT,
    AGY_VM_DAILY as AGY_VM_DAILY,
    AGY_VM_STRONG as AGY_VM_STRONG,
    AGY_VM_TOKEN_WORDS as AGY_VM_TOKEN_WORDS,
    CLAUDE_MODEL as CLAUDE_MODEL,
    CODEX_TRY_AGAIN as CODEX_TRY_AGAIN,
    NOTICE as NOTICE,
    SAYS_LIMIT as SAYS_LIMIT,
    SAYS_USAGE_LIMIT as SAYS_USAGE_LIMIT,
    SIGNATURES as SIGNATURES,
    TRAILING_SIGNATURES as TRAILING_SIGNATURES,
    _AGY_LIMIT as _AGY_LIMIT,
    _CLAUDE_LIMIT as _CLAUDE_LIMIT,
    _VM as _VM,
    _VM_DAILY as _VM_DAILY,
    _VM_LIMIT as _VM_LIMIT,
)

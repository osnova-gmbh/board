"""Cloud receipt files: the pure part of the cloud-request guard (board/cloudturns.py keeps the board.db claims, the
reasons and the abandon flow). The wording a relay recognises or writes, the hashed names a guard, a collected
receipt and an abandoned-run archive go by, and the link check every legacy receipt path passes. Standard library only,
no board imports, so a runner started with `python -I` can use it without loading the board's settings or store.

The implementation lives in agent_engines.cloudreceipts (the agent-engines package, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.cloudreceipts and get the very same objects."""
from agent_engines.cloudreceipts import (
    CHECK as CHECK,
    COMPACT_BATCH as COMPACT_BATCH,
    FULL_RECEIPT_KEEP_S as FULL_RECEIPT_KEEP_S,
    HASH_PAIR as HASH_PAIR,
    HEX64 as HEX64,
    NO_SESSION as NO_SESSION,
    REQUESTS_DIR as REQUESTS_DIR,
    WAIT as WAIT,
    abandoned_run as abandoned_run,
    check_ids as check_ids,
    collected as collected,
    digest as digest,
    guard_path as guard_path,
    linked as linked,
)

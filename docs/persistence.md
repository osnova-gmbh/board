# Phase 1 persistence

Board uses a local `BOARD_DATA/board.db` through `BoardStore` in `board/db.py`.
The adapter owns every SQL statement and all SQLite configuration. WAL,
NORMAL synchronization, foreign keys and a five-second busy timeout are enabled
on each connection. Connections close after each operation, including exceptions.
The schema version is transactional; newer unsupported versions fail closed.
The core tables plus the indexed `runs` table (which stores cloud-request guards,
receipts, replay tombstones and abandonment audits) have portable column types,
explicit sequence allocation, application UUIDs and no triggers. Existing thread IDs
are retained for compatibility; message and permission rows use internal UUIDs while
preserving legacy IDs in bodies. Legacy `data/cloud-requests/*` files and
`history.sqlite3` are migrated into `runs` on load.

On the first save, Board preserves the complete recovered state as
`state.pre-sqlite.json`, then commits threads, messages, permissions and all other
state keys in one transaction. Unknown fields, list order and orphan legacy bodies
survive import/export. Later writes update changed bodies only. Normal `save_and_push()`
and `flush()` calls write only to `board.db` and never serialize or replace `state.json`
or `state.pending.json`; `state.json` is retained solely as legacy migration input before
`board.db` is initialized or via explicit `export`. Existing callers still mutate the
in-memory state under `store.lock`; the serialized snapshot writer passes those changes
through `BoardStore` outside that lock. The writer compares nested values against the last
committed snapshot under the lock because callers retain mutable aliases. It copies only
changed rows. SQLite reuses row identities for edits and appends, rebuilding the index on
structural changes. Cold starts, imports and alternate backends retain full snapshot
writes. Read the database for current data.

Finished message content cannot be replaced by a later snapshot: `write_state`
raises `FinishedMessageConflict` and rolls back the entire snapshot. Answered,
failed and deleted messages are finished; a stopped run becomes finished when its
final `answeredAt` is recorded (the initial stop request can still settle).
Summaries, generated buttons, live cleanup and retry/drop markers remain mutable
presentation data, stored with display order in a separate `kv` projection. Those
updates do not rewrite the finished message's `body_json` or sequence. Unknown
content fields are protected too. Existing version-1 databases acquire the
per-message projection on their next successful snapshot; their history is guarded immediately.
Archive/clear can still remove rows. This protects retained content, not an
append-only retention policy or a SQL trigger against arbitrary database clients.
Import into an existing database applies the same guard; restore changed history
into a fresh database rather than overwriting finished content in place.

After the first successful database commit, **the database is authoritative**.
Editing `state.json` no longer changes persisted Board state. A failed cache replace
cannot lose a committed snapshot. The existing durable send journal is replayed over
the database on restart and removed only after checkpointing. Before migration,
legacy JSON recovery still selects the newest valid pending/tmp/state file. A compact
cache without its database fails loudly rather than starting with empty history.
`state.pre-sqlite.json` is a migration backup, not a continuously updated mirror.

Set `BOARD_STORE_SHADOW=1` to compare each committed database export against the
in-memory snapshot before writing the cache. To retain two weeks of parity evidence,
run with that setting during the transition; this PR cannot establish two weeks of
production observation.

From the repository root:

```sh
python -m board.db export /path/to/board.db /path/to/full-state.json
python -m board.db verify /path/to/board.db /path/to/full-state.json
python -m board.db import /path/to/board.db /path/to/full-state.json
```

Stop Board before importing. Import replaces core snapshot data atomically, retaining
edge tables. Export takes a consistent read transaction. For JSON rollback, stop
Board, export a full snapshot to `state.json`, then move `board.db` and its sidecars
out of `BOARD_DATA` before running an older Board version. Never roll back using the
compact cache. Back up live databases with the SQLite backup API or stop Board and
copy the database and any WAL sidecars together; copying a live database alone is
unsafe. Retain the migration backup until the observation period is complete.

`put_thread` provides optimistic revision CAS with a 409 conflict contract.
`accept` provides hash-matched durable receipt replay and a 409 idempotency conflict
contract; it does not dispatch remote operations. Hashes use deterministic Python
JSON for JSON-only envelopes, not a claim of RFC 8785 support for arbitrary numbers.
Principal resolution, expiry/retention policy, transactional remote mutations,
outbox delivery, feed coalescing and HTTP envelope endpoints remain Phase 2/3 work.
No AgentDB governance, RLS or counter triggers are installed.

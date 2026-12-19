# Thread identities

SQLite schema 3 uses a UUIDv4 primary key for each local thread, including ORCH.
The unique `display_id` column retains existing codes. The Board JSON interface
keeps `id` and the thread map keys as display codes for older clients. Use
`uuid` for durable links and mutations and `displayId` for labels. Both
`#T999` and a hash containing the UUID open the same thread. New threads use
the existing minimum of two digits by default. Set `BOARD_THREAD_CODES=compact`
to omit zero padding. Existing labels never change.

Board translates typed references between the SQLite representation and its
legacy state interface. Message and permission bodies, cloud guard hashes,
logs, branch names, signed envelopes, idempotency scopes, audit history and
remote board identifiers retain their original semantics. Local associations
use the UUID in the relational columns. A guard for a thread that has never been
saved binds when the thread is inserted.

## Upgrade and rollback

Stop older writers before upgrading. On first open of a version 2 database
Board uses SQLite backup under a writer reservation to save a consistent
`board.db.pre-uuid-*.bak` alongside the database. Keep enough free space for
the copy and migration WAL. The identity upgrade, foreign key check and version
change commit together. An error rolls back the transaction. Reopening a version
3 database keeps the same identities.

For emergency rollback, stop Board and all clients, preserve the current data
directory including any WAL and SHM files, and restore the backup as
`board.db` in a separate copy of the directory without stale SQLite sidecars.
Verify `PRAGMA integrity_check` and the schema version before starting the old
release against that copy. The backup predates any work done after the upgrade.

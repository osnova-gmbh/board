# Finished-message snapshot protection (T640)

The original Phase 1 reference requires finished message rows not to be rewritten.
The prior independent review's PASS WITH LIMITATIONS did not close that requirement:
a real SQLite probe showed `write_state` replacing an answered message's `body_json`.
This fix is application code and behavioral tests, not a prompt change.

## Contract and compatibility

`board/db.py:write_state` now raises `FinishedMessageConflict` when a retained
finished identity's content differs. The comparison uses canonical JSON, so `true`
and `1` cannot compare equal through Python's boolean/integer equality. The check
runs inside the same transaction as the rest of the snapshot: other thread, kv and
permission writes cannot partially survive a rejected snapshot.

Answered, failed and deleted messages are finished. A stopped message is finished
when its `answeredAt` exists; requesting stop before the runner settles is not
proof of a final report. This does not assign a terminal status to any native turn.

Finished `body_json` and `seq` are not rewritten for display reordering, generated
summaries/buttons, cleanup of live text, or retry/drop markers. The explicit
presentation fields and logical order are stored under the adapter-owned
`@message_views` kv key and merged on read. User keys of the same spelling remain
separate under the existing `state:` namespace. This needs no SQLite-only schema
extension; all SQL stays inside `SqliteBoardStore`.

Queued messages can still be edited, completed or deleted. Archive/clear can remove
finished rows, preserving the existing archive file and active-history behavior.
This is not append-only retention, arbitrary-SQL protection or a new message-edit
HTTP endpoint. Importing into an existing database applies the same content guard;
export/re-import into a fresh database is lossless, including presentation fields,
list order, Unicode and unknown data. Existing v1 databases without the projection
are read normally and acquire it on their next successful snapshot, with the guard
already enforced on their original rows.

Existing usage-limit retries, engine failover, later review deliveries and bound
native-result collection previously replaced terminal records in place. These
explicit continuation paths now call `store.preserve_finished`: retain the old
record and continue with a new UUID linked by `supersedes`. The existing live
object remains usable by the caller. Only retry/failover paths retarget existing
authorization bindings; they do not grant classes, renew timestamps or restore
spent user approvals. Review delivery and observation do not transfer authority.
Continuation records are marked internal (`auto`), so their new identities cannot
replay old user words as fresh consent or consume additional consent-history slots.
Verified-run reattachment likewise retains a committed cutoff placeholder before
restoring its live projection. Delivery notifications and merge/ownership markers
are mutable bookkeeping in the separate projection, not report content.
Collection replay reuses its already-persisted result if guard retirement was
interrupted, rather than appending another result. No native submission operation
is added, and native history matching/admission checks remain mandatory.

## Behavioral evidence

- `tests/test_board_db.py:test_finished_content_rejected_atomically_across_process_restart`
  uses real SQLite and a new CLI interpreter to reject request/answer/state/thread/
  unknown-field changes across four finished states; checks raw content and full
  snapshot rollback, including boolean/integer distinction.
- `test_finished_projection_reorder_archive_and_export_are_lossless` checks unchanged
  raw row bytes and sequence, late presentation updates, reorder, partial/full
  removal and export/re-import parity.
- `test_existing_v1_rows_are_guarded_without_a_projection` exercises the pre-fix
  layout and its transition. `test_queued_edits_and_completion_remain_supported`
  checks mutable queue behavior.
- `tests/test_real_state_persistence.py:test_finished_guard_and_clear_survive_real_server_restart`
  starts the real application three times with isolated data, rejects an attempted
  report replacement, verifies it after restart, performs authenticated HTTP clear,
  waits for the real asynchronous checkpoint and verifies HTTP/database/archive
  agreement after another restart. No persistence or request handler is mocked.
- Real-store continuation tests check old history survives reload/export and
  authorization timestamps/classes do not change. Retry/review/grant suites cover
  the existing application flows. Native history responses are synthetic in the
  reconnect regressions; their SQLite and receipt files are real, but they are
  not evidence of live provider access or the status of this conversation.
- Legacy scenario suites reuse synthetic IDs after resetting memory. Their test
  setup now clears the actual temporary snapshot, fencing previous checkpoints;
  dedicated persistence/server fixtures retain their own lifecycle. The guard
  is never disabled to make scenarios pass.

Exact-shard local validation also exposed a legacy browser fixture leaving child
processes writing a profile after the parent exited. The fixture now owns and
stops its process tree before temporary-profile cleanup. Real Chromium replay
tests and a real subprocess/HTTP-callback regression cover that lifecycle; the
portable regression is included in Windows smoke. This is test-harness code,
not an application UI change or a relaxed rendering/performance assertion.

## Original Phase 1 reconciliation

The existing protocol, eleven core tables, WAL/settings/version gate, importer,
exporter, parity verifier, compact messages-free cache and threads/permissions/kv
snapshot wiring remain in place. Their behavior is covered by the adapter and
real-state suites; this fix closes the reproduced retained-content overwrite path.
Snapshot deep-copy/scanning and in-memory dictionaries remain; the original task
requires the persistence seam, not conversion of every lookup to entity SQL.
PostgreSQL execution remains unverified (the adapter itself is deferred to Phase 4).
Store CAS/idempotency 409 tests do not establish later-phase HTTP federation.

The two-week production shadow window is an original Phase 1 verification gate and
is still incomplete. Isolated migration/restart tests do not establish a production
migration, physical power-loss safety, or live native-turn recovery. No such action
was performed for this fix. Windows smoke coverage must be cited separately from
Linux tests and from the full Windows nightly suite. Exact local and CI results
are recorded on the fix PR; passing CI alone is not the architectural assessment.

# Independent review of merged PR #703

This records the independent review of its stated revisions, not a new verdict on
the later [finished-message fix](persistence-finished-messages.md). That follow-up
has its own source/test evidence; the historical limitations below are preserved.

Reviewer: separate read-only cloud agent `/root/independent_phase1_review`, using the configured repository access. Reviewed exact merge `97b02cc04b2d0c516694d2337ea9fbe1fd721dff` in detached worktree `/tmp/t640-independent-review`. Scope: original T640 Phase 1 persistence requirements, source and behavioral evidence. No prompt or UI changes were part of the review or this fix.

## Initial independent verdict

**FAIL pending one required fix; otherwise core storage passes with documented limitations.**

The reviewer independently ran:

```sh
python -m pytest tests/test_board_db.py tests/test_real_state_persistence.py tests/test_save_when_state_is_held.py tests/test_send_never_hangs.py -q -p no:cacheprovider
```

Result: **40 passed, one Windows-only skipped**, 11.24 seconds on the exact merge revision. The skip is a Linux limitation, not Windows execution evidence. Historical merge-commit CI run 49698310885 passed; current fix CI is recorded in its PR.

## Required finding and reproduced failure

At merged `board/db.py:69`, `export_json` used `json.dumps(state, ensure_ascii=False)` followed by UTF-8 `write_text`.

A valid JSON document containing an escaped lone surrogate (`"\ud800"`) imported successfully and survived the SQLite snapshot round trip. Export then raised `UnicodeEncodeError`. The implementing agent separately reproduced this in a temporary directory: an existing export was truncated to zero bytes before the exception. This violates lossless export for data that the importer accepts.

The fix escapes code units in export JSON (`ensure_ascii=True`) and publishes the completed, flushed/fsynced file through a temporary-file replacement. Tests exercise API and real CLI export, re-import to a second database, Unicode plus high/low lone surrogates, and preservation of an existing export with cleanup after a simulated write-sync failure. The fault is injected only at `os.fsync`; the database and filesystem operations are real.

Focused post-fix root run: **26 passed** in `tests/test_board_db.py` and `tests/test_real_state_persistence.py`. Ruff and mypy passed. Independent re-review and final full-suite/CI results are recorded in the PR and final report.

## Independent requirement assessment

| Requirement | Source at merge #703 and independent evidence |
|---|---|
| Narrow core seam | `board/db.py:42–48`, `board/store.py:82–93,383–394`: five-method protocol, common selection function, load and snapshot write use it. It is snapshot integration, not replacement of every dictionary lookup. |
| Portable core schema | `board/db.py:90–126`, actual schema test `tests/test_board_db.py:241–261`: eleven tables, TEXT IDs/JSON, INTEGER rev/seq, principal issuer/subject uniqueness and no triggers. Legacy thread IDs remain lossless. |
| WAL and migrations | `board/db.py:84–87,127,132–152`; connection settings inspected by real tests; future schema versions rejected without deleting records. |
| Migration and parity | `board/db.py:51–61`; compact caches rejected before writes, real CLI import/export/verify covered. The surrogate defect was the uncovered exception, fixed here. |
| Messages persistence | `board/store.py:394–405`: database commits first; messages are omitted from compatibility JSON. Real cache-size/history tests verify this. |
| Threads / permissions / kv | `board/db.py:154–210`, `tests/test_real_state_persistence.py:34`: selected-backend test updates, deletes, reopens and reloads real snapshots. |
| Recovery / CAS / inbox | Real subprocess death, separate connections, active WAL reader/writer, revision conflicts, durable hash-matched receipt replay and changed-hash 409 exception contracts are tested. |
| Windows and SQL boundary | `scripts/test_shard.py:WINDOWS_SMOKE_FILES` selects adapter, held-file and persistence tests. AST lint checks dialect strings and both import forms. Ancillary PR-recovery methods from other merged work remain inside `SqliteBoardStore`, outside the five-method core protocol. |

## Explicit remaining work and limits

- Finished rows are not absolutely immutable. `write_state` permits edits and deletions; normal unchanged snapshots avoid rewrites. This remains a limitation against the strongest reference-architecture wording, already acknowledged by `docs/persistence-phase1-evidence.md`.
- No PostgreSQL execution trial, production migration, physical power-loss experiment or two-week live shadow window is established by these tests.
- Store-level 409 conflicts are not evidence of remote HTTP federation admission or dispatch. Those are later-phase work.
- The independent Linux reviewer did not execute Windows itself. Windows CI results must be identified separately.
- Backend/state settings and tested storage contracts are clean except the initial export defect. Unrelated real-user live UI/UX and instance health are **unverified**, not labelled clean.

The implementation is Python storage code and behavioral tests. Prompts are unchanged, and passing prompt text or CI names were not used as proof of persistence behavior.

## Independent fix re-review

The same separate read-only reviewer examined implementation commit `0b90f737b014bbd02f95692f620cfa53a9530b5c` in detached worktree `/tmp/t640-independent-export-fix` and returned **PASS WITH LIMITATIONS**, with no remaining must-fix findings and no additional code changes requested. Its independent API/CLI/storage run passed all **26 tests in 7.65 seconds**. The reviewer confirmed escaped serialization, unique same-directory temporary output, fsync/close before replacement, cleanup on failure, round-trip re-import and preservation of the prior file. The previously listed architectural and operational qualifications remain; the verdict does not claim that those later or live-system trials were performed.

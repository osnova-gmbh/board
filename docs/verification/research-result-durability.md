# Recorded research digest durability

Scope: `board/followups.py` and synthetic regression tests. No prompt behavior changes.
No live thread or saved digest was read or restored.

## Isolated HTTP acceptance

Command (from the feature worktree, after merging main `f7368bc`):

```sh
python -m pytest tests/test_followups_http.py -vs -p no:cacheprovider
```

Observed output on feature code `ce53a1e` (the test file was committed during its run):

```text
POST /api/threads/follow-ups {"ok": true, "thread": "T05", "actions": [{"id": "1", "where": "starts"}, {"id": "2", "where": "user"}]}
scheduled scans after POST: 2 disk and HTTP digest preserved
restart/reload: 2 scheduled scans; classifications, action/thread link and closure preserved
new valid report: superseded once; repeated scan and persistence preserved link/classifications
1 passed, 1 warning in 41.15s
```

The subprocess calls `app.main()`, uses an OS-selected localhost port and pytest's
`tmp_path` as `BOARD_DATA`, and performs actual HTTP requests. Authenticated reads
use the real `/login` flow. The unmodified production `orch.events_loop` calls
`followups.watch()` at its normal ten-second cadence. A passive callback after
that call saves and flushes through production persistence and writes a test-only
checkpoint. Assertions compare HTTP state, checkpoint state and `state.json`.
The process is terminated and relaunched against the same temporary data, then
checked across more scheduled scans. The child thread's reverse `followUpOf`
reference, the action's forward link, permission classification and user closure
are asserted. A third launch exercises supersession by a genuinely new valid
report and verifies persistence and a repeated scan.

No handlers, watcher, storage operations or internal decision flows are mocked.
Test settings delay event dispatch by one day to avoid external model calls;
event creation and watcher scans remain active. All fixture threads are synthetic.
The initial client attempt successfully recorded the digest but received HTTP 401
when reading state without a browser session; the test now authenticates reads
through `/login` and the complete acceptance run above passes.

## Changed application source

`record()` captures the report already present when the external digest is recorded:

```python
_, report = _latest(src)
f: dict[str, Any] = {"sig": "recorded", "report_sig": _sig(report), "at": store.now(), "by": by, **got}
```

`watch()` preserves that record until a different valid report appears:

```python
if previous.get("sig") == "recorded" and (got is None or previous.get("report_sig") == sig):
    continue
```

Existing report classification, completion/discard guards and link transfer remain
in the existing code path. A valid new report can explicitly recommend zero actions.

## Ownership and running-service boundary

GitHub confirms ownership-repair PR #574 merged at
`e6e5f1e90833f21e45e73c28c75a0f7f8f815a6a`. This revision is an ancestor of
the reconciled feature checkout used by the isolated server. The authenticated
GitHub account and PR #552 author both resolve to `ai-enterpriseai`.

The PC board must perform its supported `ownbranches.verify_cloud` check using
its real T617 creation timestamp, conflicting-claim records and GitHub facts.
This test does not fabricate those facts or write the PC ownership registry.
The supported explicit PR URL/head-pinned merge request invokes that verification
before the configured queue route can proceed.

The PC running process is outside this cloud environment. Its loaded revision
must be confirmed by the orchestrator; a GitHub merge alone is not that evidence.
The reported T675/T647 failures are therefore not asserted repaired in the running
PC service. Existing saved digests must wait until that service is confirmed to
contain and run this durability fix before they are re-recorded through the API.

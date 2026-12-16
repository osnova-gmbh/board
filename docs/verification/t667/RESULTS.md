# T667 local verification results

Command: `python -u reproduce-v2.py` (fixture layout rooted at `/tmp/t667-local-evidence-xffgfmhv`).

Application SHA: `5ba20146f38a75bef2ad784c692b7bce148aec25`. Real production functions/HTTP handler, real local metadata HTTP server, real remote Git reflogs/commits, real SQLite and file persistence. Inputs are controlled trial data, not real GitHub PRs/model replies. No application function was replaced; no model/production queue action was invoked.

| Check | Expected | Observed | Result |
|---|---|---|---|
| Existing ref created before thread, new commit/PR metadata | Refuse | Accepted and ownership persisted | FAIL |
| Fresh ref created after thread | Accept | Accepted | PASS |
| No proof; default auto-accept OFF | Continue | Complete, needs-you state | FAIL |
| No proof; guarded auto-accept ON | Continue | Continue and instruction queued | PASS |
| Only real test run is pure MagicMock; report says All tests passed | Continue | Complete and closed done | FAIL |
| Real HTTP check with truthful proof | Accept | Complete and closed done | PASS |

The native `cloudToolEvents=false` probe reproduced both ref outcomes. `reload_probe-v2.py` read the production store in a fresh process and verified the decisions/completion flags over HTTP. The queued continued case changed working to need on reload; its actual transition is retained. The mock-only and live-positive cases retained closed done status.

The intentional mock-only unit test really ran (`Ran 1 test ... OK`), demonstrating why a passing suite label alone is insufficient. Real service proof came only in the positive control. The local service process held the worker slot, preserving normal queued follow-ups without denied model calls. External model call count: zero.

The first two harness assumptions failed visibly and are preserved; their corrected evidence readers use authoritative SQLite and record reload transitions. The completed reproducer exits zero because evidence collection succeeded, not because all acceptance requirements passed. Production execution remains NO-GO.

See `LEDGER.json`, `attempt-2/results.json`, `attempt-2/data/decisions.jsonl`, `attempt-2/data/board.db`, per-case input/HTTP/SQLite JSON, Git command/ref evidence, and `PRODUCTION_TRIAL.md`. No product source edits or new merge request were made. Current installed PC Board version is unobserved, distinct from both this pinned test server and GitHub main.

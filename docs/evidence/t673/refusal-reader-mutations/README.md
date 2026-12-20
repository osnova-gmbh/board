Production base: 2adb1d8fc32bab7318099976c22dfc43a6fe16cd. Tests were under development in an isolated worktree; receipts do not assert execution of a later committed head.

- Seven actual HTTP/proof/SQLite refusal tests pass (33.18s): real user No/revocation, repeat and equivalent steps, different work, new user turn, run boundaries and classless file scope. Only the external paid provider is doubled.
- Making grants.card_refused return immediately makes the actual No test fail because durable `refused` is absent (3.46s).
- Removing both fileSeq stale-response guards in shipped board.js makes the browser test fail: the delayed remote response reopens a dialog that should remain hidden (20.74s). The browser holds then continues original requests; no HTTP handler is replaced.
- Both production mutations were restored before further baselines and commits. No mutated application source is included.

The reader test initially remained intermittent: the page's actual timed first-sight note changes panel height during the held press. Waiting for font readiness alone was insufficient. The final fixture observes that real note before measuring the press. No failed test is skipped or retried. Eight matched synthetic RefusedCard methods are retired; remaining decision/close scenarios are still pending.

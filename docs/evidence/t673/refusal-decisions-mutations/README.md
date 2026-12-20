Production base: 399852967d3324865d5f8af8cccbe4d6bb1720ae (receipts ran with in-development test files). No production source changes are included.

Six refusal cases exercise actual No HTTP/proof/persistence, real decision provider subprocesses, worker dispatch, held-question cleanup and manual close/reopen. The initial outstanding permission request is persisted fixture input; admission/OS identity are independently exercised by the separate permission-refusals HTTP suite. This distinction is explicit in the test docstring.

Five reason-return/fallback cases execute actual decider CLI replies and real worker processes; two parser tests retain distinct multiline/empty-reason boundaries without internal orchestration stubs. The paid-provider stand-in holds workers until actual API cancellation, including fallback instructions without artificial delay markers.

Two targeted production mutations were restored before the clean regression:
- `without_refused` incorrectly drops unrelated work too: the real worker case fails `park != continue` (2.45s), restored baseline passes (2.78s).
- `empty_reason` accepts missing reasons: actual provider-call assertion fails `1 != 2` (1.57s).

Two earlier under-protection mutation attempts exhausted their external model reply queues and entered real retries (one failure plus cleanup error each). They are excluded from assertion-level authenticity evidence; their ignored development logs remain in the task scratch area. The committed tests now supply enough replies for this failure mode and assert the normal single-call contract.

Restored regression: 89 tests and 17 subtests passed in 52.38s. Fourteen corresponding synthetic scenarios were retired after matching coverage, including the actual refusal ground. Provider-failure reason cases, later-run re-questioning and other remaining policy-flow scenarios are retained pending replacements.

The shared browser fixture now checks actual `/api/health`, port and data-folder identity before navigation instead of treating a bound TCP socket as HTTP readiness. Desktop/phone stop/restart: two cases passed in 28.25s. This strengthens setup; it does not establish zero flakiness or resolution of every navigation stall. Temporary thread/network diagnostic edits were removed.

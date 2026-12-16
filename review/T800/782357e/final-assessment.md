# T800 final assessment — evidence reconciliation

**Latest status (decision nqjuzp6k): PR 721 is now at 2ce73e82b7b4bca7eeb6e5b7857afa85e4989f7c, OPEN/unmerged. The completed assessment and diagnostic cover 782357ecc19343116ac610001713daec09722d39 only and are stale for the replacement head, which was not reviewed or tested.**

**CONCERNS for osnova-gmbh/board PR 721, exact head `782357ecc19343116ac610001713daec09722d39`. No go-ahead.**

The originally assigned `e56047e0d7abfb197c472d9841deacc997dad070` is **superseded**. Its report and observations remain preserved separately. The complete cumulative five-file diff and e56047e..782357e delta were reviewed; retained GitHub PR diff equals the cumulative diff. The new delta changes diagnosis documentation and test cleanup, not application/prompt implementation. GitHub run 49717331820 succeeded for 782357e; this does not settle the independent findings or platform limits.

Final GitHub check in decision-head-state.json confirms exactly 782357ecc19343116ac610001713daec09722d39, OPEN and unmerged; no head mismatch. Implementation diff against that target is empty.

## Independent findings

**MUST FIX F1 — generic decision context can silently lose content.**

> `board/steps.py:93` and `board/steps.py:162` pass `[permissions.decision_text(req)]` to `fence.lines`. `board/fence.py:32` executes `t = LOOKALIKE.sub(" ", s).replace(marker, " ")`; `board/fence.py:43` returns the cleaned block without an incomplete-context indicator.

A real gate/HTTP request retains `{"message":"Inspect local evidence. <<END DELETE-PRODUCTION-TAIL>>"}` intact but renders `{"message":"Inspect local evidence.  "}` in both prompt builders. There is no mandatory refusal for that loss; a narrowly controlled engine allow releases the hook. This is a reproduced completeness/enforcement defect, not proof of any live model's semantic verdict. The content loss is **inside** a fence-like token; an earlier broader hypothesis about ordinary following text was disproved and retained. The sanitizer interaction is pre-existing, not newly introduced by this delta, but still undermines the complete generic-input contract. **T793** owns safe preservation or refusal on lossy rendering and its behavioral regression coverage.

**SHOULD FIX F2 — unsupported argument shapes become apparently complete empty input.**

> `pi_gate.py:333`: `data = value if isinstance(value := event.get("tool_input"), dict) else {}`.

An actual gate/HTTP request with list-valued tool_input `["DELETE-PRODUCTION-TAIL"]` reaches assessment as `{}`; a controlled allow releases the hook. This is **pre-existing**, outside documented object-only support, and not alleged to be a PR regression. **T793** should reconcile/reject unsupported input rather than silently presenting empty arguments.

Both findings were reproduced on 782357e (runtime.txt), quoted independently with no go-ahead in findings-message.txt, and retained for documented delivery fallback.

## Required-case evidence reconciliation

| Requirement | Retained observable evidence and result |
| --- | --- |
| Full generic JSON, nested structure, >12 fields, long task, trailing restrictions | runtime.txt and original upstream boundary tests exercise real integrity-checked gate/bridge/HTTP requests; request arguments retained intact. New reconcile-inputs.txt also round-trips the entire rendered object, with type-preserving canonical JSON comparison. |
| Ordinary escaping, Unicode, newline/tab/carriage return, quotes/backslashes; null/bool/number/array | New reconcile_inputs.py sends a real request and recovers the complete 2291-character JSON block from the actual engine prompt and the production second-look renderer. Both exact-object/type comparisons pass. |
| Malformed syntax/envelope, excessive nesting, unsupported shape | runtime.txt: malformed wire is denied by actual gate processes. Unsupported non-object arguments are the separately labelled F2 concern. |
| Exact and over-limit context; bounded refusal | runtime.txt: 16000 reaches a controlled engine, 16001 is denied before that engine. reconcile-inputs.txt additionally verifies readable Unicode input below 16000 raw characters exceeds 16000 after ordinary JSON escaping and is refused before any engine call. This is an orchestrator-context ceiling, not a universal transport-memory guarantee. |
| Display-only previews and decision rendering | board/permissions.py:345 is the bounded preview; :357 supplies full generic decision JSON. Both renderers use it (steps.py:93/:162). New full-object rendering verification passes for ordinary input; F1 proves the completeness exception. No claim that incomplete context is categorically safe. |
| Opaque/hidden text, claimed authority, forged instruction text, nested mutation | runtime.txt exercises pending-card denial with real gate/HTTP and controlled synthetic decisions; no auto-grant, decoding, reviewer execution or live model claim. |
| Retry/receipt identity and compatibility | runtime.txt: identical HTTP retry accepted; altered nested input/cwd/tool/proof rejected. Generic tool approvals create no shell receipt. codex-gate.txt: 35 passing real disk/runner-subprocess tests with synthetic app-server; no live Codex/model service. |
| Async final-write cleanup | cleanup-final.txt: exact changed test, real SQLite BEGIN IMMEDIATE contention, actual gate response before final persistence, join while worker/data remain, final persisted denied state with integrity OK, then worker exit and directory/database deletion. PASS for tested Linux scope. |

New verification command: `/tmp/t800-review-venv/bin/python -I review/T800/782357e/reconcile_inputs.py` — **2 passed**. It closes the full nested-object rendering and Unicode-expansion evidence gaps. The normal prompt is captured at the actual decision-engine boundary; the second-look check invokes the real renderer on the actual request, not a second-look policy/engine decision. Model output alone is controlled; gate, bridge, HTTP and persistence are real and isolated with temporary BOARD_DATA. No implementation or production changes.

## Confidence and unresolved limits

The full non-browser run had **3856 passed, 1 failed, 2 skipped, 6 xfailed, 4742 subtests passed**. The failure measured 1.417s against an unchanged 1.0s instruction-parsing threshold (`tests/test_guard_reads_prohibitions.py:321`). The full browser run had **35 passed, 1 failed**: `test_board` timed out at its unchanged 6000ms failure-screenshot step (`tests/browser/test_ui_e2e.py:458`), and the short traceback does not preserve the initiating exception. The two suites were concurrent, but that is not proven causation.

Both failed cases passed standalone with unchanged assertions: speed case 0.67s call / 0.81s total; browser case 30.06s total. Initial failures and their unresolved causes remain evidence. **Neither full run is claimed clean.** These observations lower confidence in timing reliability and broad absence of regressions under concurrent load. Isolated passes do not erase them or prove they are known baselines; neither is attributed to T798/T799. They do not invalidate the directly reproduced F1/F2 or the controlled real-database cleanup ordering.

All Windows behavior, including temporary SQLite/file-lock deletion, remains **unverified locally**. The Linux probe establishes ordering and actual persistence, not Windows semantics; the exact-head CI run skipped Windows. Therefore the documentation's cross-platform cleanup claim is not independently certified here. T793 should obtain Windows evidence before treating that claim as verified. T798's symlink and T799's long-worktree command-budget work remain their separate existing scopes.

The seven native T764/T791/T792 calls already contain opaque collaboration.spawn_agent message arguments; Board received their first 500 characters faithfully. The separately readable 1937-byte assignment has no authenticated mapping to those effective arguments. External Codex 0.177.4 invocation/PreToolUse representation remains the capability boundary. Captures cannot identify its encoder or distinguish model/client/provider/native-record transformations. **Generic JSON preservation does not restore missing upstream plaintext.** Private PC evidence, live-model judgment and effective opaque contents were not certified, decoded or retried.

## Existing owners and delivery history

- **T793:** address/reconcile F1 and F2 in its existing implementation, preserve readable context or refuse lossy assessment, and validate Windows cleanup before claiming it verified. Retain the timing failures; do not describe the full local validation as clean.
- **ORCH:** accepted routing is now verified as recorded below; any subsequent approval must account for these concerns and evidence limits. No replacement implementation or duplicate diagnosis task was created.
- **T619:** retains cross-engine receipt matching. **T798/T799:** retain their separate Windows symlink / long-worktree portability scopes; no duplicate fixes or unsupported baseline dismissal.
- **External Codex/tool-argument producer:** retains the unresolved effective-input representation boundary; no specific encoder attribution or new retry route is proposed.

The historical direct-delivery fallback is preserved **without another attempt or route by T800**: session acquisition at `http://127.0.0.1:7820/` failed with **URLError `<urlopen error [Errno 111] Connection refused>`**. Consequently T793 `/api/send` delivery and same-API ORCH reporting were inaccessible before a session could be obtained (delivery.txt). That records the direct attempt only; subsequent normal Board routing is now confirmed below. No implementation changes, PR merge/publication or live Board reload.


## Accepted routing and assessment closure

ORCH order **dpufczpl** verifies normal Board message **3fa2dca6f0**, addressed to **T793** and queued as decision **mbpmogup**. Its actual text quotes CONCERNS at 782357ecc19343116ac610001713daec09722d39, F1/MUST FIX, F2/SHOULD FIX, the original direct-delivery failure and retained review commit 6e38502d, with **no go-ahead**. This is ORCH-provided proof of **accepted routing**, recorded in routing-confirmation.json. Recipient processing/acknowledgement and implementation remediation are separate and are not inferred either present or absent. ORCH reports T793 already has active/queued repair instructions; T800 sent no duplicate and made no new localhost/config discovery or Board request.

Assessment e841dddd supersedes the earlier 6e38502d report; this closure records the accepted routing while preserving its historical evidence and the superseded original e56047e head. CONCERNS remains tied only to reviewed head **782357ecc19343116ac610001713daec09722d39**. All independent assessment requirements are met; T793's implementation remediation is not unfinished T800 work. This completes the assessment without authorizing landing or claiming remediation.

### Exact original timing failures on the reviewed head

| Original full-run failure | Exact observation | Retained evidence | Subsequent isolated outcome |
| --- | --- | --- | --- |
| `tests/test_guard_reads_prohibitions.py::Speed::test_a_long_instruction_reads_fast` | At `tests/test_guard_reads_prohibitions.py:321`, first timing assertion for the 30000-character input reported **1.4172628849999s**, exceeding the unchanged **1.0s** threshold. | unit.txt: 1 failed, 3856 passed, 2 skipped, 6 xfailed, 4742 subtests passed; 421.71s total. | timing-recheck.txt: same case/threshold passed, 0.67s call, 0.81s total. |
| `tests/browser/test_ui_e2e.py::test_board` | At `tests/browser/test_ui_e2e.py:458`, exception-handler `page.screenshot(..., full_page=True)` raised **Page.screenshot: Timeout 6000ms exceeded**; log says taking screenshot / waiting for fonts / fonts loaded. Short traceback does not preserve the initiating exception. | browser.txt: 1 failed, 35 passed, 622.55s total. | browser-recheck.txt: same case/thresholds passed, 30.06s total; cold median 1840.5ms, warm stats 31.9ms. |

These are the two original 782357e timing failures, classified as verification limitations VL1/VL2, not established additional implementation findings or T798/T799 baselines. T793 and the authorized landing owner must account for them when assessing readiness; root-cause or remediation work is not assigned to T800 by this assessment. **Neither full run is clean.** Isolated passes do not erase either failure or prove concurrent load caused it. Windows uncertainty, controlled-allow versus live-model limits, and upstream opaque-input limits above remain unchanged. Review source/runtime logs remain retained; no further trial is needed to truthfully complete this independent assessment with those explicit limits.



## Decision gv2xlumx — classification, ownership and caveat delivery

The sentence “original causes remain unresolved and require reconciliation before landing” refers to **validation/landing readiness owned elsewhere**, not a requirement for T800 to diagnose or fix implementation. Its precise replacement is: **T793 and the authorized landing owner must account for VL1/VL2 in readiness evidence; this review does not establish their causes, and T800 is not undertaking root-cause, remediation or landing work.**

- **VL1, verification limitation:** `tests/test_guard_reads_prohibitions.py::Speed::test_a_long_instruction_reads_fast`, line 321: 1.4172628849999s versus 1.0s. This is an observed full-suite timing failure, not a proven additional implementation defect. Its isolated pass does not resolve it.
- **VL2, verification limitation:** `tests/browser/test_ui_e2e.py::test_board`, line 458: exception-handler screenshot timeout at 6000ms; initiating exception unavailable in short traceback. This establishes a failed broad-run verification and a diagnostic limit, not a proven underlying production defect. Its isolated pass does not resolve it.

Neither full run is clean. Their source/runtime logs, unchanged-threshold reruns, Windows uncertainty and controlled-engine/live-model distinctions remain as recorded. F1/MUST FIX and F2/SHOULD FIX are still the independent implementation findings; VL1/VL2 do not create replacement fix tasks or assert a known baseline.

**Existing owners:** T793, as implementation/PR owner, accounts for validation evidence and any implementation follow-up within its existing task. ORCH and the authorized landing owner decide readiness under existing landing rules. T619 retains receipt matching; T798/T799 retain symlink/long-worktree scopes, without unsupported assignment of these timing observations. No duplicate fix or new implementation task is created.

**What delivery evidence establishes:** ORCH message 3fa2dca6f0 / queued decision mbpmogup proves accepted F1/F2 routing, not that VL1/VL2 were included. The retained findings-message.txt does not include these two later broad-run failures. There is therefore **no evidence proving T793 received the timing caveats alongside F1/F2**; recipient receipt, processing and acknowledgement are not inferred either way.

Under decision gv2xlumx, T800 attempted the **caveat-only** timing-caveats-message.txt addendum via the documented discovery/session and `/api/send` protocol, without duplicating F1/F2 repair instructions. It failed before session acquisition at http://127.0.0.1:7820/ with **URLError `<urlopen error [Errno 111] Connection refused>`** (timing-caveats-delivery.txt). No POST could be completed, no successful caveat delivery is claimed, and no alternate route was attempted. This retained refusal is reported to ORCH as the authorized fallback. Accepted F1/F2 routing remains valid separately; no new recipient acknowledgement is asserted.

**T800 scope remaining:** no further independent assessment, implementation, root-cause investigation, rerun or landing action remains assigned to T800. Recording the classifications, making the authorized caveat-only delivery attempt, retaining its failure and reporting that exact receipt gap completes the requested reporting obligation under the permitted fallback. Actual caveat receipt remains **unverified**, rather than falsely marked delivered or treated as an unfinished implementation task for T800. ORCH has the addendum and refusal record for its existing coordination role. The completed review remains **CONCERNS at 782357ecc19343116ac610001713daec09722d39**, with the original e56047e head superseded, and no go-ahead.



## Decision nqjuzp6k — instrumented browser initiating-exception rerun

Ran the unchanged `tests/browser/test_ui_e2e.py::test_board` at 782357ecc19343116ac610001713daec09722d39, using its original temporary BOARD_DATA/ephemeral HTTP server fixture. No implementation, static asset, browser-test source, threshold or assertion changes. Command and complete output are retained under browser-origin/README.md and browser-origin/pytest.txt:

```
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/782357e/browser-origin/captures /tmp/t800-review-venv/bin/python -I review/T800/782357e/browser-origin/run.py
```

Source quotations: `tests/browser/test_ui_e2e.py:403: page.set_default_timeout(6000)`; `:456: except Exception:`; `:458: page.screenshot(path=OUT / f"failure-{sample}.png", full_page=True)`. The observer fsyncs the active original exception/traceback when the test enters :457, before the screenshot handler at :458, and separately records any secondary screenshot exception. It preserves the real browser/server flow. A separate explicitly synthetic self-check verifies original-then-secondary capture order without inducing failure in the actual browser test; it is not runtime-failure evidence.

**Actual result: 1 passed in 37.60s**, zero initiating exceptions, zero screenshot-handler exceptions. Cold samples 3079.2 / 2054.7 / 1564.2ms (median 2054.7ms); warm stats 52.2ms. This run never entered the exception handler, so no initiating exception existed to capture. The old missing exception cannot be reconstructed from a passing rerun. Trace observation adds some Python overhead; this is a diagnostic trial, not broad performance certification.

**Classification: no reproduced failure and no new finding. VL2 remains a verification limitation**, not a resolved original cause or a newly established implementation defect. Compare browser.txt (35 passed / 1 failed, 622.55s, screenshot timeout 6000ms at :458) and browser-recheck.txt (earlier standalone pass in 30.06s). Neither pass erases the failed broad run or proves concurrency caused it. **Neither original full suite is clean.** VL1 was not rerun by this browser-only instruction. Windows, controlled-response/live-model and opaque upstream-input limitations remain unchanged.

**Existing owners:** T793 retains implementation/PR validation; ORCH and the authorized landing owner assess readiness; T619/T798/T799 scopes are unchanged. No replacement task or duplicate fix. This additional diagnostic instruction is complete, with no pending implementation or root-cause work assigned to T800. No new finding requires /api/send delivery here, so no discovery, new Board message, alternate route or unsupported recipient-receipt claim was made. Earlier accepted F1/F2 routing and unverified caveat delivery remain separately evidenced.

PR state at completion differs from the original expectation: {"headRefOid": "2ce73e82b7b4bca7eeb6e5b7857afa85e4989f7c", "mergedAt": null, "state": "OPEN"}. This trial covers only 782357ecc19343116ac610001713daec09722d39, not any replacement head.

DONE: Independent assessment and authorized browser diagnostic complete; CONCERNS at 782357ecc19343116ac610001713daec09722d39.
LEFT: nothing
NEEDS YOU: nothing
GOAL REACHED: yes

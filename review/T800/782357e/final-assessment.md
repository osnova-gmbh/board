# T800 final assessment — evidence reconciliation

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

## Existing owners and delivery fallback

- **T793:** address/reconcile F1 and F2 in its existing implementation, preserve readable context or refuse lossy assessment, and validate Windows cleanup before claiming it verified. Retain the timing failures; do not describe the full local validation as clean.
- **ORCH:** use the retained findings and recorded delivery failure; any subsequent approval must account for these concerns and evidence limits. No replacement implementation or duplicate diagnosis task was created.
- **T619:** retains cross-engine receipt matching. **T798/T799:** retain their separate Windows symlink / long-worktree portability scopes; no duplicate fixes or unsupported baseline dismissal.
- **External Codex/tool-argument producer:** retains the unresolved effective-input representation boundary; no specific encoder attribution or new retry route is proposed.

The documented fallback is preserved **without another delivery attempt or route**: session acquisition at `http://127.0.0.1:7820/` failed with **URLError `<urlopen error [Errno 111] Connection refused>`**. Consequently T793 `/api/send` delivery and same-API ORCH reporting were inaccessible before a session could be obtained (delivery.txt). Findings remain retained; none was successfully delivered. No implementation changes, PR merge/publication or live Board reload.

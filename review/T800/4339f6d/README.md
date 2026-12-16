Decision5yf7db7k: observed new current PR head4339f6d91260e1d5fd89b79c25765c06ec3bffb2. Prior1ed93835 assessment and CI apply to older code; no silent carry-forward of full-suite certification. Actual delta inspected in permissions.py,steps.py,web.py and shared/new tests. Trial executes real subprocess gates, loopback HTTP handler, temporary SQLite persistence and payload serialization via unchanged assertions in repository tests. Engine replies alone controlled; no live model verdict claimed. No live Board or production interaction.

Commands:
```
/tmp/t800-review-venv/bin/python -I tests/test_readable_tool_boundary.py -v
/tmp/t800-review-venv/bin/python -I tests/test_approval_metadata_boundary.py -v
/tmp/t800-review-venv/bin/python -I tests/test_codex_gate.py -v
```

## Observed results

- Actual gate/HTTP approval boundary: **9 passed in10.216s** (gate-http.txt).
- Metadata/persistence boundary: **5 passed in2.006s** (metadata-persistence.txt).
- Real disk/subprocess gate/receipt compatibility: **35 passed** (receipts.txt includes measured duration).

These are observable process/network/disk trials, not mock-only source assertions. Fixtures launch the production pi_gate.py executable and bridge, ThreadingHTTPServer using production web.H, temporary BOARD_DATA/SQLite store; no captured opaque task or external model is executed. Narrow engine fixtures capture actual decision prompts and return synthetic deny. Resumed invalid records are written/read through the actual store, then production _decide is called and asserted to invoke no engine. Temporary workers/processes are joined/closed before cleanup.

New-path source quotations: board/permissions.py:362-370 denies `inputIncomplete`, names above200 and escaped JSON above16000. board/web.py:1151-1152 returns HTTP413 before take_request. board/steps.py:323 explicitly records `input={}, inputIncomplete=True, state="denied"` for invalid resumed evidence before engine entry at:332. Separate decision-prompt change at board/steps.py:34 `fence.json_lines("Tool name", req.get("tool"), marker)` fences metadata; :37 preserves generic argument JSON. The metadata test extracts both actual decision and second-look tool-name JSON and verifies injection sentinel absent outside fences.

Observed tests verify real HTTP413, no invalid card in SQLite or serialized SSE payload, 200/201 effective-name boundary, escaped-size refusal, bounded old file-bridge denial and resumed-record refusal before assessment. Retained F2 object validation continues through boundary tests. No new MUST FIX/SHOULD FIX found in this trial. Controlled responses establish enforcement/transport, not live model judgment; upstream opaque-input limitation remains unchanged.

**Trial verdict: PASS for exercised operational paths at4339f6d91260e1d5fd89b79c25765c06ec3bffb2.** This is not a new complete quality-review/full-suite verdict for changed code. The admitted full Windows and PR CI results belong to1ed93835, superseded by this application/prompt delta; they are not claimed as native or full-suite certification of4339f6d. Historical timing/cleanup causes remain documented limitations, not reproduced new findings. Existing owners T793 implementation/validation, T619 receipts, T798/T799/T803 their specific portability scopes, ORCH readiness. No implementation/live-state/settings/permission changes, merge or publication. No new finding requires dispatch; prior documented API refusal remains retained without retry/alternate route.

Remaining blocker to this requested real trial: none. Broader exact-new-head full validation is not established by this bounded operational trial and remains T793/landing validation evidence to assess; no speculative implementation fix is assigned to T800.

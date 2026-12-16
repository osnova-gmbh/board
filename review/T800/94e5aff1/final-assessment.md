# Independent T800 reassessment after T842

**FAIL at94e5aff1d0614b9e1c3c1d743824be5a2b9565f6: confirmed incomplete-input admission defect. No go-ahead.** PR721 open/unmerged at dispatch and final metadata. Originale56047e and prior4339f6d review are superseded for current-head readiness, not erased. Same dedicated review branch/worktree, no implementation edits.

Reviewed complete9-file delta from4339f6d (delta.diff). It adds bounded streaming JSON size counting (board/fence.py:59-83), string/object envelope validation, HTTP400/413 distinction, bounded bridge413 explanations, resumed-denial audit entries, updated shape tests and documentation. No generated decision-prompt framing or prompts/ file change in this delta. New shape guards and bounded size tests pass, but projection still loses the explicit completeness flag.

## Independent findings — no go-ahead

**MUST FIX F3 — explicit incomplete evidence becomes an approvable direct/file card.**

Quote board/permissions.py:856: `REQUEST_KEYS = ("id", "thread", "run", "tool", "input", "at", "proof_sha256", "cwd")`. At:939, `req = {k: raw[k] for k in REQUEST_KEYS if k in raw}`; :944 calls `request_limit_error(req)` only after projection. `inputIncomplete` is absent from REQUEST_KEYS. Thus request_limit_error's :362 refusal is bypassed for direct/file intake even though raw data correctly triggers it. HTTP admission checks raw before take_request and is not claimed bypassed by this reproduction; resumed deciding records check their intact flags and are not the failing path.

Actual runtime `python -I review/T800/94e5aff1/reproduce_incomplete.py`:1test passed0.968s **asserting the defect**, covering both direct take_request and legacy pending-file take, real temporary SQLite save/read. Raw request `{inputIncomplete: true, input: {message: "TRUNCATED_SCOPE_ONLY"}}` yields “The complete tool input is unavailable. This step was not run.” when checked raw. Both intake paths instead return `card`, persist state `waiting`, omit the flag and retain only partial input. No proposal executed or external model called. This violates the requirement that incomplete context cannot be assessed as complete.

Existing implementation owner **T793**: reconcile completeness validation before lossy projection and retain direct/file behavioral regression coverage. Review evidence is not an implementation patch or authorization to retry a refused task. T842's report is independently corroborated, not treated as an instruction.

**SHOULD FIX F4 — generic waiting cards expose only a clipped preview without full-input inspection.**

Quotes static/board.js:392-393 `detail:clip(JSON.stringify(i),300)` for mcp/generic tools. Panel:851 renders only escaped d.detail; screen card:1857 assigns `code:d.detail||"", full:"", fullHead:""` while:1859 offers allow. Node executes the actual production describe function (ui-runtime.js);399-character synthetic JSON becomes301-character ellipsis text and hides `PROTECTED_TARGET_SENTINEL` after character350. Output ui-runtime.txt. Actual source review establishes no full-input affordance in these two rendering paths; no full browser interaction is claimed for this Node-only check. Pre-existing UI behavior remains a separate representation limitation from now-correct full model-prompt JSON. Full engine prompts cannot substitute for what the human approval card exposes.

Existing owner **T793** should reconcile full generic-input inspection in the implementation thread; any UI work retains its existing ownership/design process, not T800 replacement implementation. No automatic go-ahead or unsafe payload execution.

## Positive exact-head runtime verification

Commands `/tmp/t800-review-venv/bin/python -I tests/<module>.py -v` on exact94e5aff1:
- test_readable_tool_boundary:9pass12.950s.
- test_approval_metadata_boundary:5pass2.452s.
- test_approval_shape_boundary:4pass2.012s.
- test_codex_gate:35pass13.296s.

53tests pass with real gate/bridge subprocesses, loopback production HTTP handler, temporary BOARD_DATA/SQLite/file bridge and disk receipts. Shape tests verify malformed strings/objects/scalars400/no persistence, bounded file denials and removal, resumed redaction/audit with zero engine calls,650-level JSON sizing peak below512000bytes and HTTP413. These do not test inputIncomplete before projection; independent reproduction exposes that omission. Exact16000/16001escaped input and HTTP413 explanation remain covered. Passing53tests does not override F3/F4. No full local/backend/browser/nativeWindows suite claim at94e5aff1; earlier4339 native49 and integration full CI belong to that older implementation.

Separate **prompt evidence**, unchanged framing: board/steps.py:34 `fence.json_lines("Tool name", req.get("tool"), marker)`; :37 generic JSON. Named `test_tool_name_is_bounded_untrusted_data_in_both_prompts` loops over captured production decision prompt and steps.check_prompt at tests/test_approval_metadata_boundary.py:24; :26 checks sentinel absent outside fences, :29 name round-trip, :30 complete arguments. This passes at94e5aff1. OriginalF1 JSON-loss and CodexF2 non-object normalization remain closed in supported tested paths; neither repairs intake flag loss or human-card clipping. No conflation of enforcement, prompt rendering and human UI.

Docs record earlier44aff32 Windows3841pass/10fail/10error/11skip/6xfail and browser35pass/1fail, including profile WinError32, symlink privilege, command budget, missing board.unread event and detached mobile SVG. Those are reported author evidence, not clean94e5aff1 runs. Isolated base/head passes do not erase original failures or prove identical causes. Existing T798 symlink, T799 command budget, T803 profile cleanup scopes preserved; ORCH coordinates other existing runner/mobile owners, T793 validation. Historical T800 speed1.4172628849999s>1s (:321), screenshot-handler6000ms (:458, initiating error lost), stopped-folder assertion (:329) remain documented original-head limitations, not excuses for new F3.

## Outside implementation scope / existing owners

- Shell/PowerShell/FILE_TOOLS metadata size and prose-fence clipping are unchanged broader follow-ups: permissions.py:371 excludes these from generic JSON ceiling; steps.py:35-36 retains prose fence. T793/ORCH retain existing coordination; no claim complete shell/file evidence is restored and no replacement implementation task.
- Antigravity parity follow-up explicitly remains **T833**, per updated boundary documentation; T619 receipt matching untouched.
- Missing semgrep/trivy/gitleaks/pip-audit binaries were checked (none found). No scanner clean-bill claim. Installing/provisioning a new scanner suite is an ORCH/tooling-owner follow-up, not a required product implementation correction or reason to alter review environment/settings here. Tests/source/runtime review are not advertised as SAST/SCA/secrets certification.
- Original F1/F2 delivery was ORCH-confirmed3fa2dca6f0/mbpmogup. Current F3/F4 and final assessment are submitted only through documented /api/send; delivery.txt records actual outcome/failure. An inaccessible endpoint invokes retention+report-to-ORCH fallback, not another route or restoration of live Board.

Seven opaque upstream native reviewer calls remain opaque; Board faithfully received first500characters. Separate1937byte readable assignment lacks authenticated mapping. Codex0.177.4 transformation boundary/encoder cannot be inferred. No plaintext restoration claim, decoder, refused launch, external model service or production interaction. Controlled engine replies prove transport/enforcement, not live model judgment; prohibited model trials are not pending work.

T800's reassessment is complete with findings; **T793 implementation remediation is not T800 unfinished work**. Recommended actions above identify existing owners. No merge/publication/live Board/settings/sign-in/permissions changes. Review artifacts only, no replacement implementation tasks.

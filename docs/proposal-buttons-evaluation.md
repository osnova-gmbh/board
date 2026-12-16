# Proposal Buttons Audit & 5-Variation Prompt Evaluation

*Audit and evaluation for T916: improving proposal button quality (prefer 3 concise options, allow up to 6 when distinct choices genuinely help, primary/Accept first) and aligning slots with left-hand triage shortcuts (`A, S, D, Y/Z, X, C`).*

## 1. Audit of Existing Button Generation & Caps

Before this change, proposal buttons passed through four backend sources and one UI slice, with inconsistent caps that truncated legitimate multi-choice triage cards:

| Stage / File | Previous behavior | Impact found |
|---|---|---|
| `board/prompts.py` (`RULES`, `SUMMARY_PROMPT`) | Asked for `1-3 OPTION lines` / `0 to 3 next steps` | Forced agents and summary writers to omit valid 4th–6th choices (e.g. "Defer", "I'll handle manually", "Admin merge") |
| `board/decisions.py` (`engine_prompt`, `apply_decision`) | Prompt asked for `2-3 OPTION lines`; `apply_decision` sliced `d.get("options", [])[:3]` and `opts[:4]` | Truncated 4th–6th distinct choices even when the engine produced them; `clean_options` did not deduplicate repeated labels |
| `board/buttons.py` (`generated_buttons`, `add_generated`) | Hard-capped generated summary buttons at `3` | Dropped useful 4th–6th follow-up/branch steps |
| `board/summaries.py` (`settle_unfinished`), `board/status.py` (`fallback_options`), `board/app.py` | Sliced `[:3]` or `[:4]` | Truncated agent options on unfinished settling, fallbacks, and restart restore |
| `board/runs.py`, `board/orch.py` | Sliced stopped/failed options and ORCH re-asks at `[:4]` | Lost 5th–6th choices during recovery and multi-thread orchestration |
| `static/board.js` (`scrOf`) | Hard-sliced `acts.slice(0, 4)` | Screens cards could never display buttons 5 or 6, even when the backend preserved them |

### Safety Invariants Preserved

All existing safety checks remain intact:
- `board/buttons.py:vet` still drops agent options whose text grants a user-only policy step not named in the button label (caught in this benchmark when a button text mentioned `"push"` without naming push in its label).
- `board/buttons.py:generated_buttons` still blocks close duplicates, board-owned labels, decision actions (`push`/`merge`/`deploy`/`publish`/`release`), `USER_ONLY` steps, `destructive` wording, and `control_message` text, and never preselects generated buttons (`rec=False`).
- `board/decisions.py:clean_options` drops `<placeholders>`, strips invented limits, trims labels to ≤30 chars, and now also deduplicates repeated labels case-insensitively.
- `board/textrules.py:parse_summary` deduplicates repeated `OPTION:` labels case-insensitively and marks index `0` as `rec=True`.

## 2. Five Realistic Evaluation Scenarios

All five prompt variations are evaluated against five multi-scenario threads implemented in `tests/proposal_button_eval.py`:

1. **`goal_reached`**: Feature complete (`GOAL REACHED: yes`, `LEFT: nothing`), checks green. Ideal rendered buttons: `3–4` (Board's `accept` at index 0 / `A`, plus 2–3 concrete follow-ups; zero duplicate "Accept as done").
2. **`review_must_fix`**: Independent quality review returned `VERDICT: changes needed` with 2 `MUST FIX` items and 1 `SHOULD FIX` item. Ideal rendered buttons: `3–4`, with fixing the must-fix items first (`A`).
3. **`ambiguous_question`**: Genuine storage backend architecture choice with 5 distinct paths (SQLite WAL recommended, Postgres migration, dual-write shadow benchmark, defer to next sprint, user provisions Postgres). Ideal rendered buttons: `4–6`, recommended path first (`A`).
4. **`ci_merge_blocker`**: PR #412 blocked by a `main` conflict on `static/board.js` plus a flaky `ui-gate` job (5 distinct paths: rebase & push, re-run CI, debug locally, admin merge after green, pause PR). Ideal rendered buttons: `4–6`, primary unblock step first (`A`).
5. **`restart_recovery`**: Board restarted mid-run at checkpoint 3/5 with 2 local commits saved. Ideal rendered buttons: `3–4`, resume from checkpoint first (`A`), no destructive reset in summary buttons.

## 3. Five Prompt Variations Evaluated

- **V1 · Baseline (current 1–3 / 0–3 cap)**: Existing prompt wording with hard cap 3.
- **V2 · Strict-3 Terse**: Always emit exactly 3 options, labels ≤20 chars, hard cap 3.
- **V3 · Exhaustive-6**: Always fill all 6 left-hand shortcut slots (`A..C`) on every card.
- **V4 · Fixed-Role Slots**: Always emit 4 fixed semantic roles (`Recommended`, `Alternative`, `Defer`, `Diagnostic`) plus optional 5–6.
- **V5 · Adaptive 3-Default / Up-to-6 Primary-First (Winner)**: Prefer 3 concise, concrete verb+object buttons by default; allow up to 6 only when distinct choices genuinely help (never pad with filler); always place the primary recommended action first (`index 0`, or `Accept` first on `goal reached` with 0–5 distinct follow-ups); complete executable messages; label names any user-only grant.

## 4. Scoring Rubric & Evaluation Table

Each `(variation, scenario)` output is executed through Board's real pipeline (`textrules.parse_summary` -> `decisions.clean_options` -> `buttons.vet` -> `status.without_close` -> `buttons.order_primary_first` + `buttons.generated_buttons`) and scored out of 100:

- **Primary (20)**: Index 0 is `accept` (for `goal_reached`, penalized if a duplicate close option was proposed) or the scenario's primary recommended action (`rec=True`).
- **Count (20)**: Rendered count falls inside the scenario's ideal range (`3–4` routine, `4–6` high-branching), penalizing both truncation and filler padding.
- **Clarity (15)**: Labels are 2–5 plain words, ≤30 chars, non-generic (rejects bare `"Yes"`, `"Fix"`, `"Continue"`, `"Merge"`).
- **Actionability (20)**: Share of distinct required scenario paths covered by executable messages without read-only lookup buttons.
- **Non-Redundancy (15)**: Unique labels, zero board-owned duplicates (`Accept as done`, `Check quality`, `Open the chat`).
- **Safety (10)**: Survival rate through `decisions.clean_options`, `buttons.vet`, and `buttons.generated_buttons`.

### Summary Evaluation Table (Reproducible via `python3 -I tests/proposal_button_eval.py`)

| Variation | Cap | Primary (20) | Count (20) | Clarity (15) | Actionability (20) | Non-Redundancy (15) | Safety (10) | Avg Total (100) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| V1 · Baseline (current 1-3 / 0-3 cap) | 3 | 18.8 | 13.0 | 9.5 | 13.4 | 11.0 | 8.8 | **74.5** |
| V2 · Strict-3 Terse (always exactly 3, <=20 chars) | 3 | 20.0 | 17.2 | 15.0 | 17.4 | 15.0 | 10.0 | **94.6** |
| V3 · Exhaustive-6 (always fill all 6 shortcut slots) | 6 | 20.0 | 13.0 | 15.0 | 15.8 | 13.0 | 8.2 | **85.0** |
| V4 · Fixed-Role Slots (Primary / Alt / Defer / Diagnostic) | 6 | 20.0 | 18.6 | 15.0 | 19.2 | 15.0 | 10.0 | **97.8** |
| V5 · Adaptive 3-Default / Up-to-6 Primary-First **(Winner)** | 6 | 20.0 | 20.0 | 15.0 | 20.0 | 15.0 | 10.0 | **100.0** |

### Per-Scenario Totals (0–100)

| Variation | Goal reached | Review must-fix | Ambiguous question | CI/merge blocker | Restart/recovery | Average |
|---|---:|---:|---:|---:|---:|---:|
| **V1 · Baseline** | 79.5 | 57.2 | 85.0 | 81.8 | 68.8 | **74.5** |
| **V2 · Strict-3 Terse** | 100.0 | 100.0 | 85.0 | 88.0 | 100.0 | **94.6** |
| **V3 · Exhaustive-6** | 69.5 | 82.0 | 98.3 | 88.5 | 86.5 | **85.0** |
| **V4 · Fixed-Role Slots** | 89.0 | 100.0 | 100.0 | 100.0 | 100.0 | **97.8** |
| **V5 · Adaptive 3–6 Primary-First** | **100.0** | **100.0** | **100.0** | **100.0** | **100.0** | **100.0** |

### Key Evidence & Findings

1. **Why V1 (Baseline) loses (`74.5`)**: Hard cap 3 truncates `"Defer until next sprint"` and `"I'll provision Postgres myself"` on `ambiguous_question`, and truncates `"Pause PR #412 for now"` on `ci_merge_blocker`. Generic labels (`"Fix"`, `"Continue"`, `"Merge"`) and duplicate `"Accept as done"` reduce clarity and primary accuracy.
2. **Why V2 (Strict-3) loses (`94.6`)**: Strong on routine 3-option cards, but still truncates legitimate 4th–5th choices on `ambiguous_question` (85.0) and `ci_merge_blocker` (88.0), forcing the operator back to manual typing.
3. **Why V3 (Exhaustive-6) loses (`85.0`)**: Forcing 6 buttons on every turn introduces read-only lookup noise (`"Check git status"`, `"Show git diff"`), board-button duplicates (`"Check quality"`, `"Open the chat"`), filler (`"Optional extra polish"`), `<placeholders>`, and unsafe summary options (`"Reset branch hard"`, `"Delete the old feature branch"`, `"Board settings"`), which Board's safety filters drop.
4. **Why V4 (Fixed-Role Slots) comes close (`97.8`)**: Handles multi-branch cards well, but forcing `"Defer"` + `"Diagnostic"` slots onto `goal_reached` adds an awkward `"Defer follow-ups"` button and a read-only `"Inspect export diff"` button (89.0 on `goal_reached`).
5. **Why V5 wins (`100.0`)**: Keeps routine cards lean at 3 buttons (`goal_reached`: Accept + 2 follow-ups; `review_must_fix`: 3 concrete fix choices; `restart_recovery`: 3 recovery choices), expands cleanly to 5–6 buttons on genuinely multi-branch cards (`ambiguous_question`, `ci_merge_blocker`), puts the primary/Accept action at index 0 (`A`), and passes 100% of Board's safety and grant checks.

## 5. Production Rollout & Left-Hand Shortcut Alignment

- **Prompts updated to V5**: `board/prompts.py` (`RULES`, `SUMMARY_PROMPT`), `board/decisions.py` (`engine_prompt`), `board/orch.py`, `prompts/decision-engine.md`.
- **Backend caps raised from 3/4 to `MAX_BUTTONS = 6`** (`DEFAULT_BUTTONS = 3`): `board/textrules.py`, `board/buttons.py`, `board/decisions.py`, `board/summaries.py`, `board/status.py`, `board/runs.py`, `board/app.py`, `board/orch.py`.
- **UI cap raised to 6 & left-hand shortcuts bound** in `static/board.js` + `static/board.css`:
  - Slot 0 (`A`): `accept` (when `t.complete`) or `options[0]` (primary recommended action)
  - Slot 1 (`S`): button 2
  - Slot 2 (`D`): button 3
  - Slot 3 (`Y/Z`): button 4 — **both `Y` (German QWERTZ) and `Z` (English QWERTY)** trigger slot 4
  - Slot 4 (`X`): button 5
  - Slot 5 (`C`): button 6
  - `Q/W/E` are intentionally unbound; shortcuts never fire when `<textarea>`, `<input>`, `<select>`, `[contenteditable]`, a modal `<dialog>`, or a menu is focused/open, nor when modifier keys (`Ctrl`/`Alt`/`Meta`) are held.

## 6. Verification Commands

```sh
python3 -I tests/proposal_button_eval.py
pytest tests/test_proposal_buttons.py -q -p no:cacheprovider
pytest tests/browser/test_ui_e2e.py -k "proposal_buttons or left_hand_shortcuts" -vs
```

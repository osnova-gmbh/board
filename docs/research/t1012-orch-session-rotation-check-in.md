# ORCH session rotation check-in (T1012)

Reviewed on 2026-12-22 UTC in the cloud checkout of `osnova-gmbh/board`.
The requested Friday–Monday window is provisionally 2026-12-18 through
2026-12-21; the original message supplied no dates or timezone.

## Result

The effect of a 100-turn reset is **unverified**. This checkout contains neither
the operating Board's ORCH logs nor its token ledger or effective settings.
The named setting, `orch_session_reset_turns`, is also absent from the source
and settings catalog reviewed here. There is no evidence to recommend a new
threshold or to claim the operating installation currently resets at 100 turns.
No runtime settings were changed.

## Evidence ledger

Source revision: `1599e7f50a386747eb17259dc1a3610baa72f004` (`origin/staging`).
The initial checkout was `718ef347f477b78a2aa02e2f950cb16fe2f47f5d` on `work`;
this report is on `docs/t1012-orch-rotation-check-in`, based on staging.
No live runtime URL or operating Board data was supplied in this environment.

| ID | Area | Expected evidence | Observed evidence | Conclusion |
| --- | --- | --- | --- | --- |
| R1 | Settings | Effective threshold and setting definition | No local `board-settings.json`; exact setting search in `board/`, `static/`, `tests/`, `docs/`, `prompts/` and `board-settings.example.json` found no match. `board/runsettings.py:109` onward lists Limits & Safety settings without this key. | Effective value and requested UI control unverified; possible installation/revision mismatch. |
| R2 | Runtime logs | ORCH turns, session IDs and reset boundaries for Fri–Mon | `BOARD_DATA` unset; checkout `data/` absent. `board/config.py:342` defaults data to the checkout's `data/` directory. `.gitignore` excludes data and effective settings. | Cannot count turns, confirm resets or assess continuity from runtime evidence. |
| R3 | Token usage | Per-run input, output and cache tokens around resets | `board/usage.py:3` documents `data/usage.jsonl` and backfill from logs/state/archive. None of that operating data is present. | No totals, before/after comparison or savings estimate available. |
| R4 | Continuity | Decisions, pending work and user feedback across reset boundaries | `board/orch.py:354` identifies engine/session; snapshot delivery is session-aware. `board/intake.py:588` accounts for a cost total changing after a reset. These support handling sessions, but do not establish automatic 100-turn rotation. | Source references to session resets do not prove the requested behavior occurred. |
| R5 | Tests and live UI | Behavioral proof on the operating installation | No runtime experiment or UI interaction performed. This change only records a source/data availability review. | Rotation behavior, settings persistence and live UI remain unverified. No observed runtime bug is asserted. |

Reproduce the availability review from the repository root:

```sh
git rev-parse HEAD
printenv BOARD_DATA
ls -d data board-settings.json
rg -n --max-columns 220 'orch_session_reset_turns' \
  board static tests docs prompts board-settings.example.json
rg -n 'BOARD_DATA|STATE_FILE|LOGS' board/config.py
sed -n '1,30p' board/usage.py
sed -n '109,130p' board/runsettings.py
sed -n '350,370p' board/orch.py
sed -n '588,601p' board/intake.py
```

Missing paths and a no-match search return nonzero exit codes. They indicate
missing evidence, not zero runtime activity or zero token usage. No files on
the user's PC were accessed. Git remote reads and GitHub PR reads succeeded
using the cloud environment's configured repository access.

## Check-in for the user

Since Friday, has resetting ORCH every 100 turns kept context lean while
preserving decisions and next steps, or have you seen forgotten context or
repeated questions? Would you keep 100, consider a lower threshold because
context grows too large before reset, or consider a higher threshold because
resets interrupt continuity?

Leave the operating value unchanged pending that feedback and runtime evidence.
Before suggesting a number, verify the operating build actually implements the
setting and review a sanitized export of its effective setting, ORCH session/reset
metadata and per-run usage for the agreed window. Compare input/cache/output
usage per turn within each engine/model, identify resets and inspect the turns
immediately before and after each for retained decisions and pending work.
Cumulative conversation cost must not be summed as per-run spend
(`board/usage.py` documents this distinction). User feedback and reset frequency
are needed alongside token totals; total tokens alone cannot establish continuity
or savings caused by rotation.

## Verification

`uv sync --locked` completed. `uv run python -I scripts/pre_pr_check.py --base
origin/staging` passed for this documentation-only change: no static checks or
affected pytest files were selected. This verifies the change's repository gate,
not the operating ORCH behavior.

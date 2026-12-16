# T800 replacement review — 3d7d34599ad4e707eea7b355d763ceac8ebbfedb

Head confirmed OPEN/unmerged through current GitHub metadata. Same dedicated worktree/branch, history-preserving merge; prior verdicts preserved. Read full 2ce73e8..3d7d345 delta: non-object Codex input now explicitly denied before all tool branches; docs/test additions correspond. JSON framing and decision prompts are unchanged. No implementation or live-state edits by T800.

Verification in progress: real gate/HTTP checks of new shape guard and valid empty-object controls, retained F1 framing, both prompt builders, SQLite persistence, escaped limits, receipts and worker cleanup. No broad suite rerun is claimed for this head; prior full Linux results apply to 2ce73e8 only.

Six independent gate/HTTP tests passed; the pushed nine-test boundary suite passed. F2 no longer invents {} from malformed arguments: 36 combinations of array/scalar/null/JSON-string input and generic/pass/shell/patch tools deny explicitly before a request, engine or receipt. Actual {} remains supported: harmless update_plan passes, generic {} reaches normal controlled denial and persisted request/prompt evidence. A separate missing-input test also denies absent tool_input for generic and harmless tools. Framing/marker preservation, rendered limits, HTTP retry identity and actual SQLite persistence remain passing.

Completed assessment: see final-assessment.md. F1/F2 close in tested paths at this exact head; CONCERNS are explicit Windows/historical/broad-run verification limits, not new implementation findings. No new API delivery is required; the documented connection-refused fallback is retained for ORCH with no alternate route. No implementation or live-state edits, merge or publication.

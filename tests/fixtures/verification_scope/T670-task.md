Conduct a thorough **read-only** audit of token, spend, and cap tracking for Codex (local + cloud) and Antigravity/Gemini (local + cloud) in `osnova-gmbh/board`.

Inspect:
- `board/usage.py`, `board/limits.py`, `board/stats.py`, `board/runs.py`, `board/engines/`
- `codex_runner.py`, `codex_cloud_runner.py`, `antigravity_cloud_runner.py`, and any other runner/stream event parsers.

Answer with concrete file:line citations and exact event schemas:
1. **Codex local & Codex Cloud:** Which stream events (e.g. `turn.completed`, `usage`, cached input tokens, reasoning tokens, model slug) are emitted today vs. actually parsed by `board/usage.py`? What is currently dropped or zeroed out?
2. **Antigravity local & Antigravity Cloud:** What token/model/usage fields does `agy` ACP / transcript JSONL emit, and does `board/usage.py` / `antigravity_cloud_runner.py` record them at all?
3. **Estimated Spend & Subscription vs. Pay-Per-Token:** How are USD estimates computed for subscription engines (Claude, Codex, Antigravity) vs. metered engines (Pi), and how does `board/limits.py` (`cost_caps_usd`) enforce (or fail to enforce!) caps per engine?
4. **Stats & Settings Parity:** What exact API fields should `/api/usage` and `/api/stats` expose so both `Settings -> Limits & Safety` and the `Stats` page show identical, accurate Measured Tokens, Estimated Spend, and Subscription vs. Metered status?
5. **Implementation Blueprint:** Provide a concrete, file-by-file implementation spec for the deferred follow-up thread to fix all gaps cleanly with real stream-replay tests.

Do NOT modify repository files (read-only audit). End with clear recommended actions.

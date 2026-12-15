# Working on Board

Claude, Codex, Antigravity and Pi should follow these rules.

- Start at `server.py`. Keep new application modules flat in `board/`. Only introduce subpackages when explicitly specified. Browser assets live in `static/`, agent instructions in `prompts/`.
- Keep the UI minimal. Never add unrequested chrome, buttons or banners. Exercise real interactions with Playwright in `tests/browser/`. Performance and scale assertions belong in `tests/browser/test_ui_e2e.py`.
- Test observable behavior through HTTP, disk, browser or real function calls. Isolate test state with a temporary `BOARD_DATA`. Avoid source greps and mocking the entire flow. Never silently skip a failure.
- Release `store.lock` before subprocess or network I/O. Use `["git", *config.GIT_SAFE, ...]` for Git commands. Keep review engines read-only. Sanitize untrusted external text with `board/fence.py` before it enters prompts.
- See [merge queue setup and red-main recovery](docs/merge-queue.md) before changing how PRs land.
- Run these checks locally before pushing. Install Playwright and its Chromium browser for the browser suite.

```sh
ruff check .
mypy
node --check static/board.js
python -I scripts/check_encoding.py
BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py
pytest tests --ignore=tests/browser -q -p no:cacheprovider
pytest tests/browser/ -vs
```

## Project-Local Skills

Agents MUST load these skills automatically when their triggers apply; do not wait
for the user to name them. Read the linked SKILL.md before starting that work.

- [design-board](.agents/skills/design-board/SKILL.md): any design or significant
  change to a UI view, modal, tab, navigation or interaction. Complete three SVG
  and interactive HTML options and wait for owner selection before production UI edits.
- [recover-board](.agents/skills/recover-board/SKILL.md): emergency recovery or
  periodic full-stack health sweeps; routes the four phases end to end.
- [audit-board](.agents/skills/audit-board/SKILL.md): standalone evidence-based
  settings, backend/runners, test-authenticity or live UI audit.
- [plan-board-recovery](.agents/skills/plan-board-recovery/SKILL.md): rollback
  anchors, severity triage and conflict-free cloud recovery wave planning.
- [execute-board-recovery](.agents/skills/execute-board-recovery/SKILL.md):
  cloud recovery dispatch, supervision, behavioral testing and PR landing.
- [verify-board-live](.agents/skills/verify-board-live/SKILL.md): real-instance
  end-to-end UAT, desktop/mobile captures and video, visual critique and API,
  restart and queue verification.
- [dispatch-from-board](.agents/skills/dispatch-from-board/SKILL.md): dispatch,
  dispatch from board, dispatch through board, or send to board via direct local
  or remote Board HTTP API (`POST /api/threads/new`, `GET /api/state`, `POST /api/send`).

Children run independently when only their phase is requested. Recovery UI work
also loads design-board and respects its owner-selection gate.

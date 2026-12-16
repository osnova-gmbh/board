# Working on Board

Claude, Codex, Antigravity and Pi should follow these rules.

- Start at `server.py`. Keep new application modules flat in `board/`. Only introduce subpackages when explicitly specified. Browser assets live in `static/`, agent instructions in `prompts/`.
- Keep the UI minimal (no unrequested chrome, buttons or banners). Exercise Playwright in `tests/browser/`, put scale assertions and new-tab/view `capture(...)` calls in `tests/browser/test_ui_e2e.py`, and directly inspect rendered desktop/phone screenshots with your own vision before reporting any UI work complete—never rely solely on DOM checks or text summaries.
- Test observable behavior via live HTTP, disk, real processes or Playwright (including concurrency/steering when touching runner/orchestrator paths). Name tests by domain, never ticket IDs (`test_t...`), isolate state with temporary `BOARD_DATA`, avoid full mocks or skipped failures, and confirm with observed evidence.
- Release `store.lock` before subprocess or network I/O. Use `["git", *config.GIT_SAFE, ...]` for Git commands. Keep review engines read-only. Sanitize untrusted external text with `board/fence.py` before it enters prompts.
- Formulate dispatch prompts using [issue-template](~/.agents/skills/issue-template/SKILL.md).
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

## Board Skills Marketplace

Install from [board-skills](board-skills/README.md) via Claude/Codex/Cursor
plugin marketplace or `npx skills add ./board-skills/plugins/board/skills -s '*'`.
Never add skills under repo-root `.agents/skills/`.

Load automatically when triggers apply; read the linked `SKILL.md` first:

- [design-board](board-skills/plugins/board/skills/design-board/SKILL.md): UI
  changes; three SVG/HTML options and owner selection before production edits.
- [recover-board](board-skills/plugins/board/skills/recover-board/SKILL.md):
  end-to-end emergency recovery or full-stack health sweeps.
- [audit-board](board-skills/plugins/board/skills/audit-board/SKILL.md):
  evidence-based settings, backend, test-authenticity or live UI audit.
- [plan-board-recovery](board-skills/plugins/board/skills/plan-board-recovery/SKILL.md):
  rollback anchors, severity triage and conflict-free cloud waves.
- [execute-board-recovery](board-skills/plugins/board/skills/execute-board-recovery/SKILL.md):
  cloud-only recovery execution, behavioral tests and PR landing.
- [verify-board-live](board-skills/plugins/board/skills/verify-board-live/SKILL.md):
  live Playwright UAT, video, vision critique and API/restart/queue checks.
- [dispatch-from-board](board-skills/plugins/board/skills/dispatch-from-board/SKILL.md):
  discover remote/local Board and dispatch or follow up on cloud threads.

Children run independently; recovery UI work still follows `design-board`.

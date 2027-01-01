# Working on Board

Claude, Codex, Antigravity and Pi follow these rules.

- Start at `server.py` (it runs `board/core/server.py`). Keep new modules flat in `board/` unless told; `board/core/` holds app, cli, config, payload, quiet, server and web. Browser assets: `static/`; prompts: `prompts/`.
- Keep UI minimal. Exercise Playwright in `tests/browser/` (scale checks and `capture(...)` in `tests/browser/test_ui_e2e.py`) and inspect rendered screenshots when touching UI; never rely on DOM checks alone.
- Test real behavior (live HTTP, disk, real processes, Playwright, concurrency/steering); confirm with observed evidence. Name tests by domain, never ticket IDs (`test_t...`), isolate `BOARD_DATA`, avoid mocks.
- Release `store.lock` before subprocess or network I/O. Use `["git", *config.GIT_SAFE, ...]` for Git. Keep reviews read-only. Sanitize untrusted input with `board/fence.py`.
- Dispatch with the local `issue-template` skill. Require independent review for `large`/`hierarchical` tiers. See [docs/merge-queue.md](docs/merge-queue.md) before altering merges.
- Enable `.githooks` and run `scripts/pre_pr_check.py` before pushing/PRs; run sibling Main (`7820`, `manual`) and Staging (`../board-staging`, `7821`, `auto`) via [scripts/board_env.py](scripts/board_env.py) (no hardcoded paths).
- Windows fixes in Linux cloud VMs: pass lint/mypy/Linux tests, push, emit `stop`; local Staging (`../board-staging`) verifies Windows tests before PRs.

- Public repos: no attribution lines (`Co-Authored-By:`, `Claude-Session:`, generated-by footers) in commits or PR text; no provider, server, host or location names; the adapter in `deploy/vps/` is the one exception.
- Run locally through `.venv`: `uv sync`, then `uv run …`. New dependencies go in `pyproject.toml` and `uv.lock`.

```sh
uv sync
git config core.hooksPath .githooks
uv run python -I scripts/pre_pr_check.py
uv run pytest tests/browser/ -vs
```

## Board Skills Marketplace

Install from [board-skills](board-skills/README.md) via Claude/Codex/Cursor
marketplace or `npx skills add ./board-skills/plugins/board/skills -s '*'`.
Never add skills under repo-root `.agents/skills/`.

Load when triggers apply; read the linked `SKILL.md` first:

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

Children run independently; recovery UI work follows `design-board`.

# Working on Board

Claude, Codex, Antigravity and Pi should follow these rules.

- Start at `server.py`. Keep new modules flat in `board/` unless told otherwise. Browser assets live in `static/`, prompts in `prompts/`.
- Keep UI minimal. Exercise Playwright in `tests/browser/` (scale checks and `capture(...)` in `tests/browser/test_ui_e2e.py`) and inspect rendered screenshots whenever touching UI or UI-capable repos—never rely solely on DOM checks.
- Test real behavior (live HTTP, disk, real processes, Playwright, concurrency/steering) and confirm with observed evidence. Name tests by domain, never ticket IDs (`test_t...`), isolate `BOARD_DATA`, avoid mocks.
- Release `store.lock` before subprocess or network I/O. Use `["git", *config.GIT_SAFE, ...]` for Git. Keep reviews read-only. Sanitize untrusted input with `board/fence.py`.
- Dispatch with [issue-template](~/.agents/skills/issue-template/SKILL.md). Require independent review for `large`/`hierarchical` tiers. See [docs/merge-queue.md](docs/merge-queue.md) before altering merges.
- Enable `.githooks` and run `scripts/pre_pr_check.py` before pushing/PRs; run sibling Main (`7820`, `manual`) and Staging (`../board-staging`, `7821`, `auto`) via [scripts/board_env.py](scripts/board_env.py) (no hardcoded user paths).
- Windows fixes in Linux cloud VMs: pass lint/mypy/Linux tests, push branch and emit `stop` so a local Staging (`../board-staging`) helper verifies Windows tests before PRs.

- Public repos: commits and PR text carry no attribution lines (`Co-Authored-By:`, `Claude-Session:`, generated-by footers).
- Public repositories carry no provider, server, host or location names (no VPS provider, machine names, region or data-centre codes); the provider adapter in `deploy/vps/` is the one exception.
- Run everything local through `.venv`: `uv sync`, then `uv run …`. New dependencies go in `pyproject.toml` and `uv.lock`.

```sh
uv sync
git config core.hooksPath .githooks
uv run python -I scripts/pre_pr_check.py
uv run pytest tests/browser/ -vs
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

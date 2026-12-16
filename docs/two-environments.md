# Two Environments: Main vs Staging

Run a stable daily **Main** Board alongside an isolated **Staging** Board for recent merges, local branches, and uncommitted UI/backend edits.

## Layout

| Environment | Directory | Port | `BOARD_DATA` | `self_update` | Browser |
|---|---|---|---|---|---|
| **Main** | `C:\ai\_experiments\board` | `7820` | `C:\ai\_experiments\board\data` | `manual` | Opens on start |
| **Staging** | `C:\ai\_experiments\board-staging` | `7821` | `C:\ai\_experiments\board-staging\data` | `auto` | `BOARD_NO_BROWSER=1` |

Each environment keeps its own `.env`, `data/` (`board.db`, `logs/`, `pending/`, `decisions/`), `board-settings.json`, `authority.md`, and `policy.json`. Because session cookies are scoped by port (`board_session_7820` vs `board_session_7821`), both pages can stay open in the same browser without signing each other out.

## Setup Staging

From your Main Board checkout (`C:\ai\_experiments\board`):

```sh
python -I scripts/board_env.py init-staging ../board-staging --source-dir . --port 7821
```

On Windows with explicit paths:

```cmd
python -I scripts\board_env.py init-staging C:\ai\_experiments\board-staging --source-dir C:\ai\_experiments\board --port 7821
```

Staging `.env` sets:
- `BOARD_PORT=7821`
- `BOARD_DATA=<staging>/data`
- `BOARD_SETTINGS=<staging>/board-settings.json`
- `BOARD_AUTHORITY=<staging>/authority.md`
- `BOARD_POLICY=<staging>/policy.json`
- `BOARD_NO_BROWSER=1`
- `BOARD_PAGE_FROM_DISK=1` (uncommitted `static/*` edits reload directly from disk)
- `BOARD_SELF_UPDATE=1` (with `self_update.mode="auto"` in staging `board-settings.json`)

## Health Endpoint (`GET /api/health`)

Both Main and Staging expose `GET /api/health` on loopback without a session cookie (and in canary mode) while still enforcing `Host` checks and remote mobile authentication. It returns non-sensitive runtime and checkout metadata (`ok`, `port`, `dataDir`, `running`, `folder`, `branch`, `dirty`, `selfUpdateMode`, `selfUpdateState`, `saveProblem`, `pageFromDisk`, `canary`).

## Daily Commands

- **Start staging:** `scripts\start-staging.cmd` (or `python -I scripts/board_env.py start --dir ../board-staging`)
- **Check health:** `curl -s http://127.0.0.1:7821/api/health` (or `python -I scripts/board_env.py status --dir ../board-staging`)
- **Pull latest `origin/main` into staging:** `scripts\update-staging.cmd`
- **Test a local/PR branch in staging:** `python -I scripts/board_env.py update-staging --dir ../board-staging --ref <branch> --restart`
- **Stop staging:** `python -I scripts/board_env.py stop --dir ../board-staging`
- **Promote verified commit to Main:** `scripts\promote-to-main.cmd` (fast-forwards `main` only when clean and on `origin/main`, then schedules an idle-aware restart via `scripts/restart-when-idle.ps1` on Windows).

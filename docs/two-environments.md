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

## Cloud-to-Staging Windows Verification Helper

Linux cloud runs cannot execute Windows-only checks (Win32 APIs, ACLs, restart scripts, `scripts/board_env.py`, `*.cmd`/`*.ps1`). Configure `windows_staging_verify` in `board-settings.json` (or `BOARD_STAGING_DIR`) pointing at your isolated staging checkout (never Main):

```json
"windows_staging_verify": {
  "enabled": true,
  "staging_dir": "C:\\ai\\_experiments\\board-staging",
  "auto_trigger": true,
  "require_pass_for_merge": true,
  "timeout_s": 300,
  "max_tests": 12
}
```

When a cloud branch modifies Windows-specific paths/code or emits:

```text
WINDOWS VERIFY REQUEST: osnova-gmbh/board@<feature-branch> <40-char-sha>
```

Board fetches the feature branch and main through temporary private refs in staging, checks out a clean detached worktree (`git worktree add --detach`) without mutating Main or staging's checked-out branch, runs bounded targeted/smoke pytest with temporary `BOARD_DATA`, removes the detached worktree, and sends a structured `WINDOWS VERIFY RECEIPT` (PASS/FAIL) back to the originating cloud thread. Use a dedicated low-privilege Windows account or disposable VM for trusted branches. A worktree and scrubbed environment isolate checkout state but pytest still executes branch code with the account’s filesystem and network permissions. Status and manual triggers are also available at `GET/POST /api/threads/win-verify`.

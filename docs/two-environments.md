# Two Environments: Main vs Staging

Run a stable daily **Main** Board alongside an isolated **Staging** Board for recent merges, local branches, and uncommitted UI/backend edits.

## Layout

| Environment | Directory | Branch | Port | `BOARD_DATA` | `self_update` | Browser |
|---|---|---|---|---|---|---|
| **Main** | `C:\ai\_experiments\board` | `main` (`origin/main`) | `7820` | `C:\ai\_experiments\board\data` | `manual` (`branch: "main"`) | Opens on start |
| **Staging** | `C:\ai\_experiments\board-staging` | `staging` (`origin/staging`) | `7821` | `C:\ai\_experiments\board-staging\data` | `auto` (`branch: "staging"`) | `BOARD_NO_BROWSER=1` |

Each environment keeps its own `.env`, `data/` (`board.db`, `logs/`, `pending/`, `decisions/`), `board-settings.json`, `authority.md`, and `policy.json`. Because session cookies are scoped by port (`board_session_7820` vs `board_session_7821`), both pages can stay open in the same browser without signing each other out.

## Branch Flow (`staging` -> `main`)

1. Feature and fix PRs open against `staging` (`gh pr create --base staging`) by default when `origin/staging` exists on `osnova-gmbh/board` (or when configured via `merge_queue.target_branches` in `board-settings.json`).
2. Green PRs into unprotected `staging` merge directly without hitting `main`'s Trunk/admin bottlenecks. `.github/workflows/checks.yml` runs required checks on `pull_request` and `push` for both `staging` and `main`.
3. `board-staging` (checked out on `staging`, `self_update.mode="auto"`, `self_update.branch="staging"`) automatically pulls green commits from `origin/staging`.
4. `main` stays gated for explicit `staging` -> `main` promotion PRs through Trunk. Once promoted to `origin/main`, Main pulls that verified commit via `promote`.

## Where Threads Work

A checkout a Board runs from is never a thread's work place: an agent that switches its branch or edits its files changes the code that Board loads at its next restart.

- Threads run in the cloud by default (`default_where`), in a clone of their own. This includes the fix threads Board makes by itself, such as the one for a red nightly check.
- A local thread whose folder is Main's or Staging's checkout gets its own checkout before its first run: `<staging>/.worktrees/<thread>` on a new branch `board/<thread>` from the pull request target (`origin/staging`). With no Staging checkout it is made under Board's own folder. Board tells the thread where that checkout is; the thread does not make one itself. This needs no setting (`local_worktree` only adds the same isolation for other repositories).
- The Staging checkout is the configured one (`windows_staging_verify.staging_dir` or `BOARD_STAGING_DIR`), else the sibling `<main folder>-staging`. It counts only as a separate checkout of the same repository.
- A thread that has already worked in a Board folder stays there: its agent's conversation is tied to the folder it started in. Move such work by starting a new thread.

Main's checkout changes only through a release; Staging's own checkout only through its updater.

## Setup Staging

From your Main Board checkout (`C:\ai\_experiments\board`):

```sh
python -I scripts/board_env.py init-staging ../board-staging --source-dir . --port 7821
```

On Windows with explicit paths:

```cmd
python -I scripts\board_env.py init-staging C:\ai\_experiments\board-staging --source-dir C:\ai\_experiments\board --port 7821
```

`init-staging` clones `--branch staging` by default (pass `--branch <name>` to override) and writes staging `.env` + `board-settings.json`:
- `BOARD_PORT=7821`
- `BOARD_DATA=<staging>/data`
- `BOARD_SETTINGS=<staging>/board-settings.json`
- `BOARD_AUTHORITY=<staging>/authority.md`
- `BOARD_POLICY=<staging>/policy.json`
- `BOARD_NO_BROWSER=1`
- `BOARD_PAGE_FROM_DISK=1` (uncommitted `static/*` edits reload directly from disk)
- `BOARD_SELF_UPDATE=1` (with `self_update: {"mode": "auto", "branch": "staging"}` in staging `board-settings.json`)

## Health Endpoint (`GET /api/health`)

Both Main and Staging expose `GET /api/health` on loopback without a session cookie (and in canary mode) while still enforcing `Host` checks and remote mobile authentication. It returns non-sensitive runtime and checkout metadata (`ok`, `port`, `dataDir`, `running`, `folder`, `branch`, `dirty`, `selfUpdateMode`, `selfUpdateBranch`, `selfUpdateState`, `saveProblem`, `pageFromDisk`, `canary`).

## Daily Commands

- **Start staging:** `scripts\start-staging.cmd` (or `python -I scripts/board_env.py start --dir ../board-staging`)
- **Check health:** `curl -s http://127.0.0.1:7821/api/health` (or `python -I scripts/board_env.py status --dir ../board-staging`)
- **Pull latest `origin/staging` into staging:** `scripts\update-staging.cmd`
- **Test a local/PR branch in staging:** `python -I scripts/board_env.py update-staging --dir ../board-staging --ref <branch> --restart`
- **Stop staging:** `python -I scripts/board_env.py stop --dir ../board-staging`
- **Promote verified commit to Main:** `scripts\promote-to-main.cmd` (verifies the staging commit is already merged onto `origin/main` via a `staging -> main` promotion PR through Trunk, fast-forwards clean `main`, and schedules an idle-aware restart via `scripts/restart-when-idle.ps1` on Windows).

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

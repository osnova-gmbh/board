# Board's AppData layout

Board's mutable state (the database, runtime copies, archives, usage logs) and the user's private context used to
live in `data/` inside the Git checkout. That mixed private, fast-changing files into a source tree that agents
edit, fetch, reset and clean. This page compares how other agent tools keep their state, then specifies where Board
keeps its own. The code is `board/appdata.py`; `board/config.py` exposes the folders as `DATA`, `CONTEXT_DIR`,
`PROFILES_DIR` and `THREADS_DIR`.

## How other agent tools organise their state

What follows is what these tools did in their public releases around the end of 2026. Treat it as background, not
as a contract: they change their layouts between versions.

| Tool | Root | Sessions / threads | Strength | Weakness |
|---|---|---|---|---|
| Codex CLI | `~/.codex` (`CODEX_HOME` overrides) | `sessions/YYYY/MM/DD/rollout-<timestamp>-<uuid>.jsonl`, plus `history.jsonl`, `config.toml`, `auth.json`, `log/` | finding "what ran on Tuesday" is a directory listing; old days archive or prune as whole folders | a session that spans midnight or is resumed days later lives under the day it started; finding one session by id means walking the date tree |
| Antigravity | `~/.gemini/antigravity` | one folder or file per conversation UUID (for example `brain/<uuid>/` with the plan, task list and walkthrough artifacts, and `conversations/<uuid>.*`) | a conversation's path never changes, so links to its artifacts stay valid; lookup by id is one path join | no date structure: "last week's work" means reading every folder's timestamps |
| Claude Code | `~/.claude` (`CLAUDE_CONFIG_DIR` overrides), plus `~/.claude.json` | `projects/<escaped project path>/<session-uuid>.jsonl`, alongside `settings.json`, `todos/`, `shell-snapshots/` | grouping by project matches how people look for a session; session ids are stable | the project key is a mangled absolute path, so moving a checkout orphans its history; no date index |

Two lessons carry over. Date buckets make time queries cheap but make ids expensive and move nothing once written.
UUID folders make ids cheap and stable but need an index for time. Board wants both: a thread's artifacts must keep
one address for their whole life (cards, prompts and other threads link to them), and the page and scripts ask
"what ran between these days".

## Board's layout

The root is per user:

| System | Root |
|---|---|
| Linux, macOS | `~/.board/` |
| Windows | `%APPDATA%\board\` (the roaming profile folder; `<home>\AppData\Roaming\board\` when `APPDATA` is unset) |
| Any | `BOARD_APPDATA` names another root |

```
<root>/
  layout.json          marks this root as the hybrid layout; after a migration it also says where the data came from
  data/                the data folder (config.DATA)
    board.db           the board's SQLite state
    runtime/           the hook and bridge copies runs start from
    archive/           closed threads
    usage.jsonl        token usage ledger
    ...                logs, locks and the other files the board kept in data/ before
  context/             the private context layer (config.CONTEXT_DIR, board/context_layer.py)
    index.md           where things are: machines, repositories, vault folders
    master-profile.md  the owner's standing profile
  profiles/            capability profiles and custom presets (config.PROFILES_DIR)
  threads/             thread artifacts (config.THREADS_DIR)
    <thread id>/       one folder per thread, named by its UUID or board id, never renamed
    by-date.json       {"YYYY-MM-DD": [thread ids]}: the date index
```

### Threads: stable folders plus a date index

`appdata.record_thread(THREADS_DIR, tid, when)` creates `threads/<tid>/` and adds the id under its UTC day in
`by-date.json` (idempotent, written atomically with a temp file and `os.replace`). `appdata.threads_between(start,
end)` answers a date range with one small file read. If the index is lost or edited by hand,
`appdata.rebuild_date_index` rebuilds it from the folders' modification times. A thread id must be one path segment:
ids holding `/`, `\`, `:` or `..` are refused, so no id can point outside `threads/`.

A JSON index is enough at the size Board reaches (thousands of threads, a few hundred kilobytes). If it ever grows
past that, the same records belong in a `thread_days(day, tid)` table in `board.db`; the folder layout does not change.

### `BOARD_DATA` stays exactly as it was

- `BOARD_DATA` set: that folder is the data folder and its context lives at `<BOARD_DATA>/context`. This is the
  flat layout the systemd units in `deploy/linux/` (used by the VPS in `deploy/vps/`) and every test use. Nothing
  is copied and no AppData root is created.
- The one extension: a `BOARD_DATA` that points at `<root>/data` of a folder holding `layout.json` is read as the
  hybrid layout. `server.py` exports `BOARD_DATA` that way once the hybrid layout is in use, so hooks, the bridge,
  restarts and scripts started by the board find the same `context/`, `profiles/` and `threads/` folders.
- A packaged (wheel) install without `BOARD_DATA` keeps its folder (`%LOCALAPPDATA%\board`, or
  `$XDG_DATA_HOME/board`); it never lived in a checkout, so there is nothing to move.
- `BOARD_CONTEXT_INDEX` and the `context_index` setting still name another index file.

## First run and migration

`server.py` calls `appdata.prepare(<checkout>)` before any module reads `config.DATA`. For a checkout without
`BOARD_DATA`:

1. If the root already holds `layout.json`, use it. Nothing is copied again, even if the legacy folder changed.
2. If `<checkout>/data` does not exist or is empty, create the root's folders and `layout.json`, and use them.
3. Otherwise copy the legacy folder, but only when it is safe:
   - a board still holding the legacy `data/board.lock`: skip, keep using the legacy folder, try again at the next
     start;
   - the root's `data/` already holds files: skip, so nothing is ever merged into data someone else put there;
   - SQLite databases are copied with SQLite's backup API (committed rows still in the WAL are included) and checked
     with `PRAGMA integrity_check`; every other file is copied with its timestamps and its size is checked;
   - `context/`, `profiles/` and `threads/` go to their own folders in the root; everything else goes to `data/`;
   - `board.lock`, WAL/SHM sidecars and symlinks are not copied.
4. Only after every file has been copied and checked is `layout.json` written, with `migrated_from`. Until then the
   board keeps using the legacy folder, so an interrupted copy is simply retried.
5. The legacy folder is never deleted or changed. It gets one extra file, `MOVED_TO_APPDATA.txt`, saying where
   the data went and that the folder may be removed once the board works from the new one.

To stay on the legacy folder, set `BOARD_DATA=<checkout>/data`. To go back after a migration, stop the board and set
`BOARD_DATA` to the old folder (or copy the root's files back into it).

## Protection

The command check's "live data" guard (`policy.file_verdict`) covers the whole root in the hybrid layout, not only
`data/`, so agents cannot write into `context/`, `profiles/` or `threads/` any more than into `board.db`. Per-thread
workspaces under `data/clones/` and `data/scratch/` stay writable as before. Cleanup recognises a checkout whose data
moved to the root (`appdata.checkout_data`), so a live board is never taken for a stray test board.

## Tests

`tests/test_appdata.py` covers the Linux, macOS and Windows roots (as pure paths on any host), every resolution rule,
the first-run copy with a WAL-mode database, a lock held by another process, refusal to merge, a corrupt database,
fresh interpreters importing `config` and `context_layer` in both layouts, the policy guard over `context/`, and the
thread date index.

`tests/test_no_home_paths.py` keeps literal home-folder paths out of tracked files, so the layout's examples use `~/.board`
and `%APPDATA%\board` only.

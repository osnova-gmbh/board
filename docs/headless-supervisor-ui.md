# A window for a headless supervisor

A supervisor that ran overnight with no window (a `claude -p`, `codex app-server`, `agy -p` or `pi --mode rpc`
process started by Board's runners) should be something you can open in the morning and talk to: read what it did,
and send it the next message, while it still runs or after it ended. This page records what each engine allows
and how `board/session_attach.py` connects such a session to the Board page.

## Findings per engine

Checked against the installed CLIs (Claude Code 2.1.345, Codex CLI 0.177.4, agy 1.6.5, pi 1.6.1), the installed
desktop apps (Claude Desktop, Codex Desktop, Antigravity) and the session folders those CLIs write. "Seen" means
read from a `--help` text, from a session folder on disk, or from the URL handler code inside the desktop app's
bundle. "Run" means a command was started and its result checked.

| | Claude | Codex | Antigravity | Pi |
|---|---|---|---|---|
| Session on disk | `~/.claude/projects/<folder slug>/<id>.jsonl` (seen) | `~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl`, `archived_sessions/` once archived (seen) | `~/.gemini/antigravity/conversations/<id>.db`, one SQLite file per conversation (seen) | `~/.pi/agent/sessions/--<folder slug>--/<time>_<id>.jsonl` (seen) |
| Running writer recorded in | `~/.claude/sessions/<pid>.json` (`sessionId`, `pid`, `status`) (seen) | OS lock on `~/.codex/thread-writer-locks/<id>.lock` (seen) | `agy conversations list`, column STATUS idle/running (run) | nothing |
| (a) Desktop app opens a **finished** headless session | yes: `claude://resume?session=<uuid>` imports the CLI session into the Code tab (seen in the app's link handler: "importing CLI session") | yes: `codex://threads/<uuid>` (seen in the app's link handler); the app reads the same `~/.codex` store as the CLI | no: the app's only link is `antigravity://open?prompt=...`, which starts a new conversation (seen). `agy --conversation <id>` in a terminal, or `agy --hub` for agy's own web interface | no desktop app. `pi --session <id>` in a terminal |
| (b) ... while the headless process **still runs** | not safely: the app refuses only sessions listed in the CLI's registry of running sessions, and a headless `claude -p` run is not listed. Run: the link imported a session 3 s into a 21 s headless turn, and the app started its own process on it, so two processes wrote the same session. Stop or finish the headless run first | not as a second writer: a second process fails with "failed to acquire thread writer lock" (seen in the CLI). `codex queue --thread <id> --message <text>` stores a message in the thread (run): a running `codex exec` ended its turn without answering it, and the next `codex exec resume <id>` answered it | no: resume once the status is idle | no lock, so nothing stops a second writer, but two writers would branch the same file: wait for the end |
| (c) Hand-off command | `claude --resume <id>` from the session's folder; `--fork-session` for a copy that leaves the original alone | `codex resume <id>`; `codex fork <id>` for a copy | `agy --conversation <id>` | `pi --session <id>`; `pi --fork <id>` for a copy |
| Pitfalls | the app must be signed in to the same account and organisation (another one asks before it takes the session over); the CLI finds a session only from its own folder; `--no-session-persistence` runs are never saved | a lock file that exists is not necessarily held (stale ones stay); a CLI signed in with an API key and an app signed in with an account list different threads | the conversation is not a transcript: follow Board's run log for it | `--session` looks under the current folder's sessions first |

What this means for the morning: once a headless run has **ended**, Claude and Codex sessions open in their
desktop apps with one link, and all four continue in a terminal with one command. While it **still runs**, no
desktop app is a safe window: Claude Desktop would open it anyway and write to it alongside the headless run. The
only live window is one that talks to the process that already owns the session: Board's own runner (all four
engines). `codex queue` can leave a Codex thread a message for its next turn.

## The Board window: attach to a live run

Board already owns every steerable run through a small runner process (`board/runners/steer_runner.py`,
`board/runners/codex_runner.py`, see `board/steer.py`):

- the runner writes the agent's events, one JSON line each, to `<data>/logs/<thread>-<run>.jsonl` (Claude's
  stream-json, or the `codex exec --json` shape for the other engines);
- a message for the running agent is a file `<data>/runs/<thread>-<run>/steer/<id>.json` with `{"id", "text"}`;
  the runner hands it to the agent at the next tool boundary and answers with a `board.steered` line
  (`ok: true`, or `ok: false` when the turn had already ended);
- the page shows the run's live lines through the SSE stream (`/api/events`).

`board/session_attach.py` puts this together for any session, Board's own or one started outside Board:

| Function | Answers |
|---|---|
| `resume_target(engine, session_id, cwd)` | the desktop link, the CLI command, the copy (fork) command, `codex queue` where it exists, whether it works while the run is live, and the pitfalls above. Refuses ids that are not real ids for the engine, since the id goes into a link and a command line. |
| `session_file(engine, session_id, cwd)` | the engine's own transcript, or `None` (Antigravity has none). |
| `tail_session_events(path, start)` | the new complete lines after byte `start` as timeline events (`user`, `say`, `think`, `work`, `tool_end`, `turn_end`, `steered`, `session`) and the offset to go on from. Reads Board run logs, Claude transcripts, Codex rollout files and pi session files. A half-written last line waits for the next call; a file that shrank is read again from the start. |
| `attach_descriptor(engine, session_id, cwd, thread=..., runs_dir=...)` | what to follow (the run log while Board's run is live, else the transcript, else the last run log), whether a process still writes it, and how a follow-up gets in: `steer` (Board's runner is live), `queue` (a live Codex thread), `resume` (nothing runs: the next turn resumes the session id, as Board's engines already do), `wait` (a process outside Board writes it and takes no input). |
| `hand_to_runner(steer_dir, text)` | drops the follow-up for a live runner (written under another name and renamed, so the runner never reads half a file); the answer shows up in the tail as a `steered` event. |

The module is pure (it imports only from `board/engines/`), so the page, an API route or a script can use it
without starting anything. Wiring it into an API route and the page is a separate change.

## Tests

`tests/test_session_attach.py` checks the module against real files and processes: transcripts laid out the way
each CLI writes them in a temporary home folder, Claude's running-session registry with a real live and then dead
process, half-written lines, and the whole live path with Board's real steer runner driving the fixture agent
(Board's zero-cost stand-in CLI): the descriptor sees the live run, a follow-up goes in through the steer folder,
and the tailed log shows it taken (`board.steered ok`) and answered in the same process.

## Live checks

Run once by hand against the real CLIs and apps on a workstation (they need real accounts, so they are not part of
the test suite):

| Check | Result |
|---|---|
| Real transcripts of all kinds on disk | Claude (a live session: `send=wait`), Codex (an 8.8 MB rollout, read to its end) and Pi sessions found by id and read as timeline events |
| Claude: headless `claude -p --session-id`, attach, `claude --resume` follow-up | attach found the transcript from the folder slug (`send=resume`); the follow-up answered in the same conversation; tailing from the saved offset returned only the new turn |
| `claude://resume?session=<id>` on a finished headless session | the app log shows "Imported CLI session <id> as Desktop session local_<id>" |
| The same link while a headless run is mid-turn | imported as well (see the table above) |
| `codex exec`, attach, `codex://threads/<id>` | attach read the rollout (`send=resume`); the link started Codex Desktop and it connected to its local host; whether the window showed the thread was not confirmed |
| `codex queue` into a running `codex exec` | stored, answered at the next `codex exec resume` |
| `pi -p`, then `pi --session <id> -p` | the follow-up answered in the same session; the module found the file by its folder slug |
| `agy -p`, then `agy --conversation <id> -p` | the follow-up answered in the same conversation; the module reports no transcript for it (`follow` empty) |

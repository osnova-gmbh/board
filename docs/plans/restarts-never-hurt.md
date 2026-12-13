# restarts that never hurt (T465)

*13 Dec 2026. On 13 Dec the board restarted at least 8 times (a self-update after 10-21 merges an hour) and each
restart broke something: re-attached runs read their whole logs again (one save per old line), permission questions
asked during or after the restart were refused, runs were started twice or left orphaned, statuses went stale. Agent
runs are separate processes: they must never depend on the board being up.*

Built on #341 (one run per thread), #342 (held state.json), #338 (self-update fetch), #323 (a waiting card never
blocks a restart).

## the four parts

1. **Batching** (`board/selfupdate.py`, the page). All merges since the last restart go in one restart, at most once
   per `self_update.gap_min` minutes (the Settings page's "least time between updates", default 60), only after the user has left the page alone for a few
   minutes. The page shows *restart at HH:MM with N merged changes* with **restart now** and **hold**. A hold stays
   until the user releases it (or restarts now).
2. **Quiet** (`board/quiet.py`). A restart waits only for the board's own short work: a save being written, a thread
   start in progress, a permission question being answered right now (not a card waiting for the user, T460), and,
   for a self-update, a decision being made. Never for agent runs. A restart the user asks for waits at most a few
   seconds for saves, starts and answers in progress.
3. **Invisible to runs**.
   - (c) `perm_mcp.py` and `policy_hook.py` wait and retry across a restart: a board that can't be reached, answers
     503 "restarting", or doesn't know a question it took before the restart is asked again; nothing a restarting
     board says counts as "no answer" or a refusal. The board answers 503 while `quiet.RESTARTING` is set and tells
     the bridge to ask again (`askAgain`) for a question it lost or expired at start.
   - (d) Re-attach resumes each log from the offset saved with the run (`t["logOffset"]`), not from byte 0, so a
     restart costs no saves for old lines. A run the new board doesn't know (its process carries this board's mark
     for the thread, T461 "not the running agent") is adopted as the thread's run when the thread has no other live
     run, not refused. Beside a live run it stays refused: one run per thread.
4. **The restart test** (`tests/restart_e2e.py` + `tests/test_restart_never_hurts.py`). A copy of the data with live
   fake runs: restart, compare before/after: no refusals, no duplicate runs, every run re-attached or adopted,
   no log re-read from byte 0, startup under 10 s.

## who owns which files

| part | files |
|---|---|
| a batching | `board/selfupdate.py`, `static/` (restart line), the `/api/update*` routes in `board/web.py`, `tests/test_self_update*.py`, `tests/test_restart_batching.py` |
| b quiet | `board/quiet.py`, the marks in `store.save_and_push`, `runs.start_run`, `/api/permission`, `permissions.take_request`, `runs.restart_board`; `tests/test_quiet.py` |
| c retry | `perm_mcp.py`, `policy_hook.py`, `/api/perm/answer` and the 503 of the `/api/perm/*` routes, `tests/test_bridge_restart.py` |
| d offsets, adoption | `runs.tail` / `_read_run`, `store.py` re-attach, `app.py` re-attach loop, `board/adopt.py`, the accept check of `/api/perm/ask` and `/api/perm/peek`; `tests/test_reattach_offset.py`, `tests/test_adopt_run.py` |
| e test | `tests/restart_e2e.py`, `tests/test_restart_never_hurts.py` |

## where it stands (13 Dec, built)

- The restart test (`python -I tests/restart_e2e.py`, 8 live fake runs, one of them unknown to the state as in T461)
  passes every row: startup 0.2 s from the old process's exit, all runs kept with the same process, no second run,
  32 of 32 questions answered with no refusal, every go-ahead kept across the restart, each old log line booked once.
- An automatic restart waits for a decision under way at most `BOARD_UPDATE_QUIET_WAIT_S` (15 min): the decision is
  made again at start. A waiting card never makes it wait (T460).
- Limit: finding a run by its mark without its process id (`adopt.find_run`) and adopting at a question work on Linux.
  On Windows the job-object mark does not outlive the board, so there a run is still known by its saved process id;
  the restart waits for a start in progress to save it (quiet "start" and `runs._await_pids`), which closes most of
  that gap.

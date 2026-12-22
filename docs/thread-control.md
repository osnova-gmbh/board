# thread control: one service for starting, stopping and re-dispatching threads

*22 Dec 2026. Code: `board/threadcontrol.py`, route `POST /api/control` in `board/web.py`, one watch in `board/app.py`.*

## why

Supervisors steer threads by hand today: they hold threads one by one (`/api/threads/hold` per thread), resend a
corrected brief with `/api/send` and then hold, release and resend again when a run was still going, count running cloud
sessions to re-tune how many to start, and after a restart look at each thread to see what still runs. Each of those
hand steps can send a turn twice or leave a thread with nobody to start it. This service does them in one place, for
cloud and local threads alike, and builds on what the board already has: the launch queue that holds refused cloud
launches (`cloud_runner.py`, `board/runs.py`), the stop that also ends a cloud session (`runs.stop_run`), holds
(`board/holds.py`) and the start-up re-attach of runs that outlived the board.

## the API

One route, `POST /api/control`, for the user (the page), the orchestrator and a verified relay (a supervisor, recorded
as `supervisor:<via>`). Other agents are refused. The body names an `op` and, for every op but `redispatch`, a group:
`threads` (a list of ids), `batch` or `repo`. `report` with no group covers every thread.

| op | what it does | per thread it answers |
|---|---|---|
| `report` | where every thread runs and in which state | the row below |
| `start` | lifts a hold the caller may lift and sends `text` (default: continue where you stopped) | `started`, `queued`, or why not: `running`, `queued`, `done`, `user-hold`, `protected`, `waits-to-start`, `refused` |
| `stop` | holds with stop, ends the run (a cloud thread's session too), drops queued messages that are not the user's | `stopped`, `held`, `done` |
| `hold` | holds without stop: a run that is going finishes, nothing new starts | `held`, `user-hold`, `done` |
| `release` | lifts the hold; nothing starts by itself | `released`, `not-held`, `user-hold` |
| `redispatch` | `thread` and `brief`: the corrected brief replaces whatever the thread was doing, as one turn | `delivered`, `pending` (sent once the old run has ended), `already` (the same brief was dispatched before), or why not |

A row of `report`: `thread`, `title`, `where` (`cloud:claude`, `local:codex`, ...), `state`, `why`, `hold`, `queue`
(launches ahead of it in the cloud launch queue), `brief` (a re-dispatch that is still pending). The report also gives
`counts` per state and `launch` (whether the launch queue is held back, how many launches wait, when the next probe goes).

**The states.** Every thread that is not done is in one of three control states, plus `idle`:

- `running`: a run is going (its process here, or its cloud session through the runner).
- `queued`: work waits to start: a queued message, a cloud launch held in the launch queue after a refusal, a local
  slot, or a re-dispatch waiting for the old run to end. Nothing has to be done by hand: the board starts it.
- `held`: a hold is on; nothing starts it until the hold is lifted.
- `idle`: nothing goes and nothing waits; the thread's answer waits for the user or the orchestrator.

## how it replaces the hand steps

- *Hold one by one* -> `stop` or `hold` with a group: each thread is handled once, a second call changes nothing.
- *Resend, hold, release, resend* -> `redispatch`: a running turn is stopped and held by the service; the brief goes in
  as soon as the old run has ended (the board's 10 s loop), in the same cloud session. The brief is keyed (`key`, or
  the brief's hash): sending it again does nothing, before or after a restart.
- *Re-tune limits* -> `start` with a group: refused cloud launches wait in the launch queue and go when the cloud takes
  them again; the report shows the queue, so nobody counts sessions.
- *Look at each thread after a restart* -> `report`: runs that outlived the board are re-attached, held threads stay
  held, queued launches keep their place, and a pending re-dispatch is delivered once.

**No duplicate turn.** `start` admits a message only when the thread has no run and nothing queued, checked under the
same lock that appends the message. A re-dispatch removes its pending brief in that same step, so a restart between
the two can't send it again.

## what it never does

- It never starts, continues or re-dispatches work in a thread on customer systems, production or a website, or in a
  folder the never-touch list covers, unless the user asks; stopping and holding them is always allowed.
- It never deploys, merges, publishes or sends anything outside the board: it only queues turns, holds and ends runs.
- It never lifts a hold the user set, unless the user asks, and never holds the orchestrator's own row.
- It never starts a done thread, and never steers a corrected brief into a run that is still going.

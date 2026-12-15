# thread stops: every way the board stops, holds, parks, rests, brakes, waits for or delays a thread

*13 Dec 2026, code at `ab89fb8` on main. Counts come from `data/decisions.jsonl` (4,588 entries, 3 to 13 Dec) and from a
read-only copy of the state taken at 14:54 UTC on 13 Dec. A catalogue and a proposal: nothing was changed or restarted
while writing it. This answers findings H6 and L2 of `docs/architecture-review.md`. Incidents are described without
thread names.*

## in one paragraph

A thread can be stopped, held or delayed in **18 ways that last minutes or longer** (17 leave a mark on the thread; the
18th is the stop button), kept in 11 fields on the thread plus the permission list, and in about 8 short waits a thread
passes through in seconds. Six of the 18 end by a clock (the rests, the snooze, the card timer). Seven have no expiry
at all: the orchestrator's hold, the user's hold, a park on "something outside", a hand-over to the orchestrator, a
wait, a start condition, and "accept as done". Nine places decide where a stopped thread shows (the page, the rounds,
the engine and others), each testing a different subset of the fields, so the same thread is "working" on the page,
"left alone" in the rounds and "waiting to be decided again" in the engine at once. The week's
evidence: 28 threads held by the orchestrator for up to 40 hours, a thread that rested hourly for 20 hours on a finished
job, a chain of four stops where each one waits for the next, and three threads parked on "something outside" for up to
45 hours. The proposal at the end has 5 blockers, each with an owner and an expiry, and one `effective_state(t, now)`.

## how to read this

- **Field** is the key on the thread in `state.json`. **Where set** gives the function.
- **Page, rounds, engine** say how each of the three readers sees the stop *today*, by reading the code. The full
  matrix is under [who sees what](#who-sees-what).
- **Evidence** is marked `log` (a line in `decisions.jsonl`), `state` (the state copy) or `code` (read, never seen to
  happen this week).
- **Verdict** is *keep*, *merge into X* or *delete*.

## the catalogue

| # | name | field | owner today | ends by itself? | verdict |
|---|---|---|---|---|---|
| 1 | brake rest | `limit{rest:"brake"}` | board | yes, timer; stops going on by itself after 6 | merge into *rest* |
| 2 | stuck rest | `limit{rest:"stuck"}` | board | timer, then the same again, **no cap** | merge into *rest*, add a cap |
| 3 | usage-limit rest | `limit{what:"run"\|"decision"}` | board | yes, at the reset time | merge into *rest* |
| 4 | other rests: engine failed, run broke off (restart: named, never set) | `limit{rest:"engine"\|"retry"}` | board | engine: timer, no cap; retry: 3 tries | merge into *rest* |
| 5 | orchestrator hold | `hold{by:"orchestrator"}` | orchestrator | **never** | split: a condition is a *wait*, the rest a *hold* with an expiry |
| 6 | user hold (page, "stop all agents") | `hold{by:"user"}` | user | **never** | keep as *hold*; add a review date |
| 7 | `held` (thread proposed by an agent) | `held` | user | n/a: nothing sets it | **delete** |
| 8 | `heldAsk` (a step kept back for the user) | `heldAsk` | board, for the user | at the next decision | merge into *needs* |
| 9 | park | `parked{on:"you"\|"outside"\|"report"}` | engine | `outside` **never**; `you` and `report` at the next run | merge into *needs* and *wait* |
| 10 | hand-over to the orchestrator | `handoff` | orchestrator | **never**; next run of the thread | merge into *needs* (owner orchestrator) |
| 11 | wait | `waitFor` | engine, orchestrator, user, unnamed caller | when the condition holds; **never** if it can't | keep as *wait* |
| 12 | start-when | `startWhen` | orchestrator, user, unnamed caller | when the conditions hold; **never** if they can't | merge into *wait* |
| 13 | review gate | `waitingReview`, `reviewLimit`, `gateStarts` | board | verdict, or the cap (3 reviews) | merge into *wait* and *needs* |
| 14 | card timer | permission request, `perm_mcp.py` | board | **yes: 25 minutes** | keep, as the expiry of a *needs* |
| 15 | pause | engine decision `pause`, `needs:"paused: …"` | engine | when the user answers | merge into *needs* |
| 16 | snooze | `snoozeUntil` | user | **yes**, up to 62 days | merge into *hold* (with an expiry) |
| 17 | accept as done | `complete` | user | when the user clicks; **never** otherwise | keep, as a *needs* |
| 18 | stopped run | message state `stopped` | user | the run is over; the thread then needs a message | not a state of the thread; nothing to merge |

Short waits a thread passes through: a run still going (`store.procs`), a decision still going (`deciding`,
`_engine_busy`), a summary being written (`needAfterSummary`), a probe it waits for (`waitingProbe`), a message queued
behind a run (`queued`, `steering`, `pending`), the run watchdog that closes a silent run after 15 or 60 minutes
(`runs.STALL_QUIET`, `STALL_TOOL`), the guard that keeps a board-made message away from a thread that waits to start
(`kept-from-waiting-thread`) or away from the user-only step it names (`threads.hold_for_user`), and the engine switch
when an account runs out (`continuity`, `failover`/`failback`). They all end when the thing they wait for ends, and a
watchdog covers the ones that could hang (`stale_deciding`, `queue-unstuck`, the run watchdog). They are not the
problem and the proposal leaves them as they are: they are *working*.

Not a thread's stop, but a stop of something around it: the self-update holds an update while a thread is decided or a
card waits (`selfupdate.py`), the CI watch waits while the orchestrator runs or is held (`ciwatch.py`), and the
orchestrator's events are delayed by level, "soon" or "digest" (`config.py`, `events.py`). These delay what others
*hear*, not what the thread does.

## the 18, one by one

### 1–4. rests (brake, stuck, usage limit, engine failed, run broke off)

All six are one field, `t.limit`, with `rest` telling them apart (`limits.rest`, `limits.hold`, `limits.py:111-183`).

- **What sets it, who.** The board, by rule. `decisions.rest_here` (`decisions.py:647`) sets a *brake* rest when
  `brakes.brakes` says so (spend over the hourly cap, too many decisions in an hour, too many automatic continues in a
  row), and a *stuck* rest when the last two answers carry the same DONE line and an approach review already ran
  (`brakes.stalled`). A failed engine call sets an *engine* rest, a run that broke off a *retry* rest (`limits.retry_run`), and an account at its limit the usage-limit
  rest (`limits.hold`, from the notice's reset time).
- **What clears it.** `limits.resume_due` (the 10 s loop) when `until` has passed: the run starts again, or the answer
  is decided again (`decisions.redecide_waiting`). A message from the user, a closed thread or a hold drops it
  (`limits.due`, `moved_on`; `resume_due`, "on hold: nothing starts it by itself").
- **Can it stay forever?** Not one rest, but the *series* can.
  - *Brake*: after 6 rests since the user last wrote, the thread goes to the orchestrator as a hand-over
    (`BRAKE_RESTS_MAX`, `limits.py:133`).
  - *Retry*: 3 tries (`RETRY_SECS_RUN`), then a hand-over.
  - *Engine*: waits of 5, 15, 30, 60 minutes, **then 60 minutes again, with no cap** (`ENGINE_REST_SECS`).
  - *Restart*: named in `REST_WORDS`, but nothing sets it (`code`): a restart mid-decision uses `redecideAtStart`.
  - *Stuck*: 60 minutes (`config.STUCK_REST_SECS`), then decided again, which gives the same DONE, which rests again,
    **with no cap**. The cap is written for `kind == "brake"` only (`limits.py:161`).
  - *Usage limit*: no series. A notice without a time retries every 30 minutes (`RETRY_SECS`).
- **State.** `t.limit = {until, when, msg, what, at, rest, why}`, plus `t.parked` (ground "board" or "outside") and
  `t.lastDecision`, set by `status.park`. Log: `rest`, `limit-wait`, `limit-over`.
- **Page.** "working", with the reason on the row (`busy()`, `board.js:291`). **Rounds.** Left alone (`thread_items`
  returns `None` for `t.limit`). **Engine.** `settle_idle` and `stale_deciding` respect it; `waiting_threads` does not
  test it, so a policy change that re-decides waiting threads reaches a resting thread early (`code`).
- **Evidence.**
  - *Stuck rest* (`log`): one finished thread (merged, main green, the same DONE line each time) rested 20 times, hourly,
    from 12 Dec 14:32 to 13 Dec 10:34, and a second one 3 times (10:15 to 12:15). Each rest logs a `rest` and the next
    hour a `limit-over`. The orchestrator's row heard about it once ("one event per rest on the same ground") and the
    rounds skip a resting thread, so nobody was asked for 20 hours. Both are now at "accept as done"; what ended the loop is not in the log.
  - *Usage limit* (`log`): seven threads were put to rest at 23:48–23:55 on 11 Dec with the reset at 10:01:30 on 12 Dec.
    They resumed at 11:11:39–11:13:45, 70 minutes late. The log has no entry of any kind between 09:30 and 11:11, so the
    board was most likely not running; the timer does not survive that gap (M4 in the review).
  - *Brake* (`log`): no brake rest was logged this week. The budget cap paused a thread 9 times between 3 and 11 Dec
    (as `pause`, before brakes became rests), none since.
- **Needed?** The ground, yes: a thread must not spend or loop without end. The *six names*, no. They share one field,
  one resume path and one cap. One kind, `rest`, with `reason`, an `until`, and **one** cap on consecutive rests with
  the same reason (6, as the brake has today). After the cap the thread is `needs`, owner user: "rests without
  progress".

### 5–6. holds (the orchestrator's and the user's)

One field, `t.hold = {why, by, at, stop}` (`holds.py`). The user's and the orchestrator's differ only by `by`.

- **What sets it, who.** `POST /api/threads/hold`, an `/api/send` carrying `stop_order`, and the page's "stop all
  agents" (`web.py:624`, `:1103`, `:1512`). The user (page), the orchestrator, or, because of H7, a caller the board
  can't name, recorded as the orchestrator. `stop: true` also deletes what waits in the queue that is not the user's.
- **What clears it.** The user's next message in the thread (`_lift_hold`), or a release (`/api/threads/release`, or
  the "continue here" button). The orchestrator may release only a hold that is not the user's.
- **Can it stay forever?** Yes. There is no expiry and no code that lifts one. A hold also cancels anything that could
  end it: a rest drops its `limit` on a held thread, a wait is not woken, a start condition is not started
  (`resume_due`, `waits.due`, `startwhen`), a failed run is not retried (`retry_run`).
- **State.** `t.hold`, `t.status = "need"`, `t.needs = ""`, one button "continue here". Log: `hold`, `hold-lifted`,
  `hold-released`, `hold-kept` (a finished run that was not decided).
- **Page.** User hold: "needs you", dimmed, "write to it to go on". Orchestrator hold: "working", dimmed, "nothing
  needed from you" (`board.js:44-52`, `tabOf`). Neither counts in the tabs. **Rounds.** Skipped (`thread_items`,
  `idle_working`). **Engine.** Never decided (`on_hold` → `hold-kept`); never nudged, never retried.
- **Evidence.**
  - `log` + `state`: 31 holds were set this week; 2 were lifted by the user and 1 released; **28 are still open**, all
    set by the orchestrator, the oldest 40 hours old. By reason: 19 "kept for the blind judge, then closed with the
    report" (an experiment's result; no judge is named, so no condition could end them), 6 "stopped by the user: part of the plan dropped", 2 "the user asked for a plan only: nothing starts until the user says go", 1 "obsolete".
  - The user's own stop order is recorded as the orchestrator's hold ("relaying" it) and shown under "working" with
    "nothing needed from you". The six stopped threads have sat there for 18.6 hours and no round lists them.
  - One hold was used as a start condition: "waits to start until bootstrap and GitHub setup pass", set and released
    22 minutes later (`log`, 11 Dec). Holds stand in for *wait* and *start-when* because those need conditions the
    orchestrator did not have (the judge's verdict).
  - The chain: see [the chain of four](#the-chain-of-four).
- **Needed?** A hold by a person who says "stop, I will say when", yes. The orchestrator's hold, no: it is either
  waiting for something (then it is a *wait* with a condition and an expiry) or deciding that the work stops (then it
  is a question for the user: close or continue). Merge: `hold` stays, owner is `user` or `orchestrator`, **`until` is
  mandatory**, and at `until` the thread goes to the user's screen with "release / extend / close". The user's own
  hold gets a review date (3 days; the user may extend), not an automatic release.

### 7. `held` (a thread proposed by an agent)

- **What sets it.** Nothing. `threads.py:190`: "the buttons of a thread an older board made held; new threads are never
  held". `web.py:1305` logs `thread-proposed` with `held: False`. No state in the live copy has the key (`state`).
- **Where it is still read.** Nine sites in seven files: `app.py:116`, `continuity.py:487`, `decisions.py:1377`,
  `limits.py:225,267`, `orch.py:207`, `rounds.py:147,168`, `web.py:1033`; and the page's start/discard buttons. Every one of these tests a flag that cannot
  be true. The message state `held` (`payload.ACTIVE`, `discard.py`) is the same ghost.
- **Evidence.** `code`, and the L2 finding: a check that tests `hold` but not `held` (in `waits.py`) looks like a bug
  and is not, because `held` is never true.
- **Verdict.** Delete the flag, its nine reading sites, the message state and the buttons. Nothing changes for any thread.

### 8. `heldAsk` (a step kept back for the user while the thread does the rest)

- **What sets it.** `decisions.py:1096`: the engine's *continue* names a step only the user may approve. The board
  sends the thread the part it may do ("do only this, then stop and report") and stores the question on the thread.
- **What clears it.** `decide_next` takes it at the thread's next finished run (`:490`) and asks it as a card-like
  question. It is dropped when the user wrote since, or when a card said no to that class meanwhile.
- **Can it stay forever?** Only while no run ends, which in practice means a thread that never reports.
- **State.** `t.heldAsk = {q, at, why, classes}`. Log: the `continue` that carried it ("the board held one step back for
  you", 35 entries), later an `ask-user`.
- **Page.** **Invisible.** (`board.js` has no `heldAsk`.) **Rounds.** Invisible. **Engine.** It is the engine's own
  memory.
- **Evidence.** `log`: 35 decisions since 3 Dec carry "the board held one step back for you". The user cannot see that a
  question is waiting for them until the run ends. With the thread idle, the question is asked at once; with a long run
  it waits as long as the run does.
- **Needed?** The split (do what may be done, ask about the rest) is right. The *storage* is not: a pending question is
  a `needs` for the user, and should be a card or a `needs` the moment it is known, not at the end of a run.

### 9. park

`status.park` (`status.py:76`) sets `t.parked = {note, at, on, why}` and `status = "need"`. Three grounds:

| ground | meaning | `needs` line | ends |
|---|---|---|---|
| `you` | the user's own words or a no on a card | "Not finished: … Start it with a button" | the next run |
| `report` | only the agent's report still lists something open | same | the next run |
| `outside` | "waits for something outside the thread", `ask=False` | **empty** | the next run; nothing checks the outside |

`limits.hold`, `limits.rest` and `limits.handoff` also call `status.park` to show their row. `parked` is therefore both
a stop of its own and the *label* of 1–4 and 10.

- **What sets it.** The engine's `park` decision (64 this week, on 38 threads) and the limit and rest code.
- **What clears it.** The thread's next run (`runs.py`, "it runs again: no longer waiting") or startup
  (`parked_to_needs`).
- **Can it stay forever?** `you` and `report`: yes, but they are in "needs you" and the rounds list them after 15
  minutes. `outside`: yes, and nobody looks, as the row shows "working" (`busy()`), the engine has nothing to decide,
  and the thread says it asks nothing.
- **Page.** `you`/`report`: "needs you"; `outside`: "working". **Rounds.** Listed as "parked for N min" after 15
  minutes, again every hour. **Engine.** `waiting_threads` still picks it (`parked` is not tested).
- **Evidence.** `state`: 3 threads parked on `outside` for 39, 39 and 45 hours. `log`: 64 `park` decisions, 27
  `park-returned` (the engine's park sent back for a better reason).
- **Needed?** `you` and `report` are a question for the user: *needs*. `outside` is a wait whose condition the board
  cannot read: *wait* with a mandatory expiry, then *needs*.

### 10. hand-over to the orchestrator (`handoff`)

`limits.handoff` (`limits.py:185`): the report names an open item the agent cannot do in its own session, or came back
with the same item twice. The item goes to the orchestrator's row as a board event; the thread counts as working.

- **What clears it.** The next run of the thread. Nothing else.
- **Can it stay forever?** Yes: no expiry, and the orchestrator's answer is not tracked.
- **Page.** "working". **Rounds.** Not excluded by `thread_items` (the thread is also `parked`, so it is listed
  "parked for N min"), excluded by `idle_working`. **Engine.** `thread_now` tells the orchestrator "it is yours; don't put
  it to the user".
- **Evidence.** `log`: 27 hand-overs this week, 19 of them "it was sent on and came back with the same open item";
  the five most-handed-over threads got 3, 3, 3, 2 and 2. `state`: one at 4.6 hours.
- **Needed?** The routing yes; the state no. It is `needs` with owner `orchestrator` and an expiry (4 hours), after
  which the owner becomes the user.

### 11. wait (`waitFor`)

`waits.put` (`waits.py`). The engine's `WAIT ON` line, or `POST /api/threads/wait`. Conditions: another thread done or
reporting its goal, a PR merged or green, a CI run, a time, a user message.

- **What clears it.** The 10 s loop wakes the thread once, when all conditions hold or one can no longer happen
  (`waits.due`). A message to the thread, a new decision or a cancel ends it without a wake. A held thread is not woken.
- **Can it stay forever?** Yes: a condition that holds only when somebody acts (a thread accepted as done, a user
  message) never holds if nobody does, and the wait has no expiry.
- **Known fault.** `waits.due` removes `waitFor` *before* the wake is queued, so a failure between the two loses the wake
  (H6; `code`).
- **Page.** "working", "waits for: …". **Rounds.** Left alone. **Engine.** `waiting_threads` skips it.
- **Evidence.** `log`: 15 waits set (9 by the engine, 6 by the orchestrator), 12 woke, 1 ended by a message, 2 are open
  (`state`): one for a user message ("you write in ORCH with …", 3.3 hours), one for another thread to be done (27.6
  hours, see the chain). The engine's "poll CI again" is still a `continue` in many cases (H3), not a wait.
- **Needed?** Yes, this is the right shape. It lacks an expiry and an owner.

### 12. start-when (`startWhen`)

`startwhen.put` (`startwhen.py:210`): a thread made with conditions, not started until they hold. Same condition
language and checker as 11.

- **What clears it.** The conditions hold (`start-when-met`, the board starts it), the user's "start now", or
  "discard". A condition that can no longer happen marks the thread `blocked` and tells the user and the orchestrator
  once (a thread made with "otherwise": "discard" is discarded instead: a branch not taken; a thread waiting on a
  blocked thread is blocked too, and only the first row asks). What can't be undone stays met (a merge, a time, a message); a thread reopened or sent back to work and a PR whose checks went red are unmet again until they hold (`startwhen.unmet`, `startwhen.mark`).
- **Can it stay forever?** Yes, the same as 11. A hold on top of it stops the start as well.
- **State.** `t.startWhen = {conds, by, set, text, blocked?}`, `status = "need"`, buttons "start now / discard it", and
  the first message in state `pending`.
- **Page.** `status` is "need" and `tabOf` has no branch for `startWhen`, so it is listed under **"needs you"** with a
  line "waiting to start" (by reading `board.js:240-244`, `:317`; not looked at on the live page). **Rounds.**
  Listed only when blocked. **Engine.** Skipped.
- **Evidence.** `log`: 18 set, 15 met (10 by the board, 5 by the user's "start now"), 6 changed. 3 open at 14:54, all
  three behind a hold or behind a thread nobody has accepted (see the chain).
- **Needed?** Same as 11. A start-when is a wait on a thread that has no first run yet. One field, one checker, one
  wake path.

### 13. the review gate

`reviewgate.gate` (`reviewgate.py:818`) after an engine `complete`: when the size or the risk calls for it, a review
thread starts (`reviews.py`), the thread gets `waitingReview` and shows "working" until the verdict is delivered. At
`MAX_REVIEWS = 3` gated reviews per thread the gate returns `stop`: the decision becomes `pause`, `t.reviewLimit` is set
and the orchestrator decides (`/api/threads/review-limit`).

- **What clears it.** The review thread's verdict (`deliver_review`), or its disappearance (`status.waiting_review`
  drops the mark when the review thread is gone, done or handed back). The cap: the orchestrator's accept/fix/change.
- **Can it stay forever?** The wait: no (30 minutes without a run in the review thread puts the row on the rounds as
  "idle-working", `IDLE_WORKING_MIN`). The cap: no, but H1 shows it does not hold: the count restarts when a review
  passes with should-fix items.
- **Page.** "working", "in review by <thread>". **Rounds.** Left alone while the review goes; listed when it has not run for 30
  minutes. **Engine.** Not decided while it waits.
- **Evidence.** `log`: 265 `review` decisions and 232 review threads this week; 238 verdicts. 5 `review-limit` decisions
  by the orchestrator within 11 seconds on 13 Dec 09:44. H1 has the loop with its numbers (8 cycles
  where the cap is 3; one thread reviewed 6 times in 80 minutes).
- **Needed?** The review, yes. As a stop it is a *wait* (condition: the review thread's verdict, expiry: 2 hours) and the
  cap is a *needs* for the user.

### 14. the card timer

A permission request (a "card") waits for an answer for 25 minutes (`perm_mcp.py:43`, `BOARD_CARD_WAIT`). Then the bridge
tells the board it stops waiting, the agent is told "not run, still needs the yes", and the run goes on
(`permissions.no_answer`, `permissions.py:445`).

- **What sets it, clears it.** The agent's request; the answer (user or orchestrator), or the 25 minutes, or the end of
  the run (`run_ended`).
- **Can it stay forever?** No. It is the only stop in this catalogue that was built with a clock and a stated outcome.
- **Page.** "needs you" while it waits (`waitingPerms`), "working" afterwards. **Rounds.** Left alone while the run goes. **Engine.** `waiting_threads` skips a thread with an open card.
- **Evidence.** `log`: 33 `card-unanswered` this week (16 on 9 Dec, 3, 6 and 8 on the next days). One thread got six of
  them for the same step over 28 hours: each card ended after 25 minutes and was asked again (H5). The timer works; what
  follows it is "ask the same question again".
- **Needed?** Yes. The fix is not in the timer but after it: an unanswered card should stay a `needs` of the user, shown
  once, not be asked again.

### 15. pause

The engine's `pause` decision (57 this week, `decisions.py:1294`): `t.needs = "paused: …"`, a "go on" button, the agent's
own next steps next to it. Reasons this week: no new progress, the same DONE several times, a budget cap.

- It is a question to the user under another name: **page** "needs you", **rounds** listed, **engine** not decided again
  until the user answers.
- **Verdict.** Merge into `needs` (owner user, kind `paused`).

### 16. snooze

`POST /api/snooze` (`web.py:885`): the user puts a thread aside for 1 hour to 62 days. `t.snoozeUntil`.

- **What clears it.** The time passes (`store.clear_expired_snoozes`, the page's 30 s tick), or any message to the thread.
- **Page.** Sinks to the bottom of its tab, dimmed; a snoozed thread that needs you shows under "working".
  **Rounds.** Skipped (`thread_items`). **Engine.** `waiting_threads` does not test it; `thread_now` tells the orchestrator
  "don't push it".
- **Evidence.** `state`: 1 snoozed thread.
- **Needed?** Yes, as the user's own timed hold. It is a `hold` with `by: user` and an `until`. That removes a field and
  makes the 28 orchestrator holds and the one snooze the same thing with different dates.

### 17. accept as done (`complete`)

The engine's `complete` after the board's check (and the review gate): `t.complete = True`, `needs` "the goal looks
reached: accept as done". The user's click closes it. 43 threads are in this state (`state`).

- **Can it stay forever?** Yes, and it does: the user's click is the only exit (L4: even the words "close this thread"
  don't end it).
- **Page.** "needs you" with the button. **Rounds.** Listed every hour (H2). **Engine.** Not decided.
- **Evidence.** `state`: 43 of the 78 open threads. A start-when or a wait on "T… is done" stays unmet for as long as
  this one does (the chain).
- **Needed?** Yes, as a `needs` with owner user. As the only exit for a *wait* ("T is done") it is a trap: a dependent
  should be allowed to start on "reports its goal reached" (`startwhen` has that condition). In 3 of the 4 open
  conditions this week the orchestrator wrote "is done".

### 18. a stopped run

The user's stop button, "stop all agents" (which also sets 6), or a run the board closed for silence. The run ends in
message state `stopped` or `failed`; the thread then waits for a message. Nothing is held. Not a state. The rounds list
"its run was stopped" once as an item; that is the only trace.

## the chain of four

Found in the state copy; the clearest case of why *no precedence* matters.

```
thread D  waits for   thread C "is done"            waitFor        27.6 h
thread C  is held     and waits to start on B       hold + startWhen  39 h
thread B  is held     and waits to start on A       hold + startWhen  39 h
thread A  is complete, goal reached, "accept as done" is waiting for the user's click
```

- D's wake needs C done. C cannot start before B is done, and cannot start at all while it is held. B cannot start before A
  is accepted, and is held. A needs a click that no list asks for.
- The board counts four stops. The page shows D as "working", C and B as dimmed "held by the orchestrator, nothing needed
  from you", and A under "needs you" with 42 others. The rounds skip C and B (held) and D (waiting); A is one of 37 "goal
  reached, not accepted" items in an hourly list (review H2).
- Nothing is wrong in any single rule; the tests for each pass. No code looks at the chain. With one `effective_state`
  and owners, the chain is *one* line: "D, C, B wait for A; A waits for you since 39 hours".

## who sees what

*Read at `ab89fb8`. "yes" = the reader tests that field and treats the thread as stopped.*

| field | page `busy()` / `tabOf` | rounds `thread_items` | rounds `idle_working` | engine `waiting_threads` | engine `settle_idle` | `limits.due` | `thread_now` (orchestrator) | `runs.stranded` |
|---|---|---|---|---|---|---|---|---|
| `limit` (rest, usage) | yes → working | yes, skipped | yes | **no** | yes | (its own) | rest only | yes |
| `hold` | orch: working; user: needs you | yes, skipped | yes | yes | **no** | drops the rest at resume | yes | only with `stop` |
| `held` (dead) | no | yes | yes | yes | no | yes | yes | no |
| `handoff` | yes → working | **no** (listed as parked) | yes | **no** | **no** | no | yes | no |
| `waitFor` | yes → working | yes, skipped | yes | yes | **no** | no | yes | no |
| `startWhen` | **no** → needs you | only when blocked | yes | yes | **no** | no | yes | no |
| `parked` `outside` | yes → working | **no** (listed) | no | **no** | no | no | yes | no |
| `snoozeUntil` | working if it needs you | yes, skipped | no | **no** | no | no | yes | no |
| `waitingReview` | status `working` | via status | yes, if going | yes | yes | no | **no** | no |
| `heldAsk` | **invisible** | invisible | no | no | no | no | no | no |

Nine places derive "where does this thread stand": `status.py`, `board.js` (`busy`, `tabOf`, `onHold`, `waitStart`,
`parked`), `rounds.thread_items`, `rounds.idle_working`, `decisions.waiting_threads`, `decisions.settle_idle`,
`decisions.stale_deciding`, `limits.due`, and `orch.thread_now`. Two more read subsets (`runs.stranded`, `app.py`
startup). **They also order the stops differently**: `thread_now` checks card, run, deciding, hand-over, rest, hold,
start-when, wait, `held`, complete, snooze, parked; `tabOf` checks card, busy, snooze and orchestrator hold; `thread_items`
checks working, hold, run, limit, wait, snooze, start-when. A thread with a hold *and* a start condition (the chain) is
"on hold" for the orchestrator, "needs you" or "working" on the page depending on who holds, and "not started" for
`startwhen`.

## the four things called "hold" (L2)

| word | where | what it is | verdict |
|---|---|---|---|
| `t.hold` | `holds.py`, 30 reading sites | the stop (5 and 6) | keep the word for this, and only this |
| `t.held` | 9 reading sites, never set | a thread proposed by an agent (7) | delete |
| `t.heldAsk` | `decisions.py` | a user question kept for the next decision (8) | rename `pendingAsk`, then fold into `needs` |
| `hold-returned` | log, 130 entries, the most common return | the engine's answer sent back because it reads as sending the agent to a step the user keeps | rename `engine-reasked` |

More uses of the same word, found while cataloguing:

- `limits.hold()`: the usage-limit rest (3). Not a hold. Rename `rest_for_limit`.
- Message state `held` and the `held` key in `hold_for_user`'s log line: the same ghost as 7.
- `hold-kept` (log): a run the board did not decide because the thread is held.
- The `hold` in `stop_held()` (`runs.py:1204`): a hold that also drops the queue.

## incidents of the week, by mechanism

| mechanism | incident (evidence) | cost |
|---|---|---|
| stuck rest (2) | one finished thread rested hourly for 20 hours (`log`); a second 3 times | nobody was asked; one `accept as done` waited 20 hours |
| usage-limit rest (3) | 7 threads resumed 70 minutes after the reset, together (`log`) | lost time; the burst of runs at one moment |
| orchestrator hold (5) | 28 holds open, oldest 40 hours; 19 "kept for the judge" with no judge named; 6 user stops shown as "nothing needed from you" (`state`) | work the user wants closed sits for days, nobody lists it |
| hold as start-when (5, 12) | a hold set and released after 22 minutes to say "wait to start" (`log`) | a second mechanism for the first one's job |
| park outside (9) | 3 threads for 39, 39 and 45 hours (`state`) | invisible: "working" |
| hand-over (10) | 19 of 27 "came back with the same open item" (`log`) | the item goes round |
| wait (11) | one for 27.6 hours on a thread that cannot become done; one for a user message (3.3 hours) (`state`) | a wait on the user disguised as a wait on the board |
| start-when (12) | 3 open, all in the chain (`state`) | the chain of four |
| review gate (13) | cap does not hold; 6 reviews in 80 minutes on one thread (review H1) | about $170 in 10 days (H1) |
| card timer (14) | 33 unanswered cards, 6 for one step over 28 hours (`log`, H5) | a merge approved in advance waited a day |
| `heldAsk` (8) | the user can't see the question until the run ends; 35 decisions carry it (`log`) | slow answers |
| `held` (7) | none: nine reading sites of a flag that cannot be set | code that reads like a bug |

## proposal: five blockers, one function

### the idea

The page already has three tabs: working, needs you, done. The 18 stops are blockers *within* them. They differ on three
things only, and each can be one field:

1. **Who must act to end it**: the board (a timer or a check), the orchestrator, or the user.
2. **What ends it**: a time, a condition, or a person's word.
3. **When it escalates**: a stop owned by the board or the orchestrator **must have a clock**; when the clock runs out,
   the owner becomes the user and the thread moves to "needs you" with the reason.

So the rule that replaces all the rules: **a thread in "working" always has a clock that will end it.** Today 6 of
the 18 have one.

### the five blockers

| blocker | what it replaces | owner | ends when | expiry (default) | then |
|---|---|---|---|---|---|
| `rest` | 1, 2, 3, 4 | board | the time; the next decision succeeds | the time itself (usage: the reset, at most 7 days) | after 6 rests in a row on one reason: `needs`, owner user, "rests without progress" |
| `wait` | 9 `outside`, 11, 12, 13 (the verdict wait) | board checks, set by engine, orchestrator or user | all conditions hold, or one can no longer happen | 24 hours (a review: 2 hours; a time condition: that time) | `needs`, owner = whoever set it; after one more expiry, the user |
| `hold` | 5, 6, 16 | user, or orchestrator | the user's message or release | **mandatory `until`**: user 3 days, orchestrator 24 hours | shown on the user's screen, "release / extend / close". Never released automatically |
| `needs` | 8, 9 `you`/`report`, 10, 14 (after the timer), 15, 17 | user or orchestrator | the answer, a click, a button | user: none (it is their queue). orchestrator: 4 hours | owner becomes user |
| *(none)* | 7 | n/a | n/a | n/a | deleted |

States seen by the page stay three: `working` (activity, or a blocker owned by the board/orchestrator whose clock has not
run out), `needs you` (a blocker owned by the user, or a clock that ran out), `done`.

```mermaid
stateDiagram-v2
  [*] --> working
  working --> rest: brake, stuck, usage limit, failure
  working --> wait: engine, orchestrator or user sets a condition
  working --> hold: user, or orchestrator with an until
  working --> needs: a question, a step only the user may take, a finished goal
  rest --> working: the time comes
  wait --> working: the conditions hold
  rest --> needs: expiry or 6 rests in a row
  wait --> needs: expiry or can never happen
  hold --> needs: until passes (release / extend / close)
  needs --> working: the answer
  hold --> working: release
  needs --> done: accept as done
```

A thread has **one** blocker at a time (a single slot, `t.block`). Setting a new one replaces the old one and logs
both. That makes the chain of four impossible to build silently: a held thread cannot also wait to start.

### one function

```python
@dataclass(frozen=True)
class Effective:
    state: str          # "working" | "needs" | "done": the page's three tabs, nothing else
    blocker: str        # "" | "rest" | "wait" | "hold" | "needs"
    kind: str           # the reason class: "usage-limit", "brake", "stuck", "review", "judge", "accept", "step", ...
    owner: str          # "board" | "orchestrator" | "user"
    until: str          # when the owner changes or the blocker ends, "" only for a user-owned needs
    since: str
    why: str            # one plain sentence, the row's line

def effective_state(t: Thread, now: float, facts: Facts) -> Effective:
    if t["status"] == "done":
        return done(t)
    if facts.running or facts.deciding or facts.summarizing or facts.queued:
        return working(t, owner="board", until=facts.watchdog_at)     # activity: a watchdog covers it
    b = t.get("block")
    if not b:
        return needs(t, owner="user", kind="idle", why="nothing is going and nothing is asked")   # today's idle-working
    if b["until"] and now >= ts(b["until"]):
        return needs(t, owner=escalate(b["owner"]), kind="expired:" + b["kind"], why=b["why"], since=b["until"])
    if b["owner"] == "user":
        return needs(t, **b)                  # a hold of the user's, a question: their queue, dimmed when held
    return working(t, **b)                    # board or orchestrator, with a clock that has not run out
```

- `facts` is what the board already computes under the lock: a run going, an open card, a review thread running, a
  queued message. No new state.
- **Everything that reads a stop calls this and nothing else**: `board.js` gets the result in the state it already
  receives (`t.effective`), `rounds.thread_items` lists a thread when `state == "needs"` and `owner != "user"` or its
  `until` has just passed (so *nothing is listed that only the user can move*, H2), `waiting_threads` picks a thread
  when `blocker == "needs"` and the answer is its last turn, `orch.thread_now` prints `why` and `owner`.
- The precedence order in the nine places goes away: one slot, one function.
- A test for the whole: a table of every combination of the old fields (the 18) → their effective state, plus a
  property test that **no thread in "working" has an empty `until`**.

### a migration that is not a rewrite

1. **Delete `held` and the `held` message state** (7). No behaviour change; the smallest first step.
2. **Rename** the L2 words (table above).
3. **Write `effective_state` as a read-only view** over the old fields, with the mapping in the table, and make the page,
   the rounds and `thread_now` call it. The old fields stay the truth; only the reading is unified. This alone gives the
   precedence, the owner and the clock to the chain of four, and shows the orchestrator holds with their age.
4. **Give the board-owned and orchestrator-owned stops their expiries** (orchestrator hold: 24 hours to the user's screen;
   `outside` park: wait with 24 hours; hand-over: 4 hours; stuck rest: the shared cap).
5. **Then** collapse the fields into `t.block` and delete the old setters, one mechanism per change, with the
   scenario tests of M3 (a fake clock over days, asserting that nothing stays "working" past its clock).

Steps 1 to 3 change what the user sees and nothing a thread does. Step 4 changes what happens to the 28 holds and the 3
parks: they would reach the user's screen once, with a button.

## what this does not settle

- Whether the **user's own hold** should stay under "needs you" (as today, by the user's earlier choice) or sink
  to the bottom of "working" until its review date. The proposal keeps today's.
- Whether the **default clocks** (24 hours, 2 hours, 4 hours, 3 days) are right; they are guesses from this week's
  durations, not measurements. They are one table and cheap to change.
- Whether a thread that is *done waiting on nothing* but not accepted (`complete`) should move to a quiet "accept
  all" list instead of the rounds: that is H2 and L4, not this finding.
- The page's start-when rows ("needs you" by reading the code) were not looked at on the running page.
- No stop was triggered on a running board. Everything above is from the code at `ab89fb8`, the decision log, and one
  state copy.

## Rest limits

Brake, stuck and engine-failed rests share a cap of six consecutive rests on the same ground. The seventh attempt hands the thread to the orchestrator. Interrupted runs keep their own three tries.

## T615: observational projection (steps 1–3 compatibility boundary)

Implemented against `origin/main` at `aa80bb7`. That revision still explicitly has no waiting tab;
T606's error report did not supply a landed waiting-tab or rounds handoff fix. T615 does not recreate
that separate task. Its replay baseline includes main's actual handoff behavior.

`board/stops.py` now supplies the frozen `Effective` value and `effective_state(thread, now, facts)`.
The five **blocker** values are `""` (no blocker), `rest`, `wait`, `hold`, and `needs`.
The separate projected page state remains `working`, `needs`, or `done`. This is a proposed semantic
view, not an assertion that today's readers agree. `payload.page_state` adds it as `t.effective` to
the outgoing copy only. Neither disk state, the browser's tab decisions, rounds eligibility,
`orch.thread_now` wording, nor any wake/retry/release path consumes it as policy.

The explicit precedence is: done; permission card; activity; handoff; limit; hold; start condition;
wait condition; legacy held; completion; active snooze; user question; park; review/probe wait; idle.
Activity and card facts are supplied by the caller; the classifier does not inspect global state.

| Legacy field | Blocker | Owner | Kind / compatibility note |
|---|---|---|---|
| `limit` | rest | board | existing rest kind, or usage-limit |
| `handoff` | needs | orchestrator | review-limit when that flag is also present |
| `hold` | hold | recorded user or orchestrator | no new expiry |
| `startWhen` | wait | board | blocked condition becomes user-owned needs |
| `waitFor` | wait | board | condition is not evaluated here |
| `held` | needs | user | start; retained for saved-state compatibility |
| `complete` | needs | user | accept |
| `snoozeUntil` | hold | user | only while strictly later than `now` |
| `needs` | needs | user | question |
| `parked` | wait / needs | board / user | outside and board / you and report |
| `waitingReview`, `waitingProbe` | wait | board | existing review/probe reference |

Legacy `until` and `at` (or wait/start `set`) are exposed verbatim when present. Missing deadlines stay empty. A past
rest/hold deadline does not escalate or release anything: existing consumers still own clearing it.
The proposed invariant that every working thread has a clock is therefore **not yet enforced**.

The original steps 1–2 suggested deleting `held`, renaming `heldAsk` to `pendingAsk`, renaming
`hold-returned` log entries, and renaming `limits.hold`. T615's explicit additive, observational,
zero-drift scope takes precedence: persisted flags, message states, logs, and callable names stay
compatible. The projection uses `needs/start` for legacy `held` and introduces no new overloaded
hold names. Removing or migrating these compatibility paths needs a later behavioral change.
Likewise, replacing readers' decisions with the projection would change legacy precedence and is
not part of this observational release.

Replay evidence: `tests/fixtures/stop_replay.json` records actual `rounds.thread_items` and
`orch.thread_now` results from a clean checkout of `aa80bb7`: 20 realistic states at three explicit
clock values, including the four-stop chain, both hold owners, handoff plus hold, blocked start,
expired snooze and resting threads. Tests compare all 60 snapshots before and after projection,
assert input and disk preservation, and enumerate all 128 combinations of the seven requested
flags at three times. Page-payload tests cover activity, cards, and legacy held messages while
checking every pre-existing payload field is preserved.

Steps 4–5 can now use this view as a comparison oracle. Before enabling policy, decide expiry
values and owner escalation, migrate the legacy compatibility names, and explicitly approve any
precedence changes when connecting browser/rounds/orchestrator readers. Introduce fake-clock
wake/escalation tests before changing setters or collapsing them into `t.block`.

### T615 queue repair and current-main integration

The failed old-head check was `Trunk Merge Queue (main)` (check run 152908654433,
head `6d6bf25f943b4dbee2961d27965c1e77e70d2513`). Trunk's bot reported:
"This pull request could not start testing because there was a merge conflict."
The check supplies no output, annotations or failing job log; no speculative
Actions run exists for PR 554 at that attempt. GitHub independently reports the
PR mergeable. Treat the bot's statement as a queue preparation failure, not proof
of a Git conflict. The Trunk details URL is blocked by this cloud's network policy.

Repair anchor: old feature head `6d6bf25`; fetched main `41de9fe`. Merging that main
into the existing branch completed without Git conflicts. Both main's incremental
`publish_thread` path and T615's outgoing projection are preserved. No expiry,
escalation, reader cutover or `t.block` setter is introduced. New live browser
coverage checks `/api/state`, persisted legacy fields, desktop/phone tab behavior
and a real server restart with isolated data, screenshots and recorded video.

Dependency ledger: T606's PR 548 (separate waiting tab and handoff rounds) remains
open and absent from this main. T614's PR 549 merged as `964387b` and is included in
the repair base; affected resume and table-header grouping behavior still require
verification on the combined revision. Repair/landing of T615 alone does not
satisfy T606's final integration prerequisite. Keep T615 waiting on T606 until the
combined states, rounds and browser flows have been verified. This is one serial
repair in T615's existing cloud checkout; no other thread or queue policy is changed.

The pre-queue base check subsequently observed main advancing to `b1ec3bd`
(including PR 566's table grouping polish). That base was also merged cleanly;
its browser assertion that grouping is hidden in stats remains intact alongside
T615's HTTP/restart cases. Revalidate this combined head before queue submission.

### T606 prerequisite integrated

T606 PR 548 merged to main as `c42ba7d531ded7ca03b2249ffcfd33e8b302852e`;
its main run 49659456773 passed. T615 integrates that actual main commit before
landing. The payload merge conflict is resolved by preserving T606's authoritative
`t.tab = status.board_tab(...)` and adding `t.effective` independently afterward.
T606's four tabs, intake-message visibility, handoff retries/escalation and T614's
resume/grouping behavior remain unchanged by the projection. The proposal's
three-category `Effective.state` is observational metadata, not the UI tab;
future reader cutover remains a separate policy change.

A clean detached checkout of the merged main independently replayed the same
60 scenarios. Only cases 24–26 changed: the existing handoff is now a handoff
round item instead of an ordinary idle wait. `stop_replay_t606.json` records those
three intended T606 deltas and their main SHA; every orchestrator line and the
other 57 snapshots retain the original independent baseline. Tests require this
exact delta set before checking the projection's zero additional consumer drift.
Page-payload tests preserve T606's `tab` field. Real desktop/phone HTTP/restart
cases assert all seeded stops stay in T606's waiting tab while retaining their
projected blocker/owner and persisted legacy fields. Real HTTP round tests cover
three ignored handoffs resurfacing and then escalating under T606's own rules.
No T615 expiry, escalation, setter migration or new UI behavior is introduced.

Owner-board dependency-record access is separately unverified: the cloud has no
configured remote Board URL and its local fallback refuses connections. A local
synthetic wait probe is not a saved condition on the actual T615 thread. Only an
authenticated owner-board POST and readback can satisfy that audit requirement.

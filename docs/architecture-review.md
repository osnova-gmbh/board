# architecture review: where decisions are made and where they go

*13 Dec 2026, on main at `c55aa0d`. All times are UTC, as `data/decisions.jsonl` records them. A critical review: it lists what is broken, fragile, duplicated or never exercised.
It does not list what works. Nothing was fixed while writing it.*

## verdict

The parts are carefully built one by one: 2,099 tests pass and line coverage on the decision modules is 90 %. The
whole does not hold together. Seven deciders act on the same thread, and none of them knows what the others have
just decided:

- the decision engine,
- the orchestrator's main run,
- the orchestrator's intake run,
- the review gate,
- the review rounds,
- the ten stop mechanisms,
- Claude Code's own auto-mode classifier.

Messages carry no order identity, so nothing can tell a repeat from a new order. On top of the model's decisions sit
roughly 340 regular expressions that re-read English text and send the model's answer back when they disagree with
it. That accounts for about one engine decision in ten.

The loops seen this week (repeated orders, repeated reviews, repeated questions) are structural, not one-off bugs.

Two findings are security-relevant:

- **The go-ahead hole.** A thread's agent that writes to its own thread is treated as the orchestrator. Its own words
  then become a go-ahead for every step the policy leaves to the orchestrator.
- **The version drift.** The live board ran without three security fixes merged the same morning. Nothing told
  anyone.

## the map

```mermaid
flowchart LR
  subgraph in[sources]
    U[user: page clicks, messages, card answers]
    A[thread agent: replies, OPTION lines, /api/send, shell commands]
    O[orchestrator: main run + intake run<br/>/api/send, hold, wait, start-when, review-limit, repo-rules]
    X[outside text: PR bodies, CI logs, review findings, repo files]
  end
  subgraph cmd[per command]
    CC[Claude Code auto mode<br/>model, outside the board]
    H[policy_hook / pi_gate / agy hook<br/>regex classes]
    P[permissions + grants + useronly<br/>rules, quoted-yes check, engine for orchestrator steps]
  end
  subgraph run[per finished run]
    S[summaries: model summary<br/>+ regex closing lines]
    E[decide_next: brakes, hand-over,<br/>engine model, regex returns, apply]
    RG[review gate: size/sensitive regex<br/>then a review run]
  end
  subgraph timers[every 10 s: events loop]
    R[review round 15 min / relist off by default]
    W[limits, rests, waits, start-when,<br/>continuity, CI watch, queue sweep]
    EV[events to orchestrator]
  end
  A -- command --> H
  H -- nothing --> CC
  H -- ask --> P
  P -- allow/deny --> A
  P -- card --> U
  A -- run ends --> S --> E
  E -- continue / step order --> A
  E -- ask-user, park, complete --> U
  E -- complete --> RG -- review thread --> A
  E -- hand-over, events --> EV --> O
  R --> O
  W -. rest, hold, wake .-> A
  O -- orders --> A
  A -- /api/send to itself<br/>counted as the orchestrator --> P
  X -. quoted into prompts .-> E
  X -. quoted into prompts .-> O
```

Everything writes to `data/state.json` (the truth for the page) and most of it to `data/decisions.jsonl` (the audit
trail). Orders between parts travel as ordinary chat messages in `state.messages`. A message has a random id, but no
part of the board uses that id to recognise an order it has already seen.

## decision points

| # | decision point | trigger | inputs | rule or model | output | goes to | logged as |
|---|---|---|---|---|---|---|---|
| 1 | command hook (`policy_hook.py`, `pi_gate.py/.ts`, agy hook) | every Bash/PowerShell call of an agent | command text, policy | rule (≈100 regexes in `policy.py`) | nothing / allow / ask | Claude Code, or the board's permission bridge | `step` only when it asks |
| 2 | Claude Code auto mode | every tool call the hook said "nothing" to, and every non-shell tool | the transcript, `autoMode.environment` notes | model (Anthropic's classifier) | allow / deny | the agent | **not logged by the board** |
| 3 | permission bridge (`permissions.py`, `grants.py`, `perm_mcp.py`) | hook "ask" | classes, go-aheads in force, refusals, repo rules | rule, then the engine for orchestrator-tier steps | allow / deny / card | agent / user | `step`, `card-unanswered`, `agent-refused` |
| 4 | quoted-yes check (`useronly.py`) | orchestrator or engine cites the user's words | the quoted text | rule (≈95 regexes) | the yes counts or not | grants | inside `step` / `ask-returned` |
| 5 | summary (`summaries.py`) | run ends | the answer | model summary + regex closing lines | DONE/LEFT/NEEDS/GOAL, buttons | engine, page | `complete` flag on the thread |
| 6 | brakes (`brakes.py`) | before every engine call | spend/h, decisions/h, continue streak, same DONE twice | rule | rest, or an approach review | the thread, orchestrator event | `rest`, `review` |
| 7 | hand-over (`decisions.open_item_for_orch`) | report names an item it can't do here | answer text | regex | event | orchestrator | `handoff` |
| 8 | decision engine (`decider.ask_engine`) | run ends, nothing above fired | prompt with history, policy, authority.md | model (claude/codex/pi) | continue / ask-user / park / pause / complete / review / wait | thread, user, orchestrator | `continue`, `ask-user`, … |
| 9 | engine returns (`ask_not_users`, `park_no_ground`, `held_step`) | after #8 | the engine's text | regex, then the model once more | the second answer, or a fallback | as #8 | `ask-returned`, `park-returned`, `hold-returned`, `reason-returned` |
| 10 | review gate (`reviewgate.gate`) | engine says complete | diff size, NOT_GREEN and SENSITIVE regexes | rule | review thread (light/deep) | review agent, then findings to the thread | `review`, `review-thread`, `review-result`, `review-findings` |
| 11 | other review starts | stuck brake, a button, any `/api/send` text "Independent … review" | text | rule | review thread | as #10 | `review-thread` |
| 12 | review round (`rounds.py`) | every 15 min; unchanged items again after 60 min | every open thread's state, gh PR checks, CI watch | rule | one long message | orchestrator main run | `review-round` |
| 13 | events (`orch.flush_events`) | engine decisions of certain kinds | pending events | rule (level delays) | one merged message | orchestrator | `events` |
| 14 | orchestrator re-ask (`orch.orch_recheck`) | a thread the orchestrator's NEEDS names changed | signature | model | new NEEDS line and buttons on the orchestrator row | user | `re-ask`, `not-repeated` |
| 15 | orchestrator turn (main and intake) | round, events, user message | its prompt, state, `authority.md` | model (Claude, long session) | `/api/send` orders, holds, waits, start-when, new threads, card answers | threads, user | only the side effects; plain sends are not logged |
| 16 | rests and limits (`limits.py`) | a brake, the engine failing, a run that broke off, the account's usage limit | `t.limit` with its reset time | rule; checked by the 10 s loop (`limits.resume_due`) | the thread rests, then is decided again or resumed | the thread, an orchestrator event | `rest`, `limit-wait`, `limit-over`, `handoff` |
| 17 | holds (`holds.py`) | `POST /api/threads/hold` or an `/api/send` with `stop_order`, from the user, the orchestrator, **or a caller the board can't name** (H7) | who holds it and why | explicit call, no expiry | runs and queued orders stop; the user's messages wait | the thread | `hold`, `hold-lifted`, `hold-released`, `hold-kept` |
| 18 | waits (`waits.py`) | the engine's `WAIT ON` line, or `POST /api/threads/wait` from the user, the orchestrator or an unnamed caller (H7) | a PR, CI, another thread, or a time; polled with gh by the 10 s loop | rule | one wake message, sent as the orchestrator's | the thread | `wait-set`, `wait-woke`, `wait-ended` |
| 19 | start conditions (`startwhen.py`) | `POST /api/threads/start-when` from the user, the orchestrator or an unnamed caller (H7) | the same kinds of condition, polled by the 10 s loop | rule | the thread starts, or is flagged as blocked | the thread, the review round | `start-when-set`, `start-when-met`, `start-when-changed`, `start-when-blocked`, `start-when-discarded` |
| 20 | continuity (`continuity.py`) | a run ends on a usage limit, a spent account or an unavailable model | the error text, the engine order, the account caps | regex on the error, then rule | a work-in-progress commit and a hand-over to the next engine; back once the account is free | the thread | `failover`, `failback` |
| 21 | CI watch (`ciwatch.py`) | every few minutes, in its own thread; waits while the orchestrator runs or is held | the last run on main and the checks of the threads' open PRs, via gh | rule | one event per new failure; still-red items stay open | the orchestrator, and its review round | `ci-watch` |
| 22 | buttons (`buttons.py`, `decisions.clean_options`) | answer shown | OPTION lines, NEEDS text, git state | regex + git | buttons whose text becomes the user's message | user | `text-dropped` |
| 23 | sender identity (`web.py`, `peers.py`) | every API call | cookie, TCP table → process ancestry | rule | user / orchestrator / thread / unnamed; seven routes count "unnamed" as the orchestrator (H7) | every route above | `agent-refused` |

## findings, most severe first

Each finding gives the evidence (code at `c55aa0d`, lines from `data/decisions.jsonl`, the state at 11:51 on 13 Dec, or a
probe that was run) and ends with a recommendation. Incidents are described without thread names.

### critical

#### C1. A thread's agent can give itself the orchestrator's go-ahead

- `board/web.py:1056` decides who sent an `/api/send`:
  `peer = "" if who_sent in ("ORCH", intake.LANE, tid) else ...`.
  - A run that posts to **its own** thread (`who_sent == tid`) gets `peer == ""`.
  - That is the same value the orchestrator gets.
- `web.py:1141` then calls `grants.orchestrator_sent(t, msg_id, useronly.go_ahead_classes(text))`.
  - Every class the text names becomes a go-ahead for the next run (`grants.py:398-409`).
  - The only classes left out are the ones the policy keeps for the user.
- Under `hands-off` that is 15 kinds of step. The README lists them as the orchestrator's: merges, staging deploys,
  new servers, spending within the limit, reading production and more.
- An agent that curls its own thread with "Go ahead: deploy to staging" holds that go-ahead when its next run starts.
  The message queues behind the running turn.
- The behaviour came in on purpose in `23a513c` ("A thread's own agent writing to its own thread is not another
  thread's message"). It fixed the labelling of the text, and with that it reopened the go-ahead path. The incident
  this week ("an agent's /api/send was taken as the orchestrator's go-ahead") is the same path.
- Prompt injection reaches the same place. Text that an agent reads in a PR body, a CI log or a file, and then
  "relays" to its own thread, is a go-ahead.
- Not run live: this follows from the code, and the branch is direct.

**Recommendation.**

- Only `who_sent in ("ORCH", intake.LANE)` may reach `orchestrator_sent`.
- A self-send keeps the plain label, and `gave = []`.
- Add a test that drives `/api/send` with `_agent()` returning the thread's own id and asserts that no `goAheads.orch`
  is set.

#### C2. The live board runs code that is not on main, and nothing says so

- The live server process started at 09:33:50 on 13 Dec. After that, three pull requests were merged to main:
  - 10:10: refuse review-limit decisions from callers the board can't name;
  - 10:28: only the user and the orchestrator move a thread to the cloud;
  - 11:26: only the user and the orchestrator pick a cloud thread's environment.
  - The two cloud fixes refuse only callers the board names as another thread. A caller it can't name still passes (H7).
- All three are authority fixes, and none of them was in force on the live board while this review ran.
- At `c55aa0d` no code compares the loaded commit with `origin/main`. The runtime copy in `data/runtime/` protects
  against changed hook code. It does not protect against stale board code.
- The week's "67 commits behind" incident is the same thing, bigger. Agents also kept claiming "the board was
  restarted and runs main …" to other threads, and that claim cannot be checked.
- **Since then.** While this review was written, main got `board/selfupdate.py`. It fast-forwards the folder and
  restarts the board after merges.
  - It holds the update while a thread is being decided, while a card waits, and while the user is active.
  - On a board this busy (28 held threads, cards that wait 25 minutes, decisions every few minutes), those holds may
    rarely all be clear. The drift then still exists, only shown as "update ready".
  - It only works once the live board has been restarted onto it.

**Recommendation.**

- Keep the self-update.
- Show "running <sha>, main is N commits ahead, held because …" on the orchestrator row whenever an update is held.
- Raise it when the held commits touch `web.py`, `grants.py`, `useronly.py`, `policy.py` or `permissions.py`. For
  authority fixes, "update when quiet" is the wrong priority.

### high

#### H1. The review gate's cap doesn't hold, a "stop" can be overwritten, and findings are delivered twice

- **The cap resets on every pass that still sends work back.**
  - `reviewgate.record` (`reviewgate.py:390-402`) counts "concerns" with must-fix "nothing" as passed, and clears
    `gateRounds`.
  - `reviews.deliver_review` (`reviews.py:153-169`) still sends the should-fix items back to the thread.
  - The thread fixes them. That is new work, so the gate starts the next review at round 0.
  - A probe that drives the real `gate/started/record` ran 8 cycles without stopping (`MAX_ROUNDS = 3`). With must-fix
    findings it stops at cycle 3, as intended.
- **A late second answer from the same reviewer overwrites the verdict.**
  - On 13 Dec a quality review reported `stop` at 10:57:19 with `passed: False`.
  - At 10:58:27 the same review thread's next answer was delivered again (`forward_findings`, `runs.py:887`) as
    "concerns / nothing" with `passed: True`, and `reviewOk` was stored.
  - 8 of the 213 review threads have more than one `review-result`.
- **Delivery is not idempotent.** Nothing keys a delivery by review thread and run. Findings went to one thread at
  09:57:43 and again at 10:01:41, and two empty verdicts each cost a round.
- **Only the gate is capped.** The stuck brake (`decisions.py:498`), a button, and any `/api/send` whose text starts
  "Independent … review" (`web.py:1116`, which also accepts unnamed agents) start reviews without a count.
  - One thread got 6 independent reviews in 80 minutes, among them three security reviews started at 11:03, 11:07
    and 11:08 on the same pull request head.
  - That was after the user had written that the work was finished and the thread should be closed.
- **Spend.** 215 review threads in 10 days cost about $170, by each review thread's final session cost. 112 of them
  found nothing.

**Recommendation.**

- Count rounds per thread and per kind of review, and reset the count only when the user accepts. Should-fix items
  that are sent back count as a round.
- Key the delivery by (review thread, run id), and ignore every answer after the first verdict.
- Route every review start through one function that applies the cap and the "same head already reviewed" check.
- A user message saying the work is closed ends the gate.

#### H2. The review round makes the orchestrator re-read the user's backlog every hour, and tells it to act on it

- `rounds.thread_items` lists every thread in "needs you", every thread "complete but not accepted" and every parked
  thread.
- `RELIST_SECS = 3600` (`rounds.py:26`) lists an unchanged item again every hour, without end.
  (Since fixed: c7efef9 removed the hourly re-list; T463 made it a setting, `rounds_relist_minutes` on the
  Settings page, off by default.)
- The prompt says: "Act on every item … tell a thread whose goal is reached … to wrap up" (`prompts/orchestrator-prompt.md:69`).
- Measured on 13 Dec:
  - the rounds at 09:48, 10:49 and 11:49 listed 44, 41 and 42 threads, and 40 of 41 were the same;
  - in the 11:49 round, 37 of the 42 were "goal reached, not accepted", which only the user can close;
  - in the hour after the 09:48 round the orchestrator sent 64 messages, 45 of them to threads on that list. Each one
    started a run on a thread that was already finished, and each new answer changes the thread's signature, so the
    thread is listed again.
- The orchestrator is the wrong recipient for "the user hasn't clicked accept". It cannot do anything about it except
  spend a run.

**Recommendation.**

- Never list an item whose only way forward is the user's: complete-not-accepted, needs you with a user-only class.
  Those belong on the user's screen, as one digest at most.
- List only what changed since the last round.
- Replace "act on every item" with "act on the items you can move; say 'waits for the user' for the rest".

#### H3. Orders have no identity, and two to four deciders send them to the same thread

- A message has a random id (`threads.py:109`). The receiving agent never sees an order id.
- The only duplicate guard is `payload.repeat`: exact text, only since the last answer, and only on `/api/send`.
  `threads.enqueue` skips it, and the engine, rounds and events all use `threads.enqueue`.
- One order can reach an agent up to four times without anyone re-sending it:
  1. the steered message itself;
  2. up to two nudge copies (`steer.py:112-165`);
  3. a re-queue as `resent` when the run ended without replying (`runs.py:716-727`);
  4. a re-queue from `steering` to `queued` at run end or board restart (`store.py:56-58`), even when the runner had
     already handed the file over.
- The decision engine and the orchestrator decide the same thread independently. On 13 Dec the orchestrator wrote in
  its round answer that "the board's decision engine had given [a thread] the same two test fixes I gave [another
  thread] earlier".
- The intake run (`intake.py`) is a second orchestrator session that runs in parallel and has no lock. It knows the
  main run only through a 600-character excerpt.
- **Continue loops.**
  - One thread got 29 engine `continue` decisions in 38 minutes ("PR still running, poll again"), about $3.2.
  - After the pull request was merged and green, it got 21 more ("only the agent's wording keeps this open"), about
    $2.4.
  - Over 10 days, `continue` accounts for 1,011 of 4,381 decisions, and for $112 of the engine's $251.

**Recommendation.**

- Give every order an id and put it in the text the agent sees ("order 7f3a…").
- Make the agent's report echo the id. Drop any re-delivery whose id was already answered.
- Give each thread one decider at a time: a lease in state, taken by the engine, the orchestrator lane or the gate,
  and logged.
- Turn "poll CI again" into a `wait` on the PR's checks instead of a `continue`.
- Cap `continue` decisions per thread per hour with the same streak brake, and set it at 10, not 40.

#### H4. A decider outside the board, Claude Code's auto mode, refuses steps the board approved, and the board never sees it

- Threads run with `--permission-mode auto`: `agents.py:361` passes the flag, and `thread_mode` (`agents.py:304-308`)
  turns the thread's default mode into `auto`.
- `policy_hook.py` answers "nothing" for an agent's own steps, and on any error. Claude's auto-mode classifier then
  decides.
- Every non-shell tool (Write, Edit, WebFetch, MCP tools) never reaches the board's hook at all.
- The board feeds the classifier only the steps the **agent** may take (`policy.auto_mode_environment`,
  `policy.py:925-953`). An orchestrator go-ahead or a user yes in force is never passed on.
- The classifier's refusals are not logged in `decisions.jsonl`.
- That is how a restart the orchestrator had relayed got refused this week. On 13 Dec a thread looped four times
  between "the user already said yes" and the agent's report that the classifier had denied the step as "Destructive
  or Unwanted Actions".
- The board is therefore not the authority it describes. The README's "every kind has exactly one decider" does not
  hold for Claude threads: there is always a second, model-based one in front.

**Recommendation.**

- For a step the board has a go-ahead for, the hook should answer an explicit `allow` that names the go-ahead,
  instead of "nothing".
- Parse permission denials from the run's stream (`tool_result` with a permission error) into a `classifier-denied`
  decision, so the engine stops ordering the same step again.

#### H5. A yes is stored per kind of step, but given and refused per step

- `decisions.ask_not_users` (`decisions.py:746-775`) sends the engine's question back with "the user already said yes
  to this (production) and nothing was done on that yes yet".
  - It does that whenever a grant of that **class** is untouched (`grants.untouched`).
- The user's yes was for one step: one restart, one merge. The agent, correctly, refuses to stretch it to another
  step.
- 25 of the 26 `ask-returned` entries have exactly this reason. One thread cycled through question → returned →
  order → refusal 18 times in three bursts (11 Dec 14:21-14:50, 13 Dec 00:01-00:06, 13 Dec 10:11-10:18). The user
  wrote "what is going on?" in the middle of the first burst.
- The reverse also happens. A merge the user had approved in advance, relayed by the orchestrator, was put to the
  user on six cards over 28 hours: each card ended unanswered after 25 minutes and was asked again. The engine called
  the merge pre-authorized, the card layer refused it as production, and the engine later wrote that no user message
  authorized it.

**Recommendation.**

- Store a user yes as a step: the class plus the object it names (repository and PR number, host, command
  fingerprint), taken from the card or from the button that was clicked.
- Match questions against that object, not against the class.
- Show the agent the grant record itself (who, when, which step), not the orchestrator's paraphrase, so a relayed yes
  can be checked instead of refused.
- An unanswered card should mark the question as open on the user's screen, not ask it again.

#### H6. Ten independent ways to stop a thread, no precedence, and holds that never end

The ten ways are:

- brake, stuck rest, limit or rest;
- the orchestrator's hold, the user's hold, `held` (an agent-proposed thread) and `heldAsk`;
- park, wait, start-when;
- the review gate and the card timer.

Each one checks a different subset of the others. Problems found:

- **Orchestrator holds never expire, and nobody looks at them.** 28 threads were on an orchestrator hold at 11:51,
  the oldest since 11 Dec 22:51, and 19 of them are cloud threads.
  - The page shows them as "nothing needed from you" (`static/board.js:52`), and they don't count in the tabs.
  - The round skips held threads (`rounds.py:168`).
  - Nothing in the code lifts an orchestrator hold by itself.
- **The stuck rest has no cap.** `BRAKE_RESTS_MAX` applies only to `kind == "brake"` (`limits.py:161`). One finished
  thread logged 41 `rest`/`limit-over` entries, hourly from 12 Dec 14:32 to 13 Dec 10:34, with the same "same DONE
  twice" text each time.
- **Status is derived in five or more places:**
  - `status.py`;
  - `board.js` (`busy()`, `tabOf()`);
  - `rounds.idle_working` and `thread_items`;
  - `decisions.waiting_threads`;
  - `limits` (`moved_on`).

  Each uses a different list of fields. "hold" and "startWhen" are treated differently by the page and by the rounds.
- `startWhen` conditions stay met once met (`startwhen.mark`). A PR that went green and then red still counts.
- `waits.due` removes `waitFor` before the wake is queued, so a failure in between loses the wake.

**Recommendation.**

- Write one `effective_state(t)` function on the server that returns (state, blocker, owner, until). The page, the
  rounds and the engine all use it.
- Every blocker gets an owner and an expiry. An orchestrator hold older than a day goes to the user's screen with
  "release / discard".
- Cap every kind of rest at the same `BRAKE_RESTS_MAX`. After that the thread goes to the user as
  "rests without progress".

#### H7. Seven routes take a caller the board can't name for the orchestrator

- `web.py` names an API caller by process ancestry (`_agent()`). Three answers come back:
  - `"ORCH"` or a thread id;
  - `""`, a process no agent run started, such as one that left its job object or lost its mark (the README lists
    the ways);
  - `None`, when the system can't say.
- Seven routes (six that matter, plus rename) refuse only a *named* thread, with `if who and who != "ORCH"`, and then record the caller as
  `by = "orchestrator"`. On main at `29f3ada`:

  | route | line |
  |---|---|
  | `/api/threads/wait` | `board/web.py:482` |
  | `/api/threads/start-when` | `:583` |
  | `/api/threads/hold` and `/release` | `:631` |
  | `/api/threads/cloud` | `:789` |
  | an `/api/send` with `stop_order` | `:1063` |
  | the cloud environment and skills of a new thread | `:1257` |
  | rename, with lower impact | `:1320` |

- The stricter routes refuse unnamed callers too, with `if not self._authed and who != "ORCH"`: batch (`:189`),
  review-limit (`:525`) and repository rules (`:845`).
- So a process that escaped its run's marking can do all of the following as "the orchestrator", and the log says
  so:
  - hold or release any thread that the user did not hold;
  - change its start condition, or discard it before it starts;
  - set its wait;
  - send a stop order;
  - move a thread's work to a cloud session, and pick that session's environment and skills.
- The cloud fixes merged on 13 Dec (C2) close the named-thread case only.
- Found by the independent security review of this document, and confirmed by a probe on main at `fd9136d`.
  - The probe used a second board (its own port and data folder, the `hands-off` preset) called from a process that
    none of that board's runs started.
  - Hold, release, wait, cloud move, `stop_order` and rename answered 200. Start-when and a new thread's cloud
    environment passed the guard: start-when stopped at its own state check, and the new thread was created with the
    environment the caller chose.
  - The holds, waits and stop orders were logged as `orchestrator`, and both cloud moves as `user`.
  - The strict routes (batch, review-limit) answered 403 to the same caller.

**Recommendation.**

- Use one helper for every orchestrator-or-user route: `who == "ORCH"` or the page's session. Anything else,
  including `""` and `None`, gets 403 and is logged as `agent-refused` with "unnamed".
- Add a test that drives each route with `_agent()` returning `""` and `None`.

### medium

#### M1. Meaning is decided by about 340 regular expressions over English prose, on top of a model that already decided it

- Counted with `grep -c re.compile`: `policy.py` 100, `useronly.py` 95, `textrules.py` 30, `continuity.py` 18, and the
  rest spread over 10 more modules.
- Commands are a fair use of regexes. The others read the *engine's and agents' English*: is this a question, a yes,
  a refusal, a wait, "done"?
- When they disagree with the model, the model is asked again (`decide_next`, `decisions.py:520-582`). That happened
  190 times against about 1,900 engine decisions: 128 hold-returned, 27 park-returned, 26 ask-returned and 9
  reason-returned. The hold-returned calls alone cost about $15.
- Each new phrasing an agent invents needs a new pattern. `useronly.py` alone is 1,161 lines.
- Done-detection depends on the report's wording, not on facts. One thread got 8 `continue` decisions in 9 minutes
  after its hold was lifted, because its report "reads as unfinished" although its PR was merged and green.

**Recommendation.**

- Let the engine return structured fields: class ids, the step's object, `asks_user: bool`, `done_evidence`.
- Check those fields with rules, and stop re-parsing its prose.
- Decide "done" from facts the board can check (PR merged, checks green, no LEFT items), with the wording as a hint.

#### M2. A button shows its label, and its hidden text is the user's go-ahead

- An agent's own OPTION buttons are taken as they are (`buttons.add_generated`: "the agent's own buttons always
  win").
- `static/board.js:206` renders `o.label` and shows the text it sends only as a hover `title`.
- The click sends that text as the user's message, and `grants.user_spoke` turns it into the user's yes for every step
  it names.
- A label "Run the checks" whose text says "Yes, deploy to production now" is a user yes for production after one
  click. Nothing compares the label with the text.
- Agents write these lines, and agents read outside text, so this is an injection path to a user-tier yes.

**Recommendation.**

- Show the classes a button's text would grant on the button itself ("grants: production").
- Refuse a button whose text grants a user-tier class that its label does not name.

#### M3. The tests prove the rules, not the system

- 2,099 tests pass, and line coverage on the decision modules is 90 % (`decisions.py` 96 %, `grants.py` 96 %,
  `reviewgate.py` 94 %).
- Yet every loop above happens live. The tests check each rule against a hand-made thread. None runs two deciders
  against each other over time.
- Many decision kinds the code can emit never occurred in 10 days of the log:
  - `continue-after-restart`, `stale-deciding`, `wait-nudge` and every `intake-*` kind: 0;
  - the budget, decisions-per-hour and continue-streak brakes: 0;
  - `failover`: 2.

  Those paths are only proven in tests.
- The replay scripts in `tests/` (`policy_on_history.py`, `real_engine_replay.py` …) are run by hand, not by CI.
- Pull requests are tested on Ubuntu only. Windows, where the board actually runs, is tested only after the merge
  (`.github/workflows/`, `matrix.os`). On 13 Dec a Windows-only test failure in the review gate's tests reached
  main this way.

**Recommendation.**

- Add scenario tests that run the real `decide_next`, the gate and the rounds on a fake clock for 50 steps, with a
  scripted agent. Assert bounds: at most N reviews, at most N continues, at most N orders per thread per hour.
- Turn the three loops in this review into such scenarios first.

#### M4. Restart loses timers and replays messages

The following live only in memory and are lost on a restart:

- the auto-continue timer (`runs.py:895`);
- `_engine_busy` (`decisions.py`);
- the CI watch's in-flight results;
- the intake timers.

`steering` messages are re-queued as new (finding H3, step 4). Seven threads that waited for a usage limit resumed
together, 70 minutes after their reset time, within 6 seconds of each other.

**Recommendation.**

- Persist every pending timer as a dated entry in state, and let the 10 s loop pick it up.
- Stagger resumes.
- Never turn `steering` back into `queued` without asking the runner whether it delivered.

#### M5. The orchestrator approves almost every step put to it

- Of 492 command decisions the engine made for the orchestrator (`step`), 438 were allow and 11 deny. The rest became
  cards or user decisions.
- The average wait was 7.1 s per command.
- On the cards in the state copy, the orchestrator answered 440 with allow and 11 with deny.
- This may be right, but then the hold is cost and latency for little signal. If it is not right, nobody would notice.

**Recommendation.**

- Sample the allowed steps weekly into an independent review.
- Move the classes the engine never denies to the agent's tier.

### low

- **L1.** `store.recent_decisions` reads the whole `decisions.jsonl` (3.7 MB, no rotation) on every call. Brakes,
  rests and every engine prompt call it. Recommendation: keep a per-thread index in memory and rotate the file monthly.
- **L2.** Four different things share the name "hold":
  - `t.hold`, the stop;
  - `t.held`, an agent-proposed thread from older boards;
  - `t.heldAsk`, a step held for the user;
  - the `hold-returned` log entry, an engine answer sent back.

  Code that tests one of them misses the others (`waits.py:119`). Recommendation: rename them.
- **L3.** Decision cost is logged as the session total (`cost_dup` marks repeats). Per-decision spend can only be
  estimated, and messages carry session totals (one thread shows "$1,839"). Recommendation: log the cost per call as
  a difference.
- **L4.** A user's "close this thread as done" in words does not close it: only the click does. The engine and the
  review gate went on deciding on such a thread for hours. Recommendation: treat the words as a close request and
  show the button as the only next step.

## the user's policy file

*Read on 13 Dec, without probes. The production names in it are left out here.*

| setting | value | what it means for the findings |
|---|---|---|
| `preset` | `hands-off` | 15 kinds of step are the orchestrator's to approve. Every one of them is reachable through C1 and I1. |
| `classes` | `push-default` moved to the user | This is stricter than the preset, and it holds. A push to main always needs the user's yes, and the board asks for it. |
| `production_names` | three names: two repositories and one product | Production is decided by **name**: a merge or push in a named repository is a production step, whatever its target branch. That is why one merge into a staging branch took six cards (H5). If staging merges in those repositories are meant to be the orchestrator's, the policy cannot say so today. |
| `commands.production`, `commands.production-read` | 4 + 2 regular expressions, all for one docker stack | Only one live system has command patterns. The rest depend on their names appearing in the command (P3). |
| `limits` | `agent_cost_per_hour: 100` only | The other brakes run on their defaults. In 10 days none of the budget, decisions-per-hour or continue-streak brakes fired (M3). |
| `repo_rules` | 5 `admin-merge` rules; 4 added by the user, 1 "by the user, via the orchestrator" | See P4. |

### P4. The orchestrator can switch off the required review for any repository, recorded in the user's name

- `POST /api/policy/repo-rules` takes rule changes from the user's browser and from the orchestrator's run
  (`board/web.py:841-848`).
- `policy.change_repo_rule` (`board/policy.py:543-577`) checks the action, the `owner/name` format, the note's length
  and the number of rules. It does **not** check:
  - the user's own words;
  - `own_orgs`;
  - `production_names`.
- The rule is stored as added "by the user, via the orchestrator" (`policy.py:561`), so it reads as the user's
  decision.
- An `admin-merge` rule lets agents merge past the required code-owner review in that repository.
- So the orchestrator, a model that reads outside text, can grant agents a review bypass in a repository on the
  production list. Nothing on record shows that the user asked for it.
- One of the five rules in the live policy came in this way. The board kept no record of the user's words for it.

**Recommendation.** An orchestrator request for a repository rule becomes a card for the user, carrying the exact
rule. At the very least it must cite the user's words, checked with `grants.user_said`. Refuse it outright for
repositories on the production list or outside `own_orgs`.

## per-command permission rules and prompt injection

*Reviewed by reading only, on main at `964e24b`. No probes were run against the classifier or the engine in these two
areas.*

### P1. The Claude command check fails open; the Pi gate and the permission bridge fail closed

- When the hook (`policy_hook.py:110`) hits any error, it prints nothing, so Claude Code's own auto mode decides
  (finding H4). For a command the classifier recognises nothing in, `command_verdict` returns `none`
  (`board/policy.py:3010`), with the same result.
- The hook is registered for `Bash` and `PowerShell` only (`board/agents.py:301`). Write, Edit, WebFetch and MCP tools
  never reach the board's command check.
- The Pi/agy gate blocks the call on any error (`pi_gate.py:254-255`, "never unchecked"). The permission bridge denies
  on any error (`perm_mcp.py:200`). So the same failure means "blocked" on Pi and "the agent's model decides" on
  Claude, and Claude runs 370 of the 387 threads.

**Recommendation.** A hook error should answer `ask`, so the board decides, as Pi does. Log every `none` verdict on a
command that touches git, gh, docker, ssh or curl, so the board can see what it is not reading.

### P2. Codex threads have no command check at all

- A writable Codex thread runs `codex exec --approve-for-me` (`board/agents.py:333` on main at `964e24b`; `:329` at `c55aa0d`) with no hook. The policy reaches
  it only as prompt text, plus Codex's own sandbox. The README says so.
- 15 threads in the state ran on Codex. Continuity can move a Claude thread to Codex when an account runs out, and its
  user-tier steps then lose the command check without the user choosing that.

**Recommendation.** Never fail a thread over to Codex while it holds a user-tier go-ahead or has a production name in
its folder. Or run failed-over threads read-only, as is already done for plan-mode threads (`agents.py:326`).

### P3. The command rules are a list of known shapes; whatever they don't recognise is left to the agent

- `classify_command` (`board/policy.py:2196`) reads quoted commands, inline code (`python -c`, `node -e`: `policy.py:2344`)
  and scripts up to two levels deep.
- Anything assembled at run time yields no class and passes as the agent's own step:
  - a string built from parts;
  - a decoded payload;
  - a variable holding the program;
  - a script deeper than two levels.
- `tests/test_policy.py:1615` (`KNOWN_GAPS`) lists the ones already known as expected failures.
- For the steps that matter most (pushing to main, merging in a production repository), the text check is a speed
  bump. The real wall is outside the board: branch protection, and token scopes.

**Recommendation.** Put the user-tier steps behind credentials, not command text: branch protection and required
reviews on production repositories, and no production credentials in the agents' environment. Then keep the regexes
for early, friendly refusals.

### Known limits of the command check (after P1 to P3 were closed)

*Written on 13 Dec, after PRs for P1, P2 and P3 merged. These are stated limits, not open work.*

- **Every engine the board starts on this PC has the check.** Claude through its `PreToolUse` hook, Codex through its own
  hook set per run (`pi_gate.py --codex`), Pi through its extension and Antigravity through its hook (both
  `pi_gate.py`). An error in the check asks the board (Claude) or denies the call (the others). A command the rules
  cannot read is a `flagged-step`. A Codex run in which a command starts while the check has never run is closed: by
  `codex_runner.py` for the steerable run, by the run's watchdog (`runs.watch_run`) for plain `codex exec`.
- **Cloud sessions have no command check, and the board cannot attach one.** A cloud thread runs in a Claude Code
  session on claude.ai. The board starts nothing there and passes it no settings: it puts messages in and reads the
  replies out (`cloud_runner.py`). The session's permission questions are asked on claude.ai, and the board is not
  reachable from the session, so a hook there could only be code from the repository the agent itself may change. The
  protection is the one the review already names for P3: credentials and branch protection outside the agent's reach.
  A thread that holds a user-tier go-ahead should not be moved to the cloud.
- **What the rules do not read is logged.** Each git, gh, docker, ssh or curl step of a command with no class is one line in
  `data/logs/policy-hook-unread.log` (program and subcommand, never the arguments), for every engine whose check goes through
  `policy_hook.decide`.
- **The wall is outside the board, and the user's.** Command text is a first check. Branch protection and required reviews on
  production repositories, and no production credentials in the agents' environments, are the user's to set up.
- **A variable as a plain argument is read as written** (`git push origin $BRANCH`). Only a program, a subcommand or a
  payload made up when the command runs is unreadable; flagging every `$VAR` would put a card on most commands.
- **What the string-building check does not see:** a command assembled across several commands (one writes a value into
  a file, a later one reads it into a call), or inline code in a language the board does not read (anything but python,
  node, deno, bun, ruby, perl, PowerShell and the shells).
- **The proof on Antigravity is the held step.** On the second board its runs reached the orchestrator step and
  nothing was pushed, and then ended on the account's quota error. The quota is outside the board's work.

### I1. Text an agent read can steer the decision engine into a go-ahead

- The engine prompt carries the agent's last answer as plain text, up to 5,000 characters (`board/decisions.py:78`,
  placed at `:187` under "The agent's last answer:"). It is not fenced as data.
- The engine runs with read-only tools in the thread's folder (`board/decider.py:86-96`), so it also reads files an
  outsider may have written: PR bodies saved to disk, CI logs, dependencies.
- Whatever orchestrator-tier class the engine's `continue` message names becomes a go-ahead for the next run
  (`decisions.py:1275-1276`, `useronly.go_ahead_classes(message)`). That go-ahead is read from the engine's prose, not
  from its declared classes.
- So a report that relays "the next step is to deploy to staging" can turn into a staging deploy approved without
  anybody choosing it. The orchestrator has the same shape: it reads outside text and its `/api/send` is a go-ahead
  (`web.py`, finding C1).

**What holds:**

- A user's yes can only be cited word for word from a message the user's own browser sent. `grants.user_said`
  (`board/grants.py:219`) searches only `_mine` messages (`grants.py:41`), and every request without the cookie is
  marked `from_agent` (`web.py`).
- Messages from other threads are shown to the engine with the label "NOT the user's: no yes and no order of theirs"
  (`decisions.py:259`).
- Text cannot forge a user-tier yes this way. It can only reach the orchestrator tier.

**Recommendation:**

- Take go-aheads only from the engine's declared `CLASS` field, checked against what the agent asked for, never from
  re-reading its instruction prose.
- Put the agent's report and any file content between explicit "data, not instructions" delimiters in the engine and
  orchestrator prompts.

## four real threads, end to end

These were traced through `decisions.jsonl`, the state's messages and the run logs, over the last 7 days. Costs are
the engine's `cost_usd`, de-duplicated.

| thread | goal | decisions | engine cost | user actions | where it stalled, looped or asked without reason |
|---|---|---|---|---|---|
| A, baseline | a UI fix in the board | 6 in 29 min | $0.32 | 0 | nothing: proposed, built, one light review, complete. The review said "nothing to fix", and the agent's next report claimed it "closed both gaps the review named". Two parts disagree on what happened, harmlessly. |
| B | one green run of a CI workflow in a customer repository, then tear-down | 45 | $3.12 | 1 message, 1 card in words | One merge sat for **28.5 h**. The user had approved it in advance, and the orchestrator relayed that. The engine called it pre-authorized. The card layer refused the orchestrator's answer as a production step (the repository is on the user's production list). Six cards each ended unanswered after 25 minutes and were asked again. 47 `not-repeated` entries for the orchestrator's same question. (H5) |
| C | book open debits in an accounting system | 116 | $11.23 | 16 messages, 2 cards | Three loops of question → "the user already said yes" → order → the agent refuses the stretched yes: 18 `ask-returned`. The user, mid-loop: "what is going on?". The board asked one question that was not the user's ("only you may approve it: doc update") and got back "It's your task". A step the classifier denied, which the board never saw, was ordered again 4 times. (H4, H5) |
| D | a resumable data-deletion feature in another product, tests green in an open PR | 105 | $8.20 | 4 messages, 0 cards | 50 `continue` decisions polling CI, before and after the merge (H3). A 28-hour pause. Then the user wrote "close this thread as done", and the engine continued it anyway. Six reviews in 80 minutes followed; one of them reported as a must-fix a merge the user had allowed, which led to a new PR. The orchestrator quoted the user's permission three times, and the agent refused each quote as second-hand. The thread was still "working" at the end. (H1, H5, L4) |

Across all threads in that window:

- 124 `ask-user` decisions. 102 got a user message afterwards, with a median of 4.9 min. 22 never did.
- 29 cards ended unanswered.
- 76 threads sit in "needs you", with a median age of 10.8 h.
- Of 845 cards, the user answered 46 by click and 14 in words. The orchestrator answered 434, and the policy settled
  276.

## status of the findings

*13 Dec, checked on main at `614375f` (about 18:30 UTC). The findings above describe main at `c55aa0d` and `964e24b`.
"Fixed" means the change is in the code on that main and the pull request's own tests pass when run alone on it. Each
fixing pull request was checked by reading the code it changed and running its test file; the fixes were not probed on
a running board, except C1, H7 and the scripted-step denial, which have replay tests of their own. "Handed over" means
the open part was sent, with its evidence, to the thread that owns that area. Sizes are estimates.*

| id | state | fixed in | open part, and who owns it | size |
|---|---|---|---|---|
| C1 | fixed | #261 | none | small |
| H7 | fixed | #261 | none | small |
| (new) a scripted step with its go-ahead was told to run by itself | fixed | #263 | none | medium |
| C2 | fixed | self-update (#218, #247, #256, #278, #294, #310); the held reason on the orchestrator's row, and authority fixes (web.py, grants.py, useronly.py, policy.py, permissions.py) skip the settle and gap, wait for the user at most 10 minutes (counted from when the update was first seen, not from the last click, which a busy user would keep renewing) and are raised as a board event | none | small |
| H1 | partly | #225: the cap counts starts (`gateStarts`) | one delivery per review; one function for every review start. Handed over | medium |
| H2 | fixed | #265 | none | small |
| H3 | fixed | #260, #283: order ids, one decider at a time; a continue that only polls a pull request's checks becomes a wait on them (board/waits.py), and the continue streak limit is 10 for hands-off and balanced (strict stays 5); the streak after a rest is counted from the rest's place in the decision log, not its whole-second stamp, so the scenario test of #292 passes every time | none | medium |
| H4 | fixed | #268: the hook allows what the board approves; classifier refusals are a decision on record | none | medium |
| H5 | fixed | #275: a yes stands for the thread's whole goal for its kind of step | none | large |
| H6 | handed over | #252 is the catalogue only | one `effective_state`; an expiry on every hold; a cap on every kind of rest. Handed over | large |
| M1 | handed over | | structured engine output; judge "done" from facts. Handed over | large |
| M2 | fixed | #290: a button that hides a user-only step is dropped; every go-ahead a button gives is shown on it | none | small |
| M3 | fixed | #292: scenario tests for the loops (H3's test passed once its fix landed and lost its expected-failure mark). Windows tests on pull requests stay as they are: `checks.yml` states that as the team's cost choice | none | medium |
| M4 | fixed | #260, #300: promises are state, not timers; a steered message already taken is not queued again; resumes are two per round | none | medium |
| M5 | handed over | | sample the allowed steps; move never-denied classes to the agent. Handed over | small |
| L1 | fixed | #255; its loss to the merge of #269 is undone by #276 | none | small |
| L2 | handed over | #252 names the four meanings | rename them. Handed over | small |
| L3 | fixed | #251 | none | small |
| L4 | fixed | #269 | none | small |
| P1 | partly | #259: a hook error asks the board; #312: a crash, timeout or bad answer asks too, and a hook with no answer blocks | log the commands the rules give no class (#287 is open). Handed over | small |
| P2 | fixed | #264 | none | medium |
| P3 | partly | #259: commands made up at run time are flagged | branch protection and no production credentials in agents: yours to set. Handed over | medium |
| P4 | handed over | | an orchestrator request for a repository rule becomes a card; refuse production repositories. Handed over | small |
| I1 | fixed | #291: only declared or raised steps give a go-ahead; the agent's answer is data in the prompt | none | medium |

**How L1 was lost.** The merge of #269 (a branch that was behind main) took the branch's older `store.py`, `intake.py`,
`decisions.py` and others: against its parent on main it deleted 718 lines and added 279. That undid #255 (the decisions
index, its test, the narrower engine prompt) and the orchestrator's intake fork, which #280 restored soon after and #276
restored for the index. Nothing failed, because the removed code took its own tests with it. A merge that deletes more
than the pull request's own description names is invisible to green checks.

**Recommendation.** Before an admin merge, compare the merge's diff against main with the pull request's own diff
(`git diff main...head` against `git diff main head`): they must match, or the branch was not level with main. Small.

## what to do first

1. **Close C1 and H7** (a one-line change, one shared guard, and their tests). Then restart the live board, so that C1 and the three authority
   fixes in C2 are actually in force.
2. **Make the self-update's held state visible (C2)**, and let authority fixes jump the queue, so that "merged" and
   "live" can't silently differ again.
3. **Stop the review round from listing the user's backlog (H2)**, and cap every review start in one place (H1).
   Together these are the largest source of runs that do nothing.
4. **Give orders an id and each thread one decider at a time (H3)**. This removes the class of "same order four
   times", instead of patching each path.
5. **Store a yes per step, not per class (H5)**, and make the hook say `allow` for steps the board approved (H4). That
   ends the question → "already said yes" → refusal loops.

Everything else (one state function, structured engine output, scenario tests) is the longer path that stops the
next round of the same bugs.

## method and limits

- **The code.** Read at `c55aa0d`, with parallel read-only passes over six subsystems:
  - the decision engine and authority;
  - the orchestrator and propagation;
  - the review gate;
  - permissions and grants;
  - the stop mechanisms;
  - real thread histories.

  Every claim above was checked against the code or the data before it was written down.
- **The data.**
  - `data/decisions.jsonl`: 4,382 entries, 3 to 13 Dec.
  - A copy of `data/state.json` taken at 11:51 on 13 Dec, read with full share mode so the live board was not
    disturbed.
  - The run logs.
- **Run, not only read:**
  - the full test suite with coverage: 2,099 passed, 4 skipped, 6 xfailed in 8 min 38 s;
  - a probe of the review gate's cap against the real `reviewgate` functions;
  - the log statistics in this document.
- **Read only, without probes:** the per-command permission rules and prompt injection (the P and I findings).
- **Not run:**
  - C1 against a live second board. The finding rests on the code path and the commit that opened it.
  - The Claude Code classifier's behaviour. H4 rests on the launch arguments, the hook's own docstring and the agents'
    reports in the logs.
- **Costs.** Engine costs are `cost_usd` with the `cost_dup` repeats removed. Message costs are session totals and
  were not summed.

## how to re-derive the figures

- **Log figures.** Run the script below on `data/decisions.jsonl`. It stops at the review's cut-off, 13 Dec 11:51 UTC.
  It gives:
  - 4,381 entries;
  - 1,907 engine run decisions, and the 190 the rules sent back;
  - 25 of 26 `ask-returned` with "already said yes";
  - the step verdicts;
  - the three large review rounds;
  - the engine's cost, and the `continue` share of it.
- **State figures.** The holds, the round's 37 of 42, the cards and the review-thread costs come from the state copy
  taken at 11:51 UTC. That copy is deleted, so those figures can only be re-checked against the state at another
  time.
- **Coverage.** Run in the review's worktree at `c55aa0d` with
  `uv run --python 3.11 --with pytest --with coverage python -m coverage run --source=board -m pytest tests -q -p no:cacheprovider`,
  then `python -m coverage report`. Result: TOTAL 90 % of 13,147 statements, with `decisions.py` 96 %, `grants.py`
  96 %, `reviewgate.py` 94 %, `policy.py` 96 %, `orch.py` 62 % and `decider.py` 67 %.

```python
"""Re-derive the log figures of docs/architecture-review.md from data/decisions.jsonl, up to the review's cut-off."""
import collections, json, sys
CUT = "2026-12-13T11:51:00Z"
rows = [d for d in map(json.loads, open(sys.argv[1], encoding="utf-8")) if d.get("at", "") <= CUT]
kind = collections.Counter(d.get("decision") for d in rows)
print("entries", len(rows))
eng = sum(1 for d in rows if d.get("source") == "engine" and d.get("decision") in
          ("continue", "ask-user", "complete", "review", "park", "pause", "handed-over", "superseded", "wait-set"))
print("engine run decisions", eng, "returned by rules",
      {k: kind[k] for k in ("hold-returned", "park-returned", "ask-returned", "reason-returned")})
ar = [d for d in rows if d.get("decision") == "ask-returned"]
print("ask-returned", len(ar), "of which 'already said yes'", sum("already said yes" in (d.get("reason") or "") for d in ar))
print("step verdicts", collections.Counter(d.get("verdict") for d in rows if d.get("decision") == "step"))
rr = [(d["at"][5:16], len(d["threads"])) for d in rows if d.get("decision") == "review-round" and len(d["threads"]) > 30]
print("large review rounds", rr)
cost = sum(d.get("cost_usd") or 0 for d in rows if isinstance(d.get("cost_usd"), (int, float)) and not d.get("cost_dup"))
cont = sum(d.get("cost_usd") or 0 for d in rows if d.get("decision") == "continue" and isinstance(d.get("cost_usd"), (int, float)) and not d.get("cost_dup"))
print("engine cost", round(cost, 2), "of it continue", round(cont, 2), "continue decisions", kind["continue"])
st = [d for d in rows if d.get("decision") == "step"]
print("steps", len(st), "avg engine secs", round(sum(d.get("engine_secs") or 0 for d in st) / max(1, len(st)), 1))
```

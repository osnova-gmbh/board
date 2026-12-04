# Task: replace the board's blind "keep going" with a decision engine

You work on the local board (this folder)
(`server.py`, `index.html`, `authority.md`). It runs at http://127.0.0.1:7820 and drives one Claude agent per thread.
Read `server.py` fully before changing anything: `read_run`, `needs_decision`, `review_kinds`, `decide`,
`parse_decision`, `affirms_user_only`, `enqueue`, `start_review`, `recent_decisions`, and the `AUTO_LIMIT` block.

## The problem

When a run ends with NEEDS YOU "nothing" and the goal not reached, `read_run` queues a fixed message:
"Keep going toward the goal (automatic …): nothing needed the user …". It does this up to `AUTO_LIMIT` (5) times in a row.
That message carries no judgment: it doesn't look at what the agent just did, whether it is making progress, whether it
is going in circles, or what the best next step is. It also looped on the orchestrator row (ORCH) until ORCH was excluded.
Only the stop path ("needs a decision") goes through the decider (`decide`, a read-only Codex run with `authority.md`).

## The goal

Every time a thread's run ends without the user being needed, one decision engine decides what happens next,
with real reasons. No fixed "keep going" text is ever sent again.

## What the engine does

1. **Input**, for one thread: goal, where it stands, LEFT, NEEDS YOU, CHECKPOINT, GOAL REACHED, the last answer
   (without its OPTION lines), the last 3–5 answers' DONE lines, the run's cost and duration, recent decisions for
   this thread (`decisions.jsonl`), standing approvals, `authority.md`, and the review rules (`review_kinds`).
2. **Read-only checks** the engine may run: git status, log and diff of the thread's folder, test output files, the
   files the agent says it changed. It changes nothing.
3. **Exactly one decision**, chosen from:
   - `continue`: one precise next instruction written for this thread, naming the concrete next step and how to check
     it. Never a generic "keep going".
   - `review`: an independent review of a named kind (security, quality, architecture, approach), with the reason.
   - `ask-user`: a short question in plain words plus 2–3 OPTION buttons, when only the user may decide
     (the `USER_ONLY` list, money, business choices) or the authority file doesn't cover it.
   - `complete`: the goal looks reached. Mark the thread complete so the user confirms with "move to done".
     Don't send it more work.
   - `pause`: no real progress (the same DONE twice or more, rising cost with nothing new, or the same error again).
     Stop, and tell the user in one line why it's stuck and what would unblock it.
4. **Output contract**, parsed like `parse_decision`:
   `DECISION: continue | review | ask-user | complete | pause`, `REASON:` (one short sentence: the authority rule or the evidence),
   `MESSAGE:` (for continue), `REVIEW:`, `ASK USER:`, `OPTION: label | message` (2–3, for ask-user; the label is 2–4 plain words, at most 30 characters), `NOTIFY:` (optional).

## Hard rules (keep or tighten what exists)

- Never for ORCH. The orchestrator waits for the user by design.
- Keep `affirms_user_only` on every outgoing message. Push, merge, deploy, publishing, sign-ins, credentials, spending,
  real emails, real customers and live systems always become `ask-user`. Standing approvals can't override that list
  unless the user wrote that exact action in the approval.
- Brakes: at most 12 engine decisions per thread per hour (`DECISIONS_PER_HOUR`), at most 5 `continue` in a row
  without a user message (no limit on fix rounds: the user, 3 Dec). When a brake hits, the thread goes to `ask-user` with the reason.
- A failed engine call (empty reply, no valid decision, an error) is retried up to 3 times (20 s, 60 s, 180 s); only then
  does the thread come to the user, with a NEEDS line saying the engine is failing. A usage limit is not retried.
- Budget: a per-thread spend cap per hour (default $5, set at the top of `server.py`), counted from each run's
  `total_cost_usd`. Over the cap → `pause`, with the amount spent.
- A user message always wins: if the user wrote to the thread while the engine was deciding, drop the decision
  (`superseded`), as `decide` already does.
- One engine run per thread at a time, and never while the thread's own agent is running.
- Every decision goes to `decisions.jsonl` with its inputs summary, decision, reason and cost.

## The board page

- Show the engine's latest decision on the row in a few words, e.g. "orchestrator: continue · fix the failing auth test"
  or "orchestrator: paused · same error 3 times".
- For `pause` and `ask-user`, the row's action column must show the buttons; never leave a waiting thread without one.
- A small "why" link opens that decision's REASON.

## How to work

- Write the engine as one function (e.g. `decide_next`) and route both paths through it: the old keep-going branch
  and the existing `needs_decision` branch. Remove the fixed "Keep going toward the goal" text.
- Back up `server.py` and `index.html` into `backups\` with a timestamp before editing. Write patch files with the
  Write tool, never through a bash heredoc (it breaks backslashes in regexes).
- Test without spending: unit-test the parsing and the brakes with fake inputs, and test the routing with a fake
  engine reply. One real engine call on one idle thread only after those pass.
- Restart the board server only when no run is going (`data\restart-when-idle.ps1 -OldPid <pid>`). It refuses to
  start a second server.
- No push, merge or deploy. Don't touch the threads' own repositories.

## Addition (user, 2026-12-03): a sixth decision, `spawn` (probe threads)

When the next step needs evidence or an experiment before deciding, the engine may create a probe thread.
Today nothing creates threads automatically: only `new_thread()` (via `POST /api/threads/new` or `/api/threads/from-text`).
`NOTIFY` only messages threads that already exist.

1. **Output line**, parsed in `parse_decision`: `SPAWN: <title> | <folder> | <question to answer> | <what counts as evidence>`.
2. **The board** calls `new_thread()` with kind `probe` and `spawned_by: <parent>`. The probe's first message comes from a
   fixed template: "Find out <question>. Collect evidence: <evidence>. Experiment only in your own sandbox; change nothing
   outside it. End with RESULT / EVIDENCE / CONFIDENCE lines" plus the usual summary lines. The parent shows
   "waiting for probe <id>" and gets nothing else meanwhile.
3. **When the probe finishes**, `read_run` takes its RESULT / EVIDENCE / CONFIDENCE and sends them to the parent as
   "Orchestrator (from <probe>): …" through `enqueue()`. Then it marks the probe complete; the user confirms with
   "move to done". The parent continues with the evidence, through the engine as usual.
4. **Limits, enforced in the server, not left to the model:**
   - folder: the parent's own folder or a scratch folder under board-local\data\probes; never other repositories
   - at most 1 running probe per parent, 2 at once across the board, 5 per day
   - cost cap per probe (default $2, constant at the top of server.py): over it, stop and report what it has
   - read-only by default; experiments only in its own labelled Docker sandbox (`authority.md` rule 2)
   - `affirms_user_only` applies to its first message and to what it reports back: push, deploy, credentials, spending
     and live systems stay with the user
   - never from ORCH, and a probe can't spawn probes
5. **Board page:** probes are normal rows marked "probe for <parent>", sorted right under their parent; they can be
   stopped, and "move to done" closes them.
6. **Tests:** cover the SPAWN parsing, every limit (folder, counts, cost, no nested spawn, not from ORCH) and the
   result hand-back, with fake inputs first. Run one real probe only after those pass.

## Addition 2 (user, 2026-12-03): push events to the orchestrator (ORCH) instead of polling

> **Changed by the user (2026-12-03, 16:39): items 2 and 3 below are replaced.** Fixed timing ("2 minutes", "4 per hour")
> is out: how fast ORCH hears about an event depends on its importance. The engine picks a level per event
> (`IMPORTANCE:` line) by rules derived from `authority.md`; levels, their delays and the rules live in
> `board-settings.json` and are filled into the engine's prompt. Today: `now` (at once), `soon` (10 min), `digest` (1 h).
> When the most urgent waiting event is due and ORCH is idle, ONE message carries every waiting event, most urgent first;
> nothing is dropped, a repeat can only raise urgency, a running ORCH turn is never interrupted. Items 1, 4, 5 and 6 stand
> (item 6's tests: importance levels and delays instead of the 2-minute window and the hourly limit).

ORCH is a one-shot run per message, so it can't listen. The board pushes events to it instead.

1. When the engine decides `ask-user`, `pause` or `complete` for a thread, record an event:
   thread id, title, decision, the one-line question or reason, and the time. Never for ORCH itself; probe threads count
   under their parent.
2. **Batching:** collect events for 2 minutes after the first one, then queue ONE message to ORCH through `enqueue()`:
   "Events (board, HH:MM): T07 asks you: … · T12 paused: … · T05 complete: …". Give it a flag (`event: true`) so the
   engine never decides on ORCH's answers to it, and the duplicate-text check can't drop it (include the time).
3. **Limits:** at most 4 event messages to ORCH per hour. Events beyond that wait for the next allowed slot and are
   merged into it, never dropped. If ORCH is running, wait until it's idle and send one merged message.
4. Write the pending events to state, so a board restart doesn't lose them.
5. **ORCH's side:** add a short section to `orchestrator-prompt.md`: on an "Events (board, …)" message, give the user an
   overview line per event, and only act within its existing rules (it may send a thread work only when the user asks).
6. **Tests:** with fake inputs: batching window, the 4-per-hour limit with merging, never about ORCH, survives a
   restart, and not sent while ORCH is running.

## Addition 3 (user, 2026-12-04): decide more, ask less

- **The orchestrator decides within `authority.md`.** ORCH gets the file with its instructions, and the engine applies
  its rules 9-12: optional extras, small defaults, the thread's own cleanup, and items the user already put off. A
  thread's NEEDS YOU is its request, not a verdict; an optional extra is not a product choice.
- **Optional and deferred items never withdraw `complete`.** The completion checks (own summary lines, LEFT line, open
  items in the answer, the later summary check) look only at required items: text marked optional, beyond the goal, or
  put off by the user is left out (`blocking_part`). An engine `complete` whose REASON names what's left as optional or
  deferred is taken as given. The engine lists those items as OPTION lines.
- **A met goal sits in "done".** The thread shows "accept as done" first and the extras as buttons beside it.
- **A blocked continue is split, not dropped.** When `affirms_user_only` blocks a continue, the decision log keeps the
  blocked step; the thread gets the part it may do, and once that run ends the board asks the user exactly the
  held-back step, with a "yes: …" and a "not now" button. When nothing is left to do, it asks at once. The row never
  says only "a decision".
- **REASON is one short sentence.**

## Done when

- Engine decisions `ask-user`, `pause` and `complete` reach ORCH as one batched event message within the limits, and
  the tests above pass.
- A `spawn` decision creates exactly one probe within the limits, the result goes back to the parent, and the tests above pass.

- No "Keep going toward the goal" message can be produced any more (grep proves it).
- A finished run with nothing for the user produces exactly one logged decision with a concrete reason, and the
  thread acts on it.
- The brakes and the user-only list are covered by tests that pass.
- The row shows the latest decision, and every waiting thread has action buttons.
- Report: what changed (files, functions), test output, and one real example decision from the log.

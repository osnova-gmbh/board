# Task: replace the board's blind "keep going" with a decision engine

You work on the local board (this folder)
(`server.py`, `static/index.html`, `authority.md`). It runs at http://127.0.0.1:7820 and drives one Claude agent per thread.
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
   - `ask-user`: a short question in plain words plus usually 3 OPTION buttons (up to 6 when distinct choices
     genuinely help, primary recommended action first), when only the user may decide
     (the `USER_ONLY` list, money, business choices) or the authority file doesn't cover it.
   - `complete`: the goal looks reached. Mark the thread complete so the user confirms with "move to done".
     Don't send it more work.
   - `pause`: no real progress (the same DONE twice or more, rising cost with nothing new, or the same error again).
     Stop, and tell the user in one line why it's stuck and what would unblock it.
4. **Output contract**, parsed like `parse_decision`:
   `DECISION: continue | review | ask-user | complete | pause`, `REASON:` (one short sentence: the authority rule or the evidence),
   `MESSAGE:` (for continue), `REVIEW:`, `ASK USER:`, `OPTION: label | message` (prefer 3, up to 6 when distinct choices help, primary recommended action first; the label is 2–4 plain words, at most 30 characters), `NOTIFY:` (optional).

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
- Back up `server.py` and `static/index.html` into `backups\` with a timestamp before editing. Write patch files with the
  Write tool, never through a bash heredoc (it breaks backslashes in regexes).
- Test without spending: unit-test the parsing and the brakes with fake inputs, and test the routing with a fake
  engine reply. One real engine call on one idle thread only after those pass.
- Restart the board server only when no run is going (`scripts\restart-when-idle.ps1 -OldPid <pid>`). It refuses to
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
5. **ORCH's side:** add a short section to `prompts/orchestrator-prompt.md`: on an "Events (board, …)" message, give the user an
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

## Addition 4 (2026-12-04): done means nothing left, and a parked state

The user's report: notifications to accept threads as done that were not finished. In the log, 49 of the 52
`complete` decisions were for answers that still listed something open, in their own LEFT or NEEDS YOU line or in
their note (`python -I tests\done_check_on_history.py` replays the check over the log). The cause was the second
point of Addition 3: the engine had no decision for "not finished, but nothing is needed now", so such threads became
`complete`, and a REASON that called the rest "optional" or "deferred by the user" switched the board's checks off.
This addition replaces that point; the third point ("a met goal sits in done") now holds only for a goal with nothing
left.

- **`complete` needs the agent's own words.** The board offers "accept as done" only when the agent's last answer says
  GOAL REACHED: yes, NEEDS YOU: nothing (or only "close it") and LEFT: nothing, and neither its text nor the note
  written from it names anything open (`textrules.not_finished`). An optional extra, an item the user put off, and
  anything untested, unproven or uncommitted is something left. Nothing the engine writes waives this.
- Treat paired `STATUS: COMPLETE` and `REMAINING ORIGINAL WORK: NONE` as a claim of goal reached with nothing
  left. Verify it against the original request, evidence and open items as usual. Never continue for phrasing alone.
- **The engine is told first.** Its prompt carries the result of that check. When the answer is not finished,
  `complete` is not among the choices, and the engine picks by who can move what is left: `continue` (the agent),
  `ask-user` (only the user, not asked yet) or `park`. No second engine call is needed.
- **A seventh decision, `park`.** Not finished, and nothing is needed from anyone now: everything left was put off by
  the user, waits for something outside the thread, or is an optional extra. The thread gets the `parked` mark, leaves
  "needs you" for its own "parked" tab, asks nothing, and keeps its buttons, none recommended. Its next run, or the
  user closing or reopening it, takes the mark off. ORCH hears of it as a digest.
- **Only the agent's own question is a question.** When a `complete` still arrives for an unfinished answer, when the
  note lands later and names something open, or when a stale mark is found at start, the thread asks what its agent
  asks for now on its NEEDS YOU line, with the agent's own buttons as the answers. Otherwise it is parked. A NEEDS YOU
  line that says nothing settles it: a question found only in the text above it is not asked (in the log all four of
  those were none, like "Your decision is recorded."), and only an answer without its closing lines is read for one.
  An ask the agent itself dates to later ("Later: approve removing the old images when satisfied") is no question
  now. The note writer's "your call" is never a question by itself, and items marked optional or put off are never
  asked again (the first point of Addition 3 stands).
- **Old made-up questions go at start.** Before this addition the board made up a question when an answer was not
  finished: "Not finished yet: … What should happen with that?", or a sentence of the answer or its note shown as if
  it asked ("Your decision is recorded."). A waiting row that still shows one is judged again at start by the same
  rule (`summaries.recheck_made_up_questions`), unless the user or a newer run has moved the thread on since. A
  "compacted" line is never taken for the thread's last answer.
- **Agents are told how to write LEFT.** Everything still open goes there, with "optional:" and "deferred by you:" on
  those items, and exactly "nothing" only when nothing at all is open.
- **What counts as open in the text and the note (5 Dec).** The first day live showed both errors. T70 was kept from
  being done by "356 passed, 1 skipped, 0 failed" in its answer, and T65 was offered as done while its note said "Not
  checked: whether the next Codex run picks up the fix". Measured on the log, a wording rule over a whole answer was
  wrong three times out of four on answers whose closing lines said finished. So:
  - The answer's own text counts only when it calls something open outright ("still open", "not done", "is still
    pending", "still unproven", "not yet tested"). Failure counts, "still needs" and "open point" are no longer read.
  - The note's writer reads the whole report and has to say, in a field of its own (`open`), what the report itself
    states as not done, not proven, not checked or put off, and nothing the report does not state. The board shows
    it as the note's last line ("Still open: …") and reads it there.
  - In the note, a sentence that starts with a gap label counts: all 110 labels the writer has used for a gap or a
    decision in 586 notes ("Not checked:", "Still to do:", "Unproven:", "Left:", "Next:", "You decide:"), and no
    others ("Unit tests:", "Left untouched:", "Risk:", and "Still needs your OK:", which names a standing limit).
    A gap that only mentions a release stays a gap; only the bare fact "not pushed yet" and the note writer's own
    push question are waved through.
  - The decision waits for the note (up to a minute) when the answer looks finished, so the engine sees what the
    note names and can send the agent to close the gap instead of the thread being parked after the fact. Any other
    answer is decided at once (`decisions.wait_for_note`). `python -I tests\real_note_replay.py T65 T70` writes real
    notes for past answers with the current prompt and shows the check's verdict.

## Addition 5 (user, 2026-12-05): a policy decides who decides

The user's report: the orchestrator almost never handled tasks itself, and the tab for threads that
were put aside explained nothing. Measured on one day of the log: 178 questions to the user, of which 32
ask for a step the user keeps for themselves; 79 repeats of an open question; all 45 permission cards ever shown were
allowed. `prompts/decision-paths.md` holds the patterns, the sixteen paths made from them, and where each is enforced.
This addition replaces the "user-only list" of the hard rules and the "always passed to the user" list of
`authority.md`, and tightens `park` from Addition 4.

- **Three deciders, one table.** Every kind of step has a class (`board/policy.py`), and every class belongs to the
  thread's agent, the orchestrator or the user. `policy.json` picks a preset (`hands-off`, `balanced`, `strict`) and
  may move single classes, name the user's production systems and add command patterns. `strict` as shipped is the
  board as it was before this addition.
- **Commands are checked before they run.** `board/gates/policy_hook.py` reads every shell command of an agent: a step of the
  agent's own passes, anything else comes to the board (`permissions.route`). A step of the orchestrator's is decided
  on the spot by the engine while the command waits (`board/steps.py`); only a step of the user's becomes their card.
- **Go-aheads.** The user's own message that names a step, their yes to a question about it, or their click on a card
  is their go-ahead, for the whole outcome, in the run that carries it out. The orchestrator's instruction is the
  go-ahead for the steps of its own classes that it names (`board/grants.py`).
- **A question is the user's only when its class is.** An `ask-user` that names no class of the user's goes back to
  the engine once; when it asks again, the board takes the first choice on the table and writes it as an assumption.
  The engine names the class (`CLASS:`), and may point to the user's own words for a yes they already gave
  (`USER SAID:`, checked word for word).
- **A no is an answer.** A refused card stands for its step and its kind until the user writes to the thread again:
  the board refuses a repeat by itself, the engine may not send the agent to it or ask about it again, and the agent
  is told that the user refused the step, not that a tool is blocked.
- **A thread waits only on a ground.** `park` needs the user's own words that put the rest off (`PUT OFF:`, checked),
  their no on a card, or something outside the thread (`PUT OFF: outside`). Without one the park goes back to the
  engine once; then the board sends the agent on to do, decide or drop what its report lists, once. After that the
  thread rests and its row says "kept open by its report". An engine `complete` for a report that still lists
  something is sent back to the agent once in the same way, instead of being parked. The ground is stored on the
  thread (`parked.on`, `parked.why`) and shown on its row.
- **Limits are settings.** How many steps in a row, how many decisions an hour and how much an hour a thread may
  spend come from the policy (`limits`), not from constants.

## Done when

- No thread whose last answer still lists something open is offered as done; it asks its agent's own question or is
  parked (tests `DoneMeansNothingLeft`, `NotDoneIsParked`, `Parked`, `SummaryArrivesLate`).

- Engine decisions `ask-user`, `pause` and `complete` reach ORCH as one batched event message within the limits, and
  the tests above pass.
- A `spawn` decision creates exactly one probe within the limits, the result goes back to the parent, and the tests above pass.

- No "Keep going toward the goal" message can be produced any more (grep proves it).
- A finished run with nothing for the user produces exactly one logged decision with a concrete reason, and the
  thread acts on it.
- The brakes and the user-only list are covered by tests that pass.
- The row shows the latest decision, and every waiting thread has action buttons.
- Report: what changed (files, functions), test output, and one real example decision from the log.

Operational code/config changes require live behavioral verification. A read-only research or report thread makes no such change: never order it a live trial, and its scope notes and 'could not check' disclosures are no open work. Reject GOAL REACHED when live, queue, integration or runtime trials were skipped, deferred or called outside scope. Return continue with an instruction to run the trial. Pure mocks, FakeRequest, stubbed handlers and source-text assertions alone are insufficient when a real local server, git repository or SQLite database can exercise the behavior.

For a delivered read-only assessment, use the original user's assignment to distinguish required deliverables from
adverse findings about the assessed subject. When that assignment explicitly permits blocked results, a documented
finding or release HOLD can be the completed result. Check all requested reports, citations and performed evidence;
do not repeat an operational trial merely to turn an allowed finding green. Missing deliverables, unsupported claims,
required trials, actual operational changes, independent reviews and user approval/closure requirements remain gates.
The report's scope assertion or a research label cannot authorize an exemption.

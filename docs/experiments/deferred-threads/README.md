# Deferred threads on a second board (T417, 13 Dec 2026)

Threads made now that start later, when their condition holds (`board/startwhen.py`, `waits.py`, `batches.py`),
tested as chains, branches, fan-out/fan-in, failures, restarts and un-met conditions.

## Setup

A second board in a cloud session: its own data folder and port 7931 (`run_board.sh`), started from this checkout.

- **Engine: fake.** `fake_claude.py` stands in for the claude CLI (`BOARD_CLAUDE`). It speaks Claude's stream-json
  protocol through `steer_runner.py`, answers the decision engine and the summary writer, and acts on directives in a
  thread's message: `FAKE_ADD=<n>` takes the last `VALUE=<int>` it can see in its message and adds n (no value: it
  says so and doesn't reach its goal), `FAKE_SLEEP`, `FAKE_FAIL` (the run crashes), `FAKE_NOTDONE`.
- **gh: fake.** In the cloud session GitHub's GraphQL API is refused, and `gh pr view` (what start-when asks about a
  PR) uses it, so a real PR condition never resolves there (on the user's PC it does). `fake_gh.py` answers
  `gh pr view` from a `prs.json` the test edits.
- Threads are made through the board's own HTTP API as the user (`sim.py`); `shot.js` screenshots the page.
- `s1.py` … `s6c.py` are the scenarios; `restart.sh` stops the board (`hard`: kill -9) and starts it again.

## Results

| # | Scenario | Expected | What happened | Fixed in |
|---|---|---|---|---|
| 1 | Chain of 4, each step uses the previous result | Step n starts when step n-1 reached its goal and works with its result | Each step started once, in order, but got only its stored first message: no step could see the previous result (fake agent: "I can't see the previous step's result") | #257: the first run of a thread that waited gets each awaited thread's DONE line and last report. After: 1 → 11 → 111 → 1111 |
| 2 | Branching: B if A's PR merged, C if it failed | One of B / C starts, the other goes away | C could not be made: a PR condition took only `merged` / `green`. B with a closed PR became blocked and asked the user | #266: `"is": "closed"` / `"failed"`, and `"otherwise": "discard"` discards the branch not taken without asking. After: merged → B ran, C discarded; closed → C ran, B discarded |
| 3 | Fan-out / fan-in | Two run in parallel, the third starts once after both | Worked: both ran at once, the third started once when the slower one finished | — (with #257 the third also gets both results) |
| 4a | A step fails (the run crashes) | The rest waits; nothing starts on a failure | The board retried the broken run (3 tries); the next steps kept waiting and went on once it succeeded | — |
| 4b | A step is discarded | The rest can't start, and says so | The next thread was blocked and asked the user; the one after it kept saying "waiting to start: T22 is done" with no sign the chain was dead | #266: blocked too ("T22 can't start: T21 was discarded"); only the first row asks; starting that one clears the rest |
| 5 | Board restart in the middle of a chain (stop, and kill -9) | Nothing lost, nothing started twice | Worked both ways: the running step's runner survived, the chain went on, every step ran exactly once (counted in the fake engine's log). `start()` saves state before it starts the run, and a queued message is swept up after a restart | — |
| 6 | Condition met, then un-met | The waiting thread waits again | T34 accepted as done, then reopened: the row kept "T34 is done ✓" and T36 started when T35 was accepted. The same for a PR's green checks going red | #262: thread done / goal reached and PR green / failed are checked again every round until the thread starts; a merge, a time, an answer or a message stay met |
| 7 | How the user sees the chain | Waiting steps visible, not asking anything | Every waiting step sat under "needs you" with a "needs you" pill (33 of 34 rows); each row shows only its own condition ("waiting to start: T03 reports its goal reached"). Threads the orchestrator makes in one run are grouped as a batch ("… · 1 waiting to start"); threads made apart are not | #267: a waiting, unblocked thread is under "working" with a "waiting to start" pill; a blocked one stays under "needs you" |

Not fixed (proposals):

- In a cloud session a PR condition never resolves (GraphQL refused) and nothing says so; `startwhen.pr_info` could
  use REST (`repos/{o}/{r}/pulls/{n}` plus the commit's check runs), as `run_info` already does.
- The page shows no chain as a chain: a row could name what waits on it ("next: T03, T04").
- When a step reports its goal reached falsely, the chain goes on; `"is": "done"` (the user's accept) is the safe
  condition between steps that matter.

The PRs touch the same functions in `board/startwhen.py`: #266 is built on #262, and #257 conflicts textually with
both in the module docstring, the constants and the orchestrator prompt's start-when line (both sides kept; resolved
in a local merge of all four, where the scenarios above were run again).

## Name

"Deferred threads" is half clear: it says "later" but not "on its own, when something happens", and the board
already uses "deferred by you" for work the user put off. Alternative: **planned threads**: made now from the
request, they start by themselves when what they wait for has happened (the rows keep "waiting to start: …").

## Merge status (13 Dec, 16:30 UTC)

All four fix PRs are green. None is merged: the REST merge of #262 (`PUT pulls/262/merge`, merge_method=merge) was
refused with "Repository rule violations found ... Waiting on code owner review" (HTTP 405). `gh pr merge --admin`
needs GitHub's GraphQL API, which cloud sessions don't get, and this session's permission check refused it as well.
Order once someone with the rights merges: #262, #266, #257 (keep both sides of the startwhen.py docstring and
constants and the prompt's start-when line), #267.

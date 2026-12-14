# Board audit, 13 Dec 2026 (~02:30 local), 83 open threads (37 working, 46 needs you)

Sources: data/state.json, data/decisions.jsonl (2,103 decisions since 11 Dec), data/logs, live replay of the close check
over all 2,396 stored answers. The page itself refuses a browser an agent starts (agent boundary), so the screen part is
read from the data the page renders, not from screenshots.

## Findings, ranked by harm

1. **The close check misreads finished answers -> continue loops, then "do you want to close it?" to the user.**
   192 of 639 engine "continue" decisions since 11 Dec say only the closing wording keeps the thread open
   (T116 x19, T114 x16, T179 x11, T142 x10, T181 x10, T115 x9, T188 x9, T118 x9, T192 x9 ...). 29 threads got 5+
   continues within 30 min. After six, the engine pauses and the round puts it to the user (T114, T116, T142 "the board's
   wording check keeps refusing to close it"). Causes, all in `board/textrules.py`:
   - bold title-case labels inline: `- **Left:** nothing. **Needs you:** nothing. **Goal reached:** yes.` -> no GOAL
     REACHED line found (T116).
   - a bare `GOAL REACHED` ending the answer, value never written: `LEFT: nothing. GOAL REACHED` (T142, 8 answers).
   - `LEFT:` written with nothing after it: read as "no LEFT line" (T15, T128, T181, T185, T187, T188).
   - the note writer's `Your call: press accept on the board yourself` counted as an open question (T114).
   **Fixed: PR #173, merged as 0cba997 (admin merge commit); PR checks green, main run 49054208558 green (lint, ubuntu, windows).** Replay: 33 stored answers change from "open" to "finished", all of them really finished;
   none goes the other way.

2. **24 rows in "needs you" ask nothing.** status `need`, `needs` empty, not parked, not complete: the experiment threads
   T176-T195, T196, T198, T199, T241 (last update 11-12 Dec). With fix 1, the ones whose LEFT line was empty now read as
   finished; the rest are the user's own experiments (draft PRs kept open by design) and stay. Proposed follow-up: a row
   with nothing asked and nothing parked shows under "working/resting", not "needs you"; or one batch "accept all
   finished experiment threads" button. Not fixed here (UI + state semantics, own thread).

3. **"Parked: the orchestrator has it" rows sit in "needs you".** T112, T116, T142, T146, T160, T168, T247, T298: the park
   note says the orchestrator owns it, yet the row counts toward the user's needs-you list. Proposed: rows whose park owner
   is the orchestrator go to the working tab with a "with the orchestrator" chip.

4. **"Working" rows with no live process.** T114, T147, T155, T161 are `working` / run `idle`, pid dead: each waits for an
   independent review that runs in another thread (T308, T296, T290, T297). The row says "working" but nothing runs in it,
   and `rounds.thread_items` skips every `working` thread, so a review thread that dies leaves its subject stuck unseen.
   T147 and T155 were complete on 11 Dec; their reviews started only on 13 Dec ~01:00 (29 h later). Proposed: show
   "in review by Txxx" on the row; let the round list a `working` thread whose run is idle, no process and no live review
   thread for more than 30 min.

5. **Review rounds: fire as designed.** Every 15 min since 12 Dec 11:26 (gap 12 Dec 00:12-11:26 = board down). A round
   only sends new or changed items (`relist`; re-listing an unchanged item is the setting `rounds_relist_minutes`, off by default), so "nothing new" rounds leave no message; that is why the
   user sees fewer than four per hour. Last: 01:15 UTC, sent T158, T163, T164, T175, T197. A round is skipped while ORCH
   runs (`orch_busy`) and catches up after; with ORCH busy most of the time it can slip by a run's length. No fix needed.

6. **CI watch fires.** `ciWatch.open` held a sibling repository's red main; it went to ORCH in the 01:00 round and a
   thread took it on.

7. **T298 reported it could not merge PR #161;** #161 has since been merged on main (b36ef51), so T298 only needs to
   see that on its next turn.

8. **Stopped cleanfilm judges** T237-T240, T245, T265: "the run was stopped: continue it, or ask where it stood" since
   12 Dec 20:16. Those are the user's stop; correct to show, but six identical rows: proposed one grouped row per batch.

## Recommended rule changes (exact text; not applied to the live files)

authority.md, add under the orchestrator's review-round rule:

> A thread whose last answer says LEFT: nothing (or an empty LEFT), NEEDS YOU: nothing and GOAL REACHED: yes, in any
> spelling (bold, title case, on one line), is finished. Never send it on about its wording. If the board still shows it
> as open after the next board restart, accept it as done yourself and note the thread in the board's bug list.

> A request in an answer or its note to "press accept" or "click accept as done" is the board's own button, never a
> question for the user.

policy.json: no change needed for these findings (the loops come from the close check in code, not from policy).

## What needs a board restart

PR "close check reads every form of the closing lines" changes `board/textrules.py`: it loads at the next board restart
(from the page menu). After the restart, T116 and T142 read as finished on their next answer or round.

## Second round (orchestrator's two live loop patterns)

9. **Runs ended only to wait** ("Waiting for the suite result.", "I'll be notified when it ends"; T146, T154, T288, T310).
   **Fixed: PR #190, merged as 2ef91ac, main run 49058029761 green (lint, ubuntu, windows).** The thread prompt forbids
   ending a run to wait and points to foreground waiting; the board sends such a run back once itself (`wait-nudge`,
   no engine call); a second wait in a row is decided as usual.
10. **Closing lines missing, finish said in prose** (T114, T116, T142). Same PR: an answer without LEFT/GOAL REACHED
   that says "nothing is left" / "the goal is reached" in plain words reads as finished, unless it names open work,
   asks, hands the user a step, has a LEFT/NEEDS YOU label naming something, or still waits. Replay: 52 stored answers
   change to finished, all checked as really finished, none the other way.
11. **Merge race on main:** while merging #173 and #190, main gained a merge every ~3 minutes, about one CI run; the
   "head must contain main" rule refused three merges in a row. Proposed follow-up: a merge queue (GitHub merge queue,
   or the board serialising agent merges of osnova-gmbh/board).

## Third round (findings 2-4)

Checked by drawing the real page (static/board.js as is) from the live state, read-only, in headless Chrome at
1440x900 and 390x844 (tests/page_replay.py; no board behind it, nothing sent, nothing written).

- **Finding 2 (rows asking nothing in "needs you"): dropped, already resolved.** Today the experiment threads carry the
  orchestrator's hold and the page files them under "working" (`tabOf`: a hold not set by the user). "needs you" now
  holds 26 rows: 24 finished threads waiting for "accept as done", plus T169 and T305, which ask real questions.
- **Finding 3 ("the orchestrator has it" rows in "needs you"): dropped, already resolved.** Those rows carry `handoff`,
  which the page counts as busy, so they sit under "working". The replay confirms it.
- **Finding 4 (working rows with no run): fixed, PR #198, merged as 0447214, main run 49061115312 green (lint,
  ubuntu, windows).** The row says "in review by T<n> · its verdict comes back here"; the review round lists a working
  thread with nothing going in it for 30 min (`idle-working`). On today's state no row changes tab and the round lists
  nothing new.
- **Phone width: no page defect.** The "card past the right edge" was the screenshot: Chrome draws no headless
  window narrower than ~500 px and crops it. Drawn in a real 390 px viewport the card fits (card 45-330 of 375 px,
  title 45-320, buttons up to 303; desktop card 49-339 of 1425 px). PR #201 (merged as ff45066, main run 49062377996
  green) draws phone width in a real viewport and adds a test keeping the card's title and buttons inside the edge
  at 390 and 1440 px.
- **Proposal for the orchestrator: a merge queue** for osnova-gmbh/board (finding 11).

## Board restart

#173, #190 and #198 load on next restart. #201 changes test tools only.

## Fourth round (quality review findings)

- **A bare `LEFT:` with a bullet list under it** read as "nothing left". The parser now takes the bullet (or numbered)
  lines under a bare LEFT or NEEDS YOU as its value: `LEFT:` / `- tests not run` / `- PR not merged` is open work.
- **"The goal is reached, but I haven't run the tests yet."** read as finished in plain words. A "not ... yet" or
  "still have to" in the text now keeps it open; "has not been merged, by design" (a reported state) does not.
  Replay over all 2,607 stored answers: no finished answer changes; two open ones get a more exact reason.
- **Does `waiting_review` hide the subject of a hung review from the round? It did, now it doesn't.**
  - Every run of a review thread that ends hands back (runs.py, `review_handback`), also a failed one and one the
    watchdog closes after 15 min of silence (60 min inside a tool call). A review with a live process can't hang.
  - A review thread without a run can: its run never started, or ended with the board and nothing took it up. Then
    `status.waiting_review` stays true for its subject (the review is neither done nor closed), the round skipped
    the subject (`idle_working` treated any open review as going) and never lists review threads themselves.
  - The round now asks whether the review is really going (`rounds.review_going`): its thread runs, waits to run,
    waits for a usage limit, or changed within 30 min. If not, the subject is listed: "waits for its review in T<n>,
    but T<n> has had no run and no verdict for N min". The mark stays, so a late verdict still lands.

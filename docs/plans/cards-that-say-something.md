# Cards that say something: plan (built and merged)

Asked 13 Dec on T162's card: the summary said nothing, and the buttons are always the same
(accept as done / check quality / open the chat). This is the investigation and the plan. Nothing is built.

## What the data shows (data/state.json, read-only, 13 Dec ~02:00)

- 284 threads with answers. Button labels across all threads: **check quality 70**, continue here 25,
  **compare with the batch 15**, accept as done 12, continue 8, where did you stop? 7. The agent's own labels
  appear once or twice each.
- 151 of 2279 answered messages have no summary title. Almost all are the board's own review stubs
  ("the quality review runs independently in T287; its verdict comes back here"). The card takes the latest
  message with an answer, so after a review it shows the thread's title and the agent's DONE line instead of
  the real summary (T155, T158, T118, T165, T264, T173, T197, T117).

## Where the bad cards come from

| What you see | Where it comes from |
|---|---|
| Red line "the goal looks reached: accept as done" in the subtitle slot | `t.needs` is set to that fixed string (`board/decisions.py:1271`, `board/reviewgate.py:427`); the card shows `needs` as its subtitle (`static/board.js` scrOf, `sub=…ask…`). The real subtitle is never shown. |
| Body is a list of steps ("worktree removed", "PR #124", "HEAD ff95d06") | Card body is `t.done` first, `m.summary` only as fallback (`static/board.js` scrOf, `lines=[… t.done||(m&&m.summary) …]`). DONE is the agent's ≤15-word activity log by design (`board/prompts.py` RULES). |
| Head says what happened, not the result ("Review closed; three findings handed to the fix") | `SUMMARY_PROMPT` (`board/prompts.py:193`): "title: what this update is about". It never asks for the outcome or for what is still risky. In T162 it even turned "T138 fixes them in PR #79" into "The fixes are in pull request #79": the hold-bypass security hole reads as fixed but is not. |
| Thread title as head after a review | `scrLast` (`static/board.js`) picks review stub messages (no title). |
| "check quality" everywhere | `board/runs.py:782` appends `review_option(k)` for every `review_kinds` hit; `quality` fires on any `GOAL REACHED: yes` or `CHECKPOINT: quality`, i.e. on most finished answers. `board/decisions.py:1274` adds it again on complete. Meanwhile `reviewgate.py` already runs the review automatically before accept, so the button is redundant. |
| "compare with the batch" on every batch thread | `batches.with_compare` (`board/batches.py:220`), on every run of every batch member, also after the compare already ran. |
| "open the chat" on every card | `scrOf` always appends `chat` (`static/board.js`, `acts.slice(0,4).concat([chat])`). |
| No real buttons when the goal is reached | Agents give OPTION lines only for questions; on a finished answer they give none or "Accept as done" (dropped as a close button). The orchestrator's "Close now: LEFT nothing…" nudges make it worse. Nothing generates buttons from the content. |

## Examples: before and after

Before = what the card shows today (head / red line / body / buttons). After = what it should show.

1. **T162 review of conditional dispatch** (the screenshot)
   Before: "Review closed; three findings handed to the fix" / "the goal looks reached: accept as done" /
   "Review closed; three findings with T138 for PR #79; worktree removed." / accept as done · check quality · open the chat.
   After: **"Security hole open: agents can lift your holds"** / "Not fixed yet: T138 fixes it with two smaller
   waiting bugs in PR #79." / "Any agent can release a thread the orchestrator put on hold, so it starts too early.
   Two waiting threads can block each other forever; a stale 'can't start' note stays." /
   **Re-review PR #79 when fixed** · **Open T138** · accept as done.
2. **T155 usage dashboard** — Before: thread title / "the goal looks reached…" / "All three review follow-ups
   confirmed on main, with tests passing." / accept · open the chat.
   After: "Usage dashboard is live on main" / "Runs by engine, model, effort, repo and local/cloud; the token leak
   fix is in." / **Open the dashboard** · accept as done.
3. **T264 cleanfilm consolidate** — Before: thread title / "cleanfilm-v1 7018f44 and main 4fa2d8d clean; 18 tests
   pass on both." / Run the review · step back: right approach? · compare with the batch · check quality.
   After: "Photo tool consolidated; works on this PC only" / "18 tests pass; finds ~20 of 35 real defects with up
   to 16 false alarms." / **Push main to GitHub** · **Keep it local** · accept as done.
4. **T173 experiment: board without skills** — Before: thread title / "5 runs measured, PRs #108… results
   recorded" / Start the judge threads · compare with the batch · check quality.
   After: "Five runs measured; ready for judging" / … / **Start the judge threads** · accept as done.
5. **T171 agent-db without skills** — Before: good head, but buttons compare with the batch · check quality.
   After: same head; **Open the comparison** · **Rerun with skills loaded** (its own caveat: the Skill tool failed in
   every run) · accept as done.
6. **T170 / T222 / T223** (finished, agent offered only "Accept as done") — Before: compare with the batch · check
   quality. After: accept as done alone, or one real follow-up the report names ("the panel-fixes thread is yours to
   start" → **Start panel fixes**).
7. **T175 board judge** — Before: "Batch check found no conflicts; board judge done". After: **"Skills: no clear
   win on the board tasks"** / "With skills wins 3 of 5, but scores 8.04 vs 8.16 on average." / Combine both
   verdicts · accept.
8. **T161 token leak review** — Before: "Token leak was already fixed on main" (good) + check quality. After: same,
   buttons Open the dashboard · accept; no check quality (it is a review).
9. **T164 review of screens** — Before: "Two review fixes sent to T132" / Re-review after the fix · check quality.
   After: "Enter can approve an agent's command: fix pending" / "T132 makes the two fixes and tests." / Re-review
   after the fix · Open T132.
10. **T117 agent-db workers** — Before: thread title / "merged PR #355 (https://…) … merge commit `5cbbce0d`. Main's CI
    run 49041304917 passed…" / no buttons. After: **"Merged, but old jobs can starve"** (its review T283 found a must
    fix) / "A tenant's burst of new jobs can hold its older jobs back up to 14 days." / **Fix the starvation** ·
    **Was the merge approved?** answer buttons.
11. **T158 fix** — Before: thread title "fix" / "Fix merged (PR #124); worktree and branches removed." After: "Review
    conversations stay open after a fix" (what the fix changes for the user) / accept as done.
12. **T112 invoice booking** — Before: "Provider restart waits for your approval" (good) + check security · check
    quality. After: same head; Restart the provider · **Not now**; no review buttons on a waiting question.
13. **T167 watch CI** — Before: buttons check quality · compare with the batch. After: "Lost message explained;
    stuck-card bug not fixed" / **Start the card fix thread**.
14. **T153 batch feedback** — Before: Send it to orchestrator · Fix note-made topics · check quality. After: the two
    own buttons only.

## Plan

1. **Summary writer leads with the outcome and the risk** (`board/prompts.py` SUMMARY_PROMPT, `board/summaries.py`
   `note_from_reply`).
   - title: the result in ≤8 words, as the owner would say it; what is broken, risky or not done goes first
     ("Security hole open: …", "Merged, but …"). Never the activity ("review closed", "handed to", "worktree removed").
   - subtitle: what it means for the owner now: done and usable / not done and why / decision needed.
   - summary: ≤3 lines: what works, what is still open or risky (report's own words, never upgraded from "will
     fix" to "fixed"), where to find it. Housekeeping (worktrees, branches, "nothing pushed") is dropped.
   - new field `buttons`: 1–3 `{label, text}`. The agent's OPTION lines first, verbatim. When it gave none (or only
     close buttons), the writer proposes next steps grounded in the report: use the result (open the PR, file,
     page it names), the follow-up it names, the decision it asks. Never: accept as done, check quality/security,
     compare with the batch, open the chat, continue, where are you. "" when nothing real fits.
   - Same Haiku 5.5 call that runs today, so no extra call: ~4–5k input + ~350 output tokens ≈ **$0.0007 per
     answer**, of which the buttons add ~$0.0001 (Haiku 5.5: $0.10 / $0.50 per million).
2. **Board checks generated buttons before showing them** (`board/summaries.py`, `board/buttons.py`): drop the
   forbidden labels; push/merge/deploy/publish texts go through `release_possible` and the user-only rules
   (`useronly`); a generated button is never preselected and never says "my go-ahead"; agent OPTION lines win on
   label clashes. Stored as `msg.buttons`, merged into `t.options` after the agent's own.
3. **Card shows the summary, not the logs** (`static/board.js` scrOf):
   - `scrLast` skips review stubs and other title-less board messages.
   - sub: the NEEDS question when the agent asks one; else the summary's subtitle. "goal reached" stays only in the
     small tag; the fixed red line goes.
   - body: the summary lines; the DONE/LEFT lines only when there is no summary.
   - `decisions.py:1271` / `reviewgate.py:427`: `needs` stays empty on complete (the tag and the accept button say it).
4. **Fixed buttons only as fallback, never on every card**:
   - "check quality / security / architecture": dropped from `runs.py:782` and `decisions.py:1274` whenever the
     review gate runs or ran that review; offered only when the gate skipped it and the agent's CHECKPOINT asks,
     and never on review threads.
   - "compare with the batch": once per batch member, only until its first compare ran (`batches.with_compare`).
   - "open the chat": only when the card has no other button (the full-answer fold and the head already open it).
   - `status.fallback_options` ("continue with LEFT", "where are you?"): only when there is no own or generated button.
5. **Agents report outcomes** (`board/prompts.py` RULES, same text in `prompts/orchestrator-prompt.md` where it
   repeats it): DONE = the result for the user, not the steps; give 1–3 OPTION lines also when the goal is reached
   (what the user does with the result); never an "Accept as done" option (the board draws it). The orchestrator's
   "close now" nudge keeps asking for OPTION lines.

## Tests

- Unit: `note_from_reply` reads `buttons`; forbidden labels dropped; release buttons checked; summary without
  `buttons` still works (old shape).
- Unit: `runs.py`/`decisions.py` no longer add check quality when a gate review is due or done; `with_compare` once.
- Page: `tests/test_cards_answer.py` style: card after a review stub shows the real summary; complete card has no
  red fixed line, no "open the chat" when it has buttons.
- Replay: `tests/real_note_replay.py` over the 14 answers above from a state copy, before/after side by side; pass =
  no fixed label among generated buttons, no activity-only title, every "still open" item of the report kept. Cost
  ≈ 14 × $0.0007 ≈ $0.01.
- Count on a state copy: share of cards with "check quality" (today 70 of 284 threads) goes to near 0.

## Order and size

One PR in the board repo, about 5 files changed (prompts.py, summaries.py, runs.py, decisions.py, board.js; small
touches in reviewgate.py and batches.py) plus tests. Live board untouched until the user says when to restart.

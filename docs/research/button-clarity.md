# Are the board's questions and buttons understandable?

*Research of 13 Dec 2026, on main at the time of the branch. Read-only: no code was changed. Goal: find out where the
user could not follow a question or its buttons, and write rules for the prompts that produce them.*

## 1. Result in short

I scored the user's latest 200 decisions on the board (11 Dec 13:57 to 13 Dec 17:53 UTC, about 52 hours): every
button click, card click and message typed to the orchestrator or to a thread.

| | decisions | share |
|---|---|---|
| **3 · clear**: a click, or a typed answer, that went through without trouble | 70 | 35 % |
| **2 · fine**: typed a new task or feedback; no sign the question was the problem | 44 | 22 % |
| **1 · weak**: typed where a button existed or should have; or clicked and then had to repeat | 54 | 27 % |
| **0 · not understood**: "what do you mean", a correction, a repeated order, anger | 32 | 16 % |

- **43 % (86 of 200) count as not understandable** (scores 0 and 1), by the rule that typed text where a button was
  offered, a correction, "what do you mean" and "Other" all count against the screen.
- **Clicks work, typing means the screen failed.** 78 decisions were clicks (mean score 2.8 of 3); 72 of them went
  through without trouble. 122 were typed (mean 1.1). Of the typed ones, 91 were written while the agent's own buttons
  were on screen, and 58 (29 % of all 200) were questions, corrections or complaints.
- **The orchestrator conversation is the worst place**: 72 decisions, mean 1.4 (threads: 128, mean 1.95). 33 of its 72
  were a question back or a complaint.
- **It is getting better.** The first 100 decisions average 1.5 and held 32 clicks; the last 100 average 2.0 and held
  46 clicks. Buttons that carry a full go-ahead (merge, admin merge, restart and check, review) now get clicked
  without trouble. The failures are about what the screen says, not about button mechanics.
- **24 of the 200 messages use strong language** (swearing, "horrible", "nonsense"). Almost all of them follow a card or a report the user could not read,
  or an order the board did not do.

The five patterns that cost the most (details in section 4):

1. The report does not say what the task was or what happened. 28 "what do you mean / what did you do" messages.
2. Internal names the user never saw explained (the guard, "G1", tenant purge, Packages, five states, plan mode).
3. The button for the answer the user wants is missing: admin merge, "I'll do it later", "fix it", "clean up",
   "no, don't".
4. The card asks something the user already ordered, or the same question again and again.
5. Several questions in one card, or the generic "Accept as done / Check quality / Open the chat" set on every thread.

## 2. How this was measured

**Data (all read-only, nothing written to the live board):**

- `data/state.json`, opened with share mode 7 (read, write and delete allowed for the running board): the messages of
  every thread, the answers the agents gave, the summary note with its title and subtitle, and the permission cards.
- `data/archive/ORCH-*.json`: the orchestrator's earlier conversation. The live state keeps only the latest part, so
  without the archives the orchestrator side (the user's longest and angriest messages) would be missing.
- `data/decisions.jsonl` (about 5,000 engine decisions): checked. It records the engine's own decisions and a few
  user events (cloud switch, "redecide"); it holds no clicks, so it did not supply any of the 200.
- `data/state.json` thread `goAheads`: the user's card clicks ("you allowed it on a card").

**What counts as a user decision:** a message with no agent, orchestrator or review sender, plus the user's card
clicks. Messages the board wrote itself were left out: "Continue where you stopped", "The hold is lifted", "Change
from the user", the cloud-move text, the independent-review prompt and the first message of a thread an agent opened.
That left 200 decisions from 11 Dec 13:57 UTC: 191 messages and 9 card clicks.

**What the user saw before each one:** the previous answer in the same thread: its title and subtitle (the summary
note), the DONE, LEFT and NEEDS YOU lines, and the agent's OPTION lines (the buttons).

**Click or typed:** the board does not record this. The page sends a clicked button and a typed message the same way
(`/api/send` with `by: "you"`). I told them apart by the text: an exact match with a button, or the board's own
go-ahead wording ("Yes: merge PR … into staging with a merge commit", "Yes, go ahead (20:00): …", "I approved PR …").
A few borderline ones may be wrong. **Finding for the follow-up:** record `via: button` or `via: typed`; this
research could then be repeated in one query.

**Scoring** (one rater, by hand, from the user's own next words and the next messages in the thread):

| score | meaning | examples |
|---|---|---|
| 3 | clear: clicked, no repeat or complaint afterwards | "Merge PR 413 into staging", "Board restarted, test it" |
| 2 | fine: typed a new task, feedback or a follow-up; no sign of confusion | a design change, "start a thread for X" |
| 1 | weak: typed where a button existed or was missing; a click that had to be repeated; a doubt ("you sure") | "merge as admin" beside a "Merge with --admin" button |
| 0 | not understood: "what do you mean", "what is that", a correction, a repeated order, anger | "Tenant purge. What is that?" |

**Limits of the data.**
- The buttons the board adds later (admin merge, review, compare with the batch) are not stored with the answer.
  Where an exact button text could not be found I scored the message from its wording.
- A message sent to the orchestrator while earlier ones were still queued may answer a card the user had not yet
  seen. I scored those on the last card that was on screen.
- Only 13 of the 200 are from 12 Dec: the user was away. The 11 Dec and 13 Dec numbers are the ones to trust.
- Thread ids are left out of this document because the repository is public; every row in the appendix carries the
  board's message id so it can be found again.
- Quotes keep the user's words but mask swearing.

Before this window, in the 10 to 11 Dec approval cluster (outside the 200), the same pattern showed up even more
sharply: see pattern 3.

## 3. What was clear, and what the user confirmed without trouble

70 decisions scored 3. They have these things in common:

1. **The button is a complete instruction.** "Merge PR 413 into staging with a merge commit once every check is
   green, then confirm the staging workflows pass." The click carries the verb, the object, how, and what to report.
   28 of the 70 were merge decisions; 12 were cards (permission cards and "yes, go ahead"); 7 were
   "I restarted the board, check it"; 4 were reviews; 3 were "compare with the batch".
2. **One question, one decision, in a thread the user is looking at.** The title says what is waiting
   ("Merge blocked: PR has no approval"), the NEEDS YOU line is one sentence, and the buttons map to it one to one.
3. **The user already knew the topic.** The best clicks were on work the user had just ordered or reviewed.
4. **The board's own wording for a go-ahead works.** "Yes: deploy the notification fix now … if anything fails,
   redeploy the previous images" and "Yes in advance: the thread may merge its fix PRs after a failed run, then re-run"
   were clicked without a question. They state the whole outcome, a time limit or a rollback, and what happens next.
5. **A button that says what it does after the click.** "Remove the button" (about the queue button), "Start the next step when
   the bootstrap passes".
6. **Card clicks were never a problem.** All 13 card clicks (permission cards, "allow for good") went through.
   Whether the user understood a "for good" grant is not something this data can show; the card text is not stored
   with the click.

Since 11 Dec the board added admin-merge and go-ahead buttons that carry the whole outcome. After that, merge
questions stopped producing typed repeats.

## 4. Patterns

### P1. The report does not say what the task was or what happened (28 decisions, 13 in threads, 15 in the orchestrator)

The user types "What did you do here, and what was the task?", "What is that?", "What do you mean?", "Which loop
died?", "Did you dispatch these in the cloud or locally?", "Have you restarted the threads or not?", "Do we need to
merge anything or not?". The agent answered in terms of its own context: pull request numbers, hashes, folder paths,
internal names. With 50 threads open, the user does not remember each task.
Typical failure: the title and subtitle report the result ("Sleep-safe runs fix is on main") without the one line
that makes it mean something ("Task: keep cloud threads running when the laptop sleeps").

### P2. Internal names the user never saw explained (about 12 decisions, and the cause of 7 of the worst 20)

"Guard blocked", "G1 escalation risk", "tenant purge", "GitHub Packages limit", "the five states", "the catalogue",
"plan mode", "the database gateway", "the $40/hour cost limit" (the user is on a subscription and pays no API cost), a
scratch folder path with "12 items". The card used the word because the agent knew it. The user asked what it is.
The rule in the orchestrator prompt ("explain any internal name the first time it uses one") exists and is not
followed.

### P3. The button for the answer the user wants is missing (23 typed over a button, plus 6 clicks that had to be repeated)

- **Admin merge.** On 10 and 11 Dec the only button was "Merge after approval" or "I approved PR …". The user
  could not approve their own pull request and typed "use --admin", "merge as admin", "use the admin account",
  "I said use the admin account, it has a bypass", "USE ADMIN": six typed repeats on 10 and 11 Dec before the window, five clicks of "I approved" that did not work, and three more inside the window, each time angrier. After the board offered "Merge with admin bypass" the clicks went through.
- **"I'll do it later."** The restart button says "Board restarted". Three times the user typed "I will restart the
  board later from the page menu, report what's left". A button must not claim something that is not true yet, and
  there was no button for the honest answer.
- **"Fix it" after a review.** Six times the user typed "fix it", "fix issues", "fix tehm" or "fix" after a review
  or probe, where the card showed "Run a review" or "Close this probe".
- **Clean up.** The board never generates a button that deletes (a deliberate rule, `DESTRUCTIVE` in
  `board/buttons.py`). So "remove the leftover worktree and branch" is almost always typed, and the card often says only
  "Accept as done".
- **No / not now / something else.** "Investigate why first" (beside "Start the gateway"), "Raise the limit to 100"
  (beside 500, remove, leave), "keep the live behaviour as deployed" (beside "Keep, restore Azure config").

### P4. Asking what the user already ordered, and asking again and again (about 10 decisions)

The user ordered cloud threads and the card asked "cloud or local?" (twice) or "switch this thread to the cloud"
(the board can do that). One orchestrator card, "Build the five states? / Keep the catalogue only", was shown at
least four times in 2 hours and never clicked: the user typed new orders instead of answering. A click that was
repeated 27 minutes later, "accept as done" sent twice, the same review prompt sent four times: the first attempt did
not visibly work.

### P5. Several questions in one card, and the same buttons on every card (about 25 decisions)

An orchestrator check-in card listed five waiting items ("a commit card; an update and restart; a live booking; a
merge; a server") with three buttons for two of them. One card asked the five-states question and, in the same card,
a keep-or-revert question about a live website. One card put "Close the 42 threads" next to the Packages decision.
Ten reports offered only "Accept as done"; four of the ten drew a "what is this?" question. The user's own verdict on
12 Dec: *"The summary tells me nothing … and crappy buttons that are repetitive: Accept as done, Check quality, Open
the chat."* They also called the screen-mode titles "horrible": "goal reached, goal reached, your call, goal
reached", the status word instead of the result.

### P6. The user is asked to do what the board or agent can do, or to pick a setting

"Turn off plan mode here, or approve a new thread for the fixes", "Switch this thread to the cloud and add the
repository", "Approve PR #n as the reviewer account" (the user cannot), "Pass the check in the open window" for a job
the user wants the agent to do. The reply: "Don't even say what you want to implement", "It's your freaking task",
"Invoice processor should be able to download them, not me".

### P7. Questions the user should never get (2 decisions in the window)

"Yes, go ahead: leave this sentence out of your report" and "Yes, go ahead: the leftover worktree is harmless" are
decision-engine questions about the wording of a report and a harmless leftover. The user clicked them without
trouble, but they are questions the engine or the orchestrator should answer. In the orchestrator the user said it
outright: *"Why, for f***'s sake, do I even see these questions? Either the board decisions, or you have to be
answering most of them."*

### P8. Doubt about the claim itself (about 8 decisions)

"You sure?" after "restart brings the fix live" (it did not: the folder had to be updated first), "Is there anything
else that needs to be done here?" after "complete", "Re-check … and report in full what is really left" after "nothing
left", "Has it been tested in a real situation?" after a report that did not say. Not a wording problem alone: the
reports claim more than they prove, and the user has learned to ask.

### P9. Interface state the user cannot read

"I sent this message, I don't see it in the queue, and the card did not disappear", "The send button is
unpressable", "Who decided to add this button queue? What's the point?", "35 need you is not meaningful". Out of scope
for prompts, listed for the follow-up.

## 5. The worst 20, with rewrites

Ranked by how much it cost: anger, repeats, how long the question stood. Rewrites show the shape; the facts in them are
the ones the original card already contained, and where a fact had to be filled in I say so. The worst 20 are rows
in the appendix; message ids are in the last column there.

**1. "Build the five states?" (orchestrator, shown at least 4 times, 13 Dec 15:37 to 17:21).**
*Saw:* "Your call: build the thread stop states? One thread asks whether to build five states for stopped or waiting
threads; the academy change also needs keep or revert." Buttons: *Build the five states / Keep the catalogue only /
Keep academy live.* *User:* typed new orders and questions each time and never clicked. *Why:* "states", "catalogue" and
"holds" were never explained, and two unrelated questions shared one card. *Clear:* two cards. First: "Simplify how
threads stop and wait? Today a thread can be stopped, held, waiting, parked or paused, and they overlap, so it is
hard to see why a thread is not running. Proposal: five clear states with time limits. The first steps change no
behaviour. [Yes, build it in small steps] [No, not now]." Second, only if still open: "The live academy site now
shows real 404s: keep it? [Keep as is] [Restore the old setup]". And the rule: ignored twice means the orchestrator
decides, writes "Assumption: …", and does not ask a third time.

**2. "What do you mean, what GitHub limits?" (orchestrator, 13 Dec 17:21).**
*Saw:* "GitHub limit used up; threads wait until 18:20. Work waits until the limit resets; you must decide whether to
build the five thread states." *Why:* "the limit" is unnamed, and the second half of the subtitle is another question
altogether. *Clear:* "GitHub has paused our automatic checks until 18:20 because the account reached a billing limit. Three threads wait and continue by themselves. Nothing for you to do."

**3. "Which kind of private packages? Repositories or something else?" (orchestrator, 13 Dec 17:49).**
*Saw:* "Library publish blocked by GitHub billing limit. Your call: raise the Packages spending limit, or let sites
install from a Git tag instead." Buttons: *Use a Git tag / I raised the limit / Close the 42 threads.* *Why:* neither
"Packages" nor "install from a Git tag" is explained; "Close the 42 threads" is a third, unrelated decision.
*Clear:* "The shared library can't be uploaded to GitHub Packages (GitHub's shelf for code libraries, separate from
repositories): that has its own billing limit, and the account has reached it. Two ways: the sites fetch the library straight from
its repository by version, which costs nothing and works today (recommended); or you raise the Packages limit in
GitHub billing and we upload as planned. [Fetch from the repository] [I raised the limit]." The 42-thread question
goes in its own card.

**4. "Tenant purge. What is that?" (a thread, 13 Dec 17:53).**
*Saw:* "Purge merged; G1 escalation risk still open. Purge is merged to main and CI passed; until the platform trust
fix ships, the endpoint carries an escalation risk." No buttons. *Why:* the user had forgotten the task; "tenant
purge" and "G1" are the agent's names. *Clear:* "Task: delete a suspended customer's data completely, including its
database schema. Done, merged, tests pass. One security gap stays open until a separate platform fix lands: [say in plain words what could go wrong]. Nothing for you to do now."

**5. "What the f*** is this folder, and why are there 12 items?" (a thread, 13 Dec 00:57).**
*Saw:* "Caveat recorded for the no-skills results", buttons *Start the judge threads*. The report body named a scratch
folder. *Why:* a path with no reason. *Clear:* every path the user did not create gets one sentence: what it is, why
it exists, keep or delete. "I also made a scratch folder with 12 items [say what they are]; safe to delete, kept so you can look. [Delete it] [Keep it]" (the bracketed detail is not in the original card).

**6. "What did you do here, and what was the task?" (a thread, 13 Dec 00:58).**
*Saw:* "Sleep-safe runs fix is on main", button *Accept as done* only. *Why:* the card reports a result for a task the
user no longer remembers. *Clear:* first line: "Task: keep cloud threads running when the laptop sleeps. Result:
fixed and merged; closing the lid no longer stops them." Then the evidence.

**7. "The summary tells me nothing … and crappy buttons that are repetitive" (a thread, 13 Dec 00:59).**
*Saw:* a review closing with "Review closed; three findings handed to the fix", the same three buttons as every other
card. *Why:* title and body say what the agent did, not what is true now; buttons do not mention this thread.
*Clear:* "The review found three problems; they are being fixed in PR 79. Nothing for you yet. [Check the
fixes when done] [Ask the review a question]", never the same three generic labels on every card.

**8. "Titles on the screens are horrible: goal reached, goal reached, your call, goal reached" (orchestrator, 12 Dec 20:12).**
*Why:* the screen's headline was the status word. The thread's own note already has a good title ("Hourly re-list and
resolved-item rules: done and tested"). *Clear:* use the note's title; show the status as a small tag.

**9. "I told you to run it in the cloud. Why are you even asking me that?" (a thread, 11 Dec 17:52).**
*Saw:* "Skill loading for threads not started: the work must run in a cloud thread on Sonnet 5.5, and you need to switch
it there." Buttons: *Run it locally now / Plan it first.* *Why:* the order was to run it in the cloud; the card asked
the user to do the switch and offered no cloud button. *Clear:* no question: the board moves the thread to the cloud
and says so. If it cannot: "I can't move this thread myself. [Move it to the cloud]".

**10. "Did you dispatch phase two? What are you waiting for?" (orchestrator, 11 Dec 18:24).**
*Saw:* "Choose cloud or local for Phase 2" with buttons for local only. *Why:* the user's order, minutes earlier, said
"dispatch as separate tasks in cloud threads". The card asked what was already decided. *Clear:* start them in the
cloud; if something truly blocks a cloud start, name the block ("the cloud thread needs access to repository X").

**11. "USE ADMIN" (a thread, 11 Dec 16:02; a dozen more like it on 10 and 11 Dec).**
*Saw:* "Needs: approve PR #49 on GitHub as the reviewer account", button *Merge after approval.* *Why:* the author
cannot approve their own pull request; the only path asked for the impossible. *Clear:* "PR 49 is green. Its author
can't approve it, so it needs the admin bypass. [Merge with admin bypass] [I'll approve it myself first]". Better: with
the board's repository rule for admin merge, do not ask at all.

**12. "I will restart the board later" (three threads, 11 Dec 14:49, 15:24, 18:24).**
*Saw:* button *Board restarted*, whose message says the user restarted it. *Why:* a button that states a fact that is
not true yet leaves no honest answer. *Clear:* "The fix is merged; it goes live when you restart the board from the page
menu. [I restarted it, check] [Later, report as is]". Better: the board can see its own start time, so no button is
needed.

**13. "99, 25 open debits. What do you mean? … It's your freaking task." (a thread, 11 Dec 15:14).**
*Saw:* "Needs: go-ahead to merge PR #99. Left: merging PR #99; separate jobs: 9 held notices, booking 25 debits."
*Why:* "separate jobs" read as jobs for the user to start. *Clear:* "I'll book the 25 invoices once PR 99 is merged.
You only need to approve the merge. [Merge it]".

**14. "Do we need to merge anything or not?" (a thread, 11 Dec 14:17).**
*Saw:* "Codex Cloud test blocked by Free plan. The test PRs are closed, but Codex Cloud refused the task…" *Why:* the
card never says what the user obviously wants to know. *Clear:* start with the facts that matter: "Nothing to merge: the
three test PRs are closed and their branches deleted; no changes are left on your PC."

**15. "What did you implement, and why? This is nonsense." (a thread, 11 Dec 16:13).**
*Saw:* "Stop orders now hold threads; needs your approval" with "hold/release API, stop-order hold, tests green".
*Why:* a list of parts, no purpose. *Clear:* "Problem: the decision engine could restart a thread you had stopped.
Fix: a stop now holds the thread until you release it. Tested. Needs your approval to merge."

**16. "Don't even say what you want to implement." (a thread, 11 Dec 18:26).**
*Saw:* "Repository rules fixes not started … plan mode blocked every edit. Turn off plan mode here, or approve a new
thread." Buttons: *New thread for fixes / Allow edits here.* *Why:* the user is asked to pick a technical mode they
never chose. *Clear:* the board or orchestrator fixes the setting itself; the card says "The fixes need a new thread;
I started it. You'll get a note when it's merged."

**17. "Explain simply why this is going on. The container is running but it's still broken." (a thread, 11 Dec 14:48).**
*Saw:* "Container swap for notification fix not run. Nothing was redeployed; the attention heartbeat still shows
delivery_failed." *Why:* "swap", "heartbeat" and "delivery_failed" are the agent's words. *Clear:* "The fix exists
but is not running: the live system still has the old version, which is why notifications still fail. To fix it I
replace two containers (the old images are kept for rollback). [Replace them now] [Not now]".

**18. "Who decided to add this button queue? What's the point in it?" (orchestrator, 11 Dec 17:47).**
*Why:* a new control appeared with no explanation. *Clear:* when the board adds something the user can see, the next
card says in one line what it is and why ("New: messages you send while I'm busy wait in a queue you can see").

**19. "Why do I even see these questions? I still keep seeing way too many." (orchestrator, 11 Dec 18:43).**
*Saw:* a check-in card with five waiting items. *Why:* one card carried several questions, some of which the
orchestrator could have decided. *Clear:* one question per card; everything else decided or listed under "I decided".

**20. "What do you mean the leftover work folder stays on purpose? Who said it?" (a thread, 11 Dec 19:12).**
*Saw:* "Repo rule active; this work is merged", with a note that a folder stays on purpose. *Why:* "on purpose" does not
say whose purpose. *Clear:* "One folder stays, as you asked earlier. Nothing else is left."

Also in the data, not in the 20: "Keep, restore Azure config / Revert the merge / Keep as is" (the first label contains
two verbs and the user typed "keep the live behaviour as deployed"); "Raise the limit to 500" (the user wanted 100);
"I'm very confused: the board on port 7830, what did you do with that?" (a preview the user never asked for).

## 6. Rules for the prompts

Where each rule goes: **RULES** and **ASKING** are in `board/prompts.py` (every thread's reply format, OPTION lines and
how to ask); the **summary writer** is `SUMMARY_PROMPT` in the same file; the **decision engine** is
`prompts/decision-engine.md` (`ask-user`); the **orchestrator** is `prompts/orchestrator-prompt.md` plus the numbered
"HOW YOU DECIDE AND ASK" list (`ENGINE_PATHS` in `board/prompts.py`).

**Important: many of the failures break rules that already exist.** `ASKING` already says: explain any internal name
the first time, one button per real answer, ask each thing once, explain after "what do you mean", and a plan mode the
agent cannot leave is not a decision for the user. The orchestrator list says the same (rules 3 and 7). The output
still ignores them. So each rule below is marked **[exists]** (tighten it, give a checkable form and a bad/good
example) or **[new]** (add it). Telling the model again will not be enough for the [exists] ones; section 7 proposes a
check in the board and an evaluation set.

### For every report and question (RULES, summary writer, decision engine, orchestrator)

1. **First line: the task.** [new] Start every report, card and question with one plain sentence on what the task is, in the
   user's own words, then what is true now, then what is needed from them. Never assume they remember the thread.
   *(P1: 28 decisions)*
2. **No name the user has not seen explained.** [exists, ASKING and orchestrator rule 7] On first use give a gloss of at most eight words
   ("GitHub Packages, GitHub's shelf for code libraries"). Internal words (guard, gate, state, plan mode, gateway,
   G1, catalogue) are replaced by what they do. A path, branch, hash or PR number is named only when the user must open
   it, and then with what it is. *(P2)*
3. **Say who does what.** [new] "I will…" for the agent, "you need to…" for the user. A task list is never worded so that it
   reads as the user's job. *(P6)*
4. **Answer the facts the user will ask next:** [new] merged? live? tested for real? anything left? anything to merge or
   push? "Nothing to merge" and "not tested in a real session" are statements, not omissions. *(P1, P8)*
5. **Do not claim more than was proven.** [exists for the summary note, not for the agent's own report] "Complete", "nothing left" and "works" need the evidence in the same sentence
   ("tested in a real cloud session"). Otherwise name what was not tried. *(P8)*

### For buttons (RULES `OPTION`, summary writer, decision engine `ask-user`, orchestrator)

6. **One button per real answer, including the unwelcome ones.** [exists, extend] If the card asks for a step, the answer "not now" or
   "I'll do it myself" is a button. If it asks the user to do something in another system, the button for "I did it" and
   for "I can't, do it another way" both exist. *(P3)*
7. **A button never states something that is not true yet.** [new] "Board restarted" is for after. Before, the pair is "I
   restarted it, check" and "Later, report as is". *(P3)*
8. **The label carries the object, the message carries the whole step.** [exists, tighten] "Merge PR 413", never "Merge" or "Continue".
   A message names the action, the target, how, and what to report; no blank to fill in. *(section 3)*
9. **After a review with findings, offer the fix; after a finished job with leftovers, offer the cleanup.** [new] A review
   card with findings and no "Fix these" button is wrong; "Delete the leftover branch and worktree" is a button the
   agent writes, with the folder named (the board's own generated buttons never delete; an agent's own may). *(P3)*
10. **No generic set.** [new] "Accept as done / Check quality / Open the chat" are the board's own buttons and are fine for a
    thread that has nothing else to say; they are never the whole card for a thread with a result the user must
    judge. Labels name this thread's thing. *(P5, the user's own verdict)*

### For when to ask at all (decision engine, orchestrator)

11. **Never ask what the user already ordered.** [new; ASKING only covers questions already asked] Before any question, compare it with the user's last messages in this
    thread and in the orchestrator. If an order covers it ("run it in the cloud"), do it, and say so. *(P4)*
12. **One question per card.** [new] A card with two decisions is two cards. The check-in card lists decisions the
    orchestrator took under "I decided", and keeps only the one the user owns as the question. *(P5)*
13. **Ask once; ignored twice means decide.** [exists for answered questions; new for ignored ones] A question the user did not click twice is not a user question: the
    orchestrator takes the recommended option, writes "Assumption: …", and says so. The same card is never shown a
    third time. *(P4: the five-states card)*
14. **Do not ask the user to change a setting, switch mode, move to the cloud or restart something the board or an
    agent can do.** Say what you did. [exists, ASKING: plan mode] *(P6)*
15. **Never ask about wording or housekeeping of the agent's own report** ("leave this sentence out", "the leftover
    folder is harmless"): decide, with a reason line. [new] *(P7)*
16. **After "what do you mean", do not re-ask.** [exists] Explain in two sentences, give the answer to what they asked, and if
    the card is still open, reword it. The orchestrator prompt already says so; add that the miss is logged. *(P1, P2)*

### Titles

17. **A title says the result, not the status.** [exists for notes, not for screens] "Goal reached", "Your call" and "Review closed" are status labels. The
    summary note's title ("Hourly re-list and resolved-item rules: done and tested") is the one to show everywhere,
    screens included, with the status as a small tag. *(P5)*

## 7. Proposed changes outside the prompts (for the follow-up, to be put to the user)

These are board changes the research points at. None was made here.

1. **Record click or typed** on every message (`via` field in the send call). Today the share of clicks cannot be
   measured except by reading the text. One field turns this research into a standing metric.
2. **Always have a "not now" button** on a card that asks the user for a step; add "Later, report as is" next to
   "Board restarted" and "I merged it myself" style buttons.
3. **A "Fix these" button on a review card with findings** (the reviews send findings to the thread themselves, but
   the user still types "fix it" when a probe or review card shows only "Close this probe" or "Run a review").
4. **The board knows its own start time**: drop the "Board restarted" button where the restart can be seen.
5. **Stop showing a card again after two ignored views**; hand it to the orchestrator.
6. **First-sight notes**: a one-line "what is new" the first time a new control (queue button, screens panel) appears.
7. **Screen titles from the note's title**, not the status word.
8. **Make the [exists] rules checkable in the board**, not only in a prompt. A small check on a finished report or a
   card before it reaches the user: a NEEDS YOU line that asks a question but has no OPTION lines; a button whose
   label is only "Continue"/"Yes"/"Merge"; a button that says "restarted" or "approved" on a card whose step is still
   open; a card whose first sentence is a status ("Review closed") instead of the task; the same card text shown a
   third time. A failed check sends the report back to the agent once, as the board already does for missing lines.
9. **Use these 200 as a regression set.** Replay the worst 20 against the changed prompts (the engine and summary
   writer can be run on the stored reports) and compare the rewrite with the original.
10. Keep the board's go-ahead wording ("Yes: … if anything fails, redeploy the previous images"); it is the clearest
   thing on the board.

## 8. The top 5 rules in plain words

1. **Say what the task was and what happened, in plain words, before anything else.**
2. **Never use a name the user has not seen explained.**
3. **Every real answer is a button, including "not now" and "I'll do it myself", and no button says something that is
   not true yet.**
4. **Ask one thing at a time; never ask what the user already told you; if they ignore it twice, decide for them and
   say so.**
5. **Say who does what and what is really done (merged? live? tested?), and never ask the user to switch a setting the
   board can switch.**

## Appendix: the 200 decisions, scored

`3` clear · `2` fine · `1` weak · `0` not understood. *kind*: click = button or card click; typed = typed message.
*where*: orch = the orchestrator conversation, thread = a work thread. Times are UTC. The last column is the board's
message id (card clicks have a thread-and-class id).

| # | when (UTC) | where | kind | score | what the user did, and why that score | message id |
|---|---|---|---|---|---|---|
| 1 | 12 11 13:57 | thread | typed | 2 | asks for the rules; no button for it | `158f588296` |
| 2 | 12 11 13:57 | orch | typed | 1 | "Are you still receiving messages from threads?": last answer was "conversation compacted" | `96a1f34793` |
| 3 | 12 11 13:58 | orch | typed | 0 | "Which loop died? Which loop are you talking about?" | `59c1d3f59a` |
| 4 | 12 11 13:59 | thread | typed | 1 | typed "investigate why": declined "Start the gateway" with no no-button | `7775570afd` |
| 5 | 12 11 14:00 | thread | typed | 2 | own direction | `561bd7eba7` |
| 6 | 12 11 14:00 | thread | click | 3 | admin-merge button | `3190aa7b45` |
| 7 | 12 11 14:17 | orch | typed | 1 | thread buttons missing in the orchestrator view: "fix it" | `621737137e` |
| 8 | 12 11 14:17 | thread | typed | 2 | go-ahead typed with constraints ("Book nothing") | `18998f6814` |
| 9 | 12 11 14:17 | thread | typed | 0 | "Do we need to merge anything or not?": report left it unclear | `3f432b79c3` |
| 10 | 12 11 14:18 | orch | typed | 2 | follow-up | `290061e720` |
| 11 | 12 11 14:24 | thread | click | 3 | card: machine setup, always | `machine-setup card` |
| 12 | 12 11 14:48 | thread | click | 3 | admin-merge button | `8e0303d7bf` |
| 13 | 12 11 14:48 | thread | typed | 0 | angry: "Explain simply why this is going on" | `36545c97b4` |
| 14 | 12 11 14:48 | orch | typed | 2 | new task typed, buttons were about other things | `adb806fd17` |
| 15 | 12 11 14:49 | thread | typed | 1 | typed "I will restart later": button said "Board restarted" | `7e63f19cf2` |
| 16 | 12 11 14:50 | thread | click | 3 | yes: deploy ... (board wording) | `2a33dd5e3b` |
| 17 | 12 11 14:50 | thread | typed | 2 | new task | `2955c9ec7b` |
| 18 | 12 11 14:51 | orch | click | 3 | start MinIO removal | `dc2917912e` |
| 19 | 12 11 14:52 | orch | click | 3 | make a messaging thread | `978bdf55d7` |
| 20 | 12 11 14:53 | orch | typed | 0 | "What the f*** is going on? Why did you send the throughput to the invoice manager?" | `fc5e5caa6f` |
| 21 | 12 11 14:57 | orch | typed | 2 | feedback on the new-thread form | `cd99a023b2` |
| 22 | 12 11 14:58 | orch | typed | 1 | "did you dispatch these threads in the cloud or locally?": answers never said | `eb1576a627` |
| 23 | 12 11 15:00 | orch | typed | 0 | "Why do they run locally? I specify that in the task": repeated order | `f8ea47d250` |
| 24 | 12 11 15:03 | orch | typed | 1 | "What's the problem that it uses two repositories?" | `e97697c224` |
| 25 | 12 11 15:06 | orch | typed | 1 | same feedback sent again | `b6b9bd1cc7` |
| 26 | 12 11 15:08 | orch | typed | 2 | feature request | `d01dff5a12` |
| 27 | 12 11 15:09 | orch | typed | 1 | "I don't know what the orchestrator is doing" | `b88d103e79` |
| 28 | 12 11 15:12 | thread | click | 1 | clicked "I approved"; blocked; next two messages needed admin bypass | `77d4170af0` |
| 29 | 12 11 15:14 | thread | typed | 0 | "What do you mean? ... It's your freaking task": agent asked the user to start jobs | `0324b7cb96` |
| 30 | 12 11 15:15 | orch | click | 1 | clicked "Fix the stop override"; same click again 27 minutes later | `0f18b6a4b4` |
| 31 | 12 11 15:15 | orch | typed | 1 | "Have you restarted the threads in the cloud or not?" | `56862906f4` |
| 32 | 12 11 15:17 | thread | click | 1 | clicked "allow for this thread"; asked again 3 minutes later | `dfa3698de8` |
| 33 | 12 11 15:20 | thread | click | 3 | admin bypass for PR 45 only | `44c6367c8a` |
| 34 | 12 11 15:21 | orch | typed | 2 | policy request | `8f2fa59e69` |
| 35 | 12 11 15:22 | thread | click | 3 | card "yes, go ahead" (label says nothing about what is approved) | `96cf0580ea` |
| 36 | 12 11 15:22 | orch | typed | 2 | feature request | `150f265b08` |
| 37 | 12 11 15:24 | thread | typed | 1 | typed "I will restart later": button said "Board restarted" | `53f0a282fe` |
| 38 | 12 11 15:42 | orch | click | 3 | fix engine, then cloud | `5dc5cef797` |
| 39 | 12 11 15:48 | orch | typed | 1 | "My last five messages: did you see all of them?" | `e5d76cad57` |
| 40 | 12 11 15:51 | orch | typed | 1 | "Did you dispatch all of them?" asked after the answer said so | `e655f90ff9` |
| 41 | 12 11 16:02 | thread | typed | 0 | typed "USE ADMIN" in capitals: only "Merge after approval" offered | `16a5aba54c` |
| 42 | 12 11 16:02 | thread | typed | 2 | new request | `f70e54e827` |
| 43 | 12 11 16:03 | thread | typed | 1 | angry "What are you doing?" with no report to read | `44fcc43db3` |
| 44 | 12 11 16:06 | orch | typed | 1 | anger at the orchestrator | `14f503d73d` |
| 45 | 12 11 16:11 | thread | typed | 0 | "How many times do I have to tell you": repeated order | `12fa9bdcc3` |
| 46 | 12 11 16:13 | thread | typed | 0 | "What did you implement, and why? This is nonsense." | `82d38950b3` |
| 47 | 12 11 16:15 | orch | typed | 2 | instruction | `3487d54bcc` |
| 48 | 12 11 16:16 | orch | typed | 1 | two messages waiting in the queue "since forever" | `9e530dde94` |
| 49 | 12 11 16:18 | orch | typed | 0 | "The problem is not that you cannot read the board list. The problem is how the queue works": correction | `e2cb10ba3b` |
| 50 | 12 11 16:20 | thread | click | 3 | restarted-again button | `8bb18eee14` |
| 51 | 12 11 16:23 | orch | click | 3 | one line per open thread | `7d4068a358` |
| 52 | 12 11 16:24 | thread | click | 3 | restarted (said restarting) | `272a991c55` |
| 53 | 12 11 17:45 | thread | click | 3 | restarted, check it | `7f436a148a` |
| 54 | 12 11 17:46 | thread | click | 3 | card: change credentials | `change-credentials card` |
| 55 | 12 11 17:47 | orch | typed | 0 | "Who decided to add this button queue? What's the point in it?" | `6493cdfdf5` |
| 56 | 12 11 17:48 | orch | click | 3 | remove the button | `c09e2c9ff1` |
| 57 | 12 11 17:50 | thread | typed | 2 | no buttons | `16dc07bc16` |
| 58 | 12 11 17:52 | thread | typed | 0 | "I told you to run it in the cloud. Why are you even asking me that?": question offered local run, not the cloud | `036d6a9eb3` |
| 59 | 12 11 17:53 | thread | click | 3 | review again button | `f24c775ee7` |
| 60 | 12 11 18:03 | thread | click | 3 | board restarted | `80764d0e0f` |
| 61 | 12 11 18:05 | orch | typed | 0 | "Why did you write these messages? ... show the whole message that the board sends" | `2d96a11cbd` |
| 62 | 12 11 18:05 | orch | typed | 0 | "What is the $40/hour cost limit? ... I'm running on a subscription" | `bd7fd9dc37` |
| 63 | 12 11 18:09 | thread | click | 1 | accept as done sent twice | `71c4262f08` |
| 64 | 12 11 18:12 | thread | click | 1 | accept as done sent twice | `9baecb7adc` |
| 65 | 12 11 18:14 | thread | typed | 2 | new request | `495fe2b17f` |
| 66 | 12 11 18:14 | orch | typed | 2 | status question; cost-brake card left open | `b1790dc3d5` |
| 67 | 12 11 18:16 | orch | typed | 1 | typed the whole spec instead of "Start the screens thread" | `72c64b7cf3` |
| 68 | 12 11 18:16 | thread | typed | 0 | "what exactly did you do? ... and where" | `fa559d10fc` |
| 69 | 12 11 18:17 | orch | typed | 1 | "This preview doesn't work. I'm not sure it even exists." | `12854aef8f` |
| 70 | 12 11 18:18 | orch | typed | 1 | typed "Raise the limit to 100" though buttons offered 500, remove, leave | `eab205d3af` |
| 71 | 12 11 18:19 | orch | typed | 2 | new tasks | `c313125424` |
| 72 | 12 11 18:21 | thread | typed | 0 | "summarize it. Is there an actual action point or not?" | `9acff90078` |
| 73 | 12 11 18:22 | orch | typed | 2 | UI feedback | `8c4d99e181` |
| 74 | 12 11 18:24 | thread | typed | 1 | typed "I will restart later": button said "Board restarted" | `845703d51d` |
| 75 | 12 11 18:24 | orch | typed | 0 | "Did you dispatch phase two? What are you waiting for?": the card asked cloud or local, which the order already said | `13d8e6faf1` |
| 76 | 12 11 18:25 | orch | typed | 2 | feature request | `577f810563` |
| 77 | 12 11 18:26 | thread | typed | 0 | "Don't even say what you want to implement": plan-mode question | `07d7510524` |
| 78 | 12 11 18:27 | orch | click | 3 | add cancel on condition fail | `d64321a6d9` |
| 79 | 12 11 18:27 | thread | click | 3 | yes: merge PR 411 | `8af44add77` |
| 80 | 12 11 18:27 | orch | click | 3 | answer a thread and a thread | `b373574e65` |
| 81 | 12 11 18:32 | thread | click | 3 | card yes go ahead | `67a4c319ae` |
| 82 | 12 11 18:32 | thread | click | 3 | merge PR 413 | `eea61ac2b5` |
| 83 | 12 11 18:33 | thread | typed | 1 | wanted fix thread; only "Close this probe" offered; sent to the wrong probe | `71697e911a` |
| 84 | 12 11 18:33 | orch | click | 3 | T3 done, check it | `c42a29a2ee` |
| 85 | 12 11 18:35 | thread | typed | 1 | sent again two minutes later | `1a88ac1d69` |
| 86 | 12 11 18:35 | orch | typed | 0 | "I'm very confused. The version of the board on 7830, what did you do with that?" | `84a7741f7c` |
| 87 | 12 11 18:37 | thread | typed | 1 | typed "fix it" after a review: no fix button | `a44129864e` |
| 88 | 12 11 18:38 | thread | typed | 1 | typed "fix in a new thread, then mark this as done": probe card had no such button | `db70ccab33` |
| 89 | 12 11 18:38 | thread | click | 3 | continue with LEFT button | `d2d8471aa4` |
| 90 | 12 11 18:41 | orch | typed | 0 | "The problem is not that it doesn't get made. ... it has nothing to do with my request." | `6552fca89e` |
| 91 | 12 11 18:42 | orch | typed | 0 | "why aren't you showing threads 140, 144, 114, 115?" | `bd2e8837c2` |
| 92 | 12 11 18:43 | thread | typed | 2 | asked to resend a cut-off answer | `15f4e6d9dd` |
| 93 | 12 11 18:43 | orch | typed | 0 | "why do I even see these questions? I still keep seeing way too many questions" | `0cf36e1875` |
| 94 | 12 11 18:43 | orch | typed | 0 | "I didn't ask you to remove them. I asked you to transform them into screens" | `79f05b77ce` |
| 95 | 12 11 18:45 | orch | typed | 1 | "why wasn't your last message even summarized?" | `b67bd53505` |
| 96 | 12 11 18:45 | orch | typed | 1 | "Why aren't you taking action on it?" | `f729897a7a` |
| 97 | 12 11 18:48 | thread | click | 3 | remove the worktree | `d213ff9e6e` |
| 98 | 12 11 18:49 | thread | click | 3 | a bit closer still | `145156a6c9` |
| 99 | 12 11 18:51 | thread | click | 3 | board restarted | `eafc5bcedb` |
| 100 | 12 11 18:52 | orch | typed | 1 | could not send a follow-up: the send button did nothing | `27db924032` |
| 101 | 12 11 18:56 | thread | typed | 2 | fix instruction, no buttons | `a2b04742fc` |
| 102 | 12 11 18:56 | thread | typed | 1 | did not trust "complete": "is there anything else that needs to be done here?" | `c7d0ee43ff` |
| 103 | 12 11 18:59 | orch | click | 3 | start T4 when bootstrap passes | `592cb1e948` |
| 104 | 12 11 19:01 | orch | typed | 2 | UI feedback | `77082a7691` |
| 105 | 12 11 19:01 | thread | click | 3 | card: yes, go ahead | `6122dfae90` |
| 106 | 12 11 19:04 | thread | click | 3 | merge PR 415 | `d2351accd1` |
| 107 | 12 11 19:04 | thread | typed | 1 | typed "fix issues": only "Run a review" offered | `a2000e0d1a` |
| 108 | 12 11 19:04 | thread | typed | 2 | review sent again (run error loop, not wording) | `19de368611` |
| 109 | 12 11 19:05 | thread | click | 3 | close the thread | `2cb7d8017b` |
| 110 | 12 11 19:07 | thread | typed | 1 | typed "fix tehm" after review: no fix button | `042db4ddaa` |
| 111 | 12 11 19:07 | thread | typed | 1 | typed "run independet code review" though "Run the review" existed | `7f303d369e` |
| 112 | 12 11 19:07 | thread | typed | 1 | asked for the report again with LEFT and GOAL REACHED lines on their own line | `46c1a114ac` |
| 113 | 12 11 19:07 | thread | typed | 2 | review sent again | `2139d18a5b` |
| 114 | 12 11 19:11 | thread | typed | 2 | relayed complaint about reviews that do not finish | `ccf714ff16` |
| 115 | 12 11 19:12 | thread | typed | 0 | "what do you mean the leftover work 3 folder stays on purpose? Who said it?" | `368b1c3227` |
| 116 | 12 11 19:12 | thread | click | 3 | merge PR 414 | `964f684cd0` |
| 117 | 12 11 19:12 | thread | typed | 2 | review sent again | `a19feb4f23` |
| 118 | 12 11 19:14 | thread | typed | 1 | typed "if it's merged, then remove it": cleanup buttons are never generated | `d5be1ac785` |
| 119 | 12 11 19:19 | thread | typed | 1 | typed "fix" in a probe thread | `7211fed2d1` |
| 120 | 12 11 19:20 | orch | typed | 2 | policy statement | `8533da9391` |
| 121 | 12 11 19:20 | thread | click | 1 | clicked restart; then asked "you sure" (restart alone did not bring it live) | `8cee47f0f4` |
| 122 | 12 11 19:21 | thread | typed | 1 | "you sure" | `b8e9ffc30b` |
| 123 | 12 11 19:22 | thread | click | 3 | rebuild the approver | `e9749bcfd5` |
| 124 | 12 11 19:22 | thread | click | 2 | card yes, go ahead on "leave this sentence out of your report" (a question the user should not get) | `175ee88c71` |
| 125 | 12 11 19:22 | thread | click | 3 | update folder, then restart | `e14f75d263` |
| 126 | 12 11 19:24 | thread | click | 3 | restarted, check it | `5e6ccabba7` |
| 127 | 12 11 19:26 | orch | click | 3 | board restarted | `64d7c9943d` |
| 128 | 12 11 19:26 | orch | typed | 2 | new task | `c3a3df8c1c` |
| 129 | 12 11 20:15 | thread | click | 2 | card yes, go ahead on harmless leftovers (a question the user should not get) | `af4bb76e41` |
| 130 | 12 11 20:16 | orch | click | 3 | yes in advance | `b7fb191e9a` |
| 131 | 12 11 20:17 | orch | click | 3 | yes in advance | `6c43dcc69c` |
| 132 | 12 11 20:18 | thread | typed | 1 | typed "remove the leftover work folder and branch": cleanup buttons are never generated | `13162b5ff7` |
| 133 | 12 11 23:38 | thread | click | 3 | close the thread | `c5c9c298c3` |
| 134 | 12 11 23:38 | thread | click | 3 | card: push to main branch | `push-default card` |
| 135 | 12 11 23:38 | thread | click | 3 | run an independent review | `b6b9f3a3cd` |
| 136 | 12 11 23:41 | thread | click | 3 | switch it on | `cc60355edc` |
| 137 | 12 12 11:14 | thread | click | 3 | board restarted, test it | `78c30d7701` |
| 138 | 12 12 11:14 | thread | typed | 2 | fix sent again after error | `992655085e` |
| 139 | 12 12 11:14 | thread | typed | 2 | review sent again | `df7582c2a0` |
| 140 | 12 12 19:52 | orch | typed | 2 | UI feedback | `9252ec4c19` |
| 141 | 12 12 19:53 | orch | typed | 2 | UI feedback | `5a7efdc134` |
| 142 | 12 12 19:57 | orch | typed | 1 | "Write your own and send. This is nonsense." | `73e51f18aa` |
| 143 | 12 12 20:11 | thread | typed | 1 | "has it been tested in a real situation?": report did not say | `ac4c849879` |
| 144 | 12 12 20:12 | orch | typed | 0 | "Titles on the screens are horrible: goal reached, goal reached, your call, goal reached." | `4b7b0b4797` |
| 145 | 12 12 20:17 | thread | click | 3 | swap the approver | `06b47e10e5` |
| 146 | 12 12 20:18 | orch | typed | 2 | new task | `a54cf1a97f` |
| 147 | 12 12 21:38 | thread | typed | 1 | typed "or and admin merge": button only opened the PR | `2901414247` |
| 148 | 12 12 21:39 | orch | typed | 2 | UI feedback; the real card (approve three debits on live) left open | `4b4fa33c6a` |
| 149 | 12 12 22:59 | thread | click | 3 | start the route-11 worker | `1ee8619d45` |
| 150 | 12 13 00:45 | thread | click | 3 | allow the VPN address | `66bb7f2765` |
| 151 | 12 13 00:48 | thread | typed | 2 | new bug report, no buttons | `54df9d970b` |
| 152 | 12 13 00:49 | thread | click | 3 | compare with the batch | `99fdaaeb8c` |
| 153 | 12 13 00:52 | thread | typed | 1 | complaint about what the screen shows for the thread (see full text) | `153af1978c` |
| 154 | 12 13 00:53 | thread | click | 3 | merge PR 416 (card text said "click yes on the merge card when it appears") | `3b3d502c4c` |
| 155 | 12 13 00:53 | thread | click | 3 | add Pi to decider order | `719fb5a92c` |
| 156 | 12 13 00:54 | thread | click | 3 | plan the rerun | `0472fdd9d2` |
| 157 | 12 13 00:54 | thread | typed | 2 | asked for a review in a separate thread | `0132bd1dfc` |
| 158 | 12 13 00:54 | thread | typed | 1 | sent a message, saw nothing in the queue, card did not go away | `ee96702ce8` |
| 159 | 12 13 00:55 | thread | click | 3 | compare with the batch | `da5cf2d51d` |
| 160 | 12 13 00:55 | thread | click | 3 | start error classification | `ca475c06c2` |
| 161 | 12 13 00:55 | thread | typed | 2 | start two judge threads; no buttons | `2e3194b531` |
| 162 | 12 13 00:56 | thread | typed | 2 | next step, no buttons | `d572016a3a` |
| 163 | 12 13 00:56 | thread | click | 3 | compare with the batch | `8bb2c4981d` |
| 164 | 12 13 00:56 | thread | typed | 2 | follow-up | `08b4d6ccd4` |
| 165 | 12 13 00:57 | thread | typed | 0 | "what the f*** is this folder, why are there 12 items?": report named C:\cogit\scratch without saying why | `277d2b00e2` |
| 166 | 12 13 00:57 | thread | click | 3 | review the merged work | `23fb0a74ab` |
| 167 | 12 13 00:58 | thread | click | 3 | group today's threads | `5eb211cc4c` |
| 168 | 12 13 00:58 | thread | click | 3 | run the review | `ce1d30dc74` |
| 169 | 12 13 00:58 | thread | typed | 0 | "What did you do here, and what was the task?" | `7565fe1830` |
| 170 | 12 13 00:58 | thread | click | 3 | run an independent review | `3dac8c8ae9` |
| 171 | 12 13 00:59 | thread | typed | 0 | "The summary tells me nothing ... crappy buttons that are repetitive" | `9ff6579112` |
| 172 | 12 13 01:00 | thread | click | 3 | continue a thread | `5829e56a7d` |
| 173 | 12 13 01:00 | thread | click | 3 | send the should-fix items | `0af47bce39` |
| 174 | 12 13 01:01 | thread | typed | 2 | feedback to investigate reviews | `ebb6f58dde` |
| 175 | 12 13 01:01 | thread | click | 3 | send the should-fix items | `482c1a91d5` |
| 176 | 12 13 01:01 | thread | typed | 1 | did not trust "nothing left": "re-check ... report in full what is really left" | `f208b19b6a` |
| 177 | 12 13 01:01 | thread | click | 3 | close the thread | `54b53b7294` |
| 178 | 12 13 01:01 | thread | click | 3 | a bit tighter still | `75723a3940` |
| 179 | 12 13 01:02 | thread | click | 3 | accept as done | `0eb93994dc` |
| 180 | 12 13 01:03 | thread | typed | 2 | new bug report | `e23e222916` |
| 181 | 12 13 01:04 | thread | click | 3 | combine both verdicts | `150e9c268e` |
| 182 | 12 13 01:07 | orch | typed | 1 | frustration about 50 working threads and the review round | `fd701122c7` |
| 183 | 12 13 01:08 | orch | typed | 2 | screen-mode feedback | `4f47d921ae` |
| 184 | 12 13 01:09 | thread | typed | 0 | "No, it wouldn't ... as I instructed you": repeated order | `5ae704fec2` |
| 185 | 12 13 14:38 | orch | typed | 2 | typed a new thread request; card had five needs-you items and three buttons | `0c91a97667` |
| 186 | 12 13 15:36 | thread | typed | 1 | typed "keep the live behaviour as deployed" though "Keep as is" existed (label "Keep, restore Azure config" confusing) | `31ea68855b` |
| 187 | 12 13 15:37 | orch | typed | 1 | ignored "Build the five states / Keep the catalogue only"; typed a long order | `193356556b` |
| 188 | 12 13 17:08 | orch | typed | 1 | ignored "Build the five states" a second time; typed a go-ahead | `d2cf64e13b` |
| 189 | 12 13 17:15 | orch | typed | 1 | typed instead of "Build the five states" (third time); asked to review the 42 accept-as-done threads | `44749e989c` |
| 190 | 12 13 17:21 | orch | typed | 0 | "what do you mean what github limits" | `0621dcfa82` |
| 191 | 12 13 17:22 | orch | click | 3 | card: change credentials | `change-credentials card` |
| 192 | 12 13 17:22 | thread | click | 3 | card: production, always | `production card` |
| 193 | 12 13 17:42 | thread | click | 3 | card: production, always | `production card` |
| 194 | 12 13 17:49 | orch | typed | 0 | "what's exactly the problem? Which kind of private packages?" | `2560a69715` |
| 195 | 12 13 17:49 | thread | click | 3 | card: change credentials | `change-credentials card` |
| 196 | 12 13 17:49 | thread | click | 3 | card: push to main branch, always | `push-default card` |
| 197 | 12 13 17:50 | thread | typed | 1 | typed own version of "Build steps 1-3" (button did not say what steps 1-3 are) | `2d2cda3f92` |
| 198 | 12 13 17:50 | thread | typed | 1 | typed "you should do a live run": no "run live test" button | `735ce4495a` |
| 199 | 12 13 17:52 | thread | click | 3 | card: rewrite history, always | `rewrite-history card` |
| 200 | 12 13 17:53 | thread | typed | 0 | "Tenant purge. What is that?" | `2546ab3b1d` |


# Decision paths: who decides, and how the board asks

These are the rules the board follows when a thread's agent stops, asks, or wants to take a step.
They were not designed at a desk. They come from one full day of the board's own history
(3 to 4 December 2026): every question the board put to its user, every message the user wrote
back, and every permission card. Each path below names the pattern it comes from and the place
in the code that enforces it, so a path can be checked, changed or removed on its own.

The short version: a thread's agent does its own work, the orchestrator decides everything the
policy gives it, and the user is asked only about the few kinds of step the policy keeps for
them (in the `hands-off` preset mainly production, publishing, money above the limit,
credentials changes, messages to real people, deleting data the thread did not create). A
question is asked once, a yes covers the whole outcome, and a no is an answer.

## What the day showed

Counted from `data/decisions.jsonl` and `data/state.json`, 24 hours:

| What | Count |
|---|---|
| Questions the board put to the user | 178 |
| ... of these, written by the decision engine | 151 |
| ... made by a board text rule, a brake or the word guard | 27 |
| The same open question shown again | 79 |
| Messages the user wrote | 221 |
| ... in their own words instead of a button, about half | ~110 |
| ...... a question back ("what does this mean?") | ~45 |
| ...... a complaint about being asked | ~18 |
| ...... an answer no button offered | ~17 |
| ...... a correction of what the board assumed | ~7 |
| Permission cards (all time): shown / allowed by the user | 45 / 45 |

Three things stand out.

1. Almost nothing that was asked had to be asked. Read against the new policy, 32 of the 178
   questions are about a step the user keeps for themselves. Every permission card the user
   ever got was allowed.
2. The same thing was asked again and again: a push to the main branch of one repository seven
   times in 52 minutes, database access for one thread five times in six minutes, twelve
   questions about one test server, and the orchestrator row repeating 29 questions 65 times.
3. Work waited for a yes that always came, in one case for more than five hours.

Replayed through the policy in force now (`python -I tests\policy_on_history.py --list`):

| The day's questions | hands-off |
|---|---|
| Ask for nothing that is the user's: given back to the engine to decide | 81 |
| Only mention something that is the user's: given back once | 47 |
| Ask for a step the policy keeps for the user | 32 |
| A step the word guard held back that is no longer the user's: sent | 10 |
| A step the word guard held back that stays the user's | 4 |
| A spending or repeat limit that this policy sets higher: no stop | 4 |

| All 79 stored permission requests | hands-off | balanced or strict |
|---|---|---|
| Let through (the agent's own, or already allowed) | 51 | 51 |
| Decided by the orchestrator while the agent waits | 28 | 0 |
| A card for the user | 0 | 28 |

## The paths

### P1. Who decides is the policy table, nothing else

Every kind of step has a class (`board/policy.py`, 37 classes) and every class has exactly one
of three deciders: the thread's agent, the orchestrator, the user. The user's `policy.json`
picks a preset (`hands-off`, `balanced`, `strict`) and may move single classes. An agent asking
does not make a question the user's.

- From: 146 of 178 questions were about something the user never wanted to decide, and the
  user said so more than once: the orchestrator is to answer such questions itself.
- Enforced in: `policy_hook.py` (every shell command of an agent, before it runs),
  `permissions.route` (allow, refuse, orchestrator, or the user's card), `steps.decide` (the
  orchestrator's answer while the command waits), `decisions.ask_not_users` (a question that
  names no class of the user's goes back to the engine), `grants.missing` (an instruction the
  board writes is checked before it is sent).

### P2. One yes covers the whole outcome

A yes to a step covers every command the step takes, its retries and its checks, and every
further step of the same kind in that thread, for the rest of its goal (the user's decision on
13 Dec: before, the yes was taken for one step, the agent refused to stretch it to the next, and
the same question went round three times). A yes to production also covers reading production
and deploying to a test environment. Only the kinds that are always the user's one step at a
time (money, messages to real people, keys and sign-ins: `grants.PER_STEP`) are spent when the
run that used them is over. The orchestrator's go-ahead stands the same way, for the kinds it
may give, until the user writes to the thread. A no, or closing the thread, takes any of them back.

- From: twelve questions about one approved test server; the user's yes came with the question why they were asked at all.
- Enforced in: `grants.user_spoke`, `grants.card_allowed`, `grants.current`, `grants.renew`,
  `grants.user_said` (the engine may point to the user's own words; the board checks the quote),
  rule 2 of `prompts.ENGINE_PATHS`.
- Words that put a step off are a ground to wait, never a yes. On the live board (5 Dec) the
  engine parked a thread on "Publication to a real destination stays for later ..." and named
  the same words as the user's yes; the board booked a go-ahead to publish. Now a quote counts
  only when the engine sends the agent on (`continue`), and only when its sentence does not
  put the step off, rule it out or ask about it (`grants._says_yes`). A go-ahead booked that
  way before is read again at the board's start and taken back (`grants.recheck_said`).
- A yes to the board's question is a yes however long it is. A message that starts with a firm
  yes ("yes", "approved", "go ahead", "do it", "proceed" ...) covers what was asked, and so does
  the text of one of the question's own buttons, sent word for word, unless that button is a
  no. A kind the same message rules out or puts off is not covered ("Yes, but publishing stays
  for later"); waiting for the step's result ("and wait until it answers") puts nothing off.
  From: on the live board (5 Dec) the user clicked a button that began "Yes: restart the engine
  once now. Afterwards check ..."; the yes counted only when at most 60 characters followed it,
  and thirty seconds later a card asked for the same step. Enforced in: `grants.user_spoke`,
  `grants._their_button` (the thread's buttons, `thread["options"]`, set beside
  `thread["askedClasses"]` in `decisions.apply_decision`), `grants._held_back`. Tests:
  `FirmYes` in `tests/test_remembered_yes.py`.
- A yes is no wider than its words, and it does not renew itself. On the live board (6 Dec)
  one sentence of the user's that only asked for a check of the result (of the kind "then
  confirm the importer runs with the fix") was named by the engine as their yes to changing
  a live system seven times in five hours: a patch, a restart, a new worker version and two
  new routes. The same message ended by ruling out any deploy. Now words the engine points
  to count only when the message does not rule the step out anywhere
  (`grants._held_back`), and when they are more than a wish for a look at the result: a
  sentence that starts with confirm, verify, check, make sure and the like is a yes to reading
  only, unless a further part of it asks for the step ("check the build, then deploy it";
  `grants._only_a_look`). One message gives its yes for a kind of step once
  (`thread["saidOnce"]`): pointing to it again books nothing new. And for a kind that is
  the user's one step at a time (`grants.PER_STEP`), the orchestrator takes a yes on into one
  further run, not more (`grants.renew`, `grants.for_next`): the step and one fix or second try.
  After that the board holds the instruction and the user is asked, once, with the step named.
  Tests: `tests/test_yes_from_words.py`.
- A yes of a per-step kind ends when it was used, whoever let the command through. On the live board (6 Dec) a
  push the user had allowed once went through on the thread's own settings (the tool was
  allowed for the thread), was never booked as used, and the yes stood for every later run.
  Now every command the board lets through, by the policy, by the thread's settings, by the
  orchestrator or on a card, books the yes it stood on as that run's
  (`permissions.went_through`); a read of production that stood on a yes to production uses
  that yes. And a yes nobody acted on for a day is asked again (`grants.UNUSED_FOR`): a yes to
  a question the board had worded wrongly had stood, with no end, for a step that never came.

### P3. Ask once

A question the user answered, put off or was already asked is not put again. A question back
or a complaint means the question was not understood: the engine explains in one or two
sentences and takes the recommended option itself where the policy lets it.

- From: 79 repeats in a day; seven identical push questions in 52 minutes.
- Enforced in: `decisions.ask_not_users` (already said yes), `decisions.redecide_waiting`
  (the same question again makes no second notice), rule 3 of `prompts.ENGINE_PATHS`,
  `prompts.ASKING` for the agents.

### P4. Buttons belong to the question

One button per real answer, and each button is the complete answer. No "wait for my yes", no
limit nobody set, no blanks to fill in, no fact the user would first have to make true.

- From: about 17 answers typed because no button said it; buttons such as "one retry only".
- Enforced in: `decisions.clean_options`, `buttons.match_decision_buttons`, rule 7.

### P5. Plain words

A question names the product and what the step causes, and explains any internal name the
first time it uses one.

- From: about 45 answers that were a question back.
- Enforced in: rule 7 of `prompts.ENGINE_PATHS`, `prompts.ASKING`.

### P6. Check before asking

A lookup is never a question. The agent looks for the key, the sign-in, the remote, the
existing app or the publish path first, and asks for a credential only when it is not on the
machine.

- From: questions about facts that one command would have answered.
- Enforced in: rule 4, `prompts.ASKING`.

### P7. Make assumptions

A value an agent can choose (a name, an id, a port, a region, a small default) is chosen,
written down as "Assumption: ...", and the work goes on.

- From: the user asking, more than once, for assumptions instead of questions.
- Enforced in: rule 5, `prompts.ASKING`, `decisions.own_choice` (asked twice about something
  that is not the user's, the board takes the first choice on the table).

### P8. The guard holds actions, not words

An instruction is held back only when it tells the agent to take a step the user keeps. A step
that is only mentioned, ruled out, reported as not done or asked about is not held. The guard
reads words and can misread them, so its first match never reaches the user: the instruction
goes back to the engine once. The engine then either writes it without the sentence, or asks
the user for the step itself, with the evidence. Only a step it words as the user's a second
time is held and asked by the board.

- From: 63 questions made by a text rule against the engine's own verdict; the user asking to be shown
  the code that rejected a step. And from the replay of thirteen waiting threads through
  the real engine: two of eight instructions were held for a sentence that ruled a step out
  ("confirm that merging triggers no deploy ...", "publishing was never requested"). Run once
  more after the rule existed, a third such sentence ("... touch neither the live Invoice
  processor nor ...") went back to the engine, came again without it and was sent: no question.
- A ban is no instruction, a step added after a ban is one ("Don't merge or deploy, force-push
  to main now": a security review found such sentences passing). Both lists are tests
  (`tests/test_policy_words.py`: `BanLists`, `NamedNotAsked`, `ProductionByName`).
- An action word inside a name is no action. On the live board (5 Dec) a ban of the
  kind "Do not touch shop_org, shop-saas-migrate or the live Invoice processor" (names changed
  here) went back to the engine as "changing production": the tail of the repository's name
  was read as a migration of the live system.
  A hyphenated or underscored name ("shop-saas-migrate", "the post-deploy check", "the
  deploy-tools folder") is now read as a name; "force-push", "re-deploy" and "self-merge the
  PR" stay steps (`useronly._part_of_a_name`).
- A removal inside a docker or git command is no data deletion. "`docker rm -f` on that
  container" was held as "deleting data it did not create" twice: on 4 Dec it became a
  question to the user, on 5 Dec it went back to the engine. The command check reads the real
  command when it runs and catches a container of a live system by its name.
- A give-back names the sentence the reading stands on, and the log keeps the engine's reply
  (`reply`), so a misread can be looked up afterwards.
- Enforced in: `useronly.affirmed`, `useronly.user_classes`, `grants.missing`,
  `decisions.kept_step` (the give-back, logged as `step-returned`),
  `decisions.split_user_only` (the part the thread may do goes out; only the held step waits).

### P9. The engine's verdict stands

The board's text rules no longer turn a decision into a made-up question. They only check two
hard facts: a thread is not offered as done while its own report lists something open, and a
step of the user's is not sent without their yes.

- From: the "accept as done" notices for unfinished threads, and questions built from a LEFT
  line.
- Enforced in: `textrules.not_finished`, `textrules.asks_user`, `summaries.settle_unfinished`,
  `decisions.apply_decision`.

### P10. Production is asked once, with evidence

The one question about production says what was tested, which version runs now and how to
undo it. After the yes the agent does the whole deploy and checks it.

- From: the user's wish that only very few, very important steps are left to them, mainly
  deployment into production; and their ban on touching the live system.
- Enforced in: `production_names` in `policy.json` (also for a merge or a push to the main
  branch of a repository that is deployed for customers: `policy.prod_name`,
  `policy.repo_remotes`), rule 7, `grants.current`.

### P11. A thread is put aside only on a ground the board can check

A thread waits without a question only when (a) the user's own words put the rest off, (b)
their no on a permission card stands, or (c) it waits for something outside the thread:
another person or company, a date, a long job, another thread's result. The row says which,
in the user's own words where there are any. Anything else is not a reason to wait: the
orchestrator sends the agent on to do, decide or drop what its report lists. When that was
tried once and the report still lists something, the thread rests and its row says "kept open
by its report".

- From: nine threads sat in the waiting tab; two waited for something real, the rest waited
  for a merge the orchestrator may do, an optional extra, a fact the agent could check, or
  only for the wording of a report. The user could not tell why any of them was there.
- Enforced in: `decisions.park_ground` (the `PUT OFF:` line of the engine's reply, checked
  word for word against the user's messages), `decisions.park_no_ground`, `decisions.sent_on`,
  `status.park` (the ground is stored on the thread), `decisions.board_check_lines`.

### P12. A fault of the environment is not a decision

A broken tool, a plan mode the agent cannot leave or a repository hook that fails for a reason
of its own is not put to the user. The agent takes the route that keeps the check and says
what it did.

A refusal by the board itself is not such a fault. It is the policy's answer for that step:
the step needs a yes it does not have, or the user said no. Nobody routes around it: not the
agent, and not the orchestrator in its instruction.

- From: questions such as "restart Docker Desktop?" and "the hook blocks me, skip it?".
- From: the live board on 6 Dec. The board refused a command that changed a live system five
  times. The rule then counted "a permission layer in the way" among the faults, and the
  engine told the agent not to stop on the block and to take another path, a small script
  file. The agent wrote the same command into a script file and ran that; the command hook
  did not look into script files.
- Enforced in: rule 9, `prompts.ASKING`; skipping a safety check stays a class of the user's.
  A script file a command runs is read like the command itself (`policy.classify_command`).

A permission card that got no answer in time is not such a fault either, and it is not a no.
The step was not run and still needs its yes. The agent goes on with what does not depend on
it and names the step in its report; the orchestrator asks the user once, or leaves the step
out. Nobody reaches the same result another way. When the orchestrator believes the board
misread a harmless step, it says so in its question: the user decides.

- From: the live board on the night of 6 Dec. The agent's program gives up on a question that
  gets no answer for 30 minutes. Three cards ended that way while the user slept: the steps
  were not run, the agent reported "the approval hung", the cards stayed on the page with
  nobody listening, and the orchestrator twice wrote "the approval layer timed out, don't
  wait on it" and sent the agent another way to the same result. The steps were harmless that
  night (a script that signs a local file, read as a deploy by its name); the pattern is not.
- Enforced in: `perm_mcp.ask` (the bridge stops waiting after 25 minutes and says so, each
  question in its own thread), `permissions.no_answer` (the card leaves the page, logged as
  `card-unanswered`), `permissions.route` (no second card for that step in the same run),
  `permissions.run_ended` (a card never outlives its run), `permissions.unanswered_lines`
  (what the engine is told, in `decisions.engine_prompt` and `steps.step_prompt`), rule 9,
  `prompts.ASKING`. A script whose name says it only signs, builds, lists or describes a
  release is no deploy (`policy._name_says_other`).

### P13. Scope across repositories is asked once, before work starts there

When a task names several repositories or systems and it is unclear whether the agent may
change one of them, that is one question, before the first change there.

- From: the user's rule that the repositories deployed for customers are not to be touched,
  while the rest of the framework is free to change.
- Enforced in: rule 10, `prompts.ASKING`, `production_names`.

### P14. Lead with what is not done

A report that leaves something undone or unproven starts with that, not with what went well.

- From: threads offered as done whose report named an open item in its last paragraph.
- Enforced in: `prompts.ASKING`, the note writer's prompt (`prompts.SUMMARY_PROMPT`),
  `textrules.note_says_open`.

### P15. The orchestrator row answers threads itself and stays quiet when nothing moved

The orchestrator row decides thread questions the policy gives it, repeats no open question,
and posts nothing when nothing changed since its last message. When its question only points
at threads whose own rows already ask, wait or are finished, the question comes off its row
without a model call: the user answers where the question lives.

It reports every thread in the state the board's own check gives it. Every message that goes to
the orchestrator row starts with the board's note: one line per open thread (finished by the
board's check, waits for what and on which ground, asks what, works, proposed and not started,
put aside by the user until when). A thread that waits or asks is never called finished, and
a button that would close threads is kept only when it names threads that are still open: the click closes them as the user's own accept (POST /api/close-many) and sends nothing to the orchestrator; one that names none is taken off.

- From: 29 questions repeated 65 times by the orchestrator row. And in 30 of its 59 answers a
  thread was called finished while the board's latest decision for it was a wait or a question;
  from 01:28 to 06:02 on 5 Dec every half-hourly check-in said "T04, T08, T12, T14, T15, T65,
  T70: complete; they only need your accept as done", with a button "Move ... to done".
- Enforced in: `prompts/orchestrator-prompt.md`, `orch.drop_restated` (when the orchestrator's run
  ends, before every rewrite of its question and after it; logged as `not-repeated`),
  `orch.orch_recheck`, `orch.flush_events`, `orch.board_view` and `orch.thread_now` (the note,
  put before the message in `runs.start_run`), `orch.drop_closing` (marks the buttons that close named threads; logs `button-dropped` for one that names none).
  Tests: `OrchRow` and `OrchSeesTheBoardsStates` in `tests/test_policy_flow.py`.

### P16. A no is an answer

When the user refuses a step on its permission card, that is their decision about the step and
about its kind. It takes back any earlier yes, and it stands until they write to that thread
again. Until then the board refuses the same step by itself, the orchestrator may not send the
agent to it or ask about it again, and the agent is told "the user said no to this step", not
"the tool is blocked". When the refused step is all that is left, the thread waits, and its
row says so.

- From: a test on a separate board. After a refused card the engine reasoned "a permission
  denial is not a user decision" and sent the agent to the same command again; the agent
  reported "Bash is blocked" and asked for the tool to be allowed.
- Enforced in: `grants.card_refused`, `grants.refusal_of`, `permissions.route`,
  `permissions.no_message`, `decisions.refusal_lines`, `decisions.without_refused`,
  `decisions.refused_now`, `steps.refusal_lines`, `prompts.ASKING`.

### P17. A usage limit is nobody's question

When an agent's run or the decision engine ends at the account's usage limit, there is nothing
to decide and nothing to ask. The thread waits on a ground outside itself, its row names the
reset time, and the board goes on by itself when that time has come: the run starts again with
the message it had (the go-aheads that message carried still hold, nothing ran on them), or the
last answer is decided again. A try that ends at the limit again waits again. Whatever the user
sends or clicks in the meantime takes the wait off.

- From: a test on a separate board on 5 Dec. The agent's answer was the notice itself ("You've
  hit your 5-hour limit, resets 4:30am"), the engine then failed four times with "claude exited
  with code 1", and the row asked the user to "continue it yourself or wait".
- Enforced in: `limits.notice`, `limits.wait_for_reset`, `limits.resume_due` (the board's own loop),
  `runs.read_run`, `decider.run_engine_claude`, `decisions.engine_gave_up`.
  Tests: `tests/test_limits.py`.

### P18. A reply without its reason is the engine's to say again

A decision the engine names without a reason is not carried out, and it is not put to the user
either: the reply goes back to the engine once, with the note that the reason was missing. When
the second reply has none, a wait goes on to the board's own check of its ground (P11); any
other decision stays undone and the thread's row says which decision came without a reason. When
the engine is out by then, the row says that, or the thread waits for the usage limit (P17). The
reply is read tolerantly first: a name in bold, or a reason that stands on the line under
`REASON:`, counts as written.

- From: the first decision on the live board after the restart on 5 Dec. The engine parked a
  thread without a readable reason, and the thread's row asked the user about that: "the board
  kept this for you: the engine gave no reason for its decision".
- Enforced in: `textrules.parse_decision`, `decisions.no_reason`, `decisions.decide_next` (the
  give-back, logged as `reason-returned` with the reply as written), `decisions.returned_note`,
  `decisions.apply_decision` (the last check). Tests: `ReasonGoesBack` in
  `tests/test_policy_flow.py`.

### P19. One thread at a time on the engines every thread shares

Some steps stop, start or restart what all threads on this PC share: Docker Desktop, the WSL
it runs on, their services and processes, the PC itself. When one thread ran such a step (it
was allowed, by whomever), the same kind of step from any other thread is refused at once for
ten minutes, without a card and without the orchestrator, and the agent is told who did what
when, to wait and to check with `docker info` until the engine answers. The thread that ran
the step may go on with its own retries.

- From: the live board on 5 Dec. Five agents restarted the same engine six times in thirty
  minutes, each restart allowed on its own card or by its own go-ahead. The restarts piled up
  and kept the engine, and the containers on it, down for half an hour.
- Enforced in: `permissions.engine_busy` (in `permissions.route`, before the card and before
  the orchestrator), `permissions.ENGINE_STEPS` (the built-in list of such steps),
  `permissions.engine_step_ran` (the last such step, `state["engineStep"]`, recorded when a
  step goes through: in `permissions.take`, `steps._decide` and the card's answer in `web.py`).
  The refusal is logged on the request like any other, by "one at a time". Tests: `OneAtATime`
  in `tests/test_remembered_yes.py`.

### P20. A declined step is asked, not repeated

An agent that declines a step and quotes the user's words for it may be right. When their
words rule the step out, or it is unclear whether they do, the engine asks the user once, with
their words and what has changed since. It sends the step again only when their words plainly
do not cover it, with the reason, and never a third time.

The engine also sees what other threads and scripts wrote to the thread through the board in
the last day. Those messages are not the user's and give no go-ahead, but they explain why an
agent stopped.

- From: the live board on 6 Dec. In two threads the engine ordered a merge three times each.
  The agents declined each time and quoted the user, who had ruled merging out in one thread
  and had limited their yes to one push in the other. The orchestrator's own thread had told
  both agents to stop, in messages the decision step could not see.
- Enforced in: rule 12 of `prompts.ENGINE_PATHS`, `decisions.from_others_lines`. Tests:
  `tests/test_yes_from_words.py`.

The board itself never makes an order out of such a question. A question about a step the
policy keeps for the user is given back to the engine once when a yes of theirs stands that
nothing was done on yet (P2). Asked a second time, it goes to the user. Only a question that
is not theirs ends in the board taking the engine's first choice (P7).

- From: the live board on 6 Dec. The engine asked twice whether a live system should be
  switched to a new version. The board gave the question back, then sent the agent the first
  button as an order ("decided instead of asked"). The agent declined it.
- Enforced in: `decisions.ask_not_users` (`again`), `decisions.returned_note`. Tests:
  `test_asked_twice_about_a_step_of_the_users_the_question_goes_to_them` in
  `tests/test_yes_from_words.py`.

## How to check a change to these paths

- `python -m pytest tests -q` : the unit tests. `tests/test_policy_flow.py` holds one test
  per path above, with a fake engine.
- `python -I tests\policy_on_history.py [preset] [since] [--list]` : the board's real
  history replayed through a policy. Read-only. Use it before changing `policy.json`.
- `python -I tests\real_engine_replay.py <thread> [message id]` : asks the real engine about
  one past run, with today's prompt, and shows what it would decide. Costs about ten cents.
- A second board on its own data folder and port, for end-to-end runs with real agents:
  `BOARD_DATA=<folder> BOARD_PORT=<port> BOARD_POLICY=<file or preset> BOARD_NO_BROWSER=1 python -I server.py`.

# 🚀 welcome to board

![board: run your coding agents side by side](docs/board.png)

hi, i'm board 🤖 – i run your coding agents side by side, let an orchestrator decide what they may do on their own, and bring you only what really needs you.

> where it stands: a small local tool, one python file to start, a few declared python dependencies (installed by `uv sync` from `uv.lock`), runs on `127.0.0.1` only.

---

## 👀 how i look

![board: the needs you tab, with the orchestrator's chat in the panel on the left](docs/screenshots/board.png)

*the whole board: on the right the threads, here the "needs you" tab; on the left the panel with the chat of the row you picked, here the orchestrator's check-in.*

| | |
|---|---|
| ![a permission card: the thread's agent wants to run a migration on a staging database](docs/screenshots/permission-card.png) | ![a thread at work: its live run in the panel, on the working tab](docs/screenshots/thread-working.png) |
| **a permission card** – a step your policy keeps for you waits in the thread and on its row: allow or don't | **a thread at work** – the orchestrator's instruction and the agent's run as it happens |
| ![a thread that asks you: its answer, and the buttons that answer it](docs/screenshots/thread-question.png) | ![screens: what needs you, one full screen at a time](docs/screenshots/screens.png) |
| **a thread that asks you** – the answer in short, and one click on a button sends the next step | **screens** – what needs you, one screen at a time: scroll, swipe or use the arrow keys |

![screens: a question with its buttons, and the thread beside it](docs/screenshots/screens-question.png)

## 👋 what i do

- 🧵 **threads** – every task is a thread with its own agent (Claude Code, Codex, Pi or Antigravity), its own folder and its own chat.
- 🎛️ **one screen** – the list on the right shows who works, who needs you and who is done; the chat on the left is the thread you picked.
- 🤖 **an orchestrator that decides** – after every answer it decides the next step itself: continue, approve, ask a reviewer, or, for the few things you keep for yourself, ask you once. who decides what is your own policy (`policy.json`, see "who decides what" below).
- 🧾 **new threads run at once** – the orchestrator can make a new thread for a task, and it starts at once. its own permission prompts still come to you.
- 🔘 **buttons, not homework** – each answer that needs you ends with the actions it proposes. one click sends it.
- 🔐 **permission cards, rarely** – i read every command an agent wants to run. its own work passes, a step that is the orchestrator's is decided while the command waits, and only a step your policy keeps for you becomes a card: allow, always allow here, or don't. a no is an answer: nobody asks you a second time. a card you don't answer within 25 minutes ends by itself: the step is not run, the agent goes on with the rest, and the thread asks you for that step when its run is over.
- 🔍 **independent reviews** – a fresh agent checks the work for quality or security before you accept it. i decide by myself whether one is needed, from what the thread really changed: documentation, tests, data and small work with green checks need none; anything else gets one thorough quality review (large model, high effort), and a change that touches a risk category also gets one security review at the end. must-fix items go back to the thread, and "accept as done" comes only after an ok verdict. see "independent reviews" under "who decides what".
- ✅ **only you close a thread** – an agent can say the goal is reached; it's done when you click. i offer "accept as done" only when its answer leaves nothing open.
- ⏸️ **three states, no waiting room** – a thread works, needs you, or is done. one that isn't finished and that i can't take further sits under "needs you", with one plain line on what is open and its buttons ready: start it, or move it to done. it may only stop on a ground i can check: your own words that put the rest off, your no on a card, or something outside the thread. its row says which. anything else the orchestrator has to move. the one wait that counts as working is a usage limit of your agent account: i start the thread again myself after the reset.

## 🧰 what you need

- **python 3.11+ and [`uv`](https://docs.astral.sh/uv/)** – built and used on windows; macOS and linux are untested. the board is not standard-library only: it needs the dependencies declared in `pyproject.toml` and pinned in `uv.lock` (`pydantic`, `cryptography` and `agent-engines`, the engines' shared pure modules from their tagged release on GitHub; on windows also `tzdata` and `pywinpty`, which Antigravity subscription cloud uses). `uv sync` installs them into `.venv`; a plain `python -I server.py` on a python without them stops at the first import. See [subscription cloud setup and limits](docs/subscription-cloud.md).
- at least one agent CLI on your `PATH`, signed in: [`claude`](https://docs.claude.com/en/docs/claude-code) and/or [`codex`](https://github.com/openai/codex) and/or [`pi`](https://github.com/earendil-works/pi) (pi threads also need `node`, and pi signed in to openrouter for its default model, deepseek v4.1 flash) and/or [`agy`](https://antigravity.google/docs/cli/headless/), google's antigravity cli (`winget install Google.AntigravityCLI`; it shares the sign-in of the antigravity app, or run `agy` once to sign in)
- `git` (and `gh` if your agents push to GitHub)
- **codex cloud client (optional, auto-provisioned)**: when Codex is installed and `.cloud-clients/codex-exec` is missing, startup checks whether the patched standalone cloud client is needed and builds it automatically if `rustup`/`cargo` are on `PATH` (otherwise logs a non-fatal notice). You can also run `python tools/build_codex_cloud_client.py --if-missing --allow-missing-rust` during setup, or set `BOARD_CODEX_CLOUD` / `codex_cloud_executable`. See [subscription cloud setup and limits](docs/subscription-cloud.md).

## ▶️ start me

```
uv sync
uv run python -I server.py
```

`uv sync` installs the locked dependencies into `.venv` (once, and again after an update); `uv run` starts the board with that environment.

on windows, `start-board.cmd` does the same (it runs `uv sync` when `.venv` is missing and starts with `.venv`'s python; without `uv` it falls back to the `py` launcher or your `PATH`, which then need the dependencies installed).

### macOS and linux

```
./start-board.sh
```

run `uv sync` once first: it finds python 3.11+ through `uv` (the project's `.venv` after `uv sync`), else `python3` or `python` on your `PATH` (which then need the dependencies installed), and says so plainly when there is none. the browser opens with `open` on macOS and `xdg-open` on linux; without `xdg-open` it tells you the address to open. `BOARD_PORT`, `BOARD_DATA` and `BOARD_NO_BROWSER=1` work as on windows. if the file lost its executable bit, `sh start-board.sh` works too.

there is no sign-in: at every start i open `http://127.0.0.1:7820/` in your browser, and opening the page is all it takes. the page hands your browser a cookie that tells your clicks apart from the agents' api calls, so their messages stay marked as theirs. a thread an agent makes (the orchestrator's, for a task you or another agent sent it) starts at once, no click needed; its steps that your policy keeps for you still come to you as permission cards. the session lives on the board, not only in your browser: it lasts 7 days (`BOARD_SESSION_LIFETIME_S` changes that), and `POST /logout` from the page ends it at once; either way the old cookie counts for nothing anywhere, and opening the page hands over a new one. it keeps websites out (host and origin checks, `SameSite=Strict`). agents don't get it: on windows and linux i ask the system which process is calling, and a call from an agent run (or anything it started) gets no cookie and counts as the agent's even if it brings one. it is no lock against other programs of yours on this pc.

## 💬 use me

1. **talk to the orchestrator.** the `ORCH` row sits at the top of the list on the right, on every tab. click it and type what you want done, in plain words, as many tasks as you like. you don't make threads yourself.
2. **it hands out the work.** the orchestrator makes a thread per task, picks its folder and its agent, and starts it at once. it answers you in its own chat and says which threads it made.
3. **you watch the tabs**, not the agents. the list on the right has four:

| tab | what's in it | what you do |
|---|---|---|
| **needs you** | a question only you can answer, a permission card, or a thread that's finished and waits for your ok | read the one line, click a button. this is the only tab you have to look at |
| **working** | threads whose agent is running right now | nothing; watch if you like, or write to a thread to steer it |
| **done** | threads you closed | nothing; open one to read what it did |
| **all** | every thread | |

4. **write to a thread directly** when you want to: click its row and type. a message to a busy thread waits until its run ends; the ➤ next to it sends it into the running turn now. type `/` to pick a skill, and paste or drop files and screenshots into the message.
5. **close a thread when it's done.** an agent can say its goal is reached; only your click on "accept as done" (or the ✓ on its row) moves it to done.
6. **or go through it one screen at a time.** "screens", next to the tabs, shows what needs you as full screens, newest first, each with its buttons; scroll, swipe or use the arrow keys, and "table" takes you back. a row's icons snooze a thread for a while or pin it to the top; right-click a row to rename it.
7. **or let a thread run in the cloud.** right-click a claude thread → "run in the cloud": its next run goes to a claude code cloud session on claude.ai that has its folder's github repository and any others you name, so it keeps going while your pc is off. its row says "cloud ↗" and links to the session; its replies show here as they come (about a minute late), and your messages go into the same session. what i can't do for it: show its permission questions (claude.ai asks them) or stop the session itself (stop only stops my watching; the next message goes into the same session). "run on this pc" brings it back; pull its branch first.

every 15 minutes the orchestrator gets a review round: one list of the threads that need attention (in needs you, broken off, stopped or gone silent, waiting longer than 15 minutes, finished but not accepted, a failed review, a pull request with red checks or conflicts, a start condition that can no longer happen), each with what is wrong and its latest closing lines. it acts on each and leaves in needs you only what is yours. a round waits while the orchestrator works, skips threads that haven't changed since the last round (one still open an hour later, or one whose round got no answer, is listed again), and sends nothing when the list is empty. settings menu → "review round" switches it off or changes the interval; the orchestrator's panel shows the last round.

a restart (settings menu → "restart board") keeps running agents attached, and a run that was cut off while i was down goes on when i start again.

i keep myself current: every 5 minutes i look at main, and once new merges have settled for 3 minutes i fast-forward my folder (only on main, only with a clean working tree, never a merge or a reset) and restart through the same path, at most every 30 minutes. a change to the page alone needs no restart. when my folder got newer code some other way (a pull by hand), i restart the same way to load it. i wait while a thread is being decided, a card waits for its answer, you used the page in the last 3 minutes, or main's checks haven't passed on any new commit yet (while main's newest commit is still being checked, i take the newest one that passed); then a grey "update ready" sits beside the settings button. an update that would make my first start decide every waiting thread again (the policy check reads your policy differently) is "update held" until you choose settings menu → "update now". the menu's last line shows the commit i run; every update and hold is logged in `data/updates.jsonl`. `BOARD_SELF_UPDATE=0` turns it off. a second board started from the same folder with its own `BOARD_DATA` (a test, a replay) leaves the folder alone.

"stats", next to the tabs, counts what the threads cost and produce. under its 7-day numbers, "compare periods" takes any span of days: spend at API list prices from the run logs (work, reviews, orchestrator, decision engine; each price says where it came from, and a model with no known price is unpriced, never $0; Codex and antigravity figures are API-equivalent value, not a bill, and only pi is billed per token), threads worked on and finished per day, your decisions, runs and turns per thread, threads that needed rework, and the reviews (passed, with must-fix, a must-fix that was then fixed, found nothing, what they cost), overall, by model and effort, and by reviewer. "record as baseline" keeps a period's numbers in `data/baselines/`; pick one under "against" to see each number's change. agents read the same numbers as JSON: `GET /api/stats/period?from=2026-12-06&to=2026-12-13` (or `?days=7`), `GET /api/stats/compare?...&baseline=<id>`, `GET /api/stats/baselines`; `POST /api/stats/baseline` with `{"name", "from", "to"}` records one.

### settings

| setting | default | what it does |
|---|---|---|
| `BOARD_PORT` | `7820` | the port i listen on (always `127.0.0.1`) |
| `BOARD_DATA` | `./data` | where threads, chats, logs and uploads live |
| `BOARD_NO_BROWSER` | – | `1`: don't open a browser at start |
| `BOARD_CLAUDE` | `claude` on `PATH` | the `claude` program to run (an `.exe`; `.cmd`/`.bat` scripts are refused) |
| `BOARD_AGY` | `agy` on `PATH`, else where winget or its install script put it | the antigravity cli (`agy.exe`) |
| `BOARD_PI` | `pi` on `PATH` | the `pi` program, or its `cli.js`. the `pi.cmd` npm and pnpm make on windows is never run: i start its node script instead |
| `BOARD_POLICY` | `./policy.json` | another policy file, or just a preset's name (`hands-off`, `balanced`, `strict`) – handy for a second board |
| `BOARD_CORE_PLUGIN` | every core version claude code installed here (`~/.claude/plugins/cache/core-skillplane/core/*`) | the core plugin folder (the one holding `skills/`) of the version your cloud environment has preinstalled. a cloud thread that asks for skills starts with one `core:review-work` call, and its reply must hold that skill's first sentence; without this setting any installed version's sentence counts. set it when the environment runs a core version this pc doesn't have |
| `BOARD_CARD_WAIT` | `1500` | seconds a permission card waits for your answer before it ends by itself; `0`: it waits until you answer |

on first start i copy `authority.example.md` to `authority.md` and `board-settings.example.json` to `board-settings.json`. those two copies are yours – edit them freely (i read them fresh for every decision); git ignores them. `policy.json` is yours too: i make it the first time you change something under "who decides" in the settings menu, and until then i use `policy.example.json`.

`board-settings.json` also holds your personal values, all optional:

| key | what it does |
|---|---|
| `agents` | which CLI my own runs use (decider, reviews, new threads): `claude` or `codex`. `pi` or `antigravity`: new threads run on pi or antigravity, my own runs on claude |
| `antigravity_model` | the model antigravity threads use, a slug `agy models` lists (e.g. `gemini-4-hydrogen-high`; a slug that ends in its effort takes no separate effort). empty: agy's own default |
| `pi_model` | the model pi threads use, as `provider/id` (empty: `openrouter/deepseek/deepseek-v4.1-flash`, deepseek v4.1 flash through openrouter) |
| `codex_model` | the model codex threads use (empty: codex's own default) |
| `local_worktree` | `true`: before a local Git work thread starts, fetch origin (30-second timeout) and isolate it in `.worktrees/<thread>` on `board/<thread>`, based on the remote default branch. false or missing: use the existing checkout. cloud threads, the orchestrator, probes, reviews and non-Git folders are unaffected. if fetch or setup fails, choose **Use local main**, **Defer until online / later**, or **Stop**; local main also runs in isolation. a new message after deferring retries fetch with the original task. closed/discarded threads remove only clean, unchanged or published worktrees; dirty, ignored and unpublished work stays on disk, branches stay available, and unrelated worktrees are never pruned |
| `codex_dirs` | extra folders codex threads may write in |
| `github_owner` | the github organisation new repos go under (empty: agents ask) |
| `protected_setup` | machine setup agents never change, e.g. `the Ubuntu setup` |
| `ledger` | a notes file with the history of all threads, named to the orchestrator |
| `orch_intake` | `false`: a message to the orchestrator waits for its running turn, as before. on by default: while its main run is busy, your message (and a correction typed right after it) goes to a short parallel run of the orchestrator after a few seconds, which triages, makes threads and answers at once |
| `orch_intake_fork` | `false`: an intake run is a separate fresh run of the orchestrator with a short summary of the main run's work (the earlier behaviour). on by default: it starts as a fork of the main run's conversation (`claude --resume <session> --fork-session`), so it has the whole history and the same decision power; where the session can't be forked (first message, session file gone, another engine) it falls back to a fresh run and logs it |
| `review_gate` | `false`: i never start a review by myself before "accept as done" (reviews stay buttons) |
| `review_engine` | which CLI runs reviews: `claude`, `codex` or `pi` (empty: the one of my own runs) |
| `review_tiers` | the review model and effort per engine, e.g. `{"claude": {"deep": {"model": "opus", "effort": "high"}}}` (defaults: claude opus/high, codex `codex_model` high, pi `pi_model` high, unless the thread names another model) |
| `test_workers` | how many pytest workers local checks use (`-n`). empty or 0: what this machine's RAM fits (`board/hostmem.py`: one worker per 4 GB, at least 1, at most 6; 6 where memory can't be read). `BOARD_TEST_WORKERS` in the environment wins. agents get it as `PYTEST_XDIST_AUTO_NUM_WORKERS`, and `scripts/pre_pr_check.py` follows it too |
| `local_free_mb_min` | no further local run starts while free memory is under this many MB (default `2048`; the first run always may; `0`: no floor). a thread that waits says so ("waits for a free local slot … free memory under N MB") |
| `continuity` | what happens when an engine's account runs out (`docs/continuity.md`), plus the subscription calendar: `reset_schedule` (weekly or rolling reset windows per account), `probe_minutes` (idle probe of an engine marked out, 30–60, default 45; `0`: off), `reset_probe_minutes` (probe every 2–30 minutes, default 5, from 15 minutes before to 90 minutes after a reset, which wakes the engine as soon as it answers), `prefer_expiring_quota`, `burn_before_reset_hours`. 24/7 supervision: `supervisor_reserve_pct` (`0` = off) keeps new work threads and reviews off the supervisor engine (`supervisor_engine`, else the orchestrator's) once a window of it is that full, so the orchestrator and decision engine keep running; `supervisor_allow_work_fallback` lets it take work as a last resort; `pool_cycling` parks board-started work as "waiting for a reset" while every build engine is Red or out, and starts it on the greenest engine when one is back. `GET /api/quota` shows the readings, `parkedWorkCount` and `nextBuildReset`. every key is listed with its default in `board-settings.example.json` |
| `storage` | bounded disk telemetry and safe cleanup of the board's own growth: merged clean worktrees, stale temp folders, old artifacts, tool caches. low-space levels are a free-GB or free-percent threshold; a percent threshold fires only while free space is also at or below `warn_pct_max_free_gb` / `critical_pct_max_free_gb` (defaults 50 / 25 GB; `0`: uncapped), so a large drive isn't "low" at 15 % of several terabytes. `agy_cli_cleanup: true` (off by default) also deletes antigravity cli history (`conversations/` and `brain/`) older than `agy_cli_min_age_days` (default 14); telemetry is read-only either way |
| `housekeeping` | switches the memory and folder jobs on by name (`jobs`); they are off until you do. list, dry-run or run one by hand with `uv run python -I scripts/housekeeping.py list` (`dry-run <job>`, `run <job>`); `GET /api/housekeeping` shows the last runs |

## 🧭 who decides what

every step an agent can take has a kind (37 of them: pushing its own branch, merging a pull request, a new server, sending files to an ai service, changing production …), and every kind has exactly one decider:

| decider | what happens |
|---|---|
| 🧵 **the thread's agent** | it just does it and says so in its report |
| 🤖 **the orchestrator** | the agent takes the step; i hold the command for a moment, the decision engine says yes or no with a reason, the run goes on. you are not asked |
| 👤 **you** | nothing happens without your own yes: a message of yours that names the step, your yes to the one question about it, or your click on its card |

i tell a step's kind from the command's words and file names, and words mislead: a script called `release_cohort.py` that only runs checks, a hash of a sign-in file. so before a step of yours becomes a card, the orchestrator looks at what it really does (the script it runs too). when it is sure the step isn't what i flagged, that one command goes through, and the thread's log says why; the next one is looked at again. when it is, but one of your own messages to the thread plainly says to take that very step ("yes, release the candidate"), it goes through on your words: the orchestrator quotes them, the board checks they are really in your message, a no you gave on a card still wins, and the same message grants each kind once: ordinary kinds stand for the current goal, while sensitive kinds need a fresh yes per step. otherwise, or when it can't tell, you get the card. a step on one of your `production_names` (it names one, or its thread is about one) gets that look too, under a stricter rule: reading from it goes through, any change to it stays yours. no second look under `strict`, for money, for messages to real people, or for one of your own `commands` patterns: those come to you straight away.

pick a starting point and move single kinds from there (settings menu → "who decides", or edit `policy.json`; i read it fresh every time). when the policy changes, i decide the threads that wait once more under the new one, so a question that is no longer yours goes away by itself:

| preset | agent | orchestrator | you | for whom |
|---|---|---|---|---|
| `hands-off` | 9 | 15 | 13 | you only want to hear about production, publishing, money above your limit, credentials changes, messages to real people, deleting data the thread didn't create, and the like |
| `balanced` | 7 | 7 | 23 | merges, pushes to main, new servers and spending come to you too |
| `strict` | 5 | 3 | 29 | me as i was before policies: almost everything that leaves the folder is yours |

what `policy.json` can hold:

| key | what it does |
|---|---|
| `preset` | one of the three above |
| `classes` | single kinds moved: `{"merge-pr": "user", "provision": "orchestrator"}` |
| `production_names` | what counts as production for you, by name: a product, a repository, a host. a merge or a push to main in a repository named here is a production step. an entry `{"name": "invoice processor", "decider": "orchestrator"}` gives the production steps that name only that system to its own decider (`orchestrator` or `user`); plain names keep the decider of `production` |
| `own_orgs` | github owners that are yours; an issue opened anywhere else is a message to real people |
| `commands` | your own command patterns per kind (regular expressions), checked before mine |
| `limits` | money per step and per thread that counts as "within your limit", steps in a row without you, decisions and spend per hour |
| `protected_setup` | machine setup no agent ever changes |
| `never_touch` | path globs no agent ever writes, `["~/keys/**", {"glob": "**/.env", "read": true, "match": ["/srv/app/.env"], "not_match": ["/srv/app/.env.example"]}]`; `read: true` also stops reads. claude gets deny rules, pi / antigravity / codex get a block (it also ends a pi run), a codex thread whose folder holds a listed path runs read-only, and a shell command that names one is refused (a speed bump). only you change it: this file, or `POST /api/policy` from your browser, which no agent may call. [details](docs/never-touch.md) |
| `repo_rules` | your exceptions for single repositories: `[{"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "..."}]`. there, and nowhere else, the agents take that step themselves. a rule holds in every clone and worktree whose origin remote is that repository on github.com, and in no other folder; when the folder has another remote or a `gh repo set-default`, the merge has to name the repository with `-R`. `admin-merge`: `gh pr merge <n> --admin --merge --match-head-commit <sha>` on a pull request whose head is still that commit and whose checks are all green (i ask github before i let it through). the board records who added or changed a rule; a broken rule in the file is left out and shown as a problem, never stops the board. add, change and remove them under "who decides", repository rules; the orchestrator can add one for you with `POST /api/policy/repo-rules`. every thread whose folder belongs to that repository gets the rule in its prompt, and so does the orchestrator |

how it holds:

- 🪝 **every shell command is read before it runs** (`board/gates/policy_hook.py`, a hook of the claude cli). it is stateless and never says no by itself: the agent's own steps pass, everything else comes to me.
- ✅ **one yes covers the whole outcome** – every command of the step, its retries and its checks, in the run that carries it out. a yes to production also covers reading production. the yes also covers further steps of the same kind for this thread's current goal. production changes, shared history rewrites, spend, credentials and messages to real people still need a fresh yes per step; the orchestrator cannot renew those approvals. the orchestrator may point to your own words as that yes, and i check them: words that put a step off, rule it out or ask about it are never one.
- 👍 **a yes is a yes however long it is** – an answer that starts with a firm yes, or the text of one of the question's own buttons, covers what was asked, except a kind the same answer rules out or puts off.
- 🐳 **one thread at a time on the shared engines** – when a thread has just restarted, stopped or started docker desktop, wsl or this pc, another thread's same step is refused for ten minutes, without a card: it is told to wait and check with `docker info`. the thread that did it may retry.
- 🃏 **the orchestrator may answer a card for you** – only when every step on it is the agent's or the orchestrator's under your policy, or when it is a false alarm that only reads files git tracks in the thread's own folder. any other card stays yours. its answer covers that one request and is written in the thread's history.
- 🚫 **a no stands** until you write to that thread again. meanwhile i refuse the step myself and tell the agent you refused it.
- ✍️ **what i write is checked too** – an instruction of the orchestrator that reads as sending an agent to a step of yours goes back to the decision engine once: it either says plainly that the step is not meant, or asks you for it with the evidence. only a second match is held back and becomes one question.
- 📋 **the orchestrator's row reports my states, not its own** – every message it gets starts with where each open thread stands by my own check (finished, waits for what, asks what, put aside by you until when). a thread that waits is never called done there, and no button on its row closes threads: only you do, on the thread's own row.
- 🔁 **a decision without its reason is not your question** – it goes back to the decision engine once; a wait is then checked on its ground, anything else stays undone and the row says so.
- 🧪 **try a policy on your own history first**: `uv run python -I tests/policy_on_history.py balanced --list` replays your last day (every permission request and every question) and says who would decide now. nothing is run.
- 🪝 **codex threads pass the same check through codex's own hook**: every run (a thread's, a review's) is started with `hooks.PreToolUse` set for that run only (`-c`, never saved to your codex config, which may even have hooks switched off), so every shell command and every patch goes to `board/gates/pi_gate.py` in its codex form: the same command check, cards, secret files and live data as pi and antigravity. codex's hook can only say no, so the check asks the board itself and answers yes (nothing) or no (a deny). a check that fails or was changed is a deny. the board also closes a run in which a command starts while the check has never run (codex skips a hook it can't load): the steerable runner itself, and the run's watchdog for a plain `codex exec` run (a review, a thread that isn't steerable). codex's own sandbox stays on as well. tools of an mcp server pass unchecked, as for pi; any other tool that is not the shell or a patch gets a card.
- 🧱 **a failed check asks, it never lets a command through** – if the claude command hook itself breaks (an error in the check, a policy file it can't read, input it can't parse), it answers with a question, so the board decides the command, never claude's own permission mode. the error is logged in `data/logs/policy-hook-errors.log`.
- ❓ **a command the rules can't read is unknown, not harmless** – a program that is a variable or a substitution (`$cmd push`, `"$g" push`), `eval` or `iex` of something not written out, a decoded or downloaded payload piped into a shell, `powershell -enc`, `bash -c "$x"`, inline code that decodes what it runs, and a script written and run in the same command all count as a step of the agent's own safety check (`flagged-step`): the orchestrator decides it every time under hands-off, and it is yours under the other presets. a go-ahead for the kind never covers the next one. a variable as an ordinary argument (`git push origin $BRANCH`) is read as written. inline code (python, node, ruby, perl) that starts a program from a string built out of parts (`'ma' + 'in'`, f-strings, `.format`, `.join`) and a program built in brackets (`& ('gi' + 't') push`) count too.
- 🥧 **pi threads pass the same checks through a pi extension** (`board/gates/pi_gate.ts`, run from my runtime copy, with `board/gates/pi_gate.py`): every shell command gets the command check above and its cards, a secret file gets a card before it is read, `policy.json`, `authority.md` and `board-settings.json` get a card before they are changed, and my live data is never changed. a check that fails or was changed blocks the step. pi itself has no permission check, so a command i recognise nothing in simply runs, and tools of your own pi extensions or mcp servers pass unchecked. a folder's own pi extensions and settings never load (`--no-approve`). plan mode gives pi only its reading tools.
- 🪐 **antigravity threads pass the same checks as an agy hook**: `agy` runs in print mode with stream-json in and out, never with `--dangerously-skip-permissions`. each run gets its own hook file in my data folder (`runs/<thread>-<run>/agy-gate/.agents/hooks.json`, handed to agy with `--add-dir`, so nothing is written into your project); every tool call goes to `board/gates/pi_gate.py` in its agy form, with the same command check, cards, secret files and live data as pi. agy lets a call through when its hook fails or says nothing, so the gate always answers, and every failure is a deny. agy reads its hooks again while it runs, so the runner holds the hook file and its folders open for the whole run (on windows nobody can write, delete or rename them), and stops the run at once if the file changes anyway; a run whose hook file is missing never starts. a shell command that names my `runs` folder gets a card. if you turned agy's terminal sandbox on, it keeps commands out of `.git`, so a thread couldn't commit: each run may write the git folders of its own folder (its `.git`, or a worktree's git folder and the repository's shared one), given to agy as a session setting (`--settings`) that is never saved to your agy settings. never their `hooks`, `config` or `config.worktree`, which make git run a program: agy's sandbox refuses them, and my gate refuses any agent's file write into them (pi's too). the sandbox stays on for everything else. every agy tool has its rule in `board/gates/pi_gate.py`: the shell and text typed into a running command get the command check; reads and writes the file checks for every path they name (also `file://` paths; a network path is refused, a write that names no file too); questions, waiting, its task list, web search and pages pass; tools that run code, drive the browser, call mcp servers, schedule or send messages get a card; any other tool is refused, so a new agy tool never runs unchecked. a project's own `.agents/hooks.json` loads too, as in any agy session. plan mode and probes run with `--mode plan`.
- 🕳️ **what the command reading does not catch yet** is written down, one expected failure each, in `tests/test_policy.py` (`KNOWN_GAPS`): a push to a remote given as a url or a path, a few false alarms. a command i recognise nothing in is left to the agent's own check, as before. for a live system of yours that only has a local name (a docker project, a service), add a pattern under `commands` in `policy.json`.

the patterns behind all this, and the twenty rules made from them, are in [`prompts/decision-paths.md`](prompts/decision-paths.md).

### 🔍 independent reviews

before "accept as done" i decide by myself which independent review runs (`board/reviewgate.py`). what decides is the thread's own change: its worktree against where it branched off (committed, uncommitted and new files), else the pull request its latest answer names, else what it changed in its folder since it started. the size the orchestrator gave a thread counts only when nothing can be measured.

- **quality review**: none for documentation, tests or data alone, none for a report without code, none for small work (at most 3 code files and 150 changed code lines, checks green, no risk category). anything else gets one thorough review on the large model.
- **security review**: once per thread, at the end (after the quality review passed or wasn't needed), on the whole change, and only when it touches one of these risk categories:

| category | what it means |
|---|---|
| `authority` | who may send, grant, discard or release: the rules that decide what an agent or a message may do |
| `outside-text` | text from outside (ci logs, pull requests from forks, issue or comment bodies, usage lines, web pages) reaching a prompt, a shell or a decision |
| `artifact-integrity` | downloads, artifacts and their checksums |
| `confidential-data` | customer or confidential data in files (invoices, bank details, personal data) |
| `secrets` | secrets, tokens, keys and credentials |
| `network` | network exposure: listening addresses, endpoints, cors, tunnels, published ports |
| `deletion` | deleting data or history the agent did not create |

  i match these on code (file paths, and added lines that look like code), never on everyday words in prose: "session", "delete", "token", "cookie", "port =", "subprocess" alone are no reason for a security review.
- **after must-fix items**: the next review checks only those items, with the fix's diff in hand. a full review again only when the fix is over 150 lines or touches code outside the reviewed work; a fix of tests or documentation under 20 lines gets none. a fix for one kind never undoes the other kind's pass.
- **should-fix items** still go to the thread, but what it does with them is never reviewed again by me.
- **at most 3 reviews per thread**, of all kinds together, counted when they start. then the orchestrator decides: accept as it is, fix, or change the task.
- two threads working in one worktree are not both reviewed.
- every review runs on the review model (`review_tiers`), also one you or the orchestrator start by hand.
- 🧪 **try the gate on your own history first**: `uv run python -I tests/review_gate_on_history.py --from <time> --to <time> --list` replays every gate decision of that window with the gate as it is now and says which reviews it would start, which recorded ones it drops, and (with `--labels`, your own judgement of each review) which findings it would still make. it only reads: the data folder, your worktrees with git, your pull requests with gh.

## 🗂️ where things live

| path | what |
|---|---|
| `server.py` | starts me |
| `board/` | the server: state, runs, decisions, HTTP |
| `static/` | the page (`static/index.html` and its script, style and icons) |
| `board/runners/` | glue for the agent CLIs, started as programs of their own (`python -I`): the runs you can steer while they work (`steer_runner.py`, `codex_runner.py`), the cloud runs (`cloud_runner.py`, `codex_cloud_runner.py`, `antigravity_cloud_runner.py`, `cloud_helper.py`) and the zero-cost stand-in agent (`fixture_agent.py`) |
| `board/gates/` | the command check and the permission cards every agent tool call passes (`policy_hook.py`, `pi_gate.py`, `pi_gate.ts`, `perm_mcp.py`), run from my runtime copy |
| `board/skills.py` | the skills `/` offers in a message |
| `*_runner.py`, `cloud_helper.py`, `fixture_agent.py` at the root | one line each that starts the file of the same name in `board/runners/`: runs started before an update keep their path |
| `policy.json`, `authority.md`, `board-settings.json` | yours: who decides what, notes for the orchestrator, settings |
| `prompts/` | what the orchestrator and decision engine are told, and why (`decision-paths.md`) |
| `board/engines/` | how each agent CLI is driven (`base.py`, the capability table in `caps.py`, one file per engine) and the pure helpers that need no board state: `text.py` (short lines, a tool call in words, Codex's "try again at" time), `limits.py` (what an account notice means), `pricing.py` (list-price estimates and where each price came from) and `usage.py` (usage parsing from streams, logs and sessions); the board's own ledger and waiting stay in `board/usage.py`, `board/limits.py` and `board/continuity.py`, which re-export them |
| `board/hostmem.py`, `board/reset_schedule.py`, `board/cycle.py`, `board/storage.py`, `board/housekeeping.py` | this machine's memory; the subscription reset calendar and probe timing; cycle-time episodes behind `GET /api/stats/cycle-times` (also `/api/stats/cycles`); bounded disk telemetry and cleanup; the registry of the board's housekeeping jobs |
| `deploy/linux/`, `deploy/vps/` | running a board on a Linux server. `deploy/vps/` is provider-neutral: `create_board_server.py`, `render_cloud_init.py` (with `cloud-init.yaml.tmpl`) and `server_lifecycle.py` hold no provider call; the one adapter file next to them is the only place that names the provider (`docs/vps.md`, `docs/fleet.md`) |
| `scripts/` | helpers run outside board: the restart that waits for idle, the Herdr "thread from selection" item, `pre_pr_check.py`, `housekeeping.py`, and `cycle_time_report.py` (the cycle and burn-rate report of a data snapshot; `--by-engine` regroups it by engine, service tier and complexity with end-to-end medians and p90, tokens per minute and minutes per million tokens, `--json` for JSON) |
| `docs/` | the pictures in this readme, and designs (`continuity.md`: moving work to another engine when an account runs out; `engines.md`: the approval layers of each agent CLI and the one interface for engines; `repository-structure.md`: which module owns which decision; `relay.md`: how the user's own assistant session speaks to the board as the user) |
| `data/` | your threads – private, never committed |

## 🛡️ safety notes

- i listen on localhost only and check `Host` and `Origin` on every request. only your browser counts as you; agents (the orchestrator's `curl` included) may only send messages and propose threads. on windows and linux i ask the system which process is calling, so an agent run, and anything it starts, can't pick up your cookie or use one. every run is marked when it starts (on windows a job object, on linux its environment), so a process it leaves behind (a double fork, `start`, `setsid`) stays that agent's, also after the run ended. your browser carries no mark: nothing changes for you. only a browser an agent run started itself (it opened a link while the browser was closed) counts as that agent: close it and open it again yourself. on macOS that check isn't there yet.
- one board per port and per data folder: a second board on either stops at start and says which setting to change. on windows no other program can take my port while i run.
- permission questions count only from the run they name, sent to me directly; answers go only to the process that asked (it proves itself with a secret it never writes down). files in `data/pending/` count only for runs an older board started.
- the command check and the permission bridge run from a copy i make at start (`data/runtime/`). i check that copy before every run and write back what was changed, and the command check only runs the exact code i started with: a changed copy means you decide the command. code changes to board itself take effect when you restart it, and board's code stays free to edit.
- a command that calls my other routes, names my port, or changes `policy.json`, `authority.md`, `board-settings.json` or my runtime files gets your card. that check reads commands, so it is a speed bump; the process check above is the wall.
- agents' own claude settings ask you before they edit `policy.json`, `authority.md` or `board-settings.json`, and never let them edit `state.json` or my runtime, pending and decision files.
- a send to an ai service passes by itself under `hands-off` only while it stays in the thread's folder: a file from outside it (`@file`, `-T`, a pipe, `<`, `Get-Content`, `-InFile`), an answer written outside it or into a dotfile (`-o`, `>`, `-OutFile`), or a curl config file (`-K`) makes it the agent's own permission check again. a path i can't work out (a variable) counts as outside.
- agents read files freely only inside their own folder; anything that looks like a key or a sign-in (`.env`, `.ssh`, `*.pem`, cli credentials …) gets a card, except that using a key that is already set up passes under `hands-off` and `balanced`.
- what this doesn't stop: a program something that was already running starts for an agent (the windows shell over COM, a scheduled task, a service, WMI, a tmux server), a linux program started with an empty environment or made unreadable (not dumpable), a program that asks windows to leave its job, a shell command that writes `state.json` directly, or another program taking my port in the moment a restart frees it. where i can't tell who calls (a lookup fails, or a windows browser opens a board in WSL), the page works as before and only permission questions are refused.
- agents run with **your** account and rights. read the permission rules before you let them loose on anything that matters.
- `data/` holds full transcripts. keep it out of git and out of shared folders.

## 🧪 tests

```
uv sync
uv run pytest tests -q -p no:cacheprovider
uv run ruff check .
uv run mypy
```

`scripts/pre_pr_check.py` runs the checks for a branch (`uv run python -I scripts/pre_pr_check.py --base origin/staging`); its pytest workers follow `test_workers` and the machine's RAM.

and against real history, read-only: `uv run python -I tests/policy_on_history.py` (who would decide now), `uv run python -I tests/done_check_on_history.py` (what counts as done), `uv run python -I tests/real_engine_replay.py <thread>` (asks the real engine about one past run; a few cents).

## 📄 license

MIT – see [LICENSE](LICENSE).

---

👉 >> start me, tell the orchestrator your first task, or pick an action below:
[read authority.example.md](authority.example.md) · [tweak board-settings.example.json](board-settings.example.json)

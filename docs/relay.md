# Supervisor credentials and message senders

Give each desktop assistant or CLI its own relay driver key. Send signed requests
with `scripts/relay.py --via codex` or the corresponding driver name.
A valid signature takes precedence over a copied page cookie.

## How callers are named today

`web.H._agent()` asks the operating system which process holds the client's end of the connection (`board/peers.py`)
and answers one of:

| answer | who | what the board does |
| --- | --- | --- |
| a thread id | an agent run the board started (job object on Windows, a mark in the environment on Linux, or a parent walk to a running run) | an agent: no user-only route, its messages are marked `from_agent` |
| `ORCH` | the orchestrator's main run, or its intake run | the orchestrator's authority (`_may_orchestrate`, `from_orch`, its go-ahead for what it may give) |
| `?` | an agent whose thread the board can't read | an agent |
| `""` | a process no agent run started: the user's own assistant session, a script, a stray process | a sender the board can't name: refused on the routes of the user or the orchestrator, and its messages are labelled "From a sender the board can't name … no go-ahead" |
| `None` | the system can't look it up | the same as `""` |

The page's session cookie marks the user's clicks. Everything the guard refuses is logged as `agent-refused`.

The user's assistant session is `""`: it is not a board run, and it holds no cookie. So the guard that keeps a thread's
agent from becoming the user or the orchestrator also made the user's own relayed words a stranger's.

## The mechanism: a signed relay

* The board keeps a relay key in `<data>/runtime/relay-key` (made at start, kept across restarts). Each driver (who
  relays: `--via`, e.g. `claude-desktop`) has a key of its own, derived from it.
* `scripts/relay.py` signs a request with the driver's key (HMAC-SHA256 over who relays, the time, a nonce, the method, the path and
  the hash of the body) and sends it in `X-Board-Relay`.
* The board accepts the request as the user's relay only when
  1. the signature is right, less than two minutes old and not used before, **and**
  2. the caller is not an agent run the board started (a thread's agent, the orchestrator's run, an agent it can't
     read) and the lookup worked.

So the key alone is not enough: an agent that read the key file is still named as an agent and refused (and logged). An
agent command that writes to the data folder's `runtime` part is carded by the command hook; a plain read of the key is not,
so the key is not hidden from agents: being named as an agent is the defence.

```
python scripts/relay.py send <thread> "fix the findings, then report"
python scripts/relay.py send <thread> "stop" --stop-order --why "the user asked"
python scripts/relay.py --via codex reopen <thread>
python scripts/relay.py post /api/threads/new '{"title": "...", "first_message": "...", "cwd": "C:/work/x", "engine": "claude", "size": "small", "cloud": true}'
```

A brief is a typed object (board/brief.py): `title`, `first_message`, `engine`, `size` (tiny, small, medium, large,
hierarchical) and `cloud` (true/false) are required; optional are `model`, `effort` (low, medium, high, xhigh, max),
`ultracode` (true/false), `speed` (normal, fast), `goal`, `cwd`, `repo`, `research`, `repos`, `start_when` and the board's other
dispatch fields (`local_why`, `cloud_model`, `cloud_env`, `skills`, `pi_model`, `topic`, `follow_up_of`, `otherwise`,
`where`). A missing, unknown or wrong-typed field is refused with 400 and an error naming it.

A thread names a local folder (`cwd`), or a GitHub repository (`repo`: `owner/name` or its github.com address), or
nothing; `cwd` and `repo` together are refused (more repositories for a cloud thread go in `repos`).

* `cwd`: the existing folder the thread works in; one that does not exist is refused.
* `repo` with `"cloud": true`: the cloud session starts with that repository and nothing is cloned on this PC; the
  thread's own folder is an empty scratch folder.
* `repo` with `"cloud": false`: the board clones the repository into `data/clones/<token>/<name>` (git, with the
  signed-in GitHub CLI as the credential for a private one) and the thread works there. A clone that fails refuses the
  brief and leaves nothing behind.
* neither: the thread gets its own empty folder `data/scratch/<thread>`, made when it is dispatched. A cloud thread with
  neither needs `repos`: a cloud session without a repository cannot start.

The folder the board made is recorded on the thread (`scratch`: `path`, `kind` scratch or clone). When the thread is
closed (accepted as done, closed by relay, or discarded) the cleanup removes it: a scratch folder always, a clone only
when it holds no changed files and every commit is on a remote branch. The hourly cleanup also removes the folder of
a thread that was closed earlier. Reopening the thread makes the empty folder again. The page's own new-thread form and
a supervisor that name neither still get the board's default folder.

A Claude thread's model follows its size (`models.<size>`: tiny, small and medium Sonnet, large and hierarchical Opus)
and its effort the model (`effort.<opus|sonnet|haiku>`: Opus medium, Sonnet high, Haiku high). Haiku is never chosen
by size: name `"model": "haiku"` for really small work with nothing to get wrong (a status text, a label, a one-line
doc fix). Codex: tiny, small and medium on `codex_model_small` at high, large and hierarchical on `codex_model_large` at
`codex_effort_large` (medium). Pi and Antigravity: their settings model at high. A brief's `effort`, `ultracode` and
`speed` override these for that thread, per engine:

| field | Claude | Codex | Pi | Antigravity |
|---|---|---|---|---|
| `effort` | `--effort` / `session_context.effort` | `model_reasoning_effort`, max and ultra as they are; Codex Cloud: left out | `--thinking` (Pi clamps it) | `--effort` / ACP `thought_level` |
| `ultracode` | `--settings` ultracode with the Workflow tool, xhigh in a cloud session; refused on a model without xhigh | effort `ultra` where the model offers it, else refused; cloud: left out | left out | left out |
| `speed: fast` | fast mode on Opus 5.5 and Fable 5.2, normal on any other model; cloud: left out | `service_tier` ultrafast where the model advertises it, else priority; cloud: left out | left out | left out |
| `speed: normal` | no fast mode | no `service_tier` sent | – | – |
| `cloud: true` | cloud session | Codex Cloud | refused | its cloud |

What an engine leaves out or runs weaker is written to the decision log and to each of the thread's runs' ledger rows
(`notes`). Speed defaults to normal. Optional `board-settings.json` values `default_speed` (local Codex and
Claude) and `codex_speed` (local Codex only, overriding `default_speed`) accept `normal` or `fast`, ignoring case
and surrounding spaces. Empty or invalid `codex_speed` falls back to `default_speed`; empty or invalid
`default_speed` falls back to normal. Settings are read fresh for each decision. A valid per-brief `speed` always
wins, including `normal` to opt out of a fast default. New threads get no `tier`; older Codex threads retain their
saved tier behavior before settings are considered (`fast`/`ultrafast` means fast; other saved tiers mean normal).
Claude fast mode still requires a supported model. Cloud runs ignore both speed settings; Codex Cloud emits no
local `-c`/`--config` or `-p`/`--profile` flags (the native cloud client rejects them).
A cloud session gets the `ultracode`
key only with the setting `cloud_ultracode`: true. The thread's row shows the model and effort of its latest run.

(`--via` names the assistant in the log and on the page; `--port` / `BOARD_PORT` and `--data` / `BOARD_DATA` find a
second board.)

### What a relayed call is

* A signed message carries `principal: supervisor:<via>` and `relay: <via>`.
  Chat and Screens show “Supervisor (<via>)”. The signature allows delegated
  program routes. It cannot grant consent through message text or reset a brake.
* Only typed sends (`via: typed`) from an authenticated mobile client or a
  same-origin browser session with a verified browser socket owner count as
  `user`. Buttons carry `board`. Unknown processes cannot claim a sender in JSON.
  This boundary cannot distinguish human input from automation controlling
  an authenticated browser or mobile client.
* Startup backfills historical SQLite rows, including finished messages.
  Unmarked history is `unknown`. Old Board note prefixes recover thread names
  for display only. New text never determines identity.
* Logged: a `relayed` entry in the decision log for every relayed call (thread, route, who relays); refusals are
  `agent-refused` (an agent run presented the signature) or `relay-refused` (a bad, old, altered or used signature).

### Page controls a relay may use in its own name

A verified relay may also use a short allow-list of page controls (`web.RELAY_ACTIONS`), always recorded under its
own principal (`supervisor:<via>`), never as the user:

| control | route | recorded as |
| --- | --- | --- |
| close a thread | `/api/status` with `status: "done"` | `status-done` records the supervisor as the closing actor |
| reopen one closed card | `/api/status` with `status: "need"` | `status-reopen` records the supervisor and driver name |
| continue a thread | `/api/continue` | a `continue` message with `principal: supervisor:<via>`, `relay: <via>`; a `continue` decision with `by` |
| switch its engine | `/api/threads/engine` (already a program route) | `engine` decision with `source` and `by: supervisor:<via>` |
| stop a run | `/api/stop` | the stop hold carries `by: supervisor:<via>`; a Claude cloud thread's session gets the stop at once, recorded as a `cloud-stop` decision with `sent` |
| stop by order | `/api/send` with `stop_order: true` | the same stop as `/api/stop` (hold with stop, run ended, a Claude cloud session told); the order's words are only logged, no turn is queued |
| thread control | `/api/control` | start, stop, hold, release, re-dispatch and report for a group of threads ([thread-control.md](thread-control.md)); each thread's decision is `control-<op>` with `source: supervisor:<via>`; queued turns carry `principal: supervisor:<via>` |
| stop a group | `/api/threads/hold` with `batch` or `repo` and `stop: true` | every thread of the batch or repository that is not done is held and its run ended once; answers `threads` and `stopped` |
| retire a stuck cloud request | `/api/threads/cloud-request/abandon` | `cloud-request-abandoned` decision, the run receipt and the stop hold all carry `by: supervisor:<via>` |

A relayed close is not the user's acceptance: it refuses (409) a running thread, one with a user message on its way,
and one that waits to start (closing would discard it); it does not tell the orchestrator that the user answered. A
relayed continue does not lift a hold the user set. Bulk accept (`/api/accept-done`) stays with the page.

Reopening starts a new episode on the same card. It preserves holds and history and sends no message.
Use a separate send or continue request to start new work. Closed cards with only queued messages stay
in Done. The server rejects a reopen on an open or running card, the orchestrator or a scheduled start
with HTTP 409. It ignores `by: "you"` from a relay. Unsigned callers, invalid or reused signatures and
Board agent processes cannot use these supervisor controls.

### Approving a held step in its own name

When the board held a step back and asked about it (the thread's `askedClasses`: a held instruction, or a permission card
nobody answered in time), the orchestrator's run (`ORCH`) or a verified relay may answer it with a yes through
`/api/send`, as the user would. The yes approves the step's kinds in the approver's own name (`grants.approve_held`):

* recorded as theirs, never the user's: `goAheads.approved[<class>] = {by, at, step}` on the thread, `heldApproved: {by,
  classes}` on the message (visible supervisor messages show the approver, internal ORCH prompts stay hidden), and a `held-approved` entry in
  the decision log with `by` (`ORCH` or `supervisor:<via>`), `class`, `classes` and `step`;
* the board's command check then lets the step's commands through as it would on the user's yes; a no from the user
  takes it back;
* bound to the step that was asked (`askedStep`): a yes whose button quotes another step approves nothing; a held
  command (an unanswered card) is approved as that exact command only (`commands`), never as every step of its kind;
  and an approval ends with the run that used it;
* each unanswered card is held on its own (`heldAsk.cards`: its command, the rule that matched, its kinds): later cards
  and messages in between never drop or overwrite it; it goes only when the user says no to it or a go-ahead for its
  command stands;
* never for a kind that stays the user's alone (`grants.USER_ALONE`): production, pushing or merging to the main branch,
  rewriting shared history, skipping checks, credentials and secrets, money, deleting data, this PC's setup, and what only the user
  has or decides. Such a yes is refused (403, `userOnly`), logged as `held-approval-refused`, and the question stays
  asked.

### What stays the page's

Only the user's click does these, relayed or not: merges and their go-aheads, permission cards and grants, policy and
settings, thread settings (`Board settings: …`), standing approvals, the start
and discard texts of a held or waiting thread sent as messages (the routes `/api/threads/start-when` and
`/api/threads/review-limit` are the user's or the orchestrator's, where delegated actions are logged under the supervisor), "accept as done" in words (a relayed "accept as done" is a message to the agent, not the
click on the row), permission cards, and every route that is not open to programs. The orchestrator-only routes
(`/api/cards/answer`, `/api/threads/discard`) stay the orchestrator's.

## The orchestrator's path

The orchestrator relaying the user's words is its own run's call: the thread gets its message as sent ("Orchestrator,
relaying the user: …"), flagged `from_orch`, with the orchestrator's go-ahead for what it may give (`grants.orchestrator_sent`)
and never the user's. Agents are told to accept it as the orchestrator's. The orchestrator cannot present the user's
relay signature: its run is named, so the signature is refused.

## What it does not protect against

Agents run under the same Windows account as the user's assistant session, so a file is no secret from a process that
may read it. A program an agent starts **outside** the board's job objects (a scheduled task, a service, WMI, a
`CreateProcess` that names another parent) is not named as an agent, can read the key, and so could relay as a supervisor.
That is the same limit the agent marks already have (`board/peers.py`, "Known limits"). The key makes it deliberate work
instead of a stray text or a mistake; it is not a wall against an agent set on getting round the board.

The job objects of agent runs allow breakaway (`JOB_OBJECT_LIMIT_BREAKAWAY_OK`, `board/peers.py`), because tools that
need it (browsers, some build tools) stop working without it. A process an agent breaks away from its job is still named
as that agent while its parent lives (the board also walks the parents of the running run), but once the parent has
ended it is a process no run started, and with the key it could relay as a supervisor. Closing that means taking breakaway
away from agent jobs, which breaks those tools, so it is a separate choice for the user and not made here; the relay
makes no claim against it. A named pipe or DPAPI scope does not change this on one account, because the breakaway
process is the user's account too.

Options weighed and left:

* **Process ancestry of the desktop app** alone: a parent can be named in `CreateProcess`, so the ancestry is as
  forgeable as the key file, and the desktop app's own tree varies between versions.
* **Windows Credential Manager / DPAPI**: scoped to the Windows account, so every process of the user reads it; no gain
  over a file.
* **A key vault or proxy** (OpenBao, a messaging gateway): the right answer if agents ever run under another account, and for
  drivers on other machines. The seam is already there: every driver signs with a key of its own (derived from the
  board's key and its name: `scripts/relay.py driver-key NAME`, or `BOARD_RELAY_DRIVER_KEY` on the driver), and the
  board only checks a signature against that driver's key. A vault that issues and revokes those keys, or a gateway
  that signs for its callers, replaces `scripts/relay.py` without a change here. (Not built: a remote route to the
  board, per-driver limits on what a driver may do, revocation of one driver.)

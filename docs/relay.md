# The user's relay

How the user's own assistant session (a Claude desktop session, or a terminal the user started) speaks to the board as
the user, without opening the door to the agents the board started.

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
python scripts/relay.py post /api/threads/new '{"title": "...", "first_message": "...", "cwd": "C:/work/x", "size": "small"}'
```

(`--via` names the assistant in the log and on the page; `--port` / `BOARD_PORT` and `--data` / `BOARD_DATA` find a
second board.)

### What a relayed call is

* The user's authority on the routes open to programs without the page's session: `/api/send` (their words, so the steps
  they name are their go-ahead), `/api/threads/new`, and the routes of the user or the orchestrator (hold, release,
  wait, start-when, cloud, stop orders, rename, batch, review limit). A repository rule that lets agents past the required review is checked for a
  relay as for the orchestrator: it needs the user's own words, word for word, in their messages.
* Marked: the message carries `relay: <via>`; the page shows "you, through your assistant session (<via>)"; the thread's
  agent reads "The user wrote to you (sent word for word by their own assistant session (<via>), which the board
  checked …)"; the orchestrator reads "the user's own words, relayed by their assistant session (<via>)".
* Logged: a `relayed` entry in the decision log for every relayed call (thread, route, who relays); refusals are
  `agent-refused` (an agent run presented the signature) or `relay-refused` (a bad, old, altered or used signature).

### What stays the page's

Only the user's click does these, relayed or not: thread settings (`Board settings: …`), standing approvals, the start
and discard texts of a held or waiting thread sent as messages (the routes `/api/threads/start-when` and
`/api/threads/review-limit` are the user's or the orchestrator's, so a relay may use them as the user), "accept as done" in words (a relayed "accept as done" is a message to the agent, not the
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
`CreateProcess` that names another parent) is not named as an agent, can read the key, and so could relay as the user.
That is the same limit the agent marks already have (`board/peers.py`, "Known limits"). The key makes it deliberate work
instead of a stray text or a mistake; it is not a wall against an agent set on getting round the board.

The job objects of agent runs allow breakaway (`JOB_OBJECT_LIMIT_BREAKAWAY_OK`, `board/peers.py`), because tools that
need it (browsers, some build tools) stop working without it. A process an agent breaks away from its job is still named
as that agent while its parent lives (the board also walks the parents of the running run), but once the parent has
ended it is a process no run started, and with the key it could relay as the user. Closing that means taking breakaway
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

## The remote listener

`BOARD_REMOTE_PORT` (off unless set; never the board's own port) starts a second listener that serves only `/remote/v1/*`
(`board/remote.py`, `docs/design/remote-boards.md`, step 2). It binds 127.0.0.1 unless `BOARD_REMOTE_BIND` names an
interface; put a carrier (Tailscale, a tunnel with an access token) in front. Every request needs a good `X-Board-Driver`
signature (`board/drivers.py`); no cookie, no `X-Board-Relay`, no Host or Origin pass here.

* Reads (`GET`, signed with an empty body): `state`, `messages?thread=`, `history?thread=`.
* Writes (`POST`): `send`, `threads/new`, `threads/rename|hold|release|start-when|wait|cloud|batch|review-limit|follow-ups`,
  mapped onto the same handlers as `/api/...`. Not reachable: `cards/answer`, `threads/discard`, settings, policy, the
  permission bridge, uploads, everything else.
* **owner**: marked as the user's relay (`relay: remote:<driver>`), with the relay's refusals (no standing approvals, thread
  settings, accept-as-done, cards). **manager**: named the orchestrator to the handlers, never the user. **customer**: refused
  until it is switched on (step 7).
* A signature presented by an agent run of this board (looked up when the call comes from this machine) is refused and
  logged as `agent-refused`; refusals are `driver-refused`, accepted calls `driver-call` / `driver-read` with the driver, role
  and key id. 120 requests a minute per address and per key, body cap 1 MB.

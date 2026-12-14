# Driving boards that run elsewhere

*13 Dec 2026. A design, with a first slice (`board/drivers.py`). Nothing here is wired to a route yet; the order is in
"Migration in small steps".*

## The problem in one paragraph

A board runs on one machine and trusts what it can see on that machine: a browser with its cookie is the user, a process
the board started is an agent, the orchestrator's own run is the orchestrator (`board/peers.py`, `web.H._agent`,
`H._may_orchestrate`). None of that works across machines. The owner now has boards on a laptop, a VPS and an Azure
container, and wants to manage all of them from one place without signing in and clicking. Which program does the
driving must not matter: a sixth board that manages the other five, the Claude app, Codex or Pi. Later a customer may
send requests to some boards with limited rights.

## Where the board stands today

- **Who a caller is** is read from the operating system: the process on the client end of a 127.0.0.1 connection
  (`peers.agent_of`). A thread's agent is named by its job object or environment mark, the orchestrator by its run, the
  page by its cookie. Anything else is `""` (no agent run started it) or `None` (the system can't say).
- **One guard** (`H._may_orchestrate`, from the C1/H7 fix) lets only the page's session or the orchestrator's own run
  through to routes that are the user's or the orchestrator's. A caller the board can't name never counts as the
  orchestrator, and a thread's own words give no go-ahead.
- **That is why a remote driver is refused today:** it reaches the board through a tunnel or a proxy, so it is `""` or
  `None`, a stranger. The board is also bound to 127.0.0.1 and refuses any other `Host` or `Origin`.
- **The user's local relay** (in progress, a separate pull request): the user's own assistant session on the same machine
  signs each request with a key in the board's data folder (`X-Board-Relay`, HMAC-SHA256 over who relays, time, nonce,
  method, path, body hash). The board accepts it as the user's words when the signature is fresh, unused and the caller
  is not an agent run the board started. Such a message is marked, shown as relayed and logged.
- **No outside authority exists beyond that.** One session cookie, one relay key, no roles, no per-caller audit beyond the
  decisions log's `source`.

## Scenarios

| # | Who drives | From where | What it does | What the board must know |
|---|---|---|---|---|
| 1 | the owner's Claude app (desktop or cloud) | their PC or Anthropic's cloud | read all threads, write as the user, start threads | it is the owner, on which board |
| 2 | a managing board | another machine | acts for the owner: sends orders to the other boards' orchestrators, reads their state | it may decide what an orchestrator decides, but is *not* the user |
| 3 | Codex or Pi on a VPS | a VPS | same as 2, as a coding agent that calls an API | a key per agent, not per machine |
| 4 | a customer's client | the customer's network | writes to its own threads, starts threads in its own folders | nothing else may be visible or reachable |
| 5 | the owner, away from the laptop | a phone | one driver for many boards | an offline laptop does not lose the order |
| 6 | a board that is offline | NAT, asleep | receives orders when it wakes | no order runs twice, none runs stale |

Scenarios 1–3 are needed now. Scenario 4 must not be made impossible by what we build for 1–3. Scenarios 5 and 6 decide
the transport.

## Roles

Three roles, each a row in a table, not code paths:

| Role | Its words count as | May | May not |
|---|---|---|---|
| **owner** | the user's, relayed (as the local relay does) | read, send, start threads, stop orders, the orchestrator's routes (hold, wait, start-when, cloud, batch, rename, ...) | what only the page's click does: thread settings, standing approvals, permission cards, "accept as done", and managing drivers |
| **manager** | the orchestrator's, never the user's | the same routes | the same, and it never gives a go-ahead for a step that needs the user: a step the policy leaves to the user is asked of the user, on the board it concerns |
| **customer** | nobody's: a request | read and write threads it was given or started, start threads in folders it was given | the orchestrator, other threads, stop orders, any go-ahead. Its words are never a go-ahead for any step |

Every request carries its driver in the decisions log: `{source: "driver", driver, role, kid}` beside the route and the
thread. "Who did what" is then one `jsonl` query. A manager board writes the same to its own log, so a step can be
followed across boards (the manager logs the order it sent, the target logs the request it got, the two share the
request's nonce as an id).

The manager role has one subtlety the owner role does not: **a manager board's agents are agents.** Its own orchestrator
may drive the other boards, and its threads' agents must not (C1). So a manager's key lives with its orchestrator's run
only, never in a thread's reach, and the managing board signs only requests its own board's `_may_orchestrate` allowed.
The remote board enforces the second half again with a role table, and does not trust the first.

## The messaging gateway in cogit-core: should boards use it?

What was found (`packages/agent-messaging` on Core `origin/main`, the AgentDB messaging code and the throughput results):

- **It is an A2A/MCP gateway in Go** with named, schema-registered operations, per-caller grants (`messages.send/read/cancel`
  per recipient), idempotency per (tenant, caller, recipient, message id), at-least-once delivery with fenced retries,
  explicit expiry and signed receipts. Authentication is JWTs signed with ML-DSA only, against a local key file. There is
  no token issuer and no OAuth. Deployment: one pilot VM, inbound limited to one operator address. The pilot cannot take
  today's main (a migration ledger diverged).
- **Throughput is not the question.** About 250–280 messages a second on a 4-core VM, 100 a second clean under load. A board
  needs a few a minute.
- **The fit is poor for this job today:**
  1. *Recipients are push-only.* The gateway dials out to an enrolled public endpoint. A board behind NAT can't be dialled.
     There is no "claim my inbox" for a recipient, and no mailbox that lives for hours (maximum expiry in the example
     configuration is five minutes, four attempts).
  2. *Every caller needs an ML-DSA JWT and a post-quantum TLS handshake against a private CA.* The Claude app, Codex and a
     stock Python do not do that.
  3. *Its rights model is per recipient and per operation.* That fits customers well, but the board's own routes (hold, stop
     orders, start-when) would each have to become a registered operation.
  4. *It is a second thing to run, with a runbook of its own, for something the board can do in a few hundred lines.*
- **The public gateway of proposal 013** is a different product: a browser-facing API for published resident agents, with
  demo sessions and quotas. It does not do agent-to-agent traffic.

**Decision: boards and drivers do not depend on it now.** Take two ideas from it, both cheap: the idempotency key
(a request id the target remembers, so a retry returns the first answer) and per-recipient grants (a customer's rights are
a list of threads and folders). Revisit when the gateway has an outbound recipient connector and a token issuer: then it
is a candidate for the relay of step 5, and a board's link to it is one more transport, not a rewrite (see "Transport").

## Identity and secrets: options compared

| Option | Setup | Revoke one driver | Replay | NAT | Claude app / Codex / Pi / a board |
|---|---|---|---|---|---|
| **Signed requests, per-driver key** (this design) | low | delete a row | time + nonce | no | board, Pi, a small client: yes. Claude app, Codex: through a client or the MCP facade |
| Static bearer token per driver, over TLS | lowest | delete a row | TLS only | no | all of them: Claude's connector "headers", Codex `bearer_token_env_var` |
| mTLS with a small CA | medium | short certificates; revocation lists are weak | TLS | no | boards yes; Claude app and Codex can't present a client certificate |
| SSH tunnel, restricted keys | low | delete a key | yes | reverse tunnel | boards and Pi yes; not the Claude app |
| OAuth 2.1 (MCP's own flow) | medium to high | revoke a client or token | short tokens | needs a public URL | the Claude app, Codex, Pi (with an adapter): native; needed for customers |
| OAuth device flow | medium | refresh token | bearer | no | our own command-line clients only; MCP clients don't use it |
| Tailscale / Cloudflare Tunnel | low | remove a node / token | yes | **yes** | solves reachability, not the board's own roles |
| **OpenBao** (Vault fork, MPL-2.0, v2.7) | high | per entity or role | via short lives | no | issues and keeps credentials; no driver talks to it on the request path |

OpenBao, what it would give: Transit signs and rotates keys; PKI issues short-lived client certificates; an SSH CA; an
OIDC provider; AppRole; audit devices; from 2.7 "control groups" (a second person approves a sensitive operation). A
single Go binary, one node on Raft or PostgreSQL, auto-unseal from a key file with no cloud KMS. What it costs: unseal-key
custody (a static-seal key beside the storage is the whole secret), snapshots, upgrades every month or two, and it is one
more critical service. Only one small vendor hosts it. For five to twenty boards and a handful of drivers it **buys
nothing the board's own table does not**, and adds a service whose failure stops every driver. It pays when there are
customers' keys to issue by the dozen, certificates to rotate by machine, or an auditor asking who can read a key.

**Decision.** Keep the credential table in the board (`board/drivers.py`), shaped so that OpenBao can later sit behind it
as the *issuer* (Transit signs an Ed25519 key, PKI mints a client certificate) without a driver or a route changing. Never
put OpenBao on a request's path.

That decision concerns driver authentication. The [workload credential design](credentials.md) recommends a separate
OpenBao-backed broker for scoped API/SSH operations across local and cloud runs. It preserves this table's roles and
local request verification; it does not put the vault on the remote-board verification path.

### Two real limits to design for

1. **Claude's cloud and Codex cannot sign requests.** They can send a bearer token or custom headers and speak OAuth to an
   MCP server. So signed requests are for drivers we write (a board, Pi, a small command-line client the owner's session
   runs). For the Claude app the board offers an MCP facade (below) with a bearer token per driver, and later OAuth.
2. **HMAC means the board holds the driver's secret.** A compromised board then leaks that driver's key *for that board
   only* (one key per driver and board, the board's name is in the signature, so a key never works elsewhere). Ed25519
   would keep only a public key on the board. Python's standard library has no Ed25519, and the board has no
   dependencies; step 3 below adds `cryptography` to the project's own dependency list and moves the drivers to it. Until
   then HMAC over TLS, one key per driver and board.

## Transport: options compared

| Option | NAT | Many boards | Offline board | Ordering | Replay | Effort |
|---|---|---|---|---|---|---|
| **Direct HTTPS on the board** (a second listener, signed requests only) | needs a tunnel | one URL each | order fails fast, the driver retries | the driver's | nonce + time | low |
| **Through Tailscale or a Cloudflare tunnel** (the board's port, carried) | **solved** | one name each | as above | as above | + the carrier's | low, no code |
| SSH to the host (`ssh vps curl ...`) | reverse tunnel | per host | as above | as above | yes | none; fine for the owner, no good for customers or the Claude app |
| **Relay** (a small public service; each board connects out and pulls its inbox; drivers post to the relay) | **solved** | one URL for all | **store-and-forward, with expiry** | per board, a sequence | the relay's | a service to run |
| cogit-core gateway | board can't be reached | yes | minutes | none promised | idempotency key | a lot (see above) |

**Recommendation: two layers, built in this order.**

1. **Direct, signed, behind a carrier (now).** The board gets a second listener (`BOARD_REMOTE_PORT`, off unless set, bound
   as the owner says) that serves only `/remote/v1/*`: the same handlers as the local routes, reached only with a valid
   `X-Board-Driver` signature (never a cookie, never the page). The owner puts Tailscale (or a Cloudflare tunnel with an
   access token) between machines. That covers scenarios 1–3 and 5 with no new service, and an offline board simply
   refuses: the driver retries with the same request id, and the board answers a repeated id with the first answer.
2. **An optional relay (later, when a board is offline for long or a customer must reach a board behind NAT).** The relay
   keeps, per board, a sequence of signed requests with expiry and an idempotency key. The board pulls over an outbound
   connection (long poll), executes in sequence, and posts the answer. The request is signed by the driver, not the relay,
   so the relay can drop or delay an order but never forge or widen one. This is also where the cogit gateway could
   plug in as the carrier, if it grows an outbound recipient connector.

### Replay, ordering, offline, in terms of what is built

- **Replay.** A signature names its key, the board, the time, a nonce, the method, the path and the body's hash. It is good
  for two minutes either side, once, and never from before the board's start (a restart forgets the nonces). The request id
  for a retry is a different thing: the driver sends the same `id` in the body; the board keeps answers for a day and returns
  the first. (Step 4.)
- **Ordering.** The board gives none across drivers, and a driver that needs an order sends the next request after the answer
  to the last. The relay of layer 2 adds a per-board sequence and an expiry per request, so a stale "start" never runs.
- **Offline.** Layer 1: the request fails and the driver decides. Layer 2: stored until it expires.
- **Many boards.** A manager holds one key per board. Boards are named (`BOARD_NAME` or a name the board makes once and keeps),
  and the name is in the signature.

## The Claude app, Codex and Pi

None of them signs requests. They get the same routes as tools:

- **An MCP facade on the remote listener** (`/remote/v1/mcp`, Streamable HTTP) with a handful of tools: list threads, read a
  thread, send, start a thread, orders. A static bearer token per driver, mapped to the same driver table (hash kept, not the
  token). Claude's custom connector takes a header or a key; Codex takes `bearer_token_env_var`; Pi through its MCP adapter.
  Anthropic's cloud calls from outside, so this one listener must be reachable on a public name: a Cloudflare tunnel with an
  access token in front of it is the least that is acceptable, for the owner only.
- **Customers** get OAuth 2.1 on the same facade (protected-resource metadata, pre-registered clients, short audience-bound
  tokens), issued by a small authorization server that can be the board's own, a hosted one, or OpenBao's OIDC provider. Not
  before there is a customer.

## Threat model

Assets: the user's authority on every board (anything the orchestrator may do), the code in the threads' folders, the keys.

| Threat | What stops it | What does not |
|---|---|---|
| A stranger finds a board's remote port | off unless set; every request needs a signature; unknown key id, wrong board, old time, reused nonce all refused and logged; body size cap and rate limit per key | a flood of garbage still costs a signature check: put the carrier's own access control in front |
| A stolen driver key | revoke the row; keys are per driver and board, with an optional expiry; a customer key has the narrowest role | until revoked, the thief is the driver. A manager key is the orchestrator's authority on that board |
| Replay of a captured request | time window, nonce used once, board name and path in the signature; TLS or the carrier below | a restart forgets nonces: a signature from before the start is refused, so the window shrinks, never widens |
| A thread's agent on the target board uses a driver's key it can read | the key file is under `runtime/`, which the command hook cards; the remote listener refuses a caller from an agent run | agents run under the user's own account: the same limit the board already states (`peers.py`, "Known limits"). The remote path adds none, because a driver's secret lives on the driver's machine, and the board's copy is a second place a same-account agent could read. Ed25519 (public key only on the board) removes that |
| A thread's agent on the *managing* board drives the others | the manager key is in the orchestrator's reach only; the managing board's own `_may_orchestrate` guard is the first check, the target's role table the second | the same account limit |
| A customer widens its rights | rights are a list of threads and folders in the table, checked per request; the page-only actions are in no role; a customer's words are never a go-ahead (the label for the agent says so, as C1's does for a stranger) | a customer's text is still *input to an agent*: a prompt injection can ask for a step. The policy hook and the user's cards still decide the steps, as for any outside text |
| The carrier or relay is hostile or breached | requests are signed by the driver, not the carrier | it can delay or drop, and see what is not encrypted end to end (TLS on the carrier, as today) |
| Clock skew | a skewed driver is refused with a clear reason | a board whose clock is wrong refuses everyone: the board logs the reason |
| The registry is edited by a driver | adding, rotating, revoking a driver is the page's action, in no role | |

Not done and said so: no wall against an agent set on getting round the board when it runs under the owner's account.
Nothing here changes that; the design keeps it from getting worse.

## How it joins the user-relay work

The local relay (X-Board-Relay, in a separate pull request) is the **owner role, on this machine, with one key per board**.
The driver table is the same idea generalised: more than one key, a role per key, a board name and a driver id in the
signature, an expiry, and a revocation. They are not two mechanisms:

- The relay's `_relayed` flag, `_user()`, `_flags()` and the "relayed" label are what an **owner** driver sets too; a **manager**
  sets the orchestrator's equivalents and a **customer** a third label. The routes, the tests of what a relayed message
  may and may not do, and the page's "relayed by ..." line stay as they are.
- `relay.verify` stays for the local, no-setup path. `drivers.verify` is called from the same place, `_relay_refusal`, for a
  `X-Board-Driver` header, and returns a `Principal` whose `authority` is `"user"`, `"orchestrator"` or `"customer"`.
  Nothing in this slice touches `web.py`, so it does not collide with the open pull request.
- The remote listener is where the two differ: the relay refuses a caller that is an agent run on this machine (it can look
  that up), and a remote caller can't be looked up at all. For the remote path the signature *is* the identity, and the
  local lookup only adds one more refusal: a request that arrives from an agent run of this board with a driver signature is
  refused as the relay's is.
- To avoid clashing, the wiring starts only after the relay pull request is merged. It adds one call beside the relay's
  check (`_relay_refusal`) and a role table; if the relay's shape changes in review, the driver check follows it.

## What the first slice is

`board/drivers.py` and `tests/test_drivers.py`, standard library only, not yet called by any route:

- the signature (`v2`: key id, board, time, nonce, method, path, body hash), `sign` and `verify`: fresh, once, for this board,
  not from before the start, wrong key / unknown / revoked / expired refused with a reason;
- a driver table in `drivers.json` and the keys apart in `runtime/driver-keys.json`: `add`, `rotate` (with an overlap),
  `revoke`;
- roles and `allowed(principal, action, thread, folder)`, with a customer limited to its threads and folders and no role
  reaching the page-only actions;
- `Principal.log()`, what the decisions log will record.

## Migration in small steps

1. **This slice.** The module and its tests. No behaviour changes.
2. **Wire the verify, after the relay merges.** The remote listener, off by default; `/remote/v1/*` mapped onto the existing
   handlers for the owner and manager roles; the `Principal` sets the same marks as the relay; the log line names the driver.
   Tests: every route refused for a stranger, unknown key, wrong board and each role's forbidden action. Test on a second board
   (`BOARD_PORT`, `BOARD_DATA`, `BOARD_NO_BROWSER=1`).
3. **A command-line client** (`scripts/remote.py`, standard library) that signs as a driver, and the page's "drivers" part:
   add (the key shown once), rotate, revoke, expiry, last use. Move signatures to Ed25519 here (`cryptography`, a dependency of
   the project's own list), so a board keeps public keys only.
4. **Request ids.** A retried request returns the first answer for a day; the answer carries the request id; the managing
   board uses it for its own log.
5. **The MCP facade** for the Claude app, Codex and Pi: tools over the same routes, a bearer token per driver (hashed).
   Reachable only through a carrier the owner sets up (Cloudflare tunnel with an access token, or Tailscale).
6. **A manager board** drives its peers: a `peers` list of (board, URL, key id) in its settings, the orchestrator's run (and
   no thread's) may call it, every order logged on both ends under one id.
7. **Customers, when there is one:** the customer role in use, scoped to threads and folders, with its labels for agents; OAuth
   2.1 on the facade; per-key rate limits and a cost budget.
8. **The relay, when a board is offline for long or behind a network the carrier can't cross.** Optionally on top of the cogit
   gateway if it has grown a recipient connector by then. OpenBao as the issuer, when keys are many.

## Decided

Settled, with the reasons above. None of it waits on anyone.

1. **Reachability:** Tailscale between the owner's machines. A Cloudflare tunnel with an access token only for the one
   listener the Claude app's cloud must reach.
2. **Manager boards:** a managing board or agent gets the orchestrator's authority on the boards it manages, never the user's.
   A step the policy leaves to the user is still asked of the user.
3. **Customers:** the customer role is built now (it is in `board/drivers.py`) and switched on when the first customer exists.
4. **OpenBao:** not used now. Revisit at about twenty boards or when the first customer key is issued; then as the issuer behind
   the driver table, never on a request's path.
5. **The cogit gateway:** not the transport now. Borrow its request ids (a retry returns the first answer) and per-recipient
   grants. Revisit if it grows an outbound recipient connector and a token issuer.

## Next step

Wiring the remote listener and the routes (migration step 2) is a follow-up of its own. It starts once the user-relay pull
request has merged, because it adds its check beside that one.

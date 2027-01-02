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

## The `board` CLI

`board threads|boards|stats|plugins|processes ...` (board/cli_dynamic.py; run it from a checkout with `python -m board.cli_dynamic ...`) is a lazy CLI that
generates one subcommand per Board and plugin function; plugin actions come from each plugin's `describe()` card. Every
request is signed as above; a verified relay may also read `GET /api/*` routes with a signed, empty-body request (an
agent run is refused exactly as for a POST). Writes are limited to `RELAY_ACTIONS`: the plugin routes (toggle, reload,
install, action) stay page-only, so the CLI forwards them and the board answers 403. The CLI prints JSON and exits 0 (ok), 1 (refused or no answer) or 2 (usage).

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

### Scope gate

When the optional decision model is enabled (`decision_model` in the board settings, see `board/decision_models.py`), a brief
of 400 characters or more from an agent or a relay is first put to it: one focused deliverable, or several bundled? If it
judges the brief bundled or oversized, `/api/threads/new` answers 409 with `needs_confirmation`, `challenge_id`, `reason`,
`proposed_splits` (the brief's own list items) and the prompt. Split it into smaller threads, or post it again with
`"confirm_bundled": true`. The page's own form is never challenged. If the model is off, slow, unsure or failing, the
thread is created as before (a warning goes to the log). `scripts/relay.py` prints the challenge as a notice, exit code 3.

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
| thread control | `/api/control` | start, stop, hold, release, re-dispatch and report for a group of threads; each thread's decision is `control-<op>` with `source: supervisor:<via>`; queued turns carry `principal: supervisor:<via>` |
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

## Mobile authentication v1

Native credentials on loopback are opt-in via runtime env vars; non-loopback peers always require
native authentication (mandatory, non-opt-in, failing closed with 401/403 even when runtime keys are
unset, never minting cookies or falling back to browser/agent paths). No listener, TLS, live settings,
browser cookie, relay key, or prompt changes.
The implementation is `board/web.py` plus `board/mobile_auth.py` (the current checkout has no `board/surface/`).

### Runtime configuration

`BOARD_MOBILE_SECRET` is the **raw UTF-8 HMAC key**, with no hex/base64 decoding or trimming.
Unset/empty disables PoP. Operators should provision a cryptographically random secret with at least
256 bits of entropy through their own secure channel. No production key is generated by this patch.
`BOARD_MOBILE_DEVICE_ID` selects one case-sensitive device ID (default `primary`). Unknown IDs fail.
`BOARD_MOBILE_REVOKED_DEVICE_IDS` is an exact comma-separated deny list (no whitespace normalization).
Removing the key, changing the allowed ID, or listing that ID revokes PoP authority.
`device_key()` is the extension point for a future per-device secret resolver; no registry file is trusted here.
The v1 canonical format does not bind device ID, so any future multi-device resolver MUST use independent
keys per device (or introduce a separately versioned canonical format).

`BOARD_MOBILE_BEARER_TOKEN` separately enables a configured opaque token. Empty/unset disables Bearer.
It is compared as bytes in constant time; no JWT parsing, identity claims, expiry inference or OIDC.
Rotate/remove it to revoke it. It has no nonce, body binding, or replay protection; use authenticated HTTPS.
Accepted syntax is exactly `Authorization: Bearer <token>` with case-sensitive scheme and one ASCII token
matching `[A-Za-z0-9._~+/-]{1,2048}=*` (maximum total header size is also limited by Python's HTTP parser).

### Wire contract

Exactly one `X-Cogit-Auth` or `Authorization` header. Duplicates (case insensitive names), both together,
empty headers and unsupported schemes/versions fail closed, even alongside a valid cookie/relay header.
Credentialed requests are checked before Host/Origin bypass or native user authority is granted.
The existing OS peer lookup must positively identify a caller outside board agent runs: any thread,
orchestrator, unknown peer, failed lookup or unsupported OS is refused with 403, even with valid credentials.
A local reverse proxy is itself the peer; this cannot attribute a request to a process behind that proxy.
An operator must not give agents credentials or expose a proxy that defeats their required peer boundary.
No proxy, remote listener, or server is configured here. Direct remote peers whose identity cannot be
resolved fail closed; this patch does not promise direct remote-peer attribution.

PoP header: `X-Cogit-Auth: v1.<deviceId>.<unixTs>.<nonce>.<hexMac>`.

- Device ID: ASCII `[A-Za-z0-9_-]{1,64}`, case-sensitive.
- Timestamp: canonical positive decimal Unix seconds, 1–12 ASCII digits, no leading zeros, signs or whitespace.
  Absolute skew against integer server Unix seconds must be at most 120 seconds, inclusive.
- Nonce: ASCII `[A-Za-z0-9_-]{16,128}`; generate at least 128 random bits per request, including every SSE reconnect.
- MAC: exactly 128 **lowercase** hexadecimal characters, `HMAC-SHA512(UTF8(secret), canonicalBytes)`.
- Canonical bytes: `UTF8(METHOD + "\n" + TARGET + "\n" + TS + "\n" + NONCE + "\n" + BODY_SHA512)`.
  Exactly four LF separators; no trailing LF. METHOD is uppercase `GET` or `POST`.
  TARGET is the exact origin-form raw HTTP request target, including query order, duplicate parameters,
  percent-escape spelling/case and `+` characters. No decoding, sorting or normalization. Only printable
  ASCII targets beginning with a single `/` and no fragment are accepted; percent-encode non-ASCII path/query.
  Sign the target actually sent on the wire, not a decoded URL.
- BODY_SHA512: lowercase hex SHA-512 of the **exact body bytes**, including whitespace, UTF-8 and trailing newlines.
  Do not parse/re-serialize JSON before hashing. JSON clients use UTF-8. GET (including SSE) requires an empty body.
- Content-Length: at most one, canonical nonnegative decimal, maximum 26 MiB. No Transfer-Encoding.
  Missing length means zero. Reads have a five-second timeout; short/invalid/oversized bodies fail before authority.
  Route-specific bounds (e.g. 25 MiB uploads) still apply. Bodies are read once and reused by route dispatch.

Invalid native authentication returns 401; denied peers return 403. Responses never echo credentials.
Success logs only a validated device ID as `via: mobile:<deviceId>` (Bearer uses `mobile:bearer`) and method.
Native success grants the same `_authed` and `_user()` authority as a browser click, for REST and SSE.
Non-mobile requests retain existing cookie, Host, Origin, DNS-rebinding, relay and page-only checks.
Canary/restart restrictions remain ahead of authentication.

Replay claims are atomic under a lock, keyed by `(deviceId, nonce)`, after MAC verification. The cache holds
at most 4096 entries; when full it refuses new PoP rather than evicting valid nonces. Entries last 241 monotonic
seconds: at least 180 seconds, also covering the full remaining validity of a future-dated accepted signature.
Replay state is process-local and lost on restart; replay across restarts or multiple server workers is not prevented.
This server remains a single process. Bearer deliberately has no replay cache.

### Source contradictions and unmet requirements

PLAN's concrete newline canonicalization takes precedence over SPEC's illustrative pipes.
Raw-secret HMAC **cannot** be verified with only SHA512(secret). The latest shared Android CONTEXT and user
instruction choose a raw runtime environment key for v1. Hash-only storage, QR pairing, generated per-device
keys, multi-device registry and multi-tenant identity are deferred; none is simulated.
`/api/run-settings` is implemented on `main` (`GET` returns 200; `POST` calls `runsettings.save(body.get("key"), body.get("value"), body.get("reset") is True)` — only boolean `True` triggers a reset, non-`True` `reset` values are treated as `False` without validation, `key` and `value` are checked by `runsettings.save()`, and empty or invalid authenticated payloads return 400).
Existing engine changes use `/api/engine`; mobile auth routes authenticated `/api/run-settings` requests through standard dispatch.

### Deterministic non-secret vectors

These are public fixtures, never production credentials. Fixed timestamps are intentionally expired.
`bodyHex` describes the bytes, and JSON escapes show the exact LF separators in `canonical`.
The second vector deliberately includes a non-ASCII JSON value and a final LF.

```json
[
  {
    "secret": "non-secret-mobile-test-key",
    "device": "primary",
    "method": "GET",
    "target": "/api/events",
    "ts": "1700000000",
    "nonce": "0123456789abcdef0123456789abcdef",
    "bodyHex": "",
    "bodySha512": "cf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e",
    "canonical": "GET\n/api/events\n1700000000\n0123456789abcdef0123456789abcdef\ncf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e",
    "mac": "1a0ee4383611359879d2fb0014a9a197b576be389498dcec46ba6ee8e52e7d6b82dc41c1c288819285b1ab43f3f7ab65d6db508636f6f5cc49a133de17750e00",
    "header": "v1.primary.1700000000.0123456789abcdef0123456789abcdef.1a0ee4383611359879d2fb0014a9a197b576be389498dcec46ba6ee8e52e7d6b82dc41c1c288819285b1ab43f3f7ab65d6db508636f6f5cc49a133de17750e00"
  },
  {
    "secret": "non-secret-mobile-test-key",
    "device": "primary",
    "method": "POST",
    "target": "/api/send?x=%2F&x=two+words",
    "ts": "1700000000",
    "nonce": "fedcba9876543210fedcba9876543210",
    "bodyHex": "7b2274657874223a22d0bfd180d0b8d0b2d0b5d182227d0a",
    "bodySha512": "6b4e33d7dd95e75dd143c08798ff6d9ca553a4c6b5d320d348a28a21f401badb4862e510467189aa73b8ce8023340c4a83e053fcdd67cde46ef35f1fd40f89a1",
    "canonical": "POST\n/api/send?x=%2F&x=two+words\n1700000000\nfedcba9876543210fedcba9876543210\n6b4e33d7dd95e75dd143c08798ff6d9ca553a4c6b5d320d348a28a21f401badb4862e510467189aa73b8ce8023340c4a83e053fcdd67cde46ef35f1fd40f89a1",
    "mac": "1bb4fb35995e0ee11f4cc9e45044d4285e4ef20e91886c3907e2f47adcfb661d1e77d60a37db01e031f6222fd4df3092b9dd3b862b0d9bbc73a607fd01b1d8c2",
    "header": "v1.primary.1700000000.fedcba9876543210fedcba9876543210.1bb4fb35995e0ee11f4cc9e45044d4285e4ef20e91886c3907e2f47adcfb661d1e77d60a37db01e031f6222fd4df3092b9dd3b862b0d9bbc73a607fd01b1d8c2"
  }
]
```

Python reference (apply to either vector `v` above):

```python
import hashlib, hmac
body = bytes.fromhex(v["bodyHex"])
canonical = "\n".join((v["method"], v["target"], v["ts"], v["nonce"],
                        hashlib.sha512(body).hexdigest()))
mac = hmac.new(v["secret"].encode("utf-8"), canonical.encode("utf-8"), hashlib.sha512).hexdigest()
assert canonical == v["canonical"] and mac == v["mac"]
```

Kotlin/JCA reference (use the corresponding vector values):

```kotlin
import java.security.MessageDigest
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

fun hex(bytes: ByteArray) = bytes.joinToString("") { "%02x".format(it.toInt() and 255) }
fun sign(secret: String, method: String, rawTarget: String, ts: String,
         nonce: String, body: ByteArray): String {
    val digest = hex(MessageDigest.getInstance("SHA-512").digest(body))
    val canonical = listOf(method, rawTarget, ts, nonce, digest).joinToString("\n")
    val mac = Mac.getInstance("HmacSHA512")
    mac.init(SecretKeySpec(secret.toByteArray(Charsets.UTF_8), "HmacSHA512"))
    return hex(mac.doFinal(canonical.toByteArray(Charsets.UTF_8)))
}
// check(sign(secret, method, target, ts, nonce, body) == expectedMac)
// header = "v1.$device.$ts.$nonce.$expectedMac"
```

The server tests verify the published vectors. Kotlin client integration remains Workstream B's responsibility.

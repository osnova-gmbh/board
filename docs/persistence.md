# Board persistence

Board uses a local `BOARD_DATA/board.db` through `BoardStore` in `board/db.py`.
The adapter owns every SQL statement and all SQLite configuration. WAL,
NORMAL synchronization, foreign keys and a five-second busy timeout are enabled
on each connection. Connections close after each operation, including exceptions.
The schema version is transactional; newer unsupported versions fail closed.
The twelve core tables (including `runs` for atomic cloud-request guards, receipts,
replay tombstones and abandonment audits) have portable column types, explicit sequence allocation,
application UUIDs and four SQLite immutability guards. Existing thread IDs are retained for compatibility;
message and permission rows use internal UUIDs while preserving legacy IDs in bodies.

On the first save, Board preserves the complete recovered state as
`state.pre-sqlite.json`, then commits threads, messages, permissions and all other
state keys in one transaction. Unknown fields, list order and orphan legacy bodies
survive import/export. Later writes update changed bodies only. Existing callers
still mutate the in-memory state under `store.lock`; the serialized snapshot writer
passes those changes through `BoardStore` outside that lock. The writer compares nested values against
the last committed snapshot under the lock because callers retain mutable aliases.
It copies only changed rows. SQLite reuses row identities for edits and appends,
rebuilding the index on structural changes. Cold starts, imports and alternate
backends retain full snapshot writes. Normal saves and flushes write zero bytes to
`state.json` or `state.pending.json`; legacy `state.json` is read only when `board.db`
does not yet contain a snapshot, and legacy `data/cloud-requests/` files are migrated
atomically into `runs` on load. Read the database or run `python -m board.db export`
for current data.

Finished message content cannot be replaced by a later snapshot: `write_state`
raises `FinishedMessageConflict` and rolls back the entire snapshot. Answered,
failed and deleted messages are finished; a stopped run becomes finished when its
final `answeredAt` is recorded (the initial stop request can still settle).
Summaries, generated buttons, live cleanup and retry/drop markers remain mutable
presentation data, stored with display order in a separate `kv` projection. Those
updates do not rewrite the finished message's `body_json` or sequence. Unknown
content fields are protected too. Existing version-1 databases acquire the
per-message projection on their next successful snapshot; their history is guarded immediately.
Archive/clear can still remove rows. This protects retained content, not an
append-only retention policy or a SQL trigger against arbitrary database clients.
Import into an existing database applies the same guard; restore changed history
into a fresh database rather than overwriting finished content in place.

After the first successful database commit, **the database is authoritative**.
Editing `state.json` no longer changes persisted Board state, and external file-lock
holders on `state.json` cannot block or delay saves. The inbox journals new sends.
Legacy Phase 1 files are replayed first and removed only after checkpointing. Before migration,
legacy JSON recovery still selects the newest valid pending/tmp/state file. A legacy compact
cache without its database fails loudly rather than starting with empty history.
`state.pre-sqlite.json` is a migration backup, not a continuously updated mirror.

Set `BOARD_STORE_SHADOW=1` to compare each committed database export against the
in-memory snapshot. To retain two weeks of parity evidence,
run with that setting during the transition; this PR cannot establish two weeks of
production observation.

From the repository root:

```sh
python -m board.db export /path/to/board.db /path/to/full-state.json
python -m board.db verify /path/to/board.db /path/to/full-state.json
python -m board.db import /path/to/board.db /path/to/full-state.json
python -m board.db export-cloud-requests /path/to/board.db /path/to/BOARD_DATA
python -m board.db rollback /path/to/board.db /path/to/BOARD_DATA
```

Stop Board before importing. Import replaces core snapshot data atomically, retaining
edge tables. Export takes a consistent read transaction. For JSON rollback, stop
Board, run `python -m board.db rollback /path/to/board.db /path/to/BOARD_DATA`
(which exports both `state.json` and legacy `cloud-requests/` guards, receipts and
`history.sqlite3` replay protection; running `export /path/to/board.db /path/to/BOARD_DATA/state.json`
also materializes `cloud-requests/`), then move `board.db` and its sidecars
out of `BOARD_DATA` before running an older Board version. Never roll back using the
compact cache. Back up live databases with the SQLite backup API or stop Board and
copy the database and any WAL sidecars together; copying a live database alone is
unsafe. Retain the migration backup until the observation period is complete.

`put_thread` provides optimistic revision CAS with a 409 conflict contract.
`accept` provides hash-matched durable receipt replay and a 409 idempotency conflict
contract; it does not dispatch remote operations. Hashes use deterministic Python
JSON for JSON-only envelopes, not a claim of RFC 8785 support for arbitrary numbers.
Expiry/retention policy, transactional remote mutations,
outbox delivery, feed coalescing and HTTP envelope endpoints remain Phase 2/3 work.
No AgentDB governance, RLS or counter triggers are installed.

## Phase 2 admission and recovery

Schema 2 upgrades version 1 in place, retaining its receipts. Only the SQLite
adapter installs triggers. UPDATE and DELETE abort with `immutable` on
`audit_events` and on inbox rows whose old state is settled. These guards
do not authorize operations, maintain counts or compute hashes.

The local HTTP inbox covers send (including ORCH, thread-to-thread notes and
commands in words), continue, status, threads/new and threads/from-text.
The key is the target thread (BOARD for creation), verified principal,
operation and request_id, requestId or Idempotency-Key. Without a caller key
each submission has its own UUID. SHA-256 covers sorted compact JSON without
the key aliases. A changed request returns 409. Identical retries replay the
receipt even after message archival. A retry while admission has no receipt
yet gets a retryable 503. Default limits are 64 active requests per principal
and 512 overall across targets. The former returns 429 backend_overloaded
and the latter 503 capacity_unavailable, both with Retry-After of one second.

Authentication and route authorization remain separate. The OS peer check
can disqualify a cookie and an indeterminate peer cannot relay. Browser,
relay, peer and verified driver identities occupy separate issuer namespaces.
Driver key rotation retains the driver subject. Driver signatures do not
enable remote HTTP access. Unidentified local callers share limited buckets.

A short write transaction checks duplicates and limits before reserving a
receiving row. Queue admission commits the message, thread delta and receipt
together before launch. The snapshot writer clears the recovery patch only
when it has the message. Pending rows consume capacity until the message
leaves the open states. Startup replays patches in sequence and skips known
message IDs. A command interrupted before any receipt or journal was written
returns outcome_unknown on retry, avoiding a second external side effect.
There is no distributed transaction with agent launch. The single Board
writer owns startup reconciliation. A PostgreSQL adapter must serialize
admission counts and key reservation together, for example by locking one
admission row, and allocate sequence numbers safely under concurrent writes.

## Event envelope and future convergence

A finished run uses its run ID for correlation and its message ID for
causation (run ID when absent). Python hashes canonical JSON of the core
fields and ext before adding record_hash. The local sequence and thread
index are outside that envelope. The payload stores ext, including reported
engine, model, reasoning effort, cloud flag, own input including cache
writes, output, cached reads, USD spend and elapsed milliseconds. Missing
measurements are null. A cumulative Claude conversation bill cannot stand
in for a run's spend. Like the usage ledger, telemetry is best effort.

Prefer typed tables along the lines of factory.db's events, sprints and
queue. Board needs different uniqueness, retention and update rules for
thread revisions, mutable queued work and immutable audit history. An
objects table would ease adding kinds but move those constraints into
application dispatch or database-specific JSON indexes. Keep common
identity and correlation fields portable and extend event JSON for new
engine measurements. Promote fields to typed columns when a query or
constraint needs them. PostgreSQL support here is a store contract, with
no PostgreSQL server or adapter required for local Board.

## Phase 3 multi-VPS federation (opt-in)

Federation is **disabled by default** (`federation.enabled = false`): standalone local
single-board operation opens no extra listener, starts no federation worker threads, writes
no federation records, and requires zero external services. Master and VPS nodes share the
exact same twelve-table `board.db` schema (version 2).

### Switching it on per board

Settings → Runs → **Fleet federation (this board's role)** is `federation.mode` in
`board-settings.json`: `off` (the default), `master` (the main board) or `node` (a fleet board).
Saving it stops and restarts the federation runtime at once. `off` wins over the older
`federation.enabled`/`role` keys and their environment variables; without `mode` those still
apply. The switch only picks the role: peers, the node's `remote_port` and trusted keys stay in
the `federation` section, and private keys stay in `data/runtime/federation-keys.json`.

- **Master.** `GET /api/fleet/threads` lists each node with the age of the master's last good
  mirror pull (`mirror_age_s`) and each node's threads from `remote_threads`, tagged with their
  board. A node's own orchestrator is left out. The page shows them read-only in the thread list,
  with an "on <board> · mirror N s old" tag and no buttons, and they don't count in the tab
  totals. The new-thread form's "runs on" list adds "board <node> · its cloud". Choosing it
  posts `POST /api/threads/place` (the page only; agents and the relay are refused). That sends
  `thread.create` with `cloud: true` and the first message as `thread.send` through the outbox,
  tries delivery at once and pulls the node's mirror. The thread id starts with the master's
  board id.
- **Node.** It serves the signed listener and emits changes. A thread another board creates gets this
  board's own default folder and is driven by this board, so its run can start here: in the node's cloud
  (that folder needs a GitHub remote), or on the node's machine after the owner moves it there and clicks.
  A federated message that came while the thread ran in the cloud is held for that click once the thread
  moves to the node's machine. A message from another board never
  starts a local run without a click on that board (`board/federation_guard.py`; see
  `docs/research/cloud-orch-bridge-security.md` §7). `thread.send` to ORCH is refused. A
  federated `thread.create` takes `cloud` and defaults to the cloud.
- **Off.** No runtime, no listener, no outbox. Placing a thread answers 409 and queues nothing.

`tests/test_federation_fleet.py` runs a master in-process against a real node board process on
loopback. `tests/browser/test_federation_fleet_rows.py` drives the master's page with two board
processes.

When enabled, four flat modules implement hub-and-spoke multi-VPS federation while keeping all
SQLite SQL encapsulated inside `board/db.py`:

- **Ed25519 signing, public-key trust, and credential isolation (`board/federation_crypto.py`,
  `board/federation.py`):** RFC 8032 Ed25519 signatures backed by maintained `cryptography`
  (`X-Board-Federation` `v3` header and carrier-agnostic signed command envelopes) bind key ID,
  target board ID, timestamp skew, single-use nonce, HTTP method, path (including gateway
  `operation`, `recipient_id`, and `idempotency_key`), and body SHA-256. Target VPS boards
  store only public keys in `principals`, default omitted key roles to read-only `"peer"`,
  persist revocations across restarts, and durably revoke keys removed from `trusted_keys`.
  Private keys and gateway tokens live strictly in `data/runtime/federation-keys.json` (mode
  `0600`) and are ignored inline in agent-readable `board-settings.json`; loopback calls from
  Board agent subprocesses are rejected (`403`).
- **Pluggable carriers and authenticated receipts (`board/federation_transport.py`):** One
  `RemoteTransport` interface supports both `DirectHttpsTransport` (Ed25519-signed
  `/remote/v1/*` over Tailscale/WireGuard) and `CogitGatewayTransport` (`cogit.core` Go
  Messaging Gateway A2A 1.0 adapter carrying end-to-end Ed25519-signed Board envelopes
  bound to the outer gateway operation/recipient/idempotency key). Plaintext `http://` is
  rejected for non-loopback hosts unless explicitly opted in, and Master validates exact
  receipt fields (`board_id`, `request_id`, `thread_id`, `op`) plus Ed25519 `receipt_signature`
  signed by the peer node key. Every peer must configure `peer_public_key_b64`; a peer without it is
  skipped at load unless it explicitly sets `require_signed_receipts: false` (never allowed for
  `cogit_gateway` peers, which cannot deliver without the key). Paging parameters (`after`,
  `limit`, `before`) must be plain non-negative integers within SQLite's range on both carriers;
  anything else is a `400`.
- **Durable outbox worker and live state reconciliation (`board/federation.py`,
  `board/federation_http.py`, `board/db.py`):** Master persists outbound commands in `outbox`
  with per-target monotonic FIFO ordering (`obx-<seq>-<hex>`), exponential backoff, strict
  timezone-aware `expires_at` validation, optimistic `expected_rev` CAS (`409 revision_conflict`),
  idempotency hashes binding payload + `expected_rev` + `expires_at`, idempotent receipt replay
  across retries and commit-before-ack crashes, and per-target scheduling: each tick starts a
  drain for every peer that has none in flight and never waits on another peer, so a
  disconnected or slow VPS holds only its own drain and never delays healthy peers. Remote mutations enforce strict per-op
  RBAC (`thread.delete` restricted to `"owner"`), field/status allowlists protecting grants and
  `ORCH`/`__BOARD__`, recursive prompt-fence sanitization, bounded listener concurrency/read
  timeouts, and reconciliation of committed remote writes into live `store.state`.
- **Coalesced `changes` feed and `remote_threads` mirror (`board/federation.py`,
  `board/federation_http.py`):** VPS nodes emit compact per-thread roll-ups (`status`, `title`,
  `needs`, `waiting_cards`, `spend_usd`, `rev`, monotonic `seq`) into `changes`, coalescing
  repeated updates per thread without streaming raw agent stdout. Master paginates all pages of
  `GET /remote/v1/changes?after=<seq>&limit=<n>` into `remote_threads` (advancing
  `@fed:cursor:<board_id>` only to each page's max `seq` while `has_more` is true) and fetches
  message history on demand only when a remote thread is opened
  (`GET /remote/v1/threads/<id>/messages?limit=<n>&before=<seq>`, or the gateway
  `board.thread.messages` operation with the same fields). Pages hold at most 500 messages,
  newest page first; a page reports `has_more` and `next_before`, which is passed back as
  `before` to read the next older page. Master rejects a signed page whose `before` does not
  match the cursor it asked for.
- **Opt-in 1-minute fleet quota digests (`QuotaDigestManager`, `OutboxWorker.enqueue_rebalanced`):**
  When `quota_digest.enabled` is true, nodes publish 1-minute spend/capacity/throttle digests
  (`green`/`yellow`/`red`) computed from live SQLite tables as coalesced `fleet.quota` events
  in `changes` and on `GET /remote/v1/quota`. Master uses those digests via
  `FederationRuntime.dispatch_rebalanced()` / `OutboxWorker.enqueue_rebalanced()` to throttle
  overloaded/red/over-budget/unreachable peers (`DispatchThrottledError`) and rebalance
  dispatches toward healthy green VPS boards.




### Running the Cogit carrier

Use one gateway backend per spoke. Set the peer's `carrier` to `cogit_gateway`,
`gateway_url` to the gateway root and `peer_public_key_b64` to the spoke's
Ed25519 public key. Provision a current ML-DSA bearer JWT as `gateway_token`
in Master's runtime credentials. The gateway derives identity from the JWT
and binding. Rotate it before expiry. Register `board:<board_id>` and grant
only the needed operations (`board.command.<op>`, `board.changes.pull`,
`board.thread.messages`, `board.quota.digest`). Each input schema requires
one string property `packet` containing the signed JSON. Use gateway-compatible
message IDs (1–200 ASCII letters, digits, dots, underscores, colons or hyphens,
starting with an alphanumeric) and a maximum expiry of at least 60 seconds.

Point the gateway backend at the spoke's federation listener with base path
`/remote/v1/gateway` and ready path `/ready`. Match its backend credential
to the spoke's separate `gateway_auth_token` and provision the node signing
key. The gateway posts to `/v1/messages` under that base. Board implements
synchronous submission only, returning the signed response in the completed
task's `boardResult` string. SQLite owns replay. This backend does not
provide AgentDB task listing or cancellation. Use TLS outside loopback.
Standalone Board needs neither binary nor credentials.

To reproduce with `osnova-gmbh/cogit-core` at `f65d6c16d8884e14d02ff095f27e83f4decbda7b`
and Go 1.27.5, run from Board with the repositories side by side.

```sh
export COGIT_GATEWAY_BIN_DIR="$(mktemp -d)"
(cd ../cogit-core/packages/agent-messaging/go &&
 go build -trimpath -o "$COGIT_GATEWAY_BIN_DIR/cogit-messaging" ./cmd/cogit-messaging &&
 go build -o "$COGIT_GATEWAY_BIN_DIR/token-fixture" ./cmd/token-fixture)
python -m pytest -q tests/test_federation.py
```

### Live local trial

`scripts/federation_live_trial/trial.py` runs the whole fleet path locally with real processes: a Master
`FederationRuntime` (settings plus 0600 runtime credentials, live outbox and mirror loops), two VPS boards
as separate OS processes with their own disk SQLite, `vps-b` reached through the real `cogit-messaging`
binary, and real faults (SIGKILL of a VPS, a VPS exiting after commit before the ack, SIGKILL of the
gateway). It needs `COGIT_GATEWAY_BIN_DIR` as above and exits non-zero unless every check passes.
`scripts/federation_live_trial/fleet5.py` does the same with five VPS boards, two of them behind their own
real gateway. `tests/test_federation.py` runs both scripts whenever `COGIT_GATEWAY_BIN_DIR` is set.

### CI against the real gateway

`.github/workflows/gateway-interop.yml` builds `cogit-messaging` and `token-fixture` from a pinned
cogit-core commit, runs `tests/test_federation.py` (failing if the real-gateway test is skipped) and the
live trial. cogit-core is private, so the job needs a read-only token in the `COGIT_CORE_READ_TOKEN`
repository secret; without it, or on fork pull requests, the job reports a warning that it did not run.

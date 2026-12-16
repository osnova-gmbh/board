# RFC T839: optional Board device peer connections

Status: **proposed; documentation only**. Evidence checked 16 December 2026.
Board baseline: `7e78ff51` on origin/main. No transport, pairing, credentials,
permissions, Android build, hosting or trials are enabled by this RFC.

## Decision and assumptions

Evaluate an embedded iroh `board-link` on each laptop and a shared Rust core in
Android board-app. This is a candidate, not an adoption or release decision.
Keep Board's Python listener on loopback. A separate transport must not turn a
remote device into the local browser, a worker, an orchestrator or a trusted
local assistant. Default device grants are read-only and thread-scoped.

The goals remain: double-click desktop launch and QR mobile bootstrap, laptop
and phone connectivity without a hosted vendor dependency, offline operation,
background delivery, post-quantum resistance and bounded file transfer. Active
foreground streaming alone does **not** satisfy background or offline delivery.
An always-on mailbox or wake service is an unresolved product/operations choice,
not an approved phase-2 deferral. No availability, battery, NAT success rate or
latency target has been measured for this configuration.

T659 remains the independent durable multi-VPS federation task through
cogit-core's Go Messaging Gateway after T640/T658. This RFC neither replaces nor
starts it; T711 stays held. Only Board source was available in this configured
checkout. Android board-app and cogit implementation compatibility therefore
remain unverified; statements from the retained report about their internals
are not treated as verified source evidence.

## Evidence and corrections to T712

Board links below are pinned to the inspected full baseline. Upstream tagged
links identify the source inspected, not a promise that future defaults agree.
Upstream branch snapshots below are pinned to inspected commits; recheck releases before implementation.

| Evidence | Source and relevant text | Consequence |
|---|---|---|
| Listener | [app.py L59](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/app.py#L59): `Server(("127.0.0.1", port), web.H)` | Do not widen listener exposure. |
| Local browser | [web.py L28-L35](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L28-L35): `SameSite=Strict`, Host/Origin checks; [GET L529-L535](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L529-L535): `no board cookie: reload the board page` | Ordinary GET/SSE is cookie-gated, apart from explicitly open agent reads. |
| Current native path (missing from retained report) | [web.py L426-L464](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L426-L464): `never falls back to cookies/relay`, `if caller != "":`; successful verification sets `self._authed ... = True` | There is already native authentication. Do not layer a transparent full-authority proxy over it. |
| Native key scope | [mobile_auth.py](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/mobile_auth.py#L65): `Single explicit device in v1`; `HEADER = "X-Cogit-Auth"`, HMAC-SHA512, 120 s skew, 241 s replay retention, 4096 nonce limit; optional bearer token | Not the report's proposed HMAC-SHA256 device table. No per-thread device grants or credential expiry are established by this module. Replay ledger is process memory. |
| Signed local assistant relay | [web.py L392-L407](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L392-L407) calls `relay.verify(header, "POST", self.path, raw)`; [relay.py](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/relay.py#L10-L14) signs method/path/body/time/nonce | `X-Board-Relay` is not a GET/SSE credential. POST Host/Origin, agent-path and smaller-body gates still matter on the non-native path. |
| Upload bounds | [web.py L184](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L184), [L754-L764](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L754-L764): `UPLOAD_MAX = 25 * 1024 * 1024`; native body framing cap is 26 MiB | Distinguish payload limit from HTTP framing cap. |
| Local caller identity | [peers.py L1-L21](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/peers.py#L1-L21) describes job/environment ancestry and known escapes | `""` means no recognized agent ancestry, not remote-user authentication or same-account isolation. Unknown (`None`) must fail closed for the new seam. |
| iroh version/default | [1.7.0 manifest](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh/Cargo.toml#L150), [TLS provider](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh-relay/src/tls.rs#L237-L254) puts X25519MLKEM768 first under default `tls-ring-ml-kem` | Verified shipping tagged source; preference permits fallback. Not full PQ authentication. |
| Enforcement/API | [Builder::crypto_provider](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh/src/endpoint.rs#L786-L832), [Connection exporter](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh/src/endpoint/connection.rs#L1110-L1128) | Restrict groups explicitly for fail-closed hybrid KEX. Exporter is connection binding, not independent identity proof. |
| Discovery defaults | [presets.rs](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh/src/endpoint/presets.rs#L25-L115): Empty requires manual crypto configuration; N0 adds Pkarr publisher/resolver | Empty alone cannot bind. Explicitly configure provider, relay and addressing; audit all egress. |
| Private relay hooks | [server.rs](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh-relay/src/server.rs#L237-L398): `ClientRequest::auth_token`, `AccessControl::on_connect`, `AllowAll`; [endpoint token test](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh/src/endpoint.rs#L4280-L4355) exercises `with_auth_token` | Library hooks exist. Do not assume the stock executable's configuration exposes every library hook. Admission is not per-Board authorization. |
| FFI version | [iroh-ffi v1.2.0 manifest](https://github.com/n0-computer/iroh-ffi/blob/v1.2.0/Cargo.toml#L35-L46): `iroh = { version = "1.0.0" }`, UniFFI 0.31.1 | Cargo semver requirement is not an exact 1.0.0 pin. This does not prove packaged Android ABI availability or the resolved dependency version. |
| libp2p | [QUIC specification](https://github.com/libp2p/specs/blob/d017f46a3a526d13a6f15fcec023176b77bb0ee8/quic/README.md#L46-L52), [TLS identity spec](https://github.com/libp2p/specs/blob/d017f46a3a526d13a6f15fcec023176b77bb0ee8/tls/tls.md#L41-L70), [Rust TLS source](https://github.com/libp2p/rust-libp2p/blob/7105dc9163976f9e748880f6b31a1c8e0bd3fa95/transports/tls/src/lib.rs#L40-L60), [QUIC configuration](https://github.com/libp2p/rust-libp2p/blob/7105dc9163976f9e748880f6b31a1c8e0bd3fa95/transports/quic/src/config.rs#L109-L130) | QUIC uses TLS identity certificates, not Noise. Current Rust source supports hybrid-only configuration; this is not verification of a released cross-language default or Go release. |
| Matrix | [federation](https://github.com/matrix-org/matrix-spec/blob/a083d4eb7dc245f7eab5517326971be1b27a227d/content/server-server-api.md#L1-L35), [request authentication](https://github.com/matrix-org/matrix-spec/blob/a083d4eb7dc245f7eab5517326971be1b27a227d/content/server-server-api.md#L270-L350), [E2EE](https://github.com/matrix-org/matrix-spec/blob/a083d4eb7dc245f7eab5517326971be1b27a227d/content/client-server-api/modules/end_to_end_encryption.md#L180-L223) | Homeservers exchange signed events/transactions; clients distribute room keys and sync separately. Classical device signing/Curve25519 is not PQ authentication. |

The GitHub latest-release records checked on the evidence date are
[iroh v1.7.0](https://github.com/n0-computer/iroh/releases/tag/v1.7.0),
[rust-libp2p v0.57.1](https://github.com/libp2p/rust-libp2p/releases/tag/v0.57.1)
and [Matrix spec v1.19](https://github.com/matrix-org/matrix-spec/releases/tag/v1.19).
Crucially, the inspected Rust libp2p branch API `require_post_quantum` is absent
from [v0.57.1 QUIC config](https://github.com/libp2p/rust-libp2p/blob/v0.57.1/transports/quic/src/config.rs).
Do not present that branch feature as a shipped release guarantee.

No numerical handshake benchmark, 90% direct-connect claim, relay price,
Matrix implementation market share, future PQ identity roadmap, or claimed Go,
Tailscale, NetBird or Arti release is needed for this decision. None is adopted
from the report. Upstream test code demonstrates upstream intent, not Board or
Android operational success. The exporter docs refer to RFC5705; do not infer
TLS 1.3 exporter semantics from that reference alone. Implementation review must
check the pinned QUIC/rustls TLS 1.3 exporter behavior and test both directions.

## Alternatives and rationale

| Candidate | Fit | Gap / decision criterion |
|---|---|---|
| Embedded iroh 1.7.0 | One QUIC connection model with relay fallback; candidate shared Rust core, no planned VPN device | New build/runtime ownership, classical endpoint identity, Android lifecycle and strict-PQ relay compatibility untested. Select only after reproducible trials. |
| libp2p QUIC/TLS | Viable embedded alternative with explicit peer identity and Rust PQ configuration | More discovery/relay/protocol assembly to evaluate. Do not claim DCUtR necessarily drops Board streams or that Noise PQ status defines QUIC security without stack-specific testing. |
| Matrix homeservers | Durable event storage and client synchronization are useful for offline delivery | Different application/event model, server operation, metadata and key-distribution complexity. Potential mailbox alternative, not a transparent SSE tunnel. |
| Existing tunnel / manual connection | Useful comparison baseline | Does not itself add device rights, PQ identity or durable offline delivery. Android coexistence must be tested rather than assumed. |

Matrix [sync API schema](https://github.com/matrix-org/matrix-spec/blob/v1.19/data/api/client-server/sync.yaml#L19-L80)
and [Megolm key distribution](https://github.com/matrix-org/matrix-spec/blob/a083d4eb7dc245f7eab5517326971be1b27a227d/content/client-server-api/modules/end_to_end_encryption.md#L1975-L1986)
supply the concrete protocol references for the following comparison.
Matrix federation replicates signed room events between participating homeservers
over server-to-server HTTPS; it is not direct phone-to-laptop pairing. Olm
pairwise device sessions use identity/one-time keys; encrypted to-device messages
carry Megolm outbound room-session keys to authorized devices. Megolm encrypts
room events; missing device keys can leave stored events undecryptable. The
client `GET /_matrix/client/v3/sync` long-poll uses `since`/`next_batch` to fetch
room changes, to-device events and device-list/key-count changes. These are
separate from federation transactions. This RFC does not require or claim a
particular Sliding Sync MSC is a released standard. Neither Matrix E2EE nor
hybrid transport KEX alone hides membership, timing or traffic volume from
servers. No Matrix homeserver/SDK release has been selected.

## Proposed trust boundaries and interfaces

All interfaces below are **new proposals**, not existing endpoints or grants.
Before implementation reconcile them with current native auth and
[remote-boards.md](remote-boards.md), which predates current mobile auth. Its
"Decided" transport choices do not establish adoption for this optional device
candidate. Do not reuse the existing mobile `_authed=True` path for scoped peers:
it conflates authentication with browser-like authority.

A desktop launcher would start board-link outside agent jobs under owner control.
It would never strip job/environment marks to evade caller checks. Board's
loopback seam must still reject recognized agents and lookup failures. The
sidecar has no generic HTTP forwarding facility, filesystem API, shell, local
browser cookie or assistant-relay key. Treat remote payloads and filenames as
untrusted. A compromised local owner account remains outside this boundary;
process ancestry alone cannot protect secrets from all same-account programs.

Proposed wire protocol: ALPN `board-link/1`; one length-prefixed UTF-8 JSON
control message (maximum 64 KiB), dedicated bounded upload streams, and a
filtered event stream. Reject unknown versions, duplicate keys, invalid UTF-8,
unknown fields, oversized lengths and unsolicited streams before allocation.
No peer-supplied host, arbitrary URL or loopback port is accepted.

| Operation | Exact proposed request shape | Required grant and loopback mapping |
|---|---|---|
| State | `{op:"state", request_id}` | `state.read`; projected state for permitted thread IDs, never raw global `/api/state` |
| Thread | `{op:"thread", request_id, thread}` | `thread.read` and explicit thread membership; map to `/api/messages?thread=<id>` semantics after reauthorization |
| Events | `{op:"events", request_id, cursor}` | `events.read` plus thread membership; filtered equivalent of `/api/events`, including removal of global metadata |
| Attachment read | `{op:"attachment", request_id, thread, attachment_id}` | `attachments.read`; resolve server-side thread ownership, never arbitrary `/uploads/*` traversal |
| Upload | `{op:"upload", request_id, thread, name, size, sha256}` then bytes | `attachments.write`; explicit thread, 25 MiB maximum payload, safe basename, no overwrite or executable interpretation |
| Send | `{op:"send", request_id, thread, text}` | Optional separately approved `messages.send`; ordinary message only, never implicit owner go-ahead, stop order or approval |

The retained report's `/api/thread` name is not the inspected Board route:
[web.py L711-L718](https://github.com/osnova-gmbh/board/blob/7e78ff51d7c501eb60ecf8d1d124c8f154502a04/board/web.py#L711-L718)
serves `/api/messages?thread=...`; `/api/history?thread=...` paginates history.
Current SSE publishes whole-page state then deltas, so filtering must occur
before serialization, not after sending a full initial snapshot.

Proposed response envelopes: `{v:1, request_id, ok:true, result}` or
`{v:1, request_id, ok:false, error:{code}}`; error codes are `unauthenticated`,
`forbidden`, `invalid`, `quota`, `offline`, `resync_required`, `conflict`.
No existence details in unauthorized errors. State result is
`{threads:[{id,title,status}], cursor}`; thread result is
`{thread, messages:[{id,role,text,time}], cursor}`. Event frames are
`{cursor,thread,type,payload}` with allowlisted message/status/attachment fields,
never raw internal state. Upload result is `{attachment_id,thread,size,sha256}`;
send result is `{receipt_id,state:"accepted"}` rather than a delivery claim.
Read operations use GET and explicitly allowlisted query fields on the loopback
adapter; upload/send use POST. File bodies are binary and control/send bodies
are JSON. A 4-byte unsigned big-endian length prefixes each control frame.
Request IDs are UUIDs; write deduplication is keyed by Board/device/generation/ID
and body digest for 24 hours, with conflicting reuse rejected. This retention
must be reconciled with any approved offline retry duration before implementation.

No initial grant permits thread creation, policy/settings changes, credentials,
permission/card answers, accept-as-done, dispatch, repository approvals, engine
changes or orchestration. Additional remote approval rights require a separate
requirements and policy decision; the retained report's "scoped card approvals"
is not authorized. Laptop peers use the same device limits; transport membership
never grants federation coordination authority.

Proposed Board-only loopback adapter: `/api/device/v1/{state,thread,events,attachment,upload,send}`,
with the operation mapping above and no route wildcard. `X-Board-Device` is a
new credential namespace, mutually exclusive with Cookie, Authorization,
X-Cogit-Auth and X-Board-Relay. Presence selects a fail-closed device path even
when invalid; it never falls through. GETs have empty bodies. Unknown methods,
operations and ungranted query fields are refused. No endpoint is added here.

## Proposed pairing, identities and cryptography

1. Owner opens a short-lived pairing invitation locally after double-click
   launch. Proposed QR fields: version, board ID, endpoint public ID, explicit
   address/private relay hints, invitation ID, expiry (120 seconds), 256-bit
   random one-use bootstrap secret and requested protocol suite. QR is a
   credential: no analytics, URL query, logs, clipboard persistence or screenshot
   archive. No keys are generated in this task.
2. Phone verifies the expected board identity from the scanned QR, connects,
   and both parties bind board/device/endpoint IDs, invitation, chosen suite,
   both random challenges and requested rights into a transcript. Show device
   identity and exact grants for local owner confirmation. An attacker racing
   a leaked QR must not silently win enrollment. Reuse/expiry consumes nothing
   useful and returns a generic refusal.
3. Proposed mutual proof is HMAC-SHA256 with the high-entropy bootstrap secret
   over a domain-separated transcript including a 32-byte TLS exporter with
   label `EXPORTER-Board-Link-v1`. Use distinct client/server proof labels.
   Verify the exporter locally on each connection, not a peer's supplied value.
   Only after both proofs and owner approval persist per-device credentials;
   erase invitation secret. Derivation, encoding and key separation require
   cryptographic review before implementation. This is not a reviewed PAKE or
   a claim of full post-quantum authentication.
4. Persist a separate random device secret per Board/device pair; no group
   secret, relay token or transport private key doubles as application auth.
   Future sessions require proof under this secret bound to the fresh exporter
   and stored endpoint IDs. A changed endpoint ID requires owner-approved
   re-pairing; never trust a replacement learned solely through discovery.

Security properties are separate: QUIC/TLS encrypts traffic; hybrid
X25519MLKEM768 establishes transport keys; current endpoint signature identity
is classical ([Ed25519 key source](https://github.com/n0-computer/iroh/blob/v1.7.0/iroh-base/src/key.rs#L15)); scanned secret plus confirmation authenticates pairing; device
proof binds that relationship to a connection; Board grants authorize actions.
A recorded secret, compromised device, malicious QR replacement or future break
of classical signatures has different consequences. Hybrid KEX improves
harvest-now/decrypt-later resistance under its assumptions but is no proof of
PQ peer authentication. Decide the required active-quantum threat model before
adoption. ML-DSA application signatures are an alternative needing separate
review, key lifecycle and real interoperable implementations, not a drop-in
claim based on the transport exporter.

Require hybrid-only groups explicitly rather than relying on preference; refuse
classical fallback and disable 0-RTT application operations. The endpoint provider
also covers outbound service TLS; a relay or discovery service without the
required group may become unreachable. Verify that compatibility with the actual
private configuration, rather than weakening the requirement silently.

## Proposed authorization, replay and lifecycle

Device records: board_id, device_id, credential generation, endpoint IDs,
created/expiry times, revoked flag, allowed thread IDs, rights, quota, audit
label and last-used time. Keep secret material separate from public metadata.
Use owner-restricted desktop credential storage (OS vault where available,
otherwise restrictive file ACLs with an explicit same-user threat assessment);
Android Keystore-backed wrapping of app-private secrets, excluding backup and
logs. Do not assume every Android device supplies hardware-backed storage.
Avoid giving the sidecar a master browser credential. Board independently
checks grants at every request and event emission; sidecar checks are additional.

Proposed loopback signature: version, board ID, device ID, credential generation,
server boot epoch, method, exact ASCII origin-form path including query, timestamp,
128-bit nonce, SHA-256 body digest and connection-session ID, joined using a
specified length-prefixed encoding, HMAC-SHA256 under a distinct derived adapter
key. Timestamp tolerance 60 seconds; retain nonces at least 121 seconds and
atomically claim only after authentication. Reject duplicate headers, conflicting
credentials, ambiguous content length, transfer encoding, dot segments, encoded
slashes, duplicate query keys and absolute URLs. Bind the session to the paired
endpoint, fresh exporter and current Board boot epoch; after restart require a
new session, preventing replay against an emptied nonce cache. Clock rollback
invalidates sessions. Never evict live nonces to accept overflow.

Host remains the configured loopback host; browser cookie endpoints retain their
Origin/CSRF checks. New device routes reject browser Origin and Cookie headers
and expose no CORS permission. MAC authentication does not justify disabling
existing browser protections. Device routing occurs before browser authority
assignment and preserves worker/agent authority checks. No generic proxy may
fetch `/` to obtain a cookie on behalf of a peer.

Revocation increments generation, rejects further proofs, cancels sessions,
closes SSE and upload streams, deletes incomplete temporary uploads and removes
relay admission if applicable. Recheck expiry/grants during long-lived streams,
at least every 15 seconds and before every emission/commit. Loss of access to the
registry fails closed. Rotate with a local owner action and short explicit overlap;
lost phone recovery revokes first, then pairs anew. Restore must not resurrect
revoked generations: retain revocation tombstones and require re-pairing if
registry freshness cannot be established. Audit IDs/decisions without secrets.

Initial proposed limits: 10 enrolled devices per Board, 2 sessions/device,
1 event stream and 1 upload/device, 64 KiB control messages, 16 KiB send text,
30 control requests/minute/device (burst 10), 100 MiB uploaded/hour/device,
500 MiB/hour/Board, 1 MiB queued events/device and 5 second unauthenticated
handshake timeout. Admission and global connection/byte limits apply before
identity verification. Disconnect slow readers; return an explicit resync cursor
error instead of growing memory. Quotas are candidates, not measured capacity.
Uploads go to temporary files with size/digest checks, thread authorization and
atomic final commit; revoke/timeout/short or excess bytes removes the temporary
file. Never hold store.lock across network or subprocess I/O.

## Discovery, relay privacy and cost

Use `Endpoint::builder(presets::Empty)` plus explicit crypto provider, explicit
custom relay configuration and QR/persisted address hints. No public N0 preset,
public Pkarr, DHT or third-party push is part of the zero-vendor candidate.
Explicitly audit port mapping, DNS, certificate validation/revocation fetches,
telemetry, update checks and relay failover. Empty is a starting point for an
egress audit, not a guarantee of zero third-party traffic. Loss of address hints
may require a new QR or owner-controlled directory.

Private relay admission must default-deny endpoint IDs with separate per-device
relay credentials, connection/byte budgets and a revocation/disconnect mechanism
verified against the chosen relay executable or small reviewed wrapper. Do not
assume connect-time admission revokes an already connected client. Relay access
never grants Board data access; unauthorized destination forwarding must also
be constrained to avoid becoming an open relay. Relays can observe public IPs,
endpoint/routing associations, timing and volume even when application payloads
are encrypted. Direct peers learn network addresses. Discovery and push services
add metadata observers; this design is not anonymity.

No server is ordered. Cost depends on relay fraction and traffic: budget egress
as relayed downstream bytes plus protocol overhead and retransmits, with provider
billing rules checked separately for both legs. Include public IP/domain, disk,
monitoring, patches and operator time; a flat per-user zero or €4–10 quote is
not a verified budget. For 50 devices use limited active subscriptions and reuse
connections; do not assume a full mesh (50 devices can form 1,225 pairs). Measure
file traffic and fan-out before selecting quotas or hosting.

## Sleep, roaming, background delivery and federation seam

Sleeping/offline laptops cannot serve state or accept orders through a packet
relay. Phone UI must show disconnected/stale state and pending local work, not
"delivered". If sends are approved, use durable request IDs, expiry and receipts;
retries must not execute twice. Proposed cursor replay requires an authorized,
durable Board event log or a scoped snapshot resync after gaps; current SSE
must not be assumed to provide durable delivery. Local-only queued drafts do
not satisfy laptop-independent background delivery.

Android Wi-Fi/5G and VPN transitions may change interfaces, addresses and process
lifetime. QUIC migration capability does not prove this embedding survives them.
On reconnect perform fresh binding and grant checks, then resync cursors. Test
sleep/wake and force-stop separately. Android Doze/background limits can suspend
network access; a foreground service has user-visible and platform-policy costs
and is not equivalent to reliable silent push. Source-verified constraints are [PowerManager idle-mode documentation](https://github.com/aosp-mirror/platform_frameworks_base/blob/1cdfff555f4a21f71ccc978290e2e212e2f8b168/core/java/android/os/PowerManager.java#L2299-L2328)
and [Service foreground notification/background restrictions](https://github.com/aosp-mirror/platform_frameworks_base/blob/1cdfff555f4a21f71ccc978290e2e212e2f8b168/core/java/android/app/Service.java#L690-L751).
Additional platform references are
[Android Doze guidance](https://developer.android.com/training/monitoring-device-state/doze-standby),
[foreground service guidance](https://developer.android.com/develop/background-work/services/fgs),
and [16 KiB page guidance](https://developer.android.com/guide/practices/page-sizes).
The developer.android.com pages could not be retrieved here (network proxy
returned 403); they are explicitly unverified reading prerequisites rather than
validated evidence. Exact SDK/NDK/ABI behavior must be verified in the build gate;
no Android API-level support range, prebuilt Maven support or VPN coexistence is
certified here. The proposed core does not request VpnService; Surfshark/5G
coexistence still needs an authorized physical trial.

Background/offline choices requiring owner decision: self-controlled durable
mailbox, self-controlled wake service/distributor, or accepted reduced service.
Any hosted service entails cost and operational approval; any platform push
vendor conflicts with strict zero-vendor dependence and must be disclosed.

T659 owns coordination, delivery semantics and durable multi-VPS federation.
Keep a transport-neutral envelope seam (board/device identity, recipient, request
ID, expiry, authorization context and receipt) so an eventual authorized gateway
adapter can carry operations without adopting iroh. Open questions: credential
issuer/trust roots, tenant/thread namespaces, gateway outbound recipient support,
expiry/receipt/idempotency guarantees, PQ suites, replay ownership, and authority
translation. Reconcile from actual cogit sources only in a separately authorized
integration review. No gateway changes or inter-task coordination occur here.

## Rejection cases and acceptance gates

These are future real-system tests, not implemented tests or mock-based proof.

| Case | Required observable result |
|---|---|
| No key, malformed/unknown key, expired/revoked credential, expired QR | 401 generic error; no cookie fallback, file, event or mutation |
| Valid device A credential labeled as B, wrong Board ID/endpoint/exporter, reused invitation | Deny; no cross-device or cross-Board authority |
| Replayed nonce, concurrent duplicate, replay after restart, stale/future time | Deny atomically; full nonce ledger fails closed |
| Valid signature but absent thread/right; global state or other thread's attachment | 403; no hidden thread IDs/titles, counts, filenames or event leakage |
| Agent-marked/unknown caller with stolen device credential or cookie | Deny new seam; existing worker/orchestrator authority unchanged |
| Origin/Host manipulation, conflicting credentials, path ambiguity, arbitrary proxy URL | Deny before dispatch; browser CSRF tests remain green |
| Permission cards, settings, approval or orchestration via any peer operation | Deny even with valid read/send grants |
| Oversize, traversal, digest mismatch, slow upload, revoked mid-upload | Bound memory/disk/time; no final file or unauthorized overwrite |
| Revocation/expiry during SSE; slow reader; cursor gap | Stop delivery within 15 s maximum; bounded queue; explicit scoped resync |
| Classical-only peer/relay, unavailable private relay/discovery | Fail closed with useful offline status; no public fallback |
| Sleep, offline destination, roaming, Doze, force-stop | Accurate status; reconnect/resync; receipts and duplicates measured, no false delivery claim |
| 10 devices then attempted 11th; malicious pre-auth connections; 50-device pilot | Enforce configured limits; measure resource/fan-out behavior before raising limits |

Implementation sequence, each separately authorized:

1. Resolve required background/offline guarantees, remote send/approval rights,
   PQ threat model, grant model versus existing native auth, T659 seam and secret
   custody. Security review the pairing transcript/exporter and revocation model.
   Documentation review costs no hosting; it authorizes no build or deployment.
2. Pin dependency graph and verify upstream release security notices and APIs.
   Inventory board-app sources; evaluate NDK/UniFFI ABI, lifecycle, page alignment,
   packaging/license and reproducibility. This is a new build task; no installs
   or compilation are performed here.
3. Only after code authorization, implement narrow Board adapter and real HTTP,
   disk and transport rejection tests with temporary BOARD_DATA. Verify all rights
   and current browser/agent checks before exposing any transport. Add durable
   event and request semantics only against approved requirements.
4. Only after hosting/cost approval, configure private relay default-deny admission,
   disconnect revocation, bandwidth budgets and packet-captured egress audit.
   Local controlled tests precede externally reachable services.
5. Only after Android build and physical-network permission, test actual laptop
   Surfshark ↔ phone Wi-Fi/5G, sleep/wake, Doze, locked screen, reboot, revocation,
   battery and transfers. Record exact OS/ABI/NDK, resolved crates, negotiated
   group, direct/relay path, loss/latency/bytes and reconnect behavior. No mock or
   upstream benchmark substitutes for this evidence.
6. Adopt only if all required goals pass; otherwise record the remaining gaps
   and choose another candidate or explicitly revise requirements with the owner.

This RFC changes documentation only. Existing application code, prompts, local
listener exposure and worker/agent permissions remain unchanged.

## Documentation validation record

All cited GitHub source URLs were retrieved and line ranges checked against the
inspected sources; the relative remote-boards link resolves in this worktree.
The three Android developer-site references remain explicitly unverified due
to network restrictions; AOSP source supports the general lifecycle claims.
Local `node --check static/board.js`, encoding check and the strict telemetry
review test passed (9 tests). Required ruff, mypy, pytest (including browser)
and npm lint were attempted but unavailable because their executables were not
installed in this environment. No packages or browsers were installed under
this task's explicit no-install constraint. PR CI supplies independent repository
checks; none of those checks constitutes the future operational trials above.

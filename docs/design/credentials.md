# Credentials without disclosing their values

14 Dec 2026. Design only: no implementation, prompt changes, credential reads, imports or infrastructure changes.

## Decision

The target is **one OpenBao store for workload credentials, behind a credential broker**. Local and cloud runs ask
the broker to perform an authorised operation using a named credential. They never receive a secret-reading API. Windows
Credential Manager or user-scoped DPAPI initially backs a local-only broker, then protects its bootstrap identity
after the OpenBao cutover. Cloud environment secrets may carry a narrowly scoped bootstrap identity. One alias has
exactly one active backend; these are rollout stages, not replicated workload stores or automatic fallbacks.

Assumption: start on the awake laptop, prove a cloud route with fake credentials, then move the broker and store to
an always-on, privately reachable service when that route and the operating need justify it.
Provisioning, operating cost, system installation, account setup and credential migration need their respective
policy approvals during implementation. This document authorises none of those steps. The eventual server can start
as a single service with encrypted backups; that is an explicit availability tradeoff, not high availability.

The reason to take on OpenBao's operating cost is the shared local/cloud requirement and the need to audit every
secret access. A Windows-only vault cannot serve an unattended cloud run while the laptop sleeps. Distributing the
same provider keys into several cloud environments would recreate today's scattered files.

Keep the [remote-board driver table](remote-boards.md#identity-and-secrets-options-compared) as the authority for
who may drive a board. Its decision, “Never put OpenBao on a request's path,” remains true for remote-board request
verification. This design adds a separate workload-operation path; it does not make remote-board requests depend
on OpenBao or replace the driver table with OpenBao roles.

## What exists, and what has actually been inspected

- [board/policy.py](../../board/policy.py) distinguishes using existing sign-ins, creating them, and changing or
  reading them out. Its file-handling rule says “Anything not known to be a use is the last.” A convenient wrapper
  must not weaken that rule.
- [board/drivers.py](../../board/drivers.py) says “drivers.json holds the entries (no secrets),
  runtime/driver-keys.json the keys.” It already separates identity metadata from secret material, but stores HMAC
  values in a file. Its role and page-only checks remain necessary with any storage backend.
- [board/cloud.py](../../board/cloud.py) says cloud permission questions “are asked on claude.ai”; stopping the
  watcher does not stop the cloud session. There is currently no credential broker enforcing the local policy for
  those commands. Sending instructions to a cloud model would not create that enforcement.
- A names-only inventory found SSH private/public filename pairs and configuration under `~/.ssh`, and
  `~/.cogit/hcloud.env`, `~/.cogit/hetzner-names.env` and signing-key filenames under `~/.cogit`.
  These are candidate locations, not a verified list of contained keys or their permissions. No credential-file
  contents were read. Neither filenames nor an existing sign-in prove that a key is safe for a particular project.

The implementation needs code for the broker, adapters, policy checks and audit trail. Prompt changes would only
teach runs to request credential references and explain refusals; prompts cannot enforce any boundary described here.

## Options weighed

| Option | Strengths | Missing for this goal | Role in the recommendation |
|---|---|---|---|
| Windows Credential Manager / user-scoped DPAPI | Native storage at rest, no new vault service, easy local bootstrap | No shared cloud service, per-run/repository grants or operation audit by itself; the same account can retrieve values | Interim local-only backend behind the isolated broker; bootstrap protection after server cutover; no generic read helper |
| OpenBao plus isolated broker | One authority across machines; secret policies, leases and audit devices; broker can enforce operation scope | Service operation, recovery/unseal custody and backups; OpenBao KV reads alone still disclose values to the reader | Canonical workload store; only trusted adapters may read named paths |
| Cloud environment secrets | Provider-managed delivery and environment isolation; some support destination-bound substitution | Provider-specific semantics; plain environment variables are readable by task programs; environments may be shared and broader than one run | Bootstrap only, or an explicitly tested placeholder-to-broker transport; no copied provider master keys |

[Microsoft's DPAPI documentation](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)
ties normal decryption to the encrypting user's credentials and usually the machine; machine-scoped protection
permits other users of that machine to decrypt. [CredRead](https://learn.microsoft.com/en-us/windows/win32/api/wincred/nf-wincred-credreadw)
reads the current logon session's credential set. Neither gives isolation from another process with the same identity.

[OpenBao JWT authentication](https://openbao.org/docs/auth/jwt/) can validate an externally issued workload JWT and
bind its claims to a role. It does not mean that every cloud coding environment supplies a trustworthy workload
identity. [OpenBao auditing](https://openbao.org/docs/audit/) must be enabled explicitly; it is not a substitute for
the broker's record of the actual provider operation.

For example, current [Codex Cloud network secrets](https://learn.chatgpt.com/docs/environments/cloud-environments)
use placeholders and substitute credentials for allowed HTTPS destinations on port 443, while direct environment
variables remain readable by programs. The [legacy environment](https://learn.chatgpt.com/docs/environments/cloud-environment)
has different setup-time secret semantics. These are capabilities to verify for a selected environment, not a
promise about this board's current Claude cloud runner. Destination substitution alone does not limit API actions.

## Rollout before an always-on server

The local broker is useful before any server exists. Keep its catalog, operation schemas, policy checks and audit
record format independent of the storage adapter, so moving an alias to OpenBao does not change a caller's request.

| Stage | Backend and location | What it proves or enables | Gate before proceeding |
|---|---|---|---|
| 0. Local protocol prototype | In-memory fake credentials; disposable local broker and fake HTTP service | Caller binding, scope, policy decisions, typed output, audit intent/completion and failure handling | Automated positive/negative tests; no claim of isolation under the task's own account |
| 1. Interim local broker | Credential Manager or user-scoped DPAPI under a separate broker service identity on the laptop | One approved test API alias usable locally while the laptop is awake, without exposing its value | Approved identity/setup and per-key import; demonstrated task/process isolation and durable protected local audit |
| 2. Claude cloud broker-echo experiment | The laptop broker and fake HTTP service; fake credentials only; an approved HTTPS carrier | Whether the actual Claude cloud environment can reach and authenticate to a scoped operation endpoint safely | Recorded pass/fail for the route, isolated bootstrap delivery, session binding and revocation; no provider master keys |
| 3. Central service | OpenBao and broker on an approved always-on host | Shared enrolled credentials and operation access while the laptop is asleep | Provisioning/cost and migration approvals, tested recovery, independent audit sink and atomic backend cutover |

Stage 1 exposes only a protected local pipe or loopback endpoint to authenticated local callers. It adds no public
listener, tunnel, cloud access or server dependency. Its first adapter is a fixed test API operation; SSH follows
only after its isolated signer/client passes the same boundary checks. The service identity owns the native store,
broker code and journal, and task identities cannot read or modify them. A DPAPI blob under the task's own account
does not meet this gate. Until the separate identity and isolation are approved and proven, remain at stage 0 with
fake material. Installing the service or changing this PC's setup remains subject to `machine-setup` approval.

The local journal must be durable and inaccessible to tasks; record signed sequence digests for later reconciliation.
Stage 1 does not claim independent off-host tamper evidence, unattended availability, or suitability for production
credentials. Those capabilities require stage 3. If the local journal or policy checks are unavailable, refuse use.
Sleeping or stopping the laptop makes the local broker unavailable; there is no cloud credential cache to compensate.

At cutover, approve moving the selected alias, transfer it through the trusted importer, verify the destination and
atomically switch its active backend/version. Disable use from the old backend before enabling new operations;
invalidate old grants. Keep any retained old value inaccessible for use and remove it only with the user's approval.
There is never a second independently usable copy or an outage-triggered return to the local store. Until cutover,
the protected Windows entry is the alias's canonical store, not a decrypted offline cache of OpenBao.

### First cloud-route experiment: Claude cloud broker-echo

This is a named, proposed implementation experiment, not a result or an action taken by this design. Test the
board's actual Claude Code cloud environment first. A successful Codex-specific proxy test would not establish
that route. The candidate path is:

`Claude cloud task -> trusted environment connector -> approved HTTPS carrier -> laptop broker -> fake HTTP service`

1. Inspect the selected Claude environment's supported network, connector/secret-delivery and session-identity
   capabilities without reading secret values. Record the provider/runtime version and safe configuration metadata.
   Identify a verifiable dispatch/session binding and delivery outside task-readable files/environment. If either is
   absent, record the route as unsupported; ordinary environment variables do not pass the experiment.
2. Use an existing approved test carrier if one is available. Otherwise request a separate test deployment/carrier
   setup before running the experiment; do not create a server or expose the live board as part of local prototyping.
   Route only to a disposable test broker, not the board's control API. Network exposure, environment configuration,
   bootstrap creation and any cost retain their normal approvals even though the provider credentials are fake.
3. Start a separate disposable broker/catalog/policy namespace with an in-memory fake backend. Do not attach the
   interim native store or its real aliases. Outside task control, generate a fake provider canary and a short-lived,
   run-bound test capability for the trusted connector. Register one test repository, run and alias with only
   `broker-route-check`, which reads
   the fake service's fixed status. Use the same policy-bound operation protocol as the intended production adapter;
   return only a typed status and audit ID. No real provider key, cloud-resource mutation or paid API call is needed.
4. Run one authorised disposable cloud task, then a second run/repository without the grant. The first succeeds; the
   second, an expired/revoked capability, wrong destination and replay are refused and audited. An independent test
   harness compares canaries against task-visible env/files/tool results/transcripts and reports pass/fail without
   printing them. Also test a reflected fake-service response and rejection of raw error/debug output.
5. Disconnect the carrier or stop the laptop broker, then end/revoke the run binding. Confirm fail-closed behaviour,
   no fallback to local credential files and no continued use from a still-running cloud session. Remove the test
   capability and disposable test resources; keep only safe result metadata and correlated audit references.
6. Record separate results for reachability, trustworthy session binding, invisible capability delivery, scope/policy
   checks, non-disclosure, audit correlation and expiry/revocation. Proceed to real cloud access only if every gate
   passes and the real-credential steps receive approval. A failed capability gate leaves cloud credential use
   disabled while the interim local broker remains useful; it is evidence for the next design decision, not a reason
   to provision a host or weaken the boundary automatically.

## The security boundary

“Without seeing the value” means no raw credential in model context, tool results, shell command text, task
environment, repository, handover, task-visible file or task-readable process memory. The trusted broker or adapter
must see a static API token in memory to use it. An SSH signer can keep the private key outside the consuming process.
The guarantee is against the task and its programs, not a compromised broker, provider, operating-system administrator
or an authorised user inspecting the store.

Putting a token into an arbitrary child process's environment does **not** meet this goal. A task can run `env`,
replace a binary, load a plugin, read a config, trigger a verbose error or start a descendant which prints it.
Output masking cannot reliably catch encoding, fragments or transformed values.

Therefore secret-consuming code runs under a separate service identity or isolated executor, with no shared writable
home, credential files, process-inspection rights, debug socket or inherited credential environment accessible to the
task. The broker executable, interpreter, modules and configuration are installed outside task-writable folders.
Windows user-scoped encryption under the task's own account is only protection at rest, not this isolation.

The first supported interfaces are fixed, reviewed adapters, not `exec(any shell text, secret)`:

- **HTTP:** a broker-owned client sends the credential only to a registered HTTPS origin and port. It validates method,
  route and resource scope, verifies TLS, rejects redirects, userinfo, arbitrary headers and caller-supplied proxy or
  DNS destinations. An egress policy independently blocks other destinations. Requests cannot select authentication
  endpoints, token-export endpoints or a different project. The task receives only a small typed result schema;
  arbitrary response bodies, headers and provider error/debug text do not pass through.
- **CLI:** a proposed `board credentials run --ref infrastructure/test --operation server-status` would resolve to a
  fixed adapter and a fully qualified, pinned executable, never PATH lookup or a repository script. Where an official
  CLI needs an environment variable, inject it only inside the isolated executor for that invocation, with a clean
  environment/home, no plugins/hooks, time and resource limits, no tracing/dumps, and no raw stdout/stderr returned.
  The adapter maps results into its schema. A CLI that cannot meet these constraints is unsupported; use HTTP instead.
- **SSH:** keep private key use in the broker's signer/client; check destination, account, host key and the complete
  requested remote command before connecting. No general SSH-agent socket, agent forwarding, arbitrary forwarding,
  credential file mount or unrestricted signing oracle is exposed. A command using SSH remains subject to the policy
  for its remote action. Provider/account restrictions and server-side forced commands should narrow the key too.

Adapters suppress rather than relay unknown output. Redaction of known secret byte patterns is defence in depth,
not the proof of non-disclosure. Test adapters with reflected and transformed fake secrets. If safe structured output
cannot be produced, return an opaque error code and an audit reference, not raw diagnostics.

## References, scope and identity

Keep a non-secret credential catalog alongside the driver's existing metadata, outside project repositories.
There is no value, plaintext fallback path or export action in a catalog row:

| Field | Meaning |
|---|---|
| `ref`, `version`, `backend_locator` | Stable alias, active version and broker-only store path; never supplied by the task |
| `provider`, `environment`, `resource_scope` | Intended service, test/production classification and exact project/resource IDs |
| `boards`, `threads`, `repositories` | Explicit allowlists, with empty meaning denied; a repository is a verified host/owner/repository identity |
| `operations`, `destinations`, `adapter` | Named operation schemas, destinations and trusted adapter version |
| `expires`, `max_duration`, `max_uses`, `budget_ref` | Hard limits; use does not replenish a budget or approve spending |
| `owner`, `status`, `policy_revision` | Accountable owner, active/disabled/revoked state, version used to invalidate stale grants |

Assignments require **all** scope dimensions to match, not any one of them. A local path or Git remote the task edited
does not establish repository identity. Dispatch records the enrolled repository and verified worktree; moves,
additional repositories and renamed remotes must be revalidated. A multi-repository cloud environment must not gain
the union of all of its repositories' keys. Distinct customer/tenant namespaces never share grants.

A task can discover only aliases and safe metadata granted to it. It cannot enumerate store paths or all other keys.
Catalog writes are protected administration, not editable task state. Broadening a credential grant or changing its
destination is `change-credentials`, requiring the user's specific approval. Making the grant narrower must not be
used to evade that class either. Granting someone a reference cannot expand the provider key's actual permissions;
the broker must constrain a broad provider token itself until an approved narrower replacement exists.

For local requests, derive the run identity from authenticated process ownership through the existing peer boundary,
not a `thread` argument or environment variable alone. For remote requests, authenticate an enrolled executor and its
dispatch registration. An unknown identity fails closed. A manager/owner driver authenticates a board request; its
role does not automatically grant workload credentials to a thread. A manager never obtains owner authority through
the broker.

## Operation protocol and policy classes

Every operation is the intersection of authenticated caller identity, credential scope, current policy, a valid
approval where required, provider permissions, and remaining budget. Possession of a credential reference or broker
session is not permission for the action.

1. The task submits an alias, named operation, validated arguments and an idempotency ID, without secret values.
2. The board resolves the caller, repository, run and policy revision. It classifies the **underlying action**, not just
   the credential wrapper. The broker independently checks scope and verifies a signed execution grant issued by the
   policy authority, binding the canonical operation arguments, caller, alias/version, expiry, budget and approval ID.
3. Write a durable audit intent and reserve any per-step approval/budget atomically before credential access. Revalidate
   grant and revocation immediately before execution. A queued grant does not survive a policy revision or run end.
4. The broker authenticates to OpenBao with its own minimal service role. Only that adapter's credential path is readable;
   neither the model nor the task shell receives an OpenBao token or an unwrap response.
5. Execute once, record completion or uncertainty, release the typed result, erase temporary buffers as practical and
   destroy the executor. Do not persist decrypted copies. Zeroisation in a managed runtime is best effort, so process
   disposal, dump restrictions and encryption of host storage remain necessary.

| Operation | Credential class and decision |
|---|---|
| Use an enrolled credential for its existing service and granted operation | `use-credentials`; current defaults allow thread use in hands-off/balanced, user approval in strict |
| Create a new key/sign-in for the task's own resource, stored directly in the approved backend | `create-credentials`; current defaults require the orchestrator in hands-off, the user otherwise; never print the result |
| Import/move an existing file credential, copy it to a cloud environment, export/read it out, change scope, rotate or revoke | `change-credentials`; the user's explicit approval for this step, regardless of mode |
| Use a key to create a server, spend money, access production or publish | `use-credentials` **plus** `provision`, spending, `production`, `publish` or other applicable classes; the strongest decision wins |

These defaults come from [board/policy.py](../../board/policy.py), whose definitions say “for the service they belong
to” and “changing, rotating, revoking or reading out existing credentials and sign-ins.” Use the live policy rather
than hard-coding the table into adapters. [board/grants.py](../../board/grants.py) includes all three credential
classes in `PER_STEP`; [board/permissions.py](../../board/permissions.py) has
`NO_ALWAYS = ("change-credentials",)`. An approval required for a credential step cannot become a standing blanket
grant or transfer to a different key, operation or run. A provider-created short-lived key is still creation; a
rotation does not become creation simply because it makes a new version. Internal broker request tickets authenticate
an already authorised operation; they do not permit minting provider credentials without its required approval.

The policy authority signs decisions outside the task's reach. It must distinguish the user's recorded approval
from a manager's decision and from untrusted text. The broker fails closed on absent/stale decisions. This applies to
the orchestrator's own work, decisions, reviews and probes too; no special role gets a bypass or provider master key.

## How a cloud run uses a key

The cloud run gets **permission to request an operation**, not a file containing the key:

1. During dispatch, the board records the provider's verified session identity, run, repository allowlist and permitted
   aliases. A trusted control-plane channel registers that binding with the always-on broker. Session IDs or claims
   asserted in a model message are not proof. No secret enters the dispatch prompt or portable transcript.
2. Prefer a provider-issued, verifiable workload identity, checked for issuer, audience, expiry and bound session/repo
   claims. The broker maps it to the dispatch registration; it is not a general OpenBao login for the task.
3. Where that identity is unavailable, a trusted setup/connector may receive a short-lived, one-run broker bootstrap
   capability via the cloud provider's secret facility. It can request only registered operations for that exact run,
   audience and repository; it cannot read provider keys, administer grants or register another run. Its lifetime is
   at most five minutes, renewable only while the control plane attests that the run remains active. It is delivered
   outside task-readable environment/files, for example destination-substituted by a trusted network proxy. A shared
   environment-wide bearer variable is not an acceptable fallback for per-run identity.
4. A provider lacking both verifiable workload identity and isolated capability delivery is **unsupported for
   credentialed work**. Continue non-credential work or route the particular approved operation through a supported
   local/remote broker client. Do not copy the root token into a prompt, repository, setup snapshot or shell variable.
5. Each request still goes through the operation protocol above. Reusing the same cloud session for another run does
   not reuse a grant. On stop, completion, failover or expiry, invalidate the session binding and outstanding tickets.

The [Claude cloud broker-echo experiment](#first-cloud-route-experiment-claude-cloud-broker-echo) must establish which
route the board's actual Claude cloud environment supports before a server or real cloud credentials are required;
this design does not assert an OIDC issuer, proxy feature or secret-install API for it. Existing cloud permission
handling is insufficient: until broker-mediated policy checks work, leave credentialed cloud operations disabled.
No model instruction to obey local rules substitutes for this requirement.

If the laptop is asleep, the always-on policy executor may execute only previously registered, bounded grants which
need no new decision. It must have the signed policy snapshot and current revocation state, enforce budget/approval
consumption centrally, and stop at expiry. Any new approval, policy ambiguity or unavailable revocation state waits;
“cloud runs overnight” is not permission to decide for the user. No requirement that only the laptop can satisfy may
be hidden behind automatic renewal.

The [continuity design](../continuity.md) keeps portable history and moves runs between engines. Handover contains
only permitted aliases, operation status and audit/idempotency references. A new engine gets a newly authenticated
run binding and fresh policy evaluation, never a copied token. Provider auth failure is a typed broker event, not
raw provider output fed into limit detection. Failover does not sign in again, rotate keys or expand grants by itself.

## Joining the remote-board credential table

| Existing driver-table concept | Fit with this store |
|---|---|
| Driver ID, role, board, `kid`, expiry, revoked state | Stay in `drivers.json`; these are routing/authority metadata, separate from workload grants |
| Owner / manager / customer rights and `PAGE_ONLY` | Remain enforced by `drivers.allowed`; a store role never grants page-only actions |
| `runtime/driver-keys.json` HMAC material | May later move to protected local storage behind the same `kid`; never automatically upload or reinterpret it as a workload credential |
| Planned Ed25519 public-key verification | Keep public verification keys local to the target board; private signing may use an isolated local signer or short-lived material issued beforehand |
| OpenBao as an issuer, not on remote verification's path | Preserved: no vault lookup for each remote-board request; expired/missing local verifier material refuses authentication |
| `Principal.log()` with `source`, `driver`, `role`, `kid` | Include this principal when it initiated an operation, plus the separate executing run and credential reference |

The remote-board design defers OpenBao **for driver issuance** until the scale warrants it. This recommendation uses
it earlier **for workload credentials** because cloud access and auditable non-exporting use are different needs.
It does not move role management, approvals or replay protection into the vault. If driver secrets are migrated later,
the same store may be their authority too, but driver issuance/rotation remains page-only and verification stays local.

## Audit and visibility

Use a broker-owned append-only JSONL/event journal outside task-writeable storage, with an independently controlled
off-host sink in the central-service stage. The interim local stage uses the protected journal and the narrower
assurance stated in [Rollout](#rollout-before-an-always-on-server). Persist intent before access or action; completion
after it. Record denials, inventory requests, approvals, credential creation/import, scope edits, rotation, revocation,
recovery and uncertain outcomes too.

Each record contains UTC time, event/request ID, caller/driver principal, board, run, verified repository identity,
credential alias/version, adapter and operation name, safe resource identifier, policy revision, approval reference,
decision/reason code, lease/request accessor, provider request ID where safe, duration and result status. It contains
no credential value/hash, auth header, raw argv, environment, request/response body or unfiltered exception. Only
schema-approved metadata is logged. Catalog/role changes record safe before/after scope and the approving actor.

Enable at least two [OpenBao audit devices](https://openbao.org/docs/audit/), leave raw logging disabled and validate
the hashing configuration with fake secrets. OpenBao refuses audited requests if no enabled device can record them;
the broker also refuses new use if its own durable journal is unavailable. OpenBao records vault access, not every
subsequent provider use, so correlate its request/accessor IDs with the broker journal. Exported log batches have
sequence numbers and signed digests anchored at the independent sink; a local hash chain alone cannot stop deletion
by a compromised host. Restrict log readers; metadata can itself be sensitive.

Assumption: retain operation audit for 90 days initially, with a documented backup/retention policy before rollout.
An authorised user can inspect who used an alias, for which repository/action and with which decision, without
seeing the secret. A task sees only its own operation status and audit reference. The row may show “credential
service unavailable” or “credential access refused”; it must not show backend error text or a token-shaped value.

## Rotation, revocation, recovery and failure

**Rotation:** the user approves the named credential and consumer set. Create a new version directly in the store,
test it with a bounded approved operation, switch the active version atomically, then revoke the old credential at
the provider. Allow overlap only where the provider supports it and the approved plan specifies its duration.
Failed verification leaves the old active version in place and reports the failure. Approval does not permit dumping
either value. A scheduled rotation is still `change-credentials`: no autonomous schedule is introduced here.

**Revocation:** with the user's approval, disable the reference and increment its policy revision first, invalidating
pending grants and renewal. Stop supported isolated executions, revoke OpenBao leases/sessions and revoke the key at
its actual provider. Deleting a KV entry or broker grant alone does not invalidate a static provider token. Track each
consumer and confirmation separately; report partial revocation until provider invalidation is confirmed. Already
sent requests cannot be undone. Stopping a run automatically ends its pre-authorised broker tickets, not the user's
underlying provider key; that lifecycle restriction is part of every grant.

**Recovery:** encrypt snapshots; separate storage from unseal/recovery material and keep that material offline under
the user's custody, not beside the database or in a task environment. Do not persist root tokens. Restore only in an
isolated recovery service, verify audit continuity and reconcile revocations before serving use: an old snapshot must
not resurrect a revoked key/grant. Backups contain secrets and require controlled access. Test restore using fake keys
before migration. A real recovery or emergency provider revocation still follows the user's credential policy.

| Failure | Behaviour |
|---|---|
| Store sealed/unreachable, broker or trusted identity unavailable | Fail closed with a typed error; bounded connection retries only, then pause the operation; non-credential work can continue |
| Policy/revocation state or audit journal unavailable | No new credential operation; never substitute a cached approval or a plaintext file |
| Run-bound ticket expired, identity mismatch, wrong repository/destination | Deny and audit; no broader-account fallback |
| Provider says auth expired/invalid | Safe `credential_auth_failed` status; no automatic login, minting or rotation |
| Timeout after an external mutation may have executed | Mark `outcome_unknown`; reconcile provider request ID/idempotency before any retry; do not spend the approval again |
| Vault drops after execution started | No durable decrypted cache; an already authorised in-flight request may finish within its deadline, but no new use or renewal starts |

Use a three-second connection timeout and at most two attempts for pre-dispatch reads as initial technical defaults.
Retry mutations only with provider idempotency or proven non-execution. There is no offline secret cache. Driver
verification continues from its local verification material independently; only workload operations need this store.

## Migration, without reading secrets into a run

Follow the local prototype, interim local broker, fake cloud-route experiment and central-service gates above in
that order. Import rules apply equally to the interim Windows backend and to OpenBao; no import is implicit.

1. Build and test the local broker against fake credentials first. Keep the present credential paths untouched;
   discovery is filename/location metadata only. Identify service, owner, resource scope and intended consumers through a trusted
   user flow, not by printing file contents. Unknown scope means no enrolment.
2. Obtain approvals for the interim local service identity/setup, bootstrap identities and each existing credential
   import (`change-credentials`). Server provisioning/cost and remote migration come after the cloud-route experiment,
   not before the local broker. Upload to a remote store is a move of existing secret material, not routine
   `use-credentials`; any applicable external-transfer class also applies.
3. A trusted importer running outside task control reads only the approved source and writes directly to the selected
   native store, or streams over authenticated TLS directly to OpenBao at server cutover. Disable tracing, transcripts
   and value-bearing errors; return only the new alias/version.
   An encrypted import is still subject to approval. No task tool gets the plaintext, and no secret is committed.
4. Enrol one test-scoped API credential locally first; add a test SSH identity after its adapter is proven. Both need
   explicit thread/repository/operation grants. The first cloud-route experiment still uses fake credentials only.
   Verify positive and negative use, audit correlation, outage behaviour and revocation using disposable test keys.
   Enable local callers first, then a proven cloud adapter; leave unsupported clouds denied.
5. Switch approved consumers to aliases one by one. Keep legacy sources protected during an agreed rollback period;
   disable broker access before reverting an individual consumer. Rollback needs approval if it moves/changes
   credentials; it must not silently restore a revoked version or expose values to a task.
6. After successful use and recovery validation, ask the user to approve provider rotation and legacy-file removal,
   including any old environment secrets and backup copies. Confirm all consumers switched first. Keep an audit
   tombstone and provider-revocation evidence, never the removed value. Do not delete unrelated keys/configuration.

Existing subscription sign-ins need not all be moved into KV. Some are non-exportable or tied to a CLI's refresh
protocol. Enrol a constrained authentication adapter, if supported, and otherwise leave them outside this migration;
never copy a whole home directory. “One store” means one catalog and authority for the enrolled workload credentials,
not a claim that every provider's identity machinery can be replaced.

## Implementation acceptance checks

These checks are requirements for later implementation; this document has not run credentialed commands or a spike.

- A test API/SSH operation succeeds locally and from one supported cloud run; the fake secret never appears in the
  task's context, env, files, process inspection, tool output, logs, handover or repository. Test encoded/reflected
  responses, verbose errors, malicious executable/config replacement and redirect/SSRF attempts.
- Other threads/repos/tenants, edited remotes, expired runs, forged session IDs, scope edits, stale revisions and
  replayed requests fail. Ending/stopping a cloud watcher revokes access even if the provider session still runs.
- All three policy classes and each policy mode match the live policy. Creation/rotation/import and production or
  spending via a harmless-looking wrapper cannot bypass approval. Parallel requests cannot reuse a per-step approval
  or overspend the budget; engine handover does not carry grants or tokens.
- Store, identity, policy and audit outages refuse new use; no fallback reads occur. Crash after dispatch recovers an
  uncertain result without repeating a mutation. Lost audit completion remains visibly unresolved.
- Rotation overlap, partial provider revocation, lease expiry and isolated restore work as specified. A revoked key
  cannot return after restoring an old snapshot. Unseal material is absent from the service snapshot and all runs.
- Remote-board roles, page-only actions, signatures and local verification remain unchanged and do not need the vault.
- The interim local broker needs no OpenBao/server and refuses cloud/production use. Native-store protection under
  its separate identity and local audit survive restart; the task cannot read them. Backend cutover preserves aliases,
  scope and audit continuity, invalidates old grants and never enables both copies or automatic fallback.
- The named Claude cloud broker-echo experiment records each capability gate independently. Unsupported identity or
  secret delivery leaves cloud credential use disabled; a different provider's success is not substituted for it.

The first slice is the local catalog, policy-bound protocol and fake HTTP adapter; then the isolated interim native
backend, named fake cloud-route experiment and approved central-service cutover, with SSH and real cloud credentials
enabled only after their acceptance gates. Generic secret export, arbitrary secret-bearing shell commands and
unattended rotation are outside the design. Shipping only a vault or adding prompt instructions would not satisfy
these acceptance checks.

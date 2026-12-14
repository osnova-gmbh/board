# Drive five or more VPS boards from one master

**Deferred.** Keep `board/remote.py` (#427, `cbf3644`) unmerged until the pilot below passes. The [remote board design](../design/remote-boards.md) separates identity, transport and delivery. #427 supplied a listener. Durable retries and offline delivery still need implementation.

## Authority at each end

Register each target locally with a stable board ID, private endpoint and distinct manager key. The master shows last contact, state age and pending orders per target. Address threads by (board ID, thread ID). Each VPS owns its state and permissions. One unreachable VPS must never stall the rest.

| Driver | Authority on the target |
| --- | --- |
| Manager (master ORCH) | Read state, messages and history. Send, start and coordinate threads within ORCH authority. Escalate user decisions on that VPS. |
| Owner | Separately enrolled, attributed user relay. No remote permission-card clicks, standing approvals, settings, driver administration or acceptance as done. |
| Customer | Deny until explicit folder and thread grants, filtered reads and isolation tests exist. Requests convey no approval. |

Only the master’s authorized orchestration service may sign. Isolate keys from workers and prompts. Each target independently checks driver, role, route and resource. Never interpret remote answer text as authorization.

## Transport and delivery

- Keep the page local. Enable a separate loopback listener only by explicit configuration, behind a private encrypted tunnel. Allowlist `/remote/v1/*` operations, enforce body and rate limits, and reject cookies and local relay credentials as authentication.
- Verify `X-Board-Driver` HMAC-SHA256 over version, key ID, target, time, nonce, method, request path including query and body digest. Reject expired or revoked keys, pre-boot signatures, clock skew over two minutes and reused nonces. Support per-target rotation.
- Persist orders at the master before sending. Include immutable request ID, expiry, sequence and expected state revision. Send in order per target with bounded backoff and fresh signatures. Cancel unsent orders locally. Reject expired or conflicting orders on target and surface them for human review.
- Atomically persist the accepted action and receipt keyed by target, driver and request ID. Same payload returns the original receipt even after restart. Reject changed payloads under the same ID. Retain receipts for at least a day and beyond the retry window. Log ID, driver, role, key ID, operation and outcome on both boards.
- Start with direct delivery. For NAT, add an outbound pull mailbox carrying expiring signed orders. Re-sign fresh delivery attempts at the master after reconnect. The mailbox holds no signing keys.

**Pilot.** Start read-only, then enable one reversible hold on five test VPSs. Disconnect one, restart another after commit but before acknowledgement, and retry. Require exactly one effect per valid order, no stale effects, independent progress and matching logs. Reject wrong-target signatures, replay, revoked keys, agent calls and manager approvals.

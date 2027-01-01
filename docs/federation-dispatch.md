# Dispatching cloud work to peers

Enable master mode on the placing board and node mode on each receiver. Configure
each direct peer with its tailnet HTTPS URL, key ID and receipt verification key.
Keep private keys in the runtime credential store. Each receiver must trust the
placing board's signing key with the master or owner role. Direct loopback URLs
also work for local testing. The receiver chooses its own working directory.

The following writes require the signed-in board browser. Use a distinct
`request_id` for each intent (1–96 letters, digits, dots, underscores, colons or
hyphens). Repeat the same request after a timeout, including when using automatic
placement. A conflicting reuse returns 409. IDs apply across all peers.

| Method and path | Request |
| --- | --- |
| POST `/api/federation/dispatch` | `{"request_id":"job-1","text":"Check the build","peer":"auto"}` |
| POST `/api/federation/peers/{peer}/threads` | Same body without `peer` |
| GET `/api/federation/peers/{peer}/threads` | Read the local mirror |
| POST `/api/federation/peers/{peer}/threads/{thread}/steer` | `{"request_id":"job-1-follow","text":"Include lint"}` |
| POST `/api/federation/peers/{peer}/threads/{thread}/cancel` | `{"request_id":"job-1-stop"}` |

Dispatch also accepts `title` and `engine`. Automatic placement requires a
successful mirror poll and considers peer health, capacity, quota pressure,
active work and pending deliveries. An explicit peer can queue while offline.

HTTP 202 confirms local outbox acceptance. The response includes `board`,
`thread`, `delivery_id` and the current `outcome`. Repeat the request to check
delivery. An `acked` dispatch means the peer committed the thread and first
message. Its normal queue sweep starts cloud work. The fleet and per-peer
thread views report mirrored status, queue, run, stop and PR information.

Only the original placing principal may steer or cancel its cloud thread.
Steering goes into a compatible live runner or stays queued. Remote messages
carry no user consent. Cancel and its alias `force-stop` use the board's forced
stop and hold, preserving history. A local run still requires local approval.

# Direct federation Master failover prototype

Run two hybrid boards with the same logical board_id and response signing
identity. Give each a unique candidate_id matching its outbound key_id.
Nodes trust both candidate keys and both candidates trust the same nodes.
Configure lease_db on every participant pointing at one durable SQLite
file on a trusted volume supporting cross-process SQLite locks and synced
clocks. Use one process per candidate. Never reset or copy the authority
while the fleet is running.

On a node configure the usual direct peer named master with its verification
key and set federation.master_urls to a list of objects with id (candidate_id)
and url (direct origin). Each request resolves the active URL before signing.
Nodes normally serve inbound pulls. Both candidates keep mirrors warm.

Every second or faster each candidate attempts a zero-wait immediate
transaction. First acquisition wins for six seconds. Only the incumbent
renews. After expiry the next acquisition increments the durable epoch,
including when the same candidate returns. No automatic preemption.
The outbox checks ownership before delivery and signs the epoch into
commands. A node admits commands only from the current key and epoch.
Contention or authority loss causes retries. Fencing is at admission,
so already admitted work may finish after promotion.

This covers direct remote commands. Keep gateway control disabled.
The authority is a single availability dependency. Local queues and UI
sessions are independent. Pending work on a failed disk needs recovery.

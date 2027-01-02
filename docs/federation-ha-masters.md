# Direct federation Master failover prototype

For outbound command failover, set either board to master mode. Each can
keep its own board_id (for example board-1-1 and board-1-2). Use a distinct
signing key per candidate, consistent across its peers. The lease uses
that outbound key_id by default. An explicit candidate_id must match it.
Nodes trust both candidate keys and both candidates trust the same nodes.
On a node, list both candidate keys in trusted_keys under one issuer_board
(the logical master name, for example board-1): steer and cancel only
accept the principal that placed the thread, so after a failover the new
leader controls the threads the old one placed. A node with lease_db
refuses master keys under different issuers.
Configure lease_db on every participant pointing at one durable SQLite
file on a trusted volume supporting cross-process SQLite locks and synced
clocks. Use one process per candidate. Never reset or copy the authority
while the fleet is running.

For node reads routed to the active master, run both candidates as hybrid
boards with the same logical board_id and response signing identity.
Set federation.master_peer_id on the node to that configured direct peer
(default master). Set federation.master_urls to a list of objects with
id (candidate key_id) and url (direct origin). Each request resolves the
active URL before signing and verifies the same logical peer identity.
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

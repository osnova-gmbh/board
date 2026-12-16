# Thread history

Chat and screens read `GET /api/history?thread=T540&limit=40`. The response contains `thread`, `messages`, `permissions`, and `next`. Messages retain their full text and answer, newest first. `limit` is clamped to 1–100. Pass the opaque `next` value back as `before` to fetch older messages; `next: null` marks the end. Unknown threads return 404; malformed cursors return 400.

The cursor is an exclusive timestamp and message ID boundary. New arrivals above that boundary do not shift subsequent pages. Both layouts merge pages by ID and overlay live updates. Chat expands upward while screens display the same records newest first beneath the current card.

Sources are live board messages, cleaned history in `BOARD_DATA/archive/*.json`, T521's list files beside state.json in `archive-messages/*.json`, and Claude JSONL sessions for the current ccid and oldCcids (including IDs recorded in cleaned archives). Live board records supersede archived copies. Session UUIDs identify conversation-only turns; mirrored board prompts and replies are omitted. Tool results, sidechains, metadata and system reminders are not chat messages. Disk reads happen outside the state lock.

The T521 archive loader is absent from current main after the clean-main recovery. This reader supports its archive file format without restoring T521's state-saving implementation.

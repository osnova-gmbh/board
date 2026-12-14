# One orchestrator chat across two windows

Let someone dictate to ORCH while reading a thread on another screen. Keep the existing docked view as the default. Detaching moves the composer, draft and conversation to one always-on-top window (Document Picture-in-Picture where supported, otherwise a popup). The main board keeps navigation and full-width screens. Selecting ORCH focuses the floating chat.

## Where the views diverged

PR #332 added `/panel` and a window heartbeat in `static/detach.js`. #405 hid the dock and restored it on close. #439 expanded screens into the freed space. Layout and presence could agree while conversation context disagreed.

In #439 (`544bc19`), `static/board.js` derived context from local selection and view. `lookSend` waited 400 ms before posting to `/api/looking`. Closing the reading pane could simply return from `lookFollow` without clearing context or cancelling the timer. `board/looking.py` kept one board-wide value for the live feed. Switch from A to B and immediately say “fix this” and the panel could still send A. Another tab or a late POST could also overwrite B.

## Rebuild contract

1. Pair the windows by authenticated session and random pair ID. Keep one server-owned record per pair with a generation, composer owner, draft revision and nullable reading context (thread, chat or screen, sequence). Keep messages and run status in the normal board feed. Window focus and scroll stay local.
2. Transfer composer ownership only after the new window acknowledges a snapshot. Fence old owners by generation. On blocked popup retain the dock. On close, reload or heartbeat loss reconcile ownership and recover the last saved draft before enabling input. Use browser broadcasts only to accelerate focus and navigation.
3. Main publishes selection or explicit clear immediately, including on pane close. Reject older sequences. On a feed gap request a snapshot. Show the referenced thread above the composer with a one-send opt-out. At send, confirm the current sequence with main and validate it on the server. If stale or disconnected, preserve the draft and offer resend after refresh or send without context.
4. Save the confirmed thread and title with the message, leaving typed words intact. Deduplicate retries by message ID. Docking must preserve the main reading position.

**Release test.** Exercise chat and screens, rapid A → B → close, reordered updates, two board tabs, popup denial, reload and abrupt close mid-draft. Assert one writable composer, one message, the displayed target or explicit omission, and no empty panel space.

# Two independent follow-up PRs

## PR A — Acknowledge queued messages promptly

#345 (`82ecc2d`, `board/web.py`) recorded 1–8 second waits with 12 MB of state. It pushed the changed thread immediately and moved ORCH notification and run startup into `_after_send`. Port the backend behavior only. Exclude client outbox UI, `#out-ind`, `#undo-bar` and `send-log`.

1. Keep caller checks, validation, refusals and queue admission synchronous in `/api/send`. Assign a stable message ID and deduplicate retries with the same request ID. Persist a small recoverable queue entry before acknowledging. A write failure must return an error.
2. Publish the changed thread to open pages and return its message ID and queue status. Acceptance means queued. Do not wait for prompt construction, process launch or a full state rewrite.
3. Serialize startup per thread, rechecking active runs and ORCH intake eligibility. Preserve FIFO order and notify ORCH of user answers once. Coalesce full-state writes, flush on shutdown and recover unstarted entries on restart. Log startup errors and let the queue sweep retry safely.

**Acceptance.** Block launcher and snapshot writer independently. The reply and live update must arrive before either is released. Two rapid sends produce two ordered messages and one active run. Restart after acknowledgement loses none. Verify immediate refusal, retry deduplication and unchanged unrelated threads.

## PR B — Open files cited in answers

#434 (`c56498c`, `board/filelinks.py`) addressed a phone reader seeing a document path as plain code. Keep this PR independent of card titles and send behavior.

- Detect paths in agent prose and inline code, including Windows paths and optional `:line`. Preserve existing links and fenced code. Batch up to 200 candidates through `POST /api/files/check`. Leave unresolved text readable.
- On tap use `GET /api/file` with thread and path. Authenticate the page and recheck thread access and file policy on both routes. Resolve within the thread’s working folder first, then its known repositories on up to three newest thread-owned branches, then main. Show source and revision. Never accept arbitrary repository URLs.
- Check requested and canonical paths, including symlinks. Deny traversal, outside roots, board data, credentials, secret files and VCS internals before returning even existence. Never fall through to a remote lookup on a policy denial.
- Open a read-only in-board viewer at the requested line. Escape text, sanitize Markdown, disable active content and external embeds, reject binaries and mark truncation at 1 MiB. Closing restores focus and scroll.

**Acceptance.** Test desktop and phone with local and branch-only documents, line anchors, missing files, offline GitHub and hostile Markdown. Verify cross-thread requests, encoded traversal and a symlink swapped after discovery disclose nothing.

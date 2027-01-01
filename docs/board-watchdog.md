# Board split daemons

Phase 1B provides the launcher and unit templates. Wait for the supervisor
and watchdog entry points, notification support and server split flag before
enabling them. The existing single-process installation remains the default.

With `BOARD_SPLIT_DAEMONS=1`, board-server (currently `board.service`) serves
requests and hands monitoring to numbered `board-watchdog@N` shards.
Each shard follows agent logs and checkpoints the byte offset after handling
complete lines. On takeover, resume from that offset and verify PID plus OS
start time on the same host and boot. Increase the read budget if one record
exceeds it. The separate board-supervisor observes shard health.

## Recovery contract

The design carries these lessons from `osnova-gmbh/watchdog` into Board:

- Use monotonic fencing tokens on lease changes. Reject writes from a stale
  shard even if it wakes up after a long pause.
- Commit progress and a transactional outbox entry together. Use semantic
  idempotency keys so replaying the same action has one effect.
- Default to observe-only. Group repeated incidents by root-cause fingerprint.
  Unchanged heartbeats require zero LLM calls.
- Reuse SQLite WAL and injectable clocks for deterministic lease tests.
  This avoids Postgres, pg-boss and a two-container deployment.

The anti-Foundation invariant is **`telemetry_degraded != process_dead`**.
Missing logs, stale heartbeats and inaccessible process metadata warrant
investigation. Never cancel or relaunch on that evidence alone. A reused PID
belongs to another process. Supply the recorded start time for cancellation.

Linux prefers a separate user systemd scope. Confirm the agent cgroup in
`/proc/PID/cgroup` and ensure the service account has a persistent user bus.
Without one, setsid isolates the session and process group only. Keep
`KillMode=process` on both launchers because a whole-cgroup kill can still
reach these agents. Windows requests job breakaway. A restrictive enclosing
job can retain control after the process-group fallback. Neither fallback
guarantees survival of forced cgroup or job teardown.

## Install and roll back

1. Confirm the board account and installed package work with the virtualenv's
   isolated Python (`-I`). Check both daemon modules are installed and support
   systemd readiness and watchdog notifications.
2. Replace `@BOARD_HOME@` in the three templates under `deploy/linux/daemons/`
   with the absolute Board home and install them in `/etc/systemd/system/`.
   Check `/etc/board/board.env` for conflicting overrides. Set
   `BOARD_SPLIT_DAEMONS=1` there and keep `BOARD_SUPERVISOR_MODE=observe`.
3. Run `systemctl daemon-reload`, restart `board.service`, then run
   `systemctl enable --now board.target`. The server is managed separately.
   Check `systemctl status board-supervisor board-watchdog@1 board-watchdog@2`
   and their journals. A running target alone does not establish readiness.
4. To roll back, run `systemctl disable --now board.target`. Both shards and
   the supervisor stop through `PartOf=`. Set `BOARD_SPLIT_DAEMONS=0` in the
   server environment, restart `board.service` and verify single-process
   monitoring resumes without duplicating live agents.

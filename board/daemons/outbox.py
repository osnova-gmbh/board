"""Durable at-least-once delivery with fenced acknowledgements."""
from dataclasses import dataclass
import json
from typing import Any

from board.db import SqliteBoardStore
from .leases import clock_ms


@dataclass(frozen=True)
class Command:
    id: int
    kind: str
    target_role: str
    thread_id: str
    run_id: str
    payload_json: str
    dedupe_key: str | None
    claimed_by: str
    claim_epoch: int
    lease_until: int
    attempts: int
    max_attempts: int
    status: str
    last_error: str
    created_at: int
    updated_at: int


def enqueue_command(store: SqliteBoardStore, kind: str, target_role: str, payload: Any, *, thread_id: str = "",
                    run_id: str = "", dedupe_key: str | None = None, max_attempts: int = 8,
                    now_ms: int | None = None) -> tuple[int, bool]:
    with store._transaction() as con:
        if dedupe_key is not None:
            row = con.execute("SELECT id FROM commands_outbox WHERE dedupe_key=?", (dedupe_key,)).fetchone()
            if row:
                return row[0], False
        now = clock_ms(now_ms)
        row = con.execute("""INSERT INTO commands_outbox
            (kind,target_role,payload_json,thread_id,run_id,dedupe_key,max_attempts,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?) RETURNING id""",
            (kind, target_role, json.dumps(payload, sort_keys=True), thread_id, run_id, dedupe_key, max_attempts, now, now)).fetchone()
        return row[0], True


def claim_commands(store: SqliteBoardStore, target_role: str, worker_id: str, *, limit: int = 10,
                   lease_ms: int = 30_000, now_ms: int | None = None) -> list[Command]:
    if not worker_id or lease_ms <= 0 or limit < 0:
        raise ValueError("invalid command claim")
    with store._transaction() as con:
        now = clock_ms(now_ms)
        con.execute("""UPDATE commands_outbox SET status='dead_letter', claimed_by='', lease_until=0, updated_at=?,
            last_error=CASE WHEN last_error='' THEN 'attempt limit reached' ELSE last_error END
            WHERE target_role=? AND status IN ('pending','claimed') AND lease_until<=? AND attempts>=max_attempts""",
            (now, target_role, now))
        rows = con.execute("""UPDATE commands_outbox SET status='claimed', claimed_by=?, claim_epoch=claim_epoch+1,
            lease_until=?, attempts=attempts+1, updated_at=? WHERE id IN (
                SELECT id FROM commands_outbox WHERE target_role=? AND status IN ('pending','claimed') AND lease_until<=?
                ORDER BY id LIMIT ?) RETURNING *""", (worker_id, now + lease_ms, now, target_role, now, limit))
        return sorted((Command(*row) for row in rows), key=lambda cmd: cmd.id)


def ack_command(store: SqliteBoardStore, cmd_id: int, worker_id: str, claim_epoch: int, *, now_ms: int | None = None) -> bool:
    with store._transaction() as con:
        now = clock_ms(now_ms)
        return bool(con.execute("""UPDATE commands_outbox SET status='done', lease_until=0, updated_at=?
            WHERE id=? AND status='claimed' AND claimed_by=? AND claim_epoch=? AND lease_until>?""",
            (now, cmd_id, worker_id, claim_epoch, now)).rowcount)


def nack_command(store: SqliteBoardStore, cmd_id: int, worker_id: str, claim_epoch: int, error: str, *,
                 retry_delay_ms: int = 0, now_ms: int | None = None) -> str:
    with store._transaction() as con:
        now = clock_ms(now_ms)
        row = con.execute("""UPDATE commands_outbox SET
            status=CASE WHEN attempts>=max_attempts THEN 'dead_letter' ELSE 'pending' END,
            claimed_by='', lease_until=CASE WHEN attempts>=max_attempts THEN 0 ELSE ? END, last_error=?, updated_at=?
            WHERE id=? AND status='claimed' AND claimed_by=? AND claim_epoch=? AND lease_until>? RETURNING status""",
            (now + max(0, retry_delay_ms), error, now, cmd_id, worker_id, claim_epoch, now)).fetchone()
        return row[0] if row else "stale_claim"


def get_command(store: SqliteBoardStore, cmd_id: int) -> Command | None:
    with store._connection() as con:
        row = con.execute("SELECT * FROM commands_outbox WHERE id=?", (cmd_id,)).fetchone()
        return Command(*row) if row else None


def list_commands(store: SqliteBoardStore, *, target_role: str | None = None, status: str | None = None,
                  limit: int = 100) -> list[Command]:
    with store._connection() as con:
        return [Command(*r) for r in con.execute("""SELECT * FROM commands_outbox
            WHERE (? IS NULL OR target_role=?) AND (? IS NULL OR status=?) ORDER BY id LIMIT ?""",
            (target_role, target_role, status, status, limit))]

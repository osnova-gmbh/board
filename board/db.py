"""Portable persistence contract and the local SQLite implementation.

Bodies retain every legacy field; projected columns are indexes, never a lossy schema.
Connections live for one operation so Windows never needs to replace an open database.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Protocol
import uuid


def canonical(value: Any) -> str:
    """Deterministic JSON for Board's JSON-only envelopes (not arbitrary RFC 8785 numbers)."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def utc_stamp(value: Any = None) -> str:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else datetime.now(UTC)
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC).isoformat().replace("+00:00", "Z")
    except ValueError:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class RevisionConflict(Exception):
    status = 409


class IdempotencyConflict(Exception):
    status = 409
    code = "idempotency_conflict"


class CapacityError(Exception):
    def __init__(self, sender: bool):
        self.status = 429 if sender else 503
        self.code = "backend_overloaded" if sender else "capacity_unavailable"
        super().__init__(self.code)


class FinishedMessageConflict(ValueError):
    """A snapshot tried to replace content already committed as finished history."""

    def __init__(
        self,
        message: str,
        *,
        row_id: str = "",
        message_id: str = "",
        thread_id: str = "",
        fields: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.row_id = row_id
        self.message_id = message_id
        self.thread_id = thread_id
        self.fields = fields


# These are updated after completion by summaries, live cleanup and retry/drop.
# They live in a separate projection so the finished message row stays unchanged.
MESSAGE_VIEW_FIELDS = frozenset({"title", "subtitle", "summary", "summarizing", "summaryError",
                                 "buttons", "live", "retried", "dropped", "now", "notifyOrch",
                                 "ownershipChecked", "mergeAsked"})


def message_content(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in MESSAGE_VIEW_FIELDS}


def message_finished(item: dict[str, Any]) -> bool:
    return item.get("state") in ("answered", "failed", "deleted") or (
        item.get("state") == "stopped" and bool(item.get("answeredAt")))


class BoardStore(Protocol):
    def read_state(self) -> dict[str, Any] | None: ...
    def write_state(self, state: dict[str, Any]) -> None: ...
    def get_thread(self, thread_id: str) -> tuple[dict[str, Any], int] | None: ...
    def put_thread(self, thread_id: str, body: dict[str, Any], expected_rev: int) -> int: ...
    def reserve(self, scope: str, principal_id: str, op: str, key: str, envelope: dict[str, Any],
                sender_limit: int, global_limit: int) -> int | dict[str, Any]: ...
    def enqueue(self, seq: int, entry: dict[str, Any], receipt: dict[str, Any]) -> None: ...
    def finish(self, seq: int, receipt: dict[str, Any] | None) -> None: ...
    def recover_queue(self) -> list[dict[str, Any]]: ...
    def recover_reservations(self) -> None: ...
    def event(self, thread: str, principal: str, kind: str, correlation: str, cause: str,
              ext: dict[str, Any], effective: str | None = None) -> dict[str, Any]: ...
    def accept(self, scope: str, principal_id: str, op: str, key: str,
               envelope: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]: ...


def verify_parity(store: BoardStore, state: dict[str, Any]) -> None:
    if store.read_state() != state:
        raise ValueError("BoardStore export differs from source state")


def import_json(store: BoardStore, source: Path) -> None:
    state = json.loads(source.read_text(encoding="utf-8"))
    if isinstance(state, dict) and state.get("boardStore") == "sqlite-v1":
        raise ValueError("Cannot import compact sqlite-v1 cache; use a full BoardStore export")
    store.write_state(state)
    verify_parity(store, state)


def export_json(store: BoardStore, target: Path) -> None:
    state = store.read_state()
    if state is None:
        raise ValueError("BoardStore is empty")
    # Escape all code units, including legacy lone surrogates accepted by JSON.
    encoded = json.dumps(state, ensure_ascii=True)
    # Publish only a complete export; a failed write must preserve its predecessor.
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=target.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)



class _SnapshotReplaced(Exception):
    """A full import replaced the incremental writer's baseline."""


class SnapshotRows(list):
    """Detached list with a stable Phase 1 key per position, including duplicate ids.

    Track dirty positions against one generation without retaining old snapshots.
    Rebuild keys on structural edits or when a concurrent writer won the race.
    """

    def __init__(self, rows, prior=None, dirty=None):
        super().__init__(rows)
        self.token = object()
        self.base = getattr(prior, "token", None)
        self.dirty = dirty
        self.keys: list[tuple[str, int]] = []
        self.counts: dict[str, int] = {}

    @staticmethod
    def identity(item):
        return str(item["id"]) if item.get("id") is not None else canonical(item)

    def prepare(self, prior):
        if (prior is not None and self.base is prior.token and len(self) >= len(prior)
                and all(i >= len(prior) or self.identity(self[i]) == prior.keys[i][0] for i in self.dirty)):
            if len(self) == len(prior):
                self.keys, self.counts = prior.keys, prior.counts
                return self.dirty, ()
            self.keys, self.counts = prior.keys.copy(), prior.counts.copy()
            positions = self.dirty
        else:
            positions = range(len(self))
            self.keys, self.counts = [], {}
        for i in range(len(self.keys), len(self)):
            identity = self.identity(self[i])
            occurrence = self.counts.get(identity, 0)
            self.counts[identity] = occurrence + 1
            self.keys.append((identity, occurrence))
        removed = set(prior.keys) - set(self.keys) if prior is not None and positions is not self.dirty else ()
        return positions, removed


class SqliteBoardStore:
    """All SQL, connection setup and migrations stay inside this adapter.

    Snapshot writes are serialized with BEGIN IMMEDIATE. Explicit CAS is available
    for independent clients; the legacy application still has one serialized writer.
    No process-wide connection, checkpoint-on-replace, or governance triggers.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as con:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise ValueError(f"Unsupported Board database schema {version}")
            if version == 0:
                con.execute("BEGIN IMMEDIATE")
                if con.execute("PRAGMA user_version").fetchone()[0] == 0:
                    schema = '''
                    CREATE TABLE IF NOT EXISTS threads (
                        id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT,
                        owner_principal_id TEXT, body_json TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS messages (
                        id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                        state TEXT, created_at TEXT, body_json TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS messages_thread_seq ON messages(thread_id, seq);
                    CREATE TABLE IF NOT EXISTS permissions (
                        id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                        state TEXT, created_at TEXT, body_json TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS kv (
                        key TEXT PRIMARY KEY, rev INTEGER NOT NULL, updated_at TEXT, value_json TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS principals (
                        principal_id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                        kind TEXT, role TEXT, status TEXT, meta_json TEXT, revoked_at TEXT, UNIQUE(issuer, subject));
                    CREATE TABLE IF NOT EXISTS capability_grants (
                        grant_id TEXT PRIMARY KEY, principal_id TEXT REFERENCES principals(principal_id),
                        capability TEXT, scope_json TEXT, revoked_at TEXT);
                    CREATE TABLE IF NOT EXISTS inbox (
                        seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, principal_id TEXT NOT NULL, op TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, expires_at TEXT, retain_until TEXT,
                        state TEXT NOT NULL, envelope_json TEXT NOT NULL, receipt_json TEXT NOT NULL, created_at TEXT,
                        UNIQUE(scope, principal_id, op, idempotency_key));
                    CREATE TABLE IF NOT EXISTS outbox (
                        delivery_id TEXT PRIMARY KEY, target_board TEXT, thread_id TEXT, request_id TEXT,
                        expected_rev INTEGER, intent_sha256 TEXT, envelope_json TEXT, outcome TEXT,
                        attempts INTEGER, next_attempt_at TEXT, expires_at TEXT, receipt_json TEXT, updated_at TEXT);
                    CREATE TABLE IF NOT EXISTS changes (
                        seq INTEGER PRIMARY KEY, thread_id TEXT, rev INTEGER, kind TEXT, summary_json TEXT, created_at TEXT);
                    CREATE TABLE IF NOT EXISTS remote_threads (
                        board_id TEXT, thread_id TEXT, rev INTEGER, status TEXT, title TEXT, needs TEXT,
                        waiting_cards INTEGER, spend_usd REAL, last_seq INTEGER, updated_at TEXT, summary_json TEXT,
                        PRIMARY KEY(board_id, thread_id));
                    CREATE TABLE IF NOT EXISTS audit_events (
                        seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE, thread_id TEXT, actor_principal_id TEXT,
                        effective_principal_id TEXT, correlation_id TEXT, causation_id TEXT, kind TEXT,
                        payload_json TEXT, record_hash TEXT, created_at TEXT);
                    PRAGMA user_version=1;
                    '''
                    for statement in schema.split(";"):
                        if statement.strip():
                            con.execute(statement)
                con.commit()

            if version < 2:
                con.execute("BEGIN IMMEDIATE")
                # A concurrent opener may already have upgraded the database.
                if con.execute("PRAGMA user_version").fetchone()[0] == 1:
                    con.execute("ALTER TABLE inbox ADD COLUMN recovery_json TEXT")
                    con.execute("ALTER TABLE inbox ADD COLUMN message_id TEXT")
                    con.execute("CREATE INDEX inbox_pending ON inbox(state, principal_id)")
                    for table, guard in (("audit_events", ""), ("inbox", "WHEN OLD.state='settled'")):
                        for action in ("UPDATE", "DELETE"):
                            con.execute(f"""CREATE TRIGGER {table}_{action} BEFORE {action} ON {table}
                                {guard}
                                BEGIN SELECT RAISE(ABORT, 'immutable'); END""")
                    con.execute("PRAGMA user_version=2")
                con.commit()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            con = sqlite3.connect(self.path, timeout=5)
        except sqlite3.OperationalError as exc:
            raise OSError(str(exc)) from exc
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("PRAGMA busy_timeout=5000")
            con.execute("PRAGMA foreign_keys=ON")
            yield con
        except sqlite3.OperationalError as exc:
            raise OSError(str(exc)) from exc
        finally:
            con.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
                con.commit()
            except BaseException:
                con.rollback()
                raise

    def read_state(self) -> dict[str, Any] | None:
        with self._connection() as con:
            con.execute("BEGIN")
            marker = con.execute("SELECT value_json FROM kv WHERE key=?", ("@snapshot",)).fetchone()
            if marker is None:
                return None
            keys = json.loads(marker[0])
            state = {k.removeprefix("state:"): json.loads(v) for k, v in con.execute("SELECT key, value_json FROM kv WHERE key LIKE 'state:%'")}
            if "threads" in keys:
                state["threads"] = {k: json.loads(v) for k, v in con.execute("SELECT id, body_json FROM threads")}
            if "permissions" in keys:
                state["permissions"] = [json.loads(v) for (v,) in con.execute("SELECT body_json FROM permissions ORDER BY seq")]
            if "messages" in keys:
                bodies = {rid: (seq, json.loads(body)) for rid, seq, body in con.execute("SELECT id, seq, body_json FROM messages")}
                # Phase 1 stored one projection for the entire history. New writes
                # only need overrides for finished rows that moved or changed view.
                legacy = con.execute("SELECT value_json FROM kv WHERE key='@message_views'").fetchone()
                if legacy:
                    projection = json.loads(legacy[0])
                    for seq, rid in enumerate(projection["order"]):
                        bodies[rid] = seq, {**message_content(bodies[rid][1]), **projection["metadata"][rid]}
                for key, value in con.execute("SELECT key, value_json FROM kv WHERE key GLOB '@view:*'"):
                    rid = key.removeprefix("@view:")
                    seq, metadata = json.loads(value)
                    bodies[rid] = seq, {**message_content(bodies[rid][1]), **metadata}
                state["messages"] = [item for _, item in sorted(bodies.values(), key=lambda row: row[0])]
            return state

    def write_state(self, state: dict[str, Any]) -> None:
        self._write(state, None)

    def write_changes(self, state: dict[str, Any], previous: dict[str, Any] | None, writer: str) -> None:
        """For the single Board writer only. Unmodified rows share identity with the last committed snapshot."""
        try:
            self._write(state, previous, writer)
        except _SnapshotReplaced:
            self._write(state, None, writer)

    def _write(self, state, previous, writer=None):
        old = previous or {}
        threads = state.get("threads", {})
        before = old.get("threads", {})
        changed = {k: canonical(v) for k, v in threads.items() if v is not before.get(k)}
        values = {"state:" + k: canonical(v) for k, v in state.items()
                  if k not in ("threads", "messages", "permissions") and (k not in old or v is not old[k])}
        if previous is None or list(state) != list(old):
            values["@snapshot"] = canonical(list(state))
        if writer and previous is None:
            values["@writer"] = canonical(writer)
        obsolete = {"state:" + k for k in old.keys() - state.keys()}
        updates = []
        removed: list[tuple[str, str]] = []
        for table in ("messages", "permissions"):
            rows = state.get(table, [])
            prior = old.get(table, [])
            if rows is prior and threads.keys() == before.keys():
                continue
            if not isinstance(rows, SnapshotRows) or (previous is None and rows.keys):
                rows = SnapshotRows(rows)
            if not isinstance(prior, SnapshotRows):
                prior = SnapshotRows(prior)
                prior.prepare(None)
            deleted: Iterable[tuple[str, int]]
            if rows is prior:
                positions, deleted = range(len(rows)), ()
            else:
                positions, deleted = rows.prepare(prior)
                if threads.keys() != before.keys():
                    positions = range(len(rows))

            def row_id(key, table=table):
                return str(uuid.uuid5(uuid.NAMESPACE_URL, canonical([table, *key])))

            for seq in positions:
                item = rows[seq]
                tid = item.get("thread")
                if seq < len(prior) and prior[seq] is item and (tid in threads) == (tid in before):
                    continue
                updates.append((table, row_id(rows.keys[seq]), seq, item, tid if tid in threads else None, canonical(item)))
            removed.extend((table, row_id(key)) for key in deleted)
        with self._transaction() as con:
            if previous is not None and con.execute("SELECT value_json FROM kv WHERE key='@writer'").fetchone() != (canonical(writer),):
                raise _SnapshotReplaced
            if previous is None:
                # Imports and cold starts reconcile against arbitrary existing data.
                keep = {(table, rid) for table, rid, *_ in updates}
                for table in ("messages", "permissions"):
                    removed.extend((table, rid) for rid, in con.execute(f"SELECT id FROM {table}")  # noqa: S608
                                   if (table, rid) not in keep)
                before = dict.fromkeys(tid for tid, in con.execute("SELECT id FROM threads"))
            for tid, body in changed.items():
                self._put_thread(con, tid, body)
            for table, rid, seq, item, tid, body in updates:
                row = con.execute(f"SELECT seq, body_json, thread_id FROM {table} WHERE id=?", (rid,)).fetchone()  # noqa: S608
                if table == "messages" and row and message_finished(prior_item := json.loads(row[1])):
                    if canonical(message_content(prior_item)) != canonical(message_content(item)):
                        fields = sorted(k for k in (prior_item.keys() | item.keys()) - MESSAGE_VIEW_FIELDS
                                        if k not in prior_item or k not in item or canonical(prior_item[k]) != canonical(item[k]))
                        raise FinishedMessageConflict(
                            f"Finished message {item.get('id', rid)} cannot be changed: {', '.join(fields)}",
                            row_id=rid,
                            message_id=str(item.get("id", rid)),
                            thread_id=str(item.get("thread") or prior_item.get("thread") or ""),
                            fields=tuple(fields),
                        )
                    if row[:2] != (seq, body):
                        values["@view:" + rid] = canonical([seq, {k: v for k, v in item.items() if k in MESSAGE_VIEW_FIELDS}])
                    else:
                        obsolete.add("@view:" + rid)
                    continue
                if row == (seq, body, tid):
                    continue
                if table == "messages" and item.get("deliveryId"):
                    self._delivery(con, item)
                con.execute(f"INSERT INTO {table} (id, thread_id, seq, state, created_at, body_json) VALUES (?, ?, ?, ?, ?, ?) "  # noqa: S608
                            "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, seq=excluded.seq, state=excluded.state, "
                            "created_at=excluded.created_at, body_json=excluded.body_json",
                            (rid, tid, seq, item.get("state"), utc_stamp(item.get("at")), body))
            for table, rid in removed:
                con.execute(f"DELETE FROM {table} WHERE id=?", (rid,))  # noqa: S608
                if table == "messages":
                    obsolete.add("@view:" + rid)
            for tid in before.keys() - threads.keys():
                con.execute("UPDATE messages SET thread_id=NULL WHERE thread_id=?", (tid,))
                con.execute("UPDATE permissions SET thread_id=NULL WHERE thread_id=?", (tid,))
                con.execute("DELETE FROM threads WHERE id=?", (tid,))
            # A snapshot taken before admission must leave newer journal entries intact.
            pending = con.execute(
                    "SELECT seq,message_id,recovery_json,state FROM inbox WHERE state IN ('receiving','pending') AND message_id IS NOT NULL"
            ).fetchall()
            if pending:
                states = {str(m.get("id")): m.get("state") for m in state.get("messages", [])}
            for seq, mid, journal, phase in pending:
                if journal and mid not in states:
                    continue
                if phase == "pending" and states.get(mid) not in ("queued", "running", "pending", "steering", "steered", "intake", "held"):
                    con.execute("UPDATE inbox SET state='settled', recovery_json=NULL WHERE seq=?", (seq,))
                elif journal:
                    con.execute("UPDATE inbox SET recovery_json=NULL WHERE seq=?", (seq,))
            for key, value in values.items():
                con.execute("INSERT INTO kv (key, rev, updated_at, value_json) VALUES (?, 1, ?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET rev=kv.rev+1, updated_at=excluded.updated_at, value_json=excluded.value_json "
                            "WHERE kv.value_json<>excluded.value_json", (key, utc_stamp(), value))
            if previous is None:
                obsolete.update(k for k, in con.execute("SELECT key FROM kv") if k not in values)
            con.executemany("DELETE FROM kv WHERE key=?", ((k,) for k in obsolete))

    def _put_thread(self, con: sqlite3.Connection, tid: str, body: str) -> None:
        item = json.loads(body)
        con.execute("INSERT INTO threads (id, rev, status, updated_at, body_json) VALUES (?, 1, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET rev=threads.rev+1, status=excluded.status, "
                    "updated_at=excluded.updated_at, body_json=excluded.body_json WHERE threads.body_json<>excluded.body_json",
                    (tid, item.get("status"), utc_stamp(item.get("updatedAt") or item.get("updated")), body))

    def get_thread(self, thread_id: str) -> tuple[dict[str, Any], int] | None:
        with self._connection() as con:
            row = con.execute("SELECT body_json, rev FROM threads WHERE id=?", (thread_id,)).fetchone()
            return (json.loads(row[0]), row[1]) if row else None

    def read_message_row(self, row_id: str) -> dict[str, Any] | None:
        """Return the committed message body for one internal row id, or None."""
        with self._connection() as con:
            row = con.execute("SELECT body_json FROM messages WHERE id=?", (row_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def put_thread(self, thread_id: str, body: dict[str, Any], expected_rev: int) -> int:
        encoded = canonical(body)
        with self._transaction() as con:
            row = con.execute("SELECT rev FROM threads WHERE id=?", (thread_id,)).fetchone()
            if (row[0] if row else 0) != expected_rev:
                raise RevisionConflict(thread_id)
            if row:
                con.execute("UPDATE threads SET rev=rev+1, status=?, updated_at=?, body_json=? WHERE id=? AND rev=?",
                            (body.get("status"), utc_stamp(body.get("updatedAt") or body.get("updated")),
                             encoded, thread_id, expected_rev))
            else:
                self._put_thread(con, thread_id, encoded)
            return con.execute("SELECT rev FROM threads WHERE id=?", (thread_id,)).fetchone()[0]

    @staticmethod
    def _delivery(con, item):
        # The normal messages projection remains the only dispatcher. Record its state atomically.
        key = item["deliveryId"]
        envelope = canonical({k: item[k] for k in ("thread", "text", "attachments", "sendKey") if k in item})
        digest = hashlib.sha256(envelope.encode()).hexdigest()
        state = "waiting for remote turn" if item.get("remoteWait") and not item.get("dropped") else item["state"]
        con.execute("""INSERT INTO inbox(seq,scope,principal_id,op,idempotency_key,request_hash,state,envelope_json,receipt_json,created_at)
                       VALUES ((SELECT COALESCE(MAX(seq),0)+1 FROM inbox),'native',?,'deliver',?,?,?,?,?,?)
                       ON CONFLICT(scope,principal_id,op,idempotency_key) DO UPDATE SET state=excluded.state""",
                    (item["thread"], key, digest, state, envelope, canonical({"id": key}), utc_stamp(item.get("at"))))
        con.execute("""INSERT INTO outbox(delivery_id,target_board,thread_id,request_id,intent_sha256,envelope_json,outcome,updated_at)
                       VALUES (?,'subscription-cloud',?,?,?,?,?,?)
                       ON CONFLICT(delivery_id) DO UPDATE SET outcome=excluded.outcome,updated_at=excluded.updated_at
                       WHERE outbox.outcome != excluded.outcome""",
                    ("native:" + key, item["thread"], key, digest, envelope, state, utc_stamp()))

    def accept(self, scope: str, principal_id: str, op: str, key: str,
               envelope: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
        result = self._insert(scope, principal_id, op, key, envelope, receipt, 0, 0)
        return receipt if isinstance(result, int) else result

    def reserve(self, scope: str, principal_id: str, op: str, key: str, envelope: dict[str, Any],
                sender_limit: int, global_limit: int) -> int | dict[str, Any]:
        return self._insert(scope, principal_id, op, key, envelope, None, sender_limit, global_limit)

    def _insert(self, scope: str, principal_id: str, op: str, key: str, envelope: dict[str, Any],
                receipt: dict[str, Any] | None, sender_limit: int, global_limit: int) -> int | dict[str, Any]:
        encoded = canonical(envelope)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self._transaction() as con:
            row = con.execute("SELECT request_hash, receipt_json FROM inbox WHERE scope=? AND principal_id=? "
                              "AND op=? AND idempotency_key=?", (scope, principal_id, op, key)).fetchone()
            if row:
                if row[0] != digest:
                    raise IdempotencyConflict(key)
                if row[1] == "null":
                    raise CapacityError(False)  # admission still in flight
                return json.loads(row[1])
            if receipt is None:
                pending = "SELECT COUNT(*) FROM inbox WHERE state IN ('receiving','pending') AND op<>'deliver'"
                if con.execute(pending + " AND principal_id=?", (principal_id,)).fetchone()[0] >= sender_limit:
                    raise CapacityError(True)
                if con.execute(pending).fetchone()[0] >= global_limit:
                    raise CapacityError(False)
            seq = con.execute("SELECT COALESCE(MAX(seq), 0)+1 FROM inbox").fetchone()[0]
            con.execute("INSERT INTO inbox (seq, scope, principal_id, op, idempotency_key, request_hash, state, "
                        "envelope_json, receipt_json, created_at, retain_until, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (seq, scope, principal_id, op, key, digest, "receiving" if receipt is None else "settled",
                         encoded, canonical(receipt), utc_stamp(),
                         (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z"), envelope.get("expires_at") if isinstance(envelope.get("expires_at"), str) else None))
            return seq

    def enqueue(self, seq: int, entry: dict[str, Any], receipt: dict[str, Any]) -> None:
        with self._transaction() as con:
            if not con.execute("UPDATE inbox SET recovery_json=?, message_id=?, receipt_json=? WHERE seq=? AND state='receiving'",
                               (canonical(entry), entry["message"]["id"], canonical(receipt), seq)).rowcount:
                raise RevisionConflict(seq)

    def finish(self, seq: int, receipt: dict[str, Any] | None) -> None:
        with self._transaction() as con:
            if receipt is None:
                con.execute("DELETE FROM inbox WHERE seq=? AND state='receiving' AND message_id IS NULL", (seq,))
            else:
                con.execute("UPDATE inbox SET receipt_json=?, state=CASE WHEN message_id IS NULL THEN 'settled' ELSE 'pending' END "
                            "WHERE seq=? AND state='receiving'", (canonical(receipt), seq))

    def recover_reservations(self) -> None:
        """Only after claiming the server lock. Never redispatch an uncertain command."""
        with self._transaction() as con:
            con.execute("UPDATE inbox SET state='pending' WHERE state='receiving' AND message_id IS NOT NULL")
            con.execute("UPDATE inbox SET state='settled', receipt_json=? WHERE state='receiving'",
                        (canonical({"error": "outcome_unknown"}),))

    def recover_queue(self) -> list[dict[str, Any]]:
        with self._connection() as con:
            return [json.loads(r[0]) for r in con.execute(
                "SELECT recovery_json FROM inbox WHERE state IN ('receiving','pending') AND recovery_json IS NOT NULL ORDER BY seq")]

    def event(self, thread: str, principal: str, kind: str, correlation: str, cause: str,
              ext: dict[str, Any], effective: str | None = None) -> dict[str, Any]:
        event = dict(event_id=str(uuid.uuid4()), actor_principal_id=principal, effective_principal_id=effective or principal,
                     correlation_id=correlation, causation_id=cause, kind=kind, created_at=utc_stamp(), ext=ext)
        event["record_hash"] = hashlib.sha256(canonical(event).encode()).hexdigest()
        with self._transaction() as con:
            seq = con.execute("SELECT COALESCE(MAX(seq), 0)+1 FROM audit_events").fetchone()[0]
            con.execute("INSERT INTO audit_events (seq,event_id,thread_id,actor_principal_id,effective_principal_id,"
                        "correlation_id,causation_id,kind,payload_json,record_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (seq, event["event_id"], thread, principal, effective or principal, correlation, cause, kind,
                         canonical({"ext": ext}), event["record_hash"], event["created_at"]))
        return event

    @staticmethod
    @contextmanager
    def recovery_database(root: Path):
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(root / "pr-recovery.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS prs(
                repo TEXT, pr INTEGER, tid TEXT, branch TEXT, base TEXT, due REAL,
                attempts INTEGER DEFAULT 0, retry REAL DEFAULT 0, ejected TEXT DEFAULT '',
                reviewed TEXT DEFAULT '', escalated INTEGER DEFAULT 0, PRIMARY KEY(repo,pr))""")
            db.execute("CREATE INDEX IF NOT EXISTS schedule ON prs(due,repo,pr)")
            yield db

    @staticmethod
    def track_pr(root: Path, repo: str, pr: int, tid: str, branch: str, base: str) -> None:
        with SqliteBoardStore.recovery_database(root) as db:
            db.execute("INSERT OR IGNORE INTO prs(repo,pr,tid,branch,base,due) VALUES(?,?,?,?,?,0)",
                       (repo.lower(), pr, tid, branch, base))

    @staticmethod
    def repaired(root: Path, repo: str, pr: int, tid: str) -> bool:
        with SqliteBoardStore.recovery_database(root) as db:
            row = db.execute("SELECT attempts FROM prs WHERE repo=? AND pr=? AND tid=?", (repo.lower(), pr, tid)).fetchone()
            return bool(row and row["attempts"])

    @staticmethod
    def eject_pr(root: Path, repo: str, pr: int, tid: str, head: str) -> bool:
        with SqliteBoardStore.recovery_database(root) as db:
            return bool(db.execute("UPDATE prs SET due=0,ejected=? WHERE repo=? AND pr=? AND tid=?",
                                   (head, repo.lower(), pr, tid)).rowcount)

    @staticmethod
    def signal_prs(root: Path, repo: str, numbers: set[int], now: float) -> None:
        with SqliteBoardStore.recovery_database(root) as db:
            if numbers:
                db.executemany("UPDATE prs SET due=0 WHERE repo=? AND pr=?", ((repo, n) for n in numbers))
            else:
                db.execute("UPDATE prs SET due=? WHERE repo=? AND due>?", (now, repo, now))

    @staticmethod
    def claim_prs(root: Path, now: float, limit: int) -> list[dict[str, Any]]:
        with SqliteBoardStore.recovery_database(root) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM prs WHERE due<=? ORDER BY due,repo,pr LIMIT ?", (now, limit)).fetchall()
            db.executemany("UPDATE prs SET due=? WHERE repo=? AND pr=?", [(now+600, r["repo"], r["pr"]) for r in rows])
            return [dict(row) for row in rows]

    @staticmethod
    def finish_pr(root: Path, repo: str, pr: int) -> None:
        with SqliteBoardStore.recovery_database(root) as db:
            db.execute("DELETE FROM prs WHERE repo=? AND pr=?", (repo, pr))

    @staticmethod
    def reviewed_pr(root: Path, repo: str, pr: int, head: str) -> None:
        with SqliteBoardStore.recovery_database(root) as db:
            db.execute("UPDATE prs SET reviewed=? WHERE repo=? AND pr=?", (head, repo, pr))

    @staticmethod
    def escalate_pr(root: Path, repo: str, pr: int, tid: str) -> bool:
        with SqliteBoardStore.recovery_database(root) as db:
            return bool(db.execute("UPDATE prs SET escalated=1 WHERE repo=? AND pr=? AND tid=? AND escalated=0",
                                   (repo, pr, tid)).rowcount)

    @staticmethod
    def reserve_repair(root: Path, repo: str, pr: int, attempt: int, retry: float, head: str) -> None:
        with SqliteBoardStore.recovery_database(root) as db:
            changed = db.execute("UPDATE prs SET attempts=?,retry=?,ejected=CASE WHEN ejected=? THEN '' ELSE ejected END,reviewed='' "
                                 "WHERE repo=? AND pr=? AND attempts=? AND escalated=0", (attempt, retry, head, repo, pr, attempt-1))
            if not changed.rowcount:
                raise IdempotencyConflict(f"PR repair changed: {repo}#{pr}")

    @staticmethod
    def _verify_cloud_receipt_fence(con: sqlite3.Connection, fence_path: Path) -> None:
        if not fence_path.exists():
            return
        try:
            expected = json.loads(fence_path.read_text(encoding="utf-8"))["identity"]
            found = con.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
            if not expected or not found or found[0] != expected:
                raise ValueError("identity mismatch")
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise sqlite3.DatabaseError("cloud request replay index fence is invalid") from error

    @staticmethod
    def cloud_receipt_exists(db_path: Path, fence_path: Path, kind: str, key: str, *, uncertain: bool) -> bool:
        try:
            con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                SqliteBoardStore._verify_cloud_receipt_fence(con, fence_path)
                return con.execute("SELECT 1 FROM receipts WHERE kind=? AND key=?", (kind, key)).fetchone() is not None
            finally:
                con.close()
        except sqlite3.Error:
            return uncertain  # never forget replay protection on an unreadable index

    @staticmethod
    def open_cloud_receipt_index(
        db_path: Path,
        fence_path: Path,
        write_fence: Callable[[Path, dict[str, Any]], None],
    ) -> sqlite3.Connection:
        if fence_path.exists() and not db_path.exists():
            raise sqlite3.DatabaseError("cloud request replay index is missing; restore it before cleanup")
        con = sqlite3.connect(db_path, timeout=5)
        try:
            con.execute("PRAGMA synchronous=FULL")
            SqliteBoardStore._verify_cloud_receipt_fence(con, fence_path)
            con.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)")
            row = con.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
            identity = row[0] if row else uuid.uuid4().hex
            con.execute("INSERT OR IGNORE INTO metadata VALUES ('identity', ?)", (identity,))
            con.execute("CREATE TABLE IF NOT EXISTS receipts (kind TEXT, key TEXT, payload TEXT, PRIMARY KEY(kind,key))")
            con.commit()
            if not fence_path.exists():
                write_fence(fence_path, {"identity": identity})
            return con
        except Exception:
            con.close()
            raise

    @staticmethod
    def put_cloud_receipts(con: Any, rows: list[tuple[str, str, str]]) -> None:
        with con:
            for row in rows:
                con.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?)", row)


def main() -> None:
    """Offline migration tool: stop Board before importing; export is a consistent read."""
    import argparse

    parser = argparse.ArgumentParser(description="Import, export or verify a lossless Board snapshot")
    parser.add_argument("operation", choices=("import", "export", "verify"))
    parser.add_argument("database", type=Path)
    parser.add_argument("json_file", type=Path)
    args = parser.parse_args()
    repository: BoardStore = SqliteBoardStore(args.database)
    if args.operation == "import":
        import_json(repository, args.json_file)
    elif args.operation == "export":
        export_json(repository, args.json_file)
    else:
        verify_parity(repository, json.loads(args.json_file.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()

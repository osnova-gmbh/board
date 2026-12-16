"""Portable persistence contract and the local SQLite implementation.

Bodies retain every legacy field; projected columns are indexes, never a lossy schema.
Connections live for one operation so Windows never needs to replace an open database.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Protocol
import uuid


def _key_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_linked(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()) or bool(
            getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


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
            if version > 1:
                raise ValueError(f"Unsupported Board database schema {version}")
            if version == 0:
                con.executescript('''
                    BEGIN IMMEDIATE;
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
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL, thread_id TEXT, thread_key TEXT NOT NULL,
                        run_id TEXT, message_id TEXT, status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS runs_kind_thread ON runs(kind, thread_key);
                    CREATE INDEX IF NOT EXISTS runs_thread_run ON runs(thread_id, run_id);
                    CREATE INDEX IF NOT EXISTS runs_kind_status ON runs(kind, status);
                    PRAGMA user_version=1;
                    COMMIT;
                ''')
            elif con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone() is None:
                con.executescript('''
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL, thread_id TEXT, thread_key TEXT NOT NULL,
                        run_id TEXT, message_id TEXT, status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS runs_kind_thread ON runs(kind, thread_key);
                    CREATE INDEX IF NOT EXISTS runs_thread_run ON runs(thread_id, run_id);
                    CREATE INDEX IF NOT EXISTS runs_kind_status ON runs(kind, status);
                    COMMIT;
                ''')

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=5)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("PRAGMA busy_timeout=5000")
            con.execute("PRAGMA foreign_keys=ON")
            yield con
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
        """Durable receipt contract only; dispatch/mutation integration belongs to Phase 2."""
        encoded = canonical(envelope)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self._transaction() as con:
            row = con.execute("SELECT request_hash, receipt_json FROM inbox WHERE scope=? AND principal_id=? "
                              "AND op=? AND idempotency_key=?", (scope, principal_id, op, key)).fetchone()
            if row:
                if row[0] != digest:
                    raise IdempotencyConflict(key)
                return json.loads(row[1])
            seq = con.execute("SELECT COALESCE(MAX(seq), 0)+1 FROM inbox").fetchone()[0]
            con.execute("INSERT INTO inbox (seq, scope, principal_id, op, idempotency_key, request_hash, state, "
                        "envelope_json, receipt_json, created_at, retain_until, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (seq, scope, principal_id, op, key, digest, "settled", encoded, canonical(receipt), utc_stamp(),
                         (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z"), envelope.get("expires_at")))
            return receipt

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
    def _mtime_iso(path: Path) -> str:
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat().replace("+00:00", "Z")
        except OSError:
            return utc_stamp()

    def get_run_guard(self, thread_key: str) -> dict[str, Any] | None:
        with self._connection() as con:
            row = con.execute(
                "SELECT id, thread_id, run_id, message_id, status, version, updated_at, payload_json "
                "FROM runs WHERE id=?",
                ("guard:" + thread_key,),
            ).fetchone()
            if row is None:
                return None
            return {
                "id": row[0],
                "thread_id": row[1],
                "run_id": row[2],
                "message_id": row[3],
                "status": row[4],
                "version": row[5],
                "updated_at": row[6],
                "payload_json": row[7],
            }

    def get_run_guard_version(self, thread_key: str) -> str:
        digest = hashlib.sha256()
        with self._connection() as con:
            row = con.execute(
                "SELECT id, version, status, updated_at, payload_json FROM runs WHERE id=?",
                ("guard:" + thread_key,),
            ).fetchone()
        if row is not None:
            for part in row:
                digest.update(str(part).encode("utf-8"))
                digest.update(b"\x00")
        return digest.hexdigest()

    def claim_run_guard(self, thread_key: str, run_id: str, message_id: str, record: dict[str, Any]) -> None:
        guard_id = "guard:" + thread_key
        run_key = "run:" + thread_key + "-" + _key_hash(run_id) if run_id else ""
        msg_key = "message:" + thread_key + "-" + _key_hash(message_id) if message_id else ""
        encoded = canonical(record)
        stamp = utc_stamp(record.get("at"))
        with self._transaction() as con:
            if run_key and con.execute(
                "SELECT 1 FROM runs WHERE id=? AND status='released'", (run_key,)
            ).fetchone():
                raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
            if msg_key and con.execute("SELECT 1 FROM runs WHERE id=?", (msg_key,)).fetchone():
                raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
            try:
                con.execute(
                    "INSERT INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                    "VALUES (?, 'guard', ?, ?, ?, ?, ?, 1, ?, ?)",
                    (guard_id, str(record.get("thread") or ""), thread_key, run_id, message_id,
                     str(record.get("status") or "unknown"), stamp, encoded),
                )
            except sqlite3.IntegrityError as exc:
                raise FileExistsError("another run owns this thread") from exc

    def update_run_guard(self, thread_key: str, facts: dict[str, Any]) -> None:
        guard_id = "guard:" + thread_key
        with self._transaction() as con:
            row = con.execute("SELECT payload_json FROM runs WHERE id=?", (guard_id,)).fetchone()
            if row is None:
                raise FileNotFoundError(guard_id)
            record = json.loads(row[0])
            if not isinstance(record, dict):
                raise ValueError("guard payload is damaged")
            if "watcher_pid" in facts and "watcher_started" not in facts and facts["watcher_pid"] != record.get("watcher_pid"):
                record.pop("watcher_started", None)
            record.update(facts)
            con.execute(
                "UPDATE runs SET thread_id=?, run_id=?, message_id=?, status=?, version=version+1, "
                "updated_at=?, payload_json=? WHERE id=?",
                (str(record.get("thread") or ""), str(record.get("run") or ""), str(record.get("message") or ""),
                 str(record.get("status") or "unknown"), utc_stamp(), canonical(record), guard_id),
            )

    def reconcile_pre_receipt_run(self, thread_key: str, expected_run: str, turn_id: str, reconciled_at: str) -> bool:
        guard_id = "guard:" + thread_key
        run_key = "run:" + thread_key + "-" + _key_hash(expected_run)
        with self._transaction() as con:
            row = con.execute("SELECT payload_json FROM runs WHERE id=?", (guard_id,)).fetchone()
            if row is None:
                return True
            try:
                record = json.loads(row[0])
            except ValueError:
                return False
            if (not isinstance(record, dict) or record.get("run") != expected_run
                    or record.get("turn") or record.get("client_message")):
                return False
            audit = {
                **record, "status": "reconciled", "remote_status": "completed", "by": "observer",
                "at": reconciled_at, "released": {"run": expected_run, "reason": "pre-receipt-completed", "at": reconciled_at},
                "guard": record, **({"turn": turn_id} if turn_id else {}),
            }
            stamp = utc_stamp(reconciled_at)
            con.execute(
                "INSERT INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                "VALUES (?, 'abandoned', ?, ?, ?, ?, 'released', 1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, run_id=excluded.run_id, "
                "message_id=excluded.message_id, status='released', version=runs.version+1, "
                "updated_at=excluded.updated_at, payload_json=excluded.payload_json",
                (run_key, str(record.get("thread") or ""), thread_key, expected_run,
                 str(record.get("message") or ""), stamp, canonical(audit)),
            )
            con.execute("DELETE FROM runs WHERE id=?", (guard_id,))
            return True

    def complete_run_guard(self, thread_key: str, completed_at: str) -> dict[str, Any]:
        guard_id = "guard:" + thread_key
        with self._transaction() as con:
            row = con.execute("SELECT payload_json FROM runs WHERE id=?", (guard_id,)).fetchone()
            if row is None:
                raise FileNotFoundError(guard_id)
            record = json.loads(row[0])
            if not isinstance(record, dict):
                raise ValueError("guard payload is damaged")
            record["status"] = "completed"
            record.setdefault("at", completed_at)
            msg_id = str(record["message"])
            msg_key = "message:" + thread_key + "-" + _key_hash(msg_id)
            stamp = utc_stamp(record.get("at"))
            con.execute(
                "INSERT INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                "VALUES (?, 'message', ?, ?, ?, ?, 'completed', 1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, run_id=excluded.run_id, "
                "message_id=excluded.message_id, status=excluded.status, version=runs.version+1, "
                "updated_at=excluded.updated_at, payload_json=excluded.payload_json",
                (msg_key, str(record.get("thread") or ""), thread_key, str(record.get("run") or ""),
                 msg_id, stamp, canonical(record)),
            )
            con.execute("DELETE FROM runs WHERE id=?", (guard_id,))
            return record

    def stage_abandon_run(
        self,
        thread_key: str,
        expected_run: str,
        record: dict[str, Any],
        message_ids: Iterable[str],
        *,
        damaged: bool = False,
    ) -> None:
        guard_id = "guard:" + thread_key
        run_key = "run:" + thread_key + "-" + _key_hash(expected_run)
        stamp = utc_stamp(record.get("at"))
        with self._transaction() as con:
            staged = dict(record)
            if damaged:
                prior = con.execute("SELECT payload_json FROM runs WHERE id=?", (guard_id,)).fetchone()
                if prior and prior[0]:
                    staged["damaged_payload"] = prior[0]
            encoded = canonical(staged)
            tid = str(staged.get("thread") or "")
            msg_id = str(staged.get("message") or "")
            con.execute(
                "INSERT INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                "VALUES (?, 'guard', ?, ?, ?, ?, 'abandoned', 1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, run_id=excluded.run_id, "
                "message_id=excluded.message_id, status=excluded.status, version=runs.version+1, "
                "updated_at=excluded.updated_at, payload_json=excluded.payload_json",
                (guard_id, tid, thread_key, expected_run, msg_id, stamp, encoded),
            )
            con.execute(
                "INSERT INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                "VALUES (?, 'abandoned', ?, ?, ?, ?, 'abandoned', 1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, run_id=excluded.run_id, "
                "message_id=excluded.message_id, status=excluded.status, version=runs.version+1, "
                "updated_at=excluded.updated_at, payload_json=excluded.payload_json",
                (run_key, tid, thread_key, expected_run, msg_id, stamp, encoded),
            )
            for mid in message_ids:
                tombstone_id = "message:" + thread_key + "-" + _key_hash(mid)
                tombstone = canonical({
                    "thread": tid, "message": mid, "run": expected_run,
                    "provider": staged.get("provider", "codex"), "status": "abandoned", "at": staged.get("at", ""),
                })
                con.execute(
                    "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                    "VALUES (?, 'message', ?, ?, ?, ?, 'abandoned', 1, ?, ?)",
                    (tombstone_id, tid, thread_key, expected_run, mid, stamp, tombstone),
                )

    def finish_abandon_run(self, thread_key: str, expected_run: str, released_at: str) -> bool:
        guard_id = "guard:" + thread_key
        run_key = "run:" + thread_key + "-" + _key_hash(expected_run)
        with self._transaction() as con:
            guard_row = con.execute("SELECT payload_json FROM runs WHERE id=?", (guard_id,)).fetchone()
            audit_row = con.execute("SELECT payload_json FROM runs WHERE id=?", (run_key,)).fetchone()
            if guard_row is None or audit_row is None:
                return False
            try:
                guard_rec = json.loads(guard_row[0])
                audit_rec = json.loads(audit_row[0])
            except ValueError:
                return False
            if (not isinstance(guard_rec, dict) or not isinstance(audit_rec, dict)
                    or guard_rec.get("run") != expected_run or audit_rec.get("run") != expected_run
                    or audit_rec.get("by") != "user"):
                return False
            audit_rec["released"] = {"run": expected_run, "at": released_at}
            audit_rec["guard"] = guard_rec
            con.execute(
                "UPDATE runs SET status='released', version=version+1, updated_at=?, payload_json=? WHERE id=?",
                (utc_stamp(released_at), canonical(audit_rec), run_key),
            )
            con.execute("DELETE FROM runs WHERE id=?", (guard_id,))
            return True

    def retire_run_guard(self, thread_key: str, run_id: str, release_meta: dict[str, Any]) -> bool:
        guard_id = "guard:" + thread_key
        run_key = "run:" + thread_key + "-" + _key_hash(run_id)
        stamp = utc_stamp(release_meta.get("at"))
        with self._transaction() as con:
            guard_row = con.execute(
                "SELECT thread_id, run_id, message_id, payload_json FROM runs WHERE id=?", (guard_id,)
            ).fetchone()
            if guard_row is None:
                return False
            try:
                guard_rec = json.loads(guard_row[3])
                if not isinstance(guard_rec, dict):
                    guard_rec = {"raw": guard_row[3]}
            except ValueError:
                guard_rec = {"raw": guard_row[3]}
            audit_rec = {**guard_rec, "released": release_meta}
            con.execute(
                "INSERT INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                "VALUES (?, 'abandoned', ?, ?, ?, ?, 'released', 1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, run_id=excluded.run_id, "
                "message_id=excluded.message_id, status='released', version=runs.version+1, "
                "updated_at=excluded.updated_at, payload_json=excluded.payload_json",
                (run_key, str(guard_row[0] or ""), thread_key, run_id, str(guard_row[2] or ""),
                 stamp, canonical(audit_rec)),
            )
            con.execute("DELETE FROM runs WHERE id=?", (guard_id,))
            return True

    def run_message_seen(self, thread_key: str, message_id: str) -> bool:
        msg_key = "message:" + thread_key + "-" + _key_hash(message_id)
        with self._connection() as con:
            return con.execute("SELECT 1 FROM runs WHERE id=?", (msg_key,)).fetchone() is not None

    def run_is_retired(self, thread_key: str, run_id: str) -> bool:
        run_key = "run:" + thread_key + "-" + _key_hash(run_id)
        with self._connection() as con:
            return con.execute(
                "SELECT 1 FROM runs WHERE id=? AND status='released'", (run_key,)
            ).fetchone() is not None

    def get_abandoned_run(self, thread_key: str, run_id: str) -> dict[str, Any] | None:
        run_key = "run:" + thread_key + "-" + _key_hash(run_id)
        with self._connection() as con:
            row = con.execute(
                "SELECT status, version, updated_at, payload_json FROM runs WHERE id=?", (run_key,)
            ).fetchone()
            if row is None:
                return None
            return {"status": row[0], "version": row[1], "updated_at": row[2], "payload_json": row[3]}

    def compact_runs(self, cutoff_iso: str, batch: int = 500) -> int:
        count = 0
        with self._transaction() as con:
            msg_rows = con.execute(
                "SELECT id, thread_key, payload_json FROM runs "
                "WHERE kind='message' AND status IN ('completed', 'abandoned') AND updated_at<=? ORDER BY updated_at",
                (cutoff_iso,),
            ).fetchall()
            for rid, _tkey, raw in msg_rows:
                if count >= batch:
                    break
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(record, dict) or not record.get("thread") or not record.get("message"):
                    continue
                minimal = {k: record[k] for k in ("thread", "message", "run", "status", "at") if k in record}
                encoded = canonical(minimal)
                if encoded != raw:
                    con.execute("UPDATE runs SET payload_json=?, version=version+1 WHERE id=?", (encoded, rid))
                    count += 1
            run_rows = con.execute(
                "SELECT id, thread_key, payload_json FROM runs "
                "WHERE kind='abandoned' AND status='released' AND updated_at<=? ORDER BY updated_at",
                (cutoff_iso,),
            ).fetchall()
            for rid, tkey, raw in run_rows:
                if count >= batch:
                    break
                if con.execute("SELECT 1 FROM runs WHERE id=?", ("guard:" + tkey,)).fetchone():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if (not isinstance(record, dict) or record.get("by") != "user"
                        or record.get("status") != "abandoned" or not record.get("thread") or not record.get("run")):
                    continue
                for mid in record.get("blocked_messages") or []:
                    tombstone_id = "message:" + tkey + "-" + _key_hash(str(mid))
                    con.execute(
                        "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                        "VALUES (?, 'message', ?, ?, ?, ?, 'abandoned', 1, ?, ?)",
                        (tombstone_id, str(record["thread"]), tkey, str(record["run"]), str(mid),
                         utc_stamp(record.get("at")), '{"status":"abandoned"}'),
                    )
                minimal = {
                    k: record[k]
                    for k in ("thread", "run", "session", "provider", "by", "reason", "at", "remote_status", "status")
                    if k in record
                }
                encoded = canonical(minimal)
                if encoded != raw:
                    con.execute("UPDATE runs SET payload_json=?, version=version+1 WHERE id=?", (encoded, rid))
                    count += 1
        return count

    @staticmethod
    def legacy_cloud_index_uncertain(root: Path) -> bool:
        hist_db = root / "history.sqlite3"
        fence = root / "history.required"
        if not hist_db.exists():
            return fence.exists()
        if _is_linked(hist_db) or _is_linked(root) or (fence.exists() and _is_linked(fence)):
            return True
        try:
            con = sqlite3.connect(hist_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                SqliteBoardStore._verify_cloud_receipt_fence(con, fence)
                return False
            finally:
                con.close()
        except sqlite3.Error:
            return True

    @staticmethod
    def verify_legacy_cloud_index(root: Path) -> None:
        hist_db = root / "history.sqlite3"
        fence = root / "history.required"
        if fence.exists() and not hist_db.exists():
            raise sqlite3.DatabaseError("cloud request replay index is missing; restore it before cleanup")
        if not hist_db.exists():
            return
        if _is_linked(hist_db) or (fence.exists() and _is_linked(fence)):
            raise sqlite3.DatabaseError("cloud request replay index path is linked")
        con = sqlite3.connect(hist_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            SqliteBoardStore._verify_cloud_receipt_fence(con, fence)
            con.execute("SELECT 1 FROM receipts LIMIT 1").fetchone()
        finally:
            con.close()

    def migrate_cloud_requests(self, root: Path) -> int:
        """Migrate legacy data/cloud-requests/* files and history.sqlite3 into the runs table."""
        if not root.exists() or _is_linked(root):
            return 0
        migrated = 0
        # 1. Migrate legacy history.sqlite3 if present and valid.
        hist_db = root / "history.sqlite3"
        fence = root / "history.required"
        if hist_db.exists() and not _is_linked(hist_db) and not (fence.exists() and _is_linked(fence)):
            try:
                hist_con = sqlite3.connect(hist_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
                try:
                    self._verify_cloud_receipt_fence(hist_con, fence)
                    rows = hist_con.execute("SELECT kind, key, payload FROM receipts").fetchall()
                finally:
                    hist_con.close()
            except sqlite3.Error:
                rows = None
            if rows is not None:
                mtime = self._mtime_iso(hist_db)
                with self._transaction() as con:
                    for kind, key, payload in rows:
                        if not isinstance(key, str) or "-" not in key:
                            continue
                        tkey = key.split("-", 1)[0]
                        try:
                            rec = json.loads(payload) if isinstance(payload, str) else {}
                            if not isinstance(rec, dict):
                                rec = {}
                        except ValueError:
                            rec = {}
                        if kind == "message":
                            con.execute(
                                "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                                "VALUES (?, 'message', ?, ?, ?, ?, ?, 1, ?, ?)",
                                ("message:" + key, str(rec.get("thread") or ""), tkey, str(rec.get("run") or ""),
                                 str(rec.get("message") or ""), str(rec.get("status") or "completed"),
                                 utc_stamp(rec.get("at")) if rec.get("at") else mtime, str(payload)),
                            )
                            migrated += 1
                        elif kind == "run":
                            con.execute(
                                "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                                "VALUES (?, 'abandoned', ?, ?, ?, ?, 'released', 1, ?, ?)",
                                ("run:" + key, str(rec.get("thread") or ""), tkey, str(rec.get("run") or ""),
                                 str(rec.get("message") or ""), utc_stamp(rec.get("at")) if rec.get("at") else mtime,
                                 str(payload)),
                            )
                            migrated += 1
                # Remove fence first so a crash before unlinking hist_db never looks like a missing index.
                fence.unlink(missing_ok=True)
                for sidecar in (hist_db, Path(str(hist_db) + "-wal"), Path(str(hist_db) + "-shm")):
                    sidecar.unlink(missing_ok=True)

        # 2. Migrate collected/*.json replay markers.
        collected_dir = root / "collected"
        if collected_dir.is_dir() and not _is_linked(collected_dir):
            to_insert: list[tuple[str, str, str, str, str, str, str, str]] = []
            to_unlink: list[Path] = []
            for entry in sorted(collected_dir.iterdir()):
                if _is_linked(entry) or not entry.is_file() or entry.suffix != ".json":
                    continue
                if not re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{64}", entry.stem):
                    continue
                try:
                    raw = entry.read_text(encoding="utf-8")
                except OSError:
                    continue
                tkey = entry.stem.split("-", 1)[0]
                mtime = self._mtime_iso(entry)
                try:
                    rec = json.loads(raw)
                except ValueError:
                    rec = None
                if isinstance(rec, dict):
                    to_insert.append((
                        "message:" + entry.stem, str(rec.get("thread") or ""), tkey, str(rec.get("run") or ""),
                        str(rec.get("message") or ""), str(rec.get("status") or "completed"), mtime, canonical(rec),
                    ))
                else:
                    to_insert.append(("message:" + entry.stem, "", tkey, "", "", "malformed", mtime, raw))
                to_unlink.append(entry)
            if to_insert:
                with self._transaction() as con:
                    for item in to_insert:
                        con.execute(
                            "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                            "VALUES (?, 'message', ?, ?, ?, ?, ?, 1, ?, ?)",
                            item,
                        )
                for entry in to_unlink:
                    entry.unlink(missing_ok=True)
                migrated += len(to_unlink)

        # 3. Migrate abandoned/* run archives.
        abandoned_dir = root / "abandoned"
        if abandoned_dir.is_dir() and not _is_linked(abandoned_dir):
            for archive in sorted(abandoned_dir.iterdir()):
                if not archive.is_dir() or _is_linked(archive):
                    continue
                matched = re.fullmatch(r"([0-9a-f]{64})-([0-9a-f]{64})(?:-([0-9]+))?", archive.name)
                if not matched:
                    continue
                tkey = matched.group(1)
                files_to_remove: list[Path] = []
                safe = True
                for child in archive.iterdir():
                    if _is_linked(child):
                        safe = False
                        break
                    if child.is_dir():
                        if child.name != "guard":
                            safe = False
                            break
                        for gchild in child.iterdir():
                            if _is_linked(gchild) or not gchild.is_file() or gchild.name not in ("request.json", "request.tmp"):
                                safe = False
                                break
                            files_to_remove.append(gchild)
                    elif child.is_file() and (
                        child.name in ("request.json", "released.json") or re.fullmatch(r"damaged-[0-9]+\.json", child.name)
                    ):
                        files_to_remove.append(child)
                    else:
                        safe = False
                        break
                if not safe:
                    continue
                audit_file, released_file = archive / "request.json", archive / "released.json"
                audit_rec: dict[str, Any] = {}
                if audit_file.is_file():
                    try:
                        parsed = json.loads(audit_file.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            audit_rec = parsed
                    except (OSError, ValueError):
                        pass
                released_rec: dict[str, Any] | None = None
                if released_file.is_file():
                    try:
                        parsed_rel = json.loads(released_file.read_text(encoding="utf-8"))
                        if isinstance(parsed_rel, dict):
                            released_rec = parsed_rel
                    except (OSError, ValueError):
                        pass
                guard_rec: dict[str, Any] | None = None
                guard_file = archive / "guard" / "request.json"
                if guard_file.is_file():
                    try:
                        parsed_guard = json.loads(guard_file.read_text(encoding="utf-8"))
                        if isinstance(parsed_guard, dict):
                            guard_rec = parsed_guard
                    except (OSError, ValueError):
                        pass
                payload_dict = dict(audit_rec)
                if released_rec is not None:
                    payload_dict["released"] = released_rec
                if guard_rec is not None:
                    payload_dict["guard"] = guard_rec
                status = "released" if released_rec is not None else "abandoned"
                mtime_sources = [p for p in (audit_file, released_file) if p.is_file()]
                stamp = max((self._mtime_iso(p) for p in mtime_sources), default=self._mtime_iso(archive))
                with self._transaction() as con:
                    con.execute(
                        "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                        "VALUES (?, 'abandoned', ?, ?, ?, ?, ?, 1, ?, ?)",
                        ("run:" + archive.name, str(payload_dict.get("thread") or ""), tkey,
                         str(payload_dict.get("run") or (released_rec or {}).get("run") or ""),
                         str(payload_dict.get("message") or ""), status, stamp, canonical(payload_dict)),
                    )
                    for mid in payload_dict.get("blocked_messages") or []:
                        con.execute(
                            "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                            "VALUES (?, 'message', ?, ?, ?, ?, 'abandoned', 1, ?, ?)",
                            ("message:" + tkey + "-" + _key_hash(str(mid)), str(payload_dict.get("thread") or ""),
                             tkey, str(payload_dict.get("run") or ""), str(mid), stamp, '{"status":"abandoned"}'),
                        )
                for fpath in files_to_remove:
                    fpath.unlink(missing_ok=True)
                try:
                    if (archive / "guard").is_dir():
                        (archive / "guard").rmdir()
                    archive.rmdir()
                except OSError:
                    pass
                migrated += 1

        # 4. Migrate active per-thread guard directories root/<64-hex>/.
        for folder in sorted(root.iterdir()):
            if not folder.is_dir() or _is_linked(folder) or not re.fullmatch(r"[0-9a-f]{64}", folder.name):
                continue
            safe = True
            removable: list[Path] = []
            for child in folder.iterdir():
                if _is_linked(child) or child.is_dir():
                    safe = False
                    break
                if child.name in ("request.json", "request.tmp"):
                    removable.append(child)
                else:
                    safe = False
                    break
            if not safe:
                continue
            req_file = folder / "request.json"
            tid, run_id, msg_id, status = "", "", "", "damaged"
            payload_str = ""
            if req_file.is_file():
                try:
                    raw = req_file.read_text(encoding="utf-8")
                except OSError:
                    continue
                payload_str = raw
                try:
                    rec = json.loads(raw)
                except ValueError:
                    rec = None
                if isinstance(rec, dict) and rec:
                    tid = str(rec.get("thread") or "")
                    run_id = str(rec.get("run") or "")
                    msg_id = str(rec.get("message") or "")
                    status = str(rec.get("status") or "unknown")
                    payload_str = canonical(rec)
            stamp = self._mtime_iso(req_file if req_file.is_file() else folder)
            with self._transaction() as con:
                con.execute(
                    "INSERT OR IGNORE INTO runs (id, kind, thread_id, thread_key, run_id, message_id, status, version, updated_at, payload_json) "
                    "VALUES (?, 'guard', ?, ?, ?, ?, ?, 1, ?, ?)",
                    ("guard:" + folder.name, tid, folder.name, run_id, msg_id, status, stamp, payload_str),
                )
            for fpath in removable:
                fpath.unlink(missing_ok=True)
            try:
                folder.rmdir()
            except OSError:
                pass
            migrated += 1

        for directory in (collected_dir, abandoned_dir, root):
            try:
                if directory.is_dir() and not _is_linked(directory):
                    directory.rmdir()
            except OSError:
                pass
        return migrated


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

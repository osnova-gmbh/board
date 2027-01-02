"""Portable persistence contract and the local SQLite implementation.

Bodies retain every legacy field; projected columns are indexes, never a lossy schema.
Connections live for one operation so Windows never needs to replace an open database.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any, Protocol, TypeAlias
import uuid

from . import thread_ids
from .engines.caps import CODEX

REMOTE_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
REMOTE_THREAD_CREATE_FIELDS = frozenset({"title", "needs", "status", "engine", "where", "tags", "note", "labels", "cloud"})
REMOTE_THREAD_UPDATE_FIELDS = frozenset({"title", "needs", "status", "tags", "note", "labels"})
REMOTE_SEND_FIELDS = frozenset({"text", "message_id", "status", "spend_usd"})
REMOTE_ALLOWED_STATUSES = frozenset({"open", "working", "need"})
FEDERATION_HELD_NEEDS = "a message from another board waits: click to run it on this machine"


def canonical(value: Any) -> str:
    """Deterministic JSON for Board's JSON-only envelopes (not arbitrary RFC 8785 numbers)."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def utc_stamp(value: Any = None) -> str:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else datetime.now(UTC)
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC).isoformat().replace("+00:00", "Z")
    except ValueError:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def occurrence_time(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return stamp.timestamp() if stamp.tzinfo else None
        except (ValueError, OverflowError, OSError):
            return None
    if type(value) in (float, int) and 0 < value < math.inf:
        return float(value)
    return None


def parse_strict_utc(value: Any) -> str:
    """Strictly parse a timezone-aware ISO-8601 timestamp string into canonical UTC ISO format."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid expires_at timestamp")
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00") if raw.endswith("Z") else raw)
    except ValueError as exc:
        raise ValueError(f"invalid expires_at timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError("expires_at timestamp must include an explicit UTC offset or 'Z'")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


class RevisionConflict(Exception):
    status = 409
    code = "revision_conflict"

    def __init__(
        self,
        message: Any = "",
        *,
        expected_rev: int | None = None,
        actual_rev: int | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_rev = expected_rev
        self.actual_rev = actual_rev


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
                                 "buttons", "options", "live", "retried", "dropped", "now", "intakeNow", "notifyOrch",
                                 "ownershipChecked", "mergeAsked", "winVerifyAsked"})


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


def _is_linked(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()) or bool(
            getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _write_atomic_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=target.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def export_json(store: BoardStore, target: Path) -> None:
    state = store.read_state()
    if state is None:
        raise ValueError("BoardStore is empty")
    # Escape all code units, including legacy lone surrogates accepted by JSON.
    encoded = json.dumps(state, ensure_ascii=True)
    # Publish only a complete export; a failed write must preserve its predecessor.
    _write_atomic_text(target, encoded)


def export_cloud_requests(store: SqliteBoardStore, data_dir: Path) -> int:
    """Materialize runs table rows back into legacy data/cloud-requests/ for JSON rollback.

    Preserves active guards (including empty/damaged guards), collected message receipts,
    abandoned/unreleased run archives, and the durable history.sqlite3 replay index + fence.
    """
    rows = store.read_all_cloud_runs()
    if not rows:
        return 0
    root = data_dir / "cloud-requests"
    if os.path.lexists(root) and _is_linked(root):
        raise OSError("refusing to export cloud-requests through a symlink")
    root.mkdir(parents=True, exist_ok=True)
    history_rows: list[tuple[str, str, str]] = []
    exported = 0
    for row in rows:
        kind = str(row["kind"])
        state = str(row["state"])
        payload = str(row["payload_json"])
        compacted = bool(row["compacted"])
        released_at = row["released_at"]
        row_id = str(row["id"])
        if kind == "guard":
            if state != "active":
                continue
            guard_dir = root / str(row["thread_hash"])
            if os.path.lexists(guard_dir) and _is_linked(guard_dir):
                raise OSError(f"refusing to export active guard through a symlink: {guard_dir}")
            guard_dir.mkdir(parents=True, exist_ok=True)
            if payload != "":
                _write_atomic_text(guard_dir / "request.json", payload)
            exported += 1
        elif kind == "message":
            key = row_id[4:] if row_id.startswith("msg:") else (
                f"{row['thread_hash']}-{hashlib.sha256(str(row['message_id']).encode()).hexdigest()}")
            wrote_collected = False
            if not compacted:
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("thread") and parsed.get("message"):
                    collected_dir = root / "collected"
                    if os.path.lexists(collected_dir) and _is_linked(collected_dir):
                        raise OSError(f"refusing to export collected receipts through a symlink: {collected_dir}")
                    collected_dir.mkdir(parents=True, exist_ok=True)
                    _write_atomic_text(collected_dir / f"{key}.json", payload)
                    wrote_collected = True
            if not wrote_collected:
                history_rows.append(("message", key, payload))
            exported += 1
        elif kind == "run":
            key = row_id[4:] if row_id.startswith("run:") else (
                f"{row['thread_hash']}-{hashlib.sha256(str(row['run_id']).encode()).hexdigest()}")
            if compacted and released_at:
                history_rows.append(("run", key, payload))
            else:
                abandoned_dir = root / "abandoned"
                if os.path.lexists(abandoned_dir) and _is_linked(abandoned_dir):
                    raise OSError(f"refusing to export abandoned archives through a symlink: {abandoned_dir}")
                archive_dir = abandoned_dir / key
                if os.path.lexists(archive_dir) and _is_linked(archive_dir):
                    raise OSError(f"refusing to export abandoned archive through a symlink: {archive_dir}")
                archive_dir.mkdir(parents=True, exist_ok=True)
                _write_atomic_text(archive_dir / "request.json", payload)
                if released_at:
                    released_meta: dict[str, Any] = {"run": str(row["run_id"]), "at": str(released_at)}
                    try:
                        parsed = json.loads(payload)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        for field in ("reason", "by"):
                            if field in parsed:
                                released_meta[field] = parsed[field]
                    _write_atomic_text(archive_dir / "released.json", canonical(released_meta))
            exported += 1
    if history_rows:
        index_db = root / "history.sqlite3"
        fence = index_db.with_suffix(".required")
        if (os.path.lexists(index_db) and _is_linked(index_db)) or (os.path.lexists(fence) and _is_linked(fence)):
            raise OSError("refusing to export replay index through a symlink")
        with closing(SqliteBoardStore.open_cloud_receipt_index(
            index_db, fence, lambda path, rec: _write_atomic_text(path, canonical(rec))
        )) as con:
            SqliteBoardStore.put_cloud_receipts(con, history_rows)
    return exported


def rollback_json(store: SqliteBoardStore, data_dir: Path) -> int:
    """Export state.json and legacy cloud-requests/ guards/receipts together for JSON rollback."""
    data_dir.mkdir(parents=True, exist_ok=True)
    export_json(store, data_dir / "state.json")
    return export_cloud_requests(store, data_dir)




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


DatabaseError = sqlite3.Error  # for callers that read through SqliteBoardStore and must not import sqlite3


class MasterLease:
    """One trusted SQLite authority per fleet. Never cache a successful read."""

    def __init__(self, path: str, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock

    def current(self, candidate: str = "") -> tuple[str, int]:
        with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as db:
            if candidate:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS leader (slot INTEGER PRIMARY KEY, owner TEXT, "
                           "epoch INTEGER, expires REAL)")
            row = db.execute("SELECT owner, epoch, expires FROM leader WHERE slot=1").fetchone()
            now = self.clock()
            owner, epoch, expires = row or ("", 0, 0)
            if expires <= now:
                owner = ""
            if candidate and owner in ("", candidate):
                if not owner:
                    epoch += 1
                owner = candidate
                db.execute("INSERT OR REPLACE INTO leader VALUES (1, ?, ?, ?)", (owner, epoch, now + 6))
            if candidate:
                db.commit()
            return owner, epoch


class SqliteBoardStore:
    """All SQL, connection setup and migrations stay inside this adapter.

    Snapshot writes are serialized with BEGIN IMMEDIATE. Explicit CAS is available
    for independent clients; the legacy application still has one serialized writer.
    No process-wide connection, checkpoint-on-replace, or governance triggers.
    """

    _RUNS_DDL = (
        f"""CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL DEFAULT '',
            thread_hash TEXT NOT NULL,
            run_id TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            state TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT '{CODEX}',
            rev INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            released_at TEXT,
            payload_json TEXT NOT NULL,
            compacted INTEGER NOT NULL DEFAULT 0)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS runs_active_thread ON runs(thread_hash) WHERE kind = 'guard' AND state = 'active'",
        "CREATE INDEX IF NOT EXISTS runs_thread_kind_state ON runs(thread_id, kind, state)",
        "CREATE INDEX IF NOT EXISTS runs_thread_hash_kind ON runs(thread_hash, kind, state)",
        "CREATE INDEX IF NOT EXISTS runs_thread_run ON runs(thread_hash, run_id)",
        "CREATE INDEX IF NOT EXISTS runs_thread_message ON runs(thread_hash, message_id)",
        "CREATE INDEX IF NOT EXISTS runs_compact_due ON runs(compacted, updated_at, id) WHERE compacted = 0 AND released_at IS NOT NULL",
    )

    # The fleet registry (board/fleet.py, docs/fleet.md): one row per server of the board's own fleet.
    LeaseConnection: TypeAlias = sqlite3.Connection
    telemetry_errors = (sqlite3.Error, OSError)

    @contextmanager
    def lease_connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Use named columns for lease snapshots, reserving the writer before CAS reads."""
        with self._transaction() if write else self._connection() as con:
            con.row_factory = sqlite3.Row
            yield con

    _COMPONENT_LEASES_DDL = (
        """CREATE TABLE IF NOT EXISTS component_leases (
            component_id TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            pid INTEGER NOT NULL,
            proc_start_ns INTEGER NOT NULL,
            epoch INTEGER NOT NULL,
            code_sha TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            telemetry_error TEXT NOT NULL DEFAULT '',
            heartbeat_at INTEGER NOT NULL,
            lease_until INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS component_leases_role ON component_leases(role, lease_until)",
    )

    _COMMANDS_OUTBOX_DDL = (
        """CREATE TABLE IF NOT EXISTS commands_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            target_role TEXT NOT NULL,
            thread_id TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL,
            dedupe_key TEXT UNIQUE,
            claimed_by TEXT NOT NULL DEFAULT '',
            claim_epoch INTEGER NOT NULL DEFAULT 0,
            lease_until INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 8,
            status TEXT NOT NULL DEFAULT 'pending',
            last_error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS commands_outbox_target_role ON commands_outbox(target_role, status, lease_until, id)",
    )

    _RUN_LEASES_DDL = (
        """CREATE TABLE IF NOT EXISTS run_leases (
            run_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            mode TEXT NOT NULL,
            agent_pid INTEGER,
            agent_start_ns INTEGER,
            control_endpoint TEXT NOT NULL DEFAULT '',
            remote_session_id TEXT NOT NULL DEFAULT '',
            log_path TEXT NOT NULL,
            last_event_seq INTEGER NOT NULL DEFAULT 0,
            log_offset INTEGER NOT NULL DEFAULT 0,
            watchdog_id TEXT NOT NULL DEFAULT '',
            watchdog_epoch INTEGER NOT NULL DEFAULT 0,
            watchdog_lease_ms INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS run_leases_state ON run_leases(state, watchdog_lease_ms)",
        "CREATE INDEX IF NOT EXISTS run_leases_thread_id ON run_leases(thread_id, state)",
    )

    _COMPONENT_EPOCH_HISTORY_DDL = (
        "CREATE TABLE IF NOT EXISTS component_epoch_history (component_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL)",
    )

    _FLEET_DDL = (
        """CREATE TABLE IF NOT EXISTS fleet_machines (
            name TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            address TEXT NOT NULL DEFAULT '',
            tailnet_host TEXT NOT NULL DEFAULT '',
            labels_json TEXT NOT NULL DEFAULT '{}',
            pinned_commit TEXT NOT NULL DEFAULT '',
            health_json TEXT NOT NULL DEFAULT '{}',
            checked_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS fleet_machines_state ON fleet_machines(state)",
    )
    # The fleet autoscaler's ledger (board/fleet_autoscale.py): its timers and its decision lines.
    _FLEET_AUTOSCALE_DDL = (
        "CREATE TABLE IF NOT EXISTS fleet_autoscale_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """CREATE TABLE IF NOT EXISTS fleet_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            action TEXT NOT NULL,
            machine TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL,
            dry_run INTEGER NOT NULL DEFAULT 0)""",
    )
    # The fleet lifecycle (board/fleet_lifecycle.py): drains and snapshots.
    _FLEET_LIFECYCLE_DDL = (
        """CREATE TABLE IF NOT EXISTS fleet_drains (
            name TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            settled_at TEXT NOT NULL DEFAULT '')""",
        """CREATE TABLE IF NOT EXISTS fleet_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            image TEXT NOT NULL,
            pinned_commit TEXT NOT NULL DEFAULT '',
            taken_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS fleet_snapshots_name ON fleet_snapshots(name, id)",
    )
    # Inventory of typed resources, DB-backed policy rules, and scoped Keyhole leases
    # (board/resources.py, board/keyhole.py). Plaintext secrets are never stored here.
    _RESOURCES_DDL = (
        """CREATE TABLE IF NOT EXISTS resources (
            resource_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            uri TEXT NOT NULL DEFAULT '',
            owner_scope TEXT NOT NULL DEFAULT 'internal',
            environment_class TEXT NOT NULL DEFAULT 'dev',
            policy_profile_id TEXT NOT NULL DEFAULT '',
            secret_ref TEXT NOT NULL DEFAULT '',
            monthly_budget_eur REAL,
            current_spend_eur REAL NOT NULL DEFAULT 0.0,
            allowed_hosts_json TEXT NOT NULL DEFAULT '[]',
            meta_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS resources_kind ON resources(kind, status)",
        "CREATE INDEX IF NOT EXISTS resources_env ON resources(environment_class, owner_scope)",
    )
    _POLICY_RULES_DDL = (
        """CREATE TABLE IF NOT EXISTS policy_rules (
            rule_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            scope_type TEXT NOT NULL DEFAULT 'global',
            scope_value TEXT NOT NULL DEFAULT '*',
            resource_id TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            effect TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 100,
            conditions_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_by TEXT NOT NULL DEFAULT 'user',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS policy_rules_scope ON policy_rules(scope_type, scope_value, enabled)",
        "CREATE INDEX IF NOT EXISTS policy_rules_resource ON policy_rules(resource_id, action, enabled)",
    )
    _RESOURCE_GRANTS_DDL = (
        """CREATE TABLE IF NOT EXISTS resource_grants (
            grant_id TEXT PRIMARY KEY,
            principal_id TEXT NOT NULL,
            resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
            capability TEXT NOT NULL,
            lease_token_hash TEXT UNIQUE,
            allowed_hosts_json TEXT NOT NULL DEFAULT '[]',
            allowed_methods_json TEXT NOT NULL DEFAULT '[]',
            allowed_paths_json TEXT NOT NULL DEFAULT '[]',
            budget_cap_eur REAL,
            spent_eur REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'active',
            expires_at TEXT,
            revoked_at TEXT,
            meta_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS resource_grants_principal ON resource_grants(principal_id, status)",
        "CREATE INDEX IF NOT EXISTS resource_grants_resource ON resource_grants(resource_id, status)",
    )
    # Persisted per-turn Result Cards (board/result_cards.py): additive table, zero schema version bump.
    _RESULT_CARDS_DDL = (
        """CREATE TABLE IF NOT EXISTS result_cards (
            card_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            artifacts_json TEXT NOT NULL DEFAULT '[]',
            actions_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            settled_at TEXT,
            settlement_json TEXT)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS result_cards_thread_turn ON result_cards(thread_id, turn_id)",
        "CREATE INDEX IF NOT EXISTS result_cards_thread_created ON result_cards(thread_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS result_cards_status_created ON result_cards(status, created_at DESC)",
    )
    # Persisted supervisor handover lock state (board/supervisor_handover.py): additive table, zero schema version bump.
    _SUPERVISOR_HANDOVER_DDL = (
        """CREATE TABLE IF NOT EXISTS supervisor_handover (
            id TEXT PRIMARY KEY,
            last_triggered_at TEXT NOT NULL DEFAULT '',
            next_allowed_at TEXT NOT NULL DEFAULT '',
            from_engine TEXT NOT NULL DEFAULT '',
            to_engine TEXT NOT NULL DEFAULT '',
            remaining_pct REAL,
            reason TEXT NOT NULL DEFAULT '',
            brief TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL DEFAULT '')""",
    )
    _FLEET_COLUMNS = ("state", "address", "tailnet_host", "labels_json", "pinned_commit", "health_json", "checked_at")
    _LIFECYCLE_DDL = (
        """CREATE TABLE IF NOT EXISTS lifecycle_events (
            source TEXT NOT NULL, source_id TEXT NOT NULL, thread_id TEXT NOT NULL,
            display_id TEXT NOT NULL, episode_id TEXT NOT NULL, kind TEXT NOT NULL,
            occurred_at REAL, observed_at REAL NOT NULL, message_id TEXT, run_id TEXT,
            decision_id TEXT, pr_ref TEXT, evidence_json TEXT NOT NULL,
            PRIMARY KEY(source, source_id))""",
        "CREATE INDEX IF NOT EXISTS lifecycle_thread ON lifecycle_events(thread_id, episode_id, occurred_at)",
        "CREATE INDEX IF NOT EXISTS lifecycle_message ON lifecycle_events(message_id) WHERE message_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS lifecycle_run ON lifecycle_events(run_id) WHERE run_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS lifecycle_decision ON lifecycle_events(decision_id) WHERE decision_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS lifecycle_pr ON lifecycle_events(pr_ref) WHERE pr_ref IS NOT NULL",
        "CREATE TRIGGER IF NOT EXISTS lifecycle_no_update BEFORE UPDATE ON lifecycle_events "
        "BEGIN SELECT RAISE(ABORT, 'immutable'); END",
        "CREATE TRIGGER IF NOT EXISTS lifecycle_no_delete BEFORE DELETE ON lifecycle_events "
        "BEGIN SELECT RAISE(ABORT, 'immutable'); END",
    )

    _FEDERATION_REPLAY_DDL = (
        """CREATE TABLE IF NOT EXISTS federation_replay_cache (
            sender_id TEXT NOT NULL, msg_id TEXT NOT NULL, expires_at REAL NOT NULL,
            PRIMARY KEY (sender_id, msg_id))""",
        "CREATE INDEX IF NOT EXISTS federation_replay_cache_expires ON federation_replay_cache(expires_at)",
    )

    def __init__(self, path: Path):
        self.path = path
        self._replay_local = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as con:
            if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                self._enable_wal(con)
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version > 3:
                raise ValueError(f"Unsupported Board database schema {version}")
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='lifecycle_events' AND type='table'").fetchone() is None:
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    for statement in self._LIFECYCLE_DDL:
                        con.execute(statement)
            for statement in self._FEDERATION_REPLAY_DDL:
                con.execute(statement)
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

            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone() is None:
                con.execute("BEGIN IMMEDIATE")
                try:
                    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone() is None:
                        for stmt in self._RUNS_DDL:
                            con.execute(stmt)
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
            else:
                cols = {row[1] for row in con.execute("PRAGMA table_info(runs)").fetchall()}
                if "compacted" not in cols:
                    con.execute("BEGIN IMMEDIATE")
                    try:
                        cols = {row[1] for row in con.execute("PRAGMA table_info(runs)").fetchall()}
                        if "compacted" not in cols:
                            con.execute("ALTER TABLE runs ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0")
                            con.execute("UPDATE runs SET compacted=1 WHERE payload_json LIKE '%\"_compact\":true%'")
                            con.execute(
                                "CREATE INDEX IF NOT EXISTS runs_compact_due "
                                "ON runs(compacted, updated_at, id) WHERE compacted = 0 AND released_at IS NOT NULL"
                            )
                        con.commit()
                    except BaseException:
                        con.rollback()
                        raise

            if version < 3:
                con.execute("BEGIN IMMEDIATE")
                if con.execute("PRAGMA user_version").fetchone()[0] == 2:
                    if version or con.execute("SELECT 1 FROM threads LIMIT 1").fetchone():
                        self._backup(self.path)
                    self._migrate(con)
                    con.execute("PRAGMA user_version=3")
                con.commit()

            # Like the runs table: added when missing, no schema version to bump.
            for table, ddl in (("fleet_machines", self._FLEET_DDL), ("fleet_decisions", self._FLEET_AUTOSCALE_DDL),
                               ("fleet_snapshots", self._FLEET_LIFECYCLE_DDL), ("resources", self._RESOURCES_DDL),
                               ("policy_rules", self._POLICY_RULES_DDL), ("resource_grants", self._RESOURCE_GRANTS_DDL),
                               ("result_cards", self._RESULT_CARDS_DDL),
                               ("component_leases", self._COMPONENT_LEASES_DDL),
                               ("commands_outbox", self._COMMANDS_OUTBOX_DDL),
                               ("run_leases", self._RUN_LEASES_DDL),
                               ("component_epoch_history", self._COMPONENT_EPOCH_HISTORY_DDL),
                               ("supervisor_handover", self._SUPERVISOR_HANDOVER_DDL)):
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None:
                    con.execute("BEGIN IMMEDIATE")
                    try:
                        for stmt in ddl:
                            con.execute(stmt)
                        con.commit()
                    except BaseException:
                        con.rollback()
                        raise

    @staticmethod
    def route_snapshot(
        path: Path, *, create: dict[str, Any] | None = None,
        update: tuple[str, Callable[[dict[str, Any]], None]] | None = None,
    ) -> list[dict[str, Any]]:
        """Keep a manual route change and the returned snapshot in one transaction."""
        with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS routes (id TEXT PRIMARY KEY, payload TEXT)")
            if create is not None or update is not None:
                db.execute("BEGIN IMMEDIATE")
            if create is not None:
                db.execute("INSERT INTO routes VALUES (?, ?)", (create["id"], json.dumps(create)))
            elif update is not None:
                key, change = update
                row = db.execute("SELECT payload FROM routes WHERE id=?", (key,)).fetchone()
                if not row:
                    raise KeyError(key)
                route = json.loads(row[0])
                change(route)
                db.execute("UPDATE routes SET payload=? WHERE id=?", (json.dumps(route), key))
            return [json.loads(row[0]) for row in db.execute("SELECT payload FROM routes ORDER BY rowid")]

    @staticmethod
    def _enable_wal(con: sqlite3.Connection) -> None:
        # A rollback-journal writer can make the lock upgrade return BUSY
        # immediately, bypassing SQLite's busy handler. Retry only this pragma
        # outside a transaction, within the connection's original wait budget.
        timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
        deadline = time.monotonic() + timeout / 1000
        con.execute("PRAGMA busy_timeout=0")
        try:
            while True:
                try:
                    mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                    if str(mode).lower() != "wal":
                        raise OSError("Board database requires WAL journal mode")
                    return
                except sqlite3.OperationalError as exc:
                    remaining = deadline - time.monotonic()
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or remaining <= 0:
                        raise
                    time.sleep(min(0.025, remaining))
        finally:
            con.execute(f"PRAGMA busy_timeout={timeout}")

    @staticmethod
    def _backup(path: Path) -> None:
        # Called with the writer reservation held. A second connection sees the
        # last committed snapshot, including pages still in the WAL.
        fd, name = tempfile.mkstemp(prefix=path.name + ".pre-uuid-", suffix=".tmp", dir=path.parent)
        os.close(fd)
        tmp = Path(name)
        try:
            with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(tmp)) as target:
                target.execute("PRAGMA synchronous=FULL")
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("Invalid pre-UUID backup")
            tmp.rename(tmp.with_suffix(".bak"))
            # Persist the directory entry before committing the UUID migration.
            if hasattr(os, "O_DIRECTORY"):
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


    @staticmethod
    def _migrate(con: sqlite3.Connection) -> None:
        """Upgrade inside the caller's transaction, including all dependent indexes."""
        con.execute("PRAGMA defer_foreign_keys=ON")
        con.execute("ALTER TABLE inbox ADD COLUMN thread_id TEXT")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "threads" not in tables:
            return
        con.execute("ALTER TABLE threads ADD COLUMN display_id TEXT")
        con.execute("CREATE UNIQUE INDEX threads_display ON threads(display_id)")
        rows = con.execute("SELECT id, body_json FROM threads").fetchall()
        ids = {code: thread_ids.identity(json.loads(body).get("uuid")) for code, body in rows}
        for code, body in rows:
            encoded = canonical(thread_ids.links(json.loads(body), ids))
            con.execute("UPDATE threads SET id=?, display_id=?, body_json=? WHERE id=?", (ids[code], code, encoded, code))
        # Federation outbox rows and the change feed name peer-visible codes; only
        # native deliveries point at local threads.
        for table, scope in (("messages", ""), ("permissions", ""), ("runs", ""),
                             ("outbox", " AND delivery_id LIKE 'native:%'")):
            if table in tables:
                con.execute(f"""UPDATE {table} SET thread_id=(SELECT id FROM threads WHERE display_id={table}.thread_id)
                                WHERE thread_id IN (SELECT display_id FROM threads){scope}""")  # noqa: S608
        # Preserve the exact replay keys, digests and receipts, even on settled rows.
        con.execute("DROP TRIGGER inbox_UPDATE")
        con.execute("""UPDATE inbox SET thread_id=(SELECT id FROM threads WHERE display_id=coalesce(
                       json_extract(inbox.envelope_json,'$.thread'),inbox.scope))""")
        con.execute("""CREATE TRIGGER inbox_UPDATE BEFORE UPDATE ON inbox WHEN OLD.state='settled'
                       BEGIN SELECT RAISE(ABORT, 'immutable'); END""")
        con.execute("""CREATE TRIGGER immutable_thread BEFORE UPDATE OF id ON threads WHEN NEW.id IS NOT OLD.id
                       BEGIN SELECT RAISE(ABORT, 'immutable thread UUID'); END""")
        con.execute("""CREATE TRIGGER require_display BEFORE INSERT ON threads WHEN NEW.display_id IS NULL
                       BEGIN SELECT RAISE(ABORT, 'missing display code'); END""")
        # Cloud guards can precede the first snapshot. Keep their stable hashes
        # and serialized wire payloads, indexing by UUID once the thread exists.
        for event in ("INSERT", "UPDATE OF thread_id"):
            con.execute(f"""CREATE TRIGGER runs_uuid_{event.split()[0]} AFTER {event} ON runs
                           WHEN EXISTS(SELECT 1 FROM threads WHERE display_id=NEW.thread_id)
                           BEGIN UPDATE runs SET thread_id=(SELECT id FROM threads WHERE display_id=NEW.thread_id)
                           WHERE id=NEW.id; END""")  # noqa: S608
        con.execute("""CREATE TRIGGER bind_runs AFTER INSERT ON threads
                       BEGIN UPDATE runs SET thread_id=NEW.id WHERE thread_id=NEW.display_id; END""")
        if con.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Invalid thread reference")

    @staticmethod
    def _ids(con: sqlite3.Connection) -> dict[str, str]:
        return dict(con.execute("SELECT display_id, id FROM threads"))

    def thread_ids(self) -> dict[str, str]:
        with self._connection() as con:
            return self._ids(con)

    @staticmethod
    def read_pr_recovery(path: Path) -> dict[tuple[str, int], dict[str, Any]]:
        """PR recovery history by (repo, number), read-only; {} when the table is absent or unreadable."""
        out: dict[tuple[str, int], dict[str, Any]] = {}
        try:
            with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)) as con:
                con.row_factory = sqlite3.Row
                for row in con.execute("SELECT repo, pr, tid, attempts, ejected, escalated FROM prs"):
                    out[(str(row["repo"]).lower(), int(row["pr"]))] = {
                        "tid": row["tid"] or "", "attempts": int(row["attempts"] or 0),
                        "ejected": bool(row["ejected"]), "escalated": bool(row["escalated"])}
        except sqlite3.Error:
            return {}
        return out

    @staticmethod
    def open_readonly(folder: Path) -> sqlite3.Connection | None:
        """Read-only connection to folder/board.db, or None when it is absent or unreadable.

        mode=ro still creates the -wal and -shm side files of a WAL database when they are missing. They exist
        while the board has the database open (read through them); without them nobody writes, and the file is
        read as immutable so nothing appears beside it.
        """
        path = folder / "board.db"
        if not path.is_file():
            return None
        live = path.with_name(path.name + "-wal").exists()
        try:
            con = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if live else "?mode=ro&immutable=1"), uri=True, timeout=5)
            con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            return con
        except sqlite3.Error:
            return None

    @staticmethod
    def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}

    def claim_federation_replay(self, sender_id: str, msg_id: str, now: float, ttl: float) -> bool:
        """Atomically record (sender_id, msg_id) until now+ttl; False if a live entry already exists.

        One WAL-backed upsert decides the winner, so concurrent threads and restarts cannot both
        accept the same message. An expired row is reclaimed in place, so correctness never depends
        on pruning having run.
        """
        con = self._replay_connection()
        try:
            cur = con.execute(
                "INSERT INTO federation_replay_cache(sender_id, msg_id, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(sender_id, msg_id) DO UPDATE SET expires_at = excluded.expires_at "
                "WHERE federation_replay_cache.expires_at <= ?",
                (sender_id, msg_id, now + ttl, now),
            )
            con.commit()
            return cur.rowcount == 1
        except sqlite3.DatabaseError as exc:
            con.close()
            self._replay_local.con = None
            raise OSError(str(exc)) from exc

    def _replay_connection(self) -> sqlite3.Connection:
        """A per-thread autocommit-off connection: reopening SQLite per request caps throughput."""
        con = getattr(self._replay_local, "con", None)
        if con is None:
            try:
                con = sqlite3.connect(self.path, timeout=5)
                con.execute("PRAGMA busy_timeout=5000")
                con.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.DatabaseError as exc:
                if con is not None:
                    con.close()
                raise OSError(str(exc)) from exc
            self._replay_local.con = con
        return con

    def prune_federation_replay(self, now: float, batch: int = 500) -> int:
        """Delete expired replay rows in small batches so writers are never blocked for long."""
        if batch <= 0:
            raise ValueError("replay prune batch must be positive")
        removed = 0
        while True:
            with self._connection() as con:
                cur = con.execute(
                    "DELETE FROM federation_replay_cache WHERE rowid IN "
                    "(SELECT rowid FROM federation_replay_cache WHERE expires_at <= ? LIMIT ?)",
                    (now, batch),
                )
                con.commit()
                count = cur.rowcount
            removed += count
            if count < batch:
                return removed

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            con = sqlite3.connect(self.path, timeout=5)
        except sqlite3.OperationalError as exc:
            raise OSError(str(exc)) from exc
        try:
            con.execute("PRAGMA busy_timeout=5000")
            con.execute("PRAGMA synchronous=NORMAL")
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

    DECISION_INDEX = "permissions_thread_state"

    def ensure_decision_threads(self) -> bool:
        """The decision records (permissions rows) name their thread by a foreign key to the threads table, and the
        per-thread filter has its index. A table without the key (an older board's) is rebuilt with it: a row keeps its
        thread_id when that is a thread, else gets the thread its body names (code or UUID), else none. Idempotent;
        True when the table was rebuilt."""
        def has_key(con: sqlite3.Connection) -> bool:
            return any(r[2] == "threads" and r[3] == "thread_id"
                       for r in con.execute("PRAGMA foreign_key_list(permissions)").fetchall())

        def indexed(con: sqlite3.Connection) -> bool:
            return con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                               (self.DECISION_INDEX,)).fetchone() is not None

        with self._connection() as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"permissions", "threads"} <= tables or (has_key(con) and indexed(con)):
                return False
        rebuilt = False
        with self._transaction() as con:
            if not has_key(con):
                # every board wrote these columns (schema 1); a schema-3 board has threads.display_id
                con.execute("""CREATE TABLE permissions_keyed (
                    id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                    state TEXT, created_at TEXT, body_json TEXT NOT NULL)""")
                con.execute("""INSERT INTO permissions_keyed (id, thread_id, seq, state, created_at, body_json)
                    SELECT p.id,
                           CASE WHEN p.thread_id IN (SELECT id FROM threads) THEN p.thread_id
                                ELSE (SELECT t.id FROM threads t WHERE t.display_id = json_extract(p.body_json, '$.thread')
                                      OR t.id = json_extract(p.body_json, '$.thread')) END,
                           p.seq, p.state, p.created_at, p.body_json
                    FROM permissions p""")
                con.execute("DROP TABLE permissions")
                con.execute("ALTER TABLE permissions_keyed RENAME TO permissions")
                rebuilt = True
            con.execute(f"CREATE INDEX IF NOT EXISTS {self.DECISION_INDEX} ON permissions(thread_id, state)")
            if con.execute("PRAGMA foreign_key_check(permissions)").fetchone():
                raise ValueError("Invalid thread reference in the decision records")
        return rebuilt

    def backfill_principals(self) -> None:
        """One-way metadata migration, including otherwise immutable finished rows."""
        from .senders import legacy
        with self._transaction() as con:
            for rid, body in con.execute("SELECT id, body_json FROM messages WHERE json_extract(body_json, '$.principal') IS NULL").fetchall():
                item = json.loads(body)
                item["principal"] = legacy(item)
                con.execute("UPDATE messages SET body_json=? WHERE id=?", (canonical(item), rid))

    def has_snapshot(self) -> bool:
        """Fast check whether a committed snapshot exists without reading all rows."""
        with self._connection() as con:
            return con.execute("SELECT 1 FROM kv WHERE key=?", ("@snapshot",)).fetchone() is not None

    def read_state(self) -> dict[str, Any] | None:
        with self._connection() as con:
            con.execute("BEGIN")
            marker = con.execute("SELECT value_json FROM kv WHERE key=?", ("@snapshot",)).fetchone()
            if marker is None:
                return None
            keys = json.loads(marker[0])
            state = {k.removeprefix("state:"): json.loads(v) for k, v in con.execute("SELECT key, value_json FROM kv WHERE key LIKE 'state:%'")}
            if "threads" in keys:
                codes = {uid: code for code, uid in self._ids(con).items()}
                state["threads"] = {codes[k]: thread_ids.links(json.loads(v), codes)
                                    for k, v in con.execute("SELECT id, body_json FROM threads")}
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
        changed = {k: v for k, v in threads.items() if v is not before.get(k)}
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
                before = dict.fromkeys(tid for tid, in con.execute("SELECT display_id FROM threads"))
            ids = self._ids(con)
            for tid in changed:
                if tid not in ids:
                    ids[tid] = thread_ids.identity(threads[tid].get("uuid"))
            for tid, item in changed.items():
                self._put_thread(con, tid, item, ids)
                prior_thread = before.get(tid) or {}
                lifecycle_fields = ("lifecyclePrs", "decisionPoints", "closedAt", "lifecycleReopenedAt")
                if any(item.get(k) and item[k] != prior_thread.get(k) for k in lifecycle_fields):
                    self._lifecycle_thread(con, ids[tid], tid, item)

            for table, rid, seq, item, tid, body in updates:
                tid = ids.get(tid) if tid is not None else None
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
                if table == "messages" and tid and item.get("receivedAt"):
                    self._lifecycle_message(con, tid, item)
            for table, rid in removed:
                con.execute(f"DELETE FROM {table} WHERE id=?", (rid,))  # noqa: S608
                if table == "messages":
                    obsolete.add("@view:" + rid)
            for code in before.keys() - threads.keys():
                tid = ids[code]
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
                obsolete.update(
                    k for k, in con.execute("SELECT key FROM kv")
                    if k not in values and not k.startswith(("@fed:", "@outbox_seq", "@changes_seq"))
                )
            con.executemany("DELETE FROM kv WHERE key=?", ((k,) for k in obsolete))

    @staticmethod
    def _is_startup_backfill_only(existing_body_json: str, new_body_json: str, code: str, uid: str) -> bool:
        """True when new_body_json differs from existing_body_json solely by adding missing startup defaults."""
        if existing_body_json == new_body_json:
            return True
        try:
            prior = json.loads(existing_body_json)
            current = json.loads(new_body_json)
        except ValueError:
            return False
        if not isinstance(prior, dict) or not isinstance(current, dict):
            return False
        defaults: dict[str, Any] = {
            "displayId": code,
            "uuid": uid,
            "mode": "default",
            "allowed": [],
            "runner": False,
        }
        backfilled = dict(prior)
        for key, val in defaults.items():
            if key not in backfilled and key in current and current[key] == val:
                backfilled[key] = val
        return canonical(backfilled) == new_body_json

    def _put_thread(self, con, code, item, ids, *, force=False):
        uid = ids[code]
        if item.get("uuid", uid) != uid or item.get("displayId", code) != code:
            raise ValueError("Thread identity mismatch")
        body = canonical(thread_ids.links(item, ids))
        stamp = utc_stamp(item.get("updatedAt") or item.get("updated"))
        if not force:
            existing = con.execute("SELECT body_json FROM threads WHERE display_id=?", (code,)).fetchone()
            if existing is not None:
                if existing[0] == body:
                    return
                if self._is_startup_backfill_only(str(existing[0]), body, code, uid):
                    con.execute(
                        "UPDATE threads SET status=?, updated_at=?, body_json=? WHERE display_id=?",
                        (item.get("status"), stamp, body, code),
                    )
                    return
        con.execute("INSERT INTO threads (id, display_id, rev, status, updated_at, body_json) VALUES (?, ?, 1, ?, ?, ?) "
                    "ON CONFLICT(display_id) DO UPDATE SET rev=threads.rev+1, status=excluded.status, "
                    "updated_at=excluded.updated_at, body_json=excluded.body_json WHERE ? OR threads.body_json<>excluded.body_json",
                    (uid, code, item.get("status"), stamp, body, force))

    @staticmethod
    def _insert_lifecycle(con, source, uid, code, episode, kind, at, *, observed=None, message=None, run=None,
                          decision=None, pr=None, evidence=None):
        occurred = occurrence_time(at)
        if occurred is None and observed is None:
            return
        observed_at = occurrence_time(observed) or datetime.now(UTC).timestamp()
        identity = canonical([uid, episode, kind, message, run, decision, pr, None if run else occurred or observed_at])
        con.execute(
            "INSERT INTO lifecycle_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source, source_id) DO NOTHING",
            (source, identity, uid, code, episode, kind, occurred, observed_at, message, run, decision, pr,
             canonical(evidence or {})),
        )

    def _lifecycle_message(self, con, uid, item):
        tid = item["thread"]
        provenance = {key: item[key] for key in ("requestedBy", "entryChannel", "dispatchedBy", "requestMessageId",
                                                 "sourceMessageIds", "scheduledVia") if key in item}
        for field in ("requested", "received", "scheduled", "released", "enqueued"):
            self._insert_lifecycle(con, "message", uid, tid, item.get("lifecycleEpisode") or tid, field,
                                   item.get(field + "At"), message=item["id"], evidence=provenance)

    def _lifecycle_thread(self, con, uid, code, item):
        episode = item.get("episodeId") or code
        for field in ("accepted", "closed", "rejected", "lifecycleReopened"):
            kind = "reopened" if field == "lifecycleReopened" else field
            self._insert_lifecycle(con, "thread", uid, code, episode, kind, item.get(field + "At"),
                                   evidence={"outcome": item.get("outcome")})
        for did, point in (item.get("decisionPoints") or {}).items():
            facts = {k: point.get(k) for k in ("source", "decision")}
            for kind, at in (("decision-requested", point.get("requestedAt")), ("decided", point.get("decidedAt") or point.get("at")),
                             ("decision-applied", point.get("appliedAt") or (point.get("at") if point.get("source") == "orchestrator" else None))):
                self._insert_lifecycle(con, "decision", uid, code, point.get("episodeId") or episode, kind,
                                       at, decision=did, message=point.get("messageId"), evidence=facts)
        for ref, pr in (item.get("lifecyclePrs") or {}).items():
            facts = {k: pr.get(k) for k in ("head", "origin", "relationship", "state")}
            pr_episode = pr.get("episodeId") or episode
            for field in ("created", "merged"):
                self._insert_lifecycle(con, "pull-request", uid, code, pr_episode, "pr-" + field,
                                       pr.get(field + "At"), pr=ref, observed=pr.get("observedAt") if pr.get(field + "At") else None,
                                       evidence=facts)
            for field in ("closed", "reopened"):
                for at in pr.get(field + "Times") or ():
                    self._insert_lifecycle(con, "pull-request", uid, code, pr_episode, "pr-" + field, at, pr=ref,
                                           evidence=facts)
            if pr.get("observedAt"):
                self._insert_lifecycle(con, "pull-request", uid, code, pr_episode, "pr-observed", None,
                                       observed=pr["observedAt"], pr=ref, evidence=facts)
            if pr.get("reopenObservedAt"):
                self._insert_lifecycle(con, "pull-request", uid, code, pr_episode, "pr-reopen-observed", None,
                                       observed=pr["reopenObservedAt"], pr=ref, evidence=facts)

    def lifecycle_run(self, facts: dict[str, Any], kind: str, at: float, *, outcome: str | None = None) -> None:
        uid, tid = facts.get("threadUuid"), facts.get("threadDisplayId") or facts.get("thread")
        if not uid or not tid:
            return
        details: dict[str, Any] = {k: facts[k] for k in ("kind", "engine", "model", "effort", "where", "size", "sizeSource",
                                                       "serviceTier", "servedServiceTier") if k in facts}
        if outcome is not None:
            details["outcome"] = outcome
        with self._transaction() as con:
            self._insert_lifecycle(con, "run", uid, tid, facts.get("episodeId") or tid, kind, at,
                                   message=facts.get("msg"), run=facts.get("run"), evidence=details)

    def fleet_autoscale_value(self, key: str) -> str | None:
        """One timer or note of the fleet autoscaler (board/fleet_autoscale.py)."""
        with self._connection() as con:
            row = con.execute("SELECT value FROM fleet_autoscale_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put_fleet_autoscale_value(self, key: str, value: str | None) -> None:
        """Set one autoscaler value; None removes it."""
        with self._transaction() as con:
            if value is None:
                con.execute("DELETE FROM fleet_autoscale_state WHERE key=?", (key,))
            else:
                con.execute("INSERT INTO fleet_autoscale_state(key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def fleet_autoscale_keys(self, prefix: str) -> list[str]:
        """The autoscaler keys that start with `prefix`."""
        with self._connection() as con:
            rows = con.execute("SELECT key FROM fleet_autoscale_state WHERE substr(key, 1, ?)=? ORDER BY key",
                               (len(prefix), prefix)).fetchall()
        return [r[0] for r in rows]

    def add_fleet_decision(self, at: str, action: str, machine: str, reason: str, dry_run: bool) -> None:
        """Append one decision line of the autoscaler."""
        with self._transaction() as con:
            con.execute("INSERT INTO fleet_decisions(at, action, machine, reason, dry_run) VALUES (?, ?, ?, ?, ?)",
                        (at, action, machine, reason, int(dry_run)))

    def fleet_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        """The last `limit` decision lines, oldest first."""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute("SELECT at, action, machine, reason, dry_run FROM fleet_decisions "
                               "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows][::-1]

    def last_fleet_change_at(self) -> str | None:
        """When the fleet last really changed (a dry run never counts), as written."""
        with self._connection() as con:
            row = con.execute("SELECT at FROM fleet_decisions WHERE dry_run=0 AND action IN ('up', 'down') "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def last_fleet_decision(self) -> tuple[str, str, str] | None:
        """(action, machine, reason) of the newest decision line."""
        with self._connection() as con:
            row = con.execute("SELECT action, machine, reason FROM fleet_decisions ORDER BY id DESC LIMIT 1").fetchone()
        return (row[0], row[1], row[2]) if row else None

    def fleet_drain(self, name: str) -> dict[str, Any] | None:
        """The lifecycle's drain row of one machine (board/fleet_lifecycle.py)."""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM fleet_drains WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def put_fleet_drain(self, name: str, now: str, *, settled: bool) -> None:
        with self._transaction() as con:
            con.execute("INSERT OR IGNORE INTO fleet_drains(name, started_at) VALUES (?, ?)", (name, now))
            if settled:
                con.execute("UPDATE fleet_drains SET settled_at=? WHERE name=? AND settled_at=''", (now, name))

    def clear_fleet_drain(self, name: str) -> None:
        with self._transaction() as con:
            con.execute("DELETE FROM fleet_drains WHERE name=?", (name,))

    def add_fleet_snapshot(self, name: str, image: str, pinned_commit: str, now: str) -> dict[str, Any]:
        with self._transaction() as con:
            con.row_factory = sqlite3.Row
            cur = con.execute("INSERT INTO fleet_snapshots(name, image, pinned_commit, taken_at) VALUES (?, ?, ?, ?)",
                              (name, image, pinned_commit, now))
            return dict(con.execute("SELECT * FROM fleet_snapshots WHERE id=?", (cur.lastrowid,)).fetchone())

    def latest_fleet_snapshot(self, name: str) -> dict[str, Any] | None:
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM fleet_snapshots WHERE name=? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def read_only_launch_demand(path: Path) -> tuple[list[str], list[str]] | None:
        """Thread bodies and queued message bodies of a board database opened read-only; None when it cannot be
        read. The fleet autoscaler (board/fleet_autoscale.py) reads Main's demand this way."""
        try:
            con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return None
        with closing(con):
            try:
                threads = [r[0] for r in con.execute("SELECT body_json FROM threads")]
                queued = [r[0] for r in con.execute("SELECT body_json FROM messages WHERE state='queued'")]
            except sqlite3.Error:
                return None
        return threads, queued

    @staticmethod
    def read_only_kv(path: Path, key: str) -> str | None:
        """One kv value_json of a board database opened read-only; None when missing or unreadable."""
        try:
            con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return None
        with closing(con):
            try:
                row = con.execute("SELECT value_json FROM kv WHERE key=?", (key,)).fetchone()
            except sqlite3.Error:
                return None
        return row[0] if row else None

    def fleet_machines(self, name: str | None = None) -> list[dict[str, Any]]:
        """Rows of the fleet registry (board/fleet.py), by name; one name, or all of them."""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            if name is None:
                rows = con.execute("SELECT * FROM fleet_machines ORDER BY name").fetchall()
            else:
                rows = con.execute("SELECT * FROM fleet_machines WHERE name=?", (name,)).fetchall()
            return [dict(r) for r in rows]

    def put_fleet_machine(self, name: str, fields: dict[str, Any], now: str) -> None:
        """Insert or update one fleet row; only the known columns can be written."""
        unknown = set(fields) - set(self._FLEET_COLUMNS)
        if unknown:
            raise ValueError(f"unknown fleet columns: {sorted(unknown)}")
        with self._transaction() as con:
            con.execute("INSERT OR IGNORE INTO fleet_machines(name, state, created_at, updated_at) VALUES (?, ?, ?, ?)",
                        (name, fields.get("state", "created"), now, now))
            cols = sorted(fields)
            assignments = "".join(f"{c}=?, " for c in cols)
            con.execute(f"UPDATE fleet_machines SET {assignments}updated_at=? WHERE name=?",  # noqa: S608
                        (*(fields[c] for c in cols), now, name))

    # ------------------------------------------------- resources, policy_rules & resource_grants

    @staticmethod
    def _decode_resource(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "resource_id": str(row["resource_id"]),
            "kind": str(row["kind"]),
            "name": str(row["name"]),
            "uri": str(row["uri"] or ""),
            "owner_scope": str(row["owner_scope"] or "internal"),
            "environment_class": str(row["environment_class"] or "dev"),
            "policy_profile_id": str(row["policy_profile_id"] or ""),
            "secret_ref": str(row["secret_ref"] or ""),
            "monthly_budget_eur": None if row["monthly_budget_eur"] is None else float(row["monthly_budget_eur"]),
            "current_spend_eur": float(row["current_spend_eur"] or 0.0),
            "allowed_hosts": json.loads(row["allowed_hosts_json"] or "[]"),
            "meta": json.loads(row["meta_json"] or "{}"),
            "status": str(row["status"] or "active"),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def upsert_resource(self, record: dict[str, Any]) -> dict[str, Any]:
        stamp = utc_stamp()
        rid = str(record["resource_id"])
        with self._transaction() as con:
            existing = con.execute("SELECT created_at FROM resources WHERE resource_id=?", (rid,)).fetchone()
            created_at = str(existing[0]) if existing else str(record.get("created_at") or stamp)
            con.execute(
                """INSERT INTO resources (
                    resource_id, kind, name, uri, owner_scope, environment_class, policy_profile_id,
                    secret_ref, monthly_budget_eur, current_spend_eur, allowed_hosts_json, meta_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(resource_id) DO UPDATE SET
                    kind=excluded.kind,
                    name=excluded.name,
                    uri=excluded.uri,
                    owner_scope=excluded.owner_scope,
                    environment_class=excluded.environment_class,
                    policy_profile_id=excluded.policy_profile_id,
                    secret_ref=excluded.secret_ref,
                    monthly_budget_eur=excluded.monthly_budget_eur,
                    current_spend_eur=excluded.current_spend_eur,
                    allowed_hosts_json=excluded.allowed_hosts_json,
                    meta_json=excluded.meta_json,
                    status=excluded.status,
                    updated_at=excluded.updated_at""",
                (
                    rid,
                    str(record["kind"]),
                    str(record["name"]),
                    str(record.get("uri") or ""),
                    str(record.get("owner_scope") or "internal"),
                    str(record.get("environment_class") or "dev"),
                    str(record.get("policy_profile_id") or ""),
                    str(record.get("secret_ref") or ""),
                    record.get("monthly_budget_eur"),
                    float(record.get("current_spend_eur") or 0.0),
                    canonical(list(record.get("allowed_hosts") or [])),
                    canonical(dict(record.get("meta") or {})),
                    str(record.get("status") or "active"),
                    created_at,
                    stamp,
                ),
            )
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone()
            if row is None:
                raise RuntimeError(f"resource {rid!r} disappeared after upsert")
            return self._decode_resource(row)

    def get_resource(self, resource_id: str) -> dict[str, Any] | None:
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM resources WHERE resource_id=?", (resource_id,)).fetchone()
            return self._decode_resource(row) if row is not None else None

    def list_resources(
        self,
        *,
        kind: str = "",
        environment_class: str = "",
        owner_scope: str = "",
        status: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if environment_class:
            clauses.append("environment_class=?")
            params.append(environment_class)
        if owner_scope:
            clauses.append("owner_scope=?")
            params.append(owner_scope)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(f"SELECT * FROM resources{where} ORDER BY resource_id ASC", params).fetchall()  # noqa: S608
            return [self._decode_resource(r) for r in rows]

    def delete_resource(self, resource_id: str) -> bool:
        with self._transaction() as con:
            cur = con.execute("DELETE FROM resources WHERE resource_id=?", (resource_id,))
            return cur.rowcount > 0

    @staticmethod
    def _decode_policy_rule(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "rule_id": str(row["rule_id"]),
            "name": str(row["name"]),
            "scope_type": str(row["scope_type"]),
            "scope_value": str(row["scope_value"]),
            "resource_id": str(row["resource_id"] or ""),
            "action": str(row["action"]),
            "effect": str(row["effect"]),
            "priority": int(row["priority"]),
            "conditions": json.loads(row["conditions_json"] or "{}"),
            "enabled": bool(row["enabled"]),
            "created_by": str(row["created_by"] or "user"),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def upsert_policy_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        stamp = utc_stamp()
        rid = str(rule["rule_id"])
        with self._transaction() as con:
            existing = con.execute("SELECT created_at FROM policy_rules WHERE rule_id=?", (rid,)).fetchone()
            created_at = str(existing[0]) if existing else str(rule.get("created_at") or stamp)
            con.execute(
                """INSERT INTO policy_rules (
                    rule_id, name, scope_type, scope_value, resource_id, action, effect,
                    priority, conditions_json, enabled, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    name=excluded.name,
                    scope_type=excluded.scope_type,
                    scope_value=excluded.scope_value,
                    resource_id=excluded.resource_id,
                    action=excluded.action,
                    effect=excluded.effect,
                    priority=excluded.priority,
                    conditions_json=excluded.conditions_json,
                    enabled=excluded.enabled,
                    created_by=excluded.created_by,
                    updated_at=excluded.updated_at""",
                (
                    rid,
                    str(rule["name"]),
                    str(rule.get("scope_type") or "global"),
                    str(rule.get("scope_value") or "*"),
                    str(rule.get("resource_id") or ""),
                    str(rule["action"]),
                    str(rule["effect"]),
                    int(rule.get("priority", 100)),
                    canonical(dict(rule.get("conditions") or {})),
                    1 if rule.get("enabled", True) else 0,
                    str(rule.get("created_by") or "user"),
                    created_at,
                    stamp,
                ),
            )
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM policy_rules WHERE rule_id=?", (rid,)).fetchone()
            if row is None:
                raise RuntimeError(f"policy rule {rid!r} disappeared after upsert")
            return self._decode_policy_rule(row)

    def get_policy_rule(self, rule_id: str) -> dict[str, Any] | None:
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM policy_rules WHERE rule_id=?", (rule_id,)).fetchone()
            return self._decode_policy_rule(row) if row is not None else None

    def list_policy_rules(
        self,
        *,
        scope_type: str = "",
        resource_id: str = "",
        action: str = "",
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope_type:
            clauses.append("scope_type=?")
            params.append(scope_type)
        if resource_id:
            clauses.append("resource_id=?")
            params.append(resource_id)
        if action:
            clauses.append("action=?")
            params.append(action)
        if enabled_only:
            clauses.append("enabled=1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                f"SELECT * FROM policy_rules{where} ORDER BY priority ASC, rule_id ASC",  # noqa: S608
                params,
            ).fetchall()
            return [self._decode_policy_rule(r) for r in rows]

    def delete_policy_rule(self, rule_id: str) -> bool:
        with self._transaction() as con:
            cur = con.execute("DELETE FROM policy_rules WHERE rule_id=?", (rule_id,))
            return cur.rowcount > 0

    @staticmethod
    def _decode_resource_grant(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "grant_id": str(row["grant_id"]),
            "principal_id": str(row["principal_id"]),
            "resource_id": str(row["resource_id"]),
            "capability": str(row["capability"]),
            "lease_token_hash": str(row["lease_token_hash"]) if row["lease_token_hash"] is not None else None,
            "allowed_hosts": json.loads(row["allowed_hosts_json"] or "[]"),
            "allowed_methods": json.loads(row["allowed_methods_json"] or "[]"),
            "allowed_paths": json.loads(row["allowed_paths_json"] or "[]"),
            "budget_cap_eur": None if row["budget_cap_eur"] is None else float(row["budget_cap_eur"]),
            "spent_eur": float(row["spent_eur"] or 0.0),
            "status": str(row["status"] or "active"),
            "expires_at": str(row["expires_at"]) if row["expires_at"] else None,
            "revoked_at": str(row["revoked_at"]) if row["revoked_at"] else None,
            "meta": json.loads(row["meta_json"] or "{}"),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def upsert_resource_grant(self, grant: dict[str, Any]) -> dict[str, Any]:
        stamp = utc_stamp()
        gid = str(grant["grant_id"])
        with self._transaction() as con:
            existing = con.execute("SELECT created_at FROM resource_grants WHERE grant_id=?", (gid,)).fetchone()
            created_at = str(existing[0]) if existing else str(grant.get("created_at") or stamp)
            con.execute(
                """INSERT INTO resource_grants (
                    grant_id, principal_id, resource_id, capability, lease_token_hash,
                    allowed_hosts_json, allowed_methods_json, allowed_paths_json,
                    budget_cap_eur, spent_eur, status, expires_at, revoked_at, meta_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(grant_id) DO UPDATE SET
                    principal_id=excluded.principal_id,
                    resource_id=excluded.resource_id,
                    capability=excluded.capability,
                    lease_token_hash=excluded.lease_token_hash,
                    allowed_hosts_json=excluded.allowed_hosts_json,
                    allowed_methods_json=excluded.allowed_methods_json,
                    allowed_paths_json=excluded.allowed_paths_json,
                    budget_cap_eur=excluded.budget_cap_eur,
                    spent_eur=excluded.spent_eur,
                    status=excluded.status,
                    expires_at=excluded.expires_at,
                    revoked_at=excluded.revoked_at,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at""",
                (
                    gid,
                    str(grant["principal_id"]),
                    str(grant["resource_id"]),
                    str(grant["capability"]),
                    grant.get("lease_token_hash"),
                    canonical(list(grant.get("allowed_hosts") or [])),
                    canonical(list(grant.get("allowed_methods") or [])),
                    canonical(list(grant.get("allowed_paths") or [])),
                    grant.get("budget_cap_eur"),
                    float(grant.get("spent_eur") or 0.0),
                    str(grant.get("status") or "active"),
                    grant.get("expires_at"),
                    grant.get("revoked_at"),
                    canonical(dict(grant.get("meta") or {})),
                    created_at,
                    stamp,
                ),
            )
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM resource_grants WHERE grant_id=?", (gid,)).fetchone()
            if row is None:
                raise RuntimeError(f"resource grant {gid!r} disappeared after upsert")
            return self._decode_resource_grant(row)

    def get_resource_grant(self, grant_id: str) -> dict[str, Any] | None:
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM resource_grants WHERE grant_id=?", (grant_id,)).fetchone()
            return self._decode_resource_grant(row) if row is not None else None

    def get_resource_grant_by_lease_hash(self, lease_token_hash: str) -> dict[str, Any] | None:
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT * FROM resource_grants WHERE lease_token_hash=?",
                (lease_token_hash,),
            ).fetchone()
            return self._decode_resource_grant(row) if row is not None else None

    def list_resource_grants(
        self,
        *,
        principal_id: str = "",
        resource_id: str = "",
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if principal_id:
            clauses.append("principal_id=?")
            params.append(principal_id)
        if resource_id:
            clauses.append("resource_id=?")
            params.append(resource_id)
        if active_only:
            clauses.append("status='active' AND revoked_at IS NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                f"SELECT * FROM resource_grants{where} ORDER BY created_at DESC, grant_id ASC",  # noqa: S608
                params,
            ).fetchall()
            return [self._decode_resource_grant(r) for r in rows]

    def revoke_resource_grant(self, grant_id: str, revoked_at: str | None = None) -> bool:
        stamp = parse_strict_utc(revoked_at) if revoked_at else utc_stamp()
        with self._transaction() as con:
            cur = con.execute(
                "UPDATE resource_grants SET status='revoked', revoked_at=?, updated_at=? WHERE grant_id=?",
                (stamp, stamp, grant_id),
            )
            return cur.rowcount > 0

    def charge_resource_grant(self, grant_id: str, amount_eur: float) -> str:
        """Atomically add ``amount_eur`` to a grant's ``spent_eur`` and its resource's ``current_spend_eur``.

        Returns "" when charged, or why nothing was charged: "grant_inactive", "grant_budget_exhausted" (the charge
        would pass ``budget_cap_eur``) or "resource_budget_exhausted" (it would pass ``monthly_budget_eur``). Both rows
        change in one IMMEDIATE transaction, so concurrent requests can never overshoot a cap together."""
        amount = float(amount_eur)
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("charge amount must be a finite non-negative number")
        stamp = utc_stamp()
        with self._transaction() as con:
            row = con.execute(
                "SELECT resource_id, status, revoked_at, budget_cap_eur, spent_eur FROM resource_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            if row is None or row[1] != "active" or row[2]:
                return "grant_inactive"
            resource_id, cap, spent = str(row[0]), row[3], float(row[4] or 0.0)
            if cap is not None and spent + amount > float(cap) + 1e-9:
                return "grant_budget_exhausted"
            res = con.execute(
                "SELECT monthly_budget_eur, current_spend_eur FROM resources WHERE resource_id=?", (resource_id,)
            ).fetchone()
            if res is None:
                return "grant_inactive"
            if res[0] is not None and float(res[1] or 0.0) + amount > float(res[0]) + 1e-9:
                return "resource_budget_exhausted"
            con.execute(
                "UPDATE resource_grants SET spent_eur=spent_eur+?, updated_at=? WHERE grant_id=?",
                (amount, stamp, grant_id),
            )
            con.execute(
                "UPDATE resources SET current_spend_eur=current_spend_eur+?, updated_at=? WHERE resource_id=?",
                (amount, stamp, resource_id),
            )
            return ""

    def list_audit_events(self, *, kind: str = "", limit: int = 100) -> list[dict[str, Any]]:
        bound = max(1, min(1000, int(limit)))
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            if kind:
                rows = con.execute(
                    "SELECT * FROM audit_events WHERE kind=? ORDER BY seq DESC LIMIT ?",
                    (kind, bound),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM audit_events ORDER BY seq DESC LIMIT ?",
                    (bound,),
                ).fetchall()
            return [
                {
                    "seq": int(r["seq"]),
                    "event_id": str(r["event_id"]),
                    "thread_id": str(r["thread_id"] or ""),
                    "actor_principal_id": str(r["actor_principal_id"] or ""),
                    "effective_principal_id": str(r["effective_principal_id"] or ""),
                    "correlation_id": str(r["correlation_id"] or ""),
                    "causation_id": str(r["causation_id"] or ""),
                    "kind": str(r["kind"] or ""),
                    "payload": json.loads(r["payload_json"]) if r["payload_json"] else {},
                    "record_hash": str(r["record_hash"] or ""),
                    "created_at": str(r["created_at"] or ""),
                }
                for r in rows
            ]

    def get_thread(self, thread_id: str) -> tuple[dict[str, Any], int] | None:
        with self._connection() as con:
            con.execute("BEGIN")
            row = con.execute("SELECT body_json, rev FROM threads WHERE id=? OR display_id=?", (thread_id, thread_id)).fetchone()
            if not row:
                return None
            codes = {uid: code for code, uid in self._ids(con).items()}
            return thread_ids.links(json.loads(row[0]), codes), row[1]

    def read_message_row(self, row_id: str) -> dict[str, Any] | None:
        """Return the committed message body for one internal row id, or None."""
        with self._connection() as con:
            row = con.execute("SELECT body_json FROM messages WHERE id=?", (row_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def read_recent_messages(
        self,
        limits_by_thread: dict[str, int],
        *,
        active_states: tuple[str, ...] = (),
        before_seqs: dict[str, int] | None = None,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
        """Read non-deleted message counts and up to N recent (+ active) messages per thread on one connection."""
        by_tid: dict[str, list[dict[str, Any]]] = {}
        counts: dict[str, int] = {}
        with self._connection() as con:
            con.execute("BEGIN")
            ids = self._ids(con)
            codes = {uid: code for code, uid in ids.items()}
            for tid, cnt in con.execute(
                "SELECT thread_id, COUNT(*) FROM messages WHERE thread_id IS NOT NULL "
                "AND (state IS NULL OR state != 'deleted') GROUP BY thread_id"
            ):
                counts[tid if tid in limits_by_thread else codes[tid]] = int(cnt)
            want = [(tid, lim) for tid, lim in limits_by_thread.items() if lim > 0]
            if not want:
                return by_tid, counts
            legacy_row = con.execute("SELECT value_json FROM kv WHERE key='@message_views'").fetchone()
            legacy_proj = json.loads(legacy_row[0]) if legacy_row else None
            legacy_meta = legacy_proj.get("metadata") or {} if isinstance(legacy_proj, dict) else {}
            legacy_order = {rid: idx for idx, rid in enumerate(legacy_proj.get("order") or [])} if isinstance(legacy_proj, dict) else {}
            active_sql = (
                "SELECT id, seq, body_json FROM messages WHERE thread_id=? AND state IN ("  # noqa: S608
                + ",".join("?" for _ in active_states) + ")"
            ) if active_states else ""
            raw_by_tid: dict[str, dict[str, tuple[int, dict[str, Any]]]] = {}
            all_rids: list[str] = []
            for tid, lim in want:
                rows_map: dict[str, tuple[int, dict[str, Any]]] = {}
                before = (before_seqs or {}).get(tid)
                for rid, seq, body in con.execute(
                    "SELECT id, seq, body_json FROM messages WHERE thread_id=? "
                    "AND (state IS NULL OR state != 'deleted') AND (? IS NULL OR seq < ?) ORDER BY seq DESC LIMIT ?",
                    (ids.get(tid, tid), before, before, lim),
                ):
                    rows_map[str(rid)] = (int(seq), json.loads(body))
                if active_sql:
                    for rid, seq, body in con.execute(active_sql, (ids.get(tid, tid), *active_states)):
                        if str(rid) not in rows_map:
                            rows_map[str(rid)] = (int(seq), json.loads(body))
                if rows_map:
                    raw_by_tid[tid] = rows_map
                    all_rids.extend(rows_map.keys())
            view_overrides: dict[str, tuple[int, dict[str, Any]]] = {}
            for i in range(0, len(all_rids), 400):
                chunk = all_rids[i:i + 400]
                keys = [f"@view:{rid}" for rid in chunk]
                placeholders = ",".join("?" for _ in keys)
                for key, value in con.execute(
                    f"SELECT key, value_json FROM kv WHERE key IN ({placeholders})", keys  # noqa: S608
                ):
                    vseq, meta = json.loads(value)
                    view_overrides[key.removeprefix("@view:")] = (int(vseq), meta)
            for tid, rows_map in raw_by_tid.items():
                merged: list[tuple[int, dict[str, Any]]] = []
                for rid, (seq, item) in rows_map.items():
                    if rid in legacy_meta:
                        item = {**message_content(item), **legacy_meta[rid]}
                        seq = legacy_order.get(rid, seq)
                    if rid in view_overrides:
                        seq, meta = view_overrides[rid]
                        item = {**message_content(item), **meta}
                    merged.append((seq, item))
                merged.sort(key=lambda pair: pair[0])
                by_tid[tid] = [item for _, item in merged]
        return by_tid, counts

    def put_thread(self, thread_id: str, body: dict[str, Any], expected_rev: int) -> int:
        with self._transaction() as con:
            ids = self._ids(con)
            code = next((k for k, v in ids.items() if v == thread_id), thread_id)
            row = con.execute("SELECT rev FROM threads WHERE display_id=?", (code,)).fetchone()
            actual_rev = int(row[0]) if row else 0
            if actual_rev != expected_rev:
                raise RevisionConflict(thread_id, expected_rev=expected_rev, actual_rev=actual_rev)
            if code not in ids:
                ids[code] = thread_ids.identity(body.get("uuid"))
            self._put_thread(con, code, body, ids, force=True)
            return expected_rev + 1

    @staticmethod
    def _delivery(con, item):
        # The normal messages projection remains the only dispatcher. Record its state atomically.
        key = item["deliveryId"]
        envelope = canonical({k: item[k] for k in ("thread", "text", "attachments", "sendKey") if k in item})
        digest = hashlib.sha256(envelope.encode()).hexdigest()
        state = "waiting for remote turn" if item.get("remoteWait") and not item.get("dropped") else item["state"]
        con.execute("""INSERT INTO inbox(thread_id,seq,scope,principal_id,op,idempotency_key,request_hash,state,envelope_json,receipt_json,created_at)
                       VALUES ((SELECT id FROM threads WHERE display_id=?),(SELECT COALESCE(MAX(seq),0)+1 FROM inbox),'native',?,'deliver',?,?,?,?,?,?)
                       ON CONFLICT(scope,principal_id,op,idempotency_key) DO UPDATE SET state=excluded.state""",
                    (item["thread"], item["thread"], key, digest, state, envelope, canonical({"id": key}), utc_stamp(item.get("at"))))
        con.execute("""INSERT INTO outbox(delivery_id,target_board,thread_id,request_id,intent_sha256,envelope_json,outcome,updated_at)
                       VALUES (?,'subscription-cloud',(SELECT id FROM threads WHERE display_id=?),?,?,?,?,?)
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
            con.execute("INSERT INTO inbox (thread_id, seq, scope, principal_id, op, idempotency_key, request_hash, state, "
                        "envelope_json, receipt_json, created_at, retain_until, expires_at) VALUES ((SELECT id FROM threads WHERE display_id=?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (envelope.get("thread") if isinstance(envelope.get("thread"), str) else scope, seq, scope, principal_id, op, key, digest, "receiving" if receipt is None else "settled",
                         encoded, canonical(receipt), utc_stamp(),
                         (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z"), envelope.get("expires_at") if isinstance(envelope.get("expires_at"), str) else None))
            return seq

    def enqueue(self, seq: int, entry: dict[str, Any], receipt: dict[str, Any]) -> None:
        with self._transaction() as con:
            if not con.execute("UPDATE inbox SET thread_id=coalesce(thread_id,?), recovery_json=?, message_id=?, receipt_json=? WHERE seq=? AND state='receiving'",
                               ((entry.get("newThread") or {}).get("uuid"), canonical(entry), entry["message"]["id"], canonical(receipt), seq)).rowcount:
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

    def pending_recovery_entries(self, limit: int = 32) -> list[dict[str, Any]]:
        """Read bounded settled-admission pending inbox recovery rows without touching in-flight 'receiving' rows."""
        with self._connection() as con:
            rows = con.execute(
                "SELECT seq, message_id, recovery_json FROM inbox "
                "WHERE state='pending' AND recovery_json IS NOT NULL ORDER BY seq LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for seq, message_id, raw in rows:
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    out.append({"seq": int(seq), "message_id": str(message_id or ""), "entry": entry})
            return out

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
    def read_thread_bodies_readonly(path: Path) -> list[tuple[str, str]] | None:
        """(display id, body JSON) of every thread of a board.db opened read-only (another board's, maybe), or None
        when it cannot be read. Nothing is written, no table is made."""
        try:
            con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return None
        try:
            return [(str(code), str(body)) for code, body in con.execute("SELECT display_id, body_json FROM threads")]
        except sqlite3.Error:
            return None
        finally:
            con.close()

    @staticmethod
    def lifecycle_snapshot(path: Path, *, reconcile: bool = False) -> tuple[list[tuple[str, str]], list[dict[str, Any]], dict[str, Any]] | None:
        """Read threads and the lifecycle ledger at one SQLite transaction boundary."""
        try:
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as con:
                con.execute("BEGIN")
                # The row id is the thread's identity; a body written before identities were attached has none.
                threads = list(con.execute("SELECT display_id, json_set(body_json, '$.uuid', id) FROM threads"))
                tables = {name for name, in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                con.row_factory = sqlite3.Row
                events = [dict(row) for row in con.execute(
                    "SELECT e.* FROM lifecycle_events e JOIN threads t ON t.id=e.thread_id "
                    "ORDER BY observed_at, source, source_id"
                )] if "lifecycle_events" in tables else []
                rows = {}
                if reconcile:
                    for table in ("inbox", "messages"):
                        rows[table] = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if table in tables else 0  # noqa: S608
                return threads, events, rows
        except sqlite3.Error:
            return None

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
    def read_legacy_cloud_receipt_index(db_path: Path, fence_path: Path) -> list[tuple[str, str, str]]:
        """Read all rows from a legacy cloud-requests/history.sqlite3 index after verifying its fence."""
        if fence_path.exists() and not db_path.exists():
            raise sqlite3.DatabaseError("cloud request replay index is missing; restore it before cleanup")
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            SqliteBoardStore._verify_cloud_receipt_fence(con, fence_path)
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipts'").fetchone() is None:
                return []
            return [(str(k), str(key), str(payload))
                    for k, key, payload in con.execute("SELECT kind, key, payload FROM receipts").fetchall()]
        finally:
            con.close()

    def get_active_cloud_guard(self, thread_hash: str) -> dict[str, Any] | None:
        with self._connection() as con:
            row = con.execute(
                "SELECT id, coalesce((SELECT display_id FROM threads WHERE id=runs.thread_id),thread_id), "
                "thread_hash, run_id, message_id, state, rev, created_at, updated_at, payload_json "
                "FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row[0], "thread_id": row[1], "thread_hash": row[2], "run_id": row[3],
                "message_id": row[4], "state": row[5], "rev": row[6], "created_at": row[7],
                "updated_at": row[8], "payload_json": row[9],
            }

    def has_active_cloud_guard(self, thread_hash: str) -> bool:
        with self._connection() as con:
            return con.execute(
                "SELECT 1 FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone() is not None

    def list_active_cloud_guards(self, limit: int = 32) -> list[dict[str, Any]]:
        """Return bounded active cloud guards ordered oldest-updated first for watchdog inspection."""
        with self._connection() as con:
            rows = con.execute(
                "SELECT id, coalesce((SELECT display_id FROM threads WHERE id=runs.thread_id),thread_id), "
                "thread_hash, run_id, message_id, state, rev, created_at, updated_at, payload_json "
                "FROM runs WHERE kind='guard' AND state='active' ORDER BY updated_at ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [
                {
                    "id": row[0], "thread_id": row[1], "thread_hash": row[2], "run_id": row[3],
                    "message_id": row[4], "state": row[5], "rev": row[6], "created_at": row[7],
                    "updated_at": row[8], "payload_json": row[9],
                }
                for row in rows
            ]

    def cloud_message_seen(self, thread_hash: str, msg_hash: str) -> bool:
        with self._connection() as con:
            return con.execute(
                "SELECT 1 FROM runs WHERE id=? AND kind='message'",
                (f"msg:{thread_hash}-{msg_hash}",),
            ).fetchone() is not None

    def get_cloud_message_receipt(self, thread_hash: str, msg_hash: str) -> dict[str, Any] | None:
        """Return the stored JSON receipt for a completed cloud message, or None."""
        with self._connection() as con:
            row = con.execute(
                "SELECT payload_json FROM runs WHERE id=? AND kind='message'",
                (f"msg:{thread_hash}-{msg_hash}",),
            ).fetchone()
            if not row or not row[0]:
                return None
            try:
                record = json.loads(row[0])
            except ValueError:
                return None
            return record if isinstance(record, dict) else None

    def cloud_run_retired(self, thread_hash: str, run_hash: str) -> bool:
        with self._connection() as con:
            return con.execute(
                "SELECT 1 FROM runs WHERE id=? AND kind='run' AND released_at IS NOT NULL",
                (f"run:{thread_hash}-{run_hash}",),
            ).fetchone() is not None

    def get_cloud_run_record(self, thread_hash: str, run_hash: str) -> dict[str, Any] | None:
        with self._connection() as con:
            row = con.execute(
                "SELECT id, thread_id, run_id, state, rev, created_at, updated_at, released_at, payload_json "
                "FROM runs WHERE id=? AND kind='run'",
                (f"run:{thread_hash}-{run_hash}",),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row[0], "thread_id": row[1], "run_id": row[2], "state": row[3],
                "rev": row[4], "created_at": row[5], "updated_at": row[6],
                "released_at": row[7], "payload_json": row[8],
            }

    def claim_cloud_guard(
        self,
        thread_id: str,
        thread_hash: str,
        run_id: str,
        run_hash: str,
        message_id: str,
        msg_hash: str,
        record: dict[str, Any],
    ) -> None:
        stamp = utc_stamp()
        encoded = canonical(record)
        provider = str(record.get("provider") or CODEX)
        guard_id = f"guard:{thread_hash}:{uuid.uuid4().hex}"
        with self._transaction() as con:
            if con.execute(
                "SELECT 1 FROM runs WHERE id=? AND kind='run'",
                (f"run:{thread_hash}-{run_hash}",),
            ).fetchone() is not None:
                raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
            if con.execute(
                "SELECT 1 FROM runs WHERE id=? AND kind='message'",
                (f"msg:{thread_hash}-{msg_hash}",),
            ).fetchone() is not None:
                raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
            if con.execute(
                "SELECT 1 FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone() is not None:
                raise FileExistsError("another run owns this thread")
            try:
                con.execute(
                    "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, 'guard', 'active', ?, 1, ?, ?, NULL, ?)",
                    (guard_id, thread_id, thread_hash, run_id, message_id, provider, stamp, stamp, encoded),
                )
            except sqlite3.IntegrityError as exc:
                raise FileExistsError("another run owns this thread") from exc

    def update_cloud_guard(self, thread_hash: str, facts: dict[str, Any]) -> dict[str, Any]:
        with self._transaction() as con:
            row = con.execute(
                "SELECT id, payload_json, thread_id, run_id, message_id FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone()
            if not row:
                raise FileNotFoundError("no active cloud guard")
            record = json.loads(row[1])
            if not isinstance(record, dict):
                raise ValueError("active cloud guard payload is damaged")
            if "watcher_pid" in facts and "watcher_started" not in facts and facts["watcher_pid"] != record.get("watcher_pid"):
                record.pop("watcher_started", None)
            record.update(facts)
            stamp = utc_stamp()
            con.execute(
                "UPDATE runs SET thread_id=?, run_id=?, message_id=?, rev=rev+1, updated_at=?, payload_json=? WHERE id=?",
                (str(record.get("thread") or row[2] or ""), str(record.get("run") or row[3] or ""),
                 str(record.get("message") or row[4] or ""), stamp, canonical(record), row[0]),
            )
            return record

    @staticmethod
    def guard_row_version(row_id: str, rev: int, state: str, payload_json: str) -> str:
        """Deterministic digest of a single active guard row and revision."""
        return hashlib.sha256(canonical([row_id, rev, state, payload_json]).encode()).hexdigest()

    def complete_cloud_guard(
        self,
        thread_hash: str,
        *,
        expected_run: str | None = None,
        expected_version: str | None = None,
    ) -> dict[str, Any] | None:
        with self._transaction() as con:
            row = con.execute(
                "SELECT id, rev, state, run_id, payload_json FROM runs "
                "WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone()
            if not row:
                if expected_run is not None or expected_version is not None:
                    return None
                raise FileNotFoundError("no active cloud guard")
            if expected_version is not None:
                if self.guard_row_version(row[0], row[1], row[2], row[4]) != expected_version:
                    return None
            record = json.loads(row[4])
            if not isinstance(record, dict):
                raise ValueError("active cloud guard payload is damaged")
            guard_run = str(record.get("run") or row[3] or "")
            if expected_run is not None and guard_run != expected_run:
                return None
            message = str(record["message"])
            record["status"] = "completed"
            stamp = utc_stamp()
            encoded = canonical(record)
            msg_hash = hashlib.sha256(message.encode()).hexdigest()
            con.execute(
                "INSERT OR IGNORE INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                "rev, created_at, updated_at, released_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, 'message', 'completed', ?, 1, ?, ?, ?, ?)",
                (f"msg:{thread_hash}-{msg_hash}", str(record.get("thread") or ""), thread_hash,
                 str(record.get("run") or ""), message, str(record.get("provider") or CODEX),
                 stamp, stamp, stamp, encoded),
            )
            con.execute(
                "UPDATE runs SET state='completed', rev=rev+1, updated_at=?, released_at=?, payload_json=? "
                "WHERE id=? AND rev=?",
                (stamp, stamp, encoded, row[0], row[1]),
            )
            return record

    def stage_abandon_cloud_guard(
        self,
        thread_id: str,
        thread_hash: str,
        run_id: str,
        run_hash: str,
        record: dict[str, Any],
        message_ids: list[str],
        *,
        damaged: bool = False,
    ) -> None:
        stamp = utc_stamp(record.get("at"))
        provider = str(record.get("provider") or CODEX)
        with self._transaction() as con:
            row = con.execute(
                "SELECT id, payload_json FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone()
            audit_record = dict(record)
            if row is None:
                encoded_guard = canonical(audit_record)
                con.execute(
                    "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, 'guard', 'active', ?, 1, ?, ?, NULL, ?)",
                    (f"guard:{thread_hash}:{uuid.uuid4().hex}", thread_id, thread_hash, run_id,
                     str(audit_record.get("message") or ""), provider, stamp, stamp, encoded_guard),
                )
            elif damaged:
                audit_record["damaged_payload"] = row[1]
                encoded_guard = canonical(audit_record)
                con.execute(
                    "UPDATE runs SET thread_id=?, run_id=?, message_id=?, rev=rev+1, updated_at=?, payload_json=? WHERE id=?",
                    (thread_id, run_id, str(audit_record.get("message") or ""), stamp, encoded_guard, row[0]),
                )
            encoded_audit = canonical(audit_record)
            con.execute(
                "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                "rev, created_at, updated_at, released_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, 'run', 'abandoning', ?, 1, ?, ?, NULL, ?) "
                "ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id, run_id=excluded.run_id, "
                "message_id=excluded.message_id, state='abandoning', rev=runs.rev+1, updated_at=excluded.updated_at, "
                "payload_json=excluded.payload_json",
                (f"run:{thread_hash}-{run_hash}", thread_id, thread_hash, run_id,
                 str(audit_record.get("message") or ""), provider, stamp, stamp, encoded_audit),
            )
            for mid in message_ids:
                msg_hash = hashlib.sha256(mid.encode()).hexdigest()
                tombstone = canonical({"thread": thread_id, "message": mid, "run": run_id,
                                       "provider": provider, "status": "abandoned", "at": audit_record.get("at") or stamp})
                con.execute(
                    "INSERT OR IGNORE INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, 'message', 'abandoned', ?, 1, ?, ?, ?, ?)",
                    (f"msg:{thread_hash}-{msg_hash}", thread_id, thread_hash, run_id, mid,
                     provider, stamp, stamp, stamp, tombstone),
                )

    def staged_cloud_abandons(self, thread_hash: str | None = None, run_hash: str | None = None) -> list[dict[str, Any]]:
        """Abandonments whose audit and tombstones were saved but whose guard was not released yet (state
        'abandoning'), optionally of one thread's guard and one run."""
        query = "SELECT id, thread_id, thread_hash, run_id, payload_json FROM runs WHERE kind='run' AND state='abandoning'"
        args: tuple[str, ...] = ()
        if thread_hash is not None and run_hash is not None:
            query += " AND id=?"
            args = (f"run:{thread_hash}-{run_hash}",)
        with self._connection() as con:
            rows = con.execute(query + " ORDER BY created_at, id", args).fetchall()
        out = []
        for row in rows:
            try:
                record = json.loads(row[4])
            except ValueError:
                continue
            if isinstance(record, dict):
                out.append({"id": row[0], "thread_id": row[1], "thread_hash": row[2], "run_id": row[3], "record": record})
        return out

    def finish_abandon_cloud_guard(self, thread_hash: str, expected_run: str, run_hash: str) -> str:
        with self._transaction() as con:
            guard_row = con.execute(
                "SELECT id, payload_json FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone()
            audit_row = con.execute(
                "SELECT id, payload_json FROM runs WHERE id=? AND kind='run'",
                (f"run:{thread_hash}-{run_hash}",),
            ).fetchone()
            if not guard_row or not audit_row:
                return "abandonment could not finish; admission remains blocked"
            try:
                guard_rec = json.loads(guard_row[1])
                audit_rec = json.loads(audit_row[1])
            except ValueError:
                return "abandonment could not finish; admission remains blocked"
            if (not isinstance(guard_rec, dict) or not isinstance(audit_rec, dict)
                    or guard_rec.get("run") != expected_run or audit_rec.get("run") != expected_run
                    or not (audit_rec.get("by") == "user" or str(audit_rec.get("by") or "").startswith("supervisor:"))):
                return "the request changed while abandonment was saved; admission remains blocked"
            stamp = utc_stamp()
            con.execute(
                "UPDATE runs SET state='abandoned', rev=rev+1, updated_at=?, released_at=? WHERE id=?",
                (stamp, stamp, audit_row[0]),
            )
            con.execute(
                "UPDATE runs SET state='abandoned', rev=rev+1, updated_at=?, released_at=? WHERE id=?",
                (stamp, stamp, guard_row[0]),
            )
            return ""

    def release_cloud_guard(
        self,
        thread_id: str,
        thread_hash: str,
        run_id: str,
        run_hash: str,
        *,
        state: str,
        reason: str,
        audit_extra: dict[str, Any] | None = None,
        require_pre_receipt: bool = False,
        expected_run: str | None = None,
        expected_version: str | None = None,
    ) -> bool:
        with self._transaction() as con:
            guard_row = con.execute(
                "SELECT id, rev, state, run_id, payload_json FROM runs "
                "WHERE thread_hash=? AND kind='guard' AND state='active'",
                (thread_hash,),
            ).fetchone()
            if not guard_row:
                return require_pre_receipt
            if expected_version is not None:
                if self.guard_row_version(guard_row[0], guard_row[1], guard_row[2], guard_row[4]) != expected_version:
                    return False
            try:
                record = json.loads(guard_row[4])
            except ValueError:
                if require_pre_receipt:
                    return False
                record = {}
            if not isinstance(record, dict):
                if require_pre_receipt:
                    return False
                record = {}
            guard_run = str(record.get("run") or guard_row[3] or "")
            if expected_run is not None:
                if guard_run != expected_run:
                    return False
            elif guard_run and run_id and not (state == "dismissed" and run_id == "done") and guard_run != run_id:
                return False
            if require_pre_receipt and (record.get("turn") or record.get("client_message")):
                return False
            stamp = utc_stamp()
            observer_abandon = state == "abandoned" and (audit_extra or {}).get("by") == "observer"
            if observer_abandon or state == "paused":
                # Automatic retirement must fence just this submission in the same
                # transaction as the version-checked release, leaving later turns eligible.
                mid = record.get("message")
                if not expected_version or not mid or record.get("status") == "refused-active":
                    return False
                if observer_abandon and (record.get("session") or record.get("turn") or record.get("client_message")):
                    return False
                if state == "paused" and (not expected_run or not record.get("session") or record.get("thread") != thread_id):
                    return False
                tombstone = canonical({"thread": thread_id, "message": mid, "run": run_id,
                                       "provider": CODEX, "status": state, "at": stamp})
                con.execute(
                    "INSERT OR IGNORE INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, 'message', ?, ?, 1, ?, ?, ?, ?)",
                    (f"msg:{thread_hash}-{hashlib.sha256(mid.encode()).hexdigest()}", thread_id, thread_hash,
                     run_id, mid, state, CODEX, stamp, stamp, stamp, tombstone),
                )
            effective_run = guard_run or run_id or ""
            effective_run_hash = run_hash if effective_run == run_id else hashlib.sha256(effective_run.encode()).hexdigest()
            audit = {**record, "thread": record.get("thread") or thread_id, "run": effective_run,
                     "status": state, "reason": reason, "at": stamp, **(audit_extra or {})}
            encoded_audit = canonical(audit)
            provider = str(audit.get("provider") or CODEX)
            con.execute(
                "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                "rev, created_at, updated_at, released_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, 'run', ?, ?, 1, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET state=excluded.state, rev=runs.rev+1, "
                "updated_at=excluded.updated_at, released_at=COALESCE(runs.released_at, excluded.released_at), "
                "payload_json=excluded.payload_json",
                (f"run:{thread_hash}-{effective_run_hash}", thread_id, thread_hash, effective_run,
                 str(audit.get("message") or ""), state, provider, stamp, stamp, stamp, encoded_audit),
            )
            con.execute(
                "UPDATE runs SET state=?, rev=rev+1, updated_at=?, released_at=? WHERE id=? AND rev=?",
                (state, stamp, stamp, guard_row[0], guard_row[1]),
            )
            return True

    def read_all_cloud_runs(self) -> list[dict[str, Any]]:
        """Read all rows from runs in one consistent read transaction (used for rollback export)."""
        with self._connection() as con:
            rows = con.execute(
                "SELECT id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                "rev, created_at, updated_at, released_at, payload_json, compacted "
                "FROM runs ORDER BY created_at, id"
            ).fetchall()
            return [
                {
                    "id": row[0], "thread_id": row[1], "thread_hash": row[2], "run_id": row[3],
                    "message_id": row[4], "kind": row[5], "state": row[6], "provider": row[7],
                    "rev": row[8], "created_at": row[9], "updated_at": row[10],
                    "released_at": row[11], "payload_json": row[12], "compacted": int(row[13]),
                }
                for row in rows
            ]

    def import_legacy_cloud_runs(self, rows: list[dict[str, Any]]) -> list[bool]:
        """Atomically migrate legacy cloud-requests files/index rows into the runs table.

        Returns a per-row boolean indicating whether the row is safely durable in board.db
        (inserted now, already identically present, or already retired/completed) so the caller
        may unlink clean legacy files without reimporting completed guards.
        """
        if not rows:
            return []
        safe: list[bool] = []
        with self._transaction() as con:
            for item in rows:
                kind = str(item["kind"])
                thread_hash = str(item["thread_hash"])
                state = str(item["state"])
                payload_json = str(item["payload_json"])
                stamp = utc_stamp(item.get("updated_at") or item.get("created_at"))
                created = utc_stamp(item.get("created_at") or stamp)
                released = utc_stamp(item["released_at"]) if item.get("released_at") else None
                compacted = 1 if item.get("compacted") else 0
                if not compacted:
                    try:
                        parsed = json.loads(payload_json)
                        if isinstance(parsed, dict) and parsed.get("_compact"):
                            compacted = 1
                    except ValueError:
                        pass
                row_id = str(item["id"])
                run_id = str(item.get("run_id") or "")
                message_id = str(item.get("message_id") or "")
                if kind == "guard" and state == "active":
                    by_id = con.execute(
                        "SELECT state, payload_json FROM runs WHERE id=?",
                        (row_id,),
                    ).fetchone()
                    if by_id is not None:
                        safe.append(by_id[0] != "active" or by_id[1] == payload_json)
                        continue
                    existing = con.execute(
                        "SELECT payload_json FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'",
                        (thread_hash,),
                    ).fetchone()
                    if existing is not None:
                        safe.append(existing[0] == payload_json)
                        continue
                    if message_id:
                        msg_hash = hashlib.sha256(message_id.encode()).hexdigest()
                        if con.execute(
                            "SELECT 1 FROM runs WHERE id=? AND kind='message'",
                            (f"msg:{thread_hash}-{msg_hash}",),
                        ).fetchone() is not None:
                            safe.append(True)
                            continue
                    if run_id:
                        run_hash = hashlib.sha256(run_id.encode()).hexdigest()
                        if con.execute(
                            "SELECT 1 FROM runs WHERE id=? AND kind='run' AND released_at IS NOT NULL",
                            (f"run:{thread_hash}-{run_hash}",),
                        ).fetchone() is not None:
                            safe.append(True)
                            continue
                    if run_id and con.execute(
                        "SELECT 1 FROM runs WHERE thread_hash=? AND kind='guard' AND state<>'active' AND run_id=?",
                        (thread_hash, run_id),
                    ).fetchone() is not None:
                        safe.append(True)
                        continue
                    if message_id and con.execute(
                        "SELECT 1 FROM runs WHERE thread_hash=? AND kind='guard' AND state<>'active' AND message_id=?",
                        (thread_hash, message_id),
                    ).fetchone() is not None:
                        safe.append(True)
                        continue
                cur = con.execute(
                    "INSERT OR IGNORE INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json, compacted) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                    (row_id, str(item.get("thread_id") or ""), thread_hash, run_id,
                     message_id, kind, state, str(item.get("provider") or CODEX),
                     created, stamp, released, payload_json, compacted),
                )
                if cur.rowcount == 1:
                    safe.append(True)
                elif kind == "run" and released is not None:
                    con.execute(
                        "UPDATE runs SET state=?, released_at=COALESCE(released_at, ?), updated_at=?, "
                        "compacted=MAX(compacted, ?) WHERE id=? AND released_at IS NULL",
                        (state, released, stamp, compacted, row_id),
                    )
                    safe.append(True)
                else:
                    safe.append(kind in ("message", "run"))
        return safe

    def compact_cloud_runs(self, cutoff_iso: str, batch: int = 500) -> int:
        """Compact old full receipts in runs while preserving permanent replay/audit identity."""
        count = 0
        with self._transaction() as con:
            rows = con.execute(
                "SELECT id, kind, payload_json FROM runs "
                "WHERE compacted = 0 "
                "AND state IN ('completed', 'abandoned', 'released', 'dismissed', 'reconciled', 'paused') "
                "AND released_at IS NOT NULL AND updated_at <= ? "
                "AND CASE WHEN json_valid(payload_json) AND json_type(payload_json) = 'object' "
                "THEN COALESCE(json_extract(payload_json, '$._compact'), 0) ELSE 1 END != 1 "
                "ORDER BY updated_at, id LIMIT ?",
                (cutoff_iso, batch),
            ).fetchall()
            for row_id, kind, payload_json in rows:
                try:
                    record = json.loads(payload_json)
                except ValueError:
                    con.execute("UPDATE runs SET compacted=1 WHERE id=?", (row_id,))
                    continue
                if not isinstance(record, dict) or record.get("_compact"):
                    con.execute("UPDATE runs SET compacted=1 WHERE id=?", (row_id,))
                    continue
                keep: tuple[str, ...] = (
                    ("thread", "message", "run", "status", "at") if kind == "message"
                    else ("thread", "run", "session", "provider", "by", "reason", "at", "remote_status", "status", "turn")
                )
                minimal = {k: record[k] for k in keep if k in record}
                minimal["_compact"] = True
                encoded = canonical(minimal)
                if encoded != payload_json:
                    con.execute(
                        "UPDATE runs SET payload_json=?, compacted=1, rev=rev+1 WHERE id=?",
                        (encoded, row_id),
                    )
                    count += 1
                else:
                    con.execute("UPDATE runs SET compacted=1 WHERE id=?", (row_id,))
        return count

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
                con.execute("INSERT OR REPLACE INTO receipts VALUES (?,?,?)", row)

    # ---- SQLite Phase 3: Multi-VPS Federation (outbox, coalesced changes, remote_threads) -------------------------

    @staticmethod
    def _next_kv_seq(con: sqlite3.Connection, key: str, fallback_floor: int = 0) -> int:
        row = con.execute("SELECT value_json FROM kv WHERE key=?", (key,)).fetchone()
        current = int(json.loads(row[0])) if row else 0
        nxt = max(current, int(fallback_floor)) + 1
        stamp = utc_stamp()
        con.execute(
            "INSERT INTO kv (key, rev, updated_at, value_json) VALUES (?, 1, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET rev=kv.rev+1, updated_at=excluded.updated_at, value_json=excluded.value_json",
            (key, stamp, canonical(nxt)),
        )
        return nxt

    @staticmethod
    def _row_to_outbox(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "delivery_id": str(row[0]),
            "target_board": str(row[1] or ""),
            "thread_id": str(row[2] or ""),
            "request_id": str(row[3] or ""),
            "expected_rev": int(row[4]) if row[4] is not None else None,
            "intent_sha256": str(row[5] or ""),
            "envelope": json.loads(row[6]) if row[6] else {},
            "outcome": str(row[7] or "pending"),
            "attempts": int(row[8] or 0),
            "next_attempt_at": str(row[9]) if row[9] else None,
            "expires_at": str(row[10]) if row[10] else None,
            "receipt": json.loads(row[11]) if row[11] else None,
            "updated_at": str(row[12] or ""),
        }

    def federation_load(self) -> dict[str, int]:
        """Count work once, including dispatches still in transit or awaiting the next mirror poll."""
        with self._connection() as con:
            rows = con.execute("""
                SELECT board_id, COUNT(*) FROM (
                    SELECT board_id, thread_id FROM remote_threads
                    WHERE thread_id != 'ORCH' AND (status IN ('working','running')
                        OR json_extract(summary_json, '$.run') = 'running'
                        OR json_extract(summary_json, '$.queued') = 1)
                    UNION
                    SELECT target_board, thread_id FROM outbox o
                    WHERE request_id LIKE 'fleet:%' AND json_extract(envelope_json, '$.op') = 'thread.dispatch'
                        AND (outcome IN ('pending','retry') OR
                             (outcome='acked' AND datetime(updated_at) >= datetime('now', '-5 minutes')
                              AND NOT EXISTS (SELECT 1 FROM remote_threads r
                                              WHERE r.board_id=o.target_board AND r.thread_id=o.thread_id)))
                ) GROUP BY board_id
            """)
            return {str(board): int(count) for board, count in rows}

    def federation_target(self, request_id: str) -> str:
        with self._connection() as con:
            row = con.execute("SELECT target_board FROM outbox WHERE request_id=? AND delivery_id LIKE 'obx-%'",
                              (request_id,)).fetchone()
            return str(row[0]) if row else ""

    def enqueue_outbox(
        self,
        target_board: str,
        thread_id: str,
        request_id: str,
        envelope: dict[str, Any],
        *,
        expected_rev: int | None = None,
        expires_at: str | None = None,
        expires_at_from_ttl: float | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        """Persist a durable outbox delivery with per-target monotonic ordering and idempotency."""
        encoded = canonical(envelope)
        stamp = utc_stamp(now)
        exp = parse_strict_utc(expires_at) if expires_at is not None else None
        if expires_at_from_ttl is not None:
            intent_basis = canonical({
                "envelope": envelope,
                "expected_rev": expected_rev,
                "ttl_s": round(float(expires_at_from_ttl), 3),
            })
        else:
            intent_basis = canonical({
                "envelope": envelope,
                "expected_rev": expected_rev,
                "expires_at": exp,
            })
        digest = hashlib.sha256(intent_basis.encode()).hexdigest()
        with self._transaction() as con:
            existing = con.execute(
                "SELECT delivery_id, target_board, thread_id, request_id, expected_rev, intent_sha256, "
                "envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at "
                "FROM outbox WHERE target_board=? AND request_id=? AND delivery_id LIKE 'obx-%'",
                (target_board, request_id),
            ).fetchone()
            if existing is not None:
                if str(existing[5] or "") != digest:
                    raise IdempotencyConflict(request_id)
                return self._row_to_outbox(existing)
            # Master API ids span targets. BEGIN IMMEDIATE serializes competing placements even across processes.
            if request_id.startswith("fleet:") and con.execute(
                "SELECT 1 FROM outbox WHERE request_id=? AND delivery_id LIKE 'obx-%'", (request_id,)
            ).fetchone():
                raise IdempotencyConflict(request_id)
            seq = self._next_kv_seq(con, "@outbox_seq")
            delivery_id = f"obx-{seq:016d}-{uuid.uuid4().hex[:8]}"
            con.execute(
                "INSERT INTO outbox (delivery_id, target_board, thread_id, request_id, expected_rev, "
                "intent_sha256, envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, NULL, ?)",
                (delivery_id, target_board, thread_id, request_id, expected_rev, digest, encoded, stamp, exp, stamp),
            )
            row = con.execute(
                "SELECT delivery_id, target_board, thread_id, request_id, expected_rev, intent_sha256, "
                "envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at "
                "FROM outbox WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("inserted outbox row disappeared")
            return self._row_to_outbox(row)

    def get_outbox_item(self, delivery_id: str) -> dict[str, Any] | None:
        with self._connection() as con:
            row = con.execute(
                "SELECT delivery_id, target_board, thread_id, request_id, expected_rev, intent_sha256, "
                "envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at "
                "FROM outbox WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            return self._row_to_outbox(row) if row else None

    def list_outbox(
        self,
        *,
        target_board: str | None = None,
        outcomes: tuple[str, ...] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["delivery_id LIKE 'obx-%'"]
        params: list[Any] = []
        if target_board is not None:
            clauses.append("target_board=?")
            params.append(target_board)
        if outcomes:
            clauses.append("outcome IN (" + ",".join("?" for _ in outcomes) + ")")
            params.extend(outcomes)
        params.append(max(1, int(limit)))
        sql = (
            "SELECT delivery_id, target_board, thread_id, request_id, expected_rev, intent_sha256, "
            "envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at "
            "FROM outbox WHERE " + " AND ".join(clauses) + " ORDER BY delivery_id ASC LIMIT ?"
        )
        with self._connection() as con:
            return [self._row_to_outbox(row) for row in con.execute(sql, params).fetchall()]

    def list_outbox_targets(self) -> list[str]:
        with self._connection() as con:
            rows = con.execute(
                "SELECT DISTINCT target_board FROM outbox "
                "WHERE delivery_id LIKE 'obx-%' AND outcome IN ('pending', 'retry') "
                "ORDER BY target_board ASC"
            ).fetchall()
            return [str(r[0]) for r in rows if r[0]]

    def peek_outbox_head(self, target_board: str) -> dict[str, Any] | None:
        """Return the earliest non-terminal delivery for target_board (strict per-target FIFO)."""
        with self._connection() as con:
            row = con.execute(
                "SELECT delivery_id, target_board, thread_id, request_id, expected_rev, intent_sha256, "
                "envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at "
                "FROM outbox WHERE target_board=? AND delivery_id LIKE 'obx-%' "
                "AND outcome IN ('pending', 'retry') ORDER BY delivery_id ASC LIMIT 1",
                (target_board,),
            ).fetchone()
            return self._row_to_outbox(row) if row else None

    def complete_outbox(
        self,
        delivery_id: str,
        outcome: str,
        receipt: dict[str, Any],
        *,
        increment_attempt: bool = True,
        now: str | None = None,
    ) -> bool:
        stamp = utc_stamp(now)
        inc = 1 if increment_attempt else 0
        with self._transaction() as con:
            cur = con.execute(
                "UPDATE outbox SET outcome=?, attempts=COALESCE(attempts, 0)+?, next_attempt_at=NULL, "
                "receipt_json=?, updated_at=? WHERE delivery_id=? AND outcome IN ('pending', 'retry')",
                (outcome, inc, canonical(receipt), stamp, delivery_id),
            )
            return cur.rowcount == 1

    def reschedule_outbox(
        self,
        delivery_id: str,
        next_attempt_at: str,
        last_error: dict[str, Any],
        *,
        now: str | None = None,
    ) -> dict[str, Any] | None:
        stamp = utc_stamp(now)
        with self._transaction() as con:
            cur = con.execute(
                "UPDATE outbox SET outcome='retry', attempts=COALESCE(attempts, 0)+1, "
                "next_attempt_at=?, receipt_json=?, updated_at=? "
                "WHERE delivery_id=? AND outcome IN ('pending', 'retry')",
                (utc_stamp(next_attempt_at), canonical(last_error), stamp, delivery_id),
            )
            if cur.rowcount != 1:
                return None
            row = con.execute(
                "SELECT delivery_id, target_board, thread_id, request_id, expected_rev, intent_sha256, "
                "envelope_json, outcome, attempts, next_attempt_at, expires_at, receipt_json, updated_at "
                "FROM outbox WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            return self._row_to_outbox(row) if row else None

    def _emit_change_in_tx(
        self,
        con: sqlite3.Connection,
        thread_id: str,
        rev: int,
        kind: str,
        summary: dict[str, Any],
        *,
        coalesce: bool = True,
        created_at: str | None = None,
    ) -> int:
        floor_row = con.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()
        floor = int(floor_row[0]) if floor_row else 0
        seq = self._next_kv_seq(con, "@changes_seq", fallback_floor=floor)
        if coalesce:
            if kind in ("thread.summary", "thread.deleted"):
                con.execute(
                    "DELETE FROM changes WHERE thread_id=? AND kind IN ('thread.summary', 'thread.deleted')",
                    (thread_id,),
                )
            else:
                con.execute("DELETE FROM changes WHERE thread_id=? AND kind=?", (thread_id, kind))
        con.execute(
            "INSERT INTO changes (seq, thread_id, rev, kind, summary_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (seq, thread_id, int(rev), kind, canonical(summary), utc_stamp(created_at)),
        )
        return seq

    def emit_change(
        self,
        thread_id: str,
        rev: int,
        kind: str,
        summary: dict[str, Any],
        *,
        coalesce: bool = True,
        created_at: str | None = None,
    ) -> int:
        """Emit a compact roll-up row in changes with strictly monotonic seq and optional coalescing."""
        with self._transaction() as con:
            return self._emit_change_in_tx(con, thread_id, rev, kind, summary, coalesce=coalesce, created_at=created_at)

    def sync_changes_from_state(
        self,
        state: dict[str, Any],
        previous: dict[str, Any] | None,
        board_id: str,
    ) -> list[int]:
        """Emit coalesced thread.summary / thread.deleted rows for threads changed in state."""
        raw_threads = state.get("threads")
        threads_map: dict[str, Any] = raw_threads if isinstance(raw_threads, dict) else {}
        raw_prev = previous.get("threads") if isinstance(previous, dict) else None
        prev_threads: dict[str, Any] | None = raw_prev if isinstance(raw_prev, dict) else None
        raw_messages = state.get("messages")
        messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
        raw_perms = state.get("permissions")
        perms: list[Any] = raw_perms if isinstance(raw_perms, list) else []

        waiting_by_tid: dict[str, int] = {}
        for perm in perms:
            if isinstance(perm, dict) and perm.get("state") == "pending":
                tid = str(perm.get("thread") or "")
                if tid:
                    waiting_by_tid[tid] = waiting_by_tid.get(tid, 0) + 1

        msg_counts: dict[str, int] = {}
        queued: set[str] = set()
        spend_by_tid: dict[str, float] = {}
        last_msg_at: dict[str, str] = {}
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("state") == "deleted":
                continue
            tid = str(msg.get("thread") or "")
            if not tid:
                continue
            msg_counts[tid] = msg_counts.get(tid, 0) + 1
            if msg.get("state") == "queued" and not msg.get("federationHeld"):
                queued.add(tid)
            for cost_key in ("spend_usd", "cost_usd", "cost"):
                val = msg.get(cost_key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                    spend_by_tid[tid] = spend_by_tid.get(tid, 0.0) + float(val)
                    break
            at = str(msg.get("answeredAt") or msg.get("at") or "")
            if at and at > last_msg_at.get(tid, ""):
                last_msg_at[tid] = at

        emitted: list[int] = []
        with self._transaction() as con:
            revs = {str(r[0]): int(r[1]) for r in con.execute("SELECT display_id, rev FROM threads").fetchall()}
            existing_summaries: dict[str, tuple[str, str]] = {
                str(r[0]): (str(r[1]), str(r[2]))
                for r in con.execute(
                    "SELECT thread_id, kind, summary_json FROM changes WHERE kind IN ('thread.summary', 'thread.deleted')"
                ).fetchall()
            }
            for tid, body in threads_map.items():
                if not isinstance(body, dict):
                    continue
                tid_str = str(tid)
                rev = revs.get(tid_str, 1)
                thread_spend = spend_by_tid.get(tid_str, 0.0)
                if thread_spend == 0.0:
                    for cost_key in ("spend_usd", "cost_usd"):
                        val = body.get(cost_key)
                        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                            thread_spend = float(val)
                            break
                summary = thread_rollup_summary(
                    tid_str,
                    body,
                    board_id=board_id,
                    rev=rev,
                    waiting_cards=waiting_by_tid.get(tid_str, 0),
                    spend_usd=thread_spend,
                    message_count=msg_counts.get(tid_str, 0),
                    last_message_at=last_msg_at.get(tid_str, ""),
                )
                if tid_str in queued:
                    summary["queued"] = True
                encoded = canonical(summary)
                prev_entry = existing_summaries.get(tid_str)
                if prev_entry == ("thread.summary", encoded):
                    continue
                emitted.append(self._emit_change_in_tx(con, tid_str, rev, "thread.summary", summary, coalesce=True))

            deleted_ids: set[str] = set()
            if prev_threads is not None:
                deleted_ids.update(str(k) for k in prev_threads.keys() - threads_map.keys())
            for tid_str, (kind, _) in existing_summaries.items():
                if kind == "thread.summary" and tid_str not in threads_map:
                    deleted_ids.add(tid_str)
            for tid_str in sorted(deleted_ids):
                prev_entry = existing_summaries.get(tid_str)
                if prev_entry and prev_entry[0] == "thread.deleted":
                    continue
                emitted.append(
                    self._emit_change_in_tx(
                        con,
                        tid_str,
                        revs.get(tid_str, 0),
                        "thread.deleted",
                        {"board_id": board_id, "thread_id": tid_str, "deleted": True, "updated_at": utc_stamp()},
                        coalesce=True,
                    )
                )
        return emitted

    def read_changes_page(self, after_seq: int = 0, limit: int = 200) -> tuple[list[dict[str, Any]], int, bool]:
        """Read one paginated slice of coalesced changes with exact has_more indicator."""
        lim = max(1, int(limit))
        with self._connection() as con:
            con.execute("BEGIN")
            rows = con.execute(
                "SELECT seq, thread_id, rev, kind, summary_json, created_at FROM changes "
                "WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(after_seq), lim + 1),
            ).fetchall()
            has_more = len(rows) > lim
            if has_more:
                rows = rows[:lim]
            kv_row = con.execute("SELECT value_json FROM kv WHERE key='@changes_seq'").fetchone()
            max_row = con.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()
            latest = max(int(json.loads(kv_row[0])) if kv_row else 0, int(max_row[0]) if max_row else 0)
            result = [
                {
                    "seq": int(r[0]),
                    "thread_id": str(r[1] or ""),
                    "rev": int(r[2] or 0),
                    "kind": str(r[3] or ""),
                    "summary": json.loads(r[4]) if r[4] else {},
                    "created_at": str(r[5] or ""),
                }
                for r in rows
            ]
            return result, latest, has_more

    def read_changes(self, after_seq: int = 0, limit: int = 200) -> tuple[list[dict[str, Any]], int]:
        """Read coalesced changes with seq > after_seq alongside the monotonic latest_seq watermark."""
        rows, latest, _ = self.read_changes_page(after_seq=after_seq, limit=limit)
        return rows, latest

    def latest_change_seq(self) -> int:
        with self._connection() as con:
            kv_row = con.execute("SELECT value_json FROM kv WHERE key='@changes_seq'").fetchone()
            max_row = con.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()
            return max(int(json.loads(kv_row[0])) if kv_row else 0, int(max_row[0]) if max_row else 0)

    def read_thread_messages(self, thread_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """On-demand fetch of full message history for one thread (never streamed via changes)."""
        by_tid, _ = self.read_recent_messages({thread_id: max(1, int(limit))})
        return by_tid.get(thread_id, [])

    def read_thread_messages_page(
        self, thread_id: str, limit: int = 100, before_seq: int | None = None
    ) -> tuple[list[dict[str, Any]], int | None]:
        """One page of a thread's history, newest first by page, oldest first within it.

        Returns (messages, next_before_seq). Pass next_before_seq back as before_seq to read
        the next older page; it is None once the oldest message has been returned.
        """
        lim = max(1, int(limit))
        with self._connection() as con:
            ids = self._ids(con)
            seqs = [int(r[0]) for r in con.execute(
                "SELECT seq FROM messages WHERE thread_id=? AND (state IS NULL OR state != 'deleted') "
                "AND (? IS NULL OR seq < ?) ORDER BY seq DESC LIMIT ?",
                (ids.get(thread_id, thread_id), before_seq, before_seq, lim + 1),
            )]
        if not seqs:
            return [], None
        by_tid, _ = self.read_recent_messages(
            {thread_id: lim}, before_seqs={thread_id: before_seq} if before_seq is not None else None,
        )
        next_before = seqs[lim - 1] if len(seqs) > lim else None
        return by_tid.get(thread_id, []), next_before

    def delete_thread(self, thread_id: str, expected_rev: int | None = None) -> int:
        with self._transaction() as con:
            row = con.execute("SELECT rev, id FROM threads WHERE id=? OR display_id=?", (thread_id, thread_id)).fetchone()
            actual_rev = int(row[0]) if row else 0
            if expected_rev is not None and actual_rev != expected_rev:
                raise RevisionConflict(thread_id, expected_rev=expected_rev, actual_rev=actual_rev)
            if not row:
                return 0
            self._purge_thread_rows(con, row[1])
            return actual_rev

    @staticmethod
    def _purge_thread_rows(con: sqlite3.Connection, uid: str) -> None:
        """Delete a thread with its content: its messages (bodies and their @view rows) and its permission cards. Only
        unlinking them (thread_id NULL) kept every message body, and the next load brought them back into the state."""
        mids = [str(r[0]) for r in con.execute("SELECT id FROM messages WHERE thread_id=?", (uid,)).fetchall()]
        for i in range(0, len(mids), 500):
            chunk = mids[i:i + 500]
            con.execute(f"DELETE FROM kv WHERE key IN ({','.join('?' * len(chunk))})",  # noqa: S608
                        ["@view:" + mid for mid in chunk])
        con.execute("DELETE FROM messages WHERE thread_id=?", (uid,))
        con.execute("DELETE FROM permissions WHERE thread_id=?", (uid,))
        con.execute("DELETE FROM threads WHERE id=?", (uid,))

    @staticmethod
    def _thread_spend_usd(con: sqlite3.Connection, thread_id: str, body: dict[str, Any]) -> float:
        """Sum positive spend across all non-deleted messages for thread_id (fallback to thread-level spend)."""
        total = 0.0
        for (raw_body,) in con.execute(
            "SELECT body_json FROM messages WHERE thread_id=? AND (state IS NULL OR state != 'deleted')",
            (thread_id,),
        ).fetchall():
            try:
                item = json.loads(raw_body)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            for key in ("spend_usd", "cost_usd", "cost"):
                val = item.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                    total += float(val)
                    break
        if total > 0.0:
            return round(total, 6)
        for key in ("spend_usd", "cost_usd"):
            val = body.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                return round(float(val), 6)
        return 0.0

    def apply_remote_command(
        self,
        *,
        board_id: str,
        scope: str,
        principal_id: str,
        op: str,
        request_id: str,
        envelope: dict[str, Any],
        expected_rev: int | None,
        expires_at: str | None,
        now: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically verify inbox idempotency, expected_rev CAS, field allowlists, mutate board.db, and settle receipt."""
        receipt, replayed, _mutation = self.apply_remote_command_ex(
            board_id=board_id,
            scope=scope,
            principal_id=principal_id,
            op=op,
            request_id=request_id,
            envelope=envelope,
            expected_rev=expected_rev,
            expires_at=expires_at,
            now=now,
        )
        return receipt, replayed

    def settle_remote_cancel(self, scope: str, principal: str, request_id: str) -> None:
        """A stop is settled only once the live runner and queue have been stopped."""
        with self._transaction() as con:
            con.execute("UPDATE inbox SET state='settled' WHERE scope=? AND principal_id=? "
                        "AND op='thread.cancel' AND idempotency_key=? AND state='stopping'",
                        (scope, principal, request_id))

    def apply_remote_command_ex(
        self,
        *,
        board_id: str,
        scope: str,
        principal_id: str,
        op: str,
        request_id: str,
        envelope: dict[str, Any],
        expected_rev: int | None,
        expires_at: str | None,
        now: str | None = None,
        create_defaults: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool, dict[str, Any] | None]:
        """Like apply_remote_command, also returning committed mutation details for live state reconciliation.
        create_defaults: this board's own fields for a thread another board creates (its folder, who drives it), kept
        under the federated fields; stored with the thread so the live copy and the stored one stay the same."""
        exp_norm = parse_strict_utc(expires_at) if expires_at is not None else None
        idempotency_basis = {
            "envelope": envelope,
            "expected_rev": expected_rev,
            "expires_at": exp_norm,
        }
        encoded = canonical(idempotency_basis)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        stamp = utc_stamp(now)
        raw_payload = envelope.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        thread_id = str(envelope.get("thread_id") or scope)
        if not REMOTE_THREAD_ID_RE.match(thread_id) or thread_id == "__BOARD__":
            raise ValueError(f"invalid remote thread_id: {thread_id!r}")

        with self._transaction() as con:
            existing = con.execute(
                "SELECT request_hash, receipt_json, state FROM inbox "
                "WHERE scope=? AND principal_id=? AND op=? AND idempotency_key=?",
                (scope, principal_id, op, request_id),
            ).fetchone()
            if existing is not None:
                if str(existing[0]) != digest:
                    raise IdempotencyConflict(request_id)
                if existing[1] == "null":
                    raise CapacityError(False)
                prior_receipt = json.loads(existing[1])
                if op == "thread.cancel" and existing[2] == "stopping":
                    return prior_receipt, False, {"op": op, "thread_id": prior_receipt["thread_id"], "principal": principal_id}
                return prior_receipt, True, None

            if exp_norm is not None and stamp > exp_norm:
                raise TimeoutError("command_expired")

            # The wire speaks display codes (or UUIDs); SQLite rows key on the immutable UUID.
            row = con.execute("SELECT rev, body_json, id, display_id FROM threads WHERE display_id=? OR id=?",
                              (thread_id, thread_id)).fetchone()
            if row is not None:
                thread_id = str(row[3])
            if op == "thread.send" and thread_id == "ORCH":
                raise PermissionError("cannot send to reserved ORCH thread remotely")
            uid = str(row[2]) if row else ""
            actual_rev = int(row[0]) if row else 0
            if expected_rev is not None and actual_rev != expected_rev:
                raise RevisionConflict(thread_id, expected_rev=expected_rev, actual_rev=actual_rev)

            new_rev = actual_rev
            message_id: str | None = None
            change_seq: int | None = None
            mutation: dict[str, Any] | None = None

            if op in ("thread.steer", "thread.cancel"):
                if not row:
                    raise KeyError(thread_id)
                owner = json.loads(row[1])
                if thread_id == "ORCH" or owner.get("createdByFederation") != principal_id or not owner.get("cloud"):
                    raise PermissionError("only the placing principal may control a federated cloud thread")
                if op == "thread.steer":
                    payload = {"text": payload.get("text")}

            if op in ("thread.create", "thread.dispatch"):
                if op == "thread.dispatch":
                    payload = {"thread": {"title": payload.get("title", ""), "cloud": True,
                                          **({"engine": payload["engine"]} if payload.get("engine") else {})},
                               "text": payload.get("text")}
                if thread_id == "ORCH":
                    raise PermissionError("cannot create reserved ORCH thread remotely")
                if row is not None:
                    raise RevisionConflict(thread_id, expected_rev=0, actual_rev=actual_rev)
                raw_thread = payload.get("thread")
                src: dict[str, Any] = dict(raw_thread) if isinstance(raw_thread, dict) else dict(payload)
                disallowed = sorted(k for k in src if k not in REMOTE_THREAD_CREATE_FIELDS and k != "id")
                if disallowed:
                    raise PermissionError(f"disallowed protected thread.create fields: {', '.join(disallowed)}")
                status_val = str(src.get("status") or "open").strip().lower()
                if status_val not in REMOTE_ALLOWED_STATUSES:
                    raise PermissionError(f"disallowed remote thread status: {status_val!r}")
                body: dict[str, Any] = {
                    k: v for k, v in src.items() if k in REMOTE_THREAD_CREATE_FIELDS
                }
                # A federated thread runs in the cloud unless the receiving owner clicks to run it here.
                cloud_val = src.get("cloud", True)
                if not isinstance(cloud_val, bool):
                    raise ValueError("cloud must be true or false")
                body["cloud"] = cloud_val
                for key, val in (create_defaults or {}).items():
                    body.setdefault(key, val)
                body["id"] = thread_id
                body["status"] = status_val
                body.setdefault("title", "")
                if "where" in body and not isinstance(body["where"], str):
                    body["where"] = ""
                body["updatedAt"] = stamp
                body["createdByFederation"] = principal_id
                ids = self._ids(con)
                uid = ids.setdefault(thread_id, thread_ids.identity())
                body["displayId"] = thread_id
                body["uuid"] = uid
                body.setdefault("mode", "default")
                body.setdefault("allowed", [])
                body.setdefault("runner", False)
                self._put_thread(con, thread_id, body, ids)
                new_rev = int(con.execute("SELECT rev FROM threads WHERE display_id=?", (thread_id,)).fetchone()[0])
                summary = thread_rollup_summary(thread_id, body, board_id=board_id, rev=new_rev)
                change_seq = self._emit_change_in_tx(con, thread_id, new_rev, "thread.summary", summary, coalesce=True, created_at=stamp)
                mutation = {"op": op, "thread_id": thread_id, "thread": body}
            elif op in ("thread.update", "thread.status"):
                if row is None:
                    raise KeyError(f"thread not found: {thread_id}")
                body = json.loads(row[1])
                if op == "thread.status":
                    disallowed = sorted(k for k in payload if k not in ("status", "needs"))
                    if disallowed:
                        raise PermissionError(f"disallowed thread.status fields: {', '.join(disallowed)}")
                    if "status" in payload:
                        status_val = str(payload["status"] or "").strip().lower()
                        if status_val not in REMOTE_ALLOWED_STATUSES:
                            raise PermissionError(f"disallowed remote thread status: {status_val!r}")
                        body["status"] = status_val
                    if "needs" in payload:
                        body["needs"] = str(payload["needs"] or "")[:240]
                else:
                    raw_updates = payload.get("updates")
                    updates: dict[str, Any] = raw_updates if isinstance(raw_updates, dict) else payload
                    disallowed = sorted(k for k in updates if k not in REMOTE_THREAD_UPDATE_FIELDS)
                    if disallowed:
                        raise PermissionError(f"disallowed protected thread.update fields: {', '.join(disallowed)}")
                    for k, v in updates.items():
                        if k == "status":
                            status_val = str(v or "").strip().lower()
                            if status_val not in REMOTE_ALLOWED_STATUSES:
                                raise PermissionError(f"disallowed remote thread status: {status_val!r}")
                            body["status"] = status_val
                        else:
                            body[k] = v
                body["updatedAt"] = stamp
                con.execute(
                    "UPDATE threads SET rev=rev+1, status=?, updated_at=?, body_json=? WHERE id=? AND rev=?",
                    (body.get("status"), stamp, canonical(body), uid, actual_rev),
                )
                new_rev = int(con.execute("SELECT rev FROM threads WHERE id=?", (uid,)).fetchone()[0])
                msg_count = int(con.execute(
                    "SELECT COUNT(*) FROM messages WHERE thread_id=? AND (state IS NULL OR state != 'deleted')",
                    (uid,),
                ).fetchone()[0])
                waiting_cards = int(con.execute(
                    "SELECT COUNT(*) FROM permissions WHERE thread_id=? AND state='pending'",
                    (uid,),
                ).fetchone()[0])
                spend_total = self._thread_spend_usd(con, uid, body)
                summary = thread_rollup_summary(
                    thread_id, body, board_id=board_id, rev=new_rev,
                    waiting_cards=waiting_cards, spend_usd=spend_total, message_count=msg_count,
                )
                change_seq = self._emit_change_in_tx(con, thread_id, new_rev, "thread.summary", summary, coalesce=True, created_at=stamp)
                mutation = {"op": op, "thread_id": thread_id, "thread": body}
            # Dispatch commits creation, the initial queue entry and one inbox receipt together.
            if op == "thread.dispatch":
                row = (new_rev, canonical(body), uid, thread_id)
                actual_rev = new_rev
                payload = {"text": payload.get("text")}
            if op in ("thread.send", "thread.steer", "thread.dispatch"):
                if row is None:
                    raise KeyError(f"thread not found: {thread_id}")
                disallowed = sorted(k for k in payload if k not in REMOTE_SEND_FIELDS)
                if disallowed:
                    raise PermissionError(f"disallowed protected thread.send fields: {', '.join(disallowed)}")
                body = json.loads(row[1])
                text = str(payload.get("text") or "").strip()
                if not text:
                    raise ValueError("empty message text")
                message_id = str(payload.get("message_id") or f"rm-{uuid.uuid4().hex[:10]}")
                msg_seq = int(con.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages").fetchone()[0])
                held_local = not body.get("cloud")
                # Force queued state and non-user federation principal so remote words never confer user go-aheads.
                msg: dict[str, Any] = {
                    "id": message_id,
                    "thread": thread_id,
                    "text": text,
                    "state": "queued",
                    "principal": principal_id,
                    "source": "federation",
                    "auto": True,
                    "untrusted_remote": True,
                    "at": stamp,
                    "requestId": request_id,
                }
                if held_local:
                    msg["federationHeld"] = True
                    body["federationHeld"] = True
                    if not body.get("needs"):
                        body["needs"] = FEDERATION_HELD_NEEDS
                if "spend_usd" in payload:
                    raw_spend = payload["spend_usd"]
                    if not isinstance(raw_spend, (int, float)) or isinstance(raw_spend, bool) or raw_spend < 0:
                        raise ValueError("spend_usd must be a non-negative number")
                    msg["spend_usd"] = round(float(raw_spend), 6)
                rid = str(uuid.uuid5(uuid.NAMESPACE_URL, canonical(["messages", message_id, 0])))
                con.execute(
                    "INSERT INTO messages (id, thread_id, seq, state, created_at, body_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (rid, uid, msg_seq, msg["state"], stamp, canonical(msg)),
                )
                if "status" in payload and payload["status"] is not None:
                    status_val = str(payload["status"]).strip().lower()
                    if status_val not in REMOTE_ALLOWED_STATUSES:
                        raise PermissionError(f"disallowed remote thread status: {status_val!r}")
                    body["status"] = status_val
                body["updatedAt"] = stamp
                con.execute(
                    "UPDATE threads SET rev=rev+1, status=?, updated_at=?, body_json=? WHERE id=? AND rev=?",
                    (body.get("status"), stamp, canonical(body), uid, actual_rev),
                )
                new_rev = int(con.execute("SELECT rev FROM threads WHERE id=?", (uid,)).fetchone()[0])
                msg_count = int(con.execute(
                    "SELECT COUNT(*) FROM messages WHERE thread_id=? AND (state IS NULL OR state != 'deleted')",
                    (uid,),
                ).fetchone()[0])
                waiting_cards = int(con.execute(
                    "SELECT COUNT(*) FROM permissions WHERE thread_id=? AND state='pending'",
                    (uid,),
                ).fetchone()[0])
                spend_total = self._thread_spend_usd(con, uid, body)
                summary = thread_rollup_summary(
                    thread_id, body, board_id=board_id, rev=new_rev,
                    waiting_cards=waiting_cards,
                    spend_usd=spend_total,
                    message_count=msg_count,
                    last_message_at=stamp,
                )
                if not held_local:
                    summary["queued"] = True
                change_seq = self._emit_change_in_tx(con, thread_id, new_rev, "thread.summary", summary, coalesce=True, created_at=stamp)
                mutation = {"op": op, "thread_id": thread_id, "thread": body, "message": msg}
            elif op == "thread.delete":
                if thread_id == "ORCH":
                    raise PermissionError("cannot delete reserved ORCH thread remotely")
                if row is not None:
                    self._purge_thread_rows(con, uid)
                new_rev = actual_rev + 1
                change_seq = self._emit_change_in_tx(
                    con, thread_id, new_rev, "thread.deleted",
                    {"board_id": board_id, "thread_id": thread_id, "deleted": True, "updated_at": stamp},
                    coalesce=True, created_at=stamp,
                )
                mutation = {"op": op, "thread_id": thread_id, "deleted": True}
            elif op == "thread.cancel":
                mutation = {"op": op, "thread_id": thread_id, "principal": principal_id}
            elif op in ("command.noop", "thread.create", "thread.update", "thread.status"):
                pass
            else:
                raise ValueError(f"unsupported remote operation: {op}")

            receipt: dict[str, Any] = {
                "ok": True,
                "board_id": board_id,
                "thread_id": thread_id,
                "op": op,
                "request_id": request_id,
                "rev": new_rev,
                "applied_at": stamp,
            }
            if message_id is not None:
                receipt["message_id"] = message_id
            if change_seq is not None:
                receipt["change_seq"] = change_seq

            # Record immutable audit event + settled inbox receipt in the exact same transaction.
            audit_ext = {"op": op, "request_id": request_id, "rev": new_rev, "board_id": board_id}
            audit_event = {
                "event_id": str(uuid.uuid4()),
                "actor_principal_id": principal_id,
                "effective_principal_id": principal_id,
                "correlation_id": request_id,
                "causation_id": request_id,
                "kind": f"federation.{op}",
                "created_at": stamp,
                "ext": audit_ext,
            }
            audit_hash = hashlib.sha256(canonical(audit_event).encode()).hexdigest()
            audit_seq = int(con.execute("SELECT COALESCE(MAX(seq), 0)+1 FROM audit_events").fetchone()[0])
            con.execute(
                "INSERT INTO audit_events (seq,event_id,thread_id,actor_principal_id,effective_principal_id,"
                "correlation_id,causation_id,kind,payload_json,record_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (audit_seq, audit_event["event_id"], thread_id, principal_id, principal_id,
                 request_id, request_id, audit_event["kind"], canonical({"ext": audit_ext}), audit_hash, stamp),
            )

            inbox_seq = int(con.execute("SELECT COALESCE(MAX(seq), 0)+1 FROM inbox").fetchone()[0])
            retain = (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
            con.execute(
                "INSERT INTO inbox (seq, scope, principal_id, op, idempotency_key, request_hash, state, "
                "envelope_json, receipt_json, created_at, retain_until, expires_at, message_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (inbox_seq, scope, principal_id, op, request_id, digest,
                 "stopping" if op == "thread.cancel" else "settled", encoded, canonical(receipt),
                 stamp, retain, exp_norm, message_id),
            )
            return receipt, False, mutation

    def apply_remote_changes(
        self,
        board_id: str,
        rows: list[dict[str, Any]],
        next_cursor: int,
    ) -> dict[str, int]:
        """Atomically apply coalesced changes from a peer board into remote_threads and advance cursor."""
        upserted = 0
        deleted = 0
        quota_updated = 0
        with self._transaction() as con:
            cur_row = con.execute("SELECT value_json FROM kv WHERE key=?", (f"@fed:cursor:{board_id}",)).fetchone()
            cursor = int(json.loads(cur_row[0])) if cur_row else 0
            for item in rows:
                seq = int(item.get("seq") or 0)
                if seq > cursor:
                    cursor = seq
                kind = str(item.get("kind") or "")
                tid = str(item.get("thread_id") or "")
                rev = int(item.get("rev") or 0)
                raw_summary = item.get("summary")
                summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
                updated = utc_stamp(summary.get("updated_at") or item.get("created_at"))
                if kind == "thread.summary" and tid:
                    status = str(summary.get("status") or "")
                    title = str(summary.get("title") or "")[:200]
                    needs = str(summary.get("needs") or "")[:240]
                    waiting_cards = int(summary.get("waiting_cards") or 0)
                    spend_usd = float(summary.get("spend_usd") or 0.0)
                    res = con.execute(
                        "INSERT INTO remote_threads "
                        "(board_id, thread_id, rev, status, title, needs, waiting_cards, spend_usd, last_seq, updated_at, summary_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(board_id, thread_id) DO UPDATE SET "
                        "rev=excluded.rev, status=excluded.status, title=excluded.title, needs=excluded.needs, "
                        "waiting_cards=excluded.waiting_cards, spend_usd=excluded.spend_usd, last_seq=excluded.last_seq, "
                        "updated_at=excluded.updated_at, summary_json=excluded.summary_json "
                        "WHERE excluded.last_seq >= remote_threads.last_seq",
                        (board_id, tid, rev, status, title, needs, waiting_cards, spend_usd, seq, updated, canonical(summary)),
                    )
                    if res.rowcount:
                        upserted += 1
                elif kind == "thread.deleted" and tid:
                    res = con.execute(
                        "DELETE FROM remote_threads WHERE board_id=? AND thread_id=? AND last_seq <= ?",
                        (board_id, tid, seq),
                    )
                    if res.rowcount:
                        deleted += 1
                elif kind == "fleet.quota":
                    con.execute(
                        "INSERT INTO kv (key, rev, updated_at, value_json) VALUES (?, 1, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET rev=kv.rev+1, updated_at=excluded.updated_at, value_json=excluded.value_json",
                        (f"@fed:quota:{board_id}", updated, canonical(summary)),
                    )
                    quota_updated += 1
                elif kind == "board.summary":
                    con.execute(
                        "INSERT INTO kv (key, rev, updated_at, value_json) VALUES (?, 1, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET rev=kv.rev+1, updated_at=excluded.updated_at, value_json=excluded.value_json",
                        (f"@fed:board:{board_id}", updated, canonical(summary)),
                    )
            final_cursor = max(cursor, int(next_cursor))
            stamp = utc_stamp()
            con.execute(
                "INSERT INTO kv (key, rev, updated_at, value_json) VALUES (?, 1, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET rev=kv.rev+1, updated_at=excluded.updated_at, value_json=excluded.value_json",
                (f"@fed:cursor:{board_id}", stamp, canonical(final_cursor)),
            )
            return {
                "upserted": upserted,
                "deleted": deleted,
                "quota_updated": quota_updated,
                "cursor": final_cursor,
            }

    def get_remote_cursor(self, board_id: str) -> int:
        val = self.get_fed_kv(f"@fed:cursor:{board_id}", 0)
        return int(val) if isinstance(val, int) else 0

    def list_remote_threads(
        self,
        *,
        board_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if board_id is not None:
            clauses.append("board_id=?")
            params.append(board_id)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT board_id, thread_id, rev, status, title, needs, waiting_cards, spend_usd, last_seq, updated_at, summary_json "
            "FROM remote_threads" + where + " ORDER BY updated_at DESC, board_id ASC, thread_id ASC"
        )
        with self._connection() as con:
            rows = con.execute(sql, params).fetchall()
            return [
                {
                    "board_id": str(r[0]),
                    "thread_id": str(r[1]),
                    "rev": int(r[2] or 0),
                    "status": str(r[3] or ""),
                    "title": str(r[4] or ""),
                    "needs": str(r[5] or ""),
                    "waiting_cards": int(r[6] or 0),
                    "spend_usd": float(r[7] or 0.0),
                    "last_seq": int(r[8] or 0),
                    "updated_at": str(r[9] or ""),
                    "summary": json.loads(r[10]) if r[10] else {},
                }
                for r in rows
            ]

    def get_remote_thread(self, board_id: str, thread_id: str) -> dict[str, Any] | None:
        with self._connection() as con:
            r = con.execute(
                "SELECT board_id, thread_id, rev, status, title, needs, waiting_cards, spend_usd, last_seq, updated_at, summary_json "
                "FROM remote_threads WHERE board_id=? AND thread_id=?",
                (board_id, thread_id),
            ).fetchone()
            if not r:
                return None
            return {
                "board_id": str(r[0]),
                "thread_id": str(r[1]),
                "rev": int(r[2] or 0),
                "status": str(r[3] or ""),
                "title": str(r[4] or ""),
                "needs": str(r[5] or ""),
                "waiting_cards": int(r[6] or 0),
                "spend_usd": float(r[7] or 0.0),
                "last_seq": int(r[8] or 0),
                "updated_at": str(r[9] or ""),
                "summary": json.loads(r[10]) if r[10] else {},
            }

    def put_fed_kv(self, key: str, value: Any) -> None:
        if not key.startswith("@fed:"):
            raise ValueError("federation kv keys must start with '@fed:'")
        stamp = utc_stamp()
        encoded = canonical(value)
        with self._transaction() as con:
            con.execute(
                "INSERT INTO kv (key, rev, updated_at, value_json) VALUES (?, 1, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET rev=kv.rev+1, updated_at=excluded.updated_at, value_json=excluded.value_json",
                (key, stamp, encoded),
            )

    def get_fed_kv(self, key: str, default: Any = None) -> Any:
        if not key.startswith("@fed:"):
            raise ValueError("federation kv keys must start with '@fed:'")
        with self._connection() as con:
            row = con.execute("SELECT value_json FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def list_fed_kv_prefix(self, prefix: str) -> dict[str, Any]:
        if not prefix.startswith("@fed:"):
            raise ValueError("federation kv prefix must start with '@fed:'")
        with self._connection() as con:
            rows = con.execute("SELECT key, value_json FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()
            return {str(k): json.loads(v) for k, v in rows}

    def upsert_principal(
        self,
        principal_id: str,
        issuer: str,
        subject: str,
        *,
        kind: str,
        role: str,
        status: str = "active",
        meta: dict[str, Any] | None = None,
        revoked_at: str | None = None,
    ) -> None:
        with self._transaction() as con:
            con.execute(
                "INSERT INTO principals (principal_id, issuer, subject, kind, role, status, meta_json, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(principal_id) DO UPDATE SET issuer=excluded.issuer, subject=excluded.subject, "
                "kind=excluded.kind, role=excluded.role, status=excluded.status, "
                "meta_json=excluded.meta_json, revoked_at=excluded.revoked_at",
                (principal_id, issuer, subject, kind, role, status, canonical(meta or {}), revoked_at),
            )

    def get_principal(self, issuer: str, subject: str) -> dict[str, Any] | None:
        with self._connection() as con:
            r = con.execute(
                "SELECT principal_id, issuer, subject, kind, role, status, meta_json, revoked_at "
                "FROM principals WHERE issuer=? AND subject=?",
                (issuer, subject),
            ).fetchone()
            if not r:
                return None
            return {
                "principal_id": str(r[0]),
                "issuer": str(r[1]),
                "subject": str(r[2]),
                "kind": str(r[3] or ""),
                "role": str(r[4] or ""),
                "status": str(r[5] or ""),
                "meta": json.loads(r[6]) if r[6] else {},
                "revoked_at": str(r[7]) if r[7] else None,
            }

    def list_principals(self, issuer: str) -> list[dict[str, Any]]:
        with self._connection() as con:
            rows = con.execute(
                "SELECT principal_id, issuer, subject, kind, role, status, meta_json, revoked_at "
                "FROM principals WHERE issuer=? ORDER BY subject ASC",
                (issuer,),
            ).fetchall()
            return [
                {
                    "principal_id": str(r[0]),
                    "issuer": str(r[1]),
                    "subject": str(r[2]),
                    "kind": str(r[3] or ""),
                    "role": str(r[4] or ""),
                    "status": str(r[5] or ""),
                    "meta": json.loads(r[6]) if r[6] else {},
                    "revoked_at": str(r[7]) if r[7] else None,
                }
                for r in rows
            ]

    def read_live_quota_snapshot(self) -> dict[str, Any]:
        """Read threads, messages, and permissions directly from SQLite tables for accurate quota digests."""
        with self._connection() as con:
            con.execute("BEGIN")
            codes = {uid: code for code, uid in self._ids(con).items()}
            threads = {codes[tid]: thread_ids.links(json.loads(body), codes)
                       for tid, body in con.execute("SELECT id, body_json FROM threads")}
            messages = [json.loads(body) for (body,) in con.execute("SELECT body_json FROM messages ORDER BY seq")]
            permissions = [json.loads(body) for (body,) in con.execute("SELECT body_json FROM permissions ORDER BY seq")]
            return {"threads": threads, "messages": messages, "permissions": permissions}

    @staticmethod
    def _result_card_row(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "card_id": str(row[0]),
            "thread_id": str(row[1]),
            "turn_id": str(row[2]),
            "kind": str(row[3]),
            "title": str(row[4]),
            "summary": str(row[5] or ""),
            "status": str(row[6] or "open"),
            "artifacts": json.loads(row[7]) if row[7] else [],
            "actions": json.loads(row[8]) if row[8] else [],
            "created_at": str(row[9] or ""),
            "settled_at": str(row[10]) if row[10] else None,
            "settlement": json.loads(row[11]) if row[11] else None,
        }

    def upsert_result_card(
        self,
        card: dict[str, Any],
        *,
        preserve_title: bool = False,
        preserve_summary: bool = False,
    ) -> dict[str, Any]:
        """Insert a per-turn Result Card or enrich an existing card for (thread_id, turn_id) while preserving settlement."""
        artifacts_json = canonical(card.get("artifacts") or [])
        actions_json = canonical(card.get("actions") or [])
        settlement_val = card.get("settlement")
        settlement_json = canonical(settlement_val) if settlement_val is not None else None
        with self._transaction() as con:
            existing = con.execute(
                "SELECT card_id, status, created_at, settled_at, settlement_json, title, summary "
                "FROM result_cards WHERE thread_id=? AND turn_id=?",
                (str(card["thread_id"]), str(card["turn_id"])),
            ).fetchone()
            if existing is not None:
                card_id = str(existing[0])
                status = str(existing[1])
                created_at = str(existing[2])
                settled_at = existing[3]
                existing_settlement = existing[4]
                existing_title = str(existing[5] or "")
                existing_summary = str(existing[6] or "")
                if status != "open":
                    # settled, superseded or dismissed: the record of what was decided never changes afterwards
                    row = con.execute(
                        "SELECT card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                        "created_at, settled_at, settlement_json FROM result_cards WHERE card_id=?", (card_id,),
                    ).fetchone()
                    return self._result_card_row(row)
                if status == "open" and card.get("status") in ("settled", "superseded", "dismissed"):
                    status = str(card["status"])
                    settled_at = card.get("settled_at")
                    existing_settlement = settlement_json
                next_title = existing_title if (preserve_title and existing_title) else str(card["title"])
                next_summary = existing_summary if (preserve_summary and existing_summary) else str(card.get("summary") or "")
                con.execute(
                    "UPDATE result_cards SET kind=?, title=?, summary=?, status=?, artifacts_json=?, "
                    "actions_json=?, settled_at=?, settlement_json=? WHERE card_id=?",
                    (
                        str(card["kind"]),
                        next_title,
                        next_summary,
                        status,
                        artifacts_json,
                        actions_json,
                        settled_at,
                        existing_settlement,
                        card_id,
                    ),
                )
            else:
                card_id = str(card["card_id"])
                created_at = utc_stamp(card.get("created_at"))
                if str(card["kind"]) == "turn_result" and str(card.get("status") or "open") == "open":
                    # a newer turn result replaces the older open ones of its thread: they never crowd out escalations
                    con.execute(
                        "UPDATE result_cards SET status='superseded', settled_at=? "
                        "WHERE thread_id=? AND kind='turn_result' AND status='open'",
                        (created_at, str(card["thread_id"])),
                    )
                con.execute(
                    "INSERT INTO result_cards "
                    "(card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                    "created_at, settled_at, settlement_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        card_id,
                        str(card["thread_id"]),
                        str(card["turn_id"]),
                        str(card["kind"]),
                        str(card["title"]),
                        str(card.get("summary") or ""),
                        str(card.get("status") or "open"),
                        artifacts_json,
                        actions_json,
                        created_at,
                        card.get("settled_at"),
                        settlement_json,
                    ),
                )
            row = con.execute(
                "SELECT card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                "created_at, settled_at, settlement_json FROM result_cards WHERE card_id=?",
                (card_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"result card {card_id} vanished after upsert")
            return self._result_card_row(row)

    def get_result_card(self, card_id: str) -> dict[str, Any] | None:
        with self._connection() as con:
            row = con.execute(
                "SELECT card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                "created_at, settled_at, settlement_json FROM result_cards WHERE card_id=?",
                (str(card_id),),
            ).fetchone()
            return self._result_card_row(row) if row is not None else None

    def list_result_cards(
        self,
        *,
        thread_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        bound = max(1, min(int(limit), 500))
        tid_arg = str(thread_id) if thread_id is not None else None
        status_arg = str(status) if status is not None else None
        with self._connection() as con:
            rows = con.execute(
                "SELECT card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                "created_at, settled_at, settlement_json FROM result_cards "
                "WHERE (? IS NULL OR thread_id=?) AND (? IS NULL OR status=?) "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (tid_arg, tid_arg, status_arg, status_arg, bound),
            ).fetchall()
            return [self._result_card_row(r) for r in rows]

    def settle_result_card(
        self,
        card_id: str,
        *,
        status: str,
        settled_at: str,
        settlement: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically settle an open result card. Returns (card_dict, newly_settled).
        If the card does not exist, returns (None, False).
        If the card is already settled, returns (existing_card, False)."""
        settlement_json = canonical(settlement)
        stamp = utc_stamp(settled_at)
        with self._transaction() as con:
            row = con.execute(
                "SELECT card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                "created_at, settled_at, settlement_json FROM result_cards WHERE card_id=?",
                (str(card_id),),
            ).fetchone()
            if row is None:
                return None, False
            if str(row[6]) != "open":
                return self._result_card_row(row), False
            con.execute(
                "UPDATE result_cards SET status=?, settled_at=?, settlement_json=? WHERE card_id=? AND status='open'",
                (str(status), stamp, settlement_json, str(card_id)),
            )
            updated = con.execute(
                "SELECT card_id, thread_id, turn_id, kind, title, summary, status, artifacts_json, actions_json, "
                "created_at, settled_at, settlement_json FROM result_cards WHERE card_id=?",
                (str(card_id),),
            ).fetchone()
            if updated is None:
                raise RuntimeError(f"result card {card_id} vanished after settle")
            return self._result_card_row(updated), True

    @staticmethod
    def _supervisor_handover_row(row: tuple[Any, ...]) -> dict[str, Any]:
        raw_payload = row[8] or "{}"
        try:
            parsed = json.loads(raw_payload)
        except ValueError:
            parsed = {}
        out: dict[str, Any] = dict(parsed) if isinstance(parsed, dict) else {}
        last_triggered = str(row[1] or out.get("last_triggered_at") or out.get("last_fired_at") or "")
        next_allowed = str(row[2] or out.get("next_allowed_at") or "")
        from_engine = str(row[3] or out.get("from_engine") or "")
        to_engine = str(row[4] or out.get("to_engine") or "")
        raw_rem = row[5]
        remaining_pct: float | None = None
        if raw_rem is not None and not isinstance(raw_rem, bool):
            try:
                val = float(raw_rem)
                if math.isfinite(val):
                    remaining_pct = val
            except (TypeError, ValueError):
                remaining_pct = None
        reason = str(row[6] or out.get("reason") or "")
        brief = str(row[7] or out.get("brief") or "")
        updated_at = str(row[9] or out.get("updated_at") or "")
        out.update({
            "last_triggered_at": last_triggered,
            "last_fired_at": last_triggered,
            "next_allowed_at": next_allowed,
            "from_engine": from_engine,
            "to_engine": to_engine,
            "remaining_pct": remaining_pct,
            "reason": reason,
            "brief": brief,
        })
        if updated_at:
            out["updated_at"] = updated_at
        return out

    @staticmethod
    def _supervisor_handover_params(state: Mapping[str, Any], row_id: str) -> tuple[Any, ...]:
        last_triggered = str(state.get("last_triggered_at") or state.get("last_fired_at") or "")
        next_allowed = str(state.get("next_allowed_at") or "")
        from_engine = str(state.get("from_engine") or "")
        to_engine = str(state.get("to_engine") or "")
        raw_rem = state.get("remaining_pct")
        remaining_pct: float | None = None
        if raw_rem is not None and not isinstance(raw_rem, bool) and isinstance(raw_rem, (int, float)):
            try:
                val = float(raw_rem)
            except (TypeError, ValueError, OverflowError):
                val = math.nan
            if math.isfinite(val):
                remaining_pct = val
        reason = str(state.get("reason") or "")
        brief = str(state.get("brief") or "")
        updated_at = utc_stamp(state.get("updated_at") or last_triggered or None)
        clean_payload: dict[str, Any] = {}
        for k, v in state.items():
            key = str(k)
            if isinstance(v, float) and not math.isfinite(v):
                continue
            clean_payload[key] = v
        clean_payload.update({
            "last_triggered_at": last_triggered,
            "last_fired_at": last_triggered,
            "next_allowed_at": next_allowed,
            "from_engine": from_engine,
            "to_engine": to_engine,
            "remaining_pct": remaining_pct,
            "reason": reason,
            "brief": brief,
            "updated_at": updated_at,
        })
        payload_json = canonical(clean_payload)
        return (
            str(row_id),
            last_triggered,
            next_allowed,
            from_engine,
            to_engine,
            remaining_pct,
            reason,
            brief,
            payload_json,
            updated_at,
        )

    def read_supervisor_handover(self, row_id: str = "current") -> dict[str, Any]:
        """Read persisted supervisor handover lock state, or {} when absent."""
        with self._connection() as con:
            row = con.execute(
                "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at "
                "FROM supervisor_handover WHERE id=?",
                (str(row_id),),
            ).fetchone()
            return self._supervisor_handover_row(row) if row is not None else {}

    def write_supervisor_handover(self, state: Mapping[str, Any], row_id: str = "current") -> dict[str, Any]:
        """Atomically persist supervisor handover lock state in SQLite."""
        params = self._supervisor_handover_params(state, row_id)
        with self._transaction() as con:
            con.execute(
                "INSERT INTO supervisor_handover (id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "last_triggered_at=excluded.last_triggered_at, next_allowed_at=excluded.next_allowed_at, "
                "from_engine=excluded.from_engine, to_engine=excluded.to_engine, "
                "remaining_pct=excluded.remaining_pct, reason=excluded.reason, brief=excluded.brief, "
                "payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                params,
            )
            saved = con.execute(
                "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at "
                "FROM supervisor_handover WHERE id=?",
                (str(row_id),),
            ).fetchone()
            if saved is None:
                raise RuntimeError(f"supervisor_handover row {row_id} vanished after write")
            return self._supervisor_handover_row(saved)

    def import_supervisor_handover_if_absent(
        self,
        state: Mapping[str, Any],
        row_id: str = "current",
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically import a legacy handover lock only if no SQLite row exists.

        Returns (True, imported_lock) when inserted, or (False, existing_lock) when a
        SQLite row already exists, never overwriting a concurrent acquisition.
        """
        params = self._supervisor_handover_params(state, row_id)
        with self._transaction() as con:
            existing = con.execute(
                "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at "
                "FROM supervisor_handover WHERE id=?",
                (str(row_id),),
            ).fetchone()
            if existing is not None:
                return False, self._supervisor_handover_row(existing)
            con.execute(
                "INSERT OR IGNORE INTO supervisor_handover (id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                params,
            )
            saved = con.execute(
                "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at "
                "FROM supervisor_handover WHERE id=?",
                (str(row_id),),
            ).fetchone()
            if saved is None:
                raise RuntimeError(f"supervisor_handover row {row_id} vanished after import")
            return True, self._supervisor_handover_row(saved)

    def acquire_supervisor_handover_lock(
        self,
        state: Mapping[str, Any],
        *,
        now_epoch: float,
        row_id: str = "current",
        legacy_state: Mapping[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically acquire the supervisor handover lock inside BEGIN IMMEDIATE.

        When no SQLite row exists and ``legacy_state`` carries an active lock
        (``next_allowed_at > now_epoch``), atomically imports that legacy lock
        without overwriting any concurrent SQLite row and returns (False, legacy_lock).
        Returns (True, saved_lock) when acquired, or (False, existing_lock) when an active
        lock with next_allowed_at > now_epoch is already held.
        """
        params = self._supervisor_handover_params(state, row_id)
        with self._transaction() as con:
            existing = con.execute(
                "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at "
                "FROM supervisor_handover WHERE id=?",
                (str(row_id),),
            ).fetchone()
            if existing is None and legacy_state:
                legacy_until = occurrence_time(legacy_state.get("next_allowed_at"))
                if legacy_until is not None and now_epoch < legacy_until:
                    legacy_params = self._supervisor_handover_params(legacy_state, row_id)
                    con.execute(
                        "INSERT OR IGNORE INTO supervisor_handover (id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                        "remaining_pct, reason, brief, payload_json, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        legacy_params,
                    )
                    saved_legacy = con.execute(
                        "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                        "remaining_pct, reason, brief, payload_json, updated_at "
                        "FROM supervisor_handover WHERE id=?",
                        (str(row_id),),
                    ).fetchone()
                    if saved_legacy is None:
                        raise RuntimeError(f"supervisor_handover row {row_id} vanished after legacy import")
                    return False, self._supervisor_handover_row(saved_legacy)
            if existing is not None:
                existing_dict = self._supervisor_handover_row(existing)
                until = occurrence_time(existing_dict.get("next_allowed_at"))
                if until is not None and now_epoch < until:
                    return False, existing_dict
            con.execute(
                "INSERT INTO supervisor_handover (id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "last_triggered_at=excluded.last_triggered_at, next_allowed_at=excluded.next_allowed_at, "
                "from_engine=excluded.from_engine, to_engine=excluded.to_engine, "
                "remaining_pct=excluded.remaining_pct, reason=excluded.reason, brief=excluded.brief, "
                "payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                params,
            )
            saved = con.execute(
                "SELECT id, last_triggered_at, next_allowed_at, from_engine, to_engine, "
                "remaining_pct, reason, brief, payload_json, updated_at "
                "FROM supervisor_handover WHERE id=?",
                (str(row_id),),
            ).fetchone()
            if saved is None:
                raise RuntimeError(f"supervisor_handover row {row_id} vanished after acquire")
            return True, self._supervisor_handover_row(saved)

    def clear_supervisor_handover(self, row_id: str = "current") -> None:
        """Delete persisted supervisor handover lock state."""
        with self._transaction() as con:
            con.execute("DELETE FROM supervisor_handover WHERE id=?", (str(row_id),))

    @staticmethod
    def read_recorded_pid_records(db_path: Path) -> list[tuple[Any, Any]]:
        """Read-only snapshot of (pid, started) pairs persisted in threads and active runs."""
        records: list[tuple[Any, Any]] = []
        if not db_path.is_file():
            return records
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "threads" in tables:
                for (body_json,) in con.execute("SELECT body_json FROM threads"):
                    try:
                        body = json.loads(body_json)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(body, dict):
                        records.append((body.get("pid"), body.get("pidStarted")))
            if "runs" in tables:
                for (payload_json,) in con.execute("SELECT payload_json FROM runs WHERE state = 'active'"):
                    try:
                        payload = json.loads(payload_json)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(payload, dict):
                        records.append((payload.get("pid"), payload.get("pidStarted")))
                        records.append((payload.get("watcher_pid"), payload.get("watcher_started")))
        except (OSError, sqlite3.Error):
            return records
        finally:
            if con is not None:
                con.close()
        return records


def thread_rollup_summary(
    thread_id: str,
    body: dict[str, Any],
    *,
    board_id: str,
    rev: int,
    waiting_cards: int = 0,
    spend_usd: float = 0.0,
    message_count: int = 0,
    last_message_at: str = "",
    quota: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded, compact per-thread roll-up for changes (zero raw agent stdout or message history)."""
    summary: dict[str, Any] = {
        "board_id": str(board_id),
        "thread_id": str(thread_id),
        "rev": int(rev),
        "status": str(body.get("status") or ""),
        "title": str(body.get("title") or "")[:200],
        "needs": str(body.get("needs") or "")[:240],
        "run": str(body.get("run") or "idle"),
        "engine": str(body.get("engine") or ""),
        "model": str(body.get("model") or ""),
        "where": str(body.get("where") or ""),
        "waiting_cards": max(0, int(waiting_cards)),
        "spend_usd": round(max(0.0, float(spend_usd)), 6),
        "message_count": max(0, int(message_count)),
        "last_message_at": str(last_message_at or ""),
        "updated_at": utc_stamp(body.get("updatedAt") or body.get("updated")),
    }
    pr = body.get("pr")
    if isinstance(pr, dict):
        summary["pr"] = {k: v for k, v in pr.items() if k in ("repo", "number", "state", "url", "head")
                         and isinstance(v, (str, int)) and len(str(v)) <= 300}
    if isinstance(body.get("hold"), dict) and body["hold"].get("stop"):
        summary["stopped"] = True
    if quota is not None:
        summary["quota"] = quota
    return summary


def main() -> None:
    """Offline migration tool: stop Board before importing; export is a consistent read."""
    import argparse

    parser = argparse.ArgumentParser(description="Import, export, verify or roll back a lossless Board snapshot")
    parser.add_argument("operation", choices=("import", "export", "verify", "export-cloud-requests", "rollback"))
    parser.add_argument("database", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    repository = SqliteBoardStore(args.database)
    if args.operation == "import":
        import_json(repository, args.target)
    elif args.operation == "export":
        export_json(repository, args.target)
        if args.target.name == "state.json":
            export_cloud_requests(repository, args.target.parent)
    elif args.operation == "export-cloud-requests":
        export_cloud_requests(repository, args.target)
    elif args.operation == "rollback":
        data_dir = args.target.parent if args.target.name == "state.json" else args.target
        rollback_json(repository, data_dir)
    else:
        verify_parity(repository, json.loads(args.target.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()

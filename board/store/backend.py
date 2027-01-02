"""StoreBackend: the one interface the board opens its database through.

A backend is chosen once, from the environment, and the rest of the board depends only on this interface:

    BOARD_STORE_BACKEND=sqlite     (the default) SQLite in WAL mode, the file <data>/board.db
    BOARD_STORE_BACKEND=postgres   Postgres at BOARD_STORE_DSN, through a connection pool

Switching SQLite -> Postgres is that one setting. The Postgres adapter below is the contract: how it is configured,
pooled and connected (tests/test_store_backend.py runs the same contract against both when a test database is given in
BOARD_TEST_POSTGRES_DSN). Its BoardStore (the state tables, board/store/db.py's SqliteBoardStore for SQLite) comes in a
later wave; until then board_store() says so instead of half working.

Concurrency rules, for every backend:
  - connection() hands each unit of work its own connection (SQLite: a new one per call, as SqliteBoardStore always has;
    Postgres: one from the pool), so no connection is ever shared between threads.
  - readers never wait for writers (SQLite WAL: a reader sees the last committed snapshot while a write transaction is
    open); writers are serialized by the database (BEGIN IMMEDIATE with a busy timeout; Postgres row locks), never by a
    Python lock held across I/O.
  - the only Python lock guards the first open of the adapter or the pool; once open, the path is lock-free.

Nothing heavy is imported here: sqlite3 and the SQLite adapter load on first use, the Postgres driver only when a
Postgres backend first connects.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
import os
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .db import BoardStore, SqliteBoardStore

SQLITE = "sqlite"
POSTGRES = "postgres"
KINDS = (SQLITE, POSTGRES)
BACKEND_ENV = "BOARD_STORE_BACKEND"       # sqlite (default) | postgres
DSN_ENV = "BOARD_STORE_DSN"               # postgres: the connection string; sqlite: a database file other than <data>/board.db
POOL_MAX_ENV = "BOARD_STORE_POOL_MAX"     # postgres: the most pooled connections (default 10)


class BackendUnavailable(RuntimeError):
    """The backend can't be used here: its driver is not installed, or its database can't be reached."""


@runtime_checkable
class StoreBackend(Protocol):
    """What the board needs from a database, and nothing more."""

    kind: str          # SQLITE or POSTGRES
    paramstyle: str    # the DB-API 2 placeholder style of its connections: "qmark" (?) or "format" (%s)

    def board_store(self) -> BoardStore:
        """The board's state adapter on this database, opened once and shared (it is safe across threads)."""
        ...

    def connection(self, *, write: bool = False) -> AbstractContextManager[Any]:
        """A DB-API 2 connection for one unit of work, for this thread only. write: one transaction, committed when the
        block ends and rolled back when it raises; the database serializes writers. Without write: a read that never
        waits for a writer."""
        ...

    def ping(self) -> bool:
        """True when the database answers a trivial query."""
        ...

    def close(self) -> None:
        """Let go of what the backend holds open (the pool). It opens again on next use."""
        ...


class SqliteStoreBackend:
    """SQLite in WAL mode: the board's default. Every SQL statement, its pragmas and migrations stay in SqliteBoardStore
    (board/store/db.py); this class only opens it, once, and hands out its connections."""

    kind = SQLITE
    paramstyle = "qmark"

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._store: SqliteBoardStore | None = None
        self._open_lock = threading.Lock()

    def board_store(self) -> SqliteBoardStore:
        repo = self._store
        if repo is not None:              # the hot path: no lock once open
            return repo
        with self._open_lock:             # the first caller opens (and migrates) the database; the others wait for it
            if self._store is None:
                from .db import SqliteBoardStore
                self._store = SqliteBoardStore(self.path)
            return self._store

    def connection(self, *, write: bool = False) -> AbstractContextManager[Any]:
        return self.board_store().lease_connection(write=write)

    def ping(self) -> bool:
        try:
            with self.connection() as con:
                return con.execute("SELECT 1").fetchone()[0] == 1
        except OSError:
            return False

    def close(self) -> None:
        self._store = None                # SQLite connections live for one call each: nothing else is held

    def __repr__(self) -> str:
        return f"SqliteStoreBackend({str(self.path)!r})"


class PostgresStoreBackend:
    """Postgres through a psycopg 3 connection pool: the adapter contract (see the module's docstring).

    Constructing it connects to nothing and imports no driver: the pool opens on the first connection(), so a board
    configured for Postgres starts as fast as one on SQLite, and a missing driver is reported when it is first needed."""

    kind = POSTGRES
    paramstyle = "format"

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 10, timeout: float = 5.0):
        if not dsn:
            raise ValueError(f"{BACKEND_ENV}={POSTGRES} needs a connection string in {DSN_ENV}")
        if not 0 <= min_size <= max_size or max_size < 1:
            raise ValueError(f"pool sizes: 0 <= min_size ({min_size}) <= max_size ({max_size}), max_size >= 1")
        self.dsn = dsn
        self.min_size, self.max_size, self.timeout = min_size, max_size, timeout
        self._pool: Any = None
        self._open_lock = threading.Lock()

    def _connections(self) -> Any:
        pool = self._pool
        if pool is not None:              # the hot path: no lock once open
            return pool
        with self._open_lock:
            if self._pool is None:
                try:
                    from psycopg_pool import ConnectionPool
                except ImportError as exc:
                    raise BackendUnavailable(f"{BACKEND_ENV}={POSTGRES} needs the psycopg[pool] package") from exc
                pool = ConnectionPool(self.dsn, min_size=self.min_size, max_size=self.max_size, timeout=self.timeout,
                                      open=False)
                pool.open(wait=True, timeout=self.timeout)
                self._pool = pool
            return self._pool

    @contextmanager
    def _lease(self, write: bool) -> Iterator[Any]:
        # The pool's block commits when it ends and rolls back when it raises; the connection goes back to the pool.
        with self._connections().connection(timeout=self.timeout) as con:
            if write:
                with con.transaction():
                    yield con
            else:
                yield con

    def connection(self, *, write: bool = False) -> AbstractContextManager[Any]:
        return self._lease(write)

    def board_store(self) -> BoardStore:
        raise NotImplementedError(
            "the Postgres BoardStore (the state tables of board/store/db.py's SqliteBoardStore) is not there yet: "
            f"run with {BACKEND_ENV}={SQLITE} until it lands")

    def ping(self) -> bool:
        try:
            with self.connection() as con:
                return con.execute("SELECT 1").fetchone()[0] == 1
        except BackendUnavailable:
            raise
        except Exception:                 # the driver's own errors (psycopg.Error, the pool's timeout): not reachable
            return False

    def close(self) -> None:
        with self._open_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()

    def __repr__(self) -> str:
        return f"PostgresStoreBackend(<dsn>, max_size={self.max_size})"    # never the DSN: it may hold a password


def select_backend(env: Mapping[str, str] | None = None, *, default_path: str | os.PathLike[str] | None = None) -> StoreBackend:
    """The backend the settings name (env: os.environ). default_path: the SQLite file when DSN_ENV names none
    (the board's <data>/board.db)."""
    env = os.environ if env is None else env
    kind = (env.get(BACKEND_ENV) or SQLITE).strip().lower()
    dsn = (env.get(DSN_ENV) or "").strip()
    if kind == SQLITE:
        if dsn:
            return SqliteStoreBackend(dsn)
        if default_path is None:
            from .. import config
            default_path = config.STATE_FILE.with_name("board.db")
        return SqliteStoreBackend(default_path)
    if kind in (POSTGRES, "postgresql"):
        try:
            max_size = int(env.get(POOL_MAX_ENV) or 10)
        except ValueError:
            raise ValueError(f"{POOL_MAX_ENV} must be a whole number") from None
        return PostgresStoreBackend(dsn, max_size=max_size, min_size=min(1, max_size))
    raise ValueError(f"{BACKEND_ENV}={kind!r}: choose one of {', '.join(KINDS)}")

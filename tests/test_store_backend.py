"""The board's persistence package (board/store/) and its StoreBackend interface (board/store/backend.py).

- the old flat names (board.db, board.threads, board.orders, board.senders, board.thread_ids) are the same module objects
  as the moved ones, so imports and patches through either name keep working;
- importing board.store, or a module of it, reads nothing: the state loads on the first attribute access, once;
- both backends meet one contract: SQLite always, Postgres when BOARD_TEST_POSTGRES_DSN names a test database;
- the backend is chosen by one setting (BOARD_STORE_BACKEND), and board.store.board_store() follows it.
Run:  uv run pytest tests/test_store_backend.py -q
"""
import os
import pathlib
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

import pytest

from board.store import backend
from board.store.backend import (BackendUnavailable, PostgresStoreBackend, SqliteStoreBackend, StoreBackend,
                                 select_backend)

HERE = pathlib.Path(__file__).resolve().parent.parent
PG_DSN = os.environ.get("BOARD_TEST_POSTGRES_DSN", "")


def run_python(code: str, data: pathlib.Path, **env: str) -> subprocess.CompletedProcess:
    """code in a fresh interpreter with its own BOARD_DATA: what a daemon or a script that imports the board sees."""
    full = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_STORE_")}
    full.update(BOARD_DATA=str(data), BOARD_DOTENV="0", **env)
    return subprocess.run([sys.executable, "-c", code], cwd=HERE, env=full, capture_output=True, text=True, timeout=120,
                          check=False)


# ---------------------------------------------------------------------------------------------- the package and shims

def test_old_names_are_the_moved_modules_themselves(tmp_path):
    # In a fresh interpreter: the suite's conftest swaps board.* in sys.modules per test file.
    code = (
        "import importlib, sys\n"
        "import board.db, board.threads, board.orders, board.senders, board.thread_ids\n"
        "from board import store\n"
        "for old, moved in (('db', 'db'), ('threads', 'threads'), ('orders', 'orders'), ('senders', 'senders'),\n"
        "                   ('thread_ids', 'ids')):\n"
        "    assert sys.modules['board.' + old] is sys.modules['board.store.' + moved], old\n"
        "    assert importlib.import_module('board.' + old) is getattr(store, moved), old\n"
        "assert board.db is store.db and board.threads is store.threads and board.thread_ids is store.ids\n"
        "from board.db import SqliteBoardStore\n"
        "from board.store.db import SqliteBoardStore as moved\n"
        "assert SqliteBoardStore is moved and moved.__module__ == 'board.store.db'\n"
        "print('ok')\n"
    )
    res = run_python(code, tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("ok")


def test_a_patch_through_the_old_name_reaches_the_code_in_board_store():
    import board.store.orders as moved
    calls = []
    with mock.patch("board.orders.footer", lambda msg: calls.append(msg) or "patched"):
        assert moved.footer({"id": "m1"}) == "patched"
    assert calls == [{"id": "m1"}]
    assert moved.footer is not None and moved.footer.__module__ == "board.store.orders"


def test_a_patch_of_board_store_reaches_the_state_module_and_is_undone():
    from board import store
    original = store.now
    with mock.patch.object(store, "now", lambda: "2027-01-01T00:00:00Z"):
        assert store.now() == "2027-01-01T00:00:00Z"
    assert store.now is original
    with mock.patch("board.store.now", lambda: "patched"):
        assert store.now() == "patched"
    assert store.now is original
    assert type(store) is types.ModuleType           # loaded: a plain module, every access an ordinary lookup


def test_core_cannot_be_imported_as_a_second_state(tmp_path):
    res = run_python("import board.store.core", tmp_path)
    assert res.returncode != 0
    assert "import board.store, not board.store.core" in res.stderr


def test_importing_the_persistence_modules_reads_nothing(tmp_path):
    code = (
        "import sys, types\n"
        "import board.db, board.thread_ids, board.orders, board.senders, board.store.backend, board.payload\n"
        "import board.daemons.supervisor\n"
        "s = sys.modules['board.store']\n"
        "assert type(s) is not types.ModuleType, 'board.store was loaded by an import'\n"
        "assert 'state' not in vars(s) and 'lock' not in vars(s)\n"
        "assert 'psycopg' not in sys.modules and 'psycopg_pool' not in sys.modules\n"
        "import pathlib, os\n"
        "assert not (pathlib.Path(os.environ['BOARD_DATA']) / 'board.db').exists()\n"
        "from board import store\n"
        "store.state\n"                                  # the first read loads it
        "assert type(s) is types.ModuleType and isinstance(store.state, dict)\n"
        "assert (pathlib.Path(os.environ['BOARD_DATA']) / 'board.db').exists()\n"
        "print('ok')\n"
    )
    res = run_python(code, tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("ok")


def test_from_board_import_store_loads_the_state_at_that_line_as_always(tmp_path):
    code = (
        "import sys, types\n"
        "import board.db\n"                              # a light import first: the package exists, unloaded
        "assert type(sys.modules['board.store']) is not types.ModuleType\n"
        "from board import store\n"                      # the board's own way in: loaded here, start-up clean-ups run
        "assert type(store) is types.ModuleType and 'state' in vars(store) and 'lock' in vars(store)\n"
        "import board\n"
        "assert board.store is store\n"
        "print('ok')\n"
    )
    res = run_python(code, tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("ok")


def test_a_write_before_the_first_read_is_kept(tmp_path):
    code = (
        "from board import store\n"
        "store.custom_marker = 7\n"                      # a write first: the state loads before it, not over it
        "assert store.custom_marker == 7 and isinstance(store.state, dict)\n"
        "print('ok')\n"
    )
    res = run_python(code, tmp_path)
    assert res.returncode == 0, res.stderr


def test_threads_reading_the_state_first_all_see_one_load(tmp_path):
    code = (
        "import threading, sys\n"
        "from board import store\n"
        "seen, gate = [], threading.Barrier(16)\n"
        "def read():\n"
        "    gate.wait(); seen.append(id(store.state))\n"
        "ts = [threading.Thread(target=read) for _ in range(16)]\n"
        "[t.start() for t in ts]; [t.join(60) for t in ts]\n"
        "assert len(seen) == 16 and len(set(seen)) == 1, seen\n"
        "print('ok')\n"
    )
    res = run_python(code, tmp_path)
    assert res.returncode == 0, res.stderr


def test_python_m_board_db_still_runs_the_database_command_line(tmp_path):
    res = subprocess.run([sys.executable, "-m", "board.db", "--help"], cwd=HERE, capture_output=True, text=True,
                         timeout=120, check=False, env={**os.environ, "BOARD_DATA": str(tmp_path), "BOARD_DOTENV": "0"})
    assert res.returncode == 0, res.stderr
    assert "usage" in res.stdout.lower()


# --------------------------------------------------------------------------------------------- choosing the backend

def test_sqlite_is_the_default_at_the_boards_own_database(tmp_path):
    chosen = select_backend({}, default_path=tmp_path / "board.db")
    assert isinstance(chosen, SqliteStoreBackend) and chosen.path == tmp_path / "board.db"
    assert isinstance(select_backend({"BOARD_STORE_BACKEND": "SQLite "}, default_path=tmp_path / "x.db"),
                      SqliteStoreBackend)
    other = select_backend({"BOARD_STORE_DSN": str(tmp_path / "elsewhere.db")}, default_path=tmp_path / "board.db")
    assert other.path == tmp_path / "elsewhere.db"


def test_one_setting_moves_the_board_to_postgres():
    chosen = select_backend({"BOARD_STORE_BACKEND": "postgres", "BOARD_STORE_DSN": "postgresql://u:secret@db/board",
                             "BOARD_STORE_POOL_MAX": "4"})
    assert isinstance(chosen, PostgresStoreBackend)
    assert (chosen.kind, chosen.paramstyle, chosen.max_size) == ("postgres", "format", 4)
    assert "secret" not in repr(chosen)              # a DSN may hold a password: never in a log line
    assert chosen._pool is None                      # nothing connected, no driver imported, until first use


def test_a_wrong_setting_is_refused_with_the_choices():
    with pytest.raises(ValueError, match="sqlite, postgres"):
        select_backend({"BOARD_STORE_BACKEND": "mysql"})
    with pytest.raises(ValueError, match="BOARD_STORE_DSN"):
        select_backend({"BOARD_STORE_BACKEND": "postgres"})
    with pytest.raises(ValueError, match="whole number"):
        select_backend({"BOARD_STORE_BACKEND": "postgres", "BOARD_STORE_DSN": "postgresql://x", "BOARD_STORE_POOL_MAX": "a"})


def test_board_store_follows_the_setting(tmp_path):
    code = (
        "import os\n"
        "from board import store\n"
        "from board.store.db import SqliteBoardStore\n"
        "assert isinstance(store.board_store(), SqliteBoardStore)\n"
        "os.environ['BOARD_STORE_BACKEND'] = 'postgres'\n"
        "os.environ['BOARD_STORE_DSN'] = 'postgresql://board@127.0.0.1:1/none'\n"
        "try:\n"
        "    store.board_store()\n"
        "except NotImplementedError as e:\n"
        "    assert 'Postgres BoardStore' in str(e); print('ok')\n"
    )
    res = run_python(code, tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("ok")


# ------------------------------------------------------------------------------------ the contract, for every backend

@pytest.fixture(params=["sqlite", "postgres"])
def store_backend(request, tmp_path):
    if request.param == "sqlite":
        chosen = SqliteStoreBackend(tmp_path / "contract.db")
    else:
        if not PG_DSN:
            pytest.skip("BOARD_TEST_POSTGRES_DSN names no test database")
        chosen = PostgresStoreBackend(PG_DSN, max_size=4)
    with chosen.connection(write=True) as con:
        con.execute("DROP TABLE IF EXISTS contract_kv")
        con.execute("CREATE TABLE contract_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    yield chosen
    chosen.close()


INSERT = {"qmark": "INSERT INTO contract_kv (k, v) VALUES (?, ?)", "format": "INSERT INTO contract_kv (k, v) VALUES (%s, %s)"}


def test_contract_every_backend_is_a_store_backend(store_backend):
    assert isinstance(store_backend, StoreBackend)
    assert store_backend.kind in backend.KINDS and store_backend.paramstyle in ("qmark", "format")
    assert store_backend.ping() is True


def test_contract_a_write_commits_and_a_failed_one_leaves_nothing(store_backend):
    insert = INSERT[store_backend.paramstyle]
    with store_backend.connection(write=True) as con:
        con.execute(insert, ("a", "1"))
    with pytest.raises(RuntimeError), store_backend.connection(write=True) as con:
        con.execute(insert, ("b", "2"))
        raise RuntimeError("the unit of work failed")
    with store_backend.connection() as con:
        rows = con.execute("SELECT k, v FROM contract_kv ORDER BY k").fetchall()
    assert [tuple(r) for r in rows] == [("a", "1")]


def test_contract_connections_are_per_unit_of_work(store_backend):
    with store_backend.connection() as first, store_backend.connection() as second:
        assert first is not second
    seen: list[int] = []

    def grab():
        with store_backend.connection() as con:
            seen.append(id(con))
            time.sleep(0.05)                         # held at once by every thread: never one connection shared
    threads = [threading.Thread(target=grab) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert len(seen) == 4 and len(set(seen)) == 4


def test_contract_close_then_use_opens_again(store_backend):
    store_backend.close()
    assert store_backend.ping() is True


# -------------------------------------------------------------------------------------------- the two adapters

def test_sqlite_opens_its_board_store_once_for_all_threads(tmp_path):
    chosen = SqliteStoreBackend(tmp_path / "board.db")
    gate, seen = threading.Barrier(12), []

    def open_it():
        gate.wait()
        seen.append(chosen.board_store())
    threads = [threading.Thread(target=open_it) for _ in range(12)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    from board.store.db import SqliteBoardStore
    assert len(seen) == 12 and all(s is seen[0] for s in seen) and isinstance(seen[0], SqliteBoardStore)
    assert chosen.board_store().get_thread("missing") is None


def test_sqlite_once_open_takes_no_python_lock(tmp_path):
    chosen = SqliteStoreBackend(tmp_path / "board.db")
    chosen.board_store()
    done = threading.Event()
    with chosen._open_lock:                          # held by "someone else": the open path must not wait for it

        def use():
            assert chosen.ping()
            done.set()
        worker = threading.Thread(target=use)
        worker.start()
        assert done.wait(5), "a connection waited for the open lock after the database was open"
    worker.join(5)


def test_sqlite_database_is_in_wal_mode(tmp_path):
    chosen = SqliteStoreBackend(tmp_path / "board.db")
    chosen.board_store()
    with chosen.connection() as con:
        assert str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"


def test_postgres_without_its_driver_says_what_is_missing():
    try:
        import psycopg_pool  # noqa: F401
    except ImportError:
        pass
    else:
        pytest.skip("psycopg_pool is installed here: the missing-driver message can't be shown")
    chosen = PostgresStoreBackend("postgresql://board@127.0.0.1:1/none")
    with pytest.raises(BackendUnavailable, match="psycopg"):
        with chosen.connection():
            pass
    with pytest.raises(BackendUnavailable):
        chosen.ping()
    with pytest.raises(NotImplementedError, match="BOARD_STORE_BACKEND=sqlite"):
        chosen.board_store()


def test_postgres_refuses_a_pool_that_cannot_work():
    with pytest.raises(ValueError):
        PostgresStoreBackend("postgresql://x", min_size=5, max_size=2)
    with pytest.raises(ValueError):
        PostgresStoreBackend("postgresql://x", max_size=0)


if __name__ == "__main__":
    unittest.main()

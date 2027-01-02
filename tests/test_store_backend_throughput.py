"""Concurrent reads and writes through the SQLite StoreBackend (board/store/backend.py), measured.

Readers and writers run at once on one WAL database for a fixed time. What must hold:
  - no "database is locked" (or any other) error, however the threads interleave: writers queue in the database
    (BEGIN IMMEDIATE, busy timeout), they are not refused;
  - readers are not held up by writers: a reader's slowest reads with writers running stay close to its reads alone,
    and a read while a write transaction is open returns at once, with the last committed rows;
  - the backend adds no lock of its own: its throughput stays with that of SqliteBoardStore's connections used directly.
The numbers are printed as one STORE_BENCH line (run with -s to see them).
Run:  uv run pytest tests/test_store_backend_throughput.py -q -s
"""
import json
import statistics
import threading
import time

from board.store.backend import SqliteStoreBackend

WRITERS, READERS, SECONDS = 4, 8, 1.5


def prepare(chosen) -> None:
    with chosen.connection(write=True) as con:
        con.execute("CREATE TABLE IF NOT EXISTS bench_rows (id INTEGER PRIMARY KEY, writer INTEGER NOT NULL, body TEXT NOT NULL)")


def run(connection, writers: int, readers: int, seconds: float) -> dict:
    """writers and readers threads on connection(write=...) for seconds: counts, read latencies, errors."""
    stop, errors = threading.Event(), []
    writes = [0] * writers
    reads = [0] * readers
    latencies: list[list[float]] = [[] for _ in range(readers)]
    start = threading.Barrier(writers + readers + 1)

    def write(n: int) -> None:
        start.wait()
        try:
            while not stop.is_set():
                with connection(write=True) as con:
                    con.execute("INSERT INTO bench_rows (writer, body) VALUES (?, ?)", (n, "x" * 256))
                writes[n] += 1
        except Exception as e:  # every error fails the test, counted and shown
            errors.append(f"writer {n}: {type(e).__name__}: {e}")

    def read(n: int) -> None:
        start.wait()
        try:
            while not stop.is_set():
                began = time.perf_counter()
                with connection() as con:
                    con.execute("SELECT COUNT(*), MAX(id) FROM bench_rows").fetchone()
                latencies[n].append(time.perf_counter() - began)
                reads[n] += 1
        except Exception as e:
            errors.append(f"reader {n}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=write, args=(i,)) for i in range(writers)]
    threads += [threading.Thread(target=read, args=(i,)) for i in range(readers)]
    for t in threads:
        t.start()
    start.wait()
    began = time.perf_counter()
    time.sleep(seconds)
    stop.set()
    for t in threads:
        t.join(30)
    elapsed = time.perf_counter() - began
    lat = sorted(x for per in latencies for x in per) or [0.0]
    return {
        "writes_per_s": round(sum(writes) / elapsed, 1),
        "reads_per_s": round(sum(reads) / elapsed, 1),
        "read_p50_ms": round(statistics.median(lat) * 1000, 3),
        "read_p99_ms": round(lat[min(len(lat) - 1, int(len(lat) * 0.99))] * 1000, 3),
        "errors": errors,
    }


def test_concurrent_reads_and_writes_never_lock_and_readers_never_wait(tmp_path):
    chosen = SqliteStoreBackend(tmp_path / "bench.db")
    prepare(chosen)
    alone = run(chosen.connection, writers=0, readers=READERS, seconds=SECONDS / 2)
    mixed = run(chosen.connection, writers=WRITERS, readers=READERS, seconds=SECONDS)

    direct_db = SqliteStoreBackend(tmp_path / "direct.db")
    prepare(direct_db)
    direct = run(direct_db.board_store().lease_connection, writers=WRITERS, readers=READERS, seconds=SECONDS)

    with chosen.connection() as con:
        rows = con.execute("SELECT COUNT(*) FROM bench_rows").fetchone()[0]
    receipt = {"writers": WRITERS, "readers": READERS, "seconds": SECONDS, "readers_alone": alone, "mixed": mixed,
               "sqlite_board_store_direct": direct, "rows_committed": rows}
    print("STORE_BENCH " + json.dumps(receipt, sort_keys=True))

    assert alone["errors"] == [] and mixed["errors"] == [] and direct["errors"] == []    # not one "database is locked"
    assert rows >= mixed["writes_per_s"] * SECONDS * 0.9                                 # every counted write committed
    assert mixed["writes_per_s"] >= 50, receipt
    assert mixed["reads_per_s"] >= 200, receipt
    # Readers don't queue behind writers (WAL): their slow tail with writers running stays near their tail alone.
    assert mixed["read_p99_ms"] <= max(50.0, 10 * alone["read_p99_ms"]), receipt
    # The backend is SqliteBoardStore's own connections plus a lock-free lookup: no throughput of its own lost.
    assert mixed["reads_per_s"] >= direct["reads_per_s"] / 3, receipt
    assert mixed["writes_per_s"] >= direct["writes_per_s"] / 3, receipt


def test_a_read_during_an_open_write_returns_at_once_with_the_committed_rows(tmp_path):
    chosen = SqliteStoreBackend(tmp_path / "bench.db")
    prepare(chosen)
    with chosen.connection(write=True) as con:
        con.execute("INSERT INTO bench_rows (writer, body) VALUES (0, 'committed')")
    inside, release, second_done = threading.Event(), threading.Event(), threading.Event()
    timings: dict[str, float] = {}

    def long_write() -> None:
        with chosen.connection(write=True) as con:
            con.execute("INSERT INTO bench_rows (writer, body) VALUES (1, 'uncommitted')")
            inside.set()
            release.wait(10)

    def second_write() -> None:
        began = time.perf_counter()
        with chosen.connection(write=True) as con:       # waits in the database for the first writer, then goes
            con.execute("INSERT INTO bench_rows (writer, body) VALUES (2, 'queued')")
        timings["second_writer_s"] = time.perf_counter() - began
        second_done.set()

    first = threading.Thread(target=long_write)
    first.start()
    assert inside.wait(10)
    second = threading.Thread(target=second_write)
    second.start()
    began = time.perf_counter()
    with chosen.connection() as con:
        seen = [r[0] for r in con.execute("SELECT body FROM bench_rows ORDER BY id").fetchall()]
    read_s = time.perf_counter() - began
    time.sleep(0.3)
    assert not second_done.is_set(), "a second writer went in while the first one's transaction was open"
    release.set()
    first.join(10)
    second.join(10)
    with chosen.connection() as con:
        final = [r[0] for r in con.execute("SELECT body FROM bench_rows ORDER BY id").fetchall()]
    print("STORE_BENCH_OPEN_WRITE " + json.dumps({"read_ms": round(read_s * 1000, 3),
                                                   "second_writer_ms": round(timings["second_writer_s"] * 1000, 1)}))
    assert seen == ["committed"]                          # the last committed snapshot, not the open transaction's row
    assert read_s < 0.2, f"a read waited {read_s:.3f}s for an open write transaction"
    assert final == ["committed", "uncommitted", "queued"]
    assert timings["second_writer_s"] >= 0.3              # it queued behind the first writer and then committed

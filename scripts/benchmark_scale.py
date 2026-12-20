"""Repeatable zero-cost Board + SQLite scale (10 / 100 / 1,000 threads) and chaos benchmark harness.

Runs a live `server.py` process against isolated temporary BOARD_DATA with the first-class
`fixture-agent` CLI engine and deterministic zero-cost decider/summary mode. Measures:
  - End-to-end thread run & decision-queue throughput (0 USD, 0 paid LLM calls)
  - HTTP `/api/state` (full & `?lazy=1`) and `/api/threads` (`tab=all|done|waiting`, `thread=<id>`) p50/p95 & payload KB
  - SSE `/api/events` initial snapshot KB and incremental diff frame p50/p95/max KB
  - SQLite WAL file size, `PRAGMA integrity_check`, read/write p50/p95, and concurrent WAL contention
  - Server process RSS (steady & peak) and CPU usage
  - Chaos fault injection (mid_turn_exit, malformed_jsonl, slow_chunks + live steer + SSE disconnect,
    reconnect + SIGKILL server restart recovery, concurrent HTTP/SQLite writes)

Usage:
  python3 scripts/benchmark_scale.py --tiers 10,100,1000 --out-json bench.json --out-md bench.md
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import platform
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from board.db import SqliteBoardStore  # noqa: E402


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 3)


def summarize_samples(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "mean": 0.0}
    return {
        "count": len(values),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": round(max(values), 3),
        "mean": round(sum(values) / len(values), 3),
    }


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def read_proc_metrics(pid: int) -> dict[str, float]:
    """Read Linux /proc RSS (MB), peak RSS (MB), and cumulative CPU seconds."""
    out = {"rss_mb": 0.0, "hwm_mb": 0.0, "cpu_s": 0.0}
    if sys.platform != "linux":
        return out
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                out["rss_mb"] = round(int(line.split()[1]) / 1024.0, 2)
            elif line.startswith("VmHWM:"):
                out["hwm_mb"] = round(int(line.split()[1]) / 1024.0, 2)
    except (OSError, ValueError):
        pass
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = raw.rpartition(") ")[2].split()
        utime = int(fields[11])
        stime = int(fields[12])
        ticks = os.sysconf("SC_CLK_TCK")
        out["cpu_s"] = round((utime + stime) / float(ticks), 3)
    except (OSError, ValueError, IndexError):
        pass
    return out


class ProcSampler:
    def __init__(self, pid: int, interval: float = 0.25) -> None:
        self.pid = pid
        self.interval = interval
        self._stop = threading.Event()
        self.samples: list[dict[str, float]] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            m = read_proc_metrics(self.pid)
            if m["rss_mb"] > 0:
                self.samples.append(m)
            self._stop.wait(self.interval)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(timeout=2)
        final = read_proc_metrics(self.pid)
        if final["rss_mb"] > 0:
            self.samples.append(final)
        rss = [s["rss_mb"] for s in self.samples]
        hwm = [s["hwm_mb"] for s in self.samples]
        cpus = [s["cpu_s"] for s in self.samples]
        return {
            "rss_mb_p50": percentile(rss, 0.50),
            "rss_mb_max": round(max(rss), 2) if rss else 0.0,
            "hwm_mb_max": round(max(hwm), 2) if hwm else 0.0,
            "cpu_total_s": round(max(cpus) - min(cpus), 3) if len(cpus) >= 2 else (cpus[-1] if cpus else 0.0),
            "samples": len(self.samples),
        }


class SSECollector:
    """Real HTTP SSE subscriber against GET /api/events."""

    def __init__(self, port: int, cookie: str) -> None:
        self.port = port
        self.cookie = cookie
        self._stop = threading.Event()
        self._conn: HTTPConnection | None = None
        self.initial_kb: float = 0.0
        self.delta_kb: list[float] = []
        self.frames: int = 0
        self.errors: int = 0
        self.ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        self.ready.wait(timeout=10)

    def _run(self) -> None:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        self._conn = conn
        try:
            conn.request("GET", "/api/events", headers={"Cookie": self.cookie, "Host": f"127.0.0.1:{self.port}"})
            resp = conn.getresponse()
            if resp.status != 200:
                self.errors += 1
                self.ready.set()
                return
            while not self._stop.is_set():
                line = resp.fp.readline()
                if not line:
                    break
                if line.startswith(b"data: "):
                    payload = line[6:].strip()
                    if payload == b"1":
                        continue
                    size_kb = len(line) / 1000.0
                    self.frames += 1
                    if self.frames == 1:
                        self.initial_kb = round(size_kb, 3)
                        self.ready.set()
                    else:
                        self.delta_kb.append(round(size_kb, 3))
        except Exception:
            if not self._stop.is_set():
                self.errors += 1
        finally:
            self.ready.set()
            try:
                conn.close()
            except OSError:
                pass

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._conn is not None and self._conn.sock is not None:
            try:
                self._conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._conn.close()
            except OSError:
                pass
        self._thread.join(timeout=3)
        return {
            "frames": self.frames,
            "initial_snapshot_kb": self.initial_kb,
            "delta_kb": summarize_samples(self.delta_kb),
            "errors": self.errors,
        }


class LiveBoard:
    """Manages a live `server.py` subprocess for realistic black-box HTTP/SSE/SQLite benchmarks."""

    def __init__(
        self,
        data_dir: Path,
        work_dir: Path,
        *,
        local_runs_max: int = 16,
        decider_mode: str = "stub",
        extra_env: dict[str, str] | None = None,
        extra_settings: dict[str, Any] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.work_dir = work_dir
        self.port = free_port()
        self.settings_file = data_dir / "board-settings.json"
        self.authority_file = data_dir / "authority.md"
        self.local_runs_max = local_runs_max
        self.decider_mode = decider_mode
        self.extra_env = dict(extra_env or {})
        self.extra_settings = dict(extra_settings or {})
        self.proc: subprocess.Popen[bytes] | None = None
        self.cookie = ""
        self.origin = f"http://127.0.0.1:{self.port}"
        self._write_config()

    def _write_config(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        settings = {
            "agents": "fixture-agent",
            "review_gate": False,
            "default_where": "local",
            "local_runs_max": self.local_runs_max,
            "self_update": {"mode": "off"},
            "fixture_agent": {
                "enabled": True,
                "model": "fixture-mixed",
                "decider_mode": self.decider_mode,
                "decision": "auto",
            },
            **self.extra_settings,
        }
        self.settings_file.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        if not self.authority_file.exists():
            src = ROOT / "authority.example.md"
            self.authority_file.write_text(src.read_text(encoding="utf-8") if src.is_file() else "# Authority\n", encoding="utf-8")

    def start(self, *, timeout_s: float = 25.0) -> None:
        env = dict(os.environ)
        env.update({
            "BOARD_DATA": str(self.data_dir),
            "BOARD_PORT": str(self.port),
            "BOARD_SETTINGS": str(self.settings_file),
            "BOARD_AUTHORITY": str(self.authority_file),
            "BOARD_POLICY": "strict",
            "BOARD_SELF_UPDATE": "0",
            "BOARD_CANARY": "0",
            "BOARD_NO_BROWSER": "1",
            "BOARD_FIXTURE_AGENT": "1",
            "BOARD_FIXTURE_DECIDER_MODE": self.decider_mode,
            **self.extra_env,
        })
        env.pop("BOARD_SESSION", None)
        env.pop("BOARD_SESSION_FILE", None)
        log_out = open(self.data_dir / "server-bench.log", "ab")
        self._log_file = log_out
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(ROOT / "server.py")],
            cwd=str(ROOT),
            env=env,
            stdout=log_out,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server.py exited early with code {self.proc.returncode}")
            try:
                conn = HTTPConnection("127.0.0.1", self.port, timeout=2)
                conn.request("GET", "/login", headers={"Host": f"127.0.0.1:{self.port}"})
                with conn.getresponse() as r:
                    r.read()
                    if r.status in (200, 303) and r.getheader("Set-Cookie"):
                        self.cookie = str(r.getheader("Set-Cookie")).split(";", 1)[0]
                        conn.close()
                        return
                conn.close()
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("Timed out waiting for live Board server to start")

    def stop(self, *, hard: bool = False) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                if hard:
                    self.proc.kill()
                else:
                    self.proc.terminate()
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if getattr(self, "_log_file", None) is not None:
            try:
                self._log_file.close()
            except OSError:
                pass

    def request(self, path: str, body: dict[str, Any] | None = None, *, timeout: float = 30.0) -> tuple[int, bytes, float]:
        headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Cookie": self.cookie,
        }
        raw_body: bytes | None = None
        if body is not None:
            headers["Origin"] = self.origin
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body).encode("utf-8")
        t0 = time.perf_counter()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET" if body is None else "POST", path, raw_body, headers)
            with conn.getresponse() as resp:
                data = resp.read()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return resp.status, data, elapsed_ms
        finally:
            conn.close()

    def get_json(self, path: str, *, timeout: float = 30.0) -> tuple[int, dict[str, Any], float, int]:
        code, raw, ms = self.request(path, None, timeout=timeout)
        return code, (json.loads(raw) if raw else {}), ms, len(raw)

    def post_json(self, path: str, body: dict[str, Any], *, timeout: float = 30.0) -> tuple[int, dict[str, Any], float, int]:
        code, raw, ms = self.request(path, body, timeout=timeout)
        return code, (json.loads(raw) if raw else {}), ms, len(raw)


def seed_historical_threads(data_dir: Path, work_dir: Path, count: int, *, messages_per_thread: int = 4) -> None:
    """Pre-seed realistic anonymized multi-turn threads into SQLite WAL for large-scale tiers."""
    db_path = data_dir / "board.db"
    repo = SqliteBoardStore(db_path)
    threads: dict[str, Any] = {}
    messages: list[dict[str, Any]] = []
    stamp = "2026-12-16T12:00:00Z"
    statuses = ("done", "done", "done", "need", "waiting")
    for i in range(count):
        tid = f"S{i + 1:04d}"
        st = statuses[i % len(statuses)]
        profile = "large" if i % 10 == 0 else ("medium" if i % 3 == 0 else "small")
        pad_len = 8000 if profile == "large" else (1800 if profile == "medium" else 350)
        threads[tid] = {
            "id": tid,
            "title": f"Fixture corpus thread {i + 1} ({profile})",
            "goal": f"Verify anonymized replay workload {i + 1}",
            "cwd": str(work_dir),
            "engine": "fixture-agent",
            "model": f"fixture-{profile}",
            "driver": "board",
            "status": st,
            "run": "idle",
            "updated": stamp,
            "done": f"Verified replay {i + 1}",
            "left": "none" if st == "done" else "pending follow-up check",
            "needs": "" if st == "done" else "confirm next step",
            "fixture_sid": f"{tid}-seed",
        }
        for m_idx in range(messages_per_thread):
            body = (
                f"Anonymized replay report for {tid} turn {m_idx + 1}/{messages_per_thread}. "
                + ("x" * pad_len if m_idx == messages_per_thread - 1 else "ok")
                + "\n\nDONE: verified\nLEFT: none\nNEEDS YOU: nothing\nGOAL REACHED: yes"
            )
            messages.append({
                "id": f"{tid}-m{m_idx + 1}",
                "thread": tid,
                "principal": "user" if m_idx == 0 else "board",
                "state": "answered",
                "text": f"Replay prompt {m_idx + 1} for {tid}",
                "answer": body,
                "title": f"Turn {m_idx + 1}",
                "subtitle": "Deterministic fixture summary",
                "summary": f"Completed anonymized turn {m_idx + 1} for {tid}.",
                "at": stamp,
                "startedAt": stamp,
                "answeredAt": stamp,
                "cost": 0.0,
            })
    repo.write_state({"threads": threads, "messages": messages, "permissions": [], "alwaysAllowed": {}, "batches": {}})


def measure_sqlite(db_path: Path, sample_tids: list[str]) -> dict[str, Any]:
    """Measure SQLite WAL file sizes, integrity, read/write latencies, and concurrent WAL contention."""
    wal_path = db_path.with_name(db_path.name + "-wal")
    db_kb = round(db_path.stat().st_size / 1000.0, 2) if db_path.is_file() else 0.0
    wal_kb = round(wal_path.stat().st_size / 1000.0, 2) if wal_path.is_file() else 0.0
    with closing(sqlite3.connect(db_path, timeout=30.0)) as con:
        journal = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        integrity = str(con.execute("PRAGMA integrity_check").fetchone()[0]).lower()
        page_count = int(con.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(con.execute("PRAGMA page_size").fetchone()[0])

    repo = SqliteBoardStore(db_path)
    read_state_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        st = repo.read_state()
        if st is None:
            raise RuntimeError("board.db snapshot missing during benchmark")
        read_state_ms.append((time.perf_counter() - t0) * 1000.0)

    recent_ms: list[float] = []
    limits = {tid: 2 for tid in sample_tids[:200]}
    for _ in range(15):
        t0 = time.perf_counter()
        repo.read_recent_messages(limits)
        recent_ms.append((time.perf_counter() - t0) * 1000.0)

    get_thread_ms: list[float] = []
    for tid in (sample_tids * 3)[:30]:
        t0 = time.perf_counter()
        repo.get_thread(tid)
        get_thread_ms.append((time.perf_counter() - t0) * 1000.0)

    # Concurrent WAL contention: 6 readers + 4 writers doing real transactions simultaneously
    wal_read_ms: list[float] = []
    wal_write_ms: list[float] = []
    wal_errors = 0
    err_lock = threading.Lock()
    barrier = threading.Barrier(10)

    def _reader(idx: int) -> None:
        nonlocal wal_errors
        local = SqliteBoardStore(db_path)
        tid = sample_tids[idx % len(sample_tids)]
        barrier.wait()
        for _ in range(12):
            t0 = time.perf_counter()
            try:
                local.get_thread(tid)
                local.read_recent_messages({tid: 2})
            except Exception:
                with err_lock:
                    wal_errors += 1
            else:
                wal_read_ms.append((time.perf_counter() - t0) * 1000.0)

    def _writer(idx: int) -> None:
        nonlocal wal_errors
        local = SqliteBoardStore(db_path)
        tid = sample_tids[idx % len(sample_tids)]
        barrier.wait()
        for step in range(8):
            t0 = time.perf_counter()
            try:
                local.event(tid, "bench", "wal.probe", f"c-{idx}-{step}", "", {"step": step})
            except Exception:
                with err_lock:
                    wal_errors += 1
            else:
                wal_write_ms.append((time.perf_counter() - t0) * 1000.0)

    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(_reader, i) for i in range(6)] + [pool.submit(_writer, i) for i in range(4)]
        for f in futs:
            f.result()

    return {
        "journal_mode": journal,
        "integrity_check": integrity,
        "db_kb": db_kb,
        "wal_kb": wal_kb,
        "allocated_kb": round((page_count * page_size) / 1000.0, 2),
        "read_state_ms": summarize_samples(read_state_ms),
        "read_recent_messages_ms": summarize_samples(recent_ms),
        "get_thread_ms": summarize_samples(get_thread_ms),
        "concurrent_wal_read_ms": summarize_samples(wal_read_ms),
        "concurrent_wal_write_ms": summarize_samples(wal_write_ms),
        "concurrent_wal_errors": wal_errors,
    }


def audit_zero_cost(data_dir: Path) -> dict[str, Any]:
    """Verify zero USD cost and zero paid LLM calls in decisions & usage logs."""
    decisions_count = 0
    decision_kinds: dict[str, int] = {}
    dec_files: list[Path] = []
    main_dec = data_dir / "decisions.jsonl"
    if main_dec.is_file():
        dec_files.append(main_dec)
    dec_dir = data_dir / "decisions"
    if dec_dir.is_dir():
        dec_files.extend(sorted(dec_dir.glob("*.jsonl")))
    for f in dec_files:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                decisions_count += 1
                kind = str(row.get("decision") or "unknown")
                decision_kinds[kind] = decision_kinds.get(kind, 0) + 1

    total_usd = 0.0
    run_engines: dict[str, str] = {}
    invalid_rows = 0
    engines_seen: dict[str, int] = {}
    usage_file = data_dir / "usage.jsonl"
    if usage_file.is_file():
        for raw_line in usage_file.read_bytes().splitlines():
            if not raw_line.strip():
                continue
            try:
                row = json.loads(raw_line.decode("utf-8"))
            except ValueError:
                invalid_rows += 1
                continue
            if not isinstance(row, dict):
                invalid_rows += 1
                continue
            event = row.get("ev")
            run = str(row.get("run") or "")
            eng = row.get("engine")
            if event in ("backfill", "tokens-filled", "use-filled", "spend-filled") and not eng:
                if any(k in row for k in ("cost", "spend", "cost_usd")):
                    invalid_rows += 1
                continue
            if event in ("update", "end") and not eng:
                eng = run_engines.get(run)
            if not isinstance(eng, str) or not eng.strip():
                invalid_rows += 1
                continue
            if event == "start" and run:
                run_engines[run] = eng
            engines_seen[eng] = engines_seen.get(eng, 0) + 1
            # A row can report both measured cost and estimated spend. Count it once.
            # record_end writes null when an injected failure prevents a result.
            if event == "end" and row.get("outcome") == "failed" and row.get("cost") is None:
                row.pop("cost", None)
            amounts = [row[k] for k in ("cost", "spend", "cost_usd") if k in row]
            if any(type(v) not in (int, float) or not 0 <= v < math.inf for v in amounts):
                invalid_rows += 1
                continue
            total_usd += max(amounts, default=0.0)
    paid_engines = {k: v for k, v in engines_seen.items() if k and k != "fixture-agent"}
    return {
        "decisions_logged": decisions_count,
        "decision_kinds": decision_kinds,
        "usage_engines": engines_seen,
        "paid_llm_calls": sum(paid_engines.values()),
        "total_cost_usd": total_usd,
        "invalid_usage_rows": invalid_rows,
        "zero_cost_verified": bool(engines_seen) and not (invalid_rows or paid_engines or total_usd),
    }


def probe_http_endpoints(board: LiveBoard, sample_tids: list[str], *, iterations: int = 20) -> dict[str, Any]:
    """Measure real HTTP p50/p95 latencies and payload sizes for /api/state and /api/threads."""
    endpoints = {
        "api_state_full": "/api/state",
        "api_state_lazy": "/api/state?lazy=1",
        "api_threads_all": "/api/threads?tab=all",
        "api_threads_done": "/api/threads?tab=done",
        "api_threads_waiting": "/api/threads?tab=waiting",
    }
    results: dict[str, Any] = {}
    for name, path in endpoints.items():
        lat_ms: list[float] = []
        sizes_kb: list[float] = []
        errors = 0
        for _ in range(iterations):
            code, _data, ms, nbytes = board.get_json(path, timeout=45.0)
            if code != 200:
                errors += 1
            else:
                lat_ms.append(ms)
                sizes_kb.append(nbytes / 1000.0)
        results[name] = {
            "latency_ms": summarize_samples(lat_ms),
            "payload_kb": summarize_samples(sizes_kb),
            "errors": errors,
        }

    # Single-thread lookup (/api/threads?thread=<tid>)
    single_lat: list[float] = []
    single_kb: list[float] = []
    single_err = 0
    for i in range(iterations):
        tid = sample_tids[i % len(sample_tids)]
        code, _data, ms, nbytes = board.get_json(f"/api/threads?thread={tid}", timeout=30.0)
        if code != 200:
            single_err += 1
        else:
            single_lat.append(ms)
            single_kb.append(nbytes / 1000.0)
    results["api_threads_single"] = {
        "latency_ms": summarize_samples(single_lat),
        "payload_kb": summarize_samples(single_kb),
        "errors": single_err,
    }
    return results


def run_scale_tier(
    total_threads: int,
    *,
    live_runs: int,
    local_runs_max: int = 16,
    sse_clients: int = 2,
    http_iterations: int = 20,
) -> dict[str, Any]:
    """Execute one full repeatable scale tier (e.g. 10, 100, or 1,000 threads)."""
    with tempfile.TemporaryDirectory(prefix=f"board-bench-{total_threads}-") as tmp:
        root = Path(tmp)
        data_dir = root / "data"
        work_dir = root / "work"
        data_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)

        seeded = max(0, total_threads - live_runs)
        seed_s = 0.0
        if seeded > 0:
            t_seed = time.perf_counter()
            seed_historical_threads(data_dir, work_dir, seeded)
            seed_s = round(time.perf_counter() - t_seed, 3)

        board = LiveBoard(data_dir, work_dir, local_runs_max=local_runs_max, decider_mode="stub")
        t_boot = time.perf_counter()
        board.start(timeout_s=45.0)
        boot_ms = round((time.perf_counter() - t_boot) * 1000.0, 2)
        if board.proc is None:
            raise RuntimeError("Board process failed to start")
        sampler = ProcSampler(board.proc.pid)
        sampler.start()
        collectors = [SSECollector(board.port, board.cookie) for _ in range(sse_clients)]
        for c in collectors:
            c.start()

        created_tids: list[str] = []
        create_lat_ms: list[float] = []
        create_errors = 0
        t_wave = time.perf_counter()
        try:
            def _create_one(idx: int) -> tuple[str, float, bool]:
                profile = "large" if idx % 8 == 0 else ("medium" if idx % 3 == 0 else "small")
                turns = 2 if idx % 5 == 0 else 1
                model = f"fixture-{profile}/turns:{turns}"
                code, out, ms, _ = board.post_json("/api/threads/new", {
                    "title": f"Scale T{total_threads} live {idx + 1}",
                    "goal": f"Complete deterministic fixture replay {idx + 1}",
                    "cwd": str(work_dir),
                    "engine": "fixture-agent",
                    "model": model,
                    "where": "local",
                    "first_message": f"Run anonymized benchmark workload {idx + 1} (profile={profile}, turns={turns}).",
                }, timeout=45.0)
                return str(out.get("thread") or ""), ms, code == 200

            with ThreadPoolExecutor(max_workers=min(8, max(1, live_runs))) as pool:
                for tid, ms, ok in pool.map(_create_one, range(live_runs)):
                    create_lat_ms.append(ms)
                    if ok and tid:
                        created_tids.append(tid)
                    else:
                        create_errors += 1

            # Wait for all live runs and their decider/summary passes to settle
            deadline = time.monotonic() + max(90.0, live_runs * 2.5)
            settled = False
            while time.monotonic() < deadline:
                code, st, _, _ = board.get_json("/api/state?lazy=1", timeout=45.0)
                if code == 200:
                    th_map = st.get("threads") or {}
                    counts = st.get("tabCounts") or {}
                    working = int(counts.get("working") or 0)
                    running_live = sum(
                        1 for tid in created_tids
                        if tid in th_map and (th_map[tid].get("run") == "running" or th_map[tid].get("deciding") or th_map[tid].get("slotWait"))
                    )
                    if working == 0 and running_live == 0:
                        settled = True
                        break
                time.sleep(0.25)
            wave_s = round(time.perf_counter() - t_wave, 3)

            # Probe HTTP endpoints and steady-state SSE initial snapshot at full tier scale
            all_sample_tids = list(created_tids)
            if seeded > 0:
                all_sample_tids += [f"S{i + 1:04d}" for i in range(min(seeded, 50))]
            http_metrics = probe_http_endpoints(board, all_sample_tids, iterations=http_iterations)
            steady_sse = SSECollector(board.port, board.cookie)
            steady_sse.start()
            steady_sse_stats = steady_sse.stop()

            # Final state snapshot counts
            final_code, final_state, _, _ = board.get_json("/api/state?lazy=1", timeout=45.0)
            tab_counts = final_state.get("tabCounts") or {}
            settled = settled and final_code == 200 and tab_counts.get("working") == 0
            sse_stats = [c.stop() for c in collectors]
            proc_stats = sampler.stop()
        finally:
            board.stop()

        # Measure SQLite WAL metrics directly against the persisted board.db
        sqlite_metrics = measure_sqlite(data_dir / "board.db", all_sample_tids)
        cost_audit = audit_zero_cost(data_dir)
        all_deltas = [v for c in collectors for v in c.delta_kb]
        return {
            "tier_threads": total_threads,
            "seeded_threads": seeded,
            "attempted_creates": live_runs,
            "accepted_creates": len(created_tids),
            "seed_s": seed_s,
            "server_boot_ms": boot_ms,
            "live_wave_s": wave_s,
            "live_wave_settled": settled,
            "accepted_creates_per_s": round(len(created_tids) / wave_s, 2) if wave_s > 0 else 0.0,
            "create_thread_ms": summarize_samples(create_lat_ms),
            "create_errors": create_errors,
            "tab_counts": tab_counts,
            "http": http_metrics,
            "sse": {
                "clients": sse_clients,
                "initial_snapshot_kb_mean": steady_sse_stats["initial_snapshot_kb"],
                "total_frames": sum(s["frames"] for s in sse_stats),
                "delta_kb_p50": percentile(all_deltas, 0.50),
                "delta_kb_p95": percentile(all_deltas, 0.95),
                "delta_kb_max": round(max(all_deltas, default=0.0), 3),
                "errors": sum(s["errors"] for s in sse_stats) + steady_sse_stats["errors"],
            },
            "sqlite": sqlite_metrics,
            "process": proc_stats,
            "audit": cost_audit,
        }


def run_chaos_suite() -> dict[str, Any]:
    """Run real fault-injection chaos scenarios against a live Board + SQLite server."""
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="board-bench-chaos-") as tmp:
        root = Path(tmp)
        data_dir = root / "data"
        work_dir = root / "work"
        data_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)

        board = LiveBoard(data_dir, work_dir, local_runs_max=8, decider_mode="stub")
        board.start(timeout_s=30.0)
        try:
            # 1. mid_turn_exit chaos: process exits mid-stream without result -> brokeOff=True, state=failed
            c1, o1, _, _ = board.post_json("/api/threads/new", {
                "title": "Chaos mid-turn exit",
                "goal": "Verify brokeOff detection on abrupt mid-turn exit",
                "cwd": str(work_dir),
                "engine": "fixture-agent",
                "model": "fixture-medium/chaos:mid_turn_exit:2",
                "where": "local",
                "first_message": "Trigger mid-turn crash.",
            })
            tid_exit = str(o1.get("thread") or "")
            if c1 != 200 or not tid_exit:
                raise RuntimeError(f"failed to create mid_turn_exit thread: {c1} {o1}")

            # 2. malformed_jsonl chaos: corrupt JSON lines mid-stream -> runner & read_run recover cleanly
            c2, o2, _, _ = board.post_json("/api/threads/new", {
                "title": "Chaos malformed JSONL",
                "goal": "Verify stream parser survives malformed JSONL",
                "cwd": str(work_dir),
                "engine": "fixture-agent",
                "model": "fixture-medium/chaos:malformed_jsonl",
                "where": "local",
                "first_message": "Inject malformed JSONL mid-stream.",
            })
            tid_mal = str(o2.get("thread") or "")
            if c2 != 200 or not tid_mal:
                raise RuntimeError(f"failed to create malformed_jsonl thread: {c2} {o2}")

            # 3. slow_chunks + live steer + SSE disconnect/reconnect
            sse1 = SSECollector(board.port, board.cookie)
            sse1.start()
            c3, o3, _, _ = board.post_json("/api/threads/new", {
                "title": "Chaos slow chunks and steer",
                "goal": "Verify steering and SSE reconnect during slow streaming",
                "cwd": str(work_dir),
                "engine": "fixture-agent",
                "model": "fixture-medium/chaos:slow_chunks:60",
                "where": "local",
                "first_message": "Stream slowly so we can steer and drop SSE.",
            })
            tid_slow = str(o3.get("thread") or "")
            if c3 != 200 or not tid_slow:
                raise RuntimeError(f"failed to create slow_chunks thread: {c3} {o3}")
            time.sleep(0.35)
            # Drop SSE client abruptly mid-stream and reconnect a fresh one
            sse1_drop = sse1.stop()
            sse2 = SSECollector(board.port, board.cookie)
            sse2.start()
            # Send a live steer message while slow thread is running
            c_steer, _o_steer, steer_ms, _ = board.post_json("/api/send", {
                "thread": tid_slow,
                "text": "Status check steered mid-turn.",
                "now": True,
            })

            # Wait for these 3 chaos threads to settle
            deadline = time.monotonic() + 35.0
            while time.monotonic() < deadline:
                _, st, _, _ = board.get_json("/api/state")
                ths = st.get("threads") or {}
                busy = any(ths.get(t, {}).get("run") == "running" or ths.get(t, {}).get("deciding") for t in (tid_exit, tid_mal, tid_slow))
                if not busy:
                    break
                time.sleep(0.2)
            sse2_stats = sse2.stop()

            _, msgs_exit, _, _ = board.get_json(f"/api/messages?thread={tid_exit}")
            _, msgs_mal, _, _ = board.get_json(f"/api/messages?thread={tid_mal}")
            _, msgs_slow, _, _ = board.get_json(f"/api/messages?thread={tid_slow}")
            m_exit = (msgs_exit.get("messages") or [{}])[-1]
            m_mal = (msgs_mal.get("messages") or [{}])[-1]
            slow_list = msgs_slow.get("messages") or []

            results["mid_turn_exit"] = {
                "pass": m_exit.get("state") == "failed" and bool(m_exit.get("brokeOff")),
                "state": m_exit.get("state"),
                "brokeOff": bool(m_exit.get("brokeOff")),
            }
            results["malformed_jsonl"] = {
                "pass": m_mal.get("state") == "answered" and "DONE:" in str(m_mal.get("answer") or ""),
                "state": m_mal.get("state"),
                "answer_bytes": len(str(m_mal.get("answer") or "").encode("utf-8")),
            }
            results["slow_chunks_steer_sse_disconnect"] = {
                "pass": c_steer == 200 and sse2_stats["initial_snapshot_kb"] > 0 and all(
                    m.get("state") in ("answered", "steered") for m in slow_list
                ),
                "steer_http_code": c_steer,
                "steer_ms": round(steer_ms, 2),
                "dropped_sse_frames": sse1_drop["frames"],
                "reconnected_sse_initial_kb": sse2_stats["initial_snapshot_kb"],
                "reconnected_sse_errors": sse2_stats["errors"],
                "message_states": [m.get("state") for m in slow_list],
            }

            # 4. Concurrent HTTP writes + reads under load
            conc_lat: list[float] = []
            conc_errs = 0
            err_lock = threading.Lock()

            def _conc_op(idx: int) -> None:
                nonlocal conc_errs
                if idx % 3 == 0:
                    code, _, ms, _ = board.post_json("/api/threads/new", {
                        "title": f"Chaos concurrent write {idx}",
                        "goal": "Concurrent write resilience",
                        "cwd": str(work_dir),
                        "engine": "fixture-agent",
                        "model": "fixture-small",
                        "where": "local",
                        "first_message": f"Concurrent write {idx}",
                    })
                elif idx % 3 == 1:
                    code, _, ms, _ = board.get_json("/api/state?lazy=1")
                else:
                    code, _, ms, _ = board.get_json("/api/threads?tab=all")
                if code != 200:
                    with err_lock:
                        conc_errs += 1
                else:
                    conc_lat.append(ms)

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(_conc_op, range(36)))

            results["concurrent_writes"] = {
                "pass": conc_errs == 0,
                "ops": 36,
                "errors": conc_errs,
                "latency_ms": summarize_samples(conc_lat),
            }

            # 5. Reconnect chaos + abrupt SIGKILL server restart mid-run
            c_rec, o_rec, _, _ = board.post_json("/api/threads/new", {
                "title": "Chaos reconnect and restart",
                "goal": "Verify disconnect retry and SIGKILL restart recovery",
                "cwd": str(work_dir),
                "engine": "fixture-agent",
                "model": "fixture-small/chaos:reconnect:1",
                "where": "local",
                "first_message": "First attempt drops; resumed attempt succeeds.",
            })
            tid_rec = str(o_rec.get("thread") or "")
            if c_rec != 200 or not tid_rec:
                raise RuntimeError(f"failed to create reconnect thread: {c_rec} {o_rec}")

            # Wait for attempt 1 disconnect to register as failed/brokeOff, then trigger continue + SIGKILL mid-flight
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                _, mr, _, _ = board.get_json(f"/api/messages?thread={tid_rec}")
                if (mr.get("messages") or [{}])[-1].get("state") == "failed":
                    break
                time.sleep(0.15)
            _, mr1, _, _ = board.get_json(f"/api/messages?thread={tid_rec}")
            attempt1_failed = (mr1.get("messages") or [{}])[-1].get("state") == "failed"

            # Start a slow thread AND resume the reconnect thread, then SIGKILL server.py mid-run
            c_rs, o_rs, _, _ = board.post_json("/api/threads/new", {
                "title": "Chaos SIGKILL restart target",
                "goal": "Survive abrupt server SIGKILL mid-run",
                "cwd": str(work_dir),
                "engine": "fixture-agent",
                "model": "fixture-medium/chaos:slow_chunks:120",
                "where": "local",
                "first_message": "Run across SIGKILL restart.",
            })
            tid_rs = str(o_rs.get("thread") or "")
            if c_rs != 200 or not tid_rs:
                raise RuntimeError(f"failed to create sigkill restart thread: {c_rs} {o_rs}")
            board.post_json("/api/send", {"thread": tid_rec, "text": "Continue after disconnect."})
            time.sleep(0.35)
            board.stop(hard=True)

            # Restart server on the same BOARD_DATA and verify WAL integrity + recovery
            t_restart = time.perf_counter()
            board.start(timeout_s=30.0)
            restart_ms = round((time.perf_counter() - t_restart) * 1000.0, 2)

            deadline = time.monotonic() + 35.0
            while time.monotonic() < deadline:
                _, st, _, _ = board.get_json("/api/state")
                ths = st.get("threads") or {}
                if not any(ths.get(t, {}).get("run") == "running" or ths.get(t, {}).get("deciding") for t in (tid_rec, tid_rs)):
                    break
                time.sleep(0.2)

            _, mr2, _, _ = board.get_json(f"/api/messages?thread={tid_rec}")
            _, mrs, _, _ = board.get_json(f"/api/messages?thread={tid_rs}")
            rec_ok = any(m.get("state") == "answered" for m in (mr2.get("messages") or []))
            rs_ok = any(m.get("state") == "answered" for m in (mrs.get("messages") or []))
        finally:
            board.stop()

        with closing(sqlite3.connect(data_dir / "board.db", timeout=30.0)) as con:
            wal_integrity = str(con.execute("PRAGMA integrity_check").fetchone()[0]).lower()

        results["reconnect_and_sigkill_restart"] = {
            "pass": attempt1_failed and rec_ok and rs_ok and wal_integrity == "ok",
            "attempt1_disconnected": attempt1_failed,
            "reconnect_recovered": rec_ok,
            "sigkill_thread_recovered": rs_ok,
            "restart_boot_ms": restart_ms,
            "sqlite_integrity_after_sigkill": wal_integrity,
        }
        results["audit"] = audit_zero_cost(data_dir)
    return results


def verified_zero_cost(report: dict[str, Any]) -> bool:
    audits = [tier["audit"] for tier in report["tiers"]]
    if report["chaos"]:
        audits.append(report["chaos"].get("audit", {}))
    return bool(audits) and all(a.get("zero_cost_verified") is True for a in audits)


def render_markdown(report: dict[str, Any]) -> str:
    env = report["environment"]
    lines = [
        "# Board + SQLite Scale & Chaos Benchmark Report (`fixture-agent`)",
        "",
        f"- **Date (UTC):** {report['generated_at']}",
        f"- **Platform:** {env['platform']} | Python {env['python']} | CPUs: {env['cpus']}",
        "- **Usage audit** " + ("PASS (fixture-only records, no reported spend)" if verified_zero_cost(report) else "FAILED or incomplete"),
        "",
        "## Scale Tiers (10 / 100 / 1,000 Threads)",
        "",
        "| Tier | Seeded / Attempted / Accepted | Boot (ms) | Live Wave (s) | Accepted creates/s | DB / WAL (KB) | `/api/state` p50 / p95 (ms, KB) | `/api/state?lazy=1` p50 / p95 (ms, KB) | `/api/threads?tab=all` p50 / p95 (ms, KB) | SSE Init / Diff p95 (KB) | Peak RSS (MB) | Paid Calls |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for t in report["tiers"]:
        st_full = t["http"]["api_state_full"]
        st_lazy = t["http"]["api_state_lazy"]
        th_all = t["http"]["api_threads_all"]
        sq = t["sqlite"]
        sse = t["sse"]
        lines.append(
            f"| **{t['tier_threads']}** | {t['seeded_threads']} / {t['attempted_creates']} / {t['accepted_creates']} | {t['server_boot_ms']} "
            f"| {t['live_wave_s']} | {t['accepted_creates_per_s']} "
            f"| {sq['db_kb']} / {sq['wal_kb']} "
            f"| {st_full['latency_ms']['p50']} / {st_full['latency_ms']['p95']} ({st_full['payload_kb']['p50']} KB) "
            f"| {st_lazy['latency_ms']['p50']} / {st_lazy['latency_ms']['p95']} ({st_lazy['payload_kb']['p50']} KB) "
            f"| {th_all['latency_ms']['p50']} / {th_all['latency_ms']['p95']} ({th_all['payload_kb']['p50']} KB) "
            f"| {sse['initial_snapshot_kb_mean']} / {sse['delta_kb_p95']} "
            f"| {t['process']['hwm_mb_max']} | {t['audit']['paid_llm_calls']} |"
        )

    lines += [
        "",
        "## SQLite WAL & HTTP Detail",
        "",
        "| Tier | `read_state()` p50/p95 (ms) | `read_recent_messages()` p50/p95 (ms) | `get_thread()` p50/p95 (ms) | Concurrent WAL Read p50/p95 (ms) | Concurrent WAL Write p50/p95 (ms) | WAL Errors | Integrity | Decisions Logged |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for t in report["tiers"]:
        sq = t["sqlite"]
        lines.append(
            f"| **{t['tier_threads']}** | {sq['read_state_ms']['p50']} / {sq['read_state_ms']['p95']} "
            f"| {sq['read_recent_messages_ms']['p50']} / {sq['read_recent_messages_ms']['p95']} "
            f"| {sq['get_thread_ms']['p50']} / {sq['get_thread_ms']['p95']} "
            f"| {sq['concurrent_wal_read_ms']['p50']} / {sq['concurrent_wal_read_ms']['p95']} "
            f"| {sq['concurrent_wal_write_ms']['p50']} / {sq['concurrent_wal_write_ms']['p95']} "
            f"| {sq['concurrent_wal_errors']} | `{sq['integrity_check']}` | {t['audit']['decisions_logged']} |"
        )

    if report.get("chaos"):
        lines += ["", "## Chaos Fault Injection Suite", "", "| Scenario | Result | Key Observations |", "| --- | --- | --- |"]
        for name, detail in report["chaos"].items():
            if name == "audit":
                continue
            status = "PASS" if detail.get("pass") else "FAIL"
            summary = ", ".join(f"{k}={v}" for k, v in detail.items() if k != "pass")
            lines.append(f"| `{name}` | **{status}** | {summary} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tiers", default="10,100,1000", help="Comma-separated thread counts to benchmark.")
    parser.add_argument("--live-runs-cap", type=int, default=100, help="Max live fixture-agent subprocess runs per tier (rest seeded into SQLite WAL).")
    parser.add_argument("--local-runs-max", type=int, default=16, help="Board local_runs_max setting.")
    parser.add_argument("--http-iterations", type=int, default=20, help="HTTP probe iterations per endpoint per tier.")
    parser.add_argument("--no-chaos", action="store_true", help="Skip chaos fault injection suite.")
    parser.add_argument("--out-json", default="", help="Optional path to write full JSON benchmark report.")
    parser.add_argument("--out-md", default="", help="Optional path to write Markdown summary report.")
    args = parser.parse_args(argv)

    tiers_list = [int(x.strip()) for x in args.tiers.split(",") if x.strip()]
    tier_reports: list[dict[str, Any]] = []
    for n in tiers_list:
        live = min(n, args.live_runs_cap)
        print(f"[benchmark] Running tier={n} threads (live_runs={live}, seeded={n - live})...", flush=True)
        res = run_scale_tier(
            n,
            live_runs=live,
            local_runs_max=args.local_runs_max,
            http_iterations=args.http_iterations,
        )
        tier_reports.append(res)
        print(
            f"[benchmark] Tier {n} done: wave={res['live_wave_s']}s, "
            f"state_p95={res['http']['api_state_full']['latency_ms']['p95']}ms, "
            f"lazy_p95={res['http']['api_state_lazy']['latency_ms']['p95']}ms, "
            f"db={res['sqlite']['db_kb']}KB, rss_peak={res['process']['hwm_mb_max']}MB, "
            f"paid_calls={res['audit']['paid_llm_calls']}",
            flush=True,
        )

    chaos_report: dict[str, Any] = {}
    if not args.no_chaos:
        print("[benchmark] Running chaos fault injection suite...", flush=True)
        chaos_report = run_chaos_suite()
        for name, detail in chaos_report.items():
            if name != "audit":
                print(f"[benchmark] Chaos {name}: {'PASS' if detail.get('pass') else 'FAIL'}", flush=True)

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpus": os.cpu_count() or 1,
        },
        "tiers": tier_reports,
        "chaos": chaos_report,
    }
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md = render_markdown(report)
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(md, encoding="utf-8")
    print("\n" + md)
    all_chaos_ok = all(v.get("pass", True) for k, v in chaos_report.items() if k != "audit")
    all_zero_cost = verified_zero_cost(report)
    return 0 if (all_chaos_ok and all_zero_cost) else 1


if __name__ == "__main__":
    raise SystemExit(main())

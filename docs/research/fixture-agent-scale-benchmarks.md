# Board + SQLite Scale & Chaos Benchmark Report (`fixture-agent`)

- **Date (UTC):** 2026-12-17T16:42:55Z
- **Platform:** Linux-6.18.65-x86_64-with-glibc2.39 | Python 3.12.16 | CPUs: 4 (15 GiB RAM cloud VM)
- **Usage evidence** All 1,644 recorded entries identified `fixture-agent`. The original audit read the wrong cost field, so the archived totals cannot independently confirm spend.
- **Load achieved** The 100-thread run accepted 97 creates and returned three errors. The 1,000-thread run used 900 seeded threads and 100 accepted creates. One thread was still working at final sampling. Rates measure accepted creates over the wave duration, including wait time.
- **Raw measurements:** [fixture-agent-scale-benchmarks.json](../evidence/fixture-agent-scale-benchmarks.json)
- **Reproduce:**
  ```sh
  python3 scripts/benchmark_scale.py --tiers 10,100,1000 --live-runs-cap 100 --local-runs-max 16 --http-iterations 20 \
    --out-json docs/evidence/fixture-agent-scale-benchmarks.json \
    --out-md docs/research/fixture-agent-scale-benchmarks.md
  ```

## Scale Tiers (10 / 100 / 1,000 Threads)

| Tier | Seeded / Attempted Creates | Boot (ms) | Live Wave (s) | Accepted creates/s | DB / WAL (KB) | `/api/state` p50 / p95 (ms, KB) | `/api/state?lazy=1` p50 / p95 (ms, KB) | `/api/threads?tab=all` p50 / p95 (ms, KB) | SSE Init / Diff p95 (KB) | Peak RSS (MB) | Server CPU (s) | Paid Calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **10** | 0 / 10 | 854.12 | 8.26 | 1.21 | 425.98 / 0.0 | 8.23 / 12.18 (69.98 KB) | 11.73 / 12.91 (90.09 KB) | 11.58 / 13.14 (69.25 KB) | 90.12 / 24.68 | 49.12 | 4.02 | 0 |
| **100** | 0 / 100 | 859.27 | 41.23 | 2.35 | 1,957.89 / 0.0 | 20.06 / 23.64 (558.19 KB) | 35.43 / 38.24 (646.45 KB) | 35.11 / 38.91 (557.47 KB) | 646.48 / 22.47 | 101.57 | 39.80 | 0 |
| **1000** | 900 / 100 | 4,071.87 | 156.99 | 0.64 | 6,758.40 / 0.0 | 560.98 / 711.23 (1,708.53 KB) | 556.36 / 991.14 (1,673.74 KB) | 578.98 / 1,028.96 (1,650.41 KB) | 1,702.33 / 19.51 | 224.39 | 228.75 | 0 |

## Additional HTTP Endpoint Latencies & Payloads

| Tier | `POST /api/threads/new` p50 / p95 (ms, errs) | `GET /api/threads?tab=done` p50 / p95 (ms, KB) | `GET /api/threads?tab=waiting` p50 / p95 (ms, KB) | `GET /api/threads?thread=<id>` p50 / p95 (ms, KB) | SSE Frames / Delta p50 / Max (KB) |
| --- | --- | --- | --- | --- | --- |
| **10** | 797.91 / 907.17 (0 errs) | 10.68 / 12.00 (0.14 KB) | 10.84 / 13.98 (0.14 KB) | 9.26 / 14.64 (4.27 KB) | 150 / 3.59 / 73.11 KB |
| **100** | 911.74 / 2,205.09 (3 errs) | 23.54 / 26.36 (0.14 KB) | 23.63 / 34.45 (0.14 KB) | 11.29 / 17.25 (4.24 KB) | 1,650 / 3.67 / 488.90 KB |
| **1000** | 8,178.53 / 12,720.34 (0 errs) | 537.14 / 1,030.45 (297.25 KB) | 488.06 / 598.06 (0.15 KB) | 394.64 / 537.64 (4.27 KB) | 2,631 / 2.01 / 87.41 KB |

## SQLite WAL & Decision-Engine Detail

| Tier | `read_state()` p50/p95 (ms) | `read_recent_messages()` p50/p95 (ms) | `get_thread()` p50/p95 (ms) | Concurrent WAL Read p50/p95 (ms) | Concurrent WAL Write p50/p95 (ms) | WAL Errors | Integrity | Decisions Logged |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **10** | 2.09 / 2.30 | 1.92 / 2.03 | 0.76 / 0.88 | 26.16 / 41.56 | 16.18 / 48.73 | 0 | `ok` | 23 (10 complete, 2 continue) |
| **100** | 12.54 / 13.80 | 9.56 / 12.70 | 0.78 / 1.10 | 68.58 / 106.65 | 18.76 / 88.79 | 0 | `ok` | 295 (97 complete, 19 continue, 77 slot-wait) |
| **1000** | 76.14 / 83.85 | 19.03 / 30.70 | 0.89 / 1.33 | 555.65 / 597.95 | 12.96 / 92.24 | 0 | `ok` | 611 (258 complete, 20 continue, 180 undecided, 43 slot-wait) |

## Chaos Fault Injection Suite

| Scenario | Result | Key Observations |
| --- | --- | --- |
| `mid_turn_exit` | **PASS** | Subprocess exited mid-stream without `result`; Board marked `state=failed`, `brokeOff=True`, cleaned `store.procs`. |
| `malformed_jsonl` | **PASS** | Truncated JSON and non-JSON garbage injected mid-stream through `steer_runner.py` and `runs.py`; recovered cleanly (`state=answered`, `answer_bytes=2592`). |
| `slow_chunks_steer_sse_disconnect` | **PASS** | Mid-turn live steer succeeded (`HTTP 200`, `70.81 ms`); SSE client dropped after `7` frames and reconnected cleanly (`10.42 KB` snapshot, `0` errors); both messages `answered`. |
| `concurrent_writes` | **PASS** | 36 parallel `POST /api/threads/new` + `GET /api/state?lazy=1` + `GET /api/threads?tab=all` ops across 12 workers: `0` HTTP errors, p50 `266.20 ms`, p95 `1,354.41 ms`. |
| `reconnect_and_sigkill_restart` | **PASS** | Attempt 1 disconnected (`state=failed`); server killed with `SIGKILL` mid-run and restarted in `889.93 ms`; SQLite `PRAGMA integrity_check=ok`; both reconnect and interrupted threads recovered (`state=answered`). |

## Observed Bottlenecks & Engineering Findings

1. **`store.lock` + full `page_state()` / SSE diffing dominates latency at 1,000 threads:**
   - SQLite single-thread lookup (`get_thread()`) stays flat at **0.76–0.89 ms p50** across 10 → 100 → 1,000 threads, yet `GET /api/threads?thread=<id>` jumped from **9.26 ms** (10 threads) and **11.29 ms** (100 threads) to **394.64 ms p50 / 537.64 ms p95** at 1,000 threads for a **4.27 KB** payload.
   - Likewise, `POST /api/threads/new` rose from **798 ms p50** (10 threads) to **8,179 ms p50 / 12,720 ms p95** (1,000 threads), and Tier 100 saw `3/100` transient create rejections under 8-way concurrent burst creation.
   - Root cause: `store.save_and_push()` recomputes `payload.page_state(store.state)` and diffs the full 1,000-thread / ~4,200-message projection under `store.lock` on every live state transition, serializing concurrent HTTP reads and writes behind the lock.

2. **`/api/state?lazy=1` is slower than full `/api/state` under `use_db=True`:**
   - Across all three tiers, `/api/state?lazy=1` had higher latency than `/api/state` (e.g., 1,000 threads: **991.14 ms p95** vs **711.23 ms p95**; 100 threads: **38.24 ms p95** vs **23.64 ms p95**) because `payload._recent_from_db()` queries SQLite under `store.lock` instead of reading the already-resident in-memory state.
   - When many threads remain in `need` (459/1,000 in the 1,000-thread tier), `/api/state?lazy=1` only saves ~35 KB (`1,673.7 KB` vs `1,708.5 KB`) because only `done` threads are omitted and `waiting` stubbed.

3. **SSE incremental diffs stay bounded (~2–25 KB), while initial SSE snapshot grows linearly to 1.70 MB:**
   - Incremental SSE delta p50/p95 stayed compact at `3.59/24.68 KB` (10), `3.67/22.47 KB` (100), and `2.01/19.51 KB` (1,000) across 2,631 frames with `0` client errors.
   - Initial connect snapshot scales linearly with active threads (`90.1 KB` → `646.5 KB` → `1,702.3 KB`).

4. **SQLite WAL durability is rock-solid (`0` errors, `integrity_check=ok` after `SIGKILL`), while concurrent WAL readers stall on per-call connection setup + `read_recent_messages`:**
   - Standalone `read_state()` scales cleanly (`2.09 ms` → `12.54 ms` → `76.14 ms` for a `6.76 MB` DB) and `read_recent_messages()` takes `19.03 ms` p50 at 1,000 threads.
   - Under 6 concurrent WAL readers + 4 concurrent WAL writers at 1,000 threads, `concurrent_wal_read_ms` jumped to **555.65 ms p50 / 597.95 ms p95** (while writes stayed `12.96 ms p50 / 92.24 ms p95`, with `0` lock errors). Per-call SQLite connection opens and `read_recent_messages` scan overhead are the primary contributors.

5. **Decision-queue throughput at 1,000 threads is CPU-bound in Board, not the decider:**
   - Even with deterministic stub decisions taking **3–8 ms** (`engine_secs: 0.004`), processing the 180 startup `redecide_waiting` threads + 100 live runs burned **228.75 CPU-seconds** (saturating 1 core at ~99% CPU, ~0.5–0.8 s wall time per decision) due to `decisions.engine_prompt()` scanning open threads/messages + `store.save_and_push()` diffing under `store.lock`.

6. **Memory (RSS) scales predictably without leaks:**
   - Peak RSS (`VmHWM`) stayed well-bounded: **49.12 MB** (10 threads) → **101.57 MB** (100 threads) → **224.39 MB** (1,000 threads / ~4,200 messages / 6.76 MB DB).

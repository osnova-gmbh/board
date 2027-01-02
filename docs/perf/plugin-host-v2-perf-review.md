# Plugin host v2: performance and concurrency review

Measured with `tests/perf/test_plugin_host_perf.py` (real subprocess imports, a live `web.H` HTTP server, the real
SQLite store in WAL mode; no mocks). Run it with `uv run pytest tests/perf -s`; set `BOARD_PERF_REPORT=<file>` to
write the numbers as JSON. Numbers below are from one Linux cloud container (shared CPU, Python 3.11+), so read them
as orders of magnitude. The test budgets are generous on purpose: they catch a return to blocking or deadlocking
behaviour, not small drifts.

## Findings

| # | Area | Result | Action |
|---|------|--------|--------|
| 1 | Cold start | `import board.plugins` takes about 0.1 s, loads no plugin module, registers nothing and starts no thread. Built-ins register on first use in about 15 ms; a repeat call is a flag check (about 0.4 µs). | none needed |
| 2 | Blocking hot path | `PluginRegistry` ran plugin `start()` / `stop()` and the settings-file write while holding the registry-wide lock. One plugin with a slow `start()` stalled `GET /api/plugins`, other plugins' toggles and ticks. With a 0.6 s `start()`, reads of an unrelated plugin waited 0.51 s. | fixed |
| 3 | Overlapping ticks | Two threads calling `tick_due` could run the same plugin's `tick()` at once. | fixed |
| 4 | Toggle consistency | Persisting a toggle and starting/stopping the plugin were not one step per plugin. | fixed (per-plugin transition lock) |
| 5 | GIL contention | Measured with a controlled workload (`GilContentionTests`): the same route lookup with 0, 2 and 4 pure-Python spinner threads beside the server has p50 3 ms, 1.0 s and 2.2 s. A CPU-bound thread costs a request about 0.5 s because the request thread needs several GIL handoffs and each waits up to the 5 ms switch interval behind every spinner. Host code holds no lock here; the cost is the interpreter's. | documented; plugins must not run CPU-bound Python on request or watch threads |
| 6 | Event dispatch cost | `events.record_event` is about 14 ms at p50 when run alone. The time is in `store.save_and_push`, which is store cost, not plugin host cost. | documented, out of scope |
| 7 | WAL | After the stress run `PRAGMA journal_mode` is `wal` and `PRAGMA integrity_check` is `ok`. | none needed |

## The fix (`board/plugins/host.py`)

- Each plugin record has its own re-entrant `transition` lock. `start`, `stop`, `set_enabled` (settings write included)
  take that lock, never the registry lock, while plugin code or file I/O runs.
- The registry lock now guards only dictionary and field updates, which are short and never call plugin code or do I/O.
- `register(replace=True)`, `unregister`, `stop_all`, `start_enabled` and `tick_due` pick records under the registry
  lock, then start or stop them outside it.
- A `ticking` flag makes a second concurrent `tick_due` skip a plugin whose tick is already running.
- Plugin code that calls back into the registry from `start()` or `stop()` still works (the locks are re-entrant).
- After a caller waits for a plugin's transition lock, `_start_record` checks again that the record is still the registered one (and, for `start_enabled` and `tick_due`, still enabled). A plugin unregistered, replaced or disabled in the meantime is not started, so nothing runs without an owner to stop it. Covered by `LifecycleRaceTests`.

## Measured numbers

GIL probe (12 requests per row, `GilContentionTests`):

| Spinner threads | p50 | p95 | p99 |
|-----------------|-----|-----|-----|
| 0 | 3.1 ms | 3.3 ms | 3.5 ms |
| 2 | 1023 ms | 1155 ms | 1229 ms |
| 4 | 2188 ms | 2763 ms | 2883 ms |

Idle latencies (single client, `LatencyTests`):

| Operation | p50 | p95 | p99 |
|-----------|-----|-----|-----|
| `GET /api/plugins?id=<id>` over HTTP (route, auth, JSON) | 4.5 ms | 5.1 ms | 5.9 ms |
| `REGISTRY.get` (lookup) | < 0.001 ms | 0.001 ms | 0.001 ms |
| `events.known_kind` (event kind validation) | 0.001 ms | 0.001 ms | 0.005 ms |
| `events.record_event` (dispatch into the state) | 14.0 ms | 16.6 ms | 17.7 ms |

Reads while another plugin's `start()` sleeps 0.6 s: p50 3.8 ms, p99 4.3 ms, max 5.5 ms (before the fix: 510 ms).
Toggling a second plugin during that start: 7 ms.

Stress run (6 s, 10 threads: 3 readers, 3 action callers, 2 event emitters, a ticker, a flusher). The CPU-time over wall-time ratio was about 1.3; that ratio alone cannot separate GIL waits from released-GIL work (SQLite, file I/O), which is why finding 5 uses the controlled probe:

| Operation | n | p50 | p95 | p99 |
|-----------|---|-----|-----|-----|
| `GET /api/plugins` | 100 | 137 ms | 400 ms | 473 ms |
| `POST /api/plugins/action` | 107 | 136 ms | 419 ms | 457 ms |
| `events.record_event` | 1095 | 8.1 ms | 33 ms | 47 ms |
| `store.flush` | 84 | 14 ms | 44 ms | 61 ms |

## Follow-ups not done here

- `record_event` spends its time in the full-state `save_and_push`; passing the touched thread id (`tids`) where the
  event has one would cut it, but that is a store change with its own risk.
- `plugin.tick()` of several plugins still runs one after another on the watch thread. A very slow tick delays the
  plugins after it; per-plugin worker threads would fix that if it shows up in practice.

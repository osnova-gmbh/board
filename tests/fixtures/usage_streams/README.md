# Captured usage streams (T670 evidence, replayed by T671 tests)

These JSONL files hold sanitized protocol lines that T670 recorded from real runs on Windows
(codex-cli 0.177.4 and agy 1.5.31). The values are the captured ones; `SID` replaces the session id.
Source: `tests/fixtures/verification_scope/T670-report.md`. Each file is replayed by
`tests/test_usage_codex_antigravity.py` through the real runner, then a live Board server.

| File | Capture (T670 artifact, UTC) | Used by |
|---|---|---|
| `codex_app_server_turn.jsonl` | codex-cli 0.177.4 app-server, `codex-app-server.jsonl:137` (2026-12-15 22:49:52Z) and `:173` (22:49:55Z): total 31,963 / 22,495 cached / 75 out, then 48,097 / 38,485 / 110 | `codex_runner.py` |
| `agy_acp_cache_read.jsonl` | agy 1.5.31 ACP, `agy-hook.jsonl:21-22` (2026-12-15 22:49:32Z): 20,042 in / 625 out / 15,063 cache read / 0 cache write / 468 thought / 35,730 total; `used` 17,978 of `size` 1,048,576. The notification and the result carry the same report. | `antigravity_cloud_runner.py` |
| `agy_acp_no_cache.jsonl` | agy 1.5.31 ACP, `agy-acp.jsonl:117-118` (2026-12-15 22:49:22Z): 19,969 in / 22 out / 0 cache / 14 thought / 19,991 total; `used` 19,991 | `antigravity_cloud_runner.py` |

`fake_codex.py` and `fake_agy.py` are the stand-in CLIs that replay these files.

## `dec_2026_incident/`: runs of 16, 19 and 20 December 2026

Real run records and logs of the running Board, cut down to counters and structure. They are replayed by
`tests/test_usage_real_streams.py` through the real `TokenCount`, `usage.record_end`, `usage.load` and `tokenstats.window`
into a throwaway ledger on disk.

- `runs.jsonl`: one line per run: anonymous run, thread and session ids, engine, where it ran, model, effort, the start
  and end time (Unix seconds, as recorded; days are UTC), the outcome, and `booked_live`: the figures the running Board
  wrote for that run on the day.
- `logs/<run>.jsonl`: the log's lines that carry usage or say how the stream went (`board.run`, `board.session`,
  `board.cloud`, `thread.started`, `turn.completed`, `result`, `board.usage`, `item.completed` with its type only,
  `board.finished`). Every string except type, engine, model, provider, effort and the anonymous ids is dropped: no prompt,
  answer, path, address, name or id of a real session.

| Case (runs) | What it is | Source day (UTC) |
|---|---|---|
| `agylocal` (4) | Antigravity local session: each `turn.completed` prints the whole session's running total; the runs end before and after midnight | 16 Dec 21:55, 23:54 / 17 Dec 00:30, 00:36 |
| `agycloud` (2) | Antigravity Cloud, `result.usage` per run, one session over two days | 16 Dec 19:17 / 17 Dec 08:05 |
| `codexlocal` (3) | Codex exec session: running totals of 460M+ tokens on every `turn.completed` | 16 Dec 23:08, 23:35, 23:49 |
| `codexcloud` (2) | native Codex Cloud: finished streams whose only usage record is all zeros | 16 Dec |
| `claudelocal16` (2) | Claude local runs of the 16th: errored after 5 s, empty `modelUsage`, no figures | 16 Dec 19:55, 20:00 |
| `claudelocal19` (3) | Claude local: `result.usage` per run | 19 Dec 18:52 to 19:18 |
| `claudecloud` (3) | Claude Cloud: `board_usage.turn`, helper lines apart; the last run ends 00:00:39 on 20 Dec | 19 Dec 23:50, 23:57 / 20 Dec 00:00 |

The first run of `agylocal` and `codexlocal` is the first of the excerpt: with nothing before it, it books its whole
session snapshot (the real Board had earlier runs of those sessions, so `booked_live` is smaller for these two).
The expected figures in the test are worked out from each stream's own counters, not from the code under test, and the
sum of a session's runs must equal the last running total the session printed.

Codex Cloud: across every retained Codex Cloud log (3,104 runs, 15 to 22 December, 2,626 of them finished streams with
an answer, `turn.completed` and `board.finished`) the only usage record is the all-zero one in `turn.completed`; no
`token_count` event and no non-zero count was ever sent. Board therefore books no figures for a Codex Cloud run (not
zero, not a guess); its cloud tokens can't be measured from this stream. The running Board's ledger also holds zero-valued rows for
such runs, which the current parser does not write. A missing log or a failed login also gives no figures, which is why the test first
checks that the stream is a finished one before taking its zero as what Codex reported.
`tests/test_codex_cloud.py` still drives the real `codex_cloud_runner.py` with a stand-in native child whose
`turn.completed` carries a non-zero `usage` in the `codex exec --json` shape: that stream is synthetic, not a capture.
The `token_count` guard in `tests/test_token_counts.py` is likewise a synthetic edge case.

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

Not captured: native Codex Cloud payloads. T670 states they were unobserved and must not be inferred from the local
app-server lines. `tests/test_codex_cloud.py` therefore drives the real `codex_cloud_runner.py` with a stand-in native
child that emits `turn.completed` with `usage` in the documented `codex exec --json` shape. It is a synthetic stream,
not a capture.
`fake_codex.py` and `fake_agy.py` are the stand-in CLIs that replay these files.

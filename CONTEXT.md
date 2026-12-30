# Context

## Stats measures: baseline before the autonomy changes

The stats page now shows six measures for the current period and the one before it (today and yesterday on the
24-hour view): the split of decisions per decider against its target, cost per clean merged PR, threads per day,
owner decisions per thread, refusals per start and card wait minutes.

Targets for the split (share of all decisions): decision engine 80%, orchestrator 10-15%, supervisors 4.5%, owner 0.5%.

Counted as:

- Decision engine: entries in `data/decisions.jsonl` with `source: engine` (step checks included).
- Orchestrator: orchestrator runs in the run ledger.
- Supervisors: messages with principal `supervisor:*`, plus holds, stops and other log entries in a supervisor's
  name (a relayed call is the same act as the message or hold it made and is not counted twice).
- Owner: decisions that reach the owner (the page's "decisions per day" count).
- Refusals per start: log entries named `*-refused`, a denied step check and a start the queue gave up, divided by
  run starts.
- Card wait: minutes from a card being raised to the owner's answer (`decidedAt`, written from now on) or to the run
  giving up on it. Cards answered before this change have no answer time and show as "not timed".

### Baseline

Taken from a read-only copy of the main board's database of 22 Dec 2026 (last message 15:10 UTC). That copy holds
messages and permission cards only; the decision log and the run ledger are separate files and were not in it, so
the engine, orchestrator-run, refusal and cost figures could not be replayed. The numbers below are message counts by
sender, the closest the copy supports.

| Window (24 h up to 15:10 UTC) | 22 Dec (today) | 21 Dec (yesterday) |
| --- | --- | --- |
| Messages from the decision engine | 1436 | 68 |
| Messages from the orchestrator | 140 | 11 |
| Messages from supervisors | 802 | 42 |
| Work threads with activity | 278 | 24 |
| Cards that reached the owner / timed | 28 / 22 | 5 / 5 |
| Median wait of a timed card | 25 min | 25 min |

All timed cards ended by the run giving up after 25 minutes with no answer; no card answered by the owner had an
answer time yet. Supervisor messages were about 800 against an owner target of 0.5% of decisions: at this volume the
supervisor share is far above its 4.5% target.

### Why "cost per clean merged PR" showed "not measured"

Two causes, both in `board/measurements.py`:

1. A merge only counted as clean when it carried `hotfixThrough` (how far it had been watched for a hotfix). Merges
   the board records itself never carried it and nothing wrote it later, so no merge was ever clean and the figure
   stayed blank. A merge without the key is now treated as watched since it merged; imported merges keep stating
   their own horizon.
2. Any run without a price (subscription engines) counted as "missing", which blanked the whole figure. It now shows
   the known spend per clean merge as a lower bound (status "partial") and still reports how much was missing.

On the 24-hour view, merges younger than a day are not mature yet; the page then shows the day before's figure or the
known spend per merge so far, and says which it is.

## Host memory, reset calendar and supervisor reserve (26-29 Dec 2026)

- **Memory.** A 16 GB server without swap ran out of memory twice in an hour: `local_runs_max` counts runs, not the
  pytest workers each run starts. `board/hostmem.py` (standard library only, so `scripts/pre_pr_check.py` can load it)
  reads total and free RAM; `config.test_workers()` uses one worker per 4 GB (1 to 6) unless `test_workers` or
  `BOARD_TEST_WORKERS` is set, and `runs.py` starts no further local run while free memory is under
  `local_free_mb_min` (2048 MB by default; the first run always may).
- **Resets.** `board/reset_schedule.py` turns the `continuity.reset_schedule` calendar (weekly wall-time windows, or
  rolling windows of 2 hours or more) into the next expected reset per account; a reset the provider reported for a
  window of the same length wins over the calendar. `board/comeback.py` probes an engine marked out every 30-60
  minutes (`probe_minutes`, default 45) and every 5 minutes (`reset_probe_minutes`, 2-30) from 15 minutes before to 90
  minutes after a reset; an engine that answers is cleared and its parked threads wake.
- **Reserve.** `board/quota.py` keeps new work and reviews off the supervisor engine once it passes
  `supervisor_reserve_pct`, so the orchestrator and decision engine keep running around the clock; with
  `pool_cycling` it parks board-started work while every build engine is Red or out. Off by default; only with
  continuity enabled does anything move.

## Grounded usage, prices and cycle times

- A price carries its source: list price, an engine-default or historical fallback, a billed estimate (pi only) or
  an API-equivalent estimate (subscriptions). A model with no known price is unpriced (`None`), never $0, and a total
  that leaves fallbacks out is reported as known spend (`board/engines/pricing.py`).
- `board/engines/` has four modules with no board imports: `text.py`, `limits.py`, `pricing.py` and `usage.py`
  (they import only each other and `caps`, `events`). The board's ledger, backfill and waiting stay in
  `board/usage.py`, `board/limits.py` and `board/continuity.py`, which re-export the names.
- `board/cycle.py` keeps episode clocks (thread end-to-end, by reason: paused, human, upstream, review, CI, running,
  idle); `measurements.cycle_times` serves `GET /api/stats/cycle-times`. `scripts/cycle_time_report.py` prints the same
  report from a snapshot (`board.db`, `usage.jsonl`, `decisions.jsonl`); `--by-engine` regroups it by engine x service
  tier x complexity.

## Disk and deployment

- `board/storage.py`: a percent threshold counts only when free space is also under its GB cap (defaults 50 GB warn,
  25 GB critical), so a multi-terabyte drive is not "low" at 15 %. Aged antigravity cli history is deleted only with
  `storage.agy_cli_cleanup: true` (older than 14 days by default). `board/housekeeping.py` is the one registry of
  housekeeping jobs; the memory and folder jobs stay off until `board-settings.json` switches them on.
- `deploy/vps/` names no provider: `create_board_server.py`, `render_cloud_init.py` and `server_lifecycle.py` load one
  adapter file by path, and that file is the only place a provider is named.

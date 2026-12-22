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

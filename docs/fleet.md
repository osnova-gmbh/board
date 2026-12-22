# Fleet

The board's own servers, kept in a registry and run by hand with `scripts/fleet.py`. Scaling by rules (see [Scaling](#scaling)) is built but off by default.

## The registry

The board's database adapter (`SqliteBoardStore` in `board/db.py`) adds a `fleet_machines` table to
`BOARD_DATA/board.db` whenever the board or the fleet tool opens a database that lacks it (like the `runs` table; no
schema version changes), and `board/fleet.py` reads and writes it through that adapter. One row per machine:
its name, state (`created`, `provisioned`, `healthy`, `unhealthy`, `deleted`), the address SSH reaches it on, its
tailnet name, the pinned board commit, its labels and the last health answer.

Labels are filtered when they are stored and again when they are shown. Only `role`, `pool`, `tier` and `purpose`
are kept, with short lower-case values; a value that looks like a site or region code, repeats a word of the create
call (its options and output), or contains a word from `BOARD_FLEET_HIDDEN_WORDS` (comma-separated) is dropped. What
`status` shows (`fleet.view`) never includes the address.

## Commands

```sh
uv run python -I scripts/fleet.py create board-2 --ssh-key ~/.ssh/id_board.pub --admin-ip 203.0.113.7 \
    --tailnet-host board-2.<tailnet>.ts.net --label role=worker -- --type <size>
uv run python -I scripts/fleet.py provision board-2 --commit <full 40-character commit>
uv run python -I scripts/fleet.py health [board-2]
uv run python -I scripts/fleet.py status [--json] [--all]
uv run python -I scripts/fleet.py delete board-2
```

- **create** runs the deployment folder's create script (`deploy/vps/create_board_server.py`, one constant in
  `board/fleet.py`) with the name, key and admin address, plus anything after `--`, and records the address it
  prints. It works once that path exists (it does since the deployment folder became `deploy/vps`); without it,
  `create` stops with "no create script at deploy/vps/...". Then run [Set it up](vps.md#set-it-up) and
  `deploy/linux/enable-tailnet.sh` as `docs/vps.md` describes. `create` always passes `--admin-ip`, and `provision`
  and `delete` reach the machine over SSH at the address `create` recorded, so the create script's tailnet-only mode
  (`--no-public-ssh`) is not supported by the fleet tool yet.
- **provision** pins the board's checkout on the machine to one full commit (`git checkout --detach`), runs
  `uv sync --no-dev` as the `board` user and restarts the service over SSH as root. A board that updates itself
  moves off its pin; `status` then says "not on its pin".
- **health** reads `https://<tailnet name>/api/health` and marks the machine healthy when it answers `ok` and runs the
  pinned commit.
- **delete** asks the machine over SSH which threads have a live run (`scripts/running_threads.py`) and which git
  folders in the board user's home hold uncommitted changes or commits on no remote. It refuses while there is any,
  and when it can't ask. Otherwise it only marks the machine's registry entry as deleted: the deployment folder has
  no delete script yet, so the server itself keeps running until you remove it by hand with the hosting provider's
  console or CLI.

## Scaling

`board/fleet_autoscale.py` decides, every `interval_minutes` (5), whether the fleet grows, shrinks or stays. It is
**off unless `"fleet": {"autoscale": true}`** is in `board-settings.json`. `uv run python -I scripts/fleet.py autoscale
--dry-run` evaluates the same rules once and only logs what it would do; it creates and deletes nothing, works with
autoscale off, and does not start the cool-down. Without `--dry-run`, the command refuses while autoscale is off;
`--loop` repeats every `interval_minutes`. The board starts the loop at its own start (`fleet_autoscale.start_if_enabled`,
called from `app.py`) only when `fleet.autoscale` is true; with the setting off or missing no thread starts and no
table is made. A change of the setting takes a restart.

Every change, every would-be change and every scale-up that a limit stopped is one line in the `fleet_decisions` table
of `board.db` (time, action `up`, `down`, `blocked-up` or `blocked-down`, machine, reason, dry-run or not) and in the
log. The controller's timers (how long launches have waited, how long each machine has been idle) are in
`fleet_autoscale_state`. Both tables are created on first use.

Signals: Main's launches waiting for a slot and queued launches the cloud refused (read-only from `board.db`), Main's
quota digest (`throttle_state` red, or pressure at `quota_red_pct`), and for each live machine its open runs, queued
launches, run cap and 5-minute load per core, which `GET /api/health` reports as `open_runs`, `queued`, `runs_max` and
`load_per_core` (read over the tailnet; it never waits for the store lock, and `queued` is left out while the lock is held). An unknown value is never read as idle or
saturated.

| Rule | Setting (under `fleet`) | Default |
|---|---|---|
| minimum / maximum machines | `min`, `max` | 0, 3 |
| scale up | `queue_minutes` of waiting or refused launches, every healthy machine at its run cap or over `load_per_core`, quota not red | 10 min, 0.8 per core |
| scale down | `idle_minutes` with no run and no queued launch, then drain and delete | 30 min |
| cool-down between changes | `cooldown_minutes` | 15 |
| budget | `budget_eur_month`, with `eur_per_hour` per machine; a new machine only while this month's spend so far plus every live machine (and the new one) until month end stays under it | 40, 0.012 |
| names | `name_prefix` | `auto-` |
| create | `ssh_key`, `admin_ip`, `create_args` (the same as `create` takes) | none: no machine is made without them |
| switches | `autoscale`, `dry_run` | false, false |

Details: below `min` it grows without waiting; it never goes above `max` (hand-made machines count) or while a machine
is still coming up; the quota being red blocks a scale-up. Only machines it made itself (label `pool=auto`) are ever
scaled down, never below `min`, longest idle first, one change per look. Scale-down calls `drain_and_delete(reg, name)`
of `board.fleet_lifecycle` when that module has it (it is not on `staging` yet, so today the fallback runs), and
otherwise `fleet.delete`, which refuses while a thread runs on
the machine or work there is unpushed. A refusal is a `blocked-down` line, written once while it stays the same.

## Tests

`uv run pytest -q tests/test_fleet.py` runs every command against stand-ins: a create script in a throwaway
`deploy/vps`, an `ssh` (`BOARD_FLEET_SSH`) that runs the remote script in a local fake machine home, and a local HTTP
server for `/api/health`. No provider API is called and no server is created or deleted.

`uv run pytest -q tests/test_fleet_autoscale.py` covers the scaling rules with stand-in signals, a real registry and
ledger in a throwaway `board.db`, and `create` and `retire` stand-ins that only record: scale up under a queue, none
above the maximum or the budget or with a red quota, scale down after the idle time, and in a dry run nothing but log
lines.

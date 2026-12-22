# Fleet

The board's own servers, kept in a registry and run by hand with `scripts/fleet.py`. Nothing scales by itself yet.

## The registry

`board/fleet.py` adds a `fleet_machines` table to `BOARD_DATA/board.db` the first time the tool opens it (an
idempotent `CREATE TABLE IF NOT EXISTS`, like the `runs` table; no schema version changes). One row per machine:
its name, state (`created`, `provisioned`, `healthy`, `unhealthy`, `deleted`), the address SSH reaches it on, its
tailnet name, the pinned board commit, its labels and the last health answer.

Labels are filtered when they are stored and again when they are shown. Only `role`, `pool`, `tier` and `purpose`
are kept, with short lower-case values; a value that looks like a site or region code, repeats a word of the create
call (its options and output), or contains a word from `BOARD_FLEET_HIDDEN_WORDS` (comma-separated) is dropped. What
`status` shows (`fleet.view`) never includes the address.

A machine is shut down by draining it, taking a snapshot and deleting the server; see
[Drain, snapshot, delete, recreate](#drain-snapshot-delete-recreate).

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
  prints. Then run [Set it up](vps.md#set-it-up) and `deploy/linux/enable-tailnet.sh` as `docs/vps.md` describes.
- **provision** pins the board's checkout on the machine to one full commit (`git checkout --detach`), runs
  `uv sync --no-dev` as the `board` user and restarts the service over SSH as root. A board that updates itself
  moves off its pin; `status` then says "not on its pin".
- **health** reads `https://<tailnet name>/api/health` and marks the machine healthy when it answers `ok` and runs the
  pinned commit.
- **delete** asks the machine over SSH which threads have a live run (`scripts/running_threads.py`) and which git
  folders in the board user's home hold uncommitted changes or commits on no remote. It refuses while there is any,
  and when it can't ask. Otherwise it retires the machine in the registry; remove the server itself with the
  deployment folder's tools.

## Drain, snapshot, delete, recreate

A stopped VPS still bills at this provider, so "shut down" means a snapshot and then deleting the server. The steps are in
`board/fleet_lifecycle.py` and enforce their own order:

```sh
uv run python -I scripts/fleet.py drain board-2 [--wait 3600]
uv run python -I scripts/fleet.py snapshot board-2
uv run python -I scripts/fleet.py delete board-2 --server
uv run python -I scripts/fleet.py recreate board-2 --ssh-key ~/.ssh/id_board.pub --admin-ip 203.0.113.7
uv run python -I scripts/fleet.py undrain board-2
```

- **drain** writes a `drain` marker (`~/board-data/drain` of the board user) over SSH, then looks every `--interval`
  seconds (default 15), for at most `--wait` seconds, for threads with a live run (`scripts/running_threads.py`). It
  exits 0 once none runs and 1 while some still do (run it again). The marker is the contract with the machine's board:
  a board that finds it takes no new threads. **The board's own intake does not read the marker yet**; until it does,
  snapshot and delete look for running threads themselves and refuse.
- **snapshot** needs a settled drain and no running thread, then asks `deploy/vps/server_lifecycle.py snapshot` (the
  provider adapter in `deploy/vps/`, chosen by `BOARD_VPS_PROVIDER`) for an image, and records its id and the pinned
  commit in the `fleet_snapshots` table.
- **delete --server** needs a settled drain, a snapshot taken after that drain (`--without-snapshot` waives this, and
  the disk is gone for good), no running thread and no unpushed work in any git folder of the board user's home. Only
  then does it run `server_lifecycle.py delete` and retire the registry row. Without `--server`, `delete` is what it
  was: it retires the registry row only, and the server keeps billing.
- **recreate** works on a retired machine that has a snapshot: it runs the create script with `--image <latest snapshot>`
  and registers the new server under the same name, tailnet name and labels, pinned to the commit the snapshot held.
  The snapshot was taken while drained, so the new machine is drained too, and it carries the old machine's tailnet
  identity: rejoin the tailnet as `deploy/linux/enable-tailnet.sh` describes, run `undrain`, then `health`.

Drain state and snapshots live in two tables of their own in `board.db` (`fleet_drains`, `fleet_snapshots`), created on
first use; the registry table is unchanged. Every step, refusals and failures included, appends one line to
`fleet-decisions.jsonl` in the data folder: `at`, `decision` (`fleet-drain`, `fleet-undrain`, `fleet-snapshot`,
`fleet-delete`, `fleet-recreate`), `machine`, `outcome` (`done`, `waiting`, `refused`, `failed`) and `why`. No address
or key is written there.

## Tests

`uv run pytest -q tests/test_fleet.py tests/test_fleet_lifecycle.py` runs every command against stand-ins: a create
script in a throwaway `deploy/vps`, an `ssh` (`BOARD_FLEET_SSH`) that runs the remote script in a local fake machine home, and a local HTTP
server for `/api/health`. The lifecycle tests add a stand-in for `server_lifecycle.py`, and run the real `server_lifecycle.py` and
`create_board_server.py` against a stand-in adapter file. No provider API is called and no server is created,
snapshotted or deleted.

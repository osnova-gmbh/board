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

## Tests

`uv run pytest -q tests/test_fleet.py` runs every command against stand-ins: a create script in a throwaway
`deploy/vps`, an `ssh` (`BOARD_FLEET_SSH`) that runs the remote script in a local fake machine home, and a local HTTP
server for `/api/health`. No provider API is called and no server is created or deleted.

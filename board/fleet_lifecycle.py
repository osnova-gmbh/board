"""Drain, snapshot, delete and re-create a fleet machine (docs/fleet.md), on top of the registry in board/fleet.py.

A stopped VPS still bills, so "shut down" means: drain it, take a snapshot, delete the server. Re-creating it starts a
new server from the latest snapshot. The order is enforced here, not left to whoever runs the tool:

  drain      the machine's board gets a `drain` marker in its data folder and the tool waits until no thread runs there;
  snapshot   only for a drained machine with no thread running (the image is what brings the machine back);
  delete     only for a drained machine with a snapshot taken after the drain, no running thread and no unpushed work in
             any git folder of the board user's home (fleet.busy asks the machine); then the server is deleted at the
             provider and the registry row is retired;
  recreate   a retired machine again, from its latest snapshot.

`drain_and_delete` is the one call the scaling rules make (drain, then delete without a snapshot).

The provider is reached only through the deployment folder's scripts, run with this Python as board/fleet.py runs the
create script: LIFECYCLE_SCRIPT (snapshot, delete) and CREATE_SCRIPT with `--image` (recreate). SSH is board/fleet.py's
`ssh`. Every step, refusals and failures included, appends one line to `fleet-decisions.jsonl` next to board.db: when,
which step, which machine, the outcome and why. No address, key or token is ever written there.

The registry table is not changed: the drain and the snapshots live in two tables of their own, created here."""
from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from board import fleet
from board.fleet import FleetError

ROOT = fleet.ROOT
LIFECYCLE_SCRIPT = "deploy/vps/server_lifecycle.py"
DECISIONS_FILE = "fleet-decisions.jsonl"
DRAIN_MARKER = "board-data/drain"      # in the board user's home: the file that says "take no new threads"

MIGRATION = (
    """CREATE TABLE IF NOT EXISTS fleet_drains (
        name TEXT PRIMARY KEY,
        started_at TEXT NOT NULL,
        settled_at TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS fleet_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        image TEXT NOT NULL,
        pinned_commit TEXT NOT NULL DEFAULT '',
        taken_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS fleet_snapshots_name ON fleet_snapshots(name, id)",
)
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class Lifecycle:
    """The fleet registry plus the two lifecycle tables, in the same board.db. Short connections, as in Registry."""

    def __init__(self, reg: fleet.Registry):
        self.reg = reg
        with closing(self._connect()) as con, con:
            for statement in MIGRATION:      # all IF NOT EXISTS: safe to repeat
                con.execute(statement)

    @property
    def data_dir(self) -> Path:
        return self.reg.path.parent

    def _connect(self) -> sqlite3.Connection:
        return self.reg._connect()

    def drain_row(self, name: str) -> dict[str, str] | None:
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM fleet_drains WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def set_drain(self, name: str, *, settled: bool) -> None:
        now = fleet._now()
        with closing(self._connect()) as con, con:
            con.execute("INSERT OR IGNORE INTO fleet_drains(name, started_at) VALUES (?, ?)", (name, now))
            if settled:
                con.execute("UPDATE fleet_drains SET settled_at=? WHERE name=? AND settled_at=''", (now, name))

    def clear_drain(self, name: str) -> None:
        with closing(self._connect()) as con, con:
            con.execute("DELETE FROM fleet_drains WHERE name=?", (name,))

    def add_snapshot(self, name: str, image: str, pinned_commit: str) -> dict[str, Any]:
        with closing(self._connect()) as con, con:
            cur = con.execute("INSERT INTO fleet_snapshots(name, image, pinned_commit, taken_at) VALUES (?, ?, ?, ?)",
                              (name, image, pinned_commit, fleet._now()))
            row_id = cur.lastrowid
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            return dict(con.execute("SELECT * FROM fleet_snapshots WHERE id=?", (row_id,)).fetchone())

    def latest_snapshot(self, name: str) -> dict[str, Any] | None:
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM fleet_snapshots WHERE name=? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        return dict(row) if row else None

    def decide(self, step: str, name: str, outcome: str, why: str = "", **extra: Any) -> None:
        """One line in fleet-decisions.jsonl. outcome: done, waiting, refused or failed."""
        line = {"at": fleet._now(), "decision": f"fleet-{step}", "source": "fleet", "machine": name,
                "outcome": outcome, "why": why[:300], **extra}
        text = json.dumps(line, sort_keys=True) + "\n"
        try:
            fd = os.open(self.data_dir / DECISIONS_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, text.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:      # the step goes on or fails on its own; a log that can't be written is said aloud
            print(f"fleet: could not write {DECISIONS_FILE}: {exc}", file=sys.stderr)


def _step(life: Lifecycle, step: str, name: str, body: Callable[[], dict[str, Any]], **extra: Any) -> dict[str, Any]:
    """Run one step; a refusal or failure is on record before it reaches the person running the tool."""
    try:
        result = body()
    except FleetError as exc:
        life.decide(step, name, "refused", str(exc), **extra)
        raise
    except Exception as exc:   # an unexpected failure is on record too, then reported as it is
        life.decide(step, name, "failed", f"{type(exc).__name__}: {exc}", **extra)
        raise
    return result


def _live(life: Lifecycle, name: str) -> dict[str, Any]:
    machine = life.reg.get(fleet.check_name(name))
    if not machine or machine["state"] == "deleted":
        raise FleetError(f"{name} is not in the fleet")
    return machine


def _need_address(machine: dict[str, Any]) -> None:
    if not machine["address"]:
        raise FleetError(f"{machine['name']} has no address: cannot ask what runs on it")


def _lifecycle_script(root: Path, *args: str) -> str:
    """Run the deployment folder's snapshot/delete script and return its output (never a provider call from here)."""
    script = Path(root) / LIFECYCLE_SCRIPT
    if not script.is_file():
        raise FleetError(f"no lifecycle script at {LIFECYCLE_SCRIPT}")
    try:
        done = subprocess.run([sys.executable, "-I", str(script), *args], capture_output=True, text=True,
                              timeout=1800, check=False, cwd=root)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FleetError(f"lifecycle script: {type(exc).__name__}") from exc
    if done.returncode != 0:
        raise FleetError(f"lifecycle script failed ({done.returncode}): {fleet._tail(done.stderr or done.stdout)}")
    return done.stdout


# ---- drain ---------------------------------------------------------------------------------------------------------

def drain_script(stamp: str) -> str:
    inner = f"set -e; mkdir -p ~/board-data; printf '%s\\n' {shlex.quote(stamp)} > ~/{DRAIN_MARKER}"
    return f"set -eu; sudo -u board -H bash -lc {shlex.quote(inner)}; echo draining"


def undrain_script() -> str:
    inner = f"set -e; rm -f ~/{DRAIN_MARKER}"
    return f"set -eu; sudo -u board -H bash -lc {shlex.quote(inner)}; echo undrained"


def drain(life: Lifecycle, name: str, *, wait: float = 0, interval: float = 15,
          sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Put the drain marker on the machine, then look until no thread runs there (for `wait` seconds at most).
    Returns {"name", "settled", "running"}; `settled` is False when threads still ran when the time was up."""
    def body() -> dict[str, Any]:
        machine = _live(life, name)
        _need_address(machine)
        done = fleet.ssh(machine["address"], drain_script(fleet._now()), timeout=120)
        if done.returncode != 0 or "draining" not in done.stdout:
            raise FleetError(f"could not put the drain marker on {name} ({done.returncode}): "
                             f"{fleet._tail(done.stderr or done.stdout)}")
        life.set_drain(name, settled=False)
        life.decide("drain", name, "done", "marker set: the board takes no new threads")
        deadline = clock() + max(0.0, wait)
        last: list[str] = []
        while True:
            last = fleet.busy(machine)["running"]
            if not last:
                life.set_drain(name, settled=True)
                life.decide("drain", name, "done", "no thread runs on it any more", settled=True)
                return {"name": name, "settled": True, "running": []}
            if clock() >= deadline:
                life.decide("drain", name, "waiting", "still running: " + ", ".join(last), settled=False)
                return {"name": name, "settled": False, "running": last}
            sleep(min(interval, max(0.0, deadline - clock())))
    return _step(life, "drain", name, body)


def undrain(life: Lifecycle, name: str) -> dict[str, Any]:
    """Take the marker off again: the machine takes threads once more."""
    def body() -> dict[str, Any]:
        machine = _live(life, name)
        _need_address(machine)
        done = fleet.ssh(machine["address"], undrain_script(), timeout=120)
        if done.returncode != 0 or "undrained" not in done.stdout:
            raise FleetError(f"could not take the drain marker off {name} ({done.returncode}): "
                             f"{fleet._tail(done.stderr or done.stdout)}")
        life.clear_drain(name)
        life.decide("undrain", name, "done", "marker removed")
        return {"name": name}
    return _step(life, "undrain", name, body)


def _need_drained(life: Lifecycle, name: str) -> dict[str, str]:
    row = life.drain_row(name)
    if not row:
        raise FleetError(f"{name} is not drained: run drain first")
    if not row["settled_at"]:
        raise FleetError(f"{name} is draining but threads may still run on it: run drain again until it settles")
    return row


# ---- snapshot ------------------------------------------------------------------------------------------------------

def snapshot(life: Lifecycle, name: str, *, root: Path = ROOT) -> dict[str, Any]:
    """An image of a drained machine through the deployment folder's script. Threads still running refuse it."""
    def body() -> dict[str, Any]:
        machine = _live(life, name)
        _need_drained(life, name)
        _need_address(machine)
        found = fleet.busy(machine)
        if found["running"]:
            raise FleetError(f"{name} runs threads again ({', '.join(found['running'])}): drain it again before a snapshot")
        out = _lifecycle_script(root, "snapshot", "--name", name,
                                "--description", f"{name} fleet snapshot {fleet._now()}")
        got = re.search(rf"^snapshot: (\S+) of {re.escape(name)}\s*$", out, re.M)
        if not got or not _IMAGE.match(got.group(1)):
            raise FleetError("lifecycle script did not report the snapshot's image id")
        snap = life.add_snapshot(name, got.group(1), machine["pinned_commit"])
        life.decide("snapshot", name, "done", "image taken", image=snap["image"])
        return snap
    return _step(life, "snapshot", name, body)


# ---- delete --------------------------------------------------------------------------------------------------------

def delete_server(life: Lifecycle, name: str, *, root: Path = ROOT, without_snapshot: bool = False) -> dict[str, Any]:
    """Delete the machine's server and retire its registry row. Refused unless it is drained, holds a snapshot taken
    after the drain (or `without_snapshot`: its disk is then gone for good), runs no thread and holds no unpushed work."""
    def body() -> dict[str, Any]:
        machine = _live(life, name)
        drain_row = _need_drained(life, name)
        snap = life.latest_snapshot(name)
        if not without_snapshot and (not snap or snap["taken_at"] < drain_row["started_at"]):
            raise FleetError(f"{name} has no snapshot taken since its drain: run snapshot first "
                             "(or delete without one, and its disk is gone for good)")
        _need_address(machine)
        found = fleet.busy(machine)
        reasons = []
        if found["running"]:
            reasons.append("running threads: " + ", ".join(found["running"]))
        if found["unpushed"]:
            reasons.append("unpushed work in: " + ", ".join(found["unpushed"]))
        if reasons:
            raise FleetError(f"{name} is busy ({'; '.join(reasons)}): not deleted")
        _lifecycle_script(root, "delete", "--name", name)
        done = life.reg.put(name, state="deleted")
        life.clear_drain(name)
        life.decide("delete", name, "done", "server deleted" + ("; no snapshot kept" if without_snapshot and not snap else ""),
                    image=(snap or {}).get("image", ""))
        return done
    return _step(life, "delete", name, body, without_snapshot=without_snapshot)


def drain_and_delete(reg: fleet.Registry, name: str, *, root: Path = ROOT) -> dict[str, Any]:
    """What the scaling rules call for an idle machine they made themselves (board/fleet_autoscale.py): drain it, then
    delete its server. No snapshot is taken: such a machine holds nothing that is not pushed (the delete checks that),
    and a new one comes from the create script. A machine that still runs a thread, holds unpushed work or can't be
    asked is refused, and the drain marker is taken off again so it keeps working."""
    life = Lifecycle(reg)
    result = drain(life, name)
    if not result["settled"]:
        undrain(life, name)
        raise FleetError(f"{name} is busy (running threads: {', '.join(result['running'])}): not deleted")
    try:
        return delete_server(life, name, root=root, without_snapshot=True)
    except FleetError:
        try:
            undrain(life, name)
        except FleetError:      # the machine can't be reached: it stays drained, which the refusal already says
            pass
        raise


# ---- recreate ------------------------------------------------------------------------------------------------------

def recreate(life: Lifecycle, name: str, *, ssh_key: str, admin_ip: str, extra: list[str] | None = None,
             root: Path = ROOT) -> dict[str, Any]:
    """A deleted machine again, as a new server from its latest snapshot. It keeps its name, tailnet name and labels
    and the commit it was pinned to when the snapshot was taken."""
    def body() -> dict[str, Any]:
        old = life.reg.get(fleet.check_name(name))
        if not old:
            raise FleetError(f"{name} was never in the fleet: use create")
        if old["state"] != "deleted":
            raise FleetError(f"{name} is still in the fleet ({old['state']}): delete its server first")
        snap = life.latest_snapshot(name)
        if not snap:
            raise FleetError(f"{name} has no snapshot to start from: use create")
        machine = fleet.create(life.reg, name, ssh_key=ssh_key, admin_ip=admin_ip, tailnet_host=old["tailnet_host"],
                               labels=old["labels"], extra=[*(extra or []), "--image", snap["image"]], root=root)
        if snap["pinned_commit"]:
            machine = life.reg.put(name, state="provisioned", pinned_commit=snap["pinned_commit"])
        life.decide("recreate", name, "done", "new server from the latest snapshot", image=snap["image"])
        return machine
    return _step(life, "recreate", name, body)

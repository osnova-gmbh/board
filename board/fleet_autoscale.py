"""Fleet scaling: the rules and the controller that decides, every few minutes, whether the fleet grows, shrinks or stays
(docs/fleet.md "Scaling").

It is off unless board-settings.json has `"fleet": {"autoscale": true}`; a dry run (`dry_run`, or `scripts/fleet.py
autoscale --dry-run`) evaluates the same rules and only writes what it would do. Every change, every would-be change
and every scale-up that a limit stopped is written as one line to the `fleet_decisions` table of board.db with its
reason.

The rules, all from the `fleet` settings (defaults in `Settings`):
- scale up: launches have waited (or the cloud refused starts) for `queue_minutes`, every healthy machine is at its run
  cap or over `load_per_core`, no machine is still coming up, the engine quota is not red, the fleet is under `max` and
  the projected spend of the month stays under `budget_eur_month`. Below `min` machines it grows without waiting.
- scale down: a machine this controller made (label pool=auto) that has had no run and no queued launch for
  `idle_minutes`, while more than `min` machines are left: it is drained and retired.
- never a second change within `cooldown_minutes` of the last one.

Signals come in as plain data (`Signals`), so tests and the CLI can supply them; `collect_signals` reads the real ones.
Outside effects go through two callables (`create`, `retire`): `retire_machine` is the one small function that calls the
drain-and-delete step of `board.fleet_lifecycle` once that module exists, and falls back to `fleet.delete` (which
refuses a machine that runs a thread or holds unpushed work).
"""
from __future__ import annotations

import calendar
import dataclasses
import importlib
import json
import logging
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any
from collections.abc import Callable

from board import fleet

log = logging.getLogger("board.fleet_autoscale")

AUTO_LABELS = {"pool": "auto"}  # machines this controller made carry it; only these are ever scaled down
LIVE_STATES = ("created", "provisioned", "healthy", "unhealthy")
COMING_UP = ("created", "provisioned")
LIFECYCLE_MODULE = "board.fleet_lifecycle"

MIGRATION = (
    "CREATE TABLE IF NOT EXISTS fleet_autoscale_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS fleet_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        action TEXT NOT NULL,
        machine TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL,
        dry_run INTEGER NOT NULL DEFAULT 0)""",
)


@dataclasses.dataclass(frozen=True)
class Settings:
    """board-settings.json "fleet", the scaling part. Off by default."""
    autoscale: bool = False
    dry_run: bool = False
    min: int = 0
    max: int = 3
    idle_minutes: float = 30
    queue_minutes: float = 10
    cooldown_minutes: float = 15
    interval_minutes: float = 5
    load_per_core: float = 0.8
    runs_per_core: float = 0.5
    quota_red_pct: float = 95
    budget_eur_month: float = 40
    eur_per_hour: float = 0.012
    name_prefix: str = "auto-"


def settings_from(raw: dict[str, Any] | None = None) -> Settings:
    """Read the `fleet` object (default: board-settings.json), falling back to the defaults for a missing or bad value."""
    if raw is None:
        from board import config
        raw = config.setting("fleet", {})
    raw = raw if isinstance(raw, dict) else {}
    d = Settings()
    out: dict[str, Any] = {}
    for f in dataclasses.fields(Settings):
        if f.name not in raw:
            continue
        v, default = raw[f.name], getattr(d, f.name)
        try:
            if isinstance(default, bool):
                out[f.name] = v if isinstance(v, bool) else default
            elif isinstance(default, str):
                out[f.name] = str(v).strip() or default
            elif isinstance(default, int):
                out[f.name] = max(0, int(v))
            else:
                out[f.name] = max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    s = Settings(**out)
    return dataclasses.replace(s, max=max(s.max, s.min))


@dataclasses.dataclass
class MachineSignal:
    """One fleet board as the controller sees it. None means unknown, and unknown is never read as idle or saturated."""
    name: str
    state: str
    labels: dict[str, str] = dataclasses.field(default_factory=dict)
    open_runs: int | None = None
    queued: int | None = None
    runs_cap: int | None = None
    load_per_core: float | None = None


@dataclasses.dataclass
class Signals:
    waiting_launches: int = 0          # Main's launches that wait for a free slot and could go to the fleet
    refused_cloud_starts: int = 0      # starts the cloud refused as busy on Main
    quota_red: bool = False            # the engine subscriptions are red: no new machine helps
    machines: list[MachineSignal] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Decision:
    action: str                        # up | down | none | blocked-up | blocked-down
    reason: str
    machine: str = ""
    dry_run: bool = False
    done: bool = False                 # the change really happened (never in a dry run)


def migrate(con: sqlite3.Connection) -> None:
    for statement in MIGRATION:
        con.execute(statement)
    con.commit()


class Ledger:
    """The controller's own small memory in board.db: timers (waiting since, idle since) and the decision lines."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        with closing(self._connect()) as con:
            migrate(con)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=5)
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def get(self, key: str) -> str | None:
        with closing(self._connect()) as con:
            row = con.execute("SELECT value FROM fleet_autoscale_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str | None) -> None:
        with closing(self._connect()) as con, con:
            if value is None:
                con.execute("DELETE FROM fleet_autoscale_state WHERE key=?", (key,))
            else:
                con.execute("INSERT INTO fleet_autoscale_state(key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def timer(self, key: str, running: bool, now: float) -> float | None:
        """Start a timer when `running` turns true, clear it when it turns false; returns the start (epoch) or None."""
        if not running:
            if self.get(key) is not None:
                self.put(key, None)
            return None
        started = self.get(key)
        if started is None:
            self.put(key, repr(now))
            return now
        try:
            return float(started)
        except ValueError:
            self.put(key, repr(now))
            return now

    def log(self, d: Decision, now: float) -> None:
        with closing(self._connect()) as con, con:
            con.execute("INSERT INTO fleet_decisions(at, action, machine, reason, dry_run) VALUES (?, ?, ?, ?, ?)",
                        (_stamp(now), d.action, d.machine, d.reason, int(d.dry_run)))

    def decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            rows = con.execute("SELECT at, action, machine, reason, dry_run FROM fleet_decisions "
                               "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows][::-1]

    def last_change(self) -> float | None:
        """When the fleet last really changed (a dry run never counts)."""
        with closing(self._connect()) as con:
            row = con.execute("SELECT at FROM fleet_decisions WHERE dry_run=0 AND action IN ('up', 'down') "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        return _epoch(row[0]) if row else None

    def last_line(self) -> tuple[str, str, str] | None:
        with closing(self._connect()) as con:
            row = con.execute("SELECT action, machine, reason FROM fleet_decisions ORDER BY id DESC LIMIT 1").fetchone()
        return tuple(row) if row else None  # type: ignore[return-value]


def _stamp(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _epoch(stamp: str) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


# ---- money ---------------------------------------------------------------------------------------------------------

def month_bounds(now: float) -> tuple[float, float]:
    t = time.gmtime(now)
    start = calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0))
    ny, nm = (t.tm_year + 1, 1) if t.tm_mon == 12 else (t.tm_year, t.tm_mon + 1)
    return float(start), float(calendar.timegm((ny, nm, 1, 0, 0, 0)))


def spent_eur(machines: list[dict[str, Any]], now: float, rate: float) -> float:
    """This month's cost so far: each machine from its creation (or the month's start) until now or its deletion."""
    start, _ = month_bounds(now)
    total = 0.0
    for m in machines:
        born = _epoch(m.get("created_at") or "")
        if born is None:
            continue
        end = (_epoch(m.get("updated_at") or "") or now) if m.get("state") == "deleted" else now
        total += max(0.0, min(end, now) - max(born, start)) / 3600 * rate
    return total


def projected_eur(machines: list[dict[str, Any]], now: float, s: Settings, extra: int = 0) -> float:
    """Spend so far plus what the live machines (and `extra` new ones) cost until the month ends."""
    _, end = month_bounds(now)
    live = sum(1 for m in machines if m["state"] in LIVE_STATES)
    return spent_eur(machines, now, s.eur_per_hour) + (live + extra) * s.eur_per_hour * max(0.0, end - now) / 3600


# ---- the rules -----------------------------------------------------------------------------------------------------

def saturated(m: MachineSignal, s: Settings) -> bool:
    if m.load_per_core is not None and m.load_per_core > s.load_per_core:
        return True
    return m.open_runs is not None and m.runs_cap is not None and m.open_runs >= m.runs_cap


def idle(m: MachineSignal) -> bool:
    return m.state == "healthy" and m.open_runs == 0 and m.queued == 0


def tick(ledger: Ledger, reg: fleet.Registry, s: Settings, sig: Signals, *, now: float | None = None,
         dry_run: bool | None = None, create: Callable[[fleet.Registry, str], Any] | None = None,
         retire: Callable[[fleet.Registry, str], Any] | None = None) -> Decision:
    """One look at the signals: scale up, scale down or nothing. At most one change; written to the ledger.
    Not switched on and not a dry run: it does nothing and writes nothing."""
    now = time.time() if now is None else now
    dry = s.dry_run if dry_run is None else dry_run
    if not s.autoscale and not dry:
        return Decision("none", "autoscale is off", dry_run=False)
    create = create or create_machine
    retire = retire or retire_machine
    machines = reg.all(include_deleted=True)
    live = [m for m in machines if m["state"] in LIVE_STATES]
    by_name = {m.name: m for m in sig.machines}

    demand = sig.waiting_launches + sig.refused_cloud_starts
    waiting_since = ledger.timer("waiting_since", demand > 0, now)
    idle_since = {m.name: ledger.timer(f"idle:{m.name}", idle(m), now) for m in sig.machines}
    for key in [k for k in _idle_keys(ledger) if k[5:] not in by_name]:
        ledger.put(key, None)          # a machine that left the fleet

    d = _decide(ledger, s, sig, live, machines, demand, waiting_since, idle_since, now)
    d.dry_run = dry
    if d.action in ("up", "down") and not dry:
        try:
            if d.action == "up":
                d.machine = _free_name(machines, s.name_prefix)
                create(reg, d.machine)
            else:
                retire(reg, d.machine)
            d.done = True
        except (fleet.FleetError, OSError, ValueError) as exc:
            d = Decision("blocked-" + d.action, f"{d.action} of {d.machine or 'a machine'} failed: {exc}",
                         d.machine, dry_run=False)
    _write(ledger, d, now)
    return d


def _idle_keys(ledger: Ledger) -> list[str]:
    with closing(ledger._connect()) as con:
        return [r[0] for r in con.execute("SELECT key FROM fleet_autoscale_state WHERE key LIKE 'idle:%'")]


def _decide(ledger: Ledger, s: Settings, sig: Signals, live: list[dict[str, Any]], machines: list[dict[str, Any]],
            demand: int, waiting_since: float | None, idle_since: dict[str, float | None], now: float) -> Decision:
    last = ledger.last_change()
    if last is not None and now - last < s.cooldown_minutes * 60:
        return Decision("none", f"cool-down: the last change was {int((now - last) // 60)} min ago "
                                f"(rule: {s.cooldown_minutes:g} min)")
    count = len(live)
    below_min = count < s.min
    wait_ok = waiting_since is not None and now - waiting_since >= s.queue_minutes * 60
    healthy = [m for m in sig.machines if m.state == "healthy"]
    coming = [m for m in live if m["state"] in COMING_UP]

    if below_min or wait_ok:
        why = (f"{count} machines, below the minimum of {s.min}" if below_min else
               f"{demand} launches waiting or refused for {int((now - waiting_since) // 60)} min "  # type: ignore[operator]
               f"(rule: {s.queue_minutes:g} min)")
        blocker = _up_blocker(s, sig, count, coming, healthy, machines, now, below_min)
        if blocker:
            return Decision("blocked-up", f"would scale up ({why}), but {blocker}")
        if not below_min:
            full = [m.name for m in healthy]
            why += (f"; every healthy machine is at its run cap or over {s.load_per_core:g} load per core ({', '.join(full)})"
                    if full else "; no healthy machine")
        return Decision("up", why)

    for m in sorted(sig.machines, key=lambda x: idle_since.get(x.name) or now):
        since = idle_since.get(m.name)
        if since is None or now - since < s.idle_minutes * 60 or m.labels.get("pool") != AUTO_LABELS["pool"]:
            continue
        if count <= s.min:
            return Decision("none", f"{m.name} is idle but {count} machines is the minimum of {s.min}")
        return Decision("down", f"no run and no queued launch for {int((now - since) // 60)} min "
                                f"(rule: {s.idle_minutes:g} min)", m.name)
    return Decision("none", "nothing to change")


def _up_blocker(s: Settings, sig: Signals, count: int, coming: list[dict[str, Any]], healthy: list[MachineSignal],
                machines: list[dict[str, Any]], now: float, below_min: bool) -> str:
    if count >= s.max:
        return f"the fleet is at its maximum of {s.max}"
    if coming:
        return f"{coming[0]['name']} is still coming up"
    if sig.quota_red and not below_min:
        return "the engine quota is red, so a new machine would not help"
    if not below_min and not all(saturated(m, s) for m in healthy):
        free = next(m.name for m in healthy if not saturated(m, s))
        return f"{free} still has room"
    cost = projected_eur(machines, now, s, extra=1)
    if cost > s.budget_eur_month:
        return f"the projected spend of {cost:.2f} would pass the monthly budget of {s.budget_eur_month:g}"
    return ""


def _free_name(machines: list[dict[str, Any]], prefix: str) -> str:
    taken = {m["name"] for m in machines if m["state"] != "deleted"}
    n = 1
    while f"{prefix}{n}" in taken:
        n += 1
    return f"{prefix}{n}"


def _write(ledger: Ledger, d: Decision, now: float) -> None:
    """Every change, would-be change and stopped scale-up gets a line; an unchanged stopped state is written once."""
    if d.action in ("none",):
        return
    if d.action.startswith("blocked") and ledger.last_line() == (d.action, d.machine, d.reason):
        return
    ledger.log(d, now)
    log.info("fleet autoscale %s%s %s: %s", "(dry run) " if d.dry_run else "", d.action, d.machine, d.reason)


# ---- outside effects -----------------------------------------------------------------------------------------------

def create_machine(reg: fleet.Registry, name: str, *, raw: dict[str, Any] | None = None) -> None:
    """Make a machine with the create script, from board-settings.json fleet.ssh_key / fleet.admin_ip / fleet.create_args.
    Setting it up (docs/vps.md) and pinning it is the lifecycle's job; here it is only created and registered."""
    if raw is None:
        from board import config
        raw = config.setting("fleet", {})
    raw = raw if isinstance(raw, dict) else {}
    key, ip = str(raw.get("ssh_key") or ""), str(raw.get("admin_ip") or "")
    if not key or not ip:
        raise fleet.FleetError('board-settings.json "fleet" needs "ssh_key" and "admin_ip" to create a machine')
    fleet.create(reg, name, ssh_key=key, admin_ip=ip, labels=dict(AUTO_LABELS),
                 extra=[str(x) for x in raw.get("create_args") or []])


def retire_machine(reg: fleet.Registry, name: str) -> None:
    """Drain and delete one machine. Points at `drain_and_delete(reg, name)` of board.fleet_lifecycle when that module
    has it; until then `fleet.delete`, which refuses a machine that runs a thread or holds unpushed work."""
    try:
        step = getattr(importlib.import_module(LIFECYCLE_MODULE), "drain_and_delete", None)
    except ImportError:
        step = None
    if step is not None:
        step(reg, name)
    else:
        fleet.delete(reg, name)


# ---- the real signals ----------------------------------------------------------------------------------------------

def main_demand(db_path: Path) -> tuple[int, int]:
    """(launches waiting for a slot, cloud starts refused and queued) on Main, read-only from board.db."""
    waiting = refused = 0
    try:
        con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return 0, 0
    with closing(con):
        try:
            for (body,) in con.execute("SELECT body_json FROM threads"):
                waiting += bool(_json(body).get("slotWait"))
            for (body,) in con.execute("SELECT body_json FROM messages WHERE state='queued'"):
                refused += bool(_json(body).get("launchRefused"))
        except sqlite3.Error:
            return 0, 0
    return waiting, refused


def quota_red(db_path: Path, red_pct: float = 95) -> bool:
    """Main's own quota digest says red (federation keeps it under @fed:quota_local)."""
    try:
        con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return False
    with closing(con):
        try:
            row = con.execute("SELECT value_json FROM kv WHERE key='@fed:quota_local'").fetchone()
        except sqlite3.Error:
            return False
    digest = _json(row[0]) if row else {}
    pressure = digest.get("quota_pressure")
    return digest.get("throttle_state") == "red" or (isinstance(pressure, (int, float)) and pressure * 100 >= red_pct)


def _json(text: Any) -> dict[str, Any]:
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def probe(machine: dict[str, Any], timeout: float = 10) -> dict[str, Any]:
    """The load and run counts a fleet board's /api/health reports (read over the tailnet; an answer that has none gives {})."""
    try:
        with urllib.request.urlopen(fleet.health_url(machine), timeout=timeout) as resp:  # noqa: S310 - fixed http(s) URL
            answer = json.loads(resp.read(65536).decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return {}
    return answer if isinstance(answer, dict) else {}


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def machine_signal(m: dict[str, Any], answer: dict[str, Any] | None = None) -> MachineSignal:
    """From a registry row and (optionally) a fresh health answer: open_runs, queued, runs_max, load_per_core."""
    h = {**(m.get("health") or {}), **(answer or {})}
    runs, queued, cap, load = (_num(h.get(k)) for k in ("open_runs", "queued", "runs_max", "load_per_core"))
    return MachineSignal(m["name"], m["state"], dict(m.get("labels") or {}),
                         None if runs is None else int(runs), None if queued is None else int(queued),
                         None if cap is None else int(cap), load)


def collect_signals(reg: fleet.Registry, db_path: Path, s: Settings, *, live_probe: bool = True) -> Signals:
    waiting, refused = main_demand(db_path)
    machines = []
    for m in reg.all():
        if m["state"] not in LIVE_STATES:
            continue
        machines.append(machine_signal(m, probe(m) if live_probe and m["state"] == "healthy" else None))
    return Signals(waiting, refused, quota_red(db_path, s.quota_red_pct), machines)


def run_loop(reg: fleet.Registry, ledger: Ledger, db_path: Path, *, stop: threading.Event | None = None,
             sleep: Callable[[float], Any] | None = None, once: bool = False, dry_run: bool | None = None,
             signals: Callable[[Settings], Signals] | None = None,
             read_settings: Callable[[], Settings] | None = None, **effects: Any) -> list[Decision]:
    """Every `interval_minutes` (read fresh each round, so a settings change takes hold): look and decide. A failing
    look is logged and the loop goes on. With autoscale off and no dry run it only sleeps."""
    stop = stop or threading.Event()
    out: list[Decision] = []
    while not stop.is_set():
        s = (read_settings or settings_from)()
        if s.autoscale or (dry_run if dry_run is not None else s.dry_run):
            try:
                sig = signals(s) if signals else collect_signals(reg, db_path, s)
                out.append(tick(ledger, reg, s, sig, dry_run=dry_run, **effects))
            except Exception:
                log.exception("fleet autoscale: the look failed")
        if once:
            break
        (sleep or stop.wait)(max(1.0, s.interval_minutes * 60))
    return out


def start_if_enabled(data_dir: Path, raw: dict[str, Any] | None = None) -> threading.Event | None:
    """At the board's start: run the loop on a daemon thread, but only when `fleet.autoscale` is true (read now; a
    change takes a restart). Otherwise nothing starts, no table is made and None comes back. Returns the event that
    stops the loop."""
    if not settings_from(raw).autoscale:
        return None
    db = Path(data_dir) / "board.db"
    stop = threading.Event()
    reg = fleet.Registry(db)
    threading.Thread(target=run_loop, args=(reg, Ledger(db), db), kwargs={"stop": stop}, daemon=True,
                     name="fleet-autoscale").start()
    log.info("fleet autoscale: running (every %g min)", settings_from(raw).interval_minutes)
    return stop

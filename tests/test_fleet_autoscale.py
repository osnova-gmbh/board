"""The fleet scaling rules against stand-in signals and a stand-in fleet: a real registry and ledger in a throwaway
board.db, `create` and `retire` callables that only record. No real server, no provider API."""
import json
from contextlib import closing
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board import fleet, fleet_autoscale as fa
from board.db import SqliteBoardStore

T0 = 1_800_000_000.0   # a fixed "now", mid-month
MIN = 60.0


class Fleet:
    """A registry + ledger in a temp board.db, and the two outside effects as recorders."""

    def __init__(self, tmp_path: Path):
        self.db = tmp_path / "board.db"
        self.reg = fleet.Registry(self.db)
        self.ledger = fa.Ledger(self.db)
        self.created: list[str] = []
        self.retired: list[str] = []
        self.retire_error: Exception | None = None

    def add(self, name, state="healthy", pool="auto", age_h=1.0, now=T0):
        self.reg.put(name, state=state, labels={"pool": pool} if pool else {})
        self._backdate(name, now - age_h * 3600)

    def _backdate(self, name, when, updated=None):
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE fleet_machines SET created_at=?, updated_at=? WHERE name=?",
                        (fa._stamp(when), fa._stamp(updated or when), name))

    def create(self, reg, name):
        self.created.append(name)
        reg.put(name, state="created", labels={"pool": "auto"})

    def retire(self, reg, name):
        if self.retire_error:
            raise self.retire_error
        self.retired.append(name)
        reg.put(name, state="deleted")

    def tick(self, s, sig, now, **kw):
        return fa.tick(self.ledger, self.reg, s, sig, now=now, create=self.create, retire=self.retire, **kw)


@pytest.fixture
def fl(tmp_path):
    return Fleet(tmp_path)


ON = fa.Settings(autoscale=True)
FULL = dict(open_runs=2, runs_cap=2, load_per_core=0.3)
BUSY_SIG = lambda **kw: fa.MachineSignal("m1", "healthy", {"pool": "auto"}, **{**FULL, "queued": 0, **kw})
IDLE_SIG = lambda name="m1", pool="auto": fa.MachineSignal(name, "healthy", {"pool": pool} if pool else {}, open_runs=0, queued=0, runs_cap=2, load_per_core=0.0)


def lines(fl):
    return fl.ledger.decisions()


# ---- off by default --------------------------------------------------------------------------------------------------

def test_off_by_default_does_nothing_and_writes_nothing(fl):
    assert fa.Settings().autoscale is False and fa.settings_from({}).autoscale is False
    fl.add("m1")
    sig = fa.Signals(waiting_launches=5, machines=[BUSY_SIG()])
    for minute in (0, 30, 60):
        d = fl.tick(fa.Settings(), sig, T0 + minute * MIN)
    assert d.action == "none" and "off" in d.reason
    assert fl.created == [] and fl.retired == [] and lines(fl) == []
    assert fl.ledger.get("waiting_since") is None      # not even a timer


def test_run_loop_does_not_look_while_off(fl):
    seen = []
    out = fa.run_loop(fl.reg, fl.ledger, fl.db, once=True, read_settings=lambda: fa.Settings(),
                      signals=lambda s: seen.append(s) or fa.Signals())
    assert out == [] and seen == []


def test_settings_defaults_and_bad_values():
    s = fa.settings_from({"min": 1, "max": "4", "idle_minutes": 45, "budget_eur_month": "x", "autoscale": "yes",
                          "load_per_core": 0.9})
    assert (s.min, s.max, s.idle_minutes, s.budget_eur_month, s.autoscale, s.load_per_core) == (1, 4, 45, 40, False, 0.9)
    assert fa.settings_from({"min": 5, "max": 2}).max == 5          # max never below min
    d = fa.Settings()
    assert (d.min, d.max, d.idle_minutes, d.queue_minutes, d.cooldown_minutes, d.interval_minutes) == (0, 3, 30, 10, 15, 5)
    assert d.load_per_core == 0.8 and d.quota_red_pct == 95


# ---- scale up ----------------------------------------------------------------------------------------------------------

def test_scale_up_after_the_queue_has_waited_ten_minutes(fl):
    fl.add("m1", pool="")
    sig = fa.Signals(waiting_launches=2, machines=[BUSY_SIG()])
    d = fl.tick(ON, sig, T0)
    assert d.action == "none" and fl.created == []                    # the timer only starts
    d = fl.tick(ON, sig, T0 + 9 * MIN)
    assert d.action == "none" and fl.created == []
    d = fl.tick(ON, sig, T0 + 11 * MIN)
    assert (d.action, d.machine, d.done) == ("up", "auto-1", True) and fl.created == ["auto-1"]
    (line,) = lines(fl)
    assert line["action"] == "up" and line["machine"] == "auto-1" and line["dry_run"] == 0
    assert "2 launches waiting" in line["reason"] and "11 min" in line["reason"] and "m1" in line["reason"]


def test_a_queue_that_empties_resets_the_timer(fl):
    fl.add("m1")
    waiting = fa.Signals(waiting_launches=1, machines=[BUSY_SIG()])
    calm = fa.Signals(machines=[BUSY_SIG()])
    fl.tick(ON, waiting, T0)
    fl.tick(ON, calm, T0 + 8 * MIN)
    fl.tick(ON, waiting, T0 + 9 * MIN)
    assert fl.tick(ON, waiting, T0 + 15 * MIN).action == "none"       # only 6 min since it came back
    assert fl.tick(ON, waiting, T0 + 20 * MIN).action == "up"


def test_refused_cloud_starts_count_as_demand(fl):
    sig = fa.Signals(refused_cloud_starts=1)
    fl.tick(ON, sig, T0)
    assert fl.tick(ON, sig, T0 + 10 * MIN).action == "up"             # no machine yet: nothing to be saturated


def test_no_scale_up_while_a_machine_still_has_room(fl):
    fl.add("m1")
    roomy = fa.MachineSignal("m1", "healthy", {}, open_runs=1, queued=0, runs_cap=2, load_per_core=0.2)
    sig = fa.Signals(waiting_launches=3, machines=[roomy])
    fl.tick(ON, sig, T0)
    d = fl.tick(ON, sig, T0 + 20 * MIN)
    assert d.action == "blocked-up" and "m1 still has room" in d.reason and fl.created == []


def test_a_machine_over_the_load_threshold_counts_as_full(fl):
    fl.add("m1")
    hot = fa.MachineSignal("m1", "healthy", {}, open_runs=1, queued=0, runs_cap=4, load_per_core=0.85)
    sig = fa.Signals(waiting_launches=1, machines=[hot])
    fl.tick(ON, sig, T0)
    assert fl.tick(ON, sig, T0 + 10 * MIN).action == "up"


def test_unknown_signals_are_never_read_as_full(fl):
    fl.add("m1")
    sig = fa.Signals(waiting_launches=1, machines=[fa.MachineSignal("m1", "healthy", {})])
    fl.tick(ON, sig, T0)
    assert fl.tick(ON, sig, T0 + 20 * MIN).action == "blocked-up"


def test_no_scale_up_above_max(fl):
    for n in ("m1", "m2", "m3"):
        fl.add(n)
    sig = fa.Signals(waiting_launches=4, machines=[BUSY_SIG()])
    fl.tick(ON, sig, T0)
    d = fl.tick(ON, sig, T0 + 30 * MIN)
    assert d.action == "blocked-up" and "maximum of 3" in d.reason and fl.created == []
    # a hand-made machine counts toward the maximum too, and the max setting is honoured
    assert fl.tick(fa.Settings(autoscale=True, max=3), sig, T0 + 60 * MIN).action == "blocked-up"


def test_no_scale_up_over_the_monthly_budget(fl):
    fl.add("m1", age_h=100)
    sig = fa.Signals(waiting_launches=1, machines=[BUSY_SIG()])
    tight = fa.Settings(autoscale=True, budget_eur_month=1.0)          # 1 EUR; the month's projection is far above
    fl.tick(tight, sig, T0)
    d = fl.tick(tight, sig, T0 + 20 * MIN)
    assert d.action == "blocked-up" and "monthly budget of 1" in d.reason and fl.created == []
    assert fa.projected_eur(fl.reg.all(include_deleted=True), T0, tight, extra=1) > 1.0
    roomy = fa.Settings(autoscale=True, budget_eur_month=500)
    assert fl.tick(roomy, sig, T0 + 40 * MIN).action == "up"


def test_budget_counts_deleted_machines_spend_of_this_month(fl):
    fl.add("old", state="deleted")
    fl._backdate("old", T0 - 10 * 3600, updated=T0 - 5 * 3600)          # ran 5 h
    assert fa.spent_eur(fl.reg.all(include_deleted=True), T0, 0.2) == pytest.approx(1.0)
    start, _end = fa.month_bounds(T0)
    fl.add("new", age_h=(T0 - start) / 3600 + 50)                       # born before the month: only this month counts
    assert fa.spent_eur([fl.reg.get("new")], T0, 1.0) == pytest.approx((T0 - start) / 3600)


def test_no_scale_up_when_the_quota_is_red(fl):
    sig = fa.Signals(waiting_launches=3, quota_red=True)
    fl.tick(ON, sig, T0)
    d = fl.tick(ON, sig, T0 + 20 * MIN)
    assert d.action == "blocked-up" and "quota is red" in d.reason and fl.created == []


def test_no_second_machine_while_one_is_coming_up(fl):
    fl.add("m1")
    fl.add("auto-1", state="provisioned")
    sig = fa.Signals(waiting_launches=3, machines=[BUSY_SIG()])
    fl.tick(ON, sig, T0)
    d = fl.tick(ON, sig, T0 + 20 * MIN)
    assert d.action == "blocked-up" and "auto-1 is still coming up" in d.reason


def test_below_the_minimum_it_grows_without_a_queue(fl):
    d = fl.tick(fa.Settings(autoscale=True, min=1), fa.Signals(), T0)
    assert d.action == "up" and "below the minimum of 1" in d.reason and fl.created == ["auto-1"]


def test_cool_down_after_a_change(fl):
    sig = fa.Signals(waiting_launches=1)
    fl.tick(ON, sig, T0)
    assert fl.tick(ON, sig, T0 + 10 * MIN).action == "up"
    fl.reg.put("auto-1", state="healthy")
    full = fa.Signals(waiting_launches=1, machines=[fa.MachineSignal("auto-1", "healthy", {"pool": "auto"}, **FULL)])
    d = fl.tick(ON, full, T0 + 20 * MIN)                                  # 10 min after the change
    assert d.action == "none" and "cool-down" in d.reason and fl.created == ["auto-1"]
    assert fl.tick(ON, full, T0 + 26 * MIN).action == "up"                # 16 min after


def test_a_failed_create_is_a_blocked_line_not_a_change(fl):
    def broken(reg, name):
        raise fleet.FleetError("no create script")
    sig = fa.Signals(waiting_launches=1)
    fl.tick(ON, sig, T0)
    d = fa.tick(fl.ledger, fl.reg, ON, sig, now=T0 + 10 * MIN, create=broken, retire=fl.retire)
    assert d.action == "blocked-up" and not d.done and "no create script" in d.reason
    assert fl.ledger.last_change() is None                                # no cool-down from a failure


# ---- scale down --------------------------------------------------------------------------------------------------------

def test_scale_down_after_the_idle_time(fl):
    fl.add("m1")
    sig = fa.Signals(machines=[IDLE_SIG()])
    assert fl.tick(ON, sig, T0).action == "none"
    assert fl.tick(ON, sig, T0 + 29 * MIN).action == "none" and fl.retired == []
    d = fl.tick(ON, sig, T0 + 31 * MIN)
    assert (d.action, d.machine, d.done) == ("down", "m1", True) and fl.retired == ["m1"]
    (line,) = lines(fl)
    assert line["action"] == "down" and "31 min" in line["reason"] and "30 min" in line["reason"]


def test_a_run_resets_the_idle_timer(fl):
    fl.add("m1")
    fl.tick(ON, fa.Signals(machines=[IDLE_SIG()]), T0)
    fl.tick(ON, fa.Signals(machines=[BUSY_SIG()]), T0 + 20 * MIN)
    assert fl.tick(ON, fa.Signals(machines=[IDLE_SIG()]), T0 + 25 * MIN).action == "none"
    assert fl.tick(ON, fa.Signals(machines=[IDLE_SIG()]), T0 + 50 * MIN).action == "none"   # 25 min idle
    assert fl.tick(ON, fa.Signals(machines=[IDLE_SIG()]), T0 + 56 * MIN).action == "down"


def test_a_queued_launch_or_unknown_counts_keeps_a_machine_alive(fl):
    fl.add("m1")
    queued = fa.MachineSignal("m1", "healthy", {"pool": "auto"}, open_runs=0, queued=1)
    unknown = fa.MachineSignal("m1", "healthy", {"pool": "auto"})
    for sig in (queued, unknown):
        fl.tick(ON, fa.Signals(machines=[sig]), T0)
        assert fl.tick(ON, fa.Signals(machines=[sig]), T0 + 120 * MIN).action == "none"
    assert fl.retired == []


def test_only_machines_the_controller_made_are_scaled_down(fl):
    fl.add("by-hand", pool="")
    sig = fa.Signals(machines=[IDLE_SIG("by-hand", pool="")])
    fl.tick(ON, sig, T0)
    assert fl.tick(ON, sig, T0 + 120 * MIN).action == "none" and fl.retired == []


def test_never_below_the_minimum(fl):
    fl.add("m1")
    keep = fa.Settings(autoscale=True, min=1)
    sig = fa.Signals(machines=[IDLE_SIG()])
    fl.tick(keep, sig, T0)
    d = fl.tick(keep, sig, T0 + 120 * MIN)
    assert d.action == "none" and "minimum of 1" in d.reason and fl.retired == []


def test_the_longest_idle_machine_goes_first_and_one_change_per_look(fl):
    fl.add("m1")
    fl.add("m2")
    fl.tick(ON, fa.Signals(machines=[IDLE_SIG("m1")]), T0)                       # m1 idle from T0
    sig = fa.Signals(machines=[IDLE_SIG("m1"), IDLE_SIG("m2")])
    fl.tick(ON, sig, T0 + 10 * MIN)                                              # m2 idle from T0+10
    d = fl.tick(ON, sig, T0 + 45 * MIN)
    assert d.machine == "m1" and fl.retired == ["m1"]


def test_a_refused_retire_is_logged_once_and_the_machine_stays(fl):
    fl.add("m1")
    fl.retire_error = fleet.FleetError("m1 is busy (unpushed work in: t12): not deleted")
    sig = fa.Signals(machines=[IDLE_SIG()])
    fl.tick(ON, sig, T0)
    for minute in (31, 36, 41):
        d = fl.tick(ON, sig, T0 + minute * MIN)
    assert d.action == "blocked-down" and "unpushed" in d.reason and fl.reg.get("m1")["state"] == "healthy"
    assert [x["action"] for x in lines(fl)] == ["blocked-down"]                  # the same stop is written once
    assert fl.ledger.last_change() is None


# ---- dry run -----------------------------------------------------------------------------------------------------------

def test_dry_run_logs_what_it_would_do_and_does_nothing(fl):
    fl.add("m1")
    fl.add("m2")
    off = fa.Settings()                                    # autoscale stays off; a dry run still looks
    sig = fa.Signals(waiting_launches=1, machines=[IDLE_SIG("m2"), BUSY_SIG()])
    fl.tick(off, fa.Signals(machines=[IDLE_SIG("m2")]), T0, dry_run=True)
    fl.tick(off, sig, T0 + 31 * MIN, dry_run=True)       # waiting_since starts here; m2 has been idle 31 min
    d = fl.tick(off, sig, T0 + 42 * MIN, dry_run=True)
    assert d.dry_run and not d.done
    assert fl.created == [] and fl.retired == []
    assert {m["name"]: m["state"] for m in fl.reg.all()} == {"m1": "healthy", "m2": "healthy"}
    got = lines(fl)
    assert got and all(x["dry_run"] == 1 for x in got)
    assert {x["action"] for x in got} <= {"up", "down", "blocked-up"} and got[0]["action"] == "down"
    assert fl.ledger.last_change() is None               # a dry run never starts the cool-down


def test_dry_run_flag_in_settings(fl):
    s = fa.Settings(dry_run=True)
    fl.tick(s, fa.Signals(), T0)
    d = fl.tick(fa.Settings(dry_run=True, min=1), fa.Signals(), T0)
    assert d.action == "up" and d.dry_run and fl.created == [] and lines(fl)[0]["dry_run"] == 1


# ---- real signals ------------------------------------------------------------------------------------------------------

def make_main_db(path: Path, threads: list[dict], messages: list[tuple[str, dict]], digest: dict | None = None):
    SqliteBoardStore(path)  # the board's real schema, the one Main's board.db has
    with closing(sqlite3.connect(path)) as con, con:
        for i, t in enumerate(threads):
            con.execute("INSERT INTO threads(id, display_id, rev, body_json) VALUES (?, ?, 1, ?)",
                        (f"t{i}", f"T{i}", json.dumps(t)))
        for i, (state, m) in enumerate(messages):
            con.execute("INSERT INTO messages(id, seq, state, body_json) VALUES (?, ?, ?, ?)",
                        (f"m{i}", i, state, json.dumps(m)))
        if digest is not None:
            con.execute("INSERT INTO kv(key, rev, value_json) VALUES ('@fed:quota_local', 1, ?)", (json.dumps(digest),))


def test_main_demand_and_quota_are_read_from_the_database(tmp_path):
    db = tmp_path / "board.db"
    make_main_db(db, [{"slotWait": {"since": "x"}}, {"slotWait": {"since": "y"}}, {"status": "working"}],
                 [("queued", {"launchRefused": "claude"}), ("queued", {}), ("done", {"launchRefused": "claude"})],
                 {"throttle_state": "red", "quota_pressure": 0.97})
    assert fa.main_demand(db) == (2, 1)
    assert fa.quota_red(db) is True
    make_main_db(tmp_path / "calm.db", [], [], {"throttle_state": "yellow", "quota_pressure": 0.8})
    assert fa.quota_red(tmp_path / "calm.db") is False
    assert fa.main_demand(tmp_path / "missing.db") == (0, 0) and fa.quota_red(tmp_path / "missing.db") is False


def test_collect_signals_reads_the_registry_health_and_main(fl, tmp_path):
    make_main_db(fl.db, [{"slotWait": {"since": "x"}}], [], {"throttle_state": "green"})
    fl.reg.put("m1", state="healthy", labels={"pool": "auto"},
               health={"ok": True, "open_runs": 3, "runs_max": 4, "load_per_core": 0.5, "queued": 1})
    fl.reg.put("gone", state="deleted")
    sig = fa.collect_signals(fl.reg, fl.db, ON, live_probe=False)
    assert (sig.waiting_launches, sig.refused_cloud_starts, sig.quota_red) == (1, 0, False)
    (m,) = sig.machines
    assert (m.name, m.open_runs, m.runs_cap, m.load_per_core, m.queued) == ("m1", 3, 4, 0.5, 1)


# ---- the effects -------------------------------------------------------------------------------------------------------

def test_retire_machine_calls_the_lifecycle_module_when_it_exists(fl, monkeypatch):
    fl.add("m1")
    calls = []
    stub = types.ModuleType(fa.LIFECYCLE_MODULE)
    stub.drain_and_delete = lambda reg, name: calls.append(name)
    monkeypatch.setitem(sys.modules, fa.LIFECYCLE_MODULE, stub)
    fa.retire_machine(fl.reg, "m1")
    assert calls == ["m1"] and fl.reg.get("m1")["state"] == "healthy"     # the lifecycle owns the state change


def test_retire_machine_falls_back_to_the_guarded_delete(fl, monkeypatch):
    fl.add("m1")
    monkeypatch.setitem(sys.modules, fa.LIFECYCLE_MODULE, None)           # import fails: not merged yet
    fa.retire_machine(fl.reg, "m1")                                       # no address: nothing to ask, so it retires
    assert fl.reg.get("m1")["state"] == "deleted"


def test_create_machine_needs_its_settings(fl):
    with pytest.raises(fleet.FleetError, match="ssh_key"):
        fa.create_machine(fl.reg, "auto-1", raw={})


# ---- the command -------------------------------------------------------------------------------------------------------

def run_cli(data: Path, *args):
    return subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "fleet.py"), "--data", str(data), *args],
                          capture_output=True, text=True, timeout=60, check=False)


def test_cli_autoscale_is_off_without_the_setting_and_dry_run_only_logs(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    reg = fleet.Registry(data / "board.db")
    reg.put("m1", state="healthy", labels={"pool": "auto"})
    off = run_cli(data, "autoscale")
    assert off.returncode == 0 and "off" in off.stdout
    dry = run_cli(data, "autoscale", "--dry-run")
    assert dry.returncode == 0 and "(dry run)" in dry.stdout
    assert reg.get("m1")["state"] == "healthy"
    with sqlite3.connect(data / "board.db") as con:
        assert con.execute("SELECT COUNT(*) FROM fleet_decisions WHERE dry_run=0").fetchone()[0] == 0


# ---- the health answer and the start -----------------------------------------------------------------------------------

@pytest.mark.skipif(sys.platform == "win32", reason="no load average on Windows")
def test_health_reports_what_the_controller_reads():
    from board import selfupdate
    h = selfupdate.health_info()
    assert h["ok"] is True
    assert isinstance(h["open_runs"], int) and h["open_runs"] >= 0
    assert isinstance(h["runs_max"], int) and h["runs_max"] > 0
    assert isinstance(h["load_per_core"], float) and h["load_per_core"] >= 0
    m = fa.machine_signal({"name": "m1", "state": "healthy", "labels": {"pool": "auto"}, "health": {}}, h)
    assert (m.open_runs, m.runs_cap, m.load_per_core) == (h["open_runs"], h["runs_max"], h["load_per_core"])
    assert m.queued == h.get("queued")


def test_health_leaves_queued_out_while_the_store_lock_is_held():
    import threading
    from board import selfupdate, store
    held, release, out = threading.Event(), threading.Event(), {}

    def hold():
        with store.lock:
            held.set()
            release.wait(30)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert held.wait(5)
    try:
        worker = threading.Thread(target=lambda: out.update(selfupdate.load_info({"local_runs_max": 6})), daemon=True)
        worker.start()
        worker.join(10)
        assert not worker.is_alive()
    finally:
        release.set()
        t.join(5)
    assert "queued" not in out and out["runs_max"] == 6 and "open_runs" in out


def threads_named_autoscale():
    import threading
    return [t for t in threading.enumerate() if t.name == "fleet-autoscale"]


def test_the_loop_does_not_start_by_default(tmp_path):
    assert fa.start_if_enabled(tmp_path, {}) is None
    assert fa.start_if_enabled(tmp_path, {"autoscale": False, "dry_run": True}) is None
    assert threads_named_autoscale() == [] and not (tmp_path / "board.db").exists()


def test_the_loop_starts_only_with_autoscale_true_and_stops(tmp_path):
    stop = fa.start_if_enabled(tmp_path, {"autoscale": True})
    try:
        assert stop is not None and len(threads_named_autoscale()) == 1
        assert (tmp_path / "board.db").exists()
    finally:
        stop.set()
        for t in threads_named_autoscale():
            t.join(10)
    assert threads_named_autoscale() == []

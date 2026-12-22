"""Drain, snapshot, delete and re-create against stand-ins (board/fleet_lifecycle.py, scripts/fleet.py).

The machine, its ssh and the registry are test_fleet.py's: real bash, git and running_threads.py in a fake machine home.
The deployment folder's scripts are stand-ins that record how they were called; the real server_lifecycle.py and
create_board_server.py also run here, against a stand-in adapter file. No provider API is called, no server exists."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from test_fleet import create, git, machine, running  # noqa: F401 - machine is a fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board import fleet, fleet_lifecycle as lc

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the stand-in machine runs the remote bash scripts")

CREATE_STAND_IN = f"#!{sys.executable}\n" + r'''
import argparse, json, os, sys
ap = argparse.ArgumentParser()
ap.add_argument("--name"); ap.add_argument("--ssh-key"); ap.add_argument("--admin-ip"); ap.add_argument("--image")
ap.add_argument("--type", default="small")
a = ap.parse_args()
with open(os.environ["CREATE_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
print(f"creating {a.name} ...")
print(f"server: {a.name} at 192.0.2.77")
'''

LIFECYCLE_STAND_IN = f"#!{sys.executable}\n" + r'''
import json, os, sys
with open(os.environ["LIFECYCLE_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
if os.environ.get("LIFECYCLE_FAIL"):
    print("provider said no", file=sys.stderr); sys.exit(1)
name = sys.argv[sys.argv.index("--name") + 1]
if sys.argv[1] == "snapshot":
    n = sum(1 for line in open(os.environ["LIFECYCLE_LOG"]) if '"snapshot"' in line)
    print(f"snapshot: img{n} of {name}")
else:
    print(f"deleted: {name}")
'''


@pytest.fixture
def fleetbox(machine, monkeypatch):  # noqa: F811
    (machine["root"] / fleet.CREATE_SCRIPT).write_text(CREATE_STAND_IN)
    script = machine["root"] / lc.LIFECYCLE_SCRIPT
    script.write_text(LIFECYCLE_STAND_IN)
    monkeypatch.setenv("LIFECYCLE_LOG", str(machine["tmp"] / "lifecycle.log"))
    machine["life"] = lc.Lifecycle(machine["reg"])
    return machine


def calls(m):
    log = m["tmp"] / "lifecycle.log"
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def decisions(m):
    path = m["tmp"] / "data" / lc.DECISIONS_FILE
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def finish_threads(m):
    def sleep(_seconds):
        with sqlite3.connect(m["data"] / "board.db") as con:
            con.execute("DELETE FROM threads")
    return sleep


def shut_down(m, name="board-2"):
    """drain, snapshot, delete: a machine retired the proper way."""
    life = m["life"]
    lc.drain(life, name)
    lc.snapshot(life, name, root=m["root"])
    return lc.delete_server(life, name, root=m["root"])


def test_drain_marks_the_machine_and_waits_until_no_thread_runs(fleetbox):
    create(fleetbox)
    fleet.provision(fleetbox["reg"], "board-2", fleetbox["first"])
    running(fleetbox, "T5")
    life = fleetbox["life"]
    marker = fleetbox["home"] / lc.DRAIN_MARKER
    first = lc.drain(life, "board-2")
    assert first == {"name": "board-2", "settled": False, "running": ["T5"]}
    assert marker.is_file() and life.drain_row("board-2")["settled_at"] == ""
    with pytest.raises(fleet.FleetError, match=r"not drained|may still run"):
        lc.snapshot(life, "board-2", root=fleetbox["root"])
    waits = []
    sleep = finish_threads(fleetbox)
    second = lc.drain(life, "board-2", wait=60, interval=5, sleep=lambda s: (waits.append(s), sleep(s))[1])
    assert second == {"name": "board-2", "settled": True, "running": []} and waits == [5]
    assert life.drain_row("board-2")["settled_at"]
    outcomes = [(d["decision"], d["outcome"]) for d in decisions(fleetbox)]
    assert outcomes == [("fleet-drain", "done"), ("fleet-drain", "waiting"), ("fleet-snapshot", "refused"),
                        ("fleet-drain", "done"), ("fleet-drain", "done")]
    lc.undrain(life, "board-2")
    assert not marker.exists() and life.drain_row("board-2") is None


def test_drain_waits_the_given_time_and_reports_what_still_runs(fleetbox):
    create(fleetbox)
    running(fleetbox, "T8")
    ticks = iter(range(0, 1000, 10))
    slept = []
    r = lc.drain(fleetbox["life"], "board-2", wait=25, interval=10, sleep=slept.append, clock=lambda: float(next(ticks)))
    assert r["settled"] is False and r["running"] == ["T8"] and slept
    with pytest.raises(fleet.FleetError, match="not in the fleet"):
        lc.drain(fleetbox["life"], "board-9")


def test_snapshot_needs_a_drain_and_no_running_thread_then_records_the_image(fleetbox):
    create(fleetbox)
    fleet.provision(fleetbox["reg"], "board-2", fleetbox["first"])
    life = fleetbox["life"]
    with pytest.raises(fleet.FleetError, match="not drained"):
        lc.snapshot(life, "board-2", root=fleetbox["root"])
    lc.drain(life, "board-2")
    running(fleetbox, "T1")      # a thread started although the marker was set
    with pytest.raises(fleet.FleetError, match=r"runs threads again \(T1\)"):
        lc.snapshot(life, "board-2", root=fleetbox["root"])
    assert calls(fleetbox) == []
    sqlite3.connect(fleetbox["data"] / "board.db").execute("DELETE FROM threads").connection.commit()
    snap = lc.snapshot(life, "board-2", root=fleetbox["root"])
    assert (snap["image"], snap["pinned_commit"]) == ("img1", fleetbox["first"])
    assert calls(fleetbox)[0][:3] == ["snapshot", "--name", "board-2"]
    assert life.latest_snapshot("board-2")["image"] == "img1"


def test_delete_refuses_until_drained_snapshotted_idle_and_pushed(fleetbox):
    create(fleetbox)
    life, root = fleetbox["life"], fleetbox["root"]
    with pytest.raises(fleet.FleetError, match="not drained"):
        lc.delete_server(life, "board-2", root=root)
    lc.drain(life, "board-2")
    with pytest.raises(fleet.FleetError, match="no snapshot taken since its drain"):
        lc.delete_server(life, "board-2", root=root)
    lc.snapshot(life, "board-2", root=root)
    running(fleetbox, "T123")
    with pytest.raises(fleet.FleetError, match=r"busy \(running threads: T123\)"):
        lc.delete_server(life, "board-2", root=root)
    with pytest.raises(fleet.FleetError, match="busy"):
        lc.delete_server(life, "board-2", root=root, without_snapshot=True)    # the override never covers a busy machine
    sqlite3.connect(fleetbox["data"] / "board.db").execute("DELETE FROM threads").connection.commit()
    work = fleetbox["home"] / "work/project"
    work.mkdir(parents=True)
    git(work, "init", "-q")
    (work / "a.txt").write_text("a")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "local only")
    with pytest.raises(fleet.FleetError, match="unpushed work in: project"):
        lc.delete_server(life, "board-2", root=root)
    (fleetbox["home"] / "board/notes.txt").write_text("uncommitted")
    with pytest.raises(fleet.FleetError, match=r"unpushed work in: .*board"):
        lc.delete_server(life, "board-2", root=root, without_snapshot=True)
    assert [c[0] for c in calls(fleetbox)] == ["snapshot"]          # the provider was never asked to delete
    assert fleetbox["reg"].get("board-2")["state"] == "created"
    refused = [d for d in decisions(fleetbox) if d["decision"] == "fleet-delete"]
    assert len(refused) == 6 and {d["outcome"] for d in refused} == {"refused"}


def test_delete_of_an_unreadable_machine_is_refused(fleetbox, monkeypatch):
    create(fleetbox)
    lc.drain(fleetbox["life"], "board-2")
    lc.snapshot(fleetbox["life"], "board-2", root=fleetbox["root"])
    monkeypatch.setenv("SSH_DOWN", "1")
    with pytest.raises(fleet.FleetError, match="refusing to delete"):
        lc.delete_server(fleetbox["life"], "board-2", root=fleetbox["root"])
    assert [c[0] for c in calls(fleetbox)] == ["snapshot"]


def test_an_old_snapshot_does_not_cover_a_later_drain(fleetbox, monkeypatch):
    create(fleetbox)
    life, root = fleetbox["life"], fleetbox["root"]
    lc.drain(life, "board-2")
    lc.snapshot(life, "board-2", root=root)
    lc.undrain(life, "board-2")
    monkeypatch.setattr(fleet, "_now", lambda: "2999-01-01T00:00:00Z")      # the second drain is later than the snapshot
    lc.drain(life, "board-2")
    with pytest.raises(fleet.FleetError, match="no snapshot taken since its drain"):
        lc.delete_server(life, "board-2", root=root)


def test_delete_server_calls_the_provider_once_and_retires_the_machine(fleetbox):
    create(fleetbox)
    done = shut_down(fleetbox)
    assert done["state"] == "deleted" and fleetbox["reg"].all() == []
    assert [c[0] for c in calls(fleetbox)] == ["snapshot", "delete"] and calls(fleetbox)[1] == ["delete", "--name", "board-2"]
    assert fleetbox["life"].drain_row("board-2") is None


def test_a_failing_provider_leaves_the_machine_in_the_fleet(fleetbox, monkeypatch):
    create(fleetbox)
    life, root = fleetbox["life"], fleetbox["root"]
    lc.drain(life, "board-2")
    monkeypatch.setenv("LIFECYCLE_FAIL", "1")
    with pytest.raises(fleet.FleetError, match="lifecycle script failed"):
        lc.snapshot(life, "board-2", root=root)
    assert life.latest_snapshot("board-2") is None
    monkeypatch.delenv("LIFECYCLE_FAIL")
    lc.snapshot(life, "board-2", root=root)
    monkeypatch.setenv("LIFECYCLE_FAIL", "1")
    with pytest.raises(fleet.FleetError, match="lifecycle script failed"):
        lc.delete_server(life, "board-2", root=root)
    assert fleetbox["reg"].get("board-2")["state"] == "created" and life.drain_row("board-2")
    (root / lc.LIFECYCLE_SCRIPT).unlink()
    with pytest.raises(fleet.FleetError, match="no lifecycle script"):
        lc.snapshot(life, "board-2", root=root)


def test_recreate_starts_from_the_latest_snapshot_and_keeps_name_labels_and_pin(fleetbox):
    create(fleetbox, tailnet_host="board-2.example.ts.net", labels={"role": "worker"})
    fleet.provision(fleetbox["reg"], "board-2", fleetbox["first"])
    life, root = fleetbox["life"], fleetbox["root"]
    with pytest.raises(fleet.FleetError, match="still in the fleet"):
        lc.recreate(life, "board-2", ssh_key="/keys/id.pub", admin_ip="203.0.113.7", root=root)
    shut_down(fleetbox)
    lc.recreate(life, "board-2", ssh_key="/keys/id.pub", admin_ip="203.0.113.7", extra=["--type", "small"], root=root)
    # the second round: a newer snapshot wins
    lc.drain(life, "board-2")
    lc.snapshot(life, "board-2", root=root)
    lc.delete_server(life, "board-2", root=root)
    new = lc.recreate(life, "board-2", ssh_key="/keys/id.pub", admin_ip="203.0.113.7", root=root)
    created = [json.loads(x) for x in (fleetbox["tmp"] / "create.log").read_text().splitlines()]
    assert created[-1][-2:] == ["--image", "img2"] and created[1][-2:] == ["--image", "img1"] and "--image" not in created[0]
    assert (new["state"], new["pinned_commit"], new["tailnet_host"], new["labels"]) == (
        "provisioned", fleetbox["first"], "board-2.example.ts.net", {"role": "worker"})
    assert fleetbox["reg"].get("board-2")["address"] == "192.0.2.77"
    with pytest.raises(fleet.FleetError, match="never in the fleet"):
        lc.recreate(life, "board-7", ssh_key="/k", admin_ip="203.0.113.7", root=root)


def test_recreate_needs_a_snapshot(fleetbox):
    create(fleetbox)
    fleetbox["reg"].put("board-2", state="deleted")      # retired the old way: no snapshot exists
    with pytest.raises(fleet.FleetError, match="no snapshot to start from"):
        lc.recreate(fleetbox["life"], "board-2", ssh_key="/k", admin_ip="203.0.113.7", root=fleetbox["root"])


def test_every_step_writes_a_decision_line_without_addresses(fleetbox):
    create(fleetbox)
    life, root = fleetbox["life"], fleetbox["root"]
    with pytest.raises(fleet.FleetError):
        lc.snapshot(life, "board-2", root=root)
    shut_down(fleetbox)
    lc.recreate(life, "board-2", ssh_key="/keys/id.pub", admin_ip="203.0.113.7", root=root)
    lines = decisions(fleetbox)
    assert [(d["decision"], d["outcome"]) for d in lines] == [
        ("fleet-snapshot", "refused"), ("fleet-drain", "done"), ("fleet-drain", "done"), ("fleet-snapshot", "done"),
        ("fleet-delete", "done"), ("fleet-recreate", "done")]
    assert all(d["source"] == "fleet" and d["machine"] == "board-2" and d["at"] for d in lines)
    text = (fleetbox["tmp"] / "data" / lc.DECISIONS_FILE).read_text()
    assert "192.0.2" not in text and "203.0.113" not in text


def test_the_command_line_runs_the_whole_cycle_and_refuses_a_busy_delete(fleetbox):
    create(fleetbox, labels={"role": "worker"})
    fleet.provision(fleetbox["reg"], "board-2", fleetbox["first"])
    env = dict(os.environ, BOARD_DATA=str(fleetbox["tmp"] / "data"))

    def run(*args):
        return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/fleet.py"), "--root", str(fleetbox["root"]), *args],
                              env=env, capture_output=True, text=True)
    running(fleetbox, "T9")
    busy = run("drain", "board-2")
    assert busy.returncode == 1 and "still running: T9" in busy.stdout
    assert "may still run" in run("delete", "board-2", "--server").stderr
    assert run("snapshot", "board-2").returncode == 1
    assert "goes with --server" in run("delete", "board-2", "--without-snapshot").stderr
    finish_threads(fleetbox)(0)
    assert run("drain", "board-2", "--wait", "5").returncode == 0
    assert "no snapshot taken since its drain" in run("delete", "board-2", "--server").stderr
    assert "snapshot img1 taken" in run("snapshot", "board-2").stdout
    running(fleetbox, "T10")
    assert "running threads: T10" in run("delete", "board-2", "--server").stderr
    finish_threads(fleetbox)(0)
    gone = run("delete", "board-2", "--server")
    assert gone.returncode == 0 and "server deleted" in gone.stdout
    assert json.loads(run("status", "--json").stdout) == []
    again = run("recreate", "board-2", "--ssh-key", "/keys/id.pub", "--admin-ip", "203.0.113.7")
    assert again.returncode == 0 and "latest snapshot" in again.stdout
    shown = json.loads(run("status", "--json").stdout)
    assert [(v["name"], v["state"], v["pinned"]) for v in shown] == [("board-2", "provisioned", fleetbox["first"][:7])]
    assert [c[0] for c in calls(fleetbox)] == ["snapshot", "delete"]
    undone = run("undrain", "board-2")
    assert undone.returncode == 0 and not (fleetbox["home"] / lc.DRAIN_MARKER).exists()


FAKE_PROVIDER = '''
import json, os
SIGN_IN_HINT = "sign in"
DEFAULT_SIZE = "small"
DEFAULT_LOCATIONS = "zone1"
def _log(*a):
    with open(os.environ["PROVIDER_LOG"], "a") as f:
        f.write(json.dumps(a) + "\\n")
def credentials_ready(): return True
def server_exists(name): return name in os.environ.get("EXISTING", "").split(",")
def snapshot_server(name, description):
    if not server_exists(name): raise RuntimeError("no server named " + name)
    _log("snapshot", name, description); return "4711"
def delete_server(name):
    _log("delete", name); return server_exists(name)
def ensure_ssh_key(pub, label): return "key"
def ensure_firewall(name, rules): return 7
def create_server(name, size, location, ssh_key, firewall, user_data, image=None): _log("create", name, image)
def firewall_applied(name, firewall_id): return True
def server_ip(name): return "192.0.2.50"
'''


def test_the_real_deployment_scripts_pass_the_snapshot_through_the_adapter(tmp_path):
    folder = tmp_path / "vps"
    folder.mkdir()
    for script in ("server_lifecycle.py", "create_board_server.py"):
        (folder / script).write_text((ROOT / "deploy/vps" / script).read_text())
    (folder / "fakeprov.py").write_text(FAKE_PROVIDER)
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAA test\n")
    env = dict(os.environ, BOARD_VPS_PROVIDER="fakeprov", PROVIDER_LOG=str(tmp_path / "p.log"), EXISTING="board-2")

    def run(script, *args):
        return subprocess.run([sys.executable, "-I", str(folder / script), *args], env=env, capture_output=True, text=True)
    snap = run("server_lifecycle.py", "snapshot", "--name", "board-2")
    assert snap.returncode == 0 and snap.stdout.strip() == "snapshot: 4711 of board-2"
    assert run("server_lifecycle.py", "snapshot", "--name", "board-3").returncode == 1
    assert run("server_lifecycle.py", "delete", "--name", "board-2").stdout.strip() == "deleted: board-2"
    assert "no such server" in run("server_lifecycle.py", "delete", "--name", "board-3").stdout
    assert run("server_lifecycle.py", "delete", "--name", "Bad Name").returncode == 2
    made = run("create_board_server.py", "--name", "board-4", "--ssh-key", str(key), "--admin-ip", "8.8.8.8",
               "--image", "4711")
    assert made.returncode == 0 and "server: board-4 at 192.0.2.50" in made.stdout
    logged = [json.loads(x) for x in (tmp_path / "p.log").read_text().splitlines()]
    assert ["create", "board-4", "4711"] in logged and ["delete", "board-2"] in logged


FAKE_PROVIDER_CLI = f"#!{sys.executable}\n" + r'''
import json, os, sys
args = sys.argv[1:]
path = os.environ["FAKE_PROVIDER_STATE"]
state = json.load(open(path)) if os.path.exists(path) else {"servers": [], "images": [], "next": 100, "log": []}
state["log"].append(args)
want_json = args[-2:] == ["-o", "json"]
if want_json:
    args = args[:-2]
def save():
    json.dump(state, open(path, "w"))
def out(value):
    save(); print(json.dumps(value)); sys.exit(0)
def flag(name):
    return args[args.index(name) + 1] if name in args else None
def fail(text):
    save(); print(text, file=sys.stderr); sys.exit(1)
cmd = " ".join(args[:2]) if args[0] in ("server", "image", "ssh-key", "firewall", "context") else args[0]
if cmd == "context active":
    save(); print("fake")
elif cmd == "server list":
    sel = dict(x.split("=", 1) for x in flag("--selector").split(",")) if flag("--selector") else {}
    out([s for s in state["servers"] if all(s.get("labels", {}).get(k) == v for k, v in sel.items())])
elif cmd == "server create-image":
    server = next((s for s in state["servers"] if s["name"] == args[-1]), None)
    if not server: fail("server not found")
    labels = dict(a.split("=", 1) for a in [args[i + 1] for i, x in enumerate(args) if x == "--label"])
    state["next"] += 1
    state["images"].append({"id": state["next"], "labels": labels, "server": server["id"]})
    save(); print("quiet" if os.environ.get("FAKE_IMAGE_TEXT") == "quiet" else f"Image {state['next']} created from server {server['id']}")
elif cmd == "image list":
    sel = flag("--selector"); k, v = sel.split("=", 1)
    out([i for i in state["images"] if i["labels"].get(k) == v])
elif cmd == "server delete":
    before = len(state["servers"])
    state["servers"] = [s for s in state["servers"] if s["name"] != args[2]]
    if len(state["servers"]) == before: fail("server not found")
    save(); print("Server deleted")
elif cmd == "server create":
    image = flag("--image")
    if image != "ubuntu-24.04" and not any(str(i["id"]) == image for i in state["images"]): fail("image not found: " + image)
    state["next"] += 1
    labels = dict(a.split("=", 1) for a in [args[i + 1] for i, x in enumerate(args) if x == "--label"])
    state["servers"].append({"name": flag("--name"), "id": state["next"], "image": image, "labels": labels,
                             "ip": f"192.0.2.{state['next'] % 200}"})
    save(); print("Server created")
elif cmd == "server describe":
    out({"public_net": {"firewalls": [{"id": 7, "status": "applied"}]}})
elif cmd == "server ip":
    save(); print(next(s["ip"] for s in state["servers"] if s["name"] == args[2]))
elif cmd == "ssh-key list": out([])
elif cmd == "firewall list": out([])
elif cmd == "firewall describe": out({"id": 7})
else:
    save(); print("ok")
'''


@pytest.mark.parametrize("image_text", ["normal", "quiet"])
def test_the_whole_cycle_through_the_real_adapter_and_scripts_against_a_fake_provider_cli(fleetbox, monkeypatch, image_text):
    """scripts/fleet.py -> the real server_lifecycle.py and create_board_server.py -> the real adapter file -> a fake
    provider CLI (the executable the adapter is pointed at), which keeps a server list and images in a file."""
    root = fleetbox["root"]
    import importlib.util
    adapter_file = next(f for f in sorted((ROOT / "deploy/vps").glob("*.py")) if "\nCLI = " in f.read_text())
    spec = importlib.util.spec_from_file_location("adapter_constants", adapter_file)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    for script in ("server_lifecycle.py", "create_board_server.py", adapter_file.name):
        (root / "deploy/vps" / script).write_text((ROOT / "deploy/vps" / script).read_text())
    cli = fleetbox["tmp"] / "provider-cli"
    cli.write_text(FAKE_PROVIDER_CLI)
    cli.chmod(0o755)
    state = fleetbox["tmp"] / "provider-state.json"
    pub = fleetbox["tmp"] / "id.pub"
    pub.write_text("ssh-ed25519 AAAA test\n")
    state.write_text(json.dumps({"servers": [], "images": [], "next": 100, "log": []}))
    for key, value in {adapter.CLI_PATH_ENV: cli, "FAKE_PROVIDER_STATE": state, adapter.TOKEN_ENV: "not-a-real-token",
                       "FAKE_IMAGE_TEXT": image_text}.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("BOARD_VPS_PROVIDER", adapter_file.stem)
    env = dict(os.environ, BOARD_DATA=str(fleetbox["tmp"] / "data"))
    fleet.create(fleetbox["reg"], "board-2", ssh_key=str(pub), admin_ip="8.8.8.8", labels={"role": "worker"}, root=root)
    assert [s["name"] for s in json.loads(state.read_text())["servers"]] == ["board-2"]
    fleet.provision(fleetbox["reg"], "board-2", fleetbox["first"])

    def run(*args):
        return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/fleet.py"), "--root", str(root), *args], env=env,
                              capture_output=True, text=True)
    def hc_state():
        return json.loads(state.read_text())
    assert run("drain", "board-2").returncode == 0
    snap = run("snapshot", "board-2")
    image = str(hc_state()["images"][0]["id"])
    assert snap.returncode == 0 and f"snapshot {image} taken" in snap.stdout, snap.stderr
    assert hc_state()["images"][0]["labels"]["snapshot-of"] == "board-2"
    gone = run("delete", "board-2", "--server")
    assert gone.returncode == 0, gone.stderr
    assert hc_state()["servers"] == []
    back = run("recreate", "board-2", "--ssh-key", str(pub), "--admin-ip", "8.8.8.8")
    assert back.returncode == 0, back.stderr
    assert [(s["name"], s["image"]) for s in hc_state()["servers"]] == [("board-2", image)]
    shown = json.loads(run("status", "--json").stdout)
    assert [(v["state"], v["pinned"]) for v in shown] == [("provisioned", fleetbox["first"][:7])]


def test_the_adapter_never_snapshots_or_deletes_a_server_without_the_board_labels(tmp_path, monkeypatch):
    """A server of the same name that the board's deployment did not make (missing managed-by=board-deploy or role=board)
    is refused by the real adapter file before any snapshot or delete reaches the provider CLI."""
    import importlib.util
    adapter_file = next(f for f in sorted((ROOT / "deploy/vps").glob("*.py")) if "\nCLI = " in f.read_text())
    spec = importlib.util.spec_from_file_location("adapter_under_test", adapter_file)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    cli = tmp_path / "provider-cli"
    cli.write_text(FAKE_PROVIDER_CLI)
    cli.chmod(0o755)
    state = tmp_path / "provider-state.json"
    servers = [{"name": "db-1", "id": 1, "image": "ubuntu-24.04", "labels": {}},
               {"name": "half-1", "id": 2, "image": "ubuntu-24.04", "labels": {"managed-by": "board-deploy"}},
               {"name": "role-1", "id": 3, "image": "ubuntu-24.04", "labels": {"role": "board"}},
               {"name": "board-2", "id": 4, "image": "ubuntu-24.04",
                "labels": {"role": "board", "managed-by": "board-deploy"}}]
    state.write_text(json.dumps({"servers": servers, "images": [], "next": 100, "log": []}))
    monkeypatch.setenv(adapter.CLI_PATH_ENV, str(cli))
    monkeypatch.setenv("FAKE_PROVIDER_STATE", str(state))
    for name in ("db-1", "half-1", "role-1"):
        with pytest.raises(RuntimeError, match="lacks the labels"):
            adapter.snapshot_server(name, "x")
        with pytest.raises(RuntimeError, match="lacks the labels"):
            adapter.delete_server(name)
    after = json.loads(state.read_text())
    assert [s["name"] for s in after["servers"]] == ["db-1", "half-1", "role-1", "board-2"] and after["images"] == []
    assert not [a for a in after["log"] if a[:2] in (["server", "delete"], ["server", "create-image"])]
    assert adapter.snapshot_server("board-2", "x") == "101"
    assert adapter.delete_server("board-2") is True
    assert [s["name"] for s in json.loads(state.read_text())["servers"]] == ["db-1", "half-1", "role-1"]


def test_drain_and_delete_is_what_the_scaling_rules_call_and_refuses_a_busy_machine(fleetbox):
    create(fleetbox)
    reg, root = fleetbox["reg"], fleetbox["root"]
    running(fleetbox, "T3")
    with pytest.raises(fleet.FleetError, match=r"busy \(running threads: T3\)"):
        lc.drain_and_delete(reg, "board-2", root=root)
    assert not (fleetbox["home"] / lc.DRAIN_MARKER).exists() and calls(fleetbox) == []      # taken off again, nothing deleted
    sqlite3.connect(fleetbox["data"] / "board.db").execute("DELETE FROM threads").connection.commit()
    work = fleetbox["home"] / "work/project"
    work.mkdir(parents=True)
    git(work, "init", "-q")
    (work / "a.txt").write_text("a")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "local only")
    with pytest.raises(fleet.FleetError, match="unpushed work in: project"):
        lc.drain_and_delete(reg, "board-2", root=root)
    assert calls(fleetbox) == [] and reg.get("board-2")["state"] == "created"
    import shutil
    shutil.rmtree(fleetbox["home"] / "work")
    assert lc.drain_and_delete(reg, "board-2", root=root)["state"] == "deleted"
    assert [c[0] for c in calls(fleetbox)] == ["delete"]


@pytest.mark.parametrize("script", ["server_lifecycle.py", "create_board_server.py"])
def test_the_deployment_scripts_name_no_default_provider(script, tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "BOARD_VPS_PROVIDER"}
    done = subprocess.run([sys.executable, "-I", str(ROOT / "deploy/vps" / script), *(["delete", "--name", "x"] if script.startswith("server") else ["--ssh-key", "k"])],
                          env=env, capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode != 0 and "BOARD_VPS_PROVIDER is not set" in done.stderr

"""The hand-driven fleet tool against stand-ins: a create script in a throwaway deploy/vps folder, an `ssh` that runs
the remote script in a local fake machine home (real bash, git and the board's running_threads.py), and a real HTTP
server for /api/health. No provider API, no real server."""
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board import fleet
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the stand-in machine runs the remote bash scripts")

CREATE_STAND_IN = f"#!{sys.executable}\n" + r'''
import argparse, json, os, sys
ap = argparse.ArgumentParser()
ap.add_argument("--name"); ap.add_argument("--ssh-key"); ap.add_argument("--admin-ip")
ap.add_argument("--type", default="small"); ap.add_argument("--location", default="zone7")
a = ap.parse_args()
with open(os.environ["CREATE_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
if os.environ.get("CREATE_FAIL"):
    print("could not create", file=sys.stderr); sys.exit(1)
print(f"creating {a.name} ({a.type} in {a.location}) ...")
print(f"server: {a.name} at 192.0.2.10")
'''

SSH_STAND_IN = f"#!{sys.executable}\n" + r'''
import os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["SSH_LOG"], "a") as log:
    log.write(" ".join(args[:5]) + "\n")
assert args[:4] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"], args
if os.environ.get("SSH_DOWN"):
    print("ssh: connect to host: Connection refused", file=sys.stderr); sys.exit(255)
env = dict(os.environ, PATH=os.environ["SHIMS"] + os.pathsep + os.environ["PATH"])
sys.exit(subprocess.run(["bash", "-c", args[-1]], env=env).returncode)
'''

# sudo -u board -H CMD...: run CMD as the machine's board user, here the fake home
SUDO_SHIM = '#!/bin/bash\nwhile [ "$1" != "-H" ]; do shift; done; shift\nexport HOME="$FAKE_HOME" BASH_ENV="$SHIMS/bash-env"\ncd "$HOME"\nexec "$@"\n'
LOG_SHIM = '#!/bin/bash\necho "$(basename "$0") $*" >> "$SSH_LOG"\n'


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A repository root with the stand-in create script, an origin repository, and a machine's board home."""
    root = tmp_path / "repo"
    (root / "deploy/vps").mkdir(parents=True)
    (root / fleet.CREATE_SCRIPT).write_text(CREATE_STAND_IN)

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/running_threads.py", origin / "scripts/running_threads.py")
    (origin / ".gitignore").write_text(".venv\n")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "one")
    first = git(origin, "rev-parse", "HEAD")
    (origin / "two.txt").write_text("2")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "two")
    second = git(origin, "rev-parse", "HEAD")

    home = tmp_path / "home"
    home.mkdir()
    git(home, "clone", "-q", str(origin), "board")
    (home / "board/.venv/bin").mkdir(parents=True)
    os.symlink(sys.executable, home / "board/.venv/bin/python")
    data = home / "board-data"
    data.mkdir()
    with sqlite3.connect(data / "board.db") as con:
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, display_id TEXT, body_json TEXT)")
        con.execute("CREATE TABLE permissions (id TEXT, thread_id TEXT, state TEXT, body_json TEXT)")

    shims = tmp_path / "shims"
    shims.mkdir()
    # A login shell can reset PATH in /etc/profile before running the remote command.
    (shims / "bash-env").write_text('export PATH="$SHIMS:$PATH"\n')
    for name, body in (("sudo", SUDO_SHIM), ("systemctl", LOG_SHIM), ("uv", LOG_SHIM)):
        (shims / name).write_text(body)
        (shims / name).chmod(0o755)
    ssh = tmp_path / "ssh"
    ssh.write_text(SSH_STAND_IN)
    ssh.chmod(0o755)
    for key, value in {"BOARD_FLEET_SSH": ssh, "SHIMS": shims, "FAKE_HOME": home, "SSH_LOG": tmp_path / "ssh.log",
                       "CREATE_LOG": tmp_path / "create.log"}.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("BOARD_FLEET_HIDDEN_WORDS", raising=False)
    reg = fleet.Registry(tmp_path / "data/board.db")
    return {"root": root, "reg": reg, "home": home, "data": data, "first": first, "second": second, "tmp": tmp_path}


def create(m, name="board-2", **kw):
    return fleet.create(m["reg"], name, ssh_key="/keys/id.pub", admin_ip="203.0.113.7", root=m["root"], **kw)


def running(m, code="T123"):
    with sqlite3.connect(m["data"] / "board.db") as con:
        con.execute("INSERT INTO threads VALUES (?, ?, ?)", ("uuid-" + code, code, json.dumps({"run": "running"})))


class Health(http.server.BaseHTTPRequestHandler):
    answer: ClassVar[dict] = {}

    def do_GET(self):
        body = json.dumps(self.answer if self.path == fleet.HEALTH_PATH else {"ok": False}).encode()
        self.send_response(200 if self.path == fleet.HEALTH_PATH else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def health_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_migration_adds_the_fleet_table_once_next_to_the_board_tables(tmp_path):
    from board.db import SqliteBoardStore
    db = tmp_path / "board.db"
    SqliteBoardStore(db)
    fleet.Registry(db)
    fleet.Registry(db)
    SqliteBoardStore(db)
    with sqlite3.connect(db) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cols = {r[1] for r in con.execute("PRAGMA table_info(fleet_machines)")}
    assert {"threads", "runs", "fleet_machines"} <= tables
    assert {"name", "state", "address", "tailnet_host", "labels_json", "pinned_commit", "health_json"} <= cols


def test_create_runs_the_create_script_through_the_constant_path_and_registers_the_machine(machine):
    assert fleet.CREATE_SCRIPT == "deploy/vps/create_board_server.py"
    m = create(machine, tailnet_host="board-2.example.ts.net", labels={"role": "worker"},
               extra=["--type", "small", "--location", "zone7"])
    assert (m["state"], m["address"], m["tailnet_host"]) == ("created", "192.0.2.10", "board-2.example.ts.net")
    calls = [json.loads(line) for line in (machine["tmp"] / "create.log").read_text().splitlines()]
    assert calls == [["--name", "board-2", "--ssh-key", "/keys/id.pub", "--admin-ip", "203.0.113.7",
                      "--type", "small", "--location", "zone7"]]
    with pytest.raises(fleet.FleetError, match="already in the fleet"):
        create(machine)


def test_create_reports_a_failed_or_missing_create_script(machine, monkeypatch):
    monkeypatch.setenv("CREATE_FAIL", "1")
    with pytest.raises(fleet.FleetError, match="create script failed"):
        create(machine)
    assert machine["reg"].get("board-2") is None
    (machine["root"] / fleet.CREATE_SCRIPT).unlink()
    with pytest.raises(fleet.FleetError, match="no create script at deploy/vps/"):
        create(machine)


def test_labels_keep_no_hosting_company_or_location(machine, monkeypatch):
    monkeypatch.setenv("BOARD_FLEET_HIDDEN_WORDS", "acmecloud")
    m = create(machine, labels={"role": "worker", "pool": "acmecloud-fast", "tier": "zone7", "purpose": "fsx3",
                                "location": "anywhere", "provider": "someone"},
               extra=["--location", "zone7"])
    # acmecloud: an owner's hidden word; zone7: what the create call was told; fsx3: shaped like a site code
    assert m["labels"] == {"role": "worker"}
    leaked = {"role": "worker", "pool": "acmecloud", "tier": "eu-west-2"}
    machine["reg"].put("board-2", labels=leaked)
    assert fleet.view(machine["reg"].get("board-2"))["labels"] == {"role": "worker"}
    assert "address" not in fleet.view(m) and "192.0.2.10" not in json.dumps(fleet.view(m))


def test_provision_pins_the_board_checkout_to_one_commit_and_restarts_it(machine):
    create(machine)
    with pytest.raises(fleet.FleetError, match="full 40-character commit"):
        fleet.provision(machine["reg"], "board-2", machine["first"][:7])
    m = fleet.provision(machine["reg"], "board-2", machine["first"])
    assert (m["state"], m["pinned_commit"]) == ("provisioned", machine["first"])
    assert git(machine["home"] / "board", "rev-parse", "HEAD") == machine["first"]
    log = (machine["tmp"] / "ssh.log").read_text()
    assert "root@192.0.2.10" in log and "uv sync --no-dev -q" in log and "systemctl restart board" in log
    with pytest.raises(fleet.FleetError, match="provision of board-2 failed"):
        fleet.provision(machine["reg"], "board-2", "0" * 40)
    assert machine["reg"].get("board-2")["pinned_commit"] == machine["first"]


def test_health_reads_the_tailnet_health_and_compares_it_with_the_pin(machine, health_server):
    host = f"http://127.0.0.1:{health_server.server_port}"
    create(machine, tailnet_host=host)
    assert fleet.health_url(machine["reg"].get("board-2")) == host + "/api/health"
    assert fleet.health_url({"name": "board-3", "tailnet_host": ""}) == "https://board-3/api/health"
    fleet.provision(machine["reg"], "board-2", machine["first"])
    Health.answer = {"ok": True, "running": machine["first"][:7], "branch": "", "dataDir": "board-data"}
    m = fleet.health(machine["reg"], "board-2")
    assert m["state"] == "healthy" and m["checked_at"]
    assert fleet.view(m)["onPin"] is True and "dataDir" not in m["health"]
    Health.answer = {"ok": True, "running": machine["second"][:7]}
    assert fleet.health(machine["reg"], "board-2")["state"] == "unhealthy"
    health_server.shutdown()
    health_server.server_close()
    m = fleet.health(machine["reg"], "board-2", timeout=2)
    assert m["state"] == "unhealthy" and m["health"]["ok"] is False


def test_delete_refuses_a_machine_with_running_threads(machine):
    create(machine)
    running(machine, "T123")
    with pytest.raises(fleet.FleetError, match=r"busy \(running threads: T123\)"):
        fleet.delete(machine["reg"], "board-2")
    assert machine["reg"].get("board-2")["state"] == "created"


def test_delete_refuses_a_machine_with_unpushed_work(machine):
    create(machine)
    work = machine["home"] / "work/project"
    work.mkdir(parents=True)
    git(work, "init", "-q")
    (work / "a.txt").write_text("a")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "local only")
    with pytest.raises(fleet.FleetError, match="unpushed work in: project"):
        fleet.delete(machine["reg"], "board-2")
    shutil.rmtree(machine["home"] / "work")
    (machine["home"] / "board/notes.txt").write_text("uncommitted")
    with pytest.raises(fleet.FleetError, match="unpushed work in: board"):
        fleet.delete(machine["reg"], "board-2")


def test_delete_refuses_when_it_cannot_see_the_machine_and_retires_an_idle_one(machine, monkeypatch):
    create(machine)
    monkeypatch.setenv("SSH_DOWN", "1")
    with pytest.raises(fleet.FleetError, match="refusing to delete"):
        fleet.delete(machine["reg"], "board-2")
    monkeypatch.delenv("SSH_DOWN")
    fleet.provision(machine["reg"], "board-2", machine["first"])
    with sqlite3.connect(machine["data"] / "board.db") as con:   # a thread whose run waits on a card is not running
        con.execute("INSERT INTO threads VALUES ('u1', 'T7', ?)", (json.dumps({"run": "running"}),))
        con.execute("INSERT INTO permissions VALUES ('p1', 'u1', 'waiting', '{}')")
    assert fleet.delete(machine["reg"], "board-2")["state"] == "deleted"
    assert machine["reg"].all() == [] and len(machine["reg"].all(include_deleted=True)) == 1
    create(machine)   # the name can be used again
    assert machine["reg"].get("board-2")["state"] == "created"


def test_the_command_line_shows_status_and_exits_one_on_a_busy_delete(machine):
    create(machine, labels={"role": "worker"})
    running(machine, "T9")
    env = dict(os.environ, BOARD_DATA=str(machine["tmp"] / "data"))
    status = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/fleet.py"), "status", "--json"],
                            env=env, capture_output=True, text=True, check=True)
    assert json.loads(status.stdout) == [{"name": "board-2", "state": "created", "labels": {"role": "worker"},
                                          "pinned": "", "running": "", "onPin": False, "checkedAt": ""}]
    refused = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/fleet.py"), "delete", "board-2"],
                             env=env, capture_output=True, text=True)
    assert refused.returncode == 1 and "running threads: T9" in refused.stderr


def test_delete_finds_unpushed_work_in_a_clone_nested_six_folders_deep(machine):
    create(machine)
    work = machine["home"] / "work/a/b/c/d/e/project"      # its .git is 8 levels below the home
    work.mkdir(parents=True)
    git(work, "init", "-q")
    (work / "a.txt").write_text("a")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "local only")
    with pytest.raises(fleet.FleetError, match="unpushed work in: project"):
        fleet.delete(machine["reg"], "board-2")

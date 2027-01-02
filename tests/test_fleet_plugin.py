"""The fleet plugin: federation and VPS fleet provisioning behind one lazy boundary (board/plugins_builtin/fleet_plugin.py).

Real behaviour only: a fresh interpreter shows that importing and wiring the whole board loads no federation or fleet
code; the production FederationRuntime is started from a real settings file with real 0600 runtime keys and its
/remote/v1/health listener answers over loopback HTTP; the autoscale daemon thread starts and stops; and many threads
start, stop and read the runtime at once without an error or a leaked listener.
"""
from __future__ import annotations

import ast
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

_TMP_BOARD_DATA = Path(tempfile.mkdtemp(prefix="board-fleet-plugin-test-"))
os.environ["BOARD_DATA"] = str(_TMP_BOARD_DATA)
for _mod in [k for k in sys.modules if k == "board" or k.startswith("board.")]:
    del sys.modules[_mod]
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board import config, plugins, store
from board.federation_crypto import generate_keypair
from board.plugins_builtin import fleet_plugin

BOARD = ROOT / "board"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _wait(fn, timeout=15.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(step)
    return bool(fn())


@pytest.fixture()
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    monkeypatch.setattr(store, "background", False)
    store.board_store().write_state(store.state)

    def settings(data):
        (tmp_path / "settings.json").write_text(json.dumps(data), encoding="utf-8")
    try:
        yield tmp_path, settings
    finally:
        fleet_plugin.stop_runtime()


def _node_settings(data: Path, settings) -> int:
    """This board as a federation node with its signed /remote/v1/* listener on a free loopback port."""
    port = _free_port()
    _, priv, _ = generate_keypair(issuer="node-a")
    settings({"federation": {"mode": "node", "board_id": "node-a", "remote_port": port}})
    (data / "runtime").mkdir(exist_ok=True)
    (data / "runtime" / "federation-keys.json").write_text(json.dumps({"node_private_key_b64": priv}), encoding="utf-8")
    return port


def test_keyhole_resolves_a_secret_without_importing_fleet(tmp_path):
    script = """
import os, sys
from board import keyhole
resolver = keyhole.SecretResolver()
assert resolver.resolve('env://TEST_VALUE').reveal() == os.environ['TEST_VALUE']
loaded = sorted(m for m in sys.modules if m.startswith(('board.fleet', 'board.federation', 'board.plugins.builtin.fleet')))
assert not loaded, loaded
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(tmp_path / "settings.json"), TEST_VALUE="sample")
    result = subprocess.run([sys.executable, "-I", "-c", script], cwd=ROOT, env=env, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_the_board_loads_no_fleet_code_until_it_is_used(tmp_path):
    """Import the app, the page, settings and the plugin host, register and list every built-in plugin, read the fleet
    card and the settings sheet: none of the fleet modules is loaded."""
    script = (
        "import sys, json\n"
        "from board import app, web, runsettings, plugins\n"
        "from board.plugins.core.orchestration import supervisor\n"
        "from board.plugins_builtin import fleet_plugin\n"
        "plugins.ensure_builtins_registered()\n"
        "v = plugins.view()\n"
        "runsettings.describe()\n"
        "card = plugins.REGISTRY.get('fleet').card(plugins.PluginContext('fleet'))\n"
        "booted = fleet_plugin.boot()\n"
        "rollup = supervisor._safe_fleet_rollup()\n"
        "nodes = plugins.REGISTRY.get('fleet').handle_action(plugins.PluginContext('fleet'), 'nodes', {})\n"
        "loaded = sorted(m for m in fleet_plugin.LAZY_MODULES if 'board.' + m in sys.modules)\n"
        "print(json.dumps({'loaded': loaded, 'card': card['headline'], 'booted': booted, 'rollup': rollup,\n"
        "                  'view': fleet_plugin.fleet_view(), 'nodes': nodes,\n"
        "                  'ids': sorted(p['id'] for p in v['plugins'])}))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(tmp_path / "settings.json"))
    out = subprocess.run([sys.executable, "-I", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["loaded"] == []
    assert got["card"] == "federation off"
    assert got["booted"] == {"federation": False, "autoscale": False}
    assert got["rollup"] == {"total": 0, "healthy": 0, "unhealthy": []}
    assert got["view"] == got["nodes"] == {"role": "off", "nodes": [], "threads": []}
    assert "fleet" in got["ids"]


GATE_CASES = [
    ({}, {}), ({"mode": "off", "enabled": True}, {"autoscale": "yes"}), ({"mode": "master"}, {"autoscale": True}),
    ({"mode": "node"}, {"autoscale": False}), ({"mode": "", "enabled": True}, {"autoscale": 1}),
    ({"enabled": True, "role": "hybrid"}, {"dry_run": True}), ({"mode": "bogus"}, []), ("not a dict", "nor this"),
]


@pytest.mark.parametrize(("fed", "fleet"), GATE_CASES)
def test_the_settings_gates_never_skip_a_start_the_modules_would_make(board, fed, fleet):
    """boot() imports federation / the autoscaler only when the settings-only gates say they may run: the gates must
    answer True wherever the modules themselves would start."""
    _, settings = board
    settings({"federation": fed, "fleet": fleet})
    from board import fleet_autoscale
    would_federate = fleet_plugin.federation().load_config().enabled
    assert fleet_plugin.federation_wanted() or not would_federate
    assert fleet_plugin.autoscale_wanted() == fleet_autoscale.settings_from().autoscale


def test_the_environment_switch_also_turns_federation_on(board, monkeypatch):
    _, settings = board
    settings({})
    assert not fleet_plugin.federation_wanted()
    monkeypatch.setenv("BOARD_FEDERATION_ENABLED", "yes")
    assert fleet_plugin.federation_wanted()


def test_machine_states_reads_the_registry_as_the_registry_does(board):
    data, _ = board
    db = data / "board.db"
    reg = fleet_plugin.provisioning().Registry(db)
    reg.put("alpha", state="healthy", address="10.0.0.1")
    reg.put("beta", state="unhealthy", address="10.0.0.2")
    reg.put("gone", state="deleted", address="10.0.0.3")
    assert fleet_plugin.machine_states(db) == {m["name"]: m["state"] for m in reg.all()} == \
        {"alpha": "healthy", "beta": "unhealthy"}


def test_status_reads_a_half_imported_federation_as_not_running(tmp_path):
    """A queued restart imports federation on the lifecycle worker; a status read meanwhile sees the module published
    before it defines active_runtime, and must answer "not running" instead of failing."""
    script = (
        "import sys, json, types\n"
        "from board.plugins_builtin import fleet_plugin\n"
        "sys.modules['board.federation'] = types.ModuleType('board.federation')\n"
        "print(json.dumps({'status': fleet_plugin.runtime_status()['federation'], 'view': fleet_plugin.fleet_view()}))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(tmp_path / "settings.json"))
    out = subprocess.run([sys.executable, "-I", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {"status": {"running": False, "role": "off", "boardId": ""},
                   "view": {"role": "off", "nodes": [], "threads": []}}


def test_fleet_is_a_registered_builtin_plugin():
    reg = plugins.PluginRegistry()
    assert "fleet" in plugins.ensure_builtins_registered(reg)
    assert "fleet" in plugins.BUILTIN_PLUGIN_IDS
    m = reg.get("fleet").manifest
    assert m.source == "builtin" and m.default_enabled
    assert set(m.capabilities) == {"federation", "fleet_provisioning"}


def test_start_runs_federation_from_settings_and_stop_closes_the_listener(board):
    data, settings = board
    port = _node_settings(data, settings)
    assert fleet_plugin.start_runtime(data) == {"federation": True, "autoscale": False}
    st = fleet_plugin.runtime_status()
    assert st["federation"] == {"running": True, "role": "node", "boardId": "node-a"}
    assert "federation" in st["loaded"]
    assert _wait(lambda: _listening(port))
    conn = HTTPConnection("127.0.0.1", port, timeout=3)
    conn.request("GET", "/remote/v1/health")
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status in (200, 401, 403)                # the /remote/v1/* contract answers (signed requests only)
    assert fleet_plugin.start_runtime(data)["federation"]  # idempotent: the same runtime, no second listener
    assert fleet_plugin.federation().active_runtime() is not None

    fleet_plugin.stop_runtime()
    assert fleet_plugin.federation().active_runtime() is None
    assert _wait(lambda: not _listening(port))
    assert fleet_plugin.runtime_status()["federation"]["running"] is False
    fleet_plugin.stop_runtime()                            # idempotent


def test_federation_off_starts_nothing(board):
    data, settings = board
    settings({})
    assert fleet_plugin.start_runtime(data) == {"federation": False, "autoscale": False}
    assert fleet_plugin.runtime_status()["federation"]["running"] is False


def test_the_plugin_toggle_off_keeps_federation_from_starting(board):
    data, settings = board
    port = _node_settings(data, settings)
    raw = json.loads((data / "settings.json").read_text(encoding="utf-8"))
    raw["plugins"] = {"fleet": {"enabled": False}}
    settings(raw)
    assert fleet_plugin.start_runtime(data) == {"federation": False, "autoscale": False}
    assert fleet_plugin.restart_federation() is None
    assert not _listening(port)
    assert fleet_plugin.runtime_status()["enabled"] is False


def _drain():
    """Wait until the ordered lifecycle worker has done everything asked of it so far."""
    fleet_plugin.RUNTIME.submit(lambda: None).result(30)


def test_the_host_toggle_starts_nothing_on_a_board_that_did_not_boot_the_fleet(board, monkeypatch):
    data, settings = board
    port = _node_settings(data, settings)
    monkeypatch.setattr(fleet_plugin.RUNTIME, "armed", False)       # a canary board: app.py never calls boot()
    fleet_plugin.FleetPlugin().start(plugins.PluginContext("fleet", data_root=data))
    _drain()
    assert fleet_plugin.runtime_status()["federation"]["running"] is False
    assert not _listening(port)


def test_canary_rejects_restart_even_with_a_configured_listener(board, monkeypatch):
    data, settings = board
    port = _node_settings(data, settings)
    monkeypatch.setattr(fleet_plugin.RUNTIME, "armed", False)
    plugin = fleet_plugin.FleetPlugin()
    ctx = plugins.PluginContext("fleet", data_root=data)
    with pytest.raises(RuntimeError, match="not armed"):
        plugin.handle_action(ctx, "restart_federation", {})
    _drain()
    assert not plugin.card(ctx)["actions"]
    assert not plugin.status(ctx)["federation"]["running"]
    assert not _listening(port)


def test_plugin_toggle_and_actions_run_off_the_callers_thread(board, monkeypatch):
    data, settings = board
    port = _node_settings(data, settings)
    monkeypatch.setattr(fleet_plugin.RUNTIME, "armed", True)
    plugin = fleet_plugin.FleetPlugin()
    ctx = plugins.PluginContext("fleet", data_root=data)
    plugin.start(ctx)
    _drain()
    assert plugin.status(ctx)["federation"]["running"]
    assert [a["action"] for a in plugin.card(ctx)["actions"]] == ["restart_federation"]
    first = fleet_plugin.federation().active_runtime()
    assert plugin.handle_action(ctx, "restart_federation", {})["queued"] == "restart_federation"
    _drain()
    assert fleet_plugin.federation().active_runtime() is not first
    assert _wait(lambda: _listening(port))
    assert plugin.handle_action(ctx, "nodes", {})["role"] == "node"
    assert plugin.card(ctx)["headline"] == "federation node"
    with pytest.raises(ValueError):
        plugin.handle_action(ctx, "bogus", {})
    plugin.stop(ctx)
    _drain()
    assert fleet_plugin.federation().active_runtime() is None
    assert _wait(lambda: not _listening(port))


def test_autoscale_loop_starts_with_its_setting_and_stops_with_the_runtime(board):
    data, settings = board
    settings({"fleet": {"autoscale": True, "interval_minutes": 60}})
    assert fleet_plugin.start_runtime(data) == {"federation": False, "autoscale": True}
    assert _wait(lambda: any(t.name == "fleet-autoscale" for t in threading.enumerate()))
    assert fleet_plugin.start_runtime(data)["autoscale"]           # idempotent: still one loop
    assert sum(t.name == "fleet-autoscale" for t in threading.enumerate()) == 1
    fleet_plugin.stop_runtime()
    assert fleet_plugin.runtime_status()["autoscale"]["running"] is False
    assert _wait(lambda: not any(t.name == "fleet-autoscale" for t in threading.enumerate()))


def test_concurrent_start_stop_and_status_stay_consistent(board):
    data, settings = board
    port = _node_settings(data, settings)
    errors: list[BaseException] = []
    go = threading.Event()

    def worker(i):
        go.wait()
        try:
            for n in range(6):
                if (i + n) % 3 == 0:
                    fleet_plugin.start_runtime(data)
                elif (i + n) % 3 == 1:
                    fleet_plugin.stop_runtime()
                st = fleet_plugin.runtime_status()
                assert isinstance(st["federation"]["running"], bool)
        except BaseException as exc:           # collected and asserted below
            errors.append(exc)

    workers = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for w in workers:
        w.start()
    go.set()
    for w in workers:
        w.join(60)
    assert not any(w.is_alive() for w in workers)
    assert errors == []
    fleet_plugin.start_runtime(data)
    assert fleet_plugin.runtime_status()["federation"]["running"]
    assert _wait(lambda: _listening(port))
    fleet_plugin.stop_runtime()
    assert _wait(lambda: not _listening(port))


def test_status_never_waits_for_a_start_or_stop(board):
    """A read of the card while the lock is held (a slow stop) returns at once."""
    with fleet_plugin.RUNTIME._lock:
        done = threading.Event()
        threading.Thread(target=lambda: (fleet_plugin.runtime_status(), done.set()), daemon=True).start()
        assert done.wait(5)


def _imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level >= 1:
            base = (node.module or "").split(".")
            out.update([base[0]] if base[0] else [a.name for a in node.names])
            if base[0] == "plugins_builtin" and len(base) > 1:
                out.add(base[1])
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("board."):
            out.add(node.module.split(".")[1])
    return out


def test_fleet_boundary_is_separate_from_experiments_and_keyhole():
    fleet_files = [*BOARD.glob("fleet*.py"), *BOARD.glob("federation*.py")]
    assert {p.stem for p in fleet_files} == set(fleet_plugin.LAZY_MODULES)
    fleet_files.extend((BOARD / "plugins" / "builtin").glob("fleet*.py"))
    fleet_files.append(BOARD / "plugins_builtin" / "fleet_plugin.py")
    for p in fleet_files:
        bad = _imports(p) & {"experiments", "keyhole"}
        assert bad == set(), f"{p.name} imports {bad}"
    plugin_imports = _imports(BOARD / "plugins_builtin" / "fleet_plugin.py")
    assert plugin_imports <= {"config", "plugins"}, plugin_imports     # nothing of the fleet at any level
    for p in [*(BOARD / "experiments").glob("*.py"), BOARD / "keyhole.py"]:
        bad = _imports(p) & {*fleet_plugin.LAZY_MODULES, "fleet_plugin"}
        assert bad == set(), f"{p.name} imports {bad}"

"""Behavior of the standard plugin template (`plugins/template/`) and `board plugin init`."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-template-"))
os.environ.setdefault("BOARD_DATA", str(TMP / "data"))
os.environ.setdefault("BOARD_SETTINGS", str(TMP / "board-settings.json"))
os.environ.setdefault("BOARD_DOTENV", "0")

import pytest

from board import cli, plugins

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "plugins" / "template"


def _registry(data: pathlib.Path) -> plugins.PluginRegistry:
    reg = plugins.PluginRegistry(data_root=data)
    plugins.ensure_builtins_registered(reg)
    plugins.discover_plugins(reg)
    return reg


def test_template_validates_installs_runs_and_removes(tmp_path):
    manifest = json.loads((TEMPLATE / "plugin.json").read_text(encoding="utf-8"))
    assert plugins.validate_manifest(manifest)["id"] == "my-plugin"
    data = tmp_path / "data"
    res = plugins.install_plugin(TEMPLATE, data_dir=data)
    assert res["id"] == "my-plugin"
    reg = _registry(data)
    try:
        reg.set_enabled("my-plugin", True, persist=True)
        reg.tick_due(now=1000.0, force=True)
        assert reg.run_action("my-plugin", "status", {})["ticks"] == 1
        out = reg.run_action("my-plugin", "ping", {"note": "hi"})
        assert out["pong"] is True and out["pings"] == 1
        assert reg.run_action("my-plugin", "status", {})["pings"] == 1
    finally:
        reg.stop_all()
    plugins.remove_plugin("my-plugin", data_dir=data)
    assert not (data / "plugins" / "my-plugin").exists()


def test_init_scaffolds_installable_plugin_that_passes_its_own_tests(tmp_path, capsys):
    data = tmp_path / "data"
    assert cli.main(["plugin", "init", "demo-ping", "--dir", str(tmp_path), "--name", "Demo Ping",
                     "--description", "Demo plugin."]) == 0
    dest = tmp_path / "demo-ping"
    for rel in ("plugin.json", "plugin.py", "README.md", "tests/test_plugin.py"):
        assert (dest / rel).is_file()
    manifest = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
    assert (manifest["id"], manifest["name"], manifest["description"]) == ("demo-ping", "Demo Ping", "Demo plugin.")
    assert "class DemoPingPlugin" in (dest / "plugin.py").read_text(encoding="utf-8")
    assert "my-plugin" not in (dest / "plugin.py").read_text(encoding="utf-8")

    assert cli.main(["plugin", "install", str(dest), "--data", str(data)]) == 0
    assert cli.main(["plugin", "list", "--data", str(data)]) == 0
    assert "demo-ping" in capsys.readouterr().out
    assert cli.main(["plugin", "enable", "demo-ping", "--data", str(data)]) == 0
    reg = _registry(data)
    try:
        assert reg.get("demo-ping") is not None
        reg.set_enabled("demo-ping", True, persist=True)
        assert reg.run_action("demo-ping", "ping", {"note": "x"})["pong"] is True
    finally:
        reg.stop_all()

    env = {**os.environ, "BOARD_DATA": str(tmp_path / "own-test-data"), "PYTHONPATH": str(ROOT)}
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(dest),
                          str(dest / "tests")], cwd=str(dest), env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize("bad", ["Bad ID", "../x", "", "ext", "discover_local_dir", "a/b", "storage-manager"])
def test_init_rejects_invalid_and_reserved_ids(tmp_path, bad):
    with pytest.raises(ValueError):
        plugins.init_plugin_template(bad, target_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_init_cli_reports_errors_and_respects_force(tmp_path, capsys):
    assert cli.main(["plugin", "init", "storage-manager", "--dir", str(tmp_path)]) == 1
    assert "reserved" in capsys.readouterr().err
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "keep.txt").write_text("x", encoding="utf-8")
    assert cli.main(["plugin", "init", "taken", "--dir", str(tmp_path)]) == 1
    assert (tmp_path / "taken" / "keep.txt").is_file() and not (tmp_path / "taken" / "plugin.json").exists()
    assert cli.main(["plugin", "init", "taken", "--dir", str(tmp_path), "--force"]) == 0
    assert (tmp_path / "taken" / "plugin.json").is_file()


def test_init_rejects_unc_and_symlink_targets(tmp_path):
    with pytest.raises(ValueError):
        plugins.init_plugin_template("demo", target_dir="\\\\server\\share")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError):
        plugins.init_plugin_template("demo", target_dir=link)
    with pytest.raises(ValueError):
        plugins.init_plugin_template("real2", target_dir=tmp_path, name='bad"name')
    (tmp_path / "sl").symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError):
        plugins.init_plugin_template("sl", target_dir=tmp_path, force=True)


def test_init_substitutes_placeholders_in_one_pass_and_resolves_the_generated_class(tmp_path):
    data = tmp_path / "data"
    assert cli.main(["plugin", "init", "my-plugin", "--dir", str(tmp_path), "--name", "Custom",
                     "--description", "Uses My Plugin and MyPlugin in text."]) == 0
    dest = tmp_path / "my-plugin"
    manifest = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
    assert (manifest["id"], manifest["name"], manifest["description"]) == (
        "my-plugin", "Custom", "Uses My Plugin and MyPlugin in text.")
    source = (dest / "plugin.py").read_text(encoding="utf-8")
    assert "class MyPluginPlugin(" in source and "def create_plugin() -> MyPluginPlugin:" in source
    assert "return MyPluginPlugin()" in source
    assert "MyPluginPluginPlugin" not in source
    assert cli.main(["plugin", "install", str(dest), "--data", str(data)]) == 0
    reg = _registry(data)
    try:
        assert reg.get("my-plugin") is not None
    finally:
        reg.stop_all()


def test_init_does_not_rewrite_user_text_that_looks_like_a_placeholder(tmp_path):
    assert cli.main(["plugin", "init", "demo", "--dir", str(tmp_path), "--name", "The my-plugin kit"]) == 0
    source = (tmp_path / "demo" / "plugin.py").read_text(encoding="utf-8")
    assert source.startswith('"""The my-plugin kit:'), source[:80]
    assert "class DemoPlugin(" in source
    assert "# The my-plugin kit" in (tmp_path / "demo" / "README.md").read_text(encoding="utf-8")

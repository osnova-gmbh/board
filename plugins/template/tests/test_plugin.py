"""Tests for My Plugin. Run from the plugin folder: ``python -m pytest tests`` (needs the ``board`` package importable)."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import tempfile

os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-plugin-test-"))
os.environ.setdefault("BOARD_DOTENV", "0")

import pytest

from board import plugins

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))


def _load_module():
    spec = importlib.util.spec_from_file_location("plugin_under_test", ROOT / "plugin.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def harness(tmp_path):
    clean = plugins.validate_manifest(MANIFEST)
    plugin = _load_module().create_plugin()
    plugin.manifest = plugins.PluginManifest(
        id=clean["id"], name=clean["name"], version=clean["version"], description=clean["description"],
        tick_interval_s=clean["tick_interval_s"], capabilities=tuple(clean["capabilities"]), source="dropin",
    )
    return plugin, plugins.PluginContext(clean["id"], data_root=tmp_path)


def test_manifest_is_valid():
    clean = plugins.validate_manifest(MANIFEST)
    assert clean["entry"] == "plugin.py:create_plugin"


def test_lifecycle_persists_state(harness):
    plugin, ctx = harness
    plugin.start(ctx)
    assert plugin.tick(ctx, 100.0) == {"ticks": 1}
    plugin.tick(ctx, 160.0)
    assert plugin.status(ctx)["running"] is True
    plugin.stop(ctx)
    st = plugin.status(ctx)
    assert (st["running"], st["starts"], st["ticks"]) == (False, 1, 2)
    assert ctx.load_data()["lastTickAt"] == 160.0


def test_card_renders(harness):
    plugin, ctx = harness
    card = plugin.card(ctx)
    assert card["pluginId"] == MANIFEST["id"]
    assert card["actions"][0]["action"] == "ping"


def test_ping_and_status_actions(harness):
    plugin, ctx = harness
    res = plugin.handle_action(ctx, "ping", {"note": "hello"})
    assert res["pong"] is True and res["note"] == "hello" and res["pings"] == 1
    assert plugin.handle_action(ctx, "status", {})["lastNote"] == "hello"
    assert ctx.load_data()["pings"] == 1
    with pytest.raises(ValueError):
        plugin.handle_action(ctx, "nope", {})

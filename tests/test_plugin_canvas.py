"""Plugin Canvas declaration and registry contract."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from board.plugins import BasePlugin, CanvasView, PluginManifest, PluginRegistry, validate_manifest

TAB = {"id": "overview", "label": "Overview"}
SPEC = {"icon": "grid", "tabs": [TAB], "actions": [{"id": "refresh", "label": "Refresh"}]}


@pytest.mark.parametrize("bad", [
    None, [], {}, {**SPEC, "icon": "<svg>"}, {**SPEC, "script": "custom.js"},
    {**SPEC, "tabs": []}, {**SPEC, "tabs": [TAB, TAB]}, {**SPEC, "tabs": [TAB] * 17},
    {**SPEC, "tabs": [{**TAB, "id": "../escape"}]}, {**SPEC, "actions": [TAB, TAB]},
    {**SPEC, "actions": [{**TAB, "label": " "}]}, {**SPEC, "actions": [{**TAB, "url": "/"}]},
])
def test_invalid_canvas_rejected_at_discovery(bad):
    with pytest.raises(ValueError, match="canvas"):
        validate_manifest({"id": "demo", "name": "Demo", "description": "Demo plugin",
                           "version": "1.0.0", "entry": "plugin.py:create", "canvas": bad})


def test_registry_snapshot_is_detached_and_skips_headless_plugins(tmp_path):
    registry = PluginRegistry(data_root=tmp_path)
    for name in ("headless", "visible"):
        plugin = BasePlugin()
        plugin.manifest = PluginManifest(name, name, "1.0.0", "Example", default_enabled=True,
                                         canvas=CanvasView.parse(SPEC) if name == "visible" else None)
        registry.register(plugin)
    assert registry.canvas_views() == []
    registry.start_enabled()
    expected = [{"id": "visible", "name": "visible", "canvas": SPEC}]
    with ThreadPoolExecutor(max_workers=4) as pool:
        snapshots = list(pool.map(lambda _: registry.canvas_views(), range(16)))
    assert all(snapshot == expected for snapshot in snapshots)
    snapshots[0][0]["canvas"]["tabs"].clear()
    assert snapshots[1] == registry.canvas_views() == expected
    registry.unregister("visible")
    assert registry.canvas_views() == []

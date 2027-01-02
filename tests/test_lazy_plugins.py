from concurrent.futures import ThreadPoolExecutor

import pytest

from board import plugin_event_bus as bus
from board.plugins import LazyPlugin, PluginLoadError, PluginManifest, PluginRegistry


def test_registry_defers_factory_and_announces_single_load(tmp_path):
    registry = PluginRegistry(data_root=tmp_path)
    instances = []
    events = []

    def create():
        instance = object()
        instances.append(instance)
        return instance

    plugin = LazyPlugin(PluginManifest("sample", "Sample", "1.0.0", ""), create)
    registry.register(plugin)
    assert registry.list_ids() == ["sample"]
    assert registry.recent_ingress_events() == []
    assert not instances
    sub = bus.get_bus().subscribe(bus.PLUGIN_LOADED, events.append)
    try:
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: plugin.load(), range(32)))
        assert len(instances) == 1
        assert results == instances * 32
        assert bus.get_bus().flush()
        assert [event.payload["id"] for event in events] == ["sample"]
    finally:
        sub.cancel()
        bus.reset_bus()


def test_failed_factory_is_cached_until_reset():
    attempts = []

    def fail():
        attempts.append(1)
        raise SystemExit("private detail")

    plugin = LazyPlugin(PluginManifest("broken", "Broken", "1.0.0", ""), fail)
    for expected in [1, 1, 2]:
        if expected == 2:
            plugin.reset()
        with pytest.raises(PluginLoadError, match="SystemExit") as error:
            plugin.load()
        assert "private detail" not in str(error.value)
        assert len(attempts) == expected

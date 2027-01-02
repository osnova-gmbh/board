"""Core orchestration registration and delivery in isolated Board processes."""
import os
import pathlib
import subprocess
import sys

import pytest


@pytest.mark.parametrize("fleet", ["0", "1"])
def test_lazy_subscription_lifecycle(tmp_path, fleet):
    code = """
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from board import plugins
import time
from board.plugins import event_bus
registry = plugins.PluginRegistry()
plugins.ensure_builtins_registered(registry)
assert not registry.is_loaded("orchestration")
assert not any(k.startswith("board.plugins.core.orchestration") for k in sys.modules)
with ThreadPoolExecutor(max_workers=4) as pool:
    list(pool.map(lambda _: plugins.start_orchestration(registry), range(12)))
assert registry.get("orchestration").manifest.tier == "core"
assert "board.plugins.core.orchestration.decisions" not in sys.modules
from board.plugins.core.orchestration.plugin import WATCH
bus = event_bus.get_bus()
assert len(bus.stats()["subscriptions"]) == 1
assert bus.stats()["subscriptions"][0]["maxQueue"] == 1
assert registry.stop_all() == ["orchestration"]
assert bus.publish(WATCH, time.monotonic()) == 0
plugins.start_orchestration(registry)
assert bus.publish(WATCH, time.monotonic()) == 1
assert bus.flush() and not bus.stats()["errors"], bus.stats()
from board.plugins.core.orchestration import orch
deadline = time.monotonic() + 10
while any(v["inFlight"] for v in orch.watch_health().values()) and time.monotonic() < deadline:
    time.sleep(0.01)
health = registry.run_action("orchestration", "status", {})["watches"]
assert len(health) == (5 if os.environ["BOARD_FLEET_MODE"] == "1" else 8), health
assert "decisions.policy_changed" in health and "resolution.sweep" in health
assert ("supervisor.periodic_tick" in health) == (os.environ["BOARD_FLEET_MODE"] == "0")
assert not any(item["lastError"] or item["inFlight"] for item in health.values()), health
registry.stop_all()
event_bus.reset_bus()
"""
    subprocess.run([sys.executable, "-c", code], cwd=pathlib.Path(__file__).resolve().parents[1],
                   env={**os.environ, "BOARD_DATA": str(tmp_path), "BOARD_FLEET_MODE": fleet, "BOARD_DOTENV": "0"},
                   check=True, timeout=30)

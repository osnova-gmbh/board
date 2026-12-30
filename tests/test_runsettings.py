"""/api/run-settings exposes and changes the Antigravity cloud VM limit settings through real persistence."""
import json
import os
import pathlib
import sys
import tempfile

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-runsettings-test-"))
os.environ["BOARD_DATA"] = str(_TMP)
os.environ.setdefault("BOARD_POLICY", "strict")
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agy_vm_limit, config, runsettings

KEYS = ("agy_cloud_vm.vm_daily_limit", "agy_cloud_vm.overflow_policy", "agy_cloud_vm.fallbacks",
        "agy_cloud_vm.local_min_free_mb")


def test_agy_cloud_vm_settings_are_listed_and_update_the_section_the_overflow_decision_reads(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"keep": 1, "agy_cloud_vm": {"overflow_policy": "park"}}))
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    items = {it["key"]: it for g in runsettings.describe()["groups"] for it in g["items"]}
    assert all(k in items for k in KEYS)
    assert items["agy_cloud_vm.overflow_policy"]["value"] == "park" and items["agy_cloud_vm.overflow_policy"]["set"]
    assert items["agy_cloud_vm.local_min_free_mb"]["value"] == agy_vm_limit.DEFAULT_LOCAL_MIN_FREE_MB
    assert runsettings.save("agy_cloud_vm.vm_daily_limit", 40) == ""
    assert runsettings.save("agy_cloud_vm.overflow_policy", "cloud_fallback") == ""
    assert runsettings.save("agy_cloud_vm.fallbacks", ["codex", "claude"]) == ""
    assert runsettings.save("agy_cloud_vm.local_min_free_mb", 2048) == ""
    saved = json.loads(path.read_text())
    assert saved["keep"] == 1
    assert saved["agy_cloud_vm"] == {"overflow_policy": "cloud_fallback", "vm_daily_limit": 40,
                                     "fallbacks": ["codex", "claude"], "local_min_free_mb": 2048}
    assert agy_vm_limit.operator_settings(saved["agy_cloud_vm"]) == {
        "vm_daily_limit": 40, "overflow_policy": "cloud_fallback", "fallbacks": ["codex", "claude"], "local_min_free_mb": 2048}


def test_agy_cloud_vm_settings_refuse_bad_values_and_reset_to_defaults(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    assert runsettings.save("agy_cloud_vm.overflow_policy", "burn") != ""
    assert runsettings.save("agy_cloud_vm.vm_daily_limit", -1) != ""
    assert runsettings.save("agy_cloud_vm.fallbacks", ["antigravity"]) != ""
    assert runsettings.save("agy_cloud_vm.local_min_free_mb", "lots") != ""
    assert not path.exists()
    assert runsettings.save("agy_cloud_vm.overflow_policy", "local_agy") == ""
    assert runsettings.save("agy_cloud_vm.overflow_policy", reset=True) == ""
    assert agy_vm_limit.operator_settings(json.loads(path.read_text()).get("agy_cloud_vm"))["overflow_policy"] == "auto"

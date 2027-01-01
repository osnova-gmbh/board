"""`new board`: the request is checked by board/provisioner.py, and the VPS adapter maps the size tiers."""
import importlib.util
import json
import pathlib

import pytest
from http_board import HTTPBoard

from board import provisioner as pv

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_a_vps_spec_defaults_to_the_small_tier_and_names_it_in_the_setup_message():
    spec = pv.parse_spec({"name": "  research  ", "backend": "vps"})
    assert (spec.name, spec.size, spec.lifetime, spec.role) == ("research", "small", "long", "standalone")
    text = pv.setup_message(spec)
    assert 'named "research"' in text and "--type small" in text and "standalone" in text and "token" in text


def test_a_sandbox_spec_takes_preview_settings_with_defaults_and_bounds():
    spec = pv.parse_spec({"name": "burst", "backend": "sandbox", "vcpu": "3", "memory_gib": 8, "idle_stop_minutes": ""})
    assert (spec.vcpu, spec.memory_gib, spec.idle_stop_minutes, spec.lifetime) == (3, 8, 5, "burst")
    assert "3 vCPU and 8 GiB" in pv.setup_message(spec) and "5 idle minutes" in pv.setup_message(spec)
    for bad in ({"vcpu": 0}, {"vcpu": 5}, {"memory_gib": "x"}, {"idle_stop_minutes": 241}, {"vcpu": True}):
        with pytest.raises(pv.ProvisionError):
            pv.parse_spec({"name": "b", "backend": "sandbox", **bad})


@pytest.mark.parametrize("raw", [None, "x", {}, {"name": "x" * 41}, {"name": 'a"b'}, {"name": "a", "backend": "other"},
                                 {"name": "a", "role": "boss"}, {"name": "a", "size": "huge"}])
def test_a_bad_request_is_refused_with_a_reason(raw):
    with pytest.raises(pv.ProvisionError):
        pv.parse_spec(raw)


def test_every_size_tier_maps_to_a_machine_type_in_the_adapter_only():
    path = next(f for f in sorted((ROOT / "deploy/vps").glob("*.py")) if "\nCLI = " in f.read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location("adapter_under_test", path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    assert list(adapter.SIZE_TIERS) == list(pv.VPS_TIERS)
    types = list(adapter.SIZE_TIERS.values())
    assert len(set(types)) == 3 and all(types), types
    assert adapter.DEFAULT_SIZE == adapter.SIZE_TIERS["small"]
    source = (ROOT / "board/provisioner.py").read_text(encoding="utf-8")
    assert not any(t in source for t in types)


class NewBoardHTTP(HTTPBoard):
    def _new(self, provision, expected=200):
        work = self.data.parent / (self.data.name + "-work")
        work.mkdir(exist_ok=True)
        self.addCleanup(lambda: work.rmdir() if work.exists() and not any(work.iterdir()) else None)
        _, raw = self.request("/api/threads/new", {"provision": provision, "tags": "boards", "cwd": str(work)},
                              expected=expected)
        return json.loads(raw)

    def test_the_route_turns_a_spec_into_a_tagged_setup_thread(self):
        made = self._new({"name": "research", "backend": "vps", "size": "medium"})
        assert made["tags"] == ["boards"], made
        assert "--type medium" in json.dumps(self.snapshot())

    def test_the_route_refuses_a_bad_spec_with_the_reason(self):
        assert "vcpu" in self._new({"name": "x", "backend": "sandbox", "vcpu": 9}, expected=400)["error"]
        assert "name" in self._new({"backend": "vps"}, expected=400)["error"]

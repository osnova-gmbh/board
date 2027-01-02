"""Public Board engine interface. The shared package's capability table stays untouched."""
from typing import Any

from .caps import ANTIGRAVITY, CLAUDE, CLOUD, CODEX, FIXTURE, PI, Capabilities
from .registry import FATT, REGISTRY, Adapter, EngineRegistry

__all__ = [
    "ANTIGRAVITY",
    "CAPS",
    "CLAUDE",
    "CLOUD",
    "CODEX",
    "FATT",
    "FIXTURE",
    "PI",
    "REGISTRY",
    "Adapter",
    "Capabilities",
    "EngineRegistry",
    "caps_of",
    "engine_of",
    "get",
    "names",
    "sid_fields",
]

CAPS = REGISTRY
names = REGISTRY.names
get = REGISTRY.driver


def caps_of(engine: str) -> Capabilities:
    return REGISTRY[engine]


def engine_of(t: dict[str, Any]) -> str:
    name = t.get("engine")
    return name if isinstance(name, str) and name in REGISTRY and REGISTRY[name].work else CLAUDE


def sid_fields(*, include_synthetic: bool = False) -> dict[str, str]:
    return {n: REGISTRY[n].sid_field for n in names(work=True, include_synthetic=include_synthetic)}

"""Board runtime adapters. Readers see a complete snapshot, including during registration."""
from __future__ import annotations

import importlib
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .caps import ANTIGRAVITY, CAPS, CLAUDE, CODEX, PI, Capabilities

FATT = "fatt"


@dataclass(frozen=True)
class Adapter:
    caps: Capabilities
    load: Callable[[], Any]
    priority: int = 100
    cloud: bool = False
    vision: bool = False
    helper: bool = False
    compact_event: bool = False
    private_session: bool = False
    session_event: bool = False
    inline_review: bool = False
    delayed_delivery: bool = False
    review_target: str = ""


class EngineRegistry(Mapping[str, Capabilities]):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Mapping[str, Adapter] = MappingProxyType({})

    def register(self, adapter: Adapter) -> None:
        c = adapter.caps
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", c.name) or c.work != bool(c.sid_field):
            raise ValueError("invalid engine name or session field")
        with self._lock:
            if c.name in self._entries or (c.sid_field and any(
                    a.caps.sid_field == c.sid_field for a in self._entries.values())):
                raise ValueError(f"duplicate engine or session field: {c.name}")
            self._entries = MappingProxyType({**self._entries, c.name: adapter})

    def __getitem__(self, name: str) -> Capabilities:
        return self._entries[name].caps

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def adapter(self, name: str) -> Adapter:
        return self._entries[name]

    def names(self, *, include_synthetic: bool = False, ordered: bool = False, **want: bool) -> tuple[str, ...]:
        if not include_synthetic and "synthetic" not in want:
            want["synthetic"] = False
        rows = [a for a in self._entries.values()
                if all(getattr(a if hasattr(a, key) else a.caps, key) == value for key, value in want.items())]
        if ordered:
            rows.sort(key=lambda a: a.priority)
        return tuple(a.caps.name for a in rows)

    def has_history(self, thread: dict[str, Any], other_than: str) -> bool:
        return any(a.caps.work and a.caps.name != other_than and thread.get(a.caps.sid_field)
                   for a in self._entries.values())

    def driver(self, name: str) -> Any:
        # Loading a driver can import Board modules. Never hold the writer lock here.
        return self.adapter(name).load()


def _driver(name: str) -> Callable[[], Any]:
    module = "." + name.replace("-", "_")
    return lambda: importlib.import_module(module, __package__).ENGINE


REGISTRY = EngineRegistry()
_options: dict[str, dict[str, Any]] = {
    CLAUDE: dict(priority=1, cloud=True, vision=True, helper=True, delayed_delivery=True, review_target=ANTIGRAVITY),
    CODEX: dict(priority=0, compact_event=True, cloud=True, vision=True, helper=True, review_target=CLAUDE),
    PI: dict(priority=3, compact_event=True, helper=True, private_session=True, inline_review=True, review_target=CODEX),
    ANTIGRAVITY: dict(priority=2, cloud=True, vision=True, helper=True, inline_review=True,
                      session_event=True, delayed_delivery=True, review_target=CODEX),
}
for _name, _caps in CAPS.items():
    REGISTRY.register(Adapter(_caps, _driver(_name), **_options.get(
        _name, dict(private_session=_caps.synthetic, session_event=_caps.synthetic))))
REGISTRY.register(Adapter(
    Capabilities(FATT, "fatt_sid", FATT, "", work=True, own_runs=False, steerable=False,
                 read_only=True, compact=False, paid=True, review=False, system_prompt=False, native_skills=False),
    _driver(FATT), private_session=True))

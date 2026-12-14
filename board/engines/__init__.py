"""One interface for every agent CLI (docs/engines.md). caps.py is the table of what each can do; base.py the contract a
driver keeps; each engine's own file holds its command line, its stream, its limit wording and its hand-over.
get() imports a driver when it is asked for, so the table can be read from anywhere without a circular import."""
import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .events import Event

from .caps import ANTIGRAVITY, CAPS, CLAUDE, CLOUD, CODEX, PI, Capabilities, caps, engine_of, names, sid_fields

__all__ = ["ANTIGRAVITY", "CAPS", "CLAUDE", "CLOUD", "CODEX", "PI", "Capabilities", "caps", "engine_of", "get", "names", "read", "sid_fields"]


def get(engine: str) -> Any:
    """The driver of an engine (an Engine, see base.py). Only engines that have been moved behind the interface have one."""
    if engine not in CAPS:
        raise KeyError(engine)
    try:
        return importlib.import_module(f"{__name__}.{engine}").ENGINE
    except ModuleNotFoundError as e:
        if e.name != f"{__name__}.{engine}":
            raise
        raise KeyError(f"{engine} has no driver behind the interface yet") from None


def read(ev: Any) -> list["Event"]:
    """Route native session frames to their owner; ordinary frames share the stream normalizer."""
    from . import events
    tag = ev.get("type") if isinstance(ev, dict) else None
    owner = {"thread.started": CODEX, "board.session": ANTIGRAVITY, "user": CLAUDE}.get(tag) if isinstance(tag, str) else None
    return get(owner).read(ev) if owner else events.read(ev)

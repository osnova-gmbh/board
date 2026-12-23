"""One interface for every agent CLI (docs/engines.md). caps.py is the table of what each can do; base.py the contract a
driver keeps; each engine's own file holds its command line, its stream, its limit wording and its hand-over.
get() imports a driver when it is asked for, so the table can be read from anywhere without a circular import."""
import importlib
from typing import Any

from .caps import ANTIGRAVITY, CAPS, CLAUDE, CLOUD, CODEX, FIXTURE, PI, Capabilities, caps_of, engine_of, names, sid_fields

__all__ = ["ANTIGRAVITY", "CAPS", "CLAUDE", "CLOUD", "CODEX", "FIXTURE", "PI", "Capabilities", "caps_of", "engine_of", "get", "names", "sid_fields"]


def get(engine: str) -> Any:
    """The driver of an engine (an Engine, see base.py). Only engines that have been moved behind the interface have one."""
    if engine not in CAPS:
        raise KeyError(engine)
    module_name = engine.replace("-", "_")
    try:
        return importlib.import_module(f"{__name__}.{module_name}").ENGINE
    except ModuleNotFoundError as e:
        if e.name != f"{__name__}.{module_name}":
            raise
        raise KeyError(f"{engine} has no driver behind the interface yet") from None

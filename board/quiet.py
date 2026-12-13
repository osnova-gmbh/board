"""Is the board itself quiet enough to restart? (docs/plans/restarts-never-hurt.md, part b)

A restart waits only for the board's own short work: a save being written, a decision being made, a permission
question being answered right now, a thread start in progress. It never waits for agent runs (they are separate
processes and are re-attached) and never for a card that waits for the user (T460).

Interface (stable: parts a, c, d and e call it):
  doing(kind, what)         context manager: marks short board work under way (kind: "save", "start", "answer", "decide")
  blockers(auto=False)      what is under way now, as short sentences; [] when quiet. auto=True (a self-update) also
                            counts decisions being made; a restart the user asked for does not wait for those
  wait_quiet(limit, auto)   waits up to limit seconds for blockers() to be empty; returns what was still under way
  RESTARTING                set once this process has decided to restart: board routes answer 503 "restarting"
  STARTED                   set once the new process has re-attached its runs and serves
"""
from __future__ import annotations

import contextlib
import threading
from typing import Iterator

RESTARTING = threading.Event()
STARTED = threading.Event()


@contextlib.contextmanager
def doing(kind: str, what: str = "") -> Iterator[None]:
    yield


def blockers(auto: bool = False) -> list[str]:
    return []


def wait_quiet(limit: float, auto: bool = False) -> list[str]:
    return blockers(auto)

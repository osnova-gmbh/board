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

This module imports nothing of the board at load time (store.py imports it to mark its saves): store and runs are
looked up only when blockers() reads the state.
"""
from __future__ import annotations

import contextlib
import itertools
import sys
import threading
import time
from collections.abc import Iterator

RESTARTING = threading.Event()
STARTED = threading.Event()

KINDS = ("save", "start", "answer", "decide")
POLL = 0.1                 # s between two looks while a restart waits for the board to be quiet

_lock = threading.Lock()
_ids = itertools.count(1)
_under_way: dict[int, tuple[str, str, int]] = {}     # mark -> (kind, what, the Python thread doing it)


@contextlib.contextmanager
def doing(kind: str, what: str = "") -> Iterator[None]:
    """Marks a piece of the board's own short work as under way for as long as the block runs. Marks nest and
    overlap freely: each one counts until its own block ends, also when it raises."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind of work: {kind!r}")
    with _lock:
        mark = next(_ids)
        _under_way[mark] = (kind, str(what or ""), threading.get_ident())
    try:
        yield
    finally:
        with _lock:
            _under_way.pop(mark, None)


def _marked(me: int) -> dict[str, list[str]]:
    """What the other Python threads have marked, by kind (the caller's own work never holds itself back)."""
    out: dict[str, list[str]] = {k: [] for k in KINDS}
    with _lock:
        for kind, what, who in _under_way.values():
            if who != me:
                out[kind].append(what)
    return out


def _names(found: list[str]) -> str:
    """The threads named, each once, in order; "" when none is named."""
    return ", ".join(sorted({w for w in found if w}))


def _from_state(me: int, auto: bool) -> tuple[list[str], list[str], int]:
    """From the board's state: threads whose run is starting (a start in progress; for a self-update also a run
    without its process id yet, as runs._await_pids sees it), and, for a self-update, threads and steps the
    orchestrator is deciding."""
    from .. import store                               # here, not at the top: store imports this module
    runs = sys.modules.get("board.orchestration.runs") or sys.modules.get("board.runs")     # not loaded: nothing of it is starting
    starting: list[str] = []
    deciding: list[str] = []
    steps = 0
    with store.lock:
        if runs is not None:
            starting += [tid for tid, who in getattr(runs, "_starting", {}).items() if who != me]
        state = store.state if isinstance(store.state, dict) else {}
        threads = state.get("threads") or {}
        if auto:
            # a run without its process id yet: a self-update waits for it; a restart the user asked for leaves it to
            # runs._await_pids and settle_pidless (PID_WAIT, then it waits for the user), not a second wait here
            starting += [tid for tid, t in threads.items() if isinstance(t, dict) and t.get("run") == "running" and not t.get("pid")]
            deciding += [tid for tid, t in threads.items() if isinstance(t, dict) and t.get("deciding")]
            perms = [p for p in state.get("permissions") or [] if isinstance(p, dict)]
            steps = sum(1 for p in perms if p.get("state") == "deciding")
            ss = state.get("steps")
            if isinstance(ss, dict):
                steps += sum(1 for x in ss.values() if isinstance(x, dict) and x.get("state") == "deciding")
    return starting, deciding, steps


def blockers(auto: bool = False) -> list[str]:
    """What the board itself is doing right now that a restart should let finish, one short sentence each; [] when
    it is quiet. A card waiting for the user is never in it (T460), nor is a run going: runs are re-attached. A
    decision being made (a thread or a step the orchestrator decides) counts only with auto (a self-update): it is
    made again at start, so a restart the user asked for does not wait for it."""
    me = threading.get_ident()
    marked = _marked(me)
    starting, deciding, steps = _from_state(me, auto)
    why = []
    saves = len(marked["save"])
    if saves:
        why.append("a save is being written" if saves == 1 else f"{saves} saves are being written")
    started = _names(marked["start"] + starting)
    if started:
        why.append(f"a run is starting in {started}")
    elif marked["start"]:
        why.append("a run is starting")
    answers = len(marked["answer"])
    if answers:
        why.append("a permission question is being answered" if answers == 1
                   else f"{answers} permission questions are being answered")
    if auto:
        named = _names(marked["decide"] + deciding)
        if named:
            why.append(f"the orchestrator is deciding {named}")
        elif marked["decide"]:
            why.append("the orchestrator is deciding")
        if steps:
            why.append("1 step is being decided" if steps == 1 else f"{steps} steps are being decided")
    return why


def wait_quiet(limit: float, auto: bool = False) -> list[str]:
    """Waits up to limit seconds for the board to be quiet (blockers(auto) empty). Returns what was still under way
    when the time ran out; [] when it became quiet."""
    end = time.monotonic() + max(0.0, limit)
    while True:
        left = blockers(auto)
        if not left or time.monotonic() >= end:
            return left
        time.sleep(min(POLL, max(0.0, end - time.monotonic())))

"""The stats' precomputed facts: what the stats page reads, kept ready so a request never reads the run ledger, the
decision log, the archive or the state again.

Three inputs, each read once and then only what is new:
- the run ledger (data/usage.jsonl): appended to, so a read goes on from the byte it stopped at; its per-run
  aggregates (tokens, spend, agent turns) were written when each run ended, no run log is opened here;
- the decision log (data/decisions.jsonl): the same, keeping the lines the stats use;
- the threads and messages in the live state (copied under the lock in a few milliseconds, stats.snapshot) and the
  archive (read again only when a file changed).

What is derived from them (the decisions that reached the user, reviews, pull requests, token shares) is built by a
background thread: once when the board starts, then again whenever an input changed and someone looked at the stats
lately. A request only reads the last build, and says how old it is. Before the first build is done it reports its
phase and progress instead, so the page can show them.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from . import config, stats, store, usage

# the lines of the decision log the stats read: the metrics' (stats.py) and the period numbers' (periods.py)
DECISION_MARKS = ('"ask-user"', '"pause"', '"park"', '"complete"', '"failover"', '"not-repeated"', '"review-',
                  '"cost_usd"')
WATCH_S = 4.0                # how often the background thread looks for a change
VIEWED_S = 600.0             # it rebuilds only while the stats were looked at within this time
PHASES = ("the run ledger", "the decision log", "threads and messages", "the metrics")

_lock = threading.RLock()
_build_lock = threading.Lock()
_thread: threading.Thread | None = None
_facts: dict[str, Any] | None = None
_progress: dict[str, Any] = {"phase": "", "step": 0, "steps": len(PHASES)}
_viewed = 0.0
_wake = threading.Event()


class Tail:
    """A file that is only appended to, read from where the last read stopped. A file that got shorter (rewritten,
    restored) is read again from its start."""

    def __init__(self, path_fn: Any) -> None:
        self.path_fn = path_fn
        self.offset = 0
        self.sig: tuple[int, int] = (-1, -1)

    def read(self) -> tuple[list[str], bool]:
        """(the new complete lines, whether the file was read again from the start)."""
        p = self.path_fn()
        try:
            st = os.stat(p)
        except OSError:
            self.offset, self.sig = 0, (-1, -1)
            return [], True
        again = st.st_size < self.offset
        if again:
            self.offset = 0
        if st.st_size == self.offset:
            self.sig = (st.st_size, int(st.st_mtime_ns))
            return [], again
        with open(p, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        end = data.rfind(b"\n")
        if end < 0:
            return [], again             # a line still being written
        self.offset += end + 1
        self.sig = (st.st_size, int(st.st_mtime_ns))
        return data[:end + 1].decode("utf-8", errors="replace").splitlines(), again


class Inputs:
    """The ledger's runs and the decision log's lines, kept up to date by reading what was appended."""

    def __init__(self) -> None:
        self.ledger = Tail(lambda: usage.LEDGER)
        self.decisions = Tail(lambda: config.DATA / "decisions.jsonl")
        self.runs: dict[str, dict[str, Any]] = {}
        self.lines: list[dict[str, Any]] = []
        self.changed = 0                  # bumped whenever either got something new

    def update(self, progress: Any = None) -> bool:
        """Read what is new; True when something was."""
        if progress:
            progress(0)
        new, again = self.ledger.read()
        if again:
            self.runs = {}
        touched = set()
        for line in new:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            rid = usage.merge_row(self.runs, r)
            if rid and rid != "backfill":
                touched.add(rid)
        for rid in touched:
            if rid in self.runs:
                usage.settle(self.runs[rid])
        if progress:
            progress(1)
        new_d, again_d = self.decisions.read()
        if again_d:
            self.lines = []
        for line in new_d:
            if any(m in line for m in DECISION_MARKS):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    d["_at"] = store.ts(d.get("at"))
                    self.lines.append(d)
        if progress:
            progress(2)
        moved = bool(new or again or new_d or again_d)
        if moved:
            self.changed += 1
        return moved


_inputs = Inputs()


def _messages_sig() -> tuple[int, int, int, int]:
    """Cheap fingerprint of what the metrics read of the state: how many messages, how many answered, permission cards
    and sized threads. Counted under the lock without copying anything."""
    from . import store
    with store.lock:
        msgs = store.state.get("messages") or []
        answered = 0
        for m in msgs:
            if m.get("answeredAt"):
                answered += 1
        ths = store.state.get("threads") or {}
        sized = sum(1 for t in ths.values() if t.get("size"))
        return (len(msgs), answered, len(store.state.get("permissions") or []), sized)


def _set_progress(phase: int, **extra: Any) -> None:
    with _lock:
        _progress.update(phase=PHASES[min(phase, len(PHASES) - 1)], step=phase + 1, **extra)


def build(force: bool = False) -> dict[str, Any]:
    """Bring the facts up to date; returns them. One build at a time (the others wait and get its result)."""
    global _facts
    with _build_lock:
        with _lock:
            cur = _facts
        sig = _messages_sig()
        moved = _inputs.update(lambda i: _set_progress(i))
        if cur is not None and not moved and not force and cur["msgSig"] == sig:
            return cur
        t0 = time.time()
        _set_progress(2)
        runs = {rid: dict(r) for rid, r in _inputs.runs.items()}      # the facts never change after a build
        lines = list(_inputs.lines)
        snap = stats.snapshot()
        _set_progress(3)
        data = stats.gather(snap, runs, lines)
        facts = {
            "at": time.time(), "tookMs": 0, "msgSig": sig, "version": (cur["version"] + 1) if cur else 1,
            "runs": runs, "stats": data, "decisions": lines,
            "runList": sorted((r for r in runs.values() if isinstance(r.get("at"), (int, float))), key=lambda r: r["at"]),
            "idx": {},                   # what the views derive from these (statsview), cleared with them
        }
        facts["tookMs"] = int((time.time() - t0) * 1000)
        with _lock:
            _facts = facts
            _progress.update(phase="", step=len(PHASES))
        return facts


def current() -> dict[str, Any] | None:
    """The last build, or None before the first one is done."""
    with _lock:
        return _facts


def progress() -> dict[str, Any]:
    with _lock:
        return dict(_progress)


def reset() -> None:
    """Forget everything (tests, a data folder that changed)."""
    global _facts, _inputs
    with _lock:
        _facts = None
        _inputs = Inputs()
        stats._memo.clear()


def viewed() -> None:
    """Someone is looking at the stats: keep them fresh for a while, and start the builder if it isn't running."""
    global _viewed
    _viewed = time.time()
    start()
    _wake.set()


def start(warm: bool = True) -> None:
    """Start the background builder (idempotent). warm: build once now, whether or not anyone looks."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, args=(warm,), daemon=True, name="stats-cache")
        _thread.start()


def _loop(warm: bool) -> None:
    first = warm
    while True:
        try:
            if first or (time.time() - _viewed < VIEWED_S):
                if first:
                    usage.ensure_backfill()      # the one-time fill of the ledger from older logs, never in a request
                    _set_progress(0)
                build()
            first = False
        except Exception as e:                    # the stats never stop the board; the next round tries again
            with _lock:
                _progress["error"] = type(e).__name__
        _wake.wait(WATCH_S)
        _wake.clear()


def ensure(wait: float = 0.0) -> dict[str, Any] | None:
    """The facts for a request: the last build at once (a change since is picked up in the background), else the build
    in progress, waited for up to `wait` seconds. None while the first build is not done."""
    viewed()
    cur = current()
    if cur is not None:
        return cur
    end = time.time() + wait
    while time.time() < end:
        time.sleep(0.05)
        cur = current()
        if cur is not None:
            return cur
    return None


def stale() -> bool:
    """Whether the inputs changed since the last build (a rebuild is under way or due)."""
    cur = current()
    if cur is None:
        return True
    try:
        return cur["msgSig"] != _messages_sig() or _inputs.ledger.sig != _stat_sig(usage.LEDGER) \
            or _inputs.decisions.sig != _stat_sig(config.DATA / "decisions.jsonl")
    except OSError:
        return False


def _stat_sig(p: Any) -> tuple[int, int]:
    try:
        st = os.stat(p)
        return (st.st_size, int(st.st_mtime_ns))
    except OSError:
        return (-1, -1)

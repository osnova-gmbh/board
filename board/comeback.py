"""Engines come back by themselves: while an engine's account is marked out (continuity.mark_out), the board tries one
tiny read-only call on it every PROBE_MINUTES and once right after a start, and clears the mark when the call works.

Before this, only a successful run cleared the mark (continuity.clear), and no run starts on an engine that is out:
an account that reset before the time its notice named stayed blocked until then (Codex, 19 Dec: reset early, blocked
until 22 Dec). POST /api/engines/back stays the manual way.

  begin()    at the board's start: the engines it finds marked out keep their waiting threads until their first probe
  tick()     called every round of the board's events loop (orch.WATCHES): probes each engine that is out and due
  probe(e)   one tiny call on e's engine (Engine.ask, read-only, no tools, a temporary folder); True when it answered

Setting (board-settings.json): "continuity": {"probe_minutes": 45}; 0 turns the probe off. One line per engine that
comes back goes to the board's log, the decision log and ORCH's row."""
import logging
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from . import agents, continuity, engines, store

PROBE_MINUTES = 45                    # between two probes of an engine that is still out (the owner: every 30-60 minutes)
MIN_MINUTES, MAX_MINUTES = 30, 60
PROMPT = "Reply with the single word OK."
LOG = logging.getLogger("board.comeback")

_lock = threading.Lock()              # one probe of an engine at a time
_busy: set[str] = set()
_booted: set[str] = set()             # engines probed since this board started (the probe at startup)
AWAIT_SECS = 120                      # how long threads wait at most for that first probe before they move as usual
_awaited: dict[str, float] = {}       # engines this start found marked out and has not probed yet -> until when
STARTED = time.time()                 # a mark older than this start is probed at once; a newer one after the interval


def minutes() -> float:
    """Minutes between probes: the setting, held within 30-60; 0 when the user turned the probe off."""
    raw = continuity.settings().get("probe_minutes", PROBE_MINUTES)
    try:
        m = float(raw)
    except (TypeError, ValueError):
        m = PROBE_MINUTES
    if m <= 0:
        return 0.0
    return min(max(m, MIN_MINUTES), MAX_MINUTES)


def _ask(engine: str) -> tuple[str, dict[str, Any]]:
    """The tiny call: the engine's own read-only one-shot (the decision engine's), in an empty temporary folder."""
    why = agents.engine_missing(engine)
    if why:
        return "", {"error": why}
    driver = engines.get(engine)
    with tempfile.TemporaryDirectory(prefix="board-comeback-", ignore_cleanup_errors=True) as cwd:
        return driver.ask(PROMPT, cwd, summary_thread="comeback")


ASK: Callable[[str], tuple[str, dict[str, Any]]] = _ask


def worked(reply: str, info: dict[str, Any]) -> bool:
    """The call worked: an answer, and no limit, account notice or error with it."""
    if info.get("usage_limit") or info.get("account") or info.get("error"):
        return False
    return bool((reply or "").strip())


def out_engines(now: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    """(account, its mark) for every account marked out right now. Under the lock."""
    now = now or store.now()
    out: list[tuple[str, dict[str, Any]]] = []
    for eng, a in (store.state.get("accounts") or {}).items():
        if isinstance(a, dict) and str(a.get("until") or "") > now:
            out.append((str(eng), a))
    return out


def due(eng: str, mark: dict[str, Any], now_s: float) -> bool:
    """A mark the board found when it started is probed at once; then every minutes() after the last probe, or after
    the engine went out (a mark found while the board runs is not probed right away: the run that set it just failed)."""
    every = minutes()
    if not every:
        return False
    went = continuity._secs(str(mark.get("at") or ""))
    if eng not in _booted and (not went or went < STARTED):
        return True
    last = continuity._secs(str(mark.get("probedAt") or "")) or went
    return not last or now_s - last >= every * 60


def begin() -> None:
    """A mark this board finds at its start may be hours old: no waiting thread moves off that engine before its probe
    has answered (awaited)."""
    if not minutes():
        return
    with store.lock:
        for eng, _ in out_engines():
            if eng in engines.CAPS and wanted(eng):
                _awaited[eng] = time.time() + AWAIT_SECS


def awaited(engine: str) -> bool:
    return _awaited.get(continuity.account(engine), 0) > time.time()


def wait_probed() -> None:
    """Returns once no engine waits for its first probe any more (it answered, or AWAIT_SECS passed)."""
    while True:
        with store.lock:
            now = time.time()
            if not any(until > now for until in _awaited.values()):
                return
        time.sleep(1)


def wanted(eng: str) -> bool:
    """An engine of one of the user's orders (every engine when there is none): one left out gets no call. An engine no
    order can name (the fixture engine of a scratch board) is never left out by them."""
    if eng not in agents.ENGINES:
        return True
    orders = [o for kind in ("work", "orch", "review", "probe", "decider") if (o := continuity.order(kind))]
    return not orders or any(eng in o for o in orders)


def probe(eng: str) -> bool:
    """One tiny call on an engine that is out; clears its mark when it works (unless a newer outage was recorded
    while the call ran). Never under the lock: the call is a subprocess."""
    with _lock:
        if eng in _busy:
            return False
        _busy.add(eng)
    try:
        with store.lock:
            mark = (store.state.get("accounts") or {}).get(eng)
            if not isinstance(mark, dict):
                return False
            gen = continuity.account_generation(eng)
            account = continuity.account(eng)
            before = dict((store.state.get("quota") or {}).get(account) or {})
            started = store.now()
            mark["probedAt"] = started
        _booted.add(eng)
        t0 = time.monotonic()
        try:
            reply, info = ASK(eng)
        except Exception as e:  # a driver that crashed: the engine stays out, the next probe tries again
            reply, info = "", {"error": type(e).__name__}
        ok = worked(reply, info)
        secs = round(time.monotonic() - t0, 1)
        with store.lock:
            mark = (store.state.get("accounts") or {}).get(eng)
            if isinstance(mark, dict):
                mark["probes"] = int(mark.get("probes") or 0) + 1
                mark["probe"] = "ok" if ok else textrules_short(str(info.get("error") or info.get("usage_limit")
                                                                    or info.get("account") or "no answer"))
            cleared = ok and continuity.clear(eng, started_gen=gen, started_at=started)
            if cleared:
                # quota.record replaces each sampled row. Retire only pre-probe readings,
                # even if a concurrent update has the same second-resolution timestamp.
                current = (store.state.get("quota") or {}).get(account) or {}
                for name, row in before.items():
                    if name in current and current[name] is row:
                        del current[name]
                line = f"{eng} is back: a probe call worked before the reset its notice named ({secs} s)"
                store.state.setdefault("restEvents", []).append(
                    {"thread": "BOARD", "kind": "rest",     # events.record_event drops anything about ORCH itself
                     "line": line + "; its threads can run on it again. Nothing for the user to do"})
        if cleared:
            LOG.info("%s", line)
            store.log_decision({"thread": "BOARD", "decision": "engine-back", "engine": eng, "by": "probe",
                                "source": "rule", "reason": line, "was": {k: v for k, v in (mark or {}).items()
                                                                          if k in ("kind", "until", "when", "gen")}})
            store.save_and_push()
            from . import limits
            limits.flush_rest_events()
        return bool(cleared)          # (a probe that failed changes only its own notes: saved with the next save)
    finally:
        with _lock:
            _busy.discard(eng)
            _awaited.pop(eng, None)


def textrules_short(text: str) -> str:
    return " ".join(text.split())[:120]


def tick(now: float | None = None) -> list[str]:
    """Every engine that is out and due is probed, one after the other (an engine whose driver this board doesn't
    have is left to its reset). Returns the engines that came back."""
    now_s = time.time() if now is None else now
    with store.lock:
        todo = [eng for eng, mark in out_engines(continuity._stamp(now_s)) if due(eng, mark, now_s)]
    back: list[str] = []
    for eng in todo:
        if eng not in engines.CAPS:
            _booted.add(eng)
            continue
        if not wanted(eng):
            continue
        if probe(eng):
            back.append(eng)
    return back

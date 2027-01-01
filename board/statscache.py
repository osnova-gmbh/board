"""The stats' precomputed facts: what the stats page reads, kept ready so a request never reads the run ledger, the
decision log, the archive or the state again.

Three inputs, each read once and then only what is new:
- the run ledger (data/usage.jsonl): appended to, so a read goes on from the byte it stopped at; its per-run
  aggregates (tokens, spend, agent turns) were written when each run ended, no run log is opened here;
- the decision log: the current data/decisions.jsonl and the months it was rotated into (decisions-YYYY-MM.jsonl, the
  turn of a month), each read the same way, keeping the lines the stats use;
- the threads and messages in the live state (copied under the lock in a few milliseconds, stats.snapshot) and the
  archive of cleared messages (data/archive, each file read again only when it changed), and the recorded baselines
  (data/baselines).

What is derived from them (the decisions that reached the user, reviews, pull requests, token shares) is built by a
background thread: once when the board starts, then again whenever an input changed and someone looked at the stats
lately. A request only reads the last build, and says how old it is. Before the first build is done it reports its
phase and progress instead, so the page can show them.
"""
from __future__ import annotations

import gc
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import cleanup, config, engines, periods, stats, store, usage, measurements, generations, quality

# the lines of the decision log the stats read: the metrics' (stats.py) and the period numbers' (periods.py)
DECISION_MARKS = ('"ask-user"', '"pause"', '"park"', '"complete"', '"failover"', '"not-repeated"', '"review-',
                  '"cost_usd"', '"cloud-merge"', '"trunk-pr-merged"')
# the lines the decider split and the refusal count read (scorecard.py): the engine's own entries, a supervisor's, a refusal
SPLIT_KEYS = ("_at", "at", "thread", "decision", "source", "by", "verdict", "check")
# the fields of an engine call line the token table and the scorecard read (tokenstats.window): the rest stays on disk
CALL_KEYS = ("ev", "at", "callId", "kind", "engine", "model", "use", "cost", "serviceTier", "usageStatus", "spend",
             "outcome", "thread", "gen", "exp", "arm", "where", "effort", "repo")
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
_building = False             # a build is reading or deriving (not one that found nothing changed)
FRESH_WAIT_S = 0.4            # how long a request whose inputs changed waits for the rebuild it woke


class Tail:
    """A file that is only appended to, read from where the last read stopped. A file that got shorter (rewritten,
    restored) is read again from its start."""

    def __init__(self, path_fn: Any) -> None:
        self.path_fn = path_fn
        self.offset = 0
        self.identity: tuple[int, int] | None = None
        self.sig: tuple[int, int] = (-1, -1)

    def read(self) -> tuple[list[str], bool]:
        """(the new complete lines, whether the file was read again from the start)."""
        p = self.path_fn()
        try:
            st = os.stat(p)
        except OSError:
            self.offset, self.sig = 0, (-1, -1)
            return [], True
        identity = (st.st_dev, st.st_ino)
        again = (self.identity not in (None, identity) or st.st_size < self.offset
                 or (st.st_size == self.offset and self.sig[1] != st.st_mtime_ns))
        self.identity = identity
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
    """The ledger's runs and the decision log's lines (every month's file), kept up to date by reading what was
    appended."""

    def __init__(self) -> None:
        self.extra: dict[Any, Any] = {}       # a raw ledger (generations) -> {its file: (tail, its rows)}
        # a measurement ledger -> {its file: (tail, the latest observation of each (metric, eventId) in that file)}
        self.unique_files: dict[Any, dict[Path, tuple[Tail, dict[tuple[str, str], dict[str, Any]]]]] = {}
        self.unique_version = 0               # bumped whenever one of those files gave something new
        self.quality_memo: tuple[Any, list[dict[str, Any]]] | None = None
        self.calls: list[dict] = []
        self.ledger = Tail(lambda: usage.LEDGER)
        self.files: dict[str, tuple[Tail, list[dict[str, Any]]]] = {}      # a decision log file -> its tail and its lines
        self.split: dict[str, list[dict[str, Any]]] = {}                    # a decision log file -> its lines for the split
        self.runs: dict[str, dict[str, Any]] = {}
        # each timed run's own share (usage.resolve_own_runs), kept between builds: a run's share depends only on the
        # runs of its stream (engine, session or thread), so only the streams a new ledger line touched are worked again
        self.own: dict[str, Any] = {}
        self.own_stream: dict[str, tuple[str, str]] = {}
        self.own_members: dict[tuple[str, str], set[str]] = {}
        self.own_dirty: set[str] = set()
        self.own_all = True
        self._own_view: dict[str, Any] | None = None        # the last answer of own_runs, while nothing changed
        self.changed = 0                  # bumped whenever either got something new
        self.decisions_version = 0        # bumped whenever a decision log file changed
        self.ledger_version = 0           # bumped whenever the run ledger changed
        self._split_memo: tuple[int, list[dict[str, Any]]] = (-1, [])
        self._lines_memo: tuple[int, list[dict[str, Any]]] = (-1, [])

    @property
    def split_lines(self) -> list[dict[str, Any]]:
        """Every file's lines for the split, as one list: the same list object until a decision log file changes, so a
        build after one that read the same log keeps what it worked out from it (scorecard.carry_memo)."""
        if self._split_memo[0] != self.decisions_version:
            self._split_memo = (self.decisions_version, [d for ls in self.split.values() for d in ls])
        return self._split_memo[1]

    @property
    def lines(self) -> list[dict[str, Any]]:
        """Every file's metric lines, as one list, kept the same way as split_lines."""
        if self._lines_memo[0] != self.decisions_version:
            self._lines_memo = (self.decisions_version, [d for _t, ls in self.files.values() for d in ls])
        return self._lines_memo[1]

    def observations(self, ledger: Path, paths: list[Path] | None = None) -> list[dict[str, Any]]:
        if paths is None:
            paths = [*sorted(ledger.parent.glob(ledger.stem + "-????-??.jsonl")), ledger]
        old = self.extra.get(ledger, {})
        self.extra[ledger] = current = {}
        for path in paths:
            tail, rows = old.get(path, (Tail(lambda path=path: path), []))
            lines, reset = tail.read()
            if reset:
                rows = []
            for line in lines:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        rows.append(row)
                except ValueError:
                    continue
            current[path] = tail, rows
        return [r for _, rows in current.values() for r in rows]

    def unique_observations(self, ledger: Path, paths: list[Path] | None = None) -> list[dict[tuple[str, str], dict[str, Any]]]:
        """The ledger's files (by default the current one and the months it was rotated into), each reduced as it is
        read to the latest observation of each (metric, eventId): the raw rows are never kept. A file no longer named
        (a live day that expired) is let go. Returns the files' reductions, in file order."""
        if paths is None:
            paths = [*sorted(ledger.parent.glob(ledger.stem + "-????-??.jsonl")), ledger]
        old = self.unique_files.get(ledger, {})
        self.unique_files[ledger] = current = {}
        if set(old) - set(paths):
            self.unique_version += 1
        for path in paths:
            tail, latest = old.get(path, (Tail(lambda path=path: path), {}))
            lines, reset = tail.read()
            if reset and latest:
                latest = {}
                self.unique_version += 1
            if lines:
                self.unique_version += 1
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    measurements.merge_unique(latest, row)
            current[path] = tail, latest
        return [latest for _, latest in current.values()]

    def quality(self, ledger: Path, live: list[Path]) -> list[dict[str, Any]]:
        """measurements.unique over the measurement ledger's files and the live days, in that order, from the files'
        reductions: the same rows, kept once."""
        parts = [*self.unique_observations(ledger), *self.unique_observations(live[0].parent, live)]
        key = (self.unique_version, str(ledger), tuple(live))
        if self.quality_memo is not None and self.quality_memo[0] == key:
            return self.quality_memo[1]
        combined: dict[tuple[str, str], dict[str, Any]] = {}
        for latest in parts:
            if not combined:
                combined = dict(latest)
                continue
            for r in latest.values():
                measurements.merge_unique(combined, r)
        rows = sorted(combined.values(), key=lambda r: r["at"])
        self.quality_memo = (key, rows)
        return rows

    @staticmethod
    def _stream(rid: str, r: dict[str, Any]) -> tuple[str, str]:
        """The stream resolve_own_runs differences a run within; a run it never differences is a stream of its own."""
        if r.get("suspect") or usage.codex_unreported(r):
            return "", rid
        return str(r.get("engine") or engines.CLAUDE), str(r.get("session") or r.get("thread") or rid)

    def own_runs(self) -> dict[str, Any]:
        """usage.resolve_own_runs over the timed runs, working again only the streams of runs changed since the last call."""
        def timed(r: dict[str, Any] | None) -> bool:
            return r is not None and isinstance(r.get("at"), (int, float))

        if not self.own_all and not self.own_dirty and self._own_view is not None:
            return self._own_view                # nothing changed: the same answer, the same object

        if self.own_all:
            runs = {rid: r for rid, r in self.runs.items() if timed(r)}
            affected: set[str] = set(self.own)
            self.own, self.own_stream, self.own_members = {}, {}, {}
        else:
            streams = set()
            for rid in self.own_dirty:
                if rid in self.own_stream:
                    streams.add(self.own_stream[rid])
                r = self.runs.get(rid)
                if timed(r):
                    streams.add(self._stream(rid, r))           # type: ignore[arg-type]
            affected = set(self.own_dirty)
            for stream in streams:
                affected |= self.own_members.get(stream, set())
            runs = {rid: self.runs[rid] for rid in affected if timed(self.runs.get(rid))}
        for rid in affected:
            self.own.pop(rid, None)
            old = self.own_stream.pop(rid, None)
            if old is not None:
                members = self.own_members.get(old)
                if members is not None:
                    members.discard(rid)
                    if not members:
                        del self.own_members[old]
        if runs:
            self.own.update(usage.resolve_own_runs(runs))
            for rid, r in runs.items():
                stream = self._stream(rid, r)
                self.own_stream[rid] = stream
                self.own_members.setdefault(stream, set()).add(rid)
        self.own_dirty.clear()
        self.own_all = False
        self._own_view = dict(self.own)
        return self._own_view

    def update(self, progress: Any = None) -> bool:
        """Read what is new; True when something was."""
        if progress:
            progress(0)
        new, again = self.ledger.read()
        if again:
            self.calls.clear()
            self.runs = {}
            self.own_all = True
        touched = set()
        for line in new:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("ev") in ("call", "call-use", "call-end"):
                self.calls.append({k: r[k] for k in CALL_KEYS if k in r})
            rid = usage.merge_row(self.runs, r)
            if rid and rid != "backfill":
                touched.add(rid)
        for rid in touched:
            if rid in self.runs:
                usage.settle(self.runs[rid])
        self.own_dirty |= touched
        if progress:
            progress(1)
        moved = bool(new or again)
        if moved:
            self.ledger_version += 1
        paths = [str(p) for p in store.log_files(config.DATA)]
        for gone in [p for p in self.files if p not in paths]:        # a file that was renamed (the month turned)
            del self.files[gone]
            self.split.pop(gone, None)
            moved = True
            self.decisions_version += 1
        for p in paths:
            tail, lines = self.files.setdefault(p, (Tail(lambda p=p: p), []))
            new_d, again_d = tail.read()
            sp = self.split.setdefault(p, [])
            if again_d:
                lines.clear()
                sp.clear()
            for line in new_d:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                d["_at"] = store.ts(d.get("at"))
                decision = str(d.get("decision") or "")
                source = str(d.get("source") or d.get("by") or "")
                if (source in ("engine", "orchestrator") or source.startswith("supervisor:")
                        or decision.endswith("-refused") or decision == "queue-gave-up" or d.get("verdict") == "deny"):
                    sp.append({k: d[k] for k in SPLIT_KEYS if k in d})
                if any(m in line for m in DECISION_MARKS):
                    lines.append(d)
            moved = moved or bool(new_d or again_d)
            if new_d or again_d:
                self.decisions_version += 1
        if progress:
            progress(2)
        if moved:
            self.changed += 1
        return moved


_inputs = Inputs()


def _messages_sig() -> tuple[int, int, int, int, int]:
    """Cheap fingerprint of what the metrics read of the state: how many messages, how many answered, the permission
    cards (their times, whether the board answered them and by what) and sized threads. Counted under the lock
    without copying anything."""
    from . import store
    with store.lock:
        msgs = store.state.get("messages") or []
        answered = 0
        for m in msgs:
            if m.get("answeredAt"):
                answered += 1
        ths = store.state.get("threads") or {}
        sized = sum(1 for t in ths.values() if t.get("size"))
        perms = store.state.get("permissions") or []
        cards = hash(tuple((p.get("at"), p.get("auto"), p.get("by")) for p in perms))
        return (len(msgs), answered, len(perms), sized, cards)


def _stat_sig(p: Any) -> tuple[int, int]:
    try:
        st = os.stat(p)
        return (st.st_size, int(st.st_mtime_ns))
    except OSError:
        return (-1, -1)


def _input_sig() -> tuple[Any, ...]:
    """The files the facts are built from, by size and time: the ledger, every decision log file, the archive and the
    baselines."""
    def folder(d: Any, pattern: str) -> tuple[Any, ...]:
        try:
            return tuple((p.name, *_stat_sig(p)) for p in sorted(d.glob(pattern)))
        except OSError:
            return ()
    from . import payload
    return (payload.feed.stats_version, folder(quality.LEDGER.parent, "quality*.jsonl"),
            folder(generations.LEDGER.parent, "generations*.jsonl"), _stat_sig(usage.LEDGER), tuple((p.name, *_stat_sig(p)) for p in store.log_files(config.DATA)),
            folder(config.DATA / "archive", "*.json"), folder(periods._dir(), "*.json"))


def _set_progress(phase: int, **extra: Any) -> None:
    with _lock:
        _progress.update(phase=PHASES[min(phase, len(PHASES) - 1)], step=phase + 1, **extra)


def build(force: bool = False) -> dict[str, Any]:
    """Bring the facts up to date; returns them. One build at a time (the others wait and get its result)."""
    global _facts, _building
    with _build_lock:
        with _lock:
            cur = _facts
        sig, insig = _messages_sig(), _input_sig()
        if cur is not None and not force and cur["msgSig"] == sig and cur["inSig"] == insig:
            return cur                    # nothing it is built from changed: the snapshot is current, however old
        _building = True
        # the build makes millions of short-lived containers next to millions of long-lived ones: the cyclic collector
        # would walk the long-lived ones again and again (a third of the build). Reference counting still frees them.
        collecting = gc.isenabled()
        gc.disable()
        try:
            return _build(cur, sig, insig)
        finally:
            if collecting:
                gc.enable()
            _building = False


def _build(cur: dict[str, Any] | None, sig: Any, insig: Any) -> dict[str, Any]:
    global _facts
    _inputs.update(lambda i: _set_progress(i))
    t0 = time.time()
    _set_progress(2)
    if cur is not None and cur.get("ledgerVersion") == (id(_inputs), _inputs.ledger_version):
        runs, run_list = cur["runs"], cur["runList"]                  # the ledger did not change: the same runs
    else:
        runs = {rid: dict(r) for rid, r in _inputs.runs.items()}      # the facts never change after a build
        run_list = sorted((r for r in runs.values() if isinstance(r.get("at"), (int, float))), key=lambda r: r["at"])
    lines = _inputs.lines
    split_lines = _inputs.split_lines
    snap = stats.snapshot()
    snap["messages"] = stats._messages(snap)         # the cleared messages too (data/archive): a cleared thread's
    _set_progress(3)                                  # decisions and reviews still count
    own = _inputs.own_runs()                         # each run's own share: only the streams that changed are worked again
    data = stats.gather(snap, runs, lines, resolved=own)
    facts: dict[str, Any] = {
        "at": time.time(), "tookMs": 0, "msgSig": sig, "inSig": insig, "baselines": periods.read_baselines(), "version": (cur["version"] + 1) if cur else 1,
        "runs": runs, "stats": data, "decisions": lines, "splitLines": split_lines, "ownRuns": own,
        "runList": run_list, "ledgerVersion": (id(_inputs), _inputs.ledger_version),
        "idx": {},                   # what the views derive from these (statsview), cleared with them
    }
    from . import scorecard
    live = measurements.live_files(quality.LEDGER, facts["at"])
    facts["quality"] = _inputs.quality(quality.LEDGER, live)
    facts["qualityByMetric"] = (cur["qualityByMetric"] if cur is not None and cur.get("quality") is facts["quality"]
                                else measurements.group_by_metric(facts["quality"]))
    facts["gens"] = {r["gen"]: {k: r.get(k) for k in ("commit","dirty","policy_sig","prompts_hash","skills_verified")}
                     for r in _inputs.observations(generations.LEDGER) if isinstance(r.get("gen"), str)}
    facts["legacy"] = quality.summary()
    facts["usage"] = usage.summary_with_compaction()
    facts["cleanup"] = cleanup.totals()
    scorecard.carry_memo(cur, facts)          # what the last build worked out from lists this one still holds
    scorecard.prepare(facts, snap["threads"], [r for r in _inputs.calls if r["ev"] in ("call", "call-end")],
                      [r for r in _inputs.calls if r["ev"] == "call-use"])
    facts["tookMs"] = int((time.time() - t0) * 1000)
    with _lock:
        _progress.pop("error", None)
        _facts = facts
        _progress.update(phase="", step=len(PHASES))
    return facts


def current() -> dict[str, Any] | None:
    """The last build, or None before the first one is done."""
    with _lock:
        return _facts


def progress() -> dict[str, Any]:
    with _lock:
        return dict(_progress, rebuilding=_building)


def rebuilding() -> bool:
    """Whether a build is reading or deriving right now (a refresh in progress)."""
    return _building


def reset() -> None:
    """Forget everything (tests, a data folder that changed)."""
    global _facts, _inputs
    with _lock:
        _facts = None
        _inputs = Inputs()
        stats.clear_memos()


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
                if first and not store.CANARY:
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
        # inputs changed since: the builder was just woken; a quick rebuild is waited for, briefly, so the first look
        # after a change already shows it. A longer one is not: the last build answers and the page asks again.
        if wait > 0 and stale():
            end = time.time() + min(wait, FRESH_WAIT_S)
            while time.time() < end:
                time.sleep(0.05)
                newer = current()
                if newer is not None and newer is not cur:
                    return newer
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
    return cur["msgSig"] != _messages_sig() or cur["inSig"] != _input_sig()

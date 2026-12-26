"""The run ledger and the usage dashboard's numbers.

One line per agent run goes into data/usage.jsonl: a "start" line when the run starts (thread, run id, engine, model,
effort, local or cloud, folder and repository, kind), an "update" line when its log says more (the model Claude
reports in its first line) and an "end" line when it ends (outcome, cost). The lines of one run are merged on read.
Runs from before the ledger are filled in once from data/logs, state.json and data/archive (backfill); a field the
backfill had to guess is named in the run's "guessed" list.

stats() turns the ledger into counts for the page: runs and threads per hour or day, broken down by one dimension and
filtered by the others. It never returns prompts, answers or anything else a run said. Cost is kept in the ledger as the run reported it
(for Claude that is the conversation's running total, not the run's own share), so the page does not add it up.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

from . import config, engines, generations, pricing, store
from .db import SqliteBoardStore
from .engines import events

LEDGER = config.DATA / "usage.jsonl"
DIMS = ("engine", "model", "effort", "repo", "where", "kind", "serviceTier")
GUESS_FIELD = {"repo": "cwd"}                  # a repository is a guess when the folder it comes from is
PERIODS = {"day": (24, 3600), "week": (7, 86400), "month": (30, 86400)}   # buckets, seconds per bucket
_lock = threading.Lock()
_cache_lock = threading.Lock()
_repo_cache: dict[str, str] = {}
_active: dict[str, dict[str, Any]] = {}


class _LedgerCacheEntry:
    __slots__ = ("filled", "identity", "line_count", "measured_calls", "offset", "paid_calls", "runs", "sig", "summary", "tail_row")

    def __init__(self) -> None:
        self.identity: tuple[int, int] | None = None
        self.offset = 0
        self.sig: tuple[int, int] = (-1, -1)
        self.runs: dict[str, dict[str, Any]] = {}
        self.filled = False
        self.paid_calls: dict[str, dict[str, Any]] = {}
        self.measured_calls: dict[str, dict[str, Any]] = {}
        self.line_count = 0
        self.tail_row: tuple[int, dict[str, Any]] | None = None
        self.summary: dict[str, Any] | None = None

    def reset(self) -> None:
        self.offset = 0
        self.sig = (-1, -1)
        self.runs = {}
        self.filled = False
        self.paid_calls = {}
        self.measured_calls = {}
        self.line_count = 0
        self.tail_row = None
        self.summary = None


_ledger_cache: dict[str, _LedgerCacheEntry] = {}


def now_s() -> float:
    return time.time()


def _append(rows: Iterable[dict[str, Any]]) -> None:
    with _lock, open(LEDGER, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            if r.get("ev") == "start" and not r.get("backfilled"):
                _active[r["run"]] = dict(r)
            elif r.get("ev") == "update" and r.get("run") in _active:
                merge_row(_active, r)


def _safe(fn: Callable[[], Any]) -> Any:
    """The ledger never stops a run: a write that fails is skipped."""
    try:
        return fn()
    except Exception:
        return None


# ---- what a run is -------------------------------------------------------------------------------------------------

def repo_of(cwd: str) -> str:
    """'owner/name' of the folder's GitHub (or other) origin, else the folder's own name. Cached per folder."""
    cwd = str(cwd or "")
    if not cwd:
        return "(no folder)"
    if cwd in _repo_cache:
        return _repo_cache[cwd]
    name = _repo_name(_origin_url(cwd))
    if not name:
        p = pathlib.PureWindowsPath(cwd) if "\\" in cwd or ":" in cwd else pathlib.PurePosixPath(cwd)
        parts = [x for x in p.parts if x not in ("\\", "/")]
        if ".worktrees" in parts:                   # a worktree: the repository folder above it
            parts = parts[:parts.index(".worktrees")]
        name = "folder: " + (parts[-1] if parts else cwd)
    _repo_cache[cwd] = name
    return name


def _origin_url(cwd: str) -> str:
    """The folder's remote "origin" URL, read from its git config (no git process: the ledger is written while a run
    starts). A worktree's .git file points at its repository's config."""
    try:
        given = pathlib.Path(cwd)
        if not given.is_absolute():               # never resolved against the board's own folder
            return ""
        here = given.resolve()
        for d in (here, *here.parents):
            g = d / ".git"
            if g.is_dir():
                cfg = g / "config"
            elif g.is_file():
                line = g.read_text(encoding="utf-8", errors="replace").strip()
                if not line.startswith("gitdir:"):
                    return ""
                gd = (d / line[7:].strip()).resolve()
                common = gd / "commondir"
                base = (gd / common.read_text(encoding="utf-8").strip()).resolve() if common.is_file() else gd
                cfg = base / "config"
            else:
                continue
            text = cfg.read_text(encoding="utf-8", errors="replace") if cfg.is_file() else ""
            m = re.search(r'(?ms)^\s*\[remote\s+"origin"\]\s*$(.*?)(?=^\s*\[|\Z)', text)
            u = re.search(r"(?m)^\s*url\s*=\s*(\S+)", m.group(1)) if m else None
            return u.group(1) if u else ""
    except OSError:
        return ""
    return ""


SCP_RE = re.compile(r"^(?:[^@/\s]+@)?([^@/:\s]+):(?!/)(.+)$")


def _repo_name(url: str) -> str:
    """'https://github.com/o/r.git' or 'git@github.com:o/r.git' -> 'o/r'. Never a sign-in: whatever stands before the
    host's '@' is dropped, and never the host. A local path, or an address with no owner, gives '' (the folder's name
    is shown then)."""
    u = url.strip()
    if "://" in u:
        try:
            sp = urlsplit(u)                            # the sign-in is netloc's userinfo: only the path is used
            host = sp.hostname
        except ValueError:
            return ""
        if sp.scheme.lower() == "file" or not host:
            return ""
        path = sp.path
    else:
        m = SCP_RE.match(u)                             # scp form: [user@]host:owner/name
        if not m or len(m.group(1)) == 1:               # no host, or a drive letter (C:/repos/x)
            return ""                                   # a local path (C:/repos/x, /srv/x, ../x)
        path = m.group(2)
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [x for x in path.split("/") if x]
    if len(parts) < 2 or not all(clean_repo(x) and ":" not in x for x in parts[-2:]):
        return ""
    return "/".join(parts[-2:])


def kind_of(tid: str, t: dict[str, Any]) -> str:
    if tid == "ORCH":
        return "orchestrator"
    k = t.get("kind")
    return k if k in ("review", "probe") else "work"


def engine_of(t: dict[str, Any]) -> str:
    if t.get("cloud"):
        from . import cloud
        return cloud.provider(t)
    return str(t.get("engine") or engines.CLAUDE)


def model_of(t: dict[str, Any]) -> str:
    """The model the board asks for; a Claude run's first log line says which it really runs on (see seen())."""
    e = engine_of(t)
    if t.get("cloud"):
        from . import cloud
        return cloud.model(t)
    if e == engines.CODEX:
        return config.codex_model(t) or "codex (default)"
    if e == engines.PI:
        return config.pi_model(t)
    if e == engines.ANTIGRAVITY:
        return config.agy_model(t) or "antigravity (default)"
    if e == engines.FIXTURE:
        from .engines import fixture_agent
        return fixture_agent.model_of(t)
    from . import agents
    return agents.claude_model(str(t.get("id") or ""), t)     # local Claude: its --model (agents.claude_args)


def effort_of(t: dict[str, Any]) -> str:
    """The effort a run is started with: every local engine gets the thread's (Claude as --effort takes it). Claude Cloud
    also accepts effort. Native Codex Cloud exec leaves it to the service."""
    if t.get("cloud") and engine_of(t) != engines.CLAUDE:
        return CLOUD_EFFORT
    if engine_of(t) == engines.CLAUDE:
        from . import agents
        return agents.thread_effort(str(t.get("id") or ""), t)     # its size's, or its brief's (agents.thread_effort)
    return str(t.get("effort") or "high")


# What a run's own command line asks for: the engine, the model and the effort. Every agent the board starts (a work
# thread, a review, the orchestrator and its intake, a probe, a compaction, the decider, a summary) has them recorded
# from the arguments it really got, never from the thread's settings; the engine's own report (Claude's first line,
# Codex's session file, Pi's state) is added when it comes (see seen()).
UNSET = ("", "default", "(default)", "unknown", "(unknown)")
# Legacy cloud configurations did not set effort. Preserve that fact on historical runs. The
# one value missing() accepts that names no effort, so a cloud run says so plainly instead of leaving it open.
CLOUD_EFFORT = "unknown (cloud)"


def facts_of(argv: list[Any], cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """{engine, model, effort} from an agent's command line. cfg: a runner's run.json (steer_runner.py, codex_runner.py),
    which holds the agent's own command line (argv) or, for codex_runner.py, its model and effort. A value the command
    line doesn't set is '' (missing() names it)."""
    def flag(a: list[str], *names: str) -> str:
        for n in names:
            if n in a[:-1]:
                return str(a[a.index(n) + 1])
        return ""
    cfg = cfg or {}
    engine = str(cfg.get("engine") or (engines.CODEX if cfg.get(engines.CODEX) else ""))
    if engine == engines.CODEX:                            # codex_runner.py: turn/start takes its model and effort
        return {"engine": engines.CODEX, "model": str(cfg.get("model") or ""), "effort": str(cfg.get("effort") or ""),
                "serviceTier": str(cfg.get("tier") or "normal")}
    a = [str(x) for x in (cfg.get("argv") or argv or [])]
    exe = pathlib.PurePath(a[0]).name.lower() if a else ""
    if engine == engines.FIXTURE or (not engine and any("fixture_agent" in x for x in a)):
        return {"engine": engines.FIXTURE, "model": flag(a, "--model") or "fixture-mixed", "effort": flag(a, "--effort") or "high"}
    if engine == engines.PI or (not engine and "--thinking" in a):
        return {"engine": engines.PI, "model": flag(a, "--model"), "effort": flag(a, "--thinking")}
    if engine == engines.ANTIGRAVITY or (not engine and exe.startswith("agy")):
        from .engines import antigravity
        model = flag(a, "--model")
        suffix = antigravity.MODEL_EFFORT.search(model)   # a slug that ends in its effort ("...-low") takes no --effort
        return {"engine": engines.ANTIGRAVITY, "model": model, "effort": flag(a, "--effort") or (suffix.group(0)[1:] if suffix else "")}
    if engine == engines.CLAUDE or exe.startswith(engines.CLAUDE) or (a and a[0] == config.CLAUDE):
        return {"engine": engines.CLAUDE, "model": flag(a, "--model"), "effort": flag(a, "--effort")}
    if exe.startswith(engines.CODEX) or a[1:2] == ["exec"]:
        effort = next((x.split("=", 1)[1] for x in a if x.startswith("model_reasoning_effort=")), "")
        tier = next((x.split("=", 1)[1] for x in a if x.startswith("service_tier=")), "normal")
        return {"engine": engines.CODEX, "model": flag(a, "-m", "--model"), "effort": effort, "serviceTier": tier}
    return {"engine": "", "model": "", "effort": ""}            # no agent the board knows: nothing to record


def missing(row: dict[str, Any]) -> list[str]:
    """Which of model and effort a run's record leaves open ('', "default", "codex (default)", ...): a run must say
    both."""
    out = []
    for k in ("model", "effort"):
        v = str(row.get(k) or "").strip().lower()
        if k == "effort" and v == CLOUD_EFFORT:
            continue                                 # a platform limit, said as such (CLOUD_EFFORT)
        if v in UNSET or v.endswith("default)"):
            out.append(k)
    return out


def header(facts: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The first line of a run's log: the engine, model and effort its command line asks for ({} for a program that
    is no agent)."""
    if not facts.get("engine"):
        return {}
    row = {"type": "board.run", "engine": facts.get("engine") or "", "model": facts.get("model") or "",
           "effort": facts.get("effort") or "", "from": "command line", **extra}
    if facts.get("serviceTier") in pricing.TIERS:
        row["serviceTier"] = facts["serviceTier"]
    gone = missing(row)
    if gone:
        row["missing"] = gone
    return row


def record_start(tid: str, run_id: str, t: dict[str, Any], msg: dict[str, Any] | None = None,
                 engine: str | None = None, model: str | None = None, effort: str | None = None,
                 kind: str | None = None, serviceTier: str | None = None, started_at: float | None = None) -> None:
    """A run's "start" line. engine, model and effort: what its command line asks for (facts_of); given, they are
    recorded as they are, also when empty (missing() then names them), never filled in from the thread's settings."""
    def go():
        cwd = str(t.get("cwd") or "")
        row: dict[str, Any] = {"ev": "start", "run": run_id, "thread": tid, "at": started_at if started_at is not None else now_s(),
               "engine": engine or engine_of(t),
               "model": model if model is not None else model_of(t),
               "effort": effort if effort is not None else effort_of(t),
               "where": "cloud" if t.get("cloud") else "local", "cwd": cwd, "repo": repo_of(cwd),
               "kind": kind or kind_of(tid, t)}
        if t.get("uuid"):
            row["threadUuid"] = t["uuid"]
        if t.get("id") and t["id"] != tid:
            row["threadDisplayId"] = t["id"]
        if t.get("reviewOf"):
            row["budget_thread"] = t["reviewOf"]
        if row["engine"] == engines.CODEX:
            row["requestedModel"] = row["model"]
            # The requested tier; "normal" when the launch sends none (a cloud launch has no tier to send).
            row["serviceTier"] = serviceTier if serviceTier in pricing.TIERS else "normal"
        row.update(episodeId=t.get("episodeId") or t.get("id") or tid, size=t.get("size") or t.get("sizeEstimate"),
                   sizeSource="triage" if t.get("size") else "estimate", runPurpose="rework" if (msg or {}).get("reviewFix") else (msg or {}).get("runPurpose"))
        if msg and msg.get("id"):
            row["msg"] = msg["id"]
        # what of the thread's brief its engine left out or ran weaker (board/brief.py), so the stats show what ran
        notes = [*(t.get("briefNotes") or []), *((t.get("runNotes") or []) if row["engine"] == engines.CLAUDE else [])]
        if notes:
            row["notes"] = notes
        if gen := _safe(generations.record):
            row["gen"] = gen
        gone = missing(row)
        if gone:
            row["missing"] = gone
        _append([row])
        _safe(lambda: _record_run_lifecycle(row, "process-started", row["at"]))
    _safe(go)


def _record_run_lifecycle(facts: dict[str, Any], kind: str, at: float, *, outcome: str | None = None) -> None:
    if not facts.get("threadUuid"):
        return
    repository = store.board_store()
    if isinstance(repository, SqliteBoardStore):
        repository.lifecycle_run(facts, kind, at, outcome=outcome)


def record_first_activity(run_id: str) -> None:
    with _lock:
        facts = _active.get(run_id, {}).copy()
    _safe(lambda: _record_run_lifecycle(facts, "first-model-activity", now_s()))


def record_call(kind: str, facts: dict[str, Any], cwd: str = "", thread: str = "", call_id: str | None = None) -> str:
    """A short engine call that is no thread's run (the decider, a summary): its engine, model and effort as its
    command line says. Kept as "call" lines, which load() and the dashboard's run counts leave out."""
    cid = str(call_id or uuid.uuid4().hex)
    def go():
        row = {"ev": "call", "kind": kind, "at": now_s(), "engine": facts.get("engine") or "",
               "model": facts.get("model") or "", "effort": facts.get("effort") or "", "cwd": str(cwd or "")}
        got = facts.get("reported")
        rep: dict[str, Any] = got if isinstance(got, dict) else {}
        for k in ("model", "effort"):            # the engine's own report wins over what was asked for
            if rep.get(k):
                row[k] = str(rep[k])
        if row["engine"] == engines.CODEX:
            row["requestedModel"] = str(facts.get("model") or "")
            if rep.get("model"):
                row["servedModel"] = str(rep["model"])
            if facts.get("serviceTier") in pricing.TIERS:
                row["serviceTier"] = facts["serviceTier"]
        if [k for k in ("model", "effort") if rep.get(k)]:
            row["reported"] = [k for k in ("model", "effort") if rep.get(k)]
        if isinstance(facts.get("cost_usd"), (int, float)):
            row["cost"] = facts["cost_usd"]
        if thread:
            row["thread"] = thread
        gone = missing(row)
        if gone:
            row["missing"] = gone
        row.update(callId=cid, gen=generations._last)
        _append([row])
    _safe(go)
    return cid


def record_call_use(kind: str, facts: dict[str, Any], tc: TokenCount, thread: str = "", call_id: str = "") -> None:
    """What a short engine call (the decider, a summary, the cloud helper) used, once its output is read: a "call-use"
    line with the same use (by model) a run's end line carries. A call that reports nothing leaves no line."""
    def go():
        got = tc.fields()
        if not got.get("use"):
            return
        asked = str(facts.get("model") or "")
        use = {(m or asked): v for m, v in got["use"].items()}
        row = {"ev": "call-use", "kind": kind, "at": now_s(), "engine": facts.get("engine") or "", "model": asked,
               "tokens": got.get("tokens"), "use": use}
        for key in ("serviceTier", "usageStatus"):
            if key in got:
                row[key] = got[key]
        if thread:
            row["thread"] = thread
        if got.get("spend") is not None:
            row["spend"] = got["spend"]
        row.update(callId=call_id, gen=generations._last)
        _append([row])
    _safe(go)


def record_call_end(call_id: str, kind: str, facts: dict[str, Any], outcome: str = "error", reason: str = "",
                    thread: str = "") -> None:
    """Record that a helper call finished without usage telemetry (failed, rate-limited, or empty reply)."""
    if not call_id:
        return
    def go():
        row: dict[str, Any] = {"ev": "call-end", "callId": call_id, "at": now_s(), "kind": kind,
                               "engine": facts.get("engine") or "", "outcome": str(outcome or "error")}
        if reason:
            row["reason"] = str(reason)[:160]
        if thread:
            row["thread"] = thread
        _append([row])
    _safe(go)


def record_call_cost(call_id: str, cost: Any, engine: str, thread: str = "") -> None:
    """Attach measured paid spend without recording a second helper invocation."""
    if not isinstance(cost, (int, float)):
        return
    row = {"ev": "call-cost", "callId": call_id, "at": now_s(), "engine": engine, "cost": cost}
    if thread:
        row["thread"] = thread
    _safe(lambda: _append([row]))


def _sync_ledger(path: pathlib.Path | None = None, *, want_runs: bool = True, want_calls: bool = True,
                 want_summary: bool = False) -> tuple[dict[str, dict[str, Any]], bool, list[dict[str, Any]], dict[str, Any] | None]:
    """Incrementally read and cache merged ledger runs, paid calls, and summary by file identity/mtime/size."""
    p = path or LEDGER
    key = str(p)
    try:
        st = os.stat(p)
    except OSError:
        with _cache_lock:
            _ledger_cache.pop(key, None)
        return {}, False, [], (_build_summary({}, []) if want_summary else None)
    identity = (st.st_dev, st.st_ino)
    sig = (st.st_size, int(st.st_mtime_ns))
    with _cache_lock:
        entry = _ledger_cache.get(key)
        if entry is None:
            if len(_ledger_cache) >= 16:
                _ledger_cache.clear()
            entry = _ledger_cache[key] = _LedgerCacheEntry()
        if not (entry.identity == identity and entry.sig == sig):
            again = (entry.identity not in (None, identity) or st.st_size < entry.offset
                     or (st.st_size == entry.offset and entry.sig[1] != sig[1]))
            entry.identity = identity
            if again:
                entry.reset()
            entry.tail_row = None
            if st.st_size > entry.offset:
                with open(p, "rb") as f:
                    f.seek(entry.offset)
                    data = f.read()
                end = data.rfind(b"\n")
                complete = data[:end + 1] if end >= 0 else b""
                trailing = data[end + 1:] if end >= 0 else data
                touched: set[str] = set()
                if complete:
                    for line in complete.decode("utf-8", errors="replace").splitlines():
                        idx = entry.line_count
                        entry.line_count += 1
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(r, dict):
                            continue
                        if r.get("ev") in {"call", "call-cost"} and isinstance(r.get("cost"), (int, float)):
                            entry.paid_calls[str(r.get("callId") or f"legacy:{idx}")] = r
                        if r.get("ev") == "call-use" and r.get("use"):
                            entry.measured_calls.setdefault(str(r.get("callId") or f"legacy-use:{idx}"), r)
                        rid = merge_row(entry.runs, r)
                        if rid == "backfill":
                            entry.filled = True
                        elif rid:
                            touched.add(rid)
                    for rid in touched:
                        if rid in entry.runs:
                            settle(entry.runs[rid])
                    entry.offset += len(complete)
                trailing_text = trailing.decode("utf-8", errors="replace").strip()
                if trailing_text:
                    try:
                        tr = json.loads(trailing_text)
                    except ValueError:
                        tr = None
                    if isinstance(tr, dict):
                        entry.tail_row = (entry.line_count, tr)
                entry.summary = None
            entry.sig = sig
        if want_summary and entry.summary is not None:
            return {}, entry.filled, [], {"engines": [dict(r) for r in entry.summary["engines"]], "note": entry.summary["note"]}
        if entry.tail_row is not None:
            tidx, tr = entry.tail_row
            runs_view = {rid: dict(cur) for rid, cur in entry.runs.items()}
            filled = entry.filled
            calls_map = dict(entry.paid_calls)
            uses_map = dict(entry.measured_calls)
            if tr.get("ev") in {"call", "call-cost"} and isinstance(tr.get("cost"), (int, float)):
                calls_map[str(tr.get("callId") or f"legacy:{tidx}")] = tr
            if tr.get("ev") == "call-use" and tr.get("use"):
                uses_map.setdefault(str(tr.get("callId") or f"legacy-use:{tidx}"), tr)
            trid = merge_row(runs_view, tr)
            if trid == "backfill":
                filled = True
            elif trid and trid in runs_view:
                settle(runs_view[trid])
            calls_view = list(calls_map.values())
            if want_summary:
                entry.summary = _build_summary(runs_view, calls_view, list(uses_map.values()))
                return {}, filled, [], {"engines": [dict(r) for r in entry.summary["engines"]], "note": entry.summary["note"]}
            return (runs_view if want_runs else {}), filled, ([dict(c) for c in calls_view] if want_calls else []), None
        if want_summary:
            entry.summary = _build_summary(entry.runs, list(entry.paid_calls.values()), list(entry.measured_calls.values()))
            return {}, entry.filled, [], {"engines": [dict(r) for r in entry.summary["engines"]], "note": entry.summary["note"]}
        runs_out = {rid: dict(cur) for rid, cur in entry.runs.items()} if want_runs else {}
        calls_out = [dict(c) for c in entry.paid_calls.values()] if want_calls else []
        return runs_out, entry.filled, calls_out, None


def paid_calls() -> list[dict[str, Any]]:
    """Measured one-shot spend, kept separate from full thread run counts."""
    _, _, calls_out, _ = _sync_ledger(LEDGER, want_runs=False, want_calls=True)
    return calls_out


def unrecorded(path: pathlib.Path | None = None, since: float = 0.0) -> list[tuple[str, list[str]]]:
    """Every run and engine call in the ledger (since a time) that doesn't say its model and effort, with what it
    leaves open: [(run id or "call:<kind>", ["model", "effort"])]. Old backfilled runs are not checked."""
    runs, _ = load(path)
    out = [(rid, missing(r)) for rid, r in runs.items()
           if not r.get("backfilled") and float(r.get("at") or 0) >= since and missing(r)]
    out += [(f"call:{c.get('kind')}", missing(c)) for c in calls(path)
            if float(c.get("at") or 0) >= since and missing(c)]
    return out


def calls(path: pathlib.Path | None = None) -> list[dict[str, Any]]:
    p = path or LEDGER
    out = []
    if p.exists():
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"ev": "call"' in line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    return out


def seen(run_id: str, ev: dict[str, Any]) -> None:
    """A run's log line: what the engine itself says it runs on. Claude's first line names its model (never its effort);
    agy's session line names its model; the board's "board.engine" line carries what Codex's session file or Pi's state
    says (model and effort); the cloud runner's says the run is in the cloud."""
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init" and ev.get("model"):
        _safe(lambda: _append([{"ev": "update", "run": run_id, "model": str(ev["model"]), "reported": ["model"]}]))
    elif t == "board.session" and ev.get("model"):       # agy names the model it runs on
        _safe(lambda: _append([{"ev": "update", "run": run_id, "model": str(ev["model"]), "reported": ["model"]}]))
    elif t == "board.engine":
        row: dict[str, Any] = {"ev": "update", "run": run_id}
        for k in ("model", "effort"):
            if ev.get(k):
                row[k] = str(ev[k])
        if len(row) > 2:
            row["reported"] = [k for k in ("model", "effort") if k in row]
            if ev.get("model") and (ev.get("engine") == engines.CODEX or (_active.get(run_id) or {}).get("engine") == engines.CODEX):
                row["servedModel"] = row["model"]
            _safe(lambda: _append([row]))
    elif t == "board.model" and ev.get("model"):     # a run that went on on another model (Opus planned)
        was = str(ev.get("from") or "")
        _safe(lambda: _append([{"ev": "update", "run": run_id, "reported": ["model"],
                                "model": f"{was} -> {ev['model']}" if was else str(ev["model"])}]))
    elif t == "board.cloud":
        row = {"ev": "update", "run": run_id, "where": "cloud"}
        if ev.get("model"):
            row["model"] = str(ev["model"])
        _safe(lambda: _append([row]))


def agy_reported(sid: str, find: Callable[[str], str] | None = None) -> dict[str, str]:
    """The model agy says its turns ran on: the last "model" of its conversation's transcript
    (~/.gemini/antigravity-cli/brain/<id>/..., found by find: engines.antigravity.transcript). agy's model names end in their
    effort ("gemini-4-hydrogen-high"): that ending is the effort it ran with. {} when no turn ran (a quota error)."""
    if find is None:
        from .engines import antigravity
        find = antigravity.transcript
    path = find(sid)
    model = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"model"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("model"):
                    model = str(ev["model"])
    except (OSError, TypeError):
        return {}
    if not model:
        return {}
    m = re.search(r"-(none|low|medium|high|xhigh|max)$", model)
    return {"model": model, **({"effort": m.group(1)} if m else {})}


def codex_reported(sid: str, find: Callable[[str], str] | None = None) -> dict[str, str]:
    """The model and effort Codex says it ran with: the last turn_context of its session file (~/.codex/sessions,
    found by find: agents.codex_session_file)."""
    if find is None:
        from . import agents
        find = agents.codex_session_file
    path = find(sid)
    got: dict[str, str] = {}
    if not path:
        return got
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"turn_context"' not in line:
                    continue
                try:
                    p = (json.loads(line).get("payload") or {})
                except ValueError:
                    continue
                if isinstance(p, dict) and (p.get("model") or p.get("effort")):
                    got = {k: str(p[k]) for k in ("model", "effort") if p.get(k)}
    except OSError:
        return {}
    return got


# API list prices per million tokens, for a log line whose model usage carries no costUSD of its own (Claude's lines
# do). A cache write is priced as input: x1.25 for the 5-minute cache, x2 for the 1-hour one.
PRICES = {
    "fable": {"in": 8.0, "out": 40.0, "cache_read": 0.2},
    "opus": {"in": 4.0, "out": 20.0, "cache_read": 0.2},
    "sonnet": {"in": 2.0, "out": 10.0, "cache_read": 0.1},
    "haiku": {"in": 0.10, "out": 0.50, "cache_read": 0.01},
}


def usage_usd(model: str, u: dict[str, Any]) -> float | None:
    """What one model's usage cost at API list prices: its own costUSD, else from its tokens and PRICES."""
    if isinstance(u.get("costUSD"), (int, float)):
        return float(u["costUSD"])
    p = next((v for k, v in PRICES.items() if k in str(model).lower()), None)
    if not p:
        return None
    tok = lambda k: float(u.get(k) or 0)
    w1h = tok("cacheCreationEphemeral1hInputTokens")
    w5m = tok("cacheCreationInputTokens") - w1h
    return (tok("inputTokens") * p["in"] + tok("outputTokens") * p["out"] + tok("cacheReadInputTokens") * p["cache_read"]
            + w5m * p["in"] * 1.25 + w1h * p["in"] * 2) / 1e6


def _usd_by_model(mu: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for m, u in (mu or {}).items() if isinstance(mu, dict) else ():
        v = usage_usd(m, u) if isinstance(u, dict) else None
        if v is not None:
            out[m] = out.get(m, 0.0) + v
    return out


def _use_row(model: str, n_in: int, n_cw: int, n_out: int, n_cr: int, usd: float | None) -> dict[str, Any]:
    return {"model": model, "in": int(n_in), "cw": int(n_cw), "out": int(n_out), "cr": int(n_cr), "usd": usd}


def _reasoning(u: dict[str, Any]) -> int:
    """Reasoning/thought tokens a usage dict reports, under the names Codex and Antigravity use. They are part of the
    output count (reported apart, never added to it again)."""
    for k in ("reasoning_output_tokens", "reasoningOutputTokens", "reasoning_tokens", "thoughtTokens", "thinking_tokens"):
        if isinstance(u.get(k), (int, float)):
            return max(0, int(u[k]))
    return 0


class TokenCount:
    """The tokens a run used, from its log lines, in two forms.

    "use": the run's own share by model: new input ("in"), cache writes ("cw"), output ("out"), cache reads ("cr") and
    the dollars at API list prices ("usd", None where nothing prices the model). It is never a running total unless
    cum=True is explicitly set (local Antigravity and Codex session totals,
    which downstream aggregators difference by (engine, session or thread)):
    - Claude: the sum of every result line's model_usage_since_last_result, else modelUsage when fresh=True, else
      per-run result.usage attributed to the run's model. A log with none of those keeps the running total (cum=True);
    - Codex, Antigravity and Pi: the runners write a "board.usage" line for every model call (codex_runner.py: the
      app-server's thread/tokenUsage/updated; antigravity_cloud_runner.py: ACP prompt usage; steer_runner.py: Pi/agy),
      local agy and codex exec report session snapshots via turn.completed;
    - cloud: the result's board_usage (the turn's tokens by model, cloud_runner.py) or Antigravity Cloud result.usage.
    fresh: a single call that starts its own session (the decider, a summary, an unresumed run or review): its
    modelUsage is its own share.

    "tokens": new input + cache writes + output (cache reads are the same context read again); with "use" and cum=False
    it is the run's own share. With cum=True it is a session running total (differenced from the prior run of the same
    session/thread by resolve_own_use / resolve_own_tokens).

    And what the run cost at API list prices (spend, by model): the sum of every result line's
    model_usage_since_last_result (or per-run result.usage); a log without those gets its LAST result's modelUsage,
    which is already the running total of the whole log."""

    def __init__(self, fresh: bool = False, resumed_codex: bool = False, session_id: str = "", *,
                 engine: str = "", where: str = "", model: str = "", service_tier: str = "", at: float = 0.0) -> None:
        self.fresh = fresh
        self.resumed_codex = resumed_codex
        self.codex_cum = False
        self.session_id = str(session_id or "")
        self.model_hint = model
        self.provider = engine
        self.where = where
        self.service_tier = service_tier
        self.at = at
        self.cloud_zero = False
        self.usage_events: set[str] = set()
        self.price_sources: dict[str, set[str]] = {}
        self.seen_board_usage = False
        self.use_source = ""
        self.claude: int | None = None
        self.turns = 0
        self.since: dict[str, float] | None = None
        self.last_cum: dict[str, float] = {}
        self.agent_turns = 0
        self.use: dict[str, dict[str, Any]] = {}
        self.use_ok = True               # false once a Claude result has no own share to add (see the class doc)

    def add(self, model: str, n_in: int, n_cw: int, n_out: int, n_cr: int, usd: float | None, n_re: int = 0,
            *, single_call: bool = False) -> None:
        r = self.use.setdefault(model, _use_row(model, 0, 0, 0, 0, None))
        codex = self.engine() == engines.CODEX
        if codex:
            usd, source = pricing.codex_price(model, self.service_tier, self.at or now_s(),
                                              (n_in, n_cw, n_out, n_cr), single_call=single_call)
            self.price_sources.setdefault(model, set()).add(source)
        elif usd is None:                              # a CLI that reports tokens but no dollars: the API-equivalent estimate
            usd, _src = pricing.estimate_for(self.engine(), model, int(n_in), int(n_cw), int(n_out), int(n_cr))
        if n_re:
            r["re"] = r.get("re", 0) + int(n_re)
        r["in"] += int(n_in)
        r["cw"] += int(n_cw)
        r["out"] += int(n_out)
        r["cr"] += int(n_cr)
        if usd is not None:
            total = (r["usd"] or 0.0) + float(usd)
            r["usd"] = total if codex else round(total, 6)

    def engine(self) -> str:
        """The subscription engine that reported tokens without API cost."""
        if self.provider in (engines.CODEX, engines.ANTIGRAVITY):
            return self.provider
        return engines.CODEX if self.resumed_codex else ""

    def _add_claude(self, mu: dict[str, Any]) -> None:
        for m, v in mu.items():
            if isinstance(v, dict):
                self.add(str(m), v.get("inputTokens") or 0, v.get("cacheCreationInputTokens") or 0,
                         v.get("outputTokens") or 0, v.get("cacheReadInputTokens") or 0, usage_usd(m, v))

    def _add_result_usage(self, u: dict[str, Any], model: str, *, claude_semantics: bool) -> bool:
        raw_in = int(u.get("input_tokens") or 0)
        cached = int(u.get("cache_read_input_tokens") or u.get("cache_read_tokens") or 0)
        cw = int(u.get("cache_creation_input_tokens") or u.get("cache_write_tokens") or 0)
        out_tok = int(u.get("output_tokens") or 0) + int(u.get("thought_tokens") or u.get("thinking_tokens") or 0)
        if not any((raw_in, cached, cw, out_tok)):
            return False
        new_in = raw_in if (claude_semantics or cw > 0 or raw_in < cached) else max(0, raw_in - cached)
        usd = usage_usd(model, {"inputTokens": new_in, "cacheCreationInputTokens": cw,
                                "outputTokens": out_tok, "cacheReadInputTokens": cached}) if model else None
        self.add(model, new_in, cw, out_tok, cached, usd)
        if usd is not None:
            self.since = self.since if self.since is not None else {}
            self.since[model] = self.since.get(model, 0.0) + usd
        if not self.use_source:
            self.use_source = "result.usage"
        return True

    def see(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        if t in ("board.run", "board.usage") and ev.get("engine") == engines.CODEX:
            self.provider = engines.CODEX
        if self.engine() == engines.CODEX and t in ("board.run", "board.usage") and ev.get("serviceTier") in pricing.TIERS:
            self.service_tier = ev["serviceTier"]
        if t == "event_msg" and isinstance(ev.get("payload"), dict) and ev["payload"].get("type") == "token_count":
            ev = ev["payload"]
            t = "token_count"
        if t in ("board.run", "board.cloud", "board.engine") and ev.get("model"):
            self.model_hint = str(ev["model"])
        elif t == "system" and ev.get("subtype") == "init" and ev.get("model"):
            self.model_hint = str(ev["model"])
        if t == "board.session" and ev.get("engine") == engines.ANTIGRAVITY:
            self.provider = engines.ANTIGRAVITY
            self.session_id = str(ev.get("id") or self.session_id)
        if t == "board.cloud" and ev.get("provider"):
            self.provider = str(ev["provider"])
            self.where = "cloud"
        if t == "board.cloud" and ev.get("session") and not self.session_id:
            self.session_id = str(ev["session"])
        elif t == "thread.started" and ev.get("thread_id") and not self.session_id:
            self.session_id = str(ev["thread_id"])
        if t == "result" and isinstance(ev.get("modelUsage"), dict):
            n = 0
            for v in ev["modelUsage"].values():
                if isinstance(v, dict):
                    n += sum(int(v.get(k) or 0) for k in ("inputTokens", "cacheCreationInputTokens", "outputTokens"))
            self.claude = n
            self.last_cum = _usd_by_model(ev["modelUsage"])
            if isinstance(ev.get("model_usage_since_last_result"), dict):
                self.since = self.since if self.since is not None else {}
                for m, v in _usd_by_model(ev["model_usage_since_last_result"]).items():
                    self.since[m] = self.since.get(m, 0.0) + v
                self._add_claude(ev["model_usage_since_last_result"])
            elif self.fresh:
                self._add_claude(ev["modelUsage"])
            elif isinstance(ev.get("usage"), dict) and ev["usage"]:
                mu_keys = [str(k) for k in ev["modelUsage"]]
                model = self.model_hint if (self.model_hint and (not mu_keys or self.model_hint in mu_keys)) else (
                    mu_keys[0] if mu_keys else self.model_hint)
                if not self._add_result_usage(ev["usage"], model, claude_semantics=True):
                    self.use_ok = False
            else:
                self.use_ok = False
        elif t == "result" and isinstance(ev.get("board_usage"), dict):       # a cloud run (cloud_runner.py)
            bu = ev["board_usage"]
            by = bu.get("cost_by_model") if isinstance(bu.get("cost_by_model"), dict) else {}
            turn = bu.get("turn") if isinstance(bu.get("turn"), dict) else {}
            unpriced = set(bu.get("unpriced") or [])            # models the cloud runner has no price for: no dollars, not $0
            for m, a in turn.items():
                if isinstance(a, list) and len(a) >= 4:                       # [new input, output, cache writes, cache reads]
                    usd = None if m in unpriced else by.get(m)
                    if usd is None and m not in unpriced and len(turn) == 1 and isinstance(bu.get("model_cost_usd"), (int, float)):
                        usd = bu["model_cost_usd"]
                    if usd is None and m not in unpriced:     # a run from before cost_by_model: the board's own list prices
                        usd = usage_usd(str(m), {"inputTokens": a[0], "outputTokens": a[1], "cacheCreationInputTokens": a[2],
                                                 "cacheReadInputTokens": a[3]})
                    self.add(str(m), a[0], a[2], a[1], a[3], float(usd) if isinstance(usd, (int, float)) else None)
        elif t == "result" and isinstance(ev.get("usage"), dict) and not self.seen_board_usage:
            model = str(ev.get("model") or self.model_hint or "")
            # Claude and Antigravity report input without the cache reads (Antigravity: inputTokens + outputTokens +
            # cachedReadTokens == totalTokens, tests/fixtures/usage_streams/agy_acp_cache_read.jsonl); Codex includes them
            self._add_result_usage(ev["usage"], model,
                                   claude_semantics="claude" in model.lower() or self.provider == "antigravity")
        elif t in ("turn.completed", "token_count") and not self.seen_board_usage:
            if ev.get("source") == "board-usage":
                return  # Claude cloud's result carries this turn, broken down by model
            turn = ev["turn"] if isinstance(ev.get("turn"), dict) else {}
            info = ev["info"] if isinstance(ev.get("info"), dict) else {}
            u = ev.get("usage") or turn.get("usage") or info.get("total_token_usage")
            if not isinstance(u, dict):
                return
            cached = int(u.get("cached_input_tokens") or u.get("cachedInputTokens") or 0)
            new_in = max(0, int(u.get("input_tokens") or u.get("inputTokens") or 0) - cached)
            out_tok = int(u.get("output_tokens") or u.get("outputTokens") or 0)
            cw = int(u.get("cache_write_input_tokens") or u.get("cacheWriteInputTokens") or 0)
            if not any((new_in, cached, out_tok, cw)):
                if self.engine() == engines.CODEX and self.where == "cloud":
                    self.cloud_zero = True
                    return  # native Cloud uses an all-zero placeholder
                if self.engine() != engines.CODEX or self.use or not any(k in u for k in ("input_tokens", "inputTokens", "output_tokens", "outputTokens")):
                    return  # an empty completion must not erase a preceding token_count
            self.session_id = str(ev.get("session") or self.session_id)
            if (self.resumed_codex or self.provider in (engines.CODEX, engines.ANTIGRAVITY)
                    or ev.get("session") or ev.get("cumulative") or t == "token_count") and ev.get("cumulative") is not False:
                self.codex_cum = True
                self.use.clear()
                self.price_sources.clear()
            elif ev.get("cumulative") is not False and self.session_id:
                # A fresh exec can become the first baseline when this session resumes.
                self.use_source = "turn.completed"
            self.add(str(ev.get("model") or u.get("model") or self.model_hint), new_in, cw,
                     out_tok, cached, None, _reasoning(u))
        elif t == "board.usage" and not ev.get("kind"):                       # a runner's own line (Codex, Pi, Antigravity)
            if isinstance(event_id := ev.get("usageEventId"), str):
                if event_id in self.usage_events:
                    return
                self.usage_events.add(event_id)
            if self.codex_cum and not self.seen_board_usage:
                self.use.clear()  # prefer runner deltas over a redundant stream snapshot
                self.price_sources.clear()
                self.codex_cum = False
            self.seen_board_usage = True
            if ev.get("scope") in ("session", "cumulative") or ev.get("cumulative"):
                self.codex_cum = True
                self.session_id = str(ev.get("session") or ev.get("thread_id") or self.session_id)
                self.use.clear()
                self.price_sources.clear()
            self.add(str(ev.get("model") or self.model_hint or ""), ev.get("in") or 0, ev.get("cw") or 0, ev.get("out") or 0,
                     ev.get("cr") or 0, ev["usd"] if isinstance(ev.get("usd"), (int, float)) else None, ev.get("re") or 0,
                     single_call=ev.get("singleCall") is True and not self.codex_cum)
        elif t == "message_end" and isinstance(ev.get("message"), dict) and ev["message"].get("role") == "assistant":
            m = ev["message"]                                                  # Pi's print mode (the decision engine)
            u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
            c = (u.get("cost") or {}).get("total") if isinstance(u.get("cost"), dict) else None
            if u:
                self.add("/".join(x for x in (str(m.get("provider") or ""), str(m.get("model") or "")) if x),
                         u.get("input") or 0, u.get("cacheWrite") or 0, u.get("output") or 0, u.get("cacheRead") or 0,
                         float(c) if isinstance(c, (int, float)) else None)
        if t == "result" and isinstance(ev.get("num_turns"), int):
            self.agent_turns += ev["num_turns"]          # each result line counts the turns since the one before

    def spend(self) -> dict[str, Any]:
        by = self.since if self.since is not None else self.last_cum
        if not by and self.use_ok:
            by = {m: r["usd"] for m, r in self.use.items() if r["usd"] is not None}
        out: dict[str, Any] = {"agentTurns": self.agent_turns} if self.agent_turns else {}
        if by:
            out.update(spend=round(sum(by.values()), 6), spendBy={m or "": round(v, 6) for m, v in by.items()})
        return out

    def fields(self) -> dict[str, Any]:
        if self.use_ok and self.use:
            tokens = sum(r["in"] + r["cw"] + r["out"] for r in self.use.values())
            out: dict[str, Any] = {
                "tokens": tokens,
                "cum": bool(self.codex_cum),
                "use": {m: {k: v for k, v in r.items() if k != "model"} for m, r in self.use.items()},
                **self.spend(),
            }
            if self.session_id:
                out["session"] = self.session_id
            if self.use_source:
                out["useSource"] = self.use_source
            if self.engine() == engines.CODEX:
                out.update(usageStatus="reported", processedTokens=tokens + sum(r["cr"] for r in self.use.values()))
                if self.service_tier:
                    out["serviceTier"] = self.service_tier
                for model, u in out["use"].items():
                    sources = self.price_sources.get(model, set())
                    if u["usd"] is not None:
                        u["usd"] = round(u["usd"], 6)
                    if sources:
                        u["priceSource"] = next(iter(sources)) if len(sources) == 1 else "partial"
                        u["priceVersion"] = pricing.CODEX_PRICE_VERSION
                        if u["priceSource"] == pricing.FALLBACK_SOURCE:
                            u["priceModel"] = "gpt-5"
                        elif u["priceSource"] == "list price":
                            u["priceModel"] = model
            return out
        if self.engine() == engines.CODEX and self.where == "cloud":
            return {"usageStatus": "unreported", "usageReason": "cloud zero placeholder" if self.cloud_zero else "no token counters"}
        if self.claude is not None:
            return {"tokens": self.claude, "cum": True, **self.spend()}
        return {"tokens": self.turns, "cum": bool(self.codex_cum)} if self.turns else {}


def _audit_end(run_id: str, msg: dict[str, Any], row: dict[str, Any]) -> None:
    with _lock:
        facts = _active.pop(run_id, None)
    if facts is None:  # reattached after a restart
        facts = load()[0].get(run_id, {})
    tid = str(facts.get("thread") or msg.get("thread") or "")
    counts = list(row.get("use", {}).values())
    start = facts.get("at")
    ext = {
        "engine": facts.get("engine"), "model": facts.get("model"), "reasoning_effort": facts.get("effort"),
        "cloud": facts["where"] == "cloud" if "where" in facts else None,
        "input_tokens": sum(u["in"] + u["cw"] for u in counts) if counts else None,
        "output_tokens": sum(u["out"] for u in counts) if counts else None,
        "cached_tokens": sum(u["cr"] for u in counts) if counts else None,
        "cost_usd": row.get("spend", row.get("cost") if facts.get("engine") != "claude" else None),
        "duration_ms": max(0, round((row["end"] - start) * 1000)) if start is not None else None,
    }
    store.board_store().event(tid, "peer:" + tid, "run.finished", run_id, str(msg.get("id") or run_id), ext)
    _record_run_lifecycle(facts, "ended", row["end"], outcome=row["outcome"])


def _wake_stats() -> None:
    from . import statscache
    statscache._wake.set()


def _primary(use: dict[str, Any]) -> int:
    return sum(int(u.get("in") or 0) + int(u.get("cw") or 0) + int(u.get("out") or 0)
               for u in use.values() if isinstance(u, dict))


def _difference(raw_use: dict[str, Any], prev_use: dict[str, Any], engine: str = "") -> dict[str, dict[str, Any]]:
    """Subtract counters by model, including snapshots whose model was previously unnamed. engine: whose default price
    stands in for a model with none (pricing.estimate_for)."""
    own_use: dict[str, dict[str, Any]] = {}
    for m, u in raw_use.items():
        if not isinstance(u, dict):
            continue
        pu = prev_use.get(m, {})
        if not pu and len(raw_use) == len(prev_use) == 1:
            pu = next(iter(prev_use.values()))
        row: dict[str, Any] = {
            "in": max(0, int(u.get("in") or 0) - int(pu.get("in") or 0)),
            "cw": max(0, int(u.get("cw") or 0) - int(pu.get("cw") or 0)),
            "out": max(0, int(u.get("out") or 0) - int(pu.get("out") or 0)),
            "cr": max(0, int(u.get("cr") or 0) - int(pu.get("cr") or 0)),
            "usd": None,
        }
        if u.get("re") or pu.get("re"):
            row["re"] = max(0, int(u.get("re") or 0) - int(pu.get("re") or 0))
        if pu and isinstance(u.get("usd"), (int, float)) and (not isinstance(pu.get("usd"), (int, float)) or m not in prev_use):
            if engine != engines.CODEX:
                row["usd"] = pricing.estimate_for(engine, m, row["in"], row["cw"], row["out"], row["cr"])[0]
        elif isinstance(u.get("usd"), (int, float)):
            p_usd = float(pu["usd"]) if isinstance(pu.get("usd"), (int, float)) else 0.0
            row["usd"] = round(max(0.0, float(u["usd"]) - p_usd), 6)
        for field in ("priceSource", "priceVersion", "priceModel"):
            if field in u:
                row[field] = u[field]
        own_use[m] = row
    return own_use


def _session_delta(raw: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    """Keep the original counters for the next run, but book only this run's share."""
    baseline = (previous.get("sessionUse") or previous["use"]) if previous else {}
    prior = _primary(baseline)
    use = _difference(raw["use"], {} if _primary(raw["use"]) < prior * 0.95 else baseline, raw.get("engine") or "")
    tokens = sum(u["in"] + u["cw"] + u["out"] for u in use.values())
    by = {m: u["usd"] for m, u in use.items() if u.get("usd") is not None}
    delta = dict(sessionUse=raw["use"], use=use, tokens=tokens, cum=False)
    if raw.get("engine") == engines.CODEX:
        delta.update(processedTokens=tokens + sum(u["cr"] for u in use.values()), spend=None, spendBy={})
    if by:
        delta.update(spend=round(sum(by.values()), 6), spendBy=by)
    return delta


def _settle_session(rid: str, row: dict[str, Any]) -> None:
    runs, _ = load()
    current = {**runs.get(rid, {}), **row}
    if current.get("engine") not in (engines.ANTIGRAVITY, engines.CODEX) or current.get("kind") == "review":
        return
    previous = max((r for key, r in runs.items() if key != rid and r.get("engine") == current["engine"]
                    and (r.get("session") or r.get("thread")) == (current.get("session") or current.get("thread"))
                    and r.get("kind") != "review" and r.get("use") and not r.get("suspect")
                    and r.get("at", 0) <= current.get("at", 0)), key=lambda r: r.get("at", 0), default=None)
    row.update(_session_delta(current, previous))


def record_end(run_id: str, msg: dict[str, Any], tokens: TokenCount | None = None) -> None:
    cost = msg.get("cost")
    row = {"ev": "end", "run": run_id, "end": now_s(), "outcome": str(msg.get("state") or ""),
           "cost": cost if isinstance(cost, (int, float)) else None, **(tokens.fields() if tokens else {})}
    if row.get("use") and (row.get("cum") or row.get("useSource") == "turn.completed"):
        _safe(lambda: _settle_session(run_id, row))
    _safe(lambda: _append([row]))
    _safe(_wake_stats)
    _safe(lambda: _audit_end(run_id, msg, row))


def codex_unreported(row: dict[str, Any]) -> bool:
    if row.get("usageStatus"):
        return row["usageStatus"] == "unreported"
    return (row.get("engine") == engines.CODEX and row.get("where") == "cloud" and not row.get("tokens")
            and not any(u.get(k) for u in (row.get("use") or {}).values() for k in ("in", "cw", "out", "cr")))


def price_source(engine: str, model: str, component: dict[str, Any]) -> str:
    source = component.get("priceSource")
    if source:
        return str(source)
    if not isinstance(component.get("usd"), (int, float)):
        return "unpriced"
    if engine == engines.CODEX:
        return "list price" if model in pricing.CODEX_GPT5 else pricing.LEGACY_FALLBACK
    return "billed estimate" if engine in engines.CAPS and engines.caps_of(engine).paid else "API-equivalent estimate"


def price_parts(row: dict[str, Any], use: dict[str, dict[str, Any]] | None) -> dict[str, float]:
    """Use booked component prices. Keep fallback estimates out of the known amount."""
    engine = str(row.get("engine") or engines.CLAUDE)
    out: dict[str, float] = {}
    if row.get("suspect") or codex_unreported(row):
        return out
    if use:
        for model, u in use.items():
            source = price_source(engine, model, u)
            if isinstance(u.get("usd"), (int, float)):
                out[source] = out.get(source, 0.0) + float(u["usd"])
    elif engine != engines.CODEX and isinstance(row.get("spend"), (int, float)):
        out[price_source(engine, "", {"usd": row["spend"]})] = float(row["spend"])
    elif engine in engines.CAPS and engines.caps_of(engine).paid and isinstance(row.get("cost"), (int, float)):
        out["billed estimate"] = float(row["cost"])
    return out


FALLBACK_PRICES = {pricing.FALLBACK_SOURCE, pricing.LEGACY_FALLBACK}


def known_price(parts: dict[str, float]) -> float | None:
    known = [v for k, v in parts.items() if k not in FALLBACK_PRICES]
    return round(sum(known), 6) if known else None


def log_tokens(path: pathlib.Path, *, fresh: bool = False, resumed_codex: bool = False, at: float = 0.0) -> dict[str, Any]:
    """TokenCount over a whole log (only the lines that can carry usage or model/session hints are parsed)."""
    tc = TokenCount(fresh=fresh, resumed_codex=resumed_codex, at=at)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            if not tc.at:
                tc.at = os.fstat(f.fileno()).st_mtime
            for line in f:
                if ('"board.session"' in line or '"token_count"' in line or '"modelUsage"' in line or "turn.completed" in line or '"board.usage"' in line
                        or "board_usage" in line or '"usage"' in line or '"board.run"' in line
                        or '"board.cloud"' in line or '"board.engine"' in line or '"init"' in line
                        or '"thread.started"' in line):
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        tc.see(ev)
    except OSError:
        pass
    return tc.fields()


def run_id_of(log_path: Any) -> str:
    stem = pathlib.Path(str(log_path)).stem
    return stem.split("-", 1)[1] if "-" in stem else stem


# ---- reading the ledger --------------------------------------------------------------------------------------------

def merge_row(runs: dict[str, dict[str, Any]], r: Any) -> str | None:
    """One ledger line into the runs. Returns the run's id when it was a run's line, "backfill" for the line that marks
    the backfill done, else None (an engine call, or a line that is none of these)."""
    if not isinstance(r, dict):
        return None
    if r.get("ev") == "backfill":
        return "backfill"
    if r.get("ev") == "call":            # an engine call (record_call): no run of a thread
        return None
    rid = r.get("run")
    if not rid:
        return None
    cur = runs.setdefault(rid, {})
    if r.get("backfilled") and cur and not cur.get("backfilled"):
        return rid                       # the run's own lines win over a backfill written while it started
    if r.get("ev") == "start" and not r.get("backfilled") and cur.get("backfilled"):
        cur.clear()                      # (in either order)
    for k, v in r.items():
        if k != "ev" and v not in (None, ""):
            cur[k] = v
    return rid


def settle(cur: dict[str, Any]) -> None:
    """A merged run's open fields, once its lines are in: what the engine's report still leaves open, and a repository
    that can't carry a sign-in."""
    gone = missing(cur) if "engine" in cur else []
    if gone:                             # what is still open once the engine's own report is in
        cur["missing"] = gone
    else:
        cur.pop("missing", None)
    if not clean_repo(cur.get("repo")):
        # a ledger line from before repository names were cleaned: never shown, taken again from the folder
        cur["repo"] = repo_of(str(cur.get("cwd") or "")) if cur.get("cwd") else "(unknown)"


def load(path: pathlib.Path | None = None) -> tuple[dict[str, dict[str, Any]], bool]:
    """Every run in the ledger, its lines merged; and whether the backfill has been done."""
    runs, filled, _, _ = _sync_ledger(path, want_runs=True, want_calls=False)
    return runs, filled


def clean_repo(v: Any) -> bool:
    """A repository value that can't carry a sign-in or an address: no '@', no '://'."""
    s = str(v or "")
    return "@" not in s and "://" not in s


# ---- backfill: the runs from before the ledger ---------------------------------------------------------------------

def _head_facts(path: pathlib.Path) -> dict[str, Any]:
    """What a log's first lines say: Claude's model and folder, Codex's or the cloud runner's own lines."""
    out: dict[str, Any] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 80:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                t = ev.get("type")
                if t == "board.run" and ev.get("engine") == engines.CODEX:
                    out.update(engine=engines.CODEX, model=ev.get("model"), serviceTier=ev.get("serviceTier"))
                elif t == "board.cloud":
                    out["cloud"] = True
                    out["provider"] = ev.get("provider")
                elif t == "board.session" and ev.get("engine") == engines.ANTIGRAVITY:
                    out["engine"] = engines.ANTIGRAVITY
                elif any(e.kind == "init" for e in events.read(ev)):
                    e = events.read(ev)[0]
                    out.setdefault("engine", events.CLAUDE)
                    out.setdefault("model", e.data.get("model"))
                    out.setdefault("cwd", e.data.get("cwd"))
                    break
                elif t == "board.note":
                    out.setdefault("note", True)
                elif shape := events.shape(ev):
                    if shape == events.CODEX or "engine" not in out:      # a Claude-shaped line only names Claude if nothing did
                        out.setdefault("engine", shape)
    except OSError:
        pass
    return out


def _birth(st: os.stat_result) -> float:
    b = getattr(st, "st_birthtime", None)
    if isinstance(b, (int, float)) and b > 0:
        return float(b)
    return float(st.st_ctime) if os.name == "nt" else float(st.st_mtime)


def backfill(state: dict[str, Any] | None = None, logs: pathlib.Path | None = None,
             archive: pathlib.Path | None = None, known: Iterable[str] = ()) -> list[dict[str, Any]]:
    """One ledger line per log in data/logs that the ledger doesn't hold yet. Start and end come from the log file's
    times, cost and outcome from the message that ran then, engine, model, effort, folder and kind from the thread as
    it is now (or as the log says); every field taken from the thread now rather than from the run is "guessed"."""
    logs = logs or config.LOGS
    archive = archive or (config.DATA / "archive")
    st = state if state is not None else store.state
    threads = st.get("threads") or {}
    msgs: list[dict[str, Any]] = list(st.get("messages") or [])
    if archive.is_dir():
        for a in sorted(archive.glob("*.json")):
            try:
                data = json.loads(a.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            items = data.get("messages") if isinstance(data, dict) else data
            msgs += [m for m in (items or []) if isinstance(m, dict) and m.get("thread")]
    by_thread: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for m in msgs:
        s = store.ts(m.get("startedAt"))
        if s:
            by_thread.setdefault(m["thread"], []).append((s, m))
    known = set(known)
    rows: list[dict[str, Any]] = []
    for path in sorted(logs.glob("*.jsonl")):
        stem = path.stem
        if "-" not in stem:
            continue
        tid, rid = stem.split("-", 1)
        if rid in known:
            continue
        try:
            fst = path.stat()
        except OSError:
            continue
        # a copied or restored data folder gives its files a new creation time, never an earlier one: the last write
        # (which a copy keeps) bounds the start
        end = float(fst.st_mtime)
        start = min(_birth(fst), end)
        facts = _head_facts(path)
        t = threads.get(tid) or {}
        guessed = []
        row: dict[str, Any] = {"ev": "start", "run": rid, "thread": tid, "at": start, "end": max(start, end),
                               "backfilled": True}
        cloud = bool(facts.get("cloud"))
        row["where"] = "cloud" if cloud else "local"
        eng = (facts.get("provider") or engines.CLAUDE) if cloud else facts.get("engine")
        if not eng:
            eng = engine_of(t) if t else engines.CLAUDE
            guessed.append("engine")
        row["engine"] = eng
        if facts.get("model"):
            row["model"] = str(facts["model"])
        elif t and (eng == engine_of(t)):
            # an old local Claude run's log that names no model: today's choice for its thread says nothing about it
            row["model"] = "" if eng == engines.CLAUDE and not cloud else model_of(dict(t, cloud=cloud)) or ""
            guessed.append("model")
        else:
            row["model"] = ""
        if t and eng == engine_of(t) and eng in (engines.CODEX, engines.PI, engines.ANTIGRAVITY):
            row["effort"] = str(t.get("effort") or "high")
            guessed.append("effort")
        else:
            row["effort"] = "default" if eng == engines.CLAUDE else "high"
            if eng != engines.CLAUDE:
                guessed.append("effort")
        cwd = str(facts.get("cwd") or "")
        if not cwd:
            cwd = str(t.get("cwd") or "")
            if cwd:
                guessed.append("cwd")
        row["cwd"], row["repo"] = cwd, repo_of(cwd) if cwd else "(unknown)"
        if t:
            row["kind"] = kind_of(tid, t)
        else:
            row["kind"] = "orchestrator" if tid == "ORCH" else "work"
            guessed.append("kind")
        near = min(by_thread.get(tid) or [], key=lambda x: abs(x[0] - start), default=None)
        if near and abs(near[0] - start) <= 180:
            m = near[1]
            row["msg"] = m.get("id")
            row["outcome"] = str(m.get("state") or "")
            if isinstance(m.get("cost"), (int, float)):
                row["cost"] = m["cost"]
            if m.get("review") and row["kind"] == "work":
                row["kind"] = "review"
        row.update(log_tokens(path, at=start))
        if eng == engines.CODEX and facts.get("serviceTier") in pricing.TIERS:
            row["serviceTier"] = facts["serviceTier"]
        if row.get("cum") and row["kind"] == "review":
            row["cum"] = False          # a review is a conversation of its own, never resumed
        if guessed:
            row["guessed"] = guessed
        rows.append(row)
    return rows


def ensure_backfill() -> None:
    """Fill the ledger from the old logs once (a "backfill" line marks it done). A ledger filled before runs counted
    their tokens gets them added once from the same logs, and one written before runs kept their spend gets that."""
    if _tokens_filled and _spend_filled and _use_filled and _reconcile_v2_ledger == str(LEDGER):
        return
    with _fill_lock:
        runs, filled = load()
        if filled:
            _fill_tokens(runs)
            _fill_spend(runs)
            _fill_use(runs)
            _reconcile_v2(runs)
            _repair_sessions()
            return
        with store.lock:
            snap = {"threads": json.loads(json.dumps(store.state.get("threads") or {})),
                    "messages": json.loads(json.dumps(store.state.get("messages") or []))}
        rows = backfill(snap, known=runs.keys())
        started = load()[0]                  # runs that started while the old logs were read keep their own lines
        rows = [r for r in rows if r["run"] not in started]
        _append([*rows, {"ev": "backfill", "at": now_s(), "runs": len(rows)}, {"ev": "tokens-filled", "at": now_s()},
                 {"ev": "spend-filled", "at": now_s()}, {"ev": "use-filled", "at": now_s()},
                 {"ev": "usage-reconcile-v2", "at": now_s()}])
        _mark_tokens()
        _mark_spend()
        _mark_use()
        _mark_reconcile_v2()
        _repair_sessions()


_fill_lock = threading.Lock()
_tokens_filled = False
_spend_filled = False
_use_filled = False
_reconcile_v2_ledger = ""


def _mark_reconcile_v2() -> None:
    global _reconcile_v2_ledger
    _reconcile_v2_ledger = str(LEDGER)


def _repair_sessions() -> None:
    """Replay old exec/agy reports once, including ledgers already reconciled by v2."""
    if LEDGER.exists() and '"session-deltas"' in LEDGER.read_text(encoding="utf-8", errors="replace"):
        return
    runs, _ = load()
    previous: dict[tuple[str, str], dict[str, Any]] = {}
    updates = []
    for rid, r in sorted(runs.items(), key=lambda item: item[1].get("at") or 0):
        engine = r.get("engine")
        if (engine not in (engines.CODEX, engines.ANTIGRAVITY) or r.get("kind") == "review"
                or not r.get("end") or not r.get("thread") or r.get("suspect")):
            continue
        if not r.get("sessionUse"):
            path = config.LOGS / f"{r['thread']}-{rid}.jsonl"
            got = log_tokens(path, resumed_codex=engine == engines.CODEX)
            if got.get("use"):
                if not got.get("cum"):
                    continue  # app-server and ACP already report deltas
                r.update(got)
            elif not (r.get("cum") or (engine == engines.ANTIGRAVITY and r.get("where") == "local")
                      or (engine == engines.CODEX and r.get("where") == "cloud")):
                continue
        if not r.get("use"):
            continue
        key = (str(engine), str(r.get("session") or r["thread"]))
        if not r.get("sessionUse"):
            update = {"ev": "update", "run": rid, **_session_delta(r, previous.get(key))}
            if r.get("session"):
                update["session"] = r["session"]
            updates.append(update)
        previous[key] = r
    _append([*updates, {"ev": "session-deltas", "at": now_s(), "repaired": len(updates)}])


def _inspect_codex_log(path: pathlib.Path) -> tuple[bool, bool, bool, str]:
    """Return (has_turn_completed, has_board_usage, has_oscillation_spike, session_id) for one Codex log."""
    has_tc = has_bu = spike = False
    sid = ""
    prev_primary = 0
    saw_drop = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "turn.completed" not in line and '"board.usage"' not in line and '"board.cloud"' not in line and '"thread.started"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                t = ev.get("type")
                if t == "board.cloud" and ev.get("session") and not sid:
                    sid = str(ev["session"])
                elif t == "thread.started" and ev.get("thread_id") and not sid:
                    sid = str(ev["thread_id"])
                elif t == "turn.completed" and ev.get("source") != "board-usage":
                    has_tc = True
                elif t == "board.usage" and not ev.get("kind"):
                    has_bu = True
                    prim = int(ev.get("in") or 0) + int(ev.get("cw") or 0) + int(ev.get("out") or 0)
                    if prev_primary > 0 and prim < prev_primary * 0.2:
                        saw_drop = True
                    if saw_drop and prim >= 50_000_000:
                        spike = True
                    prev_primary = prim
    except OSError:
        pass
    return has_tc, has_bu, spike, sid


def _reconcile_v2(runs: dict[str, dict[str, Any]]) -> None:
    """One-time idempotent repair for historical ledger rows:
    1. Backfill missing 'use' from historical Antigravity Cloud / Claude result.usage logs;
    2. Mark historical resumed codex exec / codex cloud runs as cum=True so totals difference cleanly;
    3. Flag historical codex app-server logs with extreme subagent baseline oscillation spikes as suspect=True."""
    if _reconcile_v2_ledger == str(LEDGER):
        return
    if LEDGER.exists() and '"usage-reconcile-v2"' in LEDGER.read_text(encoding="utf-8", errors="replace"):
        return _mark_reconcile_v2()
    rows: list[dict[str, Any]] = []
    codex_thread_counts: dict[str, int] = {}
    for r in runs.values():
        if r.get("engine") == engines.CODEX and r.get("kind") != "review" and r.get("thread"):
            tid = str(r["thread"])
            codex_thread_counts[tid] = codex_thread_counts.get(tid, 0) + 1
    for rid, r in runs.items():
        if not r.get("end") or not r.get("thread"):
            continue
        log_path = config.LOGS / f"{r.get('thread')}-{rid}.jsonl"
        if "use" not in r:
            got = log_tokens(log_path, fresh=r.get("kind") == "review")
            if got.get("use"):
                upd: dict[str, Any] = {"ev": "update", "run": rid, "tokens": got["tokens"], "cum": bool(got.get("cum")), "use": got["use"]}
                for k in ("spend", "spendBy", "useSource", "session"):
                    if k in got:
                        upd[k] = got[k]
                rows.append(upd)
            continue
        if r.get("engine") == engines.CODEX and r.get("kind") != "review" and not r.get("suspect"):
            has_tc, has_bu, spike, sid = _inspect_codex_log(log_path)
            if spike:
                rows.append({"ev": "update", "run": rid, "suspect": True})
            elif has_tc and not has_bu and not r.get("cum") and codex_thread_counts.get(str(r["thread"]), 0) > 1:
                upd_c: dict[str, Any] = {"ev": "update", "run": rid, "cum": True}
                if sid:
                    upd_c["session"] = sid
                rows.append(upd_c)
    _append([*rows, {"ev": "usage-reconcile-v2", "at": now_s(), "repaired": len(rows)}])
    _mark_reconcile_v2()


def _mark_use() -> None:
    global _use_filled
    _use_filled = True


def _fill_use(runs: dict[str, dict[str, Any]]) -> None:
    """Every run's own tokens by model ("use"), for the runs that ended before the ledger kept them, from their logs;
    once (a "use-filled" line). The run's "tokens" becomes its own share too (cum False): the step between two running
    totals, which the page took before, was wrong where runs of one session overlapped."""
    if _use_filled:
        return
    if LEDGER.exists() and '"use-filled"' in LEDGER.read_text(encoding="utf-8", errors="replace"):
        return _mark_use()
    rows = []
    for rid, r in runs.items():
        if "use" not in r and r.get("end") and r.get("thread"):
            got = log_tokens(config.LOGS / f"{r.get('thread')}-{rid}.jsonl")
            if got.get("use"):
                rows.append({"ev": "update", "run": rid, "tokens": got["tokens"], "cum": bool(got.get("cum")), "use": got["use"]})
    _append([*rows, {"ev": "use-filled", "at": now_s()}])
    _mark_use()


def _mark_spend() -> None:
    global _spend_filled
    _spend_filled = True


def _fill_spend(runs: dict[str, dict[str, Any]]) -> None:
    """Spend for the runs that ended before the ledger kept it, from their logs; once (a "spend-filled" line)."""
    if _spend_filled:
        return
    if LEDGER.exists() and '"spend-filled"' in LEDGER.read_text(encoding="utf-8", errors="replace"):
        return _mark_spend()
    rows = []
    for rid, r in runs.items():
        if "spend" not in r and r.get("engine") in (None, "", engines.CLAUDE):
            got = log_tokens(config.LOGS / f"{r.get('thread')}-{rid}.jsonl")
            keep: dict[str, Any] = {k: got[k] for k in ("spend", "spendBy", "agentTurns") if k in got}
            if keep:
                rows.append({"ev": "update", "run": rid, **keep})
    _append([*rows, {"ev": "spend-filled", "at": now_s()}])
    _mark_spend()


def _mark_tokens() -> None:
    global _tokens_filled
    _tokens_filled = True


def _fill_tokens(runs: dict[str, dict[str, Any]]) -> None:
    """Tokens for backfilled runs from a ledger written before they were counted; once (a "tokens-filled" line)."""
    if _tokens_filled:
        return
    if LEDGER.exists() and '"tokens-filled"' in LEDGER.read_text(encoding="utf-8", errors="replace"):
        return _mark_tokens()
    rows = []
    for rid, r in runs.items():
        if r.get("backfilled") and "tokens" not in r:
            got = log_tokens(config.LOGS / f"{r.get('thread')}-{rid}.jsonl")
            if got:
                if got.get("cum") and r.get("kind") == "review":
                    got["cum"] = False
                rows.append({"ev": "update", "run": rid, **got})
    _append([*rows, {"ev": "tokens-filled", "at": now_s()}])
    _mark_tokens()


# ---- cumulative session differencing (shared by summary, stats, and tokenstats) ------------------------------------

def resolve_own_runs(runs: dict[str, dict[str, Any]]) -> dict[str, tuple[float | None, dict[str, dict[str, Any]] | None]]:
    """Derive each run's own (tokens, use) share.

    Runs with cum=True (resumed codex exec / codex cloud sessions, or legacy Claude running totals) are differenced
    against the previous run in the same (engine, session or thread) stream sorted by start time. If primary tokens
    drop by >5% (new session or compaction reset), the baseline resets to the new run's counts."""
    groups: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    out: dict[str, tuple[float | None, dict[str, dict[str, Any]] | None]] = {}
    for rid, r in runs.items():
        if r.get("suspect") or codex_unreported(r):
            out[rid] = (None, None)
            continue
        eng = str(r.get("engine") or engines.CLAUDE)
        key = (eng, str(r.get("session") or r.get("thread") or rid))
        groups.setdefault(key, []).append((rid, r))
    for items in groups.values():
        items.sort(key=lambda pair: (float(pair[1].get("at") or pair[1].get("end") or 0.0), pair[0]))
        prev_tok: float = 0.0
        prev_use: dict[str, dict[str, Any]] | None = None
        prev_primary: int = 0
        for rid, r in items:
            raw_use = r.get("use") if isinstance(r.get("use"), dict) and r["use"] else None
            tok = r.get("tokens")
            if r.get("cum") and r.get("kind") != "review":
                if raw_use is not None:
                    cur_primary = _primary(raw_use)
                    reset = prev_use is None or (prev_primary > 0 and cur_primary < prev_primary * 0.95)
                    own_use = _difference(raw_use, {} if reset else prev_use or {}, r.get("engine") or "")
                    prev_use = {m: dict(u) for m, u in raw_use.items() if isinstance(u, dict)}
                    prev_primary = cur_primary
                    own_tok = float(sum(u["in"] + u["cw"] + u["out"] for u in own_use.values()))
                    prev_tok = float(cur_primary)
                    out[rid] = (own_tok, own_use)
                elif isinstance(tok, (int, float)):
                    own_tok = float(tok) - prev_tok if tok >= prev_tok else float(tok)
                    prev_tok = float(tok)
                    out[rid] = (own_tok, None)
                else:
                    out[rid] = (None, None)
            else:
                # A non-cumulative first turn on a session (e.g. initial codex exec --cloud before resume) seeds the
                # baseline so a subsequent cum=True resumed turn subtracts turn 1 instead of counting turn 1 twice.
                if raw_use is not None and r.get("kind") != "review":
                    cur_primary = _primary(raw_use)
                    if prev_use is None:
                        prev_use = {m: dict(u) for m, u in raw_use.items() if isinstance(u, dict)}
                        prev_primary = cur_primary
                if isinstance(tok, (int, float)) and prev_tok == 0.0 and r.get("kind") != "review":
                    prev_tok = float(tok)
                out[rid] = (float(tok) if isinstance(tok, (int, float)) else None, raw_use)
    return out


# ---- the dashboard's numbers ---------------------------------------------------------------------------------------

def _value(r: dict[str, Any], dim: str) -> str:
    v = r.get(dim)
    if dim == "model" and not v:
        return "(unknown)"
    return str(v) if v not in (None, "") else "(unknown)"


def stats(period: str = "week", by: str = "engine", filters: dict[str, list[str]] | None = None,
          runs: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> dict[str, Any]:
    """Counts for the page. period: day (24 hourly bars), week (7 daily bars) or month (30 daily bars), local time.
    by: the dimension the bars are stacked by. filters: {dimension: [values]} each run must match."""
    period = period if period in PERIODS else "week"
    by = by if by in DIMS else "engine"
    flt = {k: set(v) for k, v in (filters or {}).items() if k in DIMS and v}
    if runs is None:
        runs, _ = load()
    n_buckets, size = PERIODS[period]
    now = now_s() if now is None else now
    lt = time.localtime(now)
    if size == 3600:
        top = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, 0, 0, 0, 0, -1))
        starts = [top - (n_buckets - 1 - i) * 3600 for i in range(n_buckets)]
    else:
        starts = []
        for i in range(n_buckets):        # calendar days, so a change to or from summer time doesn't shift a bar
            d = n_buckets - 1 - i
            starts.append(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - d, 0, 0, 0, 0, 0, -1)))
    begin, finish = starts[0], starts[-1] + size + 1

    def bucket(at: float) -> int:
        i = 0
        for j, s in enumerate(starts):
            if at >= s:
                i = j
        return i

    in_period = [r for r in runs.values() if isinstance(r.get("at"), (int, float)) and begin <= r["at"] < finish]
    options = {d: sorted({_value(r, d) for r in in_period}) for d in DIMS}
    chosen = [r for r in in_period if all(_value(r, d) in vals for d, vals in flt.items())]
    series: dict[str, list[int]] = {}
    thread_sets: list[set[str]] = [set() for _ in starts]
    breakdown: dict[str, dict[str, Any]] = {}
    for r in chosen:
        b = bucket(r["at"])
        key = _value(r, by)
        series.setdefault(key, [0] * n_buckets)[b] += 1
        thread_sets[b].add(str(r.get("thread")))
        row = breakdown.setdefault(key, {"value": key, "runs": 0, "threads": set(), "guessed": 0})
        row["runs"] += 1
        row["threads"].add(str(r.get("thread")))
        if GUESS_FIELD.get(by, by) in (r.get("guessed") or []):
            row["guessed"] += 1
    threads = {str(r.get("thread")) for r in chosen}
    keys = sorted(series, key=lambda k: (-sum(series[k]), k))
    return {
        "period": period, "by": by, "filters": {k: sorted(v) for k, v in flt.items()},
        "buckets": [{"start": int(s), "label": time.strftime("%H:00" if size == 3600 else "%a %d %b", time.localtime(s)),
                     "threads": len(thread_sets[i])} for i, s in enumerate(starts)],
        "series": [{"key": k, "counts": series[k]} for k in keys],
        "breakdown": [{"value": b["value"], "runs": b["runs"], "threads": len(b["threads"]), "guessed": b["guessed"]}
                      for b in sorted(breakdown.values(), key=lambda b: (-b["runs"], b["value"]))],
        "totals": {"threads": len(threads), "runs": len(chosen),
                   "perThread": round(len(chosen) / len(threads), 1) if threads else 0,
                   "backfilled": sum(1 for r in chosen if r.get("backfilled"))},
        "options": options, "dims": list(DIMS),
    }


def _build_summary(ledger: dict[str, dict[str, Any]], calls: list[dict[str, Any]],
                   uses: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Aggregate per-engine runs, own tokens, measured runs/calls, and estimated spend."""
    resolved = resolve_own_runs({rid: r for rid, r in ledger.items() if isinstance(r.get("at"), (int, float))})
    measured: list[dict[str, Any]] = []
    for rid, r in ledger.items():
        if isinstance(r.get("at"), (int, float)):
            own, own_use = resolved.get(rid, (None, None))
            measured.append(dict(r, own=own, own_use=own_use))
    rows = []
    for engine in (engines.CODEX, engines.CLAUDE, engines.ANTIGRAVITY, engines.PI):
        mine = [r for r in measured if r.get("engine", engines.CLAUDE) == engine]
        helpers = [r for r in calls if r.get("engine") == engine]
        helper_uses = [r for r in uses or [] if r.get("engine") == engine]
        helper_ids = {r["callId"] for r in helper_uses if r.get("callId")}
        paid = engines.caps_of(engine).paid
        parts = {"in": 0, "cr": 0, "cw": 0, "out": 0, "re": 0}
        for r in mine:
            for u in (r.get("own_use") or {}).values() if isinstance(r.get("own_use"), dict) else ():  # not session totals
                for k in parts:
                    parts[k] += int(u.get(k) or 0) if isinstance(u, dict) else 0
        costs: dict[str, float] = {}
        priced_runs = 0
        for r in [*mine, *helper_uses]:
            row_parts = price_parts(r, r.get("own_use") if "own_use" in r else r.get("use"))
            priced_runs += "own" in r and known_price(row_parts) is not None
            for source, usd in row_parts.items():
                costs[source] = costs.get(source, 0) + usd
        for r in helpers:
            if r.get("callId") not in helper_ids:
                source = price_source(engine, "", {"usd": r["cost"]})
                costs[source] = costs.get(source, 0) + r["cost"]
        measured_runs = sum(isinstance(r.get("own"), (int, float)) for r in mine)
        rows.append({"engine": engine, "runs": len(mine),
                     "tokens": sum(r.get("own") or 0 for r in mine) if measured_runs else None,
                     "input_tokens": parts["in"], "cached_input_tokens": parts["cr"], "cache_write_tokens": parts["cw"],
                     "output_tokens": parts["out"], "reasoning_tokens": parts["re"],
                     "measured_runs": measured_runs,
                     "measured_calls": len(helpers),
                     "measured_helpers": len(helper_uses),
                     "unreported_runs": sum(bool(r.get("end")) and r.get("own") is None and not r.get("suspect") for r in mine),
                     "suspect_runs": sum(bool(r.get("suspect")) for r in mine),
                     "unpriced_runs": sum(bool(r.get("own_use")) and any(not isinstance(u.get("usd"), (int, float))
                                          or price_source(engine, model, u) == "partial" for model, u in r["own_use"].items()) for r in mine),
                     "fallback_runs": sum(any(s in FALLBACK_PRICES for s in price_parts(r, r.get("own_use"))) for r in mine),
                     "estimated_spend": known_price(costs),
                     "priceBySource": {k: round(v, 6) for k, v in costs.items()},
                     "spend_runs": priced_runs,
                     **pricing.tag(paid),
                     "tracking": "enforced paid usage" if paid else "subscription · API-equivalent estimate, not billed"})
    return {"engines": rows, "note": "API list-price estimates; missing measurements are unknown, not zero spend. Subscription fees are separate."}


def summary() -> dict[str, Any]:
    """Measured ledger values; estimated API spend is not a subscription invoice."""
    _, _, _, cached_summary = _sync_ledger(LEDGER, want_runs=False, want_calls=False, want_summary=True)
    return cached_summary if cached_summary is not None else _build_summary({}, [])

"""The self-improving metrics loop: release boundaries, a federated fleet view, and the post-release evaluation.

A. Release boundaries. Every release that lands on `main` (a self-update's fast-forward, its restart, a start on a new
   commit) is one line of <data>/release-boundaries.jsonl. sync_release_boundaries_from_history() backfills them from
   generations.jsonl, updates.jsonl and (with a repository) the first-parent history of main.
B. Federated metrics. A master board sums the raw counts of every reachable board (this one and its peers) and divides
   the sums: a fleet rate is never an average of the boards' rates. A peer that can't be read is named in "unreachable".
C. The release evaluation. analyze_release_period() compares the inter-merge period that just ended with the one before
   it, and reads the threads of both periods (board.db read-only, the decision log, the run ledger, quality.jsonl) to
   name what moved each KPI: which threads, which permission cards, which failure signatures, which review rework,
   which spend outliers. It never writes to the data folder.
D. The trigger. trigger_post_release_eval() runs the analysis, keeps the report, tells Super, and (mode "agent") starts
   a read-only evaluation thread with the facts in its brief. maybe_trigger_on_release() does it on a new release when
   the setting metrics_feedback.auto_eval_on_release is true (off by default).

All reads are bounded to the periods analysed: the decision log lines are filtered on their time stamp before they are
parsed, and the database is read with targeted SQL on a read-only connection.
"""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import re
import sqlite3
import statistics
import subprocess
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from typing import Any, Protocol

from . import config, fence, measurements, store, textrules, usage

Row = dict[str, Any]

BOUNDARIES_FILE = "release-boundaries.jsonl"
REPORT_DIR = "metrics-feedback"
RELEASE_BRANCH = "main"
TOP_N = 5
FLAT_PCT = 2.0                  # a KPI that moved less than this (percent) is flat
_lock = threading.Lock()
_PR_RE = re.compile(r"\(#(\d+)\)|Merge pull request #(\d+)")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_AT_RE = re.compile(r'"at"\s*:\s*"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"')
_MONTH_FILE_RE = re.compile(r"decisions-(\d{4})-(\d{2})\.jsonl$")
_QUALITY_METRICS = ("firstPassGreenRate", "merge", "allocation", "hotfix", "defect")
OWNER_FACING = ("ask-user", "pause", "park", "complete")
HUMAN_SOURCES = ("user", "owner")

# +1: more is better, -1: less is better, 0: neither (a count shown beside the other)
DIRECTION = {
    "decisionsPerThread": -1, "firstPassGreenRate": 1, "costPerCleanMergedPR": -1, "spendPerThread": -1,
    "turnsPerThread": -1, "tokensPerThread": -1, "threadsPerDay": 1, "reworkShare": -1, "automatedSharePct": 1,
    "humanSharePct": -1, "reviewMustFixCatchRate": -1, "failovers": -1, "medianCycleSeconds": -1,
}
KPIS = tuple(DIRECTION)


# ---- A. release boundaries ------------------------------------------------------------------------------------------

def _dir(data_dir: Any) -> pathlib.Path:
    return pathlib.Path(data_dir) if data_dir is not None else config.DATA


def _read_jsonl(path: pathlib.Path) -> Iterable[Row]:
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _num(v: Any) -> float | None:
    return float(v) if type(v) in (int, float) and math.isfinite(v) else None


def load_release_boundaries(data_dir: Any = None) -> list[Row]:
    """Every recorded boundary, oldest first."""
    rows = [r for r in _read_jsonl(_dir(data_dir) / BOUNDARIES_FILE) if _num(r.get("ts")) is not None and r.get("new_commit")]
    return sorted(rows, key=lambda r: (float(r["ts"]), str(r.get("event") or "")))


def _boundary_row(*, branch: str, old_commit: str, new_commit: str, event: str, ts: float, generation_id: str,
                  pr_number: int | None, subject: str, metrics_snapshot: Row | None) -> Row:
    row: Row = {
        "id": f"rb_{new_commit[:12]}_{event}", "ts": ts, "branch": branch, "event": event,
        "old_commit": old_commit, "new_commit": new_commit, "generation_id": generation_id,
        "pr_number": pr_number, "subject": textrules.short(subject, 200) if subject else "", "recorded_at": time.time(),
    }
    if metrics_snapshot:
        row["metrics_snapshot"] = metrics_snapshot
    return row


def record_release_boundary(data_dir: Any, *, branch: str, old_commit: str, new_commit: str, event: str,
                            ts: float | None = None, generation_id: str = "", pr_number: int | None = None,
                            subject: str = "", metrics_snapshot: Row | None = None, force: bool = False) -> Row | None:
    """Append one boundary when it is a release on main (or force), once per (new_commit, event). Returns the new line,
    None when it was skipped (another branch, no commit, or already there)."""
    if (branch != RELEASE_BRANCH and not force) or not new_commit or not event:
        return None
    path = _dir(data_dir) / BOUNDARIES_FILE
    with _lock:
        for r in _read_jsonl(path):
            if r.get("new_commit") == new_commit and r.get("event") == event:
                return None
        row = _boundary_row(branch=branch or RELEASE_BRANCH, old_commit=str(old_commit or ""), new_commit=str(new_commit),
                            event=str(event), ts=float(ts if ts is not None else time.time()),
                            generation_id=str(generation_id or ""), pr_number=pr_number if type(pr_number) is int else None,
                            subject=str(subject or ""), metrics_snapshot=metrics_snapshot)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def _git(repo_dir: Any, *args: str, timeout: float = 30) -> str | None:
    try:
        p = subprocess.run(["git", *config.GIT_SAFE, "-C", str(repo_dir), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def pr_number_of(subject: str) -> int | None:
    m = _PR_RE.search(subject or "")
    return int(m.group(1) or m.group(2)) if m else None


def git_main_history(repo_dir: Any, branch: str = RELEASE_BRANCH) -> list[Row]:
    """The first-parent commits of the branch, oldest first: sha, time, subject, pull request number."""
    if repo_dir is None or not (pathlib.Path(repo_dir) / ".git").exists():
        return []
    out = _git(repo_dir, "log", "--first-parent", "--format=%H|%ct|%s", branch, "--")
    rows = []
    for line in (out or "").splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3 and _SHA_RE.match(parts[0]) and parts[1].isdigit():
            rows.append({"sha": parts[0], "ts": float(parts[1]), "subject": parts[2], "pr": pr_number_of(parts[2])})
    rows.reverse()
    return rows


def sync_release_boundaries_from_history(data_dir: Any = None, *, repo_dir: Any = None, branch: str = RELEASE_BRANCH,
                                         write: bool = True) -> list[Row]:
    """The boundaries of main from what the board already recorded: each commit change in generations.jsonl, each
    applied update and restart in updates.jsonl, and each first-parent commit of main (with a repository). With
    write=False nothing is written: the merged list is returned as it would be."""
    folder = _dir(data_dir)
    existing = load_release_boundaries(folder)
    seen = {(r["new_commit"], r.get("event")) for r in existing}
    history = git_main_history(repo_dir, branch)
    on_main = {h["sha"] for h in history}
    if history:
        ancestry = _git(repo_dir, "rev-list", branch, "--")
        on_main |= set((ancestry or "").split())

    def belongs(sha: str) -> bool:
        return not on_main or sha in on_main or any(s.startswith(sha) for s in on_main if len(sha) < 40)

    found: list[Row] = []

    def add(**kw: Any) -> None:
        key = (kw["new_commit"], kw["event"])
        if key in seen or not kw["new_commit"]:
            return
        seen.add(key)
        found.append(_boundary_row(branch=branch, metrics_snapshot=None, **kw))

    prev = ""
    for g in sorted(_read_jsonl(folder / "generations.jsonl"), key=lambda r: _num(r.get("at")) or 0):
        commit, at = str(g.get("commit") or ""), _num(g.get("at"))
        if commit and at is not None and commit != prev:
            if prev and belongs(commit):
                add(old_commit=prev, new_commit=commit, event="generation-commit", ts=at, generation_id=str(g.get("gen") or ""),
                    pr_number=None, subject="")
            prev = commit
    for u in _read_jsonl(folder / "updates.jsonl"):
        at, new = _num(u.get("ts")), str(u.get("new") or "")
        if u.get("event") in ("applied", "restart") and at is not None and new and belongs(new):
            add(old_commit=str(u.get("old") or ""), new_commit=new, event=f"update-{u['event']}", ts=at, generation_id="",
                pr_number=None, subject="")
    parent = ""
    for h in history:
        add(old_commit=parent, new_commit=h["sha"], event="main-merge", ts=h["ts"], generation_id="", pr_number=h["pr"],
            subject=h["subject"])
        parent = h["sha"]
    if write:
        for r in found:
            record_release_boundary(folder, branch=branch, old_commit=r["old_commit"], new_commit=r["new_commit"],
                                    event=r["event"], ts=r["ts"], generation_id=r["generation_id"], pr_number=r["pr_number"],
                                    subject=r["subject"], force=True)
    return sorted([*existing, *found], key=lambda r: (float(r["ts"]), str(r.get("event") or "")))


def release_points(boundaries: list[Row]) -> list[Row]:
    """One point per released commit (its earliest boundary), oldest first: the edges of the inter-merge periods."""
    first: dict[str, Row] = {}
    for b in boundaries:
        sha = str(b.get("new_commit") or "")
        ts = _num(b.get("ts"))
        if not sha or ts is None:
            continue
        if sha not in first or ts < first[sha]["ts"]:
            first[sha] = {"commit": sha, "ts": ts, "event": b.get("event"), "pr_number": b.get("pr_number"),
                          "subject": b.get("subject") or ""}
    return sorted(first.values(), key=lambda p: p["ts"])


def latest_boundary_commit(data_dir: Any = None) -> str:
    rows = load_release_boundaries(data_dir)
    return str(rows[-1]["new_commit"]) if rows else ""


# ---- reading the traces of a span (read-only) -----------------------------------------------------------------------

def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _month_key(t: float) -> tuple[int, int]:
    g = time.gmtime(t)
    return g.tm_year, g.tm_mon


def _decision_files(folder: pathlib.Path, lo: float, hi: float) -> list[pathlib.Path]:
    """The decision log files that can hold lines of [lo, hi): a rotated month outside the span is not opened."""
    out = []
    first, last = _month_key(lo), _month_key(hi)
    for p in store.log_files(folder):
        m = _MONTH_FILE_RE.search(p.name)
        if m and not first <= (int(m.group(1)), int(m.group(2))) <= last:
            continue
        out.append(p)
    return out


def _decisions(folder: pathlib.Path, lo: float, hi: float) -> list[Row]:
    """The decision lines of [lo, hi), each with its time as "_at". A line's stamp is read before the line is parsed."""
    lo_s, hi_s = _iso(lo), _iso(hi)
    out = []
    for p in _decision_files(folder, lo, hi):
        try:
            f = open(p, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for line in f:
                m = _AT_RE.search(line)
                if m is None or not lo_s <= m.group(1) < hi_s:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    d["_at"] = float(store.ts(d.get("at")))
                    out.append(d)
    out.sort(key=lambda d: d["_at"])
    return out


def _runs(folder: pathlib.Path, lo: float, hi: float) -> list[Row]:
    """The runs of the ledger that started in [lo, hi) (their lines merged, as usage.load does), oldest first."""
    runs: dict[str, Row] = {}
    for r in _read_jsonl(folder / "usage.jsonl"):
        if r.get("ev") in ("call", "compaction", "backfill"):
            continue
        usage.merge_row(runs, r)
    out = []
    for rid, r in runs.items():
        at = _num(r.get("at"))
        if at is not None and lo <= at < hi:
            out.append(dict(r, run=rid))
    out.sort(key=lambda r: r["at"])
    return out


def _quality(folder: pathlib.Path) -> list[Row]:
    rows = []
    wanted = tuple(f'"{m}"' for m in _QUALITY_METRICS)
    try:
        f = open(folder / "quality.jsonl", encoding="utf-8", errors="replace")
    except OSError:
        return []
    with f:
        for line in f:
            if '"metric"' not in line or not any(w in line for w in wanted):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                rows.append(r)
    return measurements.unique(rows)


def _ro_db(folder: pathlib.Path) -> sqlite3.Connection | None:
    path = folder / "board.db"
    if not path.is_file():
        return None
    # mode=ro still makes the -wal and -shm side files of a WAL database when they are missing. They are there while
    # the board has the database open (a writer may be at work: read through them); without them nobody writes, and
    # the file is read as immutable, so nothing at all appears beside it.
    live = path.with_name(path.name + "-wal").exists()
    try:
        con = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if live else "?mode=ro&immutable=1"), uri=True, timeout=5)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con
    except sqlite3.Error:
        return None


def _state_json(folder: pathlib.Path) -> Row:
    try:
        data = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class Traces:
    """What the threads of [lo, hi) left behind, read once: decision lines, runs, permission cards, quality rows, and
    the metadata of the threads asked for. Nothing is written."""

    def __init__(self, data_dir: Any, lo: float, hi: float) -> None:
        self.folder = _dir(data_dir)
        self.lo, self.hi = lo, hi
        self.decisions = _decisions(self.folder, lo, hi)
        self.runs = _runs(self.folder, lo, hi)
        self.quality = _quality(self.folder)
        self._state: Row | None = None
        self.source = "board.db" if (self.folder / "board.db").is_file() else "state.json"
        self.permissions = self._permissions()
        self._meta: dict[str, Row] = {}

    def _state_cached(self) -> Row:
        if self._state is None:
            self._state = _state_json(self.folder)
        return self._state

    def _permissions(self) -> list[Row]:
        bodies: list[Row] = []
        con = _ro_db(self.folder)
        if con is not None:
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
                join = "t.display_id" if "display_id" in cols else "t.id"
                for body, code in con.execute(
                        f"SELECT p.body_json, {join} FROM permissions p LEFT JOIN threads t ON t.id = p.thread_id"):  # noqa: S608
                    try:
                        b = json.loads(body)
                    except ValueError:
                        continue
                    if isinstance(b, dict):
                        if code and not str(b.get("thread") or "").startswith("T"):
                            b["thread"] = code
                        bodies.append(b)
            except sqlite3.Error:
                bodies = []
            finally:
                con.close()
        if not bodies and con is None:
            self.source = "state.json"
            bodies = [p for p in self._state_cached().get("permissions") or [] if isinstance(p, dict)]
        out = []
        for p in bodies:
            at = float(store.ts(p.get("at")))
            if self.lo <= at < self.hi and p.get("thread"):
                out.append(dict(p, _at=at))
        return out

    def thread_meta(self, tids: Iterable[str]) -> dict[str, Row]:
        """title, repo, engine, model, size of these threads (board.db by display code, else state.json)."""
        want = [t for t in {str(t) for t in tids} if t and t not in self._meta]
        if want:
            found: dict[str, Row] = {}
            con = _ro_db(self.folder)
            if con is not None:
                try:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
                    key = "display_id" if "display_id" in cols else "id"
                    for i in range(0, len(want), 500):
                        chunk = want[i:i + 500]
                        marks = ",".join("?" * len(chunk))
                        for code, body in con.execute(f"SELECT {key}, body_json FROM threads WHERE {key} IN ({marks})", chunk):  # noqa: S608
                            try:
                                found[str(code)] = json.loads(body)
                            except ValueError:
                                continue
                except sqlite3.Error:
                    pass
                finally:
                    con.close()
            missing = [t for t in want if t not in found]
            if missing:
                threads = self._state_cached().get("threads") or {}
                for t in missing:
                    if isinstance(threads.get(t), dict):
                        found[t] = threads[t]
            for t in want:
                b = found.get(t) or {}
                self._meta[t] = {"title": textrules.short(str(b.get("title") or ""), 90), "engine": str(b.get("engine") or ""),
                                 "model": str(b.get("model") or ""), "size": str(b.get("size") or b.get("sizeEstimate") or ""),
                                 "repo": str(b.get("repo") or ""), "status": str(b.get("status") or "")}
        return {t: self._meta.get(str(t), {}) for t in tids}


# ---- the numbers of one span --------------------------------------------------------------------------------------

def _run_spend(r: Row) -> float:
    amount = usage.known_price(usage.price_parts(r, r.get("use") if isinstance(r.get("use"), dict) else None))
    return float(amount or 0.0)


def _run_tokens(r: Row) -> tuple[int, int]:
    """(tokens: new input + cache writes + output, cache-write tokens) of one run."""
    use = r.get("use") if isinstance(r.get("use"), dict) else None
    if use:
        tok = sum(int(u.get("in") or 0) + int(u.get("cw") or 0) + int(u.get("out") or 0) for u in use.values() if isinstance(u, dict))
        cw = sum(int(u.get("cw") or 0) for u in use.values() if isinstance(u, dict))
        return tok, cw
    t = r.get("tokens")
    return (int(t) if type(t) is int else 0), 0


def _is_work(tid: str, kind: Any) -> bool:
    return bool(tid) and tid != "ORCH" and str(kind or "work") == "work"


def _owner_facing(decisions: list[Row]) -> list[Row]:
    """The decision lines that reached the owner (board/stats.py): ask, pause, a park on the owner, a completion; the
    same outcome decided again on the same run counts once."""
    from . import stats
    told: dict[str, tuple[str, str]] = {}
    out = []
    for d in decisions:
        k, tid = d.get("decision"), str(d.get("thread") or "")
        if k not in OWNER_FACING or not tid:
            continue
        if k == "park" and d.get("park_on") in stats.PARK_NOBODY:
            continue
        run = str((d.get("inputs") or {}).get("run") or "") if isinstance(d.get("inputs"), dict) else ""
        if run and told.get(tid) == (k, run):
            continue
        told[tid] = (str(k), run)
        out.append(d)
    return out


def _card_reaches_owner(p: Row) -> bool:
    return not p.get("auto") or p.get("by") == "no answer"


def _owner_burden(decisions: list[Row], perms: list[Row]) -> tuple[list[tuple[str, str, Row]], int]:
    """What "decisions reaching you" counts (the same rule as board/stats.py): what the owner did (an answer the log
    attributes to them, a permission card they decided) plus the questions and cards still waiting on them. An ask the
    owner answered afterwards is that answer, not a second decision. Completions, parks and pauses are automated: they
    come back as the second value (a count) and are never added in.
    Each event is (thread, "owner" | "escalation", the decision line or card it stands on)."""
    events: list[tuple[str, str, Row]] = []
    acted: dict[str, list[float]] = defaultdict(list)
    for d in decisions:
        tid = str(d.get("thread") or "")
        if tid and str(d.get("source") or "") in HUMAN_SOURCES and d.get("decision") != "relayed":
            events.append((tid, "owner", d))
            acted[tid].append(d["_at"])
    for p in perms:
        if p.get("thread") and not p.get("auto") and store.ts(p.get("decidedAt")):
            events.append((str(p["thread"]), "owner", p))
            acted[str(p["thread"])].append(store.ts(p["decidedAt"]))
    automated = 0
    for d in _owner_facing(decisions):
        if d.get("decision") != "ask-user":
            automated += 1
        elif not any(t >= d["_at"] for t in acted.get(str(d["thread"]), ())):
            events.append((str(d["thread"]), "escalation", d))
    for p in perms:
        if not p.get("thread") or not _card_reaches_owner(p) or store.ts(p.get("decidedAt")):
            continue
        if p.get("auto") or p.get("state") in ("waiting", "deciding"):        # nobody answered it: it waits for the owner
            events.append((str(p["thread"]), "escalation", p))
    return events, automated


def _step_head(p: Row) -> str:
    """What a permission card asked for, as a short rule: the tool and the first two words of a shell command."""
    tool = str(p.get("tool") or "?")
    raw = p.get("input")
    inp: Row = raw if isinstance(raw, dict) else {}
    cmd = inp.get("command") if tool in ("Bash", "PowerShell") else None
    if isinstance(cmd, str) and cmd.strip():
        words = [w for w in re.split(r"\s+", cmd.strip()) if w][:2]
        return textrules.short(f"{tool}: {' '.join(words)}", 60)
    for key in ("file_path", "path", "url"):
        if isinstance(inp.get(key), str):
            return f"{tool}: {pathlib.PurePath(inp[key]).suffix or key}"
    return tool


def span_counts(tr: Traces, lo: float, hi: float) -> Row:
    """The raw counts of [lo, hi) that every KPI is a ratio of (the federation's unit: counts add up across boards)."""
    from . import scorecard, stats
    runs = [r for r in tr.runs if lo <= r["at"] < hi]
    decisions = [d for d in tr.decisions if lo <= d["_at"] < hi]
    perms = [p for p in tr.permissions if lo <= p["_at"] < hi]
    work_runs = [r for r in runs if _is_work(str(r.get("thread") or ""), r.get("kind"))]
    work = {str(r["thread"]) for r in work_runs}
    events, automated = _owner_burden(decisions, perms)
    work_events = [e for e in events if e[0] in work]
    by_reason = Counter(why for _, why, _ in work_events)
    turn_rows = [r for r in work_runs if type(r.get("agentTurns")) is int]
    tok_rows = [(str(r["thread"]), *_run_tokens(r)) for r in work_runs]
    tok_threads = {t for t, tok, _ in tok_rows if tok > 0}
    spend = sum(_run_spend(r) for r in runs)
    work_spend = sum(_run_spend(r) for r in work_runs)
    # who decided: the split lines (scorecard._split_kind) and the owner's own answers on cards
    decider: Counter[str] = Counter()
    for d in decisions:
        engine, supervisor, orchestrator, _ = scorecard._split_kind(d)
        decider["engine"] += engine
        decider["supervisor"] += supervisor
        decider["orchestrator"] += orchestrator
        if str(d.get("source") or "") in HUMAN_SOURCES and d.get("decision") not in ("relayed",):
            decider["owner"] += 1
    decider["owner"] += sum(1 for p in perms if not p.get("auto") and store.ts(p.get("decidedAt")))
    # reviews, rework, failovers
    results, _ = stats.review_results(decisions, lo, hi)
    results = [d for d in results if not d.get("failed") and type(d.get("must_count")) is int]
    rework = {str(d.get("thread")) for d in results if d["must_count"] > 0 and d.get("thread")}
    rework |= {str(d.get("thread")) for d in decisions if d.get("decision") == "review-findings" and d.get("reopens")}
    failovers = sum(1 for d in decisions if d.get("decision") == "failover")
    # first-pass green and the clean merged PRs' cost (measurements: the same cohort the scorecard reads)
    audit = measurements.audit(tr.quality, lo, hi)
    fpg = audit.get("firstPassGreenRate") or {}
    deliv = measurements.delivery(tr.quality, lo, hi, max(hi, time.time()))
    cost = deliv.get("costPerCleanMergedPR") or {}
    # cycle: a completed work thread, from its first run in the span to its completion
    first_run: dict[str, float] = {}
    for r in work_runs:
        first_run.setdefault(str(r["thread"]), r["at"])
    completed = {str(d.get("thread")) for d in decisions if d.get("decision") == "complete" and str(d.get("thread")) in work}
    models: dict[str, Row] = {}
    for r in runs:
        m = models.setdefault(textrules.short(str(r.get("model") or "unknown"), 60), {"runs": 0, "tokens": 0, "spend_usd": 0.0, "threads": set()})
        m["runs"] += 1
        m["tokens"] += _run_tokens(r)[0]
        m["spend_usd"] += _run_spend(r)
        if _is_work(str(r.get("thread") or ""), r.get("kind")):
            m["threads"].add(str(r["thread"]))
    cycles = sorted(d["_at"] - first_run[str(d["thread"])] for d in decisions
                    if d.get("decision") == "complete" and str(d.get("thread")) in first_run
                    and d["_at"] >= first_run[str(d["thread"])])
    agent_hours = sum(max(0.0, min(float(_num(r.get("end")) or r["at"]), hi) - r["at"]) for r in runs) / 3600
    return {
        "from": lo, "to": hi, "days": round(max((hi - lo) / 86400, 1e-9), 4),
        "work_threads": len(work), "completed_threads": len(completed), "work_decisions": len(work_events),
        "decisions_by": dict(by_reason),
        "models": {k: {"runs": v["runs"], "tokens": v["tokens"], "spend_usd": round(v["spend_usd"], 6), "threads": len(v["threads"])}
                   for k, v in sorted(models.items(), key=lambda kv: -kv[1]["tokens"])[:20]},
        "all_decisions": len(events), "automated_events": automated,
        "owner_actions": sum(1 for e in events if e[1] == "owner"),
        "open_escalations": sum(1 for e in events if e[1] == "escalation"),
        "first_pass_green_num": int(fpg.get("numerator") or 0), "first_pass_green_den": int(fpg.get("denominator") or 0),
        "clean_pr_spend_usd": round(float(cost.get("numerator") or 0.0), 6), "clean_merged_prs": int(cost.get("denominator") or 0),
        "work_turns": sum(int(r["agentTurns"]) for r in turn_rows), "turn_threads": len({str(r["thread"]) for r in turn_rows}),
        "work_tokens": sum(tok for _, tok, _ in tok_rows), "token_threads": len(tok_threads),
        "cache_write_tokens": sum(cw for _, _, cw in tok_rows),
        "spend_usd": round(spend, 6), "work_spend_usd": round(work_spend, 6), "spend_threads": len(work),
        "runs": len(runs), "agent_hours": round(agent_hours, 3),
        "decider": {k: int(decider.get(k, 0)) for k in ("engine", "orchestrator", "supervisor", "owner")},
        "review_results": len(results), "review_must": sum(1 for d in results if d["must_count"] > 0),
        "rework_threads": len(rework & work), "failovers": failovers,
        "cycle_samples": [round(c, 1) for c in cycles[:2000]], "cycle_count": len(cycles),
    }


def _ratio(a: float, b: float, k: int = 4) -> float | None:
    return round(a / b, k) if b else None


def derive(c: Row) -> Row:
    """The KPIs of a set of counts: each a sum over a sum (one board's counts, or the fleet's summed ones)."""
    dec = c.get("decider") or {}
    automated = int(dec.get("engine", 0)) + int(dec.get("orchestrator", 0)) + int(dec.get("supervisor", 0))
    human = int(dec.get("owner", 0))
    total = automated + human
    samples = c.get("cycle_samples") or []
    return {
        "decisionsPerThread": _ratio(c.get("work_decisions", 0), c.get("work_threads", 0)),
        "firstPassGreenRate": _ratio(c.get("first_pass_green_num", 0), c.get("first_pass_green_den", 0)),
        "costPerCleanMergedPR": _ratio(c.get("clean_pr_spend_usd", 0.0), c.get("clean_merged_prs", 0)),
        "spendPerThread": _ratio(c.get("work_spend_usd", 0.0), c.get("spend_threads", 0)),
        "turnsPerThread": _ratio(c.get("work_turns", 0), c.get("turn_threads", 0), 2),
        "tokensPerThread": _ratio(c.get("work_tokens", 0), c.get("token_threads", 0), 1),
        "threadsPerDay": _ratio(c.get("work_threads", 0), c.get("days", 0), 3),
        "reworkShare": _ratio(c.get("rework_threads", 0), c.get("work_threads", 0)),
        "automatedSharePct": round(100 * automated / total, 2) if total else None,
        "humanSharePct": round(100 * human / total, 2) if total else None,
        "reviewMustFixCatchRate": _ratio(c.get("review_must", 0), c.get("review_results", 0)),
        "failovers": int(c.get("failovers", 0)),
        "medianCycleSeconds": round(statistics.median(samples), 1) if samples else None,
        "decisionsBy": dict(c.get("decisions_by") or {}),
        "agentHours": c.get("agent_hours"),
    }


# ---- B. federated aggregation -------------------------------------------------------------------------------------

class PeerMetricsCollector(Protocol):
    """One board's counts for [lo, hi): {"board_id", "counts": span_counts(...)} (plugins may add their own)."""
    board_id: str

    def collect(self, lo: float, hi: float) -> Row: ...


def local_metrics(data_dir: Any, lo: float, hi: float, board_id: str = "local") -> Row:
    """This board's counts and KPIs of [lo, hi): what /remote/v1/metrics serves."""
    tr = Traces(data_dir, lo, hi)
    counts = span_counts(tr, lo, hi)
    return {"board_id": board_id, "from": lo, "to": hi, "counts": counts, "kpis": derive(counts)}


class LocalMetricsCollector:
    def __init__(self, data_dir: Any = None, board_id: str = "local") -> None:
        self.data_dir, self.board_id = data_dir, board_id

    def collect(self, lo: float, hi: float) -> Row:
        return local_metrics(self.data_dir, lo, hi, self.board_id)


class RemotePeerMetricsCollector:
    """A federation peer's /remote/v1/metrics, through the runtime's transport (a signed request)."""

    def __init__(self, target: Any, transport: Any) -> None:
        self.target, self.transport = target, transport
        self.board_id = str(getattr(target, "board_id", "") or "peer")

    def collect(self, lo: float, hi: float) -> Row:
        fetch = getattr(self.transport, "fetch_metrics", None)
        if fetch is None:
            raise RuntimeError("this transport can't read metrics")
        data = fetch(self.target, lo, hi)
        if not isinstance(data, dict) or not isinstance(data.get("counts"), dict):
            raise RuntimeError("the peer sent no metrics")
        return data


def peer_collectors(runtime: Any = None) -> list[PeerMetricsCollector]:
    """This board and every configured federation peer."""
    out: list[PeerMetricsCollector] = []
    if runtime is None:
        from . import federation
        runtime = federation.active_runtime()
    board_id = str(getattr(getattr(runtime, "cfg", None), "board_id", "") or config.setting("board_name") or "local")
    out.append(LocalMetricsCollector(config.DATA, board_id))
    if runtime is not None:
        for target in getattr(runtime.cfg, "peers", None) or []:
            out.append(RemotePeerMetricsCollector(target, runtime.transport))
    return out


_NUMERIC_COUNTS = ("work_threads", "completed_threads", "work_decisions", "all_decisions", "automated_events", "owner_actions", "open_escalations", "first_pass_green_num", "first_pass_green_den",
                   "clean_pr_spend_usd", "clean_merged_prs", "work_turns", "turn_threads", "work_tokens", "token_threads",
                   "cache_write_tokens", "spend_usd", "work_spend_usd", "spend_threads", "runs", "agent_hours",
                   "review_results", "review_must", "rework_threads", "failovers", "cycle_count")


def _clean_id(value: Any) -> str:
    return textrules.short(re.sub(r"[^\w.:@-]+", "-", fence.clean(str(value or ""), fence.new_marker())).strip("-") or "peer", 64)


def _clean_models(raw: Any) -> list[Row]:
    """A board's per-model counts as a short list, busiest first (a peer's names are untrusted: cleaned and capped)."""
    out: list[Row] = []
    if isinstance(raw, dict):
        for name, v in raw.items():
            if isinstance(v, dict):
                out.append({"model": _clean_id(name), "runs": int(_num(v.get("runs")) or 0), "tokens": int(_num(v.get("tokens")) or 0),
                            "spend_usd": round(float(_num(v.get("spend_usd")) or 0.0), 4), "threads": int(_num(v.get("threads")) or 0)})
    return sorted(out, key=lambda m: -m["tokens"])[:20]


def _sum_counts(parts: list[Row], lo: float, hi: float) -> Row:
    total: Row = {"from": lo, "to": hi, "days": round(max((hi - lo) / 86400, 1e-9), 4), "decisions_by": {},
                  "decider": {"engine": 0, "orchestrator": 0, "supervisor": 0, "owner": 0}, "cycle_samples": []}
    for c in parts:
        for k in _NUMERIC_COUNTS:
            v = _num(c.get(k))
            if v is not None and v >= 0:
                total[k] = total.get(k, 0) + v
        for group in ("decisions_by", "decider"):
            for k, v in (c.get(group) or {}).items():
                if _num(v) is not None and v >= 0:
                    total[group][str(k)[:40]] = total[group].get(str(k)[:40], 0) + int(v)
        total["cycle_samples"].extend(float(x) for x in (c.get("cycle_samples") or []) if _num(x) is not None)
    for k in _NUMERIC_COUNTS:
        total.setdefault(k, 0)
        if k not in ("clean_pr_spend_usd", "spend_usd", "work_spend_usd", "agent_hours"):
            total[k] = int(total[k])
    return total


def aggregate_federated_metrics(collectors: list[PeerMetricsCollector] | None = None, lo: float | None = None,
                                hi: float | None = None, *, days: float = 7.0) -> Row:
    """The fleet's KPIs of [lo, hi) over every reachable board: sums of the counts, then the ratios."""
    hi = float(hi if hi is not None else time.time())
    lo = float(lo if lo is not None else hi - days * 86400)
    collectors = collectors if collectors is not None else peer_collectors()
    boards, unreachable, parts = [], [], []
    for col in collectors:
        bid = _clean_id(getattr(col, "board_id", "peer"))
        try:
            got = col.collect(lo, hi)
            counts = got.get("counts") if isinstance(got, dict) else None
            if not isinstance(counts, dict):
                raise RuntimeError("no counts")
        except Exception as exc:
            unreachable.append({"board_id": bid, "error": textrules.short(fence.clean(f"{type(exc).__name__}: {exc}", fence.new_marker()), 200)})
            continue
        parts.append(counts)
        k = derive(counts)
        boards.append({"board_id": bid, "counts": {x: counts.get(x) for x in _NUMERIC_COUNTS if x in counts},
                       "models": _clean_models(counts.get("models")),
                       "decider": counts.get("decider") or {}, "kpis": k,
                       "medianCycleSeconds": k["medianCycleSeconds"], "cycleCount": int(counts.get("cycle_count") or 0)})
    fleet = _sum_counts(parts, lo, hi)
    kpis = derive(fleet)
    dec = fleet["decider"]
    automated = dec["engine"] + dec["orchestrator"] + dec["supervisor"]
    human = dec["owner"]
    n = sum(b["cycleCount"] for b in boards if b["medianCycleSeconds"] is not None)
    weighted = (sum(b["medianCycleSeconds"] * b["cycleCount"] for b in boards if b["medianCycleSeconds"] is not None) / n) if n else None
    fleet_out = {k: v for k, v in fleet.items() if k != "cycle_samples"}
    return {
        "from": lo, "to": hi, "boards": boards, "unreachable": unreachable, "reachable": len(boards),
        "counts": fleet_out, "kpis": kpis,
        "speed": {"threadsPerDay": kpis["threadsPerDay"], "agentHours": round(float(fleet["agent_hours"]), 3),
                  "medianCycleSeconds": kpis["medianCycleSeconds"],
                  "weightedMedianCycleSeconds": round(weighted, 1) if weighted is not None else None,
                  "perBoardMedianCycleSeconds": {b["board_id"]: b["medianCycleSeconds"] for b in boards}},
        "tokens": {"tokensPerThread": kpis["tokensPerThread"], "workTokens": fleet["work_tokens"]},
        "turns": {"turnsPerThread": kpis["turnsPerThread"], "workTurns": fleet["work_turns"]},
        "automatedVsHuman": {"automated": automated, "human": human, "total": automated + human,
                             "automatedSharePct": kpis["automatedSharePct"], "humanSharePct": kpis["humanSharePct"],
                             "by": dict(dec)},
    }


# ---- C. the release evaluation -------------------------------------------------------------------------------------

def _verdict(kpi: str, cur: Any, prior: Any) -> tuple[float | None, float | None, str]:
    if _num(cur) is None or _num(prior) is None:
        return None, None, "flat" if cur == prior else "new" if prior is None else "gone"
    delta = float(cur) - float(prior)
    pct = round(100 * delta / abs(prior), 1) if prior else (0.0 if not delta else None)
    if delta == 0 or (pct is not None and abs(pct) < FLAT_PCT):
        return round(delta, 4), pct, "flat"
    way = DIRECTION.get(kpi, 0)
    if not way:
        return round(delta, 4), pct, "flat"
    return round(delta, 4), pct, "better" if (delta > 0) == (way > 0) else "worse"


def kpi_deltas(cur: Row, prior: Row) -> Row:
    out: Row = {}
    for k in KPIS:
        delta, pct, verdict = _verdict(k, cur.get(k), prior.get(k))
        out[k] = {"current": cur.get(k), "prior": prior.get(k), "delta": delta, "delta_pct": pct, "verdict": verdict}
    reasons = sorted(set(cur.get("decisionsBy") or {}) | set(prior.get("decisionsBy") or {}))
    out["decisionsBy"] = {r: {"current": (cur.get("decisionsBy") or {}).get(r, 0), "prior": (prior.get("decisionsBy") or {}).get(r, 0),
                              "delta": (cur.get("decisionsBy") or {}).get(r, 0) - (prior.get("decisionsBy") or {}).get(r, 0)}
                          for r in reasons}
    return out


def _per_thread(tr: Traces, lo: float, hi: float) -> dict[str, Row]:
    """Each thread's own trace of [lo, hi): decisions and why, cards and their rules, spend, turns, tokens, rework,
    failed runs, red checks."""
    from . import stats
    th: dict[str, Row] = defaultdict(lambda: {"decisions": 0, "by_reason": Counter(), "reasons": Counter(), "rules": Counter(),
                                             "spend_usd": 0.0, "turns": 0, "tokens": 0, "cache_write_tokens": 0, "runs": 0,
                                             "rework": 0, "must_fix": 0, "failed_runs": Counter(), "red_checks": [],
                                             "models": Counter(), "engines": Counter(), "repos": Counter(), "kinds": Counter(),
                                             "failed_reviews": 0})
    decisions = [d for d in tr.decisions if lo <= d["_at"] < hi]
    perms = [p for p in tr.permissions if lo <= p["_at"] < hi]
    for tid, why, src in _owner_burden(decisions, perms)[0]:
        t = th[tid]
        t["decisions"] += 1
        t["by_reason"][why] += 1
        if "decision" in src:
            if why == "escalation":
                t["reasons"][f"{src['decision']}: {textrules.short(str(src.get('reason') or src.get('park_on') or '-'), 90)}"] += 1
        else:
            t["rules"][_step_head(src)] += 1
    for r in tr.runs:
        if not lo <= r["at"] < hi:
            continue
        tid = str(r.get("thread") or "")
        if not tid:
            continue
        t = th[tid]
        tok, cw = _run_tokens(r)
        t["spend_usd"] += _run_spend(r)
        t["tokens"] += tok
        t["cache_write_tokens"] += cw
        t["runs"] += 1
        t["kinds"][str(r.get("kind") or "work")] += 1
        if type(r.get("agentTurns")) is int:
            t["turns"] += int(r["agentTurns"])
        if r.get("runPurpose") == "rework":
            t["rework"] += 1
        for key, bucket in (("model", "models"), ("engine", "engines"), ("repo", "repos")):
            if r.get(key):
                t[bucket][str(r[key])] += 1
        outcome = str(r.get("outcome") or "")
        if outcome in ("failed", "error", "stopped", "timeout"):
            sig = textrules.short(str(r.get("error") or r.get("reason") or r.get("why") or outcome), 80)
            t["failed_runs"][f"{outcome}: {sig}" if sig != outcome else outcome] += 1
    results, _ = stats.review_results(decisions, lo, hi)
    for d in results:
        tid = str(d.get("thread") or "")
        if not tid:
            continue
        if d.get("failed"):
            th[tid]["failed_reviews"] += 1
        elif type(d.get("must_count")) is int and d["must_count"] > 0:
            th[tid]["must_fix"] += int(d["must_count"])
            th[tid]["rework"] += 1
    for d in decisions:
        if d.get("decision") == "review-findings" and d.get("reopens") and d.get("thread"):
            th[str(d["thread"])]["rework"] += 1
    for r in measurements.window_of(measurements.group_by_metric(tr.quality).get("firstPassGreenRate") or [], lo, hi):
        if r.get("numerator") == 0 and r.get("thread"):
            th[str(r["thread"])]["red_checks"].append(f"{r.get('repo')}#{r.get('pr')}")
    return th


def _thread_ref(tid: str, t: Row, meta: Row) -> Row:
    top = lambda c: c.most_common(1)[0][0] if c else ""
    return {"thread_id": tid, "title": meta.get("title") or "", "repo": meta.get("repo") or top(t["repos"]),
            "engine": meta.get("engine") or top(t["engines"]), "model": top(t["models"]) or meta.get("model") or ""}


def _drivers(cur: dict[str, Row], prior: dict[str, Row], tr: Traces) -> Row:
    work = {tid for tid, t in cur.items() if tid != "ORCH"}
    meta = tr.thread_meta(work)

    def top(key: str, n: int = TOP_N) -> list[str]:
        return [tid for tid in sorted(work, key=lambda x: (-cur[x][key], x)) if cur[tid][key]][:n]

    decision_drivers = []
    for tid in top("decisions"):
        t = cur[tid]
        decision_drivers.append({**_thread_ref(tid, t, meta[tid]), "decisions": t["decisions"],
                                 "prior_decisions": prior[tid]["decisions"] if tid in prior else 0,
                                 "by_reason": dict(t["by_reason"]),
                                 "top_rules": [{"rule": k, "count": v} for k, v in t["rules"].most_common(3)],
                                 "repeated_reasons": [{"reason": k, "count": v} for k, v in t["reasons"].most_common(3)]})
    cost = {}
    for key in ("spend_usd", "turns", "tokens"):
        cost[f"by_{key}"] = [{**_thread_ref(tid, cur[tid], meta[tid]), "spend_usd": round(cur[tid]["spend_usd"], 4),
                              "turns": cur[tid]["turns"], "tokens": cur[tid]["tokens"],
                              "cache_write_tokens": cur[tid]["cache_write_tokens"], "runs": cur[tid]["runs"],
                              "rework": cur[tid]["rework"]} for tid in top(key)]
    quality_threads = [tid for tid in work if cur[tid]["must_fix"] or cur[tid]["failed_runs"] or cur[tid]["red_checks"]]
    patterns: dict[tuple[str, str], Row] = {}
    for tid in quality_threads:
        t = cur[tid]
        repo = _thread_ref(tid, t, meta[tid])["repo"] or "(unknown)"
        sigs = [(f"run {k}", v) for k, v in t["failed_runs"].items()]
        if t["must_fix"]:
            sigs.append(("review must-fix", t["must_fix"]))
        if t["red_checks"]:
            sigs.append(("red checks on first push", len(t["red_checks"])))
        for sig, n in sigs:
            p = patterns.setdefault((sig, repo), {"pattern": sig, "repo": repo, "count": 0, "threads": []})
            p["count"] += n
            if tid not in p["threads"]:
                p["threads"].append(tid)
    quality_drivers = {
        "threads": [{**_thread_ref(tid, cur[tid], meta[tid]), "must_fix": cur[tid]["must_fix"], "rework": cur[tid]["rework"],
                     "failed_runs": dict(cur[tid]["failed_runs"]), "red_checks": cur[tid]["red_checks"][:5]}
                    for tid in sorted(quality_threads, key=lambda x: (-(cur[x]["must_fix"] + sum(cur[x]["failed_runs"].values())
                                                                        + len(cur[x]["red_checks"])), x))[:TOP_N * 2]],
        "patterns": sorted(({**p, "threads": sorted(p["threads"])} for p in patterns.values()),
                           key=lambda p: (-p["count"], p["pattern"], p["repo"]))[:TOP_N * 2],
    }
    return {"decision_drivers": decision_drivers, "cost_and_turn_drivers": cost, "quality_and_rework_drivers": quality_drivers}


def _automation_shift(tr: Traces, cur_span: tuple[float, float], prior_span: tuple[float, float], cur_c: Row, prior_c: Row) -> Row:
    from . import scorecard
    def kinds(lo: float, hi: float) -> Counter:
        c: Counter = Counter()
        for d in tr.decisions:
            if lo <= d["_at"] < hi:
                engine, supervisor, orchestrator, _ = scorecard._split_kind(d)
                who = "engine" if engine else "supervisor" if supervisor else "orchestrator" if orchestrator else (
                    "owner" if str(d.get("source") or "") in HUMAN_SOURCES else "")
                if who:
                    c[(who, str(d.get("decision") or "?"))] += 1
        for p in tr.permissions:
            if lo <= p["_at"] < hi and not p.get("auto") and store.ts(p.get("decidedAt")):
                c[("owner", f"card {_step_head(p)}")] += 1
        return c
    now, before = kinds(*cur_span), kinds(*prior_span)
    moved = sorted(((k, now.get(k, 0) - before.get(k, 0)) for k in set(now) | set(before)), key=lambda x: (-abs(x[1]), x[0]))
    src = {s: {"current": cur_c["decider"].get(s, 0), "prior": prior_c["decider"].get(s, 0),
               "delta": cur_c["decider"].get(s, 0) - prior_c["decider"].get(s, 0)} for s in ("engine", "orchestrator", "supervisor", "owner")}
    return {"by_source": src, "moved_kinds": [{"source": k[0], "kind": k[1], "delta": d, "current": now.get(k, 0), "prior": before.get(k, 0)}
                                             for k, d in moved if d][:12]}


def _release_commits(repo_dir: Any, lo: float, hi: float, lo_commit: str = "", hi_commit: str = "") -> list[Row]:
    if repo_dir is None:
        return []
    hist = git_main_history(repo_dir)
    if lo_commit and hi_commit:
        shas = [h["sha"] for h in hist]
        if lo_commit in shas and hi_commit in shas:
            a, b = shas.index(lo_commit), shas.index(hi_commit)
            return [{"sha": h["sha"][:12], "ts": h["ts"], "pr": h["pr"], "subject": textrules.short(h["subject"], 120)}
                    for h in hist[a + 1:b + 1]]
    return [{"sha": h["sha"][:12], "ts": h["ts"], "pr": h["pr"], "subject": textrules.short(h["subject"], 120)}
            for h in hist if lo <= h["ts"] < hi]


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def _root_causes(deltas: Row, drivers: Row, shift: Row, cur: dict[str, Row], prior: dict[str, Row], commits: list[Row]) -> list[Row]:
    """A concrete finding for each KPI that moved, citing the threads, rules and signatures behind it."""
    out: list[Row] = []

    def moved(k: str) -> Row | None:
        d = deltas.get(k) or {}
        return d if d.get("verdict") in ("better", "worse") else None

    def head(k: str, d: Row) -> str:
        return f"{k} {d['verdict']}: {_fmt(d['prior'])} -> {_fmt(d['current'])} ({d['delta_pct']:+}%)" if d.get("delta_pct") is not None \
            else f"{k} {d['verdict']}: {_fmt(d['prior'])} -> {_fmt(d['current'])}"

    if d := moved("decisionsPerThread"):
        ev = []
        for t in drivers["decision_drivers"][:3]:
            rules = ", ".join(f"{r['rule']} x{r['count']}" for r in t["top_rules"]) or "no cards"
            reasons = "; ".join(f"{r['reason']} x{r['count']}" for r in t["repeated_reasons"][:2])
            ev.append(f"{t['thread_id']} '{t['title']}' ({t['repo'] or '-'}, {t['engine']} {t['model']}): {t['decisions']} owner decisions "
                      f"(prior period {t['prior_decisions']}), by {t['by_reason']}; cards: {rules}" + (f"; repeated: {reasons}" if reasons else ""))
        by = deltas.get("decisionsBy") or {}
        moved_reasons = ", ".join(f"{r} {v['delta']:+d}" for r, v in sorted(by.items(), key=lambda x: -abs(x[1]["delta"])) if v["delta"])
        out.append({"kpi": "decisionsPerThread", "verdict": d["verdict"], "summary": head("decisionsPerThread", d),
                    "evidence": ([f"decision reasons moved: {moved_reasons}"] if moved_reasons else []) + ev,
                    "threads": [t["thread_id"] for t in drivers["decision_drivers"][:3]]})
    for k, key in (("spendPerThread", "by_spend_usd"), ("costPerCleanMergedPR", "by_spend_usd"), ("turnsPerThread", "by_turns"),
                   ("tokensPerThread", "by_tokens")):
        if d := moved(k):
            rows = drivers["cost_and_turn_drivers"][key][:3]
            ev = [f"{t['thread_id']} '{t['title']}' ({t['model'] or '-'}): ${t['spend_usd']:.2f}, {t['turns']} turns, {t['tokens']} tokens "
                  f"({t['cache_write_tokens']} cache writes), {t['runs']} runs, {t['rework']} rework" for t in rows]
            total = sum(cur[t]["spend_usd"] for t in cur) or 0.0
            if rows and total and key == "by_spend_usd":
                share = 100 * sum(t["spend_usd"] for t in rows) / total
                ev.insert(0, f"top {len(rows)} threads carry {share:.0f}% of the period's ${total:.2f}")
            out.append({"kpi": k, "verdict": d["verdict"], "summary": head(k, d), "evidence": ev, "threads": [t["thread_id"] for t in rows]})
    for k in ("firstPassGreenRate", "reviewMustFixCatchRate", "reworkShare"):
        if d := moved(k):
            q = drivers["quality_and_rework_drivers"]
            ev = [f"{p['pattern']} in {p['repo']}: {p['count']}x across {', '.join(p['threads'][:4])}" for p in q["patterns"][:3]]
            ev += [f"{t['thread_id']} '{t['title']}': must-fix {t['must_fix']}, rework {t['rework']}, red checks {t['red_checks'] or '-'}"
                   for t in q["threads"][:2]]
            out.append({"kpi": k, "verdict": d["verdict"], "summary": head(k, d), "evidence": ev or ["no failing thread in the period"],
                        "threads": [t["thread_id"] for t in q["threads"][:3]]})
    for k in ("automatedSharePct", "humanSharePct"):
        if d := moved(k):
            ev = [f"{s}: {v['prior']} -> {v['current']} ({v['delta']:+d})" for s, v in shift["by_source"].items() if v["delta"]]
            ev += [f"{m['source']} '{m['kind']}': {m['prior']} -> {m['current']}" for m in shift["moved_kinds"][:4]]
            out.append({"kpi": k, "verdict": d["verdict"], "summary": head(k, d), "evidence": ev, "threads": []})
    if d := moved("threadsPerDay"):
        ev = [f"{len(cur)} threads with activity vs {len(prior)} in the prior period"]
        ev += [f"landed: {c['sha']} {c['subject']}" for c in commits[:4]]
        out.append({"kpi": "threadsPerDay", "verdict": d["verdict"], "summary": head("threadsPerDay", d), "evidence": ev, "threads": []})
    if d := moved("failovers"):
        out.append({"kpi": "failovers", "verdict": d["verdict"], "summary": head("failovers", d),
                    "evidence": [f"{d['prior']} -> {d['current']} engine failovers"], "threads": []})
    if d := moved("medianCycleSeconds"):
        out.append({"kpi": "medianCycleSeconds", "verdict": d["verdict"], "summary": head("medianCycleSeconds", d),
                    "evidence": [f"median time from first run to completion {_fmt(d['prior'])}s -> {_fmt(d['current'])}s"], "threads": []})
    order = {"worse": 0, "better": 1}
    return sorted(out, key=lambda r: (order.get(r["verdict"], 2), -abs((deltas.get(r["kpi"]) or {}).get("delta_pct") or 0)))


def _recommendations(deltas: Row, drivers: Row, shift: Row, causes: list[Row]) -> list[Row]:
    recs: list[Row] = []

    def prio(k: str) -> str:
        d = deltas.get(k) or {}
        if d.get("verdict") != "worse":
            return "P3"
        return "P1" if abs(d.get("delta_pct") or 0) >= 25 else "P2"

    moved = {c["kpi"] for c in causes}
    if "decisionsPerThread" in moved or "humanSharePct" in moved:
        rules: Counter = Counter()
        where: dict[str, set[str]] = defaultdict(set)
        for t in drivers["decision_drivers"]:
            for r in t["top_rules"]:
                rules[r["rule"]] += r["count"]
                where[r["rule"]].add(t["thread_id"])
        for rule, n in rules.most_common(2):
            if n >= 2:
                recs.append({"priority": prio("decisionsPerThread"), "kpi": "decisionsPerThread",
                             "evidence": [f"'{rule}' reached the owner {n}x in {', '.join(sorted(where[rule]))}"],
                             "threads": sorted(where[rule]),
                             "action": f"Add a standing rule or grant for '{rule}' (or teach the decider to answer it) so it stops reaching the owner."})
        reasons: Counter = Counter()
        rwhere: dict[str, set[str]] = defaultdict(set)
        for t in drivers["decision_drivers"]:
            for r in t["repeated_reasons"]:
                reasons[r["reason"]] += r["count"]
                rwhere[r["reason"]].add(t["thread_id"])
        for reason, n in reasons.most_common(1):
            if n >= 2:
                recs.append({"priority": prio("decisionsPerThread"), "kpi": "decisionsPerThread",
                             "evidence": [f"engine decision '{reason}' repeated {n}x in {', '.join(sorted(rwhere[reason]))}"],
                             "threads": sorted(rwhere[reason]),
                             "action": "Give the brief or the decision prompt what this question asks for, so the engine decides it instead of asking."})
    for k in ("spendPerThread", "costPerCleanMergedPR", "tokensPerThread", "turnsPerThread"):
        if k in moved and (deltas.get(k) or {}).get("verdict") == "worse":
            key = {"turnsPerThread": "by_turns", "tokensPerThread": "by_tokens"}.get(k, "by_spend_usd")
            rows = drivers["cost_and_turn_drivers"][key][:2]
            if rows:
                t = rows[0]
                heavy_cache = t["tokens"] and t["cache_write_tokens"] > 0.4 * t["tokens"]
                action = (f"Compact or split {t['thread_id']}: cache writes are {t['cache_write_tokens']} of {t['tokens']} tokens."
                          if heavy_cache else
                          f"Review {t['thread_id']}'s {t['turns']} turns and {t['rework']} rework runs: tighten its brief, size it smaller, "
                          f"or route it to a cheaper model than {t['model'] or 'its current one'}.")
                recs.append({"priority": prio(k), "kpi": k, "threads": [r["thread_id"] for r in rows],
                             "evidence": [f"{r['thread_id']}: ${r['spend_usd']:.2f}, {r['turns']} turns, {r['tokens']} tokens" for r in rows],
                             "action": action})
                break
    q = drivers["quality_and_rework_drivers"]
    for k in ("firstPassGreenRate", "reviewMustFixCatchRate", "reworkShare"):
        if k in moved and (deltas.get(k) or {}).get("verdict") == "worse" and q["patterns"]:
            p = q["patterns"][0]
            recs.append({"priority": prio(k), "kpi": k, "threads": p["threads"][:5],
                         "evidence": [f"{p['pattern']} in {p['repo']}: {p['count']}x across {', '.join(p['threads'][:5])}"],
                         "action": (f"Make threads in {p['repo']} run the failing check locally before pushing "
                                    "(pre_pr_check) and add a test for the recurring finding.")})
            break
    if "automatedSharePct" in moved and (deltas.get("automatedSharePct") or {}).get("verdict") == "worse":
        owner = [m for m in shift["moved_kinds"] if m["source"] == "owner" and m["delta"] > 0][:2]
        if owner:
            recs.append({"priority": prio("automatedSharePct"), "kpi": "automatedSharePct", "threads": [],
                         "evidence": [f"owner '{m['kind']}' {m['prior']} -> {m['current']}" for m in owner],
                         "action": "Hand these decision kinds to the orchestrator or a standing rule; they moved decisions back to the owner."})
    if "failovers" in moved and (deltas.get("failovers") or {}).get("verdict") == "worse":
        recs.append({"priority": prio("failovers"), "kpi": "failovers", "threads": [],
                     "evidence": [f"failovers {deltas['failovers']['prior']} -> {deltas['failovers']['current']}"],
                     "action": "Check the engine quota windows and the fallback order: accounts ran out more often."})
    for c in causes:
        if c["verdict"] == "better" and not any(r["kpi"] == c["kpi"] for r in recs):
            recs.append({"priority": "P3", "kpi": c["kpi"], "threads": c["threads"], "evidence": c["evidence"][:2],
                         "action": f"Keep what improved {c['kpi']}: the commits of this release made it move; pin them as the new baseline."})
    order = {"P1": 0, "P2": 1, "P3": 2}
    return sorted(recs, key=lambda r: order.get(r["priority"], 3))


def select_periods(data_dir: Any = None, *, repo_dir: Any = None, boundary_index: int | None = None,
                   now: float | None = None) -> tuple[float, float, float, float, list[Row]]:
    """(prior_lo, prior_hi, cur_lo, cur_hi, the three points) from consecutive release points b[k-2], b[k-1], b[k]: the
    recorded boundaries (the releases the board ran), else those merged with main's history. With two points the
    current period runs to now. Reads only (the history is merged without writing)."""
    points = release_points(load_release_boundaries(data_dir))
    if len(points) < 3:              # too few releases recorded yet: main's history fills in (read-only)
        points = release_points(sync_release_boundaries_from_history(data_dir, repo_dir=repo_dir, write=False))
    if len(points) == 2:
        points = [*points, {"commit": "", "ts": float(now if now is not None else time.time()), "event": "now"}]
    if len(points) < 3:
        raise ValueError("need at least two release boundaries on main (or an explicit window)")
    k = len(points) - 1 if boundary_index is None else int(boundary_index)
    if k < 0:
        k += len(points)
    if not 2 <= k < len(points):
        raise ValueError(f"boundary index must be between 2 and {len(points) - 1}")
    a, b, c = points[k - 2], points[k - 1], points[k]
    return a["ts"], b["ts"], b["ts"], c["ts"], [a, b, c]


def analyze_release_period(data_dir: Any = None, *, repo_dir: Any = None, prior_lo: float | None = None,
                           prior_hi: float | None = None, cur_lo: float | None = None, cur_hi: float | None = None,
                           boundary_index: int | None = None) -> Row:
    """The current inter-merge period against the prior one, with the thread traces that explain each KPI's move.
    Read-only: nothing in data_dir is written."""
    started = time.monotonic()
    points: list[Row] = []
    if None in (prior_lo, prior_hi, cur_lo, cur_hi):
        prior_lo, prior_hi, cur_lo, cur_hi, points = select_periods(data_dir, repo_dir=repo_dir, boundary_index=boundary_index)
    if prior_lo is None or prior_hi is None or cur_lo is None or cur_hi is None:
        raise ValueError("a window needs prior_lo, prior_hi, cur_lo and cur_hi")
    if not (prior_lo < prior_hi <= cur_lo < cur_hi):
        raise ValueError("the periods must be ordered: prior_lo < prior_hi <= cur_lo < cur_hi")
    tr = Traces(data_dir, prior_lo, cur_hi)
    cur_c, prior_c = span_counts(tr, cur_lo, cur_hi), span_counts(tr, prior_lo, prior_hi)
    cur_k, prior_k = derive(cur_c), derive(prior_c)
    deltas = kpi_deltas(cur_k, prior_k)
    cur_t, prior_t = _per_thread(tr, cur_lo, cur_hi), _per_thread(tr, prior_lo, prior_hi)
    drivers = _drivers(cur_t, prior_t, tr)
    shift = _automation_shift(tr, (cur_lo, cur_hi), (prior_lo, prior_hi), cur_c, prior_c)
    commits = _release_commits(repo_dir, cur_lo, cur_hi, points[1]["commit"] if points else "", points[2]["commit"] if points else "")
    causes = _root_causes(deltas, drivers, shift, cur_t, prior_t, commits)
    recs = _recommendations(deltas, drivers, shift, causes)
    fp_src = json.dumps({"p": [round(prior_lo), round(prior_hi), round(cur_lo), round(cur_hi)],
                         "c": [(c["kpi"], c["verdict"], c["threads"]) for c in causes]}, sort_keys=True)
    report: Row = {
        "schema": 1,
        "generated_at": time.time(),
        "periods": {"prior": {"from": prior_lo, "to": prior_hi}, "current": {"from": cur_lo, "to": cur_hi}},
        "boundaries": points,
        "source": tr.source,
        "counts": {"current": {k: v for k, v in cur_c.items() if k != "cycle_samples"},
                   "prior": {k: v for k, v in prior_c.items() if k != "cycle_samples"}},
        "kpis": deltas,
        "trace": {**drivers, "automation_shift": shift, "release_commits": commits},
        "root_causes": causes,
        "recommendations": recs,
        "fingerprint": hashlib.sha256(fp_src.encode()).hexdigest()[:16],
        "scan": {"decision_lines": len(tr.decisions), "runs": len(tr.runs), "permission_cards": len(tr.permissions),
                 "threads": len(set(cur_t) | set(prior_t)), "seconds": round(time.monotonic() - started, 3)},
    }
    report["eval_prompt"] = eval_prompt(report)
    return report


def eval_prompt(report: Row) -> str:
    """The brief of a read-only Metrics Evaluation Agent thread, with the trace facts fenced as data."""
    marker = fence.new_marker()
    p = report["periods"]
    facts = {"kpis": {k: v for k, v in report["kpis"].items() if k in KPIS and v.get("verdict") in ("better", "worse")},
             "root_causes": report["root_causes"], "recommendations": report["recommendations"],
             "decision_drivers": report["trace"]["decision_drivers"],
             "quality_patterns": report["trace"]["quality_and_rework_drivers"]["patterns"],
             "release_commits": report["trace"]["release_commits"]}
    lines = [
        "Metrics Evaluation Agent (read-only research). Do not change code, settings or threads; do not push.",
        f"Compare Board's release period {_iso(p['current']['from'])} .. {_iso(p['current']['to'])} with the prior one "
        f"{_iso(p['prior']['from'])} .. {_iso(p['prior']['to'])}.",
        "The deterministic analysis below already names the threads, permission rules and failure signatures behind each "
        "moved KPI. Verify each root cause against the named threads' own history (GET /api/stats/period, the decision "
        "log) and answer with: 1) confirmed or corrected root causes, each citing thread IDs; 2) the ranked recommendations "
        "you stand behind, each with the concrete change (rule, prompt, brief, model routing, test); 3) what to watch next release.",
        fence.RULE,
        *fence.json_lines("Trace facts", facts, marker),
    ]
    return "\n".join(lines)


def render_markdown(report: Row) -> str:
    p = report["periods"]
    out = [f"# Release metrics evaluation {_iso(p['current']['from'])} .. {_iso(p['current']['to'])}", "",
           f"Prior period: {_iso(p['prior']['from'])} .. {_iso(p['prior']['to'])}", "", "## KPIs", "",
           "| KPI | prior | current | delta % | verdict |", "|---|---|---|---|---|"]
    for k in KPIS:
        d = report["kpis"][k]
        out.append(f"| {k} | {_fmt(d['prior'])} | {_fmt(d['current'])} | {_fmt(d['delta_pct'])} | {d['verdict']} |")
    out += ["", "## Root causes", ""]
    for c in report["root_causes"] or [{"summary": "no KPI moved", "evidence": []}]:
        out.append(f"- **{c['summary']}**")
        out += [f"  - {e}" for e in c["evidence"]]
    out += ["", "## Recommendations", ""]
    for r in report["recommendations"]:
        out.append(f"- [{r['priority']}] {r['kpi']}: {r['action']} ({'; '.join(r['evidence'][:2])})")
    return "\n".join(out) + "\n"


# ---- D. the trigger -------------------------------------------------------------------------------------------------

class EvalDispatcher(Protocol):
    def __call__(self, report: Row, *, repo_dir: Any = None) -> str: ...


def threads_dispatcher(report: Row, *, repo_dir: Any = None) -> str:
    """Start the read-only evaluation thread on this board (research, medium)."""
    from . import threads
    cwd = str(repo_dir or config.HERE)
    p = report["periods"]["current"]
    title = f"Metrics evaluation: release {_iso(p['from'])[:10]}..{_iso(p['to'])[:10]}"
    return threads.new_thread(title, "Evaluate what moved Board's KPIs in the last release period (read-only).", cwd,
                              report["eval_prompt"], research=True, size="medium", metricsFeedback=report.get("id") or "")


def _summary(report: Row) -> str:
    worse = [c["kpi"] for c in report["root_causes"] if c["verdict"] == "worse"]
    better = [c["kpi"] for c in report["root_causes"] if c["verdict"] == "better"]
    top = report["recommendations"][0]["action"] if report["recommendations"] else "no action needed"
    return (f"worse: {', '.join(worse) or 'none'}; better: {', '.join(better) or 'none'}. Top: {top}")


def trigger_post_release_eval(data_dir: Any = None, *, repo_dir: Any = None, mode: str = "deterministic", persist: bool = True,
                              out_dir: Any = None, notify_super: bool = True, dispatcher: EvalDispatcher | None = None,
                              boundary_index: int | None = None, window: tuple[float, float, float, float] | None = None) -> Row:
    """Run the evaluation, keep its report, tell Super; in mode "agent" also start the evaluation thread."""
    if mode not in ("deterministic", "agent"):
        raise ValueError("mode must be deterministic or agent")
    if window is not None:
        a, b, c, d = window
        report = analyze_release_period(data_dir, repo_dir=repo_dir, prior_lo=a, prior_hi=b, cur_lo=c, cur_hi=d)
    else:
        report = analyze_release_period(data_dir, repo_dir=repo_dir, boundary_index=boundary_index)
    report["id"] = f"mfe_{int(report['periods']['current']['to'])}_{report['fingerprint'][:8]}"
    report["mode"] = mode
    if persist:
        folder = pathlib.Path(out_dir) if out_dir is not None else _dir(data_dir) / REPORT_DIR
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{report['id']}.json"
        tmp = path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
        report["path"] = str(path)
    if notify_super:
        from . import super_agent
        p = report["periods"]["current"]
        report["super_new"] = super_agent.record_metrics_feedback(
            report["id"], f"Release metrics {_iso(p['from'])[:10]}..{_iso(p['to'])[:10]}", _summary(report),
            report["recommendations"], report["fingerprint"])
    if mode == "agent":
        report["eval_thread"] = (dispatcher or threads_dispatcher)(report, repo_dir=repo_dir)
    return report


def latest_report(data_dir: Any = None) -> Row | None:
    folder = _dir(data_dir) / REPORT_DIR
    try:
        files = sorted(folder.glob("mfe_*.json"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    for p in reversed(files):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def auto_eval_enabled() -> bool:
    box = config.setting("metrics_feedback", {})
    return isinstance(box, dict) and box.get("auto_eval_on_release") is True


def maybe_trigger_on_release(data_dir: Any = None, *, boundary: Row | None = None, repo_dir: Any = None,
                             background: bool = True, enabled: bool | None = None,
                             runner: Callable[..., Row] | None = None) -> Row | None:
    """On a new release: the evaluation, when metrics_feedback.auto_eval_on_release is true. In the background by
    default (the analysis reads the ledgers). Returns what was started, None when off."""
    on = auto_eval_enabled() if enabled is None else enabled
    if not on or (boundary is not None and not boundary.get("new_commit")):
        return None
    box = config.setting("metrics_feedback", {})
    mode = str(box.get("auto_eval_mode")) if isinstance(box, dict) and box.get("auto_eval_mode") in ("deterministic", "agent") \
        else "deterministic"
    go = runner or trigger_post_release_eval

    def run() -> Row | None:
        try:
            return go(data_dir, repo_dir=repo_dir, mode=mode)
        except Exception as exc:
            print("metrics feedback:", type(exc).__name__, exc, flush=True)
            return None
    if background:
        threading.Thread(target=run, daemon=True, name="metrics-feedback").start()
        return {"started": True, "mode": mode, "background": True}
    got = run()
    return {"started": got is not None, "mode": mode, "background": False, "report": got}

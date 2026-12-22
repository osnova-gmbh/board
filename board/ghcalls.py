"""Every call the board itself makes to GitHub (through the gh command line) goes through here. 13 Dec: the REST core
limit of the one GitHub account every thread and the board share was at 0 of 5000, and a thread's check of main's CI
was refused by it. So the board
  - counts its own calls per caller and kind (GET /api/github: the last hour, and the limits as GitHub last said them);
  - asks REST with the ETag of the last answer (If-None-Match): an unchanged answer is a 304, which GitHub does not
    count against the limit, and the response headers (X-RateLimit-Remaining, X-RateLimit-Reset) say what is left;
  - keeps JSON answers for a short time (ttl), and final ones (a merged pull request) for good;
  - lets its pollers (CI watch, start conditions and waits, the review round's pull request checks, batch reports,
    the self-update's look at main) wait while fewer than LOW calls are left, until the limit resets. A merge check or
    a review's diff, asked once for a step someone waits on, still goes.
Tests replace RUNNER (and set the clock with CLOCK)."""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

LOW = 500                       # fewer calls left than this: the pollers wait until the limit resets
RATE_EVERY = 60                 # s between two reads of the limits (gh api rate_limit: GitHub does not count it)
HOUR = 3600
POLLERS = frozenset({"ciwatch", "startwhen", "rounds", "batches", "selfupdate", "trunk_webhooks", "pr_recovery", "watchdog", "hotfixsweep"})
KEEP_MAX = 500                  # cached answers kept, at most
RATE_LIMITED = re.compile(r"(?i)rate limit|HTTP 403: API rate|secondary rate")


def _run(args: list[str], cwd: str | None, timeout: float) -> tuple[int, str, str]:
    found = shutil.which("gh") if os.name == "nt" else None
    gh_bin = os.path.abspath(found) if found else "gh"
    try:
        p = subprocess.run([gh_bin, *args], cwd=cwd or None, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return -1, "", "timed out"
    except (OSError, subprocess.SubprocessError):
        return -1, "", ""
    return p.returncode, p.stdout or "", p.stderr or ""


RUNNER: Callable[[list[str], str | None, float], tuple[int, str, str]] = _run
CLOCK: Callable[[], float] = time.time

_lock = threading.Lock()
_calls: deque[tuple[float, str, str]] = deque()        # (when, caller, kind) of the last hour
_since = time.time()
_totals: dict[str, int] = {}
_etags: dict[str, tuple[str, Any]] = {}                 # REST path: (ETag, the answer it stands for)
_kept: dict[tuple[Any, ...], tuple[float, Any]] = {}     # (args, cwd): (good until, the answer)
_rate: dict[str, dict[str, float]] = {}                  # "core" / "graphql": {"remaining", "limit", "reset", "at"}
_rate_asked = 0.0


def reset() -> None:
    """Forget everything (tests)."""
    global _rate_asked, _since
    with _lock:
        _calls.clear()
        _totals.clear()
        _etags.clear()
        _kept.clear()
        _rate.clear()
        _rate_asked, _since = 0.0, CLOCK()


def kind_of(args: list[str]) -> str:
    """Which of GitHub's limits a gh command spends: pr view/list/checks ask GraphQL, run and api ask REST."""
    if args[:2] == ["api", "graphql"] or (args[:1] == ["pr"] and args[1:2] != ["diff"]):
        return "graphql"
    return "rest"


def _count(caller: str, kind: str) -> None:
    now = CLOCK()
    with _lock:
        _calls.append((now, caller, kind))
        _totals[f"{caller} {kind}"] = _totals.get(f"{caller} {kind}", 0) + 1
        while _calls and _calls[0][0] < now - HOUR:
            _calls.popleft()


def _note_rate(resource: str, remaining: Any, limit: Any, reset_at: Any) -> None:
    try:
        r = {"remaining": float(remaining), "limit": float(limit or 0), "reset": float(reset_at), "at": CLOCK()}
    except (TypeError, ValueError):
        return
    with _lock:
        _rate[resource] = r


def read_rate(force: bool = False) -> dict[str, dict[str, float]]:
    """The core and GraphQL limits, read at most every RATE_EVERY seconds (the rate_limit endpoint costs nothing)."""
    global _rate_asked
    now = CLOCK()
    with _lock:
        if not force and now - _rate_asked < RATE_EVERY:
            return {k: dict(v) for k, v in _rate.items()}
        _rate_asked = now
    rc, out, _err = RUNNER(["api", "rate_limit"], None, 20)
    _count("rate", "free")
    if rc == 0:
        try:
            res = (json.loads(out) or {}).get("resources") or {}
        except ValueError:
            res = {}
        for name in ("core", "graphql"):
            x = res.get(name) or {}
            if "remaining" in x:
                _note_rate(name, x.get("remaining"), x.get("limit"), x.get("reset"))
    with _lock:
        return {k: dict(v) for k, v in _rate.items()}


def low(resource: str = "core") -> dict[str, float] | None:
    """The limit when fewer than LOW calls of it are left and it has not reset yet, else None."""
    r = read_rate().get(resource)
    if r and r["remaining"] < LOW and CLOCK() < r["reset"]:
        return r
    return None


def waits(caller: str, kind: str) -> bool:
    """A poller waits while the limit it would spend is low; a one-off step someone waits on never does."""
    return caller in POLLERS and low("graphql" if kind == "graphql" else "core") is not None


def _limited(err: str, kind: str) -> None:
    """GitHub refused for its limit: the limit counts as spent until it resets (read now)."""
    if RATE_LIMITED.search(err or ""):
        r = read_rate(force=True).get("graphql" if kind == "graphql" else "core")
        if r and r["remaining"] > 0:
            _note_rate("graphql" if kind == "graphql" else "core", 0, r["limit"], r["reset"])


def call_with_error(caller: str, args: list[str], *, cwd: str | None = None, timeout: float = 30) -> tuple[str | None, str]:
    """(gh's output, "") or (None, what gh said went wrong); a caller that waits for the limit gets "rate limit wait"."""
    kind = kind_of(args)
    if waits(caller, kind):
        _count(caller, "skipped")
        return None, "rate limit wait"
    rc, out, err = RUNNER(list(args), cwd, timeout)
    _count(caller, kind)
    if rc != 0:
        _limited(err, kind)
        return None, (err or out or "").strip()
    return out, ""


def call(caller: str, args: list[str], *, cwd: str | None = None, timeout: float = 30) -> str | None:
    """gh's output, or None when gh could not tell, or the caller waits for the limit (then nothing is asked)."""
    return call_with_error(caller, args, cwd=cwd, timeout=timeout)[0]


def json_call(caller: str, args: list[str], *, cwd: str | None = None, timeout: float = 30, ttl: float = 0,
              final: Callable[[Any], bool] | None = None) -> Any:
    """gh's JSON answer, or None. Kept for ttl seconds (one answer for every caller that asks the same), and for good
    when final(answer) says it can't change any more (a merged pull request)."""
    key = (tuple(args), cwd or "")
    now = CLOCK()
    with _lock:
        hit = _kept.get(key)
    if hit and hit[0] > now:
        return hit[1]
    out = call(caller, args, cwd=cwd, timeout=timeout)
    try:
        data = json.loads(out) if out else None
    except ValueError:
        data = None
    if data is not None and (ttl > 0 or (final and final(data))):
        with _lock:
            if len(_kept) >= KEEP_MAX:
                # expired answers go first, then the oldest ones that can still change; a final one (a merged pull
                # request) goes last, only when nothing else is left to drop
                drop = [k for k, v in _kept.items() if v[0] <= now]
                if not drop:
                    live = [k for k, v in _kept.items() if v[0] != float("inf")] or list(_kept)
                    drop = live[:KEEP_MAX // 2]
                for k in drop:
                    _kept.pop(k, None)
            _kept[key] = (float("inf") if final and final(data) else now + ttl, data)
    return data


def _split(raw: str) -> tuple[int, dict[str, str], str]:
    """(status, headers in lower case, body) of `gh api -i` output."""
    head, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    lines = head.split("\n")
    m = re.match(r"HTTP/\S+\s+(\d{3})", lines[0] if lines else "")
    headers = {}
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    return (int(m.group(1)) if m else 0), headers, body


def rest(caller: str, path: str, *, timeout: float = 30) -> Any:
    """A REST GET through `gh api -i`, sent with the ETag of the last answer: when nothing changed GitHub says 304,
    which costs nothing, and the last answer is returned. None when gh could not tell or the caller waits."""
    if waits(caller, "rest"):
        _count(caller, "skipped")
        return None
    with _lock:
        etag, kept = _etags.get(path, ("", None))
    args = ["api", "-i", path, *(["-H", f"If-None-Match: {etag}"] if etag else [])]
    rc, out, err = RUNNER(args, None, timeout)
    status, headers, body = _split(out)
    if "x-ratelimit-remaining" in headers:
        _note_rate(headers.get("x-ratelimit-resource") or "core", headers["x-ratelimit-remaining"],
                   headers.get("x-ratelimit-limit"), headers.get("x-ratelimit-reset"))
    if status == 304 and etag:
        _count(caller, "rest-304")                   # GitHub does not count it
        return kept
    _count(caller, "rest")
    if status != 200 or rc != 0:
        _limited(err + " " + body[:300], "rest")
        return None
    try:
        data = json.loads(body) if body.strip() else None
    except ValueError:
        return None
    if headers.get("etag"):
        with _lock:
            if len(_etags) >= KEEP_MAX:
                _etags.clear()
            _etags[path] = (headers["etag"], data)
    return data


def stats() -> dict[str, Any]:
    """The board's own GitHub calls: per caller and kind in the last hour and since the start, the calls skipped for
    a low limit, and the limits as GitHub last said them (remaining, reset as local time)."""
    now = CLOCK()
    with _lock:
        while _calls and _calls[0][0] < now - HOUR:
            _calls.popleft()
        hour: dict[str, dict[str, int]] = {}
        for _t, caller, kind in _calls:
            hour.setdefault(caller, {}).setdefault(kind, 0)
            hour[caller][kind] += 1
        totals = dict(_totals)
        rate = {k: {"remaining": int(v["remaining"]), "limit": int(v["limit"]),
                    "reset": time.strftime("%H:%M:%S", time.localtime(v["reset"])),
                    "seenAgoS": int(now - v["at"])} for k, v in _rate.items()}
    spent = {k: n for k, v in hour.items() if (n := sum(c for kind, c in v.items() if kind in ("rest", "graphql")))}
    return {"since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_since)), "lastHour": hour,
            "spentLastHour": spent, "totals": totals, "limits": rate, "low": LOW}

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
import contextlib
import contextvars
import copy
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from typing import Any

LOW = 500                       # fewer calls left than this: the pollers wait until the limit resets
RATE_EVERY = 60                 # s between two reads of the limits (gh api rate_limit: GitHub does not count it)
HOUR = 3600
POLLERS = frozenset({"ciwatch", "startwhen", "rounds", "batches", "selfupdate", "trunk_webhooks", "pr_recovery", "watchdog", "hotfixsweep"})
KEEP_MAX = 500                  # cached answers kept, at most
RATE_LIMITED = re.compile(r"(?i)rate limit|HTTP 403: API rate|secondary rate")
_WRITE_FLAGS = frozenset({"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"})
_DIFF_VIEW_FIELDS = frozenset({"files", "additions", "deletions", "headRefName", "headRefOid", "state", "url", "statusCheckRollup"})
_HEX40 = re.compile(r"^[0-9a-f]{40,64}$", re.IGNORECASE)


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
_rest_fresh: dict[tuple[int, str], tuple[float, Any]] = {}  # (runner id, REST path): (good until, the answer)
_kept: dict[tuple[Any, ...], tuple[float, Any]] = {}     # (args, cwd): (good until, the answer)
_head_kept: dict[tuple[Any, ...], tuple[float, str]] = {}  # head-pinned PR diff/view: (good until, raw stdout)
_rate: dict[str, dict[str, float]] = {}                  # "core" / "graphql": {"remaining", "limit", "reset", "at"}
_rate_asked = 0.0
_MEMO: contextvars.ContextVar[dict[Any, Any] | None] = contextvars.ContextVar("ghcalls_memo", default=None)
_HEAD_PIN: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("ghcalls_head_pin", default=None)


def reset() -> None:
    """Forget everything (tests)."""
    global _rate_asked, _since
    with _lock:
        _calls.clear()
        _totals.clear()
        _etags.clear()
        _rest_fresh.clear()
        _kept.clear()
        _head_kept.clear()
        _rate.clear()
        _rate_asked, _since = 0.0, CLOCK()


@contextlib.contextmanager
def memo() -> Iterator[dict[Any, Any]]:
    """Share read-only GitHub answers within one sweep round (never across rounds, never writes or repair-claims).
    Nested memo() calls reuse the outer round's map so helper calls inside sweep() share its cache."""
    outer = _MEMO.get()
    if outer is not None:
        yield outer
        return
    cache: dict[Any, Any] = {}
    token = _MEMO.set(cache)
    try:
        yield cache
    finally:
        _MEMO.reset(token)


@contextlib.contextmanager
def no_memo() -> Iterator[None]:
    """Pause sweep-round memoization for live pre-/post-mutation reads (such as mergequeue.land)."""
    token = _MEMO.set(None)
    try:
        yield
    finally:
        _MEMO.reset(token)


def clear_memo() -> None:
    """Drop cached read-only answers in the active sweep round (for example after a direct merge moves base)."""
    cache = _MEMO.get()
    if cache is not None:
        cache.clear()


@contextlib.contextmanager
def pin_pr_diff(repo: str, number: int | str, head: str, *, base: str = "", ci_state: str = "",
                ttl: float = 1800.0) -> Iterator[None]:
    """Memoize reviewgate's PR diff and diff-metadata reads across sweep rounds while (repo, number, head, base, ci)
    are unchanged. Only activates for verified green 40-hex heads; never pins mutable review/merge-state reads."""
    num = str(number or "").strip()
    clean_head = str(head or "").strip().lower()
    if not repo or not num.isdigit() or not _HEX40.fullmatch(clean_head) or ci_state != "green" or ttl <= 0:
        yield
        return
    pin = {"repo": repo.lower(), "number": num, "head": clean_head, "base": str(base or ""),
           "ci_state": ci_state, "ttl": float(ttl), "confirmed": False}
    token = _HEAD_PIN.set(pin)
    try:
        yield
    finally:
        _HEAD_PIN.reset(token)


def _evict_timed(table: dict[Any, tuple[float, Any]], now: float) -> None:
    if len(table) < KEEP_MAX:
        return
    drop = [k for k, v in table.items() if v[0] <= now]
    if not drop:
        drop = list(table)[:KEEP_MAX // 2]
    for k in drop:
        table.pop(k, None)


def _is_memoizable_read(caller: str, args: list[str]) -> bool:
    if caller == "repair-claims" or not args:
        return False
    if args[:2] in (["pr", "view"], ["pr", "diff"], ["pr", "list"], ["run", "view"]):
        return True
    if args[0] == "api" and len(args) >= 2:
        if args[1] in ("graphql", "rate_limit"):
            return False
        return not any(
            a in _WRITE_FLAGS or a.startswith(("--method=", "--field=", "--raw-field=", "--input="))
            for a in args[1:]
        )
    return False


def _pin_key(caller: str, args: list[str], cwd: str | None, pin: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if pin is None or caller != "review" or len(args) < 3 or args[0] != "pr" or args[1] not in ("view", "diff"):
        return None
    if args[2] != pin["number"]:
        return None
    for flag in ("-R", "--repo"):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 >= len(args) or args[idx + 1].lower() != pin["repo"]:
                return None
    if args[1] == "view":
        if "--json" not in args:
            return None
        idx = args.index("--json")
        if idx + 1 >= len(args):
            return None
        fields = {f.strip() for f in args[idx + 1].split(",") if f.strip()}
        if not fields or not fields.issubset(_DIFF_VIEW_FIELDS):
            return None
    return (id(RUNNER), tuple(args), cwd or "", pin["repo"], pin["head"], pin["base"], pin["ci_state"])


def _head_unmoved(caller: str, args: list[str], cwd: str | None, pin: dict[str, Any], timeout: float) -> bool:
    """True when the PR head, read again after its diff was fetched, is still the pinned one. A push between the
    earlier view and the diff makes the diff belong to another head: it is returned once, never kept under the pin."""
    check = ["pr", "view", pin["number"], "--json", "headRefOid"]
    for flag in ("-R", "--repo"):
        if flag in args:
            check += [flag, args[args.index(flag) + 1]]
    _count(caller, kind_of(check))
    rc, out, _err = RUNNER(check, cwd, timeout)
    if rc != 0:
        return False
    try:
        parsed = json.loads(out)
    except ValueError:
        return False
    return isinstance(parsed, dict) and str(parsed.get("headRefOid") or "").lower() == pin["head"]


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
    if os.environ.get("BOARD_FLEET_MODE", "").strip().lower() in ("1", "true", "yes", "on") and os.environ.get("BOARD_FLEET_ALLOW_GH") != "1":
        with _lock:
            return {k: dict(v) for k, v in _rate.items()}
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
    cache = _MEMO.get()
    memoizable = _is_memoizable_read(caller, args)
    mkey = ("call", id(RUNNER), tuple(args), cwd or "")
    if cache is not None and memoizable and mkey in cache:
        return cache[mkey], ""
    pin = _HEAD_PIN.get()
    pkey = _pin_key(caller, args, cwd, pin)
    if pkey is not None and pin is not None:
        now = CLOCK()
        with _lock:
            hit = _head_kept.get(pkey)
        if hit and hit[0] > now:
            if args[1] == "view":
                pin["confirmed"] = True
            if cache is not None and memoizable:
                cache[mkey] = hit[1]
            return hit[1], ""
    kind = kind_of(args)
    if waits(caller, kind):
        _count(caller, "skipped")
        return None, "rate limit wait"
    rc, out, err = RUNNER(list(args), cwd, timeout)
    _count(caller, kind)
    if cache is not None and not memoizable and caller != "repair-claims" and args[:2] != ["api", "rate_limit"]:
        cache.clear()
    if rc != 0:
        _limited(err, kind)
        return None, (err or out or "").strip()
    pinned_diff = pkey is not None and pin is not None and args[1] == "diff"
    if cache is not None and memoizable and not pinned_diff:
        cache[mkey] = out
    if pkey is not None and pin is not None and out.strip():
        store_pin = False
        if args[1] == "view":
            try:
                parsed = json.loads(out)
            except ValueError:
                parsed = None
            if (isinstance(parsed, dict) and str(parsed.get("headRefOid") or "").lower() == pin["head"]
                    and parsed.get("files") and str(parsed.get("state") or "").upper() == "OPEN"):
                pin["confirmed"] = True
                store_pin = True
        elif args[1] == "diff" and pin["confirmed"]:
            store_pin = _head_unmoved(caller, args, cwd, pin, timeout)
        if store_pin:
            now = CLOCK()
            with _lock:
                _evict_timed(_head_kept, now)
                _head_kept[pkey] = (now + pin["ttl"], out)
            if cache is not None and memoizable and pinned_diff:
                cache[mkey] = out   # a pinned diff is memoized only once its head was verified unmoved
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


def rest(caller: str, path: str, *, timeout: float = 30, ttl: float = 0) -> Any:
    """A REST GET through `gh api -i`, sent with the ETag of the last answer: when nothing changed GitHub says 304,
    which costs nothing, and the last answer is returned. When ttl > 0, a fresh cached answer skips the gh subprocess
    until ttl elapses (then revalidates via ETag). None when gh could not tell or the caller waits."""
    cache = _MEMO.get()
    mkey = ("rest", id(RUNNER), path)
    if cache is not None and caller != "repair-claims" and mkey in cache:
        return copy.deepcopy(cache[mkey])
    fkey = (id(RUNNER), path)
    if ttl > 0:
        now = CLOCK()
        with _lock:
            fresh = _rest_fresh.get(fkey)
        if fresh and fresh[0] > now:
            if cache is not None and caller != "repair-claims":
                cache[mkey] = copy.deepcopy(fresh[1])
            return copy.deepcopy(fresh[1])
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
        if kept is not None:
            if ttl > 0:
                now = CLOCK()
                with _lock:
                    _evict_timed(_rest_fresh, now)
                    _rest_fresh[fkey] = (now + ttl, copy.deepcopy(kept))
            if cache is not None and caller != "repair-claims":
                cache[mkey] = copy.deepcopy(kept)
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
            if data is not None and ttl > 0:
                now = CLOCK()
                _evict_timed(_rest_fresh, now)
                _rest_fresh[fkey] = (now + ttl, copy.deepcopy(data))
    if data is not None and cache is not None and caller != "repair-claims":
        cache[mkey] = copy.deepcopy(data)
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

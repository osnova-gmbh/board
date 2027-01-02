"""ORCH's review round: every few minutes (the page's settings: on/off and the interval; on and 15 minutes unless the
user changes it) the board looks over the open threads and, when some need attention that ORCH can move, sends ORCH one
board event that lists them, one line each: what is wrong and the thread's latest closing lines. ORCH acts on what it can
move by its prompt's rule. A round is skipped while ORCH runs or has a message waiting (it comes right after ORCH's run),
and while ORCH is on hold; unchanged ordinary items are suppressed, while unresolved handoffs retry and then escalate, and
an empty list sends nothing.
Only what ORCH can move is listed. A thread whose only way forward is the user's (its goal is reached and it waits to be
accepted, or it needs a step only the user decides) is not: it is counted, and the count is the one line of digest the
round leaves for the user, in ORCH's panel (state "orchRounds"."last"."waits_for_user"). A round whose message got
no usable answer from ORCH (its run failed, was stopped, ended at the usage limit or with an error) does not count as
listing: its items go out again in the next round. The last round's time and result show in ORCH's panel."""
import contextlib
import re
import threading
import time
from collections.abc import Callable
from typing import Any
from . import fence
from . import holds, status, store, textrules, threads, useronly

EVERY_MIN = 15                  # the default interval, minutes
MIN_EVERY, MAX_EVERY = 5, 24 * 60
WAITED_MIN = 15                 # a thread waiting or parked longer than this is listed
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
PRS_PER_ROUND = 8               # pull requests looked up with gh in one round, at most
RED = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
HEAD = "Review round (board, {hm}): "


def box() -> dict[str, Any]:
    """The round's settings, what the last round listed per thread, and its last result. In the state file."""
    b = store.state.get("orchRounds")
    if not isinstance(b, dict):
        b = store.state["orchRounds"] = {}
    if not isinstance(b.get("on"), bool):
        b["on"] = True                               # only a real false switches it off (a hand-edited "false" doesn't)
    b["every_min"] = every(b.get("every_min"))
    if not isinstance(b.get("seen"), dict):
        b["seen"] = {}
    return b


def every(v: Any) -> int:
    """The interval in minutes, whatever the state file holds: a whole number in MIN_EVERY..MAX_EVERY, else EVERY_MIN."""
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        return EVERY_MIN
    return max(MIN_EVERY, min(MAX_EVERY, n))


def num(v: Any) -> float:
    """A time stamp from the state file; 0 when it is not a number."""
    try:
        return float(v or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def page_view() -> dict[str, Any]:
    """What the page shows of the round (the settings menu and ORCH's panel line). Under the lock."""
    b = box()
    return {"on": b["on"], "every_min": b["every_min"], "last": b.get("last") if isinstance(b.get("last"), dict) else None}


def fast_view() -> dict[str, Any]:
    """Lock-free read of round configuration for /api/run-settings so Settings never blocks on store.lock."""
    raw = store.state.get("orchRounds")
    b = dict(raw) if isinstance(raw, dict) else {}
    on = b.get("on") if isinstance(b.get("on"), bool) else True
    return {"on": on, "every_min": every(b.get("every_min"))}


def set_rounds(on: Any = None, every_min: Any = None) -> dict[str, Any]:
    """The page's settings: on/off and the interval in minutes (MIN_EVERY..MAX_EVERY). Under the lock."""
    b = box()
    if on is not None:
        b["on"] = bool(on)
    if every_min is not None:
        b["every_min"] = every(int(every_min))
    return {"on": b["on"], "every_min": b["every_min"]}


def orch_busy() -> bool:
    """ORCH runs, or has a message waiting for its turn. Under the lock."""
    o = store.state["threads"].get("ORCH") or {}
    return ("ORCH" in store.procs or o.get("run") == "running"
            or any(m["thread"] == "ORCH" and m["state"] == "queued" for m in store.state["messages"]))


_local = threading.local()      # .by: thread id -> its messages in order, while attention() reads every thread


@contextlib.contextmanager
def indexed() -> Any:
    """Group the messages by thread once for a pass over every thread (under the lock, nothing appended meanwhile).
    Without it each open thread scanned all messages several times: 2.3 s under store.lock per round on a 240-open /
    50k-message board, which stalled every request that needed the lock (the page, sends, the cookie handoff)."""
    if getattr(_local, "by", None) is not None:
        yield
        return
    by: dict[str, list[dict[str, Any]]] = {}
    for m in store.state["messages"]:
        by.setdefault(m["thread"], []).append(m)
    _local.by = by
    try:
        yield
    finally:
        _local.by = None


def _thread_msgs(tid: str) -> list[dict[str, Any]]:
    """The thread's messages in order (deleted ones too), from the index when a pass over every thread built one."""
    by = getattr(_local, "by", None)
    if by is not None:
        return by.get(tid) or []
    return [m for m in store.state["messages"] if m["thread"] == tid]


def last_message(tid: str) -> dict[str, Any] | None:
    return next((m for m in reversed(_thread_msgs(tid))
                 if m["state"] != "deleted" and not m.get("review")), None)


def closing(t: dict[str, Any]) -> str:
    """The thread's latest closing lines (its last report's DONE / LEFT / NEEDS YOU), short."""
    parts = [f"{k}: {textrules.short(t.get(f), 140)}" for k, f in (("DONE", "done"), ("LEFT", "left"), ("NEEDS YOU", "needs"))
             if str(t.get(f) or "").strip()]
    return " · ".join(parts) or "no closing lines yet"


def failed_review(tid: str) -> str:
    """The thread's latest review came back with concerns, a stop or no verdict, and nothing went to the thread since."""
    msgs = [m for m in _thread_msgs(tid) if m["state"] != "deleted"]
    i = next((k for k in range(len(msgs) - 1, -1, -1) if msgs[k].get("reviewThread")), -1)
    if i < 0 or any(not m.get("review") for m in msgs[i + 1:]):
        return ""
    ans = str(msgs[i].get("answer") or "")
    if "broke off without a verdict" in ans:
        return "its review broke off without a verdict"
    s = textrules.parse_summary(ans)
    v = (s.get("verdict") or "").lower()
    if v.startswith(("concerns", "stop")):
        must = s.get("must_fix") or ""
        return f"its review said {v.split()[0]}" + ("" if textrules.is_none(must) else f": must fix {textrules.short(must, 160)}")
    return ""


IDLE_WORKING_MIN = 30           # a "working" row with nothing going in it this long is listed


def _last_change(tid: str, t: dict[str, Any]) -> float:
    """When the thread last changed: its update, its agent's latest output, or a message of its sent or answered."""
    at = max(store.ts(t.get("updated")), store.ts(t.get("lastOutputAt")))
    for m in _thread_msgs(tid):
        at = max(at, store.ts(m.get("at")), store.ts(m.get("startedAt")), store.ts(m.get("answeredAt")))
    return at


def _going(tid: str, t: dict[str, Any]) -> bool:
    """Something runs or waits to run in the thread, or the board resumes it by itself (a usage limit)."""
    return (tid in store.procs or t.get("run") == "running" or bool(t.get("deciding")) or bool(t.get("limit"))
            or any(m["state"] in ("queued", "running", "steering", "pending", "intake") for m in _thread_msgs(tid)))


def review_going(t: dict[str, Any], now_s: float) -> bool:
    """The thread waits for an open review (status.waiting_review) that is really going: its review thread runs, waits
    to run, or changed within IDLE_WORKING_MIN. A review thread with no run and no verdict for longer (its run never
    started, or ended with the board and nothing took it up again) holds nobody: every run of a review thread that
    ends, also one the watchdog closes for its silence, hands back (runs.py), so only a review without a run can hang.
    Under the lock."""
    if not status.waiting_review(t):
        return False
    rid = str(t.get("waitingReview") or "")
    rv = store.state["threads"].get(rid) or {}
    return _going(rid, rv) or now_s - _last_change(rid, rv) < IDLE_WORKING_MIN * 60


def winverify_going(t: dict[str, Any], now_s: float) -> bool:
    """The thread waits for an active Windows staging verification run within the bounded wait window."""
    wv = t.get("waitingWinVerify")
    if not isinstance(wv, dict):
        return False
    started = store.ts(wv.get("startedAt"))
    return 0 < started <= now_s and now_s - started < IDLE_WORKING_MIN * 60


def failed_winverify(tid: str, t: dict[str, Any]) -> str:
    """The thread's latest Windows staging verification receipt failed and no newer answer replaced it."""
    wv = t.get("winVerify")
    if not isinstance(wv, dict) or wv.get("ok") or wv.get("status") not in ("failed", "timeout", "error", "refused"):
        return ""
    last = last_message(tid)
    finished = store.ts(wv.get("finishedAt"))
    if last and store.ts(last.get("answeredAt")) > finished:
        return ""
    branch = str(wv.get("branch") or "")
    sha = str(wv.get("sha") or "")[:10]
    summary = textrules.short(str(wv.get("summary") or wv.get("reason") or ""), 140)
    target = f"{branch}@{sha}" if branch and sha else (branch or sha or "its branch")
    return f"Windows staging verification {wv['status']} for {target}" + (f": {summary}" if summary else "")


def idle_working(tid: str, t: dict[str, Any], now_s: float) -> bool:
    """The row says "working" and nothing is going in it, for IDLE_WORKING_MIN or longer. Under the lock."""
    if (tid == "ORCH" or t.get("kind") in ("review", "probe", *ROUTE_KINDS) or tid in store.procs or t.get("run") == "running"
            or t.get("deciding") or t.get("needAfterSummary") or t.get("waitingProbe") or review_going(t, now_s)
            or winverify_going(t, now_s)
            or t.get("limit") or t.get("handoff") or t.get("waitFor") or holds.hold_of(t) or t.get("startWhen")
            or any(m["state"] in ("queued", "running", "steering", "pending", "intake") for m in _thread_msgs(tid))):
        return False
    return now_s - _last_change(tid, t) >= IDLE_WORKING_MIN * 60


def user_only(t: dict[str, Any]) -> str:
    """Why only the user can move this thread: its goal is reached and it waits to be accepted, or what it needs is a
    step only the user decides. "" when ORCH can move it."""
    if t.get("complete"):
        return "its goal is reached and it waits to be accepted"
    if not textrules.is_none(t.get("needs")) and useronly.affirms_user_only(t.get("needs")):
        return "it needs a step only the user decides"
    return ""


ROUTE_KINDS = ("route", "process")   # a scheduled route's one thread ("process": its older name), board/routes.py


def thread_items(tid: str, t: dict[str, Any], now_s: float, user: list[str] | None = None) -> list[tuple[str, str]] | None:
    """(kind, what is wrong) for one thread; [] when it needs no attention that ORCH can move; None when the round leaves
    it alone (closed, on hold, working, snoozed, a review or probe thread). kind is what the unchanged check compares (no
    minute counts in it). A thread that only the user can move (user_only) is not an item: its id goes to `user`.
    Under the lock."""
    if t.get("kind") in ROUTE_KINDS:
        return None            # a route's thread settles only by its own ack (board/routes.py): not ORCH's to move
    if t.get("status") == "working" and idle_working(tid, t, now_s):
        # "working" with nothing going in it: no run, no decision, no summary, probe or open review it waits for (13 Dec:
        # rows said "working" while nothing ran; a review thread that is gone would leave such a row unseen for good)
        mins = int((now_s - _last_change(tid, t)) / 60)
        rid = str(t.get("waitingReview") or "") if status.waiting_review(t) else ""
        if rid:
            rmins = int((now_s - _last_change(rid, store.state["threads"].get(rid) or {})) / 60)
            return [("idle-working", f"it says working and waits for its review in {rid}, but {rid} has had no run "
                                     f"and no verdict for {rmins} min")]
        return [("idle-working", f"it says working, but nothing has run in it for {mins} min and no review of it is open")]
    if status.asks_user(tid, t):
        return None
    if ((t.get("status") == "done" or (t.get("status") == "working" and not t.get("handoff"))) or t.get("kind") in ("review", "probe") or holds.hold_of(t)
            or tid in store.procs or t.get("run") == "running" or t.get("deciding") or t.get("limit")
            or winverify_going(t, now_s)
            or t.get("waitFor") or (t.get("startWhen") and not t["startWhen"].get("blocked"))
            or (isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") == "queued")
            or store.ts(t.get("snoozeUntil")) > now_s):   # waitFor / trunkQueue: the board wakes it itself
        return None
    out: list[tuple[str, str]] = []
    sw = t.get("startWhen") if isinstance(t.get("startWhen"), dict) else None
    if sw:
        if sw.get("blocked"):
            out.append(("blocked", f"its start condition ({textrules.short(sw.get('text'), 120)}) can no longer happen: "
                                   f"{textrules.short(sw.get('blocked'), 160)}"))
        return None if not out else out              # not started: nothing else about it is open
    if t.get("handoff") and not t.get("complete"):
        return [("handoff", "still unresolved with the orchestrator: " + textrules.short(t["handoff"].get("item"), 200))]
    if any(m["state"] == "queued" for m in _thread_msgs(tid)):
        return None                                  # something waits to run there already
    last = last_message(tid)
    if last and last.get("state") == "stopped":
        out.append(("stopped", "its run was stopped"))
    elif last and last.get("state") == "failed" and last.get("stalled"):
        out.append(("silent", f"its run went silent for {last['stalled']} min and the board closed it"))
    elif last and last.get("state") == "failed" and (last.get("limit") or last.get("account")):
        return None                                  # the usage limit or the account: a continue would fail the same way
    elif last and last.get("state") == "failed":
        out.append(("broke-off", "its run broke off"))
    rv = failed_review(tid)
    if rv:
        out.append(("review", rv))
    wv_fail = failed_winverify(tid, t)
    if wv_fail:
        out.append(("win-verify", wv_fail))
    if user_only(t):
        if user is not None and not out:
            user.append(tid)                         # the user's to move: counted for the digest, not listed
    elif not textrules.is_none(t.get("needs")):
        if not out:
            out.append(("needs", f"in needs you: {textrules.short(t.get('needs'), 160)}"))
    elif t.get("parked") or t.get("status") == "need":
        waited = (now_s - store.ts(t.get("updated"))) / 60
        if waited >= WAITED_MIN and not out:
            kind = "parked" if t.get("parked") else "waiting"
            note = textrules.short((t.get("parked") or {}).get("note"), 140) if t.get("parked") else ""
            out.append((kind, f"{kind} for {int(waited)} min" + (f" on: {note}" if note else ", nothing asked")))
    return out


def prs_of(tid: str, t: dict[str, Any]) -> list[str]:
    """The pull requests the thread's latest answer and closing lines name ("owner/repo#12"). Under the lock."""
    last = next((m for m in reversed(_thread_msgs(tid)) if m.get("answer") and not m.get("review")), None)
    text = " ".join([str((last or {}).get("answer") or ""), str(t.get("done") or ""), str(t.get("left") or "")])
    from . import pr_scope
    excluded = pr_scope.cached_exclusions(tid, t, text)
    return list(dict.fromkeys(f"{r}#{n}" for r, n in PR_URL.findall(text) if f"{r.lower()}#{n}" not in excluded))


def pr_problem(pr: str) -> str | None:
    """'' when the pull request is fine, merged or closed; otherwise "red checks: ..." and/or "merge conflicts". None
    when gh could not say (not signed in, offline, a timeout): unknown, not fine."""
    repo, num = pr.rsplit("#", 1)
    from . import ghcalls                            # a merged pull request is asked once, never again
    data = ghcalls.json_call("rounds", ["pr", "view", num, "--repo", repo, "--json",
                                        "state,mergeable,statusCheckRollup,isDraft,title,headRefName"], timeout=25,
                             ttl=60, final=lambda j: isinstance(j, dict) and j.get("state") == "MERGED")
    if not isinstance(data, dict):
        return None
    if data.get("state") != "OPEN":
        return ""
    if data.get("isDraft") and (str(data.get("title") or "").lower().startswith("[experiment")
                                or str(data.get("headRefName") or "").startswith("exp/")):
        return ""                                    # the user's experiment (ciwatch.experiment): nobody fixes it
    red = [str(c.get("name") or c.get("context") or "?") for c in data.get("statusCheckRollup") or []
           if isinstance(c, dict) and (c.get("conclusion") in RED or c.get("state") in RED)]
    bad = ([f"red checks: {', '.join(red[:4])}"] if red else []) + (["merge conflicts"] if data.get("mergeable") == "CONFLICTING" else [])
    return " and ".join(bad)


PR_CHECK: Callable[[str], str | None] = pr_problem      # tests replace it
CI_OPEN: Callable[[], list[dict[str, Any]]] = list               # ciwatch.open_items, set when ciwatch is loaded


def pr_memory(current: set[str]) -> dict[str, dict[str, Any]]:
    """Per pull request: when it was last asked about ("at") and what was last known ("bad"); only the ones threads name
    now are kept. Under the lock."""
    b = box()
    mem = b.get("prs")
    if not isinstance(mem, dict):
        mem = {}
    b["prs"] = {pr: v for pr, v in mem.items() if pr in current and isinstance(v, dict)}
    return b["prs"]


def attention(now_s: float | None = None, user: list[str] | None = None) -> list[dict[str, Any]]:
    """Every open thread that needs attention ORCH can move now: {"thread", "kinds", "line", "sig"}; the threads that wait
    for the user alone are added to `user`. Takes the lock itself; gh is asked outside it."""
    now_s = time.time() if now_s is None else now_s
    with store.lock, indexed():
        found: dict[str, list[tuple[str, str]]] = {}
        prs: dict[str, list[str]] = {}
        for tid, t in store.state["threads"].items():
            items = None if tid == "ORCH" else thread_items(tid, t, now_s, user)
            if items is not None:
                found[tid] = items
                if not t.get("startWhen"):
                    prs[tid] = prs_of(tid, t)
        named = list(dict.fromkeys(pr for names in prs.values() for pr in names))      # in the threads' order
        known = pr_memory(set(named))
        # the pull requests asked about longest ago (never: first) go first, so a later thread's are not always cut off
        todo = sorted(named, key=lambda pr: num((known.get(pr) or {}).get("at")))
    fresh: dict[str, str | None] = {pr: PR_CHECK(pr) for pr in todo[:PRS_PER_ROUND]}
    with store.lock:
        known = pr_memory(set(todo))
        for pr, bad in fresh.items():
            entry = known.setdefault(pr, {})
            entry["at"] = now_s                      # asked now, answered or not: the others go first next round
            if bad is not None:
                entry["bad"] = bad                   # a failed lookup keeps what was known: no change, no re-send
        for tid, names in prs.items():
            for pr in names:
                bad = str((known.get(pr) or {}).get("bad") or "")
                if bad:
                    found[tid].append(("pr", f"pull request {pr}: {bad}"))
    out = []
    with store.lock:
        with indexed():
            rows = []
            for tid, items in found.items():
                t = store.state["threads"].get(tid)
                rows.append((tid, t, items, thread_items(tid, t, now_s) if t else None, last_message(tid) if t else None))
        for tid, t, items, now_items, last_seen in rows:
            if now_items is None:
                continue                             # it moved on while gh was asked (runs, closed, held): not listed
            items = now_items + [x for x in items if x[0] == "pr"]
            if not items:
                continue
            last = last_seen or {}
            out.append({"thread": tid, "kinds": [k for k, _ in items],
                        "line": f"{tid} ({textrules.short(t.get('title'), 60)}): " + "; ".join(w for _, w in items)
                                + f". Latest: {closing(t)}",
                        "sig": "|".join([",".join(k for k, _ in items), str(last.get("id") or ""), str(t.get("needs") or ""),
                                         *(w for k, w in items if k in ("pr", "review", "blocked"))])})
        listed = {      # the pull requests the threads' own lines name (pr_problem)
            m.lower() for x in out for m in re.findall(r"pull request ([\w.-]+/[\w.-]+#\d+)", str(x["line"]))}
        for x in CI_OPEN():                          # what the CI watch found red and is still red (ciwatch.py)
            if not x.get("sweep") and str(x.get("key") or "").lower() in listed:
                continue                             # its thread's line names that pull request already
            out.append({"thread": f"CI {x['key']}", "kinds": ["ci"], "sig": str(x.get("sig") or ""),
                        "line": ("PR watch: " if x.get("sweep") else "still red (CI watch): ") + str(x.get("line") or x["key"]).splitlines()[0]})
    return out


def answered(entry: Any) -> bool:
    """The round message that listed this item got a usable answer from ORCH, or is still on its way. False when its
    run failed (a crash, the usage limit, a spent account), was stopped or deleted, or answered with nothing but an
    error or a usage-limit notice ("You've hit your weekly limit"). Under the lock."""
    mid = entry.get("msg") if isinstance(entry, dict) else None
    if not mid:
        return True                                  # listed before message ids were kept, or not sent yet
    m = next((x for x in reversed(store.state["messages"]) if x.get("id") == mid), None)
    if m is None:
        return False
    if m.get("state") in ("queued", "running", "steered"):
        return True                                  # pruned from the list, or ORCH has not answered yet
    if m.get("state") != "answered":
        return False
    from . import limits                             # (here: limits imports modules that import this one)
    ans = str(m.get("answer") or "").strip()
    return bool(ans) and not limits.notice(ans) and not ans.startswith("the run ended with an error:")


def relist(entry: Any, sig: str) -> bool:
    """List this item in this round: it is new, or changed since the round that listed it. An unchanged one is never
    listed again, however long it stays open (an entry from before the time stamps is a bare sig)."""
    if isinstance(entry, str):
        return entry != sig
    return not isinstance(entry, dict) or entry.get("sig") != sig


HANDOFF_STALE_S = 900                # an orphaned handoff (no round ever listed it) idle this long is acted on
MAX_ORPHAN_HANDOFF_CONTINUES = 2     # automatic continuations of a thread's orphaned handoffs, then it is escalated
ORPHAN_CONTINUES = "orphanHandoffContinues"
_BUSY_MSG_STATES = ("queued", "running", "steering", "steered", "pending", "intake")
_MOVING_TRUNK = ("queued", "running", "testing", "merging")
_PARKED_RETRY_LIMIT = 3


def _handoff_blocked(tid: str, t: dict[str, Any]) -> str:
    """Why a stale handoff cannot simply be continued ('' when it can). Under the lock."""
    if (t.get("retry") or {}).get("exhausted"):
        return "automatic retries exhausted"
    if t.get("chainExhausted"):
        return "every engine of the order failed"
    raw_parked = t.get("parked")
    parked: dict[str, Any] = raw_parked if isinstance(raw_parked, dict) else {}
    try:
        if int(parked.get("retries") or 0) >= _PARKED_RETRY_LIMIT:
            return f"unrecoverable after {parked.get('retries')} retries"
    except (TypeError, ValueError):
        pass
    if t.get("conflict") or t.get("mergeConflict"):
        return "unresolved merge conflict"
    review = failed_review(tid)
    if review:
        return review
    if status.asks_user(tid, t):
        return "waits for a user decision"
    return ""


def _orphan_untouchable(tid: str, t: Any, now_s: float, busy: set[str]) -> bool:
    """The orphaned-handoff scan leaves this thread alone. Under the lock."""
    from . import runs
    if tid == "ORCH" or not isinstance(t, dict) or not t.get("handoff") or t.get("complete"):
        return True
    if t.get("status") == "done" or t.get("kind") in ("review", "probe", *ROUTE_KINDS):
        return True
    if tid in busy or tid in runs._starting or _going(tid, t) or status.deciding(t):
        return True
    if t.get("waitingReview") and status.review_going(t):
        return True
    if holds.hold_of(t) or store.ts(t.get("snoozeUntil")) > now_s:
        return True
    if any(t.get(k) for k in ("waitFor", "startWhen", "waitingProbe", "waitingWinVerify")):
        return True
    if restart_owned(t):
        return True
    tq = t.get("trunkQueue")
    if isinstance(tq, dict) and str(tq.get("state") or "").lower() in _MOVING_TRUNK:
        return True
    updated = store.ts(t.get("updated"))
    return bool(updated) and now_s - updated < orphan_stale_s()


def restart_owned(t: dict[str, Any]) -> bool:
    """The restart recovery still brings this thread back: its run was cut off by a board restart (cutOff: continued by
    app.continue_cut_off, a cloud thread reattached to its saved session by its runner) or the cloud observer watches
    its interrupted cloud turn. A handoff left beside it is not orphaned: after a reboot longer than HANDOFF_STALE_S
    the scan would otherwise move it to "needs you" as a stale handoff, or start a new message that drops the
    reattach. Under the lock."""
    return bool(t.get("cutOff") or t.get("observingCloud") or t.get("cloudObservedPending"))


def orphan_stale_s() -> float:
    """How long a handoff no round listed waits before it counts as orphaned: HANDOFF_STALE_S, and one round interval
    more while the review rounds run (on, with an orchestrator that is not held), so a round lists it first. Under
    the lock."""
    b = box()
    o = store.state["threads"].get("ORCH")
    if b["on"] and isinstance(o, dict) and not holds.hold_of(o):
        return HANDOFF_STALE_S + 60.0 * b["every_min"]
    return float(HANDOFF_STALE_S)


def _orphan_handoffs(now_s: float, listed: set[str], continues: list[dict[str, Any]] | None) -> bool:
    """Handoffs no review round ever listed (orchRounds off, the orchestrator busy or gone, or the handoff left after a
    restart) used to rot in "waiting" for good. A stale one is continued by the decision engine (at most
    MAX_ORPHAN_HANDOFF_CONTINUES times; only when the caller takes continuations, `continues`), and a blocked or
    capped one is moved to "needs you" with recovery options and escalated to Super. Under the lock."""
    from . import super_agent
    busy = {str(m.get("thread")) for m in store.state["messages"]
            if isinstance(m, dict) and m.get("state") in _BUSY_MSG_STATES}
    busy.update(str(p.get("thread")) for p in store.state.get("permissions") or []
                if isinstance(p, dict) and p.get("state") in ("waiting", "deciding"))
    changed = False
    for tid, t in list(store.state["threads"].items()):
        if tid in listed or _orphan_untouchable(tid, t, now_s, busy):
            continue
        raw = t.get("handoff")
        item = textrules.short(str((raw.get("item") if isinstance(raw, dict) else "") or "the hand-over"), 160)
        n = int(t.get(ORPHAN_CONTINUES) or 0)
        blocked = _handoff_blocked(tid, t)
        if not blocked and n < MAX_ORPHAN_HANDOFF_CONTINUES:
            if continues is None:
                continue                             # the caller cannot start a continuation: a later pass does
            before = {k: t[k] for k in ("handoff", "parked", "needs", "lastDecision") if k in t}
            t.pop("handoff", None)
            t.pop("parked", None)
            t[ORPHAN_CONTINUES] = n + 1
            t["needs"] = ""
            t["updated"] = store.now()
            continues.append({"thread": tid, "item": item, "n": n + 1, "before": before, "updated": t["updated"]})
            store.log_decision({"thread": tid, "decision": "orphan-handoff-continue", "source": "rule", "item": item,
                                "continues": n + 1, "reason": "orphaned handoff idle with nothing running"})
            changed = True
            continue
        why = blocked or f"still stuck after {n} automatic continuation(s)"
        reason = f"stale handoff ({item}): {why}"
        t.pop("handoff", None)
        t.pop("parked", None)
        t["status"], t["complete"] = "need", False
        t["needs"] = f"This thread sat in a hand-over nobody picked up: {reason}. Please decide how to continue."
        t["options"] = status.recovery_options(item, t.get("options"), rec=True)
        t["lastDecision"] = {"kind": "ask-user", "source": "rule", "at": store.now(), "reason": t["needs"]}
        t["updated"] = store.now()
        store.log_decision({"thread": tid, "decision": "ask-user", "source": "rule", "reason": t["needs"]})
        super_agent.record_escalation(tid, textrules.short(str(t.get("title") or tid), 100), reason, "handoff",
                                      f"handoff:{tid}:{n}:{item}")
        changed = True
    return changed


def reconcile_handoffs(now_s: float, available_cloud: frozenset[str] | None = None,
                       continues: list[dict[str, Any]] | None = None, *, orphans: bool = True) -> bool:
    """Retire completed round references. Three ignored rounds move the thread to the next engine of the user's order
    (continuity, within the thread's one pass along it), else return the handoff to the user. available_cloud: the
    subscription cloud providers, probed by the caller outside the lock (cloud threads are only moved when given).
    Orphaned handoffs no round listed are continued or escalated too (_orphan_handoffs; orphans=False: the round
    itself, which lists them next); continues, when given, gets the continuations to start with
    decisions.continue_handoffs once the lock is released.

    Queued/running rounds never count. Failed/timed-out rounds count once too, so
    repeated ORCH failures cannot hide an unresolved handoff forever. Return whether
    recovery state changed so it can be saved before a later busy return. Under lock.
    """
    seen = box()["seen"]
    before = dict(seen)
    retired = False
    # Completion is the decision path's guarded result, not claimsDone. An old
    # handoff must not escalate that result back into work or an owner question.
    for tid, t in store.state["threads"].items():
        if t.get("complete") and t.get("handoff"):
            t.pop("handoff", None)
            if (t.get("parked") or {}).get("on") == "orchestrator":
                t.pop("parked", None)
            seen.pop(tid, None)
            retired = True
    messages = {m.get("id"): m for m in store.state["messages"]}
    for tid, entry in list(seen.items()):
        t = store.state["threads"].get(tid) or {}
        m = messages.get(entry.get("msg")) if isinstance(entry, dict) else None
        if not t.get("handoff"):
            if isinstance(entry, dict) and entry.get("msg") and (m is None or m.get("state") == "deleted"):
                del seen[tid]
            continue
        if isinstance(entry, dict) and entry.get("handoff") and entry["handoff"] != t["handoff"]:
            del seen[tid]
            continue
        # A run, explicit wait, close or user question resolves this round's responsibility.
        if (t.get("status") == "done" or _going(tid, t) or t.get("startWhen") or t.get("waitFor")
                or holds.hold_of(t) or store.ts(t.get("snoozeUntil")) > now_s
                or status.asks_user(tid, t)):
            del seen[tid]
            continue
        if m and m.get("state") in ("queued", "running", "steering", "steered", "pending", "intake"):
            continue
        if restart_owned(t):
            continue                                 # the restart recovery brings it back: no round missed it
        # Missing/deleted messages do not prove ORCH had an opportunity to handle it.
        misses = int(entry.get("misses", 0)) if isinstance(entry, dict) else 0
        if m and m.get("state") != "deleted":
            misses += 1
        if misses >= 3 and _fall_back(tid, t, messages, available_cloud):
            del seen[tid]
            continue
        if misses >= 3 and (t.get("retry") or {}).get("exhausted"):
            # A missed retry handoff is still an operational failure. Keep it
            # visible to ORCH without creating another event or an owner question.
            seen[tid] = {"misses": 3, "handoff": dict(t["handoff"])}
            continue
        if misses >= 3:
            item = textrules.short(t["handoff"].get("item"), 200)
            t.pop("handoff", None)
            t.pop("parked", None)
            t["status"], t["complete"] = "need", False
            t["needs"] = ("The orchestrator left this handoff unresolved after three review rounds: " + item
                          + ". Please decide how to continue; no run or explicit wait was started.")
            t["options"] = status.recovery_options(item, t.get("options"), rec=True)
            t["updated"] = store.now()
            t["lastDecision"] = {"kind": "ask-user", "source": "rule", "at": store.now(),
                                 "reason": t["needs"]}
            store.log_decision({"thread": tid, "decision": "ask-user", "source": "rule", "reason": t["needs"]})
            del seen[tid]
        else:
            # Keep the bounded count, but remove the old signature/message suppression.
            seen[tid] = {"misses": misses, "handoff": dict(t["handoff"])}
    orphaned = orphans and _orphan_handoffs(now_s, set(before) | set(seen), continues)
    return retired or orphaned or seen != before


def _fall_back(tid: str, t: dict[str, Any], messages: dict[Any, dict[str, Any]],
               available_cloud: frozenset[str] | None) -> bool:
    """The orchestrator left the thread's handoff unresolved: another engine of the user's order picks it up with a
    hand-over and the handoff's message (19 Dec: 73 threads went to needs-you this way without a switch). False when
    continuity is off, the thread is the orchestrator's own, a cloud thread has no provider probe, or no engine is left.
    Under the lock."""
    from . import cloud, continuity
    msg = messages.get((t.get("handoff") or {}).get("msg"))
    if not msg or tid == "ORCH" or t.get("kind") in ("probe", "review") or (t.get("cloud") and available_cloud is None):
        return False
    engine = (cloud.provider(t) if t.get("cloud") else "") or str(t.get("engine") or "claude")
    item = textrules.short((t.get("handoff") or {}).get("item"), 200)
    if not continuity.failover(tid, t, msg, {"engine": engine, "kind": continuity.GAVE_UP, "when": "", "until": ""},
                               available_cloud=available_cloud):
        return False
    t.pop("handoff", None)
    t.pop("parked", None)
    t["updated"] = store.now()
    store.log_decision({"thread": tid, "decision": "handoff-failover", "source": "rule", "item": item, "to": t.get("engine"),
                        "reason": "the orchestrator left this handoff unresolved after three rounds: the next engine "
                                  "of the user's order takes it over"})
    return True


def due(now_s: float | None = None) -> bool:
    """Time for a round: it is on, and its interval has passed since the last one. Under the lock."""
    now_s = time.time() if now_s is None else now_s
    b = box()
    return b["on"] and now_s >= num(b.get("lastAt")) + 60 * b["every_min"]


def record(result: str, now_s: float, waits: int = 0) -> None:
    b = box()
    b["lastAt"] = now_s
    b["last"] = {"at": store.now(), "result": result + (f"; {waits} wait for the user" if waits else ""),
                 **({"waits_for_user": waits} if waits else {})}


def run_round(now_s: float | None = None, force: bool = False) -> str | None:
    """One round when it is due (force: now). Returns the text sent to ORCH, or None."""
    now_s = time.time() if now_s is None else now_s
    held_skip = False
    with store.lock:
        o = store.state["threads"].get("ORCH")
        if not o or not (force or due(now_s)):
            return None
        if holds.hold_of(o):
            record("skipped: the orchestrator is on hold", now_s)
            held_skip = True
        elif orch_busy():
            return None                              # it runs once ORCH's run is over: lastAt stays, so it is still due
    if held_skip:
        store.save_and_push()
        return None
    from . import cloud
    ready = cloud.available_providers()          # probed outside the lock (CLI checks)
    # Orphaned handoffs are not touched here: this round lists them itself; the watchdog's pass takes those it never does.
    with store.lock:
        recovered = reconcile_handoffs(now_s, available_cloud=ready, orphans=False)
    if recovered:
        store.save_and_push()
    waits: list[str] = []
    items = attention(now_s, waits)
    with store.lock:
        if orch_busy():
            return None
        seen = box()["seen"]
        for tid in [k for k in seen if k not in {x["thread"] for x in items}]:
            del seen[tid]                            # it needs nothing now: when it does again, it is listed again
        for tid in [k for k, v in seen.items() if not answered(v)]:
            del seen[tid]                            # its round got no usable answer: it goes out again
        new = [x for x in items if relist(seen.get(x["thread"]), x["sig"])]
        if not items:
            record("nothing to look at", now_s, len(waits))
        elif not new:
            record(f"nothing new ({len(items)} unchanged)", now_s, len(waits))
        else:
            for x in new:
                previous = seen.get(x["thread"])
                misses = previous.get("misses", 0) if isinstance(previous, dict) else 0
                seen[x["thread"]] = {"sig": x["sig"], "at": now_s, "misses": misses,
                                       "handoff": dict((store.state["threads"].get(x["thread"]) or {}).get("handoff") or {})}
            record(f"sent {len(new)}: " + ", ".join(x["thread"] for x in new), now_s, len(waits))
    if not new:
        store.save_and_push()
        return None
    text = (HEAD.format(hm=time.strftime("%H:%M", time.localtime(now_s)))
            + (f"{len(new)} threads need attention." if len(new) > 1 else "1 thread needs attention.") + " Act by your review-round rule on what you "
              "can move; for the rest say 'waits for the user'. One short line per thread.\n" + "\n" + fence.RULE + "\n"
            + fence.block("The threads and what is wrong", "\n".join("- " + x["line"] for x in new), fence.new_marker()))
    store.log_decision({"thread": "ORCH", "decision": "review-round", "source": "rule", "threads": [x["thread"] for x in new],
                        "message": textrules.short(text, 600)})
    msg = threads.enqueue("ORCH", text, event=True, auto=True, by_orch=True, orch_kind="review-round")
    with store.lock:
        seen = box()["seen"]
        for x in new:
            entry = seen.get(x["thread"])
            if not isinstance(entry, dict):
                continue
            if msg:
                entry["msg"] = msg["id"]             # its answer decides whether the item counts as listed
            else:
                del seen[x["thread"]]                # the message never went out: the next round sends it again
    store.save_and_push()
    return text


_running = threading.Lock()


def tick() -> None:
    """Called every 10 s by ORCH's events loop. The round runs in a thread of its own (its gh lookups may take a while),
    one at a time, so the loop goes on meanwhile."""
    with store.lock:
        if not due() or not store.state["threads"].get("ORCH") or orch_busy():
            return                                   # busy: it stays due and goes after ORCH's run
    if _running.acquire(blocking=False):
        threading.Thread(target=_round_once, daemon=True).start()


def _round_once() -> None:
    try:
        run_round()
    except Exception as e:
        print("review round:", type(e).__name__, e, flush=True)
    finally:
        _running.release()

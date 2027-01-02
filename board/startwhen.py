"""A thread that waits to start (conditional dispatch). The orchestrator (or the user) makes a thread whose agent must
not run yet: it gets its T number, title, goal and first message now, and the board starts it, once, when every one
of its conditions holds. Its row says "waiting to start: <the conditions in plain words>"; it has "start now" and
"discard it" buttons.

  {"thread": "T05"}                         T05 is complete: the user accepted it as done
  {"thread": "T05", "is": "goal_reached"}   T05 reported its goal reached (or is done)
  {"thread": "T05", "is": "answered"}       T05 answered (a run of its own ended) after the condition was set
  {"pr": "owner/repo#12"}                   that GitHub pull request is merged (gh, at most every PR_EVERY seconds)
  {"pr": "owner/repo#12", "is": "green"}    its checks all passed
  {"pr": "owner/repo#12", "is": "closed"}   it was closed without a merge (the other branch of "merged")
  {"pr": "owner/repo#12", "is": "failed"}   its checks failed (the other branch of "green")
  {"run": "owner/repo/123456"}              that GitHub Actions run finished successfully (or its URL)
  {"at": "2026-12-12T09:00"}                that time has passed (no zone: board timezone, host local only when unset)
  {"user_message": "T05"}                   the user sent a message in T05 (ORCH too) after the condition was set;
  {"user_message": "ORCH", "contains": "x"}   with "contains", only a message with those words counts

All must hold. Branches: B waits for {"pr": X}, C for {"pr": X, "is": "closed"}; whichever way X goes, one of them
starts and the other's condition can no longer happen. With "otherwise": "discard" (on /api/threads/new or a change)
a thread whose condition can no longer happen is discarded by the board, quietly: the branch not taken. A thread that
waits on a thread that is itself blocked is blocked too ("T05 can't start: ..."), so a dead chain shows on every row,
and only its first row asks. A condition that can no longer happen (the PR was closed without a merge, the named thread was
discarded or is gone) makes the waiting thread blocked: its row says "blocked: <why>", the user and the orchestrator
are told once (a board event), and its start / discard buttons stay. A date can't become impossible. When the reason
goes away (the PR is reopened) it waits again.

A wait that can't come true by itself is told the same way, once, with its reason (stalled): a PR wait on a repository
that runs no checks on it and has no merge rule; a merge wait whose checks are red (the board merges green heads only);
a goal_reached wait on a thread that sits idle while its own PR was closed, or merged (its work landed by another route)
without it ever reporting its goal reached; a date wait whose purpose names one PR that has already merged. Such a wait
is blocked but never discarded by "otherwise": "discard", and when it can fire after all (checks turn green, the date
passes, the PR merges) it still does. A waitFor wait is woken with the reason instead. What can't be undone stays met once it held (a merged PR, a run that
succeeded, a time passed, an answer or a message seen). What can change is looked at again every round until the thread
starts (unmet): another thread's state (accepted as done and then reopened; reported its goal reached and then sent
back to work) and a PR's checks (green, then red after a new push). The board looks every
round of its loop (orch.events_loop, every few seconds): dates, threads and messages cost nothing, PRs ask gh. A thread
on hold is not started; it starts when its conditions hold after the hold ends.

When it starts, its first run is told what it waited for and what came of it (start_facts): for each thread it waited
on, that thread's result line and its last report, so a step of a chain works with the step before's result without
having to find it."""
import json
import re
import threading
import time
import uuid
from typing import Any
from pydantic import ValidationError
from .startwhen_models import OutcomeSpec, PrInfo, RunInfo, condition_dict, parse_condition, parse_outcome, timezone_info, utc_at
from . import config, events, followups, ghcalls, holds, runs, store, textrules

PR_EVERY = 180                    # seconds between two gh checks of the same pull request
PR_KEEP = 60                      # seconds to cache replacement pull requests
PR_TIMEOUT = 30                   # one gh call at most this long
FINISHED_EVERY = 900              # seconds between two checks of a closed pull request or a finished run
PR_BACKGROUND = True              # gh runs on its own thread, so a slow gh never holds up the board's loop (tests: off)
_pr_busy = threading.Lock()
PR_RE = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")
RUN_RE = re.compile(r"^(?:https://github\.com/)?([\w.-]+/[\w.-]+)/(?:actions/runs/)?(\d+)(?:/.*)?$")
BAD = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR", "STALE"}
GOOD = {"SUCCESS", "NEUTRAL", "SKIPPED"}
TID_RE = re.compile(r"^(T\d+|ORCH)$")
START_LABEL, DISCARD_LABEL = "start now", "discard it"
START_TEXT, DISCARD_TEXT = "Board: start this waiting thread now.", "Board: discard this waiting thread."
OPTIONS = [{"label": START_LABEL, "text": START_TEXT, "rec": False},
           {"label": DISCARD_LABEL, "text": DISCARD_TEXT, "rec": False}]
MAX_CONDS = 10
REPORT_MAX = 3000                 # characters of another thread's last report a starting thread is given
PR_IS = ("merged", "green", "closed", "failed")
OTHERWISE = ("ask", "discard")    # a thread whose condition can no longer happen: blocked and asks (default), or discarded
UPSTREAM = "can't start: "        # the reason of a block passed down from a thread this one waits on
NO_CHECKS_AFTER = 900             # seconds a pull request shows no check at all before its repository counts as running none
IDLE_AFTER = 1200                 # seconds a thread rests, its own PR closed or merged, before a goal_reached wait on it is told
START_BURST = 10                  # waiting threads one round starts at most: a finished wide wave starts its successors
                                  # over a few rounds (seconds apart), not all its runs and cloud launches at once
FOR_PR_RE = re.compile(r"(?i)\b([\w.-]+/[\w.-]+)#(\d+)\b|github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")


def otherwise_of(body: dict[str, Any]) -> tuple[str, str]:
    """The "otherwise" of a request: "discard" or "" (ask, the default), or an error."""
    v = str(body.get("otherwise") or "ask").strip().lower()
    return ("discard" if v == "discard" else ""), ("" if v in OTHERWISE else 'otherwise is "ask" (the default) or "discard"')


def parse_at(s: str | int | float) -> str:
    """The UTC stamp of a date/time ('2026-12-12T09:00', '2026-12-12 09:00:00+01:00', '...Z', '2026-12-12'). A time
    without a zone uses the configured board timezone, falling back to host local time only when unset.
    Legacy numeric ISO dates are stringified before parsing. ValueError when the date cannot be read."""
    return utc_at(str(s or "").strip(), config.setting("timezone") or None)


def check(conds: Any, tid: str | None = None, what: str = "start_when",
          key: str = "startWhen") -> tuple[list[dict[str, Any]], str]:
    """The conditions as the board keeps them, or an error. key: what they become on tid, its start condition
    ("startWhen") or a wait on a check ("waitFor"). Under the lock (it looks up threads)."""
    if isinstance(conds, dict):
        conds = [conds]
    if not isinstance(conds, list) or not conds:
        return [], f"{what} must be a non-empty list of conditions"
    if len(conds) > MAX_CONDS:
        return [], f"{what} takes at most {MAX_CONDS} conditions"
    out = []
    for c in conds:
        try:
            model = parse_condition(c, timezone=config.setting("timezone") or None)
        except (ValidationError, ValueError, TypeError, OSError, OverflowError) as exc:
            return [], f"invalid {what} condition: {exc}"
        normalized = condition_dict(model)
        ref = normalized.get("thread") or normalized.get("user_message")
        if ref and (ref not in store.state["threads"] or ref == tid):
            return [], f"unknown thread in {what}: {ref}"
        out.append(normalized)
    loop = cycle(tid, out, key) if tid else ""
    if loop:
        return [], f"{what} would wait in a circle: {loop}; nothing in it could go on by itself"
    return out, ""


def _refs(conds: list[dict[str, Any]], set_at: str, tid: str, now_s: float) -> list[tuple[str, bool]]:
    """(thread, user_only) for each condition that still waits on another thread: not met, and not already true
    now. user_only: a user_message condition, which the user can meet at any time by writing there, unless that
    thread waits to start (then writing to it is refused). A condition that tid's own next answer meets is no link."""
    out = []
    for c in conds:
        if c.get("met") or _met_now(c, set_at, now_s):
            continue
        if c.get("thread"):
            if c["thread"] == tid and c.get("is") == "answered":
                continue
            out.append((str(c["thread"]), False))
        elif c.get("user_message"):
            out.append((str(c["user_message"]), True))
    return out


def cycle(tid: str, conds: list[dict[str, Any]], key: str = "startWhen") -> str:
    """'T5 -> T6 -> T5' when the threads these conditions name wait (to start, or on a check) through one another
    back on tid (whose own condition, of kind key, is being set); '' when not. A user_message link holds only into
    a thread that waits to start. Under the lock."""
    now_s = time.time()
    todo = [(r, user_only, [tid, r]) for r, user_only in _refs(conds, store.now(), tid, now_s)]
    seen: set[tuple[str, bool]] = set()
    while todo:
        ref, user_only, path = todo.pop()
        if ref == tid:
            if not user_only or key == "startWhen":
                return " -> ".join(path)
            continue
        if (ref, user_only) in seen:
            continue
        seen.add((ref, user_only))
        o = store.state["threads"].get(ref) or {}
        for k in ("startWhen",) if user_only else ("startWhen", "waitFor"):
            w = o.get(k) if isinstance(o.get(k), dict) else None
            if w:
                todo += [(r, u, [*path, r]) for r, u in _refs(w.get("conds") or [], w.get("set") or "", tid, now_s)]
    return ""


def local(stamp: str, tz: str | None = None) -> str:
    from datetime import datetime
    tz = tz or config.setting("timezone") or None
    if tz:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone_info(tz)).strftime("%d %b %Y, %H:%M") + f" ({tz})"
    s = store.ts(stamp)
    return time.strftime("%d %b %Y, %H:%M", time.localtime(s)) if s else stamp


def words(c: dict[str, Any]) -> str:
    """One condition in plain words."""
    if "thread" in c:
        text = {"done": f"{c['thread']} is done", "answered": f"{c['thread']} answers"}.get(
            c.get("is") or "done", f"{c['thread']} reports its goal reached")
        return text + (" with outcome " + json.dumps(c["outcome"], ensure_ascii=False, sort_keys=True) if c.get("outcome") else "")
    if "pr" in c:
        return {"green": f"PR {c['pr']}'s checks are green", "closed": f"PR {c['pr']} is closed without a merge",
                "failed": f"PR {c['pr']}'s checks fail"}.get(c.get("is") or "", f"PR {c['pr']} is merged")
    if "run" in c:
        return f"CI run {c['run']} succeeds"
    if "at" in c:
        return f"it is {local(c['at'], c.get('tz'))}"
    return f"you write in {c['user_message']}" + (f" with \"{c['contains']}\"" if c.get("contains") else "")


def impossible(c: dict[str, Any]) -> str:
    """Why an unmet condition can no longer happen, in plain words, or ''. Under the lock. PRs use the state gh last
    gave (c["prState"])."""
    if c.get("met"):
        return ""
    if "pr" in c:
        if c.get("is") in ("closed", "failed"):
            return f"PR {c['pr']} was merged" if c.get("prState") == "MERGED" else \
                f"PR {c['pr']} was closed with its checks not failing" if c.get("is") == "failed" and \
                c.get("prState") == "CLOSED" and c.get("checks") == "green" else ""
        if c.get("prState") == "CLOSED":
            return f"PR {c['pr']} was closed without a merge"
        if c.get("is") == "green" and c.get("prState") == "MERGED":
            return f"PR {c['pr']} was merged without confirmed green checks"
        if c.get("is") == "green" and c.get("checks") == "failed":
            return f"PR {c['pr']} has failing checks"
        return ""
    if "run" in c:
        done = c.get("runStatus") == "COMPLETED" and c.get("runConclusion") not in GOOD
        return f"CI run {c['run']} ended {str(c.get('runConclusion') or 'without success').lower()}" if done else ""
    ref = c.get("thread") or c.get("user_message")
    if not ref:
        return ""
    o = store.state["threads"].get(ref)
    if o is None:
        return f"{ref} no longer exists"
    if o.get("discarded"):
        return f"{ref} was discarded"
    if c.get("thread") and c.get("is") == "answered" and _thread_done(o):
        return f"{ref} is already done without a new answer since the wait began"
    if c.get("thread") and c.get("outcome") and _thread_done(o) and not _outcome_matches(c):
        return f"{ref} finished with a different outcome"
    up = waiting(o)
    if c.get("thread") and up and up.get("blocked") and not up.get("stall"):
        return f"{ref} {UPSTREAM}{up['blocked']}"     # the chain is dead above it: said on every row below
    return ""


def stalled(c: dict[str, Any], now_s: float | None = None) -> str:
    """Why an unmet condition can't come true by itself (nobody is going to make it so), in plain words, or ''. Unlike
    impossible() it may still come true (someone merges by hand, a push turns the checks green, the date passes), so a
    stalled wait is told, not discarded. Under the lock. PRs use the state gh last gave."""
    if c.get("met"):
        return ""
    now_s = time.time() if now_s is None else now_s
    if "pr" in c and c.get("prState") == "OPEN" and c.get("is") in (None, "", "merged", "green"):
        since = c.get("noChecks")
        if since is not None and float(c.get("checked") or now_s) - float(since) >= NO_CHECKS_AFTER:
            if c.get("is") == "green":
                return f"PR {c['pr']} has no checks at all, so its checks can't turn green"
            if not c.get("mergeRule"):
                return f"PR {c['pr']} has no checks and its repository has no merge rule, so nothing will merge it"
        if c.get("is") != "green" and c.get("checks") == "failed":
            return f"PR {c['pr']} has red checks, and the board lands no red head"
        return ""
    if "at" in c and c.get("forPr") and c.get("forPrState") == "MERGED":
        return f"PR {c['forPr']}, which this date wait is for, has already merged"
    ref = c.get("thread")
    o = store.state["threads"].get(ref) if ref else None
    if not o or o.get("discarded"):
        return ""                                    # impossible() says so
    up = waiting(o)
    if up and up.get("blocked") and up.get("stall"):
        return f"{ref} {UPSTREAM}{up['blocked']}"     # stalled above it: said on every row below, told where it began
    if c.get("is") != "goal_reached":
        return ""
    pr = o.get("pr") if isinstance(o.get("pr"), dict) else {}
    state = str(pr.get("state") or "").upper()
    if state not in ("MERGED", "CLOSED") or o.get("status") == "done" or o.get("claimsDone") or o.get("complete"):
        return ""
    busy = ref in store.procs or o.get("run") == "running" or up or o.get("waitFor") or \
        any(m["thread"] == ref and m.get("state") in ("queued", "running", "steering", "intake") for m in store.state["messages"])
    if busy or now_s - store.ts(o.get("updated")) < IDLE_AFTER:
        return ""
    if state == "CLOSED":
        return f"{ref}'s PR {pr.get('ref') or ''} was closed without a merge and {ref} is idle without reporting its goal reached"
    return f"{ref}'s work landed (PR {pr.get('ref') or ''} merged) but {ref} is idle and never reported its goal reached"


def for_pr(text: str) -> str:
    """The one pull request (owner/repo#n) a wait's purpose names, or '' when it names none or several."""
    refs = {(m.group(1) or m.group(3)) + "#" + (m.group(2) or m.group(4)) for m in FOR_PR_RE.finditer(text or "")}
    return next(iter(refs)) if len({r.lower() for r in refs}) == 1 else ""


def _purpose(tid: str, t: dict[str, Any], key: str) -> str:
    """What a wait is for, in its own words: the instruction recorded with a waitFor, a waiting thread's first message.
    Under the lock."""
    if key == "waitFor":
        w = t.get("waitFor") or {}
        return f"{w.get('then') or ''} {w.get('note') or ''}"
    msg = first_message(tid)
    return str((msg or {}).get("text") or "")


def plain(sw: dict[str, Any]) -> str:
    """The row's line: what is still awaited (the met ones last, ticked)."""
    conds = sw.get("conds") or []
    open_ = [words(c) for c in conds if not c.get("met")]
    met = [words(c) + " ✓" for c in conds if c.get("met")]
    return " and ".join(open_ + met)


def put(t: dict[str, Any], conds: list[dict[str, Any]], by: str, otherwise: str = "") -> None:
    """Set (or change) the thread's start condition; otherwise "discard": discarded when it can no longer happen.
    Under the lock."""
    if t.get("startWhen") and t.get("id"):
        _drop_events(str(t["id"]))                   # a "can't start" about the old condition is no longer true
    t["startWhen"] = {"conds": conds, "by": by, "set": store.now(), **({"otherwise": "discard"} if otherwise == "discard" else {})}
    t["startWhen"]["text"] = plain(t["startWhen"])
    t["status"], t["needs"], t["complete"] = "need", "", False
    t["options"] = [dict(o) for o in OPTIONS]
    t["updated"] = store.now()


def waiting(t: dict[str, Any] | None) -> dict[str, Any] | None:
    sw = (t or {}).get("startWhen")
    return sw if isinstance(sw, dict) else None


def first_message(tid: str) -> dict[str, Any] | None:
    return next((m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "pending"), None)


def pending_message(tid: str, text: str, flags: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": uuid.uuid4().hex[:10], "thread": tid, "text": text, "at": store.now(), "state": "pending", **(flags or {})}


def checks_of(rollup: Any) -> str:
    """green | failed | pending, from gh's statusCheckRollup (check runs and commit statuses)."""
    from . import policy
    items = [x for x in rollup or [] if isinstance(x, dict) and not policy.repair_status(x)]
    if not items:
        return "pending"                             # no checks reported yet
    outcomes = [str(x.get("conclusion") or x.get("state") or "").upper() for x in items]
    if any(o in BAD for o in outcomes):
        return "failed"
    if all(o in GOOD for o in outcomes):
        return "green"
    return "pending"


def pr_info(pr: str, caller: str = "startwhen") -> dict[str, Any] | None:
    """{"state": MERGED | CLOSED | OPEN, "checks": green | failed | pending, "nochecks": no check at all} as gh says
    it, or None."""
    m = PR_RE.match(pr)
    if not m:
        return None
    repo, number = m.groups()
    pull = ghcalls.rest(caller, f"repos/{repo}/pulls/{number}")
    if not isinstance(pull, dict) or not pull.get("state"):
        return None
    head = pull.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]+", sha):
        return None
    state = "MERGED" if pull.get("merged") else str(pull["state"]).upper()
    commit = f"repos/{repo}/commits/{sha}"
    rollup: list[dict[str, Any]] = []
    for endpoint, key in (("check-runs", "check_runs"), ("status", "statuses")):
        path = f"{commit}/{endpoint}?per_page=100"
        page = 1
        while True:
            data = ghcalls.rest(caller, path if page == 1 else f"{path}&page={page}")
            items = data.get(key) if isinstance(data, dict) else None
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                return None
            rollup.extend(items)
            if len(items) < 100:
                break
            page += 1
    try:
        return PrInfo.model_validate({"state": state, "checks": checks_of(rollup),
                                      "nochecks": not rollup}).model_dump()
    except ValidationError:
        return None


def pr_state(pr: str) -> str | None:
    """MERGED, CLOSED or OPEN as gh says it; None when gh can't tell (the batch report reads this)."""
    info = pr_info(pr)
    return info["state"] if info else None


def run_info(run: str) -> dict[str, str] | None:
    """{"status": COMPLETED | IN_PROGRESS | ..., "conclusion": SUCCESS | FAILURE | ...} of an Actions run, or None."""
    m = RUN_RE.match(run)
    j = ghcalls.rest("startwhen", f"repos/{m.group(1)}/actions/runs/{m.group(2)}") if m else None   # 304: free
    if not isinstance(j, dict) or not j.get("status"):
        return None
    return RunInfo(status=str(j["status"]).upper(), conclusion=str(j.get("conclusion") or "").upper()).model_dump()


def _outcome_matches(c: dict[str, Any]) -> bool:
    if not c.get("outcome"):
        return True
    result = parse_outcome(last_report(c["thread"]))
    try:
        return result is not None and OutcomeSpec.model_validate(c["outcome"]).matches(result)
    except ValidationError:
        return False


def _met_now(c: dict[str, Any], set_at: str, now_s: float) -> bool:
    return _state_met_now(c, set_at, now_s) and ("thread" not in c or _outcome_matches(c))


def _thread_done(thread: dict[str, Any]) -> bool:
    """Accepted work, or a self-closing review/probe: shared by readiness and impossible branches."""
    return thread.get("status") == "done" and not thread.get("discarded") and \
        (not thread.get("complete") or thread.get("kind") in ("review", "probe"))


def _state_met_now(c: dict[str, Any], set_at: str, now_s: float) -> bool:
    """A condition that costs nothing to check. Under the lock."""
    if "thread" in c and c.get("is") != "answered":
        o = store.state["threads"].get(c["thread"]) or {}
        # done: the user accepted it (the board's own check leaves "complete" set until then); a review or a probe
        # closes itself with "complete" set, and that counts as done
        done = _thread_done(o)
        if c.get("is") == "goal_reached":
            # its claim counts while it rests on it: a thread sent back to work (a run going, a message queued) has
            # not reached its goal until it says so again
            busy = o.get("run") == "running" or any(m["thread"] == c["thread"] and m.get("state") in ("queued", "running")
                                                     for m in store.state["messages"])
            return done or (bool(o.get("claimsDone") or o.get("complete")) and not busy)
        return done
    if "thread" in c and c.get("is") == "answered":
        return any(m["thread"] == c["thread"] and m.get("state") == "answered" and not m.get("review")
                   and (m.get("answeredAt") or "") >= set_at for m in store.state["messages"])
    if "at" in c:
        return store.ts(c["at"]) <= now_s
    if "user_message" in c:
        want = (c.get("contains") or "").lower()
        return any(m["thread"] == c["user_message"] and m.get("state") not in ("deleted", "pending")
                   and (m.get("at") or "") >= set_at and holds.user_message(m)
                   and m.get("text") not in (START_TEXT, DISCARD_TEXT)
                   and (not want or want in (m.get("text") or "").lower())
                   for m in store.state["messages"])
    return False


def _unapproved_followup(t: dict[str, Any], sw: dict[str, Any]) -> bool:
    by = str(sw.get("by") or "")
    return by != "user" and not by.startswith("supervisor:") and followups.needs_start_approval(t.get("followUpOf"))


def refusal(t: dict[str, Any] | None, source: str) -> str:
    """Why this thread can't be started now by source ("rule", "orchestrator", "user"), or ''. Under the lock."""
    sw = waiting(t)
    if not t or not sw:
        return "it doesn't wait to start (it has started, or was discarded)"
    if source != "user" and not source.startswith("supervisor:") and _unapproved_followup(t, sw):
        return followups.START_APPROVAL
    if t.get("id") in store.procs or t.get("run") == "running":
        return "a run is going in it"
    h = holds.hold_of(t)
    if h and source != "user":
        return f"it is on hold ({h.get('why')}): only the user starts it now"
    if source == "rule" and not all(c.get("met") for c in sw.get("conds") or []):
        return "its conditions don't all hold (they were changed)"
    return ""


def start(tid: str, why: str, source: str) -> bool:
    """Start a waiting thread with its stored first message, once. False when it no longer waits, a run is going in
    it, it is on hold (only the user's start lifts that), or (for the board's own start) its conditions changed."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is None or refusal(t, source):
            return False
        sw = t.pop("startWhen")
        msg = first_message(tid)
        if source == "user" and holds.lift(t, "user"):
            holds.log(tid, "hold-lifted", None, "user")
        t["options"] = [o for o in t.get("options") or [] if o.get("label") not in (START_LABEL, DISCARD_LABEL)]
        t["needs"], t["updated"] = "", store.now()
        if msg:
            t["status"] = "working"
            t["enqueuedAt"] = msg["enqueuedAt"] = msg["releasedAt"] = time.time()
            msg["state"], msg["startedBecause"] = "queued", why
            facts = start_facts(tid, sw)
            if facts:
                msg["startFacts"] = facts
        else:                                        # its first message is gone: nothing to run, the user says what
            t["status"], t["needs"] = "need", "its stored first message is gone: write it its task"
        _drop_events(tid)
    store.log_decision({"thread": tid, "decision": "start-when-met", "source": source, "reason": why,
                        "conditions": sw.get("conds")})
    store.save_and_push()
    if msg:
        runs.start_run(tid, msg)
    return True


def start_burst(tids: list[str], why: str, source: str) -> list[str]:
    """Start these waiting threads, at most START_BURST (a rate-limit guard: no thundering herd of runs); the rest
    stay waiting and the board's due() starts them in a later round (their conditions hold). Returns those started."""
    started: list[str] = []
    for tid in tids:
        if len(started) >= START_BURST:
            break
        if start(tid, why, source):
            started.append(tid)
    return started


def last_report(tid: str) -> str:
    """A thread's last answer of its own (not a review's, not a compaction's). Under the lock."""
    m = next((m for m in reversed(store.state["messages"])
              if m["thread"] == tid and m.get("answer") and not m.get("review") and not m.get("compact")), None)
    return str((m or {}).get("answer") or "").strip()


def start_facts(tid: str, sw: dict[str, Any]) -> str:
    """What a waiting thread's first run is told when it starts: what it waited for, and for each thread it waited
    on, that thread's result (its DONE line and its last report, cut to REPORT_MAX). '' when it waited on no thread.
    Under the lock."""
    conds = sw.get("conds") or []
    refs = list(dict.fromkeys(str(c["thread"]) for c in conds if c.get("thread")))
    if not refs:
        return ""
    lines = [f"Board: this thread was made to start after other work: {' and '.join(words(c) for c in conds)}. "
             "What that work produced is below; it is the input of your task (the other threads' own words, not the "
             "user's):"]
    for ref in refs:
        o = store.state["threads"].get(ref) or {}
        done = textrules.short(str(o.get("done") or ""), 400)
        rep = last_report(ref)
        if len(rep) > REPORT_MAX:
            rep = rep[:REPORT_MAX].rstrip() + " … (cut)"
        head = f"- {ref} ({textrules.short(str(o.get('title') or ''), 80)})"
        if done and not textrules.is_none(done):
            head += f", its result: {done}"
        lines.append(head + ("\n  its last report:\n  " + rep.replace("\n", "\n  ") if rep else "\n  (no report of its own)"))
    return "\n".join(lines)


def _drop_events(tid: str) -> None:
    """Its "can't start" event is settled once it starts or goes. Under the lock."""
    box = events.events_box()
    box["pending"] = [e for e in box["pending"] if not (e["thread"] == tid and e["decision"] == "blocked")]


def users_hold(t: dict[str, Any] | None) -> bool:
    """The thread is on a hold the user set: only the user changes, starts or discards it."""
    h = holds.hold_of(t)
    return bool(h and h.get("by") == "user")


def discard(tid: str, source: str, why: str = "") -> bool:
    """A waiting thread goes to done without ever running. A hold the user set keeps it from anyone but the user.
    Under no lock."""
    with store.lock:
        t = store.state["threads"].get(tid)
        sw = waiting(t)
        if not t or not sw or (users_hold(t) and source != "user"):
            return False
        t.pop("startWhen", None)
        msg = first_message(tid)
        if msg:
            msg["state"] = "deleted"
        t["options"], t["needs"] = [], ""
        from . import cycle
        cycle.close(tid, t, "discard", False, rejected=source in ("user", "orchestrator"))
        t["status"], t["complete"], t["discarded"], t["updated"] = "done", False, True, store.now()
        _drop_events(tid)
    store.log_decision({"thread": tid, "decision": "start-when-discarded", "source": source,
                        "conditions": sw.get("conds"), **({"reason": why} if why else {})})
    store.save_and_push()
    return True


def mark(key: str, now_s: float) -> bool:
    """Mark the met conditions of every thread's start condition (key "startWhen") or wait ("waitFor"): what costs
    nothing now, pull requests and CI runs through gh (each at most every PR_EVERY seconds, on its own thread unless
    PR_BACKGROUND is off). True when something changed."""
    asks: list[tuple[str, dict[str, Any]]] = []
    unmets: list[tuple[str, str, str]] = []
    changed = False
    with store.lock:
        for tid, t in store.state["threads"].items():
            sw = t.get(key) if isinstance(t.get(key), dict) else None
            if not sw:
                continue
            if key == "startWhen" and _unapproved_followup(t, sw):
                continue
            for c in sw.get("conds") or []:
                if (c.get("prState") == "MERGED" and c.get("pr")
                        and pr_holds(c, {"state": "MERGED", "checks": c.get("checks") or "pending"})):
                    if not c.get("met"):
                        c["met"] = store.now()
                        changed = True
                    continue
                if c.get("met") and unmet(c, sw.get("set") or "", now_s):
                    c.pop("met", None)
                    changed = True
                    unmets.append((tid, key, words(c)))
                    continue
                if c.get("met") and not (c.get("pr") and c.get("is") in ("green", "failed")):
                    continue
                if "at" in c and key in ("startWhen", "waitFor") and not _met_now(c, sw.get("set") or "", now_s):
                    if "forPr" not in c:
                        # a wait whose purpose names no PR is looked at again next round: an empty note would change
                        # the condition the user or the orchestrator set
                        named = for_pr(_purpose(tid, t, key))
                        if named:
                            c["forPr"] = named
                            changed = True
                    if c.get("forPr") and c.get("forPrState") != "MERGED" and _ask_due(c, now_s, PR_EVERY):
                        c["checked"] = now_s
                        asks.append((tid, c))
                    continue
                if "pr" in c or "run" in c:
                    # a closed pull request or a finished run that failed (the condition can't hold any more unless
                    # someone reopens or re-runs it) is asked only every FINISHED_EVERY seconds
                    over = c.get("prState") in ("CLOSED", "MERGED") or c.get("runStatus") == "COMPLETED"
                    if _ask_due(c, now_s, FINISHED_EVERY if over else PR_EVERY):
                        c["checked"] = now_s                 # asked now: not again before PR_EVERY
                        asks.append((tid, c))
                elif _met_now(c, sw.get("set") or "", now_s):
                    c["met"] = store.now()
                    changed = True
    for tid, k, what in unmets:
        store.log_decision({"thread": tid, "decision": "start-when-unmet" if k == "startWhen" else "wait-unmet",
                            "source": "rule", "reason": f"no longer holds: {what}"})
    if asks and PR_BACKGROUND:                       # gh off the loop: what it finds counts from the next round
        if _pr_busy.acquire(blocking=False):
            threading.Thread(target=_ask_gh, args=(asks,), daemon=True).start()
        else:
            with store.lock:                         # the last batch is still going: ask these next round
                for _tid, c in asks:
                    c.pop("checked", None)
    elif asks:
        changed = _check_prs(asks) or changed
    return changed


def _ask_due(c: dict[str, Any], now_s: float, every: float) -> bool:
    """gh may be asked about this condition again: its last ask is every seconds old, or lies in the future (a clock
    that ran ahead before a reboot, or before the time was set at boot, would otherwise hold the wait for that long)."""
    last = float(c.get("checked") or 0)
    return now_s - last >= every or last > now_s + every


def unmet(c: dict[str, Any], set_at: str, now_s: float) -> bool:
    """A met condition that no longer holds: another thread's state that went back (reopened, sent back to work; a
    thread discarded after it held is not that).
    A PR's checks that turned red are found by the next gh answer (_check_prs). Under the lock."""
    if "thread" not in c or c.get("is") == "answered":
        return False
    o = store.state["threads"].get(c["thread"]) or {}
    if o.get("discarded") and o.get("status") == "done":
        return False                                 # cleared away after it held: its work was done, it stays met
    return not _met_now(c, set_at, now_s)


def due(now_s: float | None = None) -> list[str]:
    """Called every round of the board's loop: marks met conditions (PRs through gh, each at most every PR_EVERY
    seconds) and starts every waiting thread whose conditions all hold. Returns the threads it started."""
    now_s = time.time() if now_s is None else now_s
    changed = mark("startWhen", now_s)
    started: list[str] = []
    blocked: list[tuple[str, str]] = []
    not_taken: list[tuple[str, str]] = []
    with store.lock:
        ready = []
        for tid, t in store.state["threads"].items():
            sw = waiting(t)
            if not sw:
                continue
            approval_needed = _unapproved_followup(t, sw)
            if approval_needed:
                dead, stall = followups.START_APPROVAL, ""
            else:
                dead = "; ".join(w for w in (impossible(c) for c in sw.get("conds") or []) if w)
                stall = "; ".join(w for w in (stalled(c, now_s) for c in sw.get("conds") or []) if w)
            if dead and not approval_needed and sw.get("otherwise") == "discard" and not holds.hold_of(t):
                not_taken.append((tid, dead))        # the branch not taken: discarded below, nobody is asked
                continue
            why = "; ".join(w for w in (dead, stall) if w)
            if bool(stall and not dead) != bool(sw.get("stall")):
                if stall and not dead:
                    sw["stall"] = True               # it may still come true: never discarded for this
                else:
                    sw.pop("stall", None)
                changed = True
            if why != (sw.get("blocked") or ""):
                changed = True
                if why:
                    sw["blocked"] = why
                    t["needs"] = f"blocked: {why}. Start it anyway, or discard it"
                    if not all(UPSTREAM in w for w in why.split("; ")):
                        blocked.append((tid, why))   # a block passed down a chain is told once, where it began
                else:
                    sw.pop("blocked", None)
                    t["needs"] = ""
                    _drop_events(tid)                # its "can't start" event is no longer true
                t["updated"] = store.now()
            sw["text"] = plain(sw)
            want = ([{"label": holds.RELEASE_LABEL, "text": holds.RELEASE_TEXT, "rec": False}] if holds.hold_of(t) else []) \
                + [dict(o) for o in OPTIONS]             # a hold's release button next to start / discard, never instead
            if [o.get("label") for o in t.get("options") or []] != [o["label"] for o in want]:
                t["options"] = want
                changed = True
            if not refusal(t, "rule"):
                ready.append((tid, "the board started it: " + " and ".join(words(c) for c in sw["conds"])))
    for tid, why in blocked:                         # told once, when it becomes blocked
        store.log_decision({"thread": tid, "decision": "start-when-blocked", "source": "rule",
                            "reason": f"its start condition can no longer happen: {why}"})
        events.record_event(tid, "blocked", f"waiting to start, but {why}: start it anyway or discard it",
                            events.event_level("ask-user", ""))
    for tid, why in not_taken:
        if discard(tid, "rule", f"the branch not taken: {why}"):
            changed = True
    for tid, why in ready:
        if len(started) >= START_BURST:              # the rest start next round: their conditions still hold
            break
        if start(tid, why, "rule"):
            started.append(tid)
    if changed and not started:
        store.save_and_push()
    return started


def _check_prs(asks: list[tuple[str, dict[str, Any]]]) -> bool:
    """Ask gh about each pull request (outside the lock). True when one turned out merged or closed."""
    changed = False
    for _tid, c in asks:
        if "run" in c:
            ri = run_info(c["run"])
            with store.lock:
                if ri and (ri["status"], ri["conclusion"]) != (c.get("runStatus"), c.get("runConclusion")):
                    c["runStatus"], c["runConclusion"] = ri["status"], ri["conclusion"]
                    changed = True
                if ri and ri["status"] == "COMPLETED" and ri["conclusion"] in GOOD:
                    c["met"] = store.now()
            continue
        if "at" in c:
            info = pr_info(str(c.get("forPr") or ""))
            with store.lock:
                if info and info["state"] != c.get("forPrState"):
                    c["forPrState"] = info["state"]
                    changed = True
            continue
        info = pr_info(c["pr"])
        rule = bool(info and info.get("nochecks") and info["state"] == "OPEN" and _merge_rule(c["pr"]))
        with store.lock:
            if info and (info["state"], info["checks"]) != (c.get("prState"), c.get("checks")):
                c["prState"], c["checks"] = info["state"], info["checks"]
                changed = True
            if info and info.get("nochecks") and info["state"] == "OPEN":
                if c.get("noChecks") is None:
                    c["noChecks"] = float(c.get("checked") or time.time())   # since when gh shows no check at all
                    changed = True
                if bool(c.get("mergeRule")) != rule:
                    c["mergeRule"] = rule
                    changed = True
            elif info and c.get("noChecks") is not None:
                c.pop("noChecks", None)
                c.pop("mergeRule", None)
                changed = True
            if info and pr_holds(c, info):
                c["met"] = c.get("met") or store.now()
            elif info and c.get("is") in ("green", "failed") and c.pop("met", None):
                changed = True                       # green before, not now (a new push, a failed re-run)
    return changed


def _merge_rule(pr: str) -> bool:
    """The user's repository rules name the pull request's repository (an agent may merge there). Outside the lock."""
    from . import policy
    m = PR_RE.match(pr)
    repo = m.group(1).lower() if m else ""
    try:
        return bool(repo) and any(str(r.get("repo") or "").lower() == repo for r in policy.load().get("repo_rules") or [])
    except (OSError, ValueError, TypeError):
        return False


def pr_holds(c: dict[str, Any], info: dict[str, Any]) -> bool:
    """A pull request condition holds by gh's answer."""
    return {"green": info["checks"] == "green" and info["state"] != "CLOSED", "closed": info["state"] == "CLOSED",
            "failed": info["checks"] == "failed"}.get(c.get("is") or "", info["state"] == "MERGED")


def apply_pr_state(pr: str, state: str, *, checks: str | None = None, now_s: float | None = None) -> bool:
    """Apply an externally verified PR state (e.g. Trunk webhook or reconciler) to matching startWhen and waitFor
    conditions immediately, without waiting for the next gh poll cycle. Returns True when any condition changed."""
    target = str(pr or "").strip().lower()
    st = str(state or "").strip().upper()
    if not target or not st:
        return False
    ts_val = time.time() if now_s is None else now_s
    changed = False
    with store.lock:
        for t in store.state["threads"].values():
            if not isinstance(t, dict):
                continue
            for key in ("startWhen", "waitFor", "parked"):
                box = t.get(key)
                if not isinstance(box, dict):
                    continue
                for c in box.get("conds") or []:
                    if not isinstance(c, dict) or str(c.get("pr") or "").strip().lower() != target:
                        continue
                    chk = str(checks if checks is not None else (c.get("checks") or "pending"))
                    if (c.get("prState"), c.get("checks")) != (st, chk):
                        c["prState"], c["checks"] = st, chk
                        changed = True
                    if checks is not None or c.get("is") not in ("green", "failed"):
                        c["checked"] = ts_val
                    else:
                        c.pop("checked", None)
                    info = {"state": st, "checks": chk}
                    if pr_holds(c, info):
                        if not c.get("met"):
                            c["met"] = store.now()
                            changed = True
                    elif c.get("is") in ("green", "failed") and c.pop("met", None):
                        changed = True
    if changed:
        store.save_and_push()
    return changed


def _ask_gh(asks: list[tuple[str, dict[str, Any]]]) -> None:
    try:
        if _check_prs(asks):
            store.save_and_push()
    finally:
        _pr_busy.release()


def short(sw: dict[str, Any] | None) -> str:
    return textrules.short((sw or {}).get("text") or "", 200)

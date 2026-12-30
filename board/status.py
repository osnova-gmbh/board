"""Where a thread stands: whether a message is still its latest turn, moving it to "needs you", its original task,
its fallback buttons."""
import re
import time
from typing import Any, cast
from . import brakes, holds, store, textrules
from .db import occurrence_time as lifecycle_timestamp
from .shapes import Thread, Message, Option

def read_only_probe(t: Thread) -> bool:
    return t.get("kind") == "probe" and not t.get("probeScratch")


LATER_TURN = ("queued", "running", "answered", "stopped", "failed")

# what a thread's row says while the orchestrator decides its finished run: the thread is working, it asks nothing
DECIDING_NOTE = "the orchestrator is deciding this…"


def deciding(t: Thread) -> bool:
    """The orchestrator is deciding this thread (or its row still says so): it is working, never a question for the
    user, and it never counts as "needs you"."""
    return bool(t.get("deciding")) or (t.get("needs") or "") == DECIDING_NOTE


def own_answer(m: Message | None) -> bool:
    """A finished run of the thread's own: answered, with an answer, and not a review's verdict. A waiting thread is
    decided again only from such a latest message (decisions.waiting_threads)."""
    return m is not None and m.get("state") == "answered" and bool(m.get("answer")) and not m.get("review")


ASKS_USER_KINDS = ("ask-user", "pause")
_UNSET: Any = object()


def question_key(t: Thread) -> str:
    """Names the question a thread asks the user (the decision that put it, and its run): what stays the same while
    the board keeps it, and changes when the thread asks again."""
    raw = t.get("lastDecision")
    ld: dict[str, Any] = raw if isinstance(raw, dict) else {}
    return f"{ld.get('at') or ''}|{ld.get('run') or ''}|{'worktree' if t.get('localWorktreePending') else ''}"


def asks_user(tid: str, t: Thread | None = None, *, last_msg: Any = _UNSET) -> bool:
    """The thread's open question is the user's: its last decision put a question (or a pause) to them, nothing has run,
    been queued or been written in it since, and its row still shows that question. Nothing may re-run, re-decide or
    nudge such a thread until the user writes or clicks (a new message in it ends this). The thread a decision is still
    being made for, one with a run going or a message queued is not asking. Called under the lock."""
    t = t if t is not None else store.state["threads"].get(tid)
    if not t or tid == "ORCH" or t.get("status") == "done" or t.get("deciding") or tid in store.procs or t.get("run") == "running":
        return False
    if t.get("localWorktreePending"):
        return True
    ld = t.get("lastDecision") or {}
    if not isinstance(ld, dict) or not (ld.get("kind") in ASKS_USER_KINDS or (ld.get("kind") == "park" and ld.get("words") == "asks you")):
        return False
    needs = (t.get("needs") or "").strip()
    if textrules.is_none(needs) or needs == DECIDING_NOTE or needs.startswith("the board restarted while"):
        return False
    if last_msg is _UNSET:
        last = next((m for m in reversed(store.state["messages"]) if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"
                     and not m.get("review") and not m.get("reviewThread")), None)
    else:
        last = last_msg
    if last is None:
        return True
    if last.get("state") in ("queued", "running", "steering", "pending", "intake"):
        return False
    # the decision came after the last turn ended: no run, answer or user message is newer than the question
    if ld.get("run") and ld["run"] != last.get("id"):
        return False                                 # the question was about an earlier run: this answer is new
    turn = last.get("answeredAt") or last.get("at") or ""
    return store.ts(ld.get("at")) >= store.ts(turn)


def is_latest(tid: str, msg: Message) -> bool:
    """msg is still the thread's latest turn: no other run is going and nothing newer was sent to the thread (a review
    runs in a thread of its own and doesn't count). Called under the lock."""
    if tid in store.procs:
        return False
    seen = False
    for m in store.state["messages"]:
        if m is msg or (msg.get("id") and m.get("id") == msg.get("id")):
            seen = True
        elif seen and m["thread"] == tid and not m.get("review") and m.get("state") in LATER_TURN:
            return False
    return True


def waiting_review(t: Thread) -> bool:
    """The thread waits for a review that is still going. A review thread that is gone, handed back or closed (the
    user stopped it, or moved it to done) no longer holds it: the mark is dropped. Under the lock."""
    if review_going(t):
        return True
    if t.get("waitingReview"):
        t.pop("waitingReview", None)
    return False


def review_going(t: Thread) -> bool:
    """waiting_review without its tidying: the thread's review is still going. It changes nothing. Under the lock."""
    rid = str(t.get("waitingReview") or "")
    rv = store.state["threads"].get(rid) if rid else None
    return bool(rv and rv.get("kind") == "review" and not rv.get("reviewDone") and rv.get("status") != "done")


BUSY_STATES = ("queued", "running", "steering", "pending", "intake")


def bulk_acceptable(tid: str, t: Thread | None, msgs: list[Any], open_cards: set[str], tab: str) -> bool:
    """The Needs-you bulk "accept" (POST /api/accept-done) closes this thread now: a finished work thread in "needs
    you" with nothing running, queued, summarizing or being decided, no permission card open, no hold or wait, and no
    question of its own put to the user. A review or probe thread closes only by its own accept. The page counts the
    threads marked so (acceptable), so the number on the button is what a click closes.
    msgs: messages holding all of the thread's own (those of other threads are skipped); open_cards: the threads with a
    card waiting or being decided; tab: the thread's board_tab. Changes nothing. Called under the lock."""
    from . import delivery, startwhen       # late: both import modules that import this one
    if (not t or tid == "ORCH" or t.get("kind") in ("review", "probe") or t.get("status") != "need"
            or not t.get("complete") or tab != "need" or tid in open_cards or tid in store.procs
            or t.get("run") == "running" or deciding(t) or t.get("held") or t.get("hold") or t.get("waitFor")):
        return False
    own = [m for m in msgs if isinstance(m, dict) and m.get("thread") == tid]
    if any(m.get("state") in BUSY_STATES or m.get("summarizing") for m in own):
        return False
    if startwhen.waiting(t) or review_going(t):
        return False
    last = next((m for m in reversed(own)
                 if m.get("state") != "deleted" and not m.get("review") and not m.get("reviewThread")), None)
    if asks_user(tid, t, last_msg=last):
        return False
    return not delivery.pending(tid, own)


def show_need(tid: str, t: Thread, msg: Message, check_latest: bool = True) -> bool:
    """Put the thread in "needs you" for msg's answer. Nothing changes when a newer turn has started (a late decision or
    summary for an older answer); while the answer's summary is still being written the thread stays "working" and
    moves to "needs you" when it lands (summary_landed). Called under the lock."""
    if check_latest and not is_latest(tid, msg):
        return False
    rv = store.state["threads"].get(str(t.get("waitingReview") or ""))
    if rv and not rv.get("reviewDone") and t.get("complete"):
        t["status"] = "working"          # "accept as done" waits for its own review's verdict, which comes back here
        return True
    if msg.get("summarizing"):
        t["status"], t["needAfterSummary"] = "working", msg.get("id")
    else:
        t["status"] = "need"
        t.pop("needAfterSummary", None)
    return True


def park_ask(note: str) -> str:
    """The line a parked thread shows the user in "needs you": what is still open, and the two ways on."""
    what = textrules.short(" ".join(str(note or "").split()), 220).rstrip(" .") or "its last report still lists something open"
    return f"Not finished: {what}. Start it with a button, or move it to done if that is enough."


def recovery_options(note: str = "", existing: list[dict[str, Any]] | None = None, *, rec: bool = False) -> list[dict[str, Any]]:
    """Action buttons for a blocked or exhausted thread surfaced in "needs you": continue, retry, plus non-close own steps."""
    what = textrules.short(" ".join(str(note or "").split()), 200).rstrip(" .")
    detail = f" ({what})" if what else ""
    opts: list[dict[str, Any]] = [
        {"label": "continue", "rec": bool(rec),
         "text": f"Continue where this thread stopped{detail}. Finish what is left, verify it works, and report."},
        {"label": "retry", "rec": False,
         "text": f"Retry the blocked step{detail}, check the result end-to-end, and report."},
    ]
    seen = {"continue", "retry"}
    for o in existing or []:
        if not isinstance(o, dict) or _closes_only(o):
            continue
        label = str(o.get("label") or "").strip()
        if label and label.lower() not in seen and o.get("text"):
            seen.add(label.lower())
            opts.append(dict(o, rec=False))
    return opts[:4]


def is_continue_brake(t: dict[str, Any]) -> bool:
    """True when the thread is resting on the automatic continue-streak brake (e.g. 10 continues in a row)."""
    lim = t.get("limit")
    return isinstance(lim, dict) and lim.get("rest") == "brake" and brakes.is_continue_brake(lim.get("why"))


def is_outside_limit(t: dict[str, Any]) -> bool:
    """True when the thread is blocked on an external usage/quota limit rather than an internal board rest."""
    lim = t.get("limit")
    return isinstance(lim, dict) and not lim.get("rest")


def park(tid: str, t: Thread, msg: Message, note: str = "", check_latest: bool = True,
         ground: dict[str, str] | None = None, ask: bool = True) -> bool:
    """Not finished, and the board cannot take it further on its own. Persist status=need and a parked
    mark; idle parked threads without a legitimate active wait surface in "needs you" unless snoozed.
    ask controls the explanatory text and buttons. No "accept as done"; its buttons stay, none recommended;
    the next run takes the mark off. The ground says why it stopped: on whom ("you": their own words or their no
    on a card; "outside": something outside the thread; "report": only its agent's report still lists something)
    and the reason in plain words. Nothing changes when a newer turn has started. Called under the lock."""
    if not show_need(tid, t, msg, check_latest):
        return False
    if ground and ground.get("on") == "outside":
        ask = False          # waiting on something outside the board is nobody's question: its row says what it waits on
    t["complete"] = False
    t["needs"] = park_ask(note) if ask else ""
    t["parked"] = {"note": textrules.short(note, 240), "at": store.now()}
    if ground and ground.get("on"):
        t["parked"].update(on=ground["on"], why=textrules.short(ground.get("why"), 240))
    # a button that only closes the thread contradicts "not finished"; and when no button is left, the line's "start
    # it with a button" needs one (9 Dec: T04 put Core's repin out of its own scope and offered only "Close thread")
    opts = [o for o in t.get("options") or [] if isinstance(o, dict) and not _closes_only(o)]
    if ask and not opts:
        opts = [{"label": "finish what's left", "text": f"Finish what is still open: {textrules.short(note, 220).rstrip(' .')}. "
                 "Do every step you can yourself, and ask me only for a step only I can decide."}]
    elif not opts and ground and ground.get("on") == "outside":
        opts = recovery_options(note or ground.get("why") or "", rec=False)
    for o in opts:
        o["rec"] = False
    t["options"] = opts
    return True


# a button whose label only closes the thread ("Accept as done", "Close thread", "Move to done"); static/board.js
# keeps the same list in closeOpt
CLOSE_LABEL = re.compile(r"(?i)^(accept( it| this( thread)?| the thread)? as (done|complete[d]?|finished)|close( it| this( thread)?"
                         r"| the thread| thread)|move( it| this( thread)?| the thread)? to done|mark( it| this( thread)?"
                         r"| the thread)?( as)? (done|complete[d]?)|done)$")


def close_label(o: dict) -> bool:
    """The option's label means closing the thread: next to the board's own "accept as done" it is the same click."""
    label = re.sub(r"[\s.!]+$", "", " ".join(str(o.get("label") or "").split()))
    return bool(CLOSE_LABEL.match(label))


def _closes_only(o: dict) -> bool:
    text = str(o.get("text") or "").strip()      # "Accept as done, then deploy" asks the deploy too: no close button
    return close_label(o) or (bool(textrules.CLOSE_ONLY.match(text)) and textrules.close_only(text))


def without_close(opts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A complete thread's buttons without the ones that only close it: the board draws its own "accept as done"."""
    return [o for o in opts if not (isinstance(o, dict) and close_label(o))]


_STALE_COMPLETE_LABELS = frozenset({
    "continue",
    "retry",
    "continue with left",
    "continue here",
    "where are you?",
    "where did you stop?",
    "finish what's left",
})


def strip_stale_complete_options(opts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Drop stale continue/retry/recovery/close buttons when a thread is ready to accept as complete."""
    cleaned: list[dict[str, Any]] = []
    for o in opts or []:
        if not isinstance(o, dict):
            continue
        label = " ".join(str(o.get("label") or "").split()).strip().lower()
        if not label or label in _STALE_COMPLETE_LABELS or close_label(o):
            continue
        cleaned.append(dict(o, rec=False))
    return cleaned


_PR_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
_PR_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$", re.I)


def bind_pr(
    t: Thread | dict[str, Any] | None,
    repo: str,
    pr: int,
    *,
    branch: str = "",
    head: str = "",
    state: str = "",
    merge_commit: str = "",
    merged_at: str = "",
    url: str = "",
    verified: bool = False,
    pr_times: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Bind or update canonical PR metadata on t['pr'] without downgrading verified or MERGED state.

    Unverified text-extracted PR references keep verified=False and never populate branch/headRefName
    so continuity._pr_branch() stays fail-closed for branch ownership. Call under store.lock.
    """
    if not isinstance(t, dict):
        return None
    repo_norm = str(repo or "").strip().lower()
    if not _PR_REPO_RE.fullmatch(repo_norm):
        return None
    try:
        pr_num = int(pr)
    except (TypeError, ValueError):
        return None
    if pr_num <= 0:
        return None

    ref = f"{repo_norm}#{pr_num}"
    # A cached, measured exclusion may be used under store.lock; no GitHub or
    # git I/O here. An expired or missing measurement keeps the usual behavior.
    from . import pr_scope
    tid = str(t.get("id") or "")
    if tid and ref in pr_scope.cached_exclusions(tid, t):
        existing_pr = t.get("pr")
        return existing_pr if isinstance(existing_pr, dict) else None
    state_norm = str(state or "").strip().upper()
    if state_norm not in ("OPEN", "MERGED", "CLOSED"):
        state_norm = ""
    head_norm = str(head or "").strip().lower()
    if head_norm and not _PR_SHA_RE.fullmatch(head_norm):
        head_norm = ""
    mc_norm = str(merge_commit or "").strip().lower()
    if mc_norm and not _PR_SHA_RE.fullmatch(mc_norm):
        mc_norm = ""
    branch_norm = str(branch or "").strip().removeprefix("refs/heads/")
    url_norm = str(url or "").strip() or f"https://github.com/{repo_norm}/pull/{pr_num}"
    now_iso = store.now()

    existing = t.get("pr") if isinstance(t.get("pr"), dict) else None
    same = bool(
        existing
        and str(existing.get("repo") or "").strip().lower() == repo_norm
        and int(existing.get("number") or existing.get("pr") or 0) == pr_num
    )
    if existing and not same:
        # Never overwrite a verified or merged PR binding with an unverified text mention.
        if not verified and (existing.get("verified") is True or str(existing.get("state") or "").upper() == "MERGED"):
            return existing
        if (state_norm == "CLOSED" and existing.get("verified") is True
                and str(existing.get("state") or "").upper() in ("OPEN", "MERGED")):
            # A closed predecessor is lifecycle evidence only; it never displaces the live binding.
            _lifecycle_pr(t, ref, "CLOSED", times=pr_times or {}, merged="", head=head_norm, observed=time.time())
            return existing
        base: dict[str, Any] = {}
    else:
        base = dict(existing) if existing else {}

    is_verified = bool(verified or (same and base.get("verified") is True))
    prev_state = str(base.get("state") or "").strip().upper() if same else ""
    if prev_state == "MERGED" and state_norm != "MERGED":
        effective_state = "MERGED"
    else:
        effective_state = state_norm or prev_state

    rec: dict[str, Any] = {
        "repo": repo_norm,
        "number": pr_num,
        "pr": pr_num,
        "ref": ref,
        "url": url_norm if (url or not base.get("url")) else str(base["url"]),
        "verified": is_verified,
        "updatedAt": now_iso,
    }
    if effective_state:
        rec["state"] = effective_state
    eff_head = head_norm or (str(base.get("head") or "") if same else "")
    if eff_head:
        rec["head"] = eff_head
    if is_verified:
        eff_branch = branch_norm or (str(base.get("headRefName") or base.get("branch") or "") if same else "")
        if eff_branch:
            rec["branch"] = eff_branch
            rec["headRefName"] = eff_branch
    eff_mc = mc_norm or (str(base.get("mergeCommit") or "") if same else "")
    if eff_mc:
        rec["mergeCommit"] = eff_mc
    eff_merged_at = str(merged_at or "").strip() or (str(base.get("mergedAt") or "") if same else "")
    if eff_merged_at:
        rec["mergedAt"] = eff_merged_at
    elif effective_state == "MERGED":
        rec["mergedAt"] = now_iso

    t["pr"] = rec
    if is_verified:
        times = pr_times or {}
        _lifecycle_pr(t, ref, effective_state, times=times, merged=merged_at, head=eff_head, observed=time.time())
    return rec


_ORCH_POINTS = {"card-answered", "continue", "discarded-on-user-words", "message-sent", "start-when-changed",
                "start-when-discarded", "start-when-met", "thread-created", "wait-set"}


def lifecycle_decision_source(entry: dict[str, Any]) -> str | None:
    source = entry.get("source")
    if source == "engine" and entry.get("id"):
        return "engine"
    if source == "orchestrator" and entry.get("decision") in _ORCH_POINTS:
        return "orchestrator"
    return None


def _lifecycle_pr(thread: dict[str, Any], ref: str, state: str, *, times: dict[str, Any], merged: Any,
                  head: str, observed: float) -> None:
    """Store verified PR evidence by identity. Poll time is kept separate from occurrence time."""
    prs = thread.setdefault("lifecyclePrs", {})
    previous = prs.get(ref, {})
    record = dict(previous) if previous else {"episodeId": thread.get("episodeId") or thread.get("id"), "origin": "verified"}
    if head:
        record["head"] = head
    if (created_at := lifecycle_timestamp(times.get("createdAt"))) is not None:
        record["createdAt"] = created_at
        start = lifecycle_timestamp(thread.get("firstStartedAt"))
        record["relationship"] = "preexisting" if start is not None and created_at < start else "linked"
    merged_at, closed_at = lifecycle_timestamp(merged), lifecycle_timestamp(times.get("closedAt"))
    revision = lifecycle_timestamp(times.get("updatedAt")) or merged_at or closed_at
    old_revision = previous.get("eventAt")
    fresh = old_revision is None or (revision is not None and revision >= old_revision)
    old_state = previous.get("state")
    confirmed_merge = state == "MERGED" and merged_at is not None
    # A verified merge is final even when its source carries no revision time.
    if state and (old_state is None or old_state == state or state == "MERGED" or (old_state != "MERGED" and fresh)):
        record["state"] = state
        if revision is not None and fresh:
            record["eventAt"] = revision
        if confirmed_merge:
            record["mergedAt"] = merged_at
        if state == "CLOSED" and closed_at is not None and fresh:
            record["closedAt"] = closed_at
            record["closedTimes"] = sorted(set(previous.get("closedTimes", [])) | {closed_at})
        elif state in ("OPEN", "MERGED"):
            record.pop("closedAt", None)
            if old_state == "CLOSED" and state == "OPEN":
                record["reopenObservedAt"] = observed
                if (reopened := lifecycle_timestamp(times.get("reopenedAt"))) is not None:
                    record["reopenedTimes"] = sorted(set(previous.get("reopenedTimes", [])) | {reopened})
    if record != previous or ref not in prs:
        record["observedAt"] = observed
        prs[ref] = record

    # The thread-level summary describes the current episode only. Earlier episodes keep
    # their PR evidence in their own lifecycle events.
    current = thread.get("episodeId") or thread.get("id")
    episode_prs = [p for p in prs.values() if p.get("episodeId", current) == current]
    dates = [p.get("createdAt") for p in episode_prs]
    if dates and all(d is not None for d in dates):
        thread["firstPrAt"], thread["lastPrAt"] = min(dates), max(dates)
    else:
        thread.pop("firstPrAt", None)
        thread.pop("lastPrAt", None)
    # A replacement takes over from an older PR. An observation without an occurrence time
    # cannot decide which of two differently dated PRs is the final one.
    latest = max(episode_prs, key=lambda p: p.get("createdAt", 0)) if len(episode_prs) == 1 or (dates and all(dates)) else None
    thread.pop("mergedAt", None)
    thread.pop("prClosedAt", None)
    thread.pop("firstMergedAt", None)
    if merged_times := [p["mergedAt"] for p in episode_prs if "mergedAt" in p]:
        thread["firstMergedAt"] = min(merged_times)
    if latest and latest.get("state") == "MERGED":
        thread["outcome"] = "merged"
        if "mergedAt" in latest:
            thread["mergedAt"] = latest["mergedAt"]
    elif thread.get("outcome") != "rejected":
        if latest and latest.get("state") == "CLOSED" and "closedAt" in latest:
            thread["prClosedAt"] = latest["closedAt"]
        thread["outcome"] = "closed" if thread.get("closedAt") or (latest and latest.get("state") == "CLOSED") else "open"


def close_lifecycle(thread: dict[str, Any], *, accepted: bool = False, rejected: bool = False) -> None:
    """Record the end of the current episode. A merged episode keeps its merge outcome."""
    at = time.time()
    thread["closedAt"] = at
    if accepted:
        thread["acceptedAt"] = at
    pr = thread.get("pr") or {}
    if thread.get("outcome") == "merged" or (not thread.get("outcome") and pr.get("verified") and pr.get("state") == "MERGED"):
        thread["outcome"] = "merged"
    else:
        thread["outcome"] = "rejected" if rejected else "closed"
        if rejected:
            thread["rejectedAt"] = at


def reopen_lifecycle(thread: dict[str, Any]) -> None:
    """Start a new episode: the previous episode's end and outcome stay in its own events."""
    thread["lifecycleReopenedAt"] = time.time()
    for field in ("acceptedAt", "closedAt", "rejectedAt", "mergedAt", "firstMergedAt", "prClosedAt", "firstPrAt", "lastPrAt"):
        thread.pop(field, None)
    thread["outcome"] = "open"


def parked_to_needs() -> list[str]:
    """At startup: threads parked before there was no "waiting" state show what is open in "needs you" now. A thread
    waiting for the usage limit to reset, or one whose open item the orchestrator has, is left alone. Under the lock."""
    moved = []
    for tid, t in store.state["threads"].items():
        p = t.get("parked")
        if (isinstance(p, dict) and not t.get("limit") and not t.get("handoff") and not t.get("waitFor")
                and p.get("on") != "outside"
                and t.get("status") == "need" and textrules.is_none(t.get("needs"))):
            t["needs"] = park_ask(p.get("note") or "")
            moved.append(tid)
    return moved


def surface_stagnant_at_start() -> list[str]:
    """At startup: ensure stagnant non-done hold, outside outage, continue-brake, and unwaited parked threads have
    status=need and actionable recovery buttons so they surface cleanly in "needs you" (unless actively snoozed).
    Under the lock."""
    surfaced: list[str] = []
    for tid, t in store.state["threads"].items():
        if (tid == "ORCH" or t.get("status") == "done" or t.get("run") == "running" or tid in store.procs
                or t.get("deciding") or t.get("kind") in ("review", "probe")):
            continue
        changed = False
        hold = holds.hold_of(t)
        if hold:
            if t.get("status") != "need":
                t["status"] = "need"
                changed = True
            if not t.get("options"):
                t["options"] = [{"label": holds.RELEASE_LABEL, "text": holds.RELEASE_TEXT, "rec": False}]
                changed = True
        elif not any(t.get(k) for k in ("held", "startWhen", "waitFor", "handoff", "waitingReview", "waitingProbe", "waitingWinVerify")) and not (
                isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") == "queued"):
            lim = t.get("limit") if isinstance(t.get("limit"), dict) else None
            parked = t.get("parked") if isinstance(t.get("parked"), dict) else None
            continue_brake = is_continue_brake(t)
            outside_limit = is_outside_limit(t)
            from . import quota          # (a park waiting for a quota reset is the board's, even once its rest mark is off)
            if continue_brake or outside_limit or (parked and not lim and not quota.waiting_for_reset(tid, t)):
                if t.get("status") != "need":
                    t["status"] = "need"
                    changed = True
                if not t.get("options"):
                    note = (str((lim or {}).get("why") or "")
                            or str((parked or {}).get("note") or "")
                            or str((parked or {}).get("why") or ""))
                    t["options"] = recovery_options(note, rec=False)
                    changed = True
        if changed:
            surfaced.append(tid)
    return surfaced


def resurface_expired_snoozes(now_s: float | None = None) -> list[str]:
    """Periodic watcher: clear expired snoozeUntil timestamps and push state so threads return to "needs you"."""
    if store.CANARY:
        return []
    cut = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now_s is None else now_s))
    resurfaced: list[str] = []
    with store.lock:
        for tid, t in store.state["threads"].items():
            if "snoozeUntil" in t and not (str(t.get("snoozeUntil") or "") > cut):
                t.pop("snoozeUntil", None)
                resurfaced.append(tid)
    if resurfaced:
        store.save_and_push()
    return resurfaced


def first_task(tid: str, whole: bool = False) -> str:
    """The thread's original task: its first message (what it was started to do), cut to a readable size; `whole`
    gives it unchanged, as an agent that takes the work over needs it (19 Dec: cloud sessions handed a thread got
    its first 3,000 characters on one line, and the evidence branch named at character 7,232 never reached them)."""
    # in a review thread the review request itself is the task; elsewhere a review run is never the task
    rv = (store.state["threads"].get(tid) or {}).get("kind") == "review"
    m = next((m for m in store.state["messages"] if isinstance(m, dict) and m.get("thread") == tid and (rv or not m.get("review"))), None)
    if not m:
        return ""
    return str(m.get("text") or "") if whole else textrules.short(str(m.get("text") or ""), 3000)


def fallback_options(t: Thread, stamp: str | None = None) -> list[Option]:
    """A waiting thread always gets buttons: its agent's own next steps, else continue / where are you."""
    stamp = stamp or time.strftime("%H:%M")
    options = t.get("options")
    own: list[dict[str, Any]] = [dict(o, rec=False) for o in (options if isinstance(options, list) else [])
                                 if isinstance(o, dict) and o.get("label") != "allow for this thread" and not o.get("review") and not o.get("batch")][:textrules.MAX_BUTTONS]
    base: list[dict[str, Any]] = [{"label": "continue with LEFT", "rec": False,
             "text": f"Do the next item from your LEFT line now, check it works, and report ({stamp})."},
            {"label": "where are you?", "rec": False,
             "text": f"Don't continue yet ({stamp}). In 3 short lines: what is finished, what is left, and what blocks you."}]
    # the plain "continue" / "where are you?" pair is a fallback: a thread with next steps of its own shows those
    out = own[:textrules.MAX_BUTTONS] if own else base
    first = next((o for o in out if not o.get("gen")), None)   # a generated button is never preselected
    if first is not None:
        first["rec"] = True
    return cast(list[Option], out)


CLOUD_BLOCKED_PREFIXES = ("Cloud launch interrupted: no session ID", "Cloud request unresolved:", "Cloud request already collected/retired")


def cloud_blocked(t: dict[str, Any]) -> bool:
    """True when submission is blocked waiting on an unresolved or already-retired remote cloud request."""
    return str(t.get("needs") or "").startswith(CLOUD_BLOCKED_PREFIXES)


def runnable_states(t: dict[str, Any]) -> tuple[str, ...]:
    """Only count queued messages when the thread can actually start one."""
    if (t.get("status") == "done" or cloud_blocked(t)
            or any(t.get(k) for k in ("startWhen", "waitFor", "hold", "held", "slotWait", "limit", "localWorktreePending",
                                      "cloudPaused"))):
        return ("running", "steering", "intake")
    return ("running", "steering", "intake", "queued")


def board_tab(t: dict[str, Any], messages: list[dict[str, Any]], permissions: list[dict[str, Any]],
              now_s: float | None = None, *, waiting_cards: set[str] | frozenset[str] | None = None) -> str:
    """Exclusive page category, mirrored by tabOf in board.js for live clock changes.

    Genuinely running or runnable work stays in working. Held or stopped non-done
    threads (hold or legacy held) live in the dedicated paused tab unless actively
    snoozed. Legitimate automatic/deferred waits (active snooze, unblocked
    startWhen, waitFor, cloud/local slotWait, active Trunk merge queue wait,
    active handoff within ORCH retry budget, waitingReview, waitingProbe,
    waitingWinVerify, and non-continue / non-outage board rests) stay in waiting.
    Stagnant/blocked limbo threads (outside outages/quota limits, continue-streak
    brakes, blocked startWhen, and unwaited parked threads) surface in need unless
    actively snoozed.
    Stored status=working alone is not evidence that any work is running.
    """
    now_s = time.time() if now_s is None else now_s
    snooze_raw = t.get("snoozeUntil")
    snoozed = bool(snooze_raw) and store.ts(snooze_raw) > now_s
    tid = t.get("id")
    has_card = (str(tid) in waiting_cards) if waiting_cards is not None else any(
        p.get("thread") == tid and p.get("state") == "waiting" for p in permissions
    )
    if has_card:
        return "waiting" if snoozed else "need"
    hold = t.get("hold") if t.get("status") != "done" else None
    summary = False
    for m in reversed(messages):
        if m.get("thread") == tid and m.get("answer") and m.get("state") != "deleted" and not m.get("compact") and not (m.get("review") and not m.get("title")):
            summary = (m.get("state") == "answered" and m.get("summary") is None and not m.get("summaryError")
                       and (not m.get("answeredAt") or now_s - store.ts(m.get("answeredAt")) <= 240))
            break
    runnable = runnable_states(t)
    if (t.get("run") == "running" or t.get("deciding") or t.get("needs") == DECIDING_NOTE or summary
            or any(m.get("thread") == tid and m.get("state") in runnable
                   and not (m.get("federationHeld") and not m.get("federationReleasedBy")) for m in messages)):
        return "working"                   # (a message from another board that waits for the owner's click is no work)
    if t.get("status") == "done":
        return "done"
    if snoozed:
        return "waiting"
    if hold or t.get("held"):
        return "paused"
    if (t.get("startWhen") or {}).get("blocked"):
        return "need"
    if (any(t.get(k) for k in ("startWhen", "waitFor", "slotWait", "handoff", "waitingReview", "waitingProbe", "waitingWinVerify"))
            or (isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") == "queued")):
        return "waiting"
    if isinstance(t.get("limit"), dict) and not is_continue_brake(t) and not is_outside_limit(t):
        return "waiting"
    if is_continue_brake(t) and store.ts(t["limit"].get("until")) > now_s:
        # the brake's rest is still running: the board goes on by itself at its end, nothing is asked of the user (the
        # owner: "needs you" lists real questions only). A brake past its end with the thread still stopped shows there
        return "waiting"
    return "need"


def _waiting_eligible(t: dict[str, Any], messages: list[dict[str, Any]], permissions: list[dict[str, Any]],
                      now_s: float | None = None) -> bool:
    tid = str(t.get("id") or "")
    if not tid or tid == "ORCH" or t.get("status") == "done" or t.get("driver") != "board":
        return False
    if t.get("localWorktreePending"):
        return False
    if t.get("cloudPaused"):
        return False            # its cloud task asked a question: only the user's written answer starts it again
    if any(p.get("thread") == tid and p.get("state") == "waiting" for p in permissions):
        return False
    return board_tab(t, messages, permissions, now_s) == "waiting"


def waiting_dependency(t: dict[str, Any], messages: list[dict[str, Any]], permissions: list[dict[str, Any]],
                       now_s: float | None = None) -> bool:
    """Thread on the Waiting tab gated by startWhen or waitFor dependencies."""
    if not _waiting_eligible(t, messages, permissions, now_s):
        return False
    return isinstance(t.get("startWhen"), dict) or isinstance(t.get("waitFor"), dict)


def waiting_held(t: dict[str, Any], messages: list[dict[str, Any]], permissions: list[dict[str, Any]],
                 now_s: float | None = None) -> bool:
    """Held thread on the Waiting tab that can resume without touching startWhen/waitFor dependencies."""
    if not _waiting_eligible(t, messages, permissions, now_s):
        return False
    if isinstance(t.get("startWhen"), dict) or isinstance(t.get("waitFor"), dict):
        return False
    return bool(t.get("held") or isinstance(t.get("hold"), dict))


def waiting_runnable(t: dict[str, Any], messages: list[dict[str, Any]], permissions: list[dict[str, Any]],
                     now_s: float | None = None) -> bool:
    """Thread on the Waiting tab that Run All can start (held, startWhen, waitFor, limit, handoff, or snoozed)."""
    if not _waiting_eligible(t, messages, permissions, now_s):
        return False
    if (t.get("held") or isinstance(t.get("hold"), dict)
            or isinstance(t.get("startWhen"), dict) or isinstance(t.get("waitFor"), dict)):
        return True
    if (t.get("waitingReview") or t.get("waitingProbe") or t.get("waitingWinVerify")
            or (isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") == "queued")):
        return False
    return True


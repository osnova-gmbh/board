"""A thread that waits on something the board can check: another thread's result, a pull request's merge or checks,
a CI run, a time. The decision engine (a park with a WAIT ON line) or the orchestrator / the user (POST
/api/threads/wait) records the condition on the thread; the thread then counts as working, its row says what it
waits for, and nobody is asked. The board checks it every round of its loop (the same conditions and checks as a
delayed start, board/startwhen.py) and wakes the thread itself, once:

  all conditions hold        "Board: what you waited for has happened: T154 reported its goal reached (DONE: ...).
                             Continue: <the instruction recorded with the wait>"
  one can no longer happen   "Board: what you waited for can no longer happen: PR o/r#414 was closed without a merge.
                             ..."  (the thread decides what now)
  one can't happen by itself  the same wake with the reason (startwhen.stalled: no checks and no merge rule, red
                             checks on a merge wait, an idle thread whose PR closed or merged, a date for a merged PR)

The wake goes through threads.enqueue as the orchestrator's instruction, so a step only the user may take (a merge
the policy keeps for them) is not sent but held for the user as one question, at the moment it can be done. A wait
ends without a wake when the user or the orchestrator writes to the thread, a new decision is made for it, or it is
cancelled. A thread on hold is not woken while held."""
from functools import partial
import re
import time
from typing import Any
from . import cloudturns, events, grants, holds, policy, startwhen, status, store, textrules, threads

WAKE_KIND = "continue"
PHRASE = re.compile(
    r"(?ix)^\s*(?:"
    r"(?P<tid>T\d+)\s+(?P<tis>done|accepted|goal(?:\s+reached)?|finished|answered|answers|replied|reports)"
    r"|PR\s+(?P<pr>[\w.-]+/[\w.-]+\#\d+)(?:\s+(?:is\s+)?(?P<pis>merged|green|checks\s+green|passes))?"
    r"|(?:CI\s+)?run\s+(?P<run>\S+)"
    r"|at\s+(?P<at>.+)"
    r")\s*$")


CHECKS_OF = r"(?:CI|checks?|pipelines?|workflows?|builds?|actions?\s+runs?|test\s+runs?)"
POLL_ASK = re.compile(rf"(?is)\b(?:poll|re-?check|check|watch|monitor|look|wait|see|verify)\b[^.\n]{{0,60}}?\b{CHECKS_OF}\b"
                      rf"|\b{CHECKS_OF}\b[^.\n]{{0,40}}?\b(?:again|once more|until)\b")
STILL_RUNNING = re.compile(rf"(?is)\b{CHECKS_OF}\b[^.\n]{{0,60}}?\b(?:still\s+)?(?:running|pending|in\s+progress|queued|"
                           rf"not\s+(?:yet\s+)?(?:finished|complete|completed|done)|not\s+green\s+yet)\b"
                           rf"|\bstill\s+(?:running|pending|in\s+progress)\b")
PR_IN_TEXT = re.compile(r"(?i)(?:\b([\w.-]+/[\w.-]+)#(\d+)\b|github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)|\bPR\s*#(\d+)\b|"
                        r"\bpull\s+request\s*#(\d+)\b)")


REPORT_ONLY = re.compile(r"(?is)^\W*(?:and\s+|then\s+)?(?:report|tell|say|reply|let\s+me\s+know|stop|wait|do\s+nothing\s+else)\b[^\n]*$")


def only_a_poll(message: str) -> bool:
    """True when every sentence of the instruction is a look at the checks or a report of them. An instruction that
    also names other work ("poll the checks, then fix the lint and push") is no poll: that work must not wait."""
    parts = [x for x in re.split(r"(?<=[.!?;])\s+|\n+", message or "") if x.strip(" .!?;")]
    return bool(parts) and all(POLL_ASK.search(x) or REPORT_ONLY.match(x.strip()) for x in parts) \
        and not re.search(r"(?i)\b(?:then|and)\s+(?!report|tell|say|reply|let\s+me\s+know|stop|wait)(?:fix|merge|push|run|write|update|"
                          r"change|add|build|deploy|rebase|resolve|commit|release|delete|remove|open|create)\b", message or "")


def poll_of_checks(message: str, reason: str, report: str) -> bool:
    """True when a continue only sends the agent to look at the pull request's checks again: the whole instruction
    is to poll or watch them (and report), and the report (or the engine's reason) says they are still running. The
    board waits for such a thing itself (finding H3)."""
    return only_a_poll(message) and bool(STILL_RUNNING.search(f"{reason or ''}\n{report or ''}"))


def pr_ref(text: str, repo: str = "") -> str:
    """The pull request a text names, as owner/repo#number ('' when it names none, or only a number and no repository
    is known). The last one named wins: a report ends with what it works on now."""
    found = ""
    for m in PR_IN_TEXT.finditer(text or ""):
        if m.group(1):
            found = f"{m.group(1)}#{m.group(2)}"
        elif m.group(3):
            found = f"{m.group(3)}#{m.group(4)}"
        elif repo:
            found = f"{repo}#{m.group(5) or m.group(6)}"
    return found


def wait_of(t: dict[str, Any] | None) -> dict[str, Any] | None:
    w = (t or {}).get("waitFor")
    return w if isinstance(w, dict) else None


def parse_line(text: str | None) -> list[dict[str, Any]]:
    """The engine's WAIT ON line ("T154 finished and PR o/r#414 green", "CI run o/r/123") as conditions for
    startwhen.check; [] when any part can't be read (then it is an ordinary park)."""
    text = " ".join(str(text or "").split()).strip(" .")
    if not text or textrules.is_none(text):
        return []
    out: list[dict[str, Any]] = []
    for part in re.split(r"\s*(?:;|,|\band\b|&)\s*", text):
        m = PHRASE.match(part)
        if not m:
            return []
        if m.group("tid"):
            w = m.group("tis").lower()
            is_ = "done" if w in ("done", "accepted") else "answered" if w in ("answered", "answers", "replied") \
                else "goal_reached"
            out.append({"thread": m.group("tid").upper(), "is": is_})
        elif m.group("pr"):
            green = (m.group("pis") or "").lower() in ("green", "checks green", "passes")
            out.append({"pr": m.group("pr"), **({"is": "green"} if green else {})})
        elif m.group("run"):
            out.append({"run": m.group("run")})
        else:
            out.append({"at": m.group("at")})
    return out


def put(tid: str, t: dict[str, Any], conds: list[dict[str, Any]], then: str, by: str, note: str = "") -> None:
    """Record the wait (conditions already checked). The thread counts as working: no question, no "accept as
    done"; its buttons stay. Under the lock."""
    w = {"conds": conds, "then": textrules.short(then, 1500), "by": by, "set": store.now()}
    w["text"] = startwhen.plain(w)
    if note:
        w["note"] = textrules.short(note, 240)
    store.invalidate_decision(t)
    t["waitFor"] = w
    t.pop("parked", None)
    t["needs"], t["complete"] = "", False
    if t.get("status") == "done":
        t["status"] = "need"
    t["updated"] = store.now()


def end(tid: str, t: dict[str, Any] | None, why: str, source: str) -> bool:
    """The wait ends without a wake (someone wrote to the thread, a new decision, a cancel). Under the lock."""
    w = (t or {}).pop("waitFor", None) if t else None
    if w:
        store.log_decision({"thread": tid, "decision": "wait-ended", "source": source, "reason": why,
                            "conditions": w.get("conds")})
    return bool(w)


def _fact(c: dict[str, Any]) -> str:
    """A met condition as what happened, with the other thread's result line where there is one. Under the lock."""
    if "thread" in c:
        o = store.state["threads"].get(c["thread"]) or {}
        verb = {"done": "is done", "answered": "answered"}.get(c.get("is") or "done", "reports its goal reached")
        res = textrules.short(o.get("done") or "", 220)
        return f"{c['thread']} {verb}" + (f" (its result: {res})" if res and not textrules.is_none(res) else "")
    if "pr" in c:
        return f"PR {c['pr']}'s checks are green" if c.get("is") == "green" else f"PR {c['pr']} is merged"
    if "run" in c:
        return f"CI run {c['run']} succeeded"
    if "at" in c:
        return f"it is {startwhen.local(c['at'], c.get('tz'))}"
    return f"you wrote in {c.get('user_message')}"


_waking: set[str] = set()  # protected by store.lock while enqueue starts the run outside it


_PARK_PR_REF = (
    r"(?:(?:the\s+)?(?:PR|pull\s+request)\s+)?"
    r"(?:[\w.-]+/[\w.-]+#\d+|(?:https?://)?github\.com/[\w.-]+/[\w.-]+/pull/\d+)"
    r"|(?:the\s+)?(?:PR|pull\s+request)\s*#\d+"
)
_PARK_WAIT_PREFIX = r"(?:(?:still\s+)?(?:waiting|wait|awaiting|pending)\s+(?:for|on)\s+|(?:awaiting|pending|until|for)\s+)"
_PARK_MERGE_SUFFIX = r"(?:\s+(?:to\s+(?:be\s+)?merged?|to\s+land|merges?|merging|merged|merge)(?:\s+into\s+[\w./-]+)?)"
_PARK_PR_WAIT = re.compile(
    rf"(?i)^(?:"
    rf"{_PARK_WAIT_PREFIX}(?:(?:the\s+)?merge\s+of\s+)?(?:{_PARK_PR_REF})(?:{_PARK_MERGE_SUFFIX})?"
    rf"|(?:the\s+)?merge\s+of\s+(?:{_PARK_PR_REF})"
    rf"|(?:{_PARK_PR_REF}){_PARK_MERGE_SUFFIX}"
    rf")(?:\s*\(?(?:in|via|on)\s+(?:the\s+)?(?:trunk\s+)?merge\s+queue\)?)?[.!]*$"
)
_PARK_GENERIC_WHY = re.compile(
    r"(?i)^(?:(?:it\s+)?waits?\s+(?:for|on)\s+(?:something\s+)?outside(?:\s+the\s+thread)?|"
    r"waiting\s+(?:for|on)\s+(?:something\s+)?outside(?:\s+the\s+thread)?|"
    r"waiting\s+for\s+trunk\s+merge\s+queue|"
    r"external\s+wait|outside(?:\s+the\s+thread)?)[.!]*$"
)


def _snoozed(t: dict[str, Any], now_s: float | None = None) -> bool:
    until = store.ts(t.get("snoozeUntil"))
    return bool(until and until > (time.time() if now_s is None else now_s))


def _single_park_pr(text: str, repo: str = "") -> str:
    """Return owner/repo#num only when the entire phrase waits solely for that one PR to merge."""
    s = " ".join(str(text or "").split()).strip()
    if not s or len(PR_IN_TEXT.findall(s)) != 1 or not _PARK_PR_WAIT.fullmatch(s):
        return ""
    return pr_ref(s, repo)


def _awaited_park_pr(park: dict[str, Any], repo: str = "") -> str:
    """Return the exact PR awaited by an external park, or '' when there is no single awaited PR or other blockers remain."""
    note = " ".join(str(park.get("note") or "").split()).strip()
    why = " ".join(str(park.get("why") or "").split()).strip()
    raw_pr = " ".join(str(park.get("pr") or "").split()).strip()
    explicit = pr_ref(raw_pr, repo) if raw_pr and len(PR_IN_TEXT.findall(raw_pr)) == 1 else ""
    if raw_pr and not explicit:
        return ""
    note_ref = _single_park_pr(note, repo) if note else ""
    if note and not note_ref:
        return ""
    why_ref = ""
    if why and not _PARK_GENERIC_WHY.fullmatch(why):
        why_ref = _single_park_pr(why, repo)
        if not why_ref:
            return ""
    refs = [r for r in (explicit, note_ref, why_ref) if r]
    if not refs or len({r.lower() for r in refs}) != 1:
        return ""
    return refs[0]


def _available(tid: str, t: dict[str, Any], now_s: float | None = None) -> bool:
    return not (tid in store.procs or t.get("run") == "running" or t.get("status") == "done" or t.get("held")
                or t.get("deciding") or t.get("limit") or holds.hold_of(t) or status.asks_user(tid, t)
                or _snoozed(t, now_s) or cloudturns.reason(tid, t))


def _external_parks(now_s: float | None = None):
    """Under store.lock. Check queued work once for the whole sweep."""
    busy = {m["thread"] for m in store.state["messages"] if m.get("state") in ("queued", "running", "steering", "pending", "intake")}
    for tid, t in store.state["threads"].items():
        park = t.get("parked")
        if (isinstance(park, dict) and park.get("on") in (None, "outside") and not wait_of(t)
                and not t.get("trunkQueue") and not t.get("handoff") and not t.get("startWhen") and not t.get("cutOff")
                and tid not in busy and _available(tid, t, now_s)):
            yield tid, t, park


def _parked_prs(now_s: float) -> bool:
    """Use the throttled PR checker for explicit external parks waiting solely
    for a single named PR to merge. Never infer a PR from thread history, and
    never wake while other external blockers or an active snooze stand."""
    need_repo: list[tuple[str, str]] = []
    with store.lock:
        for tid, t, park in _external_parks(now_s):
            if not _awaited_park_pr(park):
                raw = f"{park.get('pr', '')} {park.get('note', '')} {park.get('why', '')}"
                if t.get("cwd") and PR_IN_TEXT.search(raw):
                    need_repo.append((tid, str(t["cwd"])))
    repos = {tid: policy.repo_identity(cwd) for tid, cwd in need_repo}
    changed = False
    with store.lock:
        for tid, _t, park in _external_parks(now_s):
            ref = _awaited_park_pr(park, repos.get(tid, ""))
            conds = park.get("conds")
            if ref:
                if not (isinstance(conds, list) and len(conds) == 1 and isinstance(conds[0], dict)
                        and str(conds[0].get("pr") or "").lower() == ref.lower() and not conds[0].get("is")):
                    park["conds"] = [{"pr": ref}]
                    changed = True
            elif "conds" in park:
                park.pop("conds", None)
                changed = True
    changed = startwhen.mark("parked", now_s) or changed
    with store.lock:
        for tid, t, park in _external_parks(now_s):
            ref = _awaited_park_pr(park, repos.get(tid, ""))
            conds = park.get("conds") or []
            if (ref and len(conds) == 1 and isinstance(conds[0], dict)
                    and str(conds[0].get("pr") or "").lower() == ref.lower()
                    and not conds[0].get("is") and conds[0].get("prState") == "MERGED"):
                put(tid, t, conds, "Check the result and continue any remaining original work.", "board")
                changed = True
    return changed


def due(now_s: float | None = None) -> list[str]:
    """Called every round of the board's loop: wakes every waiting thread whose conditions all hold, or one of
    whose conditions can no longer happen. Returns the threads it woke."""
    now_s = time.time() if now_s is None else now_s
    changed = _parked_prs(now_s)
    changed = startwhen.mark("waitFor", now_s) or changed
    wakes: list[tuple[str, str, str, dict[str, Any], str]] = []
    with store.lock:
        for tid, t in store.state["threads"].items():
            w = wait_of(t)
            if not w or not _available(tid, t, now_s):
                continue                             # (a question that is the user's stays open until they answer)
            conds = w.get("conds") or []
            gone = "; ".join(x for x in [*(startwhen.impossible(c) for c in conds),
                                         *(startwhen.stalled(c, now_s) for c in conds)] if x)
            then = w.get("then") or "Continue with your task."
            if gone:
                text = (f"Board: what you waited for can no longer happen: {gone}. Decide what to do now with that "
                        f"fact; what you had planned for after the wait was: {then}")
                wakes.append((tid, text, "impossible: " + gone, w, ""))
            elif conds and all(c.get("met") for c in conds):
                facts = "; ".join(_fact(c) for c in conds)
                wakes.append((tid, f"Board: what you waited for has happened: {facts}. Continue: {then}",
                              "holds: " + facts, w, facts))
            else:
                text_now = startwhen.plain(w)
                if text_now != w.get("text"):
                    w["text"] = text_now
    woke = []
    for tid, text, why, w, facts in wakes:
        then = w.get("then") or ""
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or wait_of(t) is not w or tid in _waking:
                continue
            users = bool(facts and then and grants.missing(t, then))
            _waking.add(tid)
        try:
            if users:
                if not ask_user(tid, facts, then, w, now_s=now_s):
                    continue
            elif threads.enqueue(tid, text, read_as=then, by_orch=True, orch_kind=WAKE_KIND,
                                 orch_reason="the board woke it: " + why, wake=True, expected_wait=w,
                                 eligible=partial(_available, tid, t, now_s)) is None:
                continue
            with store.lock:
                if wait_of(t) is w:
                    t.pop("waitFor", None)
        finally:
            with store.lock:
                _waking.discard(tid)
        store.log_decision({"thread": tid, "decision": "wait-woke", "source": "rule", "reason": why,
                            "conditions": w.get("conds"), "message": textrules.short(text, 400), "asked_user": users})
        woke.append(tid)
    if woke or changed:
        store.save_and_push()
    return woke


def ask_user(tid: str, facts: str, then: str, expected: dict[str, Any] | None = None,
             *, now_s: float | None = None) -> bool:
    """What the thread waited for has happened and its next step is one only the user may approve (a merge the
    policy keeps for them): one question on its row, with a button that is the go-ahead."""
    ask = textrules.short(f"{facts}. Go ahead: {then.rstrip('. ')}?", 300)
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or (expected is not None and (wait_of(t) is not expected or tid in store.procs or holds.hold_of(t)
                                               or t.get("status") == "done" or status.asks_user(tid)
                                               or _snoozed(t, now_s))):
            return False
        if expected is not None:
            t.pop("waitFor", None)
        t["status"], t["needs"], t["complete"] = "need", ask, False
        t["options"] = [{"label": "go ahead", "rec": True, "text": f"{facts}. Go ahead: {then}"},
                        {"label": "not now", "rec": False,
                         "text": f"{facts}. Don't do this yet: {textrules.short(then, 200)} Say what is left."}]
        t["lastDecision"] = {"kind": "ask-user", "words": "asks you", "short": textrules.short(ask, 70),
                             "reason": "what it waited for has happened; the next step is yours", "at": store.now(),
                             "source": "rule"}
        t["updated"] = store.now()
    store.save_and_push()
    events.record_event(tid, "ask-user", ask, events.event_level("ask-user", ""))
    return True


def short(t: dict[str, Any] | None) -> str:
    return textrules.short((wait_of(t) or {}).get("text") or "", 200)

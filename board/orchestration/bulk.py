"""One click for the many: close every finished thread that only waits for "accept as done", and merge every green pull
request that is the only step left (the user, 13 Dec: 45 threads waited, almost all for one click each).

Two flags are put on every thread the page gets (payload.page_state), so the page and the server agree on who is meant:
- acceptReady: the goal is reached (the board's own gate passed: reviews done or not needed), nothing is left, nothing
  runs, queues, waits or is asked. Only the click on "accept as done" is open. Threads that need a decision never get it.
- mergeStep: {"repo", "pr"}: the whole open step is "merge pull request #N" (the thread's own LEFT or NEEDS line says
  only that, in so many words). Whether it may merge is asked of GitHub when the user looks (preview) and again at the
  click (merge): green, contains the base branch or is apart from it, the board's merge check (policy.pr_check).

The POST routes re-check every thread under the lock; a thread that changed since the page was drawn is skipped and named.
"""
from __future__ import annotations

import re
import time
from typing import Any

from .. import ghcalls, grants, policy, store, textrules

FIXED_NEED = re.compile(r"(?i)^\s*the goal looks reached: accept as done(?:, or pick an extra below)?\.?\s*$")
# the whole open step, in words: "merge PR #23", "Merge the green pull request #23 (yours).", a pull request's address
MERGE_STEP = re.compile(
    r"(?i)^\s*(?:(?:please|you)\s+)*(?:may\s+i\s+)?merge\s+(?:the\s+)?(?:green\s+|open\s+)?"
    r"(?:(?:pull\s+request|pr)\s*#?\s*(?P<n>\d{1,6})|https://github\.com/(?P<r>[\w.-]+/[\w.-]+)/pull/(?P<u>\d{1,6})/?)"
    r"(?:\s*\((?:yours|green|checks?\s+green|your\s+call)\))?\s*[.?!]?\s*$")
QUIET_KEYS = ("hold", "held", "parked", "startWhen", "waitFor", "handoff", "limit", "reviewLimit", "waitingReview",
              "waitingProbe", "deciding", "discarded")
BASES = ("main", "master")
MERGE_TEXT = ("Pull request #{n} was merged from the board's bulk merge (a merge commit, pinned to the head that was "
              "green). Check that the base branch's checks pass and report; nothing else is asked of you.")


_IDENTITY: dict[str, tuple[float, str]] = {}
IDENTITY_TTL = 60.0


def _identity(cwd: str) -> str:
    """The repository a folder is (policy.repo_identity reads its .git config): remembered for a minute, because the
    page's state is built under the store's lock on every change and asks it for every thread that waits for a merge."""
    now = time.time()
    hit = _IDENTITY.get(cwd)
    if hit and now - hit[0] < IDENTITY_TTL:
        return hit[1]
    if len(_IDENTITY) > 500:
        _IDENTITY.clear()
    own = policy.repo_identity(cwd)
    _IDENTITY[cwd] = (now, own)
    return own


def _quiet(t: dict[str, Any], tid: str, perms: set[str], active: set[str]) -> bool:
    """A thread nobody works on and nobody waits for: idle, not snoozed, no hold, wait, question, card or message."""
    if tid == "ORCH" or t.get("kind") == "probe" or t.get("status") != "need" or t.get("run") == "running":
        return False
    if any(t.get(k) for k in QUIET_KEYS) or tid in perms or tid in active:
        return False
    until = str(t.get("snoozeUntil") or "")
    return not (until and store.ts(until) > time.time())


def accept_ready(t: dict[str, Any], tid: str, perms: set[str], active: set[str]) -> bool:
    """Only "accept as done" is left. `perms`: threads with a permission card waiting; `active`: threads with a message
    that waits or runs."""
    return (bool(t.get("complete")) and _quiet(t, tid, perms, active) and textrules.is_none(t.get("left"))
            and bool(FIXED_NEED.match(str(t.get("needs") or ""))))


def merge_step(t: dict[str, Any], tid: str, perms: set[str], active: set[str]) -> dict[str, Any] | None:
    """{"repo", "pr"} when the thread's whole open step is to merge one pull request (see MERGE_STEP), else None.
    The pull request is in the thread's own repository: its address, if it names one, has to be that repository."""
    if t.get("complete") or not _quiet(t, tid, perms, active) or t.get("driver") != "board":
        return None
    said = [str(t.get(k) or "") for k in ("left", "needs")]
    said = [s for s in said if not textrules.is_none(s)]
    if len(said) != 1 or (t.get("options") and any(not re.search(r"(?i)\bmerge\b|\bleave\b", str(o.get("label") or ""))
                                                    for o in t["options"] if isinstance(o, dict))):
        return None
    m = MERGE_STEP.match(said[0])
    if not m:
        return None
    own = _identity(str(t.get("cwd") or ""))
    repo = (m.group("r") or own or "").lower()
    if not own or repo != own.lower():
        return None
    return {"repo": own, "pr": int(m.group("n") or m.group("u"))}


def flags(state: dict[str, Any], perms: list[dict[str, Any]], active: set[str]) -> dict[str, dict[str, Any]]:
    """{thread id: {"acceptReady": True} or {"mergeStep": {...}}} for the page. Call with the store's lock held."""
    waiting = {str(p.get("thread")) for p in perms}
    out: dict[str, dict[str, Any]] = {}
    for tid, t in (state.get("threads") or {}).items():
        if not isinstance(t, dict) or t.get("status") != "need":
            continue
        if accept_ready(t, tid, waiting, active):
            out[tid] = {"acceptReady": True}
        elif not t.get("complete") and (t.get("left") or t.get("needs")):
            step = merge_step(t, tid, waiting, active)
            if step:
                out[tid] = {"mergeStep": step}
    return out


def _live() -> tuple[set[str], set[str]]:
    """(threads with a permission card waiting, threads with a message that waits or runs). Under the lock."""
    perms = {str(p.get("thread")) for p in store.state.get("permissions") or []
             if isinstance(p, dict) and p.get("state") in ("waiting", "deciding")}
    active = {str(m.get("thread")) for m in store.state.get("messages") or []
              if isinstance(m, dict) and m.get("state") in ("queued", "running", "steering", "pending", "held", "intake")}
    return perms | set(store.procs), active


def accept_all(ids: list[str]) -> dict[str, Any]:
    """Close the named threads that are accept-ready now, as the click on "accept as done" does. Answers
    {"closed": [ids], "skipped": [{"id", "why"}]}."""
    closed: list[str] = []
    skipped: list[dict[str, str]] = []
    with store.lock:
        perms, active = _live()
        for tid in dict.fromkeys(str(i) for i in ids):
            t = store.state["threads"].get(tid)
            if not t:
                skipped.append({"id": tid, "why": "unknown thread"})
            elif not accept_ready(t, tid, perms, active):
                skipped.append({"id": tid, "why": "it changed: it is not only waiting for accept any more"})
            else:
                t["status"], t["complete"], t["updated"] = "done", False, store.now()
                t.pop("snoozeUntil", None)
                t.pop("parked", None)
                grants.closed(t)                         # every go-ahead ends with the thread
                closed.append(tid)
    if closed:
        store.save_and_push()
        from .. import orch
        for tid in closed:
            store.log_decision({"thread": tid, "decision": "accept-all", "source": "user"})
            orch.user_answered(tid, "moved it to done")
    return {"closed": closed, "skipped": skipped}


def _check(tid: str, repo: str, pr: int, cwd: str) -> tuple[str, str, str]:
    """(state, head, why): the board's own merge check of a pull request: policy.pr_check ("green" or what is wrong),
    never a protected target (not the default branch, or a production name)."""
    j = policy._gh_json(["pr", "view", str(pr), "-R", repo, "--json",
                         "headRefOid,baseRefName,state,isDraft,statusCheckRollup,mergeStateStatus,mergeable"], cwd)
    if not isinstance(j, dict):
        return "unknown", "", "GitHub did not answer"
    head, base = str(j.get("headRefOid") or ""), str(j.get("baseRefName") or "")
    if j.get("state") != "OPEN":
        return "moved", head, "it is not open any more"
    if j.get("isDraft"):
        return "draft", head, "it is a draft"
    pol = policy.load()
    if base not in BASES or policy._prod(repo, pol) or policy._prod(base, pol):
        return "protected", head, f"it merges into {base or '?'}: that is for you one by one"
    state, _base = policy.pr_check(str(pr), repo, cwd, head.lower(), j)      # the same answer: one question per pull request
    return state, head, "" if state == "green" else (policy.MERGE_REFUSED.get(state, f"the board's check says {state}")
                                                     .split(". ")[0].replace("The board refuses this merge: ", "it: "))


def _steps(ids: list[str]) -> list[tuple[str, dict[str, Any], str]]:
    """(thread id, its merge step, its folder) for each named thread that has one now."""
    out = []
    with store.lock:
        perms, active = _live()
        for tid in dict.fromkeys(str(i) for i in ids):
            t = store.state["threads"].get(tid)
            step = merge_step(t, tid, perms, active) if t else None
            out.append((tid, step or {}, str((t or {}).get("cwd") or "")))
    return out


def merge_preview(ids: list[str]) -> list[dict[str, Any]]:
    """What a merge would do for each named thread: {"id", "repo", "pr", "ok", "why"}. Asks GitHub, one thread at a time."""
    out = []
    for tid, step, cwd in _steps(ids):
        if not step:
            out.append({"id": tid, "repo": "", "pr": 0, "ok": False, "why": "its only step is not a merge any more"})
            continue
        state, _head, why = _check(tid, step["repo"], step["pr"], cwd)
        out.append({"id": tid, "repo": step["repo"], "pr": step["pr"], "ok": state == "green", "why": why})
    return out


def merge_all(ids: list[str]) -> dict[str, Any]:
    """Merge each named thread's pull request that the board's check calls green right now: `gh pr merge --merge
    --match-head-commit <the head that was checked>` (with --admin where the repository's rule allows it). Then the
    thread is told, as if the user had sent it. Answers {"merged": [{"id","pr"}], "skipped": [{"id","why"}]}."""
    merged: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    pol = policy.load()
    for tid, step, cwd in _steps(ids):
        if not step:
            skipped.append({"id": tid, "why": "its only step is not a merge any more"})
            continue
        repo, pr = step["repo"], step["pr"]
        state, head, why = _check(tid, repo, pr, cwd)
        if state != "green":
            skipped.append({"id": tid, "why": f"#{pr}: {why}"})
            continue
        admin = any("admin-merge" in r["allow"] for r in policy.rules_for(cwd, repo, pol))
        rc, _out, err = ghcalls.RUNNER(["pr", "merge", str(pr), "-R", repo, "--merge", "--match-head-commit", head,
                                        *(["--admin"] if admin else [])], cwd or None, 90)
        if rc != 0:
            skipped.append({"id": tid, "why": f"#{pr}: GitHub refused: {textrules.short((err or '').strip(), 160)}"})
            continue
        store.log_decision({"thread": tid, "decision": "merge-all", "source": "user", "repo": repo, "pr": pr})
        merged.append({"id": tid, "pr": pr})
    from .. import orch, threads
    for m in merged:
        with store.lock:
            t = store.state["threads"].get(m["id"])
            if t:
                t["left"], t["needs"], t["options"], t["updated"] = "", "", [], store.now()
        store.save_and_push()
        orch.user_answered(m["id"], f"merged #{m['pr']}")
        threads.enqueue(m["id"], MERGE_TEXT.format(n=m["pr"]), auto=True)   # the board's message, never the user's own words
    return {"merged": merged, "skipped": skipped}

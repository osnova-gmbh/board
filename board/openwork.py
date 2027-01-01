"""Open work per repository, so a follow-up never copies work that someone already has.

22 Dec: T2035 parked with a LEFT list, and the orchestrator made a thread for each item: T2108 (a skills sync, whose
pull request went straight into a repository's main) and T2109 (a client pin). Both were copies: supervisors had
already given that work to T2115 and to another session's worker. The orchestrator could not see it: its events named
the parked thread, not who else works in the same repository.

Now:
- facts(): every events message that may lead to follow-up threads (a thread parked, handed over an open item,
  finished, or a batch or research result) carries, for each repository those threads work in, its open board
  threads (whoever made them: the user, a supervisor, the orchestrator, another thread) and its open pull requests
  as GitHub lists them, with the board thread that owns each one, and the branch a follow-up pull request goes to.
  Whether an item is the same work is the orchestrator's judgement (prompts/orchestrator-prompt.md): no title is
  matched here.
- cover(): POST /api/threads/covered {"thread": "T2035", "item": "...", "owner": "T2115" | "owner/name#123"}: the
  item is owned, so no thread is made for it. The owning thread (the one named, or the one a pull request belongs to)
  gets one line saying so, and the decision is logged. A pull request no board thread owns is logged and named back
  to the orchestrator, who names it in its reply.
- follow_up_line(): a thread made as a follow-up opens its pull request against the repository's integration branch
  (staging, where the repository has one), never straight into main.
"""
from __future__ import annotations

import re
from typing import Any

from . import ghcalls, mergequeue, policy, store, textrules
from .core import config

CALLER = "openwork"
PR_TTL = 120                    # s an open pull request list is kept: one events message rarely comes more often
REPOS_MAX = 4                   # repositories one events message describes
THREADS_MAX = 25                # open threads listed per repository
PRS_MAX = 30                    # open pull requests listed per repository
# the events after which the orchestrator may make follow-up threads
KINDS = frozenset({"park", "handoff", "followups", "batch", "complete", "pause", "ask-user", "waits"})
PR_REF = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)#(\d{1,7})$")
TID = re.compile(r"^T\d{1,6}$")


def is_open(tid: str, t: Any) -> bool:
    return (isinstance(t, dict) and tid != "ORCH" and t.get("status") != "done" and not t.get("discarded")
            and t.get("kind") not in ("review", "probe"))


def _made_by(tid: str) -> str:
    """Who gave the thread its work: its first message's sender. Under the lock."""
    first = next((m for m in store.state["messages"] if isinstance(m, dict) and m.get("thread") == tid), None)
    who = str((first or {}).get("principal") or "")
    if who in ("user", "board"):
        return "the user"
    if who.startswith("supervisor:"):
        return f"a supervisor ({who.partition(':')[2]})"
    if who == "orchestrator":
        return "the orchestrator"
    if who.startswith("thread:"):
        return who.partition(":")[2]
    return who or "unknown"


def _state(t: dict[str, Any]) -> str:
    if t.get("run") == "running":
        return "working"
    if isinstance(t.get("startWhen"), dict):
        return "not started yet"
    if t.get("complete"):
        return "goal reached"
    if t.get("parked"):
        return "waits"
    if not textrules.is_none(t.get("needs")):
        return "asks the user"
    return "idle"


def _pr_of(t: dict[str, Any]) -> tuple[str, int, str]:
    raw = t.get("pr")
    pr: dict[str, Any] = raw if isinstance(raw, dict) else {}
    try:
        number = int(pr.get("number") or pr.get("pr") or 0)
    except (TypeError, ValueError):
        number = 0
    return str(pr.get("repo") or "").strip().lower(), number, str(pr.get("branch") or "")


def snapshot() -> list[dict[str, Any]]:
    """The open board threads, as rows: id, title, goal, folder, state, who gave the work, its pull request. Under
    the lock."""
    rows = []
    for tid, t in store.state["threads"].items():
        if not is_open(tid, t):
            continue
        repo, number, branch = _pr_of(t)
        rows.append({"tid": tid, "title": str(t.get("title") or ""), "goal": str(t.get("goal") or ""),
                     "cwd": str(t.get("cwd") or ""), "state": _state(t), "by": _made_by(tid),
                     "prRepo": repo, "pr": number, "branch": branch})
    return rows


def target_branch(repo: str, cwd: str) -> str:
    """The branch a follow-up pull request in this repository goes to: the configured one, else staging where the
    folder's origin has it; "" for the repository's default branch. Runs git: outside the lock."""
    try:
        configured = mergequeue._configured_target_branch(repo, config.settings())
    except Exception:
        configured = ""
    if configured:
        return configured
    if cwd and mergequeue.has_origin_branch(cwd, mergequeue.DEFAULT_INTEGRATION_BRANCH):
        return mergequeue.DEFAULT_INTEGRATION_BRANCH
    return ""


def follow_up_line(cwd: str) -> str:
    """The line a follow-up thread's first message gets about its pull request's base. Outside the lock."""
    repo = policy.repo_identity(cwd) if cwd else ""
    base = target_branch(repo, cwd)
    if base:
        return (f"Pull request: open it against `{base}` (`gh pr create --base {base}`), this repository's "
                "integration branch, never straight into main.")
    return ""


def open_prs(repo: str) -> list[dict[str, Any]] | None:
    """The repository's open pull requests as GitHub lists them now (kept PR_TTL s); None when GitHub can't say."""
    got = ghcalls.json_call(CALLER, ["pr", "list", "-R", repo, "--state", "open", "--limit", str(PRS_MAX), "--json",
                                     "number,title,headRefName,baseRefName,author"], ttl=PR_TTL)
    return [p for p in got if isinstance(p, dict)] if isinstance(got, list) else None


def _pr_owner(repo: str, number: int, head: str, rows: list[dict[str, Any]], repos: dict[str, str]) -> str:
    """The open board thread a pull request belongs to: the one bound to it, else the one whose branch it is."""
    for r in rows:
        if r["prRepo"] == repo and r["pr"] == number:
            return r["tid"]
    for r in rows:
        if head and r["branch"] == head and repos.get(r["cwd"]) == repo:
            return r["tid"]
    return ""


def facts(tids: list[str]) -> str:
    """For the threads an events message is about: per repository they work in, the open board threads, the open pull
    requests and the branch follow-up pull requests go to. "" when none of them works in a GitHub repository. Runs git
    and gh: outside the lock."""
    with store.lock:
        rows = snapshot()
        src = {tid: str((store.state["threads"].get(tid) or {}).get("cwd") or "") for tid in dict.fromkeys(tids)}
    repos: dict[str, str] = {}
    for cwd in {*src.values(), *(r["cwd"] for r in rows)}:
        if cwd:
            try:
                repos[cwd] = policy.repo_identity(cwd)
            except Exception:
                repos[cwd] = ""
    wanted: dict[str, str] = {}                      # repository: a folder of it (for its staging branch)
    for cwd in src.values():
        if repos.get(cwd) and repos[cwd] not in wanted:
            wanted[repos[cwd]] = cwd
    if not wanted:
        return ""
    out = ["Open work per repository (board facts): before you make a follow-up thread for an item, check whether "
           "one of these threads or pull requests already does that work. If so, make no thread: hand it to its owner "
           "with POST /api/threads/covered."]
    for repo, cwd in list(wanted.items())[:REPOS_MAX]:
        base = target_branch(repo, cwd)
        out.append(f"{repo} (a follow-up pull request goes to `{base or 'its default branch'}`):")
        mine = [r for r in rows if repos.get(r["cwd"]) == repo][:THREADS_MAX]
        out.append("  Open threads:" if mine else "  Open threads: none")
        for r in mine:
            pr = f"; PR #{r['pr']}" if r["pr"] and r["prRepo"] == repo else ""
            out.append(f"  - {r['tid']} \"{textrules.short(r['title'], 80)}\" [{r['state']}; work given by {r['by']}{pr}]"
                       + (f": {textrules.short(r['goal'], 160)}" if r["goal"] else "")
                       + (" (an event above is about this thread)" if r["tid"] in src else ""))
        prs = open_prs(repo)
        if prs is None:
            out.append("  Open pull requests: GitHub could not list them now; look with gh pr list before you start one.")
            continue
        out.append("  Open pull requests:" if prs else "  Open pull requests: none")
        for p in prs[:PRS_MAX]:
            try:
                number = int(p.get("number") or 0)
            except (TypeError, ValueError):
                continue
            head, base_ref = str(p.get("headRefName") or ""), str(p.get("baseRefName") or "")
            owner = _pr_owner(repo, number, head, rows, repos)
            author = (p.get("author") or {}).get("login") if isinstance(p.get("author"), dict) else ""
            out.append(f"  - #{number} \"{textrules.short(p.get('title'), 80)}\" {textrules.short(head, 60)} -> "
                       f"{textrules.short(base_ref, 30)} ["
                       + (f"owned by {owner}" if owner else "no board thread owns it"
                          + (f"; opened by {textrules.short(author, 40)}" if author else "")) + "]")
    return "\n".join(out)


def _owner_thread(owner: str, src: str) -> tuple[str, str]:
    """(the board thread that owns the named work, why the owner is refused). Under the lock."""
    if TID.match(owner):
        t = store.state["threads"].get(owner)
        if owner == src:
            return "", "the owner can't be the thread whose item it is"
        if not is_open(owner, t):
            return "", f"{owner} is not an open board thread: it owns nothing now, so start the follow-up"
        return owner, ""
    m = PR_REF.match(owner)
    if not m:
        return "", "owner is an open thread (\"T2115\") or a pull request (\"owner/name#123\")"
    repo, number = m.group(1).lower(), int(m.group(2))
    for tid, t in store.state["threads"].items():
        if tid != src and is_open(tid, t) and _pr_of(t)[:2] == (repo, number):
            return tid, ""
    return "", ""


def cover(src: str, item: str, owner: str, why: str, by: str) -> tuple[int, dict[str, Any]]:
    """POST /api/threads/covered: the item of src's report is already owned, so no follow-up thread is made. The owner
    thread gets one line; the decision is logged. Returns (http status, answer)."""
    from . import threads
    src, owner = src.strip().upper(), owner.strip()
    owner = owner.upper() if TID.match(owner.upper()) else owner
    item = " ".join(str(item or "").split())
    if not item:
        return 400, {"error": "item is the open item of the thread's report that is already owned"}
    with store.lock:
        if src == "ORCH" or src not in store.state["threads"]:
            return 404, {"error": f"no thread {src}"}
        sent_to, refused = _owner_thread(owner, src)
        title = str(store.state["threads"][src].get("title") or "")
    if refused:
        return 400, {"error": refused}
    reason = textrules.short(" ".join(str(why or "").split()), 200)
    entry: dict[str, Any] = {"thread": src, "decision": "followup-covered", "source": by, "owner": owner, "sentTo": sent_to,
             "item": textrules.short(item, 300), "reason": reason, "message": textrules.short(title, 120)}
    if not sent_to:
        store.log_decision(entry)
        return 200, {"ok": True, "thread": src, "owner": owner, "sent_to": "",
                     "note": f"no open board thread owns {owner}: no follow-up thread was made; name it in your reply "
                             "as the owner of this item"}
    text = (f"Note from the board (not the user's words, no go-ahead for any step): {src} \"{textrules.short(title, 70)}\" "
            f"lists as still open: \"{textrules.short(item, 300)}\". It is already yours ({owner}"
            + (f": {reason}" if reason else "") + "), so no other thread was started for it. Cover it in your own work "
            "if it is not covered yet; nothing to answer otherwise.")
    msg = threads.enqueue(sent_to, text, auto=True, by_orch=True, orch_kind="covered", principal="board")
    entry["delivered"] = msg is not None
    store.log_decision(entry)
    return 200, {"ok": True, "thread": src, "owner": owner, "sent_to": sent_to, "delivered": msg is not None}

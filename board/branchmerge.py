"""A thread whose pull request merged outside the board's binding (no PR bound to it) notices the merge by its branch
(T1264 asked about a push for days after its PR #3 had merged). For each branch the thread itself pushed, GitHub is
asked for a merged pull request from it; a merge found is bound to the thread like any verified merge, and the thread
goes to "accept as done" by the existing rules (decisions.mark_complete_if_ready)."""
import re
from typing import Any
from urllib.parse import quote
from . import cloudmerge, ghcalls, ownbranches, status, store

LOOKS = 5       # branches asked per repository and look


def merged_pr(repo: str, branch: str) -> dict[str, Any] | None:
    """The merged pull request of the same repository whose head is branch, or None."""
    owner = repo.split("/")[0]
    got = ghcalls.rest("ciwatch", f"repos/{repo}/pulls?state=closed&per_page=10&head={quote(owner)}:{quote(branch, safe='')}")
    for p in got if isinstance(got, list) else []:
        head, base = p.get("head") or {}, p.get("base") or {}
        if (p.get("merged_at") and head.get("ref") == branch and (head.get("repo") or {}).get("full_name", "").lower() == repo.lower()
                and base.get("ref") != branch and isinstance(p.get("number"), int)):
            return p
    return None


def notice(repo: str, branches: dict[str, str]) -> list[str]:
    """Bind the merged pull request of each thread's own branch (branches: branch -> thread) and offer or do accept as
    done. Returns the threads that noticed a merge. Asks gh outside the lock."""
    from .plugins.core.orchestration import decisions
    found: list[str] = []
    looked = 0
    for branch, tid in branches.items():
        if looked >= LOOKS:
            break
        if not branch or cloudmerge.PROTECTED.match(branch) or re.search(r"\s", branch):
            continue
        with store.lock:
            t = store.state["threads"].get(tid)
            pr = (t or {}).get("pr")
            skip = (not isinstance(t, dict) or t.get("status") == "done" or t.get("kind") in ("review", "probe")
                    or (isinstance(pr, dict) and str(pr.get("state") or "").upper() == "MERGED")
                    or branch not in ownbranches.of(tid) or ownbranches.claimed_elsewhere(tid, branch))
        if skip:
            continue
        looked += 1
        p = merged_pr(repo, branch)
        if not p:
            continue
        number = int(p["number"])
        mc = str(p.get("merge_commit_sha") or "")
        with store.lock:
            live = store.state["threads"].get(tid)
            if not isinstance(live, dict) or live.get("status") == "done":
                continue
            status.bind_pr(live, repo, number, branch=branch, head=str((p.get("head") or {}).get("sha") or ""),
                           state="MERGED", merge_commit=mc, merged_at=str(p.get("merged_at") or ""),
                           url=str(p.get("html_url") or ""), verified=True,
                           pr_times={"createdAt": p.get("created_at"), "updatedAt": p.get("updated_at")})
        decisions.mark_complete_if_ready(tid, reason=f"PR {repo}#{number} merged", source="branch-merge",
                                         pr_merged=True, pr_ref=f"{repo}#{number}", pr_verified=True)
        found.append(tid)
    return found

"""Verify a requested PR replacement without treating a report as merge evidence."""
from __future__ import annotations

import re
from typing import Any

from . import ghcalls, startwhen, store, textrules

REF = r"(?:https://github\.com/[\w.-]+/[\w.-]+/pull/\d+|[\w.-]+/[\w.-]+#\d+|#\d+)"
CLOSE = re.compile(
    rf"(?im)^\s*(?:\d+[.)]\s*)?(?:if the (?:new|replacement) PR's checks are green,\s*)?"
    rf"close\s+(?:PR\s+)?(?P<old>{REF})\s+with a comment pointing to the (?:new|replacement) PR\b"
)
OPEN = re.compile(
    r"(?im)^\s*(?:\d+[.)]\s*)?open a (?:new )?PR with head\s+`(?P<head>[^`\s]+)`"
    r"\s+and base\s+`(?P<base>[^`\s]+)`"
)
REPO = re.compile(r"(?im)^\s*Repository\s+([\w.-]+/[\w.-]+)\b")
FORWARD = re.compile(rf"(?im)^\s*(?:superseded|replaced) by\s+(?P<ref>{REF})(?![\w/#])")
BACKWARD = re.compile(rf"(?im)^\s*replaces\s+(?P<ref>{REF})(?![\w/#])")
VETO = re.compile(rf"(?im)^\s*(?:\d+[.)]\s*)?(?P<action>merge|do not close|don't close|never close)\s+"
                  rf"(?:the\s+)?(?:(?:PR|pull\s+request)\b\s*)?(?P<ref>{REF})\b")
SHA = re.compile(r"[0-9a-f]{40,64}")
FIELDS = ("number,url,state,baseRefName,headRefName,headRefOid,headRepository,isCrossRepository,"
          "mergedAt,mergeCommit,statusCheckRollup,body,comments")


def _ref(text: str, repo: str) -> str:
    value = re.sub(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)$", r"\1#\2", text)
    return (repo + value if value.startswith("#") else value).lower()


def _instructions(tid: str) -> list[str]:
    with store.lock:
        messages = [dict(m) for m in store.state["messages"] if m.get("thread") == tid]
    result = []
    for msg in messages:
        principal = str(msg.get("principal") or "")
        if principal not in ("user", "orchestrator") and not principal.startswith("supervisor:"):
            continue
        if msg.get("state") == "deleted" or any(msg.get(k) for k in ("auto", "from_agent", "event", "review", "compact")):
            continue
        result.append(textrules._strip_quoted_blocks(str(msg.get("text") or "")))
    return result


def _task_repo(text: str, fallback: str) -> str:
    named = {m[1].lower() for m in REPO.finditer(text)}
    return next(iter(named)) if len(named) == 1 else fallback if not named else ""


def required_merges(tid: str, repo: str) -> list[str]:
    """Explicit required merges remain obligations even when the reply omits them."""
    refs: set[str] = set()
    for text in _instructions(tid):
        task_repo = _task_repo(text, repo)
        refs.update(_ref(m["ref"], task_repo) for m in VETO.finditer(text) if m["action"].lower() == "merge")
    return sorted(refs)


def _intent(tid: str, old_ref: str, repo: str) -> tuple[str, str] | None:
    intents: set[tuple[str, str]] = set()
    for text in _instructions(tid):
        task_repo = _task_repo(text, repo)
        if old_ref in {_ref(m["ref"], task_repo) for m in VETO.finditer(text)}:
            return None
        closes = {_ref(m["old"], task_repo) for m in CLOSE.finditer(text)}
        if old_ref not in closes:
            continue
        intents.update((m["head"], m["base"]) for m in OPEN.finditer(text))
    return next(iter(intents)) if len(intents) == 1 else None


def _read(ref: str) -> dict[str, Any] | None:
    match = startwhen.PR_RE.fullmatch(ref)
    if not match:
        return None
    result = ghcalls.json_call("pr-replacement", ["pr", "view", match[2], "--repo", match[1], "--json", FIELDS],
                               timeout=startwhen.PR_TIMEOUT, ttl=startwhen.PR_KEEP)
    return result if isinstance(result, dict) else None


def _identity(pr: dict[str, Any], ref: str) -> bool:
    repo, number = ref.split("#")
    head_repo = pr.get("headRepository")
    return (pr.get("number") == int(number) and str(pr.get("url") or "").lower() == f"https://github.com/{repo}/pull/{number}"
            and pr.get("isCrossRepository") is False and isinstance(head_repo, dict)
            and str(head_repo.get("nameWithOwner") or "").lower() == repo)


def _links(text: str, pattern: re.Pattern[str], repo: str) -> set[str]:
    return {_ref(m["ref"], repo) for m in pattern.finditer(textrules._strip_quoted_blocks(text))}


def verified(tid: str, thread: dict[str, Any], old_ref: str, repo: str) -> bool:
    """Only an explicitly assigned closure, reciprocal GitHub links and an identical merged head qualify.

    Read GitHub outside store.lock. Missing, ambiguous, forked or changed evidence fails closed.
    Branch names may differ: changing the source branch is the reason for this replacement.
    """
    old_ref = old_ref.lower()
    intent = _intent(tid, old_ref, repo)
    if not intent:
        return False
    old = _read(old_ref)
    if (not old or not _identity(old, old_ref) or old.get("state") != "CLOSED"
            or old.get("mergedAt") or old.get("mergeCommit") or startwhen.checks_of(old.get("statusCheckRollup")) != "green"):
        return False
    repo = old_ref.split("#")[0]
    links: set[str] = set()
    comments = old.get("comments")
    if not isinstance(comments, list):
        return False
    for comment in comments:
        if not isinstance(comment, dict):
            return False
        links.update(_links(str(comment.get("body") or ""), FORWARD, repo))
    if len(links) != 1:
        return False
    new_ref = next(iter(links))
    if new_ref == old_ref or new_ref.split("#")[0] != repo:
        return False
    binding = thread.get("pr")
    if isinstance(binding, dict) and binding.get("ref") and str(binding["ref"]).lower() != new_ref:
        return False
    new = _read(new_ref)
    if not new or not _identity(new, new_ref):
        return False
    head, base = intent
    sha = str(old.get("headRefOid") or "")
    merge = new.get("mergeCommit")
    merge_sha = merge.get("oid") if isinstance(merge, dict) else ""
    if isinstance(binding, dict) and ((binding.get("head") and binding["head"] != sha)
                                     or (binding.get("mergeCommit") and binding["mergeCommit"] != merge_sha)):
        return False
    return (bool(SHA.fullmatch(sha)) and new.get("headRefOid") == sha
            and new.get("headRefName") == head and old.get("baseRefName") == base == new.get("baseRefName")
            and new.get("state") == "MERGED" and bool(new.get("mergedAt"))
            and isinstance(merge, dict) and bool(SHA.fullmatch(str(merge.get("oid") or "")))
            and startwhen.checks_of(new.get("statusCheckRollup")) == "green"
            and _links(str(new.get("body") or ""), BACKWARD, repo) == {old_ref})

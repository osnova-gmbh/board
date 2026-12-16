"""Land a checked head directly or hand it to the configured merge queue."""
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from . import config, policy

# Serialize the read/comment pair across cloud workers. Never hold store.lock during gh calls.
_TRUNK_LOCK = threading.Lock()
TRUNK_MODES = ("trunk", "trunk-direct")
_TRUNK_COMMANDS = frozenset({"/trunk merge", "/trunk merge --direct"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    return None


def _env_trunk_direct() -> bool | None:
    raw = os.getenv("BOARD_TRUNK_DIRECT")
    if raw is None or not raw.strip():
        return None
    return _parse_bool(raw) is True


def _normalize_mode(value: str) -> str:
    mode = value.strip().lower()
    return "trunk-direct" if mode == "trunk_direct" else mode


def _configured(repo: str, settings: dict) -> str:
    value = settings.get("merge_queue", "direct")
    if isinstance(value, dict):
        repos = value.get("repos")
        if not isinstance(repos, dict):
            repos = {}
        value = next((v for k, v in repos.items() if k.lower() == repo.lower()), value.get("default", "direct"))
    return _normalize_mode(os.getenv("BOARD_MERGE_QUEUE") or str(value))


def _configured_trunk_direct(repo: str, settings: dict) -> bool:
    mq = settings.get("merge_queue")
    raw = mq.get("trunk_direct") if isinstance(mq, dict) and "trunk_direct" in mq else settings.get("trunk_direct")
    if isinstance(raw, dict):
        repos = raw.get("repos")
        if isinstance(repos, dict):
            matched = next((v for k, v in repos.items() if k.lower() == repo.lower()), None)
            if matched is not None:
                return _parse_bool(matched) is True
        return _parse_bool(raw.get("default", False)) is True
    return _parse_bool(raw) is True


def trunk_direct_for(repo: str, settings: dict | None = None) -> bool:
    """Whether Trunk queueing for this repo should post `/trunk merge --direct`."""
    env_override = _env_trunk_direct()
    if env_override is not None:
        return env_override
    settings = config.settings() if settings is None else settings
    if _configured(repo, settings) == "trunk-direct":
        return True
    return _configured_trunk_direct(repo, settings)


def is_trunk_mode(mode: str | None) -> bool:
    return mode in TRUNK_MODES


def _trunk(check: dict) -> bool:
    return str(check.get("name") or check.get("context") or "").lower() == "trunk-merge"


def mode_for(repo: str, settings: dict | None = None, pr_info: dict | None = None) -> str:
    settings = config.settings() if settings is None else settings
    mode = _configured(repo, settings)
    if mode == "auto":
        checks = policy.latest_checks((pr_info or {}).get("statusCheckRollup"))
        mode = "trunk" if settings.get("trunk") or any(map(_trunk, checks)) else "direct"
    if mode in TRUNK_MODES:
        env_override = _env_trunk_direct()
        direct = env_override if env_override is not None else (mode == "trunk-direct" or _configured_trunk_direct(repo, settings))
        return "trunk-direct" if direct else "trunk"
    return mode if mode == "github" else "direct"


def _is_trunk_merge_line(line: str) -> bool:
    return " ".join(line.split()) in _TRUNK_COMMANDS


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _item_sha(item: dict) -> str:
    return str(item.get("headRefOid") or item.get("head_sha") or item.get("commit_id") or "").strip().lower()


def _comments_for_head(info: dict, head_sha: str) -> list[dict]:
    target_sha = head_sha.strip().lower()
    raw_commits = info.get("commits")
    commits = raw_commits if isinstance(raw_commits, list) else []
    head_ts: datetime | None = None
    all_ts: list[datetime] = []
    for commit in commits:
        if not isinstance(commit, dict):
            continue
        ts = _parse_ts(commit.get("committedDate"))
        if ts is not None:
            all_ts.append(ts)
            if str(commit.get("oid") or "").strip().lower() == target_sha:
                head_ts = ts
    since = max(all_ts) if (head_ts is not None and all_ts) else head_ts
    scoped: list[dict] = []
    for comment in info.get("comments") or []:
        if not isinstance(comment, dict):
            continue
        sha = _item_sha(comment)
        if sha:
            if sha == target_sha:
                scoped.append(comment)
            continue
        created = _parse_ts(comment.get("createdAt"))
        if created is None:
            if not comment.get("createdAt"):
                scoped.append(comment)
            continue
        if since is not None and created >= since:
            scoped.append(comment)
    return scoped


def already_queued_trunk(comments: list[dict], head_sha: str) -> bool:
    """Accept current-head check contexts and comments scoped to this head by the caller."""
    target_sha = head_sha.strip().lower()
    for item in comments:
        sha = _item_sha(item)
        if sha and sha != target_sha:
            continue
        if _trunk(item) and (item.get("status") or item.get("state")) in ("PENDING", "QUEUED", "IN_PROGRESS", "RUNNING"):
            return True
        if any(_is_trunk_merge_line(line) for line in (item.get("body") or "").splitlines()):
            return True
    return False


def trunk_running(info: dict, sha: str) -> bool:
    return info.get("headRefOid") == sha and already_queued_trunk(policy.latest_checks(info.get("statusCheckRollup")), sha)


def land(repo: str, pr: int, sha: str, cwd: str, *, run: Callable, view: Callable,
         mode: str | None = None, pr_info: dict | None = None) -> dict[str, Any]:
    """The caller has verified ownership and CI. A failed queue operation never retries with --admin."""
    target = [str(pr), "-R", repo]
    if mode is not None:
        mode = _normalize_mode(mode)
    if mode is None or mode == "auto":
        settings = config.settings()
        if mode == "auto":
            mq = settings.get("merge_queue")
            if isinstance(mq, dict) and "trunk_direct" in mq:
                settings = {**settings, "merge_queue": {"default": "auto", "trunk_direct": mq["trunk_direct"]}}
            else:
                settings = {**settings, "merge_queue": "auto"}
        if _configured(repo, settings) == "auto" and pr_info is None:
            pr_info = view(["pr", "view", *target, "--json", "headRefOid,statusCheckRollup"], cwd)
            if not isinstance(pr_info, dict) or pr_info.get("headRefOid") != sha:
                return dict(ok=False, queued=False, queue="auto", commit="", reason="Could not verify queue status for this head")
        mode = mode_for(repo, settings, pr_info)
    result: dict[str, Any] = dict(ok=False, queued=False, queue=mode, commit="", reason="")
    if mode in TRUNK_MODES:
        if pr_info and trunk_running(pr_info, sha):
            return {**result, "ok": True, "queued": True, "already": True}
        with _TRUNK_LOCK:
            info = view(["pr", "view", *target, "--json", "headRefOid,comments,commits,statusCheckRollup"], cwd)
            if not isinstance(info, dict) or info.get("headRefOid") != sha or not isinstance(info.get("comments"), list):
                return {**result, "reason": "Could not verify Trunk comments for the requested head"}
            comments = _comments_for_head(info, sha)
            checks = policy.latest_checks(info.get("statusCheckRollup"))
            if already_queued_trunk(comments + checks, sha):
                return {**result, "ok": True, "queued": True, "already": True}
            command = "/trunk merge --direct" if mode == "trunk-direct" else "/trunk merge"
            rc, out = run(["pr", "comment", *target, "--body", command], cwd)
    elif mode in ("github", "direct"):
        flags = ["--auto", "--squash"] if mode == "github" else ["--admin", "--merge"]
        if mode == "direct" and pr_info and pr_info.get("ordinary"):
            flags = ["--merge"]
        rc, out = run(["pr", "merge", *target, *flags, "--match-head-commit", sha], cwd)
    else:
        return {**result, "reason": "Unknown merge queue"}
    if rc:
        return {**result, "reason": "GitHub refused the merge: " + " ".join(out.split())[-300:]}
    if mode == "direct":
        for attempt in range(3):
            info = view(["pr", "view", *target, "--json", "mergeCommit,state"], cwd)
            oid = (info.get("mergeCommit") or {}).get("oid") if isinstance(info, dict) else ""
            if oid:
                result["commit"] = str(oid)
                break
            if attempt < 2:
                time.sleep(2)
    return {**result, "ok": True, "queued": mode != "direct"}

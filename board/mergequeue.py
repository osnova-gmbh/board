"""Land a checked head directly or hand it to the configured merge queue."""
import os
import threading
import time
from collections.abc import Callable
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
                parsed = _parse_bool(matched)
                return bool(matched) if parsed is None else parsed
        default = raw.get("default", False)
        parsed = _parse_bool(default)
        return bool(default) if parsed is None else parsed
    if raw is not None:
        parsed = _parse_bool(raw)
        return bool(raw) if parsed is None else parsed
    return False


def trunk_direct_for(repo: str, settings: dict | None = None) -> bool:
    """Whether Trunk queueing for this repo should post `/trunk merge --direct`."""
    env_override = _parse_bool(os.getenv("BOARD_TRUNK_DIRECT"))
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
        env_override = _parse_bool(os.getenv("BOARD_TRUNK_DIRECT"))
        direct = env_override if env_override is not None else (mode == "trunk-direct" or _configured_trunk_direct(repo, settings))
        return "trunk-direct" if direct else "trunk"
    return mode if mode == "github" else "direct"


def _is_trunk_merge_line(line: str) -> bool:
    return " ".join(line.split()) in _TRUNK_COMMANDS


def already_queued_trunk(comments: list[dict], head_sha: str) -> bool:
    """Accept current-head check contexts and comments scoped to this head by the caller."""
    for item in comments:
        sha = item.get("headRefOid") or item.get("head_sha") or item.get("commit_id")
        if sha and sha != head_sha:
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
            since = next((c.get("committedDate", "") for c in info.get("commits", []) if c.get("oid") == sha), "")
            comments = [c for c in info["comments"] if not c.get("createdAt") or c["createdAt"] >= since]
            checks = policy.latest_checks(info.get("statusCheckRollup"))
            if already_queued_trunk(comments + checks, sha):
                return {**result, "ok": True, "queued": True, "already": True}
            command = "/trunk merge --direct" if mode == "trunk-direct" else "/trunk merge"
            rc, out = run(["pr", "comment", *target, "--body", command], cwd)
    elif mode in ("github", "direct"):
        flags = ["--auto", "--squash"] if mode == "github" else ["--admin", "--merge"]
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

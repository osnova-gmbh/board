"""Land a checked head directly or hand it to the configured merge queue."""
import json
import os
import pathlib
import re
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from . import config, policy

# Serialize the read/comment pair across cloud workers. Never hold store.lock during gh calls.
_TRUNK_LOCK = threading.Lock()
_MISSING = object()
TRUNK_MODES = ("trunk", "trunk-direct")
_TRUNK_COMMANDS = frozenset({"/trunk merge", "/trunk merge --direct"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_RECEIPT_MARKER_RE = re.compile(r"board-trunk-sha:\s*([0-9a-f]{40})\b", re.IGNORECASE)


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
    value: Any = settings.get("merge_queue", "direct")
    if isinstance(value, dict):
        repos = value.get("repos")
        if not isinstance(repos, dict):
            repos = {}
        matched = next((v for k, v in repos.items() if k.lower() == repo.lower()), _MISSING)
        if matched is not _MISSING:
            value = "" if matched is None else matched
        else:
            default = value.get("default", "direct")
            value = "" if default is None else default
    elif value is None:
        value = ""
    return _normalize_mode(os.getenv("BOARD_MERGE_QUEUE") or str(value))


def _configured_trunk_direct(repo: str, settings: dict) -> bool:
    mq = settings.get("merge_queue")
    raw = mq.get("trunk_direct") if isinstance(mq, dict) and "trunk_direct" in mq else settings.get("trunk_direct")
    if isinstance(raw, dict):
        repos = raw.get("repos")
        if isinstance(repos, dict):
            matched = next((v for k, v in repos.items() if k.lower() == repo.lower()), _MISSING)
            if matched is not _MISSING:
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


def _receipts_file() -> pathlib.Path:
    return config.DATA / "trunk-queue-receipts.json"


def _receipt_key(repo: str, pr: int) -> str:
    return f"{repo.strip().lower()}#{int(pr)}"


def _load_receipts() -> dict[str, dict[str, Any]]:
    path = _receipts_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _record_receipt(repo: str, pr: int, sha: str, command: str) -> None:
    path = _receipts_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    receipts = _load_receipts()
    receipts[_receipt_key(repo, pr)] = {
        "sha": sha.strip().lower(),
        "command": command,
        "queuedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(receipts, handle, sort_keys=True)
        os.replace(tmp_name, path)
    except Exception:
        pathlib.Path(tmp_name).unlink(missing_ok=True)
        raise


def _item_sha(item: dict[str, Any]) -> str:
    for key in ("headRefOid", "head_sha", "commit_id", "sha"):
        raw = str(item.get(key) or "").strip().lower()
        if raw:
            return raw
    match = _RECEIPT_MARKER_RE.search(str(item.get("body") or ""))
    return match.group(1).lower() if match else ""


def _has_trunk_command(comments: list[dict[str, Any]]) -> bool:
    return any(
        any(_is_trunk_merge_line(line) for line in (item.get("body") or "").splitlines())
        for item in comments
    )


def _verified_receipts(repo: str, pr: int, comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return durable SHA receipts corroborated by a live Trunk merge comment on the PR."""
    if not _has_trunk_command(comments):
        return []
    rec = _load_receipts().get(_receipt_key(repo, pr))
    if not isinstance(rec, dict):
        return []
    rec_sha = str(rec.get("sha") or "").strip().lower()
    rec_cmd = str(rec.get("command") or "").strip()
    if not _HEX_SHA_RE.fullmatch(rec_sha) or not _is_trunk_merge_line(rec_cmd):
        return []
    return [{"headRefOid": rec_sha, "body": rec_cmd}]


def already_queued_trunk(comments: list[dict[str, Any]], head_sha: str) -> bool:
    """Return True only for verifiable head-SHA evidence: active trunk-merge check or SHA-bound command receipt."""
    target_sha = head_sha.strip().lower()
    if not target_sha:
        return False
    for item in comments:
        if not isinstance(item, dict):
            continue
        sha = _item_sha(item)
        if sha and sha != target_sha:
            continue
        if _trunk(item) and (item.get("status") or item.get("state")) in ("PENDING", "QUEUED", "IN_PROGRESS", "RUNNING"):
            return True
        if sha == target_sha and any(_is_trunk_merge_line(line) for line in (item.get("body") or "").splitlines()):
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
            info = view(["pr", "view", *target, "--json", "headRefOid,comments,statusCheckRollup"], cwd)
            if not isinstance(info, dict) or info.get("headRefOid") != sha or not isinstance(info.get("comments"), list):
                return {**result, "reason": "Could not verify Trunk comments for the requested head"}
            raw_comments = [c for c in info["comments"] if isinstance(c, dict)]
            receipts = _verified_receipts(repo, pr, raw_comments)
            checks = policy.latest_checks(info.get("statusCheckRollup"))
            if already_queued_trunk(raw_comments + receipts + checks, sha):
                return {**result, "ok": True, "queued": True, "already": True}
            command = "/trunk merge --direct" if mode == "trunk-direct" else "/trunk merge"
            rc, out = run(["pr", "comment", *target, "--body", command], cwd)
            if not rc:
                _record_receipt(repo, pr, sha, command)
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

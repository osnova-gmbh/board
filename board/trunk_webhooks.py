"""Trunk Merge Queue webhooks (Svix HMAC-SHA256) and offline REST reconciler.

Hybrid Ramp / Trunk pattern for both local and cloud threads:
  1. Event-driven fast path: POST /webhooks/trunk verifies Svix signatures
     (svix-id, svix-timestamp, svix-signature; 300s replay window; constant-time
     compare; fail closed when unconfigured or invalid), deduplicates deliveries
     idempotently by svix-id and PR/head/action state, and handles:
       - pull_request.queued: record queued state so the owning thread sits in
         waiting (not needs you).
       - pull_request.removed / pull_request.failed / ejection: extract the
         failure reason and temporary testing PR URL/number, then wake the
         owning thread (or escalate to ORCH if already done or bloated).
       - pull_request.merged: mark the PR merged on the owning thread and
         immediately trigger startwhen/waits checks without waiting for a poll.
  2. Offline safety net: on startup and every trunk_reconcile_minutes (default
     15 min), ONLY when threads have tracked open queued PRs, query canonical
     PR/check/comment status via gh (and optional Trunk API) to self-heal
     webhooks missed while Board was offline.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from . import config, events, fence, ghcalls, mergequeue, ownbranches, policy, startwhen, status, store, textrules, threads, waits

REPLAY_WINDOW_S = 300
DEFAULT_RECONCILE_MINUTES = 15
DEFAULT_MAX_THREAD_TURNS = 40
MAX_DELIVERIES_KEPT = 2000
MAX_PR_EVENTS_KEPT = 2000
DELIVERY_TTL_S = 7 * 86400
RECONCILE_TIMEOUT_S = 30

TRUNK_PARK_WHY = "waiting for Trunk Merge Queue"

_PR_URL_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)\b", re.I)
_TRUNK_URL_RE = re.compile(r"https://app\.trunk\.io/[A-Za-z0-9_./%-]+", re.I)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_TEMP_PR_TEXT_RE = re.compile(
    r"(?i)(?:testing\s+(?:on\s+)?PR|temp(?:orary)?\s+(?:testing\s+)?PR|draft\s+PR|trunk-merge/pr-\d+[^\n]*?#)"
    r"\s*(?:\[#(\d+)\]\((https?://(?:www\.)?github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+)\)|#(\d+))"
)
_HASH_PR_RE = re.compile(r"(?<!\w)#(\d{1,7})\b")
_TRUNK_CHECK_RE = re.compile(r"(?i)^(?:trunk-merge|trunk merge queue\b)")
_TRUNK_REMOVED_TEXT_RE = re.compile(
    r"(?i)(?:removed from the merge queue|failed to merge|could not be merged|ejected from|merge queue failure|❌)"
)
_TRUNK_QUEUED_TEXT_RE = re.compile(
    r"(?i)(?:running tests on this pull request|waiting to start tests|submitted to the merge queue|queued for merge|testing on PR|🧪|⏳)"
)
_TRUNK_AUTHORS = frozenset({"trunk-io", "trunk-io[bot]", "trunk[bot]"})
_FAIL_CONCLUSIONS = frozenset({"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR", "STALE"})
_ACTIVE_STATUSES = frozenset({"PENDING", "QUEUED", "IN_PROGRESS", "RUNNING", "WAITING", "REQUESTED"})

_MERGED_EVENTS = frozenset({
    "pull_request.merged",
    "pr.merged",
    "merge_queue.pull_request.merged",
    "merged",
})
_REMOVED_EVENTS = frozenset({
    "pull_request.removed",
    "pull_request.failed",
    "pull_request.ejected",
    "pull_request.dequeued",
    "pull_request.canceled",
    "pull_request.cancelled",
    "pull_request.test_failed",
    "pull_request.testing_failed",
    "pr.removed",
    "pr.failed",
    "pr.ejected",
    "merge_queue.pull_request.removed",
    "merge_queue.pull_request.failed",
    "merge_queue.pull_request.ejected",
    "removed",
    "failed",
    "ejected",
})
_QUEUED_EVENTS = frozenset({
    "pull_request.queued",
    "pull_request.entered_queue",
    "pull_request.enqueued",
    "pull_request.submitted",
    "pull_request.testing",
    "pull_request.pending",
    "pr.queued",
    "pr.submitted",
    "merge_queue.pull_request.queued",
    "queued",
})

_reconcile_busy = threading.Lock()
# In-memory counts of rejected (401) webhook deliveries by reason, since this process started; never persisted.
REJECTED: dict[str, int] = {}
_rejected_lock = threading.Lock()
_process_lock = threading.Lock()


def _default_view(repo: str, pr: int) -> dict[str, Any] | None:
    """Read canonical PR state, commits, checks, and comments from GitHub via ghcalls."""
    data = ghcalls.json_call(
        "trunk_webhooks",
        [
            "pr", "view", str(pr), "-R", repo, "--json",
            "number,state,headRefName,headRefOid,url,createdAt,updatedAt,closedAt,mergedAt,mergeCommit,commits,comments,statusCheckRollup",
        ],
        timeout=RECONCILE_TIMEOUT_S,
        ttl=0,
    )
    return data if isinstance(data, dict) else None


# Tests may replace VIEW(repo, pr) -> dict | None, CLOCK() -> float, and REPO_OF(cwd) -> str.
VIEW: Callable[[str, int], dict[str, Any] | None] = _default_view
CLOCK: Callable[[], float] = time.time
REPO_OF: Callable[[str], str] = policy.repo_identity
BRANCHES: Callable[[str], frozenset[str]] = ownbranches.of
RECONCILE_BACKGROUND = True


def _box() -> dict[str, Any]:
    """Persistent state box under store.state['trunkWebhooks']. Call under store.lock."""
    b = store.state.setdefault("trunkWebhooks", {})
    if not isinstance(b, dict):
        b = {}
        store.state["trunkWebhooks"] = b
    for key in ("deliveries", "prEvents", "tracked"):
        if not isinstance(b.get(key), dict):
            b[key] = {}
    return b


def webhook_secret(settings: dict[str, Any] | None = None) -> str:
    """Configured Svix webhook secret from env BOARD_TRUNK_WEBHOOK_SECRET or board-settings.json."""
    env_val = (os.environ.get("BOARD_TRUNK_WEBHOOK_SECRET") or "").strip()
    if env_val:
        return env_val
    cfg = config.settings() if settings is None else settings
    if not isinstance(cfg, dict):
        return ""
    direct = cfg.get("trunk_webhook_secret")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for section_key, field_key in (("trunk_webhooks", "secret"), ("merge_queue", "webhook_secret"), ("merge_queue", "trunk_webhook_secret")):
        sec = cfg.get(section_key)
        if isinstance(sec, dict):
            val = sec.get(field_key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def parse_reconcile_minutes(raw: Any) -> float:
    if raw is False:
        return 0.0
    try:
        mins = float(str(raw).strip())
    except ValueError:
        return DEFAULT_RECONCILE_MINUTES
    return max(0.0, mins) if math.isfinite(mins * 60) else DEFAULT_RECONCILE_MINUTES


def saved_reconcile_minutes(cfg: dict[str, Any]) -> float:
    """Read the file value independently of any environment override."""
    if "trunk_reconcile_minutes" in cfg:
        return parse_reconcile_minutes(cfg["trunk_reconcile_minutes"])
    for key in ("trunk_webhooks", "merge_queue"):
        section = cfg.get(key)
        if isinstance(section, dict) and "reconcile_minutes" in section:
            return parse_reconcile_minutes(section["reconcile_minutes"])
    return DEFAULT_RECONCILE_MINUTES


def reconcile_interval_s(settings: dict[str, Any] | None = None) -> float:
    """Periodic reconciliation interval in seconds (0 disables periodic reconciliation)."""
    override = os.environ.get("BOARD_TRUNK_RECONCILE_MINUTES", "").strip()
    if override:
        return parse_reconcile_minutes(override) * 60.0
    return saved_reconcile_minutes(config.settings() if settings is None else settings) * 60.0


def max_thread_turns(settings: dict[str, Any] | None = None) -> int:
    """Answered turn threshold above which an ejected PR escalates instead of waking the bloated thread."""
    cfg = config.settings() if settings is None else settings
    raw = cfg.get("trunk_max_thread_turns") if isinstance(cfg, dict) else None
    try:
        val = int(raw) if raw is not None else DEFAULT_MAX_THREAD_TURNS
    except (TypeError, ValueError):
        return DEFAULT_MAX_THREAD_TURNS
    return max(1, val)


def _decode_svix_secret(secret: str) -> bytes | None:
    s = secret.strip()
    if not s:
        return None
    if s.startswith("whsec_"):
        b64 = s[len("whsec_"):]
        if not b64:
            return None
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            key = base64.b64decode(padded, validate=True)
        except (binascii.Error, ValueError):
            return None
        return key if key else None
    return s.encode("utf-8")


def sign_svix(raw_body: bytes, secret: str, *, svix_id: str, svix_timestamp: int | str) -> dict[str, str]:
    """Build standard Svix headers (svix-id, svix-timestamp, svix-signature) for raw_body."""
    key = _decode_svix_secret(secret)
    if not key:
        raise ValueError("invalid webhook secret")
    ts_str = str(svix_timestamp).strip()
    signed = svix_id.encode("utf-8") + b"." + ts_str.encode("utf-8") + b"." + raw_body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    sig = base64.b64encode(digest).decode("ascii")
    return {
        "svix-id": svix_id,
        "svix-timestamp": ts_str,
        "svix-signature": f"v1,{sig}",
    }


def _get_header(headers: Any, name: str) -> str:
    """Case-insensitive header lookup supporting both dict and http.client.HTTPMessage."""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
    target = name.lower()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v).strip()
    return ""


def verify_svix_signature(
    raw_body: bytes,
    headers: Any,
    *,
    secret: str | None = None,
    now_s: float | None = None,
    tolerance_s: int = REPLAY_WINDOW_S,
) -> tuple[bool, str]:
    """Verify Svix HMAC-SHA256 webhook signature (fail closed).

    Checks:
      - Secret configured and decodable
      - svix-id, svix-timestamp, svix-signature headers present
      - svix-timestamp integer within +/- tolerance_s (default 300s) of now_s
      - At least one v1,<base64> token matches HMAC-SHA256(key, "{id}.{ts}.{body}") in constant time
    """
    sec = webhook_secret() if secret is None else secret
    key = _decode_svix_secret(sec)
    if not key:
        return False, "webhook secret not configured"
    svix_id = _get_header(headers, "svix-id")
    svix_ts = _get_header(headers, "svix-timestamp")
    svix_sig = _get_header(headers, "svix-signature")
    if not svix_id or not svix_ts or not svix_sig:
        return False, "missing required svix signature headers"
    if not re.fullmatch(r"-?\d+", svix_ts):
        return False, "invalid svix-timestamp"
    ts_int = int(svix_ts)
    now_val = CLOCK() if now_s is None else now_s
    if abs(now_val - ts_int) > tolerance_s:
        return False, "svix-timestamp outside replay window"
    signed = svix_id.encode("utf-8") + b"." + svix_ts.encode("utf-8") + b"." + raw_body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")
    for token in svix_sig.split():
        version, sep, candidate = token.partition(",")
        if sep and version == "v1" and candidate and hmac.compare_digest(candidate, expected):
            return True, ""
    return False, "invalid svix signature"


def _canonical_action(raw_event: str) -> str:
    ev = raw_event.strip().lower().replace("-", "_").replace(":", ".")
    if ev in _MERGED_EVENTS:
        return "merged"
    if ev in _REMOVED_EVENTS:
        return "removed"
    if ev in _QUEUED_EVENTS:
        return "queued"
    if ev.endswith(".merged"):
        return "merged"
    if ev.endswith((".removed", ".failed", ".ejected", ".dequeued", ".canceled", ".cancelled")):
        return "removed"
    if ev.endswith((".queued", ".enqueued", ".submitted", ".entered_queue")):
        return "queued"
    return ""


def _extract_repo(obj: Any) -> str:
    if isinstance(obj, str):
        s = obj.strip()
        m = _PR_URL_RE.search(s)
        if m:
            return m.group(1)
        m2 = re.search(r"https?://(?:www\.)?github\.com/([\w.-]+/[\w.-]+)", s, re.I)
        if m2:
            return m2.group(1).removesuffix(".git")
        if re.fullmatch(r"[\w.-]+/[\w.-]+", s):
            return s
        return ""
    if isinstance(obj, dict):
        full = obj.get("full_name") or obj.get("fullName") or obj.get("repo") or obj.get("repository")
        if isinstance(full, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", full.strip()):
            return full.strip()
        owner = obj.get("owner")
        if isinstance(owner, dict):
            owner = owner.get("login") or owner.get("name")
        name = obj.get("name")
        if isinstance(owner, str) and isinstance(name, str) and owner.strip() and name.strip():
            return f"{owner.strip()}/{name.strip()}"
        for url_key in ("html_url", "url", "repositoryUrl", "repository_url"):
            u = obj.get(url_key)
            if isinstance(u, str):
                got = _extract_repo(u)
                if got:
                    return got
    return ""


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    s = str(value).strip().lstrip("#")
    if s.isdigit():
        n = int(s)
        return n if n > 0 else None
    return None


def _valid_sha(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    s = value.strip().lower()
    return s if _SHA_RE.fullmatch(s) else ""


def _parse_event_ts(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        # Convert millisecond epoch timestamps if present
        return val / 1000.0 if val > 1e12 else (val if val > 0 else None)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            val = float(s)
            return val / 1000.0 if val > 1e12 else (val if val > 0 else None)
        ts = store.ts(s)
        return ts if ts > 0 else None
    return None


def _extract_temp_pr(repo: str, *sources: Any) -> tuple[int | None, str]:
    """Extract canonical temporary testing PR (number, url) from structured fields or reason text."""
    temp_num: int | None = None
    temp_url = ""
    for src in sources:
        if isinstance(src, dict):
            for key in ("temp_pr", "testing_pr", "test_pr", "merge_pr", "draft_pr",
                        "temporary_pr", "temporary_testing_pr", "testingPullRequest", "tempPullRequest"):
                val = src.get(key)
                if isinstance(val, dict):
                    temp_num = temp_num or _to_int(val.get("number") or val.get("pr_number") or val.get("id"))
                    u = str(val.get("html_url") or val.get("url") or "").strip()
                    m = _PR_URL_RE.search(u) if u else None
                    if m:
                        temp_url = temp_url or m.group(0)
                        temp_num = temp_num or int(m.group(2))
                elif isinstance(val, str):
                    m = _PR_URL_RE.search(val)
                    if m:
                        temp_url = temp_url or m.group(0)
                        temp_num = temp_num or int(m.group(2))
                    else:
                        temp_num = temp_num or _to_int(val)
                elif isinstance(val, int) and not isinstance(val, bool):
                    temp_num = temp_num or (val if val > 0 else None)
            for key in ("temp_pr_number", "testing_pr_number", "test_pr_number", "testingPrNumber", "tempPrNumber"):
                temp_num = temp_num or _to_int(src.get(key))
            for key in ("temp_pr_url", "testing_pr_url", "test_pr_url", "testingPrUrl", "tempPrUrl"):
                u = str(src.get(key) or "").strip()
                m = _PR_URL_RE.search(u) if u else None
                if m:
                    temp_url = temp_url or m.group(0)
                    temp_num = temp_num or int(m.group(2))
        elif isinstance(src, str) and src.strip():
            m = _TEMP_PR_TEXT_RE.search(src)
            if m:
                if m.group(1):
                    temp_num = temp_num or int(m.group(1))
                if m.group(2):
                    temp_url = temp_url or m.group(2)
                if m.group(3):
                    temp_num = temp_num or int(m.group(3))
            if not temp_url:
                for mu in _PR_URL_RE.finditer(src):
                    num = int(mu.group(2))
                    if temp_num is None or num == temp_num:
                        temp_url = mu.group(0)
                        temp_num = temp_num or num
                        break
    temp_num = _to_int(temp_num)
    if not temp_num:
        return None, ""
    if not temp_url and repo and _REPO_RE.fullmatch(repo):
        temp_url = f"https://github.com/{repo}/pull/{temp_num}"
    return temp_num, temp_url


def parse_event(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Trunk Merge Queue webhook payload into a canonical event dict."""
    raw_event = str(payload.get("type") or payload.get("event") or payload.get("event_type") or "").strip()
    action = _canonical_action(raw_event)
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_inner = payload.get("payload")
    inner: dict[str, Any] = raw_inner if isinstance(raw_inner, dict) else {}
    pr_obj: dict[str, Any] = {}
    for container in (data, inner, payload):
        for k in ("pull_request", "pullRequest", "pr"):
            cand = container.get(k)
            if isinstance(cand, dict):
                pr_obj = cand
                break
        if pr_obj:
            break

    repo = ""
    for candidate in (
        data.get("repository"), data.get("repo"),
        inner.get("repository"), inner.get("repo"),
        payload.get("repository"), payload.get("repo"),
        pr_obj.get("repository"), pr_obj.get("repo"),
        pr_obj.get("html_url"), pr_obj.get("url"),
        data.get("repositoryUrl"), data.get("repository_url"),
        payload.get("repositoryUrl"), payload.get("repository_url"),
    ):
        repo = _extract_repo(candidate)
        if repo:
            break
    if not repo:
        # Handle {"owner": "...", "repo": "..."} flat layout
        for container in (data, inner, payload, pr_obj):
            o = container.get("owner") or container.get("repo_owner")
            n = container.get("repo_name") or container.get("repo") or container.get("name")
            if isinstance(o, str) and isinstance(n, str) and o.strip() and n.strip() and "/" not in n:
                cand_repo = f"{o.strip()}/{n.strip()}"
                if _REPO_RE.fullmatch(cand_repo):
                    repo = cand_repo
                    break
    if repo and not _REPO_RE.fullmatch(repo):
        repo = ""

    pr_num: int | None = None
    for candidate in (
        pr_obj.get("number"), pr_obj.get("pr_number"), pr_obj.get("prNumber"),
        data.get("pr_number"), data.get("pull_request_number"), data.get("pullRequestNumber"), data.get("number"),
        inner.get("pr_number"), inner.get("number"),
        payload.get("pr_number"), payload.get("pull_request_number"), payload.get("number"),
    ):
        pr_num = _to_int(candidate)
        if pr_num:
            break
    if not pr_num:
        for url_str in (pr_obj.get("html_url"), pr_obj.get("url"), data.get("pr_url"), payload.get("pr_url")):
            if isinstance(url_str, str):
                m = _PR_URL_RE.search(url_str)
                if m:
                    repo = repo or m.group(1)
                    pr_num = int(m.group(2))
                    break

    raw_head = pr_obj.get("head")
    head_obj: dict[str, Any] = raw_head if isinstance(raw_head, dict) else {}
    head_sha = ""
    for candidate in (
        pr_obj.get("head_sha"), pr_obj.get("headSha"), pr_obj.get("headRefOid"), pr_obj.get("sha"),
        head_obj.get("sha"),
        data.get("head_sha"), data.get("headSha"), data.get("headRefOid"), data.get("sha"), data.get("commit_sha"),
        inner.get("head_sha"), inner.get("sha"),
        payload.get("head_sha"), payload.get("sha"),
    ):
        head_sha = _valid_sha(candidate)
        if head_sha:
            break

    branch = ""
    for candidate in (
        pr_obj.get("head_branch"), pr_obj.get("headBranch"), pr_obj.get("headRefName"), pr_obj.get("branch"),
        head_obj.get("ref"),
        data.get("head_branch"), data.get("head_ref"), data.get("branch"),
        inner.get("branch"), payload.get("branch"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            branch = " ".join(candidate.split())[:200]
            break

    merge_commit = ""
    for candidate in (
        pr_obj.get("merge_commit_sha"), pr_obj.get("mergeCommitSha"),
        (pr_obj.get("mergeCommit") or {}).get("oid") if isinstance(pr_obj.get("mergeCommit"), dict) else "",
        data.get("merge_commit_sha"), data.get("mergeCommitSha"), data.get("merge_sha"),
        inner.get("merge_commit_sha"), payload.get("merge_commit_sha"),
    ):
        merge_commit = _valid_sha(candidate)
        if merge_commit:
            break

    event_ts: float | None = None
    for container in (data, inner, payload, pr_obj):
        for key in ("occurred_at", "occurredAt", "event_time", "eventTime", "timestamp", "created_at", "createdAt", "updated_at", "updatedAt"):
            event_ts = _parse_event_ts(container.get(key))
            if event_ts is not None:
                break
        if event_ts is not None:
            break

    reason = ""
    for container in (data, inner, pr_obj, payload):
        for key in ("reason", "failure_reason", "failureReason", "removal_reason", "removalReason",
                    "error", "message", "status_message", "details"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                reason = val.strip()
                break
            if isinstance(val, dict):
                sub = val.get("message") or val.get("reason") or val.get("description") or val.get("code")
                if isinstance(sub, str) and sub.strip():
                    reason = sub.strip()
                    break
        if reason:
            break

    trunk_url = ""
    for container in (data, inner, pr_obj, payload):
        for key in ("trunk_url", "trunkUrl", "details_url", "detailsUrl", "dashboard_url", "url"):
            val = container.get(key)
            if isinstance(val, str):
                mt = _TRUNK_URL_RE.search(val)
                if mt:
                    trunk_url = mt.group(0)
                    break
        if trunk_url:
            break
    if not trunk_url and reason:
        mt = _TRUNK_URL_RE.search(reason)
        if mt:
            trunk_url = mt.group(0)

    failed_checks: list[str] = []
    for container in (data, inner, pr_obj, payload):
        raw_checks = container.get("failed_checks") or container.get("failedChecks") or container.get("checks")
        if isinstance(raw_checks, list):
            for item in raw_checks:
                if isinstance(item, str) and item.strip():
                    failed_checks.append(item.strip())
                elif isinstance(item, dict):
                    concl = str(item.get("conclusion") or item.get("status") or item.get("state") or "").upper()
                    name = str(item.get("name") or item.get("context") or "").strip()
                    if name and (not concl or concl in _FAIL_CONCLUSIONS or concl == "FAILED"):
                        failed_checks.append(name)
            if failed_checks:
                break

    temp_pr, temp_pr_url = _extract_temp_pr(repo, data, inner, pr_obj, payload, reason)
    if temp_pr == pr_num:
        # Don't mistake the main PR itself for the temporary testing PR.
        temp_pr, temp_pr_url = None, ""

    return {
        "raw_event": raw_event,
        "action": action,
        "repo": repo,
        "pr": pr_num,
        "head_sha": head_sha,
        "branch": branch,
        "merge_commit": merge_commit,
        "event_ts": event_ts,
        "pr_times": {camel: pr_obj.get(camel) or pr_obj.get(snake) for camel, snake in (
            ("createdAt", "created_at"),
            ("updatedAt", "updated_at"),
            ("mergedAt", "merged_at"),
        )},
        "checks": None,
        "reason": reason,
        "temp_pr": temp_pr,
        "temp_pr_url": temp_pr_url,
        "trunk_url": trunk_url,
        "failed_checks": list(dict.fromkeys(failed_checks))[:20],
    }


def _pr_key(repo: str, pr: int) -> str:
    return f"{repo.lower()}#{pr}"


def _thread_mentions_pr(tid: str, repo_lower: str, pr: int) -> bool:
    """True when tid's own work messages/answers mention repo#pr (excluding waitFor/startWhen dependencies). Call under store.lock."""
    from .plugins.core.orchestration import rounds
    t = store.state["threads"].get(tid) or {}
    if t.get("startWhen"):
        return False
    bound = t.get("pr")
    if isinstance(bound, dict) and str(bound.get("repo") or "").lower() == repo_lower and int(bound.get("number") or bound.get("pr") or 0) == pr:
        return True
    tq = t.get("trunkQueue")
    if isinstance(tq, dict) and str(tq.get("repo") or "").lower() == repo_lower and int(tq.get("pr") or 0) == pr:
        return True
    # Only count the thread's own answers/done/left (not waitFor/startWhen dependencies or unrelated inbound prompts)
    texts = [str(t.get("done") or ""), str(t.get("left") or "")]
    for m in store.state["messages"]:
        if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted" and not m.get("review"):
            texts.append(str(m.get("answer") or ""))
    joined = "\n".join(texts)
    for r, n in rounds.PR_URL.findall(joined):
        if r.lower() == repo_lower and int(n) == pr:
            return True
    if re.search(rf"(?i)\b{re.escape(repo_lower)}#{pr}\b", joined):
        return True
    return False


def _pick_unique(hits: list[tuple[str, dict[str, Any]]]) -> tuple[str, list[str]]:
    """Return (unique_tid, []) when unambiguous, or ('', candidate_ids) when >1 threads match."""
    if not hits:
        return "", []
    open_hits = [tid for tid, t in hits if t.get("status") != "done"]
    if len(open_hits) == 1:
        return open_hits[0], []
    if len(open_hits) > 1:
        return "", open_hits
    done_hits = [tid for tid, _t in hits]
    if len(done_hits) == 1:
        return done_hits[0], []
    return "", done_hits


def resolve_owner(repo: str, pr: int, *, branch: str = "") -> tuple[str, list[str]]:
    """Resolve (owning_tid, ambiguous_candidates) for repo#pr. Fails closed on ambiguity. Safe without store.lock."""
    repo_lower = repo.lower()
    key = _pr_key(repo, pr)

    with store.lock:
        box = _box()
        tracked = box["tracked"].get(key)
        tracked_tid = str(tracked.get("thread") or "") if isinstance(tracked, dict) else ""
        if tracked_tid and tracked_tid != "ORCH" and tracked_tid in store.state["threads"]:
            return tracked_tid, []

        candidates = [
            (tid, dict(t)) for tid, t in store.state["threads"].items()
            if isinstance(t, dict) and tid != "ORCH" and t.get("kind") not in ("review", "probe")
        ]
        ordered = sorted(
            candidates,
            key=lambda item: (0 if item[1].get("status") != "done" else 1, -(store.ts(item[1].get("updated")) or 0.0), item[0]),
        )
        by_tid = dict(ordered)

        # 1. Explicit trunkQueue or verified t['pr'] metadata on threads (fail closed if ambiguous)
        explicit_hits = [
            (tid, t) for tid, t in ordered
            if (
                isinstance(t.get("trunkQueue"), dict)
                and str(t["trunkQueue"].get("repo") or "").lower() == repo_lower
                and int(t["trunkQueue"].get("pr") or 0) == pr
            ) or (
                isinstance(t.get("pr"), dict)
                and t["pr"].get("verified") is True
                and str(t["pr"].get("repo") or "").lower() == repo_lower
                and int(t["pr"].get("number") or t["pr"].get("pr") or 0) == pr
            )
        ]
        if explicit_hits:
            return _pick_unique(explicit_hits)

        mention_hits = [(tid, t) for tid, t in ordered if _thread_mentions_pr(tid, repo_lower, pr)]

    # 2. Branch ownership via ownbranches (disk read outside store.lock)
    if branch and branch not in ("main", "master"):
        branch_hits: list[tuple[str, dict[str, Any]]] = []
        for tid, t in ordered:
            cwd = str(t.get("cwd") or "")
            if cwd and REPO_OF(cwd) not in ("", repo_lower):
                continue
            if branch in BRANCHES(tid):
                branch_hits.append((tid, t))
        if branch_hits:
            return _pick_unique(branch_hits)

    # 3. PR reference in answers/done/left (prefer matching repo; fail closed if ambiguous)
    if mention_hits:
        repo_matched = [
            (tid, by_tid[tid]) for tid, _t in mention_hits
            if str(by_tid[tid].get("cwd") or "") and REPO_OF(str(by_tid[tid].get("cwd") or "")) == repo_lower
        ]
        return _pick_unique(repo_matched or mention_hits)

    return "", []


def find_owning_thread(repo: str, pr: int, *, branch: str = "") -> str:
    """Resolve the unique owning thread (local or cloud) for repo#pr; '' when unknown or ambiguous."""
    owner, _ambiguous = resolve_owner(repo, pr, branch=branch)
    return owner


def _thread_turn_count(tid: str) -> int:
    """Count non-deleted, non-review answered turns on tid. Call under store.lock."""
    return sum(
        1 for m in store.state["messages"]
        if isinstance(m, dict)
        and m.get("thread") == tid
        and m.get("state") == "answered"
        and not m.get("review")
        and not m.get("compact")
    )


def _prune_box(box: dict[str, Any], now_s: float) -> None:
    """Keep persisted dedup maps bounded. Call under store.lock."""
    deliveries = box["deliveries"]
    if len(deliveries) > MAX_DELIVERIES_KEPT:
        cutoff = now_s - DELIVERY_TTL_S
        stale = [k for k, v in deliveries.items() if isinstance(v, dict) and float(v.get("ts") or 0) < cutoff]
        for k in stale:
            deliveries.pop(k, None)
        while len(deliveries) > MAX_DELIVERIES_KEPT:
            deliveries.pop(next(iter(deliveries)), None)
    pr_events = box["prEvents"]
    while len(pr_events) > MAX_PR_EVENTS_KEPT:
        pr_events.pop(next(iter(pr_events)), None)


def _dedup_key(
    repo: str,
    pr: int,
    head_sha: str,
    action: str,
    *,
    temp_pr: int | None = None,
    reason: str = "",
    queue_epoch: int = 0,
) -> str:
    base = _pr_key(repo, pr)
    if action == "merged":
        return f"{base}:merged"
    sha = head_sha.strip().lower()
    epoch_part = f":e{queue_epoch}" if action == "removed" else ""
    if sha:
        return f"{base}:{sha}:{action}{epoch_part}"
    extra = f"temp={temp_pr or ''}|r={hashlib.sha256(reason.encode('utf-8', 'replace')).hexdigest()[:12]}"
    return f"{base}:no-sha:{action}{epoch_part}:{extra}"


def record_queued(
    repo: str,
    pr: int,
    *,
    head_sha: str = "",
    branch: str = "",
    tid: str = "",
    source: str = "cloudmerge",
    trunk_url: str = "",
    temp_pr: int | None = None,
    temp_pr_url: str = "",
    park: bool = True,
    log: bool = True,
    event_ts: float | None = None,
    queue_epoch: int | None = None,
    superseded_heads: list[str] | None = None,
    ambiguous_owners: list[str] | None = None,
) -> dict[str, Any]:
    """Track an enqueued PR (from cloudmerge, webhook, or reconciler) and preserve queued waiting + testing PR details."""
    key = _pr_key(repo, pr)
    if tid:
        owner, amb = tid, []
    elif ambiguous_owners is not None:
        owner, amb = "", list(ambiguous_owners)
    else:
        owner, amb = resolve_owner(repo, pr, branch=branch)
    now_iso = store.now()
    parked = False
    clean_head = _valid_sha(head_sha)
    with store.lock:
        box = _box()
        prev = box["tracked"].get(key) if isinstance(box["tracked"].get(key), dict) else {}
        if prev.get("state") == "merged":
            return {"ok": True, "ignored": True, "reason": "already merged", "thread": owner}
        prev_head = str(prev.get("head") or "")
        same_head = not clean_head or not prev_head or clean_head == prev_head
        keep_temp_pr = temp_pr or (_to_int(prev.get("tempPr")) if same_head else None)
        keep_temp_url = temp_pr_url or (str(prev.get("tempPrUrl") or "") if same_head else "")
        keep_trunk_url = trunk_url or str(prev.get("trunkUrl") or "")
        superseded = list(superseded_heads if superseded_heads is not None else (prev.get("supersededHeads") or []))
        if clean_head and prev_head and clean_head != prev_head and prev_head not in superseded:
            superseded.append(prev_head)
        superseded = superseded[-20:]
        eff_epoch = int(queue_epoch if queue_epoch is not None else (prev.get("queueEpoch") or 0))
        if queue_epoch is None and prev.get("state") in ("removed", "failed"):
            eff_epoch += 1
        prev_ts = float(prev.get("lastEventTs") or 0.0)
        eff_ts = max(prev_ts, float(event_ts)) if event_ts is not None else prev_ts
        entry: dict[str, Any] = {
            **prev,
            "repo": repo,
            "pr": pr,
            "ref": f"{repo}#{pr}",
            "thread": owner or str(prev.get("thread") or ""),
            "head": clean_head or prev_head,
            "branch": branch or str(prev.get("branch") or ""),
            "state": "queued",
            "queuedAt": str(prev.get("queuedAt") or now_iso),
            "updatedAt": now_iso,
            "source": source,
            "queueEpoch": eff_epoch,
            "supersededHeads": superseded,
        }
        if eff_ts > 0:
            entry["lastEventTs"] = eff_ts
        if keep_trunk_url:
            entry["trunkUrl"] = keep_trunk_url
        if keep_temp_pr:
            entry["tempPr"] = keep_temp_pr
        if keep_temp_url:
            entry["tempPrUrl"] = keep_temp_url
        if amb:
            entry["ambiguousOwners"] = amb
        else:
            entry.pop("ambiguousOwners", None)
        box["tracked"][key] = entry

        t = store.state["threads"].get(owner) if owner else None
        if isinstance(t, dict) and t.get("status") != "done":
            tq = dict(t.get("trunkQueue") or {}) if isinstance(t.get("trunkQueue"), dict) else {}
            tq.update({
                "repo": repo,
                "pr": pr,
                "ref": f"{repo}#{pr}",
                "head": entry["head"],
                "branch": entry["branch"],
                "state": "queued",
                "queuedAt": entry["queuedAt"],
                "updatedAt": now_iso,
                "queueEpoch": eff_epoch,
            })
            if keep_trunk_url:
                tq["trunkUrl"] = keep_trunk_url
            if keep_temp_pr:
                tq["tempPr"] = keep_temp_pr
            if keep_temp_url:
                tq["tempPrUrl"] = keep_temp_url
            t["trunkQueue"] = tq
            status.bind_pr(t, repo, pr, branch=entry["branch"], head=entry["head"], state="OPEN", verified=True)
            t["updated"] = now_iso
            running = owner in store.procs or t.get("run") == "running" or any(
                isinstance(m, dict) and m.get("thread") == owner and m.get("state") in ("queued", "running", "steering")
                for m in store.state["messages"]
            )
            if park and not running and not t.get("startWhen"):
                t["status"] = "need"
                t["needs"] = ""
                t["complete"] = False
                note = f"Queued in Trunk Merge Queue ({repo}#{pr})"
                if keep_temp_pr:
                    note += f" (testing PR #{keep_temp_pr})"
                t["parked"] = {"note": textrules.short(fence.clean(note, "M0"), 240), "at": now_iso, "on": "outside", "why": TRUNK_PARK_WHY}
                parked = True
    if log:
        store.log_decision({
            "thread": owner or "BOARD",
            "decision": "trunk-pr-queued",
            "source": source,
            "repo": repo,
            "pr": pr,
            "head": clean_head,
            "temp_pr": keep_temp_pr,
            "parked": parked,
            **({"ambiguous_owners": amb} if amb else {}),
        })
    store.save_and_push()
    return {
        "ok": True,
        "action": "queued",
        "repo": repo,
        "pr": pr,
        "thread": owner,
        "parked": parked,
        "temp_pr": keep_temp_pr,
        "temp_pr_url": keep_temp_url,
        **({"ambiguous_owners": amb} if amb else {}),
    }


def _build_ejection_message(ev: dict[str, Any], *, is_cloud: bool) -> str:
    """Build a repair prompt for a Trunk Merge Queue ejection with ALL external fields fenced via board/fence.py."""
    repo = str(ev["repo"])
    pr = int(ev["pr"])
    head = _valid_sha(ev.get("head_sha"))
    branch = str(ev.get("branch") or "").strip()
    temp_pr = _to_int(ev.get("temp_pr"))
    temp_pr_url = str(ev.get("temp_pr_url") or "").strip()
    trunk_url = str(ev.get("trunk_url") or "").strip()
    reason = str(ev.get("reason") or "").strip()
    failed_checks = [str(c) for c in (ev.get("failed_checks") or []) if str(c).strip()]

    if is_cloud:
        requeue_hint = (
            f"Trunk Merge Queue reported an ejection for PR #{pr}. "
            f"Inspect the failure details below (including any failing temporary testing PR checks/logs), "
            f"rebase onto latest origin/main, fix the root cause, wait for green CI on your updated head, "
            f"and re-queue by ending with `MERGE REQUEST: {repo}#{pr} <new-40-char-sha>`."
        )
    else:
        requeue_hint = (
            f"Trunk Merge Queue reported an ejection for PR #{pr}. "
            f"Inspect the failure details below (including any failing temporary testing PR checks/logs), "
            f"rebase onto latest origin/main, fix the root cause, verify checks are green, and re-queue PR #{pr} in Trunk."
        )

    # Every external/webhook-derived field goes strictly inside the untrusted fence block.
    untrusted_parts: list[str] = [f"Pull request: {repo}#{pr}"]
    if head:
        untrusted_parts.append(f"Head SHA: {head}")
    if branch:
        untrusted_parts.append(f"Branch: {branch}")
    if temp_pr and temp_pr_url:
        untrusted_parts.append(f"Failing temporary testing PR: #{temp_pr} ({temp_pr_url})")
    elif temp_pr:
        untrusted_parts.append(f"Failing temporary testing PR: #{temp_pr}")
    elif temp_pr_url:
        untrusted_parts.append(f"Failing temporary testing PR: {temp_pr_url}")
    if trunk_url:
        untrusted_parts.append(f"Trunk queue details: {trunk_url}")
    if reason:
        untrusted_parts.append(f"Failure reason: {reason}")
    if failed_checks:
        untrusted_parts.append("Failed checks: " + ", ".join(failed_checks))
    if not reason and not failed_checks:
        untrusted_parts.append("Trunk did not include a detailed failure message; check the PR comments and GitHub Actions logs.")

    marker = fence.new_marker()
    return "\n".join([
        requeue_hint,
        "",
        fence.RULE,
        fence.block("Trunk Merge Queue ejection details", "\n".join(untrusted_parts), marker),
    ])


def process_event(
    ev: dict[str, Any],
    *,
    svix_id: str = "",
    source: str = "webhook",
    now_s: float | None = None,
    event_ts: float | None = None,
) -> dict[str, Any]:
    """Process one normalized Trunk event idempotently for local or cloud threads."""
    now_val = CLOCK() if now_s is None else now_s
    action = str(ev.get("action") or "")
    raw_event = str(ev.get("raw_event") or action)
    if not action:
        return {"ok": True, "ignored": True, "event": raw_event}

    repo = str(ev.get("repo") or "").strip()
    pr = ev.get("pr")
    if not repo or not _REPO_RE.fullmatch(repo) or not isinstance(pr, int) or pr <= 0:
        return {"ok": False, "error": "missing repository or pull request number", "event": raw_event}

    from . import pr_sweep
    if pr_sweep.excluded(repo):
        return {"ok": True, "ignored": True, "event": raw_event}
    head_sha = _valid_sha(ev.get("head_sha"))
    branch = str(ev.get("branch") or "").strip()
    merge_commit = _valid_sha(ev.get("merge_commit"))
    reason = str(ev.get("reason") or "").strip()
    temp_pr = _to_int(ev.get("temp_pr"))
    raw_temp_url = str(ev.get("temp_pr_url") or "").strip()
    m_temp = _PR_URL_RE.search(raw_temp_url) if raw_temp_url else None
    temp_pr_url = m_temp.group(0) if m_temp else ""
    if not temp_pr and m_temp:
        temp_pr = _to_int(m_temp.group(2))
    if temp_pr_url and not temp_pr:
        temp_pr_url = ""  # a testing-PR link without a usable number (e.g. /pull/0) is not a testing PR
    if temp_pr == pr:
        temp_pr, temp_pr_url = None, ""
    raw_trunk_url = str(ev.get("trunk_url") or "").strip()
    m_trunk = _TRUNK_URL_RE.search(raw_trunk_url) if raw_trunk_url else None
    trunk_url = m_trunk.group(0) if m_trunk else ""
    raw_checks = ev.get("checks")
    authoritative_checks = str(raw_checks) if isinstance(raw_checks, str) and raw_checks in ("green", "failed", "pending") else None
    eff_event_ts = float(event_ts) if event_ts is not None else _parse_event_ts(ev.get("event_ts"))

    key = _pr_key(repo, pr)
    owner, ambiguous_owners = resolve_owner(repo, pr, branch=branch)

    with _process_lock:
        with store.lock:
            box = _box()
            _prune_box(box, now_val)
            if svix_id and svix_id in box["deliveries"]:
                return {"ok": True, "duplicate": True, "svix_id": svix_id, "action": action, "repo": repo, "pr": pr}
            tracked = box["tracked"].get(key) if isinstance(box["tracked"].get(key), dict) else {}
            prev_state = str(tracked.get("state") or "")
            prev_head = _valid_sha(tracked.get("head"))
            last_ts = float(tracked.get("lastEventTs") or 0.0)
            superseded = [s for s in (_valid_sha(x) for x in (tracked.get("supersededHeads") or [])) if s]
            epoch = int(tracked.get("queueEpoch") or 0)

            if prev_state == "merged" and action != "merged":
                if svix_id:
                    box["deliveries"][svix_id] = {"at": store.now(), "ts": now_val, "event": raw_event, "pr": key, "ignored": "already-merged"}
                store.save_and_push()
                return {"ok": True, "duplicate": True, "ignored": True, "reason": "already merged", "action": action, "repo": repo, "pr": pr}

            # Reject events for already-superseded heads or stale-head removals while a newer head is queued.
            if action != "merged" and head_sha and (
                head_sha in superseded
                or (
                    action == "removed"
                    and prev_head
                    and head_sha != prev_head
                    and prev_state == "queued"
                    and (eff_event_ts is None or eff_event_ts <= last_ts)
                )
            ):
                if svix_id:
                    box["deliveries"][svix_id] = {"at": store.now(), "ts": now_val, "event": raw_event, "pr": key, "ignored": "stale-head"}
                store.save_and_push()
                return {"ok": True, "duplicate": True, "ignored": True, "reason": "stale head", "action": action, "repo": repo, "pr": pr}

            # Reject out-of-order deliveries older than the latest accepted event timestamp for this PR.
            if action != "merged" and eff_event_ts is not None and last_ts > 0.0 and eff_event_ts < last_ts:
                if svix_id:
                    box["deliveries"][svix_id] = {"at": store.now(), "ts": now_val, "event": raw_event, "pr": key, "ignored": "out-of-order"}
                store.save_and_push()
                return {"ok": True, "duplicate": True, "ignored": True, "reason": "out-of-order event", "action": action, "repo": repo, "pr": pr}

            is_requeue = False
            has_new_meta = False
            if action == "queued":
                if prev_state in ("removed", "failed"):
                    head_changed = bool(head_sha and prev_head and head_sha != prev_head)
                    newer_ts = bool(eff_event_ts is not None and eff_event_ts > last_ts)
                    authoritative_src = source in ("cloudmerge", "pr_sweep", "reconciler")
                    if not (head_changed or newer_ts or authoritative_src):
                        if svix_id:
                            box["deliveries"][svix_id] = {"at": store.now(), "ts": now_val, "event": raw_event, "pr": key, "ignored": "out-of-order"}
                        store.save_and_push()
                        return {"ok": True, "duplicate": True, "ignored": True, "reason": "out-of-order event", "action": action, "repo": repo, "pr": pr}
                    is_requeue = True
                    epoch += 1
                elif prev_state == "queued":
                    same_head = not head_sha or not prev_head or head_sha == prev_head
                    t_owner = store.state["threads"].get(owner) if owner else None
                    raw_owner_tq = t_owner.get("trunkQueue") if isinstance(t_owner, dict) else None
                    owner_tq: dict[str, Any] = raw_owner_tq if isinstance(raw_owner_tq, dict) else {}
                    owner_needs_update = bool(
                        isinstance(t_owner, dict)
                        and t_owner.get("status") != "done"
                        and (
                            owner_tq.get("state") != "queued"
                            or (temp_pr and _to_int(owner_tq.get("tempPr")) != temp_pr)
                            or (temp_pr_url and str(owner_tq.get("tempPrUrl") or "") != temp_pr_url)
                            or (trunk_url and str(owner_tq.get("trunkUrl") or "") != trunk_url)
                        )
                    )
                    has_new_meta = bool(
                        (not same_head)
                        or (temp_pr and temp_pr != _to_int(tracked.get("tempPr")))
                        or (temp_pr_url and temp_pr_url != str(tracked.get("tempPrUrl") or ""))
                        or (trunk_url and trunk_url != str(tracked.get("trunkUrl") or ""))
                        or (branch and branch != str(tracked.get("branch") or ""))
                        or owner_needs_update
                    )

            dkey = _dedup_key(repo, pr, head_sha, action, temp_pr=temp_pr, reason=reason, queue_epoch=epoch)
            if dkey in box["prEvents"] and not (action == "queued" and (is_requeue or has_new_meta)):
                if svix_id:
                    box["deliveries"][svix_id] = {"at": store.now(), "ts": now_val, "event": raw_event, "pr": key, "dedup": dkey}
                store.save_and_push()
                return {"ok": True, "duplicate": True, "dedup_key": dkey, "action": action, "repo": repo, "pr": pr}

            now_iso = store.now()
            if svix_id:
                box["deliveries"][svix_id] = {"at": now_iso, "ts": now_val, "event": raw_event, "pr": key, "action": action}
            box["prEvents"][dkey] = {"at": now_iso, "svix_id": svix_id, "thread": owner, "source": source, "epoch": epoch}
            if action == "queued" and head_sha and prev_head and head_sha != prev_head and prev_head not in superseded:
                superseded.append(prev_head)
                superseded = superseded[-20:]

        if action == "queued":
            return record_queued(
                repo, pr,
                head_sha=head_sha,
                branch=branch,
                tid=owner,
                source=source,
                trunk_url=trunk_url,
                temp_pr=temp_pr,
                temp_pr_url=temp_pr_url,
                park=True,
                event_ts=eff_event_ts,
                queue_epoch=epoch,
                superseded_heads=superseded,
                ambiguous_owners=ambiguous_owners if not owner else None,
            )

        if action == "merged":
            now_iso = store.now()
            with store.lock:
                box = _box()
                prev = box["tracked"].get(key) if isinstance(box["tracked"].get(key), dict) else {}
                prev_ts = float(prev.get("lastEventTs") or 0.0)
                merged_ts = max(prev_ts, eff_event_ts) if eff_event_ts is not None else prev_ts
                entry: dict[str, Any] = {
                    **prev,
                    "repo": repo,
                    "pr": pr,
                    "ref": f"{repo}#{pr}",
                    "thread": owner or str(prev.get("thread") or ""),
                    "head": head_sha or str(prev.get("head") or ""),
                    "branch": branch or str(prev.get("branch") or ""),
                    "state": "merged",
                    "mergedAt": now_iso,
                    "mergeCommit": merge_commit or str(prev.get("mergeCommit") or ""),
                    "updatedAt": now_iso,
                    "source": source,
                }
                if merged_ts > 0.0:
                    entry["lastEventTs"] = merged_ts
                box["tracked"][key] = entry
                t = store.state["threads"].get(owner) if owner else None
                if isinstance(t, dict):
                    tq = dict(t.get("trunkQueue") or {}) if isinstance(t.get("trunkQueue"), dict) else {}
                    tq.update({
                        "repo": repo,
                        "pr": pr,
                        "ref": f"{repo}#{pr}",
                        "head": head_sha or str(tq.get("head") or ""),
                        "branch": branch or str(tq.get("branch") or ""),
                        "state": "merged",
                        "mergedAt": now_iso,
                        "mergeCommit": merge_commit or str(tq.get("mergeCommit") or ""),
                        "updatedAt": now_iso,
                    })
                    t["trunkQueue"] = tq
                    pr_times = ev.get("pr_times") or {}
                    status.bind_pr(
                        t, repo, pr,
                        branch=tq["branch"], head=tq["head"], state="MERGED",
                        merge_commit=tq["mergeCommit"], merged_at=str(pr_times.get("mergedAt") or ""),
                        verified=True, pr_times=pr_times,
                    )
                    park = t.get("parked")
                    if isinstance(park, dict) and park.get("why") == TRUNK_PARK_WHY:
                        t.pop("parked", None)
                    t["updated"] = now_iso
            from .db import SqliteBoardStore
            SqliteBoardStore.finish_pr(config.DATA, repo.lower(), pr)
            store.log_decision({
                "thread": owner or "BOARD",
                "decision": "trunk-pr-merged",
                "source": source,
                "repo": repo,
                "pr": pr,
                "head": head_sha,
                "merge_commit": merge_commit,
            })
            from . import measurements
            with store.lock:
                ep = str((store.state["threads"].get(owner) or {}).get("episodeId") or owner or "") if owner else ""
            measurements.emit_merge_and_allocations(
                repo, int(pr), thread=str(owner or ""), episode_id=ep, commit=str(merge_commit or ""),
                merged_at=now_val, source="GitHub")
            store.save_and_push()
            # Event-driven fast path: mark matching PR conditions merged without fabricating check status.
            startwhen.apply_pr_state(f"{repo}#{pr}", "MERGED", checks=authoritative_checks, now_s=now_val)
            unlocked = startwhen.due(now_val)
            woken_waits = waits.due(now_val)
            if owner:
                from .plugins.core.orchestration import decisions
                decisions.mark_complete_if_ready(
                    owner,
                    reason=f"PR {repo}#{pr} merged",
                    source=source,
                    pr_merged=True,
                    pr_ref=f"{repo}#{pr}",
                    pr_verified=True,
                )
            return {
                "ok": True,
                "action": "merged",
                "repo": repo,
                "pr": pr,
                "thread": owner,
                "merge_commit": merge_commit,
                "unlocked_threads": unlocked,
                "woken_waits": woken_waits,
            }

        # action == "removed" (ejection / failure)
        now_iso = store.now()
        escalate_why = ""
        is_cloud = False
        eff_temp_pr = temp_pr
        eff_temp_pr_url = temp_pr_url
        eff_trunk_url = trunk_url
        eff_head = head_sha
        eff_branch = branch
        with store.lock:
            box = _box()
            prev = box["tracked"].get(key) if isinstance(box["tracked"].get(key), dict) else {}
            prev_head_cur = _valid_sha(prev.get("head"))
            same_head = not head_sha or not prev_head_cur or head_sha == prev_head_cur
            eff_temp_pr = temp_pr or (_to_int(prev.get("tempPr")) if same_head else None)
            eff_temp_pr_url = temp_pr_url or (str(prev.get("tempPrUrl") or "") if same_head else "")
            eff_trunk_url = trunk_url or str(prev.get("trunkUrl") or "")
            eff_head = head_sha or prev_head_cur
            eff_branch = branch or str(prev.get("branch") or "")
            prev_ts = float(prev.get("lastEventTs") or 0.0)
            rem_ts = max(prev_ts, eff_event_ts) if eff_event_ts is not None else prev_ts
            rem_entry: dict[str, Any] = {
                **prev,
                "repo": repo,
                "pr": pr,
                "ref": f"{repo}#{pr}",
                "thread": owner or str(prev.get("thread") or ""),
                "head": eff_head,
                "branch": eff_branch,
                "state": "removed",
                "reason": textrules.short(reason, 400),
                "tempPr": eff_temp_pr,
                "tempPrUrl": eff_temp_pr_url,
                "trunkUrl": eff_trunk_url,
                "ejectedAt": now_iso,
                "updatedAt": now_iso,
                "source": source,
                "queueEpoch": epoch,
            }
            if rem_ts > 0.0:
                rem_entry["lastEventTs"] = rem_ts
            if ambiguous_owners and not owner:
                rem_entry["ambiguousOwners"] = list(ambiguous_owners)
            box["tracked"][key] = rem_entry
            t = store.state["threads"].get(owner) if owner else None
            if ambiguous_owners and not owner:
                escalate_why = f"ambiguous owning threads ({', '.join(ambiguous_owners)})"
            elif not isinstance(t, dict):
                escalate_why = "no owning thread found"
            else:
                is_cloud = bool(t.get("cloud"))
                tq = dict(t.get("trunkQueue") or {}) if isinstance(t.get("trunkQueue"), dict) else {}
                tq.update({
                    "repo": repo,
                    "pr": pr,
                    "ref": f"{repo}#{pr}",
                    "head": eff_head or str(tq.get("head") or ""),
                    "branch": eff_branch or str(tq.get("branch") or ""),
                    "state": "removed",
                    "reason": textrules.short(reason, 400),
                    "tempPr": eff_temp_pr,
                    "tempPrUrl": eff_temp_pr_url,
                    "trunkUrl": eff_trunk_url or str(tq.get("trunkUrl") or ""),
                    "ejectedAt": now_iso,
                    "updatedAt": now_iso,
                    "queueEpoch": epoch,
                })
                t["trunkQueue"] = tq
                status.bind_pr(t, repo, pr, branch=tq["branch"], head=tq["head"], state="OPEN", verified=True)
                park = t.get("parked")
                if isinstance(park, dict) and park.get("why") == TRUNK_PARK_WHY:
                    t.pop("parked", None)
                t["updated"] = now_iso
                turns = _thread_turn_count(owner)
                limit = max_thread_turns()
                if t.get("status") == "done":
                    escalate_why = "owning thread is already done"
                    tq["escalated"] = True
                elif turns >= limit:
                    escalate_why = f"owning thread has {turns} turns (limit {limit}); open a fresh fix thread"
                    tq["escalated"] = True

        from . import pr_recovery
        if not ambiguous_owners and pr_sweep.enabled() and pr_sweep.own(repo) and (not owner or (t and t.get("adoptedPr"))):
            # The standing sweep verifies the current head and owns adoption, including repeat deliveries.
            store.save_and_push()
            return {"ok": True, "action": "removed", "thread": owner, "scheduled": True, "woke": False, "escalated": False}
        if not escalate_why and owner and not (t and t.get("hold")) and pr_recovery.ejection(repo, pr, owner, eff_head):
            store.save_and_push()
            return {"ok": True, "action": "removed", "thread": owner, "scheduled": True, "woke": False, "escalated": False}
        woke = False
        msg_id = ""
        if not escalate_why and owner:
            ev_for_msg = {
                **ev,
                "repo": repo,
                "pr": pr,
                "head_sha": eff_head,
                "branch": eff_branch,
                "temp_pr": eff_temp_pr,
                "temp_pr_url": eff_temp_pr_url,
                "trunk_url": eff_trunk_url,
                "reason": reason,
            }
            repair_text = _build_ejection_message(ev_for_msg, is_cloud=is_cloud)
            msg = threads.enqueue(
                owner,
                repair_text,
                auto=True,
                by_orch=True,
                trunk_event="removed",
                trunk_pr=f"{repo}#{pr}",
            )
            if msg is not None:
                woke = True
                msg_id = str(msg.get("id") or "")
            else:
                escalate_why = "owning thread could not be woken automatically (held, asking user, or waiting to start)"

        if escalate_why:
            detail_parts = [f"PR {repo}#{pr} was ejected from Trunk Merge Queue ({escalate_why})."]
            if eff_temp_pr_url:
                detail_parts.append(f"Temporary testing PR: #{eff_temp_pr or '?'} ({eff_temp_pr_url})")
            elif eff_temp_pr:
                detail_parts.append(f"Temporary testing PR: #{eff_temp_pr}")
            if reason:
                detail_parts.append(f"Reason: {textrules.short(fence.clean(reason, 'M0'), 400)}")
            events.record_event(
                owner or "BOARD",
                "trunk-ejection",
                textrules.short(fence.clean(f"PR {repo}#{pr} ejected from Trunk Merge Queue ({escalate_why})", "M0"), 200),
                "now",
                detail=fence.clean("\n".join(detail_parts), "M0"),
            )
            store.log_decision({
                "thread": owner or "BOARD",
                "decision": "trunk-ejection-escalated",
                "source": source,
                "repo": repo,
                "pr": pr,
                "head": eff_head,
                "temp_pr": eff_temp_pr,
                "reason": textrules.short(reason, 300),
                "escalation": escalate_why,
                **({"ambiguous_owners": ambiguous_owners} if ambiguous_owners and not owner else {}),
            })
            store.save_and_push()
        else:
            store.log_decision({
                "thread": owner,
                "decision": "trunk-ejection-woke",
                "source": source,
                "repo": repo,
                "pr": pr,
                "head": eff_head,
                "temp_pr": eff_temp_pr,
                "message_id": msg_id,
                "reason": textrules.short(reason, 300),
            })
        return {
            "ok": True,
            "action": "removed",
            "repo": repo,
            "pr": pr,
            "thread": owner,
            "woke": woke,
            "message_id": msg_id,
            "escalated": bool(escalate_why),
            "escalation_reason": escalate_why,
            "temp_pr": eff_temp_pr,
            "temp_pr_url": eff_temp_pr_url,
            **({"ambiguous_owners": ambiguous_owners} if ambiguous_owners and not owner else {}),
        }


def handle_http(
    raw_body: bytes,
    headers: Any,
    *,
    now_s: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """HTTP entrypoint for POST /webhooks/trunk. Returns (status_code, json_body)."""
    ok, why = verify_svix_signature(raw_body, headers, now_s=now_s)
    if not ok:
        # Fail closed with zero durable state change: anyone can reach this endpoint unauthenticated, so a rejected
        # request must not append to the decision log (that would let unsigned traffic grow it without bound).
        with _rejected_lock:
            REJECTED[why] = REJECTED.get(why, 0) + 1
        return 401, {"ok": False, "error": why}
    try:
        payload = json.loads(raw_body.decode("utf-8") if raw_body else "{}")
    except (UnicodeDecodeError, ValueError):
        return 400, {"ok": False, "error": "invalid json payload"}
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "webhook payload must be a JSON object"}

    svix_id = _get_header(headers, "svix-id")
    svix_ts = float(int(_get_header(headers, "svix-timestamp")))
    ev = parse_event(payload)
    ev_ts = ev.get("event_ts") if ev.get("event_ts") is not None else svix_ts
    res = process_event(ev, svix_id=svix_id, source="webhook", now_s=now_s, event_ts=ev_ts)
    if not res.get("ok"):
        return 400, res
    return 200, res


# ---------------------------------------------------------------------------
# Offline Safety Net: Startup & Periodic REST Reconciler
# ---------------------------------------------------------------------------

def _is_trunk_check(check: dict[str, Any]) -> bool:
    name = str(check.get("name") or check.get("context") or "").strip()
    url = str(check.get("detailsUrl") or check.get("targetUrl") or "").strip()
    return bool(_TRUNK_CHECK_RE.search(name)) or "app.trunk.io" in url.lower()


def _is_trunk_comment(comment: dict[str, Any]) -> bool:
    """Only trust comments authored by the official Trunk Merge Queue bot."""
    author = comment.get("author")
    login = str(author.get("login") if isinstance(author, dict) else author or "").strip().lower()
    return login in _TRUNK_AUTHORS


def _latest_commit_ts(info: dict[str, Any]) -> float:
    """Return the timestamp of the current head commit (or latest commit) when present in gh pr view JSON."""
    commits = info.get("commits")
    if not isinstance(commits, list) or not commits:
        return 0.0
    head = _valid_sha(info.get("headRefOid"))
    latest = 0.0
    for c in commits:
        if not isinstance(c, dict):
            continue
        ts = _parse_event_ts(c.get("committedDate") or c.get("authoredDate") or c.get("date")) or 0.0
        oid = _valid_sha(c.get("oid") or c.get("sha"))
        if head and oid == head and ts > 0.0:
            return ts
        if ts > latest:
            latest = ts
    return latest


def _extract_comment_reason(body: str) -> str:
    """Pull a concise failure explanation from a Trunk bot PR comment."""
    cleaned = re.sub(r"<!--.*?-->", " ", body or "", flags=re.S)
    first_block = cleaned.split("To merge this pull request", 1)[0].strip()
    first_line = next((ln.strip() for ln in first_block.splitlines() if ln.strip()), "")
    # Remove markdown link formatting [text](url) -> text for readable reason summary
    readable = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", first_line)
    readable = re.sub(r"\s+", " ", readable).strip()
    return textrules.short(readable, 500)


def parse_pr_status(repo: str, info: dict[str, Any]) -> dict[str, Any]:
    """Derive canonical Trunk Merge Queue status from a `gh pr view` JSON object."""
    pr_num = _to_int(info.get("number")) or 0
    state = str(info.get("state") or "").upper()
    head_sha = _valid_sha(info.get("headRefOid"))
    branch = str(info.get("headRefName") or "").strip()
    mc = info.get("mergeCommit")
    merge_commit = _valid_sha(mc.get("oid")) if isinstance(mc, dict) else ""

    checks_rollup = info.get("statusCheckRollup")
    checks = policy.latest_checks(checks_rollup)
    checks_state = startwhen.checks_of(checks)
    trunk_checks = [c for c in checks if isinstance(c, dict) and _is_trunk_check(c)]
    trunk_check = trunk_checks[-1] if trunk_checks else None
    failed_checks = [
        str(c.get("name") or c.get("context") or "").strip()
        for c in checks
        if isinstance(c, dict)
        and str(c.get("conclusion") or c.get("state") or "").upper() in _FAIL_CONCLUSIONS
    ]

    comments = [c for c in (info.get("comments") or []) if isinstance(c, dict)]
    head_commit_ts = _latest_commit_ts(info)
    trunk_comments = [c for c in comments if _is_trunk_comment(c)]
    if head_commit_ts > 0.0:
        fresh_trunk_comments = []
        for c in trunk_comments:
            c_ts = _parse_event_ts(c.get("createdAt") or c.get("updatedAt"))
            if c_ts is None or c_ts >= head_commit_ts:
                fresh_trunk_comments.append(c)
        trunk_comments = fresh_trunk_comments
    latest_trunk_comment = trunk_comments[-1] if trunk_comments else None
    comment_body = str((latest_trunk_comment or {}).get("body") or "")

    trunk_url = ""
    if isinstance(trunk_check, dict):
        du = str(trunk_check.get("detailsUrl") or trunk_check.get("targetUrl") or "")
        mt = _TRUNK_URL_RE.search(du)
        if mt:
            trunk_url = mt.group(0)
    if not trunk_url and comment_body:
        mt = _TRUNK_URL_RE.search(comment_body)
        if mt:
            trunk_url = mt.group(0)

    temp_pr, temp_pr_url = _extract_temp_pr(repo, comment_body)
    if temp_pr == pr_num:
        temp_pr, temp_pr_url = None, ""

    out: dict[str, Any] = {
        "repo": repo,
        "pr": pr_num,
        "pr_state": state,
        "head_sha": head_sha,
        "branch": branch,
        "merge_commit": merge_commit,
        "checks": checks_state,
        "status": "open",
        "reason": "",
        "temp_pr": temp_pr,
        "temp_pr_url": temp_pr_url,
        "trunk_url": trunk_url,
        "failed_checks": failed_checks,
        "trunk_check": trunk_check,
        "trunk_comment_excerpt": textrules.short(" ".join(comment_body.split()), 240) if comment_body else "",
    }

    if state == "MERGED":
        out["status"] = "merged"
        return out
    if state == "CLOSED":
        out["status"] = "closed"
        return out

    # OPEN PR: inspect authoritative Trunk check status first, then fresh Trunk bot comment
    check_status = str((trunk_check or {}).get("status") or "").upper()
    check_state = str((trunk_check or {}).get("state") or "").upper()
    check_concl = str((trunk_check or {}).get("conclusion") or "").upper()

    if check_status in _ACTIVE_STATUSES or check_state in _ACTIVE_STATUSES:
        out["status"] = "queued"
        return out

    if check_concl in _FAIL_CONCLUSIONS or check_state in _FAIL_CONCLUSIONS:
        out["status"] = "removed"
        out["reason"] = _extract_comment_reason(comment_body) or f"Trunk Merge Queue check ended {check_concl or check_state}"
        return out

    trunk_check_green = (check_status == "COMPLETED" and check_concl == "SUCCESS") or check_state == "SUCCESS"

    if comment_body:
        trunk_idx = comments.index(latest_trunk_comment) if latest_trunk_comment in comments else -1
        requeued_after = any(
            any(" ".join(line.split()) in ("/trunk merge", "/trunk merge --direct")
                for line in str(c.get("body") or "").splitlines())
            for c in comments[trunk_idx + 1:]
        ) if trunk_idx >= 0 else False
        if mergequeue.trunk_unsubmitted(comment_body):
            out["status"] = "unsubmitted"  # Trunk's unticked template: nobody submitted it, whatever its text says
            return out
        if _TRUNK_QUEUED_TEXT_RE.search(comment_body) and not _TRUNK_REMOVED_TEXT_RE.search(comment_body):
            out["status"] = "queued"
            return out
        if _TRUNK_REMOVED_TEXT_RE.search(comment_body) and not trunk_check_green:
            if not requeued_after:
                out["status"] = "removed"
                out["reason"] = _extract_comment_reason(comment_body)
            return out

    return out


def tracked_open_prs() -> list[dict[str, Any]]:
    """Return tracked open queued PRs across both local and cloud threads. Safe to call without store.lock."""
    out: dict[str, dict[str, Any]] = {}
    with store.lock:
        box = _box()
        for key, item in box["tracked"].items():
            if not isinstance(item, dict) or item.get("state") != "queued":
                continue
            repo = str(item.get("repo") or "").strip()
            pr = _to_int(item.get("pr"))
            if repo and pr:
                out[key] = {"repo": repo, "pr": pr, "thread": str(item.get("thread") or ""), "head": str(item.get("head") or "")}
        for tid, t in store.state["threads"].items():
            if not isinstance(t, dict) or tid == "ORCH" or t.get("status") == "done":
                continue
            tq = t.get("trunkQueue")
            if not isinstance(tq, dict) or tq.get("state") != "queued":
                continue
            repo = str(tq.get("repo") or "").strip()
            pr = _to_int(tq.get("pr"))
            if repo and pr:
                out.setdefault(_pr_key(repo, pr), {"repo": repo, "pr": pr, "thread": tid, "head": str(tq.get("head") or "")})
    return list(out.values())


def reconcile_pr(
    repo: str,
    pr: int,
    *,
    view: Callable[[str, int], dict[str, Any] | None] | None = None,
    apply: bool = True,
    now_s: float | None = None,
) -> dict[str, Any]:
    """Query canonical GitHub PR status via gh and optionally reconcile Board state."""
    viewer = VIEW if view is None else view
    info = viewer(repo, pr)
    if not isinstance(info, dict):
        return {"ok": False, "repo": repo, "pr": pr, "error": "could not fetch PR via gh"}
    parsed = parse_pr_status(repo, info)
    result: dict[str, Any] = {"ok": True, "parsed": parsed, "applied": None}
    if not apply:
        return result

    st = parsed["status"]
    if st in ("merged", "removed", "queued"):
        ev = {
            "raw_event": f"reconcile.pull_request.{st}",
            "action": st,
            "repo": repo,
            "pr": pr,
            "head_sha": parsed["head_sha"],
            "branch": parsed["branch"],
            "merge_commit": parsed["merge_commit"],
            "pr_times": {key: info.get(key) for key in ("createdAt", "updatedAt", "closedAt", "mergedAt")},
            "checks": parsed["checks"],
            "reason": parsed["reason"],
            "temp_pr": parsed["temp_pr"],
            "temp_pr_url": parsed["temp_pr_url"],
            "trunk_url": parsed["trunk_url"],
            "failed_checks": parsed["failed_checks"],
        }
        result["applied"] = process_event(ev, source="reconciler", now_s=now_s)
    elif st == "unsubmitted":
        result["applied"] = _release_unsubmitted(repo, pr, parsed, now_s)
    elif st == "closed":
        key = _pr_key(repo, pr)
        owner = find_owning_thread(repo, pr, branch=parsed["branch"])
        now_iso = store.now()
        with store.lock:
            box = _box()
            prev = box["tracked"].get(key) if isinstance(box["tracked"].get(key), dict) else {}
            box["tracked"][key] = {**prev, "repo": repo, "pr": pr, "state": "closed", "updatedAt": now_iso, "source": "reconciler"}
            t = store.state["threads"].get(owner) if owner else None
            if isinstance(t, dict):
                tq = t.get("trunkQueue")
                if isinstance(tq, dict):
                    tq.update(state="closed", updatedAt=now_iso)
                status.bind_pr(t, repo, pr, branch=parsed["branch"], head=parsed["head_sha"], state="CLOSED",
                               verified=True, pr_times=info)
                park = t.get("parked")
                if isinstance(park, dict) and park.get("why") == TRUNK_PARK_WHY:
                    t.pop("parked", None)
                t["updated"] = now_iso
        store.log_decision({"thread": owner or "BOARD", "decision": "trunk-pr-closed", "source": "reconciler", "repo": repo, "pr": pr})
        store.save_and_push()
        startwhen.apply_pr_state(f"{repo}#{pr}", "CLOSED", checks=parsed["checks"], now_s=now_s)
        startwhen.due(now_s)
        waits.due(now_s)
        result["applied"] = {"ok": True, "action": "closed", "repo": repo, "pr": pr, "thread": owner}
    return result


def _release_unsubmitted(repo: str, pr: int, parsed: dict[str, Any], now_s: float | None) -> dict[str, Any]:
    """A PR the board took for queued while Trunk's box is unticked: drop that, then land it through the board's own
    gate, or put the gate's reason on the thread. It leaves the tracked list, so this runs once per false queue."""
    key = _pr_key(repo, pr)
    owner = find_owning_thread(repo, pr, branch=parsed["branch"])
    head = str(parsed.get("head_sha") or "").lower()
    now_iso = store.now()
    with store.lock:
        box = _box()
        prev = box["tracked"].get(key) if isinstance(box["tracked"].get(key), dict) else {}
        owner = owner or str(prev.get("thread") or "")
        box["tracked"][key] = {**prev, "repo": repo, "pr": pr, "state": "unsubmitted", "updatedAt": now_iso,
                               "source": "reconciler"}
        t = store.state["threads"].get(owner) if owner else None
        cloud_thread = isinstance(t, dict) and bool(t.get("cloud"))
        if isinstance(t, dict):
            tq = t.get("trunkQueue")
            if isinstance(tq, dict) and tq.get("state") == "queued":
                tq.update(state="unsubmitted", updatedAt=now_iso)
            park = t.get("parked")
            if isinstance(park, dict) and park.get("why") == TRUNK_PARK_WHY:
                t.pop("parked", None)
            t["updated"] = now_iso
    why = "nobody submitted it to the Trunk queue"
    landed: dict[str, Any] = {}
    if cloud_thread and head:
        from . import cloudmerge            # gh calls: outside store.lock
        landed = cloudmerge.request(owner, repo, pr, head)
        why = str(landed.get("reason") or "") if not landed.get("ok") else ""
    if why:
        with store.lock:
            t = store.state["threads"].get(owner) if owner else None
            busy = owner in store.procs or (isinstance(t, dict) and t.get("run") == "running")
            if isinstance(t, dict) and t.get("status") != "done" and not busy:
                t["status"] = "need"
                t["needs"] = textrules.short(f"{repo}#{pr} is not in the Trunk merge queue: {why}. "
                                             "Submit it, or move the thread to done?", 400)
                t["complete"] = False
                t["updated"] = store.now()
    store.log_decision({"thread": owner or "BOARD", "decision": "trunk-pr-not-queued", "source": "reconciler",
                        "repo": repo, "pr": pr, "head": head, "landed": bool(landed.get("ok")), "reason": why})
    store.save_and_push()
    return {"ok": True, "action": "unsubmitted", "repo": repo, "pr": pr, "thread": owner, "landed": bool(landed.get("ok"))}


def reconcile_once(
    *,
    now_s: float | None = None,
    view: Callable[[str, int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Reconcile all tracked open queued PRs once. Makes zero gh calls when none are tracked."""
    now_val = CLOCK() if now_s is None else now_s
    targets = tracked_open_prs()
    summary: dict[str, Any] = {"checked": 0, "results": [], "at": store.now()}
    if not targets:
        return summary
    for item in targets:
        res = reconcile_pr(item["repo"], item["pr"], view=view, apply=True, now_s=now_val)
        summary["checked"] += 1
        summary["results"].append(res)
    with store.lock:
        box = _box()
        box["lastReconcileAt"] = now_val
        box["lastReconcile"] = {"at": summary["at"], "checked": summary["checked"]}
    store.save_and_push()
    return summary


def _reconcile_worker(now_val: float) -> None:
    try:
        reconcile_once(now_s=now_val)
    except Exception as exc:
        print("trunk reconciler:", type(exc).__name__, exc, flush=True)
    finally:
        _reconcile_busy.release()


def reconcile_startup() -> bool:
    """Startup safety-net sweep: only runs if tracked open queued PRs exist."""
    if not tracked_open_prs():
        return False
    now_val = CLOCK()
    if not RECONCILE_BACKGROUND:
        reconcile_once(now_s=now_val)
        return True
    if not _reconcile_busy.acquire(blocking=False):
        return False
    threading.Thread(target=_reconcile_worker, args=(now_val,), daemon=True, name="trunk-reconcile-startup").start()
    return True


def reconcile_tick(now_s: float | None = None) -> bool:
    """Periodic watch callback for orch.WATCHES. Zero-cost no-op unless tracked open queued PRs exist."""
    interval = reconcile_interval_s()
    if interval <= 0:
        return False
    if not tracked_open_prs():
        return False
    now_val = CLOCK() if now_s is None else now_s
    with store.lock:
        box = _box()
        last_at = float(box.get("lastReconcileAt") or 0.0)
        if last_at and now_val - last_at < interval:
            return False
        box["lastReconcileAt"] = now_val
    if not RECONCILE_BACKGROUND:
        reconcile_once(now_s=now_val)
        return True
    if not _reconcile_busy.acquire(blocking=False):
        return False
    threading.Thread(target=_reconcile_worker, args=(now_val,), daemon=True, name="trunk-reconcile").start()
    return True

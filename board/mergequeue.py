"""Land a checked head directly or hand it to the configured merge queue."""
import json
import os
import pathlib
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from . import policy
from .core import config

# Serialize the read/comment pair across cloud workers. Never hold store.lock during gh calls.
_TRUNK_LOCK = threading.Lock()
_MISSING = object()
BOARD_REPO = "osnova-gmbh/board"
DEFAULT_INTEGRATION_BRANCH = "staging"
TRUNK_MODES = ("trunk", "trunk-direct")
_TRUNK_COMMANDS = frozenset({"/trunk merge", "/trunk merge --direct"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$", re.IGNORECASE)
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_ISSUE_COMMENT_RE = re.compile(r"https?://\S+#issuecomment-(\d+)\b", re.IGNORECASE)
_TRUNK_CHECK_RE = re.compile(r"(?i)^(?:trunk-merge|trunk merge queue\b)")
_ACTIVE_STATUSES = frozenset({"PENDING", "QUEUED", "IN_PROGRESS", "RUNNING", "WAITING", "REQUESTED"})


def _valid_branch(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    name = value.strip()
    if (
        not name
        or not _BRANCH_NAME_RE.fullmatch(name)
        or name.startswith(("-", "/", "."))
        or name.endswith(("/", "."))
        or ".." in name
        or "//" in name
    ):
        return ""
    return name


def has_origin_branch(cwd: str, branch: str = DEFAULT_INTEGRATION_BRANCH) -> bool:
    """Return True when `origin/<branch>` resolves to a commit in `cwd` (safe git flags, no store.lock)."""
    clean = _valid_branch(branch)
    if not cwd or not clean:
        return False
    try:
        res = subprocess.run(
            ["git", *config.GIT_SAFE, "-C", cwd, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{clean}^{{commit}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=config.NO_WINDOW if os.name == "nt" else 0,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _lookup_branch_map(raw: Any, repo: str) -> str:
    if isinstance(raw, str):
        return _valid_branch(raw)
    if isinstance(raw, dict):
        repos = raw.get("repos")
        if isinstance(repos, dict):
            matched = next((v for k, v in repos.items() if isinstance(k, str) and k.lower() == repo.lower()), _MISSING)
            if matched is not _MISSING:
                return _valid_branch(matched)
        matched_direct = next(
            (v for k, v in raw.items() if isinstance(k, str) and "/" in k and k.lower() == repo.lower()),
            _MISSING,
        )
        if matched_direct is not _MISSING:
            return _valid_branch(matched_direct)
        if "default" in raw:
            return _valid_branch(raw.get("default"))
    return ""


def _configured_target_branch(repo: str, settings: dict) -> str:
    env_branch = _valid_branch(os.getenv("BOARD_TARGET_BRANCH"))
    if env_branch:
        return env_branch
    mq = settings.get("merge_queue")
    if isinstance(mq, dict):
        for key in ("target_branches", "target_branch"):
            if key in mq:
                found = _lookup_branch_map(mq.get(key), repo)
                if found:
                    return found
    for key in ("target_branches", "target_branch"):
        if key in settings:
            found = _lookup_branch_map(settings.get(key), repo)
            if found:
                return found
    return ""


def target_branch_for(
    repo: str,
    settings: dict | None = None,
    *,
    default_branch: str = "",
    cwd: str = "",
    origin_staging: bool | None = None,
) -> str:
    """Resolve the integration/target branch for feature/fix PRs in `repo`.

    Honors explicit configuration (`BOARD_TARGET_BRANCH`, `merge_queue.target_branches`,
    `merge_queue.target_branch`, or top-level `target_branches`/`target_branch`).
    When unconfigured, defaults to `staging` for `osnova-gmbh/board` whenever `origin/staging`
    exists, otherwise falls back to `default_branch`.
    """
    settings = config.settings() if settings is None else settings
    configured = _configured_target_branch(repo, settings)
    if configured:
        return configured
    if repo.strip().lower() == BOARD_REPO:
        has_staging = (
            bool(origin_staging)
            if origin_staging is not None
            else (has_origin_branch(cwd, DEFAULT_INTEGRATION_BRANCH) if cwd else False)
        )
        if has_staging:
            return DEFAULT_INTEGRATION_BRANCH
    return _valid_branch(default_branch)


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
    name = str(check.get("name") or check.get("context") or "").strip()
    url = str(check.get("detailsUrl") or check.get("targetUrl") or "").strip().lower()
    return bool(_TRUNK_CHECK_RE.search(name)) or "app.trunk.io" in url


def mode_for(
    repo: str,
    settings: dict | None = None,
    pr_info: dict | None = None,
    *,
    base_branch: str = "",
    default_branch: str = "",
) -> str:
    base = _valid_branch(base_branch or (pr_info or {}).get("baseRefName"))
    default = _valid_branch(default_branch)
    # Dedicated integration branches (e.g. staging when default is main) land directly so they
    # do not hit main's Trunk/admin bottlenecks; main remains gated for explicit promotions.
    if base and default and base != default:
        return "direct"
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


def _comment_id(comment: dict[str, Any]) -> str:
    return str(comment.get("id") or comment.get("node_id") or "").strip()


def _comment_url(comment: dict[str, Any]) -> str:
    return str(comment.get("url") or comment.get("html_url") or "").strip()


def _comment_url_id(text: str) -> str:
    match = _ISSUE_COMMENT_RE.search(text or "")
    return f"issuecomment-{match.group(1)}" if match else ""


def _comment_tokens(comment: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    cid = _comment_id(comment)
    if cid:
        tokens.add(cid)
    url = _comment_url(comment)
    if url:
        tokens.add(url)
        uid = _comment_url_id(url)
        if uid:
            tokens.add(uid)
    return tokens


def _output_comment_refs(out: str) -> tuple[str, str]:
    """Extract (comment_id, comment_url) from `gh pr comment` stdout when present."""
    text = (out or "").strip()
    cid = ""
    url = ""
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            cid = _comment_id(parsed)
            url = _comment_url(parsed)
    if not url:
        match = _ISSUE_COMMENT_RE.search(text)
        if match:
            url = match.group(0)
    return cid, url


def _matching_trunk_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        item for item in comments
        if any(_is_trunk_merge_line(line) for line in (item.get("body") or "").splitlines())
    ]


def _resolve_submitted_comment(
    before_comments: list[dict[str, Any]],
    post_comments: list[dict[str, Any]],
    out: str,
    command: str,
) -> tuple[str, str, int]:
    """Bind the newly posted Trunk comment to its exact ID/URL (or count fallback only when IDs are absent)."""
    out_id, out_url = _output_comment_refs(out)
    out_uid = _comment_url_id(out_url)
    before_tokens: set[str] = set()
    for comment in before_comments:
        before_tokens.update(_comment_tokens(comment))

    after_matching = _matching_trunk_comments(post_comments)
    exact_match: dict[str, Any] | None = None
    if out_id or out_url or out_uid:
        for comment in reversed(after_matching):
            toks = _comment_tokens(comment)
            if (out_id and out_id in toks) or (out_url and out_url in toks) or (out_uid and out_uid in toks):
                exact_match = comment
                break
    if exact_match is None:
        for comment in reversed(after_matching):
            toks = _comment_tokens(comment)
            if toks and toks.isdisjoint(before_tokens) and any(
                " ".join(line.split()) == command for line in (comment.get("body") or "").splitlines()
            ):
                exact_match = comment
                break

    comment_id = _comment_id(exact_match) if exact_match is not None else out_id
    comment_url = _comment_url(exact_match) if exact_match is not None else out_url
    min_count = 0
    if not comment_id and not comment_url:
        before_matching = _matching_trunk_comments(before_comments)
        min_count = max(len(after_matching), len(before_matching) + 1)
    return comment_id, comment_url, min_count


def _record_receipt(
    repo: str,
    pr: int,
    sha: str,
    command: str,
    *,
    comment_id: str = "",
    comment_url: str = "",
    min_comment_count: int = 0,
) -> None:
    path = _receipts_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    receipts = _load_receipts()
    entry: dict[str, Any] = {
        "sha": sha.strip().lower(),
        "command": command,
        "queuedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    if comment_id:
        entry["commentId"] = comment_id
    if comment_url:
        entry["commentUrl"] = comment_url
    if min_comment_count > 0:
        entry["minCommentCount"] = min_comment_count
    receipts[_receipt_key(repo, pr)] = entry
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
        if raw and _HEX_SHA_RE.fullmatch(raw):
            return raw
    return ""


CLOCK: Callable[[], float] = time.time
TRUNK_RECEIPT_STALE_S = 1800.0

_TRUNK_EJECT_RE = re.compile(
    r"(?i)(?:removed from the merge queue|failed to merge|could not be merged|could not start testing|"
    r"ejected from|merge queue failure|cannot be (?:added|merged|queued)|unable to (?:submit|merge|queue)|"
    r"not ready to merge|was cancel(?:l)?ed|❌)"
)
_TRUNK_ACK_RE = re.compile(
    r"(?i)(?:running tests on this pull request|waiting to start tests|submitted to the merge queue|"
    r"queued for merge|testing on PR|🧪|⏳)"
)
_TRUNK_BOT_AUTHORS = frozenset({"trunk-io", "trunk-io[bot]", "trunk[bot]"})
# Trunk's comment before anyone submits: an unticked box, then "After your PR is submitted to the merge queue, this
# comment will be automatically updated". Trunk edits that same comment once the PR is in the queue.
_TRUNK_UNSUBMITTED_RE = re.compile(r"(?i)-\s*\[\s\]\s*<!--\s*end pr submit checkbox\s*-->")


def trunk_unsubmitted(body: str) -> bool:
    """True when Trunk's comment still shows its unticked submit box: the PR is not in the merge queue."""
    return bool(_TRUNK_UNSUBMITTED_RE.search(body or ""))


def _is_trunk_bot_comment(comment: dict[str, Any]) -> bool:
    author = comment.get("author")
    login = str(author.get("login") if isinstance(author, dict) else author or "").strip().lower()
    body = str(comment.get("body") or "")
    return (
        login in _TRUNK_BOT_AUTHORS
        or "<!-- trunk merge -->" in body.lower()
        or ("app.trunk.io" in body.lower() and "merge-queue" in body.lower())
    )


def _is_trunk_ejection_comment(comment: dict[str, Any]) -> bool:
    body = str(comment.get("body") or "")
    return _is_trunk_bot_comment(comment) and bool(_TRUNK_EJECT_RE.search(body))


def _is_trunk_ack_comment(comment: dict[str, Any]) -> bool:
    body = str(comment.get("body") or "")
    return (_is_trunk_bot_comment(comment) and bool(_TRUNK_ACK_RE.search(body)) and not bool(_TRUNK_EJECT_RE.search(body))
            and not trunk_unsubmitted(body))


def _receipt_stale(rec: dict[str, Any], later_comments: list[dict[str, Any]]) -> bool:
    """True when a local receipt is older than TRUNK_RECEIPT_STALE_S and Trunk never acknowledged queueing."""
    raw = str(rec.get("queuedAt") or "").strip()
    if not raw:
        return False
    try:
        queued_ts = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    if CLOCK() - queued_ts < TRUNK_RECEIPT_STALE_S:
        return False
    return not any(_is_trunk_ack_comment(later) for later in later_comments)


def _comment_corroborates_receipt(comments: list[dict[str, Any]], rec: dict[str, Any]) -> bool:
    matching = _matching_trunk_comments(comments)
    if not matching:
        return False
    rec_id = str(rec.get("commentId") or "").strip()
    rec_url = str(rec.get("commentUrl") or "").strip()
    rec_uid = _comment_url_id(rec_url)
    if rec_id or rec_url or rec_uid:
        for idx in range(len(comments) - 1, -1, -1):
            comment = comments[idx]
            if not any(_is_trunk_merge_line(line) for line in (comment.get("body") or "").splitlines()):
                continue
            toks = _comment_tokens(comment)
            if (rec_id and rec_id in toks) or (rec_url and rec_url in toks) or (rec_uid and rec_uid in toks):
                later = comments[idx + 1:]
                if any(_is_trunk_ejection_comment(c) for c in later):
                    return False
                return not _receipt_stale(rec, later)
        return False
    raw_min = rec.get("minCommentCount")
    if not (isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min > 0 and len(matching) >= raw_min):
        return False
    last_idx = max(
        i for i, comment in enumerate(comments)
        if any(_is_trunk_merge_line(line) for line in (comment.get("body") or "").splitlines())
    )
    later = comments[last_idx + 1:]
    if any(_is_trunk_ejection_comment(c) for c in later):
        return False
    return not _receipt_stale(rec, later)


def _verified_receipts(repo: str, pr: int, comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return durable SHA receipts corroborated by the exact submitted Trunk comment on the PR."""
    rec = _load_receipts().get(_receipt_key(repo, pr))
    if not isinstance(rec, dict):
        return []
    rec_sha = str(rec.get("sha") or "").strip().lower()
    rec_cmd = str(rec.get("command") or "").strip()
    if not _HEX_SHA_RE.fullmatch(rec_sha) or not _is_trunk_merge_line(rec_cmd):
        return []
    if not _comment_corroborates_receipt(comments, rec):
        return []
    return [{"headRefOid": rec_sha, "body": rec_cmd}]


def already_queued_trunk(comments: list[dict[str, Any]], head_sha: str) -> bool:
    """Return True only for verifiable head-SHA evidence: active trunk-merge check or authenticated SHA receipt."""
    target_sha = head_sha.strip().lower()
    if not _HEX_SHA_RE.fullmatch(target_sha):
        return False
    for item in comments:
        if not isinstance(item, dict):
            continue
        sha = _item_sha(item)
        if sha and sha != target_sha:
            continue
        if _trunk(item) and str(item.get("status") or item.get("state") or "").upper() in _ACTIVE_STATUSES:
            return True
        if sha == target_sha and any(_is_trunk_merge_line(line) for line in (item.get("body") or "").splitlines()):
            return True
    return False


def trunk_running(info: dict, sha: str) -> bool:
    return info.get("headRefOid") == sha and already_queued_trunk(policy.latest_checks(info.get("statusCheckRollup")), sha)


def land(repo: str, pr: int, sha: str, cwd: str, *, run: Callable, view: Callable,
         mode: str | None = None, pr_info: dict | None = None, default_branch: str = "") -> dict[str, Any]:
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
            pr_info = view(["pr", "view", *target, "--json", "headRefOid,baseRefName,statusCheckRollup"], cwd)
            if not isinstance(pr_info, dict) or pr_info.get("headRefOid") != sha:
                return dict(ok=False, queued=False, queue="auto", commit="", reason="Could not verify queue status for this head")
        mode = mode_for(repo, settings, pr_info, default_branch=default_branch)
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
            if already_queued_trunk(receipts + checks, sha):
                return {**result, "ok": True, "queued": True, "already": True}
            command = "/trunk merge --direct" if mode == "trunk-direct" else "/trunk merge"
            rc, out = run(["pr", "comment", *target, "--body", command], cwd)
            if not rc:
                out_id, _out_url = _output_comment_refs(out)
                post_comments: list[dict[str, Any]] = []
                if not out_id:
                    post_info = view(["pr", "view", *target, "--json", "comments"], cwd)
                    if isinstance(post_info, dict) and isinstance(post_info.get("comments"), list):
                        post_comments = [c for c in post_info["comments"] if isinstance(c, dict)]
                comment_id, comment_url, min_count = _resolve_submitted_comment(raw_comments, post_comments, out, command)
                _record_receipt(
                    repo,
                    pr,
                    sha,
                    command,
                    comment_id=comment_id,
                    comment_url=comment_url,
                    min_comment_count=min_count,
                )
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

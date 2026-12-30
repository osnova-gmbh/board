"""Invariant-style taint flow tracking for runs that ingested untrusted external text.

When a run reads external content that could carry indirect prompt injection — GitHub PR/issue/CI
log views (`gh pr view`, `gh run view --log`, `gh api` reads), web fetches (`WebFetch`, `WebSearch`,
`curl`/`wget` to non-localhost URLs), external MCP readers, or file reads outside the thread's
repository — the run is marked tainted.

A tainted run cannot receive silent orchestrator-tier go-aheads for high-impact classes (deploy,
production, merge, external-send, provision, publish). Instead, those steps are downgraded to a
user confirmation card (`ask-user` / permission card). Clean runs keep normal flow, and classes
the user already explicitly granted (`have[c] == "user"`) are not blocked again.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
import pathlib
import re
import shlex
from typing import Any

from . import policy, textrules, useronly
from .engines import events

HIGH_IMPACT_CLASSES: frozenset[str] = frozenset({
    "production",
    "production-read",
    "deploy-test",
    "publish",
    "merge-pr",
    "push-default",
    "external-send",
    "provision",
})

MAX_SOURCES = 10

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_SHELL_SPLIT = re.compile(r"(?:&&|\|\||[;|\n])")
_URL_RE = re.compile(r"(?i)\bhttps?://([^\s/'\"<>:?#]+(?::\d+)?)(?:[/?#][^\s'\"<>]*)?")
_GH_PR_VIEW_RE = re.compile(
    r"(?i)\bgh\s+(?:pr\s+(?:view|diff|checks|comment|list)|issue\s+(?:view|list)|release\s+view)\b"
)
_GH_RUN_LOG_RE = re.compile(r"(?i)\bgh\s+run\s+(?:view|watch)\b")
_GH_API_READ_RE = re.compile(
    r"(?i)\bgh\s+api\b(?![^|;&\n]*\s(?:-X|--method)\s+(?:POST|PUT|PATCH|DELETE)\b)"
)
_WEB_CMD_RE = re.compile(
    r"(?i)^\s*(?:curl|wget|http|https|lynx|w3m|invoke-webrequest|invoke-restmethod|iwr|irm)(?:\.exe)?\b"
)
_PY_WEB_RE = re.compile(
    r"(?i)\b(?:urllib\.request|requests\.(?:get|request|head)|httpx\.(?:get|request)|aiohttp\.ClientSession|fetch\s*\()"
)
_FILE_READ_CMDS = frozenset({
    "cat", "head", "tail", "less", "more", "sed", "awk", "grep", "rg", "type", "get-content", "gc",
})
_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "NotebookRead", "read_file", "view_file"})
_WEB_TOOLS = frozenset({"WebFetch", "WebSearch", "web_search"})
_EXTERNAL_MCP_RE = re.compile(
    r"(?i)(?:^mcp__|fetch|github|browser|web|slack|gmail|email|mail|linear|jira|notion|confluence|http|scrape|search)"
)
_SAFE_OUTSIDE_PATHS = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "nul"})
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_local_url(host_port: str) -> bool:
    host = host_port.strip().lower()
    if host.startswith("["):
        host = host.split("]", 1)[0] + "]"
    else:
        host = host.split(":", 1)[0]
    return host in _LOCAL_HOSTS or host.endswith(".localhost")


def _non_local_urls(text: str) -> list[str]:
    return [m.group(0) for m in _URL_RE.finditer(text) if not _is_local_url(m.group(1))]


def _repo_root(cwd: str) -> str:
    """Resolve the enclosing git repository root of `cwd` (or `cwd` itself if not in a git repo)."""
    if not cwd:
        return ""
    try:
        cur = pathlib.Path(cwd).resolve()
    except OSError:
        return ""
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return os.path.normcase(str(candidate))
    return os.path.normcase(str(cur))


def _looks_like_path(token: str) -> bool:
    if not token or token.startswith("-") or "://" in token:
        return False
    if token.lower() in _SAFE_OUTSIDE_PATHS:
        return False
    return bool(
        token.startswith(("/", "\\", "~", ".."))
        or _WINDOWS_ABS_RE.match(token)
        or "/" in token
        or "\\" in token
    )


def _is_outside_repo(raw_path: str, cwd: str, root: str) -> bool:
    if not raw_path or not root:
        return False
    cleaned = raw_path.strip().strip("\"'")
    if not cleaned or cleaned.lower() in _SAFE_OUTSIDE_PATHS or "://" in cleaned:
        return False
    # Ignore shell variable expansions we cannot resolve statically unless explicitly relative parent traversal.
    if cleaned.startswith("$") and ".." not in cleaned:
        return False
    try:
        p = pathlib.Path(os.path.expanduser(cleaned))
        if not p.is_absolute():
            # On Windows, a POSIX-style absolute path like /etc/passwd is NOT considered absolute by pathlib
            # unless checked explicitly; treat leading `/` as outside a drive-letter repo root.
            if cleaned.startswith("/") and not cleaned.startswith("//"):
                return True
            if not cwd:
                return False
            p = pathlib.Path(cwd) / p
        resolved = os.path.normcase(str(p.resolve()))
    except (OSError, ValueError):
        return False
    base = root.rstrip("\\/")
    return not (resolved == base or resolved.startswith(base + os.sep))


def _add_source(out: list[dict[str, str]], seen: set[tuple[str, str]], kind: str, detail: str) -> None:
    short = textrules.short(" ".join(str(detail or "").split()), 160)
    key = (kind, short)
    if key not in seen and len(out) < MAX_SOURCES:
        seen.add(key)
        out.append({"kind": kind, "detail": short})


def classify_command(command: str, cwd: str = "") -> list[dict[str, str]]:
    """Return taint sources triggered by a shell command, or [] when clean."""
    if not isinstance(command, str) or not command.strip():
        return []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    root = _repo_root(cwd)

    for segment in _SHELL_SPLIT.split(command):
        seg = segment.strip()
        if not seg:
            continue
        if _GH_PR_VIEW_RE.search(seg):
            _add_source(out, seen, "gh-pr-view", seg)
        if _GH_RUN_LOG_RE.search(seg):
            _add_source(out, seen, "gh-run-log", seg)
        if _GH_API_READ_RE.search(seg):
            _add_source(out, seen, "gh-api-read", seg)

        urls = _non_local_urls(seg)
        if urls and (_WEB_CMD_RE.match(seg) or _PY_WEB_RE.search(seg)):
            _add_source(out, seen, "web-fetch", seg)
        elif _WEB_CMD_RE.match(seg) and not any(h in seg.lower() for h in _LOCAL_HOSTS):
            # e.g. curl example.com without explicit scheme
            try:
                parts = shlex.split(seg, posix=os.name != "nt")
            except ValueError:
                parts = seg.split()
            for tok in parts[1:]:
                if not tok.startswith("-") and "." in tok and not tok.startswith(("/", ".", "~")):
                    _add_source(out, seen, "web-fetch", seg)
                    break

        if root:
            try:
                tokens = shlex.split(seg, posix=False)
            except ValueError:
                tokens = seg.split()
            if tokens:
                prog = pathlib.Path(tokens[0].strip("\"'")).name.lower().removesuffix(".exe")
                if prog in _FILE_READ_CMDS:
                    for tok in tokens[1:]:
                        unquoted = tok.strip("\"'")
                        if _looks_like_path(unquoted) and _is_outside_repo(unquoted, cwd, root):
                            _add_source(out, seen, "outside-file-read", f"{prog} {unquoted}")
                            break
    return out


def classify_tool(tool_name: str, tool_input: Mapping[str, Any] | None, cwd: str = "") -> list[dict[str, str]]:
    """Return taint sources triggered by a structured tool call, or [] when clean."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        return []
    inp = tool_input if isinstance(tool_input, Mapping) else {}
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    if tool_name in events.SHELL_TOOLS:
        cmd = inp.get("command")
        if isinstance(cmd, str):
            return classify_command(cmd, cwd)
        return []

    if tool_name in _WEB_TOOLS:
        target = str(inp.get("url") or inp.get("query") or tool_name)
        urls = _non_local_urls(target)
        if tool_name == "WebFetch" and target.startswith(("http://", "https://")) and not urls:
            return []  # localhost WebFetch stays clean
        _add_source(out, seen, "web-fetch", f"{tool_name}: {target}")
        return out

    if tool_name in _READ_TOOLS:
        root = _repo_root(cwd)
        raw = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "").strip()
        if raw and root and _is_outside_repo(raw, cwd, root):
            _add_source(out, seen, "outside-file-read", f"{tool_name}: {raw}")
        return out

    if tool_name.startswith("mcp__") and _EXTERNAL_MCP_RE.search(tool_name):
        _add_source(out, seen, "external-mcp", tool_name)
        return out

    return out


def classify_event(ev: Any, cwd: str = "") -> list[dict[str, str]]:
    """Inspect one stream-json / Codex JSON event line for untrusted external text ingestion."""
    if not isinstance(ev, dict):
        return []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def merge(items: list[dict[str, str]]) -> None:
        for item in items:
            _add_source(out, seen, item["kind"], item["detail"])

    ty = ev.get("type")
    if ty == "assistant":
        for block in (ev.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                merge(classify_tool(str(block.get("name") or ""), block.get("input"), cwd))
    elif ty in ("item.started", "item.completed") and isinstance(ev.get("item"), dict):
        item = ev["item"]
        it_type = item.get("type")
        if it_type == "command_execution" and isinstance(item.get("command"), str):
            merge(classify_command(item["command"], cwd))
        elif it_type == "web_search":
            _add_source(out, seen, "web-fetch", f"web_search: {item.get('query') or ''}")
        elif it_type == "mcp_tool_call":
            tool = str(item.get("tool") or item.get("name") or item.get("server") or "")
            if tool and _EXTERNAL_MCP_RE.search(tool):
                _add_source(out, seen, "external-mcp", tool)
    return out


class Tracker:
    """Streaming taint tracker attached to one run in `board/runs.py`."""

    def __init__(self, cwd: str = "") -> None:
        self.cwd = str(cwd or "")
        self.sources: list[dict[str, str]] = []
        self._seen: set[tuple[str, str]] = set()

    @property
    def tainted(self) -> bool:
        return bool(self.sources)

    def see(self, ev: Any) -> bool:
        """Observe one event; returns True if new taint evidence was recorded."""
        before = len(self.sources)
        for src in classify_event(ev, self.cwd):
            _add_source(self.sources, self._seen, src["kind"], src["detail"])
        return len(self.sources) > before

    def record(self) -> dict[str, Any] | None:
        if not self.sources:
            return None
        return {"tainted": True, "sources": [dict(s) for s in self.sources]}


def inspect_log(log_path: str | pathlib.Path | None, cwd: str = "") -> dict[str, Any] | None:
    """Scan a persisted JSONL run log as a fallback when streaming metadata wasn't attached."""
    if not log_path:
        return None
    p = pathlib.Path(str(log_path))
    if not p.is_file():
        return None
    tracker = Tracker(cwd=cwd)
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                tracker.see(ev)
                if len(tracker.sources) >= MAX_SOURCES:
                    break
    except OSError:
        return None
    return tracker.record()


def _valid_record(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    if not raw.get("tainted") and not raw.get("sources"):
        return None
    sources = [dict(s) for s in (raw.get("sources") or []) if isinstance(s, Mapping) and s.get("kind")]
    if not sources and not raw.get("tainted"):
        return None
    return {"tainted": True, "sources": sources[:MAX_SOURCES]}


def run_taint(t: Mapping[str, Any] | None, msg: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Return taint metadata for the evaluated run `(t, msg)`, or None if the run is clean."""
    if isinstance(msg, Mapping) and "taint" in msg:
        return _valid_record(msg.get("taint"))
    if isinstance(t, Mapping):
        live = _valid_record(t.get("runTaint"))
        if live and (msg is None or not msg.get("id") or not t.get("lastRunTaint")):
            return live
        last = t.get("lastRunTaint")
        if isinstance(last, Mapping) and msg is not None and msg.get("id") and last.get("run") == msg.get("id"):
            rec = _valid_record({"tainted": True, "sources": last.get("sources")})
            if rec:
                return rec
        if msg is not None and t.get("log") and not msg.get("taintChecked"):
            return inspect_log(t.get("log"), str(t.get("cwd") or ""))
    return None


def downgrade_for_classes(
    t: Mapping[str, Any] | None,
    classes: list[str] | tuple[str, ...],
    *,
    have: Mapping[str, str] | None = None,
) -> list[str]:
    """For live mid-run permission checks: high-impact classes that must downgrade to a user card."""
    if not isinstance(t, Mapping):
        return []
    info = _valid_record(t.get("runTaint"))
    if not info:
        return []
    grants_map = have or {}
    return list(dict.fromkeys(
        c for c in classes
        if c in HIGH_IMPACT_CLASSES and c in policy.BY_ID and grants_map.get(c) != "user"
    ))


def downgrade_classes(
    t: Mapping[str, Any] | None,
    msg: Mapping[str, Any] | None,
    declared: list[str] | tuple[str, ...],
    message: str = "",
    *,
    have: Mapping[str, str] | None = None,
) -> list[str]:
    """Return high-impact classes that a tainted run may NOT silently auto-grant via the orchestrator.

    Classes the user already explicitly approved (`have[c] == "user"`) are excluded.
    """
    if not run_taint(t, msg):
        return []
    grants_map = have or {}
    candidates = [*declared, *useronly.go_ahead_classes(message)]
    return list(dict.fromkeys(
        c for c in candidates
        if c in HIGH_IMPACT_CLASSES and c in policy.BY_ID and grants_map.get(c) != "user"
    ))


def _source_labels(info: Mapping[str, Any] | None) -> str:
    sources = [s for s in ((info or {}).get("sources") or []) if isinstance(s, Mapping)]
    if not sources:
        return "untrusted external text"
    kinds = list(dict.fromkeys(str(s.get("kind") or "external-text") for s in sources))
    return ", ".join(kinds[:3])


def summary_reason(info: Mapping[str, Any] | None, classes: list[str]) -> str:
    """Short plain-language reason recorded when a tainted run is downgraded to a user confirmation card."""
    titles = ", ".join(policy.BY_ID[c].title for c in classes if c in policy.BY_ID) or ", ".join(classes)
    return (
        f"taint flow rule: this run read untrusted external text ({_source_labels(info)}), "
        f"so {titles} requires your confirmation instead of an orchestrator grant"
    )


def card_reason(existing_why: str, t: Mapping[str, Any] | None, classes: list[str]) -> str:
    info = _valid_record((t or {}).get("runTaint")) if isinstance(t, Mapping) else None
    note = summary_reason(info, classes)
    return f"{existing_why} · {note}" if existing_why else note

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
from typing import Any
import urllib.parse

from . import policy, textrules, useronly
from .engines import caps, events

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

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_URL_RE = re.compile(r"(?i)\bhttps?://[^\s'\"<>`]+")
_GH_PR_VIEW_RE = re.compile(
    r"(?i)\bgh(?:\.exe)?\s+(?:pr\s+(?:view|diff|checks|comment|list)|issue\s+(?:view|list)|release\s+view)\b"
)
_GH_RUN_LOG_RE = re.compile(r"(?i)\bgh(?:\.exe)?\s+run\s+(?:view|watch)\b")
_GH_API_READ_RE = re.compile(
    r"(?i)\bgh(?:\.exe)?\s+api\b(?![^|;&\n]*\s(?:-X|--method)(?:\s+|=)(?:POST|PUT|PATCH|DELETE)\b)"
)
_GH_API_GRAPHQL_RE = re.compile(r"(?i)\bgh(?:\.exe)?\s+api\b[^|;&\n]*(?:\s|^)/?graphql\b")
_WEB_CMDS = frozenset({
    "curl", "wget", "http", "https", "lynx", "w3m",
    "invoke-webrequest", "invoke-restmethod", "iwr", "irm",
})
_WEB_VALUE_FLAGS = frozenset({
    "-o", "--output", "-O", "-H", "--header", "-d", "--data", "--data-raw", "--data-binary",
    "--data-urlencode", "-A", "--user-agent", "-e", "--referer", "-b", "--cookie", "-c",
    "--cookie-jar", "-F", "--form", "-T", "--upload-file", "-K", "--config", "-w",
    "--write-out", "-X", "--request", "-m", "--max-time", "--connect-timeout", "-u", "--user",
    "-P", "--directory-prefix", "--output-document", "--method", "--body",
})
_PY_WEB_RE = re.compile(
    r"(?i)\b(?:urllib\.request|requests\.(?:get|request|head)|httpx\.(?:get|request)|aiohttp\.ClientSession|fetch\s*\()"
)
_FILE_READ_CMDS = frozenset({
    "cat", "head", "tail", "less", "more", "sed", "awk", "grep", "rg", "type", "get-content", "gc",
})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_ENV_VAL_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir"})
_ENV_SHORT_VAL_CHARS = frozenset({"u", "C"})
_EXEC_VAL_FLAGS = frozenset({"-a"})
_EXEC_SHORT_VAL_CHARS = frozenset({"a"})
_TIME_VAL_FLAGS = frozenset({"-f", "--format", "-o", "--output"})
_TIME_SHORT_VAL_CHARS = frozenset({"f", "o"})
_NICE_VAL_FLAGS = frozenset({"-n", "--adjustment"})
_NICE_SHORT_VAL_CHARS = frozenset({"n"})
_TIMEOUT_VAL_FLAGS = frozenset({"-k", "--kill-after", "-s", "--signal"})
_TIMEOUT_SHORT_VAL_CHARS = frozenset({"k", "s"})
_SUDO_VAL_FLAGS = frozenset({
    "-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt",
    "-r", "--role", "-t", "--type", "-T", "--command-timeout",
    "-U", "--other-user", "-C", "--close-from", "-D", "--chdir", "-R", "--chroot",
})
_SUDO_SHORT_VAL_CHARS = frozenset({"u", "g", "h", "p", "r", "t", "T", "U", "C", "D", "R"})
_XARGS_VAL_FLAGS = frozenset({
    "-I", "--replace", "-L", "--max-lines", "-n", "--max-args",
    "-P", "--max-procs", "-s", "--max-chars", "-d", "--delimiter",
    "-E", "-a", "--arg-file", "-J", "--process-slot-var",
})
_XARGS_SHORT_VAL_CHARS = frozenset({"I", "L", "n", "P", "s", "d", "E", "a", "J"})
_SHELL_CMDS = frozenset({"sh", "bash", "zsh", "dash", "ash", "ksh", "mksh"})
_POWERSHELL_CMDS = frozenset({"pwsh", "powershell"})
_MAX_CMD_DEPTH = 6
_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "NotebookRead", "read_file", "view_file"})
_WEB_TOOLS = frozenset({"WebFetch", "WebSearch", "web_search"})
_EXTERNAL_MCP_RE = re.compile(
    r"(?i)(?:^mcp__|fetch|github|browser|web|slack|gmail|email|mail|linear|jira|notion|confluence|http|scrape|search)"
)
_SAFE_OUTSIDE_PATHS = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "nul"})
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SESSION_FIELDS: tuple[str, ...] = (
    "ccid",
    "codex_sid",
    "pi_sid",
    "agy_sid",
    "fixture_sid",
    "cloudSid",
    "cloudSession",
)
_ENGINE_SID_FIELD: dict[str, str] = {
    caps.CLAUDE: "ccid",
    caps.CODEX: "codex_sid",
    caps.PI: "pi_sid",
    caps.ANTIGRAVITY: "agy_sid",
    "fixture": "fixture_sid",
}


def _prog_name(token: str) -> str:
    cleaned = token.strip("\"'")
    name = re.split(r"[\\/]", cleaned)[-1]
    return name.lower().removesuffix(".exe")


def _split_tokens(seg: str) -> list[str]:
    """Split a shell segment on unquoted whitespace, keeping quoted substrings (including VAR="a b")
    together without stripping Windows backslashes."""
    tokens: list[str] = []
    buf: list[str] = []
    quote = ""
    had_token = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            if quote == '"' and ch == "\\" and i + 1 < n and seg[i + 1] == '"':
                buf.append('"')
                i += 2
                continue
            if ch == quote:
                quote = ""
            else:
                buf.append(ch)
        elif ch in ("'", '"'):
            quote = ch
            had_token = True
        elif ch.isspace():
            if had_token:
                tokens.append("".join(buf))
                buf.clear()
                had_token = False
        else:
            buf.append(ch)
            had_token = True
        i += 1
    if had_token:
        tokens.append("".join(buf))
    return tokens


def _flag_takes_next_arg(
    arg: str,
    val_flags: frozenset[str],
    short_val_chars: frozenset[str] = frozenset(),
) -> bool:
    if arg in val_flags:
        return True
    if short_val_chars and arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
        for ch in arg[1:-1]:
            if ch in short_val_chars:
                return False
        return arg[-1] in short_val_chars
    return False


def _unwrap_tokens_with_meta(tokens: list[str]) -> tuple[list[str], bool]:
    """Strip leading VAR=val assignments and execution wrappers (`env`, `command`, `exec`,
    `nohup`, `time`, `nice`, `timeout`, `sudo`, `xargs`), returning ``(unwrapped, via_xargs)``."""
    work = list(tokens)
    via_xargs = False
    i = 0
    while i < len(work):
        raw = work[i].strip("\"'")
        if _ENV_ASSIGN_RE.match(raw):
            i += 1
            continue
        prog = _prog_name(raw)
        if prog == "env":
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if arg in ("-S", "--split-string"):
                    i += 1
                    if i < len(work):
                        split_arg = _split_tokens(work[i].strip("\"'"))
                        work = work[:i] + split_arg + work[i + 1:]
                    continue
                if _flag_takes_next_arg(arg, _ENV_VAL_FLAGS, _ENV_SHORT_VAL_CHARS):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                if _ENV_ASSIGN_RE.match(arg):
                    i += 1
                    continue
                break
            continue
        if prog in ("command", "exec", "nohup"):
            val_flags = _EXEC_VAL_FLAGS if prog == "exec" else frozenset()
            short_vals = _EXEC_SHORT_VAL_CHARS if prog == "exec" else frozenset()
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if val_flags and _flag_takes_next_arg(arg, val_flags, short_vals):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                break
            continue
        if prog == "time":
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if _flag_takes_next_arg(arg, _TIME_VAL_FLAGS, _TIME_SHORT_VAL_CHARS):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                break
            continue
        if prog == "nice":
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if _flag_takes_next_arg(arg, _NICE_VAL_FLAGS, _NICE_SHORT_VAL_CHARS):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                break
            continue
        if prog == "timeout":
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if _flag_takes_next_arg(arg, _TIMEOUT_VAL_FLAGS, _TIMEOUT_SHORT_VAL_CHARS):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                break
            # First positional argument after timeout flags is DURATION (e.g. 5, 10s, 1.5m).
            if i < len(work):
                i += 1
            continue
        if prog == "sudo":
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if _flag_takes_next_arg(arg, _SUDO_VAL_FLAGS, _SUDO_SHORT_VAL_CHARS):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                if _ENV_ASSIGN_RE.match(arg):
                    i += 1
                    continue
                break
            continue
        if prog == "xargs":
            via_xargs = True
            i += 1
            while i < len(work):
                arg = work[i].strip("\"'")
                if arg == "--":
                    i += 1
                    break
                if _flag_takes_next_arg(arg, _XARGS_VAL_FLAGS, _XARGS_SHORT_VAL_CHARS):
                    i += 2
                    continue
                if arg.startswith("-") and arg != "-":
                    i += 1
                    continue
                break
            continue
        break
    return work[i:], via_xargs


def _unwrap_tokens(tokens: list[str]) -> list[str]:
    """Strip leading VAR=val assignments and execution wrappers (`env`, `command`, `exec`,
    `nohup`, `time`, `nice`, `timeout`, `sudo`, `xargs`)."""
    unwrapped, _ = _unwrap_tokens_with_meta(tokens)
    return unwrapped


def _extract_shell_c_command(tokens: list[str]) -> str | None:
    """If ``tokens`` invokes a shell with ``-c`` / ``-lc`` (or PowerShell ``-Command``),
    return the embedded command string."""
    if len(tokens) < 3:
        return None
    prog = _prog_name(tokens[0])
    if prog in _SHELL_CMDS:
        idx = 1
        while idx < len(tokens):
            arg = tokens[idx].strip("\"'")
            if arg == "--":
                break
            if arg in ("-o", "+o", "--rcfile", "--init-file"):
                idx += 2
                continue
            if arg.startswith("--"):
                idx += 1
                continue
            if arg.startswith("-") and len(arg) >= 2:
                flags = arg[1:]
                if flags.endswith("o") and "c" not in flags[:-1]:
                    idx += 2
                    continue
                if "c" in flags:
                    o_pos = flags.find("o")
                    c_pos = flags.find("c")
                    if o_pos == -1 or c_pos < o_pos:
                        return tokens[idx + 1] if idx + 1 < len(tokens) else None
                idx += 1
                continue
            if arg.startswith("+") and len(arg) >= 2:
                idx += 2 if arg.endswith("o") else 1
                continue
            break
        return None
    if prog in _POWERSHELL_CMDS:
        idx = 1
        while idx < len(tokens):
            low = tokens[idx].strip("\"'").lower()
            if low in ("-c", "-command", "--command"):
                return " ".join(tokens[idx + 1:]) if idx + 1 < len(tokens) else None
            if low in ("-executionpolicy", "-ep", "-windowstyle", "-w", "-inputformat", "-outputformat"):
                idx += 2
                continue
            if low.startswith("-"):
                idx += 1
                continue
            break
    return None


def _extract_dollar_paren(text: str, start: int, *, _depth: int = 0) -> tuple[str, int]:
    """Given ``text[start:start+2] == '$('``, return ``(inner_cmd, next_index)``."""
    j = start + 2
    n = len(text)
    depth = 1
    sq = False
    dq = False
    bt = False
    while j < n and depth > 0:
        ch = text[j]
        if sq:
            if ch == "'":
                sq = False
            j += 1
        elif bt:
            if ch == "\\" and j + 1 < n and text[j + 1] in ("$", "`", "\\"):
                j += 2
                continue
            if ch == "`":
                bt = False
            j += 1
        elif dq:
            if ch == "\\" and j + 1 < n and text[j + 1] in ('"', "\\", "$", "`"):
                j += 2
                continue
            if ch == '"':
                dq = False
                j += 1
            elif text[j:j + 2] == "$(":
                if _depth < 16:
                    _, j = _extract_dollar_paren(text, j, _depth=_depth + 1)
                else:
                    j += 2
            else:
                j += 1
        else:
            if ch == "\\" and j + 1 < n and text[j + 1] in ("'", '"', "(", ")", "$", "`", "\\"):
                j += 2
                continue
            if ch == "'":
                sq = True
            elif ch == '"':
                dq = True
            elif ch == "`":
                bt = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            j += 1
    inner = text[start + 2 : j - 1] if depth == 0 else text[start + 2 : j]
    return inner, j


def _extract_backtick(text: str, start: int) -> tuple[str, int]:
    """Given ``text[start] == '`'``, return ``(inner_cmd, next_index)``."""
    j = start + 1
    n = len(text)
    buf: list[str] = []
    while j < n:
        ch = text[j]
        if ch == "\\" and j + 1 < n and text[j + 1] in ("$", "`", "\\"):
            buf.append(text[j + 1])
            j += 2
            continue
        if ch == "`":
            return "".join(buf), j + 1
        buf.append(ch)
        j += 1
    return "".join(buf), j


def _extract_substitutions(text: str) -> list[str]:
    """Extract shell command substitutions (``$(...)`` and backticks) outside single quotes."""
    subs: list[str] = []
    i = 0
    n = len(text)
    sq = False
    dq = False
    while i < n:
        ch = text[i]
        if sq:
            if ch == "'":
                sq = False
            i += 1
        elif dq:
            if ch == "\\" and i + 1 < n and text[i + 1] in ('"', "\\", "$", "`"):
                i += 2
                continue
            if ch == '"':
                dq = False
                i += 1
            elif text[i:i + 2] == "$(":
                inner, i = _extract_dollar_paren(text, i)
                if inner.strip():
                    subs.append(inner)
            elif ch == "`":
                inner, i = _extract_backtick(text, i)
                if inner.strip():
                    subs.append(inner)
            else:
                i += 1
        else:
            if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', "$", "`", "\\"):
                i += 2
                continue
            if ch == "'":
                sq = True
                i += 1
            elif ch == '"':
                dq = True
                i += 1
            elif text[i:i + 2] == "$(":
                inner, i = _extract_dollar_paren(text, i)
                if inner.strip():
                    subs.append(inner)
            elif ch == "`":
                inner, i = _extract_backtick(text, i)
                if inner.strip():
                    subs.append(inner)
            else:
                i += 1
    return subs


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted control/pipe separators (&&, ||, ;, |, newline),
    keeping quoted strings and command substitutions intact."""
    segs: list[str] = []
    start = 0
    i = 0
    n = len(command)
    sq = False
    dq = False
    while i < n:
        ch = command[i]
        if sq:
            if ch == "'":
                sq = False
            i += 1
        elif dq:
            if ch == "\\" and i + 1 < n and command[i + 1] in ('"', "\\", "$", "`"):
                i += 2
                continue
            if ch == '"':
                dq = False
                i += 1
            elif command[i:i + 2] == "$(":
                _, i = _extract_dollar_paren(command, i)
            elif ch == "`":
                _, i = _extract_backtick(command, i)
            else:
                i += 1
        else:
            if ch == "\\" and i + 1 < n and command[i + 1] in ("'", '"', "$", "`", "\\", ";", "|", "&"):
                i += 2
                continue
            if ch == "'":
                sq = True
                i += 1
            elif ch == '"':
                dq = True
                i += 1
            elif command[i:i + 2] == "$(":
                _, i = _extract_dollar_paren(command, i)
            elif ch == "`":
                _, i = _extract_backtick(command, i)
            elif command[i:i + 2] in ("&&", "||"):
                segs.append(command[start:i])
                i += 2
                start = i
            elif ch in (";", "|", "\n"):
                segs.append(command[start:i])
                i += 1
                start = i
            else:
                i += 1
    segs.append(command[start:])
    return segs


def _is_local_url(raw_url: str) -> bool:
    """True iff `raw_url` parses cleanly as http(s) to a loopback/localhost host with no userinfo spoof."""
    cleaned = raw_url.strip().rstrip(".,;)")
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    netloc = parsed.netloc or ""
    if not netloc or "@" in netloc or "\\" in netloc:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return host in _LOCAL_HOSTS or host.endswith(".localhost")


def _non_local_urls(text: str) -> list[str]:
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;)")
        if not _is_local_url(url):
            out.append(url)
    return out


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


def _is_gh_api_write(args: list[str]) -> bool:
    for idx, arg in enumerate(args):
        low = arg.lower()
        if low in ("-x", "--method") and idx + 1 < len(args):
            if args[idx + 1].upper() in ("POST", "PUT", "PATCH", "DELETE"):
                return True
        elif low.startswith("--method=") and low.split("=", 1)[1].upper() in ("POST", "PUT", "PATCH", "DELETE"):
            return True
        elif low.startswith("-x") and len(low) > 2 and low[2:].upper() in ("POST", "PUT", "PATCH", "DELETE"):
            return True
    return False


def _classify_command_into(
    command: str,
    cwd: str,
    root: str,
    out: list[dict[str, str]],
    seen: set[tuple[str, str]],
    *,
    depth: int = 0,
    via_xargs: bool = False,
) -> None:
    if depth > _MAX_CMD_DEPTH or not command.strip():
        return
    for segment in _split_shell_segments(command):
        seg = segment.strip()
        if not seg:
            continue

        # Recurse into command substitutions (`$(...)` and backticks) outside single quotes.
        for sub_cmd in _extract_substitutions(seg):
            _classify_command_into(sub_cmd, cwd, root, out, seen, depth=depth + 1)

        tokens, seg_via_xargs = _unwrap_tokens_with_meta(_split_tokens(seg))
        is_xargs = via_xargs or seg_via_xargs
        prog = _prog_name(tokens[0]) if tokens else ""

        # Recurse into shell `-c` / `-lc` (and PowerShell `-Command`) strings.
        shell_cmd = _extract_shell_c_command(tokens)
        if shell_cmd:
            _classify_command_into(shell_cmd, cwd, root, out, seen, depth=depth + 1, via_xargs=is_xargs)

        if _GH_PR_VIEW_RE.search(seg):
            _add_source(out, seen, "gh-pr-view", seg)
        if _GH_RUN_LOG_RE.search(seg):
            _add_source(out, seen, "gh-run-log", seg)
        if _GH_API_GRAPHQL_RE.search(seg) or _GH_API_READ_RE.search(seg):
            _add_source(out, seen, "gh-api-read", seg)
        if prog == "gh" and len(tokens) >= 2:
            sub = [tok.strip("\"'") for tok in tokens[1:]]
            s0 = sub[0].lower()
            s1 = sub[1].lower() if len(sub) >= 2 else ""
            if (s0 == "pr" and s1 in ("view", "diff", "checks", "comment", "list")) or (
                s0 == "issue" and s1 in ("view", "list")
            ) or (s0 == "release" and s1 == "view"):
                _add_source(out, seen, "gh-pr-view", seg)
            elif s0 == "run" and s1 in ("view", "watch"):
                _add_source(out, seen, "gh-run-log", seg)
            elif s0 == "api":
                api_args = sub[1:]
                if any(a.lower().lstrip("/") == "graphql" for a in api_args) or not _is_gh_api_write(api_args):
                    _add_source(out, seen, "gh-api-read", seg)

        urls = _non_local_urls(seg)
        if urls and (prog in _WEB_CMDS or _PY_WEB_RE.search(seg)):
            _add_source(out, seen, "web-fetch", seg)
        elif prog in _WEB_CMDS:
            skip_next = False
            saw_explicit_target = False
            tainted_web = False
            for tok in tokens[1:]:
                unquoted = tok.strip("\"'")
                if skip_next:
                    skip_next = False
                    continue
                if unquoted in _WEB_VALUE_FLAGS:
                    skip_next = True
                    continue
                if unquoted.startswith("-"):
                    continue
                if unquoted.lower().startswith(("http://", "https://")):
                    saw_explicit_target = True
                    if not _is_local_url(unquoted):
                        _add_source(out, seen, "web-fetch", seg)
                        tainted_web = True
                        break
                elif ("." in unquoted or "@" in unquoted) and not unquoted.startswith(("/", ".", "~", "\\")) and not _WINDOWS_ABS_RE.match(unquoted):
                    saw_explicit_target = True
                    if not _is_local_url("http://" + unquoted):
                        _add_source(out, seen, "web-fetch", seg)
                        tainted_web = True
                        break
            if is_xargs and not tainted_web and not saw_explicit_target:
                _add_source(out, seen, "web-fetch", seg)

        if root and prog in _FILE_READ_CMDS:
            for tok in tokens[1:]:
                unquoted = tok.strip("\"'").lstrip("<")
                if _looks_like_path(unquoted) and _is_outside_repo(unquoted, cwd, root):
                    _add_source(out, seen, "outside-file-read", f"{prog} {unquoted}")
                    break


def classify_command(command: str, cwd: str = "") -> list[dict[str, str]]:
    """Return taint sources triggered by a shell command, or [] when clean."""
    if not isinstance(command, str) or not command.strip():
        return []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    root = _repo_root(cwd)
    _classify_command_into(command, cwd, root, out, seen)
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
        if tool_name == "WebFetch" and _is_local_url(target):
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

    def __init__(self, cwd: str = "", seed: Mapping[str, Any] | None = None) -> None:
        self.cwd = str(cwd or "")
        self.sources: list[dict[str, str]] = []
        self._seen: set[tuple[str, str]] = set()
        if isinstance(seed, Mapping):
            self.ingest_record(seed)

    def ingest_record(self, raw: Mapping[str, Any] | None) -> bool:
        """Seed or merge an existing taint record (e.g. from a resumed session or carry snapshot)."""
        rec = _valid_record(raw)
        if not rec:
            return False
        before = len(self.sources)
        for src in rec.get("sources") or ():
            _add_source(self.sources, self._seen, str(src["kind"]), str(src.get("detail") or ""))
        if not self.sources and rec.get("tainted"):
            _add_source(self.sources, self._seen, "external-text", "resumed tainted session")
        return len(self.sources) > before

    @property
    def tainted(self) -> bool:
        return bool(self.sources)

    def see(self, ev: Any) -> bool:
        """Observe one event; returns True if new taint evidence was recorded."""
        before = len(self.sources)
        for src in classify_event(ev, self.cwd):
            _add_source(self.sources, self._seen, src["kind"], src["detail"])
        return len(self.sources) > before

    def record(self, session: str = "") -> dict[str, Any] | None:
        if not self.sources:
            return None
        rec: dict[str, Any] = {"tainted": True, "sources": [dict(s) for s in self.sources]}
        if session:
            rec["session"] = session
        return rec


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
    rec: dict[str, Any] = {"tainted": True, "sources": sources[:MAX_SOURCES]}
    sess = str(raw.get("session") or "").strip()
    if sess:
        rec["session"] = sess
    return rec


def session_key(t: Mapping[str, Any] | None) -> str:
    """Stable identifier for the thread's currently active LLM session/conversation, or '' when fresh."""
    if not isinstance(t, Mapping):
        return ""
    if t.get("cloud"):
        sid = str(t.get("cloudSid") or t.get("cloudSession") or "").strip()
        return f"cloud:{sid}" if sid else ""
    eng = str(t.get("engine") or "").strip().lower()
    preferred = _ENGINE_SID_FIELD.get(eng)
    if preferred:
        val = str(t.get(preferred) or "").strip()
        return f"{preferred}:{val}" if val else ""
    for field in _SESSION_FIELDS:
        val = str(t.get(field) or "").strip()
        if val:
            return f"{field}:{val}"
    return ""


def active_taint(t: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return active taint for thread `t` from either live `runTaint` or matching `sessionTaint`."""
    if not isinstance(t, Mapping):
        return None
    cur = session_key(t)
    live = _valid_record(t.get("runTaint"))
    if live:
        live_sess = live.get("session")
        if not live_sess or not cur or live_sess == cur:
            return live
    sess = _valid_record(t.get("sessionTaint"))
    if sess and cur and sess.get("session") == cur:
        return sess
    return None


def clear_taint(t: dict[str, Any]) -> None:
    """Clear all taint records on explicit session reset (e.g. `/api/clear`). Under store.lock."""
    t.pop("runTaint", None)
    t.pop("sessionTaint", None)
    t.pop("lastRunTaint", None)


def prepare_run_taint(
    t: dict[str, Any],
    *,
    resume: bool = False,
    review: bool = False,
) -> dict[str, Any] | None:
    """Prepare `runTaint`/`sessionTaint` at run start and return any taint record to seed `Tracker`.

    - Resuming the same LLM session (`session_key(t) == sessionTaint["session"]`) carries taint forward
      so a second turn in the same poisoned context cannot launder taint.
    - Starting a fresh session (empty or different session id) clears stale taint.
    - Read-only review runs do not inherit or mutate the main thread's `sessionTaint`.
    """
    if review:
        if not resume:
            t.pop("runTaint", None)
            return None
        return _valid_record(t.get("runTaint"))
    cur = session_key(t)
    if resume:
        seed = active_taint(t)
        if seed:
            t["runTaint"] = dict(seed)
        return seed
    sess = _valid_record(t.get("sessionTaint"))
    if cur and sess and sess.get("session") == cur:
        t["runTaint"] = dict(sess)
        return sess
    t.pop("runTaint", None)
    if sess and (not cur or sess.get("session") != cur):
        t.pop("sessionTaint", None)
    return None


def run_taint(t: Mapping[str, Any] | None, msg: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Return taint metadata for the evaluated run `(t, msg)`, or None if the run is clean."""
    if isinstance(msg, Mapping) and "taint" in msg:
        rec = _valid_record(msg.get("taint"))
        if rec:
            return rec
    if isinstance(t, Mapping):
        active = active_taint(t)
        if active and (
            msg is None
            or not msg.get("id")
            or not t.get("lastRunTaint")
            or bool(active.get("session") and active.get("session") == session_key(t))
        ):
            return active
        last = t.get("lastRunTaint")
        if isinstance(last, Mapping) and msg is not None and msg.get("id") and last.get("run") == msg.get("id"):
            rec = _valid_record({"tainted": True, "sources": last.get("sources"), "session": last.get("session")})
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
    """For live mid-run / session permission checks: high-impact classes that must downgrade to a user card."""
    if not isinstance(t, Mapping):
        return []
    info = active_taint(t)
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
    info = active_taint(t)
    note = summary_reason(info, classes)
    return f"{existing_why} · {note}" if existing_why else note

"""Which tool calls a thread's agent may make without a permission card, and the loop that answers its requests."""
import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import shlex
import subprocess
import time
import uuid
from typing import Any
from . import config, fence, grants, intake, ownbranches, policy, stops, store, taint, textrules

# Tools that never need a question.
# Agent (once called Task) starts a sub-agent: each step the sub-agent takes reaches the board on its own, like the thread's.
SAFE_TOOLS = ["TodoWrite", "WebSearch", "WebFetch", "Task", "Agent", "BashOutput"]
# Reading and searching need no question inside the thread's own folder (see read_inside); elsewhere they get a card.
# They are not passed to the CLI as allowed tools, so a read outside the folder reaches the board.
READ_TOOLS = ["Read", "Grep", "Glob", "LS", "NotebookRead"]
# Files and folders that hold keys, tokens or passwords: reading them always gets a card, whatever else allows it.
SECRET_DIRS = {".ssh", ".aws", ".gnupg"}
SECRET_NAMES = {".env", ".git-credentials", ".npmrc", ".pypirc", ".netrc", "_netrc", ".credentials.json"}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
# the sign-ins of the CLIs the agents use: gh (hosts.yml), Codex (auth.json), Claude (.credentials.json)
SECRET_TAILS = (("gh", "hosts.yml"), ("github cli", "hosts.yml"), (".codex", "auth.json"), (".claude", ".credentials.json"))
# the same, as text anywhere in a glob, a pattern or a command (one table with the command classifier's, so a
# command this check sees naming a key file is one the classifier reads too)
SECRET_TEXT = policy.KEYS_TEXT
# the CLI asks (through the board) before reading these even inside the folder, where it would otherwise read freely
ASK_RULES = [f"Read({g})" for g in ("**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx", "**/id_*",
                                    "**/.git-credentials", "**/.npmrc", "**/.pypirc", "**/.netrc", "**/.ssh/**",
                                    "**/data/runtime/**", "**/relay-key", "**/.aws/**", "**/.gnupg/**", "~/.config/gh/**", "~/.codex/auth.json",
                                    "~/.claude/.credentials.json")]


def is_secret_path(raw: object) -> bool:
    """raw names a file or folder that holds secrets (see SECRET_*)."""
    s = str(raw or "").strip().strip("\"'")
    if not s:
        return False
    parts = [x.lower() for x in re.split(r"[\\/]+", s) if x]
    if not parts:
        return False
    name = parts[-1]
    if "/data/runtime/" in "/" + "/".join(parts) + "/" or name == "relay-key":
        return True
    if policy.example_path(s):
        return False
    if SECRET_DIRS & set(parts) or name in SECRET_NAMES or name.startswith((".env.", "id_")) or name.endswith(SECRET_SUFFIXES):
        return True
    return any(len(parts) >= 2 and (parts[-2], parts[-1]) == tail for tail in SECRET_TAILS)


def mentions_secret(text: object) -> bool:
    """A glob, a search pattern or a command that names a secret file anywhere in it."""
    return bool(SECRET_TEXT.search(policy.key_text(str(text or ""))))


def inside(cwd: object, raw: object) -> bool:
    """raw (relative to cwd, or absolute) resolves to cwd itself or something under it, links followed."""
    if not cwd:
        return False
    if config.is_unc(cwd) or config.is_unc(raw):
        return False
    s = str(raw or "").strip().strip("\"'")
    if s.startswith(("~", "%")) or (os.name != "nt" and re.match(r"^[A-Za-z]:", s)):
        return False                                 # a home or variable path, or a Windows drive we can't check here
    try:
        base = pathlib.Path(str(cwd)).resolve()
        target = (base / s).resolve() if s else base
    except (OSError, ValueError, RuntimeError):
        return False
    b, t = os.path.normcase(str(base)), os.path.normcase(str(target))
    return t == b or t.startswith(b.rstrip("\\/") + os.sep)


READ_PATH_KEYS = {"Read": ("file_path",), "NotebookRead": ("notebook_path",), "LS": ("path",), "Grep": ("path",),
                  "Glob": ("path",)}


def read_inside(cwd: object, tool: str, inp: dict[str, Any]) -> bool:
    """A read tool's request stays inside the thread's folder and names no secret. A missing path means the folder."""
    if tool not in READ_PATH_KEYS or not isinstance(inp, dict):
        return False
    for k in READ_PATH_KEYS[tool]:
        v = inp.get(k)
        if v is None or v == "":
            if k in ("file_path", "notebook_path"):
                return False
            v = "."
        if not isinstance(v, str) or not inside(cwd, v) or is_secret_path(v):
            return False
    # a pattern can walk out of the folder (../**) or into secrets (**/.env)
    for k in ("pattern", "glob"):
        v = inp.get(k)
        if tool in ("Glob", "Grep") and isinstance(v, str) and k == ("pattern" if tool == "Glob" else "glob"):
            if ".." in v or v.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:", v) or mentions_secret(v):
                return False
    return True


def secret_request(tool: str, inp: object) -> bool:
    """Any tool's request that names a secret path: always a card (also for tools the thread allowed for good)."""
    if not isinstance(inp, dict):
        return False
    for k in ("file_path", "notebook_path", "path"):
        if isinstance(inp.get(k), str) and is_secret_path(inp[k]):
            return True
    for k in ("pattern", "glob", "command"):
        if isinstance(inp.get(k), str) and mentions_secret(inp[k]):
            return True
    return False

# Read-only commands every thread may run without a card. Each entry is a command prefix (matched on whole words).
SAFE_COMMANDS = ["find", "grep", "rg", "ls", "cat", "head", "tail", "wc", "pwd", "which",
                 "git status", "git log", "git diff", "git show", "git branch", "git rev-parse", "git ls-files",
                 "gh pr view", "gh pr list", "gh pr checks", "gh run view", "gh run list",
                 "docker ps", "docker network ls", "docker volume ls", "docker inspect", "docker logs",
                 "Get-ChildItem", "Get-Content", "Select-String", "Get-Process", "Test-Path"]
EXACT_ONLY = {"pwd"}
# Words that turn a listed command into one that changes things; such a request still shows a card.
UNSAFE_WORDS = {"find": ["-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"],
                "git branch": ["-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "--force", "-f",
                               "--set-upstream-to", "-u", "--unset-upstream", "--edit-description"],
                "git diff": ["--output", "--ext-diff"], "git log": ["--output", "--ext-diff"],
                "git show": ["--output", "--ext-diff"],
                "rg": ["--pre"]}                         # rg --pre=<cmd> runs a program on every file
SHELL_OPERATORS = [";", "&", "|", ">", "<", "`", "$(", "\n", "\r"]


def allow_patterns():
    """--allowedTools patterns for shell commands: none with a prefix. A pattern like Bash(git status:*) or
    PowerShell(Get-ChildItem:*) is matched by the CLI without the board seeing the command, and a prefix can't tell
    `Get-ChildItem .` from `Get-ChildItem (New-Item x)` or `git diff --output=x`. So every shell command goes through the
    board's permission path, where safe_command() reads the whole command. Only exact, argument-free forms are listed."""
    return [f"Bash({c})" for c in sorted(EXACT_ONLY)]


# A read-only command may contain only plain words: no character that can start another command, a sub-expression
# (PowerShell's (...) $(...) @(...) {...}, bash's $... `...`), a redirect, or a variable. Whatever the word it is in.
FORBIDDEN_CHARS = set("()[]{}$@`;&|<>\n\r")
# git runs programs named in a repository's config even for reads: core.fsmonitor (status, diff, ls-files), an external
# diff or textconv (diff, log, show), gpg (signatures), aliases, submodules' own configs. The thread's agent can write
# that config, and Claude's Bash tool keeps its working folder between calls, so the board can't know which repository a
# `git status` runs in. So bare git commands are never auto-allowed here: they get a card (unless Claude's own mode allows them).
# The decision engine gets its git facts from git_facts() instead, which switches all of that off.
NEVER_AUTO = {"git"}


# The ONLY options each auto-allowed command may carry. An allow-list, not a deny-list: options that run a program
# (rg --pre / --hostname-bin / -z, find -exec / -fprint*, ...) aren't listed, and neither is anything new or unknown,
# so they get a card. Short flags may be combined (-nH) and may carry a number (-n5, -A3, head -20).
_PS = "powershell"
SAFE_OPTIONS: dict[str, dict[str, Any]] = {
    "rg": {"short": "nlicSswFxovuHNUaABCmegtTjMEfr",
           "long": "line-number files-with-matches files-without-match ignore-case count count-matches smart-case "
                   "case-sensitive word-regexp fixed-strings line-regexp only-matching invert-match unrestricted "
                   "with-filename no-filename multiline text after-context before-context context max-count regexp "
                   "glob iglob type type-not threads max-columns encoding file replace hidden no-ignore no-ignore-vcs files "
                   "type-list json no-heading heading color sort sortr max-depth max-filesize stats vimgrep column "
                   "no-line-number trim null quiet passthru byte-offset no-messages"},
    "grep": {"short": "rniIlcvwxEFoHhsqABCmeaz",
             "long": "recursive line-number ignore-case files-with-matches files-without-match count "
                     "invert-match word-regexp line-regexp extended-regexp fixed-strings basic-regexp only-matching "
                     "with-filename no-filename no-messages quiet silent after-context before-context context max-count "
                     "regexp include exclude exclude-dir color colour text binary-files null null-data"},
    "find": {"words": "-name -iname -path -ipath -wholename -iwholename -type -xtype -maxdepth -mindepth -newer -mtime -mmin "
                      "-atime -amin -ctime -cmin -size -print -print0 -empty -not -o -a -and -or -regex -iregex -prune "
                      "-readable -writable -executable -perm -user -group -links -P -depth -xdev -mount -true -false "
                      "-samefile -inum -noleaf !"},
    "ls": {"short": "lahRtrS1dAFGiknopsuxXUcCmQvwbBDg",
           "long": "all almost-all human-readable recursive color sort reverse directory classify size time "
                   "group-directories-first full-time inode literal quoting-style format width"},
    "cat": {"short": "nbsAvETte", "long": "number number-nonblank squeeze-blank show-all show-ends show-tabs show-nonprinting"},
    "head": {"short": "nczqv", "long": "lines bytes quiet silent verbose zero-terminated"},
    "tail": {"short": "ncfFqvsz", "long": "lines bytes follow quiet silent verbose retry sleep-interval zero-terminated"},
    "wc": {"short": "lwcmL", "long": "lines words bytes chars max-line-length"},
    "which": {"short": "a", "long": "all"},
    "pwd": {},
    "gh pr view": {"short": "Rqtc", "long": "json jq template comments repo"},
    "gh pr list": {"short": "RqtsLBHAlSda", "long": "json jq template state limit base head author label search repo draft assignee"},
    "gh pr checks": {"short": "Rqti", "long": "json jq template repo required watch interval fail-fast"},
    "gh run view": {"short": "Rqtjva", "long": "json jq template log log-failed job repo verbose attempt exit-status"},
    # On run list, -w filters by workflow. On run view it opens a browser.
    "gh run list": {"short": "RqtLwbseuca", "long": "json jq template limit workflow branch status event user commit repo all created"},
    "docker ps": {"short": "aqfnls", "long": "all quiet format filter no-trunc last latest size"},
    "docker network ls": {"short": "qf", "long": "quiet format filter no-trunc"},
    "docker volume ls": {"short": "qf", "long": "quiet format filter"},
    "docker inspect": {"short": "fs", "long": "format type size"},
    "docker logs": {"short": "tfn", "long": "tail since until timestamps follow details"},
    "Get-ChildItem": {_PS: "path literalpath filter include exclude recurse depth force name file directory hidden readonly "
                           "system attributes"},
    "Get-Content": {_PS: "path literalpath totalcount head first tail last raw encoding delimiter readcount wait asbytestream"},
    "Select-String": {_PS: "path literalpath pattern simplematch casesensitive context list notmatch allmatches quiet "
                           "encoding include exclude raw noemphasis"},
    "Get-Process": {_PS: "name id fileversioninfo"},
    "Test-Path": {_PS: "path literalpath pathtype isvalid filter include exclude olderthan newerthan"},
}


# Only these short options take an attached numeric argument. Other digits
# must be literal flags in the command's own list (e.g. ls -1).
_COUNT_FLAGS = {"head": "nc", "tail": "ncs", "grep": "ABCm", "rg": "ABCmjM",
                "gh pr list": "L", "gh pr checks": "i", "gh run list": "L", "docker logs": "n"}


def options_allowed(cmd: str, rest: list[str]) -> bool:
    """Every option in rest is on cmd's read-only list (SAFE_OPTIONS). Words not starting with '-' are paths and
    patterns. EVERY word starting with '-' is checked, wherever it stands: a bare '--' doesn't end the check, because
    it can be the value of the option before it (`rg -e -- --pre=x`: ripgrep reads '--' as the pattern and then runs
    --pre). Checking a value as if it were an option can only refuse more, never allow more. A command with no
    entry allows no options at all."""
    spec = SAFE_OPTIONS.get(cmd)
    if spec is None:
        return False
    short, long_ = set(spec.get("short", "")), set(spec.get("long", "").split())
    words, ps = set(spec.get("words", "").split()), set(spec.get(_PS, "").split())
    for w in rest:
        if w == "--":
            continue                                 # not an end of options (see above); harmless on its own
        if not w.startswith("-") or w == "-" or (cmd in ("head", "tail") and re.fullmatch(r"-[0-9]+", w)):
            continue                                 # a path, a pattern, stdin, or a count (head -20)
        if ps:                                       # PowerShell: -Name or -Name:value, full names, any case
            if w[1:].split(":", 1)[0].lower() not in ps:
                return False
        elif words:                                  # find: whole predicate words
            if w not in words:
                return False
        elif w.startswith("--"):
            if w[2:].split("=", 1)[0] not in long_:
                return False
        else:                                        # -nH, -A3, -n5: letters, optionally ending in a number
            letters = w[1:]
            count = re.fullmatch(r"([a-zA-Z]+)[0-9]+", letters)
            if count and count[1][-1] in _COUNT_FLAGS.get(cmd, ""):
                letters = count[1]
            if not set(letters) <= short:
                return False
    return True


# commands whose words are files and folders: every path must stay inside the thread's folder and name no secret
PATH_COMMANDS = {"find", "grep", "rg", "ls", "cat", "head", "tail", "wc", "Get-ChildItem", "Get-Content", "Select-String",
                 "Test-Path"}


def paths_inside(cwd: object, words: list[str]) -> bool:
    """Every word that could be a path (a plain word, or an option's value after = or :) is inside cwd and no secret.
    A search pattern is checked the same way: that can only refuse more. Without a known folder, nothing passes."""
    if not cwd:
        return False
    for w in words:
        vals = [w] if not w.startswith("-") else [x for x in re.split(r"[=:]", w, maxsplit=1)[1:]]
        for v in vals:
            if v in ("", "-", "--"):
                continue
            if mentions_secret(v) or is_secret_path(v) or not inside(cwd, v):
                return False
    return True


def safe_command(cmd, cwd=None):
    """True when cmd is ONE simple read-only command from SAFE_COMMANDS made of plain words only (see FORBIDDEN_CHARS),
    without any of its write-capable options. git commands never (see NEVER_AUTO)."""
    cmd = (cmd or "").strip()
    if not cmd or any(op in cmd for op in SHELL_OPERATORS) or FORBIDDEN_CHARS & set(cmd):
        return False
    words = cmd.split()
    if words[0].lower().removesuffix(".exe") in NEVER_AUTO:
        return False
    low = [w.lower() for w in words]
    for c in SAFE_COMMANDS:
        cw = c.lower().split()
        if low[:len(cw)] != cw or (c in EXACT_ONLY and len(words) != len(cw)):
            continue
        # the shell joins quoted pieces: --out"put" and --out'put' and --out\put are all --output
        rest = [re.sub(r"[\"'\\]", "", w) for w in words[len(cw):]]
        if not options_allowed(c, rest):
            return False                             # an option that isn't on the command's read-only list
        # paths as written (the shell keeps a Windows path's backslashes) and as joined above: both must pass
        if c in PATH_COMMANDS and not (paths_inside(cwd, words[len(cw):]) and paths_inside(cwd, rest)):
            return False                             # a path outside the thread's folder, or a secret file
        bad = UNSAFE_WORDS.get(c, [])
        for w in rest:
            opt = w.split("=", 1)[0]
            for b in bad:
                if w == b or w.startswith(b + "=") or (b.startswith("--") and w.startswith(b)):
                    return False
                # git takes any unambiguous prefix of a long option: --outp=x is --output=x
                if b.startswith("--") and opt.startswith("--") and len(opt) > 3 and b.startswith(opt):
                    return False
                # find's actions have variants (-fprint0, -fprintf, -execdir): any option starting with one is unsafe
                if c == "find" and opt.startswith(b):
                    return False
            # combined short flags: git branch -fd is -f -d
            if c == "git branch" and re.fullmatch(r"-[A-Za-z]{2,}", w) and set(w[1:]) & set("dDmMcCfu"):
                return False
        return True
    return False


def _local_name(folder: str, word: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", word) and ".." not in word
                and paths_inside(folder, [word]))


def _simple_read(part: str, folder: str) -> bool:
    # Split only a deliberately small Bash grammar. Quoting is supported solely for
    # a single SELECT, with no functions except count(*), extensions or dot commands.
    # -readonly alone still executes ~/.sqliterc. Match the exact hardened
    # invocation returned by the bridge, including the empty init file.
    sql_prefix = f"sqlite3 -batch -safe -init {os.devnull} -readonly "
    sql = re.fullmatch(re.escape(sql_prefix) + r"""([\w./-]+) (['"])(select +(?:\*|count\(\*\)|\w+(?:, *\w+)*) +from +\w+"""
                       r"""(?: +limit +[0-9]+)?;?)\2""", part, re.I | re.ASCII)
    if sql:
        return (_local_name(folder, sql[1]) and not is_secret_path((pathlib.Path(folder) / sql[1]).resolve()))
    if not re.fullmatch(r"[a-zA-Z0-9_.,:/= +\-]+", part):
        return False
    words = part.split()
    if words[:2] == ["mkdir", "-p"]:
        return len(words) == 3 and _local_name(folder, words[2])
    if words[:1] == ["git"]:
        # Only the hardened argv submitted by the bridge. Bare git can execute
        # repository-configured helpers, even for status (see NEVER_AUTO).
        prefix = ["git", *config.GIT_SAFE]
        tail = words[len(prefix):]
        if words[:len(prefix)] != prefix:
            return False
        # Even with GIT_SAFE, status can execute a clean filter from .gitattributes.
        return (tail[:4] == ["log", "--no-ext-diff", "--no-textconv", "--no-show-signature"]
                and all(re.fullmatch(r"--oneline|--decorate|--all|--graph|-n?\d+|-n|\d+|HEAD", w) for w in tail[4:]))
    return words[0] in {"cat", "head", "tail", "wc", "pwd", "ls", "grep", "rg", "gh"} and safe_command(part, folder)


def _new_order_path(folder: str, name: str) -> bool:
    # Plain, dedicated payload names only. Do not follow links or overwrite existing files.
    if not re.fullmatch(r"(?:order|orch-send)(?:-[A-Za-z0-9_-]{1,64})?\.json", name):
        return False
    path = pathlib.Path(folder) / name
    if policy.file_verdict("Write", {"file_path": str(path)}, folder, str(config.DATA)).action != "allow":
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _order_json(value: str) -> bool:
    try:
        body = json.loads(value)
    except (ValueError, RecursionError):
        return False
    return (isinstance(body, dict) and set(body) == {"thread", "text"}
            and isinstance(body["thread"], str) and bool(re.fullmatch(r"T[0-9]+", body["thread"]))
            and isinstance(body["text"], str) and bool(body["text"].strip()))


def _order_write(command: str, folder: str) -> bool:
    # Fixed format, quoted literal and noclobber. No interpolation or arbitrary redirection.
    match = re.fullmatch(r"\(set -C && printf '%s' '([^'\r\n]+)' > ([A-Za-z0-9_.-]+)\)", command)
    return bool(match and _order_json(match[1]) and _new_order_path(folder, match[2]))


def _board_call(command: str) -> bool:
    # One literal URL, no second transfer, config, proxy, redirect or output options.
    # shlex alone would erase the distinction between quoted JSON and Bash
    # brace expansion. Accept only complete literal tokens, never interpolation.
    literal = r"""(?:[a-zA-Z0-9_@./:-]+|'[^']*'|"(?:[^"\\]|\\["\\])*")"""
    if (re.search(r"[\x00-\x1f$`]", command)
            or not re.fullmatch(rf"curl(?: +{literal})+", command)):
        return False
    args = shlex.split(command)
    # Disable ~/.curlrc and ambient proxies before any other options.
    if args[:4] != ["curl", "-q", "--noproxy", "*"]:
        return False
    origin = f"http://127.0.0.1:{config.PORT}"
    route = ""
    data = post = False
    it = iter(args[4:])
    for arg in it:
        if not route and arg.startswith(origin + "/api/"):
            route = arg.removeprefix(origin + "/api/")
            if route not in ("health", "send"):
                return False
        elif arg in ("-s", "-sS", "-fsS", "--silent", "--show-error", "--fail"):
            continue
        elif arg in ("-X", "--request") and next(it, "") == "POST":
            post = True
        elif arg in ("-H", "--header") and next(it, "") in ("Origin: " + origin, "Content-Type: application/json"):
            continue
        elif arg in ("-d", "--data", "--data-binary", "--data-raw") and not data:
            # curl opens @file at execution, after our permission check. Only
            # literal JSON binds the approved bytes to the actual transfer.
            data = _order_json(next(it, ""))
            if not data:
                return False
        else:
            return False
    if route == "health":
        return not post and not data
    return data and route == "send"


# Under store.lock. Only the latest run per thread, bounded by the step decision cap.
# Normalize whitespace between literal words only. Preserve every operand and flag.
_run_steps: dict[str, tuple[str, set[tuple[str, tuple[str, ...]]]]] = {}


def _command_shape(req: dict[str, Any]) -> tuple[str, ...]:
    inp = req.get("input")
    if req.get("tool") != "Bash" or not isinstance(inp, dict) or set(inp) - {"command", "description", "timeout"}:
        return ()
    command = inp.get("command")
    if not isinstance(command, str) or not re.fullmatch(r"[a-zA-Z0-9_. +/=-]{1,2048}", command):
        return ()
    words = tuple(command.split())
    # The bridge cannot bind a future invocation to the same executable,
    # scripts, dependencies or config. Never retain such approvals, even for
    # identical argv. These Bash builtins only inspect names or shell state.
    if words in (("pwd", "-P"), ("pwd", "-L"), ("jobs", "-p")):
        return words
    if (len(words) == 3 and words[:2] in (("type", "-t"), ("command", "-v"))
            and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", words[2])):
        return words
    return ()


def remember_step(t: dict[str, Any], req: dict[str, Any]) -> None:
    tid, run = str(req.get("thread") or ""), str(req.get("run") or "")
    shape = _command_shape(req)
    if not tid or not run or run != t.get("runId") or not shape:
        return
    if tid not in _run_steps or _run_steps[tid][0] != run:
        _run_steps[tid] = (run, set())
    _run_steps[tid][1].add((str(req.get("cwd") or t.get("cwd") or ""), shape))


def _step_rule(t: dict[str, Any], req: dict[str, Any], command: str, cwd: str) -> str:
    # _route checks current refusals, secrets and command classes before every lookup.
    if req["tool"] != "Bash" or not cwd or policy.tier("flagged-step") == policy.U:
        return ""
    memo = _run_steps.get(str(req.get("thread")))
    if memo and memo[0] == req.get("run") == t.get("runId") and (cwd, _command_shape(req)) in memo[1]:
        return "the orchestrator already allowed this command in this run"
    if cwd != t.get("cwd"):
        return ""
    if req.get("thread") == t.get("id") == "ORCH":
        if _board_call(command):
            return "ORCH calling this Board’s local API"
        if _order_write(command, cwd):
            return "ORCH creating a Board send payload"
    parts = re.split(r"&&|\||;(?=\s|$)", command)
    if all(part.strip(" ") and _simple_read(part.strip(" "), cwd) for part in parts):
        return "read-only commands or directory creation with mkdir -p"
    return ""


def _log_rule(req: dict[str, Any], more: dict[str, Any]) -> None:
    if more.get("by") == "rule" and req.get("tool") in ("Bash", "PowerShell"):
        store.log_decision({"thread": req["thread"], "decision": "step", "verdict": "allow", "source": "rule",
                            "reason": more.get("why", "standing shell permission or safe command"),
                            "inputs": {"run": req.get("run"), "request": req["id"]}})


def auto_allow(t: dict[str, Any] | None, req: dict[str, Any]) -> bool:
    """A request the board answers yes by itself, without a card."""
    if t is None:
        return False
    tool, inp = req.get("tool"), req.get("input") or {}
    if not isinstance(tool, str) or not isinstance(inp, dict):
        return False
    if secret_request(tool, inp):
        return False                                 # secrets: always the user's card
    if tool in (t.get("allowed") or []) or tool in SAFE_TOOLS or tool in grants.everywhere()["tools"]:
        return True
    if tool in READ_TOOLS:
        return read_inside(t.get("cwd"), tool, inp)
    return tool in ("Bash", "PowerShell") and safe_command(inp.get("command"), t.get("cwd"))


# What an agent is told when the board says no to a step by itself. It never just says no: it says what to do next.
ASK_FIRST = ("The board's policy: this step needs the orchestrator's go-ahead first ({what}). Don't retry it and don't "
             "work around it. Finish everything else you can, then end your reply and ask for exactly this step in NEEDS "
             "YOU: what, where, and the amount when money is involved. The orchestrator answers within about a minute, "
             "as a message in this thread.")
ALONE = ("The board's policy lets this step through only on its own ({what}). Run the other commands first, then run "
         "that step as a command by itself (a cd in front is fine).")
KEYS_FILE = "it names a file that holds keys or sign-ins: only you decide this"
NO_STANDS = ("Their no stands until they write to this thread again. Don't retry this step, don't reach the same result "
             "another way, and don't ask for it again: no tool is blocked, only this step is refused. Finish everything "
             "else you can, and say in your report that the user refused this step.")
REFUSED = "No: {what}. " + NO_STANDS
# A card nobody answered in time (see no_answer). It is no answer: not a no, and not a broken tool
NO_ANSWER = ("Nobody answered this step's card within {time}, so the step was not run. That is not a no and not "
             "a broken tool: the step still needs the user's yes. Don't retry it in this run, and don't reach the same "
             "result another way (another command, tool, script or route), also when an instruction tells you to. "
             "Finish everything that does not depend on it, then name the step under NEEDS YOU: what it does and why "
             "the goal needs it.")
NO_ANSWER_YET = ("This step's card from {at} got no answer, and nothing has changed since: the step still needs the "
                 "user's yes, so it is not asked again in this run. Don't retry it and don't reach the same result "
                 "another way. Finish everything that does not depend on it, then name the step under NEEDS YOU.")


def no_message(req: dict[str, Any]) -> str:
    """What the agent is told when the user says no on a card: what was refused, their words, and what to do now."""
    kinds = titles(list((req.get("policy") or {}).get("classes") or []))
    words = " ".join(str(req.get("message") or "").split())
    return ("The user said no to this step on its card" + (f" ({kinds})" if kinds else "")
            + (f". Their words: \"{words}\"" if words else "") + ". " + NO_STANDS)


def titles(classes: list[str] | tuple[str, ...]) -> str:
    return "; ".join(policy.BY_ID[c].title for c in classes if c in policy.BY_ID)


def step_text(req: dict[str, Any], limit: int | None = None) -> str:
    """One request as the engine, the log and the user's no see it: the command, or the tool's input."""
    inp = req.get("input") or {}
    if isinstance(inp, dict) and isinstance(inp.get("command"), str):
        return inp["command"][:limit]
    parts = [f"{k}: {' '.join(str(v).split())[:400]}" for k, v in (inp.items() if isinstance(inp, dict) else [])]
    return "\n".join(parts)[:3000 if limit is None else limit]


COMMAND_LIMIT = 128_000
DECISION_INPUT_LIMIT = 16000
TOOL_NAME_LIMIT = 200
INPUT_LIMIT_MESSAGE = ("The complete tool input exceeds the decision limit of 16000 characters. "
                       "No step was run; a clipped preview cannot establish its scope.")


def request_limit_error(req: dict[str, Any]) -> str:
    """Reject incomplete generic evidence before routing, persistence or a resumed decision."""
    if req.get("inputIncomplete"):
        return "The complete tool input is unavailable. This step was not run."
    tool = req.get("tool")
    if not isinstance(tool, str):
        return "The tool name must be a string. This step was not run."
    if not isinstance(req.get("input"), dict):
        return "The tool input must be a JSON object. This step was not run."
    if len(tool) > TOOL_NAME_LIMIT:
        return "The tool name exceeds the limit of 200 characters. This step was not run."
    if tool in ("Bash", "PowerShell") and len(str(req["input"].get("command") or "")) > COMMAND_LIMIT:
        return f"The complete command exceeds {COMMAND_LIMIT} characters. Split the work into smaller steps."
    if tool not in ("Bash", "PowerShell", *policy.FILE_TOOLS):
        try:
            if not fence.json_within_limit(req["input"], DECISION_INPUT_LIMIT):
                return INPUT_LIMIT_MESSAGE
        except (TypeError, ValueError, RecursionError):
            return "The complete tool input cannot be represented as JSON. This step was not run."
    return ""


def decision_text(req: dict[str, Any]) -> str:
    """Decision evidence, separate from the short display/refusal text. Never decode opaque task text."""
    if req.get("tool") in ("Bash", "PowerShell", *policy.FILE_TOOLS):
        return step_text(req)
    return fence.json_text(req.get("input") or {})


def said_no(no: dict[str, Any], classes: list[str] | tuple[str, ...] = ()) -> tuple[str, dict[str, Any]]:
    """The answer to a step the user already refused on a card: no at once, and no second card."""
    return "deny", {"message": REFUSED.format(what=grants.refusal_words(no)), "by": "your no",
                    "classes": list(classes or no.get("classes") or []),
                    "why": "you said no to this on a card and have not written to the thread since"}


# Steps that stop, start or restart the engines every thread on this PC shares (Docker Desktop and the WSL it runs
# on, or the PC itself). One thread at a time: after one ran, another thread's same step is refused for a while.
# 5 Dec: six restarts by five threads within half an hour, each allowed on its own, took the engine and the
# containers on it down. Each entry: a pattern, and what the step did in plain words ({verb} from the pattern's
# first group). Tests add their own marker entries here.
_SVC = r"[\"']?(com\.docker\.service|docker|wslservice|lxssmanager)\b"
ENGINE_STEPS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\bdocker(?:\.exe)?\s+desktop\s+(restart|stop|start|shutdown|kill)\b"), "{verb} Docker Desktop"),
    (re.compile(r"(?i)\bwsl(?:\.exe)?\s+(--shutdown)\b"), "shut down WSL"),
    (re.compile(r"(?i)\bwsl(?:\.exe)?\s+(--terminate|-t)\s"), "stopped a WSL distribution"),
    (re.compile(r"(?i)\b(restart|stop)-service\b[^|;&\n]*?" + _SVC), "{verb} the Docker or WSL service"),
    (re.compile(r"(?i)\b(?:net|sc)(?:\.exe)?\s+(stop)\s+" + _SVC), "{verb} the Docker or WSL service"),
    (re.compile(r"(?i)\b(stop)-process\b[^|;&\n]*?(docker\s*desktop|com\.docker\.backend|wslservice)"), "{verb} Docker Desktop"),
    (re.compile(r"(?i)\btask(kill)(?:\.exe)?\b[^|;&\n]*?(docker\s*desktop|com\.docker\.backend|wslservice)"),
     "{verb} Docker Desktop"),
    (re.compile(r"(?i)(docker\s+desktop\.exe)"), "started Docker Desktop"),
    (re.compile(r"(?im)(?:^\s*|[;&|(]\s*)(shutdown)(?:\.exe)?(?:\s|$)"), "shut down or restarted this PC"),
    (re.compile(r"(?i)\b(restart|stop)-computer\b"), "{verb} this PC"),
]
_VERBS = {"restart": "restarted", "stop": "stopped", "start": "started", "shutdown": "shut down", "kill": "stopped"}
ONE_AT_A_TIME_S = 600       # how long another thread's same step waits after one ran
ENGINE_BUSY = ("{tid} {what} at {at}. Wait for it: check with `docker info` until it answers. Don't start, stop or "
               "restart it yourself.")


def engine_step(command: object) -> str:
    """What a command does to the shared engines, in plain words ("restarted Docker Desktop"), or ""."""
    for pat, what in ENGINE_STEPS:
        m = pat.search(str(command or ""))
        if m:
            g = (m.group(1) if m.groups() else "") or ""
            return what.format(verb=_VERBS.get(g.lower(), g.lower() + "ed"))
    return ""


def engine_step_ran(req: dict[str, Any]) -> None:
    """A step went through (by the policy, the orchestrator, a card or an earlier yes): when it is one on the shared
    engines, it is the last one, in its own place in the board's state. Under the lock."""
    inp = req.get("input") or {}
    what = engine_step(inp.get("command")) if req.get("tool") in ("Bash", "PowerShell") and isinstance(inp, dict) else ""
    if what:
        store.state["engineStep"] = {"thread": str(req.get("thread") or ""), "what": what, "at": store.now(),
                                     "step": textrules.short(" ".join(str(inp.get("command")).split()), 300)}


def engine_busy(t: dict[str, Any], command: str) -> dict[str, Any] | None:
    """Another thread ran a step on the shared engines a moment ago, and this command is one too: no at once, without
    a card and without the orchestrator. The same thread may go on (its own retries). Under the lock."""
    last = store.state.get("engineStep")
    if not isinstance(last, dict) or not engine_step(command) or last.get("thread") == t.get("id"):
        return None
    if time.time() - store.ts(last.get("at")) > ONE_AT_A_TIME_S:
        return None
    at = time.strftime("%H:%M", time.localtime(store.ts(last.get("at"))))
    return {"message": ENGINE_BUSY.format(tid=last.get("thread") or "another thread", what=last.get("what"), at=at),
            "by": "one at a time", "why": f"{last.get('thread')} {last.get('what')} at {at}; one thread at a time"}


def keys_read_by_policy(tool: str, inp: dict[str, Any], cwd: str = "") -> bool:
    """A shell command that names a key file: the command classifier says what it does with it (only using a key is
    the agent's own; creating one, reading it out, moving, changing or deleting it is not), so the policy decides it
    like any other step. 5 Dec: `ls -la ~/.ssh` and `ssh -i key host uptime` got the user's card for naming a key."""
    command = inp.get("command")
    return (tool in ("Bash", "PowerShell") and isinstance(command, str)
            and (bool(policy.credential_kinds(command, cwd)) or policy.new_fixture_command(command, cwd)))


def keys_file(t: dict[str, Any], req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """A file tool's request that names a key file (a Read, a Grep in it), or a command whose use of one is not
    known: reading out credentials. A go-ahead for that in force lets it through, as for every other kind of step."""
    cls = ["change-credentials"]
    no = grants.refusal_of(t, classes=cls)
    if no:
        return said_no(no, cls)
    run = str(req.get("run") or "") or None
    tier, ok = policy.tier(cls[0]), grants.current(t, run).get(cls[0])
    if tier == policy.T or ok == "user" or (ok == "orchestrator" and tier == policy.O):
        if tier == policy.U:
            grants.used(t, cls, run or grants.run_now(t))
        why = "it has a go-ahead: " if ok else "the policy leaves this to the agent: "
        return "allow", {"by": "policy", "classes": cls, "why": why + titles(cls)}
    if tier == policy.O:
        return "orchestrator", {"classes": cls, "why": "this needs the orchestrator's go-ahead first: " + titles(cls)}
    return "card", {"policy": {"classes": cls, "why": KEYS_FILE}}


def _drop_file(req: dict[str, Any]) -> None:
    try:
        (config.PENDING / f"{req.get('id')}.json").unlink()
    except OSError:
        pass


def no_answer(req: dict[str, Any], why: str, waited: object = 0) -> dict[str, Any] | None:
    """The permission bridge stopped waiting for this request (perm_mcp.py): nobody answered its card in time (why
    "time"), or the agent's CLI took the question back ("withdrawn": the run was stopped or steered). The card
    leaves the page, the agent is told that the step was not run and still needs its yes, and the thread goes on. A
    request that got its answer at the last moment keeps it. Returns the line for the decision log, or None when
    there was nothing to close. 6 Dec: the CLI gave up on three cards after 30 minutes each; the step was not run,
    the agent took it for a broken tool, and the cards stayed on the page with nobody listening. Under the lock."""
    was = req.get("state")
    if was not in ("waiting", "deciding"):
        return None
    tid = str(req.get("thread") or "")
    t = store.state["threads"].get(tid)
    classes = [c for c in (req.get("policy") or {}).get("classes") or [] if c in policy.BY_ID]
    try:
        mins = max(1, round(float(str(waited)) / 60))
    except ValueError:
        mins = 1
    took = f"{mins} minute{'' if mins == 1 else 's'}"
    if why == "time":
        ask_first = was == "deciding" and bool(classes)      # the orchestrator's step: its answer never came
        req.update(state="unanswered", auto=True, by="no answer",
                   message=ASK_FIRST.format(what=titles(classes)) if ask_first else NO_ANSWER.format(time=took))
        reason = (f"the orchestrator's answer did not come within {took}: the agent asks for the step in its report"
                  if ask_first else f"nobody answered the card within {took}: the step was not run and still needs "
                                    "the user's yes")
    else:
        req.update(state="expired", message="The run took this question back before it was answered.")
        reason = "the agent's run took the question back before it was answered"
    req["endedAt"] = store.now()
    _drop_file(req)
    if t and t.get("run") == "running" and t.get("status") == "need" and not waiting_cards(tid):
        t["status"] = "working"                      # back to work, unless another card of this thread still waits
    held = None
    if why == "time" and not ask_first and t is not None:
        held = hold_unanswered(t, req, classes, took)
    return {"thread": tid, "decision": "card-unanswered" if why == "time" else "card-withdrawn", "source": "rule",
            "classes": classes, "reason": reason, "message": textrules.short(step_text(req, 400), 300),
            **({"held": {"rule": held.get("rule", ""), "userAlone": held.get("userAlone", [])}} if held else {}),
            "inputs": {"run": str(req.get("run") or ""), "request": str(req.get("id") or "")}}


def hold_unanswered(t: dict[str, Any], req: dict[str, Any], classes: list[str], took: str) -> dict[str, Any]:
    """A card nobody answered in time is never dropped quietly (19 Dec: steps of T587 went unanswered for 25 minutes
    each, the owner never saw a prompt, and the thread never ran them): the step is held for an answer. When the run is
    over the board asks it as its own question in "needs you", with the exact command and the rule that matched
    (decisions.held_question); the orchestrator hears it as an event, and may approve it in its own name when no kind
    of it stays the user's alone (grants.approve_held). Each card is kept as its own entry, with its own command and
    rule: a second card never overwrites the first. Returns the held step. Under the lock."""
    rule = " ".join(str((req.get("policy") or {}).get("why") or "").split()) or \
        ("; ".join(policy.BY_ID[c].title for c in classes) if classes else "a card of the user's")
    # held_of combines all cards and their owner-only classes. Store the complete command. Even whitespace inside quotes affects approval scope.
    command = step_text(req)
    card = {"command": command, "rule": rule, "classes": list(dict.fromkeys(classes)), "took": took, "at": store.now(),
            "userAlone": [c for c in classes if c in grants.USER_ALONE]}
    restore_cards(t)
    old = stops.pending_ask(t)
    cards = [c for c in held_cards(old) if c.get("command") != command] + [card]
    return stops.set_pending_ask(t, held_of(cards, old if old and not old.get("card") else None)) or {}


def restore_cards(t: dict[str, Any]) -> None:
    """Return a displayed question to the pending set before another turn replaces it."""
    asked = t.get("askedStep") or {}
    cards = held_cards(asked)
    if not cards:
        return
    pending = stops.pending_ask(t)
    new = held_cards(pending)
    commands = {c["command"] for c in new}
    stops.set_pending_ask(t, held_of([c for c in cards if c["command"] not in commands] + new,
                                     pending if pending and not pending.get("card") else None))
    t.pop("askedStep", None)
    t.pop("askedClasses", None)


def superseded(t: dict[str, Any], by: str) -> list[dict[str, Any]]:
    """A newer instruction from the orchestrator or a signed supervisor reached the thread: the unanswered cards it
    still carries (shown as its question, or waiting to be asked) are stale now, and go. 22 Dec: one card from 16:10
    was raised again after each of three relayed instructions (19:02-19:14), in place of what the thread reported. A
    card of a kind this sender may never approve (grants.alone_for) stays for the user; so does the orchestrator's own
    held step, unless a supervisor, whose word counts as the user's here, sent the newer one. Returns the cards that
    went. Under the lock."""
    asked, pending = t.get("askedStep") or {}, stops.pending_ask(t)
    cards = held_cards(asked) + held_cards(pending)
    gone = [c for c in cards if not grants.alone_for(by, [k for k in c.get("classes") or [] if k in policy.BY_ID],
                                                    c.get("command"))]
    prose = pending if isinstance(pending, dict) and not pending.get("card") and pending.get("q") else None
    drop_prose = prose is not None and grants.is_supervisor(by) and not grants.alone_for(by, prose.get("classes") or [],
                                                                                        prose.get("q"))
    if not gone and not drop_prose:
        return []
    restore_cards(t)                                 # what was shown goes back with the rest, then the stale ones go
    pending = stops.pending_ask(t)
    commands = {str(c.get("command")) for c in gone}
    keep = [c for c in held_cards(pending) if str(c.get("command")) not in commands]
    prose = None if drop_prose or not pending or pending.get("card") else pending
    if keep or prose:
        stops.set_pending_ask(t, held_of(keep, prose) if keep else {k: v for k, v in (prose or {}).items() if k != "cards"})
    else:
        stops.pop_pending_ask(t)
    return [*gone, *([{"command": str(pending.get("q")), "rule": "the orchestrator's held step", "classes":
                       list(pending.get("classes") or [])}] if drop_prose and pending else [])]


def held_cards(held: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The unanswered cards a held step carries, each with its own command and rule (an older single-card shape is
    read as one card)."""
    if not isinstance(held, dict):
        return []
    cards = [c for c in held.get("cards") or [] if isinstance(c, dict) and c.get("command")]
    if not cards and held.get("card") and held.get("command"):
        cards = [{"command": held["command"], "rule": held.get("rule", ""), "classes": list(held.get("classes") or []),
                  "userAlone": list(held.get("userAlone") or []), "at": held.get("at", ""), "took": ""}]
    return cards


def held_of(cards: list[dict[str, Any]], prose: dict[str, Any] | None = None) -> dict[str, Any]:
    """The held step for these cards, plus the orchestrator's own held step (prose) when there is one. The summary
    fields (q, why, classes, rule) are built from the cards, which stay apart."""
    if prose:
        return {**{k: v for k, v in prose.items() if k != "cards"}, "cards": cards}
    rules = list(dict.fromkeys(str(c.get("rule") or "") for c in cards))
    return {"q": "; then ".join(f"run `{c['command']}`" for c in cards),
            "at": min(str(c.get("at") or "") for c in cards) if cards else store.now(),
            "why": " · ".join(f"its card got no answer{' in ' + str(c['took']) if c.get('took') else ''}; "
                              f"rule: {c.get('rule')}" for c in cards),
            "classes": list(dict.fromkeys(k for c in cards for k in c.get("classes") or [])),
            "card": True, "rule": " · ".join(r for r in rules if r), "command": str(cards[-1]["command"]) if cards else "",
            "userAlone": list(dict.fromkeys(k for c in cards for k in c.get("userAlone") or [])), "cards": cards}


def with_cards(new: dict[str, Any], old: dict[str, Any] | None) -> dict[str, Any]:
    """The orchestrator's held step (new), keeping the unanswered cards an earlier held step still carries."""
    cards = held_cards(old)
    return held_of(cards, new) if cards else new


def still_held(t: dict[str, Any], held: dict[str, Any] | None, user_at: str) -> dict[str, Any] | None:
    """What of a held step still waits for an answer when the board decides the thread's next step. Each unanswered
    card stands on its own: it goes only when the user said no to it (that step, or its kind) or a go-ahead for its
    exact command stands now, never because some other message came in between. The orchestrator's own held step goes
    when the user wrote since (their message decides) or said no to its kind. Under the lock."""
    if not isinstance(held, dict):
        return None
    keep = []
    for c in held_cards(held):
        kinds = [k for k in c.get("classes") or [] if k in policy.BY_ID]
        if grants.refusal_of(t, step=str(c["command"]), classes=kinds):
            continue
        have = grants.current(t, command=str(c["command"]))
        if kinds and all(have.get(k) == "user" for k in kinds):
            continue
        keep.append(c)
    if held.get("card"):
        return held_of(keep) if keep else None
    prose: dict[str, Any] | None = held
    if user_at > str(held.get("at") or "") or grants.refusal_of(t, classes=[c for c in held.get("classes") or []]):
        prose = None
    if prose:
        return held_of(keep, prose) if keep else {k: v for k, v in prose.items() if k != "cards"}
    return held_of(keep) if keep else None


def run_ended(tid: str) -> None:
    """The thread's run is over: a question it still had open has nobody waiting for its answer, so it is no card
    any more. Under the lock."""
    lane = intake.run_id() if tid == "ORCH" else ""      # the orchestrator's intake run goes on: its cards stay
    for p in store.state["permissions"]:
        if p.get("thread") == tid and p.get("state") in ("waiting", "deciding") and not (lane and str(p.get("run") or "") == lane):
            p.update(state="expired", message="The run that asked this is over.", endedAt=store.now())
            _drop_file(p)


def unanswered_cards(tid: str, run: str) -> list[dict[str, Any]]:
    """The cards of one run of the thread that nobody answered in time, oldest first. One the user has written to
    the thread after is none of them: they are back, and their message decides. Under the lock."""
    wrote = max((str(m.get("at") or "") for m in store.state["messages"] if m.get("thread") == tid and grants._mine(m)),
                default="")
    return [p for p in store.state["permissions"]
            if p.get("thread") == tid and p.get("state") == "unanswered" and str(p.get("run") or "") == run
            and str(p.get("endedAt") or p.get("at") or "") >= wrote]


def unanswered_of(tid: str, run: str, step: str, classes: list[str] | tuple[str, ...] = ()) -> dict[str, Any] | None:
    """The card of this run that nobody answered and that covers a step: the same step word for word, or a step of
    a kind that card named. Under the lock."""
    want = " ".join((step or "").split())
    for p in reversed(unanswered_cards(tid, run)):
        if (want and want == " ".join(step_text(p).split())) or set(classes) & set((p.get("policy") or {}).get("classes") or []):
            return p
    return None


def not_asked_again(p: dict[str, Any], classes: list[str] | tuple[str, ...] = ()) -> tuple[str, dict[str, Any]]:
    """The answer to a step whose card got no answer earlier in this run: no at once, and no second card that
    would wait as long again."""
    at = time.strftime("%H:%M", time.localtime(store.ts(p.get("at")))) if store.ts(p.get("at")) else "earlier in this run"
    return "deny", {"message": NO_ANSWER_YET.format(at=at), "by": "no answer",
                    "classes": list(classes or (p.get("policy") or {}).get("classes") or []),
                    "why": f"its card from {at} got no answer in this run: not asked a second time"}


def unanswered_lines(tid: str, run: str, step: bool = False) -> list[str]:
    """What the engine is told about the cards of the thread's last run that nobody answered (step: for a decision
    on one step in the middle of a run). Under the lock."""
    cards = unanswered_cards(tid, run)
    if not cards:
        return []
    said = []
    for p in cards:
        at = time.strftime("%H:%M", time.localtime(store.ts(p.get("at")))) if store.ts(p.get("at")) else "?"
        kinds = [c for c in (p.get("policy") or {}).get("classes") or [] if c in policy.BY_ID]
        whose = "; ".join(f"{c}: {policy.BY_ID[c].title}" for c in kinds) or "a card of the user's"
        said.append(f"- at {at}: {textrules.short(' '.join(step_text(p, 400).split()), 200)} ({whose})")
    tail = (["A step that reaches the same result by another command, tool, script or route gets deny, and SAY tells",
             "the agent to leave it out, finish the rest and ask for it under NEEDS YOU.", ""] if step else
            ["A step in a class of the user's is still theirs: never send the agent to the same result by another "
             "command, tool, script or route, and never allow it yourself. When the goal needs the step, ask the user "
             "once (ask-user, with its CLASS), saying in plain words what the step does; when you believe the board "
             "misread a harmless step, say so in the question: the user decides. When the goal does not need it, "
             "leave it out and say so."])
    return ["A CARD NOBODY ANSWERED (in this run the agent asked for a step on a permission card; nobody answered in "
            "time, so the step was not run). That is no answer: not a no, and not a fault of a tool or of the board:",
            *said, *tail]


def went_through(t: dict[str, Any] | None, req: dict[str, Any]) -> None:
    """A command was let through, by whoever decided it (the policy, the thread's own settings, the orchestrator): the
    kinds of step in it that stood on the user's own yes are this run's now, so that yes ends with the run. 6 Dec: a
    push the user had allowed once went through on the thread's own settings, was never booked as used, and the yes
    stood for every later run. Under the lock."""
    tool, inp = req.get("tool"), req.get("input") or {}
    command = inp.get("command") if tool in ("Bash", "PowerShell") and isinstance(inp, dict) else None
    if t is None or not isinstance(command, str) or not command.strip():
        return
    try:
        hits = policy.classify_command(command, str(req.get("cwd") or t.get("cwd") or ""))
        grants.used(t, list(dict.fromkeys(h.cls for h in hits)), str(req.get("run") or "") or grants.run_now(t))
    except Exception as error:
        logging.getLogger(__name__).warning("went_through failed (%s)", type(error).__name__)
        # the answer is on its way to the agent: a booking that fails must never keep it back


def route(t: dict[str, Any] | None, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """What the board does with one permission request, by the user's policy and the go-aheads in force:
      ("allow", {...})         yes at once, no card
      ("deny", {"message"})    no at once, with what the agent should do instead
      ("orchestrator", {...})  the orchestrator decides this step on the spot (steps.py); the user is not asked
      ("card", {...})          the user's card
    A step whose card got no answer earlier in this run gets no second card: it would wait as long again.
    Under the lock."""
    if error := request_limit_error(req):
        return "deny", {"message": error, "by": "input limit"}
    what, more = _route(t, req)
    from . import decisions                          # the thread's recorded decisions on this kind and resource
    if carried := decisions.carried_route(t, req, what, more):
        return carried
    if what == "card" and t is not None:
        quiet = unanswered_of(str(req.get("thread") or ""), str(req.get("run") or "") or grants.run_now(t), step_text(req),
                              (more.get("policy") or {}).get("classes") or ())
        if quiet:
            return not_asked_again(quiet, (more.get("policy") or {}).get("classes") or ())
    return what, more


def _route(t: dict[str, Any] | None, req: dict[str, Any], *, guard_only: bool = False) -> tuple[str, dict[str, Any]]:
    tool, inp = req.get("tool"), req.get("input") or {}
    if t is None or not isinstance(tool, str) or not isinstance(inp, dict):
        return "card", {}
    # the user's no on a card stands until they write to the thread again: the same step is not asked a second time
    no = grants.refusal_of(t, step_text(req))
    if no:
        return said_no(no)
    if tool in policy.FILE_TOOLS:
        key = policy.FILE_TOOLS[tool]
        path = inp.get(key)
        folder = str(t.get("cwd") or "")
        file_input = inp
        if isinstance(path, str) and path.strip() and not re.match(r"^(?:[/\\~$%]|[A-Za-z]:)", path.strip().strip("\"'")):
            file_input = {key: os.path.join(str(req.get("cwd") or folder), path)}
        v = policy.file_verdict(tool, file_input, folder, str(config.DATA))
        if v.action == "refuse":
            return "deny", {"message": v.why, "by": "file policy", "classes": v.classes}
        if v.action == "allow":
            return "allow", {"by": "policy", "classes": v.classes, "why": v.why}
        if t.get("engine") == "codex" and v.action == "user" and not secret_request(tool, inp):
            return "card", {"policy": {"classes": v.classes, "why": v.why}}
    if secret_request(tool, inp) and not keys_read_by_policy(tool, inp, str(req.get("cwd") or t.get("cwd") or "")):
        return keys_file(t, req)
    run = str(req.get("run") or "") or None
    command = inp.get("command") if tool in ("Bash", "PowerShell") else None
    if isinstance(command, str) and command.strip():
        busy = engine_busy(t, command)               # one thread at a time on the engines all threads share
        if busy:
            return "deny", busy
        cwd = str(req.get("cwd") or t.get("cwd") or "")
        own = ownbranches.of(str(req.get("thread") or t.get("id") or ""))
        v = policy.command_verdict(command, cwd, grants.current(t, run, command=command), own)
        if guard_only and v.classes:
            return "card", {}                        # don't spend a grant on a speculative rewrite
        if v.action == "refuse":                     # a merge whose head is behind main on a shared file or is not green
            #                                          (policy.MERGE_REFUSED), or a gh run watch that asks GitHub every 3 seconds
            by = "GitHub call check" if "gh-run-watch" in v.classes else "merge check"
            return "deny", {"message": v.why, "by": by, "classes": v.classes}
        if v.action == "user":
            no = grants.refusal_of(t, classes=v.need)
            if no:                                   # another command for a kind of step they refused
                return said_no(no, v.need)
            where = " · ".join(str(x) for x in (cwd, t.get("title"), t.get("where")) if x)
            if policy.second_look(command, where, v.need):
                # the rules read words: the orchestrator looks at what the step really does first (steps.py); a step
                # that really is the user's, or that it can't tell, still becomes their card
                return "orchestrator", {"classes": list(v.need), "why": v.why, "check": True,
                                        "live": policy.live_step(command, where)}
            return "card", {"policy": {"classes": list(v.need), "why": v.why}}
        if v.action == "orchestrator":
            tainted = taint.downgrade_for_classes(t, list(v.need), have=grants.current(t, run, command=command))
            if tainted:
                return "card", {
                    "taintDowngraded": True,
                    "policy": {
                        "classes": list(v.need),
                        "why": taint.card_reason(v.why, t, tainted),
                        "taintDowngraded": True,
                    },
                }
            return "orchestrator", {"classes": list(v.need), "why": v.why}
        if v.classes and v.clean:
            # every step in it is the agent's own under the policy, or has its go-ahead, and nothing else rides along
            mine = [c for c in v.classes if policy.tier(c) == policy.U]
            grants.used(t, mine, run or grants.run_now(t))
            return "allow", {"by": "policy", "classes": v.classes,
                             "why": v.why or "the policy leaves this to the agent: " + titles(v.classes)}
        if v.classes and policy.command_verdict(command, cwd, own_branches=own).action in ("user", "orchestrator"):
            # the command hook sent it here for a step that has its go-ahead
            if policy.rides_along(command, cwd):
                # other commands are chained to it: "by itself" is something the agent can do
                return "deny", {"message": ALONE.format(what=titles(v.classes)), "classes": v.classes}
            more = policy.more_than_its_step(command, grants.current(t, run, command=command), cwd)
            if more:
                # it already is by itself: a script file it runs, code it spells or a file it writes may do more than the
                # step found in it. "Run it by itself" could never pass (13 Dec: five rounds): the orchestrator looks at
                # what it does (steps.py), and without its answer the user's card decides
                return "orchestrator", {"classes": list(v.classes), "script": more,
                                        "why": f"the step has its go-ahead, but {more}"}
            return "deny", {"message": ALONE.format(what=titles(v.classes)), "classes": v.classes}
        # a held card that named no kind of step, approved as this exact command (grants.approve_held)
        if not v.classes and (by := grants.approved_command(t, command, run)):
            grants.used(t, [grants.FLAGGED], run or grants.run_now(t))
            return "allow", {"by": "approval", "approvedBy": by,
                             "why": f"{grants.by_words(by)} approved this exact command"}
        # A standing shell permission does not cover an unclassified extra step.
        if not v.classes and (why := _step_rule(t, req, command, cwd)):
            return "allow", {"by": "rule", "why": why}
        if guard_only:
            return "card", {}                        # standing shell access cannot justify a rewrite
        if not v.classes and auto_allow(t, req):
            return "allow", {"by": "rule"}
    elif auto_allow(t, req):
        return "allow", {"by": "rule"}
    if policy.tier("flagged-step") != policy.U:
        return "orchestrator", {"classes": ["flagged-step"], "why": "the agent's own safety check stopped this step"}
    return "card", {}


NO_ALWAYS = grants.PER_STEP     # these kinds always require a fresh yes for the next step


def always_kinds(req: dict[str, Any]) -> list[str]:
    """The kinds of step "always" on this card allows for good: its classes except the per-step boundaries. Empty
    for a card without classes: there "always" allows the tool."""
    pol = req.get("policy") or {}
    if pol.get("why") == KEYS_FILE:
        return []
    return [c for c in pol.get("classes") or [] if c in policy.BY_ID and c not in NO_ALWAYS]


def card_answered(req: dict[str, Any], allow: bool, always: bool = False, every_thread: bool = False,
                  words: str = "") -> None:
    """The user answered a waiting card (req["state"] is set already). Under the lock.
      allow once     their yes covers the rest of this step in this run
      always         this kind of step (the card's classes) is allowed for good in this thread, or in every thread
                     when they chose that; a card without classes allows its tool for good, as before. Never more
                     than the card named
      no             their no stands for this step and its kind until they write to the thread again"""
    t = store.state["threads"].get(str(req.get("thread") or ""))
    if t is None:
        return
    run = str(req.get("run") or "")
    classes = list((req.get("policy") or {}).get("classes") or [])
    if allow and always and always_kinds(req):
        grants.card_allowed(t, classes, run)     # mixed cards still grant the per-step kinds for this step
        grants.card_always(t, always_kinds(req), run, every_thread)
    elif allow and always and not classes:
        t.setdefault("allowed", [])
        if req["tool"] not in t["allowed"]:
            t["allowed"].append(req["tool"])
        if every_thread:
            grants.tool_always(str(req["tool"]))
    elif allow and classes:
        # their yes to this step covers the rest of it in this run: no second card for the next command
        grants.card_allowed(t, classes, run)
    if allow:
        went_through(t, req)                         # what else in the command stood on an earlier yes of theirs
    if not allow and req.get("state") == "denied" and not req.get("auto") and req.get("by") in (None, "user"):
        # their no stands for this step and its kind until they write to the thread again: the board refuses a repeat
        # by itself, and neither the agent nor the orchestrator asks a second time
        grants.card_refused(t, classes, step_text(req), run, words, str(req.get("tool") or ""))
    if t.get("run") == "running" and not waiting_cards(str(req.get("thread"))):
        t["status"] = "working"                      # back to work, unless another card of this thread still waits


# The orchestrator answers a thread's card (POST /api/cards/answer) only where the user's policy would have let it
# decide anyway, or where the card is a false alarm: the agent only reads files that git tracks in its own folder
# (a committed example credentials.json is project content, not a sign-in). The CLIs' sign-in files never count.
READERS = {"cat", "type", "head", "tail", "less", "more", "bat", "get-content", "gc"}


def read_paths(tool: object, inp: object) -> list[str]:
    """The files a request only reads: a Read, or one plain reading command with nothing chained to it. [] otherwise."""
    if not isinstance(inp, dict):
        return []
    if tool in ("Read", "NotebookRead"):
        v = inp.get("file_path") or inp.get("notebook_path")
        return [v] if isinstance(v, str) and v.strip() else []
    command = inp.get("command")
    if tool not in ("Bash", "PowerShell") or not isinstance(command, str):
        return []
    if any(op in command for op in SHELL_OPERATORS) or "$" in command or "%" in command:
        return []
    try:
        words = [w.strip("\"'") for w in shlex.split(command, posix=False)]
    except ValueError:
        return []
    if not words or words[0].lower() not in READERS:
        return []
    return [w for w in words[1:] if w and not w.startswith("-") and not w.isdigit()]


def _git(cwd: pathlib.Path, *args: str, data: bytes | None = None) -> str | None:
    """One git read with every option that could run a program switched off (config.GIT_SAFE: the repository's own
    config is the agent's to write, and this runs as the board). Its output, or None when it fails."""
    try:
        r = subprocess.run(["git", *config.GIT_SAFE, *args], cwd=str(cwd), input=data, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else None


def tracked_in(cwd: object, raw: str) -> bool:
    """raw lies inside the thread's folder (or a worktree under it), is no CLI sign-in file, is committed (in HEAD) and
    unchanged since: its content is the committed blob's, compared with --no-filters (no filter program runs) and
    with CRLF line ends read as LF (a Windows checkout). Staged, changed, untracked or ignored files don't count."""
    if not cwd or not inside(cwd, raw):
        return False
    target = (pathlib.Path(str(cwd)) / raw.strip().strip("\"'")).resolve()
    parts = [x.lower() for x in target.parts]
    if any(len(parts) >= 2 and (parts[-2], parts[-1]) == tail for tail in SECRET_TAILS) or not target.is_file():
        return False
    committed = _git(target.parent, "rev-parse", "--verify", "--quiet", f"HEAD:./{target.name}")
    if not committed:
        return False
    try:
        data = target.read_bytes()
    except OSError:
        return False
    for body in dict.fromkeys((data, data.replace(b"\r\n", b"\n"))):
        if _git(target.parent, "hash-object", "--no-filters", "--stdin", data=body) == committed:
            return True
    return False


def false_alarm(t: dict[str, Any] | None, req: dict[str, Any]) -> bool:
    """A card about reading out keys whose request only reads files git tracks in the thread's own folder."""
    classes = list((req.get("policy") or {}).get("classes") or [])
    if t is None or classes != ["change-credentials"]:
        return False
    paths = read_paths(req.get("tool"), req.get("input"))
    return bool(paths) and all(tracked_in(t.get("cwd"), p) for p in paths)


def orchestrator_may_answer(t: dict[str, Any] | None, req: dict[str, Any]) -> tuple[bool, str]:
    """(may it, why): the card's every kind of step is the agent's or the orchestrator's under the policy now, or it
    is a false alarm (see false_alarm). Any other card stays the user's. Not under the lock: it may run git."""
    pol = req.get("policy") or {}
    classes = list(pol.get("classes") or [])
    if req.get("taintDowngraded") or pol.get("taintDowngraded"):
        return False, "taint flow rule downgraded this card to user confirmation"
    tainted = taint.downgrade_for_classes(t, classes)
    if tainted:
        return False, taint.summary_reason(taint.active_taint(t), tainted)
    if classes and all(policy.tier(c) in (policy.T, policy.O) for c in classes):
        return True, "the policy gives this to the agent or the orchestrator: " + titles(classes)
    if false_alarm(t, req):
        return True, "a false alarm: it only reads files git tracks in the thread's own folder"
    kept = [c for c in classes if policy.tier(c) == policy.U]
    return False, ("the policy keeps this step for the user" + (": " + titles(kept) if kept else
                                                                 " (the card names no kind of step)"))


def orchestrator_answered(req: dict[str, Any], allow: bool) -> None:
    """The orchestrator answered a waiting card (req["state"] is set already). Unlike the user's answer it covers this
    one request only: no yes for the rest of the run (a false alarm on a tracked file must not open the next real key
    read) and no standing no. Under the lock."""
    t = store.state["threads"].get(str(req.get("thread") or ""))
    if t is None:
        return
    if allow:
        went_through(t, req)
    if t.get("run") == "running" and not waiting_cards(str(req.get("thread"))):
        t["status"] = "working"


def waiting_cards(tid: str) -> list[dict[str, Any]]:
    """The thread's permission cards that wait for the user's answer. Under the lock."""
    return [p for p in store.state["permissions"] if p.get("thread") == tid and p.get("state") == "waiting"]


def answer_file(req: dict[str, Any], allow: bool, message: str | None = None) -> None:
    """Only a bridge started by an older board (no proof in its request) reads its answer from a file."""
    if not req.get("proof_sha256"):
        (config.DECISIONS / f"{req['id']}.json").write_text(json.dumps({"allow": allow, "message": message}), encoding="utf-8")


# Runs an older board started and this one re-attached: their bridge still writes its question into data/pending/.
# A run this board starts asks over HTTP (POST /api/perm/ask), where the board can check who asks; a file in
# pending/ can be written by any program, so one is taken only for these runs (and only for the run it names).
FILE_BRIDGE_RUNS: set[str] = set()
REQUEST_KEYS = ("id", "thread", "run", "tool", "input", "at", "proof_sha256", "cwd")


def request_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep the bridge envelope; the execution folder is context, never a new file permission."""
    req = {k: raw[k] for k in REQUEST_KEYS if k in raw}
    if isinstance(req.get("tool"), str) and req["tool"] in policy.FILE_TOOLS and isinstance(req.get("input"), dict):
        key = policy.FILE_TOOLS[req["tool"]]
        req["input"] = {key: req["input"].get(key)}
    cwd = req.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip() or config.is_unc(cwd) or any(ord(c) < 32 for c in cwd):
        req.pop("cwd", None)
    return req


def same_question(old: dict[str, Any], raw: dict[str, Any]) -> bool:
    """A retry may not reuse an old answer for a different command, tool or execution folder."""
    req = request_fields(raw)
    return all(old.get(k) == req.get(k) for k in ("thread", "run", "proof_sha256", "tool", "input", "cwd"))


def file_request_ok(t: dict[str, Any] | None, req: dict[str, Any]) -> bool:
    run = str(req.get("run") or "")
    return bool(t) and bool(run) and run in FILE_BRIDGE_RUNS and run == str((t or {}).get("runId") or "")


def take(f: pathlib.Path) -> str:
    """One request file an older bridge wrote (see FILE_BRIDGE_RUNS). Anything else in pending/ is dropped."""
    try:
        req = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(req, dict) or not re.fullmatch(r"[0-9a-f]{6,64}", str(req.get("id") or "")) or f.stem != req["id"]:
        return ""                                    # not a request the bridge wrote
    with store.lock:
        t = store.state["threads"].get(str(req.get("thread") or ""))
        ok = file_request_ok(t, req) or any(p["id"] == req["id"] for p in store.state["permissions"])
    if not ok:
        try:
            f.unlink()
        except OSError:
            pass
        store.log_decision({"thread": str(req.get("thread") or "BOARD")[:20], "decision": "request-file-refused",
                            "source": "board", "reason": "not from a run an older board started: new runs ask over HTTP"})
        return ""
    return take_request(req, f)


GH_STEP = re.compile(r"\bgh\b.*\bmerge\b", re.I | re.S)


def current_question(req):
    tid, run = req.get("thread"), req.get("run")
    t = store.state["threads"].get(tid)
    return bool(run and t and ((t.get("runId") == run and t.get("run") == "running")
                               or (tid == "ORCH" and intake.run_id() == run)))


def look_ahead(req: dict[str, Any]) -> dict[Any, Any] | None:
    """A merge command: what GitHub says for its check (policy.gh_memo), asked here, outside the board's lock, and
    handed to the decision inside it. A merge check takes 20 seconds on this PC; inside the lock it held up the whole
    board, and the bridge (10 s for a reply) asked again and was told the question was already taken. None for any other
    step."""
    inp = req.get("input")
    cmd = inp.get("command") if isinstance(inp, dict) and req.get("tool") in ("Bash", "PowerShell") else None
    if not (isinstance(cmd, str) and GH_STEP.search(cmd)):
        return None
    with store.lock:
        if not current_question(req) or any(p["id"] == req.get("id") for p in store.state["permissions"]):
            return None
        t = dict(store.state["threads"][req["thread"]])
    try:
        with policy.gh_memo() as answers:
            policy.command_verdict(cmd, str(req.get("cwd") or t.get("cwd") or ""))
        return answers
    except Exception:
        return None                                  # the decision asks again for itself


def take_request(raw: dict[str, Any], f: pathlib.Path | None = None) -> str:
    """One question of the permission bridge: answer it by the policy and the board's rules, hand it to the
    orchestrator (the request then stands as "deciding": the caller starts steps.decide for it), or show the user
    its card. Returns what was done ("" when it is not a new request). Only the bridge's own fields are kept."""
    req = {k: raw[k] for k in REQUEST_KEYS if k in raw}
    if not re.fullmatch(r"[0-9a-f]{6,64}", str(req.get("id") or "")):
        return ""
    if f is None and not re.fullmatch(r"[0-9a-f]{64}", str(req.get("proof_sha256") or "")):
        return ""                                    # over HTTP only the bridge that keeps the secret can ask
    if error := request_limit_error(req):
        if f is not None:
            answer_file(req, False, error)             # an older file bridge still needs its bounded denial
            f.unlink(missing_ok=True)
            return "deny"
        return ""                                    # no partial card or unbounded denied input is persisted
    req = request_fields(raw)
    memo = look_ahead(req)
    with store.lock:
        if again := next((p for p in store.state["permissions"] if p["id"] == req["id"]), None):
            return "again" if f is None and same_question(again, req) else ""
        t = store.state["threads"].get(str(req.get("thread") or ""))
        if memo is not None and not current_question(req):
            return ""
        with policy.gh_memo(memo or {}):
            what, more = route(t, req)
        if more.get("taintDowngraded"):
            req["taintDowngraded"] = True
        if more.get("policy"):
            req["policy"] = more["policy"]
            if always_kinds(req):
                # what "always" on this card would allow for good, in the card's own words; a card for reading out
                # or changing keys has no "always": it is asked again in every run
                req["policy"]["always"] = titles(always_kinds(req))
        if what in ("allow", "deny"):
            # "always allow" and the policy apply at once, also inside the run that is going
            req["state"] = "allowed" if what == "allow" else "denied"
            req["auto"] = True
            req["by"] = more.get("by") or "policy"
            if more.get("message"):
                req["message"] = more["message"]
            if more.get("classes"):
                req.setdefault("policy", {"classes": more["classes"], "why": more.get("why", "")})
            store.state["permissions"].append(req)
            if what == "allow":
                engine_step_ran(req)
                went_through(t, req)
            answer_file(req, what == "allow", more.get("message"))
            if f is not None:
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
        elif what == "orchestrator":
            # not the user's: the orchestrator decides it while the agent waits (steps.py)
            req["state"] = "deciding"
            req["policy"] = {"classes": more["classes"], "why": more.get("why", "")}
            if more.get("script"):
                req["policy"]["script"] = more["script"]     # a step with its go-ahead that runs a script: look at what it does
            if more.get("check"):
                req["policy"]["check"] = True        # a second look at a step the rules keep for the user
                if more.get("live"):
                    req["policy"]["live"] = True     # on one of the user's production systems: reads only
            store.state["permissions"].append(req)
        else:
            req["state"] = "waiting"
            store.state["permissions"].append(req)
            if t:
                t["status"] = "need"
    _log_rule(req, more)
    store.save_and_push()
    return what


def peek(raw: dict[str, Any]) -> dict[str, Any]:
    """The command hook (policy_hook.py) asks before Claude's own safety check can: is this step approved right now by
    the policy or by a go-ahead in force (the same answer the permission bridge would give at once)? Only a yes is acted
    on: it is booked as an allowed step, and the hook tells Claude Code "allow", so the auto-mode classifier does not
    second-guess what the board approved. Anything else (a no, a card, the orchestrator's look) is left to the normal
    path: nothing is booked, no card shown, and the hook goes on as before. Returns {"allow": bool, "why": str}."""
    if request_limit_error(raw):
        return {"allow": False}
    req = request_fields(raw)
    req.pop("proof_sha256", None)
    if req.get("tool") not in ("Bash", "PowerShell", *policy.FILE_TOOLS) or not isinstance(req.get("input", {}), dict):
        return {"allow": False}
    if req["tool"] in policy.FILE_TOOLS:
        key = policy.FILE_TOOLS[req["tool"]]
        path = req.get("input", {}).get(key)
        if not isinstance(path, str) or not path.strip():
            return {"allow": False}
        req["input"] = {key: path}                  # file content is neither permission metadata nor an audit record
    req["id"] = uuid.uuid4().hex[:12]
    req["proof_sha256"] = hashlib.sha256(secrets.token_bytes(16)).hexdigest()    # nobody fetches an answer to this
    memo = look_ahead(req)
    with store.lock:
        t = store.state["threads"].get(str(req.get("thread") or ""))
        if t is None or (memo is not None and not current_question(req)) or str(req.get("run") or "") != str(t.get("runId") or ""):
            return {"allow": False}                      # only the run that is going has a go-ahead to act on
        # A bridge may propose a guarded Bash command. Book only a step-rule
        # match. Otherwise the bridge asks normally about the original input.
        original = raw.get("guardOriginal")
        guarded = original is not None
        with policy.gh_memo(memo or {}):
            if guarded:
                if (req["tool"] != "Bash" or not isinstance(original, str) or grants.refusal_of(t, original)
                        or not isinstance(req["input"].get("command"), str) or not req["input"]["command"].strip()):
                    return {"allow": False}
                what, more = _route(t, req, guard_only=True)
            else:
                what, more = route(t, req)
        if what != "allow" or (guarded and more.get("by") != "rule"):
            return {"allow": False}
        req.update(state="allowed", auto=True, by=more.get("by") or "policy", hook=True,
                   at=req.get("at") or store.now())
        if more.get("classes"):
            req["policy"] = {"classes": more["classes"], "why": more.get("why", "")}
        store.state["permissions"].append(req)
        engine_step_ran(req)
        went_through(t, req)
    _log_rule(req, more)
    store.save_and_push()
    return {"allow": True, "why": str(more.get("why") or ""), **({"guarded": True} if guarded else {})}


def watch_permissions():
    from . import steps                             # here, not at the top: steps needs the engine, which needs this module
    while True:
        try:
            for f in config.PENDING.glob("*.json"):
                if take(f) == "orchestrator":
                    steps.decide_async(f.stem)           # the orchestrator decides it while the agent's tool call waits
        except Exception:
            logging.exception("Permission watcher failed, retrying")
        time.sleep(0.4)

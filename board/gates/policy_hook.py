"""The board's check on shell commands and file mutations an agent wants to run (a Claude Code PreToolUse hook).

It reads the hook's JSON on stdin, sorts the command into the action classes of the user's policy (board/policy.py,
loaded by its path: this runs with `python -I`, once per command, so it stays small and needs nothing installed) and
answers one of:
  nothing   the command is nobody's business but the agent's: Claude's own permission mode decides, as before
  allow     the policy lets the agent do this by itself (for example: sending project files to an AI service), or a
            go-ahead in force for the thread covers it (the board is asked: /api/perm/peek). An explicit allow also
            keeps Claude Code's own auto-mode classifier from second-guessing a step the board has approved (observed
            with Claude Code 2.1.326, tests/real_hook_skips_classifier_once.py; the docs promise it only for
            SendMessage, so a Claude Code update may change it: run that check again after one)
  ask       someone else decides this kind of step: the request goes to the board (the permission bridge). The board
            knows which go-aheads are in force: it answers yes or no at once, or shows the user a card
Whatever goes wrong here, it answers ask: the check failed, so the board decides the command (the permission bridge
reads it again with its own copy of the rules), never the agent's own permission mode. It never says no. That covers
an error or an exit inside the policy code, a verdict this hook does not know or can't put into words, policy code
that prints onto stdout (the answer stays the only thing there), and a check that takes longer than DEADLINE (a
watchdog answers ask before Claude Code's own timeout). Only when not even that answer can be written does it exit 2
with one line on stderr: Claude Code blocks the command then. A hook that can't answer at all (it does not start, or
is killed) is blocked by Claude Code itself: the board registers it with "onFailure": "block" (agents.claude_settings).
A board that does not answer the look at what it approves (board_approves) changes nothing: the step goes to it as a question.
An error leaves one line in the board's data/logs/policy-hook-errors.log (when that folder exists), so a hook
that has stopped checking does not go unnoticed."""
import logging
import hashlib
import http.client
import importlib.util
import json
import os
import pathlib
import re
import shlex
import sys
import threading
import time
import traceback
from types import ModuleType


POLICY_PY = pathlib.Path(__file__).resolve().parents[2] / "board" / "policy.py"   # from board/gates/ up to the board's folder
EXPECT_GHCALLS = ""             # supplied by the run's captured hashes, never read from the helper itself
# what the board names when it starts this hook (agents.claude_settings): set for this process only, never the agent's
OPTIONS = {"--board-home": "BOARD_HOME", "--board-port": "BOARD_PORT", "--board-data": "BOARD_DATA",
           "--board-thread": "BOARD_THREAD", "--board-run": "BOARD_RUN"}
PEEK_WAIT = 5.0                      # seconds the board has to say what it approves; then the hook says nothing
# seconds the whole check may take; then the hook answers ask. Below the timeout the board gives Claude Code for this
# hook (agents.HOOK_TIMEOUT), so the ask arrives before Claude Code gives up on the hook. Env BOARD_HOOK_DEADLINE can
# only make it shorter (a shorter wait only asks sooner).
DEADLINE = 20.0
SILENT = ("none", "pass")            # the verdicts that are nobody's business but the agent's (when not approved)


def read_args(argv: list[str]) -> str:
    """Take the board's folder, port and data folder from the arguments; returns the sha256 the policy code had when
    the board started ('' when not given: an older board)."""
    global EXPECT_GHCALLS
    EXPECT_GHCALLS = ""
    expect, it = "", iter(argv)
    for a in it:
        v = next(it, "")
        if a in OPTIONS:
            os.environ[OPTIONS[a]] = v
        elif a == "--expect":
            expect = v
        elif a == "--expect-ghcalls":
            EXPECT_GHCALLS = v
    return expect


def load_policy(source: bytes | None = None) -> ModuleType:
    """board/policy.py as a module: from the bytes given (the ones whose sha256 was checked), else from the file."""
    spec = importlib.util.spec_from_file_location("board_policy", POLICY_PY)
    if spec is None or spec.loader is None:
        raise ImportError("board/policy.py not found")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["board_policy"] = mod          # dataclass-like helpers look their module up by name
    if source is None:
        spec.loader.exec_module(mod)
    else:
        exec(compile(source, str(POLICY_PY), "exec"), mod.__dict__)  # noqa: S102 -- the bytes just checked
    mod.__dict__["GHCALLS_SHA"] = EXPECT_GHCALLS
    return mod


def board_approves(event: dict, command: str) -> str:
    """Why the board approves this step right now ('' when it does not, or can't be asked): a go-ahead of the user's or
    the orchestrator's for this thread's run, or the policy itself. Needs the thread and run the board named. The
    board books the step as allowed; it never shows a card for this question."""
    thread, run = os.environ.get("BOARD_THREAD", ""), os.environ.get("BOARD_RUN", "")
    port = os.environ.get("BOARD_PORT", "")
    if not (thread and run and port.isdigit()):
        return ""
    tool = event.get("tool_name")
    inp: dict[str, object] = {"command": command}
    context = {"cwd": str(event.get("cwd") or "")}
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        raw = event.get("tool_input")
        inp = {key: raw.get(key) if isinstance(raw, dict) else None}
    body = json.dumps({"thread": thread, "run": run, "tool": tool, "input": inp, **context,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}).encode("utf-8")
    end = time.monotonic() + PEEK_WAIT
    for _attempt in range(2):
        c = None
        try:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return ""
            c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=remaining)
            c.request("POST", "/api/perm/peek", body=body, headers={"Host": f"127.0.0.1:{port}",
                      "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"})
            r = c.getresponse()
            ans = json.loads(r.read()) if r.status == 200 else {}
            break
        except (OSError, http.client.HTTPException, ValueError):
            continue
        finally:
            if c is not None:
                c.close()
    else:
        return ""
    return str(ans.get("why") or "it has a go-ahead") if isinstance(ans, dict) and ans.get("allow") is True else ""


CLI_PROGRAMS = {"git", "gh", "docker", "ssh", "scp", "curl", "az", "aws", "gcloud", "kubectl", "terraform", "pulumi", "helm",
                # raw connections out: a silent verdict for one of these is a check that could not read it (nc -l -e ...)
                "nc", "ncat", "netcat", "socat", "telnet"}


CLI_WRAPPERS = {"env", "watch", "doas", "su", "runuser", "builtin"}
WRAPPER_VALUES = {"env": {"-u", "--unset", "-C", "--chdir", "-a", "--argv0"}, "watch": {"-n", "--interval"},
                  "doas": {"-u", "-C"}, "runuser": {"-u", "--user", "-g", "--group", "-G", "--supp-group"}}


def unwrap_cli(policy: ModuleType, words: list[str]) -> list[str]:
    """Read the command argument of common launchers; never execute the wrapper or its payload."""
    program = policy._prog(words)
    if program not in CLI_WRAPPERS:
        return []
    if program in {"su", "runuser"}:
        for i, word in enumerate(words[1:], 1):
            if word in {"-c", "--command", "--session-command"}:
                return shlex.split(words[i + 1]) if i + 1 < len(words) else []
            if word.startswith(("--command=", "--session-command=")):
                return shlex.split(word.split("=", 1)[1])
            if word.startswith("-c") and len(word) > 2:
                return shlex.split(word[2:])
    i = 1
    while i < len(words):
        word = words[i]
        if word == "--":
            return words[i + 1:]
        if program == "env" and word in {"-S", "--split-string"}:
            return shlex.split(words[i + 1]) + words[i + 2:] if i + 1 < len(words) else []
        if program == "env" and word.startswith("--split-string="):
            return shlex.split(word.split("=", 1)[1]) + words[i + 1:]
        if program == "env" and word.startswith("-S") and len(word) > 2:
            return shlex.split(word[2:]) + words[i + 1:]
        if word in WRAPPER_VALUES.get(program, set()):
            i += 2
        elif word.startswith("-") or (program == "env" and re.match(r"^[A-Za-z_]\w*=", word)):
            i += 1
        else:
            return words[i:]
    return []


CLI_SHELLS = {"sh", "bash", "zsh", "dash", "ash", "ksh", "fish", "csh", "tcsh", "pwsh", "powershell", "cmd"}
CLI_ARGUMENT_DATA_TOOLS = {"echo", "printf", "write-output", "write-host", "rg", "grep", "egrep", "fgrep", "cat", "type",
                           "head", "tail", "wc", "less", "more", "select-string", "sls", "get-content", "gc", "ls", "dir",
                           "get-childitem", "gci", "pwd", "which", "where", "stat", "test-path"}
PARALLEL_VALUE_OPTIONS = {"-j", "--jobs", "-S", "--sshlogin", "--env", "-a", "--arg-file", "--joblog", "--colsep",
                          "--tagstring", "--results"}


def launcher_payload(policy: ModuleType, words: list[str]) -> str | None:
    """The shell text a launcher executes, kept intact so chained commands are read again."""
    program = policy._prog(words)
    if program not in CLI_SHELLS | {"su", "runuser"}:
        return None
    for i, word in enumerate(words[1:], 1):
        low = word.lower()
        if low in {"-c", "--command", "--session-command", "-command", "/c"} or (
                program in CLI_SHELLS and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", word)):
            if i + 1 >= len(words):
                return ""
            return " ".join(words[i + 1:]) if program in {"pwsh", "powershell", "cmd"} else words[i + 1]
        if low.startswith(("--command=", "--session-command=")):
            return word.split("=", 1)[1]
        if program in {"su", "runuser"} and word.startswith("-c") and len(word) > 2:
            return word[2:]
    return None


def cli_programs(policy: ModuleType, command: str) -> set[str]:
    """Read executable arguments and recursively re-read shell payloads without running them."""
    programs: set[str] = set()
    seen_text: set[str] = set()
    seen_words: set[tuple[str, ...]] = set()

    def budget(depth: int) -> None:
        if depth > 12 or len(seen_text) + len(seen_words) > 256:
            raise ValueError("command launcher nesting exceeds the policy check limit")

    def read_words(words: list[str], depth: int) -> None:
        budget(depth)
        key = tuple(words)
        if not words or key in seen_words:
            return
        seen_words.add(key)
        program = policy._prog(words)
        programs.add(program)
        payload = launcher_payload(policy, words)
        if payload is not None:
            read_text(payload, depth + 1)
            return
        if program == "busybox" and len(words) > 1:
            read_words(words[1:], depth + 1)
            return
        if program == "rg":
            for i, word in enumerate(words[1:], 1):
                if word == "--pre" and i + 1 < len(words):
                    read_text(words[i + 1], depth + 1)
                elif word.startswith("--pre="):
                    read_text(word.split("=", 1)[1], depth + 1)
        if program == "find":
            for i, word in enumerate(words):
                if word in {"-exec", "-execdir", "-ok", "-okdir"}:
                    end = next((j for j in range(i + 1, len(words)) if words[j] in {";", "+", "\\;"}), len(words))
                    read_words(words[i + 1:end], depth + 1)
            return
        if program == "parallel":
            i = 1
            while i < len(words) and words[i].startswith("-") and words[i] != "--":
                i += 2 if words[i] in PARALLEL_VALUE_OPTIONS else 1
            if i < len(words) and words[i] == "--":
                i += 1
            end = next((j for j in range(i, len(words)) if words[j] in {":::", "::::"}), len(words))
            read_text(" ".join(words[i:end]), depth + 1)
            return
        unwrapped = unwrap_cli(policy, words)
        if unwrapped:
            read_text(shlex.join(unwrapped), depth + 1)
            return
        rendered = shlex.join(words)
        bare = policy._bare(rendered, wide=True)
        if bare != rendered:
            read_text(bare, depth + 1)
        if program not in CLI_PROGRAMS | CLI_ARGUMENT_DATA_TOOLS:
            # An unknown launcher cannot establish that a literal CLI argument is harmless data.
            # Known text/read tools retain their normal path; their nested commands are read separately.
            for argument in words[1:]:
                candidate = policy._prog(policy._words(argument.split("=", 1)[-1]))
                if candidate in CLI_PROGRAMS:
                    programs.add(candidate)

    def read_text(text: str, depth: int) -> None:
        budget(depth)
        if text in seen_text:
            return
        seen_text.add(text)
        for spelled in policy.spelled_commands(text):
            read_text(spelled, depth + 1)
        for part in set(policy._started(text)):
            bare = policy._bare(part, wide=True)
            read_words(policy._words(part), depth)
            read_words(policy._words(bare), depth)
            for form in {part, bare}:
                try:
                    words = shlex.split(form)
                except ValueError:
                    continue                    # the policy spelling still sees an unterminated CLI command
                read_words(words, depth)

    read_text(command, 0)
    return programs


def sensitive_cli(policy: ModuleType, command: str) -> bool:
    if not hasattr(policy, "_started"):
        # Older policy copies can still leave unrelated tools alone; a named CLI cannot bypass the check.
        return bool(re.search(r"(?i)(?<![\w-])(?:git|gh|docker|ssh|scp|curl|az|aws|gcloud|kubectl|terraform|pulumi|helm)(?:\.(?:exe|cmd|bat|ps1|com))?(?![\w.-])", command))
    return bool(cli_programs(policy, command) & CLI_PROGRAMS)



def additional_read(policy: ModuleType, command: str) -> bool:
    """A few plain read-only forms absent from the policy's existing harmless-glue table."""
    if re.search(r"[;$`%|&<>(){}\n\r]", command) or policy.names_keys(command):
        return False
    words = shlex.split(command)
    if not words:
        return False
    program = policy._prog(words)
    if program == "git":
        if words[1:3] == ["worktree", "list"]:
            return all(w in {"--porcelain", "-z", "--verbose", "-v"} for w in words[3:])
        if words[1:2] == ["grep"]:
            return not any(w.startswith("-O") or (w.startswith("--") and len(w.split("=", 1)[0]) > 2 and
                           any(bad.startswith(w.split("=", 1)[0]) for bad in ("--open-files-in-pager", "--textconv")))
                           for w in words[2:])
    if program == "gh" and words[1:3] == ["issue", "view"]:
        return not any(w.split("=", 1)[0] in {"-w", "--web"} for w in words[3:])
    if program == "curl":
        head = False
        for word in words[1:]:
            if word == "--head":
                head = True
            elif re.fullmatch(r"-[sSIL]+", word):
                head |= "I" in word
            elif word in {"--silent", "--show-error", "--location"}:
                continue
            elif not re.fullmatch(r"https?://[^\s@]+", word):
                return False
        return head
    return False


ORCH_CURL_FLAGS = frozenset({
    "--silent", "--show-error", "--fail", "--location", "--include", "--head",
})
_ORCH_CURL_SHORT_FLAG_RE = re.compile(r"-[sSiILf]+")
ORCH_CURL_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
ORCH_CURL_DATA_OPTS = ("-d", "--data", "--data-raw", "--data-binary", "--json")
ORCH_CURL_TIME_OPTS = ("-m", "--max-time", "--connect-timeout")
_AGY_SCRATCH_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _strip_matching_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _orch_data_file_ok(raw_path: str, cwd: str) -> bool:
    if raw_path == "-":
        return True
    p = pathlib.Path(raw_path)
    if ".." in p.parts:
        return False
    try:
        resolved = (p if p.is_absolute() else pathlib.Path(cwd or ".") / p).resolve()
    except OSError:
        return False
    if cwd:
        try:
            cwd_res = pathlib.Path(cwd).resolve()
            if resolved == cwd_res or cwd_res in resolved.parents:
                return True
        except OSError:
            pass
    if resolved.suffix.lower() != ".json":
        return False
    brain_dir = (pathlib.Path.home() / ".gemini" / "antigravity-cli" / "brain").resolve()
    try:
        rel = resolved.relative_to(brain_dir)
    except ValueError:
        return False
    return len(rel.parts) >= 3 and bool(_AGY_SCRATCH_RE.fullmatch(rel.parts[0])) and rel.parts[1] == "scratch"


def orch_board_api_curl(policy: ModuleType, command: str, cwd: str) -> bool:
    """Allow ORCH's single-command curl/curl.exe calls strictly targeting this Board's localhost API endpoints."""
    port = os.environ.get("BOARD_PORT", "")
    if os.environ.get("BOARD_THREAD") != "ORCH" or not port.isdigit():
        return False
    if re.search(r"[\n\r`|;]|&&|\|\||[<>]\(|\$\(", command) or policy.names_keys(command):
        return False
    if len(policy.segments(command)) != 1:
        return False
    try:
        words = shlex.split(command)
        raw_words = shlex.split(command, posix=False)
    except ValueError:
        return False
    if not words or policy._prog(words) != "curl":
        return False
    for rw in raw_words:
        if not (len(rw) >= 2 and rw[0] == rw[-1] and rw[0] in ("'", '"')) and any(ch in rw for ch in "<>&"):
            return False
    prefix = f"http://127.0.0.1:{port}/api/"
    url_re = re.compile(re.escape(prefix) + r"[A-Za-z0-9_./?=%+-]+")
    urls, i = 0, 1
    while i < len(words):
        w = words[i]
        if w in ORCH_CURL_FLAGS or _ORCH_CURL_SHORT_FLAG_RE.fullmatch(w):
            i += 1
            continue
        opt, has_eq, eq_val = w.partition("=")
        if opt in ("-X", "--request") or opt in ("-H", "--header") or opt in ORCH_CURL_DATA_OPTS or opt in ORCH_CURL_TIME_OPTS:
            if has_eq:
                val = eq_val
                raw_val = raw_words[i].partition("=")[2] if len(raw_words) == len(words) else ""
                i += 1
            else:
                if i + 1 >= len(words):
                    return False
                val = words[i + 1]
                raw_val = raw_words[i + 1] if len(raw_words) == len(words) else ""
                i += 2
            if opt in ("-X", "--request"):
                if val.upper() not in ORCH_CURL_METHODS:
                    return False
            elif opt in ("-H", "--header"):
                if policy.names_keys(val):
                    return False
            elif opt in ORCH_CURL_DATA_OPTS:
                if policy.names_keys(val):
                    return False
                if val.startswith("@") and not _orch_data_file_ok(val[1:], cwd):
                    raw_unquoted = _strip_matching_quotes(raw_val)
                    if not (os.name == "nt" and raw_unquoted.startswith("@") and _orch_data_file_ok(raw_unquoted[1:], cwd)):
                        return False
            elif not re.fullmatch(r"\d+(?:\.\d+)?", val):
                return False
            continue
        if w.startswith("-"):
            return False
        if not url_re.fullmatch(w):
            return False
        urls += 1
        i += 1
    return urls >= 1


def policy_broken(policy: ModuleType) -> bool:
    """policy.json does not hold as written (cut off, malformed, an unknown field): the policy reports problems,
    whether it fell back to the closed policy (a cold cache) or kept the last valid one (a warm cache)."""
    load = getattr(policy, "load", None)
    if not callable(load):
        return False                    # policy code without a file of its own (a stand-in): its verdict is all it says
    pol = load()
    return bool(pol.get("problems") or pol.get("suspended")) if isinstance(pol, dict) else True


def outbound(policy: ModuleType, command: str) -> bool:
    """The command opens a connection out of this PC that the policy's own classes did not catch: a netcat-like call
    or Python code (python -c, a here-document) whose network use the policy reads as a send. A second reading of the
    same rules, so a gap in the class table can't make an upload silent."""
    if not all(hasattr(policy, name) for name in ("NETCAT", "_netcat", "_py_net", "_python_code", "load")):
        return False                    # a stand-in without these readings: its verdict is all it says
    pol = policy.load()
    for piece in policy.pieces(command, "sh"):
        words = policy._words(policy._bare(piece, wide=True))
        if not words:
            continue
        if policy._prog(words) in policy.NETCAT:
            if policy._netcat(words, pol):
                return True
        elif policy._py_net(policy._python_code(piece), pol):
            return True
    return any(policy.PY_PROG.match(policy._prog(policy._words(policy._bare(line, wide=True))) or "-")
               and policy._py_net(body, pol) for line, body in policy._heredocs(command))


def cli_understood(policy: ModuleType, command: str, cwd: str) -> bool:
    """Existing clean local work and plain Docker reads need no fallback question."""
    try:
        shlex.split(command)
        shlex.split(command, posix=False)
    except ValueError:
        return False
    if orch_board_api_curl(policy, command, cwd):
        return True
    words = policy._words(command)
    program = policy._prog(words)
    if program in CLI_PROGRAMS and (words[1:] == ["--version"] or (program, tuple(words[1:])) in {
            ("ssh", ("-V",)), ("terraform", ("version",)), ("pulumi", ("version",)),
            ("helm", ("version",)), ("gcloud", ("version",)), ("az", ("version",)),
            ("kubectl", ("version", "--client")), ("kubectl", ("version", "--client=true"))}):
        return True
    if additional_read(policy, command):
        return True
    if cli_programs(policy, command) & (CLI_PROGRAMS - {"git", "gh", "docker"}):
        return False
    if policy.clean(command, [], cwd=cwd) and all(policy._glue(policy._bare(part)) for part in policy.segments(command)):
        return True
    if re.search(r"[;$`%|&<>(){}\n\r]", command):
        return False
    words = policy._words(command)
    return bool(words and policy._prog(words) == "docker" and policy._docker_read(words))


def decide(event: dict, expect: str = "") -> dict | None:
    """The hook's answer for one event, or None for 'nothing to say'."""
    if event.get("hook_event_name") not in (None, "PreToolUse") or event.get("tool_name") not in ("Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        return None
    file_tool = event.get("tool_name") in ("Write", "Edit", "MultiEdit", "NotebookEdit")
    command = (event.get("tool_input") or {}).get("command")
    if not file_tool and (not isinstance(command, str) or not command.strip()):
        return None
    source = POLICY_PY.read_bytes()
    if expect and hashlib.sha256(source).hexdigest() != expect:
        # the copy the board made at its start was changed: this hook can't read for the board any more, the board does
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                       "permissionDecisionReason": "the board's policy code changed since it started: "
                                                                   "the board decides this command"}}
    policy = load_policy(source if expect else None)
    cwd = str(event.get("cwd") or "")
    if file_tool:
        verdict = policy.file_verdict(event["tool_name"], event.get("tool_input"), cwd)
    else:
        cmd = str(command or "")
        verdict = policy.command_verdict(cmd, cwd)
        if verdict.action in SILENT and policy_broken(policy):
            # policy.json is broken (cut off, malformed): never silent, on a cold cache or a warm one
            return failed("policy.json is not valid")
        if verdict.action in SILENT and outbound(policy, cmd):
            return failed("this command opens a connection out of this PC")
        if verdict.action in SILENT and sensitive_cli(policy, cmd) and not cli_understood(policy, cmd, cwd):
            return failed("the rule parser cannot fully classify this network or CLI command")
    if verdict.action == "allow":
        answer, why = "allow", verdict.why
    elif verdict.action in ("orchestrator", "user", "pass") and (approved := board_approves(event, command or "")):
        answer, why = "allow", approved
    elif verdict.action in ("orchestrator", "user", "refuse"):     # the board says no to a refused merge itself
        answer, why = "ask", verdict.why
    elif verdict.action in SILENT:
        return None
    else:                               # a verdict this hook can't read is a check that failed, not a silent one
        raise ValueError("a verdict this hook does not know")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": answer,
                                   "permissionDecisionReason": "the board's policy: " + why}}


def well_formed(out: dict | None) -> bool:
    """The answer is one Claude Code reads as meant: nothing, or one allow / ask with a reason in words."""
    if out is None:
        return True
    inner = out.get("hookSpecificOutput") if isinstance(out, dict) and list(out) == ["hookSpecificOutput"] else None
    return (isinstance(inner, dict) and set(inner) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
            and inner["hookEventName"] == "PreToolUse" and inner["permissionDecision"] in ("allow", "ask")
            and isinstance(inner["permissionDecisionReason"], str) and bool(inner["permissionDecisionReason"].strip()))


FAILED = ("the board's check of this command failed ({error}): the board decides it, not the agent's own permission "
          "mode")
ERROR_LOG = "policy-hook-errors.log"
ERROR_LOG_BYTES = 1_000_000


def describe(error: BaseException) -> str:
    """The error as one short phrase for the question: its type, and for a missing module or file its message (which
    names it), so the user sees what to repair. Never the command."""
    if isinstance(error, ImportError) and str(error).startswith("board/ghcalls.py is missing"):
        return "ImportError: board/ghcalls.py is missing"
    return type(error).__name__


def log_error(error: BaseException) -> None:
    """One line for one error: when, which error, where in the code. Only into the board's own logs folder (env
    BOARD_DATA, or data/ in the board's folder) and only when it is there. The command itself is never written: it may
    hold a secret. Never raises."""
    try:
        logs = pathlib.Path(os.environ.get("BOARD_DATA") or pathlib.Path(__file__).resolve().parents[2] / "data") / "logs"
        if not logs.is_dir():
            return
        log = logs / ERROR_LOG
        if log.exists() and log.stat().st_size > ERROR_LOG_BYTES:
            return
        last = traceback.extract_tb(error.__traceback__)[-1:]
        where = f" at {pathlib.Path(last[0].filename).name}:{last[0].lineno}" if last else ""
        # Exception messages can include the entire command. Keep only the type and location.
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{stamp} {type(error).__name__}{where}\n")
    except Exception as error:
        logging.getLogger(__name__).warning("log_error failed (%s)", type(error).__name__)
        # a log that can't be written is no reason to be in the way either


def failed(error: str) -> dict:
    """The question for a check that did not give an answer."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                   "permissionDecisionReason": FAILED.format(error=error)}}


def deadline() -> float:
    """DEADLINE, or the shorter one env BOARD_HOOK_DEADLINE names."""
    try:
        wish = float(os.environ.get("BOARD_HOOK_DEADLINE", ""))
    except ValueError:
        return DEADLINE
    return wish if 0 < wish < DEADLINE else DEADLINE


class Answer:
    """The one answer this run of the hook gives, on the stdout it had at its start: the first one said wins (the
    check's own, or the watchdog's ask). When it can't be written, the hook exits 2 with one line on stderr, and
    Claude Code blocks the command."""
    def __init__(self) -> None:
        self.out = sys.stdout
        self.lock = threading.Lock()
        self.said = False

    def say(self, out: dict | None) -> bool:
        with self.lock:
            if self.said:
                return False
            self.said = True
            try:
                if out:
                    self.out.write(json.dumps(out))
                self.out.flush()
            except BaseException as e:                     # no answer at all must still block
                log_error(e)
                try:
                    if sys.__stderr__ is None:
                        raise OSError("stderr unavailable")
                    sys.__stderr__.write(f"the board's command check could not answer ({type(e).__name__}): blocked\n")
                    sys.__stderr__.flush()
                finally:
                    os._exit(2)
            return True


def main() -> None:
    answer = Answer()
    sys.stdout = sys.stderr                     # whatever the policy code prints never mixes into the answer

    def too_slow() -> None:
        if answer.say(failed("no answer within the time it has")):
            os._exit(0)                         # the check still going is left behind: its answer would come too late
    watchdog = threading.Timer(deadline(), too_slow)
    watchdog.daemon = True
    watchdog.start()
    try:
        expect = read_args(sys.argv[1:])
        out = decide(json.loads(sys.stdin.read() or "{}"), expect)
        if not well_formed(out):
            raise ValueError("an answer Claude Code can't read")
        json.dumps(out)
    except BaseException as e:                  # an exit inside the policy code is a failed check too
        log_error(e)                            # a check that failed is no "nothing to say": the board decides
        out = failed(describe(e))
    watchdog.cancel()
    answer.say(out)


if __name__ == "__main__":
    main()

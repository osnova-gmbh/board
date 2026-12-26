"""The board's check on one tool call of a Pi, Antigravity or Codex agent (pi_gate.ts starts it once per call, as Pi has
no permission system; agy starts it as its PreToolUse hook, with --agy; Codex does the same with --codex).

stdin: {"tool": "bash" | "read" | "write" | "edit" | ..., "input": {...}, "cwd": "..."}
stdout: {"block": false} or {"block": true, "reason": "..."}
with --agy, agy's hook form: stdin {"toolCall": {"name": "run_command", "args": {"CommandLine": ...}}, "cwd": ...};
stdout {"decision": "auto_approve"} or {"decision": "deny", "reason": "..."}. agy lets a call through when its hook
fails or says nothing, so this gate always answers: every failure is a deny.

with --codex, Codex's hook form: stdin {"tool_name": "Bash", "tool_input": {"command": ...}, "cwd": ...}; stdout nothing
(the call goes on) or {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", ...}}. A
failure of the check is a deny here too.

What a Claude run gets from Claude Code's own permissions and the board's hook, a Pi run gets here, from the same code:
  bash                 the board's command check (policy_hook.decide); a step someone else decides goes to the board
                       through the permission bridge (perm_mcp.ask), which answers at once or shows the user a card
  read, grep, find, ls a file or folder that holds secrets (.env, keys, sign-ins): a question to the board first
  write, edit          the board's rights files (policy.json, authority.md, board-settings.json): a question first;
                       the board's live data (state.json, cards, the runtime copy, runs): never
Other tools (an extension's or an MCP server's) pass; they are named in the README's safety notes.
BOARD_PI_GATE (set by the board for the run) holds the rules: the board's folder, port and data folder, the files
above, and the sha256 of the code this gate runs, as the board read it at its start. Runs with `python -I -S`.
Any failure blocks the call: the agent is told to try once more."""
import logging
import fnmatch
import hashlib
import json
import math
import os
import pathlib
import re
import sqlite3
import sys
import time
import urllib.parse
from contextlib import closing

HERE = pathlib.Path(__file__).resolve().parents[2]   # the board's folder (or its runtime copy), above board/gates/
FAILED = ("The board's check of this step failed ({error}), so the step was not run. That is a fault of the board, not "
          "an answer: try the step once more, and if it fails again, go on without it and say so in your report.")
FAILED_ASK = "The board's own check of this command failed ({error}), so the board decides it, not the agent."
CHANGED = ("The board's check was changed on disk since this run started, so the step was not run. Name it under NEEDS "
           "YOU in your report: the user decides it.")
LIVE_DATA = ("This is the board's own live data: agents never change it. The step was not run; go on without it, and "
             "if your task needs it, name it under NEEDS YOU.")
# the parts of a git folder that make git run a program: its hooks, and its config (core.hooksPath, aliases,
# fsmonitor), also a worktree's own; the agent's own git use (commits, branches) never writes them by hand
GIT_PROGRAMS = re.compile(r"/\.git(?:/worktrees/[^/]+)?/(?:hooks(?:/|$)|config$|config\.worktree$)")
GIT_PROGRAM = ("This file makes git run a program (a git hook or git's config): agents never write it. The step was "
               "not run; if your task needs it, name it under NEEDS YOU.")
NEVER = ("This path is on the user's never-touch list: agents never {what} it. The step was not run; go on "
         "without it, and if your task needs it, name it under NEEDS YOU.")
READS = ("read", "grep", "find", "ls")
WRITES = ("write", "edit")
# agy's tools (1.5.27 lists them in its init event; the hook may see the newer names too). Every tool has its rule,
# and a tool in none of these lists is denied: a new agy tool is never let through unchecked.
AGY_SHELL = ("run_command",)
AGY_SHELL_INPUT = ("send_command_input",)          # text typed into a running command: checked like a command
AGY_READ = ("view_file", "read_file", "list_dir", "find_by_name", "grep_search", "view_file_outline", "view_code_item")
AGY_WRITE = ("write_to_file", "write_file", "edit_file", "replace_file_content", "multi_replace_file_content",
             "sed_file", "notebook_edit", "delete_file", "create_file", "move_file", "rename_file")
# no file and no program of the user's: questions to the user, waiting, its own task list, web search and pages (as
# Claude's WebSearch and WebFetch), images, the output of its own commands (as Claude's BashOutput)
AGY_PASS = ("ask_question", "ask_permission", "ask_custom_permission", "list_permissions", "command_status", "wait",
            "wait_5_seconds", "finish", "manage_task", "search_web", "read_url_content", "generate_image")
# they run code, drive a browser with the user's sign-ins, reach other services or outlast the run: a card each time
AGY_ASK = ("notebook_execution", "execute_browser_javascript", "call_mcp_tool", "list_resources", "read_resource",
           "run_workflow", "schedule", "send_message", "manage_inbox", "delete_knowledge", "define_subagent",
           "invoke_subagent", "manage_subagents", "browser_subagent", "open_browser_url", "click_browser_pixel",
           "capture_browser_console_logs", "capture_browser_screenshot", "list_browser_pages", "read_browser_page",
           "search_marketplace", "list_plugin_accounts")
AGY_INPUT_ARGS = ("Input", "Text", "Content", "Command", "CommandLine", "Keys")
UNKNOWN_TOOL = ("The board's check doesn't know the tool {name}, so the step was not run. Do it with another tool, or "
                "name it under NEEDS YOU.")
NO_PATH = ("The board's check can't see which file {name} changes, so the step was not run. Use write_to_file or "
           "replace_file_content with the file's path.")
NETWORK_PATH = "A network path is never opened (it would sign in to that server with the user's account). The step was not run."


NAMED = (ImportError, FileNotFoundError, AttributeError)     # the message of these says which module or file is missing


def describe(error: BaseException) -> str:
    """The error as one short phrase: its type, and for a missing module or file its message (which names it), so the
    one who reads it sees what to repair. Never the command."""
    if isinstance(error, ImportError) and str(error).startswith("board/ghcalls.py is missing"):
        return "ImportError: board/ghcalls.py is missing"
    return type(error).__name__


def load(name: str, sha: str):
    """One of the board's runtime files as a module, run only when its bytes are the ones the board started with."""
    path = HERE / name
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        raise PermissionError(name)
    mod = type(sys)(path.stem)
    mod.__file__ = str(path)
    sys.modules[path.stem] = mod
    exec(compile(data, str(path), "exec"), mod.__dict__)  # noqa: S102 -- the bytes just checked
    return mod


def norm(raw: object, cwd: str) -> str:
    """An absolute path in one spelling (forward slashes, lowercase on Windows), '' when there is none. Resolved as far
    as it exists: a short (8.3) folder name (such as RUNNER~1), a link or a junction names the same file as its long path."""
    s = str(raw or "").strip().strip("\"'")
    if not s:
        return ""
    p = pathlib.Path(os.path.expanduser(s))
    if not p.is_absolute():
        p = pathlib.Path(cwd or ".") / p
    try:
        p = p.resolve()
    except (OSError, RuntimeError):
        pass
    out = os.path.normpath(str(p)).replace("\\", "/")
    return out.lower() if os.name == "nt" else out


def secret(path: str, globs: list[str]) -> bool:
    """path matches one of the board's secret-file patterns (permissions.ASK_RULES): **/name, **/dir/**, ~/x/**."""
    parts = [x for x in path.split("/") if x]
    for g in globs:
        g = g.lower() if os.name == "nt" else g
        if g.startswith("~/"):
            home = norm(g[:2], "")
            rest = g[2:]
            if rest.endswith("/**"):
                if path.startswith(home + "/" + rest[:-3] + "/"):
                    return True
            elif path == home + "/" + rest:
                return True
        elif g.startswith("**/"):
            rest = g[3:]
            if rest.endswith("/**"):
                if fnmatch.fnmatchcase("/" + path, "*/" + rest[:-3] + "/*"):
                    return True
            elif parts and fnmatch.fnmatchcase(parts[-1], rest):
                return True
    return False


def lexical(raw: object, cwd: str) -> str:
    """norm() without following links: where the path was named (a link under a listed folder to somewhere else is
    still that folder's)."""
    s = str(raw or "").strip().strip("\"'")
    if not s:
        return ""
    p = pathlib.Path(os.path.expanduser(s))
    if not p.is_absolute():
        p = pathlib.Path(cwd or ".") / p
    out = os.path.normpath(str(p)).replace("\\", "/")
    return out.lower() if os.name == "nt" else out


def never(path: str, rules: list, reading: bool) -> bool:
    """path is on the user's never-touch list (policy.json): a write always, a read where the rule says so. The same
    glob as board/policy.py never_parse(): ** crosses folders, * stays in one, dir/** is what lies inside dir."""
    for r in rules:
        if reading and not r.get("read"):
            continue
        g, out, i = str(r.get("glob") or ""), "", 0
        while g and i < len(g):
            if g.startswith("**/", i):
                out, i = out + "(?:.*/)?", i + 3
            elif g.startswith("/**", i) and i + 3 == len(g):
                out, i = out + "/.*", i + 3
            elif g.startswith("**", i):
                out, i = out + ".*", i + 2
            elif g[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif g[i] == "?":
                out, i = out + "[^/]", i + 1
            else:
                out, i = out + re.escape(g[i]), i + 1
        if g and re.match("^" + out + "$", path, re.I if os.name == "nt" else 0):
            return True
    return False


def pattern(p: str) -> str:
    """One of the board's never-edit patterns (a file, folder/**, folder/mcp-*.json) in norm()'s spelling."""
    head, star, tail = p.partition("*")
    return norm(head, "") + ("/" if head.endswith("/") else "") + star + tail if star else norm(p, "")


def owned_workspace(data: pathlib.Path, root: pathlib.Path, tid: str) -> pathlib.Path | None:
    """Use Board's thread record for ownership. The hook's cwd only locates relative tool paths."""
    try:
        uri = (root / "board.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            row = db.execute("SELECT body_json FROM threads WHERE display_id=?", (tid,)).fetchone()
        thread = json.loads(row[0]) if row else {}
        record = thread.get("scratch") or {}
        if record.get("removed"):
            return None
        cwd = pathlib.Path(thread["cwd"])
        made = pathlib.Path(record["path"])
        if record.get("kind") == "scratch" and cwd == made == data / "scratch" / tid:
            expected = root / "scratch" / tid
        elif record.get("kind") == "clone" and cwd.parent == made and made.parent == data / "clones":
            if not re.fullmatch(r"[0-9a-f]{12}", made.name):
                return None
            expected = root / "clones" / made.name / cwd.name
        else:
            return None
        if cwd.resolve(strict=True) == expected and expected.is_dir():
            return expected
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        pass                                      # missing ownership or a failed lookup never opens the data folder
    return None


def live_data_write(given: object, cwd: str, path: str, named: str, rules: dict) -> bool:
    """Protect Board data, except writes entirely inside the thread's own managed workspace."""
    data = pathlib.Path(rules["data"])
    root = data.resolve()
    blanket = norm(root, "") + "/**"
    for spec in map(pattern, rules["deny_edit"]):
        if spec != blanket and any(fnmatch.fnmatchcase(form, spec) for form in (path, named)):
            return True

    working = pathlib.Path(cwd)
    target = working / pathlib.Path(str(given)).expanduser()
    bases = (data, root)
    workdirs = (working, pathlib.Path(norm(cwd, "")))
    in_data = any(form.is_relative_to(base) for base in bases for form in (target, pathlib.Path(path), pathlib.Path(named)))
    in_workspace = any(form.is_relative_to(base / folder) for base in bases for folder in ("clones", "scratch")
                       for form in workdirs)
    if not (in_data or in_workspace):
        return False
    if not data.is_absolute() or ".." in target.parts or ".." in working.parts:
        return True
    for base in bases:
        if target.is_relative_to(base):
            target = root / target.relative_to(base)
            break
    owned = owned_workspace(data, root, rules["thread"])
    if owned is None or target == owned or not target.is_relative_to(owned):
        return True
    if not pathlib.Path(path).is_relative_to(owned) or pathlib.Path(path) == owned:
        return True

    # Check every component so a path cannot leave the workspace and enter it again through another link.
    prefix = owned
    for part in target.relative_to(owned).parts:
        if os.name == "nt" and (part.endswith((" ", ".")) or ":" in part or pathlib.PureWindowsPath(part).is_reserved()):
            return True
        prefix /= part
        if not prefix.resolve().is_relative_to(owned):
            return True
    # A mutation of the Git directory itself could affect both protected Git paths.
    if ".git" in (target.name.lower(), pathlib.Path(path).name.lower()):
        return True
    return False


def gate(call: dict, rules: dict) -> dict:
    tool = str(call.get("tool") or "")
    data = value if isinstance(value := call.get("input"), dict) else {}
    cwd = str(call.get("cwd") or "")
    question = None
    if tool == "pass":                                 # agy's harmless tools (agy_call)
        return {"block": False}
    if tool == "deny":
        return {"block": True, "reason": str(call.get("reason") or UNKNOWN_TOOL.format(name="(unknown)"))}
    if tool == "ask":
        question = {"tool_name": str(call.get("ask_as") or "Antigravity tool"), "input": data}
    elif tool == "bash":
        command = data.get("command")
        if not isinstance(command, str) or not command.strip():
            return {"block": False}
        shell = "PowerShell" if call.get("shell") == "PowerShell" else "Bash"     # agy's shell on Windows is PowerShell
        hook = load("board/gates/policy_hook.py", rules["sha"]["board/gates/policy_hook.py"])
        try:
            hook.read_args(["--board-home", rules["home"], "--board-port", str(rules["port"]),
                            "--board-data", rules["data"], "--board-thread", rules["thread"], "--board-run", rules["run"],
                            "--expect-ghcalls", rules["sha"].get("board/ghcalls.py", "")])
            out = hook.decide({"hook_event_name": "PreToolUse", "tool_name": shell, "tool_input": {"command": command},
                               "cwd": cwd}, rules["expect"])
        except Exception as e:           # the command check itself failed (a module of it is missing): ask, as Claude's hook does
            hook.log_error(e)
            out = None
            question = {"tool_name": shell, "input": {"command": command, "description": FAILED_ASK.format(error=describe(e))}}
        if ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision") == "ask":
            question = {"tool_name": shell, "input": {"command": command, "description": data.get("description", "")}}
    elif tool in READS or tool in WRITES:
        raw = paths if isinstance(paths := data.get("paths"), list) else [data.get("path") or data.get("file_path")]
        for given in raw:                              # every path the call names (agy's tools may name several)
            path = norm(given, cwd)
            if not path:
                continue
            named = lexical(given, cwd)
            if any(never(f, rules.get("never_touch") or [], tool not in WRITES) for f in (path, named)):
                return {"block": True, "terminate": True, "reason": NEVER.format(what="read" if tool not in WRITES else "change")}
            if tool in WRITES:
                if live_data_write(given, cwd, path, named, rules):
                    return {"block": True, "reason": LIVE_DATA}
                if GIT_PROGRAMS.search(path) or GIT_PROGRAMS.search(named):
                    return {"block": True, "reason": GIT_PROGRAM}
                if question is None and any(path == norm(p, "") for p in rules["ask_edit"]):
                    question = {"tool_name": "Edit", "input": {"file_path": path}}
            if question is None and secret(path, rules["ask_read"]):
                question = {"tool_name": "Write" if tool in WRITES else "Read", "input": {"file_path": path}}
    else:
        return {"block": True, "reason": UNKNOWN_TOOL.format(name=tool)}
    if tool in WRITES and call.get("requestApproval") is True:
        # App-server sandbox escalation. Always submit the original spelling so
        # Board checks both lexical and resolved targets, even for ordinary files.
        question = {"tool_name": "Edit", "input": {"file_path": data["path"]}}
    if question is None:
        return {"block": False}
    os.environ.update(BOARD_DIR=rules["data"], BOARD_THREAD=rules["thread"], BOARD_RUN=rules["run"],
                      BOARD_PORT=str(rules["port"]))
    if rules.get("card_wait"):
        os.environ["BOARD_CARD_WAIT"] = str(rules["card_wait"])
    bridge = load("board/gates/perm_mcp.py", rules["sha"]["board/gates/perm_mcp.py"])
    question["cwd"] = cwd  # execution context, not a new go-ahead or an expanded file boundary
    answer = bridge.ask(question)
    if answer.get("behavior") == "allow":
        return {"block": False}
    return {"block": True, "reason": str(answer.get("message") or "Denied by the person on the board.")}


def file_path(raw: str) -> str:
    """A path as agy may give it: a plain path, or a file:// URI (file:///C:/x%20y -> C:/x y). '' for a network path
    (file://server/share, \\\\server\\share), which the gate refuses."""
    s = raw.strip()
    if s.lower().startswith("file:"):
        u = urllib.parse.urlparse(s)
        if u.netloc and u.netloc.lower() != "localhost":
            return ""
        s = urllib.parse.unquote(u.path)
        if re.match(r"^/[A-Za-z]:", s):
            s = s[1:]                                  # /C:/x -> C:/x
    if s.startswith(("\\\\", "//")):
        return ""
    return s


def agy_paths(args: dict) -> list[str] | None:
    """Every path a tool's arguments name (Path, AbsolutePath, TargetFile, NotebookPath, SearchDirectory, Uri, ...,
    also lists of them); None when one of them is a network path."""
    out = []
    for key, value in args.items():
        k = str(key).lower()
        if not k.endswith(("path", "paths", "file", "files", "uri", "uris", "directory", "dir")):
            continue
        for v in value if isinstance(value, list) else [value]:
            if isinstance(v, str) and v.strip():
                p = file_path(v)
                if not p:
                    return None
                out.append(p)
    return out


def agy_call(hook: object) -> dict:
    """agy's PreToolUse input as the gate's call. Each tool by its list: the shell and text typed into a running
    command get the command check; reads and writes the file checks of every path they name; a few harmless tools
    pass; tools that run code, drive the browser or reach other services are a card; any other tool is denied.
    The native envelope is an object with toolCall{name: nonempty string, args: object}, and optional string cwd.
    Validate before even harmless-tool classification; missing or malformed arguments never become an empty object.
    Generic approvals keep every native JSON value for the shared lossless renderer and its encoded 16000 limit."""
    invalid = {"tool": "deny", "reason": "Antigravity requires an object envelope, a nonempty string tool name, "
               "JSON object arguments and an optional string cwd. This step was not run."}
    if not isinstance(hook, dict) or not isinstance(tc := hook.get("toolCall"), dict):
        return invalid
    name, args, cwd = tc.get("name"), tc.get("args"), hook.get("cwd", "")
    if not isinstance(name, str) or not name.strip() or not isinstance(args, dict) or not isinstance(cwd, str):
        return invalid
    # json.loads accepts NaN/Infinity as an extension; those are not native JSON numbers.
    # Walk without coercion so null, booleans, arrays and nested objects retain their types.
    pending = [args]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if not all(isinstance(k, str) for k in value):
                return invalid
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                return invalid
        elif value is not None and not isinstance(value, (str, int, bool)):
            return invalid
    shell = "PowerShell" if os.name == "nt" else "Bash"
    if name in AGY_SHELL or name in AGY_SHELL_INPUT:
        key = "CommandLine" if name in AGY_SHELL else next((k for k in AGY_INPUT_ARGS if isinstance(args.get(k), str)), "")
        command = args.get(key) if key else None
        if not isinstance(command, str):
            return {"tool": "deny", "reason": UNKNOWN_TOOL.format(name=name), "cwd": cwd}
        if not command.strip():
            if name in AGY_SHELL:
                return {"tool": "pass", "cwd": cwd}            # nothing to run
            # a bare Enter into a running command can say yes to its prompt: a card
            return {"tool": "ask", "ask_as": f"Antigravity {name}", "input": args, "cwd": cwd}
        return {"tool": "bash", "input": {"command": command, "description": args.get("toolSummary", "")},
                "cwd": str(args.get("Cwd") or cwd), "shell": shell}
    if name in AGY_READ or name in AGY_WRITE:
        paths = agy_paths(args)
        if paths is None:
            return {"tool": "deny", "reason": NETWORK_PATH, "cwd": cwd}
        if name in AGY_WRITE and not paths:
            return {"tool": "deny", "reason": NO_PATH.format(name=name), "cwd": cwd}
        return {"tool": "write" if name in AGY_WRITE else "read", "input": {"paths": paths}, "cwd": cwd}
    if name in AGY_PASS:
        return {"tool": "pass", "cwd": cwd}
    if name in AGY_ASK or name.startswith("browser_"):
        return {"tool": "ask", "ask_as": f"Antigravity {name}", "input": args, "cwd": cwd}
    return {"tool": "deny", "reason": UNKNOWN_TOOL.format(name=name), "cwd": cwd}


# Codex's tools (hooks.PreToolUse of `codex exec` and `codex app-server`, set by the board for the run, see
# agents.codex_gate). Codex's hook can only say no, so a step someone else decides is asked here, through the bridge,
# and the hook answers yes (nothing) or no (deny). The shell and apply_patch have their rules; known harmless tools
# pass; any other tool, including MCP tools, is a question to the board.
CODEX_SHELL = ("bash", "shell", "local_shell", "shell_command", "exec_command", "unified_exec", "powershell")
CODEX_PATCH = ("apply_patch", "edit", "write", "multiedit")
CODEX_PASS = (
    "update_plan", "view_image", "request_user_input", "websearch", "web_search",
    "wait_agent", "close_agent", "collaboration.wait_agent", "collaboration.close_agent",
    "collaborationwait_agent", "collaborationclose_agent",
    # Codex workers inherit the sandbox and PreToolUse hook. Check each worker's actions at its own tool calls.
    # Codex can send a namespaced tool name to the hook with or without the separator.
    "spawn_agent", "send_input", "collaboration.spawn_agent", "collaboration.send_input",
    "collaborationspawn_agent", "collaborationsend_input",
)
PATCH_FILE = re.compile(r"(?m)^\*\*\* (?:Add File|Update File|Delete File|Move to):[ \t]*(.+?)[ \t]*$")
CODEX_ALIVE = "codex-gate-alive"          # touched by every call, so the run can tell that the check does run
CODEX_APPROVED = "codex-gate-approved.jsonl"   # one line per shell command the check let through (codex_runner.py reads it)


def codex_call(event: dict) -> dict:
    """Codex's PreToolUse input as the gate's call (see agy_call): the shell gets the command check, apply_patch the
    file checks of every file its patch names, harmless tools pass, any other tool is a card."""
    name = str(event.get("tool_name") or "")
    low = name.lower()
    data = event.get("tool_input")
    cwd = str(event.get("cwd") or "")
    if not isinstance(data, dict):
        return {"tool": "deny", "reason": "Codex tool arguments must be a JSON object; this call was not run.", "cwd": cwd}
    if low in CODEX_SHELL:
        command = data.get("command") if "command" in data else data.get("cmd")
        if isinstance(command, list):
            command = " ".join(str(x) for x in command)
        if not isinstance(command, str):
            return {"tool": "deny", "reason": UNKNOWN_TOOL.format(name=name), "cwd": cwd}
        where = data.get("workdir") or data.get("cwd")
        return {"tool": "bash", "input": {"command": command, "description": str(data.get("description") or "")},
                "cwd": str(where) if isinstance(where, str) and where.strip() else cwd,
                "shell": "PowerShell" if os.name == "nt" else "Bash"}
    if low in CODEX_PATCH:
        patch = data.get("command") if isinstance(data.get("command"), str) else data.get("input")
        paths = [m.group(1) for m in PATCH_FILE.finditer(patch)] if isinstance(patch, str) else []
        if not paths:
            raw = data.get("file_path") or data.get("path")
            paths = [raw] if isinstance(raw, str) and raw.strip() else []
        if not paths:
            return {"tool": "deny", "reason": NO_PATH.format(name=name), "cwd": cwd}
        paths = [file_path(p) for p in paths]
        if not all(paths):
            return {"tool": "deny", "reason": NETWORK_PATH, "cwd": cwd}
        return {"tool": "write", "input": {"paths": paths}, "cwd": cwd}
    if low in CODEX_PASS:
        return {"tool": "pass", "cwd": cwd}
    # Permission decisions need the whole task, including nested arguments and restrictions at its end.
    # The board bounds decision input and refuses oversize requests rather than approving a preview.
    return {"tool": "ask", "ask_as": f"Codex tool {name or '(no name)'}", "input": data, "cwd": cwd}


def codex_answer(out: dict) -> str:
    """The gate's answer as Codex's hook reads it: nothing for yes, one deny object for no."""
    if not out.get("block"):
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": out.get("reason") or FAILED.format(error="no reason")}})


def codex_alive(rules: dict) -> None:
    """Say that the check ran: the run's folder in the board's data folder. A run that sees a command start without
    this file stops (codex_runner.py). Never raises."""
    try:
        folder = pathlib.Path(rules["data"]) / "runs" / f"{rules['thread']}-{rules['run']}"
        if folder.is_dir():
            (folder / CODEX_ALIVE).write_text(str(os.getpid()), encoding="utf-8")
    except Exception as error:
        logging.getLogger(__name__).warning("codex_alive failed (%s)", type(error).__name__)


def pi_answer(out: dict) -> str:
    return json.dumps(out)


def agy_answer(out: dict) -> str:
    """The gate's answer as agy's hook reads it: auto_approve or deny (agy goes on when a hook says nothing)."""
    if not out.get("block"):
        return json.dumps({"decision": "auto_approve"})
    return json.dumps({"decision": "deny", "reason": out.get("reason") or FAILED.format(error="no reason")})


def pi_call(call: dict) -> dict:
    # Internal translator instructions such as "pass" are not Pi tool names.
    name = call.get("tool")
    if name not in (*READS, *WRITES, "bash"):
        return {"tool": "deny", "reason": UNKNOWN_TOOL.format(name=name)}
    return call


# One entry per engine whose hook starts this gate: how that engine's call becomes the gate's call, and how the gate's
# answer goes back to it (the launch flag is the key; Pi, whose extension already sends the gate's own form, has none).
# A new engine is one translator, one answer and one line here; gate() decides for all of them.
FORMATS = {"": (pi_call, pi_answer), "--agy": (agy_call, agy_answer), "--codex": (codex_call, codex_answer)}


def form(argv: list) -> tuple:
    return FORMATS[next((f for f in FORMATS if f and f in argv), "")]


def codex_approved(rules: dict, command: str, cwd: str = "") -> None:
    """Record a shell command the check let through. Codex's sandbox may ask its client for more than the command has
    (a write outside the folder, the network): the runner answers that request yes only for a command written here.
    Never raises."""
    try:
        folder = pathlib.Path(rules["data"]) / "runs" / f"{rules['thread']}-{rules['run']}"
        if folder.is_dir() and command.strip() and cwd and file_path(cwd) and not any(ord(c) < 32 for c in cwd):
            with open(folder / CODEX_APPROVED, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps({"at": time.time(), "command": command, "cwd": cwd}) + "\n")
    except Exception as error:
        logging.getLogger(__name__).warning("codex_approved failed (%s)", type(error).__name__)


def main() -> None:
    translate, answer = form(sys.argv[1:])
    try:
        rules = json.loads(os.environ.get("BOARD_PI_GATE") or "{}")["rules"]
        if translate is codex_call:
            codex_alive(rules)
        call = translate(json.loads(sys.stdin.read() or "{}"))
        out = gate(call, rules)
        if translate is codex_call and call.get("tool") == "bash" and not out.get("block"):
            codex_approved(rules, str((call.get("input") or {}).get("command") or ""), str(call.get("cwd") or ""))
    except PermissionError:
        out = {"block": True, "reason": CHANGED}
    except Exception as e:                       # never unchecked: a gate that fails blocks the call
        out = {"block": True, "reason": FAILED.format(error=describe(e))}
    sys.stdout.write(answer(out))


if __name__ == "__main__":
    main()

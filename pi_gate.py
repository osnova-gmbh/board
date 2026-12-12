"""The board's check on one tool call of a Pi or Antigravity agent (pi_gate.ts starts it once per call, as Pi has no
permission system; agy starts it as its PreToolUse hook, with --agy).

stdin: {"tool": "bash" | "read" | "write" | "edit" | ..., "input": {...}, "cwd": "..."}
stdout: {"block": false} or {"block": true, "reason": "..."}
with --agy, agy's hook form: stdin {"toolCall": {"name": "run_command", "args": {"CommandLine": ...}}, "cwd": ...};
stdout {"decision": "auto_approve"} or {"decision": "deny", "reason": "..."}. agy lets a call through when its hook
fails or says nothing, so this gate always answers: every failure is a deny.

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
import fnmatch
import hashlib
import json
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
FAILED = ("The board's check of this step failed ({error}), so the step was not run. That is a fault of the board, not "
          "an answer: try the step once more, and if it fails again, go on without it and say so in your report.")
CHANGED = ("The board's check was changed on disk since this run started, so the step was not run. Name it under NEEDS "
           "YOU in your report: the user decides it.")
LIVE_DATA = ("This is the board's own live data: agents never change it. The step was not run; go on without it, and "
             "if your task needs it, name it under NEEDS YOU.")
READS = ("read", "grep", "find", "ls")
WRITES = ("write", "edit")
# agy's tools in the gate's terms: its shell, the tools that change files, and the arguments that name a path
AGY_SHELL = ("run_command",)
AGY_WRITE_WORDS = ("write", "edit", "replace", "delete", "move", "rename", "create")
AGY_PATH_ARGS = ("Path", "AbsolutePath", "TargetFile", "File", "FilePath", "DirectoryPath", "SearchPath", "SearchDirectory", "Uri")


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
    as it exists: a short name (C:/Users/RUNNER~1), a link or a junction names the same file as its long path."""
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
                if any(fnmatch.fnmatchcase(x, rest[:-3]) for x in parts[:-1]):
                    return True
            elif parts and fnmatch.fnmatchcase(parts[-1], rest):
                return True
    return False


def pattern(p: str) -> str:
    """One of the board's never-edit patterns (a file, folder/**, folder/mcp-*.json) in norm()'s spelling."""
    head, star, tail = p.partition("*")
    return norm(head, "") + ("/" if head.endswith("/") else "") + star + tail if star else norm(p, "")


def gate(call: dict, rules: dict) -> dict:
    tool = str(call.get("tool") or "")
    data = call.get("input") if isinstance(call.get("input"), dict) else {}
    cwd = str(call.get("cwd") or "")
    question = None
    if tool == "bash":
        command = data.get("command")
        if not isinstance(command, str) or not command.strip():
            return {"block": False}
        hook = load("policy_hook.py", rules["sha"]["policy_hook.py"])
        hook.read_args(["--board-home", rules["home"], "--board-port", str(rules["port"]),
                        "--board-data", rules["data"]])
        shell = "PowerShell" if call.get("shell") == "PowerShell" else "Bash"     # agy's shell on Windows is PowerShell
        out = hook.decide({"hook_event_name": "PreToolUse", "tool_name": shell, "tool_input": {"command": command},
                           "cwd": cwd}, rules["expect"])
        if ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision") == "ask":
            question = {"tool_name": shell, "input": {"command": command, "description": data.get("description", "")}}
    elif tool in READS or tool in WRITES:
        path = norm(data.get("path") or data.get("file_path"), cwd)
        if not path:
            return {"block": False}
        if tool in WRITES:
            if any(fnmatch.fnmatchcase(path, pattern(p)) for p in rules["deny_edit"]):
                return {"block": True, "reason": LIVE_DATA}
            if any(path == norm(p, "") for p in rules["ask_edit"]):
                question = {"tool_name": "Edit", "input": {"file_path": path}}
        if question is None and secret(path, rules["ask_read"]):
            question = {"tool_name": "Write" if tool in WRITES else "Read", "input": {"file_path": path}}
    if question is None:
        return {"block": False}
    os.environ.update(BOARD_DIR=rules["data"], BOARD_THREAD=rules["thread"], BOARD_RUN=rules["run"],
                      BOARD_PORT=str(rules["port"]))
    if rules.get("card_wait"):
        os.environ["BOARD_CARD_WAIT"] = str(rules["card_wait"])
    bridge = load("perm_mcp.py", rules["sha"]["perm_mcp.py"])
    answer = bridge.ask(question)
    if answer.get("behavior") == "allow":
        return {"block": False}
    return {"block": True, "reason": str(answer.get("message") or "Denied by the person on the board.")}


def agy_call(hook: dict) -> dict:
    """agy's PreToolUse input as the gate's call: run_command is the shell; a tool that changes files is a write of the
    path it names; any other tool that names a path is a read of it; the rest (the browser, search, ...) passes."""
    tc = hook.get("toolCall") if isinstance(hook.get("toolCall"), dict) else {}
    name = str(tc.get("name") or "")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    cwd = str(hook.get("cwd") or "")
    if name in AGY_SHELL:
        return {"tool": "bash", "input": {"command": args.get("CommandLine"), "description": args.get("toolSummary", "")},
                "cwd": str(args.get("Cwd") or cwd), "shell": "PowerShell" if os.name == "nt" else "Bash"}
    path = next((args[k] for k in AGY_PATH_ARGS if isinstance(args.get(k), str) and args.get(k)), "")
    if not path:
        return {"tool": name, "input": {}, "cwd": cwd}
    write = any(w in name.lower() for w in AGY_WRITE_WORDS)
    return {"tool": "write" if write else "read", "input": {"path": path}, "cwd": cwd}


def main() -> None:
    agy = "--agy" in sys.argv[1:]
    try:
        rules = json.loads(os.environ.get("BOARD_PI_GATE") or "{}")["rules"]
        call = json.loads(sys.stdin.read() or "{}")
        out = gate(agy_call(call) if agy else call, rules)
    except PermissionError:
        out = {"block": True, "reason": CHANGED}
    except Exception as e:                       # never unchecked: a gate that fails blocks the call
        out = {"block": True, "reason": FAILED.format(error=type(e).__name__)}
    if agy:
        ok = not out.get("block")
        out = {"decision": "auto_approve"} if ok else {"decision": "deny", "reason": out.get("reason") or FAILED.format(error="no reason")}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()

"""The board's check on every shell command an agent wants to run (a Claude Code PreToolUse hook).

It reads the hook's JSON on stdin, sorts the command into the action classes of the user's policy (board/policy.py,
loaded by its path: this runs with `python -I`, once per command, so it stays small and needs nothing installed) and
answers one of:
  nothing   the command is nobody's business but the agent's: Claude's own permission mode decides, as before
  allow     the policy lets the agent do this by itself (for example: sending project files to an AI service)
  ask       someone else decides this kind of step: the request goes to the board (the permission bridge). The board
            knows which go-aheads are in force: it answers yes or no at once, or shows the user a card
Whatever goes wrong here, it prints nothing, and the command takes the normal permission path. It never says no.
An error leaves one line in the board's data/logs/policy-hook-errors.log (when that folder exists), so a hook
that has stopped checking does not go unnoticed."""
import importlib.util
import json
import os
import pathlib
import sys
import time
import traceback


def load_policy():
    spec = importlib.util.spec_from_file_location("board_policy", pathlib.Path(__file__).resolve().parent / "board" / "policy.py")
    if spec is None or spec.loader is None:
        raise ImportError("board/policy.py not found")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["board_policy"] = mod          # dataclass-like helpers look their module up by name
    spec.loader.exec_module(mod)
    return mod


def decide(event: dict) -> dict | None:
    """The hook's answer for one event, or None for 'nothing to say'."""
    if event.get("hook_event_name") not in (None, "PreToolUse") or event.get("tool_name") not in ("Bash", "PowerShell"):
        return None
    command = (event.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    policy = load_policy()
    verdict = policy.command_verdict(command, str(event.get("cwd") or ""))
    if verdict.action == "allow":
        answer, why = "allow", verdict.why
    elif verdict.action in ("orchestrator", "user"):
        answer, why = "ask", verdict.why
    else:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": answer,
                                   "permissionDecisionReason": "the board's policy: " + why}}


ERROR_LOG = "policy-hook-errors.log"
ERROR_LOG_BYTES = 1_000_000          # the log is not written past this size


def log_error(error: BaseException) -> None:
    """One line for one error: when, which error, where in the code. Only into the board's own logs folder (env
    BOARD_DATA, or data/ beside this file) and only when it is there. The command itself is never written: it may
    hold a secret. Never raises."""
    try:
        logs = pathlib.Path(os.environ.get("BOARD_DATA") or pathlib.Path(__file__).resolve().parent / "data") / "logs"
        if not logs.is_dir():
            return
        log = logs / ERROR_LOG
        if log.exists() and log.stat().st_size > ERROR_LOG_BYTES:
            return
        last = traceback.extract_tb(error.__traceback__)[-1:]
        where = f" at {pathlib.Path(last[0].filename).name}:{last[0].lineno}" if last else ""
        what = " ".join(str(error).split())[:300]
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{stamp} {type(error).__name__}: {what}{where}\n")
    except Exception:
        pass                                   # a log that can't be written is no reason to be in the way either


def main() -> None:
    try:
        out = decide(json.loads(sys.stdin.read() or "{}"))
    except Exception as e:
        out = None                              # never in the way: the normal permission path decides
        log_error(e)
    if out:
        sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()

"""The board's check on every shell command an agent wants to run (a Claude Code PreToolUse hook).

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
A board that restarts is waited for first (PEEK_RESTART_WAIT, 12 s, within DEADLINE; BOARD_PEEK_RESTART_WAIT): a restart takes seconds.
An error leaves one line in the board's data/logs/policy-hook-errors.log (when that folder exists), so a hook
that has stopped checking does not go unnoticed. Another line goes to data/logs/policy-hook-unread.log for each git, gh,
docker, ssh, curl, cloud CLI or infrastructure-tool step of a command the rules gave no class (the program and its
subcommand, never the arguments; " ask" ends the line of one the hook asked the board about: a step that reaches another
machine or an account. Plain local work, such as git status or a read of gh, stays silent). The file tools (Write, Edit,
MultiEdit, NotebookEdit) are checked here too: a never-touch path or a rights file is a question for the board."""
import hashlib
import http.client
import importlib.util
import json
import os
import pathlib
import sys
import threading
import time
import traceback
from types import ModuleType


_ROOT = pathlib.Path(__file__).resolve().parent
if _ROOT.name == "gates":
    _ROOT = _ROOT.parent
_POLICY_ROOT = _ROOT / "board"
POLICY_PY = _POLICY_ROOT / "authority" / "policy.py"
if not POLICY_PY.is_file():
    POLICY_PY = _POLICY_ROOT / "policy.py"
EXPECT_GHCALLS = ""             # the run supplies its captured helper hash
# what the board names when it starts this hook (agents.claude_settings): set for this process only, never the agent's
OPTIONS = {"--board-home": "BOARD_HOME", "--board-port": "BOARD_PORT", "--board-data": "BOARD_DATA",
           "--board-thread": "BOARD_THREAD", "--board-run": "BOARD_RUN"}
PEEK_WAIT = 5.0                      # seconds the board has to say what it approves; then the hook says nothing
PEEK_RESTART_WAIT = 12.0             # a board that restarts (can't be reached, or says 503) is asked again this long:
                                     # within DEADLINE, so a step past it is asked of the board (the bridge waits)
PEEK_REFUSE_WAIT = 5.0               # after a restart, a board that doesn't know the run yet is asked again this long
# seconds the whole check may take; then the hook answers ask. Below the timeout the board gives Claude Code for this
# hook (agents.HOOK_TIMEOUT), so the ask arrives before Claude Code gives up on the hook. Env BOARD_HOOK_DEADLINE can
# only make it shorter (a shorter wait only asks sooner).
DEADLINE = 20.0
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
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
    mod.GHCALLS_SHA = EXPECT_GHCALLS
    return mod


def board_approves(event: dict, command: str) -> str:
    """Why the board approves this step right now ('' when it does not, or can't be asked): a go-ahead of the user's or
    the orchestrator's for this thread's run, or the policy itself. Needs the thread and run the board named. The
    board books the step as allowed; it never shows a card for this question. A board that restarts is waited for
    (PEEK_RESTART_WAIT); one that answers is not: no delay."""
    thread, run = os.environ.get("BOARD_THREAD", ""), os.environ.get("BOARD_RUN", "")
    port = os.environ.get("BOARD_PORT", "")
    if not (thread and run and port.isdigit()):
        return ""
    body = json.dumps({"thread": thread, "run": run, "tool": event.get("tool_name"), "input": {"command": command},
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}).encode("utf-8")
    try:
        patience = max(0.0, float(os.environ.get("BOARD_PEEK_RESTART_WAIT") or PEEK_RESTART_WAIT))
    except ValueError:
        patience = PEEK_RESTART_WAIT
    patience = min(patience, max(0.0, deadline() - PEEK_WAIT - 2))   # the hook's own deadline comes first
    start, restarting, refused = time.monotonic(), False, 0.0
    while True:
        status, ans = peek(port, body)
        if status == 200:
            return str(ans.get("why") or "it has a go-ahead") if isinstance(ans, dict) and ans.get("allow") is True else ""
        # a board that restarts is asked again; so is its refusal right after it was seen restarting (it may not know
        # the run yet), for a few seconds. Anything else: the step goes to the board as a question, at once
        now = time.monotonic()
        if status in (0, 503):
            restarting, refused = True, 0.0
        elif status == 403 and restarting:
            refused = refused or now
            if now - refused >= PEEK_REFUSE_WAIT:
                return ""
        else:
            return ""
        if now - start + 0.5 >= patience:
            return ""
        time.sleep(0.5)


def peek(port: str, body: bytes) -> tuple[int, object]:
    """One look at /api/perm/peek: the status and the answer (status 0 when the board can't be reached)."""
    c = None
    try:
        c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=PEEK_WAIT)
        c.request("POST", "/api/perm/peek", body=body, headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
                                                               "Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        c.close()
    except (OSError, http.client.HTTPException):
        return 0, None
    finally:
        if c is not None:
            c.close()
    try:
        return r.status, (json.loads(data) if r.status == 200 else None)
    except ValueError:
        return r.status, None


def asking(why: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                   "permissionDecisionReason": "the board's policy: " + why}}


def decide_file(event: dict, expect: str = "") -> dict | None:
    """A file-writing tool (Write, Edit, MultiEdit, NotebookEdit): a path on the never-touch list or one of the board's
    rights files is a question for the board; any other file is the agent's own business."""
    source = POLICY_PY.read_bytes()
    if expect and hashlib.sha256(source).hexdigest() != expect:
        return asking("the board's policy code changed since it started: the board decides this change")
    verdict = load_policy(source if expect else None).file_verdict(str(event.get("tool_name")), event.get("tool_input"),
                                                                  str(event.get("cwd") or ""))
    if verdict.action in ("refuse", "user"):
        return asking(verdict.why)
    if verdict.action == "none":
        return None
    raise ValueError("a verdict this hook does not know")


def decide(event: dict, expect: str = "") -> dict | None:
    """The hook's answer for one event, or None for 'nothing to say'."""
    if event.get("hook_event_name") not in (None, "PreToolUse"):
        return None
    if event.get("tool_name") in FILE_TOOLS:
        return decide_file(event, expect)
    if event.get("tool_name") not in ("Bash", "PowerShell"):
        return None
    command = (event.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    source = POLICY_PY.read_bytes()
    if expect and hashlib.sha256(source).hexdigest() != expect:
        # the copy the board made at its start was changed: this hook can't read for the board any more, the board does
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                       "permissionDecisionReason": "the board's policy code changed since it started: "
                                                                   "the board decides this command"}}
    policy = load_policy(source if expect else None)
    verdict = policy.command_verdict(command, str(event.get("cwd") or ""))
    if verdict.action == "allow":
        answer, why = "allow", verdict.why
    elif verdict.action in ("orchestrator", "user", "pass") and (approved := board_approves(event, command)):
        answer, why = "allow", approved
    elif verdict.action in ("orchestrator", "user", "refuse"):     # the board says no to a refused merge itself
        answer, why = "ask", verdict.why
    elif verdict.action in SILENT:
        if verdict.action == "none":
            reach = policy.reaching_out(command)
            log_unread(policy, command, reach)   # no class: what the board is not reading, for the board to see
            if reach:                            # a step that reaches another machine or an account is the board's to decide
                return asking("the rules give no class to this step, and it reaches outside this machine (" + ", ".join(reach)
                              + "): the board decides it")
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
NAMED = (ImportError, FileNotFoundError, AttributeError)     # the message of these says which module or file is missing


def describe(error: BaseException) -> str:
    """The error as one short phrase for the question: its type, and for a missing module or file its message (which
    names it), so the user sees what to repair. Never the command."""
    what = " ".join(str(error).split())[:160] if isinstance(error, NAMED) else ""
    return f"{type(error).__name__}: {what}" if what else type(error).__name__
ERROR_LOG = "policy-hook-errors.log"
UNREAD_LOG = "policy-hook-unread.log"
ERROR_LOG_BYTES = 1_000_000          # a log is not written past this size


def log_unread(policy, command: str, asked: list[str] | None = None) -> None:
    """One line for each git, gh, docker, ssh or curl step of a command the rules gave no class: when, and the program
    with its subcommand ("git push"), never the arguments. Only into the board's own logs folder, and only when it is
    there. Never raises."""
    try:
        names = policy.unclassified(command)
        logs = pathlib.Path(os.environ.get("BOARD_DATA") or _ROOT / "data") / "logs"
        if not names or not logs.is_dir():
            return
        log = logs / UNREAD_LOG
        if log.exists() and log.stat().st_size > ERROR_LOG_BYTES:
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "a", encoding="utf-8", newline="\n") as f:
            f.writelines(f"{stamp} {name}" + (" ask" if name in (asked or ()) else "") + "\n" for name in names)
    except Exception:
        pass                                   # a log is no reason to be in the way


def log_error(error: BaseException) -> None:
    """One line for one error: when, which error, where in the code. Only into the board's own logs folder (env
    BOARD_DATA, or data/ beside this file) and only when it is there. The command itself is never written: it may
    hold a secret. Never raises."""
    try:
        logs = pathlib.Path(os.environ.get("BOARD_DATA") or _ROOT / "data") / "logs"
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

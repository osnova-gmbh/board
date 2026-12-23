"""Permission bridge for headless Claude Code runs.

Claude Code (claude -p --permission-prompt-tool mcp__board__approve) calls the
`approve` tool whenever a tool use needs permission. This MCP server (stdio,
JSON-RPC, one JSON object per line) sends the request to the board (POST /api/perm/ask)
and asks for the answer at GET /api/perm/answer?id=<id>&proof=<secret>.

The secret is made per request and stays in this process's memory; the request holds
only its sha256, so nobody else can fetch or fake this request's answer. The board takes
the question only from the run it names: the asking process must descend from that run
(board/peers.py). A file in the data folder, which any program can write, is no question.

A question does not wait without end. After CARD_WAIT seconds (25 minutes; BOARD_CARD_WAIT
sets another time, 0 waits until the card is answered) the bridge tells the board that it
stops waiting, and gives the agent the board's answer to that: the step was not run and
still waits for its yes. The agent then goes on with the rest of its work instead of
standing still on a card nobody sees. Claude Code has a limit of its own for a call that
says nothing, 30 minutes: past it the agent only hears that the tool hung, and the card
stays on the board with nobody listening. The board sets that limit far out for this
server (agents.mcp_config), so the bridge's clock is the one that counts. Each question
waits in its own thread, so one open card never holds back the run's other requests, and
a question Claude Code withdraws is closed on the board.
"""
import hashlib
import http.client
import json
import os
import pathlib
import re
import secrets
import sys
import threading
import time
import uuid
from urllib.parse import urlencode

BOARD_DIR = pathlib.Path(os.environ.get("BOARD_DIR", pathlib.Path(__file__).parent.parent.parent / "data"))   # board/gates/ -> the board's folder
THREAD = os.environ.get("BOARD_THREAD", "?")
RUN = os.environ.get("BOARD_RUN", "?")
PORT = int(os.environ.get("BOARD_PORT") or "7820")
PENDING = BOARD_DIR / "pending"
PENDING.mkdir(parents=True, exist_ok=True)
try:
    CARD_WAIT = max(0.0, float(os.environ.get("BOARD_CARD_WAIT") or 1500))
except ValueError:
    CARD_WAIT = 1500.0
# what the agent is told when the board itself can't be reached to say it (the board's own words: permissions.NO_ANSWER)
NO_ANSWER = ("Nobody answered this step's card in time, so the step was not run. That is not a no and not a broken tool: "
             "the step still needs the yes of whoever decides it. Don't retry it in this run, and don't reach the same "
             "result another way. Finish everything that does not depend on it, then name the step under NEEDS YOU.")
FAILED = ("The board's permission bridge failed ({error}), so this step was not run. That is a fault of the board, not "
          "an answer: try the step once more, and if it fails again, go on without it and say so in your report.")

TOOL = {
    "name": "approve",
    "description": "Ask the person on the board to allow or deny a tool use.",
    "inputSchema": {
        "type": "object",
        "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
        "required": ["tool_name", "input"],
    },
}
_out = threading.Lock()


def send(msg):
    with _out:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


# The board looks a merge up on GitHub before it takes the question (about 20 seconds on a slow link): a reply is waited
# for that long. A question sent again anyway (a board that restarted meanwhile) is taken as the same one (permissions).
SEND_TIMEOUT = 10  # merge checks share an eight-second budget
REFUSED = ("The board did not take this permission question: it doesn't come from this thread's running agent. "
           "The step was not run. Name it under NEEDS YOU in your report.")


def send_request(req, error_messages=None, *, peek=False):
    """True for an accepted question or a booked guard, False for a refusal, None if unreachable."""
    c = None
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=SEND_TIMEOUT)
        c.request("POST", "/api/perm/peek" if peek else "/api/perm/ask", body=json.dumps(req).encode("utf-8"),
                  headers={"Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}",
                           "Content-Type": "application/json"})
        r = c.getresponse()
        body = r.read(4096) if r.status == 413 else r.read()
    except (OSError, http.client.HTTPException):
        return None
    finally:
        if c is not None:
            c.close()
    if r.status == 200:
        if peek:
            try:
                result = json.loads(body)
            except ValueError:
                return False
            return isinstance(result, dict) and result.get("allow") is True and result.get("guarded") is True
        return True
    if r.status == 413 and error_messages is not None:
        try:
            error = json.loads(body).get("error")
        except (ValueError, AttributeError):
            error = None
        detail = " ".join(error.split())[:400] if isinstance(error, str) else "The request exceeds the input limit."
        error_messages.append("The board refused this permission question (HTTP 413): " + detail + " The step was not run.")
    return False if r.status in (400, 403, 404, 413) else None


def fetch_answer(rid, proof, give_up="", waited=0.0):
    """The board's answer, or None while it waits (or while the board restarts). give_up: the bridge stops waiting
    ("time": nobody answered in time; "withdrawn": Claude Code took the question back), and the board closes the card."""
    query = {"id": rid, "proof": proof}
    if give_up:
        query.update(give_up=give_up, waited=str(int(waited)))
    c = None
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        c.request("GET", "/api/perm/answer?" + urlencode(query), headers={"Host": f"127.0.0.1:{PORT}"})
        r = c.getresponse()
        data = r.read()
    except (OSError, http.client.HTTPException):
        return None
    finally:
        if c is not None:
            c.close()
    if r.status != 200:
        return None
    try:
        ans = json.loads(data)
    except ValueError:
        return None
    return ans if ans.get("answered") else None


def stop_waiting(rid, proof, why, waited, patience=20.0, wait=0.5):
    """This question is over: the board is told, and its last word is the answer (a yes or no that came in at the
    last moment, or what it says to a step nobody answered). A board that can't be reached for 20 seconds (patience)
    gets no card for a question nobody waits for any more: the request file goes, when it is still there."""
    end = time.monotonic() + patience
    while True:
        ans = fetch_answer(rid, proof, give_up=why, waited=waited)
        if ans:
            return ans
        if time.monotonic() + wait >= end:
            break
        time.sleep(wait)
    try:
        (PENDING / (rid + ".json")).unlink()
    except OSError:
        pass
    return {"answered": True, "allow": False, "message": NO_ANSWER}


class AwakeClock:
    """Seconds waited while the PC was awake. Nobody answers a card while the PC sleeps, and on Windows the clocks
    count the sleep: a step of the wait loop that came back more than SLEEP_GAP late slept, and that time is left
    out. (A board request that hangs is cut by its own 10 s timeout, far below SLEEP_GAP.)"""
    SLEEP_GAP = 60.0

    def __init__(self, every, now=time.monotonic):
        self.every, self.now = every, now
        self.start = self.last = now()
        self.slept = 0.0

    def waited(self):
        t = self.now()
        late = t - self.last - self.every - (SEND_TIMEOUT + 10)      # a step: the wait and up to two board requests
        if late > self.SLEEP_GAP:
            self.slept += late
        self.last = t
        return t - self.start - self.slept


FILE_TOOL_PATHS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def permission_input(tool, inp):
    """File permissions concern the target path; the original edit stays in the bridge for updatedInput."""
    key = FILE_TOOL_PATHS.get(tool)
    return {key: inp.get(key)} if key and isinstance(inp, dict) else {} if key else inp


def ask(args, wait=0.5, limit=None, gone=None, patience=20.0):
    """One question: written for the board, then asked for until the board has its answer, the time is up (limit
    seconds, CARD_WAIT when not given; 0 waits without end) or Claude Code withdrew it (gone is set). patience: how
    long the board is then tried for its last word (stop_waiting)."""
    # Ask about exactly what Claude will execute via updatedInput. Keep the
    # standalone bridge independent of imports from the writable checkout.
    inp = args.get("input")
    candidate = None
    guard = os.environ.get("BOARD_GIT_SAFE")
    if args.get("tool_name") == "Bash" and isinstance(inp, dict) and isinstance(command := inp.get("command"), str):
        log = r"git log(?: (?:--oneline|--decorate|--all|--graph|-n?[0-9]+|-n [0-9]+|HEAD))*"
        guarded = command
        if command.startswith("sqlite3 -readonly "):
            guarded = f"sqlite3 -batch -safe -init {os.devnull} " + command[len("sqlite3 "):]
        elif THREAD == "ORCH" and command.startswith("curl ") and f"http://127.0.0.1:{PORT}/api/" in command:
            if not command.startswith("curl -q "):
                guarded = "curl -q --noproxy '*' " + command[len("curl "):]
        elif THREAD == "ORCH" and re.fullmatch(r"printf '%s' '[^'\r\n]+' > [A-Za-z0-9_.-]+\.json", command):
            guarded = f"(set -C && {command})"
        elif guard and re.fullmatch(log, command):
            guarded = f"git {guard} log --no-ext-diff --no-textconv --no-show-signature" + command[len("git log"):]
        if guarded != command:
            candidate = {**inp, "command": guarded}
    rid = uuid.uuid4().hex[:12]
    proof = secrets.token_urlsafe(32)
    req = {"id": rid, "thread": THREAD, "run": RUN, "tool": args.get("tool_name"), "input": permission_input(args.get("tool_name"), args.get("input", {})),
           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "proof_sha256": hashlib.sha256(proof.encode()).hexdigest()}
    if isinstance(args.get("cwd"), str) and args["cwd"].strip():
        req["cwd"] = args["cwd"]
    # Only use a rewrite if the Board booked that exact command by rule.
    # All other decisions, including engine approvals, concern the original.
    if candidate is not None and send_request({**req, "input": candidate, "guardOriginal": command}, peek=True):
        return {"behavior": "allow", "updatedInput": candidate}
    limit = CARD_WAIT if limit is None else limit
    clock = AwakeClock(wait)
    errors: list[str] = []
    for _attempt in range(5):  # reuse the same proof across transport failures
        sent = send_request(req, error_messages=errors)
        if sent is True:
            break
        if sent is False:
            return {"behavior": "deny", "message": errors[-1] if errors else REFUSED}
        if (limit and clock.waited() >= limit) or (gone is not None and gone.is_set()):
            return {"behavior": "deny", "message": NO_ANSWER}
        if gone is not None:
            gone.wait(wait)
        else:
            time.sleep(wait)
    else:
        return {"behavior": "deny", "message": NO_ANSWER}
    while True:
        ans = fetch_answer(rid, proof)
        if ans:
            break
        waited = clock.waited()
        withdrawn = gone is not None and gone.is_set()
        if withdrawn or (limit and waited >= limit):
            ans = stop_waiting(rid, proof, "withdrawn" if withdrawn else "time", waited, patience, min(wait, 0.5))
            break
        if gone is not None:
            gone.wait(wait)
        else:
            time.sleep(wait)
    if ans.get("allow"):
        return {"behavior": "allow", "updatedInput": args.get("input", {})}
    return {"behavior": "deny", "message": ans.get("message") or "Denied by the person on the board."}


def call(mid, args, gone, calls):
    """One tools/call, in its own thread: the answer goes back unless Claude Code withdrew the question meanwhile."""
    try:
        result = ask(args, gone=gone)
    except Exception as e:                       # a question must never be left without an answer
        result = {"behavior": "deny", "message": FAILED.format(error=type(e).__name__)}
    calls.pop(mid, None)
    if not gone.is_set():
        send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(result)}]}})


def main(lines=None):
    calls = {}                                   # the questions that wait: request id -> "Claude Code withdrew it"
    waiting = []
    for line in (sys.stdin if lines is None else lines):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        mid, method = msg.get("id"), msg.get("method")
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "board", "version": "1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [TOOL]}})
        elif method == "tools/call":
            gone = calls[mid] = threading.Event()
            th = threading.Thread(target=call, args=(mid, params.get("arguments") or {}, gone, calls), daemon=True)
            waiting.append(th)
            th.start()
        elif method == "notifications/cancelled":
            taken_back = calls.get(params.get("requestId"))
            if taken_back:
                taken_back.set()                 # Claude Code no longer waits for this one: its card is closed
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
    # Claude Code closed the pipe: the run is over. What still waits is closed on the board, for a few seconds at most
    for gone in list(calls.values()):
        gone.set()
    end = time.monotonic() + 5
    for th in waiting:
        th.join(max(0.0, end - time.monotonic()))


if __name__ == "__main__":
    main()

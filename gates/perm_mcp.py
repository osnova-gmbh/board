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

The board restarts now and then (a self-update), and the agent's run goes on meanwhile: a restart is never an answer.
While the board can't be reached, says it is restarting (503), has forgotten the question (the board before the
restart took it and didn't save it: 404), or dropped it at its start (askAgain), the bridge waits and sends the
question again, with the same id and secret, and that time counts for no card's wait: nobody could answer. A board
that turns the question down right after a restart (it doesn't know the run yet) is asked again for REFUSE_GRACE
seconds (90; BOARD_REFUSE_GRACE) before its no counts. Only a board that stays away for DOWN_WAIT seconds (10 minutes;
BOARD_DOWN_WAIT) leaves the step without an answer.
"""
import hashlib
import http.client
import json
import os
import pathlib
import secrets
import sys
import threading
import time
import uuid
from urllib.parse import urlencode

BOARD_DIR = pathlib.Path(os.environ.get("BOARD_DIR", pathlib.Path(__file__).parent / "data"))
THREAD = os.environ.get("BOARD_THREAD", "?")
RUN = os.environ.get("BOARD_RUN", "?")
PORT = int(os.environ.get("BOARD_PORT") or "7820")
PENDING = BOARD_DIR / "pending"
PENDING.mkdir(parents=True, exist_ok=True)
try:
    CARD_WAIT = max(0.0, float(os.environ.get("BOARD_CARD_WAIT") or 1500))
except ValueError:
    CARD_WAIT = 1500.0


def _seconds(name, default):
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except ValueError:
        return float(default)


REFUSE_GRACE = _seconds("BOARD_REFUSE_GRACE", 90)    # a refusal right after a restart is asked again for this long
DOWN_WAIT = _seconds("BOARD_DOWN_WAIT", 600)         # a board away this long in one go is no restart: no answer
RESTART_PATIENCE = 60.0                              # the board's last word on a question, while it restarts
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
SEND_TIMEOUT = 60
REFUSED = ("The board did not take this permission question: it doesn't come from this thread's running agent. "
           "The step was not run. Name it under NEEDS YOU in your report.")


def send_request(req):
    """The question to the board: "taken"; "refused" (403/404: not from the thread's running agent, which right after
    a restart may only mean that the board doesn't know the run yet); "bad" (400/413: a no for good); or "down" (the
    board can't be reached, restarts (503), or says something else)."""
    c = None
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=SEND_TIMEOUT)
        c.request("POST", "/api/perm/ask", body=json.dumps(req).encode("utf-8"),
                  headers={"Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}",
                           "Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        c.close()
    except (OSError, http.client.HTTPException):
        return "down"
    finally:
        if c is not None:
            c.close()
    if r.status == 200:
        return "taken"
    if r.status in (403, 404):
        return "refused"
    return "bad" if r.status in (400, 413) else "down"


def board_answer(rid, proof, give_up="", waited=0.0):
    """What the board says about a question, as (what, answer): ("answer", the answer) once it has one; ("wait", None)
    while its card waits; ("again", None) when it doesn't know the question (lost in a restart) or dropped it at its
    start: the bridge sends it again; ("down", None) while the board can't be reached or restarts. give_up: the
    bridge stops waiting ("time": nobody answered in time; "withdrawn": Claude Code took the question back), and the
    board closes the card."""
    query = {"id": rid, "proof": proof}
    if give_up:
        query.update(give_up=give_up, waited=str(int(waited)))
    c = None
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        c.request("GET", "/api/perm/answer?" + urlencode(query), headers={"Host": f"127.0.0.1:{PORT}"})
        r = c.getresponse()
        data = r.read()
        c.close()
    except (OSError, http.client.HTTPException):
        return "down", None
    finally:
        if c is not None:
            c.close()
    try:
        ans = json.loads(data)
    except ValueError:
        ans = None
    if not isinstance(ans, dict):
        ans = {}
    if r.status == 404 and ans.get("unknown"):
        return "again", None
    if r.status == 403:                          # an older board's word for a question it doesn't know: it waits, as before
        return "wait", None
    if r.status != 200:
        return "down", None
    if ans.get("answered"):
        return "answer", ans
    return ("again" if ans.get("askAgain") else "wait"), None


def fetch_answer(rid, proof, give_up="", waited=0.0):
    """The board's answer, or None while it waits (or while the board restarts)."""
    what, ans = board_answer(rid, proof, give_up, waited)
    return ans if what == "answer" else None


def stop_waiting(rid, proof, why, waited, patience=20.0, wait=0.5, restart_patience=None):
    """This question is over: the board is told, and its last word is the answer (a yes or no that came in at the
    last moment, or what it says to a step nobody answered). The board is tried for patience seconds (20), and for
    restart_patience (60, RESTART_PATIENCE) while it can't be reached or restarts: a restart is no reason to give up
    on its last word. A board that doesn't know the question has no card to close. Past that, no card for a question
    nobody waits for any more: the request file goes, when it is still there."""
    start = time.monotonic()
    restart_patience = RESTART_PATIENCE if restart_patience is None else restart_patience
    while True:
        what, ans = board_answer(rid, proof, give_up=why, waited=waited)
        if what == "answer":
            return ans
        if what == "again":
            break
        end = start + (restart_patience if what == "down" else patience)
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


def ask(args, wait=0.5, limit=None, gone=None, patience=20.0, down=None, grace=None, restart_patience=None):
    """One question: sent to the board, then asked for until the board has its answer, the time is up (limit seconds
    the board had the question and could show its card, CARD_WAIT when not given; 0 waits without end) or Claude
    Code withdrew it (gone is set). A board that restarts meanwhile is waited for and asked again (see the top);
    down: how long a board away in one go is waited for (DOWN_WAIT); grace: how long its refusal is asked again
    (REFUSE_GRACE). patience, restart_patience: how long the board is then tried for its last word (stop_waiting)."""
    rid = uuid.uuid4().hex[:12]
    proof = secrets.token_urlsafe(32)
    req = {"id": rid, "thread": THREAD, "run": RUN, "tool": args.get("tool_name"), "input": args.get("input", {}),
           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "proof_sha256": hashlib.sha256(proof.encode()).hexdigest()}
    if isinstance(args.get("cwd"), str) and args["cwd"].strip():
        req["cwd"] = args["cwd"]
    limit = CARD_WAIT if limit is None else limit
    down = DOWN_WAIT if down is None else down
    grace = REFUSE_GRACE if grace is None else grace
    clock = AwakeClock(wait)
    taken = False                                # the board has the question (as far as the bridge knows)
    last = lost = away = refused = 0.0           # lost: time nobody could answer; away, refused: in one go
    while True:
        if taken:
            what, ans = board_answer(rid, proof)
            if what == "answer":
                break
            taken = what != "again"              # a board that lost the question gets it again (same id, same secret)
        else:
            what = send_request(req)
            if what == "bad" or (what == "refused" and refused >= grace):
                return {"behavior": "deny", "message": REFUSED}
            taken = what == "taken"
        now = clock.waited()
        step, last = now - last, now
        if what in ("down", "refused", "again"):
            lost += step                         # the board couldn't show the card: no time of the card's wait
        away = away + step if what == "down" else 0.0
        refused = refused + step if what == "refused" else 0.0
        withdrawn = gone is not None and gone.is_set()
        if away and away >= down:                # no restart takes this long: the board is off
            try:
                (PENDING / (rid + ".json")).unlink()
            except OSError:
                pass
            return {"behavior": "deny", "message": NO_ANSWER}
        if withdrawn or (limit and now - lost >= limit):
            if not taken:                        # the board has no card for it: nothing to close
                return {"behavior": "deny", "message": NO_ANSWER}
            ans = stop_waiting(rid, proof, "withdrawn" if withdrawn else "time", now - lost, patience,
                               min(wait, 0.5), restart_patience)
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
        except Exception:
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

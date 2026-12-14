"""A stand-in for one Claude Code agent run, for the restart check (tests/restart_e2e.py). No account is used.

It writes stream-json lines into its log as Claude Code does (system init, assistant text, tool_use, a result at the
end), and for each of its steps does what Claude Code does around a shell command: the board's command hook first
(the real policy_hook.py, which peeks at the board), then the permission question through the real permission bridge
(perm_mcp.py, started as this run's own child and spoken to over its stdio JSON-RPC: initialize, tools/call approve).
Every answer the bridge gives, and every hook answer, goes into its record file, one JSON line each.

The check steers it with a control file ({"phase": ...}):
  start     history lines, three board.call marks (a line the board books once in usage.jsonl per read), then
            question 1; once that has its answer, question 2 (still waiting when the board restarts)
  restart   question 3, after this run's own delay: some land on the old board, some while no board is there, some
            on the new one
  after     question 4, to the new board; once 2, 3 and 4 have their answers: a few more lines and one more mark
  finish    the result line, and the run ends
A question with no answer by the deadline is recorded as "hung"; the run then ends anyway, so the check never waits
on it for good.
Run by the check only:  python -I tests/fixtures/restart/fake_agent.py <run.json>
"""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

CFG = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
HOME = pathlib.Path(CFG["home"])
TID, RUN = CFG["thread"], CFG["run"]
SID = "fake-" + RUN
_log_lock, _rec_lock = threading.Lock(), threading.Lock()
LOG = sys.stdout                                       # the run's log is its stdout, as runs.spawn gives Claude's
DEADLINE = time.time() + float(CFG.get("deadline_s") or 90)


def out(ev):
    with _log_lock:
        LOG.write(json.dumps(ev, ensure_ascii=False) + "\n")
        LOG.flush()


def say(text):
    out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
         "session_id": SID})


def tool_use(n, command):
    out({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": f"toolu_{RUN}_{n}", "name": "Bash", "input": {"command": command}}]},
        "session_id": SID})


def mark(name):
    """A line the board books in usage.jsonl each time it reads it: read once, booked once."""
    out({"type": "board.call", "kind": f"rnh-{TID}-{name}",
         "facts": {"engine": "claude", "model": "fake", "effort": "low"}})


def record(kind, **row):
    with _rec_lock, open(CFG["record"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "thread": TID, "at": time.time(), **row}) + "\n")


def phase():
    try:
        return json.loads(pathlib.Path(CFG["control"]).read_text(encoding="utf-8")).get("phase") or ""
    except (OSError, ValueError):
        return ""


ORDER = ["wait", "start", "restart", "after", "finish"]


def wait_phase(name):
    while time.time() < DEADLINE:
        p = phase()
        if p in ORDER and ORDER.index(p) >= ORDER.index(name):
            return True
        time.sleep(0.1)
    return False


class Bridge:
    """perm_mcp.py as Claude Code runs it: a child process, JSON-RPC over its stdin and stdout, one line each."""

    def __init__(self):
        self.p = subprocess.Popen([sys.executable, "-I", str(HOME / "perm_mcp.py")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=open(CFG["bridge_err"], "a"),
                                  text=True, encoding="utf-8", env=os.environ.copy())
        self.got: dict[int, dict] = {}
        self.cv = threading.Condition()
        self._w = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            with self.cv:
                self.got[msg.get("id")] = msg
                self.cv.notify_all()

    def send(self, msg):
        with self._w:
            self.p.stdin.write(json.dumps(msg) + "\n")
            self.p.stdin.flush()

    def call(self, mid, method, params, until):
        self.send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
        with self.cv:
            while mid not in self.got:
                left = until - time.time()
                if left <= 0:
                    return None
                self.cv.wait(min(left, 0.5))
            return self.got.pop(mid)

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait(5)


# each question a step of its own kind: a yes on one card is a go-ahead for that kind in this run (board/grants.py),
# so a later question of the same kind would be let through at once and never wait for a card
COMMANDS = {1: "git push origin main", 2: "curl -X POST https://example.com/rnh", 3: "ssh build-host uptime",
            4: "npm publish"}


def hook(n, command, granted=False):
    """The board's command hook on this step, as Claude Code runs it before the step (its peek at the board).
    granted: the step of question 1 again, which its yes made a go-ahead: the board's peek lets it through."""
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
             "cwd": os.getcwd(), "session_id": SID}
    t0 = time.time()
    try:
        p = subprocess.run([sys.executable, "-I", str(HOME / "policy_hook.py"), "--board-home", str(HOME),
                            "--board-port", os.environ["BOARD_PORT"], "--board-data", CFG["data"],
                            "--board-thread", TID, "--board-run", RUN],
                           input=json.dumps(event), capture_output=True, text=True, timeout=60)
        record("hook", q=n, granted=granted, rc=p.returncode, out=p.stdout[:2000], err=p.stderr[-500:], asked=t0,
               took=time.time() - t0)
    except subprocess.TimeoutExpired:
        record("hook", q=n, granted=granted, rc=None, out="", err="timeout", asked=t0, took=time.time() - t0)


def question(bridge, n, done):
    """One step: the hook, the tool_use line, then the bridge's question, its answer recorded. From question 2 on,
    the hook also looks at question 1's step again, which has its go-ahead by then."""
    command = COMMANDS[n]
    if n > 1:
        hook(n, COMMANDS[1], granted=True)
    hook(n, command)
    tool_use(n, command)
    t0 = time.time()
    record("asked", q=n)
    got = bridge.call(100 + n, "tools/call", {"name": "approve", "arguments": {
        "tool_name": "Bash", "input": {"command": command, "description": f"rnh {TID} q{n}"},
        "tool_use_id": f"toolu_{RUN}_{n}"}}, DEADLINE)
    if got is None:
        record("hung", q=n, asked=t0)
    else:
        try:
            result = json.loads(got["result"]["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            result = {"behavior": "?", "raw": got}
        record("answer", q=n, asked=t0, answered=time.time(), result=result)
        say(f"rnh {TID} q{n} answered: {result.get('behavior')}")
    done.set()


def ask(bridge, n):
    done = threading.Event()
    threading.Thread(target=question, args=(bridge, n, done), daemon=True).start()
    return done


def main():
    out({"type": "system", "subtype": "init", "session_id": SID, "pid": os.getpid(), "model": "fake", "cwd": os.getcwd()})
    for i in range(int(CFG.get("history") or 40)):
        say(f"rnh {TID} line {i}: working on it")
    bridge = Bridge()
    init = bridge.call(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                         "clientInfo": {"name": "fake-claude", "version": "1"}}, time.time() + 30)
    record("initialized", ok=init is not None)
    bridge.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    wait_phase("start")
    # the marks come once the first board reads the log: lines written before any board ran were never booked by one
    # (a board that re-attaches a run with no saved place reads what is there without booking it again)
    for i in range(3):
        mark(f"before{i}")
    q1 = ask(bridge, 1)
    q1.wait(max(0.0, DEADLINE - time.time()))
    q2 = ask(bridge, 2)                       # still waiting for its card when the board restarts
    record("waiting-q2")
    wait_phase("restart")
    time.sleep(float(CFG.get("window_delay") or 0))
    q3 = ask(bridge, 3)                       # asked in the restart window
    wait_phase("after")
    q4 = ask(bridge, 4)
    for q in (q2, q3, q4):
        q.wait(max(0.0, DEADLINE - time.time()))
    for i in range(5):
        say(f"rnh {TID} after line {i}: going on after the restart")
    mark("after")
    record("post")
    wait_phase("finish")
    done = f"rnh-final-{TID}: four steps asked, the run went on through the restart."
    out({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4, "session_id": SID,
         "result": done + "\n\nDONE: " + done + "\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no",
         "total_cost_usd": 0.0})
    bridge.close()
    record("done")
    LOG.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                    # the check reads this, it never hangs on a run that broke
        record("error", error=f"{type(e).__name__}: {e}")
        raise

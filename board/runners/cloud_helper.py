"""One long-lived process that makes the RemoteTrigger calls of every cloud run of this board.

Started by the board, which keeps it for as long as it runs itself (board/cloudhelper.py):
    python -I board/runners/cloud_helper.py <helper.json> <claude>

Why: RemoteTrigger is a tool inside Claude Code. cloud_runner.py started a short `claude -p` for every call and had a
model make it: one Claude Code start, one model turn and the user's start-up hooks for every look at a session, every
45 s for every working cloud thread (20 Dec 2026, about twenty cloud runs open: 23 such starts in one minute).
`claude mcp serve` offers the same tool to an MCP client with no model in between: one process stays up and answers a
call in well under a second.

How:
  serve    one `claude mcp serve` child, spoken to over its stdio (JSON-RPC, one message a line), started with the
           first call. Calls of several runners go to it at the same time; each answer is matched by its id. A
           child that ended, or one that kept a call longer than CALL_TIMEOUT, is replaced before the next call.
  ask      a runner connects to 127.0.0.1 on the port <helper.json> names ({"port", "key", "pid", "claude"}) and
           sends one request with that file's key, as one frame (4 bytes of length, then JSON). Only a run that was
           told to use the same Claude Code as this helper asks at all: a run given another one (a check's stand-in)
           never has its calls made by this one. One frame comes back:
             {"op": "call", "input": {...}} -> {"ok": true, "body": "HTTP 200\\n{...}\\n<lines>"}: the text Claude Code
                                               shows a model for the same call, which cloud_runner.py already reads;
                                               or {"ok": false, "sent": <the call may have reached the cloud>, "why"}
             {"op": "account"}              -> {"ok": true, "said": <what a small model call answered>, "error": bool}
             {"op": "ping"}                 -> {"ok": true, "pid", "server", "calls", "starts", "tool"}
  account  a read through this process costs no model call, so it still works while the account is at its usage
           limit: a failing read no longer tells a runner that its session can't go on. A runner whose session went
           quiet asks here instead. The answer is one small model call, made at most once in PROBE_EVERY for all the
           board's runs together.
  end      the process ends when the board that started it is gone (its end of this process's stdin closes), and the
           child with it: no new call is taken from then on, the calls under way get DRAIN to finish and be answered
           (a board that restarts never cuts a create in two). Started with no pipe on stdin it ends at once.
A runner that gets no answer here makes its call the old way (cloud_runner.remote). The one exception is a create
whose answer was lost: it may have reached the cloud, and a second create would make a second session.
Only the three calls a runner makes go through: create, list_runs, get_run_log.
"""
import hmac
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time

TOOL = "RemoteTrigger"
ACTIONS = ("create", "list_runs", "get_run_log")


def allowed(inp) -> bool:
    """A call the helper makes: create, the two reads, and switching one trigger off (cloud_runner.switch_off). Any
    other update (a prompt, a schedule, a repository) never goes through it."""
    if not isinstance(inp, dict):
        return False
    if inp.get("action") == "update":
        return set(inp) == {"action", "trigger_id", "body"} and inp["body"] == {"enabled": False}
    return inp.get("action") in ACTIONS
MODEL = "claude-haiku-5-5"                # the account probe's: the smallest call that still meets the limit
PROBE = "Reply with the single word ok."
CALL_TIMEOUT = float(os.environ.get("BOARD_CLOUD_HELPER_CALL_S") or 120)     # one call inside `claude mcp serve`
START_TIMEOUT = float(os.environ.get("BOARD_CLOUD_HELPER_START_S") or 60)    # its start, up to its list of tools
PROBE_EVERY = float(os.environ.get("BOARD_CLOUD_PROBE_EVERY_S") or 300)      # how long one look at the account holds
DRAIN = float(os.environ.get("BOARD_CLOUD_HELPER_DRAIN_S") or 20)            # what calls under way get when the board goes
CONNECT_TIMEOUT = 5.0                     # a runner's connect and send; the helper's read of a request
FRAME_MAX = 32 * 1024 * 1024              # a log page is some hundred kilobytes
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class Unavailable(RuntimeError):
    """The helper did not make the call, and nothing of it reached the cloud: the caller may make it another way."""


class Lost(RuntimeError):
    """The call went out, or may have, and no usable answer came back."""


def write_frame(sock, value):
    data = json.dumps(value, ensure_ascii=False).encode("utf-8")
    sock.sendall(struct.pack(">I", len(data)) + data)


def read_frame(sock):
    def take(n):
        got = bytearray()
        while len(got) < n:
            part = sock.recv(min(n - len(got), 1 << 20))
            if not part:
                raise ValueError("the connection closed inside a frame")
            got += part
        return bytes(got)
    size = struct.unpack(">I", take(4))[0]
    if size > FRAME_MAX:
        raise ValueError("a frame larger than this protocol allows")
    return json.loads(take(size).decode("utf-8"))


# ---- a runner's side -------------------------------------------------------------------------------------------------

def _ask(path, request, timeout, claude=""):
    try:
        with open(path, encoding="utf-8") as f:
            info = json.load(f)
        port, key, serves = int(info["port"]), str(info["key"]), str(info.get("claude") or "")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unavailable(f"the board's cloud helper is not there ({type(e).__name__})") from e
    if claude and os.path.normcase(serves) != os.path.normcase(claude):
        raise Unavailable("the board's cloud helper serves another Claude Code than this run's")
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=CONNECT_TIMEOUT)
    except OSError as e:
        raise Unavailable(f"the board's cloud helper is not there ({type(e).__name__})") from e
    with sock:
        try:
            write_frame(sock, {"key": key, **request})
        except OSError as e:
            raise Unavailable(f"the board's cloud helper took no request ({type(e).__name__})") from e
        try:
            sock.settimeout(timeout)
            answer = read_frame(sock)
        except (OSError, ValueError) as e:
            raise Lost(f"the board's cloud helper gave no answer ({type(e).__name__})") from e
    if not isinstance(answer, dict):
        raise Lost("the board's cloud helper gave an answer that is no object")
    return answer


def call(path, inp, timeout=240.0, claude=""):
    """One RemoteTrigger call through the board's helper: the answer as a model is shown it ("HTTP 200\\n{...}"), or
    Unavailable (make the call another way) or Lost (it may have reached the cloud). `claude`: the Claude Code this
    caller was told to use; a helper that serves another one is not asked."""
    answer = _ask(path, {"op": "call", "input": inp}, timeout, claude)
    if answer.get("ok") and isinstance(answer.get("body"), str):
        return answer["body"]
    why = str(answer.get("why") or "no reason given")[:300]
    raise (Lost if answer.get("sent") else Unavailable)(why)


def account(path, timeout=180.0, claude=""):
    """What a small model call on the account answered, as the helper last saw it: '' when the helper is not there or
    could not tell. The caller reads a usage-limit notice in it."""
    try:
        answer = _ask(path, {"op": "account"}, timeout, claude)
    except (Unavailable, Lost):
        return ""
    return str(answer.get("said") or "") if answer.get("ok") else ""


def await_helper(path, secs):
    """Wait up to `secs` for the helper to answer. The board starts it with its first cloud run, so that run may be a
    moment ahead of it; a run that goes on without it only makes its calls the old way."""
    end = time.monotonic() + secs
    while not ping(path, 3.0):
        if time.monotonic() >= end:
            return False
        time.sleep(0.2)
    return True


def ping(path, timeout=10.0):
    """The helper's own facts ({"pid", "server", "calls", "starts", "tool"}), None when it is not there."""
    try:
        answer = _ask(path, {"op": "ping"}, timeout)
    except (Unavailable, Lost):
        return None
    return answer if answer.get("ok") else None


# ---- the helper ------------------------------------------------------------------------------------------------------

class Child:
    """One `claude mcp serve` process: the requests it has not answered yet, each matched to its answer by id."""

    def __init__(self, claude):
        self.proc = subprocess.Popen([claude, "mcp", "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                     bufsize=1, creationflags=NO_WINDOW)
        self.lock = threading.Lock()
        self.waiting: dict[int, list] = {}
        self.seq = 0
        self.ended = False
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.proc.stdout:  # type: ignore[union-attr]
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                ident = message.get("id") if isinstance(message, dict) else None
                with self.lock:
                    box = self.waiting.pop(ident, None) if isinstance(ident, int) else None
                if box:
                    box[1] = message
                    box[0].set()
        except (OSError, ValueError):
            pass
        with self.lock:                         # it ended: nobody waits for an answer that can't come
            self.ended = True
            left, self.waiting = list(self.waiting.values()), {}
        for box in left:
            box[0].set()

    def _send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
        self.proc.stdin.flush()  # type: ignore[union-attr]

    def rpc(self, method, params, timeout):
        box: list = [threading.Event(), None]
        with self.lock:
            if self.ended:
                raise Unavailable("claude mcp serve has ended")
            self.seq += 1
            seq = self.seq
            self.waiting[seq] = box
            try:
                self._send({"jsonrpc": "2.0", "id": seq, "method": method, "params": params})
            except (OSError, ValueError) as e:
                self.waiting.pop(seq, None)
                raise Unavailable(f"claude mcp serve took no request ({type(e).__name__})") from e
        if not box[0].wait(timeout):
            with self.lock:
                self.waiting.pop(seq, None)
            raise Lost(f"claude mcp serve did not answer in {round(timeout)} s")
        if box[1] is None:
            raise Lost("claude mcp serve ended before it answered")
        return box[1]

    def notify(self, method):
        with self.lock:
            self._send({"jsonrpc": "2.0", "method": method})

    def alive(self):
        return not self.ended and self.proc.poll() is None

    def end(self):
        try:
            self.proc.stdin.close()  # type: ignore[union-attr]   # it ends by itself when its input closes
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        except OSError:
            pass


def body_of(answer):
    """A tools/call answer as the text Claude Code shows a model for the same call: "HTTP <status>", the API's JSON,
    and for a log its lines. Through MCP the tool gives them apart, as {"status", "json", "summary"}."""
    result = answer.get("result")
    if not isinstance(result, dict):
        raise Lost("claude mcp serve refused the call: " + json.dumps(answer.get("error"))[:300])
    text = "".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict) and c.get("type") == "text")
    if result.get("isError"):
        raise Lost("RemoteTrigger failed: " + text[:300])
    try:
        got = json.loads(text)
    except ValueError:
        got = None
    if not isinstance(got, dict) or not isinstance(got.get("status"), int) or not isinstance(got.get("json"), str):
        raise Lost("RemoteTrigger answered in a form this helper does not read: " + text[:200])
    lines = got.get("summary")
    return f"HTTP {got['status']}\n{got['json']}" + (f"\n{lines}" if isinstance(lines, str) and lines else "")


class Tool:
    """The child that makes the calls: started on first use, replaced when it ended or kept a call too long."""

    def __init__(self, claude):
        self.claude = claude
        self.lock = threading.Lock()
        self.child: Child | None = None
        self.has_tool = True
        self.calls = self.starts = self.fails = 0
        self.retry_at = 0.0
        self.why = ""

    def _child(self):
        with self.lock:
            if self.child and self.child.alive():
                return self.child
            if time.monotonic() < self.retry_at:
                raise Unavailable(self.why)
            if self.child:
                self.child.end()
                self.child = None
            child = None
            try:
                child = Child(self.claude)
                child.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "board-cloud-helper", "version": "1"}}, START_TIMEOUT)
                child.notify("notifications/initialized")
                listed = child.rpc("tools/list", {}, START_TIMEOUT).get("result")
                tools = listed.get("tools") if isinstance(listed, dict) else None
            except (OSError, ValueError, Unavailable, Lost) as e:
                if child:
                    child.end()
                self.fails += 1                 # tried again ever later: a Claude Code that can't start stays that way
                self.retry_at = time.monotonic() + min(5 * 2 ** self.fails, 300)
                self.why = f"claude mcp serve did not start: {str(e)[:200]}"
                note(self.why)
                raise Unavailable(self.why) from e
            self.fails = 0
            self.starts += 1
            self.has_tool = any(isinstance(t, dict) and t.get("name") == TOOL for t in tools or [])
            if not self.has_tool:               # an older Claude Code: no process is kept for nothing
                child.end()
                self.retry_at = time.monotonic() + 3600
                self.why = f"this Claude Code offers no {TOOL} tool through `claude mcp serve`"
                note(self.why)
                raise Unavailable(self.why)
            note(f"claude mcp serve started (pid {child.proc.pid})")
            self.child = child
            return child

    def call(self, inp):
        child = self._child()
        try:
            answer = child.rpc("tools/call", {"name": TOOL, "arguments": inp}, CALL_TIMEOUT)
        except Lost as e:
            note(f"a {inp.get('action')} call was lost: {e}")
            child.end()                         # whatever it still holds is gone: the next call gets a new one
            raise
        self.calls += 1
        return body_of(answer)

    def pid(self):
        child = self.child
        return child.proc.pid if child and child.alive() else 0

    def end(self):
        child, self.child = self.child, None
        if child:
            child.end()


class Account:
    """Whether the account can still make a model call, asked at most once in PROBE_EVERY for all runs together."""

    def __init__(self, claude):
        self.claude = claude
        self.lock = threading.Lock()
        self.at = 0.0
        self.last: dict = {"said": "", "error": False}

    def state(self):
        with self.lock:                         # the callers that come meanwhile wait for the same answer
            if self.at and time.monotonic() - self.at < PROBE_EVERY:
                return self.last
            said, error = "", False
            try:
                p = subprocess.run([self.claude, "-p", PROBE, "--model", MODEL, "--effort", "low", "--output-format", "json",
                                    "--tools", "", "--no-session-persistence"], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=120, stdin=subprocess.DEVNULL,
                                   creationflags=NO_WINDOW)
                for text in (*p.stdout.splitlines(), p.stdout):      # one object, on one line or over several
                    try:
                        ev = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and ev.get("type") == "result":
                        said, error = str(ev.get("result") or ""), bool(ev.get("is_error"))
                if not said and p.returncode:
                    said, error = (p.stderr or p.stdout)[-300:].strip(), True
            except (OSError, subprocess.SubprocessError) as e:
                note(f"the account could not be asked: {type(e).__name__}")
            self.at, self.last = time.monotonic(), {"said": said[:500], "error": error}
            return self.last


class Gate:
    """The calls under way. Once the helper is ending none is let in, and it waits for those that are."""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = 0
        self.closing = False

    def enter(self):
        with self.lock:
            if self.closing:
                return False
            self.busy += 1
            return True

    def leave(self):
        with self.lock:
            self.busy -= 1

    def close(self, secs):
        with self.lock:
            self.closing = True
        end = time.monotonic() + secs
        while time.monotonic() < end:
            with self.lock:
                if not self.busy:
                    return
            time.sleep(0.05)


LOG = ""


def note(text):
    """One line in <helper.json>.log, opened and closed for it: this process holds no file open in the data folder."""
    try:
        if LOG and (not os.path.exists(LOG) or os.path.getsize(LOG) < 1_000_000):
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + str(text)[:500] + "\n")
    except OSError:
        pass


def handle(sock, key, tool, acct, gate):
    entered = False
    try:
        sock.settimeout(CONNECT_TIMEOUT)
        request = read_frame(sock)
        if not isinstance(request, dict) or not hmac.compare_digest(str(request.get("key") or "").encode(), key.encode()):
            answer = {"ok": False, "sent": False, "why": "this caller does not have the helper's key"}
        elif request.get("op") == "call":
            inp = request.get("input")
            if not allowed(inp):
                answer = {"ok": False, "sent": False,
                          "why": "only " + ", ".join(ACTIONS) + " and switching a trigger off go through the helper"}
            elif not (entered := gate.enter()):
                answer = {"ok": False, "sent": False, "why": "the helper is ending with its board"}
            else:
                try:
                    answer = {"ok": True, "body": tool.call(inp)}
                except Unavailable as e:
                    answer = {"ok": False, "sent": False, "why": str(e)[:300]}
                except Lost as e:
                    answer = {"ok": False, "sent": True, "why": str(e)[:300]}
        elif request.get("op") == "account":
            answer = {"ok": True, **acct.state()}
        elif request.get("op") == "ping":
            answer = {"ok": True, "pid": os.getpid(), "server": tool.pid(), "calls": tool.calls, "starts": tool.starts,
                      "tool": tool.has_tool, "closing": gate.closing}
        else:
            answer = {"ok": False, "sent": False, "why": "a request this helper does not know"}
        sock.settimeout(CONNECT_TIMEOUT)
        write_frame(sock, answer)
        try:
            sock.shutdown(socket.SHUT_WR)
            sock.settimeout(CONNECT_TIMEOUT)
            while sock.recv(1024):
                pass
        except OSError:
            pass
    except (OSError, ValueError):
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
        if entered:
            gate.leave()                        # only now: the answer is with the runner


def publish(path, info):
    """Write <helper.json> whole or not at all: a runner never reads half of it."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f)
    for _ in range(20):                         # Windows: a runner may be reading the old one this instant
        try:
            os.replace(tmp, path)
            return
        except OSError:
            time.sleep(0.1)
    os.replace(tmp, path)


def main():
    global LOG
    path, claude = sys.argv[1], sys.argv[2]
    LOG = path + ".log"
    key = secrets.token_hex(32)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))               # this computer only, a port of the system's choosing
    server.listen(128)
    tool, acct, gate = Tool(claude), Account(claude), Gate()

    def leave():
        try:
            sys.stdin.buffer.read()             # returns when the board that started this process is gone
        except (OSError, ValueError, AttributeError):
            pass
        gate.close(DRAIN)
        try:
            server.close()
        except OSError:
            pass
        tool.end()
        try:
            with open(path, encoding="utf-8") as f:
                mine = json.load(f).get("pid") == os.getpid()
            if mine:
                os.remove(path)
        except (OSError, ValueError, AttributeError):
            pass
        note("the board is gone: ending")
        os._exit(0)

    publish(path, {"port": server.getsockname()[1], "key": key, "pid": os.getpid(), "claude": claude})
    note(f"listening (pid {os.getpid()})")
    threading.Thread(target=leave, daemon=True).start()
    while True:
        try:
            sock, _ = server.accept()
        except OSError:
            time.sleep(0.2)
            continue
        threading.Thread(target=handle, args=(sock, key, tool, acct, gate), daemon=True).start()


if __name__ == "__main__":
    main()

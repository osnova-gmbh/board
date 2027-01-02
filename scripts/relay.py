"""Send a signed supervisor request to Board (see board/relay.py and docs/relay.md).

For the user's assistant session only (a Claude desktop session, a terminal the user started): never from a thread's
agent. It signs the request with the board's relay key (<data folder>/runtime/relay-key); the board accepts it only
from a caller that no agent run started, so an agent that runs this gets a refusal.

  python scripts/relay.py send <thread> "fix the findings, then report"        # a message to a thread (or ORCH)
  python scripts/relay.py send <thread> "stop" --stop-order                    # an order to stop
  python scripts/relay.py reopen <thread>                                     # reopen without sending a message
  echo "the message" | python scripts/relay.py send <thread> -                 # the text from standard input
  python scripts/relay.py post /api/threads/new '{"title": "...", "first_message": "...", "cwd": "C:/work/x"}'
  python scripts/relay.py post /api/threads/hold - < body.json             # the JSON body from standard input

  python scripts/relay.py context-conversation <conversation-id> [--turn <turn-id>] [--limit 20]
                                                                           # read the orchestrator conversation a thread
                                                                           # links to (parent_orch_conversation_id)

  python scripts/relay.py driver-key claude-desktop                         # print that driver's key (for a driver
                                                                           # elsewhere: set BOARD_RELAY_DRIVER_KEY)

Options: --via NAME (who relays, as the log and the page show it; default claude-desktop), --port N (default env
BOARD_PORT or 7820), --data FOLDER (default env BOARD_DATA or the board's data folder next to this script).
The path may be given as /api/x or api/x. Git Bash rewrites a leading-slash argument into a Windows path; that form
is recognised too, or set MSYS_NO_PATHCONV=1. A body read from standard input is read as UTF-8.
A new thread (/api/threads/new) the board judges too big, or to bundle several deliverables, is answered with HTTP 409 and
a challenge (challenge_id, reason, proposed_splits): split the brief into smaller threads, or post it again with
"confirm_bundled": true. The challenge prints as a notice and the exit code is 3.
Prints the board's answer; the exit code is 0 for a 2xx answer."""
import argparse
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def sign(secret: str, via: str, method: str, path: str, body: bytes) -> str:
    """The same few lines as board/relay.py sign(): v1.<via>.<time>.<nonce>.<hmac of the request>."""
    stamp, nonce = str(int(time.time())), secrets.token_hex(8)
    text = "\n".join(["v1", via, stamp, nonce, method.upper(), path, hashlib.sha256(body).hexdigest()]).encode()
    return f"v1.{via}.{stamp}.{nonce}.{hmac.new(secret.encode(), text, hashlib.sha256).hexdigest()}"


def driver_key(master: str, via: str) -> str:
    """The same as board/relay.py driver_key(): a driver's own key, derived from the board's."""
    return hmac.new(master.encode(), b"relay-driver:" + via.encode(), hashlib.sha256).hexdigest()


def api_path(path: str) -> str:
    """The board path to post to, or "" when it names none. Takes "/api/x", "api/x", and the form Git Bash makes of
    "/api/x" when it rewrites a leading-slash argument into a Windows path ("C:/Program Files/Git/api/x"); setting
    MSYS_NO_PATHCONV=1 in Git Bash keeps the argument as typed."""
    path = path.replace("\\", "/")
    if path.startswith("/api/"):
        return path
    if path.startswith("api/"):
        return "/" + path
    m = re.fullmatch(r"[A-Za-z]:/(?:[^/]+/)*?(api/\S+)", path)
    return "/" + m.group(1) if m else ""


def read_stdin() -> str:
    """Standard input as UTF-8, whatever the console's code page: a body with umlauts arrives unchanged."""
    return sys.stdin.buffer.read().decode("utf-8-sig")


def challenge_notice(raw: str) -> str:
    """The readable notice for a scope challenge (HTTP 409 with needs_confirmation), or "" for any other answer."""
    try:
        data = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(data, dict) or data.get("needs_confirmation") is not True:
        return ""
    splits = [str(x) for x in data.get("proposed_splits") or []]
    lines = ["NEEDS CONFIRMATION: the thread was not created.", f"Why: {data.get('reason', '')}",
             f"Challenge: {data.get('challenge_id', '')}"]
    if splits:
        lines += ["Proposed splits (one thread each):", *[f"  {i}. {x}" for i, x in enumerate(splits, 1)]]
    lines.append(str(data.get("prompt") or 'Split it, or post it again with "confirm_bundled": true.'))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--via", default="claude-desktop")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BOARD_PORT") or 7820))
    ap.add_argument("--data", default=os.environ.get("BOARD_DATA") or str(pathlib.Path(__file__).resolve().parent.parent / "data"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send")
    s.add_argument("thread")
    s.add_argument("text")
    s.add_argument("--stop-order", action="store_true")
    s.add_argument("--why", default="")
    reopen = sub.add_parser("reopen", help="move a closed card out of Done without sending a message")
    reopen.add_argument("thread")
    c = sub.add_parser("context-conversation", help="read one orchestrator conversation (GET, read-only)")
    c.add_argument("conversation_id")
    c.add_argument("--turn", default="")
    c.add_argument("--limit", type=int, default=20)
    c.add_argument("--before", default="")
    k = sub.add_parser("driver-key")
    k.add_argument("name", help="the driver's name (lowercase letters, digits, dashes)")
    q = sub.add_parser("post")
    q.add_argument("path")
    q.add_argument("json", help='the body as JSON, or "-" for standard input')
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", a.via):
        print("--via is lowercase letters, digits and dashes (at most 32)", file=sys.stderr)
        return 2
    if a.cmd == "driver-key" and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", a.name):
        print("the name is lowercase letters, digits and dashes (at most 32)", file=sys.stderr)
        return 2
    if a.cmd == "send":
        text = read_stdin().rstrip("\r\n") if a.text == "-" else a.text     # "-": the text from standard input
        if a.text == "-" and not text.strip():
            print("standard input held no message", file=sys.stderr)
            return 2
        path, obj = "/api/send", {"thread": a.thread, "text": text, "by": "you"}
        if a.stop_order:
            obj["stop_order"] = True
            if a.why:
                obj["why"] = a.why
    elif a.cmd == "reopen":
        path, obj = "/api/status", {"thread": a.thread, "status": "need"}
    elif a.cmd == "post":
        path = api_path(a.path)
        if not path:
            print("path starts with /api/", file=sys.stderr)
            return 2
        try:
            obj = json.loads(read_stdin() if a.json == "-" else a.json)
        except ValueError as e:
            print(f"the body is not JSON: {e}", file=sys.stderr)
            return 2
    elif a.cmd == "context-conversation":
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", a.conversation_id) or (a.turn and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", a.turn)):
            print("the conversation and turn ids are letters, digits and _ . : - (at most 128)", file=sys.stderr)
            return 2
        query = urllib.parse.urlencode({k: v for k, v in (("turn", a.turn), ("limit", a.limit), ("before", a.before)) if v})
        path, obj = "/api/context/conversation/" + a.conversation_id + ("?" + query if query else ""), {}
    else:
        path, obj = "", {}
    own = os.environ.get("BOARD_RELAY_DRIVER_KEY", "").strip()      # a driver elsewhere holds only its own key
    key_file = pathlib.Path(a.data) / "runtime" / "relay-key"
    try:
        master = "" if (own and a.cmd != "driver-key") else key_file.read_text(encoding="utf-8").strip()
    except OSError:
        print(f"no relay key at {key_file}: the board makes it when it first needs it (start the board, or use the "
              "right --data / BOARD_DATA)", file=sys.stderr)
        return 2
    if a.cmd == "driver-key":
        print(driver_key(master, a.name))
        return 0
    secret = own or driver_key(master, a.via)
    reading = a.cmd == "context-conversation"                # a read: GET, signed over the empty body
    method = "GET" if reading else "POST"
    body = b"" if reading else json.dumps(obj).encode("utf-8")
    origin = f"http://127.0.0.1:{a.port}"
    req = urllib.request.Request(origin + path, data=None if reading else body, method=method, headers={   # noqa: S310 -- a fixed http://127.0.0.1 address
        **({} if reading else {"Content-Type": "application/json", "Origin": origin}),
        "X-Board-Relay": sign(secret, a.via, method, path, body)})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 -- a fixed http://127.0.0.1 address
            print(r.read().decode("utf-8", "replace"))
            return 0
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        notice = challenge_notice(text) if e.code == 409 else ""
        print(notice or f"HTTP {e.code}: {text}", file=sys.stderr)
        return 3 if notice else 1
    except OSError as e:
        print(f"the board does not answer on port {a.port}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

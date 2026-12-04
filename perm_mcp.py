"""Permission bridge for headless Claude Code runs.

Claude Code (claude -p --permission-prompt-tool mcp__board__approve) calls the
`approve` tool whenever a tool use needs permission. This MCP server (stdio,
JSON-RPC, one JSON object per line) writes the request to <BOARD_DIR>/pending/<id>.json
and asks the board for the answer at GET /api/perm/answer?id=<id>&proof=<secret>.

The secret is made per request and stays in this process's memory; the pending file
holds only its sha256. Other programs can read and write the data folder, but without
the secret they can't fetch or fake this request's answer.
"""
import hashlib
import http.client
import json
import os
import pathlib
import secrets
import sys
import time
import uuid
from urllib.parse import urlencode

BOARD_DIR = pathlib.Path(os.environ.get("BOARD_DIR", pathlib.Path(__file__).parent / "data"))
THREAD = os.environ.get("BOARD_THREAD", "?")
RUN = os.environ.get("BOARD_RUN", "?")
PORT = int(os.environ.get("BOARD_PORT") or "7820")
PENDING = BOARD_DIR / "pending"
PENDING.mkdir(parents=True, exist_ok=True)

TOOL = {
    "name": "approve",
    "description": "Ask the person on the board to allow or deny a tool use.",
    "inputSchema": {
        "type": "object",
        "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
        "required": ["tool_name", "input"],
    },
}


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def fetch_answer(rid, proof):
    """The board's answer, or None while it waits (or while the board restarts)."""
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        c.request("GET", "/api/perm/answer?" + urlencode({"id": rid, "proof": proof}),
                  headers={"Host": f"127.0.0.1:{PORT}"})
        r = c.getresponse()
        data = r.read()
        c.close()
    except OSError:
        return None
    if r.status != 200:
        return None
    try:
        ans = json.loads(data)
    except ValueError:
        return None
    return ans if ans.get("answered") else None


def ask(args, wait=0.5):
    rid = uuid.uuid4().hex[:12]
    proof = secrets.token_urlsafe(32)
    req = {"id": rid, "thread": THREAD, "run": RUN, "tool": args.get("tool_name"), "input": args.get("input", {}),
           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "proof_sha256": hashlib.sha256(proof.encode()).hexdigest()}
    tmp = PENDING / (rid + ".tmp")
    tmp.write_text(json.dumps(req), encoding="utf-8")
    tmp.replace(PENDING / (rid + ".json"))
    while True:
        ans = fetch_answer(rid, proof)
        if ans:
            break
        time.sleep(wait)
    if ans.get("allow"):
        return {"behavior": "allow", "updatedInput": args.get("input", {})}
    return {"behavior": "deny", "message": ans.get("message") or "Denied by the person on the board."}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid, method = msg.get("id"), msg.get("method")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": msg.get("params", {}).get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "board", "version": "1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [TOOL]}})
        elif method == "tools/call":
            result = ask(msg.get("params", {}).get("arguments", {}))
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(result)}]}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})


if __name__ == "__main__":
    main()

"""Compare live HTTP schemas: uv run python tests/check_fleet_contract.py PATH_TO_BASE_WORKTREE.

Run the same probes in isolated interpreters so each imports only its own checkout.
"""
from __future__ import annotations

import ast
from contextlib import closing
import difflib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile


def shape(value):
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        # Ignore row count and ordering, retain every distinct element schema.
        return [json.loads(row) for row in sorted({json.dumps(shape(x), sort_keys=True) for x in value})]
    return type(value).__name__


def routes():
    """Require a successful probe for every route literal in either HTTP dispatcher."""
    found = set()
    for filename in ("board/web.py", "board/federation_http.py"):
        tree = ast.parse(Path(filename).read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef) or not fn.name.startswith("do_"):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    path = node.value
                    if path.startswith(("/api/fleet/", "/remote/v1/")):
                        if path == "/remote/v1/threads/":
                            path += "T1/messages"
                        found.add(f"{fn.name[3:]} {path}")
    return found


def probe():
    sys.path[:0] = [str(Path.cwd() / "tests"), str(Path.cwd())]
    import test_federation as fed
    import real_post
    from board import config, federation, web

    kid, private, public = fed.generate_keypair(issuer="master")
    _, node_key, node_public = fed.generate_keypair(issuer="node")
    token = secrets.token_hex()
    _, server, _, url = fed._start_vps_node(
        config.DATA, "node", kid, public, enable_quota=True,
        node_private_key_b64=node_key, gateway_auth_token=token,
    )
    results = {}
    covered = set()

    def record(label, status, body, expected=200):
        assert status == expected, (label, status, shape(body))
        results[label] = [status, shape(body)]
        if status == 200:
            covered.add(label.split(" #")[0])

    def remote(path, payload=None, expected=200, case=""):
        method = "POST" if payload is not None else "GET"
        raw = json.dumps(payload).encode() if payload is not None else b""
        headers = {fed.HEADER: fed.sign_request(private, kid, "node", method, path, raw),
                   "Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as conn:
            conn.request(method, path, raw, headers)
            response = conn.getresponse()
            body = json.loads(response.read())
            if "result" in body and "boardResult" in body["result"]:
                body["decodedResult"] = json.loads(body["result"]["boardResult"])
            record(f"{method} {path}{case}", response.status, body, expected)

    try:
        remote("/remote/v1/commands", {"op": "thread.create", "thread_id": "T1", "request_id": "create",
                                        "expected_rev": 0, "payload": {"title": "contract"}})
        remote("/remote/v1/commands", {}, 400, " #invalid")
        for path in ("health", "changes", "threads/T1/messages", "metrics", "quota", "gateway/ready"):
            remote("/remote/v1/" + path)
        remote("/remote/v1/threads/missing/messages", expected=404)
        remote("/remote/v1/changes?after=bad", expected=400)
        operation = "board.changes.pull"
        recipient = server.expected_recipient_id
        for route in ("deliver", "v1/messages"):
            packet = fed.sign_envelope(private, kid, "node", {"op": "changes.pull"},
                                       operation=operation, recipient_id=recipient, idempotency_key=route)
            if route == "deliver":
                data = {"recipient_id": recipient, "idempotency_key": route, "payload": packet}
            else:
                data = {"recipientId": recipient, "messageId": route, "input": {"packet": json.dumps(packet)}}
            remote("/remote/v1/gateway/" + route, {"operation": operation, **data})
            remote("/remote/v1/gateway/" + route, {}, 400, " #invalid")

        post = real_post.poster(web)
        try:
            path = "/api/fleet/threads"
            code, body, _ = post.request(path)
            record("GET " + path, code, body)
            config.SETTINGS_FILE.write_text(json.dumps({"federation": {
                "mode": "master", "board_id": "master",
                "peers": {"node": {"url": url, "key_id": kid, "peer_public_key_b64": node_public}},
            }}), encoding="utf-8")
            federation.save_runtime_credentials({"peers": {"node": {"private_key_b64": private}}})
            runtime = federation.start_if_enabled()
            assert runtime is not None
            runtime.mirror.sync_peer("node")
            code, body, _ = post.request(path)
            record("GET " + path + " #master", code, body)
            assert body["threads"] and len(body["nodes"]) == 2
        finally:
            federation.stop_active()
            post.stop()
    finally:
        server.shutdown()
        server.server_close()
    assert covered == routes(), covered ^ routes()
    return results


def snapshot(root):
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "snapshot.json"
        subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "--probe", str(output)],
                       env={**os.environ, "BOARD_SETTINGS": str(Path(tmp) / "settings.json"), "TMPDIR": tmp},
                       cwd=root, check=True, timeout=90)
        return output.read_text(encoding="utf-8").splitlines()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        Path(sys.argv[2]).write_text(json.dumps(probe(), sort_keys=True, indent=2), encoding="utf-8")
    elif len(sys.argv) == 2:
        base = snapshot(sys.argv[1])
        current = snapshot(Path(__file__).resolve().parents[1])
        if base != current:
            raise SystemExit("\n".join(difflib.unified_diff(base, current, "base", "current", lineterm="")))
        print("Matched HTTP statuses and JSON shapes:", *json.loads("\n".join(current)), sep="\n")
    else:
        raise SystemExit(__doc__)

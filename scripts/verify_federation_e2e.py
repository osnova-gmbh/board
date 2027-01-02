"""Live boundary checks. Run with uv run python -I scripts/verify_federation_e2e.py."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def request(conn, path, body=None, token="", expected=200):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    with closing(conn):
        conn.request("GET" if body is None else "POST", path,
                     None if body is None else json.dumps(body), headers)
        response = conn.getresponse()
        if response.status != expected:
            raise RuntimeError(f"{path} returned {response.status}, expected {expected}")
        return json.load(response)


def local(port):
    return HTTPConnection("127.0.0.1", port, timeout=8)


def wait_until(check):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.25)
    raise TimeoutError("Board did not become ready")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def federation():
    from playwright.sync_api import sync_playwright
    from board.federation_crypto import generate_keypair
    from verify_federation_master_dispatch_live import prove

    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))

        def launch(name, config, keys, entry):
            data = root / name
            runtime = data / "runtime"
            runtime.mkdir(parents=True)
            keyfile = runtime / "federation-keys.json"
            keyfile.touch(mode=0o600)
            keyfile.write_text(json.dumps(keys))
            settings = data / "board-settings.json"
            settings.write_text(json.dumps(dict(ci_watch=False, settle_routine=False, federation=config)))
            port = free_port()
            env = dict(PATH=os.environ["PATH"], HOME=str(data), BOARD_PORT=str(port), BOARD_DATA=str(data),
                       BOARD_DATA_DIR=str(data), BOARD_SETTINGS=str(settings), BOARD_NO_BROWSER="1",
                       BOARD_DOTENV="0", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0", BOARD_SWEEP_AFTER_S="3600",
                       BOARD_NAME=name)
            log = stack.enter_context((data / "server.log").open("wb"))
            proc = subprocess.Popen([sys.executable, "-I", entry], cwd=ROOT, env=env, stdout=log, stderr=log)
            stack.callback(stop, proc)

            def ready():
                if proc.poll() is not None:
                    raise RuntimeError(f"{name} exited with {proc.returncode}")
                return request(local(port), "/healthz")["ok"]

            wait_until(ready)
            return port

        kid, private, public = generate_keypair(issuer="board-1")
        peers = {}
        for node in ("board-4", "board-3"):
            _, secret, key = generate_keypair(issuer=node)
            port = free_port()
            trust = dict(key_id=kid, issuer_board="board-1", public_key_b64=public, role="master")
            launch(node, dict(mode="node", board_id=node, remote_port=port, trusted_keys=[trust]),
                   dict(node_private_key_b64=secret), "scripts/federation_proof_peer.py")
            wait_until(lambda port=port: request(local(port), "/remote/v1/health", expected=401)["error"])
            peers[node] = dict(url=f"http://127.0.0.1:{port}", key_id=kid, peer_public_key_b64=key)
        master = launch("board-1", dict(mode="master", board_id="board-1", peers=peers,
                                       outbox_interval_s=0.2, poll_interval_s=0.3),
                        dict(peers={name: dict(private_key_b64=private) for name in peers}), "server.py")

        # Dispatch requires a real browser process owning the same-origin socket.
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(executable_path=shutil.which("chromium"))
        stack.callback(browser.close)
        page = browser.new_page()
        page.goto(f"http://127.0.0.1:{master}/login")

        def api(path, body=None):
            code, reply = page.evaluate("""async ([path, body]) => {
                const response = await fetch(path, body === null ? {} : {
                    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
                })
                return [response.status, await response.json()]
            }""", [path, body])
            if code != (200 if body is None else 202):
                raise RuntimeError(f"{path} returned {code}")
            return reply

        wait_until(lambda: api("/api/fleet/threads")["summary"]["boards_healthy"] == 3)
        receipt: dict[str, object] = {"id": uuid.uuid4().hex, "jobs": []}
        prove(api, list(peers), receipt, timeout=45)
        receipt["unsigned_health_status"] = 401
        return receipt


def container():
    image = "board:verify-" + uuid.uuid4().hex
    build = ["docker", "build", "-t", image]
    if ca := os.getenv("BOARD_BUILD_CA"):
        build += ["--secret", "id=ca,src=" + ca]
    token = secrets.token_hex(32)
    with ExitStack() as stack:
        subprocess.run([*build, "."], cwd=ROOT, check=True, stdout=sys.stderr)
        stack.callback(subprocess.run, ["docker", "image", "rm", image], stdout=sys.stderr)
        cid = subprocess.check_output(
            ["docker", "run", "-d", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "-p", "127.0.0.1::7820", "-e", "BOARD_MOBILE_BEARER_TOKEN", image],
            env={**os.environ, "BOARD_MOBILE_BEARER_TOKEN": token}, text=True).strip()
        stack.callback(subprocess.run, ["docker", "rm", "-fv", cid], stdout=sys.stderr)
        uid = subprocess.check_output(["docker", "exec", cid, "id", "-u"], text=True).strip()
        if uid != "10001":
            raise RuntimeError("unexpected runtime UID")
        port = int(subprocess.check_output(["docker", "port", cid, "7820/tcp"], text=True).split(":")[-1])
        wait_until(lambda: request(local(port), "/healthz")["ok"])
        result = request(local(port), "/api/threads/new",
                         {"first_message": "Container smoke test", "cloud": False, "cwd": "/data"}, token)
        if not result.get("ok") or not result.get("thread"):
            raise RuntimeError("missing thread receipt")
        return dict(uid=uid, healthz=True, thread=result["thread"])


def agent_box():
    endpoint = urlsplit(os.getenv("AGENT_BOX_URL", "http://agent-box:8000/v1"))
    host = endpoint.hostname
    if not host or endpoint.scheme not in ("http", "https") or endpoint.username or endpoint.query or endpoint.fragment:
        raise ValueError("invalid AGENT_BOX_URL")
    diagnostic = "CLI unavailable"
    if shutil.which("tailscale"):
        ping = subprocess.run(["tailscale", "ping", "--c=1", "--timeout=5s", "--", host],
                              capture_output=True, timeout=10)
        diagnostic = "reachable" if not ping.returncode else "ping failed"
    print("Tailscale", diagnostic, file=sys.stderr)
    client = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection

    def call(path, body=None):
        start = time.monotonic()
        result = request(client(host, endpoint.port, timeout=30), endpoint.path.rstrip("/") + path,
                         body, os.getenv("AGENT_BOX_KEY", ""))
        return result, round((time.monotonic() - start) * 1000)

    listing, list_ms = call("/models")
    models = [item["id"] for item in listing["data"] if item.get("id")]
    model = os.getenv("AGENT_BOX_MODEL") or next(iter(models), "")
    if model not in models:
        raise ValueError("no matching model")
    response, chat_ms = call("/chat/completions", dict(model=model, max_tokens=32,
                             messages=[dict(role="user", content="Reply with OK")]))
    if not response["choices"][0]["message"]["content"].strip():
        raise ValueError("empty completion")
    return dict(models=models, model=model, list_ms=list_ms, chat_ms=chat_ms, tailscale=diagnostic)


def main():
    checks = {"federation": federation, "container": container, "agent-box": agent_box}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=checks, action="append")
    failed = False
    args = parser.parse_args()
    for name in args.only or checks:
        try:
            print(json.dumps({name: checks[name]()}), flush=True)
        except Exception as exc:
            failed = True
            print(json.dumps({name: {"failed": type(exc).__name__, "detail": str(exc)}}), flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

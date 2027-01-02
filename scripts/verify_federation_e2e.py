"""Live boundary checks. Run with uv run python -I scripts/verify_federation_e2e.py [check ...]."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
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
            raise RuntimeError(f"{path} returned HTTP {response.status}")
        return {} if path == "/healthz" else json.load(response)


def local(port):
    return HTTPConnection("127.0.0.1", port, timeout=8)


def wait(ready):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if ready():
                return
        except (OSError, HTTPException):
            pass
        time.sleep(0.25)
    raise TimeoutError("Board readiness")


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

    master = "board-1"
    kid, private, public = generate_keypair(issuer=master)
    peers = {}
    ports = set()

    def free_port():
        while True:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                if port not in ports:
                    ports.add(port)
                    return port

    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))

        def start(name, settings, keys, entry):
            data = root / name
            (data / "runtime").mkdir(parents=True)
            keyfile = data / "runtime/federation-keys.json"
            keyfile.touch(mode=0o600)
            keyfile.write_text(json.dumps(keys))
            (data / "board-settings.json").write_text(json.dumps({
                "ci_watch": False, "settle_routine": False, "federation": {"board_id": name, **settings}}))
            port = free_port()
            env = dict(PATH=os.environ["PATH"], HOME=str(data), BOARD_PORT=str(port), BOARD_DATA=str(data),
                       BOARD_DATA_DIR=str(data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0", BOARD_DOTENV="0",
                       BOARD_CLEANUP="0", BOARD_SWEEP_AFTER_S="3600")
            proc = subprocess.Popen([sys.executable, "-I", entry], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
            stack.callback(stop, proc)

            def healthy():
                if proc.poll() is not None:
                    raise RuntimeError(f"{name} exited with {proc.returncode}")
                return request(local(port), "/healthz") == {}

            wait(healthy)
            return port

        for name in ("board-4", "board-5"):
            _, secret, pub = generate_keypair(issuer=name)
            remote = free_port()
            trust = dict(key_id=kid, issuer_board=master, public_key_b64=public, role="master")
            start(name, dict(mode="node", remote_port=remote, trusted_keys=[trust]),
                  dict(node_private_key_b64=secret), "scripts/federation_proof_peer.py")
            peers[name] = dict(url=f"http://127.0.0.1:{remote}", key_id=kid, peer_public_key_b64=pub)
        port = start(master, dict(mode="master", peers=peers, poll_interval_s=0.3, outbox_interval_s=0.2),
                     {"peers": {n: dict(private_key_b64=private) for n in peers}}, "server.py")

        # Dispatch requires a same-origin browser whose socket Board can verify.
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(executable_path=shutil.which("chromium"))
        stack.callback(browser.close)
        page = browser.new_page()
        page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")

        def api(path, body=None):
            status, result = page.evaluate("""async ([path, body]) => {
                const response = await fetch(path, {signal: AbortSignal.timeout(8000),
                    ...(body ? {method: "POST", headers: {"Content-Type": "application/json"},
                                body: JSON.stringify(body)} : {})});
                return [response.status, await response.json()];
            }""", [path, body])
            if status != (200 if body is None else 202):
                raise RuntimeError(f"{path} returned {status} {result.get('error')}")
            return result

        wait(lambda: api("/api/fleet/threads").get("summary", {}).get("boards_healthy") == 3)
        receipt = {"id": uuid.uuid4().hex, "jobs": []}
        prove(api, list(peers), receipt, 45)
        print(json.dumps(receipt), flush=True)


def container():
    def docker(*args, **kwargs):
        return subprocess.check_output(["docker", *args], cwd=ROOT, text=True, **kwargs).strip()

    image = "board-e2e:" + uuid.uuid4().hex
    ca = os.getenv("BOARD_BUILD_CA")
    flags = ["--secret", "id=ca,src=" + ca] if ca else []
    docker("build", *flags, "-t", image, ".")
    with ExitStack() as stack:
        stack.callback(docker, "image", "rm", image)
        key = "BOARD_MOBILE_BEARER_TOKEN"
        token = secrets.token_hex(32)
        cid = docker("run", "-d", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     "-p", "127.0.0.1::7820", "-e", key, image, env={**os.environ, key: token})
        stack.callback(docker, "rm", "-fv", cid)
        port = int(docker("port", cid, "7820/tcp").split(":")[-1])
        wait(lambda: request(local(port), "/healthz") == {})
        uid = docker("exec", cid, "id", "-u")
        if int(uid) == 0:
            raise RuntimeError("root container")
        result = request(local(port), "/api/threads/new", {
            "first_message": "Container smoke test", "start_when": [{"at": "2099-01-01T00:00"}]}, token)
        if not (result["ok"] and result["thread"] and result["waiting"]):
            raise RuntimeError("no waiting thread")
        print(f"uid={uid} /healthz=200 /api/threads/new=200 {result['thread']}")


def inference():
    url = urlsplit(os.getenv("AGENT_BOX_URL", "http://agent-box:8000/v1"))
    host = url.hostname
    if not host or url.scheme not in ("http", "https") or url.username or url.query or url.fragment:
        raise ValueError("expected an HTTP(S) inference base URL")
    if shutil.which("tailscale"):
        ping = subprocess.run(["tailscale", "ping", "--c=1", "--timeout=4s", host], timeout=10)
        print("tailscale ping exit", ping.returncode)
    else:
        print("tailscale CLI unavailable")
    conn = HTTPSConnection if url.scheme == "https" else HTTPConnection

    def call(path, body=None):
        start = time.monotonic()
        result = request(conn(host, url.port, timeout=30), url.path.rstrip("/") + path, body,
                         os.getenv("AGENT_BOX_API_KEY", ""))
        print(path, round((time.monotonic() - start) * 1000), "ms")
        return result

    models = [m["id"] for m in call("/models")["data"]]
    print(json.dumps(models))
    model = os.getenv("AGENT_BOX_MODEL") or next(iter(models), None)
    if not model or model not in models:
        raise RuntimeError("model unavailable")
    reply = call("/chat/completions", dict(model=model, messages=[dict(role="user", content="Reply OK")],
                                            max_tokens=16, stream=False))
    if not reply["choices"][0]["message"]["content"].strip():
        raise RuntimeError("empty completion")


def main():
    checks = {"federation": federation, "container": container, "inference": inference}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checks", nargs="*", metavar="federation|container|inference")
    failed = False
    selected = parser.parse_args().checks or list(checks)
    if set(selected) - checks.keys():
        parser.error("unknown check")
    for name in selected:
        try:
            checks[name]()
        except Exception as exc:
            print(f"FAIL {name}: {type(exc).__name__} {exc}", flush=True)
            failed = True
        else:
            print(f"PASS {name}", flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

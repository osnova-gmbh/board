"""Run with uv run python -I scripts/verify_keyvault_keyhole_e2e.py akv://VAULT/CANARY.

Use a dedicated random ASCII canary and an authenticated az CLI. Reads only.
"""
import argparse
import http.client
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def check(ok: bool) -> None:
    if not ok:
        raise RuntimeError("verification failed")


def verify(root: Path, ref: str, runner=None) -> None:
    from board import db, fleet_secrets, keyhole, resources

    check(ref.startswith("akv://"))
    normalized = resources.validate_secret_ref(ref)
    vault, name = normalized.removeprefix("akv://").split("/")
    expected_value = None
    if runner is None:
        expected_value = fleet_secrets.KeyVaultSource(vault).get_active(name).reveal().encode()
    hits: list[bytes] = []
    observed: list[bytes] = []

    class Target(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            value = self.headers["Authorization"].removeprefix("Bearer ")
            hits.append(value.encode())
            self.send_response(500)
            self.send_header("X-Echo", value)
            self.end_headers()
            self.wfile.write(value.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Target) as target:
        worker = threading.Thread(target=target.serve_forever, daemon=True)
        worker.start()
        try:
            host = f"127.0.0.1:{target.server_port}"
            store = db.SqliteBoardStore(root / "board.db")
            resources.upsert_resource(store, {
                "resource_id": "probe", "kind": "api_service", "name": "Probe",
                "uri": f"http://{host}", "secret_ref": ref, "allowed_hosts": [host],
            })
            grant, lease = resources.issue_grant(
                store, principal_id="thread-a", resource_id="probe", capability="keyhole:proxy",
                allowed_hosts=[host], allowed_methods=["GET"], allowed_paths=["/v1/*"], ttl_seconds=60,
            )
            resolver = None
            if runner:
                resolver = keyhole.SecretResolver(
                    vault_factory=lambda name: fleet_secrets.KeyVaultSource(name, runner=runner),
                    cache_ttl_s=0,
                )
            audit = root / "audit.jsonl"
            proxy = keyhole.KeyholeProxy(store, resolver, audit_log_path=audit)
            with keyhole.KeyholeServer(proxy, host="127.0.0.1", port=0) as server:
                other, _ = resources.issue_grant(store, principal_id="thread-b", resource_id="probe")
                def request(thread: str, expected: int, proof: str = grant["thread_proof"]) -> None:
                    env = {"LEASE": lease, "PROOF": proof, "THREAD": thread, "PORT": str(server.port)}
                    for key in ("SystemRoot", "WINDIR"):
                        if key in os.environ:
                            env[key] = os.environ[key]
                    result = subprocess.run(
                        [sys.executable, "-I", __file__, "--worker"], env=env,
                        capture_output=True, timeout=160,
                    )
                    check(result.returncode == expected and not result.stderr)
                    observed.extend([result.stdout, result.stderr, repr(env).encode()])

                request("thread-b", 3, other["thread_proof"])
                request("thread-a", 3, other["thread_proof"])
                request("", 3, "")
                check(not hits)
                request("thread-a", 5)
                check(len(hits) == 1 and bool(hits[0]))
                if expected_value is not None:
                    check(hits[0] == expected_value)
                if runner:
                    request("thread-a", 2)
                    check(len(hits) == 1)
                check(all(hits[0] not in data for data in observed))
                check(bool(audit.read_bytes()))
                check((root / "board.db").is_file())
                for path in root.glob("*"):
                    if path.is_file():
                        data = path.read_bytes()
                        check(hits[0] not in data and grant["thread_proof"].encode() not in data)
        finally:
            target.shutdown()
            worker.join()


def client() -> int:
    conn = http.client.HTTPConnection("127.0.0.1", int(os.environ["PORT"]), timeout=150)
    try:
        headers = {"X-Keyhole-Lease": os.environ["LEASE"]}
        if os.environ.get("THREAD"):
            headers["X-Keyhole-Thread"] = os.environ["THREAD"]
        if os.environ.get("PROOF"):
            headers["X-Keyhole-Proof"] = os.environ["PROOF"]
        conn.request("GET", "/svc/probe/v1/check", headers=headers)
        response = conn.getresponse()
        sys.stdout.buffer.write(repr(response.getheaders()).encode() + response.read())
        return {403: 3, 500: 5, 502: 2}[response.status]
    finally:
        conn.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        sys.exit(client())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", nargs="?")
    parser.add_argument("--local", action="store_true", help="use a generated canary and simulated CLI responses")

    args = parser.parse_args()
    if args.local == bool(args.reference):
        parser.error("choose --local or an akv:// reference")

    responses = iter([True])

    def local_run(argv):
        if not next(responses, False):
            return subprocess.CompletedProcess(argv, 1, "", "SecretNotFound")
        payload = json.dumps([secrets.token_hex(32), True, None, None])
        return subprocess.CompletedProcess(argv, 0, payload, "")

    with tempfile.TemporaryDirectory() as directory:
        os.environ["BOARD_DATA"] = directory
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        try:
            if args.local:
                verify(Path(directory), "akv://probe-vault/canary", local_run)
            else:
                verify(Path(directory), args.reference)
        except Exception:
            sys.exit("Keyhole verification failed")
        print("Keyhole verification passed")

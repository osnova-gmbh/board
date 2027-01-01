"""Run with uv run python -I scripts/verify_keyvault_keyhole_e2e.py akv://VAULT/CANARY.

Use a dedicated random ASCII canary and an authenticated az CLI. Reads only.
"""
import argparse
import http.client
import os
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

    hits: list[bytes] = []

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
            _, lease = resources.issue_grant(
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
                def request(thread: str, expected: int) -> None:
                    env = {"LEASE": lease, "THREAD": thread, "PORT": str(server.port)}
                    for key in ("SystemRoot", "WINDIR"):
                        if key in os.environ:
                            env[key] = os.environ[key]
                    result = subprocess.run(
                        [sys.executable, "-I", __file__, "--worker"], env=env,
                        capture_output=True, timeout=160,
                    )
                    check(result.returncode == expected and not result.stderr)
                    if hits:
                        check(hits[0] not in result.stdout + repr(env).encode())

                request("thread-b", 3)
                check(not hits)
                request("thread-a", 5)
                check(len(hits) == 1 and bool(hits[0]))
                if runner:
                    request("thread-a", 2)
                    check(len(hits) == 1)
                check(bool(audit.read_bytes()))
                for path in root.glob("*"):
                    if path.is_file():
                        check(hits[0] not in path.read_bytes())
        finally:
            target.shutdown()
            worker.join()


def client() -> int:
    conn = http.client.HTTPConnection("127.0.0.1", int(os.environ["PORT"]), timeout=150)
    try:
        conn.request("GET", "/svc/probe/v1/check", headers={
            "X-Keyhole-Lease": os.environ["LEASE"], "X-Keyhole-Thread": os.environ["THREAD"],
        })
        response = conn.getresponse()
        sys.stdout.buffer.write(repr(response.getheaders()).encode() + response.read())
        return {403: 3, 500: 5, 502: 2}[response.status]
    finally:
        conn.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        sys.exit(client())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        os.environ["BOARD_DATA"] = directory
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        try:
            verify(Path(directory), args.reference)
        except Exception:
            sys.exit("Keyhole verification failed")
        print("Keyhole verification passed")

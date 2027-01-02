"""Five-VPS live fleet trial: a Master runtime and five VPS boards as separate processes.

Each VPS has its own disk SQLite and real /remote/v1 listener (node.py). vps-1..3 are reached directly;
vps-4 and vps-5 each sit behind their own real cogit-messaging gateway process. Faults are real:
SIGKILL of a VPS, a gateway-fronted VPS exiting after commit before the ack, and a stale expected_rev.

    COGIT_GATEWAY_BIN_DIR=<dir with cogit-messaging and token-fixture> \
        .venv/bin/python -I scripts/federation_live_trial/fleet5.py

This trial checks transport and recovery below the Master HTTP API. For dispatch, live
steering, cancellation and PR rollup through the page routes, run
    uv run pytest tests/test_federation_fleet.py::test_dispatched_runners_complete_and_take_live_controls

Exits 0 only when every check passes.
"""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

REPO = Path(os.environ.get("BOARD_REPO") or Path(__file__).resolve().parents[2])
sys.path.insert(0, str(REPO))
BIN = Path(os.environ["COGIT_GATEWAY_BIN_DIR"])
D = Path(tempfile.mkdtemp(prefix="fed-fleet5-"))
os.environ["BOARD_DATA"] = str(D / "master-data")
from board import federation  # noqa: E402
from board.db import SqliteBoardStore  # noqa: E402
from board import federation_hpke as hpke  # noqa: E402
from board.federation_crypto import generate_keypair  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))      # python -I leaves the script's own folder off sys.path
from verdict import exit_code, summary  # noqa: E402

R: list[bool] = []
EXPECTED_CHECKS = 10         # the check(...) calls below: fewer that ran is a failed trial


def check(n, ok, d=""):
    R.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {n}" + (f" — {d}" if d else ""), flush=True)


def wait_for(fn, t=25):
    end = time.monotonic() + t
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.1)
    return bool(fn())


def _ready(p, what, log=None):
    """Fail loudly unless the child printed its JSON ready line and is still running."""
    line = p.stdout.readline() if p.stdout is not None else ""
    try:
        ok = isinstance(json.loads(line), dict) and p.poll() is None
    except ValueError:
        ok = False
    if not ok:
        tail = Path(log).read_text(errors="replace")[-2000:] if log and Path(log).exists() else ""
        raise RuntimeError(f"{what} did not start (exit={p.poll()}): {line!r}\n{tail}")


_USED_PORTS: set[int] = set()


def free_port():
    """A loopback port no other process in this trial was given (the OS may hand a just-closed port out again)."""
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        if p not in _USED_PORTS:
            _USED_PORTS.add(p)
            return p


BOARDS = [f"vps-{i}" for i in range(1, 6)]
GW = {"vps-4", "vps-5"}
hybrid = {b: hpke.generate_keys() for b in BOARDS}
mk, mpriv, mpub = generate_keypair(issuer="master")
keys = {b: generate_keypair(issuer=b) for b in BOARDS}
ports = {b: free_port() for b in BOARDS}
gw_ports = {b: free_port() for b in GW}
trusted = [{"key_id": mk, "issuer_board": "master", "public_key_b64": mpub, "role": "master"}]
procs: dict[str, subprocess.Popen[str]] = {}
flags = {b: D / f"{b}.crash" for b in BOARDS}


def start_node(b):
    cfg = {
        "db": str(D / f"{b}.db"),
        "board_id": b,
        "port": ports[b],
        "trusted_keys": trusted,
        "hpke_private_key": hybrid[b][0], "node_private_key_b64": keys[b][1],
        "crash_after_commit_flag": str(flags[b]),
    }
    if b in GW:
        cfg["gateway_auth_token"] = f"backend-{b}"
    p = subprocess.Popen(
        [sys.executable, "-I", str(REPO / "scripts/federation_live_trial/node.py"), json.dumps(cfg)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "BOARD_REPO": str(REPO)},
    )
    _ready(p, f"node {b}")
    procs[b] = p


fixture = BIN / "token-fixture"


def w(name, v):
    p = D / name
    p.write_text(json.dumps(v))
    return str(p)


subprocess.run([fixture, "keys", "-private", D / "gk.json", "-jwks", D / "jwks.json"], check=True, timeout=10)
jwt = subprocess.check_output(
    [
        fixture,
        "sign",
        "-key",
        D / "gk.json",
        "-claims",
        json.dumps({"sub": "master", "iss": "interop", "aud": "gateway", "exp": "+900", "iat": "-1"}),
    ],
    text=True,
).strip()
ops = [
    "board.command.thread.create",
    "board.command.thread.update",
    "board.command.thread.send",
    "board.changes.pull",
    "board.thread.messages",
    "board.quota.digest",
]
schema = {"type": "object", "properties": {"packet": {"type": "string"}}, "required": ["packet"], "additionalProperties": False}
ident = {"issuer": "interop", "subject": "master"}
principal = {"tenantId": "board", "principalId": "master"}


def start_gateway(b):
    rcpt = f"board:{b}"
    cfg = w(
        f"gw-{b}.json",
        {
            "host": "127.0.0.1",
            "port": gw_ports[b],
            "adminPort": free_port(),
            "publicBaseUrl": f"http://127.0.0.1:{gw_ports[b]}",
            "allowLoopback": True,
            "issuer": "interop",
            "audience": "gateway",
            "jwksFile": str(D / "jwks.json"),
            "bindingsFile": w(f"bind-{b}.json", [{**ident, **principal, "recipients": {rcpt: ops}}]),
            "registerFile": w(
                f"reg-{b}.json",
                [
                    {
                        **ident,
                        "company": "Trial",
                        "domain": "board.example.invalid",
                        "contractRef": "trial",
                        "domainVerification": {"method": "dns-txt", "verifiedBy": "trial", "verifiedAt": "2026-12-20"},
                        "technicalContact": "trial",
                        "status": "active",
                        "onboardedAt": "2026-12-20",
                    }
                ],
            ),
            "recipientFiles": [
                w(
                    f"rcpt-{b}.json",
                    {
                        "recipientId": rcpt,
                        "name": b,
                        "description": b,
                        "operations": [{"id": o, "description": o, "inputSchema": schema} for o in ops],
                    },
                )
            ],
            "backend": {
                "baseUrl": f"http://127.0.0.1:{ports[b]}/remote/v1/gateway",
                "allowLoopback": True,
                "readyPath": "/ready",
                "credentialsFile": w(f"cred-{b}.json", [{**principal, "tokenEnv": "GW_BACKEND_TOKEN"}]),
            },
            "limits": {
                "payloadBytes": 1048576,
                "maxPageSize": 10,
                "maxExpirySeconds": 300,
                "retentionSeconds": 600,
                "retryHorizonSeconds": 300,
                "maxAttempts": 3,
                "perCallerBacklog": 50,
                "deliveryConcurrency": 2,
                "requestConcurrency": 8,
                "requestTimeoutMs": 5000,
                "shutdownTimeoutMs": 1000,
                "readConcurrency": 4,
                "writeConcurrency": 4,
                "callerRatePerSecond": 100,
                "callerBurst": 100,
                "retryAfterSeconds": 1,
                "drainDelayMs": 100,
                "readinessIntervalMs": 500,
            },
            "tracing": {"endpoint": None, "sampleRatio": 1},
        },
    )
    p = subprocess.Popen(
        [BIN / "cogit-messaging", "-config", cfg],
        stdout=subprocess.PIPE,
        stderr=open(D / f"gw-{b}.log", "w"),
        text=True,
        env={**os.environ, "GW_BACKEND_TOKEN": f"backend-{b}"},
    )
    _ready(p, f"gateway for {b}", D / f"gw-{b}.log")
    procs[f"gw-{b}"] = p


for b in BOARDS:
    start_node(b)
for b in GW:
    start_gateway(b)
print("processes:", {k: p.pid for k, p in procs.items()}, flush=True)

federation.save_runtime_credentials(
    {"peers": {b: ({"private_key_b64": mpriv, "gateway_token": jwt} if b in GW else {"private_key_b64": mpriv}) for b in BOARDS}}
)
peers = {}
for b in BOARDS:
    base = {"hpke_public_key": hybrid[b][1], "key_id": mk, "peer_public_key_b64": keys[b][2], "timeout_s": 4}
    peers[b] = (
        {**base, "carrier": "cogit_gateway", "gateway_url": f"http://127.0.0.1:{gw_ports[b]}", "recipient_id": f"board:{b}"}
        if b in GW
        else {**base, "carrier": "direct", "url": f"http://127.0.0.1:{ports[b]}"}
    )
cfg = federation.load_config(
    {
        "enabled": True,
        "role": "master",
        "board_id": "master",
        "outbox_interval_s": 0.2,
        "poll_interval_s": 0.5,
        "base_backoff_s": 0.2,
        "max_backoff_s": 1.0,
        "peers": peers,
    }
)
master = SqliteBoardStore(D / "master.db")
rt = federation.FederationRuntime(cfg, master, reconcile_live_state=False)
rt.start()


def row(i):
    return master.get_outbox_item(i["delivery_id"]) or {}


def out(i):
    return row(i).get("outcome")


def db(b):
    return SqliteBoardStore(D / f"{b}.db")


def rev(b, t):
    found = db(b).get_thread(t)
    return found[1] if found else 0


def texts(b, t):
    return [m["text"] for m in db(b).read_thread_messages(t, limit=500)]


try:
    check(
        "Master loaded 5 peers (3 direct, 2 via real gateway)",
        len(cfg.peers) == 5,
        str({b: p.carrier for b, p in cfg.peers.items()}),
    )
    t0 = time.monotonic()
    items = [
        rt.outbox.enqueue(b, f"T-{b}", "thread.create", {"title": f"Job on {b}", "status": "open"}, expected_rev=0)
        for b in BOARDS
    ]
    items += [rt.outbox.enqueue(b, f"T-{b}", "thread.send", {"text": f"hello {b}"}, expected_rev=1) for b in BOARDS]
    ok = wait_for(lambda: all(out(i) == "acked" for i in items))
    check(
        "coordination: create+send acked on all 5 boards, in order",
        ok and all(rev(b, f"T-{b}") == 2 for b in BOARDS),
        f"{time.monotonic() - t0:.2f}s",
    )
    ok = wait_for(lambda: {r["board_id"] for r in master.list_remote_threads()} >= set(BOARDS))
    check("remote_threads mirror covers all 5 boards", ok, str(sorted({r["board_id"] for r in master.list_remote_threads()})))

    # Disconnect vps-2 (SIGKILL); the other four keep flowing.
    procs["vps-2"].kill()
    procs["vps-2"].wait()
    held = [rt.outbox.enqueue("vps-2", "T-vps-2", "thread.send", {"text": f"outage {i}"}, expected_rev=2 + i) for i in range(2)]
    t0 = time.monotonic()
    healthy = [
        rt.outbox.enqueue(b, f"T-{b}", "thread.send", {"text": "during vps-2 outage"}, expected_rev=2)
        for b in BOARDS
        if b != "vps-2"
    ]
    ok = wait_for(lambda: all(out(i) == "acked" for i in healthy))
    check("vps-2 down: the 4 healthy boards (incl. both gateway boards) still acked", ok, f"{time.monotonic() - t0:.2f}s")
    time.sleep(1.2)
    check("vps-2 items held, not dropped", all(out(i) in ("pending", "retry") for i in held), str([out(i) for i in held]))
    start_node("vps-2")
    ok = wait_for(lambda: all(out(i) == "acked" for i in held))
    check(
        "vps-2 restarted: held items delivered once, in order", ok and texts("vps-2", "T-vps-2")[-2:] == ["outage 0", "outage 1"]
    )

    # Commit-before-ack crash on a GATEWAY board (vps-4).
    flags["vps-4"].write_text("1")
    before = len(texts("vps-4", "T-vps-4"))
    c = rt.outbox.enqueue("vps-4", "T-vps-4", "thread.send", {"text": "commit then crash"}, expected_rev=rev("vps-4", "T-vps-4"))
    died = wait_for(lambda: procs["vps-4"].poll() is not None)
    check(
        "vps-4 (behind gateway) exited after commit, before ack",
        died
        and procs["vps-4"].returncode == 9
        and texts("vps-4", "T-vps-4").count("commit then crash") == 1
        and out(c) != "acked",
        f"master outcome={out(c)}",
    )
    start_node("vps-4")
    ok = wait_for(lambda: out(c) == "acked", 40)
    t4 = texts("vps-4", "T-vps-4")
    check(
        "vps-4 retry through gateway replays the receipt, no duplicate",
        ok and row(c).get("receipt", {}).get("replayed") is True and t4.count("commit then crash") == 1 and len(t4) == before + 1,
        f"outcome={out(c)}, replayed={row(c).get('receipt', {}).get('replayed')}",
    )

    # Stale expected_rev on a gateway board (vps-5).
    r5 = rev("vps-5", "T-vps-5")
    s = rt.outbox.enqueue("vps-5", "T-vps-5", "thread.update", {"title": "stale"}, expected_rev=1)
    wait_for(lambda: out(s) not in (None, "pending", "retry"))
    check(
        "stale expected_rev on vps-5 rejected via gateway, board unchanged",
        out(s) == "conflict"
        and rev("vps-5", "T-vps-5") == r5
        and db("vps-5").get_thread("T-vps-5")[0]["title"] == "Job on vps-5",
        f"outcome={out(s)}",
    )

    ok = wait_for(
        lambda: all(
            any(r["board_id"] == b and r.get("rev") == rev(b, f"T-{b}") for r in master.list_remote_threads()) for b in BOARDS
        )
    )
    check(
        "mirror caught up with all 5 boards after the faults",
        ok,
        str(sorted((r["board_id"], r.get("rev")) for r in master.list_remote_threads())),
    )
finally:
    rt.stop()
    for p in procs.values():
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
shutil.rmtree(D, ignore_errors=True)
print(f"\n{summary('FLEET-5 TRIAL', R, EXPECTED_CHECKS)}")
sys.exit(exit_code(R, EXPECTED_CHECKS))

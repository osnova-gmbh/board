"""Live local federation trial: Master runtime + 2 VPS processes (disk SQLite) + real cogit Go gateway.

The Master runs the production FederationRuntime (settings dict + 0600 runtime credentials, live outbox
and mirror loops). vps-a is a separate OS process reached directly over /remote/v1; vps-b is a separate
process reached through the real cogit-messaging binary. Faults are real: SIGKILL of a VPS, a VPS that
exits after its SQLite commit but before the ack, and SIGKILL of the gateway.

Build the gateway (see docs/persistence.md, "Running the Cogit carrier"), then:

    COGIT_GATEWAY_BIN_DIR=<dir with cogit-messaging and token-fixture> \
        .venv/bin/python -I scripts/federation_live_trial/trial.py

This trial checks transport and recovery below the Master HTTP API. For dispatch, live
steering, cancellation and PR rollup through the page routes, run
    uv run pytest tests/test_federation_fleet.py::test_dispatched_runners_complete_and_take_live_controls

Exits 0 only when every check passes.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

D = Path(tempfile.mkdtemp(prefix="fed-live-"))
os.environ["BOARD_DATA"] = str(D / "master-data")
HERE = Path(__file__).resolve().parent
BIN = Path(os.environ["COGIT_GATEWAY_BIN_DIR"])
REPO = Path(os.environ.get("BOARD_REPO") or Path(__file__).resolve().parents[2])
sys.path.insert(0, str(REPO))

from board import federation  # noqa: E402
from board.db import SqliteBoardStore  # noqa: E402
from board import federation_hpke as hpke  # noqa: E402
from board.federation_crypto import generate_keypair  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))      # python -I leaves the script's own folder off sys.path
from verdict import exit_code, summary  # noqa: E402

RESULTS: list[tuple[str, bool]] = []
EXPECTED_CHECKS = 18         # the checks below (S3 runs once per board): fewer that ran is a failed trial


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)


def wait_for(fn, timeout=20.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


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


hybrid = {b: hpke.generate_keys() for b in ("vps-a", "vps-b")}
mk, mpriv, mpub = generate_keypair(issuer="master")
_, a_priv, a_pub = generate_keypair(issuer="vps-a")
_, b_priv, b_pub = generate_keypair(issuer="vps-b")
trusted = [{"key_id": mk, "issuer_board": "master", "public_key_b64": mpub, "role": "master"}]
ports = {"vps-a": free_port(), "vps-b": free_port(), "gw": free_port()}
procs: dict[str, subprocess.Popen[str]] = {}


def start_node(board, priv, extra=None):
    cfg = {"db": str(D / f"{board}.db"), "board_id": board, "port": ports[board], "trusted_keys": trusted,
           "hpke_private_key": hybrid[board][0], "node_private_key_b64": priv, **(extra or {})}
    p = subprocess.Popen([sys.executable, "-I", str(HERE / "node.py"), json.dumps(cfg)], cwd=str(REPO),
                         stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(REPO)})
    if p.stdout is None:
        raise RuntimeError(f"{board} produced no stdout")
    ready = json.loads(p.stdout.readline())
    procs[board] = p
    return ready


crash_flag = D / "crash-after-commit.flag"
A_EXTRA = {"crash_after_commit_flag": str(crash_flag), "quota_spend_1h": 9.8}
B_EXTRA = {"gateway_auth_token": "backend-secret", "quota_spend_1h": 1.0}
print("nodes:", start_node("vps-a", a_priv, A_EXTRA), start_node("vps-b", b_priv, B_EXTRA), flush=True)

# ---- real cogit-messaging gateway in front of vps-b ----
fixture = BIN / "token-fixture"
def w(name, value):
    p = D / name
    p.write_text(json.dumps(value))
    return str(p)
subprocess.run([fixture, "keys", "-private", D / "gwkey.json", "-jwks", D / "jwks.json"], check=True, timeout=10)
claims = {"sub": "master", "iss": "interop", "aud": "gateway", "exp": "+900", "iat": "-1"}
jwt = subprocess.check_output([fixture, "sign", "-key", D / "gwkey.json", "-claims", json.dumps(claims)], text=True).strip()
ops = ["board.command.thread.create", "board.command.thread.update", "board.command.thread.send",
       "board.changes.pull", "board.thread.messages", "board.quota.digest"]
ident = {"issuer": "interop", "subject": "master"}
principal = {"tenantId": "board", "principalId": "master"}
schema = {"type": "object", "properties": {"packet": {"type": "string"}}, "required": ["packet"], "additionalProperties": False}
gw_cfg = w("gw.json", {
    "host": "127.0.0.1", "port": ports["gw"], "adminPort": free_port(), "publicBaseUrl": f"http://127.0.0.1:{ports['gw']}", "allowLoopback": True,
    "issuer": "interop", "audience": "gateway", "jwksFile": str(D / "jwks.json"),
    "bindingsFile": w("bind.json", [{**ident, **principal, "recipients": {"board:vps-b": ops}}]),
    "registerFile": w("reg.json", [{**ident, "company": "Trial", "domain": "board.example.invalid", "contractRef": "trial",
        "domainVerification": {"method": "dns-txt", "verifiedBy": "trial", "verifiedAt": "2026-12-20"},
        "technicalContact": "trial", "status": "active", "onboardedAt": "2026-12-20"}]),
    "recipientFiles": [w("rcpt.json", {"recipientId": "board:vps-b", "name": "Board", "description": "Board",
        "operations": [{"id": o, "description": o, "inputSchema": schema} for o in ops]})],
    "backend": {"baseUrl": f"http://127.0.0.1:{ports['vps-b']}/remote/v1/gateway", "allowLoopback": True, "readyPath": "/ready",
                "credentialsFile": w("cred.json", [{**principal, "tokenEnv": "GW_BACKEND_TOKEN"}])},
    "limits": {"payloadBytes": 1048576, "maxPageSize": 10, "maxExpirySeconds": 300, "retentionSeconds": 600,
               "retryHorizonSeconds": 300, "maxAttempts": 3, "perCallerBacklog": 50, "deliveryConcurrency": 2,
               "requestConcurrency": 8, "requestTimeoutMs": 5000, "shutdownTimeoutMs": 1000, "readConcurrency": 4,
               "writeConcurrency": 4, "callerRatePerSecond": 100, "callerBurst": 100, "retryAfterSeconds": 1,
               "drainDelayMs": 100, "readinessIntervalMs": 500},
    "tracing": {"endpoint": None, "sampleRatio": 1}})


def start_gateway():
    p = subprocess.Popen([BIN / "cogit-messaging", "-config", gw_cfg], stdout=subprocess.PIPE, text=True,
                         env={**os.environ, "GW_BACKEND_TOKEN": "backend-secret"})
    if p.stdout is None:
        raise RuntimeError("gateway produced no stdout")
    json.loads(p.stdout.readline())
    procs["gw"] = p
    return f"http://127.0.0.1:{ports['gw']}"


gw_url = start_gateway()
print("gateway:", gw_url, "pid", procs["gw"].pid, flush=True)

# ---- Master: production config path (settings dict + 0600 runtime credentials) and real runtime loops ----
federation.save_runtime_credentials({"peers": {"vps-a": {"private_key_b64": mpriv},
                                               "vps-b": {"private_key_b64": mpriv, "gateway_token": jwt}}})
cfg = federation.load_config({
    "enabled": True, "role": "master", "board_id": "master", "outbox_interval_s": 0.2, "poll_interval_s": 0.5,
    "base_backoff_s": 0.2, "max_backoff_s": 1.0, "quota_digest": {"enabled": True},
    "peers": {
        "vps-a": {"carrier": "direct", "url": f"http://127.0.0.1:{ports['vps-a']}", "key_id": mk, "hpke_public_key": hybrid["vps-a"][1], "peer_public_key_b64": a_pub, "timeout_s": 3, "quota_budget_usd": 10.0},
        "vps-b": {"carrier": "cogit_gateway", "gateway_url": gw_url, "key_id": mk, "hpke_public_key": hybrid["vps-b"][1], "peer_public_key_b64": b_pub,
                  "recipient_id": "board:vps-b", "timeout_s": 5, "quota_budget_usd": 10.0},
    },
})
check("Master config loads both peers from settings + runtime credentials", set(cfg.peers) == {"vps-a", "vps-b"})
master = SqliteBoardStore(D / "master.db")
rt = federation.FederationRuntime(cfg, master, reconcile_live_state=False)
rt.start()


def row(item):
    return master.get_outbox_item(item["delivery_id"]) or {}


def outcome(item):
    return row(item).get("outcome")


def acked(*items):
    return all(outcome(i) == "acked" for i in items)


def node_db(board):
    return SqliteBoardStore(D / f"{board}.db")


try:
    # S1 delivery over both carriers through the live outbox loop
    t0 = time.monotonic()
    a1 = rt.outbox.enqueue("vps-a", "TA", "thread.create", {"title": "Direct job", "status": "open"}, expected_rev=0)
    b1 = rt.outbox.enqueue("vps-b", "TB", "thread.create", {"title": "Gateway job", "status": "open"}, expected_rev=0)
    a2 = rt.outbox.enqueue("vps-a", "TA", "thread.send", {"text": "hello A"}, expected_rev=1)
    b2 = rt.outbox.enqueue("vps-b", "TB", "thread.send", {"text": "hello B"}, expected_rev=1)
    ok = wait_for(lambda: acked(a1, a2, b1, b2), 20)
    check("S1 commands delivered in order over direct HTTPS and the real Go gateway", ok,
          f"{time.monotonic()-t0:.2f}s; A rev={node_db('vps-a').get_thread('TA')[1]}, B rev={node_db('vps-b').get_thread('TB')[1]}")
    rb2 = row(b2)["receipt"]
    check("S1 gateway receipt is peer-signed and matches the command", bool(rb2.get("receipt_signature")) and rb2.get("op") == "thread.send")

    # S2 mirror via the live mirror loop (coalesced changes feed after=<seq>)
    def mirrored():
        rows = {(r["board_id"], r["thread_id"]): r for r in master.list_remote_threads()}
        return rows if ("vps-a", "TA") in rows and ("vps-b", "TB") in rows else None
    rows = wait_for(mirrored, 15)
    check("S2 remote_threads mirror shows both VPS threads", bool(rows),
          str({k: (v["title"], v.get("status")) for k, v in (rows or {}).items()}))

    # S2b opt-in fleet quota digests: fetched over both carriers, used to rebalance dispatch
    from board.federation_transport import CompositeTransport
    tr = CompositeTransport()
    da = tr.fetch_quota_digest(cfg.peers["vps-a"])
    db_ = tr.fetch_quota_digest(cfg.peers["vps-b"])
    sa = (da or {}).get("digest", da or {}).get("throttle_state")
    sb = (db_ or {}).get("digest", db_ or {}).get("throttle_state")
    check("S2b quota digests read live over direct (vps-a) and gateway (vps-b)", sa == "red" and sb == "green", f"vps-a={sa}, vps-b={sb}")
    wait_for(lambda: rt.quota.select_dispatch_target(cfg.peers, mirror=rt.mirror).get("board_id") == "vps-b", 10)
    disp = rt.dispatch_rebalanced("TQ", "thread.create", {"title": "Rebalanced", "status": "open"}, expected_rev=0)
    ok = wait_for(lambda: outcome(disp["delivery"]) == "acked", 20)
    check("S2b quota-aware dispatch avoids the red board and lands on vps-b", disp.get("board_id") == "vps-b" and ok
          and node_db("vps-b").get_thread("TQ") is not None and node_db("vps-a").get_thread("TQ") is None, f"target={disp.get('board_id')}")

    # S3 history on demand, paged, over both carriers
    more = [rt.outbox.enqueue(b, t, "thread.send", {"text": f"{t} m{i}"}, expected_rev=2 + i)
            for b, t in (("vps-a", "TA"), ("vps-b", "TB")) for i in range(2)]
    wait_for(lambda: acked(*more), 20)
    for b, t in (("vps-a", "TA"), ("vps-b", "TB")):
        p1 = rt.mirror.fetch_thread_history(b, t, limit=2)
        p2 = rt.mirror.fetch_thread_history(b, t, limit=2, before=p1["next_before"])
        texts = [m["text"] for m in p2["messages"] + p1["messages"]]
        check(f"S3 {b} history pages (2+1) via {'direct' if b == 'vps-a' else 'gateway'}",
              p1["has_more"] and not p2["has_more"] and texts == [f"hello {t[-1]}", f"{t} m0", f"{t} m1"], str(texts))

    # S4 stale expected_rev is rejected as a conflict, nothing written
    rev_before = node_db("vps-a").get_thread("TA")[1]
    s4 = rt.outbox.enqueue("vps-a", "TA", "thread.update", {"title": "stale"}, expected_rev=1)
    wait_for(lambda: outcome(s4) not in (None, "pending", "retry"), 10)
    check("S4 stale expected_rev rejected (409 conflict), VPS unchanged",
          outcome(s4) == "conflict" and node_db("vps-a").get_thread("TA")[1] == rev_before
          and node_db("vps-a").get_thread("TA")[0]["title"] == "Direct job", f"outcome={outcome(s4)}")

    # S5 disconnect vps-a (SIGKILL): vps-b keeps flowing, vps-a recovers in order on restart
    procs["vps-a"].kill()  # SIGKILL on POSIX
    procs["vps-a"].wait()
    rev = node_db("vps-a").get_thread("TA")[1]
    d1 = rt.outbox.enqueue("vps-a", "TA", "thread.send", {"text": "during outage 1"}, expected_rev=rev)
    d2 = rt.outbox.enqueue("vps-a", "TA", "thread.send", {"text": "during outage 2"}, expected_rev=rev + 1)
    t0 = time.monotonic()
    hb = rt.outbox.enqueue("vps-b", "TB", "thread.send", {"text": "healthy during outage"}, expected_rev=node_db("vps-b").get_thread("TB")[1])
    wait_for(lambda: acked(hb), 15)
    lat = time.monotonic() - t0
    check("S5 healthy vps-b acked while vps-a is down (no stall)", acked(hb) and lat < 5, f"{lat:.2f}s; vps-a items: {outcome(d1)}, {outcome(d2)}")
    time.sleep(1.5)
    check("S5 vps-a items held (not acked, not dropped) during outage", outcome(d1) in ("pending", "retry") and outcome(d2) in ("pending", "retry"),
          f"{outcome(d1)}, {outcome(d2)}; attempts={row(d1).get('attempts')}")
    start_node("vps-a", a_priv, A_EXTRA)
    ok = wait_for(lambda: acked(d1, d2), 20)
    msgs = [m["text"] for m in node_db("vps-a").read_thread_messages("TA", limit=50)]
    check("S5 vps-a restarted: queued items delivered exactly once, in order", ok and msgs[-2:] == ["during outage 1", "during outage 2"]
          and msgs.count("during outage 1") == 1, str(msgs[-3:]))

    # S6 crash after commit, before ack: VPS process dies holding a committed write
    crash_flag.write_text("1")
    rev = node_db("vps-a").get_thread("TA")[1]
    count_before = len(node_db("vps-a").read_thread_messages("TA", limit=500))
    c1 = rt.outbox.enqueue("vps-a", "TA", "thread.send", {"text": "committed then crashed"}, expected_rev=rev)
    died = wait_for(lambda: procs["vps-a"].poll() is not None, 15)
    committed = [m["text"] for m in node_db("vps-a").read_thread_messages("TA", limit=500)].count("committed then crashed")
    check("S6 vps-a died after committing, before acking", died and procs["vps-a"].returncode == 9 and committed == 1 and outcome(c1) != "acked",
          f"exit={procs['vps-a'].returncode}, committed copies={committed}, master outcome={outcome(c1)}")
    start_node("vps-a", a_priv, A_EXTRA)
    wait_for(lambda: acked(c1), 20)
    item = row(c1)
    texts = [m["text"] for m in node_db("vps-a").read_thread_messages("TA", limit=500)]
    check("S6 retry after restart replays the stored receipt: acked, replayed, no duplicate write",
          item["outcome"] == "acked" and item["receipt"].get("replayed") is True and texts.count("committed then crashed") == 1
          and len(texts) == count_before + 1, f"replayed={item['receipt'].get('replayed')}, copies={texts.count('committed then crashed')}")

    # S7 retry idempotency at the VPS inbox: same request_id sent again is a replay, not a second write
    dup = rt.outbox.enqueue("vps-a", "TA", "thread.send", {"text": "committed then crashed"}, expected_rev=rev, request_id=c1["request_id"])
    wait_for(lambda: outcome(dup) not in (None, "pending", "retry"), 10)
    texts = [m["text"] for m in node_db("vps-a").read_thread_messages("TA", limit=500)]
    check("S7 re-sent request_id is idempotent (no second message)", texts.count("committed then crashed") == 1,
          f"outcome={outcome(dup)}, replayed={(master.get_outbox_item(dup['delivery_id']) or {}).get('receipt', {}).get('replayed')}")

    # S8 gateway outage: vps-b items wait, vps-a keeps flowing, gateway restart drains vps-b
    procs["gw"].kill()  # SIGKILL on POSIX
    procs["gw"].wait()
    g1 = rt.outbox.enqueue("vps-b", "TB", "thread.send", {"text": "while gateway down"}, expected_rev=node_db("vps-b").get_thread("TB")[1])
    t0 = time.monotonic()
    ha = rt.outbox.enqueue("vps-a", "TA", "thread.send", {"text": "A while gateway down"}, expected_rev=node_db("vps-a").get_thread("TA")[1])
    wait_for(lambda: acked(ha), 15)
    check("S8 vps-a unaffected while the gateway is down", acked(ha), f"{time.monotonic()-t0:.2f}s; vps-b item: {outcome(g1)}")
    time.sleep(1.0)
    held = outcome(g1)
    start_gateway()
    ok = wait_for(lambda: acked(g1), 25)
    texts = [m["text"] for m in node_db("vps-b").read_thread_messages("TB", limit=500)]
    check("S8 gateway restarted: held vps-b item delivered exactly once", held != "acked" and ok and texts.count("while gateway down") == 1,
          f"held as {held}, then {outcome(g1)}")

    # S9 mirror reflects final state of both boards
    def final_mirror():
        rows = {(r["board_id"], r["thread_id"]): r for r in master.list_remote_threads()}
        a = rows.get(("vps-a", "TA"))
        b = rows.get(("vps-b", "TB"))
        return (a, b) if a and b and a.get("rev") == node_db("vps-a").get_thread("TA")[1] and b.get("rev") == node_db("vps-b").get_thread("TB")[1] else None
    fm = wait_for(final_mirror, 15)
    check("S9 mirror caught up with both VPS boards after all faults", bool(fm),
          str([(r["board_id"], r.get("rev")) for r in fm]) if fm else str([(r["board_id"], r.get("rev")) for r in master.list_remote_threads()]))
finally:
    rt.stop()
    for p in procs.values():
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()

oks = [ok for _, ok in RESULTS]
print(f"\n{summary('LIVE TRIAL', oks, EXPECTED_CHECKS)} (workdir {D})")
sys.exit(exit_code(oks, EXPECTED_CHECKS))

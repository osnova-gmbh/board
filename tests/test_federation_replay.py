"""Durable federation anti-replay: concurrency, restart survival and TTL pruning on real SQLite."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import time

from board import db
from board.federation_crypto import ReplayCache


def _store(tmp_path: Path) -> db.SqliteBoardStore:
    return db.SqliteBoardStore(tmp_path / "board.sqlite3")


def test_schema_has_composite_key_and_expiry_index(tmp_path: Path) -> None:
    store = _store(tmp_path)
    con = sqlite3.connect(store.path)
    try:
        cols = {r[1]: r[5] for r in con.execute("PRAGMA table_info(federation_replay_cache)")}
        assert cols["sender_id"] and cols["msg_id"] and not cols["expires_at"]
        idx = [r[1] for r in con.execute("PRAGMA index_list(federation_replay_cache)")]
        assert "federation_replay_cache_expires" in idx
    finally:
        con.close()


def test_replay_is_refused_and_expiry_reclaims(tmp_path: Path) -> None:
    cache = ReplayCache(_store(tmp_path), ttl=10, prune_interval=1e9)
    assert cache.claim("k.00000001", "n" * 20, now=100.0)
    assert not cache.claim("k.00000001", "n" * 20, now=105.0)
    assert cache.claim("k.00000002", "n" * 20, now=105.0)  # different sender, same msg id
    assert cache.claim("k.00000001", "n" * 20, now=110.0)  # expired, reclaimed without pruning


def test_replay_protection_survives_restart(tmp_path: Path) -> None:
    now = time.time()
    first = ReplayCache(_store(tmp_path))
    assert first.claim("k.00000001", "a" * 20, now=now)
    restarted = ReplayCache(_store(tmp_path))
    assert not restarted.claim("k.00000001", "a" * 20, now=now + 1)


def test_prune_removes_only_expired_rows(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cache = ReplayCache(store, ttl=10, prune_interval=1e9)
    for i in range(1200):
        assert cache.claim("k.00000001", f"old{i:016d}", now=100.0)
    assert cache.claim("k.00000001", "live" + "0" * 16, now=200.0)
    assert cache.prune(now=150.0) == 1200
    con = sqlite3.connect(store.path)
    try:
        assert con.execute("SELECT COUNT(*) FROM federation_replay_cache").fetchone()[0] == 1
    finally:
        con.close()
    assert not cache.claim("k.00000001", "live" + "0" * 16, now=201.0)


def test_background_prune_runs_off_the_claim_path(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cache = ReplayCache(store, ttl=1, prune_interval=0.0)
    assert cache.claim("k.00000001", "x" * 20, now=10.0)
    deadline = time.time() + 10
    tick = 0
    while time.time() < deadline:
        tick += 1
        assert cache.claim("k.00000001", f"t{tick:019d}", now=20.0 + tick * 0.0001)
        con = sqlite3.connect(store.path)
        try:
            gone = con.execute(
                "SELECT COUNT(*) FROM federation_replay_cache WHERE msg_id = ?", ("x" * 20,)
            ).fetchone()[0] == 0
        finally:
            con.close()
        if gone:
            return
        time.sleep(0.05)
    raise AssertionError("expired rows were not pruned in the background")


def test_no_entry_ceiling_and_1000_msgs_per_second_across_threads(tmp_path: Path) -> None:
    cache = ReplayCache(_store(tmp_path), ttl=600)
    total, workers = 12000, 16  # beyond the former 8192-entry cap
    ids = [f"{i:020d}" for i in range(total)]
    start = time.perf_counter()
    with ThreadPoolExecutor(workers) as pool:
        first = list(pool.map(lambda m: cache.claim("k.00000001", m), ids))
    elapsed = time.perf_counter() - start
    assert all(first), "every distinct message must be accepted, with no cache ceiling"
    assert total / elapsed >= 1000, f"{total / elapsed:.0f} msg/s"
    # Each message raced by many threads has exactly one winner.
    dup = [f"dup{i:017d}" for i in range(300)]
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda m: cache.claim("k.00000001", m), [m for m in dup for _ in range(8)]))
    for i, msg in enumerate(dup):
        assert sum(results[i * 8:(i + 1) * 8]) == 1, msg
    with ThreadPoolExecutor(workers) as pool:
        assert not any(pool.map(lambda m: cache.claim("k.00000001", m), ids))


def test_http_server_rejects_replayed_request_after_restart(tmp_path: Path) -> None:
    """The server wires ReplayCache to its repository: a signed request replayed into a restarted server is refused."""
    import http.client

    from board import federation_http
    from board.federation_crypto import HEADER, FederationKeyStore, generate_keypair, sign_request

    kid, priv, pub = generate_keypair(issuer="master")
    store = _store(tmp_path)
    FederationKeyStore(store).register(kid, "master", pub, role="master")

    def start() -> federation_http.RemoteFederationServer:
        return federation_http.start_server(
            "127.0.0.1", 0, board_id="vps-replay", repository=store,
            key_store=FederationKeyStore(store), enforce_start_time=False,
        )

    def health(srv: federation_http.RemoteFederationServer, header: str) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        try:
            conn.request("GET", "/remote/v1/health", headers={HEADER: header})
            return conn.getresponse().status
        finally:
            conn.close()

    header = sign_request(priv, kid, "vps-replay", "GET", "/remote/v1/health", b"")
    first = start()
    try:
        assert health(first, header) == 200
        assert health(first, header) == 401
    finally:
        first.shutdown()
        first.server_close()
    second = start()  # a fresh server object with an empty in-process state
    try:
        assert health(second, header) == 401, "replay must stay refused after a restart"
        assert health(second, sign_request(priv, kid, "vps-replay", "GET", "/remote/v1/health", b"")) == 200
    finally:
        second.shutdown()
        second.server_close()


def test_signed_request_uses_one_clock_for_skew_and_durable_expiry(tmp_path: Path) -> None:
    from board.federation_crypto import MAX_SKEW, REPLAY_TTL, FederationKeyStore, generate_keypair, sign_request, verify_request

    store = _store(tmp_path)
    keys = FederationKeyStore(store)
    kid, private, public = generate_keypair()
    keys.register(kid, "master", public, role="master")
    args = ("node", "POST", "/remote/v1/commands", b"{}")
    start = 1000
    nonce = "n" * 20
    signed = sign_request(private, kid, *args, ts=start + MAX_SKEW, nonce=nonce)

    def verify(header: str, now: float):
        return verify_request(header, *args, keys.resolve, now=now, replay_cache=ReplayCache(store))

    for invalid in ("²", "9" * 5000):
        malformed = signed.replace(f".{start + MAX_SKEW}.", f".{invalid}.")
        assert verify(malformed, start) == (None, "malformed federation signature fields")
    assert verify(signed, start - 1) == (None, "signature timestamp outside allowed skew")
    changed = verify_request(signed, *args[:3], b"[]", keys.resolve, now=start, replay_cache=ReplayCache(store))
    assert changed == (None, "signature verification failed")
    assert verify(signed, start) == (keys.resolve(kid), "")
    assert verify(signed, start + 2 * MAX_SKEW) == (None, "replayed federation nonce")
    expiry = start + REPLAY_TTL
    assert verify(signed, expiry) == (None, "signature timestamp outside allowed skew")
    fresh = sign_request(private, kid, *args, ts=expiry, nonce=nonce)
    assert verify(fresh, expiry - 0.01) == (None, "replayed federation nonce")
    assert verify(fresh, expiry) == (keys.resolve(kid), "")


def test_replay_claims_match_expiry_model_across_reopens(tmp_path: Path) -> None:
    import random

    rng = random.Random(42)  # noqa: S311 - reproducible test schedule
    expiry: dict[tuple[str, str], int] = {}
    now = 100
    for _ in range(5):
        caches = (ReplayCache(_store(tmp_path), ttl=7), ReplayCache(_store(tmp_path), ttl=7))
        for _ in range(100):
            now += rng.randrange(2)
            token = (rng.choice(("first", "second")), str(rng.randrange(4)))
            accepted = expiry.get(token, 0) <= now
            assert rng.choice(caches).claim(*token, now=now) is accepted
            if accepted:
                expiry[token] = now + 7


def test_failed_claim_releases_writer_and_recovers(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cache = ReplayCache(store, prune_interval=1e9)
    assert cache.claim("master", "first", now=100)
    with sqlite3.connect(store.path, timeout=1) as con:
        con.execute("CREATE TRIGGER refuse_claim BEFORE INSERT ON federation_replay_cache "
                    "BEGIN SELECT RAISE(ABORT, 'claim unavailable'); END")
        assert not cache.claim("master", "second", now=101)
        # Another writer can proceed immediately after the failed transaction.
        con.execute("DROP TRIGGER refuse_claim")
    con.close()
    assert cache.claim("master", "second", now=102)
    assert not cache.claim("master", "first", now=102)


def test_prune_requires_positive_batch(tmp_path: Path) -> None:
    import pytest

    store = _store(tmp_path)
    for batch in (0, -1):
        with pytest.raises(ValueError, match="positive"):
            store.prune_federation_replay(100, batch=batch)


def test_signed_dispatch_retry_after_peer_restart(tmp_path: Path) -> None:
    """Reject the old nonce but return the committed receipt for a freshly signed retry."""
    import http.client
    import json

    from board import federation_hpke as hpke, federation_http
    from board.federation_crypto import HEADER, FederationKeyStore, generate_keypair, sign_request, verify_receipt

    kid, private, public = generate_keypair(issuer="master")
    _, peer_private, peer_public = generate_keypair(issuer="peer")
    FederationKeyStore(_store(tmp_path)).register(kid, "master", public, role="master")
    path = "/remote/v1/commands"
    body = db.canonical({"op": "thread.dispatch", "thread_id": "T1", "request_id": "dispatch-1",
                         "expected_rev": 0, "payload": {"text": "check the build"}}).encode()

    hpke_private, pin = hpke.generate_keys()
    body = db.canonical(hpke.request(pin, private, "peer", json.loads(body))).encode()

    def sign() -> str:
        return sign_request(private, kid, "peer", "POST", path, body)

    def send(port: int, header: str, expected: int) -> dict:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", path, body, {HEADER: header})
            response = conn.getresponse()
            result = json.loads(response.read())
            assert response.status == expected, result
            if expected == 200:
                result = hpke.unseal(hpke.reply_key(private), result, "direct:" + header)
                signature = result.pop("receipt_signature")
                assert verify_receipt(result, signature, peer_public, "peer") == (True, "")
            return result
        finally:
            conn.close()

    original = sign()
    receipts = []
    for restarted in (False, True):
        store = _store(tmp_path)
        server = federation_http.start_server(
            "127.0.0.1", 0, board_id="peer", repository=store, key_store=FederationKeyStore(store),
            hpke_private_key=hpke_private, node_private_key_b64=peer_private, enforce_start_time=False,
        )
        try:
            port = server.server_address[1]
            if restarted:
                assert send(port, original, 401)["error"] == "replayed federation nonce"
            receipt = send(port, sign() if restarted else original, 200)
            assert receipt.pop("replayed") is restarted
            receipts.append(receipt)
        finally:
            server.shutdown()
            server.server_close()
    assert receipts[0] == receipts[1]
    messages = _store(tmp_path).read_thread_messages("T1")
    assert [message["id"] for message in messages] == [receipts[0]["message_id"]]

"""Federation placement under pressure, offline nodes, and the off-by-default / local-run guards.

Real SQLite stores, real signed HTTP federation listeners on loopback (one per node, shut down for real when a node goes
offline), the real outbox, mirror and quota digests, and the real guard against the real store state. Nothing is mocked.
Load is what a node reports in its digest: running threads against its limit, its budget and rate-limited engines.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

import pytest

_TMP_BOARD_DATA = Path(tempfile.mkdtemp(prefix="board-federation-rebalance-test-"))
os.environ["BOARD_DATA"] = str(_TMP_BOARD_DATA)
for _mod in [k for k in sys.modules if k == "board" or k.startswith("board.")]:
    del sys.modules[_mod]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from board import federation_hpke as hpke
from board import federation, federation_guard, federation_http, store
from board.db import SqliteBoardStore
from board.federation import (
    DispatchThrottledError,
    FleetMirror,
    OutboxWorker,
    QuotaDigestConfig,
    QuotaDigestManager,
    load_config,
    mode_of,
)
from board.federation_crypto import FederationKeyStore, generate_keypair
from board.federation_transport import PeerTarget

_HPKE_PRIVATE, _HPKE_PUBLIC = hpke.generate_keys()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _state(running: int, *, limited: bool = False) -> dict[str, Any]:
    threads: dict[str, Any] = {f"T{i}": {"id": f"T{i}", "run": "running", "engine": "claude"} for i in range(running)}
    if limited:
        threads["TL"] = {"id": "TL", "run": "idle", "engine": "claude", "limit": "rate limited"}
    return {"threads": threads, "messages": [], "permissions": []}


class Fleet:
    """A master plus real nodes; every node publishes its digest from its own state, the master mirrors them."""

    def __init__(self, tmp_path: Path, names: list[str], *, max_active_runs: int = 4, budget: float = 0.0) -> None:
        self.kid, self.priv, self.pub = generate_keypair(issuer="master")
        self.master_db = SqliteBoardStore(tmp_path / "master.db")
        self.cfg = QuotaDigestConfig(enabled=True, max_active_runs=max_active_runs, budget_1h_usd=budget)
        self.dbs: dict[str, SqliteBoardStore] = {}
        self.servers: dict[str, Any] = {}
        self.ports: dict[str, int] = {}
        self.peers: dict[str, PeerTarget] = {}
        self.node_quota: dict[str, QuotaDigestManager] = {}
        for name in names:
            repo = SqliteBoardStore(tmp_path / f"{name}.db")
            self.dbs[name] = repo
            self.node_quota[name] = QuotaDigestManager(repo, name, self.cfg)
            self._listen(name, 0)
            self.peers[name] = PeerTarget(hpke_public_key=_HPKE_PUBLIC, board_id=name, carrier="direct", url=f"http://127.0.0.1:{self.ports[name]}",
                                          key_id=self.kid, private_key_b64=self.priv, timeout_s=1.0)
        self.mirror = FleetMirror(self.master_db, self.peers)
        self.worker = OutboxWorker(self.master_db, self.peers, base_backoff_s=2.0, max_backoff_s=30.0)
        self.quota = QuotaDigestManager(self.master_db, "master", self.cfg)

    def _listen(self, name: str, port: int) -> None:
        repo = self.dbs[name]
        ks = FederationKeyStore(repo)
        ks.register(self.kid, "master", self.pub, role="master")
        srv = federation_http.start_server("127.0.0.1", port, hpke_private_key=_HPKE_PRIVATE, board_id=name, repository=repo, key_store=ks,
                                           quota_manager=self.node_quota[name], enforce_start_time=False)
        self.servers[name] = srv
        self.ports[name] = int(srv.server_address[1])

    def report(self, name: str, running: int, *, limited: bool = False, spend_1h: float = 0.0) -> dict[str, Any]:
        return self.node_quota[name].publish_local_digest(state=_state(running, limited=limited),
                                                          spend_1m_override=0.0, spend_1h_override=spend_1h)

    def offline(self, name: str) -> None:
        self.servers[name].shutdown()
        self.servers[name].server_close()
        del self.servers[name]

    def online(self, name: str) -> None:
        self._listen(name, self.ports[name])

    def close(self) -> None:
        for srv in self.servers.values():
            srv.shutdown()
            srv.server_close()


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    from board import cloudhelper

    # These peers share a process. Keep their first probe pending throughout
    # quota and delivery tests regardless of the machine's CLI installation.
    monkeypatch.setattr(cloudhelper, "_probe_until", float("inf"))
    monkeypatch.setattr(cloudhelper, "_probe_reason", None)

    made: list[Fleet] = []

    def build(names: list[str], **kw: Any) -> Fleet:
        f = Fleet(tmp_path, names, **kw)
        made.append(f)
        return f

    yield build
    for f in made:
        f.close()


def _messages(f: Fleet, node: str, thread: str) -> list[dict[str, Any]]:
    return f.dbs[node].read_thread_messages(thread)


# ---- 1. placement: a node under load or quota pressure vs a green sibling ---------------------------------------------

def test_digest_states_follow_running_threads_budget_and_rate_limits(tmp_path):
    qm = QuotaDigestManager(SqliteBoardStore(tmp_path / "n.db"), "n", QuotaDigestConfig(max_active_runs=10, budget_1h_usd=10.0))
    green = qm.compute_local_digest(state=_state(3), spend_1m_override=0, spend_1h_override=1.0)
    yellow = qm.compute_local_digest(state=_state(8), spend_1m_override=0, spend_1h_override=1.0)
    red_runs = qm.compute_local_digest(state=_state(10), spend_1m_override=0, spend_1h_override=1.0)
    red_budget = qm.compute_local_digest(state=_state(0), spend_1m_override=0, spend_1h_override=9.6)
    limited = qm.compute_local_digest(state=_state(0, limited=True), spend_1m_override=0, spend_1h_override=0)
    assert [d["throttle_state"] for d in (green, yellow, red_runs, red_budget, limited)] == \
        ["green", "yellow", "red", "red", "yellow"]
    assert red_runs["accepting_dispatches"] is False and red_runs["capacity_available"] == 0
    assert yellow["accepting_dispatches"] is True and yellow["capacity_available"] == 2
    assert red_budget["accepting_dispatches"] is False


def test_master_places_on_the_green_sibling_not_the_loaded_or_pressured_node(fleet):
    f = fleet(["busy", "warm", "calm"], max_active_runs=10, budget=10.0)
    f.report("busy", 10)                       # at its limit: red
    f.report("warm", 8)                        # 80 %: yellow
    f.report("calm", 2)                        # green
    assert all(r["ok"] for r in f.mirror.sync_all().values())

    pick = f.quota.select_dispatch_target(f.peers, mirror=f.mirror)
    assert pick["board_id"] == "calm" and pick["degraded"] is False and pick["reason"] == "rebalanced_green"
    by = {c["board_id"]: c for c in pick["candidates"]}
    assert by["busy"] == {"board_id": "busy", "eligible": False, "reason": "throttled_red", "quota_pressure": 1.0}
    assert by["warm"]["throttle_state"] == "yellow"

    placed = f.worker.enqueue_rebalanced("T-new", "thread.create", {"title": "x", "cloud": True},
                                         quota_manager=f.quota, mirror=f.mirror, expected_rev=0, request_id="r1")
    assert placed["board_id"] == "calm"
    f.worker.drain_once()
    assert f.dbs["calm"].get_thread("T-new") is not None
    assert f.dbs["busy"].get_thread("T-new") is None and f.dbs["warm"].get_thread("T-new") is None


def test_yellow_is_a_degraded_fallback_and_red_everywhere_throttles_without_queueing(fleet):
    f = fleet(["a", "b"], max_active_runs=10)
    f.report("a", 9)
    f.report("b", 10)
    f.mirror.sync_all()
    pick = f.quota.select_dispatch_target(f.peers, mirror=f.mirror)
    assert pick["board_id"] == "a" and pick["degraded"] is True and pick["reason"] == "fallback_yellow"

    f.report("a", 10)
    f.mirror.sync_all()
    with pytest.raises(DispatchThrottledError) as exc:
        f.worker.enqueue_rebalanced("T-none", "thread.create", {"title": "x"}, quota_manager=f.quota,
                                    mirror=f.mirror, expected_rev=0, request_id="r-none")
    assert exc.value.decision["reason"] == "all_peers_throttled_or_unavailable"
    assert f.master_db.list_outbox_targets() == []          # a throttled dispatch leaves nothing queued


def test_the_green_node_with_the_fewest_running_threads_wins_and_budget_is_enforced(fleet):
    f = fleet(["a", "b", "c"], max_active_runs=10)
    f.peers["c"] = PeerTarget(**{**f.peers["c"].__dict__, "quota_budget_usd": 5.0})
    f.report("a", 3)
    f.report("b", 1)
    f.report("c", 0, spend_1h=5.0)             # idle but over its per-node budget
    f.mirror.sync_all()
    pick = f.quota.select_dispatch_target(f.peers, mirror=f.mirror)
    assert pick["board_id"] == "b"
    assert {c["board_id"]: c.get("reason") for c in pick["candidates"]}["c"] == "over_quota_budget"


def test_a_digest_without_a_readable_timestamp_is_stale_never_fresh(tmp_path):
    db = SqliteBoardStore(tmp_path / "m.db")
    qm = QuotaDigestManager(db, "master", QuotaDigestConfig(stale_after_s=60))
    peers = {b: PeerTarget(hpke_public_key=_HPKE_PUBLIC, board_id=b, url="http://127.0.0.1:1") for b in ("old", "new")}
    now = datetime.now(UTC)
    body = {"throttle_state": "green", "quota_pressure": 0.0, "active_runs": 0, "capacity_available": 4}
    qm.ingest_peer_digest("new", {**body, "generated_at": _iso(now), "quota_pressure": 0.5})
    for bad in ("", "not-a-time"):
        qm.ingest_peer_digest("old", {**body, "generated_at": bad})
        pick = qm.select_dispatch_target(peers, now=now)
        assert pick["board_id"] == "new"
        assert {c["board_id"]: c.get("reason") for c in pick["candidates"]}["old"] == "stale_quota_digest"
    qm.ingest_peer_digest("old", {**body, "generated_at": _iso(now - timedelta(seconds=61))})
    assert qm.select_dispatch_target(peers, now=now)["board_id"] == "new"
    qm.ingest_peer_digest("old", {**body, "generated_at": _iso(now - timedelta(seconds=59))})
    assert qm.select_dispatch_target(peers, now=now)["board_id"] == "old"


def test_one_peers_malformed_digest_never_blocks_dispatch_to_its_siblings(tmp_path):
    db = SqliteBoardStore(tmp_path / "m.db")
    qm = QuotaDigestManager(db, "master", QuotaDigestConfig())
    peers = {b: PeerTarget(hpke_public_key=_HPKE_PUBLIC, board_id=b, url="http://127.0.0.1:1") for b in ("bad", "good")}
    now = datetime.now(UTC)
    base = {"throttle_state": "green", "quota_pressure": 0.0, "active_runs": 0, "capacity_available": 4,
            "generated_at": _iso(now)}
    qm.ingest_peer_digest("good", {**base, "quota_pressure": 0.9})
    for field, value in (("quota_pressure", "lots"), ("active_runs", [1]), ("capacity_available", {}),
                         ("spend_1h_usd", "n/a")):
        qm.ingest_peer_digest("bad", {**base, field: value})
        pick = qm.select_dispatch_target(peers, now=now)
        assert pick["board_id"] == "good", field
        assert {c["board_id"]: c.get("reason") for c in pick["candidates"]}["bad"] == "invalid_quota_digest"
    # a peer that says it is not accepting is honoured even when it spells that as text
    for text in ("false", "False", "no", "0"):
        qm.ingest_peer_digest("bad", {**base, "accepting_dispatches": text})
        assert qm.select_dispatch_target(peers, now=now)["board_id"] == "good", text


# ---- 2. a node that goes offline mid-poll -----------------------------------------------------------------------------

def test_a_node_going_offline_mid_poll_marks_it_unreachable_and_never_stalls_or_crashes_the_rest(fleet):
    f = fleet(["a", "b", "c"], max_active_runs=10)
    for name in "abc":
        f.report(name, 1)
    assert all(r["ok"] for r in f.mirror.sync_all().values())
    f.offline("a")
    f.report("b", 2)
    f.report("c", 3)
    res = f.mirror.sync_all()
    assert res["a"]["ok"] is False and res["a"]["consecutive_errors"] == 1
    assert res["b"]["ok"] and res["c"]["ok"]
    assert f.mirror.sync_peer("a")["consecutive_errors"] == 2
    summary = f.mirror.fleet_summary()
    assert summary["boards_unreachable"] == 1 and summary["boards_healthy"] == 2
    # the stored mirror of the offline node is untouched and its cursor did not move backwards
    assert f.master_db.get_remote_cursor("a") > 0

    pick = f.quota.select_dispatch_target(f.peers, mirror=f.mirror)
    assert pick["board_id"] == "b"             # "a" had the lowest load but is unreachable: clean fallback
    assert {c["board_id"]: c.get("reason") for c in pick["candidates"]}["a"] == "unreachable"


def test_dispatch_to_a_node_that_just_dropped_is_delivered_once_after_it_returns(fleet):
    f = fleet(["a", "b"], max_active_runs=10)
    f.report("a", 0)
    f.report("b", 5)
    f.mirror.sync_all()
    # "a" is the pick, then drops before the master's command arrives (no poll noticed yet)
    placed = f.worker.enqueue_rebalanced("T-race", "thread.create", {"title": "race", "cloud": True},
                                         quota_manager=f.quota, mirror=f.mirror, expected_rev=0, request_id="race-1")
    send = f.worker.enqueue("a", "T-race", "thread.send", {"text": "only once"}, expected_rev=1, request_id="race-2")
    assert placed["board_id"] == "a"
    f.offline("a")
    t0 = datetime.now(UTC)

    first = f.worker.drain_target("a", now=t0)
    assert [x["outcome"] for x in first] == ["retry"]                       # head of line backs off, send waits behind it
    assert f.master_db.get_outbox_item(send["delivery_id"])["attempts"] == 0
    assert f.worker.deliver_target_once("a", now=t0 + timedelta(seconds=1))["outcome"] == "backoff"
    assert f.master_db.get_outbox_item(placed["delivery"]["delivery_id"])["attempts"] == 1   # no hammering
    assert f.dbs["b"].get_thread("T-race") is None                         # the sibling never got a duplicate

    f.online("a")
    done = f.worker.drain_target("a", now=t0 + timedelta(seconds=10))
    assert [x["outcome"] for x in done] == ["acked", "acked"]
    assert len(_messages(f, "a", "T-race")) == 1
    assert f.worker.drain_target("a", now=t0 + timedelta(seconds=20)) == []  # nothing left to send again
    assert len(_messages(f, "a", "T-race")) == 1 and f.dbs["b"].get_thread("T-race") is None


def test_same_request_id_enqueued_twice_while_the_node_is_down_dispatches_one_command(fleet):
    f = fleet(["a"], max_active_runs=10)
    f.report("a", 0)
    f.mirror.sync_all()
    f.offline("a")
    ids = []
    for _ in range(2):
        ids.append(f.worker.enqueue_rebalanced("T-dup", "thread.create", {"title": "dup"}, quota_manager=f.quota,
                                               expected_rev=0, request_id="dup-1")["delivery"]["delivery_id"])
    assert ids[0] == ids[1]
    assert len(f.master_db.list_outbox()) == 1
    f.online("a")
    assert [x["outcome"] for x in f.worker.drain_target("a", now=datetime.now(UTC) + timedelta(seconds=30))] == ["acked"]
    assert f.dbs["a"].get_thread("T-dup") is not None


def test_every_node_offline_throttles_cleanly_and_recovery_places_again(fleet):
    f = fleet(["a", "b"], max_active_runs=10)
    f.report("a", 1)
    f.report("b", 1)
    f.mirror.sync_all()
    f.offline("a")
    f.offline("b")
    res = f.mirror.sync_all()
    assert not res["a"]["ok"] and not res["b"]["ok"]
    with pytest.raises(DispatchThrottledError) as exc:
        f.worker.enqueue_rebalanced("T-x", "thread.create", {"title": "x"}, quota_manager=f.quota,
                                    mirror=f.mirror, expected_rev=0, request_id="x1")
    assert {c["reason"] for c in exc.value.decision["candidates"]} == {"unreachable"}
    assert f.master_db.list_outbox() == []

    f.online("b")
    f.report("b", 1)
    assert f.mirror.sync_peer("b")["ok"]
    assert f.mirror.peer_health("b")["healthy"] is True and f.mirror.peer_health("b")["consecutive_errors"] == 0
    assert f.quota.select_dispatch_target(f.peers, mirror=f.mirror)["board_id"] == "b"


# ---- 3. off by default; local-run guards ------------------------------------------------------------------------------

def test_federation_is_off_by_default_and_nothing_starts(monkeypatch):
    assert load_config({}).enabled is False and load_config({}).runs_master is False
    assert load_config(None).enabled is False
    assert mode_of({}) == "off" and mode_of(None) == "off" and mode_of({"role": "master"}) == "off"
    assert federation.start_if_enabled() is None and federation.active_runtime() is None
    assert federation.fleet_view() == {"role": "off", "nodes": [], "threads": []}
    with pytest.raises(federation.PlacementError):
        federation.place_on_node("a", "t", "hello")
    # the Settings switch "off" wins over every older key that would turn it on
    off = load_config({"mode": "off", "enabled": True, "role": "master", "remote_port": 9})
    assert off.enabled is False and off.serves_remote is False and off.runs_master is False
    assert mode_of({"mode": "off", "enabled": True, "role": "master"}) == "off"
    assert mode_of({"enabled": True, "role": "hybrid"}) == "master" and mode_of({"enabled": True, "role": "bogus"}) == "off"


@pytest.fixture()
def board_state(monkeypatch):
    monkeypatch.setattr(store, "state", {"threads": {"LOCAL": {"id": "LOCAL"}, "CLOUD": {"id": "CLOUD", "cloud": True},
                                                      "ORCH": {"id": "ORCH"}}, "messages": [], "permissions": []})
    monkeypatch.setattr(store, "background", False)
    return store.state


def _remote(tid: str, text: str = "go", **extra: Any) -> dict[str, Any]:
    return {"id": f"m-{tid}", "thread": tid, "state": "queued", "text": text, "untrusted_remote": True, **extra}


def test_guard_holds_remote_messages_for_local_threads_and_lets_cloud_and_own_messages_through(board_state):
    assert federation_guard.hold("LOCAL", _remote("LOCAL")) is True
    assert federation_guard.hold("CLOUD", _remote("CLOUD")) is False
    assert federation_guard.hold("LOCAL", {"id": "own", "thread": "LOCAL", "state": "queued", "text": "mine"}) is False
    assert federation_guard.hold("LOCAL", {**_remote("LOCAL"), "untrusted_remote": False}) is False
    assert federation_guard.hold("GONE", _remote("GONE")) is True            # a thread this board no longer has is not cloud
    held = _remote("LOCAL")
    board_state["messages"].append(held)
    assert federation_guard.hold("LOCAL", held) is True
    assert held["federationHeld"] is True and board_state["threads"]["LOCAL"]["federationHeld"] is True
    assert "click" in board_state["threads"]["LOCAL"]["needs"]


def test_guard_never_lets_a_remote_message_reach_the_orchestrator_even_if_marked_released(board_state):
    msg = _remote("ORCH", "do things", federationReleasedBy="user")
    assert federation_guard.is_remote(msg) is False                         # released means not remote any more...
    msg2 = _remote("ORCH", "do things")
    assert federation_guard.hold("ORCH", msg2) is True and msg2["state"] == "deleted"
    assert federation_guard.waits("ORCH", _remote("ORCH")) is True
    assert federation_guard.release("ORCH") == []
    assert "federationHeld" not in board_state["threads"]["ORCH"]


def test_release_only_frees_this_threads_held_queued_remote_messages_and_clears_only_its_own_note(board_state):
    a, b = _remote("LOCAL", "a"), _remote("LOCAL", "b")
    other = {**_remote("OTHER", "o"), "id": "m-other"}
    board_state["threads"]["OTHER"] = {"id": "OTHER"}
    board_state["messages"].extend([a, b, other])
    for m in (a, b, other):
        assert federation_guard.hold(m["thread"], m) is True
    board_state["threads"]["LOCAL"]["needs"] = "a message from another board waits: click to run it on this machine"

    freed = federation_guard.release("LOCAL")
    assert freed == [a, b] and all(m["federationReleasedBy"] == "user" for m in freed)
    assert "federationHeld" not in board_state["threads"]["LOCAL"] and board_state["threads"]["LOCAL"]["needs"] == ""
    assert other["federationHeld"] is True and "federationReleasedBy" not in other
    assert federation_guard.waits("LOCAL", a) is False and federation_guard.waits("OTHER", other) is True
    assert federation_guard.release("LOCAL") == []                           # a second click frees nothing twice
    assert federation_guard.release("CLOUD") == [] and federation_guard.release("MISSING") == []

    board_state["threads"]["LOCAL"]["needs"] = "the owner's own question"
    c = _remote("LOCAL", "c")
    board_state["messages"].append(c)
    assert federation_guard.hold("LOCAL", c) is True
    assert board_state["threads"]["LOCAL"]["needs"] == "the owner's own question"   # never overwrites the owner's note
    federation_guard.release("LOCAL")
    assert board_state["threads"]["LOCAL"]["needs"] == "the owner's own question"


def test_a_message_that_arrived_for_the_cloud_is_marked_once_the_thread_moves_to_this_machine(board_state):
    msg = _remote("CLOUD", "early")
    board_state["messages"].append(msg)
    assert federation_guard.waits("CLOUD", msg) is False and "federationHeld" not in msg
    del board_state["threads"]["CLOUD"]["cloud"]
    assert federation_guard.waits("CLOUD", msg) is True
    assert msg["federationHeld"] is True and board_state["threads"]["CLOUD"]["federationHeld"] is True
    assert federation_guard.waits("CLOUD", msg) is True                      # still waits, marked only the first time


def test_guard_decisions_are_logged_once_per_message(board_state, monkeypatch):
    logged: list[dict[str, Any]] = []
    real = store.log_decision
    monkeypatch.setattr(store, "log_decision", lambda d: (logged.append(d), real(d))[1])   # record, still write
    m = _remote("LOCAL", "x" * 500)
    board_state["messages"].append(m)
    assert federation_guard.hold("LOCAL", m) and federation_guard.hold("LOCAL", m)
    assert [d["decision"] for d in logged] == ["federation-run-held"] and len(logged[0]["message"]) <= 200
    federation_guard.release("LOCAL")
    assert [d["decision"] for d in logged] == ["federation-run-held", "federation-run-released"]

"""SQLite Phase 3 multi-VPS federation: durable outbox worker, coalesced changes mirror, and opt-in quota digests.

Federation is completely disabled by default so standalone local single-board operation requires
zero external services, opens zero extra sockets, starts zero background loops, and adds zero
writes to board.db.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import os
import pathlib
import threading
import time
from typing import Any
import uuid

from . import config, drivers, store
from .db import SqliteBoardStore, utc_stamp
from .federation_crypto import BOARD_ID_RE, FederationKeyStore
from .federation_transport import CompositeTransport, PeerTarget, RemoteTransport, TransportError

BOARD_SUMMARY_THREAD = "__BOARD__"


def _parse_utc(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC)
    except ValueError:
        return None


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class QuotaDigestConfig:
    enabled: bool = False
    interval_s: float = 60.0
    yellow_ratio: float = 0.80
    red_ratio: float = 0.95
    stale_after_s: float = 180.0
    budget_1h_usd: float = 0.0
    max_active_runs: int = 16


@dataclass(frozen=True)
class FederationConfig:
    enabled: bool = False
    role: str = "standalone"  # "standalone" | "node" | "master" | "hybrid"
    board_id: str = ""
    remote_host: str = "127.0.0.1"
    remote_port: int = 0
    gateway_auth_token: str = ""
    poll_interval_s: float = 5.0
    outbox_interval_s: float = 1.0
    base_backoff_s: float = 1.0
    max_backoff_s: float = 60.0
    default_ttl_s: float = 3600.0
    peers: dict[str, PeerTarget] = field(default_factory=dict)
    trusted_keys: tuple[dict[str, Any], ...] = ()
    quota_digest: QuotaDigestConfig = field(default_factory=QuotaDigestConfig)

    @property
    def serves_remote(self) -> bool:
        return self.enabled and self.role in ("node", "hybrid") and self.remote_port > 0

    @property
    def emits_changes(self) -> bool:
        return self.enabled and self.role in ("node", "hybrid")

    @property
    def runs_master(self) -> bool:
        return self.enabled and self.role in ("master", "hybrid")


def _load_private_key(entry: dict[str, Any]) -> str:
    raw = str(entry.get("private_key_b64") or "").strip()
    if raw:
        return raw
    key_file = str(entry.get("private_key_file") or "").strip()
    if key_file:
        try:
            return pathlib.Path(key_file).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


def load_config(raw: dict[str, Any] | None = None) -> FederationConfig:
    """Load opt-in federation configuration from board-settings.json (or explicit dict) and env overrides."""
    cfg = raw if isinstance(raw, dict) else config.setting("federation", {})
    if not isinstance(cfg, dict):
        cfg = {}
    env_enabled = os.environ.get("BOARD_FEDERATION_ENABLED", "").strip().lower()
    enabled = bool(cfg.get("enabled", False)) or env_enabled in ("1", "true", "yes", "on")
    if not enabled:
        return FederationConfig(enabled=False, role="standalone")

    role = str(cfg.get("role") or os.environ.get("BOARD_FEDERATION_ROLE") or "node").strip().lower()
    if role not in ("standalone", "node", "master", "hybrid"):
        role = "node"
    board_id = str(cfg.get("board_id") or os.environ.get("BOARD_NAME") or drivers.board_name()).strip().lower()
    if not BOARD_ID_RE.match(board_id):
        board_id = drivers.board_name()

    remote_host = str(cfg.get("remote_host") or os.environ.get("BOARD_REMOTE_HOST") or "127.0.0.1").strip()
    raw_port = os.environ.get("BOARD_REMOTE_PORT") or cfg.get("remote_port") or 0
    try:
        remote_port = max(0, int(raw_port))
    except (TypeError, ValueError):
        remote_port = 0

    peers_map: dict[str, PeerTarget] = {}
    raw_peers = cfg.get("peers")
    peer_items: list[dict[str, Any]] = []
    if isinstance(raw_peers, dict):
        for pid, item in raw_peers.items():
            if isinstance(item, dict):
                peer_items.append({"board_id": pid, **item})
    elif isinstance(raw_peers, list):
        peer_items = [item for item in raw_peers if isinstance(item, dict)]

    for item in peer_items:
        pid = str(item.get("board_id") or "").strip().lower()
        if not pid or not BOARD_ID_RE.match(pid):
            continue
        peers_map[pid] = PeerTarget(
            board_id=pid,
            carrier=str(item.get("carrier") or "direct").strip().lower(),
            url=str(item.get("url") or "").strip(),
            key_id=str(item.get("key_id") or "").strip(),
            private_key_b64=_load_private_key(item),
            gateway_url=str(item.get("gateway_url") or "").strip(),
            gateway_token=str(item.get("gateway_token") or "").strip(),
            tenant_id=str(item.get("tenant_id") or "default").strip(),
            caller_id=str(item.get("caller_id") or board_id).strip(),
            recipient_id=str(item.get("recipient_id") or f"board:{pid}").strip(),
            timeout_s=float(item.get("timeout_s") or 10.0),
            ca_file=str(item.get("ca_file") or "").strip(),
            client_cert_file=str(item.get("client_cert_file") or "").strip(),
            client_key_file=str(item.get("client_key_file") or "").strip(),
            max_inflight_threads=max(1, int(item.get("max_inflight_threads") or 8)),
            quota_budget_usd=max(0.0, float(item.get("quota_budget_usd") or 0.0)),
        )

    raw_keys = cfg.get("trusted_keys")
    trusted_keys = tuple(dict(k) for k in raw_keys if isinstance(k, dict)) if isinstance(raw_keys, list) else ()

    raw_quota = cfg.get("quota_digest")
    qcfg = raw_quota if isinstance(raw_quota, dict) else {}
    quota_digest = QuotaDigestConfig(
        enabled=bool(qcfg.get("enabled", False)),
        interval_s=max(5.0, float(qcfg.get("interval_s") or 60.0)),
        yellow_ratio=min(0.99, max(0.1, float(qcfg.get("yellow_ratio") or 0.80))),
        red_ratio=min(1.0, max(0.2, float(qcfg.get("red_ratio") or 0.95))),
        stale_after_s=max(15.0, float(qcfg.get("stale_after_s") or 180.0)),
        budget_1h_usd=max(0.0, float(qcfg.get("budget_1h_usd") or 0.0)),
        max_active_runs=max(1, int(qcfg.get("max_active_runs") or config.LOCAL_RUNS_MAX)),
    )

    return FederationConfig(
        enabled=True,
        role=role,
        board_id=board_id,
        remote_host=remote_host,
        remote_port=remote_port,
        gateway_auth_token=str(cfg.get("gateway_auth_token") or os.environ.get("BOARD_GATEWAY_AUTH_TOKEN") or "").strip(),
        poll_interval_s=max(0.2, float(cfg.get("poll_interval_s") or 5.0)),
        outbox_interval_s=max(0.1, float(cfg.get("outbox_interval_s") or 1.0)),
        base_backoff_s=max(0.05, float(cfg.get("base_backoff_s") or 1.0)),
        max_backoff_s=max(0.5, float(cfg.get("max_backoff_s") or 60.0)),
        default_ttl_s=max(1.0, float(cfg.get("default_ttl_s") or 3600.0)),
        peers=peers_map,
        trusted_keys=trusted_keys,
        quota_digest=quota_digest,
    )


# ---- Durable Outbox Delivery Worker -------------------------------------------------------------------------------

class OutboxWorker:
    """Master's persisted outbox delivery worker.

    Guarantees:
    - Strict FIFO ordering per target board (head-of-line item settles before later items for that board).
    - Zero head-of-line blocking across distinct target boards (independent per-target concurrency).
    - Exponential backoff on transient failures, optimistic expected_rev CAS, expires_at enforcement,
      and idempotent receipt replay on retries (including after remote commit-before-ack crashes).
    """

    def __init__(
        self,
        repository: SqliteBoardStore,
        peers: dict[str, PeerTarget],
        *,
        transport: RemoteTransport | None = None,
        board_id: str = "master",
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 60.0,
        default_ttl_s: float = 3600.0,
    ) -> None:
        self.repository = repository
        self.peers = dict(peers)
        self.transport: RemoteTransport = transport or CompositeTransport()
        self.board_id = board_id
        self.base_backoff_s = max(0.01, float(base_backoff_s))
        self.max_backoff_s = max(self.base_backoff_s, float(max_backoff_s))
        self.default_ttl_s = max(1.0, float(default_ttl_s))
        self._locks_guard = threading.Lock()
        self._target_locks: dict[str, threading.Lock] = {}

    def _target_lock(self, target_board: str) -> threading.Lock:
        with self._locks_guard:
            lk = self._target_locks.get(target_board)
            if lk is None:
                lk = threading.Lock()
                self._target_locks[target_board] = lk
            return lk

    def enqueue(
        self,
        target_board: str,
        thread_id: str,
        op: str,
        payload: dict[str, Any],
        *,
        expected_rev: int | None = None,
        request_id: str | None = None,
        ttl_s: float | None = None,
        expires_at: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a new outbound federation command into SQLite outbox."""
        clock = now.astimezone(UTC) if now is not None else datetime.now(UTC)
        rid = request_id or f"req-{uuid.uuid4().hex}"
        exp = expires_at
        if exp is None:
            effective_ttl = self.default_ttl_s if ttl_s is None else float(ttl_s)
            if effective_ttl > 0:
                exp = _iso_utc(clock + timedelta(seconds=effective_ttl))
        envelope = {
            "op": str(op),
            "thread_id": str(thread_id),
            "payload": dict(payload),
        }
        return self.repository.enqueue_outbox(
            target_board,
            thread_id,
            rid,
            envelope,
            expected_rev=expected_rev,
            expires_at=exp,
            now=_iso_utc(clock),
        )

    def _backoff_seconds(self, next_attempt_number: int) -> float:
        exponent = max(0, min(int(next_attempt_number) - 1, 20))
        return min(self.max_backoff_s, self.base_backoff_s * (2 ** exponent))

    def deliver_target_once(
        self,
        target_board: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Attempt the head-of-line outbox item for one target board (outside any global lock)."""
        with self._target_lock(target_board):
            head = self.repository.peek_outbox_head(target_board)
            if head is None:
                return None
            clock = now.astimezone(UTC) if now is not None else datetime.now(UTC)
            now_iso = _iso_utc(clock)
            delivery_id = head["delivery_id"]

            exp_dt = _parse_utc(head.get("expires_at"))
            if exp_dt is not None and clock >= exp_dt:
                receipt = {"error": "expired", "expired_at": head.get("expires_at")}
                self.repository.complete_outbox(delivery_id, "expired", receipt, increment_attempt=False, now=now_iso)
                self.repository.event(
                    head["thread_id"],
                    f"federation:{self.board_id}",
                    "federation.outbox.expired",
                    head["request_id"],
                    delivery_id,
                    {"target_board": target_board, "delivery_id": delivery_id, "receipt": receipt},
                )
                return {"delivery_id": delivery_id, "target_board": target_board, "outcome": "expired", "receipt": receipt}

            due_dt = _parse_utc(head.get("next_attempt_at"))
            if due_dt is not None and clock < due_dt:
                return {
                    "delivery_id": delivery_id,
                    "target_board": target_board,
                    "outcome": "backoff",
                    "next_attempt_at": head.get("next_attempt_at"),
                }

            peer = self.peers.get(target_board)
            if peer is None:
                receipt = {"error": f"unknown_target_board:{target_board}"}
                self.repository.complete_outbox(delivery_id, "rejected", receipt, increment_attempt=True, now=now_iso)
                return {"delivery_id": delivery_id, "target_board": target_board, "outcome": "rejected", "receipt": receipt}

            result = self.transport.deliver(peer, head)
            if result.status in ("acked", "conflict", "expired", "rejected"):
                self.repository.complete_outbox(delivery_id, result.status, result.receipt, increment_attempt=True, now=now_iso)
                self.repository.event(
                    head["thread_id"],
                    f"federation:{self.board_id}",
                    f"federation.outbox.{result.status}",
                    head["request_id"],
                    delivery_id,
                    {
                        "target_board": target_board,
                        "delivery_id": delivery_id,
                        "http_status": result.http_status,
                        "replayed": result.replayed,
                        "error": result.error,
                    },
                )
                return {
                    "delivery_id": delivery_id,
                    "target_board": target_board,
                    "outcome": result.status,
                    "http_status": result.http_status,
                    "receipt": result.receipt,
                    "replayed": result.replayed,
                }

            # Transient failure: schedule exponential backoff (capped at expires_at if sooner).
            next_attempts = int(head.get("attempts") or 0) + 1
            delay = self._backoff_seconds(next_attempts)
            next_dt = clock + timedelta(seconds=delay)
            if exp_dt is not None and next_dt > exp_dt:
                next_dt = exp_dt
            err_receipt = {
                "error": result.error or "transient_delivery_error",
                "http_status": result.http_status,
                "attempts": next_attempts,
                "backoff_s": round(delay, 3),
            }
            self.repository.reschedule_outbox(delivery_id, _iso_utc(next_dt), err_receipt, now=now_iso)
            return {
                "delivery_id": delivery_id,
                "target_board": target_board,
                "outcome": "retry",
                "attempts": next_attempts,
                "next_attempt_at": _iso_utc(next_dt),
                "receipt": err_receipt,
            }

    def drain_target(
        self,
        target_board: str,
        *,
        max_items: int = 64,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Deliver sequential ready items for one target until empty or head backs off."""
        outcomes: list[dict[str, Any]] = []
        for _ in range(max(1, int(max_items))):
            step = self.deliver_target_once(target_board, now=now)
            if step is None:
                break
            outcomes.append(step)
            if step["outcome"] in ("retry", "backoff"):
                break
        return outcomes

    def drain_once(
        self,
        *,
        max_workers: int = 8,
        max_items_per_target: int = 16,
        now: datetime | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Deliver across all targets concurrently so one disconnected VPS never stalls healthy peers."""
        targets = self.repository.list_outbox_targets()
        if not targets:
            return {}
        workers = max(1, min(int(max_workers), len(targets)))
        results: dict[str, list[dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                t: pool.submit(self.drain_target, t, max_items=max_items_per_target, now=now)
                for t in targets
            }
            for target_board, fut in futures.items():
                results[target_board] = fut.result()
        return results


# ---- Coalesced Changes Mirror & On-Demand History -----------------------------------------------------------------

class FleetMirror:
    """Master's hub-and-spoke remote_threads mirror backed by peer coalesced changes feeds."""

    def __init__(
        self,
        repository: SqliteBoardStore,
        peers: dict[str, PeerTarget],
        *,
        transport: RemoteTransport | None = None,
    ) -> None:
        self.repository = repository
        self.peers = dict(peers)
        self.transport: RemoteTransport = transport or CompositeTransport()
        self._lock = threading.Lock()
        self._health: dict[str, dict[str, Any]] = {}

    def _record_health(self, board_id: str, *, ok: bool, error: str = "", cursor: int | None = None) -> dict[str, Any]:
        stamp = utc_stamp()
        with self._lock:
            prev = dict(self._health.get(board_id) or {})
            entry = {
                "board_id": board_id,
                "healthy": ok,
                "last_ok_at": stamp if ok else prev.get("last_ok_at", ""),
                "last_attempt_at": stamp,
                "consecutive_errors": 0 if ok else int(prev.get("consecutive_errors") or 0) + 1,
                "last_error": "" if ok else error,
                "cursor": cursor if cursor is not None else int(prev.get("cursor") or 0),
            }
            self._health[board_id] = entry
        self.repository.put_fed_kv(f"@fed:health:{board_id}", entry)
        return entry

    def peer_health(self, board_id: str) -> dict[str, Any]:
        with self._lock:
            cached = self._health.get(board_id)
        if cached is not None:
            return dict(cached)
        stored = self.repository.get_fed_kv(f"@fed:health:{board_id}")
        return dict(stored) if isinstance(stored, dict) else {"board_id": board_id, "healthy": True, "consecutive_errors": 0}

    def sync_peer(self, board_id: str, *, limit: int = 200) -> dict[str, Any]:
        peer = self.peers.get(board_id)
        if peer is None:
            raise KeyError(f"unknown peer board: {board_id}")
        after = self.repository.get_remote_cursor(board_id)
        try:
            page = self.transport.pull_changes(peer, after_seq=after, limit=limit)
            applied = self.repository.apply_remote_changes(board_id, page.changes, page.latest_seq)
            self._record_health(board_id, ok=True, cursor=applied["cursor"])
            return {"ok": True, "board_id": board_id, "fetched": len(page.changes), **applied}
        except (TransportError, OSError, ValueError) as exc:
            health = self._record_health(board_id, ok=False, error=str(exc), cursor=after)
            return {
                "ok": False,
                "board_id": board_id,
                "error": str(exc),
                "cursor": after,
                "consecutive_errors": health["consecutive_errors"],
            }

    def sync_all(self, *, max_workers: int = 8, limit: int = 200) -> dict[str, dict[str, Any]]:
        """Poll every configured peer concurrently; one disconnected VPS never stalls healthy peers."""
        if not self.peers:
            return {}
        workers = max(1, min(int(max_workers), len(self.peers)))
        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {bid: pool.submit(self.sync_peer, bid, limit=limit) for bid in sorted(self.peers)}
            for bid, fut in futures.items():
                results[bid] = fut.result()
        return results

    def fetch_thread_history(self, board_id: str, thread_id: str, *, limit: int = 100) -> dict[str, Any]:
        """Fetch full message history for one remote thread on demand only when opened."""
        peer = self.peers.get(board_id)
        if peer is None:
            raise KeyError(f"unknown peer board: {board_id}")
        return self.transport.fetch_thread_messages(peer, thread_id, limit=limit)

    def fleet_summary(self) -> dict[str, Any]:
        """Hub-and-spoke fleet summary computed strictly from local SQLite mirror tables (zero cross-VPS joins)."""
        rows = self.repository.list_remote_threads()
        by_board: dict[str, dict[str, Any]] = {}
        for bid in sorted(self.peers):
            health = self.peer_health(bid)
            by_board[bid] = {
                "board_id": bid,
                "carrier": self.peers[bid].carrier,
                "healthy": bool(health.get("healthy", True)),
                "consecutive_errors": int(health.get("consecutive_errors") or 0),
                "cursor": self.repository.get_remote_cursor(bid),
                "threads": 0,
                "working": 0,
                "need": 0,
                "done": 0,
                "waiting_cards": 0,
                "spend_usd": 0.0,
            }
        for r in rows:
            bid = r["board_id"]
            bucket = by_board.setdefault(
                bid,
                {
                    "board_id": bid,
                    "carrier": "unknown",
                    "healthy": True,
                    "consecutive_errors": 0,
                    "cursor": self.repository.get_remote_cursor(bid),
                    "threads": 0,
                    "working": 0,
                    "need": 0,
                    "done": 0,
                    "waiting_cards": 0,
                    "spend_usd": 0.0,
                },
            )
            bucket["threads"] += 1
            st = str(r.get("status") or "").lower()
            if st in ("working", "running"):
                bucket["working"] += 1
            elif st in ("need", "needs", "open"):
                bucket["need"] += 1
            elif st == "done":
                bucket["done"] += 1
            bucket["waiting_cards"] += int(r.get("waiting_cards") or 0)
            bucket["spend_usd"] = round(float(bucket["spend_usd"]) + float(r.get("spend_usd") or 0.0), 6)

        total_spend = round(sum(float(b["spend_usd"]) for b in by_board.values()), 6)
        total_cards = sum(int(b["waiting_cards"]) for b in by_board.values())
        healthy_boards = sum(1 for b in by_board.values() if b["healthy"])
        return {
            "boards_total": len(by_board),
            "boards_healthy": healthy_boards,
            "boards_unreachable": len(by_board) - healthy_boards,
            "threads_total": len(rows),
            "waiting_cards_total": total_cards,
            "spend_usd_total": total_spend,
            "boards": list(by_board.values()),
        }


# ---- Opt-In 1-Minute Fleet Quota Digests & Dispatch Throttling / Rebalancing --------------------------------------

class QuotaDigestManager:
    """Opt-in 1-minute spend/quota roll-up digests for fleet-wide throttling and dispatch rebalancing."""

    def __init__(
        self,
        repository: SqliteBoardStore,
        board_id: str,
        quota_cfg: QuotaDigestConfig | None = None,
    ) -> None:
        self.repository = repository
        self.board_id = board_id
        self.quota_cfg = quota_cfg or QuotaDigestConfig()

    def compute_local_digest(
        self,
        *,
        state: dict[str, Any] | None = None,
        now: float | None = None,
        window_seconds: int = 60,
        spend_1m_override: float | None = None,
        spend_1h_override: float | None = None,
    ) -> dict[str, Any]:
        """Build a compact 1-minute spend/quota roll-up digest for this board."""
        clock = time.time() if now is None else float(now)
        snap = state if isinstance(state, dict) else (self.repository.read_state() or {})
        raw_threads = snap.get("threads")
        threads_map: dict[str, Any] = raw_threads if isinstance(raw_threads, dict) else {}
        raw_messages = snap.get("messages")
        messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
        raw_perms = snap.get("permissions")
        perms: list[Any] = raw_perms if isinstance(raw_perms, list) else []

        active_runs = 0
        engines_load: dict[str, dict[str, Any]] = {}
        for t in threads_map.values():
            if not isinstance(t, dict):
                continue
            eng = str(t.get("engine") or "claude")
            e_stats = engines_load.setdefault(eng, {"active": 0, "limited": 0})
            if t.get("run") == "running":
                active_runs += 1
                e_stats["active"] += 1
            if t.get("limit"):
                e_stats["limited"] += 1

        queued_messages = sum(1 for m in messages if isinstance(m, dict) and m.get("state") == "queued")
        waiting_cards = sum(1 for p in perms if isinstance(p, dict) and p.get("state") == "pending")

        spend_1m = 0.0
        spend_1h = 0.0
        spend_24h = 0.0
        if spend_1m_override is not None:
            spend_1m = max(0.0, float(spend_1m_override))
        if spend_1h_override is not None:
            spend_1h = max(0.0, float(spend_1h_override))
        if spend_1m_override is None or spend_1h_override is None:
            cutoff_1m = clock - max(1, int(window_seconds))
            cutoff_1h = clock - 3600.0
            cutoff_24h = clock - 86400.0
            for m in messages:
                if not isinstance(m, dict) or m.get("state") == "deleted":
                    continue
                cost = 0.0
                for key in ("spend_usd", "cost_usd", "cost"):
                    v = m.get(key)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                        cost = float(v)
                        break
                if cost <= 0:
                    continue
                ts_dt = _parse_utc(str(m.get("answeredAt") or m.get("at") or ""))
                if ts_dt is None:
                    continue
                ts_epoch = ts_dt.timestamp()
                if ts_epoch >= cutoff_24h:
                    spend_24h += cost
                if spend_1h_override is None and ts_epoch >= cutoff_1h:
                    spend_1h += cost
                if spend_1m_override is None and ts_epoch >= cutoff_1m:
                    spend_1m += cost

        max_runs = max(1, int(self.quota_cfg.max_active_runs))
        run_ratio = min(1.0, active_runs / max_runs)
        budget = float(self.quota_cfg.budget_1h_usd)
        budget_ratio = min(1.0, spend_1h / budget) if budget > 0 else 0.0
        any_limited = any(e["limited"] > 0 for e in engines_load.values())
        pressure = max(run_ratio, budget_ratio, 0.85 if any_limited else 0.0)

        if pressure >= self.quota_cfg.red_ratio or active_runs >= max_runs:
            throttle_state = "red"
            accepting = False
        elif pressure >= self.quota_cfg.yellow_ratio:
            throttle_state = "yellow"
            accepting = True
        else:
            throttle_state = "green"
            accepting = True

        return {
            "board_id": self.board_id,
            "window_seconds": int(window_seconds),
            "generated_at": _iso_utc(datetime.fromtimestamp(clock, tz=UTC)),
            "active_runs": active_runs,
            "max_active_runs": max_runs,
            "capacity_available": max(0, max_runs - active_runs),
            "queued_messages": queued_messages,
            "waiting_cards": waiting_cards,
            "spend_1m_usd": round(spend_1m, 6),
            "spend_1h_usd": round(spend_1h, 6),
            "spend_24h_usd": round(max(spend_24h, spend_1h, spend_1m), 6),
            "budget_1h_usd": round(budget, 6),
            "quota_pressure": round(pressure, 4),
            "throttle_state": throttle_state,
            "accepting_dispatches": accepting,
            "engines": engines_load,
        }

    def publish_local_digest(
        self,
        *,
        state: dict[str, Any] | None = None,
        now: float | None = None,
        spend_1m_override: float | None = None,
        spend_1h_override: float | None = None,
    ) -> dict[str, Any]:
        """Compute, store locally in kv, and emit a coalesced fleet.quota roll-up into changes."""
        digest = self.compute_local_digest(
            state=state,
            now=now,
            spend_1m_override=spend_1m_override,
            spend_1h_override=spend_1h_override,
        )
        self.repository.put_fed_kv("@fed:quota_local", digest)
        seq = self.repository.emit_change(
            BOARD_SUMMARY_THREAD,
            int(time.time() if now is None else now),
            "fleet.quota",
            digest,
            coalesce=True,
            created_at=digest["generated_at"],
        )
        digest["change_seq"] = seq
        return digest

    def latest_local_digest(self) -> dict[str, Any] | None:
        val = self.repository.get_fed_kv("@fed:quota_local")
        return val if isinstance(val, dict) else None

    def ingest_peer_digest(self, board_id: str, digest: dict[str, Any]) -> None:
        self.repository.put_fed_kv(f"@fed:quota:{board_id}", digest)

    def fleet_quota_digests(self) -> dict[str, dict[str, Any]]:
        raw = self.repository.list_fed_kv_prefix("@fed:quota:")
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            bid = k.removeprefix("@fed:quota:")
            if isinstance(v, dict):
                out[bid] = v
        return out

    def select_dispatch_target(
        self,
        peers: dict[str, PeerTarget],
        *,
        mirror: FleetMirror | None = None,
        exclude: set[str] | tuple[str, ...] = (),
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Select the best healthy VPS peer for a new dispatch, throttling red/over-budget/unreachable peers."""
        clock = now.astimezone(UTC) if now is not None else datetime.now(UTC)
        excluded = set(exclude)
        digests = self.fleet_quota_digests()
        scored: list[tuple[int, float, int, str, dict[str, Any]]] = []
        evaluations: list[dict[str, Any]] = []

        for bid in sorted(peers):
            peer = peers[bid]
            if bid in excluded:
                evaluations.append({"board_id": bid, "eligible": False, "reason": "excluded"})
                continue
            if mirror is not None:
                health = mirror.peer_health(bid)
                if not health.get("healthy", True):
                    evaluations.append({"board_id": bid, "eligible": False, "reason": "unreachable"})
                    continue
            digest = digests.get(bid)
            if digest is None:
                # No digest received yet: allow dispatch with neutral pressure when peer is reachable.
                eval_entry = {"board_id": bid, "eligible": True, "throttle_state": "green", "quota_pressure": 0.0, "active_runs": 0}
                evaluations.append(eval_entry)
                scored.append((0, 0.0, 0, bid, eval_entry))
                continue

            gen_dt = _parse_utc(str(digest.get("generated_at") or ""))
            if gen_dt is not None and (clock - gen_dt).total_seconds() > self.quota_cfg.stale_after_s:
                evaluations.append({"board_id": bid, "eligible": False, "reason": "stale_quota_digest"})
                continue

            state = str(digest.get("throttle_state") or "green").lower()
            pressure = float(digest.get("quota_pressure") or 0.0)
            active = int(digest.get("active_runs") or 0)
            raw_cap = digest.get("capacity_available")
            cap = int(raw_cap) if raw_cap is not None else max(0, peer.max_inflight_threads - active)
            spend_1h = float(digest.get("spend_1h_usd") or 0.0)
            accepting = bool(digest.get("accepting_dispatches", True))

            if peer.quota_budget_usd > 0 and spend_1h >= peer.quota_budget_usd:
                evaluations.append({"board_id": bid, "eligible": False, "reason": "over_quota_budget", "spend_1h_usd": spend_1h})
                continue
            if not accepting or state == "red" or cap <= 0:
                evaluations.append({"board_id": bid, "eligible": False, "reason": "throttled_red", "quota_pressure": pressure})
                continue

            tier = 0 if state == "green" else 1
            eval_entry = {
                "board_id": bid,
                "eligible": True,
                "throttle_state": state,
                "quota_pressure": pressure,
                "active_runs": active,
                "capacity_available": cap,
            }
            evaluations.append(eval_entry)
            scored.append((tier, pressure, active, bid, eval_entry))

        if not scored:
            return {
                "board_id": None,
                "throttled": True,
                "degraded": False,
                "reason": "all_peers_throttled_or_unavailable",
                "candidates": evaluations,
            }
        scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        best_tier, _, _, best_bid, _ = scored[0]
        return {
            "board_id": best_bid,
            "throttled": False,
            "degraded": best_tier > 0,
            "reason": "rebalanced_green" if best_tier == 0 else "fallback_yellow",
            "candidates": evaluations,
        }


# ---- Runtime Coordinator & Opt-In App Hook ------------------------------------------------------------------------

class FederationRuntime:
    """Manages optional background loops and snapshot change hooks when federation is enabled."""

    def __init__(
        self,
        cfg: FederationConfig,
        repository: SqliteBoardStore,
        *,
        transport: RemoteTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.repository = repository
        self.keys = FederationKeyStore(repository)
        for entry in cfg.trusted_keys:
            kid = str(entry.get("key_id") or "")
            issuer = str(entry.get("issuer_board") or "")
            pub = str(entry.get("public_key_b64") or "")
            role = str(entry.get("role") or "master")
            exp = float(entry["expires_at"]) if entry.get("expires_at") is not None else None
            if kid and issuer and pub:
                self.keys.register(kid, issuer, pub, role=role, expires_at=exp)
        self.transport: RemoteTransport = transport or CompositeTransport()
        self.outbox = OutboxWorker(
            repository,
            cfg.peers,
            transport=self.transport,
            board_id=cfg.board_id,
            base_backoff_s=cfg.base_backoff_s,
            max_backoff_s=cfg.max_backoff_s,
            default_ttl_s=cfg.default_ttl_s,
        )
        self.mirror = FleetMirror(repository, cfg.peers, transport=self.transport)
        self.quota = QuotaDigestManager(repository, cfg.board_id, cfg.quota_digest)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._http_server: Any = None
        self._commit_hook: Any = None

    def _on_snapshot(self, repo: SqliteBoardStore, snap: dict[str, Any], previous: dict[str, Any] | None) -> None:
        if not self.cfg.emits_changes:
            return
        try:
            repo.sync_changes_from_state(snap, previous, self.cfg.board_id)
        except Exception as exc:
            print(f"federation changes hook: {type(exc).__name__}: {exc}", flush=True)

    def start(self) -> None:
        if not self.cfg.enabled:
            return
        self._stop.clear()
        if self.cfg.emits_changes:
            self._commit_hook = self._on_snapshot
            store.register_commit_hook(self._commit_hook)
        if self.cfg.serves_remote:
            from . import federation_http
            self._http_server = federation_http.start_server(
                self.cfg.remote_host,
                self.cfg.remote_port,
                board_id=self.cfg.board_id,
                repository=self.repository,
                key_store=self.keys,
                quota_manager=self.quota if self.cfg.quota_digest.enabled else None,
                gateway_auth_token=self.cfg.gateway_auth_token,
            )
        if self.cfg.runs_master:
            t_outbox = threading.Thread(target=self._outbox_loop, daemon=True, name="federation-outbox")
            t_mirror = threading.Thread(target=self._mirror_loop, daemon=True, name="federation-mirror")
            t_outbox.start()
            t_mirror.start()
            self._threads.extend([t_outbox, t_mirror])
        if self.cfg.emits_changes and self.cfg.quota_digest.enabled:
            t_quota = threading.Thread(target=self._quota_loop, daemon=True, name="federation-quota")
            t_quota.start()
            self._threads.append(t_quota)

    def stop(self) -> None:
        self._stop.set()
        if self._commit_hook is not None:
            store.unregister_commit_hook(self._commit_hook)
            self._commit_hook = None
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except OSError:
                pass
            self._http_server = None
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()

    def _outbox_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.outbox.drain_once()
            except Exception as exc:
                print(f"federation outbox loop: {type(exc).__name__}: {exc}", flush=True)
            self._stop.wait(self.cfg.outbox_interval_s)

    def _mirror_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.mirror.sync_all()
            except Exception as exc:
                print(f"federation mirror loop: {type(exc).__name__}: {exc}", flush=True)
            self._stop.wait(self.cfg.poll_interval_s)

    def _quota_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.quota.publish_local_digest()
            except Exception as exc:
                print(f"federation quota loop: {type(exc).__name__}: {exc}", flush=True)
            self._stop.wait(self.cfg.quota_digest.interval_s)


_active_runtime: FederationRuntime | None = None
_runtime_lock = threading.Lock()


def start_if_enabled() -> FederationRuntime | None:
    """Called once from board/app.py at startup. Does nothing when federation is disabled."""
    global _active_runtime
    cfg = load_config()
    if not cfg.enabled:
        return None
    repo = store.board_store()
    if not isinstance(repo, SqliteBoardStore):
        return None
    with _runtime_lock:
        if _active_runtime is not None:
            return _active_runtime
        rt = FederationRuntime(cfg, repo)
        rt.start()
        _active_runtime = rt
        return rt


def stop_active() -> None:
    global _active_runtime
    with _runtime_lock:
        rt = _active_runtime
        _active_runtime = None
    if rt is not None:
        rt.stop()


def active_runtime() -> FederationRuntime | None:
    with _runtime_lock:
        return _active_runtime
